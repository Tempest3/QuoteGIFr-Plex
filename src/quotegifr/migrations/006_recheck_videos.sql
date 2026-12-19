-- The damage check now also catches files whose beginning is blank (an unfinished download that
-- reserved the full size). Re-fetch everything once so existing files are checked again
-- (reads a few KB per file; subtitles are not re-downloaded).
UPDATE media SET plex_updated_at = -1;
