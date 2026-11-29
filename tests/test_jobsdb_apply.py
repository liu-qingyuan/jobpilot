import hashlib
import json
import re
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from jobpilot import approval, create_app, jobsdb_apply, jobsdb_apply_cli, ledger
from jobpilot.jobsdb_freeze import FrozenPages
from jobpilot.jobsdb_read import read_candidates


FIXTURES = Path(__file__).parent / "fixtures" / "jobsdb"
JOB_URL = "https://hk.jobsdb.com/job/910001"
SUCCESS_URL = f"{JOB_URL}/apply/success"
ATTEMPT = "synthetic-attempt"
RESUME = b"Synthetic resume for frozen application tests.\n"
RESUME_SHA = hashlib.sha256(RESUME).hexdigest()
ANSWERS = {"questionnaire.work_authorization": "Yes", "questionnaire.languages": ["英语", "粤语"]}
ACCOUNT = "test:synthetic-account"
PROFILE = "test:synthetic-profile"


def authorize(conn):
    return ledger.authorize_scope(
        conn, mode="active", expires_at=int(time.time()) + 3600, resume_id="sample-v1",
        rules={}, caps=dict(candidates=4, tokens=0, seconds=20, outbound=10),
    )


@pytest.fixture
def prepared(tmp_path):
    app = create_app(tmp_path)
    database = tmp_path / "jobpilot.sqlite3"
    snapshot = json.loads((FIXTURES / "apply/full/snapshot.json").read_text(encoding="utf-8"))
    resume = tmp_path / "synthetic-resume.txt"
    resume.write_bytes(RESUME)
    with closing(ledger.connect_writer(database)) as conn:
        conn.execute("UPDATE vacancy_alias SET platform_job_id = '910001' WHERE id = 'jobsdb-cedar'")
        conn.execute("""
            UPDATE resume SET sha256 = ?, artifact_ref = ?, confirmed_at = 1 WHERE id = 'sample-v1'
        """, (RESUME_SHA, str(resume)))
        conn.execute("""
            UPDATE channel_capability SET enabled = 1, acceptance_ref = 'test:frozen'
            WHERE channel = 'jobsdb' AND capability = 'apply_single'
        """)
        ledger.confirm_identity(conn, vacancy_id="cedar", identity_key="test:cedar",
                                identity_evidence="test:fictional-requisition")
        version = authorize(conn)
        list_url = "https://hk.jobsdb.com/jobs"
        result = read_candidates(
            FrozenPages({"list_url": list_url, "cards": [{"url": JOB_URL}], "details": {
                JOB_URL: {"html": f'<div data-automation="jobAdDetails">{snapshot["form"]["jdText"]}</div>'},
            }}),
            {"source": {"url": list_url}, "limits": {"candidates": 1, "seconds": 5, "modelTokens": 0}},
            now=lambda: 100, read_attempt_id="synthetic-read",
        )
        package = approval.build_package(conn, alias_id="jobsdb-cedar", version=version, read_result=result,
                                         job_url=JOB_URL, account_ref=ACCOUNT, profile_ref=PROFILE)
        ledger.open_attempt(conn, attempt_id=ATTEMPT, alias_id="jobsdb-cedar", version=version, frozen=package)
        yield conn, app, database, resume, package


