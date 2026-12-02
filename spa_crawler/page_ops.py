import contextlib
from collections.abc import Callable
from pathlib import Path
from weakref import WeakSet

from crawlee.crawlers import PlaywrightCrawlingContext, PlaywrightPreNavCrawlingContext
from playwright.async_api import Download
from yarl import URL

from spa_crawler.js_scripts import load_js
from spa_crawler.utils import (
    html_query,
    page_snapshot_filename,
    query_snapshot_path,
    raw_query_from_url,
    safe_relative_path_for_page,
    safe_relative_path_for_query,
    write_bytes_atomic,
)

_ATTACHED_DOWNLOAD_HOOK_PAGES: WeakSet[object] = WeakSet()


async def _dismiss_overlays(ctx: PlaywrightCrawlingContext) -> None:
    """
    Best-effort UI cleanup:
      - Press Escape.
      - Run an overlay-hiding script (mutation observer + overflow reset).
    """
    with contextlib.suppress(Exception):
        await ctx.page.keyboard.press("Escape")
    with contextlib.suppress(Exception):
        await ctx.page.evaluate(load_js("dismiss_overlays.js"))


def maybe_attach_download_hook(
    ctx: PlaywrightCrawlingContext | PlaywrightPreNavCrawlingContext,
    verbose: bool,
    on_download: Callable[[Download], None] | None = None,
) -> None:
    """Log downloads triggered by the page (useful for debugging)."""
    with contextlib.suppress(Exception):
        if ctx.page in _ATTACHED_DOWNLOAD_HOOK_PAGES:
            return
        _ATTACHED_DOWNLOAD_HOOK_PAGES.add(ctx.page)

        def _on_download(download: Download) -> None:
            if verbose:
                ctx.log.info(f"[download] {download.url}")
            if on_download:
                on_download(download)

        ctx.page.on("download", _on_download)


async def save_html(
    ctx: PlaywrightCrawlingContext, out_dir: Path, verbose: bool, max_query_len_for_fs_mapping: int
) -> bool:
    """Save the current DOM snapshot under its URL path."""
    page_url = ctx.page.url
    url = URL(page_url, encoded=True)
    raw_q = html_query(raw_query_from_url(page_url))

    if raw_q:
        query_rel = safe_relative_path_for_query(raw_q, max_len=max_query_len_for_fs_mapping)
        if query_rel is None:
            ctx.log.warning(f"[save-skipped-unsafe-query] {url!s}")
            return False
        html_path = out_dir / "pages_q" / query_snapshot_path(url, query_rel) / "index#.html"
    else:
        html_path = (
            out_dir / "pages" / safe_relative_path_for_page(url) / page_snapshot_filename(url)
        )
    try:
        html = await ctx.page.content()
        write_bytes_atomic(html_path, html.encode("utf-8"))
    except Exception:
        ctx.log.exception(f"[save-failed] {url!s} -> {html_path}")
        raise

    if verbose:
        ctx.log.info(f"[saved] {url!s} -> {html_path}")
    return True


async def wait_for_stable_page(
    ctx: PlaywrightCrawlingContext,
    dom_content_loaded_timeout: int,
    network_idle_timeout: int,
    rerender_timeout: int | None = None,
) -> None:
    """Wait for DOMContentLoaded + networkidle (and optional extra delay)."""
    with contextlib.suppress(Exception):
        await ctx.page.wait_for_load_state("domcontentloaded", timeout=dom_content_loaded_timeout)
    with contextlib.suppress(Exception):
        await ctx.page.wait_for_load_state("networkidle", timeout=network_idle_timeout)
    if rerender_timeout:
        with contextlib.suppress(Exception):
            await ctx.page.wait_for_timeout(rerender_timeout)


async def close_page(ctx: PlaywrightCrawlingContext) -> None:
    """Best-effort page close (prevents browser context buildup)."""
    with contextlib.suppress(Exception):
        await ctx.page.close()


async def soft_interaction_pass(ctx: PlaywrightCrawlingContext) -> None:
    """
    A light "poke" to encourage SPA content to load:
      - Run infinite scroll.
      - Dismiss overlays.
      - Run infinite scroll again.
    """
    with contextlib.suppress(Exception):
        await ctx.infinite_scroll()
    await _dismiss_overlays(ctx)
    with contextlib.suppress(Exception):
        await ctx.infinite_scroll()
