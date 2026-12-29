-- Internet access is decided by grants and the gateway's Internet switch,
-- not a per-route switch. New installs start with Internet off; existing
-- gateways that already opened a route keep Internet on.
INSERT OR IGNORE INTO settings (name, value)
SELECT 'internet_off',
  CASE WHEN EXISTS (SELECT 1 FROM access WHERE internet = 1) THEN '' ELSE '1' END;
ALTER TABLE access DROP COLUMN internet;
