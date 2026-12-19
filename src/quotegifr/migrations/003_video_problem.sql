-- Why a video can't be used (e.g. a truncated file), shown to users. NULL = fine.
ALTER TABLE media ADD COLUMN video_problem TEXT;
-- Re-fetch everything once so existing files get checked (subtitles are not re-downloaded).
UPDATE media SET plex_updated_at = -1;
