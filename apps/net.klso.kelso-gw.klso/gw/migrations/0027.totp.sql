ALTER TABLE domain_accounts ADD COLUMN totp BLOB;
ALTER TABLE domain_accounts ADD COLUMN totp_step INTEGER;
