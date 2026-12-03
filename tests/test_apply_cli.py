import json
import os
import signal
from contextlib import closing, nullcontext
from unittest.mock import MagicMock, Mock

import pytest

from apply_worker import JOB, KEY, URL, FakeAI, Source, authorize_delivery, deliver, fake_codex, save_gate_job, write_ai_config
from jobpilot import jobsdb_delivery, jobsdb_stealth, ledger, storage
from jobpilot import jobsdb_apply_cli as cli
from test_jobsdb_delivery import CV, JOB as FORM_JOB, URL as FORM_URL, submitting_browser


@pytest.fixture
def args(tmp_path):
    resume, answers = tmp_path / "cv.txt", tmp_path / "answers"
    resume.write_bytes(b"synthetic")
    answers.write_text('{"单选":"甲","多选":["乙","丙"]}')
    return ["--data-dir", str(tmp_path), "--resume", str(resume), "--answers", str(answers),
            "--job", "12345678"]


@pytest.mark.parametrize("score,authorized,local_jd,prior_claim,reason", [
    (85, True, True, False, "仅评分：通过，85 分"),
    (62, False, False, False, "仅评分：62 分，低于阈值 65"),
    (85, True, True, True, "仅评分：通过，85 分"),
], ids=["above-threshold", "below-threshold", "existing-unverified-claim"])
def test_score_only_records_gate_without_delivery(tmp_path, capsys, monkeypatch,
                                                 score, authorized, local_jd, prior_claim, reason):
    resume = tmp_path / "cv.txt"
    resume.write_text("synthetic")
    write_ai_config(tmp_path, threshold=65)
    provider = FakeAI(score=score, gaps=["补充项目经历"], evidence=["合成 JD"], advice=["说明项目职责"])
    fake_codex(monkeypatch, provider=provider)
    source = Source(tmp_path)
    monkeypatch.setattr(cli, "JobsDBSource", lambda *_: source)
    db = storage.initialize(tmp_path)
    with closing(ledger.connect_writer(db)) as conn:
        if authorized:
            authorize_delivery(conn)
        if local_jd:
            save_gate_job(conn)
        if prior_claim:
            ledger.claim_step(conn, **KEY, step="upload", material_sha256="a" * 64)
        before = ledger.status(conn, **KEY)
    claim_step = Mock(wraps=ledger.claim_step)
    monkeypatch.setattr(ledger, "claim_step", claim_step)

    argv = ["--data-dir", str(tmp_path), "--job", JOB, "--resume", str(resume), "--score-only"]
    code = cli.main(argv)
    result = json.loads(capsys.readouterr().out)
    assert (code, result["status"]) == (0, "SCORED"), result
    assert result["reason"] == reason
    attempt = result["attempt"]
    assert (attempt["state"], attempt["stage"], attempt["reason"]) == ("failed", "materials", reason)
    gate = attempt["detail"]["gate"]
    assert gate == json.loads((tmp_path / "evidence" / str(attempt["id"]) / "gate.json").read_text())
    assert (gate["score"], gate["threshold"], gate["gaps"], gate["advice"]) == (
        score, 65, ["补充项目经历"], ["说明项目职责"])
    assert len(provider.messages) == 1
    assert source.job_reads == (0 if local_jd else 1)
    assert source.reads == source.reconciles == 0
    assert source.actions() == []
    claim_step.assert_not_called()
    assert result["claims"] == before["claims"] and result["evidence"] == {}
    with closing(ledger.connect_writer(db)) as conn:
        after = ledger.status(conn, **KEY)
        assert after["attempts"][0]["detail"] == attempt["detail"]
        assert after["claims"] == before["claims"] and after["authorizations"] == before["authorizations"]
        assert conn.execute("SELECT jd FROM jobsdb_description").fetchone()["jd"] == "合成 JD"


@pytest.mark.parametrize("raw", ['{"q":"x","q":"y"}', '[]', '{"q":""}', '{"q":[]}', '{"q":1}',
                                 '{"q":null}', '{"q":["x","x"]}', '{"q":[{}]}', '{"":"x"}', '{'])
def test_invalid_answers(args, tmp_path, raw, capsys, monkeypatch):
    monkeypatch.setattr(cli, "JobsDBSource", lambda *a, **kw: Source(tmp_path))
    (tmp_path / "answers").write_text(raw)
    assert cli.main(args) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "STOPPED" and result["attempt"]["stage"] == "materials"
    assert result["claims"] == []

@pytest.mark.parametrize("kind", ["directory", "link", "fifo"])
def test_nonregular_resume(args, tmp_path, kind, capsys, monkeypatch):
    monkeypatch.setattr(cli, "JobsDBSource", lambda *a, **kw: Source(tmp_path))
    resume = tmp_path / "cv.txt"
    resume.unlink()
    if kind == "directory":
        resume.mkdir()
    elif kind == "link":
        resume.symlink_to(tmp_path / "answers")
    else:
        os.mkfifo(resume)
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)["reason"] != "真实来源尚未接入"


