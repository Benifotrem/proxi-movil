#!/usr/bin/env python3
"""
pipeline_ingest.py - Bridge between url_explorer.py and listing_tracker.py.

Extracts listing data from HTML fixtures using url_explorer analysis,
applies portal config selectors when available, and ingests into the tracker.

Usage:
    # Basic ingestion with JSON-LD extraction
    python pipeline_ingest.py --file listing.html --portal idealista --source-url https://...

    # With portal config for CSS/XPath selectors
    python pipeline_ingest.py --file listing.html --portal idealista --source-url https://... \\
        --config ../sources/idealista.json

    # Batch ingestion from directory
    python pipeline_ingest.py --batch-dir ./fixtures/ --portal idealista

    # Run tests with synthetic fixtures
    python pipeline_ingest.py test

RGPD/LOPDGDD: No phone extraction. Ad link (source_url) is the contact reference.
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple

# Add tools directory to path for imports
TOOLS_DIR = Path(__file__).parent
sys.path.insert(0, str(TOOLS_DIR))

try:
    from bs4 import BeautifulSoup
    HAS_BS4 = True
except ImportError:
    HAS_BS4 = False
    BeautifulSoup = None  # type: ignore

try:
    from lxml import etree
    HAS_LXML = True
except ImportError:
    HAS_LXML = False
    etree = None  # type: ignore

# Import from listing_tracker (no bs4 dependency at import time)
from listing_tracker import (
    ListingSnapshot,
    ListingTrackerDB,
    DEFAULT_DB_PATH
)


def load_html_from_file(filepath: str) -> Tuple[str, Optional[str]]:
    """Load HTML content from local file."""
    path = Path(filepath)
    if not path.exists():
        return "", f"File not found: {filepath}"
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
        return content, None
    except Exception as e:
        return "", f"Error reading file: {e}"


def analyze_html(html: str, source: str, response_info: dict = None) -> dict:
    """Analyze HTML - simplified version that doesn't require url_explorer import."""
    if not HAS_BS4:
        return {
            "error": "BeautifulSoup4 not installed",
            "source": source,
            "maturity": {"recommended_level": "unvalidated", "reasons": ["bs4 not available"]}
        }

    soup = BeautifulSoup(html, "html.parser")

    # Simple blocking detection
    html_lower = html.lower()
    anti_bot_signals = []
    for pattern in ["captcha", "cloudflare", "access denied", "blocked", "robot"]:
        if pattern in html_lower:
            anti_bot_signals.append(pattern)

    if anti_bot_signals:
        return {
            "source": source,
            "maturity": {
                "recommended_level": "anti_bot_blocked",
                "reasons": [f"Anti-bot signals: {anti_bot_signals}"]
            }
        }

    # Check for JSON-LD
    jsonld_scripts = soup.find_all("script", type="application/ld+json")
    has_jsonld = len(jsonld_scripts) > 0

    # Check OpenGraph
    og_tags = soup.find_all("meta", property=re.compile(r"^og:"))
    has_og = len(og_tags) > 0

    if has_jsonld or has_og:
        return {
            "source": source,
            "maturity": {
                "recommended_level": "listing_validated",
                "reasons": ["Structured data found"]
            }
        }

    return {
        "source": source,
        "maturity": {
            "recommended_level": "unvalidated",
            "reasons": ["No structured data found"]
        }
    }


def extract_jsonld(soup) -> List[dict]:
    """Extract all JSON-LD scripts from page."""
    jsonld_items = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            content = script.string
            if content:
                data = json.loads(content)
                if isinstance(data, dict) and "@graph" in data:
                    jsonld_items.extend(data["@graph"])
                elif isinstance(data, list):
                    jsonld_items.extend(data)
                else:
                    jsonld_items.append(data)
        except json.JSONDecodeError:
            continue
    return jsonld_items


