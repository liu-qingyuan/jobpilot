import hashlib
import json
from pathlib import Path

import pytest

from jobpilot import jobsdb_read
from jobpilot.jobsdb_freeze import FrozenPages


FIXTURES = Path(__file__).parent / "fixtures" / "jobsdb"
LIST_URL = "https://hk.jobsdb.com/jobs?where=Hong+Kong"
JOB_1 = "https://hk.jobsdb.com/job/910001"
JOB_2 = "https://hk.jobsdb.com/job/910002"
JOB_3 = "https://hk.jobsdb.com/job/910003"
FINGERPRINT = hashlib.sha256(json.dumps(["910001", "910002"], separators=(",", ":")).encode()).hexdigest()
LIMITS = {"candidates": 2, "seconds": 10, "modelTokens": 0}
TIME = 100
INVALID_URL = "Source URL must be HTTPS hk.jobsdb.com /jobs or /<keywords>-jobs with no fragment"


@pytest.fixture
def task_file(tmp_path):
    def make(**overrides):
        path = tmp_path / "task.json"
        payload = {
            "schemaVersion": 1, "kind": "CANDIDATE_READ",
            "source": {"channel": "JOBSDB", "url": LIST_URL},
            "limits": LIMITS,
            "resultPath": "result.json",
        }
        path.write_text(json.dumps(payload | overrides), encoding="utf-8")
        return path

    return make


@pytest.fixture
def task(task_file):
    return jobsdb_read.load_task(task_file())


def read(pages, task):
    return jobsdb_read.read_candidates(pages, task, now=lambda: TIME)


def fixture(name="list_page"):
    return FrozenPages.load(FIXTURES / f"{name}.json")


@pytest.mark.parametrize("url", [LIST_URL, "https://hk.jobsdb.com/ux-designer-jobs?where=Hong+Kong"])
def test_task_returns_normalized_result_path(task_file, url):
    path = task_file(source={"channel": "JOBSDB", "url": url})
    task = jobsdb_read.load_task(path)
    assert task["resultPath"] == str(path.parent / "result.json")
    assert task["source"] == {"channel": "JOBSDB", "url": url}
    assert task["limits"] == LIMITS


@pytest.mark.parametrize("url", [
    "http://hk.jobsdb.com/jobs", "https://example.com/jobs", LIST_URL + "#list", LIST_URL + "#",
    "https://hk.jobsdb.com/job/910001", "https://hk.jobsdb.com/jobs/extra",
    "https://fake@hk.jobsdb.com/jobs",
])
def test_task_rejects_invalid_source_url(task_file, url):
    path = task_file(source={"channel": "JOBSDB", "url": url})
    with pytest.raises(jobsdb_read.ReadError) as error:
        jobsdb_read.load_task(path)
    assert str(error.value) == INVALID_URL


@pytest.mark.parametrize(("field", "value", "bounds"), [
    ("candidates", 0, "1–40"), ("candidates", 41, "1–40"), ("candidates", True, "1–40"),
    ("seconds", 0, "1–120"), ("seconds", 121, "1–120"), ("seconds", 2.5, "1–120"),
    ("modelTokens", 1, "0–0"),
])
def test_task_rejects_invalid_limits(task_file, field, value, bounds):
    with pytest.raises(jobsdb_read.ReadError) as error:
        jobsdb_read.load_task(task_file(limits=LIMITS | {field: value}))
    assert str(error.value) == f"limits.{field} must be an integer in {bounds}"


@pytest.mark.parametrize("field", ["token", "task", "resumePath", "callbackUrl"])
def test_task_rejects_forbidden_fields(task_file, field):
    with pytest.raises(jobsdb_read.ReadError) as error:
        jobsdb_read.load_task(task_file(**{field: "synthetic"}))
    assert str(error.value) == f"Forbidden task field: {field}"


def test_task_rejects_unknown_nested_field(task_file):
    path = task_file(limits=LIMITS | {"outbound": 1})
    with pytest.raises(jobsdb_read.ReadError, match="Invalid task fields"):
        jobsdb_read.load_task(path)


def test_task_rejects_symlink_and_directory(task_file):
    path = task_file()
    link = path.with_name("link.json")
    link.symlink_to(path)
    for invalid in (link, path.parent):
        with pytest.raises(jobsdb_read.ReadError) as error:
            jobsdb_read.load_task(invalid)
        assert str(error.value) == "Task must be a regular file, not a symbolic link"


