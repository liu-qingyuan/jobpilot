import hashlib
import json
import re
import time
from contextlib import closing
from pathlib import Path

import pytest

from jobpilot import approval, create_app, ledger
from jobpilot.jobsdb_freeze import FrozenPages
from jobpilot.jobsdb_read import load_task


FIXTURES = Path(__file__).parent / "fixtures" / "jobsdb"
JOB_URL = "https://hk.jobsdb.com/job/910001"
LIST_URL = "https://hk.jobsdb.com/jobs?where=Hong+Kong"
RESUME_SHA = hashlib.sha256(b"synthetic resume").hexdigest()


@pytest.fixture
def database(tmp_path):
    app = create_app(tmp_path)
    with closing(ledger.connect_writer(tmp_path / "jobpilot.sqlite3")) as conn:
        conn.execute("UPDATE vacancy_alias SET platform_job_id = '910001' WHERE id = 'jobsdb-cedar'")
        conn.execute("""
            UPDATE resume SET sha256 = ?, artifact_ref = 'test:synthetic-resume', confirmed_at = 1
            WHERE id = 'sample-v1'
        """, (RESUME_SHA,))
        version = ledger.authorize_scope(
            conn, mode="active", expires_at=int(time.time()) + 3600, resume_id="sample-v1",
            rules={}, caps={"candidates": 4, "seconds": 20, "tokens": 0, "outbound": 0},
        )
        yield conn, version, app


def read_task(tmp_path, candidates=1, seconds=10):
    path = tmp_path / "task.json"
    path.write_text(json.dumps({
        "schemaVersion": 1, "kind": "CANDIDATE_READ",
        "source": {"channel": "JOBSDB", "url": LIST_URL},
        "limits": {"candidates": candidates, "seconds": seconds, "modelTokens": 0},
        "resultPath": "result.json",
    }), encoding="utf-8")
    return load_task(path)


def confirm_cedar(conn):
    ledger.confirm_identity(conn, vacancy_id="cedar", identity_key="synthetic:requisition-1",
                            identity_evidence="招聘编号（合成）")


def build(conn, version, result, *, job_url=JOB_URL):
    return approval.build_package(
        conn, alias_id="jobsdb-cedar", version=version, read_result=result, job_url=job_url,
        account_ref="test:synthetic-account", profile_ref="test:synthetic-profile",
    )


def test_package_opens_a_ledger_attempt(database, tmp_path):
    conn, version, _ = database
    confirm_cedar(conn)
    result = approval.read_with_budget(conn, version=version, page_source=FrozenPages.load(FIXTURES / "list_page.json"),
                                       task=read_task(tmp_path), now=lambda: 100)
    package = build(conn, version, result)
    attempt = ledger.open_attempt(conn, attempt_id="test-attempt", alias_id="jobsdb-cedar",
                                  version=version, frozen=package)
    assert attempt["id"] == "test-attempt"
    assert json.loads(attempt["frozen_json"]) == package
    assert package["platform_job_id"] == "910001"
    assert package["channel"] == "jobsdb"
    assert package["resume_id"] == "sample-v1"
    assert package["resume_sha256"] == RESUME_SHA
    assert package["jd_hash"] == hashlib.sha256(result["jobs"][0]["description"].strip().encode("utf-8")).hexdigest()
    assert package["read_evidence"] == {
        "source_url": LIST_URL, "read_attempt_id": result.read_attempt_id,
        "cursor": result["cursor"], "start_cursor": None, "read_at": 100,
        "description_complete": True, "remaining_seconds": 10,
    }
    assert package["bounded_limits"] == {"candidates": 1, "seconds": 10, "modelTokens": 0}
    entries = conn.execute("SELECT body_json FROM event WHERE kind = 'jobsdb_approval_package'").fetchall()
    assert [json.loads(entry["body_json"])["package"] for entry in entries] == [package]


def test_unresolved_identity_cannot_persist_an_approval_package(database, tmp_path):
    conn, version, _ = database
    result = approval.read_with_budget(conn, version=version, page_source=FrozenPages.load(FIXTURES / "list_page.json"),
                                       task=read_task(tmp_path), now=lambda: 100)
    with pytest.raises(ledger.UnresolvedIdentity) as error:
        build(conn, version, result)
    assert str(error.value) == "待确认身份（jobsdb-cedar）"
    assert conn.execute("SELECT count(*) FROM event WHERE kind = 'jobsdb_approval_package'").fetchone()[0] == 0


