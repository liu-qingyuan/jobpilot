import json
import signal
import sqlite3
import struct
import subprocess
import sys
import zlib
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

import pytest
from werkzeug.serving import make_server

from jobpilot import create_app, ledger, storage
from jobpilot.jobsdb_live import Job, save_job
from tools import jobsdb_capture
from tools.jobsdb_capture import (
    PNG_SIGNATURE, Change, delivery_target, detect_changes, image_names, open_ledger, probe_screen,
    read_authorizations, save_changes, timeline_row,
)


@pytest.fixture
def captures(tmp_path):
    path = storage.initialize(tmp_path)
    with closing(ledger.connect_writer(path)) as writer, closing(open_ledger(tmp_path)) as reader:
        for action in ("upload", "apply"):
            ledger.set_authorization(writer, platform="jobsdb", action=action, max_outbound=3,
                                     expires_at=4102444799)
        set_usage(writer, upload=3, apply=1)
        yield writer, reader


def set_usage(writer, **used):
    writer.executemany(
        "UPDATE authorization SET used_outbound = ? WHERE platform = 'jobsdb' AND action = ?",
        [(count, action) for action, count in used.items()],
    )


def test_raising_cap_preserves_usage_and_does_not_trigger_capture(captures):
    writer, reader = captures
    before = read_authorizations(reader)
    assert before["upload"]["remaining"] == 0
    ledger.set_authorization(writer, platform="jobsdb", action="upload", max_outbound=10,
                             expires_at=before["upload"]["expires_at"])
    after = read_authorizations(reader)
    assert after["upload"] == dict(before["upload"], max_outbound=10, remaining=7)
    assert after["apply"] == before["apply"]
    assert detect_changes(before, after) == []
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        set_usage(reader, upload=5)


@pytest.mark.parametrize(("used", "expected"), [
    ({"upload": 4}, [Change("upload", 3, 4)]),
    ({"apply": 2}, [Change("apply", 1, 2)]),
    ({"apply": 3, "upload": 5}, [Change("upload", 3, 5), Change("apply", 1, 3)]),
    ({"upload": 3, "apply": 1}, []),
    ({"upload": 2, "apply": 0}, []),
])
def test_detects_only_increases_from_sqlite(captures, used, expected):
    writer, reader = captures
    before = read_authorizations(reader)
    set_usage(writer, **used)
    assert detect_changes(before, read_authorizations(reader)) == expected


def test_image_names_use_poll_and_phase():
    assert image_names("upload", 12, capture="screen", with_vacancy=True) == {
        "platform_before": "screen-12-before.png",
        "platform_after": "screen-12-after.png",
        "local_platform_before": "local-platform-12-before.png",
        "local_platform_after": "local-platform-12-after.png",
        "local_vacancy_before": "local-vacancy-12-before.png",
        "local_vacancy_after": "local-vacancy-12-after.png",
    }
    assert image_names("apply", 12, capture="cdp") == {
        "platform_before": "apply-12-before.png",
        "platform_after": "apply-12-after.png",
        "local_platform_before": "local-platform-12-before.png",
        "local_platform_after": "local-platform-12-after.png",
    }
    assert image_names("apply", 12, capture="none") == {
        "local_platform_before": "local-platform-12-before.png",
        "local_platform_after": "local-platform-12-after.png",
    }


@pytest.mark.parametrize("capture", ["screen", "cdp", "none"])
def test_timeline_row_has_local_offset_and_all_fields(capture):
    timestamp = datetime(2026, 12, 1, 15, 4, 5, tzinfo=UTC)
    files = list(image_names("upload", 19, capture=capture).values())
    assert timeline_row(Change("upload", 3, 5), 19, timestamp, files, "12345", capture=capture) == {
        "timestamp": "2026-12-01T23:04:05.000+08:00",
        "action": "upload",
        "poll": 19,
        "used_before": 3,
        "used_after": 5,
        "delta": 2,
        "job": "12345",
        "files": files,
        "capture": capture,
        "method": "rolling-cache",
    }
    assert timeline_row(Change("apply", 1, 2), 20, timestamp, [], capture="none")["job"] is None


