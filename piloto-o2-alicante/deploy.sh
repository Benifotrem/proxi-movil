#!/usr/bin/env bash
# Piloto de captación B2B Alicante: carpeta aislada, venv propio, sin puertos, prioridad baja.
# Usa el móvil de la granja solo por su proxy y su API HTTP, dentro del cerrojo de la granja (nunca ADB).
set -euo pipefail
DIR="$HOME/piloto-o2-alicante"
mkdir -p "$DIR" && chmod 700 "$DIR" && cd "$DIR"
cat > requirements.txt <<'REQ'
requests==2.32.3
beautifulsoup4==4.12.3
openpyxl==3.1.5
REQ
cat > config.py <<'PY_CONFIG'
"""Configuración del piloto (lee .env de la carpeta del piloto) y utilidades comunes."""
import logging
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent


def _cargar_env(ruta):
    datos = {}
    if ruta.exists():
        for linea in ruta.read_text(encoding="utf-8").splitlines():
            linea = linea.strip()
            if linea and not linea.startswith("#") and "=" in linea:
                k, v = linea.split("=", 1)
                datos[k.strip()] = v.strip().strip('"').strip("'")
    return datos


ENV = {**_cargar_env(BASE / ".env"), **{k: v for k, v in os.environ.items() if k.startswith(("HLR_", "GOOGLE_", "MAX_", "PRESUPUESTO_"))}}


def env(clave, defecto=""):
    return ENV.get(clave, defecto)


HLR_API_KEY = env("HLR_API_KEY")
HLR_API_SECRET = env("HLR_API_SECRET")
HLR_URL = env("HLR_URL", "https://www.hlr-lookups.com/api/v2/mnp-lookup")
MAX_API_CONSULTAS = int(env("MAX_API_CONSULTAS", "2000"))
PRESUPUESTO_MAX_EUR = float(env("PRESUPUESTO_MAX_EUR", "5.00"))
COSTE_CONSULTA_EUR = float(env("COSTE_CONSULTA_EUR", "0.0025"))
GOOGLE_PLACES_API_KEY = env("GOOGLE_PLACES_API_KEY")
GOOGLE_MAX_QUERIES = int(env("GOOGLE_MAX_QUERIES", "0"))
MAX_WORKERS = int(env("MAX_WORKERS", "2"))
PAUSA_MIN, PAUSA_MAX = float(env("PAUSA_MIN", "2")), float(env("PAUSA_MAX", "4"))
MAX_WEBS = int(env("MAX_WEBS", "3000"))
AGENTE = env("USER_AGENT", "piloto-alicante/1.0 (prospeccion B2B con fuentes publicas)")

DB_LEADS = BASE / "leads_alicante.db"
DB_CACHE = BASE / "cache_operadores.db"
EXCEL = BASE / "leads_alicante_o2.xlsx"
ROBINSON = BASE / "exclusiones_robinson.csv"

log = logging.getLogger("piloto")


def configurar_log():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")


def ahora():
    return datetime.now().isoformat(timespec="seconds")


def conectar(ruta):
    con = sqlite3.connect(ruta, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def abrir_leads():
    con = conectar(DB_LEADS)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS leads (
        fuente TEXT PRIMARY KEY, nombre TEXT, telefono TEXT, web TEXT, municipio TEXT, sector TEXT,
        fecha TEXT, cif_nif TEXT, email TEXT, web_estado TEXT DEFAULT 'pendiente', web_fecha TEXT
    );
    CREATE TABLE IF NOT EXISTS fases (fase TEXT PRIMARY KEY, fecha TEXT);
    """)
    return con


def abrir_cache():
    con = conectar(DB_CACHE)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS hlr (
        msisdn TEXT PRIMARY KEY, query_status TEXT, error_code TEXT, extra TEXT, mccmnc TEXT, is_ported INTEGER,
        original_network_name TEXT, ported_network_name TEXT, operador_actual TEXT, cost REAL, fecha TEXT
    );
    CREATE TABLE IF NOT EXISTS gasto (id INTEGER PRIMARY KEY CHECK (id = 1), consultas INTEGER, coste REAL);
    INSERT OR IGNORE INTO gasto VALUES (1, 0, 0);
    """)
    con.commit()
    return con


# --------------------------------------------------------------------------- documentos y teléfonos

CIF_RE = re.compile(r"\b([ABCDEFGHJKLMNPQRSUVW])[-\s.]?(\d{7})[-\s.]?([0-9A-J])\b")
NIF_RE = re.compile(r"\b(\d{8})[-\s.]?([A-Z])\b")
NIE_RE = re.compile(r"\b([XYZ])[-\s.]?(\d{7})[-\s.]?([A-Z])\b")
LETRAS_NIF = "TRWAGMYFPDXBNJZSQVHLCKE"


def cif_valido(letra, digitos, control):
    pares = sum(int(d) for d in digitos[1::2])
    impares = sum(sum(divmod(int(d) * 2, 10)) for d in digitos[0::2])
    d = (10 - (pares + impares) % 10) % 10
    if letra in "ABEH":
        return control == str(d)
    if letra in "KPQSNW":
        return control == "JABCDEFGHI"[d]
    return control in (str(d), "JABCDEFGHI"[d])


