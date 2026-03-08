import asyncio
import json
import re
import random
import pandas as pd
from bs4 import BeautifulSoup
from urllib.parse import urljoin
from playwright.async_api import async_playwright
from groq import Groq
import html2text

GROQ_API_KEY = "API_KEY"  
CONCURRENCY = 5
client = Groq(api_key=GROQ_API_KEY)

h2t = html2text.HTML2Text()
h2t.ignore_links = True
h2t.ignore_images = False

OUTPUT_FILE_XLSX = "universal_products.xlsx"
results = []

async def apply_stealth(page):
    await page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
    await page.add_init_script("Object.defineProperty(navigator, 'languages', {get: () => ['en-US','en']});")
    await page.add_init_script("Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});")

def clean_price(price_str):
    if not price_str: return None
    cleaned = re.sub(r"[^\d.]", "", str(price_str))
    try:
        return float(cleaned)
    except:
        return None

def normalize_shopify_price(price):
    try:
        price = float(price)
        if price > 1000: 
            price = price / 100
        return price
    except:
        return None

def parse_product_schema(product):
    offers = product.get("offers", {})
    if isinstance(offers, list):
        offers = offers[0]
    return {
        "is_product": True,
        "name": product.get("name"),
        "price": offers.get("price"),
        "currency": offers.get("priceCurrency")
    }

def recursive_find_product(data):
    if isinstance(data, dict):
        if data.get("@type") == "Product":
            return parse_product_schema(data)
        for v in data.values():
            result = recursive_find_product(v)
            if result:
                return result
    elif isinstance(data, list):
        for item in data:
            result = recursive_find_product(item)
            if result:
                return result
    return None

def extract_schema(html):
    soup = BeautifulSoup(html, "html.parser")
    scripts = soup.find_all("script", {"type": "application/ld+json"})
    for script in scripts:
        try:
            data = json.loads(script.string)
            product = recursive_find_product(data)
            if product:
                return product
        except:
            continue
    return None

def html_to_clean_markdown(html):
    markdown = h2t.handle(html)
    lines = [line.strip() for line in markdown.split("\n") if len(line.strip()) > 2]
    return "\n".join(lines[:200])

async def extract_with_llama(markdown_content, retries=3, delay=1):
    for attempt in range(retries):
        try:
            completion = client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[
                    {"role":"system",
                     "content":"Extract product info from ecommerce pages. Return JSON: is_product (bool), name (string), price (string), currency (string). JSON only."},
                    {"role":"user", "content": markdown_content[:4000]}
                ],
                response_format={"type":"json_object"}
            )
            return json.loads(completion.choices[0].message.content)
        except Exception as e:
            print(f"LLM attempt {attempt+1} failed:", e)
            await asyncio.sleep(delay)
    return None

def save_to_excel(url, data):
    results.append({
        "url": url,
        "name": data.get("name"),
        "price": data.get("price"),
        "numeric_price": clean_price(data.get("price")),
        "currency": data.get("currency")
    })

def export_excel():
    if results:
        df = pd.DataFrame(results)
        df.to_excel(OUTPUT_FILE_XLSX, index=False)
        print(f"✅ Saved {len(results)} products to {OUTPUT_FILE_XLSX}")

def is_shopify_or_woocommerce(url):
    return any(p in url.lower() for p in ["/product", "/products"])

async def fetch_shopify_json(context, url):
    page = await context.new_page()
    try:
        json_url = url.rstrip("/") + ".js"
        response = await page.goto(json_url)
        if response.status == 200:
            data = await response.json()
            raw_price = data.get("price") or data.get("variants", [{}])[0].get("price")
            return {
                "is_product": True,
                "name": data.get("title"),
                "price": normalize_shopify_price(raw_price),
                "currency": data.get("currency") or "USD"
            }
    except Exception as e:
        print("❌ Shopify JSON fetch failed:", e)
    finally:
        await page.close()
    return None

async def scrape_page(context, url):
    if is_shopify_or_woocommerce(url):
        data = await fetch_shopify_json(context, url)
        if data:
            print("⚡ Shopify/WooCommerce JSON:", data["name"])
            save_to_excel(url, data)
            return

    page = await context.new_page()
    await apply_stealth(page)
    try:
        print("🌐", url)
        await page.goto(url, wait_until="networkidle", timeout=60000)
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(random.uniform(0.5, 2.5))

        html = await page.content()
        schema_data = extract_schema(html)
        if schema_data:
            schema_data["numeric_price"] = clean_price(schema_data.get("price"))
            print("✅ Schema Product:", schema_data["name"])
            save_to_excel(url, schema_data)
            return

        markdown = html_to_clean_markdown(html)
        data = await extract_with_llama(markdown)
        if data and data.get("is_product"):
            data["numeric_price"] = clean_price(data.get("price"))
            print("✨ LLM Product:", data.get("name"))
            save_to_excel(url, data)
        else:
            print("ℹ️ Not a product page")
    except Exception as e:
        print("❌ Error scraping page:", e)
    finally:
        await page.close()

async def worker(context, queue):
    while True:
        url = await queue.get()
        try:
            await scrape_page(context, url)
        except Exception as e:
            print("Worker error:", e)
        queue.task_done()

async def get_product_links(context, category_url, scrolls=3):
    page = await context.new_page()
    links = set()
    try:
        await page.goto(category_url, wait_until="networkidle", timeout=60000)
        for _ in range(scrolls):
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await asyncio.sleep(random.uniform(2, 4))

            html = await page.content()
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href]"):
                href = a.get("href")
                if any(p in href.lower() for p in ["/product", "/products", "/dp/", "/item"]):
                    full_url = urljoin(page.url, href)
                    links.add(full_url)
        return list(links)
    finally:
        await page.close()

async def run_scraper(category_url, concurrency=CONCURRENCY, scrolls=3):
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        )

        product_urls = await get_product_links(context, category_url, scrolls)
        print(f"🔗 Found {len(product_urls)} products")

        queue = asyncio.Queue()
        for url in product_urls:
            queue.put_nowait(url)

        workers = [asyncio.create_task(worker(context, queue)) for _ in range(concurrency)]
        await queue.join()
        for w in workers:
            w.cancel()

        await browser.close()
        export_excel()

if __name__ == "__main__":
    category_url = "https://www.amazon.in/s?i=electronics&bbn=976419031&rh=n%3A5903488031"
    asyncio.run(run_scraper(category_url, concurrency=5, scrolls=3))
