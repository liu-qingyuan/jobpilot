import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import storage
from .facts import GROUPS, import_facts


def main(argv=None):
    parser = argparse.ArgumentParser(description="从本地 JSON 导入公共资料")
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import")
    importer.add_argument("file", type=Path)
    importer.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        with closing(storage.connect(storage.initialize(args.data_dir))) as conn:
            counts = import_facts(conn, args.file)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        print(f"导入失败：{error}", file=sys.stderr)
        return 2

    for group, title in GROUPS.items():
        print(f"{title}：{counts[group]} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
