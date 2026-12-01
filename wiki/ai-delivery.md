# AI 门控与自动投递

2026-12-01　本页记录当日的投递决策。Provider 由 #17 交付，门控、表单作答与自动提交是 #15 的后续实施范围。[提交 `038a478c48056ada079cb5fce4b93f5b1d506664`](https://github.com/liu-qingyuan/jobpilot/commit/038a478c48056ada079cb5fce4b93f5b1d506664) · [#17 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/17#issuecomment-7297045607) · [#15 父规格](https://github.com/liu-qingyuan/jobpilot/issues/15)

## Provider

- 2026-12-01　采用本机已登录的 Codex CLI，取代自建 OAuth 和直连 HTTP 方案。Codex 管理授权、续期和请求协议，JobPilot 通过 stdin 传入请求，从最终答案文件读取补全结果。[#17](https://github.com/liu-qingyuan/jobpilot/issues/17) · [ADR 0005](../docs/adr/0005-chatgpt-plan-provider.md#方案取舍)
- 2026-12-01　调用依赖 POSIX、本机 CLI 版本、ChatGPT 登录态、模型权限及订阅额度。登录探测读取本机配置，补全忽略用户配置，keyring 行为可能有差异。已验证固定文本补全，实测未触发会话续期。Provider 失败时停止当前请求。[#17 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/17#issuecomment-7297045607) · [ADR 0005](../docs/adr/0005-chatgpt-plan-provider.md#实测与约束)

## 投递流程

- 2026-12-01　门控先用 JD 和公共简历事实判断岗位是否可投，由 AI 识别硬约束。通过后才逐页调用 AI 作答，代码读取控件、验证选值并执行页面动作。评审不通过或作答缺乏依据时进入待处理。[#15 父规格](https://github.com/liu-qingyuan/jobpilot/issues/15) · [#15 修订](https://github.com/liu-qingyuan/jobpilot/issues/15#issuecomment-7296029116)
- 2026-12-01　从 CLI 或岗位页显式发起后，流程按评审与作答结果继续上传、提交和取证。保留已投递跳过、运行锁和 upload/apply 授权上限。[#15 父规格](https://github.com/liu-qingyuan/jobpilot/issues/15)
- 2026-12-01　答案库与文本机器护栏不纳入本阶段。控件选值仍由代码校验，AI 无法作答时沿用现有停手流程并保留题面。[#15 父规格](https://github.com/liu-qingyuan/jobpilot/issues/15) · [#15 修订](https://github.com/liu-qingyuan/jobpilot/issues/15#issuecomment-7296029116)

## 门控交付

- 2026-12-01　#18 交付 JobsDB 投递前的 AI 匹配门控。评审通过后继续投递，门控停手进入待处理并保留评审证据。[提交 `685197f`](https://github.com/liu-qingyuan/jobpilot/commit/685197f571d0120d180e02399061ed9a11705304) · [#18 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/18#issuecomment-7297815293) · [ADR 0006](../docs/adr/0006-jobsdb-delivery-gate.md)
- 2026-12-01　门控紧邻对账。进入对账前，所有门控失败路径都必须先被识别为停手，否则对账可能把本次尝试改写为已投递。判定所依据的不变量是「无 claim 不得判送达」。[#18 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/18#issuecomment-7297815293)

## 问卷作答交付

- 2026-12-01　#19 交付 JobsDB 单选、多选和下拉问卷的 AI 作答。显式配置优先，AI 根据岗位信息、公共简历事实和当页缺题的可选项一次返回整批选值。适配器将批内标识映射到控件，在 claim 前读取页面结构和实际选值。非法选值、升级或回读不符时，尝试直接记为材料阶段停手，待处理保留题面、选项及原因。[提交 `518df1a`](https://github.com/liu-qingyuan/jobpilot/commit/518df1ab4d6f87e0e6d8765272f5c891eeb7dc98) · [#19 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/19#issuecomment-7298245252)
- 2026-12-01　**门控与作答都紧邻不可回滚的平台动作，任何失败路径都必须先停手；尤其不能因为「看起来没变化」跳过真实回读或让停手漏进对账**。[#18 提交 `685197f`](https://github.com/liu-qingyuan/jobpilot/commit/685197f571d0120d180e02399061ed9a11705304) · [#19 提交 `518df1a`](https://github.com/liu-qingyuan/jobpilot/commit/518df1ab4d6f87e0e6d8765272f5c891eeb7dc98)

## 文本框交付

- 2026-12-01　#20 将 JobsDB 的单行和多行文本控件作为 `text` 作答项。显式配置优先，缺题由 AI 作答。有效文本原样写入并逐条回读。空白或超出 `maxlength` 时，整批在写入前停手。缺省上限为 2,000 个 UTF-16 代码单元。本票取消生成文本的事实溯源检查。待处理页只显示文本题的题意。[#20 提交 `4f9dd4f`](https://github.com/liu-qingyuan/jobpilot/commit/4f9dd4f7f7ac49595b497b6899206b0ff995bbb9) · [#20 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/20#issuecomment-7298852730)
- 2026-12-01　独立问卷占位前的前两次 Back 都会重进问卷，回读结构与实际值。最后一次 Back 留在选文档页，核对该页可见的问卷状态。已知限制如下。[功能记录](../docs/features/local-workbench.md#限制与剩余)

  > 独立问卷答案只在问卷页可读；平台若每次 Back 都随机改写且前两次重进读到的值恰好都匹配，最后一次 Back 造成的隐藏变化只能在前往复核时发现，新上传此时可能已占位、扣量并交接材料，随后进入只读对账；复用 upload 证据时回读仍在申请占位前

- 2026-12-01　门控与作答紧邻不可回滚动作。**「认为没变化」是这一族缺陷的共同根因**。门控停手不能漏进对账，问卷快照不能替掉实际回读，跨页返回后必须重读。[#18 提交 `685197f`](https://github.com/liu-qingyuan/jobpilot/commit/685197f571d0120d180e02399061ed9a11705304) · [#19 提交 `518df1a`](https://github.com/liu-qingyuan/jobpilot/commit/518df1ab4d6f87e0e6d8765272f5c891eeb7dc98) · [#20 提交 `4f9dd4f`](https://github.com/liu-qingyuan/jobpilot/commit/4f9dd4f7f7ac49595b497b6899206b0ff995bbb9)

## 自动提交交付

- 2026-12-01　#21 将自动提交设为默认。用户从 CLI 或岗位页显式发起后，投递流程通过现有检查即提交。CLI 的 `--submit` 保留为兼容别名。授权上限与已投递时的 `SKIPPED` 是取消人工提交确认后仅剩的两道刹车。[#21 提交 `d4249c9`](https://github.com/liu-qingyuan/jobpilot/commit/d4249c957ad13e2da265603852d8460f5bf9ac11) · [#21 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/21#issuecomment-7299303996)
- 2026-12-01　**任何平台动作前先预检本次所需的 upload/apply 授权**，否则会「先传简历再告诉你没额度」。首次交接材料时两项都检查，复用同岗已取证材料时检查 apply。所需授权不可用时，投递在打开浏览器、取得占位和扣量前停止。[#21 交付证据](https://github.com/liu-qingyuan/jobpilot/issues/21#issuecomment-7299303996)
