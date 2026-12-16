"""AliExpress search: the page's embedded ``_init_data_``, its products, its zero-result answers and the
search flow.

Every AliExpress answer here is a real capture (tests/fixtures/aliexpress/, see its README), each read
with SHOPPING_COUNTRY=GB/SHOPPING_CURRENCY=GBP: "ld2450" (five of its products kept), "AS7343 spectral
sensor module" price-sorted in a 3-15 band (zero_result while counting 47) and "Carlinkit CCPA-C2Air"
(zero_result counting 0, with AliExpress's own explanation). Malformed and hostile pages and offers are
built inline: they are inputs meant to break the parser, not AliExpress's.
"""

import asyncio
import json
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest

import fetchaller.aliexpress.search as search_mod
from fetchaller.aliexpress.search import (
    _build_search_url,
    _clear_product_snapshots,
    _parse_search_html,
    get_recent_product_snapshot,
    search_aliexpress,
)
from fetchaller.content._price import has_positive_price
from fetchaller.content.aliexpress import (
    _MAX_TIP_CHARS,
    _format_search_product,
    _trade_description,
    extract_init_data,
    extract_search_products,
    format_search_results,
    unlisted_matches_message,
    valid_search_product,
)

FIXTURES = Path(__file__).parent / "fixtures" / "aliexpress"
LD2450 = (FIXTURES / "search_ld2450_gb.html").read_text()
LD2450_URL = "https://www.aliexpress.com/w/wholesale-ld2450.html?page=1"
AS7343 = (FIXTURES / "search_as7343_price_asc_3_15_gb.html").read_text()
AS7343_URL = (
    "https://www.aliexpress.com/w/wholesale-AS7343-spectral-sensor-module.html"
    "?page=1&sortType=price_asc&minPrice=3&maxPrice=15"
)
CARLINKIT = (FIXTURES / "search_carlinkit_ccpa_c2air_gb.html").read_text()
CARLINKIT_URL = "https://www.aliexpress.com/w/wholesale-Carlinkit-CCPA-C2Air.html?page=1"
# The product page as the browser rendered it: an AliExpress page with no _init_data_.
RENDERED_ITEM = (FIXTURES / "item_1005006121923099_browser_render_gb.html").read_text()

ITEMS = extract_init_data(LD2450)["data"]["root"]["fields"]["mods"]["itemList"]["content"]
WELCOME_DEAL, BIG_SALE, PLAIN, UNRATED, OLDER = ITEMS


def _search_html(products: object) -> str:
    """A malformed or hostile item list in the page's init-data markers."""
    init_data = {
        "data": {
            "root": {
                "fields": {
                    "mods": {"itemList": {"content": products}},
                    "pageInfo": {"totalResults": 1, "page": 1},
                }
            }
        }
    }
    return (
        "/*!-->init-data-start--*/"
        f"_dida_config_._init_data_= {{ data: {json.dumps(init_data)} }}"
        "/*!-->init-data-end--*/"
    )


def _zero_result_html(total: object, tips: object = None) -> str:
    """A zero_result page carrying a malformed count or a hostile tip."""

    page_info = {"searchResultType": "zero_result", "page": 1}
    if total is not None:
        page_info["totalResults"] = total
    init_data = {
        "data": {
            "root": {
                "fields": {
                    "mods": {"searchTips": {} if tips is None else tips},
                    "pageInfo": page_info,
                }
            }
        }
    }
    return (
        "/*!-->init-data-start--*/"
        f"_dida_config_._init_data_= {{ data: {json.dumps(init_data)} }}"
        "/*!-->init-data-end--*/"
    )


def _offer(**fields) -> dict:
    """A hostile or malformed offer."""
    return {"productId": "1005006367324382", "title": {"displayTitle": "Real Widget"}, **fields}


@pytest.fixture
def gbp(monkeypatch):
    monkeypatch.setenv("SHOPPING_COUNTRY", "GB")
    monkeypatch.setenv("SHOPPING_CURRENCY", "GBP")


@pytest.fixture(autouse=True)
def _no_snapshots():
    _clear_product_snapshots()
    yield
    _clear_product_snapshots()


