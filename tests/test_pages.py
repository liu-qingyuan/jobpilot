import sqlite3
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree.ElementTree import TreeBuilder

import pytest

from jobpilot import create_app


class PageParser(HTMLParser):
    void_tags = {"area", "base", "br", "col", "embed", "hr", "img", "input",
                 "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.tree = TreeBuilder()

    def handle_starttag(self, tag, attrs):
        self.tree.start(tag, {key: value or "" for key, value in attrs})
        if tag in self.void_tags:
            self.tree.end(tag)

    def handle_endtag(self, tag):
        if tag not in self.void_tags:
            self.tree.end(tag)

    def handle_data(self, data):
        self.tree.data(data)


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path / "fresh"


@pytest.fixture
def app(data_dir):
    return create_app(data_dir)


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def sample_data(app, data_dir):
    with closing(sqlite3.connect(data_dir / "jobpilot.sqlite3", autocommit=True)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        yield db


def remove_sample_jobs(db, alias_ids):
    for table in ("todo", "vacancy_step", "vacancy_completion", "vacancy_evidence"):
        db.execute(f"DELETE FROM {table} WHERE alias_id IN (?, ?)", alias_ids)
    db.execute("DELETE FROM vacancy_alias WHERE id IN (?, ?)", alias_ids)


@pytest.fixture
def issue_3_client(client, sample_data):
    remove_sample_jobs(sample_data, ("boss-tide", "jobsdb-field"))
    return client


@pytest.fixture
def evidence_only_client(client, sample_data):
    remove_sample_jobs(sample_data, ("boss-shio", "jobsdb-cedar"))
    return client


def page(client, path):
    response = client.get(path)
    assert response.status_code == 200, path
    parser = PageParser()
    parser.feed(response.get_data(as_text=True))
    parser.close()
    return parser.tree.close()


def visible_text(element):
    return " ".join(" ".join(element.itertext()).split())


def detail_facts(detail):
    facts = detail.find(".//details/dl")
    return {
        visible_text(label): visible_text(value)
        for label, value in zip(facts.findall("dt"), facts.findall("dd"), strict=True)
    }


def test_home_shows_two_jobs_and_one_todo(issue_3_client):
    home = page(issue_3_client, "/")
    cards = home.findall(".//ul[@class='platform-cards']/li/a")
    assert [visible_text(card.find("h2")) for card in cards] == ["Boss 直聘", "JobsDB"]
    assert all("1 个岗位" in visible_text(card) for card in cards)
    reminder = home.find(".//aside[@class='reminder']")
    assert "有 1 件事等你处理" in visible_text(reminder)
    assert visible_text(reminder.find("a")) == "去待处理"


@pytest.mark.parametrize(
    "platform, company, role, status, next_step, other_company",
    [
        ("Boss 直聘", "汐见数据（示例）", "数据运营", "还没开始",
         "等待工作台读取岗位要求。", "松间设计（示例）"),
        ("JobsDB", "松间设计（示例）", "产品设计师", "卡住需处理",
         "确认这个岗位可以使用哪一版简历。", "汐见数据（示例）"),
    ],
    ids=["boss", "jobsdb"],
)
def test_platform_lists_only_its_job_in_discovered(
    issue_3_client, platform, company, role, status, next_step, other_company,
):
    home = page(issue_3_client, "/")
    card = next(card for card in home.findall(".//ul[@class='platform-cards']/li/a")
                if visible_text(card.find("h2")) == platform)
    listing = page(issue_3_client, card.attrib["href"])
    assert visible_text(listing.find(".//h1")) == platform
    assert other_company not in visible_text(listing.find("body"))
    group = listing.find(".//section[@aria-label='已发现']")
    assert visible_text(group.find(".//h2")) == "已发现"
    row, = group.findall(".//li/a")
    assert row is listing.find(".//a[@class='job']")
    for label in (company, role, status, next_step):
        assert label in visible_text(row)
    assert row.attrib["href"].startswith("/vacancies/")


@pytest.mark.parametrize(
    "channel, company, region, summary, fourth_step",
    [
        ("boss", "汐见数据（示例）", "深圳（示例）", "岗位聚焦运营数据整理", "首联"),
        ("jobsdb", "松间设计（示例）", "香港（示例）", "岗位聚焦产品体验设计", "申请"),
    ],
    ids=["boss", "jobsdb"],
)
def test_job_detail_matches_row_and_returns_to_its_platform(
    client, channel, company, region, summary, fourth_step,
):
    platform_path = f"/platforms/{channel}"
    listing = page(client, platform_path)
    row = listing.find(".//section[@aria-label='已发现']//a[@class='job']")
    detail = page(client, row.attrib["href"])
    assert visible_text(detail.find(".//h1")) == visible_text(row.find(".//h3"))
    assert company in visible_text(detail.find(".//div[@class='detail-heading']"))
    description = detail.find(".//section[@aria-label='岗位说明（示例摘要）']")
    assert "岗位说明（示例摘要）" in visible_text(description)
    assert summary in visible_text(description)
    assert region in visible_text(detail.find(".//div[@class='detail-heading']"))
    assert visible_text(detail.find(".//div[@class='detail-heading']/span")) == (
        visible_text(row.find(".//div[@class='job-action']/span"))
    )
    assert visible_text(detail.find(".//aside[@class='panel next-step']/p")) == (
        visible_text(row.find(".//div[@class='job-action']/p"))
    )
    steps = detail.findall(".//section[@class='panel timeline']/ol/li//strong")
    assert [visible_text(step) for step in steps] == ["发现", "匹配", "备料", fourth_step, "回执"]
    source = detail.find(".//a[@class='source-platform']")
    assert visible_text(source) == visible_text(listing.find(".//h1"))
    back = detail.find(".//footer/a")
    assert f"返回 {visible_text(source)}" in visible_text(back)
    for link in (source, back):
        assert link.attrib["href"] == platform_path
        returned = page(client, link.attrib["href"])
        assert returned.find(f".//a[@href='{row.attrib['href']}']") is not None


@pytest.mark.parametrize(
    "channel, source, connection, match, material, hint",
    [
        ("boss", "Boss 直聘 · 汐见数据（示例）", "已连接",
         "等待读取岗位要求", "尚未准备", "核对职位名称与要求"),
        ("jobsdb", "JobsDB · 松间设计（示例）", "需要你登录",
         "本机预筛已通过", "待你确认", "核对平台设置中的示例简历版本"),
    ],
    ids=["boss", "jobsdb"],
)
def test_advanced_panel_is_collapsed_and_has_a_local_details_link(
    client, channel, source, connection, match, material, hint,
):
    listing = page(client, f"/platforms/{channel}")
    row = listing.find(".//section[@aria-label='已发现']//a[@class='job']")
    detail = page(client, row.attrib["href"])
    disclosure = detail.find(".//details")
    assert visible_text(disclosure.find("summary")) == "高级 · 岗位细节"
    assert "open" not in disclosure.attrib
    link = detail.find(".//aside[@class='panel next-step']/a")
    assert visible_text(link) in {"查看岗位细节 ↓", "查看材料 ↓"}
    target = link.attrib["href"].removeprefix("#")
    facts = disclosure.find(f"./dl[@id='{target}']")
    labels = [visible_text(label) for label in facts.findall("dt")]
    assert labels == ["来源", "平台状态示例", "所属列表", "AI 匹配判断", "简历版本", "材料", "核对线索"]
    for field, expected in zip(
        facts.findall("dd"), [source, connection, "已发现", match, "示例简历 · 第一版", material, hint],
        strict=True,
    ):
        assert expected in visible_text(field)


def test_todo_opens_the_same_jobsdb_alias_as_the_platform_row(client):
    home = page(client, "/")
    target = home.find(".//aside[@class='reminder']/a").attrib["href"]
    inbox = page(client, target)
    assert visible_text(inbox.find(".//h1")) == "待处理"
    todo, = inbox.findall(".//article[@class='panel ticket']")
    for label in ("材料确认", "松间设计（示例）", "JobsDB", "产品设计师",
                  "确认这个岗位可以使用哪一版简历。"):
        assert label in visible_text(todo)
    details_link = todo.find(".//a")
    assert visible_text(details_link) == "查看材料"
    platform = page(client, "/platforms/jobsdb")
    assert platform.find(f".//a[@class='job'][@href='{details_link.attrib['href']}']") is not None
    assert visible_text(page(client, details_link.attrib["href"]).find(".//h1")) == "产品设计师"


@pytest.fixture
def no_todo_client(client, sample_data):
    sample_data.execute("DELETE FROM todo")
    return client


def test_no_todos_hides_home_reminder_and_shows_inbox_empty_state(no_todo_client):
    home = page(no_todo_client, "/")
    assert home.find(".//aside[@class='reminder']") is None
    inbox_link = home.find(".//nav/a[.='待处理']")
    inbox = page(no_todo_client, inbox_link.attrib["href"])
    assert "暂无待处理事项。" in visible_text(inbox.find(".//main"))
    assert inbox.findall(".//article") == []


def test_platform_rows_follow_recorded_list_membership(issue_3_client, sample_data):
    sample_data.execute("INSERT INTO platform_list VALUES ('jobsdb', '简历不匹配')")
    sample_data.execute("UPDATE vacancy_alias SET list_name = '简历不匹配' WHERE id = 'jobsdb-cedar'")
    listing = page(issue_3_client, "/platforms/jobsdb")
    row, = listing.findall(".//a[@class='job']")
    assert "松间设计（示例）" in visible_text(row)
    assert row is listing.find(".//section[@aria-label='简历不匹配']//li/a")
    assert listing.find(".//section[@aria-label='已发现']//li/a") is None
    detail = page(issue_3_client, row.attrib["href"])
    assert "简历不匹配" in [visible_text(field) for field in detail.findall(".//details/dl/dd")]


@pytest.fixture
def completed_goal_client(client, sample_data):
    # Keep the blocked next step to exercise precedence for the same alias.
    sample_data.executescript("""
        INSERT INTO vacancy_completion
        VALUES ('jobsdb-cedar', '确认材料', '示例依据：本岗可使用示例简历 · 第一版。');
        UPDATE vacancy_alias SET material_status = '已确认', blocked_step = '登录 JobsDB 后才能申请。'
        WHERE id = 'jobsdb-cedar';
        UPDATE vacancy_step SET progress = '已确认', note = '已确认本岗使用的示例简历版本。', tone = 'past'
        WHERE alias_id = 'jobsdb-cedar' AND position = 3;
        UPDATE vacancy_step SET note = '材料已确认，申请仍需平台登录。'
        WHERE alias_id = 'jobsdb-cedar' AND position = 4;
        DELETE FROM todo WHERE alias_id = 'jobsdb-cedar';
    """)
    return client


def test_completed_current_goal_is_shown_in_both_row_and_detail(completed_goal_client):
    listing = page(completed_goal_client, "/platforms/jobsdb")
    row = listing.find(".//section[@aria-label='已发现']//a[@class='job']")
    assert row.attrib["href"] == "/vacancies/jobsdb-cedar"
    assert "已完成" in visible_text(row.find(".//div[@class='job-action']/span"))
    detail = page(completed_goal_client, row.attrib["href"])
    assert visible_text(detail.find(".//div[@class='detail-heading']/span")) == "已完成"
    next_step = visible_text(detail.find(".//aside[@class='panel next-step']/p"))
    assert next_step == visible_text(row.find(".//div[@class='job-action']/p"))
    assert "确认材料" in next_step
    assert "示例依据：本岗可使用示例简历 · 第一版。" in visible_text(detail.find(".//details"))


def test_evidence_for_a_different_goal_does_not_complete_the_job(client, sample_data):
    sample_data.execute("""
        INSERT INTO vacancy_completion
        VALUES ('jobsdb-cedar', '完成预筛', '示例依据：本机预筛已通过。')
    """)
    listing = page(client, "/platforms/jobsdb")
    row = listing.find(".//section[@aria-label='已发现']//a[@class='job']")
    assert visible_text(row.find(".//div[@class='job-action']/span")) == "卡住需处理"
    detail = page(client, row.attrib["href"])
    assert visible_text(detail.find(".//div[@class='detail-heading']/span")) == "卡住需处理"


def test_boss_greeting_shows_unresolved_contact_without_retry(evidence_only_client):
    listing = page(evidence_only_client, "/platforms/boss")
    group = listing.find(".//section[@aria-label='已打招呼']")
    assert group is not None
    assert visible_text(group.find(".//h2")) == "已打招呼"
    row, = group.findall(".//a[@class='job']")
    assert listing.findall(".//a[@class='job']") == [row]
    assert visible_text(row.find(".//h3")) == "数据分析师"
    assert "汀岸科技（示例）" in visible_text(row)
    assert visible_text(row.find(".//span[@class='badge violet']")) == "结果不明别重试"
    assert visible_text(row.find(".//p[@class='evidence-summary']")) == "首联结果待核对"

    detail = page(evidence_only_client, row.attrib["href"])
    assert visible_text(detail.find(".//h1")) == "数据分析师"
    assert "汀岸科技（示例）" in visible_text(detail.find(".//div[@class='detail-heading']"))
    assert visible_text(detail.find(".//div[@class='detail-heading']/span")) == "结果不明别重试"
    assert visible_text(detail.find(".//p[@class='evidence-summary']")) == "首联结果待核对"
    next_step = "核对原会话里是否有本次消息。"
    assert visible_text(row.find(".//div[@class='job-action']/p")) == next_step
    assert visible_text(detail.find(".//aside[@class='panel next-step']/p")) == next_step

    steps = detail.findall(".//section[@class='panel timeline']/ol/li")
    assert [visible_text(step.find(".//strong")) for step in steps] == [
        "发现", "匹配", "备料", "首联", "回执",
    ]
    assert "已占位" in visible_text(steps[3])
    assert "缺对应回执" in visible_text(steps[4])
    clues = detail_facts(detail)
    for label in ("已占位", "缺对应回执", "缺证明的旧成功标记仅供核对"):
        assert label in clues["核对线索"]
    assert "完成依据" not in clues
    assert "旧成功" not in visible_text(row)
    assert visible_text(detail.find(".//main")).count("旧成功") == 1
    for document in (listing, detail):
        assert not any("重试" in visible_text(link).replace("结果不明别重试", "")
                       for link in document.findall(".//a"))
        assert not any(element.tag in {"form", "button", "input"} for element in document.iter())


def test_jobsdb_shows_application_proof_separately_from_attachment_verification(evidence_only_client):
    listing = page(evidence_only_client, "/platforms/jobsdb")
    group = listing.find(".//section[@aria-label='已发送简历']")
    assert group is not None
    assert visible_text(group.find(".//h2")) == "已发送简历"
    row, = group.findall(".//a[@class='job']")
    assert listing.findall(".//a[@class='job']") == [row]
    assert visible_text(row.find(".//h3")) == "运营分析师"
    assert "禾序研究（示例）" in visible_text(row)
    assert visible_text(row.find(".//div[@class='job-action']/span")) == "已完成"
    summary = "申请已提交、附件接收待核实"
    assert visible_text(row.find(".//p[@class='evidence-summary']")) == summary

    detail = page(evidence_only_client, row.attrib["href"])
    assert visible_text(detail.find(".//h1")) == "运营分析师"
    assert "禾序研究（示例）" in visible_text(detail.find(".//div[@class='detail-heading']"))
    assert visible_text(detail.find(".//div[@class='detail-heading']/span")) == "已完成"
    assert visible_text(detail.find(".//p[@class='evidence-summary']")) == summary
    next_step = "申请已提交，核对附件是否被接收。"
    assert visible_text(row.find(".//div[@class='job-action']/p")) == next_step
    assert visible_text(detail.find(".//aside[@class='panel next-step']/p")) == next_step

    steps = detail.findall(".//section[@class='panel timeline']/ol/li")
    assert [visible_text(step.find(".//strong")) for step in steps] == [
        "发现", "匹配", "备料", "申请", "回执",
    ]
    assert "平台回执确认本岗申请已提交" in visible_text(steps[3])
    assert "附件接收待核实" in visible_text(steps[4])
    facts = detail_facts(detail)
    assert "申请提交回执确认本岗申请已提交" in facts["完成依据"]
    assert "附件" not in facts["完成依据"]
    assert "核对同一申请的附件名称和接收凭据" in facts["核对线索"]
    assert "附件已接收" not in visible_text(detail)


def test_status_precedence_for_the_same_platform_alias(completed_goal_client, sample_data):
    client = completed_goal_client
    detail_path = "/vacancies/jobsdb-cedar"
    verification_step = "核对本次申请是否有对应回执。"

    def assert_status_on_both_pages(expected_status, expected_step):
        listing = page(client, "/platforms/jobsdb")
        row = listing.find(f".//a[@class='job'][@href='{detail_path}']")
        detail = page(client, row.attrib["href"])
        assert visible_text(row.find(".//div[@class='job-action']/span")) == expected_status
        assert visible_text(detail.find(".//div[@class='detail-heading']/span")) == expected_status
        assert visible_text(row.find(".//div[@class='job-action']/p")) == expected_step
        assert visible_text(detail.find(".//aside[@class='panel next-step']/p")) == expected_step

    assert_status_on_both_pages("已完成", "已完成「确认材料」。")

    sample_data.execute("""
        INSERT INTO vacancy_evidence
        VALUES ('jobsdb-cedar', '申请结果待核对', ?, 1, 0)
    """, (verification_step,))
    assert_status_on_both_pages("结果不明别重试", verification_step)


@pytest.mark.parametrize("existing_ledger", [False, True], ids=["fresh", "upgrade-v1"])
def test_evidence_samples_are_available_after_start_and_restart(data_dir, existing_ledger):
    if existing_ledger:
        data_dir.mkdir()
        initial_sql = Path(__file__).resolve().parents[1] / "jobpilot" / "initial.sql"
        with closing(sqlite3.connect(data_dir / "jobpilot.sqlite3", autocommit=True)) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript(initial_sql.read_text(encoding="utf-8"))
            db.execute("INSERT INTO platform_list VALUES ('boss', '已打招呼')")
            db.execute("UPDATE vacancy SET title = '数据运营（已有账本）' WHERE id = 'shio'")
            db.execute("PRAGMA user_version = 1")

    for _ in range(2):
        client = create_app(data_dir).test_client()
        home = page(client, "/")
        cards = home.findall(".//ul[@class='platform-cards']/li/a")
        assert len(cards) == 2 and all("2 个岗位" in visible_text(card) for card in cards)
        assert "有 1 件事等你处理" in visible_text(home.find(".//aside[@class='reminder']"))
        assert len(page(client, "/inbox").findall(".//article[@class='panel ticket']")) == 1
        for channel, original_id, original_title, new_id in (
            ("boss", "boss-shio", "数据运营（已有账本）" if existing_ledger else "数据运营", "boss-tide"),
            ("jobsdb", "jobsdb-cedar", "产品设计师", "jobsdb-field"),
        ):
            listing = page(client, f"/platforms/{channel}")
            links = {row.attrib["href"] for row in listing.findall(".//a[@class='job']")}
            assert links == {f"/vacancies/{original_id}", f"/vacancies/{new_id}"}
            assert visible_text(page(client, f"/vacancies/{original_id}").find(".//h1")) == original_title


def test_navigation_and_assets_stay_local_and_read_only(client):
    pending = {"/"}
    visited = set()
    assets = set()
    while pending:
        path = pending.pop()
        visited.add(path)
        document = page(client, path)
        nav_links = document.findall(".//nav/a")
        assert [(visible_text(link), link.attrib["href"]) for link in nav_links] == [
            ("工作台", "/"), ("待处理", "/inbox"),
        ]
        assert not any(element.tag in {"form", "input", "button", "iframe", "base"}
                       for element in document.iter())
        assert "CONTACTED" not in visible_text(document)
        assert "UNKNOWN" not in visible_text(document)
        assert "EXCEPTION" not in visible_text(document)
        for element in document.iter():
            for attribute in ("href", "src"):
                target = element.get(attribute)
                if target is None:
                    continue
                local = urlsplit(target)
                assert not local.scheme and not local.netloc
                if local.path:
                    assert local.path.startswith("/")
                    if element.tag == "a":
                        pending.add(local.path)
                    else:
                        assets.add(local.path)
                else:
                    assert local.fragment
                    assert document.find(f".//*[@id='{local.fragment}']") is not None
        pending -= visited
        assert client.post(path).status_code == 405
        policy = client.get(path).headers.get("Content-Security-Policy", "")
        assert "default-src 'none'" in policy and "form-action 'none'" in policy

    assert visited == {
        "/", "/inbox", "/platforms/boss", "/platforms/jobsdb",
        "/vacancies/boss-shio", "/vacancies/jobsdb-cedar",
        "/vacancies/boss-tide", "/vacancies/jobsdb-field",
    }
    assert assets == {"/static/app.css", "/static/vacancy.js"}
    for path in assets:
        assert client.get(path).status_code == 200
    css = client.get("/static/app.css").get_data(as_text=True)
    assert "@import" not in css and "url(" not in css
