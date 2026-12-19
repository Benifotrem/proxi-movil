#!/usr/bin/env python3
"""Herramienta de prueba para validar selectores CSS/XPath y JSON-LD.

Uso:
  # Desde archivo HTML local:
  python3 test_selectors.py idealista --file /tmp/sample.html

  # Solo un campo específico:
  python3 test_selectors.py idealista --file /tmp/sample.html --field title

  # Modo verboso:
  python3 test_selectors.py idealista --file /tmp/sample.html -v

Este script NO modifica los archivos JSON de configuración.
Usa inmo_worker.extract_listing() para la extracción real.
"""
import argparse
import json
import os
import sys
from pathlib import Path

# Add parent directory to path
TOOLS_DIR = Path(__file__).parent
GRANJA_DIR = TOOLS_DIR.parent
sys.path.insert(0, str(GRANJA_DIR))

from inmo_worker import extract_listing, load_source_config


# --------------------------------------------------------------------------- Colores para terminal

class Colors:
    OK = "\033[92m"
    WARN = "\033[93m"
    FAIL = "\033[91m"
    BOLD = "\033[1m"
    END = "\033[0m"

    @classmethod
    def disable(cls):
        cls.OK = cls.WARN = cls.FAIL = cls.BOLD = cls.END = ""


def ok(text):
    return f"{Colors.OK}{text}{Colors.END}"


def warn(text):
    return f"{Colors.WARN}{text}{Colors.END}"


def fail(text):
    return f"{Colors.FAIL}{text}{Colors.END}"


def bold(text):
    return f"{Colors.BOLD}{text}{Colors.END}"


# --------------------------------------------------------------------------- Main

def main():
    parser = argparse.ArgumentParser(
        description="Test CSS/XPath selectors using inmo_worker.extract_listing()"
    )
    parser.add_argument("portal", help="Portal ID (e.g., idealista, fotocasa)")
    parser.add_argument("--file", "-f", required=True, help="HTML file path")
    parser.add_argument("--url", "-u", default="https://example.com/inmueble/12345/",
                        help="Source URL for extraction context")
    parser.add_argument("--field", help="Test only this field")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose output")
    parser.add_argument("--no-color", action="store_true", help="Disable colors")

    args = parser.parse_args()

    if args.no_color or not sys.stdout.isatty():
        Colors.disable()

    # Load HTML
    html_path = Path(args.file)
    if not html_path.exists():
        print(fail(f"File not found: {args.file}"))
        sys.exit(1)

    html = html_path.read_text(encoding="utf-8", errors="replace")
    print(f"\n{bold('HTML loaded:')} {len(html):,} bytes from {args.file}")

    # Load config
    try:
        config = load_source_config(args.portal)
        print(f"{bold('Config loaded:')} sources/{args.portal}.json")
    except FileNotFoundError:
        print(warn(f"Config not found for {args.portal}, using empty config"))
        config = {"listing": {"fields": {}}}

    # Extract
    print(f"\n{bold('Extracting with inmo_worker.extract_listing()...')}\n")
    result = extract_listing(html, args.url, config)

    # Display results
    fields_config = config.get("listing", {}).get("fields", {})

    # Determine which fields to show
    if args.field:
        fields_to_show = [args.field]
    else:
        # Show all extracted fields + configured fields
        fields_to_show = list(set(list(result.keys()) + list(fields_config.keys())))
        fields_to_show.sort()

    print(f"{'Field':<20} {'Value':<50} {'Status'}")
    print("-" * 80)

    for field in fields_to_show:
        value = result.get(field)
        field_cfg = fields_config.get(field, {})

        # Skip phone (RGPD)
        if field == "phone":
            print(f"{field:<20} {'-':<50} {warn('RGPD disabled')}")
            continue

        # Format value for display
        if value is None:
            display_value = "-"
            status = warn("not found")
        elif isinstance(value, list):
            if len(value) > 3:
                display_value = f"[{len(value)} items]"
            else:
                display_value = str(value)[:50]
            status = ok(f"OK ({len(value)})")
        elif isinstance(value, (int, float)):
            display_value = str(value)
            status = ok("OK")
        else:
            display_value = str(value)[:50]
            if len(str(value)) > 50:
                display_value += "..."
            status = ok("OK")

        print(f"{field:<20} {display_value:<50} {status}")

        # Verbose: show selector used
        if args.verbose and field_cfg:
            if field_cfg.get("css"):
                print(f"  {bold('CSS:')} {field_cfg['css']}")
            if field_cfg.get("xpath"):
                print(f"  {bold('XPath:')} {field_cfg['xpath']}")

    # Summary
    print()
    extracted = sum(1 for f in fields_to_show if result.get(f) is not None)
    total = len(fields_to_show)

    if extracted == total:
        print(ok(f"All {total} fields extracted successfully"))
    elif extracted > 0:
        print(warn(f"{extracted}/{total} fields extracted"))
    else:
        print(fail(f"No fields extracted"))

    # JSON output in verbose mode
    if args.verbose:
        print(f"\n{bold('Raw JSON output:')}")
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
