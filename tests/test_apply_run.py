import errno
import json
import os
import shlex
import subprocess
import sys
from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
from zipfile import ZipFile

import pytest

from apply_worker import (
    ANSWERS, FILE, JOB, KEY, URL, FakeAI, Source, deliver, save_gate_job, stop_before_apply_claim, write_ai_config,
)
from jobpilot import jobsdb_apply, jobsdb_apply_cli as cli, ledger, storage
from jobpilot.ai_provider import CodexExitError, CodexNotFound, CodexTimeout, NotLoggedIn, ResponseWithoutText
from jobpilot.facts import GROUPS, save_fact
from jobpilot.jobsdb_apply import delivery_state, run_delivery, run_lock

WORKER = Path(__file__).with_name("apply_worker.py")
ENV = dict(os.environ, PYTHONPATH=str(WORKER.parents[1]))


@pytest.fixture
def db(tmp_path):
    write_ai_config(tmp_path)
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
    source = Source(tmp_path)
    with stop_before_apply_claim():
        initial = deliver(db, source)
    assert initial["status"] == "STOPPED" and initial["evidence"]["upload"]["platform_ref"] == "doc1"

    ledger.set_authorization(db, platform="jobsdb", action="upload", max_outbound=1, expires_at=4102444800)
    ledger.set_authorization(db, platform="jobsdb", action="apply", max_outbound=0, expires_at=4102444800)
    claims_before = list(db.execute("SELECT * FROM claim"))
    usage_before = usage(db)
    blocked = deliver(db, Source(tmp_path))
    assert blocked["status"] == "STOPPED" and blocked["reason"].startswith("apply 授权不可用")
    assert (list(db.execute("SELECT * FROM claim")), usage(db), source.actions()) == (
        claims_before, usage_before, ["upload"])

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


@pytest.mark.parametrize("state", ["delivered", "failed"])
@pytest.mark.parametrize("with_gate", [True, False], ids=["with-gate", "legacy"])
def test_interrupted_attempt_recovers_gate_summary(tmp_path, db, monkeypatch, state, with_gate):
    def interrupt(*args, **kwargs):
        raise SystemExit(83)

    source = Source(tmp_path)
    delivery_stop = stop_before_apply_claim() if state == "failed" else nullcontext()
    note = "无法核实工作权利"
    provider = FakeAI(score=91, gaps=["缺口"], evidence=["完整证据"], advice=["保留建议"], escalation=note)
    with run_lock(tmp_path), monkeypatch.context() as patch, delivery_stop:
        patch.setattr(ledger, "finish_attempt", interrupt)
        with pytest.raises(SystemExit, match="83"):
            deliver(db, source, ai_provider=provider)

    before = ledger.status(db, **KEY)
    attempt = before["latest_attempt"]
    assert attempt["state"] == "running"
    assert ("apply" in before["evidence"]) == (state == "delivered")
    gate_path = tmp_path / "evidence" / str(attempt["id"]) / "gate.json"
    gate = json.loads(gate_path.read_text())
    expected_summary = {key: gate[key] for key in ("threshold", "score", "constraints", "advice",
                                                   "escalation", "jd_truncated", "resume_truncated")}
    expected_summary["escalation_note"] = note
    if not with_gate:
        gate_path.unlink()

    with run_lock(tmp_path):
        recovered = delivery_state(db, **KEY)["latest_attempt"]

    assert (recovered["id"], recovered["state"]) == (attempt["id"], state)
    assert recovered["detail"].get("gate") == (expected_summary if with_gate else None)
    if state == "delivered":
        assert recovered["detail"]["source"] == "apply_evidence"
    else:
        assert recovered["stage"] == "reconcile"


def test_reject_other_platform_authorization(tmp_path, db):
    for step in ("upload", "apply"):
        ledger.set_authorization(db, platform="boss", action=step, max_outbound=1, expires_at=4102444800)
    source = Source(tmp_path)
    result = run_delivery(db, platform="boss", platform_job_id=JOB, filename=FILE,
                          answers=ANSWERS, source=source, resume_bytes=b"sample")
    assert result["status"] == "STOPPED" and source.reads == 0
    assert not source.actions() and not result["claims"]
    assert db.execute("SELECT sum(used_outbound) FROM authorization").fetchone()[0] == 0


