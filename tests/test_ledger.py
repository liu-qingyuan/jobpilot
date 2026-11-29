import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from jobpilot import ledger, storage


JOB = {"platform": "jobsdb", "platform_job_id": "example-01"}
MATERIAL = "ab" * 32
EXPIRY = 4_102_444_800


@pytest.fixture
def db(tmp_path):
    with closing(ledger.connect_writer(storage.initialize(tmp_path))) as conn:
        yield conn


def authorize(db, action="upload", maximum=2, expires=EXPIRY):
    ledger.set_authorization(db, platform="jobsdb", action=action,
                             max_outbound=maximum, expires_at=expires)


def claim(db, step="upload", *, job=JOB, material=MATERIAL):
    return ledger.claim_step(db, **job, step=step, material_sha256=material, now=100)


def counts(db):
    return tuple(db.execute("""
        SELECT (SELECT count(*) FROM attempt), (SELECT count(*) FROM claim),
               (SELECT coalesce(sum(used_outbound), 0) FROM authorization)
    """).fetchone())


def test_duplicate_step_preserves_usage(db):
    authorize(db)
    assert claim(db) == {**JOB, "step": "upload", "claimed_at": 100, "evidence_json": None}
    with pytest.raises(ledger.AlreadyClaimed):
        claim(db)
    assert counts(db) == (1, 1, 1)


def evidence(db, ref, *, step="upload", job=JOB, **extra):
    return ledger.record_evidence(db, **job, step=step, evidence={"platform_ref": ref, **extra}, now=200)


def test_upload_and_apply_each_grant_one_action(db):
    authorize(db)
    authorize(db, "apply")
    claim(db)
    evidence(db, "document-1")
    assert claim(db, "apply") == {**JOB, "step": "apply", "claimed_at": 100, "evidence_json": None}
    with pytest.raises(ledger.AlreadyClaimed):
        claim(db, "apply")
    assert counts(db) == (1, 2, 2)
    assert dict(db.execute("SELECT action, used_outbound FROM authorization")) == {"upload": 1, "apply": 1}


@pytest.mark.parametrize("authorization", [None, (0, EXPIRY), (2, 100), (2, 99)])
def test_unavailable_authorization_leaves_no_rows_or_usage(db, authorization):
    if authorization is not None:
        authorize(db, maximum=authorization[0], expires=authorization[1])
    with pytest.raises(ledger.AuthorizationUnavailable):
        claim(db)
    assert counts(db) == (0, 0, 0)


def test_apply_requires_evidenced_upload_for_same_job(db):
    authorize(db)
    authorize(db, "apply")
    claim(db)
    other = JOB | {"platform_job_id": "example-02"}
    claim(db, job=other)
    evidence(db, "other-upload", job=other)
    with pytest.raises(ledger.MissingUploadEvidence):
        claim(db, "apply")
    assert counts(db) == (2, 2, 2)
    assert db.execute("SELECT used_outbound FROM authorization WHERE action='apply'").fetchone()[0] == 0


def test_evidence_can_only_confirm_once_and_keeps_claim_time(db):
    authorize(db)
    claim(db)
    confirmed = evidence(db, "document-1", checked=True)
    assert confirmed["claimed_at"] == 100
    assert ledger.record_evidence(db, **JOB, step="upload", now=300,
                                  evidence={"checked": True, "platform_ref": "document-1"}) == confirmed
    with pytest.raises(ledger.EvidenceConflict):
        evidence(db, "document-1", checked=1)
    assert dict(db.execute("SELECT * FROM claim").fetchone()) == confirmed
    assert counts(db) == (1, 1, 1)


def test_platform_reference_cannot_confirm_another_step(db):
    authorize(db)
    authorize(db, "apply")
    claim(db)
    first = evidence(db, "same-ref")
    claim(db, "apply")
    with pytest.raises(ledger.EvidenceConflict):
        evidence(db, "same-ref", step="apply")
    assert dict(db.execute("SELECT * FROM claim WHERE step='upload'").fetchone()) == first
    assert db.execute("SELECT evidence_json FROM claim WHERE step='apply'").fetchone()[0] is None


def test_different_platform_can_use_same_job_and_reference(db):
    authorize(db)
    claim(db)
    evidence(db, "same-ref")
    other = JOB | {"platform": "other"}
    ledger.set_authorization(db, platform="other", action="upload", max_outbound=1, expires_at=EXPIRY)
    claim(db, job=other)
    assert evidence(db, "same-ref", job=other)["platform"] == "other"


@pytest.mark.parametrize("bad", [[], {}, {"platform_ref": "  "}, {"platform_ref": 7},
                                 {"platform_ref": "doc", "detail": float("nan")}])
