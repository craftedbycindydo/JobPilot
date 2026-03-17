"""Greenhouse job board automation.

Uses the public Greenhouse Job Board API for search/listing (no auth needed),
and Playwright for application submission (API POST requires company's key).

API docs: https://developers.greenhouse.io/job-board.html
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from pathlib import Path
from urllib.parse import quote_plus

import click
import httpx
from playwright.async_api import async_playwright, Page, TimeoutError as PwTimeout
from rich.console import Console
from rich.table import Table

from .base import JobSite
from ..stealth import create_stealth_context

logger = logging.getLogger(__name__)
console = Console()

API_BASE = "https://boards-api.greenhouse.io/v1/boards"

# ---------------------------------------------------------------------------
# Companies known to use Greenhouse (expandable list)
# ---------------------------------------------------------------------------
KNOWN_BOARDS = [
    "gitlab", "airbnb", "stripe", "coinbase", "cloudflare",
    "twitch", "databricks", "figma", "notion", "plaid",
    "square", "airtable", "brex", "gusto", "rippling",
    "ramp", "vercel", "supabase", "linear", "retool",
    "dbt", "hashicorp", "grafana", "snyk", "datadog",
    "mongodb", "elastic", "confluent", "cockroachlabs",
    "planetscale", "neon", "turso", "fly", "railway",
    "render", "netlify", "prisma", "temporal", "pulumi",
]


# ======================================================================
# API Client (no browser needed)
# ======================================================================

class GreenhouseAPI:
    """Pure HTTP client for the Greenhouse Job Board API."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client or httpx.AsyncClient(timeout=30)
        self._owns_client = client is None

    async def close(self):
        if self._owns_client:
            await self._client.aclose()

    async def list_jobs(
        self, board: str, content: bool = True
    ) -> list[dict]:
        """List all jobs on a board. Returns raw API job objects."""
        params = {}
        if content:
            params["content"] = "true"
        resp = await self._client.get(
            f"{API_BASE}/{board}/jobs", params=params
        )
        if resp.status_code != 200:
            logger.warning("Greenhouse API %d for board=%s", resp.status_code, board)
            return []
        return resp.json().get("jobs", [])

    async def get_job(
        self, board: str, job_id: int | str, questions: bool = True
    ) -> dict | None:
        """Get a single job with optional application questions."""
        params = {}
        if questions:
            params["questions"] = "true"
        resp = await self._client.get(
            f"{API_BASE}/{board}/jobs/{job_id}", params=params
        )
        if resp.status_code != 200:
            return None
        return resp.json()

    async def search_jobs(
        self,
        boards: list[str],
        keywords: list[str],
        location_keywords: list[str] | None = None,
        max_per_board: int = 50,
    ) -> list[dict]:
        """Search multiple boards in parallel, filter by keywords."""
        tasks = [self._search_board(b, keywords, location_keywords, max_per_board) for b in boards]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        jobs = []
        for r in results:
            if isinstance(r, list):
                jobs.extend(r)
            elif isinstance(r, Exception):
                logger.warning("Board search failed: %s", r)
        return jobs

    async def _search_board(
        self,
        board: str,
        keywords: list[str],
        location_keywords: list[str] | None,
        max_per_board: int,
    ) -> list[dict]:
        raw = await self.list_jobs(board, content=True)
        matched = []
        kw_lower = [k.lower() for k in keywords]
        loc_lower = [k.lower() for k in (location_keywords or [])]

        for j in raw:
            title = j.get("title", "").lower()
            loc = j.get("location", {}).get("name", "").lower()
            content_text = _strip_html(j.get("content", "")).lower()
            searchable = f"{title} {content_text}"

            # Keyword match: any keyword in title or description
            if not any(kw in searchable for kw in kw_lower):
                continue

            # Location filter (if specified)
            if loc_lower and not any(lk in loc for lk in loc_lower):
                if "remote" not in loc:
                    continue

            depts = [d["name"] for d in j.get("departments", [])]
            matched.append({
                "id": str(j["id"]),
                "title": j["title"],
                "company": board,
                "location": j.get("location", {}).get("name", ""),
                "url": j.get("absolute_url", f"https://boards.greenhouse.io/{board}/jobs/{j['id']}"),
                "source": "greenhouse",
                "departments": depts,
                "posted_at": j.get("updated_at", ""),
                "description_snippet": _strip_html(j.get("content", ""))[:300],
            })
            if len(matched) >= max_per_board:
                break

        logger.info("Board %s: %d/%d matched", board, len(matched), len(raw))
        return matched

    async def get_application_fields(self, board: str, job_id: str) -> list[dict]:
        """Get the application form fields for a job."""
        job = await self.get_job(board, job_id, questions=True)
        if not job:
            return []
        questions = job.get("questions", [])
        fields = []
        for q in questions:
            for f in q.get("fields", []):
                fields.append({
                    "name": f.get("name", ""),
                    "type": f.get("type", ""),
                    "required": f.get("required", False),
                    "label": q.get("label", ""),
                    "values": [v.get("label", "") for v in f.get("values", [])],
                })
        return fields


