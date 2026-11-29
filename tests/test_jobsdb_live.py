import asyncio
import json
from contextlib import closing
from dataclasses import replace
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from jobpilot import storage
from jobpilot.jobsdb_live import BrowserPages, CHALLENGE, LIST_URL, LOGIN, Job, Page, read_jobs, run_browser, save_job, validate
from jobpilot.jobsdb_read_cli import main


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


@pytest.mark.parametrize("options,expected", [([], "600"), (["--wait", "60"], "60"), (["--wait", "900"], "900")])
def test_cli_passes_wait_to_worker(tmp_path, monkeypatch, options, expected):
    def spawn(command, **kwargs):
        assert command[-5:] == [str(tmp_path), LIST_URL, "40", "120", expected]
        return SimpleNamespace(stdout=StringIO('{"status":"ok","keep_window":false}\n'), wait=lambda: 0)

    monkeypatch.setattr("jobpilot.jobsdb_read_cli.subprocess.Popen", spawn)
    assert main(["--data-dir", str(tmp_path), *options]) == 0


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
    monkeypatch.setattr("jobpilot.jobsdb_live.CHROME_APP", tmp_path / "Google Chrome.app")
    with pytest.raises(RuntimeError, match="未找到正式 Google Chrome"):
        asyncio.run(run_browser(tmp_path, LIST_URL, 40, 120, pytest.fail))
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
    assert result.status == "stopped" and "再次出现" in result.reason
    assert (result.read, result.inserted, result.skipped) == (0, 0, 0)
    assert page.goto.await_count == 2


@pytest.mark.parametrize("control", ['<button>查看完整<span>职位</span></button>', '<a href="/job/123">查看完整職位</a>'])
def test_full_job_control_marks_truncated_detail(control):
    page = Page("https://hk.jobsdb.com/job/123", detail_html() + control)
    assert page.job("123") is None


def test_cli_exits_one_without_waiting_for_retained_window(tmp_path, monkeypatch):
    summary = {"status": "stopped", "keep_window": True}
    worker = SimpleNamespace(stdout=StringIO(json.dumps(summary) + "\n"), wait=Mock())
    monkeypatch.setattr("jobpilot.jobsdb_read_cli.subprocess.Popen", lambda *args, **kwargs: worker)
    assert main(["--data-dir", str(tmp_path)]) == 1
    worker.wait.assert_not_called()


def test_verification_timeout_reports_before_user_closes_window(tmp_path, monkeypatch):
    page = SimpleNamespace(url=LIST_URL, goto=AsyncMock(), on=Mock(), remove_listener=Mock(),
                           content=AsyncMock(return_value="<title>Just a moment...</title>"))
    context = SimpleNamespace(pages=[page], on=Mock(), close=AsyncMock())
    launch = AsyncMock(return_value=context)
    playwright = MagicMock()
    playwright.__aenter__.return_value = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: playwright)
    monkeypatch.setattr("jobpilot.jobsdb_live.CHROME_APP", tmp_path)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=TimeoutError))

    async def run():
        reported = asyncio.get_running_loop().create_future()
        worker = asyncio.create_task(run_browser(tmp_path, LIST_URL, 40, 120, reported.set_result))
        result = await asyncio.wait_for(reported, 1)
        assert result.status == "stopped" and result.keep_window and "600 秒" in result.reason
        assert not worker.done()
        context.close.assert_not_awaited()
        assert context.on.call_args.args[0] == "close"
        context.on.call_args.args[1](context)
        assert await worker == result

    asyncio.run(run())
    assert launch.call_args.args == (tmp_path / "profile" / "jobsdb",)
    context.close.assert_awaited_once()
    page.goto.assert_awaited_once()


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


@pytest.mark.parametrize("message,release_at", [
    ("Failed to create SingletonLock: File exists (17)", 4),
    ("user data directory is already in use", None),
    ("browserType.launchPersistentContext: Executable doesn't exist", None),
])
def test_profile_start_retries_only_for_contention(tmp_path, capsys, message, release_at):
    from playwright.async_api import Error
    from jobpilot.jobsdb_live import launch_profile

    now = [0]
    attempts = []
    profile = tmp_path / "profile" / "jobsdb"

    async def launch(path, **kwargs):
        assert path == profile and kwargs["headless"] is False
        assert kwargs["channel"] == "chrome" and kwargs["accept_downloads"] is False
        attempts.append(now[0])
        if now[0] != release_at:
            raise Error(message)
        return "context"

    async def sleep(seconds):
        assert seconds == 2
        now[0] += seconds

    start = launch_profile(launch, profile, clock=lambda: now[0], sleep=sleep)
    if release_at is not None:
        assert asyncio.run(start) == "context"
        assert attempts == [0, 2, 4]
    elif message.startswith("user data"):
        with pytest.raises(RuntimeError, match="120 秒"):
            asyncio.run(start)
        assert now[0] == 120
    else:
        with pytest.raises(Error, match="Executable"):
            asyncio.run(start)
        assert attempts == [0]
        assert not capsys.readouterr().out
        return
    assert capsys.readouterr().out.count("请先关闭之前打开的 JobsDB 专用 Chrome 窗口") == 1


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
