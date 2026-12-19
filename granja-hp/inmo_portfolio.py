#!/usr/bin/env python3
"""
inmo_portfolio.py - Portfolio monitoring for RuralCoast.

Monitors client's portfolio across all portals to detect:
- Listings republished by other agencies
- Positioning in search results
- Competitor activity

Usage:
    # Upload and monitor portfolio
    python inmo_portfolio.py upload --excel cartera.xlsx

    # Run daily check
    python inmo_portfolio.py check --portfolio-id 123

    # Generate full report
    python inmo_portfolio.py report --portfolio-id 123 --output informe.xlsx

Environment:
    INMO_PORTFOLIO_DB - SQLite database path (default: data/portfolios.db)

RGPD/LOPDGDD: No phone extraction. Ad link is the contact reference.
"""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple
from contextlib import contextmanager

# Add parent directory for imports
SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

from inmo_worker import extract_listing, load_source_config

try:
    from inmo_matcher import match_properties, haversine_distance
    HAS_MATCHER = True
except ImportError:
    HAS_MATCHER = False

from inmo_search import search_listings, SearchCriteria, SearchResult
from inmo_position import check_position, PositionResult
from inmo_export import export_to_excel

try:
    from inmo_ai import parse_excel_with_ai, generate_positioning_recommendations
    HAS_AI = True
except ImportError:
    HAS_AI = False

try:
    from openpyxl import load_workbook
    HAS_OPENPYXL = True
except ImportError:
    HAS_OPENPYXL = False


# Configuration
DEFAULT_DB_PATH = os.environ.get(
    "INMO_PORTFOLIO_DB",
    str(SCRIPT_DIR / "data" / "portfolios.db")
)

# Portals to monitor
MONITORED_PORTALS = ["idealista", "fotocasa", "habitaclia", "milanuncios", "pisos_com"]


@dataclass
class PortfolioProperty:
    """A property in the client's portfolio."""
    id: int = 0
    portfolio_id: int = 0
    external_id: str = ""  # Client's reference ID
    title: str = ""
    address: str = ""
    zone: str = ""
    price: float = 0
    bedrooms: int = 0
    bathrooms: int = 0
    area_m2: float = 0
    property_type: str = ""
    lat: float = None
    lng: float = None
    source_url: str = ""  # Client's listing URL (if any)
    created_at: str = ""
    updated_at: str = ""


@dataclass
class PortfolioMatch:
    """A match found for a portfolio property."""
    id: int = 0
    property_id: int = 0
    portal: str = ""
    source_id: str = ""
    source_url: str = ""
    title: str = ""
    price: float = 0
    seller_type: str = ""  # private, agency
    match_type: str = ""  # exact, geo_match, similar
    similarity_score: float = 0
    is_own_listing: bool = False  # True if it's the client's listing
    is_competitor: bool = False  # True if another agency has it
    found_at: str = ""
    last_seen: str = ""
    position: int = None  # Position in search results


@dataclass
class PortfolioAlert:
    """Alert for portfolio monitoring."""
    id: int = 0
    property_id: int = 0
    alert_type: str = ""  # competitor_found, position_drop, price_change
    severity: str = ""  # high, medium, low
    message: str = ""
    details: Dict = field(default_factory=dict)
    created_at: str = ""
    acknowledged: bool = False


