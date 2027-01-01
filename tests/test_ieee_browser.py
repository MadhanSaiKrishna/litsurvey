"""Tests for IEEE Xplore browser adapter, cache, importer, and graceful errors."""
import http.client
import json
import threading

import pytest

from litsurvey import history, papers, web
from litsurvey.sources import browser_base, cache, ieee_browser, importer, run_search, resolve_sources

IEEE_FIXTURE_HTML = """
<html><body>
<div class="List-results-items">
  <xpl-results-item data-doi="10.1109/TPAMI.2024.1234567">
    <h3 class="text-md-md-lh">
      <a href="/document/10456789/">Physics-Informed Neural Networks for Inverse Scattering</a>
    </h3>
    <p class="author">
      <a href="/author/1"><span>Ada Lovelace</span></a>;
      <a href="/author/2"><span>Alan Turing</span></a>
    </p>
    <div class="description">
      <a href="/xpl/RecentIssue.jsp?punumber=34">IEEE Transactions on Pattern Analysis and Machine Intelligence</a>
      <div class="publisher-info-container">
        <span>Year: 2024</span> | <span>Volume: 46</span>
      </div>
    </div>
    <div class="js-displayer-content">Abstract: We present a physics-informed solver for inverse problems.</div>
    <div class="result-item-align-right">
      <a href="/document/10456789/citations">Papers (42)</a>
    </div>
  </xpl-results-item>
  <xpl-results-item>
    <h3>
      <a href="/document/9001122/">Legacy Radar Estimation Method</a>
    </h3>
    <p class="author"><a href="/author/3">Grace Hopper</a></p>
    <div class="description">
      <a href="/xpl/conhome/1">IEEE Radar Conference</a>
      <div class="publisher-info-container"><span>Year: 2019</span></div>
    </div>
    <div>DOI: https://doi.org/10.1109/RADAR.2019.9001122</div>
  </xpl-results-item>
</div>
</body></html>
"""


def test_ieee_parse_matches_litsurvey_schema():
    out = ieee_browser.parse_results_html(IEEE_FIXTURE_HTML)
    assert len(out) == 2
    p = out[0]
    assert set(p.keys()) == set(papers.FIELDS)
    assert p["title"] == "Physics-Informed Neural Networks for Inverse Scattering"
    assert p["year"] == 2024
    assert p["venue"] == "IEEE Transactions on Pattern Analysis and Machine Intelligence"
    assert p["authors"] == ["Ada Lovelace", "Alan Turing"]
    assert p["doi"] == "10.1109/TPAMI.2024.1234567"
    assert p["url"] == "https://ieeexplore.ieee.org/document/10456789/"
    assert p["abstract"] == "We present a physics-informed solver for inverse problems."
    assert p["citations"] == 42
    assert p["sources"] == ["ieee_browser"]

    old = out[1]
    assert old["year"] == 2019
    assert old["doi"] == "10.1109/RADAR.2019.9001122"
    assert old["authors"] == ["Grace Hopper"]
    assert len(ieee_browser.parse_results_html(IEEE_FIXTURE_HTML, year_from=2020)) == 1
    assert len(ieee_browser.parse_results_html(IEEE_FIXTURE_HTML, limit=1)) == 1


def test_build_search_url_includes_year_and_page():
    url = ieee_browser.build_search_url("beamforming radar", page=2, year_from=2021)
    assert "ieeexplore.ieee.org/search/searchresult.jsp" in url
    assert "queryText=beamforming+radar" in url
    assert "pageNumber=2" in url
    assert "ranges=2021_2100_Year" in url


def test_cache_query_and_doi_hit_miss_expiry(monkeypatch, tmp_path):
    db_file = tmp_path / "cache.sqlite"
    monkeypatch.setattr(cache, "CACHE_DB", str(db_file))
    monkeypatch.delenv("LITSURVEY_CACHE_DB", raising=False)

    assert cache.get_query("ieee_browser", "PINN  Solver", 10, now=1000) is None
    sample = ieee_browser.parse_results_html(IEEE_FIXTURE_HTML, limit=1)
    cache.set_query("ieee_browser", "PINN  Solver", 10, sample, ttl=60, now=1000)

    # Normalized whitespace/case hits the same entry
    hit = cache.get_query("ieee_browser", "  pinn solver ", 10, now=1030)
    assert hit is not None and len(hit) == 1
    assert hit[0]["doi"] == "10.1109/TPAMI.2024.1234567"

    # DOI index also populated
    doi_hit = cache.get_doi("DOI:https://doi.org/10.1109/tpami.2024.1234567", now=1030)
    assert doi_hit is not None and doi_hit["title"] == sample[0]["title"]

    # Expired after TTL
    assert cache.get_query("ieee_browser", "pinn solver", 10, now=1100) is None
    assert cache.get_doi("10.1109/TPAMI.2024.1234567", now=1100) is None
    assert cache.clear_expired(now=1100) == 2


