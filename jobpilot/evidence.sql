-- Sample facts for display. A matching receipt refers to this alias's sample reservation.
CREATE TABLE vacancy_evidence (
    alias_id TEXT PRIMARY KEY REFERENCES vacancy_alias(id),
    summary TEXT NOT NULL,
    verification_step TEXT NOT NULL,
    has_reservation INTEGER NOT NULL CHECK (has_reservation IN (0, 1)),
    has_matching_receipt INTEGER NOT NULL CHECK (has_matching_receipt IN (0, 1)),
    CHECK (has_matching_receipt <= has_reservation)
) STRICT;

INSERT INTO platform_list VALUES ('boss', '已打招呼'), ('jobsdb', '已发送简历')
ON CONFLICT (channel, name) DO NOTHING;

INSERT INTO vacancy VALUES
    ('tide', '汀岸科技（示例）', '数据分析师', '深圳（示例）'),
    ('field', '禾序研究（示例）', '运营分析师', '香港（示例）');

INSERT INTO vacancy_alias VALUES
    ('boss-tide', 'tide', 'boss', 'tide-001', '已打招呼',
     '岗位聚焦业务指标分析、数据报告和决策支持。',
     '本机预筛已通过（示例）。', 'sample-v1', '本次文字首联内容已确认',
     '本次首联已占位且缺对应回执。缺证明的旧成功标记仅供核对，请在原会话核对岗位、文字和发送时间。',
     '文字首联', '等待本次文字首联。', NULL),
    ('jobsdb-field', 'field', 'jobsdb', 'field-001', '已发送简历',
     '岗位聚焦运营指标跟踪、业务分析和研究报告。',
     '本机预筛已通过（示例）。', 'sample-v1', '已确认本次申请使用的示例简历版本',
     '核对同一申请的附件名称和接收凭据。',
     '提交申请', '等待本岗申请。', NULL);

INSERT INTO vacancy_step VALUES
    ('boss-tide', 1, '已发现', '已保留这个岗位的来源和要求。', 'past'),
    ('boss-tide', 2, '已匹配', '本机预筛已通过（示例）。', 'past'),
    ('boss-tide', 3, '已确认', '本次文字首联内容已确认。', 'past'),
    ('boss-tide', 4, '结果待核对', '本次首联已占位，发送结果不明。', 'current'),
    ('boss-tide', 5, '待核对', '缺对应回执，请到原会话核对本次文字消息。', 'current'),
    ('jobsdb-field', 1, '已发现', '已保存岗位来源和要求。', 'past'),
    ('jobsdb-field', 2, '已匹配', '本机预筛已通过（示例）。', 'past'),
    ('jobsdb-field', 3, '已确认', '已确认本次申请使用的示例简历版本。', 'past'),
    ('jobsdb-field', 4, '已完成', '平台回执确认本岗申请已提交。', 'past'),
    ('jobsdb-field', 5, '附件接收待核实', '请核对同一申请的附件接收凭据。', 'current');

INSERT INTO vacancy_evidence VALUES
    ('boss-tide', '首联结果待核对', '核对原会话里是否有本次消息。', 1, 0),
    ('jobsdb-field', '申请已提交、附件接收待核实', '申请已提交，核对附件是否被接收。', 1, 1);

INSERT INTO vacancy_completion VALUES
    ('jobsdb-field', '提交申请', 'JobsDB 示例申请提交回执确认本岗申请已提交。');
