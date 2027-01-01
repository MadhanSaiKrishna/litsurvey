"""Reusable Playwright session manager for browser-based scholarly sources.

Features:
  - Persistent Chromium user-data directory under ~/.litsurvey/browser_profile/
    so institutional cookies/sessions persist across runs.
  - Configurable headless toggle (arg, config key, or LITSURVEY_BROWSER_HEADLESS).
  - Randomized human-like delays between navigations.
  - Timeouts, retries with backoff, and clean shutdown (no orphaned Chromium).
  - Clear detection of CAPTCHAs / institutional auth walls / bot challenges
    (never attempts to solve or bypass them; raises ChallengeDetectedError).
"""
import os
import random
import re
import sys
import time

from .. import config

PROFILE_DIR = os.path.join(config.DATA_DIR, "browser_profile")


class BrowserUnavailableError(RuntimeError):
    """Raised when Playwright or its Chromium binary is not installed."""


class ChallengeDetectedError(RuntimeError):
    """Raised when a CAPTCHA, bot check, or institutional auth wall is detected."""


_CHALLENGE_PATTERNS = (
    re.compile(r"verify you are (?:a )?human", re.I),
    re.compile(r"checking your browser before accessing", re.I),
    re.compile(r"just a moment\.\.\.", re.I),
    re.compile(r"cf-turnstile|challenges\.cloudflare\.com", re.I),
    re.compile(r"g-recaptcha|hcaptcha\.com|h-captcha", re.I),
    re.compile(r"unusual traffic from your computer", re.I),
    re.compile(r"access denied.*(?:ray id|reference #)", re.I),
    re.compile(r"request blocked.*bot|automated (?:access|queries) detected", re.I),
    re.compile(r"captcha", re.I),
)

_AUTH_URL_PATTERNS = (
    re.compile(r"/seam/login|/idp/profile/saml|shibboleth|institutional.*login", re.I),
    re.compile(r"login\.microsoftonline\.com|wayf\.|openathens", re.I),
)


def resolve_headless(headless=None):
    """Determine headless mode: explicit arg > config/env > True."""
    if headless is not None:
        return bool(headless)
    cfg = config.load()
    raw = str(cfg.get("browser_headless", "")).strip()
    if raw == "":
        return True
    return config.enabled(raw)


def resolve_profile_dir(profile_dir=None):
    if profile_dir:
        return os.path.expanduser(profile_dir)
    env_dir = os.environ.get("LITSURVEY_BROWSER_PROFILE")
    if env_dir:
        return os.path.expanduser(env_dir)
    return PROFILE_DIR


def human_delay(min_s=1.2, max_s=2.8):
    """Sleep a small randomized duration to avoid hammering campus IPs."""
    if max_s <= 0:
        return 0.0
    delay = random.uniform(max(0.0, min_s), max(min_s, max_s))
    time.sleep(delay)
    return delay


def detect_challenge(title="", html="", url=""):
    """Inspect a loaded page for CAPTCHAs, bot challenges, or auth redirects.

    Returns a short reason string if detected, or None otherwise.
    """
    u = url or ""
    for rx in _AUTH_URL_PATTERNS:
        if rx.search(u):
            return f"institutional authentication redirect ({u})"

    t = (title or "").strip()
    # Keep title checks specific so ordinary papers mentioning "captcha" in a
    # title do not trigger false positives on search results pages.
    if re.search(r"^(?:just a moment|attention required|access denied|robot check|security check)", t, re.I):
        return f"anti-bot challenge page (title: {t!r})"

    snippet = (html or "")[:20000]
    has_results_hint = bool(re.search(r"xpl-results-item|List-results-items|document-title", snippet, re.I))
    if not has_results_hint:
        for rx in _CHALLENGE_PATTERNS:
            if rx.search(snippet):
                return f"bot challenge or CAPTCHA detected ({rx.pattern})"
        if re.search(r"<title>[^<]*(?:sign in|log in|institutional login)[^<]*</title>", snippet, re.I):
            return "institutional sign-in page detected"
    return None