@pytest.mark.parametrize("action", ["upload", "apply"])
@pytest.mark.parametrize("unavailable", ["exhausted", "missing", "expired"])
def test_unavailable_authorization_stops_first_delivery_without_claims_or_usage(tmp_path, db, action, unavailable):
    source = Source(tmp_path)
    if unavailable == "missing":
        db.execute("DELETE FROM authorization WHERE platform='jobsdb' AND action=?", (action,))
    else:
        ledger.set_authorization(db, platform="jobsdb", action=action,
                                 max_outbound=0 if unavailable == "exhausted" else 5,
                                 expires_at=0 if unavailable == "expired" else 4102444800)
    claims_before = list(db.execute("SELECT * FROM claim"))
    usage_before = usage(db)
    result = deliver(db, source)

    assert result["status"] == "STOPPED"
    assert (len(list(db.execute("SELECT * FROM claim"))), usage(db), source.actions()) == (
        len(claims_before), usage_before, [])
    assert result["reason"] == f"{action} 授权不可用（未配置、已用尽或已过期）"
    assert result["attempt"]["reason"].startswith(result["reason"])
    assert result["attempt"]["stage"] == "materials"
    assert result["claims"] == []


def test_apply_authorization_rechecked_after_gate_before_upload(tmp_path, db):
    class RevokedApplyAuthorization(FakeAI):
        def complete(self, messages):
            ledger.set_authorization(db, platform="jobsdb", action="apply", max_outbound=0, expires_at=4102444800)
            return super().complete(messages)

    source = Source(tmp_path)
    result = deliver(db, source, ai_provider=RevokedApplyAuthorization())

    assert result["status"] == "STOPPED" and result["reason"].startswith("apply 授权不可用")
    assert result["claims"] == source.actions() == []
    assert usage(db) == {"upload": 0, "apply": 0}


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
    save_gate_job(db, number=JOB + "0")
    other = OtherJob(other_dir)
    result = run_delivery(db, platform="jobsdb", platform_job_id=JOB + "0", filename=FILE, resume_bytes=b"sample",
                          answers=ANSWERS, source=other, existing_document=LIBRARY_ID, ai_provider=FakeAI())
    assert result["status"] == "SUBMITTED" and set(result["claims"]) == {"upload", "apply"}
    assert result["evidence"]["upload"] == first["evidence"]["upload"]
    assert usage(db) == {"upload": 2, "apply": 2} and other.actions() == ["apply"]


@pytest.mark.parametrize("options", [[], [{"name": "renamed.pdf", "value": LIBRARY_ID}]])
def test_resume_library_delivery_rechecks_current_options(tmp_path, db, options):
    with stop_before_apply_claim():
        assert deliver(db, LibrarySource(tmp_path), existing_document=LIBRARY_ID)["claims"] == ["upload"]

    class ChangedLibrary(LibrarySource):
        def observe(self):
            return replace(super().observe(), options=options)

    source = ChangedLibrary(tmp_path)
    result = deliver(db, source, existing_document=LIBRARY_ID)
    assert result["status"] == "STOPPED" and result["claims"] == ["upload"]
    assert source.selected == "" and source.actions() == []
    assert usage(db) == {"upload": 1, "apply": 0}


def test_gate_passes_at_configured_threshold_and_persists_assessment(tmp_path, db):
    source = Source(tmp_path)
    write_ai_config(tmp_path, threshold=92)
    save_gate_job(db)
    for group, title in GROUPS.items():
        value = f"{title}的原文"
        save_fact(db, group=group, original_label=None, label="自订名称", value=value)
    provider = FakeAI(score=92, evidence=["完整证据"], advice=["明确展示经验"])

    result = deliver(db, source, ai_provider=provider)

    assert result["status"] == "SUBMITTED"
    assert source.actions() == ["upload", "apply"]
    assert len(provider.messages) == 1
    payload = json.loads(provider.messages[0][-1]["content"])
    assert payload["job"] == {"title": "测试岗位", "company": "测试公司"}
    assert payload["jd"] == "合成 JD"
    assert payload["resume_text"] == "sample" and payload["resume_truncated"] is False
    assert "公共简历事实优先" in provider.messages[0][0]["content"]
    assert payload["facts"] == [
        dict(key=group, title=title, rows=[dict(label="自订名称", value=f"{title}的原文")])
        for group, title in GROUPS.items()
    ]
    attempt = ledger.status(db, **KEY)["latest_attempt"]
    review = json.loads((tmp_path / "evidence" / str(attempt["id"]) / "gate.json").read_text())
    assert review["score"] == 92 and review["evidence"] == ["完整证据"]
    assert attempt["detail"]["gate"]["score"] == 92
    assert attempt["detail"]["gate"]["advice"] == ["明确展示经验"]


