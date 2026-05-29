from __future__ import annotations

import json
import logging
import os
import random
import re
import time
import unicodedata
from dataclasses import dataclass
from statistics import mean
from typing import Iterable
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, render_template, request


app = Flask(__name__)
app.config.update(JSON_AS_ASCII=False)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("price-scout")

REQUEST_TIMEOUT = 14
MAX_RESULTS = 36
CACHE_TTL_SECONDS = 10 * 60

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) "
    "Gecko/20100101 Firefox/126.0",
]

PRICE_RE = re.compile(
    r"(?:(?:₺|TL|TRY)\s*(?P<prefix>\d{1,3}(?:[.\s]\d{3})*(?:,\d{1,2})?|\d+(?:,\d{1,2})?)"
    r"|(?P<suffix>\d{1,3}(?:[.\s]\d{3})*(?:,\d{1,2})?|\d+(?:,\d{1,2})?)\s*(?:TL|₺|TRY))",
    re.IGNORECASE,
)

BLOCKED_MARKERS = (
    "unusual traffic",
    "sorry/index",
    "recaptcha",
    "g-recaptcha",
    "captcha-form",
)

_cache: dict[str, tuple[float, dict]] = {}
TOKEN_STOPWORDS = {
    "icin",
    "ile",
    "ve",
    "bir",
    "the",
    "and",
}
ACCESSORY_TOKENS = {
    "adaptör",
    "adapter",
    "askı",
    "batarya",
    "bellek",
    "cam",
    "flash",
    "kablo",
    "kapak",
    "kilif",
    "kılıf",
    "koruyucu",
    "kulaklik",
    "kulaklık",
    "powerbank",
    "sarj",
    "şarj",
    "stand",
    "tutucu",
}
VARIANT_TOKENS = {"max", "mini", "plus", "pro", "ultra"}
CONDITION_TOKENS = {"outlet", "refurbished", "renewed", "yenilenmis"}


class ScraperError(Exception):
    """Raised when all configured sources fail or return no parseable prices."""


@dataclass(frozen=True)
class PriceResult:
    title: str
    store: str
    price: float
    price_text: str
    url: str
    source: str


@dataclass(frozen=True)
class SourceReport:
    name: str
    kind: str
    url: str
    status: str
    count: int = 0
    message: str = ""

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "url": self.url,
            "status": self.status,
            "count": self.count,
            "message": self.message,
        }


def build_headers() -> dict[str, str]:
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        ),
        "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.7,en;q=0.6",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "DNT": "1",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    }


def parse_price(price_text: str) -> float | None:
    match = PRICE_RE.search(price_text)
    if not match:
        return None

    numeric = (match.group("prefix") or match.group("suffix") or "").replace("\xa0", " ").replace(" ", "")
    numeric = numeric.replace(".", "").replace(",", ".")

    try:
        return float(numeric)
    except ValueError:
        return None


def format_try(value: float) -> str:
    formatted = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{formatted} TL"


def clean_text(value: str | None, limit: int = 140) -> str:
    if not value:
        return ""
    compact = re.sub(r"\s+", " ", value).strip()
    return compact[:limit].rstrip()


def normalize_for_match(value: str) -> str:
    value = value.casefold().replace("ı", "i").replace("İ", "i")
    value = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in value if not unicodedata.combining(ch))


def product_tokens(value: str) -> set[str]:
    normalized = normalize_for_match(value)
    tokens = set(re.findall(r"[a-z0-9]+", normalized))
    return {token for token in tokens if len(token) > 1 and token not in TOKEN_STOPWORDS}


def matches_query(item: PriceResult, query: str) -> bool:
    query_tokens = product_tokens(query)
    if not query_tokens:
        return True

    haystack = product_tokens(f"{item.title} {item.store}")
    numeric_tokens = {token for token in query_tokens if token.isdigit()}
    if numeric_tokens and not numeric_tokens.issubset(haystack):
        return False

    if not (query_tokens & product_tokens(" ".join(ACCESSORY_TOKENS))):
        if haystack & product_tokens(" ".join(ACCESSORY_TOKENS)):
            return False

    unexpected_variants = (haystack & VARIANT_TOKENS) - (query_tokens & VARIANT_TOKENS)
    if unexpected_variants:
        return False

    if haystack & CONDITION_TOKENS and not query_tokens & CONDITION_TOKENS:
        return False

    matches = query_tokens & haystack
    required = 1 if len(query_tokens) <= 2 else min(3, len(query_tokens))
    return len(matches) >= required


