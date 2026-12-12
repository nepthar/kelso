-- internet: visitors from the internet reach the app at all.
-- internet_open: the app's open and login paths are open to them too.
ALTER TABLE access ADD COLUMN internet INTEGER NOT NULL DEFAULT 0;
ALTER TABLE access ADD COLUMN internet_open INTEGER NOT NULL DEFAULT 0;
