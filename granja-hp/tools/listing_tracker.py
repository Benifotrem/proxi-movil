#!/usr/bin/env python3
"""
listing_tracker.py - Lifecycle tracking and duplicate detection for real estate listings.

Maintains snapshot history in SQLite, detects price changes, withdrawals/re-publications,
and finds duplicates by location/features.

Usage:
    # Ingest a listing snapshot
    python listing_tracker.py ingest --portal idealista --data '{"source_id": "123", ...}'
    python listing_tracker.py ingest --portal idealista --file snapshot.json

    # Check listing history
    python listing_tracker.py history --portal idealista --source-id 123

    # Find duplicates
    python listing_tracker.py duplicates --portal idealista --source-id 123
    python listing_tracker.py duplicates --lat 40.4168 --lng -3.7038 --radius 100

    # Market signals
    python listing_tracker.py signals --portal idealista --source-id 123

    # Export listings to CSV/JSON
    python listing_tracker.py export --format csv --output listings.csv
    python listing_tracker.py export --format json --portal idealista --min-friction 20 --pretty
    python listing_tracker.py export --format csv --min-friction 30 --output high_friction.csv

    # Run tests with synthetic data
    python listing_tracker.py test

RGPD/LOPDGDD: No phone extraction. Ad link (source_url) is the contact reference.
"""

import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple
from contextlib import contextmanager


# Default database path
DEFAULT_DB_PATH = os.environ.get(
    "LISTING_TRACKER_DB",
    str(Path(__file__).parent.parent / "data" / "listing_tracker.db")
)


@dataclass
class ListingSnapshot:
    """A point-in-time snapshot of a listing."""
    portal: str
    source_id: str
    source_url: str  # RGPD: This is the contact reference
    title: Optional[str] = None
    price: Optional[float] = None
    currency: str = "EUR"
    address: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    area_m2: Optional[float] = None
    bedrooms: Optional[int] = None
    bathrooms: Optional[int] = None
    property_type: Optional[str] = None
    operation_type: Optional[str] = None
    description: Optional[str] = None
    image_urls: List[str] = field(default_factory=list)
    advertiser_name: Optional[str] = None
    advertiser_type: Optional[str] = None  # Raw value from portal (particular, profesional, etc.)
    raw_data: Optional[dict] = None
    captured_at: Optional[str] = None  # ISO format
    # Seller type signal (heuristic, not guaranteed - for analysis purposes)
    # Values: private | agency | unknown
    seller_type_signal: Optional[str] = None
    # Confidence: high (explicit in portal) | medium (inferred from name/patterns) | low (default/guess)
    seller_signal_confidence: Optional[str] = None
    # Evidence explaining how the signal was determined
    seller_signal_evidence: Optional[str] = None
    # Cached hashes (populated from DB when description/images not loaded)
    _cached_description_hash: Optional[str] = field(default=None, repr=False)
    _cached_images_hash: Optional[str] = field(default=None, repr=False)

    def __post_init__(self):
        if self.captured_at is None:
            self.captured_at = datetime.now().isoformat()
        if isinstance(self.image_urls, str):
            self.image_urls = json.loads(self.image_urls)

    @property
    def description_hash(self) -> Optional[str]:
        """Hash of description for change detection."""
        if self._cached_description_hash:
            return self._cached_description_hash
        if not self.description:
            return None
        return hashlib.md5(self.description.encode()).hexdigest()[:16]

    @property
    def images_hash(self) -> Optional[str]:
        """Hash of image URLs for change detection."""
        if self._cached_images_hash:
            return self._cached_images_hash
        if not self.image_urls:
            return None
        return hashlib.md5(json.dumps(sorted(self.image_urls)).encode()).hexdigest()[:16]

    @property
    def normalized_address(self) -> Optional[str]:
        """Normalize address for duplicate matching."""
        if not self.address:
            return None
        addr = self.address.lower()
        # Remove common noise
        addr = re.sub(r'\b(calle|c/|cl\.|avda?\.?|avenida|plaza|pl\.|pza\.?|paseo|pso\.?)\b', '', addr)
        addr = re.sub(r'[,.\-/]', ' ', addr)
        addr = re.sub(r'\s+', ' ', addr)
        addr = re.sub(r'\b(bajo|entreplanta|entresuelo|principal|pral)\b', '', addr)
        return addr.strip()

    def derive_seller_signal(self) -> Tuple[str, str, str]:
        """
        Derive seller_type_signal from available data.
        Returns (signal, confidence, evidence).

        NOTE: This is a HEURISTIC signal, not a guaranteed classification.
        Some portals don't expose seller type explicitly.
        """
        # If already set, use existing
        if self.seller_type_signal:
            return (
                self.seller_type_signal,
                self.seller_signal_confidence or "medium",
                self.seller_signal_evidence or "explicit_value"
            )

        # Try to derive from advertiser_type
        if self.advertiser_type:
            adv_lower = self.advertiser_type.lower()

            # Private seller indicators
            private_keywords = ['particular', 'private', 'propietario', 'owner', 'privado']
            for kw in private_keywords:
                if kw in adv_lower:
                    return ("private", "high", f"advertiser_type contains '{kw}'")

            # Agency indicators
            agency_keywords = ['agencia', 'agency', 'inmobiliaria', 'profesional', 'professional',
                             'promotor', 'empresa', 'company', 'real estate']
            for kw in agency_keywords:
                if kw in adv_lower:
                    return ("agency", "high", f"advertiser_type contains '{kw}'")

        # Try to infer from advertiser_name patterns
        if self.advertiser_name:
            name_lower = self.advertiser_name.lower()

            # Agency name patterns (S.L., S.A., Inmobiliaria, etc.)
            agency_patterns = [
                r'\bs\.?l\.?\b', r'\bs\.?a\.?\b', r'\bs\.?l\.?u\.?\b',
                r'inmobiliaria', r'agencia', r'fincas', r'gestiones',
                r'properties', r'real estate', r'consulting'
            ]
            for pattern in agency_patterns:
                if re.search(pattern, name_lower):
                    return ("agency", "medium", f"advertiser_name matches pattern '{pattern}'")

        # Default: unknown
        return ("unknown", "low", "no_explicit_indicator")

    def to_dict(self) -> dict:
        d = asdict(self)
        # Remove internal cached fields
        d.pop('_cached_description_hash', None)
        d.pop('_cached_images_hash', None)
        # Add computed properties
        d['description_hash'] = self.description_hash
        d['images_hash'] = self.images_hash
        d['normalized_address'] = self.normalized_address
        # Add derived seller signal if not already set
        if not d.get('seller_type_signal'):
            signal, confidence, evidence = self.derive_seller_signal()
            d['seller_type_signal'] = signal
            d['seller_signal_confidence'] = confidence
            d['seller_signal_evidence'] = evidence
        return d

    @classmethod
    def from_dict(cls, d: dict) -> 'ListingSnapshot':
        # Filter only valid fields, excluding internal cached fields
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        internal_fields = {'_cached_description_hash', '_cached_images_hash'}
        filtered = {k: v for k, v in d.items() if k in valid_fields and k not in internal_fields}
        return cls(**filtered)