def buscar_documento(texto):
    """Primer CIF, NIF o NIE válido (con su dígito de control) en el texto, normalizado, o ''."""
    t = texto.upper()
    for m in CIF_RE.finditer(t):
        letra, dig, ctrl = m.groups()
        if letra not in "KLM" and cif_valido(letra, dig, ctrl):
            return f"{letra}{dig}{ctrl}"
    for m in NIE_RE.finditer(t):
        letra, dig, ctrl = m.groups()
        if LETRAS_NIF[int(str("XYZ".index(letra)) + dig) % 23] == ctrl:
            return f"{letra}{dig}{ctrl}"
    for m in NIF_RE.finditer(t):
        dig, ctrl = m.groups()
        if LETRAS_NIF[int(dig) % 23] == ctrl:
            return f"{dig}{ctrl}"
    return ""


def tipo_documento(doc):
    if not doc:
        return "Sin documento"
    return "CIF - Empresa" if doc[0] in "ABCDEFGHJNPQRSUVW" else "NIF/NIE - Autónomo"


def e164(telefono):
    """Teléfono español a +34XXXXXXXXX (fijos 8/9 y móviles 6/7), o ''."""
    d = re.sub(r"\D", "", str(telefono or ""))
    if d.startswith("0034"):
        d = d[4:]
    elif d.startswith("34") and len(d) == 11:
        d = d[2:]
    return f"+34{d}" if len(d) == 9 and d[0] in "6789" else ""
PY_CONFIG
cat > scraper_alicante.py <<'PY_SCRAPER_ALICANTE'
"""Fase 1 (captación en fuentes públicas) y fase 2 (CIF/NIF y email en la web de cada negocio).

Fase 1: OpenStreetMap (Overpass API, datos ODbL) para toda la provincia de Alicante; Google Places opcional.
Fase 2: solo requests + BeautifulSoup, 2 hilos, pausa de 2-4 s, robots.txt respetado. Una web que responde 403/429
por la fibra se marca como 'bloqueada' y pasa al nivel 2 (movil.py: un intento por el móvil de la granja)."""
import random
import re
import threading
import time
import urllib.parse
import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor

import requests
from bs4 import BeautifulSoup

import config as C

