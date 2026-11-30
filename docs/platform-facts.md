# 四个平台的状态来源与能力边界

依据旧项目 `get_jobs_upstream_sync` 的源码快照 `f1f1944`。实站试点只引用仓库已有记录。本次仅静态查证，因此各平台此刻是否在线、登录或被占用尚未核实。

旧「平台」总览读取 `/api/workbench/state?refreshMatching=false`。该接口附上执行器配置、共享执行槽和 Boss／JobsDB 的本机预检；各平台自己的登录观察、附着结果和运行中看到的阻塞还要看下面的入口。总览请求失败只表示工作台状态未取得。[front/app/platforms/page.tsx:27–76](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/platforms/page.tsx:27)、[WorkbenchController.java:20–30](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchController.java:20)、[WorkbenchRunner.java:111–124](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:111)、[front/lib/workbench.ts:318–330](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/lib/workbench.ts:318)。

## Boss

| 状态从哪里来 | 可观察状态 | 已实现的动作 | 明确不支持或未接通的能力 |
| --- | --- | --- | --- |
| 登录观察来自受管页面，经登录事件流到管理页。本机私有登录快照用于恢复会话，角标取页面观察。[PlaywrightManager.java:589–618](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/manager/PlaywrightManager.java:589)、[PlaywrightManager.java:1405–1433](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/manager/PlaywrightManager.java:1405)、[PlaywrightManager.java:1576–1633](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/manager/PlaywrightManager.java:1576)、[PlaywrightManager.java:1719–1724](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/manager/PlaywrightManager.java:1719)、[JobController.java:89–124](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/controller/JobController.java:89)、[JobController.java:156–166](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/controller/JobController.java:156)、[front/app/boss/page.tsx:166–199](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/boss/page.tsx:166)、[front/app/boss/page.tsx:675–679](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/boss/page.tsx:675)。 | 页面可见用户身份元素时观察到登录，管理页显示「已连接」。没有登录观察时显示「待登录」；已观察登录后出现明确登录入口或浏览器清理时，状态可转回未登录。 | 显式打开并置前 Boss 登录页，用户在浏览器中完成登录或验证码。[BossController.java:69–78](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/controller/BossController.java:69)、[PlatformLogin.java:15–32](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/controller/PlatformLogin.java:15)、[front/app/boss/page.tsx:714–722](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/boss/page.tsx:714)。 | 打开登录页的成功响应只确认入口就绪。工作台候选读取遇到验证时只尝试置前已有受管页，未接通自动登录或自动解验证码。[PlatformLogin.java:15–32](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/controller/PlatformLogin.java:15)、[WorkbenchConfiguration.java:62–71](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConfiguration.java:62)、[WorkbenchConfiguration.java:85–110](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConfiguration.java:85)、[PlaywrightManager.java:1645–1669](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/manager/PlaywrightManager.java:1645)。 |
| 登录入口的浏览器目录冲突来自 Chromium 目录锁／启动冲突；工作台预检另读旧任务运行标志和本地目录元数据。[BrowserProfile.java:30–88](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/manager/BrowserProfile.java:30)、[PlatformLogin.java:22–28](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/controller/PlatformLogin.java:22)、[front/app/components/PlatformLoginButton.tsx:22–32](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/components/PlatformLoginButton.tsx:22)、[WorkbenchConfiguration.java:113–121](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConfiguration.java:113)、[WorkbenchConnections.java:12–19](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConnections.java:12)、[WorkbenchConnections.java:53–66](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConnections.java:53)。 | 登录入口可报「浏览器资料被占用」，可附占用进程号。读前还可报旧任务占用浏览器、资料缺失或不可用、读时核验。资料目录存在时仍需检查实际页面。 | 旧管理页有显式扫描／单岗核验入口。[BossController.java:299–328](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/controller/BossController.java:299)、[front/app/boss/page.tsx:680–686](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/boss/page.tsx:680)。 | 工作台不会抢占旧任务，也不会为候选读取创建替代浏览器会话。目录预检本身未找到实时锁探测依据。[WorkbenchConfiguration.java:67–88](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConfiguration.java:67)、[WorkbenchConfiguration.java:113–121](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConfiguration.java:113)、[WorkbenchConnections.java:58–66](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConnections.java:58)。 |
| 候选读取检查登录跳转、可见验证和访问响应；旧扫描／首联的访问守卫另有停机原因。[BossCandidateReader.java:85–129](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/BossCandidateReader.java:85)、[BossCandidateReader.java:155–224](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/BossCandidateReader.java:155)、[Boss.java:146–194](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/Boss.java:146)、[BossJobService.java:143–171](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/service/BossJobService.java:143)、[WorkbenchCandidates.java:389–422](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchCandidates.java:389)。 | 只读遇登录或安全验证、访问拒绝响应时可留人工断点。岗位跳转、身份或全文不符可记为信息不足。扫描／首联守卫识别访问过于频繁提示、HTTP 429、登录失效和验证码，遇到即停止。 | 有界读取内地已加载列表及同岗详情。可用精确页面全文或绑定同岗的详情响应，未取到完整描述时可保留不足。[BossCandidateReader.java:23–67](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/BossCandidateReader.java:23)、[BossCandidateReader.java:85–129](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/BossCandidateReader.java:85)、[BossCandidateReader.java:162–178](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/BossCandidateReader.java:162)、[docs/workbench.md:157](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/workbench.md:157)。 | 未接通自动滚动或猜测翻页。旧文档记载公开列表可匿名读，但实际登录探针会把可见且含「登录」的顶栏链接纳入判定，工作台仍要求已有受管页，匿名读取覆盖未完整验收。未找到工作台候选读取单列 HTTP 429 状态的依据。[BossCandidateReader.java:127–129](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/BossCandidateReader.java:127)、[BossCandidateReader.java:155–224](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/BossCandidateReader.java:155)、[WorkbenchConfiguration.java:67–82](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConfiguration.java:67)、[docs/workbench.md:157](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/workbench.md:157)、[docs/platforms.md:17](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/platforms.md:17)。 |
| 单岗首联能力来自执行器是否挂载，结果来自同岗页面回执。[WorkbenchConfiguration.java:123–127](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConfiguration.java:123)、[WorkbenchRunner.java:118–123](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:118)、[BossContactEffect.java:66–90](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/BossContactEffect.java:66)、[BossContactEffect.java:118–175](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/BossContactEffect.java:118)、[front/lib/platform-navigation.ts:97–149](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/lib/platform-navigation.ts:97)。 | 缺登录、核准正文或材料变化时可在点击前停止。平台默认招呼与核准正文各有回执口径。点击后证据不足时保留待核实结果。 | 单岗文本首联。手动任务须核准精确正文。显式启动整轮且范围许可首联时，可用已配置的招呼语自动核准，发送阶段不调用模型。[WorkbenchRunner.java:118–123](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:118)、[WorkbenchBossMessage.java:120–189](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchBossMessage.java:120)、[WorkbenchWorkflow.java:128–149](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchWorkflow.java:128)、[Boss.java:1201–1294](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/Boss.java:1201)、[BossContactEffect.java:121–163](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/BossContactEffect.java:121)。 | 工作台不支持正式申请提交、附件／图片／在线简历外发、重复联系或自动查询招聘进度。旧管理页的图片上传保存到本机。仓库记录一次真实默认招呼回执，另一次人工同意的原生附件请求获平台接受；工作台首联的简历回执为空。[BossCandidateReader.java:16–19](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/worker/boss/BossCandidateReader.java:16)、[WorkbenchRunner.java:118–123](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:118)、[WorkbenchService.java:338–347](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:338)、[BossConfigController.java:237–247](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/controller/BossConfigController.java:237)、[BossResumeImageService.java:28–61](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/service/BossResumeImageService.java:28)、[docs/platforms.md:17](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/platforms.md:17)。 |

