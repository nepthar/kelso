-- Internet access is decided by grants and the gateway's Internet switch,
-- not a per-route switch.
ALTER TABLE access DROP COLUMN internet;
