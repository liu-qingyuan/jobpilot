ALTER TABLE vacancy ADD COLUMN identity_key TEXT;
ALTER TABLE vacancy ADD COLUMN identity_evidence TEXT;
CREATE UNIQUE INDEX vacancy_identity ON vacancy(identity_key);

ALTER TABLE resume ADD COLUMN sha256 TEXT;
ALTER TABLE resume ADD COLUMN artifact_ref TEXT;
ALTER TABLE resume ADD COLUMN confirmed_at INTEGER;

CREATE UNIQUE INDEX vacancy_alias_identity ON vacancy_alias(id, vacancy_id, channel);

CREATE TABLE scope_version (
    version INTEGER PRIMARY KEY CHECK (version > 0),
    mode TEXT NOT NULL CHECK (mode IN ('active', 'paused', 'revoked')),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    resume_id TEXT NOT NULL REFERENCES resume(id),
    rules_json TEXT NOT NULL CHECK (json_valid(rules_json) AND json_type(rules_json) = 'object'),
    cap_candidates INTEGER NOT NULL CHECK (cap_candidates >= 0),
    cap_tokens INTEGER NOT NULL CHECK (cap_tokens >= 0),
    cap_seconds INTEGER NOT NULL CHECK (cap_seconds >= 0),
    cap_outbound INTEGER NOT NULL CHECK (cap_outbound >= 0)
) STRICT;

CREATE TABLE budget_usage (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    candidates INTEGER NOT NULL CHECK (candidates >= 0),
    tokens INTEGER NOT NULL CHECK (tokens >= 0),
    seconds INTEGER NOT NULL CHECK (seconds >= 0),
    outbound INTEGER NOT NULL CHECK (outbound >= 0)
) STRICT;
INSERT INTO budget_usage VALUES (1, 0, 0, 0, 0);

CREATE TABLE attempt (
    id TEXT PRIMARY KEY,
    vacancy_id TEXT NOT NULL,
    alias_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    version INTEGER NOT NULL REFERENCES scope_version(version),
    frozen_json TEXT NOT NULL CHECK (
        json_valid(frozen_json) AND json_type(frozen_json) = 'object'
        AND json_type(frozen_json, '$.platform_job_id') IS 'text'
        AND json_type(frozen_json, '$.channel') IS 'text'
        AND json_type(frozen_json, '$.resume_id') IS 'text'
        AND json_type(frozen_json, '$.resume_sha256') IS 'text'
        AND json_type(frozen_json, '$.jd_hash') IS 'text'
        AND json_type(frozen_json, '$.account_ref') IS 'text'
        AND json_type(frozen_json, '$.profile_ref') IS 'text'
    ),
    started_at INTEGER NOT NULL,
    FOREIGN KEY (alias_id, vacancy_id, channel) REFERENCES vacancy_alias(id, vacancy_id, channel),
    UNIQUE (id, vacancy_id),
    UNIQUE (id, channel)
) STRICT;
CREATE INDEX attempt_by_job ON attempt(vacancy_id, started_at);
CREATE INDEX attempt_by_version ON attempt(version);

CREATE TABLE claim (
    id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL,
    vacancy_id TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('FIRST', 'FINAL_SUBMIT', 'CV')),
    action TEXT NOT NULL CHECK (action IN ('contact', 'upload', 'apply', 'send_cv')),
    result TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (result IN ('UNKNOWN', 'EVIDENCED')),
    claimed_at INTEGER NOT NULL,
    CHECK ((stage = 'FIRST' AND action IN ('contact', 'upload', 'apply'))
        OR (stage = 'FINAL_SUBMIT' AND action = 'apply') OR (stage = 'CV' AND action = 'send_cv')),
    FOREIGN KEY (attempt_id, vacancy_id) REFERENCES attempt(id, vacancy_id),
    UNIQUE (vacancy_id, stage),
    UNIQUE (id, attempt_id)
) STRICT;
CREATE INDEX claim_unresolved ON claim(claimed_at) WHERE result = 'UNKNOWN';

CREATE TABLE receipt (
    id INTEGER PRIMARY KEY,
    claim_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('message', 'upload_ack', 'application', 'attachment')),
    platform_ref TEXT NOT NULL CHECK (length(trim(platform_ref)) > 0),
    proof_json TEXT NOT NULL CHECK (json_valid(proof_json)),
    observed_at INTEGER NOT NULL,
    FOREIGN KEY (claim_id, attempt_id) REFERENCES claim(id, attempt_id),
    FOREIGN KEY (attempt_id, channel) REFERENCES attempt(id, channel),
    UNIQUE (channel, kind, platform_ref),
    UNIQUE (claim_id, kind)
) STRICT;

CREATE TABLE event (
    id INTEGER PRIMARY KEY,
    op_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    vacancy_id TEXT REFERENCES vacancy(id),
    version INTEGER REFERENCES scope_version(version),
    body_json TEXT NOT NULL CHECK (json_valid(body_json)),
    at INTEGER NOT NULL
) STRICT;
CREATE INDEX event_per_job ON event(vacancy_id, at, id);
CREATE INDEX event_per_scope ON event(version, id);

CREATE TABLE channel_capability (
    channel TEXT NOT NULL REFERENCES platform(id),
    capability TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    acceptance_ref TEXT,
    PRIMARY KEY (channel, capability),
    CHECK (enabled = 0 OR length(trim(coalesce(acceptance_ref, ''))) > 0)
) STRICT;
INSERT INTO channel_capability VALUES
    ('jobsdb', 'apply_single', 0, NULL),
    ('boss', 'contact_text', 0, NULL),
    ('jobsdb', 'read_bounded', 1, 'docs/platform-facts.md#jobsdb');
