#!/usr/bin/env python3
"""Observe JobsDB quota debits and capture the visible delivery screen."""

import argparse
import base64
import ctypes
import fcntl
import json
import math
import os
import re
import signal
import sqlite3
import struct
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from threading import Event
from time import monotonic
from typing import NamedTuple
from urllib.parse import urlsplit

from curl_cffi import CurlError
from curl_cffi.requests import Session
from playwright.sync_api import Error as PlaywrightError, sync_playwright

# Running the file directly puts tools/, rather than the checkout, on sys.path.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobpilot.jobsdb_url import platform_job_id

ACTIONS = ("upload", "apply")
PLATFORM_PATH = "/platforms/jobsdb"
SGT = timezone(timedelta(hours=8))
CDP_ERRORS = (CurlError, RuntimeError, ValueError, KeyError)
SCREEN_ERRORS = (OSError, RuntimeError, subprocess.SubprocessError)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class Change(NamedTuple):
    action: str
    before: int
    after: int


def open_ledger(data_dir):
    db_uri = (data_dir / "jobpilot.sqlite3").resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True, autocommit=True, timeout=1)
    conn.row_factory = sqlite3.Row
    return conn


def read_authorizations(conn):
    rows = conn.execute("""
        SELECT action, max_outbound, used_outbound, expires_at,
               datetime(expires_at, 'unixepoch') AS expires_utc,
               CASE WHEN expires_at > unixepoch()
                    THEN max(0, max_outbound - used_outbound) ELSE 0 END AS remaining
        FROM authorization WHERE platform = 'jobsdb'
    """)
    return {row["action"]: {key: row[key] for key in row.keys() if key != "action"} for row in rows}


def detect_changes(previous, current):
    changes = []
    for action in ACTIONS:
        before = previous.get(action, {}).get("used_outbound", 0)
        after = current.get(action, {}).get("used_outbound", 0)
        if after > before:
            changes.append(Change(action, before, after))
    return changes


def image_names(action, poll, *, capture, with_vacancy=False):
    sources = {}
    if capture != "none":
        sources["platform"] = "screen" if capture == "screen" else action
    sources["local_platform"] = "local-platform"
    if with_vacancy:
        sources["local_vacancy"] = "local-vacancy"
    return {
        f"{source}_{phase}": f"{prefix}-{poll}-{phase}.png"
        for source, prefix in sources.items()
        for phase in ("before", "after")
    }


def timeline_row(change, poll, timestamp, files, job=None, *, capture):
    return {
        "timestamp": timestamp.astimezone(SGT).isoformat(timespec="milliseconds"),
        "action": change.action,
        "poll": poll,
        "used_before": change.before,
        "used_after": change.after,
        "delta": change.after - change.before,
        "files": files,
        "capture": capture,
        "job": job,
        "method": "rolling-cache",
    }


def save_changes(out, timeline, changes, poll, timestamp, before, after, job, *, capture):
    saved = set()
    missing = []
    for change in changes:
        files = []
        if capture == "none":
            missing.extend(f"{change.action} #{poll} platform_{phase}" for phase in ("before", "after"))
        names = image_names(change.action, poll, capture=capture, with_vacancy=job is not None)
        for key, name in names.items():
            source, phase = key.rsplit("_", 1)
            image = (before if phase == "before" else after).get(source)
            if image is None:
                missing.append(f"{change.action} #{poll} {name}")
                continue
            if name not in saved:
                with (out / name).open("xb") as screenshot:
                    screenshot.write(image)
                saved.add(name)
            files.append(name)
        timeline.write(json.dumps(timeline_row(change, poll, timestamp, files, job, capture=capture)) + "\n")
        timeline.flush()
    return sorted(saved), missing


def loopback_url(url, *, scheme="http"):
    parts = urlsplit(url)
    if (parts.scheme != scheme or parts.hostname not in ("127.0.0.1", "localhost", "::1")
            or parts.username is not None or parts.path not in ("", "/")
            or parts.query or parts.fragment):
        raise ValueError(f"需要本机回环 {scheme} 地址")
    return parts.hostname, parts.port


