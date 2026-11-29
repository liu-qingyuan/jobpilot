---
{
  "paths": [
    "jobpilot/*.py",
    "jobpilot/*.sql",
    "jobpilot/templates/*.html",
    "jobpilot/static/*.css",
    "jobpilot/static/vacancy.js",
    "tests/*.py",
    "tests/fixtures/jobsdb/*.json",
    "tests/fixtures/profile_sample.json"
  ],
  "fingerprint": "sha256:79c7029b4eeb9ea5f0a042955b1541813607a518f1d31c9ee9987d26282cd4cb"
}
---

# 本地只读工作台

## 当前行为

- 工作台通过回环地址提供页面。首页显示 Boss 直聘、JobsDB、OfferToday 和不可点击的官网卡。默认样本三平台的岗位数为 3/3/1，待跟进数为 2/1/1。平台页按能力展示列表和只读设置。
- 七个示例岗位通过稳定的来源平台别名访问，详情提供五节点时间线、可就地展开的高级信息和返回来源平台的链接。岗位显示四种状态，已有占位且缺少对应回执时优先显示「结果不明别重试」。
- 首页与待处理页读取同一份待办。默认依次显示汀岸科技首联结果核对、JobsDB 平台登录、松间设计材料确认、禾序研究附件核对。三条单岗待办指向各自的岗位别名，JobsDB 登录待办与平台页双向导览。登录条目缺失时隐藏平台入口，无待办时隐藏首页提醒并显示待处理空态。
- 启动时迁移和初始化本地 SQLite，当前 schema 为 v6。重启沿用岗位别名和已有记录，页面请求使用只读连接。全局导航为「工作台 / 待处理」，页面链接和资源留在同源或页内。
- v5 本机账本（`ledger.py`、`ledger.sql`）保存带版本的授权及候选岗位数、token 数、耗时秒数和外发次数四项累计预算。不可逆阶段执行前写入 `claim`，结果默认为 `UNKNOWN`。账本保存幂等 `receipt` 和事件，`channel_capability` 中的 `apply_single` 与 `contact_text` 默认关闭。
- JobsDB 有界只读读取（`jobsdb_read.py`）校验任务文件，每轮限制为 1–40 岗和 1–120 秒，最多处理 200 张列表卡片，支持从游标续读。读取判定 JD 完整性，在登录、验证、列表变化和超时时留下人工断点，以原子替换发布结果文件及其 SHA-256 标记。读取仅回放冻结样本，运行时无需浏览器、网络或真实账号。
- JobsDB 单岗核准包（`approval.py`）冻结本次读取证据、JD 全文及其 SHA-256 摘要、简历 ID 及 SHA-256、账号与会话引用。核准包可直接传给 `open_attempt`。JobsDB 平台页和岗位详情页只读展示本地账本证据。
- JobsDB 单岗申请（`jobsdb_apply.py`、`jobsdb_apply_cli.py`）先写入上传占位，只有新增恰好一个 `document-select` radio 且复核页所选文档一致时才记录上传回执。之后写入提交占位，以成功页文案和岗位一致性确认申请回执。命令仅运行冻结回放，真实来源接口抛出 `NotImplementedError`。
- v6 公共资料（`facts.py`、`facts.sql`、`facts_cli.py`）保存在本地数据目录的 SQLite 中，`fact` 表包含 `id`、`grp`、`label`、`value`、`updated_at` 五列。通过 `python -m jobpilot.facts_cli import <文件> --data-dir <数据目录>` 导入本地 JSON，首页按基本身份、联系方式、居留与到岗、薪酬期望、技能与经历、问卷答案六组显示只读卡片。导入的用户数据不进入 Git。

## 限制与剩余

- 跨渠道岗位身份归并未实现。当前只有人工或可信调用方使用的 `confirm_identity` 入口，「换渠道不重投」仅在各渠道的岗位已正确归到同一 `vacancy_id` 时成立。
- 浏览器 profile 独占租约、`flock` 和唯一写服务均未实现。
- 公共资料按五列 `fact` 表原样展示，没有脱敏、版本或确认流程。`docs/data-model.md` 草案中带 `scope_fact` 的材料事实版本和授权冻结未实现。
- `record_receipt` 校验渠道与岗位，账号、会话绑定及回执新鲜度仍待校验。
- `approval.py` 直接调用 `ledger` 的私有函数开启自己的事务。
- 现有证据全部来自合成冻结样本与假适配器。真实登录、简历上传和申请均未执行过，生产写能力默认关闭。工作台的示例岗位、简历和 AI 预筛仍为合成内容，实站读取、模型调用和设置保存未实现。
