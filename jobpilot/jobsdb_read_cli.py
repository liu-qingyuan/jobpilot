"""JobsDB 只读命令。人工断点可保留窗口，其余情况回收本次启动的 Chrome。"""

import argparse
import asyncio
import json
import signal
from asyncio import sleep
from dataclasses import asdict
from functools import partial
from math import isfinite
from pathlib import Path
from time import monotonic

from .jobsdb_live import DEFAULT_WAIT, LIST_URL, Summary, error_details, run_browser, validate


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


async def _read_round(read):
    try:
        return await read()
    except Exception as exc:
        return Summary(status="error", reason=error_details(exc))


async def _run_loop(read, interval):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    handlers = {}
    stopped_by = None
    completed = 0

    def stop(signum):
        nonlocal stopped_by
        if stopped_by is None:
            stopped_by = signum
            task.cancel()

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous = signal.getsignal(signum)
            loop.add_signal_handler(signum, partial(stop, signum))
            handlers[signum] = previous
        while True:
            started = monotonic()
            result = await _read_round(read)
            completed += 1
            elapsed = monotonic() - started
            challenge = "是" if result.encountered_challenge else "否"
            reason = " · " + " ".join(result.reason.split()) if result.reason else ""
            print(f"第 {completed} 轮 · 读取 {result.read} · 新增 {result.inserted} · 遇到验证 {challenge} · "
                  f"耗时 {elapsed:.1f} 秒 · {result.status}{reason}", flush=True)
            if result.encountered_login and result.status != "ok":
                print("本轮遇到登录墙，请人工登录 JobsDB 后继续。", flush=True)
            await sleep(interval)
    except asyncio.CancelledError:
        if stopped_by is None:
            raise
    finally:
        for signum, previous in handlers.items():
            loop.remove_signal_handler(signum)
            signal.signal(signum, previous)
    print(f"收到 {stopped_by.name}，已退出循环，完成 {completed} 轮。", flush=True)


def main(argv=None):
    parser = Parser(allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--url", default=LIST_URL)
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--wait", type=int, default=DEFAULT_WAIT, help="整轮人工等待秒数（60–900，默认 600）")
    parser.add_argument("--no-wait", action="store_true", help="到达人工处理断点时立即结束本轮，单轮模式保留窗口")
    parser.add_argument("--every", type=float, metavar="MINUTES", help="循环搜岗，每轮结束后等待指定分钟数")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--launch", action="store_true", help="启动或复用专用直连 Chrome（默认）")
    modes.add_argument("--attach", metavar="URL", help="接管已启动的专用 Chrome，例如 http://127.0.0.1:9222")
    try:
        args = parser.parse_args(argv)
        validate(args.url, args.limit, args.seconds, args.wait)
        read = partial(run_browser, args.data_dir, args.url, args.limit, args.seconds,
                       wait_seconds=args.wait, no_wait=args.no_wait, attach=args.attach)
        if args.every is not None:
            interval = args.every * 60
            if not isfinite(interval) or interval <= 0:
                raise ValueError("--every 需要正的有限分钟数。")
            asyncio.run(_run_loop(partial(read, keep_window_on_stop=False), interval))
            return 0
        result = asyncio.run(_read_round(read))
    except Exception as exc:
        result = Summary(status="error", reason=error_details(exc))
    summary = asdict(result)
    summary.pop("encountered_challenge")
    summary.pop("encountered_login")
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return 0 if result.status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
