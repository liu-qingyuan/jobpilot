import asyncio
import json
import signal
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from jobpilot import jobsdb_chrome, jobsdb_read_cli, storage
from jobpilot.jobsdb_live import (BrowserPages, CHALLENGE, LIST_URL, LOGIN, MAX_SOLVES, Job, Page, Summary,
                                  read_jobs, run_browser, save_job, validate)
from jobpilot.jobsdb_read_cli import main


def test_cli_loop_waits_between_rounds_and_continues_after_stops(tmp_path, monkeypatch, capsys):
    handlers = {}
    restored = []
    monkeypatch.setattr(asyncio.SelectorEventLoop, "add_signal_handler", lambda _, sig, callback: handlers.__setitem__(sig, callback))
    monkeypatch.setattr(asyncio.SelectorEventLoop, "remove_signal_handler", lambda _, sig: restored.append(sig))
    events = []
    clock = [0]
    rounds = iter([
        SimpleNamespace(status="stopped", reason=CHALLENGE, read=2, inserted=1, encountered_challenge=True, encountered_login=False),
        SimpleNamespace(status="stopped", reason=LOGIN, read=0, inserted=0, encountered_challenge=False, encountered_login=True),
        SimpleNamespace(status="ok", reason="", read=3, inserted=2, encountered_challenge=True, encountered_login=False),
    ])

    async def read(*args, **kwargs):
        assert kwargs["keep_window_on_stop"] is False
        events.append("read")
        clock[0] += 2.5
        return next(rounds)

    async def sleep(seconds):
        events.append(seconds)
        clock[0] += seconds
        if events.count("read") == 3:
            handlers[signal.SIGTERM]()
            await asyncio.Future()

    monkeypatch.setattr(jobsdb_read_cli, "run_browser", read)
    monkeypatch.setattr(jobsdb_read_cli, "monotonic", lambda: clock[0], raising=False)
    monkeypatch.setattr(jobsdb_read_cli, "sleep", sleep, raising=False)
    assert main(["--data-dir", str(tmp_path), "--every", "0.5"]) == 0
    assert events == ["read", 30, "read", 30, "read", 30]
    assert set(handlers) == set(restored) == {signal.SIGINT, signal.SIGTERM}
    output = capsys.readouterr().out
    assert f"第 1 轮 · 读取 2 · 新增 1 · 遇到验证 是 · 耗时 2.5 秒 · stopped · {CHALLENGE}" in output
    assert "第 2 轮 · 读取 0 · 新增 0 · 遇到验证 否 · 耗时 2.5 秒 · stopped" in output
    assert "请人工登录 JobsDB" in output
    assert "第 3 轮 · 读取 3 · 新增 2 · 遇到验证 是 · 耗时 2.5 秒 · ok" in output
    assert output.splitlines()[-1] == "收到 SIGTERM，已退出循环，完成 3 轮。"
    print(output, end="")


def test_detail_fields_are_from_the_same_job():
    jd = "负责维护每日数据质量并与团队核对结果。" * 18
    html = f"""
        <h1 data-automation="job-detail-title">数据分析师</h1>
        <span data-automation="advertiser-name">合成公司</span>
        <div data-automation="jobAdDetails"><p>{jd}</p></div>
        <aside>推荐岗位</aside>"""
    page = Page("https://hk.jobsdb.com/job/123?ref=search", html)
    job = page.job("123")
    assert (job.title, job.company, job.region, job.jd) == ("数据分析师", "合成公司", "未知地区", jd)
    assert job.url == "https://hk.jobsdb.com/job/123"
    assert page.job("999") is None
    preview = html.replace(f"{jd}</p>", f"{jd}… <button>Show more</button></p>")
    assert Page(page.url, preview).job("123") is None


def test_upsert_and_timeline(tmp_path):
    job = Job("123", "https://hk.jobsdb.com/job/123", "合成岗", "合成公司", "香港", "第一版" * 90)
    with closing(storage.connect(storage.initialize(tmp_path))) as db:
        assert save_job(db, job)
        assert not save_job(db, replace(job, title="不同标题", jd="新正文" * 90))
        rows = db.execute("SELECT * FROM vacancy_alias WHERE channel='jobsdb' AND platform_job_id='123'").fetchall()
        assert len(rows) == 1
        alias = rows[0]
        assert alias["list_name"] == "已发现"
        assert alias["summary"] == ("新正文" * 90)[:200]
        assert alias["match_assessment"] == "本机预筛未执行"
        assert alias["material_status"] == "尚未准备"
        assert alias["verification_hint"] == "到 JobsDB 核对岗位与申请记录。"
        assert alias["current_goal"] == "确认材料"
        assert alias["waiting_step"] == "等待确认简历版本与问卷答案。"
        assert alias["blocked_step"] is None
        assert alias["resume_id"] == "jobsdb-live"
        assert db.execute("SELECT title FROM vacancy WHERE id=?", (alias["vacancy_id"],)).fetchone()[0] == "合成岗"
        assert [r[0] for r in db.execute("SELECT progress FROM vacancy_step WHERE alias_id=? ORDER BY position",
                                         (alias["id"],))] == ["已发现"] + ["未开始"] * 4
        assert db.execute("SELECT jd FROM jobsdb_description").fetchone()[0] == "新正文" * 90
        assert db.execute("SELECT count(*) FROM vacancy").fetchone()[0] == 8
        assert db.execute("SELECT count(*) FROM claim").fetchone()[0] == 0


