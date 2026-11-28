"""Offline tests for the multi-country shopping engine.

No network, no browser: `_browser` is faked, the clock is virtual, all state
lives in tmp_path. Covers country detection, deep links for every supported
store, currency-safe parsing, ranking, watches, budgets and crash-proofing.
"""

import json

import pytest

from actions import shopping_manager as sm


class FakeClock:
    def __init__(self, start=1_800_000_000.0):
        self.now = start

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += float(seconds)


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(sm, "time", c)
    return c


@pytest.fixture
def shop(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(sm, "WATCH_PATH", tmp_path / "watches.json")
    monkeypatch.setattr(sm, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(sm, "CONFIG_PATH", tmp_path / "shopping.json")
    monkeypatch.setattr(sm, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(sm, "_base_dir", lambda: tmp_path)
    monkeypatch.setattr(sm, "SITE_DELAY_S", 0)
    monkeypatch.setenv("JARVIS_PACE", "0")
    monkeypatch.setenv("JARVIS_SHOW_ME", "1")
    monkeypatch.delenv("JARVIS_COUNTRY", raising=False)
    return tmp_path


@pytest.fixture
def fake_browser(monkeypatch):
    calls = []

    def _fake(params, player=None):
        calls.append(dict(params))
        if params.get("action") == "get_text":
            return ("Super Laptop 16GB RAM 512GB SSD\nKSh 89,999.00\n"
                    "4.5 out of 5 stars 1,204 reviews\n"
                    "Budget Laptop 8GB RAM\nKSh 45,500\n"
                    "3.9 out of 5 stars 87 reviews\n")
        return "opened"

    monkeypatch.setattr(sm, "_browser", _fake)
    return calls


# ── Country detection ──────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("KE", "KE"), ("ke", "KE"), ("Kenya", "KE"), ("kenya", "KE"),
    ("South Africa", "ZA"), ("nigeria", "NG"), ("United Kingdom", "GB"),
    ("", ""), ("Atlantis", "")])
def test_normalize_country(raw, expected):
    assert sm.normalize_country(raw) == expected


def test_detect_country_from_env():
    assert sm.detect_country({"JARVIS_COUNTRY": "Kenya"}, "") == "KE"


def test_detect_country_from_timezone():
    assert sm.detect_country({}, "Africa/Nairobi") == "KE"
    assert sm.detect_country({}, "Europe/London") == "GB"
    assert sm.detect_country({}, "Asia/Kolkata") == "IN"


def test_detect_country_defaults_to_us():
    assert sm.detect_country({}, "Mars/Olympus") == "US"


def test_every_country_has_currency_and_stores():
    for code, meta in sm.COUNTRIES.items():
        assert len(code) == 2
        assert meta["currency"] and meta["local"] and meta["amazon"]


def test_kenya_has_local_stores():
    assert "jumia" in sm.COUNTRIES["KE"]["local"]
    assert sm.COUNTRIES["KE"]["currency"] == "KES"


def test_sites_for_includes_global_and_local():
    sites = sm.sites_for("KE")
    assert "amazon" in sites and "jumia" in sites


def test_sites_for_local_only():
    sites = sm.sites_for("KE", include_global=False)
    assert "amazon" not in sites and "jumia" in sites


def test_sites_are_deduplicated():
    sites = sm.sites_for("KE")
    assert len(sites) == len(set(sites))


# ── Currency ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("KSh", "KES"), ("ksh", "KES"), ("KES", "KES"), ("$", "USD"),
    ("£", "GBP"), ("euro", "EUR"), ("naira", "NGN"), ("rand", "ZAR")])
def test_currency_aliases(raw, expected):
    assert sm.normalize_currency(raw) == expected


def test_unknown_currency_falls_back():
    assert sm.normalize_currency("banana", "USD") == "USD"


# ── Query building ─────────────────────────────────────────────────────────

def test_build_query_defaults(shop):
    q = sm.build_query({"query": "laptop", "country": "KE"})
    assert q["country"] == "KE" and q["currency"] == "KES"
    assert "jumia" in q["sites"]


def test_build_query_explicit_currency_wins(shop):
    q = sm.build_query({"query": "x", "country": "KE", "currency": "USD"})
    assert q["currency"] == "USD"


