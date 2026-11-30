"""Explicit JobsDB account résumé actions. The caller holds the delivery lock."""

import fcntl
import json
import os
import re
import shutil
import stat
from collections import deque
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from time import monotonic

from . import jobsdb_documents, jobsdb_stealth, storage
from .jobsdb_live import CHALLENGE, Page
from .profile import MAX_RESUME_BYTES, READ_FILE_FLAGS, _validate_resume_name, _validate_resume_upload_name

RESUME_LIMIT = 10
ACTION_LOG = "resume-actions.jsonl"
BACKUP_DIR = "resume-backups"
DRAWER = '[data-automation="resume-form-drawer"]'
LIST = '[data-automation="resume-item-list"]'
UPLOAD = '[data-automation="resume-upload"]'
MENU = '[role="menu"]:visible'
CONFIRM_DIALOG = f'[role="dialog"]:visible:not({DRAWER}):not(:has({DRAWER}))'
CONFIRM_BUTTON = re.compile(r"^(?:Delete|Yes|Confirm|删除)$", re.IGNORECASE)
DELETE_PROMPT = (
    r"(?i:(?:(?:are you sure you want to|do you want to)\s+)?"
    r"(?:delete|remove)(?:\s+(?:(?:the|this)\s+)?r[eé]sum[eé])?\s+)"
    r"|(?:确定|確定|确认|確認|要)?(?:删除|刪除)(?:(?:这份|這份|该|該)?简历|(?:這份|該)?簡歷)?\s*"
)
POLL_SECONDS = 30
CLICK_TIMEOUT = 5000
MIME_TYPES = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".rtf": "application/rtf",
}
ACTION_LABELS = {"upload": "上传", "download": "下载备份", "delete": "删除"}


class ResumeActionError(Exception):
    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


