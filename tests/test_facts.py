import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote

import pytest

from jobpilot import create_app, storage
from jobpilot.facts import grouped_facts, import_facts
from test_pages import page, token, visible_text


SAMPLE = Path(__file__).parent / "fixtures" / "profile_sample.json"
SAMPLE_COUNTS = {"identity": 2, "contact": 2, "residency": 1, "pay": 1, "skills": 1, "answers": 0}
TITLES = ["基本身份", "联系方式", "居留与到岗", "薪酬期望", "技能与经历", "问卷答案"]
EMPTY_MESSAGE = "还没有公共资料。用导入命令添加后这里会分组显示。"
V5_SCRIPTS = ("initial.sql", "evidence.sql", "platform_browsing.sql", "inbox.sql", "ledger.sql")


def legacy_database(tmp_path, version):
    path = tmp_path / "jobpilot.sqlite3"
    with closing(storage.connect(path)) as conn:
        for name in V5_SCRIPTS[:version]:
            conn.executescript(Path(storage.__file__).with_name(name).read_text(encoding="utf-8"))
        conn.execute(f"PRAGMA user_version = {version}")
    return path


@pytest.mark.parametrize("version", [0, 4, 5])
def test_migration_adds_fact_table(tmp_path, version):
    legacy_database(tmp_path, version)
    with closing(storage.connect(storage.initialize(tmp_path))) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 10
        assert [row["name"] for row in conn.execute("PRAGMA table_info(fact)")] == [
            "id", "grp", "label", "value", "updated_at",
        ]
        assert conn.execute("PRAGMA table_list(fact)").fetchone()["strict"] == 1
        assert conn.execute("SELECT count(*) FROM fact").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM todo").fetchone()[0] == 3


def test_reopen_v6_preserves_facts(tmp_path):
    with closing(storage.connect(storage.initialize(tmp_path))) as conn:
        import_facts(conn, SAMPLE)
        before = conn.execute("SELECT * FROM fact ORDER BY id").fetchall()
    with closing(storage.connect(storage.initialize(tmp_path))) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 10
        assert conn.execute("SELECT * FROM fact ORDER BY id").fetchall() == before


def test_migration_rejects_unknown_version(tmp_path):
    with closing(storage.connect(storage.initialize(tmp_path))) as conn:
        conn.execute("PRAGMA user_version = 11")
    with pytest.raises(RuntimeError, match="Unsupported JobPilot database version: 11"):
        storage.initialize(tmp_path)


def write_facts(tmp_path, rows):
    path = tmp_path / "test.facts.json"
    path.write_text(json.dumps({"facts": rows}, ensure_ascii=False), encoding="utf-8")
    return path


def test_import_groups_sample_and_updates_in_place(tmp_path):
    sample_rows = json.loads(SAMPLE.read_text(encoding="utf-8"))["facts"]
    with closing(storage.connect(storage.initialize(tmp_path))) as conn:
        assert import_facts(conn, SAMPLE) == SAMPLE_COUNTS
        assert conn.execute("SELECT count(*) FROM fact").fetchone()[0] == len(sample_rows) == 7
        assert grouped_facts(conn) == [
            {"key": key, "title": title, "rows": [
                {"label": row["label"], "value": row["value"]}
                for row in sample_rows if row["group"] == key
            ]}
            for key, title in zip(SAMPLE_COUNTS, TITLES, strict=True)
        ]

        before = conn.execute("SELECT id FROM fact WHERE grp = 'identity' AND label = '姓名'").fetchone()[0]
        conn.execute("UPDATE fact SET updated_at = 0 WHERE id = ?", (before,))
        update = write_facts(tmp_path, [{"group": "identity", "label": "姓名", "value": "示例 李四"}])
        assert import_facts(conn, update) == {**dict.fromkeys(SAMPLE_COUNTS, 0), "identity": 1}
        assert conn.execute("SELECT count(*) FROM fact").fetchone()[0] == len(sample_rows)
        row = conn.execute("SELECT * FROM fact WHERE id = ?", (before,)).fetchone()
        assert row["value"] == "示例 李四"
        assert row["updated_at"] > 0


@pytest.mark.parametrize(("invalid", "reason"), [
    ({"group": "unknown"}, "group 不是有效分组"),
    ({"value": ""}, "value 须为非空字符串"),
    ({"value": " \t"}, "value 须为非空字符串"),
    ({"value": 123}, "value 须为非空字符串"),
    ({"label": ""}, "label 须为非空字符串"),
])
def test_invalid_second_row_rolls_back_import(tmp_path, invalid, reason):
    valid = {"group": "identity", "label": "姓名", "value": "示例 张三"}
    path = write_facts(tmp_path, [valid, {**valid, **invalid}])
    with closing(storage.connect(storage.initialize(tmp_path))) as conn:
        with pytest.raises(ValueError, match=f"第 2 条的 {reason}"):
            import_facts(conn, path)
        assert conn.execute("SELECT count(*) FROM fact").fetchone()[0] == 0
        assert not conn.in_transaction


