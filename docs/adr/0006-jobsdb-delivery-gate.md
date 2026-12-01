# ADR 0006 · JobsDB 投递门控

2026-12-01

投递在建立 attempt 后做一次门控。门控优先使用本地采集的完整 JD。缺少本地全文时，通过来源只读岗位详情，保存为本地岗位供待处理与详情页使用。门控通过后，投递流程核对使用的 JD 与受评 JD 一致，再继续使用现有的问卷选值与授权。已送达的普通投递直接跳过，已有无证据占位走只读核对。`--reconcile-only` 遇到门控停手记录时，在恢复或创建 attempt 之前返回入口错误。 [Ticket #18](https://github.com/liu-qingyuan/jobpilot/issues/18)

门控模块向 Codex provider 发送标题、公司、最多 12,000 字符的 JD 和六组公共简历事实。硬约束名称由模型从输入推导。结构化结果使用逐项 `satisfied` / `unsatisfied` 和一个可空的升级原因。任一项未满足优先拒绝，其次处理明确升级，最后比较分数和 `ai.json` 的阈值。省略 `threshold` 时门控使用 70。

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
    Run -->|读资料或保存新岗位| Local["本地完整 JD 与公共简历"]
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
    Run->>Run: 加载 AI 配置及本地 JD
    opt AI 配置有效且本地缺少全文
        Run->>Source: 只读岗位详情
        Run->>Run: 存入本地岗位与完整 JD
    end
    opt 取得评审输入
        Run->>Gate: 岗位信息，JD，六组事实
        Gate->>Provider: complete
        Provider-->>Gate: 模型文本或错误
        Gate-->>Run: 已校验评审或错误
    end
    Run->>Run: 保存 gate.json
    alt 门控拒绝、升级或不可用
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
    Gate --> GateStopped: 拒绝、升级或不可用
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
        +review(job, jd, facts, provider) GateReview
    }
    class GateReview {
        +score
        +constraints
        +gaps
        +evidence
        +advice
        +escalation
        +jd_truncated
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
