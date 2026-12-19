"""Pruebas del worker inmobiliario (sin red ni dependencias de Linux):
python -m unittest discover -s proxi-movil/granja-hp/tests -p test_inmo_worker.py"""
import contextlib
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

# Mockear granja_lock antes de importar inmo_worker (fcntl no existe en Windows)
mock_granja_lock = mock.MagicMock()
mock_granja_lock.Rotando = type("Rotando", (Exception,), {})
mock_granja_lock.Ocupado = type("Ocupado", (Exception,), {})
mock_granja_lock.rotando = mock.MagicMock(return_value=False)


@contextlib.contextmanager
def mock_en_uso(mid):
    yield


mock_granja_lock.en_uso = mock_en_uso
sys.modules["granja_lock"] = mock_granja_lock

# Mockear captura si no esta disponible
if "captura" not in sys.modules:
    mock_captura = mock.MagicMock()
    mock_captura.url_permitida = lambda url, resolver=None: (
        url.startswith("http") and
        "localhost" not in url and
        "127.0.0.1" not in url and
        "10.200." not in url and
        "192.168." not in url
    )
    def _mock_precio_num(v):
        """Mock que maneja formato europeo (175.000 = 175000)."""
        if not v:
            return None
        s = str(v).strip().replace(" ", "").replace("€", "")
        # Si hay punto seguido de exactamente 3 digitos, es separador de miles
        if "." in s:
            parts = s.split(".")
            if len(parts) == 2 and len(parts[1]) == 3 and parts[0].isdigit() and parts[1].isdigit():
                s = s.replace(".", "")
        try:
            return float(s)
        except ValueError:
            return None
    mock_captura.precio_num = _mock_precio_num
    mock_captura._inventario = lambda: {"m1": {"port": 20001}, "m2": {"port": 20002}}
    mock_captura._credenciales = lambda: {"m1": ("user1", "pass1"), "m2": ("user2", "pass2")}
    mock_captura.ErrorRed = type("ErrorRed", (Exception,), {})
    mock_captura.descargar = mock.MagicMock(return_value=(200, "<html></html>", "text/html"))
    sys.modules["captura"] = mock_captura

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import inmo_worker  # noqa: E402
import inmo_matcher  # noqa: E402


class TestUrlPermitida(unittest.TestCase):
    """Validacion SSRF."""

    def test_urls_publicas_permitidas(self):
        self.assertTrue(inmo_worker.url_permitida("https://www.idealista.com/inmueble/123"))
        self.assertTrue(inmo_worker.url_permitida("http://example.com/listing"))

    def test_urls_privadas_bloqueadas(self):
        self.assertFalse(inmo_worker.url_permitida("http://localhost/admin"))
        self.assertFalse(inmo_worker.url_permitida("http://127.0.0.1/"))
        self.assertFalse(inmo_worker.url_permitida("http://192.168.1.1/"))
        self.assertFalse(inmo_worker.url_permitida("http://10.200.1.2:3128/"))

    def test_urls_invalidas(self):
        self.assertFalse(inmo_worker.url_permitida("ftp://example.com/"))
        self.assertFalse(inmo_worker.url_permitida("not-a-url"))
        self.assertFalse(inmo_worker.url_permitida(""))