@pytest.mark.parametrize("inject_provider", [True, False], ids=["injected", "codex"])
@pytest.mark.parametrize("score,status", [(69, "STOPPED"), (70, "SUBMITTED")])
def test_gate_uses_70_when_threshold_is_omitted(tmp_path, db, monkeypatch, inject_provider, score, status):
    (tmp_path / "ai.json").write_text(json.dumps(dict(provider="codex", model="test-model")))
    source = Source(tmp_path)
    provider = FakeAI(score=score)
    if not inject_provider:
        monkeypatch.setattr(jobsdb_apply.CodexProvider, "complete", lambda self, messages: provider.complete(messages))

    result = deliver(db, source, ai_provider=provider if inject_provider else None)

    assert result["attempt"]["detail"]["gate"].get("threshold") == 70, result["reason"]
    assert len(provider.messages) == 1
    assert result["status"] == status
    if score < 70:
        assert result["reason"] == "门控未通过：69 分，低于阈值 70"
        assert result["claims"] == [] and source.reconciles == 0 and source.actions() == []


@pytest.mark.parametrize("note", [None, "无法核实工作权利"], ids=["without-note", "with-note"])
@pytest.mark.parametrize("case,score,constraints,reason", [
    ("hard-constraint", 99, [dict(name="叉车执照", status="unsatisfied", evidence="尚未取得")],
     "门控未通过：未满足 叉车执照"),
    ("below-threshold", 89, [], "门控未通过：89 分，低于阈值 90"),
], ids=["hard-constraint", "below-threshold"])
def test_gate_rejection_finishes_without_claim_charge_or_reconcile(
    tmp_path, db, case, score, constraints, reason, note,
):
    class ReconciliationWouldChangeOutcome(Source):
        def reconcile(self, filename, platform_ref):
            self.action("reconcile")
            if case == "below-threshold":
                raise RuntimeError("对账离线")
            return dict(applied=True, url=URL)

    source = ReconciliationWouldChangeOutcome(tmp_path)
    write_ai_config(tmp_path, threshold=90)
    save_gate_job(db)
    provider = FakeAI(score=score, constraints=constraints, gaps=["欠缺岗位所需经历"], advice=["补上经验证明"],
                      escalation=note)

    result = deliver(db, source, ai_provider=provider)

    stored = ledger.status(db, **KEY)["latest_attempt"]
    claims = db.execute("SELECT count(*) FROM claim").fetchone()[0]
    used = usage(db)
    assert claims == 0 and result["claims"] == [] and result["evidence"] == {}
    assert used == {"upload": 0, "apply": 0}
    assert (result["status"], stored["state"], stored["stage"]) == ("STOPPED", "failed", "materials")
    assert stored["reason"] == result["reason"] == reason
    assert result["attempt"]["reason"] == stored["reason"] and result["attempt"]["id"] == stored["id"]
    assert source.job_reads == source.reads == source.reconciles == 0 and source.actions() == []
    gate = stored["detail"]["gate"]
    assert gate == json.loads((tmp_path / "evidence" / str(stored["id"]) / "gate.json").read_text())
    assert gate["constraints"] == constraints and gate["advice"] == ["补上经验证明"]
    assert gate["gaps"] == ["欠缺岗位所需经历"] and gate["score"] == score and gate.get("escalation_note") == note
    print(f"{case}: claim_count={claims}, used_outbound={used}, "
          f"status={result['status']}, state={stored['state']}, stage={stored['stage']}, "
          f"reason={stored['reason']}, source_reads={source.reads}, source_actions={source.actions()}")


