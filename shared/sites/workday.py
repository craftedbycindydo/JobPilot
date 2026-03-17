"""Workday job board automation.

Uses Workday's undocumented CXS API for search/listing (no auth needed),
and Playwright for application submission (complex multi-step form).

API: POST https://{company}.{wd_instance}.myworkdayjobs.com/wday/cxs/{company}/{site_name}/jobs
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

# ---------------------------------------------------------------------------
# Companies known to use Workday (expandable list)
# ---------------------------------------------------------------------------
KNOWN_COMPANIES: list[dict] = [
    {"company": "salesforce", "wd_instance": "wd12", "site_name": "External_Career_Site"},
    {"company": "amazon", "wd_instance": "wd5", "site_name": "AmazonNew"},
    {"company": "microsoft", "wd_instance": "wd1", "site_name": "External"},
    {"company": "meta", "wd_instance": "wd5", "site_name": "External"},
    {"company": "apple", "wd_instance": "wd3", "site_name": "External"},
    {"company": "paypal", "wd_instance": "wd1", "site_name": "jobs"},
    {"company": "uber", "wd_instance": "wd5", "site_name": "ubercareer"},
    {"company": "adobe", "wd_instance": "wd5", "site_name": "external_experienced"},
    {"company": "visa", "wd_instance": "wd5", "site_name": "External"},
    {"company": "jpmorgan", "wd_instance": "wd1", "site_name": "External"},
    {"company": "walmart", "wd_instance": "wd5", "site_name": "External"},
    {"company": "deloitte", "wd_instance": "wd1", "site_name": "External"},
    {"company": "ibm", "wd_instance": "wd1", "site_name": "External"},
    {"company": "oracle", "wd_instance": "wd1", "site_name": "External"},
    {"company": "qualcomm", "wd_instance": "wd5", "site_name": "External"},
]


def _base_url(cfg: dict) -> str:
    """Build the Workday CXS base URL from a company config dict."""
    return (
        f"https://{cfg['company']}.{cfg['wd_instance']}.myworkdayjobs.com"
        f"/wday/cxs/{cfg['company']}/{cfg['site_name']}"
    )


def _job_page_url(cfg: dict, job_id: str) -> str:
    """Build the public job-posting URL."""
    return (
        f"https://{cfg['company']}.{cfg['wd_instance']}.myworkdayjobs.com"
        f"/en-US/{cfg['site_name']}/job/{job_id}"
    )


def _company_by_name(name: str) -> dict | None:
    """Lookup a company config by its slug."""
    for c in KNOWN_COMPANIES:
        if c["company"] == name.lower().strip():
            return c
    return None


# ======================================================================
# API Client (no browser needed)
# ======================================================================

class WorkdayAPI:
    """Pure HTTP client for the Workday undocumented CXS API."""

    def __init__(self, client: httpx.AsyncClient | None = None):
        self._client = client or httpx.AsyncClient(timeout=30)
        self._owns_client = client is None

    async def close(self):
        if self._owns_client:
            await self._client.aclose()

    async def search_jobs(
        self,
        companies: list[dict],
        keywords: str,
        max_per_company: int = 20,
    ) -> list[dict]:
        """Search multiple Workday companies in parallel."""
        tasks = [
            self._search_company(cfg, keywords, max_per_company)
            for cfg in companies
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        jobs: list[dict] = []
        for r in results:
            if isinstance(r, list):
                jobs.extend(r)
            elif isinstance(r, Exception):
                logger.warning("Workday search failed: %s", r)
        return jobs

    async def _search_company(
        self,
        cfg: dict,
        keywords: str,
        max_per_company: int,
    ) -> list[dict]:
        """Search a single Workday company board."""
        url = f"{_base_url(cfg)}/jobs"
        payload = {
            "limit": max_per_company,
            "offset": 0,
            "searchText": keywords,
            "appliedFacets": {},
        }
        resp = await self._client.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
        )
        if resp.status_code != 200:
            logger.warning(
                "Workday API %d for company=%s", resp.status_code, cfg["company"]
            )
            return []

        data = resp.json()
        raw_jobs = data.get("jobPostings", [])
        matched: list[dict] = []

        for j in raw_jobs:
            title = j.get("title", "")
            external_path = j.get("externalPath", "")
            job_id = external_path.rstrip("/").split("/")[-1] if external_path else ""
            loc = j.get("locationsText", "") or j.get("bulletFields", [""])[0]
            posted = j.get("postedOn", "")

            matched.append({
                "id": job_id,
                "title": title,
                "company": cfg["company"],
                "location": loc,
                "url": _job_page_url(cfg, job_id) if job_id else "",
                "source": "workday",
                "posted_at": posted,
                "description_snippet": _strip_html(j.get("descriptionSnippet", ""))[:300],
            })

        logger.info(
            "Workday %s: %d jobs returned", cfg["company"], len(matched)
        )
        return matched

    async def get_job(self, company_config: dict, job_id: str) -> dict | None:
        """Get a single job's full details."""
        url = f"{_base_url(company_config)}/job/{job_id}"
        resp = await self._client.get(url)
        if resp.status_code != 200:
            return None
        data = resp.json()
        jp = data.get("jobPostingInfo", data)
        return {
            "id": job_id,
            "title": jp.get("title", ""),
            "company": company_config["company"],
            "location": jp.get("location", ""),
            "description_html": jp.get("jobDescription", ""),
            "description_plain": _strip_html(jp.get("jobDescription", "")),
            "posted_at": jp.get("postedOn", ""),
            "start_date": jp.get("startDate", ""),
            "url": _job_page_url(company_config, job_id),
            "source": "workday",
        }


