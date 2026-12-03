"""一次 JobsDB 投递。调用方提供写连接，并在整个调用期间持有运行锁。"""

import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import sys
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import sleep, time
from typing import Protocol
from urllib.parse import urlsplit

from patchright.sync_api import Error as PatchrightError, TimeoutError as PatchrightTimeout
from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from .jobsdb_documents import RESUME_URL, parse_documents
from .jobsdb_live import CHALLENGE, Job, Page, save_job
from uuid import UUID

from . import job_answer, job_gate, ledger
from .ai_provider import AIConfig, CodexProvider, CompletionProvider
from .delivery_errors import DeliveryStopped, ExternalATS, FileChooserTimedOut, ResumeLibraryFull, external_ats_host
from .facts import grouped_facts
from .jobsdb_url import platform_job_id as parse_job_id
from .resume_text import extract_resume_text


_DEFAULT_GATE_THRESHOLD = 70
_NO_CLAIM_TO_RECONCILE = "未取得任何动作权，无法据平台状态对账"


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
    """observe 返回同岗事实。"""

    def read_job(self) -> Job:
        """Read the vacancy details without entering the application flow."""
        ...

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


def _library_document(options, filename, value, *, recorded_document=False):
    if recorded_document:
        if not isinstance(value, str) or not value.strip() or value.strip() == filename:
            return None, "缺少平台文档编号"
    elif not _valid_document_id(value) or value == filename:
        return None, "文档编号需要独立的平台 UUID"
    matches = [opt["name"] for opt in options if opt["value"] == value]
    if matches != [filename]:
        return None, "选文档页缺少与指定编号和文件名一致的唯一选项"
    return value, ""


def _review_matches(count, confirmed, expected, other_filenames):
    return count == 1 and confirmed == expected and not other_filenames


def judge_upload(before_options, after_options, expected_filename, selected_value,
                 review_filename_occurrences, review_selected_value, other_filenames=(), *, existing_document=None,
                 recorded_document=False):
    if existing_document is None:
        value, reason = _new_document(before_options, after_options, expected_filename)
    else:
        value, reason = _library_document(before_options, expected_filename, existing_document,
                                          recorded_document=recorded_document)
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


SUBMIT_SUCCESS_LINE = re.compile(r"^(?:Your application has been (?:submitted|sent)(?: to [^\r\n]+)?"
                                 r"|Application (?:submitted|sent)|Successfully submitted)[.!]?$", re.I)


def job_id(url):
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        return None
    return parse_job_id(url)


def judge_submit(page_url, expected_job_id, visible_text):
    if not expected_job_id or job_id(page_url) != expected_job_id:
        return None, "成功页不属于该岗位"
    if not any(SUBMIT_SUCCESS_LINE.fullmatch(line.strip()) for line in visible_text.splitlines()):
        return None, "没有成功文案行"
    return {"platform_ref": "https://hk.jobsdb.com" + urlsplit(page_url).path}, ""


def _material(resume, jd, answers):
    parts = {"resume_sha256": hashlib.sha256(resume).hexdigest(),
             "jd_sha256": hashlib.sha256(jd.strip().encode()).hexdigest(), "answers": answers}
    encoded = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


class _Stopped(Exception):
    pass


class _PreClaimStopped(Exception):
    def __init__(self, reason, *, log_error=None, questions=None):
        super().__init__(reason)
        self.log_error = log_error
        self.questions = questions


def _external_ats_detail(exc):
    if not isinstance(exc, DeliveryStopped):
        return {}
    host = exc.host if isinstance(exc, ExternalATS) else external_ats_host(str(exc))
    if not host:
        return {}
    diagnosis = {"host": host}
    if isinstance(exc, ExternalATS) and exc.url:
        diagnosis["url"] = exc.url
    return {"external_ats": diagnosis}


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


def _attempt_claims(conn, state, attempt):
    detail = attempt["detail"] or {}
    claims = set(state["claims"])
    if "claims_at_start" in detail or "reconcile_claims" in detail:
        acquired = claims.difference(detail.get("claims_at_start", claims))
        return acquired | claims.intersection(detail.get("reconcile_claims", ()))

    # Older rows have only the job's material fingerprint and second-resolution timestamps.
    if (not claims or detail.get("source") in ("job_gate", "job_answer")
            or attempt["material_sha256"] != state["material_sha256"]):
        return set()

    def covers(row, claimed_at):
        return row["started_at"] <= claimed_at and (row["finished_at"] is None or claimed_at <= row["finished_at"])

    claimed_steps = set()
    for row in conn.execute("""
        SELECT step, claimed_at FROM claim WHERE platform = ? AND platform_job_id = ?
    """, (attempt["platform"], attempt["platform_job_id"])):
        claimed_at = row["claimed_at"]
        if covers(attempt, claimed_at) and not any(
            other["id"] != attempt["id"] and other["material_sha256"] == attempt["material_sha256"]
            and covers(other, claimed_at) for other in state["attempts"]
        ):
            claimed_steps.add(row["step"])
    return claimed_steps


