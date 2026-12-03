import json
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock
from urllib.parse import urlsplit
from xml.etree.ElementTree import TreeBuilder

import pytest

from apply_worker import ANSWERS, FILE, JOB, KEY, FakeAI, Source, fake_codex, save_gate_job, write_ai_config
from jobpilot import create_app, jobsdb_apply, jobsdb_apply_cli, jobsdb_delivery, jobsdb_live, ledger, storage
from test_jobsdb_delivery import JD as FORM_JD, JOB as FORM_JOB, URL as FORM_URL, submitting_browser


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
    placeholders = ", ".join("?" for _ in alias_ids)
    for table in ("todo", "vacancy_step", "vacancy_completion", "vacancy_evidence"):
        db.execute(f"DELETE FROM {table} WHERE alias_id IN ({placeholders})", alias_ids)
    db.execute(f"DELETE FROM vacancy_alias WHERE id IN ({placeholders})", alias_ids)


PLATFORM_BROWSING_ALIASES = ("boss-kita", "jobsdb-naze", "offertoday-isle")


@pytest.fixture
def issue_5_client(client, sample_data):
    remove_sample_jobs(sample_data, ("boss-tide", "jobsdb-field"))
    return client


@pytest.fixture
def issue_3_client(client, sample_data):
    remove_sample_jobs(sample_data, ("boss-tide", "jobsdb-field", *PLATFORM_BROWSING_ALIASES))
    return client


@pytest.fixture
def evidence_only_client(client, sample_data):
    remove_sample_jobs(sample_data, ("boss-shio", "jobsdb-cedar", *PLATFORM_BROWSING_ALIASES))
    return client


def page(client, path):
    response = client.get(path)
    assert response.status_code == 200, path
    return parse_page(response)


def parse_page(response):
    parser = PageParser()
    parser.feed(response.get_data(as_text=True))
    parser.close()
    return parser.tree.close()


def visible_text(element):
    return " ".join(" ".join(element.itertext()).split())


def definition_values(facts):
    return {
        visible_text(label): visible_text(value)
        for label, value in zip(facts.findall("dt"), facts.findall("dd"), strict=True)
    }


def detail_facts(detail):
    return definition_values(detail.find(".//details/dl"))


def test_profile_shows_local_management_and_platform_summary(client, app):
    profile = page(client, "/profile")
    assert visible_text(profile.find(".//h1")) == "公共简历"
    assert [visible_text(heading) for heading in profile.findall(".//h2")] == [
        "公共资料", "本机简历", "平台简历", "当前投递材料",
    ]
    assert [(visible_text(link), link.get("href"), link.get("aria-current"))
            for link in profile.findall(".//nav/a")] == [
        ("工作台", "/", None), ("公共简历", "/profile", "page"), ("待处理", "/inbox", None), ("评分池", "/pool", None),
    ]
    assert profile.find(".//footer/a[@href='/'][.='返回工作台']") is not None
    assert profile.find(".//script") is None
    assert {rule.endpoint: rule.rule for rule in app.url_map.iter_rules() if "POST" in rule.methods} == {
        "deliver": "/vacancies/<alias_id>/deliver",
        "score_vacancy": "/pool/<alias_id>/score",
        "authorization": "/platforms/<channel>/authorization",
        "save_fact": "/profile/facts",
        "delete_fact": "/profile/facts/delete",
        "upload_resume": "/profile/resumes",
        "delete_resume": "/profile/resumes/delete",
        "set_delivery": "/profile/delivery",
        "upload_jobsdb_resume": "/platforms/jobsdb/resumes/upload",
        "download_jobsdb_resume": "/platforms/jobsdb/resumes/<document>/download",
        "delete_jobsdb_resume": "/platforms/jobsdb/resumes/<document>/delete",
        "default_jobsdb_resume": "/platforms/jobsdb/resumes/<document>/default",
    }


def test_profile_lists_only_regular_local_resume_metadata(client, data_dir):
    selector = ".//section[@aria-labelledby='local-resumes-heading']"
    assert "还没有本机简历" in visible_text(page(client, "/profile").find(selector))
    resumes = data_dir / "resumes"
    resumes.mkdir()
    assert "还没有本机简历" in visible_text(page(client, "/profile").find(selector))

    resume = resumes / "示例.pdf"
    resume.write_bytes(b"private resume bytes".ljust(71066, b" "))
    stamp = datetime(2025, 2, 3, 14, 25).timestamp()
    os.utime(resume, (stamp, stamp))
    (resumes / "linked.pdf").symlink_to(resume)
    (resumes / "subdirectory").mkdir()
    os.mkfifo(resumes / "named-pipe")

    section = page(client, "/profile").find(selector)
    assert [visible_text(row.find("div")) for row in section.findall("./ul/li")] == [
        "示例.pdf 69.4 KiB · 2025-02-03 14:25",
    ]
    assert not section.findall(".//a")
    assert "private resume bytes" not in visible_text(section)


