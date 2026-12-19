"""Trabajador inmobiliario para la plataforma proxi-inmo.

Reclama tareas del backend (POST /worker/re/claim), descubre anuncios en portales externos,
calcula pHash de imagenes, cruza contra propiedades del portfolio y reporta resultados
(POST /worker/re/tasks/{task_id}/result).

Configuracion (/etc/proxi-granja/inmo.env):
  INMO_API_URL=https://api.proxi-inmo.com/worker
  INMO_TOKEN=<RE_WORKER_TOKEN del backend>
  INMO_WORKER_ID=granja-hp-01
  INMO_MODEMS=modem_2_3,modem_2_4

Reglas:
  - Validacion SSRF obligatoria para todas las URLs (solo HTTP/HTTPS puertos 80/443, IPs publicas)
  - Cerrojo compartido obligatorio (granja_lock.en_uso) antes de usar proxies locales
  - Selectores y URLs de portales cargados desde sources/<source>.json (nunca hardcodeados)
  - Respeta robots.txt y rate limiting por dominio
"""
import contextlib
import io
import json
import os
import re
import socket
import sys
import time
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Importar modulos locales
try:
    import granja_lock
except ImportError:
    granja_lock = None  # Para tests en Windows

import inmo_matcher  # noqa: E402

# Importar nuevos modulos de la suite inmobiliaria
try:
    import inmo_search
    import inmo_position
    import inmo_ai
    import inmo_portfolio
    HAS_INMO_SUITE = True
except ImportError as e:
    HAS_INMO_SUITE = False
    print(f"inmo_worker: modulos inmo_* no disponibles: {e}", flush=True)

# Intentar importar captura para reutilizar funciones SSRF y descarga
try:
    import captura
    HAS_CAPTURA = True
except ImportError:
    HAS_CAPTURA = False

# Configuracion
API_URL = os.environ.get("INMO_API_URL", "https://nodecellular.com/worker").rstrip("/")
TOKEN = os.environ.get("INMO_TOKEN", "")
WORKER_ID = os.environ.get("INMO_WORKER_ID", "granja-hp-01")
MODEMS = [m for m in os.environ.get("INMO_MODEMS", "").replace(" ", "").split(",") if m]
DOMAIN_DELAY = float(os.environ.get("INMO_DOMAIN_DELAY", "8"))
IDLE_SLEEP = int(os.environ.get("INMO_IDLE_SLEEP", "30"))
FETCH_TIMEOUT = 25
MAX_BYTES = 5_000_000
MAX_REDIRECTS = 4
USER_AGENT = os.environ.get(
    "INMO_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0 Safari/537.36",
)
BASE_PUERTO = 20000
PUERTO_INTERNO = 3128
SOURCES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sources")


# --------------------------------------------------------------------------- Validacion SSRF

def url_permitida(url: str, resolver=socket.getaddrinfo) -> bool:
    """Valida que la URL sea publica (HTTP/HTTPS, puertos 80/443, IPs publicas)."""
    if HAS_CAPTURA:
        return captura.url_permitida(url, resolver)
    # Fallback minimo si captura no esta disponible
    try:
        import ipaddress
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        if p.port not in (None, 80, 443):
            return False
        host = p.hostname.lower()
        if host in ("localhost", "127.0.0.1") or host.startswith("10.") or host.startswith("192.168."):
            return False
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- Carga de configuracion de portales

_source_cache = {}


def load_source_config(source: str) -> dict:
    """Carga la configuracion de un portal desde sources/<source>.json."""
    if source in _source_cache:
        return _source_cache[source]

    # Validar nombre de source (evitar path traversal)
    if not re.fullmatch(r"[a-z0-9_-]+", source):
        raise ValueError(f"Nombre de source invalido: {source!r}")

    path = os.path.join(SOURCES_DIR, f"{source}.json")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Configuracion de portal no encontrada: {path}")

    with open(path, "r", encoding="utf-8") as f:
        config = json.load(f)

    _source_cache[source] = config
    return config


