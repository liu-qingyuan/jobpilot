import builtins
import os
import sqlite3
from pathlib import Path

import pytest

from jobpilot.jobsdb_apply import judge_submit, judge_upload


@pytest.fixture(autouse=True)
def forbid_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("判定调用了 I/O")
    for owner, name in [(builtins, "open"), (Path, "open"), (os, "open"), (sqlite3, "connect")]:
        monkeypatch.setattr(owner, name, forbidden)


FILE = "sample.pdf"
DOC = {"name": FILE, "value": "doc1"}
URL = "https://hk.jobsdb.com/job/123/apply"


@pytest.mark.parametrize("after,count,review,reason", [
    ([], 1, "doc1", "没有新增选项"),
    ([DOC, dict(DOC, value="doc2")], 1, "doc1", "新增选项不唯一"),
    ([dict(DOC, value=FILE)], 1, FILE, "缺少平台文档编号"),
    ([dict(DOC, value="")], 1, "", "缺少平台文档编号"),
    ([DOC], 2, "doc1", "复核页文件不匹配"),
    ([DOC], 1, "older", "复核页文件不匹配"),
], ids=["none", "two", "filename-as-id", "blank-id", "duplicate-review", "wrong-review"])
def test_upload_unknown(after, count, review, reason):
    assert judge_upload([], after, FILE, "doc1", count, review) == (None, reason)


def test_filename_cannot_be_the_selected_platform_id():
    assert judge_upload([], [dict(DOC, value=FILE)], FILE, FILE, 1, FILE) == (
        None, "缺少平台文档编号")


def test_upload_evidence():
    evidence, reason = judge_upload([], [DOC], FILE, "doc1", 1, "doc1")
    assert evidence["platform_ref"] == "doc1" and not reason


@pytest.mark.parametrize("url,line,reason", [
    (URL, "Application failed", "没有成功文案行"),
    (URL.replace("123", "1234"), "Application submitted", "成功页不属于该岗位"),
    ("/job/123", "Application submitted", "成功页不属于该岗位"),
], ids=["failure-text", "wrong-job", "relative-url"])
def test_submit_unknown(url, line, reason):
    assert judge_submit(url, "123", line) == (None, reason)


def test_submit_evidence():
    assert judge_submit(URL + "?tracking=test#end", "123", "Done\nApplication submitted!")[0] == {
        "platform_ref": URL}
