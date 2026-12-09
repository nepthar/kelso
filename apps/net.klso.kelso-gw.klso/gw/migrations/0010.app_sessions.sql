-- depends: 0009.text_settings
-- No foreign keys: a row outlives its visitor session until its app session ends.
CREATE TABLE app_sessions (
  id TEXT PRIMARY KEY,
  session_id INTEGER NOT NULL,
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  UNIQUE (session_id, app, host)
) STRICT;
