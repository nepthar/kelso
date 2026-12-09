-- depends: 0010.app_sessions
-- When the app session a link gave the browser needs starting again; NULL for never.
ALTER TABLE host_links ADD COLUMN expires REAL;
