import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from jobpilot import ledger, storage


DIMENSIONS = ("candidates", "tokens", "seconds", "outbound")
CAPS = dict.fromkeys(DIMENSIONS, 10)
SHA256 = "a" * 64


def usage(db):
    return tuple(db.execute("SELECT candidates, tokens, seconds, outbound FROM budget_usage").fetchone())


def scope(db, *, mode="active", expires_at=None, caps=CAPS):
    return ledger.authorize_scope(
        db, mode=mode, expires_at=int(time.time()) + 3600 if expires_at is None else expires_at,
        resume_id="sample-v1", rules={}, caps=caps,
    )


def test_budget_operation_replay(tmp_path):
    path = storage.initialize(tmp_path)
    with closing(ledger.connect_writer(path)) as db:
        version = scope(db)
        request = dict(op_key="read", version=version, candidates=1, tokens=2, seconds=3)
        record = ledger.reserve_budget(db, **request)
        assert ledger.reserve_budget(db, **request) == record
        with pytest.raises(ledger.OperationConflict):
            ledger.reserve_budget(db, **(request | {"tokens": 3}))
        with pytest.raises(ledger.OperationConflict):
            ledger.reserve_budget(db, **(request | {"outbound": 1}))
        assert usage(db) == (1, 2, 3, 0)
        assert db.execute("SELECT count(*) FROM event").fetchone()[0] == 1


@pytest.fixture
def database(tmp_path):
    path = storage.initialize(tmp_path)
    with closing(ledger.connect_writer(path)) as db:
        db.execute("""
            UPDATE resume SET sha256 = ?, artifact_ref = 'local:sample-resume', confirmed_at = 1
            WHERE id = 'sample-v1'
        """, (SHA256,))
        yield db, path


def enable(db, channel, capability):
    db.execute("""
        UPDATE channel_capability SET enabled = 1, acceptance_ref = 'test:accepted'
        WHERE channel = ? AND capability = ?
    """, (channel, capability))


def frozen_for(db, alias_id):
    alias = db.execute("SELECT * FROM vacancy_alias WHERE id = ?", (alias_id,)).fetchone()
    return dict(channel=alias["channel"], platform_job_id=alias["platform_job_id"],
                resume_id="sample-v1", resume_sha256=SHA256, jd_hash="b" * 64,
                account_ref="test:account", profile_ref="test:profile")


def prepare_attempt(db, version, *, alias_id="jobsdb-cedar", attempt_id="attempt", resolved=True):
    if resolved:
        vacancy_id = db.execute("SELECT vacancy_id FROM vacancy_alias WHERE id = ?", (alias_id,)).fetchone()[0]
        ledger.confirm_identity(db, vacancy_id=vacancy_id, identity_key=f"test:{vacancy_id}",
                                identity_evidence="test:employer-requisition")
    return ledger.open_attempt(db, attempt_id=attempt_id, alias_id=alias_id, version=version,
                               frozen=frozen_for(db, alias_id))


def counts(db):
    return tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                 for table in ("claim", "event", "receipt"))


def test_unresolved_identity_cannot_claim_until_confirmed(database):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    version = scope(db)
    prepare_attempt(db, version, resolved=False)
    call = dict(op_key="first", attempt_id="attempt", action="apply")
    with pytest.raises(ledger.UnresolvedIdentity):
        ledger.claim_stage(db, **call)
    assert counts(db) == (0, 0, 0)
    assert usage(db) == (0, 0, 0, 0)
    ledger.confirm_identity(db, vacancy_id="cedar", identity_key="employer:42", identity_evidence="确认依据")
    assert ledger.claim_stage(db, **call)["stage"] == "FIRST"
    assert usage(db) == (0, 0, 0, 1)
    with pytest.raises(ledger.IdentityConflict):
        ledger.confirm_identity(db, vacancy_id="shio", identity_key="employer:42", identity_evidence="确认依据")
    with pytest.raises(ledger.IdentityConflict):
        ledger.confirm_identity(db, vacancy_id="cedar", identity_key="employer:43", identity_evidence="确认依据")
    with pytest.raises(ledger.LedgerError, match="Unknown vacancy"):
        ledger.confirm_identity(db, vacancy_id="unknown", identity_key="employer:44", identity_evidence="确认依据")
    assert [tuple(row) for row in db.execute("""
        SELECT id, identity_key FROM vacancy WHERE id IN ('cedar', 'shio') ORDER BY id
    """)] == [("cedar", "employer:42"), ("shio", None)]


