import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from crawlee import ConcurrencySettings, Glob
from yarl import URL

from spa_crawler import crawler as crawler_mod
from spa_crawler.config import CrawlConfig


class _FakeRequest:
    def __init__(self, url: str, label: str | None = None) -> None:
        self.url = url
        self.label = label
        self.loaded_url = None

    @staticmethod
    def from_url(url: str, label: str | None = None, **_kwargs: Any) -> _FakeRequest:
        return _FakeRequest(url, label=label)


class _FakeResponseRequest:
    def __init__(self, url: str) -> None:
        self.url = url
        self.redirected_from: _FakeResponseRequest | None = None
        self.method = "GET"

    def is_navigation_request(self) -> bool:
        return True

    async def response(self):
        return None


class _FakeResponse:
    def __init__(self, url: str) -> None:
        self.request = _FakeResponseRequest(url)
        self.status = 200
        self.headers = {"content-type": "text/html"}


class _FakeElement:
    def __init__(self) -> None:
        self.clicked = 0
        self.typed: list[tuple[str, int]] = []
        self.pressed: list[str] = []

    async def click(self) -> None:
        self.clicked += 1

    async def type(self, text: str, delay: int) -> None:
        self.typed.append((text, delay))

    async def press(self, key: str) -> None:
        self.pressed.append(key)

    @property
    def first(self) -> _FakeElement:
        return self


class _FakePage:
    def __init__(self, url: str) -> None:
        self.url = url
        self.login_el = _FakeElement()
        self.password_el = _FakeElement()
        self.wait_calls: list[int] = []
        self.events: dict[str, Callable[..., None]] = {}
        self.main_frame = object()

    def on(self, event: str, handler: Callable[..., None]) -> None:
        self.events[event] = handler

    async def content(self) -> str:
        return "<main>Document stays visible</main>"

    async def evaluate(self, script: str) -> str:
        assert script == "document.contentType"
        return "text/html"

    def locator(self, selector: str) -> _FakeElement:
        if "login" in selector:
            return self.login_el
        return self.password_el

    async def wait_for_url(self, predicate: Callable[[str], bool], timeout: int) -> None:
        self.wait_calls.append(timeout)
        assert predicate("https://example.com/home")
        assert not predicate("https://other.example.com/home")


class _FakeLog:
    def __init__(self) -> None:
        self.info_msgs: list[str] = []
        self.warning_msgs: list[str] = []

    def info(self, msg: str) -> None:
        self.info_msgs.append(msg)

    def warning(self, msg: str) -> None:
        self.warning_msgs.append(msg)

    def exception(self, msg: str) -> None:
        self.warning_msgs.append(msg)


class _FakeCtx:
    def __init__(self, req: _FakeRequest, page_url: str) -> None:
        self.request = req
        self.page = _FakePage(page_url)
        self.response = _FakeResponse(page_url)
        self.goto_options: dict[str, str] = {}
        self.log = _FakeLog()
        self.added_requests: list[list[str | _FakeRequest]] = []
        self.deferred_cleanup: list[Callable[[], Awaitable[None]]] = []

    async def add_requests(self, reqs: list[str | _FakeRequest], **_kwargs: Any) -> None:
        self.added_requests.append(reqs)

    def register_deferred_cleanup(self, cleanup: Callable[[], Awaitable[None]]) -> None:
        self.deferred_cleanup.append(cleanup)


class _FakeRouter:
    def __init__(self) -> None:
        self.handler: Callable[[_FakeCtx], Awaitable[None]] | None = None

    def default_handler(self, fn: Callable[[_FakeCtx], Awaitable[None]]):
        self.handler = fn
        return fn