@dataclass
class ChangeEvent:
    """Detected change between snapshots."""
    event_type: str  # price_drop, price_increase, withdrawn, republished, description_changed, images_changed
    portal: str
    source_id: str
    source_url: str
    timestamp: str
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class FrictionSignals:
    """Market friction indicators for a listing."""
    portal: str
    source_id: str
    source_url: str
    days_on_market: int
    price_changes: int
    price_drops: int
    price_increases: int
    total_edits: int
    withdrawals: int
    republications: int
    current_price: Optional[float]
    original_price: Optional[float]
    price_reduction_pct: Optional[float]
    comparables_count: int = 0
    comparables_avg_price: Optional[float] = None
    comparables_price_position: Optional[str] = None  # below_avg, avg, above_avg

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ExportRecord:
    """
    Export record for a listing - RGPD/LOPDGDD compliant.
    Uses source_url as contact reference, no phone or PII fields.
    """
    portal: str
    source_id: str
    source_url: str  # RGPD: This is the contact reference
    first_seen: str
    last_seen: str
    days_on_market: int
    snapshots_count: int
    current_price: Optional[float]
    initial_price: Optional[float]
    price_delta_pct: Optional[float]
    price_drops_count: int
    price_increases_count: int
    description_changes: int
    image_hash_changes: int
    status: str  # active, withdrawn, republished
    friction_score: float  # 0-100 scale
    duplicates_count: int
    duplicate_portals: str  # comma-separated
    duplicate_urls: str  # comma-separated, RGPD reference
    action_recommendation: str
    # Seller type signal - heuristic, not guaranteed (see seller_signal_evidence)
    seller_type_signal: str = "unknown"  # private | agency | unknown
    seller_signal_confidence: str = "low"  # high | medium | low
    seller_signal_evidence: str = ""  # Explanation of how signal was determined

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def csv_headers() -> List[str]:
        """Return CSV column headers in order."""
        return [
            "portal", "source_id", "source_url", "first_seen", "last_seen",
            "days_on_market", "snapshots_count", "current_price", "initial_price",
            "price_delta_pct", "price_drops_count", "price_increases_count",
            "description_changes", "image_hash_changes", "status", "friction_score",
            "duplicates_count", "duplicate_portals", "duplicate_urls",
            "action_recommendation", "seller_type_signal", "seller_signal_confidence",
            "seller_signal_evidence"
        ]

    def to_csv_row(self) -> List[Any]:
        """Return values in CSV column order."""
        return [
            self.portal, self.source_id, self.source_url, self.first_seen,
            self.last_seen, self.days_on_market, self.snapshots_count,
            self.current_price, self.initial_price, self.price_delta_pct,
            self.price_drops_count, self.price_increases_count,
            self.description_changes, self.image_hash_changes, self.status,
            self.friction_score, self.duplicates_count, self.duplicate_portals,
            self.duplicate_urls, self.action_recommendation,
            self.seller_type_signal, self.seller_signal_confidence,
            self.seller_signal_evidence
        ]


