-- Per-address limits are constants now; a lockdown's two are settings.
DELETE FROM settings WHERE name IN (
  'passcode_attempts_per_minute',
  'password_attempts_per_minute',
  'login_attempts_per_app_per_minute'
);
