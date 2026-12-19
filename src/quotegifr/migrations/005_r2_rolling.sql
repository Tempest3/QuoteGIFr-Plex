-- Access tracking and a rolling R2 store.
--
-- A "hit" is someone fetching the clip's file: through gifs.<domain> (counted by the Cloudflare
-- Worker), through /r/{id}.{fmt} on this server, or by opening the share page while not being
-- the clip's creator. render_hits keeps one row per clip per UTC day, so totals per year, per
-- creator (renders.user_id) or per title (renders.media_key) can be summed later.
--
-- When R2 is full, the clips with the oldest COALESCE(last_hit_at, created_at) are taken off R2;
-- their row (the recipe) stays, so the clip is re-rendered and re-published when opened again.
ALTER TABLE renders ADD COLUMN hit_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE renders ADD COLUMN last_hit_at TEXT;
ALTER TABLE renders ADD COLUMN r2_evicted_at TEXT;   -- set while the clip is off R2 because of the cap

CREATE TABLE render_hits (
    render_id  TEXT NOT NULL REFERENCES renders (id) ON DELETE CASCADE,
    day        TEXT NOT NULL,                       -- YYYY-MM-DD (UTC)
    hits       INTEGER NOT NULL,
    PRIMARY KEY (render_id, day)
) WITHOUT ROWID;
CREATE INDEX render_hits_day ON render_hits (day);
CREATE INDEX renders_r2_lru ON renders (published_url, last_hit_at);
