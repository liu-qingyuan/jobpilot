import json
import shlex
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from patchright.sync_api import Error as PatchrightError

from apply_worker import FILE, JOB, KEY, URL, Source, authorize_delivery, deliver, write_ai_config
from jobpilot import jobsdb_apply_cli as cli, jobsdb_stealth, ledger, storage
from test_ledger_migration import snapshot, v6_database

SHA = "ab" * 32


@pytest.fixture
def db(tmp_path):
    write_ai_config(tmp_path)
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as conn:
        yield conn


def test_v9_backfill_is_atomic_and_repeatable(tmp_path):
    path = v6_database(tmp_path)
    sql = Path(storage.__file__).parent
    with closing(storage.connect(path)) as db:
        for version in (7, 8):
            db.executescript((sql / f"ledger_v{version}.sql").read_text())
        for job in ("96183421", "96135071", "96186090"):
            db.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 20)", (job, SHA))
            receipt = '{"platform_ref":"doc"}' if job == "96183421" else None
            db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'upload', ?, 21)", (job, receipt))
        db.execute("""INSERT INTO claim VALUES ('jobsdb','96183421','apply','{"platform_ref":"sent"}',33)""")
        before = snapshot(db, ("attempt", "claim", "authorization"))
    storage.initialize(tmp_path)
    with closing(storage.connect(path)) as db:
        after = snapshot(db, (*before, "delivery_attempt", "sqlite_sequence"))
        assert all(after[k] == v for k, v in before.items())
        assert [tuple(r) for r in db.execute("""
            SELECT platform_job_id,state,stage,reason,started_at,finished_at
            FROM delivery_attempt ORDER BY platform_job_id
        """)] == [
            ("96135071", "failed", "materials", "材料交接后未取得确认", 21, 21),
            ("96183421", "delivered", None, None, 21, 33),
            ("96186090", "failed", "materials", "材料交接后未取得确认", 21, 21),
        ]
        db.executescript((sql / "ledger_v9.sql").read_text())
        storage.initialize(tmp_path)
        assert snapshot(db, after) == after
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_new_database_has_empty_delivery_attempts(db):
    assert db.execute("PRAGMA user_version").fetchone()[0] == 10
    assert not ledger.attempt_history(db, **KEY)
    assert db.execute("PRAGMA table_list(delivery_attempt)").fetchone()["strict"]


def test_terminal_transition_is_idempotent(db):
    first = ledger.open_attempt(db, **KEY, material_sha256=SHA, now=1)
    failed = dict(state="failed", stage="submit", reason="未提交", detail={"observed": "未提交"})
    ledger.finish_attempt(db, first, **failed, now=2)
    original = ledger.attempt_history(db, **KEY)
    ledger.finish_attempt(db, first, **failed, now=3)
    assert ledger.attempt_history(db, **KEY) == original
    for change in ({"reason": "另一原因"}, {"detail": {}}, {"stage": "reconcile"}):
        with pytest.raises(ledger.EvidenceConflict):
            ledger.finish_attempt(db, first, **(failed | change))
    with pytest.raises(ledger.EvidenceConflict):
        ledger.finish_attempt(db, first, state="delivered")
    later = ledger.open_attempt(db, **KEY, material_sha256=SHA, now=1)
    assert [a["id"] for a in ledger.status(db, **KEY)["attempts"]] == [later, first]


@pytest.mark.parametrize("invalid", [dict(state="running"), dict(state="failed"), dict(state="failed", stage="submit"),
                                     dict(state="delivered", reason="未提交"), dict(state="failed", stage="other")])
def test_invalid_finish_preserves_running_row(db, invalid):
    attempt = ledger.open_attempt(db, **KEY, material_sha256=SHA)
    with pytest.raises(ledger.InvalidRequest):
        ledger.finish_attempt(db, attempt, **invalid)
    assert ledger.status(db, **KEY)["latest_attempt"]["state"] == "running"


