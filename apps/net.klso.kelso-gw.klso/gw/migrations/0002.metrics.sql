CREATE TABLE sign_in_attempts (
  t INTEGER NOT NULL,
  -- admin, passcode or domain_account
  kind TEXT NOT NULL,
  address TEXT NOT NULL,
  app TEXT,
  -- The passcode's or domain account's name, on a right one alone.
  account TEXT,
  -- ok or wrong; a refused attempt is only counted
  outcome TEXT NOT NULL,
  country TEXT
) STRICT;

CREATE INDEX sign_in_attempts_t ON sign_in_attempts (t);

-- hour is the unix time its hour starts; errors are responses of 500 or more.
CREATE TABLE traffic (
  hour INTEGER NOT NULL,
  address TEXT NOT NULL,
  host TEXT NOT NULL,
  requests INTEGER NOT NULL,
  errors INTEGER NOT NULL,
  country TEXT,
  PRIMARY KEY (hour, address, host)
) STRICT;
