import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep


def connect(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    uri = path.as_uri()
    if read_only:
        uri += "?mode=ro"
    db = sqlite3.connect(uri, uri=True, autocommit=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 3000")
    return db


def enable_wal(db: sqlite3.Connection) -> None:
    deadline = monotonic() + 5
    while True:
        try:
            mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        except sqlite3.OperationalError as error:
            # SQLite can report BUSY immediately when two starters switch journal mode.
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
            sleep(0.05)
            continue
        if mode != "wal":
            raise RuntimeError("JobPilot requires SQLite WAL mode.")
        return


def initialize(data_dir: Path) -> Path:
    if sqlite3.sqlite_version_info < (3, 38):
        raise RuntimeError("JobPilot requires SQLite 3.38 or newer.")

    data_dir = data_dir.expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "jobpilot.sqlite3"
    initial_data = Path(__file__).with_name("initial.sql").read_text(encoding="utf-8")
    evidence_data = Path(__file__).with_name("evidence.sql").read_text(encoding="utf-8")
    platform_data = Path(__file__).with_name("platform_browsing.sql").read_text(encoding="utf-8")
    inbox_data = Path(__file__).with_name("inbox.sql").read_text(encoding="utf-8")
    ledger_data = Path(__file__).with_name("ledger.sql").read_text(encoding="utf-8")
    with closing(connect(path)) as db:
        try:
            db.execute("SELECT json_valid('[]')").fetchone()
        except sqlite3.OperationalError as error:
            raise RuntimeError("JobPilot requires SQLite JSON functions.") from error
        enable_wal(db)
        # Read the version under the same write lock as the migration and seed.
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.executescript(initial_data)
            version = 1
        if version == 1:
            db.executescript(evidence_data)
            version = 2
        if version == 2:
            db.executescript(platform_data)
            version = 3
        if version == 3:
            db.executescript(inbox_data)
            version = 4
        if version == 4:
            db.executescript(ledger_data)
            version = 5
        if version == 5:
            db.executescript(Path(__file__).with_name("facts.sql").read_text(encoding="utf-8"))
            version = 6
        if version == 6:
            db.executescript(Path(__file__).with_name("ledger_v7.sql").read_text(encoding="utf-8"))
            version = 7
        if version == 7:
            db.executescript(Path(__file__).with_name("ledger_v8.sql").read_text(encoding="utf-8"))
            version = 8
        if version == 8:
            db.executescript(Path(__file__).with_name("ledger_v9.sql").read_text(encoding="utf-8"))
            version = 9
        if version == 9:
            db.executescript(Path(__file__).with_name("ledger_v10.sql").read_text(encoding="utf-8"))
        elif version != 10:
            raise RuntimeError(f"Unsupported JobPilot database version: {version}")
        db.execute("COMMIT")
    return path
