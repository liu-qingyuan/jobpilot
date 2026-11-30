"""一次 JobsDB 投递。调用方提供写连接，并在整个调用期间持有运行锁。"""

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID

from . import ledger
from .jobsdb_url import platform_job_id as parse_job_id


def _unique_fields(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("答案含重复字段")
        obj[key] = value
    return obj


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)


def validate_answers(obj):
    if not isinstance(obj, dict):
        raise ValueError("答案必须是 JSON 对象")
    for question, value in obj.items():
        labels = value if isinstance(value, list) else [value]
        if (not question.strip() or not labels
                or not all(isinstance(label, str) and label.strip() for label in labels)
                or len(set(labels)) != len(labels)):
            raise ValueError("问题名或答案选值无效")
    return obj


def _valid_document_id(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value.lower()
    except ValueError:
        return False


def configured_document(config):
    if not isinstance(config, dict):
        raise ValueError("delivery.json 需要 JSON 对象")
    if "document" not in config:
        return None
    value = config["document"]
    if not _valid_document_id(value):
        raise ValueError("document 需要平台文档 UUID")
    return value


def read_resume(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("简历必须是常规文件")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


class RunLocked(Exception):
    pass


@contextmanager
def run_lock(data_dir):
    with (Path(data_dir) / "run.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RunLocked("已有进程在投递") from exc
        yield


@dataclass(frozen=True)
class Facts:
    url: str
    jd: str
    questions: dict  # 问题名 -> 本岗可选标签
    selected_answers: dict
    options: list  # document-select 的 name / value
    login_wall: bool = False
    captcha: bool = False
    already_applied: bool = False
    question_schema: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Review:
    filename_count: int
    selected: str
    source: str
    other_filenames: tuple[str, ...] = ()


class DeliverySource(Protocol):
    """observe 返回同岗事实。allow_submit 控制是否进入申请占位。"""

    allow_submit: bool

    def observe(self) -> Facts:
        ...

    def upload(self, filename, content):
        raise NotImplementedError

    def select_document(self, value) -> str:
        """返回页面实际选中值。"""
        raise NotImplementedError

    def answer(self, answers):
        raise NotImplementedError

    def review(self, filename) -> Review:
        """核对复核页文件名，并标明确认值来自哪一页。"""
        raise NotImplementedError

    def submit(self):
        raise NotImplementedError

    def success_page(self) -> tuple[str, str]:
        raise NotImplementedError


def _new_document(before, after, filename):
    known = {option["value"] for option in before}
    added = [option for option in after if option["value"] not in known]
    if not added:
        return None, "没有新增选项"
    if len(added) != 1:
        return None, "新增选项不唯一"
    name, value = added[0]["name"], added[0]["value"]
    if not isinstance(value, str) or not value.strip() or value.strip() == filename:
        return None, "缺少平台文档编号"
    if name != filename:
        return None, "新增文件名不匹配"
    return value, ""


def _library_document(options, filename, value):
    if not _valid_document_id(value) or value == filename:
        return None, "文档编号需要独立的平台 UUID"
    matches = [opt["name"] for opt in options if opt["value"] == value]
    if matches != [filename]:
        return None, "选文档页缺少与指定编号和文件名一致的唯一选项"
    return value, ""


def _review_matches(count, confirmed, expected, other_filenames):
    return count == 1 and confirmed == expected and not other_filenames


def judge_upload(before_options, after_options, expected_filename, selected_value,
                 review_filename_occurrences, review_selected_value, other_filenames=(), *, existing_document=None):
    if existing_document is None:
        value, reason = _new_document(before_options, after_options, expected_filename)
    else:
        value, reason = _library_document(before_options, expected_filename, existing_document)
    if reason:
        return None, reason
    if value != selected_value:
        return None, "未选中新上传的文档" if existing_document is None else "未选中指定的已有文档"
    if not _review_matches(review_filename_occurrences, review_selected_value, value, other_filenames):
        return None, "复核页文件不匹配"
    evidence = {"platform_ref": value, "filename": expected_filename}
    if existing_document is not None:
        evidence["source"] = "platform_library"
    return evidence, ""


_SUCCESS = re.compile(r"(?:Your application has been (?:submitted|sent)(?: to [^\r\n]+)?"
                      r"|Application (?:submitted|sent)|Successfully submitted)[.!]?", re.I)


def job_id(url):
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        return None
    return parse_job_id(url)


def judge_submit(page_url, expected_job_id, visible_text):
    if not expected_job_id or job_id(page_url) != expected_job_id:
        return None, "成功页不属于该岗位"
    if not any(_SUCCESS.fullmatch(line.strip()) for line in visible_text.splitlines()):
        return None, "没有成功文案行"
    return {"platform_ref": "https://hk.jobsdb.com" + urlsplit(page_url).path}, ""


def _material(resume, jd, answers):
    parts = {"resume_sha256": hashlib.sha256(resume).hexdigest(),
             "jd_sha256": hashlib.sha256(jd.strip().encode()).hexdigest(), "answers": answers}
    encoded = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


class _Stopped(Exception):
    pass


class DeliveryStopped(Exception):
    pass


def _check_page(facts, expected):
    if job_id(facts.url) != expected:
        raise _Stopped("页面不属于该岗位")
    if facts.login_wall or facts.captcha or facts.already_applied:
        raise _Stopped("观察到登录墙、验证码或岗位已申请")
    if not facts.jd.strip():
        raise _Stopped("未取得 JD 文本")


def run_delivery(conn, *, platform, platform_job_id, resume_bytes, answers, source: DeliverySource,
                 filename, now=None, existing_document=None):
    """显式指定 existing_document 时选用平台 UUID。两种路径都用当前简历字节计算材料指纹。"""
    key = dict(platform=platform, platform_job_id=platform_job_id)

    def snapshot():
        return ledger.status(conn, **key, include_claims=True)

    def result(status, reason=""):
        state = snapshot()
        return dict(status=status, reason=reason, claims=state["claims"], evidence=state["evidence"])

    def content():
        return resume_bytes() if callable(resume_bytes) else bytes(resume_bytes)

    def observe():
        facts = source.observe()
        _check_page(facts, platform_job_id)
        return facts

    try:
        if platform != "jobsdb":
            raise _Stopped("JobsDB 来源与授权平台不符")
        state = snapshot()
        if "apply" in state["evidence"]:
            return result("SKIPPED", "已提交")
        if set(state["claims"]) - state["evidence"].keys():
            return result("UNKNOWN", "已有未取证占位")
        first = observe()
        original_questions = deepcopy(first.questions)
        original_schema = deepcopy(first.question_schema)

        def same_questions(facts):
            return facts.questions == original_questions and facts.question_schema == original_schema

        planned = {}
        for name, choices in first.questions.items():
            value = answers.get(name)
            labels = value if isinstance(value, list) else [value]
            if not labels or any(label not in choices for label in labels):
                return dict(result("STOPPED", "缺少可用的问卷选值"),
                            questions=first.question_schema or first.questions)
            if first.question_schema.get(name, {}).get("type") == "checkbox" and isinstance(value, list):
                value = [label for label in choices if label in value]
            planned[name] = value
        if first.selected_answers != planned:
            source.answer(planned)
            first = observe()
        if first.selected_answers != planned or not same_questions(first):
            raise _Stopped("问卷选值不匹配")
        original = content()
        original_jd = first.jd.strip()
        original_answers = deepcopy(planned)
        fingerprint = _material(original, original_jd, original_answers)

        def claim_and_verify(step):
            ledger.claim_step(conn, **key, step=step, material_sha256=fingerprint, now=now)
            current = observe()
            data = content()
            if _material(data, current.jd, current.selected_answers) != snapshot()["material_sha256"]:
                changes = []
                if data != original:
                    changes.append("简历字节")
                if current.jd.strip() != original_jd:
                    changes.append("JD 文本")
                if current.selected_answers != original_answers:
                    changes.append("问卷选值")
                raise _Stopped("材料变化：" + "、".join(changes))
            if not same_questions(current):
                raise _Stopped("问卷选值已变化")
            return current, data

        def verify_existing_review(upload):
            review = source.review(upload.get("filename", filename))
            if not _review_matches(review.filename_count, review.selected, upload["platform_ref"],
                                   review.other_filenames):
                raise _Stopped("复核页文件不匹配")

        details = {}
        upload = state["evidence"].get("upload")
        if existing_document is not None:
            _, reason = _library_document(first.options, filename, existing_document)
            if reason:
                raise _Stopped(reason)
            if upload is None and ledger.has_evidence_ref(conn, platform, existing_document):
                raise _Stopped("该文档编号已有其他占位取证")
        if upload is None:
            current, data = claim_and_verify("upload")
            before = [dict(option) for option in current.options]
            if existing_document is None:
                source.upload(filename, data)
                after_facts = observe()
                if not same_questions(after_facts) or after_facts.selected_answers != planned:
                    return dict(result("UNKNOWN", "上传后问卷或选值已变化"),
                                questions=after_facts.question_schema or after_facts.questions)
                after = after_facts.options
                value, _ = _new_document(before, after, filename)
            else:
                after = before
                value, _ = _library_document(before, filename, existing_document)
            selected = source.select_document(value) if value else None
            review = source.review(filename) if value and selected == value else None
            count = review.filename_count if review else None
            confirmed = review.selected if review else None
            other_filenames = review.other_filenames if review else ()
            upload, reason = judge_upload(before, after, filename, selected, count, confirmed, other_filenames,
                                          existing_document=existing_document)
            details["review"] = dict(selected=selected, filename_count=count,
                                     review_selected=confirmed, review_source=review.source if review else None,
                                     other_filenames=other_filenames, judge_upload=upload, reason=reason)
            document_key = "new_document" if existing_document is None else "existing_document"
            details["review"][document_key] = value if existing_document is None else existing_document
            if reason:
                return dict(result("UNKNOWN", reason), **details)
            ledger.record_evidence(conn, **key, step="upload", evidence=upload, now=now)
        else:
            if existing_document is not None and (existing_document != upload["platform_ref"]
                                                  or filename != upload.get("filename")):
                raise _Stopped("指定文档与原上传证据不符")
            if fingerprint != state["material_sha256"]:
                raise _Stopped("材料与原尝试指纹不符")
            selected = source.select_document(upload["platform_ref"])
            if selected != upload["platform_ref"]:
                raise _Stopped("未选中已取证文档")

            if not source.allow_submit:
                verify_existing_review(upload)

        if not source.allow_submit:
            return dict(result("STOPPED", "已到复核页，等待提交批准"), **details)

        claim_and_verify("apply")
        verify_existing_review(upload)
        source.submit()
        url, text = source.success_page()
        evidence, reason = judge_submit(url, platform_job_id, text)
        details["submit"] = dict(url=url, judge_submit=evidence, reason=reason)
        if reason:
            return dict(result("UNKNOWN", reason), **details)
        ledger.record_evidence(conn, **key, step="apply", evidence=evidence, now=now)
        return dict(result("SUBMITTED"), **details)
    except ledger.AlreadyClaimed as exc:
        return result("UNKNOWN", str(exc))
    except (_Stopped, ledger.MaterialMismatch, ledger.AuthorizationUnavailable,
            ledger.MissingUploadEvidence) as exc:
        return result("STOPPED", str(exc))
    except Exception as exc:
        # The ledger remains authoritative even if observation fails after a click.
        state = snapshot()
        pending = set(state["claims"]) - state["evidence"].keys()
        status = "STOPPED" if isinstance(exc, DeliveryStopped) else "ERROR"
        return result("UNKNOWN" if pending else status, str(exc))