# ======================================================================
# Playwright-based applier (browser needed -- complex multi-step form)
# ======================================================================

class Workday(JobSite):
    SITE_NAME = "workday"

    async def login(self, credentials: dict) -> None:
        """Workday jobs require per-company accounts; login flow varies."""
        page = await self._ensure_page()
        url = credentials.get("login_url", "")
        if not url:
            logger.warning("Workday login requires a login_url in credentials.")
            return

        await page.goto(url, wait_until="domcontentloaded")
        await self._anti_detect_delay(2, 3)

        email_input = page.locator('input[type="email"], input[data-automation-id="email"]').first
        if await email_input.count():
            await self._human_type(page, 'input[type="email"], input[data-automation-id="email"]', credentials.get("email", ""))
            await self._anti_detect_delay(0.5, 1)

        password_input = page.locator('input[type="password"]').first
        if await password_input.count():
            await self._human_type(page, 'input[type="password"]', credentials.get("password", ""))
            await self._anti_detect_delay(0.5, 1)

        submit = page.locator('button[type="submit"], button[data-automation-id="click_filter"]').first
        if await submit.count():
            await submit.click()
            await self._anti_detect_delay(3, 5)

    async def search(self, query: str, filters: dict | None = None) -> list[dict]:
        """Search via API (no browser needed)."""
        filters = filters or {}
        company_names = filters.get("companies", [c["company"] for c in KNOWN_COMPANIES[:5]])
        if isinstance(company_names, str):
            company_names = [c.strip() for c in company_names.split(",")]

        companies = []
        for name in company_names:
            cfg = _company_by_name(name)
            if cfg:
                companies.append(cfg)
            else:
                logger.warning("Unknown Workday company: %s", name)

        api = WorkdayAPI()
        try:
            return await api.search_jobs(
                companies=companies,
                keywords=query,
                max_per_company=filters.get("max_per_company", 20),
            )
        finally:
            await api.close()

    async def apply(
        self, job: dict, resume_path: str, cover_letter: str = ""
    ) -> bool:
        """Apply via browser -- Workday has a complex multi-step form."""
        page = await self._ensure_page()
        url = job.get("url", "")
        if not url:
            logger.error("Job dict has no URL.")
            return False

        try:
            await page.goto(url, wait_until="domcontentloaded")
            await self._anti_detect_delay(2, 4)

            # Step 1 -- Click "Apply" button
            apply_btn = page.locator(
                'a[data-automation-id="jobAction-applyNow"], '
                'button[data-automation-id="applyBtn"], '
                'a:has-text("Apply"), button:has-text("Apply")'
            ).first
            try:
                if await apply_btn.is_visible(timeout=8_000):
                    await apply_btn.click()
                    await self._anti_detect_delay(3, 5)
            except PwTimeout:
                pass

            # Step 2 -- "Use My Last Application" or "Apply Manually"
            manual_btn = page.locator(
                'button:has-text("Apply Manually"), '
                'button[data-automation-id="useMyInformation"]'
            ).first
            try:
                if await manual_btn.is_visible(timeout=5_000):
                    await manual_btn.click()
                    await self._anti_detect_delay(2, 3)
            except PwTimeout:
                pass

            # Step 3 -- Fill My Information
            await self._fill_field(page, 'input[data-automation-id="legalNameSection_firstName"]', job.get("first_name", ""))
            await self._fill_field(page, 'input[data-automation-id="legalNameSection_lastName"]', job.get("last_name", ""))
            await self._fill_field(page, 'input[data-automation-id="email"]', job.get("email", ""))
            await self._fill_field(page, 'input[data-automation-id="phone-number"]', job.get("phone", ""))
            await self._fill_field(page, 'input[data-automation-id="addressSection_addressLine1"]', job.get("address", ""))

            # Step 4 -- Resume upload
            resume_input = page.locator(
                'input[type="file"][data-automation-id="file-upload-input-ref"], '
                'input[type="file"]'
            ).first
            if await resume_input.count() and Path(resume_path).exists():
                await resume_input.set_input_files(resume_path)
                await self._anti_detect_delay(2, 3)

            # Step 5 -- Cover letter
            cl_textarea = page.locator(
                'textarea[data-automation-id="coverLetter"], '
                'textarea:has-text("cover letter")'
            ).first
            if await cl_textarea.count() and cover_letter:
                await cl_textarea.fill(cover_letter)
                await self._anti_detect_delay(0.5, 1)

            # Step 6 -- Click through multi-step pages (Next/Continue)
            for _ in range(5):
                next_btn = page.locator(
                    'button[data-automation-id="bottom-navigation-next-button"], '
                    'button:has-text("Next"), button:has-text("Continue")'
                ).first
                try:
                    if await next_btn.is_visible(timeout=3_000):
                        await next_btn.click()
                        await self._anti_detect_delay(2, 3)
                    else:
                        break
                except PwTimeout:
                    break

            # Step 7 -- Submit
            submit_btn = page.locator(
                'button[data-automation-id="bottom-navigation-next-button"]:has-text("Submit"), '
                'button:has-text("Submit Application"), '
                'button[type="submit"]'
            ).first
            try:
                if await submit_btn.is_visible(timeout=5_000):
                    await submit_btn.click()
                    await self._anti_detect_delay(3, 5)

                    success = page.locator(
                        'div:has-text("Application Submitted"), '
                        'h1:has-text("Thank"), div:has-text("successfully")'
                    )
                    if await success.first.is_visible(timeout=10_000):
                        logger.info("Workday application submitted: %s", job.get("title"))
                        return True
            except PwTimeout:
                pass

            await self._save_screenshot("workday_apply_end")
            return False

        except Exception as exc:
            logger.error("Workday apply failed for %s: %s", url, exc)
            await self._save_screenshot("workday_error")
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
    """Workday job board automation CLI."""
    pass


