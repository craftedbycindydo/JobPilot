"""LinkedIn job search via guest API and Easy Apply via Playwright.

Search uses LinkedIn's public guest API endpoint (no authentication needed).
Application submission (Easy Apply) still requires a logged-in browser session.

Guest API endpoint:
    GET https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search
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
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright, Page, TimeoutError as PwTimeout
from rich.console import Console
from rich.table import Table

from .base import JobSite
from ..stealth import create_stealth_context

logger = logging.getLogger(__name__)
console = Console()

GUEST_API = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"

# Maps human-friendly names to LinkedIn's f_E parameter values.
EXPERIENCE_LEVELS = {
    "internship": "1",
    "entry": "2",
    "associate": "3",
    "mid-senior": "4",
    "director": "5",
    "executive": "6",
}

# Maps human-friendly names to LinkedIn's f_TPR parameter values.
TIME_POSTED = {
    "24h": "r86400",
    "week": "r604800",
    "month": "r2592000",
}

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


# ======================================================================
# API Client (no browser needed)
# ======================================================================

class LinkedInAPI:
    """Pure HTTP client for LinkedIn's guest job search API."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client or httpx.AsyncClient(
            timeout=30,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate, br",
                "Connection": "keep-alive",
            },
            follow_redirects=True,
        )
        self._owns_client = client is None

    async def close(self):
        if self._owns_client:
            await self._client.aclose()

    async def search_jobs(
        self,
        keywords: str,
        location: str = "",
        filters: dict | None = None,
        max_results: int = 50,
    ) -> list[dict]:
        """Search LinkedIn jobs via the guest API.

        Parameters
        ----------
        keywords : str
            Search query (e.g. "backend engineer").
        location : str
            Location string (e.g. "Remote", "New York").
        filters : dict, optional
            Optional filters:
                experience : str  - key from EXPERIENCE_LEVELS
                time_posted : str - key from TIME_POSTED
                remote : bool     - if True, adds f_WT=2
        max_results : int
            Maximum number of job cards to return (pagination in steps of 25).
        """
        filters = filters or {}
        all_jobs: list[dict] = []
        start = 0
        page_size = 25

        while len(all_jobs) < max_results:
            params: dict[str, str] = {
                "keywords": keywords,
                "start": str(start),
            }
            if location:
                params["location"] = location

            # Experience level filter.
            exp = filters.get("experience", "")
            if exp and exp.lower() in EXPERIENCE_LEVELS:
                params["f_E"] = EXPERIENCE_LEVELS[exp.lower()]

            # Time posted filter.
            tp = filters.get("time_posted", "")
            if tp and tp.lower() in TIME_POSTED:
                params["f_TPR"] = TIME_POSTED[tp.lower()]

            # Remote filter.
            if filters.get("remote"):
                params["f_WT"] = "2"

            resp = await self._client.get(GUEST_API, params=params)

            if resp.status_code != 200:
                logger.warning(
                    "LinkedIn guest API returned %d (start=%d)", resp.status_code, start
                )
                break

            cards = self._parse_job_cards(resp.text)
            if not cards:
                break  # No more results.

            all_jobs.extend(cards)
            start += page_size

            # Polite delay between pagination requests.
            if len(all_jobs) < max_results:
                await asyncio.sleep(random.uniform(1.0, 2.5))

        logger.info("LinkedIn guest API returned %d jobs.", len(all_jobs))
        return all_jobs[:max_results]

    @staticmethod
    def _parse_job_cards(html: str) -> list[dict]:
        """Extract job data from guest API HTML response.

        Each job card is a ``<li>`` containing an
        ``<a>`` link, title ``<h3>``, company ``<h4>``, location ``<span>``,
        and a ``<time>`` element with the posted date.
        """
        soup = BeautifulSoup(html, "html.parser")
        cards = soup.find_all("li")
        jobs: list[dict] = []

        for card in cards:
            try:
                # Title - usually inside .base-search-card__title or an <h3>.
                title_el = card.find("h3", class_="base-search-card__title") or card.find("h3")
                title = title_el.get_text(strip=True) if title_el else ""

                # Company - inside .base-search-card__subtitle or an <h4>.
                company_el = (
                    card.find("h4", class_="base-search-card__subtitle")
                    or card.find("a", class_="hidden-nested-link")
                    or card.find("h4")
                )
                company = company_el.get_text(strip=True) if company_el else ""

                # Location - inside .job-search-card__location or a <span>.
                location_el = card.find("span", class_="job-search-card__location")
                location = location_el.get_text(strip=True) if location_el else ""

                # Job URL - the main <a> link.
                link_el = card.find("a", href=True)
                href = link_el["href"] if link_el else ""
                # Normalise: strip tracking query params, keep the clean URL.
                if href:
                    href = href.split("?")[0]

                # Posted date.
                time_el = card.find("time")
                posted = ""
                if time_el:
                    posted = time_el.get("datetime", "") or time_el.get_text(strip=True)

                # Extract job ID from URL.
                job_id = ""
                id_match = re.search(r"/jobs/view/(\d+)", href)
                if id_match:
                    job_id = id_match.group(1)

                if not title:
                    continue  # Skip empty/broken cards.

                jobs.append({
                    "id": job_id,
                    "title": title,
                    "company": company,
                    "location": location,
                    "url": href,
                    "posted": posted,
                    "source": "linkedin",
                })
            except Exception as exc:
                logger.debug("Failed to parse a LinkedIn job card: %s", exc)

        return jobs