# Servidores públicos de Overpass: si uno está saturado (502/504/429) se prueba el siguiente, con reintentos.
OVERPASS = [u.strip() for u in C.env("OVERPASS_URLS", "https://overpass-api.de/api/interpreter,"
            "https://overpass.kumi.systems/api/interpreter,https://overpass.private.coffee/api/interpreter,"
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter").split(",") if u.strip()]
AMENITY = "restaurant|cafe|bar|pharmacy|dentist|clinic|doctors|veterinary|car_rental|car_wash|fuel|driving_school|language_school|childcare"
QUERY = f"""[out:json][timeout:600];
area["ISO3166-2"="ES-A"]->.a;
(
  nwr(area.a)["name"]["shop"][~"^(phone|contact:phone|website|contact:website)$"~"."];
  nwr(area.a)["name"]["office"][~"^(phone|contact:phone|website|contact:website)$"~"."];
  nwr(area.a)["name"]["craft"][~"^(phone|contact:phone|website|contact:website)$"~"."];
  nwr(area.a)["name"]["amenity"~"^({AMENITY})$"][~"^(phone|contact:phone|website|contact:website)$"~"."];
);
out center tags;"""

EMAIL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+-]*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
TEL_RE = re.compile(r"(?<![\d+])(?:(?:\+|00)?34[\s.\-]?)?([6789](?:[\s.\-]?\d){8})(?!\d)")
PRIORIDAD_EMAIL = ("info", "contacto", "administracion", "comercial", "hola", "oficina", "ventas")
FALSOS = ("example.", "sentry", "wixpress", "domain.", "dominio.", "@2x", "jquery", "wordpress", "tuempresa", "email.com")
EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js", ".ico", ".pdf")
ENLACES = ("aviso", "legal", "contact", "privacidad", "quienes", "empresa")


def _sesion():
    s = requests.Session()
    s.headers.update({"User-Agent": C.AGENTE, "Accept-Language": "es-ES,es;q=0.9"})
    return s


# --------------------------------------------------------------------------- fase 1

def _web(t):
    w = (t.get("website") or t.get("contact:website") or "").strip()
    if w and not w.startswith(("http://", "https://")):
        w = "https://" + w
    return w


def captar_osm(con):
    C.log.info("Fase 1: consultando OpenStreetMap (provincia de Alicante)…")
    r, ultimo = None, None
    for ronda in range(3):
        for url in OVERPASS:
            try:
                r = requests.post(url, data={"data": QUERY}, headers={"User-Agent": C.AGENTE}, timeout=700)
                if r.status_code == 200 and r.headers.get("Content-Type", "").startswith("application/json"):
                    break
                ultimo = f"{url.split('/')[2]}: HTTP {r.status_code}"
            except requests.RequestException as e:
                ultimo = f"{url.split('/')[2]}: {type(e).__name__}"
            C.log.warning("  Overpass no disponible (%s); probando otro servidor", ultimo)
            r = None
            time.sleep(10)
        if r is not None:
            break
        C.log.info("  Ningún servidor Overpass respondió; nuevo intento en %d s", 60 * (ronda + 1))
        time.sleep(60 * (ronda + 1))
    if r is None:
        raise requests.ConnectionError(f"Overpass no disponible ({ultimo})")
    n = 0
    fecha = C.ahora()
    for e in r.json().get("elements", []):
        t = e.get("tags", {})
        tel = (t.get("phone") or t.get("contact:phone") or t.get("contact:mobile") or "").split(";")[0].strip()
        web = _web(t)
        sector = next((f"{k}={t[k]}" for k in ("shop", "office", "craft", "amenity") if t.get(k)), "")
        fuente = f"OpenStreetMap (ODbL) https://www.openstreetmap.org/{e['type']}/{e['id']}"
        n += con.execute("INSERT OR IGNORE INTO leads (fuente, nombre, telefono, web, municipio, sector, fecha, web_estado) "
                         "VALUES (?,?,?,?,?,?,?,?)",
                         (fuente, t.get("name"), tel, web, t.get("addr:city", ""), sector, fecha,
                          "pendiente" if web else "sin_web")).rowcount
    con.commit()
    C.log.info("Fase 1: %d negocios nuevos de OpenStreetMap", n)
    return n


def captar_google(con):
    """Opcional: Google Places (New) Text Search. Solo si hay clave y GOOGLE_MAX_QUERIES > 0 (tiene coste)."""
    if not C.GOOGLE_PLACES_API_KEY or C.GOOGLE_MAX_QUERIES <= 0:
        return 0
    municipios = [m.strip() for m in C.env("MUNICIPIOS").split(",") if m.strip()]
    sectores = [s.strip() for s in C.env("SECTORES_GOOGLE").split(",") if s.strip()]
    cab = {"X-Goog-Api-Key": C.GOOGLE_PLACES_API_KEY, "Content-Type": "application/json",
           "X-Goog-FieldMask": "places.displayName,places.nationalPhoneNumber,places.websiteUri,places.formattedAddress,"
                               "places.primaryType,places.googleMapsUri"}
    hechas = n = 0
    for muni in municipios:
        for sector in sectores:
            if hechas >= C.GOOGLE_MAX_QUERIES:
                return n
            r = requests.post("https://places.googleapis.com/v1/places:searchText", headers=cab, timeout=30,
                              json={"textQuery": f"{sector} en {muni}, Alicante", "languageCode": "es"})
            hechas += 1
            if r.status_code != 200:
                C.log.warning("Google Places %s: HTTP %s", muni, r.status_code)
                continue
            for p in r.json().get("places", []):
                web = p.get("websiteUri", "")
                n += con.execute("INSERT OR IGNORE INTO leads (fuente, nombre, telefono, web, municipio, sector, fecha, web_estado) "
                                 "VALUES (?,?,?,?,?,?,?,?)",
                                 (f"Google Places {p.get('googleMapsUri', '')}", (p.get("displayName") or {}).get("text"),
                                  p.get("nationalPhoneNumber", ""), web, muni, p.get("primaryType", sector), C.ahora(),
                                  "pendiente" if web else "sin_web")).rowcount
            con.commit()
            time.sleep(1)
    C.log.info("Fase 1: %d negocios nuevos de Google Places", n)
    return n


# --------------------------------------------------------------------------- fase 2

_robots, _cerrojo = {}, threading.Lock()


def _permitido(sesion, url):
    p = urllib.parse.urlsplit(url)
    base = f"{p.scheme}://{p.netloc}"
    clave = (base, getattr(sesion, "movil", False))  # el robots.txt leído por el móvil puede diferir del de la fibra
    with _cerrojo:
        rp = _robots.get(clave)
    if rp is None:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = sesion.get(base + "/robots.txt", timeout=10)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except requests.RequestException:
            rp.parse([])
        with _cerrojo:
            _robots[clave] = rp
    return rp.can_fetch(C.AGENTE, url)


def _emails(html, dominio):
    texto = re.sub(r"\s*[\[\(]\s*(?:at|arroba)\s*[\]\)]\s*", "@", html, flags=re.I)
    vistos = []
    for e in re.findall(r"mailto:([^\"'>?\s]+)", texto, re.I) + EMAIL_RE.findall(texto):
        e = urllib.parse.unquote(e).strip(".").lower()
        if e.endswith(EXT) or any(f in e for f in FALSOS) or e in vistos:
            continue
        vistos.append(e)

    def orden(e):
        usuario, _, dom = e.partition("@")
        propio = dominio and (dom == dominio or dom.endswith("." + dominio))
        return (0 if propio else 1, PRIORIDAD_EMAIL.index(usuario) if usuario in PRIORIDAD_EMAIL else len(PRIORIDAD_EMAIL))
    return sorted(vistos, key=orden)


def _telefono(html):
    for m in TEL_RE.findall(re.sub(r"<[^>]+>", " ", html)):
        return re.sub(r"\D", "", m)
    return ""


def _get(sesion, url):
    """(html, estado): estado ok | bloqueada (403/429, se respeta) | robots | error."""
    if not _permitido(sesion, url):
        return None, "robots"
    time.sleep(random.uniform(C.PAUSA_MIN, C.PAUSA_MAX))
    try:
        r = sesion.get(url, timeout=15)
    except (requests.RequestException, ValueError):
        return None, "error"
    if r.status_code in (403, 429):
        return None, "bloqueada"
    if r.status_code != 200 or "html" not in r.headers.get("Content-Type", "html"):
        return None, "error"
    return r.text[:2_000_000], "ok"


def enriquecer_uno(fila, sesion=None):
    sesion = sesion or _sesion()
    web = fila["web"]
    html, estado = _get(sesion, web)
    if html is None and web.startswith("https://"):
        html, estado = _get(sesion, "http://" + web[len("https://"):]) if estado == "error" else (None, estado)
    if html is None:
        return fila["fuente"], {"web_estado": estado}
    dominio = (urllib.parse.urlsplit(web).hostname or "").removeprefix("www.")
    paginas = [html]
    try:
        sopa = BeautifulSoup(html, "html.parser")
        enlaces = []
        for a in sopa.find_all("a", href=True):
            href, txt = a["href"].strip(), a.get_text(" ", strip=True).lower()
            if any(k in (href.lower() + " " + txt) for k in ENLACES):
                url = urllib.parse.urljoin(web + "/", href)
                if (urllib.parse.urlsplit(url).hostname or "").removeprefix("www.") == dominio and not url.lower().endswith(EXT):
                    enlaces.append(url)
        # Primero el aviso legal (donde suele estar el CIF), después contacto: como máximo una página más.
        enlaces.sort(key=lambda u: 0 if ("aviso" in u.lower() or "legal" in u.lower()) else 1)
        if enlaces:
            extra, _ = _get(sesion, enlaces[0])
            if extra:
                paginas.append(extra)
    except Exception:  # una web rara no debe parar el lote
        pass
    texto = "\n".join(paginas)
    plano = BeautifulSoup(texto, "html.parser").get_text(" ")
    mails = _emails(texto, dominio)
    return fila["fuente"], {"web_estado": "ok", "cif_nif": C.buscar_documento(plano), "email": mails[0] if mails else "",
                            "telefono_web": _telefono(texto)}


def enriquecer(con):
    filas = con.execute("SELECT fuente, web FROM leads WHERE web_estado='pendiente' LIMIT ?", (C.MAX_WEBS,)).fetchall()
    C.log.info("Fase 2: %d webs por revisar (2 hilos, pausa %.0f-%.0f s)", len(filas), C.PAUSA_MIN, C.PAUSA_MAX)
    hechas = 0
    with ThreadPoolExecutor(max_workers=C.MAX_WORKERS) as ex:
        for fuente, r in ex.map(lambda f: _seguro(f), filas):
            con.execute("UPDATE leads SET web_estado=?, cif_nif=COALESCE(NULLIF(?, ''), cif_nif), email=COALESCE(NULLIF(?, ''), email), "
                        "telefono=CASE WHEN COALESCE(telefono, '')='' THEN ? ELSE telefono END, web_fecha=? WHERE fuente=?",
                        (r["web_estado"], r.get("cif_nif", ""), r.get("email", ""), r.get("telefono_web", ""), C.ahora(), fuente))
            con.commit()
            hechas += 1
            if hechas % 25 == 0:
                C.log.info("Fase 2: %d/%d webs revisadas", hechas, len(filas))
    C.log.info("Fase 2 terminada: %d webs revisadas", hechas)


def _seguro(fila):
    try:
        return enriquecer_uno(fila)
    except Exception as e:
        C.log.warning("  %s: error inesperado (%s)", fila["web"], type(e).__name__)
        return fila["fuente"], {"web_estado": "error"}
PY_SCRAPER_ALICANTE
cat > hlr_client.py <<'PY_HLR_CLIENT'
"""Fase 3: operador actual de cada teléfono con hlr-lookups.com (/mnp-lookup), con caché y freno de presupuesto.

Nunca se paga dos veces por el mismo número (caché en cache_operadores.db). Antes de CADA llamada se comprueba el
gasto acumulado: al llegar a MAX_API_CONSULTAS o a PRESUPUESTO_MAX_EUR no se hace ninguna llamada más."""
import time

import requests

import config as C


class PresupuestoAgotado(Exception):
    pass


def gasto(cache):
    r = cache.execute("SELECT consultas, coste FROM gasto WHERE id=1").fetchone()
    return r["consultas"], r["coste"]


def _comprobar(cache):
    consultas, coste = gasto(cache)
    if consultas >= C.MAX_API_CONSULTAS or coste + C.COSTE_CONSULTA_EUR > C.PRESUPUESTO_MAX_EUR + 1e-9:
        raise PresupuestoAgotado(f"{consultas} consultas, {coste:.4f} €")


def parsear(d):
    ok = d.get("query_status") == "OK" and d.get("error_code") is None
    ported = bool(d.get("is_ported"))
    operador = d.get("ported_network_name") if ported and d.get("ported_network_name") else d.get("original_network_name")
    try:
        coste = float(d.get("cost")) if d.get("cost") is not None else C.COSTE_CONSULTA_EUR
    except (TypeError, ValueError):
        coste = C.COSTE_CONSULTA_EUR
    return {"query_status": d.get("query_status"), "error_code": None if d.get("error_code") is None else str(d.get("error_code")),
            "extra": d.get("extra"), "mccmnc": d.get("mccmnc"), "is_ported": int(ported),
            "original_network_name": d.get("original_network_name"), "ported_network_name": d.get("ported_network_name"),
            "operador_actual": operador if ok else None, "cost": coste}


def consultar(cache, msisdn, sesion=None):
    _comprobar(cache)
    sesion = sesion or requests
    r = sesion.post(C.HLR_URL, json={"msisdn": msisdn}, auth=(C.HLR_API_KEY, C.HLR_API_SECRET), timeout=30,
                    headers={"Content-Type": "application/json", "Accept": "application/json"})
    if r.status_code in (401, 403):
        raise SystemExit(f"hlr-lookups rechaza las credenciales (HTTP {r.status_code}). Revisa HLR_API_KEY / HLR_API_SECRET en .env")
    if r.status_code == 402:
        raise PresupuestoAgotado("la cuenta de hlr-lookups no tiene saldo (HTTP 402)")
    try:
        datos = r.json()
    except ValueError:
        datos = {}
    fila = parsear(datos) if r.status_code == 200 else {"query_status": f"HTTP {r.status_code}", "error_code": str(r.status_code),
                                                        "extra": None, "mccmnc": None, "is_ported": 0, "original_network_name": None,
                                                        "ported_network_name": None, "operador_actual": None,
                                                        "cost": C.COSTE_CONSULTA_EUR}
    # Respuesta recibida = consulta que puede cobrarse: se apunta siempre (criterio conservador).
    cache.execute("INSERT OR REPLACE INTO hlr VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (msisdn, fila["query_status"], fila["error_code"], fila["extra"], fila["mccmnc"], fila["is_ported"],
                   fila["original_network_name"], fila["ported_network_name"], fila["operador_actual"], fila["cost"], C.ahora()))
    cache.execute("UPDATE gasto SET consultas=consultas+1, coste=coste+? WHERE id=1", (fila["cost"],))
    cache.commit()
    return fila


