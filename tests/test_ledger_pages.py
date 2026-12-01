import json
from contextlib import closing

import pytest

from jobpilot import create_app, jobsdb_live, ledger, storage
from test_pages import definition_values, page, visible_text


DOCUMENT_ID = "12345678-abcd-4000-8000-000000000000"
APPLICATION_URL = "https://hk.jobsdb.com/job/42/apply/success"
RESUME_FILENAME = "示例简历.pdf"
LIMITS = {
    "上传": "上限 4 次 · 已用 2 次 · 有效余量 0 次 · 到期 1970-01-01 00:01:40 UTC",
    "提交": "上限 5 次 · 已用 1 次 · 有效余量 4 次 · 到期 2100-01-01 00:00:00 UTC",
}


@pytest.fixture
def workbench(tmp_path):
    client = create_app(tmp_path).test_client()
    with closing(storage.connect(tmp_path / "jobpilot.sqlite3")) as db:
        yield client, db


def test_pool_renders_latest_scored_review_and_orders_jobs(workbench, tmp_path):
    client, db = workbench

    def save_attempt(number, *, gate=None, delivered=False):
        attempt = ledger.open_attempt(db, platform="jobsdb", platform_job_id=number, material_sha256="ab" * 32)
        if delivered:
            ledger.finish_attempt(db, attempt, state="delivered")
        else:
            detail = {"gate": gate} if gate is not None else None
            ledger.finish_attempt(db, attempt, state="failed", stage="materials", reason="夹具停手", detail=detail)
        return attempt

    for number in ("20", "10", "9", "30", "40"):
        jobsdb_live.save_job(db, jobsdb_live.Job(number, f"https://hk.jobsdb.com/job/{number}",
                                               f"岗位 {number}", "示例公司", "香港", "合成 JD"))
    full = dict(score=92, threshold=65, constraints=[
        dict(name="粤语", status="satisfied", evidence="有粤语项目经验"),
        dict(name="叉车执照", status="unsatisfied", evidence="简历未列持证"),
    ], gaps=["缺少持证证明"], advice=["建议一", "建议二", "第三条不展示"])
    save_attempt("20", gate={"score": 99})
    latest = save_attempt("20", gate={"score": 92})
    evidence = tmp_path / "evidence" / str(latest) / "gate.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text(json.dumps(full, ensure_ascii=False), encoding="utf-8")
    save_attempt("20", gate={"reason": "最新尝试没有评分"})
    file_only = tmp_path / "evidence" / str(save_attempt("10")) / "gate.json"
    file_only.parent.mkdir(parents=True)
    file_only.write_text(json.dumps({"score": 62}), encoding="utf-8")
    save_attempt("9", gate={"score": 62})
    save_attempt("30", gate={"score": 100})
    save_attempt("30", delivered=True)

    document = page(client, "/pool")
    rows = {row.find("./th/a").text: row for row in document.findall(".//tbody/tr")}
    assert list(rows)[:4] == ["岗位 20", "岗位 9", "岗位 10", "岗位 40"]
    assert "岗位 30" not in rows and not any("/vacancies/boss-" in r.find("./th/a").get("href") for r in rows.values())
    assert rows["岗位 40"].find("./td").text == "未评分"
    row = rows["岗位 20"]
    assert row.find("./td").text == "92"
    assert row.find(".//a[@href='https://hk.jobsdb.com/job/20']") is not None
    assert row.find(".//form").get("action") == "/vacancies/jobsdb-20/deliver"
    assert row.find(".//input[@name='manual_override']").get("value") == "1"
    assert row.find(".//input[@name='csrf_token']").get("value")
    for value in ("示例公司", "粤语 · satisfied · 有粤语项目经验", "叉车执照 · unsatisfied · 简历未列持证",
                  "缺少持证证明", "建议一", "建议二"):
        assert value in visible_text(row)
    assert "第三条不展示" not in visible_text(row)
    for row in list(rows.values())[:4]:
        print(visible_text(row))