def test_deadline_keeps_prior_jobs_and_limits_single_waits():
    now = [0]
    calls = []

    async def load(url, remaining):
        calls.append(remaining)
        now[0] += 40
        if url == LIST_URL:
            html = ''.join(f'<a data-automation="jobTitle" href="/job/{n}">岗</a>' for n in range(3))
        else:
            html = detail_html()
        return Page(url, html)

    saved = []
    result = asyncio.run(read_jobs(load, lambda job: saved.append(job) or True, clock=lambda: now[0]))
    assert result.status == "stopped" and "时限" in result.reason
    assert calls == [120, 80, 40]
    assert [j.number for j in saved] == ["0"]
    assert result.inserted == 1


def detail_html():
    return ('<h1 data-automation="job-detail-title">合成岗</h1>'
            '<span data-automation="advertiser-name">合成公司</span>'
            '<span data-automation="job-detail-location">香港</span>'
            f'<div data-automation="jobAdDetails">{"完整岗位职责" * 35}</div>')


@pytest.mark.parametrize(("url", "html", "status", "reason"), [
    ("https://id.seek.com/login", "<h1>Sign in</h1>", 200, LOGIN),
    (LIST_URL, '<input type="password">', 200, LOGIN),
    (LIST_URL, "<title>Just a moment...</title>", 403, CHALLENGE),
    (LIST_URL, '<iframe src="https://challenge.example/captcha"></iframe>', 200, CHALLENGE),
    (LIST_URL, "<h1>Too Many Requests</h1>", 200, "限流"),
    (LIST_URL, "", 429, "限流"),
    (LIST_URL, "<h1>Access denied</h1>", 403, "拒绝访问"),
    (LIST_URL, '<a href="/job/1">无法确认是列表卡片</a>', 200, "列表结构变化"),
])
def test_stops_before_opening_details(url, html, status, reason):
    calls = []

    async def load(target, seconds):
        calls.append(target)
        return Page(url, html, status)

    result = asyncio.run(read_jobs(load, pytest.fail))
    assert result.status == "stopped" and reason in result.reason
    assert (result.read, result.inserted, result.skipped, calls) == (0, 0, 0, [LIST_URL])


def test_limit_counts_incomplete_details_and_deduplicates_links():
    calls = []
    saved = []

    async def load(url, _seconds):
        calls.append(url)
        if url == LIST_URL:
            html = "".join(f'<a data-automation="jobTitle" href="/job/{n}">岗位</a>'
                           for n in [1, 1, *range(2, 44)])
        elif url.endswith("/1"):
            html = detail_html().replace("完整岗位职责" * 35, "仅有预览…")
        else:
            html = detail_html()
        return Page(url, html)

    result = asyncio.run(read_jobs(load, lambda job: saved.append(job) or True))
    assert (result.status, result.read, result.inserted, result.skipped) == ("ok", 40, 39, 1)
    assert len(calls) == 41 and calls[-1].endswith("/40")
    assert all(job.number != "1" and job.region == "香港" for job in saved)


