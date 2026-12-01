"""Text completions through the locally authenticated Codex CLI."""

import codecs
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


# subprocess uses poll, whose timeout is a signed integer in milliseconds.
_MAX_TIMEOUT_SECONDS = 2_147_483.647

# Keep Codex on its local login and default authentication endpoints.
_CODEX_AUTH_ENV_OVERRIDES = frozenset({
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
    "CODEX_REFRESH_TOKEN_URL_OVERRIDE",
    "CODEX_REVOKE_TOKEN_URL_OVERRIDE",
    "CODEX_APP_SERVER_LOGIN_ISSUER",
    "CODEX_APP_SERVER_LOGIN_CLIENT_ID",
    "CODEX_APP_SERVER_CHATGPT_BASE_URL",
    "CODEX_AUTHAPI_BASE_URL",
    "CODEX_AGENT_IDENTITY_AUTHAPI_BASE_URL",
    "CODEX_AGENT_IDENTITY_JWKS_BASE_URL",
})


class CompletionProvider(Protocol):
    def complete(self, messages: list[dict[str, str]]) -> str: ...


class ProviderError(RuntimeError):
    """A provider failure with a message safe to display."""


class ConfigError(ProviderError):
    pass


class CodexNotFound(ProviderError):
    pass


class NotLoggedIn(ProviderError):
    pass


class CodexExitError(ProviderError):
    def __init__(self, operation: str, returncode: int, stderr: str):
        self.returncode = returncode
        super().__init__(_with_stderr(f"Codex CLI {operation}失败（退出码 {returncode}）", stderr))


class ResponseWithoutText(ProviderError):
    pass


class CodexTimeout(ProviderError):
    pass


