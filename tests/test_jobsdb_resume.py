import json
import re
from contextlib import closing
from datetime import datetime
from html import escape
from uuid import UUID

import pytest

from jobpilot import create_app, jobsdb_apply, jobsdb_resume, storage

FIRST, SECOND, THIRD = (str(UUID(int=index)) for index in range(1, 4))
NAME = 'My "CV".pdf'


def library(entries):
    rows = "".join(
        f'<li><div data-automation="resume-item-{uid}"><span>{escape(name)}</span>'
        f'<span>Added today</span><button aria-label="Options for {escape(name)}"></button></div></li>'
        for uid, name in entries
    )
    return (
        '<section data-automation="resume-card">'
        f'<button data-automation="resume-edit-link">Add or manage resumés ({len(entries)})</button></section>'
        '<div data-automation="resume-form-drawer">'
        '<input type="file" data-automation="resume-upload">'
        f'<ul data-automation="resume-item-list">{rows}</ul></div>'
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
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def locator(self, selector):
        return self.page.locator(f"{self.selector} {selector}")

    def count(self):
        page = self.page
        selector = self.selector
        if selector == jobsdb_resume.MENU:
            return int(page.menu is not None)
        if selector == jobsdb_resume.CONFIRM_DIALOG:
            return int(page.dialog is not None)
        if selector in (jobsdb_resume.UPLOAD, f"{jobsdb_resume.DRAWER}:visible",
                        f"{jobsdb_resume.DRAWER}:visible {jobsdb_resume.LIST}"):
            return int(not page.challenge)
        selected = page.entries
        for uid, name in page.entries:
            if f'data-automation="resume-item-{uid}"' in selector:
                selected = [(uid, name)]
                break
        if 'button[aria-label=' in selector:
            return sum(selector.endswith(option_selector(name)) for uid, name in selected)
        return len(selected)

    def set_input_files(self, payload, *, timeout):
        assert self.selector == jobsdb_resume.UPLOAD
        self.page.events.append(("upload", payload))
        self.page.entries.extend(self.page.uploaded)

    def click(self, *, timeout):
        assert self.count() == 1
        uid = self.option_owner()
        self.page.events.append(("options", uid))
        self.page.menu = uid

    def option_owner(self):
        uid, = [uid for uid, name in self.page.entries
                if f'data-automation="resume-item-{uid}"' in self.selector
                and self.selector.endswith(option_selector(name))]
        return uid

    def wait_for(self, *, timeout):
        assert self.selector == jobsdb_resume.MENU and self.count() == 1
        if self.page.menu_override is not None:
            self.page.menu = self.page.menu_override

    def element_handle(self, *, timeout):
        assert self.count() == 1
        if self.selector == jobsdb_resume.MENU:
            return FakeElement(self, self.page.menu)
        if self.selector == jobsdb_resume.CONFIRM_DIALOG:
            return FakeElement(self, self.page.dialog)
        return FakeElement(self, self.option_owner())

    def get_by_role(self, role, *, name, exact=False):
        if self.selector == jobsdb_resume.MENU:
            assert role == "menuitem" and exact
            return FakeAction(self.page, name, int(name in ("Download", "Delete")), self.page.menu)
        assert self.selector == jobsdb_resume.CONFIRM_DIALOG and role == "button"
        buttons = [button for button in self.page.dialog_buttons if name.search(button)]
        return FakeAction(self.page, buttons[0] if buttons else "", len(buttons), self.page.dialog)


def option_selector(name):
    label = name.replace('"', r'\22 ').replace("\\\\", r'\5c ')
    return f'button[aria-label="Options for {label}"]'


class FakeElement:
    def __init__(self, locator, owner):
        self.locator = locator
        self.owner = owner

    def click(self, *, timeout):
        self.locator.click(timeout=timeout)

    def inner_text(self):
        page = self.locator.page
        assert self.locator.selector == jobsdb_resume.CONFIRM_DIALOG
        name = dict(page.entries)[self.owner]
        return page.dialog_text or f'Are you sure you want to delete "{name}"?'


class FakeAction:
    def __init__(self, page, name, count, owner):
        self.page = page
        self.name = name
        self.matches = count
        self.owner = owner

    def count(self):
        return self.matches

    def element_handle(self, *, timeout):
        assert self.matches == 1
        return self

    def inner_text(self):
        return self.page.button_text or self.name

    def evaluate(self, expression, argument):
        if "aria-controls" in expression:
            return (self.page.menu_bound and argument["menu"].owner == argument["trigger"].owner == self.owner)
        assert "dialog.contains(button)" in expression
        return argument.owner == self.owner

    def click(self, *, timeout):
        page = self.page
        assert self.matches == 1
        if self.name == "Download":
            assert page.expecting_download
            page.events.append(("Download", page.menu))
            page.menu = None
        elif page.menu is not None:
            assert self.name == "Delete"
            page.events.append(("Delete", page.menu))
            if page.needs_confirmation:
                page.dialog = page.menu
            else:
                page.remove(page.menu)
            page.menu = None
            if page.challenge_after_delete:
                page.challenge = True
        else:
            assert page.dialog is not None and self.name != "Cancel"
            page.events.append((self.name, page.dialog))
            page.remove(page.dialog)
            page.dialog = None


class FakePage:
    def __init__(self, entries, download=None):
        self.url = "about:blank"
        self.entries = entries
        self.download = download
        self.uploaded = []
        self.events = []
        self.menu = self.dialog = None
        self.menu_override = None
        self.menu_bound = True
        self.expecting_download = False
        self.needs_confirmation = False
        self.remove_target = True
        self.challenge = self.challenge_after_delete = False
        self.dialog_buttons = ("Cancel", "Confirm")
        self.dialog_text = None
        self.button_text = None

    def goto(self, url, **_):
        assert url == "https://hk.jobsdb.com/profile/me/resume"
        self.url = url

    def locator(self, selector):
        return FakeLocator(self, selector)

    def content(self):
        if self.challenge:
            return "<title>Just a moment...</title>"
        return library(self.entries)

    def wait_for_timeout(self, milliseconds):
        assert milliseconds == 250

    def remove(self, uid):
        if self.remove_target:
            self.entries[:] = [(current, name) for current, name in self.entries if current != uid]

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


def seed(database, entries):
    with closing(storage.connect(database)) as db:
        db.executemany(
            "INSERT INTO jobsdb_document VALUES (?, ?, 0, 0, 'Added today', 1)", entries,
        )


@pytest.fixture(autouse=True)
def short_poll(monkeypatch):
    # Keep the real poll loop while avoiding real-time waits for failure cases.
    monkeypatch.setattr(jobsdb_resume, "POLL_SECONDS", 0.002)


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
@pytest.mark.parametrize("problem", ["unbound", "replaced"])
def test_unbound_or_replaced_menu_never_downloads_or_deletes(database, tmp_path, action, problem):
    entries = [(FIRST, NAME), (SECOND, "other.pdf")]
    seed(database, entries)
    page = FakePage(entries.copy())
    if problem == "unbound":
        page.menu_bound = False
    else:
        page.menu_override = SECOND
    browser = FakeBrowser(page)
    with pytest.raises(jobsdb_resume.ResumeActionError, match="无法确认操作菜单属于指定简历"):
        if action == "download":
            jobsdb_resume.backup(tmp_path, FIRST, NAME, browser_factory=browser)
        else:
            jobsdb_resume.delete(tmp_path, FIRST, NAME, backup=False, browser_factory=browser)
    assert page.events == [("options", FIRST)]
    assert rows(database) == entries


@pytest.mark.parametrize("with_backup", [True, False])
@pytest.mark.parametrize("dialog_button", [None, "Delete", "Yes", "Confirm", "删除"])
def test_delete_backs_up_first_and_only_removes_target(database, tmp_path, with_backup, dialog_button):
    seed(database, [(FIRST, NAME), (SECOND, "other.pdf")])
    source = tmp_path / "browser-download"
    source.write_bytes(b"backup")
    page = FakePage([(FIRST, NAME), (SECOND, "other.pdf")], source)
    page.needs_confirmation = bool(dialog_button)
    page.dialog_buttons = ("Cancel", dialog_button) if dialog_button else ()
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
    ("unknown-dialog", "管理列表消失超时"),
    ("other-document-dialog", "无法确认对话框正在删除指定简历"),
    ("target-is-being-kept-dialog", "无法确认对话框正在删除指定简历"),
    ("two-delete-targets-dialog", "无法确认对话框正在删除指定简历"),
    ("unrelated-dialog", "无法确认对话框正在删除指定简历"),
    ("cancel-button", "删除确认按钮无法核对"),
])
def test_delete_without_evidence_has_no_retry_and_preserves_snapshot(database, tmp_path, problem, detail):
    seed(database, [(FIRST, NAME), (SECOND, "other.pdf")])
    page = FakePage([(FIRST, NAME), (SECOND, "other.pdf")])
    page.remove_target = False
    page.challenge_after_delete = problem == "challenge"
    if problem.endswith("dialog") or problem == "cancel-button":
        page.needs_confirmation = True
    if problem == "ambiguous-dialog":
        page.dialog_buttons = ("Delete", "Yes", "Cancel")
    elif problem == "unknown-dialog":
        page.dialog_buttons = ("Cancel", "Delete later")
    elif problem == "other-document-dialog":
        page.dialog_text = 'Are you sure you want to delete "other.pdf"?'
    elif problem == "target-is-being-kept-dialog":
        page.dialog_text = f'Delete "other.pdf"? This will keep "{NAME}".'
    elif problem == "two-delete-targets-dialog":
        page.dialog_text = f'Delete "{NAME}"? Delete "other.pdf"?'
    elif problem == "unrelated-dialog":
        page.dialog_text = "Continue?"
    elif problem == "cancel-button":
        page.button_text = "Cancel"
    browser = FakeBrowser(page)
    with pytest.raises(jobsdb_resume.ResumeActionError, match=f"结果未明.*{detail}"):
        jobsdb_resume.delete(tmp_path, FIRST, NAME, backup=False, browser_factory=browser)
    assert page.events == [("options", FIRST), ("Delete", FIRST)]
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


