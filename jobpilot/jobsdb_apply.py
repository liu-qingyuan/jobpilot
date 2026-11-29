"""Replay one approved JobsDB application against the local ledger."""

import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlunsplit

from . import jobsdb_read, ledger
from .approval import _jd_hash


_FIELDS = (
    "schemaVersion", "kind", "attemptId", "aliasId", "jobUrl", "resumeId", "resumeSha256",
    "answers", "answersSha256", "jdSha256", "accountRef", "profileRef", "fixture", "resultPath",
)
_FIXTURE_REF = re.compile(r"apply/[a-zA-Z0-9_-]+")
_FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "jobsdb"
_SHA256 = re.compile(r"[a-fA-F0-9]{64}")
_SUCCESS_TEXT = re.compile(
    r"(?:Your application has been (?:submitted|sent)(?: to [^\r\n]+)?"
    r"|Application (?:submitted|sent)|Successfully submitted)[.!]?", re.I,
)
_LEFT_JOB = "Application left the expected job"
_NOT_READY = "Form not ready or session expired"
_REVIEW_MISMATCH = "Review does not identify the uploaded approved resume"


class ApplyError(ValueError):
    """The task or frozen observations violate the apply contract."""


class _Stopped(ApplyError):
    pass


class _Unconfirmed(ApplyError):
    pass


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ApplyError(f"Duplicate task field: {key}")
        fields[key] = value
    return fields


def _absolute_job_url(url):
    parts = jobsdb_read._parse_url(url)
    if parts and jobsdb_read._jobsdb_origin(parts) and jobsdb_read.platform_job_id(url):
        return parts
    return None


def _valid_answer(value):
    return _nonblank(value) or (
        isinstance(value, list) and bool(value) and all(_nonblank(label) for label in value)
        and len(value) == len(set(value))
    )