def test_task_rejects_file_over_two_mib(task_file):
    path = task_file()
    path.write_bytes(b" " * (2 * 1024 * 1024 + 1))
    with pytest.raises(jobsdb_read.ReadError) as error:
        jobsdb_read.load_task(path)
    assert str(error.value) == "Task file exceeds 2 MiB"


@pytest.mark.parametrize("result_path", ["../result.json", "task.json", "nested/result.json"])
def test_task_rejects_output_outside_directory_or_overlapping_input(task_file, result_path):
    with pytest.raises(jobsdb_read.ReadError, match="separate regular file in the task directory"):
        jobsdb_read.load_task(task_file(resultPath=result_path))


def test_task_rejects_output_symlink(task_file):
    path = task_file()
    path.with_name("result.json").symlink_to(path)
    with pytest.raises(jobsdb_read.ReadError, match="separate regular file in the task directory"):
        jobsdb_read.load_task(path)


def test_fixture_deduplicates_and_preserves_first_card(task):
    pages = fixture()
    assert len(pages.cards) == 3
    result = read(pages, task)
    assert [job["url"] for job in result["jobs"]] == [JOB_1, JOB_2]
    assert [jobsdb_read.platform_job_id(job["url"]) for job in result["jobs"]] == ["910001", "910002"]
    assert result["jobs"][0]["title"] == "产品设计师（合成）"
    assert set(result) == {"jobs", "note"}


def test_read_spends_at_most_two_slots_even_when_first_detail_is_missing(task):
    class RecordingPages(FrozenPages):
        def detail(self, url):
            calls.append(url)
            return super().detail(url)

    calls = []
    pages = RecordingPages({
        "list_url": LIST_URL,
        "cards": [{"url": url} for url in (JOB_3, JOB_1, JOB_2)],
        "details": {JOB_1: {"html": fixture().detail(JOB_1)}},
    })
    result = read(pages, task)
    assert calls == [JOB_3, JOB_1]
    assert result["skipped"] == [{"url": JOB_3, "reason": "JobsDB detail unavailable"}]
    assert [job["url"] for job in result["jobs"]] == [JOB_1]
    fingerprint = hashlib.sha256(b'["910003","910001","910002"]').hexdigest()
    assert result["cursor"] == f"{fingerprint}:2"
    assert result["nextUrl"] == LIST_URL


def test_more_than_200_loaded_cards_fails_before_deduplication(task):
    pages = FrozenPages({"list_url": LIST_URL, "cards": [{"url": JOB_1}] * 201})
    with pytest.raises(jobsdb_read.ReadError) as error:
        read(pages, task)
    assert str(error.value) == "JobsDB loaded more than 200 card links"


def test_jd_complete_and_missing_in_frozen_details(task):
    complete, incomplete = read(fixture(), task)["jobs"]
    expected = (
        "产品设计师（合成）。负责梳理本地演示产品的交互流程，维护可复用的界面规范，并与研究、工程和内容同事一起核对每次迭代的验收条件。\n\n"
        "日常工作包括主持设计评审、记录可访问性问题、为原型测试准备虚构的研究任务，以及把反馈整理为可以复查的改进建议。所有项目与雇主资料皆为合成样本。"
    )
    assert complete["description"] == expected
    assert complete["descriptionComplete"] is True
    assert 120 <= len(complete["description"]) <= 30000
    assert (incomplete["descriptionComplete"], incomplete["description"]) == (False, "")


@pytest.mark.parametrize(("length", "nodes", "complete"), [
    (119, 1, False), (120, 1, True), (30000, 1, True), (30001, 1, False), (120, 2, False),
])
def test_jd_requires_one_node_and_inclusive_length(task, length, nodes, complete):
    text = "（合成）" + "字" * (length - len("（合成）"))
    html = f'<main data-automation="jobAdDetails">{text}</main>' * nodes
    pages = FrozenPages({"list_url": LIST_URL, "cards": [{"url": JOB_1}], "details": {JOB_1: {"html": html}}})
    job, = read(pages, task)["jobs"]
    assert job["descriptionComplete"] is complete
    assert job["description"] == (text if complete else "")


