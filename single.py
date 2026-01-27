# amazon_full_scraper.py
import os
import json
import time
import requests
import traceback
from urllib.parse import urljoin, urlparse, parse_qs
from playwright.sync_api import sync_playwright, TimeoutError as PLTimeout

# ---- CONFIG ----
BASE_PRODUCTS_DIR = "products"
OUTPUT_DIR = "all_products_2"
HEADLESS = False
CHICAGO_ZIP = "60601"
NAV_TIMEOUT = 60000
SWATCH_CLICK_WAIT = 1.0
ITEM_DELAY = 1.0
BATCH_SAVE_EVERY = 20
MAX_OTHER_SELLERS = None

# Characters to strip from scraped labels (RTL marks, NBSP, etc.)
INVISIBLE_CHAR_MAP = dict.fromkeys(map(ord, [
    "\u200f",  # RTL mark
    "\u200e",  # LTR mark
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",  # dir marks
    "\xa0",    # non-breaking space
]), None)

import re

def extract_product_family_from_url(url: str):
    if not url:
        return None
    try:
        parts = urlparse(url).path.split("/")
        idx = parts.index("products") + 1
        family = parts[idx].replace("-", " ").title()
        return family
    except:
        return None


def make_family_id(category: str, family: str):
    base = (category + "_" + family).lower()
    base = re.sub(r"[^a-z0-9]+", "_", base).strip("_")
    return base

# ================================
# Basic utilities
# ================================
def ensure_dir(path):
    os.makedirs(path, exist_ok=True)


def load_json(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path, data):
    ensure_dir(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)


def clean_text(value):
    if not value:
        return None
    cleaned = value.translate(INVISIBLE_CHAR_MAP)
    return " ".join((cleaned or "").strip().split())


def text_list_from_elements(elements):
    texts = []
    for el in elements or []:
        txt = inner_text_or_none(el)
        if txt:
            texts.append(clean_text(txt))
    return texts


def extract_amazon_entries(items):
    """
    Normalize the items loaded from results.json so we only keep the Amazon URL.
    Returns a list of dicts with "amazon_link" and optional "product_url".
    """
    extracted = []
    for entry in items:
        if isinstance(entry, str):
            extracted.append({"amazon_link": entry, "product_url": None})
            continue

        if not isinstance(entry, dict):
            continue

        amazon_link = entry.get("amazon_link")
        if not amazon_link:
            continue

        extracted.append({
            "amazon_link": amazon_link,
            "product_url": entry.get("product_url")
        })

    return extracted


# ================================
# PriceSpider → Amazon API FIX
# ================================
def resolve_pricespider_to_amazon(url):
    """
    Convert PriceSpider redirect link → True Amazon URL
    using PriceSpider API.
    """
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        pmid = qs.get("pmid", [None])[0]

        if not pmid:
            return None

        api_url = f"https://api.pricespider.com/v2/redirects/{pmid}"
        r = requests.get(api_url, timeout=10)
        data = r.json()

        for r in data.get("retailers", []):
            if r.get("name", "").lower() == "amazon":
                return r.get("link")

    except Exception:
        pass

    return None


