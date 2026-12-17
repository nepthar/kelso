-- Native app login paths report an HTTP result, without an account name.
ALTER TABLE sign_in_attempts ADD COLUMN http_status INTEGER;
