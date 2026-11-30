import json
import os
from contextlib import closing

import pytest

from apply_worker import ANSWERS, FILE, JOB, KEY, URL, Source
from jobpilot import ledger, storage
from jobpilot import jobsdb_apply_cli as cli


@pytest.fixture
def args(tmp_path):
    resume, answers = tmp_path / "cv", tmp_path / "answers"
    resume.write_bytes(b"synthetic")
    answers.write_text('{"单选":"甲","多选":["乙","丙"]}')
    return ["--data-dir", str(tmp_path), "--resume", str(resume), "--answers", str(answers),
            "--job", "12345678"]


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
    resume = tmp_path / "cv"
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


def test_unavailable_browser(args, capsys, monkeypatch):
    def unavailable(self):
        raise RuntimeError("浏览器连接失败")
    monkeypatch.setattr(cli.JobsDBSource, "_open", unavailable)
    assert cli.main(args) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "UNKNOWN" and result["reason"] == "对账未完成：浏览器连接失败"
    assert result["attempt"]["state"] == "failed" and result["attempt"]["stage"] == "reconcile"
    assert result["claims"] == [] and result["evidence"] == {}


@pytest.mark.parametrize("last", [[], ["wrong"], ["https://example.org/job/123"]])
@pytest.mark.parametrize("submit", [False, True])
def test_invalid_arguments(args, last, capsys, submit):
    assert cli.main(args[:-1] + last + (["--submit"] if submit else [])) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "ERROR"


@pytest.mark.parametrize("submit", [False, True])
def test_configured_library_document_reaches_delivery(args, tmp_path, monkeypatch, capsys, submit):
    doc = "12345678-1234-4321-8765-123456789abc"
    (tmp_path / "delivery.json").write_text(json.dumps({"document": doc}))
    seen = []
    def capture(conn, **kwargs):
        seen.append((kwargs["existing_document"], kwargs["source"].allow_submit))
        return {"status": "STOPPED"}
    monkeypatch.setattr(cli, "run_delivery", capture)
    assert cli.main(args + (["--submit"] if submit else [])) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "STOPPED"
    assert seen == [(doc, submit)]
    assert seen[0][1] is submit


@pytest.mark.parametrize("submit,status,code", [(True, "SUBMITTED", 0), (False, "STOPPED", 1)])
def test_submit_controls_apply_claim(tmp_path, monkeypatch, capsys, submit, status, code):
    resume, answers = tmp_path / FILE, tmp_path / "answers"
    resume.write_bytes(b"sample")
    answers.write_text(json.dumps(ANSWERS))
    db = storage.initialize(tmp_path)
    with closing(ledger.connect_writer(db)) as conn:
        for action in ("upload", "apply"):
            ledger.set_authorization(conn, platform="jobsdb", action=action,
                                     max_outbound=1, expires_at=4102444800)

    def source(job, directory, *, allow_submit=False):
        assert job == JOB and directory == tmp_path
        instance = Source(directory)
        instance.allow_submit = allow_submit
        return instance

    monkeypatch.setattr(cli, "JobsDBSource", source)
    argv = ["--data-dir", str(tmp_path), "--job", JOB, "--resume", str(resume),
            "--answers", str(answers)]
    assert cli.main(argv + (["--submit"] if submit else [])) == code
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == status
    with closing(ledger.connect_writer(db)) as conn:
        state = ledger.status(conn, **KEY, include_claims=True)
        assert ("apply" in state["claims"]) is submit
        assert state["evidence"] == result["evidence"]
        assert state["evidence"]["upload"]["platform_ref"] == "doc1"
        if submit:
            assert state["evidence"]["apply"]["platform_ref"] == URL + "/apply"
        else:
            assert "apply" not in state["evidence"]
        assert dict(conn.execute("SELECT action, used_outbound FROM authorization")) == {
            "upload": 1, "apply": int(submit)}
    assert Source(tmp_path).actions() == (["upload", "apply"] if submit else ["upload"])