@dataclass(frozen=True)
class AIConfig:
    provider: str
    model: str
    threshold: float
    timeout: float = 180

    @classmethod
    def load(cls, data_dir: Path, *, default_threshold: float | None = None) -> "AIConfig":
        try:
            data = json.loads((data_dir / "ai.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ConfigError("数据目录缺少 ai.json") from None
        except (ValueError, RecursionError):
            raise ConfigError("ai.json 须为有效的 JSON") from None
        except OSError:
            raise ConfigError("无法读取 ai.json") from None

        if not isinstance(data, dict):
            raise ConfigError("ai.json 须为 JSON 对象")
        required = ("provider", "model", "threshold") if default_threshold is None else ("provider", "model")
        missing = [field for field in required if field not in data]
        if missing:
            raise ConfigError(f"ai.json 缺少字段 {'、'.join(missing)}")

        provider, model = data["provider"], data["model"]
        threshold, timeout = data.get("threshold", default_threshold), data.get("timeout", cls.timeout)
        if not isinstance(provider, str) or not provider.strip():
            raise ConfigError("ai.json 的 provider 须为非空字符串")
        if provider != "codex":
            raise ConfigError("ai.json 指定的 provider 未实现，目前仅支持 codex")
        if not isinstance(model, str) or not model.strip():
            raise ConfigError("ai.json 的 model 须为非空字符串")
        if type(threshold) not in (int, float) or not 0 <= threshold <= 100:
            raise ConfigError("ai.json 的 threshold 须为 0 至 100 的数字")
        if type(timeout) not in (int, float) or not 0 < timeout <= _MAX_TIMEOUT_SECONDS:
            raise ConfigError("ai.json 的 timeout 须为系统支持范围内的正数（秒）")
        return cls(provider, model.strip(), threshold, timeout)


def _codex_path() -> str:
    path = shutil.which("codex")
    if path is None:
        raise CodexNotFound("PATH 中找不到 Codex CLI（codex）")
    return os.path.abspath(path)


_CREDENTIAL_HEADER = re.compile(
    r"""(?i)(\b(?:(?:proxy[-_])?authorization|(?:set[-_])?cookie)\b(?:\\?['"])?[ \t]*[:=][ \t]*)[^\r\n]+"""
)
_CREDENTIAL_FIELD = re.compile(
    r"""(?ixm)(\b(?:(?:access|refresh|id|session)[_-]token|token"""
    r"""|(?:OPENAI_|CODEX_)?api[_-]key|client_secret|code_verifier)\b(?:\\?['"])?[ \t]*[:=][ \t]*)"""
    r"""(?:\\["'][^\r\n]*|"(?:\\[^\r\n]|[^"\\\r\n])*(?:"|$)"""
    r"""|'(?:\\[^\r\n]|[^'\\\r\n])*(?:'|$)|[^\s&;,<>"'}\]]+)"""
)
_CREDENTIAL_VALUE = re.compile(
    r"(?i)\b(?:Bearer[ \t]+[\w.+/=-]+|eyJ[\w-]+\.[\w-]+\.[\w-]+|"
    r"(?:sk-|sess-|rt_|at_)[\w-]+)"
)
_ANSI_COLOR = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_LOGIN_FAILURE = re.compile(
    r"not logged in|log(?:ged)?\s+in\s+(?:using|with)\s+an?\s+api key|\bapi key configured\b|"
    r"\bcodex login\b|"
    r"(?:missing|invalid) (?:access|bearer) token|token[_ ](?:expired|revoked|invalidated)|"
    r"(?:failed|unable) to refresh|refresh token (?:was|has been) (?:already )?reused",
    re.IGNORECASE,
)


def _with_stderr(message: str, stderr: str) -> str:
    text = _ANSI_COLOR.sub("", stderr)
    text = _CREDENTIAL_HEADER.sub(r"\1[redacted]", text)
    text = _CREDENTIAL_FIELD.sub(r"\1[redacted]", text)
    text = _CREDENTIAL_VALUE.sub("[redacted]", text)
    tail = text.strip()[-2000:]
    return f"{message}\n{tail}" if tail else message


def _stop_process_group(process):
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def _normalize_transcript(text: str) -> str:
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _without_prompt(stderr: str, prompt: str | None) -> str:
    if prompt is None:
        return stderr
    expected_echo = _normalize_transcript(prompt) + "\n"
    _, heading, echo = ("\n" + _normalize_transcript(stderr)).partition("\nuser\n")
    if not heading or not echo.startswith(expected_echo):
        # A truncated or reformatted transcript has no reliable end of the prompt.
        return ""

    diagnostic = echo[len(expected_echo):]
    # Check visible text across the entire remainder, including wrapped excerpts.
    prompt_lines = [
        " ".join(line.split()) for line in _ANSI_COLOR.sub("", expected_echo).splitlines()
    ]
    prompt_text = " ".join(filter(None, prompt_lines))
    diagnostic_text = " ".join(_ANSI_COLOR.sub("", diagnostic).split())
    fragment_length = 6
    fragments = {
        prompt_text[start:start + fragment_length]
        for start in range(len(prompt_text) - fragment_length + 1)
    }
    if (
        any(0 < len(line) < fragment_length and line in diagnostic_text for line in prompt_lines)
        or any(
            diagnostic_text[start:start + fragment_length] in fragments
            for start in range(len(diagnostic_text) - fragment_length + 1)
        )
    ):
        return "Codex CLI 输出包含提示词，已省略"
    return diagnostic


def _run_codex(command, timeout, *, cwd=None, prompt=None):
    environment = {
        key: value for key, value in os.environ.copy().items()
        if key not in _CODEX_AUTH_ENV_OVERRIDES
        and not (key.startswith("CODEX_") and key.endswith("_URL_OVERRIDE"))
    }
    try:
        with subprocess.Popen(
            command, cwd=cwd, env=environment, start_new_session=True,
            stdin=subprocess.DEVNULL if prompt is None else subprocess.PIPE,
            stdout=subprocess.PIPE if prompt is None else subprocess.DEVNULL,
            stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
        ) as process:
            try:
                stdout, stderr = process.communicate(input=prompt, timeout=timeout)
            except subprocess.TimeoutExpired as error:
                _stop_process_group(process)
                # TimeoutExpired retains bytes and may end inside a UTF-8 character.
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                stderr = decoder.decode(error.stderr or b"")
                raise CodexTimeout(_with_stderr(
                    f"Codex CLI 超时（{timeout:g} 秒）", _without_prompt(stderr, prompt),
                )) from None
            except BaseException:
                _stop_process_group(process)
                raise
        return subprocess.CompletedProcess(
            command, process.returncode, stdout or "", _without_prompt(stderr, prompt),
        )
    except FileNotFoundError:
        raise CodexNotFound("无法启动 Codex CLI（codex）") from None
    except OSError as error:
        raise ProviderError(f"无法运行 Codex CLI ({error.strerror})") from None


class CodexProvider:
    def __init__(self, data_dir: Path, *, default_threshold: float | None = None):
        self.config = AIConfig.load(data_dir, default_threshold=default_threshold)

    def _check_login(self, codex):
        result = _run_codex([codex, "login", "status"], self.config.timeout)
        output = f"{result.stdout}\n{result.stderr}"
        if result.returncode == 0 and "Logged in using ChatGPT" in output.splitlines():
            return
        if result.returncode == 0 or _LOGIN_FAILURE.search(output):
            raise NotLoggedIn(_with_stderr(
                "Codex CLI 尚未使用 ChatGPT 登录，请运行 codex login", result.stderr,
            ))
        raise CodexExitError("登录状态查询", result.returncode, result.stderr)

    def status(self) -> dict[str, str]:
        """Report the executable, version, and local ChatGPT login state."""
        codex = _codex_path()
        version = _run_codex([codex, "--version"], self.config.timeout)
        if version.returncode:
            raise CodexExitError("版本查询", version.returncode, version.stderr)
        try:
            self._check_login(codex)
        except NotLoggedIn:
            status = "LOGGED_OUT"
        else:
            status = "LOGGED_IN"
        return {"path": codex, "version": version.stdout.strip(), "status": status}

    def complete(self, messages: list[dict[str, str]]) -> str:
        """Complete a list of role/content messages and return assistant text."""
        parts = []
        for message in messages:
            role, content = message.get("role"), message.get("content")
            if not isinstance(content, str):
                raise ProviderError("Codex 消息的 content 须为字符串")
            if role not in ("system", "developer", "user", "assistant"):
                raise ProviderError("Codex 消息的 role 无效")
            parts.append(f"[{role}]\n{content}")
        if not any(message["content"].strip() for message in messages):
            raise ProviderError("Codex 消息内容为空")
        prompt = (
            messages[0]["content"] if len(messages) == 1 and messages[0]["role"] == "user"
            else "\n\n".join(parts)
        )

        codex = _codex_path()
        self._check_login(codex)
        with tempfile.TemporaryDirectory(prefix="jobpilot-codex-") as directory:
            workspace = Path(directory).resolve()
            answer_file = workspace / "answer.txt"
            result = _run_codex([
                codex, "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "read-only", "--color", "never",
                "-m", self.config.model, "-o", str(answer_file), "-",
            ], self.config.timeout, cwd=workspace, prompt=prompt)
            if result.returncode:
                if _LOGIN_FAILURE.search(result.stderr):
                    raise NotLoggedIn(_with_stderr(
                        f"Codex CLI 登录已失效（退出码 {result.returncode}），请运行 codex login",
                        result.stderr,
                    ))
                raise CodexExitError("补全", result.returncode, result.stderr)
            try:
                answer = answer_file.read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                answer = ""
            except (OSError, UnicodeError):
                raise ProviderError(_with_stderr("无法读取 Codex CLI 答案文件", result.stderr)) from None
            if not answer:
                raise ResponseWithoutText(_with_stderr("Codex CLI 答案文件为空", result.stderr))
            return answer
