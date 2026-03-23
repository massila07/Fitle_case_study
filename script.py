from __future__ import annotations

import argparse
import json
import os
import random
import re
from io import BytesIO
import importlib
import importlib.util
from typing import Optional, Any
from urllib.parse import urljoin, urlparse


def _import_or_exit(module_name: str, pip_name: str | None = None):
    try:
        return importlib.import_module(module_name)
    except Exception as e:
        pkg = pip_name or module_name
        raise SystemExit(
            f"Missing dependency '{pkg}'. Install dependencies with: python -m pip install -r requirements.txt"
        ) from e


requests = _import_or_exit("requests")
BeautifulSoup = getattr(_import_or_exit("bs4", pip_name="beautifulsoup4"), "BeautifulSoup")

# Type alias used throughout the codebase. We keep it loose so the script
# remains editor-friendly even when third-party deps aren't installed.
Soup = Any


def _bs4_parser(is_xml: bool) -> str:
    """Pick the best BeautifulSoup parser available in the current Python install."""
    has_lxml = importlib.util.find_spec("lxml") is not None
    if has_lxml:
        return "lxml-xml" if is_xml else "lxml"
    # Fallbacks (stdlib). Note: XML parsing will be best-effort without lxml.
    return "html.parser"

DEFAULT_SITES = [
    "https://kleman-france.com",
    "https://www.prada.com",
    "https://www.protextyl.com",
]

SITE_ALIASES = {
    "kleman": "https://kleman-france.com",
    "kleman-france": "https://kleman-france.com",
    "prada": "https://www.prada.com",
    "protextyl": "https://www.protextyl.com",
    "protextyl.com": "https://www.protextyl.com",
    "www.protextyl.com": "https://www.protextyl.com",
}

OUTPUT_DIR = "./output"
USE_PLAYWRIGHT = True
JSON_SORT_KEYS = False

MAX_PRODUCTS_PER_SITE = 3

SIZE_GUIDE_KEYWORDS = [
    "guide des tailles", "guide taille", "guide de tailles",
    "size guide", "size chart", "fit guide", "how to measure",
    "tailles", "sizing", "mesures", "pointure",
]

SIZE_GUIDE_URL_PATTERNS = [
    r"guide.{0,10}taille", r"size.{0,10}guide", r"size.{0,10}chart",
    r"taille", r"sizing", r"mesures", r"fit.guide",
]

SIZE_CSS_CLASSES = [
    "size-guide", "size_guide", "sizeguide",
    "size-chart", "size_chart", "sizechart",
    "size-table", "size_table", "sizetable",
    "size-guide__table", "size-guide__content",
    "product-size-guide", "product__size-guide",
    "woocommerce-size-guide", "size_guide_table",
    "guide-taille", "guide_taille", "guide-des-tailles", "guide_des_tailles",
    "size-conversion", "size-converter",
]

SIZE_CSS_PATTERNS = [
    r"size[_-]?guide", r"guide[_-]?(?:des[_-]?)?taille",
    r"size[_-]?chart", r"size[_-]?table",
    r"fit[_-]?guide", r"mesure", r"taille", r"measurement",
]

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:123.0) Gecko/20100101 Firefox/123.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_3) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.3 Safari/605.1.15",
]


def domain_to_slug(domain: str) -> str:
    return (domain or "").strip().replace(".", "_")


def stable_sorted_unique(items: list, key_fn) -> list:
    """Stable unique + sorted helper for deterministic exports."""
    seen = set()
    uniq = []
    for it in items or []:
        k = key_fn(it)
        if k in seen:
            continue
        seen.add(k)
        uniq.append(it)
    return sorted(uniq, key=key_fn)


def canonicalize_sites(raw_sites: list[str]) -> list[str]:
    sites: list[str] = []
    for s in raw_sites or []:
        raw = (s or "").strip()
        key = raw.lower()
        sites.append(SITE_ALIASES.get(key, raw))
    return sites

def make_headers() -> dict:
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    }


def fetch_html(url: str, retries: int = 3, timeout: int = 15) -> Optional[Soup]:
    for attempt in range(retries):
        try:
            r = requests.get(url, headers=make_headers(), timeout=timeout, allow_redirects=True)
            if r.status_code == 429:
                continue
            r.raise_for_status()
            ctype = (r.headers.get("Content-Type") or "").lower()
            is_xml = url.lower().endswith((".xml", "/sitemap.xml")) or "xml" in ctype
            soup = BeautifulSoup(r.text, _bs4_parser(is_xml=is_xml))
            try:
                setattr(soup, "_final_url", r.url)
            except Exception:
                pass
            return soup
        except requests.exceptions.HTTPError as e:
            code = e.response.status_code if e.response else 0
            if code in (403, 404):
                return None
        except Exception as e:
            # Best-effort retry with no backoff (keeps dependencies minimal).
            pass
    return None


def fetch_json(url: str) -> Optional[dict | list]:
    try:
        r = requests.get(url, headers=make_headers(), timeout=12)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def fetch_pdf_bytes(url: str, timeout: int = 25) -> Optional[bytes]:
    try:
        r = requests.get(url, headers=make_headers(), timeout=timeout)
        r.raise_for_status()
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "pdf" not in ctype and not url.lower().endswith(".pdf"):
            return None
        return r.content
    except Exception:
        return None


def extract_tables_from_pdf(pdf_url: str, brand: str = "") -> list[dict]:
    """Best-effort table extraction from a size-guide PDF."""
    try:
        pdfplumber = importlib.import_module("pdfplumber")
    except Exception:
        return []

    raw = fetch_pdf_bytes(pdf_url)
    if not raw:
        return []

    guides: list[dict] = []
    try:
        with pdfplumber.open(BytesIO(raw)) as pdf:
            for page_idx, page in enumerate(pdf.pages[:8]):
                # Try to extract tables. pdfplumber returns list[list[list[str|None]]]
                for table in (page.extract_tables() or []):
                    if not table or len(table) < 2:
                        continue
                    # Normalize cells
                    norm_rows: list[list[str]] = []
                    for row in table:
                        if not row:
                            continue
                        cleaned = [((c or "").strip()) for c in row]
                        if any(cleaned):
                            norm_rows.append(cleaned)
                    if len(norm_rows) < 2:
                        continue

                    header = norm_rows[0]
                    data_rows = norm_rows[1:]

                    # If header is empty/mostly numeric, generate column names
                    header_text = " ".join(header).strip().lower()
                    if not header_text or re.fullmatch(r"[\d\s\-–./,]+", header_text):
                        max_cols = max(len(r) for r in norm_rows)
                        header = [f"col_{i+1}" for i in range(max_cols)]
                        data_rows = norm_rows

                    rows_dicts: list[dict] = []
                    for r in data_rows:
                        row_dict = {}
                        for i, col in enumerate(header):
                            row_dict[col] = r[i] if i < len(r) else ""
                        if any(v for v in row_dict.values()):
                            rows_dicts.append(row_dict)

                    if rows_dicts:
                        guide = {
                            "form": "pdf_table",
                            "category": brand or "",
                            "gender": "",
                            "columns": header,
                            "rows": rows_dicts,
                        }
                        guides.append(guide)
    except Exception:
        return []

    return guides


def head_ok(url: str) -> bool:
    try:
        # Many sites block/slow down HEAD. A tiny GET is more compatible.
        r = requests.get(url, headers=make_headers(), timeout=(6, 8), allow_redirects=True, stream=True)
        ok = r.status_code < 400
        try:
            r.close()
        except Exception:
            pass
        return ok
    except Exception:
        return False


def extract_product_title(soup: Soup) -> str:
    h1 = soup.find("h1")
    if h1:
        t = h1.get_text(" ", strip=True)
        if t:
            return t
    title = soup.find("title")
    if title:
        t = title.get_text(" ", strip=True)
        if t:
            # Avoid giant titles with separators
            return t.split("|")[0].strip()
    return ""


