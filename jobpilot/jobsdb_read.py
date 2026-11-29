"""Validate and replay the JobsDB candidate-read contract using local page observations."""

import hashlib
import json
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit


_HOST = "hk.jobsdb.com"
_MAX_TASK_BYTES = 2 * 1024 * 1024
_MAX_CARDS = 200
_FORBIDDEN_FIELDS = {"token", "task", "resumePath", "callbackUrl"}
_LIST_PATH = re.compile(r"/(?:jobs|[^/]+-jobs)")
_JOB_PATH = re.compile(r"/job/([0-9]+)(?:/|$)")
_CURSOR = re.compile(r"([a-f0-9]{64}):([0-9]+)")
_LOGIN_PATH = re.compile(r"/(?:oauth|auth|login|signin|sign-in)(?:/|$)", re.I)
_BLOCK_TITLES = (
    "just a moment", "请稍候", "請稍候", "security verification", "access restricted",
    "access denied", "attention required", "unusual traffic", "you have been blocked",
)
_BLOCK_TEXT = ("verify you are human", "performing security verification")
_CHALLENGE_FRAME = re.compile(r"cloudflare|recaptcha|hcaptcha", re.I)
_VOID_TAGS = set("area base br col embed hr img input link meta param source track wbr".split())
_BLOCK_TAGS = set("article blockquote div h1 h2 h3 h4 h5 h6 li ol p pre section table tr ul".split())
_HIDDEN_TAGS = {"script", "style", "template"}
_LIST_CHANGED = "JobsDB loaded list changed; start a new read-only turn"
_TIMEOUT = "JobsDB read time budget exhausted; checkpoint retained"


class ReadError(ValueError):
    """The task or page observation violates the candidate-read contract."""


def _parse_url(url):
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return None
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _jobsdb_origin(url):
    try:
        return (url.scheme == "https" and url.hostname == _HOST and url.username is None
                and url.port in (None, 443))
    except ValueError:
        return False


def _valid_list_url(url):
    parts = _parse_url(url)
    return bool(parts and _jobsdb_origin(parts) and "#" not in url and _LIST_PATH.fullmatch(parts.path))


def platform_job_id(url):
    """Recognize a JobsDB card URL or root-relative job link."""
    if isinstance(url, str) and url.startswith("//"):
        url = "https:" + url
    parts = _parse_url(url)
    if parts is None:
        return None
    if parts.scheme or parts.netloc:
        if not _jobsdb_origin(parts):
            return None
    match = _JOB_PATH.match(parts.path)
    return match[1] if match else None


def _cursor_parts(cursor):
    match = _CURSOR.fullmatch(cursor) if isinstance(cursor, str) else None
    if match is None:
        raise ReadError("Invalid JobsDB cursor; expected SHA-256:offset")
    digits = match[2].lstrip("0")
    offset = int(digits or "0") if len(digits) <= 3 else _MAX_CARDS + 1
    return match[1], offset


def _json_object(pairs):
    fields = {}
    for key, value in pairs:
        if key in _FORBIDDEN_FIELDS:
            raise ReadError(f"Forbidden task field: {key}")
        if key in fields:
            raise ReadError(f"Duplicate task field: {key}")
        fields[key] = value
    return fields


def _check_fields(value, required, optional=()):
    if not isinstance(value, dict) or set(required) - value.keys() or value.keys() - set(required + optional):
        raise ReadError(f"Invalid task fields; expected {', '.join(required + optional)}")


def _check_limits(limits):
    _check_fields(limits, ("candidates", "seconds", "modelTokens"))
    for name, minimum, maximum in (("candidates", 1, 40), ("seconds", 1, 120), ("modelTokens", 0, 0)):
        if type(limits[name]) is not int or not minimum <= limits[name] <= maximum:
            raise ReadError(f"limits.{name} must be an integer in {minimum}–{maximum}")


