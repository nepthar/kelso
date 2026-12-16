-- A web gateway's connector reaches the frontend with the TLS server name
-- <label>.<domain>, where label is random.
CREATE TABLE connectors (
  name TEXT PRIMARY KEY,
  label TEXT NOT NULL UNIQUE,
  created REAL NOT NULL
) STRICT;