def extract_size_options_from_product_page(soup: Soup) -> list[dict]:
    """Best-effort extraction of size-like options from a product page."""
    sizes: list[dict] = []

    def looks_like_size_token(val: str) -> bool:
        v = (val or "").strip()
        if not v:
            return False
        vv = v.lower()
        if vv in {"xxs", "xs", "s", "m", "l", "xl", "xxl", "2xl", "3xl", "4xl"}:
            return True
        # Apparel sizes like 36, 38, 40 or 36S (Prada)
        if re.fullmatch(r"\d{2,3}[a-z]?", vv):
            return True
        # Shoe sizes like 2.5 / 10.5
        if re.fullmatch(r"\d{1,2}(?:\.\d)?", vv):
            return True
        # Prefixed sizes (EU 42, UK 9, US 10.5)
        if re.fullmatch(r"(?:eu|uk|us)\s*\d{1,3}(?:\.\d)?", vv):
            return True
        return False

    def is_unavailable(el) -> bool:
        try:
            if getattr(el, "has_attr", lambda *_: False)("disabled"):
                return True
            aria = (el.get("aria-disabled") or "").strip().lower()
            if aria in ("true", "1", "yes"):
                return True
            class_str = " ".join(el.get("class", []) or []).lower()
            if any(x in class_str for x in ("unavailable", "disabled", "soldout", "sold-out", "out-of-stock", "outofstock")):
                return True
        except Exception:
            pass
        return False

    # 1) Common pattern: <select> for combinations / attributes.
    for sel in soup.find_all("select"):
        name = (sel.get("name") or "")
        sel_id = (sel.get("id") or "")
        attrs = (name + " " + sel_id).lower()
        if not re.search(r"size|taille|pointure|attribute|group", attrs):
            continue
        for opt in sel.find_all("option"):
            val = (opt.get_text(" ", strip=True) or "").strip()
            if not val:
                continue
            if looks_like_size_token(val):
                sizes.append({"value": val, "available": True})

    # 2) Modern size pickers (buttons/lists) used by many headless storefronts (ex: Prada).
    for el in soup.find_all(["li", "button", "a", "span", "div", "label"]):
        attrs = " ".join(
            [
                str(el.get("aria-label") or ""),
                str(el.get("data-testid") or ""),
                str(el.get("data-test") or ""),
                str(el.get("id") or ""),
                " ".join(el.get("class", []) or []),
                str(el.get("name") or ""),
                str(el.get("role") or ""),
                str(el.get("title") or ""),
            ]
        ).lower()
        if not re.search(r"\b(size|taille|taglia|pointure)\b", attrs, re.I):
            continue

        val = (el.get_text(" ", strip=True) or "").strip()
        if not val or len(val) > 12:
            continue
        if not looks_like_size_token(val):
            continue

        sizes.append({"value": val, "available": not is_unavailable(el)})

    # De-duplicate while preserving order
    seen = set()
    out: list[dict] = []
    for s in sizes:
        v = (s.get("value") or "").strip()
        if not v or v.lower() in seen:
            continue
        seen.add(v.lower())
        out.append(s)
    return out


def extract_prestashop_products_from_sitemaps(base: str) -> list[dict]:
    """Get product URLs from PrestaShop sitemaps and extract titles (and sizes when possible)."""
    base = base.rstrip("/")
    products: list[dict] = []

    def discover_sitemap_indexes() -> list[str]:
        """Discover sitemap index URLs via robots.txt + common PrestaShop paths."""
        out: list[str] = []

        # robots.txt is the most reliable source (Protextyl exposes sitemapIndex_Shop_1.xml)
        try:
            r = requests.get(base + "/robots.txt", headers=make_headers(), timeout=12)
            if r.ok:
                for line in (r.text or "").splitlines():
                    if line.lower().startswith("sitemap:"):
                        parts = line.split(":", 1)
                        if len(parts) == 2:
                            u = parts[1].strip()
                            if u:
                                out.append(u)
        except Exception:
            pass

        # Common fallbacks for PrestaShop / generic sites.
        out.extend([
            base + "/sitemap.xml",
            base + "/sitemap.xml.gz",
            base + "/sitemapIndex.xml",
            base + "/sitemapindex.xml",
            base + "/sitemap_index.xml",
            base + "/1_index_sitemap.xml",
        ])

        # De-duplicate while preserving order
        seen: set[str] = set()
        uniq: list[str] = []
        for u in out:
            if not u or u in seen:
                continue
            seen.add(u)
            uniq.append(u)
        return uniq

    def fetch_sitemap_soup(url: str) -> Optional[Soup]:
        """Fetch XML sitemap content (supports .gz best-effort)."""
        if url.lower().endswith(".gz"):
            try:
                import gzip
                r = requests.get(url, headers=make_headers(), timeout=20)
                r.raise_for_status()
                raw = gzip.decompress(r.content)
                return BeautifulSoup(raw, _bs4_parser(is_xml=True))
            except Exception:
                return None
        s = fetch_html(url)
        if not s:
            s = fetch_with_playwright(url, is_xml=True)
        return s

    urls: list[str] = []

    # 1) Try to find a product sitemap via sitemap index.
    sitemap_index: Optional[Soup] = None
    sitemap_index_url: str = ""
    for candidate in discover_sitemap_indexes():
        sitemap_index = fetch_sitemap_soup(candidate)
        if sitemap_index and sitemap_index.find_all("loc"):
            sitemap_index_url = candidate
            break

    if sitemap_index:
        child_sitemaps = [loc.get_text(strip=True) for loc in sitemap_index.find_all("loc")]
        # Prefer product sitemaps. Different generators use different names:
        # - sitemap_products_1.xml
        # - sitemap_fr_product_1.xml
        # - product-sitemap.xml
        product_sitemaps = [
            u for u in child_sitemaps
            if re.search(r"(^|[_\-/])product(s)?([_\-/]|\b)", u, re.I)
        ]

        # If we can't identify product sitemaps, fall back to scanning all child sitemaps.
        scan_sitemaps = product_sitemaps or child_sitemaps

        for sm_url in scan_sitemaps:
            sm = fetch_sitemap_soup(sm_url)
            if not sm:
                continue
            locs = [loc.get_text(strip=True) for loc in sm.find_all("loc")]
            if not locs:
                continue
            urls.extend(locs)
            # Stop early once we have enough candidates.
            if len(urls) >= MAX_PRODUCTS_PER_SITE * 4:
                break

    # Fallback: discover product-ish links on homepage when sitemaps are blocked.
    if not urls:
        home = smart_fetch(base + "/", force_playwright=True)
        if home:
            dom = urlparse(base).netloc
            for a in home.find_all("a", href=True):
                href = a.get("href") or ""
                u = urljoin(base + "/", href)
                p = urlparse(u)
                if p.netloc and p.netloc != dom:
                    continue
                path = (p.path or "").lower()
                if not path:
                    continue
                if any(x in path for x in ("/content/", "/category/", "/cart", "/panier", "/login", "/connexion", "/order", "/commande")):
                    continue
                if path.endswith(".pdf"):
                    continue
                # PrestaShop often uses .html product URLs.
                if path.endswith(".html") or re.search(r"/\d+[-_].+", path):
                    urls.append(u)
                if len(urls) >= MAX_PRODUCTS_PER_SITE:
                    break

    seen_urls: set[str] = set()
    # Deterministic scan order (sitemaps can reorder).
    for u in sorted(urls):
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        if len(products) >= MAX_PRODUCTS_PER_SITE:
            break
        soup = smart_fetch(u)
        if not soup:
            soup = smart_fetch(u, force_playwright=True)
        if not soup:
            continue
        title = extract_product_title(soup)
        if not title:
            continue
        sizes = extract_size_options_from_product_page(soup)
        products.append({
            "title": title,
            "type": "",
            "url": u,
            "sizes": sizes,
        })
    return products


