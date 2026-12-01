"""合成平台；每次不可逆动作追加到数据目录，供另一个进程核对。"""

import json
import os
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from jobpilot import jobsdb_apply, jobsdb_live, ledger, storage
from jobpilot.ai_provider import AIConfig
from jobpilot.jobsdb_apply import Facts, Review, run_delivery, run_lock

JOB = "12345678"
URL = "https://hk.jobsdb.com/job/" + JOB
FILE = "sample.pdf"
KEY = dict(platform="jobsdb", platform_job_id=JOB)
ANSWERS = {"测试问题": "甲"}
APPLY_CLAIM_STOP = "测试停在申请占位前"


def authorize_delivery(db):
    for action in ("upload", "apply"):
        ledger.set_authorization(db, platform="jobsdb", action=action, max_outbound=1, expires_at=4102444800)


@contextmanager
def stop_before_apply_claim():
    claim_step = ledger.claim_step

    def claim_upload_only(conn, *, step, **kwargs):
        if step == "apply":
            raise jobsdb_apply.DeliveryStopped(APPLY_CLAIM_STOP)
        return claim_step(conn, step=step, **kwargs)

    with patch.object(ledger, "claim_step", claim_upload_only):
        yield


def write_ai_config(directory, *, threshold=70):
    (directory / "ai.json").write_text(json.dumps(dict(provider="codex", model="test-model", threshold=threshold)))


def save_gate_job(db, *, number=JOB, jd="合成 JD"):
    url = f"https://hk.jobsdb.com/job/{number}"
    jobsdb_live.save_job(db, jobsdb_live.Job(number, url, "测试岗位", "测试公司", "香港", jd))


def fake_codex(monkeypatch, *, provider=None):
    def load(directory, *, default_threshold=None):
        fake = provider if provider is not None else FakeAI()
        fake.config = AIConfig.load(directory, default_threshold=default_threshold)
        return fake

    monkeypatch.setattr(jobsdb_apply, "CodexProvider", load)


class FakeAI:
    def __init__(self, **fields):
        self.response = json.dumps(dict(
            dict(score=85, constraints=[], gaps=[], evidence=[], advice=[], escalation=None), **fields,
        ), ensure_ascii=False)
        self.messages = []

    def complete(self, messages):
        self.messages.append(messages)
        return self.response


class Source:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass
    def __init__(self, directory, window=""):
        self.directory = directory
        self.window = window
        self.job_reads = 0
        self.reads = 0
        self.reconciles = 0
        self.selected_answers = {}
        self.selected = ""

    def actions(self):
        path = self.directory / "actions"
        return path.read_text().splitlines() if path.exists() else []

    def read_job(self):
        self.job_reads += 1
        return jobsdb_live.Job(JOB, URL, "测试岗位", "测试公司", "香港", "合成 JD")

    def reconcile(self, filename, platform_ref):
        self.reconciles += 1
        return dict(applied="apply" in self.actions(), material="upload" in self.actions(), url=URL)

    def observe(self):
        self.reads += 1
        if self.window == "before-click" and self.reads == 3:
            os._exit(81)
        options = [{"name": FILE, "value": "doc1"}] if "upload" in self.actions() else []
        choices = ["甲", "乙"]
        return Facts(URL, "合成 JD", {"测试问题": choices}, self.selected_answers, options,
                     question_schema={"测试问题": dict(label="测试问题", type="radio", options=choices)})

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
    kwargs.setdefault("ai_provider", FakeAI())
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
        write_ai_config(directory)
        result = deliver(db, Source(directory, window))
        if window == "after-evidence" and result["status"] == "SUBMITTED":
            os._exit(83)
        print(json.dumps(result))
        sys.exit(0 if result["status"] in ("SUBMITTED", "SKIPPED") else 1)


if __name__ == "__main__":
    main()
