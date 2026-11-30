# JobPilot · 求职工作台

一个给个人求职者使用的本地工作台。首页是平台入口，每个平台有自己的岗位列表和设置。

JobsDB 已接入真实岗位读取、账户简历库同步和单岗投递。登录与最终提交通过命令行完成，工作台展示账本进度、授权和待核对事项。Boss 直聘与 OfferToday 提供本地样本，官网入口未配置。

## 启动本地工作台

在项目根目录使用 Python 3.12 的虚拟环境启动，然后打开 <http://127.0.0.1:5055>。

```sh
./.venv/bin/python -m jobpilot --data-dir /tmp/jobpilot-live --port 5055
```

打开 `/profile` 的「公共简历」页，可编辑本机公共资料、上传或删除本机简历，以及选择默认投递简历。

静态原型保留为设计参考，可用 `open prototype/index.html` 打开。

## 目录导航

| 想了解什么 | 从哪里开始 |
|---|---|
| 用户、首版范围、平台能力 | [产品规格](docs/spec.md) |
| 页面入口、旧界面去向、四种状态 | [信息架构](docs/ia.md) · [状态映射](docs/states.md) |
| 数据约束、浏览器隔离、谁能首发 | [表设计](docs/data-model.md) · [并发与多实例](docs/concurrency.md) |
| 提醒方式、旧合同如何延续 | [通知](docs/notifications.md) · [迁移清单](docs/contracts-carried-over.md) |
| 技术与实施顺序 | [技术选型](docs/adr/0001-python-stack.md) · [里程碑](docs/roadmap.md) |
| 下个实施会话 | [交接说明](docs/handoff.md) |
| 原型设计参考 | [首页](prototype/index.html) · [Boss 直聘](prototype/boss.html) · [JobsDB](prototype/jobsdb.html) · [OfferToday](prototype/offertoday.html) · [岗位详情](prototype/vacancy.html) · [待处理](prototype/inbox.html) |
