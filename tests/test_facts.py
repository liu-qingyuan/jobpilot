import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from jobpilot import create_app, storage
from jobpilot.facts import grouped_facts, import_facts
from test_pages import page, visible_text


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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 8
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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 8
        assert conn.execute("SELECT * FROM fact ORDER BY id").fetchall() == before


def test_migration_rejects_unknown_version(tmp_path):
    with closing(storage.connect(storage.initialize(tmp_path))) as conn:
        conn.execute("PRAGMA user_version = 9")
    with pytest.raises(RuntimeError, match="Unsupported JobPilot database version: 9"):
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


@pytest.mark.parametrize("path", ["/", "/profile"])
def test_public_facts_render_as_label_and_value_only(tmp_path, path):
    client = create_app(tmp_path).test_client()
    empty_page = page(client, path)
    section = empty_page.find(".//section[@class='profile-facts']")
    assert [item.tag for item in section] == (["p"] if path == "/" else ["h2", "p"])
    assert visible_text(section.find("p")) == EMPTY_MESSAGE

    with closing(storage.connect(tmp_path / "jobpilot.sqlite3")) as conn:
        import_facts(conn, SAMPLE)
    document = page(client, path)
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