@pytest.mark.parametrize(("name", "value"), [
    ("limit", "0"), ("limit", "41"), ("seconds", "0"), ("seconds", "121"),
    ("wait", "59"), ("wait", "901"), ("wait", "bad"),
    ("url", "https://hk.jobsdb.com/job/123/apply"), ("url", "https://example.org/jobs")
])
def test_cli_rejects_invalid_inputs_before_browser_or_db(tmp_path, capsys, name, value):
    assert main(["--data-dir", str(tmp_path), f"--{name}", value]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("options,expected,attach", [
    ([], 600, None), (["--launch", "--wait", "60"], 60, None),
    (["--attach", "http://127.0.0.1:9230", "--wait", "900"], 900, "http://127.0.0.1:9230"),
])
def test_cli_passes_browser_mode_and_wait(tmp_path, monkeypatch, options, expected, attach):
    run = AsyncMock(return_value=Summary())
    monkeypatch.setattr("jobpilot.jobsdb_read_cli.run_browser", run)
    assert main(["--data-dir", str(tmp_path), *options]) == 0
    run.assert_awaited_once_with(tmp_path, LIST_URL, 40, 120, wait_seconds=expected, no_wait=False, attach=attach)


def test_manual_wait_resumes_with_unused_read_time():
    now = [0]
    waits = []

    async def load(url, seconds):
        waits.append(seconds)
        now[0] += 2
        if url == LIST_URL:
            return Page(url, "<title>Just a moment...</title>", 403)
        return Page(url, detail_html())

    async def manual(url, reason, seconds):
        assert (url, reason, seconds) == (LIST_URL, CHALLENGE, 600)
        now[0] += 210
        return Page(url, '<a data-automation="jobTitle" href="/job/123">岗</a>')

    result = asyncio.run(read_jobs(load, lambda _: True, wait_for_user=manual, clock=lambda: now[0]))
    assert (result.status, result.read, result.inserted, waits) == ("ok", 1, 1, [120, 118])


def test_manual_timeout_retains_committed_job(tmp_path):
    async def load(url, seconds):
        if url == LIST_URL:
            html = ''.join(f'<a data-automation="jobTitle" href="/job/{n}">岗</a>' for n in (1, 2))
        elif url.endswith("/1"):
            html = detail_html()
        else:
            html = "<h1>Sign in to continue</h1>"
        return Page(url, html)

    async def timeout(url, reason, seconds):
        assert (url, reason, seconds) == ("https://hk.jobsdb.com/job/2", LOGIN, 60)
        raise TimeoutError

    path = storage.initialize(tmp_path)
    with closing(storage.connect(path)) as db:
        result = asyncio.run(read_jobs(load, lambda job: save_job(db, job), wait_for_user=timeout, wait_seconds=60))
    assert result.status == "stopped" and result.keep_window and "60 秒" in result.reason
    assert result.inserted == 1
    with closing(storage.connect(path, read_only=True)) as db:
        assert db.execute("SELECT count(*) FROM jobsdb_description").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM claim").fetchone()[0] == 0


def test_body_only_challenge_and_login_wall():
    assert Page(LIST_URL, "<main><p>Verify you are human</p></main>").stop_reason() == CHALLENGE
    assert Page(LIST_URL, "<main><p>Security <strong>check</strong></p></main>").stop_reason() == CHALLENGE
    assert not Page(LIST_URL, "<p>Run a security check on each release.</p>").stop_reason()
    assert Page(LIST_URL, "<main>Please sign in to view jobs</main>").stop_reason() == LOGIN
    assert not Page(LIST_URL, '<nav><a href="/login">Sign in</a></nav>').stop_reason()


def test_missing_chrome_stops_before_starting_browser(tmp_path, monkeypatch):
    monkeypatch.setattr("jobpilot.jobsdb_chrome.CHROME", tmp_path / "Google Chrome.app")
    with pytest.raises(RuntimeError, match="未找到正式 Google Chrome"):
        asyncio.run(run_browser(tmp_path, LIST_URL, 40, 120))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("visible", [True, False])
def test_challenge_iframe_requires_visibility(visible):
    frames = SimpleNamespace(count=AsyncMock(return_value=int(visible)))
    page = SimpleNamespace(url=LIST_URL, on=Mock(), locator=Mock(return_value=frames),
                           content=AsyncMock(return_value='<iframe src="https://challenges.cloudflare.com/"></iframe>'))
    snapshot = asyncio.run(BrowserPages(page).snapshot())
    assert snapshot.stop_reason() == (CHALLENGE if visible else "")
    assert ":visible" in page.locator.call_args.args[0]


def test_main_document_challenge_resumes_only_after_recognized_list(monkeypatch, capsys):
    page = SimpleNamespace(url=LIST_URL, on=Mock(), main_frame=object())
    source = BrowserPages(page)
    on_response = page.on.call_args.args[1]

    def respond(status, headers, *, frame=page.main_frame):
        request = SimpleNamespace(is_navigation_request=lambda: True, frame=frame)
        on_response(SimpleNamespace(url=page.url, request=request, status=status, headers=headers))

    async def navigate(url, **kwargs):
        page.url = url
        if url == LIST_URL:
            respond(403, {"cf-mitigated": "challenge"})
            respond(200, {}, frame=object())  # 子框架不能清除主文档的断点。
        else:
            respond(200, {})

    async def manual_navigation(_seconds):
        respond(200, {})

    monkeypatch.setattr(asyncio, "sleep", manual_navigation)
    page.goto = AsyncMock(side_effect=navigate)
    page.content = AsyncMock(side_effect=[
        "<main></main>", "<main></main>", '<a data-automation="jobTitle" href="/job/42">岗位</a>', detail_html(),
    ])
    result = asyncio.run(read_jobs(source.load, lambda job: job.number == "42", wait_for_user=source.wait_for_user))
    assert (result.status, result.read, result.inserted) == ("ok", 1, 1)
    assert [call.args[0] for call in page.goto.await_args_list] == [LIST_URL, "https://hk.jobsdb.com/job/42"]
    assert "请在浏览器窗口里完成 JobsDB 的安全验证" in capsys.readouterr().out


@pytest.mark.parametrize(("failure", "stage"), [
    ("content", "页面快照"), ("screenshot", "截图"), ("title", "页面摘要"),
])
def test_challenge_diagnostic_failure_still_allows_manual_recovery(tmp_path, monkeypatch, capsys, failure, stage):
    from playwright.async_api import Error

    page = MagicMock(url=LIST_URL, main_frame=object(), goto=AsyncMock(), screenshot=AsyncMock(),
                     title=AsyncMock(return_value="岗位"), content=AsyncMock())
    page.is_closed.return_value = False
    page.locator.return_value.inner_text = AsyncMock(return_value="岗位")
    source = BrowserPages(page, tmp_path)
    respond = page.on.call_args.args[1]
    request = SimpleNamespace(is_navigation_request=lambda: True, frame=page.main_frame)
    html = '<a data-automation="jobTitle" href="/job/42">岗位</a>'
    now = 0

    def response(status, headers):
        respond(SimpleNamespace(url=page.url, request=request, status=status, headers=headers))

    async def navigate(url, **kwargs):
        page.url = url
        if url == LIST_URL:
            response(403, {"cf-mitigated": "challenge"})
            page.content.return_value = "<title>Just a moment...</title>"
        else:
            response(200, {})
            page.content.return_value = detail_html()

    async def manual_navigation(seconds):
        assert seconds == 5
        response(200, {})
        page.content.return_value = html

    method = getattr(page, failure)

    def fail_once(*args, **kwargs):
        nonlocal now
        method.side_effect = None
        if failure == "screenshot":
            now += 2
        raise Error("synthetic failure at https://example.test/jobs?access_token=fake-secret&job=42")

    method.side_effect = fail_once
    page.goto.side_effect = navigate
    monkeypatch.setattr(asyncio, "sleep", manual_navigation)

    result = asyncio.run(read_jobs(source.load, lambda job: job.number == "42", seconds=1,
                                  wait_for_user=source.wait_for_user, clock=lambda: now))
    output = capsys.readouterr().out
    assert (result.status, result.read, result.inserted) == ("ok", 1, 1), result.reason
    assert "请在浏览器窗口里完成 JobsDB 的安全验证" in output
    assert f"{stage}失败" in output and "Error: synthetic failure" in output
    assert "fake-secret" not in output and "job=42" in output


class Solver:
    """假求解器：清除验证时把当前页面换成无断点的 DOM，不访问站点。"""

    def __init__(self, page, *, clears=True, error=None, cost=0, clock=None, slow_first=False):
        self.page = page
        self.calls = 0
        self.clears = clears
        self.error = error
        self.cost = cost
        self.clock = clock
        self.slow_first = slow_first

    async def solve(self, page):
        self.calls += 1
        if self.slow_first and self.calls == 1:
            await asyncio.sleep(3600)
        if self.clock is not None:
            self.clock[0] += self.cost
        if self.error is not None:
            raise self.error
        if self.clears:
            self.page.solved = True
            self.page.content.return_value = "<main></main>"


def challenge_page(*, clears=True, error=None, cost=0, clock=None, slow_first=False, recognizes=True):
    page = MagicMock(url=LIST_URL, main_frame=object(), goto=AsyncMock(), screenshot=AsyncMock(),
                     title=AsyncMock(return_value="岗位"), content=AsyncMock())
    page.is_closed.return_value = False
    page.solved = False
    page.locator.return_value.inner_text = AsyncMock(return_value="岗位")
    solver = Solver(page, clears=clears, error=error, cost=cost, clock=clock, slow_first=slow_first)
    source = BrowserPages(page, solver=solver)
    respond = page.on.call_args.args[1]
    request = SimpleNamespace(is_navigation_request=lambda: True, frame=page.main_frame)

    def response(status, headers):
        respond(SimpleNamespace(url=page.url, request=request, status=status, headers=headers))

    async def navigate(url, **kwargs):
        page.url = url
        if not page.solved:
            response(403, {"cf-mitigated": "challenge"})
            page.content.return_value = "<title>Just a moment...</title>"
        elif not recognizes:
            response(200, {})
            page.content.return_value = "<main></main>"
        elif url == LIST_URL:
            response(200, {})
            page.content.return_value = '<a data-automation="jobTitle" href="/job/42">岗位</a>'
        else:
            response(200, {})
            page.content.return_value = detail_html()
    page.goto.side_effect = navigate
    return page, solver, source


def test_auto_solve_clears_challenge_and_continues_reading(capsys):
    page, solver, source = challenge_page()

    result = asyncio.run(read_jobs(source.load, lambda job: job.number == "42", solve=source.solve))

    output = capsys.readouterr().out
    assert (result.status, result.read, result.inserted) == ("ok", 1, 1), result.reason
    assert solver.calls == 1
    assert "自动处理第 1 次" in output and "JobsDB 安全验证已通过" in output
    assert "【需要你操作】" not in output
    assert [call.args[0] for call in page.goto.await_args_list] == [
        LIST_URL, LIST_URL, "https://hk.jobsdb.com/job/42"]


def test_two_unresolved_solves_fall_back_to_manual_wait_with_kept_window(monkeypatch, capsys):
    page, solver, source = challenge_page(clears=False)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=TimeoutError))

    result = asyncio.run(read_jobs(source.load, pytest.fail, wait_for_user=source.wait_for_user,
                                  solve=source.solve, wait_seconds=60))

    output = capsys.readouterr().out
    assert solver.calls == MAX_SOLVES == 2
    assert result.status == "stopped" and result.keep_window
    assert "60 秒，窗口已保留" in result.reason
    assert "自动处理第 2 次后仍有 JobsDB 安全验证" in output
    assert "浏览器窗口已保留" in output and "专用 Chrome 仍占用 profile" in output
    assert "【需要你操作】请在浏览器窗口里完成 JobsDB 的安全验证" in output
    assert page.goto.await_count == 1 + MAX_SOLVES


