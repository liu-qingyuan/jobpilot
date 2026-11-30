import json
import os
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from apply_worker import ANSWERS, FILE, JOB, KEY, URL, Source, deliver
from jobpilot import ledger, storage
from jobpilot.jobsdb_apply import run_delivery

WORKER = Path(__file__).with_name("apply_worker.py")
ENV = dict(os.environ, PYTHONPATH=str(WORKER.parents[1]))


@pytest.fixture
def db(tmp_path):
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as conn:
        for action in ("apply", "upload"):
            ledger.set_authorization(conn, platform="jobsdb", action=action,
                                     max_outbound=5, expires_at=4102444800)
        yield conn


def usage(db):
    return dict(db.execute("SELECT action, used_outbound FROM authorization WHERE platform='jobsdb'"))


def worker(directory, mode):
    return subprocess.run([sys.executable, str(WORKER), str(directory), mode],
                          capture_output=True, env=ENV, text=True, timeout=10)


def test_delivery_projects_two_receipts(tmp_path, db):
    source = Source(tmp_path)
    result = deliver(db, source)
    assert result["status"] == "SUBMITTED"
    assert set(result["claims"]) == {"upload", "apply"}
    assert result["evidence"]["upload"]["platform_ref"] == "doc1"
    assert result["evidence"]["apply"]["platform_ref"] == URL + "/apply"
    assert source.actions() == ["upload", "apply"]
    assert usage(db) == {"upload": 1, "apply": 1}
    status = ledger.status(db, **KEY)
    assert status["resume"] == "已上传（平台编号 doc1）"
    assert status["application"] == f"已提交（平台凭据 {URL}/apply）"
    assert status["delivery"] == "已送达"


@pytest.mark.parametrize("mode,code,actions,expected", [
    ("before-click", 81, [], "STOPPED"),
    ("after-click", 82, ["upload"], "STOPPED"),
    ("after-evidence", 83, ["upload", "apply"], "SKIPPED"),
])
def test_process_restart(tmp_path, db, mode, code, actions, expected):
    assert worker(tmp_path, mode).returncode == code
    claims = list(map(tuple, db.execute("SELECT * FROM claim")))
    assert len(claims) == (2 if expected == "SKIPPED" else 1)
    before = ledger.status(db, **KEY, include_claims=True)
    assert set(before["evidence"]) == ({"upload", "apply"} if expected == "SKIPPED" else set())
    for restarted in (False, True):
        if restarted:
            proc = worker(tmp_path, "reopen")
            assert proc.returncode == int(expected == "STOPPED"), proc.stderr
            assert json.loads(proc.stdout)["status"] == expected
            assert not db.execute("SELECT 1 FROM delivery_attempt WHERE state='running'").fetchone()
        assert usage(db) == {"upload": 1, "apply": int(expected == "SKIPPED")}
        assert Source(tmp_path).actions() == actions
        assert list(map(tuple, db.execute("SELECT * FROM claim"))) == claims


@pytest.mark.parametrize("change", ["简历字节", "JD 文本", "问卷选值"])
@pytest.mark.parametrize("step", ["upload", "apply"])
def test_material_changed_after_claim(tmp_path, db, change, step):
    def claimed():
        return step in ledger.status(db, **KEY, include_claims=True)["claims"]

    class Changed(Source):
        def observe(self):
            facts = super().observe()
            if claimed():
                if change == "JD 文本":
                    return replace(facts, jd="changed")
                if change == "问卷选值":
                    return replace(facts, selected_answers={"测试问题": "乙"})
            return facts

    def read():
        return b"changed" if claimed() and change == "简历字节" else b"sample"

    source = Changed(tmp_path)
    result = deliver(db, source, resume_bytes=read)
    assert result["status"] == "STOPPED" and change in result["reason"]
    assert step in result["claims"] and step not in result["evidence"]
    counts = {"upload": 1, "apply": int(step == "apply")}
    assert usage(db) == counts
    assert deliver(db, source)["status"] == "STOPPED"
    assert usage(db) == counts
    assert source.actions() == ([] if step == "upload" else ["upload"])


