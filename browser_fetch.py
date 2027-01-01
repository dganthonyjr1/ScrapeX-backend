"""
Browser Fetch for ScrapeX (step 2: get through the walls)

One shared way to load a page the way a real visitor's browser does,
plus one shared way to say honestly "that page is behind a bot wall".

Used by:
- directory_scraper.py  (directory pages are fetched in a real browser
  as a first class path, not a last resort)
- universal_scraper.py  (single business pages fall back to the browser
  only when the plain fetch is walled; normal sites are untouched)

Rules this module lives by:
- No paid routing, no proxy services, no accounts or keys. It is the
  Playwright Chromium that is already installed in the build, dressed
  and paced like an ordinary desktop visitor.
- A wall is reported as a wall. Callers get status "walled" with a
  reason, never a silent empty page dressed up as success.
- One retry with a pause before a wall is declared.

Playwright is imported lazily inside the fetch function so that the
wall detection helpers stay importable on a machine without the
browser installed.
"""

import logging
import random
import time
from typing import Dict, Optional

logger = logging.getLogger(__name__)

# A current, ordinary desktop Chrome identity.
CHROME_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Status codes that mean "a gatekeeper answered, not the page".
WALL_STATUS_CODES = {401, 403, 407, 429}

# Phrases and fingerprints that only appear on block and challenge
# pages (Cloudflare, DataDome, Incapsula, PerimeterX, Sucuri and
# friends), or on a search engine's automated traffic block. These
# are deliberately specific: the plain word "captcha" is NOT in this
# list, because plenty of honest contact pages mention their form's
# captcha without walling the visitor out.
WALL_MARKERS = [
    "just a moment...",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "attention required",
    "cf-chl-",
    "challenge-platform",
    "__cf_chl",
    "please complete the security check",
    "verify you are human",
    "are you a robot",
    "unusual traffic from your computer network",
    "captcha-delivery",
    "geo.captcha",
    "px-captcha",
    "perimeterx",
    "_incapsula_",
    "incapsula incident",
    "sucuri website firewall",
    "pardon our interruption",
    "access to this page has been denied",
    "this website is using a security service to protect itself",
    "the request was blocked",
    "ddos protection by",
]


def detect_wall(status_code: Optional[int], html: Optional[str]) -> Optional[str]:
    """
    Return a short reason string if this response is a bot wall,
    or None if it looks like a real page.

    Checks the HTTP status first, then the page body for challenge
    and block fingerprints.
    """
    if status_code in WALL_STATUS_CODES:
        return f"HTTP {status_code} from a bot wall"

    if html:
        lowered = html.lower()
        for marker in WALL_MARKERS:
            if marker in lowered:
                return f"challenge page fingerprint: {marker}"

    return None


def _browser_once(url: str, timeout_ms: int) -> Dict:
    """One real browser visit. Returns a fetch result dict."""
    from playwright.sync_api import sync_playwright

    result = {
        "status": "error",
        "http_status": None,
        "html": None,
        "final_url": url,
        "wall_reason": None,
        "error": None,
    }

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            context = browser.new_context(
                user_agent=CHROME_USER_AGENT,
                locale="en-US",
                timezone_id="America/New_York",
                viewport={"width": 1440, "height": 900},
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            # Ordinary browser surface: no automation flag showing.
            context.add_init_script(
                """
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
                """
            )
            page = context.new_page()

            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if response is not None:
                result["http_status"] = response.status

            # Let scripts settle the way they do for a person.
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            page.wait_for_timeout(random.randint(1200, 2200))

            # A few human paced scrolls before reading, so lazy
            # content loads and the visit does not read the raw shell.
            try:
                for fraction in (0.35, 0.7, 1.0):
                    page.evaluate(
                        "(f) => window.scrollTo(0, document.body.scrollHeight * f)",
                        fraction,
                    )
                    page.wait_for_timeout(random.randint(400, 750))
            except Exception:
                pass

            content = page.content()

            # Some challenges clear themselves after a few seconds in
            # a real browser. If the first read looks walled, wait
            # once and read again before believing it.
            wall = detect_wall(result["http_status"], content)
            if wall:
                page.wait_for_timeout(4000)
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                content = page.content()
                wall = detect_wall(result["http_status"], content)

            result["html"] = content
            result["final_url"] = page.url
            browser.close()

            if wall:
                result["status"] = "walled"
                result["wall_reason"] = wall
            elif content and len(content.strip()) < 200:
                result["status"] = "error"
                result["error"] = "Page loaded but came back essentially empty"
            else:
                result["status"] = "ok"

    except Exception as e:
        result["status"] = "error"
        result["error"] = str(e)

    return result


def fetch_page_with_browser(url: str, timeout_ms: int = 45000,
                            retry_pause_seconds: int = 5) -> Dict:
    """
    Load a page in a real browser, the way a visitor would.

    Returns a dict:
      status:      "ok", "walled", or "error"
      http_status: the main response status code, when known
      html:        the rendered page HTML (present on "ok"; may be
                   present on "walled" for evidence)
      final_url:   where the visit ended up after redirects
      wall_reason: why it counts as a wall, when status is "walled"
      error:       what went wrong, when status is "error"

    A walled first attempt is retried once after a pause before the
    wall is declared.
    """
    first = _browser_once(url, timeout_ms)
    if first["status"] != "walled":
        return first

    logger.info(f"First browser visit to {url} looks walled "
                f"({first['wall_reason']}); pausing, then one retry")
    time.sleep(retry_pause_seconds)

    second = _browser_once(url, timeout_ms)
    if second["status"] == "ok":
        second["retried"] = True
    return second