class PortfolioDatabase:
    """SQLite database for portfolio management."""

    def __init__(self, db_path: str = None):
        self.db_path = db_path or DEFAULT_DB_PATH
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self):
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS portfolios (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_id TEXT NOT NULL,
                    name TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS portfolio_properties (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    portfolio_id INTEGER NOT NULL,
                    external_id TEXT,
                    title TEXT,
                    address TEXT,
                    zone TEXT,
                    price REAL,
                    bedrooms INTEGER,
                    bathrooms INTEGER,
                    area_m2 REAL,
                    property_type TEXT,
                    lat REAL,
                    lng REAL,
                    source_url TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (portfolio_id) REFERENCES portfolios(id)
                );

                CREATE TABLE IF NOT EXISTS portfolio_matches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    property_id INTEGER NOT NULL,
                    portal TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    source_url TEXT,
                    title TEXT,
                    price REAL,
                    seller_type TEXT,
                    match_type TEXT,
                    similarity_score REAL,
                    is_own_listing INTEGER DEFAULT 0,
                    is_competitor INTEGER DEFAULT 0,
                    position INTEGER,
                    found_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    last_seen TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (property_id) REFERENCES portfolio_properties(id),
                    UNIQUE(property_id, portal, source_id)
                );

                CREATE TABLE IF NOT EXISTS portfolio_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    property_id INTEGER NOT NULL,
                    alert_type TEXT NOT NULL,
                    severity TEXT,
                    message TEXT,
                    details TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    acknowledged INTEGER DEFAULT 0,
                    FOREIGN KEY (property_id) REFERENCES portfolio_properties(id)
                );

                CREATE INDEX IF NOT EXISTS idx_properties_portfolio
                    ON portfolio_properties(portfolio_id);
                CREATE INDEX IF NOT EXISTS idx_matches_property
                    ON portfolio_matches(property_id);
                CREATE INDEX IF NOT EXISTS idx_alerts_property
                    ON portfolio_alerts(property_id, acknowledged);
            """)

    def create_portfolio(self, client_id: str, name: str = None) -> int:
        """Create a new portfolio."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO portfolios (client_id, name) VALUES (?, ?)",
                (client_id, name or f"Portfolio {client_id}")
            )
            return cursor.lastrowid

    def add_property(self, portfolio_id: int, prop: PortfolioProperty) -> int:
        """Add property to portfolio."""
        with self._connect() as conn:
            cursor = conn.execute("""
                INSERT INTO portfolio_properties
                (portfolio_id, external_id, title, address, zone, price,
                 bedrooms, bathrooms, area_m2, property_type, lat, lng, source_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                portfolio_id, prop.external_id, prop.title, prop.address,
                prop.zone, prop.price, prop.bedrooms, prop.bathrooms,
                prop.area_m2, prop.property_type, prop.lat, prop.lng,
                prop.source_url
            ))
            return cursor.lastrowid

    def get_properties(self, portfolio_id: int) -> List[PortfolioProperty]:
        """Get all properties in portfolio."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM portfolio_properties WHERE portfolio_id = ?",
                (portfolio_id,)
            ).fetchall()
            return [PortfolioProperty(**dict(row)) for row in rows]

    def add_match(self, match: PortfolioMatch) -> int:
        """Add or update a match."""
        with self._connect() as conn:
            cursor = conn.execute("""
                INSERT INTO portfolio_matches
                (property_id, portal, source_id, source_url, title, price,
                 seller_type, match_type, similarity_score, is_own_listing,
                 is_competitor, position)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(property_id, portal, source_id) DO UPDATE SET
                    title = excluded.title,
                    price = excluded.price,
                    seller_type = excluded.seller_type,
                    similarity_score = excluded.similarity_score,
                    position = excluded.position,
                    last_seen = CURRENT_TIMESTAMP
            """, (
                match.property_id, match.portal, match.source_id,
                match.source_url, match.title, match.price,
                match.seller_type, match.match_type, match.similarity_score,
                1 if match.is_own_listing else 0,
                1 if match.is_competitor else 0,
                match.position
            ))
            return cursor.lastrowid

    def get_matches(self, property_id: int) -> List[PortfolioMatch]:
        """Get all matches for a property."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM portfolio_matches WHERE property_id = ? ORDER BY similarity_score DESC",
                (property_id,)
            ).fetchall()
            return [PortfolioMatch(**{
                **dict(row),
                "is_own_listing": bool(row["is_own_listing"]),
                "is_competitor": bool(row["is_competitor"])
            }) for row in rows]

    def add_alert(self, alert: PortfolioAlert) -> int:
        """Add an alert."""
        with self._connect() as conn:
            cursor = conn.execute("""
                INSERT INTO portfolio_alerts
                (property_id, alert_type, severity, message, details)
                VALUES (?, ?, ?, ?, ?)
            """, (
                alert.property_id, alert.alert_type, alert.severity,
                alert.message, json.dumps(alert.details)
            ))
            return cursor.lastrowid

    def get_pending_alerts(self, portfolio_id: int = None) -> List[PortfolioAlert]:
        """Get unacknowledged alerts."""
        with self._connect() as conn:
            if portfolio_id:
                rows = conn.execute("""
                    SELECT a.* FROM portfolio_alerts a
                    JOIN portfolio_properties p ON a.property_id = p.id
                    WHERE p.portfolio_id = ? AND a.acknowledged = 0
                    ORDER BY a.created_at DESC
                """, (portfolio_id,)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM portfolio_alerts WHERE acknowledged = 0 ORDER BY created_at DESC"
                ).fetchall()

            return [PortfolioAlert(**{
                **dict(row),
                "details": json.loads(row["details"]) if row["details"] else {},
                "acknowledged": bool(row["acknowledged"])
            }) for row in rows]


def parse_portfolio_excel(excel_path: str, use_ai: bool = True) -> List[Dict]:
    """
    Parse portfolio Excel file, using AI for non-standard formats.

    Args:
        excel_path: Path to Excel file
        use_ai: Use AI to parse non-standard formats

    Returns:
        List of property dictionaries
    """
    if not HAS_OPENPYXL:
        raise ImportError("openpyxl not installed. Run: pip install openpyxl")

    wb = load_workbook(excel_path, read_only=True)
    ws = wb.active

    # Get headers
    headers = [str(c.value).lower().strip() if c.value else "" for c in ws[1]]

    # Standard column mappings
    standard_mappings = {
        "referencia": "external_id",
        "ref": "external_id",
        "id": "external_id",
        "titulo": "title",
        "title": "title",
        "nombre": "title",
        "direccion": "address",
        "address": "address",
        "zona": "zone",
        "zone": "zone",
        "localidad": "zone",
        "precio": "price",
        "price": "price",
        "habitaciones": "bedrooms",
        "dormitorios": "bedrooms",
        "bedrooms": "bedrooms",
        "banos": "bathrooms",
        "bathrooms": "bathrooms",
        "superficie": "area_m2",
        "metros": "area_m2",
        "m2": "area_m2",
        "area": "area_m2",
        "tipo": "property_type",
        "type": "property_type",
        "url": "source_url",
        "enlace": "source_url",
        "link": "source_url",
        "latitud": "lat",
        "lat": "lat",
        "longitud": "lng",
        "lng": "lng",
        "lon": "lng",
    }

    # Try standard mapping first
    column_map = {}
    unmapped = []

    for i, header in enumerate(headers):
        if header in standard_mappings:
            column_map[i] = standard_mappings[header]
        else:
            # Check partial matches
            matched = False
            for key, field in standard_mappings.items():
                if key in header:
                    column_map[i] = field
                    matched = True
                    break
            if not matched and header:
                unmapped.append(header)

    # If too many unmapped columns, try AI
    if len(unmapped) > len(column_map) and use_ai and HAS_AI:
        print("Using AI to parse non-standard Excel format...", file=sys.stderr)
        sample_rows = []
        for row in ws.iter_rows(min_row=2, max_row=5, values_only=True):
            sample_rows.append(list(row))

        ai_result = parse_excel_with_ai(headers, sample_rows)
        if "mapping" in ai_result:
            for excel_col, field in ai_result["mapping"].items():
                try:
                    col_idx = headers.index(excel_col.lower())
                    column_map[col_idx] = field
                except ValueError:
                    pass

    # Parse rows
    properties = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        prop = {}
        for col_idx, field in column_map.items():
            if col_idx < len(row) and row[col_idx] is not None:
                value = row[col_idx]
                # Type conversion
                if field in ("price", "area_m2", "lat", "lng"):
                    try:
                        value = float(value)
                    except (ValueError, TypeError):
                        value = None
                elif field in ("bedrooms", "bathrooms"):
                    try:
                        value = int(value)
                    except (ValueError, TypeError):
                        value = None
                prop[field] = value

        if prop.get("title") or prop.get("address") or prop.get("external_id"):
            properties.append(prop)

    return properties


def check_portfolio(
    portfolio_id: int,
    db: PortfolioDatabase,
    salida: tuple = None,
    check_positions: bool = True
) -> Dict:
    """
    Run full portfolio check: search portals for matches and check positions.

    Args:
        portfolio_id: Portfolio ID to check
        db: Database connection
        salida: Proxy tuple
        check_positions: Also check positioning

    Returns:
        Dict with check results
    """
    properties = db.get_properties(portfolio_id)
    results = {
        "portfolio_id": portfolio_id,
        "properties_checked": 0,
        "matches_found": 0,
        "competitor_matches": 0,
        "own_listings": 0,
        "alerts_generated": 0,
        "checked_at": datetime.utcnow().isoformat() + "Z"
    }

    for prop in properties:
        results["properties_checked"] += 1

        # Search each portal
        for portal in MONITORED_PORTALS:
            try:
                # Search for similar properties
                criteria = SearchCriteria(
                    zone=prop.zone or prop.address or "",
                    portal=portal,
                    bedrooms_min=max(1, (prop.bedrooms or 2) - 1),
                    price_min=(prop.price or 0) * 0.7,
                    price_max=(prop.price or float("inf")) * 1.3,
                    max_results=20
                )

                search_results = search_listings(criteria, salida, max_pages=2)

                for sr in search_results:
                    # Simple matching: check price and location similarity
                    is_match = False
                    similarity_score = 0.0
                    match_type = "unknown"

                    # Price match (+/- 20%)
                    if prop.price and sr.price:
                        price_ratio = min(prop.price, sr.price) / max(prop.price, sr.price)
                        if price_ratio > 0.8:
                            similarity_score += 0.3
                            is_match = True

                    # Geo match (if coordinates available)
                    if prop.lat and prop.lng and HAS_MATCHER:
                        # TODO: Get sr lat/lng from extraction
                        pass

                    # Bedrooms match
                    if prop.bedrooms and sr.bedrooms:
                        if abs(prop.bedrooms - sr.bedrooms) <= 1:
                            similarity_score += 0.2
                            is_match = True

                    # Area match (+/- 20%)
                    if prop.area_m2 and sr.area_m2:
                        area_ratio = min(prop.area_m2, sr.area_m2) / max(prop.area_m2, sr.area_m2)
                        if area_ratio > 0.8:
                            similarity_score += 0.2
                            is_match = True

                    # Title/address similarity
                    if prop.title and sr.title:
                        # Simple word overlap
                        words_prop = set(prop.title.lower().split())
                        words_sr = set(sr.title.lower().split())
                        overlap = len(words_prop & words_sr) / max(len(words_prop), len(words_sr), 1)
                        if overlap > 0.3:
                            similarity_score += 0.3
                            match_type = "title_match"
                            is_match = True

                    if is_match and similarity_score > 0.3:
                        # Determine if it's own listing or competitor
                        is_own = False
                        is_competitor = False

                        if prop.source_url and prop.source_url in sr.source_url:
                            is_own = True
                        elif sr.seller_type == "agency":
                            is_competitor = True

                        match = PortfolioMatch(
                            property_id=prop.id,
                            portal=portal,
                            source_id=sr.source_id,
                            source_url=sr.source_url,
                            title=sr.title,
                            price=sr.price,
                            seller_type=sr.seller_type,
                            match_type=match_type,
                            similarity_score=similarity_score,
                            is_own_listing=is_own,
                            is_competitor=is_competitor
                        )

                        db.add_match(match)
                        results["matches_found"] += 1

                        if is_own:
                            results["own_listings"] += 1

                            # Check position if requested
                            if check_positions:
                                pos_result = check_position(
                                    sr.source_url,
                                    zone=prop.zone or prop.address,
                                    portal=portal,
                                    salida=salida
                                )
                                if pos_result.position:
                                    match.position = pos_result.position
                                    db.add_match(match)

                                    # Alert if not in top 3
                                    if pos_result.position > 3:
                                        alert = PortfolioAlert(
                                            property_id=prop.id,
                                            alert_type="position_drop",
                                            severity="medium" if pos_result.position <= 10 else "high",
                                            message=f"Tu anuncio está en posición #{pos_result.position} en {portal}",
                                            details={
                                                "portal": portal,
                                                "position": pos_result.position,
                                                "total": pos_result.total_results,
                                                "source_url": sr.source_url
                                            }
                                        )
                                        db.add_alert(alert)
                                        results["alerts_generated"] += 1

                        elif is_competitor:
                            results["competitor_matches"] += 1

                            # Generate alert for competitor
                            alert = PortfolioAlert(
                                property_id=prop.id,
                                alert_type="competitor_found",
                                severity="high",
                                message=f"Tu inmueble '{prop.title}' está publicado por otra agencia en {portal}",
                                details={
                                    "portal": portal,
                                    "competitor_url": sr.source_url,
                                    "competitor_price": sr.price,
                                    "your_price": prop.price,
                                    "similarity": match_result["similarity_score"]
                                }
                            )
                            db.add_alert(alert)
                            results["alerts_generated"] += 1

            except Exception as e:
                print(f"Error checking {portal} for property {prop.id}: {e}", file=sys.stderr)

    return results


def generate_portfolio_report(
    portfolio_id: int,
    db: PortfolioDatabase,
    output_path: str = None,
    include_recommendations: bool = True
) -> Dict:
    """
    Generate full portfolio report.

    Args:
        portfolio_id: Portfolio ID
        db: Database connection
        output_path: Output Excel path
        include_recommendations: Include AI recommendations

    Returns:
        Report dict
    """
    properties = db.get_properties(portfolio_id)
    alerts = db.get_pending_alerts(portfolio_id)

    report = {
        "portfolio_id": portfolio_id,
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "total_properties": len(properties),
        "properties": [],
        "alerts": [asdict(a) for a in alerts],
        "summary": {
            "with_competitors": 0,
            "well_positioned": 0,
            "needs_attention": 0
        }
    }

    for prop in properties:
        matches = db.get_matches(prop.id)

        prop_report = {
            **asdict(prop),
            "matches": [asdict(m) for m in matches],
            "competitor_count": sum(1 for m in matches if m.is_competitor),
            "own_listings": [m for m in matches if m.is_own_listing],
            "best_position": None,
            "recommendations": []
        }

        # Find best position
        own_positions = [m.position for m in matches if m.is_own_listing and m.position]
        if own_positions:
            prop_report["best_position"] = min(own_positions)

        # Categorize
        if prop_report["competitor_count"] > 0:
            report["summary"]["with_competitors"] += 1
        if prop_report["best_position"] and prop_report["best_position"] <= 3:
            report["summary"]["well_positioned"] += 1
        elif prop_report["best_position"] and prop_report["best_position"] > 10:
            report["summary"]["needs_attention"] += 1

        # AI recommendations if requested
        if include_recommendations and HAS_AI and prop_report["best_position"] and prop_report["best_position"] > 3:
            try:
                recs = generate_positioning_recommendations(
                    asdict(prop),
                    position=prop_report["best_position"]
                )
                prop_report["recommendations"] = recs
            except Exception as e:
                print(f"AI recommendation error: {e}", file=sys.stderr)

        report["properties"].append(prop_report)

    # Export to Excel if requested
    if output_path:
        # Flatten for Excel
        excel_data = []
        for prop in report["properties"]:
            row = {
                "ID": prop.get("external_id", prop.get("id")),
                "Título": prop.get("title"),
                "Dirección": prop.get("address"),
                "Zona": prop.get("zone"),
                "Precio": prop.get("price"),
                "Habitaciones": prop.get("bedrooms"),
                "Superficie": prop.get("area_m2"),
                "Mejor Posición": prop.get("best_position") or "N/A",
                "Competidores": prop.get("competitor_count", 0),
                "Tu Enlace": prop.get("source_url", ""),
                "Estado": "OK" if prop.get("best_position", 99) <= 3 else "Mejorar"
            }
            excel_data.append(row)

        export_to_excel(excel_data, output_path, "Informe Cartera")

    return report


def main():
    parser = argparse.ArgumentParser(
        description="Portfolio monitoring for RuralCoast",
        epilog="RGPD/LOPDGDD: No phone extraction."
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Upload command
    upload_parser = subparsers.add_parser("upload", help="Upload portfolio from Excel")
    upload_parser.add_argument("--excel", "-e", required=True, help="Excel file")
    upload_parser.add_argument("--client-id", "-c", required=True, help="Client ID")
    upload_parser.add_argument("--name", "-n", help="Portfolio name")
    upload_parser.add_argument("--db", help="Database path")

    # Check command
    check_parser = subparsers.add_parser("check", help="Run portfolio check")
    check_parser.add_argument("--portfolio-id", "-p", type=int, required=True)
    check_parser.add_argument("--no-positions", action="store_true",
                              help="Skip position checking")
    check_parser.add_argument("--db", help="Database path")
    check_parser.add_argument("--output", "-o", help="Output JSON")

    # Report command
    report_parser = subparsers.add_parser("report", help="Generate report")
    report_parser.add_argument("--portfolio-id", "-p", type=int, required=True)
    report_parser.add_argument("--output", "-o", required=True, help="Output Excel")
    report_parser.add_argument("--no-ai", action="store_true",
                               help="Skip AI recommendations")
    report_parser.add_argument("--db", help="Database path")

    # Alerts command
    alerts_parser = subparsers.add_parser("alerts", help="View pending alerts")
    alerts_parser.add_argument("--portfolio-id", "-p", type=int)
    alerts_parser.add_argument("--db", help="Database path")

    args = parser.parse_args()

    db = PortfolioDatabase(args.db if hasattr(args, 'db') and args.db else None)

    if args.command == "upload":
        # Parse Excel
        print(f"Parsing {args.excel}...", file=sys.stderr)
        properties = parse_portfolio_excel(args.excel)
        print(f"Found {len(properties)} properties", file=sys.stderr)

        # Create portfolio
        portfolio_id = db.create_portfolio(args.client_id, args.name)
        print(f"Created portfolio {portfolio_id}", file=sys.stderr)

        # Add properties
        for prop_data in properties:
            prop = PortfolioProperty(**prop_data)
            db.add_property(portfolio_id, prop)

        print(f"Added {len(properties)} properties to portfolio {portfolio_id}")
        print(f"\nNext: python inmo_portfolio.py check --portfolio-id {portfolio_id}")

    elif args.command == "check":
        print(f"Checking portfolio {args.portfolio_id}...", file=sys.stderr)
        results = check_portfolio(
            args.portfolio_id,
            db,
            check_positions=not args.no_positions
        )

        print(f"\nResults:", file=sys.stderr)
        print(f"  Properties checked: {results['properties_checked']}", file=sys.stderr)
        print(f"  Matches found: {results['matches_found']}", file=sys.stderr)
        print(f"  Competitor matches: {results['competitor_matches']}", file=sys.stderr)
        print(f"  Own listings found: {results['own_listings']}", file=sys.stderr)
        print(f"  Alerts generated: {results['alerts_generated']}", file=sys.stderr)

        if args.output:
            Path(args.output).write_text(
                json.dumps(results, indent=2, ensure_ascii=False),
                encoding="utf-8"
            )

    elif args.command == "report":
        print(f"Generating report for portfolio {args.portfolio_id}...", file=sys.stderr)
        report = generate_portfolio_report(
            args.portfolio_id,
            db,
            output_path=args.output,
            include_recommendations=not args.no_ai
        )

        print(f"\nReport saved to {args.output}", file=sys.stderr)
        print(f"  Total properties: {report['total_properties']}", file=sys.stderr)
        print(f"  With competitors: {report['summary']['with_competitors']}", file=sys.stderr)
        print(f"  Well positioned: {report['summary']['well_positioned']}", file=sys.stderr)
        print(f"  Needs attention: {report['summary']['needs_attention']}", file=sys.stderr)

    elif args.command == "alerts":
        alerts = db.get_pending_alerts(args.portfolio_id)
        if alerts:
            for alert in alerts:
                severity_icon = "🔴" if alert.severity == "high" else "🟡" if alert.severity == "medium" else "🟢"
                print(f"{severity_icon} [{alert.alert_type}] {alert.message}")
                print(f"   Created: {alert.created_at}")
                if alert.details:
                    print(f"   Details: {json.dumps(alert.details, ensure_ascii=False)}")
                print()
        else:
            print("No pending alerts")


if __name__ == "__main__":
    main()
