CREATE TABLE fact (
    id INTEGER PRIMARY KEY,
    grp TEXT NOT NULL,
    label TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE (grp, label)
) STRICT;
