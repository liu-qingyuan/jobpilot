import fcntl
import json
import os
import signal
import sys
import time
from textwrap import dedent

import pytest

from jobpilot.ai_cli import main
from jobpilot.ai_provider import (
    AIConfig,
    CodexExitError,
    CodexNotFound,
    CodexProvider,
    CodexTimeout,
    ConfigError,
    NotLoggedIn,
    ResponseWithoutText,
)


MESSAGES = [{"role": "user", "content": "hello"}]


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key")
    monkeypatch.setenv("CODEX_API_KEY", "fake-codex-key")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))

    def install(
        exec_body, *, login_status="Logged in using ChatGPT", login_code=0,
        excluded_env=(),
    ):
        codex = bin_dir / "codex"
        codex.write_text(
            f"#!{sys.executable}\n" + dedent(f"""\
                import os
                from pathlib import Path
                import subprocess
                import sys

                args = sys.argv[1:]
                assert "OPENAI_API_KEY" not in os.environ
                assert "CODEX_API_KEY" not in os.environ
                inherited = [key for key in {excluded_env!r} if key in os.environ]
                assert not inherited, inherited
                assert os.environ["CODEX_HOME"] == {str(tmp_path / "codex-home")!r}
                if args == ["--version"]:
                    print("codex-cli 0.172.0")
                    sys.exit(0)
                if args == ["login", "status"]:
                    print({login_status!r}, file=sys.stderr)
                    sys.exit({login_code})
                assert args[0] == "exec", args
                answer = Path(args[args.index("-o") + 1])
                """) + dedent(exec_body),
            encoding="utf-8",
        )
        codex.chmod(0o700)
        return codex

    return install


def write_config(data_dir, **overrides):
    config = {"provider": "codex", "model": "test-model", "threshold": 70, **overrides}
    (data_dir / "ai.json").write_text(json.dumps(config), encoding="utf-8")


def test_complete_runs_codex_with_prompt_on_stdin(tmp_path, fake_codex, capsys):
    fake_codex("""
        assert args == [
            "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "read-only", "--color", "never",
            "-m", "test-model", "-o", str(answer), "-",
        ], args
        assert answer.parent == Path.cwd()
        assert sys.stdin.read() == "你好"
        print("CLI stdout is not the answer")
        answer.write_text("JobPilot OK\\n", encoding="utf-8")
        """)
    write_config(tmp_path)

    assert main(["complete", "--data-dir", str(tmp_path), "--prompt", "你好"]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "COMPLETED", "text": "JobPilot OK"}


def test_codex_subprocess_drops_auth_overrides(tmp_path, fake_codex, monkeypatch):
    overrides = (
        "CODEX_ACCESS_TOKEN",
        "CODEX_REFRESH_TOKEN_URL_OVERRIDE",
        "CODEX_REVOKE_TOKEN_URL_OVERRIDE",
        "CODEX_TEST_AUTH_URL_OVERRIDE",
        "CODEX_APP_SERVER_LOGIN_ISSUER",
        "CODEX_APP_SERVER_LOGIN_CLIENT_ID",
        "CODEX_APP_SERVER_CHATGPT_BASE_URL",
        "CODEX_AUTHAPI_BASE_URL",
        "CODEX_AGENT_IDENTITY_AUTHAPI_BASE_URL",
        "CODEX_AGENT_IDENTITY_JWKS_BASE_URL",
    )
    for key in overrides:
        monkeypatch.setenv(key, "synthetic-override")
    fake_codex('answer.write_text("OK")', excluded_env=overrides)
    write_config(tmp_path)
    provider = CodexProvider(tmp_path)

    assert provider.status()["status"] == "LOGGED_IN"
    assert provider.complete(MESSAGES) == "OK"


