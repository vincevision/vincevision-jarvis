"""
Shopping Manager for JARVIS — every platform, home country or abroad
────────────────────────────────────────────────────────────────────
One command searches Amazon and eBay **plus the local stores of whichever
country you're in** (or any country you name), then ranks what it finds.

  search / compare / links   — one site, all sites, or instant deep links
  best / deals               — ranked picks, price-drop watches
  watch / watches / check_watches / unwatch
  country / countries        — where am I shopping, and what's supported
  open / cart                — open a product on screen; cart needs CONFIRM
  report                     — markdown comparison (save=true → reports/)

Everything runs through core/visible.py so the browser opens **on screen** and
each step is narrated, and the dispatcher is wrapped in core/safe_run.safe_tool
so a site failure can never crash the session.

Honest limits
─────────────
• Deep links follow each site's published URL pattern and are unit-tested
  offline; they were not verified against the live sites from the build sandbox.
• Text parsing is best-effort and locale-aware for the currencies listed here.
• **No FX rates are invented.** Prices from different currencies are never
  silently added or compared — cross-currency results are grouped and labelled.
• JARVIS never pays. Checkout stops at the cart and hands over to you.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path

from core.safe_run import safe_tool
from core.visible import Narrator, visible

CONFIRM_TEXT = "SHOP CONFIRMED"
WATCH_PATH = Path("memory") / "shopping_watches.json"
STATE_PATH = Path("memory") / "shopping_state.json"
CONFIG_PATH = Path("config") / "shopping.json"
REPORT_DIR = Path("reports")

MAX_SITES = 8
DAILY_SEARCH_CAP = 80
MIN_SEARCH_INTERVAL_S = 2
SITE_DELAY_S = 3.5

# ── Country registry: currency + the stores people actually use there ──────

COUNTRIES = {
    "KE": {"name": "Kenya", "currency": "KES", "symbol": "KSh",
           "local": ("jumia", "kilimall", "avechi", "carrefour"),
           "amazon": "amazon.com", "ebay": "ebay.com"},
    "NG": {"name": "Nigeria", "currency": "NGN", "symbol": "₦",
           "local": ("jumia", "konga", "slot"),
           "amazon": "amazon.com", "ebay": "ebay.com"},
    "ZA": {"name": "South Africa", "currency": "ZAR", "symbol": "R",
           "local": ("takealot", "makro", "incredible"),
           "amazon": "amazon.co.za", "ebay": "ebay.com"},
    "GH": {"name": "Ghana", "currency": "GHS", "symbol": "GH₵",
           "local": ("jumia", "tonaton"),
           "amazon": "amazon.com", "ebay": "ebay.com"},
    "TZ": {"name": "Tanzania", "currency": "TZS", "symbol": "TSh",
           "local": ("jumia", "kikuu"),
           "amazon": "amazon.com", "ebay": "ebay.com"},
    "UG": {"name": "Uganda", "currency": "UGX", "symbol": "USh",
           "local": ("jumia", "kikuu"),
           "amazon": "amazon.com", "ebay": "ebay.com"},
    "EG": {"name": "Egypt", "currency": "EGP", "symbol": "E£",
           "local": ("jumia", "noon"),
           "amazon": "amazon.eg", "ebay": "ebay.com"},
    "US": {"name": "United States", "currency": "USD", "symbol": "$",
           "local": ("walmart", "bestbuy", "target", "newegg"),
           "amazon": "amazon.com", "ebay": "ebay.com"},
    "GB": {"name": "United Kingdom", "currency": "GBP", "symbol": "£",
           "local": ("argos", "currys", "johnlewis"),
           "amazon": "amazon.co.uk", "ebay": "ebay.co.uk"},
    "DE": {"name": "Germany", "currency": "EUR", "symbol": "€",
           "local": ("otto", "mediamarkt"),
           "amazon": "amazon.de", "ebay": "ebay.de"},
    "FR": {"name": "France", "currency": "EUR", "symbol": "€",
           "local": ("fnac", "cdiscount"),
           "amazon": "amazon.fr", "ebay": "ebay.fr"},
    "IN": {"name": "India", "currency": "INR", "symbol": "₹",
           "local": ("flipkart", "croma", "myntra"),
           "amazon": "amazon.in", "ebay": "ebay.com"},
    "AE": {"name": "United Arab Emirates", "currency": "AED", "symbol": "AED",
           "local": ("noon", "carrefouruae", "sharafdg"),
           "amazon": "amazon.ae", "ebay": "ebay.com"},
    "CA": {"name": "Canada", "currency": "CAD", "symbol": "C$",
           "local": ("bestbuyca", "canadiantire"),
           "amazon": "amazon.ca", "ebay": "ebay.ca"},
    "AU": {"name": "Australia", "currency": "AUD", "symbol": "A$",
           "local": ("jbhifi", "kogan", "bigw"),
           "amazon": "amazon.com.au", "ebay": "ebay.com.au"},
}

GLOBAL_SITES = ("amazon", "ebay", "aliexpress", "etsy")

# Timezone hints let a fresh clone guess its country without asking.
_TZ_COUNTRY = {
    "nairobi": "KE", "lagos": "NG", "johannesburg": "ZA", "accra": "GH",
    "dar_es_salaam": "TZ", "kampala": "UG", "cairo": "EG", "dubai": "AE",
    "london": "GB", "berlin": "DE", "paris": "FR", "kolkata": "IN",
    "calcutta": "IN", "toronto": "CA", "sydney": "AU", "new_york": "US",
    "los_angeles": "US", "chicago": "US",
}

CURRENCY_ALIASES = {
    "KSH": "KES", "KES": "KES", "SH": "KES", "SHILLING": "KES",
    "NGN": "NGN", "NAIRA": "NGN", "ZAR": "ZAR", "RAND": "ZAR",
    "USD": "USD", "DOLLAR": "USD", "DOLLARS": "USD", "$": "USD",
    "GBP": "GBP", "POUND": "GBP", "£": "GBP", "EUR": "EUR", "EURO": "EUR",
    "€": "EUR", "INR": "INR", "RUPEE": "INR", "₹": "INR", "AED": "AED",
    "GHS": "GHS", "CEDI": "GHS", "CAD": "CAD", "AUD": "AUD",
    "EGP": "EGP", "UGX": "UGX", "TZS": "TZS",
}


def _base_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _browser(params: dict, player=None) -> str:
    from actions.browser_control import browser_control
    return browser_control(parameters=visible(params), player=player)


def normalize_currency(raw: str, default: str = "USD") -> str:
    key = str(raw or "").strip().upper()
    return CURRENCY_ALIASES.get(key, key if len(key) == 3 and key.isalpha() else default)


def normalize_country(raw) -> str:
    """'kenya', 'ke', 'Kenya (KE)' → 'KE'. Unknown → '' (caller decides)."""
    v = str(raw or "").strip()
    if not v:
        return ""
    up = v.upper()
    if up in COUNTRIES:
        return up
    low = v.lower()
    for code, meta in COUNTRIES.items():
        if meta["name"].lower() == low or low in meta["name"].lower():
            return code
    return ""


def detect_country(env: dict | None = None, tz_name: str = "") -> str:
    """Best-effort home country: explicit env → timezone → US default."""
    import os
    e = env if env is not None else os.environ
    explicit = normalize_country(e.get("JARVIS_COUNTRY", ""))
    if explicit:
        return explicit
    zone = str(tz_name or e.get("TZ", "")).lower()
    if not zone:
        try:
            link = Path("/etc/localtime")
            if link.is_symlink():
                zone = str(link.resolve()).lower()
        except OSError:
            zone = ""
    for hint, code in _TZ_COUNTRY.items():
        if hint in zone:
            return code
    return "US"


def load_prefs(path=None, env: dict | None = None) -> dict:
    cfg = {"country": "", "currency": "", "sites": [], "max_price": 0,
           "min_rating": 0.0, "include_global": True}
    p = Path(path) if path else _base_dir() / CONFIG_PATH
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if k in cfg})
    except Exception:
        pass
    if not cfg["country"]:
        cfg["country"] = detect_country(env)
    if not cfg["currency"]:
        cfg["currency"] = COUNTRIES.get(cfg["country"], COUNTRIES["US"])["currency"]
    return cfg


def sites_for(country: str, include_global: bool = True) -> list[str]:
    meta = COUNTRIES.get(country, COUNTRIES["US"])
    out = list(meta["local"])
    if include_global:
        out = list(GLOBAL_SITES) + out
    seen, uniq = set(), []
    for s in out:
        if s not in seen:
            seen.add(s)
            uniq.append(s)
    return uniq


def _site_list(raw, country: str, include_global: bool = True) -> list[str]:
    available = sites_for(country, include_global)
    if not raw:
        return available[:MAX_SITES]
    if isinstance(raw, str):
        wanted = [x.strip().lower() for x in re.split(r"[,\s]+", raw) if x.strip()]
    else:
        wanted = [str(x).strip().lower() for x in raw]
    if "all" in wanted:
        return available[:MAX_SITES]
    out = [s for s in wanted if s in available]
    return (out or available)[:MAX_SITES]


def build_query(params: dict, prefs: dict | None = None) -> dict:
    p = params or {}
    prefs = prefs if prefs is not None else load_prefs()
    query = str(p.get("query") or p.get("product") or p.get("item") or "").strip()
    asked_country = normalize_country(p.get("country"))
    country = asked_country or prefs.get("country") or "US"
    home_currency = COUNTRIES.get(country, COUNTRIES["US"])["currency"]
    if p.get("currency"):
        currency = normalize_currency(p["currency"], home_currency)
    elif asked_country:
        # Shopping abroad switches currency with the country.
        currency = home_currency
    else:
        currency = normalize_currency(prefs.get("currency"), home_currency)
    try:
        max_price = float(p.get("max_price") or prefs.get("max_price") or 0)
    except (TypeError, ValueError):
        max_price = 0.0
    try:
        min_rating = float(p.get("min_rating") or prefs.get("min_rating") or 0)
    except (TypeError, ValueError):
        min_rating = 0.0
    try:
        limit = int(p.get("limit", 10))
    except (TypeError, ValueError):
        limit = 10
    sort = str(p.get("sort", "best")).lower().strip()
    if sort not in ("best", "price", "price_desc", "rating"):
        sort = "best"
    return {
        "query": query, "country": country, "currency": currency,
        "max_price": max(0.0, max_price), "min_rating": max(0.0, min(min_rating, 5.0)),
        "limit": max(1, min(limit, 40)), "sort": sort,
        "sites": _site_list(p.get("sites") or p.get("site"), country,
                            bool(p.get("include_global", prefs.get("include_global", True)))),
        "local_only": bool(p.get("local_only", False)),
    }


# ── Deep links ──────────────────────────────────────────────────────────────

def _q(text: str) -> str:
    from urllib.parse import quote_plus
    return quote_plus(str(text or "").strip())


def build_url(site: str, q: dict) -> str:
    """Published search-URL patterns. Offline-tested, not live-verified."""
    site = str(site or "").lower().strip()
    term = _q(q.get("query", ""))
    country = q.get("country", "US")
    meta = COUNTRIES.get(country, COUNTRIES["US"])
    if not term:
        return ""

    if site == "amazon":
        return f"https://www.{meta['amazon']}/s?k={term}"
    if site == "ebay":
        return f"https://www.{meta['ebay']}/sch/i.html?_nkw={term}"
    if site == "aliexpress":
        return f"https://www.aliexpress.com/wholesale?SearchText={term}"
    if site == "etsy":
        return f"https://www.etsy.com/search?q={term}"

    patterns = {
        "jumia": "https://www.jumia.{tld}/catalog/?q={t}",
        "kilimall": "https://www.kilimall.co.ke/search?q={t}",
        "avechi": "https://avechi.com/?s={t}&post_type=product",
        "carrefour": "https://www.carrefour.ke/mafken/en/search?keyword={t}",
        "konga": "https://www.konga.com/search?search={t}",
        "slot": "https://slot.ng/catalogsearch/result/?q={t}",
        "takealot": "https://www.takealot.com/all?qsearch={t}",
        "makro": "https://www.makro.co.za/search/?text={t}",
        "incredible": "https://www.incredible.co.za/catalogsearch/result/?q={t}",
        "tonaton": "https://tonaton.com/c_all?q={t}",
        "kikuu": "https://www.kikuu.com/search?keyword={t}",
        "noon": "https://www.noon.com/search/?q={t}",
        "walmart": "https://www.walmart.com/search?q={t}",
        "bestbuy": "https://www.bestbuy.com/site/searchpage.jsp?st={t}",
        "bestbuyca": "https://www.bestbuy.ca/en-ca/search?search={t}",
        "target": "https://www.target.com/s?searchTerm={t}",
        "newegg": "https://www.newegg.com/p/pl?d={t}",
        "argos": "https://www.argos.co.uk/search/{t}/",
        "currys": "https://www.currys.co.uk/search?q={t}",
        "johnlewis": "https://www.johnlewis.com/search?search-term={t}",
        "otto": "https://www.otto.de/suche/{t}/",
        "mediamarkt": "https://www.mediamarkt.de/de/search.html?query={t}",
        "fnac": "https://www.fnac.com/SearchResult/ResultList.aspx?Search={t}",
        "cdiscount": "https://www.cdiscount.com/search/10/{t}.html",
        "flipkart": "https://www.flipkart.com/search?q={t}",
        "croma": "https://www.croma.com/searchB?q={t}",
        "myntra": "https://www.myntra.com/{t}",
        "carrefouruae": "https://www.carrefouruae.com/mafuae/en/search?keyword={t}",
        "sharafdg": "https://sharafdg.com/search/?q={t}",
        "canadiantire": "https://www.canadiantire.ca/en/search-results.html?q={t}",
        "jbhifi": "https://www.jbhifi.com.au/search?query={t}",
        "kogan": "https://www.kogan.com/au/shop/?q={t}",
        "bigw": "https://www.bigw.com.au/search?text={t}",
    }
    tpl = patterns.get(site)
    if not tpl:
        return ""
    tld = {"KE": "co.ke", "NG": "com.ng", "GH": "com.gh", "EG": "com.eg",
           "TZ": "co.tz", "UG": "co.ug"}.get(country, "com")
    return tpl.format(t=term, tld=tld)


def all_urls(q: dict) -> dict:
    out = {}
    for site in q.get("sites", []):
        url = build_url(site, q)
        if url:
            out[site] = url
    return out


# ── Price / product parsing ────────────────────────────────────────────────

_SYMBOLS = {
    "KES": r"(?:KSh|KES|Ksh|Kshs)\s*", "NGN": r"(?:₦|NGN)\s*",
    "ZAR": r"(?:ZAR|R)\s*", "USD": r"(?:US\$|USD|\$)\s*",
    "GBP": r"(?:GBP|£)\s*", "EUR": r"(?:EUR|€)\s*",
    "INR": r"(?:₹|INR|Rs\.?)\s*", "AED": r"(?:AED|Dhs?\.?)\s*",
    "GHS": r"(?:GH₵|GHS|₵)\s*", "CAD": r"(?:C\$|CAD)\s*",
    "AUD": r"(?:A\$|AUD)\s*", "EGP": r"(?:E£|EGP)\s*",
    "UGX": r"(?:USh|UGX)\s*", "TZS": r"(?:TSh|TZS)\s*",
}
_NUM = r"(\d{1,3}(?:[,\s]\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"


def parse_prices(text: str, currency: str = "USD") -> list[float]:
    """Pull prices for one currency. Never mixes currencies."""
    sym = _SYMBOLS.get(currency)
    if not sym or not text:
        return []
    out = []
    for m in re.finditer(sym + _NUM, str(text), re.IGNORECASE):
        raw = m.group(1).replace(",", "").replace(" ", "")
        try:
            value = float(raw)
        except ValueError:
            continue
        if 0 < value < 100_000_000:
            out.append(value)
    return out


def detect_currency_in(text: str) -> list[str]:
    """Which currencies appear in this text? Used to warn about mixing."""
    found = []
    for cur, sym in _SYMBOLS.items():
        if re.search(sym + _NUM, str(text or ""), re.IGNORECASE):
            found.append(cur)
    return found


def parse_rating(text: str) -> float:
    m = re.search(r"(\d(?:\.\d)?)\s*(?:out of\s*5|/\s*5|stars?)", str(text), re.I)
    if m:
        try:
            return max(0.0, min(5.0, float(m.group(1))))
        except ValueError:
            return 0.0
    return 0.0


def parse_reviews(text: str) -> int:
    m = re.search(r"([\d,]+)\s*(?:reviews?|ratings?|customer reviews)", str(text), re.I)
    if m:
        try:
            return int(m.group(1).replace(",", ""))
        except ValueError:
            return 0
    return 0


def _clean_title(line: str) -> str:
    line = re.sub(r"\s+", " ", str(line)).strip(" -•|\t")
    return line[:160]


def extract_products(text: str, site: str = "", currency: str = "USD",
                     limit: int = 12) -> list[dict]:
    """Best-effort: a product is a titled line near a price in `currency`."""
    if not text:
        return []
    lines = [ln.strip() for ln in str(text).splitlines() if ln.strip()]
    sym = _SYMBOLS.get(currency)
    if not sym:
        return []
    price_re = re.compile(sym + _NUM, re.IGNORECASE)
    products, seen = [], set()

    for i, line in enumerate(lines):
        m = price_re.search(line)
        if not m:
            continue
        try:
            price = float(m.group(1).replace(",", "").replace(" ", ""))
        except ValueError:
            continue
        if not (0 < price < 100_000_000):
            continue

        title = ""
        for back in range(i, max(-1, i - 4), -1):
            cand = lines[back]
            stripped = price_re.sub("", cand).strip()
            if len(stripped) >= 12 and not stripped.replace(".", "").isdigit():
                title = _clean_title(stripped)
                break
        if not title:
            continue
        key = (title.lower(), price)
        if key in seen:
            continue
        seen.add(key)

        window = " ".join(lines[max(0, i - 2):i + 3])
        products.append({
            "title": title, "price": price, "currency": currency,
            "site": site, "rating": parse_rating(window),
            "reviews": parse_reviews(window), "url": "",
        })
        if len(products) >= limit:
            break
    return products


def score_product(p: dict, q: dict | None = None) -> float:
    """Lower price is better; rating and review volume lift quality."""
    q = q or {}
    price = float(p.get("price") or 0)
    rating = float(p.get("rating") or 0)
    reviews = int(p.get("reviews") or 0)
    score = 0.0
    if price > 0:
        score -= min(price, 1_000_000) / 1000.0
    score += rating * 8
    score += min(reviews, 5000) / 500.0
    terms = [t for t in str(q.get("query", "")).lower().split() if len(t) > 2]
    title = str(p.get("title", "")).lower()
    score += sum(3 for t in terms if t in title)
    return round(score, 3)


def rank_products(products: list[dict], q: dict | None = None) -> list[dict]:
    q = q or {}
    items = [dict(p) for p in products]
    if q.get("max_price"):
        items = [p for p in items if float(p.get("price") or 0) <= float(q["max_price"])]
    if q.get("min_rating"):
        items = [p for p in items
                 if float(p.get("rating") or 0) >= float(q["min_rating"])
                 or not p.get("rating")]
    sort = q.get("sort", "best")
    if sort == "price":
        items.sort(key=lambda p: float(p.get("price") or 0))
    elif sort == "price_desc":
        items.sort(key=lambda p: -float(p.get("price") or 0))
    elif sort == "rating":
        items.sort(key=lambda p: -float(p.get("rating") or 0))
    else:
        items.sort(key=lambda p: -score_product(p, q))
    limit = int(q.get("limit", 10) or 10)
    return items[:limit]


def group_by_currency(products: list[dict]) -> dict:
    out: dict[str, list[dict]] = {}
    for p in products:
        out.setdefault(str(p.get("currency", "USD")), []).append(p)
    return out


def cross_border_note(q: dict) -> str:
    home = load_prefs().get("country", "US")
    if q.get("country") and q["country"] != home:
        return (f"🌍 Shopping {COUNTRIES.get(q['country'], {}).get('name', q['country'])} "
                f"from {COUNTRIES.get(home, {}).get('name', home)}: prices exclude "
                "shipping, import duty and VAT. No exchange rate is assumed.")
    return ""


# ── Watches ────────────────────────────────────────────────────────────────

class WatchStore:
    def __init__(self, path=None):
        self.path = Path(path) if path else _base_dir() / WATCH_PATH
        self.items = self._load()

    def _load(self) -> list:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
        except Exception:
            pass
        return []

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.items, indent=2), encoding="utf-8")
        except OSError:
            pass

    def add(self, q: dict, target: float = 0, now: float | None = None) -> dict:
        item = {
            "id": uuid.uuid4().hex[:8], "query": q.get("query", ""),
            "country": q.get("country", "US"), "currency": q.get("currency", "USD"),
            "sites": q.get("sites", [])[:MAX_SITES], "target": float(target or 0),
            "created": time.time() if now is None else now,
            "best": None, "history": [],
        }
        self.items.append(item)
        self.save()
        return item

    def list(self) -> list:
        return list(self.items)

    def get(self, wid: str) -> dict | None:
        return next((w for w in self.items if w["id"] == wid), None)

    def remove(self, wid: str) -> bool:
        before = len(self.items)
        self.items = [w for w in self.items if w["id"] != wid]
        if len(self.items) != before:
            self.save()
            return True
        return False

    def record(self, wid: str, price: float, site: str = "",
               now: float | None = None) -> dict:
        w = self.get(wid)
        if not w:
            return {}
        stamp = time.time() if now is None else now
        previous = w.get("best")
        w["history"] = (w.get("history") or [])[-29:] + [
            {"t": stamp, "price": float(price), "site": site}]
        dropped = previous is not None and float(price) < float(previous)
        if previous is None or float(price) < float(previous):
            w["best"] = float(price)
            w["best_site"] = site
        target = float(w.get("target") or 0)
        hit = bool(target) and float(price) <= target
        self.save()
        return {"dropped": dropped, "target_hit": hit, "previous": previous,
                "price": float(price), "watch": w}


class SearchBudget:
    def __init__(self, path=None):
        self.path = Path(path) if path else _base_dir() / STATE_PATH
        self.state = self._load()

    def _load(self) -> dict:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.state), encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def _day(now=None):
        return datetime.fromtimestamp(now or time.time()).strftime("%Y-%m-%d")

    def count_today(self, now=None) -> int:
        return int(self.state.get(self._day(now), {}).get("count", 0))

    def check(self, now=None) -> tuple[bool, str]:
        now = time.time() if now is None else now
        rec = self.state.get(self._day(now), {})
        if int(rec.get("count", 0)) >= DAILY_SEARCH_CAP:
            return False, f"Daily shopping search cap reached ({DAILY_SEARCH_CAP})."
        last = float(rec.get("last", 0))
        if last and now - last < MIN_SEARCH_INTERVAL_S:
            return False, "Easy — give the shops a couple of seconds between searches."
        return True, ""

    def record(self, now=None):
        now = time.time() if now is None else now
        day = self._day(now)
        rec = self.state.get(day, {})
        self.state = {day: {"count": int(rec.get("count", 0)) + 1, "last": now}}
        self.save()


# ── Formatting ─────────────────────────────────────────────────────────────

def format_products(products: list[dict], title: str = "Best matches",
                    limit: int = 10) -> str:
    if not products:
        return "No products could be read from those sites."
    groups = group_by_currency(products)
    lines = [f"🛒 {title}"]
    for cur, items in groups.items():
        if len(groups) > 1:
            lines.append(f"\n  — prices in {cur} (not converted) —")
        for i, p in enumerate(items[:limit], 1):
            rating = f"  ★{p['rating']:.1f}" if p.get("rating") else ""
            reviews = f" ({p['reviews']:,})" if p.get("reviews") else ""
            lines.append(f"  {i}. {p['title']}\n"
                         f"     {cur} {p['price']:,.2f} · {p.get('site', '?')}"
                         f"{rating}{reviews}")
    if len(groups) > 1:
        lines.append("\n  ⚠️ Multiple currencies — no exchange rate applied.")
    return "\n".join(lines)


def build_report(q: dict, products: list[dict], urls: dict,
                 now: float | None = None) -> str:
    stamp = datetime.fromtimestamp(now or time.time()).strftime("%Y-%m-%d %H:%M")
    lines = [f"# Shopping report — {q.get('query', '')}",
             f"*{stamp} · {COUNTRIES.get(q.get('country'), {}).get('name', q.get('country'))}"
             f" · {q.get('currency')}*", ""]
    note = cross_border_note(q)
    if note:
        lines += [note, ""]
    lines += ["| # | Product | Price | Site | Rating |",
              "|---|---------|-------|------|--------|"]
    for i, p in enumerate(products[:25], 1):
        lines.append(f"| {i} | {p['title'][:70]} | {p['currency']} {p['price']:,.2f} "
                     f"| {p.get('site', '')} | {p.get('rating') or '—'} |")
    lines += ["", "## Search links", ""]
    for site, url in urls.items():
        lines.append(f"- [{site}]({url})")
    lines += ["", "*Prices are as displayed by each site at read time; shipping, "
              "duty and VAT are not included. JARVIS never completes payment.*"]
    return "\n".join(lines)


# ── Live operations ────────────────────────────────────────────────────────

def op_search_site(site: str, q: dict, narrator: Narrator | None = None,
                   delay: float | None = None) -> list[dict]:
    delay = SITE_DELAY_S if delay is None else delay
    n = narrator or Narrator()
    url = build_url(site, q)
    if not url:
        return []
    n.doing(f"Opening {site} for '{q['query']}'")
    _browser({"action": "go_to", "url": url, "headless": False}, n.player)
    if delay:
        n.pause(delay)
    n.doing(f"Reading prices on {site}")
    text = _browser({"action": "get_text", "limit": 40000, "headless": False}, n.player)
    if not text or "Could not extract" in str(text):
        n.warn(f"{site} did not return readable text")
        return []
    items = extract_products(text, site, q["currency"])
    n.done(f"{site}: {len(items)} product(s) found")
    return items


def op_compare(q: dict, narrator: Narrator | None = None,
               delay: float | None = None) -> tuple[list[dict], dict, list[str]]:
    n = narrator or Narrator()
    urls = all_urls(q)
    products, notes = [], []
    n.doing(f"Comparing {len(urls)} shops for '{q['query']}'", speak_it=True)
    for site in urls:
        try:
            found = op_search_site(site, q, n, delay)
            products.extend(found)
            notes.append(f"{site}: {len(found)}")
        except Exception as exc:
            n.warn(f"{site} failed: {str(exc)[:70]}")
            notes.append(f"{site}: failed")
    return products, urls, notes


HELP = """🛒 Shopping Manager — all platforms, home or abroad
  shopping search <product> [country=KE] [max_price=…] — one country, all its shops
  shopping compare <product> [sites=amazon,jumia]      — ranked comparison
  shopping links <product>                            — deep links, no browsing
  shopping best <product> / deals                     — top picks
  shopping watch <product> target=50000               — alert on price drop
  shopping watches / check_watches / unwatch <id>
  shopping country / countries                        — where I shop, what's supported
  shopping open <url>                                 — open a product on screen
  shopping cart <url> confirm=SHOP CONFIRMED          — add to cart (never pays)
  shopping report <product> save=true                 — markdown comparison