def test_build_query_clamps_limit(shop):
    assert sm.build_query({"query": "x", "limit": 999})["limit"] == 40
    assert sm.build_query({"query": "x", "limit": 0})["limit"] == 1


def test_build_query_bad_numbers_are_safe(shop):
    q = sm.build_query({"query": "x", "max_price": "abc", "min_rating": "zz"})
    assert q["max_price"] == 0 and q["min_rating"] == 0


def test_build_query_unknown_sort_defaults(shop):
    assert sm.build_query({"query": "x", "sort": "chaos"})["sort"] == "best"


def test_site_subset_respected(shop):
    q = sm.build_query({"query": "x", "country": "KE", "sites": "jumia,amazon"})
    assert q["sites"] == ["jumia", "amazon"]


def test_unknown_sites_fall_back_to_available(shop):
    q = sm.build_query({"query": "x", "country": "KE", "sites": "nosuchstore"})
    assert q["sites"]


def test_site_cap(shop):
    q = sm.build_query({"query": "x", "sites": "all"})
    assert len(q["sites"]) <= sm.MAX_SITES


def test_prefs_from_config(shop):
    (shop / "shopping.json").write_text(json.dumps(
        {"country": "IN", "currency": "INR", "max_price": 5000}))
    prefs = sm.load_prefs()
    assert prefs["country"] == "IN" and prefs["currency"] == "INR"
    q = sm.build_query({"query": "phone"}, prefs)
    assert q["max_price"] == 5000 and "flipkart" in q["sites"]


def test_corrupt_prefs_are_ignored(shop):
    (shop / "shopping.json").write_text("{bad json")
    assert sm.load_prefs()["country"]


# ── Deep links ─────────────────────────────────────────────────────────────

def test_amazon_uses_country_domain():
    q = sm.build_query({"query": "laptop", "country": "GB"}, {})
    assert "amazon.co.uk" in sm.build_url("amazon", q)
    q = sm.build_query({"query": "laptop", "country": "IN"}, {})
    assert "amazon.in" in sm.build_url("amazon", q)


def test_ebay_uses_country_domain():
    q = sm.build_query({"query": "camera", "country": "DE"}, {})
    assert "ebay.de" in sm.build_url("ebay", q)


def test_jumia_uses_country_tld():
    q = sm.build_query({"query": "phone", "country": "KE"}, {})
    assert "jumia.co.ke" in sm.build_url("jumia", q)
    q = sm.build_query({"query": "phone", "country": "NG"}, {})
    assert "jumia.com.ng" in sm.build_url("jumia", q)


def test_every_supported_site_builds_a_url():
    q = sm.build_query({"query": "test item", "country": "KE"}, {})
    for code in sm.COUNTRIES:
        cq = dict(q, country=code)
        for site in sm.sites_for(code):
            url = sm.build_url(site, cq)
            assert url.startswith("https://"), f"{code}/{site} produced {url!r}"
            assert "test+item" in url or "test%20item" in url


def test_url_encodes_special_characters():
    q = sm.build_query({"query": "men's shoes & boots", "country": "US"}, {})
    url = sm.build_url("amazon", q)
    assert " " not in url and "&boot" not in url


def test_empty_query_builds_no_url():
    assert sm.build_url("amazon", {"query": "", "country": "US"}) == ""


def test_unknown_site_builds_no_url():
    assert sm.build_url("nosuchshop", {"query": "x", "country": "US"}) == ""


def test_all_urls_skips_unknown():
    q = {"query": "x", "country": "KE", "sites": ["amazon", "bogus", "jumia"]}
    urls = sm.all_urls(q)
    assert set(urls) == {"amazon", "jumia"}


# ── Parsing ────────────────────────────────────────────────────────────────

def test_parse_ksh_prices():
    text = "Laptop\nKSh 89,999.00\nPhone KSh 45,500\n"
    assert sm.parse_prices(text, "KES") == [89999.0, 45500.0]


def test_parse_usd_prices():
    assert sm.parse_prices("Item $1,299.99 and $19.50", "USD") == [1299.99, 19.5]


