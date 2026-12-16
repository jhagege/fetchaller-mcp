"""AliExpress product detail MCP tool wrappers."""

from ..aliexpress.product import get_product, get_products


async def get_aliexpress_product(
    product_id: str,
    include_reviews: bool = True,
    include_specs: bool = True,
    cache=None,
    config=None,
    browser_solver=None,
    timeout: int = 180,
) -> dict:
    """Get AliExpress product details including price, SKU pricing, coupons, specs, and reviews.

    Args:
        product_id: Numeric product ID or full AliExpress URL.
        include_reviews: Whether to fetch and append recent buyer reviews.
        include_specs: Whether to include the Specifications block.
        cache: ResponseCache instance.
        config: Config instance.
        browser_solver: Optional BrowserSolver for browser-based challenges.
        timeout: End-to-end operation deadline in seconds.

    Returns:
        Dict with "content" (formatted text) or "error".
    """
    return await get_product(
        product_id,
        cache=cache,
        config=config,
        browser_solver=browser_solver,
        timeout=timeout,
        include_reviews=include_reviews,
        include_specs=include_specs,
    )


async def get_aliexpress_products(
    product_ids: list[str],
    include_reviews: bool = False,
    include_specs: bool = False,
    cache=None,
    config=None,
    browser_solver=None,
    timeout: int = 180,
) -> dict:
    """Fetch multiple AliExpress products in one paced concurrent batch.

    Args:
        product_ids: List of 1-15 numeric product IDs or full AliExpress URLs.
        include_reviews: Whether to fetch recent buyer reviews (default False for fast screening).
        include_specs: Whether to include the Specifications block (default False for fast screening).
        cache: ResponseCache instance.
        config: Config instance.
        browser_solver: Optional BrowserSolver for browser-based challenges.
        timeout: End-to-end operation deadline in seconds.

    Returns:
        Dict with "content" (formatted batch text) or "error".
    """
    return await get_products(
        product_ids,
        include_reviews=include_reviews,
        include_specs=include_specs,
        cache=cache,
        config=config,
        browser_solver=browser_solver,
        timeout=timeout,
    )
