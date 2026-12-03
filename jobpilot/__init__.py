import json
import re
import secrets
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for

from . import facts, jobsdb_apply, jobsdb_delivery, jobsdb_documents, jobsdb_resume, ledger, storage
from .delivery_errors import external_ats_host
from .jobsdb_url import application_href
from .profile import (
    RESUME_EXTENSIONS, delete_local_resume, delivery_summary, local_resumes, prepare_delivery_lock, read_local_resume,
    set_local_delivery, upload_local_resume, validate_delivery_config, validate_delivery_resume,
)


JOB_ROWS = """
    SELECT a.*, v.company, v.title, v.region, p.name AS platform_name,
           p.connection_example, p.contact_label, r.name AS resume_name,
           c.evidence AS completion_evidence, e.summary AS evidence_summary,
           e.verification_step, e.has_reservation, e.has_matching_receipt
    FROM vacancy_alias AS a
    JOIN vacancy AS v ON v.id = a.vacancy_id
    JOIN platform AS p ON p.id = a.channel
    JOIN resume AS r ON r.id = a.resume_id
    LEFT JOIN vacancy_completion AS c ON c.alias_id = a.id AND c.goal = a.current_goal
    LEFT JOIN vacancy_evidence AS e ON e.alias_id = a.id
"""


def is_live_job(row):
    return row["channel"] == "jobsdb" and re.fullmatch("[0-9]+", row["platform_job_id"]) is not None


def job_platform_url(row):
    if is_live_job(row):
        return f"https://hk.jobsdb.com/job/{row['platform_job_id']}"
    return url_for("platform", channel=row["channel"])


STAGES = {"materials": "材料", "submit": "提交", "reconcile": "核对"}
DELIVERY_RESULTS = {
    "SUBMITTED": "已投递",
    "STOPPED": "未投递",
    "SKIPPED": "已投递过，已跳过",
    "UNKNOWN": "无法确认，需要稍后核对",
}


def attempt_label(attempt):
    if attempt["state"] == "failed":
        if attempt["stage"] == "reconcile":
            return DELIVERY_RESULTS["UNKNOWN"]
        detail = attempt.get("detail") or {}
        observed = detail.get("observed")
        if attempt["stage"] == "submit" and isinstance(observed, dict) and observed.get("submit_clicked"):
            return "失败 · 停在提交点击后"
        return "失败 · 停在" + STAGES[attempt["stage"]]
    return "已送达" if attempt["state"] == "delivered" else "投递中"


def failure_step(attempt):
    stage = STAGES.get(attempt["stage"])
    return f"停在{stage}步骤。" if stage else "投递在开始前停止。"


def failure_summary(attempt):
    reason = attempt["reason"] or ""
    detail = attempt.get("detail") or {}
    if attempt["stage"] == "reconcile":
        return "后台核对暂未确认平台状态。"
    if reason.startswith("门控未通过"):
        return "本次匹配评审未通过。"
    if reason.startswith("门控不可用"):
        return "暂时无法完成匹配评审。"
    if reason.startswith("AI 升级"):
        return "有问题需要你本人确认。"
    if detail.get("source") == "authorization":
        actions = {"upload": "上传简历", "apply": "提交申请"}
        action = actions.get(reason.partition(" ")[0])
        return f"本次授权不可用，无法{action}。" if action else "本次授权不可用。"
    return failure_step(attempt)


def external_ats_diagnosis(attempt):
    if not attempt or attempt["state"] != "failed":
        return None
    detail = attempt.get("detail") or {}
    diagnosis = detail.get("external_ats")
    if isinstance(diagnosis, dict) and diagnosis.get("host"):
        return diagnosis
    if host := external_ats_host(attempt["reason"]):
        return {"host": host}


