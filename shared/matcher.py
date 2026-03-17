#!/usr/bin/env python3
"""
Job matching and scoring engine for JobPilot.

Parses PREFERENCES.md and scores jobs against user preferences.
Pure Python -- no LLM needed.
"""

import re
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# PREFERENCES.md parser
# ---------------------------------------------------------------------------


def load_preferences(preferences_md_path: str) -> dict:
    """
    Parse a PREFERENCES.md file into a structured dict.

    Expected markdown sections (case-insensitive, with ## headers):
        ## Titles / ## Target Titles / ## Desired Titles
        ## Skills / ## Stack / ## Tech Stack
        ## Location / ## Locations
        ## Salary / ## Compensation
        ## Dealbreakers / ## Deal Breakers

    Each section is parsed as a list of bullet items or comma-separated values.
    Salary section is parsed into min/max integers.

    Returns:
        {
            "titles": ["Software Engineer", "Backend Developer", ...],
            "skills": ["Python", "FastAPI", ...],
            "locations": ["Remote", "San Francisco, CA", ...],
            "salary_min": 120000,
            "salary_max": 200000,
            "dealbreakers": ["No remote", "Requires clearance", ...],
        }
    """
    path = Path(preferences_md_path)
    if not path.exists():
        raise FileNotFoundError(f"Preferences file not found: {path}")

    text = path.read_text()
    prefs: dict = {
        "titles": [],
        "skills": [],
        "locations": [],
        "salary_min": None,
        "salary_max": None,
        "dealbreakers": [],
    }

    # Split into sections by ## headers
    sections = _split_sections(text)

    for header, body in sections.items():
        header_lower = header.lower().strip()
        items = _parse_items(body)

        if any(kw in header_lower for kw in ("title", "role", "position")):
            prefs["titles"] = items
        elif any(kw in header_lower for kw in ("skill", "stack", "tech", "language")):
            prefs["skills"] = items
        elif any(kw in header_lower for kw in ("location", "city", "remote", "geo")):
            prefs["locations"] = items
        elif any(kw in header_lower for kw in ("salary", "compensation", "pay", "comp")):
            prefs["salary_min"], prefs["salary_max"] = _parse_salary(body, items)
        elif any(kw in header_lower for kw in ("dealbreaker", "deal breaker", "exclude", "avoid")):
            prefs["dealbreakers"] = items

    return prefs


def _split_sections(text: str) -> dict[str, str]:
    """Split markdown text into {header: body} by ## headers."""
    sections: dict[str, str] = {}
    current_header = None
    current_lines: list[str] = []

    for line in text.splitlines():
        m = re.match(r"^#{1,3}\s+(.+)", line)
        if m:
            if current_header is not None:
                sections[current_header] = "\n".join(current_lines)
            current_header = m.group(1).strip()
            current_lines = []
        else:
            current_lines.append(line)

    if current_header is not None:
        sections[current_header] = "\n".join(current_lines)

    return sections


def _parse_items(body: str) -> list[str]:
    """Extract list items from a markdown body (bullet points or comma-separated)."""
    items: list[str] = []

    # Try bullet points first
    for line in body.splitlines():
        line = line.strip()
        m = re.match(r"^[-*+]\s+(.+)", line)
        if m:
            item = m.group(1).strip().rstrip(".")
            items.append(item)

    if items:
        return items

    # Fall back to comma-separated on non-empty lines
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        for chunk in line.split(","):
            chunk = chunk.strip().rstrip(".")
            if chunk:
                items.append(chunk)

    return items


def _parse_salary(body: str, items: list[str]) -> tuple[Optional[int], Optional[int]]:
    """Extract salary min/max from section body."""
    text = body + " " + " ".join(items)

    # Match patterns like "$120k-$200k", "$120,000 - $200,000", "120k to 200k"
    numbers = re.findall(r"\$?([\d,]+)\s*[kK]?", text)
    parsed: list[int] = []
    for n in numbers:
        val = int(n.replace(",", ""))
        # Assume "k" notation if < 1000
        if val < 1000:
            val *= 1000
        parsed.append(val)

    if len(parsed) >= 2:
        return min(parsed), max(parsed)
    elif len(parsed) == 1:
        return parsed[0], None
    return None, None


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def score_job(job_dict: dict, preferences: dict) -> float:
    """
    Score a job from 0 to 100 based on how well it matches preferences.

    Breakdown:
        Title match:        30 points (exact 30, partial 15)
        Skills/stack match: 25 points (proportional to overlap)
        Location match:     20 points (exact 20, partial/remote 10)
        Salary in range:    15 points (in range 15, close 8)
        No dealbreakers:    10 points (binary -- 0 if any dealbreaker found)
    """
    score = 0.0

    # --- Title match (30 pts) ---
    score += _score_title(job_dict, preferences)

    # --- Skills match (25 pts) ---
    score += _score_skills(job_dict, preferences)

    # --- Location match (20 pts) ---
    score += _score_location(job_dict, preferences)

    # --- Salary match (15 pts) ---
    score += _score_salary(job_dict, preferences)

    # --- Dealbreakers (10 pts) ---
    score += _score_dealbreakers(job_dict, preferences)

    return round(min(score, 100.0), 1)


def _normalize(text: str) -> str:
    """Lowercase and strip punctuation for fuzzy matching."""
    return re.sub(r"[^a-z0-9\s+#]", "", text.lower()).strip()


