-- R2 publishing state. published_url (from 001) is the public file URL once uploaded.
ALTER TABLE renders ADD COLUMN published_at TEXT;
ALTER TABLE renders ADD COLUMN publish_error TEXT;
ALTER TABLE renders ADD COLUMN publish_attempts INTEGER NOT NULL DEFAULT 0;
CREATE INDEX renders_unpublished ON renders (status, published_url);
