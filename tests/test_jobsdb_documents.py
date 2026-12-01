import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock, MagicMock

import pytest

from jobpilot import jobsdb_chrome, jobsdb_documents_cli, storage
from jobpilot.jobsdb_documents import RESUME_URL

FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"


def item(uid, name, added, default=False):
    badge = f'<span data-automation="resume-is-default-{uid}">Default</span>' if default else ""
    return f'''<li><div data-automation="resume-item-{uid}">{badge}
        <span>{name}</span><div><span>{added}</span></div>
        <button aria-label="Options for {name}"></button></div></li>'''


def library(rows, count, public=True, card_id=FIRST):
    visibility = "visible to employers." if public and count else "not visible to employers."
    card_item = f'<div data-automation="resume-item-{card_id}"></div>' if card_id else ""
    return f'''<section data-automation="resume-card">{card_item}
        <span>This resumé is <a href="/profile-privacy/">{visibility}</a></span>
        <button data-automation="resume-edit-link">Add or manage resumés ({count})</button></section>
        <div data-automation="resume-form-drawer"><div data-automation="manage-resumes">Manage resumés
        <span>Saving</span><span>Saved</span></div><ul data-automation="resume-item-list">{rows}</ul>
        <button data-automation="manage-resume-done">Done</button></div>'''


@pytest.fixture
def browser(monkeypatch):
    page = MagicMock()
    page.url = RESUME_URL
    page.is_closed.return_value = False
    page.goto, page.close, page.screenshot = AsyncMock(), AsyncMock(), AsyncMock()
    page.title = AsyncMock(return_value="Resumés")
    page.locator.return_value.inner_text = AsyncMock(return_value="")
    page.content = AsyncMock()
    context = MagicMock(new_page=AsyncMock(return_value=page))
    pw = MagicMock()
    pw.__aenter__.return_value.chromium.connect_over_cdp = AsyncMock(return_value=MagicMock(contexts=[context]))
    monkeypatch.setattr("playwright.async_api.async_playwright", lambda: pw)
    monkeypatch.setattr(jobsdb_chrome, "endpoint", AsyncMock(return_value=jobsdb_chrome.ChromeEndpoint("ws://test")))
    return page


def test_cli_replaces_complete_snapshot(tmp_path, browser, capsys):
    def sync(html):
        browser.content.return_value = html
        assert jobsdb_documents_cli.main(["--data-dir", str(tmp_path)]) == 0
        summary = json.loads(capsys.readouterr().out)
        assert summary["status"] == "ok" and summary["count"] == len(summary["items"])
        return summary["items"]

    rows = item(FIRST, "My CV.pdf", "Added about 1 month ago", True) + item(SECOND, "旧.docx", "Added yesterday")
    items = sync(library(rows, 2))
    assert items == [
        dict(id=FIRST, name="My CV.pdf", updated_at="Added about 1 month ago", is_default=True, is_public=True),
        dict(id=SECOND, name="旧.docx", updated_at="Added yesterday", is_default=False, is_public=False),
    ]
    assert sync(library(item(FIRST, "更新.pdf", "Added today", True), 1, False))[0]["is_public"] is False
    with closing(storage.connect(tmp_path / "jobpilot.sqlite3", read_only=True)) as db:
        row, = db.execute("SELECT * FROM jobsdb_document")
        assert (row["id"], row["name"], row["updated_at"], row["is_public"]) == (FIRST, "更新.pdf", "Added today", 0)
        assert row["fetched_at"] > 0
    assert sync(library("", 0, card_id=None)) == []
    with closing(storage.connect(tmp_path / "jobpilot.sqlite3", read_only=True)) as db:
        assert not db.execute("SELECT * FROM jobsdb_document").fetchall()
    assert [call.args[0] for call in browser.goto.await_args_list] == [RESUME_URL] * 3


