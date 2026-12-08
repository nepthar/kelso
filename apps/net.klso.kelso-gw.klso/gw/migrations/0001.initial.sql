CREATE TABLE access (
  app TEXT PRIMARY KEY,
  access TEXT NOT NULL CHECK (access IN ('open', 'own', 'gateway'))
);

CREATE TABLE passcodes (
  id INTEGER PRIMARY KEY,
  app TEXT NOT NULL,
  name TEXT NOT NULL,
  salt BLOB NOT NULL,
  hash BLOB NOT NULL,
  account TEXT,
  created REAL NOT NULL,
  UNIQUE (app, name)
);

CREATE TABLE visitor_sessions (
  id INTEGER PRIMARY KEY,
  cookie_hash TEXT NOT NULL UNIQUE,
  domain TEXT NOT NULL,
  created REAL NOT NULL,
  last_seen REAL NOT NULL,
  address TEXT NOT NULL,
  user_agent TEXT NOT NULL
);

CREATE TABLE sign_ins (
  session_id INTEGER NOT NULL REFERENCES visitor_sessions (id) ON DELETE CASCADE,
  app TEXT NOT NULL,
  passcode_id INTEGER NOT NULL REFERENCES passcodes (id) ON DELETE CASCADE,
  created REAL NOT NULL,
  PRIMARY KEY (session_id, app)
);

CREATE TABLE host_links (
  cookie_hash TEXT PRIMARY KEY,
  session_id INTEGER NOT NULL REFERENCES visitor_sessions (id) ON DELETE CASCADE,
  app TEXT NOT NULL,
  host TEXT NOT NULL
);

CREATE TABLE admin_sessions (
  cookie_hash TEXT PRIMARY KEY,
  last_seen REAL NOT NULL
);

CREATE TABLE admin_links (
  token_hash TEXT PRIMARY KEY,
  expires REAL NOT NULL
);