def delivery_advice(attempt, status):
    if status == "SKIPPED":
        return dict(next_step="该岗位此前已投递，无需重复操作")
    needs_verification = status == "UNKNOWN" or bool(attempt and attempt["stage"] == "reconcile")
    if external_ats := external_ats_diagnosis(attempt):
        return dict(external_ats_host=external_ats["host"], external_ats_href=application_href(external_ats.get("url")),
                    external_ats_needs_verification=needs_verification)
    if needs_verification:
        return dict(next_step="平台状态待核对，稍后可用只读核对确认")
    if not attempt or attempt["state"] != "failed":
        return {}

    reason = attempt["reason"] or ""
    detail = attempt.get("detail") or {}
    if reason.startswith("门控未通过"):
        gate = detail.get("gate") or {}
        unmet = [item["name"] for item in gate.get("constraints", ()) if item.get("status") == "unsatisfied"]
        if not unmet and reason.startswith("门控未通过：未满足 "):
            unmet = [reason.removeprefix("门控未通过：未满足 ")]
        missing = unmet + (gate.get("gaps") or [])
        missing = missing or gate.get("advice") or ["与岗位要求相关的经历和技能"]
        return dict(profile_gaps="、".join(dict.fromkeys(missing)))
    if reason.startswith("AI 升级"):
        title = re.match(r"AI 升级：「(.+?)」", reason, re.DOTALL)
        question = title[1] if title else "请到 JobsDB 查看问卷题面"
        return dict(next_step=f"这些问题需要你本人确认：{question}")
    if detail.get("source") == "authorization":
        return dict(next_step="到 JobsDB 平台设置检查本次授权。")
    return dict(next_step="打开岗位细节中的「技术细节」，查看停下的原因。")


def job_view(row, state):
    job = dict(row, ledger_status=state)
    latest = state["latest_attempt"] if state else None
    if latest and latest["state"] == "failed":
        label = attempt_label(latest)
        note = failure_summary(latest)
        unknown = latest["stage"] == "reconcile"
        job.update(status=label, tone="blocked", next_step=note,
                   step_updates={4: dict(progress=label, note=note, tone="current"),
                                 5: dict(progress="待核对" if unknown else "未送达",
                                         note="平台状态待核对。" if unknown else "本次投递失败。", tone="future")})
    elif latest and latest["state"] == "running":
        job.update(status="投递中", tone="waiting", next_step="本次投递已开始。")
    elif state and (latest and latest["state"] == "delivered" or "apply" in state["evidence"]):
        if state["delivery"] == "已送达":
            application_note = "本岗已有申请记录。"
            receipt = dict(progress="已送达", note="平台已确认申请。", tone="past")
        else:
            application_note = "已提交一次申请。"
            receipt = dict(progress="未送达", note="本次未选简历。", tone="future")
        job.update(status="已提交", tone="done", next_step="申请已提交；回执以平台申请记录为准。",
                   step_updates={4: dict(progress="已提交", note=application_note, tone="past"), 5: receipt})
    elif state and "upload" in state["evidence"]:
        job.update(status="已上传", tone="waiting", next_step="简历已上传，申请尚未提交。",
                   step_updates={
                       4: dict(progress="已上传", note="申请尚未提交。", tone="past"),
                       5: dict(progress="未开始", note="等待申请记录。", tone="future"),
                   })
    elif job["has_reservation"] and not job["has_matching_receipt"]:
        job.update(status="结果不明别重试", tone="violet", next_step=job["verification_step"])
    elif job["completion_evidence"]:
        goal = job["current_goal"]
        if goal == "完成预筛":
            completion_step = f"当前目标「{goal}」已完成。{job['completion_evidence']}"
        else:
            completion_step = f"已完成「{goal}」。"
        next_step = job["verification_step"] or completion_step
        job.update(status="已完成", tone="done", next_step=next_step)
    elif job["blocked_step"]:
        job.update(status="卡住需处理", tone="blocked", next_step=job["blocked_step"])
    else:
        job.update(status="还没开始", tone="waiting", next_step=job["waiting_step"])
    return job


