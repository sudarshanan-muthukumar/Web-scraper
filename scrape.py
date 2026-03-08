import asyncio
import json
import re
import random
import pandas as pd
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
from playwright.async_api import async_playwright
from groq import Groq
from dataclasses import dataclass
from typing import Optional, List, Set
import html2text
import os

@dataclass
class ProductData:
    url: str
    name: Optional[str]
    price: Optional[str]
    numeric_price: Optional[float]
    currency: Optional[str]
    source: str = "unknown"

class UniversalProductScraper:
    def __init__(self, groq_api_key: str):
        self.client = Groq(api_key=groq_api_key)
        self.results: List[ProductData] = []
        self.seen_urls: Set[str] = set()
        self.h2t = html2text.HTML2Text()
        self.h2t.ignore_links = True

    async def apply_stealth(self, page):
        """ALL METHODS INCLUDED - stealth evasion"""
        await page.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            Object.defineProperty(navigator, 'languages', {get: () => ['en-US','en']});
            Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
        """)

    def clean_price(self, price_str: str) -> Optional[float]:
        if not price_str: return None
        cleaned = re.sub(r"[^\d.]", "", str(price_str))
        try:
            return float(cleaned)
        except:
            return None

    def extract_schema(self, html: str) -> Optional[ProductData]:
        soup = BeautifulSoup(html, "html.parser")
        scripts = soup.find_all("script", {"type": "application/ld+json"})
        
        def recursive_find_product(data):
            if isinstance(data, dict):
                if data.get("@type") == "Product":
                    offers = data.get("offers", {})
                    if isinstance(offers, list): offers = offers[0]
                    return {
                        "name": data.get("name"),
                        "price": offers.get("price"),
                        "currency": offers.get("priceCurrency", "INR")
                    }
                for v in data.values():
                    result = recursive_find_product(v)
                    if result: return result
            elif isinstance(data, list):
                for item in data:
                    result = recursive_find_product(item)
                    if result: return result
            return None
        
        for script in scripts:
            try:
                data = json.loads(script.string or "")
                product = recursive_find_product(data)
                if product:
                    return ProductData(
                        url="", name=product["name"], 
                        price=str(product["price"]),
                        numeric_price=self.clean_price(product["price"]),
                        currency=product["currency"], source="schema"
                    )
            except: continue
        return None

    COMMON_PRODUCT_SELECTORS = {
        "title": ["#productTitle", "h1.a-size-large", ".product-title", "[itemprop='name']"],
        "price": [".a-price-whole", "#priceblock_ourprice", ".price", "[itemprop='price']"]
    }

    async def try_common_selectors(self, page) -> Optional[ProductData]:
        for title_sel in self.COMMON_PRODUCT_SELECTORS["title"]:
            try:
                el = page.locator(title_sel).first
                if await el.count() > 0:
                    title = (await el.inner_text()).strip()
                    if title and len(title) > 5 and "warranty" not in title.lower():
                        for price_sel in self.COMMON_PRODUCT_SELECTORS["price"]:
                            price_el = page.locator(price_sel).first
                            if await price_el.count() > 0:
                                price = await price_el.inner_text()
                                return ProductData(
                                    url=page.url, name=title, price=price.strip(),
                                    numeric_price=self.clean_price(price),
                                    currency="INR", source="selectors"
                                )
                        return ProductData(url=page.url, name=title, source="title_only")
            except: continue
        return None

    async def llm_fallback(self, html: str, url: str) -> Optional[ProductData]:
        try:
            markdown = self.h2t.handle(html)[:4000]
            completion = self.client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[{
                    "role": "user", "content": f"""Extract MAIN PRODUCT only (ignore warranties).
                    Return JSON: {{"is_product": true, "name": "Product", "price": "₹XX", "currency": "INR"}}
                    No main product: {{"is_product": false}}"""
                }],
                response_format={"type": "json_object"}
            )
            data = json.loads(completion.choices[0].message.content)
            if data.get("is_product"):
                return ProductData(
                    url=url, name=data.get("name"), price=data.get("price"),
                    numeric_price=self.clean_price(data.get("price")),
                    currency=data.get("currency", "INR"), source="llm"
                )
        except Exception as e:
            print(f"LLM failed: {e}")
        return None

    async def scrape_single_page(self, page, url: str) -> Optional[ProductData]:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight/2)")
            await asyncio.sleep(random.uniform(1, 3))

            result = await self.try_common_selectors(page)
            if result and result.name: return result

            html = await page.content()
            schema_result = self.extract_schema(html)
            if schema_result:
                schema_result.url = url
                return schema_result

            return await self.llm_fallback(html, url)
        except Exception as e:
            print(f"Error {url}: {e}")
            return None

    async def extract_product_links(self, category_url: str, max_links: int = 150, max_pages: int = 5) -> List[str]:
        all_links = set()
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
            page = await context.new_page()
            await self.apply_stealth(page)
            
            for page_num in range(1, max_pages + 1):
                if page_num == 1:
                    current_url = category_url
                else:
                    parsed = urlparse(category_url)
                    query = parsed.query + f"&page={page_num}"
                    current_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{query}"
                
                print(f"📄 Scraping page {page_num}: {current_url}")
                try:
                    await page.goto(current_url, wait_until="domcontentloaded", timeout=60000)
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await asyncio.sleep(random.uniform(3, 6))
                    
                    html = await page.content()
                    soup = BeautifulSoup(html, "html.parser")
                    product_patterns = ["/dp/", "/gp/product/", "ref=sr_1_"]
                    
                    for a in soup.find_all("a", href=True):
                        href = a["href"].lower()
                        if any(pattern in href for pattern in product_patterns):
                            full_url = urljoin(current_url, a["href"])
                            parsed = urlparse(full_url)
                            clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                            if len(all_links) < max_links:
                                all_links.add(clean_url)
                    
                    print(f"   → Page {page_num}: {len(all_links)} total links")
                    if len(all_links) >= max_links: break
                except Exception as e:
                    print(f"Page {page_num} failed: {e}")
                    continue
            await browser.close()
        
        print(f"Total: {len(all_links)} unique product URLs")
        return list(all_links)

    async def worker(self, semaphore: asyncio.Semaphore, urls: List[str]):
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
            context = await browser.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
            
            for url in urls:
                async with semaphore:
                    if url in self.seen_urls: continue
                    self.seen_urls.add(url)
                    
                    page = await context.new_page()
                    await self.apply_stealth(page)
                    product = await self.scrape_single_page(page, url)
                    await page.close()
                    
                    if product and product.name:
                        self.results.append(product)
                        print(f"{product.source}: {product.name[:50]}... | ₹{product.numeric_price or 'N/A'}")
                    else:
                        print(f"{url.split('/')[-1]}")
            await browser.close()

    async def scrape_category(self, category_url: str, max_links: int = 150, max_pages: int = 5, max_concurrency: int = 3):
        print(f"Scraping category: {category_url}")
        product_urls = await self.extract_product_links(category_url, max_links, max_pages)
        if not product_urls:
            print("No product URLs found")
            return

        semaphore = asyncio.Semaphore(max_concurrency)
        chunk_size = max_concurrency * 2
        
        for i in range(0, len(product_urls), chunk_size):
            chunk = product_urls[i:i+chunk_size]
            await self.worker(semaphore, chunk)
            await asyncio.sleep(random.uniform(2, 5))

        await self.save_results()
        print(f"\nComplete! Saved {len(self.results)} products")

    async def save_results(self):
        if not self.results: return
        df = pd.DataFrame([{
            "url": r.url, "name": r.name, "price_text": r.price,
            "price_numeric": r.numeric_price, "currency": r.currency, "source": r.source
        } for r in self.results])
        filename = f"products_{pd.Timestamp.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        df.to_excel(filename, index=False)
        print(f"Saved to {filename}")

async def main():
    api_key = "API_KEY"
    if not api_key or api_key == "api_key ":
        print("Set GROQ_API_KEY environment variable")
        return
    
    scraper = UniversalProductScraper(api_key)
    category_url = input("Enter category URL: ").strip()
    if not category_url:
        category_url = "https://www.amazon.in/s?k=samsung+tv"
    
    await scraper.scrape_category(category_url, max_links=150, max_pages=5, max_concurrency=3)

if __name__ == "__main__":
    asyncio.run(main())
