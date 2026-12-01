# ADR 0002 · JobsDB 投递的 Scrapling 验证处理

## 背景

2026-11-30 对岗位 `96183421` 的三次访问都在详情页收到 HTTP 403 与 `cf-mitigated: challenge`：09:17 人工等待 15 分钟、20:08 冷却后单次访问、20:23 投递尝试。三小时以上的间隔没有解除验证，人工等待也没有换来详情页。旧项目 `get_jobs_upstream_sync` 的 ADR 0002 记录过同一站点用 Scrapling 0.4.15 + Patchright 1.63.0 + 正式 Chrome 自动通过 Turnstile，禁用求解器的基线仍返回 403。

## 决策

投递命令改用 Scrapling 的 `StealthySession` 启动一个可见的真实 Chrome，使用与读取命令相同的 `profile/chrome`，并按系统代理端点让 JobsDB 直连、文档存储走本机代理。页面仍由 `JobsDBSource` 驱动，账本、材料指纹、占位与证据口径不变。

遇到 Cloudflare 验证时，只在新导航或页面步骤之间调用一次求解，最多两次；提交点击之后遇到验证即停止并保留未明占位，不求解、不重放申请。求解入口是 Scrapling 的私有方法 `_cloudflare_solver(page)`，与本文件一同固定的还有两个直接依赖 `scrapling[fetchers]==0.4.15` 和 `patchright==1.63.0`。

申请步骤以地址为准：`/apply`、`/apply/profile`、`/apply/role-requirements`、`/apply/review`。更新资料步骤的导航仍高亮上一步，不能作为当前步骤。

## 影响

- 新增两个仅 JobsDB 投递使用的直接依赖；读取命令仍用 Playwright 连接本机 CDP 的专用 Chrome。
- 投递与读取不能同时打开同一 profile。投递会关闭自己启动的窗口；读取窗口开着时投递报告资料被占用，不抢占。
- 投递仍是单岗、单次、可见窗口。~~页面写入口仍不带提交能力。~~ 此限制已由 [ADR 0007](0007-automatic-submission-and-ai-boundary.md) 取代。用户从岗位页或 CLI 显式发起后，共用的投递流程在通过检查并取得 apply 占位后自动提交一次。
- 真实投递验收见 [platform-facts](../platform-facts.md#2026-11-30-真实投递-96183421)。