def record(db, claim_id, kind, platform_ref, *, alias_id="jobsdb-cedar", **extra_proof):
    frozen = frozen_for(db, alias_id)
    proof = {"channel": frozen["channel"], "platform_job_id": frozen["platform_job_id"], **extra_proof}
    return ledger.record_receipt(db, claim_id=claim_id, kind=kind, platform_ref=platform_ref,
                                 proof=proof, observed_at=42)


def test_application_receipt_replays_and_attachment_is_additive(database):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    prepare_attempt(db, scope(db))
    claim = ledger.claim_stage(db, op_key="apply", attempt_id="attempt", action="apply")
    application = record(db, claim["id"], "application", "application:1")
    assert db.execute("SELECT result FROM claim").fetchone()[0] == "EVIDENCED"
    assert db.execute("SELECT count(*) FROM receipt WHERE kind = 'attachment'").fetchone()[0] == 0
    assert counts(db) == (1, 2, 1)
    assert record(db, claim["id"], "application", "application:1") == application
    assert counts(db) == (1, 2, 1)
    attachment = record(db, claim["id"], "attachment", "attachment:1",
                        application_ref="application:1", resume_sha256=SHA256)
    assert [tuple(row) for row in db.execute("SELECT claim_id, kind FROM receipt ORDER BY id")] == [
        (claim["id"], "application"), (claim["id"], "attachment"),
    ]
    assert attachment["id"] != application["id"]
    assert record(db, claim["id"], "attachment", "attachment:1",
                  application_ref="application:1", resume_sha256=SHA256) == attachment
    assert db.execute("SELECT result FROM claim").fetchone()[0] == "EVIDENCED"
    assert counts(db) == (1, 3, 2)
    assert usage(db) == (0, 0, 0, 1)


def test_contact_receipt_resolves_existing_first_after_revocation(database):
    db, _ = database
    enable(db, "boss", "contact_text")
    prepare_attempt(db, scope(db), alias_id="boss-shio")
    claim = ledger.claim_stage(db, op_key="contact", attempt_id="attempt", action="contact")
    assert (claim["stage"], claim["action"], claim["result"]) == ("FIRST", "contact", "UNKNOWN")
    assert scope(db, mode="revoked") == 2
    receipt = record(db, claim["id"], "message", "message:1", alias_id="boss-shio")
    assert receipt["kind"] == "message"
    assert db.execute("SELECT result FROM claim").fetchone()[0] == "EVIDENCED"
    assert counts(db) == (1, 2, 1)
    assert usage(db) == (0, 0, 0, 1)


@pytest.mark.parametrize(("field", "value"), [
    ("resume_sha256", "b" * 64), ("resume_id", "not-applicable"), ("jd_hash", None),
    ("channel", "boss"), ("platform_job_id", "different-job"),
])
def test_open_attempt_rejects_unbound_material_or_target(database, field, value):
    db, _ = database
    version = scope(db)
    frozen = frozen_for(db, "jobsdb-cedar")
    if value is None:
        del frozen[field]
    else:
        frozen[field] = value
    with pytest.raises(ledger.LedgerError):
        ledger.open_attempt(db, attempt_id="attempt", alias_id="jobsdb-cedar", version=version, frozen=frozen)
    assert db.execute("SELECT count(*) FROM attempt").fetchone()[0] == 0


@pytest.mark.parametrize("digest", [None, "a" * 63, "z" * 64])
def test_open_attempt_rejects_invalid_stored_digest(database, digest):
    db, _ = database
    db.execute("UPDATE resume SET sha256 = ? WHERE id = 'sample-v1'", (digest,))
    version = scope(db)
    frozen = frozen_for(db, "jobsdb-cedar") | {"resume_sha256": digest or SHA256}
    with pytest.raises(ledger.LedgerError, match="stored resume SHA-256"):
        ledger.open_attempt(db, attempt_id="attempt", alias_id="jobsdb-cedar", version=version, frozen=frozen)
    assert db.execute("SELECT count(*) FROM attempt").fetchone()[0] == 0


