#!/usr/bin/env python3
"""
inmo_ai.py - AI integration via OpenRouter for real estate analysis.

Provides AI-powered recommendations for:
- Improving listing positioning
- Parsing non-standard Excel portfolios
- Analyzing competitor strategies
- Detecting expiring exclusivities

Usage:
    # Generate recommendations for a poorly positioned listing
    python inmo_ai.py recommend --listing listing.json

    # Parse a non-standard Excel format
    python inmo_ai.py parse-excel --input portfolio.xlsx --output normalized.json

Environment:
    OPENROUTER_API_KEY - API key for OpenRouter
    OPENROUTER_MODEL - Model to use (default: anthropic/claude-3-haiku)

TODO:USER - Set OPENROUTER_API_KEY in /etc/proxi-granja/inmo.env
"""

import argparse
import json
import os
import sys
import urllib.request
import urllib.error
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional, List, Dict, Any

# Configuration
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "anthropic/claude-3-haiku-20240307")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# Fallback models by task (best price/quality ratio)
MODELS_BY_TASK = {
    "positioning": "anthropic/claude-3-haiku-20240307",  # Fast, cheap, good for structured output
    "parse_excel": "anthropic/claude-3-haiku-20240307",
    "competitor_analysis": "anthropic/claude-3-5-sonnet-20241022",  # Better reasoning
    "exclusivity_detection": "anthropic/claude-3-haiku-20240307",
}


@dataclass
class AIResponse:
    """Response from AI model."""
    success: bool
    content: str = ""
    model: str = ""
    tokens_used: int = 0
    error: Optional[str] = None
    raw_response: Dict = None


def call_openrouter(
    messages: List[Dict],
    model: str = None,
    max_tokens: int = 1024,
    temperature: float = 0.3
) -> AIResponse:
    """
    Call OpenRouter API.

    Args:
        messages: Chat messages in OpenAI format
        model: Model to use
        max_tokens: Maximum response tokens
        temperature: Sampling temperature

    Returns:
        AIResponse with result or error
    """
    if not OPENROUTER_API_KEY:
        return AIResponse(
            success=False,
            error="OPENROUTER_API_KEY not set. Configure in /etc/proxi-granja/inmo.env"
        )

    model = model or OPENROUTER_MODEL

    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://nodecellular.com",
        "X-Title": "RuralCoast Real Estate Suite",
    }

    try:
        req = urllib.request.Request(
            OPENROUTER_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST"
        )

        with urllib.request.urlopen(req, timeout=60) as response:
            result = json.loads(response.read().decode("utf-8"))

        content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
        tokens = result.get("usage", {}).get("total_tokens", 0)

        return AIResponse(
            success=True,
            content=content,
            model=model,
            tokens_used=tokens,
            raw_response=result
        )

    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8") if e.fp else str(e)
        return AIResponse(
            success=False,
            error=f"HTTP {e.code}: {error_body[:200]}"
        )
    except Exception as e:
        return AIResponse(
            success=False,
            error=f"{type(e).__name__}: {str(e)}"
        )


def generate_positioning_recommendations(
    listing_data: Dict,
    position: int = None,
    competitors: List[Dict] = None
) -> Dict:
    """
    Generate AI recommendations to improve listing positioning.

    Args:
        listing_data: Listing data (title, price, description, etc.)
        position: Current position in search results
        competitors: Data about competitors ranking higher

    Returns:
        Dict with recommendations
    """
    system_prompt = """Eres un experto en marketing inmobiliario en España.
Tu tarea es analizar un anuncio inmobiliario y dar recomendaciones concretas
para mejorar su posicionamiento en portales como Idealista, Fotocasa, etc.

Responde en JSON con esta estructura:
{
    "titulo_sugerido": "...",
    "mejoras_descripcion": ["...", "..."],
    "precio_competitivo": true/false,
    "ajuste_precio_sugerido": null o número,
    "fotos_recomendaciones": ["...", "..."],
    "keywords_faltantes": ["...", "..."],
    "urgencia": "alta/media/baja",
    "resumen": "..."
}"""

    user_prompt = f"""Analiza este anuncio inmobiliario:

Título actual: {listing_data.get('title', 'N/A')}
Precio: {listing_data.get('price', 'N/A')}€
Descripción: {listing_data.get('description', 'N/A')[:500]}
Habitaciones: {listing_data.get('bedrooms', 'N/A')}
Superficie: {listing_data.get('area_m2', listing_data.get('area', 'N/A'))} m²
Tipo: {listing_data.get('property_type', 'N/A')}
Dirección: {listing_data.get('address', 'N/A')}
Fotos: {len(listing_data.get('images', []))} imágenes

Posición actual en búsqueda: #{position or 'desconocida'}
Competidores por encima: {len(competitors or [])}

Dame recomendaciones específicas para subir en el ranking."""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]

    response = call_openrouter(
        messages,
        model=MODELS_BY_TASK["positioning"],
        max_tokens=1024,
        temperature=0.3
    )

    if not response.success:
        return {"error": response.error}

    # Parse JSON response
    try:
        # Find JSON in response
        content = response.content
        json_start = content.find("{")
        json_end = content.rfind("}") + 1
        if json_start >= 0 and json_end > json_start:
            return json.loads(content[json_start:json_end])
        return {"raw_response": content}
    except json.JSONDecodeError:
        return {"raw_response": response.content}


