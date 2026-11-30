import json
import re
from contextlib import closing
from datetime import datetime
from html import escape
from itertools import count
from uuid import UUID

import pytest
from lxml import html

from jobpilot import create_app, jobsdb_apply, jobsdb_resume, storage

FIRST, SECOND, THIRD = (str(UUID(int=index)) for index in range(1, 4))
NAME = 'My "CV".pdf'


def library(entries, defaults):
    rows = "".join(
        f'<li><div data-automation="resume-item-{uid}"><span>{escape(name)}</span>'
        + (f'<span data-automation="resume-is-default-{uid}">Default</span>' if uid in defaults else "")
        + f'<span>Added today</span><button aria-label="Options for {escape(name)}" aria-expanded="false"></button></div></li>'
        for uid, name in entries
    )
    return (
        '<section data-automation="resume-card">'
        f'<button data-automation="resume-edit-link">Add or manage resumés ({len(entries)})</button></section>'
        '<div role="dialog" aria-label="Add resumé" id="resume-form-drawer"><div data-automation="resume-form-drawer">'
        '<input type="file" data-automation="resume-upload">'
        f'<ul data-automation="resume-item-list">{rows}</ul></div></div>'
    )


@pytest.fixture
def database(tmp_path):
    return storage.initialize(tmp_path)


def rows(database):
    with closing(storage.connect(database, read_only=True)) as db:
        return [tuple(row) for row in db.execute("SELECT id, name FROM jobsdb_document ORDER BY id")]


def test_upload_replaces_snapshot_and_records_platform_uuid(database):
    page = FakePage([(FIRST, NAME)])
    page.uploaded = [(SECOND, "本机.pdf")]

    result = jobsdb_resume.upload(database.parent, "本机.pdf", b"%PDF", browser_factory=FakeBrowser(page))

    assert result["document"] == SECOND
    assert rows(database) == [(FIRST, NAME), (SECOND, "本机.pdf")]
    assert page.events == [("upload", {"name": "本机.pdf", "buffer": b"%PDF", "mimeType": "application/pdf"})]
    action, = jobsdb_resume.recent_actions(database.parent)
    assert action["action"] == "upload" and action["result"] == "ok" and action["document"] == SECOND
    assert datetime.fromisoformat(action["at"]).utcoffset().total_seconds() == 0


class FakeBrowser:
    def __init__(self, page):
        self.page = page
        self.opened = 0
        self.solves = 0
        self.clear_challenge = True

    def __call__(self, directory):
        self.opened += 1
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def start(self):
        return self.page

    def solve(self, page):
        self.solves += 1
        if self.clear_challenge:
            page.challenge = False


class FakeLocator:
    def __init__(self, page, selector, *, first_only=False):
        self.page = page
        self.selector = selector
        self.first_only = first_only

    def locator(self, selector):
        return self.page.locator(f"{self.selector} {selector}")

    @property
    def first(self):
        return FakeLocator(self.page, self.selector, first_only=True)

    def matches(self):
        selector = self.selector.replace(":visible", ":not([hidden])")
        nodes = html.fromstring(self.page.content()).cssselect(selector)
        return nodes[:1] if self.first_only else nodes

    def count(self):
        return len(self.matches())

    def set_input_files(self, payload, *, timeout):
        assert self.selector == jobsdb_resume.UPLOAD
        self.page.events.append(("upload", payload))
        self.page.entries.extend(self.page.uploaded)

    def click(self, *, timeout):
        self.element_handle(timeout=timeout).click(timeout=timeout)

    def wait_for(self, *, timeout):
        assert self.count() == 1

    def element_handle(self, *, timeout):
        node, = self.matches()
        return FakeElement(self.page, node)


class FakeElement:
    def __init__(self, page, node):
        self.page = page
        self.node = node

    def get_attribute(self, name):
        return self.node.get(name)

    def inner_text(self):
        return self.node.text_content()

    def click(self, *, timeout):
        page = self.page
        if self.node.get("aria-label", "").startswith("Options for "):
            uid = self.node.getparent().get("data-automation").removeprefix("resume-item-")
            page.events.append(("options", uid))
            page.menus = page.menu_override if page.menu_override is not None else (uid,)
            return

        action = self.inner_text()
        uid = self.node.get("data-automation")[-36:]
        page.events.append((action, uid))
        if self.node.get("role") != "menuitem":
            assert uid == page.dialog
            page.remove(uid)
            page.dialog = None
            return

        page.menus = ()
        if action == "Download":
            assert page.expecting_download
        elif action == "Make default":
            updates = ({uid},) if page.default_updates is None else page.default_updates
            page.pending_defaults.extend(updates)
        else:
            assert action == "Delete"
            if page.needs_confirmation:
                page.dialog = uid
            else:
                page.remove(uid)
            if page.challenge_after_delete:
                page.challenge = True