def test_nonzero_exit_reports_stderr_tail_with_credentials_redacted(tmp_path, fake_codex):
    fake_codex(r"""
        print("user\nhello\nHave you checked codex login?\n", file=sys.stderr)
        print("irrelevant earlier log\n" * 300, file=sys.stderr)
        print('trace: Authorization: Bearer fake-bearer-token', file=sys.stderr)
        print('trace: {"refresh_token": "fake-refresh-token"}', file=sys.stderr)
        print(r'trace: {"refresh_token": "fake\"quoted-secret"}', file=sys.stderr)
        print(r'trace: {\"id_token\":\"fake-escaped-id\"}', file=sys.stderr)
        print("trace: Proxy-Authorization: Basic fake-proxy-credential", file=sys.stderr)
        print("trace: Cookie: session=fake-cookie-credential; mode=test", file=sys.stderr)
        print('trace: https://example.test/?access_token=fake-url-token', file=sys.stderr)
        print("trace: eyJabcdefgh.abcdefgh.abcdefgh", file=sys.stderr)
        print("error: usage limit reached", file=sys.stderr)
        answer.write_text("partial answer")
        sys.exit(7)
        """)
    write_config(tmp_path)

    with pytest.raises(CodexExitError, match="退出码 7") as error:
        CodexProvider(tmp_path).complete([
            {"role": "user", "content": "hello\r\nHave you checked codex login?"},
        ])

    reason = str(error.value)
    assert error.value.returncode == 7
    assert "error: usage limit reached" in reason
    assert "irrelevant earlier log\n" * 300 not in reason
    for token in (
        "fake-bearer-token", "fake-refresh-token", "quoted-secret", "fake-escaped-id",
        "fake-proxy-credential", "fake-cookie-credential", "fake-url-token", "eyJabcdefgh",
    ):
        assert token not in reason