def verificar(leads, cache, sesion=None, pausa=0.3):
    # Primero los números de negocios con CIF/NIF o email (los más trabajables): así el presupuesto rinde más.
    numeros, vistos = [], set()
    for (t,) in leads.execute("SELECT telefono FROM leads ORDER BY (COALESCE(cif_nif,'')<>'') + (COALESCE(email,'')<>'') DESC, fuente"):
        if (n := C.e164(t)) and n not in vistos:
            vistos.add(n)
            numeros.append(n)
    hechos = {r[0] for r in cache.execute("SELECT msisdn FROM hlr")}
    pendientes = [n for n in numeros if n not in hechos]
    C.log.info("Fase 3: %d teléfonos únicos, %d ya en caché, %d por consultar", len(numeros), len(numeros) - len(pendientes), len(pendientes))
    sesion = sesion or requests.Session()
    for i, n in enumerate(pendientes, start=1):
        try:
            fila = consultar(cache, n, sesion)
        except PresupuestoAgotado as e:
            C.log.info("Fase 3: FRENO DE PRESUPUESTO (%s). No se hacen más consultas.", e)
            break
        except requests.RequestException as e:
            C.log.warning("  %s: sin respuesta de hlr-lookups (%s); se reintentará en la próxima ejecución", n[:6] + "…", type(e).__name__)
            continue
        if i % 50 == 0:
            c, g = gasto(cache)
            C.log.info("Fase 3: %d consultas, %.4f € gastados", c, g)
        if fila["query_status"] != "OK":
            C.log.warning("  consulta sin resultado (%s)", fila["query_status"])
        time.sleep(pausa)
    c, g = gasto(cache)
    C.log.info("Fase 3 terminada: %d consultas acumuladas, %.4f € gastados (tope %d / %.2f €)", c, g, C.MAX_API_CONSULTAS, C.PRESUPUESTO_MAX_EUR)