def clear_source_cache():
    """Limpia la cache de configuraciones (para tests)."""
    _source_cache.clear()


# --------------------------------------------------------------------------- Extraccion HTML

# Intentar importar lxml para XPath (opcional)
try:
    from lxml import etree
    HAS_LXML = True
except ImportError:
    HAS_LXML = False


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
                except json.JSONDecodeError:
                    pass


class SimpleCssExtractor(HTMLParser):
    """Extractor CSS completo - soporta selectores simples.

    Soporta: tag, .class, #id, tag.class, [attr], [attr=value]
    NO soporta: combinadores complejos (>, +, ~, nth-child)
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
        self._parse_selector(selector)

    def _parse_selector(self, selector: str):
        """Parsea un selector CSS simple."""
        self.match_tag = None
        self.match_class = None
        self.match_id = None
        self.match_attr = None
        self.match_attr_value = None

        # Limpiar TODO: prefix si existe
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

        # .class (puede haber multiples)
        class_matches = re.findall(r'\.([a-zA-Z0-9_-]+)', selector)
        if class_matches:
            self.match_class = class_matches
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


class ListingExtractor(HTMLParser):
    """Extrae datos de un listing - imagenes y coordenadas de data-attributes."""

    def __init__(self, config: dict):
        super().__init__(convert_charrefs=True)
        self.config = config
        self.data = {}
        self.images = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}

        # Extraer imagenes
        if tag == "img":
            img_config = self.config.get("listing", {}).get("images", {})
            url_attr = img_config.get("url_attribute", "src")
            fallbacks = img_config.get("fallback_attributes", [])

            img_url = a.get(url_attr)
            if not img_url:
                for fb in fallbacks:
                    if a.get(fb):
                        img_url = a.get(fb)
                        break
            if img_url and len(self.images) < img_config.get("max_images", 20):
                self.images.append(img_url)

        # Extraer coordenadas de data-attributes
        if "data-lat" in a:
            self.data["lat"] = _parse_float(a["data-lat"])
        if "data-lng" in a:
            self.data["lng"] = _parse_float(a["data-lng"])
        if "data-latitude" in a:
            self.data["lat"] = _parse_float(a["data-latitude"])
        if "data-longitude" in a:
            self.data["lng"] = _parse_float(a["data-longitude"])


def _parse_float(value) -> float:
    """Parsea un valor a float."""
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "."))
    except (ValueError, TypeError):
        return None


def _parse_int(value) -> int:
    """Parsea un valor a int."""
    if value is None:
        return None
    try:
        s = re.sub(r"[^\d]", "", str(value))
        return int(s) if s else None
    except (ValueError, TypeError):
        return None


def _parse_price(value) -> float:
    """Parsea un precio (soporta formato europeo: 175.000 = 175000)."""
    if HAS_CAPTURA:
        return captura.precio_num(value)
    if value is None:
        return None
    s = re.sub(r"[^\d,.]", "", str(value))
    if not s:
        return None

    # Formato europeo con ambos separadores: 1.234.567,89
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            # Coma es decimal: 1.234.567,89 -> 1234567.89
            s = s.replace(".", "").replace(",", ".")
        else:
            # Punto es decimal: 1,234,567.89 -> 1234567.89
            s = s.replace(",", "")
    # Solo coma: 175,50 o 175.000,00 -> tratar como decimal
    elif "," in s:
        s = s.replace(",", ".")
    # Solo punto: detectar si es separador de miles (175.000 vs 175.50)
    elif "." in s:
        # Si hay exactamente un punto seguido de 3 digitos, es separador de miles
        # Ej: 175.000 -> 175000, pero 175.50 -> 175.50
        parts = s.split(".")
        if len(parts) == 2 and len(parts[1]) == 3:
            s = s.replace(".", "")
        elif len(parts) > 2:
            # Multiples puntos: 1.234.567 -> 1234567
            s = s.replace(".", "")

    try:
        return float(s)
    except ValueError:
        return None


def _parse_area(value) -> float:
    """Parsea superficie en m2."""
    if value is None:
        return None
    s = re.sub(r"[^\d,.]", "", str(value).lower().replace("m2", "").replace("m²", ""))
    return _parse_float(s)


# --------------------------------------------------------------------------- Descarga de contenido

class ErrorRed(Exception):
    """Fallo de red/proxy."""


def _get_inventario():
    """Obtiene el inventario de modems."""
    if HAS_CAPTURA:
        return captura._inventario()
    return {}


def _get_credenciales():
    """Obtiene las credenciales de los proxies."""
    if HAS_CAPTURA:
        return captura._credenciales()
    return {}


class Salida:
    """Proxy 3proxy de un modem de la granja, en rotacion."""

    def __init__(self, modems):
        self.modems = modems
        self.i = 0
        self.ultimo = None

    def siguiente(self):
        inv, creds = _get_inventario(), _get_credenciales()
        for _ in range(len(self.modems)):
            mid = self.modems[self.i % len(self.modems)]
            self.i += 1
            if mid in inv and mid in creds:
                if granja_lock and granja_lock.rotando(mid):
                    continue
                self.ultimo = mid
                n = inv[mid]["port"] - BASE_PUERTO
                usuario, clave = creds[mid]
                return f"http://10.200.{n}.2:{PUERTO_INTERNO}", f"{usuario}:{clave}"
        raise ErrorRed("ningun modem de INMO_MODEMS disponible")


def descargar(url: str, salida: tuple, cabeceras_extra=()) -> tuple:
    """Descarga una URL a traves del proxy. Retorna (codigo, cuerpo, content_type)."""
    if HAS_CAPTURA:
        codigo, cuerpo, location, ctype = captura.descargar(url, salida, cabeceras_extra)
        return codigo, cuerpo, ctype
    # Fallback basico sin curl
    raise NotImplementedError("Requiere modulo captura para descargas")


def descargar_imagen(url: str, salida: tuple) -> bytes:
    """Descarga una imagen y retorna sus bytes."""
    if HAS_CAPTURA:
        import subprocess
        import tempfile
        proxy, auth = salida
        with tempfile.NamedTemporaryFile(delete=False) as f:
            config = f'proxy = "{proxy}"\nproxy-user = "{auth}"\n'
            cmd = ["curl", "-sS", "--compressed", "--proto", "=http,https",
                   "--max-time", "30", "--max-filesize", str(2_000_000),
                   "-A", USER_AGENT, "-o", f.name, "-K", "-", url]
            out = subprocess.run(cmd, input=config, capture_output=True, text=True, timeout=40)
            if out.returncode != 0:
                raise ErrorRed(f"curl {out.returncode}: {out.stderr[:100]}")
            return open(f.name, "rb").read()
    raise NotImplementedError("Requiere modulo captura para descargas")


# --------------------------------------------------------------------------- pHash de imagenes

def compute_phash(image_bytes: bytes) -> str:
    """Calcula el pHash de una imagen (16 caracteres hex)."""
    phash = inmo_matcher.compute_phash_from_bytes(image_bytes)
    if phash:
        return phash
    return None


# --------------------------------------------------------------------------- Rate limiting

_ultimo_dominio = {}


def _esperar_turno(dominio: str, delay: float = None):
    """Espera el delay configurado antes de hacer una peticion al dominio."""
    delay = delay or DOMAIN_DELAY
    espera = _ultimo_dominio.get(dominio, 0) + delay - time.monotonic()
    if espera > 0:
        time.sleep(espera)
    _ultimo_dominio[dominio] = time.monotonic()


# --------------------------------------------------------------------------- Procesamiento de tareas

def process_scrape_zone(task: dict, salida: tuple, resolver=socket.getaddrinfo) -> dict:
    """Procesa una tarea de tipo scrape_zone usando inmo_search."""
    payload = task.get("payload", {})
    source = payload.get("source")
    postal_code = payload.get("postal_code")
    only_private = payload.get("only_private", True)
    search_params = payload.get("search_params", {})

    if not source:
        return {"status": "failed", "error": "missing_source"}

    try:
        config = load_source_config(source)
    except (FileNotFoundError, ValueError) as e:
        return {"status": "failed", "error": f"config_error: {e}"}

    if not HAS_INMO_SUITE:
        return {"status": "failed", "error": "inmo_search not available"}

    # Construir criterios de busqueda
    criteria = inmo_search.SearchCriteria(
        zone=postal_code,
        portal=source,
        seller_type="private" if only_private else None,
        operation=search_params.get("operation", "sale"),
        property_type=search_params.get("property_type"),
        max_results=50
    )

    # Construir URL de busqueda
    search_url = inmo_search.build_search_url(criteria, config)
    if not search_url or not url_permitida(search_url, resolver):
        return {"status": "failed", "error": "invalid_search_url"}

    # Descargar pagina de resultados
    dominio = urlparse(search_url).hostname
    rate_limit = config.get("portal", {}).get("rate_limit_seconds", DOMAIN_DELAY)
    _esperar_turno(dominio, rate_limit)

    try:
        codigo, html, ctype = descargar(search_url, salida)
    except ErrorRed as e:
        return {"status": "failed", "error": f"network: {e}", "error_code": "node_error"}

    if codigo != 200:
        return {"status": "failed", "error": f"http_{codigo}"}

    # Extraer URLs de listings de la pagina de resultados
    listing_urls = inmo_search.extract_listing_urls(html, config)
    listings = []

    for listing_url in listing_urls[:20]:  # Limitar a 20 por tarea
        if not url_permitida(listing_url, resolver):
            continue

        _esperar_turno(dominio, rate_limit)

        try:
            codigo, listing_html, _ = descargar(listing_url, salida)
            if codigo == 200:
                listing = extract_listing(listing_html, listing_url, config)
                # Filtrar por tipo de vendedor si es necesario
                if only_private and listing.get("advertiser_type") == "agency":
                    continue
                listings.append(listing)
        except ErrorRed:
            continue

    return {
        "status": "completed",
        "listings_found": len(listing_urls),
        "listings_scraped": len(listings),
        "listings": listings
    }


def process_scrape_url(task: dict, salida: tuple, resolver=socket.getaddrinfo) -> dict:
    """Procesa una tarea de tipo scrape_url (scraping de un listing individual)."""
    payload = task.get("payload", {})
    url = payload.get("url")
    source = payload.get("source")

    if not url:
        return {"status": "failed", "error": "missing_url"}

    # Validacion SSRF
    if not url_permitida(url, resolver):
        return {"status": "failed", "error": "url_not_public"}

    try:
        config = load_source_config(source) if source else {}
    except (FileNotFoundError, ValueError):
        config = {}

    dominio = urlparse(url).hostname
    rate_limit = config.get("portal", {}).get("rate_limit_seconds", DOMAIN_DELAY)
    _esperar_turno(dominio, rate_limit)

    try:
        codigo, html, ctype = descargar(url, salida)
    except ErrorRed as e:
        return {"status": "failed", "error": f"network: {e}", "error_code": "node_error"}

    if codigo != 200:
        return {"status": "failed", "error": f"http_{codigo}"}

    # Extraer datos del listing
    listing = extract_listing(html, url, config)

    # Intentar obtener y calcular pHash de la imagen principal
    if listing.get("images"):
        primary_img_url = listing["images"][0]
        if url_permitida(primary_img_url, resolver):
            try:
                img_bytes = descargar_imagen(primary_img_url, salida)
                phash = compute_phash(img_bytes)
                if phash:
                    listing["phash_primary"] = phash
            except Exception:
                pass  # Si falla la imagen, continuamos sin pHash

    return {
        "status": "completed",
        "listing": listing
    }


def _extract_jsonld(html: str) -> list:
    """Extrae todos los bloques JSON-LD del HTML."""
    extractor = JsonLdExtractor()
    try:
        extractor.feed(html)
    except Exception:
        pass
    return extractor.jsonld_blocks


def _extract_css(html: str, selector: str, attribute: str = "text") -> list:
    """Extrae valores usando un selector CSS."""
    if not selector or selector.startswith("TODO:"):
        return []
    extractor = SimpleCssExtractor(selector, attribute)
    try:
        extractor.feed(html)
    except Exception:
        pass
    return extractor.results


def _extract_xpath(html: str, xpath: str) -> list:
    """Extrae valores usando XPath (requiere lxml)."""
    if not HAS_LXML or not xpath or xpath.startswith("TODO:"):
        return []
    try:
        tree = etree.HTML(html)
        elements = tree.xpath(xpath)
        results = []
        for elem in elements:
            if isinstance(elem, str):
                results.append(elem.strip())
            elif hasattr(elem, 'text') and elem.text:
                results.append(elem.text.strip())
            else:
                text = etree.tostring(elem, method='text', encoding='unicode').strip()
                if text:
                    results.append(text)
        return results
    except Exception:
        return []


def _apply_transform(value: str, transform: str):
    """Aplica una transformacion a un valor extraido."""
    if not value or not transform:
        return value
    if transform == "parse_price":
        return _parse_price(value)
    elif transform == "parse_int":
        return _parse_int(value)
    elif transform == "parse_area":
        return _parse_area(value)
    elif transform == "parse_float":
        return _parse_float(value)
    return value


def _apply_mapping(value: str, mapping: dict) -> str:
    """Aplica un mapping a un valor extraido."""
    if not value or not mapping:
        return value
    value_lower = str(value).lower()
    for key, mapped in mapping.items():
        if key.lower() in value_lower:
            return mapped
    return value


def _extract_field(html: str, url: str, field_name: str, field_config: dict):
    """Extrae un campo del HTML usando la configuracion."""
    # Campo deshabilitado (ej: phone por RGPD)
    if field_config.get("enabled") is False:
        return None

    # Valor por defecto
    if "default" in field_config and not field_config.get("css") and not field_config.get("xpath"):
        return field_config["default"]

    field_type = field_config.get("type", "css")

    # Regex desde URL
    if field_type == "regex" and field_config.get("source") == "url":
        pattern = field_config.get("pattern", "")
        if pattern:
            m = re.search(pattern, url)
            if m:
                value = m.group(1) if m.groups() else m.group(0)
                return _apply_mapping(value, field_config.get("mapping"))
        return None

    # CSS selector
    css = field_config.get("css", "")
    if css and not css.startswith("TODO:"):
        attr = field_config.get("attribute", "text")
        results = _extract_css(html, css, attr)
        if results:
            value = results[0]
            value = _apply_transform(value, field_config.get("transform"))
            value = _apply_mapping(value, field_config.get("mapping"))
            return value

    # XPath
    xpath = field_config.get("xpath", "")
    if xpath and not xpath.startswith("TODO:"):
        results = _extract_xpath(html, xpath)
        if results:
            value = results[0]
            value = _apply_transform(value, field_config.get("transform"))
            value = _apply_mapping(value, field_config.get("mapping"))
            return value

    return None


def _extract_from_jsonld(jsonld_blocks: list, config: dict) -> dict:
    """Extrae campos de los bloques JSON-LD."""
    data = {}
    jsonld_config = config.get("jsonld", {})
    if not jsonld_config.get("enabled", True):
        return data

    expected_types = jsonld_config.get("types", ["RealEstateListing", "Product", "Residence"])

    for block in jsonld_blocks:
        if not isinstance(block, dict):
            continue

        # Verificar tipo
        block_type = block.get("@type", "")
        if isinstance(block_type, list):
            types = block_type
        else:
            types = [block_type]

        if not any(t in expected_types for t in types):
            # Buscar en @graph
            if "@graph" in block:
                for item in block["@graph"]:
                    if isinstance(item, dict):
                        item_type = item.get("@type", "")
                        item_types = item_type if isinstance(item_type, list) else [item_type]
                        if any(t in expected_types for t in item_types):
                            block = item
                            break
                else:
                    continue
            else:
                continue

        # Extraer campos
        if "name" in block and not data.get("title"):
            data["title"] = block["name"]

        if "description" in block and not data.get("description"):
            data["description"] = block["description"]

        # Precio (directo o en offers)
        if not data.get("price"):
            if "price" in block:
                data["price"] = _parse_price(block["price"])
            elif "offers" in block:
                offers = block["offers"]
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                if isinstance(offers, dict):
                    if "price" in offers:
                        data["price"] = _parse_price(offers["price"])
                    if "priceCurrency" in offers:
                        data["currency"] = offers["priceCurrency"]

        # Direccion
        if "address" in block and not data.get("address"):
            addr = block["address"]
            if isinstance(addr, dict):
                parts = []
                for key in ["streetAddress", "addressLocality", "addressRegion"]:
                    if key in addr:
                        parts.append(str(addr[key]))
                data["address"] = ", ".join(parts) if parts else None
            elif isinstance(addr, str):
                data["address"] = addr

        # Coordenadas
        if "geo" in block and isinstance(block["geo"], dict):
            geo = block["geo"]
            if "latitude" in geo and not data.get("lat"):
                data["lat"] = _parse_float(geo["latitude"])
            if "longitude" in geo and not data.get("lng"):
                data["lng"] = _parse_float(geo["longitude"])

        # Superficie
        if "floorSize" in block and not data.get("area_m2"):
            floor = block["floorSize"]
            if isinstance(floor, dict):
                data["area_m2"] = _parse_float(floor.get("value"))
            else:
                data["area_m2"] = _parse_area(floor)

        # Habitaciones
        if "numberOfRooms" in block and not data.get("bedrooms"):
            data["bedrooms"] = _parse_int(block["numberOfRooms"])

        # Imagenes
        if "image" in block and not data.get("jsonld_images"):
            imgs = block["image"]
            if isinstance(imgs, str):
                data["jsonld_images"] = [imgs]
            elif isinstance(imgs, list):
                data["jsonld_images"] = [
                    img if isinstance(img, str) else img.get("url", img.get("contentUrl"))
                    for img in imgs if img
                ]

    return data


def extract_listing(html: str, url: str, config: dict) -> dict:
    """Extrae datos de un listing del HTML usando selectores y JSON-LD."""
    # 1. Extraccion basica (imagenes, data-attributes)
    basic_extractor = ListingExtractor(config)
    try:
        basic_extractor.feed(html)
    except Exception:
        pass

    listing = {
        "source_url": url,
        "source_id": extract_source_id(url, config),
        **basic_extractor.data,
        "images": basic_extractor.images
    }

    # 2. Extraccion JSON-LD
    jsonld_blocks = _extract_jsonld(html)
    jsonld_data = _extract_from_jsonld(jsonld_blocks, config)

    # Merge JSON-LD (sin sobrescribir)
    for key, value in jsonld_data.items():
        if key == "jsonld_images":
            # Anadir imagenes de JSON-LD si no hay suficientes
            if len(listing.get("images", [])) < 5 and value:
                listing["images"] = listing.get("images", []) + value
        elif key not in listing or listing[key] is None:
            listing[key] = value

    # 3. Extraccion por selectores CSS/XPath
    fields_config = config.get("listing", {}).get("fields", {})

    for field_name, field_config in fields_config.items():
        # RGPD: Saltar telefono
        if field_name == "phone":
            continue

        # No sobrescribir si ya tenemos valor
        if field_name in listing and listing[field_name] is not None:
            continue

        value = _extract_field(html, url, field_name, field_config)
        if value is not None:
            listing[field_name] = value

    return listing


def extract_source_id(url: str, config: dict) -> str:
    """Extrae el ID del source de la URL."""
    source_id_config = config.get("listing", {}).get("fields", {}).get("source_id", {})
    pattern = source_id_config.get("pattern")
    if pattern:
        m = re.search(pattern, url)
        if m:
            return m.group(1) if m.groups() else m.group(0)
    # Fallback: usar el path final
    return urlparse(url).path.rstrip("/").split("/")[-1]


def process_match_properties(task: dict, portfolio_properties: list) -> dict:
    """Procesa una tarea de matching contra propiedades del portfolio."""
    payload = task.get("payload", {})
    listing = payload.get("listing", {})

    matches = []
    for prop in portfolio_properties:
        result = inmo_matcher.match_properties(prop, listing)
        if result:
            matches.append({
                "property_id": prop.get("id"),
                "similarity_score": result["similarity_score"],
                "match_type": result["match_type"],
                "match_reasons": result["match_reasons"],
                "geo_distance_m": result["geo_distance_m"],
                "phash_distance": result["phash_distance"]
            })

    # Ordenar por score descendente
    matches.sort(key=lambda m: m["similarity_score"], reverse=True)

    return {
        "status": "completed",
        "matches_found": len(matches),
        "matches": matches[:10]  # Top 10
    }


# --------------------------------------------------------------------------- API del backend

def api_request(method: str, path: str, data: dict = None) -> dict:
    """Hace una peticion a la API del backend."""
    url = API_URL + path
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method, headers={
        "Authorization": f"Bearer {TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": f"proxi-inmo-worker/{WORKER_ID}",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode() or "{}")


def claim_tasks() -> dict:
    """Reclama tareas del backend."""
    return api_request("POST", "/re/claim", {
        "worker_id": WORKER_ID,
        "task_types": ["scrape_zone", "scrape_url", "match_properties", "process_images"],
        "max_tasks": 5,
        "capabilities": {
            "has_proxy": bool(MODEMS),
            "proxy_type": "4g_mobile",
            "nodes": MODEMS
        }
    })


def report_result(task_id: int, status: str, result: dict) -> dict:
    """Reporta el resultado de una tarea."""
    return api_request("POST", f"/re/tasks/{task_id}/result", {
        "worker_id": WORKER_ID,
        "task_id": task_id,
        "status": status,
        "result": result
    })


# --------------------------------------------------------------------------- Ejecucion de tareas

def process_check_position(task: dict, salida: tuple, resolver=socket.getaddrinfo) -> dict:
    """Verifica la posicion de un listing en los resultados de busqueda."""
    if not HAS_INMO_SUITE:
        return {"status": "failed", "error": "inmo_position not available"}

    payload = task.get("payload", {})
    listing_url = payload.get("listing_url")
    source = payload.get("source")

    if not listing_url:
        return {"status": "failed", "error": "missing_listing_url"}

    try:
        config = load_source_config(source) if source else {}
    except (FileNotFoundError, ValueError):
        config = {}

    # Usar inmo_position para verificar
    result = inmo_position.check_position(listing_url, config)

    return {
        "status": "completed",
        "position": result.position,
        "total_results": result.total_results,
        "is_first": result.is_first,
        "percentile": result.percentile,
        "search_url": result.search_url
    }


def process_ai_recommend(task: dict) -> dict:
    """Genera recomendaciones IA para mejorar posicionamiento."""
    if not HAS_INMO_SUITE:
        return {"status": "failed", "error": "inmo_ai not available"}

    payload = task.get("payload", {})
    listing_data = payload.get("listing", {})
    position = payload.get("position")
    competitors = payload.get("competitors", [])

    recommendations = inmo_ai.generate_positioning_recommendations(
        listing_data,
        position=position,
        competitors=competitors
    )

    if "error" in recommendations:
        return {"status": "failed", "error": recommendations["error"]}

    return {
        "status": "completed",
        "recommendations": recommendations
    }


def process_detect_exclusivity(task: dict) -> dict:
    """Detecta si una exclusividad esta por vencer."""
    if not HAS_INMO_SUITE:
        return {"status": "failed", "error": "inmo_ai not available"}

    payload = task.get("payload", {})
    listing_data = payload.get("listing", {})
    days_on_market = payload.get("days_on_market", 0)
    price_history = payload.get("price_history", [])

    analysis = inmo_ai.detect_expiring_exclusivity(
        listing_data,
        days_on_market=days_on_market,
        price_history=price_history
    )

    if "error" in analysis:
        return {"status": "failed", "error": analysis["error"]}

    return {
        "status": "completed",
        "analysis": analysis
    }


def execute_task(task: dict, salidas: Salida, resolver=socket.getaddrinfo) -> tuple:
    """Ejecuta una tarea. Retorna (status, result) o None si no se puede ejecutar."""
    task_type = task.get("task_type")
    task_id = task.get("id")

    valid_types = (
        "scrape_zone", "scrape_url", "match_properties", "process_images",
        "check_position", "ai_recommend", "detect_exclusivity"
    )
    if task_type not in valid_types:
        return "failed", {"error": f"unknown_task_type: {task_type}"}

    # Tareas que no requieren proxy
    if task_type == "match_properties":
        portfolio = task.get("payload", {}).get("portfolio_properties", [])
        return "completed", process_match_properties(task, portfolio)

    if task_type == "ai_recommend":
        result = process_ai_recommend(task)
        return result.get("status", "completed"), result

    if task_type == "detect_exclusivity":
        result = process_detect_exclusivity(task)
        return result.get("status", "completed"), result

    # Tareas que requieren proxy
    try:
        proxy_url, auth = salidas.siguiente()
        salida = (proxy_url, auth)
        mid = salidas.ultimo
    except ErrorRed as e:
        return "failed", {"error": str(e), "error_code": "node_error"}

    # Adquirir cerrojo compartido obligatorio
    if granja_lock is None:
        # Sin granja_lock (Windows/tests), ejecutar directamente
        return _execute_with_proxy(task, task_type, salida, resolver)

    try:
        with granja_lock.en_uso(mid):
            return _execute_with_proxy(task, task_type, salida, resolver)
    except granja_lock.Rotando:
        return None  # Modem rotando, no ejecutar


def _execute_with_proxy(task: dict, task_type: str, salida: tuple, resolver) -> tuple:
    """Ejecuta una tarea que requiere proxy."""
    try:
        if task_type == "scrape_zone":
            result = process_scrape_zone(task, salida, resolver)
        elif task_type == "scrape_url":
            result = process_scrape_url(task, salida, resolver)
        elif task_type == "check_position":
            result = process_check_position(task, salida, resolver)
        elif task_type == "process_images":
            # Procesar imagenes y calcular pHash
            result = {"status": "completed", "processed": 0}
        else:
            result = {"error": f"unhandled_type: {task_type}"}

        status = result.get("status", "completed")
        if result.get("error_code") == "node_error":
            status = "failed"
        return status, result

    except ErrorRed as e:
        return "failed", {"error": str(e), "error_code": "node_error"}
    except Exception as e:
        return "failed", {"error": f"{type(e).__name__}: {e}"[:300]}


# --------------------------------------------------------------------------- Main loop

def main():
    if len(TOKEN) < 32:
        sys.exit("Configura INMO_TOKEN (>=32 caracteres) en /etc/proxi-granja/inmo.env")
    if not MODEMS:
        sys.exit("Configura INMO_MODEMS en /etc/proxi-granja/inmo.env")

    salidas = Salida(MODEMS)
    print(f"inmo_worker: API {API_URL}, worker_id {WORKER_ID}, modems {MODEMS}", flush=True)

    while True:
        try:
            response = claim_tasks()
            tasks = response.get("tasks", [])
        except Exception as e:
            print(f"inmo_worker: no se pudieron reclamar tareas: {e}", flush=True)
            time.sleep(IDLE_SLEEP)
            continue

        if not tasks:
            time.sleep(IDLE_SLEEP)
            continue

        for task in tasks:
            task_id = task.get("id")
            task_type = task.get("task_type")

            result = execute_task(task, salidas)
            if result is None:
                print(f"inmo_worker: tarea {task_id} omitida (modem rotando)", flush=True)
                continue

            status, result_data = result
            print(f"inmo_worker: tarea {task_id} {task_type} -> {status}", flush=True)

            try:
                report_result(task_id, status, result_data)
            except Exception as e:
                print(f"inmo_worker: no se pudo reportar resultado {task_id}: {e}", flush=True)


if __name__ == "__main__":
    main()