def write_task(tmp_path, package, fixture="full", **changes):
    path = tmp_path / "task.json"
    canonical = json.dumps(ANSWERS, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    task = dict(schemaVersion=1, kind="JOBSDB_SINGLE_APPLY", attemptId=ATTEMPT, aliasId="jobsdb-cedar",
                jobUrl=JOB_URL, resumeId="sample-v1", resumeSha256=RESUME_SHA, answers=ANSWERS,
                answersSha256=hashlib.sha256(canonical).hexdigest(), jdSha256=package["jd_hash"],
                accountRef=ACCOUNT, profileRef=PROFILE, fixture=f"apply/{fixture}", resultPath="result.json")
    path.write_text(json.dumps({**task, **changes}), encoding="utf-8")
    return path


class CountingSource(jobsdb_apply.FrozenApplySource):
    def __init__(self, snapshot):
        super().__init__(snapshot)
        self.calls = []

    def upload(self, resume_bytes):
        self.calls.append("upload")
        assert resume_bytes == RESUME
        super().upload(resume_bytes)

    def submit(self):
        self.calls.append("submit")
        super().submit()


def run_case(prepared, tmp_path, fixture="full", **changes):
    conn, _, _, _, package = prepared
    task = jobsdb_apply.load_task(write_task(tmp_path, package, fixture, **changes))
    source = CountingSource.load(task["fixture"])
    return jobsdb_apply.run_single(conn, task, source, now=lambda: 123), source


def claims(conn):
    return [tuple(row) for row in conn.execute("SELECT stage, action, result FROM claim ORDER BY rowid")]


def receipts(conn):
    return {row["kind"]: (row["platform_ref"], json.loads(row["proof_json"]), row["observed_at"])
            for row in conn.execute("SELECT * FROM receipt ORDER BY id")}


def outbound(conn):
    return conn.execute("SELECT outbound FROM budget_usage").fetchone()[0]


def test_full_replay_claims_and_evidences_each_action(prepared, tmp_path):
    conn, app, _, _, _ = prepared
    result, source = run_case(prepared, tmp_path)
    assert result["status"] == "SUBMITTED"
    assert result["delivery_outcome"] == {
        "application_submitted": True, "attempt_disposition": "claimed",
    }
    assert source.calls == ["upload", "submit"]
    assert claims(conn) == [("FIRST", "upload", "EVIDENCED"), ("FINAL_SUBMIT", "apply", "EVIDENCED")]
    assert outbound(conn) == 2
    records = receipts(conn)
    assert set(records) == {"upload_ack", "application"}
    assert result["receipt_refs"] == {"upload_ack": "synthetic-new-document", "application": SUCCESS_URL}
    assert set(result["claim_ids"]) == {"upload", "apply"}
    assert set(result["claim_ids"].values()) == {row[0] for row in conn.execute("SELECT id FROM claim")}
    assert records["application"] == (SUCCESS_URL, {
        "channel": "jobsdb", "platform_job_id": "910001",
        "textSha256": hashlib.sha256("回放样本\nYour application has been submitted.\nThank you.".encode()).hexdigest(),
    }, 123)
    for path in ("/platforms/jobsdb", "/vacancies/jobsdb-cedar"):
        assert (
            "已上传（平台编号 synthetic-new-document）",
            f"申请已提交（确认页指纹 {records['application'][1]['textSha256'][:12]}）",
            "已送达",
        ) in apply_rows(app, path)
    published = (tmp_path / "result.json").read_bytes()
    assert json.loads(published) == result
    assert (tmp_path / "result.json.published").read_text() == hashlib.sha256(published).hexdigest()


def apply_rows(app, path):
    client = app.test_client()
    response = client.get(path)
    assert response.status_code == 200
    assert client.post(path).status_code == 405
    html = response.get_data(as_text=True)
    assert not re.search(r"<(?:form|input|button|iframe|base)\b", html, re.I)
    assert not re.search(r"\b(?:UNKNOWN|EVIDENCED|SUBMITTED|attachment)\b", html)
    blocks = re.findall(r'<dl class="jobsdb-evidence">(.*?)</dl>', html, re.S)
    return [tuple(re.search(r"<dt>简历</dt>\s*<dd>(.*?)</dd>\s*<dt>申请</dt>\s*<dd>(.*?)</dd>\s*<dt>送达</dt>\s*<dd>(.*?)</dd>", block).groups())
            for block in blocks]


def test_delivery_uses_upload_and_application_receipts(prepared, tmp_path):
    conn, app, _, _, _ = prepared
    result, source = run_case(prepared, tmp_path, "no_attachment")
    assert result["status"] == "SUBMITTED"
    assert source.calls == ["upload", "submit"]
    records = receipts(conn)
    assert set(records) == {"upload_ack", "application"}
    expected = (
        "已上传（平台编号 synthetic-new-document）",
        f"申请已提交（确认页指纹 {records['application'][1]['textSha256'][:12]}）",
        "已送达",
    )
    for path in ("/platforms/jobsdb", "/vacancies/jobsdb-cedar"):
        assert expected in apply_rows(app, path)

    conn.execute("UPDATE channel_capability SET enabled = 0 WHERE channel = 'jobsdb' AND capability = 'apply_single'")
    for path in ("/platforms/jobsdb", "/vacancies/jobsdb-cedar"):
        rows = apply_rows(app, path)
        assert ("写能力未启用", "写能力未启用", "已送达") in rows
        assert all(row[:2] == ("写能力未启用", "写能力未启用") for row in rows)


def test_direct_application_has_no_resume_delivery(prepared):
    conn, app, _, _, _ = prepared
    claim = ledger.claim_stage(conn, op_key="direct-apply", attempt_id=ATTEMPT, action="apply")
    ledger.record_receipt(conn, claim_id=claim["id"], kind="application", platform_ref=SUCCESS_URL,
                          proof={"channel": "jobsdb", "platform_job_id": "910001", "textSha256": "a" * 64},
                          observed_at=123)
    for path in ("/platforms/jobsdb", "/vacancies/jobsdb-cedar"):
        assert ("尚未上传", "申请已提交（确认页指纹 aaaaaaaaaaaa）", "未送达（本次未选简历）") in apply_rows(app, path)


@pytest.mark.parametrize("mismatch", ["attempt", "resume_id", "sha256"])
def test_delivery_requires_the_same_attempt_and_uploaded_resume(prepared, tmp_path, monkeypatch, mismatch):
    conn, app, _, _, package = prepared
    record_receipt = ledger.record_receipt

    def record(conn, **kwargs):
        if kwargs["kind"] == "upload_ack":
            if mismatch == "resume_id":
                kwargs["proof"]["resumeId"] = "other-document"
            elif mismatch == "sha256":
                kwargs["proof"]["resume_sha256"] = "b" * 64
        return record_receipt(conn, **kwargs)

    monkeypatch.setattr(ledger, "record_receipt", record)
    result, _ = run_case(prepared, tmp_path)
    assert result["status"] == "SUBMITTED"
    if mismatch == "attempt":
        ledger.open_attempt(conn, attempt_id="other-attempt", alias_id="jobsdb-cedar",
                            version=conn.execute("SELECT max(version) FROM scope_version").fetchone()[0],
                            frozen=package)
        with ledger._write_transaction(conn):
            conn.execute("PRAGMA defer_foreign_keys = ON")
            conn.execute("UPDATE claim SET attempt_id = 'other-attempt' WHERE action = 'upload'")
            conn.execute("UPDATE receipt SET attempt_id = 'other-attempt' WHERE kind = 'upload_ack'")
    for path in ("/platforms/jobsdb", "/vacancies/jobsdb-cedar"):
        rows = apply_rows(app, path)
        assert any(row[1].startswith("申请已提交（确认页指纹 ") and row[2].startswith("未送达") for row in rows)


@pytest.mark.parametrize(("fixture", "reason"), [
    ("jd_changed", "Live job description differs from approval"),
    ("unknown_question", "Unconfigured employer question: questionnaire.unconfigured"),
    ("already_applied", "ALREADY_APPLIED"),
])
def test_preflight_blocks_fixture_before_any_action(prepared, tmp_path, fixture, reason):
    conn, _, _, _, _ = prepared
    result, source = run_case(prepared, tmp_path, fixture)
    assert result["status"] == "STOPPED_BEFORE_EFFECT"
    assert result["reason"] == reason
    assert result["claim_ids"] == result["receipt_refs"] == {}
    assert claims(conn) == [] and receipts(conn) == {} and outbound(conn) == 0
    assert source.calls == []


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("accountRef", None, "CAPABILITY_UNVERIFIED: account identity is not observable"),
    ("url", "https://hk.jobsdb.com/job/910002/apply", "Application left the expected job"),
    ("ready", False, "Form not ready or session expired"),
    ("url", "https://hk.jobsdb.com/login", "Form not ready or session expired"),
    ("profileRef", "test:other-profile", "Observed account or profile differs from approval"),
])
def test_form_context_must_match_before_upload(prepared, tmp_path, field, value, reason):
    conn, _, _, _, package = prepared
    task = jobsdb_apply.load_task(write_task(tmp_path, package))
    snapshot = json.loads((FIXTURES / task["fixture"] / "snapshot.json").read_text())
    snapshot["form"][field] = value
    source = CountingSource(snapshot)
    result = jobsdb_apply.run_single(conn, task, source)
    assert (result["status"], result["reason"]) == ("STOPPED_BEFORE_EFFECT", reason)
    assert source.calls == [] and claims(conn) == [] and receipts(conn) == {} and outbound(conn) == 0


