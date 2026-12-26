"""WSJ headlines — three transports.

* `via="homepage"` (default): fetches https://www.wsj.com/ without cookies and
  extracts the embedded Next.js homepage data. This is the sustainable
  morning/front-page headline path.
* `via="graphql"`: hits shared-data.dowjones.io/gateway/graphql with a
  persisted `summaryCollectionContent` query for named collections such as
  most-popular. The persisted-query hash rotates with WSJ deploys, so it is
  resolved from Calibre's wsj.recipe (24h cache) with a pinned fallback.
  Cookie required since mid-2026, so this is no longer the default headline
  source.
* `via="html"` (legacy): scrapes the print-edition HTML at
  /print-edition/{YYYYMMDD}/frontpage. Body-rich but subject to Datadome
  bot protection and the 24h cookie cycle.

All transports normalize to the same article schema so downstream code
(data_as_podcasts, agents) doesn't care which path produced the data.
"""
from __future__ import annotations
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from ._next_data import extract_next_data, page_props
from .audio import resolve_audio_for_id
from .cache import Cache, TTL_HEADLINES
from .client import NotFoundError, SessionExpiredError, UpstreamError, WSJClient

# --- HTML (print-edition) ------------------------------------------------

SECTION_KEYS = (
    ("front", "articles"),
    ("business", "articlesBusiness"),
    ("world", "articlesWorld"),
    ("popular", "mostPopularData"),
)

# --- GraphQL (Apollo persisted-query gateway) ----------------------------

# WSJ rotates the persisted-query hash for summaryCollectionContent with app
# deploys (it worked on 2026-10-07 and was gone by 2026-12-26). Calibre's
# wsj.recipe tracks the current value, so fetch it instead of maintaining our
# own; PINNED_SUMMARY_COLLECTION_HASH is the fallback for when GitHub is
# unreachable. The pinned hash speaks the legacy variables shape
# (articleLimitPerCollection); the calibre hash takes {"id": ...} and the
# limit is applied client-side.
CALIBRE_RECIPE_URL = (
    "https://raw.githubusercontent.com/kovidgoyal/calibre/master/recipes/wsj.recipe"
)
TTL_CALIBRE_HASH = 24 * 3600

PINNED_SUMMARY_COLLECTION_HASH = (
    "47247cb3777898df3cf6c9b917e200fecc2f16274ef75225a9d9338e190ff4cc"
)
# Collection IDs observed in the WSJ web bundle. Friendly aliases mapped
# to the canonical IDs the GraphQL gateway expects.
COLLECTION_ALIASES = {
    "most-popular": "MOST-POP-WSJ-NO-OPN_1",
    "most-popular-opinion": "MOST-POP-WSJOPINION_1",
    "breaking": "BreakingNews_1",
}
DEFAULT_COLLECTION = "MOST-POP-WSJ-NO-OPN_1"

# The gateway rejects summaryCollectionContent requests whose
# articleLimitPerCollection exceeds this with a bare 403 (observed threshold:
# <=10 pass, >=15 blocked, ~2026-10-07). The base client maps any 401/403 to
# SessionExpiredError, so a scrape-wall looks exactly like a dead cookie. When
# a blocked limit 403s, we retry once at the ceiling instead of blaming the
# session; a 403 AT the ceiling is then treated as genuine expiry.
GRAPHQL_LIMIT_CEILING = 10


