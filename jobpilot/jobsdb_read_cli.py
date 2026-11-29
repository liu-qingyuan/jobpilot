"""JobsDB 只读命令。浏览器进程在人工等待超时后可继续持有原窗口。"""

import argparse
import asyncio
import json
from dataclasses import asdict
from pathlib import Path

from .jobsdb_live import DEFAULT_WAIT, LIST_URL, Summary, run_browser, validate


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def main(argv=None):
    parser = Parser(allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--url", default=LIST_URL)
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--wait", type=int, default=DEFAULT_WAIT, help="整轮人工等待秒数（60–900，默认 600）")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--launch", action="store_true", help="启动或复用专用直连 Chrome（默认）")
    modes.add_argument("--attach", metavar="URL", help="接管已启动的专用 Chrome，例如 http://127.0.0.1:9222")
    try:
        args = parser.parse_args(argv)
        validate(args.url, args.limit, args.seconds, args.wait)
        result = asyncio.run(run_browser(args.data_dir, args.url, args.limit, args.seconds,
                                         wait_seconds=args.wait, attach=args.attach))
    except Exception as exc:
        result = Summary(status="error", reason=str(exc))
    print(json.dumps(asdict(result), ensure_ascii=False), flush=True)
    return 0 if result.status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
