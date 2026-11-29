# 六条业务合同的迁移落点

下表旧文件路径均相对 `get_jobs_upstream_sync`。接口名是新项目待实现的领域入口。现有的重复占位逻辑只做迁移对照，新渠道没有自行签发许可的入口。

| 旧项目合同及依据 | 新项目落点 | 丢失后的具体后果 |
|---|---|---|
| 1. 范围是一次有版本的授权。渠道/来源、地区/语言、方向与选排词、事实和简历版本、允许动作、四类预算与有效期一并冻结。变更、暂停、恢复和撤销不复活旧许可。见 `CONTEXT.md`「求职范围」。 | `AuthorizeScope` 追加 `scope_version` 与 `scope_fact`；`attempt.version/frozen_json` 冻结目标，只认可最新有效版本，所有版本共用累计用量。 | 用户刚撤回渠道许可，旧任务仍可能用旧简历执行，或靠改范围恢复已耗额度。 |
| 2. 候选数、模型 token、运行秒、不可逆外发次数累计受限。旧预算占位在 `WorkbenchScopePolicy.java:326-367`。 | `ReserveBudget` 在同一写事务条件更新 `budget_usage` 的四列，同一次操作写唯一 `event.op_key`；运行器执行预扣上限。 | 两个渠道同时读取最后一格余额，分别通过检查，累计外发或模型消耗超限。 |
| 3. 不可逆阶段先 claim，结果不明永不自动重投，只有对应回执才算送达。旧首击分散在 `WorkbenchService.java:624-729`、`BossContactEffect.java:121-162`、`scripts/jobsdb/jobsdb.py:978-1005`。 | 所有适配器经过 `ClaimStage`；事务内写 `claim.result='UNKNOWN'`，提交后至多一次动作。`RecordReceipt` 只收本岗、本次、对应类型凭据。申请和附件分别展示。 | 点击后崩溃会造成二次披露；一条招呼语可能被误记为已送达 CV。 |
| 4. 只用用户确认事实或独立验收通过的本地成果。见 `CONTEXT.md`「候选匹配」「单岗核准包」。 | `FreezeMaterials` 核验 `scope_fact`、`fact.origin/confirmed_at/reviewer/acceptance_ref` 与选中 `resume.id/sha256`，将引用冻入 `attempt.frozen_json`。 | 模型推测的熟练度、未做过的项目、变造的年限或公司会写进申请。 |
| 5. 一个空缺一个全局身份，一个渠道取得首发。旧同岗去重主要按规范化 URL，见 `WorkbenchService.java:526-540,957-977`。 | `ResolveVacancy` 用 `vacancy.identity_key` 归并 `vacancy_alias`；不确定转待办。各渠道第一项不可逆动作统一取 `stage='FIRST'`，由 `UNIQUE(vacancy_id,stage)` 仲裁。 | 不同平台 URL 指向同岗时，同一用户向同一招聘方发两次。 |
| 6. 浏览器 profile 独占，冲突报错，不自动杀用户进程。`PlaywrightManager.java:116-118` 绑定 cwd 下的 browser-data；`PlatformLogin.java:25` 给出 PROFILE_IN_USE；JobsDB 有 `scripts/jobsdb/jobsdb.py:656-660` 的 run.lock。 | `AcquireResources` 联合占有 `resource_lease` 渠道键与规范 profile 路径键、代数令牌和 OS 文件锁。发现浏览器冲突后保留原进程。 | 两个写者共用登录态，可能用错账号、破坏 profile 或误关用户浏览器。 |

旧工作台的 `WorkbenchRunner.java:39-41` 使用 AtomicBoolean busy 与 newSingleThreadExecutor，`WorkbenchRunner.java:98-104` 用 runner.lock 独占数据目录。新架构把独占缩小到写入服务和实际共享资源；首发及预算保护由数据库承担。