def test_first_solve_timeout_still_uses_second_quota(monkeypatch, capsys):
    monkeypatch.setattr("jobpilot.jobsdb_live.SOLVE_SECONDS", 0.01)
    page, solver, source = challenge_page(slow_first=True)

    result = asyncio.run(read_jobs(source.load, lambda job: job.number == "42", solve=source.solve))

    output = capsys.readouterr().out
    assert (result.status, result.read, result.inserted) == ("ok", 1, 1), result.reason
    assert solver.calls == MAX_SOLVES
    assert "自动求解失败：TimeoutError" in output
    assert "自动处理第 2 次" in output and "JobsDB 安全验证已通过" in output
    # 初始挑战 + 超时后回读 + 成功回读 + 详情。
    assert page.goto.await_count == 4


def test_solver_errors_use_both_quotas_then_manual_wait(monkeypatch, capsys):
    page, solver, source = challenge_page(error=RuntimeError("solver unavailable"))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=TimeoutError))

    result = asyncio.run(read_jobs(source.load, pytest.fail, wait_for_user=source.wait_for_user,
                                  solve=source.solve, wait_seconds=60))

    output = capsys.readouterr().out
    assert solver.calls == MAX_SOLVES
    assert result.status == "stopped" and result.keep_window
    assert output.count("自动求解失败：RuntimeError: solver unavailable") == 2
    assert "浏览器窗口已保留" in output
    assert page.goto.await_count == 1 + MAX_SOLVES