# ======================================================================
# Playwright-based Easy Apply (browser needed)
# ======================================================================

class LinkedIn(JobSite):
    """LinkedIn driver: API for search, Playwright for Easy Apply."""

    SITE_NAME = "linkedin"
    BASE = "https://www.linkedin.com"

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    async def login(self, credentials: dict) -> None:
        """Log in with email / password.  Prefer using a persistent profile
        so you only need to do this once (and handle 2FA manually).
        """
        page = await self._ensure_page()
        await page.goto(f"{self.BASE}/login", wait_until="domcontentloaded")
        await self._anti_detect_delay()

        await self._human_type(page, "#username", credentials["email"])
        await self._human_type(page, "#password", credentials["password"])
        await self._anti_detect_delay(0.5, 1.5)
        await page.click('button[type="submit"]')

        try:
            await page.wait_for_url("**/feed/**", timeout=30_000)
            logger.info("LinkedIn login successful.")
        except PwTimeout:
            await self._save_screenshot("login_failed")
            logger.warning("Login may have failed or 2FA is required -- check the browser.")

    # ------------------------------------------------------------------
    # Search (delegates to guest API -- no login required)
    # ------------------------------------------------------------------

    async def search(self, query: str, filters: dict | None = None) -> list[dict]:
        """Search LinkedIn jobs via the public guest API."""
        filters = filters or {}
        api = LinkedInAPI()
        try:
            jobs = await api.search_jobs(
                keywords=query,
                location=filters.get("location", ""),
                filters=filters,
                max_results=filters.get("max_results", 50),
            )
            return jobs
        finally:
            await api.close()

    # ------------------------------------------------------------------
    # Apply (Easy Apply -- requires logged-in browser)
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
            await page.goto(url, wait_until="domcontentloaded")
            await self._anti_detect_delay(2, 4)

            # Click Easy Apply button.
            easy_apply_btn = page.locator(
                'button:has-text("Easy Apply")'
            ).first
            if not await easy_apply_btn.is_visible(timeout=5_000):
                logger.warning("Easy Apply button not found for %s", url)
                await self._save_screenshot("no_easy_apply")
                return False

            await easy_apply_btn.click()
            await self._anti_detect_delay()

            # Walk through multi-step modal.
            submitted = await self._walk_easy_apply_modal(page, resume_path, cover_letter)
            if submitted:
                logger.info("Applied successfully: %s", job.get("title"))
            return submitted

        except Exception as exc:
            logger.error("Apply failed for %s: %s", url, exc)
            await self._save_screenshot("apply_error")
            return False

    async def _walk_easy_apply_modal(
        self, page: Page, resume_path: str, cover_letter: str
    ) -> bool:
        """Step through Easy Apply modal pages until submission."""
        max_steps = 10
        for step in range(max_steps):
            await self._anti_detect_delay(1, 2)

            # Upload resume if file input is present.
            file_input = page.locator('input[type="file"]').first
            if await file_input.count() and Path(resume_path).exists():
                await file_input.set_input_files(resume_path)
                await self._anti_detect_delay()

            # Fill text areas (cover letter / additional questions).
            textareas = page.locator("textarea")
            count = await textareas.count()
            for i in range(count):
                ta = textareas.nth(i)
                if await ta.input_value() == "" and cover_letter:
                    await ta.fill(cover_letter)
                    await self._anti_detect_delay(0.5, 1)

            # Check for Submit button.
            submit_btn = page.locator('button:has-text("Submit application")').first
            if await submit_btn.is_visible(timeout=2_000):
                await submit_btn.click()
                await self._anti_detect_delay()
                return True

            # Otherwise click Next / Review.
            next_btn = page.locator(
                'button:has-text("Next"), button:has-text("Review"), button:has-text("Continue")'
            ).first
            if await next_btn.is_visible(timeout=2_000):
                await next_btn.click()
            else:
                logger.warning("No actionable button at step %d", step)
                await self._save_screenshot(f"modal_step_{step}")
                break

        return False