def delivery_target(targets, job):
    candidates = []
    for target in targets:
        url = target.get("url", "")
        if target.get("type") != "page" or urlsplit(url).hostname != "hk.jobsdb.com":
            continue
        number = platform_job_id(url)
        if number and (job is None or number == job):
            candidates.append(target)
    applying = [target for target in candidates
                if re.match(r"/job/[0-9]+/apply(?:/|$)", urlsplit(target["url"]).path)]
    candidates = applying or candidates
    if len(candidates) == 1:
        return candidates[0]
    raise RuntimeError("未识别唯一 JobsDB 投递标签")


def attach_tab(session, endpoint, select_target):
    host, port = loopback_url(endpoint)
    reply = session.get(endpoint.rstrip("/") + "/json/list", timeout=0.5, allow_redirects=False)
    if reply.status_code != 200:
        raise RuntimeError(f"CDP 标签列表 HTTP {reply.status_code}")
    targets = reply.json()
    if not isinstance(targets, list) or any(
        not isinstance(target, dict) or not isinstance(target.get("url"), str) for target in targets
    ):
        raise RuntimeError("CDP 标签列表格式无效")
    url = select_target(targets).get("webSocketDebuggerUrl")
    if not isinstance(url, str):
        raise RuntimeError("CDP 标签缺少 WebSocket 地址")
    parts = urlsplit(url)
    if ((parts.hostname, parts.port) != (host, port)
            or not re.fullmatch(r"/devtools/page/[a-fA-F0-9]+", parts.path)):
        raise RuntimeError("CDP 标签地址与监听端口不一致")
    loopback_url(parts._replace(path="").geturl(), scheme="ws")
    return session.ws_connect(url, timeout=0.5, allow_redirects=False, max_message_size=32 * 1024**2)


def capture_cdp(socket):
    socket.send_json({"id": 1, "method": "Page.captureScreenshot", "params": {"format": "png"}}, timeout=1)
    reply = socket.recv_json(timeout=2)
    if not isinstance(reply, dict) or reply.get("id") != 1 or not isinstance(reply.get("result"), dict):
        raise RuntimeError("Page.captureScreenshot 未返回画面")
    data = reply["result"].get("data")
    if not isinstance(data, str):
        raise RuntimeError("Page.captureScreenshot 未返回画面数据")
    image = base64.b64decode(data, validate=True)
    if not image.startswith(PNG_SIGNATURE):
        raise RuntimeError("Page.captureScreenshot 未返回 PNG")
    return image


class DeliveryCapture:
    def __init__(self, session, endpoint, job):
        self.session = session
        self.endpoint = endpoint
        self.job = job
        self.socket = None

    def close(self):
        if self.socket is not None:
            self.socket.terminate()
            self.socket = None

    def capture(self):
        if not self.endpoint:
            return None
        try:
            if self.socket is None:
                self.socket = attach_tab(self.session, self.endpoint,
                                         lambda targets: delivery_target(targets, self.job))
            return capture_cdp(self.socket)
        except CDP_ERRORS as error:
            self.endpoint = None
            self.close()
            print(f"cdp-unavailable: {error}", file=sys.stderr, flush=True)
            return None


def screen_access():
    if sys.platform != "darwin":
        raise RuntimeError("screencapture 仅在 macOS 可用")
    core_graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    # Preflight does not request permission. Launching screencapture itself can.
    preflight = core_graphics.CGPreflightScreenCaptureAccess
    preflight.argtypes = []
    preflight.restype = ctypes.c_bool
    return preflight()


def capture_screen(path):
    try:
        subprocess.run(["/usr/sbin/screencapture", "-x", "-m", "-t", "png", str(path)],
                       check=True, capture_output=True, text=True, timeout=3)
        image = path.read_bytes()
        if len(image) <= 33 or not image.startswith(PNG_SIGNATURE):
            raise RuntimeError("screencapture 未产生有效 PNG")
        return image
    finally:
        path.unlink(missing_ok=True)


