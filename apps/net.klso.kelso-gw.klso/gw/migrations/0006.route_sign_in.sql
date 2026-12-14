-- A route's own name in its app, and its [sign_in.<route>], as JSON.
ALTER TABLE routes ADD COLUMN name TEXT NOT NULL DEFAULT 'main';
ALTER TABLE routes ADD COLUMN sign_in TEXT NOT NULL DEFAULT '{}';
UPDATE routes SET sign_in = coalesce(
  (SELECT json_object(
      'level', a.sign_in_level,
      'header_names', json(a.header_names),
      'accounts', json(a.accounts),
      'open_paths', json(a.open_paths),
      'login_paths', json(a.login_paths))
    FROM apps a WHERE a.app = routes.app),
  '{}');
DROP TABLE apps;
ALTER TABLE app_sessions ADD COLUMN route TEXT NOT NULL DEFAULT 'main';
