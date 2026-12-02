import asyncio
import json
from typing import Any, cast

import pytest
from yarl import URL

from spa_crawler import url_discovery


class _EvalPage:
    def __init__(self, result: object = None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc

    async def evaluate(self, _script: str) -> object:
        if self._exc:
            raise self._exc
        return self._result


class _Ctx:
    def __init__(self, page: _EvalPage) -> None:
        self.page = page


def test_looks_like_api_path() -> None:
    assert url_discovery.looks_like_api_path("/api", ["/api"])
    assert url_discovery.looks_like_api_path("/api/v1", ["/api"])
    assert not url_discovery.looks_like_api_path("/api-v1", ["/api"])


def test_has_known_extension() -> None:
    assert url_discovery._has_known_extension("/a.js")
    assert url_discovery._has_known_extension("/a.css")
    assert not url_discovery._has_known_extension("/a.unknownext")
    assert not url_discovery._has_known_extension("/a")


def test_normalize_candidate_url_valid_and_canonicalized() -> None:
    base = URL("https://example.com")
    trim_chars = " \t\r\n'\"`"
    assert (
        url_discovery._normalize_candidate_url(" /docs/ ", base, ["/api"], 2048, trim_chars)
        == "https://example.com/docs/"
    )
    assert (
        url_discovery._normalize_candidate_url(
            "https://example.com/docs/#x", base, ["/api"], 2048, trim_chars
        )
        == "https://example.com/docs/"
    )


def test_normalize_candidate_url_rejects_bad_inputs() -> None:
    base = URL("https://example.com")
    trim_chars = " \t\r\n'\"`"
    too_long = "x" * 2050
    candidates = [
        "",
        "   ",
        "#section",
        "mailto:a@b.com",
        "javascript:void(0)",
        "ftp://example.com/a",
        "http://[",
        too_long,
        "https://other.example.com/x",
        "https://example.com/api",
        "https://example.com/_next/chunk.js",
        "https://example.com/static/logo.png",
    ]
    for candidate in candidates:
        assert (
            url_discovery._normalize_candidate_url(candidate, base, ["/api"], 2048, trim_chars)
            is None
        )


def test_filter_and_normalize_many_sorts_and_dedups() -> None:
    base = URL("https://example.com")
    trim_chars = " \t\r\n'\"`"
    raw = ["/b", "/a/", "/a/", 123, None, "https://other.example.com/x"]
    assert url_discovery._filter_and_normalize_many(raw, base, ["/api"], 2048, trim_chars) == [
        "https://example.com/a/",
        "https://example.com/b",
    ]


def test_extract_urls_from_json_bytes() -> None:
    payload = {
        "a": "/one",
        "nested": [{"url": "/two/"}, {"href": "guide"}, {"bad": "mailto:x@y.com"}, {"n": 1}, None],
        "article": {"href": "release notes", "url": "guides/new features"},
        "title": "Plain text title",
        "relative": "guide/install",
        "parent": "../tutorial",
        "also": "https://example.com/three#frag",
    }
    data = json.dumps(payload).encode("utf-8")
    trim_chars = " \t\r\n'\"`"
    out = url_discovery.extract_urls_from_json_bytes(
        data, URL("https://example.com"), ["/api"], 2048, trim_chars
    )
    assert out == [
        "https://example.com/guide",
        "https://example.com/guide/install",
        "https://example.com/guides/new%20features",
        "https://example.com/one",
        "https://example.com/release%20notes",
        "https://example.com/three",
        "https://example.com/tutorial",
        "https://example.com/two/",
    ]


def test_extract_urls_from_json_bytes_invalid_json() -> None:
    trim_chars = " \t\r\n'\"`"
    assert (
        url_discovery.extract_urls_from_json_bytes(
            b"{not-json", URL("https://example.com"), ["/"], 2048, trim_chars
        )
        == []
    )
    assert (
        url_discovery.extract_urls_from_json_bytes(
            b"", URL("https://example.com"), ["/"], 2048, trim_chars
        )
        == []
    )


def test_extract_page_urls_via_js_success() -> None:
    ctx = _Ctx(_EvalPage(result=[["https://example.com/a?q=tail`"], ["/a", "/b/", "/a"]]))
    trim_chars = " \t\r\n'\"`"
    out = asyncio.run(
        url_discovery.extract_page_urls_via_js(
            cast(Any, ctx), URL("https://example.com"), ["/api"], 2048, trim_chars
        )
    )
    assert out == [
        "https://example.com/a",
        "https://example.com/a?q=tail`",
        "https://example.com/b/",
    ]


def test_extract_page_urls_via_js_failure() -> None:
    ctx = _Ctx(_EvalPage(exc=RuntimeError("boom")))
    trim_chars = " \t\r\n'\"`"
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(
            url_discovery.extract_page_urls_via_js(
                cast(Any, ctx), URL("https://example.com"), ["/api"], 2048, trim_chars
            )
        )