def test_profile_uploads_local_resume(client, data_dir):
    name = "示例 简历.pdf"
    payload = b"private CV content"
    response = client.post("/profile/resumes", data={
        "csrf_token": token(client, "/profile"), "file": (BytesIO(payload), name),
    })
    assert response.status_code == 303
    assert response.location == "/profile#local-resumes"
    folder = data_dir / "resumes"
    assert folder.stat().st_mode & 0o777 == 0o700
    resume = folder / name
    assert resume.read_bytes() == payload
    row = visible_text(page(client, "/profile").find(".//section[@id='local-resumes']/ul/li"))
    modified = datetime.fromtimestamp(resume.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    assert name in row and f"{len(payload)} B · {modified}" in row
    assert payload.decode() not in row
    upload = page(client, "/profile").find(".//form[@action='/profile/resumes']")
    assert upload.get("enctype") == "multipart/form-data"
    assert upload.find("label/input[@type='file']").get("accept") == ".pdf,.doc,.docx,.txt,.rtf"


def post_profile(client, suffix, **fields):
    return client.post("/profile/" + suffix, data={"csrf_token": token(client, "/profile"), **fields})


def test_profile_resume_upload_does_not_overwrite(client, data_dir):
    name = "example.PDF"
    assert post_profile(client, "resumes", file=(BytesIO(b"old"), name)).status_code == 303
    response = post_profile(client, "resumes", file=(BytesIO(b"new"), name))
    assert response.status_code == 400
    assert "同名" in response.get_data(as_text=True)
    assert (data_dir / "resumes" / name).read_bytes() == b"old"


@pytest.mark.parametrize("name", [
    "", ".", "..", ".hidden.pdf", "example.exe", "../example.pdf", "child/example.pdf",
    r"child\example.pdf", "nul\0.pdf", "control\x7f.pdf", "browser%0D%0A.pdf", "名" * 117 + ".pdf",
])
def test_profile_rejects_unsafe_upload_names(client, data_dir, name):
    response = post_profile(client, "resumes", file=(BytesIO(b"sample"), name))
    assert response.status_code == 400
    assert not (data_dir / "resumes").exists()
    assert not (data_dir / "example.pdf").exists()


def test_profile_rejects_folded_multipart_filename(client, data_dir):
    csrf = token(client, "/profile").encode()
    body = (
        b'preamble--test-boundary\r\nContent-Disposition: form-data; name="file"; filename="A\r\n B.pdf"'
        b'\r\nContent-Type: application/pdf\r\n\r\nsample\r\n'
        b'--test-boundary\r\nContent-Disposition: form-data; name="csrf_token"\r\n\r\n'
        + csrf + b'\r\n--test-boundary--\r\n'
    )
    response = client.post("/profile/resumes", data=body, content_type="multipart/form-data; boundary=test-boundary")
    assert response.status_code == 400
    assert "反斜杠或换行" in response.get_data(as_text=True)
    assert not (data_dir / "resumes").exists()


@pytest.mark.parametrize("size, status", [
    (5 * 1024 * 1024, 303), (5 * 1024 * 1024 + 1, 400), (6 * 1024 * 1024, 413),
])
def test_profile_resume_upload_limits(client, data_dir, size, status):
    response = post_profile(client, "resumes", file=(BytesIO(b"x" * size), "sample.txt"))
    assert response.status_code == status
    resume = data_dir / "resumes" / "sample.txt"
    if status == 303:
        assert resume.stat().st_size == size
    else:
        assert not resume.exists()
        assert response.get_data(as_text=True)


def test_profile_resume_actions_reject_linked_directories_and_files(client, data_dir, tmp_path):
    original = tmp_path / "original"
    original.mkdir()
    outside = original / "outside.pdf"
    outside.write_bytes(b"keep")
    folder = data_dir / "resumes"
    folder.symlink_to(original, target_is_directory=True)
    assert post_profile(client, "resumes", file=(BytesIO(b"sample"), "inside.pdf")).status_code == 400
    assert post_profile(client, "resumes/delete", name=outside.name, confirm="1").status_code == 400
    assert post_profile(client, "delivery", name=outside.name).status_code == 400
    assert list(original.iterdir()) == [outside]

    folder.unlink()
    folder.mkdir()
    link = folder / "linked.pdf"
    link.symlink_to(outside)
    dangling = folder / "dangling.pdf"
    dangling.symlink_to(original / "missing.pdf")
    for entry in (link, dangling):
        assert post_profile(client, "resumes", file=(BytesIO(b"sample"), entry.name)).status_code == 400
        assert post_profile(client, "resumes/delete", name=entry.name, confirm="1").status_code == 400
        assert post_profile(client, "delivery", name=entry.name).status_code == 400
        assert entry.is_symlink()
    assert outside.read_bytes() == b"keep"
    assert not dangling.exists() and not (data_dir / "delivery.json").exists()


def test_profile_delete_requires_confirmation_and_local_nondelivery_file(client, data_dir):
    folder = data_dir / "resumes"
    folder.mkdir()
    outside = data_dir / "outside.pdf"
    outside.write_bytes(b"keep")
    directory = folder / "directory.pdf"
    directory.mkdir()
    active = folder / "active.pdf"
    active.write_bytes(b"active")
    old = folder / "old.pdf"
    old.write_bytes(b"delete")
    config = data_dir / "delivery.json"
    config.write_text(json.dumps({"resume": str(active), "answers": {}}))
    for fields in (
        {"name": old.name}, {"name": old.name, "confirm": "0"},
        {"name": "../outside.pdf", "confirm": "1"}, {"name": str(outside), "confirm": "1"},
        {"name": directory.name, "confirm": "1"}, {"name": "missing.pdf", "confirm": "1"},
    ):
        assert post_profile(client, "resumes/delete", **fields).status_code == 400
    response = post_profile(client, "resumes/delete", name=active.name, confirm="1")
    assert response.status_code == 400 and "先更换投递简历" in response.get_data(as_text=True)
    assert post_profile(client, "resumes/delete", name=old.name, confirm="1").location == "/profile#local-resumes"
    assert outside.is_file() and directory.is_dir() and active.is_file() and not old.exists()
    assert json.loads(config.read_text())["resume"] == str(active)


def test_profile_setting_delivery_preserves_answers_and_metadata_atomically(client, data_dir, monkeypatch):
    name = "本机简历.docx"
    assert post_profile(client, "resumes", file=(BytesIO(b"sample"), name)).status_code == 303
    resume = data_dir / "resumes" / name
    config = data_dir / "delivery.json"
    original = {
        "resume": str(data_dir / "previous.pdf"), "document": "00000000-1111-2222-3333-444444444444",
        "answers": {"测试单选": "甲", "测试多选": ["甲", "乙"]}, "extension": {"keep": True},
    }
    config.write_text(json.dumps(original))
    expected = {key: value for key, value in original.items() if key != "document"} | {"resume": str(resume)}
    replace = os.replace
    calls = []

    def check_replace(source, target):
        assert target == config and source.parent == config.parent and source != config
        assert json.loads(source.read_text()) == expected
        assert json.loads(target.read_text()) == original
        calls.append(source)
        if len(calls) == 1:
            raise OSError("test replace failure")
        replace(source, target)

    monkeypatch.setattr(os, "replace", check_replace)
    failed = post_profile(client, "delivery", name=name)
    assert failed.status_code == 400 and json.loads(config.read_text()) == original
    assert not calls[0].exists()
    response = post_profile(client, "delivery", name=name)
    assert response.status_code == 303 and response.location == "/profile#local-resumes"
    assert json.loads(config.read_text()) == expected and len(calls) == 2 and not calls[1].exists()
    document = page(client, "/profile")
    row = document.find(".//section[@id='local-resumes']/ul/li")
    assert visible_text(row.find("./div/span[@class='badge done']")) == "当前投递"
    delete = row.find(".//form[@action='/profile/resumes/delete']")
    assert delete.find("label/input[@name='confirm']").attrib.keys() >= {"required", "disabled"}
    summary = document.find(".//section[@aria-labelledby='delivery-materials-heading']/dl")
    assert definition_values(summary)["问卷答案"] == "2 条"


@pytest.mark.parametrize("contents", [None, "{", '{"resume":"/old.pdf","answers":{"q":[]}}'])
def test_profile_can_replace_missing_or_invalid_delivery_settings(client, data_dir, contents):
    name = "sample.rtf"
    config = data_dir / "delivery.json"
    if contents is not None:
        config.write_text(contents)
    assert post_profile(client, "resumes", file=(BytesIO(b"sample"), name)).status_code == 303
    response = post_profile(client, "delivery", name=name)
    assert response.status_code == 303
    notice = page(client, "/profile").find(".//section[@id='local-resumes']/p[@role='status']")
    if contents is not None:
        assert "原 delivery.json 无效" in visible_text(notice)
    else:
        assert notice is None
    assert json.loads(config.read_text()) == {"resume": str(data_dir / "resumes" / name), "answers": {}}


def test_profile_resume_actions_refuse_a_linked_delivery_config(client, data_dir):
    name = "sample.pdf"
    assert post_profile(client, "resumes", file=(BytesIO(b"sample"), name)).status_code == 303
    original = data_dir / "original.json"
    original.write_text("{}")
    config = data_dir / "delivery.json"
    config.symlink_to(original)
    assert post_profile(client, "delivery", name=name).status_code == 400
    assert post_profile(client, "resumes/delete", name=name, confirm="1").status_code == 400
    assert config.is_symlink() and original.read_text() == "{}"
    assert (data_dir / "resumes" / name).is_file()


def test_profile_cannot_delete_a_resume_concurrently_selected_for_delivery(app, client, data_dir):
    name = "sample.pdf"
    resume = data_dir / "resumes" / name
    config = data_dir / "delivery.json"
    assert post_profile(client, "resumes", file=(BytesIO(b"sample"), name)).status_code == 303
    start = Barrier(2, timeout=5)

    def write(suffix):
        with app.test_client() as writer:
            csrf = token(writer, "/profile")
            start.wait()
            return writer.post("/profile/" + suffix, data={
                "csrf_token": csrf, "name": name, "confirm": "1",
            }).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        setting = pool.submit(write, "delivery")
        deleting = pool.submit(write, "resumes/delete")
        results = setting.result(), deleting.result()
    assert results in ((303, 400), (400, 303))
    assert config.exists() == resume.exists() == (results[0] == 303)


def test_profile_does_not_delete_previous_resume_while_delivery_is_running(client, data_dir):
    for name in ("old.pdf", "new.pdf"):
        assert post_profile(client, "resumes", file=(BytesIO(b"sample"), name)).status_code == 303
    assert post_profile(client, "delivery", name="old.pdf").status_code == 303
    previous = data_dir / "resumes" / "old.pdf"
    with jobsdb_apply.run_lock(data_dir):
        assert post_profile(client, "delivery", name="new.pdf").status_code == 303
        response = post_profile(client, "resumes/delete", name=previous.name, confirm="1")
        assert response.status_code == 409 and previous.exists()
    assert post_profile(client, "resumes/delete", name=previous.name, confirm="1").status_code == 303
    assert not previous.exists()


def test_profile_delete_locks_out_first_cli_delivery_before_unlink(client, data_dir, monkeypatch):
    name = "sample.pdf"
    assert post_profile(client, "resumes", file=(BytesIO(b"sample"), name)).status_code == 303
    unlink = os.unlink
    checked = False

    def check_unlink(path, *, dir_fd=None):
        nonlocal checked
        if path == name and dir_fd is not None:
            with pytest.raises(jobsdb_apply.RunLocked), jobsdb_apply.run_lock(data_dir):
                pytest.fail("CLI acquired the lock while a resume was being deleted")
            checked = True
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", check_unlink)
    assert post_profile(client, "resumes/delete", name=name, confirm="1").status_code == 303
    assert checked and not (data_dir / "resumes" / name).exists()


def test_profile_summarizes_delivery_materials(client, data_dir, sample_data, monkeypatch):
    resume = data_dir / "简历.pdf"
    resume.write_bytes(b"private resume content")
    document = "00000000-1111-2222-3333-444444444444"
    config = {"resume": str(resume), "document": document,
              "answers": {"private question": "private answer", "choices": ["first", "second"]}}
    path = data_dir / "delivery.json"
    path.write_text(json.dumps(config), encoding="utf-8")

    def reject_resume_open(file, *args, **kwargs):
        assert file != resume, "The profile page opened a resume"
        return original_open(file, *args, **kwargs)

    original_open = Path.open
    monkeypatch.setattr(Path, "open", reject_resume_open)
    monkeypatch.setattr(jobsdb_apply, "read_resume", reject_resume_open)
    selector = ".//section[@aria-labelledby='delivery-materials-heading']"
    profile = page(client, "/profile")
    fields = definition_values(profile.find(selector + "/dl"))
    assert str(resume) in fields["简历路径"] and "存在，可读取的常规文件" in fields["简历路径"]
    assert document in fields["平台文档"] and "未出现在 JobsDB 简历库快照中" in fields["平台文档"]
    assert fields["问卷答案"] == "2 条"
    assert all(secret not in visible_text(profile) for secret in (
        "private resume content", "private question", "private answer", "choices", "first", "second",
    ))

    sample_data.execute("INSERT INTO jobsdb_document VALUES (?,?,?,?,?,?)",
                        (document, "示例.pdf", 1, 0, "Added today", 3))
    fields = definition_values(page(client, "/profile").find(selector + "/dl"))
    assert fields["平台文档"] == document

    del config["document"]
    path.write_text(json.dumps(config), encoding="utf-8")
    fields = definition_values(page(client, "/profile").find(selector + "/dl"))
    assert fields["平台文档"] == "未指定（将上传新文件）"


@pytest.mark.parametrize(("contents", "message"), [
    (None, "找不到 delivery.json"),
    ("{", "JSON 格式无效"),
    ('{"resume": 12, "answers": {}}', "resume 须为有效的绝对路径字符串"),
    ('{"resume": "/sample.pdf", "answers": []}', "答案必须是 JSON 对象"),
    ('{"resume": "/sample.pdf", "answers": {}, "document": 12}', "document 需要平台文档 UUID"),
    ('{"resume": "/\\ud800.pdf", "answers": {}}', "resume 包含无效字符"),
])
def test_profile_reports_delivery_configuration_errors(client, data_dir, contents, message):
    if contents is not None:
        (data_dir / "delivery.json").write_text(contents, encoding="utf-8")
    profile = page(client, "/profile")
    section = profile.find(".//section[@aria-labelledby='delivery-materials-heading']")
    assert message in visible_text(section)


def test_profile_checks_delivery_resume_paths_without_following_symlinks(client, data_dir):
    resume = data_dir / "configured.pdf"
    (data_dir / "delivery.json").write_text(json.dumps({"resume": str(resume), "answers": {}}), encoding="utf-8")
    selector = ".//section[@aria-labelledby='delivery-materials-heading']/dl"
    assert "不存在" in definition_values(page(client, "/profile").find(selector))["简历路径"]

    resume.mkdir()
    assert "存在，不可用（非常规文件）" in definition_values(page(client, "/profile").find(selector))["简历路径"]

    resume.rmdir()
    target = data_dir / "target.pdf"
    target.write_bytes(b"sample")
    resume.symlink_to(target)
    assert "存在，不可用（符号链接）" in definition_values(page(client, "/profile").find(selector))["简历路径"]


def test_home_shows_three_platform_links_and_a_disabled_website_card(client):
    home = page(client, "/")
    *platforms, website = home.findall(".//ul[@class='platform-cards']/li")
    assert len(platforms) == 3
    assert "JobsDB 已接入真实岗位与投递；Boss 与 OfferToday 仍为本地样本。" in visible_text(home)
    for card, (channel, name, connection, capability, counts) in zip(platforms, (
        ("boss", "Boss 直聘", "本地样本", "文字首联", "3 个样本岗位 · 2 个待跟进"),
        ("jobsdb", "JobsDB", "真实数据 · 可从岗位页或命令行发起投递", "单岗申请", "0 个真实岗位 · 3 个样本岗位 · 2 个待跟进"),
        ("offertoday", "OfferToday", "本地样本", "读取公开岗位", "1 个样本岗位 · 1 个待跟进"),
    ), strict=True):
        link = card.find("./a")
        assert visible_text(link.find("h2")) == name
        assert link.attrib["href"] == f"/platforms/{channel}"
        assert visible_text(page(client, link.attrib["href"]).find(".//h1")) == name
        assert connection in visible_text(link)
        assert capability in visible_text(link)
        assert visible_text(link.find("./p[@class='platform-stats']")) == counts

    disabled = website.find("./article[@class='panel platform-card platform-card-disabled']")
    assert disabled is not None
    assert visible_text(disabled.find("h2")) == "官网"
    assert "未配置" in visible_text(disabled)
    assert "0 个岗位" in visible_text(disabled)
    assert website.find(".//a") is None
    assert website.find(".//*[@tabindex]") is None
    assert client.get("/platforms/website").status_code == 404


@pytest.mark.parametrize("variant, followups", [
    ("baseline", (1, 1, 1)),
    ("completed-in-discovered", (0, 1, 1)),
    ("blocked-in-mismatch", (1, 0, 1)),
])
def test_followup_counts_exclude_completed_or_mismatched_jobs(
    issue_5_client, sample_data, variant, followups,
):
    if variant == "completed-in-discovered":
        sample_data.execute("""
            INSERT INTO vacancy_completion
            VALUES ('boss-shio', '读取岗位要求', '示例依据：已记录岗位要求。')
        """)
        listing = page(issue_5_client, "/platforms/boss")
        row = listing.find(".//section[@aria-label='已发现']//a[@href='/vacancies/boss-shio']")
        assert visible_text(row.find(".//div[@class='job-action']/span")) == "已完成"
    elif variant == "blocked-in-mismatch":
        sample_data.execute("""
            UPDATE vacancy_alias SET list_name = '简历不匹配' WHERE id = 'jobsdb-cedar'
        """)
        listing = page(issue_5_client, "/platforms/jobsdb")
        row = listing.find(".//section[@aria-label='简历不匹配']//a[@href='/vacancies/jobsdb-cedar']")
        assert visible_text(row.find(".//div[@class='job-action']/span")) == "卡住需处理"

    cards = page(issue_5_client, "/").findall(".//ul[@class='platform-cards']/li/a")
    for card, total, followup in zip(cards, (2, 2, 1), followups, strict=True):
        assert f"{total} 个样本岗位 · {followup} 个待跟进" in visible_text(card)


@pytest.mark.parametrize("channel, expected", [
    ("boss", [
        ("已发现", ("boss-shio",)),
        ("已打招呼", ("boss-tide",)),
        ("已发送简历", ()),
        ("简历不匹配", ("boss-kita",)),
    ]),
    ("jobsdb", [
        ("已发现", ("jobsdb-cedar",)),
        ("已发送简历", ("jobsdb-field",)),
        ("简历不匹配", ("jobsdb-naze",)),
    ]),
    ("offertoday", [
        ("已发现", ("offertoday-isle",)),
        ("简历不匹配", ()),
    ]),
], ids=["boss", "jobsdb", "offertoday"])
def test_platform_shows_its_supported_lists_counts_and_linked_rows(client, channel, expected):
    listing = page(client, f"/platforms/{channel}")
    groups = listing.findall(".//div[@class='job-groups']/section")
    assert [visible_text(group.find(".//h2")) for group in groups] == [name for name, _ in expected]
    all_rows = []
    for group, (_, aliases) in zip(groups, expected, strict=True):
        assert visible_text(group.find("./div/span")) == f"{len(aliases)} 个岗位"
        rows = group.findall("./ul/li/a[@class='job']")
        assert [row.attrib["href"] for row in rows] == [f"/vacancies/{alias}" for alias in aliases]
        for row in rows:
            detail = page(client, row.attrib["href"])
            assert visible_text(row.find(".//h3")) == visible_text(detail.find(".//h1"))
        all_rows.extend(rows)
    assert all_rows == listing.findall(".//a[@class='job']")

    if channel == "boss":
        empty = listing.find(".//section[@aria-label='已发送简历']")
        assert "双方互相打过招呼后才能发送简历" in visible_text(empty)
    elif channel == "offertoday":
        empty = listing.find(".//section[@aria-label='简历不匹配']")
        assert "暂无本机预筛不匹配样本" in visible_text(empty)


@pytest.mark.parametrize("channel, connection, supported, restricted, budget, resume, auto", [
    ("boss", "已连接", ("读取岗位", "文字首联", "双方互相打过招呼后发送简历"),
     ("正式申请不支持",), ("读取 20 个／已用 3", "文字首联 10 次／已用 2", "简历发送 5 次／已用 0"),
     "示例简历 · 第一版", "未启用（只读）"),
    ("offertoday", "只读可用", ("读取公开岗位",),
     ("首联", "简历发送", "申请", "关闭"), ("读取 20 个／已用 1", "外发 0 次"),
     "不适用", "不可用"),
], ids=["boss", "offertoday"])
def test_platform_settings_show_read_only_examples(
    client, channel, connection, supported, restricted, budget, resume, auto,
):
    listing = page(client, f"/platforms/{channel}")
    panel = listing.find(".//aside[@class='panel settings']")
    rendered = visible_text(panel)
    assert "本地样本（未接入）" in rendered
    assert "预置" in rendered
    assert not any(label in rendered for label in ("阈值", "%", "≥"))
    assert panel.findall(".//a") == []
    fields = definition_values(panel.find("./dl"))
    assert fields["连接示例"] == connection
    assert all(action in fields["允许动作"] for action in supported)
    assert all(action in fields["限制"] for action in restricted)
    assert all(amount in fields["预算（示例）"] for amount in budget)
    assert fields["简历版本"] == resume
    assert fields["AI 预筛"] == "开（示例，只读）"
    assert fields["AI 自动投递"] == auto


def test_jobsdb_settings_show_real_capabilities_and_no_sample_settings(client):
    listing = page(client, "/platforms/jobsdb")
    panel = listing.find(".//aside[@class='panel settings']")
    assert (
        "真实数据。可从岗位页或命令行发起投递。"
        "两个入口都在通过检查后自动提交一次，已送达的岗位会跳过。"
    ) in visible_text(panel)
    assert definition_values(panel.find("./dl")) == {
        "连接": "已接入", "允许动作": "读取岗位、单岗申请（内含简历）", "限制": "打招呼和独立发送简历不支持",
    }
    assert listing.find(".//a[.='查看登录待办']") is None
    limits = panel.find("./details")
    assert "open" not in limits.attrib
    assert visible_text(limits.find("summary")) == "内部限额"
    assert limits.find("./form[@method='post'][@action='/platforms/jobsdb/authorization']") is not None
    assert panel.find("./section[@id='resumes']") is not None


@pytest.mark.parametrize("channel, list_name, company, title, status, contact_label", [
    ("boss", "简历不匹配", "北屿资本（示例）", "研究助理", "已完成", "首联"),
    ("jobsdb", "简历不匹配", "南泽物流（示例）", "数据专员", "已完成", "申请"),
    ("offertoday", "已发现", "青屿信息（示例）", "软件工程师", "还没开始", "首联"),
], ids=["boss", "jobsdb", "offertoday"])
def test_platform_browsing_sample_detail_matches_its_row_and_returns_to_source(
    issue_5_client, channel, list_name, company, title, status, contact_label,
):
    platform_path = f"/platforms/{channel}"
    listing = page(issue_5_client, platform_path)
    row, = listing.findall(f".//section[@aria-label='{list_name}']//a[@class='job']")
    assert company in visible_text(row)
    assert visible_text(row.find(".//h3")) == title
    assert visible_text(row.find(".//div[@class='job-action']/span")) == status

    detail_path = row.attrib["href"]
    detail = page(issue_5_client, detail_path)
    assert visible_text(detail.find(".//h1")) == title
    heading = detail.find(".//div[@class='detail-heading']")
    assert company in visible_text(heading)
    assert visible_text(heading.find("./span")) == status
    assert "（示例）" in visible_text(heading.find("./div/p[last()]"))
    assert visible_text(detail.find(".//section[@class='panel job-summary']/p"))
    source = detail.find(".//a[@class='source-platform']")
    assert visible_text(source) == visible_text(listing.find(".//h1"))
    for link in (source, detail.find(".//footer/a")):
        assert link.attrib["href"] == platform_path
        returned = page(issue_5_client, link.attrib["href"])
        assert returned.find(f".//a[@href='{detail_path}']") is not None

    facts = detail_facts(detail)
    assert facts["所属列表"] == list_name
    row_next = visible_text(row.find(".//div[@class='job-action']/p"))
    detail_next = visible_text(detail.find(".//aside[@class='panel next-step']/p"))
    assert row_next == detail_next

    steps = detail.findall(".//section[@class='panel timeline']/ol/li")
    assert [visible_text(step.find(".//strong")) for step in steps] == [
        "发现", "匹配", "备料", contact_label, "回执",
    ]
    if list_name == "简历不匹配":
        for phrase in ("当前目标「完成预筛」", "仅为本机预筛", "差距较大"):
            assert phrase in detail_next
        assert "本机预筛" in facts["AI 匹配判断"]
        assert [visible_text(step.find(".//small")) for step in steps[2:]] == ["不用继续"] * 3
    else:
        assert detail_next == "等待工作台读取岗位要求。"
        assert visible_text(steps[3].find(".//small")) == "平台只读"


def test_offertoday_job_details_expand_in_place(issue_5_client):
    listing = page(issue_5_client, "/platforms/offertoday")
    row = listing.find(".//a[@class='job']")
    detail = page(issue_5_client, row.attrib["href"])
    disclosure = detail.find(".//details[@id='advanced']")
    assert "open" not in disclosure.attrib
    assert visible_text(disclosure.find("./summary")) == "高级 · 岗位细节"
    link = detail.find(".//aside[@class='panel next-step']/a")
    assert visible_text(link) == "查看岗位细节 ↓"
    assert link.attrib["href"] == "#" + disclosure.find("./dl").attrib["id"]
    assert detail.find(".//script[@src='/static/vacancy.js'][@defer]") is not None


def test_narrow_layout_keeps_platform_capabilities_and_next_steps_in_single_column(client):
    home = page(client, "/")
    assert "width=device-width" in home.find(".//meta[@name='viewport']").attrib["content"]
    cards = home.findall(".//ul[@class='platform-cards']/li/a")
    assert len(cards) == 3
    for card in cards:
        listing = page(client, card.attrib["href"])
        layout = listing.find(".//div[@class='platform-layout']")
        groups, settings = list(layout)
        assert groups.attrib["class"] == "job-groups"
        assert settings.attrib["class"] == "panel settings"
        actions = definition_values(settings.find("./dl"))["允许动作"]
        assert actions and actions in visible_text(card)
        for row in groups.findall(".//a[@class='job']"):
            assert visible_text(row.find("./div[@class='job-action']/p"))

    css = client.get("/static/app.css").get_data(as_text=True)
    narrow = css.partition("@media (max-width: 40rem)")[2]
    single_column = re.search(
        r"([^{}]+)\{\s*grid-template-columns:\s*(?:1fr|minmax\(0,\s*1fr\));\s*\}", narrow,
    )
    assert single_column is not None
    selectors = {selector.strip() for selector in single_column[1].split(",")}
    assert {".platform-cards", ".platform-layout"} <= selectors
    assert re.search(r"\.job-action\s*\{\s*grid-column:\s*1 / -1;", narrow)


def test_home_shows_two_jobs_and_one_todo(issue_3_client):
    home = page(issue_3_client, "/")
    boss, jobsdb, offertoday = home.findall(".//ul[@class='platform-cards']/li/a")
    assert [visible_text(card.find("h2")) for card in (boss, jobsdb)] == ["Boss 直聘", "JobsDB"]
    assert all("1 个样本岗位" in visible_text(card) for card in (boss, jobsdb))
    assert "0 个样本岗位" in visible_text(offertoday)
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


def test_todo_opens_the_same_jobsdb_alias_as_the_platform_row(issue_3_client):
    client = issue_3_client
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


def test_home_reminder_opens_ordered_sample_todos_with_their_recorded_targets(client):
    home = page(client, "/")
    reminder = home.find(".//aside[@class='reminder']")
    assert visible_text(reminder.find("p")) == "有 3 件事等你处理"
    inbox_link = reminder.find("a")
    assert inbox_link.attrib["href"] == "/inbox"
    inbox = page(client, inbox_link.attrib["href"])
    assert visible_text(inbox.find(".//h1")) == "待处理"
    tickets = inbox.findall(".//article[@class='panel ticket']")
    expected = [
        ("首联结果核对", "Boss 直聘", "汀岸科技（示例）", "数据分析师", "查看核对线索"),
        ("材料确认", "JobsDB", "松间设计（示例）", "产品设计师", "查看材料"),
        ("附件核对", "JobsDB", "禾序研究（示例）", "运营分析师", "核对附件"),
    ]
    cards = {
        visible_text(card.find("h2")): card.attrib["href"]
        for card in home.findall(".//ul[@class='platform-cards']/li/a")
    }
    for ticket, (label, platform, company, title, action) in zip(tickets, expected, strict=True):
        assert visible_text(ticket.find(".//span")) == label
        assert visible_text(ticket.find(".//h2")) == title
        link, = ticket.findall(".//a")
        assert visible_text(link) == action
        platform_path = cards[platform]
        path = link.attrib["href"]
        target = page(client, path)
        assert visible_text(target.find(".//h1")) == title
        assert visible_text(ticket.find(".//p[@class='meta']")) == f"{company} · {platform}"
        listing = page(client, platform_path)
        row = next(row for row in listing.findall(".//a[@class='job']")
                   if visible_text(row.find(".//p")) == company)
        assert path == row.attrib["href"]
        source = target.find(".//footer/a")
        assert source.attrib["href"] == platform_path
        returned = page(client, source.attrib["href"])
        assert returned.find(f".//a[@class='job'][@href='{path}']") is not None


def test_old_jobsdb_login_todo_is_hidden_without_removing_it_from_the_database(client, sample_data):
    sql = "SELECT id FROM todo WHERE id = 'jobsdb-login'"
    assert sample_data.execute(sql).fetchone() is None
    sample_data.execute("""
        INSERT INTO todo (id, priority, platform_id, label, prompt, link_text)
        VALUES ('jobsdb-login', 20, 'jobsdb', '平台登录', '请登录。', '回到 JobsDB')
    """)
    remaining = page(client, "/inbox").findall(".//article[@class='panel ticket']")
    assert [visible_text(ticket.find(".//span")) for ticket in remaining] == [
        "首联结果核对", "材料确认", "附件核对",
    ]
    reminder = page(client, "/").find(".//aside[@class='reminder']")
    assert visible_text(reminder.find("p")) == "有 3 件事等你处理"
    for channel in ("jobsdb", "boss", "offertoday"):
        listing = page(client, f"/platforms/{channel}")
        assert listing.find(".//a[.='查看登录待办']") is None
        assert listing.find(".//a[@href='/inbox#jobsdb-login']") is None
    assert sample_data.execute(sql).fetchone() == ("jobsdb-login",)


@pytest.mark.parametrize("alias, company, title, group, status, summary, next_step, match, material, hint", [
    ("boss-shio", "汐见数据", "数据运营", "已发现", "还没开始", "运营数据整理",
     "等待工作台读取岗位要求。", "等待读取岗位要求", "尚未准备", "核对职位名称与要求"),
    ("boss-tide", "汀岸科技", "数据分析师", "已打招呼", "结果不明别重试", "业务指标分析",
     "核对原会话里是否有本次消息。", "本机预筛已通过", "本次文字首联内容已确认", "缺对应回执"),
    ("boss-kita", "北屿资本", "研究助理", "简历不匹配", "已完成", "行业资料整理",
     "完成范围仅为本机预筛", "差距较大", "无需备料", "核对预筛使用的岗位要求与示例简历"),
    ("jobsdb-cedar", "松间设计", "产品设计师", "已发现", "卡住需处理", "产品体验设计",
     "确认这个岗位可以使用哪一版简历。", "本机预筛已通过", "待你确认", "核对平台设置中的示例简历版本"),
    ("jobsdb-field", "禾序研究", "运营分析师", "已发送简历", "已完成", "运营指标跟踪",
     "申请已提交，核对附件是否被接收。", "本机预筛已通过", "已确认本次申请使用的示例简历版本",
     "核对同一申请的附件名称和接收凭据"),
    ("jobsdb-naze", "南泽物流", "数据专员", "简历不匹配", "已完成", "物流数据维护",
     "完成范围仅为本机预筛", "差距较大", "无需备料", "核对预筛使用的岗位要求与示例简历"),
    ("offertoday-isle", "青屿信息", "软件工程师", "已发现", "还没开始", "软件功能开发",
     "等待工作台读取岗位要求。", "等待读取公开岗位要求", "尚未准备", "核对公开岗位条目"),
], ids=["boss-shio", "boss-tide", "boss-kita", "jobsdb-cedar", "jobsdb-field", "jobsdb-naze", "offertoday-isle"])
def test_every_default_detail_matches_its_platform_row_and_sample(
    client, alias, company, title, group, status, summary, next_step, match, material, hint,
):
    channel = alias.split("-")[0]
    platform, region, connection, contact, resume = {
        "boss": ("Boss 直聘", "深圳", "已连接", "首联", "示例简历 · 第一版"),
        "jobsdb": ("JobsDB", "香港", "需要你登录", "申请", "示例简历 · 第一版"),
        "offertoday": ("OfferToday", "香港", "只读可用", "首联", "不适用"),
    }[channel]
    company = f"{company}（示例）"
    platform_path = f"/platforms/{channel}"
    listing = page(client, platform_path)
    row, = listing.findall(f".//section[@aria-label='{group}']//a[@class='job'][@href='/vacancies/{alias}']")
    assert visible_text(row.find("./div/h3")) == title
    assert visible_text(row.find("./div/p")) == company
    row_action = row.find("./div[@class='job-action']")
    assert visible_text(row_action.find("./span")) == status
    assert next_step in visible_text(row_action.find("./p"))

    detail_path = row.attrib["href"]
    detail = page(client, detail_path)
    heading = detail.find(".//div[@class='detail-heading']")
    assert visible_text(heading.find(".//h1")) == title
    assert visible_text(heading.find("./div/p")) == f"{company} · {platform}"
    assert visible_text(heading.find("./div/p[last()]")) == f"{region}（示例）"
    assert visible_text(heading.find("./span")) == status
    description = detail.find(".//section[@aria-label='岗位说明（示例摘要）']")
    assert summary in visible_text(description.find("./p"))
    assert visible_text(detail.find(".//aside[@class='panel next-step']/p")) == visible_text(row_action.find("./p"))
    steps = detail.findall(".//section[@class='panel timeline']/ol/li")
    assert [visible_text(step.find(".//strong")) for step in steps] == ["发现", "匹配", "备料", contact, "回执"]
    assert all(visible_text(step.find(".//small")) and visible_text(step.find("./p")) for step in steps)

    source = detail.find(".//a[@class='source-platform']")
    assert visible_text(source) == platform
    for link in (source, detail.find(".//footer/a")):
        assert link.attrib["href"] == platform_path
        returned = page(client, link.attrib["href"])
        assert returned.find(f".//a[@class='job'][@href='{detail_path}']") is not None

    disclosure = detail.find(".//details[@id='advanced']")
    assert "open" not in disclosure.attrib
    assert visible_text(disclosure.find("./summary")) == "高级 · 岗位细节"
    facts = detail_facts(detail)
    assert facts["来源"] == f"{platform} · {company}"
    assert facts["平台状态示例"] == connection
    assert facts["所属列表"] == group
    assert match in facts["AI 匹配判断"]
    assert facts["简历版本"] == resume
    assert facts["材料"] == material
    assert hint in facts["核对线索"]


def test_shared_vacancy_keeps_both_platform_aliases_and_the_todos_chosen_target(client, sample_data):
    sample_data.executescript("""
        INSERT INTO vacancy_alias
        SELECT 'boss-cedar', vacancy_id, 'boss', 'cedar-boss-fixture', list_name, summary,
               match_assessment, resume_id, material_status, verification_hint, current_goal,
               waiting_step, blocked_step
        FROM vacancy_alias WHERE id = 'jobsdb-cedar';
        INSERT INTO vacancy_step
        SELECT 'boss-cedar', position, progress, note, tone
        FROM vacancy_step WHERE alias_id = 'jobsdb-cedar';
    """)
    aliases = {}
    for channel, platform in (("boss", "Boss 直聘"), ("jobsdb", "JobsDB")):
        platform_path = f"/platforms/{channel}"
        listing = page(client, platform_path)
        row, = [row for row in listing.findall(".//a[@class='job']")
                if visible_text(row.find("./div/p")) == "松间设计（示例）"]
        path = row.attrib["href"]
        assert path == f"/vacancies/{channel}-cedar"
        aliases[channel] = path
        detail = page(client, path)
        assert visible_text(detail.find(".//h1")) == "产品设计师"
        source = detail.find(".//a[@class='source-platform']")
        assert visible_text(source) == platform
        for link in (source, detail.find(".//footer/a")):
            assert link.attrib["href"] == platform_path
            assert page(client, platform_path).find(f".//a[@class='job'][@href='{path}']") is not None

    for alias in ("jobsdb", "boss"):
        sample_data.execute("UPDATE todo SET alias_id = ? WHERE id = 'cedar-material'", (f"{alias}-cedar",))
        reminder = page(client, "/").find(".//aside[@class='reminder']")
        assert visible_text(reminder.find("p")) == "有 3 件事等你处理"
        inbox = page(client, reminder.find("a").attrib["href"])
        assert len(inbox.findall(".//article[@class='panel ticket']")) == 3
        target = inbox.find(".//article[@id='cedar-material']/a").attrib["href"]
        assert target == aliases[alias]
        assert visible_text(page(client, target).find(".//h1")) == "产品设计师"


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
    assert page(no_todo_client, "/platforms/jobsdb").find(".//a[.='查看登录待办']") is None


def test_platform_rows_follow_recorded_list_membership(issue_3_client, sample_data):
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


@pytest.mark.parametrize(
    "version", [0, 1, 2, 3], ids=["fresh", "upgrade-v1", "upgrade-v2", "upgrade-v3"],
)
def test_evidence_samples_are_available_after_start_and_restart(data_dir, version):
    if version:
        data_dir.mkdir()
        sql_dir = Path(__file__).resolve().parents[1] / "jobpilot"
        with closing(sqlite3.connect(data_dir / "jobpilot.sqlite3", autocommit=True)) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript((sql_dir / "initial.sql").read_text(encoding="utf-8"))
            db.execute("INSERT INTO platform_list VALUES ('boss', '已打招呼')")
            db.execute("INSERT INTO platform_list VALUES ('jobsdb', '已打招呼')")
            db.execute("UPDATE vacancy SET title = '数据运营（已有账本）' WHERE id = 'shio'")
            db.execute("UPDATE todo SET prompt = '已有材料核对提示。' WHERE id = 'cedar-material'")
            if version >= 2:
                db.executescript((sql_dir / "evidence.sql").read_text(encoding="utf-8"))
            if version == 3:
                db.executescript((sql_dir / "platform_browsing.sql").read_text(encoding="utf-8"))
            db.execute(f"PRAGMA user_version = {version}")

    for _ in range(2):
        client = create_app(data_dir).test_client()
        home = page(client, "/")
        cards = home.findall(".//ul[@class='platform-cards']/li/a")
        assert len(cards) == 3
        for card, total in zip(cards, (3, 3, 1), strict=True):
            assert f"{total} 个样本岗位" in visible_text(card)
        assert "有 3 件事等你处理" in visible_text(home.find(".//aside[@class='reminder']"))
        tickets = page(client, "/inbox").findall(".//article[@class='panel ticket']")
        assert len(tickets) == 3
        if version:
            assert "已有材料核对提示。" in visible_text(tickets[1])
        for channel, original_id, original_title, other_ids in (
            ("boss", "boss-shio", "数据运营（已有账本）" if version else "数据运营", ("boss-tide", "boss-kita")),
            ("jobsdb", "jobsdb-cedar", "产品设计师", ("jobsdb-field", "jobsdb-naze")),
            ("offertoday", "offertoday-isle", "软件工程师", ()),
        ):
            listing = page(client, f"/platforms/{channel}")
            if channel == "jobsdb":
                assert listing.find(".//section[@aria-label='已打招呼']") is None
            links = {row.attrib["href"] for row in listing.findall(".//a[@class='job']")}
            assert links == {f"/vacancies/{alias_id}" for alias_id in (original_id, *other_ids)}
            assert visible_text(page(client, f"/vacancies/{original_id}").find(".//h1")) == original_title


def test_navigation_assets_and_forms_stay_local(client):
    pending = {"/"}
    visited = set()
    assets = set()
    fragments = set()
    page_ids = {}
    while pending:
        path = pending.pop()
        visited.add(path)
        document = page(client, path)
        page_ids[path] = {element.attrib["id"] for element in document.iter() if "id" in element.attrib}
        nav_links = document.findall(".//nav/a")
        assert [(visible_text(link), link.attrib["href"]) for link in nav_links] == [
            ("工作台", "/"), ("公共简历", "/profile"), ("待处理", "/inbox"), ("评分池", "/pool"),
        ]
        assert not any(element.tag in {"iframe", "base"}
                       for element in document.iter())
        forms = document.findall(".//form")
        expected = []
        if path == "/platforms/jobsdb":
            expected = [path + "/authorization", path + "/resumes/upload"]
        elif path == "/profile":
            expected = ["/profile/facts"] * 6 + ["/profile/resumes"]
        elif path.startswith("/vacancies/jobsdb-"):
            expected = [path + "/deliver"]
        elif path == "/pool":
            for job in ("cedar", "field", "naze"):
                expected.extend([f"/vacancies/jobsdb-{job}/deliver", f"/pool/jobsdb-{job}/score"])
        assert [form.attrib["action"] for form in forms] == expected
        for form in forms:
            assert form.attrib["method"].lower() == "post"
            assert form.find("input[@type='hidden'][@name='csrf_token']").get("value")
            assert client.get(form.attrib["action"]).status_code == 405
        for script in document.iter("script"):
            assert script.get("src") and not visible_text(script)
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
                if local.fragment:
                    fragments.add((local.path or path, local.fragment))
        pending -= visited
        assert client.post(path).status_code == 405
        policy = client.get(path).headers.get("Content-Security-Policy", "")
        assert "default-src 'none'" in policy and "form-action 'self'" in policy

    assert visited == {
        "/", "/profile", "/inbox", "/pool", "/platforms/boss", "/platforms/jobsdb", "/platforms/offertoday",
        "/vacancies/boss-shio", "/vacancies/jobsdb-cedar",
        "/vacancies/boss-tide", "/vacancies/jobsdb-field",
        "/vacancies/boss-kita", "/vacancies/jobsdb-naze", "/vacancies/offertoday-isle",
    }
    assert assets == {"/static/app.css", "/static/vacancy.js", "/static/delivery.js"}
    for path, fragment in fragments:
        assert fragment in page_ids[path]
    for path in assets:
        assert client.get(path).status_code == 200
    css = client.get("/static/app.css").get_data(as_text=True)
    assert "@import" not in css and "url(" not in css


PLATFORM = "/platforms/jobsdb"
VACANCY = "/vacancies/jobsdb-cedar"
AUTH = {"action": "upload", "max_outbound": "5", "expires_at": "2099-12-31"}


@pytest.fixture
def live_job(sample_data):
    job = jobsdb_live.Job(JOB, f"https://hk.jobsdb.com/job/{JOB}", "数据分析师", "招聘公司", "香港", "岗位要求")
    assert jobsdb_live.save_job(sample_data, job)
    sample_data.row_factory = sqlite3.Row
    for action in ("upload", "apply"):
        ledger.set_authorization(sample_data, platform="jobsdb", action=action, max_outbound=3, expires_at=4102444800)
    return f"/vacancies/jobsdb-{JOB}"


def test_jobsdb_live_and_sample_counts_are_derived_from_aliases(client, sample_data, live_job):
    sample_data.execute("UPDATE vacancy_alias SET platform_job_id=? WHERE id='boss-shio'", (JOB,))
    cards = page(client, "/").findall(".//p[@class='platform-stats']")
    assert [visible_text(card) for card in cards[:3]] == [
        "3 个样本岗位 · 2 个待跟进",
        "1 个真实岗位 · 3 个样本岗位 · 3 个待跟进",
        "1 个样本岗位 · 1 个待跟进",
    ]
    listing = page(client, PLATFORM)
    assert visible_text(listing.find(".//div[@class='job-groups']/p")) == "4 个岗位（1 真实 · 3 样本）"
    detail = page(client, live_job)
    assert detail.find(".//section[@aria-label='岗位说明（摘要）']") is not None
    assert detail_facts(detail)["平台连接"] == "已接入（可从岗位页或命令行发起投递）"


def test_jobsdb_submission_updates_the_row_and_timeline_from_evidence(client, sample_data, live_job):
    for step, ref in (("upload", "doc1"), ("apply", "application1")):
        ledger.claim_step(sample_data, platform="jobsdb", platform_job_id=JOB, step=step, material_sha256="ab" * 32)
        ledger.record_evidence(sample_data, platform="jobsdb", platform_job_id=JOB, step=step,
                               evidence={"platform_ref": ref})

    detail = page(client, live_job)
    row = page(client, PLATFORM).find(f".//a[@class='job'][@href='{live_job}']")
    for badge in (row.find(".//div[@class='job-action']/span"), detail.find(".//div[@class='detail-heading']/span")):
        assert (visible_text(badge), badge.get("class")) == ("已提交", "badge done")
    for next_step in (row.find(".//div[@class='job-action']/p"), detail.find(".//aside[@class='panel next-step']/p")):
        assert visible_text(next_step) == "申请已提交；回执以平台申请记录为准。"

    steps = detail.findall(".//section[@class='panel timeline']/ol/li")
    assert [(visible_text(step.find(".//small")), visible_text(step.find("./p")), step.get("class"))
            for step in steps] == [
        ("已发现", "已读取岗位详情。", "past"),
        ("未开始", "等待本机预筛。", "future"),
        ("未开始", "等待确认材料。", "future"),
        ("已提交", "本岗已有申请记录。", "past"),
        ("已送达", "平台已确认申请。", "past"),
    ]
    assert [visible_text(step.find(".//strong")) for step in steps] == ["发现", "匹配", "备料", "申请", "回执"]
    values = definition_values(detail.find(".//dl[@class='jobsdb-evidence']"))
    assert values == {"简历": "未选择简历", "投递": "已送达"}
    stored_steps = sample_data.execute("SELECT progress FROM vacancy_step WHERE alias_id=? ORDER BY position",
                                       (f"jobsdb-{JOB}",))
    assert [row[0] for row in stored_steps] == ["已发现", "未开始", "未开始", "未开始", "未开始"]
    assert page(client, "/inbox").find(f".//a[@href='{live_job}']") is None
    stats = page(client, "/").find(f".//a[@href='{PLATFORM}']/p[@class='platform-stats']")
    assert visible_text(stats) == "1 个真实岗位 · 3 个样本岗位 · 2 个待跟进"


def test_jobsdb_legacy_apply_evidence_without_upload_does_not_show_delivery(client, sample_data, live_job):
    sample_data.execute("INSERT INTO attempt VALUES ('jobsdb', ?, ?, 1)", (JOB, "ab" * 32))
    sample_data.execute("INSERT INTO claim VALUES ('jobsdb', ?, 'apply', ?, 1)",
                        (JOB, json.dumps({"platform_ref": "application1"})))
    detail = page(client, live_job)
    assert visible_text(detail.find(".//div[@class='detail-heading']/span")) == "已提交"
    application, receipt = detail.findall(".//section[@class='panel timeline']/ol/li")[3:]
    assert visible_text(application.find("./p")) == "已提交一次申请。"
    assert visible_text(receipt.find(".//small")) == "未送达"
    evidence = definition_values(detail.find(".//dl[@class='jobsdb-evidence']"))
    assert evidence["投递"] == "未送达（本次未选简历）"


def test_jobsdb_upload_evidence_replaces_a_sample_receipt_status(client, sample_data):
    sample_data.row_factory = sqlite3.Row
    ledger.set_authorization(sample_data, platform="jobsdb", action="upload", max_outbound=3, expires_at=4102444800)
    target = dict(platform="jobsdb", platform_job_id="field-001", step="upload")
    ledger.claim_step(sample_data, **target, material_sha256="ab" * 32)
    ledger.record_evidence(sample_data, **target, evidence={"platform_ref": "doc1"})

    detail = page(client, "/vacancies/jobsdb-field")
    receipt = detail.find(".//section[@class='panel timeline']/ol/li[last()]")
    assert visible_text(receipt.find(".//small")) == "未开始"
    assert receipt.get("class") == "future"


@pytest.mark.parametrize("pending", ["upload", None, "apply"], ids=["upload-pending", "uploaded", "apply-pending"])
def test_jobsdb_pending_claims_appear_first_in_inbox_and_override_the_upload_badge(client, sample_data, live_job, pending):
    target = dict(platform="jobsdb", platform_job_id=JOB)
    ledger.claim_step(sample_data, **target, step="upload", material_sha256="ab" * 32)
    if pending != "upload":
        ledger.record_evidence(sample_data, **target, step="upload", evidence={"platform_ref": "doc1"})
    if pending == "apply":
        ledger.claim_step(sample_data, **target, step="apply", material_sha256="ab" * 32)

    if pending:
        stage = {"upload": "materials", "apply": "submit"}[pending]
        attempt = ledger.open_attempt(sample_data, **target, material_sha256="ab" * 32)
        ledger.finish_attempt(sample_data, attempt, state="failed", stage=stage, reason="缺少确认证据")
    tickets = page(client, "/inbox").findall(".//article[@class='panel ticket']")
    reminder = page(client, "/").find(".//aside[@class='reminder']/p")
    samples = ["tide-contact", "cedar-material", "field-attachment"]
    if pending:
        ticket, *sample_tickets = tickets
        assert visible_text(reminder) == "有 4 件事等你处理"
        stage_label = {"upload": "材料", "apply": "提交"}[pending]
        assert visible_text(ticket.find(".//span")) == f"失败 · 停在{stage_label}"
        assert visible_text(ticket.find("./p")) == f"停在{stage_label}步骤。"
        assert ticket.find("./details/pre").text == "缺少确认证据"
        assert visible_text(ticket.find("./a")) == "查看岗位"
        assert ticket.find("./a").get("href") == live_job
        badge = (visible_text(ticket.find(".//span")), "badge blocked")
        next_step = f"停在{stage_label}步骤。"
        timeline = (badge[0], next_step, "current")
    else:
        sample_tickets = tickets
        assert visible_text(reminder) == "有 3 件事等你处理"
        badge = ("已上传", "badge waiting")
        next_step = "简历已上传，申请尚未提交。"
        timeline = ("已上传", "申请尚未提交。", "past")
    assert [ticket.get("id") for ticket in sample_tickets] == samples

    detail = page(client, live_job)
    row = page(client, PLATFORM).find(f".//a[@class='job'][@href='{live_job}']/div[@class='job-action']")
    for element in (row.find("./span"), detail.find(".//div[@class='detail-heading']/span")):
        assert (visible_text(element), element.get("class")) == badge
    assert visible_text(row.find("./p")) == next_step
    detail_next = "打开岗位细节中的「技术细节」，查看停下的原因。" if pending else next_step
    assert visible_text(detail.find(".//aside[@class='panel next-step']/p")) == detail_next
    application, receipt = detail.findall(".//section[@class='panel timeline']/ol/li")[3:]
    assert (visible_text(application.find(".//small")), visible_text(application.find("./p")),
            application.get("class")) == timeline
    assert visible_text(receipt.find(".//small")) == ("未送达" if pending else "未开始")


def token(client, path):
    return page(client, path).find(".//input[@name='csrf_token']").attrib["value"]


def snapshot(db):
    return {table: db.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("authorization", "attempt", "claim")}


def test_save_authorization_preserves_usage(client, sample_data):
    sample_data.execute("INSERT INTO authorization VALUES ('jobsdb', 'upload', 4, 2, 100)")
    for cap, remaining in [(5, 3), (1, 0)]:
        response = client.post(PLATFORM + "/authorization", headers={"Origin": "http://localhost"},
                               data={**AUTH, "csrf_token": token(client, PLATFORM), "max_outbound": cap})
        assert response.status_code == 303 and response.location == PLATFORM
        values = definition_values(page(client, response.location).find(".//dl[@class='authorization']"))
        assert values["上传"] == f"上限 {cap} 次 · 已用 2 次 · 有效余量 {remaining} 次 · 到期 2099-12-31 23:59:59 UTC"
        sample_data.row_factory = sqlite3.Row
        state = ledger.status(sample_data, platform="jobsdb", platform_job_id=None)
        assert state["authorizations"]["upload"]["remaining"] == remaining


@pytest.mark.parametrize("path,overrides", [
    (PLATFORM, {"action": "other"}), (PLATFORM, {"max_outbound": "-1"}),
    (PLATFORM, {"max_outbound": "0.5"}), (PLATFORM, {"max_outbound": "9" * 40}),
    (PLATFORM, {"expires_at": "2027-02-29"}), ("/platforms/missing", {}),
])
def test_invalid_authorization(client, sample_data, path, overrides):
    before = snapshot(sample_data)
    response = client.post(path + "/authorization", data={**AUTH, **overrides, "csrf_token": token(client, PLATFORM)})
    assert response.status_code == 400
    assert snapshot(sample_data) == before


@pytest.fixture
def materials(data_dir, sample_data, monkeypatch):
    write_ai_config(data_dir)
    fake_codex(monkeypatch)
    resume = data_dir / FILE
    resume.write_bytes(b"sample")
    (data_dir / "delivery.json").write_text(json.dumps({"resume": str(resume), "answers": ANSWERS}))
    sample_data.execute("UPDATE vacancy_alias SET platform_job_id=? WHERE id='jobsdb-cedar'", (JOB,))
    for action in ("upload", "apply"):
        sample_data.execute("INSERT INTO authorization VALUES ('jobsdb', ?, 3, 0, 4102444800)", (action,))
    return Source(data_dir)


@pytest.mark.parametrize("path,suffix", [(PLATFORM, "/authorization"), (VACANCY, "/deliver")])
@pytest.mark.parametrize("csrf,headers", [
    ("missing", {}), ("wrong", {}), ("no-session", {}), ("valid", {"Origin": "https://example.org"}),
    ("valid", {"Referer": "http://localhost:9999/"}), ("valid", {"Origin": "http://localhost",
                                                                 "Referer": "http://example.org/"}),
])
def test_writes_require_csrf_and_local_origin(client, app, sample_data, materials, monkeypatch,
                                              path, suffix, csrf, headers):
    source_factory = Mock(return_value=materials)
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", source_factory)
    payload = dict(AUTH)
    if csrf != "missing":
        payload["csrf_token"] = "invalid" if csrf == "wrong" else token(client, path)
    if csrf == "no-session":
        client = app.test_client()
    before = snapshot(sample_data)
    response = client.post(path + suffix, data=payload, headers=headers)
    assert response.status_code == 403
    source_factory.assert_not_called()
    assert snapshot(sample_data) == before and materials.actions() == [] and materials.reads == 0


@pytest.mark.parametrize("suffix", ["facts", "facts/delete", "resumes", "resumes/delete", "delivery"])
@pytest.mark.parametrize("csrf,headers", [
    ("missing", {}), ("wrong", {}), ("valid", {"Origin": "http://example.invalid"}),
    ("valid", {"Origin": "http://localhost", "Referer": "http://localhost:5056/profile"}),
])
def test_local_profile_writes_require_csrf_and_same_origin(client, data_dir, sample_data, suffix, csrf, headers):
    csrf_token = token(client, "/profile")
    fields = {"name": "sample.pdf", "confirm": "1", "group": "identity", "label": "名称", "value": "内容"}
    if suffix == "resumes":
        fields["file"] = (BytesIO(b"sample"), "sample.pdf")
    if csrf != "missing":
        fields["csrf_token"] = csrf_token if csrf == "valid" else "invalid"
    assert client.post("/profile/" + suffix, data=fields, headers=headers).status_code == 403
    assert sample_data.execute("SELECT count(*) FROM fact").fetchone()[0] == 0
    assert not (data_dir / "resumes").exists() and not (data_dir / "delivery.json").exists()


def post_delivery(client):
    return client.post(VACANCY + "/deliver", data={"csrf_token": token(client, VACANCY)},
                       headers={"Origin": "http://localhost"})


@pytest.mark.parametrize("status,stage,label,step", [
    ("SUBMITTED", None, "已投递", None),
    ("STOPPED", "materials", "未投递", "材料"),
    ("STOPPED", "submit", "未投递", "提交"),
    ("SKIPPED", None, "已投递过，已跳过", None),
    ("UNKNOWN", "reconcile", "无法确认，需要稍后核对", "核对"),
])
def test_delivery_result_uses_plain_status_and_folds_raw_reason(
        client, materials, monkeypatch, status, stage, label, step):
    raw = "Locator.wait_for: Timeout 10000ms exceeded.\n未取得任何动作权，无法据平台状态对账"
    attempt = dict(state="failed", stage=stage, reason=raw, detail={}) if stage else None
    monkeypatch.setattr(jobsdb_apply, "run_delivery",
                        lambda *args, **kwargs: dict(status=status, attempt=attempt, reason=raw if stage else ""))
    response = post_delivery(client)
    assert response.status_code == 200
    document = parse_page(response)
    result = document.find(".//div[@class='delivery-result']")
    assert visible_text(result.find("p")) == f"本次投递结果：{label}"
    if step:
        assert f"停在{step}步骤。" in visible_text(result)
        technical = result.find(".//details")
        assert "open" not in technical.attrib
        assert visible_text(technical.find("summary")) == "技术细节"
        assert technical.find("pre").text == raw
        result.remove(technical)
    for internal in ("STOPPED", "SUBMITTED", "SKIPPED", "UNKNOWN", "Locator.wait_for", "动作权", "对账"):
        assert internal not in visible_text(result)


@pytest.mark.parametrize("unmet,missing", [(False, "近两年的采购经历"), (True, "叉车执照")])
def test_match_failure_next_step_links_to_profile(client, materials, monkeypatch, unmet, missing):
    constraints = [dict(name=missing, status="unsatisfied", evidence="简历没有持证记录")] if unmet else []
    provider = FakeAI(score=85 if unmet else 60, constraints=constraints, gaps=[] if unmet else [missing])
    fake_codex(monkeypatch, provider=provider)
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)

    response = post_delivery(client)
    assert response.status_code == 200
    for document in (parse_page(response), page(client, VACANCY)):
        advice = document.find(".//aside[@class='panel next-step']/p")
        assert "".join(advice.itertext()) == f"到『公共简历』补充：{missing}；或换一个更匹配的岗位"
        assert advice.find("a").get("href") == "/profile"
    assert materials.actions() == []


