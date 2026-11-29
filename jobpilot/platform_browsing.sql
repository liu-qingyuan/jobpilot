-- Platform settings describe sample capabilities only.
ALTER TABLE platform ADD COLUMN supported_actions TEXT NOT NULL DEFAULT '';
ALTER TABLE platform ADD COLUMN restricted_actions TEXT NOT NULL DEFAULT '';
ALTER TABLE platform ADD COLUMN budget_example TEXT NOT NULL DEFAULT '';
ALTER TABLE platform ADD COLUMN automatic_application TEXT NOT NULL DEFAULT '未启用（只读）';

UPDATE platform SET
    supported_actions = '读取岗位、发送文字首联、双方互相打过招呼后发送简历',
    restricted_actions = '正式申请不支持',
    budget_example = '读取 20 个／已用 3 · 文字首联 10 次／已用 2 · 简历发送 5 次／已用 0'
WHERE id = 'boss';
UPDATE platform SET
    supported_actions = '读取岗位、单岗申请（内含简历）',
    restricted_actions = '打招呼和独立发送简历不支持',
    budget_example = '读取 20 个／已用 2 · 投递 3 次／已用 1'
WHERE id = 'jobsdb';

INSERT INTO resume VALUES ('not-applicable', '不适用');
INSERT INTO platform (
    id, name, connection_example, contact_label, resume_id,
    supported_actions, restricted_actions, budget_example, automatic_application
) VALUES (
    'offertoday', 'OfferToday', '只读可用', '首联', 'not-applicable',
    '读取公开岗位', '首联、简历发送与申请均关闭', '读取 20 个／已用 1 · 外发 0 次', '不可用'
);

-- Keep previous list references and explicitly select the lists shown on each platform.
ALTER TABLE platform_list ADD COLUMN display_order INTEGER;
INSERT INTO platform_list (channel, name, display_order) VALUES
    ('boss', '已发现', 1),
    ('boss', '已打招呼', 2),
    ('boss', '已发送简历', 3),
    ('boss', '简历不匹配', 4),
    ('jobsdb', '已发现', 1),
    ('jobsdb', '已发送简历', 2),
    ('jobsdb', '简历不匹配', 3),
    ('offertoday', '已发现', 1),
    ('offertoday', '简历不匹配', 2)
ON CONFLICT (channel, name) DO UPDATE SET display_order = excluded.display_order;

INSERT INTO vacancy VALUES
    ('kita', '北屿资本（示例）', '研究助理', '深圳（示例）'),
    ('naze', '南泽物流（示例）', '数据专员', '香港（示例）'),
    ('isle', '青屿信息（示例）', '软件工程师', '香港（示例）');

INSERT INTO vacancy_alias VALUES
    ('boss-kita', 'kita', 'boss', 'kita-001', '简历不匹配',
     '岗位聚焦行业资料整理、公司研究和报告支持。',
     '本机预筛判断示例简历与岗位要求差距较大（示例）。', 'sample-v1', '无需备料',
     '可在本机核对预筛使用的岗位要求与示例简历。',
     '完成预筛', '等待本机预筛。', NULL),
    ('jobsdb-naze', 'naze', 'jobsdb', 'naze-001', '简历不匹配',
     '岗位聚焦物流数据维护、报表编制和异常核对。',
     '本机预筛判断示例简历与岗位要求差距较大（示例）。', 'sample-v1', '无需备料',
     '可在本机核对预筛使用的岗位要求与示例简历。',
     '完成预筛', '等待本机预筛。', NULL),
    ('offertoday-isle', 'isle', 'offertoday', 'isle-001', '已发现',
     '岗位聚焦软件功能开发、测试和维护。',
     '等待读取公开岗位要求，再进行本机预筛。', 'not-applicable', '尚未准备',
     '可核对公开岗位条目的职位名称和说明。',
     '读取岗位要求', '等待工作台读取岗位要求。', NULL);

INSERT INTO vacancy_completion VALUES
    ('boss-kita', '完成预筛', '完成范围仅为本机预筛。示例简历与岗位要求差距较大，无需继续跟进。'),
    ('jobsdb-naze', '完成预筛', '完成范围仅为本机预筛。示例简历与岗位要求差距较大，无需继续跟进。');

INSERT INTO vacancy_step VALUES
    ('boss-kita', 1, '已发现', '已记录岗位来源和要求。', 'past'),
    ('boss-kita', 2, '匹配度低', '本机预筛判断示例简历与岗位要求差距较大。', 'past'),
    ('boss-kita', 3, '不用继续', '本机预筛已完成，无需备料。', 'future'),
    ('boss-kita', 4, '不用继续', '无需进行文字首联。', 'future'),
    ('boss-kita', 5, '不用继续', '无需核对回执。', 'future'),
    ('jobsdb-naze', 1, '已发现', '已记录岗位来源和要求。', 'past'),
    ('jobsdb-naze', 2, '匹配度低', '本机预筛判断示例简历与岗位要求差距较大。', 'past'),
    ('jobsdb-naze', 3, '不用继续', '本机预筛已完成，无需备料。', 'future'),
    ('jobsdb-naze', 4, '不用继续', '无需准备申请。', 'future'),
    ('jobsdb-naze', 5, '不用继续', '无需核对回执。', 'future'),
    ('offertoday-isle', 1, '已发现', '已记录公开岗位条目的示例。', 'past'),
    ('offertoday-isle', 2, '未开始', '等待读取具体岗位要求。', 'future'),
    ('offertoday-isle', 3, '未开始', '等待读取与预筛。', 'future'),
    ('offertoday-isle', 4, '平台只读', '首联、简历发送与申请均关闭。', 'future'),
    ('offertoday-isle', 5, '不用继续', '本平台仅展示读取与本机预筛进度。', 'future');
