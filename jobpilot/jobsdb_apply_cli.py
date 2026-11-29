"""JobsDB 单岗投递命令。"""

import argparse
import json
import os
import re
import stat
from contextlib import closing
from pathlib import Path

from . import ledger, storage
from .jobsdb_apply import JobsDBSource, RunLocked, job_id, run_delivery, run_lock


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("答案含重复字段")
        obj[key] = value
    return obj


def _answers(path):
    obj = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(obj, dict):
        raise ValueError("答案必须是 JSON 对象")
    for question, value in obj.items():
        labels = value if isinstance(value, list) else [value]
        if (not question.strip() or not labels
                or not all(isinstance(label, str) and label.strip() for label in labels)
                or len(set(labels)) != len(labels)):
            raise ValueError("问题名或答案选值无效")
    return obj


def _resume(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("简历必须是常规文件")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


def main(argv=None):
    parser = _Parser(allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--resume", type=Path, required=True)
    parser.add_argument("--answers", type=Path, required=True)
    try:
        args = parser.parse_args(argv)
        target = args.job if re.fullmatch("[0-9]+", args.job) else job_id(args.job)
        if not target:
            raise ValueError("需要 JobsDB 岗位 URL 或编号")
        db = storage.initialize(args.data_dir)
        with run_lock(db.parent), closing(ledger.connect_writer(db)) as conn:
            _resume(args.resume)
            result = run_delivery(conn, platform="jobsdb", platform_job_id=target,
                                  filename=args.resume.name, resume_bytes=lambda: _resume(args.resume),
                                  answers=_answers(args.answers), source=JobsDBSource(target))
        code = 0 if result["status"] in ("SUBMITTED", "SKIPPED") else 1
    except Exception as exc:
        code = 2 if isinstance(exc, RunLocked) else 1
        result = dict(status="ERROR", reason=str(exc), claims=[], evidence={})
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
