"""AliExpress search via wafer HTTP client.

AliExpress search pages embed product data in ``_init_data_`` JSON within the
HTML. wafer's AsyncSession handles TMD/WAF challenges transparently via
BrowserSolver, so we fetch the search page directly and extract the data.
"""

from __future__ import annotations

import asyncio
import math
import re
import sys
import threading
import time
from datetime import UTC, datetime
from functools import partial
from urllib.parse import quote, urlencode

import wafer

from ..config import get_wafer_cache_dir
from ..content.aliexpress import (
    PRICE_SORT_TYPES,
    extract_init_data,
    format_search_results,
    is_zero_result,
    order_search_products_by_price,
    search_product_snapshot,
    unlisted_matches_message,
    valid_search_products,
    zero_result_answer,
    zero_result_matches,
)
from ..ratelimit import aliexpress_search_limiter
from ..security.xss import safe_log_text
from ..shopping_locale import locale_cookies, shopping_locale


def _log(msg: str) -> None:
    print(
        f"[{datetime.now(UTC).isoformat()}] aliexpress search: {safe_log_text(msg)}",
        file=sys.stderr,
    )


# Module-level session — reuses TLS identity and cookies across searches.
# browser_solver is set on first call (passed from server singleton).
_session: wafer.AsyncSession | None = None
_session_lock = asyncio.Lock()
_snapshot_lock = threading.Lock()
_product_snapshots: dict[str, tuple[float, dict]] = {}
_PRODUCT_SNAPSHOT_TTL = 15 * 60.0
_MAX_PRODUCT_SNAPSHOTS = 120


async def _get_session(browser_solver=None) -> wafer.AsyncSession:
    global _session
    if _session is None:
        async with _session_lock:
            if _session is None:
                _session = wafer.AsyncSession(
                    browser_solver=browser_solver,
                    cache_dir=get_wafer_cache_dir(),
                    max_response_size=10 * 1024 * 1024,
                )
    return _session


async def close_session() -> None:
    """Release the shared session (for shutdown cleanup)."""
    global _session
    _session = None
    _clear_product_snapshots()


def _remember_search_products(products: list[dict]) -> None:
    """Retain bounded real listing data for an immediately-following detail."""

    now = time.monotonic()
    snapshots = [
        snapshot
        for product in products
        if (snapshot := search_product_snapshot(product)) is not None
    ]
    with _snapshot_lock:
        expired = [
            product_id
            for product_id, (created, _) in _product_snapshots.items()
            if now - created > _PRODUCT_SNAPSHOT_TTL
        ]
        for product_id in expired:
            _product_snapshots.pop(product_id, None)
        for snapshot in snapshots:
            _product_snapshots[snapshot["product_id"]] = (now, snapshot)
        if len(_product_snapshots) > _MAX_PRODUCT_SNAPSHOTS:
            oldest = sorted(
                _product_snapshots,
                key=lambda product_id: _product_snapshots[product_id][0],
            )
            excess = len(_product_snapshots) - _MAX_PRODUCT_SNAPSHOTS
            for product_id in oldest[:excess]:
                _product_snapshots.pop(product_id, None)


def get_recent_product_snapshot(product_id: str) -> dict | None:
    """Return an isolated, unexpired snapshot for the exact product ID."""

    now = time.monotonic()
    with _snapshot_lock:
        entry = _product_snapshots.get(product_id)
        if entry is None:
            return None
        created, snapshot = entry
        if now - created > _PRODUCT_SNAPSHOT_TTL:
            _product_snapshots.pop(product_id, None)
            return None
        return dict(snapshot)


def _clear_product_snapshots() -> None:
    """Clear process snapshots for deterministic lifecycle tests."""

    with _snapshot_lock:
        _product_snapshots.clear()


# Sort option mapping
_SORT_MAP = {
    "default": "default",
    "orders": "total_tranpro_desc",
    "price_asc": "price_asc",
    "price_desc": "price_desc",
}
_COUNTED_MATCHES_RE = re.compile(r"counted (\d+) matching products")


def _build_search_url(
    query: str,
    page: int = 1,
    sort: str = "default",
    min_price: float | None = None,
    max_price: float | None = None,
    *,
    choice_only: bool = False,
    free_shipping: bool = False,
) -> str:
    """Build AliExpress search URL from parameters."""
    # Match AliExpress's own /wholesale?SearchText= redirect encoding: a "/" in
    # a /w/wholesale- slug must be double-encoded as "%252F" because single-
    # encoded "%2F" is split by the router and redirects to an HTTP 200 404 page.
    normalized = " ".join(query.split())
    query_slug = quote(normalized.replace(" ", "-"), safe="-").replace("%2F", "%252F")
    sort_type = _SORT_MAP.get(sort, "default")
    url = f"https://www.aliexpress.com/w/wholesale-{query_slug}.html"
    params: list[tuple[str, object]] = [("page", page)]
    if sort_type != "default":
        params.append(("sortType", sort_type))
    if min_price is not None:
        params.append(("minPrice", min_price))
    if max_price is not None:
        params.append(("maxPrice", max_price))
    switches: list[str] = []
    if choice_only:
        switches.append("filterCode:choice_atm")
    if free_shipping:
        switches.append("filterCode:freeshipping")
    if switches:
        params.append(("selectedSwitches", ",".join(switches)))
    if params:
        url += "?" + urlencode(params, quote_via=quote)
    return url


