"""Local ledger writes. Each entry point owns its SQLite transaction."""

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .storage import connect


class LedgerError(ValueError):
    """A request was rejected by the ledger."""


class ScopeUnavailable(LedgerError):
    pass


class OperationConflict(LedgerError):
    pass


class BudgetExhausted(LedgerError):
    pass


class IdentityConflict(LedgerError):
    pass


class UnresolvedIdentity(LedgerError):
    pass


class CapabilityDisabled(LedgerError):
    pass


class MissingPriorStage(LedgerError):
    pass


class StageAlreadyClaimed(LedgerError):
    def __init__(self, existing_claim):
        self.existing_claim = dict(existing_claim)
        super().__init__(f"Stage {existing_claim['stage']} already claimed for {existing_claim['vacancy_id']}")


class ReceiptConflict(LedgerError):
    pass


_DIMENSIONS = ("candidates", "tokens", "seconds", "outbound")
_FROZEN_FIELDS = ("platform_job_id", "channel", "resume_id", "resume_sha256", "jd_hash",
                  "account_ref", "profile_ref")
_ACTION_CAPABILITIES = {"upload": "apply_single", "apply": "apply_single", "contact": "contact_text"}
_ACTION_RECEIPTS = {"upload": ("upload_ack",), "apply": ("application", "attachment"), "contact": ("message",)}
_DEBIT_BUDGET = """
    UPDATE budget_usage AS u
    SET candidates = candidates + :candidates, tokens = tokens + :tokens,
        seconds = seconds + :seconds, outbound = outbound + :outbound
    WHERE u.id = 1 AND min(:candidates, :tokens, :seconds, :outbound) >= 0
      AND EXISTS (
        SELECT 1 FROM scope_version v
        WHERE v.version = :version AND v.version = (SELECT max(version) FROM scope_version)
          AND v.mode = 'active' AND v.expires_at > unixepoch()
          AND :candidates <= v.cap_candidates - u.candidates
          AND :tokens <= v.cap_tokens - u.tokens
          AND :seconds <= v.cap_seconds - u.seconds
          AND :outbound <= v.cap_outbound - u.outbound
      )
"""


def connect_writer(path: Path) -> sqlite3.Connection:
    conn = connect(path.expanduser().resolve())
    conn.execute("PRAGMA synchronous = FULL")
    return conn


@contextmanager
def _write_transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _json_object(value):
    if not isinstance(value, dict):
        raise LedgerError("Expected a JSON object")
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise LedgerError("Expected a serializable JSON object") from error


def _validate_amounts(amounts):
    if set(amounts) != set(_DIMENSIONS) or any(
        type(value) is not int or not 0 <= value <= 2**63 - 1 for value in amounts.values()
    ):
        raise LedgerError("Budget requires four nonnegative SQLite integers")


def _active_scope(conn, version):
    scope = conn.execute("SELECT * FROM scope_version ORDER BY version DESC LIMIT 1").fetchone()
    if (type(version) is not int or scope is None or scope["version"] != version
            or scope["mode"] != "active" or scope["expires_at"] <= int(time.time())):
        raise ScopeUnavailable("The scope version must be latest, active and unexpired")
    return scope


def _event_for_operation(conn, op_key):
    return conn.execute("SELECT * FROM event WHERE op_key = ?", (op_key,)).fetchone()


def _insert_event(conn, *, op_key, kind, version, body, at, vacancy_id=None):
    return conn.execute("""
        INSERT INTO event (op_key, kind, vacancy_id, version, body_json, at)
        VALUES (?, ?, ?, ?, ?, ?) RETURNING *
    """, (op_key, kind, vacancy_id, version, _json_object(body), at)).fetchone()


def _debit_budget(conn, version, amounts):
    conn.execute(_DEBIT_BUDGET, {"version": version, **amounts})
    if conn.execute("SELECT changes()").fetchone()[0] != 1:
        raise BudgetExhausted(f"Insufficient budget for scope version {version}")