> 产品口径补充：Boss 平台本身在双方互相打过招呼后可以发送简历。旧工作台没有实现这个动作，因此上表把它记为「工作台不支持」，这不等于平台不支持。该结论来自用户确认的产品判断，尚未用实站样本核验；原型按「可发送，但以双方打过招呼为前提」呈现。

## JobsDB

| 状态从哪里来 | 可观察状态 | 已实现的动作 | 明确不支持或未接通的能力 |
| --- | --- | --- | --- |
| 登录页读取 `GET /api/workbench/jobsdb/login`，显式打开后短期轮询。后端结合 CLI 登录子进程信号和独立浏览器资料预检。[WorkbenchController.java:67–72](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchController.java:67)、[WorkbenchRunner.java:42–43](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:42)、[WorkbenchRunner.java:516–562](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:516)、[WorkbenchRunner.java:574–610](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:574)、[front/app/jobsdb/page.tsx:15–111](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/jobsdb/page.tsx:15)、[WorkbenchConnections.java:58–89](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConnections.java:58)。 | 尚未核验、正在打开、等用户登录、上次观察核实登录、窗口结束仍待核实、打开失败。核实条件是在站内看到账号标识且当前无登录／验证阻塞。资料可缺失、不可用或需可见步骤。CLI 锁冲突可报资料被占用。登录请求返回 HTTP 409，原因码为 `PROFILE_IN_USE`。[scripts/jobsdb/jobsdb.py:255–265](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:255)、[scripts/jobsdb/jobsdb.py:651–662](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:651)、[scripts/jobsdb/jobsdb.py:700–732](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:700)、[WorkbenchRunner.java:608–610](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:608)。 | 可显式打开独立可见登录窗口，用户完成登录；原终端登录也保留。[scripts/jobsdb/jobsdb.py:687–732](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:687)、[scripts/jobsdb/jobsdb.py:1080–1086](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:1080)、[front/app/jobsdb/page.tsx:102–117](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/jobsdb/page.tsx:102)。 | 登录页的「已核实」是上次观察。资料预检只看元数据，读、登录或执行时才争用锁。只读路径缺会话时不代建会话。[WorkbenchRunner.java:516–523](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:516)、[WorkbenchConnections.java:58–89](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConnections.java:58)、[front/app/jobsdb/page.tsx:15–23](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/jobsdb/page.tsx:15)、[scripts/jobsdb/workbench_read.py:273–285](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:273)、[scripts/jobsdb/workbench_read.py:338–352](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:338)。 |
| 只读 CLI 和续读脚本给出登录／验证断点，工作台保存绑定来源、授权和剩余读取时间。[scripts/jobsdb/jobsdb.py:184–190](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:184)、[scripts/jobsdb/workbench_read.py:71–102](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:71)、[scripts/jobsdb/workbench_read.py:283–308](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:283)、[WorkbenchRunner.java:666–730](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:666)、[WorkbenchCandidates.java:389–414](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchCandidates.java:389)、[front/app/workbench/Candidates.tsx:69–81](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/workbench/Candidates.tsx:69)。 | 识别登录跳转、验证码或安全验证页、导航访问拒绝及旧网页后台组件阻止严格读取。自动验证无法完成或需要登录时保留可见浏览器断点；会话／页面身份变化、详情不足、超时也可阻断。未找到专门的站点限流状态依据。[scripts/jobsdb/workbench_read.py:95–102](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:95)、[scripts/jobsdb/workbench_read.py:145–211](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:145)、[scripts/jobsdb/workbench_read.py:227–270](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:227)、[scripts/jobsdb/workbench_read.py:344–380](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:344)、[WorkbenchRunner.java:721–730](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:721)。 | 港区有界读已加载列表及同岗详情。可在原独立浏览器资料的可见窗口尝试自动完成平台验证，成功后沿用原断点和剩余预算续读。[scripts/jobsdb/workbench_read.py:133–214](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:133)、[scripts/jobsdb/workbench_read.py:227–270](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:227)、[scripts/jobsdb/workbench_read.py:349–380](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:349)、[scripts/jobsdb/jobsdb.py:266–289](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:266)。 | 原读取覆盖未完整验收。只读任务不载入原批次答案，也不执行申请、联系或上传。[WorkbenchRunner.java:111–117](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:111)、[scripts/jobsdb/workbench_read.py:29–68](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:29)、[scripts/jobsdb/workbench_read.py:133–142](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:133)、[scripts/jobsdb/workbench_read.py:181–214](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/workbench_read.py:181)、[scripts/jobsdb/jobsdb.py:1070–1077](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:1070)。 |
| 单岗申请的启用标志来自独立命令是否配置。申请证据来自原生账本、对应岗位回执以及独立的简历实收证据。[WorkbenchConfiguration.java:53–59](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConfiguration.java:53)、[WorkbenchRunner.java:111–117](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:111)、[WorkbenchRunner.java:428–440](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:428)、[scripts/jobsdb/jobsdb.py:839–858](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:839)、[WorkbenchService.java:699–729](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:699)、[front/lib/platform-navigation.ts:257–312](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/lib/platform-navigation.ts:257)。 | 待核对账号或联系方式、范围／材料、问卷答案、附件身份时停止。可能已披露附件但缺回执时保留结果待核实；岗位已有申请或未知尝试时防重。[scripts/jobsdb/jobsdb.py:911–1025](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:911)、[WorkbenchService.java:527–541](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:527)、[WorkbenchService.java:773–817](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:773)。 | 工作台 `/jobsdb/apply` 接 `apply-single`，在受控单岗申请内上传并选择经校验的冻结附件，核对问卷，向平台提交一次并记证。仓库记录一次真实直跑冻结 CLI 申请，未走工作台桥接。[WorkbenchController.java:69–72](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchController.java:69)、[WorkbenchRunner.java:397–408](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:397)、[scripts/jobsdb/jobsdb.py:520–546](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:520)、[scripts/jobsdb/jobsdb.py:627–636](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:627)、[scripts/jobsdb/jobsdb.py:971–1005](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:971)、[docs/workbench.md:186](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/workbench.md:186)。 | 工作台不支持批次投递、文本首联、独立发送附件或自动查询招聘进度。申请表内上传有实现，实收须有独立证据。旧 CLI 仍有人工确认申请及单独批次命令，工作台不调用这些路径，也不回退官网。[WorkbenchRunner.java:111–117](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:111)、[WorkbenchRunner.java:428–440](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:428)、[WorkbenchService.java:338–347](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:338)、[WorkbenchService.java:718–729](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:718)、[scripts/jobsdb/jobsdb.py:735–757](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:735)、[scripts/jobsdb/jobsdb.py:1066–1077](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:1066)、[scripts/jobsdb/jobsdb.py:1098–1119](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/jobsdb/jobsdb.py:1098)。 |

