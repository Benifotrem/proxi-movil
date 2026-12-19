#!/usr/bin/env python3
"""
inmo_export.py - Export real estate listings to Excel format.

Exports search results or tracker data to Excel (.xlsx) with proper formatting.
RGPD compliant: includes source_url (ad link) instead of phone number.

Usage:
    # Export search results to Excel
    python inmo_export.py --input results.json --output listings.xlsx

    # Export from listing_tracker database
    python inmo_export.py --from-tracker --portal idealista --output listings.xlsx

    # Export only private sellers
    python inmo_export.py --from-tracker --seller-type private --output privados.xlsx

Dependencies:
    pip install openpyxl

RGPD/LOPDGDD: No phone field. source_url is the contact reference.
"""

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any

try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    HAS_OPENPYXL = True
except ImportError:
    HAS_OPENPYXL = False
    Workbook = None  # type: ignore

# Add parent directory for imports
SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

try:
    from listing_tracker import ListingTrackerDB, DEFAULT_DB_PATH
    HAS_TRACKER = True
except ImportError:
    HAS_TRACKER = False
    DEFAULT_DB_PATH = None


# Excel column configuration
EXCEL_COLUMNS = [
    {"key": "portal", "header": "Portal", "width": 12},
    {"key": "source_id", "header": "ID Anuncio", "width": 15},
    {"key": "title", "header": "Título", "width": 50},
    {"key": "price", "header": "Precio (€)", "width": 15, "format": "#,##0"},
    {"key": "address", "header": "Dirección", "width": 40},
    {"key": "bedrooms", "header": "Habitaciones", "width": 12},
    {"key": "bathrooms", "header": "Baños", "width": 10},
    {"key": "area_m2", "header": "Superficie (m²)", "width": 15},
    {"key": "property_type", "header": "Tipo", "width": 15},
    {"key": "seller_type", "header": "Vendedor", "width": 12},
    {"key": "days_on_market", "header": "Días en mercado", "width": 15},
    {"key": "friction_score", "header": "Fricción", "width": 10},
    {"key": "source_url", "header": "Enlace al anuncio", "width": 60},
    {"key": "captured_at", "header": "Fecha captura", "width": 20},
]


def check_dependencies():
    """Check if required dependencies are installed."""
    if not HAS_OPENPYXL:
        print("Error: openpyxl not installed. Run: pip install openpyxl", file=sys.stderr)
        sys.exit(1)


def create_excel_workbook(
    listings: List[Dict],
    title: str = "Listado de Inmuebles"
) -> "Workbook":
    """
    Create Excel workbook from listing data.

    Args:
        listings: List of listing dictionaries
        title: Sheet title

    Returns:
        openpyxl Workbook object
    """
    check_dependencies()

    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]  # Excel sheet name limit

    # Styles
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
    header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    cell_alignment = Alignment(vertical="center", wrap_text=True)
    thin_border = Border(
        left=Side(style="thin"),
        right=Side(style="thin"),
        top=Side(style="thin"),
        bottom=Side(style="thin")
    )

    # Private seller highlight
    private_fill = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")

    # Write headers
    for col_idx, col_config in enumerate(EXCEL_COLUMNS, 1):
        cell = ws.cell(row=1, column=col_idx, value=col_config["header"])
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_alignment
        cell.border = thin_border
        ws.column_dimensions[get_column_letter(col_idx)].width = col_config["width"]

    # Write data
    for row_idx, listing in enumerate(listings, 2):
        is_private = listing.get("seller_type") == "private"

        for col_idx, col_config in enumerate(EXCEL_COLUMNS, 1):
            key = col_config["key"]
            value = listing.get(key, "")

            # Format specific fields
            if key == "price" and value:
                try:
                    value = float(value)
                except (ValueError, TypeError):
                    pass
            elif key == "source_url" and value:
                # Keep URL as text, will be hyperlinked
                pass
            elif key == "captured_at" and value:
                # Format datetime
                if isinstance(value, str):
                    try:
                        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                        value = dt.strftime("%Y-%m-%d %H:%M")
                    except ValueError:
                        pass

            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = cell_alignment
            cell.border = thin_border

            # Highlight private sellers
            if is_private:
                cell.fill = private_fill

            # Number format for price
            if key == "price" and "format" in col_config:
                cell.number_format = col_config["format"]

    # Add hyperlinks for source_url
    url_col_idx = next(
        (i for i, c in enumerate(EXCEL_COLUMNS, 1) if c["key"] == "source_url"),
        None
    )
    if url_col_idx:
        for row_idx in range(2, len(listings) + 2):
            cell = ws.cell(row=row_idx, column=url_col_idx)
            if cell.value and cell.value.startswith("http"):
                cell.hyperlink = cell.value
                cell.font = Font(color="0563C1", underline="single")

    # Freeze header row
    ws.freeze_panes = "A2"

    # Add autofilter
    ws.auto_filter.ref = f"A1:{get_column_letter(len(EXCEL_COLUMNS))}{len(listings) + 1}"

    return wb


