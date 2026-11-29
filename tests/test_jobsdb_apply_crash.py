import json
import signal
import subprocess
import sys
import time

import pytest

from jobpilot import approval, jobsdb_apply, ledger
from test_jobsdb_apply import (
    ATTEMPT, CountingSource, apply_rows, authorize, claims, outbound, prepared, receipts, run_case, write_task,
)


_WORKER = """
import os
import signal
import sys
from contextlib import closing
from pathlib import Path

from jobpilot import jobsdb_apply, ledger

database, task_path, handshake, calls = map(Path, sys.argv[1:5])
window = sys.argv[5]


def pause_at(point):
    if window != point:
        return
    pending = handshake.with_suffix(".pending")
    pending.write_text(point)
    pending.replace(handshake)
    while True:
        signal.pause()


claim_stage = ledger.claim_stage


def claim_then_pause(conn, **kwargs):
    row = claim_stage(conn, **kwargs)
    assert not conn.in_transaction
    if row["action"] == "upload":
        pause_at("before_upload")
    return row


class Source(jobsdb_apply.FrozenApplySource):
    def upload(self, resume_bytes):
        assert tuple(conn.execute("SELECT stage, action, result FROM claim").fetchone()) == (
            "FIRST", "upload", "UNKNOWN",
        )
        assert conn.execute("SELECT count(*) FROM receipt").fetchone()[0] == 0
        log("upload")
        super().upload(resume_bytes)
        pause_at("after_upload")

    def submit(self):
        stage = conn.execute("SELECT stage, action, result FROM claim WHERE action = 'apply'").fetchone()
        assert tuple(stage) == ("FINAL_SUBMIT", "apply", "UNKNOWN")
        assert [r[0] for r in conn.execute("SELECT kind FROM receipt")] == ["upload_ack"]
        log("submit")
        super().submit()
        pause_at("after_submit")


def log(action):
    with calls.open("a", encoding="utf-8") as output:
        output.write(action + "\\n")
        output.flush()
        os.fsync(output.fileno())


ledger.claim_stage = claim_then_pause
task = jobsdb_apply.load_task(task_path)
with closing(ledger.connect_writer(database)) as conn:
    try:
        jobsdb_apply.run_single(conn, task, Source.load(task["fixture"]))
    except ledger.StageAlreadyClaimed as error:
        print(type(error).__name__, error.existing_claim["result"])
        raise SystemExit(2)
raise AssertionError("Worker did not stop at the requested window")
"""


def worker_command(database, task_path, handshake, calls, window):
    return [sys.executable, "-B", "-c", _WORKER, str(database), str(task_path), str(handshake), str(calls), window]


def kill_worker(command, handshake, window):
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as worker:
        deadline = time.monotonic() + 10
        try:
            while not handshake.is_file():
                if worker.poll() is not None:
                    pytest.fail(f"Worker exited before {window}: {worker.communicate()}")
                assert time.monotonic() < deadline, f"Worker did not reach {window}"
                time.sleep(0.01)
            assert handshake.read_text() == window and worker.poll() is None
        finally:
            if worker.poll() is None:
                worker.kill()
            _, stderr = worker.communicate(timeout=5)
        assert worker.returncode == -signal.SIGKILL, stderr


def fake_calls(path):
    return path.read_text().splitlines() if path.exists() else []


@pytest.mark.parametrize(("window", "actions"), [("before_upload", []), ("after_upload", ["upload"])])
def test_sigkill_cannot_retry_upload_or_advance_to_submit(prepared, tmp_path, window, actions):
    conn, app, database, _, package = prepared
    task_path = write_task(tmp_path, package)
    handshake, calls = tmp_path / "crash-marker", tmp_path / "fake-calls"
    kill_worker(worker_command(database, task_path, handshake, calls, window), handshake, window)
    assert fake_calls(calls) == actions
    assert not (tmp_path / "result.json").exists()
    assert claims(conn) == [("FIRST", "upload", "UNKNOWN")]
    assert receipts(conn) == {} and outbound(conn) == 1
    status = approval.jobsdb_status(conn, "jobsdb-cedar")
    assert status["application_claimed"] is True
    assert status["submission_claimed"] is False
    for path in ("/platforms/jobsdb", "/vacancies/jobsdb-cedar"):
        assert ("上传结果未明", "尚未申请", "未送达") in apply_rows(app, path)

    retry = subprocess.run(worker_command(database, task_path, handshake, calls, "retry"),
                           text=True, capture_output=True, timeout=10)
    assert retry.returncode == 2 and retry.stderr == ""
    assert retry.stdout.strip() == "StageAlreadyClaimed UNKNOWN"
    with pytest.raises(ledger.MissingPriorStage):
        ledger.claim_stage(conn, op_key="retry-submit", attempt_id=ATTEMPT, action="apply")
    assert claims(conn) == [("FIRST", "upload", "UNKNOWN")]
    assert receipts(conn) == {} and outbound(conn) == 1
    assert fake_calls(calls) == actions


