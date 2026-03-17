"""Chrome CDP browser manager.

Connects to a real Chrome instance via CDP — uses your actual browser
with all cookies, sessions, extensions. No Playwright-managed browser.
"""

import asyncio
import logging
import subprocess
import os
from pathlib import Path

from playwright.async_api import async_playwright, Browser, BrowserContext, Page

logger = logging.getLogger(__name__)

CDP_PORT = 9223
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"

CHROME_APP = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_REAL = Path.home() / "Library/Application Support/Google/Chrome"
CHROME_CDP_PROFILE = Path.home() / ".openclaw/workspace/jobpilot/chrome_cdp_profile"


async def launch_chrome_cdp() -> None:
    """Kill existing Chrome and relaunch with CDP debugging enabled.

    Uses symlinked profile so it has all your real cookies/sessions
    but doesn't corrupt the original profile.
    """
    logger.info("Killing existing Chrome...")
    subprocess.run(["pkill", "-x", "Google Chrome"], capture_output=True)
    await asyncio.sleep(2)

    # Create symlinked profile
    if CHROME_CDP_PROFILE.exists():
        subprocess.run(["rm", "-rf", str(CHROME_CDP_PROFILE)], capture_output=True)
    CHROME_CDP_PROFILE.mkdir(parents=True, exist_ok=True)

    for item in CHROME_REAL.iterdir():
        link = CHROME_CDP_PROFILE / item.name
        if not link.exists():
            link.symlink_to(item)

    logger.info("Launching Chrome with CDP on port %d...", CDP_PORT)
    subprocess.Popen(
        [
            CHROME_APP,
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={CHROME_CDP_PROFILE}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-position=9999,9999",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    await asyncio.sleep(3)
    logger.info("Chrome CDP ready.")


async def connect_cdp(playwright=None) -> tuple[Browser, BrowserContext, Page]:
    """Connect to Chrome via CDP. Returns (browser, context, page).

    If Chrome isn't running with CDP, launches it first.
    """
    if playwright is None:
        pw = await async_playwright().start()
    else:
        pw = playwright

    try:
        browser = await pw.chromium.connect_over_cdp(CDP_URL)
    except Exception:
        logger.info("Chrome CDP not available, launching...")
        await launch_chrome_cdp()
        browser = await pw.chromium.connect_over_cdp(CDP_URL)

    context = browser.contexts[0]
    pages = context.pages
    page = pages[0] if pages else await context.new_page()

    return browser, context, page


async def new_tab(context: BrowserContext, url: str = "about:blank") -> Page:
    """Open a new tab in the existing Chrome context."""
    page = await context.new_page()
    if url != "about:blank":
        await page.goto(url, wait_until="domcontentloaded")
    return page
