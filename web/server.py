"""Local web dashboard for tracking jobs, writing emails and running the pipeline.

Start it with:  python3 cli.py web
It binds to 127.0.0.1 only, so it is reachable from this machine and nowhere else.
"""
import csv
import io
import json
import logging
import sqlite3
import threading
import time
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core.models import Job, EmailStatus, JobStatus
from observability.logger import get_logger
import config


logger = get_logger(__name__)
STATIC_DIR = Path(__file__).parent / "static"

# Stages you move a job through by hand (separate from the pipeline's own status)
STAGES = ["New", "Shortlisted", "Applied", "Interviewing", "Offer", "Rejected", "Not interested"]

app = FastAPI(title="Job Intelligence OS")


# --------------------------------------------------------------------------- storage

def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(config.SQLITE_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def _init_tracking() -> None:
    """Create the tracking table (your stage + notes per job) if missing."""
    with _db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tracking (
                job_id TEXT PRIMARY KEY,
                stage TEXT NOT NULL DEFAULT 'New',
                notes TEXT NOT NULL DEFAULT '',
                updated_at TEXT
            )
        """)


def _jobs_table_exists() -> bool:
    with _db() as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone()
    return row is not None


def _default_stage(row: sqlite3.Row) -> str:
    if row["email_status"] == EmailStatus.SENT.value:
        return "Applied"
    return "New"


def _row_to_dict(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["stage"] = data.get("stage") or _default_stage(row)
    data["notes"] = data.get("notes") or ""
    return data


def _load_job(job_id: str) -> Job:
    with _db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Job not found")
    numeric_defaults = {"email_confidence": 0.0, "score": 0, "attempt_count": 0}
    nullable = {"salary_min", "salary_max", "posted_date", "applied_on", "followup_on"}
    data = {}
    for k, v in dict(row).items():
        if v in (None, "") and k in numeric_defaults:
            v = numeric_defaults[k]
        elif v in (None, "") and k in nullable:
            v = None
        elif v is None:
            v = ""
        data[k] = v
    now = datetime.utcnow().isoformat()
    data["scraped_at"] = data.get("scraped_at") or now
    data["updated_at"] = data.get("updated_at") or now
    job = Job.from_dict(data)
    job.job_id = row["job_id"]  # keep the stored id even if fields were edited
    return job


def _update_job(job_id: str, **fields) -> None:
    """Update job fields in SQLite and in the CSV (the CSV is the source of truth)."""
    if not fields:
        return
    fields["updated_at"] = datetime.utcnow().isoformat()
    with _db() as conn:
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE jobs SET {sets} WHERE job_id = ?", [*fields.values(), job_id])

    csv_file = Path(config.CSV_FILE)
    if not csv_file.exists():
        return
    with open(csv_file, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        rows = list(reader)
    changed = False
    for r in rows:
        if r["job_id"] == job_id:
            for k, v in fields.items():
                if k in r:
                    r[k] = "" if v is None else v
            changed = True
    if changed:
        tmp = csv_file.with_suffix(".csv.tmp")
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        tmp.replace(csv_file)


def _set_tracking(job_id: str, stage: Optional[str] = None, notes: Optional[str] = None) -> None:
    with _db() as conn:
        current = conn.execute("SELECT stage, notes FROM tracking WHERE job_id = ?", (job_id,)).fetchone()
        if current is None:
            job = conn.execute("SELECT email_status FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job is None:
                raise HTTPException(404, "Job not found")
            current = {"stage": "Applied" if job["email_status"] == "SENT" else "New", "notes": ""}
        conn.execute(
            "INSERT OR REPLACE INTO tracking (job_id, stage, notes, updated_at) VALUES (?, ?, ?, ?)",
            (job_id, stage if stage is not None else current["stage"],
             notes if notes is not None else current["notes"], datetime.utcnow().isoformat()),
        )


# --------------------------------------------------------------------------- jobs API

@app.get("/api/jobs")
def list_jobs():
    if not _jobs_table_exists():
        return {"jobs": [], "stages": STAGES}
    with _db() as conn:
        rows = conn.execute("""
            SELECT j.job_id, j.company, j.role, j.source, j.job_url, j.location,
                   j.salary_min, j.salary_max, j.company_stage, j.posted_date,
                   j.email, j.email_confidence, j.score, j.decision, j.reason,
                   j.status, j.email_status, j.applied_on, j.scraped_at, j.updated_at,
                   (j.description IS NOT NULL AND j.description != '') AS has_description,
                   t.stage, t.notes
            FROM jobs j LEFT JOIN tracking t ON t.job_id = j.job_id
            ORDER BY j.scraped_at DESC
        """).fetchall()
    return {"jobs": [_row_to_dict(r) for r in rows], "stages": STAGES}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    with _db() as conn:
        row = conn.execute("""
            SELECT j.*, t.stage, t.notes FROM jobs j
            LEFT JOIN tracking t ON t.job_id = j.job_id WHERE j.job_id = ?
        """, (job_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Job not found")
    return _row_to_dict(row)


class TrackingUpdate(BaseModel):
    stage: Optional[str] = None
    notes: Optional[str] = None


@app.patch("/api/jobs/{job_id}/tracking")
def update_tracking(job_id: str, body: TrackingUpdate):
    if body.stage is not None and body.stage not in STAGES:
        raise HTTPException(400, f"Unknown stage. Use one of: {', '.join(STAGES)}")
    _set_tracking(job_id, body.stage, body.notes)
    if body.stage == "Applied":
        with _db() as conn:
            row = conn.execute("SELECT applied_on FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row and not row["applied_on"]:
            _update_job(job_id, applied_on=datetime.utcnow().isoformat())
    return get_job(job_id)


class ContactUpdate(BaseModel):
    email: str


@app.patch("/api/jobs/{job_id}/contact")
def update_contact(job_id: str, body: ContactUpdate):
    from outreach.email_validator import EmailValidator

    email = body.email.strip()
    if email:
        ok, reason = EmailValidator.is_valid(email)
        if not ok:
            raise HTTPException(400, f"Invalid email: {reason}")
    _update_job(job_id, email=email, email_confidence=1.0 if email else 0.0)
    return get_job(job_id)


# --------------------------------------------------------------------------- email API

_composer = None
_composer_lock = threading.Lock()


def _get_composer():
    """EmailComposer analyses GitHub on start-up, so build it once."""
    global _composer
    with _composer_lock:
        if _composer is None:
            from outreach.composer import EmailComposer
            _composer = EmailComposer()
        return _composer


@app.post("/api/jobs/{job_id}/email/draft")
def draft_email(job_id: str):
    from outreach.resume_handler import ResumeHandler

    job = _load_job(job_id)
    composer = _get_composer()
    email = composer.compose_initial_email(job)
    resume = ResumeHandler()
    return {
        "to": email["to"],
        "subject": email["subject"],
        "body": email["body"],
        "written_by": "AI" if composer.use_llm and config.load_profile_text() else "template",
        "resume": resume.get_resume_filename() if resume.has_resume() else None,
        "already_sent": job.email_status == EmailStatus.SENT,
    }


class SendRequest(BaseModel):
    to: str
    subject: str
    body: str


@app.post("/api/jobs/{job_id}/email/send")
def send_email(job_id: str, body: SendRequest):
    from outreach.email_validator import EmailValidator
    from outreach.sender import EmailSender

    job = _load_job(job_id)
    if job.email_status == EmailStatus.SENT:
        raise HTTPException(409, "An application email was already sent for this job")

    to = body.to.strip()
    ok, reason = EmailValidator.is_valid(to)
    if not ok:
        raise HTTPException(400, f"Invalid email: {reason}")
    problem = EmailSender._find_placeholder(body.body)
    if problem:
        raise HTTPException(400, f"Email still contains placeholder text: '{problem}'")
    if not body.subject.strip() or not body.body.strip():
        raise HTTPException(400, "Subject and body are required")

    sender = EmailSender(composer=_get_composer())
    if not sender._send_email(to=to, subject=body.subject.strip(), body=body.body):
        _update_job(job_id, email_status=EmailStatus.FAILED.value)
        raise HTTPException(502, "Gmail refused or failed to send the email. Check logs/jobctl.log.")

    now = datetime.utcnow().isoformat()
    _update_job(
        job_id,
        email=to,
        email_status=EmailStatus.SENT.value,
        status=JobStatus.EMAIL_SENT.value,
        applied_on=now,
        attempt_count=job.attempt_count + 1,
    )
    _set_tracking(job_id, stage="Applied")
    return get_job(job_id)


@app.post("/api/jobs/rescore")
def rescore_jobs():
    """Re-score every stored job with the current profile and preferences."""
    from intelligence.decider import JobDecider

    with _db() as conn:
        ids = [r["job_id"] for r in conn.execute("SELECT job_id FROM jobs")]
    decider = JobDecider(use_llm=True)
    changed = 0
    for job_id in ids:
        job = _load_job(job_id)
        old = (job.score, job.decision.value)
        job.llm_analysis = {}
        decider.decide(job)
        if (job.score, job.decision.value) != old:
            changed += 1
        _update_job(
            job_id, score=job.score, decision=job.decision.value, reason=job.reason,
            llm_analysis=json.dumps(job.llm_analysis) if job.llm_analysis else "",
        )
    return {"rescored": len(ids), "changed": changed}


# --------------------------------------------------------------------------- pipeline API

class _PipelineState:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.summary: Optional[dict] = None
        self.error: Optional[str] = None
        self.log: list = []


_pipeline = _PipelineState()


class _ListHandler(logging.Handler):
    def emit(self, record):
        msg = self.format(record)
        _pipeline.log.append(msg)
        del _pipeline.log[:-300]


def _run_pipeline(sources: Optional[list]) -> None:
    handler = _ListHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S"))
    handler.setLevel(logging.INFO)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        from cli import _init_engine
        from storage.csv_store import CSVStore

        # Emails are never sent from here: you send them one by one from the job page.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            engine = _init_engine(dry_run=True)
            result = engine.run(sources=sources)
            CSVStore().backup()
        _pipeline.summary = {
            "collected": result.jobs_collected,
            "new": result.jobs_deduplicated,
            "scored": result.jobs_scored,
            "errors": result.errors,
            "sources": result.source_stats,
            "decisions": {d.value: n for d, n in result.decisions_made.items()},
            "duration": round(result.duration_seconds, 1),
        }
    except Exception as e:  # report to the UI instead of dying silently
        logger.error(f"Pipeline run from dashboard failed: {e}", exc_info=True)
        _pipeline.error = str(e)
    finally:
        root.removeHandler(handler)
        _pipeline.running = False
        _pipeline.finished_at = time.time()


class RunRequest(BaseModel):
    sources: Optional[list] = None


@app.post("/api/pipeline/run")
def run_pipeline(body: RunRequest):
    with _pipeline.lock:
        if _pipeline.running:
            raise HTTPException(409, "A collection run is already in progress")
        _pipeline.running = True
        _pipeline.started_at = time.time()
        _pipeline.finished_at = None
        _pipeline.summary = None
        _pipeline.error = None
        _pipeline.log = []
    sources = body.sources or (config.ENABLED_COLLECTORS or None)
    threading.Thread(target=_run_pipeline, args=(sources,), daemon=True).start()
    return pipeline_status()


@app.get("/api/pipeline/status")
def pipeline_status():
    return {
        "running": _pipeline.running,
        "started_at": _pipeline.started_at,
        "finished_at": _pipeline.finished_at,
        "summary": _pipeline.summary,
        "error": _pipeline.error,
        "log": _pipeline.log[-80:],
    }


# --------------------------------------------------------------------------- settings / page

@app.get("/api/settings")
def settings():
    from outreach.resume_handler import ResumeHandler

    resume = ResumeHandler()
    return {
        "name": config.YOUR_NAME,
        "target_roles": config.TARGET_ROLES,
        "locations": config.PREFERRED_LOCATIONS,
        "collectors": config.ENABLED_COLLECTORS,
        "llm": f"{config.LLM_PROVIDER} ({config.GROQ_MODEL if config.LLM_PROVIDER == 'groq' else config.OLLAMA_MODEL})",
        "llm_ready": bool(config.GROQ_API_KEY) if config.LLM_PROVIDER == "groq" else True,
        "gmail_ready": bool(config.SMTP_USERNAME and config.SMTP_PASSWORD),
        "resume": resume.get_resume_filename() if resume.has_resume() else None,
        "profile_ready": bool(config.load_profile_text()),
        "thresholds": {"apply": config.APPLY_THRESHOLD, "apply_later": config.APPLY_LATER_THRESHOLD,
                       "watch": config.WATCH_THRESHOLD},
    }


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
_init_tracking()