def parse_excel_with_ai(
    headers: List[str],
    sample_rows: List[List[Any]],
    expected_fields: List[str] = None
) -> Dict:
    """
    Use AI to understand non-standard Excel format and map columns.

    Args:
        headers: Excel column headers
        sample_rows: First few rows of data
        expected_fields: Expected output fields

    Returns:
        Dict with column mapping
    """
    expected_fields = expected_fields or [
        "source_url", "title", "price", "address", "zone",
        "bedrooms", "bathrooms", "area_m2", "property_type"
    ]

    system_prompt = """Eres un experto en procesamiento de datos inmobiliarios.
Tu tarea es analizar las columnas de un Excel y mapearlas a campos estándar.

Responde SOLO en JSON con esta estructura:
{
    "mapping": {
        "nombre_columna_excel": "campo_estandar",
        ...
    },
    "unmapped_columns": ["..."],
    "confidence": "alta/media/baja",
    "notes": "..."
}

Campos estándar disponibles: source_url, title, price, address, zone, bedrooms, bathrooms, area_m2, property_type, description"""

    user_prompt = f"""Analiza estas columnas de Excel y mapéalas:

Cabeceras: {headers}

Primeras filas de ejemplo:
{json.dumps(sample_rows[:3], ensure_ascii=False, default=str)}

Mapea cada columna al campo estándar correspondiente."""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]

    response = call_openrouter(
        messages,
        model=MODELS_BY_TASK["parse_excel"],
        max_tokens=512,
        temperature=0.1
    )

    if not response.success:
        return {"error": response.error}

    try:
        content = response.content
        json_start = content.find("{")
        json_end = content.rfind("}") + 1
        if json_start >= 0 and json_end > json_start:
            return json.loads(content[json_start:json_end])
        return {"raw_response": content}
    except json.JSONDecodeError:
        return {"raw_response": response.content}


def detect_expiring_exclusivity(
    listing_data: Dict,
    days_on_market: int,
    price_history: List[Dict] = None
) -> Dict:
    """
    Use AI to analyze if a listing's exclusivity might be expiring.

    Args:
        listing_data: Listing data
        days_on_market: Days the listing has been on market
        price_history: History of price changes

    Returns:
        Dict with analysis
    """
    system_prompt = """Eres un experto en mercado inmobiliario español.
Analiza si un anuncio tiene indicios de que su exclusividad con la agencia actual
podría estar a punto de vencer (típicamente 3-6 meses).

Indicadores de exclusividad venciendo:
- Más de 90 días en el mercado
- Múltiples bajadas de precio
- Cambios en la descripción pidiendo "urgente"
- Precio por debajo de mercado

Responde en JSON:
{
    "exclusividad_venciendo": true/false,
    "probabilidad": "alta/media/baja",
    "indicadores": ["...", "..."],
    "recomendacion_contacto": "...",
    "momento_optimo": "..."
}"""

    price_changes = len(price_history) if price_history else 0
    last_price_drop = None
    if price_history and len(price_history) > 1:
        last_price_drop = price_history[-1].get("price", 0) - price_history[-2].get("price", 0)

    user_prompt = f"""Analiza este anuncio:

Título: {listing_data.get('title', 'N/A')}
Precio actual: {listing_data.get('price', 'N/A')}€
Días en mercado: {days_on_market}
Cambios de precio: {price_changes}
Última variación: {last_price_drop or 'N/A'}€
Tipo vendedor: {listing_data.get('seller_type', 'agency')}
Descripción: {listing_data.get('description', 'N/A')[:300]}

¿Hay indicios de que la exclusividad podría estar venciendo?"""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]

    response = call_openrouter(
        messages,
        model=MODELS_BY_TASK["exclusivity_detection"],
        max_tokens=512,
        temperature=0.2
    )

    if not response.success:
        return {"error": response.error}

    try:
        content = response.content
        json_start = content.find("{")
        json_end = content.rfind("}") + 1
        if json_start >= 0 and json_end > json_start:
            return json.loads(content[json_start:json_end])
        return {"raw_response": content}
    except json.JSONDecodeError:
        return {"raw_response": response.content}