def resolve_pricespider_with_playwright(context, url):
    page = None
    try:
        page = context.new_page()
        page.goto(url, timeout=20000, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle", timeout=10000)
        final_url = page.url
        if "amazon" in (urlparse(final_url).netloc or ""):
            return final_url
    except Exception:
        return None
    finally:
        if page:
            try:
                page.close()
            except Exception:
                pass
    return None


def normalize_amazon_link(context, url):
    if not url:
        return None
    link = url
    if "pricespider" in link:
        resolved = resolve_pricespider_to_amazon(link)
        if not resolved:
            resolved = resolve_pricespider_with_playwright(context, link)
        link = resolved or link
    return link


# ================================
# Amazon helpers
# ================================
def inner_text_or_none(elem):
    try:
        if elem:
            return elem.inner_text().strip()
    except:
        pass
    return None


def safe_query_text(page, selector):
    try:
        el = page.query_selector(selector)
        return inner_text_or_none(el)
    except:
        return None


def get_current_asin(page):
    selectors = [
        "input#ASIN",
        "input#twister-plus-asin",
        "input#twister-plus-asin-dp",
        "input#twister-plus-asin-dp-inner",
    ]
    for sel in selectors:
        try:
            el = page.query_selector(sel)
            if not el:
                continue
            val = el.get_attribute("value")
            if val:
                return val.strip()
        except Exception:
            continue
    try:
        return page.get_attribute("div#twister", "data-dp-as")
    except Exception:
        return None


def extract_offer_display_value(page, feature_name):
    selector = f"[offer-display-feature-name='{feature_name}'] .offer-display-feature-text-message"
    return safe_query_text(page, selector)


def parse_detail_bullets(page):
    bullets = {}
    try:
        items = page.query_selector_all("#detailBullets_feature_div li")
        for item in items or []:
            bold = item.query_selector("span.a-text-bold")
            label = inner_text_or_none(bold)
            value_span = item.query_selector("span.a-text-bold ~ span") or item.query_selector("span.a-list-item")
            value = inner_text_or_none(value_span)
            if label and value:
                label_clean = clean_text(label)
                value_clean = clean_text(value)
                if label_clean and value_clean:
                    bullets[label_clean.rstrip(":")] = value_clean
    except Exception:
        pass
    return bullets


def parse_important_info(page):
    info = {}
    try:
        sections = page.query_selector_all("#important-information .a-section.content")
        for section in sections or []:
            label = inner_text_or_none(section.query_selector(".a-text-bold"))
            paragraphs = section.query_selector_all("p")
            values = text_list_from_elements(paragraphs)
            joined = " ".join(values).strip() if values else None
            if label and joined:
                info[label] = joined
    except Exception:
        pass
    return info


def parse_diet_types(page):
    try:
        nodes = page.query_selector_all("#nic-diet-type-logos-wrapper span.a-size-base")
        return text_list_from_elements(nodes)
    except Exception:
        return []


def parse_ingredients(page):
    try:
        ingredients_block = page.query_selector("#nic-ingredients-content")
        if ingredients_block:
            return clean_text(ingredients_block.inner_text())
    except Exception:
        pass

    # Fallback to Important Information section
    try:
        sections = page.query_selector_all("#important-information .a-section.content")
        for section in sections or []:
            label = inner_text_or_none(section.query_selector(".a-text-bold"))
            if label and "ingredient" in label.lower():
                paragraphs = section.query_selector_all("p")
                text = " ".join(text_list_from_elements(paragraphs))
                if text:
                    return text
    except Exception:
        pass

    return None


def parse_other_sellers(context, page):
    # 1. Open the AOD popup via ingress link
    link_el = page.query_selector("#aod-ingress-link")
    if not link_el:
        return []

    href = link_el.get_attribute("href")
    if not href:
        return []

    def first_text(node, selectors):
        for sel in selectors:
            try:
                el = node.query_selector(sel)
            except Exception:
                el = None
            if not el:
                continue
            txt = inner_text_or_none(el)
            if txt:
                return txt
        return None

    def combine_price(node):
        price = first_text(node, [
            ".aod-price .a-offscreen",
            ".a-price .a-offscreen",
            "[id^='aod-price'] .aok-offscreen",
            "[id^='aod-offer-price'] .aok-offscreen",
        ])
        if price:
            return price

        price_container = node.query_selector(".a-price")
        if not price_container:
            return None

        symbol = inner_text_or_none(price_container.query_selector(".a-price-symbol")) or "$"
        whole = inner_text_or_none(price_container.query_selector(".a-price-whole"))
        fraction = inner_text_or_none(price_container.query_selector(".a-price-fraction")) or "00"
        if not whole:
            return None
        whole_digits = "".join(ch for ch in whole if ch.isdigit())
        fraction_digits = "".join(ch for ch in fraction if ch.isdigit()) or "00"
        return f"{symbol}{whole_digits}.{fraction_digits}"

    def get_offer_identifier(node):
        try:
            form = node.query_selector("form.AodAddToCart")
            if not form:
                return None
            trigger = form.query_selector("[data-aod-atc-action]")
            if not trigger:
                return None
            payload = trigger.get_attribute("data-aod-atc-action")
            if not payload:
                return None
            data = json.loads(payload)
            return data.get("offerIndex") or data.get("oid")
        except Exception:
            return None

    def extract_offers(nodes, processed_ids):
        items = []
        for node in nodes or []:
            atc = node.query_selector("input[name='submit.addToCart']")
            if not atc:
                continue

            offer_key = get_offer_identifier(node)
            if offer_key and offer_key in processed_ids:
                continue

            price = combine_price(node)
            price_per_unit = first_text(node, [
                ".centralizedApexPricePerUnitCSS span[aria-hidden='true']",
                ".centralizedApexPricePerUnitCSS span.aok-offscreen",
                ".aod-price-per-unit span",
                ".a-size-mini.a-color-base",
            ])
            delivery = first_text(node, [
                ".aod-delivery-promise span",
                ".a-row.aod-fulfillment-text",
                "#mir-layout-DELIVERY_BLOCK span",
            ])
            ships_from = first_text(node, [
                ".aod-ship-from-row span.a-color-base",
                "div[id*='shipsFrom'] span.a-size-small.a-color-base",
                "div[id*='shipsFrom'] span.a-color-base",
            ])
            sold_by = first_text(node, [
                ".aod-offer-soldBy a",
                ".aod-offer-soldBy span.a-color-base",
                "div[id*='soldBy'] a",
                "div[id*='soldBy'] span",
            ])
            seller_rating = first_text(node, [
                ".aod-offer-seller-rating .a-icon-alt",
                "#aod-offer-seller-rating .a-icon-alt",
                "div[id*='seller-rating'] .a-icon-alt",
            ])
            seller_rating_count = first_text(node, [
                ".aod-offer-seller-rating span.a-color-base",
                "#aod-offer-seller-rating span.a-color-base",
                "div[id*='seller-rating'] span.a-color-base",
            ])

            data = {
                "price": clean_text(price),
                "price_per_unit": clean_text(price_per_unit),
                "delivery": clean_text(delivery),
                "ships_from": clean_text(ships_from),
                "sold_by": clean_text(sold_by),
                "seller_rating": clean_text(seller_rating),
                "seller_rating_count": clean_text(seller_rating_count),
            }
            if any(value for value in data.values()):
                if offer_key:
                    processed_ids.add(offer_key)
                items.append(data)
        return items

    popup = None
    offers = []
    try:
        popup = context.new_page()
        popup.goto(urljoin("https://www.amazon.com", href), timeout=NAV_TIMEOUT, wait_until="domcontentloaded")
        try:
            popup.wait_for_load_state("networkidle", timeout=10000)
        except PLTimeout:
            pass

        offer_root = popup
        frame = None
        try:
            popup.wait_for_selector("iframe#all-offers-display-iframe", timeout=5000)
        except PLTimeout:
            pass
        try:
            frame_el = popup.query_selector("iframe#all-offers-display-iframe")
            if frame_el:
                for _ in range(10):
                    frame = frame_el.content_frame()
                    if frame:
                        break
                    popup.wait_for_timeout(300)
        except Exception:
            frame = None
        if frame:
            offer_root = frame

        selectors = [
            "div#aod-offer-list",
            "div#all-offers-display-rows",
            "div#all-offers-display"
        ]
        container = None
        for sel in selectors:
            try:
                offer_root.wait_for_selector(sel, timeout=10000)
            except PLTimeout:
                continue
            container = offer_root.query_selector(sel)
            if container:
                break

        if not container:
            return []

        scroll_executor = frame if frame else popup

        # 2. Scroll inside the offer list container using the provided loop
        last_scroll = 0
        stable_rounds = 0
        stagnant_rounds = 0
        last_count = 0

        load_more_selectors = [
            "#aod-load-more a",
            "#aod-load-more button",
            ".aod-load-more-btn-container a",
            ".aod-load-more-btn-container button",
            "a#all-offers-display-see-more",
        ]

        def click_visible_button(btn):
            try:
                if btn and not btn.is_visible():
                    return False
            except Exception:
                pass
            try:
                btn.scroll_into_view_if_needed()
            except Exception:
                pass
            try:
                btn.click()
                time.sleep(1.0)
                return True
            except Exception:
                return False

        def exhaust_load_more(max_attempts=20):
            """Keep clicking load-more buttons until none remain or attempts exhausted."""
            clicked_any = False
            attempts = 0
            while attempts < max_attempts:
                attempts += 1
                target = None
                for sel in load_more_selectors:
                    try:
                        buttons = offer_root.query_selector_all(sel) or []
                    except Exception:
                        buttons = []
                    for btn in buttons:
                        if click_visible_button(btn):
                            clicked_any = True
                            target = btn
                            break
                    if target:
                        break
                if not target:
                    break
            return clicked_any

        try:
            exhaust_load_more()
            while True:
                scroll_executor.evaluate("arguments[0].scrollTop = arguments[0].scrollHeight", container)
                time.sleep(1.2)

                if exhaust_load_more():
                    stable_rounds = 0
                    stagnant_rounds = 0
                    continue

                new_scroll = scroll_executor.evaluate("arguments[0].scrollTop", container)

                if new_scroll == last_scroll:
                    stable_rounds += 1
                else:
                    stable_rounds = 0

                last_scroll = new_scroll

                if stable_rounds >= 3:
                    if exhaust_load_more():
                        stable_rounds = 0
                        stagnant_rounds = 0
                        continue
                    break

                offer_nodes = container.query_selector_all("div.aod-offer, div.aod-information-block, div[id^='aod-offer']")
                current_count = len(offer_nodes)
                if current_count == last_count:
                    stagnant_rounds += 1
                else:
                    stagnant_rounds = 0

                last_count = current_count

                if stagnant_rounds >= 3:
                    if exhaust_load_more():
                        stable_rounds = 0
                        stagnant_rounds = 0
                        continue
                    break
        except Exception:
            pass
        # After scrolling loop, keep draining any remaining load-more controls that may appear late.
        while exhaust_load_more():
            scroll_executor.evaluate("arguments[0].scrollTop = arguments[0].scrollHeight", container)
            time.sleep(1.0)

        # 3. Extract seller nodes after scrolling completes
        offer_nodes = container.query_selector_all("div.aod-offer, div.aod-information-block, div[id^='aod-offer']")
        if MAX_OTHER_SELLERS:
            offer_nodes = offer_nodes[:MAX_OTHER_SELLERS]
        processed_ids = set()
        offers = extract_offers(offer_nodes, processed_ids)
    except Exception:
        offers = []
    finally:
        if popup:
            try:
                popup.close()
            except Exception:
                pass

    return offers


def parse_other_sellers_summary(page):
    link_el = page.query_selector("#aod-ingress-link")
    summary = {
        "text": clean_text(inner_text_or_none(link_el)) if link_el else safe_query_text(page, "#aod-ingress-block"),
        "link": link_el.get_attribute("href") if link_el else None,
        "price": None,
        "price_per_unit": None,
    }

    try:
        price_text = safe_query_text(page, "#apex_dp_aod #aod-price-1 span.a-offscreen") or \
                     safe_query_text(page, "#apex_dp_aod .a-price span.a-offscreen")
        if not price_text and link_el:
            price_text = inner_text_or_none(link_el.query_selector(".a-price span.a-offscreen"))
        per_unit = safe_query_text(page, "#apex_dp_aod .centralizedApexPricePerUnitCSS span[aria-hidden='true']") or \
                   inner_text_or_none(link_el.query_selector(".centralizedApexPricePerUnitCSS span[aria-hidden='true']"))
        summary["price"] = clean_text(price_text)
        summary["price_per_unit"] = clean_text(per_unit)
    except Exception:
        pass

    return summary


# ---- Force shipping ZIP to CHICAGO ----
def set_chicago_zip(page):
    try:
        page.goto("https://www.amazon.com/gp/delivery/ajax/address-change.html", timeout=15000)
        time.sleep(1)

        if page.query_selector("#GLUXZipUpdateInput"):
            page.fill("#GLUXZipUpdateInput", CHICAGO_ZIP)
            page.click("#GLUXZipUpdate")
            time.sleep(2)
            return True

        page.goto("https://www.amazon.com/", timeout=15000)
        time.sleep(1)

        btn = page.query_selector("#nav-global-location-popover-link")
        if btn:
            btn.click()
            time.sleep(1)
            if page.query_selector("#GLUXZipUpdateInput"):
                page.fill("#GLUXZipUpdateInput", CHICAGO_ZIP)
                page.click("#GLUXZipUpdate")
                time.sleep(2)
                return True

    except Exception:
        pass

    return False


def configure_zip_once(context):
    temp_page = None
    try:
        temp_page = context.new_page()
        success = set_chicago_zip(temp_page)
        return success
    except Exception:
        return False
    finally:
        if temp_page:
            try:
                temp_page.close()
            except Exception:
                pass


def is_chicago_location(page):
    text = safe_query_text(page, "#glow-ingress-line2")
    if not text:
        return False
    lower = text.lower()
    return "chicago" in lower or CHICAGO_ZIP in lower


def ensure_chicago_location(context, page):
    if not page:
        return False

    domain = (urlparse(page.url).netloc or "").lower()
    if "amazon" not in domain:
        return False

    if is_chicago_location(page):
        return True

    configured = configure_zip_once(context)
    if not configured:
        return False

    try:
        page.reload(wait_until="domcontentloaded")
    except Exception:
        pass

    try:
        page.wait_for_load_state("networkidle", timeout=10000)
    except PLTimeout:
        pass

    return is_chicago_location(page)


# ================================
# Offers Page Scraping
# ================================
def extract_offers_from_offer_listing(page, url):
    offers = []
    try:
        page.goto(url, timeout=15000, wait_until="domcontentloaded")
        time.sleep(1)

        rows = page.query_selector_all("div.olpOffer, div.a-row.a-spacing-mini")
        for r in rows:
            offers.append({
                "price": inner_text_or_none(r.query_selector(".a-offscreen")),
                "seller": inner_text_or_none(r.query_selector(".olpSellerName")),
                "seller_rating": inner_text_or_none(r.query_selector(".a-icon-alt")),
            })
    except:
        pass

    return offers


# ================================
# Variant swatches
# ================================
def get_variant_swatches(page):
    swatch_lists = []
    try:
        containers = page.query_selector_all("ul.dimension-values-list")
    except Exception:
        containers = []

    seen_names = set()
    for idx, container in enumerate(containers or []):
        raw_group = container.get_attribute("data-a-button-group")
        group_name = None
        if raw_group:
            try:
                parsed = json.loads(raw_group)
                group_name = parsed.get("name")
            except Exception:
                pass

        if not group_name:
            group_name = container.get_attribute("aria-label")

        if not group_name:
            group_name = f"dimension_{idx+1}"

        if group_name in seen_names:
            group_name = f"{group_name}_{idx+1}"
        seen_names.add(group_name)

        options = []
        li_nodes = container.query_selector_all("li")
        for li in li_nodes or []:
            button = li.query_selector("span.a-button")
            if not button:
                continue
            option_label = inner_text_or_none(li.query_selector(".swatch-title-text-display")) or \
                           inner_text_or_none(li.query_selector(".a-button-text")) or \
                           inner_text_or_none(li)
            option_label = clean_text(option_label) if option_label else None
            classes = li.get_attribute("class") or ""
            available = "unavailable" not in classes
            options.append({
                "label": option_label,
                "button": button,
                "asin": li.get_attribute("data-asin"),
                "available": available
            })

        if options:
            swatch_lists.append({
                "name": group_name,
                "options": options
            })

    return swatch_lists


def click_variant(page, element):
    try:
        element.scroll_into_view_if_needed()
        element.click(force=True)
        time.sleep(1)
        return True
    except:
        return False


# ================================
# Extract main content
# ================================
def extract_product_data(context, page):
    data = {}
    try:
        data["title"] = safe_query_text(page, "#productTitle")
        data["price"] = safe_query_text(page, "#corePriceDisplay_desktop_feature_div span.a-price span.a-offscreen") \
            or safe_query_text(page, ".a-price .a-offscreen")
        data["price_per_unit"] = safe_query_text(page, ".pricePerUnit") or \
            safe_query_text(page, ".aok-relative .pricePerUnit") or \
            safe_query_text(page, ".a-size-mini.a-color-base.aok-align-center")

        data["flavor"] = safe_query_text(page, "#inline-twister-expanded-dimension-text-flavor_name")
        data["size"] = safe_query_text(page, "#inline-twister-expanded-dimension-text-size_name")

        data["prime"] = bool(page.query_selector("img[alt*='Prime'], i[class*='a-icon-prime']"))

        bullet_items = page.query_selector_all("#feature-bullets li span")
        data["about_this_item"] = [clean_text(inner_text_or_none(b)) for b in bullet_items if inner_text_or_none(b)] \
            if bullet_items else []

        # Diet and ingredient cards
        data["diet_types"] = parse_diet_types(page)
        data["ingredients"] = parse_ingredients(page)

        # Description + details
        data["product_description"] = safe_query_text(page, "#productDescription")
        data["product_details"] = parse_detail_bullets(page)
        data["important_information"] = parse_important_info(page)

        # Seller level data
        data["ships_from"] = extract_offer_display_value(page, "desktop-fulfiller-info")
        data["sold_by"] = extract_offer_display_value(page, "desktop-merchant-info")
        data["returns"] = extract_offer_display_value(page, "desktop-return-info")
        data["packaging"] = extract_offer_display_value(page, "desktop-package-info")
        data["payment"] = extract_offer_display_value(page, "desktop-dynamic-secure-transaction")

        data["other_sellers_summary"] = parse_other_sellers_summary(page)
        data["other_sellers"] = parse_other_sellers(context, page)
    except Exception:
        pass

    return data


def capture_variant_payload(context, page, base_meta, variant_selection, seen_asins, results):
    asin = get_current_asin(page)
    if asin and asin in seen_asins:
        return
    if asin:
        seen_asins.add(asin)

    pdata = extract_product_data(context, page) or {}
    pdata["source_product_url"] = base_meta.get("product_url")
    pdata["source_link"] = base_meta.get("source_link")
    pdata["original_amazon_link"] = base_meta.get("original_link")
    pdata["variant_dimensions"] = dict(variant_selection) if variant_selection else {}
    pdata["asin"] = asin
    pdata["final_url"] = page.url

# ---------- NEW: PRODUCT FAMILY GROUPING IN SCRAPER ----------
    product_family = extract_product_family_from_url(pdata["source_product_url"]) \
                 or extract_product_family_from_url(pdata["final_url"]) \
                 or pdata["title"]

    pdata["variant_group_name"] = product_family
    pdata["variant_family_id"] = make_family_id("kind", product_family)
    results.append(pdata)
def ensure_full_variant_root(page):
    try:
        first = page.query_selector(
            "ul[role='radiogroup'] li:first-child button, ul.dimension-values-list li:first-child button"
        )
        if first:
            first.click()
            page.wait_for_timeout(1500)
    except:
        pass


def reveal_all_swatches(page):
    for _ in range(20):
        try:
            page.evaluate("""
                const lists = document.querySelectorAll(
                    'ul[role="radiogroup"], ul.dimension-values-list'
                );
                lists.forEach(c => c.scrollLeft = c.scrollWidth);
            """)
            page.wait_for_timeout(200)
        except:
            break


def get_parent_data(page):
    meta = page.evaluate("""
        () => window.AmazonUIPageJS?.getState?.('twisterJsInitializeState') || null
    """) or {}

    return {
        "parent_asin": meta.get("parentASIN"),
        "variation_map": meta.get("asinVariationValues") or {}
    }


def collect_variants_for_product(context, page, base_meta):
    ensure_full_variant_root(page)
    reveal_all_swatches(page)

    # 🔍 Extract backend metadata
    pd = get_parent_data(page)
    parent_asin = pd["parent_asin"]
    backend_variants = set(pd["variation_map"].keys())

    if parent_asin:
        base_meta["parent_asin"] = parent_asin

    if backend_variants:
        print(f"📦 Backend variants detected: {len(backend_variants)}")

    swatch_groups = get_variant_swatches(page)
    results = []
    seen_asins = set()
    group_names = [g["name"] for g in swatch_groups]

    def recurse(idx, selection):
        if idx >= len(group_names):
            capture_variant_payload(context, page, base_meta, selection, seen_asins, results)
            return

        group = next((g for g in get_variant_swatches(page) if g["name"] == group_names[idx]), None)
        if not group:
            return

        for opt in group["options"]:
            if not opt.get("available"):
                continue
            if click_variant(page, opt["button"]):
                page.wait_for_timeout(1200)
                selection[group["name"]] = opt.get("label")
                capture_variant_payload(context, page, base_meta, selection, seen_asins, results)

        selection.pop(group["name"], None)

    # 🧠 UI-extracted variants
    if group_names:
        recurse(0, {})
    else:
        capture_variant_payload(context, page, base_meta, {}, seen_asins, results)

    # 🚀 Backend-only variants
    missing = backend_variants - seen_asins
    if missing:
        print(f"⚠️ Fetching missing variants: {len(missing)}")

    for asin in missing:
        try:
            page.goto(f"https://www.amazon.com/dp/{asin}", wait_until="domcontentloaded", timeout=25000)
            page.wait_for_load_state("networkidle")
            capture_variant_payload(context, page, base_meta, {}, seen_asins, results)
        except Exception:
            continue

    # 🧹 De-duplicate ASINs
    final_results = []
    seen = set()
    for item in results:
        a = item.get("asin")
        if a and a not in seen:
            seen.add(a)
            final_results.append(item)

    print(f"✔ Final unique variants: {len(final_results)}")
    return final_results


# ================================
# SCRAPE each Amazon product
# ================================
def scrape_category_amazons(context, page, cat, links):

    save_folder = os.path.join(OUTPUT_DIR, cat)
    ensure_dir(save_folder)

    results = []
    failed = []
    missing = []
    zip_configured = False

    for idx, item in enumerate(links, start=1):

        amazon_link = item.get("amazon_link")
        original_url = item.get("product_url")

        print(f"\n[{idx}/{len(links)}] KIND: {original_url}")
        print(f"Amazon Link: {amazon_link}")

        if not amazon_link:
            missing.append(item)
            continue

        resolved_link = normalize_amazon_link(context, amazon_link)
        if not resolved_link:
            print("❌ Could not resolve Amazon link, skipping.")
            failed.append({"item": item, "error": "amazon_link_missing"})
            continue

        parsed_host = (urlparse(resolved_link).netloc or "").lower()
        if "amazon" not in parsed_host and "pricespider" not in parsed_host:
            print("❌ Resolved link is not an Amazon or PriceSpider domain, skipping:", resolved_link)
            failed.append({"item": item, "error": "non_amazon_link"})
            continue

        if resolved_link != amazon_link:
            print("→ PriceSpider resolved:", resolved_link)
        elif "pricespider" in parsed_host:
            print("→ Following PriceSpider redirect directly in browser")

        # -----------------------------------
        # Open Amazon product page
        # -----------------------------------
        try:
            page.goto(resolved_link, timeout=NAV_TIMEOUT, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except PLTimeout:
                pass
            if "pricespider" in (urlparse(page.url).netloc or "").lower():
                try:
                    page.wait_for_url("**amazon**", timeout=15000)
                except PLTimeout:
                    pass
            time.sleep(2)
        except Exception:
            failed.append({"item": item, "error": "amazon_open_failed"})
            continue

        current_domain = (urlparse(page.url).netloc or "").lower()
        if "amazon" in current_domain:
            if not zip_configured or not is_chicago_location(page):
                if ensure_chicago_location(context, page):
                    zip_configured = True
                    print("📍 Shipping ZIP confirmed as Chicago.")
                else:
                    print("⚠ Could not confirm Chicago ZIP on this page.")

        metadata = {
            "product_url": original_url,
            "source_link": resolved_link,
            "original_link": amazon_link
        }

        try:
            variant_payloads = collect_variants_for_product(context, page, metadata)
        except Exception:
            traceback.print_exc()
            failed.append({"item": item, "error": "variant_extraction_failed"})
            continue

        results.extend(variant_payloads)
        print(f"✔ Scraped {len(variant_payloads)} variant(s)")

        time.sleep(ITEM_DELAY)

    save_json(os.path.join(save_folder, "results.json"), results)
    save_json(os.path.join(save_folder, "failed.json"), failed)
    save_json(os.path.join(save_folder, "missing.json"), missing)

    print(f"\n✔ Finished category: {cat}")
    return results, failed, missing


# ================================
# DRIVER
# ================================
def run_all_categories():

    ensure_dir(OUTPUT_DIR)

    categories = [d for d in os.listdir(BASE_PRODUCTS_DIR)
                  if os.path.isdir(os.path.join(BASE_PRODUCTS_DIR, d))]

    all_products = []
    all_failed = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        context = browser.new_context(locale="en-US")
        page = context.new_page()
        page.set_default_navigation_timeout(NAV_TIMEOUT)

        configured = configure_zip_once(context)
        if configured:
            print("📍 Amazon ZIP set to Chicago once for the session.")
        else:
            print("⚠ Could not pre-set Chicago ZIP; continuing anyway.")

        for cat in categories:
            print("\n" + "="*50)
            print(f"📂 CATEGORY: {cat}")
            print("="*50)

            # ALWAYS load from results.json (as you requested)
            raw_links = load_json(os.path.join(BASE_PRODUCTS_DIR, cat, "results.json"))

            if not raw_links:
                print(f"⚠ No results.json found for {cat}")
                continue

            links = extract_amazon_entries(raw_links)

            if not links:
                print(f"⚠ No valid amazon_link values found for {cat}")
                continue

            skipped = len(raw_links) - len(links)
            if skipped > 0:
                print(f"⚠ Skipped {skipped} entries without amazon_link")

            res, fail, miss = scrape_category_amazons(context, page, cat, links)

            all_products.extend(res)
            all_failed.extend(fail)

        save_json(os.path.join(OUTPUT_DIR, "all_products.json"), all_products)
        save_json(os.path.join(OUTPUT_DIR, "failed_overall.json"), all_failed)

    print("\n🎉 DONE — All Amazon Pages Scraped!")
    print("Total products scraped:", len(all_products))
    print("Total failures:", len(all_failed))
def scrape_single_amazon_link(url):
    """
    Scrape ONE Amazon link using the existing full scraper logic.
    Returns list of variant payloads.
    """

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        context = browser.new_context(locale="en-US")
        page = context.new_page()
        page.set_default_navigation_timeout(NAV_TIMEOUT)

        # Pre-set ZIP code
        configured = configure_zip_once(context)
        if configured:
            print("📍 ZIP set to Chicago.")
        else:
            print("⚠ ZIP setup failed. Continuing anyway.")

        # Normalize PriceSpider → Amazon
        print("\n🔗 Input Link:", url)
        final_url = normalize_amazon_link(context, url)
        print("➡ Resolved:", final_url)

        # Open product page
        try:
            page.goto(final_url, timeout=NAV_TIMEOUT, wait_until="domcontentloaded")
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception as e:
            print("❌ Could not open product:", e)
            return []

        # Confirm ZIP
        ensure_chicago_location(context, page)

        # Build metadata object
        metadata = {
            "product_url": url,
            "source_link": final_url,
            "original_link": url
        }

        # Scrape all variants
        try:
            results = collect_variants_for_product(context, page, metadata)
        except Exception as e:
            print("❌ Variant extraction failed:", e)
            return []

        # Save output
        save_json("single_product.json", results)
        print(f"\n✔ Saved {len(results)} variants → single_product.json")

        return results

def save_json(path, data):
    dir_name = os.path.dirname(path)
    if dir_name:  # Only create directory if not empty
        os.makedirs(dir_name, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    url = "https://www.amazon.com/dp/B0CNKV662R?tag=price20729-20&ascsubtag=wtbs_692a8bcdf53657125c62f7fe&me=ATVPDKIKX0DER&th=1"   # put your link here
    scrape_single_amazon_link(url)