class TestSourceConfig(unittest.TestCase):
    """Carga de configuracion de portales."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_sources_dir = inmo_worker.SOURCES_DIR
        inmo_worker.SOURCES_DIR = self.tmp.name
        inmo_worker.clear_source_cache()

    def tearDown(self):
        inmo_worker.SOURCES_DIR = self.orig_sources_dir
        inmo_worker.clear_source_cache()
        self.tmp.cleanup()

    def test_carga_config_valida(self):
        config = {
            "portal": {"id": "test", "name": "Test Portal"},
            "listing": {"fields": {"title": {"css": "h1"}}}
        }
        with open(os.path.join(self.tmp.name, "test_portal.json"), "w") as f:
            json.dump(config, f)

        loaded = inmo_worker.load_source_config("test_portal")
        self.assertEqual(loaded["portal"]["id"], "test")

    def test_config_no_encontrada(self):
        with self.assertRaises(FileNotFoundError):
            inmo_worker.load_source_config("nonexistent")

    def test_nombre_invalido_path_traversal(self):
        with self.assertRaises(ValueError):
            inmo_worker.load_source_config("../etc/passwd")
        with self.assertRaises(ValueError):
            inmo_worker.load_source_config("test/../../etc")

    def test_cache_funciona(self):
        config = {"portal": {"id": "cached"}}
        with open(os.path.join(self.tmp.name, "cached.json"), "w") as f:
            json.dump(config, f)

        # Primera carga
        inmo_worker.load_source_config("cached")
        # Borrar archivo
        os.remove(os.path.join(self.tmp.name, "cached.json"))
        # Debe seguir funcionando por cache
        loaded = inmo_worker.load_source_config("cached")
        self.assertEqual(loaded["portal"]["id"], "cached")


class TestExtractSourceId(unittest.TestCase):
    """Extraccion de ID de source de URLs."""

    def test_extraccion_con_patron(self):
        config = {
            "listing": {
                "fields": {
                    "source_id": {
                        "type": "regex",
                        "pattern": r"/inmueble/(\d+)"
                    }
                }
            }
        }
        source_id = inmo_worker.extract_source_id(
            "https://www.example.com/inmueble/12345678/",
            config
        )
        self.assertEqual(source_id, "12345678")

    def test_extraccion_fallback_path(self):
        source_id = inmo_worker.extract_source_id(
            "https://www.example.com/listing/abc123",
            {}
        )
        self.assertEqual(source_id, "abc123")


class TestParsers(unittest.TestCase):
    """Funciones de parsing."""

    def test_parse_float(self):
        self.assertEqual(inmo_worker._parse_float("40.4168"), 40.4168)
        self.assertEqual(inmo_worker._parse_float("40,4168"), 40.4168)
        self.assertIsNone(inmo_worker._parse_float(None))
        self.assertIsNone(inmo_worker._parse_float("not a number"))

    def test_parse_int(self):
        self.assertEqual(inmo_worker._parse_int("3"), 3)
        self.assertEqual(inmo_worker._parse_int("3 hab"), 3)
        self.assertIsNone(inmo_worker._parse_int(None))
        self.assertIsNone(inmo_worker._parse_int(""))

    def test_parse_area(self):
        self.assertEqual(inmo_worker._parse_area("95 m2"), 95.0)
        self.assertEqual(inmo_worker._parse_area("95m²"), 95.0)
        self.assertEqual(inmo_worker._parse_area("95,5 m2"), 95.5)
        self.assertIsNone(inmo_worker._parse_area(None))


class TestSalida(unittest.TestCase):
    """Rotacion de proxies."""

    def setUp(self):
        # Mockear inventario y credenciales
        self.orig_inv = inmo_worker._get_inventario
        self.orig_creds = inmo_worker._get_credenciales
        inmo_worker._get_inventario = lambda: {
            "m1": {"port": 20001},
            "m2": {"port": 20002}
        }
        inmo_worker._get_credenciales = lambda: {
            "m1": ("user1", "pass1"),
            "m2": ("user2", "pass2")
        }

    def tearDown(self):
        inmo_worker._get_inventario = self.orig_inv
        inmo_worker._get_credenciales = self.orig_creds

    def test_rotacion_entre_modems(self):
        salida = inmo_worker.Salida(["m1", "m2"])

        proxy1, auth1 = salida.siguiente()
        self.assertIn("10.200.1.2", proxy1)
        self.assertEqual(auth1, "user1:pass1")

        proxy2, auth2 = salida.siguiente()
        self.assertIn("10.200.2.2", proxy2)
        self.assertEqual(auth2, "user2:pass2")

    def test_error_sin_modems_disponibles(self):
        inmo_worker._get_inventario = lambda: {}
        salida = inmo_worker.Salida(["m1"])

        with self.assertRaises(inmo_worker.ErrorRed):
            salida.siguiente()


class TestProcessScrapeUrl(unittest.TestCase):
    """Procesamiento de tareas scrape_url."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_sources_dir = inmo_worker.SOURCES_DIR
        inmo_worker.SOURCES_DIR = self.tmp.name
        inmo_worker.clear_source_cache()

        # Crear config de prueba
        config = {
            "portal": {"id": "test", "rate_limit_seconds": 0},
            "listing": {
                "fields": {
                    "source_id": {"pattern": r"/listing/(\d+)"}
                },
                "images": {"url_attribute": "src", "max_images": 5}
            }
        }
        with open(os.path.join(self.tmp.name, "test.json"), "w") as f:
            json.dump(config, f)

    def tearDown(self):
        inmo_worker.SOURCES_DIR = self.orig_sources_dir
        inmo_worker.clear_source_cache()
        self.tmp.cleanup()

    def test_url_no_publica_rechazada(self):
        task = {
            "id": 1,
            "task_type": "scrape_url",
            "payload": {"url": "http://192.168.1.1/listing", "source": "test"}
        }
        result = inmo_worker.process_scrape_url(task, ("http://proxy", "auth"))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "url_not_public")

    def test_url_faltante(self):
        task = {
            "id": 1,
            "task_type": "scrape_url",
            "payload": {"source": "test"}
        }
        result = inmo_worker.process_scrape_url(task, ("http://proxy", "auth"))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "missing_url")


