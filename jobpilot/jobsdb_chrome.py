"""启动 JobsDB 专用 Chrome，或接入用户指定的本机 CDP 端口。"""

import asyncio
import errno
import json
import re
import socket
import subprocess
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
BYPASS_DOMAINS = "hk.jobsdb.com;*.jobsdb.com;*.seek.com;*.seekcdn.com"
BYPASS = "--proxy-bypass-list=" + BYPASS_DOMAINS


def _endpoints():
    # JobsDB 页面走直连，S3 简历上传需要系统 HTTP 代理。PAC 或其他代理配置交给系统处理。
    output = subprocess.check_output(["/usr/sbin/scutil", "--proxy"], text=True)
    settings = dict(re.findall(r"^  (\w+) : (\S+)$", output, re.MULTILINE))
    if any(settings.get(key) == "1" for key in ("ProxyAutoConfigEnable", "ProxyAutoDiscoveryEnable")):
        return None
    endpoints = []
    for scheme in ("http", "https"):
        prefix = scheme.upper()
        host = settings.get(prefix + "Proxy", "")
        port = settings.get(prefix + "Port", "")
        if settings.get(prefix + "Enable") != "1" or not host or not port.isdecimal():
            return None
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        endpoints.append((host, port))
    return endpoints


def _proxy_flags():
    endpoints = _endpoints()
    if endpoints is None:
        return ()
    # Chrome 只有显式指定 proxy-server 才会应用命令行 bypass 列表。
    return ("--proxy-server=" + ";".join(f"{scheme}={host}:{port}" for scheme, (host, port)
                                        in zip(("http", "https"), endpoints)), BYPASS)


def proxy():
    """Playwright 启动参数使用的代理设置。两端点不一致时交给系统设置。"""
    endpoints = _endpoints()
    if not endpoints or endpoints[0] != endpoints[1]:
        return None
    host, port = endpoints[0]
    return {"server": f"http://{host}:{port}", "bypass": BYPASS_DOMAINS}


def _version(port):
    conn = HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/json/version")
        response = conn.getresponse()
        if response.status == 200:
            version = json.loads(response.read(65536))
            prefix = f"ws://127.0.0.1:{port}/devtools/browser/"
            if (isinstance(version, dict) and version.get("Browser")
                    and str(version.get("webSocketDebuggerUrl")).startswith(prefix)):
                return version
    except (OSError, HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return None


def _port_free(port):
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            return False
        return True


def _listens(pid, port):
    return subprocess.run(
        ["lsof", "-nP", "-a", "-p", str(pid), f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
        capture_output=True,
    ).returncode == 0


def _profile_owner(profile, proxy_flags):
    # macOS Chrome 的 SingletonLock 是指向 hostname-pid 的软链接。
    try:
        pid = int((profile / "SingletonLock").readlink().name.rsplit("-", 1)[-1])
    except (FileNotFoundError, ValueError):
        return None
    command = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True).stdout.strip()
    if not command:
        return None
    port = re.search(r" --remote-debugging-port=(\d+)\b", command)
    # /tmp 在 macOS 上等价于 /private/tmp。
    expected_profile = re.search(r" --user-data-dir=(.*?)(?= --|$)", command)
    actual_flags = {arg for arg in command.split()
                    if arg.startswith("--proxy-") or arg == "--no-proxy-server"}
    if (command.startswith(str(CHROME) + " ") and expected_profile
            and Path(expected_profile[1]).resolve() == profile.resolve()
            and port and actual_flags == set(proxy_flags)):
        return pid, int(port[1])
    return pid, None


@dataclass(frozen=True)
class ChromeEndpoint:
    ws_url: str
    process: subprocess.Popen | None = None

    def close(self):
        """只回收这次启动的 Chrome，复用和接入的 Chrome 归原调用者管理。"""
        if self.process is not None:
            _stop(self.process)


def _stop(proc):
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _connected(port, version, process=None):
    print(f"CDP http://127.0.0.1:{port}/json/version，{version['Browser']}，"
          f"协议 {version.get('Protocol-Version', '未知')}", flush=True)
    return ChromeEndpoint(version["webSocketDebuggerUrl"], process)


def _unavailable(port):
    return RuntimeError(f"无法连接 http://127.0.0.1:{port}/json/version，请核对 Chrome 的远程调试端口。")


def _launch(profile, proxy_flags):
    for port in range(9222, 65536):
        if _port_free(port):
            break
        # 可访问的其他 profile 也不能接管。
        service = "其他 CDP 服务" if _version(port) else "非 CDP 服务"
        print(f"端口 {port} 已被{service}占用，顺延。", flush=True)
    else:
        raise RuntimeError("没有可用的本机 CDP 端口。")
    proc = subprocess.Popen(
        [str(CHROME), f"--user-data-dir={profile}", f"--remote-debugging-port={port}",
         "--no-first-run", "--no-default-browser-check", *proxy_flags, "about:blank"],
        start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return proc, port


async def endpoint(data_dir, attach=None):
    if attach is not None:
        parts = urlsplit(attach)
        if (parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost")
                or parts.username is not None or not parts.port or parts.path not in ("", "/")
                or parts.query or parts.fragment):
            raise ValueError("--attach 需要本机回环地址，例如 http://127.0.0.1:9222。")
        version = _version(parts.port)
        if not version:
            raise _unavailable(parts.port)
        return _connected(parts.port, version)

    if not CHROME.is_file():
        raise RuntimeError(f"未找到正式 Google Chrome：{CHROME}")
    profile = data_dir.expanduser().absolute() / "profile" / "chrome"
    profile.mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + 120
    prompted = False
    proxy_flags = _proxy_flags()
    owner = _profile_owner(profile, proxy_flags)
    while True:
        if owner is None:
            proc, port = _launch(profile, proxy_flags)
            try:
                startup = monotonic() + 15
                while proc.poll() is None and monotonic() < startup:
                    if (version := _version(port)) and _listens(proc.pid, port):
                        return _connected(port, version, proc)
                    await asyncio.sleep(0.2)
                # 同时启动时，另一进程可能在检查与 Popen 之间取得专用 profile。
                owner = _profile_owner(profile, proxy_flags)
                if proc.poll() is None or owner is None:
                    raise _unavailable(port)
            except BaseException as exc:
                try:
                    _stop(proc)
                except Exception as cleanup_error:
                    exc.add_note(f"关闭刚启动的 Chrome 失败：{type(cleanup_error).__name__}: {cleanup_error}")
                raise

        pid, port = owner
        if port and (version := _version(port)) and _listens(pid, port):
            return _connected(port, version)
        if not prompted:
            print("浏览器资料正被占用，请先关闭之前打开的 JobsDB 专用 Chrome 窗口。"
                  "每 2 秒重试，最多等待 120 秒。", flush=True)
            prompted = True
        if monotonic() >= deadline:
            raise RuntimeError("浏览器资料仍被占用，启动重试已满 120 秒。")
        await asyncio.sleep(2)
        owner = _profile_owner(profile, proxy_flags)
