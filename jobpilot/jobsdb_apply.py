"""一次 JobsDB 投递。调用方提供写连接，并在整个调用期间持有运行锁。"""

import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import sys
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from patchright.sync_api import TimeoutError as PatchrightTimeout
from playwright.sync_api import TimeoutError as BrowserTimeout

from .jobsdb_documents import RESUME_URL, parse_documents
from .jobsdb_live import Page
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

    def reconcile(self, filename, platform_ref) -> dict:
        """Read application and document records without entering the application flow."""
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


def _public_attempt(row):
    if row:
        return {k: row[k] for k in ("id", "state", "stage", "reason", "detail")}


def delivery_state(conn, *, platform, platform_job_id, now=None):
    """The caller holds run.lock, so a running row from a prior invocation is interrupted."""
    key = dict(platform=platform, platform_job_id=platform_job_id)
    state = ledger.status(conn, **key)
    interrupted = [a for a in state["attempts"] if a["state"] == "running"]
    if not interrupted:
        return state
    confirmed = "apply" in state["evidence"] and not any(a["state"] == "delivered" for a in state["attempts"])
    path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    for row in interrupted:
        if confirmed:
            ledger.finish_attempt(conn, row["id"], state="delivered", detail={"source": "apply_evidence"}, now=now)
            confirmed = False
        else:
            detail = dict(platform_job_id=platform_job_id, stage="reconcile", judge="run_lock", url=None,
                          evidence_path=str(path), expected="进程内终态", observed="上次进程已结束",
                          retry_reconcile=_retry_command(path, platform_job_id, row["id"]))
            ledger.finish_attempt(conn, row["id"], state="failed", stage="reconcile",
                                  reason="对账未完成：上次进程中断", detail=detail, now=now)
    return ledger.status(conn, **key)


def skipped_delivery(state):
    delivered = next((a for a in state["attempts"] if a["state"] == "delivered"), None)
    if delivered or "apply" in state["evidence"]:
        return dict(status="SKIPPED", reason="已提交", claims=state["claims"], evidence=state["evidence"],
                    attempt=_public_attempt(delivered))


def read_platform_records(page, number, filename, platform_ref):
    """Use only detail, account history and library GET navigations on the existing session."""
    def navigate(url):
        response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        if not response:
            raise DeliveryStopped("平台未返回页面")
        def check():
            reason = Page(page.url, page.content(), response.status,
                          challenge=response.headers.get("cf-mitigated") == "challenge").stop_reason()
            if reason or page.url != url:
                raise DeliveryStopped(reason or "平台页面已重定向")
        check()
        return check

    detail_url = f"https://hk.jobsdb.com/job/{number}"
    check = navigate(detail_url)
    page.locator('[data-automation="jobAdDetails"]').wait_for(state="visible")
    account = page.locator('[data-automation="account name"]:visible')
    applied = page.get_by_text(re.compile(r"^You applied on \d+ \w+ \d{4}[.]?$", re.I)).filter(visible=True)
    applied.or_(account).first.wait_for(state="visible")
    check()
    if applied.count():
        return dict(applied=True, url=page.url)

    history = "https://hk.jobsdb.com/my-activity/applied-jobs"
    markers = page.get_by_text(re.compile(r"^Applied on (?:Jobsdb )?\d+ \w+ \d{4}$", re.I)).filter(visible=True)
    empty = page.get_by_text(re.compile(r"^(?:No applied jobs|You haven.t applied for any jobs(?: yet)?)[.!]?$",
                                        re.I)).filter(visible=True)
    url = history
    visited = set()
    while url not in visited and len(visited) < 20:
        visited.add(url)
        for retry in (False, True):
            check = navigate(url)
            # The anonymous shell can arrive before the authenticated records.
            try:
                account.first.wait_for(state="visible", timeout=30000)
                check()
                markers.or_(empty).first.wait_for(state="visible", timeout=30000)
            except (PatchrightTimeout, BrowserTimeout) as exc:
                check()
                if retry:
                    raise DeliveryStopped("申请历史结构未识别") from exc
                continue
            check()
            if account.count() and (markers.count() or empty.count()):
                break
        else:
            raise DeliveryStopped("申请历史结构未识别")
        for marker in markers.all():
            row = marker.locator("xpath=ancestor::*[self::article or self::li or @role='listitem' "
                                 "or contains(@data-automation,'applied-job')][.//a[contains(@href,'/job/')]][1]")
            links = row.locator('a[href*="/job/"]:visible').evaluate_all("(links) => links.map(link => link.href)")
            numbers = {job_id(link) for link in links}
            if len(numbers) != 1 or None in numbers:
                raise DeliveryStopped("申请历史条目无法定位到单一岗位")
            if number in numbers:
                return dict(applied=True, url=page.url)
        if not account.count() or (not markers.count() and not empty.count()):
            raise DeliveryStopped("申请历史结构未识别")
        more = re.compile(r"next|load more|show more", re.I)
        following = page.locator('a[rel="next"]:visible').or_(page.get_by_role("link", name=more))
        if following.count():
            if following.count() != 1:
                raise DeliveryStopped("申请历史下一页不唯一")
            url = following.evaluate("a => a.href")
            if not url.startswith(history + "?"):
                raise DeliveryStopped("无法确认申请历史下一页地址")
        elif page.get_by_role("button", name=more).filter(visible=True).count():
            raise DeliveryStopped("申请历史还有未读取的条目")
        else:
            break
    else:
        raise DeliveryStopped("申请历史分页未读完")

    check = navigate(RESUME_URL)
    page.locator('[data-automation="resume-item-list"]').wait_for(state="attached")
    check()
    documents = parse_documents(page.content())
    if not (platform_ref or filename):
        raise DeliveryStopped("没有可用于匹配简历库的文档编号或文件名")
    found = any(d["id"] == platform_ref or d["name"] == filename for d in documents)
    return dict(applied=False, material=found, url=page.url)


