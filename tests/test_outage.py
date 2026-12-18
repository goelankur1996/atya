"""A model outage: messages wait and retry later, the user is told once, order is kept."""

from __future__ import annotations

import datetime as dt

from atya import processor, receiver, sender
from atya.llm import ModelUnavailable
from tests.test_health import FRIEND, clean, settings, to  # noqa: F401 (fixtures)
from tests.test_pipeline import FakeLLM, FakeTelegram


class DownLLM(FakeLLM):
    def classify(self, text):
        raise ModelUnavailable("zai.glm-5: Operation not allowed")


def friend(store, tg, settings):
    tg.push("/start")
    receiver.poll_once(store, tg, settings, timeout=0)
    with store.tx(system=True) as tx:
        return tx.create_tenant(telegram_user_id=FRIEND, telegram_chat_id=FRIEND, display_name="Ravi",
                                timezone="UTC")


def rows(store, tid):
    with store.tx(system=True) as tx:
        return tx._all("SELECT raw_content, status, retry_at FROM inbox WHERE tenant_id = %s "
                       "ORDER BY captured_at, seq", (tid,))


def test_outage_waits_tells_once_and_recovers_in_order(store, settings, clean):
    tg = FakeTelegram()
    f = friend(store, tg, settings)
    tg.push("first", user_id=FRIEND, chat_id=FRIEND)
    tg.push("second", user_id=FRIEND, chat_id=FRIEND)
    receiver.poll_once(store, tg, settings, timeout=0)

    for _ in range(5):                                   # many passes: nothing gives up, nothing repeats
        processor.process_once(store, DownLLM(), settings)
    sender.send_once(store, tg)
    sent = to(tg, FRIEND)
    assert sent.count(processor.OUTAGE_REPLY) == 1
    assert processor.FAILED_REPLY not in sent
    r = rows(store, f["id"])
    assert [x["status"] for x in r] == ["pending", "pending"]
    assert all(x["retry_at"] is not None for x in r)     # both wait; one holding message for both

    with store.tx(system=True) as tx:                    # the second is due first, but the first still waits:
        tx.conn.execute("UPDATE inbox SET retry_at = now() - interval '1 second' "
                        "WHERE tenant_id = %s AND raw_content = 'second'", (f["id"],))
    processor.process_once(store, FakeLLM(), settings)
    assert [x["status"] for x in rows(store, f["id"])] == ["pending", "pending"]   # order kept

    with store.tx(system=True) as tx:                    # the model is back; skip the wait
        tx.conn.execute("UPDATE inbox SET retry_at = now() - interval '1 second' WHERE tenant_id = %s", (f["id"],))
    processor.process_once(store, FakeLLM(), settings)
    assert all(x["status"] != "pending" for x in rows(store, f["id"]))
    assert sent.count(processor.OUTAGE_REPLY) == 1


def test_outage_gives_up_after_the_window(store, settings, clean):
    tg = FakeTelegram()
    f = friend(store, tg, settings)
    with store.tx(system=True) as tx:
        tx.add_inbox(f["id"], source="telegram", raw_content="old",
                     captured_at=dt.datetime.now(dt.timezone.utc)
                     - dt.timedelta(hours=processor.OUTAGE_GIVE_UP_HOURS + 1))
    for _ in range(3):
        processor.process_once(store, DownLLM(), settings)
        with store.tx(system=True) as tx:
            tx.conn.execute("UPDATE inbox SET claimed_at = now() - interval '1 hour', retry_at = NULL "
                            "WHERE tenant_id = %s", (f["id"],))
    sender.send_once(store, tg)
    assert to(tg, FRIEND)[-1] == processor.FAILED_REPLY


def test_bad_replies_still_fail_fast(store, settings, clean):
    """A malformed model answer is not an outage: the usual quick retries, then the failure reply."""
    class Broken(FakeLLM):
        def classify(self, text):
            raise RuntimeError("non-JSON response")
    tg = FakeTelegram()
    friend(store, tg, settings)
    tg.push("hello", user_id=FRIEND, chat_id=FRIEND)
    receiver.poll_once(store, tg, settings, timeout=0)
    for _ in range(3):
        processor.process_once(store, Broken(), settings)
        with store.tx(system=True) as tx:
            tx.conn.execute("UPDATE inbox SET claimed_at = now() - interval '1 hour'")
    sender.send_once(store, tg)
    sent = to(tg, FRIEND)
    assert sent[-1] == processor.FAILED_REPLY and processor.OUTAGE_REPLY not in sent