def test_unknown_upload_blocks_apply(tmp_path, db):
    assert worker(tmp_path, "after-click").returncode == 82
    digest = db.execute("SELECT material_sha256 FROM attempt").fetchone()[0]
    with pytest.raises(ledger.MissingUploadEvidence):
        ledger.claim_step(db, **KEY, step="apply", material_sha256=digest)
    assert deliver(db, Source(tmp_path))["status"] == "STOPPED"
    assert usage(db) == {"upload": 1, "apply": 0}
    assert Source(tmp_path).actions() == ["upload"]


@pytest.mark.parametrize("changed", [True, False])
def test_resume_after_confirmed_upload(tmp_path, db, changed):
    ledger.set_authorization(db, platform="jobsdb", action="apply", max_outbound=0, expires_at=4102444800)
    source = Source(tmp_path)
    assert deliver(db, source)["status"] == "STOPPED"
    ledger.set_authorization(db, platform="jobsdb", action="apply", max_outbound=1, expires_at=4102444800)
    result = deliver(db, Source(tmp_path), resume_bytes=b"different" if changed else b"sample")
    assert result["status"] == ("STOPPED" if changed else "SUBMITTED")
    assert source.actions() == (["upload"] if changed else ["upload", "apply"])
    assert usage(db) == {"upload": 1, "apply": int(not changed)}


@pytest.mark.parametrize("override", [dict(login_wall=True), dict(captcha=True),
                                      dict(already_applied=True), dict(url=URL + "0")])
def test_blocked_observation(tmp_path, db, override):
    class Blocked(Source):
        def observe(self):
            return replace(super().observe(), **override)

    source = Blocked(tmp_path)
    result = deliver(db, source)
    assert result["status"] == "STOPPED" and result["claims"] == []
    assert source.actions() == [] and sum(usage(db).values()) == 0