def test_one_delivered_per_job_even_with_two_open_attempts(db):
    first, second = [ledger.open_attempt(db, **KEY, material_sha256=SHA) for _ in range(2)]
    ledger.finish_attempt(db, second, state="delivered")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.finish_attempt(db, first, state="delivered")
    assert ledger.open_attempt(db, **KEY, material_sha256=SHA) is None
    assert db.execute("SELECT count(*) FROM delivery_attempt WHERE state='delivered'").fetchone()[0] == 1


@pytest.mark.parametrize("case,status,state,stage,reason", [
    ("applied", "SUBMITTED", "delivered", None, None),
    ("document", "STOPPED", "failed", "materials", "材料复核未完成：更新资料页后未进入复核页"),
    ("absent", "STOPPED", "failed", "materials", "材料未在平台留下记录"),
    ("offline", "UNKNOWN", "failed", "reconcile", "对账未完成：验证码"),
])
def test_reconcile_pending_claim_has_no_action_rights(db, tmp_path, monkeypatch, case, status, state, stage, reason):
    db.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 1)", (JOB, SHA))
    db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'upload', NULL, 2)", (JOB,))
    before = snapshot(db, ("claim", "authorization", "attempt"))
    reads = []

    class ReadOnly:
        def reconcile(self, filename, platform_ref):
            reads.append(filename)
            if case == "offline":
                raise RuntimeError("验证码")
            return dict(applied=case == "applied", material=case == "document", url=URL)

    monkeypatch.setattr(ledger, "claim_step", lambda *a, **kw: pytest.fail("对账进行了占位"))
    result = deliver(db, ReadOnly())
    attempt = result["attempt"]
    assert [result["status"], attempt["state"], attempt["stage"], attempt["reason"]] == [status, state, stage, reason]
    assert reads == [FILE] and snapshot(db, before) == before
    projection = ledger.status(db, **KEY, include_claims=True)
    assert projection["needs_verification"] and not projection["evidence"]
    detail = attempt["detail"]
    assert detail["source"] == "reconcile" and detail["platform_job_id"] == JOB
    assert detail["reconcile_claims"] == ["upload"]
    assert detail["observed"]["trigger"] == "已有未取证占位"
    assert {"judge", "url", "evidence_path", "expected", "observed", "stage"} <= detail.keys()
    assert json.loads((Path(detail["evidence_path"]) / "result.json").read_text()) == detail
    if case == "document":
        assert detail["recovery_hint"] == "该岗位有未取证的材料占位，可用补证路径继续"
        assert "retry" not in detail
    if case == "offline":
        argv = shlex.split(detail["retry_reconcile"])[3:]
        class Recovered(ReadOnly):
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def reconcile(self, *args):
                return dict(applied=True, url=URL)
        monkeypatch.setattr(cli, "JobsDBSource", lambda *a, **kw: Recovered())
        assert cli.main(argv) == 0
        latest, original = ledger.attempt_history(db, **KEY)
        assert latest["id"] != original["id"] and latest["state"] == "delivered"
        assert original == projection["latest_attempt"] and snapshot(db, before) == before
    assert not db.execute("SELECT 1 FROM delivery_attempt WHERE state='running'").fetchone()


def test_lost_submit_response_reconciles_without_forging_receipt(db, tmp_path, monkeypatch):
    calls = []
    claim = ledger.claim_step
    def tracked(*args, **kwargs):
        calls.append(kwargs["step"])
        return claim(*args, **kwargs)
    monkeypatch.setattr(ledger, "claim_step", tracked)
    for action in ("upload", "apply"):
        ledger.set_authorization(db, platform="jobsdb", action=action, max_outbound=2, expires_at=4102444800)
    class LostResponse(Source):
        def success_page(self):
            raise ConnectionError("连接已断开")
    source = LostResponse(tmp_path)
    result = deliver(db, source)
    assert result["status"] == "SUBMITTED" and result["attempt"]["detail"]["source"] == "reconcile"
    assert calls == source.actions() == ["upload", "apply"]
    assert list(result["evidence"]) == ["upload"]
    assert deliver(db, object())["status"] == "SKIPPED"
    assert len(ledger.attempt_history(db, **KEY)) == 1