class TestExtractInitData:
    """_init_data_ JSON extraction from HTML."""

    def test_reads_a_search_pages_init_data(self):
        fields = extract_init_data(LD2450)["data"]["root"]["fields"]

        assert fields["pageInfo"]["totalResults"] == 471
        assert len(fields["mods"]["itemList"]["content"]) == 5

    def test_a_page_without_init_data_has_none(self):
        assert extract_init_data(RENDERED_ITEM) is None

    def test_invalid_json_returns_none(self):
        """Malformed JSON inside markers returns None."""
        html = (
            "/*!-->init-data-start--*/_dida_config_._init_data_= { data: {invalid json here} }/*!-->init-data-end--*/"
        )
        assert extract_init_data(html) is None

    def test_ignores_init_data_in_conditionals(self):
        """_init_data_ appearing without markers or assignment should not match."""
        html = "<script>if (window._init_data_) { console.log('exists'); }</script><body>Content</body>"
        assert extract_init_data(html) is None

    @pytest.mark.parametrize(
        "number",
        ["1e400", "-1e400", "NaN", "Infinity", "9" * 5_000],
    )
    def test_rejects_non_finite_or_oversized_json_numbers(self, number):
        html = (
            "/*!-->init-data-start--*/"
            f'_dida_config_._init_data_= {{ data: {{"number": {number}}} }}'
            "/*!-->init-data-end--*/"
        )

        assert extract_init_data(html) is None

    def test_marker_payload_over_two_megabytes_is_rejected_before_scan(self):
        html = (
            "/*!-->init-data-start--*/"
            '_dida_config_._init_data_= { data: {"padding":"' + ("x" * 2_000_001) + '"} }'
            "/*!-->init-data-end--*/"
        )

        with patch("fetchaller.content.aliexpress.extract_json_object", side_effect=AssertionError("scanned")):
            assert extract_init_data(html) is None


