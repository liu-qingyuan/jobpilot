import json
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from sqlite3 import Connection, IntegrityError, SQLITE_CONSTRAINT_UNIQUE


GROUPS = {
    "identity": "基本身份",
    "contact": "联系方式",
    "residency": "居留与到岗",
    "pay": "薪酬期望",
    "skills": "技能与经历",
    "answers": "问卷答案",
}
MAX_LABEL_LENGTH = 200
MAX_VALUE_LENGTH = 2000


@contextmanager
def _write_transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def save_fact(conn, *, group, original_label, label, value):
    if group not in GROUPS:
        raise ValueError("请选择有效的公共资料分组")
    label, value = label.strip(), value.strip()
    if not label or len(label) > MAX_LABEL_LENGTH:
        raise ValueError(f"名称须为 1 至 {MAX_LABEL_LENGTH} 个字符")
    if not value or len(value) > MAX_VALUE_LENGTH:
        raise ValueError(f"内容须为 1 至 {MAX_VALUE_LENGTH} 个字符")

    try:
        with _write_transaction(conn):
            updated = conn.execute("""
                UPDATE fact SET label = ?, value = ?, updated_at = unixepoch()
                WHERE grp = ? AND label = ?
            """, (label, value, group, original_label))
            if updated.rowcount == 0:
                conn.execute("""
                    INSERT INTO fact (grp, label, value, updated_at) VALUES (?, ?, ?, unixepoch())
                """, (group, label, value))
    except IntegrityError as error:
        if error.sqlite_errorcode == SQLITE_CONSTRAINT_UNIQUE:
            raise ValueError("该分组已有同名资料") from error
        raise ValueError("无法保存公共资料") from error


def delete_fact(conn, *, group, label):
    if group not in GROUPS:
        raise ValueError("请选择有效的公共资料分组")
    with _write_transaction(conn):
        removed = conn.execute("DELETE FROM fact WHERE grp = ? AND label = ?", (group, label))
        if removed.rowcount == 0:
            raise ValueError("找不到要删除的资料")


def import_facts(conn: Connection, path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("facts"), list):
        raise ValueError("JSON 须为包含 facts 数组的对象")

    counts = dict.fromkeys(GROUPS, 0)
    with _write_transaction(conn):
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
    return counts


def grouped_facts(conn: Connection) -> list:
    rows_by_group = defaultdict(list)
    for group, label, value in conn.execute("SELECT grp, label, value FROM fact ORDER BY id"):
        rows_by_group[group].append({"label": label, "value": value})
    return [
        {"key": group, "title": title, "rows": rows_by_group[group]}
        for group, title in GROUPS.items()
    ]
