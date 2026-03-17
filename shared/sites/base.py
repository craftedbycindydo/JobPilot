"""Abstract base class for all job site automations."""

from abc import ABC, abstractmethod
import asyncio
import logging
import random
from pathlib import Path
from datetime import datetime

from playwright.async_api import BrowserContext, Page

logger = logging.getLogger(__name__)


class JobSite(ABC):
    """Base class every job-site driver must extend."""

    SITE_NAME: str = "unknown"

    def __init__(self, browser_context: BrowserContext) -> None:
        self.context = browser_context
        self.page: Page | None = None
        self._screenshot_dir = Path("screenshots")
        self._screenshot_dir.mkdir(exist_ok=True)

    async def _ensure_page(self) -> Page:
        """Return the current page or open a new one."""
        if self.page is None or self.page.is_closed():
            self.page = await self.context.new_page()
        return self.page

    # ------------------------------------------------------------------
    # Abstract interface
    # ------------------------------------------------------------------

    @abstractmethod
    async def search(self, query: str, filters: dict | None = None) -> list[dict]:
        """Search for jobs. Return a list of job dicts with at least:
        title, company, location, url, and optionally salary.
        """
        ...

    @abstractmethod
    async def apply(
        self, job: dict, resume_path: str, cover_letter: str = ""
    ) -> bool:
        """Apply to a single job listing. Return True on success."""
        ...

    @abstractmethod
    async def login(self, credentials: dict) -> None:
        """Authenticate with the site using *credentials* dict."""
        ...

    # ------------------------------------------------------------------
    # Stealth helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _anti_detect_delay(lo: float = 1.0, hi: float = 3.0) -> None:
        """Sleep a random duration to mimic human cadence."""
        await asyncio.sleep(random.uniform(lo, hi))

    @staticmethod
    async def _human_type(page: Page, selector: str, text: str) -> None:
        """Type text character-by-character with small random delays."""
        await page.click(selector)
        for ch in text:
            await page.keyboard.type(ch, delay=random.randint(30, 120))
        await asyncio.sleep(random.uniform(0.2, 0.6))

    @staticmethod
    async def _human_scroll(page: Page, distance: int = 300) -> None:
        """Scroll by *distance* pixels with slight randomness."""
        actual = distance + random.randint(-50, 50)
        await page.mouse.wheel(0, actual)
        await asyncio.sleep(random.uniform(0.3, 0.8))

    async def _save_screenshot(self, name: str) -> Path:
        """Capture a debug screenshot and return its path."""
        page = await self._ensure_page()
        ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        path = self._screenshot_dir / f"{self.SITE_NAME}_{name}_{ts}.png"
        await page.screenshot(path=str(path), full_page=True)
        logger.info("Screenshot saved: %s", path)
        return path