def test_resolve_sources_and_hybrid_deduplication(monkeypatch):
    assert "ieee_browser" not in resolve_sources(search_mode="api")
    assert resolve_sources(search_mode="browser") == ["ieee_browser"]
    assert "ieee_browser" in resolve_sources(search_mode="hybrid")
    assert "openalex" in resolve_sources(search_mode="hybrid")

    ieee_items = ieee_browser.parse_results_html(IEEE_FIXTURE_HTML, limit=1)
    oa_items = [papers.make(
        title="Physics-Informed Neural Networks for Inverse Scattering",
        year=2024,
        venue="IEEE TPAMI",
        authors=["Ada Lovelace"],
        doi="10.1109/tpami.2024.1234567",
        citations=50,
        sources=["openalex"],
    )]
    monkeypatch.setattr("litsurvey.sources.SOURCES", {
        "openalex": (lambda q, limit=20, year_from=None: oa_items, 1.0),
        "ieee_browser": (lambda q, limit=20, year_from=None, headless=None, use_cache=None: ieee_items, 0.9),
    })
    merged, stats = run_search("pinn", sources=["openalex", "ieee_browser"])
    assert len(merged) == 1
    assert merged[0]["sources"] == ["ieee_browser", "openalex"]
    assert merged[0]["citations"] == 50
    assert merged[0]["abstract"].startswith("We present")
    assert stats == {"openalex": 1, "ieee_browser": 1}


def test_detect_challenge_flags_auth_and_captcha_without_false_positive():
    assert browser_base.detect_challenge(
        title="Just a moment...", html="<div>Checking your browser before accessing</div>",
        url="https://ieeexplore.ieee.org/search/searchresult.jsp",
    ) is not None
    assert browser_base.detect_challenge(
        title="Sign In", html="<html><body>Enter credentials</body></html>",
        url="https://idp.example.edu/idp/profile/saml2/SSO",
    ) is not None
    # Normal results page mentioning "CAPTCHA" in a paper title must NOT trigger
    normal_html = '<xpl-results-item><h3><a href="/document/1/">Solving CAPTCHA with CNNs</a></h3></xpl-results-item>'
    assert browser_base.detect_challenge(
        title="IEEE Xplore Search Results", html=normal_html,
        url="https://ieeexplore.ieee.org/search/searchresult.jsp",
    ) is None


def test_ieee_search_returns_partial_results_on_connection_drop(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "CACHE_DB", str(tmp_path / "c.sqlite"))

    class FakeSession:
        def __init__(self):
            self.calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def pause(self):
            pass

        def navigate(self, url, wait_selector=None):
            self.calls += 1
            if self.calls == 1:
                return IEEE_FIXTURE_HTML
            raise ConnectionAbortedError("[WinError 10053] An established connection was aborted")

    res = ieee_browser.search("pinn", limit=5, use_cache=False, _session_factory=FakeSession)
    assert len(res) == 2
    assert res[0]["sources"] == ["ieee_browser"]


def test_ieee_search_graceful_fallback_in_run_search(monkeypatch):
    def failing_ieee(q, **kw):
        raise browser_base.ChallengeDetectedError("bot challenge or CAPTCHA detected")

    def ok_oa(q, limit=20, year_from=None):
        return [papers.make(title="OA Paper", year=2025, doi="10.1/oa", sources=["openalex"])]

    monkeypatch.setattr("litsurvey.sources.SOURCES", {
        "openalex": (ok_oa, 1.0),
        "ieee_browser": (failing_ieee, 0.9),
    })
    merged, stats = run_search("radar", sources=["openalex", "ieee_browser"])
    assert len(merged) == 1 and merged[0]["title"] == "OA Paper"
    assert stats["openalex"] == 1
    assert stats["ieee_browser"].startswith("error:")


def test_csv_and_bibtex_importer():
    csv_text = (
        "Document Title,Authors,Publication Title,Publication Year,DOI,Abstract,PDF Link,Article Citation Count\n"
        '"Adaptive Beamforming","Doe, Jane; Smith, John","IEEE TSP",2023,10.1109/TSP.2023.1,"Great abstract.",https://ieeexplore.ieee.org/document/77/,14\n'
    )
    from_csv = importer.parse_csv(csv_text)
    assert len(from_csv) == 1
    p = from_csv[0]
    assert set(p.keys()) == set(papers.FIELDS)
    assert p["title"] == "Adaptive Beamforming"
    assert p["authors"] == ["Jane Doe", "John Smith"]
    assert p["year"] == 2023 and p["citations"] == 14 and p["doi"] == "10.1109/TSP.2023.1"

    bib_text = """
    @ARTICLE{doe2023adaptive,
      author={Doe, Jane and Smith, John},
      journal={IEEE Transactions on Signal Processing},
      title={{Adaptive} Beamforming for {MIMO}},
      year={2023},
      doi={10.1109/TSP.2023.1},
      abstract={Great abstract.}
    }
    """
    from_bib = importer.parse_bibtex(bib_text)
    assert len(from_bib) == 1
    b = from_bib[0]
    assert b["title"] == "Adaptive Beamforming for MIMO"
    assert b["authors"] == ["Jane Doe", "John Smith"]
    assert b["doi"] == "10.1109/TSP.2023.1"

    # Deduplicates cleanly with IEEE browser / API results
    merged = papers.merge([from_csv, from_bib])
    assert len(merged) == 1


def test_web_import_endpoint_saves_history(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "RUNS", str(tmp_path / "runs"))
    monkeypatch.setattr(history, "INDEX", str(tmp_path / "history.jsonl"))
    srv = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        body = json.dumps({
            "filename": "export.csv",
            "content": "Document Title,Publication Year,DOI\nMy IEEE Paper,2024,10.1109/X.2024.1\n",
        })
        conn.request("POST", "/api/import", body=body, headers={
            "Host": f"127.0.0.1:{port}",
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
        })
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        assert resp.status == 200
        assert data["run_id"].endswith("-import")
        assert len(data["result"]["papers"]) == 1
        assert history.load(data["run_id"])["papers"][0]["title"] == "My IEEE Paper"
    finally:
        srv.shutdown()
        srv.server_close()
