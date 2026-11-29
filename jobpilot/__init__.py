from collections import Counter, defaultdict
from pathlib import Path

from flask import Flask, abort, g, render_template

from . import ledger, storage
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


def create_app(data_dir: Path) -> Flask:
    app = Flask(__name__)
    app.config["TRUSTED_HOSTS"] = ["127.0.0.1", "localhost"]
    database = storage.initialize(data_dir)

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
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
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
        return render_template(
            "platform.html", platform=platform, groups=groups, count=len(rows), login_todo=login_todo,
            authorizations=settings["authorizations"],
        )

    @app.get("/vacancies/<alias_id>")
    def vacancy(alias_id):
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
        return render_template("vacancy.html", job=job, steps=steps, labels=labels)

    @app.get("/inbox")
    def inbox():
        return render_template("inbox.html", todos=read_todos(db()))

    return app
