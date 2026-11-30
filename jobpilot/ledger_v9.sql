CREATE TABLE IF NOT EXISTS delivery_attempt (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    platform_job_id TEXT NOT NULL,
    material_sha256 TEXT NOT NULL CHECK (length(material_sha256) = 64),
    state TEXT NOT NULL CHECK (state IN ('running', 'delivered', 'failed')),
    stage TEXT CHECK (stage IS NULL OR stage IN ('materials', 'submit', 'reconcile')),
    reason TEXT,
    detail_json TEXT CHECK (detail_json IS NULL OR (json_valid(detail_json) AND json_type(detail_json) = 'object')),
    started_at INTEGER NOT NULL,
    finished_at INTEGER
) STRICT;

CREATE INDEX IF NOT EXISTS delivery_attempt_job ON delivery_attempt(platform, platform_job_id, started_at);
CREATE UNIQUE INDEX IF NOT EXISTS delivery_attempt_delivered ON delivery_attempt(platform, platform_job_id)
WHERE state = 'delivered';

WITH legacy AS (
    SELECT t.*, u.claimed_at AS materials_at, a.claimed_at AS submit_at,
           CASE WHEN a.evidence_json IS NOT NULL THEN NULL
                WHEN u.evidence_json IS NOT NULL THEN 'submit' ELSE 'materials' END AS stage
    FROM attempt t
    LEFT JOIN claim u ON (u.platform, u.platform_job_id, u.step) = (t.platform, t.platform_job_id, 'upload')
    LEFT JOIN claim a ON (a.platform, a.platform_job_id, a.step) = (t.platform, t.platform_job_id, 'apply')
    WHERE (SELECT user_version FROM pragma_user_version) = 8 AND (u.step IS NOT NULL OR a.step IS NOT NULL)
)
INSERT INTO delivery_attempt(platform, platform_job_id, material_sha256, state, stage, reason,
                             detail_json, started_at, finished_at)
SELECT platform, platform_job_id, material_sha256, iif(stage IS NULL, 'delivered', 'failed'), stage,
       CASE stage WHEN 'materials' THEN '材料交接后未取得确认' WHEN 'submit' THEN '材料已交接、申请未取得确认' END,
       json_object('source', 'migration_v9', 'platform_job_id', platform_job_id, 'stage', stage,
                   'judge', 'ledger_v9', 'url', NULL, 'evidence_path', 'evidence/',
                   'expected', '同岗材料与提交证据', 'observed', iif(stage IS NULL, '已有提交证据',
                        iif(stage = 'materials', '材料占位无证据', '有材料证据，无提交证据'))),
       coalesce(materials_at, submit_at), coalesce(submit_at, materials_at)
FROM legacy ORDER BY platform, platform_job_id;

PRAGMA user_version = 9;
