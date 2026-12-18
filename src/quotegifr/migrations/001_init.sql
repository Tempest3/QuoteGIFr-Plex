CREATE TABLE users (
    plex_id        INTEGER PRIMARY KEY,
    username       TEXT NOT NULL,
    thumb          TEXT,
    status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'denied')),
    is_admin       INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_login_at  TEXT
);

-- One row per playable item (movie or TV episode) known from Plex.
CREATE TABLE media (
    rating_key       INTEGER PRIMARY KEY,
    kind             TEXT NOT NULL CHECK (kind IN ('movie', 'episode')),
    library_id       INTEGER,
    title            TEXT NOT NULL,
    year             INTEGER,
    show_key         INTEGER,
    show_title       TEXT,
    season           INTEGER,
    episode          INTEGER,
    file_path        TEXT,            -- as Plex reports it; mapped via PATH_MAP at use time
    file_size        INTEGER,
    duration_ms      INTEGER,
    playable         INTEGER NOT NULL DEFAULT 1,
    plex_updated_at  INTEGER,
    sub_source       TEXT CHECK (sub_source IN ('plex', 'embedded')),
    sub_stream_id    INTEGER,         -- Plex stream id of the chosen track
    sub_stream_index INTEGER,         -- container stream index, for embedded extraction
    sub_codec        TEXT,
    sub_lang         TEXT,
    sub_hi           INTEGER,
    sub_status       TEXT NOT NULL DEFAULT 'pending'
                     CHECK (sub_status IN ('pending', 'indexed', 'none', 'error')),
    sub_error        TEXT,
    indexed_at       TEXT,
    updated_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX media_show ON media (show_key, season, episode);
CREATE INDEX media_status ON media (sub_status, sub_source);
CREATE INDEX media_library ON media (library_id);

CREATE TABLE sub_lines (
    id         INTEGER PRIMARY KEY,
    media_key  INTEGER NOT NULL REFERENCES media (rating_key) ON DELETE CASCADE,
    idx        INTEGER NOT NULL,
    start_ms   INTEGER NOT NULL,
    end_ms     INTEGER NOT NULL,
    text       TEXT NOT NULL,
    UNIQUE (media_key, idx)
);

CREATE VIRTUAL TABLE sub_fts USING fts5 (
    text,
    content = 'sub_lines',
    content_rowid = 'id',
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TRIGGER sub_lines_ai AFTER INSERT ON sub_lines BEGIN
    INSERT INTO sub_fts (rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER sub_lines_ad AFTER DELETE ON sub_lines BEGIN
    INSERT INTO sub_fts (sub_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER sub_lines_au AFTER UPDATE ON sub_lines BEGIN
    INSERT INTO sub_fts (sub_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO sub_fts (rowid, text) VALUES (new.id, new.text);
END;

-- A render is a recipe; the output file is only a cache (see notes §6b).
CREATE TABLE renders (
    id              TEXT PRIMARY KEY,         -- uuid4 hex, used in public URLs
    user_id         INTEGER REFERENCES users (plex_id) ON DELETE SET NULL,
    media_key       INTEGER NOT NULL,         -- no FK: recipe outlives a deleted media row
    start_ms        INTEGER NOT NULL,
    end_ms          INTEGER NOT NULL,
    recipe_json     TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'error')),
    error           TEXT,
    bytes           INTEGER,
    published_url   TEXT,
    created_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at     TEXT
);
CREATE INDEX renders_user ON renders (user_id, created_at);

CREATE TABLE kv (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