@cli.command()
@click.option("--keywords", "-k", required=True, help="Search keywords (e.g. 'backend engineer')")
@click.option("--companies", "-c", default=None, help="Comma-separated company slugs (e.g. 'salesforce,amazon'). Defaults to top companies.")
@click.option("--max-per-company", default=20, help="Max results per company.")
@click.option("--output", "-o", default=None, help="Save results to JSON file.")
def search(keywords: str, companies: str | None, max_per_company: int, output: str | None):
    """Search Workday job boards via API (no browser needed)."""

    async def _search():
        if companies:
            company_cfgs = []
            for name in companies.split(","):
                cfg = _company_by_name(name.strip())
                if cfg:
                    company_cfgs.append(cfg)
                else:
                    console.print(f"[yellow]Unknown company: {name.strip()}[/yellow]")
        else:
            company_cfgs = KNOWN_COMPANIES

        api = WorkdayAPI()
        try:
            jobs = await api.search_jobs(
                companies=company_cfgs,
                keywords=keywords,
                max_per_company=max_per_company,
            )
        finally:
            await api.close()

        table = Table(title=f"Workday Jobs ({len(jobs)} found)")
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
@click.option("--company", "-c", required=True, help="Company slug (e.g. 'salesforce')")
@click.option("--job-id", required=True, help="Workday job ID.")
def detail(company: str, job_id: str):
    """Show full details for a single Workday job."""

    async def _detail():
        cfg = _company_by_name(company)
        if not cfg:
            console.print(f"[red]Unknown company: {company}[/red]")
            return

        api = WorkdayAPI()
        try:
            job = await api.get_job(cfg, job_id)
        finally:
            await api.close()

        if not job:
            console.print("[red]Job not found.[/red]")
            return

        console.print(f"[bold]{job['title']}[/bold]")
        console.print(f"Company:  {job['company']}")
        console.print(f"Location: {job['location']}")
        console.print(f"Posted:   {job['posted_at']}")
        console.print(f"URL:      {job['url']}")
        console.print()
        console.print(job["description_plain"][:2000])

    _run(_detail())


@cli.command()
@click.option("--job-url", required=True, help="Direct Workday job posting URL.")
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
    """Apply to a Workday job via browser automation."""
    cl_text = ""
    if cover_letter:
        cl_text = Path(cover_letter).read_text()

    async def _apply():
        async with async_playwright() as pw:
            ctx = await create_stealth_context(pw, profile_dir=browser_profile, headless=headless)
            site = Workday(ctx)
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