@pytest.mark.parametrize(("transcript", "keeps_diagnostic"), [
    pytest.param(
        "\ufeffuser\r\nsynthetic private detail\r\nsecond private line\r\nerror: usage limit\r\n",
        True, id="bom-and-crlf",
    ),
    pytest.param("user\nsynthetic private detail\nsecond pri", False, id="truncated"),
    pytest.param(
        "user\ntrace: synthetic private detail\ntrace: second pri\nerror: usage limit\n",
        False, id="prefixed-body",
    ),
    pytest.param("trace: user: synthetic private detail\nsecond pri", False, id="prefixed-heading"),
])
def test_completion_error_json_omits_prompt_echo(
    tmp_path, fake_codex, capsys, transcript, keeps_diagnostic,
):
    fake_codex(f"sys.stderr.write({transcript!r})\nsys.exit(7)")
    write_config(tmp_path)

    assert main([
        "complete", "--data-dir", str(tmp_path), "--prompt",
        "\ufeffsynthetic private detail\r\nsecond private line",
    ]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ERROR"
    reason = result["reason"]
    assert "退出码 7" in reason
    assert "synthetic private detail" not in reason
    assert "second pri" not in reason
    assert ("error: usage limit" in reason) is keeps_diagnostic


def test_completion_error_json_omits_prompt_fragment_in_later_message(
    tmp_path, fake_codex, capsys,
):
    fake_codex("""
        print("user\\n" + sys.stdin.read(), file=sys.stderr)
        print("codex\\nThe request mentioned private MARKER detail.", file=sys.stderr)
        print("error: usage limit", file=sys.stderr)
        sys.exit(7)
        """)
    write_config(tmp_path)

    assert main([
        "complete", "--data-dir", str(tmp_path), "--prompt",
        "Review the private MARKER detail and summarize it.\nKeep the response short.",
    ]) == 1
    message = json.loads(capsys.readouterr().out)["reason"]
    assert 'MARKER' not in message
    assert message == "Codex CLI 补全失败（退出码 7）\nCodex CLI 输出包含提示词，已省略"


@pytest.mark.parametrize(("prompt", "later_message"), [
    pytest.param("补充背景\n简历\n简要说明", "提到了简历。", id="short-line"),
    pytest.param("Review AB12 34CD", "I saw B1\x1b[31m2\n34C\x1b[0m.", id="wrapped-and-colored"),
    pytest.param("Review the private detail.", "private detail\n" + "retry\n" * 400, id="before-tail"),
])
def test_completion_error_json_discards_matching_stderr(tmp_path, fake_codex, capsys, prompt, later_message):
    fake_codex(f"""
        print("user\\n" + sys.stdin.read(), file=sys.stderr)
        print("codex\\n" + {later_message!r}, file=sys.stderr)
        sys.exit(7)
        """)
    write_config(tmp_path)

    assert main(["complete", "--data-dir", str(tmp_path), "--prompt", prompt]) == 1
    message = json.loads(capsys.readouterr().out)["reason"]
    assert message == "Codex CLI 补全失败（退出码 7）\nCodex CLI 输出包含提示词，已省略"


def test_timeout_terminates_the_whole_process_group(tmp_path, fake_codex):
    child_lock = tmp_path / "child.lock"
    child_ready = tmp_path / "child.ready"
    child = dedent(f"""\
        import fcntl
        import os
        from pathlib import Path
        import time

        with open({str(child_lock)!r}, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            Path({str(child_ready)!r}).write_text(str(os.getpid()))
            time.sleep(5)
        """)
    fake_codex(f"""
        child = subprocess.Popen([sys.executable, "-c", {child!r}])
        print("waiting on a child", file=sys.stderr, flush=True)
        sys.stderr.buffer.write("user\\nprivate prompt prefix 你".encode("utf-8")[:-1])
        sys.stderr.buffer.flush()
        child.wait()
        """)
    write_config(tmp_path, timeout=0.8)

    child_stopped = False
    try:
        with pytest.raises(CodexTimeout, match="超时") as error:
            CodexProvider(tmp_path).complete([
                {"role": "user", "content": "private prompt prefix 你好"},
            ])
        assert child_ready.exists()
        with child_lock.open() as lock:
            deadline = time.monotonic() + 1
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    child_stopped = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        pytest.fail("Codex child still holds its lock after timeout")
                    time.sleep(0.02)
        assert str(error.value) == "Codex CLI 超时（0.8 秒）"
    finally:
        if not child_stopped and child_ready.exists():
            try:
                os.kill(int(child_ready.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_complete_joins_messages_in_order(tmp_path, fake_codex):
    fake_codex("answer.write_text(sys.stdin.read(), encoding='utf-8')")
    write_config(tmp_path)
    provider = CodexProvider(tmp_path)

    assert provider.complete([
        {"role": "system", "content": "规则"},
        {"role": "developer", "content": "Keep it brief."},
        {"role": "user", "content": "First line\nSecond line"},
        {"role": "assistant", "content": "Earlier answer"},
        {"role": "user", "content": "Next question"},
    ]) == (
        "[system]\n规则\n\n[developer]\nKeep it brief.\n\n[user]\nFirst line\nSecond line"
        "\n\n[assistant]\nEarlier answer\n\n[user]\nNext question"
    )


def test_status_reports_codex_path_version_and_chatgpt_login(tmp_path, fake_codex, capsys):
    codex = fake_codex("raise AssertionError('status attempted a model call')")
    write_config(tmp_path)

    assert main(["status", "--data-dir", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "LOGGED_IN", "path": str(codex), "version": "codex-cli 0.172.0",
    }


@pytest.mark.parametrize(("login_status", "login_code"), [
    pytest.param("Not logged in", 1, id="logged-out"),
    pytest.param("Logged in using an API key - sk-test-not-allowed", 0, id="api-key-using"),
    pytest.param("logged in with an api key", 0, id="api-key-with"),
    pytest.param(
        "API key configured - sk-test-not-allowed\nAuthentication is checked when you send a request.",
        0, id="api-key-configured",
    ),
    pytest.param("Logged in using workload identity", 0, id="other-login-mode"),
    pytest.param("logged in with an api key", 1, id="api-key-with-nonzero"),
])
def test_local_chatgpt_login_is_required_before_exec(
    tmp_path, fake_codex, login_status, login_code,
):
    exec_marker = tmp_path / "executed"
    fake_codex(f"Path({str(exec_marker)!r}).touch()", login_status=login_status, login_code=login_code)
    write_config(tmp_path)
    provider = CodexProvider(tmp_path)

    assert provider.status()["status"] == "LOGGED_OUT"
    with pytest.raises(NotLoggedIn, match="请运行 codex login") as error:
        provider.complete(MESSAGES)

    assert not exec_marker.exists()
    assert "sk-test-not-allowed" not in str(error.value)


def test_login_probe_failure_reports_the_cli_error(tmp_path, fake_codex):
    fake_codex("", login_status="invalid config.toml", login_code=2)
    write_config(tmp_path)

    with pytest.raises(CodexExitError, match="登录状态查询失败") as error:
        CodexProvider(tmp_path).complete(MESSAGES)

    assert "invalid config.toml" in str(error.value)


def test_exec_reports_expired_login_separately(tmp_path, fake_codex):
    fake_codex(r"""
        print("user\n" + sys.stdin.read(), file=sys.stderr)
        print("error: failed to refresh access token. Please run codex login", file=sys.stderr)
        sys.exit(1)
        """)
    write_config(tmp_path)

    with pytest.raises(NotLoggedIn, match="请运行 codex login") as error:
        CodexProvider(tmp_path).complete(MESSAGES)

    assert "failed to refresh access token" in str(error.value)


@pytest.mark.parametrize("exec_body", ["pass", "answer.write_text('  \\n')"])
def test_blank_or_missing_answer_is_distinct_from_failed_exec(tmp_path, fake_codex, exec_body):
    fake_codex(exec_body + "\n" + dedent(r"""
        print("user\n" + sys.stdin.read(), file=sys.stderr)
        print("no final reply was written", file=sys.stderr)
    """))
    write_config(tmp_path)

    with pytest.raises(ResponseWithoutText, match="答案文件为空") as error:
        CodexProvider(tmp_path).complete(MESSAGES)

    assert "no final reply was written" in str(error.value)


def test_missing_cli_is_reported(tmp_path, fake_codex):
    write_config(tmp_path)

    with pytest.raises(CodexNotFound, match="找不到 Codex CLI"):
        CodexProvider(tmp_path).complete(MESSAGES)


def test_jobpilot_login_subcommand_was_removed(tmp_path, capsys):
    assert main(["login", "--data-dir", str(tmp_path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ERROR"
    assert "invalid choice: 'login'" in result["reason"]


def test_timeout_defaults_to_180_seconds(tmp_path):
    write_config(tmp_path)

    assert AIConfig.load(tmp_path).timeout == 180


@pytest.mark.parametrize("field", ["provider", "model", "threshold"])
def test_missing_required_config_names_the_field(tmp_path, field):
    config = {"provider": "codex", "model": "test-model", "threshold": 70}
    del config[field]
    (tmp_path / "ai.json").write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(ConfigError, match=f"缺少字段 {field}"):
        AIConfig.load(tmp_path)


@pytest.mark.parametrize(("field", "value", "message"), [
    ("provider", [], "provider"),
    ("provider", "chatgpt", "provider 未实现"),
    ("provider", "ollama", "provider 未实现"),
    ("model", " ", "model"),
    ("threshold", True, "threshold"),
    ("threshold", -1, "threshold"),
    ("threshold", 101, "threshold"),
    ("timeout", False, "timeout"),
    ("timeout", 0, "timeout"),
    ("timeout", float("inf"), "timeout"),
    ("timeout", 3_000_000, "timeout"),
])
def test_invalid_config_names_the_field(tmp_path, field, value, message):
    write_config(tmp_path, **{field: value})

    with pytest.raises(ConfigError, match=message):
        AIConfig.load(tmp_path)
