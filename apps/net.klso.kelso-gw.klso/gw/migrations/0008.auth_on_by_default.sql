-- An app with no access row now has its auth gateway on: keep it off for the
-- apps already routed with it off.
INSERT INTO access (app, auth)
  SELECT DISTINCT app, 0 FROM routes WHERE app NOT IN (SELECT app FROM access);