def normalize_url(href: str | None, base_url: str) -> str:
    if not href:
        return base_url

    absolute = urljoin(base_url, href)
    parsed = urlparse(absolute)
    query = parse_qs(parsed.query)

    for key in ("q", "url", "adurl"):
        target = query.get(key, [None])[0]
        if target and target.startswith(("http://", "https://")):
            return target

    return absolute


def has_blocked_marker(html: str) -> bool:
    lowered = html.lower()
    return any(marker in lowered for marker in BLOCKED_MARKERS)


def fetch_html(session: requests.Session, url: str) -> str:
    response = session.get(
        url,
        headers=build_headers(),
        timeout=REQUEST_TIMEOUT,
        cookies={"CONSENT": "YES+cb.20220419-08-p0.cs+FX+111"},
    )
    response.raise_for_status()

    if has_blocked_marker(response.text):
        raise ScraperError("Kaynak geçici olarak bot kontrolü gösterdi.")

    return response.text


def extract_structured_data(soup: BeautifulSoup, base_url: str, source: str) -> list[PriceResult]:
    results: list[PriceResult] = []

    for script in soup.select('script[type="application/ld+json"]'):
        raw = script.string or script.get_text(strip=True)
        if not raw:
            continue

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue

        nodes = payload if isinstance(payload, list) else [payload]
        for node in nodes:
            if not isinstance(node, dict):
                continue

            offers = node.get("offers")
            if isinstance(offers, dict):
                offers = [offers]
            if not isinstance(offers, list):
                continue

            for offer in offers:
                if not isinstance(offer, dict):
                    continue

                price_value = offer.get("price") or offer.get("lowPrice")
                if price_value is None:
                    continue

                try:
                    price = float(str(price_value).replace(",", "."))
                except ValueError:
                    continue

                seller = offer.get("seller") or {}
                if isinstance(seller, dict):
                    seller_name = seller.get("name")
                else:
                    seller_name = str(seller)

                results.append(
                    PriceResult(
                        title=clean_text(str(node.get("name", ""))) or "Ürün",
                        store=clean_text(seller_name) or source,
                        price=price,
                        price_text=format_try(price),
                        url=normalize_url(str(offer.get("url") or node.get("url") or ""), base_url),
                        source=source,
                    )
                )

    return results


def nearest_product_container(node):
    current = node.parent
    for _ in range(8):
        if current is None:
            return None

        text = clean_text(current.get_text(" ", strip=True), 700)
        if 50 <= len(text) <= 700 and PRICE_RE.search(text):
            return current

        current = current.parent

    return node.parent


def first_text(container, selectors: Iterable[str]) -> str:
    for selector in selectors:
        found = container.select_one(selector)
        text = clean_text(found.get_text(" ", strip=True) if found else "")
        if text and not PRICE_RE.search(text):
            return text
    return ""


def extract_link(container, base_url: str) -> str:
    href = container.get("href") if hasattr(container, "get") else None
    if href and not href.startswith(("#", "javascript:")):
        return normalize_url(href, base_url)

    for anchor in container.select("a[href]"):
        href = anchor.get("href")
        if href and not href.startswith(("#", "javascript:")):
            return normalize_url(href, base_url)
    return base_url


def extract_store(container, link: str, source: str) -> str:
    store = first_text(
        container,
        (
            ".aULzUe",
            ".IuHnof",
            ".E5ocAb",
            ".merchant-name",
            "[data-store-name]",
            "[class*=merchant]",
            "[class*=seller]",
        ),
    )
    if store:
        return store

    hostname = urlparse(link).hostname or ""
    hostname = hostname.replace("www.", "")
    return hostname or source