def get_headlines(
    *,
    via: str = "homepage",
    edition_date: Optional[str] = None,
    section: Optional[str] = None,
    collection: Optional[str] = None,
    limit: int = 50,
    audio_only: bool = False,
    client: Optional[WSJClient] = None,
    cache: Optional[Cache] = None,
    no_cache: bool = False,
    max_days_back: int = 7,
) -> dict:
    """Top-level headlines dispatcher.

    Args:
      via: "homepage" (default, no auth), "graphql", or "html".
      edition_date: HTML mode only. YYYYMMDD.
      section: HTML mode only. Filter to one section.
      collection: GraphQL mode only. Friendly name or raw collection ID.
      audio_only: GraphQL mode only. Drop items whose read-to-me returns nothing.
      limit: max articles to return.
    """
    if via == "homepage":
        if collection:
            raise ValueError("collection is only supported with via='graphql'")
        if edition_date:
            raise ValueError("edition_date is only supported with via='html'")
        if section:
            raise ValueError("section is only supported with via='html'")
        if audio_only:
            raise ValueError("audio_only is only supported with via='graphql'")
        return _get_headlines_via_homepage(
            limit=limit,
            client=client,
            cache=cache,
            no_cache=no_cache,
        )
    if via == "graphql":
        return _get_headlines_via_graphql(
            collection=collection,
            limit=limit,
            audio_only=audio_only,
            client=client,
            cache=cache,
            no_cache=no_cache,
        )
    if via == "html":
        if collection:
            raise ValueError("collection is only supported with via='graphql'")
        if audio_only:
            raise ValueError("audio_only is only supported with via='graphql'")
        return _get_headlines_via_html(
            edition_date=edition_date,
            section=section,
            limit=limit,
            client=client,
            cache=cache,
            no_cache=no_cache,
            max_days_back=max_days_back,
        )
    raise ValueError(f"unknown via={via!r}; expected 'homepage', 'graphql', or 'html'")


# ─── Homepage path ───────────────────────────────────────────────────────

HOMEPAGE_KEYS = (
    ("front", "leadCollections"),
    ("features", "featureCollections"),
    ("more", "miscellaneousCollections"),
    ("popular", "mostPopularData"),
)


def _get_headlines_via_homepage(
    *,
    limit: int,
    client: Optional[WSJClient],
    cache: Optional[Cache],
    no_cache: bool,
) -> dict:
    client = client or WSJClient()
    cache = cache or Cache()
    url = f"{WSJClient.BASE}/"
    payload = None if no_cache else cache.get_json("GET", url, TTL_HEADLINES)
    if payload is None:
        html = client.get_public_html(url, space=False)
        payload = extract_next_data(html, url=url)
        if not no_cache:
            cache.set_json("GET", url, payload)

    out = _homepage_articles(payload, limit=limit)

    return {
        "schema_version": 1,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "via": "homepage",
        "collection_id": None,
        "edition_date": None,
        "articles": out,
    }


def _homepage_articles(payload: dict, *, limit: int) -> list[dict]:
    pp = page_props(payload)
    out: list[dict] = []
    seen: set[str] = set()
    for section_id, pp_key in HOMEPAGE_KEYS:
        for item in _walk_dicts(pp.get(pp_key)):
            article = _normalize_homepage_item(item, section_id)
            if not article:
                continue
            dedupe_key = article["url"].split("?", 1)[0]
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            out.append(article)
            if limit > 0 and len(out) >= limit:
                return out
    return out


def _normalize_homepage_item(item: dict, section_id: str) -> Optional[dict]:
    url = item.get("articleUrl") or item.get("url")
    headline = item.get("headline") or item.get("title")
    if not url or not headline:
        return None
    if not (
        item.get("articleUrl")
        or item.get("seoId")
        or item.get("id")
        or item.get("summary")
    ):
        return None
    article_id = item.get("id")
    return {
        "url": url,
        "article_id": article_id if isinstance(article_id, str) else None,
        "headline": headline,
        "summary": item.get("summary") or item.get("flashline"),
        "section": section_id,
        "flashline": item.get("flashline"),
        "published": item.get("timestamp") or item.get("publishedDateTimeUtc"),
        "image_url": item.get("imageUrl"),
        "image_alt": item.get("imageAlt"),
        "byline": _homepage_byline(item),
        "breaking_news": bool(item.get("isBreaking") or item.get("breakingNews")),
    }