def assert_gate_stopped(tmp_path, db, source, result, prefix):
    assert result["status"] == "STOPPED" and result["claims"] == []
    assert db.execute("SELECT count(*) FROM claim").fetchone()[0] == 0
    assert usage(db) == {"upload": 0, "apply": 0}
    stored, = ledger.attempt_history(db, **KEY)
    assert (stored["state"], stored["stage"]) == ("failed", "materials")
    assert stored["reason"].startswith(prefix) and result["reason"] == stored["reason"]
    assert source.job_reads == source.reads == source.reconciles == 0 and source.actions() == []
    gate = stored["detail"]["gate"]
    assert gate == json.loads((tmp_path / "evidence" / str(stored["id"]) / "gate.json").read_text())
    return gate


def test_gate_stops_at_25_without_explicit_qualification_requirements(tmp_path, db):
    (tmp_path / "ai.json").write_text(json.dumps(dict(provider="codex", model="test-model")))
    save_gate_job(db, jd="Calibrate marine radar and troubleshoot navigation equipment.")
    source = Source(tmp_path)
    provider = FakeAI(score=25, gaps=["缺少雷达校准和导航设备维修经历"])

    result = deliver(db, source, ai_provider=provider)

    gate = assert_gate_stopped(tmp_path, db, source, result, "门控未通过：25 分，低于阈值 70")
    assert gate["score"] == 25 and gate["threshold"] == 70
    assert gate["constraints"] == [] and gate["escalation"] is None


@pytest.mark.parametrize("score", [65, 86], ids=["at-threshold", "above-threshold"])
def test_gate_submits_qualified_score_with_escalation_note(tmp_path, db, score):
    jd = "Bachelor's degree and right to work in Hong Kong required."

    class ReviewedJob(Source):
        def observe(self):
            return replace(super().observe(), jd=jd)

    source = ReviewedJob(tmp_path)
    write_ai_config(tmp_path, threshold=65)
    save_gate_job(db, jd=jd)
    note = "无法核实 JD 要求的香港工作权利"
    constraints = [dict(name="学位", status="satisfied", evidence="持有 JD 要求的 Bachelor's degree")]
    provider = FakeAI(score=score, constraints=constraints, escalation=note, advice=["补充工作权利资料"])

    result = deliver(db, source, ai_provider=provider)

    assert result["status"] == "SUBMITTED", result["reason"]
    assert source.actions() == ["upload", "apply"]
    assert set(result["evidence"]) == {"upload", "apply"}
    stored = ledger.status(db, **KEY)["latest_attempt"]
    gate = stored["detail"]["gate"]
    assert gate["constraints"] == constraints and gate["escalation_note"] == note
    review = json.loads((tmp_path / "evidence" / str(stored["id"]) / "gate.json").read_text())
    assert review["escalation"] == note


def test_gate_extracts_docx_body_from_document_xml(tmp_path, db):
    resume = tmp_path / "sample.docx"
    with ZipFile(resume, "w") as archive:
        archive.writestr("[Content_Types].xml", """\
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Override PartName="/word/document.xml"
            ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>""")
        archive.writestr("_rels/.rels", """\
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Target="word/document.xml"
                Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>
</Relationships>""")
        archive.writestr("word/document.xml", """<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>三年</w:t></w:r><w:r><w:t>项目经验</w:t></w:r></w:p>
    <w:tbl><w:tr><w:tc><w:p><w:r><w:t>负责数据迁移</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
  </w:body>
</w:document>""")
    save_gate_job(db)
    provider = FakeAI(score=50)

    result = run_delivery(db, **KEY, filename=resume.name, resume_bytes=resume.read_bytes,
                          source=Source(tmp_path), answers={}, ai_provider=provider)

    assert result["reason"].startswith("门控未通过：50 分")
    payload = json.loads(provider.messages[0][-1]["content"])
    assert payload["resume_text"] == "三年项目经验\n负责数据迁移"
    assert "resume_text" not in result["attempt"]["detail"]["gate"]


@pytest.mark.parametrize("suffix", [".txt", ".MD"])
def test_gate_extracts_utf8_plain_text_resume(tmp_path, db, suffix):
    resume = tmp_path / ("sample" + suffix)
    body = "# 工作经历\n负责数据迁移"
    resume.write_text(body, encoding="utf-8-sig")
    save_gate_job(db)
    provider = FakeAI(score=50)

    result = run_delivery(db, **KEY, filename=resume.name, resume_bytes=resume.read_bytes,
                          source=Source(tmp_path), answers={}, ai_provider=provider)

    assert result["reason"].startswith("门控未通过：50 分")
    payload = json.loads(provider.messages[0][-1]["content"])
    assert payload["resume_text"] == body


