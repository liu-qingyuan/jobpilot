"""读取 JobsDB 列表与同岗详情。每个完整岗位独立提交，人工断点前的结果可重开。"""

import asyncio
import re
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from time import monotonic
from urllib.parse import urljoin, urlsplit

from . import storage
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

    def __init__(self, url, html, status=200):
        super().__init__()
        self.url = url
        self.status = status
        self.ids = []
        self.next_url = None
        self.fields = defaultdict(list)
        self.text = []
        self.stack = []
        self.challenge = False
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
            if not name and tag in ("title", "h1", "h2"):
                name = "heading"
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
                self.challenge |= bool(re.search("challenge|captcha", str(a), re.I))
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
        headings = " ".join("".join(parts) for parts in self.fields["heading"]).casefold()
        # 访客导航中的 Sign in 很常见，只有明确的访问断点才等待人工处理。
        wall = " ".join(" ".join(self.text).casefold().split())
        parts = urlsplit(self.url)
        if self.status == 429 or re.search(r"too many requests|rate limit|请求过多|請求過多", headings):
            return "JobsDB 已限流"
        if self.challenge or re.search(r"verify you are human|performing security verification", wall) or re.search(
            r"just a moment|attention required|unusual traffic|请稍候|verify you are human|security (check|verification)|captcha|安全驗證|安全验证|請稍候", headings
        ):
            return CHALLENGE
        login_prompt = re.compile(r"(?:please )?(?:sign|log) in to (?:continue|view jobs|view this job)[.!]?")
        login_required = any(login_prompt.fullmatch(" ".join(line.casefold().split()))
                             for line in "".join(self.text).splitlines())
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
        preview = re.search(r"(?:\.\.\.|…|\bshow more|\bread more|顯示更多|展开全文)\s*$", jd, re.I)
        if not title or not company or len(jd) < 120 or preview:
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
        db.execute("""CREATE TABLE IF NOT EXISTS jobsdb_description (
            alias_id TEXT PRIMARY KEY REFERENCES vacancy_alias(id), jd TEXT NOT NULL
        ) STRICT""")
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
    pass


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
                result.keep_window = True
                raise StopRead(f"{reason}，人工等待已满 {wait_seconds} 秒，窗口已保留。") from None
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
    except (StopRead, TimeoutError) as exc:
        result.status = "stopped"
        result.reason = str(exc) or DEADLINE
    except Exception as exc:
        result.status = "error"
        result.reason = f"读取或落库失败：{exc}"
    return result


class BrowserPages:
    def __init__(self, page):
        self.page = page
        self.status = 200
        page.on("response", self._response)

    def _response(self, response):
        request = response.request
        if request.is_navigation_request() and request.frame == self.page.main_frame:
            self.status = response.status

    async def snapshot(self):
        html = await self.page.content()
        return Page(self.page.url, html, self.status)

    async def load(self, url, seconds):
        from playwright.async_api import TimeoutError as BrowserTimeout

        try:
            await self.page.goto(url, wait_until="domcontentloaded", timeout=seconds * 1000)
        except BrowserTimeout:
            raise StopRead(DEADLINE) from None
        return await self.snapshot()

    async def wait_for_user(self, target, reason, seconds):
        from playwright.async_api import Error

        print(f"【需要你操作】{reason}。剩余人工时间 {seconds:.0f} 秒，请在当前浏览器窗口操作，完成后回到岗位或列表页即可自动继续。", flush=True)

        while True:
            await asyncio.sleep(1)
            try:
                page = await self.snapshot()
            except Error as exc:
                if "navigating" in str(exc) or "Execution context was destroyed" in str(exc):
                    continue
                raise
            reason = page.stop_reason()
            if reason and reason not in (LOGIN, CHALLENGE):
                return page
            if not reason and (page.url.split("#")[0] == target or
                               platform_job_id(target) and page.job(platform_job_id(target))):
                return page


async def launch_profile(launch, profile, *, clock=monotonic, sleep=asyncio.sleep):
    from playwright.async_api import Error

    deadline = clock() + 120
    prompted = False
    while (left := deadline - clock()) > 0:
        try:
            return await launch(profile, headless=False, accept_downloads=False, timeout=left * 1000)
        except Error as exc:
            if not re.search(r"SingletonLock[^\n]*file exists|Opening in existing browser session|"
                             r"(?:profile|user data directory)[^\n]*(?:in use|locked)|"
                             r"Failed to create a ProcessSingleton", str(exc), re.I):
                raise
            if not prompted:
                print("浏览器资料正被占用，请先关闭之前打开的那个 Chromium 窗口。"
                      "将每 2 秒重试，最多等待 120 秒。", flush=True)
                prompted = True
        await sleep(min(2, max(0, deadline - clock())))
    raise RuntimeError("浏览器资料仍被占用，启动重试已满 120 秒。")


async def run_browser(data_dir, url, limit, seconds, report, *, wait_seconds=DEFAULT_WAIT):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError("缺少 Playwright，请运行 ./.venv/bin/pip install -r requirements.txt。") from None

    async with async_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            raise RuntimeError("缺少 Chromium，请运行 ./.venv/bin/playwright install chromium。")
        path = storage.initialize(data_dir)
        context = await launch_profile(pw.chromium.launch_persistent_context, path.parent / "profile" / "jobsdb")
        closed = asyncio.Event()
        context.on("close", lambda _: closed.set())
        try:
            source = BrowserPages(context.pages[0] if context.pages else await context.new_page())
            with closing(storage.connect(path)) as db:
                result = await read_jobs(source.load, lambda job: save_job(db, job), url=url,
                                         limit=limit, seconds=seconds, wait_seconds=wait_seconds,
                                         wait_for_user=source.wait_for_user)
            if result.keep_window:
                report(result)
                # 命令已返回。只维持这个可交互窗口，用户关窗时释放 profile。
                await closed.wait()
            return result
        finally:
            await context.close()
