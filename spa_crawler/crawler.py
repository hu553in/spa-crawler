import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from http.client import BAD_REQUEST, MULTIPLE_CHOICES, NO_CONTENT, RESET_CONTENT
from pathlib import Path

from crawlee import Request
from crawlee.crawlers import (
    PlaywrightCrawler,
    PlaywrightCrawlingContext,
    PlaywrightPreNavCrawlingContext,
)
from crawlee.http_clients import ImpitHttpClient
from crawlee.sessions import SessionPool
from playwright.async_api import Download, Page, Response
from playwright.async_api import Request as PWRequest
from yarl import URL

from spa_crawler.assets_mirror import (
    attach_route_mirror,
    is_complete_response,
    is_html_content_type,
    mirror_unstored_document,
)
from spa_crawler.config import CrawlConfig
from spa_crawler.logging import setup_logging
from spa_crawler.page_ops import (
    close_page,
    maybe_attach_download_hook,
    save_html,
    soft_interaction_pass,
    wait_for_stable_page,
)
from spa_crawler.redirects import RedirectCollector
from spa_crawler.url_discovery import extract_page_urls_via_js
from spa_crawler.utils import (
    canonicalize_page_url,
    is_absolute_http_url,
    parse_url,
    path_has_prefix,
    raw_query_from_url,
    safe_relative_path_for_query,
    unique_preserve_order,
)


