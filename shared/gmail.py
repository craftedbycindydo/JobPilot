#!/usr/bin/env python3
"""
Gmail response monitor for JobPilot.

Uses the Gmail API to check for job-application-related emails,
classify them, and feed results back into the tracker.

Credentials: workspace/gmail_credentials.json (download from Google Cloud Console)
Token:       workspace/gmail_token.json (created after first OAuth flow)
"""

import argparse
import base64
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

# Resolve relative to this file's location: shared/ -> project root -> workspace/
WORKSPACE = Path(__file__).resolve().parent.parent / "workspace"
CREDENTIALS_PATH = WORKSPACE / "gmail_credentials.json"
TOKEN_PATH = WORKSPACE / "gmail_token.json"

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

# Senders we care about
JOB_SENDERS = [
    "@greenhouse.io",
    "@lever.co",
    "@myworkdayjobs.com",
    "no-reply@linkedin.com",
    "@indeed.com",
]

# Subject keywords that indicate job-related emails
SUBJECT_KEYWORDS = [
    "application",
    "interview",
    "position",
    "role",
    "opportunity",
    "candidacy",
    "candidate",
    "hiring",
    "offer",
    "assessment",
    "next steps",
    "thank you for applying",
    "we received your",
    "update on your",
]

# ---------------------------------------------------------------------------
# Classification keyword sets
# ---------------------------------------------------------------------------

_INTERVIEW_KEYWORDS = [
    "interview", "schedule", "calendar invite", "meet the team",
    "phone screen", "technical screen", "on-site", "virtual interview",
    "next round", "next steps", "availability", "time slot",
    "zoom link", "google meet", "teams meeting",
]

_REJECTION_KEYWORDS = [
    "unfortunately", "not moving forward", "decided not to",
    "other candidates", "not selected", "regret to inform",
    "will not be proceeding", "position has been filled",
    "no longer considering", "after careful consideration",
    "we have decided to move forward with",
]

_ASSESSMENT_KEYWORDS = [
    "assessment", "coding challenge", "take-home", "hackerrank",
    "codility", "codesignal", "leetcode", "technical test",
    "complete the following", "timed test", "online test",
]

_FOLLOWUP_KEYWORDS = [
    "follow up", "following up", "checking in", "any update",
    "wanted to reach out", "touching base", "circling back",
]


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def authenticate():
    """
    Run the OAuth2 flow (or load a cached token).
    Returns a gmail service object.
    """
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError:
        print(
            "Missing dependencies. Install them with:\n"
            "  pip install google-api-python-client google-auth-oauthlib"
        )
        raise SystemExit(1)

    creds = None

    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CREDENTIALS_PATH.exists():
                print(
                    f"Credentials file not found at {CREDENTIALS_PATH}\n"
                    "Download OAuth client JSON from Google Cloud Console and save it there."
                )
                raise SystemExit(1)

            flow = InstalledAppFlow.from_client_secrets_file(
                str(CREDENTIALS_PATH), SCOPES
            )
            creds = flow.run_local_server(port=0)

        # Save token for next run
        WORKSPACE.mkdir(parents=True, exist_ok=True)
        TOKEN_PATH.write_text(creds.to_json())
        print(f"Token saved to {TOKEN_PATH}")

    service = build("gmail", "v1", credentials=creds)
    return service


# ---------------------------------------------------------------------------
# Email fetching
# ---------------------------------------------------------------------------


def _parse_since(since_str: str) -> datetime:
    """Parse a relative time string like '7d', '24h', '2w' into a datetime."""
    match = re.match(r"^(\d+)([dhw])$", since_str.strip().lower())
    if not match:
        # Try ISO date
        return datetime.fromisoformat(since_str)
    amount, unit = int(match.group(1)), match.group(2)
    delta_map = {"d": timedelta(days=amount), "h": timedelta(hours=amount), "w": timedelta(weeks=amount)}
    return datetime.now() - delta_map[unit]


def _build_query(since_date: datetime) -> str:
    """Build a Gmail search query for job-related emails since a date."""
    date_str = since_date.strftime("%Y/%m/%d")

    # Build sender OR clauses
    sender_clauses = " OR ".join(f"from:{s}" for s in JOB_SENDERS)

    # Build subject OR clauses
    subject_clauses = " OR ".join(f'subject:"{kw}"' for kw in SUBJECT_KEYWORDS)

    query = f"after:{date_str} ({sender_clauses} OR {subject_clauses})"
    return query


def _extract_body_preview(payload: dict, max_len: int = 300) -> str:
    """Extract a text preview from a Gmail message payload."""
    parts = payload.get("parts", [])
    body_data = None

    # Try to get text/plain part first
    for part in parts:
        if part.get("mimeType") == "text/plain":
            body_data = part.get("body", {}).get("data")
            break

    # Fall back to top-level body
    if not body_data:
        body_data = payload.get("body", {}).get("data")

    # Fall back to first part with data
    if not body_data and parts:
        for part in parts:
            bd = part.get("body", {}).get("data")
            if bd:
                body_data = bd
                break

    if not body_data:
        return ""

    try:
        text = base64.urlsafe_b64decode(body_data).decode("utf-8", errors="replace")
    except Exception:
        return ""

    # Clean up whitespace
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def _extract_company(from_addr: str, subject: str) -> str:
    """Best-effort extraction of company name from sender or subject."""
    # Try to get domain from email
    email_match = re.search(r"@([\w.-]+)", from_addr)
    if email_match:
        domain = email_match.group(1).lower()
        # Skip generic senders
        generic = {"greenhouse.io", "lever.co", "myworkdayjobs.com", "linkedin.com", "indeed.com", "gmail.com"}
        if domain not in generic:
            # Use domain without TLD as company name
            company = domain.split(".")[0].replace("-", " ").title()
            return company

    # Try the display name portion of from
    name_match = re.match(r"^(.+?)\s*<", from_addr)
    if name_match:
        name = name_match.group(1).strip().strip('"')
        # Filter out generic names
        if name.lower() not in ("no-reply", "noreply", "donotreply"):
            return name

    # Try extracting from subject
    patterns = [
        r"(?:at|from|with)\s+([A-Z][\w\s&.]+?)(?:\s*[-|,]|\s+for\b)",
        r"^([A-Z][\w\s&.]+?)\s*[-|:]",
    ]
    for pat in patterns:
        m = re.search(pat, subject)
        if m:
            return m.group(1).strip()

    return "Unknown"