@pytest.mark.parametrize(("identity_key", "identity_evidence"), [
    (" \t", "evidence"), ("employer:42", " \n"), ("employer:42", None),
])
def test_claim_requires_both_identity_fields(database, identity_key, identity_evidence):
    db, _ = database
    enable(db, "boss", "contact_text")
    prepare_attempt(db, scope(db), alias_id="boss-shio", resolved=False)
    with pytest.raises(ledger.UnresolvedIdentity):
        ledger.confirm_identity(db, vacancy_id="shio", identity_key=identity_key, identity_evidence=identity_evidence)
    db.execute("UPDATE vacancy SET identity_key = ?, identity_evidence = ? WHERE id = 'shio'",
               (identity_key, identity_evidence))
    with pytest.raises(ledger.UnresolvedIdentity):
        ledger.claim_stage(db, op_key="contact", attempt_id="attempt", action="contact")
    assert counts(db) == (0, 0, 0)
    assert usage(db) == (0, 0, 0, 0)


def test_disabled_apply_single_denies_both_upload_and_direct_apply(database):
    db, _ = database
    prepare_attempt(db, scope(db))
    with pytest.raises(ledger.MissingPriorStage):
        ledger.claim_stage(db, op_key="apply", attempt_id="attempt", action="apply")
    with pytest.raises(ledger.CapabilityDisabled):
        ledger.claim_stage(db, op_key="upload", attempt_id="attempt", action="upload")
    assert counts(db) == (0, 0, 0)
    assert usage(db) == (0, 0, 0, 0)


def test_final_submit_requires_acknowledged_upload_on_the_same_attempt(database):
    db, path = database
    enable(db, "jobsdb", "apply_single")
    version = scope(db)
    prepare_attempt(db, version)
    upload = ledger.claim_stage(db, op_key="upload", attempt_id="attempt", action="upload")
    assert (upload["stage"], upload["action"], upload["result"]) == ("FIRST", "upload", "UNKNOWN")
    with pytest.raises(ledger.StageAlreadyClaimed) as duplicate:
        ledger.claim_stage(db, op_key="upload-again", attempt_id="attempt", action="upload")
    assert duplicate.value.existing_claim == upload

    with closing(ledger.connect_writer(path)) as restarted:
        with pytest.raises(ledger.MissingPriorStage):
            ledger.claim_stage(restarted, op_key="submit", attempt_id="attempt", action="apply")
        assert usage(restarted) == (0, 0, 0, 1)
        assert counts(restarted) == (1, 1, 0)
        record(restarted, upload["id"], "upload_ack", "upload:1")
        prepare_attempt(restarted, version, attempt_id="another-attempt")
        with pytest.raises(ledger.StageAlreadyClaimed) as another:
            ledger.claim_stage(restarted, op_key="borrow-ack", attempt_id="another-attempt", action="apply")
        assert (another.value.existing_claim["id"], another.value.existing_claim["result"]) == ("upload", "EVIDENCED")
        final = ledger.claim_stage(restarted, op_key="submit", attempt_id="attempt", action="apply")
        assert (final["stage"], final["action"], final["result"]) == ("FINAL_SUBMIT", "apply", "UNKNOWN")
        assert usage(restarted) == (0, 0, 0, 2)
        assert counts(restarted) == (2, 3, 1)


def test_same_vacancy_has_one_first_across_channels_and_versions(database):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    enable(db, "boss", "contact_text")
    db.execute("UPDATE vacancy_alias SET vacancy_id = 'cedar' WHERE id = 'boss-shio'")
    version = scope(db)
    prepare_attempt(db, version)
    prepare_attempt(db, version, alias_id="boss-shio", attempt_id="boss-attempt")
    winner = ledger.claim_stage(db, op_key="winner", attempt_id="attempt", action="apply")
    with pytest.raises(ledger.StageAlreadyClaimed) as loser:
        ledger.claim_stage(db, op_key="loser", attempt_id="boss-attempt", action="contact")
    assert loser.value.existing_claim == winner
    version = scope(db)
    prepare_attempt(db, version, alias_id="boss-shio", attempt_id="renewed")
    with pytest.raises(ledger.StageAlreadyClaimed) as renewed:
        ledger.claim_stage(db, op_key="renewed", attempt_id="renewed", action="contact")
    assert renewed.value.existing_claim == winner
    assert [row[0] for row in db.execute("SELECT op_key FROM event")] == ["winner"]
    assert counts(db) == (1, 1, 0)
    assert usage(db) == (0, 0, 0, 1)