def test_writes_both_changes_in_order_and_reuses_local_images(captures, tmp_path):
    writer, reader = captures
    previous = read_authorizations(reader)
    set_usage(writer, upload=4, apply=2)
    changes = detect_changes(previous, read_authorizations(reader))
    before = {"platform": b"platform before", "local_platform": b"local before"}
    after = {"platform": b"platform after", "local_platform": b"local after"}
    with (tmp_path / "timeline.jsonl").open("a+", encoding="utf-8") as timeline:
        files, missing = save_changes(tmp_path, timeline, changes, 8, datetime.now(UTC), before, after,
                                      None, capture="screen")
        timeline.seek(0)
        rows = [json.loads(line) for line in timeline]
    assert [row["action"] for row in rows] == ["upload", "apply"]
    assert [row["poll"] for row in rows] == [8, 8]
    assert files == ["local-platform-8-after.png", "local-platform-8-before.png",
                     "screen-8-after.png", "screen-8-before.png"]
    assert missing == []
    for row in rows:
        assert row["files"] == list(image_names(row["action"], 8, capture="screen").values())
        assert row["capture"] == "screen"
    assert (tmp_path / "screen-8-before.png").read_bytes() == before["platform"]
    assert (tmp_path / "screen-8-after.png").read_bytes() == after["platform"]
    assert (tmp_path / "local-platform-8-before.png").read_bytes() == before["local_platform"]
    assert (tmp_path / "local-platform-8-after.png").read_bytes() == after["local_platform"]


def test_unchanged_poll_does_not_write_a_timeline_row(captures, tmp_path):
    _, reader = captures
    auth = read_authorizations(reader)
    with (tmp_path / "timeline.jsonl").open("a+", encoding="utf-8") as timeline:
        assert save_changes(tmp_path, timeline, detect_changes(auth, auth), 9, datetime.now(UTC),
                            {"platform": b"before"}, {"platform": b"after"}, None, capture="screen") == ([], [])
        timeline.seek(0)
        assert timeline.read() == ""
    assert list(tmp_path.glob("*.png")) == []


def test_delivery_tab_selection_skips_unrelated_and_ambiguous_tabs():
    detail = {"type": "page", "url": "https://hk.jobsdb.com/job/123"}
    applying = {"type": "page", "url": "https://hk.jobsdb.com/job/456/apply/review"}
    unrelated = {"type": "page", "url": "http://127.0.0.1:5055/platforms/jobsdb"}
    assert delivery_target([detail, applying, unrelated], "123") is detail
    assert delivery_target([detail, applying, unrelated], None) is applying
    with pytest.raises(RuntimeError, match="唯一"):
        delivery_target([applying, dict(applying)], None)


def test_screen_probe_denied_skips_capture(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(jobsdb_capture, "screen_access", lambda: False)
    monkeypatch.setattr(jobsdb_capture.subprocess, "run", lambda *a, **kw: pytest.fail("must not prompt"))
    assert probe_screen(tmp_path / "check-screen.png") is False
    assert "screen-unavailable: 屏幕录制权限预检" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS sips")
@pytest.mark.parametrize(("left", "right", "usable"), [(0, 0, False), (255, 255, False), (25, 240, True)])
def test_screen_probe_samples_png_content(tmp_path, monkeypatch, capsys, left, right, usable):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    row = b"\0" + bytes([left] * 3) * 16 + bytes([right] * 3) * 16
    png = (PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(row * 32)) + chunk(b"IEND", b""))
    run = subprocess.run

    def simulate_screen(command, **kwargs):
        if command[0] != "/usr/sbin/screencapture":
            return run(command, **kwargs)
        assert "-x" in command and "-m" in command
        Path(command[-1]).write_bytes(png)

    monkeypatch.setattr(jobsdb_capture, "screen_access", lambda: True)
    monkeypatch.setattr(jobsdb_capture.subprocess, "run", simulate_screen)
    path = tmp_path / "check-screen.png"
    assert probe_screen(path) is usable
    output = capsys.readouterr()
    if usable:
        assert path.read_bytes() == png
        assert "screen-ok:" in output.out and str(path) in output.out
    else:
        assert "screen-unavailable: sips 32×32 RGB" in output.err
        assert list(tmp_path.iterdir()) == []


