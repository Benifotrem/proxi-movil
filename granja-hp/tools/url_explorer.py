#!/usr/bin/env python3
"""
url_explorer.py - Diagnostic tool for analyzing HTML content from real estate portals.

Extracts JSON-LD, OpenGraph/meta tags, and detects blocking signals to recommend
maturity level aligned with _schema.json enum.

Usage:
    python url_explorer.py --file /path/to/page.html
    python url_explorer.py --url https://example.com/listing/123 [--timeout 30]

RGPD/LOPDGDD: No phone extraction. Ad link is the contact reference.
"""

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

try:
    from bs4 import BeautifulSoup
    HAS_BS4 = True
except ImportError:
    HAS_BS4 = False

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False


# Maturity levels from _schema.json (canonical enum)
MATURITY_LEVELS = [
    "search_validated",
    "listing_validated",
    "requires_js",
    "anti_bot_blocked",
    "unvalidated"
]

# Blocking signal patterns
ANTI_BOT_PATTERNS = [
    r"captcha",
    r"challenge",
    r"verify\s+you\s+are\s+human",
    r"access\s+denied",
    r"too\s+many\s+requests",
    r"blocked",
    r"robot",
    r"cloudflare",
    r"datadome",
    r"incapsula",
    r"akamai",
    r"imperva",
    r"perimeterx",
    r"distil",
    r"bot\s+detection",
    r"rate\s+limit",
    r"403\s+forbidden",
    r"enable\s+cookies",
    r"browser\s+check",
]

JS_REQUIRED_PATTERNS = [
    r"javascript\s+is\s+required",
    r"enable\s+javascript",
    r"javascript\s+disabled",
    r"needs?\s+javascript",
    r"<noscript>",
    r"__NEXT_DATA__",
    r"__NUXT__",
    r"window\.__INITIAL_STATE__",
    r"window\.React",
    r"ng-app",
    r"data-reactroot",
    r"id=\"__next\"",
    r"id=\"app\".*vue",
]

# JSON-LD types relevant for real estate
JSONLD_REAL_ESTATE_TYPES = [
    "RealEstateListing",
    "Product",
    "Offer",
    "Place",
    "Residence",
    "Apartment",
    "House",
    "SingleFamilyResidence",
    "ApartmentComplex",
]


def load_html_from_file(filepath: str) -> tuple[str, Optional[str]]:
    """Load HTML content from local file."""
    path = Path(filepath)
    if not path.exists():
        return "", f"File not found: {filepath}"

    try:
        content = path.read_text(encoding="utf-8", errors="replace")
        return content, None
    except Exception as e:
        return "", f"Error reading file: {e}"


def load_html_from_url(url: str, timeout: int = 30) -> tuple[str, Optional[str], dict]:
    """
    Load HTML content from URL.
    Returns (content, error, response_info).

    WARNING: May trigger anti-bot protection and burn IPs.
    """
    if not HAS_REQUESTS:
        return "", "requests library not installed", {}

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }

    response_info = {}
    try:
        resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True)
        response_info = {
            "status_code": resp.status_code,
            "content_length": len(resp.text),
            "final_url": resp.url,
            "headers": dict(resp.headers),
        }

        # Check for blocked status codes
        if resp.status_code in [403, 429, 503, 520, 521, 522, 523, 524]:
            return resp.text, f"Blocked status code: {resp.status_code}", response_info

        return resp.text, None, response_info
    except requests.exceptions.Timeout:
        return "", f"Request timeout after {timeout}s", response_info
    except requests.exceptions.RequestException as e:
        return "", f"Request error: {e}", response_info


def extract_jsonld(soup: BeautifulSoup) -> list[dict]:
    """Extract all JSON-LD scripts from page."""
    jsonld_items = []

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            content = script.string
            if content:
                data = json.loads(content)
                # Handle @graph arrays
                if isinstance(data, dict) and "@graph" in data:
                    jsonld_items.extend(data["@graph"])
                elif isinstance(data, list):
                    jsonld_items.extend(data)
                else:
                    jsonld_items.append(data)
        except json.JSONDecodeError:
            continue

    return jsonld_items


def filter_real_estate_jsonld(jsonld_items: list[dict]) -> list[dict]:
    """Filter JSON-LD items to those relevant for real estate."""
    relevant = []
    for item in jsonld_items:
        item_type = item.get("@type", "")
        if isinstance(item_type, list):
            types = item_type
        else:
            types = [item_type]

        for t in types:
            if t in JSONLD_REAL_ESTATE_TYPES:
                relevant.append(item)
                break

    return relevant


def extract_opengraph(soup: BeautifulSoup) -> dict:
    """Extract OpenGraph meta tags."""
    og_data = {}

    for meta in soup.find_all("meta", property=re.compile(r"^og:")):
        prop = meta.get("property", "").replace("og:", "")
        content = meta.get("content", "")
        if prop and content:
            og_data[prop] = content

    return og_data