def test_package_requires_matching_target_and_complete_jd(database, tmp_path):
    conn, version, _ = database
    confirm_cedar(conn)
    pages = FrozenPages.load(FIXTURES / "list_page.json")
    result = approval.read_with_budget(conn, version=version, page_source=pages, task=read_task(tmp_path, candidates=2),
                                       now=lambda: 100)
    other_url = "https://hk.jobsdb.com/job/910002"
    with pytest.raises(ledger.LedgerError, match="岗位链接与 JobsDB 别名身份不一致"):
        build(conn, version, result, job_url=other_url)
    conn.execute("UPDATE vacancy_alias SET platform_job_id = '910002' WHERE id = 'jobsdb-cedar'")
    with pytest.raises(ledger.LedgerError, match="岗位说明不完整"):
        build(conn, version, result, job_url=other_url)
    assert conn.execute("SELECT count(*) FROM event WHERE kind = 'jobsdb_approval_package'").fetchone()[0] == 0


def test_packaging_is_idempotent_and_does_not_claim_or_open_an_attempt(database, tmp_path):
    conn, version, _ = database
    confirm_cedar(conn)
    result = approval.read_with_budget(conn, version=version, page_source=FrozenPages.load(FIXTURES / "list_page.json"),
                                       task=read_task(tmp_path), now=lambda: 100)
    assert build(conn, version, result) == build(conn, version, result)
    assert conn.execute("SELECT count(*) FROM event WHERE kind = 'jobsdb_approval_package'").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM attempt").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM claim").fetchone()[0] == 0


def usage(conn):
    return tuple(conn.execute("SELECT candidates, seconds, tokens, outbound FROM budget_usage").fetchone())


class CountingPages(FrozenPages):
    def __init__(self, snapshot, calls):
        super().__init__(snapshot)
        self.calls = calls

    @property
    def list_url(self):
        self.calls.append("list")
        return self._list_url

    @list_url.setter
    def list_url(self, url):
        self._list_url = url

    def detail(self, url):
        self.calls.append(url)
        return super().detail(url)


def test_read_predebits_requested_candidate_and_second_limits(database, tmp_path):
    conn, version, _ = database
    before = usage(conn)
    calls = []

    class CheckingPages(CountingPages):
        def detail(self, url):
            assert usage(conn) == (2, 7, 0, 0)
            return super().detail(url)

    pages = CheckingPages({"list_url": LIST_URL, "cards": [{"url": JOB_URL}], "details": {
        JOB_URL: {"html": FrozenPages.load(FIXTURES / "list_page.json").detail(JOB_URL)},
    }}, calls)
    result = approval.read_with_budget(conn, version=version, page_source=pages,
                                       task=read_task(tmp_path, candidates=2, seconds=7), now=lambda: 100)
    assert [job["url"] for job in result["jobs"]] == [JOB_URL]
    assert calls == ["list", JOB_URL]
    assert tuple(after - start for start, after in zip(before, usage(conn), strict=True)) == (2, 7, 0, 0)
    event = conn.execute("SELECT body_json FROM event WHERE kind = 'budget_reserved'").fetchone()
    assert json.loads(event["body_json"]) == {"candidates": 2, "seconds": 7, "tokens": 0, "outbound": 0}


@pytest.mark.parametrize(("candidates", "seconds"), [(5, 7), (2, 21)])
def test_insufficient_budget_never_touches_page_source(database, tmp_path, candidates, seconds):
    conn, version, _ = database
    calls = []
    pages = CountingPages({"list_url": LIST_URL}, calls)
    with pytest.raises(ledger.BudgetExhausted) as error:
        approval.read_with_budget(conn, version=version, page_source=pages,
                                  task=read_task(tmp_path, candidates, seconds), now=lambda: 100)
    assert str(error.value) == f"Insufficient budget for scope version {version}"
    assert len(calls) == 0
    assert usage(conn) == (0, 0, 0, 0)
    assert conn.execute("SELECT count(*) FROM event").fetchone()[0] == 0


