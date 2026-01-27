# amazon_full_scraper.py
"""
Amazon Full Scraper - Navigation and Orchestration
All HTML parsing logic is in scraper_utils.py
Supports batching with category-specific outputs
"""


import os
import json
import time
import requests
import traceback
from urllib.parse import urljoin, urlparse, parse_qs
from playwright.sync_api import sync_playwright, TimeoutError as PLTimeout


# Import ALL parsing utilities
from scraper_utils import (
    clean_text,
    get_current_asin,
    extract_product_data,
    get_variant_swatches,
    get_parent_data,
    make_family_id,
    extract_amazon_entries,
    extract_offers,
    extract_offers_from_offer_listing,
    get_other_sellers_link,
    safe_query_text,
    get_asin_from_url,
)


ENABLE_OTHER_SELLERS = True


# 🔴 NEW: cache other sellers per ASIN so AOD is opened once per ASIN only
OTHER_SELLERS_CACHE = {}


# ---- CONFIG ----
# Multiple input files (Reckitt format)
INPUT_JSONS = [
    "amazon_links_21_01_26/airborne/airborne_only_products.json",
    "amazon_links_21_01_26/lysol/lysol_only_products.json",
]


# Set to single file path if you want to process just one
INPUT_JSON = None


OUTPUT_DIR = "kind_results"  # UPDATED: Category-specific folders will be created inside
HEADLESS = False
CHICAGO_ZIP = "60601"
NAV_TIMEOUT = 60000
SWATCH_CLICK_WAIT = 1.0
ITEM_DELAY = 1.0
MAX_OTHER_SELLERS = None


# Batching config
BATCH_SIZE = 10  # Process this many products before restarting browser
ENABLE_BATCHING = True  # Set to False to disable batching



# ================================
# File I/O Utilities
# ================================
def ensure_dir(path):
    os.makedirs(path, exist_ok=True)



