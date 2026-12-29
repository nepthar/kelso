-- Why an app did not take a visitor the gateway signed in to it.
ALTER TABLE sign_in_attempts ADD COLUMN app_account TEXT;
ALTER TABLE sign_in_attempts ADD COLUMN reason TEXT;
