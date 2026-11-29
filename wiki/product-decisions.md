# 产品决策

2026-11-30：本页记录当日已定的产品决策；平台证据边界见[平台能力与证据](platform-capabilities.md)，发布与实施安排见[工作流与仓库约定](workflow.md)。

- 2026-11-30：首页改为平台入口，不再采用跨平台岗位聚合。来源：父规格 [#1](https://github.com/liu-qingyuan/jobpilot/issues/1)。
- 2026-11-30：每个平台页自带设置，包含允许动作、预算、简历版本、AI 预筛与自动投递；取消跨平台「首次设置」。当时三个平台的共性尚未明确，因此采用平台内设置。来源：[#1](https://github.com/liu-qingyuan/jobpilot/issues/1)。
- 2026-11-30：岗位按「已发现」「已打招呼」「已发送简历」「简历不匹配」四个列表组织，并按平台能力裁剪。来源：[#1](https://github.com/liu-qingyuan/jobpilot/issues/1)；能力边界见[平台能力与证据](platform-capabilities.md)。
- 2026-11-30：「简历不匹配」表示本机 AI 对简历与岗位相似度的预筛结果，不依赖平台反馈；M1 只展示预置结果，不调用模型。来源：[#1](https://github.com/liu-qingyuan/jobpilot/issues/1)。
- 2026-11-30：Boss 直聘支持文本首联；**双方互相打过招呼后可以发送简历**；不支持提交正式申请。用户当日纠正了此前「Boss 不能发简历」的错误口径，规格采用纠正后的产品判断。来源：用户当日口头确认与 [#1](https://github.com/liu-qingyuan/jobpilot/issues/1)；尚未实站核验的边界见[平台能力与证据](platform-capabilities.md)。
- 2026-11-30：平台入口中，Boss 直聘、JobsDB、OfferToday 可进入；官网置灰、不可点击。来源：[#1](https://github.com/liu-qingyuan/jobpilot/issues/1)。
- 2026-11-30　平台岗位行与详情采用同一状态优先级。已占位且缺对应回执时显示「结果不明别重试」，提示到原平台核对。其次按当前目标的完成依据显示「已完成」，再按下一步的明确阻断显示「卡住需处理」，其余显示「还没开始」。缺证明的旧成功记录仅供核对。申请提交有依据、附件接收缺依据时，附件单列为「接收待核实」。[#4](https://github.com/liu-qingyuan/jobpilot/issues/4)

2026-11-30：产品判断与旧文档冲突时的处理约定见[用户偏好](user-preferences.md)。
