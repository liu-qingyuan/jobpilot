"""读取 JobsDB 列表与同岗详情。每个完整岗位独立提交，人工断点前的结果可重开。"""

import asyncio
import re
from collections import defaultdict
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from inspect import signature
from time import monotonic
from urllib.parse import urljoin, urlsplit

from . import jobsdb_chrome, storage
from .jobsdb_url import platform_job_id, valid_list_url

LIST_URL = "https://hk.jobsdb.com/jobs"
DEFAULT_WAIT = 600
LOGIN = "需要登录 JobsDB"
CHALLENGE = "需要完成安全验证或验证码"
DEADLINE = "已到本轮读取时限"
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
BLOCK = set("article aside blockquote br div h1 h2 h3 h4 li ol p pre section table tr ul".split())
FIELDS = {
    "job-detail-title": "title", "advertiser-name": "company",
    "job-detail-advertiser": "company", "job-detail-location": "region",
    "jobAdDetails": "jd",
}


@dataclass(frozen=True)
class Job:
    number: str
    url: str
    title: str
    company: str
    region: str
    jd: str


class Page(HTMLParser):
    """只收集可识别的岗位节点、列表链接和访问断点。"""

    def __init__(self, url, html, status=200, *, challenge=False):
        super().__init__()
        self.html = html
        self.url = url
        self.status = status
        self.ids = []
        self.next_url = None
        self.fields = defaultdict(list)
        self.text = []
        self.stack = []
        self.challenge = challenge
        self.password = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        key = a.get("data-automation")
        hidden = (bool(self.stack and self.stack[-1][2]) or tag in {"script", "style", "template"}
                  or "hidden" in a or a.get("aria-hidden") == "true")
        capture = None
        if not hidden:
            if tag in BLOCK:
                self.handle_data("\n")
            name = FIELDS.get(key)
            if tag == "title":
                name = "document_title"
            elif not name and tag in ("h1", "h2"):
                name = "heading"
            elif not name and tag in ("a", "button"):
                name = "control"
            if name:
                capture = []
                self.fields[name].append(capture)
            if tag == "a":
                href = a.get("href") or ""
                if key in ("jobTitle", "job-title") and (number := platform_job_id(href)):
                    self.ids.append(number)
                if "next" in (a.get("rel") or "").split() or key == "page-next":
                    self.next_url = urljoin(self.url, href)
            if tag == "iframe":
                self.challenge |= any(re.search("challenge|captcha", a.get(attr) or "", re.I)
                                      for attr in ("src", "title", "name"))
            if tag == "input" and a.get("type") == "password":
                self.password = True
        if tag not in VOID:
            self.stack.append((tag, capture, hidden))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                if tag in BLOCK:
                    self.handle_data("\n")
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.stack and not self.stack[-1][2]:
            self.text.append(data)
            for _, capture, _ in self.stack:
                if capture is not None:
                    capture.append(data)

    def field(self, name):
        values = {"\n".join(" ".join(line.split()) for line in "".join(parts).splitlines()
                            if line.strip()) for parts in self.fields[name]}
        values.discard("")
        return values.pop() if len(values) == 1 else ""

    def stop_reason(self):
        headings = " ".join("".join(parts) for parts in
                            self.fields["document_title"] + self.fields["heading"]).casefold()
        # 访客导航中的 Sign in 很常见，只有明确的访问断点才等待人工处理。
        wall = " ".join(" ".join(self.text).casefold().split())
        lines = [" ".join(line.casefold().split()) for line in "".join(self.text).splitlines()]
        parts = urlsplit(self.url)
        if self.status == 429 or re.search(r"too many requests|rate limit|请求过多|請求過多", headings):
            return "JobsDB 已限流"
        if (self.challenge or "security check" in lines
                or re.search(r"verify you are human|performing security verification", wall)
                or re.search(r"just a moment|attention required|unusual traffic|请稍候|verify you are human|"
                             r"security (check|verification)|captcha|安全驗證|安全验证|請稍候", headings)):
            return CHALLENGE
        login_prompt = re.compile(r"(?:please )?(?:sign|log) in to (?:continue|view jobs|view this job)[.!]?")
        login_required = any(login_prompt.fullmatch(line) for line in lines)
        if (login_required
                or self.password or self.status == 401 or parts.hostname in {"id.seek.com", "auth.seek.com", "login.seek.com"}
                or re.search(r"/(?:oauth|auth|login|signin|sign-in)(?:/|$)", parts.path, re.I)
                or re.search(r"sign in to continue|log in to continue|登入以繼續|登录后继续", headings)):
            return LOGIN
        if self.status == 403 or re.search(r"access denied|access restricted|you have been blocked|拒絕存取", headings):
            return "JobsDB 拒绝访问"
        if self.status >= 400:
            return f"JobsDB 返回 HTTP {self.status}"
        return ""

    def job(self, number):
        canonical = f"https://hk.jobsdb.com/job/{number}"
        if self.url.split("?")[0].split("#")[0].rstrip("/") != canonical:
            return None
        title, company, jd = (self.field(name) for name in ("title", "company", "jd"))
        preview = re.search(r"(?:\.\.\.|…|\bshow more|\bread more|顯示更多|展开全文|查看完整職位|查看完整职位)\s*$", jd, re.I)
        full_job_link = any("".join(parts).strip() in ("查看完整職位", "查看完整职位") for parts in self.fields["control"])
        if not title or not company or len(jd) < 120 or preview or full_job_link:
            return None
        return Job(number, canonical, title, company, self.field("region") or "未知地区", jd)


