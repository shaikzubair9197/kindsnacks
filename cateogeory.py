import json
import time
import pandas as pd
from pathlib import Path
from playwright.sync_api import sync_playwright

HEADLESS = False


# -----------------------------------------------------------
# 1) LOAD PRODUCTS BATCH-BY-BATCH
# -----------------------------------------------------------
def load_all_products(page, category_url):
    page.goto(category_url)
    page.wait_for_load_state("load")
    time.sleep(2)

    product_urls = set()

    while True:
        time.sleep(2)

        products = page.query_selector_all(".product-card__inner")
        for prod in products:
            link_elem = prod.query_selector("a.default-link")
            if not link_elem:
                continue
            rel = link_elem.get_attribute("href")
            full_url = "https://www.kindsnacks.com" + rel
            product_urls.add(full_url)

        print(f"🟦 Collected: {len(product_urls)}")

        see_more = page.query_selector(".ajax-card-grid__more-link a.default-link")
        if not see_more:
            print("✅ SEE MORE disappeared — all loaded.")
            break

        print("➡ Clicking SEE MORE...")
        try:
            see_more.click(force=True, timeout=5000)
        except Exception as e:
            print(f"⚠ Retrying SEE MORE… {e}")
            time.sleep(1)
            try:
                see_more.click(force=True)
            except:
                print("❌ SEE MORE permanently failed.")
                break

    return list(product_urls)

def extract_amazon(page, product_url):

    try:
        page.goto(product_url, timeout=60000)
        page.wait_for_load_state("load")
        time.sleep(2)

        # ========== Extract Title ==========
        title_elem = page.query_selector("h1.pdp-hero__product-name")
        title = title_elem.inner_text().strip() if title_elem else None

        # ========== Extract Image ==========
        img_elem = page.query_selector("img.pdp-hero-slide__image")
        img_url = img_elem.get_attribute("src") if img_elem else None

        # ========== Open Where To Buy widget ==========
        wtb_btn = page.wait_for_selector(".ps-widget", timeout=10000)
        wtb_btn.click(force=True)
        time.sleep(3)

        # ========== Switch to FIND NEARBY tab (force click) ==========
        nearby_tab = page.query_selector("h2.ps-local-heading")
        if nearby_tab:
            try:
                nearby_tab.click(force=True)
                time.sleep(2)
            except:
                print("⚠ Couldn't click tab normally — using JS")
                page.evaluate("el => el.click()", nearby_tab)
                time.sleep(2)

        # ========== Fill LOCATION ==========
        loc_input = page.wait_for_selector("input.ps-map-location-textbox", timeout=10000)
        loc_input.fill("60601")
        time.sleep(1)

        search_btn = page.query_selector("span.ps-map-location-button")
        if search_btn:
            search_btn.click(force=True)
            time.sleep(4)

        # ========== Amazon Block ==========
        amazon_block = page.wait_for_selector(
            'div.ps-online-seller-details-wrapper[data-retailer="Amazon.com"]',
            timeout=10000
        )

        buy_btn = amazon_block.query_selector("button.ps-online-buy-button")
        if not buy_btn:
            print("⚠ Amazon button not found")
            return {"title": title, "image": img_url, "amazon": None}

        with page.expect_popup() as popup_info:
            buy_btn.click(force=True)

        popup = popup_info.value
        final_url = popup.url
        popup.close()

        return {
            "title": title,
            "image": img_url,
            "amazon": final_url
        }

    except Exception as e:
        print(f"⚠ Popup extract failed: {e}")
        return {
            "title": title if "title" in locals() else None,
            "image": img_url if "img_url" in locals() else None,
            "amazon": None
        }


# -----------------------------------------------------------
# 3) SCRAPE ONE CATEGORY
# -----------------------------------------------------------
def scrape_category(page, category_name, category_url):

    print(f"\n==============================")
    print(f"SCRAPING CATEGORY: {category_name}")
    print("==============================\n")

    # Create folder for this category
    folder = Path(f"kind_products/{category_name.replace(' ', '_')}")
    folder.mkdir(parents=True, exist_ok=True)

    # STEP 1 – Get product links
    product_urls = load_all_products(page, category_url)

    # Save links.json
    with open(folder / "links.json", "w") as f:
        json.dump(product_urls, f, indent=2)

    print(f"📁 Saved {len(product_urls)} product links to {folder}/links.json")

    # STEP 2 – Get Amazon link for each product
    results = []

    for i, url in enumerate(product_urls, start=1):
        print(f"[{i}/{len(product_urls)}] {url}")
        amz = extract_amazon(page, url)
        print(f"  → Amazon: {amz}")

        results.append({
            "product_url": url,
            "amazon_link": amz
        })

    # Save results.json
    with open(folder / "results.json", "w") as f:
        json.dump(results, f, indent=2)

    print(f"📁 Saved product+Amazon data to {folder}/results.json")

    return results


# -----------------------------------------------------------
# 4) PROCESS ALL CATEGORIES
# -----------------------------------------------------------
def run_all_categories():

    with open("kind_categories.json", "r") as f:
        categories = json.load(f)

    Path("products").mkdir(exist_ok=True)

    all_results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        page = browser.new_page()

        for cat in categories:

            # Accept BOTH "name" and "category"
            name = cat.get("name") or cat.get("category")
            url = cat.get("url")

            if not name or not url:
                print(f"❌ Invalid category entry: {cat}")
                continue

            # Clean folder-safe name
            safe_name = name.replace("/", "-").replace(" ", "_")

            print(f"\n📂 Scraping category: {name}")

            results = scrape_category(page, name, url)
            all_results.extend(results)

            # Save per-category file
            with open(f"products/{safe_name}.json", "w") as f:
                json.dump(results, f, indent=2)

        browser.close()

    # Save global file
    with open("all_products.json", "w") as f:
        json.dump(all_results, f, indent=2)

    print("\n🎉 DONE — ALL CATEGORIES SCRAPED!")
    print("📁 Output saved inside `products/` + all_products.json")

# RUN
if __name__ == "__main__":
    run_all_categories()
