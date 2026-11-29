# JobPilot · 求职工作台

一个给个人求职者使用的本地工作台。首页是平台入口，每个平台有自己的岗位列表和设置。

**当前阶段为 Phase 0（规格与原型）。** 七个虚构岗位展示岗位发现、AI 预筛、材料确认和回执核对。所有交互都在本地页面完成。

## 打开原型

双击 [prototype/index.html](prototype/index.html)，或在项目根目录执行 `open prototype/index.html`。无需安装、构建或启动服务。从首页选平台查看岗位与设置，点岗位查看时间线，或从「待处理」直接查看需要核对的事项。

## 目录导航

| 想了解什么 | 从哪里开始 |
|---|---|
| 用户、首版范围、平台能力 | [产品规格](docs/spec.md) |
| 页面入口、旧界面去向、四种状态 | [信息架构](docs/ia.md) · [状态映射](docs/states.md) |
| 数据约束、浏览器隔离、谁能首发 | [表设计](docs/data-model.md) · [并发与多实例](docs/concurrency.md) |
| 提醒方式、旧合同如何延续 | [通知](docs/notifications.md) · [迁移清单](docs/contracts-carried-over.md) |
| 技术与实施顺序 | [技术选型](docs/adr/0001-python-stack.md) · [里程碑](docs/roadmap.md) |
| 下个实施会话 | [交接说明](docs/handoff.md) |
| 可点击页面 | [首页](prototype/index.html) · [Boss 直聘](prototype/boss.html) · [JobsDB](prototype/jobsdb.html) · [OfferToday](prototype/offertoday.html) · [岗位详情](prototype/vacancy.html) · [待处理](prototype/inbox.html) |
