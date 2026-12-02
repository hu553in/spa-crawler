import asyncio
from collections import Counter
from pathlib import Path

from yarl import URL

from spa_crawler.redirects import (
    RedirectCollector,
    _normalize_redirect_url,
    _relative_redirect_target,
    _render_redirect_html,
)


class _StatusResponse:
    def __init__(self, status: object, location: str | None) -> None:
        self.status = status
        self.headers = {"location": location} if location else {}


class _NavRequest:
    def __init__(
        self,
        url: str,
        *,
        status: object | None,
        redirected_from: _NavRequest | None = None,
        location: str | None = None,
    ) -> None:
        self.url = url
        self.redirected_from = redirected_from
        self._status = status
        self._location = location

    async def response(self) -> _StatusResponse | None:
        if self._status is None:
            return None
        return _StatusResponse(self._status, self._location)


class _NavResponse:
    def __init__(self, request: _NavRequest) -> None:
        self.request = request


def test_normalize_redirect_url_filters() -> None:
    base = URL("https://example.com")
    api_prefixes = ["/api"]

    assert (
        _normalize_redirect_url("https://example.com/problems/#frag", base, api_prefixes)
        == "https://example.com/problems/#frag"
    )
    assert (
        _normalize_redirect_url("https://example.com/", base, api_prefixes)
        == "https://example.com/"
    )
    assert _normalize_redirect_url("https://cdn.example.com/a", base, api_prefixes) is None
    assert _normalize_redirect_url("https://example.com/api/v1", base, api_prefixes) is None
    assert _normalize_redirect_url("mailto:test@example.com", base, api_prefixes) is None
    assert _normalize_redirect_url("not-a-url", base, api_prefixes) is None
    assert _normalize_redirect_url("http://[::1", base, api_prefixes) is None


def test_private_helpers_edge_cases() -> None:
    assert _relative_redirect_target("foo?x=1") == "/foo?x=1"
    html = _render_redirect_html("/a?x=1&y=2")
    assert 'window.location.replace("/a?x=1&y=2")' in html
    assert "url=/a?x=1&amp;y=2" in html
    assert RedirectCollector._confidence(Counter(), "x") == 0.0


def test_write_server_redirect_rules_from_http_observations(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        ["/api"],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
    )

    source = _NavRequest(
        "https://example.com/", status=302, location="/problems/?from=home#section"
    )
    target = _NavRequest(
        "https://example.com/problems/?from=home", status=200, redirected_from=source
    )
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(target)))
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(target)))

    caddy_path = collector.write_server_redirect_rules(tmp_path)
    caddy = caddy_path.read_text(encoding="utf-8")

    assert caddy_path == tmp_path / "redirects.caddy"
    assert '{uri} == "/"' in caddy
    assert '"/problems/?from=home#section" 302' in caddy
    assert "rules_written: 1" in caddy


def test_write_server_redirect_rules_prefers_http_in_tie(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        ["/api"],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
    )

    source = _NavRequest("https://example.com/", status=301)
    target = _NavRequest("https://example.com/http", status=200, redirected_from=source)
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(target)))
    collector.observe_client_redirect("https://example.com/", "https://example.com/client")

    caddy_path = collector.write_server_redirect_rules(tmp_path, max_confidence_for_not_export=0.0)
    caddy = caddy_path.read_text(encoding="utf-8")

    assert '"/http" 301' in caddy
    assert "/client" not in caddy


def test_write_server_redirect_rules_match_source_query_exactly(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        ["/api"],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
    )

    source = _NavRequest(
        "https://example.com/search%7e?q={1}`", status=301, location="/problems%7e?#"
    )
    target = _NavRequest("https://example.com/problems%7e?", status=200, redirected_from=source)
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(target)))
    caddy_path = collector.write_server_redirect_rules(tmp_path, max_confidence_for_not_export=0.0)
    caddy = caddy_path.read_text(encoding="utf-8")

    assert r'{uri} == "/search%7e?q=\u007b1\u007d\u0060"' in caddy
    assert '"/problems%7e?#" 301' in caddy


def test_write_server_redirect_rule_keeps_literal_brackets(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        [],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
    )
    source = _NavRequest("https://example.com/list[old]", status=301, location="/list[new]")
    target = _NavRequest("https://example.com/list[new]", status=200, redirected_from=source)
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(target)))
    caddy = collector.write_server_redirect_rules(tmp_path).read_text()

    assert '{uri} == "/list[old]"' in caddy
    assert '"/list[new]" 301' in caddy