def has_pending_upload(state):
    return "upload" in state["claims"] and "upload" not in state["evidence"]


def _upload_repair(conn, key, state, filename, configured_ref):
    if state["claims"] != ["upload"]:
        return None
    reconciled = next((attempt for attempt in state["attempts"]
                       if (attempt["detail"] or {}).get("source") == "reconcile"
                       and "upload" in attempt["detail"].get("reconcile_claims", ())), None)
    if reconciled is None or reconciled["state"] != "failed" or reconciled["stage"] not in ("materials", "submit"):
        return None
    reconciliation = reconciled["detail"]
    records = (reconciliation.get("observed") or {}).get("platform") or {}
    if records.get("applied") is not False:
        return None

    claimed_at = conn.execute("""
        SELECT claimed_at FROM claim WHERE platform = :platform AND platform_job_id = :platform_job_id
        AND step = 'upload' AND evidence_json IS NULL
    """, key).fetchone()["claimed_at"]
    owners = []
    for attempt in state["attempts"]:
        if (attempt["id"] > reconciled["id"] or attempt["finished_at"] is None
                or attempt["material_sha256"] != state["material_sha256"]
                or not attempt["started_at"] <= claimed_at <= attempt["finished_at"]):
            continue
        detail = attempt["detail"] or {}
        observed = detail.get("observed")
        if "acquired_claims" in detail:
            owns_upload = "upload" in detail["acquired_claims"]
        elif detail.get("source") == "migration_v9":
            owns_upload = True
        elif detail.get("judge") == "run_lock":
            owns_upload = "upload" in detail.get("reconcile_claims", ())
        else:
            # Older terminal details include both acquired claims and claims used only for reconciliation.
            owns_upload = (detail.get("source") == "reconcile" and "upload" in detail.get("reconcile_claims", ())
                           and isinstance(observed, dict) and "reconcile_attempt_id" not in observed
                           and observed.get("trigger") != "已有未取证占位")
        if owns_upload:
            owners.append(attempt)
    if len(owners) != 1:
        return None

    original = owners[0]["detail"]
    document = configured_ref
    if document is None and original.get("filename") == filename:
        review = original.get("observed", {}).get("review", {})
        document = review.get("new_document") or review.get("existing_document") or original.get("platform_ref")
    if document is None and reconciliation.get("filename") == filename:
        document = reconciliation.get("platform_ref")
    return dict(message="补证路径", claim_attempt_id=owners[0]["id"],
                reconcile_attempt_id=reconciled["id"], platform_ref=document)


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
        claims = _attempt_claims(conn, state, row)
        running_detail = row["detail"] or {}
        if "override" in running_detail:
            detail = {"override": running_detail["override"], "gate": running_detail["gate"]}
        elif running_detail.get("score_only"):
            detail = dict(source="job_gate", score_only=True, gate=_load_gate(path.parent, row["id"]) or {})
        else:
            gate = _load_gate_summary(path.parent, row["id"])
            detail = {"gate": gate} if gate is not None else {}
        if "claims_at_start" in running_detail:
            detail["acquired_claims"] = sorted(claims.difference(running_detail["claims_at_start"]))
        if "upload_repair" in running_detail:
            detail["upload_repair"] = running_detail["upload_repair"]
        detail["reconcile_claims"] = sorted(claims)
        if confirmed and "apply" in claims:
            detail["source"] = "apply_evidence"
            ledger.finish_attempt(conn, row["id"], state="delivered", detail=detail, now=now)
            confirmed = False
        else:
            stage = "reconcile" if claims else "materials"
            reason = "对账未完成：上次进程中断" if claims else f"上次进程中断。{_NO_CLAIM_TO_RECONCILE}"
            if detail.get("score_only"):
                reason = "仅评分：上次进程中断"
            detail.update(platform_job_id=platform_job_id, stage=stage, judge="run_lock", url=None,
                          evidence_path=str(path), expected="进程内终态", observed="上次进程已结束")
            if claims:
                detail["retry_reconcile"] = _retry_command(path, platform_job_id, row["id"])
            ledger.finish_attempt(conn, row["id"], state="failed", stage=stage, reason=reason, detail=detail, now=now)
    return ledger.status(conn, **key)