## OfferToday

| 状态从哪里来 | 可观察状态 | 已实现的动作 | 明确不支持或未接通的能力 |
| --- | --- | --- | --- |
| 总览读脚本配置。平台页的连接状态来自显式 `/offertoday/connect` 的单次响应；脚本在用浏览器前核验对应会话已打开、附着且兼容。[WorkbenchRunner.java:111–114](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:111)、[WorkbenchRunner.java:477–506](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:477)、[scripts/offertoday/offertoday.py:70–90](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:70)、[scripts/offertoday/offertoday.py:125–146](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:125)、[front/app/offertoday/page.tsx:14–49](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/offertoday/page.tsx:14)、[front/lib/platform-navigation.ts:174–200](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/lib/platform-navigation.ts:174)。 | 未配置、正在等 Chrome 扩展授权、附着完成、附着超时／失败、已有连接已关闭或不兼容、工作台忙。 | 操作人显式将现有 Chrome 通过扩展附着。[WorkbenchController.java:67–68](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchController.java:67)、[scripts/offertoday/offertoday.py:224–249](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:224)、[front/app/offertoday/page.tsx:17–49](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/offertoday/page.tsx:17)。 | 附着只核验浏览器连接。未找到独立账号登录检查接口、浏览器资料占用状态、验证码探针或站点限流状态的依据。共享执行槽占用会由工作台单独报错。[WorkbenchRunner.java:477–506](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:477)、[scripts/offertoday/offertoday.py:125–146](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:125)、[scripts/offertoday/offertoday.py:224–249](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:224)、[front/app/offertoday/page.tsx:38–49](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/offertoday/page.tsx:38)。 |
| 公开读取状态来自标签页及识别到的客户端版本、岗位卡和同岗详情。[WorkbenchRunner.java:613–648](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:613)、[scripts/offertoday/offertoday.py:148–169](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:148)、[scripts/offertoday/offertoday.py:188–221](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:188)、[scripts/offertoday/browser.js:36–71](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:36)、[scripts/offertoday/browser.js:100–139](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:100)、[scripts/offertoday/browser.js:154–191](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:154)。 | 标签页不对、页面有未保存草稿或弹窗、重定向、客户端版本未知、列表变化、详情不足或岗位开放状态待核实。新版详情若出现「登入查看完整職位描述」，明确保留为预览。 | 读当前已加载的港区公开职位，单次最多四十条。候选读取可取同岗公开详情，也可显式配置匿名港区搜索，使用临时无账号资料的浏览器。仓库记录匿名公开全文读取已实站通过。[WorkbenchRunner.java:621–648](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:621)、[scripts/offertoday/offertoday.py:188–221](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:188)、[scripts/offertoday/public-browser.mjs:1–35](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/public-browser.mjs:1)、[scripts/offertoday/browser.js:112–137](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:112)、[docs/platforms.md:16](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/platforms.md:16)。 | 只读流程不点击聊天／申请、不登录、不上传或外发，不猜测尚未加载的翻页。读取中看到登录门槛只说明该详情受限。[scripts/offertoday/browser.js:112–137](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:112)、[scripts/offertoday/browser.js:176–190](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:176)、[scripts/offertoday/offertoday.py:188–221](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:188)。 |
| 外发资格由浏览器脚本中的两套版本绑定决定；任务界面另展示占位和分阶段回执。[scripts/offertoday/browser.js:12–25](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:12)、[scripts/offertoday/browser.js:196–223](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:196)、[scripts/offertoday/offertoday.py:348–412](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:348)、[front/app/workbench/page.tsx:677–688](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/workbench/page.tsx:677)、[front/lib/platform-navigation.ts:207–237](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/lib/platform-navigation.ts:207)。 | 默认脚本在外发登记前停止，报告需人工处理。脚本已配置或按钮可点时仍会触发此拦截。占位后无新回执的任务保留待核实。任务协议列出验证码等人工介入条件。[front/app/workbench/page.tsx:285–292](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/workbench/page.tsx:285)、[scripts/offertoday/browser.js:196–223](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:196)、[scripts/offertoday/offertoday.py:364–412](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:364)、[WorkbenchService.java:928–933](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:928)。 | 代码有文字首联、附件选择／上传、独立简历回执的实现和隔离测试合同。仓库另记录临时受控工具在既有会话完成一次简历送达。[scripts/offertoday/browser.js:680–786](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:680)、[scripts/offertoday/offertoday.py:377–399](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/offertoday.py:377)、[scripts/offertoday/test_browser_fixture.py:221–225](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/test_browser_fixture.py:221)、[scripts/offertoday/test_browser_fixture.py:605–617](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/test_browser_fixture.py:605)、[docs/offertoday-v1.md:5](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/offertoday-v1.md:5)、[docs/platforms.md:16](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/platforms.md:16)。 | 两套生产发送绑定均为空，随仓库交付的脚本不能自动首联、上传或发送简历，不能确认原生正式申请。没有自动招聘进度查询，也不回退官网。一次简历送达只覆盖对应会话。[scripts/offertoday/browser.js:24](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:24)、[scripts/offertoday/browser.js:196–223](/Users/liuqingyuan/work/get_jobs_upstream_sync/scripts/offertoday/browser.js:196)、[WorkbenchService.java:338–347](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:338)、[WorkbenchService.java:681–701](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:681)、[front/lib/platform-navigation.ts:207–248](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/lib/platform-navigation.ts:207)、[docs/offertoday-v1.md:5](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/offertoday-v1.md:5)。 |