def filter_real_estate_jsonld(jsonld_items: List[dict]) -> List[dict]:
    """Filter JSON-LD items to those relevant for real estate."""
    real_estate_types = [
        "RealEstateListing", "Product", "Offer", "Place",
        "Residence", "Apartment", "House", "SingleFamilyResidence"
    ]
    relevant = []
    for item in jsonld_items:
        item_type = item.get("@type", "")
        types = item_type if isinstance(item_type, list) else [item_type]
        for t in types:
            if t in real_estate_types:
                relevant.append(item)
                break
    return relevant


def extract_opengraph(soup) -> dict:
    """Extract OpenGraph meta tags."""
    og_data = {}
    for meta in soup.find_all("meta", property=re.compile(r"^og:")):
        prop = meta.get("property", "").replace("og:", "")
        content = meta.get("content", "")
        if prop and content:
            og_data[prop] = content
    return og_data


def get_nested_value(obj: dict, path: str) -> Any:
    """Get nested value from dict using dot notation path."""
    if not path or not obj:
        return None

    parts = path.split('.')
    current = obj

    for part in parts:
        if isinstance(current, dict):
            current = current.get(part)
        else:
            return None
        if current is None:
            return None

    return current


def parse_price(text: str) -> Optional[float]:
    """Parse price from text, handling European formats."""
    if not text:
        return None
    # Remove currency symbols and whitespace
    cleaned = re.sub(r'[€$£\s]', '', str(text))

    # Handle European format: 250.000,00 -> 250000.00
    if ',' in cleaned and '.' in cleaned:
        # Both present: dots are thousand separators, comma is decimal
        cleaned = cleaned.replace('.', '').replace(',', '.')
    elif ',' in cleaned:
        # Only comma: it's the decimal separator
        cleaned = cleaned.replace(',', '.')
    elif '.' in cleaned:
        # Only dots: check if they're thousand separators
        # European: 250.000 (3 digits after dot = thousand separator)
        # US: 250.50 (not exactly 3 digits after last dot = decimal)
        parts = cleaned.split('.')
        if len(parts) >= 2:
            # Check if all parts after first have exactly 3 digits (thousand separators)
            is_thousand_sep = all(len(p) == 3 for p in parts[1:])
            if is_thousand_sep:
                cleaned = cleaned.replace('.', '')

    # Remove any remaining non-numeric except decimal
    cleaned = re.sub(r'[^\d.]', '', cleaned)
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_area(text: str) -> Optional[float]:
    """Parse area from text like '85 m²' or '85m2'."""
    if not text:
        return None
    match = re.search(r'(\d+(?:[.,]\d+)?)\s*m[²2]?', str(text), re.IGNORECASE)
    if match:
        return float(match.group(1).replace(',', '.'))
    return None


def parse_int_from_text(text: str) -> Optional[int]:
    """Parse integer from text like '3 habitaciones' or '2 baños'."""
    if not text:
        return None
    match = re.search(r'(\d+)', str(text))
    if match:
        return int(match.group(1))
    return None


def extract_source_id(url: str, pattern: str = None) -> Optional[str]:
    """Extract source ID from URL using regex pattern."""
    if not url:
        return None

    # Default patterns for known portals
    default_patterns = [
        r'/inmueble/(\d+)',      # idealista
        r'/(\d+)/?$',            # generic numeric ID at end
        r'-(\d+)\.htm',          # milanuncios
    ]

    patterns = [pattern] if pattern else default_patterns

    for pat in patterns:
        if not pat:
            continue
        match = re.search(pat, url)
        if match:
            return match.group(1)

    return None


def apply_css_selector(soup: BeautifulSoup, selector: str, attribute: str = 'text') -> Optional[str]:
    """Apply CSS selector and extract attribute."""
    if not soup or not selector:
        return None

    try:
        element = soup.select_one(selector)
        if not element:
            return None

        if attribute == 'text':
            return element.get_text(strip=True)
        else:
            return element.get(attribute)
    except Exception:
        return None


