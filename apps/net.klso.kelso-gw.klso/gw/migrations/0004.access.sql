-- depends: 0003.admin_password
CREATE TABLE access_new (
  app TEXT PRIMARY KEY,
  access TEXT NOT NULL CHECK (access IN ('pass', 'passcode'))
) STRICT;
INSERT INTO access_new (app, access)
  SELECT app, CASE access WHEN 'gateway' THEN 'passcode' ELSE 'pass' END FROM access;
DROP TABLE access;
ALTER TABLE access_new RENAME TO access;
