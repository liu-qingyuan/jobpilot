import json
import shlex
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from patchright.sync_api import TimeoutError as PatchrightTimeout

from apply_worker import FILE, JOB, KEY, URL, Source, authorize_delivery, deliver, write_ai_config
from jobpilot import jobsdb_apply_cli as cli, ledger, storage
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
    ("document", "STOPPED", "failed", "submit", "材料已交接、申请未提交"),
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
        assert "再次执行会开新 attempt" in detail["retry"]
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


def test_reconcile_detail_marker_confirms_delivery_without_jd_or_history(db, tmp_path, offline_dom):
    from jobpilot.jobsdb_delivery import JobsDBSource

    db.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 1)", (JOB, SHA))
    db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'upload', NULL, 2)", (JOB,))
    before = snapshot(db, ("claim", "authorization", "attempt"))

    class NoDescription(InlinePage):
        def locator(self, selector):
            control = self.dom.locator(selector)
            if selector == '[data-automation="jobAdDetails"]':
                return Mock(wraps=control, wait_for=Mock(side_effect=PatchrightTimeout("JD is absent")))
            return control

    page = NoDescription(offline_dom, {URL: "<p>You applied on 3 Dec 2026</p>"})
    source = JobsDBSource(JOB, tmp_path)
    source.page = page

    result = deliver(db, source)

    assert result["status"] == "SUBMITTED"
    assert result["attempt"]["state"] == "delivered"
    assert result["attempt"]["detail"]["observed"]["platform"] == {"applied": True, "url": URL}
    assert page.visited == [URL]
    assert snapshot(db, before) == before


@pytest.mark.parametrize("case,failure", [
    pytest.param("unrecognized", "未发现可识别的申请日期、空列表或带日期的岗位条目", id="unrecognized"),
    pytest.param("ambiguous", "申请历史条目无法定位到单一岗位", id="ambiguous"),
])
def test_unrecognized_history_records_retry_and_page_diagnostics(
        db, tmp_path, offline_dom, monkeypatch, capsys, case, failure):
    from jobpilot.jobsdb_delivery import JobsDBSource

    db.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 1)", (JOB, SHA))
    db.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'upload', NULL, 2)", (JOB,))
    before = snapshot(db, ("claim", "authorization", "attempt"))
    history = "https://hk.jobsdb.com/my-activity/applied-jobs"
    account = '<span data-automation="account name">Account</span>'
    title = "Jobsdb - Applied jobs"
    intro = "Applied jobs " + "记录" * 270
    row = (f'<article><a href="{URL}">Position</a><a href="/job/666">Another position</a>'
           '<p>Applied on Jobsdb 3 Dec 2026</p></article>' if case == "ambiguous" else "")
    page = InlinePage(offline_dom, {
        URL: account + '<p data-automation="jobAdDetails">Description</p>',
        history: (f'<title>{title}</title>{account}<main><p hidden>Hidden diagnostic</p><p>{intro}</p>'
                  f'{row}</main>'),
    })
    locator_type = type(offline_dom.locator("body"))
    wait_for = locator_type.wait_for
    monkeypatch.setattr(locator_type, "wait_for",
                        lambda locator, *, state, timeout=None: wait_for(locator, state=state, timeout=100))
    source = JobsDBSource(JOB, tmp_path)
    source.page = page

    result = deliver(db, source)

    assert result["status"] == "STOPPED"
    attempt = result["attempt"]
    assert (attempt["state"], attempt["stage"]) == ("failed", "reconcile")
    assert attempt["reason"] == result["reason"]
    detail = attempt["detail"]
    assert detail["observed"]["application_history"] == {
        "url": history, "title": title, "visible_text": ("Account " + intro)[:500], "reason": failure,
    }
    command = shlex.split(detail["retry_reconcile"])
    assert command[1:] == [
        "-m", "jobpilot.jobsdb_apply_cli", "--data-dir", str(tmp_path.resolve()),
        "--job", JOB, "--reconcile-only", str(attempt["id"]),
    ]
    assert json.loads((Path(detail["evidence_path"]) / "result.json").read_text()) == detail
    assert page.visited == [URL, history] + ([history] if case == "unrecognized" else [])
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


