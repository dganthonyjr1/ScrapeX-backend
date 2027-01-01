"""
Map Finder for ScrapeX
Discovers businesses by trade and town using OpenStreetMap data
(Nominatim for geocoding, Overpass API for business search).
No API key, no billing. Respects Nominatim and Overpass usage rules:
one geocode per search, a User-Agent that names the app, capped limits.
"""

import logging
import math
import re
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import socket

import requests

# The host network has no IPv6 route, and the main map search host
# resolves to IPv6 first, which fails as "Network is unreachable".
# Force IPv4 for every outbound connection this app makes.
_real_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _real_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)


socket.getaddrinfo = _ipv4_getaddrinfo

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

USER_AGENT = "ScrapeX/1.0 (business finder; https://scrapex.suddenimpactagency.io)"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.nchc.org.tw/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
]

DEFAULT_LIMIT = 25
MAX_LIMIT = 100
MAX_ELEMENTS = 300  # Overpass output cap before dedupe and trim

# Trade words mapped to OpenStreetMap tags. The name keyword fallback in
# _tag_filters always runs alongside these, so a thin tag never means an
# empty result when businesses simply carry the trade in their name.
TRADE_TAG_MAP = {
    'plumber': [('craft', 'plumber')],
    'plumbing': [('craft', 'plumber')],
    'electrician': [('craft', 'electrician')],
    'electrical': [('craft', 'electrician')],
    'hvac': [('craft', 'hvac')],
    'heating': [('craft', 'hvac')],
    'air conditioning': [('craft', 'hvac')],
    'auto repair': [('shop', 'car_repair')],
    'car repair': [('shop', 'car_repair')],
    'mechanic': [('shop', 'car_repair')],
    'lawn care': [('craft', 'gardener')],
    'landscaping': [('craft', 'gardener')],
    'landscaper': [('craft', 'gardener')],
    'pool': [('shop', 'swimming_pool')],
    'pools': [('shop', 'swimming_pool')],
    'pool service': [('shop', 'swimming_pool')],
    'restaurant': [('amenity', 'restaurant'), ('amenity', 'fast_food')],
    'cafe': [('amenity', 'cafe')],
    'coffee shop': [('amenity', 'cafe')],
    'bar': [('amenity', 'bar'), ('amenity', 'pub')],
    'pub': [('amenity', 'pub'), ('amenity', 'bar')],
    'salon': [('shop', 'hairdresser')],
    'hair salon': [('shop', 'hairdresser')],
    'barber': [('shop', 'hairdresser')],
    'barbershop': [('shop', 'hairdresser')],
    'nail salon': [('shop', 'beauty')],
    'dentist': [('amenity', 'dentist')],
    'dental': [('amenity', 'dentist')],
    'doctor': [('amenity', 'doctors'), ('amenity', 'clinic')],
    'clinic': [('amenity', 'clinic'), ('amenity', 'doctors')],
    'pharmacy': [('amenity', 'pharmacy')],
    'lawyer': [('office', 'lawyer')],
    'attorney': [('office', 'lawyer')],
    'law firm': [('office', 'lawyer')],
    'real estate': [('office', 'estate_agent')],
    'realtor': [('office', 'estate_agent')],
    'insurance': [('office', 'insurance')],
    'bank': [('amenity', 'bank')],
    'hotel': [('tourism', 'hotel')],
    'motel': [('tourism', 'motel'), ('tourism', 'hotel')],
    'gym': [('leisure', 'fitness_centre')],
    'fitness': [('leisure', 'fitness_centre')],
    'roofer': [('craft', 'roofer')],
    'roofing': [('craft', 'roofer')],
    'carpenter': [('craft', 'carpenter')],
    'painter': [('craft', 'painter')],
    'locksmith': [('craft', 'locksmith')],
    'photographer': [('craft', 'photographer')],
    'florist': [('shop', 'florist')],
    'bakery': [('shop', 'bakery')],
    'supermarket': [('shop', 'supermarket')],
    'grocery': [('shop', 'supermarket'), ('shop', 'convenience')],
    'convenience store': [('shop', 'convenience')],
    'car dealer': [('shop', 'car')],
    'car dealership': [('shop', 'car')],
    'gas station': [('amenity', 'fuel')],
    'veterinarian': [('amenity', 'veterinary')],
    'vet': [('amenity', 'veterinary')],
    'pet store': [('shop', 'pet')],
    'church': [('amenity', 'place_of_worship')],
    'tattoo': [('shop', 'tattoo')],
    'tires': [('shop', 'tyres')],
    'tire shop': [('shop', 'tyres')],
    'liquor store': [('shop', 'alcohol')],
    'hardware store': [('shop', 'hardware'), ('shop', 'doityourself')],
    'furniture': [('shop', 'furniture')],
    'jewelry': [('shop', 'jewelry')],
    'optician': [('shop', 'optician')],
    'optometrist': [('shop', 'optician')],
    'pizza': [('amenity', 'restaurant'), ('amenity', 'fast_food')],
}

