"""IEEE Xplore browser-automation source adapter (Playwright + BeautifulSoup).

Uses a persistent Chromium profile under ~/.litsurvey/browser_profile/ and
caches results locally in SQLite (~/.litsurvey/cache/) to stay polite to
campus IPs and avoid redundant page loads.
"""
import re
import sys
import urllib.parse

from .. import config, papers
from . import browser_base, cache

SOURCE_NAME = "ieee_browser"
BASE_URL = "https://ieeexplore.ieee.org"
DEFAULT_MAX_RESULTS = 10
RESULT_SELECTOR = "xpl-results-item, .List-results-items, .no-results-message"

_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"'<>\[\]{}|]+)", re.I)
_YEAR_RE = re.compile(r"Year:\s*((?:19|20)\d{2})\b", re.I)
_ANY_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_CITES_RE = re.compile(r"(?:Papers|Cited\s*by|Citations)\s*\(?\s*(\d+)\s*\)?", re.I)
_DOC_ID_RE = re.compile(r"/document/(\d+)")


def build_search_url(query, page=1, year_from=None, year_to=None):
    """Build an IEEE Xplore search results page URL."""
    params = {
        "newsearch": "true",
        "queryText": query,
        "pageNumber": str(max(1, int(page))),
    }
    if year_from:
        end = int(year_to) if year_to else 2100
        params["ranges"] = f"{int(year_from)}_{end}_Year"
    return f"{BASE_URL}/search/searchresult.jsp?" + urllib.parse.urlencode(params)


def _clean(text):
    return re.sub(r"\s+", " ", (text or "")).strip()


def _clean_doi(raw):
    d = _clean(raw).rstrip(".,;:")
    d = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", d, flags=re.I)
    return d.strip()


def _normalize_url(href):
    href = (href or "").strip()
    if not href:
        return ""
    if href.startswith("/"):
        url = BASE_URL + href
    elif href.startswith("http"):
        url = href
    else:
        url = f"{BASE_URL}/{href}"
    m = _DOC_ID_RE.search(url)
    if m:
        return f"{BASE_URL}/document/{m.group(1)}/"
    return url


def _extract_card(card):
    """Extract a single litsurvey paper dict from an IEEE Xplore result card."""
    title_el = (
        card.select_one("h3 a")
        or card.select_one(".result-item-title a")
        or card.select_one("h2 a")
        or card.select_one("a[href*='/document/']")
    )
    if not title_el:
        return None
    title = _clean(title_el.get_text(" ", strip=True))
    if not title:
        return None
    url = _normalize_url(title_el.get("href"))

    # Authors
    author_els = (
        card.select("p.author a")
        or card.select(".author a")
        or card.select("xpl-authors-name-list a")
        or card.select("p.author span")
    )
    authors = []
    seen_a = set()
    for el in author_els:
        name = _clean(el.get_text(" ", strip=True)).strip(";,")
        if name and name not in seen_a:
            seen_a.add(name)
            authors.append(name)

    # Venue
    venue_el = (
        card.select_one(".description a")
        or card.select_one(".publisher-info-container a")
        or card.select_one(".publication-title")
    )
    venue = _clean(venue_el.get_text(" ", strip=True)) if venue_el else ""

    # Year
    info_el = card.select_one(".publisher-info-container") or card.select_one(".description") or card
    info_text = _clean(info_el.get_text(" ", strip=True))
    ym = _YEAR_RE.search(info_text) or _ANY_YEAR_RE.search(info_text)
    year = int(ym.group(1)) if ym else None

    # DOI
    doi = _clean_doi(card.get("data-doi") or "")
    if not doi:
        doi_link = card.select_one("a[href*='doi.org/']")
        if doi_link:
            doi = _clean_doi(doi_link.get("href") or doi_link.get_text(" ", strip=True))
    if not doi:
        dm = _DOI_RE.search(str(card))
        if dm:
            doi = _clean_doi(dm.group(1))

    # Abstract snippet (if rendered on card)
    abs_el = (
        card.select_one(".js-displayer-content")
        or card.select_one(".abstract-text")
        or card.select_one("div[xplhighlight]")
    )
    abstract = _clean(abs_el.get_text(" ", strip=True)) if abs_el else ""
    abstract = re.sub(r"^Abstract:\s*", "", abstract, flags=re.I)

    # Citation count (if rendered on card)
    citations = 0
    cite_el = card.select_one("a[href*='citations'], .result-item-align-right, .stats-document-lh-action")
    if cite_el:
        cm = _CITES_RE.search(_clean(cite_el.get_text(" ", strip=True)))
        if cm:
            citations = int(cm.group(1))
    if not citations:
        cm = _CITES_RE.search(_clean(card.get_text(" ", strip=True)))
        if cm:
            citations = int(cm.group(1))

    return papers.make(
        title=title,
        year=year,
        venue=venue,
        authors=authors,
        doi=doi,
        citations=citations,
        abstract=abstract,
        url=url,
        sources=[SOURCE_NAME],
    )


