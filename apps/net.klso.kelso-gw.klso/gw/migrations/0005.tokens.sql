-- depends: 0004.access
CREATE TABLE tokens (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  key_hash TEXT NOT NULL,
  created REAL NOT NULL
) STRICT;
ALTER TABLE routes ADD COLUMN made_by TEXT NOT NULL DEFAULT 'kelso';
UPDATE routes SET made_by = 'admin' WHERE app LIKE 'route:%';