def test_sigkill_after_submit_keeps_durable_upload_ack_and_denies_second_click(prepared, tmp_path):
    conn, _, database, _, package = prepared
    task_path = write_task(tmp_path, package)
    handshake, calls = tmp_path / "crash-marker", tmp_path / "fake-calls"
    kill_worker(worker_command(database, task_path, handshake, calls, "after_submit"), handshake, "after_submit")
    expected = [("FIRST", "upload", "EVIDENCED"), ("FINAL_SUBMIT", "apply", "UNKNOWN")]
    assert claims(conn) == expected
    assert set(receipts(conn)) == {"upload_ack"} and outbound(conn) == 2
    assert fake_calls(calls) == ["upload", "submit"]

    with pytest.raises(ledger.StageAlreadyClaimed) as repeated:
        ledger.claim_stage(conn, op_key="retry-submit", attempt_id=ATTEMPT, action="apply")
    assert repeated.value.existing_claim["stage"] == "FINAL_SUBMIT"
    assert repeated.value.existing_claim["result"] == "UNKNOWN"
    retry = subprocess.run(worker_command(database, task_path, handshake, calls, "retry"),
                           text=True, capture_output=True, timeout=10)
    assert retry.returncode == 2 and retry.stdout.strip() == "StageAlreadyClaimed EVIDENCED"
    assert claims(conn) == expected
    assert set(receipts(conn)) == {"upload_ack"} and outbound(conn) == 2
    assert fake_calls(calls) == ["upload", "submit"]


def test_wrong_job_success_blocks_same_attempt_other_channel_and_renewed_retries(prepared, tmp_path):
    conn, _, _, _, package = prepared
    result, source = run_case(prepared, tmp_path, "wrong_job_success")
    assert result["status"] == "UNKNOWN"
    assert result["reason"] == "Application left the expected job"
    assert result["delivery_outcome"] == {
        "application_submitted": False, "attempt_disposition": "claimed",
    }
    assert result["receipt_refs"] == {"upload_ack": "synthetic-new-document"}
    expected = [("FIRST", "upload", "EVIDENCED"), ("FINAL_SUBMIT", "apply", "UNKNOWN")]
    assert claims(conn) == expected
    assert set(receipts(conn)) == {"upload_ack"} and outbound(conn) == 2
    assert source.calls == ["upload", "submit"]

    # Bind a second channel to the same vacancy, with its own accepted capability.
    alias = conn.execute("""
        UPDATE vacancy_alias SET vacancy_id = 'cedar' WHERE id = 'boss-shio' RETURNING platform_job_id
    """).fetchone()
    conn.execute("INSERT INTO channel_capability VALUES ('boss', 'apply_single', 1, 'test:accepted')")
    active = conn.execute("SELECT max(version) FROM scope_version").fetchone()[0]
    ledger.open_attempt(conn, attempt_id="other-channel", alias_id="boss-shio", version=active,
                        frozen={**package, "channel": "boss", "platform_job_id": alias[0]})
    with pytest.raises(ledger.StageAlreadyClaimed) as other:
        ledger.claim_stage(conn, op_key="other-channel-apply", attempt_id="other-channel", action="apply")
    assert other.value.existing_claim["id"] == result["claim_ids"]["upload"]

    renewed = authorize(conn)
    ledger.open_attempt(conn, attempt_id="renewed", alias_id="jobsdb-cedar", version=renewed, frozen=package)
    with pytest.raises(ledger.StageAlreadyClaimed) as repeat_final:
        ledger.claim_stage(conn, op_key=result["claim_ids"]["apply"], attempt_id=ATTEMPT, action="apply")
    assert repeat_final.value.existing_claim["result"] == "UNKNOWN"

    task = jobsdb_apply.load_task(write_task(tmp_path, package, "wrong_job_success", attemptId="renewed"))
    retry_source = CountingSource.load(task["fixture"])
    with pytest.raises(ledger.StageAlreadyClaimed) as repeat_first:
        jobsdb_apply.run_single(conn, task, retry_source)
    assert repeat_first.value.existing_claim["id"] == result["claim_ids"]["upload"]
    assert retry_source.calls == [] and source.calls.count("submit") == 1
    assert claims(conn) == expected
    assert set(receipts(conn)) == {"upload_ack"} and outbound(conn) == 2
    assert json.loads((tmp_path / "result.json").read_text()) == result
