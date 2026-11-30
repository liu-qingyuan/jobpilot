import json
from contextlib import closing

import pytest

from jobpilot import create_app, storage
from test_pages import definition_values, page, visible_text


DOCUMENT_ID = "12345678-abcd-4000-8000-000000000000"
APPLICATION_URL = "https://hk.jobsdb.com/job/42/apply/success"
RESUME_FILENAME = "示例简历.pdf"
UNCERTAIN = "结果未明，请到 JobsDB 核对"
LIMITS = {
    "上传": "上限 4 次 · 已用 2 次 · 有效余量 0 次 · 到期 1970-01-01 00:01:40 UTC",
    "提交": "上限 5 次 · 已用 1 次 · 有效余量 4 次 · 到期 2100-01-01 00:00:00 UTC",
}


@pytest.fixture
def workbench(tmp_path):
    client = create_app(tmp_path).test_client()
    with closing(storage.connect(tmp_path / "jobpilot.sqlite3")) as db:
        yield client, db


def projection(client):
    platform = page(client, "/platforms/jobsdb")
    item = next(item for item in platform.findall(".//li")
                if item.find("./a[@href='/vacancies/jobsdb-cedar']") is not None)
    detail = page(client, "/vacancies/jobsdb-cedar")
    selector = ".//dl[@class='jobsdb-evidence']"
    fields = definition_values(item.find(selector))
    assert fields == definition_values(detail.find(selector))
    assert list(fields) == ["简历", "申请", "送达"]
    listing_advanced = item.find(".//details")
    vacancy_advanced = detail.find(".//details[@id='advanced']")
    ledger_selector = "./dl[@aria-label='内部账目']"
    internal = definition_values(vacancy_advanced.find(ledger_selector))
    assert internal == definition_values(listing_advanced.find(ledger_selector))
    for advanced in (vacancy_advanced, listing_advanced):
        assert "open" not in advanced.attrib
        assert visible_text(advanced.find("summary")) == "高级 · 岗位细节"
        for child in list(advanced):
            if child.tag != "summary":
                advanced.remove(child)
    for rendered in (visible_text(detail), visible_text(item)):
        for hidden in ("上限", "已用", "有效余量", "剩余", DOCUMENT_ID, "hk.jobsdb.com"):
            assert hidden not in rendered
    return fields, internal


def test_empty_ledger_projects_pending_authorization(workbench):
    client, _ = workbench
    assert projection(client) == (
        {"简历": "未选择简历", "申请": "尚未申请", "送达": "未送达"},
        {"简历": "尚未上传", "申请": "尚未申请", "上传": "待授权", "提交": "待授权"},
    )


@pytest.mark.parametrize(("upload", "apply", "public", "internal"), [
    (None, "absent", (UNCERTAIN, "尚未申请", "未送达"), ("上传结果未明", "尚未申请")),
    (DOCUMENT_ID, None, (RESUME_FILENAME, UNCERTAIN, "未送达"),
     (f"已上传（平台编号 {DOCUMENT_ID}）", "结果未明，不要重试")),
    (DOCUMENT_ID, APPLICATION_URL, (RESUME_FILENAME, "已提交", "已送达"),
     (f"已上传（平台编号 {DOCUMENT_ID}）", f"已提交（平台凭据 {APPLICATION_URL}）")),
    ("absent", APPLICATION_URL, ("未选择简历", "已提交", "未送达"),
     ("尚未上传", f"已提交（平台凭据 {APPLICATION_URL}）")),
])
def test_both_pages_project_job_evidence_after_expiry(workbench, upload, apply, public, internal):
    client, db = workbench
    db.execute("INSERT INTO authorization VALUES ('jobsdb', 'upload', 4, 2, 100)")
    db.execute("INSERT INTO authorization VALUES ('jobsdb', 'apply', 5, 1, 4102444800)")
    db.execute("INSERT INTO attempt VALUES ('jobsdb', 'cedar-001', ?, 10)", ("aa" * 32,))
    for step, ref in (("upload", upload), ("apply", apply)):
        if ref == "absent":
            continue
        evidence = {"platform_ref": ref}
        if step == "upload":
            evidence["filename"] = RESUME_FILENAME
        encoded = json.dumps(evidence) if ref is not None else None
        db.execute("INSERT INTO claim VALUES ('jobsdb', 'cedar-001', ?, ?, 11)", (step, encoded))
    assert projection(client) == (
        dict(zip(("简历", "申请", "送达"), public, strict=True)),
        {"简历": internal[0], "申请": internal[1], **LIMITS},
    )
    untouched = page(client, "/vacancies/jobsdb-naze").find(".//dl[@class='jobsdb-evidence']")
    assert definition_values(untouched)["简历"] == "未选择简历"
    assert definition_values(untouched)["申请"] == "尚未申请"

    limits = page(client, "/platforms/jobsdb").find(".//aside/details")
    assert "open" not in limits.attrib
    assert visible_text(limits.find("summary")) == "内部限额"
    assert definition_values(limits.find("./dl[@class='authorization']")) == LIMITS


def test_other_platform_shows_own_settings_without_job_projection(workbench):
    client, db = workbench
    db.execute("INSERT INTO authorization VALUES ('boss', 'contact', 1, 3, 4102444800)")
    platform = page(client, "/platforms/boss")
    settings = definition_values(platform.find(".//aside/details/dl[@class='authorization']"))
    assert settings == {"contact": "上限 1 次 · 已用 3 次 · 有效余量 0 次 · 到期 2100-01-01 00:00:00 UTC"}
    assert platform.find(".//dl[@class='jobsdb-evidence']") is None
    assert page(client, "/vacancies/boss-shio").find(".//dl[@class='jobsdb-evidence']") is None
    assert definition_values(page(client, "/platforms/jobsdb").find(".//aside/details/dl[@class='authorization']")) == {
        "动作授权": "待授权"
    }
