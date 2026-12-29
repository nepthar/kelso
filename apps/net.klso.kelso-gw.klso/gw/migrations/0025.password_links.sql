-- The one link that sets a domain account's password. An account with no password
-- yet has an empty salt and hash, which nothing typed matches.
CREATE TABLE password_links (
  account INTEGER PRIMARY KEY REFERENCES domain_accounts ON DELETE CASCADE,
  token_hash TEXT NOT NULL UNIQUE,
  expires REAL NOT NULL
) STRICT;