def test_resume_rechecks_latest_scope_and_reserved_budget(database, tmp_path):
    conn, version, _ = database
    task = read_task(tmp_path)
    first = approval.read_with_budget(conn, version=version, page_source=FrozenPages.load(FIXTURES / "login_wall.json"),
                                      task=task, now=lambda: 100)
    assert set(first) == {"userActionRequired"}
    assert usage(conn) == (1, 10, 0, 0)
    newest = ledger.authorize_scope(
        conn, mode="active", expires_at=int(time.time()) + 3600, resume_id="sample-v1",
        rules={}, caps={"candidates": 4, "seconds": 20, "tokens": 0, "outbound": 0},
    )
    calls = []
    pages = CountingPages(json.loads((FIXTURES / "list_page.json").read_text(encoding="utf-8")), calls)
    with pytest.raises(ledger.ScopeUnavailable):
        approval.read_with_budget(conn, version=version, page_source=pages, task=task, previous=first, now=lambda: 101)
    assert len(calls) == 0
    assert usage(conn) == (1, 10, 0, 0)

    pages = FrozenPages.load(FIXTURES / "list_page.json")
    resumed = approval.read_with_budget(conn, version=newest, page_source=pages, task=task, previous=first,
                                        now=lambda: 102)
    assert resumed.read_attempt_id == first.read_attempt_id
    assert [job["url"] for job in resumed["jobs"]] == [JOB_URL]
    assert usage(conn) == (2, 20, 0, 0)

    calls = []
    pages = CountingPages({"list_url": LIST_URL}, calls)
    with pytest.raises(ledger.BudgetExhausted):
        approval.read_with_budget(conn, version=newest, page_source=pages, task=task, previous=resumed,
                                  now=lambda: 103)
    assert len(calls) == 0
    assert usage(conn) == (2, 20, 0, 0)


@pytest.mark.parametrize("path", ["/platforms/jobsdb", "/vacancies/jobsdb-cedar"])
def test_jobsdb_pages_project_read_package_budget_and_capability(database, tmp_path, path):
    conn, version, app = database
    client = app.test_client()

    def blocks():
        response = client.get(path)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert not re.search(r"<(?:form|input|button|iframe|base)\b", html)
        return re.findall(r'<dl class="jobsdb-evidence">(.*?)</dl>', html, flags=re.S)

    empty = blocks()
    assert empty
    assert all("暂无读取证据" in block and "<dd>未就绪</dd>" in block and "写能力未启用" in block for block in empty)
    assert client.post(path).status_code == 405

    confirm_cedar(conn)
    result = approval.read_with_budget(conn, version=version, page_source=FrozenPages.load(FIXTURES / "list_page.json"),
                                       task=read_task(tmp_path, candidates=2, seconds=7), now=lambda: 100)
    observed, = [block for block in blocks() if result.read_attempt_id in block]
    assert "读取证据" in observed and f"来源 {LIST_URL}" in observed and f"轮次 {result.read_attempt_id}" in observed
    assert "岗位说明完整 · 本次读取剩余 7 秒" in observed
    assert "剩余预算 2 个候选槽 · 13 秒" in observed
    assert "<dt>核准包状态</dt>" in observed and "<dd>未就绪</dd>" in observed
    assert "写能力未启用" in observed

    build(conn, version, result)
    prepared, = [block for block in blocks() if result.read_attempt_id in block]
    assert "<dd>已就绪</dd>" in prepared
    assert "写能力未启用" in prepared

    conn.execute("""
        UPDATE channel_capability SET enabled = 1, acceptance_ref = 'test:synthetic'
        WHERE channel = 'jobsdb' AND capability = 'apply_single'
    """)
    enabled, = [block for block in blocks() if result.read_attempt_id in block]
    assert "写能力已启用" in enabled

    newer = FrozenPages({"list_url": LIST_URL, "cards": [{"url": JOB_URL}], "details": {
        JOB_URL: {"html": "<title>缺少岗位描述（合成）</title>"},
    }})
    newer_result = approval.read_with_budget(conn, version=version, page_source=newer,
                                             task=read_task(tmp_path, candidates=2, seconds=7), now=lambda: 101)
    incomplete, = [block for block in blocks() if newer_result.read_attempt_id in block]
    assert "岗位说明不完整" in incomplete
    assert "<dd>未就绪</dd>" in incomplete