class FakePage:
    def __init__(self, entries, download=None):
        self.url = "about:blank"
        self.entries = entries
        self.download = download
        self.uploaded = []
        self.events = []
        self.menus = ()
        self.menu_override = None
        self.extra_menu_items = ""
        self.dialog = None
        self.dialog_id = "deleteConfirmationDialog"
        self.dialog_label = "Delete resumé"
        self.confirm_documents = None
        self.outside_confirmation = ""
        self.confirmation_tag = "button"
        self.button_text = "Delete"
        self.expecting_download = False
        self.needs_confirmation = True
        self.remove_target = True
        self.challenge = self.challenge_after_delete = False
        self.defaults = set()
        self.default_updates = None
        self.pending_defaults = []

    def goto(self, url, **_):
        assert url == "https://hk.jobsdb.com/profile/me/resume"
        self.url = url

    def locator(self, selector):
        return FakeLocator(self, selector)

    def content(self):
        if self.challenge:
            return "<title>Just a moment...</title>"
        menus = "".join(self.menu_html(uid) for uid in self.menus)
        return f"<main>{library(self.entries, self.defaults)}{menus}{self.dialog_html()}</main>"

    def menu_html(self, uid):
        make_default = (
            f'<button role="menuitem" data-automation="resume-make-default-{uid}">Make default</button>'
            if uid not in self.defaults else ""
        )
        return (
            '<div role="menu">'
            f'{make_default}<a role="menuitem" data-automation="resume-download-link-menu-{uid}">Download</a>'
            f'<button role="menuitem" data-automation="delete-resume-button-{uid}">Delete</button>'
            f'{self.extra_menu_items}</div>'
        )

    def dialog_html(self):
        if self.dialog is None:
            return ""
        documents = (self.dialog,) if self.confirm_documents is None else self.confirm_documents
        tag = self.confirmation_tag
        dialog_id = f' id="{self.dialog_id}"' if self.dialog_id else ""
        buttons = "".join(
            f'<{tag} data-automation="confirm-delete-resume-{uid}">{self.button_text}</{tag}>' for uid in documents
        )
        return (
            f'<div role="dialog" aria-label="{self.dialog_label}"{dialog_id}>'
            f'<div data-automation="delete-confirmation-dialog"><h2>{self.dialog_label}</h2>'
            '<p>Are you sure you want to delete this?</p>'
            f'<button>Cancel</button>{buttons}</div></div>{self.outside_confirmation}'
        )

    def wait_for_timeout(self, milliseconds):
        assert milliseconds == 250
        if self.pending_defaults:
            self.defaults = self.pending_defaults.pop(0)

    def remove(self, uid):
        if self.remove_target:
            self.entries[:] = [(current, name) for current, name in self.entries if current != uid]
            self.defaults.discard(uid)

    def expect_download(self, *, timeout):
        return FakeDownload(self)


class FakeDownload:
    def __init__(self, page):
        self.page = page
        self.value = self

    def __enter__(self):
        self.page.expecting_download = True
        return self

    def __exit__(self, *_):
        self.page.expecting_download = False

    def path(self):
        if self.page.download is None:
            raise RuntimeError("transfer interrupted")
        return self.page.download


def seed(database, entries, *, default=None):
    with closing(storage.connect(database)) as db:
        db.executemany(
            "INSERT INTO jobsdb_document VALUES (?, ?, ?, 0, 'Added today', 1)",
            [(uid, name, uid == default) for uid, name in entries],
        )


def default_documents(database):
    with closing(storage.connect(database, read_only=True)) as db:
        return [row["id"] for row in db.execute("SELECT id FROM jobsdb_document WHERE is_default = 1 ORDER BY id")]


@pytest.fixture(autouse=True)
def short_poll(monkeypatch):
    # Each read advances a fake clock so timeout tests can run without waiting.
    monkeypatch.setattr(jobsdb_resume, "POLL_SECONDS", 3)
    monkeypatch.setattr(jobsdb_resume, "monotonic", count().__next__)