PY_HLR_CLIENT
cat > exportar_excel.py <<'PY_EXPORTAR_EXCEL'
"""Fase 4: Excel leads_alicante_o2.xlsx con dos pestañas según el operador actual verificado.

Target_O2_Competencia: operador que NO es del grupo Telefónica (Movistar, O2, Tuenti).
Target_Orange_Telefonica_O2: operador del grupo Telefónica (para la contraoferta de Orange).
Se quitan los teléfonos y emails de exclusiones_robinson.csv si existe."""
import csv
import re

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

import config as C

GRUPO_TELEFONICA = ("TELEFONICA", "TELEFÓNICA", "MOVISTAR", "O2", "TUENTI")
MCCMNC_TELEFONICA = {"21405", "21407", "21432", "21438"}
MARCAS = [("TELEFONICA", "Movistar / O2"), ("TELEFÓNICA", "Movistar / O2"), ("MOVISTAR", "Movistar / O2"), ("TUENTI", "Tuenti (Movistar)"),
          ("FRANCE TELECOM", "Orange"), ("ORANGE", "Orange"), ("JAZZ", "Orange (Jazztel)"), ("VODAFONE", "Vodafone"), ("ONO", "Vodafone (Ono)"),
          ("XFERA", "MásMóvil / Yoigo"), ("MASMOVIL", "MásMóvil / Yoigo"), ("MÁSMÓVIL", "MásMóvil / Yoigo"), ("YOIGO", "MásMóvil / Yoigo"),
          ("PEPEPHONE", "Pepephone"), ("DIGI", "Digi"), ("LOWI", "Lowi (Vodafone)"), ("SIMYO", "Simyo (Orange)"), ("EUSKALTEL", "Euskaltel"),
          ("AVATEL", "Avatel"), ("FINETWORK", "Finetwork"), ("LYCAMOBILE", "Lycamobile"), ("LEBARA", "Lebara")]
