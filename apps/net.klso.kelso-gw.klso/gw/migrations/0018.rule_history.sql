-- 0016 has already run on existing gateways. Preserve the chosen duration,
-- including edits where the expiry no longer starts at creation.
ALTER TABLE rules RENAME COLUMN lasts TO old_lasts;
ALTER TABLE rules ADD COLUMN lasts TEXT NOT NULL DEFAULT '1h';
UPDATE rules SET lasts = coalesce(old_lasts, CASE
  WHEN expires_at IS NULL THEN 'forever'
  WHEN round(expires_at - created) = 604800 THEN '7d'
  WHEN round(expires_at - created) = 86400 THEN '24h'
  ELSE '1h' END);
ALTER TABLE rules DROP COLUMN old_lasts;

ALTER TABLE rules ADD COLUMN reapplied_from TEXT;
ALTER TABLE rules ADD COLUMN previous_hits INTEGER;
ALTER TABLE rules ADD COLUMN previous_last TEXT;
