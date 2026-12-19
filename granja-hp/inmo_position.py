#!/usr/bin/env python3
"""
inmo_position.py - Check positioning of listings in search results.

Analyzes where a client's listing appears in portal search results
compared to similar properties. Generates positioning reports.

Usage:
    # Check position of a specific listing
    python inmo_position.py --url "https://idealista.com/inmueble/12345/" \
        --portal idealista --zone "Madrid Centro"

    # Check position for portfolio from Excel
    python inmo_position.py --portfolio cartera.xlsx --output informe.json

    # Generate AI recommendations for poorly positioned listings
    python inmo_position.py --portfolio cartera.xlsx --with-recommendations

RGPD/LOPDGDD: No phone extraction. Ad link is the contact reference.
"""

import argparse
import json
import re
import sys
import urllib.parse
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Optional, List, Dict, Any

# Add parent directory for imports
SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

from inmo_worker import (
    extract_listing, load_source_config, url_permitida,
    descargar, Salida, ErrorRed, _esperar_turno, extract_source_id,
    DOMAIN_DELAY
)

from inmo_search import (
    SearchCriteria, build_search_url, parse_search_results
)

try:
    from inmo_ai import generate_positioning_recommendations
    HAS_AI = True
except ImportError:
    HAS_AI = False


@dataclass
class PositionResult:
    """Result of a positioning check."""
    source_url: str
    source_id: str
    portal: str
    zone: str
    position: Optional[int] = None  # 1-indexed, None if not found
    total_results: int = 0
    page_found: Optional[int] = None
    competitors_above: List[Dict] = field(default_factory=list)
    search_url: str = ""
    checked_at: str = ""
    error: Optional[str] = None

    @property
    def is_first(self) -> bool:
        return self.position == 1

    @property
    def percentile(self) -> Optional[float]:
        if self.position and self.total_results:
            return ((self.total_results - self.position) / self.total_results) * 100
        return None


@dataclass
class PortfolioReport:
    """Full positioning report for a portfolio."""
    total_listings: int = 0
    checked: int = 0
    first_position: int = 0
    top_3: int = 0
    top_10: int = 0
    not_found: int = 0
    errors: int = 0
    results: List[PositionResult] = field(default_factory=list)
    recommendations: List[Dict] = field(default_factory=list)
    generated_at: str = ""


def extract_listing_criteria(listing_data: Dict) -> Dict:
    """Extract search criteria from listing data for positioning check."""
    criteria = {}

    # Property type
    if listing_data.get("property_type"):
        criteria["property_type"] = listing_data["property_type"]

    # Bedrooms (search for same or +/- 1)
    if listing_data.get("bedrooms"):
        criteria["bedrooms_min"] = max(1, listing_data["bedrooms"] - 1)
        criteria["bedrooms_max"] = listing_data["bedrooms"] + 1

    # Price range (+/- 20%)
    if listing_data.get("price"):
        price = listing_data["price"]
        criteria["price_min"] = price * 0.8
        criteria["price_max"] = price * 1.2

    # Area range (+/- 20%)
    if listing_data.get("area") or listing_data.get("area_m2"):
        area = listing_data.get("area") or listing_data.get("area_m2")
        criteria["area_min"] = area * 0.8
        criteria["area_max"] = area * 1.2

    return criteria


