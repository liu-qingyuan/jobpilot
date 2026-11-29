"""From the repository root, run `python -m jobpilot --data-dir /path/to/local-data`."""

from argparse import ArgumentParser
from pathlib import Path

from . import create_app


def main():
    parser = ArgumentParser(description="启动本机只读求职工作台")
    parser.add_argument("--data-dir", required=True, type=Path, help="本机 SQLite 数据目录")
    parser.add_argument("--port", default=5000, type=int, help="回环地址监听端口")
    args = parser.parse_args()
    create_app(args.data_dir).run(
        host="127.0.0.1", port=args.port, debug=False, use_reloader=False
    )


if __name__ == "__main__":
    main()