@pytest.mark.parametrize("status,expected", [
    ("SKIPPED", "该岗位此前已投递，无需重复操作"),
    ("UNKNOWN", "平台状态待核对，稍后可用只读核对确认"),
])
def test_delivery_next_step_explains_duplicate_or_unconfirmed_result(client, materials, monkeypatch, status, expected):
    attempt = dict(state="failed", stage="reconcile", reason="对账未完成：技术原因", detail={})
    monkeypatch.setattr(jobsdb_apply, "run_delivery",
                        lambda *args, **kwargs: dict(status=status, reason=attempt["reason"],
                                                     attempt=attempt if status == "UNKNOWN" else None))
    response = post_delivery(client)
    assert response.status_code == 200
    assert visible_text(parse_page(response).find(".//aside[@class='panel next-step']/p")) == expected


def test_reopened_failed_check_preserves_trigger_and_read_only_command_under_technical_details(client, sample_data):
    sample_data.row_factory = sqlite3.Row
    command = "python -m jobpilot.jobsdb_apply_cli --reconcile-only 1"
    reason = "对账未完成：平台页面不可达"
    trigger = "Locator.wait_for: Timeout 10000ms exceeded."
    attempt = ledger.open_attempt(sample_data, platform="jobsdb", platform_job_id="cedar-001",
                                  material_sha256="ab" * 32)
    ledger.finish_attempt(sample_data, attempt, state="failed", stage="reconcile", reason=reason,
                          detail={"observed": {"trigger": trigger}, "retry_reconcile": command})

    document = page(client, VACANCY)
    timeline = document.find(".//section[@class='panel timeline']")
    assert "后台核对暂未确认平台状态。" in visible_text(timeline)
    assert "待核对" == visible_text(timeline.find("./ol/li[last()]//small"))
    assert "未送达" not in visible_text(timeline)
    advice = document.find(".//aside[@class='panel next-step']/p")
    assert visible_text(advice) == "平台状态待核对，稍后可用只读核对确认"
    for path in (VACANCY, "/inbox"):
        rendered = page(client, path)
        technical = rendered.find(".//details[@class='technical-details']")
        assert "open" not in technical.attrib
        assert [entry.text for entry in technical.findall("pre")] == [reason, trigger, command]


