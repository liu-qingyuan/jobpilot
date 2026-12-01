import asyncio
from unittest.mock import Mock

import pytest

from jobpilot import jobsdb_chrome as chrome


def version(port):
    return {"Browser": "Chrome/158", "Protocol-Version": "1.3",
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"}


BYPASS = "--proxy-bypass-list=hk.jobsdb.com;*.jobsdb.com;*.seek.com;*.seekcdn.com"
SERVER = "--proxy-server=http=127.0.0.1:7897;https=127.0.0.1:7897"
SYSTEM = """<dictionary> {
  HTTPEnable : 1
  HTTPProxy : 127.0.0.1
  HTTPPort : 7897
  HTTPSEnable : 1
  HTTPSProxy : 127.0.0.1
  HTTPSPort : 7897
}"""


@pytest.fixture(autouse=True)
def system_proxy(monkeypatch):
    monkeypatch.setattr(chrome.subprocess, "check_output", lambda *args, **kwargs: SYSTEM)


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    monkeypatch.setattr(chrome, "CHROME", tmp_path / "Chrome")
    chrome.CHROME.touch()
    monkeypatch.setattr(chrome, "_port_free", lambda port: True)
    monkeypatch.setattr(chrome, "_version", version)
    process = Mock()
    process.poll.return_value = None
    spawn = Mock(return_value=process)
    monkeypatch.setattr(chrome.subprocess, "Popen", spawn)
    monkeypatch.setattr(chrome, "_listens", lambda pid, port: True)
    return spawn


def test_launch_starts_split_proxy_chrome_in_dedicated_profile(tmp_path, launcher):
    connection = asyncio.run(chrome.endpoint(tmp_path))
    assert connection.ws_url == version(9222)["webSocketDebuggerUrl"]
    assert connection.process is launcher.return_value
    command = launcher.call_args.args[0]
    assert command[0] == str(chrome.CHROME)
    assert set(command[1:]) == {
        f"--user-data-dir={tmp_path}/profile/chrome", "--remote-debugging-port=9222",
        "--no-first-run", "--no-default-browser-check", SERVER,
        BYPASS, "about:blank",
    }


@pytest.mark.parametrize("other_cdp", [True, False])
def test_busy_foreign_port_is_probed_and_skipped(tmp_path, launcher, monkeypatch, capsys, other_cdp):
    monkeypatch.setattr(chrome, "_port_free", lambda port: port != 9222)
    probe = Mock(side_effect=lambda port: version(port) if port != 9222 or other_cdp else None)
    monkeypatch.setattr(chrome, "_version", probe)
    assert asyncio.run(chrome.endpoint(tmp_path)).ws_url == version(9223)["webSocketDebuggerUrl"]
    assert [call.args[0] for call in probe.call_args_list] == [9222, 9223]
    assert "--remote-debugging-port=9223" in launcher.call_args.args[0]
    assert "127.0.0.1:9223/json/version" in capsys.readouterr().out


def test_reuse_verified_running_profile(tmp_path, monkeypatch):
    directory = tmp_path / "profile" / "chrome"
    directory.mkdir(parents=True)
    (directory / "SingletonLock").symlink_to("localhost-3141")
    cmd = (f"{chrome.CHROME} --user-data-dir={directory} --remote-debugging-port=9222"
           f" {SERVER} {BYPASS} about:blank")
    def run(argv, **kwargs):
        if argv[0] == "ps":
            assert "3141" in argv
            return Mock(stdout=cmd)
        assert argv[0] == "lsof" and "3141" in argv and "-iTCP:9222" in argv
        return Mock(returncode=0)
    monkeypatch.setattr(chrome.subprocess, "run", run)
    monkeypatch.setattr(chrome, "_version", version)
    monkeypatch.setattr(chrome.subprocess, "Popen", pytest.fail)
    # 文件检查使用真实路径的字符串；测试无需安装 Chrome。
    monkeypatch.setattr(chrome.Path, "is_file", lambda self: True)
    assert asyncio.run(chrome.endpoint(tmp_path)) == chrome.ChromeEndpoint(version(9222)["webSocketDebuggerUrl"])


@pytest.mark.parametrize("release_at", [4, None])
def test_profile_in_use_retries_until_released_or_timeout(tmp_path, launcher, monkeypatch, capsys, release_at):
    now = 0
    async def sleep(seconds):
        nonlocal now
        assert seconds == 2
        now += seconds
    monkeypatch.setattr(chrome, "monotonic", lambda: now)
    monkeypatch.setattr(chrome.asyncio, "sleep", sleep)
    monkeypatch.setattr(chrome, "_profile_owner", lambda *_: None if now == release_at else (123, None))
    if release_at:
        assert asyncio.run(chrome.endpoint(tmp_path)).ws_url == version(9222)["webSocketDebuggerUrl"]
        launcher.assert_called_once()
    else:
        with pytest.raises(RuntimeError, match="120 秒"):
            asyncio.run(chrome.endpoint(tmp_path))
        launcher.assert_not_called()
    assert now == (release_at or 120)
    assert capsys.readouterr().out.count("请先关闭之前打开的 JobsDB 专用 Chrome") == 1


@pytest.mark.parametrize("failure", [None, "refused", "not CDP"])
def test_attach_probes_loopback_and_never_launches(tmp_path, monkeypatch, failure):
    connection = Mock()
    http = Mock(return_value=connection)
    monkeypatch.setattr(chrome, "HTTPConnection", http)
    monkeypatch.setattr(chrome.subprocess, "Popen", pytest.fail)
    if failure == "refused":
        connection.request.side_effect = ConnectionRefusedError
    else:
        import json
        response = connection.getresponse.return_value
        response.status = 200
        response.read.return_value = b"<html/>" if failure else json.dumps(version(9333)).encode()
    call = chrome.endpoint(tmp_path, "http://127.0.0.1:9333")
    if failure:
        with pytest.raises(RuntimeError, match=r"无法连接 http://127.0.0.1:9333/json/version"):
            asyncio.run(call)
    else:
        assert asyncio.run(call) == chrome.ChromeEndpoint(version(9333)["webSocketDebuggerUrl"])
    http.assert_called_once_with("127.0.0.1", 9333, timeout=1)
    connection.request.assert_called_once_with("GET", "/json/version")
    assert not list(tmp_path.iterdir())


def test_launch_without_debug_endpoint_reports_actual_address(tmp_path, launcher, monkeypatch):
    launcher.return_value.poll.return_value = 1
    with pytest.raises(RuntimeError, match=r"无法连接 http://127.0.0.1:9222/json/version"):
        asyncio.run(chrome.endpoint(tmp_path))


def test_profile_acquired_during_launch_reuses_winner(tmp_path, launcher, monkeypatch):
    launcher.return_value.poll.return_value = 0
    owner = Mock(side_effect=[None, (123, 9222)])
    monkeypatch.setattr(chrome, "_profile_owner", owner)
    assert asyncio.run(chrome.endpoint(tmp_path)) == chrome.ChromeEndpoint(version(9222)["webSocketDebuggerUrl"])
    launcher.assert_called_once()


@pytest.mark.parametrize(("config", "expected"), [
    ("", []),
    (SYSTEM.replace("HTTPSPort : 7897", "HTTPSPort : 8123"),
     ["--proxy-server=http=127.0.0.1:7897;https=127.0.0.1:8123", BYPASS]),
    (SYSTEM.replace("HTTPEnable : 1", "HTTPEnable : 0"), []),
    (SYSTEM.replace("<dictionary> {", "<dictionary> {\n  ProxyAutoConfigEnable : 1"), []),
])
def test_proxy_settings_follow_system_at_launch(tmp_path, launcher, monkeypatch, config, expected):
    monkeypatch.setattr(chrome.subprocess, "check_output", lambda *args, **kwargs: config)
    asyncio.run(chrome.endpoint(tmp_path))
    assert [arg for arg in launcher.call_args.args[0] if arg.startswith("--proxy")] == expected


def test_old_direct_profile_is_not_reused(tmp_path, monkeypatch):
    (tmp_path / "SingletonLock").symlink_to("localhost-3141")
    cmd = (f"{chrome.CHROME} --user-data-dir={tmp_path} --remote-debugging-port=9222 "
           "--no-proxy-server --proxy-bypass-list=* about:blank")
    monkeypatch.setattr(chrome.subprocess, "run", lambda *a, **kw: Mock(stdout=cmd))
    assert chrome._profile_owner(tmp_path, (SERVER, BYPASS)) == (3141, None)


def test_playwright_proxy_uses_same_split_as_launch_flags():
    assert chrome.proxy() == {
        "server": "http://127.0.0.1:7897",
        "bypass": "hk.jobsdb.com;*.jobsdb.com;*.seek.com;*.seekcdn.com",
    }


def test_playwright_proxy_defers_to_system_pac(monkeypatch):
    monkeypatch.setattr(chrome.subprocess, "check_output",
                        lambda *args, **kwargs: SYSTEM.replace("HTTPEnable : 1", "HTTPEnable : 1\n  ProxyAutoConfigEnable : 1"))
    assert chrome._proxy_flags() == ()
    assert chrome.proxy() is None
