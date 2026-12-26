"""Tests for ft search — HTML parsing and cache behavior."""
from pathlib import Path

import pytest

from ft_reader.search import get_search, _parse_results

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def search_html():
    path = FIXTURES / "search_anthropic_china.html"
    if not path.exists():
        pytest.fail("Search HTML fixture not found")
    return path.read_text()


def test_parse_results_finds_uuids(search_html):
    results = _parse_results(search_html)
    assert len(results) >= 5
    for r in results:
        assert r["uuid"]
        assert r["url"].startswith("https://www.ft.com/content/")


def test_parse_results_structure(search_html):
    for r in _parse_results(search_html):
        assert "uuid" in r
        assert "url" in r
        assert "title" in r
        assert "published" in r
        assert "standfirst" in r
        assert "author" in r


def test_parse_results_no_duplicates(search_html):
    results = _parse_results(search_html)
    uuids = [r["uuid"] for r in results]
    assert len(uuids) == len(set(uuids))


def _make_mock_client(html_text):
    from unittest.mock import MagicMock

    client = MagicMock()
    client._build_cookie_header.return_value = "FTSession_s=fake"
    client.user_agent = "Mozilla/5.0"
    response = MagicMock()
    response.text = html_text
    # Force the HTML-scrape fallback: newssearch JSON raises, scrape parses html_text.
    response.json.side_effect = ValueError("no json in tests")
    client._request.return_value = response
    return client


def _make_newssearch_client(items):
    """Client whose newssearch call returns a successful JSON payload."""
    from unittest.mock import MagicMock

    client = MagicMock()
    client._build_cookie_header.return_value = "FTSession_s=fake"
    client.user_agent = "Mozilla/5.0"
    response = MagicMock()
    response.json.return_value = {"results": items}
    client._request.return_value = response
    return client


def test_get_search_returns_structured_payload(tmp_path, search_html):
    from ft_reader.cache import Cache

    client = _make_mock_client(search_html)
    cache = Cache(tmp_path / "cache")

    out = get_search("Anthropic China loopholes", limit=5, client=client, cache=cache)

    assert out["schema_version"] == 1
    assert out["query"] == "Anthropic China loopholes"
    assert "results" in out
    for result in out["results"]:
        assert "uuid" in result
    assert len(out["results"]) <= 5


def test_get_search_cache_hit(tmp_path, search_html):
    from ft_reader.cache import Cache

    client = _make_mock_client(search_html)
    cache = Cache(tmp_path / "cache")

    first = get_search("q", client=client, cache=cache)
    # Poison the mock so a second network hit would fail loudly.
    client._request.side_effect = RuntimeError("network used during cache hit")
    cached_payload = get_search("q", client=client, cache=cache)

    assert cached_payload == first


def test_get_search_no_cache_bypasses(tmp_path, search_html):
    from ft_reader.cache import Cache
    from ft_reader.search import _cache_key

    cache = Cache(tmp_path / "cache")
    poisoned = {"schema_version": 1, "query": "poisoned", "results": []}
    cache.set_json("GET", _cache_key("q", None, None, 5), poisoned)

    client = _make_mock_client(search_html)
    second = get_search("q", client=client, cache=cache, no_cache=True)

    assert second != poisoned
    assert second["query"] == "q"
    assert second["results"]
    # --no-cache must not populate the cache: the poisoned entry is untouched.
    assert cache.get_json("GET", _cache_key("q", None, None, 5), 999999) == poisoned


