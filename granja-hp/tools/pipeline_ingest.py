#!/usr/bin/env python3
"""
pipeline_ingest.py - Bridge between HTML fixtures and listing_tracker.

Extracts listing data from HTML using inmo_worker.extract_listing(),
then ingests into the tracker for lifecycle analysis.

Usage:
    # Ingest from HTML file
    python pipeline_ingest.py ingest --file listing.html --portal idealista \\
        --source-url https://... --config ../sources/idealista.json

    # Batch ingestion from directory
    python pipeline_ingest.py batch --dir ./fixtures/ --portal idealista \\
        --config ../sources/idealista.json

    # Analyze only (no ingest)
    python pipeline_ingest.py analyze --file listing.html --source-url https://... \\
        --config ../sources/idealista.json

RGPD/LOPDGDD: No phone extraction. Ad link (source_url) is the contact reference.
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

# Add parent directory to path for imports
TOOLS_DIR = Path(__file__).parent
GRANJA_DIR = TOOLS_DIR.parent
sys.path.insert(0, str(GRANJA_DIR))

# Import from inmo_worker (consolidated extraction)
from inmo_worker import extract_listing, load_source_config, extract_source_id

# Import from listing_tracker (storage/analytics) - now in granja-hp root
import sys
sys.path.insert(0, str(GRANJA_DIR))
from listing_tracker import ListingSnapshot, ListingTrackerDB, DEFAULT_DB_PATH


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


def ingest_from_file(
    file_path: str,
    portal: str,
    source_url: str,
    db_path: str = DEFAULT_DB_PATH,
    config_path: Optional[str] = None,
    captured_at: Optional[str] = None
) -> Tuple[bool, dict]:
    """
    Load HTML from file, extract data using inmo_worker, and ingest into tracker.
    Returns (success, result_dict).
    """
    # Load HTML
    html, error = load_html_from_file(file_path)
    if error:
        return False, {"error": error, "file": file_path}

    # Load config
    if config_path:
        config = json.loads(Path(config_path).read_text())
    else:
        try:
            config = load_source_config(portal)
        except FileNotFoundError:
            config = {"listing": {"fields": {}}}

    # Extract using inmo_worker
    data = extract_listing(html, source_url, config)

    # Get source_id
    source_id = data.get("source_id") or extract_source_id(source_url, config)
    if not source_id:
        return False, {
            "error": "Could not extract source_id from URL",
            "url": source_url,
            "file": file_path
        }

    # Build snapshot
    snapshot_kwargs = {
        "portal": portal,
        "source_id": str(source_id),
        "source_url": source_url,
        "title": data.get("title"),
        "price": data.get("price"),
        "currency": data.get("currency", "EUR"),
        "address": data.get("address"),
        "lat": data.get("lat"),
        "lng": data.get("lng"),
        "area_m2": data.get("area"),
        "bedrooms": data.get("bedrooms"),
        "bathrooms": data.get("bathrooms"),
        "property_type": data.get("property_type"),
        "operation_type": data.get("operation_type"),
        "description": data.get("description"),
        "image_urls": data.get("images", []),
        "advertiser_name": data.get("advertiser_name"),
        "advertiser_type": data.get("advertiser_type"),
        "seller_type_signal": data.get("seller_type"),
    }

    if captured_at:
        snapshot_kwargs["captured_at"] = captured_at

    snapshot = ListingSnapshot(**snapshot_kwargs)

    # Ingest into tracker
    db = ListingTrackerDB(db_path)
    is_new, events = db.ingest_snapshot(snapshot)

    return True, {
        "ingested": is_new,
        "portal": portal,
        "source_id": source_id,
        "source_url": source_url,
        "extracted_fields": {k: v for k, v in data.items() if v is not None and k != "images"},
        "image_count": len(data.get("images", [])),
        "events": [e.to_dict() for e in events],
    }


def main():
    parser = argparse.ArgumentParser(
        description="Pipeline: HTML fixture -> inmo_worker.extract_listing -> listing_tracker",
        epilog="RGPD/LOPDGDD: No phone extraction. Ad link (source_url) is the contact reference."
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Ingest command
    ingest_parser = subparsers.add_parser("ingest", help="Ingest a listing from HTML file")
    ingest_parser.add_argument("--file", "-f", required=True, help="HTML file path")
    ingest_parser.add_argument("--portal", "-p", required=True, help="Portal ID")
    ingest_parser.add_argument("--source-url", "-u", required=True, help="Original listing URL")
    ingest_parser.add_argument("--config", "-c", help="Portal config JSON file")
    ingest_parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Database path")
    ingest_parser.add_argument("--captured-at", help="ISO timestamp for historical ingestion")
    ingest_parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON")

    # Batch command
    batch_parser = subparsers.add_parser("batch", help="Batch ingest from directory")
    batch_parser.add_argument("--dir", "-d", required=True, help="Directory with HTML files")
    batch_parser.add_argument("--portal", "-p", required=True, help="Portal ID")
    batch_parser.add_argument("--url-pattern", help="URL pattern with {filename} placeholder")
    batch_parser.add_argument("--config", "-c", help="Portal config JSON file")
    batch_parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Database path")
    batch_parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON")

    # Analyze command (extract without ingesting)
    analyze_parser = subparsers.add_parser("analyze", help="Analyze HTML without ingesting")
    analyze_parser.add_argument("--file", "-f", required=True, help="HTML file path")
    analyze_parser.add_argument("--source-url", "-u", required=True, help="Original listing URL")
    analyze_parser.add_argument("--config", "-c", help="Portal config JSON file")
    analyze_parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON")

    args = parser.parse_args()

    if args.command == "ingest":
        success, result = ingest_from_file(
            args.file,
            args.portal,
            args.source_url,
            args.db,
            args.config,
            getattr(args, "captured_at", None)
        )
        indent = 2 if args.pretty else None
        print(json.dumps(result, indent=indent, ensure_ascii=False))
        sys.exit(0 if success else 1)

    elif args.command == "batch":
        results = []
        dir_path = Path(args.dir)

        for html_file in dir_path.glob("*.html"):
            if args.url_pattern:
                source_url = args.url_pattern.format(filename=html_file.stem)
            else:
                source_url = f"https://example.com/{args.portal}/{html_file.stem}"

            success, result = ingest_from_file(
                str(html_file),
                args.portal,
                source_url,
                args.db,
                args.config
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

        # Load config
        if args.config:
            config = json.loads(Path(args.config).read_text())
        else:
            config = {"listing": {"fields": {}}}

        data = extract_listing(html, args.source_url, config)

        indent = 2 if args.pretty else None
        print(json.dumps({
            "source_url": args.source_url,
            "extracted_data": data,
        }, indent=indent, ensure_ascii=False))


if __name__ == "__main__":
    main()