class _FakePlaywrightCrawler:
    page_url_by_label: ClassVar[dict[str | None, str]] = {}
    last_instance: _FakePlaywrightCrawler | None = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.router = _FakeRouter()
        self.pre_nav: Callable[[_FakeCtx], Awaitable[None]] | None = None
        self.run_entrypoints: list[str | _FakeRequest] | None = None
        self.contexts: list[_FakeCtx] = []
        _FakePlaywrightCrawler.last_instance = self

    def pre_navigation_hook(self, fn: Callable[[_FakeCtx], Awaitable[None]]) -> None:
        self.pre_nav = fn

    async def run(self, entrypoints: list[str | _FakeRequest]) -> SimpleNamespace:
        self.run_entrypoints = entrypoints
        for ep in entrypoints:
            req = ep if isinstance(ep, _FakeRequest) else _FakeRequest(str(ep), label=None)
            page_url = self.page_url_by_label.get(req.label, req.url)
            ctx = _FakeCtx(req, page_url)
            self.contexts.append(ctx)
            if self.pre_nav:
                await self.pre_nav(ctx)
            if self.router.handler:
                await self.router.handler(ctx)
        return SimpleNamespace(requests_finished=len(self.contexts), requests_failed=0)


class _FakeRedirectCollector:
    last_instance: ClassVar[_FakeRedirectCollector | None] = None

    def __init__(
        self,
        base_url: URL,
        api_path_prefixes: list[str],
        max_query_len_for_fs_mapping: int,  # noqa: ARG002
        default_server_redirect_status: int,  # noqa: ARG002
        max_confidence_for_not_export: float,  # noqa: ARG002
        min_redirect_chain_len: int,  # noqa: ARG002
        *,
        allows_url: Callable[[str], bool],  # noqa: ARG002
    ) -> None:
        self.base_url = base_url
        self.api_path_prefixes = api_path_prefixes
        self.http_calls = 0
        self.client_calls: list[tuple[str, str]] = []
        self.caddy_out_dir: Path | None = None
        self.pages_out_dir: Path | None = None
        _FakeRedirectCollector.last_instance = self

    async def observe_http_redirects_from_response(self, _response: Any, **_kwargs: Any) -> None:
        self.http_calls += 1

    def observe_client_redirect(self, source_url: str, target_url: str) -> None:
        self.client_calls.append((source_url, target_url))

    def write_server_redirect_rules(self, out_dir: Path) -> Path:
        self.caddy_out_dir = out_dir
        return out_dir / "redirects.caddy"

    def write_html_redirect_pages(self, out_dir: Path) -> dict[str, int]:
        self.pages_out_dir = out_dir
        return {"created": 1, "skipped_existing": 0, "skipped_unsafe_query": 0}


def _make_config(**overrides: Any) -> CrawlConfig:
    base = CrawlConfig(
        base_url=URL("https://example.com"),
        login_required=False,
        login_path="/login",
        login="user",
        password="pass",  # noqa: S106 - test fixture
        login_input_selector="input[name='login']",
        password_input_selector="input[name='password']",  # noqa: S106 - CSS selector
        headless=True,
        concurrency_settings=ConcurrencySettings(1, 2, desired_concurrency=1),
        out_dir=Path("out"),
        typing_delay=50,
        include_links=[Glob("https://example.com/**")],
        exclude_links=[re.compile(r".*/api.*")],
        dom_content_loaded_timeout=1,
        network_idle_timeout=1,
        rerender_timeout=1,
        success_login_redirect_timeout=1,
        additional_crawl_entrypoint_urls=["https://example.com/a/"],
        verbose=True,
        quiet=False,
        ignore_http_error_status_codes=[404],
        api_path_prefixes=["/api"],
        route_fetch_timeout=60_000,
        max_query_len_for_fs_mapping=8000,
        default_server_redirect_status=302,
        max_confidence_for_not_export=0.5,
        min_redirect_chain_len=2,
        max_url_len=2048,
        candidate_url_trim_chars=" \t\r\n'\"`",
    )
    return replace(base, **overrides)