@pytest.mark.parametrize("job", ["12345678", "https://hk.jobsdb.com/job/12345678?from=test"])
@pytest.mark.parametrize("status,code", [("SUBMITTED", 0), ("SKIPPED", 0), ("UNKNOWN", 1),
                                         ("STOPPED", 1), ("ERROR", 1)])
def test_job_and_exit_code(args, job, status, code, monkeypatch, capsys):
    received = []
    def run(conn, **kwargs):
        received.append((kwargs["platform_job_id"], kwargs["resume_bytes"](), kwargs["answers"]))
        return dict(status=status, claims=[], evidence={}, reason="")
    monkeypatch.setattr(cli, "run_delivery", run)
    assert cli.main(args[:-1] + [job]) == code
    assert received == [("12345678", b"synthetic", {"单选":"甲", "多选":["乙","丙"]})]
    assert json.loads(capsys.readouterr().out)["status"] == status


def test_unavailable_browser(args, tmp_path, capsys, monkeypatch):
    write_ai_config(tmp_path)
    fake_codex(monkeypatch)
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as conn:
        authorize_delivery(conn)

    def unavailable(self):
        raise RuntimeError("浏览器连接失败")
    monkeypatch.setattr(cli.JobsDBSource, "_open", unavailable)
    assert cli.main(args) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "STOPPED" and result["reason"] == "门控不可用：浏览器连接失败"
    assert result["attempt"]["state"] == "failed" and result["attempt"]["stage"] == "materials"
    assert result["claims"] == [] and result["evidence"] == {}


@pytest.mark.parametrize('occupant', ['stale', 'other-profile', 'locked'])
def test_cli_closes_stale_dedicated_chrome_before_launch(args, tmp_path, monkeypatch, capsys, occupant):
    profile = tmp_path.resolve() / "profile" / "chrome"
    profile.mkdir(parents=True)
    lock = profile / "SingletonLock"
    pid = 3141
    lock.symlink_to(f"localhost-{pid}")
    sent = []

    def kill(actual_pid, sig):
        assert actual_pid == pid
        if sig == signal.SIGTERM:
            with pytest.raises(cli.RunLocked), cli.run_lock(tmp_path):
                pytest.fail('清理必须持有投递锁')
            sent.append(sig)
            lock.unlink()
        else:
            assert sig == 0

    directory = tmp_path / 'User Chrome' if occupant == 'other-profile' else profile
    process_args = [str(jobsdb_stealth.jobsdb_chrome.CHROME), f"--user-data-dir={directory}",
                    "--remote-debugging-pipe"]
    inspect = Mock(return_value=process_args)
    monkeypatch.setattr(jobsdb_stealth, "_process_arguments", inspect)
    monkeypatch.setattr(jobsdb_stealth.os, "kill", kill)
    monkeypatch.setattr(jobsdb_stealth.jobsdb_chrome, "proxy", lambda: None)
    launch = Mock(return_value=MagicMock())
    monkeypatch.setattr(jobsdb_stealth, "_session", launch)

    def run(conn, source, **kwargs):
        source._open()
        return {"status": "SCORED"}

    monkeypatch.setattr(cli, "run_delivery", run)

    with cli.run_lock(tmp_path) if occupant == 'locked' else nullcontext():
        code = cli.main(args)

    captured = capsys.readouterr()
    result = json.loads(captured.out)
    if occupant == 'stale':
        assert (code, result["status"]) == (0, "SCORED"), result
        assert "关闭残留的 JobsDB 专用 Chrome" in captured.err
        launch.assert_called_once()
        assert sent == [signal.SIGTERM] and not lock.is_symlink()
    else:
        expected = (2, '已有进程在投递') if occupant == 'locked' else (1, '无法确认进程属于 JobsDB 专用 Chrome')
        assert code == expected[0] and expected[1] in result['reason']
        launch.assert_not_called()
        assert not sent and lock.is_symlink()
        if occupant == 'locked':
            inspect.assert_not_called()


def test_cli_wait_form_flag_sets_step_deadline(tmp_path, monkeypatch, capsys, submitting_browser):
    _, form = submitting_browser
    form.step = ''
    now = 0

    def wait(milliseconds):
        nonlocal now
        now = round(now + milliseconds / 1000, 3)

    form.wait_for_timeout = wait
    monkeypatch.setattr(jobsdb_delivery, 'monotonic', lambda: now)
    monkeypatch.setattr(cli, 'run_delivery', lambda conn, source, **kwargs: source.observe())
    resume, answers = tmp_path / CV, tmp_path / 'answers.json'
    resume.write_bytes(b'sample')
    answers.write_text('{}')

    assert cli.main(['--data-dir', str(tmp_path), '--job', FORM_JOB, '--resume', str(resume),
                     '--answers', str(answers), '--wait-form', '1.5']) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['reason'] == (f'申请步骤未加载，已等待 1.5 秒，最后 URL 为 {FORM_URL}/apply，步骤为 未识别，'
                                '页面标题=JobsDB，可见按钮=["Continue"]，首屏可见文本前 300 字=Choose documents')


