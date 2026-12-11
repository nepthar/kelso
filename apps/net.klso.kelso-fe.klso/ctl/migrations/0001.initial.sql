-- One row a rule, in the order kelso-fe walks them. `when_` is the rule's
-- `when` list as JSON; expires_at is RFC 3339, NULL for permanent.
CREATE TABLE rules (
  id TEXT PRIMARY KEY,
  position INTEGER NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL,
  action TEXT NOT NULL,
  expires_at TEXT,
  created_at REAL NOT NULL,
  when_ TEXT NOT NULL
) STRICT;

CREATE TABLE settings (
  name TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;