def load_task(path):
    """Read a validated task and resolve its output path relative to the task's directory."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ReadError("Task must be a regular file, not a symbolic link")
    with path.open("rb") as stream:
        data = stream.read(_MAX_TASK_BYTES + 1)
    if len(data) > _MAX_TASK_BYTES:
        raise ReadError("Task file exceeds 2 MiB")
    try:
        task = json.loads(data, object_pairs_hook=_json_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ReadError("Task file must contain valid JSON") from error

    _check_fields(task, ("schemaVersion", "kind", "source", "limits", "resultPath"))
    if type(task["schemaVersion"]) is not int or task["schemaVersion"] != 1 or task["kind"] != "CANDIDATE_READ":
        raise ReadError("Expected schemaVersion 1 and kind CANDIDATE_READ")
    source = task["source"]
    _check_fields(source, ("channel", "url"), ("cursor",))
    if source["channel"] != "JOBSDB":
        raise ReadError("Expected source.channel JOBSDB")
    if not _valid_list_url(source["url"]):
        raise ReadError("Source URL must be HTTPS hk.jobsdb.com /jobs or /<keywords>-jobs with no fragment")
    if "cursor" in source:
        _cursor_parts(source["cursor"])

    _check_limits(task["limits"])
    value = task["resultPath"]
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ReadError("resultPath must name a file in the task directory")
    result = path.parent / value
    parent = path.parent.resolve()
    result = result.parent.resolve() / result.name
    marker = _marker_path(result)
    if (result.parent != parent or result == parent or path.resolve() in (result, marker)
            or any(output.is_symlink() or (output.exists() and not output.is_file())
                   for output in (result, marker))):
        raise ReadError("resultPath must name a separate regular file in the task directory")
    task["resultPath"] = str(result)
    return task


def _marker_path(result):
    return result.with_name(f"{result.name}.published")


def _stage_bytes(path, data):
    temp = path.with_name(f".{path.name}.{time.time_ns()}.tmp")
    stream = temp.open("xb")
    try:
        with stream:
            temp.chmod(0o600)
            stream.write(data)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return temp


def write_result(task, result):
    """Publish complete result bytes first, then their SHA-256 as the commit marker."""
    path = Path(task["resultPath"])
    marker = _marker_path(path)
    data = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    staged = []
    try:
        staged.append(_stage_bytes(path, data))
        staged.append(_stage_bytes(marker, hashlib.sha256(data).hexdigest().encode("ascii")))
        staged[0].replace(path)
        staged[1].replace(marker)
    finally:
        for temp in staged:
            temp.unlink(missing_ok=True)


def _login_url(url):
    parts = _parse_url(url)
    if parts is None:
        return False
    host = parts.hostname or ""
    return (host in {"id.seek.com", "auth.seek.com", "login.seek.com"}
            or host.endswith(".id.seek.com") or bool(_LOGIN_PATH.search(unquote(parts.path))))


class _Page(HTMLParser):
    """Collect visible page text, title text, challenge frames, and matching JD nodes."""

    def __init__(self, html):
        super().__init__()
        self.stack = []
        self.title = []
        self.text = []
        self.descriptions = []
        self.challenge = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in _BLOCK_TAGS or tag == "br":
            self.handle_data("\n")
        if tag == "iframe" and any(
            _CHALLENGE_FRAME.search(attrs.get(name) or "") for name in ("src", "title", "id", "name")
        ):
            self.challenge = True
        description = None
        if attrs.get("data-automation") == "jobAdDetails":
            description = []
            self.descriptions.append(description)
        if tag not in _VOID_TAGS:
            self.stack.append((tag, description))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                if tag in _BLOCK_TAGS:
                    self.handle_data("\n")
                del self.stack[index:]
                break

    def handle_data(self, data):
        if any(tag in _HIDDEN_TAGS for tag, _ in self.stack):
            return
        self.text.append(data)
        for tag, description in self.stack:
            if tag == "title":
                self.title.append(data)
            if description is not None:
                description.append(data)

    def blocked(self):
        title = " ".join("".join(self.title).casefold().split())
        text = " ".join("".join(self.text).casefold().split())
        return (self.challenge or any(marker in title for marker in _BLOCK_TITLES)
                or any(marker in text for marker in _BLOCK_TEXT))

    def description(self):
        if len(self.descriptions) == 1:
            description = "".join(self.descriptions[0]).strip()
            if 120 <= len(description) <= 30000:
                return description
        return ""


class ReadResult(dict):
    """The wire result plus local evidence and resume state for the Python caller."""

    def __init__(self, payload, *, attempt_id, source_url, limits, read_at, cursor, remaining, progress):
        super().__init__(payload)
        self.read_attempt_id = attempt_id
        self.source_url = source_url
        self.bounded_limits = limits.copy()
        self.read_at = read_at
        self.start_cursor = cursor
        self.remaining_seconds = int(-(-remaining // 1))
        self._progress = progress

    def evidence_for(self, job):
        return {
            "source_url": self.source_url,
            "read_attempt_id": self.read_attempt_id,
            "cursor": self.get("cursor"),
            "start_cursor": self.start_cursor,
            "read_at": self.read_at,
            "description_complete": job["descriptionComplete"],
            "remaining_seconds": self.remaining_seconds,
        }


def read_candidates(page_source, task, *, now, read_attempt_id=None):
    """Replay one bounded slice from a validated task. The injected clock is in seconds."""
    return _read(page_source, task, now=now, attempt_id=read_attempt_id)


def resume_read(task, page_source, previous, *, now):
    """Continue a prior result in the same read attempt, using its saved list position."""
    if previous.source_url != task["source"]["url"] or previous.bounded_limits != task["limits"]:
        raise ReadError("Resume task must match the original JobsDB source and limits")
    if previous._progress is None:
        raise ReadError("JobsDB result has no resumable checkpoint or cursor")
    return _read(page_source, task, now=now, attempt_id=previous.read_attempt_id,
                 progress=previous._progress)


def _read(page_source, task, *, now, attempt_id, progress=None):
    source, limits = task["source"], task["limits"]
    _check_limits(limits)
    source_url = source["url"]
    started = now()
    if attempt_id is None:
        identity = json.dumps([source, task["resultPath"], started], sort_keys=True)
        attempt_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    if progress is None:
        cursor = source.get("cursor")
        fingerprint, offset = _cursor_parts(cursor) if cursor is not None else (None, 0)
        stop, jobs, skipped = None, [], []
        allowance = limits["seconds"]
    else:
        fingerprint, offset, stop, jobs, skipped, remaining, cursor = progress
        jobs, skipped = jobs.copy(), skipped.copy()
        allowance = remaining or limits["seconds"]

    deadline = started + allowance

    def remaining_seconds():
        return max(0, min(allowance, deadline - now()))

    def result(payload, remaining, checkpoint=None):
        return ReadResult(payload, attempt_id=attempt_id, source_url=source_url, limits=limits,
                          read_at=started, cursor=cursor, remaining=remaining, progress=checkpoint)

    def pause(target, message, *, resumable=True):
        remaining = remaining_seconds()
        checkpoint = (fingerprint, offset, stop, jobs, skipped, remaining, cursor) if resumable else None
        interaction = hashlib.sha256(f"{attempt_id}:{started}:{offset}:{message}".encode()).hexdigest()
        return result({"userActionRequired": {
            "interactionId": interaction, "targetUrl": target, "message": message,
            "remainingSeconds": int(-(-remaining // 1)),
        }}, remaining, checkpoint)

    list_url = page_source.list_url
    if not remaining_seconds():
        return pause(source_url, _TIMEOUT)
    if _login_url(list_url):
        return pause(list_url, "JobsDB login required")
    list_page = _Page(getattr(page_source, "list_html", ""))
    if not remaining_seconds():
        return pause(source_url, _TIMEOUT)
    if list_page.blocked():
        return pause(list_url, "JobsDB security verification required")
    if list_url != source_url:
        return pause(source_url, "JobsDB list identity changed or session is unavailable")

    cards = page_source.cards
    if len(cards) > _MAX_CARDS:
        raise ReadError("JobsDB loaded more than 200 card links")
    unique = {}
    for card in cards:
        job_id = platform_job_id(card.get("url"))
        if job_id is not None:
            unique.setdefault(job_id, card)
    loaded = hashlib.sha256(json.dumps(list(unique), separators=(",", ":")).encode()).hexdigest()
    if not remaining_seconds():
        return pause(source_url, _TIMEOUT)
    if fingerprint is not None and fingerprint != loaded:
        return pause(source_url, _LIST_CHANGED, resumable=False)
    if stop is None and fingerprint is not None and offset >= len(unique):
        raise ReadError("JobsDB cursor offset is outside the loaded list")
    fingerprint = loaded
    if stop is None:
        stop = min(offset + limits["candidates"], len(unique))

    slots = list(unique)
    while offset < stop:
        job_id = slots[offset]
        url = f"https://{_HOST}/job/{job_id}"
        if not remaining_seconds():
            return pause(url, _TIMEOUT)
        try:
            html = page_source.detail(url)
        except (LookupError, OSError):
            if not remaining_seconds():
                return pause(url, _TIMEOUT)
            skipped.append({"url": url, "reason": "JobsDB detail unavailable"})
            offset += 1
            continue

        if not remaining_seconds():
            return pause(url, _TIMEOUT)
        final_url = getattr(page_source, "detail_url", None)
        target = final_url(url) if final_url else url
        if _login_url(target):
            return pause(target, "JobsDB login required")
        page = _Page(html)
        if not remaining_seconds():
            return pause(url, _TIMEOUT)
        if page.blocked():
            return pause(target, "JobsDB security verification required")
        if platform_job_id(target) != job_id:
            skipped.append({"url": url, "reason": "JobsDB detail identity changed"})
        else:
            description = page.description()
            card = unique[job_id]
            jobs.append(dict(url=url, title=card.get("title", ""), company=card.get("company", ""),
                             description=description, descriptionComplete=bool(description)))
        offset += 1

    remaining = remaining_seconds()
    if not remaining:
        return pause(source_url, _TIMEOUT)
    payload = {"jobs": jobs, "note": "JobsDB bounded candidate read"}
    if skipped:
        payload["skipped"] = skipped
    checkpoint = None
    if offset < len(unique):
        next_cursor = f"{fingerprint}:{offset}"
        payload.update(nextUrl=source_url, cursor=next_cursor)
        checkpoint = (fingerprint, offset, None, [], [], 0, next_cursor)
    return result(payload, remaining, checkpoint)