def _parse_search_html(
    html: str,
    query: str,
    *,
    price_sorted_band: bool = False,
    local_price_sort: str | None = None,
    note: str = "",
    limit: int | None = None,
) -> dict | None:
    """Extract search results from HTML containing _init_data_.

    Returns a formatted content dict, an error dict for a ``zero_result`` page
    that still counts matches, or None if extraction fails.
    ``price_sorted_band`` (sorted by price with a price filter) only selects
    the advice in that error. ``local_price_sort`` re-orders the returned page
    by lowest listed sale price after a ``default``-sort fallback.
    """
    init_data = extract_init_data(html)
    if not init_data:
        return None

    try:
        root_fields = init_data["data"]["root"]["fields"]
        mods = root_fields.get("mods", {})
        item_list = mods.get("itemList", {})
        products = valid_search_products(item_list.get("content", []))
        page_info = root_fields.get("pageInfo", {})
        total = page_info.get("totalResults", len(products))
        page = page_info.get("page", 1)
    except (AttributeError, KeyError, TypeError) as e:
        _log(f"unexpected _init_data_ structure: {type(e).__name__}")
        return None

    if not products:
        if is_zero_result(page_info):
            matches = zero_result_matches(page_info)
            if matches == 0:
                return {"content": format_search_results([], query, page, 0, answer=zero_result_answer(mods))}
            _log(f"zero_result page still counting {matches} matches")
            return {
                "error": unlisted_matches_message(
                    query,
                    matches,
                    price_sorted_band=price_sorted_band,
                )
            }
        _log("embedded item list contained no substantive priced products")
        return None

    if local_price_sort in PRICE_SORT_TYPES:
        products = order_search_products_by_price(
            products,
            descending=local_price_sort == "price_desc",
        )

    _remember_search_products(products)
    content = format_search_results(products, query, page, total, note=note, limit=limit)
    return {"content": content}


def _fallback_sort_note(sort: str, page: int, error_message: str) -> str:
    """Build the disclosed header note for a ``default``-sort fallback."""
    match = _COUNTED_MATCHES_RE.search(error_message)
    count_phrase = f"while counting {match.group(1)} matches" if match else "while counting unlisted matches"
    if sort in PRICE_SORT_TYPES:
        direction = "highest" if sort == "price_desc" else "lowest"
        return (
            f'AliExpress returned no listings for sort "{sort}" with a price filter '
            f'({count_phrase}), so this is page {page} in "default" sort, '
            f"re-ordered locally by listed price ({direction} first). "
            "Other pages may hold cheaper or dearer offers."
        )
    return (
        f'AliExpress returned no listings for sort "{sort}" with a price filter '
        f'({count_phrase}), so this is page {page} in "default" sort.'
    )