def load_task(path):
    """Load the single-apply task and confine its result and marker to the task directory."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ApplyError("Task must be a regular file, not a symbolic link")
    with path.open("rb") as stream:
        data = stream.read(jobsdb_read._MAX_TASK_BYTES + 1)
    if len(data) > jobsdb_read._MAX_TASK_BYTES:
        raise ApplyError("Task file exceeds 2 MiB")
    try:
        task = json.loads(data, object_pairs_hook=_unique_fields)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ApplyError("Task file must contain valid JSON") from error

    if not isinstance(task, dict) or set(task) != set(_FIELDS):
        raise ApplyError(f"Invalid task fields; expected {', '.join(_FIELDS)}")
    if type(task["schemaVersion"]) is not int or task["schemaVersion"] != 1 or task["kind"] != "JOBSDB_SINGLE_APPLY":
        raise ApplyError("Expected schemaVersion 1 and kind JOBSDB_SINGLE_APPLY")
    if not all(_nonblank(task[key]) for key in ("attemptId", "aliasId", "resumeId", "accountRef", "profileRef")):
        raise ApplyError("Attempt, alias, resume, account and profile references must be nonblank")
    if not _absolute_job_url(task["jobUrl"]):
        raise ApplyError("jobUrl must be an HTTPS JobsDB job URL")
    for name in ("resumeSha256", "answersSha256", "jdSha256"):
        if not isinstance(task[name], str) or not _SHA256.fullmatch(task[name]):
            raise ApplyError(f"{name} must be a SHA-256 digest")
    answers = task["answers"]
    if not isinstance(answers, dict) or any(
        not _nonblank(name) or not _valid_answer(answer) for name, answer in answers.items()
    ):
        raise ApplyError("answers must map question names to an exact label or unique exact labels")
    if not isinstance(task["fixture"], str) or not _FIXTURE_REF.fullmatch(task["fixture"]):
        raise ApplyError("fixture must name an apply/<sample> directory")

    value = task["resultPath"]
    if not _nonblank(value) or "\0" in value:
        raise ApplyError("resultPath must name a file in the task directory")
    result = path.parent / value
    result = result.parent.resolve() / result.name
    marker = jobsdb_read._marker_path(result)
    if (result.parent != path.parent.resolve() or path.resolve() in (result, marker)
            or any(output.is_symlink() or (output.exists() and not output.is_file())
                   for output in (result, marker))):
        raise ApplyError("resultPath must name a separate regular file in the task directory")
    task["resultPath"] = str(result)
    return task


class ApplySource:
    """Observations and actions for one form; real platform access is unimplemented."""

    def requirements(self):
        """Observe form context and the questionnaire before any disclosure."""
        raise NotImplementedError

    def form_document_ids(self):
        raise NotImplementedError

    def upload(self, resume_bytes):
        raise NotImplementedError

    def after_upload_document_ids(self):
        """Observe document-select radios with a value, including their accessible names."""
        raise NotImplementedError

    def select_document(self, name, resume_id):
        """Select the exact named radio and report whether it is checked."""
        raise NotImplementedError

    def answer_questions(self, answers):
        """Select exact answers and observe the questions and selections again."""
        raise NotImplementedError

    def review_state(self):
        raise NotImplementedError

    def submit(self):
        raise NotImplementedError

    def success_state(self):
        raise NotImplementedError


class FrozenApplySource(ApplySource):
    """Replay synthetic form, upload, questionnaire, review and success observations."""

    def __init__(self, snapshot):
        self._snapshot = snapshot
        self._uploaded = False
        self._submitted = False

    @classmethod
    def load(cls, fixture):
        if not _FIXTURE_REF.fullmatch(fixture):
            raise ApplyError("fixture must name an apply/<sample> directory")
        path = _FIXTURES / fixture / "snapshot.json"
        if path.resolve() != path:
            raise ApplyError("Apply fixtures must be stored directly under the fixture directory")
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def requirements(self):
        return self._snapshot["form"], self._snapshot["questionnaire"]

    def form_document_ids(self):
        return self._snapshot["form"]["documentIds"]

    def upload(self, resume_bytes):
        self._uploaded = True

    def after_upload_document_ids(self):
        if not self._uploaded:
            raise ApplyError("Upload has not been replayed")
        return self._snapshot["afterUpload"]["documents"]

    def select_document(self, name, resume_id):
        return any(radio["name"] == name and radio["value"] == resume_id and radio["checked"] is True
                   for radio in self.after_upload_document_ids())

    def answer_questions(self, answers):
        return self._snapshot["afterAnswers"]

    def review_state(self):
        return self._snapshot["review"]

    def submit(self):
        self._submitted = True

    def success_state(self):
        if not self._submitted:
            raise ApplyError("Submit has not been replayed")
        return self._snapshot["success"]


def _attempt_bindings(conn, task):
    job_id = jobsdb_read.platform_job_id(task["jobUrl"])
    attempt = conn.execute("""
        SELECT t.frozen_json, a.platform_job_id, r.artifact_ref
        FROM attempt t
        JOIN vacancy_alias a ON a.id = t.alias_id
        JOIN resume r ON r.id = ?
        WHERE t.id = ? AND t.alias_id = ? AND t.channel = 'jobsdb'
    """, (task["resumeId"], task["attemptId"], task["aliasId"])).fetchone()
    expected = dict(channel="jobsdb", platform_job_id=job_id, resume_id=task["resumeId"],
                    resume_sha256=task["resumeSha256"], jd_hash=task["jdSha256"],
                    account_ref=task["accountRef"], profile_ref=task["profileRef"])
    if attempt is None or attempt["platform_job_id"] != job_id:
        raise _Stopped("Task does not match a frozen JobsDB attempt")
    frozen = json.loads(attempt["frozen_json"])
    if any(frozen.get(key) != value for key, value in expected.items()):
        raise _Stopped("Task bindings differ from the frozen attempt")
    return job_id, attempt["artifact_ref"]


def _frozen_resume(conn, artifact_ref, digest):
    if not _nonblank(artifact_ref) or "\0" in artifact_ref:
        raise _Stopped("Frozen resume file is missing")
    path = Path(artifact_ref).expanduser()
    if not path.is_absolute():
        database = conn.execute("PRAGMA database_list").fetchone()["file"]
        path = Path(database).parent / path
    if not path.is_file():
        raise _Stopped("Frozen resume file is missing")
    try:
        contents = path.read_bytes()
    except FileNotFoundError as error:
        raise _Stopped("Frozen resume file is missing") from error
    if hashlib.sha256(contents).hexdigest() != digest.lower():
        raise _Stopped("Frozen resume SHA256 mismatch")
    return path.name, contents


def _same_job(url, job_id):
    return bool(_absolute_job_url(url) and jobsdb_read.platform_job_id(url) == job_id)


def _check_form(form, task, job_id):
    url = form.get("url")
    if jobsdb_read._login_url(url):
        raise _Stopped(_NOT_READY)
    if not _same_job(url, job_id):
        raise _Stopped(_LEFT_JOB)
    if form.get("appliedBadge") is True:
        raise _Stopped("ALREADY_APPLIED")
    if form.get("ready") is not True:
        raise _Stopped(_NOT_READY)
    if not _nonblank(form.get("accountRef")):
        raise _Stopped("CAPABILITY_UNVERIFIED: account identity is not observable")
    if form["accountRef"] != task["accountRef"] or form.get("profileRef") != task["profileRef"]:
        raise _Stopped("Observed account or profile differs from approval")
    jd = form.get("jdText")
    if not isinstance(jd, str) or _jd_hash(jd) != task["jdSha256"].lower():
        raise _Stopped("Live job description differs from approval")


def _approved_answers(answers, questions):
    approved = {}
    for name, question in questions.items():
        if name not in answers:
            raise _Stopped(f"Unconfigured employer question: {name}")
        answer = answers[name]
        if ((isinstance(answer, list) != question["multiple"])
                or any(question["options"].count(label) != 1 for label in _labels(answer))):
            raise _Stopped(f"Unavailable answer: {name}")
        approved[name] = answer
    return approved


def _labels(answer):
    return answer if isinstance(answer, list) else [answer]


def _verify_answers(after, questions, approved):
    if after.get("questions") != questions:
        raise _Stopped("Questionnaire changed after selecting answers")
    selected = after["selectedAnswers"]
    if (selected.keys() != approved.keys() or any(
        not _valid_answer(selected[name]) or sorted(_labels(selected[name])) != sorted(_labels(answer))
        for name, answer in approved.items()
    )):
        raise _Stopped("Live selected answers differ from approval")


def _uploaded_id(source, previous, filename):
    radios = source.after_upload_document_ids()
    new = [radio for radio in radios if radio["value"] not in previous]
    if len(new) != 1:
        raise _Unconfirmed("Ambiguous uploaded resume identity")
    resume_id = new[0]["value"]
    if not _nonblank(resume_id) or resume_id == filename:
        raise _Unconfirmed("Uploaded resume has no independent platform identity")
    if new[0]["name"] != filename or not source.select_document(filename, resume_id):
        raise _Unconfirmed("Resume selection failed")
    return resume_id


def _success_proof(state, job_id):
    url = state.get("url")
    if not _same_job(url, job_id):
        raise _Unconfirmed(_LEFT_JOB)
    text = state.get("bodyText")
    if not isinstance(text, str) or not any(_SUCCESS_TEXT.fullmatch(line.strip()) for line in text.splitlines()):
        raise _Unconfirmed("Application success text was not observed")
    path = jobsdb_read._parse_url(url).path
    ref = urlunsplit(("https", "hk.jobsdb.com", path, "", ""))
    return ref, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _completed_attempt(conn, attempt_id):
    rows = conn.execute("""
        SELECT c.action, c.id, r.kind, r.platform_ref
        FROM claim c LEFT JOIN receipt r ON r.claim_id = c.id
        WHERE c.attempt_id = ?
    """, (attempt_id,)).fetchall()
    refs = {row["kind"]: row["platform_ref"] for row in rows if row["kind"] is not None}
    if "application" not in refs:
        return None
    return {row["action"]: row["id"] for row in rows}, refs


def run_single(conn, task, source, *, now=None):
    """Run a validated task for an existing frozen attempt; publish the local result."""
    now = time.time if now is None else now
    claim_ids, receipt_refs = {}, {}
    disposition = "blocked"
    details = {}

    def claim(action):
        nonlocal disposition
        try:
            row = ledger.claim_stage(conn, op_key=f"jobsdb-apply:{task['attemptId']}:{action}",
                                     attempt_id=task["attemptId"], action=action)
        except ledger.StageAlreadyClaimed:
            raise
        except ledger.LedgerError as error:
            raise _Stopped(str(error)) from error
        claim_ids[action] = row["id"]
        disposition = "claimed"

    def record(action, kind, platform_ref, proof):
        ledger.record_receipt(conn, claim_id=claim_ids[action], kind=kind, platform_ref=platform_ref,
                              proof={**target, **proof}, observed_at=int(now()))
        receipt_refs[kind] = platform_ref

    try:
        job_id, artifact_ref = _attempt_bindings(conn, task)
        answers = task["answers"]
        canonical = json.dumps(answers, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if hashlib.sha256(canonical).hexdigest() != task["answersSha256"].lower():
            raise _Stopped("Frozen answers SHA256 mismatch")
        completed = _completed_attempt(conn, task["attemptId"])
        if completed:
            claim_ids, receipt_refs = completed
            status, disposition = "SKIPPED", "duplicate"
        else:
            target = dict(channel="jobsdb", platform_job_id=job_id)
            form, questions = source.requirements()
            _check_form(form, task, job_id)
            filename, contents = _frozen_resume(conn, artifact_ref, task["resumeSha256"])
            approved = _approved_answers(answers, questions)
            previous = set(source.form_document_ids())

            claim("upload")
            source.upload(contents)
            resume_id = _uploaded_id(source, previous, filename)
            _verify_answers(source.answer_questions(approved), questions, approved)
            review = source.review_state()
            url = review.get("url")
            if jobsdb_read._login_url(url):
                raise _Stopped(_NOT_READY)
            if not _same_job(url, job_id):
                raise _Stopped(_LEFT_JOB)
            if (review["resumeFilenames"].count(filename) != 1
                    or review["selectedDocumentIds"] != [resume_id]):
                raise _Unconfirmed(_REVIEW_MISMATCH)
            if review.get("submitEnabled") is not True:
                raise _Stopped(_NOT_READY)
            # The final stage depends on upload evidence that survived the review page.
            record("upload", "upload_ack", resume_id, dict(
                resumeId=resume_id, filename=filename, resume_sha256=task["resumeSha256"],
            ))

            claim("apply")
            source.submit()
            success = source.success_state()
            application_ref, fingerprint = _success_proof(success, job_id)
            proof = {"textSha256": fingerprint}
            if _nonblank(success.get("applicationId")):
                proof["applicationId"] = success["applicationId"]
            record("apply", "application", application_ref, proof)
            status = "SUBMITTED"
    except ledger.StageAlreadyClaimed:
        raise
    except (_Stopped, _Unconfirmed) as error:
        status = "STOPPED_BEFORE_EFFECT" if isinstance(error, _Stopped) else "UNKNOWN"
        details["reason"] = str(error)
    except Exception as error:
        if "application" in receipt_refs:
            status = "SUBMITTED"
        elif ("apply" in claim_ids or ("upload" in claim_ids and "upload_ack" not in receipt_refs)):
            status = "UNKNOWN"
        else:
            status = "ERROR"
        details["error"] = {"type": type(error).__name__, "message": next(iter(str(error).splitlines()), "")}

    result = {
        "status": status,
        "delivery_outcome": {
            "application_submitted": "application" in receipt_refs,
            "attempt_disposition": disposition,
        },
        "claim_ids": claim_ids,
        "receipt_refs": receipt_refs,
        **details,
    }
    jobsdb_read.write_result(task, result)
    return result
