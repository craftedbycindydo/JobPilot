"""Chrome CDP browser connection over raw WebSocket.

Connects to a real Chrome instance via CDP on port 9223.
No Playwright — just websocket-client and urllib.
"""

import json
import time
import urllib.request
from pathlib import Path

import websocket

CDP_PORT = 9223
CDP_BASE = f"http://127.0.0.1:{CDP_PORT}"

CHROME_APP = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_REAL = Path.home() / "Library/Application Support/Google/Chrome"
CHROME_CDP_PROFILE = Path.home() / ".openclaw/workspace/jobpilot/chrome_cdp_profile"


def is_cdp_running() -> bool:
    """Check if Chrome CDP is reachable."""
    try:
        urllib.request.urlopen(f"{CDP_BASE}/json/version", timeout=3)
        return True
    except Exception:
        return False


def get_browser_ws() -> str:
    """Return the browser-level websocket debugger URL."""
    data = json.loads(urllib.request.urlopen(f"{CDP_BASE}/json/version", timeout=5).read())
    return data["webSocketDebuggerUrl"]


def list_tabs() -> list[dict]:
    """Return all open page tabs (excludes iframes, service workers, etc.)."""
    tabs = json.loads(urllib.request.urlopen(f"{CDP_BASE}/json/list", timeout=5).read())
    return [t for t in tabs if t.get("type") == "page"]


class CDPConnection:
    """Lightweight CDP connection to a single Chrome tab via WebSocket."""

    def __init__(self, ws_url: str, timeout: int = 20):
        self.ws = websocket.create_connection(ws_url, timeout=timeout)
        self._msg_id = 1

    def send(self, method: str, params: dict | None = None) -> dict:
        """Send a CDP command and wait for the matching response."""
        msg = {"id": self._msg_id, "method": method}
        if params:
            msg["params"] = params
        self.ws.send(json.dumps(msg))
        target_id = self._msg_id
        self._msg_id += 1
        while True:
            resp = json.loads(self.ws.recv())
            if resp.get("id") == target_id:
                return resp

    def navigate(self, url: str, wait: float = 7.0) -> dict:
        """Navigate to a URL and wait for the page to load."""
        self.send("Page.enable")
        result = self.send("Page.navigate", {"url": url})
        time.sleep(wait)
        return result

    def evaluate(self, expression: str) -> str | None:
        """Evaluate a JS expression and return its value (or None on error)."""
        result = self.send("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
        })
        return result.get("result", {}).get("result", {}).get("value")

    def click(self, selector: str) -> str | None:
        """Click an element by CSS selector."""
        return self.evaluate(
            f"(() => {{ const el = document.querySelector('{selector}'); "
            f"if (el) {{ el.click(); return 'clicked'; }} return 'not found'; }})()"
        )

    def screenshot(self, path: str = "/tmp/jobpilot_debug.png") -> str:
        """Capture a screenshot and save to disk. Returns the file path."""
        import base64
        result = self.send("Page.captureScreenshot", {"format": "png"})
        data = result.get("result", {}).get("data", "")
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))
        return path

    def close(self):
        self.ws.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def connect(tab_index: int = 0) -> CDPConnection:
    """Connect to a Chrome tab by index. Returns a CDPConnection."""
    tabs = list_tabs()
    if not tabs:
        raise RuntimeError("No Chrome tabs found. Is Chrome running with --remote-debugging-port=9223?")
    ws_url = tabs[tab_index]["webSocketDebuggerUrl"]
    return CDPConnection(ws_url)