def read_todos(db):
    pending = db.execute("""
        SELECT d.id, d.state, d.stage, d.reason, d.detail_json, a.id AS alias_id, d.platform AS platform_id,
               CASE WHEN a.id IS NULL THEN '查看平台' ELSE '查看岗位' END AS link_text,
               v.company, coalesce(v.title, '岗位 ' || d.platform_job_id) AS title, p.name AS platform_name
        FROM delivery_attempt AS d
        LEFT JOIN vacancy_alias a ON a.channel=d.platform AND a.platform_job_id=d.platform_job_id
        LEFT JOIN vacancy v ON v.id=a.vacancy_id
        JOIN platform p ON p.id=d.platform
        WHERE d.platform='jobsdb' AND d.state='failed'
          AND (a.id IS NOT NULL OR json_extract(d.detail_json, '$.source') IN ('job_gate', 'authorization'))
          AND d.id=(
            SELECT id FROM delivery_attempt WHERE platform=d.platform AND platform_job_id=d.platform_job_id
            ORDER BY started_at DESC, id DESC LIMIT 1)
        ORDER BY d.started_at DESC, d.id DESC
    """).fetchall()
    samples = db.execute("""
        SELECT t.id, t.alias_id, t.platform_id, t.label, t.prompt, t.link_text,
               v.company, v.title, p.name AS platform_name
        FROM todo AS t
        LEFT JOIN vacancy_alias AS a ON a.id = t.alias_id
        LEFT JOIN vacancy AS v ON v.id = a.vacancy_id
        JOIN platform AS p ON p.id = COALESCE(a.channel, t.platform_id)
        WHERE t.id <> 'jobsdb-login'
        ORDER BY t.priority, t.id
    """).fetchall()
    todos = []
    for row in pending:
        attempt = dict(row, detail=json.loads(row["detail_json"] or "{}"))
        detail = attempt["detail"]
        source = detail.get("source")
        gate = (detail.get("gate") or {}) if source == "job_gate" else {}
        todos.append(dict(attempt, id=f"jobsdb-attempt-{row['id']}", label=attempt_label(attempt),
                          prompt=failure_summary(attempt), advice=gate.get("advice"),
                          questions=detail.get("questions") if source == "job_answer" else None))
    return todos + samples


def read_documents(db):
    return db.execute("""
        SELECT id, name, is_default, is_public, updated_at FROM jobsdb_document
        ORDER BY is_default DESC, name, id
    """).fetchall()


def delivery_materials(directory, *, score_only=False):
    try:
        config = jobsdb_apply.read_json(directory / "delivery.json")
    except (OSError, ValueError, RecursionError):
        abort(400, "delivery.json 缺失或 JSON 格式无效")
    try:
        if score_only:
            resume = validate_delivery_resume(config.get("resume") if isinstance(config, dict) else None)
            answers, document = {}, None
        else:
            resume, answers, document = validate_delivery_config(config)
    except ValueError as exc:
        abort(400, str(exc))
    try:
        jobsdb_apply.read_resume(resume)
    except (OSError, ValueError):
        abort(400, "简历必须是可读取的常规文件，不能使用符号链接")
    return resume, answers, document


def origin(url):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or parts.username is not None:
        raise ValueError
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    return parts.scheme, parts.hostname, port


def folded_multipart_headers(body, boundary):
    if not boundary:
        return False
    newline = rb"(?:\r\n|\r|\n)"
    delimiter = rb"--%s(--)?[^\S\r\n]*(?:%s|\Z)" % (re.escape(boundary.encode()), newline)
    next_part = re.compile(newline + delimiter)
    header_end = re.compile(rb"\r\n\r\n|\r\r|\n\n")
    part = re.search(delimiter, body)
    while part and not part.group(1):
        end = header_end.search(body, part.end())
        if end is None:
            break
        if re.search(newline + rb"[ \t]", body[part.end():end.start()]):
            return True
        part = next_part.search(body, end.start())
    return False


def fact_form_label(field):
    label = request.form.get(field, "")
    return unquote(label, errors="strict") if request.form.get("label_encoding") == "percent" else label