@pytest.mark.parametrize("case,applied,material", [
    ("detail", True, None), ("history", True, None), ("page2", True, None), ("filename", False, True),
    ("ref", False, True), ("absent", False, False), ("empty", False, False),
    ("captcha", None, None), ("unknown-row", None, None),
    pytest.param("history-date", True, None, id="date-only-history-row"),
    pytest.param("history-date-absent", False, False, id="date-only-history-excludes-recommendations"),
    pytest.param("history-date-empty", False, False, id="empty-history-with-dated-recommendations"),
    pytest.param("history-date-ambiguous", None, None, id="date-only-history-row-has-two-ids"),
    pytest.param("history-date-invalid", None, None, id="date-only-history-row-has-unparseable-id"),
])
def test_read_platform_records_uses_only_expected_pages(offline_dom, case, applied, material):
    from jobpilot.jobsdb_apply import DeliveryStopped, read_platform_records
    from jobpilot.jobsdb_documents import RESUME_URL
    from test_jobsdb_documents import FIRST, item, library

    history = "https://hk.jobsdb.com/my-activity/applied-jobs"
    account = '<span data-automation="account name">Account</span>'
    def record(job):
        return f'<li><a href="{URL.rsplit("/", 1)[0]}/{job}">Position</a><p>Applied on Jobsdb 30 Nov 2026</p></li>'
    html = {URL: account + '<p data-automation="jobAdDetails">Description</p>',
            history: account + record("666") + f'<a href="{URL}">Recommended job</a>',
            RESUME_URL: library(item(FIRST, "Example.pdf", "Added today"), 1)}
    if case == "detail":
        html[URL] += "<p>You applied on 30 Nov 2026</p>"
    elif case == "history":
        html[history] += record(JOB)
    elif case == "page2":
        html[history] += f'<a rel="next" href="{history}?page=2">Next</a>'
        html[history + "?page=2"] = account + record(JOB)
    elif case == "empty":
        html[history] = account + "<p>No applied jobs</p>"
    elif case == "captcha":
        html[history] = "<h1>Just a moment...</h1>"
    elif case == "unknown-row":
        html[history] = account + f"<p>Applied on Jobsdb 30 Nov 2026</p><aside><a href='{URL}'>Recommended</a></aside>"
    elif case.startswith("history-date"):
        other = URL.rsplit("/", 1)[0] + "/666"
        recommended = f'<ul><li><a href="{URL}">Recommended</a><p>2 Dec 2026</p></li></ul>'
        links = f'<a href="{URL}">Position</a>'
        if case == "history-date-absent":
            links = f'<a href="{other}">Other position</a>'
        elif case == "history-date-ambiguous":
            links += f'<a href="{other}">Another position</a>'
        elif case == "history-date-invalid":
            links = '<a href="https://hk.jobsdb.com/job/unrecognized">Position</a>'
        records = f'<ul><li>{links}<p>2 Dec 2026</p></li></ul>'
        if case == "history-date-empty":
            records = f'<p>No applied jobs</p>{recommended}'
        elif case == "history-date-absent":
            records += f'<section><h2>Recommended jobs</h2>{recommended}</section>'
        html[history] = (account + '<title>Jobsdb - Applied jobs</title><main>' + records
                         + f'<aside>{recommended}</aside></main>')

    page = InlinePage(offline_dom, html)
    if case in {"history-date-ambiguous", "history-date-invalid"}:
        with pytest.raises(DeliveryStopped, match="^申请历史条目无法定位到单一岗位$"):
            read_platform_records(page, JOB, FILE, None)
    elif applied is None:
        with pytest.raises(DeliveryStopped):
            read_platform_records(page, JOB, FILE, None)
    else:
        try:
            result = read_platform_records(page, JOB, "Example.pdf" if case == "filename" else FILE,
                                           FIRST if case == "ref" else None)
        except DeliveryStopped as exc:
            pytest.fail(f"应能从申请历史确定状态，实际停因：{exc}", pytrace=False)
        assert result["applied"] is applied and result.get("material") is material
    visited = page.visited
    assert visited[0] == URL and (RESUME_URL in visited) == (applied is False)
    if case == "page2":
        assert visited == [URL, history, history + "?page=2"]
    elif case in {"absent", "empty", "history-date-absent", "history-date-empty"}:
        assert visited == [URL, history, RESUME_URL]