def test_full_snapshot_stops_before_opening_browser(database):
    seed(database, [(str(UUID(int=i)), f"{i}.pdf") for i in range(10)])
    browser = FakeBrowser(FakePage([]))
    with pytest.raises(jobsdb_resume.ResumeActionError, match="先删除一份") as error:
        jobsdb_resume.upload(database.parent, NAME, b"file", browser_factory=browser)
    assert error.value.status == 409 and browser.opened == 0
    assert jobsdb_resume.recent_actions(database.parent)[0]["result"] == "failed"


def test_live_capacity_also_stops_upload_if_snapshot_is_stale(database):
    page = FakePage([(str(UUID(int=i)), f"{i}.pdf") for i in range(10)])
    with pytest.raises(jobsdb_resume.ResumeActionError, match="先删除一份"):
        jobsdb_resume.upload(database.parent, NAME, b"file", browser_factory=FakeBrowser(page))
    assert not page.events and not rows(database)


@pytest.mark.parametrize(("added", "error"), [
    ([(SECOND, "new.pdf"), (THIRD, "new.pdf")], "管理列表有同名"),
    ([(SECOND, "new.pdf"), (THIRD, "other.pdf")], "多项变动"),
    ([(SECOND, "other.pdf")], "文件名无法核对"),
    ([], "等待新增简历超时"),
])
def test_upload_without_unique_evidence_leaves_snapshot(database, added, error):
    seed(database, [(FIRST, NAME)])
    page = FakePage([(FIRST, NAME)])
    page.uploaded = added
    with pytest.raises(jobsdb_resume.ResumeActionError, match=f"结果未明.*{error}"):
        jobsdb_resume.upload(database.parent, "new.pdf", b"file", browser_factory=FakeBrowser(page))
    assert rows(database) == [(FIRST, NAME)]
    assert [event[0] for event in page.events] == ["upload"]
    assert jobsdb_resume.recent_actions(database.parent)[0]["result"] == "unknown"


def test_upload_rejects_existing_filename_before_updating_platform(database):
    page = FakePage([(FIRST, NAME)])
    with pytest.raises(jobsdb_resume.ResumeActionError, match="已有同名简历"):
        jobsdb_resume.upload(database.parent, NAME, b"file", browser_factory=FakeBrowser(page))
    assert not page.events


@pytest.mark.parametrize("cleared", [True, False])
def test_initial_security_challenge_only_solved_once(database, cleared):
    page = FakePage([])
    page.challenge = True
    page.uploaded = [(FIRST, NAME)]
    browser = FakeBrowser(page)
    browser.clear_challenge = cleared
    if cleared:
        jobsdb_resume.upload(database.parent, NAME, b"file", browser_factory=browser)
        assert rows(database) == [(FIRST, NAME)]
    else:
        with pytest.raises(jobsdb_resume.ResumeActionError, match="需要完成安全验证"):
            jobsdb_resume.upload(database.parent, NAME, b"file", browser_factory=browser)
        assert not rows(database) and not page.events
    assert browser.solves == 1


def test_backup_downloads_only_the_requested_document(database, tmp_path):
    source = tmp_path / "browser-download"
    source.write_bytes(b"downloaded")
    seed(database, [(FIRST, NAME)])
    page = FakePage([(FIRST, NAME), (SECOND, "other.pdf")], source)
    saved = jobsdb_resume.backup(tmp_path, FIRST, NAME, browser_factory=FakeBrowser(page))
    assert saved.parent == tmp_path / "resume-backups"
    assert saved.name.endswith(f"Z-{NAME}")
    assert saved.read_bytes() == b"downloaded"
    assert rows(database) == [(FIRST, NAME)]
    assert page.events == [("options", FIRST), ("Download", FIRST)]
    action, = jobsdb_resume.recent_actions(tmp_path)
    assert (action["action"], action["result"], action["backup"]) == ("download", "ok", str(saved.relative_to(tmp_path)))


@pytest.mark.parametrize("failure", ["empty", "transfer", "symlink"])
def test_failed_backup_never_publishes_file_or_starts_delete(database, tmp_path, failure):
    path = tmp_path / "browser-download"
    if failure == "empty":
        path.touch()
    elif failure == "symlink":
        original = tmp_path / "outside.pdf"
        original.write_bytes(b"original")
        path.symlink_to(original)
    page = FakePage([(FIRST, NAME)], path if failure != "transfer" else None)
    seed(database, [(FIRST, NAME)])
    with pytest.raises(jobsdb_resume.ResumeActionError, match="下载"):
        jobsdb_resume.delete(tmp_path, FIRST, NAME, browser_factory=FakeBrowser(page))
    assert page.events == [("options", FIRST), ("Download", FIRST)]
    assert not list((tmp_path / "resume-backups").iterdir())
    assert rows(database) == [(FIRST, NAME)]
    assert [(entry["action"], entry["result"]) for entry in jobsdb_resume.recent_actions(tmp_path)] == [
        ("delete", "failed"), ("download", "failed"),
    ]