## 官网

| 状态从哪里来 | 可观察状态 | 已实现的动作 | 明确不支持或未接通的能力 |
| --- | --- | --- | --- |
| 总览读 `runtime.agentConfigured`，工作台另读共享 `runtime.busy`。配置取自可信本机外部命令参数，默认空数组。[WorkbenchConfiguration.java:37–45](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConfiguration.java:37)、[WorkbenchRunner.java:111–124](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:111)、[WorkbenchRunner.java:139–153](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:139)、[front/lib/platform-navigation.ts:316–349](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/lib/platform-navigation.ts:316)、[front/app/workbench/page.tsx:593–596](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/workbench/page.tsx:593)。 | 执行器未配置、已配置、共享执行槽忙、未取得运行状态。已配置只表示有命令，实际启动还可能失败。[WorkbenchRunner.java:412–423](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:412)、[front/lib/platform-navigation.ts:316–338](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/lib/platform-navigation.ts:316)。 | 将授权官网列表及岗位详情读取委托给通用执行器，工作台校验范围、预算、输出格式和全文标记。[WorkbenchRunner.java:699–730](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:699)、[WorkbenchRunner.java:965–970](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:965)、[WorkbenchCandidates.java:336–387](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchCandidates.java:336)。 | 未内置任意官网／招聘系统的通用站点驱动。未找到统一的官网账号连接、登录、验证码、浏览器资料占用或站点限流检测接口的依据。读取缺会话或版本不明时由受信执行器报告例外。[WorkbenchRunner.java:111–124](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:111)、[WorkbenchConnections.java:34–49](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchConnections.java:34)、[WorkbenchCandidates.java:348–364](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchCandidates.java:348)、[WorkbenchRunner.java:699–730](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:699)、[docs/platforms.md:15](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/platforms.md:15)。 |
| 单岗任务事件由执行器回报，服务端校验已批准快照和提交回执。验证码、补充答案、新声明、改公开个人资料等属于任务级人工阻塞。[WorkbenchService.java:554–598](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:554)、[WorkbenchService.java:699–745](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:699)、[WorkbenchService.java:919–942](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:919)、[front/app/workbench/page.tsx:675–689](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/workbench/page.tsx:675)。 | 可观测执行未启动、执行器启动失败、待人工补充、已登记申请回执或退出后结果仍待核实。无统一的站点级登录状态；缺会话由本次读取或任务结果体现。[WorkbenchRunner.java:412–423](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:412)、[WorkbenchService.java:732–745](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:732)、[WorkbenchService.java:886–898](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:886)、[WorkbenchCandidates.java:359–363](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchCandidates.java:359)。 | 已批准单岗可把冻结简历交给受信执行器，按任务授权处理附件和一次申请提交。官网申请处于已提交或结果待核实时，可显式发起只读进度核对，查询任务没有简历附件。[WorkbenchService.java:338–356](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:338)、[WorkbenchService.java:554–598](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:554)、[WorkbenchService.java:923–941](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:923)、[WorkbenchRunner.java:1054–1058](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:1054)。 | 外部命令自行负责具体网页与附件动作，逐站能力待验收。工作台没有通用文本首联、自动招聘进度监控或结果不明时自动重投。仓库记录一次官网试点正文与简历送达，正式申请仍待核实。[WorkbenchRunner.java:129–145](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchRunner.java:129)、[WorkbenchService.java:886–898](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:886)、[WorkbenchService.java:923–941](/Users/liuqingyuan/work/get_jobs_upstream_sync/src/main/java/com/getjobs/application/workbench/WorkbenchService.java:923)、[front/app/workbench/page.tsx:688](/Users/liuqingyuan/work/get_jobs_upstream_sync/front/app/workbench/page.tsx:688)、[docs/platforms.md:15](/Users/liuqingyuan/work/get_jobs_upstream_sync/docs/platforms.md:15)。 |

## 原型可用的中文人话状态清单

### Boss

- 已观察到登录
- 请在浏览器中完成登录或安全验证
- 浏览器资料正被占用
- 平台限制了访问，任务已停止
- 核准后可尝试发送首条消息
- 双方打过招呼后可发送简历
- 不支持提交正式申请

### JobsDB

- 上次打开时已核实登录
- 请在浏览器中完成登录
- 正在尝试验证，未通过时需到浏览器处理
- 独立浏览器资料正被占用
- 可读取已加载岗位和详情
- 材料与答案核对后可尝试单岗申请

### OfferToday

- 请在浏览器扩展中授权连接
- 浏览器已接入，账号登录还未核实
- 可读取公开岗位
- 职位仅显示预览，全文需要登录
- 当前页面无法识别，请人工核对
- 自动联系和简历发送暂未开放

### 官网

- 尚未配置官网执行器
- 执行器已配置，网站连接待任务核验
- 执行器正忙，请稍后再试
- 可尝试读取范围内的官网岗位
- 需要人工处理验证或补充资料
- 申请回执待核实，请勿重复提交

## 2026-11-30 现场观察

### Chrome 直连与验证（UTC+8）

- 早前通过 Playwright 启动的 Chrome for Testing 和正式 Chrome 均遇到 Cloudflare Turnstile。正式 Chrome 在 07:33–07:37 三次收到列表主文档 HTTP 403，响应头为 `cf-mitigated: challenge`。用户报告，自己的日常 Chrome 走 VPN，通常手动点一次就能通过。
- 这次由读取器启动正式 Google Chrome 158.0.8127.37，使用 `/tmp/jobpilot-live/profile/chrome` 和 `--no-proxy-server --proxy-bypass-list=*`，系统代理与 VPN 保持开启。Playwright 1.65.2 通过本机端口 9222 接管新标签页，`/json/version` 报告 CDP 协议 1.3。直连参数作用于这个 Chrome 的代理选择，系统级 VPN 的实际出口 IP 未测量。
- **直连后的首次访问仍出现验证。** 07:40:26 列表入口 `https://hk.jobsdb.com/jobs` 返回 307，07:40:27 返回 403 和 `cf-mitigated: challenge`。标题为 `Just a moment...`，地址短暂带 Cloudflare 查询参数，截图可见 `Performing security verification`。读取器提示一次并观察原标签。07:40:32 同一列表主文档返回 200，验证头消失，随后读到岗位。工具全程没有点击验证控件；是否有人手动点击，浏览器日志无法确认。需要交互的验证只由用户手动完成，不使用自动求解器。
- 07:40:32–07:41:08 导航两个列表页及 40 个同岗详情，达到 40 岗上限，读取 40、新增 40、跳过 0，退出码 0。07:44 复用同一 Chrome 复读前三岗，入口直接返回 200，读取 3、新增 0、跳过 0，达到本次 3 岗上限。读取标签已关闭，专用窗口仍开着。截图仅存本机 `/tmp/jobpilot-live/evidence/`，验证页为 `jobsdb-20261130-074027-218837.png`，正常列表与详情分别为 `real-list.png` 和 `real-detail.png`。