def load_json(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def load_kind_folder(folder_path):
    """
    Load Kind category JSON files from a folder.
    Each file = one category.
    Extract amazon_link.amazon only.
    """
    categorized = {}


    for fname in os.listdir(folder_path):
        if not fname.endswith(".json"):
            continue


        category = os.path.splitext(fname)[0]
        file_path = os.path.join(folder_path, fname)


        data = load_json(file_path)
        entries = []


        for row in data:
            amazon_block = row.get("amazon_link", {})
            amazon_url = amazon_block.get("amazon")


            if not amazon_url:
                continue


            entries.append({
                "amazon_link": amazon_url,
                "product_url": row.get("product_url"),
                "category": category,
                "title": amazon_block.get("title"),
            })


        if entries:
            categorized[category] = entries
            print(f"✅ Loaded {len(entries)} items from {fname}")


    return categorized


def save_json(path, data):
    dir_name = os.path.dirname(path)
    if dir_name:
        os.makedirs(dir_name, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)



def append_to_json(path, new_items):
    """Load existing JSON, append new items, and save back."""
    existing = load_json(path)
    existing.extend(new_items)
    save_json(path, existing)



def detect_category_from_filename(filepath):
    """Detect category name from input JSON filename."""
    fname = os.path.basename(filepath).lower()


    if "lysol" in fname:
        return "lysol"
    if "airborne" in fname:
        return "airborne"


    # Fallback: use filename without extension
    return os.path.splitext(fname)[0].replace("_products", "").replace("-", "_")



def load_multiple_input_files(file_list):
    """Load and merge entries from multiple JSON files, keeping category info."""
    categorized_entries = {}


    for file_path in file_list:
        if not os.path.exists(file_path):
            print(f"⚠️  File not found: {file_path}")
            continue


        category = detect_category_from_filename(file_path)
        print(f"📂 Loading: {file_path} → Category: {category}")


        data = load_json(file_path)
        entries = extract_amazon_entries(data)


        # Tag each entry with its category
        for e in entries:
            e["category"] = category


        categorized_entries.setdefault(category, []).extend(entries)


        print(f"   ✅ Found {len(entries)} Amazon links\n")


    return categorized_entries



# ================================
# PriceSpider → Amazon Resolution
# ================================
def resolve_pricespider_to_amazon(url):
    """Resolve PriceSpider redirect to Amazon via API."""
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
    """Resolve PriceSpider redirect via browser navigation."""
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
    """Normalize Amazon link, resolving PriceSpider if needed."""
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
# Location Configuration (Navigation)
# ================================
def set_chicago_zip(page):
    """Navigate and set Chicago ZIP code."""
    try:
        page.goto(
            "https://www.amazon.com/gp/delivery/ajax/address-change.html", timeout=15000
        )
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
    """Configure ZIP in a temporary page."""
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
    """Check if current page shows Chicago location."""
    text = safe_query_text(page, "#glow-ingress-line2")
    if not text:
        return False
    lower = text.lower()
    return "chicago" in lower or CHICAGO_ZIP in lower



def ensure_chicago_location(context, page):
    """Ensure Chicago location is set, reloading if needed."""
    if not page:
        return False


    domain = (urlparse(page.url).netloc or "").lower()
    if "amazon" not in domain:
        return False


    if is_chicago_location(page):
        return True


    # 🚫 Do NOT call configure_zip_once here, ZIP is a context-level concern.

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
# Scrolling and Loading (Navigation)
# ================================
def scroll_and_load_all_offers(offer_root):
    """Scroll through virtualized AOD list to load all offers."""
    try:
        scroller = (
            offer_root.query_selector("#all-offers-display-scroller")
            or offer_root.query_selector("#aod-offer-list")
            or offer_root.query_selector("#all-offers-display")
        )


        if not scroller:
            print("⚠️ No scroll container found")
            return


        print("🧲 Activating AOD scroll virtualization...")


        prev_count = 0
        stable = 0


        for i in range(80):
            offers = offer_root.query_selector_all(
                "div.aod-information-block[role='listitem'], div.aod-offer"
            )
            count = len(offers)


            scroller.evaluate(
                """
                el => {
                    el.scrollBy(0, 350);
                    el.dispatchEvent(new WheelEvent('wheel', { deltaY: 350, bubbles: true }));
                }
            """
            )


            time.sleep(0.7)


            if count == prev_count:
                stable += 1
                if stable >= 6:
                    print(f"✅ AOD stabilized at {count} offers")
                    break
            else:
                stable = 0


            prev_count = count


            if i % 5 == 0:
                print(f"🔄 Scroll {i+1}: {count} offers")


        print(f"🎯 Final offer count: {count}")


    except Exception as e:
        print("⚠️ AOD scroll failed:", e)



# ================================
# Amazon-safe retry-on-empty for AOD
# ================================
def retry_parse_other_sellers(context, page, offer_url, max_retries=2):
    """
    Amazon-safe retry for AOD when sellers list is empty.
    Uses SAME page, limited retries, and OLP fallback.
    """


    if not offer_url:
        print("⚠️ No offer URL available for retry")
        return []


    for attempt in range(1, max_retries + 1):
        print(f"🔁 AOD retry {attempt}/{max_retries}")


        try:
            page.goto(offer_url, timeout=NAV_TIMEOUT, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except PLTimeout:
                pass


            # Reactivate JS
            page.evaluate(
                """
                () => {
                    document.body.dispatchEvent(new MouseEvent('mousemove', { bubbles: true }));
                    document.body.dispatchEvent(new WheelEvent('wheel', { deltaY: 400, bubbles: true }));
                }
                """
            )
            time.sleep(1)


            try:
                page.wait_for_selector(
                    "div#aod-offer-list, div#all-offers-display",
                    timeout=8000,
                )
            except Exception:
                pass


            container = (
                page.query_selector("div#aod-offer-list")
                or page.query_selector("div#all-offers-display")
            )
            if not container:
                continue


            nodes = container.query_selector_all(
                "div.aod-information-block[role='listitem'], div.aod-offer"
            )
            if not nodes:
                continue


            processed = set()
            items = extract_offers(nodes, processed, page)
            if items:
                print(f"✅ AOD recovered with {len(items)} sellers")
                return items


        except Exception:
            pass


        time.sleep(1.5)


    # Final fallback → OLP
    print("⚠️ AOD failed, falling back to OLP")
    try:
        return extract_offers_from_offer_listing(page, offer_url, NAV_TIMEOUT) or []
    except Exception:
        return []



# ================================
# Other Sellers Navigation
# ================================
def parse_other_sellers(context, page):
    """Navigate to AOD and extract all seller offers (NAVIGATION + calls parsing utils)."""
    offer_url = get_other_sellers_link(page)


    # ✅ CASE 1: Dynamic AOD ingress (MOST COMMON NOW)
    ingress = page.query_selector("#aod-ingress-link")
    if not offer_url and not ingress:
        return []
    if ingress:
        print("🟢 Clicking dynamic AOD ingress")


        try:
            ingress.scroll_into_view_if_needed()
            ingress.click(force=True)
            time.sleep(1)


            try:
                page.wait_for_selector(
                    "div#aod-offer-list, div#all-offers-display, iframe#all-offers-display-iframe",
                    timeout=8000,
                )
            except Exception:
                pass


            # Continue with normal AOD parsing (DO NOT return yet)


        except Exception as e:
            print("❌ Failed to click AOD ingress:", e)
        print(
    "🧪 AOD containers present:",
    bool(page.query_selector("#aod-offer-list")),
    bool(page.query_selector("#all-offers-display")),
    bool(page.query_selector("iframe#all-offers-display-iframe")),
)





    # Simple offer-listing page
    if offer_url and "offer-listing" in offer_url and not ingress:
        olp_page = None
        try:
            olp_page = context.new_page()
            raw = (
                extract_offers_from_offer_listing(olp_page, offer_url, NAV_TIMEOUT)
                or []
            )
        except Exception:
            raw = []
        finally:
            if olp_page:
                try:
                    olp_page.close()
                except Exception:
                    pass


        if MAX_OTHER_SELLERS:
            raw = raw[:MAX_OTHER_SELLERS]


        normalized = []
        for r in raw:
            normalized.append(
                {
                    "price": clean_text(r.get("price")),
                    "price_per_unit": clean_text(r.get("price_per_unit")),
                    "delivery": clean_text(r.get("delivery")),
                    "ships_from": clean_text(r.get("ships_from")),
                    "sold_by": clean_text(r.get("sold_by") or r.get("seller")),
                    "seller_rating": clean_text(r.get("seller_rating")),
                    "seller_rating_count": clean_text(r.get("seller_rating_count")),
                }
            )


        return [x for x in normalized if any(v for v in x.values())]


    # AOD flow – MUST reuse same page, no new tab
    items = []


    try:
        # ✅ If ingress was clicked, we are ALREADY inside AOD on same page.
        # ✅ Only navigate if we did NOT click ingress and we have a direct URL.
        if offer_url and not ingress:
            page.goto(offer_url, timeout=NAV_TIMEOUT, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except PLTimeout:
                pass


        print("AOD URL:", page.url)



        offer_root = page


        # Wait for container; iframe check after container is present / timed
        try:
            page.wait_for_selector(
                "div#aod-offer-list, div#all-offers-display",
                timeout=8000,
            )
        except Exception:
            pass


        offer_root = page
        frame_el = page.query_selector("iframe#all-offers-display-iframe")
        if frame_el:
            frame = frame_el.content_frame()
            if frame:
                offer_root = frame
                print("✅ Detected iframe-based AOD layout")


        # Try to get container
        container = (
            offer_root.query_selector("div#aod-offer-list")
            or offer_root.query_selector("div#all-offers-display")
        )
        if not container:
            if offer_url:
                return retry_parse_other_sellers(context, page, offer_url)
            return []


        # Activate AOD JS
        print("🔥 Activating AOD...")
        offer_root.evaluate(
            """
            () => {
                document.body.dispatchEvent(new MouseEvent('mousemove', { bubbles: true }));
                document.body.dispatchEvent(new WheelEvent('wheel', { deltaY: 200, bubbles: true }));
            }
        """
        )
        time.sleep(0.5)


        # Scroll to load all offers
        scroll_and_load_all_offers(offer_root)


        offer_nodes = container.query_selector_all(
            "div.aod-information-block[role='listitem'], div.aod-offer"
        )


        print(f"📊 Extracted {len(offer_nodes)} offer nodes from DOM")


        if not offer_nodes:
            # Retry-on-empty logic with same page
            return retry_parse_other_sellers(context, page, offer_url)


        if MAX_OTHER_SELLERS:
            offer_nodes = offer_nodes[:MAX_OTHER_SELLERS]


        processed_ids = set()
        items = extract_offers(offer_nodes, processed_ids, offer_root)


        # ✅ If sellers found → STOP, no retry
        if items:
            print(f"✅ Successfully parsed {len(items)} sellers with data")
            return items


        # 🔁 Retry ONLY if nothing was found
        print("⚠️ No sellers found, retrying AOD...")
        return retry_parse_other_sellers(context, page, offer_url)


    except Exception:
        return []



# ================================
# Variant Navigation
# =============================
def click_variant(page, element):
    """Click a variant button."""
    try:
        element.scroll_into_view_if_needed()
        element.click(force=True)
        time.sleep(1)
        return True
    except:
        return False



def ensure_full_variant_root(page):
    """Click first variant option to ensure full variant tree is loaded."""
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
    """Scroll horizontally through variant lists to reveal all options."""
    for _ in range(20):
        try:
            page.evaluate(
                """
                const lists = document.querySelectorAll(
                    'ul[role="radiogroup"], ul.dimension-values-list'
                );
                lists.forEach(c => c.scrollLeft = c.scrollWidth);
            """
            )
            page.wait_for_timeout(200)
        except:
            break



def capture_variant_payload(
    context, page, base_meta, variant_selection, seen_asins, results
):
    """Capture current variant data (calls parse utils)."""


    # Prefer ASIN from URL first
    # ✅ ALWAYS re-resolve ASIN AFTER page is stable
    page.wait_for_timeout(300)  # small settle buffer


    final_url = page.url
    asin = get_asin_from_url(final_url)


    if not asin:
        asin = get_current_asin(page)



    if asin and asin in seen_asins:
        return


    if asin:
        seen_asins.add(asin)


    pdata = extract_product_data(page) or {}


    # Force ASIN consistency from product details if missing
    details_asin = pdata.get("product_details", {}).get("ASIN ")


    if not asin and details_asin:
        asin = details_asin


    pdata["source_product_url"] = base_meta.get("product_url")
    pdata["source_link"] = base_meta.get("source_link")
    pdata["original_amazon_link"] = base_meta.get("original_link")
    pdata["category"] = base_meta.get("category")


    # IMPORTANT: use variant selection as primary size source
    pdata["variant_dimensions"] = dict(variant_selection) if variant_selection else {}


    # Prefer size from variant selection instead of DOM
    if pdata["variant_dimensions"]:
        size = next(iter(pdata["variant_dimensions"].values()), None)
        if size:
            pdata["size"] = size


    pdata["asin"] = asin          # 🔒 FORCED
    pdata["final_url"] = f"https://www.amazon.com/dp/{asin}"


    # 🔴 IMPORTANT FIX: do NOT open AOD here
    if ENABLE_OTHER_SELLERS and asin:
        # Mark ASIN for later AOD scraping
        if asin not in OTHER_SELLERS_CACHE:
            OTHER_SELLERS_CACHE[asin] = None  # "pending"
        pdata["other_sellers"] = []  # will be filled after variant traversal
    else:
        pdata["other_sellers"] = []


    product_family = pdata.get("title") or base_meta.get("category", "Product")


    pdata["variant_group_name"] = product_family
    pdata["variant_family_id"] = make_family_id(
        base_meta.get("category", "product"), product_family
    )


    pdata["input_asin"] = base_meta.get("input_asin")
    pdata["input_title"] = base_meta.get("input_title")


    results.append(pdata)



def collect_variants_for_product(context, page, base_meta):
    """Navigate through all variants and collect data."""
    ensure_full_variant_root(page)
    reveal_all_swatches(page)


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
            capture_variant_payload(
                context, page, base_meta, selection, seen_asins, results
            )
            return


        group = next(
            (g for g in get_variant_swatches(page) if g["name"] == group_names[idx]),
            None,
        )
        if not group:
            return


        for opt in group["options"]:
            if not opt.get("available"):
                continue
            if click_variant(page, opt["button"]):
                page.wait_for_timeout(1200)
                selection[group["name"]] = opt.get("label")
                capture_variant_payload(
                    context, page, base_meta, selection, seen_asins, results
                )


        selection.pop(group["name"], None)


    if group_names:
        recurse(0, {})
    else:
        capture_variant_payload(context, page, base_meta, {}, seen_asins, results)


    # Fetch missing variants
    missing = backend_variants - seen_asins
    if missing:
        print(f"⚠️ Fetching missing variants: {len(missing)}")


    # ================================
    # Fetch missing backend variants safely
    # ================================
    for asin in missing:
        try:
            target_url = f"https://www.amazon.com/dp/{asin}"
            print(f"🔁 Fetching missing variant ASIN: {asin}")


            page.goto(
                target_url,
                wait_until="domcontentloaded",
                timeout=25000,
            )


            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except PLTimeout:
                pass


            # 🔒 Let Amazon finish redirect / variant switch
            page.wait_for_timeout(400)


            # 🔒 FORCE final URL + ASIN consistency
            final_url = page.url
            resolved_asin = get_asin_from_url(final_url) or get_current_asin(page)


            if not resolved_asin:
                print(f"⚠️ Could not resolve ASIN after redirect for {asin}")
                continue


            # 🔒 FIX #1 — prevent duplicate / skipped variants
            seen_asins.add(resolved_asin)


            if resolved_asin != asin:
                print(f"🔀 ASIN redirected: {asin} → {resolved_asin}")



            # Capture payload ONLY after final ASIN is known
            capture_variant_payload(
                context,
                page,
                base_meta,
                {},
                seen_asins,
                results,
            )


        except Exception as e:
            print(f"❌ Failed to fetch missing ASIN {asin}: {e}")
            continue



    # Deduplicate
    final_results = []
    seen = set()
    for item in results:
        a = item.get("asin")
        if a and a not in seen:
            seen.add(a)
            final_results.append(item)


    print(f"✔ Final unique variants: {len(final_results)}")


    # 🔥 NEW: scrape other sellers ONCE per ASIN (after variants settle)
    if ENABLE_OTHER_SELLERS:
        for r in final_results:
            asin = r.get("asin")
            if not asin:
                r["other_sellers"] = []
                continue


            if OTHER_SELLERS_CACHE.get(asin) is None:
                print("🧾 Scraping AOD for ASIN:", asin)


                aod_page = None
                try:
                    aod_page = context.new_page()


                    aod_page.goto(
                        f"https://www.amazon.com/dp/{asin}?th=1&psc=1",
                        timeout=NAV_TIMEOUT,
                        wait_until="domcontentloaded",
                    )


                    try:
                        aod_page.wait_for_load_state("networkidle", timeout=8000)
                    except PLTimeout:
                        pass


                    # ❌ No ensure_chicago_location here; ZIP is already fixed at context.


                    # 🔒 HARD LOCK ASIN after redirect
                    resolved_asin = get_asin_from_url(aod_page.url) or asin
                    asin = resolved_asin

                    sellers = parse_other_sellers(context, aod_page) or []
                    OTHER_SELLERS_CACHE[asin] = sellers


                    print(f"✅ Cached {len(sellers)} sellers for {asin}")


                except Exception as e:
                    print("❌ Failed AOD for", asin, e)
                    OTHER_SELLERS_CACHE[asin] = []


                finally:
                    if aod_page:
                        aod_page.close()


            r["asin"] = asin
            r["final_url"] = f"https://www.amazon.com/dp/{asin}"
            r["other_sellers"] = OTHER_SELLERS_CACHE.get(asin, [])




    return final_results


# ================================
# Batching Utilities
# ================================
def create_batches(links, batch_size):
    """Split links into batches."""
    batches = []
    for i in range(0, len(links), batch_size):
        batches.append(links[i : i + batch_size])
    return batches



# ================================
# Category-Based Batch Scraping
# ================================
def scrape_batch_for_category(
    context, page, category, batch_links, batch_num, total_batches
):
    """Scrape a single batch and return results list."""


    batch_results = []


    for idx, entry in enumerate(batch_links, start=1):


        amazon_link = entry.get("amazon_link")


        print(f"\n{'─'*60}")
        print(
            f"[{category.upper()}] Batch {batch_num}/{total_batches} – Item {idx}/{len(batch_links)}"
        )
        print(f"🔗 {amazon_link[:70]}")
        print(f"{'─'*60}")


        normalized_link = normalize_amazon_link(context, amazon_link)


        if not normalized_link:
            print("❌ Failed to normalize link")
            continue


        try:
            page.goto(
                normalized_link, timeout=NAV_TIMEOUT, wait_until="domcontentloaded"
            )


            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except PLTimeout:
                pass


            ensure_chicago_location(context, page)


            base_meta = {
                "product_url": entry.get("product_url"),
                "source_link": amazon_link,
                "original_link": amazon_link,
                "category": category,
                "input_asin": entry.get("asin"),
                "input_title": entry.get("title"),
            }


            variants = collect_variants_for_product(context, page, base_meta)


            if variants:
                batch_results.extend(variants)
                print(f"✅ Captured {len(variants)} variant(s)")
            else:
                print("⚠️ No variants extracted")


        except Exception as e:
            print(f"❌ Error scraping: {e}")
            traceback.print_exc()


        time.sleep(ITEM_DELAY)


    return batch_results



def scrape_category_with_batching(category, links):
    """Scrape category with batching and category-specific output."""


    batches = create_batches(links, BATCH_SIZE)
    total_batches = len(batches)


    category_folder = os.path.join(OUTPUT_DIR, category)
    ensure_dir(category_folder)


    all_products_file = os.path.join(category_folder, f"{category}_all_products.json")


    total_processed = 0

    # 🔄 Reset other-sellers cache per category run (covers multi-category runs).
    global OTHER_SELLERS_CACHE
    OTHER_SELLERS_CACHE = {}


    for batch_num, batch_links in enumerate(batches, start=1):


        print(f"\n{'='*60}")
        print(f"🚀 Starting {category.upper()} - Batch {batch_num}/{total_batches}")
        print(f"📦 Processing {len(batch_links)} products")
        print(f"{'='*60}")


        with sync_playwright() as p:
            browser = p.chromium.launch(headless=HEADLESS)
            context = browser.new_context(
                viewport={"width": 1920, "height": 1080},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            )

            # 🔒 Configure ZIP ONCE per context (per batch)
            configured = configure_zip_once(context)
            if configured:
                print("📍 ZIP locked to Chicago for this batch")
            else:
                print("⚠ ZIP setup failed for batch, continuing anyway")

            page = context.new_page()


            try:
                results = scrape_batch_for_category(
                    context, page, category, batch_links, batch_num, total_batches
                )


                # Save batch file
                batch_file = os.path.join(category_folder, f"batch_{batch_num}.json")


                save_json(batch_file, results)
                print(f"\n💾 Saved batch to: {batch_file}")


                # Append to category master file
                append_to_json(all_products_file, results)
                print(f"💾 Appended to: {all_products_file}")


                total_processed += len(results)


                print(f"\n✅ Batch {batch_num} complete: {len(results)} products")


            finally:
                browser.close()
                print(f"🔄 Browser closed after batch {batch_num}")


        # Delay between batches
        if batch_num < total_batches:
            print(f"\n⏸️  Waiting 3 seconds before next batch...\n")
            time.sleep(3)


    print(f"\n{'='*60}")
    print(f"✅ {category.upper()} COMPLETE")
    print(f"📊 Total products saved: {total_processed}")
    print(f"📁 Output folder: {category_folder}")
    print(f"{'='*60}")



# ================================
# Main Entry Point
# ================================
def main():
    print("\n" + "=" * 60)
    print("🚀 Amazon Full Scraper — KIND Folder Mode")
    print("=" * 60 + "\n")


    KIND_INPUT_FOLDER = "products"  # 👈 folder containing Kind JSONs


    print(f"📂 Loading Kind folder: {KIND_INPUT_FOLDER}\n")


    categorized_entries = load_kind_folder(KIND_INPUT_FOLDER)


    if not categorized_entries:
        print("❌ No Amazon links found in folder")
        return


    for category, entries in categorized_entries.items():
        print("\n" + "=" * 60)
        print(f"🎯 CATEGORY: {category}")
        print(f"📊 Total entries: {len(entries)}")
        print(f"📦 Batches: {(len(entries) + BATCH_SIZE - 1) // BATCH_SIZE}")
        print(f"💾 Output: {OUTPUT_DIR}/{category}/")
        print("=" * 60)


        scrape_category_with_batching(category, entries)


    print("\n" + "=" * 60)
    print("🎉 ALL CATEGORIES COMPLETE")
    print(f"📁 All results saved to: {OUTPUT_DIR}/")
    print("=" * 60 + "\n")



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



# if __name__ == "__main__":
#     url = "https://redir.pricespider.com/redirect/?cid=62d6c4986d2448000d8beb1c&iid=14be94b1-277e-442d-b48c-36c50ca41662&v=2.13.15&pmid=146546859&price=5.28&stockStatus=1&widgetType=lightbox&t=6601&postalCode=60601&n=0&tidp=_ga&tid=GA1.1.118121423.1769498491&_=1769499471090"   # put your link here
#     scrape_single_amazon_link(url)


if __name__ == "__main__": 
    main()