# ======================================================================
# CLI
# ======================================================================

def _run(coro):
    asyncio.run(coro)


@click.group()
def cli():
    """LinkedIn automation CLI."""
    pass


@cli.command()
@click.option("--keywords", "-k", required=True, help="Job search query (e.g. 'backend engineer').")
@click.option("--location", "-l", default="", help="Location filter (e.g. 'Remote', 'San Francisco').")
@click.option("--experience", "-e", default=None,
              type=click.Choice(list(EXPERIENCE_LEVELS.keys()), case_sensitive=False),
              help="Experience level filter.")
@click.option("--time-posted", "-t", default=None,
              type=click.Choice(list(TIME_POSTED.keys()), case_sensitive=False),
              help="Time posted filter.")
@click.option("--remote", is_flag=True, default=False, help="Show remote jobs only.")
@click.option("--max-results", "-n", default=50, help="Maximum number of results.")
@click.option("--output", "-o", default=None, help="Save results to JSON file.")
def search(
    keywords: str,
    location: str,
    experience: str | None,
    time_posted: str | None,
    remote: bool,
    max_results: int,
    output: str | None,
):
    """Search LinkedIn jobs via the public guest API (no login needed)."""

    async def _search():
        filters: dict = {}
        if experience:
            filters["experience"] = experience
        if time_posted:
            filters["time_posted"] = time_posted
        if remote:
            filters["remote"] = True

        api = LinkedInAPI()
        try:
            jobs = await api.search_jobs(
                keywords=keywords,
                location=location,
                filters=filters,
                max_results=max_results,
            )
        finally:
            await api.close()

        table = Table(title=f"LinkedIn Jobs ({len(jobs)} found)")
        table.add_column("#", style="dim", width=4)
        table.add_column("Title", style="bold", max_width=40)
        table.add_column("Company", style="cyan")
        table.add_column("Location", max_width=30)
        table.add_column("Posted", max_width=12)
        table.add_column("URL", overflow="fold", max_width=50)
        for idx, j in enumerate(jobs, 1):
            table.add_row(
                str(idx), j["title"], j["company"],
                j["location"], j.get("posted", ""), j["url"],
            )
        console.print(table)

        if output:
            Path(output).write_text(json.dumps(jobs, indent=2))
            console.print(f"[green]Saved {len(jobs)} jobs to {output}[/green]")

    _run(_search())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    cli()