def _retry_command(db_path, number, attempt_id):
    return shlex.join([sys.executable, "-m", "jobpilot.jobsdb_apply_cli", "--data-dir", str(db_path.parent),
                       "--job", number, "--reconcile-only", str(attempt_id)])


def _save_diagnostics(db_path, attempt_id, detail):
    directory = db_path.parent / "evidence" / f"delivery-attempt-{attempt_id}"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        detail["evidence_path"] = str(directory)
        (directory / "result.json").write_text(json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        # The terminal row itself remains available if the auxiliary file cannot be saved.
        detail.update(evidence_path=str(db_path), log_error=str(exc))


def _read_records(source, number, filename, reference):
    reader = getattr(source, "reconcile", None)
    if reader is not None:
        return reader(filename, reference)

    # The existing application adapter imports Facts and Review from this module.
    from .jobsdb_delivery import JobsDBSource

    if not isinstance(source, JobsDBSource):
        raise DeliveryStopped("来源未提供只读对账")
    if not re.fullmatch("[0-9]+", number) or source.number != number:
        raise DeliveryStopped("需要同一 JobsDB 数字岗位编号")
    if source.page is None:
        source._open()
    return read_platform_records(source.page, number, filename, reference)


def _reconcile(source, platform_job_id, filename, existing_document, evidence, judge, last_url,
               trigger, details, db_path, attempt_id):
    reference = evidence.get("upload", {}).get("platform_ref", existing_document)
    detail = dict(platform_job_id=platform_job_id, judge=judge, source="reconcile",
                  filename=filename, platform_ref=reference,
                  url=getattr(getattr(source, "page", None), "url", None) or last_url,
                  evidence_path=str(db_path), expected={"filename": filename, "platform_ref": reference,
                                                       "application_job_id": platform_job_id},
                  observed=dict(trigger=trigger, **details))
    try:
        if "apply" in evidence:
            records = dict(applied=True, source="apply_evidence", platform_ref=evidence["apply"]["platform_ref"])
        else:
            records = _read_records(source, platform_job_id, filename, reference)
        detail["observed"]["platform"] = records
        if records["applied"]:
            outcome, stage, reason = "delivered", None, None
        elif records["material"] or "upload" in evidence:
            outcome, stage, reason = "failed", "submit", "材料已交接、申请未提交"
            detail["retry"] = "可安全重试：再次执行会开新 attempt"
        else:
            outcome, stage, reason = "failed", "materials", "材料未在平台留下记录"
    except (Exception, KeyboardInterrupt) as read_error:
        outcome, stage, reason = "failed", "reconcile", f"对账未完成：{str(read_error) or type(read_error).__name__}"
        detail["observed"]["reconcile_error"] = str(read_error)
        detail["observed"]["reconcile_url"] = getattr(getattr(source, "page", None), "url", None)
        detail["retry_reconcile"] = _retry_command(db_path, platform_job_id, attempt_id)
    detail["stage"] = stage
    return outcome, stage, reason, detail


def run_delivery(conn, *, platform, platform_job_id, resume_bytes, answers, source: DeliverySource,
                 filename, now=None, existing_document=None, reconcile_attempt=None, input_error=None):
    key = dict(platform=platform, platform_job_id=platform_job_id)

    def snapshot():
        return ledger.status(conn, **key, include_claims=True)

    if platform != "jobsdb":
        return dict(status="STOPPED", reason="JobsDB 来源与授权平台不符", attempt=None, claims=[], evidence={})
    state = delivery_state(conn, **key, now=now)
    if skipped := skipped_delivery(state):
        return skipped
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])

    def content():
        return resume_bytes() if callable(resume_bytes) else bytes(resume_bytes)

    # The full JD and the selected questionnaire values become available only after observation.
    try:
        original = content()
        fingerprint = _material(original, "", answers)
    except (Exception, KeyboardInterrupt) as exc:
        input_error = exc
        fingerprint = hashlib.sha256(filename.encode()).hexdigest()
    if reconcile_attempt is not None:
        fingerprint = reconcile_attempt["material_sha256"]
    attempt_id = ledger.open_attempt(conn, **key, material_sha256=fingerprint, now=now)
    if attempt_id is None:
        return skipped_delivery(snapshot())

    last_url = None
    judge = "judge_upload"
    details = {"reconcile_attempt_id": reconcile_attempt["id"]} if reconcile_attempt is not None else {}

    def observe():
        nonlocal last_url
        facts = source.observe()
        last_url = facts.url
        _check_page(facts, platform_job_id)
        return facts

    try:
        if input_error is not None:
            raise input_error
        if reconcile_attempt is not None or state["needs_verification"]:
            raise _Stopped("仅对账" if reconcile_attempt is not None else "已有未取证占位")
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
                details["questions"] = first.question_schema or first.questions
                raise _Stopped("缺少可用的问卷选值")
            if first.question_schema.get(name, {}).get("type") == "checkbox" and isinstance(value, list):
                value = [label for label in choices if label in value]
            planned[name] = value
        if first.selected_answers != planned:
            source.answer(planned)
            first = observe()
        if first.selected_answers != planned or not same_questions(first):
            raise _Stopped("问卷选值不匹配")
        original_jd = first.jd.strip()
        original_answers = deepcopy(planned)
        fingerprint = _material(original, original_jd, original_answers)

        conn.execute("UPDATE delivery_attempt SET material_sha256=? WHERE id=? AND state='running'",
                     (fingerprint, attempt_id))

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
                    details["questions"] = after_facts.question_schema or after_facts.questions
                    raise _Stopped("上传后问卷或选值已变化")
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
                raise _Stopped(reason)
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

        judge = "judge_submit"
        if not source.allow_submit:
            raise _Stopped("已到复核页，等待提交批准")

        claim_and_verify("apply")
        verify_existing_review(upload)
        source.submit()
        details["submit_clicked"] = True
        url, text = source.success_page()
        last_url = url
        evidence, reason = judge_submit(url, platform_job_id, text)
        details["submit"] = dict(url=url, judge_submit=evidence, reason=reason)
        if reason:
            details["submit"]["visible_text"] = text[:2000]
            raise _Stopped(reason)
        ledger.record_evidence(conn, **key, step="apply", evidence=evidence, now=now)

    except (Exception, KeyboardInterrupt) as exc:
        trigger = str(exc) or type(exc).__name__
        outcome, stage, reason, detail = _reconcile(
            source, platform_job_id, filename, existing_document, snapshot()["evidence"],
            judge, last_url, trigger, details, db_path, attempt_id,
        )
        _save_diagnostics(db_path, attempt_id, detail)
        ledger.finish_attempt(conn, attempt_id, state=outcome, stage=stage, reason=reason, detail=detail, now=now)
        if outcome == "delivered":
            status, trigger = "SUBMITTED", ""
        elif stage == "reconcile":
            status, trigger = "UNKNOWN", reason
        else:
            status = "STOPPED"
    else:
        detail = dict(source="judge_submit", filename=filename, **details)
        _save_diagnostics(db_path, attempt_id, detail)
        ledger.finish_attempt(conn, attempt_id, state="delivered", detail=detail, now=now)
        status, trigger = "SUBMITTED", ""
    final = snapshot()
    attempt = next(a for a in final["attempts"] if a["id"] == attempt_id)
    return dict(status=status, reason=trigger, attempt=_public_attempt(attempt),
                claims=final["claims"], evidence=final["evidence"], **details)