# ======================================================================
# Playwright-based applier (browser needed for form submission)
# ======================================================================

class Greenhouse(JobSite):
    SITE_NAME = "greenhouse"
    BASE = "https://boards.greenhouse.io"

    async def login(self, credentials: dict) -> None:
        logger.info("Greenhouse boards are public -- login is not required.")

    async def search(self, query: str, filters: dict | None = None) -> list[dict]:
        """Search via API (no browser needed). Falls back to browser if API fails."""
        filters = filters or {}
        boards = filters.get("boards", KNOWN_BOARDS[:10])
        if isinstance(boards, str):
            boards = [boards]
        keywords = [kw.strip() for kw in query.split(",") if kw.strip()]
        location_keywords = filters.get("locations", [])
        if isinstance(location_keywords, str):
            location_keywords = [location_keywords]

        api = GreenhouseAPI()
        try:
            jobs = await api.search_jobs(
                boards=boards,
                keywords=keywords,
                location_keywords=location_keywords,
                max_per_board=filters.get("max_per_board", 50),
            )
            return jobs
        finally:
            await api.close()

    async def apply(
        self, job: dict, resume_path: str, cover_letter: str = ""
    ) -> bool:
        """Apply via browser form submission."""
        page = await self._ensure_page()
        url = job.get("url", "")
        if not url:
            logger.error("Job dict has no URL.")
            return False

        # If URL points to company site, try the greenhouse board URL
        if "boards.greenhouse.io" not in url and "greenhouse.io" not in url:
            board = job.get("company", "")
            job_id = job.get("id", "")
            if board and job_id:
                url = f"{self.BASE}/{board}/jobs/{job_id}"

        try:
            await page.goto(url, wait_until="domcontentloaded")
            await self._anti_detect_delay(2, 3)

            # Click "Apply for this job" if present
            apply_link = page.locator(
                'a:has-text("Apply for this job"), a:has-text("Apply Now"), a#apply_button'
            ).first
            try:
                if await apply_link.is_visible(timeout=5_000):
                    await apply_link.click()
                    await self._anti_detect_delay(2, 3)
            except PwTimeout:
                pass  # Already on the application form

            # Fill standard fields
            await self._fill_field(page, 'input[name="job_application[first_name]"]', job.get("first_name", ""))
            await self._fill_field(page, 'input[name="job_application[last_name]"]', job.get("last_name", ""))
            await self._fill_field(page, 'input[name="job_application[email]"]', job.get("email", ""))
            await self._fill_field(page, 'input[name="job_application[phone]"]', job.get("phone", ""))
            await self._fill_field(page, 'input[name="job_application[location]"]', job.get("applicant_location", ""))

            # Resume upload
            resume_input = page.locator(
                'input[type="file"][name*="resume"], input[type="file"]'
            ).first
            if await resume_input.count() and Path(resume_path).exists():
                await resume_input.set_input_files(resume_path)
                await self._anti_detect_delay()

            # Cover letter textarea
            cl_textarea = page.locator(
                'textarea[name*="cover_letter"], textarea[id*="cover_letter"]'
            ).first
            if await cl_textarea.count() and cover_letter:
                await cl_textarea.fill(cover_letter)
                await self._anti_detect_delay(0.5, 1)

            # Attempt custom required fields
            await self._fill_custom_questions(page, job)

            # Submit
            submit_btn = page.locator(
                'input[type="submit"], button[type="submit"]'
            ).first
            if await submit_btn.is_visible(timeout=3_000):
                await submit_btn.click()
                await self._anti_detect_delay(2, 4)

                success = page.locator(
                    'div#application_confirmation, h1:has-text("Application submitted"), '
                    '.flash-success, h1:has-text("Thanks")'
                )
                if await success.is_visible(timeout=8_000):
                    logger.info("Greenhouse application submitted: %s", job.get("title"))
                    return True

            await self._save_screenshot("greenhouse_apply_end")
            return False

        except Exception as exc:
            logger.error("Greenhouse apply failed for %s: %s", url, exc)
            await self._save_screenshot("greenhouse_error")
            return False

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _fill_field(page: Page, selector: str, value: str) -> None:
        if not value:
            return
        el = page.locator(selector).first
        if await el.count():
            current = await el.input_value()
            if not current:
                await el.fill(value)

    async def _fill_custom_questions(self, page: Page, job: dict) -> None:
        """Best-effort fill for custom required fields."""
        inputs = page.locator(
            'input[type="text"][required], input[type="url"][required], textarea[required]'
        )
        for i in range(await inputs.count()):
            inp = inputs.nth(i)
            if await inp.input_value() == "":
                label_text = await inp.evaluate(
                    """el => {
                        const label = el.closest('.field')?.querySelector('label');
                        return label ? label.innerText : '';
                    }"""
                )
                answer = job.get(label_text.lower().replace(" ", "_"), "N/A")
                await inp.fill(str(answer))


