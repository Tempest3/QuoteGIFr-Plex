-- Per-user content limits (see access.py): what each non-admin user may see, worked out at
-- sign-in from the Plex server's own view of that user.
CREATE TABLE user_access (
    plex_id  INTEGER NOT NULL REFERENCES users (plex_id) ON DELETE CASCADE,
    kind     TEXT NOT NULL CHECK (kind IN ('all', 'section', 'show', 'movie')),
    key      INTEGER NOT NULL,          -- library id, show key or movie rating key (0 for 'all')
    PRIMARY KEY (plex_id, kind, key)
) WITHOUT ROWID;
ALTER TABLE users ADD COLUMN access_checked_at TEXT;   -- NULL = must sign in again to work it out
ALTER TABLE users ADD COLUMN access_summary TEXT;      -- e.g. "Teen Wolf, Supernatural", for /admin