COLUMNAS = ["nombre_empresa", "tipo_documento", "cif_nif", "telefono", "tipo_linea", "email", "web", "municipio", "sector",
            "operador_actual", "operador_comercial", "es_portado", "fuente_dato", "fecha_extraccion"]


def es_telefonica(operador, mccmnc):
    o = (operador or "").upper()
    return str(mccmnc or "") in MCCMNC_TELEFONICA or any(re.search(rf"\b{re.escape(k)}\b", o) for k in GRUPO_TELEFONICA)


def marca(operador):
    o = (operador or "").upper()
    return next((m for k, m in MARCAS if k in o), operador or "")


def exclusiones():
    tels, mails = set(), set()
    if not C.ROBINSON.exists():
        return tels, mails
    with open(C.ROBINSON, encoding="utf-8-sig", newline="") as f:
        muestra = f.readline()
        f.seek(0)
        for fila in csv.reader(f, delimiter=";" if ";" in muestra else ","):
            for celda in fila:
                celda = celda.strip().lower()
                if "@" in celda:
                    mails.add(celda)
                elif (n := C.e164(celda)):
                    tels.add(n)
    return tels, mails


def filas(leads, cache):
    hlr = {r["msisdn"]: r for r in cache.execute("SELECT * FROM hlr WHERE operador_actual IS NOT NULL")}
    tels_ex, mails_ex = exclusiones()
    competencia, telefonica, excluidos = [], [], 0
    for l in leads.execute("SELECT * FROM leads ORDER BY municipio, nombre"):
        n = C.e164(l["telefono"])
        h = hlr.get(n)
        if not h:
            continue
        if n in tels_ex or (l["email"] or "").lower() in mails_ex:
            excluidos += 1
            continue
        fila = [l["nombre"], C.tipo_documento(l["cif_nif"]), l["cif_nif"] or "", n,
                "Móvil" if (h["extra"] or "").upper() == "MOBILE" else "Fijo" if (h["extra"] or "").upper() == "LANDLINE" else (h["extra"] or ""),
                l["email"] or "", l["web"] or "", l["municipio"] or "", l["sector"] or "", h["operador_actual"], marca(h["operador_actual"]),
                "SÍ" if h["is_ported"] else "NO", l["fuente"], (l["fecha"] or "")[:10]]
        (telefonica if es_telefonica(h["operador_actual"], h["mccmnc"]) else competencia).append(fila)
    return competencia, telefonica, excluidos


def _hoja(ws, datos):
    ws.append(COLUMNAS)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="0B1F3A")
        c.alignment = Alignment(vertical="center")
    for f in datos:
        ws.append(f)
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    for col, ancho in zip("ABCDEFGHIJKLMN", (34, 18, 12, 14, 9, 30, 30, 18, 22, 28, 18, 10, 60, 12)):
        ws.column_dimensions[col].width = ancho


def exportar(leads=None, cache=None):
    leads = leads or C.abrir_leads()
    cache = cache or C.abrir_cache()
    competencia, telefonica, excluidos = filas(leads, cache)
    wb = Workbook()
    ws = wb.active
    ws.title = "Target_O2_Competencia"
    _hoja(ws, competencia)
    _hoja(wb.create_sheet("Target_Orange_Telefonica_O2"), telefonica)
    wb.save(C.EXCEL)
    C.log.info("Excel: %s · O2 (competencia) %d · Orange (grupo Telefónica) %d · excluidos por Robinson %d",
               C.EXCEL.name, len(competencia), len(telefonica), excluidos)
    return len(competencia), len(telefonica), excluidos


if __name__ == "__main__":
    C.configurar_log()
    exportar()
PY_EXPORTAR_EXCEL
cat > main.py <<'PY_MAIN'
"""Piloto de captación B2B en la provincia de Alicante: fuentes públicas -> web -> operador (HLR) -> Excel.

Se puede interrumpir y relanzar: cada empresa y cada consulta se guardan al momento y no se repiten."""
import sys

import requests

import config as C
import exportar_excel
import hlr_client
import movil
import scraper_alicante as S


