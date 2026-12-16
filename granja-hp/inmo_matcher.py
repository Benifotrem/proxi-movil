"""Algoritmo de matching inmobiliario puro y determinista (sin dependencias de red).

Compara propiedades del portfolio con anuncios descubiertos usando:
- Distancia geográfica (Haversine)
- Similitud de superficie (m²)
- Similitud de imagen (pHash 64-bit)
"""
import math
from typing import Optional

# Intentar cargar imagehash para generación de pHash desde imágenes
try:
    import imagehash
    from PIL import Image
    HAS_IMAGEHASH = True
except ImportError:
    HAS_IMAGEHASH = False

# Umbrales de descarte inmediato
MAX_DISTANCE_M = 1500  # 1.5 km
MAX_SQM_DIFF_RATIO = 0.25  # 25%

# Pesos normales (con pHash disponible)
W_PHASH = 0.50
W_GEO = 0.25
W_SQM = 0.25

# Pesos redistribuidos (sin pHash)
W_GEO_NO_PHASH = 0.50
W_SQM_NO_PHASH = 0.50


def haversine_distance(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calcula distancia en metros usando fórmula de Haversine."""
    R = 6371000  # Radio de la Tierra en metros

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lng2 - lng1)

    a = math.sin(delta_phi / 2) ** 2 + \
        math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    return R * c


def hamming_distance_hex(hex1: str, hex2: str) -> int:
    """Calcula distancia de Hamming entre dos hashes hexadecimales de 16 caracteres (64 bits)."""
    if len(hex1) != 16 or len(hex2) != 16:
        raise ValueError("Los hashes deben tener 16 caracteres hexadecimales")
    val1 = int(hex1, 16)
    val2 = int(hex2, 16)
    xor = val1 ^ val2
    return bin(xor).count('1')


def hamming_distance_bytes(hash1: bytes, hash2: bytes) -> int:
    """Calcula distancia de Hamming entre dos hashes binarios de 8 bytes (64 bits)."""
    if len(hash1) != 8 or len(hash2) != 8:
        raise ValueError("Los hashes deben tener 8 bytes")
    val1 = int.from_bytes(hash1, 'big')
    val2 = int.from_bytes(hash2, 'big')
    xor = val1 ^ val2
    return bin(xor).count('1')


def phash_similarity(hash1, hash2) -> float:
    """Calcula similitud basada en distancia Hamming. Retorna valor entre 0 (diferente) y 1 (idéntico)."""
    if isinstance(hash1, bytes) and isinstance(hash2, bytes):
        distance = hamming_distance_bytes(hash1, hash2)
    elif isinstance(hash1, str) and isinstance(hash2, str):
        distance = hamming_distance_hex(hash1, hash2)
    else:
        raise TypeError("Ambos hashes deben ser del mismo tipo (bytes o str hex)")
    return 1 - (distance / 64)


def compute_phash_from_bytes(image_bytes: bytes) -> Optional[str]:
    """Genera pHash hexadecimal de 16 caracteres desde bytes de imagen (requiere Pillow + imagehash)."""
    if not HAS_IMAGEHASH:
        return None
    try:
        import io
        img = Image.open(io.BytesIO(image_bytes))
        h = imagehash.phash(img)
        return str(h)
    except Exception:
        return None


def sqm_diff_ratio(sqm1: float, sqm2: float) -> float:
    """Calcula la diferencia relativa de superficie respecto al mayor valor."""
    if sqm1 <= 0 or sqm2 <= 0:
        return 1.0  # Sin datos válidos, máxima diferencia
    max_sqm = max(sqm1, sqm2)
    return abs(sqm1 - sqm2) / max_sqm


def match_properties(
    prop: dict,
    listing: dict,
) -> Optional[dict]:
    """
    Compara una propiedad del portfolio con un anuncio descubierto.

    Args:
        prop: Propiedad del portfolio con claves: lat, lng, area_m2, phash (opcional)
        listing: Anuncio descubierto con claves: lat, lng, area_m2, phash (opcional)

    Returns:
        None si no hay match (descartado por umbrales)
        dict con similarity_score (0-100), match_reasons y detalles si hay match
    """
    reasons = []

    # --- Fase 1: Descartes inmediatos ---

    # Calcular distancia geográfica
    geo_distance = haversine_distance(
        prop.get('lat', 0), prop.get('lng', 0),
        listing.get('lat', 0), listing.get('lng', 0)
    )

    # Descarte por distancia > 1.5 km
    if geo_distance > MAX_DISTANCE_M:
        return None

    # Calcular diferencia de superficie
    prop_sqm = prop.get('area_m2', 0) or 0
    listing_sqm = listing.get('area_m2', 0) or 0
    sqm_ratio = sqm_diff_ratio(prop_sqm, listing_sqm)

    # Descarte por diferencia > 25%
    if sqm_ratio > MAX_SQM_DIFF_RATIO:
        return None

    # --- Fase 2: Cálculo de scores ---

    # Score geográfico (0-1): 1 si distancia=0, 0 si distancia>=MAX_DISTANCE_M
    geo_score = max(0, 1 - (geo_distance / MAX_DISTANCE_M))

    # Score de superficie (0-1): 1 si iguales, 0 si diferencia=25%
    sqm_score = max(0, 1 - (sqm_ratio / MAX_SQM_DIFF_RATIO))

    # Verificar disponibilidad de pHash
    prop_phash = prop.get('phash')
    listing_phash = listing.get('phash')
    has_phash = prop_phash is not None and listing_phash is not None

    if has_phash:
        # Calcular similitud de imagen
        phash_sim = phash_similarity(prop_phash, listing_phash)
        phash_distance = int((1 - phash_sim) * 64)

        # Score final con pesos normales
        score = (phash_sim * W_PHASH) + (geo_score * W_GEO) + (sqm_score * W_SQM)

        # Determinar razones de match
        if phash_distance <= 5:
            reasons.append('exact_image')
        elif phash_distance <= 10:
            reasons.append('similar_image')
        elif phash_distance <= 15:
            reasons.append('possible_image')
    else:
        # Sin pHash: redistribuir pesos
        phash_sim = None
        phash_distance = None
        score = (geo_score * W_GEO_NO_PHASH) + (sqm_score * W_SQM_NO_PHASH)
        reasons.append('no_image_hash')

    # Agregar razones geográficas
    if geo_distance <= 50:
        reasons.append('same_building')
    elif geo_distance <= 200:
        reasons.append('same_block')
    elif geo_distance <= 500:
        reasons.append('same_neighborhood')

    # Agregar razón de superficie
    if sqm_ratio <= 0.05:
        reasons.append('exact_sqm')
    elif sqm_ratio <= 0.10:
        reasons.append('similar_sqm')

    # Determinar tipo de match
    if has_phash and phash_distance <= 5 and geo_distance <= 100:
        match_type = 'exact'
    elif has_phash and phash_distance <= 10 and geo_distance <= 200:
        match_type = 'probable'
    elif score >= 0.60:
        match_type = 'possible'
    else:
        match_type = 'weak'

    return {
        'similarity_score': round(score * 100, 2),
        'match_type': match_type,
        'match_reasons': reasons,
        'geo_distance_m': round(geo_distance, 2),
        'sqm_diff_ratio': round(sqm_ratio, 4),
        'phash_distance': phash_distance,
        'phash_similarity': round(phash_sim, 4) if phash_sim is not None else None,
        'has_phash': has_phash,
    }
