#!/usr/bin/env python3
"""
Tests for inmo_suite modules (inmo_search, inmo_export, inmo_position, inmo_ai, inmo_portfolio).

Run: python -m unittest tests.test_inmo_suite -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

# Add parent directory for imports
TESTS_DIR = Path(__file__).parent
GRANJA_DIR = TESTS_DIR.parent
sys.path.insert(0, str(GRANJA_DIR))


class TestInmoSearch(unittest.TestCase):
    """Tests for inmo_search module."""

    def test_import(self):
        """Module should import without errors."""
        from inmo_search import SearchCriteria, SearchResult, build_search_url
        self.assertTrue(True)

    def test_search_criteria_dataclass(self):
        """SearchCriteria should have expected fields."""
        from inmo_search import SearchCriteria

        criteria = SearchCriteria(
            zone="Madrid Centro",
            portal="idealista",
            seller_type="private",
            max_results=50
        )

        self.assertEqual(criteria.zone, "Madrid Centro")
        self.assertEqual(criteria.portal, "idealista")
        self.assertEqual(criteria.seller_type, "private")
        self.assertEqual(criteria.max_results, 50)

    def test_search_result_dataclass(self):
        """SearchResult should have expected fields."""
        from inmo_search import SearchResult

        result = SearchResult(
            portal="idealista",
            source_id="12345",
            source_url="https://idealista.com/inmueble/12345/",
            title="Piso en Centro",
            price=250000,
            seller_type="private"
        )

        self.assertEqual(result.portal, "idealista")
        self.assertEqual(result.source_id, "12345")
        self.assertEqual(result.price, 250000)
        self.assertEqual(result.seller_type, "private")

    def test_build_search_url_basic(self):
        """build_search_url should construct valid URL."""
        from inmo_search import SearchCriteria, build_search_url

        config = {
            "search": {
                "base_url": "https://www.idealista.com",
                "url_pattern": "{base}/{operation}-viviendas/{zone}/",
                "operation_map": {"sale": "venta"},
                "default_property_type": "viviendas"
            }
        }

        criteria = SearchCriteria(zone="Madrid", portal="idealista", operation="sale")
        url = build_search_url(criteria, config)

        self.assertIn("idealista.com", url)
        self.assertIn("venta", url)
        self.assertIn("madrid", url.lower())


class TestInmoExport(unittest.TestCase):
    """Tests for inmo_export module."""

    def test_import(self):
        """Module should import without errors."""
        from inmo_export import EXCEL_COLUMNS, load_from_json
        self.assertTrue(True)

    def test_excel_columns_config(self):
        """EXCEL_COLUMNS should have required fields."""
        from inmo_export import EXCEL_COLUMNS

        keys = [col["key"] for col in EXCEL_COLUMNS]
        self.assertIn("source_url", keys)
        self.assertIn("title", keys)
        self.assertIn("price", keys)
        self.assertIn("seller_type", keys)
        # RGPD: no phone column
        self.assertNotIn("phone", keys)

    def test_load_from_json_list(self):
        """load_from_json should handle list format."""
        from inmo_export import load_from_json

        fd, temp_path = tempfile.mkstemp(suffix='.json')
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump([{"title": "Test", "price": 100000}], f)

            listings = load_from_json(temp_path)
            self.assertEqual(len(listings), 1)
            self.assertEqual(listings[0]["title"], "Test")
        finally:
            os.unlink(temp_path)

    def test_load_from_json_with_results_key(self):
        """load_from_json should handle {results: [...]} format."""
        from inmo_export import load_from_json

        fd, temp_path = tempfile.mkstemp(suffix='.json')
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump({"results": [{"title": "Test"}]}, f)

            listings = load_from_json(temp_path)
            self.assertEqual(len(listings), 1)
        finally:
            os.unlink(temp_path)


class TestInmoPosition(unittest.TestCase):
    """Tests for inmo_position module."""

    def test_import(self):
        """Module should import without errors."""
        from inmo_position import PositionResult, extract_listing_criteria
        self.assertTrue(True)

    def test_position_result_properties(self):
        """PositionResult should compute properties correctly."""
        from inmo_position import PositionResult

        result = PositionResult(
            source_url="https://idealista.com/inmueble/123/",
            source_id="123",
            portal="idealista",
            zone="Madrid",
            position=1,
            total_results=50
        )

        self.assertTrue(result.is_first)
        self.assertIsNotNone(result.percentile)
        self.assertGreater(result.percentile, 90)  # Position 1 of 50 = 98%

    def test_position_result_not_found(self):
        """PositionResult should handle not found case."""
        from inmo_position import PositionResult

        result = PositionResult(
            source_url="https://idealista.com/inmueble/123/",
            source_id="123",
            portal="idealista",
            zone="Madrid",
            position=None,
            total_results=50,
            error="not_found_in_search"
        )

        self.assertFalse(result.is_first)
        self.assertIsNone(result.percentile)

    def test_extract_listing_criteria(self):
        """extract_listing_criteria should extract search criteria."""
        from inmo_position import extract_listing_criteria

        listing = {
            "price": 250000,
            "bedrooms": 3,
            "area": 100
        }

        criteria = extract_listing_criteria(listing)

        self.assertIn("price_min", criteria)
        self.assertIn("price_max", criteria)
        self.assertEqual(criteria["price_min"], 200000)  # 250000 * 0.8
        self.assertEqual(criteria["price_max"], 300000)  # 250000 * 1.2


class TestInmoAI(unittest.TestCase):
    """Tests for inmo_ai module."""

    def test_import(self):
        """Module should import without errors."""
        from inmo_ai import AIResponse, MODELS_BY_TASK
        self.assertTrue(True)

    def test_ai_response_dataclass(self):
        """AIResponse should have expected fields."""
        from inmo_ai import AIResponse

        response = AIResponse(
            success=True,
            content="Test response",
            model="test-model",
            tokens_used=100
        )

        self.assertTrue(response.success)
        self.assertEqual(response.content, "Test response")

    def test_models_by_task(self):
        """MODELS_BY_TASK should have required tasks."""
        from inmo_ai import MODELS_BY_TASK

        self.assertIn("positioning", MODELS_BY_TASK)
        self.assertIn("parse_excel", MODELS_BY_TASK)
        self.assertIn("exclusivity_detection", MODELS_BY_TASK)

    @patch.dict(os.environ, {"OPENROUTER_API_KEY": ""})
    def test_call_openrouter_no_key(self):
        """call_openrouter should return error without API key."""
        from inmo_ai import call_openrouter

        response = call_openrouter([{"role": "user", "content": "test"}])

        self.assertFalse(response.success)
        self.assertIn("not set", response.error)


class TestInmoPortfolio(unittest.TestCase):
    """Tests for inmo_portfolio module."""

    def test_import(self):
        """Module should import without errors."""
        from inmo_portfolio import (
            PortfolioProperty, PortfolioMatch, PortfolioAlert,
            PortfolioDatabase, MONITORED_PORTALS
        )
        self.assertTrue(True)

    def test_portfolio_property_dataclass(self):
        """PortfolioProperty should have expected fields."""
        from inmo_portfolio import PortfolioProperty

        prop = PortfolioProperty(
            id=1,
            portfolio_id=1,
            title="Test Property",
            price=250000,
            zone="Madrid"
        )

        self.assertEqual(prop.title, "Test Property")
        self.assertEqual(prop.price, 250000)

    def test_monitored_portals(self):
        """MONITORED_PORTALS should include main Spanish portals."""
        from inmo_portfolio import MONITORED_PORTALS

        self.assertIn("idealista", MONITORED_PORTALS)
        self.assertIn("fotocasa", MONITORED_PORTALS)

    def test_database_init(self):
        """PortfolioDatabase should initialize correctly."""
        from inmo_portfolio import PortfolioDatabase

        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as f:
            db_path = f.name

        try:
            db = PortfolioDatabase(db_path)
            self.assertTrue(Path(db_path).exists())
        finally:
            os.unlink(db_path)

    def test_database_create_portfolio(self):
        """PortfolioDatabase should create portfolios."""
        from inmo_portfolio import PortfolioDatabase

        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as f:
            db_path = f.name

        try:
            db = PortfolioDatabase(db_path)
            portfolio_id = db.create_portfolio("test_client", "Test Portfolio")

            self.assertIsInstance(portfolio_id, int)
            self.assertGreater(portfolio_id, 0)
        finally:
            os.unlink(db_path)

    def test_database_add_property(self):
        """PortfolioDatabase should add properties."""
        from inmo_portfolio import PortfolioDatabase, PortfolioProperty

        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as f:
            db_path = f.name

        try:
            db = PortfolioDatabase(db_path)
            portfolio_id = db.create_portfolio("test_client")

            prop = PortfolioProperty(
                portfolio_id=portfolio_id,
                title="Test Property",
                price=250000,
                zone="Madrid"
            )
            prop_id = db.add_property(portfolio_id, prop)

            self.assertGreater(prop_id, 0)

            # Verify retrieval
            props = db.get_properties(portfolio_id)
            self.assertEqual(len(props), 1)
            self.assertEqual(props[0].title, "Test Property")
        finally:
            os.unlink(db_path)


class TestListingTrackerLocation(unittest.TestCase):
    """Test that listing_tracker was moved correctly."""

    def test_listing_tracker_imports(self):
        """listing_tracker should import from new location."""
        from listing_tracker import ListingSnapshot, ListingTrackerDB
        self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