@pytest.mark.parametrize(("missing", "reason"), [
    (True, "Frozen resume file is missing"), (False, "Frozen resume SHA256 mismatch"),
])
def test_frozen_resume_must_match_before_upload(prepared, tmp_path, missing, reason):
    conn, _, _, resume, _ = prepared
    if missing:
        resume.unlink()
    else:
        resume.write_bytes(b"changed resume")
    result, source = run_case(prepared, tmp_path)
    assert (result["status"], result["reason"]) == ("STOPPED_BEFORE_EFFECT", reason)
    assert source.calls == [] and claims(conn) == [] and receipts(conn) == {} and outbound(conn) == 0


def test_questionnaire_change_after_selection_blocks_submit(prepared, tmp_path):
    conn, _, _, _, package = prepared
    task = jobsdb_apply.load_task(write_task(tmp_path, package))
    snapshot = json.loads((FIXTURES / task["fixture"] / "snapshot.json").read_text())
    snapshot["afterAnswers"]["questions"]["questionnaire.languages"]["options"].append("Japanese")
    source = CountingSource(snapshot)
    result = jobsdb_apply.run_single(conn, task, source)
    assert (result["status"], result["reason"]) == (
        "STOPPED_BEFORE_EFFECT", "Questionnaire changed after selecting answers",
    )
    assert source.calls == ["upload"]
    assert claims(conn) == [("FIRST", "upload", "UNKNOWN")]
    assert receipts(conn) == {} and outbound(conn) == 1


