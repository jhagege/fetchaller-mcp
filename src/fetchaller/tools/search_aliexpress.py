"""AliExpress search MCP tool wrapper."""

from ..aliexpress.search import search_aliexpress


async def search_aliexpress_tool(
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

    Args:
        query: Search query string.
        page: Page number (1-indexed).
        sort: Sort order (default, orders, price_asc, price_desc).
        min_price: Minimum price filter.
        max_price: Maximum price filter.
        choice_only: Limit results to AliExpress Choice listings.
        free_shipping: Limit results to listings with free shipping.
        limit: Optional maximum listings to return from the page (1-60).
        timeout: End-to-end timeout in seconds.
        cache: ResponseCache instance.
        config: Config instance.
        browser_solver: BrowserSolver for browser-based challenges.

    Returns:
        Dict with "content" (formatted results) or "error".
    """
    return await search_aliexpress(
        query=query,
        page=page,
        sort=sort,
        min_price=min_price,
        max_price=max_price,
        choice_only=choice_only,
        free_shipping=free_shipping,
        limit=limit,
        timeout=timeout,
        cache=cache,
        config=config,
        browser_solver=browser_solver,
    )