def test_cli_loses_process_lock(tmp_path, db):
    with subprocess.Popen([sys.executable, str(WORKER), str(tmp_path), "hold"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, env=ENV, text=True) as holder:
        try:
            assert holder.stdout.readline().strip() == "locked"
            proc = subprocess.run([sys.executable, "-m", "jobpilot.jobsdb_apply_cli", "--job", JOB,
                                   "--data-dir", str(tmp_path), "--resume", FILE, "--answers", "unused"],
                                  capture_output=True, text=True, timeout=10)
            assert proc.returncode == 2
            assert json.loads(proc.stdout)["reason"] == "已有进程在投递"
        finally:
            holder.communicate("\n", timeout=10)
    assert usage(db) == {"upload": 0, "apply": 0}
    assert not ledger.status(db, **KEY, include_claims=True)["claims"]
    assert Source(tmp_path).actions() == []


def test_final_document_switch_blocks_submit(tmp_path, db):
    class Switched(Source):
        def observe(self):
            if "apply" in ledger.status(db, **KEY, include_claims=True)["claims"]:
                self.selected = "older"
            return super().observe()

    source = Switched(tmp_path)
    result = deliver(db, source)
    assert result["status"] == "STOPPED" and "复核页" in result["reason"]
    assert "apply" in result["claims"] and "apply" not in result["evidence"]
    assert source.actions() == ["upload"]


@pytest.mark.parametrize("mode,expected", [("before-click", "UNKNOWN"), ("after-evidence", "SKIPPED")])
def test_reopen_when_source_unavailable(tmp_path, db, mode, expected):
    assert worker(tmp_path, mode).returncode in (81, 83)
    original = usage(db)
    result = deliver(db, object())
    assert result["status"] == expected and original == usage(db)


def test_reject_other_platform_authorization(tmp_path, db):
    for step in ("upload", "apply"):
        ledger.set_authorization(db, platform="boss", action=step, max_outbound=1, expires_at=4102444800)
    source = Source(tmp_path)
    result = run_delivery(db, platform="boss", platform_job_id=JOB, filename=FILE,
                          answers=ANSWERS, source=source, resume_bytes=b"sample")
    assert result["status"] == "STOPPED" and source.reads == 0
    assert not source.actions() and not result["claims"]
    assert db.execute("SELECT sum(used_outbound) FROM authorization").fetchone()[0] == 0


def test_review_only_stops_before_apply_claim(tmp_path, db):
    source = Source(tmp_path)
    source.allow_submit = False
    result = deliver(db, source)
    assert result["status"] == "STOPPED"
    assert result["evidence"]["upload"]["platform_ref"] == "doc1"
    assert result["claims"] == ["upload"]
    assert usage(db) == {"upload": 1, "apply": 0}
    assert source.actions() == ["upload"]


@pytest.mark.parametrize("change_after", ["claim", "upload"])
def test_changed_question_meaning_blocks_progress(tmp_path, db, change_after):
    class Changed(Source):
        def observe(self):
            facts = super().observe()
            changed = self.actions() if change_after == "upload" else usage(db)["upload"]
            label = "需要签证担保？" if changed else "已有工作许可？"
            return replace(facts, question_schema={"测试问题": dict(label=label, type="radio", options=["甲", "乙"])})

    source = Changed(tmp_path)
    result = deliver(db, source)
    assert result["claims"] == ["upload"] and not result["evidence"]
    assert source.actions() == (["upload"] if change_after == "upload" else [])


LIBRARY_ID = "12345678-1234-4321-8765-123456789abc"


class LibrarySource(Source):
    def observe(self):
        return replace(super().observe(), options=[{"name": FILE, "value": LIBRARY_ID}])


def test_library_document_submits_once(tmp_path, db):
    source = LibrarySource(tmp_path)
    result = deliver(db, source, existing_document=LIBRARY_ID)
    assert result["status"] == "SUBMITTED"
    assert result["evidence"]["upload"] == {
        "platform_ref": LIBRARY_ID, "filename": FILE, "source": "platform_library"}
    assert result["review"]["review_source"] == "review_radio"
    assert result["evidence"]["apply"] == result["submit"]["judge_submit"]
    assert deliver(db, source, existing_document=LIBRARY_ID)["status"] == "SKIPPED"
    assert usage(db) == {"upload": 1, "apply": 1}
    assert source.actions() == ["apply"]


def test_absent_library_document_never_claims_or_uploads(tmp_path, db):
    source = LibrarySource(tmp_path)
    result = deliver(db, source, existing_document="00000000-1111-2222-3333-444444444444")
    assert result["status"] == "STOPPED" and result["claims"] == []
    assert usage(db) == {"upload": 0, "apply": 0} and source.actions() == []


@pytest.mark.parametrize("occurrences", [0, 2])
def test_library_document_ambiguous_review_reconciles(tmp_path, db, occurrences):
    class Ambiguous(LibrarySource):
        def review(self, filename):
            return replace(super().review(filename), filename_count=occurrences)

    source = Ambiguous(tmp_path)
    result = deliver(db, source, existing_document=LIBRARY_ID)
    assert result["status"] == "STOPPED" and result["claims"] == ["upload"]
    assert not result["evidence"] and source.actions() == []


def test_library_document_already_evidenced_by_another_job_reaches_claim(tmp_path, db):
    source = LibrarySource(tmp_path)
    first = deliver(db, source, existing_document=LIBRARY_ID)
    assert first["status"] == "SUBMITTED"

    class OtherJob(LibrarySource):
        def observe(self):
            return replace(super().observe(), url=URL + "0")

        def success_page(self):
            return URL + "0/apply", "Application submitted"

    other_dir = tmp_path / "other-job"
    other_dir.mkdir()
    other = OtherJob(other_dir)
    result = run_delivery(db, platform="jobsdb", platform_job_id=JOB + "0", filename=FILE, resume_bytes=b"sample",
                          answers=ANSWERS, source=other, existing_document=LIBRARY_ID)
    assert result["status"] == "SUBMITTED" and set(result["claims"]) == {"upload", "apply"}
    assert result["evidence"]["upload"] == first["evidence"]["upload"]
    assert usage(db) == {"upload": 2, "apply": 2} and other.actions() == ["apply"]


@pytest.mark.parametrize("options", [[], [{"name": "renamed.pdf", "value": LIBRARY_ID}]])
def test_resume_library_delivery_rechecks_current_options(tmp_path, db, options):
    source = LibrarySource(tmp_path)
    source.allow_submit = False
    assert deliver(db, source, existing_document=LIBRARY_ID)["claims"] == ["upload"]

    class ChangedLibrary(LibrarySource):
        def observe(self):
            return replace(super().observe(), options=options)

    source = ChangedLibrary(tmp_path)
    result = deliver(db, source, existing_document=LIBRARY_ID)
    assert result["status"] == "STOPPED" and result["claims"] == ["upload"]
    assert source.selected == "" and source.actions() == []
    assert usage(db) == {"upload": 1, "apply": 0}