PLATFORM = "/platforms/jobsdb"
UPLOAD = PLATFORM + "/resumes/upload"
DOWNLOAD = PLATFORM + f"/resumes/{FIRST}/download"
DELETE = PLATFORM + f"/resumes/{FIRST}/delete"


@pytest.fixture
def client(database, monkeypatch):
    def unexpected_browser(*_):
        pytest.fail("test must inject a fake JobsDB browser")

    monkeypatch.setattr(jobsdb_resume.jobsdb_stealth, "Browser", unexpected_browser)
    return create_app(database.parent).test_client()


def csrf_token(client, path=PLATFORM):
    return re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).get_data(as_text=True))[1]


@pytest.mark.parametrize("path", [UPLOAD, DOWNLOAD, DELETE])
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


@pytest.mark.parametrize("path", [UPLOAD, DOWNLOAD, DELETE])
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


@pytest.mark.parametrize("method,suffix", [("GET", "delete"), ("POST", "delete"), ("POST", "download")])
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


@pytest.mark.parametrize("path", [UPLOAD, DOWNLOAD, DELETE])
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
    for route in (UPLOAD, DOWNLOAD, DELETE):
        assert client.post(route.replace(PLATFORM, path)).status_code == 404
    assert client.get(DELETE.replace(PLATFORM, path)).status_code == 404
