-- The domains this gateway serves names under, each with the DNS provider's
-- token that may edit its records. Added on Settings, no longer in kelso's
-- config.
CREATE TABLE domains (
  name TEXT PRIMARY KEY,
  dns_token TEXT NOT NULL,
  added REAL NOT NULL
) STRICT;

-- Two domains can both have a name such as jrnl, so a route is known by its
-- whole host name.
CREATE TABLE routes_by_host (
  host TEXT PRIMARY KEY,
  app TEXT NOT NULL,
  domain TEXT NOT NULL,
  address TEXT NOT NULL,
  port INTEGER NOT NULL,
  scheme TEXT NOT NULL,
  made_by TEXT NOT NULL DEFAULT 'kelso',
  name TEXT NOT NULL DEFAULT 'main',
  sign_in TEXT NOT NULL DEFAULT '{}',
  desc TEXT NOT NULL DEFAULT ''
) STRICT;
INSERT INTO routes_by_host
SELECT subdomain || '.' || domain, app, domain, address, port, scheme, made_by,
       name, sign_in, desc
FROM routes;
DROP TABLE routes;
ALTER TABLE routes_by_host RENAME TO routes;
