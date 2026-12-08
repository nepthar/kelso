-- depends: 0006.token_address
-- An app routed by a token other than kelso's is "<app id>@<token name>".
CREATE TABLE renamed AS
  SELECT DISTINCT app AS old, app || '@' || made_by AS new
  FROM routes WHERE made_by NOT IN ('kelso', 'admin');
UPDATE routes SET app = (SELECT new FROM renamed WHERE old = app)
  WHERE app IN (SELECT old FROM renamed);
UPDATE apps SET app = (SELECT new FROM renamed WHERE old = app)
  WHERE app IN (SELECT old FROM renamed);
UPDATE access SET app = (SELECT new FROM renamed WHERE old = app)
  WHERE app IN (SELECT old FROM renamed);
UPDATE passcodes SET app = (SELECT new FROM renamed WHERE old = app)
  WHERE app IN (SELECT old FROM renamed);
UPDATE sign_ins SET app = (SELECT new FROM renamed WHERE old = app)
  WHERE app IN (SELECT old FROM renamed);
UPDATE host_links SET app = (SELECT new FROM renamed WHERE old = app)
  WHERE app IN (SELECT old FROM renamed);
DROP TABLE renamed;