def check_position(
    source_url: str,
    zone: str,
    portal: str = None,
    salida: tuple = None,
    max_pages: int = 5,
    max_results: int = 100
) -> PositionResult:
    """
    Check the position of a listing in search results.

    Args:
        source_url: URL of the listing to find
        zone: Search zone
        portal: Portal name (auto-detected if not provided)
        salida: Proxy tuple or None
        max_pages: Maximum search pages to check
        max_results: Maximum results to check

    Returns:
        PositionResult with position info
    """
    from datetime import datetime

    # Auto-detect portal from URL
    if not portal:
        domain = urllib.parse.urlparse(source_url).netloc.lower()
        if "idealista" in domain:
            portal = "idealista"
        elif "fotocasa" in domain:
            portal = "fotocasa"
        elif "habitaclia" in domain:
            portal = "habitaclia"
        elif "milanuncios" in domain:
            portal = "milanuncios"
        else:
            portal = "unknown"

    result = PositionResult(
        source_url=source_url,
        source_id="",
        portal=portal,
        zone=zone,
        checked_at=datetime.utcnow().isoformat() + "Z"
    )

    # Load config and extract source_id
    try:
        config = load_source_config(portal)
        result.source_id = extract_source_id(source_url, config) or ""
    except Exception as e:
        result.error = f"Config error: {e}"
        return result

    # First, get the listing data for search criteria
    try:
        if salida:
            code, html, _ = descargar(source_url, salida)
        else:
            import urllib.request
            req = urllib.request.Request(source_url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            })
            with urllib.request.urlopen(req, timeout=30) as r:
                html = r.read().decode("utf-8", errors="replace")
                code = r.status

        if code != 200:
            result.error = f"HTTP {code} fetching listing"
            return result

        listing_data = extract_listing(html, source_url, config)
    except Exception as e:
        result.error = f"Extraction error: {e}"
        return result

    # Build search criteria from listing
    extra_criteria = extract_listing_criteria(listing_data)

    criteria = SearchCriteria(
        zone=zone,
        portal=portal,
        max_results=max_results,
        **extra_criteria
    )

    # Build search URL
    try:
        search_url = build_search_url(criteria, config)
        result.search_url = search_url
    except ValueError as e:
        result.error = f"Search URL error: {e}"
        return result

    # Search through pages
    domain = urllib.parse.urlparse(search_url).netloc
    position = 0
    found = False
    competitors = []

    for page in range(1, max_pages + 1):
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

        # Download search page
        try:
            if salida:
                code, search_html, _ = descargar(page_url, salida)
            else:
                req = urllib.request.Request(page_url, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                })
                with urllib.request.urlopen(req, timeout=30) as r:
                    search_html = r.read().decode("utf-8", errors="replace")
                    code = r.status
        except Exception as e:
            continue

        if code != 200:
            continue

        # Parse results
        listings_on_page = parse_search_results(search_html, page_url, config)

        if not listings_on_page:
            break

        for listing_ref in listings_on_page:
            position += 1
            listing_url = listing_ref.get("url", "")

            # Check if this is our listing
            if result.source_id and result.source_id in listing_url:
                result.position = position
                result.page_found = page
                found = True
                break
            elif source_url in listing_url or listing_url in source_url:
                result.position = position
                result.page_found = page
                found = True
                break
            else:
                # This is a competitor above us
                if not found:
                    competitors.append({
                        "position": position,
                        "url": listing_url
                    })

        result.total_results = position

        if found:
            break

    result.competitors_above = competitors[:10]  # Top 10 competitors

    if not found:
        result.position = None
        result.error = "not_found_in_search"

    return result


def check_portfolio_positions(
    portfolio: List[Dict],
    zone: str = None,
    salida: tuple = None,
    with_recommendations: bool = False
) -> PortfolioReport:
    """
    Check positions for entire portfolio.

    Args:
        portfolio: List of listing dicts with source_url and optionally zone
        zone: Default zone if not in listing
        salida: Proxy tuple
        with_recommendations: Generate AI recommendations

    Returns:
        PortfolioReport with all results
    """
    from datetime import datetime

    report = PortfolioReport(
        total_listings=len(portfolio),
        generated_at=datetime.utcnow().isoformat() + "Z"
    )

    for listing in portfolio:
        source_url = listing.get("source_url") or listing.get("url")
        listing_zone = listing.get("zone") or listing.get("address") or zone

        if not source_url:
            report.errors += 1
            continue

        if not listing_zone:
            report.errors += 1
            report.results.append(PositionResult(
                source_url=source_url,
                source_id="",
                portal="unknown",
                zone="",
                error="no_zone_specified"
            ))
            continue

        # Check position
        result = check_position(
            source_url=source_url,
            zone=listing_zone,
            salida=salida
        )

        report.results.append(result)
        report.checked += 1

        if result.error:
            if result.error == "not_found_in_search":
                report.not_found += 1
            else:
                report.errors += 1
        elif result.position:
            if result.position == 1:
                report.first_position += 1
            if result.position <= 3:
                report.top_3 += 1
            if result.position <= 10:
                report.top_10 += 1

    # Generate recommendations if requested
    if with_recommendations and HAS_AI:
        poor_performers = [
            r for r in report.results
            if r.position and r.position > 3
        ]
        for result in poor_performers[:10]:  # Limit AI calls
            try:
                rec = generate_positioning_recommendations(result)
                if rec:
                    report.recommendations.append({
                        "source_url": result.source_url,
                        "position": result.position,
                        "recommendations": rec
                    })
            except Exception as e:
                print(f"AI recommendation error: {e}", file=sys.stderr)

    return report


