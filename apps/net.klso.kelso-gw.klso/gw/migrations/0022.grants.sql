-- One table for every grant, Anyone's and each domain account's, each with
-- an id. Grants saved before this are dropped.
DROP TABLE account_grants;
ALTER TABLE access RENAME TO old_access;
CREATE TABLE access (
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  paused INTEGER NOT NULL DEFAULT 0,
  internet INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (app, host)
) STRICT;
INSERT INTO access SELECT app, host, paused, internet FROM old_access;
DROP TABLE old_access;

CREATE TABLE grants (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  -- NULL is Anyone.
  account INTEGER REFERENCES domain_accounts ON DELETE CASCADE,
  scope TEXT NOT NULL CHECK (scope IN ('any','lan','internet')),
  level TEXT NOT NULL CHECK (level IN ('api','pass','user')),
  app_account TEXT,
  FOREIGN KEY (app, host) REFERENCES access ON DELETE CASCADE
) STRICT;
CREATE UNIQUE INDEX grants_once
  ON grants (app, host, coalesce(account, 0), scope);