def test_bounded_read_can_resume_from_cursor(task_file):
    pages = fixture()
    task = jobsdb_read.load_task(task_file(limits=LIMITS | {"candidates": 1}))
    first = read(pages, task)
    assert [job["url"] for job in first["jobs"]] == [JOB_1]
    assert first["nextUrl"] == LIST_URL
    assert first["cursor"] == f"{FINGERPRINT}:1"
    assert first["jobs"][0]["descriptionComplete"] is True
    second = jobsdb_read.resume_read(task, pages, first, now=lambda: TIME + 1)
    assert [job["url"] for job in second["jobs"]] == [JOB_2]
    assert set(second) == {"jobs", "note"}
    assert second.read_attempt_id == first.read_attempt_id
    assert second.evidence_for(second["jobs"][0])["start_cursor"] == first["cursor"]

    cursor_task = jobsdb_read.load_task(task_file(source=task["source"] | {"cursor": first["cursor"]}))
    assert [job["url"] for job in read(pages, cursor_task)["jobs"]] == [JOB_2]


def test_fingerprint_change_stops_read_and_requires_new_turn(task_file):
    task = jobsdb_read.load_task(task_file(source={"channel": "JOBSDB", "url": LIST_URL, "cursor": f"{FINGERPRINT}:1"}))
    result = read(fixture("cursor_changed"), task)
    action = checkpoint(result, "JobsDB loaded list changed; start a new read-only turn")
    assert action["targetUrl"] == LIST_URL
    with pytest.raises(jobsdb_read.ReadError, match="no resumable checkpoint"):
        jobsdb_read.resume_read(task, fixture(), result, now=lambda: TIME)


@pytest.mark.parametrize("offset", [2, 999])
def test_loaded_list_rejects_out_of_range_offset(task_file, offset):
    task = jobsdb_read.load_task(task_file(source={"channel": "JOBSDB", "url": LIST_URL, "cursor": f"{FINGERPRINT}:{offset}"}))
    with pytest.raises(jobsdb_read.ReadError) as error:
        read(fixture(), task)
    assert str(error.value) == "JobsDB cursor offset is outside the loaded list"


def test_malformed_cursor_is_rejected(task_file):
    source = {"channel": "JOBSDB", "url": LIST_URL, "cursor": "invalid:-1"}
    with pytest.raises(jobsdb_read.ReadError, match="Invalid JobsDB cursor"):
        jobsdb_read.load_task(task_file(source=source))


def checkpoint(result, message):
    assert set(result) == {"userActionRequired"}
    action = result["userActionRequired"]
    assert set(action) == {"interactionId", "targetUrl", "message", "remainingSeconds"}
    assert action["interactionId"]
    assert action["message"] == message
    return action


@pytest.mark.parametrize(("name", "message", "target"), [
    ("login_wall", "JobsDB login required", "https://id.seek.com/login"),
    ("challenge", "JobsDB security verification required", LIST_URL),
    ("list_identity_changed", "JobsDB list identity changed or session is unavailable", LIST_URL),
])
def test_frozen_list_stops_for_manual_action(task, name, message, target):
    action = checkpoint(read(fixture(name), task), message)
    assert action["targetUrl"] == target
    assert action["remainingSeconds"] == 10


@pytest.mark.parametrize("final_url", [
    "https://id.seek.com/", "https://auth.seek.com/", "https://login.seek.com/", "https://a.id.seek.com/",
    "https://hk.jobsdb.com/oauth/authorize", "https://hk.jobsdb.com/auth", "https://hk.jobsdb.com/login",
    "https://hk.jobsdb.com/signin", "https://hk.jobsdb.com/sign-in",
])
def test_detail_login_redirect_checkpoints_instead_of_skipping(task, final_url):
    pages = FrozenPages({"list_url": LIST_URL, "cards": [{"url": JOB_1}],
                         "details": {JOB_1: {"html": "<title>登录（合成）</title>", "final_url": final_url}}})
    action = checkpoint(read(pages, task), "JobsDB login required")
    assert action["targetUrl"] == final_url


@pytest.mark.parametrize("marker", [
    "Just a moment", "请稍候", "請稍候", "Security verification", "Access restricted", "Access denied",
    "Attention required", "Unusual traffic", "You have been blocked",
])
def test_all_blocked_titles_checkpoint(task, marker):
    pages = FrozenPages({"list_url": LIST_URL, "list_html": f"<title>{marker}（合成）</title>"})
    checkpoint(read(pages, task), "JobsDB security verification required")