def _homepage_byline(item: dict) -> Optional[str]:
    byline = item.get("authorByline")
    if isinstance(byline, list):
        text = "".join(part.get("text", "") for part in byline if isinstance(part, dict))
        text = " ".join(text.split())
        if text:
            return text
    authors = item.get("authors")
    if isinstance(authors, list):
        names = [
            author.get("name")
            for author in authors
            if isinstance(author, dict) and author.get("name")
        ]
        if names:
            return ", ".join(names)
    return None


def _flashline_text(flat: dict, mobile: dict) -> Optional[str]:
    """Normalize flashline to a plain string.

    flattenedSummary serves a bare string, mobileSummary a {'text': ...} node.
    A node without text (styling-only) yields None rather than the dict.
    """
    for node in (flat.get("flashline"), mobile.get("flashline")):
        if isinstance(node, dict):
            text = node.get("text")
            if text:
                return str(text)
        elif node:
            return str(node)
    return None


def _walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


# ─── GraphQL path ────────────────────────────────────────────────────────


def _fetch_calibre_hash(client: WSJClient) -> Optional[str]:
    """Extract the current summaryCollectionContent persisted-query hash from
    Calibre's wsj.recipe (its maintainers re-capture it whenever WSJ rotates).
    Returns None when the recipe is unreachable or no SectionQuery hash."""
    try:
        text = client.get_public_html(CALIBRE_RECIPE_URL, space=False)
    except Exception:
        return None
    m = re.search(
        r'SectionQuery.*?sha256Hash\\?":\\?"([0-9a-f]{64})',
        text, re.S,
    )
    return m.group(1) if m else None


def _resolve_summary_collection_hash(
    client: WSJClient, cache: Cache, no_cache: bool,
) -> tuple[str, str]:
    """Returns (hash, source). Source is 'calibre' (freshly fetched),
    'calibre-cached' (may be stale if WSJ rotated since caching), or 'pinned'
    (offline fallback when Calibre is unreachable)."""
    cached = None if no_cache else cache.get_json("GET", CALIBRE_RECIPE_URL, TTL_CALIBRE_HASH)
    if isinstance(cached, dict) and cached.get("sha256Hash"):
        return cached["sha256Hash"], "calibre-cached"
    fetched = _fetch_calibre_hash(client)
    if fetched:
        if not no_cache:
            cache.set_json("GET", CALIBRE_RECIPE_URL, {"sha256Hash": fetched})
        return fetched, "calibre"
    return PINNED_SUMMARY_COLLECTION_HASH, "pinned"