def screen_has_content(path):
    # Use the system decoder and sample a small RGB grid to reject blank frames.
    bmp = path.with_suffix(".bmp")
    try:
        subprocess.run(["/usr/bin/sips", "-z", "32", "32", "-s", "format", "bmp", str(path), "--out", str(bmp)],
                       check=True, capture_output=True, text=True, timeout=3)
        data = bmp.read_bytes()
    finally:
        bmp.unlink(missing_ok=True)
    if len(data) < 54 or data[:2] != b"BM":
        return False
    offset, _, width, height, _, bits = struct.unpack_from("<IIiiHH", data, 10)
    if width != 32 or abs(height) != 32 or bits not in (24, 32):
        return False
    stride = bits // 8
    colors = data[offset:offset + 32 * 32 * stride]
    return len(colors) == 32 * 32 * stride and any(
        max(channel) > 16 and max(channel) - min(channel) > 8
        for channel in (colors[index::stride] for index in range(3))
    )


def screen_unavailable(error):
    reason = getattr(error, "stderr", None) or str(error)
    print(f"screen-unavailable: {' '.join(reason.split())}", file=sys.stderr, flush=True)


def probe_screen(path):
    try:
        if not screen_access():
            raise RuntimeError("屏幕录制权限预检 CGPreflightScreenCaptureAccess=false，已跳过抓屏以避免弹窗")
        path.write_bytes(capture_screen(path))
        if not screen_has_content(path):
            raise RuntimeError("sips 32×32 RGB 采样检测到空帧、近黑或近单色画面")
    except SCREEN_ERRORS as error:
        path.unlink(missing_ok=True)
        screen_unavailable(error)
        return False
    print(f"screen-ok: sips 32×32 RGB 采样至少一通道最大值 >16 且极差 >8 {path}", flush=True)
    return True


@contextmanager
def local_pages(chromium, base_url, job=None):
    paths = {"local_platform": PLATFORM_PATH}
    if job is not None:
        paths["local_vacancy"] = f"/vacancies/jobsdb-{job}"
    base = urlsplit(base_url)

    def allow_local_get(route):
        url = urlsplit(route.request.url)
        if route.request.method == "GET" and (url.scheme, url.netloc) == (base.scheme, base.netloc):
            route.continue_()
        else:
            route.abort()

    flags = ["--disable-background-networking", "--no-proxy-server",
             f"--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE {base.hostname}"]
    with chromium.launch(headless=True, handle_sigint=False, args=flags) as browser:
        context = browser.new_context(service_workers="block", viewport={"width": 1280, "height": 900})
        context.route("**/*", allow_local_get)
        context.set_default_timeout(3000)
        yield {key: (context.new_page(), base_url + path) for key, path in paths.items()}


def capture_local(page, url, *, full_page=False):
    response = page.goto(url, wait_until="load")
    if response is None or not response.ok:
        raise RuntimeError(f"{url} HTTP {response.status if response else '无响应'}")
    return page.screenshot(full_page=full_page)


def evidence_dir(data_dir):
    evidence = data_dir / "evidence"
    evidence.mkdir(exist_ok=True)
    stamp = datetime.now(SGT).strftime("%Y%m%dT%H%M%S+0800")
    return Path(mkdtemp(prefix=f"capture-{stamp}-", dir=evidence))


def check(args, conn, chromium, session):
    auth = read_authorizations(conn)
    for action in ACTIONS:
        print(f"{action} {json.dumps(auth.get(action))}", flush=True)
    out = evidence_dir(args.data_dir)
    with local_pages(chromium, args.base_url) as pages:
        local_path = out / "check-local-platform.png"
        local_path.write_bytes(capture_local(*pages["local_platform"], full_page=True))
        print(f"GET {PLATFORM_PATH} 截图 {local_path}", flush=True)

    if args.screen:
        probe_screen(out / "check-screen.png")
    if args.cdp:
        with closing(DeliveryCapture(session, args.cdp, args.job)) as cdp:
            image = cdp.capture()
        if image is not None:
            cdp_path = out / "check-cdp.png"
            cdp_path.write_bytes(image)
            print(f"cdp-ok: {cdp_path}", flush=True)


