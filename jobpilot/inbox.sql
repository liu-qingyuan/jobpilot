ALTER TABLE todo RENAME TO previous_todo;

CREATE TABLE todo (
    id TEXT PRIMARY KEY,
    priority INTEGER NOT NULL CHECK (priority > 0),
    alias_id TEXT REFERENCES vacancy_alias(id),
    platform_id TEXT REFERENCES platform(id),
    label TEXT NOT NULL,
    prompt TEXT NOT NULL,
    link_text TEXT NOT NULL,
    CHECK ((alias_id IS NULL) <> (platform_id IS NULL))
) STRICT;

INSERT INTO todo (id, priority, alias_id, label, prompt, link_text)
SELECT id, 30, alias_id, label, prompt, '查看材料' FROM previous_todo;

DROP TABLE previous_todo;

INSERT INTO todo (id, priority, alias_id, label, prompt, link_text)
SELECT 'tide-contact', 10, alias_id, '首联结果核对', verification_step, '查看核对线索'
FROM vacancy_evidence WHERE alias_id = 'boss-tide'
UNION ALL
SELECT 'field-attachment', 40, alias_id, '附件核对', verification_step, '核对附件'
FROM vacancy_evidence WHERE alias_id = 'jobsdb-field'
ON CONFLICT (id) DO NOTHING;

INSERT INTO todo (id, priority, platform_id, label, prompt, link_text)
SELECT 'jobsdb-login', 20, id, '平台登录', '连接示例需要你登录。可在平台页查看连接状态。', '回到 JobsDB'
FROM platform WHERE id = 'jobsdb'
ON CONFLICT (id) DO NOTHING;
