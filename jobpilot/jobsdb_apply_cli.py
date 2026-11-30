"""JobsDB 单岗投递命令。"""

import argparse
import json
import re
import sys
from contextlib import closing, redirect_stdout
from pathlib import Path

from . import ledger, storage
from .jobsdb_delivery import JobsDBSource
from .jobsdb_apply import (RunLocked, configured_document, job_id, read_json, read_resume,
                           run_delivery, run_lock, validate_answers)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    parser = _Parser(allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--resume", type=Path, required=True)
    parser.add_argument("--answers", type=Path, required=True)
    parser.add_argument("--submit", action="store_true", help="提交一次申请；不加时到复核页停止")
    try:
        args = parser.parse_args(argv)
        target = args.job if re.fullmatch("[0-9]+", args.job) else job_id(args.job)
        if not target:
            raise ValueError("需要 JobsDB 岗位 URL 或编号")
        db = storage.initialize(args.data_dir)
        with run_lock(db.parent), closing(ledger.connect_writer(db)) as conn:
            config = db.parent / "delivery.json"
            document = configured_document(read_json(config)) if config.exists() else None
            read_resume(args.resume)
            with JobsDBSource(target, db.parent, allow_submit=args.submit) as source, redirect_stdout(sys.stderr):
                result = run_delivery(conn, platform="jobsdb", platform_job_id=target,
                                      filename=args.resume.name, resume_bytes=lambda: read_resume(args.resume),
                                      answers=validate_answers(read_json(args.answers)), source=source,
                                      existing_document=document)
        code = 0 if result["status"] in ("SUBMITTED", "SKIPPED") else 1
    except Exception as exc:
        code = 2 if isinstance(exc, RunLocked) else 1
        result = dict(status="ERROR", reason=str(exc), claims=[], evidence={})
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
