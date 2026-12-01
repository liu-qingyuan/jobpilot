# ADR 0005 · 通过本机 Codex CLI 使用 ChatGPT 订阅

2026-12-01

Ticket #17 通过本机已登录的 Codex CLI 使用 ChatGPT 订阅。接口为 `CodexProvider(data_dir).complete(messages) -> str`，命令行提供 `status --data-dir DIR` 和 `complete --data-dir DIR --prompt TEXT`。Codex 负责本机凭据、请求协议和刷新。 [Ticket #17](https://github.com/liu-qingyuan/jobpilot/issues/17) · [父 spec #15](https://github.com/liu-qingyuan/jobpilot/issues/15)

## 方案取舍

- **get_jobs** 的 `get_jobs_upstream_sync/src/main/java/com/getjobs/application/service/CodexClient.java` 在临时目录运行 `codex exec`，忽略用户配置，清除两个 API key 环境变量，走 stdin 和最终答案文件。JobPilot 复用这条进程协议，并使用 POSIX 进程组处理超时。
- **goofish** 的 `goofish/goofish/codex.py` 也用子进程，保留原生 agent 配置，使用环境白名单、JSONL 事件及输出 schema 验证分类。JobPilot 使用纯文本答案，保留调用环境以继承 `PATH`、`CODEX_HOME` 和代理等设置。
- **Voxt** 的 `Voxt/Core/LLM/CodexOAuthCredentialProvider.swift` 读取 Codex 的 `auth.json`，刷新并回写令牌，然后为 `/backend-api/codex/responses` 加入鉴权头。直连方案让应用掌握 HTTP 协议，也要跟随凭据格式、刷新规则和服务端变化。原自建 OAuth 方案还需要浏览器授权、回环回调和 JobPilot 的独立凭据存储。选用 CLI 将这些职责交给 Codex。

## 进程协议

```bash
codex exec --ignore-user-config --ephemeral --skip-git-repo-check --sandbox read-only --color never -m <model> -o <answer_file> -
```

- `ai.json` 必须包含 `provider: "codex"` 和非空 `model`。`threshold` 的有效范围为 0–100。JobsDB 门控省略 `threshold` 时使用 70。独立 AI CLI 仍要求提供 `threshold`。`timeout` 可省略，默认 180 秒。省略必填项、字段非法或指定其他 provider 时返回配置错误。
- 从 `PATH` 查找 `codex`。只有 `codex login status` 退出 0 且输出包含独立一行 `Logged in using ChatGPT` 时才启动补全。退出 0 但缺少该标记时，`status` 返回 `LOGGED_OUT`，补全提示运行 `codex login`。这也涵盖只配置 API key 的情况。`status` 通过 `codex --version` 和同一登录检查返回路径、版本和状态。
- 每次启动子进程都从继承环境中移除以下覆盖项。这样可以避免环境凭据顶替本机登录，以及 OAuth 刷新等认证请求被重定向。保留 `CODEX_HOME`、`PATH` 和代理设置。
  - 凭据来源为 `OPENAI_API_KEY`、`CODEX_API_KEY`、`CODEX_ACCESS_TOKEN`。
  - OAuth 覆盖项为 `CODEX_REFRESH_TOKEN_URL_OVERRIDE`、`CODEX_REVOKE_TOKEN_URL_OVERRIDE`、`CODEX_APP_SERVER_LOGIN_ISSUER`、`CODEX_APP_SERVER_LOGIN_CLIENT_ID`，以及所有其他 `CODEX_*_URL_OVERRIDE`。
  - 认证服务和 ChatGPT 端点覆盖项为 `CODEX_AUTHAPI_BASE_URL`、`CODEX_AGENT_IDENTITY_AUTHAPI_BASE_URL`、`CODEX_AGENT_IDENTITY_JWKS_BASE_URL`、`CODEX_APP_SERVER_CHATGPT_BASE_URL`。
- 单条 `user` 消息直接将 `content` 原样写入 stdin。其余输入按原顺序拼接，每条为 `[role]\ncontent`，消息之间用两个换行分隔，整体以 UTF-8 传入。`system`、`developer`、`user`、`assistant` 都是这段文本里的标记。完成后读取临时目录内的 UTF-8 最终答案文件，并去掉外围空白。
- 每条 CLI 命令各使用配置的超时时间。`Popen` 用 `start_new_session=True` 建立进程组。超时或中断时向整组发送 `SIGKILL`，等待直接子进程退出。补全工作目录和答案文件由临时目录管理，调用结束时清理。
- CLI 缺失、登录不可用、非零退出、答案文件空白或缺失、超时各自报错。补全先统一 stderr 和提示词的 BOM 与换行，仅保留确认位于完整提示词回显之后的诊断。无法确认回显边界时省略 stderr。对保留的诊断脱敏认证头、凭据字段和常见令牌格式，再附上末尾最多 2,000 字符。额度、模型或登录刷新失败结束当前请求。JobPilot 的 CLI 以 JSON 返回状态，补全错误退出 1，成功退出 0。