def extract_title(container, fallback_query: str) -> str:
    for attr in ("title", "aria-label"):
        title = clean_text(container.get(attr) if hasattr(container, "get") else "")
        if title and not PRICE_RE.search(title):
            return title

    media = container.select_one("[alt], [title]")
    if media:
        title = clean_text(media.get("alt") or media.get("title"))
        if title and not PRICE_RE.search(title):
            return title

    title = first_text(
        container,
        (
            ".tAxDx",
            ".EI11Pd",
            ".rgHvZc",
            ".sh-np__product-title",
            ".product-item-title",
            ".product-list__product-name",
            ".adi",
            "[class*=title]",
            "h3",
            "h2",
            "a",
        ),
    )
    if title:
        return title

    text = PRICE_RE.sub("", container.get_text(" ", strip=True))
    text = re.sub(r"\b(Ücretsiz kargo|Kargo|Stokta|Sponsorlu)\b", "", text, flags=re.IGNORECASE)
    return clean_text(text, 110) or fallback_query


def extract_source_cards(
    soup: BeautifulSoup,
    base_url: str,
    source: str,
    query: str,
) -> list[PriceResult]:
    source_configs = {
        "n11": {
            "card": "a.product-item",
            "title": ".product-item-title",
            "price": ".price-currency, .price",
            "store": "n11",
        },
        "Vatan Bilgisayar": {
            "card": "a.product-list-link",
            "title": ".product-list__product-name",
            "price": ".product-list__cost, .product-list__price",
            "store": "Vatan Bilgisayar",
        },
        "Epey": {
            "card": "#listele a.cell, .listele a.cell",
            "title": ".adi, [title]",
            "price": ".fiyat",
            "store": "Epey",
        },
    }
    config = source_configs.get(source)
    if not config:
        return []

    results: list[PriceResult] = []
    for card in soup.select(config["card"]):
        price_node = card.select_one(config["price"])
        price_text = price_node.get_text(" ", strip=True) if price_node else card.get_text(" ", strip=True)
        price = parse_price(price_text)
        if price is None:
            continue

        title = first_text(card, (config["title"],)) or extract_title(card, query)
        item = PriceResult(
            title=title,
            store=config["store"],
            price=price,
            price_text=format_try(price),
            url=extract_link(card, base_url),
            source=source,
        )
        if matches_query(item, query):
            results.append(item)

    return results


def extract_google_cards(soup: BeautifulSoup, base_url: str, query: str) -> list[PriceResult]:
    cards = []
    selectors = (
        "div.sh-dgr__grid-result",
        "div.sh-dlr__list-result",
        "div.i0X6df",
        "div.pla-unit",
        "div[data-docid]",
    )

    for card in soup.select(",".join(selectors)):
        text = card.get_text(" ", strip=True)
        match = PRICE_RE.search(text)
        price = parse_price(match.group(0)) if match else None
        if price is None:
            continue

        link = extract_link(card, base_url)
        cards.append(
            PriceResult(
                title=extract_title(card, query),
                store=extract_store(card, link, "Google Shopping"),
                price=price,
                price_text=format_try(price),
                url=link,
                source="Google Shopping",
            )
        )

    return cards


def extract_generic_price_blocks(
    soup: BeautifulSoup,
    base_url: str,
    source: str,
    query: str,
) -> list[PriceResult]:
    results: list[PriceResult] = []

    for text_node in soup.find_all(string=PRICE_RE):
        match = PRICE_RE.search(str(text_node))
        if not match:
            continue

        price = parse_price(match.group(0))
        if price is None:
            continue

        container = nearest_product_container(text_node)
        if container is None:
            continue

        link = extract_link(container, base_url)
        title = extract_title(container, query)
        store = extract_store(container, link, source)

        results.append(
            PriceResult(
                title=title,
                store=store,
                price=price,
                price_text=format_try(price),
                url=link,
                source=source,
            )
        )

    return results