def load_portfolio_from_excel(excel_path: str) -> List[Dict]:
    """Load portfolio from Excel file."""
    try:
        from openpyxl import load_workbook
    except ImportError:
        print("Error: openpyxl not installed. Run: pip install openpyxl", file=sys.stderr)
        return []

    wb = load_workbook(excel_path, read_only=True)
    ws = wb.active

    # Find header row
    headers = []
    for cell in ws[1]:
        headers.append(str(cell.value).lower() if cell.value else "")

    # Map columns
    url_col = None
    zone_col = None
    for i, h in enumerate(headers):
        if "url" in h or "enlace" in h or "link" in h:
            url_col = i
        elif "zona" in h or "zone" in h or "direccion" in h or "address" in h:
            zone_col = i

    if url_col is None:
        print("Error: No URL column found in Excel", file=sys.stderr)
        return []

    portfolio = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if row[url_col]:
            listing = {"source_url": str(row[url_col])}
            if zone_col is not None and row[zone_col]:
                listing["zone"] = str(row[zone_col])
            portfolio.append(listing)

    return portfolio


def main():
    parser = argparse.ArgumentParser(
        description="Check positioning of listings in search results",
        epilog="RGPD/LOPDGDD: No phone extraction. Ad link is the contact reference."
    )

    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument("--url", "-u",
                             help="Single listing URL to check")
    input_group.add_argument("--portfolio", "-p",
                             help="Excel file with portfolio URLs")

    parser.add_argument("--zone", "-z",
                        help="Search zone (required for single URL)")
    parser.add_argument("--portal",
                        help="Portal name (auto-detected if not provided)")
    parser.add_argument("--output", "-o",
                        help="Output JSON file")
    parser.add_argument("--with-recommendations", "-r", action="store_true",
                        help="Generate AI recommendations for poor positions")
    parser.add_argument("--max-pages", type=int, default=5,
                        help="Maximum search pages to check (default: 5)")
    parser.add_argument("--pretty", action="store_true",
                        help="Pretty-print JSON output")

    args = parser.parse_args()

    if args.url:
        if not args.zone:
            print("Error: --zone required for single URL check", file=sys.stderr)
            sys.exit(1)

        result = check_position(
            source_url=args.url,
            zone=args.zone,
            portal=args.portal,
            max_pages=args.max_pages
        )

        output_data = asdict(result)

        if result.position:
            print(f"Position: {result.position} of {result.total_results} (page {result.page_found})",
                  file=sys.stderr)
        else:
            print(f"Not found in search results. Error: {result.error}", file=sys.stderr)

    else:
        # Portfolio check
        portfolio = load_portfolio_from_excel(args.portfolio)
        if not portfolio:
            print("No listings found in portfolio", file=sys.stderr)
            sys.exit(1)

        print(f"Checking {len(portfolio)} listings...", file=sys.stderr)

        report = check_portfolio_positions(
            portfolio=portfolio,
            zone=args.zone,
            with_recommendations=args.with_recommendations
        )

        output_data = asdict(report)

        print(f"\nResults:", file=sys.stderr)
        print(f"  Checked: {report.checked}/{report.total_listings}", file=sys.stderr)
        print(f"  #1 position: {report.first_position}", file=sys.stderr)
        print(f"  Top 3: {report.top_3}", file=sys.stderr)
        print(f"  Top 10: {report.top_10}", file=sys.stderr)
        print(f"  Not found: {report.not_found}", file=sys.stderr)
        print(f"  Errors: {report.errors}", file=sys.stderr)

    # Output
    indent = 2 if args.pretty else None
    json_output = json.dumps(output_data, indent=indent, ensure_ascii=False, default=str)

    if args.output:
        Path(args.output).write_text(json_output, encoding="utf-8")
        print(f"\nReport saved to {args.output}", file=sys.stderr)
    else:
        print(json_output)


if __name__ == "__main__":
    main()