def extract_meta_tags(soup: BeautifulSoup) -> dict:
    """Extract relevant meta tags (title, description, etc.)."""
    meta_data = {}

    # Title
    title_tag = soup.find("title")
    if title_tag and title_tag.string:
        meta_data["title"] = title_tag.string.strip()

    # Meta description
    desc_meta = soup.find("meta", attrs={"name": "description"})
    if desc_meta:
        meta_data["description"] = desc_meta.get("content", "")

    # Canonical URL
    canonical = soup.find("link", rel="canonical")
    if canonical:
        meta_data["canonical"] = canonical.get("href", "")

    # Twitter cards
    for meta in soup.find_all("meta", attrs={"name": re.compile(r"^twitter:")}):
        name = meta.get("name", "").replace("twitter:", "twitter_")
        content = meta.get("content", "")
        if name and content:
            meta_data[name] = content

    return meta_data


def detect_blocking_signals(html: str, soup: BeautifulSoup) -> dict:
    """Detect anti-bot and JS-required signals in HTML."""
    html_lower = html.lower()

    signals = {
        "anti_bot": [],
        "requires_js": [],
        "content_metrics": {
            "total_length": len(html),
            "text_content_length": len(soup.get_text()) if soup else 0,
            "script_count": len(soup.find_all("script")) if soup else 0,
            "noscript_present": bool(soup.find("noscript")) if soup else False,
        }
    }

    # Check anti-bot patterns
    for pattern in ANTI_BOT_PATTERNS:
        if re.search(pattern, html_lower):
            signals["anti_bot"].append(pattern)

    # Check JS-required patterns
    for pattern in JS_REQUIRED_PATTERNS:
        if re.search(pattern, html_lower):
            signals["requires_js"].append(pattern)

    # Heuristics for SPA detection
    if soup:
        # Very little text content compared to HTML size (SPA indicator)
        text_ratio = signals["content_metrics"]["text_content_length"] / max(1, signals["content_metrics"]["total_length"])
        signals["content_metrics"]["text_ratio"] = round(text_ratio, 3)

        if text_ratio < 0.05 and signals["content_metrics"]["script_count"] > 3:
            signals["requires_js"].append("heuristic:low_text_ratio_many_scripts")

        # Check for empty main containers (SPA indicator)
        main_containers = soup.find_all(["main", "article", "section"], class_=re.compile(r"content|listing|detail|property"))
        empty_containers = [c for c in main_containers if not c.get_text(strip=True)]
        if empty_containers:
            signals["requires_js"].append("heuristic:empty_main_containers")

    return signals


def recommend_maturity_level(
    signals: dict,
    jsonld_items: list[dict],
    og_data: dict,
    response_info: dict = None
) -> tuple[str, list[str]]:
    """
    Recommend maturity level based on detected signals.
    Returns (level, reasons).

    Levels from _schema.json:
    - search_validated: search + listing OK
    - listing_validated: only listing OK
    - requires_js: SPA/JS required
    - anti_bot_blocked: WAF/CAPTCHA active
    - unvalidated: base config untested
    """
    reasons = []

    # Check for anti-bot blocking (highest priority)
    if signals.get("anti_bot"):
        reasons.append(f"Anti-bot signals detected: {signals['anti_bot'][:3]}")
        return "anti_bot_blocked", reasons

    # Check response status code
    if response_info and response_info.get("status_code") in [403, 429, 503, 520, 521, 522, 523, 524]:
        reasons.append(f"Blocked HTTP status: {response_info['status_code']}")
        return "anti_bot_blocked", reasons

    # Check for JS-required
    if signals.get("requires_js"):
        reasons.append(f"JS required signals: {signals['requires_js'][:3]}")
        return "requires_js", reasons

    # Check content quality
    metrics = signals.get("content_metrics", {})
    if metrics.get("text_ratio", 1) < 0.02:
        reasons.append(f"Very low text ratio ({metrics.get('text_ratio', 0)}) - likely SPA")
        return "requires_js", reasons

    # If we have JSON-LD or good OG data, content is extractable
    has_jsonld = bool(jsonld_items)
    has_og = bool(og_data)

    if has_jsonld or has_og:
        reasons.append("Structured data found (JSON-LD or OpenGraph)")
        if has_jsonld:
            types = [item.get("@type", "unknown") for item in jsonld_items[:3]]
            reasons.append(f"JSON-LD types: {types}")
        return "listing_validated", reasons

    # Content present but no structured data
    if metrics.get("text_content_length", 0) > 500:
        reasons.append("Text content present but no structured data found")
        return "unvalidated", reasons

    # Default
    reasons.append("Insufficient data to determine maturity")
    return "unvalidated", reasons