@pytest.mark.parametrize("name", ["../outside.pdf", "/outside.pdf", r"C:\outside.pdf", ".hidden.pdf"])
def test_backup_rejects_unsafe_platform_names(database, tmp_path, name):
    page = FakePage([(FIRST, name)])
    with pytest.raises(jobsdb_resume.ResumeActionError, match="有效的本机文件名"):
        jobsdb_resume.backup(tmp_path, FIRST, name, browser_factory=FakeBrowser(page))
    assert not page.events and not (tmp_path / "resume-backups").exists()


def test_backup_refuses_symlinked_destination(database, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "resume-backups").symlink_to(outside, target_is_directory=True)
    page = FakePage([(FIRST, NAME)])
    with pytest.raises(jobsdb_resume.ResumeActionError, match="下载"):
        jobsdb_resume.backup(tmp_path, FIRST, NAME, browser_factory=FakeBrowser(page))
    assert not list(outside.iterdir()) and not page.events


@pytest.mark.parametrize("action", ["download", "delete"])
@pytest.mark.parametrize("problem", ["multiple-menus", "wrong-document", "duplicate-item"])
def test_ambiguous_or_wrong_menu_never_downloads_or_deletes(database, tmp_path, action, problem):
    entries = [(FIRST, NAME), (SECOND, "other.pdf")]
    seed(database, entries)
    page = FakePage(entries.copy())
    if problem == "multiple-menus":
        page.menu_override = (FIRST, SECOND)
    elif problem == "wrong-document":
        page.menu_override = (SECOND,)
    else:
        automation = {"download": "resume-download-link-menu", "delete": "delete-resume-button"}[action]
        page.extra_menu_items = f'<button role="menuitem" data-automation="{automation}-{FIRST}"></button>'
    browser = FakeBrowser(page)
    with pytest.raises(jobsdb_resume.ResumeActionError, match="无法唯一定位.*菜单"):
        if action == "download":
            jobsdb_resume.backup(tmp_path, FIRST, NAME, browser_factory=browser)
        else:
            jobsdb_resume.delete(tmp_path, FIRST, NAME, backup=False, browser_factory=browser)
    assert page.events == [("options", FIRST)]
    assert rows(database) == entries
    assert jobsdb_resume.recent_actions(tmp_path)[0]["result"] == "failed"


@pytest.mark.parametrize("with_backup", [True, False])
@pytest.mark.parametrize("dialog_button", [None, "Delete", "Yes", "Confirm", "删除"])
def test_delete_backs_up_first_and_only_removes_target(database, tmp_path, with_backup, dialog_button):
    seed(database, [(FIRST, NAME), (SECOND, "other.pdf")])
    source = tmp_path / "browser-download"
    source.write_bytes(b"backup")
    page = FakePage([(FIRST, NAME), (SECOND, "other.pdf")], source)
    page.needs_confirmation = bool(dialog_button)
    page.button_text = dialog_button or "Delete"
    result = jobsdb_resume.delete(tmp_path, FIRST, NAME, backup=with_backup, browser_factory=FakeBrowser(page))
    assert result["document"] == FIRST
    assert rows(database) == [(SECOND, "other.pdf")]
    events = [("options", FIRST), ("Download", FIRST)] if with_backup else []
    events += [("options", FIRST), ("Delete", FIRST)]
    if dialog_button is not None:
        events += [(dialog_button, FIRST)]
    assert page.events == events
    actions = jobsdb_resume.recent_actions(tmp_path)
    assert actions[0]["action"] == "delete" and actions[0]["result"] == "ok"
    if with_backup:
        assert actions[1]["action"] == "download" and actions[1]["result"] == "ok"
        assert actions[0]["backup"] == actions[1]["backup"] == result["backup"]
        assert (tmp_path / result["backup"]).read_bytes() == b"backup"
    else:
        assert len(actions) == 1 and actions[0]["backup"] == result["backup"] == ""
        assert not (tmp_path / "resume-backups").exists()


