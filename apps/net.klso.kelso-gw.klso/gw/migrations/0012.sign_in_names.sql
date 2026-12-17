UPDATE routes SET sign_in = json_remove(
  json_set(sign_in, '$.kind', json_extract(sign_in, '$.level')), '$.level')
WHERE json_type(sign_in, '$.level') IS NOT NULL;
ALTER TABLE grants RENAME COLUMN account TO app_account;
ALTER TABLE passcodes RENAME COLUMN account TO app_account;
-- The passcode's or domain account's name, on a right one alone.
ALTER TABLE sign_in_attempts RENAME COLUMN account TO name;