def test_crawl_page_flow_and_quiet(monkeypatch) -> None:
    setup_calls: list[tuple[bool, bool]] = []
    close_calls = {"n": 0}
    pre_nav_calls = {"route": 0, "download": 0}

    async def noop(*_a, **_k) -> None:
        return None

    async def fake_extract(*_a: Any, **_k: Any) -> list[str]:
        return [
            "https://example.com/discovered",
            "https://example.com/discovered/private",
            "https://example.com/unlisted",
        ]

    async def fake_close(_ctx: _FakeCtx) -> None:
        close_calls["n"] += 1

    async def fake_route(*_a, **_k) -> None:
        pre_nav_calls["route"] += 1

    def fake_download(*_a, **_k) -> None:
        pre_nav_calls["download"] += 1

    def fake_setup_logging(*, verbose: bool, quiet: bool) -> bool:
        setup_calls.append((verbose, quiet))
        return False

    monkeypatch.setattr(crawler_mod, "PlaywrightCrawler", _FakePlaywrightCrawler)
    monkeypatch.setattr(crawler_mod, "Request", _FakeRequest)
    monkeypatch.setattr(crawler_mod, "ImpitHttpClient", object)
    monkeypatch.setattr(crawler_mod, "SessionPool", lambda *_a, **_k: object())
    monkeypatch.setattr(crawler_mod, "setup_logging", fake_setup_logging)
    monkeypatch.setattr(crawler_mod, "wait_for_stable_page", noop)
    monkeypatch.setattr(crawler_mod, "soft_interaction_pass", noop)
    monkeypatch.setattr(crawler_mod, "save_html", noop)
    monkeypatch.setattr(crawler_mod, "close_page", fake_close)
    monkeypatch.setattr(crawler_mod, "extract_page_urls_via_js", fake_extract)
    monkeypatch.setattr(crawler_mod, "attach_route_mirror", fake_route)
    monkeypatch.setattr(crawler_mod, "maybe_attach_download_hook", fake_download)
    monkeypatch.setattr(crawler_mod, "RedirectCollector", _FakeRedirectCollector)

    cfg = _make_config(
        login_required=False,
        quiet=True,
        include_links=[
            re.compile(r"https://example\.com/discovered"),
            Glob("https://example.com/a/"),
        ],
        exclude_links=[Glob("https://example.com/discovered/private")],
        additional_crawl_entrypoint_urls=["https://example.com/a/", "https://example.com/unlisted"],
    )
    asyncio.run(crawler_mod.crawl(cfg))

    inst = _FakePlaywrightCrawler.last_instance
    redirects = _FakeRedirectCollector.last_instance
    assert inst is not None
    assert redirects is not None
    assert setup_calls == [(True, True)]
    assert inst.run_entrypoints is not None
    assert len(inst.run_entrypoints) == 2  # noqa: PLR2004
    assert close_calls["n"] == 2  # noqa: PLR2004
    assert pre_nav_calls["route"] == 2  # noqa: PLR2004
    assert pre_nav_calls["download"] == 2  # noqa: PLR2004
    assert [
        req.url for req in inst.contexts[0].added_requests[0] if isinstance(req, _FakeRequest)
    ] == ["https://example.com/discovered"]
    assert redirects.http_calls == 2  # noqa: PLR2004
    assert len(redirects.client_calls) == 2  # noqa: PLR2004
    assert redirects.caddy_out_dir == cfg.out_dir
    assert redirects.pages_out_dir == cfg.out_dir


