-- Movies' original titles (e.g. "Le Fabuleux Destin d'Amélie Poulain"), so the title filter finds them too.
-- Clearing plex_updated_at makes the next sync re-read each movie's metadata once; subtitles whose
-- track hasn't changed are left as they are.
ALTER TABLE media ADD COLUMN original_title TEXT;
UPDATE media SET plex_updated_at = NULL WHERE kind = 'movie';