def _get_header(headers: list[dict], name: str) -> str:
    """Get a header value by name from Gmail message headers."""
    for h in headers:
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def check_responses(since_date: str = "7d") -> list[dict]:
    """
    Check Gmail for job-related responses.

    Args:
        since_date: relative string like '7d'/'24h'/'2w' or ISO date string.

    Returns:
        List of dicts with: from, subject, body_preview, date, company.
    """
    service = authenticate()
    since_dt = _parse_since(since_date)
    query = _build_query(since_dt)

    results = []
    page_token = None

    while True:
        resp = (
            service.users()
            .messages()
            .list(userId="me", q=query, maxResults=50, pageToken=page_token)
            .execute()
        )

        messages = resp.get("messages", [])
        if not messages:
            break

        for msg_stub in messages:
            msg = (
                service.users()
                .messages()
                .get(userId="me", id=msg_stub["id"], format="full")
                .execute()
            )
            payload = msg.get("payload", {})
            headers = payload.get("headers", [])

            from_addr = _get_header(headers, "From")
            subject = _get_header(headers, "Subject")
            date_str = _get_header(headers, "Date")
            body_preview = _extract_body_preview(payload)
            company = _extract_company(from_addr, subject)

            results.append({
                "from": from_addr,
                "subject": subject,
                "body_preview": body_preview,
                "date": date_str,
                "company": company,
            })

        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return results


def classify_response(email_dict: dict) -> str:
    """
    Classify an email as one of:
      interview_invite, rejection, assessment, follow_up, other

    Uses simple keyword matching on subject + body_preview.
    """
    text = (
        (email_dict.get("subject", "") + " " + email_dict.get("body_preview", ""))
        .lower()
    )

    # Check in priority order (rejection before interview, since rejections
    # sometimes mention "interview" in the past tense)
    for kw in _REJECTION_KEYWORDS:
        if kw in text:
            return "rejection"

    for kw in _ASSESSMENT_KEYWORDS:
        if kw in text:
            return "assessment"

    for kw in _INTERVIEW_KEYWORDS:
        if kw in text:
            return "interview_invite"

    for kw in _FOLLOWUP_KEYWORDS:
        if kw in text:
            return "follow_up"

    return "other"


def get_application_emails(since_date: str = "7d") -> list[dict]:
    """
    Convenience wrapper: fetch emails, classify each, and return enriched list.
    Each dict gets an extra 'classification' key.
    """
    emails = check_responses(since_date)
    for email in emails:
        email["classification"] = classify_response(email)
    return emails


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cli_auth(_args):
    """Run the OAuth flow."""
    service = authenticate()
    # Quick test
    profile = service.users().getProfile(userId="me").execute()
    print(f"Authenticated as {profile.get('emailAddress')}")
    print(f"Total messages: {profile.get('messagesTotal')}")


def _cli_check(args):
    """Check for job-related responses."""
    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        # Fallback
        emails = get_application_emails(args.since)
        for e in emails:
            print(f"[{e['classification']:17s}] {e['company']:20s} | {e['subject']}")
        print(f"\nTotal: {len(emails)} emails")
        return

    console = Console()
    emails = get_application_emails(args.since)

    if not emails:
        console.print("[yellow]No job-related emails found.[/yellow]")
        return

    table = Table(title=f"Job Emails (since {args.since})", show_lines=True)
    table.add_column("Type", width=17)
    table.add_column("Company", width=20)
    table.add_column("Subject", width=40)
    table.add_column("Date", width=18)
    table.add_column("Preview", width=50, overflow="fold")

    type_colors = {
        "interview_invite": "bold green",
        "rejection": "red",
        "assessment": "yellow",
        "follow_up": "cyan",
        "other": "dim",
    }

    for e in emails:
        color = type_colors.get(e["classification"], "white")
        table.add_row(
            f"[{color}]{e['classification']}[/{color}]",
            e["company"],
            e["subject"][:40],
            e["date"][:18] if e["date"] else "",
            e["body_preview"][:50],
        )

    console.print(table)

    # Summary
    from collections import Counter
    counts = Counter(e["classification"] for e in emails)
    summary = " | ".join(f"{k}: {v}" for k, v in counts.most_common())
    console.print(f"\n[bold]Total: {len(emails)}[/bold] -- {summary}")


def main():
    parser = argparse.ArgumentParser(description="JobPilot Gmail Monitor")
    sub = parser.add_subparsers(dest="command")

    # auth
    sp_auth = sub.add_parser("auth", help="Run Gmail OAuth flow")
    sp_auth.set_defaults(func=_cli_auth)

    # check
    sp_check = sub.add_parser("check", help="Check for job-related emails")
    sp_check.add_argument(
        "--since", default="7d",
        help="Time window: '7d', '24h', '2w', or ISO date (default: 7d)",
    )
    sp_check.set_defaults(func=_cli_check)

    args = parser.parse_args()
    if hasattr(args, "func"):
        args.func(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