@pytest.mark.parametrize("last", [[], ["wrong"], ["https://example.org/job/123"]])
@pytest.mark.parametrize("submit", [False, True])
def test_invalid_arguments(args, last, capsys, submit):
    assert cli.main(args[:-1] + last + (["--submit"] if submit else [])) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "ERROR"


@pytest.mark.parametrize("newer_state", [None, "running", "delivered"], ids=["alone", "running", "delivered"])
def test_reconcile_only_rejects_gate_attempt_before_any_ledger_change(tmp_path, capsys, monkeypatch, newer_state):
    class AlreadyApplied(Source):
        def reconcile(self, filename, platform_ref):
            self.reconciles += 1
            return dict(applied=True, url=URL)

    source = AlreadyApplied(tmp_path)
    monkeypatch.setattr(cli, "JobsDBSource", lambda *a, **kw: source)
    write_ai_config(tmp_path)
    db = storage.initialize(tmp_path)
    with closing(ledger.connect_writer(db)) as conn:
        authorize_delivery(conn)
        rejected = deliver(conn, source, ai_provider=FakeAI(score=55))["attempt"]
        assert rejected["detail"]["source"] == "job_gate"
        if newer_state is not None:
            newer = ledger.open_attempt(conn, **KEY, material_sha256="a" * 64)
            if newer_state == "delivered":
                ledger.finish_attempt(conn, newer, state="delivered")
        before = ledger.status(conn, **KEY)

    argv = ["--data-dir", str(tmp_path), "--job", JOB, "--reconcile-only", str(rejected["id"])]
    assert cli.main(argv) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ERROR" and "门控停手记录不能对账" in result["reason"]
    assert result["attempt"] is None and source.reconciles == 0
    with closing(ledger.connect_writer(db)) as conn:
        assert ledger.status(conn, **KEY) == before


@pytest.mark.parametrize("submit", [False, True])
def test_configured_library_document_reaches_delivery(args, tmp_path, monkeypatch, capsys, submit):
    doc = "12345678-1234-4321-8765-123456789abc"
    (tmp_path / "delivery.json").write_text(json.dumps({"document": doc}))
    seen = []
    def capture(conn, **kwargs):
        seen.append(kwargs["existing_document"])
        return {"status": "STOPPED"}
    monkeypatch.setattr(cli, "run_delivery", capture)
    assert cli.main(args + (["--submit"] if submit else [])) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "STOPPED"
    assert seen == [doc]


@pytest.mark.parametrize("flag", [[], ["--submit"]], ids=["default", "legacy-alias"])
def test_cli_submits_once_and_records_evidence(tmp_path, monkeypatch, capsys, submitting_browser, flag):
    browser, form = submitting_browser
    write_ai_config(tmp_path)
    fake_codex(monkeypatch)
    resume, answers = tmp_path / CV, tmp_path / "answers"
    resume.write_bytes(b"sample")
    answers.write_text("{}")
    db = storage.initialize(tmp_path)
    with closing(ledger.connect_writer(db)) as conn:
        for action in ("upload", "apply"):
            ledger.set_authorization(conn, platform="jobsdb", action=action,
                                     max_outbound=1, expires_at=4102444800)

    argv = ["--data-dir", str(tmp_path), "--job", FORM_JOB]
    code = cli.main(argv + ["--resume", str(resume), "--answers", str(answers)] + flag)
    result = json.loads(capsys.readouterr().out)
    assert (code, result["status"]) == (0, "SUBMITTED"), result
    assert set(result["claims"]) == {"upload", "apply"}
    with closing(ledger.connect_writer(db)) as conn:
        before = ledger.status(conn, platform="jobsdb", platform_job_id=FORM_JOB)
        assert before["evidence"] == result["evidence"]
        assert before["evidence"]["upload"]["platform_ref"] == "new"
        assert before["evidence"]["apply"]["platform_ref"] == FORM_URL + "/apply/success"
        assert dict(conn.execute("SELECT action, used_outbound FROM authorization")) == {
            "upload": 1, "apply": 1}

    assert cli.main(argv + flag) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated["status"] == "SKIPPED" and repeated["evidence"] == result["evidence"]
    browser.start.assert_called_once_with()
    assert form.actions.count("upload") == form.actions.count("submit") == 1
    with closing(ledger.connect_writer(db)) as conn:
        assert ledger.status(conn, platform="jobsdb", platform_job_id=FORM_JOB) == before