def test_delete_last_document_can_replace_snapshot_with_empty_list(database, tmp_path):
    seed(database, [(FIRST, NAME)])
    page = FakePage([(FIRST, NAME)])
    result = jobsdb_resume.delete(tmp_path, FIRST, NAME, backup=False, browser_factory=FakeBrowser(page))
    assert result["items"] == [] and rows(database) == []


@pytest.mark.parametrize("dialog_id", ["deleteConfirmationDialog", None], ids=["id", "label-only"])
def test_delete_from_portal_menu_and_generic_confirmation(database, tmp_path, dialog_id):
    document = "e98bb480-b540-4cbc-85c8-44932e635764"
    name = "7196d40e-sample.docx"
    seed(database, [(document, name), (SECOND, "other.pdf")])
    page = FakePage([(document, name), (SECOND, "other.pdf")])
    page.dialog_id = dialog_id

    jobsdb_resume.delete(tmp_path, document, name, backup=False, browser_factory=FakeBrowser(page))

    assert page.events == [("options", document), ("Delete", document), ("Delete", document)]
    assert rows(database) == [(SECOND, "other.pdf")]
    assert jobsdb_resume.recent_actions(tmp_path)[0]["result"] == "ok"


@pytest.mark.parametrize(("entries", "document", "name"), [
    ([(FIRST, NAME), (SECOND, NAME)], FIRST, NAME),
    ([(FIRST, NAME), (SECOND, "other.pdf")], SECOND, NAME),
    ([(FIRST, NAME)], SECOND, NAME),
    ([(FIRST, NAME), (FIRST, "other.pdf")], FIRST, NAME),
])
def test_delete_requires_unique_uuid_and_matching_name(database, tmp_path, entries, document, name):
    page = FakePage(entries)
    seed(database, [(FIRST, NAME)])
    with pytest.raises(jobsdb_resume.ResumeActionError, match="核对"):
        jobsdb_resume.delete(tmp_path, document, name, backup=False, browser_factory=FakeBrowser(page))
    assert not page.events
    assert rows(database) == [(FIRST, NAME)]


@pytest.mark.parametrize(("problem", "detail"), [
    ("unchanged", "管理列表消失超时"),
    ("challenge", "需要完成安全验证"),
    ("ambiguous-dialog", "无法唯一定位删除确认按钮"),
    ("missing-button", "无法唯一定位删除确认按钮"),
    ("wrong-document", "无法唯一定位删除确认按钮"),
    ("outside-button", "无法唯一定位删除确认按钮"),
    ("wrong-tag", "无法唯一定位删除确认按钮"),
    ("unrelated-dialog", "管理列表消失超时"),
])
def test_delete_without_evidence_has_no_retry_and_preserves_snapshot(database, tmp_path, problem, detail):
    seed(database, [(FIRST, NAME), (SECOND, "other.pdf")])
    page = FakePage([(FIRST, NAME), (SECOND, "other.pdf")])
    page.remove_target = False
    page.challenge_after_delete = problem == "challenge"
    if problem == "ambiguous-dialog":
        page.confirm_documents = (FIRST, FIRST)
    elif problem == "wrong-document":
        page.confirm_documents = (SECOND,)
    elif problem in ("missing-button", "outside-button"):
        page.confirm_documents = ()
        if problem == "outside-button":
            page.outside_confirmation = f'<button data-automation="confirm-delete-resume-{FIRST}">Delete</button>'
    elif problem == "wrong-tag":
        page.confirmation_tag = "div"
    elif problem == "unrelated-dialog":
        page.dialog_id = "unrelated-dialog"
        page.dialog_label = "Unrelated dialog"
    browser = FakeBrowser(page)
    with pytest.raises(jobsdb_resume.ResumeActionError, match=f"结果未明.*{detail}"):
        jobsdb_resume.delete(tmp_path, FIRST, NAME, backup=False, browser_factory=browser)
    events = [("options", FIRST), ("Delete", FIRST)]
    if problem == "unchanged":
        events.append(("Delete", FIRST))
    assert page.events == events
    assert rows(database) == [(FIRST, NAME), (SECOND, "other.pdf")]
    assert browser.solves == 0
    assert jobsdb_resume.recent_actions(tmp_path)[0]["result"] == "unknown"


