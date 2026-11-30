"""合成平台；每次不可逆动作追加到数据目录，供另一个进程核对。"""

import json
import os
import sys
from contextlib import closing
from pathlib import Path

from jobpilot import ledger, storage
from jobpilot.jobsdb_apply import Facts, Review, run_delivery, run_lock

JOB = "12345678"
URL = "https://hk.jobsdb.com/job/" + JOB
FILE = "sample.pdf"
KEY = dict(platform="jobsdb", platform_job_id=JOB)
ANSWERS = {"测试问题": "甲"}


class Source:
    allow_submit = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass
    def __init__(self, directory, window=""):
        self.directory = directory
        self.window = window
        self.reads = 0
        self.selected_answers = {}
        self.selected = ""

    def actions(self):
        path = self.directory / "actions"
        return path.read_text().splitlines() if path.exists() else []

    def reconcile(self, filename, platform_ref):
        return dict(applied="apply" in self.actions(), material="upload" in self.actions(), url=URL)

    def observe(self):
        self.reads += 1
        if self.window == "before-click" and self.reads == 3:
            os._exit(81)
        options = [{"name": FILE, "value": "doc1"}] if "upload" in self.actions() else []
        return Facts(URL, "合成 JD", {"测试问题": ["甲", "乙"]}, self.selected_answers, options)

    def answer(self, answers):
        self.selected_answers = dict(answers)

    def action(self, name):
        with (self.directory / "actions").open("a") as stream:
            print(name, file=stream)

    def upload(self, filename, content):
        assert filename == FILE and content == b"sample"
        self.action("upload")
        if self.window == "after-click":
            os._exit(82)

    def select_document(self, value):
        self.selected = value
        return value

    def review(self, filename):
        return Review(int(filename == FILE), self.selected, "review_radio")

    def submit(self):
        self.action("apply")

    def success_page(self):
        return URL + "/apply", "Application submitted"


def deliver(db, source, **kwargs):
    return run_delivery(db, **KEY, resume_bytes=kwargs.pop("resume_bytes", b"sample"),
                        filename=FILE, answers=ANSWERS, source=source, **kwargs)


def main():
    directory = Path(sys.argv[1])
    window = sys.argv[2]
    path = storage.initialize(directory)
    with run_lock(directory), closing(ledger.connect_writer(path)) as db:
        if window == "hold":
            print("locked", flush=True)
            sys.stdin.readline()
            return
        result = deliver(db, Source(directory, window))
        if window == "after-evidence" and result["status"] == "SUBMITTED":
            os._exit(83)
        print(json.dumps(result))
        sys.exit(0 if result["status"] in ("SUBMITTED", "SKIPPED") else 1)


if __name__ == "__main__":
    main()