def test_invalid_evidence_leaves_claim_unconfirmed(db, bad):
    authorize(db)
    claim(db)
    with pytest.raises(ledger.InvalidRequest):
        ledger.record_evidence(db, **JOB, step="upload", evidence=bad)
    assert db.execute("SELECT evidence_json FROM claim").fetchone()[0] is None


def test_evidence_requires_existing_claim(db):
    with pytest.raises(ledger.ClaimMissing):
        evidence(db, "doc")
    assert counts(db) == (0, 0, 0)


def test_changed_material_leaves_no_apply_or_debit(db):
    authorize(db)
    authorize(db, "apply")
    claim(db)
    evidence(db, "doc")
    for different in ("cd" * 32, MATERIAL.upper()):
        with pytest.raises(ledger.MaterialMismatch):
            claim(db, "apply", material=different)
    assert counts(db) == (1, 1, 1)
    assert db.execute("SELECT material_sha256 FROM attempt").fetchone()[0] == MATERIAL
    assert db.execute("SELECT used_outbound FROM authorization WHERE action='apply'").fetchone()[0] == 0


@pytest.mark.parametrize("change", [
    {"platform": "  "}, {"action": ""}, {"max_outbound": -1}, {"max_outbound": 1.5},
    {"max_outbound": True}, {"expires_at": "100"},
])
def test_invalid_authorization(db, change):
    request = dict(platform="jobsdb", action="upload", max_outbound=2, expires_at=EXPIRY)
    with pytest.raises(ledger.InvalidRequest):
        ledger.set_authorization(db, **(request | change))
    assert db.execute("SELECT count(*) FROM authorization").fetchone()[0] == 0


@pytest.mark.parametrize("change", [
    {"platform": ""}, {"platform_job_id": " "}, {"step": "retry"},
    {"material_sha256": "g" * 64}, {"material_sha256": "a" * 63},
])
def test_invalid_claim(db, change):
    authorize(db)
    request = dict(**JOB, step="upload", material_sha256=MATERIAL)
    with pytest.raises(ledger.InvalidRequest):
        ledger.claim_step(db, **(request | change))
    assert counts(db) == (0, 0, 0)


def test_skipped_debit_rolls_back_claim_and_attempt(tmp_path):
    path = storage.initialize(tmp_path)
    with closing(ledger.connect_writer(path)) as db:
        authorize(db)
        before = counts(db)
        db.executescript("""
            CREATE TRIGGER skip_debit BEFORE UPDATE OF used_outbound ON authorization
            WHEN NEW.used_outbound = OLD.used_outbound + 1
            BEGIN SELECT RAISE(IGNORE); END;
        """)
        with pytest.raises(ledger.DebitFailed):
            claim(db)
        assert db.execute("SELECT changes()").fetchone()[0] == 0
        with closing(storage.connect(path, read_only=True)) as observer:
            assert counts(observer) == before == (0, 0, 0)


def test_two_connections_compete_for_last_slot(tmp_path):
    path = storage.initialize(tmp_path)
    with closing(ledger.connect_writer(path)) as db:
        authorize(db, maximum=1)
    ready = Barrier(2)

    def compete():
        with closing(ledger.connect_writer(path)) as db:
            ready.wait(timeout=5)
            try:
                claim(db)
            except ledger.AuthorizationUnavailable:
                return "rejected", db.total_changes
            return "granted", db.total_changes

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(compete) for _ in range(2)]
        assert sorted(result.result(timeout=10) for result in results) == [("granted", 3), ("rejected", 0)]
    with closing(storage.connect(path, read_only=True)) as observer:
        assert counts(observer) == (1, 1, 1)


def test_renewal_preserves_usage_and_caps_remaining_at_zero(db):
    authorize(db)
    claim(db)
    authorize(db, maximum=0, expires=EXPIRY + 100)
    authorization = ledger.status(db, **JOB)["authorizations"]["upload"]
    assert authorization["max_outbound"] == authorization["remaining"] == 0
    assert authorization["used_outbound"] == 1
    assert authorization["expires_at"] == EXPIRY + 100
    authorize(db, maximum=3)
    assert ledger.status(db, **JOB)["authorizations"]["upload"]["remaining"] == 2


def test_database_index_rejects_reusing_platform_reference(db):
    authorize(db)
    claim(db)
    evidence(db, "taken")
    other = JOB | {"platform_job_id": "example-02"}
    claim(db, job=other)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint"):
        db.execute("""UPDATE claim SET evidence_json = '{"platform_ref":"taken"}' WHERE platform_job_id = ?""",
                   (other["platform_job_id"],))
    assert db.execute("SELECT evidence_json FROM claim WHERE platform_job_id = ?",
                      (other["platform_job_id"],)).fetchone()[0] is None