def test_recent_actions_skips_bad_lines_and_returns_newest_first(database, tmp_path):
    page = FakePage([(FIRST, NAME)])
    log = tmp_path / "resume-actions.jsonl"
    for index in range(12):
        name = f"file-{index}.pdf"
        with pytest.raises(jobsdb_resume.ResumeActionError, match="无法唯一核对"):
            jobsdb_resume.delete(tmp_path, FIRST, name, backup=False, browser_factory=FakeBrowser(page))
        if index == 10:
            with log.open("ab") as stream:
                stream.write(b'null\n{}\n\xff\n{"truncated"')
    assert [entry["name"] for entry in jobsdb_resume.recent_actions(tmp_path)] == [
        f"file-{index}.pdf" for index in range(11, 1, -1)
    ]
    assert [entry["name"] for entry in jobsdb_resume.recent_actions(tmp_path, limit=2)] == ["file-11.pdf", "file-10.pdf"]
    assert not jobsdb_resume.recent_actions(tmp_path, limit=0)
    assert json.loads(log.read_text(errors="replace").splitlines()[-1])["name"] == "file-11.pdf"


def test_make_default_waits_for_target_to_be_the_only_default(database, tmp_path):
    entries = [(FIRST, NAME), (SECOND, "other.pdf")]
    seed(database, entries, default=SECOND)
    page = FakePage(entries)
    page.defaults = {SECOND}
    page.default_updates = ({FIRST, SECOND}, {FIRST})

    result = jobsdb_resume.make_default(tmp_path, FIRST, NAME, browser_factory=FakeBrowser(page))

    assert result["document"] == FIRST
    assert rows(database) == entries and default_documents(database) == [FIRST]
    assert not page.pending_defaults
    assert page.events == [("options", FIRST), ("Make default", FIRST)]
    action, = jobsdb_resume.recent_actions(tmp_path)
    assert (action["action"], action["document"], action["result"]) == ("default", FIRST, "ok")


def test_make_default_reports_missing_menu_item_for_existing_default(database, tmp_path):
    entries = [(FIRST, NAME), (SECOND, "other.pdf")]
    seed(database, entries, default=FIRST)
    page = FakePage(entries)
    page.defaults = {FIRST}

    with pytest.raises(jobsdb_resume.ResumeActionError, match="平台未提供设为默认"):
        jobsdb_resume.make_default(tmp_path, FIRST, NAME, browser_factory=FakeBrowser(page))

    assert rows(database) == entries and default_documents(database) == [FIRST]
    assert page.events == [("options", FIRST)]
    assert jobsdb_resume.recent_actions(tmp_path)[0]["result"] == "failed"


@pytest.mark.parametrize("updates", [(), ({FIRST, SECOND},)], ids=["default-did-not-move", "two-defaults"])
def test_make_default_without_unique_evidence_preserves_snapshot(database, tmp_path, updates):
    entries = [(FIRST, NAME), (SECOND, "other.pdf")]
    seed(database, entries, default=SECOND)
    page = FakePage(entries)
    page.defaults = {SECOND}
    page.default_updates = updates

    with pytest.raises(jobsdb_resume.ResumeActionError, match="设为默认结果未明.*唯一默认简历超时"):
        jobsdb_resume.make_default(tmp_path, FIRST, NAME, browser_factory=FakeBrowser(page))

    assert rows(database) == entries and default_documents(database) == [SECOND]
    assert page.events == [("options", FIRST), ("Make default", FIRST)]
    assert jobsdb_resume.recent_actions(tmp_path)[0]["result"] == "unknown"


PLATFORM = "/platforms/jobsdb"
UPLOAD = PLATFORM + "/resumes/upload"
DOWNLOAD = PLATFORM + f"/resumes/{FIRST}/download"
DELETE = PLATFORM + f"/resumes/{FIRST}/delete"
DEFAULT = PLATFORM + f"/resumes/{FIRST}/default"


@pytest.fixture
def client(database, monkeypatch):
    def unexpected_browser(*_):
        pytest.fail("test must inject a fake JobsDB browser")

    monkeypatch.setattr(jobsdb_resume.jobsdb_stealth, "Browser", unexpected_browser)
    return create_app(database.parent).test_client()


def csrf_token(client, path=PLATFORM):
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).get_data(as_text=True))[1]


@pytest.mark.parametrize("path", [UPLOAD, DOWNLOAD, DELETE, DEFAULT])
@pytest.mark.parametrize(("token", "headers"), [
    ("", {}),
    ("invalid", {}),
    ("valid", {"Origin": "http://localhost:5055"}),
    ("valid", {"Referer": "https://example.com"}),
])
def test_routes_require_csrf_and_same_origin(client, database, path, token, headers):
    seed(database, [(FIRST, NAME)])
    valid = csrf_token(client)
    result = client.post(path, data={"csrf_token": valid if token == "valid" else token, "confirm": "1"}, headers=headers)
    assert result.status_code == 403
    assert rows(database) == [(FIRST, NAME)]
    assert not jobsdb_resume.recent_actions(database.parent)