@pytest.mark.parametrize("filename,content,diagnostic", [
    ("sample.pdf", b"%PDF-1.7", "PDF 简历正文无法抽取"),
    ("broken.docx", b"not a ZIP archive", "DOCX 简历正文无法抽取"),
    ("broken.txt", b"\xff", "TXT/MD 简历正文无法抽取"),
], ids=["pdf", "corrupt-docx", "invalid-utf8"])
def test_gate_is_unavailable_when_resume_body_is_unreadable(tmp_path, db, filename, content, diagnostic):
    source = Source(tmp_path)
    provider = FakeAI(score=20, constraints=[dict(name="经验", status="unsatisfied", evidence="事实未记录")])

    result = run_delivery(db, **KEY, filename=filename, resume_bytes=content,
                          source=source, answers={}, ai_provider=provider)

    prefix = "简历正文无法读取，无法核验经历类硬约束"
    gate = assert_gate_stopped(tmp_path, db, source, result, "门控不可用：" + prefix)
    assert diagnostic in gate["reason"] and "escalation" not in gate and "escalation_note" not in gate
    assert provider.messages == [] and "score" not in gate and "constraints" not in gate


@pytest.mark.parametrize("response,diagnostic", [
    ('{"score": 100, "constraints": [', "模型回复不是有效的 JSON"),
    (json.dumps(dict(score=100, constraints=[dict(name="经验", status="unknown", evidence="未知")],
                     gaps=[], evidence=[], advice=[], escalation=None)), "硬约束缺少有效名称、状态或证据"),
], ids=["invalid-json", "invalid-constraint"])
def test_gate_is_unavailable_after_one_retry_of_invalid_model_output(tmp_path, db, response, diagnostic):
    source = Source(tmp_path)
    save_gate_job(db)
    provider = FakeAI()
    provider.response = response

    result = deliver(db, source, ai_provider=provider)

    gate = assert_gate_stopped(tmp_path, db, source, result, "门控不可用：")
    assert len(provider.messages) == 2
    assert "重试一次" in gate["reason"] and diagnostic in gate["reason"]
    assert "escalation" not in gate and "escalation_note" not in gate
    assert "score" not in gate and provider.response not in json.dumps(gate)


@pytest.mark.parametrize("error", [
    NotLoggedIn("请运行 codex login"),
    CodexNotFound("PATH 中找不到 Codex CLI"),
    CodexTimeout("Codex CLI 超时"),
    CodexExitError("补全", 1, ""),
    ResponseWithoutText("Codex 未返回文本"),
], ids=lambda error: type(error).__name__)
def test_gate_provider_error_stops_without_browser_or_reconcile(tmp_path, db, error):
    class OfflineAI:
        def complete(self, messages):
            raise error

    source = Source(tmp_path)
    save_gate_job(db)

    result = deliver(db, source, ai_provider=OfflineAI())

    gate = assert_gate_stopped(tmp_path, db, source, result, "门控不可用：")
    assert str(error) in gate["reason"]


def test_gate_provider_constructor_oserror_never_reconciles(tmp_path, db, monkeypatch):
    class AlreadyApplied(Source):
        def reconcile(self, filename, platform_ref):
            self.reconciles += 1
            return dict(applied=True, url=URL)

    def unavailable(directory, *, default_threshold):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(jobsdb_apply, "CodexProvider", unavailable)
    source = AlreadyApplied(tmp_path)

    result = deliver(db, source, ai_provider=None)

    gate = assert_gate_stopped(tmp_path, db, source, result, "门控不可用：")
    assert "No space left on device" in gate["reason"]


def test_gate_keyboard_interrupt_propagates_without_reconciling(tmp_path, db):
    class InterruptedAI:
        def complete(self, messages):
            raise KeyboardInterrupt

    source = Source(tmp_path)

    with pytest.raises(KeyboardInterrupt):
        deliver(db, source, ai_provider=InterruptedAI())

    assert source.reconciles == 0
    assert usage(db) == {"upload": 0, "apply": 0}


