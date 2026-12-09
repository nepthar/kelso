CREATE TABLE apps (
  app TEXT PRIMARY KEY,
  sign_in_level TEXT,
  header_names TEXT NOT NULL DEFAULT '[]',
  accounts TEXT NOT NULL DEFAULT '[]'
) STRICT;

CREATE TABLE routes (
  subdomain TEXT PRIMARY KEY,
  app TEXT NOT NULL,
  domain TEXT NOT NULL,
  address TEXT NOT NULL,
  port INTEGER NOT NULL,
  scheme TEXT NOT NULL,
  made_by TEXT NOT NULL DEFAULT 'kelso'
) STRICT;

-- auth: visitors sign in at the gateway before they reach the app.
-- paused: no one reaches the app.
CREATE TABLE access (
  app TEXT PRIMARY KEY,
  auth INTEGER NOT NULL DEFAULT 0,
  paused INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE tokens (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  key_hash TEXT NOT NULL,
  created REAL NOT NULL,
  address TEXT NOT NULL DEFAULT ''
) STRICT;

-- A setting may be a number or text (the welcome message).
CREATE TABLE settings (
  name TEXT PRIMARY KEY,
  value ANY NOT NULL
) STRICT;

CREATE TABLE passcodes (
  id INTEGER PRIMARY KEY,
  app TEXT NOT NULL,
  name TEXT NOT NULL,
  salt BLOB NOT NULL,
  hash BLOB NOT NULL,
  account TEXT,
  created REAL NOT NULL,
  UNIQUE (app, name)
) STRICT;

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

-- domain_account_id has no cascade: a visitor session ends in
-- db.end_visitor_sessions and nowhere else.
CREATE TABLE visitor_sessions (
  id INTEGER PRIMARY KEY,
  cookie_hash TEXT NOT NULL UNIQUE,
  created REAL NOT NULL,
  last_seen REAL NOT NULL,
  address TEXT NOT NULL,
  user_agent TEXT NOT NULL,
  domain_account_id INTEGER REFERENCES domain_accounts (id)
) STRICT;

CREATE TABLE sign_ins (
  session_id INTEGER NOT NULL REFERENCES visitor_sessions (id) ON DELETE CASCADE,
  app TEXT NOT NULL,
  passcode_id INTEGER NOT NULL REFERENCES passcodes (id) ON DELETE CASCADE,
  created REAL NOT NULL,
  PRIMARY KEY (session_id, app)
) STRICT;

-- expires: when the app session a link gave the browser needs starting again;
-- NULL for never.
CREATE TABLE host_links (
  cookie_hash TEXT PRIMARY KEY,
  session_id INTEGER NOT NULL REFERENCES visitor_sessions (id) ON DELETE CASCADE,
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  expires REAL
) STRICT;

-- No foreign keys: a row outlives its visitor session until its app session
-- ends. session_id is NULL once its visitor session has ended: the id can be
-- given to another visitor, and the row then waits only for its app session
-- to be ended.
CREATE TABLE app_sessions (
  id TEXT PRIMARY KEY,
  session_id INTEGER,
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  UNIQUE (session_id, app, host)
) STRICT;

CREATE TABLE admin_sessions (
  cookie_hash TEXT PRIMARY KEY,
  last_seen REAL NOT NULL
) STRICT;
