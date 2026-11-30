import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from jobpilot import storage


V6_SCRIPTS = ("initial.sql", "evidence.sql", "platform_browsing.sql", "inbox.sql", "ledger.sql", "facts.sql")
PRESERVED = ("fact", "resume", "vacancy", "vacancy_alias", "todo", "vacancy_step", "vacancy_completion",
             "vacancy_evidence", "platform", "platform_list")
V7_LEDGER = ("authorization", "attempt", "claim")


def v6_database(tmp_path):
    path = tmp_path / "jobpilot.sqlite3"
    with closing(storage.connect(path)) as db:
        for script in V6_SCRIPTS:
            db.executescript(Path(storage.__file__).with_name(script).read_text(encoding="utf-8"))
        db.executescript("""
            PRAGMA user_version = 6;
            INSERT INTO fact VALUES (17, 'skills', '合成技能', '样本值', 73);
            UPDATE vacancy SET title = '测试岗位', identity_key = 'test-job' WHERE id = 'cedar';
            UPDATE vacancy_alias SET summary = '测试摘要' WHERE id = 'jobsdb-cedar';
            UPDATE todo SET prompt = '测试待办' WHERE id = 'cedar-material';
            INSERT INTO scope_version VALUES (1, 'active', 1, 99, 'sample-v1', '{}', 2, 2, 2, 2);
            INSERT INTO attempt VALUES (
                'old-attempt', 'cedar', 'jobsdb-cedar', 'jobsdb', 1,
                '{"platform_job_id":"cedar-001","channel":"jobsdb","resume_id":"sample-v1",
                  "resume_sha256":"sample","jd_hash":"sample","account_ref":"test","profile_ref":"test"}', 2
            );
            INSERT INTO claim VALUES ('old-claim', 'old-attempt', 'cedar', 'FIRST', 'upload', 'EVIDENCED', 3);
            INSERT INTO receipt VALUES (1, 'old-claim', 'old-attempt', 'jobsdb', 'upload_ack', 'test-ref', '{}', 4);
            INSERT INTO event VALUES (1, 'test', 'test', 'cedar', 1, '{}', 5);
            UPDATE budget_usage SET outbound = 1;
        """)
    return path


def snapshot(db, tables):
    return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in tables}


