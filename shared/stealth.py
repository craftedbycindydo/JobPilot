"""Stealth utilities for Playwright to reduce bot-detection risk."""

import random
from pathlib import Path

from playwright.async_api import async_playwright, BrowserContext, Playwright

# ---------------------------------------------------------------------------
# Random pools
# ---------------------------------------------------------------------------

VIEWPORTS = [
    {"width": 1366, "height": 768},
    {"width": 1440, "height": 900},
    {"width": 1536, "height": 864},
    {"width": 1600, "height": 900},
    {"width": 1920, "height": 1080},
    {"width": 1280, "height": 800},
    {"width": 1280, "height": 720},
]

USER_AGENTS = [
    # Chrome 124 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    # Chrome 124 – macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    # Chrome 123 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    # Firefox 125 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    # Edge 124 – Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0",
    # Chrome 124 – Linux
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
]

STEALTH_JS = """
// Mask webdriver flag
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

// Spoof plugins length
Object.defineProperty(navigator, 'plugins', {
    get: () => [1, 2, 3, 4, 5],
});

// Spoof languages
Object.defineProperty(navigator, 'languages', {
    get: () => ['en-US', 'en'],
});

// Patch chrome runtime
window.chrome = { runtime: {} };

// Patch permissions query
const originalQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (parameters) =>
    parameters.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : originalQuery(parameters);
"""


def _random_viewport() -> dict:
    return random.choice(VIEWPORTS)


def _random_user_agent() -> str:
    return random.choice(USER_AGENTS)


# ---------------------------------------------------------------------------
# Context factory
# ---------------------------------------------------------------------------


async def create_stealth_context(
    playwright: Playwright,
    profile_dir: str | None = None,
    headless: bool = False,
) -> BrowserContext:
    """Launch a Chromium persistent context with stealth settings.

    Parameters
    ----------
    playwright : Playwright
        A running Playwright instance (from ``async_playwright().start()``).
    profile_dir : str | None
        Path to a persistent browser profile directory.  When provided the
        context keeps cookies / localStorage between runs so you stay logged in.
    headless : bool
        Run in headless mode.  Defaults to ``False`` because many sites detect
        headless browsers.
    """
    viewport = _random_viewport()
    user_agent = _random_user_agent()

    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--disable-infobars",
        f"--window-size={viewport['width']},{viewport['height']}",
    ]

    if profile_dir:
        # Persistent context stores cookies/localStorage on disk.
        profile = Path(profile_dir).expanduser().resolve()
        profile.mkdir(parents=True, exist_ok=True)

        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=headless,
            viewport=viewport,
            user_agent=user_agent,
            args=launch_args,
            locale="en-US",
            timezone_id="America/New_York",
            ignore_https_errors=True,
        )
    else:
        browser = await playwright.chromium.launch(
            headless=headless,
            args=launch_args,
        )
        context = await browser.new_context(
            viewport=viewport,
            user_agent=user_agent,
            locale="en-US",
            timezone_id="America/New_York",
            ignore_https_errors=True,
        )

    # Inject stealth script into every new page.
    await context.add_init_script(STEALTH_JS)
    return context