def test_claim_operation_conflict_differs_from_already_claimed(database):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    prepare_attempt(db, scope(db))
    request = dict(op_key="same-key", attempt_id="attempt", action="apply")
    claim = ledger.claim_stage(db, **request)
    with pytest.raises(ledger.StageAlreadyClaimed) as same:
        ledger.claim_stage(db, **request)
    assert same.value.existing_claim == claim
    with pytest.raises(ledger.OperationConflict):
        ledger.claim_stage(db, **(request | {"action": "upload"}))
    with pytest.raises(ledger.StageAlreadyClaimed) as different:
        ledger.claim_stage(db, **(request | {"op_key": "different-key"}))
    assert different.value.existing_claim == claim
    with pytest.raises(ledger.OperationConflict):
        ledger.reserve_budget(db, op_key="same-key", version=1, tokens=1)
    assert counts(db) == (1, 1, 0)
    assert usage(db) == (0, 0, 0, 1)


@pytest.mark.parametrize("bottleneck", DIMENSIONS)
def test_single_budget_bottleneck_under_real_write_lock_contention(database, bottleneck):
    db, path = database
    initial = (2, 3, 4, 1)
    capacities = CAPS | {bottleneck: initial[DIMENSIONS.index(bottleneck)] + 1}
    version = scope(db, caps=capacities)
    enable(db, "jobsdb", "apply_single")
    prepare_attempt(db, version, alias_id="jobsdb-naze", attempt_id="seed")
    ledger.reserve_budget(db, op_key="seed-read", version=version, candidates=2, tokens=3, seconds=4)
    ledger.claim_stage(db, op_key="seed-claim", attempt_id="seed", action="apply")
    assert usage(db) == initial

    def reserve(conn, key):
        if bottleneck == "outbound":
            return ledger.claim_stage(conn, op_key=key, attempt_id=key, action="apply")
        return ledger.reserve_budget(conn, op_key=key, version=version, candidates=1, tokens=1, seconds=1)

    if bottleneck == "outbound":
        prepare_attempt(db, version, attempt_id="winner")
        prepare_attempt(db, version, alias_id="jobsdb-field", attempt_id="loser")

    holding_lock, release_lock, retry_started = Event(), Event(), Event()
    commit_wait = []

    def winner():
        def before_commit(sql):
            if sql == "COMMIT":
                holding_lock.set()
                commit_wait.append(release_lock.wait(10))

        with closing(ledger.connect_writer(path)) as conn:
            conn.set_trace_callback(before_commit)
            return reserve(conn, "winner")

    def loser():
        assert holding_lock.wait(10)
        with closing(ledger.connect_writer(path)) as conn:
            conn.execute("PRAGMA busy_timeout = 50")
            with pytest.raises(sqlite3.OperationalError) as busy:
                reserve(conn, "loser")
            assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            assert not conn.in_transaction

            conn.execute("PRAGMA busy_timeout = 3000")

            def before_begin(sql):
                if sql == "BEGIN IMMEDIATE":
                    retry_started.set()

            conn.set_trace_callback(before_begin)
            with pytest.raises(ledger.BudgetExhausted):
                reserve(conn, "loser")
            assert not conn.in_transaction
            return busy.value.sqlite_errorcode

    with ThreadPoolExecutor(max_workers=2) as workers:
        winning = workers.submit(winner)
        losing = workers.submit(loser)
        try:
            assert retry_started.wait(10)
            assert not winning.done()
        finally:
            release_lock.set()
        result = winning.result(timeout=10)
        assert result.get("op_key", result.get("id")) == "winner"
        assert losing.result(timeout=10) == 5  # SQLITE_BUSY on the first BEGIN IMMEDIATE.
    assert commit_wait == [True]

    expected = (2, 3, 4, 2) if bottleneck == "outbound" else (3, 4, 5, 1)
    with closing(storage.connect(path, read_only=True)) as reopened:
        assert usage(reopened) == expected
        assert [row[0] for row in reopened.execute("SELECT op_key FROM event ORDER BY id")] == [
            "seed-read", "seed-claim", "winner",
        ]
        claim_ids = [row[0] for row in reopened.execute("SELECT id FROM claim ORDER BY id")]
        assert claim_ids == (["seed-claim", "winner"] if bottleneck == "outbound" else ["seed-claim"])


