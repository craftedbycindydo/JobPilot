#!/usr/bin/env python3
"""
SQLite job application tracker for JobPilot.

Tracks jobs found, applications submitted, and daily statistics.
DB stored at workspace/tracker.db (relative to project root).
"""

import argparse
import csv
import os
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Optional

# Resolve relative to this file's location: shared/ -> project root -> workspace/
DB_PATH = Path(__file__).resolve().parent.parent / "workspace" / "tracker.db"

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    company         TEXT NOT NULL,
    location        TEXT,
    salary_range    TEXT,
    url             TEXT UNIQUE,
    source          TEXT CHECK(source IN ('linkedin','indeed','greenhouse','lever')),
    description     TEXT,
    match_score     REAL,
    status          TEXT NOT NULL DEFAULT 'found'
                        CHECK(status IN ('found','applied','interviewing',
                                         'rejected','offer','ghosted')),
    applied_date    TEXT,
    response_date   TEXT,
    notes           TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS applications (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                  INTEGER NOT NULL REFERENCES jobs(id),
    resume_version          TEXT,
    cover_letter            TEXT,
    submitted_at            TEXT NOT NULL DEFAULT (datetime('now')),
    confirmation_screenshot TEXT
);

CREATE TABLE IF NOT EXISTS daily_stats (
    date                TEXT PRIMARY KEY,
    jobs_found          INTEGER NOT NULL DEFAULT 0,
    jobs_applied        INTEGER NOT NULL DEFAULT 0,
    responses_received  INTEGER NOT NULL DEFAULT 0
);
"""

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    """Create all tables if they don't exist."""
    with _connect() as conn:
        conn.executescript(_SCHEMA)


def add_job(job_dict: dict) -> int:
    """Insert a new job row. Returns the new row id."""
    cols = [
        "title", "company", "location", "salary_range", "url",
        "source", "description", "match_score", "status",
        "applied_date", "response_date", "notes",
    ]
    # Only include keys that are present in the dict
    present = {k: job_dict[k] for k in cols if k in job_dict}
    if "status" not in present:
        present["status"] = "found"

    placeholders = ", ".join(["?"] * len(present))
    columns = ", ".join(present.keys())
    values = list(present.values())

    with _connect() as conn:
        cur = conn.execute(
            f"INSERT INTO jobs ({columns}) VALUES ({placeholders})", values
        )
        job_id = cur.lastrowid

        # Bump daily_stats.jobs_found
        today = date.today().isoformat()
        conn.execute(
            """INSERT INTO daily_stats (date, jobs_found)
               VALUES (?, 1)
               ON CONFLICT(date) DO UPDATE SET jobs_found = jobs_found + 1""",
            (today,),
        )
    return job_id


def update_status(job_id: int, status: str, notes: Optional[str] = None) -> None:
    """Update the status (and optionally notes) for a job."""
    with _connect() as conn:
        if notes is not None:
            conn.execute(
                "UPDATE jobs SET status = ?, notes = ? WHERE id = ?",
                (status, notes, job_id),
            )
        else:
            conn.execute(
                "UPDATE jobs SET status = ? WHERE id = ?",
                (status, job_id),
            )

        # Track response_date for terminal-ish statuses
        if status in ("interviewing", "rejected", "offer"):
            conn.execute(
                "UPDATE jobs SET response_date = ? WHERE id = ? AND response_date IS NULL",
                (datetime.now().isoformat(), job_id),
            )
            today = date.today().isoformat()
            conn.execute(
                """INSERT INTO daily_stats (date, responses_received)
                   VALUES (?, 1)
                   ON CONFLICT(date) DO UPDATE
                   SET responses_received = responses_received + 1""",
                (today,),
            )

        if status == "applied":
            conn.execute(
                "UPDATE jobs SET applied_date = ? WHERE id = ? AND applied_date IS NULL",
                (datetime.now().isoformat(), job_id),
            )
            today = date.today().isoformat()
            conn.execute(
                """INSERT INTO daily_stats (date, jobs_applied)
                   VALUES (?, 1)
                   ON CONFLICT(date) DO UPDATE
                   SET jobs_applied = jobs_applied + 1""",
                (today,),
            )


def get_jobs(
    status: Optional[str] = None, source: Optional[str] = None
) -> list[dict]:
    """Return jobs, optionally filtered by status and/or source."""
    query = "SELECT * FROM jobs WHERE 1=1"
    params: list = []
    if status:
        query += " AND status = ?"
        params.append(status)
    if source:
        query += " AND source = ?"
        params.append(source)
    query += " ORDER BY created_at DESC"

    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def get_stats() -> dict:
    """Return a dict with counts by status and total."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) as cnt FROM jobs GROUP BY status"
        ).fetchall()
    stats = {r["status"]: r["cnt"] for r in rows}
    stats["total"] = sum(stats.values())
    return stats


def is_duplicate(url: str) -> bool:
    """Check if a job URL already exists in the database."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM jobs WHERE url = ? LIMIT 1", (url,)
        ).fetchone()
    return row is not None


