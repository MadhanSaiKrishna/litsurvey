"""Local SQLite cache under ~/.litsurvey/cache/ for browser-based sources.

Keys:
  - Query cache: (source, normalized_query, max_results, year_from)
  - DOI cache:   normalized DOI
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import time

from ..config import DATA_DIR, ensure_data_dir

CACHE_DIR = os.path.join(DATA_DIR, "cache")
CACHE_DB = os.path.join(CACHE_DIR, "litsurvey_cache.sqlite")
DEFAULT_TTL = 7 * 24 * 3600  # 7 days


def normalize_query(query):
    """Lowercase, collapse whitespace, strip punctuation edges."""
    q = re.sub(r"\s+", " ", (query or "").strip().casefold())
    return q


def normalize_doi(doi):
    d = (doi or "").strip().lower()
    d = re.sub(r"^doi:\s*", "", d)
    d = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", d)
    d = re.sub(r"^doi:\s*", "", d)
    return d.strip()


def make_query_key(source, query, max_results, year_from=None):
    norm = normalize_query(query)
    raw = f"{source.strip().lower()}|{norm}|{int(max_results)}|{year_from or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _db_path():
    return os.environ.get("LITSURVEY_CACHE_DB") or CACHE_DB


def _connect():
    path = _db_path()
    parent = os.path.dirname(path)
    if parent == CACHE_DIR:
        ensure_data_dir()
    os.makedirs(parent, mode=0o700, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS query_cache (
            cache_key   TEXT PRIMARY KEY,
            source      TEXT NOT NULL,
            query       TEXT NOT NULL,
            max_results INTEGER NOT NULL,
            year_from   INTEGER,
            payload     TEXT NOT NULL,
            created_at  REAL NOT NULL,
            ttl_seconds REAL NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS doi_cache (
            doi         TEXT PRIMARY KEY,
            source      TEXT NOT NULL,
            payload     TEXT NOT NULL,
            created_at  REAL NOT NULL,
            ttl_seconds REAL NOT NULL
        )"""
    )
    return conn


def get_query(source, query, max_results, year_from=None, ttl=None, now=None):
    """Return cached list of paper dicts, or None on miss / expiry / error."""
    key = make_query_key(source, query, max_results, year_from)
    now = time.time() if now is None else now
    try:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT payload, created_at, ttl_seconds FROM query_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        payload, created_at, stored_ttl = row
        effective_ttl = stored_ttl if ttl is None else float(ttl)
        if effective_ttl >= 0 and (now - float(created_at)) > effective_ttl:
            return None
        data = json.loads(payload)
        return data if isinstance(data, list) else None
    except Exception as e:  # noqa: BLE001 - cache errors must never break search
        print(f"[warn] cache read failed ({source}): {e}", file=sys.stderr)
        return None


def set_query(source, query, max_results, papers, year_from=None, ttl=None, now=None):
    """Persist query results and also index any papers that carry a DOI."""
    key = make_query_key(source, query, max_results, year_from)
    now = time.time() if now is None else now
    ttl_val = DEFAULT_TTL if ttl is None else float(ttl)
    try:
        conn = _connect()
        try:
            conn.execute(
                """INSERT OR REPLACE INTO query_cache
                   (cache_key, source, query, max_results, year_from, payload, created_at, ttl_seconds)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (key, source, normalize_query(query), int(max_results),
                 int(year_from) if year_from else None,
                 json.dumps(papers, ensure_ascii=False), now, ttl_val),
            )
            for p in papers:
                ndoi = normalize_doi(p.get("doi"))
                if ndoi:
                    conn.execute(
                        """INSERT OR REPLACE INTO doi_cache
                           (doi, source, payload, created_at, ttl_seconds)
                           VALUES (?, ?, ?, ?, ?)""",
                        (ndoi, source, json.dumps(p, ensure_ascii=False), now, ttl_val),
                    )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 - cache errors must never break search
        print(f"[warn] cache write failed ({source}): {e}", file=sys.stderr)


def get_doi(doi, ttl=None, now=None):
    """Return cached paper dict for a DOI, or None on miss / expiry / error."""
    ndoi = normalize_doi(doi)
    if not ndoi:
        return None
    now = time.time() if now is None else now
    try:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT payload, created_at, ttl_seconds FROM doi_cache WHERE doi = ?",
                (ndoi,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        payload, created_at, stored_ttl = row
        effective_ttl = stored_ttl if ttl is None else float(ttl)
        if effective_ttl >= 0 and (now - float(created_at)) > effective_ttl:
            return None
        data = json.loads(payload)
        return data if isinstance(data, dict) else None
    except Exception as e:  # noqa: BLE001
        print(f"[warn] doi cache read failed: {e}", file=sys.stderr)
        return None


def set_doi(doi, paper, source="browser", ttl=None, now=None):
    ndoi = normalize_doi(doi)
    if not ndoi:
        return
    now = time.time() if now is None else now
    ttl_val = DEFAULT_TTL if ttl is None else float(ttl)
    try:
        conn = _connect()
        try:
            conn.execute(
                """INSERT OR REPLACE INTO doi_cache
                   (doi, source, payload, created_at, ttl_seconds)
                   VALUES (?, ?, ?, ?, ?)""",
                (ndoi, source, json.dumps(paper, ensure_ascii=False), now, ttl_val),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"[warn] doi cache write failed: {e}", file=sys.stderr)


def clear_expired(now=None):
    """Delete expired cache entries. Returns total rows removed."""
    now = time.time() if now is None else now
    try:
        conn = _connect()
        try:
            c1 = conn.execute("DELETE FROM query_cache WHERE (? - created_at) > ttl_seconds", (now,)).rowcount
            c2 = conn.execute("DELETE FROM doi_cache WHERE (? - created_at) > ttl_seconds", (now,)).rowcount
            conn.commit()
            return (c1 or 0) + (c2 or 0)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        print(f"[warn] cache prune failed: {e}", file=sys.stderr)
        return 0