def apply_xpath_selector(html: str, xpath: str, attribute: str = 'text') -> Optional[str]:
    """Apply XPath selector and extract attribute."""
    if not HAS_LXML or not html or not xpath:
        return None

    try:
        tree = etree.HTML(html)
        elements = tree.xpath(xpath)
        if not elements:
            return None

        element = elements[0]
        if attribute == 'text':
            return element.text_content().strip() if hasattr(element, 'text_content') else str(element).strip()
        else:
            return element.get(attribute)
    except Exception:
        return None


def extract_field_value(
    html: str,
    soup: BeautifulSoup,
    source_url: str,
    jsonld_items: List[dict],
    field_config: dict
) -> Any:
    """Extract a field value using the config's extraction rules."""

    # Check for default value
    if 'default' in field_config:
        return field_config['default']

    # Check for regex extraction from URL
    if field_config.get('type') == 'regex' and field_config.get('source') == 'url':
        pattern = field_config.get('pattern')
        if pattern and source_url:
            match = re.search(pattern, source_url)
            if match:
                group = field_config.get('group', 1)
                value = match.group(group) if len(match.groups()) >= group else match.group(0)
                # Apply mapping if present
                mapping = field_config.get('mapping', {})
                return mapping.get(value, value)

    value = None

    # Try CSS selector first
    css = field_config.get('css')
    if css and soup:
        attr = field_config.get('attribute', 'text')
        value = apply_css_selector(soup, css, attr)

    # Try XPath if CSS didn't work
    if not value:
        xpath = field_config.get('xpath')
        if xpath:
            attr = field_config.get('attribute', 'text')
            value = apply_xpath_selector(html, xpath, attr)

    # Fallback to JSON-LD
    if not value and field_config.get('fallback') == 'jsonld':
        jsonld_path = field_config.get('jsonld_path')
        if jsonld_path and jsonld_items:
            for item in jsonld_items:
                value = get_nested_value(item, jsonld_path)
                if value is not None:
                    break

    # Source directly from JSON-LD
    if value is None and field_config.get('source') == 'jsonld':
        jsonld_path = field_config.get('jsonld_path')
        if jsonld_path and jsonld_items:
            for item in jsonld_items:
                value = get_nested_value(item, jsonld_path)
                if value is not None:
                    break

    # Apply transform
    transform = field_config.get('transform')
    if value and transform:
        if transform == 'parse_price':
            value = parse_price(str(value))
        elif transform == 'parse_area':
            value = parse_area(str(value))
        elif transform == 'parse_int':
            value = parse_int_from_text(str(value))
        elif transform == 'parse_float':
            try:
                value = float(value)
            except (ValueError, TypeError):
                pass

    # Apply mapping
    mapping = field_config.get('mapping')
    if value and mapping and isinstance(value, str):
        value_lower = value.lower()
        for key, mapped in mapping.items():
            if key.lower() in value_lower:
                value = mapped
                break

    return value


def extract_from_jsonld(jsonld_items: List[dict]) -> dict:
    """Extract listing data from JSON-LD items."""
    data = {}

    for item in jsonld_items:
        item_type = item.get('@type', '')

        # Price
        if not data.get('price'):
            price = item.get('price') or get_nested_value(item, 'offers.price')
            if price:
                data['price'] = parse_price(str(price))

        # Address
        if not data.get('address'):
            addr = get_nested_value(item, 'address.streetAddress')
            if addr:
                data['address'] = addr

        # Coordinates
        if not data.get('lat'):
            lat = get_nested_value(item, 'geo.latitude')
            if lat:
                data['lat'] = float(lat) if lat else None
        if not data.get('lng'):
            lng = get_nested_value(item, 'geo.longitude')
            if lng:
                data['lng'] = float(lng) if lng else None

        # Area
        if not data.get('area_m2'):
            area = get_nested_value(item, 'floorSize.value')
            if area:
                data['area_m2'] = parse_area(str(area)) or float(area)

        # Rooms
        if not data.get('bedrooms'):
            rooms = item.get('numberOfRooms')
            if rooms:
                data['bedrooms'] = int(rooms) if isinstance(rooms, (int, float)) else parse_int_from_text(str(rooms))

        # Title/Name
        if not data.get('title'):
            data['title'] = item.get('name') or item.get('headline')

        # Description
        if not data.get('description'):
            data['description'] = item.get('description')

        # Images
        if not data.get('image_urls'):
            images = item.get('image', [])
            if isinstance(images, str):
                images = [images]
            elif isinstance(images, list):
                images = [img if isinstance(img, str) else img.get('url', img.get('contentUrl', '')) for img in images]
            if images:
                data['image_urls'] = [img for img in images if img][:20]

    return data