def test_200_without_recognizable_structure_is_not_success(monkeypatch, capsys):
    page, solver, source = challenge_page(recognizes=False)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=TimeoutError))

    result = asyncio.run(read_jobs(source.load, pytest.fail, wait_for_user=source.wait_for_user,
                                  solve=source.solve, wait_seconds=60))

    output = capsys.readouterr().out
    assert solver.calls == MAX_SOLVES
    assert page.goto.await_count == 1 + MAX_SOLVES
    assert result.status == "stopped" and result.keep_window
    assert "自动处理第 2 次后仍未识别目标页面" in output
    assert "自动求解 2 次后仍未识别目标页面" in output
    assert "JobsDB 安全验证已通过" not in output


def test_auto_solve_time_is_not_charged_to_the_read_deadline():
    now = [0]
    _, solver, source = challenge_page(cost=100, clock=now)

    result = asyncio.run(read_jobs(source.load, lambda job: job.number == "42", seconds=60,
                                  clock=lambda: now[0], solve=source.solve))

    assert (result.status, result.read, result.inserted) == ("ok", 1, 1), result.reason
    assert solver.calls == 1 and now[0] == 100


def test_challenge_after_observed_recovery_stops_before_next_job(monkeypatch):
    page = SimpleNamespace(url=LIST_URL, on=Mock())

    async def navigate(url, **kwargs):
        page.url = url

    page.goto = AsyncMock(side_effect=navigate)
    page.content = AsyncMock(side_effect=[
        "<title>Just a moment...</title>", '<a data-automation="jobTitle" href="/job/42">岗位</a>',
        "<main>Verify you are human</main>",
    ])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    source = BrowserPages(page)
    result = asyncio.run(read_jobs(source.load, pytest.fail, wait_for_user=source.wait_for_user))
    assert result.status == "stopped" and result.keep_window and "再次出现" in result.reason
    assert (result.read, result.inserted, result.skipped) == (0, 0, 0)
    assert page.goto.await_count == 2


@pytest.mark.parametrize("control", ['<button>查看完整<span>职位</span></button>', '<a href="/job/123">查看完整職位</a>'])
def test_full_job_control_marks_truncated_detail(control):
    page = Page("https://hk.jobsdb.com/job/123", detail_html() + control)
    assert page.job("123") is None


class NoSolve:
    """CLI 测试用求解器：不碰页面，只记录读取器是否接线。"""

    calls = 0

    async def solve(self, page):
        type(self).calls += 1


class ClearingSolver:
    """CLI 测试用求解器：把验证页换成无断点的 DOM，模拟求解成功。"""

    calls = 0

    async def solve(self, page):
        type(self).calls += 1
        page.solved = True
        page.content.return_value = "<main></main>"


@pytest.fixture
def fake_cdp(monkeypatch):
    page = MagicMock()
    page.url = LIST_URL
    page.is_closed.return_value = False
    page.goto = AsyncMock()
    page.close = AsyncMock()
    page.screenshot = AsyncMock()
    page.title = AsyncMock(return_value="现场标题")
    page.locator.return_value.inner_text = AsyncMock(return_value="甲" * 210)
    page.content = AsyncMock(return_value="<main/>")
    context = MagicMock()
    context.new_page = AsyncMock(return_value=page)
    browser = MagicMock(contexts=[context])
    pw = MagicMock()
    chromium = pw.__aenter__.return_value.chromium
    chromium.connect_over_cdp = AsyncMock(return_value=browser)
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: pw)
    NoSolve.calls = 0
    monkeypatch.setattr("jobpilot.jobsdb_stealth.AsyncSolver", NoSolve)
    return page, context, browser, chromium


