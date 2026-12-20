-- People given titles with Plex's "Grant access" were stored as seeing "nothing" before those
-- shares were read (fixed in d3cf888). Their sessions stay valid, so they'd never be re-checked
-- until the weekly refresh: make them sign in again on their next visit.
UPDATE users SET access_checked_at = NULL WHERE access_summary = 'nothing';
