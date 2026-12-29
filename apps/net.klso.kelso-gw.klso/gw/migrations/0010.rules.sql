-- A rule blocks matching requests from the internet. Ended and expired rows
-- are kept as the record of who blocked what. Times are Unix seconds.
CREATE TABLE rules (
  id TEXT PRIMARY KEY,
  note TEXT NOT NULL DEFAULT '',
  "when" TEXT NOT NULL,
  created REAL NOT NULL,
  created_by TEXT NOT NULL,
  expires_at REAL,
  ended_at REAL,
  ended_by TEXT
) STRICT;

-- routes, look (live requests and rules), rules (look, and add and end
-- rules), or all for the host's own kelso token.
ALTER TABLE tokens ADD COLUMN scope TEXT NOT NULL DEFAULT 'routes';
