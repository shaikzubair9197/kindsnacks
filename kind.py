from playwright.sync_api import sync_playwright, TimeoutError
import pandas as pd
import time
import json

BASE_URL = "https://www.kindsnacks.com/products/nut-bar"
HEADLESS = False


def get_all_product_pages(page):
    """Scroll category page and return product detail page links."""
    page.goto(BASE_URL)
    page.wait_for_load_state("load")
    time.sleep(2)

    prev_height = -1
    while True:
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        time.sleep(2)
        new_height = page.evaluate("document.body.scrollHeight")
        if new_height == prev_height:
            break
        prev_height = new_height

    cards = page.query_selector_all(".product-card__inner")
    print(f"Found {len(cards)} products")
    items = []

    for prod in cards:
        name_el = prod.query_selector("p.product-card__title")
        url_el = prod.query_selector("a.default-link")

        if not url_el:
            continue

        items.append({
            "name": name_el.inner_text().strip(),
            "url": "https://www.kindsnacks.com" + url_el.get_attribute("href")
        })

    return items


def get_amazon_link_from_product(page, url):
    """Open product detail page, click Where To Buy, capture Amazon redirect URL."""
    try:
        page.goto(url)
        page.wait_for_load_state("load")
        time.sleep(2)

        wtb = page.query_selector(".ps-widget")
        if not wtb:
            print("   ❌ No WHERE TO BUY widget found")
            return None

        # Click with force
        try:
            wtb.click(force=True, timeout=5000)
        except:
            print("   ❌ Click failed")
            return None

        # WAIT for Amazon BUY NOW button
        amazon_btn = None
        try:
            page.wait_for_selector('button.ps-online-buy-button', timeout=7000)
            buttons = page.query_selector_all('button.ps-online-buy-button')

            # Find Amazon specific button via aria-label
            for b in buttons:
                aria = b.get_attribute("aria-label") or ""
                if "amazon" in aria.lower():
                    amazon_btn = b
                    break
        except TimeoutError:
            print("   ❌ No BUY buttons found")
            return None

        if not amazon_btn:
            print("   ❌ Amazon button not found")
            return None

        # Capture redirect popup
        try:
            with page.expect_popup(timeout=8000) as pop:
                amazon_btn.click(force=True)
            new_page = pop.value
            new_page.wait_for_load_state("load")
            link = new_page.url
            new_page.close()
            print(f"   ✅ Amazon link: {link}")
            return link
        except TimeoutError:
            print("   ❌ Popup did not open")
            return None

    except Exception as e:
        print(f"   ❌ Error: {e}")
        return None


def scrape():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        page = browser.new_page()

        # Step 1: get product pages
        products = get_all_product_pages(page)

        output = []
        for idx, item in enumerate(products, 1):
            print(f"\n[{idx}/{len(products)}] {item['name']}")
            amazon = get_amazon_link_from_product(page, item["url"])
            output.append({
                "product_name": item["name"],
                "product_url": item["url"],
                "amazon_link": amazon
            })

        browser.close()
        return output


if __name__ == "__main__":
    data = scrape()
    df = pd.DataFrame(data)
    df.to_csv("kind_amazon_links.csv", index=False)
    with open("kind_amazon_links.json", "w") as f:
        json.dump(data, f, indent=2)
    print("\n✅ DONE — Amazon links saved!")