def extract_google_custom_search(session: requests.Session, query: str) -> list[PriceResult]:
    api_key = os.getenv("GOOGLE_API_KEY")
    cse_id = os.getenv("GOOGLE_CSE_ID")
    if not api_key or not cse_id:
        return []

    response = session.get(
        "https://www.googleapis.com/customsearch/v1",
        params={
            "key": api_key,
            "cx": cse_id,
            "q": f"{query} fiyat TL",
            "gl": "tr",
            "hl": "tr",
            "num": 10,
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()

    results: list[PriceResult] = []
    for item in payload.get("items", []):
        title = clean_text(item.get("title"), 160)
        snippet = clean_text(item.get("snippet"), 260)
        link = item.get("link") or ""
        display_link = clean_text(item.get("displayLink")) or urlparse(link).hostname or "Google"

        extra_text: list[str] = []
        pagemap = item.get("pagemap") or {}
        if isinstance(pagemap, dict):
            for values in pagemap.values():
                if not isinstance(values, list):
                    continue
                for value in values:
                    if isinstance(value, dict):
                        extra_text.extend(str(part) for part in value.values() if part)

        price = parse_price(" ".join([title, snippet, *extra_text]))
        if price is None:
            continue

        result = PriceResult(
            title=title or query,
            store=display_link,
            price=price,
            price_text=format_try(price),
            url=link,
            source="Google Custom Search",
        )
        if matches_query(result, query):
            results.append(result)

    return results


def dedupe_results(results: Iterable[PriceResult]) -> list[PriceResult]:
    unique: dict[tuple[str, str, int], PriceResult] = {}

    for item in results:
        if item.price <= 0:
            continue

        key = (
            item.title.casefold()[:70],
            item.store.casefold()[:50],
            round(item.price * 100),
        )
        unique.setdefault(key, item)

    return sorted(unique.values(), key=lambda item: item.price)


def scrape_prices(query: str) -> tuple[list[PriceResult], list[SourceReport]]:
    encoded = quote_plus(query)
    sources = [
        {
            "name": "Google Shopping",
            "kind": "Google HTML",
            "url": f"https://www.google.com/search?tbm=shop&hl=tr&gl=tr&num=40&q={encoded}",
        },
        {
            "name": "n11",
            "kind": "Marketplace HTML",
            "url": f"https://www.n11.com/arama?q={encoded}",
        },
        {
            "name": "Vatan Bilgisayar",
            "kind": "Retailer HTML",
            "url": f"https://www.vatanbilgisayar.com/arama/{encoded}",
        },
        {
            "name": "Epey",
            "kind": "Price Platform HTML",
            "url": f"https://www.epey.com/arama/?q={encoded}",
        },
    ]

    all_results: list[PriceResult] = []
    source_reports: list[SourceReport] = []
    errors: list[str] = []

    with requests.Session() as session:
        google_api_url = "https://developers.google.com/custom-search/v1/overview"
        if os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"):
            try:
                google_results = extract_google_custom_search(session, query)
                all_results.extend(google_results)
                source_reports.append(
                    SourceReport(
                        name="Google Custom Search",
                        kind="Official Google API",
                        url=google_api_url,
                        status="active" if google_results else "empty",
                        count=len(google_results),
                        message="Resmi Google Custom Search JSON API ile tarandı.",
                    )
                )
            except Exception as exc:
                logger.warning("Google Custom Search failed: %s", exc)
                errors.append(f"Google Custom Search: {exc}")
                source_reports.append(
                    SourceReport(
                        name="Google Custom Search",
                        kind="Official Google API",
                        url=google_api_url,
                        status="error",
                        message=clean_text(str(exc), 180),
                    )
                )
        else:
            source_reports.append(
                SourceReport(
                    name="Google Custom Search",
                    kind="Official Google API",
                    url=google_api_url,
                    status="setup",
                    message="GOOGLE_API_KEY ve GOOGLE_CSE_ID ortam değişkenleri eklenince aktif olur.",
                )
            )

        for source in sources:
            try:
                html = fetch_html(session, source["url"])
                soup = BeautifulSoup(html, "html.parser")
                source_results = extract_structured_data(soup, source["url"], source["name"])
                specific_results = extract_source_cards(soup, source["url"], source["name"], query)
                source_results.extend(specific_results)

                if source["name"] == "Google Shopping":
                    source_results.extend(extract_google_cards(soup, source["url"], query))

                if source["name"] == "Google Shopping" or not specific_results:
                    source_results.extend(
                        extract_generic_price_blocks(soup, source["url"], source["name"], query)
                    )
                source_results = [item for item in source_results if matches_query(item, query)]
                all_results.extend(source_results)
                source_reports.append(
                    SourceReport(
                        name=source["name"],
                        kind=source["kind"],
                        url=source["url"],
                        status="active" if source_results else "empty",
                        count=len(source_results),
                        message=(
                            "Kaynak tarandı ve fiyat ayrıştırıldı."
                            if source_results
                            else "Kaynak tarandı fakat uygun fiyat bulunamadı."
                        ),
                    )
                )
                logger.info("%s returned %d candidate results", source["name"], len(source_results))
            except Exception as exc:
                logger.warning("%s failed: %s", source["name"], exc)
                errors.append(f"{source['name']}: {exc}")
                source_reports.append(
                    SourceReport(
                        name=source["name"],
                        kind=source["kind"],
                        url=source["url"],
                        status="error",
                        message=clean_text(str(exc), 180),
                    )
                )

    results = dedupe_results(all_results)[:MAX_RESULTS]
    if not results:
        detail = " | ".join(errors[:3]) if errors else "Fiyat bilgisi ayrıştırılamadı."
        raise ScraperError(detail)

    return results, source_reports


def summarize(query: str, results: list[PriceResult], sources: list[SourceReport]) -> dict:
    prices = [item.price for item in results]
    cheapest = results[0]
    most_expensive = results[-1]
    average_price = mean(prices)

    return {
        "query": query,
        "count": len(results),
        "sources": [source.as_dict() for source in sources],
        "summary": {
            "cheapest": {
                "title": cheapest.title,
                "store": cheapest.store,
                "price": cheapest.price,
                "priceText": cheapest.price_text,
                "url": cheapest.url,
            },
            "mostExpensive": {
                "title": most_expensive.title,
                "store": most_expensive.store,
                "price": most_expensive.price,
                "priceText": most_expensive.price_text,
                "url": most_expensive.url,
            },
            "average": {
                "price": average_price,
                "priceText": format_try(average_price),
            },
        },
        "results": [
            {
                "title": item.title,
                "store": item.store,
                "price": item.price,
                "priceText": item.price_text,
                "url": item.url,
                "source": item.source,
            }
            for item in results
        ],
    }


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/search")
def api_search():
    query = clean_text(request.args.get("q", ""), 90)
    if len(query) < 2:
        return jsonify({"ok": False, "message": "Lütfen en az 2 karakterlik ürün adı girin."}), 400

    cache_key = query.casefold()
    cached = _cache.get(cache_key)
    if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return jsonify({"ok": True, "cached": True, **cached[1]})

    try:
        results, sources = scrape_prices(query)
        payload = summarize(query, results, sources)
        _cache[cache_key] = (time.time(), payload)
        return jsonify({"ok": True, "cached": False, **payload})
    except ScraperError as exc:
        return jsonify(
            {
                "ok": False,
                "message": (
                    "Bu ürün için fiyat bulunamadı veya kaynaklar geçici olarak erişimi sınırladı. "
                    "Daha net bir ürün adıyla tekrar deneyin."
                ),
                "detail": str(exc),
            }
        ), 404
    except requests.RequestException:
        logger.exception("Network error")
        return jsonify({"ok": False, "message": "Fiyat kaynaklarına bağlanırken hata oluştu."}), 502
    except Exception:
        logger.exception("Unexpected error")
        return jsonify({"ok": False, "message": "Beklenmeyen bir hata oluştu."}), 500


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "0").lower() in {"1", "true", "yes", "on"}
    app.run(host=host, port=port, debug=debug)