@pytest.mark.parametrize("html", [
    "<main>Saved</main>",
    library("", 0, public=False),  # 资料卡仍有文档，管理列表声称已清空。
    library("", 2),  # 保存徽标仍在，列表尚未加载。
    library(item("invalid", "CV.pdf", "Added today"), 1),
    library(item(FIRST, "CV.pdf", "Added today") * 2, 2),
    library(item(FIRST, "CV.pdf", ""), 1),
    library(item(FIRST, "CV.pdf", "Added today"), 1).replace("Options for CV.pdf", "Options for other.pdf"),
])
def test_unconfirmed_page_never_replaces_previous_snapshot(tmp_path, browser, html, monkeypatch, capsys):
    path = storage.initialize(tmp_path)
    with closing(storage.connect(path)) as db:
        db.execute("INSERT INTO jobsdb_document VALUES (?, '原件', 0, 0, 'Added today', 11)", (FIRST,))
    monkeypatch.setattr("jobpilot.jobsdb_documents.monotonic", iter([0, 16]).__next__)
    browser.content.return_value = html
    assert jobsdb_documents_cli.main(["--data-dir", str(tmp_path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error" and result["reason"] and not result["items"]
    with closing(storage.connect(path, read_only=True)) as db:
        assert tuple(db.execute("SELECT * FROM jobsdb_document").fetchone()) == (FIRST, "原件", 0, 0, "Added today", 11)
    browser.goto.assert_awaited_once()


@pytest.mark.parametrize(("wall", "args", "budget"), [
    ("<title>Just a moment...</title>", [], 600),
    ('<input type="password">', ["--wait", "900"], 600),
    ('<iframe title="captcha"></iframe>', ["--wait", "65"], 65),
])
def test_manual_timeout_keeps_tab(tmp_path, browser, wall, args, budget, monkeypatch, capsys):
    browser.content.return_value = wall
    browser.locator.return_value.count = AsyncMock(return_value=1)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=TimeoutError))
    assert jobsdb_documents_cli.main(["--data-dir", str(tmp_path), *args]) == 1
    out = capsys.readouterr()
    assert "请在浏览器窗口里完成" in out.err and "账户简历库页" in out.err
    result = json.loads(out.out)
    assert result["status"] == "stopped" and f"{budget} 秒，窗口已保留" in result["reason"]
    browser.close.assert_not_awaited()
    browser.goto.assert_awaited_once()


def test_manual_recovery_observes_same_tab(tmp_path, browser, monkeypatch, capsys):
    success = library(item(FIRST, "New.pdf", "Added today", True), 1)
    browser.content.side_effect = ["<title>Just a moment...</title>", '<input type="password">', success]
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert jobsdb_documents_cli.main(["--data-dir", str(tmp_path)]) == 0
    out = capsys.readouterr()
    assert out.err.count("请在浏览器窗口里完成") == 2
    assert json.loads(out.out)["count"] == 1
    browser.goto.assert_awaited_once()
    browser.close.assert_awaited_once()


def test_database_error_rolls_back_entire_snapshot(tmp_path, browser, capsys):
    path = storage.initialize(tmp_path)
    with closing(storage.connect(path)) as db:
        db.executescript("""
            INSERT INTO jobsdb_document VALUES ('old','原件',0,0,'Added today',10);
            CREATE TRIGGER prevent_delete BEFORE DELETE ON jobsdb_document
            BEGIN SELECT RAISE(ABORT,'模拟清理失败'); END;
        """)
    browser.content.return_value = library(item(FIRST, "New.pdf", "Added today", True), 1)
    assert jobsdb_documents_cli.main(["--data-dir", str(tmp_path)]) == 1
    assert "模拟清理失败" in json.loads(capsys.readouterr().out)["reason"]
    with closing(storage.connect(path, read_only=True)) as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM jobsdb_document")] == [
            ("old", "原件", 0, 0, "Added today", 10),
        ]


def test_tab_cleanup_failure_preserves_last_snapshot(tmp_path, browser, capsys):
    path = storage.initialize(tmp_path)
    with closing(storage.connect(path)) as db:
        db.execute("INSERT INTO jobsdb_document VALUES ('old','原件',0,0,'Added today',10)")
    browser.content.return_value = library(item(FIRST, "New.pdf", "Added today", True), 1)
    browser.close.side_effect = RuntimeError("关闭标签失败")
    assert jobsdb_documents_cli.main(["--data-dir", str(tmp_path)]) == 1
    assert "关闭标签失败" in json.loads(capsys.readouterr().out)["reason"]
    with closing(storage.connect(path, read_only=True)) as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM jobsdb_document")] == [
            ("old", "原件", 0, 0, "Added today", 10),
        ]