@pytest.mark.parametrize("html", [
    '<iframe src="https://example.test/recaptcha/synthetic"></iframe>',
    '<iframe title="hCaptcha（合成）"></iframe>',
    '<p>Verify you are human（合成）</p>',
    '<p>Performing <strong>security verification</strong>（合成）</p>',
])
def test_detail_challenge_frames_and_text_checkpoint(task, html):
    pages = FrozenPages({"list_url": LIST_URL, "cards": [{"url": JOB_1}], "details": {JOB_1: {"html": html}}})
    assert checkpoint(read(pages, task), "JobsDB security verification required")["targetUrl"] == JOB_1


def test_manual_resume_keeps_preceding_slots_and_remaining_time(task):
    clock = [TIME]
    observed = []
    base = fixture()

    class InterruptedPages:
        list_url = LIST_URL
        cards = base.cards

        def detail(self, url):
            observed.append(url)
            if url == JOB_2:
                clock[0] += 4
                return "<p>Verify you are human（合成）</p>"
            return base.detail(url)

    first = jobsdb_read.read_candidates(InterruptedPages(), task, now=lambda: clock[0])
    assert checkpoint(first, "JobsDB security verification required")["remainingSeconds"] == 6
    assert observed == [JOB_1, JOB_2]
    resumed = jobsdb_read.resume_read(task, base, first, now=lambda: 200)
    assert [job["url"] for job in resumed["jobs"]] == [JOB_1, JOB_2]
    assert resumed.read_attempt_id == first.read_attempt_id
    assert resumed.remaining_seconds == 6


def test_time_exhaustion_checkpoints_with_zero_seconds_and_no_jobs(task):
    clock = [TIME]
    calls = []
    base = fixture()

    class SlowPages:
        list_url = LIST_URL
        cards = base.cards

        def detail(self, url):
            calls.append(url)
            if url == JOB_2:
                clock[0] += 10
            return base.detail(url)

    result = jobsdb_read.read_candidates(SlowPages(), task, now=lambda: clock[0])
    action = checkpoint(result, "JobsDB read time budget exhausted; checkpoint retained")
    assert action["remainingSeconds"] == 0
    assert action["targetUrl"] == JOB_2
    assert calls == [JOB_1, JOB_2]
    resumed = jobsdb_read.resume_read(task, base, result, now=lambda: 300)
    assert [job["url"] for job in resumed["jobs"]] == [JOB_1, JOB_2]
    assert resumed.read_attempt_id == result.read_attempt_id


def test_atomic_result_and_matching_sha256_marker(task):
    result = read(fixture(), task)
    jobsdb_read.write_result(task, result)
    output = Path(task["resultPath"])
    published = output.with_suffix(".json.published")
    data = output.read_bytes()
    assert json.loads(data) == result
    assert published.read_text(encoding="ascii") == hashlib.sha256(data).hexdigest()
    assert not list(output.parent.glob("*.tmp"))


@pytest.mark.parametrize("existing_result", [False, True])
def test_write_error_midstream_cleans_partial_result(task, monkeypatch, existing_result):
    output = Path(task["resultPath"])
    published = output.with_suffix(".json.published")
    original = {"jobs": [], "note": "已发布（合成）"}
    if existing_result:
        jobsdb_read.write_result(task, original)
    real_open = Path.open

    class BrokenWrite:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.stream.close()

        def write(self, data):
            self.stream.write(data[:5])
            raise OSError("synthetic interrupted write")

    def broken_open(path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        if mode == "xb" and ".published." in path.name:
            return BrokenWrite(stream)
        return stream

    monkeypatch.setattr(Path, "open", broken_open)
    with pytest.raises(OSError, match="synthetic interrupted write"):
        jobsdb_read.write_result(task, read(fixture(), task))
    assert not list(output.parent.glob("*.tmp"))
    if existing_result:
        assert json.loads(output.read_bytes()) == original
        assert published.read_text(encoding="ascii") == hashlib.sha256(output.read_bytes()).hexdigest()
    else:
        assert not output.exists()
        assert not published.exists()
