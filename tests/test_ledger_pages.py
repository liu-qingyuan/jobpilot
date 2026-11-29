import json
from contextlib import closing

import pytest

from jobpilot import create_app, storage
from test_pages import definition_values, page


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
    assert list(fields) == ["简历", "申请", "送达", "有效余量"]
    return fields


def test_empty_ledger_projects_pending_authorization(workbench):
    client, _ = workbench
    assert projection(client) == {
        "简历": "尚未上传", "申请": "尚未申请", "送达": "未送达", "有效余量": "上传 待授权 提交 待授权",
    }


@pytest.mark.parametrize(("upload", "apply", "resume", "application", "delivery"), [
    (None, "absent", "上传结果未明", "尚未申请", "未送达"),
    ("doc-42", None, "已上传（平台编号 doc-42）", "结果未明，不要重试", "未送达"),
    ("doc-42", "app-42", "已上传（平台编号 doc-42）", "已提交（平台凭据 app-42）", "已送达"),
    ("absent", "app-42", "尚未上传", "已提交（平台凭据 app-42）", "未送达（本次未选简历）"),
])
def test_both_pages_project_job_evidence_after_expiry(workbench, upload, apply, resume, application, delivery):
    client, db = workbench
    db.execute("INSERT INTO authorization VALUES ('jobsdb', 'upload', 4, 2, 100)")
    db.execute("INSERT INTO authorization VALUES ('jobsdb', 'apply', 5, 1, 4102444800)")
    db.execute("INSERT INTO attempt VALUES ('jobsdb', 'cedar-001', ?, 10)", ("aa" * 32,))
    for step, ref in (("upload", upload), ("apply", apply)):
        if ref != "absent":
            encoded = json.dumps({"platform_ref": ref}) if ref is not None else None
            db.execute("INSERT INTO claim VALUES ('jobsdb', 'cedar-001', ?, ?, 11)", (step, encoded))
    assert projection(client) == {
        "简历": resume, "申请": application, "送达": delivery,
        "有效余量": "上传 剩余 0／4 次（已用 2） 提交 剩余 4／5 次（已用 1）",
    }
    untouched = page(client, "/vacancies/jobsdb-naze").find(".//dl[@class='jobsdb-evidence']")
    assert definition_values(untouched)["简历"] == "尚未上传"
    assert definition_values(untouched)["申请"] == "尚未申请"

    settings = page(client, "/platforms/jobsdb").find(".//aside/dl[@class='authorization']")
    assert definition_values(settings) == {
        "上传": "上限 4 次 · 已用 2 次 · 有效余量 0 次 · 到期 1970-01-01 00:01:40 UTC",
        "提交": "上限 5 次 · 已用 1 次 · 有效余量 4 次 · 到期 2100-01-01 00:00:00 UTC",
    }


def test_other_platform_shows_own_settings_without_job_projection(workbench):
    client, db = workbench
    db.execute("INSERT INTO authorization VALUES ('boss', 'contact', 1, 3, 4102444800)")
    platform = page(client, "/platforms/boss")
    settings = definition_values(platform.find(".//aside/dl[@class='authorization']"))
    assert settings == {"contact": "上限 1 次 · 已用 3 次 · 有效余量 0 次 · 到期 2100-01-01 00:00:00 UTC"}
    assert platform.find(".//dl[@class='jobsdb-evidence']") is None
    assert page(client, "/vacancies/boss-shio").find(".//dl[@class='jobsdb-evidence']") is None
    assert definition_values(page(client, "/platforms/jobsdb").find(".//aside/dl[@class='authorization']")) == {
        "动作授权": "待授权"
    }