def authorize_scope(conn, *, mode, expires_at, resume_id, rules, caps) -> int:
    if mode not in ("active", "paused", "revoked"):
        raise LedgerError("Invalid scope mode")
    if type(expires_at) is not int:
        raise LedgerError("Scope expiry must be an integer Unix timestamp")
    rules_json = _json_object(rules)
    _validate_amounts(caps)
    with _write_transaction(conn):
        version = conn.execute("SELECT coalesce(max(version), 0) + 1 FROM scope_version").fetchone()[0]
        conn.execute("""
            INSERT INTO scope_version (version, mode, created_at, expires_at, resume_id, rules_json,
                                       cap_candidates, cap_tokens, cap_seconds, cap_outbound)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (version, mode, int(time.time()), expires_at, resume_id, rules_json,
              *(caps[name] for name in _DIMENSIONS)))
    return version


def confirm_identity(conn, *, vacancy_id, identity_key, identity_evidence) -> None:
    if not _nonblank(identity_key) or not _nonblank(identity_evidence):
        raise UnresolvedIdentity("Identity requires a nonblank key and evidence")
    with _write_transaction(conn):
        vacancy = conn.execute("SELECT identity_key FROM vacancy WHERE id = ?", (vacancy_id,)).fetchone()
        if vacancy is None:
            raise LedgerError(f"Unknown vacancy: {vacancy_id}")
        if _nonblank(vacancy["identity_key"]) and vacancy["identity_key"] != identity_key:
            raise IdentityConflict(f"Vacancy already has a different identity: {vacancy_id}")
        owner = conn.execute("SELECT id FROM vacancy WHERE identity_key = ?", (identity_key,)).fetchone()
        if owner is not None and owner["id"] != vacancy_id:
            raise IdentityConflict(f"Identity already belongs to vacancy: {owner['id']}")
        conn.execute("UPDATE vacancy SET identity_key = ?, identity_evidence = ? WHERE id = ?",
                     (identity_key, identity_evidence, vacancy_id))


def reserve_budget(conn, *, op_key, version, candidates=0, tokens=0, seconds=0, outbound=0) -> dict:
    """Reserve read budgets and return the event. A replay returns the original event."""
    if not _nonblank(op_key):
        raise LedgerError("Operation key is required")
    amounts = dict(candidates=candidates, tokens=tokens, seconds=seconds, outbound=outbound)
    with _write_transaction(conn):
        previous = _event_for_operation(conn, op_key)
        if previous is not None:
            if (previous["kind"] == "budget_reserved" and type(version) is int
                    and previous["version"] == version and all(type(value) is int for value in amounts.values())
                    and json.loads(previous["body_json"]) == amounts):
                return dict(previous)
            raise OperationConflict(f"Operation key already used: {op_key}")
        _validate_amounts(amounts)
        if outbound:
            raise LedgerError("Outbound budget is reserved by claim_stage")
        _active_scope(conn, version)
        event = _insert_event(conn, op_key=op_key, kind="budget_reserved", version=version,
                              body=amounts, at=int(time.time()))
        _debit_budget(conn, version, amounts)
    return dict(event)


def open_attempt(conn, *, attempt_id, alias_id, version, frozen) -> dict:
    if not _nonblank(attempt_id):
        raise LedgerError("Attempt ID is required")
    frozen_json = _json_object(frozen)
    if any(not _nonblank(frozen.get(field)) for field in _FROZEN_FIELDS):
        raise LedgerError("Attempt snapshot requires all seven bindings")
    with _write_transaction(conn):
        scope = _active_scope(conn, version)
        alias = conn.execute("""
            SELECT vacancy_id, channel, platform_job_id FROM vacancy_alias WHERE id = ?
        """, (alias_id,)).fetchone()
        if alias is None:
            raise LedgerError(f"Unknown alias: {alias_id}")
        if frozen["channel"] != alias["channel"] or frozen["platform_job_id"] != alias["platform_job_id"]:
            raise LedgerError("Attempt target differs from the alias")
        if frozen["resume_id"] != scope["resume_id"]:
            raise LedgerError("Attempt resume differs from the scope resume")
        digest = conn.execute("SELECT sha256 FROM resume WHERE id = ?", (scope["resume_id"],)).fetchone()[0]
        if not digest or not re.fullmatch(r"[0-9a-fA-F]{64}", digest) or digest != frozen["resume_sha256"]:
            raise LedgerError("Attempt digest differs from the stored resume SHA-256 or the digest is invalid")
        attempt = conn.execute("""
            INSERT INTO attempt (id, vacancy_id, alias_id, channel, version, frozen_json, started_at)
            VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *
        """, (attempt_id, alias["vacancy_id"], alias_id, alias["channel"], version, frozen_json,
              int(time.time()))).fetchone()
    return dict(attempt)


def _prior_upload(conn, attempt_id):
    return conn.execute("""
        SELECT id FROM claim WHERE attempt_id = ? AND stage = 'FIRST' AND action = 'upload'
    """, (attempt_id,)).fetchone()


def claim_stage(conn, *, op_key, attempt_id, action) -> dict:
    """Return a newly committed claim. Every replay of a claim raises without granting permission."""
    if not _nonblank(op_key):
        raise LedgerError("Operation key is required")
    with _write_transaction(conn):
        previous = _event_for_operation(conn, op_key)
        if previous is not None:
            if previous["kind"] == "claim":
                claimed = conn.execute("SELECT * FROM claim WHERE id = ?", (op_key,)).fetchone()
                if claimed is not None and claimed["attempt_id"] == attempt_id and claimed["action"] == action:
                    raise StageAlreadyClaimed(claimed)
            raise OperationConflict(f"Operation key already used: {op_key}")

        attempt = conn.execute("SELECT * FROM attempt WHERE id = ?", (attempt_id,)).fetchone()
        if attempt is None:
            raise LedgerError(f"Unknown attempt: {attempt_id}")
        version = attempt["version"]
        _active_scope(conn, version)
        capability = _ACTION_CAPABILITIES.get(action)
        if capability is None:
            raise LedgerError(f"Unsupported claim action: {action}")
        acceptance = conn.execute("""
            SELECT acceptance_ref FROM channel_capability
            WHERE channel = ? AND capability = ? AND enabled = 1
        """, (attempt["channel"], capability)).fetchone()
        if acceptance is None or not _nonblank(acceptance["acceptance_ref"]):
            if action == "apply" and _prior_upload(conn, attempt_id) is None:
                raise MissingPriorStage("Direct apply requires an explicitly accepted apply_single capability")
            raise CapabilityDisabled(f"{attempt['channel']} capability disabled: {capability}")

        vacancy_id = attempt["vacancy_id"]
        vacancy = conn.execute("""
            SELECT identity_key, identity_evidence FROM vacancy WHERE id = ?
        """, (vacancy_id,)).fetchone()
        if not _nonblank(vacancy["identity_key"]) or not _nonblank(vacancy["identity_evidence"]):
            raise UnresolvedIdentity(f"Vacancy identity is unresolved: {vacancy_id}")

        stage = "FIRST"
        if action == "apply":
            upload = _prior_upload(conn, attempt_id)
            if upload is not None:
                ack = conn.execute("""
                    SELECT 1 FROM receipt WHERE claim_id = ? AND kind = 'upload_ack'
                """, (upload["id"],)).fetchone()
                if ack is None:
                    raise MissingPriorStage("Final submission requires this attempt's upload receipt")
                stage = "FINAL_SUBMIT"

        claimed = conn.execute("SELECT * FROM claim WHERE vacancy_id = ? AND stage = ?",
                               (vacancy_id, stage)).fetchone()
        if claimed is not None:
            raise StageAlreadyClaimed(claimed)

        at = int(time.time())
        amounts = dict(candidates=0, tokens=0, seconds=0, outbound=1)
        _insert_event(conn, op_key=op_key, kind="claim", vacancy_id=vacancy_id, version=version, at=at,
                      body={**amounts, "attempt_id": attempt_id, "claim_id": op_key, "stage": stage,
                            "action": action})
        claim = conn.execute("""
            INSERT INTO claim (id, attempt_id, vacancy_id, stage, action, result, claimed_at)
            VALUES (?, ?, ?, ?, ?, 'UNKNOWN', ?) RETURNING *
        """, (op_key, attempt_id, vacancy_id, stage, action, at)).fetchone()
        _debit_budget(conn, version, amounts)
    return dict(claim)


def record_receipt(conn, *, claim_id, kind, platform_ref, proof, observed_at) -> dict:
    """Append a bound receipt, or return the original record on an exact replay."""
    with _write_transaction(conn):
        existing = conn.execute("""
            SELECT r.* FROM receipt AS r
            WHERE r.kind = ? AND (r.claim_id = ? OR (r.platform_ref = ? AND r.channel = (
                SELECT a.channel FROM claim AS c JOIN attempt AS a ON a.id = c.attempt_id WHERE c.id = ?
            )))
        """, (kind, claim_id, platform_ref, claim_id)).fetchall()
        try:
            proof_json = _json_object(proof)
        except LedgerError as error:
            if existing:
                raise ReceiptConflict("An existing receipt has different proof") from error
            raise
        if existing:
            prior = existing[0]
            if (len(existing) == 1 and prior["claim_id"] == claim_id and prior["platform_ref"] == platform_ref
                    and prior["proof_json"] == proof_json and type(observed_at) is int
                    and prior["observed_at"] == observed_at):
                return dict(prior)
            raise ReceiptConflict("Receipt key already belongs to different evidence")

        claim = conn.execute("""
            SELECT c.*, a.channel, a.version, a.frozen_json
            FROM claim AS c JOIN attempt AS a ON a.id = c.attempt_id WHERE c.id = ?
        """, (claim_id,)).fetchone()
        if claim is None:
            raise LedgerError(f"Unknown claim: {claim_id}")
        if kind not in _ACTION_RECEIPTS.get(claim["action"], ()):
            raise LedgerError("Receipt kind does not match the claim action")
        if kind != "attachment" and claim["result"] != "UNKNOWN":
            raise LedgerError("Claim already has evidence")
        if not _nonblank(platform_ref) or type(observed_at) is not int:
            raise LedgerError("Receipt requires a platform reference and an integer observation time")

        frozen = json.loads(claim["frozen_json"])
        if proof.get("channel") != frozen["channel"] or proof.get("platform_job_id") != frozen["platform_job_id"]:
            raise LedgerError("Receipt target differs from the attempt")
        if kind == "attachment":
            application = conn.execute("""
                SELECT platform_ref FROM receipt WHERE claim_id = ? AND kind = 'application'
            """, (claim_id,)).fetchone()
            if (application is None or proof.get("application_ref") != application["platform_ref"]
                    or proof.get("resume_sha256") != frozen["resume_sha256"]):
                raise LedgerError("Attachment must match this claim's application and frozen resume")

        receipt = conn.execute("""
            INSERT INTO receipt (claim_id, attempt_id, channel, kind, platform_ref, proof_json, observed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *
        """, (claim_id, claim["attempt_id"], claim["channel"], kind, platform_ref, proof_json, observed_at)).fetchone()
        if kind != "attachment":
            conn.execute("UPDATE claim SET result = 'EVIDENCED' WHERE id = ?", (claim_id,))
        _insert_event(conn, op_key=f"receipt:{uuid4().hex}", kind="receipt", vacancy_id=claim["vacancy_id"],
                      version=claim["version"], body={"receipt_id": receipt["id"], "claim_id": claim_id},
                      at=int(time.time()))
    return dict(receipt)
