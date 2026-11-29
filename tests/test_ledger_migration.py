import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from jobpilot import storage


LEGACY_SCRIPTS = ("initial.sql", "evidence.sql", "platform_browsing.sql", "inbox.sql", "ledger.sql")
SQL_DIR = Path(storage.__file__).parent
LEDGER_TABLES = ("claim", "receipt", "event", "budget_usage", "attempt", "scope_version",
                 "channel_capability")


def legacy_database(tmp_path, version):
    path = tmp_path / "jobpilot.sqlite3"
    with closing(storage.connect(path)) as db:
        for script in LEGACY_SCRIPTS[:version]:
            db.executescript((SQL_DIR / script).read_text(encoding="utf-8"))
        db.execute(f"PRAGMA user_version = {version}")
    return path


def migration_state(db):
    placeholders = ",".join("?" for _ in LEDGER_TABLES)
    return (
        db.execute("PRAGMA user_version").fetchone()[0],
        db.execute(f"SELECT count(*) FROM sqlite_master WHERE name IN ({placeholders})",
                   LEDGER_TABLES).fetchone()[0],
    )


def row_counts(db, tables):
    return tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables)


def assert_upgrade(tmp_path, version, before):
    path = legacy_database(tmp_path, version)
    if before is not None:
        with closing(storage.connect(path, read_only=True)) as db:
            assert row_counts(db, ("vacancy", "todo")) == before
    assert storage.initialize(tmp_path) == path
    with closing(storage.connect(path, read_only=True)) as db:
        assert migration_state(db) == (6, 7)
        assert row_counts(db, ("vacancy", "todo", "vacancy_alias")) == (7, 4, 7)
        assert row_counts(db, (*LEDGER_TABLES, "fact")) == (0, 0, 0, 1, 0, 0, 3, 0)
        assert [row["name"] for row in db.execute("PRAGMA table_info(fact)")] == [
            "id", "grp", "label", "value", "updated_at"
        ]
        strict_flags = {row["name"]: row["strict"] for row in db.execute("PRAGMA table_list")}
        assert strict_flags["fact"] == 1
        assert db.execute("SELECT count(*) FROM fact").fetchone()[0] == 0
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("version", "before"), [(0, None), (1, (2, 1)), (2, (4, 1)), (4, (7, 4)), (5, (7, 4))]
)
def test_migrate_legacy_database(tmp_path, version, before):
    assert_upgrade(tmp_path, version, before)


def test_migrate_v3(tmp_path):
    assert_upgrade(tmp_path, 3, (7, 1))


def test_reopen_v6_preserves_rows_and_connection_settings(tmp_path):
    path = storage.initialize(tmp_path)
    tables = (*LEDGER_TABLES, "fact", "vacancy", "todo")
    with closing(storage.connect(path)) as db:
        db.execute("INSERT INTO event (op_key, kind, body_json, at) VALUES ('example', 'test', '{}', 0)")
        db.execute("UPDATE budget_usage SET candidates = 2 WHERE id = 1")
        before = row_counts(db, tables)
    assert storage.initialize(tmp_path) == path
    with closing(storage.connect(path, read_only=True)) as db:
        assert migration_state(db) == (6, 7)
        assert row_counts(db, tables) == before == (0, 0, 1, 1, 0, 0, 3, 0, 7, 4)
        assert db.execute("SELECT candidates FROM budget_usage").fetchone()[0] == 2
        assert db.execute("SELECT op_key FROM event").fetchone()[0] == "example"
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 3000
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        strict_flags = {row["name"]: row["strict"] for row in db.execute("PRAGMA table_list")}
        assert [strict_flags[table] for table in LEDGER_TABLES] == [1] * 7
        assert not {"scope_fact", "resource_lease"} & strict_flags.keys()
        assert [row["name"] for row in db.execute("PRAGMA table_info(fact)")] == [
            "id", "grp", "label", "value", "updated_at"
        ]
        assert strict_flags["fact"] == 1
        assert db.execute("SELECT count(*) FROM fact").fetchone()[0] == 0
        assert len(db.execute("PRAGMA table_info(vacancy_alias)").fetchall()) == 13
        assert [tuple(row) for row in db.execute(
            "SELECT channel, capability, enabled, acceptance_ref FROM channel_capability ORDER BY 1, 2"
        )] == [
            ("boss", "contact_text", 0, None),
            ("jobsdb", "apply_single", 0, None),
            ("jobsdb", "read_bounded", 1, "docs/platform-facts.md#jobsdb"),
        ]


def test_migration_rejects_attempt_with_incomplete_snapshot(tmp_path):
    path = storage.initialize(tmp_path)
    with closing(storage.connect(path)) as db:
        db.execute("INSERT INTO scope_version VALUES (1, 'active', 0, 1, 'sample-v1', '{}', 0, 0, 0, 0)")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            db.execute("""
                INSERT INTO attempt VALUES ('incomplete', 'cedar', 'jobsdb-cedar', 'jobsdb', 1, '{}', 0)
            """)
        assert row_counts(db, ("attempt",)) == (0,)


def test_ledger_migration_rolls_back_sql_and_version(tmp_path, monkeypatch):
    path = legacy_database(tmp_path, 4)
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for script in LEGACY_SCRIPTS:
        sql = (SQL_DIR / script).read_text(encoding="utf-8")
        if script == "ledger.sql":
            sql = sql.replace("CREATE TABLE receipt", "CREATE TABLE claim", 1)
        (migrations / script).write_text(sql, encoding="utf-8")
    monkeypatch.setattr(storage, "__file__", str(migrations / "storage.py"))

    with closing(storage.connect(path, read_only=True)) as old_connection:
        before = row_counts(old_connection, ("vacancy", "todo"))
        with pytest.raises(sqlite3.OperationalError, match="table claim already exists"):
            storage.initialize(tmp_path)
        assert migration_state(old_connection) == (4, 0)
        assert row_counts(old_connection, ("vacancy", "todo")) == before == (7, 4)
        assert "identity_key" not in {row["name"] for row in old_connection.execute("PRAGMA table_info(vacancy)")}


def test_unknown_version_is_rejected(tmp_path):
    path = legacy_database(tmp_path, 4)
    with closing(storage.connect(path)) as db:
        db.execute("PRAGMA user_version = 7")
    with pytest.raises(RuntimeError, match="Unsupported JobPilot database version: 7"):
        storage.initialize(tmp_path)
    with closing(storage.connect(path, read_only=True)) as db:
        assert migration_state(db) == (7, 0)