def main():
    parser = argparse.ArgumentParser(
        description="AI-powered real estate analysis via OpenRouter"
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Recommend command
    rec_parser = subparsers.add_parser("recommend",
                                        help="Generate positioning recommendations")
    rec_parser.add_argument("--listing", "-l", required=True,
                           help="Listing JSON file")
    rec_parser.add_argument("--position", "-p", type=int,
                           help="Current search position")
    rec_parser.add_argument("--output", "-o",
                           help="Output JSON file")
    rec_parser.add_argument("--pretty", action="store_true",
                           help="Pretty-print JSON")

    # Parse Excel command
    parse_parser = subparsers.add_parser("parse-excel",
                                          help="Parse non-standard Excel")
    parse_parser.add_argument("--input", "-i", required=True,
                             help="Excel file to parse")
    parse_parser.add_argument("--output", "-o",
                             help="Output JSON file")
    parse_parser.add_argument("--pretty", action="store_true",
                             help="Pretty-print JSON")

    # Exclusivity command
    excl_parser = subparsers.add_parser("exclusivity",
                                         help="Detect expiring exclusivity")
    excl_parser.add_argument("--listing", "-l", required=True,
                            help="Listing JSON file")
    excl_parser.add_argument("--days", "-d", type=int, required=True,
                            help="Days on market")
    excl_parser.add_argument("--output", "-o",
                            help="Output JSON file")
    excl_parser.add_argument("--pretty", action="store_true",
                            help="Pretty-print JSON")

    # Test command
    test_parser = subparsers.add_parser("test", help="Test API connection")

    args = parser.parse_args()

    if args.command == "test":
        print("Testing OpenRouter connection...")
        response = call_openrouter([
            {"role": "user", "content": "Di 'OK' si puedes leerme."}
        ], max_tokens=10)

        if response.success:
            print(f"✓ Connection OK. Model: {response.model}")
            print(f"  Response: {response.content}")
            print(f"  Tokens: {response.tokens_used}")
        else:
            print(f"✗ Error: {response.error}")
        sys.exit(0 if response.success else 1)

    elif args.command == "recommend":
        with open(args.listing, "r", encoding="utf-8") as f:
            listing = json.load(f)

        result = generate_positioning_recommendations(
            listing,
            position=args.position
        )

        indent = 2 if args.pretty else None
        output = json.dumps(result, indent=indent, ensure_ascii=False)

        if args.output:
            Path(args.output).write_text(output, encoding="utf-8")
            print(f"Recommendations saved to {args.output}")
        else:
            print(output)

    elif args.command == "parse-excel":
        try:
            from openpyxl import load_workbook
        except ImportError:
            print("Error: openpyxl not installed", file=sys.stderr)
            sys.exit(1)

        wb = load_workbook(args.input, read_only=True)
        ws = wb.active

        headers = [str(c.value) if c.value else "" for c in ws[1]]
        sample_rows = []
        for row in ws.iter_rows(min_row=2, max_row=5, values_only=True):
            sample_rows.append(list(row))

        result = parse_excel_with_ai(headers, sample_rows)

        indent = 2 if args.pretty else None
        output = json.dumps(result, indent=indent, ensure_ascii=False)

        if args.output:
            Path(args.output).write_text(output, encoding="utf-8")
            print(f"Mapping saved to {args.output}")
        else:
            print(output)

    elif args.command == "exclusivity":
        with open(args.listing, "r", encoding="utf-8") as f:
            listing = json.load(f)

        result = detect_expiring_exclusivity(
            listing,
            days_on_market=args.days
        )

        indent = 2 if args.pretty else None
        output = json.dumps(result, indent=indent, ensure_ascii=False)

        if args.output:
            Path(args.output).write_text(output, encoding="utf-8")
            print(f"Analysis saved to {args.output}")
        else:
            print(output)


if __name__ == "__main__":
    main()