@pytest.mark.parametrize("path", [UPLOAD, DOWNLOAD, DELETE, DEFAULT])
def test_write_routes_use_delivery_lock(client, database, path):
    seed(database, [(FIRST, NAME)])
    token = csrf_token(client)
    with jobsdb_apply.run_lock(database.parent):
        result = client.post(path, data={"csrf_token": token, "confirm": "1"})
    assert result.status_code == 409 and "当前操作结束" in result.get_data(as_text=True)


def test_full_library_disables_upload_and_returns_conflict(client, database):
    seed(database, [(str(UUID(int=i)), f"{i}.pdf") for i in range(10)])
    directory = database.parent / "resumes"
    directory.mkdir()
    (directory / NAME).write_bytes(b"file")
    html = client.get(PLATFORM).get_data(as_text=True)
    assert "10/10" in html and "先删除一份" in html
    assert '<select name="name" required disabled>' in html
    assert '<button type="submit" disabled>上传到 JobsDB</button>' in html
    response = client.post(UPLOAD, data={"csrf_token": csrf_token(client), "confirm": "1", "name": NAME})
    assert response.status_code == 409 and "先删除一份" in response.get_data(as_text=True)
    assert "先删除一份" in client.get(PLATFORM).get_data(as_text=True)


@pytest.mark.parametrize("name", ["../outside.pdf", "other.exe", "folder.pdf", "linked.pdf", "oversized.pdf"])
def test_upload_route_validates_local_files_before_browser(client, database, name):
    directory = database.parent / "resumes"
    directory.mkdir()
    (directory / "folder.pdf").mkdir()
    (database.parent / "outside.pdf").write_bytes(b"outside")
    (directory / "linked.pdf").symlink_to(database.parent / "outside.pdf")
    with (directory / "oversized.pdf").open("wb") as stream:
        stream.truncate(jobsdb_resume.MAX_RESUME_BYTES + 1)
    response = client.post(UPLOAD, data={"csrf_token": csrf_token(client), "confirm": "1", "name": name})
    assert response.status_code == 400 and rows(database) == []


@pytest.mark.parametrize("path", [UPLOAD, DELETE])
def test_upload_and_delete_require_confirmation(client, database, path):
    seed(database, [(FIRST, NAME)])
    assert client.post(path, data={"csrf_token": csrf_token(client)}).status_code == 400


@pytest.mark.parametrize("method,suffix", [("GET", "delete"), ("POST", "delete"), ("POST", "download"), ("POST", "default")])
@pytest.mark.parametrize("document", [FIRST, "bad-uuid"])
def test_missing_and_malformed_documents_return_404(client, method, suffix, document):
    result = client.open(
        PLATFORM + f"/resumes/{document}/{suffix}", method=method,
        data={"csrf_token": csrf_token(client), "confirm": "1"},
    )
    assert result.status_code == 404


def test_delete_get_shows_explicit_confirmation_and_does_not_write(client, database):
    seed(database, [(FIRST, NAME)])
    response = client.get(DELETE)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert escape(NAME).replace("&quot;", "&#34;") in html and FIRST in html
    assert 'name="backup" value="1" id="backup-before-delete" checked' in html
    assert 'name="confirm" value="1"' in html
    assert f'action="{DELETE}"' in html and 'href="/platforms/jobsdb#resumes"' in html
    assert "备份并删除" in html and "不备份直接删除" in html and "<script" not in html
    assert rows(database) == [(FIRST, NAME)]
    assert not (database.parent / "resume-actions.jsonl").exists()


def other_sqlite_data(database):
    with closing(storage.connect(database, read_only=True)) as db:
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name != 'jobsdb_document'").fetchall()
        return {name: [tuple(row) for row in db.execute(f'SELECT * FROM "{name}"')] for name, in tables}


