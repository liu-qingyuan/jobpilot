-- v7 的真实岗位读取器可能已经创建此表并保存了 JD。
CREATE TABLE IF NOT EXISTS jobsdb_description (
    alias_id TEXT PRIMARY KEY REFERENCES vacancy_alias(id),
    jd TEXT NOT NULL
) STRICT;

CREATE TABLE jobsdb_document (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    is_default INTEGER NOT NULL CHECK (is_default IN (0, 1)),
    is_public INTEGER NOT NULL CHECK (is_public IN (0, 1)),
    updated_at TEXT NOT NULL,
    fetched_at INTEGER NOT NULL
) STRICT;

PRAGMA user_version = 8;
