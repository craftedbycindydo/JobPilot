"""Ashby job board automation.

Uses the Ashby public Posting API for search/listing (no auth needed),
and Playwright for application submission.

API: GET https://api.ashbyhq.com/posting-api/job-board/{board_name}?includeCompensation=true
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path

import click
import httpx
from playwright.async_api import async_playwright, Page, TimeoutError as PwTimeout
from rich.console import Console
from rich.table import Table

from .base import JobSite
from ..stealth import create_stealth_context

logger = logging.getLogger(__name__)
console = Console()

API_BASE = "https://api.ashbyhq.com/posting-api/job-board"

# ---------------------------------------------------------------------------
# Companies known to use Ashby (expandable list)
# ---------------------------------------------------------------------------
KNOWN_BOARDS = [
    "notion", "linear", "vercel", "ramp", "brex",
    "retool", "dbt-labs", "ashby",
]


# ======================================================================
# API Client (no browser needed)
# ======================================================================

class AshbyAPI:
    """Pure HTTP client for the Ashby public Posting API."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client or httpx.AsyncClient(timeout=30)
        self._owns_client = client is None

    async def close(self):
        if self._owns_client:
            await self._client.aclose()

    async def list_jobs(
        self, board_name: str, include_compensation: bool = True
    ) -> list[dict]:
        """List all jobs on a board. Returns raw API job objects."""
        params = {}
        if include_compensation:
            params["includeCompensation"] = "true"
        resp = await self._client.get(
            f"{API_BASE}/{board_name}", params=params
        )
        if resp.status_code != 200:
            logger.warning("Ashby API %d for board=%s", resp.status_code, board_name)
            return []
        data = resp.json()
        return data.get("jobs", [])

    async def search_jobs(
        self,
        boards: list[str],
        keywords: list[str],
        locations: list[str] | None = None,
        max_per_board: int = 50,
    ) -> list[dict]:
        """Search multiple boards in parallel, filter client-side by keywords."""
        tasks = [
            self._search_board(b, keywords, locations, max_per_board)
            for b in boards
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        jobs: list[dict] = []
        for r in results:
            if isinstance(r, list):
                jobs.extend(r)
            elif isinstance(r, Exception):
                logger.warning("Ashby board search failed: %s", r)
        return jobs

    async def _search_board(
        self,
        board: str,
        keywords: list[str],
        locations: list[str] | None,
        max_per_board: int,
    ) -> list[dict]:
        raw = await self.list_jobs(board, include_compensation=True)
        matched: list[dict] = []
        kw_lower = [k.lower() for k in keywords]
        loc_lower = [k.lower() for k in (locations or [])]

        for j in raw:
            title = j.get("title", "").lower()
            dept = j.get("department", "") or ""
            team = j.get("team", "") or ""
            desc_plain = j.get("descriptionPlain", "") or ""
            searchable = f"{title} {dept.lower()} {team.lower()} {desc_plain.lower()}"

            # Keyword match: any keyword in title, department, team, or description
            if not any(kw in searchable for kw in kw_lower):
                continue

            # Location filter (if specified)
            is_remote = j.get("isRemote", False)
            primary_loc = j.get("location", "") or ""
            secondary_locs = [sl.get("location", "") for sl in (j.get("secondaryLocations", []) or [])]
            all_locs = f"{primary_loc} {' '.join(secondary_locs)}".lower()

            if loc_lower:
                loc_match = any(lk in all_locs for lk in loc_lower)
                remote_match = is_remote and any(lk in ("remote", "anywhere") for lk in loc_lower)
                if not loc_match and not remote_match:
                    continue

            # Build compensation string
            compensation = j.get("compensation", {}) or {}
            comp_str = ""
            if compensation:
                comp_range = compensation.get("compensationTierSummary", "")
                if comp_range:
                    comp_str = comp_range

            employment_type = j.get("employmentType", "")
            workplace_type = j.get("workplaceType", "")

            matched.append({
                "id": j.get("id", ""),
                "title": j.get("title", ""),
                "company": board,
                "location": primary_loc,
                "secondary_locations": [sl.get("location", "") for sl in (j.get("secondaryLocations", []) or [])],
                "is_remote": is_remote,
                "workplace_type": workplace_type,
                "department": dept,
                "team": team,
                "employment_type": employment_type,
                "compensation": comp_str,
                "url": j.get("jobUrl", ""),
                "apply_url": j.get("applyUrl", ""),
                "source": "ashby",
                "posted_at": j.get("publishedAt", ""),
                "description_snippet": _strip_html(j.get("descriptionHtml", "") or "")[:300],
            })
            if len(matched) >= max_per_board:
                break

        logger.info("Ashby %s: %d/%d matched", board, len(matched), len(raw))
        return matched


# ======================================================================
# Playwright-based applier (browser needed for form submission)
# ======================================================================

class Ashby(JobSite):
    SITE_NAME = "ashby"

    async def login(self, credentials: dict) -> None:
        logger.info("Ashby job boards are public -- login is not required.")

    async def search(self, query: str, filters: dict | None = None) -> list[dict]:
        """Search via API (no browser needed)."""
        filters = filters or {}
        boards = filters.get("boards", KNOWN_BOARDS)
        if isinstance(boards, str):
            boards = [b.strip() for b in boards.split(",")]
        keywords = [kw.strip() for kw in query.split(",") if kw.strip()]
        locations = filters.get("locations", [])
        if isinstance(locations, str):
            locations = [locations]

        api = AshbyAPI()
        try:
            return await api.search_jobs(
                boards=boards,
                keywords=keywords,
                locations=locations,
                max_per_board=filters.get("max_per_board", 50),
            )
        finally:
            await api.close()

    async def apply(
        self, job: dict, resume_path: str, cover_letter: str = ""
    ) -> bool:
        """Apply via browser form submission."""
        page = await self._ensure_page()
        url = job.get("apply_url") or job.get("url", "")
        if not url:
            logger.error("Job dict has no URL.")
            return False

        try:
            await page.goto(url, wait_until="domcontentloaded")
            await self._anti_detect_delay(2, 3)

            # Click "Apply" if not already on the form
            apply_btn = page.locator(
                'a:has-text("Apply"), button:has-text("Apply")'
            ).first
            try:
                if await apply_btn.is_visible(timeout=5_000):
                    await apply_btn.click()
                    await self._anti_detect_delay(2, 3)
            except PwTimeout:
                pass

            # Fill standard fields (Ashby forms use data-testid or name attrs)
            await self._fill_field(page, 'input[name="name"], input[name="_systemfield_name"]', job.get("full_name", ""))
            await self._fill_field(page, 'input[name="email"], input[name="_systemfield_email"]', job.get("email", ""))
            await self._fill_field(page, 'input[name="phone"], input[name="_systemfield_phone"]', job.get("phone", ""))
            await self._fill_field(page, 'input[name="location"], input[name="currentLocation"]', job.get("applicant_location", ""))
            await self._fill_field(page, 'input[name="linkedInUrl"], input[name="linkedin"]', job.get("linkedin_url", ""))

            # Resume upload
            resume_input = page.locator(
                'input[type="file"][name*="resume"], input[type="file"]'
            ).first
            if await resume_input.count() and Path(resume_path).exists():
                await resume_input.set_input_files(resume_path)
                await self._anti_detect_delay(2, 3)

            # Cover letter textarea
            cl_textarea = page.locator(
                'textarea[name*="cover_letter"], textarea[name*="coverLetter"]'
            ).first
            if await cl_textarea.count() and cover_letter:
                await cl_textarea.fill(cover_letter)
                await self._anti_detect_delay(0.5, 1)

            # Attempt to fill custom required fields
            await self._fill_custom_questions(page, job)

            # Submit
            submit_btn = page.locator(
                'button[type="submit"], button:has-text("Submit")'
            ).first
            if await submit_btn.is_visible(timeout=3_000):
                await submit_btn.click()
                await self._anti_detect_delay(2, 4)

                success = page.locator(
                    'div:has-text("Application submitted"), '
                    'h1:has-text("Thanks"), h2:has-text("Thanks"), '
                    'div:has-text("Thank you")'
                )
                if await success.first.is_visible(timeout=8_000):
                    logger.info("Ashby application submitted: %s", job.get("title"))
                    return True

            await self._save_screenshot("ashby_apply_end")
            return False

        except Exception as exc:
            logger.error("Ashby apply failed for %s: %s", url, exc)
            await self._save_screenshot("ashby_error")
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
                        const label = el.closest('.ashby-application-form-field-wrapper, .field')?.querySelector('label');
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
    """Ashby job board automation CLI."""
    pass


@cli.command()
@click.option("--keywords", "-k", required=True, help="Comma-separated keywords (e.g. 'backend,python')")
@click.option("--boards", "-b", default=None, help="Comma-separated board slugs. Defaults to known Ashby boards.")
@click.option("--locations", "-l", default=None, help="Comma-separated location filters (e.g. 'remote,new york')")
@click.option("--max-per-board", default=50, help="Max results per board.")
@click.option("--output", "-o", default=None, help="Save results to JSON file.")
def search(keywords: str, boards: str | None, locations: str | None, max_per_board: int, output: str | None):
    """Search Ashby boards via API (no browser needed)."""

    async def _search():
        board_list = [b.strip() for b in boards.split(",")] if boards else KNOWN_BOARDS
        loc_list = [l.strip() for l in locations.split(",")] if locations else []

        api = AshbyAPI()
        try:
            jobs = await api.search_jobs(
                boards=board_list,
                keywords=[k.strip() for k in keywords.split(",")],
                locations=loc_list,
                max_per_board=max_per_board,
            )
        finally:
            await api.close()

        table = Table(title=f"Ashby Jobs ({len(jobs)} found)")
        table.add_column("#", style="dim", width=4)
        table.add_column("Title", style="bold", max_width=40)
        table.add_column("Company", style="cyan")
        table.add_column("Location", max_width=25)
        table.add_column("Remote", width=6)
        table.add_column("Comp", max_width=25)
        table.add_column("URL", overflow="fold", max_width=45)
        for idx, j in enumerate(jobs, 1):
            table.add_row(
                str(idx), j["title"], j["company"], j["location"],
                "Yes" if j.get("is_remote") else "No",
                j.get("compensation", ""),
                j["url"],
            )
        console.print(table)

        if output:
            Path(output).write_text(json.dumps(jobs, indent=2))
            console.print(f"[green]Saved {len(jobs)} jobs to {output}[/green]")

    _run(_search())


@cli.command()
@click.option("--board", "-b", required=True, help="Company board slug (e.g. 'notion').")
def list_all(board: str):
    """List all jobs on an Ashby board (no filtering)."""

    async def _list():
        api = AshbyAPI()
        try:
            jobs = await api.list_jobs(board, include_compensation=True)
        finally:
            await api.close()

        table = Table(title=f"{board} -- All Jobs ({len(jobs)})")
        table.add_column("#", style="dim", width=4)
        table.add_column("Title", style="bold", max_width=40)
        table.add_column("Location", max_width=30)
        table.add_column("Remote", width=6)
        table.add_column("Department", max_width=25)
        for idx, j in enumerate(jobs, 1):
            table.add_row(
                str(idx),
                j.get("title", ""),
                j.get("location", ""),
                "Yes" if j.get("isRemote") else "No",
                j.get("department", ""),
            )
        console.print(table)

    _run(_list())


@cli.command()
@click.option("--job-url", required=True, help="Direct Ashby job posting or apply URL.")
@click.option("--resume", required=True, type=click.Path(exists=True))
@click.option("--cover-letter", default="", help="Path to cover letter text file.")
@click.option("--full-name", required=True)
@click.option("--email", required=True)
@click.option("--phone", default="")
@click.option("--linkedin-url", default="")
@click.option("--browser-profile", default=None)
@click.option("--headless", is_flag=True, default=False)
def apply(
    job_url: str, resume: str, cover_letter: str,
    full_name: str, email: str, phone: str, linkedin_url: str,
    browser_profile: str | None, headless: bool,
):
    """Apply to an Ashby job via browser automation."""
    cl_text = ""
    if cover_letter:
        cl_text = Path(cover_letter).read_text()

    async def _apply():
        async with async_playwright() as pw:
            ctx = await create_stealth_context(pw, profile_dir=browser_profile, headless=headless)
            site = Ashby(ctx)
            ok = await site.apply(
                {
                    "url": job_url, "title": job_url,
                    "full_name": full_name,
                    "email": email, "phone": phone,
                    "linkedin_url": linkedin_url,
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