@pytest.mark.parametrize("all_pages_fail", [False, True])
def test_crawl_login_flow(monkeypatch, all_pages_fail: bool) -> None:
    _FakePlaywrightCrawler.page_url_by_label = {"login": "https://example.com/login"}

    async def noop(*_a, **_k) -> None:
        return None

    async def fake_extract(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(crawler_mod, "PlaywrightCrawler", _FakePlaywrightCrawler)
    monkeypatch.setattr(crawler_mod, "Request", _FakeRequest)
    monkeypatch.setattr(crawler_mod, "ImpitHttpClient", object)
    monkeypatch.setattr(crawler_mod, "SessionPool", lambda *_a, **_k: object())
    monkeypatch.setattr(crawler_mod, "wait_for_stable_page", noop)
    monkeypatch.setattr(crawler_mod, "soft_interaction_pass", noop)
    monkeypatch.setattr(crawler_mod, "save_html", noop)
    monkeypatch.setattr(crawler_mod, "close_page", noop)
    monkeypatch.setattr(crawler_mod, "extract_page_urls_via_js", fake_extract)
    monkeypatch.setattr(crawler_mod, "attach_route_mirror", noop)
    monkeypatch.setattr(crawler_mod, "maybe_attach_download_hook", lambda *_a, **_k: None)
    monkeypatch.setattr(crawler_mod, "RedirectCollector", _FakeRedirectCollector)

    cfg = _make_config(login_required=True, quiet=False)
    if all_pages_fail:
        run = _FakePlaywrightCrawler.run

        async def run_with_failed_page(crawler, entrypoints) -> SimpleNamespace:
            stats = await run(crawler, entrypoints)
            stats.requests_failed = 1
            return stats

        monkeypatch.setattr(_FakePlaywrightCrawler, "run", run_with_failed_page)
        with pytest.raises(RuntimeError, match="All crawl requests failed"):
            asyncio.run(crawler_mod.crawl(cfg))
    else:
        asyncio.run(crawler_mod.crawl(cfg))

    inst = _FakePlaywrightCrawler.last_instance
    assert inst is not None
    assert inst.run_entrypoints is not None
    assert len(inst.run_entrypoints) == 1
    ctx = inst.contexts[0]
    assert ctx.page.login_el.clicked == 1
    assert ctx.page.password_el.clicked == 1
    assert ctx.page.wait_calls == [cfg.success_login_redirect_timeout]
    assert ctx.added_requests


@pytest.mark.parametrize(
    ("document_type", "capturable", "skipped_bootstrap", "status"),
    [
        (None, True, False, 200),
        (None, False, False, 200),
        ("text/html", True, False, 418),
        ("application/json", True, False, 200),
        ("application/json", False, False, 200),
        ("application/json", True, True, 200),
    ],
)
def test_crawl_result_matches_the_document_that_loaded(
    monkeypatch,
    tmp_path: Path,
    document_type: str | None,
    capturable: bool,
    skipped_bootstrap: bool,
    status: int,
) -> None:
    url = "https://example.com/result?view={active}|yes"

    async def noop(*_args, **_kwargs) -> None:
        return None

    async def extract(*_args, **_kwargs) -> list[str]:
        return []

    async def body() -> bytes:
        return b'{"active": true}'

    async def run(crawler, entrypoints) -> SimpleNamespace:
        if skipped_bootstrap:
            await crawler.router.handler(_FakeCtx(entrypoints[0], "https://example.com/landing"))
        request = entrypoints[-1] if skipped_bootstrap else entrypoints[0]
        ctx = _FakeCtx(request, url)
        await crawler.pre_nav(ctx)
        response = SimpleNamespace(
            request=SimpleNamespace(is_navigation_request=lambda: True, headers={}, method="GET"),
            status=status,
            url=url,
            headers={"content-type": document_type} if document_type else {},
            frame=ctx.page.main_frame,
            body=body,
        )
        ctx.page.events["response"](response)
        ctx.page.events["response"](SimpleNamespace(**(vars(response) | {"status": 204})))
        await crawler.router.handler(ctx)
        ctx.page.events["close"](ctx.page)
        return SimpleNamespace(requests_finished=1 + int(skipped_bootstrap), requests_failed=0)

    monkeypatch.setattr(crawler_mod, "PlaywrightCrawler", _FakePlaywrightCrawler)
    monkeypatch.setattr(_FakePlaywrightCrawler, "run", run)
    monkeypatch.setattr(crawler_mod, "wait_for_stable_page", noop)
    monkeypatch.setattr(crawler_mod, "soft_interaction_pass", noop)
    monkeypatch.setattr(crawler_mod, "attach_route_mirror", noop)
    monkeypatch.setattr(crawler_mod, "close_page", noop)
    monkeypatch.setattr(crawler_mod, "extract_page_urls_via_js", extract)
    monkeypatch.setattr(crawler_mod, "RedirectCollector", _FakeRedirectCollector)
    cfg = _make_config(
        out_dir=tmp_path,
        max_query_len_for_fs_mapping=8000 if capturable else 8,
        additional_crawl_entrypoint_urls=[url] if skipped_bootstrap else [],
        exclude_links=[re.compile(r"https://example\.com/landing")],
        ignore_http_error_status_codes=[418],
    )
    if not capturable:
        with pytest.raises(RuntimeError, match="All crawl requests failed"):
            asyncio.run(crawler_mod.crawl(cfg))
        assert not list(tmp_path.iterdir())
        return
    asyncio.run(crawler_mod.crawl(cfg))
    if skipped_bootstrap:
        assert not (tmp_path / "pages/landing/index.html").exists()

    if document_type == "application/json":
        saved = tmp_path / "assets_q_typed/result/#/view={active}|yes/body#.json"
        assert saved.read_bytes() == b'{"active": true}'
    else:
        saved = tmp_path / "pages_q/result/#/view={active}|yes/index#.html"
        assert saved.read_text() == "<main>Document stays visible</main>"


@pytest.mark.parametrize(
    ("status", "headers", "blocked"),
    [
        (200, {"content-type": "application/octet-stream"}, False),
        (200, {"content-type": "application/zip"}, False),
        (201, {"content-type": "text/csv", "content-disposition": "attachment"}, False),
        (200, {"content-type": "application/zip"}, True),
    ],
)
def test_crawl_saves_download_and_redirect_when_navigation_aborts(
    monkeypatch, tmp_path: Path, status: int, headers: dict[str, str], blocked: bool
) -> None:
    async def noop(*_args, **_kwargs) -> None:
        return None

    async def run(crawler, entrypoints) -> SimpleNamespace:
        ctx = _FakeCtx(entrypoints[0], "about:blank")
        await crawler.pre_nav(ctx)
        source = _FakeResponseRequest(ctx.request.url)
        target = _FakeResponseRequest("https://example.com/report.csv")
        target.redirected_from = source

        for request, response_status, response_headers in (
            (source, 302, {"location": "/report.csv"}),
            (target, status, headers),
        ):
            ctx.page.events["response"](
                SimpleNamespace(
                    request=request,
                    status=response_status,
                    url=request.url,
                    headers=response_headers,
                    frame=ctx.page.main_frame,
                )
            )

        async def path() -> Path:
            download_path = tmp_path / "download"
            download_path.write_bytes(b"item,price\nTea,5\n")
            return download_path

        ctx.page.events["download"](SimpleNamespace(url=target.url, path=path))
        for cleanup in ctx.deferred_cleanup:
            await cleanup()
        return SimpleNamespace(requests_finished=int(blocked), requests_failed=1)

    monkeypatch.setattr(crawler_mod, "PlaywrightCrawler", _FakePlaywrightCrawler)
    monkeypatch.setattr(_FakePlaywrightCrawler, "run", run)
    monkeypatch.setattr(crawler_mod, "attach_route_mirror", noop)
    config = _make_config(base_url=URL("https://example.com/report"), out_dir=tmp_path)
    if blocked:
        (tmp_path / "assets/report.csv").mkdir(parents=True)
        with pytest.raises(RuntimeError, match="Failed to write snapshots"):
            asyncio.run(crawler_mod.crawl(config))
        return
    asyncio.run(crawler_mod.crawl(config))

    assert (tmp_path / "assets/report.csv").read_bytes() == b"item,price\nTea,5\n"
    rules = (tmp_path / "redirects.caddy").read_text()
    assert '{uri} == "/report"' in rules and '"/report.csv" 302' in rules


def test_crawl_login_flow_when_already_authorized(monkeypatch) -> None:
    _FakePlaywrightCrawler.page_url_by_label = {"login": "https://example.com/home"}

    async def noop(*_a, **_k) -> None:
        return None

    async def fake_extract(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(crawler_mod, "PlaywrightCrawler", _FakePlaywrightCrawler)
    monkeypatch.setattr(crawler_mod, "Request", _FakeRequest)
    monkeypatch.setattr(crawler_mod, "ImpitHttpClient", object)
    monkeypatch.setattr(crawler_mod, "SessionPool", lambda *_a, **_k: object())
    monkeypatch.setattr(crawler_mod, "wait_for_stable_page", noop)
    monkeypatch.setattr(crawler_mod, "soft_interaction_pass", noop)
    monkeypatch.setattr(crawler_mod, "save_html", noop)
    monkeypatch.setattr(crawler_mod, "close_page", noop)
    monkeypatch.setattr(crawler_mod, "extract_page_urls_via_js", fake_extract)
    monkeypatch.setattr(crawler_mod, "attach_route_mirror", noop)
    monkeypatch.setattr(crawler_mod, "maybe_attach_download_hook", lambda *_a, **_k: None)
    monkeypatch.setattr(crawler_mod, "RedirectCollector", _FakeRedirectCollector)

    cfg = _make_config(login_required=True, quiet=False)
    asyncio.run(crawler_mod.crawl(cfg))

    inst = _FakePlaywrightCrawler.last_instance
    assert inst is not None
    ctx = inst.contexts[0]
    assert ctx.page.login_el.clicked == 0
    assert ctx.page.password_el.clicked == 0
    assert ctx.page.wait_calls == []
    assert ctx.added_requests


def test_crawl_propagates_page_write_failure(monkeypatch) -> None:
    async def noop(*_a, **_k) -> None:
        return None

    async def fail_save(*_a, **_k) -> None:
        raise OSError("Page write failed")

    async def fake_extract(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(crawler_mod, "PlaywrightCrawler", _FakePlaywrightCrawler)
    monkeypatch.setattr(crawler_mod, "Request", _FakeRequest)
    monkeypatch.setattr(crawler_mod, "ImpitHttpClient", object)
    monkeypatch.setattr(crawler_mod, "SessionPool", lambda *_a, **_k: object())
    monkeypatch.setattr(crawler_mod, "wait_for_stable_page", noop)
    monkeypatch.setattr(crawler_mod, "soft_interaction_pass", noop)
    monkeypatch.setattr(crawler_mod, "save_html", fail_save)
    monkeypatch.setattr(crawler_mod, "close_page", noop)
    monkeypatch.setattr(crawler_mod, "extract_page_urls_via_js", fake_extract)
    monkeypatch.setattr(crawler_mod, "attach_route_mirror", noop)
    monkeypatch.setattr(crawler_mod, "maybe_attach_download_hook", lambda *_a, **_k: None)
    monkeypatch.setattr(crawler_mod, "RedirectCollector", _FakeRedirectCollector)

    cfg = _make_config(login_required=False, quiet=False, verbose=True)
    with pytest.raises(OSError, match="Page write failed"):
        asyncio.run(crawler_mod.crawl(cfg))


def test_crawl_logs_discover_and_route_attach_errors(monkeypatch) -> None:
    async def noop(*_a, **_k) -> None:
        return None

    async def fail_extract(*_a: Any, **_k: Any) -> list[str]:
        raise RuntimeError("discover boom")

    async def fail_route(*_a, **_k) -> None:
        raise RuntimeError("route boom")

    monkeypatch.setattr(crawler_mod, "PlaywrightCrawler", _FakePlaywrightCrawler)
    monkeypatch.setattr(crawler_mod, "Request", _FakeRequest)
    monkeypatch.setattr(crawler_mod, "ImpitHttpClient", object)
    monkeypatch.setattr(crawler_mod, "SessionPool", lambda *_a, **_k: object())
    monkeypatch.setattr(crawler_mod, "wait_for_stable_page", noop)
    monkeypatch.setattr(crawler_mod, "soft_interaction_pass", noop)
    monkeypatch.setattr(crawler_mod, "save_html", noop)
    monkeypatch.setattr(crawler_mod, "close_page", noop)
    monkeypatch.setattr(crawler_mod, "extract_page_urls_via_js", fail_extract)
    monkeypatch.setattr(crawler_mod, "attach_route_mirror", fail_route)
    monkeypatch.setattr(crawler_mod, "maybe_attach_download_hook", lambda *_a, **_k: None)
    monkeypatch.setattr(crawler_mod, "RedirectCollector", _FakeRedirectCollector)

    cfg = _make_config(login_required=False, quiet=False, verbose=False)
    asyncio.run(crawler_mod.crawl(cfg))

    inst = _FakePlaywrightCrawler.last_instance
    assert inst is not None
    warning_msgs = [msg for ctx in inst.contexts for msg in ctx.log.warning_msgs]
    assert any("route-mirror-attach-error" in msg for msg in warning_msgs)
    assert any("discover-error" in msg for msg in warning_msgs)


def test_crawl_logs_observation_errors_and_propagates_redirect_write_failure(
    monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def noop(*_a, **_k) -> None:
        return None

    async def fake_extract(*_a: Any, **_k: Any) -> list[str]:
        return []

    class _FailingRedirectCollector(_FakeRedirectCollector):
        def __init__(
            self,
            base_url: URL,
            api_path_prefixes: list[str],
            max_query_len_for_fs_mapping: int,
            default_server_redirect_status: int,
            max_confidence_for_not_export: float,
            min_redirect_chain_len: int,
            *,
            allows_url: Callable[[str], bool],
        ) -> None:
            super().__init__(
                base_url,
                api_path_prefixes,
                max_query_len_for_fs_mapping,
                default_server_redirect_status,
                max_confidence_for_not_export,
                min_redirect_chain_len,
                allows_url=allows_url,
            )

        async def observe_http_redirects_from_response(
            self, _response: Any, **_kwargs: Any
        ) -> None:
            raise RuntimeError("http redirect observe boom")

        def observe_client_redirect(self, source_url: str, target_url: str) -> None:  # noqa: ARG002
            raise RuntimeError("client redirect observe boom")

        def write_html_redirect_pages(self, out_dir: Path) -> dict[str, int]:  # noqa: ARG002
            raise OSError("pages write boom")

    monkeypatch.setattr(crawler_mod, "PlaywrightCrawler", _FakePlaywrightCrawler)
    monkeypatch.setattr(crawler_mod, "Request", _FakeRequest)
    monkeypatch.setattr(crawler_mod, "ImpitHttpClient", object)
    monkeypatch.setattr(crawler_mod, "SessionPool", lambda *_a, **_k: object())
    monkeypatch.setattr(crawler_mod, "wait_for_stable_page", noop)
    monkeypatch.setattr(crawler_mod, "soft_interaction_pass", noop)
    monkeypatch.setattr(crawler_mod, "save_html", noop)
    monkeypatch.setattr(crawler_mod, "close_page", noop)
    monkeypatch.setattr(crawler_mod, "extract_page_urls_via_js", fake_extract)
    monkeypatch.setattr(crawler_mod, "attach_route_mirror", noop)
    monkeypatch.setattr(crawler_mod, "maybe_attach_download_hook", lambda *_a, **_k: None)
    monkeypatch.setattr(crawler_mod, "RedirectCollector", _FailingRedirectCollector)

    with pytest.raises(OSError, match="pages write boom"), caplog.at_level("WARNING"):
        asyncio.run(
            crawler_mod.crawl(_make_config(login_required=False, quiet=False, verbose=False))
        )

    inst = _FakePlaywrightCrawler.last_instance
    assert inst is not None
    warning_msgs = [msg for ctx in inst.contexts for msg in ctx.log.warning_msgs]
    assert any("redirect-http-observe-error" in msg for msg in warning_msgs)
    assert any("redirect-client-observe-error" in msg for msg in warning_msgs)


def test_crawl_reports_total_request_failure(monkeypatch, tmp_path: Path) -> None:
    async def failed_run(_self, _entrypoints) -> SimpleNamespace:
        return SimpleNamespace(requests_finished=0, requests_failed=1)

    monkeypatch.setattr(crawler_mod, "PlaywrightCrawler", _FakePlaywrightCrawler)
    monkeypatch.setattr(_FakePlaywrightCrawler, "run", failed_run)

    with pytest.raises(RuntimeError, match="All crawl requests failed"):
        asyncio.run(crawler_mod.crawl(_make_config(out_dir=tmp_path)))


def test_crawl_rejects_root_login_path() -> None:
    cfg = _make_config(login_required=True, login_path="/")
    with pytest.raises(ValueError, match="login_path '/' is not supported"):
        asyncio.run(crawler_mod.crawl(cfg))