def skipped_delivery(state):
    delivered = next((a for a in state["attempts"] if a["state"] == "delivered"), None)
    if delivered or "apply" in state["evidence"]:
        return dict(status="SKIPPED", reason="已提交", claims=state["claims"], evidence=state["evidence"],
                    attempt=_public_attempt(delivered))


_CONTENT_NAVIGATION_ERROR = re.compile(
    r"unable to retrieve content because the page is navigating|execution context was destroyed|"
    r"cannot find context with specified id|most likely because of a navigation", re.I,
)


def read_page_content(page):
    first_error = None
    for attempt in range(3):
        try:
            return page.content()
        except (BrowserError, PatchrightError) as exc:
            if not _CONTENT_NAVIGATION_ERROR.search(str(exc)):
                raise
            if first_error is None:
                first_error = exc
            if attempt == 2:
                raise DeliveryStopped(str(first_error)) from exc
            sleep(0.1 * (attempt + 1))


def first_screen(page, limit):
    try:
        title, text = page.locator('html').evaluate("""() => {
            const nodes = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
            const range = document.createRange();
            const visible = [];
            for (let node = nodes.nextNode(); node; node = nodes.nextNode()) {
                const text = node.textContent.trim();
                if (!text || !node.parentElement.checkVisibility({
                    opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true
                })) continue;
                range.selectNodeContents(node);
                if (Array.from(range.getClientRects()).some(rect => rect.bottom > 0 &&
                    rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth)) {
                    visible.push(text);
                }
            }
            return [document.title, visible.join(' ')];
        }""", timeout=1000)
        return title or '（空）', ' '.join(text.split())[:limit] or '（空）'
    except (PatchrightError, BrowserError):
        return '（无法读取）', '（无法读取）'


def wait_for_job_details(page, *, applied=None):
    """Allow a slow detail page two visibility waits, then report what loaded."""
    details = page.locator('[data-automation="jobAdDetails"]')
    if applied is not None:
        details = applied.or_(details.filter(visible=True)).first
    try:
        details.wait_for(state="visible", timeout=10000)
        return
    except (PatchrightTimeout, BrowserTimeout):
        pass
    try:
        details.wait_for(state="visible", timeout=15000)
    except (PatchrightTimeout, BrowserTimeout) as exc:
        url = page.url
        title, text = first_screen(page, 200)
        raise DeliveryStopped(f'岗位详情选择器等待超时：URL={url}，页面标题={title}，'
                              f'首屏文本前 200 字={text}\n{exc}') from exc


def read_platform_records(page, number, filename, platform_ref, *, upload_confirmed=False, try_solve=None):
    """Read the same job's records, retrying detail navigation when try_solve handles a challenge."""
    def navigate(url, destination):
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except (PatchrightError, BrowserError, OSError) as exc:
            raise DeliveryStopped(f"{destination}不可达（{url}）：{exc}") from exc
        if not response:
            raise DeliveryStopped(f"{destination}不可达（{url}）：平台未返回页面")

        def check():
            html = read_page_content(page)
            reason = Page(page.url, html, response.status,
                          challenge=response.headers.get("cf-mitigated") == "challenge").stop_reason()
            if reason or page.url != url:
                raise DeliveryStopped(reason or "平台页面已重定向")
            return html

        return check

    def read_detail(check):
        check()
        account = page.locator('[data-automation="account name"]:visible')
        applied = page.get_by_text(re.compile(r"^You applied on \d+ \w+ \d{4}[.]?$", re.I)).filter(visible=True)
        try:
            wait_for_job_details(page, applied=applied)
            applied.or_(account).first.wait_for(state="visible")
        except (DeliveryStopped, PatchrightTimeout, BrowserTimeout):
            check()  # The detail page may have been replaced by a verification page during the wait.
            raise
        check()
        if applied.count():
            return True
        if not account.count():
            raise DeliveryStopped("岗位详情页账户入口未显示")
        return False

    detail_url = f"https://hk.jobsdb.com/job/{number}"
    while True:
        check = navigate(detail_url, "岗位详情页")
        try:
            if read_detail(check):
                return dict(applied=True, url=page.url)
            break
        except (DeliveryStopped, PatchrightError, BrowserError) as exc:
            if str(exc) != CHALLENGE:
                raise DeliveryStopped(f"读取岗位详情页失败（{detail_url}）：{exc}") from exc
            reason = f"岗位详情页安全验证未通过（{detail_url}）"
            if try_solve is not None and urlsplit(page.url).hostname == "hk.jobsdb.com":
                try:
                    if try_solve():
                        continue
                except Exception as solve_error:
                    original = solve_error.__cause__ or solve_error
                    raise DeliveryStopped(f"{reason}：{str(original) or type(original).__name__}") from solve_error
            raise DeliveryStopped(reason) from exc
    if upload_confirmed:
        return dict(applied=False, material=True, url=page.url)

    check = navigate(RESUME_URL, "账户简历库页")
    check()
    page.locator('[data-automation="resume-item-list"]').wait_for(state="attached")
    documents = parse_documents(check())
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


