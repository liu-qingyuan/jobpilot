import re
import secrets
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, date, datetime, time
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, abort, g, redirect, render_template, request, session, url_for

from . import jobsdb_apply, jobsdb_delivery, ledger, storage
from .facts import grouped_facts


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


def job_view(row):
    job = dict(row)
    if job["has_reservation"] and not job["has_matching_receipt"]:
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
    return db.execute("""
        SELECT t.id, t.alias_id, t.platform_id, t.label, t.prompt, t.link_text,
               v.company, v.title, p.name AS platform_name
        FROM todo AS t
        LEFT JOIN vacancy_alias AS a ON a.id = t.alias_id
        LEFT JOIN vacancy AS v ON v.id = a.vacancy_id
        JOIN platform AS p ON p.id = COALESCE(a.channel, t.platform_id)
        ORDER BY t.priority, t.id
    """).fetchall()


def delivery_materials(directory):
    try:
        config = jobsdb_apply.read_json(directory / "delivery.json")
    except (OSError, ValueError, RecursionError):
        abort(400, "delivery.json 缺失或 JSON 格式无效")
    if not isinstance(config, dict) or set(config) - {"document"} != {"resume", "answers"}:
        abort(400, "delivery.json 需要 resume 和 answers 字段")
    if not isinstance(config["resume"], str) or not Path(config["resume"]).is_absolute():
        abort(400, "简历必须使用绝对路径")
    resume = Path(config["resume"])
    try:
        document = jobsdb_apply.configured_document(config)
        answers = jobsdb_apply.validate_answers(config["answers"])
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


def create_app(data_dir: Path) -> Flask:
    app = Flask(__name__)
    app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]
    app.secret_key = secrets.token_bytes(32)
    database = storage.initialize(data_dir)

    @app.template_global()
    def csrf_token():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return session["csrf_token"]

    @app.before_request
    def protect_write():
        if request.method != "POST" or request.endpoint not in {"authorization", "deliver"}:
            return
        expected = session.get("csrf_token")
        submitted = request.form.get("csrf_token", "")
        if not expected or not secrets.compare_digest(expected.encode(), submitted.encode()):
            abort(403, "表单校验失败，请刷新页面")
        try:
            local = origin(request.host_url)  # Flask has already checked TRUSTED_HOSTS.
            for header in ("Origin", "Referer"):
                if header in request.headers and origin(request.headers[header]) != local:
                    abort(403, "请求来源必须为本机同源页面")
        except ValueError:
            abort(403, "请求来源无效")

    def db():
        if "ledger" not in g:
            g.ledger = storage.connect(database, read_only=True)
            g.ledger.execute("BEGIN")
        return g.ledger

    def job_status(row):
        if row["channel"] == "jobsdb":
            state = ledger.status(db(), platform=row["channel"], platform_job_id=row["platform_job_id"],
                                  include_claims=True)
            state["needs_verification"] = bool(set(state["claims"]) - state["evidence"].keys())
            return state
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
        job_counts = Counter()
        followup_counts = Counter()
        for row in db().execute(JOB_ROWS):
            job = job_view(row)
            job_counts[job["channel"]] += 1
            if job["status"] != "已完成" and job["list_name"] != "简历不匹配":
                followup_counts[job["channel"]] += 1
        return render_template(
            "home.html", platforms=platforms, todo_count=len(read_todos(db())),
            job_counts=job_counts, followup_counts=followup_counts,
            profile_facts=grouped_facts(db()),
        )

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
            job = job_view(row)
            job["ledger_status"] = job_status(row)
            jobs_by_list[row["list_name"]].append(job)
        groups = [(entry["name"], jobs_by_list[entry["name"]]) for entry in lists]
        login_todo = next((todo for todo in read_todos(db()) if todo["platform_id"] == channel), None)
        settings = ledger.status(db(), platform=channel, platform_job_id=None)
        documents = db().execute("""
            SELECT id, name, is_default, is_public, updated_at FROM jobsdb_document
            ORDER BY is_default DESC, name, id
        """).fetchall() if channel == "jobsdb" else []
        return render_template(
            "platform.html", platform=platform, groups=groups, count=len(rows), login_todo=login_todo,
            authorizations=settings["authorizations"], documents=documents,
        )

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
    def deliver(alias_id):
        directory = database.parent
        try:
            with jobsdb_apply.run_lock(directory), closing(ledger.connect_writer(database)) as writer:
                row = writer.execute("SELECT channel, platform_job_id FROM vacancy_alias WHERE id=?",
                                     (alias_id,)).fetchone()
                if row is None:
                    abort(404, "岗位不存在")
                if row["channel"] != "jobsdb":
                    abort(400, "该平台不支持投递")
                resume, answers, document = delivery_materials(directory)
                target = row["platform_job_id"]
                with jobsdb_delivery.JobsDBSource(target, directory) as source:
                    result = jobsdb_apply.run_delivery(
                        writer, platform=row["channel"], platform_job_id=target,
                        resume_bytes=lambda: jobsdb_apply.read_resume(resume),
                        answers=answers, filename=resume.name, source=source, existing_document=document,
                    )
        except jobsdb_apply.RunLocked as exc:
            abort(409, str(exc))
        return vacancy(alias_id, result=result)

    @app.get("/vacancies/<alias_id>")
    def vacancy(alias_id, result=None):
        row = db().execute(JOB_ROWS + "WHERE a.id = ?", (alias_id,)).fetchone()
        if row is None:
            abort(404)
        job = job_view(row)
        steps = db().execute("""
            SELECT position, progress, note, tone
            FROM vacancy_step
            WHERE alias_id = ?
            ORDER BY position
        """, (alias_id,)).fetchall()
        labels = ("发现", "匹配", "备料", job["contact_label"], "回执")
        job["ledger_status"] = job_status(row)
        return render_template("vacancy.html", job=job, steps=steps, labels=labels, result=result)

    @app.get("/inbox")
    def inbox():
        return render_template("inbox.html", todos=read_todos(db()))

    return app