def _score_title(job: dict, prefs: dict) -> float:
    job_title = _normalize(job.get("title", ""))
    if not job_title or not prefs.get("titles"):
        return 0.0

    for pref_title in prefs["titles"]:
        if _normalize(pref_title) == job_title:
            return 30.0

    # Partial: check if any preferred title words appear
    pref_words = set()
    for t in prefs["titles"]:
        pref_words.update(_normalize(t).split())

    job_words = set(job_title.split())
    # Remove common filler words
    filler = {"senior", "junior", "mid", "level", "i", "ii", "iii", "iv", "staff", "principal", "lead"}
    meaningful_pref = pref_words - filler
    meaningful_job = job_words - filler

    if meaningful_pref and meaningful_job:
        overlap = meaningful_pref & meaningful_job
        if overlap:
            ratio = len(overlap) / max(len(meaningful_pref), 1)
            return round(15.0 + 15.0 * ratio, 1)  # 15-30 for partial

    return 0.0


def _score_skills(job: dict, prefs: dict) -> float:
    if not prefs.get("skills"):
        return 0.0

    # Combine title + description for skill detection
    text = _normalize(
        (job.get("title", "") + " " + job.get("description", ""))
    )
    if not text:
        return 0.0

    matched = 0
    for skill in prefs["skills"]:
        skill_lower = _normalize(skill)
        # Check exact word boundary match for short skills like "go", "c"
        if len(skill_lower) <= 2:
            if re.search(rf"\b{re.escape(skill_lower)}\b", text):
                matched += 1
        else:
            if skill_lower in text:
                matched += 1

    if not prefs["skills"]:
        return 0.0

    ratio = matched / len(prefs["skills"])
    return round(25.0 * ratio, 1)


def _score_location(job: dict, prefs: dict) -> float:
    if not prefs.get("locations"):
        return 0.0

    job_location = _normalize(job.get("location", ""))
    if not job_location:
        return 0.0

    pref_locations = [_normalize(loc) for loc in prefs["locations"]]

    # Check for "remote" match
    if "remote" in job_location and "remote" in pref_locations:
        return 20.0

    # Exact match
    for ploc in pref_locations:
        if ploc == job_location:
            return 20.0

    # Partial match (city or state appears)
    for ploc in pref_locations:
        ploc_parts = set(ploc.split())
        job_parts = set(job_location.split())
        if ploc_parts & job_parts:
            return 10.0

    # Hybrid remote
    if "remote" in job_location or "hybrid" in job_location:
        return 10.0

    return 0.0


def _score_salary(job: dict, prefs: dict) -> float:
    salary_str = job.get("salary_range", "")
    if not salary_str or prefs.get("salary_min") is None:
        return 0.0

    # Parse salary range from job
    numbers = re.findall(r"\$?([\d,]+)\s*[kK]?", str(salary_str))
    if not numbers:
        return 0.0

    parsed = []
    for n in numbers:
        val = int(n.replace(",", ""))
        if val < 1000:
            val *= 1000
        parsed.append(val)

    job_max = max(parsed)
    job_min = min(parsed)

    pref_min = prefs.get("salary_min") or 0
    pref_max = prefs.get("salary_max") or float("inf")

    # Full range overlap
    if job_max >= pref_min and job_min <= pref_max:
        return 15.0

    # Close (within 10%)
    margin = pref_min * 0.10
    if job_max >= (pref_min - margin):
        return 8.0

    return 0.0


def _score_dealbreakers(job: dict, prefs: dict) -> float:
    if not prefs.get("dealbreakers"):
        return 10.0

    # Combine all job text
    text = _normalize(
        " ".join(
            str(job.get(k, ""))
            for k in ("title", "description", "location", "notes")
        )
    )

    for db in prefs["dealbreakers"]:
        if _normalize(db) in text:
            return 0.0

    return 10.0


# ---------------------------------------------------------------------------
# Filter & rank
# ---------------------------------------------------------------------------


def filter_and_rank(
    jobs: list[dict],
    preferences: dict,
    min_score: float = 60.0,
) -> list[dict]:
    """
    Score all jobs, filter by min_score, and return sorted (highest first).

    Each returned dict gets an added 'match_score' key.
    """
    scored = []
    for job in jobs:
        s = score_job(job, preferences)
        if s >= min_score:
            job_copy = dict(job)
            job_copy["match_score"] = s
            scored.append(job_copy)

    scored.sort(key=lambda j: j["match_score"], reverse=True)
    return scored


# ---------------------------------------------------------------------------
# CLI (for quick testing)
# ---------------------------------------------------------------------------


def main():
    import argparse
    import json

    parser = argparse.ArgumentParser(description="JobPilot Matcher")
    parser.add_argument("--preferences", "-p", required=True, help="Path to PREFERENCES.md")
    parser.add_argument("--job-json", "-j", help="Path to a JSON file with a job dict (for testing)")
    parser.add_argument("--min-score", type=float, default=60.0)
    args = parser.parse_args()

    prefs = load_preferences(args.preferences)
    print("Loaded preferences:")
    for k, v in prefs.items():
        print(f"  {k}: {v}")

    if args.job_json:
        with open(args.job_json) as f:
            job = json.load(f)
        s = score_job(job, prefs)
        print(f"\nJob score: {s}/100")
        print(f"  Title:        {_score_title(job, prefs)}/30")
        print(f"  Skills:       {_score_skills(job, prefs)}/25")
        print(f"  Location:     {_score_location(job, prefs)}/20")
        print(f"  Salary:       {_score_salary(job, prefs)}/15")
        print(f"  Dealbreakers: {_score_dealbreakers(job, prefs)}/10")


if __name__ == "__main__":
    main()
