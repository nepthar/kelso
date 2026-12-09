-- depends: 0011.link_expires
-- session_id is NULL once its visitor session has ended: the id can be given to
-- another visitor, and the row then waits only for its app session to be ended.
CREATE TABLE app_sessions_new (
  id TEXT PRIMARY KEY,
  session_id INTEGER,
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  UNIQUE (session_id, app, host)
) STRICT;
INSERT INTO app_sessions_new SELECT * FROM app_sessions;
DROP TABLE app_sessions;
ALTER TABLE app_sessions_new RENAME TO app_sessions;