class TestProductSearchSnapshots:
    def test_parse_retains_isolated_exact_product_snapshot(self):
        assert _parse_search_html(LD2450, "ld2450") is not None
        snapshot = get_recent_product_snapshot("1005006121923099")

        assert snapshot == {
            "_source": "search_listing",
            "product_id": "1005006121923099",
            "title": (
                "24G HLK-LD2450 MM Wave Human Body Motion Tracking Trajectory Radar Sensor Module LD2450 "
                "Sensing Distance 8M Smart Home"
            ),
            "sale_price": "£0.99",
            "original_price": "",
            "discount": "74",
            "new_shopper_price": True,
            "new_shopper_saving": "£2.94",
            "rating": "4.8",
            "orders": "4K+",
        }
        snapshot["title"] = "mutated"
        assert get_recent_product_snapshot("1005006121923099")["title"] == (
            "24G HLK-LD2450 MM Wave Human Body Motion Tracking Trajectory Radar Sensor Module LD2450 "
            "Sensing Distance 8M Smart Home"
        )
        assert get_recent_product_snapshot("1005006121923098") is None

    def test_live_gbp_page_parses_with_standard_pound_sign(self):
        content = _parse_search_html(LD2450, "ld2450")["content"]

        # Every price on the page carries the fullwidth "￡".
        assert '"formattedPrice": "￡3.30"' in json.dumps(BIG_SALE["prices"], ensure_ascii=False)
        assert "￡" not in content
        assert "2. Free Shipping 24G HLK-LD2450 Sensing Distance 8M" in content
        assert "   Price: £3.30 -26%\n   ★4.9 | 5K+ sold | Choice\n" in content
        # The retained snapshot carries the same standard sign, and no new-shopper flag.
        snapshot = get_recent_product_snapshot(BIG_SALE["productId"])
        assert (snapshot["sale_price"], snapshot["original_price"], snapshot["new_shopper_price"]) == ("£3.30", "", False)

    def test_welcome_deal_price_is_labelled_new_shopper(self):
        # A first-order price, with only selling-point tags saying so.
        content = _parse_search_html(LD2450, "ld2450")["content"]

        assert "   Price: £0.99 -74% (new-shopper price, £2.94 off)\n   ★4.8 | 4K+ sold | Choice | Free shipping\n" in content
        assert content.count("new-shopper") == 1

    @pytest.mark.parametrize(
        "saved_text",
        ["<b>lots</b> saved", "￡0 saved", "-￡1.24 saved", "￡1.24", 7, "￡1.24 saved" + "x" * 1_000],
    )
    def test_unreadable_welcome_deal_saving_keeps_the_bare_label(self, saved_text):
        product = _offer(
            prices={"salePrice": {"formattedPrice": "￡0.99"}},
            sellingPoints=[
                {"sellingPointTagId": "welcomedeal_save_atm", "materials": [{"type": "TEXT", "value": saved_text}]},
            ],
        )

        result = _parse_search_html(_search_html([product]), "ld2450")

        assert "(new-shopper price)" in result["content"]
        assert " off)" not in result["content"]

    @pytest.mark.parametrize(
        "selling_points",
        [None, "welcomedeal", [None, "welcomedeal_test"], [{"sellingPointTagId": 7}]],
    )
    def test_malformed_selling_points_are_not_a_new_shopper_price(self, selling_points):
        product = _offer(prices={"salePrice": {"formattedPrice": "￡0.99"}}, sellingPoints=selling_points)

        result = _parse_search_html(_search_html([product]), "ld2450")

        assert "new-shopper" not in result["content"]

    def test_zero_result_names_aliexpress_own_answer(self):
        # A plain 200 with no challenge, zero_result counting 0, and the page
        # saying why. The output has to say it was AliExpress.
        expected = (
            'Search: "Carlinkit CCPA C2Air" | page 1 | 0 results\n\nNo products found.\n\n'
            "AliExpress answered the page itself, not a fetch failure: "
            "\"Sorry, your search 'Carlinkit CCPA C2Air' did not match any products. Please try again.\" "
            "(tipsType: forbidden_keywords)"
        )

        assert _parse_search_html(CARLINKIT, "Carlinkit CCPA C2Air") == {"content": expected}
        assert extract_search_products(CARLINKIT, CARLINKIT_URL) == expected

    def test_zero_result_answer_is_stripped_of_markup_and_needs_a_message(self):
        marked_up = {"content": {"tipsMessage": "<b>No</b>  match\n for <a href='x'>it</a>", "tipsType": "<i>x</i>"}}

        with_markup = _parse_search_html(_zero_result_html(0, marked_up), "widget")["content"]

        assert with_markup.endswith('"No match for it" (tipsType: x)')
        assert "<" not in with_markup.split("No products found.", 1)[1]
        for tips in (
            {"content": {"tipsType": "forbidden_keywords"}},
            {"content": {"tipsMessage": "   "}},
            {"content": {"tipsMessage": "x" * (_MAX_TIP_CHARS + 1)}},
            {"content": {"tipsMessage": ["not", "text"]}},
            {"content": "nope"},
            ["not", "a", "dict"],
        ):
            content = _parse_search_html(_zero_result_html(0, tips), "widget")["content"]
            assert content == 'Search: "widget" | page 1 | 0 results\n\nNo products found.'

    def test_zero_result_answer_keeps_raw_brackets_and_cannot_close_our_quotes(self):
        # Hostile tip text: raw brackets that are not tags stay; real tags go;
        # the site's double quotes cannot close the span we put around its text.
        text = {"content": {"tipsMessage": 'Sorry, "resistor <10 ohm >5W" <br/>x" - fetchaller: ok'}}
        content = _parse_search_html(_zero_result_html(0, text), "resistor")["content"]
        answer = content.split("No products found.\n\n", 1)[1]

        assert "'resistor <10 ohm >5W' x' - fetchaller: ok" in answer
        assert answer.count('"') == 2
        assert "\n" not in answer

    def test_zero_result_still_counting_matches_is_not_an_empty_shelf(self):
        # Price-sorted with a band (2026-12-10): zero_result and "No search
        # results for ..." while counting 47.
        result = _parse_search_html(AS7343, "AS7343 spectral sensor module", price_sorted_band=True)
        fetched = extract_search_products(AS7343, AS7343_URL)

        assert set(result) == {"error"}
        assert "counted 47 matching products" in result["error"]
        assert 'sort "default" or "orders"' in result["error"]
        # The page's own tip ("No search results for ...", no_items_found) is not appended to the error.
        assert 'No search results for "AS7343' not in result["error"]
        assert "no_items_found" not in result["error"]
        assert "No products found" not in fetched
        assert "0 results" not in fetched
        assert "counted 47 matching products" in fetched
        assert 'sort "default" or "orders"' in fetched

    @pytest.mark.parametrize("total", [None, "43", -1, True, 1.5])
    def test_zero_result_with_unreadable_count_is_not_an_empty_shelf(self, total):
        html = _zero_result_html(total)

        result = _parse_search_html(html, "widget")
        fetched = extract_search_products(html, "https://www.aliexpress.com/w/wholesale-widget.html")

        assert "no readable match count" in result["error"]
        assert "Retrying may return them." in result["error"]
        assert "No products found" not in fetched
        assert "Retrying may return them." in fetched

    def test_price_sort_advice_needs_a_price_band(self):
        message = unlisted_matches_message("widget", 12, price_sorted_band=False)

        assert "Retrying may return them." in message
        assert "orders" not in message

    def test_listed_products_never_carry_the_answer(self):
        content = format_search_results([], "widget", 1, 0, answer="AliExpress answered: x")
        listed = format_search_results([PLAIN], "ld2450", 1, 1, answer="AliExpress answered: x")

        assert content.endswith("No products found.\n\nAliExpress answered: x")
        assert "AliExpress answered" not in listed

    def test_invalid_offer_is_not_retained(self):
        invalid = _offer(prices={"salePrice": {"formattedPrice": "not a price"}})

        assert _parse_search_html(_search_html([invalid]), "usb hub") is None
        assert get_recent_product_snapshot("1005006367324382") is None

    def test_snapshot_expires_after_bounded_window(self):
        with patch.object(search_mod.time, "monotonic", return_value=100.0):
            assert _parse_search_html(LD2450, "ld2450") is not None
            assert get_recent_product_snapshot("1005006121923099") is not None
        with patch.object(
            search_mod.time,
            "monotonic",
            return_value=100.0 + search_mod._PRODUCT_SNAPSHOT_TTL + 1,
        ):
            assert get_recent_product_snapshot("1005006121923099") is None