### 从实际页面核对的选择器

| 对象 | 本机 Chrome 观察 | 读取器处理 |
| --- | --- | --- |
| 列表卡片、编号 | `/jobs` 列表第一页有 30 个不同编号，标题锚点为 `a[data-automation="jobTitle"]`。链接形如 `/job/96186825?type=standard&ref=search-standalone&origin=cardTitle#sol=…`。同卡还有覆盖层链接。 | 从标题链接的路径取编号，忽略查询串和片段，同岗只计一次。 |
| 下一页 | `a[rel~="next"]` 的完整属性是 `rel="nofollow next" data-automation="page-2" aria-label="Next" href="/jobs?page=2"`。同地址的数字按钮只有 `rel="nofollow"`。07:40:59 实际到达 `/jobs?page=2`，主文档 200。 | 按 rel 中独立的 `next` 取 href。已有解析适配此形态，已增加回归用例。 |
| 详情地址 | 从首张卡片取编号后打开 `https://hk.jobsdb.com/job/96186825`，最终地址与目标相同，返回 200。该页未见 `link[rel="canonical"]`。 | 核对最终 URL 的站点、路径和岗位编号。 |
| 标题、雇主、地区、正文 | 在该详情页分别命中 `h1[data-automation="job-detail-title"]`、`span[data-automation="advertiser-name"]`、`span[data-automation="job-detail-location"]`、`div[data-automation="jobAdDetails"]`，各一处。正文容器可见文本长 2063 字符。 | 现有字段均命中。备用标记 `job-title`、`job-detail-advertiser`、`page-next` 未由本次抽查证实。 |
| 截断 | 抽查的完整详情中未见「查看完整职位／查看完整職位」链接或按钮；截断页的真实控件仍待观察。 | 仅接受同岗、标题和雇主齐全、正文至少 120 字符的详情。正文末尾有省略号或展开提示、页面有「查看完整职位／查看完整職位」链接或按钮时跳过。保留原判据。 |

### 本地工作台复核

用 `/tmp/jobpilot-live` 创建 Flask 测试客户端。`GET /platforms/jobsdb` 返回 200，「已发现」含 40 个与本轮真实 JD 关联的不同别名。逐个打开这 40 个详情均返回 200，摘要与库中记录一致，均有五步时间线及「尚未上传 / 尚未申请 / 未送达」。例如 `/vacancies/jobsdb-96186825` 显示 **Store Manager 店鋪主管**。复读后仍有 40 个真实别名；attempt、claim、已用外发次数均为 0。

## 2026-11-30 投递流程现场观察

岗位 **96135071 · Backend Engineer** 来自本机已入库的 40 岗，本轮只打开这一个岗位。以下时间均为 UTC+8。

| 环节 | 原标签观察 |
| --- | --- |
| 详情和入口 | 同岗详情的 `jobAdDetails` 正文 1544 字符，未触发截断判据。可见链接为 `a[data-automation="job-detail-apply"]`，文字为 `Quick apply`，href 为 `https://hk.jobsdb.com/job/96135071/apply`。直接打开 href，未点击申请按钮。 |
| 登录和验证 | 申请页转到 `login.seek.com/login`，标题为 `Candidate Sign In - SEEK`，该页加载了 Turnstile iframe。提示人工登录后，08:02:39 原标签返回同岗申请页，显示账号菜单、已存简历和进度导航。未记录凭证，未操作验证控件。 |
| 步骤与问卷 | `nav[aria-label="Progress bar"]` 中依次为 `Choose documents`、`Update Jobsdb Profile`、`Review and submit`，当前按钮带 `aria-current="step"`。该岗未列雇主问卷步骤，选文档页也未见问卷控件。空答案对象通过校验。其他岗位的 `questionnaire.*` 单选、多选和下拉控件仍待实站核对。 |
| 上传控件 | 简历专用输入为 `input[type=file]#resume-fileFile`，同一父元素内有一个 `Upload` 按钮。另有头像和求职信文件输入。文档选项是 `input[type=radio]`，本次组名为 `document-select-_r_7_`。关联 label 给出文件名，value 为独立编号。 |
| 上传结果 | 08:05:23 取得 upload 占位，向简历输入框交付一次英文 PDF，读回所选文件大小为 71,104 字节。30 秒内未出现新编号。随后只读复查仍有 10 个 radio，其中 9 份已有文档和 1 个不附简历选项，匹配本次 PDF 名称的 radio 为 0。已选值仍属于旧文档。 |
| 复核和提交 | 停在 `/job/96135071/apply` 的选文档步骤。导航中的 `Review and submit` 是步骤名。本次未观察到复核页文件名、复核选中值或最终提交控件。适配器的 `/apply/review`、可见文件名、选中 radio 与 `Submit application` 判据由离线用例覆盖，仍待实站确认。 |
| 外部 ATS | 本次未遇到。适配器核对申请链接和导航后的主文档。已知 SEEK 登录地址识别为登录墙，离开香港站的其他申请目标按外部 ATS 停止。 |

现场版本在等待新 radio 时超时返回 `ERROR`，未进入 `judge_upload`，也没有调用 `record_evidence`。SQLite 回显为「上传结果未明 / 尚未申请 / 未送达」。仅有 upload 占位，无证据。两项授权均通过 `ledger.set_authorization` 设置，上限各 1，到期为 2026-12-07 00:01:07 UTC。upload 已用 1、apply 已用 0。选文档页截图在本机 `/tmp/jobpilot-live/evidence/delivery-96135071-stop.png`。

交付版本通过简历旁的 Upload 按钮取得文件选择器，再核对其输入元素。30 秒未见新增会复读当前选项，交给判定函数返回未明。该改动仅作离线验证，保留原占位与原标签，未二次上传。

