import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from jobpilot import ledger, storage
from tools.jobsdb_capture import (
    Change, delivery_target, detect_changes, image_names, open_ledger,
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
    assert image_names("upload", 12, with_vacancy=True) == {
        "platform_before": "upload-12-before.png",
        "platform_after": "upload-12-after.png",
        "local_platform_before": "local-platform-12-before.png",
        "local_platform_after": "local-platform-12-after.png",
        "local_vacancy_before": "local-vacancy-12-before.png",
        "local_vacancy_after": "local-vacancy-12-after.png",
    }
    assert image_names("apply", 12) == {
        "platform_before": "apply-12-before.png",
        "platform_after": "apply-12-after.png",
        "local_platform_before": "local-platform-12-before.png",
        "local_platform_after": "local-platform-12-after.png",
    }


def test_timeline_row_has_local_offset_and_all_fields():
    timestamp = datetime(2026, 12, 1, 15, 4, 5, tzinfo=UTC)
    files = {"platform_after": "upload-19-after.png"}
    assert timeline_row(Change("upload", 3, 5), 19, timestamp, files, "12345") == {
        "timestamp": "2026-12-01T23:04:05.000+08:00",
        "action": "upload",
        "poll": 19,
        "used_before": 3,
        "used_after": 5,
        "delta": 2,
        "job": "12345",
        "files": files,
    }
    assert timeline_row(Change("apply", 1, 2), 20, timestamp, {})["job"] is None


def test_writes_both_changes_in_order_and_reuses_local_images(captures, tmp_path):
    writer, reader = captures
    previous = read_authorizations(reader)
    set_usage(writer, upload=4, apply=2)
    changes = detect_changes(previous, read_authorizations(reader))
    before = {"platform": b"platform before", "local_platform": b"local before"}
    after = {"local_platform": b"local after"}
    with (tmp_path / "timeline.jsonl").open("a+", encoding="utf-8") as timeline:
        files = save_changes(tmp_path, timeline, changes, 8, datetime.now(UTC), before, after, None)
        timeline.seek(0)
        rows = [json.loads(line) for line in timeline]
    assert [row["action"] for row in rows] == ["upload", "apply"]
    assert [row["poll"] for row in rows] == [8, 8]
    assert files == ["apply-8-before.png", "local-platform-8-after.png",
                     "local-platform-8-before.png", "upload-8-before.png"]
    for row in rows:
        assert "platform_after" not in row["files"]
        assert row["files"]["local_platform_after"] == "local-platform-8-after.png"
        assert (tmp_path / row["files"]["platform_before"]).read_bytes() == before["platform"]
    assert (tmp_path / "local-platform-8-before.png").read_bytes() == before["local_platform"]
    assert (tmp_path / "local-platform-8-after.png").read_bytes() == after["local_platform"]


def test_unchanged_poll_does_not_write_a_timeline_row(captures, tmp_path):
    _, reader = captures
    auth = read_authorizations(reader)
    with (tmp_path / "timeline.jsonl").open("a+", encoding="utf-8") as timeline:
        assert save_changes(tmp_path, timeline, detect_changes(auth, auth), 9, datetime.now(UTC),
                            {"platform": b"before"}, {"platform": b"after"}, None) == []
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
