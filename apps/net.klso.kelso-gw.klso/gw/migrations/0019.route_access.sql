-- A route can disappear during a restart. Keep its settings independently
-- of registration and never hand them to another app using the same host.
ALTER TABLE access RENAME TO app_access;
CREATE TABLE access (
  app TEXT NOT NULL,
  host TEXT NOT NULL,
  auth INTEGER NOT NULL DEFAULT 1,
  paused INTEGER NOT NULL DEFAULT 0,
  internet INTEGER NOT NULL DEFAULT 0,
  internet_open INTEGER NOT NULL DEFAULT 0,
  lan_grant TEXT CHECK (lan_grant IN ('pass')),
  PRIMARY KEY (app, host)
) STRICT;

-- A previously unloaded app has no known hostname. Retain its settings
-- for cleanup, without granting access to a future hostname.
INSERT INTO access (app, host, auth, paused, internet, internet_open)
SELECT a.app, coalesce(r.subdomain || '.' || r.domain, ''),
       a.auth, a.paused, a.internet, a.internet_open
FROM app_access a LEFT JOIN routes r ON r.app = a.app;
DROP TABLE app_access;
