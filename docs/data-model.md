# 本地账本 · SQLite v8

账本使用 SQLite STRICT 表和外键。本机时间按 UTC Unix 秒保存，次数为非负整数。平台页与岗位详情通过别名上的 `channel` 和 `platform_job_id` 定位同一岗位。动作账本的约束见[迁移 SQL](../jobpilot/ledger_v7.sql)。

| 表 | 主键 | 保存的事实 |
| --- | --- | --- |
| `authorization` | `platform, action` | `max_outbound` 为该动作的次数上限，`used_outbound` 为累计已用次数，`expires_at` 为到期时间。 |
| `attempt` | `platform, platform_job_id` | `material_sha256` 为第一次占位时提供的 64 位十六进制材料指纹，`created_at` 记录该次占位时间。 |
| `claim` | `platform, platform_job_id, step` | 前两列引用同岗尝试。`step` 取 `upload` 或 `apply`，`claimed_at` 记录首次占位时间，`evidence_json` 保存确认该步骤的平台证据。 |
| `jobsdb_description` | `alias_id` | 引用 `vacancy_alias.id`。`jd` 保存已读取的岗位全文，复读同一岗位时更新。 |
| `jobsdb_document` | `id` | 账户文档 UUID。`name` 为原文件名，`is_default` 和 `is_public` 分别记录默认徽标与对雇主可见的提示。`updated_at` 原样保存平台显示的时间，`fetched_at` 为本次抓取的 UTC Unix 秒。 |

## 授权与占位

`set_authorization` 首次建立授权，累计用量从零开始。续授权原位更新上限与到期时间。上限可以降至已用次数以下。未到期时有效余量为 `max(0, max_outbound - used_outbound)`，到期即为零。

`claim_step` 在一个 `BEGIN IMMEDIATE` 写事务内完成以下操作。

1. 核对岗位的材料指纹。再次使用已有尝试时，指纹必须与首次保存的值完全一致。
2. 核对同平台、同动作的授权尚未到期且还有余量。提交还须查到同岗已取证的上传占位。
3. 首次占位时建立尝试，写入当前步骤的空证据占位。主键冲突时拒绝重复发放动作权。
4. 按平台和动作有条件地将已用次数加一，条件包含有效期和剩余额度。同一连接立即读 `changes()`，仅当其为 1 时提交。

调用成功返回即取得一次动作权。任何一步失败均回滚本次尝试、占位与扣量。进程随后中断时，已提交的占位及其扣量继续保留。

## 证据与页面

`record_evidence` 接受含非空字符串 `platform_ref` 的 JSON 对象，向现有占位写入一次证据。以相同内容再次确认时返回原行，改变内容时拒绝。确认时保留原 `claimed_at`。平台内每个 `platform_ref` 只能引用一次，数据库表达式唯一索引同时约束上传和提交。

| 同岗步骤记录 | 页面状态 |
| --- | --- |
| 尚无占位 | 尚未上传或尚未申请 |
| 已占位，证据为 NULL | 上传结果未明或结果未明，不要重试 |
| 已有确认凭据 | 已上传并显示平台编号，或已提交并显示平台凭据 |

同岗具有上传和提交证据时显示「已送达」。只有提交证据时显示「未送达（本次未选简历）」，其余情况显示「未送达」。授权到期仅影响后续占位和有效余量。

## v6 升级

新库与旧库沿同一条迁移链路到达 v7。升级在写事务内删除旧回放账本并建立三张空表，保留 `fact`、`resume`、`vacancy`、`vacancy_alias`、`todo`、`vacancy_step`、`vacancy_completion`、`vacancy_evidence`、`platform` 和 `platform_list` 中的全部行。迁移成功才提交版本号，失败后可从原版本重试。

## v7 升级

v8 在同一写事务内建立两张 STRICT 表并推进版本号。已运行过岗位读取器的 v7 库保留原有 JD 表和全部全文。其他 v7 库从空 JD 表开始。简历库初始为空，首次成功同步后，按 UUID 更新文档并删除平台已移除的条目。已有授权、占位和证据继续保留。新库依次经过 v7 和 v8。[v8 迁移 SQL](../jobpilot/ledger_v8.sql)