def test_parse_does_not_mix_currencies():
    text = "Local KSh 5,000 imported $200"
    assert sm.parse_prices(text, "KES") == [5000.0]
    assert sm.parse_prices(text, "USD") == [200.0]


def test_parse_unknown_currency_returns_empty():
    assert sm.parse_prices("$100", "XYZ") == []


def test_parse_empty_text():
    assert sm.parse_prices("", "USD") == []


def test_detect_currencies_present():
    found = sm.detect_currency_in("KSh 5,000 or $200")
    assert "KES" in found and "USD" in found


@pytest.mark.parametrize("text,expected", [
    ("4.5 out of 5 stars", 4.5), ("rated 3.9/5", 3.9), ("no rating", 0.0)])
def test_parse_rating(text, expected):
    assert sm.parse_rating(text) == expected


def test_parse_reviews():
    assert sm.parse_reviews("1,204 ratings") == 1204
    assert sm.parse_reviews("nothing") == 0


def test_extract_products_pairs_title_and_price():
    text = ("Gaming Laptop RTX 4060 16GB\nKSh 129,999\n"
            "4.6 out of 5 stars 320 reviews\n")
    items = sm.extract_products(text, "jumia", "KES")
    assert len(items) == 1
    assert items[0]["price"] == 129999
    assert "Gaming Laptop" in items[0]["title"]
    assert items[0]["rating"] == 4.6
    assert items[0]["site"] == "jumia"


def test_extract_deduplicates():
    text = "Same Product Name Here\nKSh 1,000\nSame Product Name Here\nKSh 1,000\n"
    assert len(sm.extract_products(text, "x", "KES")) == 1


def test_extract_respects_limit():
    text = "".join(f"Product number {i} long enough\nKSh {1000 + i}\n" for i in range(20))
    assert len(sm.extract_products(text, "x", "KES", limit=5)) == 5


def test_extract_ignores_priceless_text():
    assert sm.extract_products("just words no prices", "x", "KES") == []


def test_extract_wrong_currency_yields_nothing():
    assert sm.extract_products("Item title long\n$99", "x", "KES") == []


# ── Ranking ───────────────────────────────────────────────────────────────

def _p(title, price, rating=0.0, reviews=0, currency="KES"):
    return {"title": title, "price": price, "rating": rating, "reviews": reviews,
            "currency": currency, "site": "test"}


def test_rank_by_price():
    items = [_p("expensive", 900), _p("cheap", 100)]
    ranked = sm.rank_products(items, {"sort": "price"})
    assert ranked[0]["title"] == "cheap"


def test_rank_by_price_desc():
    items = [_p("expensive", 900), _p("cheap", 100)]
    assert sm.rank_products(items, {"sort": "price_desc"})[0]["title"] == "expensive"


def test_rank_by_rating():
    items = [_p("bad", 100, 2.0), _p("good", 500, 4.9)]
    assert sm.rank_products(items, {"sort": "rating"})[0]["title"] == "good"


def test_max_price_filters():
    items = [_p("over", 9000), _p("under", 100)]
    ranked = sm.rank_products(items, {"max_price": 1000})
    assert [p["title"] for p in ranked] == ["under"]


def test_min_rating_keeps_unrated():
    items = [_p("rated low", 100, 2.0), _p("unrated", 200, 0.0)]
    ranked = sm.rank_products(items, {"min_rating": 4.0})
    assert [p["title"] for p in ranked] == ["unrated"]


def test_query_terms_boost_relevance():
    items = [_p("Wireless Mouse", 100), _p("Keyboard", 100)]
    ranked = sm.rank_products(items, {"query": "wireless mouse"})
    assert ranked[0]["title"] == "Wireless Mouse"


def test_rank_limit():
    items = [_p(f"item {i}", 100 + i) for i in range(20)]
    assert len(sm.rank_products(items, {"limit": 3})) == 3


def test_group_by_currency():
    items = [_p("a", 1, currency="KES"), _p("b", 2, currency="USD")]
    groups = sm.group_by_currency(items)
    assert set(groups) == {"KES", "USD"}


def test_format_warns_about_mixed_currencies():
    out = sm.format_products([_p("a", 1, currency="KES"), _p("b", 2, currency="USD")])
    assert "no exchange rate" in out.lower()


