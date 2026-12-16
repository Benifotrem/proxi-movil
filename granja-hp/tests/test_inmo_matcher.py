"""Pruebas del algoritmo de matching inmobiliario (sin red):
python -m unittest discover -s proxi-movil/granja-hp/tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import inmo_matcher  # noqa: E402


class Haversine(unittest.TestCase):
    def test_misma_ubicacion(self):
        d = inmo_matcher.haversine_distance(40.4168, -3.7038, 40.4168, -3.7038)
        self.assertEqual(d, 0)

    def test_distancia_conocida_madrid_barcelona(self):
        # Madrid (40.4168, -3.7038) a Barcelona (41.3851, 2.1734) ~ 504 km
        d = inmo_matcher.haversine_distance(40.4168, -3.7038, 41.3851, 2.1734)
        self.assertGreater(d, 500000)
        self.assertLess(d, 510000)

    def test_distancia_corta_100m(self):
        # Aproximadamente 100m de diferencia en latitud (~0.0009 grados)
        d = inmo_matcher.haversine_distance(40.4168, -3.7038, 40.4177, -3.7038)
        self.assertGreater(d, 90)
        self.assertLess(d, 110)


class HammingHex(unittest.TestCase):
    def test_hashes_identicos(self):
        self.assertEqual(inmo_matcher.hamming_distance_hex("a4c3b2d1e5f67890", "a4c3b2d1e5f67890"), 0)

    def test_un_bit_diferente(self):
        # 0 y 1 difieren en un bit
        self.assertEqual(inmo_matcher.hamming_distance_hex("0000000000000000", "0000000000000001"), 1)

    def test_multiples_bits(self):
        # 0x0F = 00001111, 0xF0 = 11110000 -> 8 bits diferentes
        self.assertEqual(inmo_matcher.hamming_distance_hex("00000000000000ff", "000000000000ff00"), 16)

    def test_hash_invalido_longitud(self):
        with self.assertRaises(ValueError):
            inmo_matcher.hamming_distance_hex("abc", "def")


class HammingBytes(unittest.TestCase):
    def test_hashes_identicos(self):
        h = b'\xa4\xc3\xb2\xd1\xe5\xf6\x78\x90'
        self.assertEqual(inmo_matcher.hamming_distance_bytes(h, h), 0)

    def test_un_bit_diferente(self):
        h1 = b'\x00\x00\x00\x00\x00\x00\x00\x00'
        h2 = b'\x00\x00\x00\x00\x00\x00\x00\x01'
        self.assertEqual(inmo_matcher.hamming_distance_bytes(h1, h2), 1)

    def test_hash_invalido_longitud(self):
        with self.assertRaises(ValueError):
            inmo_matcher.hamming_distance_bytes(b'\x00\x00', b'\x00\x00')


class PhashSimilarity(unittest.TestCase):
    def test_identico_es_1(self):
        self.assertEqual(inmo_matcher.phash_similarity("a4c3b2d1e5f67890", "a4c3b2d1e5f67890"), 1.0)

    def test_completamente_diferente(self):
        # Todos los bits invertidos: 64 bits de diferencia
        self.assertEqual(inmo_matcher.phash_similarity("0000000000000000", "ffffffffffffffff"), 0.0)

    def test_similitud_parcial(self):
        # 10 bits de diferencia -> similitud = 1 - 10/64 = 0.84375
        # Crear dos hashes con exactamente 10 bits de diferencia
        # 0x000003FF tiene 10 bits en 1
        sim = inmo_matcher.phash_similarity("0000000000000000", "00000000000003ff")
        self.assertAlmostEqual(sim, 1 - 10/64, places=4)


class SqmDiff(unittest.TestCase):
    def test_iguales(self):
        self.assertEqual(inmo_matcher.sqm_diff_ratio(100, 100), 0)

    def test_diferencia_10_porciento(self):
        self.assertAlmostEqual(inmo_matcher.sqm_diff_ratio(100, 110), 0.0909, places=3)

    def test_diferencia_25_porciento(self):
        self.assertAlmostEqual(inmo_matcher.sqm_diff_ratio(80, 100), 0.20, places=2)

    def test_valores_invalidos(self):
        self.assertEqual(inmo_matcher.sqm_diff_ratio(0, 100), 1.0)
        self.assertEqual(inmo_matcher.sqm_diff_ratio(100, 0), 1.0)


class DescarteDistancia(unittest.TestCase):
    """Descarte inmediato si distancia > 1.5 km."""

    def test_descarta_mas_de_1500m(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        # Aprox 2 km de diferencia (~0.018 grados)
        listing = {'lat': 40.4348, 'lng': -3.7038, 'area_m2': 100}
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIsNone(result)

    def test_acepta_menos_de_1500m(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        # Aprox 500m de diferencia (~0.0045 grados)
        listing = {'lat': 40.4213, 'lng': -3.7038, 'area_m2': 100}
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIsNotNone(result)


class DescarteSqm(unittest.TestCase):
    """Descarte inmediato si diferencia de m² > 25%."""

    def test_descarta_mas_de_25_porciento(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        listing = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 140}  # (140-100)/140 = 28.6%
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIsNone(result)

    def test_acepta_menos_de_25_porciento(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        listing = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 120}  # 20% diferencia
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIsNotNone(result)


class MatchConPhash(unittest.TestCase):
    """Matching con hashes perceptuales disponibles."""

    def test_coincidencia_exacta(self):
        prop = {
            'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100,
            'phash': 'a4c3b2d1e5f67890'
        }
        listing = {
            'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100,
            'phash': 'a4c3b2d1e5f67890'
        }
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIsNotNone(result)
        self.assertEqual(result['similarity_score'], 100.0)
        self.assertEqual(result['match_type'], 'exact')
        self.assertIn('exact_image', result['match_reasons'])
        self.assertIn('same_building', result['match_reasons'])
        self.assertEqual(result['phash_distance'], 0)

    def test_imagen_similar_5_bits(self):
        # 5 bits de diferencia -> distance=5, similarity=0.921875
        prop = {
            'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100,
            'phash': '0000000000000000'
        }
        listing = {
            'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100,
            'phash': '000000000000001f'  # 5 bits en 1
        }
        result = inmo_matcher.match_properties(prop, listing)
        self.assertEqual(result['phash_distance'], 5)
        self.assertIn('exact_image', result['match_reasons'])
        self.assertEqual(result['match_type'], 'exact')

    def test_imagen_similar_10_bits(self):
        # 10 bits de diferencia -> probable match
        prop = {
            'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100,
            'phash': '0000000000000000'
        }
        listing = {
            'lat': 40.4169, 'lng': -3.7038, 'area_m2': 100,
            'phash': '00000000000003ff'  # 10 bits en 1
        }
        result = inmo_matcher.match_properties(prop, listing)
        self.assertEqual(result['phash_distance'], 10)
        self.assertIn('similar_image', result['match_reasons'])
        self.assertEqual(result['match_type'], 'probable')


class MatchSinPhash(unittest.TestCase):
    """Matching sin hashes perceptuales (redistribucion de pesos)."""

    def test_sin_phash_coincidencia_perfecta(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        listing = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIsNotNone(result)
        self.assertEqual(result['similarity_score'], 100.0)
        self.assertIn('no_image_hash', result['match_reasons'])
        self.assertFalse(result['has_phash'])
        self.assertIsNone(result['phash_distance'])

    def test_sin_phash_solo_prop(self):
        prop = {
            'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100,
            'phash': 'a4c3b2d1e5f67890'
        }
        listing = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIn('no_image_hash', result['match_reasons'])
        self.assertFalse(result['has_phash'])

    def test_sin_phash_solo_listing(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        listing = {
            'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100,
            'phash': 'a4c3b2d1e5f67890'
        }
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIn('no_image_hash', result['match_reasons'])
        self.assertFalse(result['has_phash'])


class MatchReasons(unittest.TestCase):
    """Verificacion de razones de match."""

    def test_same_building_bajo_50m(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        listing = {'lat': 40.41685, 'lng': -3.7038, 'area_m2': 100}  # ~5m
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIn('same_building', result['match_reasons'])

    def test_same_block_bajo_200m(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        listing = {'lat': 40.4180, 'lng': -3.7038, 'area_m2': 100}  # ~130m
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIn('same_block', result['match_reasons'])
        self.assertNotIn('same_building', result['match_reasons'])

    def test_exact_sqm_bajo_5_porciento(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        listing = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 102}  # 2%
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIn('exact_sqm', result['match_reasons'])

    def test_similar_sqm_bajo_10_porciento(self):
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        listing = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 108}  # 8%
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIn('similar_sqm', result['match_reasons'])
        self.assertNotIn('exact_sqm', result['match_reasons'])


class PhashDesdeImagen(unittest.TestCase):
    """Generacion de pHash desde bytes de imagen (si Pillow+imagehash disponibles)."""

    def test_imagen_sintetica_identica(self):
        if not inmo_matcher.HAS_IMAGEHASH:
            self.skipTest("imagehash/Pillow no disponible")

        from PIL import Image
        import io

        # Crear imagen simple de 64x64 con patron
        img = Image.new('RGB', (64, 64), color='white')
        for x in range(32):
            for y in range(32):
                img.putpixel((x, y), (0, 0, 0))

        buf = io.BytesIO()
        img.save(buf, format='PNG')
        png_bytes = buf.getvalue()

        buf2 = io.BytesIO()
        img.save(buf2, format='JPEG', quality=95)
        jpg_bytes = buf2.getvalue()

        phash_png = inmo_matcher.compute_phash_from_bytes(png_bytes)
        phash_jpg = inmo_matcher.compute_phash_from_bytes(jpg_bytes)

        self.assertIsNotNone(phash_png)
        self.assertIsNotNone(phash_jpg)
        self.assertEqual(len(phash_png), 16)
        self.assertEqual(len(phash_jpg), 16)

        # PNG y JPEG de la misma imagen deben tener pHash muy similar
        distance = inmo_matcher.hamming_distance_hex(phash_png, phash_jpg)
        self.assertLessEqual(distance, 5, "PNG y JPEG de misma imagen deben ser muy similares")

    def test_imagen_reescalada_similar(self):
        if not inmo_matcher.HAS_IMAGEHASH:
            self.skipTest("imagehash/Pillow no disponible")

        from PIL import Image
        import io

        # Crear imagen original 128x128
        img = Image.new('RGB', (128, 128), color='blue')
        for x in range(64):
            for y in range(64):
                img.putpixel((x, y), (255, 0, 0))

        buf1 = io.BytesIO()
        img.save(buf1, format='PNG')
        original_bytes = buf1.getvalue()

        # Reescalar a 64x64
        img_small = img.resize((64, 64))
        buf2 = io.BytesIO()
        img_small.save(buf2, format='PNG')
        small_bytes = buf2.getvalue()

        phash_original = inmo_matcher.compute_phash_from_bytes(original_bytes)
        phash_small = inmo_matcher.compute_phash_from_bytes(small_bytes)

        # Deben ser muy similares
        distance = inmo_matcher.hamming_distance_hex(phash_original, phash_small)
        self.assertLessEqual(distance, 5, "Imagen reescalada debe tener pHash similar")

    def test_imagenes_diferentes(self):
        if not inmo_matcher.HAS_IMAGEHASH:
            self.skipTest("imagehash/Pillow no disponible")

        from PIL import Image
        import io

        # Imagen 1: fondo blanco con cuadrado negro
        img1 = Image.new('RGB', (64, 64), color='white')
        for x in range(32):
            for y in range(32):
                img1.putpixel((x, y), (0, 0, 0))

        # Imagen 2: fondo negro con cuadrado blanco (inverso)
        img2 = Image.new('RGB', (64, 64), color='black')
        for x in range(32):
            for y in range(32):
                img2.putpixel((x, y), (255, 255, 255))

        buf1 = io.BytesIO()
        img1.save(buf1, format='PNG')

        buf2 = io.BytesIO()
        img2.save(buf2, format='PNG')

        phash1 = inmo_matcher.compute_phash_from_bytes(buf1.getvalue())
        phash2 = inmo_matcher.compute_phash_from_bytes(buf2.getvalue())

        # Deben ser muy diferentes
        distance = inmo_matcher.hamming_distance_hex(phash1, phash2)
        self.assertGreater(distance, 20, "Imagenes muy diferentes deben tener pHash distinto")


class IntegracionCompleta(unittest.TestCase):
    """Tests de integracion del flujo completo."""

    def test_match_completo_con_phash(self):
        prop = {
            'lat': 40.4168,
            'lng': -3.7038,
            'area_m2': 95,
            'phash': 'a4c3b2d1e5f67890'
        }
        listing = {
            'lat': 40.4169,
            'lng': -3.7039,
            'area_m2': 97,
            'phash': 'a4c3b2d1e5f67892'  # 2 bits diferentes
        }
        result = inmo_matcher.match_properties(prop, listing)

        self.assertIsNotNone(result)
        self.assertGreater(result['similarity_score'], 90)
        self.assertEqual(result['match_type'], 'exact')
        self.assertTrue(result['has_phash'])
        self.assertLess(result['geo_distance_m'], 50)

    def test_match_sin_phash_buena_coincidencia(self):
        prop = {
            'lat': 40.4168,
            'lng': -3.7038,
            'area_m2': 100
        }
        listing = {
            'lat': 40.4168,
            'lng': -3.7038,
            'area_m2': 102
        }
        result = inmo_matcher.match_properties(prop, listing)

        self.assertIsNotNone(result)
        self.assertGreater(result['similarity_score'], 95)
        self.assertIn('no_image_hash', result['match_reasons'])

    def test_descarte_multiple_criterios(self):
        # Demasiado lejos Y demasiada diferencia de m²
        prop = {'lat': 40.4168, 'lng': -3.7038, 'area_m2': 100}
        listing = {'lat': 40.44, 'lng': -3.7038, 'area_m2': 150}
        result = inmo_matcher.match_properties(prop, listing)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