def watch(args, conn, chromium, session):
    out = args.out if args.out is not None else evidence_dir(args.data_dir)
    out.mkdir(parents=True, exist_ok=True)
    timeline_path = out / "timeline.jsonl"
    if timeline_path.is_symlink():
        raise ValueError("timeline.jsonl 必须是输出目录中的普通文件")
    stop = Event()
    handler = signal.signal(signal.SIGINT, lambda *_: stop.set())
    captured = []
    missing = []
    local_errors = set()
    cdp = DeliveryCapture(session, args.cdp, args.job)
    screen = False

    def sample(pages, screen_path):
        nonlocal screen
        image = cdp.capture()
        capture = "cdp" if image is not None else "none"
        if image is None and screen:
            try:
                image = capture_screen(screen_path)
                capture = "screen"
            except SCREEN_ERRORS as error:
                screen_unavailable(error)
                screen = False
        screenshots = {"platform": image}
        for key, (page, url) in pages.items():
            try:
                screenshots[key] = capture_local(page, url, full_page=key == "local_vacancy")
                local_errors.discard(key)
            except (PlaywrightError, RuntimeError) as error:
                if key not in local_errors:
                    print(f"{key}-unavailable {error}", file=sys.stderr, flush=True)
                    local_errors.add(key)
        return capture, screenshots

    try:
        with (timeline_path.open("a+", encoding="utf-8") as timeline,
              local_pages(chromium, args.base_url, args.job) as pages,
              TemporaryDirectory(prefix=".screen-", dir=out) as scratch):
            fcntl.flock(timeline, fcntl.LOCK_EX | fcntl.LOCK_NB)
            timeline.seek(0)
            poll = max((json.loads(line)["poll"] for line in timeline), default=0)
            for path in out.glob("*-*-*.png"):
                match = re.fullmatch(r"(?:screen|upload|apply|local-platform|local-vacancy)-(\d+)-(?:before|after)\.png",
                                     path.name)
                if match:
                    poll = max(poll, int(match[1]))
            screen_path = Path(scratch) / "screen.png"
            if args.screen:
                screen = probe_screen(screen_path)
            started = monotonic()
            previous = read_authorizations(conn)
            before_capture, before = sample(pages, screen_path)
            print(f"watch 已启动 {timeline_path}", flush=True)
            while not stop.wait(max(0, args.interval - (monotonic() - started))):
                started = monotonic()
                poll += 1
                current = read_authorizations(conn)
                timestamp = datetime.now(SGT)
                changes = detect_changes(previous, current)
                capture, after = sample(pages, screen_path)
                if changes:
                    if before_capture != capture:
                        before.pop("platform", None)
                    saved, absent = save_changes(out, timeline, changes, poll, timestamp, before, after,
                                                 args.job, capture=capture)
                    captured.extend(saved)
                    missing.extend(absent)
                previous, before, before_capture = current, after, capture
    finally:
        cdp.close()
        signal.signal(signal.SIGINT, handler)
        print(f"已抓图 {len(captured)} 张", flush=True)
        for name in captured:
            print(name, flush=True)
        print(f"缺失项 {len(missing)}", flush=True)
        for item in missing:
            print(item, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--watch", action="store_true")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:5055")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--cdp")
    parser.add_argument("--screen", action=argparse.BooleanOptionalAction, default=True,
                        help="使用 macOS 主屏截图（默认开启）")
    parser.add_argument("--job")
    parser.add_argument("--interval", type=float, default=0.2)
    args = parser.parse_args()
    args.data_dir = args.data_dir.expanduser().resolve()
    args.base_url = args.base_url.rstrip("/")
    try:
        loopback_url(args.base_url)
    except ValueError as error:
        parser.error(f"--base-url {error}")
    if args.out is not None:
        args.out = args.out.expanduser().resolve()
        if not args.out.is_relative_to(args.data_dir):
            parser.error("--out 必须在 --data-dir 内")
    if args.job is not None and not re.fullmatch(r"[0-9]+", args.job):
        parser.error("--job 需要数字岗位编号")
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval 需要正数秒数")

    os.umask(0o077)
    try:
        with closing(open_ledger(args.data_dir)) as conn, sync_playwright() as pw, Session(trust_env=False) as session:
            (check if args.check else watch)(args, conn, pw.chromium, session)
    except (*CDP_ERRORS, OSError, PlaywrightError, sqlite3.Error, StopIteration) as error:
        print(f"jobsdb_capture: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