def test_exhausted_claim_rolls_back_rows_already_inserted(database):
    db, path = database
    enable(db, "jobsdb", "apply_single")
    prepare_attempt(db, scope(db, caps=CAPS | {"outbound": 0}))
    before = usage(db)
    before_debit = []

    def trace(sql):
        if sql.lstrip().startswith("UPDATE budget_usage AS u"):
            before_debit.append((counts(db), usage(db)))

    db.set_trace_callback(trace)
    try:
        with pytest.raises(ledger.BudgetExhausted):
            ledger.claim_stage(db, op_key="exhausted", attempt_id="attempt", action="apply")
    finally:
        db.set_trace_callback(None)
    assert before_debit == [((1, 1, 0), before)]
    with closing(storage.connect(path, read_only=True)) as reopened:
        assert counts(reopened) == (0, 0, 0)
        assert usage(reopened) == before == (0, 0, 0, 0)


@pytest.mark.parametrize("change", [
    {"application_ref": "application:other"}, {"resume_sha256": "c" * 64},
    {"channel": "boss"}, {"platform_job_id": "different-job"},
])
def test_invalid_attachment_keeps_existing_application_and_adds_no_receipt(database, change):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    prepare_attempt(db, scope(db))
    claim = ledger.claim_stage(db, op_key="apply", attempt_id="attempt", action="apply")
    application = record(db, claim["id"], "application", "application:1")
    proof = {"application_ref": "application:1", "resume_sha256": SHA256} | change
    with pytest.raises(ledger.LedgerError):
        record(db, claim["id"], "attachment", "attachment:1", **proof)
    assert [dict(row) for row in db.execute("SELECT * FROM receipt")] == [application]
    assert db.execute("SELECT result FROM claim").fetchone()[0] == "EVIDENCED"
    assert counts(db) == (1, 2, 1)
    assert usage(db) == (0, 0, 0, 1)


def test_attachment_without_application_does_not_resolve_claim(database):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    prepare_attempt(db, scope(db))
    claim = ledger.claim_stage(db, op_key="apply", attempt_id="attempt", action="apply")
    with pytest.raises(ledger.LedgerError, match="this claim's application"):
        record(db, claim["id"], "attachment", "attachment:1",
               application_ref="application:1", resume_sha256=SHA256)
    assert dict(db.execute("SELECT * FROM claim").fetchone()) == claim
    assert counts(db) == (1, 1, 0)
    assert usage(db) == (0, 0, 0, 1)


def test_receipt_conflicts_for_either_key_or_two_different_records(database):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    version = scope(db)
    prepare_attempt(db, version, attempt_id="cedar")
    prepare_attempt(db, version, attempt_id="field", alias_id="jobsdb-field")
    primary = ledger.claim_stage(db, op_key="apply-cedar", attempt_id="cedar", action="apply")
    secondary = ledger.claim_stage(db, op_key="apply-field", attempt_id="field", action="apply")
    first = record(db, primary["id"], "application", "application:1")
    for claim, platform_ref, alias_id, proof in (
        (primary, "application:1", "jobsdb-cedar", {"changed": "proof"}),
        (primary, "unused-ref", "jobsdb-cedar", {}),
        (secondary, "application:1", "jobsdb-field", {}),
    ):
        with pytest.raises(ledger.ReceiptConflict):
            record(db, claim["id"], "application", platform_ref, alias_id=alias_id, **proof)
        assert counts(db) == (2, 3, 1)
        assert dict(db.execute("SELECT * FROM receipt").fetchone()) == first
    assert db.execute("SELECT result FROM claim WHERE id = ?", (secondary["id"],)).fetchone()[0] == "UNKNOWN"
    second = record(db, secondary["id"], "application", "application:2", alias_id="jobsdb-field")
    with pytest.raises(ledger.ReceiptConflict):
        record(db, primary["id"], "application", "application:2")
    assert [dict(row) for row in db.execute("SELECT * FROM receipt ORDER BY id")] == [first, second]
    assert counts(db) == (2, 4, 2)
    assert usage(db) == (0, 0, 0, 2)


