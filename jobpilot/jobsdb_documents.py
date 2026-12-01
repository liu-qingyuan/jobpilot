"""从账户简历管理窗口读取完整快照。"""

import asyncio
import re
from contextlib import closing
from html.parser import HTMLParser
from time import monotonic, time
from xml.etree.ElementTree import TreeBuilder

from . import jobsdb_chrome, storage
from .jobsdb_live import BrowserPages, CHALLENGE, LOGIN, VOID, StopRead, chrome_tab

RESUME_URL = "https://hk.jobsdb.com/profile/me/resume"
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


class LibraryHTML(HTMLParser):
    """仅保留资料卡和简历管理窗口，忽略资料页的其他个人信息。"""

    def __init__(self, html):
        super().__init__()
        self.tree = TreeBuilder()
        self.tree.start("library", {})
        self.stack = []
        self.feed(html)
        self.close()
        self.tree.end("library")
        self.root = self.tree.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not self.stack and attrs.get("data-automation") not in {"resume-card", "resume-form-drawer"}:
            return
        self.tree.start(tag, attrs)
        if tag in VOID:
            self.tree.end(tag)
        else:
            self.stack.append(tag)

    def handle_data(self, data):
        if self.stack:
            self.tree.data(data)

    def handle_endtag(self, tag):
        if self.stack and tag == self.stack[-1]:
            self.tree.end(self.stack.pop())


def parse_documents(html):
    root = LibraryHTML(html).root
    card = root.find('./*[@data-automation="resume-card"]')
    drawer = root.find('./*[@data-automation="resume-form-drawer"]')
    if card is None or drawer is None:
        raise ValueError("未识别简历资料卡或管理窗口")
    count_button = card.find('.//*[@data-automation="resume-edit-link"]')
    count = re.search(r"\((\d+)\)\s*$", "".join(count_button.itertext())) if count_button is not None else None
    listing = drawer.find('.//*[@data-automation="resume-item-list"]')
    if count is None or listing is None or len(listing) != int(count[1]):
        raise ValueError("简历列表与资料卡数量无法核对")

    # 卡片显示的文档 UUID 将旁边的可见性说明关联到管理列表中的同一份简历。
    card_ids = {node.get("data-automation").removeprefix("resume-item-") for node in card.iter()
                if node.get("data-automation", "").startswith("resume-item-")}
    public = any("".join(span.itertext()).strip().casefold() == "this resumé is visible to employers."
                 for span in card.iter("span") if span.find('a[@href="/profile-privacy/"]') is not None)
    if public and len(card_ids) != 1:
        raise ValueError("可见性提示无法关联到唯一文档")

    items = []
    seen = set()
    for row in listing:
        nodes = [node for node in row.iter() if node.get("data-automation", "").startswith("resume-item-")]
        if row.tag != "li" or len(nodes) != 1:
            raise ValueError("无法识别简历条目")
        node, = nodes
        uid = node.get("data-automation").removeprefix("resume-item-")
        buttons = [button.get("aria-label").removeprefix("Options for ") for button in node.iter("button")
                   if button.get("aria-label", "").startswith("Options for ")]
        labels = [part.strip() for part in node.itertext() if part.strip()]
        if not UUID.fullmatch(uid) or uid in seen or len(buttons) != 1 or buttons[0] not in labels:
            raise ValueError("简历编号或文件名无法核对")
        name, = buttons
        dates = [label for label in labels if label.startswith("Added ") and label != name]
        if len(dates) != 1:
            raise ValueError("无法识别平台显示的简历时间")
        default = node.find(f'.//*[@data-automation="resume-is-default-{uid}"]') is not None
        items.append(dict(id=uid, name=name, is_default=default, is_public=public and uid in card_ids, updated_at=dates[0]))
        seen.add(uid)
    if not card_ids <= seen:
        raise ValueError("资料卡中的简历未出现在管理列表")
    return items


def replace_snapshot(db, items):
    fetched_at = int(time())
    db.execute("BEGIN IMMEDIATE")
    try:
        db.executemany("""INSERT INTO jobsdb_document VALUES (:id,:name,:is_default,:is_public,:updated_at,:fetched_at)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name, is_default=excluded.is_default,
            is_public=excluded.is_public, updated_at=excluded.updated_at, fetched_at=excluded.fetched_at""",
                       (dict(item, fetched_at=fetched_at) for item in items))
        ids = [item["id"] for item in items]
        placeholders = ",".join("?" for _ in ids)
        db.execute(f"DELETE FROM jobsdb_document WHERE id NOT IN ({placeholders})", ids)
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


async def read_documents(source, wait_seconds):
    snapshot = await source.load(RESUME_URL, 30)
    deadline = monotonic() + 15
    login_seconds = 600
    while True:
        reason = snapshot.stop_reason()
        if reason in (LOGIN, CHALLENGE):
            started = monotonic()
            budget = min(wait_seconds, login_seconds) if reason == LOGIN else wait_seconds

            def wall_changed(page):
                wall = page.stop_reason()
                return wall != reason and (bool(wall) or page.url == RESUME_URL)

            try:
                async with asyncio.timeout(budget):
                    snapshot = await source.wait_for_user(
                        RESUME_URL, reason, budget, destination="账户简历库页", until=wall_changed,
                    )
            except TimeoutError:
                raise StopRead(f"{reason}，人工等待已满 {budget:.0f} 秒，窗口已保留。", keep_window=True) from None
            elapsed = monotonic() - started
            wait_seconds -= elapsed
            if reason == LOGIN:
                login_seconds -= elapsed
            deadline = monotonic() + 15
            continue
        if reason:
            raise StopRead(reason)
        if snapshot.url != RESUME_URL:
            raise StopRead("未返回账户简历库页")
        try:
            return parse_documents(snapshot.html)
        except ValueError:
            if monotonic() >= deadline:
                raise
        await asyncio.sleep(1)
        snapshot = await source.snapshot()


async def sync_documents(data_dir, wait_seconds):
    path = storage.initialize(data_dir)
    connection = await jobsdb_chrome.endpoint(data_dir)
    async with chrome_tab(connection) as page:
        keep = False
        source = BrowserPages(page, path.parent / "evidence")
        try:
            items = await read_documents(source, wait_seconds)
            await source.capture()
        except StopRead as exc:
            keep = exc.keep_window
            if keep:
                await source.capture()
            raise
        finally:
            if not keep and not page.is_closed():
                await page.close()
    with closing(storage.connect(path)) as db:
        replace_snapshot(db, items)
    return items