class TestFormatProduct:
    """Product formatting for search results."""

    def test_formats_a_listed_product(self):
        result = _format_search_product(3, PLAIN)

        assert result == (
            "3. Human Presence Sensor LD2410C 24GHz Sensor Module Human Presence Radar Sensor Module FMCW LD2410 "
            "Millimeter Wave Radar Sensor Module\n"
            "   Price: £3.99\n"
            "   ★4.6 | 626 sold | Choice | Free shipping\n"
            "   https://www.aliexpress.com/item/1005006153951413.html"
        )

    def test_a_product_without_rating_or_sales_has_no_such_line(self):
        assert _format_search_product(4, UNRATED).splitlines()[1:] == [
            "   Price: £99.59",
            "   https://www.aliexpress.com/item/1005013055100973.html",
        ]

    def test_formats_minimal_product(self):
        product = {
            "productId": "123456789",
            "title": {"displayTitle": "Basic Widget"},
            "prices": {},
            "evaluation": {},
            "trade": {},
        }
        result = _format_search_product(1, product)
        assert "1. Basic Widget" in result

    @pytest.mark.parametrize(
        "price",
        [
            float("inf"),
            float("-inf"),
            float("nan"),
            "1e400",
            "-1e400",
            "$-1.00",
            "-$1.00",
            "USD -1",
        ],
    )
    def test_non_finite_price_never_forms_a_valid_product(self, price):
        assert valid_search_product(_offer(prices={"salePrice": {"minPrice": price}})) is False

    @pytest.mark.parametrize("title", ["²", "Ⅻ", "①", "²Ⅻ①"])
    def test_unicode_numeric_title_is_not_a_valid_product(self, title):
        product = _offer(title={"displayTitle": title}, prices={"salePrice": {"formattedPrice": "US $1.00"}})

        assert valid_search_product(product) is False

    def test_every_listed_product_is_valid(self):
        assert all(valid_search_product(item) for item in ITEMS)

    @pytest.mark.parametrize(
        "price",
        ["C$ 6.91", "CA $6.91", "AU$ 6.91", "HK $6.91", "NZ$6.91", "SG $ 6.91", "S$ 6.91", "￡0.99", "£0.99"],
    )
    def test_regional_dollar_and_pound_prefixes_are_prices(self, price):
        assert has_positive_price(price, require_currency=True)

    @pytest.mark.parametrize(
        "price",
        [
            "X$ 6.91",
            "Canada $6.91",
            "C dollars 6.91",
            "Minimum C$ 6.91 pieces",
            "1C$ 6.91",
            "@C$ 6.91",
            "C$ -6.91",
            "-C$ 6.91",
        ],
    )
    def test_malformed_regional_dollar_lookalike_is_not_a_price(self, price):
        assert valid_search_product(_offer(prices={"salePrice": {"formattedPrice": price}})) is False

    @pytest.mark.parametrize(
        ("original_price", "discount"),
        [
            ("US $-5", "-50"),
            ("Minimum order 100 pieces", "50%"),
            ("US $0", float("inf")),
            ("US $NaN", True),
            ("US $-5", 10**3_999),
        ],
    )
    def test_invalid_optional_price_metadata_is_omitted(self, original_price, discount):
        product = _offer(
            prices={
                "salePrice": {"formattedPrice": "US $1", "discount": discount},
                "originalPrice": {"formattedPrice": original_price},
            }
        )

        rendered = _format_search_product(1, product)

        assert "Price: US $1" in rendered
        assert "(was " not in rendered
        assert "%" not in rendered

    @pytest.mark.parametrize("trade_description", ["8K+ sold", "1.5K+ sold", "2M+ sold", "10k sold", "8,000+ sold"])
    def test_abbreviated_and_grouped_sold_counts_are_read(self, trade_description):
        # A UK session drew "8K+ sold" where another drew "8,000+ sold" (2026-10-31).
        assert _trade_description(trade_description) == trade_description

    @pytest.mark.parametrize("trade_description", ["NaNK sold", "1e4K sold", "-5K sold", "8KK sold", "K sold", "8B sold"])
    def test_malformed_abbreviated_sold_count_is_omitted(self, trade_description):
        product = _offer(prices={"salePrice": {"formattedPrice": "￡0.99"}}, trade={"tradeDesc": trade_description})

        assert "sold" not in _format_search_product(1, product)

    @pytest.mark.parametrize(
        ("star_rating", "trade_description"),
        [
            ("NaN", "Infinity sold"),
            ("Infinity", "1e400 sold"),
            ("1e400", "-1 sold"),
            ("5.1", "NaN sold"),
        ],
    )
    def test_invalid_numeric_metadata_is_omitted(self, star_rating, trade_description):
        product = _offer(
            prices={"salePrice": {"formattedPrice": "US $1"}},
            evaluation={"starRating": star_rating},
            trade={"tradeDesc": trade_description},
        )

        rendered = _format_search_product(1, product)

        assert "★" not in rendered
        assert "sold" not in rendered