def test_disabled_submit_button_blocks_before_final_claim(prepared, tmp_path):
    conn, _, _, _, package = prepared
    task = jobsdb_apply.load_task(write_task(tmp_path, package))
    snapshot = json.loads((FIXTURES / task["fixture"] / "snapshot.json").read_text())
    snapshot["review"]["submitEnabled"] = False
    source = CountingSource(snapshot)
    result = jobsdb_apply.run_single(conn, task, source)
    assert (result["status"], result["reason"]) == ("STOPPED_BEFORE_EFFECT", "Form not ready or session expired")
    assert source.calls == ["upload"]
    assert claims(conn) == [("FIRST", "upload", "UNKNOWN")]
    assert receipts(conn) == {} and outbound(conn) == 1


def test_same_job_without_success_text_leaves_final_claim_unknown(prepared, tmp_path):
    conn, _, _, _, package = prepared
    task = jobsdb_apply.load_task(write_task(tmp_path, package))
    snapshot = json.loads((FIXTURES / task["fixture"] / "snapshot.json").read_text())
    snapshot["success"]["bodyText"] = "Error: your application has not been submitted."
    source = CountingSource(snapshot)
    result = jobsdb_apply.run_single(conn, task, source)
    assert (result["status"], result["reason"]) == ("UNKNOWN", "Application success text was not observed")
    assert source.calls == ["upload", "submit"]
    assert claims(conn) == [("FIRST", "upload", "EVIDENCED"), ("FINAL_SUBMIT", "apply", "UNKNOWN")]
    assert set(receipts(conn)) == {"upload_ack"} and outbound(conn) == 2


