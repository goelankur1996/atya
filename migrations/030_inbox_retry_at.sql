-- A message whose model call failed because the model was unavailable waits until retry_at
-- before it is tried again (instead of three quick attempts and a failure).
ALTER TABLE inbox ADD COLUMN retry_at timestamptz;
