-- depends: 0007.apps_by_token
CREATE TABLE users (
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL DEFAULT '',
  salt BLOB NOT NULL,
  hash BLOB NOT NULL,
  session_hours INTEGER,
  active INTEGER NOT NULL DEFAULT 1,
  created REAL NOT NULL
) STRICT;
CREATE TABLE grants (
  user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  app TEXT NOT NULL,
  account TEXT,
  PRIMARY KEY (user_id, app)
) STRICT;
ALTER TABLE visitor_sessions
  ADD COLUMN user_id INTEGER REFERENCES users (id) ON DELETE CASCADE;