def create_app(data_dir: Path) -> Flask:
    app = Flask(__name__)
    app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]
    app.config["MAX_CONTENT_LENGTH"] = 6 * 1024 * 1024
    app.secret_key = secrets.token_bytes(32)
    database = storage.initialize(data_dir)
    prepare_delivery_lock(database.parent)

    app.jinja_env.globals.update(attempt_label=attempt_label, stage_labels=STAGES, delivery_results=DELIVERY_RESULTS,
                                 failure_step=failure_step, failure_summary=failure_summary,
                                 utc_time=lambda epoch: datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M:%S UTC"))

    @app.template_global()
    def csrf_token():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return session["csrf_token"]

    @app.before_request
    def protect_write():
        if request.method != "POST" or request.endpoint not in {
            "authorization", "deliver", "score_vacancy", "save_fact", "delete_fact",
            "upload_resume", "delete_resume", "set_delivery",
            "upload_jobsdb_resume", "download_jobsdb_resume", "delete_jobsdb_resume", "default_jobsdb_resume",
        }:
            return
        try:
            local = origin(request.host_url)  # Flask has already checked TRUSTED_HOSTS.
            for header in ("Origin", "Referer"):
                if header in request.headers and origin(request.headers[header]) != local:
                    abort(403, "请求来源必须为本机同源页面")
        except ValueError:
            abort(403, "请求来源无效")
        expected = session.get("csrf_token")
        if not expected:
            abort(403, "表单校验失败，请刷新页面")
        if request.endpoint == "upload_resume" and request.mimetype == "multipart/form-data":
            # Keep the original headers for filename checks after multipart parsing.
            request.get_data()
        if not secrets.compare_digest(expected.encode(), request.form.get("csrf_token", "").encode()):
            abort(403, "表单校验失败，请刷新页面")

    def db():
        if "ledger" not in g:
            g.ledger = storage.connect(database, read_only=True)
            g.ledger.execute("BEGIN")
        return g.ledger

    def job_status(row):
        if row["channel"] == "jobsdb":
            return ledger.status(db(), platform=row["channel"], platform_job_id=row["platform_job_id"])
        return None

    @app.teardown_appcontext
    def close_db(_error):
        ledger = g.pop("ledger", None)
        if ledger is not None:
            ledger.close()

    @app.after_request
    def restrict_page_resources(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        return response

    @app.get("/")
    def home():
        platforms = db().execute("SELECT * FROM platform ORDER BY id").fetchall()
        live_counts = Counter()
        sample_counts = Counter()
        followup_counts = Counter()
        for row in db().execute(JOB_ROWS):
            job = job_view(row, job_status(row))
            counts = live_counts if is_live_job(row) else sample_counts
            counts[job["channel"]] += 1
            needs_followup = job["status"] != "已提交" and (job["tone"] != "done" or job["verification_step"])
            if needs_followup and job["list_name"] != "简历不匹配":
                followup_counts[job["channel"]] += 1
        return render_template(
            "home.html", platforms=platforms, todo_count=len(read_todos(db())),
            live_counts=live_counts, sample_counts=sample_counts, followup_counts=followup_counts,
            profile_facts=facts.grouped_facts(db()),
        )

    @app.get("/profile")
    def profile():
        documents = read_documents(db())
        delivery = delivery_summary(database.parent, documents)
        return render_template(
            "profile.html", profile_facts=facts.grouped_facts(db()), jobsdb_resume_count=len(documents),
            resume_extensions=RESUME_EXTENSIONS, resumes=local_resumes(database.parent, delivery.get("resume")),
            delivery=delivery,
        )

    @app.post("/profile/facts")
    def save_fact():
        try:
            with closing(storage.connect(database)) as writer:
                facts.save_fact(
                    writer, group=request.form.get("group"), original_label=fact_form_label("original_label"),
                    label=request.form.get("label", ""), value=request.form.get("value", ""),
                )
        except ValueError as error:
            abort(400, str(error))
        return redirect(url_for("profile", _anchor="public-facts"), code=303)

    @app.post("/profile/facts/delete")
    def delete_fact():
        try:
            with closing(storage.connect(database)) as writer:
                facts.delete_fact(writer, group=request.form.get("group"), label=fact_form_label("label"))
        except ValueError as error:
            abort(400, str(error))
        return redirect(url_for("profile", _anchor="public-facts"), code=303)

    @app.post("/profile/resumes")
    def upload_resume():
        file = request.files.get("file")
        if file is None:
            abort(400, "请选择要上传的简历文件")
        disposition = file.headers.get("Content-Disposition", "")
        # Werkzeug can remove backslashes and fold line breaks before decoding.
        if (
            "\\" in disposition
            or re.search(r"%0[ad]", disposition, re.IGNORECASE)
            or folded_multipart_headers(request.get_data(), request.mimetype_params.get("boundary"))
        ):
            abort(400, "简历文件名不能包含反斜杠或换行")
        try:
            upload_local_resume(database.parent, file.filename or "", file.stream)
        except ValueError as error:
            abort(400, str(error))
        except OSError:
            abort(400, "无法写入本机简历，请检查文件名和简历目录")
        return redirect(url_for("profile", _anchor="local-resumes"), code=303)

    @app.post("/profile/resumes/delete")
    def delete_resume():
        if request.form.get("confirm") != "1":
            abort(400, "请确认删除简历")
        try:
            delete_local_resume(database.parent, request.form.get("name", ""))
        except jobsdb_apply.RunLocked as error:
            abort(409, str(error))
        except ValueError as error:
            abort(400, str(error))
        except OSError:
            abort(400, "无法删除本机简历，请检查文件、简历目录与投递配置")
        return redirect(url_for("profile", _anchor="local-resumes"), code=303)

    @app.post("/profile/delivery")
    def set_delivery():
        try:
            warning = set_local_delivery(database.parent, request.form.get("name", ""))
        except ValueError as error:
            abort(400, str(error))
        except OSError:
            abort(400, "无法设置投递简历，请检查本机简历和 delivery.json 是否可用")
        if warning:
            flash(warning)
        return redirect(url_for("profile", _anchor="local-resumes"), code=303)

    @app.get("/platforms/<channel>")
    def platform(channel):
        platform = db().execute("""
            SELECT p.*, r.name AS resume_name
            FROM platform AS p
            JOIN resume AS r ON r.id = p.resume_id
            WHERE p.id = ?
        """, (channel,)).fetchone()
        if platform is None:
            abort(404)
        lists = db().execute("""
            SELECT name FROM platform_list
            WHERE channel = ? AND display_order IS NOT NULL
            ORDER BY display_order
        """, (channel,))
        rows = db().execute(
            JOB_ROWS + "WHERE a.channel = ? ORDER BY a.id", (channel,)
        ).fetchall()
        jobs_by_list = defaultdict(list)
        for row in rows:
            job = job_view(row, job_status(row))
            jobs_by_list[row["list_name"]].append(job)
        groups = [(entry["name"], jobs_by_list[entry["name"]]) for entry in lists]
        settings = ledger.status(db(), platform=channel, platform_job_id=None)
        resume_library = {}
        if channel == "jobsdb":
            resume_library = dict(
                documents=read_documents(db()), resumes=local_resumes(database.parent, None),
                resume_actions=jobsdb_resume.recent_actions(database.parent), resume_limit=jobsdb_resume.RESUME_LIMIT,
                resume_action_labels=jobsdb_resume.ACTION_LABELS,
            )
        return render_template(
            "platform.html", platform=platform, groups=groups, count=len(rows), live_count=sum(map(is_live_job, rows)),
            authorizations=settings["authorizations"], **resume_library,
        )

    def find_jobsdb_resume(document):
        if not jobsdb_documents.UUID.fullmatch(document):
            abort(404, "JobsDB 简历不存在")
        row = db().execute("SELECT id, name FROM jobsdb_document WHERE id = ?", (document,)).fetchone()
        if row is None:
            abort(404, "JobsDB 简历不存在")
        return row

    def resume_library_redirect():
        return redirect(url_for("platform", channel="jobsdb", _anchor="resumes"), code=303)

    @contextmanager
    def resume_write(*, error_status=None):
        try:
            with jobsdb_apply.run_lock(database.parent):
                yield
        except jobsdb_apply.RunLocked:
            message = "正在投递或管理 JobsDB 简历，请等当前操作结束"
            flash(message, "jobsdb-resumes")
            abort(409, message)
        except OSError:
            abort(400, "无法取得本机投递锁，请检查数据目录")
        except jobsdb_resume.ResumeActionError as error:
            flash(str(error), "jobsdb-resumes")
            status = error.status or error_status
            if status:
                abort(status, str(error))

    @app.post("/platforms/jobsdb/resumes/upload")
    def upload_jobsdb_resume():
        if request.form.get("confirm") != "1":
            abort(400, "请确认上传到 JobsDB")
        name = request.form.get("name", "")
        with resume_write(error_status=400):
            try:
                contents = read_local_resume(database.parent, name)
            except ValueError as error:
                raise jobsdb_resume.ResumeActionError(str(error)) from None
            except OSError:
                raise jobsdb_resume.ResumeActionError("无法读取本机简历，请选择简历目录中的常规文件") from None
            jobsdb_resume.upload(database.parent, name, contents)
            flash(f"已上传到 JobsDB：{name}", "jobsdb-resumes")
        return resume_library_redirect()

    @app.post("/platforms/jobsdb/resumes/<document>/download")
    def download_jobsdb_resume(document):
        resume = find_jobsdb_resume(document)
        with resume_write():
            path = jobsdb_resume.backup(database.parent, resume["id"], resume["name"])
            flash(f"已保存备份：{path.relative_to(database.parent)}", "jobsdb-resumes")
        return resume_library_redirect()

    @app.post("/platforms/jobsdb/resumes/<document>/default")
    def default_jobsdb_resume(document):
        resume = find_jobsdb_resume(document)
        with resume_write():
            jobsdb_resume.make_default(database.parent, resume["id"], resume["name"])
            flash(f"已设为默认简历：{resume['name']}", "jobsdb-resumes")
        return resume_library_redirect()

    @app.get("/platforms/jobsdb/resumes/<document>/delete")
    def confirm_delete_jobsdb_resume(document):
        return render_template("resume_delete.html", document=find_jobsdb_resume(document))

    @app.post("/platforms/jobsdb/resumes/<document>/delete")
    def delete_jobsdb_resume(document):
        resume = find_jobsdb_resume(document)
        if request.form.get("confirm") != "1":
            abort(400, "请确认从 JobsDB 删除简历")
        with resume_write():
            result = jobsdb_resume.delete(
                database.parent, resume["id"], resume["name"], backup=request.form.get("backup") == "1",
            )
            message = f"已从 JobsDB 删除：{resume['name']}"
            if result["backup"]:
                message += f"。备份已保存到 {result['backup']}"
            flash(message, "jobsdb-resumes")
        return resume_library_redirect()

    @app.post("/platforms/<channel>/authorization")
    def authorization(channel):
        if db().execute("SELECT 1 FROM platform WHERE id=?", (channel,)).fetchone() is None:
            abort(400, "渠道不存在")
        action = request.form.get("action")
        if channel != "jobsdb" or action not in ("upload", "apply"):
            abort(400, "该渠道不支持此授权动作")
        raw_limit = request.form.get("max_outbound", "")
        limit = raw_limit.lstrip("0") or "0"
        if not re.fullmatch("[0-9]+", raw_limit) or len(limit) > 19 or int(limit) >= 2**63:
            abort(400, "次数上限必须为有效的非负整数")
        raw_date = request.form.get("expires_at", "")
        try:
            if not re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", raw_date):
                raise ValueError
            expiry = datetime.combine(date.fromisoformat(raw_date), time(23, 59, 59), UTC)
        except ValueError:
            abort(400, "到期日期无效，请使用年-月-日")
        with closing(ledger.connect_writer(database)) as writer:
            ledger.set_authorization(writer, platform=channel, action=action,
                                     max_outbound=int(limit), expires_at=int(expiry.timestamp()))
        return redirect(url_for("platform", channel=channel), code=303)

    @app.post("/vacancies/<alias_id>/deliver")
    @app.post("/pool/<alias_id>/score", endpoint="score_vacancy")
    def deliver(alias_id):
        directory = database.parent
        score_only = request.endpoint == "score_vacancy"
        try:
            with jobsdb_apply.run_lock(directory), closing(ledger.connect_writer(database)) as writer:
                row = writer.execute("SELECT channel, platform_job_id FROM vacancy_alias WHERE id=?",
                                     (alias_id,)).fetchone()
                if row is None:
                    abort(404, "岗位不存在")
                if row["channel"] != "jobsdb":
                    abort(400, "该平台不支持投递")
                target = row["platform_job_id"]
                key = dict(platform=row["channel"], platform_job_id=target)
                state = jobsdb_apply.delivery_state(writer, **key)
                result = jobsdb_apply.skipped_delivery(state)
                if result is None:
                    resume, answers, document = delivery_materials(directory, score_only=score_only)
                    with jobsdb_delivery.JobsDBSource(target, directory) as source:
                        result = jobsdb_apply.run_delivery(
                            writer, **key, resume_bytes=lambda: jobsdb_apply.read_resume(resume),
                            answers=answers, filename=resume.name, source=source, existing_document=document,
                            manual_override=not score_only and request.form.get("manual_override") == "1",
                            score_only=score_only,
                        )
        except jobsdb_apply.RunLocked as exc:
            abort(409, str(exc))
        if score_only:
            return redirect(url_for("pool"), code=303)
        return vacancy(alias_id, result=result)

    @app.get("/vacancies/<alias_id>")
    def vacancy(alias_id, result=None):
        row = db().execute(JOB_ROWS + "WHERE a.id = ?", (alias_id,)).fetchone()
        if row is None:
            abort(404)
        job = job_view(row, job_status(row))
        latest = (job["ledger_status"] or {}).get("latest_attempt")
        job.update(**delivery_advice(result["attempt"] if result else latest, result["status"] if result else None))
        steps = db().execute("""
            SELECT position, progress, note, tone
            FROM vacancy_step
            WHERE alias_id = ?
            ORDER BY position
        """, (alias_id,))
        updates = job.get("step_updates", {})
        steps = [dict(step, **updates.get(step["position"], {})) for step in steps]
        labels = ("发现", "匹配", "备料", job["contact_label"], "回执")
        gate_review = None
        for attempt in (job["ledger_status"] or {}).get("attempts", ()):
            gate = (attempt["detail"] or {}).get("gate") or {}
            if "score" in gate:
                gate_review = gate
                break
        return render_template("vacancy.html", job=job, steps=steps, labels=labels, result=result,
                               is_live=is_live_job(row), gate_review=gate_review, platform_url=job_platform_url(row))

    @app.get("/inbox")
    def inbox():
        return render_template("inbox.html", todos=read_todos(db()))

    @app.get("/pool")
    def pool():
        conn = db()
        jobs = []
        for row in conn.execute("""
            SELECT a.id, a.channel, a.platform_job_id, v.title, v.company
            FROM vacancy_alias AS a JOIN vacancy AS v ON v.id = a.vacancy_id
            WHERE a.channel = 'jobsdb' AND NOT EXISTS (
                SELECT 1 FROM delivery_attempt AS d
                WHERE d.platform = a.channel AND d.platform_job_id = a.platform_job_id AND d.state = 'delivered'
            )
            ORDER BY CASE WHEN a.platform_job_id NOT GLOB '*[^0-9]*'
                          THEN CAST(a.platform_job_id AS INTEGER) END NULLS LAST, a.platform_job_id, a.id
        """):
            number = row["platform_job_id"]
            attempts = ledger.attempt_history(conn, platform=row["channel"], platform_job_id=number)
            review = jobsdb_apply.latest_scored_review(database.parent, attempts)
            latest_delivery = next((attempt for attempt in attempts if not (attempt["detail"] or {}).get("score_only")),
                                   None)
            jobs.append(dict(row, gate=review[1] if review else {}, platform_url=job_platform_url(row),
                             external_ats=bool(external_ats_diagnosis(latest_delivery))))
        jobs.sort(key=lambda job: ("score" not in job["gate"], -job["gate"].get("score", 0)))
        return render_template("pool.html", jobs=jobs)

    return app
