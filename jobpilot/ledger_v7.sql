DROP TABLE IF EXISTS receipt;
DROP TABLE IF EXISTS claim;
DROP TABLE IF EXISTS attempt;
DROP TABLE IF EXISTS event;
DROP TABLE IF EXISTS scope_fact;
DROP TABLE IF EXISTS scope_version;
DROP TABLE IF EXISTS budget_usage;
DROP TABLE IF EXISTS channel_capability;

CREATE TABLE authorization (
    platform TEXT NOT NULL CHECK (length(trim(platform)) > 0),
    action TEXT NOT NULL CHECK (length(trim(action)) > 0),
    max_outbound INTEGER NOT NULL CHECK (max_outbound >= 0),
    used_outbound INTEGER NOT NULL DEFAULT 0 CHECK (used_outbound >= 0),
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (platform, action)
) STRICT;

CREATE TABLE attempt (
    platform TEXT NOT NULL CHECK (length(trim(platform)) > 0),
    platform_job_id TEXT NOT NULL CHECK (length(trim(platform_job_id)) > 0),
    material_sha256 TEXT NOT NULL CHECK (length(material_sha256) = 64),
    created_at INTEGER NOT NULL,
    PRIMARY KEY (platform, platform_job_id)
) STRICT;

CREATE TABLE claim (
    platform TEXT NOT NULL,
    platform_job_id TEXT NOT NULL,
    step TEXT NOT NULL CHECK (step IN ('upload', 'apply')),
    evidence_json TEXT CHECK (evidence_json IS NULL OR (json_valid(evidence_json) AND json_type(evidence_json) = 'object')),
    claimed_at INTEGER NOT NULL,
    PRIMARY KEY (platform, platform_job_id, step),
    FOREIGN KEY (platform, platform_job_id) REFERENCES attempt (platform, platform_job_id)
) STRICT;

CREATE UNIQUE INDEX claim_platform_ref ON claim (platform, json_extract(evidence_json, '$.platform_ref'))
WHERE evidence_json IS NOT NULL AND json_extract(evidence_json, '$.platform_ref') IS NOT NULL;
