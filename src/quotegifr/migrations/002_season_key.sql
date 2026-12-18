-- Season rating key, for season posters in the browse grid.
ALTER TABLE media ADD COLUMN season_key INTEGER;
-- Make the next sync re-fetch episode metadata to fill it in (subtitles are not re-downloaded:
-- the chosen track is unchanged).
UPDATE media SET plex_updated_at = -1 WHERE kind = 'episode';  -- never a real updatedAt (some items have none)
