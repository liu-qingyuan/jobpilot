"""JobsDB 只读命令。浏览器进程在人工等待超时后可继续持有原窗口。"""

import argparse
import asyncio
import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from .jobsdb_live import DEFAULT_WAIT, LIST_URL, Summary, run_browser, validate


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def report(summary):
    print(json.dumps(asdict(summary), ensure_ascii=False), flush=True)


def browser_worker():
    data_dir, url, limit, seconds, wait = sys.argv[1:]
    try:
        result = asyncio.run(run_browser(Path(data_dir), url, int(limit), int(seconds), report, wait_seconds=int(wait)))
    except Exception as exc:
        result = Summary(status="error", reason=str(exc))
    if not result.keep_window:
        report(result)


def main(argv=None):
    parser = Parser(allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--url", default=LIST_URL)
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--wait", type=int, default=DEFAULT_WAIT, help="整轮人工等待秒数（60–900，默认 600）")
    try:
        args = parser.parse_args(argv)
        validate(args.url, args.limit, args.seconds, args.wait)
        # 单独的窗口所有者让 CLI 能按时退出，同时保留用户正在操作的同一标签页。
        worker = subprocess.Popen(
            [sys.executable, "-c", "from jobpilot.jobsdb_read_cli import browser_worker; browser_worker()",
             str(args.data_dir), args.url, str(args.limit), str(args.seconds), str(args.wait)],
            start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True,
        )
        try:
            for line in worker.stdout:
                print(line, end="", flush=True)
                if line.startswith("{"):
                    summary = json.loads(line)
                    if not summary["keep_window"]:
                        worker.wait()
                    return 0 if summary["status"] == "ok" else 1
            raise RuntimeError(f"浏览器进程未返回读取结果（退出码 {worker.wait()}）。")
        except BaseException:
            worker.terminate()
            worker.wait()
            raise
        finally:
            worker.stdout.close()
    except Exception as exc:
        report(Summary(status="error", reason=str(exc)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