@pytest.mark.parametrize("path", [VACANCY, "/pool"])
def test_delivery_forms_include_local_script_and_progress_message(client, path):
    document = page(client, path)
    script = document.find(".//script[@src='/static/delivery.js']")
    assert script is not None and "defer" in script.attrib
    form = document.find(f".//form[@action='{VACANCY}/deliver']")
    assert "data-delivery-form" in form.attrib
    progress = form.find("./p[@role='status']")
    assert progress.get("data-delivery-progress") == "正在投递，通常需要 10–60 秒，请不要关闭页面"
    assert not visible_text(progress)
    assert all("data-delivery-form" not in form.attrib for form in document.findall(".//form")
               if not form.get("action").endswith("/deliver"))


def test_score_pool_keeps_the_title_and_rightmost_actions_in_fixed_columns(client):
    table = page(client, "/pool").find(".//table[@class='score-pool-table']")
    headings = table.findall("./thead/tr/th")
    assert [(heading.get("class"), visible_text(heading)) for heading in headings] == [
        ("pool-score", "分数"), ("pool-title", "岗位"), ("pool-company", "公司"), ("pool-platform", "平台"),
        ("pool-constraints", "硬约束"), ("pool-gaps", "缺口"), ("pool-advice", "补强建议"), ("pool-actions", "操作"),
    ]
    for row in table.findall("./tbody/tr"):
        assert [cell.get("class") for cell in row] == [heading.get("class") for heading in headings]
        assert row.find("th[@class='pool-title']/a") is not None
        assert [visible_text(button) for button in row.findall("td[@class='pool-actions']/form/button")] == [
            "投递", "重新评分",
        ]