# Keys that mark an element as a business rather than a street or a park
BUSINESS_KEYS = ['amenity', 'shop', 'craft', 'office', 'leisure', 'tourism', 'healthcare']


class BusinessFinder:
    """
    Finds businesses by trade and town on OpenStreetMap, then enriches
    the ones that have a website through the existing site scraper.
    """

    def __init__(self, scraper=None):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': USER_AGENT,
            'Accept': 'application/json',
        })
        self.timeout = 60
        self.scraper = scraper

    def find_businesses(self, trade: str, place: str,
                        limit: Optional[int] = None,
                        enrich: bool = True) -> Dict:
        """
        Find businesses of a trade in a place.

        Args:
            trade: Trade or business type, plain words ("plumbers",
                "hair salon", "insurance")
            place: Town or place name ("Somers Point, NJ")
            limit: Max businesses to return (default 25, hard cap 100)
            enrich: Run website owners through the site scraper

        Returns:
            Dict with the search summary and the business records
        """
        if limit is None:
            limit = DEFAULT_LIMIT
        limit = max(1, min(int(limit), MAX_LIMIT))

        logger.info(f"Finding {trade} in {place} (limit {limit})")

        geo = self._geocode(place)
        if not geo:
            return {
                'status': 'failed',
                'error': f'Place not found: {place}',
                'trade': trade,
                'place': place,
                'businesses': [],
            }

        # Nominatim asks for at most one request per second; one geocode
        # per search is all we make, and we pause before Overpass.
        time.sleep(1)

        elements = self._query_overpass(trade, geo)
        if elements is None:
            return {
                'status': 'failed',
                'error': 'Map search service did not answer',
                'trade': trade,
                'place': place,
                'businesses': [],
            }

        businesses = []
        for element in elements:
            business = self._element_to_business(element)
            if business:
                businesses.append(business)

        businesses = self._dedupe(businesses)
        for business in businesses:
            business['distance_km'] = self._distance_km(geo, business)
        # Reachable businesses first (a phone or a website is what makes
        # a record workable), nearest first inside each group, so a
        # capped list is the most useful one
        businesses.sort(key=lambda b: (
            0 if (b.get('phone') or b.get('website')) else 1,
            b['distance_km'] if b['distance_km'] is not None else 9999,
        ))
        total_found = len(businesses)
        businesses = businesses[:limit]

        enriched_count = 0
        if enrich and self.scraper:
            for business in businesses:
                if business.get('website'):
                    self._enrich(business, trade)
                    if business.get('enriched'):
                        enriched_count += 1

        logger.info(f"Found {total_found} businesses, returned {len(businesses)}, "
                    f"enriched {enriched_count}")

        return {
            'status': 'completed',
            'trade': trade,
            'place': place,
            'place_found': geo.get('display_name'),
            'search_radius_km': round(self._search_radius(geo) / 1000, 1),
            'total_found': total_found,
            'returned': len(businesses),
            'enriched_count': enriched_count,
            'businesses': businesses,
            'source': 'OpenStreetMap (Nominatim geocoding, Overpass API search)',
            'searched_at': datetime.now().isoformat(),
        }

    def _geocode(self, place: str) -> Optional[Dict]:
        """Resolve a place name to a center point and a bounding box"""
        try:
            response = self.session.get(
                NOMINATIM_URL,
                params={'q': place, 'format': 'jsonv2', 'limit': 1},
                timeout=30,
            )
            response.raise_for_status()
            results = response.json()
            if not results:
                logger.warning(f"No geocode result for: {place}")
                return None
            top = results[0]
            bbox = top.get('boundingbox')  # [south, north, west, east]
            return {
                'lat': float(top['lat']),
                'lon': float(top['lon']),
                'display_name': top.get('display_name'),
                'bbox': [float(v) for v in bbox] if bbox else None,
            }
        except Exception as e:
            logger.error(f"Geocode failed for {place}: {e}")
            return None

    def _tag_filters(self, trade: str) -> Tuple[List[Tuple[str, str]], str]:
        """
        Map trade words to OSM tag filters, plus a name keyword pattern
        used as a fallback so unmapped trades still search by name.
        """
        key = ' '.join(trade.lower().strip().split())
        filters = TRADE_TAG_MAP.get(key)
        if filters is None and key.endswith('s'):
            filters = TRADE_TAG_MAP.get(key[:-1])
        if filters is None:
            filters = TRADE_TAG_MAP.get(key + 's')
        if filters is None:
            filters = []

        words = [self._stem(w) for w in re.split(r'[^a-z0-9]+', key) if w]
        keyword = '.*'.join(re.escape(w) for w in words) if words else key
        return filters, keyword

    @staticmethod
    def _stem(word: str) -> str:
        """Shorten a trade word to the root a business name would carry,
        so "plumbers" also matches "Plumbing" and "roofers" matches
        "Roofing"."""
        w = word
        if len(w) > 4 and w.endswith('s'):
            w = w[:-1]
        if len(w) > 5 and w.endswith('ing'):
            w = w[:-3]
        elif len(w) > 5 and w.endswith('er'):
            w = w[:-2]
        return w

    def _search_radius(self, geo: Dict) -> int:
        """
        Search radius in meters around the place center. Town boundary
        boxes miss service businesses, which sit in the next town over
        and work the whole area, so the search covers the area the
        place serves: at least 20 km, at most 30 km, sized up when the
        place itself is bigger than that.
        """
        bbox = geo.get('bbox')
        if not bbox:
            return 20000
        south, north, west, east = bbox
        lat_m = abs(north - south) * 111320
        lon_m = abs(east - west) * 111320 * math.cos(math.radians(geo['lat']))
        half_diagonal = math.sqrt(lat_m ** 2 + lon_m ** 2) / 2
        return int(max(20000, min(half_diagonal, 30000)))

    def _area_clause(self, geo: Dict) -> str:
        radius = self._search_radius(geo)
        return f"(around:{radius},{geo['lat']},{geo['lon']})"

    def _distance_km(self, geo: Dict, business: Dict) -> Optional[float]:
        lat = business.get('latitude')
        lon = business.get('longitude')
        if lat is None or lon is None:
            return None
        d_lat = math.radians(lat - geo['lat'])
        d_lon = math.radians(lon - geo['lon'])
        a = (math.sin(d_lat / 2) ** 2
             + math.cos(math.radians(geo['lat'])) * math.cos(math.radians(lat))
             * math.sin(d_lon / 2) ** 2)
        return round(2 * 6371 * math.asin(math.sqrt(a)), 1)

    def _build_query(self, trade: str, geo: Dict) -> str:
        filters, keyword = self._tag_filters(trade)
        area = self._area_clause(geo)
        clauses = []
        for osm_key, osm_value in filters:
            clauses.append(f'node["{osm_key}"="{osm_value}"]{area};')
            clauses.append(f'way["{osm_key}"="{osm_value}"]{area};')
        if keyword:
            clauses.append(f'node["name"~"{keyword}",i]{area};')
            clauses.append(f'way["name"~"{keyword}",i]{area};')
        body = '\n  '.join(clauses)
        return (
            "[out:json][timeout:60];\n"
            "(\n  " + body + "\n);\n"
            f"out center tags {MAX_ELEMENTS};"
        )

    def _query_overpass(self, trade: str, geo: Dict) -> Optional[List[Dict]]:
        """
        Run the Overpass query. The public instance has slow spells, so a
        failed first try gets one pause and retry on the same instance
        before the mirror is tried.
        """
        query = self._build_query(trade, geo)
        attempts = [OVERPASS_URLS[0], OVERPASS_URLS[0]] + OVERPASS_URLS[1:]
        for i, url in enumerate(attempts):
            if i > 0:
                time.sleep(5)
            try:
                response = self.session.post(
                    url,
                    data={'data': query},
                    timeout=90,
                )
                response.raise_for_status()
                return response.json().get('elements', [])
            except Exception as e:
                logger.warning(f"Overpass query failed at {url}: {e}")
        return None

    def _element_to_business(self, element: Dict) -> Optional[Dict]:
        """Turn one Overpass element into a business record, or None"""
        tags = element.get('tags') or {}
        name = tags.get('name')
        if not name:
            return None

        # A name match alone can catch a street or a park; keep only
        # elements that carry a business key or direct contact details.
        category = None
        for osm_key in BUSINESS_KEYS:
            if tags.get(osm_key):
                category = f"{osm_key}={tags[osm_key]}"
                break
        phone = tags.get('contact:phone') or tags.get('phone')
        website = tags.get('website') or tags.get('contact:website')
        if not category and not phone and not website:
            return None

        if element.get('type') == 'way' and element.get('center'):
            lat = element['center'].get('lat')
            lon = element['center'].get('lon')
        else:
            lat = element.get('lat')
            lon = element.get('lon')

        if website and not website.startswith('http'):
            website = 'https://' + website

        return {
            'name': name,
            'address': self._build_address(tags),
            'phone': phone,
            'website': website,
            'opening_hours': tags.get('opening_hours'),
            'category': category,
            'has_website': bool(website),
            'has_phone': bool(phone),
            'source': 'openstreetmap',
            'enriched': False,
            'osm_id': f"{element.get('type')}/{element.get('id')}",
            'latitude': lat,
            'longitude': lon,
        }

    def _build_address(self, tags: Dict) -> Optional[str]:
        street_line = ' '.join(
            part for part in [tags.get('addr:housenumber'), tags.get('addr:street')] if part
        )
        city = tags.get('addr:city') or tags.get('addr:town') or tags.get('addr:village')
        if not street_line and not city:
            # A state or a postcode alone is not an address worth showing
            return None
        parts = [
            street_line or None,
            city,
            ' '.join(p for p in [tags.get('addr:state'), tags.get('addr:postcode')] if p) or None,
        ]
        address = ', '.join(p for p in parts if p)
        return address or None

    def _dedupe(self, businesses: List[Dict]) -> List[Dict]:
        """One record per business, keyed on name plus address or phone"""
        seen = set()
        unique = []
        for business in businesses:
            name_key = re.sub(r'\s+', ' ', business['name'].lower().strip())
            anchor = (business.get('address') or '').lower()
            if not anchor:
                anchor = re.sub(r'\D', '', business.get('phone') or '')
            key = (name_key, anchor)
            if key in seen:
                continue
            seen.add(key)
            unique.append(business)
        return unique

    def _enrich(self, business: Dict, trade: str):
        """Run a found website through the site scraper and merge the record"""
        try:
            data = self.scraper.scrape_business(business['website'], trade)
            if not data or data.get('error'):
                business['enrich_error'] = (data or {}).get('error', 'Site scrape returned nothing')
                return
            business['enriched'] = True
            business['scraped_name'] = data.get('business_name')
            business['email'] = data.get('email', [])
            business['social_media'] = data.get('social_media', {})
            business['services'] = data.get('services', [])
            business['description'] = data.get('description')
            business['data_completeness_score'] = data.get('data_completeness_score')
            business['analysis_insights'] = data.get('analysis_insights', [])
            if not business.get('phone') and data.get('phone'):
                business['phone'] = data['phone'][0]
                business['phones'] = data['phone']
                business['has_phone'] = True
            if not business.get('address') and data.get('address'):
                business['address'] = data['address'][0]
        except Exception as e:
            logger.warning(f"Enrich failed for {business.get('website')}: {e}")
            business['enrich_error'] = str(e)