def test_format_single_currency_has_no_warning():
    out = sm.format_products([_p("a", 1000)])
    assert "Multiple currencies" not in out


def test_format_empty():
    assert "No products" in sm.format_products([])


def test_cross_border_note(shop, monkeypatch):
    monkeypatch.setattr(sm, "load_prefs", lambda *a, **k: {"country": "KE"})
    note = sm.cross_border_note({"country": "US"})
    assert "import duty" in note
    assert sm.cross_border_note({"country": "KE"}) == ""


# ── Watches & budget ───────────────────────────────────────────────────────

def test_watch_add_and_list(shop):
    store = sm.WatchStore()
    w = store.add({"query": "laptop", "country": "KE", "currency": "KES",
                   "sites": ["jumia"]}, target=50000)
    assert w["id"]
    assert sm.WatchStore().get(w["id"])["target"] == 50000


def test_watch_remove(shop):
    store = sm.WatchStore()
    w = store.add({"query": "x"}, 0)
    assert store.remove(w["id"]) is True
    assert store.remove(w["id"]) is False


def test_watch_record_detects_drop(shop):
    store = sm.WatchStore()
    w = store.add({"query": "x"}, 900)
    assert store.record(w["id"], 1000)["dropped"] is False
    res = store.record(w["id"], 800)
    assert res["dropped"] is True and res["target_hit"] is True


def test_watch_record_unknown_id(shop):
    assert sm.WatchStore().record("nope", 1) == {}


def test_watch_history_capped(shop):
    store = sm.WatchStore()
    w = store.add({"query": "x"}, 0)
    for i in range(50):
        store.record(w["id"], 1000 - i)
    assert len(store.get(w["id"])["history"]) <= 30


def test_budget_daily_cap(shop, clock):
    budget = sm.SearchBudget()
    for _ in range(sm.DAILY_SEARCH_CAP):
        budget.record()
    ok, why = budget.check()
    assert ok is False and "cap" in why.lower()


def test_budget_interval(shop, clock):
    budget = sm.SearchBudget()
    budget.record()
    ok, why = budget.check()
    assert ok is False and "seconds" in why
    clock.sleep(5)
    assert budget.check()[0] is True


def test_budget_resets_next_day(shop, clock):
    budget = sm.SearchBudget()
    for _ in range(sm.DAILY_SEARCH_CAP):
        budget.record()
    clock.sleep(86400)
    assert budget.check()[0] is True


# ── Live ops (faked browser) ───────────────────────────────────────────────

def test_search_site_opens_visible_browser(shop, fake_browser):
    q = sm.build_query({"query": "laptop", "country": "KE"}, {})
    items = sm.op_search_site("jumia", q, delay=0)
    assert items
    assert all(c["headless"] is False for c in fake_browser)
    assert any("jumia" in str(c.get("url", "")) for c in fake_browser)


def test_compare_aggregates_sites(shop, fake_browser):
    q = sm.build_query({"query": "laptop", "country": "KE",
                        "sites": "jumia,kilimall"}, {})
    items, urls, notes = sm.op_compare(q, delay=0)
    assert len(urls) == 2
    assert items and len(notes) == 2


def test_compare_survives_site_failure(shop, monkeypatch):
    def boom(site, q, n=None, delay=None):
        raise RuntimeError("site down")
    monkeypatch.setattr(sm, "op_search_site", boom)
    q = sm.build_query({"query": "x", "sites": "amazon,jumia"}, {})
    items, urls, notes = sm.op_compare(q, delay=0)
    assert items == [] and all("failed" in n for n in notes)


def test_unreadable_page_returns_empty(shop, monkeypatch):
    monkeypatch.setattr(sm, "_browser",
                        lambda p, player=None: "Could not extract text")
    q = sm.build_query({"query": "x"}, {})
    assert sm.op_search_site("amazon", q, delay=0) == []


# ── Dispatcher ────────────────────────────────────────────────────────────

def test_help(shop):
    assert "Shopping Manager" in sm.shopping_manager({"action": "help"})


def test_countries_listing(shop):
    out = sm.shopping_manager({"action": "countries"})
    assert "Kenya" in out and "Jumia" in out.replace("jumia", "Jumia")