def extract_listing_data(
    html: str,
    source_url: str,
    portal_config: Optional[dict] = None
) -> dict:
    """
    Extract listing data from HTML using JSON-LD and optionally portal config selectors.
    """
    if not HAS_BS4:
        return {"error": "BeautifulSoup4 not installed"}

    soup = BeautifulSoup(html, 'html.parser')

    # Extract JSON-LD
    jsonld_items = extract_jsonld(soup)
    jsonld_real_estate = filter_real_estate_jsonld(jsonld_items)

    # Start with JSON-LD data
    data = extract_from_jsonld(jsonld_real_estate or jsonld_items)

    # Extract OpenGraph data
    og_data = extract_opengraph(soup)
    if og_data:
        if not data.get('title') and og_data.get('title'):
            data['title'] = og_data['title']
        if not data.get('description') and og_data.get('description'):
            data['description'] = og_data['description']
        if not data.get('image_urls') and og_data.get('image'):
            data['image_urls'] = [og_data['image']]

    # Apply portal config selectors if available
    if portal_config:
        fields_config = portal_config.get('listing', {}).get('fields', {})

        for field_name, field_config in fields_config.items():
            # Skip phone field (RGPD/LOPDGDD)
            if field_name == 'phone':
                continue

            # Skip if disabled
            if field_config.get('enabled') is False:
                continue

            # Only extract if not already set from JSON-LD
            if field_name not in data or data.get(field_name) is None:
                value = extract_field_value(
                    html, soup, source_url, jsonld_real_estate or jsonld_items, field_config
                )
                if value is not None:
                    data[field_name] = value

    # Ensure source_url is set
    data['source_url'] = source_url

    # Extract source_id from URL if not set
    if not data.get('source_id'):
        source_id_config = {}
        if portal_config:
            source_id_config = portal_config.get('listing', {}).get('fields', {}).get('source_id', {})
        pattern = source_id_config.get('pattern')
        data['source_id'] = extract_source_id(source_url, pattern)

    return data


def ingest_from_file(
    file_path: str,
    portal: str,
    source_url: str,
    db_path: str = DEFAULT_DB_PATH,
    portal_config: Optional[dict] = None,
    captured_at: Optional[str] = None
) -> Tuple[bool, dict]:
    """
    Load HTML from file, extract data, and ingest into tracker.
    Returns (success, result_dict).

    Args:
        captured_at: Optional ISO timestamp for historical ingestion.
                    If not provided, uses current time.
    """
    # Load HTML
    html, error = load_html_from_file(file_path)
    if error:
        return False, {"error": error, "file": file_path}

    # Analyze for maturity/blocking
    analysis = analyze_html(html, source_url)

    # Check for blocking
    maturity = analysis.get('maturity', {})
    if maturity.get('recommended_level') == 'anti_bot_blocked':
        return False, {
            "error": "Content appears blocked by anti-bot protection",
            "maturity": maturity,
            "file": file_path
        }

    # Extract listing data
    data = extract_listing_data(html, source_url, portal_config)

    if not data.get('source_id'):
        return False, {
            "error": "Could not extract source_id from URL",
            "url": source_url,
            "file": file_path
        }

    # Build snapshot with optional captured_at for historical data
    snapshot_kwargs = {
        "portal": portal,
        "source_id": str(data.get('source_id')),
        "source_url": source_url,
        "title": data.get('title'),
        "price": data.get('price'),
        "currency": data.get('currency', 'EUR'),
        "address": data.get('address'),
        "lat": data.get('lat'),
        "lng": data.get('lng'),
        "area_m2": data.get('area_m2'),
        "bedrooms": data.get('bedrooms'),
        "bathrooms": data.get('bathrooms'),
        "property_type": data.get('property_type'),
        "operation_type": data.get('operation_type'),
        "description": data.get('description'),
        "image_urls": data.get('image_urls', []),
        "advertiser_name": data.get('advertiser_name'),
        "advertiser_type": data.get('advertiser_type'),
    }

    # Add captured_at if provided (for historical/retrospective ingestion)
    if captured_at:
        snapshot_kwargs["captured_at"] = captured_at

    snapshot = ListingSnapshot(**snapshot_kwargs)

    # Ingest into tracker
    db = ListingTrackerDB(db_path)
    is_new, events = db.ingest_snapshot(snapshot)

    return True, {
        "ingested": is_new,
        "portal": portal,
        "source_id": snapshot.source_id,
        "source_url": source_url,
        "extracted_fields": {k: v for k, v in data.items() if v is not None and k != 'image_urls'},
        "image_count": len(data.get('image_urls', [])),
        "events": [e.to_dict() for e in events],
        "maturity": maturity
    }


