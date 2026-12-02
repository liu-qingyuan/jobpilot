"""JobsDB 投递用的可见真实 Chrome，以及遇到 Cloudflare 验证时的唯一求解入口。"""

import ctypes
import os
import signal
import struct
import sys
from pathlib import Path
from time import monotonic, sleep

from . import jobsdb_chrome
from .jobsdb_apply import DeliveryStopped
from .jobsdb_live import CHALLENGE, MAX_SOLVES


def _session(**options):
    """Scrapling 的私有求解合同随固定版本交付；只在本模块调用。"""
    from scrapling.fetchers import StealthySession
    return StealthySession(**options)


def _async_session(**options):
    from scrapling.fetchers import AsyncStealthySession
    return AsyncStealthySession(**options)


def solve_challenge(session, page):
    """唯一的 Scrapling 求解调用点：投递用同步会话，读取用异步会话。"""
    return session._cloudflare_solver(page)


def _profile_owner(profile):
    try:
        pid = int((profile / "SingletonLock").readlink().name.rsplit("-", 1)[-1])
    except (OSError, ValueError):
        return None
    if pid <= 1:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass  # Still occupied, even if this process cannot stop the owner.
    return pid


def _process_arguments(pid):
    if sys.platform != 'darwin':
        return []
    # KERN_PROCARGS2 gives the executable and NUL-delimited argv, preserving spaces in paths.
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid
    sysctl = ctypes.CDLL(None).sysctl
    size = ctypes.c_size_t()
    if sysctl(mib, len(mib), None, ctypes.byref(size), None, 0) != 0:
        return []
    buf = ctypes.create_string_buffer(size.value)
    if sysctl(mib, len(mib), buf, ctypes.byref(size), None, 0) != 0:
        return []
    raw = buf.raw[:size.value]
    if len(raw) < 4:
        return []
    argc, = struct.unpack_from('=i', raw)
    executable, _, tail = raw[4:].partition(b'\0')
    argv = tail.lstrip(b'\0').split(b'\0', argc) if argc > 0 else []
    if not executable or not argv or len(argv) <= argc:
        return []
    return [os.fsdecode(arg) for arg in (executable, *argv[1:argc])]


def close_stale_profile(data_dir):
    """Close a verified dedicated Chrome while the delivery CLI holds run.lock."""
    profile = Path(data_dir).resolve() / 'profile' / 'chrome'
    pid = _profile_owner(profile)
    if pid is None:
        return
    args = _process_arguments(pid)
    switches = args[1:args.index('--')] if '--' in args else args[1:]
    directories = [Path(arg.partition('=')[2]) for arg in switches
                   if arg.partition('=')[0] == '--user-data-dir']
    if (not args or args[0] != str(jobsdb_chrome.CHROME) or profile.resolve() != profile
            or len(directories) != 1 or not directories[0].is_absolute()
            or directories[0].resolve() != profile or any(arg.startswith('--type=') for arg in switches)):
        raise RuntimeError('浏览器资料正被占用，无法确认进程属于 JobsDB 专用 Chrome。')
    owner = _profile_owner(profile)
    if owner is None:
        return
    if owner != pid or _process_arguments(pid) != args:
        raise RuntimeError('JobsDB 专用 Chrome 占用者已变化，请重新运行。')
    print(f'检测到占用，正在关闭残留的 JobsDB 专用 Chrome（PID {pid}）。', file=sys.stderr, flush=True)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = monotonic() + 5
    while (owner := _profile_owner(profile)) is not None:
        if owner != pid:
            raise RuntimeError('JobsDB 专用 Chrome 占用者已变化，请重新运行。')
        if monotonic() >= deadline:
            raise RuntimeError('残留的 JobsDB 专用 Chrome 在 5 秒内未释放资料，停止启动。')
        sleep(0.1)


class Browser:
    """一次投递独占的 Scrapling 会话。资料目录与读取命令共用，不能同时打开。"""

    def __init__(self, data_dir):
        self.profile = Path(data_dir).expanduser().absolute() / "profile" / "chrome"
        self._session = None
        self.page = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stop()

    def start(self):
        if self._session is not None:
            raise RuntimeError("JobsDB 投递浏览器已打开")
        if _profile_owner(self.profile) is not None:
            raise RuntimeError("浏览器资料正被占用，请先关闭之前打开的 JobsDB 专用 Chrome 窗口。")
        self.profile.mkdir(parents=True, exist_ok=True)
        self._session = _session(
            headless=False, real_chrome=True, google_search=False, user_data_dir=str(self.profile),
            timeout=60000, retries=1, additional_args={"proxy": jobsdb_chrome.proxy()})
        self._session.__enter__()
        try:
            self.page = self._session.context.new_page()
        except BaseException:
            self.stop()
            raise
        return self.page

    def solve(self, page):
        """请求求解当前验证页；失败只报告，不重放导航或页面动作。"""
        if self._session is None:
            raise RuntimeError("JobsDB 投递浏览器尚未打开")
        try:
            solve_challenge(self._session, page)
        except Exception as exc:
            raise DeliveryStopped(CHALLENGE) from exc

    def stop(self):
        session, self._session = self._session, None
        self.page = None
        if session is not None:
            session.close()


class AsyncSolver:
    """读取命令的异步求解器。复用同一私有合同，只求解传入的已连接页面。"""

    def __init__(self):
        self._session = None

    async def solve(self, page):
        if self._session is None:
            self._session = _async_session(
                headless=False, real_chrome=True, google_search=False, timeout=60000, retries=1)
        await solve_challenge(self._session, page)