def test_retry_after_failure_keeps_the_original(db, tmp_path):
    source = Source(tmp_path)
    first = deliver(db, source)["attempt"]
    assert first["state"] == "failed"
    before = ledger.attempt_history(db, **KEY)
    result = deliver(db, source)["attempt"]
    latest, original = ledger.attempt_history(db, **KEY)
    assert result["id"] == latest["id"] != first["id"]
    assert original == before[0] and latest["state"] == "failed"
    assert not source.actions()


def test_cli_skip_does_not_construct_source_or_read_files(db, tmp_path, monkeypatch, capsys):
    attempt = ledger.open_attempt(db, **KEY, material_sha256=SHA)
    ledger.finish_attempt(db, attempt, state="delivered")
    before = snapshot(db, ("delivery_attempt", "claim", "authorization"))
    monkeypatch.setattr(cli, "JobsDBSource", lambda *a, **kw: pytest.fail("启动了浏览器来源"))
    assert cli.main(["--data-dir", str(tmp_path), "--job", JOB,
                     "--resume", "unavailable", "--answers", "unavailable"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "SKIPPED" and result["attempt"]["id"] == attempt
    assert snapshot(db, before) == before


@pytest.fixture(scope="module")
def offline_dom():
    """Exercise Playwright selectors against inline HTML. The page has no network access."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw, pw.chromium.launch() as browser:
        context = browser.new_context(offline=True)
        page = context.new_page()
        page.set_default_timeout(300)
        yield page


class InlinePage:
    def __init__(self, dom, html):
        self.dom = dom
        self.html = html
        self.visited = []

    def goto(self, url, **_):
        self.url = url
        self.visited.append(url)
        self.dom.set_content(self.html[url])
        return SimpleNamespace(status=200, headers={})

    def __getattr__(self, name):
        return getattr(self.dom, name)


@pytest.fixture
def reconcile_challenge(db, tmp_path, offline_dom, monkeypatch, capsys):
    authorize_delivery(db)
    db.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 1)", (JOB, SHA))
    db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'upload', NULL, 2)", (JOB,))
    previous = ledger.open_attempt(db, **KEY, material_sha256=SHA, now=1)
    ledger.finish_attempt(db, previous, state="failed", stage="reconcile", reason="上次对账未完成",
                          detail=dict(reconcile_claims=["upload"], filename=FILE), now=3)
    before = snapshot(db, ("claim", "authorization", "attempt"))

    page = InlinePage(offline_dom, {URL: "<title>Just a moment...</title>"})
    session = MagicMock()
    session.context.new_page.return_value = page
    monkeypatch.setattr(jobsdb_stealth, "_session", lambda **_: session)
    monkeypatch.setattr(jobsdb_stealth.jobsdb_chrome, "proxy", lambda: None)

    def run():
        code = cli.main(["--data-dir", str(tmp_path), "--job", JOB, "--reconcile-only", str(previous)])
        assert snapshot(db, before) == before
        return code, json.loads(capsys.readouterr().out)

    return page, session._cloudflare_solver, run


def test_reconcile_detail_challenge_is_solved_and_confirms_delivery(reconcile_challenge):
    page, solver, run = reconcile_challenge

    def accept_challenge(actual_page):
        assert actual_page is page
        page.html[URL] = "<p>You applied on 3 Dec 2026</p>"

    solver.side_effect = accept_challenge
    code, result = run()

    assert result["status"] == "SUBMITTED", result["reason"]
    assert code == 0 and result["attempt"]["state"] == "delivered"
    assert result["attempt"]["detail"]["observed"]["platform"] == {"applied": True, "url": URL}
    solver.assert_called_once_with(page)
    assert page.visited == [URL, URL]


def test_reconcile_detail_challenge_stops_after_two_solves(reconcile_challenge):
    page, solver, run = reconcile_challenge
    code, result = run()

    attempt = result["attempt"]
    assert (code, result["status"], attempt["state"], attempt["stage"]) == (1, "UNKNOWN", "failed", "reconcile")
    assert result["reason"] == attempt["reason"] == f"对账未完成：岗位详情页安全验证未通过（{URL}）"
    assert shlex.split(attempt["detail"]["retry_reconcile"])[-2:] == ["--reconcile-only", str(attempt["id"])]
    assert solver.call_args_list == [call(page), call(page)]
    assert page.visited == [URL, URL, URL]


def test_reconcile_detail_solver_exception_returns_unknown(reconcile_challenge):
    page, solver, run = reconcile_challenge
    solver.side_effect = RuntimeError("solver unavailable")
    code, result = run()

    attempt = result["attempt"]
    assert (code, result["status"], attempt["state"], attempt["stage"]) == (1, "UNKNOWN", "failed", "reconcile")
    assert result["reason"] == attempt["reason"] == f"对账未完成：岗位详情页安全验证未通过（{URL}）：solver unavailable"
    assert shlex.split(attempt["detail"]["retry_reconcile"])[-2:] == ["--reconcile-only", str(attempt["id"])]
    solver.assert_called_once_with(page)
    assert page.visited == [URL]


@pytest.mark.parametrize("detail", [
    pytest.param('<span data-automation="account name">Account</span>'
                 '<p data-automation="jobAdDetails">Description</p>', id="with-jd"),
    pytest.param("", id="without-jd"),
])
def test_reconcile_detail_marker_confirms_delivery(db, tmp_path, offline_dom, detail):
    from jobpilot.jobsdb_delivery import JobsDBSource

    db.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 1)", (JOB, SHA))
    db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'upload', NULL, 2)", (JOB,))
    before = snapshot(db, ("claim", "authorization", "attempt"))

    page = InlinePage(offline_dom, {URL: detail + "<p>You applied on 3 Dec 2026</p>"})
    source = JobsDBSource(JOB, tmp_path)
    source.page = page

    result = deliver(db, source)

    assert result["status"] == "SUBMITTED"
    assert result["attempt"]["state"] == "delivered"
    assert result["claims"] == ["upload"] and result["evidence"] == {}
    assert result["attempt"]["detail"]["observed"]["platform"] == {"applied": True, "url": URL}
    assert page.visited == [URL]
    assert snapshot(db, before) == before


def test_reconcile_detail_without_marker_stops_at_submit_with_upload_evidence(db, tmp_path, offline_dom):
    from jobpilot.jobsdb_delivery import JobsDBSource

    db.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 1)", (JOB, SHA))
    upload = dict(platform_ref="doc", filename=FILE)
    db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'upload', ?, 2)", (JOB, json.dumps(upload)))
    db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'apply', NULL, 3)", (JOB,))
    before = snapshot(db, ("claim", "authorization", "attempt"))
    page = InlinePage(offline_dom, {
        URL: '<span data-automation="account name">Account</span><p data-automation="jobAdDetails">Description</p>',
    })
    source = JobsDBSource(JOB, tmp_path)
    source.page = page

    result = deliver(db, source)

    attempt = result["attempt"]
    assert (result["status"], attempt["state"], attempt["stage"], attempt["reason"]) == (
        "STOPPED", "failed", "submit", "材料已交接、申请未提交",
    )
    assert result["evidence"] == {"upload": upload}
    assert page.visited == [URL] and snapshot(db, before) == before


@pytest.mark.parametrize("failure,html,cause", [
    pytest.param("network", "", "Page.goto: net::ERR_CONNECTION_RESET", id="navigation-error"),
    pytest.param("no-response", "", "平台未返回页面", id="no-response"),
    pytest.param("wall", "<title>Sign in to continue</title>", "需要登录 JobsDB", id="login-wall"),
    pytest.param("challenge", "<title>Just a moment...</title>", "岗位详情页安全验证未通过", id="challenge"),
])
def test_reconcile_unreadable_job_detail_returns_unknown_and_keeps_read_only_retry(
        db, tmp_path, offline_dom, monkeypatch, capsys, failure, html, cause):
    from jobpilot.jobsdb_delivery import JobsDBSource

    db.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 1)", (JOB, SHA))
    db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'upload', NULL, 2)", (JOB,))
    before = snapshot(db, ("claim", "authorization", "attempt"))

    class UnavailableDetail(InlinePage):
        def goto(self, url, **kwargs):
            response = super().goto(url, **kwargs)
            if failure == "network":
                raise PatchrightError(cause)
            if failure == "no-response":
                return None
            return response

    page = UnavailableDetail(offline_dom, {URL: html})
    source = JobsDBSource(JOB, tmp_path)
    source.page = page

    result = deliver(db, source)

    attempt = result["attempt"]
    assert (result["status"], attempt["state"], attempt["stage"]) == ("UNKNOWN", "failed", "reconcile")
    if failure == "challenge":
        assert attempt["reason"] == f"对账未完成：{cause}（{URL}）"
    else:
        problem = "读取岗位详情页失败" if failure == "wall" else "岗位详情页不可达"
        assert attempt["reason"] == f"对账未完成：{problem}（{URL}）：{cause}"
    assert attempt["reason"] == result["reason"]
    detail = attempt["detail"]
    assert detail["observed"]["reconcile_url"] == URL
    command = shlex.split(detail["retry_reconcile"])
    assert command[1:] == [
        "-m", "jobpilot.jobsdb_apply_cli", "--data-dir", str(tmp_path.resolve()),
        "--job", JOB, "--reconcile-only", str(attempt["id"]),
    ]
    assert json.loads((Path(detail["evidence_path"]) / "result.json").read_text()) == detail
    assert page.visited == [URL]
    assert snapshot(db, before) == before
    original = ledger.attempt_history(db, **KEY)[0]

    recovered = InlinePage(offline_dom, {URL: "<p>You applied on 3 Dec 2026</p>"})
    source.page = recovered
    monkeypatch.setattr(cli, "JobsDBSource", lambda *_: source)
    monkeypatch.setattr(cli, "close_stale_profile", lambda _: None)
    assert cli.main(command[3:]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "SUBMITTED"
    latest, failed = ledger.attempt_history(db, **KEY)
    assert latest["state"] == "delivered" and failed == original
    assert recovered.visited == [URL] and snapshot(db, before) == before


@pytest.mark.parametrize("match", ["filename", "ref", "absent"])
def test_reconcile_detail_without_marker_checks_library_for_unconfirmed_material(db, tmp_path, offline_dom, match):
    from jobpilot.jobsdb_delivery import JobsDBSource
    from jobpilot.jobsdb_documents import RESUME_URL
    from test_jobsdb_documents import FIRST, item, library

    db.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 1)", (JOB, SHA))
    db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'upload', NULL, 2)", (JOB,))
    before = snapshot(db, ("claim", "authorization", "attempt"))
    name = FILE if match == "filename" else "Example.pdf"
    page = InlinePage(offline_dom, {
        URL: '<span data-automation="account name">Account</span><p data-automation="jobAdDetails">Description</p>',
        RESUME_URL: library(item(FIRST, name, "Added today"), 1),
    })
    source = JobsDBSource(JOB, tmp_path)
    source.page = page

    result = deliver(db, source, existing_document=FIRST if match == "ref" else None)

    found = match != "absent"
    attempt = result["attempt"]
    assert (result["status"], attempt["state"], attempt["stage"]) == (
        "STOPPED", "failed", "materials",
    )
    assert attempt["reason"] == (
        "材料复核未完成：更新资料页后未进入复核页" if found else "材料未在平台留下记录"
    )
    assert attempt["detail"]["observed"]["platform"] == dict(applied=False, material=found, url=RESUME_URL)
    assert page.visited == [URL, RESUME_URL] and snapshot(db, before) == before


def test_interrupted_form_is_reconciled_before_return(db, tmp_path):
    class Interrupted(Source):
        def observe(self):
            raise KeyboardInterrupt
    authorize_delivery(db)
    result = deliver(db, Interrupted(tmp_path))
    assert result["status"] == "STOPPED" and result["reason"] == "KeyboardInterrupt"
    attempt, = ledger.attempt_history(db, **KEY)
    assert attempt["state"] == "failed" and attempt["stage"] == "materials"
