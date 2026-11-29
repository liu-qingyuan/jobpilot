"""Ledger-backed JobsDB reads and single-vacancy approval snapshots."""

import hashlib
import json
import re
import time
from uuid import uuid4

from . import jobsdb_read, ledger


_READ = "jobsdb_read_observed"
_PACKAGE = "jobsdb_approval_package"


def _jd_hash(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def read_with_budget(conn, *, version, page_source, task, now=None, previous=None):
    """Reserve a fresh slice before observing any page, including when resuming."""
    batch = uuid4().hex
    limits = task["limits"]
    ledger.reserve_budget(conn, op_key=f"jobsdb-read:{batch}", version=version,
                          candidates=limits["candidates"], seconds=limits["seconds"])
    if now is None:
        epoch_offset = time.time() - time.monotonic()

        def now():
            return epoch_offset + time.monotonic()

    if previous is None:
        result = jobsdb_read.read_candidates(page_source, task, now=now, read_attempt_id=batch)
    else:
        result = jobsdb_read.resume_read(task, page_source, previous, now=now)

    if result.get("jobs"):
        with ledger._write_transaction(conn):
            for job in result["jobs"]:
                job_id = jobsdb_read.platform_job_id(job["url"])
                alias = conn.execute("""
                    SELECT id, vacancy_id FROM vacancy_alias
                    WHERE channel = 'jobsdb' AND platform_job_id = ?
                """, (job_id,)).fetchone()
                if alias is None:
                    continue
                ledger._insert_event(
                    conn, op_key=f"jobsdb-read:{batch}:{alias['id']}", kind=_READ,
                    vacancy_id=alias["vacancy_id"], version=version, at=int(time.time()),
                    body={"alias_id": alias["id"], "platform_job_id": job_id,
                          "read_evidence": result.evidence_for(job),
                          "jd_hash": _jd_hash(job["description"]) if job["descriptionComplete"] else None},
                )
    return result


def build_package(conn, *, alias_id, version, read_result, job_url, account_ref, profile_ref):
    """Freeze and append a complete, identity-confirmed JobsDB job to the ledger."""
    if any(not isinstance(ref, str) or not ref.strip() for ref in (account_ref, profile_ref)):
        raise ledger.LedgerError("核准包需要账号引用和会话配置引用")

    with ledger._write_transaction(conn):
        scope = ledger._active_scope(conn, version)
        alias = conn.execute("""
            SELECT a.vacancy_id, a.platform_job_id, v.identity_key, v.identity_evidence
            FROM vacancy_alias AS a JOIN vacancy AS v ON v.id = a.vacancy_id
            WHERE a.id = ? AND a.channel = 'jobsdb'
        """, (alias_id,)).fetchone()
        if alias is None:
            raise ledger.LedgerError(f"找不到 JobsDB 岗位别名 {alias_id}")
        if not all((alias[field] or "").strip() for field in ("identity_key", "identity_evidence")):
            raise ledger.UnresolvedIdentity(f"待确认身份（{alias_id}）")

        job_id = jobsdb_read.platform_job_id(job_url)
        if job_id != alias["platform_job_id"]:
            raise ledger.LedgerError("岗位链接与 JobsDB 别名身份不一致")
        if not isinstance(read_result, jobsdb_read.ReadResult):
            raise ledger.LedgerError("核准包需要带读取证据的 JobsDB 结果")
        canonical_url = f"https://hk.jobsdb.com/job/{job_id}"
        job = next((job for job in read_result.get("jobs", ()) if job["url"] == canonical_url), None)
        if job is None:
            raise ledger.LedgerError("本次读取缺少该岗位证据")
        jd = job["description"]
        if job["descriptionComplete"] is not True or not 120 <= len(jd.strip()) <= 30000:
            raise ledger.LedgerError("岗位说明不完整，核准包未就绪")

        resume_id = scope["resume_id"]
        digest = conn.execute("SELECT sha256 FROM resume WHERE id = ?", (resume_id,)).fetchone()[0]
        if not re.fullmatch(r"[a-fA-F0-9]{64}", digest or ""):
            raise ledger.LedgerError("授权简历缺少有效的 SHA-256")
        package = {
            "platform_job_id": job_id,
            "channel": "jobsdb",
            "job_url": canonical_url,
            "resume_id": resume_id,
            "resume_sha256": digest,
            "jd_hash": _jd_hash(jd),
            "account_ref": account_ref,
            "profile_ref": profile_ref,
            "jd_text": jd,
            "read_evidence": read_result.evidence_for(job),
            "bounded_limits": read_result.bounded_limits.copy(),
        }
        body = {"alias_id": alias_id, "package": package}
        key_data = json.dumps([version, body], sort_keys=True, separators=(",", ":"), allow_nan=False)
        op_key = f"jobsdb-package:{hashlib.sha256(key_data.encode()).hexdigest()}"
        if ledger._event_for_operation(conn, op_key) is None:
            ledger._insert_event(conn, op_key=op_key, kind=_PACKAGE, vacancy_id=alias["vacancy_id"],
                                 version=version, body=body, at=int(time.time()))
    return package


def jobsdb_status(conn, alias_id):
    """Project the latest local evidence, scope budget and apply switch onto a JobsDB alias."""
    row = conn.execute("""
        SELECT s.version, r.sha256 AS resume_sha256,
               length(trim(v.identity_key)) > 0 AND length(trim(v.identity_evidence)) > 0 AS identity_confirmed,
               CASE WHEN s.version IS NOT NULL THEN max(0, s.cap_candidates - u.candidates) END AS remaining_candidates,
               CASE WHEN s.version IS NOT NULL THEN max(0, s.cap_seconds - u.seconds) END AS remaining_seconds,
               coalesce(c.enabled, 0) AS apply_enabled,
               EXISTS (
                   SELECT 1 FROM claim claimed JOIN attempt t ON t.id = claimed.attempt_id
                   WHERE claimed.vacancy_id = a.vacancy_id AND t.channel = a.channel
                     AND claimed.action IN ('upload', 'apply')
               ) AS application_claimed,
               EXISTS (
                   SELECT 1 FROM claim claimed JOIN attempt t ON t.id = claimed.attempt_id
                   WHERE claimed.vacancy_id = a.vacancy_id AND t.channel = a.channel
                     AND claimed.action = 'upload'
               ) AS resume_claimed,
               EXISTS (
                   SELECT 1 FROM claim claimed JOIN attempt t ON t.id = claimed.attempt_id
                   WHERE claimed.vacancy_id = a.vacancy_id AND t.channel = a.channel
                     AND claimed.action = 'apply'
               ) AS submission_claimed,
               application.proof_json AS application_proof,
               uploaded.platform_ref AS resume_platform_id,
               uploaded.proof_json AS upload_proof, upload_attempt.frozen_json AS upload_frozen,
               observed.body_json AS observed, prepared.body_json AS prepared, prepared.version AS prepared_version
        FROM vacancy_alias a
        JOIN vacancy v ON v.id = a.vacancy_id
        JOIN budget_usage u ON u.id = 1
        LEFT JOIN scope_version s ON s.version = (SELECT max(version) FROM scope_version)
            AND s.mode = 'active' AND s.expires_at > unixepoch()
        LEFT JOIN resume r ON r.id = s.resume_id
        LEFT JOIN channel_capability c ON c.channel = a.channel AND c.capability = 'apply_single'
        LEFT JOIN receipt application ON application.id = (
            SELECT receipt.id FROM receipt JOIN claim claimed ON claimed.id = receipt.claim_id
            WHERE claimed.vacancy_id = a.vacancy_id AND receipt.channel = a.channel
                AND claimed.action = 'apply' AND claimed.result = 'EVIDENCED'
                AND receipt.kind = 'application'
            ORDER BY receipt.id DESC LIMIT 1
        )
        LEFT JOIN receipt uploaded ON uploaded.id = (
            SELECT receipt.id FROM receipt JOIN claim claimed ON claimed.id = receipt.claim_id
            WHERE claimed.vacancy_id = a.vacancy_id AND receipt.channel = a.channel
                AND claimed.action = 'upload' AND claimed.result = 'EVIDENCED'
                AND receipt.kind = 'upload_ack'
                AND (application.id IS NULL OR receipt.attempt_id = application.attempt_id)
            ORDER BY receipt.id DESC LIMIT 1
        )
        LEFT JOIN attempt upload_attempt ON upload_attempt.id = uploaded.attempt_id
        LEFT JOIN event observed ON observed.id = (
            SELECT id FROM event WHERE vacancy_id = a.vacancy_id AND kind = ?
                AND json_extract(body_json, '$.alias_id') = a.id
                AND json_extract(body_json, '$.platform_job_id') = a.platform_job_id
            ORDER BY id DESC LIMIT 1
        )
        LEFT JOIN event prepared ON prepared.id = (
            SELECT id FROM event WHERE vacancy_id = a.vacancy_id AND kind = ?
                AND json_extract(body_json, '$.alias_id') = a.id
                AND json_extract(body_json, '$.package.platform_job_id') = a.platform_job_id
            ORDER BY id DESC LIMIT 1
        )
        WHERE a.id = ? AND a.channel = 'jobsdb'
    """, (_READ, _PACKAGE, alias_id)).fetchone()
    if row is None:
        return None
    package = json.loads(row["prepared"])["package"] if row["prepared"] else None
    observed = json.loads(row["observed"]) if row["observed"] else None
    evidence = max(
        (entry for entry in (observed, package) if entry),
        key=lambda entry: entry["read_evidence"]["read_at"], default=None,
    )
    ready = bool(
        package and row["identity_confirmed"] and package["jd_hash"] == evidence["jd_hash"]
        and row["prepared_version"] == row["version"] and package["resume_sha256"] == row["resume_sha256"]
    )
    fingerprint = None
    if row["application_proof"]:
        proof = json.loads(row["application_proof"])
        digest = proof.get("textSha256") if isinstance(proof, dict) else None
        if isinstance(digest, str) and re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            fingerprint = digest[:12]
    delivered = False
    if row["application_proof"] is not None and row["upload_proof"] is not None:
        upload = json.loads(row["upload_proof"])
        frozen = json.loads(row["upload_frozen"])
        delivered = bool(
            isinstance(upload, dict) and upload.get("resumeId") == row["resume_platform_id"]
            and upload.get("resume_sha256") == frozen["resume_sha256"]
        )
    return {
        "evidence": evidence["read_evidence"] if evidence else None,
        "package_ready": ready,
        "remaining_candidates": row["remaining_candidates"],
        "remaining_seconds": row["remaining_seconds"],
        "apply_enabled": bool(row["apply_enabled"]),
        "application_claimed": bool(row["application_claimed"]),
        "application_confirmed": row["application_proof"] is not None,
        "application_fingerprint": fingerprint,
        "resume_claimed": bool(row["resume_claimed"]),
        "submission_claimed": bool(row["submission_claimed"]),
        "resume_uploaded": row["resume_platform_id"] is not None,
        "resume_platform_id": row["resume_platform_id"],
        "resume_delivered": delivered,
    }