def test_jobsdb_cannot_use_cv_claim_for_attachment(database):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    prepare_attempt(db, scope(db))
    with pytest.raises(ledger.LedgerError, match="Unsupported claim action"):
        ledger.claim_stage(db, op_key="send-cv", attempt_id="attempt", action="send_cv")
    assert counts(db) == (0, 0, 0)

    db.execute("""
        INSERT INTO claim (id, attempt_id, vacancy_id, stage, action, claimed_at)
        VALUES ('forged', 'attempt', 'cedar', 'CV', 'send_cv', 1)
    """)
    with pytest.raises(ledger.LedgerError, match="Receipt kind does not match"):
        record(db, "forged", "attachment", "attachment:1", application_ref="application:1", resume_sha256=SHA256)
    assert counts(db) == (1, 0, 0)
    assert db.execute("SELECT result FROM claim").fetchone()[0] == "UNKNOWN"
    assert usage(db) == (0, 0, 0, 0)


def test_scope_version_is_appended_and_keeps_usage(database):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    first = scope(db)
    old_scope = dict(db.execute("SELECT * FROM scope_version").fetchone())
    prepare_attempt(db, first)
    reservation = ledger.reserve_budget(db, op_key="read", version=first, candidates=2, tokens=3, seconds=4)
    second = scope(db)
    assert (first, second) == (1, 2)
    assert dict(db.execute("SELECT * FROM scope_version WHERE version = 1").fetchone()) == old_scope
    assert [row[0] for row in db.execute("SELECT version FROM scope_version ORDER BY version")] == [first, second]
    with pytest.raises(ledger.ScopeUnavailable):
        ledger.claim_stage(db, op_key="stale-claim", attempt_id="attempt", action="apply")
    with pytest.raises(ledger.ScopeUnavailable):
        ledger.reserve_budget(db, op_key="stale-reservation", version=first, candidates=1)
    assert ledger.reserve_budget(db, op_key="read", version=first, candidates=2, tokens=3, seconds=4) == reservation
    with pytest.raises(ledger.OperationConflict):
        ledger.reserve_budget(db, op_key="read", version=second, candidates=2, tokens=3, seconds=4)
    assert usage(db) == (2, 3, 4, 0)
    assert counts(db) == (0, 1, 0)


@pytest.mark.parametrize(("mode", "expires_at"), [("paused", None), ("revoked", None), ("active", 1)])
def test_inactive_latest_scope_rejects_reservation_and_claim(database, mode, expires_at):
    db, _ = database
    enable(db, "jobsdb", "apply_single")
    first = scope(db)
    prepare_attempt(db, first)
    ledger.reserve_budget(db, op_key="prior-read", version=first, candidates=2, tokens=3, seconds=4)
    inactive = scope(db, mode=mode, expires_at=expires_at)
    with pytest.raises(ledger.ScopeUnavailable):
        prepare_attempt(db, inactive, attempt_id="inactive-attempt")
    # Inject an existing attempt so the claim checks hit this version's mode or expiry.
    db.execute("""
        INSERT INTO attempt (id, vacancy_id, alias_id, channel, version, frozen_json, started_at)
        SELECT 'inactive-attempt', vacancy_id, alias_id, channel, ?, frozen_json, started_at
        FROM attempt WHERE id = 'attempt'
    """, (inactive,))
    with pytest.raises(ledger.ScopeUnavailable):
        ledger.reserve_budget(db, op_key="read", version=inactive, candidates=1)
    with pytest.raises(ledger.ScopeUnavailable):
        ledger.claim_stage(db, op_key="apply", attempt_id="inactive-attempt", action="apply")
    assert inactive == 2
    assert counts(db) == (0, 1, 0)
    assert usage(db) == (2, 3, 4, 0)


@pytest.mark.parametrize("change", [
    {"mode": "unknown"}, {"rules": []}, {"rules": {"invalid": float("nan")}},
    {"caps": CAPS | {"outbound": -1}}, {"caps": CAPS | {"seconds": 0.5}},
])
def test_authorize_rejects_invalid_scope(database, change):
    db, _ = database
    request = dict(mode="active", expires_at=int(time.time()) + 3600, resume_id="sample-v1", rules={}, caps=CAPS)
    with pytest.raises(ledger.LedgerError):
        ledger.authorize_scope(db, **(request | change))
    assert db.execute("SELECT count(*) FROM scope_version").fetchone()[0] == 0


def test_budget_caller_cannot_supply_outbound(database):
    db, _ = database
    assert db.autocommit is True
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 3000
    assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
    with pytest.raises(ledger.LedgerError, match="reserved by claim_stage"):
        ledger.reserve_budget(db, op_key="read", version=scope(db), outbound=1)
    assert counts(db) == (0, 0, 0)
    assert usage(db) == (0, 0, 0, 0)