### 96186090 第二岗实测（2026-11-30，UTC+8）

专用直连 Chrome 的 JobsDB 列表显示账号控件 `account name`。英文岗位 **96186090 · SRE/ DevOps Lead- Financial Services** 的 `Quick apply` 链接和申请页主文档均在 `hk.jobsdb.com/job/96186090/apply`，未遇外部 ATS。页面依次列出 `Choose documents`、`Update Jobsdb Profile`、`Review and submit`。选文档页无 `questionnaire.*` 控件，导航无雇主问卷步骤，CLI 使用空答案。

| 观察点 | 实测结果 |
| --- | --- |
| 文件选择器 | 08:17:59 点击可访问名为 `Upload` 的按钮一次。原生选择器关联 `input[type=file]#resume-fileFile`。该 input 的 `multiple=false`、`hidden=false`、CSS 为 `display:none`。完整 `accept` 为 `.doc,application/msword,.docx,application/pdf,application/rtf,application/vnd.openxmlformats-officedocument.wordprocessingml.document,text/plain`。交付 FilePayload 后读回一份 71,104 字节的英文 PDF。 |
| 上传请求 | 选文件后，`hk.jobsdb.com` 的 `POST /graphql` 返回 200，随后浏览器向文档存储主机 `fes-ca-graphql-prod-doc-uploads-ap-southeast-2.s3.ap-southeast-2.amazonaws.com` 发起 `POST /`。浏览器记录耗时 75.0 秒，控制台对该主机报告 `net::ERR_CONNECTION_TIMED_OUT`，未收到 HTTP 状态码。其余控制台错误包含资源连接重置和 `unload` 权限策略提示。 |
| 文档编号与判定 | 上传前后及存储请求超时后，`document-select-_r_7_` 组均有 10 个不同的 value，原有的一个选中值保持不变。30 秒观察窗口结束时 `judge_upload` 返回空证据及「没有新增选项」。CLI 返回 `UNKNOWN`（退出码 1），账本为 `claims=["upload"]`、`evidence={}`。存储请求超时是本次未出现新编号的直接线索。 |
| 停止位置 | 同岗选文档页，未进入复核页，文件名出现次数和复核页选中值均未取得。点击记录只有 `Upload`，无 apply 占位。选文档页截图在本机 `/tmp/jobpilot-live/evidence/retry-96186090-stop.png`。本轮只操作这一个新岗位。 |

管理台使用回环 HTTP、会话 cookie、表单 CSRF token 和同源 Origin。两次 `POST /platforms/jobsdb/authorization` 分别保存 upload 和 apply，均返回 303，Location 均为 `/platforms/jobsdb`。重新 GET 返回 200，以下四项均与 `ledger.status` 一致。

| 动作 | 上限 | 续授权后已用 / 有效余量 | 本岗停止后已用 / 有效余量 | 到期（UTC） |
| --- | ---: | ---: | ---: | --- |
| upload | 3 | 1 / 2 | 2 / 1 | 2026-12-07 23:59:59 |
| apply | 3 | 0 / 3 | 0 / 3 | 2026-12-07 23:59:59 |

### 上传网络路径与文档命名

2026-11-30，UTC+8。使用正式 Chrome 158.0.8127.37 和原登录 profile，通过 CDP 新开一个未占用岗位的标签页，只在 Choose documents 选择了一次英文 PDF。账户和页面原始记录保存在本机数据目录的 `upload-route/`。

**系统代理。** `scutil --proxy` 的 `HTTPEnable`、`HTTPSEnable`、`SOCKSEnable` 均为 1，三个端点均为 `127.0.0.1:7897`。`ProxyAutoConfigEnable=0`，`FTPPassive=1`，没有单列 `ExcludeSimpleHostnames`。`ExceptionsList` 含 `127.0.0.1`、`192.168.0.0/16`、`10.0.0.0/8`、`172.16.0.0/12`、`localhost`、`*.local`、`*.crashlytics.com`、`<local>`。现场能使用显式 HTTP 代理。CDP 对端反映浏览器的代理选择，系统 VPN 的下层路由未测。

