"""JobsDB 投递用的可见真实 Chrome，以及遇到 Cloudflare 验证时的唯一求解入口。"""

import os
from pathlib import Path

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
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return pid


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
