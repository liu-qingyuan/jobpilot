"""将 JobsDB 账户的简历清单同步到本机。"""

import asyncio
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from .jobsdb_documents import sync_documents
from .jobsdb_live import DEFAULT_WAIT, StopRead
from .jobsdb_read_cli import Parser


def main(argv=None):
    parser = Parser(allow_abbrev=False)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--wait", default=DEFAULT_WAIT, type=int, help="人工等待秒数（60–900，默认 600）")
    items = []
    try:
        args = parser.parse_args(argv)
        if not 60 <= args.wait <= 900:
            raise ValueError("人工等待秒数须在 60–900。")
        with redirect_stdout(sys.stderr):
            items = asyncio.run(sync_documents(args.data_dir, args.wait))
        status, reason = "ok", ""
    except StopRead as exc:
        status, reason = "stopped", str(exc)
    except Exception as exc:
        status, reason = "error", str(exc)
    print(json.dumps(dict(status=status, count=len(items), items=items, reason=reason), ensure_ascii=False))
    return int(status != "ok")


if __name__ == "__main__":
    raise SystemExit(main())
