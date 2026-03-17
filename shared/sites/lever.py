"""Lever job board automation.

Uses the public Lever Postings API for search/listing (no auth needed),
and Playwright for application submission (browser needed for form filling).

API docs: https://github.com/lever/postings-api
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from datetime import datetime, timezone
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

API_BASE = "https://api.lever.co/v0/postings"

# ---------------------------------------------------------------------------
# Companies known to use Lever (expandable list)
# ---------------------------------------------------------------------------
KNOWN_COMPANIES = [
    "spotify", "palantir", "cloudflare", "leverdemo",
    # NOTE: Many companies have migrated away from Lever.
    # Discovery tip: check jobs.lever.co/{slug} for any company.
    # Add working slugs here as you find them.
]


# ======================================================================
# API Client (no browser needed)
# ======================================================================

class LeverAPI:
    """Pure HTTP client for the Lever Postings API."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client or httpx.AsyncClient(timeout=30)
        self._owns_client = client is None

    async def close(self):
        if self._owns_client:
            await self._client.aclose()

    async def list_jobs(
        self,
        company: str,
        filters: dict | None = None,
    ) -> list[dict]:
        """List postings for a company. Returns raw API posting objects.

        Supported filter keys: location, commitment, team, department, level.
        Pagination is handled automatically via skip/limit.
        """
        filters = filters or {}
        params: dict = {"mode": "json"}

        # Map filter keys to API query parameters
        for key in ("location", "commitment", "team", "department", "level"):
            if key in filters and filters[key]:
                params[key] = filters[key]

        limit = filters.get("limit", 100)
        params["limit"] = limit
        skip = 0
        all_postings: list[dict] = []

        while True:
            params["skip"] = skip
            resp = await self._client.get(
                f"{API_BASE}/{company}", params=params
            )
            data = resp.json()

            # Lever sometimes returns 404 status but still sends data
            if isinstance(data, dict) and not data.get("ok", True):
                logger.warning("Lever API error for company=%s: %s", company, data.get("error", "unknown"))
                break

            if resp.status_code not in (200, 404) or not isinstance(data, list):
                logger.warning("Lever API %d for company=%s", resp.status_code, company)
                break

            postings = data
            if not isinstance(postings, list) or not postings:
                break

            all_postings.extend(postings)

            # If we got fewer than the limit, we've exhausted results
            if len(postings) < limit:
                break
            skip += limit

        return all_postings

    async def search_jobs(
        self,
        companies: list[str],
        keywords: list[str],
        locations: list[str] | None = None,
        max_per_board: int = 50,
    ) -> list[dict]:
        """Search multiple company boards in parallel, filter by keywords client-side."""
        tasks = [
            self._search_company(c, keywords, locations, max_per_board)
            for c in companies
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        jobs = []
        for r in results:
            if isinstance(r, list):
                jobs.extend(r)
            elif isinstance(r, Exception):
                logger.warning("Company search failed: %s", r)
        return jobs

    async def _search_company(
        self,
        company: str,
        keywords: list[str],
        locations: list[str] | None,
        max_per_board: int,
    ) -> list[dict]:
        raw = await self.list_jobs(company)
        matched = []
        kw_lower = [k.lower() for k in keywords]
        loc_lower = [k.lower() for k in (locations or [])]

        for p in raw:
            title = p.get("text", "").lower()
            categories = p.get("categories", {})
            loc = categories.get("location", "").lower()
            commitment = categories.get("commitment", "").lower()
            team = categories.get("team", "").lower()
            department = categories.get("department", "").lower()
            description = p.get("descriptionPlain", "").lower()
            searchable = f"{title} {description} {team} {department}"

            # Keyword match: any keyword in title or description
            if not any(kw in searchable for kw in kw_lower):
                continue

            # Location filter (if specified)
            if loc_lower:
                workplace = p.get("workplaceType", "").lower()
                loc_searchable = f"{loc} {workplace}"
                if not any(lk in loc_searchable for lk in loc_lower):
                    continue

            # Build salary string
            salary_str = ""
            salary = p.get("salaryRange")
            if salary and salary.get("min") is not None:
                currency = salary.get("currency", "USD")
                interval = salary.get("interval", "year")
                salary_str = f"{currency} {salary['min']:,}"
                if salary.get("max"):
                    salary_str += f" - {salary['max']:,}"
                salary_str += f" / {interval}"

            # Format posted date
            posted_at = ""
            created = p.get("createdAt")
            if created:
                try:
                    posted_at = datetime.fromtimestamp(
                        created / 1000, tz=timezone.utc
                    ).strftime("%Y-%m-%d")
                except (ValueError, TypeError, OSError):
                    pass

            matched.append({
                "id": p.get("id", ""),
                "title": p.get("text", ""),
                "company": company,
                "location": categories.get("location", ""),
                "commitment": categories.get("commitment", ""),
                "team": categories.get("team", ""),
                "department": categories.get("department", ""),
                "url": p.get("hostedUrl", f"https://jobs.lever.co/{company}/{p.get('id', '')}"),
                "apply_url": p.get("applyUrl", ""),
                "salary": salary_str,
                "workplace_type": p.get("workplaceType", ""),
                "source": "lever",
                "posted_at": posted_at,
                "description_snippet": p.get("descriptionPlain", "")[:300],
            })
            if len(matched) >= max_per_board:
                break

        logger.info("Company %s: %d/%d matched", company, len(matched), len(raw))
        return matched


# ======================================================================
# Playwright-based applier (browser needed for form submission)
# ======================================================================

class Lever(JobSite):
    SITE_NAME = "lever"
    BASE = "https://jobs.lever.co"

    async def login(self, credentials: dict) -> None:
        logger.info("Lever boards are public -- login is not required.")

    async def search(self, query: str, filters: dict | None = None) -> list[dict]:
        """Search via API (no browser needed)."""
        filters = filters or {}
        companies = filters.get("companies", KNOWN_COMPANIES[:10])
        if isinstance(companies, str):
            companies = [companies]
        keywords = [kw.strip() for kw in query.split(",") if kw.strip()]
        location_keywords = filters.get("locations", [])
        if isinstance(location_keywords, str):
            location_keywords = [location_keywords]

        api = LeverAPI()
        try:
            jobs = await api.search_jobs(
                companies=companies,
                keywords=keywords,
                locations=location_keywords,
                max_per_board=filters.get("max_per_board", 50),
            )
            return jobs
        finally:
            await api.close()

    # ------------------------------------------------------------------
    # Apply (browser needed for form submission)
    # ------------------------------------------------------------------

    async def apply(
        self, job: dict, resume_path: str, cover_letter: str = ""
    ) -> bool:
        page = await self._ensure_page()
        url = job.get("url", "")
        if not url:
            logger.error("Job dict has no URL.")
            return False

        try:
            # Lever application pages are at <posting_url>/apply
            apply_url = url.rstrip("/") + "/apply"
            await page.goto(apply_url, wait_until="domcontentloaded")
            await self._anti_detect_delay(2, 3)

            # If the page redirected or there is an "Apply" button, click it.
            apply_btn = page.locator(
                'a.postings-btn:has-text("Apply"), a:has-text("Apply for this job")'
            ).first
            try:
                if await apply_btn.is_visible(timeout=3_000):
                    await apply_btn.click()
                    await self._anti_detect_delay(2, 3)
            except PwTimeout:
                pass  # Already on the application form

            # Fill standard Lever form fields.
            await self._fill_field(page, 'input[name="name"]', job.get("full_name", ""))
            await self._fill_field(page, 'input[name="email"]', job.get("email", ""))
            await self._fill_field(page, 'input[name="phone"]', job.get("phone", ""))
            await self._fill_field(page, 'input[name="org"]', job.get("current_company", ""))
            await self._fill_field(page, 'input[name="urls[LinkedIn]"]', job.get("linkedin", ""))
            await self._fill_field(page, 'input[name="urls[GitHub]"]', job.get("github", ""))
            await self._fill_field(page, 'input[name="urls[Portfolio]"]', job.get("portfolio", ""))

            # Resume upload.
            resume_input = page.locator(
                'input[type="file"][name="resume"], input[type="file"]'
            ).first
            if await resume_input.count() and Path(resume_path).exists():
                await resume_input.set_input_files(resume_path)
                await self._anti_detect_delay()

            # Cover letter / additional info textarea.
            textareas = page.locator("textarea")
            for i in range(await textareas.count()):
                ta = textareas.nth(i)
                if await ta.input_value() == "" and cover_letter:
                    await ta.fill(cover_letter)
                    await self._anti_detect_delay(0.3, 0.7)

            # Fill custom questions (Lever uses .application-question blocks).
            await self._fill_custom_questions(page)

            # Submit.
            submit_btn = page.locator(
                'button[type="submit"]:has-text("Submit"), button:has-text("Submit application")'
            ).first
            if await submit_btn.is_visible(timeout=5_000):
                await submit_btn.click()
                await self._anti_detect_delay(2, 4)

                # Check for confirmation.
                success = page.locator(
                    'div.application-confirmation, h3:has-text("applied"), .msg-success'
                )
                if await success.is_visible(timeout=8_000):
                    logger.info("Lever application submitted: %s", job.get("title"))
                    return True

            await self._save_screenshot("lever_apply_end")
            return False

        except Exception as exc:
            logger.error("Lever apply failed for %s: %s", url, exc)
            await self._save_screenshot("lever_error")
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

    async def _fill_custom_questions(self, page: Page) -> None:
        """Best-effort fill for custom required fields on Lever forms."""
        required_inputs = page.locator(
            '.application-question input[required], .application-question textarea[required]'
        )
        for i in range(await required_inputs.count()):
            inp = required_inputs.nth(i)
            if await inp.input_value() == "":
                await inp.fill("N/A")

        # Handle required select dropdowns.
        selects = page.locator('.application-question select[required]')
        for i in range(await selects.count()):
            sel = selects.nth(i)
            # Pick the second option (first is usually a placeholder).
            options = await sel.evaluate(
                "el => Array.from(el.options).map(o => o.value).filter(v => v)"
            )
            if options:
                await sel.select_option(options[0])


# ======================================================================
# CLI
# ======================================================================

def _run(coro):
    asyncio.run(coro)


@click.group()
def cli():
    """Lever job board automation CLI."""
    pass


@cli.command()
@click.option("--keywords", "-k", required=True, help="Comma-separated keywords (e.g. 'backend,python')")
@click.option("--companies", "-c", default=None, help="Comma-separated company slugs. Defaults to top tech companies.")
@click.option("--locations", "-l", default=None, help="Comma-separated location filters (e.g. 'remote,new york')")
@click.option("--max-per-board", default=20, help="Max results per company board.")
@click.option("--output", "-o", default=None, help="Save results to JSON file.")
def search(keywords: str, companies: str | None, locations: str | None, max_per_board: int, output: str | None):
    """Search Lever boards via API (no browser needed)."""

    async def _search():
        company_list = [c.strip() for c in companies.split(",")] if companies else KNOWN_COMPANIES
        loc_list = [l.strip() for l in locations.split(",")] if locations else []

        api = LeverAPI()
        try:
            jobs = await api.search_jobs(
                companies=company_list,
                keywords=[k.strip() for k in keywords.split(",")],
                locations=loc_list,
                max_per_board=max_per_board,
            )
        finally:
            await api.close()

        table = Table(title=f"Lever Jobs ({len(jobs)} found)")
        table.add_column("#", style="dim", width=4)
        table.add_column("Title", style="bold", max_width=40)
        table.add_column("Company", style="cyan")
        table.add_column("Location", max_width=25)
        table.add_column("Team", max_width=20)
        table.add_column("Salary", max_width=25)
        table.add_column("URL", overflow="fold", max_width=50)
        for idx, j in enumerate(jobs, 1):
            table.add_row(
                str(idx), j["title"], j["company"], j["location"],
                j.get("team", ""), j.get("salary", ""), j["url"],
            )
        console.print(table)

        if output:
            Path(output).write_text(json.dumps(jobs, indent=2))
            console.print(f"[green]Saved {len(jobs)} jobs to {output}[/green]")

    _run(_search())


@cli.command()
@click.option("--job-url", required=True, help="Direct Lever job posting URL.")
@click.option("--resume", required=True, type=click.Path(exists=True))
@click.option("--cover-letter", default="", help="Path to cover letter text file.")
@click.option("--first-name", required=True)
@click.option("--last-name", required=True)
@click.option("--email", required=True)
@click.option("--phone", default="")
@click.option("--current-company", default="")
@click.option("--linkedin", default="", help="LinkedIn profile URL.")
@click.option("--github", default="", help="GitHub profile URL.")
@click.option("--portfolio", default="", help="Portfolio URL.")
@click.option("--browser-profile", default=None)
@click.option("--headless", is_flag=True, default=False)
def apply(
    job_url: str,
    resume: str,
    cover_letter: str,
    first_name: str,
    last_name: str,
    email: str,
    phone: str,
    current_company: str,
    linkedin: str,
    github: str,
    portfolio: str,
    browser_profile: str | None,
    headless: bool,
):
    """Apply to a Lever job via browser automation."""
    cl_text = ""
    if cover_letter:
        cl_text = Path(cover_letter).read_text()

    full_name = f"{first_name} {last_name}".strip()

    async def _apply():
        async with async_playwright() as pw:
            ctx = await create_stealth_context(pw, profile_dir=browser_profile, headless=headless)
            site = Lever(ctx)
            ok = await site.apply(
                {
                    "url": job_url,
                    "title": job_url,
                    "full_name": full_name,
                    "email": email,
                    "phone": phone,
                    "current_company": current_company,
                    "linkedin": linkedin,
                    "github": github,
                    "portfolio": portfolio,
                },
                resume_path=resume,
                cover_letter=cl_text,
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
