import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from jobpilot import ledger, storage


WORKER = """
import json
import os
import signal
import sys
from contextlib import closing
from pathlib import Path

from jobpilot.ledger import claim_stage, connect_writer

database, handshake, calls = map(Path, sys.argv[1:4])
window, op_key = sys.argv[4:]


def reached_window():
    staging = handshake.with_suffix('.pending')
    staging.write_text(json.dumps([window, op_key, os.getpid()]) + '\\n', encoding='utf-8')
    staging.replace(handshake)
    while True:
        signal.pause()


def on_sql(sql):
    if sql == 'COMMIT':
        reached_window()


with closing(connect_writer(database)) as db:
    if window == 'before_commit':
        db.set_trace_callback(on_sql)
    claim = claim_stage(db, op_key=op_key, attempt_id='attempt', action='apply')
    assert claim['id'] == op_key and claim['result'] == 'UNKNOWN'
    assert not db.in_transaction
    if window == 'after_commit':
        reached_window()
    if window == 'after_click':
        with calls.open('a', encoding='utf-8') as log:
            log.write(op_key + '\\n')
        reached_window()
    raise AssertionError('Worker did not stop at the requested crash window')
"""


def prepare_database(tmp_path):
    path = storage.initialize(tmp_path)
    digest = "a" * 64
    with closing(ledger.connect_writer(path)) as db:
        db.execute("""
            UPDATE resume SET sha256 = ?, artifact_ref = 'test:resume', confirmed_at = 1 WHERE id = 'sample-v1'
        """, (digest,))
        db.execute("""
            UPDATE channel_capability SET enabled = 1, acceptance_ref = 'test:accepted'
            WHERE channel = 'jobsdb' AND capability = 'apply_single'
        """)
        ledger.confirm_identity(db, vacancy_id="cedar", identity_key="test:cedar", identity_evidence="test:posting")
        version = ledger.authorize_scope(
            db, mode="active", expires_at=int(time.time()) + 3600, resume_id="sample-v1",
            rules={}, caps=dict(candidates=10, tokens=10, seconds=10, outbound=10),
        )
        ledger.open_attempt(
            db, attempt_id="attempt", alias_id="jobsdb-cedar", version=version,
            frozen=dict(channel="jobsdb", platform_job_id="cedar-001", resume_id="sample-v1",
                        resume_sha256=digest, jd_hash="b" * 64, account_ref="test:account", profile_ref="test:profile"),
        )
    return path


def kill_worker_at_window(database, handshake, calls, window, op_key):
    with ThreadPoolExecutor(max_workers=1) as workers:
        running = workers.submit(
            subprocess.run, [sys.executable, "-c", WORKER, str(database), str(handshake), str(calls), window, op_key],
            cwd=Path(__file__).resolve().parents[1], text=True, capture_output=True, timeout=15,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        deadline = time.monotonic() + 10
        while not handshake.is_file():
            if running.done():
                completed = running.result()
                pytest.fail(f"Worker exited before handshake ({completed.returncode}): {completed.stderr}")
            assert time.monotonic() < deadline, f"No handshake for {window} / {op_key}"
            time.sleep(0.01)
        line, = handshake.read_text(encoding="utf-8").splitlines()
        observed_window, observed_key, worker_pid = json.loads(line)
        assert (observed_window, observed_key) == (window, op_key)
        assert type(worker_pid) is int and worker_pid > 1 and worker_pid != os.getpid()
        assert not running.done()
        os.kill(worker_pid, signal.SIGKILL)
        completed = running.result(timeout=5)
        assert completed.returncode == -signal.SIGKILL, completed.stderr


@pytest.mark.parametrize(("window", "outbound", "clicks"), [
    ("before_commit", 0, 0), ("after_commit", 1, 0), ("after_click", 1, 1),
])
def test_sigkill_at_claim_boundary(tmp_path, window, outbound, clicks):
    database = prepare_database(tmp_path)
    marker, log = tmp_path / "worker-ready", tmp_path / "fake-calls"
    op_key = f"crash:{window}"
    kill_worker_at_window(database, marker, log, window, op_key)

    def fake_calls():
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    assert fake_calls() == [op_key] * clicks
    with closing(ledger.connect_writer(database)) as db:
        usage = db.execute("SELECT candidates, tokens, seconds, outbound FROM budget_usage").fetchone()
        assert tuple(usage) == (0, 0, 0, outbound)
        assert [row[0] for row in db.execute("SELECT op_key FROM event")] == [op_key] * outbound
        assert [tuple(row) for row in db.execute("SELECT id, result FROM claim")] == [(op_key, "UNKNOWN")] * outbound
        assert db.execute("SELECT count(*) FROM receipt").fetchone()[0] == 0
        if outbound:
            def attempt_click(key):
                ledger.claim_stage(db, op_key=key, attempt_id="attempt", action="apply")
                with log.open("a", encoding="utf-8") as fake:
                    fake.write(key + "\n")

            for key in (op_key, f"{op_key}:retry"):
                with pytest.raises(ledger.StageAlreadyClaimed) as retry:
                    attempt_click(key)
                assert retry.value.existing_claim["id"] == op_key
                assert retry.value.existing_claim["result"] == "UNKNOWN"
            assert tuple(db.execute("SELECT * FROM budget_usage").fetchone())[1:] == (0, 0, 0, 1)
            assert [row[0] for row in db.execute("SELECT op_key FROM event")] == [op_key]
            assert [tuple(row) for row in db.execute("SELECT id, result FROM claim")] == [(op_key, "UNKNOWN")]
    assert fake_calls() == [op_key] * clicks