def test_pool_marks_latest_external_ats_diagnosis_without_changing_order(client, sample_data):
    sample_data.row_factory = sqlite3.Row
    save_gate_job(sample_data, number=JOB)
    save_gate_job(sample_data, number="20")
    target = f"/vacancies/jobsdb-{JOB}"
    competitor = "/vacancies/jobsdb-20"
    reason = "外部 ATS：apply.employer.example。未取得任何动作权，无法据平台状态对账"

    def record(number, reason, detail):
        key = dict(platform="jobsdb", platform_job_id=number)
        attempt = ledger.open_attempt(sample_data, **key, material_sha256="a" * 64)
        ledger.finish_attempt(sample_data, attempt, state="failed", stage="materials", reason=reason, detail=detail)

    def rows_by_display_order():
        return {row.find("th/a").get("href"): row for row in page(client, "/pool").findall(".//tbody/tr")}

    record("20", reason, {})
    record("20", "岗位详情不可达", {"gate": {"score": 87}})
    record(JOB, "仅评分：通过，84 分", {"score_only": True, "gate": {"score": 84}})
    before = rows_by_display_order()
    assert list(before)[:2] == [competitor, target]
    assert all("外部站点申请" not in visible_text(row) for row in before.values())

    record(JOB, reason, {})  # Existing ledger row with the original stop reason.
    record(JOB, "仅评分：通过，84 分", {"score_only": True, "gate": {"score": 84}})
    after = rows_by_display_order()

    assert [(alias, row.find("td").text) for alias, row in after.items()] == [
        (alias, row.find("td").text) for alias, row in before.items()
    ]
    assert [alias for alias, row in after.items() if "外部站点申请" in visible_text(row)] == [target]