## 实测与约束

在 macOS 上用 `codex-cli 0.172.0`、已登录的 ChatGPT 会话和 `gpt-5.6-sol` 完成一次实站调用。输入 `Reply with exactly: JobPilot OK`，8.227 秒后以退出码 0 返回 `{"status": "COMPLETED", "text": "JobPilot OK"}`。

运行依赖 POSIX 进程组、本机 CLI 版本、ChatGPT 登录态、模型权限和订阅额度。补全在独立临时目录运行，并用 `--ignore-user-config` 跳过用户配置。登录探测仍由 `codex login status` 按本机配置执行。CLI 版本变更、继承环境及机器级管理配置仍可能影响行为。真实会话过期和刷新由 Codex 管理，本次没有触发。

## 调用设计

### 架构 · 原 OAuth

```mermaid
flowchart LR
    CLI["JobPilot CLI"] --> Provider["ChatGPTProvider"]
    Provider --> Credentials["JobPilot 凭据文件"]
    Provider --> Callback["回环回调服务器"]
    Provider --> OpenAI["OAuth 和 Responses HTTP 端点"]
```

### 架构 · Codex CLI

```mermaid
flowchart LR
    CLI["JobPilot CLI"] --> Provider["CodexProvider"]
    Config["ai.json"] --> Provider
    Provider --> Codex["本机 Codex CLI"]
    Codex --> Session["本机 ChatGPT 登录态"]
    Codex --> Model["订阅模型"]
```

### 时序 · 原 OAuth

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant Provider as ChatGPTProvider
    participant Store as 凭据文件
    participant HTTP as OAuth 和 Responses
    Caller->>Provider: complete(messages)
    Provider->>Store: 读取凭据
    opt 凭据到期
        Provider->>HTTP: 刷新
        Provider->>Store: 保存新凭据
    end
    Provider->>HTTP: 发送 Responses 请求
    HTTP-->>Provider: SSE 响应
    Provider-->>Caller: 文本或错误
```

### 时序 · Codex CLI

```mermaid
sequenceDiagram
    participant Caller as 调用方
    participant Provider as CodexProvider
    participant Codex as 本机 Codex CLI
    Caller->>Provider: complete(messages)
    Provider->>Codex: login status
    alt 已用 ChatGPT 登录
        Provider->>Codex: exec，通过 stdin 写入 prompt
        Codex-->>Provider: 写入最终答案文件并退出
        Provider-->>Caller: 文本或错误
    else 登录不可用
        Provider-->>Caller: 提示执行 codex login 或报告探测错误
    end
```

### 状态 · 原 OAuth

```mermaid
stateDiagram-v2
    [*] --> LoggedOut
    LoggedOut --> AwaitingCallback: JobPilot login
    AwaitingCallback --> LoggedIn: 换取并保存凭据
    AwaitingCallback --> LoggedOut: 回调或授权失败
    LoggedIn --> Refreshing: 凭据即将到期
    Refreshing --> LoggedIn: 保存新凭据
    Refreshing --> LoggedOut: 刷新凭据失效
```

### 状态 · Codex CLI

```mermaid
stateDiagram-v2
    [*] --> CheckingLogin
    CheckingLogin --> Running: ChatGPT 登录有效
    CheckingLogin --> Failed: CLI 缺失、未登录或探测失败
    Running --> Answered: 退出成功且答案非空
    Running --> Failed: 非零退出或答案为空
    Running --> Failed: 超时并终止进程组
    Answered --> [*]
    Failed --> [*]
```

### 类图 · 原 OAuth

```mermaid
classDiagram
    class AIConfig
    class ChatGPTProvider {
        +login(show_url)
        +status() str
        +complete(messages) str
    }
    class ProviderHTTPError
    ChatGPTProvider --> AIConfig
    ChatGPTProvider ..> ProviderHTTPError
```

### 类图 · Codex CLI

```mermaid
classDiagram
    class AIConfig {
        +provider
        +model
        +threshold
        +timeout
    }
    class CodexProvider {
        +status() dict
        +complete(messages) str
    }
    class ProviderError
    CodexProvider --> AIConfig
    CodexProvider ..> ProviderError
```