def parse_results_html(html, year_from=None, limit=None):
    """Parse an IEEE Xplore search results HTML page into litsurvey paper dicts."""
    try:
        from bs4 import BeautifulSoup
    except ImportError as e:
        raise browser_base.BrowserUnavailableError(
            "beautifulsoup4 is required for IEEE HTML parsing. Install with:\n"
            "  pip install -e .[browser]"
        ) from e

    soup = BeautifulSoup(html or "", "html.parser")
    cards = soup.select("xpl-results-item")
    if not cards:
        cards = soup.select(".List-results-items")
    out = []
    for card in cards:
        p = _extract_card(card)
        if not p:
            continue
        if year_from and p["year"] and p["year"] < int(year_from):
            continue
        out.append(p)
        if limit and len(out) >= int(limit):
            break
    return out


def _resolve_use_cache(use_cache=None):
    if use_cache is not None:
        return bool(use_cache)
    cfg = config.load()
    raw = str(cfg.get("browser_cache", "")).strip()
    if raw == "":
        return True
    return config.enabled(raw)


def _resolve_cache_ttl(cache_ttl=None):
    if cache_ttl is not None:
        return float(cache_ttl)
    cfg = config.load()
    raw = str(cfg.get("browser_cache_ttl", "")).strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return cache.DEFAULT_TTL


def search(query, limit=DEFAULT_MAX_RESULTS, year_from=None, headless=None,
           use_cache=None, profile_dir=None, timeout_ms=30000, max_pages=5,
           cache_ttl=None, _session_factory=None):
    """Search IEEE Xplore via Playwright with caching and graceful error handling.

    Returns a list of litsurvey paper dicts. On transient mid-pagination errors,
    logs a warning and returns partial results collected so far.
    """
    limit = max(1, int(limit or DEFAULT_MAX_RESULTS))
    use_cache = _resolve_use_cache(use_cache)
    ttl = _resolve_cache_ttl(cache_ttl)

    if use_cache:
        cached = cache.get_query(SOURCE_NAME, query, limit, year_from=year_from, ttl=ttl)
        if cached is not None:
            return cached[:limit]

    factory = _session_factory or (
        lambda: browser_base.BrowserSession(
            headless=headless,
            profile_dir=profile_dir,
            timeout_ms=timeout_ms,
        )
    )

    results = []
    seen_keys = set()
    try:
        with factory() as session:
            for page_num in range(1, max_pages + 1):
                url = build_search_url(query, page=page_num, year_from=year_from)
                try:
                    html = session.navigate(url, wait_selector=RESULT_SELECTOR)
                except browser_base.ChallengeDetectedError:
                    if results:
                        print(
                            f"[warn] {SOURCE_NAME}: challenge detected on page {page_num}; "
                            f"returning {len(results)} partial result(s)",
                            file=sys.stderr,
                        )
                        break
                    raise
                except Exception as e:  # noqa: BLE001
                    print(
                        f"[warn] {SOURCE_NAME}: page {page_num} failed ({type(e).__name__}: {e})",
                        file=sys.stderr,
                    )
                    if results:
                        break
                    raise

                page_items = parse_results_html(html, year_from=year_from)
                if not page_items:
                    break
                added = 0
                for item in page_items:
                    k = papers.key(item)
                    if k in seen_keys:
                        continue
                    seen_keys.add(k)
                    results.append(item)
                    added += 1
                    if len(results) >= limit:
                        break
                if len(results) >= limit or added == 0:
                    break
                session.pause()
    except (browser_base.BrowserUnavailableError, browser_base.ChallengeDetectedError):
        if results:
            return results[:limit]
        raise
    except Exception as e:  # noqa: BLE001
        if results:
            print(
                f"[warn] {SOURCE_NAME}: interrupted ({type(e).__name__}: {e}); "
                f"returning {len(results)} partial result(s)",
                file=sys.stderr,
            )
            return results[:limit]
        raise

    if use_cache and results:
        cache.set_query(SOURCE_NAME, query, limit, results, year_from=year_from, ttl=ttl)
    return results[:limit]