def test_observe_http_redirects_ignores_invalid_shapes(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        ["/api"],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
    )

    class _NoRequestResponse:
        request = None

    # response.request is missing.
    asyncio.run(collector.observe_http_redirects_from_response(_NoRequestResponse()))

    # Chain length is 1.
    asyncio.run(
        collector.observe_http_redirects_from_response(
            _NavResponse(_NavRequest("https://example.com", status=200))
        )
    )

    # Source and target normalize to the same URL.
    src_same = _NavRequest("https://example.com/", status=302)
    dst_same = _NavRequest("https://example.com", status=200, redirected_from=src_same)
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(dst_same)))

    # Source response is missing.
    src_no_resp = _NavRequest("https://example.com/start", status=None)
    dst_no_resp = _NavRequest("https://example.com/end", status=200, redirected_from=src_no_resp)
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(dst_no_resp)))

    # Source status is not in 3xx range.
    src_bad_status = _NavRequest("https://example.com/a", status=200)
    dst_bad_status = _NavRequest(
        "https://example.com/b", status=200, redirected_from=src_bad_status
    )
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(dst_bad_status)))

    # Source status type is invalid.
    src_weird_status = _NavRequest("https://example.com/c", status="302")
    dst_weird_status = _NavRequest(
        "https://example.com/d", status=200, redirected_from=src_weird_status
    )
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(dst_weird_status)))

    caddy_path = collector.write_server_redirect_rules(tmp_path, max_confidence_for_not_export=0.0)
    caddy = caddy_path.read_text(encoding="utf-8")
    assert "rules_written: 0" in caddy


def test_export_skips_low_confidence_candidates(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        ["/api"],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
    )
    # Same source/target must be ignored.
    collector.observe_client_redirect("https://example.com/", "https://example.com")
    collector.observe_client_redirect("https://example.com/", "https://example.com/a")
    collector.observe_client_redirect("https://example.com/", "https://example.com/b")

    caddy_path = collector.write_server_redirect_rules(tmp_path)
    caddy = caddy_path.read_text(encoding="utf-8")
    assert "rules_written: 0" in caddy


def test_write_html_redirect_pages(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        ["/api"],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
    )

    collector.observe_client_redirect("https://example.com/", "https://example.com/problems")
    collector.observe_client_redirect(
        "https://example.com/search?q=1", "https://example.com/problems"
    )

    existing = tmp_path / "pages" / "about" / "index.html"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text("existing", encoding="utf-8")
    collector.observe_client_redirect("https://example.com/about", "https://example.com/problems")
    collector.observe_client_redirect(
        "https://example.com/unsafe?a//b", "https://example.com/problems"
    )

    stats = collector.write_html_redirect_pages(tmp_path, max_confidence_for_not_export=0.0)
    assert stats == {"created": 2, "skipped_existing": 1, "skipped_unsafe_query": 1}

    root_html = (tmp_path / "pages" / "index.html").read_text(encoding="utf-8")
    query_html = (tmp_path / "pages_q/search/#/q=1/index#.html").read_text(encoding="utf-8")
    assert 'window.location.replace("/problems")' in root_html
    assert 'meta http-equiv="refresh" content="0; url=/problems"' in root_html
    assert 'window.location.replace("/problems")' in query_html
    assert existing.read_text(encoding="utf-8") == "existing"


def test_client_redirect_uses_configured_default_status(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        ["/api"],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=307,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
    )
    collector.observe_client_redirect("https://example.com/from", "https://example.com/to")

    caddy = collector.write_server_redirect_rules(
        tmp_path, max_confidence_for_not_export=0.0
    ).read_text(encoding="utf-8")
    assert '{uri} == "/from"' in caddy
    assert '"/to" 307' in caddy


def test_http_chain_respects_configured_min_length(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        ["/api"],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=3,
    )
    source = _NavRequest("https://example.com/start", status=302)
    target = _NavRequest("https://example.com/end", status=200, redirected_from=source)
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(target)))

    caddy = collector.write_server_redirect_rules(
        tmp_path, max_confidence_for_not_export=0.0
    ).read_text(encoding="utf-8")
    assert "rules_written: 0" in caddy


def test_http_redirect_reaches_included_page_after_client_navigation(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        [],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
        allows_url=lambda url: url.startswith("https://example.com/app"),
    )
    source = _NavRequest("https://example.com/app", status=307, location="/landing")
    target = _NavRequest("https://example.com/landing", status=200, redirected_from=source)
    asyncio.run(
        collector.observe_http_redirects_from_response(
            _NavResponse(target), final_url="https://example.com/app/home"
        )
    )

    caddy = collector.write_server_redirect_rules(tmp_path).read_text()
    assert '{uri} == "/app"' in caddy and '"/app/home" 307' in caddy
    assert "/landing" not in caddy


def test_collapsed_http_redirect_inherits_the_exact_fragment(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        [],
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
        allows_url=lambda url: url.startswith("https://example.com/docs"),
    )
    first = _NavRequest("https://example.com/docs/old", status=301, location="/hop#/topic%2Fdetail")
    hop = _NavRequest(
        "https://example.com/hop", status=302, location="/docs/new", redirected_from=first
    )
    target = _NavRequest("https://example.com/docs/new", status=200, redirected_from=hop)
    asyncio.run(collector.observe_http_redirects_from_response(_NavResponse(target)))
    caddy = collector.write_server_redirect_rules(tmp_path).read_text()

    assert '{uri} == "/docs/old"' in caddy and '"/docs/new#/topic%2Fdetail" 301' in caddy


def test_write_html_redirect_pages_respects_configured_max_query_len(tmp_path: Path) -> None:
    collector = RedirectCollector(
        URL("https://example.com"),
        ["/api"],
        max_query_len_for_fs_mapping=3,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
    )
    collector.observe_client_redirect("https://example.com/search?abcd", "https://example.com/to")

    stats = collector.write_html_redirect_pages(tmp_path, max_confidence_for_not_export=0.0)
    assert stats == {"created": 0, "skipped_existing": 0, "skipped_unsafe_query": 1}
