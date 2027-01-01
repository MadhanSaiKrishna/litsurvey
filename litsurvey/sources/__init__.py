"""Search across the sources and fuse the results."""
import sys

from .. import papers
from . import arxiv, crossref, europepmc, iacr, ieee_browser, openalex, pubmed, semanticscholar

# name -> (search function, rank-fusion weight). The three big indexes carry full
# weight; single-portal sources carry half so a niche preprint does not outrank
# a well-cited paper merely by being first in its own short list.
SOURCES = {
    "openalex": (openalex.search, 1.0),
    "s2": (semanticscholar.search, 1.0),
    "arxiv": (arxiv.search, 1.0),
    # half weight like the other single-field sources: for an engineering query,
    # PubMed's own top hits are often biomedical papers with no citations
    "pubmed": (pubmed.search, 0.5),
    "techrxiv": (crossref.portal("techrxiv"), 0.5),
    "researchsquare": (crossref.portal("researchsquare"), 0.5),
    "iacr": (iacr.search, 0.5),
    # off by default, each because it largely repeats a source already listed
    "europepmc": (europepmc.search, 0.7),  # PubMed's ground plus bioRxiv/medRxiv preprints
    "crossref": (crossref.search, 0.7),    # all DOI-registered works; overlaps OpenAlex
    # optional Playwright browser backend (opt-in via --sources ieee_browser or --mode browser|hybrid)
    "ieee_browser": (ieee_browser.search, 0.9),
}
DEFAULT_SOURCES = ("openalex", "s2", "arxiv", "pubmed", "techrxiv", "researchsquare", "iacr")
BROWSER_SOURCES = ("ieee_browser",)
SEARCH_MODES = ("api", "browser", "hybrid")


def resolve_sources(sources=None, search_mode="api"):
    """Resolve effective source names from explicit list or search_mode."""
    if sources:
        return list(sources)
    mode = (search_mode or "api").strip().lower()
    if mode == "api":
        return list(DEFAULT_SOURCES)
    if mode == "browser":
        return list(BROWSER_SOURCES)
    if mode == "hybrid":
        return list(DEFAULT_SOURCES) + list(BROWSER_SOURCES)
    raise ValueError(f"unknown search mode {search_mode!r}; choose from {list(SEARCH_MODES)}")


def run_search(query, limit=20, year_from=None, sources=None, search_mode="api",
               headless=None, use_cache=None):
    """Returns (papers, stats). stats = {source: hit count or 'error: ...'}."""
    requested = resolve_sources(sources=sources, search_mode=search_mode)
    names = [s for s in requested if s in SOURCES]
    unknown = [s for s in requested if s not in SOURCES]
    if unknown:
        raise ValueError(f"unknown source(s) {unknown}; choose from {list(SOURCES)}")
    lists, stats = [], {}
    for name in names:
        fn, weight = SOURCES[name]
        try:
            if name == "ieee_browser":
                res = fn(query, limit=limit, year_from=year_from,
                         headless=headless, use_cache=use_cache)
            else:
                res = fn(query, limit=limit, year_from=year_from)
            lists.append((res, weight))
            stats[name] = len(res)
        except Exception as e:  # noqa: BLE001 - one source failing must not stop the rest
            stats[name] = f"error: {e}"
            print(f"[warn] {name} failed: {e}", file=sys.stderr)
    if not lists:
        raise RuntimeError("all search sources failed: " + "; ".join(
            f"{k} {v}" for k, v in stats.items()))
    return papers.merge(lists), stats
