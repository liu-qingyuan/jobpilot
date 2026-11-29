"""Run a JobsDB single-apply task using local frozen observations only."""

import argparse
import sys
from contextlib import closing
from pathlib import Path

from . import jobsdb_apply, jobsdb_read, ledger, storage


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", type=Path)
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        task = jobsdb_apply.load_task(args.task)
        data_dir = args.data_dir.expanduser().resolve()
        result = Path(task["resultPath"])
        database_files = {data_dir / name for name in (
            "jobpilot.sqlite3", "jobpilot.sqlite3-wal", "jobpilot.sqlite3-shm",
        )}
        if {result, jobsdb_read._marker_path(result)} & database_files:
            raise jobsdb_apply.ApplyError("resultPath conflicts with the local ledger")
        source = jobsdb_apply.FrozenApplySource.load(task["fixture"])
        with closing(ledger.connect_writer(storage.initialize(data_dir))) as conn:
            result = jobsdb_apply.run_single(conn, task, source)
    except Exception as error:
        line = next(iter(str(error).splitlines()), "")
        print(f"FAILED: {type(error).__name__}: {line}", file=sys.stderr)
        return 2
    if "error" in result:
        error = result["error"]
        print(f"FAILED: {error['type']}: {error['message']}", file=sys.stderr)
    return 0 if result["status"] in ("SUBMITTED", "SKIPPED") else 2


if __name__ == "__main__":
    raise SystemExit(main())