def test_home_public_facts_render_as_label_and_value_only(tmp_path):
    client = create_app(tmp_path).test_client()
    empty_page = page(client, "/")
    section = empty_page.find(".//section[@class='profile-facts']")
    assert [item.tag for item in section] == ["p"]
    assert visible_text(section.find("p")) == EMPTY_MESSAGE

    with closing(storage.connect(tmp_path / "jobpilot.sqlite3")) as conn:
        import_facts(conn, SAMPLE)
    document = page(client, "/")
    section = document.find(".//section[@class='profile-facts']")
    assert visible_text(section.find("h2")) == "公共资料"
    cards = section.findall(".//article")
    assert [visible_text(card.find("h3")) for card in cards] == TITLES
    sample_rows = json.loads(SAMPLE.read_text(encoding="utf-8"))["facts"]
    for group, card in zip(SAMPLE_COUNTS, cards, strict=True):
        rows = card.findall(".//div[@class='profile-fact-row']")
        assert all([cell.tag for cell in row] == ["dt", "dd"] for row in rows)
        assert [[visible_text(cell) for cell in row] for row in rows] == [
            [entry["label"], entry["value"]] for entry in sample_rows if entry["group"] == group
        ]
    assert visible_text(cards[-1].find("p")) == "未填写"
    assert all(word not in visible_text(document) for word in (
        "identity", "contact", "grp", "updated_at", "UNKNOWN", "EVIDENCED", "SUBMITTED",
    ))
    assert all(node.tag not in {"a", "form", "input", "button", "iframe", "base"} for node in section.iter())
    assert [link.get("href") for link in document.iter("a")] == [link.get("href") for link in empty_page.iter("a")]


def test_profile_facts_editor_renders_saved_rows_and_all_add_forms(tmp_path):
    client = create_app(tmp_path).test_client()
    with closing(storage.connect(tmp_path / "jobpilot.sqlite3")) as conn:
        import_facts(conn, SAMPLE)
    section = page(client, "/profile").find(".//section[@id='public-facts']")
    assert visible_text(section.find("h2")) == "公共资料"
    cards = section.findall(".//article")
    assert [visible_text(card.find("h3")) for card in cards] == TITLES
    sample_rows = json.loads(SAMPLE.read_text(encoding="utf-8"))["facts"]
    for group, card in zip(SAMPLE_COUNTS, cards, strict=True):
        rows = [row for row in sample_rows if row["group"] == group]
        saves = card.findall(".//form[@action='/profile/facts']")
        assert len(saves) == len(rows) + 1
        for form, row in zip(saves[:-1], rows, strict=True):
            assert form.find("label/input[@name='label']").get("value") == row["label"]
            assert unquote(form.find("input[@name='original_label']").get("value")) == row["label"]
            assert visible_text(form.find("label/textarea[@name='value']")) == row["value"]
            assert visible_text(form.find("button")) == "保存"
        assert saves[-1].find("input[@name='original_label']").get("value") == ""
        assert saves[-1].find("input[@name='group']").get("value") == group
        assert visible_text(saves[-1].find("button")) == "新增"
        assert [unquote(field.get("value")) for field in card.findall(
            ".//form[@action='/profile/facts/delete']/input[@name='label']"
        )] == [row["label"] for row in rows]
    for field in ("grp", "updated_at"):
        assert field not in visible_text(section)
        assert section.find(f".//input[@name='{field}']") is None


def test_profile_fact_forms_keep_identity_for_legacy_names(tmp_path):
    client = create_app(tmp_path).test_client()
    legacy = "旧名称\r含换行\0和百分号%0A"
    with closing(storage.connect(tmp_path / "jobpilot.sqlite3")) as conn:
        conn.execute("INSERT INTO fact VALUES (1,'identity',?,'旧内容',1)", (legacy,))

        def submit(action, **fields):
            form = page(client, "/profile").find(f".//form[@action='{action}']")
            payload = {field.get("name"): field.get("value") for field in form.findall("input[@type='hidden']")}
            assert not set("\r\n\0") & set("".join(payload.values()))
            assert client.post(action, data=payload | fields).status_code == 303

        submit("/profile/facts", label="新名称", value="新内容")
        assert [tuple(row) for row in conn.execute("SELECT id, label, value FROM fact")] == [
            (1, "新名称", "新内容"),
        ]
        conn.execute("UPDATE fact SET label = ? WHERE id = 1", (legacy,))
        submit("/profile/facts/delete")
        assert conn.execute("SELECT count(*) FROM fact").fetchone()[0] == 0