class ListingTrackerDB:
    """SQLite-based listing history storage."""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        portal TEXT NOT NULL,
        source_id TEXT NOT NULL,
        source_url TEXT NOT NULL,
        title TEXT,
        price REAL,
        currency TEXT DEFAULT 'EUR',
        address TEXT,
        normalized_address TEXT,
        lat REAL,
        lng REAL,
        area_m2 REAL,
        bedrooms INTEGER,
        bathrooms INTEGER,
        property_type TEXT,
        operation_type TEXT,
        description_hash TEXT,
        images_hash TEXT,
        image_count INTEGER,
        advertiser_name TEXT,
        advertiser_type TEXT,
        seller_type_signal TEXT,
        seller_signal_confidence TEXT,
        seller_signal_evidence TEXT,
        captured_at TEXT NOT NULL,
        raw_json TEXT,
        UNIQUE(portal, source_id, captured_at)
    );

    CREATE INDEX IF NOT EXISTS idx_portal_source ON snapshots(portal, source_id);
    CREATE INDEX IF NOT EXISTS idx_captured_at ON snapshots(captured_at);
    CREATE INDEX IF NOT EXISTS idx_lat_lng ON snapshots(lat, lng);
    CREATE INDEX IF NOT EXISTS idx_normalized_address ON snapshots(normalized_address);

    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL,
        portal TEXT NOT NULL,
        source_id TEXT NOT NULL,
        source_url TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        details_json TEXT
    );

    CREATE INDEX IF NOT EXISTS idx_events_portal_source ON events(portal, source_id);
    CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
    """

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _init_schema(self):
        with self._connect() as conn:
            conn.executescript(self.SCHEMA)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def ingest_snapshot(self, snapshot: ListingSnapshot) -> Tuple[bool, List[ChangeEvent]]:
        """
        Ingest a new snapshot and detect changes.
        Returns (is_new, list_of_change_events).
        """
        events = []

        # Get previous snapshot
        prev = self.get_latest_snapshot(snapshot.portal, snapshot.source_id)

        with self._connect() as conn:
            # Check if exact snapshot already exists
            existing = conn.execute(
                """SELECT id FROM snapshots
                   WHERE portal = ? AND source_id = ? AND captured_at = ?""",
                (snapshot.portal, snapshot.source_id, snapshot.captured_at)
            ).fetchone()

            if existing:
                return False, []

            # Insert new snapshot
            # Derive seller signal if not explicitly set
            seller_signal, seller_confidence, seller_evidence = snapshot.derive_seller_signal()

            conn.execute(
                    """INSERT INTO snapshots (
                        portal, source_id, source_url, title, price, currency,
                        address, normalized_address, lat, lng, area_m2,
                        bedrooms, bathrooms, property_type, operation_type,
                        description_hash, images_hash, image_count,
                        advertiser_name, advertiser_type,
                        seller_type_signal, seller_signal_confidence, seller_signal_evidence,
                        captured_at, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        snapshot.portal, snapshot.source_id, snapshot.source_url,
                        snapshot.title, snapshot.price, snapshot.currency,
                        snapshot.address, snapshot.normalized_address,
                        snapshot.lat, snapshot.lng, snapshot.area_m2,
                        snapshot.bedrooms, snapshot.bathrooms,
                        snapshot.property_type, snapshot.operation_type,
                        snapshot.description_hash, snapshot.images_hash,
                        len(snapshot.image_urls) if snapshot.image_urls else 0,
                        snapshot.advertiser_name, snapshot.advertiser_type,
                        seller_signal, seller_confidence, seller_evidence,
                        snapshot.captured_at,
                        json.dumps(snapshot.raw_data) if snapshot.raw_data else None
                    )
                )

        # Detect changes if we have a previous snapshot
        if prev:
            events = self._detect_changes(prev, snapshot)
            # Store events
            self._store_events(events)

        return True, events

    def _detect_changes(self, prev: ListingSnapshot, curr: ListingSnapshot) -> List[ChangeEvent]:
        """Compare two snapshots and detect changes."""
        events = []
        now = curr.captured_at

        # Price changes
        if prev.price is not None and curr.price is not None:
            if curr.price < prev.price:
                pct = ((prev.price - curr.price) / prev.price) * 100
                events.append(ChangeEvent(
                    event_type="price_drop",
                    portal=curr.portal,
                    source_id=curr.source_id,
                    source_url=curr.source_url,
                    timestamp=now,
                    details={
                        "previous_price": prev.price,
                        "new_price": curr.price,
                        "reduction_pct": round(pct, 2),
                        "reduction_abs": prev.price - curr.price
                    }
                ))
            elif curr.price > prev.price:
                pct = ((curr.price - prev.price) / prev.price) * 100
                events.append(ChangeEvent(
                    event_type="price_increase",
                    portal=curr.portal,
                    source_id=curr.source_id,
                    source_url=curr.source_url,
                    timestamp=now,
                    details={
                        "previous_price": prev.price,
                        "new_price": curr.price,
                        "increase_pct": round(pct, 2),
                        "increase_abs": curr.price - prev.price
                    }
                ))

        # Description changes
        if prev.description_hash and curr.description_hash:
            if prev.description_hash != curr.description_hash:
                events.append(ChangeEvent(
                    event_type="description_changed",
                    portal=curr.portal,
                    source_id=curr.source_id,
                    source_url=curr.source_url,
                    timestamp=now,
                    details={
                        "previous_hash": prev.description_hash,
                        "new_hash": curr.description_hash
                    }
                ))

        # Image changes
        if prev.images_hash and curr.images_hash:
            if prev.images_hash != curr.images_hash:
                events.append(ChangeEvent(
                    event_type="images_changed",
                    portal=curr.portal,
                    source_id=curr.source_id,
                    source_url=curr.source_url,
                    timestamp=now,
                    details={
                        "previous_hash": prev.images_hash,
                        "new_hash": curr.images_hash,
                        "previous_count": len(prev.image_urls) if prev.image_urls else 0,
                        "new_count": len(curr.image_urls) if curr.image_urls else 0
                    }
                ))

        return events

    def _store_events(self, events: List[ChangeEvent]):
        """Store change events in database."""
        if not events:
            return

        with self._connect() as conn:
            for event in events:
                conn.execute(
                    """INSERT INTO events (event_type, portal, source_id, source_url, timestamp, details_json)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (event.event_type, event.portal, event.source_id, event.source_url,
                     event.timestamp, json.dumps(event.details))
                )

    def record_withdrawal(self, portal: str, source_id: str, source_url: str):
        """Record that a listing was withdrawn (no longer found)."""
        event = ChangeEvent(
            event_type="withdrawn",
            portal=portal,
            source_id=source_id,
            source_url=source_url,
            timestamp=datetime.utcnow().isoformat(),
            details={"reason": "not_found_in_search"}
        )
        self._store_events([event])

    def record_republication(self, portal: str, source_id: str, source_url: str):
        """Record that a listing was republished (found again after withdrawal)."""
        event = ChangeEvent(
            event_type="republished",
            portal=portal,
            source_id=source_id,
            source_url=source_url,
            timestamp=datetime.utcnow().isoformat(),
            details={}
        )
        self._store_events([event])

    def get_latest_snapshot(self, portal: str, source_id: str) -> Optional[ListingSnapshot]:
        """Get the most recent snapshot for a listing."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM snapshots
                   WHERE portal = ? AND source_id = ?
                   ORDER BY captured_at DESC LIMIT 1""",
                (portal, source_id)
            ).fetchone()

            if not row:
                return None

            return self._row_to_snapshot(row)

    def get_history(self, portal: str, source_id: str) -> List[ListingSnapshot]:
        """Get full snapshot history for a listing."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM snapshots
                   WHERE portal = ? AND source_id = ?
                   ORDER BY captured_at ASC""",
                (portal, source_id)
            ).fetchall()

            return [self._row_to_snapshot(row) for row in rows]

    def get_events(self, portal: str, source_id: str) -> List[ChangeEvent]:
        """Get all events for a listing."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM events
                   WHERE portal = ? AND source_id = ?
                   ORDER BY timestamp ASC""",
                (portal, source_id)
            ).fetchall()

            return [
                ChangeEvent(
                    event_type=row['event_type'],
                    portal=row['portal'],
                    source_id=row['source_id'],
                    source_url=row['source_url'],
                    timestamp=row['timestamp'],
                    details=json.loads(row['details_json']) if row['details_json'] else {}
                )
                for row in rows
            ]

    def _row_to_snapshot(self, row: sqlite3.Row) -> ListingSnapshot:
        """Convert database row to ListingSnapshot."""
        return ListingSnapshot(
            portal=row['portal'],
            source_id=row['source_id'],
            source_url=row['source_url'],
            title=row['title'],
            price=row['price'],
            currency=row['currency'] or 'EUR',
            address=row['address'],
            lat=row['lat'],
            lng=row['lng'],
            area_m2=row['area_m2'],
            bedrooms=row['bedrooms'],
            bathrooms=row['bathrooms'],
            property_type=row['property_type'],
            operation_type=row['operation_type'],
            advertiser_name=row['advertiser_name'],
            advertiser_type=row['advertiser_type'],
            seller_type_signal=row['seller_type_signal'] if 'seller_type_signal' in row.keys() else None,
            seller_signal_confidence=row['seller_signal_confidence'] if 'seller_signal_confidence' in row.keys() else None,
            seller_signal_evidence=row['seller_signal_evidence'] if 'seller_signal_evidence' in row.keys() else None,
            captured_at=row['captured_at'],
            image_urls=[],  # Not stored in DB row
            _cached_description_hash=row['description_hash'],
            _cached_images_hash=row['images_hash']
        )

    def find_duplicates_by_location(
        self,
        lat: float,
        lng: float,
        radius_meters: float = 100,
        area_m2: Optional[float] = None,
        bedrooms: Optional[int] = None,
        exclude_portal: Optional[str] = None,
        exclude_source_id: Optional[str] = None
    ) -> List[ListingSnapshot]:
        """
        Find potential duplicates within radius using Haversine distance.
        Optionally filter by area_m2 and bedrooms for stricter matching.
        """
        # Approximate bounding box for pre-filtering (1 degree ~ 111km)
        lat_delta = radius_meters / 111000
        lng_delta = radius_meters / (111000 * math.cos(math.radians(lat)))

        with self._connect() as conn:
            query = """
                SELECT DISTINCT portal, source_id, MAX(captured_at) as captured_at
                FROM snapshots
                WHERE lat BETWEEN ? AND ?
                  AND lng BETWEEN ? AND ?
                  AND lat IS NOT NULL AND lng IS NOT NULL
            """
            params = [lat - lat_delta, lat + lat_delta, lng - lng_delta, lng + lng_delta]

            if area_m2 is not None:
                # Allow 10% tolerance
                query += " AND area_m2 BETWEEN ? AND ?"
                params.extend([area_m2 * 0.9, area_m2 * 1.1])

            if bedrooms is not None:
                query += " AND bedrooms = ?"
                params.append(bedrooms)

            query += " GROUP BY portal, source_id"

            rows = conn.execute(query, params).fetchall()

        # Precise Haversine filtering
        candidates = []
        for row in rows:
            if exclude_portal and exclude_source_id:
                if row['portal'] == exclude_portal and row['source_id'] == exclude_source_id:
                    continue

            snapshot = self.get_latest_snapshot(row['portal'], row['source_id'])
            if snapshot and snapshot.lat and snapshot.lng:
                dist = self._haversine(lat, lng, snapshot.lat, snapshot.lng)
                if dist <= radius_meters:
                    candidates.append(snapshot)

        return candidates

    def find_duplicates_by_address(
        self,
        normalized_address: str,
        exclude_portal: Optional[str] = None,
        exclude_source_id: Optional[str] = None
    ) -> List[ListingSnapshot]:
        """Find potential duplicates by normalized address."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT DISTINCT portal, source_id
                   FROM snapshots
                   WHERE normalized_address = ?""",
                (normalized_address,)
            ).fetchall()

        candidates = []
        for row in rows:
            if exclude_portal and exclude_source_id:
                if row['portal'] == exclude_portal and row['source_id'] == exclude_source_id:
                    continue
            snapshot = self.get_latest_snapshot(row['portal'], row['source_id'])
            if snapshot:
                candidates.append(snapshot)

        return candidates

    def get_comparables(
        self,
        lat: float,
        lng: float,
        radius_meters: float = 500,
        property_type: Optional[str] = None,
        operation_type: Optional[str] = None,
        bedrooms: Optional[int] = None,
        limit: int = 20
    ) -> List[ListingSnapshot]:
        """Get comparable listings nearby for market analysis."""
        # Bounding box
        lat_delta = radius_meters / 111000
        lng_delta = radius_meters / (111000 * math.cos(math.radians(lat)))

        with self._connect() as conn:
            query = """
                SELECT portal, source_id, MAX(captured_at) as captured_at
                FROM snapshots
                WHERE lat BETWEEN ? AND ?
                  AND lng BETWEEN ? AND ?
                  AND lat IS NOT NULL AND lng IS NOT NULL
                  AND price IS NOT NULL
            """
            params = [lat - lat_delta, lat + lat_delta, lng - lng_delta, lng + lng_delta]

            if property_type:
                query += " AND property_type = ?"
                params.append(property_type)

            if operation_type:
                query += " AND operation_type = ?"
                params.append(operation_type)

            if bedrooms is not None:
                # Allow +/- 1 bedroom
                query += " AND bedrooms BETWEEN ? AND ?"
                params.extend([bedrooms - 1, bedrooms + 1])

            query += " GROUP BY portal, source_id LIMIT ?"
            params.append(limit)

            rows = conn.execute(query, params).fetchall()

        comparables = []
        for row in rows:
            snapshot = self.get_latest_snapshot(row['portal'], row['source_id'])
            if snapshot:
                comparables.append(snapshot)

        return comparables

    def calculate_friction_signals(self, portal: str, source_id: str) -> Optional[FrictionSignals]:
        """Calculate market friction indicators for a listing."""
        history = self.get_history(portal, source_id)
        events = self.get_events(portal, source_id)

        if not history:
            return None

        first = history[0]
        latest = history[-1]

        # Days on market
        first_date = datetime.fromisoformat(first.captured_at.replace('Z', '+00:00'))
        last_date = datetime.fromisoformat(latest.captured_at.replace('Z', '+00:00'))
        days_on_market = (last_date - first_date).days

        # Count events by type
        price_drops = sum(1 for e in events if e.event_type == 'price_drop')
        price_increases = sum(1 for e in events if e.event_type == 'price_increase')
        withdrawals = sum(1 for e in events if e.event_type == 'withdrawn')
        republications = sum(1 for e in events if e.event_type == 'republished')
        total_edits = len(events)

        # Price reduction
        original_price = first.price
        current_price = latest.price
        price_reduction_pct = None
        if original_price and current_price and original_price > 0:
            price_reduction_pct = round(
                ((original_price - current_price) / original_price) * 100, 2
            )

        # Get comparables if we have coordinates
        comparables_count = 0
        comparables_avg_price = None
        comparables_price_position = None

        if latest.lat and latest.lng and latest.price:
            comparables = self.get_comparables(
                latest.lat, latest.lng,
                radius_meters=500,
                property_type=latest.property_type,
                operation_type=latest.operation_type,
                bedrooms=latest.bedrooms
            )
            # Exclude self
            comparables = [c for c in comparables
                          if not (c.portal == portal and c.source_id == source_id)]

            if comparables:
                prices = [c.price for c in comparables if c.price]
                if prices:
                    comparables_count = len(prices)
                    comparables_avg_price = sum(prices) / len(prices)

                    if latest.price < comparables_avg_price * 0.9:
                        comparables_price_position = "below_avg"
                    elif latest.price > comparables_avg_price * 1.1:
                        comparables_price_position = "above_avg"
                    else:
                        comparables_price_position = "avg"

        return FrictionSignals(
            portal=portal,
            source_id=source_id,
            source_url=latest.source_url,
            days_on_market=days_on_market,
            price_changes=price_drops + price_increases,
            price_drops=price_drops,
            price_increases=price_increases,
            total_edits=total_edits,
            withdrawals=withdrawals,
            republications=republications,
            current_price=current_price,
            original_price=original_price,
            price_reduction_pct=price_reduction_pct,
            comparables_count=comparables_count,
            comparables_avg_price=round(comparables_avg_price, 2) if comparables_avg_price else None,
            comparables_price_position=comparables_price_position
        )

    @staticmethod
    def _haversine(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
        """Calculate distance in meters between two points."""
        R = 6371000  # Earth radius in meters
        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        delta_phi = math.radians(lat2 - lat1)
        delta_lambda = math.radians(lng2 - lng1)

        a = math.sin(delta_phi / 2) ** 2 + \
            math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

        return R * c

    def list_all_listings(self, portal: Optional[str] = None) -> List[Tuple[str, str]]:
        """
        List all unique (portal, source_id) pairs in the database.
        Optionally filter by portal.
        """
        with self._connect() as conn:
            if portal:
                rows = conn.execute(
                    """SELECT DISTINCT portal, source_id FROM snapshots
                       WHERE portal = ?
                       ORDER BY portal, source_id""",
                    (portal,)
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT DISTINCT portal, source_id FROM snapshots
                       ORDER BY portal, source_id"""
                ).fetchall()

            return [(row['portal'], row['source_id']) for row in rows]

    def generate_export_record(
        self,
        portal: str,
        source_id: str,
        include_duplicates: bool = True
    ) -> Optional[ExportRecord]:
        """
        Generate an export record for a listing.
        RGPD/LOPDGDD compliant: uses source_url as reference, no phone/PII.
        """
        history = self.get_history(portal, source_id)
        events = self.get_events(portal, source_id)

        if not history:
            return None

        first = history[0]
        latest = history[-1]

        # Time calculations
        first_seen = first.captured_at
        last_seen = latest.captured_at
        first_date = datetime.fromisoformat(first_seen.replace('Z', '+00:00'))
        last_date = datetime.fromisoformat(last_seen.replace('Z', '+00:00'))
        days_on_market = (last_date - first_date).days

        # Event counts by type
        price_drops = sum(1 for e in events if e.event_type == 'price_drop')
        price_increases = sum(1 for e in events if e.event_type == 'price_increase')
        description_changes = sum(1 for e in events if e.event_type == 'description_changed')
        image_changes = sum(1 for e in events if e.event_type == 'images_changed')
        withdrawals = sum(1 for e in events if e.event_type == 'withdrawn')
        republications = sum(1 for e in events if e.event_type == 'republished')

        # Price delta
        initial_price = first.price
        current_price = latest.price
        price_delta_pct = None
        if initial_price and current_price and initial_price > 0:
            price_delta_pct = round(
                ((current_price - initial_price) / initial_price) * 100, 2
            )

        # Status determination
        if withdrawals > republications:
            status = "withdrawn"
        elif republications > 0:
            status = "republished"
        else:
            status = "active"

        # Friction score (0-100 scale)
        # Higher score = more friction/harder to sell
        friction_score = self._calculate_friction_score(
            days_on_market=days_on_market,
            price_drops=price_drops,
            price_increases=price_increases,
            description_changes=description_changes,
            image_changes=image_changes,
            withdrawals=withdrawals,
            republications=republications,
            price_delta_pct=price_delta_pct
        )

        # Duplicates
        duplicates_count = 0
        duplicate_portals = ""
        duplicate_urls = ""

        if include_duplicates and latest.lat and latest.lng:
            dups = self.find_duplicates_by_location(
                lat=latest.lat,
                lng=latest.lng,
                radius_meters=100,
                area_m2=latest.area_m2,
                bedrooms=latest.bedrooms,
                exclude_portal=portal,
                exclude_source_id=source_id
            )
            if dups:
                duplicates_count = len(dups)
                duplicate_portals = ",".join(sorted(set(d.portal for d in dups)))
                duplicate_urls = ",".join(d.source_url for d in dups[:5])  # Limit URLs

        # Action recommendation
        action = self._generate_action_recommendation(
            friction_score=friction_score,
            days_on_market=days_on_market,
            price_drops=price_drops,
            status=status,
            duplicates_count=duplicates_count,
            price_delta_pct=price_delta_pct
        )

        # Get seller signal from latest snapshot (derive if not already set)
        seller_signal, seller_confidence, seller_evidence = latest.derive_seller_signal()

        return ExportRecord(
            portal=portal,
            source_id=source_id,
            source_url=latest.source_url,
            first_seen=first_seen,
            last_seen=last_seen,
            days_on_market=days_on_market,
            snapshots_count=len(history),
            current_price=current_price,
            initial_price=initial_price,
            price_delta_pct=price_delta_pct,
            price_drops_count=price_drops,
            price_increases_count=price_increases,
            description_changes=description_changes,
            image_hash_changes=image_changes,
            status=status,
            friction_score=friction_score,
            duplicates_count=duplicates_count,
            duplicate_portals=duplicate_portals,
            duplicate_urls=duplicate_urls,
            action_recommendation=action,
            seller_type_signal=seller_signal,
            seller_signal_confidence=seller_confidence,
            seller_signal_evidence=seller_evidence
        )

    @staticmethod
    def _calculate_friction_score(
        days_on_market: int,
        price_drops: int,
        price_increases: int,
        description_changes: int,
        image_changes: int,
        withdrawals: int,
        republications: int,
        price_delta_pct: Optional[float]
    ) -> float:
        """
        Calculate friction score 0-100.
        Higher = more friction/difficulty selling.
        """
        score = 0.0

        # Days on market (max 30 points)
        if days_on_market > 180:
            score += 30
        elif days_on_market > 90:
            score += 20
        elif days_on_market > 30:
            score += 10
        elif days_on_market > 14:
            score += 5

        # Price drops (max 25 points)
        score += min(price_drops * 8, 25)

        # Price increases suggest initial underpricing (5 points each, max 10)
        score += min(price_increases * 5, 10)

        # Description changes suggest desperation (max 15 points)
        score += min(description_changes * 5, 15)

        # Image changes (max 10 points)
        score += min(image_changes * 3, 10)

        # Withdrawals and republications (max 10 points)
        score += min((withdrawals + republications) * 5, 10)

        # Large price reduction (additional points)
        if price_delta_pct is not None and price_delta_pct < -15:
            score += 10
        elif price_delta_pct is not None and price_delta_pct < -10:
            score += 5

        return min(round(score, 1), 100.0)

    @staticmethod
    def _generate_action_recommendation(
        friction_score: float,
        days_on_market: int,
        price_drops: int,
        status: str,
        duplicates_count: int,
        price_delta_pct: Optional[float]
    ) -> str:
        """Generate actionable recommendation based on signals."""
        if status == "withdrawn":
            return "monitor_for_republication"

        if friction_score >= 70:
            return "high_motivation_seller"

        if friction_score >= 50:
            if price_drops >= 2:
                return "negotiate_aggressively"
            return "price_reduction_likely"

        if duplicates_count > 0:
            return "compare_with_duplicates"

        if days_on_market > 90 and price_drops == 0:
            return "initial_offer_below_asking"

        if days_on_market < 7:
            return "new_listing_watch"

        if price_delta_pct is not None and price_delta_pct < -10:
            return "significant_reduction_opportunity"

        return "standard_monitoring"

    def export_all(
        self,
        portal: Optional[str] = None,
        min_friction: Optional[float] = None,
        include_duplicates: bool = True
    ) -> List[ExportRecord]:
        """
        Export all listings matching criteria.
        RGPD/LOPDGDD compliant output.
        """
        listings = self.list_all_listings(portal=portal)
        records = []

        for p, sid in listings:
            record = self.generate_export_record(
                portal=p,
                source_id=sid,
                include_duplicates=include_duplicates
            )
            if record:
                if min_friction is None or record.friction_score >= min_friction:
                    records.append(record)

        return records


