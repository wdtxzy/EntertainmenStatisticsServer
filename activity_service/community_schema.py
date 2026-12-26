"""Community tables share the service's transaction and backup boundary."""

SCHEMA = """
BEGIN;
CREATE TABLE IF NOT EXISTS community_origin (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), lineage BLOB NOT NULL
);
INSERT OR IGNORE INTO community_origin VALUES(1,randomblob(16));
CREATE TABLE IF NOT EXISTS community_content (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 account_id INTEGER NOT NULL REFERENCES users(id),
 parent_id INTEGER REFERENCES community_content(id),
 kind TEXT NOT NULL CHECK(kind IN ('film','music','book','thought','comment')),
 title TEXT, body TEXT NOT NULL, rating INTEGER CHECK(rating BETWEEN 1 AND 5),
 item TEXT CHECK(json_valid(item) OR item IS NULL),
 state TEXT NOT NULL DEFAULT 'visible'
   CHECK(state IN ('visible','reported','hidden','removed','deleted')),
 version INTEGER NOT NULL DEFAULT 1,
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
 CHECK((kind='comment')=(parent_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS community_feed ON community_content(parent_id,id DESC);
CREATE INDEX IF NOT EXISTS community_owner ON community_content(account_id,id DESC);
CREATE INDEX IF NOT EXISTS community_kind ON community_content(kind,id DESC);

CREATE TABLE IF NOT EXISTS community_likes (
 account_id INTEGER NOT NULL REFERENCES users(id),
 content_id INTEGER NOT NULL REFERENCES community_content(id),
 PRIMARY KEY(content_id,account_id)
);
CREATE INDEX IF NOT EXISTS community_my_likes ON community_likes(account_id);
CREATE TABLE IF NOT EXISTS community_blocks (
 account_id INTEGER NOT NULL REFERENCES users(id),
 blocked_id INTEGER NOT NULL REFERENCES users(id),
 PRIMARY KEY(account_id,blocked_id), CHECK(account_id<>blocked_id)
);
CREATE TABLE IF NOT EXISTS community_terms (
 account_id INTEGER NOT NULL REFERENCES users(id),
 version INTEGER NOT NULL, accepted_at INTEGER NOT NULL,
 PRIMARY KEY(account_id,version)
);
CREATE TABLE IF NOT EXISTS community_mutes (
 account_id INTEGER PRIMARY KEY REFERENCES users(id),
 until_at INTEGER NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS community_reports (
 id INTEGER PRIMARY KEY,
 account_id INTEGER NOT NULL REFERENCES users(id),
 target_type TEXT NOT NULL CHECK(target_type IN ('post','comment','user','appeal')),
 target_id INTEGER NOT NULL, version INTEGER NOT NULL,
 reason TEXT NOT NULL, detail TEXT, created_at INTEGER NOT NULL, closed_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS community_open_report
 ON community_reports(target_type,target_id,version,account_id) WHERE closed_at IS NULL;
CREATE INDEX IF NOT EXISTS community_queue ON community_reports(closed_at,id);
CREATE TABLE IF NOT EXISTS community_actions (
 id INTEGER PRIMARY KEY, account_id INTEGER REFERENCES users(id),
 target_type TEXT NOT NULL, target_id INTEGER NOT NULL,
 action TEXT NOT NULL, reason TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS community_deletions (
 id INTEGER PRIMARY KEY, content_id INTEGER UNIQUE REFERENCES community_content(id),
 deleted_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS community_rates (
 account_id INTEGER NOT NULL REFERENCES users(id), action TEXT NOT NULL,
 bucket INTEGER NOT NULL, hits INTEGER NOT NULL,
 PRIMARY KEY(account_id,action)
);
CREATE TABLE IF NOT EXISTS community_hot (
 account_id INTEGER NOT NULL REFERENCES users(id), filter TEXT NOT NULL,
 snapshot TEXT NOT NULL, ids TEXT NOT NULL, expires_at INTEGER NOT NULL,
 PRIMARY KEY(account_id,filter)
);
COMMIT;
"""