def test_pool_rescores_with_csrf_and_same_origin_and_updates_order(client, sample_data, materials, monkeypatch):
    sample_data.row_factory = sqlite3.Row
    save_gate_job(sample_data)
    save_gate_job(sample_data, number="20")
    other = ledger.open_attempt(sample_data, **{**KEY, "platform_job_id": "20"}, material_sha256="a" * 64)
    ledger.finish_attempt(sample_data, other, state="failed", stage="materials", reason="旧评分",
                          detail={"gate": {"score": 70, "escalation": "旧评审无法核实语言等级"}})
    (materials.directory / "delivery.json").write_text(json.dumps({"resume": str(materials.directory / FILE)}))
    before = snapshot(sample_data)
    source_factory = Mock(return_value=materials)
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", source_factory)

    score_path = "/pool/jobsdb-cedar/score"
    document = page(client, "/pool")
    form = document.find(f".//form[@action='{score_path}']")
    assert form is not None and form.get("method") == "post"
    assert form.find("button").text == "重新评分"
    payload = {"csrf_token": form.find("input[@name='csrf_token']").get("value")}
    for fields, headers in (
        ({}, {}), ({"csrf_token": "invalid"}, {}), (payload, {"Origin": "https://example.invalid"}),
        (payload, {"Origin": "http://localhost", "Referer": "http://localhost:9999/pool"}),
    ):
        assert client.post(score_path, data=fields, headers=headers).status_code == 403
    source_factory.assert_not_called()
    assert ledger.attempt_history(sample_data, **KEY) == []

    target = (VACANCY, "85.5")
    competitor = ("/vacancies/jobsdb-20", "70")
    note = "无法核实香港工作权利"
    unmet = dict(name="叉车执照", status="unsatisfied", evidence="尚未取得 JD 要求的执照")
    for score, constraints, order, reason in [
        (85.5, [], [target, competitor], "仅评分：通过，85.5 分"),
        (62, [unmet], [competitor, (VACANCY, "62")], "仅评分：未满足 叉车执照"),
    ]:
        provider = FakeAI(score=score, constraints=constraints, escalation=note)
        fake_codex(monkeypatch, provider=provider)
        response = client.post(score_path, data=payload, headers={
            "Origin": "http://localhost", "Referer": "http://localhost/pool",
        })
        assert (response.status_code, response.location) == (303, "/pool")
        rows = page(client, response.location).findall(".//tbody/tr")
        assert [(row.find("th/a").get("href"), row.find("td").text) for row in rows[:2]] == order
        assert all(row.find("td").text == "未评分" for row in rows[2:])
        target_row = next(row for row in rows if row.find("th/a").get("href") == VACANCY)
        competitor_row = next(row for row in rows if row.find("th/a").get("href") == competitor[0])
        assert f"AI 备注 · {note}" in visible_text(target_row)
        assert "AI 备注 · 旧评审无法核实语言等级" in visible_text(competitor_row)
        assert ("叉车执照 · 未满足" in visible_text(target_row)) == bool(constraints)
        attempt = ledger.attempt_history(sample_data, **KEY)[0]
        assert attempt["detail"]["gate"]["score"] == score and attempt["reason"] == reason
        assert len(provider.messages) == 1
    assert snapshot(sample_data) == before and materials.actions() == []
    assert materials.job_reads == materials.reads == materials.reconciles == 0