@pytest.mark.parametrize("challenge", [True, False])
def test_cdp_reads_only_own_tab_and_keeps_timeout_window(tmp_path, monkeypatch, capsys, fake_cdp, challenge):
    page, context, browser, chromium = fake_cdp
    if challenge:
        page.content.return_value = "<title>Just a moment...</title>"
    monkeypatch.setattr(jobsdb_chrome, "endpoint", AsyncMock(return_value=jobsdb_chrome.ChromeEndpoint("ws://test")))
    sleep = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    assert main(["--data-dir", str(tmp_path), "--attach", "http://127.0.0.1:9222"]) == 1
    lines = capsys.readouterr().out.splitlines()
    summary = json.loads(lines[-1])
    assert summary["status"] == "stopped" and summary["keep_window"] == challenge
    assert any("甲" * 200 in line and "甲" * 201 not in line for line in lines)
    assert page.screenshot.await_args.kwargs["path"].parent == tmp_path / "evidence"
    if challenge:
        sleep.assert_awaited_once_with(5)
        assert "600 秒" in summary["reason"]
        page.close.assert_not_awaited()
    else:
        assert "结构变化" in summary["reason"]
        page.close.assert_awaited_once()
    assert NoSolve.calls == (MAX_SOLVES if challenge else 0)
    context.new_page.assert_awaited_once()
    assert page.goto.await_count == 1 + (MAX_SOLVES if challenge else 0)
    context.close.assert_not_called()
    browser.close.assert_not_called()
    browser.new_context.assert_not_called()
    chromium.launch.assert_not_called()
    chromium.launch_persistent_context.assert_not_called()
    chromium.connect_over_cdp.assert_awaited_once()


@pytest.mark.parametrize(("html", "reason"), [
    ("<h1>Sign in to continue</h1>", LOGIN),
    ("<title>Just a moment...</title>", CHALLENGE),
], ids=["login", "challenge"])
def test_cli_no_wait_exits_and_keeps_window(tmp_path, monkeypatch, capsys, fake_cdp, html, reason):
    page, _, browser, _ = fake_cdp
    page.content.return_value = html
    process = Mock()
    process.poll.return_value = None
    connection = jobsdb_chrome.ChromeEndpoint("ws://test", process)
    monkeypatch.setattr(jobsdb_chrome, "endpoint", AsyncMock(return_value=connection))
    sleep = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    assert main(["--data-dir", str(tmp_path), "--no-wait"]) == 1
    output = capsys.readouterr().out
    summary = json.loads(output.splitlines()[-1])
    assert summary["status"] == "stopped"
    assert summary["keep_window"] is True
    assert reason in summary["reason"] and "窗口已保留，需要人工处理" in output
    sleep.assert_not_awaited()
    page.close.assert_not_awaited()
    browser.close.assert_not_called()
    process.terminate.assert_not_called()
    assert NoSolve.calls == (MAX_SOLVES if reason == CHALLENGE else 0)


def test_cli_loop_closes_failed_and_interrupted_rounds(tmp_path, monkeypatch, capsys, fake_cdp):
    handlers = {}
    monkeypatch.setattr(asyncio.SelectorEventLoop, "add_signal_handler",
                        lambda _, sig, callback: handlers.__setitem__(sig, callback))
    monkeypatch.setattr(asyncio.SelectorEventLoop, "remove_signal_handler", lambda *_: True)
    page, _, browser, _ = fake_cdp
    page.content.return_value = "<h1>Sign in to continue</h1>"

    async def navigate(url, **kwargs):
        page.url = url
        if page.goto.await_count == 2:
            handlers[signal.SIGINT]()
            await asyncio.Future()

    page.goto.side_effect = navigate
    processes = [Mock(), Mock()]
    for process in processes:
        process.poll.return_value = None
    endpoint = AsyncMock(side_effect=[jobsdb_chrome.ChromeEndpoint("ws://test", process) for process in processes])
    monkeypatch.setattr(jobsdb_chrome, "endpoint", endpoint)

    async def sleep(seconds):
        assert seconds == 60
        page.close.assert_awaited_once()
        processes[0].terminate.assert_called_once()

    monkeypatch.setattr(jobsdb_read_cli, "sleep", sleep)
    assert main(["--data-dir", str(tmp_path), "--every", "1", "--no-wait"]) == 0
    assert endpoint.await_count == page.close.await_count == 2
    processes[1].terminate.assert_called_once()
    browser.close.assert_not_called()
    output = capsys.readouterr().out
    assert "需要登录 JobsDB，本轮结束后关闭标签" in output
    assert output.splitlines()[-1] == "收到 SIGINT，已退出循环，完成 1 轮。"
    print(output, end="")


def test_cli_loop_closes_tab_if_interrupted_during_creation(tmp_path, monkeypatch, capsys, fake_cdp):
    handlers = {}
    monkeypatch.setattr(asyncio.SelectorEventLoop, "add_signal_handler",
                        lambda _, sig, callback: handlers.__setitem__(sig, callback))
    monkeypatch.setattr(asyncio.SelectorEventLoop, "remove_signal_handler", lambda *_: True)
    page, context, browser, _ = fake_cdp

    async def new_page():
        handlers[signal.SIGTERM]()
        await asyncio.sleep(0)
        return page

    context.new_page.side_effect = new_page
    monkeypatch.setattr(jobsdb_chrome, "endpoint", AsyncMock(return_value=jobsdb_chrome.ChromeEndpoint("ws://test")))
    assert main(["--data-dir", str(tmp_path), "--every", "1", "--attach", "http://127.0.0.1:9222"]) == 0
    page.close.assert_awaited_once()
    browser.close.assert_not_called()
    assert capsys.readouterr().out.splitlines()[-1] == "收到 SIGTERM，已退出循环，完成 0 轮。"