def export_csv(path: str) -> None:
    """Export all jobs to a CSV file."""
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC").fetchall()

    if not rows:
        print("No jobs to export.")
        return

    columns = rows[0].keys()
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for r in rows:
            writer.writerow(dict(r))
    print(f"Exported {len(rows)} jobs to {path}")


def get_daily_summary(target_date: Optional[str] = None) -> dict:
    """Return daily stats for a given date (ISO format). Defaults to today."""
    if target_date is None:
        target_date = date.today().isoformat()

    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM daily_stats WHERE date = ?", (target_date,)
        ).fetchone()

    if row:
        return dict(row)
    return {
        "date": target_date,
        "jobs_found": 0,
        "jobs_applied": 0,
        "responses_received": 0,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cli_status(args):
    """Show a rich table of all applications."""
    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        print("Install rich for pretty output:  pip install rich")
        # Fallback to plain text
        jobs = get_jobs(status=args.filter_status)
        for j in jobs:
            print(
                f"[{j['id']}] {j['status']:12s} | {j['company']:20s} | {j['title']} | {j['url'] or ''}"
            )
        return

    console = Console()
    jobs = get_jobs(status=args.filter_status)

    if not jobs:
        console.print("[yellow]No jobs found.[/yellow]")
        return

    table = Table(title="Job Applications Tracker", show_lines=True)
    table.add_column("ID", style="dim", width=5)
    table.add_column("Status", width=13)
    table.add_column("Company", width=20)
    table.add_column("Title", width=30)
    table.add_column("Source", width=11)
    table.add_column("Score", width=6, justify="right")
    table.add_column("Applied", width=12)
    table.add_column("URL", width=40, overflow="fold")

    status_colors = {
        "found": "blue",
        "applied": "cyan",
        "interviewing": "green",
        "rejected": "red",
        "offer": "bold green",
        "ghosted": "dim",
    }

    for j in jobs:
        color = status_colors.get(j["status"], "white")
        score_str = f"{j['match_score']:.0f}" if j["match_score"] is not None else "-"
        table.add_row(
            str(j["id"]),
            f"[{color}]{j['status']}[/{color}]",
            j["company"] or "",
            j["title"] or "",
            j["source"] or "",
            score_str,
            (j["applied_date"] or "")[:10],
            j["url"] or "",
        )

    console.print(table)

    # Summary line
    stats = get_stats()
    summary_parts = [f"{k}: {v}" for k, v in stats.items()]
    console.print(f"\n[bold]Summary:[/bold] {' | '.join(summary_parts)}")


def _cli_add(args):
    """Add a job from CLI arguments."""
    job = {
        "title": args.title,
        "company": args.company,
        "url": args.url,
    }
    if args.source:
        job["source"] = args.source
    if args.location:
        job["location"] = args.location
    if args.salary:
        job["salary_range"] = args.salary

    if args.url and is_duplicate(args.url):
        print(f"Duplicate: a job with URL {args.url} already exists.")
        return

    job_id = add_job(job)
    print(f"Added job #{job_id}: {args.title} at {args.company}")


def _cli_export(args):
    """Export jobs to CSV."""
    export_csv(args.output)


def main():
    init_db()

    parser = argparse.ArgumentParser(description="JobPilot Application Tracker")
    sub = parser.add_subparsers(dest="command")

    # status
    sp_status = sub.add_parser("status", help="Show all tracked applications")
    sp_status.add_argument("--filter-status", choices=[
        "found", "applied", "interviewing", "rejected", "offer", "ghosted"
    ], default=None, help="Filter by status")
    sp_status.set_defaults(func=_cli_status)

    # add
    sp_add = sub.add_parser("add", help="Add a new job")
    sp_add.add_argument("--title", required=True)
    sp_add.add_argument("--company", required=True)
    sp_add.add_argument("--url", default=None)
    sp_add.add_argument("--source", choices=["linkedin", "indeed", "greenhouse", "lever"])
    sp_add.add_argument("--location", default=None)
    sp_add.add_argument("--salary", default=None)
    sp_add.set_defaults(func=_cli_add)

    # export
    sp_export = sub.add_parser("export", help="Export jobs to CSV")
    sp_export.add_argument("--output", default="jobs.csv")
    sp_export.set_defaults(func=_cli_export)

    args = parser.parse_args()
    if hasattr(args, "func"):
        args.func(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