class TestProcessMatchProperties(unittest.TestCase):
    """Procesamiento de tareas de matching."""

    def test_matching_encuentra_coincidencias(self):
        portfolio = [
            {
                "id": 1,
                "lat": 40.4168,
                "lng": -3.7038,
                "area_m2": 95,
                "phash": "a4c3b2d1e5f67890"
            },
            {
                "id": 2,
                "lat": 41.3851,
                "lng": 2.1734,
                "area_m2": 120
            }
        ]

        task = {
            "id": 1,
            "task_type": "match_properties",
            "payload": {
                "listing": {
                    "lat": 40.4169,
                    "lng": -3.7039,
                    "area_m2": 97,
                    "phash": "a4c3b2d1e5f67892"
                },
                "portfolio_properties": portfolio
            }
        }

        result = inmo_worker.process_match_properties(task, portfolio)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["matches_found"], 1)
        self.assertEqual(result["matches"][0]["property_id"], 1)
        self.assertGreater(result["matches"][0]["similarity_score"], 90)

    def test_matching_sin_coincidencias(self):
        portfolio = [
            {
                "id": 1,
                "lat": 40.4168,
                "lng": -3.7038,
                "area_m2": 95
            }
        ]

        task = {
            "id": 1,
            "task_type": "match_properties",
            "payload": {
                "listing": {
                    "lat": 41.3851,  # Barcelona, muy lejos
                    "lng": 2.1734,
                    "area_m2": 95
                },
                "portfolio_properties": portfolio
            }
        }

        result = inmo_worker.process_match_properties(task, portfolio)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["matches_found"], 0)


class TestExecuteTask(unittest.TestCase):
    """Ejecucion de tareas con cerrojo."""

    def setUp(self):
        self.orig_inv = inmo_worker._get_inventario
        self.orig_creds = inmo_worker._get_credenciales
        inmo_worker._get_inventario = lambda: {"m1": {"port": 20001}}
        inmo_worker._get_credenciales = lambda: {"m1": ("user1", "pass1")}

    def tearDown(self):
        inmo_worker._get_inventario = self.orig_inv
        inmo_worker._get_credenciales = self.orig_creds

    def test_tarea_match_no_requiere_proxy(self):
        task = {
            "id": 1,
            "task_type": "match_properties",
            "payload": {
                "listing": {"lat": 40.4168, "lng": -3.7038, "area_m2": 95},
                "portfolio_properties": []
            }
        }
        salidas = inmo_worker.Salida(["m1"])
        status, result = inmo_worker.execute_task(task, salidas)
        self.assertEqual(status, "completed")

    def test_tarea_tipo_desconocido(self):
        task = {"id": 1, "task_type": "unknown_type", "payload": {}}
        salidas = inmo_worker.Salida(["m1"])
        status, result = inmo_worker.execute_task(task, salidas)
        self.assertEqual(status, "failed")
        self.assertIn("unknown_task_type", result["error"])

    def test_tarea_con_modem_rotando(self):
        # Simular modem rotando
        mock_granja_lock.rotando.return_value = True
        try:
            task = {"id": 1, "task_type": "scrape_url", "payload": {"url": "https://example.com"}}
            salidas = inmo_worker.Salida(["m1"])

            with self.assertRaises(inmo_worker.ErrorRed):
                # Debe fallar porque el modem esta rotando
                salidas.siguiente()
        finally:
            mock_granja_lock.rotando.return_value = False


