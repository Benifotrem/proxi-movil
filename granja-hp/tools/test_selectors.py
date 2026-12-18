#!/usr/bin/env python3
"""Herramienta de prueba para validar selectores CSS/XPath y JSON-LD.

Uso:
  # Desde URL (requiere curl instalado):
  python3 test_selectors.py idealista --url "https://www.idealista.com/inmueble/12345678/"

  # Desde archivo HTML local:
  python3 test_selectors.py idealista --file /tmp/sample.html

  # Solo JSON-LD:
  python3 test_selectors.py idealista --file /tmp/sample.html --only-jsonld

  # Solo un campo específico:
  python3 test_selectors.py idealista --file /tmp/sample.html --field title

  # Modo verboso (muestra HTML encontrado):
  python3 test_selectors.py idealista --file /tmp/sample.html -v

Este script NO modifica los archivos JSON de configuración.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from html.parser import HTMLParser

SOURCES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sources")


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


# --------------------------------------------------------------------------- Carga de configuración

def load_config(portal_id: str) -> dict:
    """Carga la configuración de un portal desde sources/<portal_id>.json."""
    path = os.path.join(SOURCES_DIR, f"{portal_id}.json")
    if not os.path.isfile(path):
        available = [f.replace(".json", "") for f in os.listdir(SOURCES_DIR) if f.endswith(".json")]
        print(fail(f"Config no encontrada: {path}"))
        print(f"Disponibles: {', '.join(available)}")
        sys.exit(1)

    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# --------------------------------------------------------------------------- Descarga de HTML

def fetch_html(url: str, user_agent: str = None) -> str:
    """Descarga HTML de una URL usando curl."""
    ua = user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    cmd = ["curl", "-sL", "-A", ua, "--max-time", "30", url]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=35)
        if result.returncode != 0:
            print(fail(f"curl falló con código {result.returncode}"))
            print(result.stderr[:500] if result.stderr else "")
            sys.exit(1)
        return result.stdout
    except FileNotFoundError:
        print(fail("curl no encontrado. Instálalo o usa --file con un archivo HTML local."))
        sys.exit(1)
    except subprocess.TimeoutExpired:
        print(fail("Timeout descargando URL"))
        sys.exit(1)


def read_html_file(path: str) -> str:
    """Lee HTML de un archivo local."""
    if not os.path.isfile(path):
        print(fail(f"Archivo no encontrado: {path}"))
        sys.exit(1)

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


# --------------------------------------------------------------------------- Extracción JSON-LD

class JsonLdExtractor(HTMLParser):
    """Extrae bloques JSON-LD de HTML."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.jsonld_blocks = []
        self._in_jsonld = False
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "script" and a.get("type", "").lower().strip() == "application/ld+json":
            self._in_jsonld = True
            self._buf = []

    def handle_data(self, data):
        if self._in_jsonld:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            raw = "".join(self._buf).strip()
            if raw:
                try:
                    parsed = json.loads(raw)
                    self.jsonld_blocks.append(parsed)
                except json.JSONDecodeError as e:
                    self.jsonld_blocks.append({"_error": str(e), "_raw": raw[:500]})


def extract_jsonld(html: str) -> list:
    """Extrae todos los bloques JSON-LD del HTML."""
    extractor = JsonLdExtractor()
    try:
        extractor.feed(html)
    except Exception as e:
        print(warn(f"Error parseando HTML: {e}"))
    return extractor.jsonld_blocks


def find_jsonld_value(blocks: list, key: str, types: list = None) -> str:
    """Busca un valor en los bloques JSON-LD."""
    for block in blocks:
        if isinstance(block, dict):
            # Verificar tipo si se especifica
            if types:
                block_type = block.get("@type", "")
                if isinstance(block_type, list):
                    if not any(t in types for t in block_type):
                        continue
                elif block_type not in types:
                    continue

            # Buscar clave directa
            if key in block:
                return str(block[key])

            # Buscar en @graph
            if "@graph" in block:
                for item in block["@graph"]:
                    if isinstance(item, dict) and key in item:
                        return str(item[key])
    return None


# --------------------------------------------------------------------------- Extracción CSS/XPath simulada