**Chrome 分流。** 单独传 bypass 列表时，`GET https://hk.jobsdb.com/robots.txt` 返回 200，CDP 对端仍为本机代理。NetLog 显示 Chrome 采用了系统例外列表。专用启动器因此在系统同时启用手动 HTTP 和 HTTPS 代理时读取各自端点，传入下列两个独立参数。自动代理配置继续由系统处理。[Chromium 网络参数说明](https://www.chromium.org/developers/design-documents/network-settings/)

```text
--proxy-server=http=127.0.0.1:7897;https=127.0.0.1:7897
--proxy-bypass-list=hk.jobsdb.com;*.jobsdb.com;*.seek.com;*.seekcdn.com
```

存储主机为 `fes-ca-graphql-prod-doc-uploads-ap-southeast-2.s3.ap-southeast-2.amazonaws.com`。下表耗时取收到 HTTP 响应的时刻，超时项取等待时长。

| 路径 | 请求 | 响应与耗时 |
| --- | --- | --- |
| 此前专用 Chrome 全直连 | JobsDB 上传前的 `POST /graphql`，随后 S3 `POST /` | GraphQL 200。S3 等待 75.0 秒后报 `ERR_CONNECTION_TIMED_OUT`，未收到 HTTP 响应。 |
| 本轮独立连通性对照 | 对同一 S3 主机各发一次无凭证 `HEAD /` | 直连在探针的 8.01 秒限时到期。经本机代理 CONNECT 200，1.14 秒收到存储端 403。 |
| 分流后的 JobsDB | 同岗详情与申请页主文档 | 均直连 `172.64.148.120:443`，分别在 1.020 秒、0.366 秒返回 200，两次导航均未出现验证页。 |
| 分流后的上传 | JobsDB `POST /graphql` → S3 `POST /` → JobsDB `POST /graphql` | 上传前置请求 200（0.417 秒）。S3 的 CDP 对端为 `127.0.0.1:7897`，1.522 秒返回 204。随后的 GraphQL 请求 200（1.095 秒）。 |

**页面上的文档。** 选文件后约 3.32 秒，`document-select` 从 10 个 radio 增至 11 个，其中包含不附简历选项。唯一新增的 radio 有独立 UUID，且为唯一选中项。其可访问名和可见标签均与原 PDF 文件名完全相同。既有简历中既有长十六进制串加扩展名，也有普通文件名。上传期间没有新的主文档请求，仍在 Choose documents。

| 位置 | 可核对的字段 |
| --- | --- |
| 同岗复核页 `/apply/review` | 两次 Continue 依次进入 Update Jobsdb Profile 和 Review and submit。`Documents included → Resumé` 只有原文件名，全页可见文本中恰好一次。没有文档 radio、可见 UUID 或含该 UUID 的元素属性。 |
| 账户 Profile → Add or manage resumés，`/profile/me/resume` | 管理窗口显示同一原文件名，条目的 `data-automation="resume-item-<UUID>"` 与选文档页的 value 相符。共有 10 份已存简历，新文件标为 Default。选文档时「Make this my default resumé」已勾选，账户页提示默认简历对雇主可见。 |

这次上传路径诊断没有运行投递命令或写入账本。诊断结束时标签停在复核页，此前两岗的 upload 占位仍未取证。

### 复核页如何确认本次上传

同岗复核页的 `Documents included → Resumé` 以文件名展示简历。本次核对的文件名位于 `[data-testid="resume-upload"]`。这里没有 `document-select` radio，也不显示文档 UUID；原实现再次读取选中 radio 得到空串，因而将匹配的文件误判为「复核页文件不匹配」。

选文档页上传前后须恰好新增一个选项，其可见标签须与交付的原文件名完全一致。`platform_ref` 取该选项的非空 value，并核对实际选中值。即使标签、实际选中值和复核页文件名都一致，value 等于文件名也无法证明平台分配了独立编号。

进入同岗复核页后，目标文件名须恰好可见一次。出现其他文件名、缺失或重复均保留未明占位。页面有文档 radio 时，确认值取自该页实际选中项（`review_radio`）；没有 radio 时，确认值取自离开选文档页前读回的选中项（`choose_documents`）。两种来源都必须与新增编号相符。这样即使文档库中已有同名简历，仍可凭本次新增且选中的编号区分上传记录。

### 岗位 96183421 的详情页验证

2026-11-30，从诊断用的复核页返回同岗详情后，投递命令在 `claim_step(upload)` 前返回 `STOPPED("需要完成安全验证或验证码")`。随后通过 CDP 接管原标签时，地址仍是 `/job/96183421`，标题为 `Just a moment...`，存在 `challenges.cloudflare.com` 验证帧，页面没有加载岗位详情。等待约 75 秒时，在该标签的主文档响应中观测到 `cf-mitigated: challenge`。专用 Chrome 沿用原有代理分流参数。

现场等待时由用户操作验证控件。每 5 秒只读一次原标签，最多等待 900 秒，期间不刷新。核对标题、验证帧及接管后可观察到的主文档响应头；接管前的响应头记为未知。继续的条件是同岗详情或申请表已加载，且验证标记已消失。导航后等到 `domcontentloaded`，再留 5–10 秒让页面稳定，避免短时间重复访问同一地址。

本次从 09:17:49 等到 09:32:49（UTC+8）。含起止点共 181 次观察，标题始终为 `Just a moment...`，均未出现岗位详情或申请表。到期时最近的主文档响应仍带验证头。保留原标签与超时截图，未启动投递命令。前后两次只读账本结果相同：该岗 `claims=[]`、`evidence={}`，平台 upload 已用 2/3、apply 已用 0/3。本次没有生成新文档编号或复核页判定。

### 冷却后单次访问 96183421

2026-11-30 20:08:30（UTC+8），距上轮最后一次观察约 10 小时 36 分。专用 Chrome 窗口已关闭，其进程仍使用原 profile、代理分流参数和 CDP 端口 9222。在空白标签主动导航到该岗详情 1 次，期间未刷新。第 1.36 秒和第 140 秒分别记录到该路径的主文档响应，两次均为 HTTP 403，带有 `cf-mitigated: challenge`。

前 60 秒未自动放行，随后提示人工验证，每 5 秒只读观察原标签。共记录 45 次采样，其中 44 次读到标题 `Just a moment...`，均无岗位详情，39 次看到验证帧。第 220 秒未能读取页面，第 225 秒检测到原标签已关闭，CDP 中也已无页面。人工等待实际约 165 秒，因关页提前结束。未重开标签，关页前未保存本轮截图。

投递 CLI 未启动，没有新增文档 UUID，也没有复核页、`review_source` 或 `judge_upload` 结果。关页后与访问前的只读账本快照一致，该岗 `claims=[]`、`evidence={}`。平台 upload 已用 2/3，apply 已用 0/3，两项均于 2026-12-07 23:59:59 UTC 到期。原始观察、主文档响应及前后快照在本机 `/tmp/jobpilot-live/evidence/96183421-cooldown-4SFMny/`。

### 账户简历库

2026-11-30 20:12（UTC+8），通过既有专用 Chrome 读取 `https://hk.jobsdb.com/profile/me/resume`。主文档返回 HTTP 200，未带 `cf-mitigated` 验证头。初始页面外壳先出现，资料卡和管理窗口随后加载。此次只导航一次。

| 读取项 | 现场 DOM 依据 |
| --- | --- |
| 清单与数量 | `[data-automation="resume-form-drawer"]` 下的 `resume-item-list` 包含 10 个 `li`。资料卡 `resume-card` 的 `resume-edit-link` 同时显示 `Add or manage resumés (10)`。管理标题旁有 `Saving` 和 `Saved` 两段状态文字，仅凭这些文字不能确认清单已加载。 |
| UUID 与文件名 | 每个列表项内有一个 `data-automation="resume-item-<UUID>"`。可见文件名与条目按钮 `aria-label="Options for <原文件名>"` 一致。资料卡还显示一份默认简历，UUID 与管理列表中的同一条相同。 |
| 默认与可见性 | 默认条目内有 `resume-is-default-<UUID>` 徽标，显示 `Default`。资料卡中的对应 UUID 旁有完整提示 `This resumé is visible to employers.`，其中链接指向 `/profile-privacy/`。此次只有这一份得到对雇主可见的标记。 |
| 平台时间 | 每份简历的名称下方有独立的 `Added …` 文本。本轮出现 `Added about 12 hours ago`、`Added 4 days ago` 等相对时间，按原文保存。 |

本次同步的 10 条写入本机，在 JobsDB 平台页经 HTTP GET 逐条核对。账户清单的文件名、完整 UUID 和截图保存在本机数据目录。实站空账户的页面结构尚待观察。

### 使用平台已有简历投递

账户简历库与选文档页用同一平台 UUID 标识文档。选用资料库文档时，先将明确指定的 UUID 与当前选项及其文件名核对，再占用一次 upload 额度并读取实际选中值。复核页须恰好出现一次目标文件名，其他文件名会使结果保持未明。`review_source` 指明确认值取自选文档页还是复核页。确认后 upload 的 `platform_ref` 保存已有 UUID，`source` 保存 `platform_library`。提交证据另取同岗成功页和可见成功文案。

本轮使用数据目录里的 `delivery.json` 指定默认英文 PDF 和文档 UUID。CLI 保持默认停在复核页。现场启动脚本一次调用 `jobsdb_apply_cli.main`，仅在本次进程为指定岗位构造 `JobsDBSource(..., allow_submit=True)`。原始观察和截图保存在本机数据目录。

2026-11-30 20:23:46（UTC+8），专用 Chrome 首次打开岗位 96183421 的详情页，主文档返回 HTTP 403，响应头为 `cf-mitigated: challenge`。20:26:11 原标签再收到同样的验证响应。20:28:17 浏览器报告原页已关闭，人工等待提前结束。稍后 CDP 页面列表为空。第一次连接因 Chrome 拒绝下载设置而结束，未进入页面；随后以既有只读入口使用的 CDP 兼容选项连接，以上记录均来自这一次现场导航。

本轮提交调用与点击均为 0。该岗前后无占位或证据，未进入复核页，未运行 `judge_submit`，平台申请时间无法核对。通过回环 HTTP GET 核对岗位详情和平台列表，两页均返回 200，目标行均为「尚未上传／尚未申请／未送达」。截图位于本机 `/tmp/jobpilot-live/evidence/96183421-library-1EXhQs/verification.png`，同目录的 `events.jsonl`、`result.json` 和 `local-check.json` 保存响应时间、退出原因及账本和两页的核对结果。

## 2026-11-30 真实投递 96183421

三次 Cloudflare 拦截后的处理见 [ADR 0002](adr/0002-jobsdb-scrapling-delivery.md)。投递命令现在用 Scrapling 0.4.15 + Patchright 1.63.0 启动可见真实 Chrome，复用 `/tmp/jobpilot-live/profile/chrome`，JobsDB 直连、S3 文档存储走本机代理。求解只在提交点击前调用。

### 第一次到复核页与占位

22:51:53 启动，详情页主文档 200，无 `cf-mitigated`；标题为 **Senior Java SA - Leading Fintech Firm - HKD$50K - HKD$54K per month + bonus**，雇主 DJRecruit Asia，正文 2,167 字符。22:51:57 申请页 200。22:52:07 选中账户简历库的默认英文 PDF。这是已有文档路径，不新上传文件，消耗一次 upload 授权（已用 2→3）。文档 UUID 与文件名只保存在本机账本与账户简历库。

22:52:20 页面已到 `/job/96183421/apply/profile`，但更新资料页的导航仍高亮 `Choose documents`。旧的步骤判定只看导航高亮，把这次切换当作未加载，12 秒后命令以 `UNKNOWN` 退出。此时 upload 已有占位、无证据；没有新文件上传，也没有提交。关页前截图 `last-page.png`。

### 用复核页补齐 upload 证据

步骤判定改为以申请地址为准，并把步骤切换等待上限提高到 30 秒。22:53:54 只读重开申请，22:54:00 读到 11 个文档选项，指定 UUID 的唯一标签与文件名一致；选中后 22:54:01 到复核页，目标文件名恰好出现一次，其他文件名 0 个。判定返回 `platform_ref` UUID、`filename` 与 `source: platform_library`，由 `record_evidence` 记入原占位；没有新占额度、没有上传文件、没有提交。截图 `review.png`。

### 提交一次

22:54:15 的一次启动在写结果文件时因同名文件已存在而退出，未启动浏览器、未执行页面动作。22:54:21 重新启动，`delivery.json` 仍指定同一 UUID。详情与申请页均 200，22:54:30 选中同一文档，22:54:32 到复核页，22:54:34 调用提交并点击一次。22:54:37 主文档到 `https://hk.jobsdb.com/job/96183421/apply/success`，标题为 `Application sent | Jobsdb`，可见文本为 `Your application has been sent to DJRecruit Asia`。`judge_submit` 以同岗成功页 URL 记 apply 证据。提交点击后没有再导航申请表，也没有再求解验证。

| 账本项 | 现场值 |
| --- | --- |
| attempt 指纹 | `24435f15154597cd1d3ceef00015045fe34ae8fc052507a8ca17d5dd58c17476` |
| upload 占位 22:52:03 / 证据 22:54:02 | 平台文档 UUID、默认英文 PDF 文件名、`platform_library`（具体值见本机账本） |
| apply 占位 22:54:30 / 证据 22:54:37 | `https://hk.jobsdb.com/job/96183421/apply/success` |
| 授权 | upload 3/3 已用尽，apply 1/3，均到期 2026-12-07 23:59:59 UTC |
| 22:55:47 重跑 `--submit` | `SKIPPED`「已提交」，退出 0，账本快照逐字节相同，未启动浏览器 |

### 平台与本机页面

- 22:57 同岗详情 `https://hk.jobsdb.com/job/96183421` 返回 200，无验证头，显示 `You applied on 30 Nov 2026`，`Quick apply` 链接 0 个，账号仍登录。截图 `platform-job-applied.png`。
- 22:57 账户申请历史 `/my-activity/applied-jobs` 返回 200，标题 `Jobsdb - Applied jobs`，列表第一行为本岗（DJRecruit Asia、Hong Kong Island、$50,000–$54,000 每月），`Applied on Jobsdb 30 Nov 2026`。截图 `platform-applied-jobs.png`。
- 22:55 用回环 HTTP GET 本机 `/vacancies/jobsdb-96183421` 与 `/platforms/jobsdb`，均 200。岗位页和平台页的目标条目都显示「已上传（平台编号 …）」「已提交（平台凭据 https://hk.jobsdb.com/job/96183421/apply/success）」「已送达」；有效余量分别为上传 0/3、提交 2/3。截图 `local-vacancy.png`、`local-platform-target.png`。
- 提交后的第一次只读读取在 3 秒时看到匿名外壳（`Sign in`、无申请行），同一 profile 稍后等 8 秒即恢复账号标识与 `You applied on`。页面头部晚于主文档水合，只读核对要等账号标识出现；`platform-job-transient-shell.png` 是前者，`platform-job-applied.png` 是后者。

现场文件在 `/tmp/jobpilot-live/evidence/96183421-delivery-2251/`：`events.jsonl`、`submit-result.json`、`submit-receipt-text.txt`、`recovery.json`、`platform-verify.json`、`repeat-result.json`、`local_*.html` 与各截图。本机岗位页的五步时间线仍在「发现」阶段，三行状态来自账本；两者分离是现有实现，本次未改。
