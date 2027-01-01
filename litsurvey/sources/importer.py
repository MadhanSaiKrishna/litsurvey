"""Fallback importer for manually exported IEEE Xplore CSV or BibTeX files."""
import csv
import io
import os
import re

from .. import papers

_BIB_ENTRY_RE = re.compile(r"@\s*(\w+)\s*\{\s*([^,\s]+)\s*,", re.I)
_BIB_FIELD_RE = re.compile(r"(\w+)\s*=\s*", re.I)


def _split_authors(raw):
    raw = (raw or "").strip()
    if not raw:
        return []
    if " and " in raw:
        parts = re.split(r"\s+and\s+", raw, flags=re.I)
    elif ";" in raw:
        parts = raw.split(";")
    else:
        parts = [raw]
    out = []
    for p in parts:
        name = re.sub(r"\s+", " ", p).strip().strip("{}")
        if not name:
            continue
        # Convert "Last, First" -> "First Last" for consistency with other sources
        if "," in name:
            chunks = [c.strip() for c in name.split(",", 1)]
            if len(chunks) == 2 and chunks[0] and chunks[1]:
                name = f"{chunks[1]} {chunks[0]}"
        out.append(name)
    return out


def _parse_int(raw):
    s = re.sub(r"[^\d]", "", str(raw or ""))
    return int(s) if s else 0


def _parse_year(raw):
    m = re.search(r"\b((?:19|20)\d{2})\b", str(raw or ""))
    return int(m.group(1)) if m else None


def parse_csv(text, source="ieee_import"):
    """Parse IEEE Xplore CSV export (or litsurvey CSV export) into paper dicts."""
    reader = csv.DictReader(io.StringIO((text or "").lstrip("\ufeff")))
    out = []
    for row in reader:
        # Normalize keys case-insensitively
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        title = norm.get("document title") or norm.get("title") or ""
        if not title:
            continue
        authors = _split_authors(norm.get("authors") or norm.get("author") or "")
        venue = (
            norm.get("publication title")
            or norm.get("venue")
            or norm.get("journal")
            or norm.get("booktitle")
            or ""
        )
        year = _parse_year(norm.get("publication year") or norm.get("year") or "")
        doi = norm.get("doi") or ""
        abstract = norm.get("abstract") or ""
        url = (
            norm.get("pdf link")
            or norm.get("document url")
            or norm.get("url")
            or (f"https://doi.org/{doi}" if doi else "")
        )
        citations = _parse_int(
            norm.get("article citation count")
            or norm.get("cited by count")
            or norm.get("citations")
            or 0
        )
        arxiv = norm.get("arxiv") or ""
        out.append(papers.make(
            title=re.sub(r"\s+", " ", title).strip(),
            year=year,
            venue=venue,
            authors=authors,
            doi=doi,
            arxiv=arxiv,
            citations=citations,
            abstract=re.sub(r"\s+", " ", abstract).strip(),
            url=url,
            sources=[source],
        ))
    return out


def _read_braced(s, pos):
    depth = 0
    start = pos + 1
    i = pos
    while i < len(s):
        ch = s[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return s[start:i], i + 1
        i += 1
    return s[start:], len(s)


def _read_quoted(s, pos):
    start = pos + 1
    i = pos + 1
    while i < len(s):
        if s[i] == '"' and s[i - 1] != "\\":
            return s[start:i], i + 1
        i += 1
    return s[start:], len(s)


def parse_bibtex(text, source="ieee_import"):
    """Parse BibTeX entries (e.g. IEEE Xplore export) into paper dicts."""
    s = text or ""
    out = []
    pos = 0
    while True:
        m = _BIB_ENTRY_RE.search(s, pos)
        if not m:
            break
        # Walk balanced braces from the opening '{' of the entry
        brace_pos = s.find("{", m.start())
        body, end_pos = _read_braced(s, brace_pos)
        pos = end_pos
        comma = body.find(",")
        if comma == -1:
            continue
        fields_str = body[comma + 1:]
        fields = {}
        fi = 0
        while fi < len(fields_str):
            fm = _BIB_FIELD_RE.search(fields_str, fi)
            if not fm:
                break
            name = fm.group(1).strip().lower()
            vi = fm.end()
            while vi < len(fields_str) and fields_str[vi].isspace():
                vi += 1
            if vi >= len(fields_str):
                break
            if fields_str[vi] == "{":
                val, vi = _read_braced(fields_str, vi)
            elif fields_str[vi] == '"':
                val, vi = _read_quoted(fields_str, vi)
            else:
                end = fields_str.find(",", vi)
                if end == -1:
                    val, vi = fields_str[vi:].strip(), len(fields_str)
                else:
                    val, vi = fields_str[vi:end].strip(), end + 1
            fields[name] = re.sub(r"\s+", " ", val.replace("{", "").replace("}", "")).strip()
            fi = vi

        title = fields.get("title") or ""
        if not title:
            continue
        doi = fields.get("doi") or ""
        url = fields.get("url") or (f"https://doi.org/{doi}" if doi else "")
        out.append(papers.make(
            title=title,
            year=_parse_year(fields.get("year") or ""),
            venue=fields.get("journal") or fields.get("booktitle") or "",
            authors=_split_authors(fields.get("author") or ""),
            doi=doi,
            citations=0,
            abstract=fields.get("abstract") or "",
            url=url,
            sources=[source],
        ))
    return out


def import_text(text, fmt, source="ieee_import"):
    fmt = (fmt or "").strip().lower().lstrip(".")
    if fmt == "csv":
        return parse_csv(text, source=source)
    if fmt in ("bib", "bibtex"):
        return parse_bibtex(text, source=source)
    raise ValueError(f"unsupported import format {fmt!r}; use 'csv' or 'bib'")


def import_file(path, source="ieee_import"):
    path = os.path.expanduser(path)
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    return import_text(text, ext, source=source)
