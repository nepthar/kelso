-- How many requests start a lockdown is a constant now.
DELETE FROM settings WHERE name = 'lockdown_failures';
