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
        self.h2t.body_width = 0

    ROTATING_FINGERPRINTS = [
        {
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "viewport": {"width": 1366, "height": 768}
        },
        {
            "user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "viewport": {"width": 1440, "height": 900}
        },
        {
            "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "viewport": {"width": 1280, "height": 720}
        }
    ]

    async def get_random_fingerprint(self):
        return random.choice(self.ROTATING_FINGERPRINTS)

    async def smart_delay(self):
        """Human-like delays"""
        await asyncio.sleep(random.uniform(3, 8))

    async def apply_stealth(self, page):
        await page.add_init_script("""
            // Remove webdriver detection
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
            Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
            
            // Fake Chrome
            window.chrome = {runtime: {}};
            
            // Human mouse movements
            let lastX = 0, lastY = 0;
            setInterval(() => {
                const x = Math.random() * window.innerWidth;
                const y = Math.random() * window.innerHeight;
                const event = new MouseEvent('mousemove', {clientX: x, clientY: y});
                document.dispatchEvent(event);
            }, 1500);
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
        "title": [
            "#productTitle", "h1.a-size-large", ".BHx2gu", "._1AtVbE",
            ".product-title", "[itemprop='name']", ".pdp-title",
            "[data-product-title]", ".product__title"
        ],
        "price": [
            ".a-price-whole", "._30jeq3", "._1YokD2 ._3LWZlK",
            ".price", "[itemprop='price']", ".product-price"
        ]
    }

    async def try_common_selectors(self, page) -> Optional[ProductData]:
        for title_sel in self.COMMON_PRODUCT_SELECTORS["title"]:
            try:
                el = page.locator(title_sel).first
                if await el.count() > 0:
                    title = (await el.inner_text()).strip()
                    if title and len(title) > 5 and "warranty" not in title.lower():
                        print(f"Title: {title[:50]}...")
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
            if not re.search(r'(₹|\$|price|mrp)', html, re.I):
                return None
            
            markdown = self.h2t.handle(html)[:4000]
            completion = self.client.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=[{
                    "role": "user",
                    "content": f"""Extract MAIN PRODUCT only.
URL: {url}
Return ONLY JSON:
{{"is_product": true, "name": "Product", "price": "₹1234"}}
No product: {{"is_product": false}}
HTML: {markdown}"""
                }],
                max_tokens=300,
                temperature=0.1
            )
            
            content = completion.choices[0].message.content.strip()
            json_match = re.search(r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}', content, re.DOTALL)
            if json_match:
                data = json.loads(json_match.group())
                if (data.get("is_product") and data.get("name") and 
                    data.get("price") and re.search(r'₹?\d', data["price"])):
                    return ProductData(
                        url=url, name=data["name"].strip(),
                        price=data["price"].strip(),
                        numeric_price=self.clean_price(data["price"]),
                        currency="INR", source="llm"
                    )
        except Exception as e:
            print(f"LLM error: {e}")
        return None

    async def debug_page(self, page, url: str):
        try:
            title = await page.title()
            print(f"{url.split('/')[-1]} | Title: {title[:40]}")
        except: pass

    async def scrape_single_page(self, page, url: str) -> Optional[ProductData]:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight/2)")
            await asyncio.sleep(random.uniform(1, 3))

            await self.debug_page(page, url)

            result = await self.try_common_selectors(page)
            if result and result.name: 
                result.url = url
                return result

            html = await page.content()
            schema_result = self.extract_schema(html)
            if schema_result:
                schema_result.url = url
                return schema_result

            return await self.llm_fallback(html, url)

        except Exception as e:
            print(f"Error {url.split('/')[-1]}: {e}")
            return None

    PRODUCT_PATTERNS = {
        "amazon": ["/dp/", "/gp/product/", "ref=sr_1_"],
        "flipkart": ["/p/", "/_/", "?pid="]
    }

    async def extract_product_links(self, category_url: str, max_links: int = 50, max_pages: int = 2) -> List[str]:
        all_links = set()
        fingerprint = await self.get_random_fingerprint()
        
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            #FIXED: Only valid parameters
            context = await browser.new_context(
                user_agent=fingerprint["user_agent"],
                viewport=fingerprint["viewport"]
            )
            page = await context.new_page()
            await self.apply_stealth(page)
            
            is_flipkart = "flipkart" in category_url.lower()
            patterns = self.PRODUCT_PATTERNS["flipkart"] if is_flipkart else self.PRODUCT_PATTERNS["amazon"]
            
            for page_num in range(1, max_pages + 1):
                if page_num == 1:
                    current_url = category_url
                else:
                    parsed = urlparse(category_url)
                    query = f"{parsed.query}&page={page_num}" if parsed.query else f"page={page_num}"
                    current_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{query}"
                
                print(f"Page {page_num}: {current_url}")
                try:
                    await page.goto(current_url, wait_until="networkidle", timeout=60000)
                    await self.smart_delay()
                    
                    if is_flipkart:
                        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        await asyncio.sleep(2)
                    
                    html = await page.content()
                    soup = BeautifulSoup(html, "html.parser")
                    
                    found_count = 0
                    for a in soup.find_all("a", href=True):
                        href = a["href"].lower()
                        if any(pattern in href for pattern in patterns):
                            full_url = urljoin(current_url, a["href"])
                            parsed_url = urlparse(full_url)
                            clean_url = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}"
                            if clean_url not in all_links and len(all_links) < max_links:
                                all_links.add(clean_url)
                                found_count += 1
                    
                    print(f"  → +{found_count} links (total: {len(all_links)})")
                    if len(all_links) >= max_links: break
                        
                except Exception as e:
                    print(f"Page {page_num}: {e}")
                    
            await browser.close()
        
        print(f"Total: {len(all_links)} URLs")
        return list(all_links)

    async def worker(self, semaphore: asyncio.Semaphore, urls: List[str]):
        fingerprint = await self.get_random_fingerprint()
        
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=fingerprint["user_agent"],
                viewport=fingerprint["viewport"]
            )
            
            for url in urls:
                async with semaphore:
                    if url in self.seen_urls: continue
                    self.seen_urls.add(url)
                    
                    page = await context.new_page()
                    await self.apply_stealth(page)
                    product = await self.scrape_single_page(page, url)
                    await page.close()
                    await self.smart_delay()
                    
                    if product and product.name:
                        self.results.append(product)
                        print(f"{product.source}: {product.name[:50]}... | ₹{product.numeric_price or 'N/A'}")
                    else:
                        print(f"No product: {url.split('/')[-1]}")

            await browser.close()

    async def scrape_category(self, category_url: str, max_links: int = 50, max_pages: int = 2, max_concurrency: int = 2):
        print(f"Scraping: {category_url}")
        product_urls = await self.extract_product_links(category_url, max_links, max_pages)
        if not product_urls: return

        semaphore = asyncio.Semaphore(max_concurrency)
        chunk_size = max_concurrency * 2
        
        for i in range(0, len(product_urls), chunk_size):
            chunk = product_urls[i:i+chunk_size]
            tasks = [self.worker(semaphore, [url]) for url in chunk]
            await asyncio.gather(*tasks)

        await self.save_results()

    async def save_results(self):
        if not self.results: 
            print("No results")
            return
            
        df = pd.DataFrame([{
            "url": r.url, "name": r.name, "price_text": r.price,
            "price_numeric": r.numeric_price, "currency": r.currency, "source": r.source
        } for r in self.results]).sort_values("price_numeric")
        
        filename = f"products_{pd.Timestamp.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        df.to_excel(filename, index=False)
        print(f"Saved {len(self.results)} products to {filename}")

async def main():
    api_key = os.getenv('API_KEY')
    if not api_key:
        print("Set: export GROQ_API_KEY=your_key")
        return
    
    scraper = UniversalProductScraper(api_key)
    category_url = input("Category URL (Enter=Amazon TVs): ").strip()
    if not category_url:
        category_url = "https://www.amazon.in/s?bbn=81107433031&rh=n%3A81107433031%2Cp_85%3A10440599031"
    
    await scraper.scrape_category(category_url)

if __name__ == "__main__":
    asyncio.run(main())
