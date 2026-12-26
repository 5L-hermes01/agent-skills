"""ft search — query FT content and return structured results.

Primary path: app-api.ft.com/newssearch/{query} — same host/auth as all
other app-api endpoints, no Cloudflare bot-detection issues.

Fallback path: scrape www.ft.com/search HTML (used if newssearch returns
a non-200 for any reason).

Results are cached 30 days keyed by query, limit, and date window.

The date flags are enforced client-side: the newssearch endpoint ignores
date parameters in every format tried, so get_search filters results by
their parsed `published` value (inclusive) after fetching. Items without a
parseable date are kept rather than silently dropped.
"""
from __future__ import annotations

import html
import re
import urllib.parse
from datetime import date, datetime, timezone
from typing import Optional

from .cache import Cache, TTL_ARTICLE
from .client import FTClient, FTError

NEWSSEARCH_BASE = "https://app-api.ft.com/newssearch"
SEARCH_BASE = "https://www.ft.com/search"

TTL_SEARCH = TTL_ARTICLE  # 30 days

_DATA_ID_RE = re.compile(r'data-id="([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"')
_TEASER_HEADING_RE = re.compile(r'class="o-teaser__heading[^"]*"[^>]*>\s*<a[^>]*>([^<]{3,300})', re.IGNORECASE)
_HEADING_LINK_RE = re.compile(r'data-trackable="heading-link"[^>]*>([^<]{3,300})', re.IGNORECASE)
_DATE_RE = re.compile(r'<time[^>]+datetime="([^"]+)"', re.IGNORECASE)
_STANDFIRST_RE = re.compile(r'class="o-teaser__standfirst[^"]*"[^>]*>\s*(?:<[^>]+>)*([^<]{5,300})', re.IGNORECASE)
_AUTHOR_RE = re.compile(r'class="[^"]*(?:byline|author)[^"]*"[^>]*>(?:<[^>]+>)*([^<]{2,100})', re.IGNORECASE)


def _appapi_headers(client: FTClient) -> dict:
    h = {
        "User-Agent": client.user_agent,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://app.ft.com/",
        "Origin": "https://app.ft.com",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
        "DNT": "1",
        "Sec-GPC": "1",
    }
    cookie = client._build_cookie_header()
    if cookie:
        h["Cookie"] = cookie
    return h


def _newssearch(query: str, *, limit: int, date_from: Optional[str],
                date_to: Optional[str], client: FTClient) -> list[dict]:
    q = urllib.parse.quote(query, safe="")
    params = {"start": "0", "limit": str(limit), "v": "2", "supportsExternal": "true"}
    if date_from:
        params["from"] = date_from
    if date_to:
        params["to"] = date_to
    url = f"{NEWSSEARCH_BASE}/{q}?{urllib.parse.urlencode(params)}"
    r = client._request(url, headers=_appapi_headers(client))
    data = r.json()
    results = []
    for item in data.get("results", []):
        teaser = item.get("teaser") or {}
        uuid = item.get("uuid") or teaser.get("id", "")
        title = teaser.get("title") or item.get("title")
        published = teaser.get("firstPublishedDate") or teaser.get("publishedDate")
        standfirst = teaser.get("standfirst")
        byline_list = teaser.get("byline") or []
        author = byline_list[0][0] if byline_list and byline_list[0] else None
        results.append({
            "uuid": uuid,
            "url": teaser.get("url") or f"https://www.ft.com/content/{uuid}",
            "title": title,
            "published": published,
            "standfirst": standfirst,
            "author": author,
        })
    return results


def _www_headers(client: FTClient) -> dict:
    h = {
        "User-Agent": client.user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": "https://www.ft.com/",
        "DNT": "1",
        "Sec-GPC": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Connection": "keep-alive",
    }
    cookie = client._build_cookie_header()
    if cookie:
        h["Cookie"] = cookie
    return h


def _extract_title(snippet: str) -> Optional[str]:
    for pat in (_TEASER_HEADING_RE, _HEADING_LINK_RE):
        m = pat.search(snippet)
        if m:
            return html.unescape(m.group(1).strip())
    return None


def _extract_date(snippet: str) -> Optional[str]:
    m = _DATE_RE.search(snippet)
    if m:
        return m.group(1)
    return None


def _extract_standfirst(snippet: str) -> Optional[str]:
    m = _STANDFIRST_RE.search(snippet)
    if m:
        return html.unescape(m.group(1).strip())[:300]
    return None