"""


def _run_watch_check(n: Narrator) -> str:
    """Check every watch. Needs no search query of its own."""
    store = WatchStore()
    items = store.list()
    if not items:
        return "No watches to check."
    alerts = None
    try:
        from core import alerts as alerts_mod
        alerts = alerts_mod
    except Exception:
        pass
    lines = ["🛒 Watch check:"]
    for w in items:
        wq = build_query({"query": w["query"], "country": w["country"],
                          "currency": w["currency"], "sites": w["sites"],
                          "limit": 5, "sort": "price"})
        try:
            found, _urls, _notes = op_compare(wq, n, delay=0)
        except Exception as exc:
            lines.append(f"  {w['id']} {w['query']}: failed ({str(exc)[:50]})")
            continue
        if not found:
            lines.append(f"  {w['id']} {w['query']}: nothing readable")
            continue
        cheapest = min(found, key=lambda p: float(p.get("price") or 1e12))
        res = store.record(w["id"], cheapest["price"], cheapest.get("site", ""))
        lines.append(f"  {w['id']} {w['query']}: {w['currency']} "
                     f"{cheapest['price']:,.2f} on {cheapest.get('site', '?')}")
        if res.get("target_hit") and alerts:
            alerts.notify(
                title=f"Price target hit: {w['query']}",
                body=f"{w['currency']} {cheapest['price']:,.2f} on "
                     f"{cheapest.get('site', '?')} (target {w['target']:,.0f})",
                level="info", player=n.player)
            lines.append("     🎯 target hit — alert sent")
    return "\n".join(lines)


@safe_tool("shopping_manager")
def shopping_manager(parameters: dict, player=None, speak=None) -> str:
    params = dict(parameters or {})
    action = str(params.get("action", "help")).lower().strip()
    n = Narrator(player=player, speak=speak, prefix="shop")

    if action in ("help", "capabilities"):
        return HELP

    if action == "countries":
        lines = ["🌍 Countries I can shop in:"]
        for code, meta in sorted(COUNTRIES.items()):
            lines.append(f"  {code} {meta['name']:22} {meta['currency']} · "
                         f"{', '.join(meta['local'])}")
        return "\n".join(lines)

    prefs = load_prefs()

    if action in ("country", "status"):
        country = prefs.get("country", "US")
        meta = COUNTRIES.get(country, COUNTRIES["US"])
        return (f"🛒 Shopping in {meta['name']} ({country}), prices in {meta['currency']}.\n"
                f"  Local stores: {', '.join(meta['local'])}\n"
                f"  Global: {', '.join(GLOBAL_SITES)}\n"
                "Change with country=XX on any command, or config/shopping.json.")

    if action == "watches":
        store = WatchStore()
        items = store.list()
        if not items:
            return "No shopping watches yet. Try: shopping watch <product> target=50000"
        lines = ["🛒 Price watches:"]
        for w in items:
            best = f"{w['currency']} {w['best']:,.2f}" if w.get("best") else "not checked"
            lines.append(f"  {w['id']} · {w['query']} · target "
                         f"{w['currency']} {w['target']:,.0f} · best {best}")
        return "\n".join(lines)

    if action == "unwatch":
        wid = str(params.get("id") or params.get("watch_id") or "").strip()
        if not wid:
            return "Which watch? Give me its id from 'shopping watches'."
        return (f"Removed watch {wid}." if WatchStore().remove(wid)
                else f"No watch with id {wid}.")

    if action == "open":
        url = str(params.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return "Give me a full product URL to open."
        n.doing("Opening the product page")
        return str(_browser({"action": "go_to", "url": url, "headless": False}, player))

    if action == "cart":
        url = str(params.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return "Give me a full product URL."
        if str(params.get("confirm", "")).strip() != CONFIRM_TEXT:
            return (f"⚠️ Adding to cart needs confirmation. Repeat with "
                    f"confirm={CONFIRM_TEXT}. I will never pay or place the order.")
        n.doing("Opening the product and looking for Add to Cart")
        _browser({"action": "go_to", "url": url, "headless": False}, player)
        clicked = _browser({"action": "click_text", "text": "Add to Cart",
                            "headless": False}, player)
        n.warn("Stopped at the cart — checkout and payment are yours.")
        return f"🛒 {clicked}\nCheckout is left to you; I do not pay or place orders."

    known = {"links", "watch", "check_watches", "search", "find", "compare",
             "meta", "best", "deals", "report"}
    if action not in known:
        return f"Unknown shopping action '{action}'.\n\n{HELP}"

    if action == "check_watches":
        return _run_watch_check(n)

    q = build_query(params, prefs)
    if not q["query"]:
        return "What should I shop for? e.g. shopping search laptop country=KE"

    if action == "links":
        urls = all_urls(q)
        lines = [f"🛒 Links for '{q['query']}' in "
                 f"{COUNTRIES.get(q['country'], {}).get('name', q['country'])}:"]
        lines += [f"  {site}: {url}" for site, url in urls.items()]
        note = cross_border_note(q)
        return "\n".join(lines + ([note] if note else []))

    if action == "watch":
        try:
            target = float(params.get("target") or params.get("max_price") or 0)
        except (TypeError, ValueError):
            target = 0.0
        w = WatchStore().add(q, target)
        return (f"👁️ Watching '{q['query']}' ({w['id']}) across "
                f"{', '.join(q['sites'])}."
                + (f" I'll alert you at or below {q['currency']} {target:,.0f}." if target
                   else " Say 'check shopping watches' to run it."))

    budget = SearchBudget()
    ok, why = budget.check()
    if not ok:
        return f"⏳ {why}"

    if action in ("search", "find", "compare", "meta", "best", "deals", "report"):
        if action in ("search", "find") and params.get("site"):
            site = str(params["site"]).lower().strip()
            products = op_search_site(site, q, n)
            urls = {site: build_url(site, q)}
        else:
            if action == "deals":
                q["sort"] = "price"
            products, urls, notes = op_compare(q, n)
            if notes:
                n.info(" · ".join(notes))
        budget.record()
        ranked = rank_products(products, q)
        note = cross_border_note(q)

        if action == "report":
            md = build_report(q, ranked, urls)
            if params.get("save"):
                try:
                    out = _base_dir() / REPORT_DIR
                    out.mkdir(parents=True, exist_ok=True)
                    slug = re.sub(r"[^a-z0-9]+", "-", q["query"].lower()).strip("-")[:40]
                    path = out / f"shopping-{slug or 'search'}-{int(time.time())}.md"
                    path.write_text(md, encoding="utf-8")
                    return f"📄 Report saved to {path.relative_to(_base_dir())}\n\n{md}"
                except OSError as exc:
                    return f"Could not save the report ({exc}).\n\n{md}"
            return md

        head = format_products(ranked, f"'{q['query']}' — best matches", q["limit"])
        return head + (f"\n\n{note}" if note else "")

    return f"Unknown shopping action '{action}'.\n\n{HELP}"
