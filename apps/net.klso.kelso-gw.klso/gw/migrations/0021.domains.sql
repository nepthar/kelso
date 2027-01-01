-- The domains this gateway serves names under, each with the DNS provider's
-- token that may edit its records. Added on Settings, no longer in kelso's
-- config.
CREATE TABLE domains (
  name TEXT PRIMARY KEY,
  dns_token TEXT NOT NULL,
  relay INTEGER NOT NULL,
  added REAL NOT NULL
) STRICT;

-- Two domains can both have a name such as jrnl, so a route is known by its
-- whole host name. Routes from before start over: kelso sends each app's
-- again when the app restarts.
DROP TABLE routes;
CREATE TABLE routes (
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
