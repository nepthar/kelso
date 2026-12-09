-- depends: 0007.apps_by_token
CREATE TABLE domain_accounts (
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL DEFAULT '',
  salt BLOB NOT NULL,
  hash BLOB NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created REAL NOT NULL
) STRICT;
CREATE TABLE grants (
  domain_account_id INTEGER NOT NULL REFERENCES domain_accounts (id) ON DELETE CASCADE,
  app TEXT NOT NULL,
  account TEXT,
  PRIMARY KEY (domain_account_id, app)
) STRICT;
-- No cascade: a visitor session ends in db.end_visitor_sessions and nowhere else.
ALTER TABLE visitor_sessions
  ADD COLUMN domain_account_id INTEGER REFERENCES domain_accounts (id);