def test_cli_auto_solves_challenge_and_continues_reading(tmp_path, monkeypatch, capsys, fake_cdp):
    page, _, _, _ = fake_cdp
    page.solved = False
    handlers = {}
    page.on.side_effect = lambda event, handler: handlers.setdefault(event, handler)
    request = SimpleNamespace(is_navigation_request=lambda: True, frame=page.main_frame)

    def response(status, headers):
        handlers["response"](SimpleNamespace(url=page.url, request=request, status=status, headers=headers))

    async def navigate(url, **kwargs):
        page.url = url
        if not page.solved:
            response(403, {"cf-mitigated": "challenge"})
            page.content.return_value = "<title>Just a moment...</title>"
        elif url == LIST_URL:
            response(200, {})
            page.content.return_value = '<a data-automation="jobTitle" href="/job/42">岗位</a>'
        else:
            response(200, {})
            page.content.return_value = detail_html()

    page.goto.side_effect = navigate
    monkeypatch.setattr(jobsdb_chrome, "endpoint", AsyncMock(return_value=jobsdb_chrome.ChromeEndpoint("ws://test")))
    ClearingSolver.calls = 0
    monkeypatch.setattr("jobpilot.jobsdb_stealth.AsyncSolver", ClearingSolver)

    assert main(["--data-dir", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    summary = json.loads(output.splitlines()[-1])
    assert (summary["status"], summary["read"], summary["inserted"]) == ("ok", 1, 1)
    assert ClearingSolver.calls == 1
    assert "自动处理第 1 次" in output and "JobsDB 安全验证已通过" in output
    page.close.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["ok", "login", "navigation", "connection", "startup", "termination_timeout"])
def test_reader_manages_only_the_chrome_it_started(tmp_path, monkeypatch, capsys, fake_cdp, outcome):
    from subprocess import TimeoutExpired
    from playwright.async_api import Error

    page, _, _, chromium = fake_cdp
    chrome = tmp_path / "Chrome"
    chrome.touch()
    process = Mock(pid=1234)
    process.poll.return_value = None
    monkeypatch.setattr(jobsdb_chrome, "CHROME", chrome)
    monkeypatch.setattr(jobsdb_chrome, "_proxy_flags", lambda: ())
    monkeypatch.setattr(jobsdb_chrome, "_port_free", lambda _: True)
    monkeypatch.setattr(jobsdb_chrome, "_listens", lambda *_: True)
    probe = Mock(return_value={"Browser": "Chrome/test", "webSocketDebuggerUrl": "ws://test"})
    monkeypatch.setattr(jobsdb_chrome, "_version", probe)
    launch = Mock(return_value=process)
    monkeypatch.setattr(jobsdb_chrome.subprocess, "Popen", launch)

    async def navigate(url, **kwargs):
        page.url = url

    page.goto.side_effect = navigate
    page.content.side_effect = ['<a data-automation="jobTitle" href="/job/42">岗位</a>', detail_html()]
    if outcome == "login":
        page.content.side_effect = None
        page.content.return_value = "<h1>Sign in to continue</h1>"
        monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=TimeoutError))
    elif outcome == "navigation":
        page.goto.side_effect = Error("navigation failed")
        page.screenshot.side_effect = Error("screenshot failed")
    elif outcome == "connection":
        chromium.connect_over_cdp.side_effect = Error("CDP connection failed")
    elif outcome == "startup":
        probe.side_effect = OSError("CDP startup failed")
    elif outcome == "termination_timeout":
        process.wait.side_effect = [TimeoutExpired("Chrome", 5), 0]

    assert main(["--data-dir", str(tmp_path), "--wait", "60"]) == int(outcome not in ("ok", "termination_timeout"))
    output = capsys.readouterr().out
    summary = json.loads(output.splitlines()[-1])
    launch.assert_called_once()
    if outcome == "login":
        assert summary["status"] == "stopped" and summary["keep_window"]
        assert "窗口保留" in output and "profile 仍被占用" in output
        page.close.assert_not_awaited()
        process.terminate.assert_not_called()
    else:
        assert not summary["keep_window"]
        process.terminate.assert_called_once()
        assert process.wait.call_count == (2 if outcome == "termination_timeout" else 1)
        assert process.kill.call_count == int(outcome == "termination_timeout")
    if outcome in ("ok", "termination_timeout"):
        assert (summary["status"], summary["inserted"]) == ("ok", 1)
        page.close.assert_awaited_once()
    elif outcome == "navigation":
        assert "截图失败：Error: screenshot failed" in output
        assert "Error: navigation failed" in summary["reason"]
        page.close.assert_awaited_once()
    elif outcome == "connection":
        assert "Error: CDP connection failed" in summary["reason"]
    elif outcome == "startup":
        assert "OSError: CDP startup failed" in summary["reason"]