def _get_headlines_via_graphql(
    *,
    collection: Optional[str],
    limit: int,
    audio_only: bool,
    client: Optional[WSJClient],
    cache: Optional[Cache],
    no_cache: bool,
) -> dict:
    client = client or WSJClient()
    cache = cache or Cache()
    collection_id = (
        COLLECTION_ALIASES.get(collection, collection)
        if collection else DEFAULT_COLLECTION
    )

    sha, source = _resolve_summary_collection_hash(client, cache, no_cache)
    if source == "pinned":
        variables = {
            "articleLimitPerCollection": max(limit, 1) if limit > 0 else 40,
            "flattenCollections": True,
            "summaryCollectionContentId": collection_id,
        }
    else:
        # The calibre-registered query takes the collection id and returns the
        # whole collection; the requested limit is applied client-side below.
        variables = {"id": collection_id}

    # One stable cache token for both Calibre sources ('calibre' and
    # 'calibre-cached' resolve the same recipe); 'pinned' uses different
    # variables, so it must keep its own key.
    src_token = "calibre" if source != "pinned" else "pinned"
    cache_url = (
        f"{WSJClient.GRAPHQL_BASE}?op=summaryCollectionContent&col={collection_id}"
        f"&src={src_token}&n={variables.get('articleLimitPerCollection', 'all')}"
    )
    payload = None if no_cache else cache.get_json("GET", cache_url, TTL_HEADLINES)
    degraded_from = None
    if payload is None:
        try:
            payload = client.graphql_get(sha, variables, space=False)
        except SessionExpiredError:
            requested = variables.get("articleLimitPerCollection")
            if requested is None or requested <= GRAPHQL_LIMIT_CEILING:
                raise  # at a safe limit — the session really is the problem
            # Scrape-wall false positive: the 403 tracked with our oversized
            # limit, not the cookie. Retry once at the ceiling.
            degraded_from = requested
            variables["articleLimitPerCollection"] = GRAPHQL_LIMIT_CEILING
            cache_url = (
                f"{WSJClient.GRAPHQL_BASE}?op=summaryCollectionContent"
                f"&col={collection_id}&src={src_token}&n={GRAPHQL_LIMIT_CEILING}"
            )
            payload = client.graphql_get(sha, variables, space=False)
        except UpstreamError as exc:
            if "PersistedQueryNotFound" not in str(exc) or source != "calibre-cached":
                raise
            # The cached calibre hash went stale — WSJ rotated it again.
            # Re-fetch the recipe once, bypassing the 24h cache.
            fresh = _fetch_calibre_hash(client)
            if not fresh:
                raise
            sha, source = fresh, "calibre"
            variables = {"id": collection_id}
            cache_url = (
                f"{WSJClient.GRAPHQL_BASE}?op=summaryCollectionContent&col={collection_id}"
                f"&src={source}&n=all"
            )
            payload = client.graphql_get(sha, variables, space=False)
            if not no_cache:
                cache.set_json("GET", CALIBRE_RECIPE_URL, {"sha256Hash": fresh})
        if not no_cache:
            cache.set_json("GET", cache_url, payload)

    items = (
        ((payload.get("data") or {}).get("summaryCollectionContent") or {})
        .get("collectionItems") or []
    )

    out: list[dict] = []
    for it in items:
        if limit > 0 and len(out) >= limit:
            break
        normalized = _normalize_graphql_item(it)
        if not normalized:
            continue
        # Resolve audio per article. Tolerate per-item failures.
        try:
            audio = resolve_audio_for_id(
                normalized["article_id"],
                client=client, cache=cache, no_cache=no_cache,
                article_url=normalized["url"],
            )
        except Exception:
            audio = {"available": False, "remote_url": None,
                     "duration": None, "audio_uuid": None, "byline": None}
        if audio_only and not audio["available"]:
            continue
        normalized.update({
            "audio_available": audio["available"],
            "audio_url": audio["remote_url"],
            "audio_duration": audio["duration"],
            "audio_uuid": audio["audio_uuid"],
            "byline": normalized.get("byline") or audio["byline"],
        })
        out.append(normalized)

    result = {
        "schema_version": 1,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "via": "graphql",
        "collection_id": collection_id,
        "edition_date": None,
        "articles": out,
    }
    if degraded_from is not None:
        result["graphql_note"] = (
            f"gateway blocked articleLimitPerCollection={degraded_from} (403); "
            f"retried at ceiling {GRAPHQL_LIMIT_CEILING}"
        )
    return result