async def crawl(config: CrawlConfig) -> None:
    """Run the crawler with a single persistent session and Playwright route mirroring."""
    if config.login_required and config.login_path == "/":
        raise ValueError("login_path '/' is not supported when login_required is true.")

    start_url = str(canonicalize_page_url(config.base_url))
    origin = config.base_url.origin()
    captured_resources: set[str] = set()

    def _same_origin(url: URL) -> bool:
        return is_absolute_http_url(url) and url.origin() == origin

    def _allows_page_url(url: str) -> bool:
        parsed = parse_url(url)
        if not _same_origin(parsed):
            return False
        requested = str(canonicalize_page_url(parsed))
        return requested == start_url or config.allows_page_url(requested)

    def _allows_export_url(url: str) -> bool:
        requested = str(canonicalize_page_url(parse_url(url)))
        return requested in captured_resources or _allows_page_url(url)

    verbose = setup_logging(verbose=config.verbose, quiet=config.quiet)
    redirect_collector = RedirectCollector(
        config.base_url,
        config.api_path_prefixes,
        config.max_query_len_for_fs_mapping,
        config.default_server_redirect_status,
        config.max_confidence_for_not_export,
        config.min_redirect_chain_len,
        allows_url=_allows_export_url,
    )

    crawler = PlaywrightCrawler(
        http_client=ImpitHttpClient(),
        headless=config.headless,
        concurrency_settings=config.concurrency_settings,
        session_pool=SessionPool(
            max_pool_size=1,
            create_session_settings={
                "max_usage_count": 999_999,
                "max_age": timedelta(hours=999_999),
                "max_error_score": 100,
            },
        ),
        browser_new_context_options={"accept_downloads": True},
        use_session_pool=True,
        max_session_rotations=0,
        retry_on_blocked=True,
        ignore_http_error_status_codes=config.ignore_http_error_status_codes,
    )

    def _filtered_requests(urls: list[str]) -> list[Request]:
        return [
            Request.from_url(url, unique_key=url) for url in urls if config.allows_page_url(url)
        ]

    async def _enqueue_discovered(
        ctx: PlaywrightCrawlingContext | PlaywrightPreNavCrawlingContext, urls: list[str]
    ) -> None:
        if ctx.request.label == "login":
            return
        if requests := _filtered_requests(urls):
            await ctx.add_requests(requests, strategy="same-origin")

    async def _discover_and_enqueue_from_page(ctx: PlaywrightCrawlingContext) -> None:
        urls = await extract_page_urls_via_js(
            ctx,
            config.base_url,
            config.api_path_prefixes,
            config.max_url_len,
            config.candidate_url_trim_chars,
        )
        await _enqueue_discovered(ctx, urls)

    async def _with_page(
        ctx: PlaywrightCrawlingContext, tag: str, fn: Callable[[], Awaitable[None]]
    ) -> None:
        """Run a page handler with standard logging and guaranteed page close."""
        try:
            if verbose:
                ctx.log.info(f"[{tag}] {ctx.request.url}")
            await fn()

            final_url = ctx.page.url
            if tag == "login" or not _allows_export_url(final_url):
                return

            try:
                await redirect_collector.observe_http_redirects_from_response(
                    ctx.response, final_url=final_url
                )
                response = documents.get(ctx.page)
                if response is not None and response is not ctx.response:
                    await redirect_collector.observe_http_redirects_from_response(
                        response, final_url=final_url
                    )
            except Exception as e:
                ctx.log.warning(f"[redirect-http-observe-error] {ctx.request.url}: {e!r}")

            try:
                source = ctx.request.loaded_url or ctx.request.url
                redirect_collector.observe_client_redirect(source, ctx.page.url)
            except Exception as e:
                ctx.log.warning(f"[redirect-client-observe-error] {ctx.request.url}: {e!r}")
        finally:
            await close_page(ctx)

    additional_urls = unique_preserve_order(
        [str(canonicalize_page_url(parse_url(u))) for u in config.additional_crawl_entrypoint_urls]
    )
    post_login_entrypoints = [
        Request.from_url(start_url, unique_key=start_url),
        *_filtered_requests([url for url in additional_urls if url != start_url]),
    ]
    failed_page_exports: set[str] = set()
    uncaptured_page_requests: set[str] = set()
    documents: dict[Page, Response] = {}
    mirrored_on_page: dict[Page, set[tuple[str, bool]]] = {}
    saved_download = False
    login_finished = False
    wrote_html = False
    skipped_bootstrap = False

    async def _handle_page(ctx: PlaywrightCrawlingContext) -> None:
        nonlocal wrote_html, skipped_bootstrap
        bootstrap = ctx.request.url == start_url

        def _can_discover() -> bool:
            return _allows_page_url(ctx.page.url) or (
                bootstrap and _same_origin(parse_url(ctx.page.url))
            )

        async def _save_resource_or_check_html() -> bool:
            response = documents.get(ctx.page, ctx.response)
            if not (
                is_complete_response(response.status)
                or response.status in config.ignore_http_error_status_codes
            ):
                uncaptured_page_requests.add(ctx.request.url)
                return False
            uncaptured_page_requests.discard(ctx.request.url)
            content_type = response.headers.get("content-type")
            if not content_type:
                content_type = await ctx.page.evaluate("document.contentType")
            if is_html_content_type(content_type):
                return True
            query = raw_query_from_url(response.url)
            if (
                query
                and safe_relative_path_for_query(query, max_len=config.max_query_len_for_fs_mapping)
                is None
            ):
                ctx.log.warning(f"[save-skipped-unsafe-query] {response.url}")
                uncaptured_page_requests.add(ctx.request.url)
                return False
            key = (response.url, response.request.headers.get("rsc") == "1")
            try:
                written = key in mirrored_on_page.get(ctx.page, set()) or (
                    await mirror_unstored_document(response, config, content_type)
                )
            except OSError:
                failed_page_exports.add(ctx.request.url)
                raise
            if written:
                captured_resources.add(str(canonicalize_page_url(parse_url(response.url))))
                failed_page_exports.discard(ctx.request.url)
            else:
                uncaptured_page_requests.add(ctx.request.url)
            return False

        await wait_for_stable_page(
            ctx=ctx,
            dom_content_loaded_timeout=config.dom_content_loaded_timeout,
            network_idle_timeout=config.network_idle_timeout,
        )

        if not _can_discover():
            uncaptured_page_requests.add(ctx.request.url)
            skipped_bootstrap |= bootstrap
            return
        if not await _save_resource_or_check_html():
            return

        await soft_interaction_pass(ctx)

        if not _can_discover():
            uncaptured_page_requests.add(ctx.request.url)
            skipped_bootstrap |= bootstrap
            return
        if not await _save_resource_or_check_html():
            return

        if _allows_page_url(ctx.page.url):
            try:
                written = await save_html(
                    ctx,
                    config.out_dir,
                    verbose=verbose,
                    max_query_len_for_fs_mapping=config.max_query_len_for_fs_mapping,
                )
            except OSError, UnicodeError:
                failed_page_exports.add(ctx.request.url)
                raise
            else:
                wrote_html |= bool(written)
                if written is False:
                    uncaptured_page_requests.add(ctx.request.url)
                failed_page_exports.discard(ctx.request.url)
        else:
            skipped_bootstrap = True

        # Extract links from DOM and Next.js data.
        try:
            await _discover_and_enqueue_from_page(ctx)
        except Exception as e:
            ctx.log.warning(f"[discover-error] {ctx.request.url}: {e!r}")

    async def _handle_login(ctx: PlaywrightCrawlingContext) -> None:
        await wait_for_stable_page(
            ctx=ctx,
            dom_content_loaded_timeout=config.dom_content_loaded_timeout,
            network_idle_timeout=config.network_idle_timeout,
            rerender_timeout=config.rerender_timeout,
        )

        current_url = URL(ctx.page.url)
        if not _same_origin(current_url):
            raise RuntimeError("Login page left the configured origin.")
        if not path_has_prefix(current_url.path, config.login_path):
            await ctx.add_requests(post_login_entrypoints)
            return

        login_element = ctx.page.locator(config.login_input_selector).first
        await login_element.click()
        await login_element.type(config.login, delay=config.typing_delay)

        password_element = ctx.page.locator(config.password_input_selector).first
        await password_element.click()
        await password_element.type(config.password, delay=config.typing_delay)
        await password_element.press("Enter")

        await ctx.page.wait_for_url(
            lambda u: _same_origin(URL(u)) and not path_has_prefix(URL(u).path, config.login_path),
            timeout=config.success_login_redirect_timeout,
        )

        await ctx.add_requests(post_login_entrypoints)

    async def _pre_nav(ctx: PlaywrightPreNavCrawlingContext) -> None:
        """Attach route mirroring + download hook once per page."""
        # Do not wait for the full "load" event. Many SPAs keep loading assets for a long time.
        ctx.goto_options.setdefault("wait_until", "domcontentloaded")
        download_response: Response | None = None
        redirects: dict[PWRequest, Response] = {}
        download = asyncio.get_running_loop().create_future()

        def _remember_download(item: Download) -> None:
            if (
                download_response is not None
                and item.url == download_response.url
                and not download.done()
            ):
                ctx.request.no_retry = True
                download.set_result(item)

        async def _save_navigation_download() -> None:
            nonlocal saved_download
            if download_response is None:
                return
            if not download.done() and download_response.request.failure != "net::ERR_ABORTED":
                return
            try:
                async with asyncio.timeout(config.route_fetch_timeout / 1000):
                    item = await download
                    body = Path(await item.path()).read_bytes()
                content_type = download_response.headers.get("content-type")
                if await mirror_unstored_document(
                    download_response, config, content_type, body=body
                ):
                    failed_page_exports.discard(ctx.request.url)
                    saved_download = True
                    captured_resources.add(
                        str(canonicalize_page_url(parse_url(download_response.url)))
                    )
                    await redirect_collector.observe_http_redirects_from_response(
                        download_response, observed=redirects
                    )
            except Exception as error:
                if isinstance(error, OSError):
                    failed_page_exports.add(ctx.request.url)
                ctx.log.exception(f"[download-save-failed] {download_response.url}")

        def _observe_document(response: Response) -> None:
            nonlocal download_response
            if (
                not response.request.is_navigation_request()
                or response.frame != ctx.page.main_frame
            ):
                return
            attachment = (
                response.headers.get("content-disposition", "").partition(";")[0].strip().lower()
                == "attachment"
            )
            octet_stream = (
                response.headers.get("content-type", "").partition(";")[0].strip().lower()
                == "application/octet-stream"
            )
            if (
                download_response is None
                and ctx.request.label != "login"
                and ctx.page.url == "about:blank"
                and response.request.method == "GET"
                and is_complete_response(response.status)
                and (attachment or not is_html_content_type(response.headers.get("content-type")))
                and (
                    _allows_page_url(response.url)
                    or (ctx.request.url == start_url and _same_origin(parse_url(response.url)))
                )
            ):
                download_response = response
                if attachment or octet_stream:
                    ctx.request.no_retry = True
                ctx.register_deferred_cleanup(_save_navigation_download)
            if attachment or octet_stream:
                return
            if response.status in range(MULTIPLE_CHOICES, BAD_REQUEST):
                redirects[response.request] = response
                return
            if response.status in (NO_CONTENT, RESET_CONTENT):
                return
            documents[ctx.page] = response

        def _discard_document(page: Page) -> None:
            documents.pop(page, None)
            mirrored_on_page.pop(page, None)

        ctx.page.on("response", _observe_document)
        ctx.page.on("close", _discard_document)

        try:
            await attach_route_mirror(
                ctx,
                config.base_url,
                config.out_dir,
                verbose,
                config.api_path_prefixes,
                config.route_fetch_timeout,
                config.max_query_len_for_fs_mapping,
                config.max_url_len,
                config.candidate_url_trim_chars,
                enqueue_pages=lambda urls: _enqueue_discovered(ctx, urls),
                mirrored_urls=mirrored_on_page.setdefault(ctx.page, set()),
            )
        except Exception as e:
            ctx.log.warning(f"[route-mirror-attach-error] {ctx.request.url}: {e!r}")

        maybe_attach_download_hook(ctx, verbose, _remember_download)

    crawler.pre_navigation_hook(_pre_nav)

    @crawler.router.default_handler
    async def handler(ctx: PlaywrightCrawlingContext) -> None:
        nonlocal login_finished
        if ctx.request.label == "login":
            await _with_page(ctx, "login", lambda: _handle_login(ctx))
            login_finished = True
        else:
            await _with_page(ctx, "page", lambda: _handle_page(ctx))

    # Entrypoints: start from login when authentication is required.
    if config.login_required:
        entrypoints = [
            Request.from_url(
                str(canonicalize_page_url(config.base_url.join(URL(config.login_path)))),
                label="login",
            )
        ]
    else:
        entrypoints = post_login_entrypoints

    stats = await crawler.run(entrypoints)
    if failed_page_exports:
        raise RuntimeError(f"Failed to write snapshots for {len(failed_page_exports)} request(s).")
    if skipped_bootstrap and not (wrote_html or captured_resources):
        raise RuntimeError(
            "The base URL redirected outside the crawl filters and no snapshots were saved."
        )
    successful_pages = stats.requests_finished - int(login_finished) - len(uncaptured_page_requests)
    if (
        (stats.requests_failed or uncaptured_page_requests)
        and not saved_download
        and successful_pages <= 0
    ):
        raise RuntimeError("All crawl requests failed. See the crawler logs for details.")

    logger = logging.getLogger(__name__)

    caddy_path = redirect_collector.write_server_redirect_rules(config.out_dir)
    html_stats = redirect_collector.write_html_redirect_pages(config.out_dir)
    if verbose:
        logger.info(f"[redirect-rules] caddy={caddy_path}")
        logger.info(
            "[redirect-pages] "
            f"created={html_stats['created']} "
            f"skipped_existing={html_stats['skipped_existing']} "
            f"skipped_unsafe_query={html_stats['skipped_unsafe_query']}"
        )