def run_tests():
    """Run tests with synthetic data."""
    import tempfile

    print("Running listing_tracker.py tests with synthetic data...\n")

    # Use temporary database
    with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as f:
        test_db_path = f.name

    try:
        db = ListingTrackerDB(test_db_path)
        tests_passed = 0
        tests_failed = 0

        # Test 1: Basic ingest
        print("Test 1: Basic snapshot ingest")
        snapshot1 = ListingSnapshot(
            portal="idealista",
            source_id="12345",
            source_url="https://www.idealista.com/inmueble/12345/",
            title="Piso en venta en Centro",
            price=250000,
            address="Calle Mayor 10, Madrid",
            lat=40.4168,
            lng=-3.7038,
            area_m2=85,
            bedrooms=3,
            bathrooms=2,
            property_type="apartment",
            operation_type="sale",
            description="Amplio piso reformado en zona centro.",
            image_urls=["https://example.com/img1.jpg", "https://example.com/img2.jpg"],
            captured_at="2026-12-01T10:00:00"
        )
        is_new, events = db.ingest_snapshot(snapshot1)
        if is_new and len(events) == 0:
            print("  PASS: First snapshot ingested")
            tests_passed += 1
        else:
            print(f"  FAIL: Expected new snapshot with no events, got is_new={is_new}, events={len(events)}")
            tests_failed += 1

        # Test 2: Price drop detection
        print("Test 2: Price drop detection")
        snapshot2 = ListingSnapshot(
            portal="idealista",
            source_id="12345",
            source_url="https://www.idealista.com/inmueble/12345/",
            title="Piso en venta en Centro",
            price=240000,  # Price dropped
            address="Calle Mayor 10, Madrid",
            lat=40.4168,
            lng=-3.7038,
            area_m2=85,
            bedrooms=3,
            bathrooms=2,
            property_type="apartment",
            operation_type="sale",
            description="Amplio piso reformado en zona centro.",
            image_urls=["https://example.com/img1.jpg", "https://example.com/img2.jpg"],
            captured_at="2026-12-05T10:00:00"
        )
        is_new, events = db.ingest_snapshot(snapshot2)
        price_drop_events = [e for e in events if e.event_type == "price_drop"]
        if is_new and len(price_drop_events) == 1:
            evt = price_drop_events[0]
            if evt.details.get("reduction_pct") == 4.0:
                print(f"  PASS: Price drop detected (-{evt.details['reduction_pct']}%)")
                tests_passed += 1
            else:
                print(f"  FAIL: Wrong reduction percentage: {evt.details}")
                tests_failed += 1
        else:
            print(f"  FAIL: Expected price_drop event, got {[e.event_type for e in events]}")
            tests_failed += 1

        # Test 3: Description change detection
        print("Test 3: Description change detection")
        snapshot3 = ListingSnapshot(
            portal="idealista",
            source_id="12345",
            source_url="https://www.idealista.com/inmueble/12345/",
            title="Piso en venta en Centro",
            price=240000,
            address="Calle Mayor 10, Madrid",
            lat=40.4168,
            lng=-3.7038,
            area_m2=85,
            bedrooms=3,
            bathrooms=2,
            property_type="apartment",
            operation_type="sale",
            description="REBAJADO! Amplio piso reformado en zona centro. Oportunidad unica.",  # Changed
            image_urls=["https://example.com/img1.jpg", "https://example.com/img2.jpg"],
            captured_at="2026-12-10T10:00:00"
        )
        is_new, events = db.ingest_snapshot(snapshot3)
        desc_events = [e for e in events if e.event_type == "description_changed"]
        if is_new and len(desc_events) == 1:
            print("  PASS: Description change detected")
            tests_passed += 1
        else:
            print(f"  FAIL: Expected description_changed event, got {[e.event_type for e in events]}")
            tests_failed += 1

        # Test 4: History retrieval
        print("Test 4: History retrieval")
        history = db.get_history("idealista", "12345")
        if len(history) == 3:
            print(f"  PASS: Retrieved {len(history)} snapshots")
            tests_passed += 1
        else:
            print(f"  FAIL: Expected 3 snapshots, got {len(history)}")
            tests_failed += 1

        # Test 5: Duplicate detection by location
        print("Test 5: Duplicate detection by location")
        # Add similar listing nearby
        similar = ListingSnapshot(
            portal="fotocasa",
            source_id="FC-999",
            source_url="https://www.fotocasa.es/inmueble/999",
            title="Piso Centro Madrid",
            price=255000,
            address="C/ Mayor 12, Madrid",
            lat=40.4169,  # Very close
            lng=-3.7037,
            area_m2=85,
            bedrooms=3,
            bathrooms=2,
            property_type="apartment",
            operation_type="sale",
            captured_at="2026-12-10T12:00:00"
        )
        db.ingest_snapshot(similar)

        duplicates = db.find_duplicates_by_location(
            lat=40.4168, lng=-3.7038, radius_meters=50,
            area_m2=85, bedrooms=3,
            exclude_portal="idealista", exclude_source_id="12345"
        )
        if len(duplicates) == 1 and duplicates[0].portal == "fotocasa":
            print(f"  PASS: Found {len(duplicates)} duplicate(s) from {duplicates[0].portal}")
            tests_passed += 1
        else:
            print(f"  FAIL: Expected 1 duplicate from fotocasa, got {len(duplicates)}")
            tests_failed += 1

        # Test 6: Address normalization
        print("Test 6: Address normalization")
        s = ListingSnapshot(
            portal="test", source_id="1",
            source_url="http://test/1",
            address="Calle Gran Via, 25-3o A"
        )
        normalized = s.normalized_address
        if "gran via" in normalized and "25" in normalized:
            print(f"  PASS: Address normalized to '{normalized}'")
            tests_passed += 1
        else:
            print(f"  FAIL: Unexpected normalization: '{normalized}'")
            tests_failed += 1

        # Test 7: Friction signals
        print("Test 7: Friction signals calculation")
        signals = db.calculate_friction_signals("idealista", "12345")
        if signals:
            if signals.days_on_market == 9 and signals.price_drops == 1:
                print(f"  PASS: days_on_market={signals.days_on_market}, price_drops={signals.price_drops}")
                tests_passed += 1
            else:
                print(f"  FAIL: Unexpected signals: {signals}")
                tests_failed += 1
        else:
            print("  FAIL: No signals returned")
            tests_failed += 1

        # Test 8: RGPD compliance - no phone in schema
        print("Test 8: RGPD compliance (no phone field)")
        snapshot_dict = snapshot1.to_dict()
        if "phone" not in snapshot_dict:
            print("  PASS: No phone field in ListingSnapshot")
            tests_passed += 1
        else:
            print(f"  FAIL: Phone field found in snapshot")
            tests_failed += 1

        # Test 9: Export record generation
        print("Test 9: Export record generation")
        export_record = db.generate_export_record("idealista", "12345")
        if export_record:
            if (export_record.days_on_market == 9 and
                export_record.price_drops_count == 1 and
                export_record.description_changes == 1 and
                export_record.source_url == "https://www.idealista.com/inmueble/12345/"):
                print(f"  PASS: Export record generated correctly")
                tests_passed += 1
            else:
                print(f"  FAIL: Unexpected export values: {export_record}")
                tests_failed += 1
        else:
            print("  FAIL: No export record generated")
            tests_failed += 1

        # Test 10: Export to JSON format
        print("Test 10: Export to JSON format")
        records = db.export_all()
        if len(records) == 2:  # idealista and fotocasa
            json_output = json.dumps([r.to_dict() for r in records], indent=2)
            parsed = json.loads(json_output)
            if len(parsed) == 2 and all("source_url" in r for r in parsed):
                print(f"  PASS: JSON export with {len(parsed)} records")
                tests_passed += 1
            else:
                print(f"  FAIL: Invalid JSON structure")
                tests_failed += 1
        else:
            print(f"  FAIL: Expected 2 records, got {len(records)}")
            tests_failed += 1

        # Test 11: Export to CSV format
        print("Test 11: Export to CSV format")
        csv_buffer = io.StringIO()
        writer = csv.writer(csv_buffer)
        writer.writerow(ExportRecord.csv_headers())
        for record in records:
            writer.writerow(record.to_csv_row())
        csv_content = csv_buffer.getvalue()
        lines = csv_content.strip().split('\n')
        if len(lines) == 3:  # header + 2 data rows
            header_cols = lines[0].split(',')
            if "source_url" in header_cols and "phone" not in header_cols:
                print(f"  PASS: CSV export with {len(lines)-1} data rows, RGPD compliant")
                tests_passed += 1
            else:
                print(f"  FAIL: CSV headers not RGPD compliant")
                tests_failed += 1
        else:
            print(f"  FAIL: Expected 3 CSV lines, got {len(lines)}")
            tests_failed += 1

        # Test 12: Export with min_friction filter
        print("Test 12: Export with min_friction filter")
        # The idealista listing should have friction > 0 due to price drop and desc change
        high_friction = db.export_all(min_friction=5.0)
        low_friction = db.export_all(min_friction=50.0)
        if len(high_friction) >= 1 and len(low_friction) == 0:
            print(f"  PASS: Friction filter works ({len(high_friction)} >= 5.0, {len(low_friction)} >= 50.0)")
            tests_passed += 1
        else:
            print(f"  FAIL: Friction filter not working correctly")
            tests_failed += 1

        # Test 13: Export RGPD compliance - no phone in export
        print("Test 13: Export RGPD compliance (no phone in export)")
        export_dict = export_record.to_dict()
        if "phone" not in export_dict and "source_url" in export_dict:
            print("  PASS: ExportRecord is RGPD compliant")
            tests_passed += 1
        else:
            print(f"  FAIL: ExportRecord not RGPD compliant")
            tests_failed += 1

        # Test 14: Seller signal derivation
        print("Test 14: Seller signal derivation")
        test_cases = [
            # (advertiser_type, advertiser_name, expected_signal, expected_confidence)
            ("agencia", "Fincas Madrid", "agency", "high"),
            ("particular", "Juan", "private", "high"),
            (None, "Inmobiliaria Martinez S.L.", "agency", "medium"),
            ("propietario", "Maria", "private", "high"),
            (None, None, "unknown", "low"),
        ]
        seller_tests_passed = 0
        for adv_type, adv_name, exp_signal, exp_conf in test_cases:
            test_snap = ListingSnapshot(
                portal="test",
                source_id="seller_test",
                source_url="https://example.com/test",
                title="Test",
                price=100000,
                currency="EUR",
                address="Test Address",
                advertiser_type=adv_type,
                advertiser_name=adv_name,
                captured_at=datetime.now(timezone.utc).isoformat()
            )
            signal, confidence, _ = test_snap.derive_seller_signal()
            if signal == exp_signal and confidence == exp_conf:
                seller_tests_passed += 1
            else:
                print(f"    FAIL: type={adv_type}, name={adv_name} -> got ({signal}, {confidence}), expected ({exp_signal}, {exp_conf})")
        if seller_tests_passed == len(test_cases):
            print(f"  PASS: All {len(test_cases)} seller signal derivations correct")
            tests_passed += 1
        else:
            print(f"  FAIL: {len(test_cases) - seller_tests_passed}/{len(test_cases)} seller signal tests failed")
            tests_failed += 1

        # Summary
        print(f"\n{'='*50}")
        print(f"Tests passed: {tests_passed}")
        print(f"Tests failed: {tests_failed}")
        print(f"{'='*50}")

        return tests_failed == 0

    finally:
        # Cleanup
        Path(test_db_path).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(
        description="Listing lifecycle tracker and duplicate detector",
        epilog="RGPD/LOPDGDD: No phone extraction. Ad link (source_url) is the contact reference."
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Ingest command
    ingest_parser = subparsers.add_parser("ingest", help="Ingest a listing snapshot")
    ingest_parser.add_argument("--portal", required=True, help="Portal ID (idealista, fotocasa, etc.)")
    ingest_parser.add_argument("--data", help="JSON data for snapshot")
    ingest_parser.add_argument("--file", help="JSON file with snapshot data")
    ingest_parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Database path")

    # History command
    history_parser = subparsers.add_parser("history", help="Get listing history")
    history_parser.add_argument("--portal", required=True, help="Portal ID")
    history_parser.add_argument("--source-id", required=True, help="Source listing ID")
    history_parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Database path")

    # Duplicates command
    dup_parser = subparsers.add_parser("duplicates", help="Find duplicate listings")
    dup_parser.add_argument("--portal", help="Portal ID (for excluding self)")
    dup_parser.add_argument("--source-id", help="Source ID (for excluding self)")
    dup_parser.add_argument("--lat", type=float, help="Latitude for location search")
    dup_parser.add_argument("--lng", type=float, help="Longitude for location search")
    dup_parser.add_argument("--radius", type=float, default=100, help="Search radius in meters")
    dup_parser.add_argument("--area", type=float, help="Area in m2 for filtering")
    dup_parser.add_argument("--bedrooms", type=int, help="Bedrooms for filtering")
    dup_parser.add_argument("--address", help="Normalized address for search")
    dup_parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Database path")

    # Signals command
    signals_parser = subparsers.add_parser("signals", help="Get market friction signals")
    signals_parser.add_argument("--portal", required=True, help="Portal ID")
    signals_parser.add_argument("--source-id", required=True, help="Source listing ID")
    signals_parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Database path")

    # Export command
    export_parser = subparsers.add_parser(
        "export",
        help="Export listings to CSV or JSON (RGPD/LOPDGDD compliant)"
    )
    export_parser.add_argument("--db", default=DEFAULT_DB_PATH, help="Database path")
    export_parser.add_argument(
        "--format", "-f",
        choices=["csv", "json"],
        default="json",
        help="Output format (default: json)"
    )
    export_parser.add_argument(
        "--output", "-o",
        help="Output file path (default: stdout)"
    )
    export_parser.add_argument(
        "--portal",
        help="Filter by portal ID"
    )
    export_parser.add_argument(
        "--min-friction",
        type=float,
        help="Minimum friction score (0-100) to include"
    )
    export_parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output"
    )

    # Test command
    test_parser = subparsers.add_parser("test", help="Run tests with synthetic data")

    # Common options
    parser.add_argument("--pretty", "-p", action="store_true", help="Pretty-print JSON")

    args = parser.parse_args()

    indent = 2 if args.pretty else None

    if args.command == "test":
        success = run_tests()
        sys.exit(0 if success else 1)

    elif args.command == "ingest":
        db = ListingTrackerDB(args.db)

        if args.file:
            data = json.loads(Path(args.file).read_text())
        elif args.data:
            data = json.loads(args.data)
        else:
            print("Error: --data or --file required", file=sys.stderr)
            sys.exit(1)

        data["portal"] = args.portal
        snapshot = ListingSnapshot.from_dict(data)
        is_new, events = db.ingest_snapshot(snapshot)

        result = {
            "ingested": is_new,
            "portal": args.portal,
            "source_id": snapshot.source_id,
            "source_url": snapshot.source_url,
            "events": [e.to_dict() for e in events]
        }
        print(json.dumps(result, indent=indent, ensure_ascii=False))

    elif args.command == "history":
        db = ListingTrackerDB(args.db)
        history = db.get_history(args.portal, args.source_id)
        events = db.get_events(args.portal, args.source_id)

        result = {
            "portal": args.portal,
            "source_id": args.source_id,
            "snapshot_count": len(history),
            "snapshots": [s.to_dict() for s in history],
            "events": [e.to_dict() for e in events]
        }
        print(json.dumps(result, indent=indent, ensure_ascii=False))

    elif args.command == "duplicates":
        db = ListingTrackerDB(args.db)

        if args.address:
            duplicates = db.find_duplicates_by_address(
                args.address,
                exclude_portal=args.portal,
                exclude_source_id=args.source_id
            )
        elif args.lat is not None and args.lng is not None:
            duplicates = db.find_duplicates_by_location(
                args.lat, args.lng, args.radius,
                area_m2=args.area,
                bedrooms=args.bedrooms,
                exclude_portal=args.portal,
                exclude_source_id=args.source_id
            )
        else:
            print("Error: --lat/--lng or --address required", file=sys.stderr)
            sys.exit(1)

        result = {
            "query": {
                "lat": args.lat,
                "lng": args.lng,
                "radius": args.radius,
                "address": args.address
            },
            "duplicate_count": len(duplicates),
            "duplicates": [
                {
                    "portal": d.portal,
                    "source_id": d.source_id,
                    "source_url": d.source_url,
                    "title": d.title,
                    "price": d.price,
                    "area_m2": d.area_m2,
                    "bedrooms": d.bedrooms,
                    "lat": d.lat,
                    "lng": d.lng
                }
                for d in duplicates
            ]
        }
        print(json.dumps(result, indent=indent, ensure_ascii=False))

    elif args.command == "signals":
        db = ListingTrackerDB(args.db)
        signals = db.calculate_friction_signals(args.portal, args.source_id)

        if signals:
            print(json.dumps(signals.to_dict(), indent=indent, ensure_ascii=False))
        else:
            print(json.dumps({"error": "No data found for listing"}, indent=indent))
            sys.exit(1)

    elif args.command == "export":
        db = ListingTrackerDB(args.db)
        records = db.export_all(
            portal=args.portal,
            min_friction=args.min_friction
        )

        if not records:
            print(json.dumps({"error": "No listings found matching criteria"}), file=sys.stderr)
            sys.exit(1)

        # Prepare output
        if args.format == "json":
            export_indent = 2 if args.pretty else None
            output = json.dumps(
                [r.to_dict() for r in records],
                indent=export_indent,
                ensure_ascii=False
            )
        else:  # csv
            csv_buffer = io.StringIO()
            writer = csv.writer(csv_buffer)
            writer.writerow(ExportRecord.csv_headers())
            for record in records:
                writer.writerow(record.to_csv_row())
            output = csv_buffer.getvalue()

        # Write to file or stdout
        if args.output:
            Path(args.output).write_text(output, encoding="utf-8")
            print(json.dumps({
                "exported": len(records),
                "format": args.format,
                "output": args.output,
                "note": "RGPD/LOPDGDD compliant: source_url as contact reference"
            }))
        else:
            print(output)


if __name__ == "__main__":
    main()