def projection(client):
    platform = page(client, "/platforms/jobsdb")
    item = next(item for item in platform.findall(".//li")
                if item.find("./a[@href='/vacancies/jobsdb-cedar']") is not None)
    detail = page(client, "/vacancies/jobsdb-cedar")
    selector = ".//dl[@class='jobsdb-evidence']"
    fields = definition_values(item.find(selector))
    assert fields == definition_values(detail.find(selector))
    assert list(fields) == ["简历", "投递"]
    listing_advanced = item.find(".//details")
    vacancy_advanced = detail.find(".//details[@id='advanced']")
    ledger_selector = "./details/dl[@aria-label='内部账目']"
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
        {"简历": "未选择简历", "投递": "未送达"},
        {"简历": "尚未上传", "申请": "尚未申请", "上传": "待授权", "提交": "待授权"},
    )


@pytest.mark.parametrize(("upload", "apply", "public", "internal"), [
    (None, "absent", ("未选择简历", "未送达"), ("材料占位无证据", "尚未申请")),
    (DOCUMENT_ID, None, (RESUME_FILENAME, "未送达"),
     (f"已上传（平台编号 {DOCUMENT_ID}）", "提交占位无证据")),
    (DOCUMENT_ID, APPLICATION_URL, (RESUME_FILENAME, "已送达"),
     (f"已上传（平台编号 {DOCUMENT_ID}）", f"已提交（平台凭据 {APPLICATION_URL}）")),
    ("absent", APPLICATION_URL, ("未选择简历", "未送达（本次未选简历）"),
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
        dict(zip(("简历", "投递"), public, strict=True)),
        {"简历": internal[0], "申请": internal[1], **LIMITS},
    )
    untouched = page(client, "/vacancies/jobsdb-naze").find(".//dl[@class='jobsdb-evidence']")
    assert definition_values(untouched)["简历"] == "未选择简历"
    assert definition_values(untouched)["投递"] == "未送达"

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


def test_both_pages_show_latest_attempt_and_keep_previous_failure(workbench):
    from jobpilot import ledger

    client, db = workbench
    key = dict(platform="jobsdb", platform_job_id="cedar-001", material_sha256="ab" * 32)
    first = ledger.open_attempt(db, **key)
    ledger.finish_attempt(db, first, state="failed", stage="submit", reason="材料已交接、申请未提交",
                          detail=dict(observed=dict(submit_clicked=True), evidence_path="evidence/first"))
    assert projection(client)[0] == {"简历": "未选择简历", "投递": "失败 · 停在提交点击后"}
    second = ledger.open_attempt(db, **key)
    ledger.finish_attempt(db, second, state="delivered", detail={"source": "reconcile"})
    assert projection(client)[0] == {"简历": "未选择简历", "投递": "已送达"}
    for route in ("/vacancies/jobsdb-cedar", "/platforms/jobsdb"):
        doc = page(client, route)
        table = next(t for t in doc.findall(".//table") if "evidence/first" in visible_text(t))
        assert table.find("caption").text == "投递尝试历史"
        rows = table.findall("./tbody/tr")
        assert len(rows) == 2
        assert "已送达" in visible_text(rows[0])
        assert "失败 · 停在提交点击后" in visible_text(rows[1])
        assert "材料已交接、申请未提交" in visible_text(rows[1])


def test_migrated_material_evidence_without_submission_shows_submit_stage(workbench):
    from jobpilot import ledger

    client, db = workbench
    key = dict(platform="jobsdb", platform_job_id="cedar-001", material_sha256="ab" * 32)
    attempt = ledger.open_attempt(db, **key)
    ledger.finish_attempt(db, attempt, state="failed", stage="submit", reason="材料已交接、申请未取得确认",
                          detail=dict(source="migration_v9", observed="有材料证据，无提交证据"))
    assert projection(client)[0]["投递"] == "失败 · 停在提交"