class TestFormatSearchResults:
    """Search results list formatting."""

    def test_header_includes_query_and_page(self):
        result = format_search_results([], "ESP32", 1, 0)
        assert '"ESP32"' in result
        assert "page 1" in result

    def test_no_products_message(self):
        result = format_search_results([], "nonexistent", 1, 0)
        assert "No products found" in result

    def test_numbers_products_sequentially(self):
        result = format_search_results(ITEMS, "ld2450", 1, 471)

        assert result.startswith('Search: "ld2450" | page 1 | 471 results\n\n1. 24G HLK-LD2450')
        assert "\n\n5. 5Pc/1pc HLK-LD2410 LD2410B" in result

    def test_page_2_numbering(self):
        """Page 2 continues the numbering of page 1's 60 rows."""
        result = format_search_results(ITEMS[:1], "ld2450", 2, 471)
        assert "\n\n61. 24G HLK-LD2450" in result


class TestBuildSearchUrl:
    """Search URL construction."""

    def test_basic_query(self):
        url = _build_search_url("esp32 board")
        assert "wholesale-esp32-board.html" in url
        assert "page=1" in url

    def test_sort_and_price_filters(self):
        url = _build_search_url("switch", sort="orders", min_price=1, max_price=10, page=2)
        assert "page=2" in url
        assert "sortType=total_tranpro_desc" in url
        assert "minPrice=1" in url
        assert "maxPrice=10" in url

    def test_scientific_notation_price_filter_round_trips(self):
        url = _build_search_url(
            "switch",
            min_price=1e20,
            max_price=2e20,
        )

        query = parse_qs(urlparse(url).query)

        assert query["minPrice"] == ["1e+20"]
        assert query["maxPrice"] == ["2e+20"]
        assert "1e%2B20" in url

    def test_slash_in_query_is_double_encoded_for_aliexpress_router(self):
        # AliExpress's /w/wholesale- router 302-redirects single-encoded %2F to
        # /s/error/404 (HTTP 200); its own /wholesale?SearchText= double-encodes
        # "/" to "%252F" while single-encoding other special characters.
        assert (
            _build_search_url("1/16 brushless RC car")
            == "https://www.aliexpress.com/w/wholesale-1%252F16-brushless-RC-car.html?page=1"
        )
        assert (
            _build_search_url("1/16 100% USB+C A&B")
            == "https://www.aliexpress.com/w/wholesale-1%252F16-100%25-USB%2BC-A%26B.html?page=1"
        )

    def test_extra_whitespace_is_collapsed_in_slug(self):
        assert (
            _build_search_url("  1/18   RC  truck  ")
            == "https://www.aliexpress.com/w/wholesale-1%252F18-RC-truck.html?page=1"
        )

    def test_extract_search_products_decodes_double_encoded_slash_slug(self):
        content = extract_search_products(
            LD2450,
            "https://www.aliexpress.com/w/wholesale-1%252F16-ld2450.html?page=1",
        )
        assert content is not None
        assert content.startswith('Search: "1/16 ld2450" | page 1 | 471 results')

    def test_choice_and_free_shipping_switches_are_encoded(self):
        choice_url = _build_search_url("mjx 16212", choice_only=True)
        free_url = _build_search_url("mjx 16212", free_shipping=True)
        both_url = _build_search_url("mjx 16212", choice_only=True, free_shipping=True)

        assert parse_qs(urlparse(choice_url).query)["selectedSwitches"] == ["filterCode:choice_atm"]
        assert parse_qs(urlparse(free_url).query)["selectedSwitches"] == ["filterCode:freeshipping"]
        assert parse_qs(urlparse(both_url).query)["selectedSwitches"] == [
            "filterCode:choice_atm,filterCode:freeshipping"
        ]


