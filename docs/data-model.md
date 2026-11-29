# 本地账本 · SQLite 草案

首版本机单用户、一个连续求职范围。时间为 UTC Unix 秒，计量为非负整数；连接启用外键，目标 SQLite ≥ 3.38（STRICT 表、JSON 函数与 unixepoch）。编号在本库内稳定，跨重启保持。事实与简历各行代表不可覆盖的版本。范围使用单调递增版本号，数据库只保留一份累计用量。

## 建表草案

```sql
PRAGMA foreign_keys = ON;

CREATE TABLE fact (
  id INTEGER PRIMARY KEY,
  origin TEXT NOT NULL CHECK(origin IN ('user','local')),
  content TEXT NOT NULL,
  confirmed_at INTEGER,
  producer TEXT, reviewer TEXT, acceptance_ref TEXT,
  CHECK(origin = 'user' OR confirmed_at IS NULL OR
        (producer IS NOT NULL AND reviewer IS NOT NULL AND producer <> reviewer
         AND length(trim(coalesce(acceptance_ref,''))) > 0))
) STRICT;

CREATE TABLE resume (
  id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL CHECK(length(sha256)=64),
  artifact_ref TEXT NOT NULL, confirmed_at INTEGER
) STRICT;

CREATE TABLE scope_version (
  version INTEGER PRIMARY KEY CHECK(version > 0),
  mode TEXT NOT NULL CHECK(mode IN ('active','paused','revoked')),
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
  resume_id INTEGER NOT NULL REFERENCES resume(id),
  rules_json TEXT NOT NULL CHECK(json_valid(rules_json)),
  cap_candidates INTEGER NOT NULL CHECK(cap_candidates >= 0),
  cap_tokens INTEGER NOT NULL CHECK(cap_tokens >= 0),
  cap_seconds INTEGER NOT NULL CHECK(cap_seconds >= 0),
  cap_outbound INTEGER NOT NULL CHECK(cap_outbound >= 0)
) STRICT;
CREATE TABLE scope_fact (
  version INTEGER NOT NULL REFERENCES scope_version(version),
  fact_id INTEGER NOT NULL REFERENCES fact(id),
  PRIMARY KEY(version, fact_id)
) STRICT;

CREATE TABLE budget_usage (
  id INTEGER PRIMARY KEY CHECK(id=1),
  candidates INTEGER NOT NULL CHECK(candidates >= 0),
  tokens INTEGER NOT NULL CHECK(tokens >= 0),
  seconds INTEGER NOT NULL CHECK(seconds >= 0),
  outbound INTEGER NOT NULL CHECK(outbound >= 0)
) STRICT;
INSERT INTO budget_usage VALUES (1,0,0,0,0);

CREATE TABLE vacancy (
  id INTEGER PRIMARY KEY,
  identity_key TEXT UNIQUE,
  company TEXT NOT NULL, title TEXT NOT NULL, region TEXT NOT NULL,
  identity_evidence TEXT,
  CHECK(identity_key IS NULL OR
        (length(trim(identity_key)) > 0 AND length(trim(coalesce(identity_evidence,''))) > 0))
) STRICT;
CREATE TABLE vacancy_alias (
  id INTEGER PRIMARY KEY, vacancy_id INTEGER NOT NULL REFERENCES vacancy(id),
  channel TEXT NOT NULL, platform_job_id TEXT NOT NULL, source_url TEXT NOT NULL,
  jd_hash TEXT NOT NULL, discovered_at INTEGER NOT NULL,
  UNIQUE(channel, platform_job_id), UNIQUE(id, vacancy_id, channel)
) STRICT;
CREATE INDEX alias_vacancy ON vacancy_alias(vacancy_id);

CREATE TABLE attempt (
  id TEXT PRIMARY KEY, vacancy_id INTEGER NOT NULL, alias_id INTEGER NOT NULL,
  channel TEXT NOT NULL, version INTEGER NOT NULL REFERENCES scope_version(version),
  frozen_json TEXT NOT NULL CHECK(json_valid(frozen_json)), started_at INTEGER NOT NULL,
  FOREIGN KEY(alias_id,vacancy_id,channel) REFERENCES vacancy_alias(id,vacancy_id,channel),
  UNIQUE(id,vacancy_id), UNIQUE(id,channel)
) STRICT;
CREATE INDEX attempt_by_job ON attempt(vacancy_id,started_at);
CREATE INDEX attempt_by_version ON attempt(version);

CREATE TABLE claim (
  id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, vacancy_id INTEGER NOT NULL,
  stage TEXT NOT NULL CHECK(stage IN ('FIRST','FINAL_SUBMIT','CV')),
  action TEXT NOT NULL CHECK(action IN ('contact','upload','apply','send_cv')),
  result TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK(result IN ('UNKNOWN','EVIDENCED')),
  claimed_at INTEGER NOT NULL,
  CHECK((stage='FIRST' AND action IN ('contact','upload','apply'))
    OR (stage='FINAL_SUBMIT' AND action='apply') OR (stage='CV' AND action='send_cv')),
  FOREIGN KEY(attempt_id,vacancy_id) REFERENCES attempt(id,vacancy_id),
  UNIQUE(vacancy_id,stage), UNIQUE(id,attempt_id)
) STRICT;
CREATE INDEX claim_unresolved ON claim(claimed_at) WHERE result='UNKNOWN';

CREATE TABLE receipt (
  id INTEGER PRIMARY KEY, claim_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
  channel TEXT NOT NULL, kind TEXT NOT NULL
    CHECK(kind IN ('message','upload_ack','application','attachment')),
  platform_ref TEXT NOT NULL CHECK(length(trim(platform_ref))>0),
  proof_json TEXT NOT NULL CHECK(json_valid(proof_json)), observed_at INTEGER NOT NULL,
  FOREIGN KEY(claim_id,attempt_id) REFERENCES claim(id,attempt_id),
  FOREIGN KEY(attempt_id,channel) REFERENCES attempt(id,channel),
  UNIQUE(channel,kind,platform_ref), UNIQUE(claim_id,kind)
) STRICT;

CREATE TABLE resource_lease (
  resource_key TEXT PRIMARY KEY, owner TEXT NOT NULL,
  generation INTEGER NOT NULL CHECK(generation > 0), expires_at INTEGER NOT NULL
) STRICT;
CREATE TABLE event (
  id INTEGER PRIMARY KEY, op_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
  vacancy_id INTEGER REFERENCES vacancy(id), version INTEGER REFERENCES scope_version(version),
  body_json TEXT NOT NULL CHECK(json_valid(body_json)), at INTEGER NOT NULL
) STRICT;
CREATE INDEX event_per_job ON event(vacancy_id,at,id);
CREATE INDEX event_per_scope ON event(version,id);
```

