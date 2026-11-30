# 工作流与仓库约定

2026-11-30：本页记录当日的仓库、任务发布和实施约定；产品范围见[产品决策](product-decisions.md)，交流及授权偏好见[用户偏好](user-preferences.md)。

## 仓库与任务发布

- 2026-11-30：建立公开仓库 [liu-qingyuan/jobpilot](https://github.com/liu-qingyuan/jobpilot)，分支为 `main`，首次提交为 [`7f36cb9`](https://github.com/liu-qingyuan/jobpilot/commit/7f36cb9)，内容为 Phase 0 原型与规格。
- 2026-11-30：规划由 `to-spec-lqy` 产出父规格 [#1《Spec: 本地只读工作台（M1）》](https://github.com/liu-qingyuan/jobpilot/issues/1)，由 `to-tickets-lqy` 产出任务单 [#3](https://github.com/liu-qingyuan/jobpilot/issues/3) 至 [#6](https://github.com/liu-qingyuan/jobpilot/issues/6)；两类产物均由 publisher 发布，带 `ready-for-agent` 标签。

| 日期 | 任务单 | 依赖 |
| --- | --- | --- |
| 2026-11-30 | [#3 冷启动后走通两岗与材料待办](https://github.com/liu-qingyuan/jobpilot/issues/3) | 无 |
| 2026-11-30 | [#4 核对首联与申请证据，统一岗位状态](https://github.com/liu-qingyuan/jobpilot/issues/4) | [#3](https://github.com/liu-qingyuan/jobpilot/issues/3) |
| 2026-11-30 | [#5 按平台浏览岗位分类和只读设置](https://github.com/liu-qingyuan/jobpilot/issues/5) | [#3](https://github.com/liu-qingyuan/jobpilot/issues/3) |
| 2026-11-30 | [#6 从工作台定位四条待办并走查完整样本](https://github.com/liu-qingyuan/jobpilot/issues/6) | [#4](https://github.com/liu-qingyuan/jobpilot/issues/4) 与 [#5](https://github.com/liu-qingyuan/jobpilot/issues/5) |

## 实施、门禁与测试

- 2026-11-30：实施流程约定使用 `implement-spec-subagent-lqy`，主线程为唯一整合者；这是流程约定，不表示当日已启动实施。实施须有用户明确授权，规划确认不等于实施授权。参见[用户偏好](user-preferences.md)。
- 2026-11-30：Feature 记录门禁在规划时暂缓，当时尚无真实能力与通过的测试。#6 交付时已启用，见下方交付记录。[Feature 记录约定](../docs/agents/feature-docs.md)
- 2026-11-30：用户确认测试接缝为页面层，使用 Flask 测试客户端；这是测试方案约定，不表示测试已通过。

## 项目约定

- 2026-11-30：GitHub Issues 为唯一任务入口，PR 不进入 triage 或 Ralph。来源：[任务入口约定](../docs/agents/issue-tracker.md)。
- 2026-11-30：triage 标签限定为 `needs-triage`、`needs-info`、`ready-for-agent`、`ready-for-human`、`wontfix`。来源：[标签约定](../docs/agents/triage-labels.md)。
- 2026-11-30：领域文档采用单 context，约定根目录 `GLOSSARY.md` 与 `docs/adr/` 为领域术语及决策记录位置。来源：[领域文档约定](../docs/agents/domain.md)。
- 2026-11-30：项目文档使用中文。参见[用户偏好](user-preferences.md)。

## 交付记录

- **2026-11-30**　[#3 冷启动后走通两岗与材料待办](https://github.com/liu-qingyuan/jobpilot/issues/3)已交付，提交为 [`3082367dc867a5c7b627141f285cdc07c5703021`](https://github.com/liu-qingyuan/jobpilot/commit/3082367dc867a5c7b627141f285cdc07c5703021)，全量 pytest 13 项通过。同一数据目录重启后，两个岗位链接保持稳定，仍为两岗一待办。常规真实浏览器会话的进程级网络流量待观测。现有样本均为合成数据，实站登录、真实岗位与平台回执待验证。
- **2026-11-30**　#4 已交付并关闭。Boss 直聘展示首联结果待核对，JobsDB 分开展示申请提交依据和附件接收核对线索。默认样本从两岗一条待办增为四岗一条待办，SQLite 自动升级至 schema v2。全量 pytest 18 项通过，覆盖同一岗位别名的证据切换、v1 数据保留及重启。实站登录、真实岗位、平台回执及真实浏览器会话的进程级网络流量待验证。七岗四待办的整体验收由 #6 跟进。[代码提交 `2c7075c5e10504f363726c22b51e70c55fa19994`](https://github.com/liu-qingyuan/jobpilot/commit/2c7075c5e10504f363726c22b51e70c55fa19994) · [#4 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/4#issuecomment-7261442487)
- **2026-11-30**　#5 已交付并关闭。首页新增 OfferToday 入口和置灰的官网卡，三平台按能力显示岗位列表与只读设置。默认七岗按 Boss 直聘、JobsDB、OfferToday 顺序为 3/3/1，待跟进为 2/1/1。SQLite 升至 schema v3，增加 5 列、0 张表。全量 pytest 34 项通过，另验证了迁移失败回滚、Chrome 窄屏单列及青屿信息详情就地展开。实站登录、真实岗位、平台回执和应用进程及浏览器会话的回环外流量待验证。七岗四条待办及冷启动、重启的整体验收由 #6 承接。[代码提交 `d2b79a1ef703e3269de859463aa0173ad69f1d22`](https://github.com/liu-qingyuan/jobpilot/commit/d2b79a1ef703e3269de859463aa0173ad69f1d22) · [#5 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/5#issuecomment-7261605387)
- **2026-11-30**　#6 已交付并关闭，M1 四张票均已关闭，父规格 #1 验收通过并关闭。全量 pytest 45 项通过，SQLite 升至 schema v4，旧库升级保留记录，注入迁移失败后可回滚并重试。真实进程冷启动、同目录重启各走查七岗四待办，原岗位别名链接保持稳定。应用与浏览器会话观测到的回环外请求为 0。Feature 门禁已启用，`core.hooksPath` 为 `.feature-docs/hooks`，`local-workbench` 记录为 `fresh`。现有材料为合成样本，实站读取、登录、发送和真实回执留待后续验收。[代码提交 `e9700acd91c1cba40598bdf8e3054b27f6d29760`](https://github.com/liu-qingyuan/jobpilot/commit/e9700acd91c1cba40598bdf8e3054b27f6d29760) · [#6 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/6#issuecomment-7261777262) · [M1 验收证据](https://github.com/liu-qingyuan/jobpilot/issues/1#issuecomment-7261784200) · [Feature 记录](../docs/features/local-workbench.md)
- **2026-11-30**　M4 已交付，加入本机账本、JobsDB 有界只读回放与单岗核准包、单岗申请回放，以及公共资料本地导入和只读展示。SQLite 升至 schema v6，全量 pytest 240 项通过。已用合成冻结样本与假适配器验证账本占位与回执、读取断点与续读、核准包冻结、上传与提交回执判定，以及公共资料导入与展示。实站读取和真实回执未验证，真实登录、简历上传和申请均未执行过，生产写能力默认关闭。代码提交哈希可用 `git log -1 --format=%H -S 'M4 已交付' -- wiki/workflow.md` 查询。[Feature 记录](../docs/features/local-workbench.md)
- **2026-11-30**　[#9 v7 占位、证据与岗位状态](https://github.com/liu-qingyuan/jobpilot/issues/9) 交付三表账本，退役核准包与冻结回放写入口。全量 pytest 172 项通过，含原样保留的 45 项页面回归。测试验证扣量失败整笔回滚、双连接争额仅一方成功、v6 十张保留表逐值一致，以及两页证据和余量一致。投递命令、真实 JobsDB 与管理台写入分别由 #10、#11、#13 承接。[代码提交 `1dc5e850848fd159cd3bde83c6cc88fb4ac5b4a3`](https://github.com/liu-qingyuan/jobpilot/commit/1dc5e850848fd159cd3bde83c6cc88fb4ac5b4a3)
- **2026-11-30**　[#10 一个可重开且不重投的 apply 命令](https://github.com/liu-qingyuan/jobpilot/issues/10) 加入单岗投递入口、上传和提交判定及数据目录运行锁。全量 pytest 232 项通过，其中 45 项为原页面回归。合成来源与真实 SQLite 覆盖三个进程中断窗口、两步材料变化与重开、进程争锁和页面状态投影。真实来源由 #11 接入，管理台由 #13 复用入口。[Feature 记录](../docs/features/local-workbench.md)
- **2026-11-30**　[#11 真实 JobsDB 岗位与单岗投递，第一阶段](https://github.com/liu-qingyuan/jobpilot/issues/11) 接入可见 Chromium、本机持久 profile、限时读取及按岗入库，退役冻结回放。全量 pytest 192 项通过，含 45 项原页面回归。现场安全验证等待 300 秒后停止，读取、新增和跳过均为 0。真实岗位在平台页与详情页的验收待完成。#11 仍开放，剩余真实投递源和真实提交。[Feature 记录](../docs/features/local-workbench.md)
- **2026-11-30**　[#11 第一阶段现场复核](https://github.com/liu-qingyuan/jobpilot/issues/11) 将人工等待改为可配，并为 profile 占用增加限时重试。用固定目录 `/tmp/jobpilot-live` 访问香港站列表，安全验证等待 600 秒到期，命令退出 1，原窗口保留。读取 0、新增 0、跳过 0。平台页返回 200，只有 3 个 JobsDB 样本。全量 pytest 202 项通过，其中页面回归 45 项。#11 仍开放，真实岗位 DOM、入库与详情展示待核对，投递源与真实提交待办。[现场观察](../docs/platform-facts.md#2026-11-30-现场观察) · [Feature 记录](../docs/features/local-workbench.md)
- **2026-11-30**　#11 第一阶段切换到正式 Google Chrome 158.0.8127.37。UTC+8 07:33–07:37，列表三次返回 HTTP 403 和 `cf-mitigated: challenge`。未观察到人工验证通过，等待期间页面关闭，命令退出 1。读取 0、新增 0、跳过 0。平台页返回 200，仍为 3 个样本。全量 pytest 212 项通过，其中原页面回归 45 项。#11 仍开放，真实岗位 DOM、入库和详情页仍待核对。[Issue #11](https://github.com/liu-qingyuan/jobpilot/issues/11) · [现场观察](../docs/platform-facts.md#2026-11-30-现场观察) · [Feature 记录](../docs/features/local-workbench.md)
- **2026-11-30**　[#11 第一阶段直连复核](https://github.com/liu-qingyuan/jobpilot/issues/11) 用独立直连 Chrome 和 CDP 端口 9222 读取香港站。首次导航仍遇到 403 验证，5 秒后列表返回 200。两页共读 40 岗，新增 40、跳过 0；同 profile 复读前三岗，新增 0。Flask 的「已发现」及全部 40 个真实详情经核对，三行投递状态均为未执行。全量 pytest 221 项通过，原页面回归 45 项通过。#11 仍开放，实站截断控件、v8 迁移和后续投递阶段待办。[现场观察](../docs/platform-facts.md#2026-11-30-现场观察) · [Feature 记录](../docs/features/local-workbench.md)
- **2026-11-30**　[#13 本地管理台：改授权与点投递](https://github.com/liu-qingyuan/jobpilot/issues/13) 交付 JobsDB 授权表单与岗位投递按钮。全量 pytest 250 项通过，覆盖即时调额、同源与 CSRF 拒绝、与 CLI 共用入口和运行锁，以及已提交和未明岗位重复点击。临时目录演示确认余量即时更新，岗位页显示「ERROR 真实来源尚未接入」。真实来源待 #11 第二阶段接入。[Feature 记录](../docs/features/local-workbench.md)
- **2026-11-30**　[#11 第二段](https://github.com/liu-qingyuan/jobpilot/issues/11) 接入同岗投递来源，CLI 和页面在申请占位前停止。岗位 96135071 Backend Engineer 经人工登录进入选文档页，本岗未列雇主问卷。向文件输入框交付一次 PDF 后，30 秒内未见新文档编号，保留 upload 未明占位；apply 已用 0。实站未到复核页，未提交。#11 仍开放，待核对平台上传结果、复核页证据与另行批准后的最终提交。[现场观察](../docs/platform-facts.md#2026-11-30-投递流程现场观察)
- **2026-11-30**　[#11 第二段续验](https://github.com/liu-qingyuan/jobpilot/issues/11) 用真实 HTTP 续授权，两次 POST 均以 303 返回平台页，读数与账本一致。岗位 96186090 的原生选择器读到英文 PDF，文档存储 POST 连接超时，10 个文档选项未变，停在选文档页。96135071 与 96186090 各消耗一次 upload，均无上传证据及 apply 占位。#11 保持开放，待人工核对两岗上传结果、确认存储服务可达及实站复核字段；最终提交另待批准。[网络与账本记录](../docs/platform-facts.md#96186090-第二岗实测2026-11-30utc8)
- **2026-11-30**　[#11 上传路径诊断](https://github.com/liu-qingyuan/jobpilot/issues/11) 专用 Chrome 按系统手动代理分流。JobsDB 主文档直连返回 200，S3 经代理在 1.52 秒返回 204。只在一个未占用岗位上传一次，简历 radio 从 10 个增至 11 个。选文档页和账户文档库以同一 UUID 标识新 PDF，复核页仅显示原文件名。账户将新简历列为 Default。申请停在复核页，账本无新增占位或证据。#11 仍开放，上传判定与真实投递回执待验。[上传网络路径与文档命名](../docs/platform-facts.md#上传网络路径与文档命名)
- **2026-11-30**　[#11 第二段复核页取证](https://github.com/liu-qingyuan/jobpilot/issues/11) 已区分复核页 radio 与选文档页读回的编号。全量 pytest 283 项通过，含页面测试。岗位 96183421 从上轮诊断的复核页返回同岗详情后遇到安全验证。指定 CLI 在 upload 占位前停止，本岗无占位或证据。平台 upload 已用 2/3、apply 已用 0/3。等待人工验证后继续同岗流程；最终提交另待批准。#11 保持开放。
- **2026-11-30**　[#11 第二段等待人工验证](https://github.com/liu-qingyuan/jobpilot/issues/11) 在岗位 96183421 原详情标签每 5 秒观察一次。900 秒内始终为 Cloudflare 验证页，未进入申请表。超时截图和前后账本快照保存在本地数据目录。未重跑投递、未上传、未提交，本岗 upload 和 apply 均无占位。#11 保持开放，待人工验证通过后完成复核页取证，最终提交另待用户批准。[详情页验证记录](../docs/platform-facts.md#岗位-96183421-的详情页验证)
- **2026-11-30**　[#11 第二段冷却后单次访问](https://github.com/liu-qingyuan/jobpilot/issues/11) 距上次观察超过 10 小时后，仅导航一次至 96183421。60 秒内未自动放行，人工等待约 165 秒后发现原标签已关闭。两次主文档响应均为 HTTP 403，带有 Cloudflare 验证头。未进入投递流程，该岗无上传证据及 apply 占位。#11 仍开放，待完成复核页取证，最终提交另待用户批准。[现场记录](../docs/platform-facts.md#冷却后单次访问-96183421)
- **2026-11-30**　#11 账户简历库只读同步在专用 Chrome 返回 HTTP 200，10 份文档入库，其中 1 份带默认及对雇主可见徽标。本机平台页逐条与库核对一致。v8 迁移保留既有的 40 份 JD，迁移失败回滚与重开均有测试覆盖。真实账本的授权、尝试和占位在同步前后相同。#11 仍开放，岗位复核页上传证据与最终提交回执仍待验。[账户简历库](../docs/platform-facts.md#账户简历库)
- **2026-11-30**　[#11 使用平台已有简历](https://github.com/liu-qingyuan/jobpilot/issues/11) 支持按指定 UUID 选文档并在同岗复核页取证。岗位 96183421 的一次提交已获授权，现场在详情页遇到 Cloudflare，人工等待期间标签关闭。本轮零占位、零提交点击，本机两页均显示未送达。96135071 和 96186090 仍保留原有未明占位。#11 保持开放，待取得指定岗位的提交回执并与平台时间核对。[现场记录](../docs/platform-facts.md#使用平台已有简历投递)
