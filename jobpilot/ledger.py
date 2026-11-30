"""Local authorization, per-job claims, evidence and read-only status."""

import json
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .storage import connect


class LedgerError(ValueError):
    """A request was rejected by the ledger."""


class InvalidRequest(LedgerError):
    pass


class MaterialMismatch(LedgerError):
    pass


class AuthorizationUnavailable(LedgerError):
    pass


class MissingUploadEvidence(LedgerError):
    pass


class AlreadyClaimed(LedgerError):
    pass


class DebitFailed(LedgerError):
    pass


class ClaimMissing(LedgerError):
    pass


class EvidenceConflict(LedgerError):
    pass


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


def _require_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise InvalidRequest(f"{name} must be a nonblank string")


def _require_integer(value, name):
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise InvalidRequest(f"{name} must be a SQLite integer")


def _claim_key(platform, platform_job_id, step):
    _require_text(platform, "platform")
    _require_text(platform_job_id, "platform_job_id")
    if step not in ("upload", "apply"):
        raise InvalidRequest("step must be upload or apply")
    return platform, platform_job_id, step


def set_authorization(conn, *, platform, action, max_outbound, expires_at):
    """Set this action's cap and expiry, preserving lifetime usage."""
    _require_text(platform, "platform")
    _require_text(action, "action")
    _require_integer(max_outbound, "max_outbound")
    _require_integer(expires_at, "expires_at")
    if max_outbound < 0:
        raise InvalidRequest("max_outbound must be nonnegative")
    with _write_transaction(conn):
        conn.execute("""
            INSERT INTO authorization (platform, action, max_outbound, expires_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (platform, action) DO UPDATE SET
                max_outbound = excluded.max_outbound, expires_at = excluded.expires_at
        """, (platform, action, max_outbound, expires_at))


def claim_step(conn, *, platform, platform_job_id, step, material_sha256, now=None):
    """Commit one action right. A rejected call spends nothing."""
    key = _claim_key(platform, platform_job_id, step)
    if not isinstance(material_sha256, str) or not re.fullmatch("[0-9a-fA-F]{64}", material_sha256):
        raise InvalidRequest("material_sha256 must be a 64-digit hexadecimal fingerprint")
    with _write_transaction(conn):
        now = int(time.time()) if now is None else now
        _require_integer(now, "now")
        attempt = conn.execute("""
            SELECT material_sha256 FROM attempt WHERE platform = ? AND platform_job_id = ?
        """, (platform, platform_job_id)).fetchone()
        if attempt is not None and attempt["material_sha256"] != material_sha256:
            raise MaterialMismatch("Material differs from the existing attempt")

        authorized = conn.execute("""
            SELECT 1 FROM authorization WHERE platform = ? AND action = ?
                AND used_outbound < max_outbound AND expires_at > ?
        """, (platform, step, now)).fetchone()
        if authorized is None:
            raise AuthorizationUnavailable("Authorization is missing, exhausted or expired")
        if step == "apply":
            upload = conn.execute("""
                SELECT 1 FROM claim WHERE platform = ? AND platform_job_id = ?
                    AND step = 'upload' AND evidence_json IS NOT NULL
            """, (platform, platform_job_id)).fetchone()
            if upload is None:
                raise MissingUploadEvidence("Apply requires upload evidence for this job")

        if attempt is None:
            conn.execute("""
                INSERT INTO attempt (platform, platform_job_id, material_sha256, created_at)
                VALUES (?, ?, ?, ?)
            """, (platform, platform_job_id, material_sha256, now))
        claim = conn.execute("""
            INSERT INTO claim (platform, platform_job_id, step, claimed_at) VALUES (?, ?, ?, ?)
            ON CONFLICT (platform, platform_job_id, step) DO NOTHING RETURNING *
        """, (*key, now)).fetchone()
        if claim is None:
            raise AlreadyClaimed("This step has already been claimed for this job")
        conn.execute("""
            UPDATE authorization SET used_outbound = used_outbound + 1
            WHERE platform = ? AND action = ? AND used_outbound < max_outbound AND expires_at > ?
        """, (platform, step, now))
        if conn.execute("SELECT changes()").fetchone()[0] != 1:
            raise DebitFailed("Could not debit this authorization")
    return dict(claim)