def test_v6_upgrade_preserves_display_rows_value_for_value(tmp_path):
    path = v6_database(tmp_path)
    with closing(storage.connect(path, read_only=True)) as db:
        before = snapshot(db, PRESERVED)
        assert all(before.values())
    assert storage.initialize(tmp_path) == path
    with closing(storage.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert snapshot(db, PRESERVED) == before
        tables = {row["name"]: row["strict"] for row in db.execute("PRAGMA table_list")
                  if row["schema"] == "main" and not row["name"].startswith("sqlite_")}
        assert set(tables) == set(PRESERVED + V7_LEDGER + ("jobsdb_description", "jobsdb_document", "delivery_attempt"))
        assert all(tables[name] == 1 for name in V7_LEDGER)
        assert snapshot(db, V7_LEDGER) == {table: [] for table in V7_LEDGER}
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        db.execute("INSERT INTO authorization VALUES ('jobsdb', 'upload', 5, 1, 100)")
        db.execute("INSERT INTO attempt VALUES ('jobsdb', 'sample', ?, 10)", ("ab" * 32,))
        db.execute("""INSERT INTO claim VALUES ('jobsdb', 'sample', 'upload', '{"platform_ref":"doc"}', 11)""")
        ledger = snapshot(db, V7_LEDGER)
    assert storage.initialize(tmp_path) == path
    with closing(storage.connect(path, read_only=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert snapshot(db, V7_LEDGER) == ledger
        assert snapshot(db, PRESERVED) == before
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v7_migration_failure_restores_v6_schema_data_and_version(tmp_path):
    path = v6_database(tmp_path)
    with closing(storage.connect(path)) as db:
        db.execute("CREATE INDEX claim_platform_ref ON fact(label)")
        tables = tuple(row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'"))
        before = snapshot(db, (*tables, "sqlite_schema"))
    with pytest.raises(sqlite3.OperationalError, match="index claim_platform_ref already exists"):
        storage.initialize(tmp_path)
    with closing(storage.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 6
        assert snapshot(db, (*tables, "sqlite_schema")) == before
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        db.execute("DROP INDEX claim_platform_ref")
    storage.initialize(tmp_path)
    with closing(storage.connect(path, read_only=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10


def test_unknown_version_is_rejected(tmp_path):
    path = v6_database(tmp_path)
    with closing(storage.connect(path)) as db:
        db.execute("PRAGMA user_version = 11")
    with pytest.raises(RuntimeError, match="Unsupported JobPilot database version: 11"):
        storage.initialize(tmp_path)
    with closing(storage.connect(path, read_only=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert db.execute("SELECT platform_ref FROM receipt").fetchone()[0] == "test-ref"


@pytest.mark.parametrize("has_legacy_jd", [False, True])
def test_v8_preserves_v7_snapshot_across_reopen(tmp_path, has_legacy_jd):
    path = v7_database(tmp_path)
    with closing(storage.connect(path)) as db:
        if has_legacy_jd:
            db.executescript("""
                CREATE TABLE jobsdb_description (
                    alias_id TEXT PRIMARY KEY REFERENCES vacancy_alias(id), jd TEXT NOT NULL
                ) STRICT;
                INSERT INTO jobsdb_description VALUES ('jobsdb-cedar', '已有全文');
            """)
        tables = tuple(row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'"))
        before = snapshot(db, tables)
    for _ in range(2):
        storage.initialize(tmp_path)
        with closing(storage.connect(path, read_only=True)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 10
            assert snapshot(db, tables) == before
            assert db.execute("SELECT count(*) FROM jobsdb_description").fetchone()[0] == int(has_legacy_jd)
            assert not db.execute("SELECT * FROM jobsdb_document").fetchall()
            assert not db.execute("PRAGMA foreign_key_check").fetchall()


def v7_database(tmp_path):
    path = v6_database(tmp_path)
    with closing(storage.connect(path)) as db:
        db.executescript(Path(storage.__file__).with_name("ledger_v7.sql").read_text())
        db.executescript("""
            PRAGMA user_version = 7;
            INSERT INTO authorization VALUES ('jobsdb', 'upload', 5, 1, 100);
            INSERT INTO attempt VALUES ('jobsdb', 'sample', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 10);
            INSERT INTO claim VALUES ('jobsdb', 'sample', 'upload', '{"platform_ref":"doc"}', 11);
        """)
    return path


def test_v8_failure_rolls_back_schema_rows_and_version(tmp_path):
    path = v7_database(tmp_path)
    with closing(storage.connect(path)) as db:
        db.execute("CREATE VIEW jobsdb_document AS SELECT id FROM fact")
        tables = tuple(row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'"))
        before = snapshot(db, (*tables, "sqlite_schema"))
    with pytest.raises(sqlite3.OperationalError, match="jobsdb_document"):
        storage.initialize(tmp_path)
    with closing(storage.connect(path, read_only=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 7
        assert snapshot(db, (*tables, "sqlite_schema")) == before
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_v10_drops_reference_index_and_preserves_v9_ledger_on_reopen(tmp_path):
    path = v7_database(tmp_path)
    sql_dir = Path(storage.__file__).parent
    tables = ("claim", "delivery_attempt", "authorization")
    index = "SELECT name FROM sqlite_master WHERE type='index' AND name='claim_platform_ref'"
    with closing(storage.connect(path)) as db:
        for version in (8, 9):
            db.executescript((sql_dir / f"ledger_v{version}.sql").read_text(encoding="utf-8"))
        assert db.execute("PRAGMA user_version").fetchone()[0] == 9
        assert db.execute(index).fetchone()[0] == "claim_platform_ref"
        before = snapshot(db, tables)
        assert all(before.values())

    for _ in range(2):
        assert storage.initialize(tmp_path) == path
        with closing(storage.connect(path, read_only=True)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 10
            assert db.execute(index).fetchall() == []
            assert snapshot(db, tables) == before

    with closing(storage.connect(path)) as db:
        db.executescript((sql_dir / "ledger_v10.sql").read_text(encoding="utf-8"))
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert db.execute(index).fetchall() == []
        assert snapshot(db, tables) == before