@pytest.mark.parametrize("prior_upload", [False, True], ids=["no-claims", "prior-upload-claim"])
def test_reconcile_only_cannot_deliver_interrupted_gate_without_claims(tmp_path, db, monkeypatch, capsys, prior_upload):
    class InterruptedAI:
        def complete(self, messages):
            raise KeyboardInterrupt

    class AlreadyApplied(Source):
        def reconcile(self, filename, platform_ref):
            self.reconciles += 1
            return dict(applied=True, url=URL)

    save_gate_job(db)
    older = []
    if prior_upload:
        with run_lock(tmp_path), stop_before_apply_claim():
            assert deliver(db, Source(tmp_path))["status"] == "STOPPED"
        older = ledger.attempt_history(db, **KEY)

    source = AlreadyApplied(tmp_path)
    actions_before = source.actions()
    monkeypatch.setattr(cli, "JobsDBSource", lambda *a, **kw: source)
    with run_lock(tmp_path), pytest.raises(KeyboardInterrupt):
        deliver(db, source, ai_provider=InterruptedAI())
    interrupted = ledger.status(db, **KEY)
    assert interrupted["claims"] == (["upload"] if prior_upload else [])
    assert interrupted["latest_attempt"]["state"] == "running"

    with run_lock(tmp_path):
        recovered = delivery_state(db, **KEY)["latest_attempt"]

    code = cli.main(["--data-dir", str(tmp_path), "--job", JOB, "--reconcile-only", str(recovered["id"])])
    result = json.loads(capsys.readouterr().out)
    history = ledger.attempt_history(db, **KEY)
    latest, original, *earlier_attempts = history
    assert [latest["state"], original["state"]] == ["failed", "failed"]
    assert earlier_attempts == older
    assert code == 1 and result["status"] == "STOPPED"
    assert latest["stage"] == original["stage"] == "materials"
    assert "未取得任何动作权" in latest["reason"]
    assert "retry_reconcile" not in original["detail"]
    detail = latest["detail"]
    assert detail["observed"]["trigger"] == "仅对账"
    assert detail["observed"]["reconcile_attempt_reason"] == original["reason"]
    assert detail["observed"]["reconcile_attempt_evidence_path"] == original["detail"]["evidence_path"]
    assert json.loads((Path(detail["evidence_path"]) / "result.json").read_text()) == detail
    assert original == recovered
    assert ledger.status(db, **KEY)["claims"] == interrupted["claims"]
    assert source.job_reads == source.reads == source.reconciles == 0
    assert source.actions() == actions_before


@pytest.mark.parametrize("legacy", [False, True], ids=["tracked-claims", "legacy-claims"])
def test_reconcile_only_can_deliver_failed_attempt_with_claims(tmp_path, db, monkeypatch, capsys, legacy):
    class LostResponse(Source):
        def success_page(self):
            raise ConnectionError("提交回执丢失")

        def reconcile(self, filename, platform_ref):
            raise ConnectionError("暂时无法读取平台记录")

    with run_lock(tmp_path):
        failed = deliver(db, LostResponse(tmp_path))
    if legacy:
        db.execute("UPDATE delivery_attempt SET detail_json=json_remove(detail_json, '$.reconcile_claims')")
    original, = ledger.attempt_history(db, **KEY)
    assert failed["status"] == "UNKNOWN"
    assert (original["state"], original["stage"]) == ("failed", "reconcile")
    assert set(failed["claims"]) == {"upload", "apply"} and "apply" not in failed["evidence"]

    for action in ("upload", "apply"):
        ledger.set_authorization(db, platform="jobsdb", action=action, max_outbound=1, expires_at=4102444800)
    usage_before = usage(db)
    source = Source(tmp_path)
    monkeypatch.setattr(cli, "JobsDBSource", lambda *a, **kw: source)
    assert cli.main(shlex.split(original["detail"]["retry_reconcile"])[3:]) == 0
    result = json.loads(capsys.readouterr().out)
    latest, prior = ledger.attempt_history(db, **KEY)
    assert result["status"] == "SUBMITTED" and latest["state"] == "delivered"
    assert prior == original
    assert result["claims"] == failed["claims"] and result["evidence"] == failed["evidence"]
    assert usage(db) == usage_before == {"upload": 1, "apply": 1}
    assert source.reconciles == 1 and source.job_reads == source.reads == 0
    assert source.actions() == ["upload", "apply"]