@pytest.mark.parametrize("history_rounds,applied", [
    pytest.param(("target",), True, id="account-before-marker"),
    pytest.param(("missing", "target"), True, id="retry-recovers"),
    pytest.param(("missing", "missing"), None, id="authenticated-without-markers"),
    pytest.param(("anonymous", "anonymous"), None, id="anonymous-shell"),
])
def test_read_platform_records_waits_for_history_hydration(history_rounds, applied):
    from jobpilot.jobsdb_apply import DeliveryStopped, read_platform_records

    history = "https://hk.jobsdb.com/my-activity/applied-jobs"
    account_selector = '[data-automation="account name"]:visible'
    events = []
    rounds = iter(history_rounds)
    state = None
    account_visible = False
    markers_visible = False
    page = Mock()
    page.content.return_value = "<main></main>"
    html = Mock()
    html.evaluate.return_value = ["Jobsdb - Applied jobs", "Applied jobs"]
    detail, account, detail_applied, markers, empty, dates, list_items, links = (Mock() for _ in range(8))
    dated_rows = list_items.filter.return_value.filter.return_value
    dated_rows.all.return_value = []

    def css_locator(selector):
        if selector.startswith(':is(main,'):
            return list_items
        return {account_selector: account, '[data-automation="jobAdDetails"]': detail,
                'a[href*="/job/"]:visible': links, 'html': html}[selector]

    page.locator.side_effect = css_locator

    def navigate(url, **kwargs):
        nonlocal state, account_visible, markers_visible
        assert url in (URL, history), url
        page.url = url
        events.append(url)
        state = next(rounds) if url == history else None
        account_visible = markers_visible = False
        return SimpleNamespace(status=200, headers={})

    def text_locator(pattern):
        for text, locator in (("You applied on 30 Nov 2026", detail_applied),
                              ("Applied on Jobsdb 30 Nov 2026", markers), ("No applied jobs", empty),
                              ("2 Dec 2026", dates)):
            if pattern.fullmatch(text):
                return locator
        pytest.fail(f"unexpected text locator {pattern}")

    def wait_for_account(**kwargs):
        nonlocal account_visible
        assert kwargs == dict(state="visible", timeout=30000)
        events.append("account")
        if state == "anonymous":
            raise PatchrightTimeout("account not visible")
        account_visible = True

    def wait_for_markers(**kwargs):
        nonlocal markers_visible
        assert account_visible
        assert kwargs == dict(state="visible", timeout=30000)
        events.append("markers")
        if state != "target":
            raise PatchrightTimeout("neither history marker visible")
        markers_visible = True

    page.goto.side_effect = navigate
    page.get_by_text.side_effect = text_locator
    detail_applied.filter.return_value.count.return_value = 0
    account.first.wait_for.side_effect = wait_for_account
    account.count.side_effect = lambda: int(account_visible)
    visible_markers = markers.filter.return_value
    ready = visible_markers.or_.return_value.or_.return_value
    ready.first.wait_for.side_effect = wait_for_markers
    ready.count.side_effect = lambda: int(markers_visible)
    empty.filter.return_value.count.return_value = 0
    record = Mock()
    record.locator.return_value.locator.return_value.evaluate_all.return_value = [URL]
    visible_markers.all.return_value = [record]

    if applied:
        assert read_platform_records(page, JOB, FILE, None) == dict(applied=True, url=history)
    else:
        with pytest.raises(DeliveryStopped, match="^申请历史结构未识别$"):
            read_platform_records(page, JOB, FILE, None)
    expected = [URL]
    for outcome in history_rounds:
        expected += [history, "account"]
        if outcome != "anonymous":
            expected += ["markers"]
    assert events == expected


def test_interrupted_form_is_reconciled_before_return(db, tmp_path):
    class Interrupted(Source):
        def observe(self):
            raise KeyboardInterrupt
    authorize_delivery(db)
    result = deliver(db, Interrupted(tmp_path))
    assert result["status"] == "STOPPED" and result["reason"] == "KeyboardInterrupt"
    attempt, = ledger.attempt_history(db, **KEY)
    assert attempt["state"] == "failed" and attempt["stage"] == "materials"