def main():
    C.configurar_log()
    leads, cache = C.abrir_leads(), C.abrir_cache()
    if not C.HLR_API_KEY or not C.HLR_API_SECRET:
        C.log.error("Faltan HLR_API_KEY / HLR_API_SECRET en .env")
        return 2
    if not leads.execute("SELECT 1 FROM fases WHERE fase='captacion'").fetchone():
        try:
            S.captar_osm(leads)
            S.captar_google(leads)
        except requests.RequestException as e:
            C.log.error("Fase 1: no se pudo consultar la fuente (%s). Vuelve a lanzar el piloto más tarde.", e)
            return 1
        leads.execute("INSERT OR REPLACE INTO fases VALUES ('captacion', ?)", (C.ahora(),))
        leads.commit()
    else:
        C.log.info("Fase 1 ya hecha: %d negocios en la base", leads.execute("SELECT COUNT(*) FROM leads").fetchone()[0])
    S.enriquecer(leads)
    movil.rescatar(leads, S.enriquecer_uno)
    hlr_client.verificar(leads, cache)
    exportar_excel.exportar(leads, cache)
    C.log.info("PILOTO TERMINADO")
    return 0


if __name__ == "__main__":
    sys.exit(main())
PY_MAIN
cat > movil.py <<'PY_MOVIL'
"""Nivel 2: rescate por el móvil de la granja de las webs que bloquean la fibra (403/429).

- Usa el 3proxy del móvil (MOVIL_ID) con sus credenciales de la granja y SIEMPRE dentro del cerrojo compartido de la
  granja (granja_lock.en_uso): si el móvil está rotando o en uso exclusivo, espera y no interfiere.
- Tras cada web rescatada pide la rotación de IP a la API local de la granja (/rotate/<id>), que aplica su propio
  cerrojo exclusivo y su mínimo de 10 s entre rotaciones.
- Máximo MAX_RESCATES_DIA webs al día. robots.txt se consulta también por el móvil y se respeta.
- Nunca usa ADB/USB: solo el proxy y la API HTTP de la granja."""
import sys
import time
from datetime import date

import requests

import config as C

MOVIL_ID = C.env("MOVIL_ID", "modem_2_3")
GRANJA_DIR = C.env("GRANJA_DIR", "/opt/proxi-granja")
GRANJA_API = C.env("GRANJA_API", "http://127.0.0.1:5000").rstrip("/")
MAX_RESCATES_DIA = int(C.env("MAX_RESCATES_DIA", "150"))


def _granja():
    """(granja_lock, salida_de) del código de la granja instalado en el HP, o None si no está disponible."""
    if GRANJA_DIR not in sys.path:
        sys.path.insert(0, GRANJA_DIR)
    try:
        import granja_lock
        import http_worker
        return granja_lock, http_worker.salida_de
    except Exception as e:  # sin granja (o sin permisos): el rescate queda desactivado
        C.log.warning("Nivel 2 desactivado: no se pudo cargar el código de la granja en %s (%s)", GRANJA_DIR, type(e).__name__)
        return None


class SesionMovil(requests.Session):
    """Sesión requests por el 3proxy del móvil; cada petición va dentro del cerrojo compartido de la granja."""

    def __init__(self, lock, mid, proxy, auth):
        super().__init__()
        self.lock, self.mid = lock, mid
        usuario, clave = auth.split(":", 1)
        host = proxy.split("://", 1)[1]
        url = f"http://{requests.utils.quote(usuario, safe='')}:{requests.utils.quote(clave, safe='')}@{host}"
        self.proxies = {"http": url, "https": url}
        self.headers.update({"User-Agent": C.AGENTE, "Accept-Language": "es-ES,es;q=0.9"})
        self.movil = True

    def request(self, *args, **kwargs):
        for _ in range(60):  # hasta ~2 min esperando a que termine una rotación en curso
            try:
                with self.lock.en_uso(self.mid):
                    return super().request(*args, **kwargs)
            except self.lock.Rotando:
                time.sleep(2)
        raise requests.ConnectionError(f"{self.mid}: el móvil sigue rotando")


def rotar(sesion_http=requests):
    for intento in range(6):
        try:
            r = sesion_http.get(f"{GRANJA_API}/rotate/{MOVIL_ID}", timeout=60)
        except requests.RequestException as e:
            C.log.warning("  rotación: la API de la granja no responde (%s)", type(e).__name__)
            return False
        if r.status_code == 200:
            return True
        if r.status_code in (409, 429):  # rotación en curso o menos de 10 s desde la anterior
            time.sleep(12)
            continue
        C.log.warning("  rotación: HTTP %s %s", r.status_code, r.text[:120])
        return False
    return False


def hechos_hoy(con):
    r = con.execute("SELECT n FROM rescates WHERE dia=?", (date.today().isoformat(),)).fetchone()
    return r[0] if r else 0


