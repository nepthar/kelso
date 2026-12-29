-- The sign-in protocol's session_id names an app session: app_sessions.id.
ALTER TABLE sign_ins RENAME COLUMN session_id TO visitor_session_id;
ALTER TABLE host_links RENAME COLUMN session_id TO visitor_session_id;
ALTER TABLE app_sessions RENAME COLUMN session_id TO visitor_session_id;
