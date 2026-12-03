"""JobsDB 单岗投递命令。"""

import argparse
import json
import re
import sys
from contextlib import closing, redirect_stdout
from functools import partial
from pathlib import Path

from . import ledger, storage
from .jobsdb_delivery import WAIT_FORM_SECONDS, JobsDBSource
from .jobsdb_stealth import close_stale_profile
from .jobsdb_apply import (RunLocked, configured_document, delivery_state, has_pending_upload, job_id, read_json,
                           read_resume, run_delivery, run_lock, skipped_delivery, validate_answers)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    parser = _Parser(allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--resume", type=Path)
    parser.add_argument("--answers", type=Path)
    parser.add_argument("--wait-form", type=float, metavar="SECONDS",
                        help=f"申请步骤等待秒数，默认 {WAIT_FORM_SECONDS}")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reconcile-only", type=int, metavar="ATTEMPT_ID", help="只读复核指定投递记录")
    mode.add_argument("--repair-uploads", action="store_true", help="为已有未取证的材料占位补证后继续投递")
    mode.add_argument("--submit", action="store_true", help="兼容参数；投递默认提交一次申请")
    mode.add_argument("--score-only", action="store_true", help="仅执行并保存门控评审，不上传简历或提交申请")
    try:
        args = parser.parse_args(argv)
        target = args.job if re.fullmatch("[0-9]+", args.job) else job_id(args.job)
        if not target:
            raise ValueError("需要 JobsDB 岗位 URL 或编号")
        db = storage.initialize(args.data_dir)
        with run_lock(db.parent), closing(ledger.connect_writer(db)) as conn:
            key = dict(platform="jobsdb", platform_job_id=target)
            if args.reconcile_only is not None:
                stopped_sources = {"job_gate": "门控", "job_answer": "问卷"}
                for attempt in ledger.attempt_history(conn, **key):
                    if attempt["id"] == args.reconcile_only:
                        category = stopped_sources.get((attempt["detail"] or {}).get("source"))
                        if category:
                            raise ValueError(f"{category}停手记录不能对账")
                        break
            state = delivery_state(conn, **key)
            result = skipped_delivery(state)
            if result is None:
                input_error = None
                previous = None
                if args.reconcile_only is not None:
                    previous = next((a for a in state["attempts"] if a["id"] == args.reconcile_only), None)
                    if previous is None:
                        raise ValueError("该岗位没有可对账的投递记录")
                    detail = previous["detail"] or {}
                    upload = state["evidence"].get("upload", {})
                    filename = detail.get("filename") or upload.get("filename", "")
                    document = detail.get("platform_ref") or upload.get("platform_ref")
                    resume, answers = b"", {}
                else:
                    if args.resume is None or (not args.score_only and args.answers is None):
                        raise ValueError("仅评分需要 --resume" if args.score_only else "投递需要 --resume 和 --answers")
                    filename, resume = args.resume.name, partial(read_resume, args.resume)
                    document, answers = None, {}
                    if not args.score_only:
                        try:
                            config = db.parent / "delivery.json"
                            document = configured_document(read_json(config)) if config.exists() else None
                            answers = validate_answers(read_json(args.answers))
                        except (OSError, ValueError, RecursionError) as exc:
                            input_error = exc
                source_options = {} if args.wait_form is None else {"wait_form_seconds": args.wait_form}
                with redirect_stdout(sys.stderr), JobsDBSource(target, db.parent, **source_options) as source:
                    if (not args.score_only and input_error is None
                            and (not args.repair_uploads or has_pending_upload(state))):
                        close_stale_profile(db.parent)
                    result = run_delivery(conn, platform="jobsdb", platform_job_id=target, filename=filename,
                                          resume_bytes=resume, answers=answers, source=source,
                                          existing_document=document, reconcile_attempt=previous,
                                          input_error=input_error, score_only=args.score_only,
                                          repair_uploads=args.repair_uploads)
        code = 0 if result["status"] in ("SUBMITTED", "SKIPPED", "SCORED") else 1
    except Exception as exc:
        code = 2 if isinstance(exc, RunLocked) else 1
        result = dict(status="ERROR", reason=str(exc), attempt=None, claims=[], evidence={})
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
