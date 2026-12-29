-- An edit can reset the expiry without changing when the rule was created.
ALTER TABLE rules ADD COLUMN lasts TEXT;
UPDATE rules SET lasts = CASE
  WHEN expires_at IS NULL THEN 'forever'
  WHEN round(expires_at - created) = 604800 THEN '7d'
  WHEN round(expires_at - created) = 86400 THEN '24h'
  ELSE '1h' END;
