"""
Directory Scraper for ScrapeX
Extracts business listings from directories like Chamber of Commerce, tourism sites, etc.

Step 2 change (get through the walls): directory pages are fetched in
a real browser as a first class path through browser_fetch, with wall
detection at every step. A page that refuses automated visitors is
reported with status "walled" and a reason, never as a silent empty
directory. Listings also keep their name, phone, address, and profile
link when a directory does not hand out an external website, which is
how most chamber and directory listing pages actually work.
"""

import requests
from bs4 import BeautifulSoup
import json
import re
from typing import Dict, List, Optional
from datetime import datetime
import logging
from urllib.parse import urljoin, urlparse

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False
    logging.warning("Playwright not available")

try:
    from browser_fetch import fetch_page_with_browser, detect_wall
    BROWSER_FETCH_AVAILABLE = True
except ImportError:
    BROWSER_FETCH_AVAILABLE = False
    fetch_page_with_browser = None
    detect_wall = None
    logging.warning("browser_fetch module not available")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class DirectoryScraper:
    """
    Scrapes business directories to extract lists of businesses

    Supports:
    - Chamber of Commerce member directories
    - Tourism websites (hotels, restaurants, attractions)
    - Business association directories
    - Industry-specific directories
    - Yellow Pages style listings
    """

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        })
        self.timeout = 15

    def scrape_directory(self, directory_url: str, directory_type: Optional[str] = None) -> Dict:
        """
        Scrape a business directory page

        Args:
            directory_url: URL of the directory page
            directory_type: Optional type hint (chamber, tourism, association, etc.)

        Returns:
            Dict with list of businesses found. Status is one of:
            "success" (listings found), "walled" (a bot wall refused
            the visit, with wall_reason saying what answered), or
            "failed" (the page loaded but held no listings, or the
            visit errored).
        """
        logger.info(f"Scraping directory: {directory_url}")

        # Step 1: Try HTTP (fast)
        http_result = self._try_http_scrape_directory(directory_url, directory_type)
        if http_result.get('status') == 'success' and len(http_result.get('businesses', [])) > 0:
            logger.info(f"HTTP scrape successful - found {len(http_result['businesses'])} businesses")
            return http_result

        # Step 2: Try a real browser visit (first class path, not a
        # last resort: most directories that wall the plain fetch open
        # for a browser that behaves like a visitor)
        browser_result = self._try_browser_scrape_directory(directory_url, directory_type)
        if browser_result.get('status') == 'success' and len(browser_result.get('businesses', [])) > 0:
            logger.info(f"Browser scrape successful - found {len(browser_result['businesses'])} businesses")
            return browser_result

        # Step 3: Nothing worked. Say plainly which wall stood, if one
        # did, instead of returning a silent empty success.
        if browser_result.get('status') == 'walled' or http_result.get('status') == 'walled':
            wall_reason = (browser_result.get('wall_reason')
                           or http_result.get('wall_reason')
                           or 'bot wall')
            logger.warning(f"Directory is walled: {directory_url} ({wall_reason})")
            return {
                'directory_url': directory_url,
                'status': 'walled',
                'wall_reason': wall_reason,
                'businesses': [],
                'total_found': 0,
                'message': (f'This directory is behind a bot wall ({wall_reason}). '
                            'It would not open for an automated visitor, even in a '
                            'real browser, so no listings could be read.'),
                'scraped_at': datetime.now().isoformat()
            }

        logger.warning(f"Failed to scrape directory: {directory_url}")
        return {
            'directory_url': directory_url,
            'status': 'failed',
            'businesses': [],
            'total_found': 0,
            'message': 'The page loaded but no business listings could be extracted from it',
            'scraped_at': datetime.now().isoformat()
        }

    def _try_http_scrape_directory(self, directory_url: str, directory_type: Optional[str] = None) -> Dict:
        """HTTP scraping for directory pages, with honest wall detection"""
        try:
            response = self.session.get(directory_url, timeout=self.timeout)

            # A wall is a wall, whatever the page claims: name it.
            if detect_wall is not None:
                wall = detect_wall(response.status_code, response.text)
                if wall:
                    logger.warning(f"HTTP directory fetch walled: {wall}")
                    return {
                        'status': 'walled',
                        'wall_reason': wall,
                        'http_status': response.status_code,
                        'businesses': []
                    }

            if response.status_code >= 400:
                return {'status': 'failed', 'error': f'HTTP {response.status_code}'}

            soup = BeautifulSoup(response.content, 'html.parser')

            # Extract businesses from the directory
            businesses = self._extract_business_listings(soup, directory_url)

            # Try to find pagination and additional pages
            pagination_urls = self._extract_pagination_urls(soup, directory_url)

            return {
                'directory_url': directory_url,
                'directory_type': directory_type or self._detect_directory_type(soup),
                'scraped_at': datetime.now().isoformat(),
                'scraping_method': 'http_request',
                'businesses': businesses,
                'total_found': len(businesses),
                'pagination_urls': pagination_urls,
                'has_more_pages': len(pagination_urls) > 0,
                'status': 'success'
            }

        except Exception as e:
            logger.warning(f"HTTP directory scrape failed: {e}")
            return {'status': 'failed', 'error': str(e)}

    def _try_browser_scrape_directory(self, directory_url: str, directory_type: Optional[str] = None) -> Dict:
        """Browser scraping for directory pages, through browser_fetch"""
        if BROWSER_FETCH_AVAILABLE:
            fetched = fetch_page_with_browser(directory_url)

            if fetched.get('status') == 'walled':
                return {
                    'status': 'walled',
                    'wall_reason': fetched.get('wall_reason'),
                    'http_status': fetched.get('http_status'),
                    'businesses': []
                }

            if fetched.get('status') != 'ok':
                return {'status': 'failed', 'error': fetched.get('error') or 'Browser visit failed'}

            soup = BeautifulSoup(fetched.get('html') or '', 'html.parser')

            businesses = self._extract_business_listings(soup, directory_url)
            pagination_urls = self._extract_pagination_urls(soup, directory_url)

            return {
                'directory_url': directory_url,
                'directory_type': directory_type or self._detect_directory_type(soup),
                'scraped_at': datetime.now().isoformat(),
                'scraping_method': 'browser',
                'businesses': businesses,
                'total_found': len(businesses),
                'pagination_urls': pagination_urls,
                'has_more_pages': len(pagination_urls) > 0,
                'status': 'success'
            }

        # Fallback if the shared module is somehow missing: the older
        # inline browser attempt, kept so the door still has a browser
        # path.
        if PLAYWRIGHT_AVAILABLE:
            return self._try_browser_scrape_directory_legacy(directory_url, directory_type)

        return {'status': 'failed', 'error': 'No browser fetch available'}

    def _try_browser_scrape_directory_legacy(self, directory_url: str, directory_type: Optional[str] = None) -> Dict:
        """Browser automation scraping for directory pages (original inline version)"""
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=['--disable-blink-features=AutomationControlled', '--no-sandbox']
                )

                page = browser.new_page()

                # Add stealth scripts
                page.add_init_script("""
                    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                    Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
                """)

                # Navigate
                page.goto(directory_url, wait_until='load', timeout=20000)
                page.wait_for_timeout(3000)  # Wait for dynamic content

                # Scroll to load lazy-loaded content
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(2000)

                # Get content
                content = page.content()

                browser.close()

                soup = BeautifulSoup(content, 'html.parser')

                # Extract businesses
                businesses = self._extract_business_listings(soup, directory_url)
                pagination_urls = self._extract_pagination_urls(soup, directory_url)

                return {
                    'directory_url': directory_url,
                    'directory_type': directory_type or self._detect_directory_type(soup),
                    'scraped_at': datetime.now().isoformat(),
                    'scraping_method': 'browser_automation',
                    'businesses': businesses,
                    'total_found': len(businesses),
                    'pagination_urls': pagination_urls,
                    'has_more_pages': len(pagination_urls) > 0,
                    'status': 'success'
                }

        except Exception as e:
            logger.error(f"Browser directory scrape failed: {e}")
            return {'status': 'failed', 'error': str(e)}

    def _extract_business_listings(self, soup: BeautifulSoup, base_url: str) -> List[Dict]:
        """
        Extract business listings from directory page

        Looks for common patterns:
        - Links to business websites
        - Business names
        - Phone numbers
        - Addresses
        - Categories

        A listing counts when it carries a name plus at least one way
        to reach the business: an external website, a profile page on
        the directory itself, a phone, or an address. Most directories
        link to their own profile pages instead of handing out the
        business's website, and the old website-only rule threw those
        listings away.
        """
        businesses = []
        seen_keys = set()

        def listing_key(business):
            return (business.get('website')
                    or business.get('profile_url')
                    or ((business.get('business_name') or '').lower(),
                        business.get('phone')))

        # Strategy 1: Find structured listings (most directories use these)
        listing_containers = soup.find_all(['div', 'li', 'article'], class_=re.compile(
            r'member|business|listing|company|directory-item|result', re.I
        ))

        for container in listing_containers:
            business = self._extract_business_from_container(container, base_url)
            if business:
                key = listing_key(business)
                if key not in seen_keys:
                    businesses.append(business)
                    seen_keys.add(key)

        # Strategy 2: Find all links that look like business websites
        if len(businesses) < 5:  # Fallback if structured extraction didn't work
            all_links = soup.find_all('a', href=True)
            for link in all_links:
                href = link.get('href', '')
                text = link.get_text().strip()

                # Skip navigation, social media, and internal links
                if self._is_business_link(href, text):
                    full_url = urljoin(base_url, href)

                    if full_url not in seen_keys and self._is_external_url(full_url, base_url):
                        businesses.append({
                            'business_name': text[:200] if text else None,
                            'website': full_url,
                            'profile_url': None,
                            'phone': None,
                            'address': None,
                            'category': None,
                            'source': 'link_extraction'
                        })
                        seen_keys.add(full_url)

        logger.info(f"Extracted {len(businesses)} business listings")
        return businesses[:500]  # Limit to prevent memory issues

    def _extract_business_from_container(self, container, base_url: str) -> Optional[Dict]:
        """Extract business data from a listing container"""
        business = {
            'business_name': None,
            'website': None,
            'profile_url': None,
            'phone': None,
            'address': None,
            'category': None,
            'source': 'structured_extraction'
        }

        # Extract business name
        name_elem = container.find(['h2', 'h3', 'h4', 'a'], class_=re.compile(r'name|title|business', re.I))
        if not name_elem:
            name_elem = container.find(['h2', 'h3', 'h4'])
        if name_elem:
            business['business_name'] = name_elem.get_text().strip()[:200]

        # Extract website URL
        website_link = container.find('a', href=True, text=re.compile(r'website|visit|view', re.I))
        if not website_link:
            website_link = container.find('a', class_=re.compile(r'website|url|link', re.I))
        if not website_link:
            # Look for any external link
            for link in container.find_all('a', href=True):
                href = link.get('href')
                if self._is_external_url(urljoin(base_url, href), base_url):
                    website_link = link
                    break

        if website_link:
            business['website'] = urljoin(base_url, website_link.get('href'))
        else:
            # No external website: keep the directory's own profile
            # page for this business, when the listing links to one.
            # That page carries the phone and address, and it is a
            # real way to reach the business.
            for link in container.find_all('a', href=True):
                href = link.get('href', '')
                if not href or href.startswith(('#', 'mailto:', 'tel:', 'javascript:')):
                    continue
                full_url = urljoin(base_url, href)
                if not self._is_external_url(full_url, base_url):
                    business['profile_url'] = full_url
                    break

        # Extract phone
        phone_pattern = r'\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}'
        phone_match = re.search(phone_pattern, container.get_text())
        if phone_match:
            business['phone'] = phone_match.group(0)

        # Extract address
        address_elem = container.find(class_=re.compile(r'address|location', re.I))
        if address_elem:
            business['address'] = address_elem.get_text().strip()[:300]

        # Extract category
        category_elem = container.find(class_=re.compile(r'category|type|industry', re.I))
        if category_elem:
            business['category'] = category_elem.get_text().strip()[:100]

        # Keep the listing when it names a business and gives at
        # least one way to reach it
        if business['business_name'] and (business['website'] or business['profile_url']
                                         or business['phone'] or business['address']):
            return business

        return None

    def _is_business_link(self, href: str, text: str) -> bool:
        """Check if a link is likely a business website"""
        # Skip common non-business links
        skip_patterns = [
            'facebook.com', 'twitter.com', 'instagram.com', 'linkedin.com',
            'youtube.com', 'pinterest.com', 'tiktok.com',
            'mailto:', 'tel:', 'javascript:', '#',
            '/login', '/register', '/about', '/contact', '/privacy', '/terms',
            '.pdf', '.jpg', '.png', '.gif'
        ]

        href_lower = href.lower()
        for pattern in skip_patterns:
            if pattern in href_lower:
                return False

        # Must have a domain
        if not re.search(r'https?://', href) and not href.startswith('www.'):
            return False

        return True

    def _is_external_url(self, url: str, base_url: str) -> bool:
        """Check if URL is external to the directory site"""
        try:
            url_domain = urlparse(url).netloc
            base_domain = urlparse(base_url).netloc
            return url_domain != base_domain and len(url_domain) > 0
        except:
            return False

    def _extract_pagination_urls(self, soup: BeautifulSoup, base_url: str) -> List[str]:
        """Extract pagination URLs for additional pages"""
        pagination_urls = []

        # Look for pagination links
        pagination = soup.find(['div', 'nav', 'ul'], class_=re.compile(r'pag', re.I))
        if pagination:
            for link in pagination.find_all('a', href=True):
                href = link.get('href')
                if href and not href.startswith('#'):
                    full_url = urljoin(base_url, href)
                    if full_url not in pagination_urls and full_url != base_url:
                        pagination_urls.append(full_url)

        return pagination_urls[:20]  # Limit pagination

    def _detect_directory_type(self, soup: BeautifulSoup) -> str:
        """Auto-detect directory type from content"""
        text = soup.get_text().lower()

        if 'chamber of commerce' in text or 'chamber' in text:
            return 'chamber_of_commerce'
        elif 'tourism' in text or 'visitor' in text or 'travel' in text:
            return 'tourism'
        elif 'association' in text or 'member' in text:
            return 'association'
        elif 'yellow pages' in text or 'business directory' in text:
            return 'yellow_pages'
        else:
            return 'general_directory'

    def scrape_multiple_pages(self, directory_url: str, max_pages: int = 10) -> Dict:
        """
        Scrape a directory with pagination

        Args:
            directory_url: Starting directory URL
            max_pages: Maximum number of pages to scrape

        Returns:
            Combined results from all pages. Status is "success" when
            at least the first page produced listings, "walled" when
            the first page is behind a bot wall (with wall_reason),
            or "failed" when the first page could not be read at all.
            A walled first page is never dressed up as an empty
            success again: that silent zero is what hid a month of
            downtime behind a green looking result.
        """
        all_businesses = []
        seen_keys = set()
        pages_scraped = 0
        pages_walled = 0

        def listing_key(business):
            return (business.get('website')
                    or business.get('profile_url')
                    or ((business.get('business_name') or '').lower(),
                        business.get('phone')))

        # Scrape first page
        result = self.scrape_directory(directory_url)

        if result.get('status') == 'walled':
            return {
                'directory_url': directory_url,
                'status': 'walled',
                'wall_reason': result.get('wall_reason'),
                'message': result.get('message'),
                'pages_scraped': 0,
                'total_businesses': 0,
                'businesses': [],
                'scraped_at': datetime.now().isoformat()
            }

        if result.get('status') != 'success':
            return {
                'directory_url': directory_url,
                'status': 'failed',
                'error': result.get('error') or result.get('message') or 'Failed to scrape directory',
                'pages_scraped': 0,
                'total_businesses': 0,
                'businesses': [],
                'scraped_at': datetime.now().isoformat()
            }

        for business in result.get('businesses', []):
            key = listing_key(business)
            if key not in seen_keys:
                all_businesses.append(business)
                seen_keys.add(key)
        pages_scraped += 1

        # Scrape additional pages; a walled later page is counted and
        # noted, not fatal, because the earlier pages already read
        pagination_urls = result.get('pagination_urls', [])
        for page_url in pagination_urls[:max_pages-1]:
            logger.info(f"Scraping page {pages_scraped + 1}: {page_url}")
            page_result = self.scrape_directory(page_url)

            if page_result.get('status') == 'walled':
                pages_walled += 1
                continue

            if page_result.get('status') == 'success':
                for business in page_result.get('businesses', []):
                    key = listing_key(business)
                    if key not in seen_keys:
                        all_businesses.append(business)
                        seen_keys.add(key)
                pages_scraped += 1

        return {
            'directory_url': directory_url,
            'pages_scraped': pages_scraped,
            'pages_walled': pages_walled,
            'total_businesses': len(all_businesses),
            'businesses': all_businesses,
            'scraped_at': datetime.now().isoformat(),
            'status': 'success'
        }


# Test
if __name__ == "__main__":
    scraper = DirectoryScraper()

    # Test on a sample directory
    test_url = "https://example-chamber.com/members"

    print(f"Testing directory scraper on: {test_url}")
    result = scraper.scrape_directory(test_url)

    print(json.dumps(result, indent=2))
    print(f"\nFound {len(result.get('businesses', []))} businesses")