class SimpleCssExtractor(HTMLParser):
    """Extractor CSS básico (sin dependencias externas).

    Soporta selectores simples:
    - tag
    - .class
    - #id
    - tag.class
    - [attribute]
    - [attribute=value]

    NO soporta combinadores complejos (>, +, ~, nth-child, etc.)
    Para selectores complejos, usar lxml/BeautifulSoup.
    """

    def __init__(self, selector: str, attribute: str = "text", max_results: int = 10):
        super().__init__(convert_charrefs=True)
        self.selector = selector
        self.attribute = attribute
        self.max_results = max_results
        self.results = []
        self._match_stack = []
        self._text_buf = []
        self._current_attrs = {}

        # Parsear selector simple
        self._parse_selector(selector)

    def _parse_selector(self, selector: str):
        """Parsea un selector CSS simple."""
        self.match_tag = None
        self.match_class = None
        self.match_id = None
        self.match_attr = None
        self.match_attr_value = None

        # Limpiar TODO: prefix
        selector = selector.replace("TODO: ", "").strip()

        # [attr=value]
        attr_match = re.search(r'\[([a-z-]+)(?:=["\']?([^"\'\]]+)["\']?)?\]', selector)
        if attr_match:
            self.match_attr = attr_match.group(1)
            self.match_attr_value = attr_match.group(2)
            selector = selector[:attr_match.start()] + selector[attr_match.end():]

        # #id
        id_match = re.search(r'#([a-zA-Z0-9_-]+)', selector)
        if id_match:
            self.match_id = id_match.group(1)
            selector = selector[:id_match.start()] + selector[id_match.end():]

        # .class (puede haber múltiples)
        class_matches = re.findall(r'\.([a-zA-Z0-9_-]+)', selector)
        if class_matches:
            self.match_class = class_matches  # Lista de clases
            selector = re.sub(r'\.[a-zA-Z0-9_-]+', '', selector)

        # tag
        tag_match = re.match(r'^([a-zA-Z0-9]+)', selector.strip())
        if tag_match:
            self.match_tag = tag_match.group(1).lower()

    def _matches(self, tag: str, attrs: dict) -> bool:
        """Verifica si un elemento coincide con el selector."""
        if self.match_tag and tag.lower() != self.match_tag:
            return False

        if self.match_id and attrs.get("id") != self.match_id:
            return False

        if self.match_class:
            elem_classes = attrs.get("class", "").split()
            if not all(c in elem_classes for c in self.match_class):
                return False

        if self.match_attr:
            if self.match_attr not in attrs:
                return False
            if self.match_attr_value and attrs[self.match_attr] != self.match_attr_value:
                return False

        return True

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}

        if self._matches(tag, a) and len(self.results) < self.max_results:
            self._match_stack.append(True)
            self._text_buf = []
            self._current_attrs = a
        else:
            self._match_stack.append(False)

    def handle_data(self, data):
        if self._match_stack and self._match_stack[-1]:
            self._text_buf.append(data)

    def handle_endtag(self, tag):
        if self._match_stack:
            was_match = self._match_stack.pop()
            if was_match:
                if self.attribute == "text":
                    value = "".join(self._text_buf).strip()
                else:
                    value = self._current_attrs.get(self.attribute, "")

                if value:
                    self.results.append(value)


def extract_css(html: str, selector: str, attribute: str = "text") -> list:
    """Extrae valores usando un selector CSS simple."""
    if selector.startswith("TODO:"):
        return []

    extractor = SimpleCssExtractor(selector, attribute)
    try:
        extractor.feed(html)
    except Exception:
        pass
    return extractor.results


def extract_regex(text: str, pattern: str, group: int = 1) -> str:
    """Extrae valor usando regex."""
    try:
        match = re.search(pattern, text)
        if match:
            return match.group(group) if match.groups() else match.group(0)
    except re.error:
        pass
    return None


# --------------------------------------------------------------------------- Prueba de campos