def _extract_author(snippet: str) -> Optional[str]:
    m = _AUTHOR_RE.search(snippet)
    if m:
        return html.unescape(m.group(1).strip())
    return None


def _parse_results(html_text: str, limit: int = 100) -> list[dict]:
    """Extract search result teasers from FT search results HTML."""
    results = []
    seen = set()

    sr_marker = 'class="search-results o-teaser-collection"'
    sr_start = html_text.find(sr_marker)
    search_section = html_text[sr_start:] if sr_start != -1 else html_text

    positions = list(_DATA_ID_RE.finditer(search_section))
    for i, m in enumerate(positions):
        uuid = m.group(1)
        if uuid in seen:
            continue
        seen.add(uuid)
        block_start = m.start()
        block_end = positions[i + 1].start() if i + 1 < len(positions) else block_start + 2000
        snippet = search_section[block_start:block_end]
        results.append({
            "uuid": uuid,
            "url": f"https://www.ft.com/content/{uuid}",
            "title": _extract_title(snippet),
            "published": _extract_date(snippet),
            "standfirst": _extract_standfirst(snippet),
            "author": _extract_author(snippet),
        })
        if len(results) >= limit:
            break

    return results


def _scrape_search(query: str, *, limit: int, date_from: Optional[str],
                   date_to: Optional[str], client: FTClient) -> list[dict]:
    params = {"q": query}
    if date_from:
        params["dateFrom"] = date_from
    if date_to:
        params["dateTo"] = date_to
    url = f"{SEARCH_BASE}?{urllib.parse.urlencode(params)}"
    r = client._request(url, headers=_www_headers(client))
    return _parse_results(r.text, limit=limit)


def _cache_key(query: str, date_from: Optional[str], date_to: Optional[str],
               limit: int) -> str:
    return (f"GET {NEWSSEARCH_BASE}/{urllib.parse.quote(query)}"
            f"&df={date_from or ''}&dt={date_to or ''}&n={limit}")


def _parse_date(value: Optional[str]) -> Optional[date]:
    """Accept YYYYMMDD (the CLI flag format) and ISO timestamps."""
    if not value:
        return None
    v = value.strip()
    if re.fullmatch(r"\d{8}", v):
        try:
            return date(int(v[:4]), int(v[4:6]), int(v[6:8]))
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _in_window(published: Optional[str], lo: Optional[date],
               hi: Optional[date]) -> bool:
    """Inclusive client-side date filter (newssearch ignores date params).
    Bounds are pre-validated; an item with an unparseable date is kept."""
    if lo is None and hi is None:
        return True
    d = _parse_date(published)
    if d is None:
        return True  # keep undated items rather than silently dropping them
    if lo and d < lo:
        return False
    if hi and d > hi:
        return False
    return True


def get_search(query: str, *, limit: int = 5, date_from: Optional[str] = None,
               date_to: Optional[str] = None, client: Optional[FTClient] = None,
               cache: Optional[Cache] = None, no_cache: bool = False) -> dict:
    """Search ft.com via app-api.ft.com/newssearch (falls back to HTML scrape)."""
    lo = _parse_date(date_from) if date_from else None
    hi = _parse_date(date_to) if date_to else None
    if date_from and lo is None:
        raise FTError(f"invalid --date-from {date_from!r}: expected YYYYMMDD or an ISO date")
    if date_to and hi is None:
        raise FTError(f"invalid --date-to {date_to!r}: expected YYYYMMDD or an ISO date")
    if lo and hi and hi < lo:
        raise FTError(f"--date-to {date_to!r} is before --date-from {date_from!r}")

    cache = cache or Cache()
    cache_key = _cache_key(query, date_from, date_to, limit)

    if not no_cache:
        cached = cache.get_json("GET", cache_key, TTL_SEARCH)
        if cached is not None:
            return cached

    client = client or FTClient()
    try:
        results = _newssearch(query, limit=limit, date_from=date_from,
                              date_to=date_to, client=client)
    except Exception:
        results = _scrape_search(query, limit=limit, date_from=date_from,
                                 date_to=date_to, client=client)

    results = [r for r in results if _in_window(r.get("published"), lo, hi)]
    payload = {
        "schema_version": 1,
        "query": query,
        "results": results[:limit],
    }
    if not no_cache:
        cache.set_json("GET", cache_key, payload)
    return payload