def _encode_evidence(evidence):
    if not isinstance(evidence, dict):
        raise InvalidRequest("evidence must be a JSON object")
    _require_text(evidence.get("platform_ref"), "platform_ref")
    try:
        encoded = json.dumps(evidence, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise InvalidRequest("evidence must be a JSON object") from error
    if json.loads(encoded) != evidence:
        raise InvalidRequest("evidence must contain JSON values")
    return encoded


def has_evidence_ref(conn, platform, platform_ref):
    return conn.execute("""
        SELECT 1 FROM claim WHERE platform = ? AND evidence_json IS NOT NULL
            AND json_extract(evidence_json, '$.platform_ref') = ?
    """, (platform, platform_ref)).fetchone() is not None


def record_evidence(conn, *, platform, platform_job_id, step, evidence, now=None):
    """Confirm an existing claim once. Identical evidence returns the original row."""
    key = _claim_key(platform, platform_job_id, step)
    encoded = _encode_evidence(evidence)
    with _write_transaction(conn):
        claim = conn.execute("""
            SELECT * FROM claim WHERE platform = ? AND platform_job_id = ? AND step = ?
        """, key).fetchone()
        if claim is None:
            raise ClaimMissing("Evidence needs an existing claim")
        if claim["evidence_json"] is not None:
            if _encode_evidence(json.loads(claim["evidence_json"])) != encoded:
                raise EvidenceConflict("This claim already has different evidence")
            return dict(claim)

        if has_evidence_ref(conn, platform, evidence["platform_ref"]):
            raise EvidenceConflict("Platform reference already belongs to another claim")
        try:
            confirmed = conn.execute("""
                UPDATE claim SET evidence_json = ? WHERE platform = ? AND platform_job_id = ?
                    AND step = ? AND evidence_json IS NULL RETURNING *
            """, (encoded, *key)).fetchone()
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            raise EvidenceConflict("Platform reference already belongs to another claim") from error
    return dict(confirmed)


def open_attempt(conn, *, platform, platform_job_id, material_sha256, now=None) -> int | None:
    """Return None when a previous delivery already reached the platform."""
    _require_text(platform, "platform")
    _require_text(platform_job_id, "platform_job_id")
    if not isinstance(material_sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", material_sha256):
        raise InvalidRequest("Invalid material_sha256")
    with _write_transaction(conn):
        row = conn.execute("""
            INSERT INTO delivery_attempt (platform, platform_job_id, material_sha256, state, started_at)
            SELECT ?, ?, ?, 'running', coalesce(?, unixepoch())
            WHERE NOT EXISTS (SELECT 1 FROM delivery_attempt
                WHERE platform = ? AND platform_job_id = ? AND state = 'delivered')
            RETURNING id
        """, (platform, platform_job_id, material_sha256, now, platform, platform_job_id)).fetchone()
        return row["id"] if row else None


def finish_attempt(conn, attempt_id, *, state, stage=None, reason=None, detail=None, now=None):
    if state not in ("delivered", "failed"):
        raise InvalidRequest("Expected a terminal state")
    if state == "failed":
        if stage not in ("materials", "submit", "reconcile"):
            raise InvalidRequest("Failure needs a stage")
        _require_text(reason, "reason")
    elif stage is not None or reason is not None:
        raise InvalidRequest("A delivered attempt has no failure stage or reason")
    if detail is not None and not isinstance(detail, dict):
        raise InvalidRequest("detail must be a JSON object")
    encoded = None if detail is None else json.dumps(detail, ensure_ascii=False, sort_keys=True, allow_nan=False)
    with _write_transaction(conn):
        row = conn.execute("SELECT * FROM delivery_attempt WHERE id = ?", (attempt_id,)).fetchone()
        if row is None:
            raise InvalidRequest("Unknown delivery attempt")
        if row["state"] != "running":
            stored = row["detail_json"]
            if stored is not None:
                stored = json.dumps(json.loads(stored), ensure_ascii=False, sort_keys=True, allow_nan=False)
            if (row["state"], row["stage"], row["reason"], stored) != (state, stage, reason, encoded):
                raise EvidenceConflict("Delivery attempt already has a different outcome")
            return
        conn.execute("""
            UPDATE delivery_attempt SET state=?, stage=?, reason=?, detail_json=?, finished_at=coalesce(?, unixepoch())
            WHERE id=?
        """, (state, stage, reason, encoded, now, attempt_id))


def _attempt(row):
    attempt = dict(row)
    encoded = attempt.pop("detail_json")
    attempt["detail"] = json.loads(encoded) if encoded else None
    return attempt


def attempt_history(conn, *, platform, platform_job_id) -> list[dict]:
    return [_attempt(row) for row in conn.execute("""
        SELECT * FROM delivery_attempt WHERE platform=? AND platform_job_id=?
        ORDER BY started_at DESC, id DESC
    """, (platform, platform_job_id))]


def status(conn, *, platform, platform_job_id, include_claims=True):
    """Read step evidence, allowances and delivery history in the same SQLite snapshot."""
    conn.execute("SAVEPOINT ledger_status")
    try:
        return _status(conn, platform, platform_job_id, include_claims)
    finally:
        conn.execute("RELEASE ledger_status")


def _status(conn, platform, platform_job_id, include_claims):
    rows = conn.execute("""
        WITH actions(action) AS (
            VALUES ('upload'), ('apply')
            UNION SELECT action FROM authorization WHERE platform = :platform
        )
        SELECT actions.action, a.max_outbound, a.used_outbound, a.expires_at,
               datetime(a.expires_at, 'unixepoch') AS expires_utc,
               CASE WHEN a.expires_at > unixepoch()
                    THEN max(0, a.max_outbound - a.used_outbound) ELSE 0 END AS remaining,
               c.step, c.evidence_json, t.material_sha256, json_extract(c.evidence_json, '$.platform_ref') AS platform_ref
        FROM actions
        LEFT JOIN authorization a ON a.platform = :platform AND a.action = actions.action
        LEFT JOIN claim c ON c.platform = :platform AND c.platform_job_id = :job AND c.step = actions.action
        LEFT JOIN attempt t ON t.platform = :platform AND t.platform_job_id = :job
        ORDER BY actions.action
    """, {"platform": platform, "job": platform_job_id})
    authorizations = {}
    claims = {}
    evidence = {}
    material_sha256 = None
    needs_verification = False
    for row in rows:
        material_sha256 = row["material_sha256"]
        if row["max_outbound"] is not None:
            authorizations[row["action"]] = {
                key: row[key] for key in ("max_outbound", "used_outbound", "expires_at", "expires_utc", "remaining")
            }
        if row["step"] is not None:
            claims[row["step"]] = row["platform_ref"]
            needs_verification |= row["evidence_json"] is None
            if include_claims and row["evidence_json"] is not None:
                evidence[row["step"]] = json.loads(row["evidence_json"])

    resume = "材料占位无证据" if "upload" in claims else "尚未上传"
    application = "提交占位无证据" if "apply" in claims else "尚未申请"
    delivery = "未送达"
    if claims.get("upload"):
        resume = f"已上传（平台编号 {claims['upload']}）"
    if claims.get("apply"):
        application = f"已提交（平台凭据 {claims['apply']}）"
        delivery = "已送达" if claims.get("upload") else "未送达（本次未选简历）"
    projection = {"resume": resume, "application": application, "delivery": delivery, "authorizations": authorizations}
    attempts = attempt_history(conn, platform=platform, platform_job_id=platform_job_id)
    projection.update(attempts=attempts, latest_attempt=next(iter(attempts), None),
                      needs_verification=needs_verification)
    if any(a["state"] == "delivered" for a in attempts):
        projection["delivery"] = "已送达"
    if include_claims:
        projection.update(claims=list(claims), evidence=evidence, material_sha256=material_sha256)
    return projection