@pytest.fixture
def offline_capture_dir(tmp_path):
    live = Path("/tmp/jobpilot-live")
    database_exists = (live / "jobpilot.sqlite3").is_file()
    if database_exists:
        # Keep the real snapshot and all rendered pages under the same private data directory.
        evidence = live / "evidence"
        evidence.mkdir(exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        directory = TemporaryDirectory(prefix=f"capture-{stamp}-offline-", dir=evidence)
    else:
        directory = nullcontext(tmp_path)
    with directory as temporary:
        data = Path(temporary)
        path = data / "jobpilot.sqlite3"
        if database_exists:
            with closing(open_ledger(live)) as source, closing(sqlite3.connect(path)) as copy:
                source.backup(copy)
        else:
            storage.initialize(data)
        with closing(ledger.connect_writer(path)) as copy:
            if not database_exists:
                for action in ("upload", "apply"):
                    ledger.set_authorization(copy, platform="jobsdb", action=action, max_outbound=1000,
                                             expires_at=4102444799)
                set_usage(copy, upload=3, apply=1)
            job = "12345678"
            save_job(copy, Job(job, f"https://hk.jobsdb.com/job/{job}", "Offline role", "Offline company",
                               "Hong Kong", "Offline job description"))
        yield data, job


def test_watch_captures_two_offline_debits_and_exits_on_sigint(offline_capture_dir):
    data, job = offline_capture_dir
    out = data / "evidence"
    timeline = out / "timeline.jsonl"
    log = data / "watch.log"
    server = make_server("127.0.0.1", 0, create_app(data))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    observer = Path(jobsdb_capture.__file__).resolve()
    lock = data / "run.lock"
    lock_mtime = lock.stat().st_mtime_ns

    def wait_for(read, ready):
        deadline = monotonic() + 12
        while monotonic() < deadline:
            value = read()
            if ready(value):
                return
            if process.poll() is not None:
                break
            sleep(0.05)
        pytest.fail(log.read_text())

    try:
        with log.open("w") as output, subprocess.Popen(
            [sys.executable, str(observer), "--watch", "--no-screen", "--data-dir", str(data),
             "--base-url", url, "--out", str(out), "--cdp", url, "--job", job],
            stdout=output, stderr=subprocess.STDOUT,
        ) as process:
            try:
                wait_for(log.read_text, lambda value: "watch 已启动" in value)
                with closing(sqlite3.connect(data / "jobpilot.sqlite3", autocommit=True)) as copy:
                    original = dict(copy.execute("SELECT action, used_outbound FROM authorization WHERE platform='jobsdb'"))
                    attempts = copy.execute("SELECT count(*) FROM delivery_attempt").fetchone()
                    for count, action in enumerate(("upload", "apply"), 1):
                        set_usage(copy, **{action: original[action] + 1})
                        wait_for(timeline.read_text, lambda value: value.count("\n") == count)
                    assert copy.execute("SELECT count(*) FROM delivery_attempt").fetchone() == attempts
                process.send_signal(signal.SIGINT)
                assert process.wait(timeout=10) == 0, log.read_text()
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    rows = [json.loads(line) for line in timeline.read_text().splitlines()]
    assert [(row["action"], row["used_before"], row["used_after"]) for row in rows] == [
        (action, original[action], original[action] + 1) for action in ("upload", "apply")
    ]
    expected = {"timeline.jsonl"}
    for row in rows:
        assert row["capture"] == "none" and row["job"] == job and row["method"] == "rolling-cache"
        assert row["timestamp"].endswith("+08:00")
        assert row["files"] == list(image_names(row["action"], row["poll"], capture="none", with_vacancy=True).values())
        assert len(row["files"]) == 4
        expected.update(row["files"])
        for name in row["files"]:
            assert (out / name).read_bytes().startswith(PNG_SIGNATURE)
    assert len(expected) == 9
    assert {path.name for path in out.iterdir()} == expected
    assert lock.stat().st_mtime_ns == lock_mtime
    assert log.read_text().count("cdp-unavailable:") == 1
    assert "已抓图 8 张" in log.read_text() and "缺失项 4" in log.read_text()