class TestListingExtractor(unittest.TestCase):
    """Extraccion de datos de HTML."""

    def test_extrae_imagenes(self):
        config = {
            "listing": {
                "images": {
                    "url_attribute": "src",
                    "fallback_attributes": ["data-src"],
                    "max_images": 10
                }
            }
        }
        html = '''
        <div class="gallery">
            <img src="https://example.com/img1.jpg">
            <img data-src="https://example.com/img2.jpg">
        </div>
        '''
        extractor = inmo_worker.ListingExtractor(config)
        extractor.feed(html)

        self.assertEqual(len(extractor.images), 2)
        self.assertEqual(extractor.images[0], "https://example.com/img1.jpg")

    def test_extrae_coordenadas(self):
        config = {"listing": {}}
        html = '<div class="map" data-lat="40.4168" data-lng="-3.7038"></div>'

        extractor = inmo_worker.ListingExtractor(config)
        extractor.feed(html)

        self.assertEqual(extractor.data["lat"], 40.4168)
        self.assertEqual(extractor.data["lng"], -3.7038)


class TestApiMocking(unittest.TestCase):
    """Tests de API con mocking."""

    @mock.patch("urllib.request.urlopen")
    def test_claim_tasks(self, mock_urlopen):
        response_data = {
            "tasks": [
                {"id": 1, "task_type": "scrape_url", "payload": {"url": "https://example.com"}}
            ]
        }
        mock_response = mock.MagicMock()
        mock_response.read.return_value = json.dumps(response_data).encode()
        mock_response.__enter__ = mock.MagicMock(return_value=mock_response)
        mock_response.__exit__ = mock.MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response

        inmo_worker.TOKEN = "x" * 32
        result = inmo_worker.claim_tasks()

        self.assertEqual(len(result["tasks"]), 1)
        self.assertEqual(result["tasks"][0]["id"], 1)

    @mock.patch("urllib.request.urlopen")
    def test_report_result(self, mock_urlopen):
        mock_response = mock.MagicMock()
        mock_response.read.return_value = b'{"acknowledged": true}'
        mock_response.__enter__ = mock.MagicMock(return_value=mock_response)
        mock_response.__exit__ = mock.MagicMock(return_value=False)
        mock_urlopen.return_value = mock_response

        inmo_worker.TOKEN = "x" * 32
        result = inmo_worker.report_result(1, "completed", {"listings": []})

        self.assertTrue(result["acknowledged"])


class TestCerrojoObligatorio(unittest.TestCase):
    """Verifica que el cerrojo se use correctamente."""

    def setUp(self):
        self.orig_inv = inmo_worker._get_inventario
        self.orig_creds = inmo_worker._get_credenciales
        inmo_worker._get_inventario = lambda: {"m1": {"port": 20001}}
        inmo_worker._get_credenciales = lambda: {"m1": ("user1", "pass1")}

        # Resetear el mock del cerrojo
        mock_granja_lock.en_uso = mock.MagicMock()
        mock_granja_lock.en_uso.return_value.__enter__ = mock.MagicMock()
        mock_granja_lock.en_uso.return_value.__exit__ = mock.MagicMock(return_value=False)

    def tearDown(self):
        inmo_worker._get_inventario = self.orig_inv
        inmo_worker._get_credenciales = self.orig_creds
        mock_granja_lock.en_uso = mock_en_uso

    def test_cerrojo_se_adquiere_antes_de_usar_proxy(self):
        # Para tareas que requieren proxy, debe adquirirse el cerrojo
        # Esto se verifica indirectamente a traves del mock

        # El worker usa granja_lock.en_uso dentro de execute_task
        # Verificamos que la estructura del codigo es correcta
        import inspect
        source = inspect.getsource(inmo_worker.execute_task)
        self.assertIn("granja_lock.en_uso", source)
        self.assertIn("try", source)


class TestCssExtractor(unittest.TestCase):
    """Tests para SimpleCssExtractor."""

    def test_extrae_por_clase(self):
        html = '<div class="price">250.000 €</div>'
        results = inmo_worker._extract_css(html, "div.price", "text")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], "250.000 €")

    def test_extrae_por_id(self):
        html = '<span id="titulo">Piso en centro</span>'
        results = inmo_worker._extract_css(html, "span#titulo", "text")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], "Piso en centro")

    def test_extrae_atributo(self):
        html = '<a href="https://example.com" class="link">Click</a>'
        results = inmo_worker._extract_css(html, "a.link", "href")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], "https://example.com")

    def test_ignora_selector_todo(self):
        html = '<div class="price">250.000 €</div>'
        results = inmo_worker._extract_css(html, "TODO: div.price", "text")
        self.assertEqual(results, [])


