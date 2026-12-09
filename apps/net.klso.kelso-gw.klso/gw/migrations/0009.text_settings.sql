-- depends: 0008.domain_accounts
-- A setting may be text: the welcome message.
ALTER TABLE settings RENAME TO number_settings;
CREATE TABLE settings (
  name TEXT PRIMARY KEY,
  value ANY NOT NULL
) STRICT;
INSERT INTO settings SELECT name, value FROM number_settings;
DROP TABLE number_settings;