def test_jobsdb_routes_execute_end_to_end_on_fake_page_only(client, database, monkeypatch):
    directory = database.parent / "resumes"
    directory.mkdir()
    local = directory / NAME
    local.write_bytes(b"local resume")
    source = database.parent / "browser-download"
    source.write_bytes(b"downloaded backup")
    delivery = database.parent / "delivery.json"
    delivery.write_text(json.dumps({"resume": str(local), "answers": {}}))
    original_config = delivery.read_bytes()
    original_data = other_sqlite_data(database)
    page = FakePage([], source)
    page.uploaded = [(FIRST, NAME)]
    monkeypatch.setattr(jobsdb_resume.jobsdb_stealth, "Browser", FakeBrowser(page))

    token = csrf_token(client)
    result = client.post(UPLOAD, data={"csrf_token": token, "confirm": "1", "name": NAME})
    assert result.status_code == 303 and result.location == PLATFORM + "#resumes"
    assert rows(database) == [(FIRST, NAME)]
    assert "已上传到 JobsDB" in client.get(PLATFORM).get_data(as_text=True)

    result = client.post(DOWNLOAD, data={"csrf_token": token})
    assert result.status_code == 303 and result.location == PLATFORM + "#resumes"
    assert "已保存备份" in client.get(PLATFORM).get_data(as_text=True)

    result = client.post(DELETE, data={"csrf_token": csrf_token(client, DELETE), "confirm": "1", "backup": "1"})
    assert result.status_code == 303 and result.location == PLATFORM + "#resumes"
    assert rows(database) == []
    html = client.get(PLATFORM).get_data(as_text=True)
    assert "已从 JobsDB 删除" in html and "最近简历操作" in html and "当前快照没有简历" in html
    assert [entry["action"] for entry in jobsdb_resume.recent_actions(database.parent)] == [
        "delete", "download", "download", "upload",
    ]
    assert local.read_bytes() == b"local resume" and delivery.read_bytes() == original_config
    assert other_sqlite_data(database) == original_data


def test_default_route_flashes_and_redirects_on_success_or_missing_menu_item(client, database, monkeypatch):
    entries = [(FIRST, NAME), (SECOND, "other.pdf")]
    seed(database, entries, default=SECOND)
    page = FakePage(entries)
    page.defaults = {SECOND}
    monkeypatch.setattr(jobsdb_resume.jobsdb_stealth, "Browser", FakeBrowser(page))
    token = csrf_token(client)

    for message in ("已设为默认简历", "平台未提供设为默认"):
        result = client.post(DEFAULT, data={"csrf_token": token})
        assert result.status_code == 303 and result.location == PLATFORM + "#resumes"
        display = client.get(PLATFORM).get_data(as_text=True)
        assert message in display and "设为默认 · 成功" in display
        assert default_documents(database) == [FIRST]


def test_download_and_delete_errors_flash_and_redirect(client, database, monkeypatch):
    seed(database, [(FIRST, NAME)])
    page = FakePage([(FIRST, NAME)])
    monkeypatch.setattr(jobsdb_resume.jobsdb_stealth, "Browser", FakeBrowser(page))
    token = csrf_token(client)
    for endpoint in (DOWNLOAD, DELETE):
        result = client.post(endpoint, data={"csrf_token": token, "confirm": "1", "backup": "1"})
        assert result.status_code == 303 and result.location == PLATFORM + "#resumes"
        assert "无法完成 JobsDB 简历下载备份" in client.get(PLATFORM).get_data(as_text=True)
    assert not any(action == "Delete" for action, _ in page.events)


@pytest.mark.parametrize("path", [UPLOAD, DOWNLOAD, DELETE, DEFAULT])
@pytest.mark.parametrize(("start_error", "status"), [("浏览器资料正被占用", 409), ("Playwright traceback", 400)])
def test_browser_start_errors_are_readable_http_errors(client, database, monkeypatch, path, start_error, status):
    class BusyBrowser(FakeBrowser):
        def start(self):
            raise RuntimeError(start_error)

    seed(database, [(FIRST, NAME)])
    directory = database.parent / "resumes"
    directory.mkdir()
    (directory / NAME).write_bytes(b"file")
    monkeypatch.setattr(jobsdb_resume.jobsdb_stealth, "Browser", BusyBrowser(FakePage([])))
    response = client.post(path, data={"csrf_token": csrf_token(client), "confirm": "1", "name": NAME})
    assert response.status_code == status
    assert "Playwright traceback" not in response.get_data(as_text=True)


@pytest.mark.parametrize("platform", ["boss", "offertoday"])
def test_other_platforms_have_no_resume_operations(client, platform):
    path = f"/platforms/{platform}"
    response = client.get(path)
    assert response.status_code == 200 and "JobsDB 简历库" not in response.get_data(as_text=True)
    for route in (UPLOAD, DOWNLOAD, DELETE, DEFAULT):
        assert client.post(route.replace(PLATFORM, path)).status_code == 404
    assert client.get(DELETE.replace(PLATFORM, path)).status_code == 404