@contextmanager
def _gate_directory(data_dir, attempt_id, *, create=False):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(data_dir, flags)
        stack.callback(os.close, directory)
        for name in ("evidence", str(attempt_id)):
            if create:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=directory)
                except FileExistsError:
                    pass  # The next open verifies it is a real directory.
            directory = os.open(name, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        yield directory


def _save_gate(data_dir, attempt_id, gate):
    content = json.dumps(gate, ensure_ascii=False, indent=2).encode("utf-8")
    with _gate_directory(data_dir, attempt_id, create=True) as directory:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open("gate.json", flags, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)


def _gate_summary(gate):
    return {key: value for key, value in gate.items() if key not in ("gaps", "evidence", "jd_sha256")}


def _load_gate(data_dir, attempt_id):
    try:
        with _gate_directory(data_dir, attempt_id) as directory:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open("gate.json", flags, dir_fd=directory)
            with os.fdopen(fd, encoding="utf-8") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return None
                gate = json.load(stream)
        if isinstance(gate, dict):
            # A partial or invalid auxiliary file must not block ledger recovery.
            json.dumps(gate, ensure_ascii=False, allow_nan=False).encode("utf-8")
            return gate
    except (OSError, ValueError, RecursionError):
        return None


def _load_gate_summary(data_dir, attempt_id):
    gate = _load_gate(data_dir, attempt_id)
    return _gate_summary(gate) if gate is not None else None


def latest_scored_review(data_dir, attempts):
    """Return the original attempt ID and review from latest-first delivery history."""
    for attempt in attempts:
        detail = attempt["detail"] or {}
        if "override" in detail:
            continue  # A human override reuses an assessment already in the history.
        summary = detail.get("gate")
        stored = _load_gate(data_dir, attempt["id"]) or {}
        if isinstance(summary, dict) and type(summary.get("score")) in (int, float):
            if stored.get("score") != summary["score"]:
                stored = {}
            return attempt["id"], {**stored, **summary}
        if type(stored.get("score")) in (int, float):
            return attempt["id"], stored


def _override_detail(data_dir, attempts, at):
    review_id, gate = latest_scored_review(data_dir, attempts) or (None, None)
    review = gate or {}
    score, threshold = review.get("score"), review.get("threshold")
    label = "未评分" if score is None else f"评分 {score}/阈值 {threshold if threshold is not None else '未记录'}"
    return dict(gate=gate, override=dict(
        review_attempt_id=review_id, score=score, threshold=threshold, at=at,
        unsatisfied=[item["name"] for item in review.get("constraints", []) if item["status"] == "unsatisfied"],
        message=f"人工放行（{label}）",
    ))


def _read_records(source, number, filename, reference, *, upload_confirmed):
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
    return read_platform_records(source.page, number, filename, reference,
                                 upload_confirmed=upload_confirmed, try_solve=source._try_solve_challenge)


def _reconcile(source, platform_job_id, filename, existing_document, evidence, judge, last_url,
               trigger, details, db_path, attempt_id, claims, *, has_apply_claim):
    reference = evidence.get("upload", {}).get("platform_ref", existing_document)
    detail = dict(platform_job_id=platform_job_id, judge=judge, source="reconcile",
                  filename=filename, platform_ref=reference, reconcile_claims=sorted(claims),
                  url=last_url,
                  evidence_path=str(db_path), expected={"filename": filename, "platform_ref": reference,
                                                       "application_job_id": platform_job_id},
                  observed=dict(trigger=trigger, **details))
    if not claims:
        detail["stage"] = "materials"
        return "failed", "materials", f"{trigger}。{_NO_CLAIM_TO_RECONCILE}", detail
    detail["url"] = getattr(getattr(source, "page", None), "url", None) or last_url
    try:
        if "apply" in evidence:
            records = dict(applied=True, source="apply_evidence", platform_ref=evidence["apply"]["platform_ref"])
        else:
            records = _read_records(source, platform_job_id, filename, reference, upload_confirmed="upload" in evidence)
        detail["observed"]["platform"] = records
        if records["applied"]:
            outcome, stage, reason = "delivered", None, None
        elif (judge == "judge_upload" and "upload" in claims and "upload" not in evidence
              and records["material"] and not has_apply_claim):
            outcome, stage, reason = "failed", "materials", "材料复核未完成：更新资料页后未进入复核页"
            detail["recovery_hint"] = "该岗位有未取证的材料占位，可用补证路径继续"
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


def _job_for_gate(conn, platform_job_id, source):
    row = conn.execute("""
        SELECT v.title, v.company, d.jd
        FROM vacancy_alias a
        JOIN vacancy v ON v.id = a.vacancy_id
        JOIN jobsdb_description d ON d.alias_id = a.id
        WHERE a.channel = 'jobsdb' AND a.platform_job_id = ?
    """, (platform_job_id,)).fetchone()
    if row and row["jd"].strip():
        return dict(title=row["title"], company=row["company"]), row["jd"]
    job = source.read_job()
    if job.number != platform_job_id:
        raise DeliveryStopped("详情不属于该岗位")
    save_job(conn, job)
    return dict(title=job.title, company=job.company), job.jd


def run_delivery(conn, *, platform, platform_job_id, resume_bytes, answers, source: DeliverySource,
                 filename, now=None, existing_document=None, reconcile_attempt=None, input_error=None,
                 ai_provider: CompletionProvider | None = None, manual_override=False, score_only=False,
                 repair_uploads=False):
    """Run a delivery, or record a gate review without entering the application flow."""
    if score_only and (manual_override or reconcile_attempt is not None):
        raise ValueError("仅评分不能用于人工放行或对账")
    if repair_uploads and (score_only or reconcile_attempt is not None):
        raise ValueError("补证路径需要投递模式")
    key = dict(platform=platform, platform_job_id=platform_job_id)

    def snapshot():
        return ledger.status(conn, **key, include_claims=True)

    if platform != "jobsdb":
        return dict(status="STOPPED", reason="JobsDB 来源与授权平台不符", attempt=None, claims=[], evidence={})
    state = delivery_state(conn, **key, now=now)
    if skipped := skipped_delivery(state):
        return skipped
    if repair_uploads and not has_pending_upload(state):
        return dict(status="STOPPED", reason="没有可补证的未取证 upload 占位", attempt=None,
                    claims=state["claims"], evidence=state["evidence"])
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    override_at = int(time()) if manual_override and now is None else now
    override_detail = _override_detail(db_path.parent, state["attempts"], override_at) if manual_override else {}

    def content():
        return resume_bytes() if callable(resume_bytes) else bytes(resume_bytes)

    # The delivery fingerprint is finalized once the live JD and selected answers are verified.
    try:
        original = content()
        fingerprint = _material(original, "", answers)
    except (Exception, KeyboardInterrupt) as exc:
        input_error = exc
        fingerprint = hashlib.sha256(filename.encode()).hexdigest()
    repair = _upload_repair(conn, key, state, filename, existing_document) if repair_uploads else None
    recorded_document = repair is not None and existing_document is None
    if reconcile_attempt is not None:
        fingerprint = reconcile_attempt["material_sha256"]
        previous = next((a for a in state["attempts"] if a["id"] == reconcile_attempt["id"]), None)
        reconcile_claims = _attempt_claims(conn, state, previous) if previous is not None else set()
    else:
        previous = None
        reconcile_claims = (set(state["claims"]) if not score_only and input_error is None
                            and state["needs_verification"] and repair is None else set())
    # Under run.lock, new claim rows since this snapshot belong to the running attempt.
    initial_detail = {
        "claims_at_start": state["claims"], "reconcile_claims": sorted(reconcile_claims),
        **override_detail,
    }
    if score_only:
        initial_detail.update(source="job_gate", score_only=True)
    if repair is not None:
        initial_detail["upload_repair"] = repair
    attempt_id = ledger._open_attempt(conn, **key, material_sha256=fingerprint, now=override_at, detail=initial_detail)
    if attempt_id is None:
        return skipped_delivery(snapshot())

    last_url = None
    judge = "judge_upload"
    details = {"reconcile_attempt_id": reconcile_attempt["id"]} if reconcile_attempt is not None else {}
    gate = {}
    gate_summary = override_detail.get("gate")
    evaluating_gate = False
    resume_text = None

    def observe(read=None):
        nonlocal last_url
        facts = (read or source.observe)()
        last_url = facts.url
        _check_page(facts, platform_job_id)
        return facts

    def form_diagnostics():
        warnings = getattr(source, 'questionnaire_warnings', None)
        profile = getattr(source, 'profile_transition_diagnostics', None)
        detail = {}
        if isinstance(warnings, list) and warnings:
            detail["questionnaire_warnings"] = list(warnings)
        if isinstance(profile, list) and profile:
            detail["profile_transition"] = list(profile)
        return detail

    def check_reviewed_jd(current, reviewed):
        if current.jd.strip() != reviewed.strip():
            raise _PreClaimStopped("门控不可用：受评 JD 与当前 JD 不一致，请更新岗位资料后重试")

    def answer_missing(items):
        nonlocal ai_provider, resume_text
        if ai_provider is None:
            try:
                ai_provider = CodexProvider(db_path.parent, default_threshold=_DEFAULT_GATE_THRESHOLD)
            except Exception as exc:
                raise DeliveryStopped(f"AI 作答不可用：{str(exc) or type(exc).__name__}") from exc
        if resume_text is None:
            # Manual override skips the gate, so only extract if there are missing answers.
            resume_text, _ = extract_resume_text(filename, original)
        return job_answer.answer(job, jd, public_facts, items, resume_text=resume_text, provider=ai_provider)

    try:
        if not score_only:
            if input_error is not None:
                raise input_error
            if reconcile_attempt is not None or (state["needs_verification"] and repair is None):
                raise _Stopped("仅对账" if reconcile_attempt is not None else "已有未取证占位")
            if repair is not None:
                existing_document = repair["platform_ref"]
                if existing_document is None:
                    raise _Stopped("补证缺少平台文档编号")

            upload = state["evidence"].get("upload")
            if upload is None and repair is None:
                ledger.require_authorization(conn, platform=platform, action="upload", now=now)
            ledger.require_authorization(conn, platform=platform, action="apply", now=now)

        if manual_override:
            job, jd = _job_for_gate(conn, platform_job_id, source)
            reviewed_hash = (gate_summary or {}).get("jd_sha256")
            if reviewed_hash is not None and hashlib.sha256(jd.strip().encode()).hexdigest() != reviewed_hash:
                raise _PreClaimStopped("受评 JD 与当前 JD 不一致，请重新评分后再放行")
            public_facts = grouped_facts(conn)
        else:
            evaluating_gate = True
            try:
                if input_error is not None:
                    raise input_error
                resume_text, resume_error = extract_resume_text(filename, original)
                if resume_error is not None:
                    raise ValueError(f"简历正文无法读取，无法核验经历类硬约束（{resume_error}）")
                if ai_provider is None:
                    ai_provider = CodexProvider(db_path.parent, default_threshold=_DEFAULT_GATE_THRESHOLD)
                    config = ai_provider.config
                else:
                    config = AIConfig.load(db_path.parent, default_threshold=_DEFAULT_GATE_THRESHOLD)
                gate["threshold"] = config.threshold
                job, jd = _job_for_gate(conn, platform_job_id, source)
                public_facts = grouped_facts(conn)
                assessment = job_gate.review(job, jd, public_facts, resume_text=resume_text, provider=ai_provider)
                gate.update(asdict(assessment), jd_sha256=hashlib.sha256(jd.strip().encode()).hexdigest())
                if assessment.escalation is not None:
                    gate["escalation_note"] = assessment.escalation
                unmet = [item.name for item in assessment.constraints if item.status == "unsatisfied"]
                if unmet:
                    gate["reason"] = "门控未通过：未满足 " + "、".join(unmet)
                elif assessment.score < config.threshold:
                    gate["reason"] = f"门控未通过：{assessment.score} 分，低于阈值 {config.threshold}"
                else:
                    gate_summary = _gate_summary(gate)
            except Exception as exc:
                gate["reason"] = f"门控不可用：{str(exc) or type(exc).__name__}"
            try:
                _save_gate(db_path.parent, attempt_id, gate)
            except Exception as exc:
                raise _PreClaimStopped("门控不可用：无法保存评审证据", log_error=str(exc)) from exc
            if score_only:
                reason = gate["reason"].removeprefix("门控未通过：") if "reason" in gate else f"通过，{gate['score']} 分"
                raise _PreClaimStopped(reason)
            if "reason" in gate:
                raise _PreClaimStopped(gate["reason"])
            evaluating_gate = False

        first = observe()
        check_reviewed_jd(first, jd)
        original_questions = deepcopy(first.questions)
        original_schema = deepcopy(first.question_schema)

        def same_questions(facts):
            return facts.questions == original_questions and facts.question_schema == original_schema

        from .jobsdb_delivery import QuestionnaireChanged, plan_questionnaire

        refresh_questionnaire = getattr(source, 'refresh_questionnaire', None)

        try:
            planned = plan_questionnaire(first, answers, answer_missing)
            # Even preselected answers must be read from the page after planning.
            if planned:
                source.answer(planned)
                first = observe()
                check_reviewed_jd(first, jd)
            if first.selected_answers != planned or not same_questions(first):
                raise DeliveryStopped("问卷或选值已变化")
            if refresh_questionnaire is not None:
                first = observe(refresh_questionnaire)
                if first.selected_answers != planned or not same_questions(first):
                    raise DeliveryStopped("问卷或选值已变化")
        except ResumeLibraryFull:
            raise
        except QuestionnaireChanged as exc:
            raise _PreClaimStopped(str(exc), questions=original_schema or original_questions) from exc
        except (DeliveryStopped, _Stopped, BrowserError, PatchrightError) as exc:
            reason = ("问卷控件写入或回读失败" if isinstance(exc, (BrowserError, PatchrightError))
                      else str(exc) or "问卷停手")
            raise _PreClaimStopped(reason, questions=original_schema or original_questions) from exc
        original_jd = first.jd.strip()
        original_answers = deepcopy(first.selected_answers)
        fingerprint = _material(original, original_jd, original_answers)

        conn.execute("UPDATE delivery_attempt SET material_sha256=? WHERE id=? AND state='running'",
                     (fingerprint, attempt_id))

        def verify_material():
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

        def claim_and_verify(step):
            ledger.claim_step(conn, **key, step=step, material_sha256=fingerprint, now=now)
            return verify_material()

        def verify_existing_review(upload):
            review = source.review(upload.get("filename", filename))
            if not _review_matches(review.filename_count, review.selected, upload["platform_ref"],
                                   review.other_filenames):
                raise _Stopped("复核页文件不匹配")

        if existing_document is not None:
            _, reason = _library_document(first.options, filename, existing_document,
                                          recorded_document=recorded_document)
            if reason:
                raise _Stopped(reason)
        if upload is None:
            ledger.require_authorization(conn, platform=platform, action="apply", now=now)
            if existing_document is None:
                check_upload_available = getattr(source, "check_upload_available", None)
                if check_upload_available is not None:
                    check_upload_available()
            if repair is not None:
                if fingerprint != state["material_sha256"]:
                    raise _Stopped("材料与原尝试指纹不符")
                current, data = verify_material()
            else:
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
                value, _ = _library_document(before, filename, existing_document,
                                             recorded_document=recorded_document)
            document_key = "new_document" if existing_document is None else "existing_document"
            details["review"] = {document_key: value if existing_document is None else existing_document}
            selected = source.select_document(value) if value else None
            review = source.review(filename) if value and selected == value else None
            count = review.filename_count if review else None
            confirmed = review.selected if review else None
            other_filenames = review.other_filenames if review else ()
            upload, reason = judge_upload(before, after, filename, selected, count, confirmed, other_filenames,
                                          existing_document=existing_document, recorded_document=recorded_document)
            details["review"].update(selected=selected, filename_count=count, review_selected=confirmed,
                                     review_source=review.source if review else None,
                                     other_filenames=other_filenames, judge_upload=upload, reason=reason)
            if reason:
                raise _Stopped(reason)
            if repair is not None:
                verify_material()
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

            if refresh_questionnaire is not None:
                try:
                    verify_existing_review(upload)
                except QuestionnaireChanged as exc:
                    raise _PreClaimStopped(str(exc),
                                           questions=original_schema or original_questions) from exc

        judge = "judge_submit"
        claim_and_verify("apply")
        verify_existing_review(upload)
        source.submit()
        details["submit_clicked"] = True
        url, text = source.success_page()
        last_url = url
        evidence, reason = judge_submit(url, platform_job_id, text)
        details["submit"] = dict(url=url, judge_submit=evidence, reason=reason, visible_text=text[:2000])
        if reason:
            raise _Stopped(reason)
        ledger.record_evidence(conn, **key, step="apply", evidence=evidence, now=now)

    except _PreClaimStopped as exc:
        status, trigger = "STOPPED", str(exc)
        if score_only:
            if "score" in gate and exc.log_error is None:
                status = "SCORED"
            trigger = "仅评分：" + trigger
            detail = dict(source="job_gate", score_only=True, gate=gate)
        elif exc.questions is None:
            if manual_override:
                detail = dict(source="manual_override")
            else:
                gate["reason"] = trigger
                detail = dict(source="job_gate", gate=gate)
        else:
            details["questions"] = exc.questions
            detail = dict(source="job_answer", gate=gate_summary, url=last_url, **details)
            detail.update(_external_ats_detail(exc.__cause__))
        detail.update(form_diagnostics())
        detail.update(override_detail)
        if repair is not None:
            detail["upload_repair"] = repair
        if manual_override:
            detail["evidence_path"] = str(db_path)
        elif exc.log_error is None:
            detail["evidence_path"] = str(db_path.parent / "evidence" / str(attempt_id))
        else:
            detail.update(evidence_path=str(db_path), log_error=exc.log_error)
        ledger.finish_attempt(conn, attempt_id, state="failed", stage="materials", reason=trigger, detail=detail, now=now)
    except (Exception, KeyboardInterrupt) as exc:
        if evaluating_gate and isinstance(exc, KeyboardInterrupt):
            raise
        trigger = str(exc) or type(exc).__name__
        current = snapshot()
        running = next(a for a in current["attempts"] if a["id"] == attempt_id)
        claims = _attempt_claims(conn, current, running)
        outcome, stage, reason, detail = _reconcile(
            source, platform_job_id, filename, existing_document, current["evidence"],
            judge, last_url, trigger, details, db_path, attempt_id, claims,
            has_apply_claim="apply" in current["claims"],
        )
        detail["acquired_claims"] = sorted(set(current["claims"]).difference(initial_detail["claims_at_start"]))
        detail.update(_external_ats_detail(exc))
        if repair is not None:
            detail["upload_repair"] = repair
        if isinstance(exc, ResumeLibraryFull) and not claims:
            reason = trigger
            detail["source"] = "upload"
            detail["url"] = getattr(getattr(source, "page", None), "url", None) or last_url
        if isinstance(exc, FileChooserTimedOut) and outcome == "failed":
            reason = f"{trigger}\n{reason}"
        if isinstance(exc, ledger.AuthorizationUnavailable) and outcome == "failed":
            if claims:
                reason = f"{reason}。{trigger}"
            else:
                detail["source"] = "authorization"
        if not claims and previous is not None:
            detail["observed"].update(reconcile_attempt_reason=previous["reason"],
                                      reconcile_attempt_evidence_path=(previous["detail"] or {}).get("evidence_path"))
        if gate_summary is not None:
            detail["gate"] = gate_summary
        detail.update(form_diagnostics())
        detail.update(override_detail)
        _save_diagnostics(db_path, attempt_id, detail)
        ledger.finish_attempt(conn, attempt_id, state=outcome, stage=stage, reason=reason, detail=detail, now=now)
        if outcome == "delivered":
            status, trigger = "SUBMITTED", ""
        elif stage == "reconcile":
            status = "UNKNOWN"
            trigger = reason
        else:
            status = "STOPPED"
            if reconcile_attempt is not None and not claims:
                trigger = reason
    else:
        detail = dict(source="judge_submit", filename=filename, gate=gate_summary, **details)
        if repair is not None:
            detail["upload_repair"] = repair
        detail.update(form_diagnostics())
        detail.update(override_detail)
        _save_diagnostics(db_path, attempt_id, detail)
        ledger.finish_attempt(conn, attempt_id, state="delivered", detail=detail, now=now)
        status, trigger = "SUBMITTED", ""
    final = snapshot()
    attempt = next(a for a in final["attempts"] if a["id"] == attempt_id)
    return dict(status=status, reason=trigger, attempt=_public_attempt(attempt),
                claims=final["claims"], evidence=final["evidence"], **details)