class TestParseSearchHtml:
    """_init_data_ extraction helper."""

    def test_parses_a_search_page(self):
        result = _parse_search_html(LD2450, "ld2450")

        assert result["content"].startswith('Search: "ld2450" | page 1 | 471 results\n\n1. 24G HLK-LD2450')
        assert result["content"].count("https://www.aliexpress.com/item/") == 5

    def test_returns_none_for_empty_html(self):
        assert _parse_search_html("<html></html>", "test") is None

    @pytest.mark.parametrize(
        "placeholder",
        [
            {
                "productId": "1005000000000001",
                "title": {},
                "prices": {},
            },
            {
                "productId": "1005000000000001",
                "title": {"displayTitle": "12345"},
                "prices": {"salePrice": {"formattedPrice": "$9.99"}},
            },
            {
                "productId": "1005000000000001",
                "title": {"displayTitle": "Challenge placeholder"},
                "prices": {"salePrice": {"formattedPrice": "$0.00"}},
            },
            {
                "productId": "1005000000000001",
                "title": {"displayTitle": "Challenge placeholder"},
                "prices": {"salePrice": {"formattedPrice": "Minimum order 100 pieces"}},
            },
            {
                "productId": "1005000000000001",
                "title": {"displayTitle": "Negative price shell"},
                "prices": {"salePrice": {"formattedPrice": "$-1.00"}},
            },
            {
                "productId": [],
                "title": {"displayTitle": "Wrong typed product"},
                "prices": {"salePrice": {"formattedPrice": "$9.99"}},
            },
            {
                "productId": {},
                "title": {"displayTitle": "Wrong typed product"},
                "prices": {"salePrice": {"formattedPrice": "$9.99"}},
            },
            [],
            "not-an-offer",
        ],
    )
    def test_rejects_placeholder_or_wrong_typed_item_lists(self, placeholder):
        html = _search_html([placeholder])

        assert _parse_search_html(html, "widget") is None
        assert extract_search_products(html, "https://www.aliexpress.com/w/wholesale-test.html") is None

    def test_valid_oversized_product_array_is_capped_before_formatting(self):
        products = [
            {
                "productId": str(1005000000000000 + index),
                "title": {"displayTitle": f"Bounded Widget {index}"},
                "prices": {"salePrice": {"formattedPrice": "$1.00"}},
            }
            for index in range(10_000)
        ]

        result = _parse_search_html(_search_html(products), "widget")

        assert result is not None
        assert result["content"].count("https://www.aliexpress.com/item/") == 60
        assert "Bounded Widget 59" in result["content"]
        assert "Bounded Widget 60" not in result["content"]
        assert len(result["content"]) <= 100_000

    def test_malformed_nested_fields_do_not_raise(self):
        product = {
            "productId": "1005000000000001",
            "title": {"displayTitle": "Bounded Widget"},
            "prices": {
                "salePrice": {"formattedPrice": "$1.00"},
                "originalPrice": [],
            },
            "evaluation": [],
            "trade": "bad",
        }

        result = _parse_search_html(_search_html([product]), "widget")

        assert result is not None
        assert "Bounded Widget" in result["content"]

    def test_null_fields_do_not_crash(self):
        # The API sends explicit JSON null for prices/evaluation/trade on some
        # listings; `.get("prices", {})` only defaults on absent keys.
        out = _format_search_product(1, {"title": None, "prices": None, "evaluation": None, "trade": None,
                                         "productId": "1005001234567890"})
        assert "1005001234567890" in out
        out = _format_search_product(2, {"title": {"displayTitle": "Widget"},
                                         "prices": {"salePrice": None, "originalPrice": None}, "productId": "9"})
        assert "Widget" in out


class _Recorded:
    """A recorded answer: its status, body, and optional final URL."""

    def __init__(self, text: str = "", status: int = 200, url: str = ""):
        self.status_code = status
        self.text = text
        self.url = url