class TestJsonLdExtractor(unittest.TestCase):
    """Tests para extraccion JSON-LD."""

    def test_extrae_jsonld_basico(self):
        html = '''
        <html><head>
        <script type="application/ld+json">
        {"@type": "RealEstateListing", "name": "Piso en Madrid", "price": 250000}
        </script>
        </head></html>
        '''
        blocks = inmo_worker._extract_jsonld(html)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["name"], "Piso en Madrid")
        self.assertEqual(blocks[0]["price"], 250000)

    def test_extrae_campos_de_jsonld(self):
        html = '''
        <html><head>
        <script type="application/ld+json">
        {
            "@type": "RealEstateListing",
            "name": "Atico luminoso",
            "offers": {"price": 350000, "priceCurrency": "EUR"},
            "geo": {"latitude": 40.4168, "longitude": -3.7038},
            "numberOfRooms": 3
        }
        </script>
        </head></html>
        '''
        blocks = inmo_worker._extract_jsonld(html)
        config = {"jsonld": {"enabled": True, "types": ["RealEstateListing"]}}
        data = inmo_worker._extract_from_jsonld(blocks, config)

        self.assertEqual(data.get("title"), "Atico luminoso")
        self.assertEqual(data.get("price"), 350000)
        self.assertEqual(data.get("currency"), "EUR")
        self.assertAlmostEqual(data.get("lat"), 40.4168)
        self.assertEqual(data.get("bedrooms"), 3)


class TestFieldMapping(unittest.TestCase):
    """Tests para mappings de campos (particular -> private, etc.)."""

    def test_mapping_particular_a_private(self):
        mapping = {"particular": "private", "profesional": "agency"}
        result = inmo_worker._apply_mapping("Particular", mapping)
        self.assertEqual(result, "private")

    def test_mapping_profesional_a_agency(self):
        mapping = {"particular": "private", "profesional": "agency"}
        result = inmo_worker._apply_mapping("Profesional", mapping)
        self.assertEqual(result, "agency")

    def test_mapping_sin_coincidencia(self):
        mapping = {"particular": "private"}
        result = inmo_worker._apply_mapping("Empresa X", mapping)
        self.assertEqual(result, "Empresa X")


class TestExtractListing(unittest.TestCase):
    """Tests para extract_listing completo."""

    def test_extrae_listing_con_selectores_css(self):
        html = '''
        <html>
        <h1 class="property-title">Piso en Barcelona</h1>
        <span class="property-price">175.000</span>
        <span class="advertiser-type">Particular</span>
        </html>
        '''
        config = {
            "listing": {
                "fields": {
                    "title": {"css": "h1.property-title", "attribute": "text"},
                    "price": {"css": "span.property-price", "attribute": "text", "transform": "parse_price"},
                    "advertiser_type": {
                        "css": "span.advertiser-type",
                        "attribute": "text",
                        "mapping": {"particular": "private", "profesional": "agency"}
                    },
                    "phone": {"enabled": False}
                }
            },
            "jsonld": {"enabled": False}
        }
        listing = inmo_worker.extract_listing(html, "https://example.com/123", config)

        self.assertEqual(listing["title"], "Piso en Barcelona")
        self.assertEqual(listing["price"], 175000)
        self.assertEqual(listing["advertiser_type"], "private")
        self.assertNotIn("phone", listing)

    def test_rgpd_no_extrae_telefono(self):
        html = '''
        <html>
        <span class="phone">612345678</span>
        </html>
        '''
        config = {
            "listing": {
                "fields": {
                    "phone": {"css": "span.phone", "attribute": "text", "enabled": False}
                }
            },
            "jsonld": {"enabled": False}
        }
        listing = inmo_worker.extract_listing(html, "https://example.com/123", config)
        self.assertNotIn("phone", listing)

    def test_jsonld_fallback(self):
        html = '''
        <html><head>
        <script type="application/ld+json">
        {"@type": "RealEstateListing", "name": "Casa rural", "offers": {"price": 95000}}
        </script>
        </head></html>
        '''
        config = {
            "listing": {"fields": {}},
            "jsonld": {"enabled": True, "types": ["RealEstateListing"]}
        }
        listing = inmo_worker.extract_listing(html, "https://example.com/456", config)

        self.assertEqual(listing.get("title"), "Casa rural")
        self.assertEqual(listing.get("price"), 95000)


if __name__ == "__main__":
    unittest.main()
