import sqlite3
from contextlib import closing
from html.parser import HTMLParser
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


def page(client, path):
    response = client.get(path)
    assert response.status_code == 200, path
    parser = PageParser()
    parser.feed(response.get_data(as_text=True))
    parser.close()
    return parser.tree.close()


def visible_text(element):
    return " ".join(" ".join(element.itertext()).split())


def test_home_shows_two_jobs_and_one_todo(client):
    home = page(client, "/")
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
    client, platform, company, role, status, next_step, other_company,
):
    home = page(client, "/")
    card = next(card for card in home.findall(".//ul[@class='platform-cards']/li/a")
                if visible_text(card.find("h2")) == platform)
    listing = page(client, card.attrib["href"])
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
    row = listing.find(".//a[@class='job']")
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
        assert page(client, link.attrib["href"]).find(".//a[@class='job']").attrib["href"] == (
            row.attrib["href"]
        )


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
    detail = page(client, listing.find(".//a[@class='job']").attrib["href"])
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
    assert details_link.attrib["href"] == platform.find(".//a[@class='job']").attrib["href"]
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


def test_platform_rows_follow_recorded_list_membership(client, sample_data):
    sample_data.execute("INSERT INTO platform_list VALUES ('jobsdb', '简历不匹配')")
    sample_data.execute("UPDATE vacancy_alias SET list_name = '简历不匹配' WHERE id = 'jobsdb-cedar'")
    listing = page(client, "/platforms/jobsdb")
    row, = listing.findall(".//a[@class='job']")
    assert "松间设计（示例）" in visible_text(row)
    assert row is listing.find(".//section[@aria-label='简历不匹配']//li/a")
    assert listing.find(".//section[@aria-label='已发现']//li/a") is None
    detail = page(client, row.attrib["href"])
    assert "简历不匹配" in [visible_text(field) for field in detail.findall(".//details/dl/dd")]


@pytest.fixture
def completed_goal_client(client, sample_data):
    # Keep the blocked next step to exercise precedence for the same alias.
    sample_data.executescript("""
        INSERT INTO vacancy_completion
        VALUES ('jobsdb-cedar', '确认材料', '示例依据：本岗可使用示例简历 · 第一版。');
        UPDATE vacancy_alias SET material_status = '已确认' WHERE id = 'jobsdb-cedar';
        UPDATE vacancy_step SET progress = '已确认', note = '已确认本岗使用的示例简历版本。', tone = 'past'
        WHERE alias_id = 'jobsdb-cedar' AND position = 3;
        UPDATE vacancy_step SET note = '材料已确认，申请仍需平台登录。'
        WHERE alias_id = 'jobsdb-cedar' AND position = 4;
        DELETE FROM todo WHERE alias_id = 'jobsdb-cedar';
    """)
    return client


def test_completed_current_goal_is_shown_in_both_row_and_detail(completed_goal_client):
    listing = page(completed_goal_client, "/platforms/jobsdb")
    row = listing.find(".//a[@class='job']")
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
    row = listing.find(".//a[@class='job']")
    assert visible_text(row.find(".//div[@class='job-action']/span")) == "卡住需处理"
    detail = page(client, row.attrib["href"])
    assert visible_text(detail.find(".//div[@class='detail-heading']/span")) == "卡住需处理"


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
    }
    assert assets == {"/static/app.css", "/static/vacancy.js"}
    for path in assets:
        assert client.get(path).status_code == 200
    css = client.get("/static/app.css").get_data(as_text=True)
    assert "@import" not in css and "url(" not in css