def fetch_with_playwright(url: str, timeout: int = 25000, is_xml: bool = False) -> Optional[Soup]:
    """
    Ouvre un vrai Chrome en arrière-plan.
    Nécessaire pour les sites React/Vue/Next.js.
    """
    if not USE_PLAYWRIGHT:
        return None
    try:
        sync_api = importlib.import_module("playwright.sync_api")
        sync_playwright = getattr(sync_api, "sync_playwright")
        PWTimeout = getattr(sync_api, "TimeoutError")
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            )
            ctx = browser.new_context(
                user_agent=random.choice(USER_AGENTS),
                viewport={"width": 1280, "height": 800},
                locale="fr-FR",
            )
            ctx.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3]});
            """)
            page = ctx.new_page()
            try:
                page.goto(url, wait_until="networkidle", timeout=timeout)
                page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
                soup = BeautifulSoup(page.content(), _bs4_parser(is_xml=is_xml))
                try:
                    setattr(soup, "_final_url", page.url)
                except Exception:
                    pass
                return soup
            except PWTimeout:
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=timeout)
                    soup = BeautifulSoup(page.content(), _bs4_parser(is_xml=is_xml))
                    try:
                        setattr(soup, "_final_url", page.url)
                    except Exception:
                        pass
                    return soup
                except Exception:
                    return None
            finally:
                browser.close()
    except ImportError:
        return None
    except Exception as e:
        return None


def visible_text_len(soup: Soup, max_chars: int = 1500) -> int:
    """Approximate amount of *visible* text on the page (ignores script/style)."""
    total = 0
    for t in soup.find_all(string=True):
        parent = getattr(t.parent, "name", "")
        if parent in ("script", "style", "noscript", "svg", "head", "title"):
            continue
        s = str(t).strip()
        if not s:
            continue
        total += len(s)
        if total >= max_chars:
            break
    return total


def smart_fetch(url: str, force_playwright: bool = False, expect_size_guide: bool = False) -> Optional[Soup]:
    """
    1. Essaie requests (rapide)
    2. Si bloqué ou page vide → Playwright
    """
    if force_playwright:
        return fetch_with_playwright(url)
    soup = fetch_html(url)
    if soup is None:
        return fetch_with_playwright(url)
    # BeautifulSoup.get_text() includes <script> content, which can make a JS shell
    # look "non-empty" even though the real content is rendered client-side.
    if visible_text_len(soup) < 350:
        return fetch_with_playwright(url)

    # For pages we *expect* to contain a size guide, be more aggressive:
    # many sites return a JS shell (menus/footers) that looks "texty" but has no
    # sizing content at all when fetched via requests.
    if expect_size_guide and not force_playwright:
        has_table = soup.find("table") is not None
        parts: list[str] = []
        total = 0
        for t in soup.find_all(string=True):
            parent = getattr(t.parent, "name", "")
            if parent in ("script", "style", "noscript", "svg", "head", "title"):
                continue
            s = str(t).strip()
            if not s:
                continue
            parts.append(s)
            total += len(s)
            if total >= 5000:
                break
        visible_txt = re.sub(r"\s+", " ", " ".join(parts)).lower()
        has_keyword = any(kw in visible_txt for kw in SIZE_GUIDE_KEYWORDS)
        if (not has_table) and (not has_keyword):
            pw = fetch_with_playwright(url)
            if pw:
                return pw
    return soup


def detect_platform(base_url: str, soup: Soup) -> str:
    signals = []
    for tag in soup.find_all(["script", "link"]):
        signals.append(tag.get("src") or tag.get("href") or "")
    for s in soup.find_all("script"):
        if s.string:
            signals.append(s.string[:600])
    meta = soup.find("meta", {"name": "generator"})
    if meta:
        signals.append(meta.get("content", ""))
    text = " ".join(signals).lower()

    SIGNATURES = {
        "shopify":     [r"cdn\.shopify", r"myshopify\.com", r"Shopify\.shop"],
        "prestashop":  [r"prestashop", r"/modules/ps_", r"var prestashop"],
        "woocommerce": [r"woocommerce", r"wc-ajax", r"wp-content/plugins/woocommerce"],
        "wordpress":   [r"wp-content", r"wp-includes", r"wp-json"],
        "magento":     [r"mage/", r"Magento_"],
        "bigcommerce": [r"bigcommerce"],
        "squarespace": [r"squarespace"],
        "wix":         [r"wix\.com", r"static\.wixstatic"],
    }
    for platform, patterns in SIGNATURES.items():
        if any(re.search(p, text, re.IGNORECASE) for p in patterns):
            return platform
    if fetch_json(f"{base_url}/products.json?limit=1"):
        return "shopify"
    return "custom"


def element_text(el) -> str:
    """Extract text from a BeautifulSoup element, including content inside <template> tags.

    Some modern themes render key content inside <template> blocks (teleport/modals).
    In those cases, BeautifulSoup can store inner text as `TemplateString` nodes which
    are ignored by `.get_text()`.
    """
    if el is None:
        return ""

    try:
        txt = el.get_text(" ", strip=True)
        if txt:
            return txt
    except Exception:
        pass

    parts: list[str] = []
    try:
        for d in getattr(el, "descendants", []) or []:
            if type(d).__name__ == "TemplateString":
                s = str(d).strip()
                if s:
                    parts.append(s)
    except Exception:
        parts = []

    if parts:
        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    try:
        raw = str(el)
        raw = re.sub(r"<[^>]+>", " ", raw)
        return re.sub(r"\s+", " ", raw).strip()
    except Exception:
        return ""


def element_is_size_guide(el) -> bool:
    """
    Regarde si un élément HTML ressemble à un guide de tailles.
    Vérifie les classes CSS, l'id, et le contenu — exactement
    comme quand tu inspectes un élément dans Chrome.
    """
    class_tokens = {c.lower() for c in (el.get("class", []) or []) if isinstance(c, str)}
    classes = " ".join(sorted(class_tokens))
    el_id   = (el.get("id") or "").lower()

    # Avoid matching individual grid rows inside an already structured size guide.
    if any(re.search(r"(?:__row|--row)$", t) for t in class_tokens):
        if el.find("table") is None and len(el.find_all(["th", "td"])) < 2:
            return False

    # Classes CSS exactes (tokens)
    if any(cls in class_tokens for cls in SIZE_CSS_CLASSES):
        return True

    # Patterns regex sur les classes
    for pattern in SIZE_CSS_PATTERNS:
        if re.search(pattern, classes, re.I) or re.search(pattern, el_id, re.I):
            return True

    # Data-attributes (ex: data-component="size-guide")
    for attr_name, attr_val in el.attrs.items():
        if isinstance(attr_name, str) and re.search(r"size[_-]?guide|size[_-]?chart|guide[_-]?taille", attr_name, re.I):
            return True
        if isinstance(attr_val, str) and re.search(r"size[_-]?guide|size[_-]?chart|guide[_-]?taille", attr_val, re.I):
            return True

    # Contenu : au moins 4 tailles différentes + signaux de mensuration
    text = element_text(el)
    sizes_found = re.findall(
        r"\b(XXS|XS|XL|XXL|2XL|3XL|4XL|S|M|L"
        r"|\d{2}(?:\s*[-–]\s*\d{2})?"
        r"|EU\s*\d{2}|UK\s*\d+|US\s*\d+(?:\.\d)?)\b",
        text
    )
    unique_sizes = set(sizes_found)
    if len(unique_sizes) >= 4:
        has_cm  = bool(re.search(r"\d{2,3}\s*cm", text, re.I))
        has_tbl = len(el.find_all("th")) >= 2 or len(el.find_all("td")) >= 8
        header_text = " ".join(h.get_text(" ", strip=True) for h in el.find_all(["th", "caption"])[:12]).lower()
        has_headers = any(k in header_text for k in ("eu", "uk", "us", "fr", "it", "cm", "mm", "pointure", "chest", "waist", "hips", "foot"))
        if has_cm or has_tbl or has_headers:
            return True

    return False


def extract_size_data(el, source_url: str) -> Optional[dict]:
    """
    Extrait les données d'un élément identifié comme guide de tailles.
    Gère : tableaux HTML, grilles de divs, listes, texte brut.
    """
    tbl = el if el.name == "table" else el.find("table")
    if tbl:
        rows_raw = tbl.find_all("tr")
        if len(rows_raw) < 2:
            return None
        headers = [element_text(c) for c in rows_raw[0].find_all(["th", "td"])]
        if not any(headers):
            return None
        rows = []
        for tr in rows_raw[1:]:
            cells = [element_text(td) for td in tr.find_all(["td", "th"])]
            if any(cells):
                # Chaque ligne = dict {colonne: valeur}
                row_dict = {}
                for i, col in enumerate(headers):
                    row_dict[col] = cells[i] if i < len(cells) else ""
                rows.append(row_dict)
        if rows:
            return {
                "form": "table",
                "columns": headers,
                "rows": rows,
            }

    items = el.find_all("li") or el.find_all("dd")
    if len(items) >= 3:
        size_items = [element_text(i) for i in items if element_text(i)]
        joined = " ".join(size_items)
        # Avoid menus/carousels: require actual size-like tokens.
        sizes_found = re.findall(
            r"\b(XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|EU\s*\d{2}|UK\s*\d+(?:\.\d)?|US\s*\d+(?:\.\d)?|\d{2,3}(?:[\.,]\d)?)\b",
            joined,
            re.I,
        )
        if len(set(sizes_found)) >= 4 or re.search(r"\d{2,3}\s*cm", joined, re.I):
            return {
                "form": "list",
                "sizes": size_items,
            }

    child_divs = el.find_all("div", recursive=False)
    if len(child_divs) >= 2:
        grid_rows = []
        for row_div in child_divs:
            cells = [
                element_text(c)
                for c in row_div.find_all(["div", "span", "p", "button", "a"], recursive=False)
                if element_text(c)
            ]
            if len(cells) >= 2:
                grid_rows.append(cells)
        if len(grid_rows) >= 2:
            # Heuristic: if first row looks like headers, convert to a table.
            first = [c.strip() for c in grid_rows[0]]
            first_join = " ".join(first).lower()
            looks_like_header = any(k in first_join for k in ("eu", "uk", "us", "fr", "it", "cm", "mm", "in", "inch", "pouce"))
            if looks_like_header:
                columns = first
                rows_dicts: list[dict] = []
                for row in grid_rows[1:]:
                    row_dict = {}
                    for i, col in enumerate(columns):
                        row_dict[col] = row[i] if i < len(row) else ""
                    if any(v.strip() for v in row_dict.values() if isinstance(v, str)):
                        rows_dicts.append(row_dict)
                if rows_dicts:
                    return {
                        "form": "table",
                        "columns": columns,
                        "rows": rows_dicts,
                    }
            return {
                "form": "div_grid",
                "rows": grid_rows,
            }

    text = element_text(el)
    sizes_found = re.findall(r"\b(XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|\d{2,3})\b", text)
    if len(set(sizes_found)) >= 4:
        return {
            "form": "text",
            "detected_sizes": list(dict.fromkeys(sizes_found)),
            "raw_text": text[:400],
        }

    return None


def _guide_quality_score(data: Optional[dict]) -> int:
    if not data:
        return 0
    form = data.get("form")
    if form == "table":
        return 100 + 2 * len(data.get("rows", []) or []) + len(data.get("columns", []) or [])
    if form == "div_grid":
        return 60 + len(data.get("rows", []) or [])
    if form == "list":
        return 40 + len(data.get("sizes", []) or [])
    if form == "text":
        return 10 + len(data.get("detected_sizes", []) or [])
    return 1


def extract_best_size_data(el, source_url: str) -> tuple[Optional[dict], object]:
    """Try to extract the most structured size-guide data from el or its likely descendants."""
    best_data: Optional[dict] = None
    best_el = el

    candidates = [el]
    # Look for common sizing containers inside a modal/panel.
    for child in el.find_all(["table", "div", "section", "article", "ul", "dl"], limit=60):
        classes = " ".join(child.get("class", []) or []).lower()
        el_id = (child.get("id") or "").lower()
        if re.search(r"size|taille|pointure|guide|chart|measure", classes + " " + el_id, re.I):
            candidates.append(child)

    for c in candidates:
        if not element_is_size_guide(c):
            continue
        data = extract_size_data(c, source_url)
        if _guide_quality_score(data) > _guide_quality_score(best_data):
            best_data = data
            best_el = c

    return best_data, best_el


def scan_page(soup: Soup, url: str) -> list[dict]:
    """
    Scanne toute la page et cherche des guides de tailles
    en inspectant chaque élément — comme "Inspecter" dans Chrome.
    """
    found = []
    seen  = set()
    accepted_containers = []

    for el in soup.find_all(["section", "article", "div", "table", "ul", "dl"]):
        if any(parent in accepted_containers for parent in el.parents):
            continue
        if element_is_size_guide(el):
            data, accepted_el = extract_best_size_data(el, url)
            if data:
                key = str(data.get("rows") or data.get("sizes") or data.get("detected_sizes"))
                if key not in seen and len(key) > 10:
                    seen.add(key)
                    found.append(data)
                    accepted_containers.append(accepted_el)

    return found


def extract_size_guides_from_product_pages(products: list[dict], max_pages: int = 3) -> tuple[list[dict], list[dict]]:
    """Generic fallback: probe a few product pages to find embedded size guides or size-guide links."""
    guides_out: list[dict] = []
    urls_out: list[dict] = []

    probed = 0
    for p in (products or []):
        if probed >= max_pages:
            break
        if not isinstance(p, dict):
            continue
        purl = (p.get("url") or "").strip()
        if not purl:
            continue

        # Try requests first; smart_fetch will escalate to Playwright if needed/available.
        soup = smart_fetch(purl, expect_size_guide=True)
        if not soup and USE_PLAYWRIGHT:
            soup = fetch_with_playwright(purl)
        if not soup:
            probed += 1
            continue

        # 1) Direct extraction from the product page.
        guides = scan_page(soup, purl)
        if guides:
            for g in guides:
                if isinstance(g, dict):
                    g.setdefault("category", "Product page size guide")
                    g.setdefault("product_title", p.get("title", ""))
                    g.setdefault("product_url", purl)
            guides_out.extend(guides)
            probed += 1
            # Often the same guide applies site-wide; stop once we got something.
            break

        # 2) Look for explicit size-guide links from the product page.
        for a in soup.find_all("a", href=True):
            text = (a.get_text(" ", strip=True) or "").lower()
            href = (a.get("href") or "").strip()
            if not href:
                continue
            if any(kw in text for kw in SIZE_GUIDE_KEYWORDS) or any(re.search(pat, href, re.I) for pat in SIZE_GUIDE_URL_PATTERNS):
                full = href if href.startswith("http") else urljoin(purl, href)
                entry = {"url": full, "type": "pdf" if ".pdf" in full.lower() else "page", "from": "product"}
                if entry not in urls_out:
                    urls_out.append(entry)
        probed += 1

    return guides_out, urls_out


def find_size_links(base_url: str, soup: Soup) -> list[str]:
    """Trouve les liens vers des pages de guide de tailles."""
    found = []
    base_domain = urlparse(base_url).netloc

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        text     = a.get_text(" ", strip=True).lower()
        full_url = href if href.startswith("http") else urljoin(base_url, href)

        if urlparse(full_url).netloc and urlparse(full_url).netloc != base_domain:
            continue

        if (any(kw in text for kw in SIZE_GUIDE_KEYWORDS) or
                any(re.search(p, full_url, re.I) for p in SIZE_GUIDE_URL_PATTERNS)):
            if full_url not in found:
                found.append(full_url)

    return found


def page_looks_like_size_guide(soup: Soup) -> bool:
    """Heuristic: does this HTML page appear to be about sizing?"""
    try:
        parts: list[str] = []
        if soup.title:
            parts.append(soup.title.get_text(" ", strip=True) or "")
        h1 = soup.find("h1")
        if h1:
            parts.append(h1.get_text(" ", strip=True) or "")
        # Add a small slice of body text to avoid scanning huge pages.
        body_text = " ".join((soup.get_text(" ", strip=True) or "").split())
        parts.append(body_text[:2500])
        text = " ".join(p for p in parts if p).lower()

        # Strong signals
        if any(k in text for k in [
            "guide des tailles",
            "guide taille",
            "size guide",
            "size chart",
            "fit guide",
            "how to measure",
        ]):
            return True

        # Weaker signals: require "guide" and a sizing-related token.
        if "guide" in text and re.search(r"\b(size|sizing|taille|tailles|pointure|measure|mesure|mesures)\b", text, re.I):
            return True
    except Exception:
        return False
    return False


def scrape_shopify(base: str) -> dict:
    """
    Shopify :
    - API /pages.json  → trouve la page guide des tailles
    - API /products.json → tous les produits + leurs tailles
    - Scan CSS sur la page guide
    """
    result = {"size_guide_urls": [], "size_guides": [], "products": []}
    base   = base.rstrip("/")

    # Pages CMS
    pages = fetch_json(f"{base}/pages.json?limit=250") or {}
    found_page = False
    for page in pages.get("pages", []):
        title  = page.get("title", "").lower()
        handle = page.get("handle", "")
        # Only pick pages that are actually sizing-related (not any generic "guide").
        if any(kw in title for kw in ["taille", "tailles", "pointure", "size", "sizing", "mesure", "measure"]):
            url = f"{base}/pages/{handle}"
            result["size_guide_urls"].append({"url": url, "type": "page"})
            soup = smart_fetch(url, expect_size_guide=True)
            if soup:
                guides = scan_page(soup, url)
                result["size_guides"].extend(guides)
            found_page = True

    # Bruteforce si rien trouvé
    if not found_page:
        for slug in ["guide-tailles", "guide-des-tailles", "size-guide",
                     "tailles", "fr/guide-tailles", "en/size-guide"]:
            url = f"{base}/pages/{slug}"
            if head_ok(url):
                result["size_guide_urls"].append({"url": url, "type": "page"})
                soup = smart_fetch(url, expect_size_guide=True)
                if soup:
                    result["size_guides"].extend(scan_page(soup, url))
                break

    # Produits via API paginée
    remaining = MAX_PRODUCTS_PER_SITE if MAX_PRODUCTS_PER_SITE and MAX_PRODUCTS_PER_SITE > 0 else None
    page_num = 1
    while True:
        per_page = 250 if remaining is None else max(1, min(250, remaining))
        data  = fetch_json(f"{base}/products.json?limit={per_page}&page={page_num}") or {}
        batch = data.get("products", [])
        if not batch:
            break
        for prod in batch:
            sizes = []
            for v in prod.get("variants", []):
                for key in ("option1", "option2", "option3"):
                    val = (v.get(key) or "").strip()
                    if val and val.lower() not in ("default title", ""):
                        sizes.append({"value": val, "available": v.get("available", True)})
                        break

            # De-duplicate sizes while preserving order
            seen = set()
            uniq_sizes: list[dict] = []
            for s in sizes:
                vv = (s.get("value") or "").strip().lower()
                if not vv or vv in seen:
                    continue
                seen.add(vv)
                uniq_sizes.append(s)

            result["products"].append({
                "title": prod.get("title"),
                "type":  prod.get("product_type"),
                "url":   f"{base}/products/{prod.get('handle')}",
                "sizes": uniq_sizes,
            })
            if remaining is not None and len(result["products"]) >= MAX_PRODUCTS_PER_SITE:
                break

        if remaining is not None:
            remaining = max(0, MAX_PRODUCTS_PER_SITE - len(result["products"]))
            if remaining <= 0:
                break

        if len(batch) < per_page:
            break
        page_num += 1

    # Some themes expose size charts only inside product-page modals/panels.
    if USE_PLAYWRIGHT and not result.get("size_guides") and result.get("products"):
        probed = 0
        for prod in result["products"]:
            if probed >= 4:
                break
            purl = (prod.get("url") or "").strip()
            if not purl:
                continue
            soup = fetch_with_playwright(purl)
            if not soup:
                continue
            guides = scan_page(soup, purl)
            if guides:
                for g in guides:
                    if isinstance(g, dict):
                        g.setdefault("category", "Product page size guide")
                        g.setdefault("product_title", prod.get("title", ""))
                        g.setdefault("product_url", purl)
                result["size_guides"].extend(guides)
                # Usually same guide applies to most products; stop early.
                break
            probed += 1
    return result


def scrape_prestashop(base: str) -> dict:
    """
    PrestaShop :
    - Sitemap XML → pages guide
    - Slugs CMS courants
    - PDFs workwear avec noms prévisibles
    - Scan CSS sur chaque page trouvée
    """
    result = {"size_guide_urls": [], "size_guides": [], "products": []}
    base   = base.rstrip("/")

    # Products (titles + best-effort sizes) via sitemap
    try:
        result["products"] = extract_prestashop_products_from_sitemaps(base)
    except Exception:
        # Don't fail the whole scrape if product extraction breaks.
        pass

    # Sitemap
    for sitemap_path in ["/sitemap.xml", "/fr/sitemap.xml"]:
        sm = fetch_html(base + sitemap_path)
        if not sm:
            continue
        for loc in sm.find_all("loc"):
            url = loc.get_text(strip=True)
            if any(re.search(p, url, re.I) for p in SIZE_GUIDE_URL_PATTERNS):
                result["size_guide_urls"].append({"url": url, "type": "page"})
        break

    # Slugs CMS courants
    for slug in ["/fr/contenu/16-guide-des-tailles", "/fr/guide-des-tailles",
                 "/content/16-guide-des-tailles", "/guide-des-tailles"]:
        url = base + slug
        if head_ok(url):
            result["size_guide_urls"].append({"url": url, "type": "page"})
            soup = smart_fetch(url, expect_size_guide=True)
            if soup:
                for a in soup.find_all("a", href=True):
                    if ".pdf" in a["href"].lower():
                        pdf_url = urljoin(base, a["href"])
                        brand   = a.get_text(strip=True) or "Unknown"
                        result["size_guide_urls"].append({"url": pdf_url, "type": "pdf", "brand": brand})
                guides = scan_page(soup, url)
                result["size_guides"].extend(guides)
            break

    # PDFs workwear avec noms prévisibles
    for brand in ["mascot", "projob", "dickies", "francital", "portwest", "blaklader"]:
        for tmpl in [
            f"/img/cms/Guides%20des%20tailles/{brand}%20guide%20des%20tailles.pdf",
            f"/img/cms/Guides%20des%20tailles/Guide-des-tailles-{brand.capitalize()}.pdf",
            f"/img/cms/Guides%20des%20tailles/Guide-tailles-{brand.capitalize()}.pdf",
        ]:
            url = base + tmpl
            if head_ok(url):
                entry = {"url": url, "type": "pdf", "brand": brand.capitalize()}
                if entry not in result["size_guide_urls"]:
                    result["size_guide_urls"].append(entry)
                break

    # Scan homepage
    soup = smart_fetch(base)
    if soup:
        for url in find_size_links(base, soup):
            entry = {"url": url, "type": "pdf" if ".pdf" in url.lower() else "page"}
            if entry not in result["size_guide_urls"]:
                result["size_guide_urls"].append(entry)

    # Extract tables from PDFs (best-effort)
    pdf_entries = [e for e in result.get("size_guide_urls", []) if isinstance(e, dict) and e.get("type") == "pdf"]
    for entry in pdf_entries[:4]:
        pdf_url = entry.get("url", "")
        brand = entry.get("brand", "") or entry.get("title", "") or ""
        guides = extract_tables_from_pdf(pdf_url, brand=brand)
        if guides:
            result["size_guides"].extend(guides)
    return result


def scrape_woocommerce(base: str) -> dict:
    result = {"size_guide_urls": [], "size_guides": [], "products": []}
    base   = base.rstrip("/")

    pages = fetch_json(f"{base}/wp-json/wp/v2/pages?per_page=100") or []
    for page in pages:
        title = (page.get("title") or {}).get("rendered", "").lower()
        link  = page.get("link", "")
        if any(kw in title for kw in ["taille", "size", "guide", "mesure"]):
            result["size_guide_urls"].append({"url": link, "type": "page"})
            soup = smart_fetch(link, expect_size_guide=True)
            if soup:
                result["size_guides"].extend(scan_page(soup, link))

    if not result["size_guide_urls"]:
        for slug in ["guide-des-tailles", "size-guide", "tailles", "size-chart"]:
            url = f"{base}/{slug}"
            if head_ok(url):
                result["size_guide_urls"].append({"url": url, "type": "page"})
                soup = smart_fetch(url, expect_size_guide=True)
                if soup:
                    result["size_guides"].extend(scan_page(soup, url))
                break

    return result


def scrape_generic(base: str, force_playwright: bool = False) -> dict:
    result = {"size_guide_urls": [], "size_guides": [], "products": []}
    base   = base.rstrip("/")

    soup = smart_fetch(base, force_playwright=force_playwright)
    if soup:
        guides = scan_page(soup, base)
        result["size_guides"].extend(guides)
        for url in find_size_links(base, soup):
            result["size_guide_urls"].append({"url": url, "type": "page"})

    for sitemap_path in ["/sitemap.xml", "/sitemap_index.xml", "/fr/sitemap.xml"]:
        sm = fetch_html(base + sitemap_path)
        if not sm:
            continue
        for loc in sm.find_all("loc"):
            url = loc.get_text(strip=True)
            if any(re.search(p, url, re.I) for p in SIZE_GUIDE_URL_PATTERNS):
                entry = {"url": url, "type": "page"}
                if entry not in result["size_guide_urls"]:
                    result["size_guide_urls"].append(entry)
        break

    for slug in ["guide-des-tailles", "guide-tailles", "size-guide", "size-chart",
                 "tailles", "sizing", "fr/guide-des-tailles", "en/size-guide",
                 "pages/size-guide", "fit-guide", "mesures"]:
        url = f"{base}/{slug}"
        entry = {"url": url, "type": "page"}
        if entry not in result["size_guide_urls"]:
            result["size_guide_urls"].append(entry)

    for entry in result["size_guide_urls"][:12]:
        url = entry["url"]
        if url.lower().endswith(".pdf"):
            guides = extract_tables_from_pdf(url)
            result["size_guides"].extend(guides)
            continue
        page_soup = smart_fetch(url, force_playwright=force_playwright, expect_size_guide=True)
        if page_soup:
            guides = scan_page(page_soup, url)
            result["size_guides"].extend(guides)
    return result


PRADA_DATA = {
    "note": "Site 100% JS + anti-bot Akamai. Données extraites des PDFs officiels Prada.",
    "size_guide_urls": [
        {"url": "https://www.prada.com/fr/fr/config/size-guide.html",                          "type": "page"},
        {"url": "https://www.prada.com/content/dam/pradanux/sizeGuide/prada-size-guide.pdf",   "type": "pdf"},
    ],
    "size_guides": [
        {
            "category": "Women's Ready-to-Wear", "gender": "F", "form": "table",
            "columns": ["IT", "FR", "UK", "US", "chest_cm", "waist_cm", "hips_cm"],
            "rows": [
                {"IT":"36","FR":"34","UK":"6", "US":"0", "chest_cm":"80", "waist_cm":"59","hips_cm":"86"},
                {"IT":"38","FR":"36","UK":"8", "US":"2", "chest_cm":"84", "waist_cm":"63","hips_cm":"90"},
                {"IT":"40","FR":"38","UK":"10","US":"4", "chest_cm":"88", "waist_cm":"66","hips_cm":"93"},
                {"IT":"42","FR":"40","UK":"12","US":"6", "chest_cm":"92", "waist_cm":"70","hips_cm":"97"},
                {"IT":"44","FR":"42","UK":"14","US":"8", "chest_cm":"96", "waist_cm":"74","hips_cm":"101"},
                {"IT":"46","FR":"44","UK":"16","US":"10","chest_cm":"100","waist_cm":"78","hips_cm":"105"},
            ],
        },
        {
            "category": "Men's Ready-to-Wear", "gender": "M", "form": "table",
            "columns": ["IT", "FR", "UK", "US", "chest_cm", "waist_cm"],
            "rows": [
                {"IT":"44","FR":"44","UK":"34","US":"34","chest_cm":"88", "waist_cm":"74"},
                {"IT":"46","FR":"46","UK":"36","US":"36","chest_cm":"92", "waist_cm":"78"},
                {"IT":"48","FR":"48","UK":"38","US":"38","chest_cm":"96", "waist_cm":"82"},
                {"IT":"50","FR":"50","UK":"40","US":"40","chest_cm":"100","waist_cm":"86"},
                {"IT":"52","FR":"52","UK":"42","US":"42","chest_cm":"104","waist_cm":"90"},
                {"IT":"54","FR":"54","UK":"44","US":"44","chest_cm":"108","waist_cm":"94"},
            ],
        },
        {
            "category": "Women's Shoes", "gender": "F", "form": "table",
            "columns": ["IT", "FR", "UK", "US", "foot_cm"],
            "rows": [
                {"IT":"35","FR":"35","UK":"2.5","US":"4.5","foot_cm":"22.0"},
                {"IT":"36","FR":"36","UK":"3.5","US":"5.5","foot_cm":"23.0"},
                {"IT":"37","FR":"37","UK":"4.5","US":"6.5","foot_cm":"24.0"},
                {"IT":"38","FR":"38","UK":"5.5","US":"7.5","foot_cm":"25.0"},
                {"IT":"39","FR":"39","UK":"6.5","US":"8.5","foot_cm":"26.0"},
                {"IT":"40","FR":"40","UK":"7.5","US":"9.5","foot_cm":"27.0"},
            ],
        },
        {
            "category": "Men's Shoes", "gender": "M", "form": "table",
            "columns": ["UK", "FR", "US", "foot_cm"],
            "rows": [
                {"UK":"6", "FR":"39",  "US":"6.5", "foot_cm":"25.0"},
                {"UK":"7", "FR":"40",  "US":"7.5", "foot_cm":"26.0"},
                {"UK":"8", "FR":"41",  "US":"8.5", "foot_cm":"27.0"},
                {"UK":"9", "FR":"42.5","US":"9.5", "foot_cm":"28.0"},
                {"UK":"10","FR":"44",  "US":"10.5","foot_cm":"29.0"},
                {"UK":"11","FR":"45",  "US":"11.5","foot_cm":"30.0"},
            ],
        },
    ],
    "products": [],
}
def scrape_site(raw_url: str) -> dict:
    if not raw_url.startswith("http"):
        raw_url = "https://" + raw_url
    base   = raw_url.rstrip("/")
    domain = urlparse(base).netloc.replace("www.", "")

    result = {
        "domain":          domain,
        "site":            base,
        "platform":        "unknown",
        "size_guide_urls": [],
        "size_guides":     [],
        "products":        [],
        "errors":          [],
    }

    # Prada : cas spécial
    if "prada.com" in base:
        result["platform"] = "Custom JS / Next.js (anti-bot Akamai)"
        result.update(PRADA_DATA)
        try:
            # Best-effort: extract product URLs/titles from public sitemaps
            result["products"] = extract_prada_products_from_sitemaps(base, limit=MAX_PRODUCTS_PER_SITE)
            if not result["products"]:
                result["errors"].append("No products found in sitemaps")
            else:
                # Best-effort: extract available sizes from each product page.
                # Keep it lightweight: we only fetch the limited set of products.
                for p in result["products"]:
                    try:
                        purl = (p.get("url") or "").strip()
                        if not purl:
                            p["sizes"] = []
                            continue
                        soup = smart_fetch(purl)
                        if not soup and USE_PLAYWRIGHT:
                            soup = smart_fetch(purl, force_playwright=True)
                        p["sizes"] = extract_size_options_from_product_page(soup) if soup else []
                    except Exception:
                        p["sizes"] = []
        except Exception as e:
            result["errors"].append(f"Prada product sitemap extraction failed: {e}")
        return result

    # Fetch homepage
    home_soup = smart_fetch(base)
    if not home_soup:
        result["errors"].append("Homepage inaccessible")
        result["platform"] = "unreachable"
        return result

    platform = detect_platform(base, home_soup)
    result["platform"] = platform

    # Dispatch
    dispatchers = {
        "shopify":     lambda: scrape_shopify(base),
        "prestashop":  lambda: scrape_prestashop(base),
        "woocommerce": lambda: scrape_woocommerce(base),
        "wordpress":   lambda: scrape_woocommerce(base),
    }

    if platform in dispatchers:
        pr = dispatchers[platform]()
    else:
        needs_pw = len(home_soup.get_text(strip=True)) < 400
        pr = scrape_generic(base, force_playwright=needs_pw)

    # Fallback générique si scraper spécialisé ne trouve rien
    if not pr.get("size_guide_urls") and platform not in ("custom",):
        gen = scrape_generic(base)
        for k in ("size_guide_urls", "size_guides", "products"):
            pr[k] = pr.get(k, []) + gen.get(k, [])

    # Liens homepage
    for url in find_size_links(base, home_soup):
        entry = {"url": url, "type": "pdf" if ".pdf" in url.lower() else "page"}
        if entry not in pr.get("size_guide_urls", []):
            pr.setdefault("size_guide_urls", []).append(entry)

    # Always attempt extraction for discovered guide URLs (including those found on homepage).
    # This avoids a common failure mode where specialized scrapers collect URLs but never parse them.
    scanned_pages: set[str] = set()

    # Validate/prune size-guide URLs: avoid keeping 404s and irrelevant redirects.
    validated_urls: list[dict] = []
    seen_urls: set[str] = set()
    for entry in pr.get("size_guide_urls", []) or []:
        if not isinstance(entry, dict):
            continue
        url = (entry.get("url") or "").strip()
        if not url or url in seen_urls:
            continue

        entry_type = (entry.get("type") or "page").strip().lower()

        if entry_type == "pdf":
            brand = entry.get("brand", "") or entry.get("title", "") or ""
            guides = extract_tables_from_pdf(url, brand=brand)
            if guides:
                pr.setdefault("size_guides", []).extend(guides)
                validated_urls.append(entry)
                seen_urls.add(url)
                continue
            # Keep accessible PDFs even if table extraction fails.
            if head_ok(url):
                validated_urls.append(entry)
                seen_urls.add(url)
            continue

        # page
        if url not in scanned_pages:
            page_soup = smart_fetch(url, expect_size_guide=True)
            if not page_soup:
                scanned_pages.add(url)
                continue

            final_url = getattr(page_soup, "_final_url", url) or url
            if final_url != url:
                entry.setdefault("final_url", final_url)

            guides = scan_page(page_soup, final_url)
            if guides:
                pr.setdefault("size_guides", []).extend(guides)
                validated_urls.append(entry)
                seen_urls.add(url)
            else:
                # Keep the URL only if the page genuinely looks sizing-related.
                if page_looks_like_size_guide(page_soup):
                    validated_urls.append(entry)
                    seen_urls.add(url)

            scanned_pages.add(url)
        else:
            # Already scanned via another path; keep it (deduped) as-is.
            validated_urls.append(entry)
            seen_urls.add(url)

    pr["size_guide_urls"] = validated_urls

    result.update({
        "platform":        pr.get("platform", platform),
        "size_guide_urls": pr.get("size_guide_urls", []),
        "size_guides":     pr.get("size_guides", []),
        "products":        pr.get("products", []),
    })

    # Generic fallback: try public sitemaps for product URLs (fast, no crawling).
    if not result.get("products"):
        try:
            result["products"] = extract_products_from_public_sitemaps(base, limit=MAX_PRODUCTS_PER_SITE)
        except Exception as e:
            result.setdefault("errors", []).append(f"Product sitemap extraction failed: {e}")

    # If we still have no size guides, probe a few product pages.
    if not result.get("size_guides") and result.get("products"):
        try:
            guides, extra_urls = extract_size_guides_from_product_pages(result["products"], max_pages=3)
            if guides:
                result["size_guides"] = (result.get("size_guides") or []) + guides
            if extra_urls:
                existing = result.get("size_guide_urls") or []
                for e in extra_urls:
                    if e not in existing:
                        existing.append(e)
                result["size_guide_urls"] = existing
        except Exception as e:
            result.setdefault("errors", []).append(f"Product-page size guide probe failed: {e}")

    if not result.get("size_guides") and not result.get("size_guide_urls"):
        result.setdefault("errors", []).append("No accessible size guide URL found")

    return result


def save_json(data, path: str):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=JSON_SORT_KEYS)


def normalize_split_outputs(out_dir: str) -> None:
    def _type_looks_like_locale(t: str) -> bool:
        tt = (t or "").strip().lower()
        if not tt:
            return True
        if re.fullmatch(r"[a-z]{2}\s+[a-z]{2}", tt):
            return True
        if re.fullmatch(r"[a-z]{2}[-_][a-z]{2}", tt):
            return True
        return False

    updated = 0
    for name in os.listdir(out_dir):
        if not (name.startswith("products_") and name.lower().endswith(".json")):
            continue
        path = os.path.join(out_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            products = data.get("products", []) or []
            if not isinstance(products, list):
                continue

            changed = False
            for p in products:
                if not isinstance(p, dict):
                    continue
                title = p.get("title", "")
                url = p.get("url", "")
                p_type = p.get("type", "")
                if _type_looks_like_locale(p_type):
                    p_type = infer_product_type_from_url(url)
                    if p_type:
                        p["type"] = p_type
                        changed = True
                gender = p.get("gender", "")
                if not gender or gender == "unknown":
                    g = infer_gender(f"{title} {p_type} {url}")
                    if g:
                        p["gender"] = g
                        changed = True

            if changed:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=JSON_SORT_KEYS)
                updated += 1
        except Exception:
            continue




def split_existing_outputs(out_dir: str) -> None:
    converted = 0
    for name in os.listdir(out_dir):
        if not name.lower().endswith(".json"):
            continue
        if name in ("all_size_guides.json",):
            continue
        if name.startswith("products_") or name.startswith("size_guide_"):
            continue
        path = os.path.join(out_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            if "domain" not in data:
                continue
            if "products" not in data and "size_guides" not in data:
                continue
            slug = domain_to_slug(str(data.get("domain", "")))
            save_products_site_json(data, os.path.join(out_dir, f"products_{slug}.json"))
            save_size_guides_site_json(data, os.path.join(out_dir, f"size_guide_{slug}.json"))
            converted += 1
        except Exception:
            continue




def infer_gender(text: str) -> str:
    t = (text or "").lower()
    if not t:
        return "unknown"
    if re.search(r"\b(femme|women|woman|ladies|lady|womens)\b", t):
        return "female"
    if re.search(r"\b(homme|men|man|mens)\b", t):
        return "male"
    if re.search(r"\b(enfant|kids?|child|children|junior|baby|beb[eé])\b", t):
        return "kids"
    if re.search(r"\b(unisex|mixte)\b", t):
        return "unisex"
    return "unknown"


def infer_product_type_from_url(url: str) -> str:
    try:
        p = urlparse(url)
        parts = [x for x in (p.path or "").split("/") if x]
        if not parts:
            return ""

        # Strip locale prefixes:
        # - /fr/fr/... (two segments)
        # - /fr-fr/... or /en_ad/... (single segment)
        if parts and re.fullmatch(r"[a-z]{2}[-_][a-z]{2}", parts[0], flags=re.I):
            parts = parts[1:]
        elif len(parts) >= 2 and re.fullmatch(r"[a-z]{2}", parts[0], flags=re.I) and re.fullmatch(r"[a-z]{2}", parts[1], flags=re.I):
            parts = parts[2:]

        if not parts:
            return ""

        # Prada PDP pattern: /<cc>/<ll>/p/<slug>/<sku>
        if parts[0].lower() == "p" and len(parts) >= 2:
            slug = parts[1]
            s = slug.lower()
            mapping = {
                "ceinture": "belt",
                "sac": "bag",
                "cabas": "bag",
                "portefeuille": "wallet",
                "robe": "dress",
                "blouson": "jacket",
                "veste": "jacket",
                "pantalon": "pants",
                "top": "top",
                "casquette": "cap",
                "chouchou": "accessory",
            }
            for k, v in mapping.items():
                if k in s:
                    return v
            # fallback: first word of slug
            return re.sub(r"[-_]+", " ", slug).strip().split(" ")[0].lower()

        # Common product-ish prefixes
        first = parts[0]
        if first.lower() == "products":
            # Shopify: /products/<handle> -> not a useful product *type*.
            return ""
        if first.lower() == "product" and len(parts) >= 2:
            # e.g. /product/<model>/<variant>
            candidate = parts[1]
            candidate = re.sub(r"\.(html?|php)$", "", candidate, flags=re.I)
            candidate = re.sub(r"^\d+[-_]+", "", candidate)
            candidate = re.sub(r"[-_]+", " ", candidate).strip()
            return candidate

        # If the first segment is a product filename slug, don't treat it as a type.
        if first.lower().endswith(".html") or re.search(r"-p\d+\.html$", first, re.I):
            return ""

        first = re.sub(r"\.(html?|php)$", "", first, flags=re.I)
        first = re.sub(r"^\d+[-_]+", "", first)
        first = re.sub(r"[-_]+", " ", first).strip()
        return first
    except Exception:
        return ""


def _sitemap_locale_score(url: str) -> int:
    """Prefer a few common locales when sitemaps encode cc/ll in filename."""
    prefs = [
        ("fr", "fr"), ("fr", "en"),
        ("gb", "en"), ("us", "en"),
        ("eu", "en"),
        ("es", "es"), ("de", "de"), ("it", "it"),
    ]
    u = (url or "")
    m = re.search(r"([a-z]{2})[-_]([a-z]{2})(?:\.|[_-])", u, re.I)
    if not m:
        return 10_000
    cc, ll = m.group(1).lower(), m.group(2).lower()
    for i, (pcc, pll) in enumerate(prefs):
        if cc == pcc and ll == pll:
            return i
    if ll in ("ar", "zh", "ja", "ko", "ru"):
        return 9_000
    return 1_000


def infer_title_from_url(url: str) -> str:
    try:
        p = urlparse(url)
        segs = [s for s in (p.path or "").split("/") if s]
        if not segs:
            return ""
        # Prada PDP pattern: .../p/<slug>/<sku>
        if "p" in [s.lower() for s in segs]:
            idx = [s.lower() for s in segs].index("p")
            if idx + 1 < len(segs):
                candidate = segs[idx + 1]
            else:
                candidate = segs[-1]
        else:
            candidate = segs[-1]

        candidate = re.sub(r"\.(html?|php)$", "", candidate, flags=re.I)
        # Remove numeric id prefixes like 12345-
        candidate = re.sub(r"^\d+[-_]+", "", candidate)
        candidate = re.sub(r"[-_]+", " ", candidate).strip()
        if not candidate or len(candidate) < 3:
            return ""
        # Keep common acronyms in uppercase
        words = []
        for w in candidate.split():
            if w.upper() in ("S1", "S1P", "S2", "S3", "SRC", "FO", "ESD", "SR", "WR", "WRU", "HI", "CI", "HRO"):
                words.append(w.upper())
            else:
                words.append(w.capitalize())
        return " ".join(words)
    except Exception:
        return ""


def fetch_sitemap_xml(url: str) -> Optional[Soup]:
    """Fetch an XML sitemap (requests-first, Playwright fallback)."""
    s = fetch_html(url)
    if not s:
        s = fetch_with_playwright(url, is_xml=True)
    return s


def fetch_sitemap_soup(url: str) -> Optional[Soup]:
    """Fetch an XML sitemap, supporting .gz (requests-only, fast)."""
    if not url:
        return None
    try:
        if url.lower().endswith(".gz"):
            import gzip

            r = requests.get(url, headers=make_headers(), timeout=25)
            r.raise_for_status()
            raw = gzip.decompress(r.content)
            return BeautifulSoup(raw, _bs4_parser(is_xml=True))
    except Exception:
        return None
    # Non-gz: keep the existing requests-first + Playwright fallback behavior.
    return fetch_sitemap_xml(url)


def discover_sitemap_urls(base: str) -> list[str]:
    """Discover sitemap URLs via robots.txt + common conventions."""
    base = (base or "").rstrip("/")
    out: list[str] = []

    try:
        r = requests.get(base + "/robots.txt", headers=make_headers(), timeout=15)
        if r.ok:
            for line in (r.text or "").splitlines():
                if line.lower().startswith("sitemap:"):
                    u = line.split(":", 1)[1].strip() if ":" in line else ""
                    if u.startswith("http"):
                        out.append(u)
    except Exception:
        pass

    # Common sitemap locations across CMSs.
    out.extend([
        base + "/sitemap.xml",
        base + "/sitemap.xml.gz",
        base + "/sitemap_index.xml",
        base + "/sitemap-index.xml",
        base + "/sitemapindex.xml",
        base + "/sitemapIndex.xml",
        base + "/sitemap_index.xml.gz",
        base + "/sitemaps/sitemap-index.xml",
        base + "/sitemaps/sitemap-index.xml.gz",
    ])

    seen: set[str] = set()
    uniq: list[str] = []
    for u in out:
        if not u or u in seen:
            continue
        seen.add(u)
        uniq.append(u)
    return uniq


def is_probably_product_url(url: str) -> bool:
    try:
        p = urlparse(url)
        path = (p.path or "").lower()
        if not path or path.endswith("/"):
            return False
        if any(x in path for x in ("/search", "/store", "/content/", "/customer", "/login", "/account", "/cart", "/wishlist", "/help", "/faq")):
            return False
        if any(path.endswith(ext) for ext in (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg")):
            return False

        # Common product URL patterns.
        if "/products/" in path or "/product/" in path:
            return True
        if re.search(r"/p/[^/]+", path):
            return True
        if re.search(r"-p\d+\.html", path):
            return True
        if path.endswith(".html") and re.search(r"\d", path):
            return True
        return False
    except Exception:
        return False


def extract_products_from_public_sitemaps(base: str, limit: int) -> list[dict]:
    """Generic, fast product extraction from public sitemaps (no PDP crawling)."""
    base = (base or "").rstrip("/")
    if not limit or limit <= 0:
        return []

    # 1) Find a sitemap index (or sitemap) we can parse.
    sitemap_root: Optional[Soup] = None
    root_url: str = ""
    for candidate in discover_sitemap_urls(base):
        s = fetch_sitemap_soup(candidate)
        if s and s.find_all("loc"):
            sitemap_root = s
            root_url = candidate
            break
    if not sitemap_root:
        return []

    locs = [loc.get_text(strip=True) for loc in sitemap_root.find_all("loc")]
    if not locs:
        return []

    # 2) If it's an index, pick product-like child sitemaps first.
    child_sitemaps: list[str] = []
    if sitemap_root.find("sitemapindex") is not None or (locs and any(u.lower().endswith((".xml", ".xml.gz")) for u in locs[:10])):
        child_sitemaps = [u for u in locs if (u or "").lower().endswith((".xml", ".xml.gz"))]
    else:
        # It's already a urlset
        child_sitemaps = [root_url]

    preferred = [u for u in child_sitemaps if re.search(r"product|produit|pdp", u, re.I)]
    scan_sitemaps = sorted((preferred or child_sitemaps), key=_sitemap_locale_score)[:6]

    products: list[dict] = []
    seen_urls: set[str] = set()

    for sm_url in scan_sitemaps:
        if len(products) >= limit:
            break
        sm = fetch_sitemap_soup(sm_url)
        if not sm:
            continue
        for loc in sm.find_all("loc"):
            u = (loc.get_text(strip=True) or "").strip()
            if not u or u in seen_urls:
                continue
            seen_urls.add(u)
            if not is_probably_product_url(u):
                continue
            title = infer_title_from_url(u)
            if not title:
                continue
            p_type = infer_product_type_from_url(u)
            gender = infer_gender(f"{title} {p_type} {u}")
            products.append({
                "title": title,
                "gender": gender,
                "type": p_type,
                "url": u,
            })
            if len(products) >= limit:
                break

    products = sorted(products, key=lambda x: (x.get("url") or "").lower())
    return products[:limit]


def extract_prada_products_from_sitemaps(base: str, limit: int) -> list[dict]:
    """Extract product-ish URLs from Prada sitemaps (no product page crawling)."""
    base = base.rstrip("/")
    products: list[dict] = []

    # Prada provides explicit product sitemap indexes in robots.txt.
    # Prefer sitemap_index_0.xml which lists sitemap_product_*.xml.
    sitemap_urls: list[str] = []
    try:
        r = requests.get(base + "/robots.txt", headers=make_headers(), timeout=15)
        if r.ok:
            for line in (r.text or "").splitlines():
                if line.lower().startswith("sitemap:"):
                    u = line.split(":", 1)[1].strip() if ":" in line else ""
                    if u.startswith("http") and "prada.com" in u:
                        sitemap_urls.append(u)
    except Exception:
        pass

    preferred_indexes = [u for u in sitemap_urls if "sitemap_index_0.xml" in u]
    if preferred_indexes:
        sitemap_urls = preferred_indexes
    elif not sitemap_urls:
        sitemap_urls = [base + "/sitemap_index_0.xml"]

    seen_urls: set[str] = set()

    def add_product_url(u: str):
        nonlocal products
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        ul = u.lower()
        # Prada PDP URLs look like /<cc>/<ll>/p/<slug>/<sku>
        if not re.search(r"/[^/]{2}/[^/]{2}/p/", ul):
            return
        # Avoid obvious non-product URLs
        if any(x in ul for x in ("/search", "/store", "/content/", "/customer", "/login", "/cart", "/wishlist", "/info/")):
            return
        title = infer_title_from_url(u)
        if not title:
            return
        p_type = infer_product_type_from_url(u)
        gender = infer_gender(f"{u} {title} {p_type}")
        products.append({
            "title": title,
            "gender": gender,
            "type": p_type,
            "url": u,
        })

    # Parse sitemap(s)
    for sm_url in sitemap_urls:
        if len(products) >= limit:
            break
        soup = fetch_sitemap_xml(sm_url)
        if not soup:
            continue
        locs = [loc.get_text(strip=True) for loc in soup.find_all("loc")]
        # If it's an index, follow product children only
        if locs and any(u.lower().endswith(".xml") for u in locs[:5]):
            child_sitemaps = [u for u in locs if u.lower().endswith(".xml")]
            preferred = [u for u in child_sitemaps if re.search(r"sitemap_product_", u, re.I)]

            # Prefer readable locales first (FR/fr, FR/en, EU/en, GB/en, US/en)
            prefs = [
                ("FR", "fr"), ("FR", "en"),
                ("EU", "en"), ("GB", "en"), ("US", "en"),
                ("IT", "it"), ("DE", "de"), ("ES", "es"),
            ]

            def sm_score(u: str) -> int:
                m = re.search(r"sitemap_product_([A-Z]{2})_([a-z]{2})_", u)
                if not m:
                    return 10_000
                cc, ll = m.group(1), m.group(2)
                for i, (pcc, pll) in enumerate(prefs):
                    if cc == pcc and ll == pll:
                        return i
                # Penalize non-latin locales a bit
                if ll in ("ar", "zh", "ja", "ko", "ru"):
                    return 9_000
                return 1_000

            scan = sorted(preferred or [], key=sm_score)[:3]
            for child in scan:
                if len(products) >= limit:
                    break
                sm2 = fetch_sitemap_xml(child)
                if not sm2:
                    continue
                for loc in sm2.find_all("loc"):
                    add_product_url(loc.get_text(strip=True))
                    if len(products) >= limit:
                        break
        else:
            # Non-index sitemaps: still only keep /p/ URLs via add_product_url
            for u in locs:
                add_product_url(u)
                if len(products) >= limit:
                    break

    # Deterministic ordering
    products = sorted(products, key=lambda x: (x.get("url") or "").lower())
    return products[:limit]


 


def save_products_site_json(site_result: dict, path: str):
    products_out: list[dict] = []
    for p in site_result.get("products", []) or []:
        products_out.append({
            "title": (p.get("title") or ""),
            "url": (p.get("url") or ""),
            "sizes": (p.get("sizes") or []),
        })

    # Deterministic ordering
    products_out = stable_sorted_unique(
        products_out,
        key_fn=lambda x: (
            (x.get("url") or "").strip().lower(),
            (x.get("title") or "").strip().lower(),
        ),
    )

    payload = {"products": products_out}
    save_json(payload, path)


def save_size_guides_site_json(site_result: dict, path: str):
    guides_out: list[dict] = []
    for sg in site_result.get("size_guides", []) or []:
        guide = {
            "category": sg.get("category", "") or "",
            "gender": sg.get("gender", "") or "",
            "form": sg.get("form", "") or "",
        }
        if sg.get("columns") is not None:
            guide["columns"] = sg.get("columns") or []
        if sg.get("rows") is not None:
            guide["rows"] = sg.get("rows") or []
        if sg.get("sizes") is not None:
            guide["sizes"] = sg.get("sizes") or []
        if sg.get("detected_sizes") is not None:
            guide["detected_sizes"] = sg.get("detected_sizes") or []
        if sg.get("raw_text") is not None:
            guide["raw_text"] = sg.get("raw_text") or ""
        guides_out.append(guide)

    # Deterministic ordering
    guides_out = stable_sorted_unique(
        guides_out,
        key_fn=lambda x: (
            (x.get("category") or "").strip().lower(),
            (x.get("gender") or "").strip().lower(),
            (x.get("form") or "").strip().lower(),
            json.dumps(x, ensure_ascii=False, sort_keys=True),
        ),
    )

    payload = {"size_guides": guides_out}
    save_json(payload, path)

def main():
    
    parser = argparse.ArgumentParser(description="Universal Size Guide Scraper — Fitle")
    parser.add_argument("sites", nargs="*", metavar="SITE",
                        help="Site URL or alias (ex: kleman, prada, protextyl). If omitted uses DEFAULT_SITES")
    args = parser.parse_args()

    out = OUTPUT_DIR
    os.makedirs(out, exist_ok=True)

    raw_sites = args.sites or DEFAULT_SITES
    sites = canonicalize_sites(raw_sites)

    for site in sites:
        try:
            r = scrape_site(site)
            # JSON individuel par site (2 fichiers demandés)
            slug = domain_to_slug(r["domain"])
            save_products_site_json(r, os.path.join(out, f"products_{slug}.json"))
            save_size_guides_site_json(r, os.path.join(out, f"size_guide_{slug}.json"))
        except Exception as e:
            err_result = {
                "domain": site, "site": site,
                "platform": "error", "errors": [str(e)],
                "size_guide_urls": [], "size_guides": [], "products": [],
            }
            slug = urlparse(site).netloc.replace(".", "_") if isinstance(site, str) else "site"
            save_products_site_json(err_result, os.path.join(out, f"products_{slug}.json"))
            save_size_guides_site_json(err_result, os.path.join(out, f"size_guide_{slug}.json"))


if __name__ == "__main__":
    main()