def test_closed_page_during_manual_verification_stops_read(monkeypatch):
    from playwright.async_api import Error

    page = SimpleNamespace(
        url=LIST_URL, on=Mock(), goto=AsyncMock(), is_closed=lambda: True,
        content=AsyncMock(side_effect=["<title>Just a moment...</title>", Error("Target closed")]),
    )
    source = BrowserPages(page)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = asyncio.run(read_jobs(source.load, pytest.fail, wait_for_user=source.wait_for_user))
    assert result.status == "stopped" and result.reason == "人工等待期间 JobsDB 页面已关闭。"
    assert not result.keep_window
    assert (result.read, result.inserted, result.skipped) == (0, 0, 0)
    page.goto.assert_awaited_once()


def test_read_only_pages_after_reopening(tmp_path):
    from jobpilot import create_app
    job = Page("https://hk.jobsdb.com/job/123", detail_html()).job("123")
    with closing(storage.connect(storage.initialize(tmp_path))) as db:
        save_job(db, job)
    client = create_app(tmp_path).test_client()
    listing = client.get("/platforms/jobsdb")
    assert listing.status_code == 200 and b'/vacancies/jobsdb-123' in listing.data
    detail = client.get("/vacancies/jobsdb-123")
    assert detail.status_code == 200
    text = detail.get_data(as_text=True)
    assert "<h1>合成岗</h1>" in text
    assert all(state in text for state in ("尚未上传", "尚未申请", "未送达"))
    assert text.count('class="step-heading"') == 5


def test_next_page_only_follows_explicit_list_links():
    calls = []

    async def load(url, seconds):
        calls.append(url)
        if url == LIST_URL:
            html = '<a data-automation="jobTitle" href="/job/1">岗</a><a rel="next" href="?page=2">下一页</a>'
        elif url.endswith("?page=2"):
            html = '<a data-automation="jobTitle" href="/job/2">岗</a><a rel="next" href="/login">变动</a>'
        else:
            html = detail_html()
        return Page(url, html)

    result = asyncio.run(read_jobs(load, lambda job: True))
    assert (result.status, result.inserted) == ("stopped", 2)
    assert "下一页" in result.reason
    assert calls == [LIST_URL, "https://hk.jobsdb.com/job/1", LIST_URL + "?page=2", "https://hk.jobsdb.com/job/2"]


@pytest.mark.parametrize(("wall", "reason"), [
    ("<p>Performing <strong>security verification</strong></p>", CHALLENGE),
    ("<title>Attention Required</title>", CHALLENGE),
    ("<p>Sign in to view this job</p>", LOGIN),
])
def test_detail_wall_precedes_preview_and_next_job(wall, reason):
    details = []

    async def load(url, seconds):
        if url == LIST_URL:
            return Page(url, ''.join(f'<a data-automation="jobTitle" href="/job/{n}">岗</a>' for n in (1, 2)))
        details.append(url)
        return Page(url, detail_html() + wall)

    async def manual(url, actual_reason, seconds):
        assert actual_reason == reason
        raise TimeoutError

    result = asyncio.run(read_jobs(load, pytest.fail, wait_for_user=manual))
    assert result.status == "stopped" and result.keep_window
    assert (result.inserted, result.skipped, details) == (0, 0, ["https://hk.jobsdb.com/job/1"])


@pytest.mark.parametrize("url", [
    LIST_URL + "/../job/123/apply", LIST_URL + "/%2e%2e/job/123/apply",
    LIST_URL + r"/..\job\123\apply", LIST_URL + "/%2F..%2Fjob%2F123",
])
def test_reject_list_traversal_before_navigation(url):
    with pytest.raises(ValueError, match="列表地址"):
        validate(url, 40, 120)


def test_saved_jobs_link_does_not_block_a_public_detail():
    url = "https://hk.jobsdb.com/job/123"
    html = detail_html() + '<aside><a href="/login">Sign in to view jobs you have saved</a></aside>'
    page = Page(url, html)
    assert not page.stop_reason()
    assert page.job("123").title == "合成岗"


def test_two_challenges_share_one_human_budget():
    now = [0]
    calls = []

    async def load(url, seconds):
        calls.append(("read", seconds))
        now[0] += 2
        return Page(url, "<title>Just a moment...</title>", 403)

    async def manual(url, reason, seconds):
        calls.append(("wait", seconds))
        if url == LIST_URL:
            now[0] += 50
            return Page(url, '<a data-automation="jobTitle" href="/job/1">岗</a>')
        now[0] += seconds
        return Page(url, detail_html())

    result = asyncio.run(read_jobs(load, pytest.fail, wait_seconds=60, wait_for_user=manual, clock=lambda: now[0]))
    assert calls == [("read", 120), ("wait", 60), ("read", 118), ("wait", 10)]
    assert result.keep_window and result.status == "stopped" and "60 秒" in result.reason
    assert (result.read, result.inserted, result.skipped) == (0, 0, 0)


def test_list_card_with_tracking_and_pagination_rel_tokens():
    html = ('<a data-automation="job-list-item-link-overlay" href="/job/123">岗位</a>'
            '<a data-automation="jobTitle" href="/job/123?type=standard&amp;origin=cardTitle#sol=abc">岗位</a>'
            '<a data-automation="page-2" rel="nofollow" href="/jobs?page=2">2</a>'
            '<a data-automation="page-2" rel="nofollow next" href="/jobs?page=2">Next</a>')
    page = Page(LIST_URL, html)
    assert page.ids == ["123"]
    assert page.next_url == LIST_URL + "?page=2"
