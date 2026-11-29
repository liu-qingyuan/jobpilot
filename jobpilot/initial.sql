CREATE TABLE resume (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL
) STRICT;

CREATE TABLE platform (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    connection_example TEXT NOT NULL,
    contact_label TEXT NOT NULL,
    resume_id TEXT NOT NULL REFERENCES resume(id)
) STRICT;

CREATE TABLE platform_list (
    channel TEXT NOT NULL REFERENCES platform(id),
    name TEXT NOT NULL,
    PRIMARY KEY (channel, name)
) STRICT;

CREATE TABLE vacancy (
    id TEXT PRIMARY KEY,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    region TEXT NOT NULL
) STRICT;

CREATE TABLE vacancy_alias (
    id TEXT PRIMARY KEY,
    vacancy_id TEXT NOT NULL REFERENCES vacancy(id),
    channel TEXT NOT NULL,
    platform_job_id TEXT NOT NULL,
    list_name TEXT NOT NULL,
    summary TEXT NOT NULL,
    match_assessment TEXT NOT NULL,
    resume_id TEXT NOT NULL REFERENCES resume(id),
    material_status TEXT NOT NULL,
    verification_hint TEXT NOT NULL,
    current_goal TEXT NOT NULL,
    waiting_step TEXT NOT NULL,
    blocked_step TEXT,
    UNIQUE (channel, platform_job_id),
    FOREIGN KEY (channel, list_name) REFERENCES platform_list(channel, name)
) STRICT;

CREATE TABLE vacancy_step (
    alias_id TEXT NOT NULL REFERENCES vacancy_alias(id),
    position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 5),
    progress TEXT NOT NULL,
    note TEXT NOT NULL,
    tone TEXT NOT NULL,
    PRIMARY KEY (alias_id, position)
) STRICT;

CREATE TABLE vacancy_completion (
    alias_id TEXT NOT NULL REFERENCES vacancy_alias(id),
    goal TEXT NOT NULL,
    evidence TEXT NOT NULL CHECK (length(trim(evidence)) > 0),
    PRIMARY KEY (alias_id, goal)
) STRICT;

-- A single-job todo inherits its platform from its target alias.
CREATE TABLE todo (
    id TEXT PRIMARY KEY,
    alias_id TEXT NOT NULL REFERENCES vacancy_alias(id),
    label TEXT NOT NULL,
    prompt TEXT NOT NULL
) STRICT;

INSERT INTO resume VALUES ('sample-v1', '示例简历 · 第一版');

INSERT INTO platform VALUES
    ('boss', 'Boss 直聘', '已连接', '首联', 'sample-v1'),
    ('jobsdb', 'JobsDB', '需要你登录', '申请', 'sample-v1');

INSERT INTO platform_list VALUES ('boss', '已发现'), ('jobsdb', '已发现');

INSERT INTO vacancy VALUES
    ('shio', '汐见数据（示例）', '数据运营', '深圳（示例）'),
    ('cedar', '松间设计（示例）', '产品设计师', '香港（示例）');

INSERT INTO vacancy_alias VALUES
    ('boss-shio', 'shio', 'boss', 'shio-001', '已发现',
     '岗位聚焦运营数据整理、日常报表维护和指标复盘。',
     '等待读取岗位要求，再用示例简历进行本机比对。', 'sample-v1', '尚未准备',
     '根据平台上的岗位条目核对职位名称与要求。',
     '读取岗位要求', '等待工作台读取岗位要求。', NULL),
    ('jobsdb-cedar', 'cedar', 'jobsdb', 'cedar-001', '已发现',
     '岗位聚焦产品体验设计，参与需求梳理、交互原型和设计交付。',
     '本机预筛已通过（示例）。', 'sample-v1', '待你确认',
     '核对平台设置中的示例简历版本是否适用于本岗。',
     '确认材料', '等待工作台准备申请材料。', '确认这个岗位可以使用哪一版简历。');

INSERT INTO vacancy_step VALUES
    ('boss-shio', 1, '已发现', '已记录岗位条目，等待读取具体要求。', 'past'),
    ('boss-shio', 2, '未开始', '读取岗位要求后再进行本机预筛。', 'future'),
    ('boss-shio', 3, '未开始', '等匹配结果出来后再准备首联文字。', 'future'),
    ('boss-shio', 4, '未开始', '等待备料完成。', 'future'),
    ('boss-shio', 5, '未开始', '首联完成后再看平台回执。', 'future'),
    ('jobsdb-cedar', 1, '已发现', '已保存岗位条目及要求。', 'past'),
    ('jobsdb-cedar', 2, '已匹配', '本机预筛示例已通过。', 'past'),
    ('jobsdb-cedar', 3, '待你确认', '请确认这个岗位可以使用的简历版本。', 'current'),
    ('jobsdb-cedar', 4, '未开始', '等材料确认及平台登录后再申请。', 'future'),
    ('jobsdb-cedar', 5, '未开始', '提交后再核对平台回执。', 'future');

INSERT INTO todo VALUES
    ('cedar-material', 'jobsdb-cedar', '材料确认', '确认这个岗位可以使用哪一版简历。');