def test_profile_fact_lifecycle(tmp_path):
    client = create_app(tmp_path).test_client()
    csrf = token(client, "/profile")

    def post(suffix="", **fields):
        response = client.post("/profile/facts" + suffix, data={
            "csrf_token": csrf, "group": "identity", **fields,
        })
        assert response.status_code == 303
        assert response.location == "/profile#public-facts"

    with closing(storage.connect(tmp_path / "jobpilot.sqlite3")) as conn:
        post(original_label="", label="  姓名 ", value=" 示例张三 ")
        original = conn.execute("SELECT id, label, value FROM fact").fetchone()
        assert tuple(original)[1:] == ("姓名", "示例张三")
        post(original_label="姓名", label="姓名", value="示例李四")
        assert conn.execute("SELECT value FROM fact").fetchone()[0] == "示例李四"
        post(original_label="姓名", label="姓名示例", value="示例李四")
        assert tuple(conn.execute("SELECT id, label, value FROM fact").fetchone()) == (
            original["id"], "姓名示例", "示例李四",
        )
        post("/delete", label="姓名示例")
        assert conn.execute("SELECT count(*) FROM fact").fetchone()[0] == 0
        post(original_label="不存在的原标签", label="姓名", value="示例张三")
        assert "示例张三" in visible_text(page(client, "/"))
        post("/delete", label="姓名")
        assert "示例张三" not in visible_text(page(client, "/"))


@pytest.mark.parametrize("fields", [
    {"group": "unknown"}, {"label": " \t"}, {"value": "\n"}, {"label": "名" * 201}, {"value": "值" * 2001},
])
def test_profile_rejects_invalid_facts(tmp_path, fields):
    client = create_app(tmp_path).test_client()
    payload = {"group": "identity", "label": "名称", "value": "内容", "csrf_token": token(client, "/profile")}
    assert client.post("/profile/facts", data=payload | fields).status_code == 400
    with closing(storage.connect(tmp_path / "jobpilot.sqlite3")) as conn:
        assert conn.execute("SELECT count(*) FROM fact").fetchone()[0] == 0


def test_profile_fact_conflicts_and_transaction_failures_leave_rows_unchanged(tmp_path):
    client = create_app(tmp_path).test_client()
    csrf = token(client, "/profile")
    with closing(storage.connect(tmp_path / "jobpilot.sqlite3")) as conn:
        import_facts(conn, SAMPLE)
        before = conn.execute("SELECT * FROM fact ORDER BY id").fetchall()
        conn.execute("""
            CREATE TRIGGER reject_example AFTER UPDATE ON fact WHEN NEW.label = '无法保存'
            BEGIN SELECT RAISE(FAIL, 'test failure'); END
        """)
        payload = {"csrf_token": csrf, "group": "identity", "original_label": "姓名", "value": "新内容"}
        for fields in (
            {"label": " 香港身份证号码 "},
            {"original_label": "", "label": "姓名"},
            {"label": "无法保存"},
        ):
            assert client.post("/profile/facts", data=payload | fields).status_code == 400
            assert conn.execute("SELECT * FROM fact ORDER BY id").fetchall() == before

        assert client.post("/profile/facts/delete", data={
            "csrf_token": csrf, "group": "identity", "label": "不存在",
        }).status_code == 400
        assert conn.execute("SELECT * FROM fact ORDER BY id").fetchall() == before


def run_import(path, data_dir):
    return subprocess.run(
        [sys.executable, "-m", "jobpilot.facts_cli", "import", str(path), "--data-dir", str(data_dir)],
        capture_output=True, text=True,
    )


def test_cli_reports_all_group_counts(tmp_path):
    result = run_import(SAMPLE, tmp_path)
    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout.splitlines() == [
        f"{title}：{count} 条" for title, count in zip(TITLES, SAMPLE_COUNTS.values(), strict=True)
    ]
    with closing(storage.connect(tmp_path / "jobpilot.sqlite3", read_only=True)) as conn:
        assert conn.execute("SELECT count(*) FROM fact").fetchone()[0] == 7


@pytest.mark.parametrize("file_exists", [False, True])
def test_cli_reports_file_and_json_errors(tmp_path, file_exists):
    path = tmp_path / "bad.facts.json"
    if file_exists:
        path.write_text("{", encoding="utf-8")
    result = run_import(path, tmp_path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "导入失败" in result.stderr
    assert ("line 1 column 2" if file_exists else "bad.facts.json") in result.stderr
