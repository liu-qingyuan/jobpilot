import json
import os

import pytest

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
def test_invalid_answers(args, tmp_path, raw, capsys):
    (tmp_path / "answers").write_text(raw)
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "ERROR"


@pytest.mark.parametrize("kind", ["directory", "link", "fifo"])
def test_nonregular_resume(args, tmp_path, kind, capsys):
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
    assert json.loads(capsys.readouterr().out) == dict(status="ERROR", claims=[], evidence={},
                                                      reason="浏览器连接失败")


@pytest.mark.parametrize("last", [[], ["wrong"], ["https://example.org/job/123"]])
def test_invalid_arguments(args, last, capsys):
    assert cli.main(args[:-1] + last) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "ERROR"


def test_configured_library_document_reaches_delivery(args, tmp_path, monkeypatch):
    doc = "12345678-1234-4321-8765-123456789abc"
    (tmp_path / "delivery.json").write_text(json.dumps({"document": doc}))
    seen = []
    def capture(conn, **kwargs):
        seen.append((kwargs["existing_document"], kwargs["source"].allow_submit))
        return {"status": "STOPPED"}
    monkeypatch.setattr(cli, "run_delivery", capture)
    assert cli.main(args) == 1
    assert seen == [(doc, False)]