def test_get_search_newssearch_primary_path(tmp_path):
    """The primary authenticated newssearch path: request shape and
    normalized result fields."""
    from ft_reader.cache import Cache

    client = _make_newssearch_client([{
        "uuid": "3e668dfa-b24f-4bfa-8dbb-8dbd30ba8ee6",
        "teaser": {
            "id": "3e668dfa-b24f-4bfa-8dbb-8dbd30ba8ee6",
            "title": "A midwinter solution",
            "url": "https://www.ft.com/content/3e668dfa-b24f-4bfa-8dbb-8dbd30ba8ee6",
            "firstPublishedDate": "2026-12-24T10:00:00Z",
            "standfirst": "How Norway bridges the holidays",
            "byline": [["Signe Johansen"]],
        },
    }])
    cache = Cache(tmp_path / "cache")

    out = get_search("romjul", client=client, cache=cache)

    request = client._request.call_args
    assert "app-api.ft.com/newssearch/romjul" in request.args[0]
    assert "start=0" in request.args[0] and "limit=5" in request.args[0]
    assert request.kwargs["headers"]["Cookie"] == "FTSession_s=fake"
    assert out["schema_version"] == 1
    r = out["results"][0]
    assert r["uuid"] == "3e668dfa-b24f-4bfa-8dbb-8dbd30ba8ee6"
    assert r["url"] == "https://www.ft.com/content/3e668dfa-b24f-4bfa-8dbb-8dbd30ba8ee6"
    assert r["title"] == "A midwinter solution"
    assert r["published"] == "2026-12-24T10:00:00Z"
    assert r["standfirst"] == "How Norway bridges the holidays"
    assert r["author"] == "Signe Johansen"


def test_get_search_limit_applied(tmp_path, search_html):
    from ft_reader.cache import Cache

    client = _make_mock_client(search_html)
    cache = Cache(tmp_path / "cache")

    out = get_search("Anthropic China", limit=3, client=client, cache=cache)

    assert len(out["results"]) <= 3


def test_get_search_cache_key_includes_limit(tmp_path, search_html):
    """A smaller cached limit must not cap later, larger searches."""
    from ft_reader.cache import Cache

    client = _make_mock_client(search_html)
    cache = Cache(tmp_path / "cache")

    small = get_search("Anthropic China", limit=2, client=client, cache=cache)
    large = get_search("Anthropic China", limit=5, client=client, cache=cache)

    assert len(small["results"]) == 2
    assert len(large["results"]) == 5


def test_get_search_date_window_enforced_client_side(tmp_path):
    """newssearch ignores date params, so get_search filters by parsed
    published values (inclusive); undated items are kept."""
    from ft_reader.cache import Cache

    client = _make_newssearch_client([
        {"uuid": "a" * 8, "teaser": {"title": "November",
                                     "firstPublishedDate": "2026-11-30T00:00:00Z"}},
        {"uuid": "b" * 8, "teaser": {"title": "December",
                                     "firstPublishedDate": "2026-12-15T00:00:00Z"}},
        {"uuid": "c" * 8, "teaser": {"title": "January",
                                     "firstPublishedDate": "2027-01-02T00:00:00Z"}},
        {"uuid": "d" * 8, "teaser": {"title": "Undated"}},
    ])
    cache = Cache(tmp_path / "cache")

    out = get_search("romjul", date_from="20261201", date_to="20261231",
                     client=client, cache=cache)

    titles = [r["title"] for r in out["results"]]
    assert titles == ["December", "Undated"]


def test_get_search_rejects_bad_date_bounds(tmp_path):
    from ft_reader.cache import Cache
    from ft_reader.client import FTError

    cache = Cache(tmp_path / "cache")
    with pytest.raises(FTError):
        get_search("q", date_from="not-a-date", client=_make_newssearch_client([]),
                   cache=cache)
    with pytest.raises(FTError):
        get_search("q", date_to="not-a-date", client=_make_newssearch_client([]),
                   cache=cache)
    with pytest.raises(FTError):
        get_search("q", date_from="20261231", date_to="20261201",
                   client=_make_newssearch_client([]), cache=cache)


def test_live_search(pytestconfig):
    import os

    if not os.environ.get("PRTOC_LIVE_TESTS"):
        pytest.skip("Set PRTOC_LIVE_TESTS=1 to run live tests")

    from ft_reader.search import get_search as gs

    out = gs("Anthropic China loopholes", limit=5, no_cache=True)

    assert out["schema_version"] == 1
    assert len(out["results"]) >= 1
    for r in out["results"]:
        assert r["uuid"]
        assert "ft.com/content/" in r["url"]