def test_field(html: str, url: str, field_name: str, field_config: dict, verbose: bool = False) -> tuple:
    """Prueba un campo y retorna (success, value, method)."""

    field_type = field_config.get("type", "css")

    # Valor por defecto
    if "default" in field_config and not field_config.get("css") and not field_config.get("xpath"):
        return True, field_config["default"], "default"

    # Regex desde URL
    if field_type == "regex" and field_config.get("source") == "url":
        pattern = field_config.get("pattern", "")
        group = field_config.get("group", 1)
        value = extract_regex(url, pattern, group)

        # Aplicar mapping si existe
        if value and "mapping" in field_config:
            value = field_config["mapping"].get(value.lower(), value)

        return bool(value), value, "regex/url"

    # CSS selector
    css = field_config.get("css", "")
    if css and not css.startswith("TODO:"):
        attr = field_config.get("attribute", "text")
        results = extract_css(html, css, attr)
        if results:
            value = results[0]
            # Aplicar transform
            transform = field_config.get("transform")
            if transform == "parse_price":
                value = re.sub(r"[^\d,.]", "", value)
            elif transform == "parse_int":
                value = re.sub(r"[^\d]", "", value)
            elif transform == "parse_area":
                value = re.sub(r"[^\d,.]", "", value.lower().replace("m2", "").replace("m²", ""))

            # Aplicar mapping
            if "mapping" in field_config:
                for key, mapped in field_config["mapping"].items():
                    if key.lower() in value.lower():
                        value = mapped
                        break

            return True, value, f"css: {css}"


    # XPath usando lxml
    xpath = field_config.get("xpath", "")
    if xpath and not xpath.startswith("TODO:"):
        try:
            from lxml import etree
            tree = etree.HTML(html)
            elements = tree.xpath(xpath)
            if elements:
                # Obtener texto del primer elemento
                elem = elements[0]
                if isinstance(elem, str):
                    value = elem.strip()
                elif hasattr(elem, 'text') and elem.text:
                    value = elem.text.strip()
                else:
                    value = etree.tostring(elem, method='text', encoding='unicode').strip()

                if value:
                    # Aplicar transform
                    transform = field_config.get("transform")
                    if transform == "parse_price":
                        value = re.sub(r"[^\d,.]", "", value)
                    elif transform == "parse_int":
                        match = re.search(r'\d+', value)
                        value = match.group(0) if match else value
                    elif transform == "parse_area":
                        match = re.search(r'[\d,.]+', value)
                        value = match.group(0) if match else value

                    # Aplicar mapping
                    if "mapping" in field_config:
                        for key, mapped in field_config["mapping"].items():
                            if key.lower() in value.lower():
                                value = mapped
                                break

                    return True, value, f"xpath: {xpath}"
            return False, None, f"xpath: {xpath} (sin coincidencias)"
        except ImportError:
            return False, None, f"xpath: {xpath} (lxml no instalado)"
        except Exception as e:
            return False, None, f"xpath: {xpath} (error: {str(e)[:50]})"

    # Selector pendiente
    if css.startswith("TODO:") or xpath.startswith("TODO:"):
        return False, None, "TODO (pendiente de implementar)"

    return False, None, "sin selector"


def test_jsonld_fields(blocks: list, config: dict, verbose: bool = False) -> dict:
    """Prueba extracción de campos desde JSON-LD."""
    results = {}
    types = config.get("jsonld", {}).get("types", [])

    # Campos comunes en JSON-LD inmobiliario
    jsonld_fields = {
        "name": "title",
        "description": "description",
        "price": "price",
        "priceCurrency": "currency",
        "address": "address",
        "geo": "coordinates",
        "image": "images",
        "numberOfRooms": "bedrooms",
        "numberOfBathroomsTotal": "bathrooms",
        "floorSize": "area_m2",
    }

    for jsonld_key, our_key in jsonld_fields.items():
        value = find_jsonld_value(blocks, jsonld_key, types)
        if value:
            results[our_key] = value

    # Buscar en estructuras anidadas
    for block in blocks:
        if isinstance(block, dict):
            # Geo coordinates
            if "geo" in block and isinstance(block["geo"], dict):
                if "latitude" in block["geo"]:
                    results["lat"] = block["geo"]["latitude"]
                if "longitude" in block["geo"]:
                    results["lng"] = block["geo"]["longitude"]

            # Address object
            if "address" in block and isinstance(block["address"], dict):
                parts = []
                for key in ["streetAddress", "addressLocality", "addressRegion", "postalCode"]:
                    if key in block["address"]:
                        parts.append(str(block["address"][key]))
                if parts:
                    results["address"] = ", ".join(parts)

            # Offers
            if "offers" in block and isinstance(block["offers"], dict):
                if "price" in block["offers"]:
                    results["price"] = block["offers"]["price"]
                if "priceCurrency" in block["offers"]:
                    results["currency"] = block["offers"]["priceCurrency"]

    return results


# --------------------------------------------------------------------------- Main

