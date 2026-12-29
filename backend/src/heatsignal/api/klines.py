"""
Velas para el panel interno, de paso: se piden a Binance en el momento, se devuelven y no se guardan
(decisions.md, "Datos de mercado solo en memoria").

    GET https://fapi.binance.com/fapi/v1/klines?symbol=XRPUSDT&interval=1h&limit=500
    Respuesta: [[openTime, open, high, low, close, volume, closeTime, ...], ...]
    `limit` maximo 1500 (verificado contra la API real el 2026-10-17: 1501 -> code -1130).

Tambien se piden ventanas historicas cerradas con `startTime`/`endTime` (`fetch_klines_range`): es lo que
necesita el grafico de una hipotesis o de un trade ya cerrado, que no vive al final de la serie sino en el
momento en que paso. Mismos parametros que usa `evaluation/excursion.py` para medir MAE/MFE.

Mismo endpoint que `evaluation/price_source.py`, pero velas de ultimo precio (no mark) porque es lo
que se mira en un grafico; la entrada de las hipotesis es mark price, la diferencia es chica.
"""

from __future__ import annotations

import asyncio
import json
import urllib.parse
from typing import Any

from ..evaluation.price_source import HttpGet, _urllib_get, to_binance_symbol

BASE_URL = "https://fapi.binance.com"
INTERVALS = ("1m", "5m", "15m", "1h", "4h", "1d", "1w")
MAX_LIMIT = 1500

#: Duracion de cada intervalo en ms. Las de calendario (1d, 1w) son aproximadas a proposito: solo se usan
#: para elegir que intervalo pedir, nunca para ubicar una vela.
INTERVAL_MS: dict[str, int] = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000,
    "4h": 14_400_000, "1d": 86_400_000, "1w": 604_800_000,
}
#: Cuantas velas se busca que entren en la ventana de un grafico de trade. Es un compromiso: con muchas menos
#: la ventana no se lee, y con muchas mas las velas quedan tan finas que la entrada y la salida se superponen.
TARGET_CANDLES = 240


class KlinesError(Exception):
    """Binance no devolvio velas validas (red, HTTP no 200, formato inesperado)."""


def build_url(symbol: str, interval: str, limit: int, base_url: str = BASE_URL) -> str:
    query = urllib.parse.urlencode({"symbol": to_binance_symbol(symbol), "interval": interval, "limit": limit})
    return f"{base_url}/fapi/v1/klines?{query}"


def pick_interval(span_ms: int, *, target: int = TARGET_CANDLES) -> str:
    """Intervalo cuyo numero de velas sobre `span_ms` queda mas cerca de `target`, sin pasarse de MAX_LIMIT.

    Se usa para que el grafico de un trade se lea igual de bien dure 20 minutos o tres semanas: en vez de fijar
    el intervalo, se fija cuantas velas se quieren ver y se deduce cual pedir. Con ventanas enormes ningun
    intervalo baja de MAX_LIMIT; ahi devuelve el mas grueso ('1w') y el recorte lo hace el limit.
    """
    if span_ms <= 0:
        return "1m"
    cabe = [i for i in INTERVALS if span_ms / INTERVAL_MS[i] <= MAX_LIMIT]
    if not cabe:
        return INTERVALS[-1]
    return min(cabe, key=lambda i: abs(span_ms / INTERVAL_MS[i] - target))


def build_range_url(symbol: str, interval: str, start_ms: int, end_ms: int, limit: int,
                    base_url: str = BASE_URL) -> str:
    """URL de una ventana cerrada. `endTime` de Binance es inclusivo, asi que se pide hasta end_ms - 1."""
    query = urllib.parse.urlencode({
        "symbol": to_binance_symbol(symbol), "interval": interval,
        "startTime": start_ms, "endTime": end_ms - 1, "limit": limit,
    })
    return f"{base_url}/fapi/v1/klines?{query}"


def parse_klines(body: bytes) -> list[dict[str, Any]]:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise KlinesError(f"respuesta no es JSON: {body[:200]!r}") from exc
    if not isinstance(payload, list):
        raise KlinesError(f"respuesta de klines no es una lista: {body[:200]!r}")
    out = []
    for k in payload:
        if not isinstance(k, list) or len(k) < 6:
            raise KlinesError(f"kline con formato inesperado: {k!r}")
        try:
            out.append({
                "t": int(k[0]) // 1000,  # segundos UTC, lo que espera lightweight-charts
                "o": float(k[1]), "h": float(k[2]), "l": float(k[3]), "c": float(k[4]), "v": float(k[5]),
            })
        except (TypeError, ValueError) as exc:
            raise KlinesError(f"kline con valores invalidos: {k!r}") from exc
    return out


async def fetch_klines(
    symbol: str, interval: str, limit: int, *, http_get: HttpGet | None = None, timeout_s: float = 10.0
) -> list[dict[str, Any]]:
    if interval not in INTERVALS:
        raise ValueError(f"interval debe ser uno de {INTERVALS}, recibido {interval!r}")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit debe estar entre 1 y {MAX_LIMIT}, recibido {limit}")
    url = build_url(symbol, interval, limit)
    try:
        status, body = await asyncio.to_thread(http_get or _urllib_get, url, timeout_s)
    except Exception as exc:  # noqa: BLE001 - PriceSourceError u otro fallo de red
        raise KlinesError(str(exc)) from exc
    if status != 200:
        raise KlinesError(f"HTTP {status} de Binance: {body[:200]!r}")
    return parse_klines(body)


async def fetch_klines_range(
    symbol: str, interval: str, start_ms: int, end_ms: int, *,
    http_get: HttpGet | None = None, timeout_s: float = 10.0,
) -> list[dict[str, Any]]:
    """Velas con apertura en [start_ms, end_ms) de una ventana historica.

    Se filtra el borde en casa ademas de pedirlo acotado: Binance devuelve la vela que CONTIENE a `endTime`,
    asi que sin el filtro se colaria una vela que arranca despues del final de la ventana.
    """
    if interval not in INTERVALS:
        raise ValueError(f"interval debe ser uno de {INTERVALS}, recibido {interval!r}")
    if end_ms <= start_ms:
        raise ValueError(f"ventana vacia: start_ms={start_ms} end_ms={end_ms}")
    paso = INTERVAL_MS[interval]
    limit = max(1, min(MAX_LIMIT, (end_ms - start_ms + paso - 1) // paso))
    url = build_range_url(symbol, interval, start_ms, end_ms, limit)
    try:
        status, body = await asyncio.to_thread(http_get or _urllib_get, url, timeout_s)
    except Exception as exc:  # noqa: BLE001 - PriceSourceError u otro fallo de red
        raise KlinesError(str(exc)) from exc
    if status != 200:
        raise KlinesError(f"HTTP {status} de Binance: {body[:200]!r}")
    return [k for k in parse_klines(body) if start_ms <= k["t"] * 1000 < end_ms]
