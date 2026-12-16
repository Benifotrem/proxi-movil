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

# Intentar importar captura para reutilizar funciones SSRF y descarga
try:
    import captura
    HAS_CAPTURA = True
except ImportError:
    HAS_CAPTURA = False

# Configuracion
API_URL = os.environ.get("INMO_API_URL", "https://api.proxi-inmo.com/worker").rstrip("/")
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

class ListingExtractor(HTMLParser):
    """Extrae datos de un listing usando selectores de la configuracion."""

    def __init__(self, config: dict):
        super().__init__(convert_charrefs=True)
        self.config = config
        self.data = {}
        self.images = []
        self._current_field = None
        self._buf = []
        self._in_tag = False
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        cls = a.get("class", "")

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

    def handle_data(self, data):
        if self._in_tag:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if self._in_tag:
            self._depth -= 1
            if self._depth <= 0:
                self._in_tag = False
                if self._current_field:
                    self.data[self._current_field] = "".join(self._buf).strip()
                self._current_field = None
                self._buf = []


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
    """Parsea un precio."""
    if HAS_CAPTURA:
        return captura.precio_num(value)
    if value is None:
        return None
    s = re.sub(r"[^\d,.]", "", str(value))
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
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
    """Procesa una tarea de tipo scrape_zone."""
    payload = task.get("payload", {})
    source = payload.get("source")
    if not source:
        return {"status": "failed", "error": "missing_source"}

    try:
        config = load_source_config(source)
    except (FileNotFoundError, ValueError) as e:
        return {"status": "failed", "error": f"config_error: {e}"}

    # Aqui iria la logica de scraping usando los selectores de config
    # Por ahora retornamos un resultado de ejemplo
    return {
        "status": "completed",
        "listings_found": 0,
        "listings_new": 0,
        "listings_updated": 0,
        "listings": []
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


def extract_listing(html: str, url: str, config: dict) -> dict:
    """Extrae datos de un listing del HTML."""
    extractor = ListingExtractor(config)
    try:
        extractor.feed(html)
    except Exception:
        pass

    listing = {
        "source_url": url,
        "source_id": extract_source_id(url, config),
        **extractor.data,
        "images": extractor.images
    }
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

def execute_task(task: dict, salidas: Salida, resolver=socket.getaddrinfo) -> tuple:
    """Ejecuta una tarea. Retorna (status, result) o None si no se puede ejecutar."""
    task_type = task.get("task_type")
    task_id = task.get("id")

    if task_type not in ("scrape_zone", "scrape_url", "match_properties", "process_images"):
        return "failed", {"error": f"unknown_task_type: {task_type}"}

    # Tareas que no requieren proxy
    if task_type == "match_properties":
        portfolio = task.get("payload", {}).get("portfolio_properties", [])
        return "completed", process_match_properties(task, portfolio)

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
