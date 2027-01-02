ALTER TABLE grants ADD COLUMN all_accounts INTEGER NOT NULL DEFAULT 0
  CHECK (all_accounts = 0 OR (all_accounts = 1 AND account IS NULL));
DROP INDEX grants_once;
CREATE UNIQUE INDEX grants_once
  ON grants (app, host, coalesce(account, 0), all_accounts, scope);
