import json
from collections import defaultdict
from pathlib import Path
from sqlite3 import Connection


GROUPS = {
    "identity": "基本身份",
    "contact": "联系方式",
    "residency": "居留与到岗",
    "pay": "薪酬期望",
    "skills": "技能与经历",
    "answers": "问卷答案",
}


def import_facts(conn: Connection, path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("facts"), list):
        raise ValueError("JSON 须为包含 facts 数组的对象")

    counts = dict.fromkeys(GROUPS, 0)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for index, row in enumerate(data["facts"], start=1):
            if not isinstance(row, dict):
                raise ValueError(f"第 {index} 条须为 JSON 对象")
            group = row.get("group")
            if not isinstance(group, str) or group not in GROUPS:
                raise ValueError(f"第 {index} 条的 group 不是有效分组")
            label, value = row.get("label"), row.get("value")
            if not isinstance(label, str) or not label.strip():
                raise ValueError(f"第 {index} 条的 label 须为非空字符串")
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"第 {index} 条的 value 须为非空字符串")

            conn.execute("""
                INSERT INTO fact (grp, label, value, updated_at) VALUES (?, ?, ?, unixepoch())
                ON CONFLICT (grp, label) DO UPDATE SET
                    value = excluded.value, updated_at = excluded.updated_at
            """, (group, label, value))
            counts[group] += 1
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return counts


def grouped_facts(conn: Connection) -> list:
    rows_by_group = defaultdict(list)
    for group, label, value in conn.execute("SELECT grp, label, value FROM fact ORDER BY id"):
        rows_by_group[group].append({"label": label, "value": value})
    return [
        {"key": group, "title": title, "rows": rows_by_group[group]}
        for group, title in GROUPS.items()
    ]
