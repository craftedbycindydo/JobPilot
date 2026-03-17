"""Indeed job search and application automation.

Since Indeed's API is deprecated and RSS feeds are unreliable (March 2026),
this module uses a tiered strategy:
  1. Try Indeed RSS feed first (may still work for some queries)
  2. Fall back to Google X-Ray search suggestion if RSS yields nothing
  3. Playwright is reserved for apply() only -- no browser-based search
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET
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

RSS_BASE = "https://rss.indeed.com/rss"
INDEED_BASE = "https://www.indeed.com"


# ======================================================================
# API Client (no browser needed)
# ======================================================================

class IndeedAPI:
    """HTTP client for Indeed job search via RSS feed with Google fallback."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client or httpx.AsyncClient(
            timeout=30,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/123.0.0.0 Safari/537.36"
                ),
                "Accept": "application/rss+xml, application/xml, text/xml, */*",
            },
        )
        self._owns_client = client is None

    async def close(self):
        if self._owns_client:
            await self._client.aclose()

    # ------------------------------------------------------------------
    # RSS feed search
    # ------------------------------------------------------------------

    async def search_via_rss(
        self,
        query: str,
        location: str = "",
        max_results: int = 50,
    ) -> list[dict]:
        """Search Indeed via their RSS feed. Returns parsed job dicts.

        URL pattern:
            https://rss.indeed.com/rss?q=QUERY&l=LOCATION&sort=date&fromage=7&limit=25&start=0

        Each RSS <item> contains:
            <title>, <link>, <description>, <pubDate>, <source>
        """
        jobs: list[dict] = []
        per_page = min(25, max_results)  # Indeed RSS caps at 25 per request
        start = 0

        while len(jobs) < max_results:
            params = {
                "q": query,
                "sort": "date",
                "fromage": "7",
                "limit": str(per_page),
                "start": str(start),
            }
            if location:
                params["l"] = location

            try:
                resp = await self._client.get(RSS_BASE, params=params)
                if resp.status_code != 200:
                    logger.warning(
                        "Indeed RSS returned %d (start=%d)", resp.status_code, start
                    )
                    break

                page_jobs = self._parse_rss(resp.text)
                if not page_jobs:
                    break

                jobs.extend(page_jobs)
                start += per_page

                # If we got fewer than requested, there are no more pages
                if len(page_jobs) < per_page:
                    break

            except httpx.HTTPError as exc:
                logger.warning("Indeed RSS request failed: %s", exc)
                break

        logger.info("Indeed RSS: fetched %d jobs for q=%r l=%r", len(jobs), query, location)
        return jobs[:max_results]

    @staticmethod
    def _parse_rss(xml_text: str) -> list[dict]:
        """Parse an Indeed RSS XML response into job dicts."""
        jobs: list[dict] = []
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            logger.warning("Failed to parse Indeed RSS XML: %s", exc)
            return []

        channel = root.find("channel")
        if channel is None:
            return []

        for item in channel.findall("item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            description = (item.findtext("description") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            source_el = item.find("source")
            company = (source_el.text or "").strip() if source_el is not None else ""

            if not title or not link:
                continue

            # Extract location from title if present (Indeed often uses "Title - Location")
            location = ""
            if " - " in title:
                parts = title.rsplit(" - ", 1)
                if len(parts) == 2:
                    location = parts[1].strip()

            jobs.append({
                "title": title,
                "company": company,
                "location": location,
                "url": link,
                "source": "indeed",
                "posted_at": pub_date,
                "description_snippet": _strip_html(description)[:300],
            })

        return jobs

    # ------------------------------------------------------------------
    # Google X-Ray fallback
    # ------------------------------------------------------------------

    async def search_via_google(
        self,
        query: str,
        location: str = "",
        max_results: int = 20,
    ) -> list[dict]:
        """Fallback: suggest a Google X-Ray search for Indeed jobs.

        Programmatic Google scraping is fragile and against TOS, so this
        method returns a placeholder with the search URL the user can open
        or feed into a WebSearch tool.
        """
        search_terms = f'site:indeed.com/viewjob "{query}"'
        if location:
            search_terms += f' "{location}"'

        google_url = f"https://www.google.com/search?q={quote_plus(search_terms)}&num={max_results}"

        logger.info(
            "Indeed RSS returned no results. Google X-Ray URL: %s", google_url
        )

        return [{
            "title": f"[Google X-Ray] Search Indeed for: {query}",
            "company": "",
            "location": location,
            "url": google_url,
            "source": "indeed-google-xray",
            "posted_at": "",
            "description_snippet": (
                f"Indeed RSS feed returned no results. "
                f"Open this Google X-Ray URL in your browser or use the WebSearch tool:\n"
                f"{google_url}"
            ),
        }]

    # ------------------------------------------------------------------
    # Unified search (RSS -> Google fallback)
    # ------------------------------------------------------------------

    async def search_jobs(
        self,
        query: str,
        location: str = "",
        max_results: int = 50,
    ) -> list[dict]:
        """Search Indeed: tries RSS first, falls back to Google X-Ray."""
        jobs = await self.search_via_rss(query, location, max_results)

        if not jobs:
            logger.info("RSS yielded nothing, falling back to Google X-Ray suggestion.")
            jobs = await self.search_via_google(query, location, max_results)

        return jobs


# ======================================================================
# Playwright-based applier (browser needed for form submission only)
# ======================================================================

class Indeed(JobSite):
    SITE_NAME = "indeed"
    BASE = INDEED_BASE

    async def login(self, credentials: dict) -> None:
        """Indeed login. Prefer persistent profile + manual first login."""
        page = await self._ensure_page()
        await page.goto(f"{self.BASE}/account/login", wait_until="domcontentloaded")
        await self._anti_detect_delay()

        email_input = page.locator('input[type="email"], input[name="__email"]').first
        if await email_input.is_visible(timeout=5_000):
            await self._human_type(page, 'input[type="email"], input[name="__email"]', credentials["email"])
            await page.click('button[type="submit"]')
            await self._anti_detect_delay(2, 4)

        pwd_input = page.locator('input[type="password"]').first
        if await pwd_input.is_visible(timeout=5_000):
            await self._human_type(page, 'input[type="password"]', credentials["password"])
            await page.click('button[type="submit"]')
            await self._anti_detect_delay(2, 4)

        logger.info("Indeed login flow completed.")

    async def search(self, query: str, filters: dict | None = None) -> list[dict]:
        """Search via IndeedAPI (no browser needed)."""
        filters = filters or {}
        location = filters.get("location", "")
        max_results = filters.get("max_results", 50)

        api = IndeedAPI()
        try:
            return await api.search_jobs(
                query=query,
                location=location,
                max_results=max_results,
            )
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

        try:
            await page.goto(url, wait_until="domcontentloaded")
            await self._anti_detect_delay(2, 4)

            # Look for Indeed's Apply Now button
            apply_btn = page.locator(
                'button:has-text("Apply now"), a:has-text("Apply now")'
            ).first

            if not await apply_btn.is_visible(timeout=5_000):
                logger.warning(
                    "Apply button not found (may redirect to external site): %s", url
                )
                ext_link = page.locator('a:has-text("Apply on company site")').first
                if await ext_link.is_visible(timeout=3_000):
                    ext_href = await ext_link.get_attribute("href")
                    logger.info("External application link: %s", ext_href)
                await self._save_screenshot("no_apply_button")
                return False

            await apply_btn.click()
            await self._anti_detect_delay(2, 3)

            # Indeed's in-platform apply flow
            submitted = await self._fill_indeed_apply(page, resume_path, cover_letter)
            if submitted:
                logger.info("Applied successfully on Indeed: %s", job.get("title"))
            return submitted

        except Exception as exc:
            logger.error("Indeed apply failed for %s: %s", url, exc)
            await self._save_screenshot("indeed_apply_error")
            return False

    async def _fill_indeed_apply(
        self, page: Page, resume_path: str, cover_letter: str
    ) -> bool:
        """Walk through Indeed's multi-step apply overlay."""
        max_steps = 8
        for step in range(max_steps):
            await self._anti_detect_delay(1, 2)

            # Resume upload
            file_input = page.locator('input[type="file"]').first
            if await file_input.count() and Path(resume_path).exists():
                await file_input.set_input_files(resume_path)
                await self._anti_detect_delay()

            # Fill empty textareas
            textareas = page.locator("textarea")
            for i in range(await textareas.count()):
                ta = textareas.nth(i)
                if await ta.input_value() == "" and cover_letter:
                    await ta.fill(cover_letter)

            # Submit
            submit_btn = page.locator(
                'button:has-text("Submit your application"), button:has-text("Submit")'
            ).first
            if await submit_btn.is_visible(timeout=2_000):
                await submit_btn.click()
                await self._anti_detect_delay()
                return True

            # Continue
            cont_btn = page.locator(
                'button:has-text("Continue"), button:has-text("Next")'
            ).first
            if await cont_btn.is_visible(timeout=2_000):
                await cont_btn.click()
            else:
                logger.warning("Indeed apply: no actionable button at step %d", step)
                await self._save_screenshot(f"indeed_step_{step}")
                break

        return False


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
    """Indeed job search automation CLI."""
    pass


@cli.command()
@click.option("--keywords", "-k", required=True, help="Search keywords (e.g. 'backend engineer')")
@click.option("--location", "-l", default="", help="Location filter (e.g. 'remote', 'New York')")
@click.option("--max-results", default=50, help="Maximum number of results.")
@click.option("--output", "-o", default=None, help="Save results to JSON file.")
def search(keywords: str, location: str, max_results: int, output: str | None):
    """Search Indeed jobs via RSS feed (falls back to Google X-Ray)."""

    async def _search():
        api = IndeedAPI()
        try:
            jobs = await api.search_jobs(
                query=keywords,
                location=location,
                max_results=max_results,
            )
        finally:
            await api.close()

        table = Table(title=f"Indeed Jobs ({len(jobs)} found)")
        table.add_column("#", style="dim", width=4)
        table.add_column("Title", style="bold", max_width=40)
        table.add_column("Company", style="cyan")
        table.add_column("Location", max_width=30)
        table.add_column("Posted", max_width=20)
        table.add_column("URL", overflow="fold", max_width=50)
        for idx, j in enumerate(jobs, 1):
            table.add_row(
                str(idx), j["title"], j["company"], j["location"],
                j.get("posted_at", ""), j["url"],
            )
        console.print(table)

        if output:
            Path(output).write_text(json.dumps(jobs, indent=2))
            console.print(f"[green]Saved {len(jobs)} jobs to {output}[/green]")

    _run(_search())


@cli.command()
@click.option("--job-url", required=True, help="Direct URL to the Indeed job posting.")
@click.option("--resume", required=True, type=click.Path(exists=True))
@click.option("--cover-letter", default="", help="Path to cover letter text file.")
@click.option("--browser-profile", default=None)
@click.option("--headless", is_flag=True, default=False)
def apply(
    job_url: str, resume: str, cover_letter: str,
    browser_profile: str | None, headless: bool,
):
    """Apply to an Indeed job via browser automation."""
    cl_text = ""
    if cover_letter:
        cl_text = Path(cover_letter).read_text()

    async def _apply():
        async with async_playwright() as pw:
            ctx = await create_stealth_context(pw, profile_dir=browser_profile, headless=headless)
            site = Indeed(ctx)
            ok = await site.apply(
                {"url": job_url, "title": job_url},
                resume_path=resume,
                cover_letter=cl_text,
            )
            if ok:
                console.print("[green]Application submitted![/green]")
            else:
                console.print("[red]Application failed or redirected to external site.[/red]")
            await ctx.close()

    _run(_apply())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    cli()