@pytest.mark.parametrize("contents,reason", [(None, "缺少 ai.json"), ("[", "ai.json 须为有效的 JSON")],
                         ids=["missing", "malformed"])
def test_gate_missing_or_invalid_ai_config_stops_before_source_use(tmp_path, db, contents, reason):
    if contents is None:
        (tmp_path / "ai.json").unlink()
    else:
        (tmp_path / "ai.json").write_text(contents)
    source = Source(tmp_path)

    result = deliver(db, source, ai_provider=None)

    gate = assert_gate_stopped(tmp_path, db, source, result, "门控不可用：")
    assert reason in gate["reason"]


@pytest.mark.parametrize("changed_at", [1, 2], ids=["first-observation", "after-answer"])
def test_gate_stops_if_observed_jd_differs_from_reviewed_jd(tmp_path, db, changed_at):
    class ChangedJD(Source):
        def observe(self):
            facts = super().observe()
            return replace(facts, jd="新的 JD") if self.reads >= changed_at else facts

        def reconcile(self, filename, platform_ref):
            pytest.fail("JD 已变更，不应进入只读对账")

    source = ChangedJD(tmp_path)
    save_gate_job(db)
    result = deliver(db, source, ai_provider=FakeAI())

    assert (result["status"], result["attempt"]["state"], result["attempt"]["stage"]) == (
        "STOPPED", "failed", "materials")
    assert result["reason"].startswith("门控不可用：受评 JD 与当前 JD 不一致")
    assert source.reads == changed_at and source.actions() == [] and result["claims"] == []
    assert usage(db) == {"upload": 0, "apply": 0}
    assert result["attempt"]["detail"]["gate"]["score"] == 85


def test_gate_evidence_write_failure_stops_with_assessment_in_ledger(tmp_path, db):
    source = Source(tmp_path)
    save_gate_job(db)
    (tmp_path / "evidence").touch()

    result = deliver(db, source, ai_provider=FakeAI(advice=["保留这条建议"]))

    assert result["reason"].startswith("门控不可用：无法保存评审证据")
    assert (result["attempt"]["state"], result["attempt"]["stage"]) == ("failed", "materials")
    assert result["claims"] == [] and usage(db) == {"upload": 0, "apply": 0}
    assert source.reads == 0 and source.actions() == []
    detail = result["attempt"]["detail"]
    assert detail["gate"]["score"] == 85 and detail["gate"]["advice"] == ["保留这条建议"]
    assert detail["log_error"]


@pytest.mark.parametrize("collision", ["file", "gate-link", "attempt-link", "evidence-link"])
def test_gate_evidence_rejects_existing_file_and_symlink_paths(tmp_path, tmp_path_factory, db, collision):
    save_gate_job(db)
    source = Source(tmp_path)
    evidence = tmp_path / "evidence"
    attempt = evidence / "1"
    outside = tmp_path_factory.mktemp("outside-evidence")
    target = outside / "gate.json"
    if collision == "file":
        attempt.mkdir(parents=True)
        target = attempt / "gate.json"
    elif collision == "gate-link":
        attempt.mkdir(parents=True)
        (attempt / "gate.json").symlink_to(target)
    elif collision == "attempt-link":
        evidence.mkdir()
        attempt.symlink_to(outside, target_is_directory=True)
    else:
        evidence.symlink_to(outside, target_is_directory=True)
        (outside / "1").mkdir()
        target = outside / "1" / "gate.json"
    target.write_text("keep this file")

    result = deliver(db, source, ai_provider=FakeAI(score=55))

    assert target.read_text() == "keep this file"
    assert result["reason"] == "门控不可用：无法保存评审证据"
    assert (result["attempt"]["state"], result["attempt"]["stage"]) == ("failed", "materials")
    assert result["attempt"]["detail"]["gate"]["score"] == 55
    assert result["claims"] == [] and usage(db) == {"upload": 0, "apply": 0}
    assert source.reads == source.reconciles == 0 and source.actions() == []