@pytest.mark.parametrize("unmet", [[], ["叉车执照"]])
def test_pool_override_reuses_failed_review_and_submits(client, sample_data, materials, monkeypatch, unmet):
    constraints = [dict(name=name, status="unsatisfied", evidence="未列持证证明") for name in unmet]
    provider = FakeAI(score=62, constraints=constraints, gaps=["补强材料"])
    write_ai_config(materials.directory, threshold=65)
    fake_codex(monkeypatch, provider=provider)
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)
    assert "本次匹配评审未通过。" in post_delivery(client).get_data(as_text=True)
    assert materials.actions() == [] and len(provider.messages) == 1
    sample_data.row_factory = sqlite3.Row
    previous = ledger.attempt_history(sample_data, platform="jobsdb", platform_job_id=JOB)[0]
    assert "override" not in previous["detail"]

    form = page(client, "/pool").find(f".//form[@action='{VACANCY}/deliver']")
    fields = {field.get("name"): field.get("value") for field in form.findall("input")}
    for rejected_fields, headers in (({"manual_override": "1"}, {}), (fields, {"Origin": "https://example.org"})):
        assert client.post(form.get("action"), data=rejected_fields, headers=headers).status_code == 403
    assert materials.actions() == [] and len(provider.messages) == 1

    response = client.post(form.get("action"), data=fields, headers={"Origin": "http://localhost"})
    assert response.status_code == 200
    assert "人工放行（评分 62/阈值 65）" in response.get_data(as_text=True)
    attempt = ledger.attempt_history(sample_data, platform="jobsdb", platform_job_id=JOB)[0]
    assert attempt["state"] == "delivered" and attempt["detail"]["gate"] == previous["detail"]["gate"]
    override = attempt["detail"]["override"]
    assert override == dict(score=62, threshold=65, at=attempt["started_at"], unsatisfied=unmet,
                            review_attempt_id=previous["id"], message="人工放行（评分 62/阈值 65）")
    assert materials.actions() == ["upload", "apply"] and len(provider.messages) == 1
    print(json.dumps(override, ensure_ascii=False))
    assert "已投递过，已跳过" in client.post(form.get("action"), data=fields).get_data(as_text=True)
    assert materials.actions() == ["upload", "apply"] and len(provider.messages) == 1


@pytest.mark.parametrize("authorized", [False, True])
def test_unscored_pool_override_respects_authorization(client, sample_data, materials, monkeypatch, authorized):
    provider = FakeAI(score=62)
    fake_codex(monkeypatch, provider=provider)
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)
    if not authorized:
        sample_data.execute("DELETE FROM authorization WHERE action='apply'")
    response = client.post(VACANCY + "/deliver", data={"csrf_token": token(client, "/pool"), "manual_override": "1"})
    assert response.status_code == 200 and "人工放行（未评分）" in response.get_data(as_text=True)
    sample_data.row_factory = sqlite3.Row
    attempt = ledger.attempt_history(sample_data, platform="jobsdb", platform_job_id=JOB)[0]
    override = attempt["detail"]["override"]
    assert override["score"] is override["threshold"] is override["review_attempt_id"] is None
    assert attempt["state"] == ("delivered" if authorized else "failed")
    assert materials.actions() == (["upload", "apply"] if authorized else [])
    assert provider.messages == []


def test_pool_override_stops_if_reader_updates_the_reviewed_jd(client, sample_data, materials, monkeypatch):
    provider = FakeAI(score=62)
    fake_codex(monkeypatch, provider=provider)
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)
    assert "本次匹配评审未通过。" in post_delivery(client).get_data(as_text=True)
    sample_data.execute("UPDATE jobsdb_description SET jd='新版 JD' WHERE alias_id='jobsdb-cedar'")
    response = client.post(VACANCY + "/deliver", data={"csrf_token": token(client, "/pool"), "manual_override": "1"})
    assert "受评 JD 与当前 JD 不一致" in response.get_data(as_text=True)
    sample_data.row_factory = sqlite3.Row
    current, previous = ledger.attempt_history(sample_data, platform="jobsdb", platform_job_id=JOB)
    assert current["state"] == "failed"
    assert current["detail"]["override"]["review_attempt_id"] == previous["id"]
    assert materials.actions() == [] and materials.reads == 0 and len(provider.messages) == 1


@pytest.fixture
def vacancy_delivery_browser(sample_data, materials, submitting_browser):
    sample_data.execute("UPDATE vacancy_alias SET platform_job_id=? WHERE id='jobsdb-cedar'", (FORM_JOB,))
    sample_data.execute("INSERT INTO jobsdb_description VALUES ('jobsdb-cedar', ?)", (FORM_JD,))
    return submitting_browser


def test_external_ats_next_step_links_to_apply_href(client, sample_data, vacancy_delivery_browser, monkeypatch):
    _, form = vacancy_delivery_browser
    host = "apply.employer.example"
    href = f"https://{host}/roles/42?source=jobsdb&lang=en"
    selector = 'a[data-automation="job-detail-apply"]:visible'
    locate = form.locator
    link = locate(selector)
    link.get_attribute.return_value = href
    monkeypatch.setattr(form, "locator", lambda name: link if name == selector else locate(name))
    sample_data.row_factory = sqlite3.Row
    key = dict(platform="jobsdb", platform_job_id=FORM_JOB)
    previous = ledger.open_attempt(sample_data, **key, material_sha256="a" * 64)
    ledger.finish_attempt(sample_data, previous, state="failed", stage="materials", reason="仅评分：通过，84 分",
                          detail={"score_only": True, "gate": {"score": 84, "threshold": 65}})
    before = snapshot(sample_data)

    response = client.post(VACANCY + "/deliver",
                           data={"csrf_token": token(client, "/pool"), "manual_override": "1"})

    assert response.status_code == 200
    assert "人工放行（评分 84/阈值 65）" in response.get_data(as_text=True)
    for document in (parse_page(response), page(client, VACANCY)):
        advice = document.find(".//aside[@class='panel next-step']/p")
        assert f"该岗位不在 JobsDB 站内申请，申请网站为 {host}。" in visible_text(advice)
        assert "你需要在对方网站手动完成申请。本工作台不会代为提交。" in visible_text(advice)
        assert advice.find("a").get("href") == href
    attempt = ledger.attempt_history(sample_data, **key)[0]
    assert (attempt["state"], attempt["stage"]) == ("failed", "materials")
    assert attempt["detail"]["external_ats"] == {"host": host, "url": href}
    assert snapshot(sample_data) == before and form.actions == [] and form.url == FORM_URL


def test_external_ats_next_step_falls_back_to_job_detail(client, materials, sample_data, monkeypatch):
    host = "apply.employer.example"
    stop = jobsdb_apply.DeliveryStopped(f"外部 ATS：{host}")
    monkeypatch.setattr(materials, "observe", Mock(side_effect=stop))
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)

    response = post_delivery(client)

    assert response.status_code == 200
    for document in (parse_page(response), page(client, VACANCY)):
        advice = document.find(".//aside[@class='panel next-step']/p")
        assert host in visible_text(advice)
        assert "再点击岗位页的申请按钮" in visible_text(advice)
        link = advice.find("a")
        assert (visible_text(link), link.get("href")) == ("打开 JobsDB 岗位详情", f"https://hk.jobsdb.com/job/{JOB}")
    sample_data.row_factory = sqlite3.Row
    attempt = ledger.attempt_history(sample_data, **KEY)[0]
    assert attempt["detail"]["external_ats"] == {"host": host}


def test_delivery_and_reopen(client, sample_data, vacancy_delivery_browser):
    browser, form = vacancy_delivery_browser
    response = post_delivery(client)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for value in ("本次投递结果：已投递", "已上传（平台编号 new）",
                  f"已提交（平台凭据 {FORM_URL}/apply/success）", "已送达"):
        assert value in html
    assessment = page(client, VACANCY).find(".//section[@aria-label='最近一次匹配评审']")
    assert "85 / 100" in visible_text(assessment)
    before = snapshot(sample_data)
    repeated = post_delivery(client).get_data(as_text=True)
    assert "已投递过，已跳过" in repeated and "已提交" in repeated
    browser.start.assert_called_once_with()
    assert form.actions.count("upload") == form.actions.count("submit") == 1
    assert snapshot(sample_data) == before


@pytest.mark.parametrize("record", ["delivered", "apply-evidence"])
def test_delivered_vacancy_skips_when_delivery_config_is_missing(
        client, data_dir, sample_data, vacancy_delivery_browser, record):
    browser, form = vacancy_delivery_browser
    initial = post_delivery(client)
    assert initial.status_code == 200 and "本次投递结果：已投递" in initial.get_data(as_text=True)

    (data_dir / "delivery.json").unlink()
    if record == "apply-evidence":
        sample_data.execute("DELETE FROM delivery_attempt WHERE platform='jobsdb' AND platform_job_id=?", (FORM_JOB,))
    else:
        sample_data.execute("DELETE FROM claim WHERE platform='jobsdb' AND platform_job_id=? AND step='apply'",
                            (FORM_JOB,))
    before = snapshot(sample_data)
    repeated = post_delivery(client)

    assert repeated.status_code == 200
    assert "本次投递结果：已投递过，已跳过" in repeated.get_data(as_text=True)
    browser.start.assert_called_once_with()
    assert form.actions.count("upload") == form.actions.count("submit") == 1
    assert snapshot(sample_data) == before


@pytest.mark.parametrize("action", ["upload", "apply"])
def test_vacancy_delivery_shows_unavailable_authorization_in_vacancy_and_inbox(
        client, sample_data, vacancy_delivery_browser, action):
    browser, form = vacancy_delivery_browser
    ledger.set_authorization(sample_data, platform="jobsdb", action=action, max_outbound=0, expires_at=4102444800)
    before = snapshot(sample_data)

    response = post_delivery(client)

    assert response.status_code == 200
    assert snapshot(sample_data) == before
    browser.start.assert_not_called()
    assert form.actions == [] and form.payload is None
    reason = f"{action} 授权不可用（未配置、已用尽或已过期）。未取得任何动作权，无法据平台状态对账"
    rendered = parse_page(response).find(".//div[@class='delivery-result']")
    assert visible_text(rendered.find("p")) == "本次投递结果：未投递"
    assert rendered.find("./details/pre").text == reason
    next_step = page(client, VACANCY).find(".//aside[@class='panel next-step']/p")
    assert visible_text(next_step) == "到 JobsDB 平台设置检查本次授权。"
    attempt_id = sample_data.execute("SELECT id FROM delivery_attempt WHERE platform_job_id=?", (FORM_JOB,)).fetchone()[0]
    pending = page(client, "/inbox").find(f".//article[@id='jobsdb-attempt-{attempt_id}']")
    action_label = {"upload": "上传简历", "apply": "提交申请"}[action]
    assert visible_text(pending.find("./p")) == f"本次授权不可用，无法{action_label}。"
    assert pending.find("./details/pre").text == reason


