"""Read, update and re-score stored jobs (shared by the CLI and the web dashboard).

SQLite is used for reads; every update is written to both SQLite and the CSV,
because the CSV is the pipeline's source of truth.
"""
import csv
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from core.models import Decision, Job
from observability.logger import get_logger
import config


logger = get_logger(__name__)

_NUMERIC_DEFAULTS = {"email_confidence": 0.0, "score": 0, "attempt_count": 0}
_NULLABLE = {"salary_min", "salary_max", "posted_date", "applied_on", "followup_on"}


class JobNotFound(KeyError):
    pass


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(config.SQLITE_FILE)
    conn.row_factory = sqlite3.Row
    return conn


# Stages you move a job through by hand (separate from the pipeline's own status)
STAGES = ["New", "Shortlisted", "Applied", "Interviewing", "Offer", "Rejected", "Not interested"]
# Jobs in these stages are no longer "matches" to suggest
DONE_STAGES = {"Applied", "Interviewing", "Offer", "Rejected", "Not interested"}


def init_tracking() -> None:
    """Create the tracking table (your stage + notes per job) if missing."""
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tracking (
                job_id TEXT PRIMARY KEY,
                stage TEXT NOT NULL DEFAULT 'New',
                notes TEXT NOT NULL DEFAULT '',
                updated_at TEXT
            )
        """)


def handled_job_ids() -> set:
    """Jobs you've already applied to, emailed, or dismissed."""
    if not jobs_table_exists():
        return set()
    init_tracking()
    placeholders = ",".join("?" * len(DONE_STAGES))
    with db() as conn:
        rows = conn.execute(f"""
            SELECT j.job_id FROM jobs j LEFT JOIN tracking t ON t.job_id = j.job_id
            WHERE j.email_status = 'SENT' OR t.stage IN ({placeholders})
        """, tuple(DONE_STAGES)).fetchall()
    return {r["job_id"] for r in rows}


def jobs_table_exists() -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone()
    return row is not None


def _row_to_job(row: sqlite3.Row) -> Job:
    data = {}
    for key, value in dict(row).items():
        if value in (None, "") and key in _NUMERIC_DEFAULTS:
            value = _NUMERIC_DEFAULTS[key]
        elif value in (None, "") and key in _NULLABLE:
            value = None
        elif value is None:
            value = ""
        data[key] = value
    now = datetime.utcnow().isoformat()
    data["scraped_at"] = data.get("scraped_at") or now
    data["updated_at"] = data.get("updated_at") or now
    job = Job.from_dict(data)
    job.job_id = row["job_id"]  # keep the stored id even if fields were edited
    return job


def load_job(job_id: str) -> Job:
    with db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if not row:
        raise JobNotFound(job_id)
    return _row_to_job(row)


def load_all_jobs() -> List[Job]:
    if not jobs_table_exists():
        return []
    with db() as conn:
        rows = conn.execute("SELECT * FROM jobs").fetchall()
    return [_row_to_job(r) for r in rows]


def update_job(job_id: str, **fields) -> None:
    """Update job fields in SQLite and in the CSV."""
    if not fields:
        return
    fields["updated_at"] = datetime.utcnow().isoformat()
    with db() as conn:
        sets = ", ".join(f"{k} = ?" for k in fields)
        conn.execute(f"UPDATE jobs SET {sets} WHERE job_id = ?", [*fields.values(), job_id])
    _update_csv({job_id: fields})


def _update_csv(updates: dict) -> None:
    """Apply {job_id: {field: value}} to the CSV in one rewrite."""
    csv_file = Path(config.CSV_FILE)
    if not csv_file.exists() or not updates:
        return
    with open(csv_file, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        rows = list(reader)
    changed = False
    for r in rows:
        fields = updates.get(r["job_id"])
        if fields:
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


def rescore_all(use_llm: bool = True) -> tuple:
    """
    Re-score every stored job with the current profile and preferences.

    Returns (jobs, changed_count). Jobs carry their new score/decision/reason.
    """
    from intelligence.decider import JobDecider

    jobs = load_all_jobs()
    decider = JobDecider(use_llm=use_llm)
    now = datetime.utcnow().isoformat()
    csv_updates = {}
    changed = 0

    with db() as conn:
        for job in jobs:
            old = (job.score, job.decision.value)
            job.llm_analysis = {}
            decider.decide(job)
            if (job.score, job.decision.value) != old:
                changed += 1
            fields = {
                "score": job.score,
                "decision": job.decision.value,
                "reason": job.reason,
                "llm_analysis": json.dumps(job.llm_analysis) if job.llm_analysis else "",
                "updated_at": now,
            }
            sets = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE jobs SET {sets} WHERE job_id = ?", [*fields.values(), job.job_id])
            csv_updates[job.job_id] = fields

    _update_csv(csv_updates)
    return jobs, changed


def top_matches(jobs: List[Job], n: int = 3, exclude_ids: Optional[set] = None) -> List[Job]:
    """Best n jobs by score, ignoring score 0 and SKIP decisions."""
    exclude_ids = exclude_ids or set()
    candidates = [
        j for j in jobs
        if j.score > 0 and j.decision != Decision.SKIP and j.job_id not in exclude_ids
    ]
    return sorted(candidates, key=lambda j: j.score, reverse=True)[:n]