def _normalize_graphql_item(item: dict) -> Optional[dict]:
    article_id = item.get("id")
    content = item.get("content") or {}
    url = content.get("sourceUrl")
    if not article_id or not url:
        return None
    flat = content.get("flattenedSummary") or {}
    mobile = content.get("mobileSummary") or {}
    # The gateway's current persisted query (mirrored from Calibre's recipe)
    # serves headline/flashline in the mobile summary; the older shape used
    # flattenedSummary.
    headline = (flat.get("headline") or {}).get("text") or (
        mobile.get("headline") or {}
    ).get("text")
    desc = (((mobile.get("description") or {}).get("content")) or {}).get("text")
    if not desc:
        descs = flat.get("descriptions") or []
        if descs:
            nested = (
                (descs[0].get("textAndDecorations") or {}).get("nested") or []
            )
            if nested:
                desc = nested[0].get("text")
    image_url = None
    images = flat.get("image") or mobile.get("image") or []
    if images:
        src = images[0].get("src") or {}
        if src.get("baseUrl") and src.get("path"):
            image_url = (
                src["baseUrl"].rstrip("/") + "/" + src["path"].lstrip("/")
            )
    byline_obj = content.get("articleByline") or {}
    byline = (byline_obj.get("flattened") or {}).get("text")
    return {
        "url": url,
        "article_id": article_id,
        "headline": headline,
        "summary": desc,
        "section": content.get("sectionName"),
        "flashline": _flashline_text(flat, mobile),
        "published": content.get("publishedDateTimeUtc"),
        "image_url": image_url,
        "byline": byline,
        "breaking_news": bool(content.get("breakingNews")),
    }


# ─── HTML print-edition path (legacy fallback) ───────────────────────────


def _get_headlines_via_html(
    *,
    edition_date: Optional[str],
    section: Optional[str],
    limit: int,
    client: Optional[WSJClient],
    cache: Optional[Cache],
    no_cache: bool,
    max_days_back: int,
) -> dict:
    client = client or WSJClient()
    cache = cache or Cache()

    if edition_date:
        payload, found_date = _fetch_edition(
            client, cache, edition_date, no_cache=no_cache,
        )
    else:
        payload, found_date = _fetch_latest(
            client, cache, max_days_back, no_cache=no_cache,
        )

    pp = page_props(payload)
    out: list[dict] = []
    for section_id, pp_key in SECTION_KEYS:
        if section and section != section_id:
            continue
        items = pp.get(pp_key) or []
        for it in items:
            url = it.get("articleUrl") or it.get("url")
            if not url:
                continue
            out.append({
                "url": url,
                "article_id": None,
                "headline": it.get("headline") or it.get("title"),
                "summary": it.get("summary") or it.get("flashline"),
                "section": section_id,
                "flashline": it.get("flashline"),
                "image_url": it.get("imageUrl"),
                "image_alt": it.get("imageAlt"),
            })
            if limit > 0 and len(out) >= limit:
                break
        if limit > 0 and len(out) >= limit:
            break

    return {
        "schema_version": 1,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "via": "html",
        "collection_id": None,
        "edition_date": found_date,
        "articles": out,
    }


def _print_edition_url(yyyymmdd: str) -> str:
    return f"{WSJClient.BASE}/print-edition/{yyyymmdd}/frontpage"


def _fetch_edition(
    client: WSJClient,
    cache: Cache,
    yyyymmdd: str,
    *,
    no_cache: bool,
) -> tuple[dict, str]:
    url = _print_edition_url(yyyymmdd)
    if not no_cache:
        cached = cache.get_json("GET", url, TTL_HEADLINES)
        if cached is not None:
            return cached, yyyymmdd
    html = client.get_html(url)
    payload = extract_next_data(html, url=url)
    cache.set_json("GET", url, payload)
    return payload, yyyymmdd


def _fetch_latest(
    client: WSJClient,
    cache: Cache,
    max_days_back: int,
    *,
    no_cache: bool,
) -> tuple[dict, str]:
    today = date.today()
    last_err: Optional[Exception] = None
    for back in range(max_days_back + 1):
        d = today - timedelta(days=back)
        yyyymmdd = d.strftime("%Y%m%d")
        try:
            payload, found = _fetch_edition(
                client, cache, yyyymmdd, no_cache=no_cache,
            )
        except NotFoundError as e:
            last_err = e
            continue
        if (page_props(payload).get("articles") or []):
            return payload, found
        last_err = NotFoundError(f"print edition for {yyyymmdd} had no articles")
    raise last_err or NotFoundError(
        "no print edition found within the search window",
    )