async def search_aliexpress(
    query: str,
    page: int = 1,
    sort: str = "default",
    min_price: float | None = None,
    max_price: float | None = None,
    choice_only: bool = False,
    free_shipping: bool = False,
    limit: int | None = None,
    timeout: int = 180,
    cache=None,
    config=None,
    browser_solver=None,
) -> dict:
    """Search AliExpress products.

    Fetches the search page via wafer (which handles TMD/WAF challenges
    transparently via BrowserSolver) and extracts product data from the
    embedded ``_init_data_`` JSON.

    Args:
        query: Search query string.
        page: Page number (1-indexed).
        sort: Sort order (default, orders, price_asc, price_desc).
        min_price: Minimum price filter.
        max_price: Maximum price filter.
        choice_only: Limit results to AliExpress Choice listings.
        free_shipping: Limit results to listings with free shipping.
        limit: Optional maximum number of listings to return from the page (1-60).
        timeout: End-to-end request and browser-challenge timeout in seconds.
        cache: ResponseCache instance.
        config: Config instance.
        browser_solver: BrowserSolver for challenge solving.

    Returns:
        Dict with "content" (formatted results) or "error".
    """
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or not 0 < timeout <= 300
    ):
        return {"error": "timeout must be greater than zero and at most 300 seconds."}
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 60):
        return {"error": "limit must be an integer from 1 to 60."}
    if not browser_solver:
        return {"error": "AliExpress search requires a browser solver (not available). Install wafer-py[browser]."}

    requested_url = _build_search_url(
        query,
        page,
        sort,
        min_price,
        max_price,
        choice_only=choice_only,
        free_shipping=free_shipping,
    )
    country, currency = shopping_locale()
    cache_key = f"{requested_url}&__locale={country}_{currency}"
    if limit is not None:
        cache_key += f"&__limit={limit}"
    if cache is not None:
        cached = cache.get(cache_key)
        if cached is not None:
            return {"content": cached.content}

    deadline = time.monotonic() + timeout
    has_price_band = min_price is not None or max_price is not None
    sort_type = _SORT_MAP.get(sort, "default")
    price_sorted_band = sort_type in PRICE_SORT_TYPES and has_price_band
    try:
        async with asyncio.timeout(timeout):
            async def fetch_search_page(target_sort: str):
                # Dedicated search host limiter (www.aliexpress.com), separate
                # from acs.aliexpress.com MTop product reads so searches and
                # product fetches run in parallel.
                await aliexpress_search_limiter.wait()

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                url = (
                    requested_url
                    if target_sort == sort
                    else _build_search_url(
                        query,
                        page,
                        target_sort,
                        min_price,
                        max_price,
                        choice_only=choice_only,
                        free_shipping=free_shipping,
                    )
                )
                session = await _get_session(browser_solver)
                # Re-pinned on every search: wafer >= 0.7.11 carries the pin into
                # browser solves and renders, but a fingerprint rotation or session
                # retirement on this shared session starts an empty jar.
                for cookie in locale_cookies(url):
                    session.add_cookie(cookie, url)
                return await session.get(
                    url,
                    headers={"Referer": "https://www.aliexpress.com/"},
                    timeout=remaining,
                )

            resp = await fetch_search_page(sort)

            if resp.status_code >= 400:
                if resp.status_code == 429:
                    aliexpress_search_limiter.defer(15.0)
                _log(f"HTTP {resp.status_code} for search request")
                return {"error": f"AliExpress search returned HTTP {resp.status_code}"}

            html = await asyncio.to_thread(lambda: resp.text)
            result = await asyncio.to_thread(
                partial(
                    _parse_search_html,
                    html,
                    query,
                    price_sorted_band=price_sorted_band,
                    limit=limit,
                )
            )
            if result:
                # AliExpress frequently answers zero_result (while counting
                # matches) to price-sorted or order-sorted queries combined with
                # min_price/max_price, whereas sort="default" lists the matches.
                # Fall back once to "default", disclose it, and re-order locally
                # when a price sort was requested.
                if "error" in result and has_price_band and sort_type != "default":
                    if deadline - time.monotonic() > 0:
                        _log(f'retrying unlisted-matches zero_result with sort="default" (was "{sort}")')
                        fallback_note = _fallback_sort_note(sort, page, result["error"])
                        local_sort = sort_type if sort_type in PRICE_SORT_TYPES else None
                        try:
                            fallback_resp = await fetch_search_page("default")
                            if fallback_resp.status_code == 429:
                                aliexpress_search_limiter.defer(15.0)
                            elif fallback_resp.status_code < 400:
                                fallback_html = await asyncio.to_thread(lambda: fallback_resp.text)
                                fallback_result = await asyncio.to_thread(
                                    partial(
                                        _parse_search_html,
                                        fallback_html,
                                        query,
                                        price_sorted_band=False,
                                        local_price_sort=local_sort,
                                        note=fallback_note,
                                        limit=limit,
                                    )
                                )
                                if (
                                    fallback_result
                                    and "content" in fallback_result
                                    and "https://www.aliexpress.com/item/" in fallback_result["content"]
                                ):
                                    if cache is not None:
                                        cache.set(cache_key, fallback_result["content"], "text/plain")
                                    return fallback_result
                        except (TimeoutError, wafer.WaferError) as exc:
                            _log(f"default-sort fallback failed ({type(exc).__name__}); returning original answer")
                if cache is not None and "content" in result:
                    cache.set(cache_key, result["content"], "text/plain")
                return result

            # _init_data_ not found — page might be a challenge page, soft 404, or empty
            if "_____tmd_____" in html:
                aliexpress_search_limiter.defer(15.0)
                _log("TMD punish page in response (challenge not solved)")
                return {"error": "AliExpress search blocked by TMD bot protection."}
            final_url = str(getattr(resp, "url", "") or "")
            if "/s/error/404" in final_url:
                _log(f"search redirected to AliExpress error page ({len(html)} chars)")
                return {"error": "AliExpress search redirected to its 404 error page."}
    except wafer.ChallengeDetected as e:
        aliexpress_search_limiter.defer(15.0)
        _log(f"challenge not solved: {e.challenge_type}")
        return {"error": f"AliExpress search blocked by {e.challenge_type} bot protection."}
    except wafer.WaferError as e:
        _log(f"wafer error: {type(e).__name__}")
        return {"error": f"AliExpress search failed: {e}"}
    except TimeoutError:
        return {
            "error": (f"Request timed out after {timeout}s. Try increasing the timeout parameter for slow servers.")
        }

    _log(f"could not extract substantive product data ({len(html)} chars)")
    return {"error": "AliExpress search failed. Could not extract product data from response."}