# ======================================================================
# Utilities
# ======================================================================

def _strip_html(html: str) -> str:
    """Remove HTML tags, returning plain text."""
    return re.sub(r"<[^>]+>", " ", html).strip()


# ======================================================================
# CLI
# ======================================================================

def _run(coro):
    asyncio.run(coro)


@click.group()
def cli():
    """Greenhouse job board automation CLI."""
    pass


@cli.command()
@click.option("--keywords", "-k", required=True, help="Comma-separated keywords (e.g. 'backend engineer,python')")
@click.option("--boards", "-b", default=None, help="Comma-separated board slugs. Defaults to top tech companies.")
@click.option("--locations", "-l", default=None, help="Comma-separated location filters (e.g. 'remote,new york')")
@click.option("--max-per-board", default=20, help="Max results per board.")
@click.option("--output", "-o", default=None, help="Save results to JSON file.")
def search(keywords: str, boards: str | None, locations: str | None, max_per_board: int, output: str | None):
    """Search Greenhouse boards via API (no browser needed)."""

    async def _search():
        board_list = [b.strip() for b in boards.split(",")] if boards else KNOWN_BOARDS
        loc_list = [l.strip() for l in locations.split(",")] if locations else []

        api = GreenhouseAPI()
        try:
            jobs = await api.search_jobs(
                boards=board_list,
                keywords=[k.strip() for k in keywords.split(",")],
                location_keywords=loc_list,
                max_per_board=max_per_board,
            )
        finally:
            await api.close()

        table = Table(title=f"Greenhouse Jobs ({len(jobs)} found)")
        table.add_column("#", style="dim", width=4)
        table.add_column("Title", style="bold", max_width=40)
        table.add_column("Company", style="cyan")
        table.add_column("Location", max_width=30)
        table.add_column("URL", overflow="fold", max_width=50)
        for idx, j in enumerate(jobs, 1):
            table.add_row(str(idx), j["title"], j["company"], j["location"], j["url"])
        console.print(table)

        if output:
            Path(output).write_text(json.dumps(jobs, indent=2))
            console.print(f"[green]Saved {len(jobs)} jobs to {output}[/green]")

    _run(_search())


@cli.command()
@click.option("--board", "-b", required=True, help="Company board slug.")
@click.option("--job-id", required=True, help="Greenhouse job ID.")
def questions(board: str, job_id: str):
    """Show application form fields for a job."""

    async def _questions():
        api = GreenhouseAPI()
        try:
            fields = await api.get_application_fields(board, job_id)
        finally:
            await api.close()

        table = Table(title=f"Application Fields ({len(fields)})")
        table.add_column("Label", style="bold")
        table.add_column("Type")
        table.add_column("Required", style="red")
        table.add_column("Options", overflow="fold", max_width=40)
        for f in fields:
            opts = ", ".join(f["values"][:5]) if f["values"] else ""
            table.add_row(f["label"], f["type"], "YES" if f["required"] else "no", opts)
        console.print(table)

    _run(_questions())


@cli.command()
@click.option("--job-url", required=True, help="Direct Greenhouse job posting URL.")
@click.option("--resume", required=True, type=click.Path(exists=True))
@click.option("--cover-letter", default="", help="Path to cover letter text file.")
@click.option("--first-name", required=True)
@click.option("--last-name", required=True)
@click.option("--email", required=True)
@click.option("--phone", default="")
@click.option("--browser-profile", default=None)
@click.option("--headless", is_flag=True, default=False)
def apply(
    job_url: str, resume: str, cover_letter: str,
    first_name: str, last_name: str, email: str, phone: str,
    browser_profile: str | None, headless: bool,
):
    """Apply to a Greenhouse job via browser automation."""
    cl_text = ""
    if cover_letter:
        cl_text = Path(cover_letter).read_text()

    async def _apply():
        async with async_playwright() as pw:
            ctx = await create_stealth_context(pw, profile_dir=browser_profile, headless=headless)
            site = Greenhouse(ctx)
            ok = await site.apply(
                {
                    "url": job_url, "title": job_url,
                    "first_name": first_name, "last_name": last_name,
                    "email": email, "phone": phone,
                },
                resume_path=resume, cover_letter=cl_text,
            )
            if ok:
                console.print("[green]Application submitted![/green]")
            else:
                console.print("[red]Application may have failed -- check screenshots.[/red]")
            await ctx.close()

    _run(_apply())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    cli()
