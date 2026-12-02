# ADR 0006 · JobsDB 投递门控

2026-12-01

投递在建立 attempt 后做一次门控。门控优先使用本地采集的完整 JD。缺少本地全文时，通过来源只读岗位详情，保存为本地岗位供待处理与详情页使用。门控通过后，投递流程核对使用的 JD 与受评 JD 一致，再继续使用现有的问卷选值与授权。已送达的普通投递直接跳过，已有无证据占位走只读核对。`--reconcile-only` 遇到门控停手记录时，在恢复或创建 attempt 之前返回入口错误。 [Ticket #18](https://github.com/liu-qingyuan/jobpilot/issues/18)

门控模块向 Codex provider 发送岗位标题、公司、JD、六组公共简历事实和本次选用的简历正文。以公共简历事实为先，正文补充工作经历、项目、职责及日期等证据。JD 和正文各取前 12,000 字符，各自在评审输入和结果中标记是否截断。正文沿用 JD 的字符预算，给多段经历留出空间，并将两段长文本的总输入限制在 24,000 字符以内。

正文提取复用本次投递已读取的简历字节。`.docx` 用标准库读取 `word/document.xml` 的正文，`.txt` 和 `.md` 按 UTF-8 读取，可带 BOM。PDF、其他不支持的格式、损坏文件和无正文文本的文件会使门控不可用，停因包含「简历正文无法读取，无法核验经历类硬约束」。此时跳过岗位详情读取和模型调用。

问卷优先使用显式答案。AI 作答复用门控已提取的同一份简历正文，并按相同规则发送前 12,000 字符。`resume_truncated` 标记是否有省略。人工放行遇到问卷缺题时从已读字节提取正文，无法提取时传入空正文。

公共简历事实优先，简历正文补充候选人的工作经历、项目、职责和日期等证据。多选题逐项选择有明确证据支持的选项。语言、证书和年限均须有证据。只有两份资料都无法为该题提供足够依据时，AI 才升级并说明具体缺少的信息。选值须属于题目选项集合。

模型只从 JD 原文明示的强制资格识别硬约束，包括工作签证或工作权利、执业执照及必需的学位、经验年限、语言等级等。资格要求以原文为准，不从岗位类型、公司所在地区或行业惯例推断。并列职级、二选一资格和范围式要求各合为一条约束，采用候选人可满足的最低档，例如 `1–3 years` 取 1 年。每条约束的 `evidence` 引用对应的 JD 原文短语，有备选档时注明所采用的档次。沟通、主动性、独立工作、团队协作、抗压、时间管理等行为与软素质缺口仅记录在 `gaps` 和 `advice`。

结构化结果使用逐项 `satisfied` / `unsatisfied` 和一个可空的 `escalation`。只有有证据表明硬约束未满足时才判 `unsatisfied`。资料未提及且无法判断的必需资格仅在 `escalation` 写明约束、JD 原文短语和原因。JD 没有明确资格要求时，`constraints` 为空，仅按职责与候选人经历的相关性评分。

有效评审的放行条件是 `score >= threshold` 且没有 `unsatisfied` 硬约束。停因优先列出已确认未满足的硬约束，其次报告分数低于阈值。非空的 `escalation` 随评审写入 `detail.gate.escalation_note`，供核对并在评分池提示。满足放行条件的岗位继续走问卷、材料交接与提交。省略 `threshold` 时门控使用 70。

模型回复如果 JSON 无法解析，或未通过字段、类型、取值等结构校验，门控携带校验原因，以相同输入重试一次，最多两次调用。第二次校验通过时使用该评审。第二次仍不合法时记录校验原因，并与 Provider 调用错误一样按门控不可用处理。

门控停手直接结束 attempt，状态为 `failed/materials`。门控以独占方式创建 `evidence/<attempt_id>/gate.json`，保存完整评审或错误诊断。停手的账本详情保留可用评审和停因，通过的账本详情内联摘要。中断恢复从同一份证据读取摘要。证据路径冲突或写入失败时，账本保存可用评审和写入错误。门控在取得岗位详情前停下时，待处理按 JobsDB 岗位编号显示停因。JD 与评审输入不一致时，需要更新本地岗位资料再发起。

## 架构与调用关系 · 当前

```mermaid
flowchart LR
    Entry["CLI 或岗位页"] --> Run["run_delivery"]
    Run --> Ledger["ledger"]
    Run --> Source["JobsDBSource"]
    Source --> Browser["浏览器 · 详情与申请表单"]
    Run --> Records["只读对账"]
    Records --> Source
    Pages["待处理与岗位详情"] --> Ledger
```

## 架构与调用关系 · 目标

```mermaid
flowchart LR
    Entry["CLI 或岗位页"] --> Run["run_delivery"]
    Run --> Ledger["ledger"]
    Run -->|读资料或保存新岗位| Local["本地完整 JD 与公共简历事实"]
    Run -->|提取正文| Resume["本次选用的简历文件"]
    Run -->|缺少全文时读详情| Source["JobsDBSource"]
    Run --> Gate["job_gate.review"]
    Gate --> Provider["CodexProvider"]
    Run --> Evidence["gate.json"]
    Run -->|门控通过| Source
    Source --> Browser["浏览器"]
    Run --> Records["只读对账"]
    Records --> Source
    Pages["待处理与岗位详情"] --> Ledger
```

## 时序 · 当前

```mermaid
sequenceDiagram
    participant Entry as CLI 或岗位页
    participant Run as run_delivery
    participant Ledger as ledger
    participant Source as JobsDBSource
    Entry->>Run: 发起投递
    Run->>Ledger: open_attempt
    Run->>Source: observe 读取详情并进入申请表单
    Run->>Source: 按配置填写缺失的选值
    Run->>Ledger: claim_step，扣授权额度
    Run->>Source: 交接材料，按入口配置决定是否提交
    alt 成功取证
        Run->>Ledger: finish_attempt delivered
    else 失败或只读核对
        Run->>Source: 读取平台记录
        Run->>Ledger: 按对账结果结束 attempt
    end
```

## 时序 · 目标

```mermaid
sequenceDiagram
    participant Entry as CLI 或岗位页
    participant Run as run_delivery
    participant Ledger as ledger
    participant Source as JobsDBSource
    participant Gate as job_gate.review
    participant Provider as CodexProvider
    Entry->>Run: 发起投递
    Run->>Ledger: open_attempt
    Run->>Run: 授权预检通过后提取简历正文
    alt 正文无法读取
        Run->>Run: 记录门控不可用原因
    else 正文可读取
        Run->>Run: 加载 AI 配置及本地 JD
        opt AI 配置有效且本地缺少全文
            Run->>Source: 只读岗位详情
            Run->>Run: 存入本地岗位与完整 JD
        end
        Run->>Gate: 岗位信息，JD，六组事实，简历正文
        Gate->>Provider: complete
        Provider-->>Gate: 模型文本或错误
        opt 回复格式校验失败
            Gate->>Provider: 携带校验原因重试一次
            Provider-->>Gate: 模型文本或错误
        end
        Gate-->>Run: 已校验评审或错误
        opt 有 AI 升级备注
            Run->>Run: 记录 escalation_note
        end
    end
    Run->>Run: 保存 gate.json
    alt 门控拒绝或不可用
        Run->>Ledger: finish_attempt failed/materials
    else 门控通过
        Run->>Source: observe 并核对 JD
        alt JD 一致
            Run->>Source: 沿用现有选值与交接流程
            Run->>Ledger: claim_step 与 finish_attempt
        else JD 已变化
            Run->>Ledger: finish_attempt failed/materials
        end
    end
```

## 状态 · 当前

```mermaid
stateDiagram-v2
    state "申请表单与取证" as Applying
    state "只读对账" as Reconciling
    state "failed/materials" as Materials
    state "failed/submit" as Submit
    state "failed/reconcile" as ReconcileFailed
    [*] --> Running: open_attempt
    Running --> Applying
    Running --> Reconciling: 只读核对或准备错误
    Applying --> Delivered: 取得申请证据
    Applying --> Reconciling: 停手或失败
    Reconciling --> Delivered: 取得申请证据
    Reconciling --> Materials: 无材料记录
    Reconciling --> Submit: 有材料，无申请
    Reconciling --> ReconcileFailed: 无法完成对账
    Delivered --> [*]
    Materials --> [*]
    Submit --> [*]
    ReconcileFailed --> [*]
```

## 状态 · 目标

```mermaid
stateDiagram-v2
    state "门控评审" as Gate
    state "申请表单与取证" as Applying
    state "只读对账" as Reconciling
    state "failed/materials · 门控停手" as GateStopped
    state "failed/materials" as Materials
    state "failed/submit" as Submit
    state "failed/reconcile" as ReconcileFailed
    [*] --> Running: open_attempt
    Running --> Gate: 新一轮投递
    Running --> Reconciling: 只读核对或准备错误
    Gate --> GateStopped: 拒绝或不可用
    Gate --> Applying: 通过
    Applying --> GateStopped: JD 与受评文本不同
    Applying --> Delivered: 取得申请证据
    Applying --> Reconciling: 其他停手或失败
    Reconciling --> Delivered: 取得申请证据
    Reconciling --> Materials: 无材料记录
    Reconciling --> Submit: 有材料，无申请
    Reconciling --> ReconcileFailed: 无法完成对账
    GateStopped --> [*]
    Delivered --> [*]
    Materials --> [*]
    Submit --> [*]
    ReconcileFailed --> [*]
```

## 类图 · 当前

```mermaid
classDiagram
    class DeliverySource {
        <<Protocol>>
        +observe() Facts
        +answer(answers)
        +reconcile(filename, platform_ref)
    }
    class JobsDBSource
    class Facts {
        +jd
        +questions
        +selected_answers
    }
    DeliverySource <|.. JobsDBSource
    DeliverySource ..> Facts : observe
```

## 类图 · 目标

```mermaid
classDiagram
    class DeliverySource {
        <<Protocol>>
        +read_job() Job
        +observe() Facts
        +answer(answers)
        +reconcile(filename, platform_ref)
    }
    class JobsDBSource
    class Job {
        +title
        +company
        +jd
    }
    class Facts
    class JobGate {
        <<module>>
        +review(job, jd, facts, resume_text, provider) GateReview
    }
    class GateReview {
        +score
        +constraints
        +gaps
        +evidence
        +advice
        +escalation
        +jd_truncated
        +resume_truncated
    }
    class GateConstraint {
        +name
        +status
        +evidence
    }
    class CompletionProvider {
        <<Protocol>>
        +complete(messages) str
    }
    class CodexProvider
    class AIConfig
    DeliverySource <|.. JobsDBSource
    DeliverySource ..> Job : read_job
    DeliverySource ..> Facts : observe
    JobGate ..> GateReview : review
    JobGate --> CompletionProvider
    CompletionProvider <|.. CodexProvider
    CodexProvider --> AIConfig
    GateReview *-- GateConstraint
```
