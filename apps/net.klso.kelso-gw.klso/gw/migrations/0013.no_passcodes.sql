-- A browser signs in only with a domain account now.
DROP TABLE sign_ins;
DROP TABLE passcodes;
UPDATE app_sessions SET visitor_session_id = NULL WHERE visitor_session_id IN
  (SELECT id FROM visitor_sessions WHERE domain_account_id IS NULL);
DELETE FROM host_links WHERE visitor_session_id IN
  (SELECT id FROM visitor_sessions WHERE domain_account_id IS NULL);
DELETE FROM visitor_sessions WHERE domain_account_id IS NULL;
DELETE FROM sign_in_attempts WHERE kind = 'passcode';
