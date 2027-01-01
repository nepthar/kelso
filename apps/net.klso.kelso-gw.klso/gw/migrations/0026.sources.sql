CREATE TABLE sources (
  name TEXT PRIMARY KEY,
  label TEXT NOT NULL UNIQUE,
  peer TEXT NOT NULL,
  address_header TEXT NOT NULL,
  created REAL NOT NULL
) STRICT;

ALTER TABLE sign_in_attempts ADD COLUMN source TEXT;
