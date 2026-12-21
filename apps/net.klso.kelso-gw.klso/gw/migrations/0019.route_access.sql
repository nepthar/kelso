-- A route can disappear during a restart. Keep its settings independently
-- of registration and never hand them to another app using the same host.
ALTER TABLE access RENAME TO app_access;
CREATE TABLE access (
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  paused INTEGER NOT NULL DEFAULT 0,
  internet INTEGER NOT NULL DEFAULT 0,
  lan_grant TEXT CHECK (lan_grant IN ('pass','api')),
  internet_grant TEXT CHECK (internet_grant IN ('pass','api')),
  PRIMARY KEY (app, host)
) STRICT;

-- A previously unloaded app has no known hostname. Retain its settings
-- for cleanup, without granting access to a future hostname.
INSERT INTO access (app, host, paused, internet)
SELECT a.app, coalesce(r.subdomain || '.' || r.domain, ''),
       a.paused, a.internet
FROM app_access a LEFT JOIN routes r ON r.app = a.app;
DROP TABLE app_access;

CREATE TABLE access_groups (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE COLLATE NOCASE
) STRICT;

CREATE TABLE group_members (
  group_id INTEGER NOT NULL REFERENCES access_groups ON DELETE CASCADE,
  account INTEGER NOT NULL REFERENCES domain_accounts ON DELETE CASCADE,
  PRIMARY KEY (group_id, account)
) STRICT;

CREATE TABLE group_grants (
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  group_id INTEGER NOT NULL REFERENCES access_groups ON DELETE CASCADE,
  PRIMARY KEY (app, host, group_id),
  FOREIGN KEY (app, host) REFERENCES access ON DELETE CASCADE
) STRICT;

CREATE TABLE account_grants (
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  account INTEGER NOT NULL REFERENCES domain_accounts ON DELETE CASCADE,
  app_account TEXT,
  PRIMARY KEY (app, host, account),
  FOREIGN KEY (app, host) REFERENCES access ON DELETE CASCADE
) STRICT;

CREATE TABLE aliases (
  host TEXT PRIMARY KEY,
  app TEXT NOT NULL,
  target TEXT NOT NULL,
  FOREIGN KEY (app, target) REFERENCES access ON DELETE CASCADE
) STRICT;

-- Bind a credential delivered by a sign-in command to its browser. Keep
-- the hash through failed cleanup, never the credential itself.
CREATE TABLE session_credentials (
  digest TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES app_sessions(id) ON DELETE CASCADE
) STRICT;
