"""本机 Codex CLI 的连接状态与单次补全。"""

import argparse
import json
from pathlib import Path

from .ai_provider import CodexProvider, ProviderError


class _UsageError(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _UsageError(message)


def main(argv=None):
    parser = _Parser(allow_abbrev=False, description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    for command, description in (
        ("status", "查看 Codex CLI 路径、版本与登录态"),
        ("complete", "执行一次文本补全"),
    ):
        subcommand = subcommands.add_parser(command, help=description, allow_abbrev=False)
        subcommand.add_argument("--data-dir", type=Path, required=True)
        if command == "complete":
            subcommand.add_argument("--prompt", required=True)

    try:
        args = parser.parse_args(argv)
        provider = CodexProvider(args.data_dir)
        if args.command == "status":
            result = provider.status()
        else:
            text = provider.complete([{"role": "user", "content": args.prompt}])
            result = {"status": "COMPLETED", "text": text}
        code = 0
    except (_UsageError, ProviderError) as error:
        result = {"status": "ERROR", "reason": str(error)}
        code = 1
    except KeyboardInterrupt:
        result = {"status": "ERROR", "reason": "Codex 命令已取消"}
        code = 1

    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