def extract_listing_reference(soup: BeautifulSoup, url: str = None, og_data: dict = None) -> dict:
    """
    Extract listing reference info (URL, title) for contact purposes.
    Per RGPD/LOPDGDD: Use ad link as contact reference, no phone extraction.
    """
    reference = {
        "source_url": url or og_data.get("url") if og_data else None,
        "title": None,
        "note": "RGPD/LOPDGDD: Use ad link as contact reference"
    }

    # Try to get title
    if soup:
        # Priority: og:title > h1 > title
        if og_data and og_data.get("title"):
            reference["title"] = og_data["title"]
        else:
            h1 = soup.find("h1")
            if h1:
                reference["title"] = h1.get_text(strip=True)[:200]
            else:
                title = soup.find("title")
                if title and title.string:
                    reference["title"] = title.string.strip()[:200]

    # Try canonical URL
    if soup and not reference["source_url"]:
        canonical = soup.find("link", rel="canonical")
        if canonical:
            reference["source_url"] = canonical.get("href")

    return reference


def analyze_html(html: str, source: str, response_info: dict = None) -> dict:
    """Main analysis function - returns structured diagnostic."""

    if not HAS_BS4:
        return {
            "error": "BeautifulSoup4 not installed. Run: pip install beautifulsoup4",
            "source": source,
        }

    if not html or len(html) < 100:
        return {
            "error": "HTML content too short or empty",
            "source": source,
            "content_length": len(html) if html else 0,
        }

    soup = BeautifulSoup(html, "html.parser")

    # Extract data
    jsonld_items = extract_jsonld(soup)
    jsonld_real_estate = filter_real_estate_jsonld(jsonld_items)
    og_data = extract_opengraph(soup)
    meta_data = extract_meta_tags(soup)
    signals = detect_blocking_signals(html, soup)

    # Recommend maturity level
    maturity_level, maturity_reasons = recommend_maturity_level(
        signals, jsonld_real_estate, og_data, response_info
    )

    # Extract listing reference (RGPD compliant)
    listing_ref = extract_listing_reference(soup, source if source.startswith("http") else None, og_data)

    # Build diagnostic result
    result = {
        "source": source,
        "maturity": {
            "recommended_level": maturity_level,
            "reasons": maturity_reasons,
            "enum_reference": "_schema.json#definitions/maturity_level"
        },
        "jsonld": {
            "total_items": len(jsonld_items),
            "real_estate_items": len(jsonld_real_estate),
            "types_found": list(set(
                item.get("@type", "unknown")
                for item in jsonld_items
                if isinstance(item.get("@type"), str)
            )),
            "items": jsonld_real_estate[:3]  # Limit output
        },
        "opengraph": og_data,
        "meta": meta_data,
        "signals": signals,
        "listing_reference": listing_ref,
    }

    if response_info:
        result["http_response"] = {
            "status_code": response_info.get("status_code"),
            "content_length": response_info.get("content_length"),
            "final_url": response_info.get("final_url"),
        }

    return result


def main():
    parser = argparse.ArgumentParser(
        description="Analyze HTML from real estate portals for extraction diagnostics",
        epilog="RGPD/LOPDGDD: No phone extraction. Ad link is the contact reference."
    )

    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument(
        "--file", "-f",
        help="Path to local HTML file (recommended to avoid burning IPs)"
    )
    source_group.add_argument(
        "--url", "-u",
        help="URL to fetch (WARNING: may trigger anti-bot and burn IPs)"
    )

    parser.add_argument(
        "--timeout", "-t",
        type=int,
        default=30,
        help="Request timeout in seconds (default: 30)"
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output"
    )
    parser.add_argument(
        "--summary", "-s",
        action="store_true",
        help="Show summary only (maturity recommendation)"
    )

    args = parser.parse_args()

    # Load HTML
    response_info = None

    if args.file:
        html, error = load_html_from_file(args.file)
        source = args.file
        if error:
            print(json.dumps({"error": error, "source": source}), file=sys.stderr)
            sys.exit(1)
    else:
        # URL mode - warn about IP burning
        print("WARNING: Fetching URL directly may trigger anti-bot protection.", file=sys.stderr)
        print("         Consider using --file with a saved HTML fixture instead.", file=sys.stderr)
        print("", file=sys.stderr)

        html, error, response_info = load_html_from_url(args.url, args.timeout)
        source = args.url

        if error and not html:
            print(json.dumps({
                "error": error,
                "source": source,
                "http_response": response_info
            }), file=sys.stderr)
            sys.exit(1)

    # Analyze
    result = analyze_html(html, source, response_info)

    # Output
    if args.summary:
        summary = {
            "source": result.get("source"),
            "maturity": result.get("maturity"),
            "listing_reference": result.get("listing_reference"),
        }
        if "error" in result:
            summary["error"] = result["error"]
        output = summary
    else:
        output = result

    indent = 2 if args.pretty else None
    print(json.dumps(output, indent=indent, ensure_ascii=False))


if __name__ == "__main__":
    main()