def save_job(db, job):
    """逐岗提交 JD 与展示数据，返回是否首次发现这个平台编号。"""
    db.execute("BEGIN IMMEDIATE")
    try:
        existing = db.execute(
            "SELECT id FROM vacancy_alias WHERE channel='jobsdb' AND platform_job_id=?", (job.number,)
        ).fetchone()
        alias = existing[0] if existing else f"jobsdb-{job.number}"
        if not existing:
            db.execute("""INSERT INTO resume(id,name) VALUES ('jobsdb-live','真实岗位（投递时以实际简历为准）')
                          ON CONFLICT(id) DO NOTHING""")
            db.execute("""INSERT INTO vacancy(id,company,title,region) VALUES (?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                       (alias, job.company, job.title, job.region))
            db.execute("""INSERT INTO vacancy_alias
                (id,vacancy_id,channel,platform_job_id,list_name,summary,match_assessment,resume_id,
                 material_status,verification_hint,current_goal,waiting_step,blocked_step)
                VALUES (?,?,'jobsdb',?,'已发现',?,'本机预筛未执行','jobsdb-live',
                        '尚未准备','到 JobsDB 核对岗位与申请记录。','确认材料','等待确认简历版本与问卷答案。',NULL)
            """, (alias, alias, job.number, job.jd[:200]))
            notes = ("已读取岗位详情。", "等待本机预筛。", "等待确认材料。", "尚未发起申请。", "等待申请记录。")
            db.executemany("INSERT INTO vacancy_step VALUES (?,?,?,?,?)", [
                (alias, i, "已发现" if i == 1 else "未开始", note, "past" if i == 1 else "future")
                for i, note in enumerate(notes, 1)
            ])
        else:
            db.execute("UPDATE vacancy_alias SET summary=? WHERE id=?", (job.jd[:200], alias))
        db.execute("""INSERT INTO jobsdb_description VALUES (?,?)
                      ON CONFLICT(alias_id) DO UPDATE SET jd=excluded.jd""", (alias, job.jd))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return existing is None


@dataclass
class Summary:
    status: str = "ok"
    read: int = 0
    inserted: int = 0
    skipped: int = 0
    reason: str = ""
    keep_window: bool = False


class StopRead(Exception):
    def __init__(self, reason, *, keep_window=False):
        super().__init__(reason)
        self.keep_window = keep_window


def validate(url, limit, seconds, wait_seconds=DEFAULT_WAIT):
    if not valid_list_url(url):
        raise ValueError("请提供香港 JobsDB 的 HTTPS 岗位列表地址。")
    if not 1 <= limit <= 40 or not 1 <= seconds <= 120:
        raise ValueError("岗位上限须在 1–40，读取秒数须在 1–120。")
    if not 60 <= wait_seconds <= 900:
        raise ValueError("人工等待秒数须在 60–900。")


async def read_jobs(load, save, *, url=LIST_URL, limit=40, seconds=120, wait_seconds=DEFAULT_WAIT,
                    wait_for_user=None, clock=monotonic):
    """load(url, 剩余秒数) 仅导航并观察。人工等待期间暂停读取计时，整轮共用一次人工等待预算。"""
    validate(url, limit, seconds, wait_seconds)
    deadline = clock() + seconds
    human_seconds = wait_seconds
    result = Summary()

    def remaining():
        left = deadline - clock()
        if left <= 0:
            raise StopRead(DEADLINE)
        return left

    async def observe(target):
        nonlocal deadline, human_seconds
        left = remaining()
        async with asyncio.timeout(left):
            page = await load(target, left)
        remaining()
        reason = page.stop_reason()
        if reason in (LOGIN, CHALLENGE) and wait_for_user:
            started = clock()
            try:
                async with asyncio.timeout(human_seconds):
                    page = await wait_for_user(target, reason, human_seconds)
                elapsed = clock() - started
                if elapsed >= human_seconds:
                    raise TimeoutError
            except TimeoutError:
                raise StopRead(f"{reason}，人工等待已满 {wait_seconds} 秒，窗口已保留。", keep_window=True) from None
            deadline += elapsed
            human_seconds -= elapsed
            reason = page.stop_reason()
        if reason:
            raise StopRead(reason)
        remaining()
        return page

    numbers = set()
    lists = set()
    try:
        while len(numbers) < limit:
            if not valid_list_url(url) or url in lists:
                raise StopRead("列表结构变化，下一页地址无法确认")
            lists.add(url)
            listing = await observe(url)
            if listing.url.split("#")[0] != url or not listing.ids:
                raise StopRead("列表结构变化，未识别当前列表或岗位链接")
            new = dict.fromkeys(n for n in listing.ids if n not in numbers)
            if not new:
                raise StopRead("列表结构变化，下一页重复了已读岗位")
            for number in new:
                detail = await observe(f"https://hk.jobsdb.com/job/{number}")
                numbers.add(number)
                job = detail.job(number)
                remaining()
                result.read += 1
                if job is None:
                    result.skipped += 1
                else:
                    result.inserted += int(save(job))
                remaining()
                if len(numbers) == limit:
                    break
            if not listing.next_url:
                break
            url = listing.next_url
        result.reason = f"达到 {limit} 岗上限" if len(numbers) == limit else "列表没有下一页"
    except (StopRead, TimeoutError) as exc:
        result.keep_window = isinstance(exc, StopRead) and exc.keep_window
        result.status = "stopped"
        result.reason = str(exc) or DEADLINE
    except Exception as exc:
        result.status = "error"
        result.reason = f"读取或落库失败：{exc}"
    return result


class BrowserPages:
    def __init__(self, page, evidence=None):
        self.page = page
        self.evidence = evidence
        self.captured = False
        self.status = 200
        self.header_challenge = False
        self.challenge_resolved = False
        page.on("response", self._response)

    def _response(self, response):
        request = response.request
        if request.is_navigation_request() and request.frame == self.page.main_frame:
            self.status = response.status
            self.header_challenge = response.headers.get("cf-mitigated", "").casefold() == "challenge"
            when = datetime.now().astimezone().isoformat(timespec="seconds")
            header = response.headers.get("cf-mitigated", "（无）")
            print(f"{when} 主文档 {response.url} HTTP {self.status}，cf-mitigated: {header}", flush=True)

    async def capture(self):
        if self.evidence is None:
            return
        self.evidence.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
        path = self.evidence / f"jobsdb-{stamp}.png"
        await self.page.screenshot(path=path, timeout=5000)
        visible = await self.page.locator("body").inner_text(timeout=3000)
        print(f"最终 URL {self.page.url}，标题 {await self.page.title()}，"
              f"可见文本 {' '.join(visible.split())[:200]}", flush=True)
        self.captured = True
        print(f"截图 {path}", flush=True)

    async def snapshot(self):
        html = await self.page.content()
        page = Page(self.page.url, html, self.status, challenge=self.header_challenge)
        if page.challenge and not self.header_challenge:
            frames = self.page.locator('iframe:is([src*="challenge" i], [title*="challenge" i], [name*="challenge" i], '
                                       '[src*="captcha" i], [title*="captcha" i], [name*="captcha" i]):visible')
            page.challenge = await frames.count() > 0
        return page

    async def load(self, url, seconds):
        from playwright.async_api import Error, TimeoutError as BrowserTimeout

        try:
            await self.page.goto(url, wait_until="domcontentloaded", timeout=seconds * 1000)
        except BrowserTimeout:
            raise StopRead(DEADLINE) from None
        except Error:
            if not self.page.is_closed():
                await self.capture()
            raise
        page = await self.snapshot()
        if not self.captured or page.stop_reason() == CHALLENGE:
            await self.capture()
        return page

    async def wait_for_user(self, target, reason, seconds, *, destination=None, until=None):
        from playwright.async_api import Error

        number = platform_job_id(target)
        destination = destination or ("原岗位详情页" if number else "岗位列表页")
        if reason == CHALLENGE and self.challenge_resolved:
            raise StopRead("恢复后再次出现 JobsDB 安全验证，已停止读取并保留窗口。", keep_window=True)
        action = "JobsDB 的安全验证" if reason == CHALLENGE else "JobsDB 登录"
        print(f"【需要你操作】请在浏览器窗口里完成 {action}，完成后停留在{destination}即可自动继续。"
              f"剩余人工时间 {seconds:.0f} 秒。", flush=True)

        waiting_for_challenge = reason == CHALLENGE
        while True:
            await asyncio.sleep(5)
            try:
                page = await self.snapshot()
            except Error as exc:
                if self.page.is_closed():
                    raise StopRead("人工等待期间 JobsDB 页面已关闭。") from None
                if "navigating" in str(exc) or "Execution context was destroyed" in str(exc):
                    continue
                raise
            if until is not None:
                if until(page):
                    return page
                continue
            reason = page.stop_reason()
            if reason and reason not in (LOGIN, CHALLENGE):
                return page
            if reason == CHALLENGE:
                waiting_for_challenge = True
            if reason:
                continue
            if number:
                ready = (page.url.split("?")[0].split("#")[0].rstrip("/") == target
                         and bool(page.fields["jd"] or page.fields["title"]))
            else:
                ready = page.url.split("#")[0] == target and bool(page.ids)
            if ready:
                if waiting_for_challenge:
                    self.challenge_resolved = True
                    await self.capture()
                return page


@asynccontextmanager
async def chrome_tab(data_dir, attach=None):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError("缺少 Playwright，请运行 ./.venv/bin/pip install -r requirements.txt。") from None

    ws_url = await jobsdb_chrome.endpoint(data_dir, attach)
    async with async_playwright() as pw:
        connect = pw.chromium.connect_over_cdp
        # 新版 Playwright 可保留现有 context 的显示与下载设置。
        options = {"no_defaults": True} if "no_defaults" in signature(connect).parameters else {}
        browser = await connect(ws_url, **options)
        yield await browser.contexts[0].new_page()


async def run_browser(data_dir, url, limit, seconds, *, wait_seconds=DEFAULT_WAIT, attach=None):
    async with chrome_tab(data_dir, attach) as page:
        keep = False
        try:
            path = storage.initialize(data_dir)
            source = BrowserPages(page, path.parent / "evidence")
            with closing(storage.connect(path)) as db:
                result = await read_jobs(source.load, lambda job: save_job(db, job), url=url,
                                         limit=limit, seconds=seconds, wait_seconds=wait_seconds,
                                         wait_for_user=source.wait_for_user)
            keep = result.keep_window
            return result
        finally:
            if not keep and not page.is_closed():
                await page.close()