def export_to_excel(
    listings: List[Dict],
    output_path: str,
    title: str = "Listado de Inmuebles"
) -> str:
    """
    Export listings to Excel file.

    Args:
        listings: List of listing dictionaries
        output_path: Output file path
        title: Sheet title

    Returns:
        Output file path
    """
    wb = create_excel_workbook(listings, title)
    wb.save(output_path)
    return output_path


def load_from_json(json_path: str) -> List[Dict]:
    """Load listings from JSON file."""
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    # Handle different JSON structures
    if isinstance(data, list):
        return data
    elif isinstance(data, dict):
        if "results" in data:
            return data["results"]
        elif "listings" in data:
            return data["listings"]
        else:
            return [data]
    return []


def load_from_tracker(
    db_path: str = None,
    portal: Optional[str] = None,
    seller_type: Optional[str] = None,
    min_friction: Optional[int] = None,
    days_min: Optional[int] = None,
    days_max: Optional[int] = None,
    limit: int = 1000
) -> List[Dict]:
    """
    Load listings from listing_tracker database.

    Args:
        db_path: Database path
        portal: Filter by portal
        seller_type: Filter by seller type (private/agency)
        min_friction: Minimum friction score
        days_min: Minimum days on market
        days_max: Maximum days on market
        limit: Maximum results

    Returns:
        List of listing dictionaries
    """
    if not HAS_TRACKER:
        raise ImportError("listing_tracker not available")

    db_path = db_path or DEFAULT_DB_PATH
    db = ListingTrackerDB(db_path)

    # Build query
    # TODO:USER - listing_tracker.py needs a query method with filters
    # For now, export all and filter in Python
    listings = []

    # Get all listings (this is a simplified version)
    # The actual implementation depends on listing_tracker's API
    try:
        # Try to use export functionality if available
        records = db.export_records(
            portal=portal,
            min_friction=min_friction,
            limit=limit
        )

        for record in records:
            listing = record.to_dict() if hasattr(record, 'to_dict') else dict(record)

            # Apply additional filters
            if seller_type and listing.get("seller_type_signal") != seller_type:
                continue
            if days_min and (listing.get("days_on_market") or 0) < days_min:
                continue
            if days_max and (listing.get("days_on_market") or float("inf")) > days_max:
                continue

            # Rename fields for Excel
            listing["seller_type"] = listing.pop("seller_type_signal", "unknown")

            listings.append(listing)

    except Exception as e:
        print(f"Error loading from tracker: {e}", file=sys.stderr)

    return listings[:limit]


def main():
    parser = argparse.ArgumentParser(
        description="Export real estate listings to Excel",
        epilog="RGPD/LOPDGDD: No phone field. source_url is the contact reference."
    )

    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument("--input", "-i",
                             help="Input JSON file")
    input_group.add_argument("--from-tracker", action="store_true",
                             help="Load from listing_tracker database")

    parser.add_argument("--output", "-o", required=True,
                        help="Output Excel file (.xlsx)")
    parser.add_argument("--title", "-t", default="Listado de Inmuebles",
                        help="Sheet title")

    # Filters (for tracker)
    parser.add_argument("--portal", "-p",
                        help="Filter by portal")
    parser.add_argument("--seller-type", "-s",
                        choices=["private", "agency"],
                        help="Filter by seller type")
    parser.add_argument("--min-friction", type=int,
                        help="Minimum friction score")
    parser.add_argument("--days-min", type=int,
                        help="Minimum days on market")
    parser.add_argument("--days-max", type=int,
                        help="Maximum days on market")
    parser.add_argument("--limit", "-n", type=int, default=1000,
                        help="Maximum results (default: 1000)")

    parser.add_argument("--db",
                        help="Tracker database path")

    args = parser.parse_args()

    # Check dependencies
    check_dependencies()

    # Load data
    if args.input:
        listings = load_from_json(args.input)
        print(f"Loaded {len(listings)} listings from {args.input}", file=sys.stderr)
    else:
        if not HAS_TRACKER:
            print("Error: listing_tracker not available", file=sys.stderr)
            sys.exit(1)

        listings = load_from_tracker(
            db_path=args.db,
            portal=args.portal,
            seller_type=args.seller_type,
            min_friction=args.min_friction,
            days_min=args.days_min,
            days_max=args.days_max,
            limit=args.limit
        )
        print(f"Loaded {len(listings)} listings from tracker", file=sys.stderr)

    if not listings:
        print("No listings to export", file=sys.stderr)
        sys.exit(0)

    # Export
    output_path = export_to_excel(listings, args.output, args.title)
    print(f"Exported {len(listings)} listings to {output_path}")


if __name__ == "__main__":
    main()