## 约束、防错与写入责任

| 约束或接口 | 防的是什么错 |
|---|---|
| 所有主键、非空、STRICT、外键 | 防止对象重号、计数为小数、缺关键绑定及引用不存在的记录。无级联删除，保留账本链。 |
| `AuthorizeScope` 追加 `max(version)+1`，同事务冻结 `scope_fact` | 防止修改旧版、重复引用同一事实。只有最大版本且 active、未到期可用。暂停、改签、恢复均追加；同版本快照禁止追加事实。 |
| `rules_json`、`frozen_json`、证明和事件 JSON 合法性 | 防损坏格式。领域入口还须验证结构和必填项；JSON 合法不能证明内容正确。规则含渠道/来源域名、地区、语言、方向、选择/排除词、允许变换与动作。尝试快照含目标、JD、事实和简历版本/摘要、消息或答案摘要、账号/会话、profile 及平台岗位号。 |
| `fact.origin`、确认时间、生产者与独立验收者不同、验收凭据；`resume.sha256` | 拒绝未独立验收的本地成果作为已确认事实。使用前复核验收凭据、已确认时间、版本适用性与实际文件摘要；纯字符串身份或长度不是验收。材料只能引用本版事实清单。 |
| `budget_usage.id=1`、计数与上限非负、同一行条件更新 | 防换版本清零、负数退款及四项中部分扣款。范围降额至低于已用时仍保留旧数，暂停新工作，用户可另签。 |
| `vacancy.identity_key UNIQUE` 与身份依据 | 防同一可信雇主招聘编号建立两个可首发的空缺。未核对的岗位可有空身份，用于发现；写入 claim 前必须已解决。 |
| `UNIQUE(channel,platform_job_id)`、别名复合外键 | 防重复采集、把甲岗的入口用于乙岗或把另一渠道的账号带进尝试；归并保留别名与原始 JD 摘要。 |
| `claim` 的阶段/动作组合、尝试复合外键、`UNIQUE(vacancy_id,stage)` | 防任意阶段名绕过首发、防串岗、防同岗换渠道再发。FIRST 涵盖各渠道第一项不可逆动作。后续阶段还需同一尝试的合格前序回执与渠道能力。 |
| `receipt` 类型、非空原生标识、两个外键和两组唯一键 | 防同一回执证实不同尝试、跨渠道搬用凭据及重复确认。平台没有独立编号时使用校验过的本次确认页证据指纹。不同证据类型只证明各自的事。 |
| `resource_lease.resource_key` 与递增代数 | 同一渠道或规范 profile 只有一个持有者，旧持有者续租/释放时的代数不符即拒绝。 |
| `event.op_key UNIQUE`、时间线与未决索引 | 资源预扣和事件在同一事务，一次操作重放不重复计量。索引让待核对列表、版本历史、按岗查证缩短读事务。 |

仅账本写入端可写数据库。范围、事实版本、简历版本、已冻结尝试、回执与事件按追加处理；人工更正追加新版/勘误事件。claim 只允许在验证器写入回执的同一事务内由 UNKNOWN 转 EVIDENCED。所有写入口拒绝直接更新占位身份、改写额度历史、删除占位、以日志代替回执。

## 四项一起预扣

每个命名参数绑定整数，并在入口校验范围；单位分别是候选槽、token、运行秒和不可逆动作次数。取最新版本和扣款必须在同一写事务内。先写唯一操作键，重复键且绑定参数相同才返回原记录；同键异参报冲突，两种情况均不重新授权执行。

```sql
UPDATE budget_usage AS u
SET candidates = candidates + :c, tokens = tokens + :t,
    seconds = seconds + :s, outbound = outbound + :o
WHERE u.id=1 AND min(:c,:t,:s,:o)>=0
  AND EXISTS (
    SELECT 1 FROM scope_version v
    WHERE v.version=:version AND v.version=(SELECT max(version) FROM scope_version)
      AND v.mode='active' AND v.expires_at>unixepoch()
      AND :c <= v.cap_candidates-u.candidates
      AND :t <= v.cap_tokens-u.tokens
      AND :s <= v.cap_seconds-u.seconds
      AND :o <= v.cap_outbound-u.outbound
  );
```

同一连接立即读取 `changes()`，必须为 1，否则回滚整笔事务。每个不可逆动作强制 `:o=1`，调用者不能自报为零。页读取、模型调用和运行时间段各自预扣可强制执行的上限；迭代器限制条数、模型限制输入加输出 token、运行器使用单调时钟截止时间。不能限制上界的调用不启动。不同渠道重叠的秒数按各任务相加；已提交预扣即计入累计，超时、崩溃或实际少用均不自动退款。