def main():
    parser = argparse.ArgumentParser(
        description="Prueba selectores CSS/XPath y JSON-LD contra HTML",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__
    )
    parser.add_argument("portal", help="ID del portal (idealista, fotocasa, milanuncios)")
    parser.add_argument("--url", help="URL del anuncio a probar")
    parser.add_argument("--file", help="Archivo HTML local")
    parser.add_argument("--field", help="Probar solo un campo específico")
    parser.add_argument("--only-jsonld", action="store_true", help="Solo probar JSON-LD")
    parser.add_argument("--only-css", action="store_true", help="Solo probar selectores CSS")
    parser.add_argument("-v", "--verbose", action="store_true", help="Modo verboso")
    parser.add_argument("--no-color", action="store_true", help="Desactivar colores")

    args = parser.parse_args()

    if args.no_color:
        Colors.disable()

    if not args.url and not args.file:
        print(fail("Especifica --url o --file"))
        sys.exit(1)

    # Cargar config
    config = load_config(args.portal)
    print(bold(f"\n=== Probando: {config['portal']['name']} ===\n"))

    # Obtener HTML
    if args.url:
        url = args.url
        print(f"Descargando: {url}")
        html = fetch_html(url, config["portal"].get("user_agent"))
        print(f"HTML recibido: {len(html)} bytes\n")
    else:
        url = f"file://{args.file}"
        print(f"Leyendo: {args.file}")
        html = read_html_file(args.file)
        print(f"HTML leído: {len(html)} bytes\n")

    # Verificar anti-bot
    for pattern in config.get("anti_bot", {}).get("challenge_patterns", []):
        if pattern.lower() in html.lower():
            print(warn(f"⚠ Detectado patrón anti-bot: '{pattern}'"))

    # Probar JSON-LD
    if not args.only_css:
        print(bold("--- JSON-LD ---"))
        jsonld_blocks = extract_jsonld(html)

        if not jsonld_blocks:
            print(warn("No se encontró JSON-LD en la página"))
        else:
            print(ok(f"Encontrados {len(jsonld_blocks)} bloques JSON-LD"))

            if args.verbose:
                for i, block in enumerate(jsonld_blocks):
                    print(f"\nBloque {i+1}:")
                    print(json.dumps(block, indent=2, ensure_ascii=False)[:1000])

            jsonld_values = test_jsonld_fields(jsonld_blocks, config, args.verbose)
            if jsonld_values:
                print(ok("\nCampos extraídos de JSON-LD:"))
                for key, value in jsonld_values.items():
                    print(f"  {key}: {str(value)[:100]}")
            else:
                print(warn("No se pudieron extraer campos de JSON-LD"))
        print()

    # Probar selectores CSS
    if not args.only_jsonld:
        print(bold("--- Selectores CSS ---"))

        fields = config.get("listing", {}).get("fields", {})

        if args.field:
            if args.field in fields:
                fields = {args.field: fields[args.field]}
            else:
                print(fail(f"Campo '{args.field}' no encontrado"))
                print(f"Disponibles: {', '.join(fields.keys())}")
                sys.exit(1)

        success_count = 0
        todo_count = 0
        fail_count = 0

        for field_name, field_config in fields.items():
            success, value, method = test_field(html, url, field_name, field_config, args.verbose)

            if method == "TODO (pendiente de implementar)":
                todo_count += 1
                status = warn("TODO")
            elif success:
                success_count += 1
                status = ok("OK")
            else:
                fail_count += 1
                status = fail("FAIL")

            value_preview = str(value)[:60] + "..." if value and len(str(value)) > 60 else value
            print(f"  [{status}] {field_name}: {value_preview or '-'}")

            if args.verbose and method:
                print(f"       método: {method}")

        print(f"\n{ok('OK')}: {success_count} | {warn('TODO')}: {todo_count} | {fail('FAIL')}: {fail_count}")

    # Probar imágenes
    if not args.only_jsonld and not args.field:
        print(bold("\n--- Imágenes ---"))
        img_config = config.get("listing", {}).get("images", {})
        css = img_config.get("container_selector", {}).get("css", "")

        if css and not css.startswith("TODO:"):
            # Buscar todas las imágenes
            img_extractor = SimpleCssExtractor("img", "src")
            try:
                img_extractor.feed(html)
            except Exception:
                pass

            if img_extractor.results:
                print(ok(f"Encontradas {len(img_extractor.results)} imágenes (tag img)"))
                if args.verbose:
                    for img in img_extractor.results[:5]:
                        print(f"  - {img[:80]}")
            else:
                print(warn("No se encontraron imágenes"))
        else:
            print(warn("Selector de imágenes pendiente (TODO)"))

    print()


if __name__ == "__main__":
    main()
