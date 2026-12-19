#!/usr/bin/env python3
"""
inmo_search.py - Search real estate listings by zone and criteria.

Searches configured portals for listings matching specified criteria
(location, property type, bedrooms, bathrooms, price range) and filters
by seller type (private/agency).

Usage:
    # Search private sellers in a zone
    python inmo_search.py --portal idealista --zone "Madrid Centro" \
        --seller-type private --max-results 50

    # Search with property criteria
    python inmo_search.py --portal idealista --zone "Valencia" \
        --bedrooms 3 --property-type piso --price-max 200000

RGPD/LOPDGDD: No phone extraction. Ad link (source_url) is the contact reference.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional, List, Dict, Any

# Add parent directory for imports
SCRIPT_DIR = Path(__file__).parent
SOURCES_DIR = SCRIPT_DIR / "sources"
sys.path.insert(0, str(SCRIPT_DIR))

# Source config cache (independent of inmo_worker)
_source_cache = {}


def load_source_config(source: str) -> dict:
    """Load source config from sources/<source>.json."""
    if source in _source_cache:
        return _source_cache[source]

    if not re.fullmatch(r"[a-z0-9_-]+", source):
        raise ValueError(f"Invalid source name: {source!r}")

    path = SOURCES_DIR / f"{source}.json"
    if not path.is_file():
        raise FileNotFoundError(f"Portal config not found: {path}")

    with open(path, "r", encoding="utf-8") as f:
        config = json.load(f)

    _source_cache[source] = config
    return config


# Lazy worker imports for functions that need proxy/network
_worker_module = None


def _get_worker():
    """Lazy import of inmo_worker to avoid circular dependency."""
    global _worker_module
    if _worker_module is None:
        import inmo_worker
        _worker_module = inmo_worker
    return _worker_module


def url_permitida(url: str) -> bool:
    """Check if URL is public and allowed."""
    try:
        return _get_worker().url_permitida(url)
    except Exception:
        # Fallback: basic check
        from urllib.parse import urlparse
        p = urlparse(url)
        if p.scheme not in ("http", "https"):
            return False
        host = (p.hostname or "").lower()
        if host in ("localhost", "127.0.0.1") or host.startswith("10.") or host.startswith("192.168."):
            return False
        return True


def descargar(url: str, salida: tuple):
    """Download URL via proxy."""
    return _get_worker().descargar(url, salida)


def _esperar_turno(domain: str):
    """Wait for rate limit."""
    try:
        return _get_worker()._esperar_turno(domain)
    except Exception:
        time.sleep(2)  # Fallback


def extract_listing(html: str, url: str, config: dict) -> dict:
    """Extract listing data from HTML."""
    return _get_worker().extract_listing(html, url, config)

try:
    from listing_tracker import ListingSnapshot, ListingTrackerDB, DEFAULT_DB_PATH
    HAS_TRACKER = True
except ImportError:
    HAS_TRACKER = False
    DEFAULT_DB_PATH = None


@dataclass
class SearchCriteria:
    """Search criteria for listings."""
    zone: str
    portal: str = "idealista"
    property_type: Optional[str] = None  # piso, casa, chalet, etc.
    operation: str = "sale"  # sale, rent
    bedrooms_min: Optional[int] = None
    bedrooms_max: Optional[int] = None
    bathrooms_min: Optional[int] = None
    price_min: Optional[float] = None
    price_max: Optional[float] = None
    area_min: Optional[float] = None
    area_max: Optional[float] = None
    seller_type: Optional[str] = None  # private, agency, or None for all
    max_results: int = 50


@dataclass
class SearchResult:
    """A single search result."""
    portal: str
    source_id: str
    source_url: str
    title: Optional[str] = None
    price: Optional[float] = None
    currency: str = "EUR"
    address: Optional[str] = None
    bedrooms: Optional[int] = None
    bathrooms: Optional[int] = None
    area_m2: Optional[float] = None
    property_type: Optional[str] = None
    seller_type: Optional[str] = None  # private, agency, unknown
    images: List[str] = None

    def __post_init__(self):
        if self.images is None:
            self.images = []


def build_search_url(criteria: SearchCriteria, config: dict) -> str:
    """Build search URL for a portal based on criteria."""
    search_config = config.get("search", {})
    base_url = search_config.get("base_url", "")

    if not base_url:
        raise ValueError(f"Portal {criteria.portal} has no search.base_url configured")

    # Build URL path based on portal patterns
    url_pattern = search_config.get("url_pattern", "{base}/{operation}/{zone}/")

    # Normalize zone for URL (lowercase, replace spaces with hyphens)
    zone_slug = criteria.zone.lower().replace(" ", "-").replace(",", "")
    zone_slug = re.sub(r'[^a-z0-9-]', '', zone_slug)

    # Map operation
    operation_map = search_config.get("operation_map", {"sale": "venta", "rent": "alquiler"})
    operation_slug = operation_map.get(criteria.operation, criteria.operation)

    # Map property type
    if criteria.property_type:
        type_map = search_config.get("property_type_map", {})
        type_slug = type_map.get(criteria.property_type, criteria.property_type)
    else:
        type_slug = search_config.get("default_property_type", "viviendas")

    # Build base URL
    url = url_pattern.format(
        base=base_url.rstrip("/"),
        operation=operation_slug,
        zone=zone_slug,
        property_type=type_slug
    )

    # Build query parameters
    params = {}
    param_map = search_config.get("param_map", {})

    if criteria.bedrooms_min and "bedrooms_min" in param_map:
        params[param_map["bedrooms_min"]] = criteria.bedrooms_min
    if criteria.bedrooms_max and "bedrooms_max" in param_map:
        params[param_map["bedrooms_max"]] = criteria.bedrooms_max
    if criteria.price_min and "price_min" in param_map:
        params[param_map["price_min"]] = int(criteria.price_min)
    if criteria.price_max and "price_max" in param_map:
        params[param_map["price_max"]] = int(criteria.price_max)
    if criteria.area_min and "area_min" in param_map:
        params[param_map["area_min"]] = int(criteria.area_min)

    # Seller type filter (if portal supports it)
    if criteria.seller_type == "private" and "seller_private" in param_map:
        params[param_map["seller_private"]] = "true"

    if params:
        url += "?" + urllib.parse.urlencode(params)

    return url


def parse_search_results(html: str, url: str, config: dict) -> List[Dict]:
    """Parse search results page to extract listing URLs and basic info."""
    search_config = config.get("search", {})
    results = []

    # Get listing link selector
    link_selector = search_config.get("listing_link_selector", "")
    if not link_selector:
        # Try common patterns
        link_selector = "a.item-link, a[href*='/inmueble/'], article a[href*='/anuncio/']"

    # Simple regex-based extraction for listing URLs
    # This avoids BeautifulSoup dependency
    base_domain = urllib.parse.urlparse(url).netloc

    # Pattern to find listing URLs
    url_patterns = search_config.get("listing_url_patterns", [
        r'href="(/inmueble/\d+/)"',
        r'href="(/anuncio/[^"]+)"',
        r'href="(https?://[^"]*' + re.escape(base_domain) + r'/inmueble/\d+/)"',
    ])

    seen_urls = set()
    for pattern in url_patterns:
        for match in re.finditer(pattern, html):
            listing_path = match.group(1)
            if listing_path.startswith("/"):
                listing_url = f"https://{base_domain}{listing_path}"
            else:
                listing_url = listing_path

            if listing_url not in seen_urls:
                seen_urls.add(listing_url)
                results.append({"url": listing_url})

    return results


def extract_listing_urls(html: str, config: dict) -> List[str]:
    """Extract listing URLs from search results HTML.

    Wrapper for parse_search_results that returns just URLs.
    Used by inmo_worker.py for scrape_zone tasks.
    """
    results = parse_search_results(html, "", config)
    return [r["url"] for r in results if r.get("url")]


def search_listings(
    criteria: SearchCriteria,
    salida: tuple = None,
    max_pages: int = 3
) -> List[SearchResult]:
    """
    Search for listings matching criteria.

    Args:
        criteria: Search criteria
        salida: Proxy tuple (url, auth) or None for direct connection
        max_pages: Maximum search result pages to process

    Returns:
        List of SearchResult objects
    """
    config = load_source_config(criteria.portal)
    results = []

    # Build search URL
    try:
        search_url = build_search_url(criteria, config)
    except ValueError as e:
        print(f"Error building search URL: {e}", file=sys.stderr)
        return results

    # Validate URL
    if not url_permitida(search_url):
        print(f"URL not allowed: {search_url}", file=sys.stderr)
        return results

    domain = urllib.parse.urlparse(search_url).netloc

    for page in range(1, max_pages + 1):
        # Rate limiting
        _esperar_turno(domain)

        # Build page URL
        if page > 1:
            search_config = config.get("search", {})
            page_param = search_config.get("page_param", "pagina")
            if "?" in search_url:
                page_url = f"{search_url}&{page_param}={page}"
            else:
                page_url = f"{search_url}?{page_param}={page}"
        else:
            page_url = search_url

        print(f"Searching page {page}: {page_url}", file=sys.stderr)

        # Download search page
        try:
            if salida:
                code, html, _ = descargar(page_url, salida)
            else:
                # Direct download (for testing without proxy)
                import urllib.request
                req = urllib.request.Request(page_url, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                })
                with urllib.request.urlopen(req, timeout=30) as r:
                    html = r.read().decode("utf-8", errors="replace")
                    code = r.status
        except Exception as e:
            print(f"Error downloading search page: {e}", file=sys.stderr)
            break

        if code != 200:
            print(f"Search returned {code}", file=sys.stderr)
            break

        # Parse search results
        listing_refs = parse_search_results(html, page_url, config)

        if not listing_refs:
            print(f"No more results on page {page}", file=sys.stderr)
            break

        # Process each listing
        for ref in listing_refs:
            if len(results) >= criteria.max_results:
                break

            listing_url = ref["url"]

            # Rate limiting per listing
            _esperar_turno(domain, delay=DOMAIN_DELAY / 2)

            # Download and extract listing
            try:
                if salida:
                    code, listing_html, _ = descargar(listing_url, salida)
                else:
                    req = urllib.request.Request(listing_url, headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    })
                    with urllib.request.urlopen(req, timeout=30) as r:
                        listing_html = r.read().decode("utf-8", errors="replace")
                        code = r.status
            except Exception as e:
                print(f"Error downloading listing {listing_url}: {e}", file=sys.stderr)
                continue

            if code != 200:
                continue

            # Extract listing data
            data = extract_listing(listing_html, listing_url, config)

            # Filter by seller type if specified
            if criteria.seller_type:
                listing_seller = data.get("seller_type", "unknown")
                if listing_seller != criteria.seller_type:
                    continue

            # Filter by criteria
            if criteria.bedrooms_min and (data.get("bedrooms") or 0) < criteria.bedrooms_min:
                continue
            if criteria.price_max and (data.get("price") or float("inf")) > criteria.price_max:
                continue

            # Build result
            result = SearchResult(
                portal=criteria.portal,
                source_id=data.get("source_id", ""),
                source_url=listing_url,
                title=data.get("title"),
                price=data.get("price"),
                address=data.get("address"),
                bedrooms=data.get("bedrooms"),
                bathrooms=data.get("bathrooms"),
                area_m2=data.get("area"),
                property_type=data.get("property_type"),
                seller_type=data.get("seller_type", "unknown"),
                images=data.get("images", [])[:5]  # Limit images
            )

            results.append(result)
            print(f"Found: {result.title or result.source_url} - {result.seller_type}", file=sys.stderr)

        if len(results) >= criteria.max_results:
            break

    return results


def search_private_sellers(
    zone: str,
    portal: str = "idealista",
    max_results: int = 50,
    salida: tuple = None,
    **kwargs
) -> List[SearchResult]:
    """
    Convenience function to search for private seller listings.

    Args:
        zone: Location to search (e.g., "Madrid Centro")
        portal: Portal to search
        max_results: Maximum results to return
        salida: Proxy tuple or None
        **kwargs: Additional criteria (bedrooms, price_max, etc.)

    Returns:
        List of SearchResult for private sellers only
    """
    criteria = SearchCriteria(
        zone=zone,
        portal=portal,
        seller_type="private",
        max_results=max_results,
        **kwargs
    )
    return search_listings(criteria, salida)


def main():
    parser = argparse.ArgumentParser(
        description="Search real estate listings by zone and criteria",
        epilog="RGPD/LOPDGDD: No phone extraction. Ad link is the contact reference."
    )

    parser.add_argument("--portal", "-p", default="idealista",
                        help="Portal to search (default: idealista)")
    parser.add_argument("--zone", "-z", required=True,
                        help="Location to search (e.g., 'Madrid Centro')")
    parser.add_argument("--operation", "-o", default="sale",
                        choices=["sale", "rent"],
                        help="Operation type (default: sale)")
    parser.add_argument("--property-type", "-t",
                        help="Property type (piso, casa, chalet, etc.)")
    parser.add_argument("--bedrooms", "-b", type=int,
                        help="Minimum bedrooms")
    parser.add_argument("--bathrooms", type=int,
                        help="Minimum bathrooms")
    parser.add_argument("--price-min", type=float,
                        help="Minimum price")
    parser.add_argument("--price-max", type=float,
                        help="Maximum price")
    parser.add_argument("--seller-type", "-s",
                        choices=["private", "agency"],
                        help="Filter by seller type")
    parser.add_argument("--max-results", "-n", type=int, default=50,
                        help="Maximum results (default: 50)")
    parser.add_argument("--output", "-O",
                        help="Output file (JSON)")
    parser.add_argument("--pretty", action="store_true",
                        help="Pretty-print JSON output")

    args = parser.parse_args()

    criteria = SearchCriteria(
        zone=args.zone,
        portal=args.portal,
        operation=args.operation,
        property_type=args.property_type,
        bedrooms_min=args.bedrooms,
        bathrooms_min=args.bathrooms,
        price_min=args.price_min,
        price_max=args.price_max,
        seller_type=args.seller_type,
        max_results=args.max_results
    )

    # Search without proxy (for CLI testing)
    # In production, inmo_worker provides the proxy
    results = search_listings(criteria, salida=None, max_pages=3)

    # Output
    output_data = {
        "criteria": asdict(criteria),
        "total_results": len(results),
        "results": [asdict(r) for r in results]
    }

    indent = 2 if args.pretty else None
    json_output = json.dumps(output_data, indent=indent, ensure_ascii=False)

    if args.output:
        Path(args.output).write_text(json_output, encoding="utf-8")
        print(f"Results saved to {args.output}", file=sys.stderr)
    else:
        print(json_output)


if __name__ == "__main__":
    main()