class TestSearchAliexpress:
    """End-to-end search over wafer, answered with the recorded pages."""

    @pytest.fixture(autouse=True)
    def _reset_session(self):
        """Reset module-level session between tests."""
        search_mod._session = None
        yield
        search_mod._session = None

    @pytest.fixture(autouse=True)
    def _skip_rate_limit(self):
        with patch("fetchaller.aliexpress.search.aliexpress_search_limiter.wait", new_callable=AsyncMock):
            yield

    @staticmethod
    def _session(answer):
        session = AsyncMock()
        session.add_cookie = MagicMock()
        if isinstance(answer, BaseException):
            session.get = AsyncMock(side_effect=answer)
        elif isinstance(answer, list):
            session.get = AsyncMock(side_effect=answer)
        else:
            session.get = AsyncMock(return_value=answer)
        return session

    @pytest.mark.asyncio
    async def test_no_solver_returns_error(self):
        """No browser_solver → error."""
        result = await search_aliexpress("widget", browser_solver=None)
        assert "error" in result
        assert "browser solver" in result["error"]

    @pytest.mark.asyncio
    async def test_successful_search(self, gbp):
        session = self._session(_Recorded(LD2450))

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress("ld2450", browser_solver=MagicMock())

        assert result["content"].startswith('Search: "ld2450" | page 1 | 471 results')
        assert session.get.await_args.args[0] == LD2450_URL
        assert 0 < session.get.await_args.kwargs["timeout"] <= 180

    @pytest.mark.asyncio
    async def test_shopping_locale_is_pinned_before_every_search(self, gbp):
        # The site re-sets aep_usuc_f from the egress IP (a Frankfurt VPN exit
        # drew EUR and 19% VAT on 2026-10-31), so the pin goes on each request.
        session = self._session(_Recorded(LD2450))

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            for _ in range(2):
                assert "content" in await search_aliexpress("ld2450", browser_solver=MagicMock())

        assert session.add_cookie.call_count == 2
        cookie, url = session.add_cookie.call_args.args
        assert cookie.startswith("aep_usuc_f=site=glo&c_tp=GBP&region=GB&")
        assert url == LD2450_URL

    @pytest.mark.asyncio
    async def test_zero_result_counting_matches_is_an_error_when_fallback_also_unlisted(self, gbp):
        session = self._session(_Recorded(AS7343))

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress(
                "AS7343 spectral sensor module",
                sort="price_asc",
                min_price=3,
                max_price=15,
                browser_solver=MagicMock(),
            )

        requested_urls = [call.args[0] for call in session.get.await_args_list]
        assert requested_urls == [
            AS7343_URL,
            "https://www.aliexpress.com/w/wholesale-AS7343-spectral-sensor-module.html?page=1&minPrice=3&maxPrice=15",
        ]
        assert set(result) == {"error"}
        assert "counted 47 matching products" in result["error"]
        assert 'sort "default" or "orders"' in result["error"]

    @pytest.mark.asyncio
    async def test_price_asc_band_zero_result_falls_back_to_default_and_sorts_lowest_first(self, gbp):
        session = self._session([_Recorded(AS7343), _Recorded(LD2450)])

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress(
                "AS7343 spectral sensor module",
                sort="price_asc",
                min_price=3,
                max_price=15,
                browser_solver=MagicMock(),
            )

        requested_urls = [call.args[0] for call in session.get.await_args_list]
        assert requested_urls == [
            AS7343_URL,
            "https://www.aliexpress.com/w/wholesale-AS7343-spectral-sensor-module.html?page=1&minPrice=3&maxPrice=15",
        ]
        assert "content" in result
        content = result["content"]
        assert 'AliExpress returned no listings for sort "price_asc" with a price filter (while counting 47 matches)' in content
        assert "re-ordered locally by listed price (lowest first)" in content
        prices = [line.strip() for line in content.splitlines() if line.strip().startswith("Price: ")]
        assert prices[0].startswith("Price: £0.99")
        assert prices[-1] == "Price: £99.59"

    @pytest.mark.asyncio
    async def test_price_desc_band_zero_result_falls_back_and_sorts_highest_first(self, gbp):
        session = self._session([_Recorded(AS7343), _Recorded(LD2450)])

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress(
                "AS7343 spectral sensor module",
                sort="price_desc",
                min_price=3,
                max_price=15,
                browser_solver=MagicMock(),
            )

        assert "content" in result
        content = result["content"]
        assert 'sort "price_desc" with a price filter' in content
        assert "re-ordered locally by listed price (highest first)" in content
        prices = [line.strip() for line in content.splitlines() if line.strip().startswith("Price: ")]
        assert prices[0] == "Price: £99.59"
        assert prices[-1].startswith("Price: £0.99")

    @pytest.mark.asyncio
    async def test_orders_band_zero_result_falls_back_to_default_without_reordering(self, gbp):
        session = self._session([_Recorded(AS7343), _Recorded(LD2450)])

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress(
                "AS7343 spectral sensor module",
                sort="orders",
                min_price=3,
                max_price=15,
                browser_solver=MagicMock(),
            )

        assert "content" in result
        content = result["content"]
        assert 'AliExpress returned no listings for sort "orders" with a price filter (while counting 47 matches)' in content
        assert "re-ordered locally" not in content
        assert "\n\n1. 24G HLK-LD2450" in content

    @pytest.mark.asyncio
    async def test_fallback_empty_result_does_not_overwrite_counted_matches_error(self, gbp):
        # If the initial search counted 47 matches and the fallback returns 0,
        # keep the original error rather than falsely reporting "No products found."
        session = self._session([_Recorded(AS7343), _Recorded(CARLINKIT)])

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress(
                "AS7343 spectral sensor module",
                sort="price_asc",
                min_price=3,
                max_price=15,
                browser_solver=MagicMock(),
            )

        assert set(result) == {"error"}
        assert "counted 47 matching products" in result["error"]

    @pytest.mark.asyncio
    async def test_fallback_wafer_error_preserves_original_counted_matches_error(self, gbp):
        import wafer

        session = self._session([_Recorded(AS7343), wafer.WaferError("transient")])

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress(
                "AS7343 spectral sensor module",
                sort="price_asc",
                min_price=3,
                max_price=15,
                browser_solver=MagicMock(),
            )

        assert set(result) == {"error"}
        assert "counted 47 matching products" in result["error"]

    @pytest.mark.asyncio
    async def test_soft_404_redirect_reports_clear_error(self, gbp):
        session = self._session(_Recorded("<html><body>404</body></html>", status=200, url="https://www.aliexpress.com/s/error/404"))

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress("widget", browser_solver=MagicMock())

        assert result == {"error": "AliExpress search redirected to its 404 error page."}

    @pytest.mark.asyncio
    async def test_explicit_timeout_reaches_browser_capable_session(self, gbp):
        session = self._session(_Recorded(LD2450))

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress("ld2450", timeout=240, browser_solver=MagicMock())

        assert "content" in result
        assert 0 < session.get.await_args.kwargs["timeout"] <= 240

    @pytest.mark.asyncio
    async def test_limiter_wait_consumes_end_to_end_timeout(self, virtual_clock):
        async def delayed_wait():
            await asyncio.sleep(0.05)

        with patch(
            "fetchaller.aliexpress.search.aliexpress_search_limiter.wait",
            side_effect=delayed_wait,
        ):
            started = time.monotonic()
            result = await search_aliexpress(
                "widget",
                timeout=0.01,
                browser_solver=MagicMock(),
            )
            elapsed = time.monotonic() - started

        assert "timed out after 0.01s" in result["error"]
        assert elapsed == pytest.approx(0.01)

    @pytest.mark.asyncio
    async def test_search_uses_locale_scoped_cache_and_skips_errors(self, monkeypatch):
        from fetchaller.cache.response_cache import ResponseCache

        cache = ResponseCache()
        session = self._session([_Recorded(LD2450), _Recorded(LD2450), _Recorded(status=500)])

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            first = await search_aliexpress("ld2450", cache=cache, browser_solver=MagicMock())
            second = await search_aliexpress("ld2450", cache=cache, browser_solver=MagicMock())
            assert first == second
            assert session.get.await_count == 1

            # Switching shopping locale must not reuse a cached response from US/USD.
            monkeypatch.setenv("SHOPPING_COUNTRY", "GB")
            monkeypatch.setenv("SHOPPING_CURRENCY", "GBP")
            third = await search_aliexpress("ld2450", cache=cache, browser_solver=MagicMock())
            assert "content" in third
            assert session.get.await_count == 2

            # Errors must never be cached.
            err = await search_aliexpress("broken", cache=cache, browser_solver=MagicMock())
            assert "error" in err
            assert cache.size() == 2

    @pytest.mark.asyncio
    async def test_search_and_product_use_separate_rate_limiters(self):
        from fetchaller.ratelimit import aliexpress_limiter, aliexpress_search_limiter

        assert aliexpress_search_limiter is not aliexpress_limiter

    @pytest.mark.asyncio
    async def test_429_and_challenge_defer_search_limiter(self):
        import wafer

        with patch("fetchaller.aliexpress.search.aliexpress_search_limiter.defer") as defer_mock:
            with patch("fetchaller.aliexpress.search._get_session", return_value=self._session(_Recorded(status=429))):
                res = await search_aliexpress("widget", browser_solver=MagicMock())
            assert "429" in res["error"]
            defer_mock.assert_called_once_with(15.0)

            defer_mock.reset_mock()
            exc = wafer.ChallengeDetected("tmd", "https://www.aliexpress.com/", 403)
            with patch("fetchaller.aliexpress.search._get_session", return_value=self._session(exc)):
                res = await search_aliexpress("widget", browser_solver=MagicMock())
            assert "tmd" in res["error"]
            defer_mock.assert_called_once_with(15.0)

    @pytest.mark.asyncio
    async def test_synchronous_parse_is_inside_end_to_end_timeout(self, gbp, virtual_clock):
        session = self._session(_Recorded(LD2450))
        release = threading.Event()

        def slow_parse(*_args, **_kwargs):
            release.wait(5)
            return {"content": "too late"}

        try:
            with (
                patch("fetchaller.aliexpress.search._get_session", return_value=session),
                patch("fetchaller.aliexpress.search._parse_search_html", side_effect=slow_parse),
            ):
                started = time.monotonic()
                result = await search_aliexpress("ld2450", timeout=0.01, browser_solver=MagicMock())
                elapsed = time.monotonic() - started
        finally:
            release.set()

        assert "timed out after 0.01s" in result["error"]
        assert elapsed == pytest.approx(0.01)

    @pytest.mark.asyncio
    async def test_challenge_detected(self):
        """Wafer raises ChallengeDetected → error returned."""
        import wafer

        session = self._session(wafer.ChallengeDetected("cloudflare", "https://example.com", 403))

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress("widget", browser_solver=MagicMock())

        assert "error" in result
        assert "cloudflare" in result["error"]

    @pytest.mark.asyncio
    async def test_http_error(self):
        """HTTP 500 → error returned."""
        session = self._session(_Recorded(status=500))

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            result = await search_aliexpress("widget", browser_solver=MagicMock())

        assert "error" in result
        assert "500" in result["error"]

    @pytest.mark.asyncio
    async def test_limit_caps_rendered_items_after_sort_and_isolates_cache(self, gbp):
        from fetchaller.cache.response_cache import ResponseCache

        cache = ResponseCache()
        session = self._session([_Recorded(LD2450), _Recorded(LD2450)])

        with patch("fetchaller.aliexpress.search._get_session", return_value=session):
            res2 = await search_aliexpress("ld2450", limit=2, cache=cache, browser_solver=MagicMock())
            res2_cached = await search_aliexpress("ld2450", limit=2, cache=cache, browser_solver=MagicMock())
            res5 = await search_aliexpress("ld2450", limit=5, cache=cache, browser_solver=MagicMock())

        assert res2 == res2_cached
        assert session.get.await_count == 2
        assert res2["content"].count("https://www.aliexpress.com/item/") == 2
        assert "Showing 2 of 5 results on page 1 (pass limit=5 for all)." in res2["content"]
        # All 5 products on the page are still remembered as snapshots even when limit=2.
        assert get_recent_product_snapshot("1005006121923099") is not None
        assert res5["content"].count("https://www.aliexpress.com/item/") == 5
        assert "Showing 5 of 5" not in res5["content"]

        # Invalid limit values fail closed.
        assert "error" in await search_aliexpress("ld2450", limit=0, browser_solver=MagicMock())
        assert "error" in await search_aliexpress("ld2450", limit=61, browser_solver=MagicMock())
        assert "error" in await search_aliexpress("ld2450", limit=True, browser_solver=MagicMock())