def test_country_status(shop, monkeypatch):
    monkeypatch.setenv("JARVIS_COUNTRY", "KE")
    out = sm.shopping_manager({"action": "country"})
    assert "Kenya" in out and "KES" in out


def test_links_needs_no_browser(shop, fake_browser):
    out = sm.shopping_manager({"action": "links", "query": "laptop", "country": "KE"})
    assert "jumia.co.ke" in out
    assert fake_browser == []


def test_search_returns_ranked_products(shop, fake_browser):
    out = sm.shopping_manager({"action": "search", "query": "laptop",
                               "country": "KE", "sites": "jumia"})
    assert "KES" in out and "Laptop" in out


def test_compare_action(shop, fake_browser):
    out = sm.shopping_manager({"action": "compare", "query": "laptop",
                               "country": "KE", "sites": "jumia,kilimall"})
    assert "Laptop" in out


def test_missing_query_is_friendly(shop):
    out = sm.shopping_manager({"action": "search"})
    assert "What should I shop for" in out


def test_watch_and_unwatch_flow(shop):
    out = sm.shopping_manager({"action": "watch", "query": "tv", "target": "30000",
                               "country": "KE"})
    assert "Watching" in out
    listing = sm.shopping_manager({"action": "watches"})
    assert "tv" in listing
    wid = sm.WatchStore().list()[0]["id"]
    assert "Removed" in sm.shopping_manager({"action": "unwatch", "id": wid})


def test_unwatch_without_id(shop):
    assert "Which watch" in sm.shopping_manager({"action": "unwatch"})


def test_check_watches_with_no_watches(shop):
    assert "No watches" in sm.shopping_manager({"action": "check_watches"})


def test_check_watches_reports_prices(shop, fake_browser):
    sm.shopping_manager({"action": "watch", "query": "laptop", "target": "999999",
                         "country": "KE", "sites": "jumia"})
    out = sm.shopping_manager({"action": "check_watches"})
    assert "KES" in out


def test_cart_requires_confirmation(shop, fake_browser):
    out = sm.shopping_manager({"action": "cart", "url": "https://example.com/p"})
    assert "confirm" in out.lower()
    assert fake_browser == []


def test_cart_never_pays(shop, fake_browser):
    out = sm.shopping_manager({"action": "cart", "url": "https://example.com/p",
                               "confirm": sm.CONFIRM_TEXT})
    assert "do not pay" in out.lower() or "never pay" in out.lower()


def test_cart_rejects_bad_url(shop):
    assert "full product URL" in sm.shopping_manager({"action": "cart", "url": "ftp://x"})


def test_open_rejects_bad_url(shop):
    assert "full product URL" in sm.shopping_manager({"action": "open", "url": "x"})


def test_report_saves_file(shop, fake_browser):
    out = sm.shopping_manager({"action": "report", "query": "laptop",
                               "country": "KE", "sites": "jumia", "save": "true"})
    assert "Report saved" in out
    assert list((shop / "reports").glob("shopping-*.md"))


def test_report_without_save(shop, fake_browser):
    out = sm.shopping_manager({"action": "report", "query": "laptop",
                               "country": "KE", "sites": "jumia"})
    assert "# Shopping report" in out


def test_budget_blocks_dispatcher(shop, fake_browser, clock):
    budget = sm.SearchBudget()
    for _ in range(sm.DAILY_SEARCH_CAP):
        budget.record()
    out = sm.shopping_manager({"action": "search", "query": "x"})
    assert "cap" in out.lower()


def test_unknown_action(shop):
    assert "Unknown shopping action" in sm.shopping_manager({"action": "wat"})


def test_dispatcher_never_raises(shop, monkeypatch):
    monkeypatch.setattr(sm, "build_query", lambda *a, **k: 1 / 0)
    out = sm.shopping_manager({"action": "search", "query": "x"})
    assert isinstance(out, str) and out


def test_no_prices_claimed_when_none_found(shop, monkeypatch):
    monkeypatch.setattr(sm, "_browser", lambda p, player=None: "")
    out = sm.shopping_manager({"action": "search", "query": "x", "sites": "jumia"})
    assert "No products" in out