@pytest.mark.parametrize("failure", ["no_new", "two_new", "filename_id", "unchecked", "duplicate_filename", "review_id"])
def test_upload_requires_unique_new_and_selected_approved_resume(prepared, tmp_path, failure):
    conn, _, _, resume, package = prepared
    task = jobsdb_apply.load_task(write_task(tmp_path, package))
    snapshot = json.loads((FIXTURES / task["fixture"] / "snapshot.json").read_text())
    radios = snapshot["afterUpload"]["documents"]
    review = snapshot["review"]
    if failure == "no_new":
        radios.pop()
    elif failure == "two_new":
        radios.append({**radios[-1], "value": "synthetic-extra-document"})
    elif failure == "filename_id":
        radios[-1]["value"] = resume.name
        review["selectedDocumentIds"] = [resume.name]
    elif failure == "unchecked":
        radios[-1]["checked"] = False
    elif failure == "duplicate_filename":
        review["resumeFilenames"].append(resume.name)
    elif failure == "review_id":
        review["selectedDocumentIds"] = ["synthetic-previous-document"]

    source = CountingSource(snapshot)
    result = jobsdb_apply.run_single(conn, task, source)
    assert result["status"] == "UNKNOWN"
    assert claims(conn) == [("FIRST", "upload", "UNKNOWN")]
    assert receipts(conn) == {} and outbound(conn) == 1
    with pytest.raises(ledger.MissingPriorStage):
        ledger.claim_stage(conn, op_key="direct-submit", attempt_id=ATTEMPT, action="apply")
    assert source.calls == ["upload"]
    assert claims(conn) == [("FIRST", "upload", "UNKNOWN")] and outbound(conn) == 1


def test_answers_hash_mismatch_blocks_with_zero_actions(prepared, tmp_path):
    conn, _, _, _, _ = prepared
    result, source = run_case(prepared, tmp_path, answersSha256="a" * 64)
    assert (result["status"], result["reason"]) == ("STOPPED_BEFORE_EFFECT", "Frozen answers SHA256 mismatch")
    assert source.calls == [] and claims(conn) == [] and receipts(conn) == {} and outbound(conn) == 0


def test_page_shows_unclaimed_and_unconfirmed_as_separate_states(prepared, tmp_path):
    conn, app, _, _, _ = prepared
    paths = ("/platforms/jobsdb", "/vacancies/jobsdb-cedar")
    for path in paths:
        assert ("尚未上传", "尚未申请", "未送达") in apply_rows(app, path)
    result, _ = run_case(prepared, tmp_path, "wrong_job_success")
    assert result["status"] == "UNKNOWN" and "application" not in receipts(conn)
    for path in paths:
        assert ("已上传（平台编号 synthetic-new-document）", "结果未明，不要重试", "未送达") in apply_rows(app, path)


@pytest.mark.parametrize(("changes", "message"), [
    ({"schemaVersion": True}, "schemaVersion"),
    ({"extra": "value"}, "Invalid task fields"),
    ({"jobUrl": "//hk.jobsdb.com/job/910001"}, "HTTPS JobsDB"),
    ({"resumeSha256": "wrong"}, "SHA-256"),
    ({"answers": {"mixed": ["Yes", "Yes"]}}, "unique exact labels"),
    ({"fixture": "apply/../full"}, "apply/<sample>"),
    ({"resultPath": "../result.json"}, "task directory"),
    ({"resultPath": "task.json"}, "separate regular file"),
])
def test_task_contract_rejects_invalid_fields(prepared, tmp_path, changes, message):
    *_, package = prepared
    with pytest.raises(jobsdb_apply.ApplyError, match=message):
        jobsdb_apply.load_task(write_task(tmp_path, package, **changes))