def test_unknown_claim_and_lock(client, data_dir, sample_data, materials, monkeypatch):
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)
    with jobsdb_apply.run_lock(data_dir):
        before = snapshot(sample_data)
        response = post_delivery(client)
        assert response.status_code == 409 and "已有进程在投递" in response.get_data(as_text=True)
        assert snapshot(sample_data) == before and materials.reads == 0
    sample_data.row_factory = sqlite3.Row
    ledger.claim_step(sample_data, platform="jobsdb", platform_job_id=JOB, step="upload", material_sha256="ab" * 32)
    before = snapshot(sample_data)
    response = post_delivery(client).get_data(as_text=True)
    assert "本次投递结果：未投递" in response and "材料未在平台留下记录" in response
    for document in (response, client.get(PLATFORM).get_data(as_text=True)):
        assert "到 JobsDB 核对" not in document
    assert snapshot(sample_data) == before and materials.actions() == []


@pytest.mark.parametrize("invalid", ["missing", "json", "answers", "relative", "link", "directory"])
def test_invalid_materials(client, data_dir, sample_data, materials, monkeypatch, invalid):
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)
    path = data_dir / "delivery.json"
    resume = data_dir / FILE
    if invalid == "missing":
        path.unlink()
    elif invalid == "json":
        path.write_text("{")
    elif invalid == "answers":
        path.write_text(json.dumps({"resume": str(resume), "answers": {"q": []}}))
    elif invalid == "relative":
        path.write_text(json.dumps({"resume": FILE, "answers": {}}))
    else:
        resume.unlink()
        if invalid == "link":
            resume.symlink_to(path)
        else:
            resume.mkdir()
    before = snapshot(sample_data)
    assert post_delivery(client).status_code == 400
    assert snapshot(sample_data) == before and materials.actions() == [] and materials.reads == 0


def test_cli_and_button_use_same_entry(client, data_dir, tmp_path, materials, monkeypatch):
    from unittest.mock import Mock

    entry = Mock(wraps=jobsdb_apply_cli.run_delivery)
    assert jobsdb_apply.run_delivery is jobsdb_apply_cli.run_delivery
    monkeypatch.setattr(jobsdb_apply, "run_delivery", entry)
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)
    assert "本次投递结果：已投递" in post_delivery(client).get_data(as_text=True)
    cli_dir = tmp_path / "cli"
    with closing(ledger.connect_writer(storage.initialize(cli_dir))) as db:
        for action in ("upload", "apply"):
            ledger.set_authorization(db, platform="jobsdb", action=action, max_outbound=3, expires_at=4102444800)
    write_ai_config(cli_dir)
    answers = cli_dir / "answers.json"
    answers.write_text(json.dumps(ANSWERS))
    cli_source = Source(cli_dir)
    monkeypatch.setattr(jobsdb_apply_cli, "JobsDBSource", lambda *args, **kwargs: cli_source)
    monkeypatch.setattr(jobsdb_apply_cli, "run_delivery", entry)
    assert jobsdb_apply_cli.main(["--data-dir", str(cli_dir), "--job", JOB, "--resume", str(data_dir / FILE),
                                  "--answers", str(answers)]) == 0
    assert entry.call_count == 2
    assert materials.actions() == cli_source.actions() == ["upload", "apply"]


def test_unavailable_delivery_page(client, sample_data, materials, monkeypatch):
    def unavailable(self):
        raise RuntimeError("浏览器连接失败")
    monkeypatch.setattr(jobsdb_delivery.JobsDBSource, "_open", unavailable)
    before = snapshot(sample_data)
    response = post_delivery(client)
    assert response.status_code == 200
    result = parse_page(response).find(".//div[@class='delivery-result']")
    assert visible_text(result.find("p")) == "本次投递结果：未投递"
    assert result.find("./details/pre").text == "门控不可用：浏览器连接失败"
    assert snapshot(sample_data) == before


def test_sample_delivery_with_materials_stops_cleanly(client, sample_data, materials):
    sample_data.execute("UPDATE vacancy_alias SET platform_job_id='cedar-001' WHERE id='jobsdb-cedar'")
    before = snapshot(sample_data)
    response = post_delivery(client)
    assert response.status_code == 200
    result = parse_page(response).find(".//div[@class='delivery-result']")
    assert visible_text(result.find("p")) == "本次投递结果：未投递"
    assert result.find("./details/pre").text == "门控不可用：需要 JobsDB 数字岗位编号"
    assert snapshot(sample_data) == before


def test_ai_answer_escalation_visible_on_vacancy(client, data_dir, materials, monkeypatch):
    path = data_dir / "delivery.json"
    config = json.loads(path.read_text())
    path.write_text(json.dumps(dict(config, answers={})))
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)
    provider = FakeAI()
    provider.complete = Mock(side_effect=[
        provider.response, json.dumps({"escalation": {"id": "1", "reason": "缺少事实"}}),
    ])
    fake_codex(monkeypatch, provider=provider)
    response = post_delivery(client)
    html = response.get_data(as_text=True)
    assert "AI 升级：「测试问题」缺少事实" in html
    assert "测试问题" in html and "甲 / 乙" in html
    for document in (parse_page(response), page(client, VACANCY)):
        advice = document.find(".//aside[@class='panel next-step']/p")
        assert visible_text(advice) == "这些问题需要你本人确认：测试问题"
    assert provider.complete.call_count == 2
    assert materials.reconciles == 0 and not materials.actions()


def test_jobsdb_document_library_and_public_profile_summary(client, sample_data):
    path = "/platforms/jobsdb"
    section = ".//section[@id='resumes']"
    library = page(client, path).find(section)
    assert library is not None
    assert visible_text(library.find("h2")) == "JobsDB 简历库"
    assert "当前快照没有简历" in "".join(library.itertext())
    for channel in ("boss", "offertoday"):
        assert page(client, f"/platforms/{channel}").find(".//section[@class='document-library']") is None
    profile = page(client, "/profile")
    assert profile.find(".//section[@class='document-library']") is None
    assert "平台简历库" not in [visible_text(heading) for heading in profile.iter("h2")]
    summary = profile.find(".//section[@aria-labelledby='platform-resumes-heading']")
    assert definition_values(summary.find("dl")) == {
        "JobsDB": "0 份 · 查看 JobsDB 简历库",
        "Boss 直聘": "无文件简历库（在线简历/聊天发送未接入）",
        "OfferToday": "无文件简历库",
    }
    assert summary.find(".//a[@href='/platforms/jobsdb#resumes']") is not None
    sample_data.executemany("INSERT INTO jobsdb_document VALUES (?,?,?,?,?,?)", [
        ("33333333-abcd-4000-8000-000000000000", "a.docx", 0, 0, "Added yesterday", 3),
        ("22222222-abcd-4000-8000-000000000000", "a.docx", 0, 1, "Added last week", 3),
        ("44444444-abcd-4000-8000-000000000000", "b.docx", 0, 0, "Added last month", 3),
        ("11111111-abcd-4000-8000-000000000000", "<默认>.pdf", 1, 1, "Added today", 3),
    ])
    listing = page(client, path)
    library = listing.find(section)
    assert [visible_text(row) for row in library.findall("./ul/li")] == [
        "<默认>.pdf 默认 对雇主可见 Added today · 11111111 下载备份 删除",
        "a.docx 对雇主可见 Added last week · 22222222 设为默认 下载备份 删除",
        "a.docx Added yesterday · 33333333 设为默认 下载备份 删除",
        "b.docx Added last month · 44444444 设为默认 下载备份 删除",
    ]
    assert len(library.findall(".//form")) == 8
    default_forms = [form for form in library.findall("./ul/li//form") if form.get("action").endswith("/default")]
    assert [form.get("action") for form in default_forms] == [
        f"{path}/resumes/{uid}-abcd-4000-8000-000000000000/default"
        for uid in ("22222222", "33333333", "44444444")
    ]
    for form in default_forms:
        assert form.get("method") == "post"
        assert form.find("./input[@name='csrf_token']").get("value")
    assert library.find(".//script") is None
    profile = page(client, "/profile")
    summary = profile.find(".//section[@aria-labelledby='platform-resumes-heading']")
    assert definition_values(summary.find("dl"))["JobsDB"] == "4 份 · 查看 JobsDB 简历库"
    assert "<默认>.pdf" not in visible_text(profile)


def test_advanced_document_comes_from_this_jobs_upload(client, sample_data):
    def documents(alias):
        detail = page(client, f"/vacancies/{alias}")
        return definition_values(detail.find('.//details/dl[@aria-label="平台文档"]'))

    label = "本岗使用的平台文档"
    assert documents("jobsdb-cedar")[label] == "尚无取证的上传"
    sample_data.execute("INSERT INTO attempt VALUES ('jobsdb','cedar-001',?,1)", ("ab" * 32,))
    sample_data.execute("INSERT INTO claim VALUES ('jobsdb','cedar-001','upload',?,1)",
                        (json.dumps(dict(platform_ref="doc-123", filename="历史文件.pdf")),))
    assert documents("jobsdb-cedar")[label] == "历史文件.pdf · doc-123"
    assert documents("jobsdb-field")[label] == "尚无取证的上传"


def test_configured_document_missing_on_platform_stops_page_delivery(client, data_dir, materials, monkeypatch):
    path = data_dir / "delivery.json"
    config = json.loads(path.read_text())
    config["document"] = "00000000-1111-2222-3333-444444444444"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(jobsdb_delivery, "JobsDBSource", lambda *_: materials)
    response = post_delivery(client)
    assert response.status_code == 200
    assert "选文档页缺少与指定编号和文件名一致的唯一选项。未取得任何动作权" in response.get_data(as_text=True)
    assert materials.reconciles == 0 and materials.actions() == []


@pytest.mark.parametrize("prefix", ["门控未通过", "AI 升级"])
def test_inbox_shows_gate_stop_reason_and_advice(client, sample_data, live_job, prefix):
    target = dict(platform="jobsdb", platform_job_id=JOB)
    attempt = ledger.open_attempt(sample_data, **target, material_sha256="ab" * 32)
    ledger.finish_attempt(sample_data, attempt, state="failed", stage="materials",
                          reason=f"{prefix}：需要到岗日期",
                          detail=dict(source="job_gate", gate=dict(score=55, advice=["补充最早可到岗日期"])))

    ticket = page(client, "/inbox").find(f".//article[@id='jobsdb-attempt-{attempt}']")
    assert prefix not in visible_text(ticket.find("./p"))
    assert ticket.find("./details/pre").text == f"{prefix}：需要到岗日期"
    assert "补充最早可到岗日期" in visible_text(ticket)
    assert ticket.find("a").attrib["href"] == live_job


def test_vacancy_shows_latest_completed_gate_assessment(client, sample_data, live_job):
    target = dict(platform="jobsdb", platform_job_id=JOB)
    earlier = ledger.open_attempt(sample_data, **target, material_sha256="ab" * 32, now=1)
    ledger.finish_attempt(sample_data, earlier, state="failed", stage="materials", reason="门控未通过：旧原因",
                          detail=dict(gate=dict(score=35, advice=["旧建议"])))
    reviewed = ledger.open_attempt(sample_data, **target, material_sha256="ab" * 32, now=2)
    ledger.finish_attempt(sample_data, reviewed, state="failed", stage="materials", reason="门控未通过：缺少执照",
                          detail=dict(gate=dict(score=62, threshold=70, jd_truncated=True, resume_truncated=True,
                                                escalation=None,
                                                constraints=[dict(name="叉车执照", status="unsatisfied",
                                                                  evidence="现有资料显示尚未取得")],
                                                advice=["补充当前执照状态"])))
    latest = ledger.open_attempt(sample_data, **target, material_sha256="ab" * 32, now=3)
    ledger.finish_attempt(sample_data, latest, state="failed", stage="materials", reason="门控不可用：缺少 ai.json",
                          detail=dict(source="job_gate", gate=dict(reason="缺少 ai.json")))

    document = page(client, live_job)
    assessment = document.find(".//section[@aria-label='最近一次匹配评审']")
    assert assessment is not None
    summary = visible_text(assessment)
    assert "62 / 100" in summary and "JD 已截断" in summary
    assert "简历正文已截断" in summary
    assert "叉车执照" in summary and "现有资料显示尚未取得" in summary
    assert "补充当前执照状态" in summary and "旧建议" not in summary