def _is_transient_error(exc):
    msg = f"{type(exc).__name__}: {exc}".lower()
    markers = (
        "timeout", "connectionabortederror", "winerror 10053",
        "connectionreseterror", "net::err_", "econnreset", "epipe",
        "target page, context or browser has been closed",
    )
    return any(m in msg for m in markers)


class BrowserSession:
    """Context manager wrapping a persistent synchronous Playwright Chromium context."""

    def __init__(self, headless=None, profile_dir=None, timeout_ms=30000,
                 user_agent=None, delay_range=(1.2, 2.8)):
        self.headless = resolve_headless(headless)
        self.profile_dir = resolve_profile_dir(profile_dir)
        self.timeout_ms = int(timeout_ms)
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/128.0.0.0 Safari/537.36"
        )
        self.delay_range = delay_range
        self._pw = None
        self.context = None
        self.page = None

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            raise BrowserUnavailableError(
                "Playwright is not installed. Install browser dependencies with:\n"
                "  pip install -e .[browser]\n"
                "  python -m playwright install chromium"
            ) from e

        config.ensure_data_dir()
        os.makedirs(self.profile_dir, mode=0o700, exist_ok=True)
        try:
            self._pw = sync_playwright().start()
            self.context = self._pw.chromium.launch_persistent_context(
                user_data_dir=self.profile_dir,
                headless=self.headless,
                user_agent=self.user_agent,
                viewport={"width": 1280, "height": 840},
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                ],
                timeout=self.timeout_ms,
            )
            self.context.set_default_timeout(self.timeout_ms)
            self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
            return self
        except Exception as e:  # noqa: BLE001
            self.close()
            msg = str(e)
            if "Executable doesn't exist" in msg or "playwright install" in msg.lower():
                raise BrowserUnavailableError(
                    "Chromium browser binary is not installed for Playwright. Run:\n"
                    "  python -m playwright install chromium"
                ) from e
            raise RuntimeError(f"failed to launch Chromium browser: {e}") from e

    def navigate(self, url, wait_selector=None, retries=2, backoff_s=2.0):
        """Navigate with retries/backoff, networkidle wait, and challenge detection."""
        last_err = None
        for attempt in range(retries + 1):
            try:
                if attempt > 0:
                    wait_s = backoff_s * (2 ** (attempt - 1))
                    print(f"[warn] browser retry {attempt}/{retries} in {wait_s:.1f}s for {url}", file=sys.stderr)
                    time.sleep(wait_s)
                self.page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                try:
                    self.page.wait_for_load_state("networkidle", timeout=min(12000, self.timeout_ms))
                except Exception:  # noqa: BLE001 - dynamic sites may keep analytics open
                    pass
                if wait_selector:
                    try:
                        self.page.wait_for_selector(wait_selector, timeout=min(15000, self.timeout_ms))
                    except Exception:  # noqa: BLE001 - check challenge or empty state below
                        pass
                title = ""
                try:
                    title = self.page.title()
                except Exception:  # noqa: BLE001
                    pass
                html = self.page.content()
                reason = detect_challenge(title=title, html=html, url=self.page.url)
                if reason:
                    raise ChallengeDetectedError(
                        f"{reason}. Run once in headed mode (--headed or "
                        f"LITSURVEY_BROWSER_HEADLESS=false) to complete institutional "
                        f"sign-in/verification in the persistent profile "
                        f"({self.profile_dir}), or export CSV/BibTeX manually and run "
                        f"`litsurvey import <file>`."
                    )
                return html
            except ChallengeDetectedError:
                raise
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt < retries and _is_transient_error(e):
                    continue
                break
        raise RuntimeError(f"browser navigation failed for {url}: {type(last_err).__name__}: {last_err}")

    def pause(self):
        return human_delay(*self.delay_range)

    def close(self):
        """Close context and Playwright driver cleanly without raising."""
        ctx, pw = self.context, self._pw
        self.context = self.page = self._pw = None
        if ctx is not None:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:  # noqa: BLE001
                pass

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