def test_task_file_and_publication_paths_must_be_regular(prepared, tmp_path):
    *_, package = prepared
    path = write_task(tmp_path, package)
    symlink = tmp_path / "symlink.json"
    symlink.symlink_to(path)
    for not_regular in (symlink, tmp_path, tmp_path / "missing"):
        with pytest.raises(jobsdb_apply.ApplyError, match="regular file"):
            jobsdb_apply.load_task(not_regular)
    marker = tmp_path / "result.json.published"
    marker.symlink_to(tmp_path / "other")
    with pytest.raises(jobsdb_apply.ApplyError, match="regular file"):
        jobsdb_apply.load_task(path)
    marker.unlink()
    path.write_bytes(b" " * (2 * 1024 * 1024 + 1))
    with pytest.raises(jobsdb_apply.ApplyError, match="exceeds 2 MiB"):
        jobsdb_apply.load_task(path)
    path.write_text('{"answers":{"name":"a","name":"b"}}')
    with pytest.raises(jobsdb_apply.ApplyError, match="Duplicate task field: name"):
        jobsdb_apply.load_task(path)


def run_cli(path, data_dir):
    return subprocess.run(
        [sys.executable, "-B", "-m", "jobpilot.jobsdb_apply_cli", str(path), "--data-dir", str(data_dir)],
        capture_output=True, text=True, timeout=10,
    )


@pytest.mark.parametrize(("fixture", "status", "code"), [
    ("full", "SUBMITTED", 0), ("jd_changed", "STOPPED_BEFORE_EFFECT", 2), ("wrong_job_success", "UNKNOWN", 2),
])
def test_cli_status_exit_codes(prepared, tmp_path, fixture, status, code):
    conn, _, _, _, package = prepared
    path = write_task(tmp_path, package, fixture)
    completed = run_cli(path, tmp_path)
    result_path = tmp_path / "result.json"
    assert completed.returncode == code and completed.stderr == ""
    assert json.loads(result_path.read_text())["status"] == status
    if code == 0:
        completed = run_cli(path, tmp_path)
        assert completed.returncode == 0 and completed.stderr == ""
        result = json.loads(result_path.read_text())
        assert result["status"] == "SKIPPED"
        assert result["delivery_outcome"] == {
            "application_submitted": True, "attempt_disposition": "duplicate",
        }
        assert len(claims(conn)) == outbound(conn) == 2


def test_cli_publishes_error_and_prints_only_exception_first_line(prepared, tmp_path, monkeypatch, capsys):
    conn, _, _, _, package = prepared
    path = write_task(tmp_path, package)

    def fail_before_upload(_source):
        raise RuntimeError("synthetic source failure\nprivate detail")

    monkeypatch.setattr(jobsdb_apply.FrozenApplySource, "requirements", fail_before_upload)
    assert jobsdb_apply_cli.main([str(path), "--data-dir", str(tmp_path)]) == 2
    assert capsys.readouterr().err == "FAILED: RuntimeError: synthetic source failure\n"
    assert json.loads((tmp_path / "result.json").read_text())["status"] == "ERROR"
    assert claims(conn) == [] and receipts(conn) == {} and outbound(conn) == 0


def test_cli_invalid_task_reports_exception(prepared, tmp_path):
    *_, package = prepared
    path = write_task(tmp_path, package, extra="unexpected")
    completed = run_cli(path, tmp_path)
    assert completed.returncode == 2
    assert completed.stderr.startswith("FAILED: ApplyError: Invalid task fields")
    assert len(completed.stderr.splitlines()) == 1
    assert not (tmp_path / "result.json").exists()