def rescatar(con, enriquecer_uno, granja=None, rotador=rotar):
    con.execute("CREATE TABLE IF NOT EXISTS rescates (dia TEXT PRIMARY KEY, n INTEGER)")
    pendientes = con.execute("SELECT fuente, web FROM leads WHERE web_estado='bloqueada' ORDER BY fuente").fetchall()
    if not pendientes:
        return 0
    granja = granja or _granja()
    if not granja:
        return 0
    lock, salida_de = granja
    salida = salida_de(MOVIL_ID)
    if not salida:
        C.log.warning("Nivel 2: %s no está en el inventario de la granja o no tiene credenciales", MOVIL_ID)
        return 0
    cupo = MAX_RESCATES_DIA - hechos_hoy(con)
    C.log.info("Nivel 2: %d webs bloqueadas por la fibra; cupo de hoy %d (máx. %d/día) por %s", len(pendientes), max(cupo, 0),
               MAX_RESCATES_DIA, MOVIL_ID)
    n = 0
    for fila in pendientes[:max(cupo, 0)]:
        sesion = SesionMovil(lock, MOVIL_ID, *salida)
        try:
            fuente, r = enriquecer_uno(fila, sesion=sesion)
        except Exception as e:
            fuente, r = fila["fuente"], {"web_estado": "error"}
            C.log.warning("  %s: error por el móvil (%s)", fila["web"], type(e).__name__)
        estado = {"ok": "ok_movil", "bloqueada": "bloqueada_movil"}.get(r["web_estado"], r["web_estado"] + "_movil")
        con.execute("UPDATE leads SET web_estado=?, cif_nif=COALESCE(NULLIF(?, ''), cif_nif), email=COALESCE(NULLIF(?, ''), email), "
                    "telefono=CASE WHEN COALESCE(telefono, '')='' THEN ? ELSE telefono END, web_fecha=? WHERE fuente=?",
                    (estado, r.get("cif_nif", ""), r.get("email", ""), r.get("telefono_web", ""), C.ahora(), fuente))
        con.execute("INSERT INTO rescates VALUES (?, 1) ON CONFLICT(dia) DO UPDATE SET n=n+1", (date.today().isoformat(),))
        con.commit()
        n += 1
        C.log.info("  [%d] %s por el móvil: %s", n, fila["web"], estado)
        rotador()
    C.log.info("Nivel 2: %d webs rescatadas hoy por el móvil (%d en total hoy)", n, hechos_hoy(con))
    return n
PY_MOVIL
if [ ! -f .env ]; then
  read -rp "HLR_API_KEY: " HLR_K
  read -rsp "HLR_API_SECRET (no se muestra al escribir): " HLR_S; echo
  umask 077
  cat > .env <<ENVF
HLR_API_KEY=$HLR_K
HLR_API_SECRET=$HLR_S
HLR_URL=https://www.hlr-lookups.com/api/v2/mnp-lookup
MAX_API_CONSULTAS=2000
PRESUPUESTO_MAX_EUR=5.00
COSTE_CONSULTA_EUR=0.0025
# Opcional (de pago): si se rellena y GOOGLE_MAX_QUERIES > 0, añade negocios de Google Places
GOOGLE_PLACES_API_KEY=
GOOGLE_MAX_QUERIES=0
MUNICIPIOS=Alicante,Elche,Torrevieja,Orihuela,Benidorm,Alcoy,Elda,San Vicente del Raspeig,Denia,Villena,Petrer,Santa Pola
SECTORES_GOOGLE=asesoría,inmobiliaria,taller,clínica dental,restaurante
MAX_WORKERS=2
PAUSA_MIN=2
PAUSA_MAX=4
MAX_WEBS=3000
# Nivel 2: rescate por el móvil de la granja (solo webs que bloquean la fibra con 403/429)
MOVIL_ID=modem_2_3
GRANJA_DIR=/opt/proxi-granja
GRANJA_API=http://127.0.0.1:5000
MAX_RESCATES_DIA=150
ENVF
  unset HLR_K HLR_S
fi
chmod 600 .env
echo "Instalando el entorno virtual (solo en $DIR)…"
python3 -m venv venv
venv/bin/pip install -q --disable-pip-version-check -r requirements.txt
if tmux has-session -t piloto 2>/dev/null; then
  echo "Ya hay un piloto corriendo (sesión tmux 'piloto'). No se lanza otro."
else
  tmux new -d -s piloto "cd '$DIR' && nice -n 15 ionice -c 3 venv/bin/python main.py >> piloto.log 2>&1"
  echo "Piloto lanzado en segundo plano (tmux 'piloto', nice 15, ionice idle)."
fi
cat <<'FIN'

== Comandos útiles ==
1) Progreso en directo (salir con Ctrl+c, no lo para):
   tail -f ~/piloto-o2-alicante/piloto.log
2) Gasto acumulado en hlr-lookups:
   ~/piloto-o2-alicante/venv/bin/python -c "import sqlite3;c=sqlite3.connect('$HOME/piloto-o2-alicante/cache_operadores.db');print('consultas %d · gasto %.4f EUR' % c.execute('select consultas,coste from gasto').fetchone())"
3) Descargar el Excel (en PowerShell del PC, cuando el log diga PILOTO TERMINADO):
   scp cesar@192.168.1.136:~/piloto-o2-alicante/leads_alicante_o2.xlsx "$HOME\Downloads\leads_alicante_o2.xlsx"
FIN
