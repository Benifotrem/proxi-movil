#!/usr/bin/env python3
"""
fixture_bridge.py - Bridge adapter for processing HTML fixtures through the full pipeline.

Reads fixtures from an input directory, processes through url_explorer → pipeline_ingest →
listing_tracker, and writes a manifest of results.

This is a READ-ONLY adapter that does NOT modify inmo_worker.py or other frozen modules.

Usage:
    python fixture_bridge.py --input-dir /path/to/fixtures --output manifest.json
    python fixture_bridge.py --input-dir /tmp/fixtures_in --output /tmp/manifest.json

RGPD/LOPDGDD: No phone extraction. source_url is the contact reference.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional

# Add tools directory to path
TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS_DIR)

# Try to import the tools
try:
    from listing_tracker import ListingTracker, ListingSnapshot
    HAS_TRACKER = True
except ImportError:
    HAS_TRACKER = False
    print("WARNING: listing_tracker not available", file=sys.stderr)

try:
    from url_explorer import analyze_html, HAS_BS4
    HAS_EXPLORER = True
except ImportError:
    HAS_EXPLORER = False
    HAS_BS4 = False
    print("WARNING: url_explorer not available", file=sys.stderr)

# Portal detection patterns
PORTAL_PATTERNS = {
    "idealista": ["idealista.com"],
    "fotocasa": ["fotocasa.es"],
    "habitaclia": ["habitaclia.com"],
    "milanuncios": ["milanuncios.com"],
    "pisos_com": ["pisos.com"],
    "tucasa": ["tucasa.com"],
    "yaencontre": ["yaencontre.com"],
    "enalquiler": ["enalquiler.com"],
}


def detect_portal(source_url: str) -> Optional[str]:
    """Detect portal ID from source URL."""
    url_lower = source_url.lower()
    for portal_id, patterns in PORTAL_PATTERNS.items():
        for pattern in patterns:
            if pattern in url_lower:
                return portal_id
    return None


def extract_from_jsonld(jsonld_items: List[Dict]) -> Dict[str, Any]:
    """Extract listing data from JSON-LD items."""
    data = {}

    for item in jsonld_items:
        item_type = item.get("@type", "")
        if isinstance(item_type, list):
            types = item_type
        else:
            types = [item_type]

        # Extract from RealEstateListing, Product, Residence, etc.
        if any(t in ["RealEstateListing", "Product", "Residence", "Apartment", "House"] for t in types):
            # Title
            if not data.get("title"):
                data["title"] = item.get("name") or item.get("headline")

            # Price
            if not data.get("price"):
                offers = item.get("offers", {})
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                data["price"] = offers.get("price") or item.get("price")
                data["currency"] = offers.get("priceCurrency", "EUR")

            # Address
            if not data.get("address"):
                addr = item.get("address", {})
                if isinstance(addr, dict):
                    data["address"] = addr.get("streetAddress") or addr.get("name")
                elif isinstance(addr, str):
                    data["address"] = addr

            # Coordinates
            geo = item.get("geo", {})
            if geo and not data.get("lat"):
                data["lat"] = geo.get("latitude")
                data["lng"] = geo.get("longitude")

            # Area
            floor_size = item.get("floorSize", {})
            if floor_size and not data.get("area_m2"):
                if isinstance(floor_size, dict):
                    data["area_m2"] = floor_size.get("value")
                else:
                    data["area_m2"] = floor_size

            # Rooms
            if not data.get("bedrooms"):
                data["bedrooms"] = item.get("numberOfRooms")

            # Images
            if not data.get("image_urls"):
                images = item.get("image", [])
                if isinstance(images, str):
                    images = [images]
                elif isinstance(images, list):
                    images = [img if isinstance(img, str) else img.get("url", img.get("contentUrl"))
                             for img in images if img]
                data["image_urls"] = [img for img in images if img]

    return data


def process_fixture(
    file_path: str,
    source_url: str,
    portal: Optional[str] = None,
    captured_at: Optional[str] = None
) -> Dict[str, Any]:
    """
    Process a single HTML fixture through the full pipeline.

    Returns a result dict with extracted data and seller signal.
    """
    result = {
        "file": file_path,
        "source_url": source_url,
        "portal": portal or detect_portal(source_url) or "unknown",
        "captured_at": captured_at or datetime.now(timezone.utc).isoformat(),
        "status": "pending",
        "data": {},
        "seller_signal": None,
        "errors": []
    }

    # Read fixture file
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            html = f.read()
    except Exception as e:
        result["status"] = "error"
        result["errors"].append(f"read_error: {e}")
        return result

    if len(html) < 100:
        result["status"] = "error"
        result["errors"].append("empty_or_too_short")
        return result

    # Analyze with url_explorer
    if HAS_EXPLORER and HAS_BS4:
        try:
            analysis = analyze_html(html, source_url)

            # Check for blocking
            maturity = analysis.get("maturity", {})
            if maturity.get("recommended_level") == "anti_bot_blocked":
                result["status"] = "blocked"
                result["errors"].append("anti_bot_detected")
                return result

            if maturity.get("recommended_level") == "requires_js":
                result["status"] = "requires_js"
                result["errors"].append("spa_detected")
                # Continue anyway - might have some JSON-LD

            # Extract from JSON-LD
            jsonld_items = analysis.get("jsonld", {}).get("items", [])
            if jsonld_items:
                jsonld_data = extract_from_jsonld(jsonld_items)
                result["data"].update(jsonld_data)

            # Extract from OpenGraph
            og_data = analysis.get("opengraph", {})
            if og_data:
                if not result["data"].get("title") and og_data.get("title"):
                    result["data"]["title"] = og_data["title"]
                if not result["data"].get("image_urls") and og_data.get("image"):
                    result["data"]["image_urls"] = [og_data["image"]]

        except Exception as e:
            result["errors"].append(f"analysis_error: {e}")
    else:
        result["errors"].append("bs4_not_available")

    # Create snapshot and derive seller signal
    if HAS_TRACKER and result["data"]:
        try:
            snapshot = ListingSnapshot(
                portal=result["portal"],
                source_id=result["data"].get("source_id", Path(file_path).stem),
                source_url=source_url,
                title=result["data"].get("title"),
                price=result["data"].get("price"),
                currency=result["data"].get("currency", "EUR"),
                address=result["data"].get("address"),
                lat=result["data"].get("lat"),
                lng=result["data"].get("lng"),
                area_m2=result["data"].get("area_m2"),
                bedrooms=result["data"].get("bedrooms"),
                bathrooms=result["data"].get("bathrooms"),
                advertiser_name=result["data"].get("advertiser_name"),
                advertiser_type=result["data"].get("advertiser_type"),
                image_urls=result["data"].get("image_urls", []),
                captured_at=result["captured_at"]
            )

            # Derive seller signal
            signal, confidence, evidence = snapshot.derive_seller_signal()
            result["seller_signal"] = {
                "type": signal,
                "confidence": confidence,
                "evidence": evidence
            }

            result["status"] = "processed"

        except Exception as e:
            result["errors"].append(f"snapshot_error: {e}")

    if result["status"] == "pending":
        result["status"] = "incomplete"

    return result


def process_directory(
    input_dir: str,
    source_url_map: Optional[Dict[str, str]] = None
) -> List[Dict[str, Any]]:
    """
    Process all HTML fixtures in a directory.

    source_url_map: Optional dict mapping filename to source URL.
                   If not provided, uses filename as source URL placeholder.
    """
    results = []
    input_path = Path(input_dir)

    if not input_path.exists():
        return [{"error": f"directory_not_found: {input_dir}"}]

    # Find HTML files
    html_files = list(input_path.glob("*.html")) + list(input_path.glob("*.htm"))

    for html_file in html_files:
        filename = html_file.name
        source_url = source_url_map.get(filename) if source_url_map else f"file://{html_file}"

        result = process_fixture(str(html_file), source_url)
        results.append(result)

    return results


def write_manifest(results: List[Dict[str, Any]], output_path: str):
    """Write results manifest to JSON file."""
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total": len(results),
        "processed": sum(1 for r in results if r.get("status") == "processed"),
        "blocked": sum(1 for r in results if r.get("status") == "blocked"),
        "requires_js": sum(1 for r in results if r.get("status") == "requires_js"),
        "errors": sum(1 for r in results if r.get("status") == "error"),
        "seller_signals": {
            "private": sum(1 for r in results if r.get("seller_signal", {}).get("type") == "private"),
            "agency": sum(1 for r in results if r.get("seller_signal", {}).get("type") == "agency"),
            "unknown": sum(1 for r in results if r.get("seller_signal", {}).get("type") == "unknown"),
        },
        "results": results
    }

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)

    return manifest


def main():
    parser = argparse.ArgumentParser(
        description="Bridge adapter for processing HTML fixtures through the full pipeline",
        epilog="RGPD/LOPDGDD: No phone extraction. source_url is the contact reference."
    )

    parser.add_argument(
        "--input-dir", "-i",
        required=True,
        help="Directory containing HTML fixtures"
    )
    parser.add_argument(
        "--output", "-o",
        default="manifest.json",
        help="Output manifest file (default: manifest.json)"
    )
    parser.add_argument(
        "--url-map", "-m",
        help="JSON file mapping filenames to source URLs"
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output"
    )

    args = parser.parse_args()

    # Load URL map if provided
    source_url_map = None
    if args.url_map:
        try:
            with open(args.url_map, "r") as f:
                source_url_map = json.load(f)
        except Exception as e:
            print(f"WARNING: Could not load URL map: {e}", file=sys.stderr)

    # Process fixtures
    print(f"Processing fixtures from: {args.input_dir}", file=sys.stderr)
    results = process_directory(args.input_dir, source_url_map)

    # Write manifest
    manifest = write_manifest(results, args.output)

    # Summary
    print(f"\nManifest written to: {args.output}", file=sys.stderr)
    print(f"  Total: {manifest['total']}", file=sys.stderr)
    print(f"  Processed: {manifest['processed']}", file=sys.stderr)
    print(f"  Blocked: {manifest['blocked']}", file=sys.stderr)
    print(f"  Requires JS: {manifest['requires_js']}", file=sys.stderr)
    print(f"  Errors: {manifest['errors']}", file=sys.stderr)
    print(f"  Seller signals:", file=sys.stderr)
    print(f"    Private: {manifest['seller_signals']['private']}", file=sys.stderr)
    print(f"    Agency: {manifest['seller_signals']['agency']}", file=sys.stderr)
    print(f"    Unknown: {manifest['seller_signals']['unknown']}", file=sys.stderr)


if __name__ == "__main__":
    main()