@contextmanager
def _audit(directory, action, document, name):
    record = dict(at=datetime.now(UTC).isoformat(timespec="seconds"), platform="jobsdb",
                  action=action, document=document, name=name, result="failed", backup="", detail="")
    try:
        fd = os.open(directory / ACTION_LOG, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError("日志必须是常规文件")
    except OSError:
        raise ResumeActionError("无法打开简历操作日志") from None

    try:
        yield record
    except Exception as exc:
        label = ACTION_LABELS[action]
        detail = str(exc) if isinstance(exc, ResumeActionError) else f"无法完成 JobsDB 简历{label}，请检查页面及本机目录"
        if record["result"] == "unknown":
            detail = f"{label}结果未明，请先到 JobsDB 核对。{detail}"
        record["detail"] = detail
        status = exc.status if isinstance(exc, ResumeActionError) else None
        raise ResumeActionError(detail, status=status) from None
    else:
        record.update(result="ok", detail="已核对")
    finally:
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                size = os.fstat(fd).st_size
                if size and os.pread(fd, 1, size - 1) != b"\n":
                    stream.write("\n")
                stream.write(json.dumps(record, ensure_ascii=True) + "\n")
        except OSError:
            raise ResumeActionError("无法写入简历操作日志，请先核对本次操作结果") from None


def recent_actions(directory, limit=10):
    """Return newest records first, skipping malformed lines."""
    if limit <= 0:
        return []
    recent = deque(maxlen=limit)
    try:
        fd = os.open(Path(directory) / ACTION_LOG, READ_FILE_FLAGS)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return []
            fcntl.flock(stream, fcntl.LOCK_SH)
            for line in stream:
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if (isinstance(record, dict) and record.get("platform") == "jobsdb"
                        and all(isinstance(record.get(key), str)
                                for key in ("at", "action", "document", "name", "result", "backup", "detail"))
                        and record["action"] in ACTION_LABELS and record["result"] in ("ok", "failed", "unknown")):
                    recent.append(record)
    except OSError:
        return []
    return list(reversed(recent))


def _poll(page):
    deadline = monotonic() + POLL_SECONDS
    while True:
        yield
        if monotonic() >= deadline:
            return
        page.wait_for_timeout(250)


def _snapshot(page, response=None):
    html = page.content()
    reason = Page(page.url, html, response.status if response else 200,
                  challenge=bool(response and response.headers.get("cf-mitigated") == "challenge")).stop_reason()
    if reason:
        raise ResumeActionError(reason)
    if page.url != jobsdb_documents.RESUME_URL:
        raise ResumeActionError("未返回 JobsDB 账户简历库")
    drawer = page.locator(f"{DRAWER}:visible")
    if drawer.count() != 1 or drawer.locator(LIST).count() != 1:
        return None
    try:
        return jobsdb_documents.parse_documents(html)
    except ValueError:
        # The card and management list can update on different renders.
        return None


@contextmanager
def _library(directory, browser_factory):
    with (browser_factory or jobsdb_stealth.Browser)(directory) as browser:
        try:
            page = browser.start()
        except Exception as exc:
            if "资料正被占用" in str(exc) or re.search(r"ProcessSingleton|SingletonLock|profile.*in use", str(exc), re.I):
                raise ResumeActionError("浏览器资料正被占用，请先关闭 JobsDB 专用 Chrome 窗口", status=409) from None
            raise ResumeActionError("无法打开 JobsDB 专用 Chrome", status=400) from None
        response = page.goto(jobsdb_documents.RESUME_URL, wait_until="domcontentloaded", timeout=30000)
        solved = False
        for _ in _poll(page):
            try:
                items = _snapshot(page, response)
            except ResumeActionError as exc:
                if str(exc) != CHALLENGE or solved:
                    raise
                try:
                    browser.solve(page)
                except Exception:
                    raise ResumeActionError(CHALLENGE) from None
                solved = True
                response = None
                continue
            if items is not None:
                yield page, items
                return
        raise ResumeActionError("未能核对 JobsDB 简历管理列表")


def _save_snapshot(database, items):
    with closing(storage.connect(database)) as db:
        jobsdb_documents.replace_snapshot(db, items)


def _check_capacity(count):
    if count >= RESUME_LIMIT:
        raise ResumeActionError("JobsDB 简历库已满，请先删除一份", status=409)


def upload(data_dir, name, contents, *, browser_factory=None) -> dict:
    directory = Path(data_dir).resolve()
    database = directory / "jobpilot.sqlite3"
    with _audit(directory, "upload", "", name) as record:
        with closing(storage.connect(database, read_only=True)) as db:
            _check_capacity(db.execute("SELECT count(*) FROM jobsdb_document").fetchone()[0])
        try:
            _validate_resume_upload_name(name)
        except ValueError as exc:
            raise ResumeActionError(str(exc)) from None
        if len(contents) > MAX_RESUME_BYTES:
            raise ResumeActionError("单份简历不能超过 5 MiB")
        mime = MIME_TYPES[Path(name).suffix.lower()]
        with _library(directory, browser_factory) as (page, before):
            _check_capacity(len(before))
            if any(doc["name"] == name for doc in before):
                raise ResumeActionError("JobsDB 已有同名简历，无法识别新的上传结果")
            field = page.locator(UPLOAD)
            if field.count() != 1:
                raise ResumeActionError("无法定位唯一的 JobsDB 简历上传框")
            record["result"] = "unknown"
            field.set_input_files(dict(name=name, buffer=contents, mimeType=mime), timeout=CLICK_TIMEOUT)
            added, items = _uploaded_document(page, before, name)
            record["document"] = added
        _save_snapshot(database, items)
        return dict(document=added, items=items)


def _uploaded_document(page, before, name):
    old = {doc["id"].lower(): doc["name"] for doc in before}
    for _ in _poll(page):
        items = _snapshot(page)
        if items is None:
            continue
        current = {doc["id"].lower(): doc["name"] for doc in items}
        added = [doc for doc in items if doc["id"].lower() not in old]
        matches = [doc for doc in items if doc["name"] == name]
        if len(added) > 1 or len(matches) > 1 or any(current.get(uid) != filename for uid, filename in old.items()):
            raise ResumeActionError("管理列表有同名或多项变动")
        if added:
            if len(matches) != 1 or added[0] != matches[0]:
                raise ResumeActionError("新增简历的文件名无法核对")
            return added[0]["id"], items
    raise ResumeActionError("等待新增简历超时")


def _check_target(items, document, name):
    if not jobsdb_documents.UUID.fullmatch(document):
        raise ResumeActionError("简历 UUID 无效")
    matches = [(item["id"], item["name"]) for item in items or ()
               if item["id"].lower() == document.lower() or item["name"] == name]
    if matches != [(document, name)]:
        raise ResumeActionError("JobsDB 简历 UUID 和文件名无法唯一核对")


def _menu_item(page, document, name, action):
    _check_target(_snapshot(page), document, name)
    # String values in CSS attribute selectors require escaping quotes, backslashes and newlines.
    safe_label = re.sub(r'[\x00-\x1f\x7f"\\]', lambda match: f"\\{ord(match[0]):x} ", f"Options for {name}")
    selector = f'button[aria-label="{safe_label}"]'
    listing = page.locator(f"{DRAWER}:visible {LIST}")
    row = listing.locator(f'[data-automation="resume-item-{document}"]')
    button = row.locator(selector)
    menu = page.locator(MENU)
    if listing.locator(selector).count() != 1 or row.count() != 1 or button.count() != 1 or menu.count():
        raise ResumeActionError("无法唯一定位该简历的操作菜单")
    trigger = button.element_handle(timeout=CLICK_TIMEOUT)
    trigger.click(timeout=CLICK_TIMEOUT)
    menu.wait_for(timeout=CLICK_TIMEOUT)
    opened = menu.element_handle(timeout=CLICK_TIMEOUT)
    _check_target(_snapshot(page), document, name)
    item = menu.get_by_role("menuitem", name=action, exact=True)
    if menu.count() != 1 or item.count() != 1:
        raise ResumeActionError(f"无法唯一定位简历菜单的 {action} 操作")
    action_button = item.element_handle(timeout=CLICK_TIMEOUT)
    if not action_button.evaluate(
        r"""(item, {menu, trigger}) => {
            if (!trigger.isConnected || !menu.contains(item) || !item.matches('button[role="menuitem"]')) return false;
            const row = trigger.closest('li');
            const menuRow = menu.closest('[data-automation="resume-item-list"] li');
            const controls = (trigger.getAttribute('aria-controls') || '').trim().split(/\s+/);
            const labels = (menu.getAttribute('aria-labelledby') || '').trim().split(/\s+/);
            if ((menuRow && menuRow !== row) || trigger.getAttribute('aria-expanded') === 'false') return false;
            for (const id of labels) {
                const label = document.getElementById(id);
                if (label?.matches('button[aria-label^="Options for "]') && label !== trigger) return false;
            }
            if (menuRow) return true;
            if (controls[0]) return Boolean(menu.id && controls.includes(menu.id));
            return Boolean(trigger.id && labels.includes(trigger.id));
        }""",
        {"menu": opened, "trigger": trigger},
    ):
        raise ResumeActionError("无法确认操作菜单属于指定简历")
    return action_button


def _save_download(download, folder, filename):
    source_fd = os.open(download.path(), READ_FILE_FLAGS)
    try:
        info = os.fstat(source_fd)
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise ResumeActionError("下载的简历为空或不是常规文件")
        temporary = f".download-{token_hex(12)}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, "wb") as output, os.fdopen(source_fd, "rb", closefd=False) as source:
                shutil.copyfileobj(source, output)
                if not output.tell():
                    raise ResumeActionError("下载的简历为空")
                output.flush()
                os.fsync(output.fileno())
            os.link(temporary, filename, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=folder)
    finally:
        os.close(source_fd)


def _download(page, directory, document, name):
    try:
        _validate_resume_name(name)
    except ValueError as exc:
        raise ResumeActionError(str(exc)) from None
    path = directory / BACKUP_DIR
    path.mkdir(mode=0o700, exist_ok=True)
    folder = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        item = _menu_item(page, document, name, "Download")
        with page.expect_download(timeout=30000) as pending:
            item.click(timeout=CLICK_TIMEOUT)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        filename = f"{timestamp}-{name}"
        _save_download(pending.value, folder, filename)
        return path / filename
    finally:
        os.close(folder)


def backup(data_dir, document, name, *, browser_factory=None) -> Path:
    directory = Path(data_dir).resolve()
    with _audit(directory, "download", document, name) as record:
        with _library(directory, browser_factory) as (page, _):
            saved = _download(page, directory, document, name)
            record["backup"] = str(saved.relative_to(directory))
        return saved


def delete(data_dir, document, name, *, backup=True, browser_factory=None) -> dict:
    directory = Path(data_dir).resolve()
    with _audit(directory, "delete", document, name) as record:
        with _library(directory, browser_factory) as (page, before):
            _check_target(before, document, name)
            if backup:
                with _audit(directory, "download", document, name) as download_record:
                    saved = _download(page, directory, document, name)
                    record["backup"] = download_record["backup"] = str(saved.relative_to(directory))
            confirm = page.locator(CONFIRM_DIALOG)
            if confirm.count():
                raise ResumeActionError("已有打开的对话框，请先关闭")
            item = _menu_item(page, document, name, "Delete")
            record["result"] = "unknown"
            item.click(timeout=CLICK_TIMEOUT)
            items = _deleted_snapshot(page, confirm, document, name)
        _save_snapshot(directory / "jobpilot.sqlite3", items)
        return dict(document=document, items=items, backup=record["backup"])


def _deleted_snapshot(page, confirm, document, name):
    clicked = False
    for _ in _poll(page):
        items = _snapshot(page)
        dialogs = confirm.count()
        if dialogs > 1:
            raise ResumeActionError("无法唯一定位删除确认对话框")
        if dialogs:
            if not clicked:
                button = confirm.get_by_role("button", name=CONFIRM_BUTTON)
                if button.count() > 1:
                    raise ResumeActionError("无法唯一定位删除确认按钮")
                if button.count() == 1:
                    _check_target(items, document, name)
                    _click_confirmation(confirm, button, items, document)
                    clicked = True
        elif items is not None and not any(doc["id"].lower() == document.lower() for doc in items):
            return items
    raise ResumeActionError("等待目标简历从管理列表消失超时")


def _click_confirmation(confirm, button, items, document):
    dialog = confirm.element_handle(timeout=CLICK_TIMEOUT)
    control = button.element_handle(timeout=CLICK_TIMEOUT)
    text = dialog.inner_text()
    targets = []
    quotes = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"), ("「", "」"))
    for item in items:
        name = item["name"]
        names = [name, *(f"{start}{name}{end}" for start, end in quotes)]
        identity = "|".join([*map(re.escape, names), rf"(?i:{re.escape(item['id'])})"])
        if re.search(rf"(?:^|(?<=[?.!。？！]))\s*(?:{DELETE_PROMPT})[:：]?\s*"
                     rf"(?:{identity})(?=\s*(?:[?.!。？！](?:\s|$)|$))", text, re.MULTILINE):
            targets.append(item["id"])
    if targets != [document]:
        raise ResumeActionError("无法确认对话框正在删除指定简历")
    if (not CONFIRM_BUTTON.fullmatch(control.inner_text().strip())
            or not control.evaluate("(button, dialog) => dialog.contains(button)", dialog)):
        raise ResumeActionError("删除确认按钮无法核对")
    control.click(timeout=CLICK_TIMEOUT)