def run_tests():
    """Run tests with synthetic fixtures."""
    import tempfile

    print("Running pipeline_ingest.py tests with synthetic fixtures...\n")

    tests_passed = 0
    tests_failed = 0
    tests_skipped = 0

    # Check for bs4 availability
    if not HAS_BS4:
        print("WARNING: BeautifulSoup4 not installed. HTML parsing tests will be skipped.\n")

    # Create temp DB
    with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as f:
        test_db_path = f.name

    # Create temp HTML fixture
    with tempfile.NamedTemporaryFile(suffix='.html', delete=False, mode='w', encoding='utf-8') as f:
        f.write('''<!DOCTYPE html>
<html>
<head>
    <title>Piso en Centro Madrid - 250.000€</title>
    <meta property="og:title" content="Piso en venta en Centro">
    <meta property="og:description" content="Amplio piso reformado">
    <script type="application/ld+json">
    {
        "@type": "RealEstateListing",
        "name": "Piso en Centro Madrid",
        "price": "250000",
        "address": {
            "streetAddress": "Calle Mayor 10, Madrid"
        },
        "geo": {
            "latitude": 40.4168,
            "longitude": -3.7038
        },
        "floorSize": {
            "value": "85"
        },
        "numberOfRooms": 3,
        "description": "Amplio piso reformado en zona centro. Luminoso y bien comunicado."
    }
    </script>
</head>
<body>
    <h1 class="main-info__title-main">Piso en Centro Madrid</h1>
    <span class="info-data-price">250.000 €</span>
</body>
</html>''')
        test_html_path = f.name

    try:
        # Tests 1-6 require bs4
        if HAS_BS4:
            # Test 1: Extract from JSON-LD
            print("Test 1: Extract listing data from JSON-LD")
            html, _ = load_html_from_file(test_html_path)
            data = extract_listing_data(html, "https://www.idealista.com/inmueble/12345/")

            if (data.get('price') == 250000.0 and
                data.get('lat') == 40.4168 and
                data.get('bedrooms') == 3 and
                'Mayor' in (data.get('address') or '')):
                print(f"  PASS: Extracted price={data['price']}, lat={data['lat']}, bedrooms={data['bedrooms']}")
                tests_passed += 1
            else:
                print(f"  FAIL: Unexpected data: {data}")
                tests_failed += 1

            # Test 2: Extract source_id from URL
            print("Test 2: Extract source_id from URL")
            source_id = data.get('source_id')
            if source_id == "12345":
                print(f"  PASS: source_id={source_id}")
                tests_passed += 1
            else:
                print(f"  FAIL: Expected '12345', got '{source_id}'")
                tests_failed += 1

            # Test 3: Full pipeline ingest
            print("Test 3: Full pipeline ingest")
            success, result = ingest_from_file(
                test_html_path,
                portal="idealista",
                source_url="https://www.idealista.com/inmueble/12345/",
                db_path=test_db_path
            )

            if success and result.get('ingested'):
                print(f"  PASS: Ingested portal={result['portal']}, source_id={result['source_id']}")
                tests_passed += 1
            else:
                print(f"  FAIL: Ingestion failed: {result}")
                tests_failed += 1

            # Test 4: Duplicate ingest detection
            print("Test 4: Duplicate ingest detection")
            success2, result2 = ingest_from_file(
                test_html_path,
                portal="idealista",
                source_url="https://www.idealista.com/inmueble/12345/",
                db_path=test_db_path
            )

            if success2 and not result2.get('ingested'):
                print(f"  PASS: Duplicate correctly detected (not re-ingested)")
                tests_passed += 1
            else:
                print(f"  FAIL: Duplicate not detected: {result2}")
                tests_failed += 1

            # Test 5: Verify data in tracker
            print("Test 5: Verify data in tracker")
            db = ListingTrackerDB(test_db_path)
            snapshot = db.get_latest_snapshot("idealista", "12345")

            if snapshot and snapshot.price == 250000.0 and snapshot.lat == 40.4168:
                print(f"  PASS: Data verified in tracker")
                tests_passed += 1
            else:
                print(f"  FAIL: Data not found or incorrect in tracker")
                tests_failed += 1

            # Test 6: RGPD compliance - no phone extraction
            print("Test 6: RGPD compliance (no phone extraction)")
            if 'phone' not in data:
                print("  PASS: No phone field extracted")
                tests_passed += 1
            else:
                print(f"  FAIL: Phone field found in extracted data")
                tests_failed += 1
        else:
            print("Test 1-6: SKIPPED (bs4 not installed)")
            tests_skipped += 6

        # Test 7: Price parsing (European format)
        print("Test 7: Price parsing (European format)")
        test_prices = [
            ("250.000 €", 250000.0),
            ("1.250.000,50€", 1250000.5),
            ("99000", 99000.0),
        ]
        all_ok = True
        for text, expected in test_prices:
            result = parse_price(text)
            if result != expected:
                print(f"  FAIL: parse_price('{text}') = {result}, expected {expected}")
                all_ok = False

        if all_ok:
            print("  PASS: All price formats parsed correctly")
            tests_passed += 1
        else:
            tests_failed += 1

        # Test 8: Area parsing
        print("Test 8: Area parsing")
        test_areas = [
            ("85 m²", 85.0),
            ("120m2", 120.0),
            ("45,5 m²", 45.5),
        ]
        all_ok = True
        for text, expected in test_areas:
            result = parse_area(text)
            if result != expected:
                print(f"  FAIL: parse_area('{text}') = {result}, expected {expected}")
                all_ok = False

        if all_ok:
            print("  PASS: All area formats parsed correctly")
            tests_passed += 1
        else:
            tests_failed += 1

        # Summary
        print(f"\n{'='*50}")
        print(f"Tests passed: {tests_passed}")
        print(f"Tests failed: {tests_failed}")
        if tests_skipped > 0:
            print(f"Tests skipped: {tests_skipped} (install bs4: pip install beautifulsoup4)")
        print(f"{'='*50}")

        return tests_failed == 0

    finally:
        # Cleanup
        Path(test_db_path).unlink(missing_ok=True)
        Path(test_html_path).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(
        description="Pipeline: HTML fixture → url_explorer → listing_tracker",
        epilog="RGPD/LOPDGDD: No phone extraction. Ad link (source_url) is the contact reference."
    )

    subparsers = parser.add_subparsers(dest="command")

    # Ingest command (default if no subcommand)
    ingest_parser = subparsers.add_parser("ingest", help="Ingest a listing from HTML file")
    ingest_parser.add_argument("--file", "-f", required=True, help="HTML file path")
    ingest_parser.add_argument("--portal", "-p", required=True, help="Portal ID")
    ingest_parser.add_argument("--source-url", "-u", required=True, help="Original listing URL")
    ingest_parser.add_argument("--config", "-c", help="Portal config JSON file")
    ingest_parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Database path")
    ingest_parser.add_argument("--captured-at", help="ISO timestamp for historical ingestion (e.g., 2026-12-01T10:00:00)")
    ingest_parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON")

    # Batch command
    batch_parser = subparsers.add_parser("batch", help="Batch ingest from directory")
    batch_parser.add_argument("--dir", "-d", required=True, help="Directory with HTML files")
    batch_parser.add_argument("--portal", "-p", required=True, help="Portal ID")
    batch_parser.add_argument("--url-pattern", help="URL pattern with {filename} placeholder")
    batch_parser.add_argument("--config", "-c", help="Portal config JSON file")
    batch_parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Database path")
    batch_parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON")

    # Analyze command (just extract, don't ingest)
    analyze_parser = subparsers.add_parser("analyze", help="Analyze HTML without ingesting")
    analyze_parser.add_argument("--file", "-f", required=True, help="HTML file path")
    analyze_parser.add_argument("--source-url", "-u", help="Original listing URL")
    analyze_parser.add_argument("--config", "-c", help="Portal config JSON file")
    analyze_parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON")

    # Test command
    test_parser = subparsers.add_parser("test", help="Run tests with synthetic fixtures")

    args = parser.parse_args()

    # Default to test if no command
    if not args.command:
        parser.print_help()
        sys.exit(1)

    if args.command == "test":
        success = run_tests()
        sys.exit(0 if success else 1)

    elif args.command == "ingest":
        # Load portal config if provided
        portal_config = None
        if args.config:
            portal_config = json.loads(Path(args.config).read_text())

        success, result = ingest_from_file(
            args.file,
            args.portal,
            args.source_url,
            args.db,
            portal_config,
            captured_at=getattr(args, 'captured_at', None)
        )

        indent = 2 if args.pretty else None
        print(json.dumps(result, indent=indent, ensure_ascii=False))
        sys.exit(0 if success else 1)

    elif args.command == "batch":
        # Load portal config if provided
        portal_config = None
        if args.config:
            portal_config = json.loads(Path(args.config).read_text())

        results = []
        dir_path = Path(args.dir)

        for html_file in dir_path.glob("*.html"):
            # Build URL from pattern or filename
            if args.url_pattern:
                source_url = args.url_pattern.format(filename=html_file.stem)
            else:
                source_url = f"https://example.com/{args.portal}/{html_file.stem}"

            success, result = ingest_from_file(
                str(html_file),
                args.portal,
                source_url,
                args.db,
                portal_config
            )
            results.append({"file": str(html_file), "success": success, "result": result})

        indent = 2 if args.pretty else None
        print(json.dumps({
            "batch_results": results,
            "total": len(results),
            "success": sum(1 for r in results if r["success"]),
            "failed": sum(1 for r in results if not r["success"])
        }, indent=indent, ensure_ascii=False))

    elif args.command == "analyze":
        html, error = load_html_from_file(args.file)
        if error:
            print(json.dumps({"error": error}), file=sys.stderr)
            sys.exit(1)

        # Load portal config if provided
        portal_config = None
        if args.config:
            portal_config = json.loads(Path(args.config).read_text())

        source_url = args.source_url or f"file://{args.file}"
        data = extract_listing_data(html, source_url, portal_config)

        # Add analysis info
        analysis = analyze_html(html, source_url)
        result = {
            "extracted_data": data,
            "maturity": analysis.get("maturity"),
            "jsonld_types": analysis.get("jsonld", {}).get("types_found", []),
            "has_opengraph": bool(analysis.get("opengraph")),
        }

        indent = 2 if args.pretty else None
        print(json.dumps(result, indent=indent, ensure_ascii=False))


if __name__ == "__main__":
    main()
