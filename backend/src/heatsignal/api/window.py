"""
Velas de la ventana en que paso un trade o una hipotesis, para dibujarla con su entrada y su salida.

Dos diferencias con `/api/klines`, que sirve el grafico de mercado:

1. La ventana no esta al final de la serie sino en el pasado, asi que se pide por rango
   (`klines.fetch_klines_range`) y no por `limit`.
2. El intervalo no lo elige quien mira sino el lapso (`klines.pick_interval`): una hipotesis de 4 h y un trade
   de tres semanas tienen que leerse igual de bien.

Primero se intenta con nuestras propias velas de 1m de la base historica, de las que 5m/15m/1h se derivan
exactas (`history.klines.resample`, que descarta el bloque al que le falte un minuto en vez de inventarlo). Si
falta algun minuto de la ventana ya pasada -- la hipotesis es vieja y el archivado se llevo las velas, o el
simbolo no se graba -- se cae al REST de Binance, que es la fuente autoritativa. La eleccion se informa en
`source`: un grafico de precios que no dice de donde salio el precio no sirve para auditar nada.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..evaluation.price_source import HttpGet
from ..history.klines import MINUTE_MS, RESAMPLE_MINUTES
from .klines import INTERVAL_MS, INTERVALS, KlinesError, fetch_klines_range, pick_interval

#: Contexto que se agrega a cada lado de la ventana, como fraccion de su duracion. Sin esto la entrada queda
#: pegada al borde izquierdo y no se ve contra que venia operando el precio.
PAD_FRACTION = 0.35
#: Piso del contexto: con ventanas muy cortas (una hipotesis de 15 min) el 35 % no alcanza para ubicarse.
PAD_MIN_MS = 15 * 60_000

#: Intervalos que salen de nuestras propias velas de 1m. '4h' en adelante no: habria que juntar demasiados
#: minutos y el archivado los va borrando, asi que para esos se va derecho al REST.
LOCAL_INTERVALS = tuple(i for i in INTERVALS if i in RESAMPLE_MINUTES)

SOURCE_LOCAL = "heatsignal-klines-1m"
SOURCE_REST = "binance-futures-last"


def padded_window(start_ms: int, end_ms: int, *, fraction: float = PAD_FRACTION,
                  min_ms: int = PAD_MIN_MS) -> tuple[int, int]:
    """Ventana [start, end) ensanchada a los dos lados. No se recorta contra `now`: si la salida es reciente,
    la fuente devuelve menos velas y el grafico termina donde termina el precio."""
    if end_ms <= start_ms:
        raise ValueError(f"ventana vacia: start_ms={start_ms} end_ms={end_ms}")
    pad = max(min_ms, int((end_ms - start_ms) * fraction))
    return start_ms - pad, end_ms + pad


def _local_candles(history_db: str | Path, symbol: str, interval: str, start_ms: int, end_ms: int,
                   now_ms: int) -> list[dict[str, Any]] | None:
    """Velas propias de `interval`, o None si falta algun minuto de la parte ya pasada de la ventana.

    Se exige la ventana completa (igual que `evaluation.excursion.CandleSource`) en vez de dibujar con huecos:
    un grafico al que le faltan velas en el medio miente sobre el recorrido del precio. La parte que todavia
    no paso no se exige: un trade que cerro hace diez minutos no tiene velas del futuro.
    """
    if interval not in LOCAL_INTERVALS:
        return None
    ruta = Path(history_db)
    if not ruta.exists():
        return None
    hasta = min(end_ms, now_ms - MINUTE_MS)  # el minuto en curso todavia no cerro
    if hasta - start_ms < MINUTE_MS:
        return None

    from ..history.klines import EXCHANGE, internal_symbol, resample
    from ..history.store import open_readonly

    try:
        conn = open_readonly(ruta)
    except Exception:  # noqa: BLE001 - sin base propia se usa el REST
        return None
    try:
        filas = conn.execute(
            "SELECT open_time_ms, open, high, low, close, volume, quote_volume, n_trades, taker_buy_quote "
            "FROM klines WHERE exchange=? AND symbol=? AND interval='1m' "
            "AND open_time_ms >= ? AND open_time_ms < ? ORDER BY open_time_ms",
            (EXCHANGE, internal_symbol(symbol), start_ms, end_ms)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()

    esperadas = (hasta - start_ms) // MINUTE_MS
    if esperadas <= 0 or sum(1 for f in filas if f[0] < hasta) < esperadas:
        return None
    velas = resample(filas, RESAMPLE_MINUTES[interval])
    if not velas:
        return None
    return [{"t": int(c[0]) // 1000, "o": float(c[1]), "h": float(c[2]), "l": float(c[3]), "c": float(c[4]),
             "v": float(c[5])} for c in velas]


async def window_candles(
    symbol: str, start_ms: int, end_ms: int, *,
    history_db: str | Path | None = None,
    interval: str | None = None,
    http_get: HttpGet | None = None,
    timeout_s: float = 10.0,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """{interval, source, candles, start_ms, end_ms} de la ventana YA ensanchada que se recibe.

    `interval` fuerza el intervalo (lo usa el selector del panel); sin el lo decide el lapso.
    """
    if interval is not None and interval not in INTERVALS:
        raise ValueError(f"interval debe ser uno de {INTERVALS}, recibido {interval!r}")
    elegido = interval or pick_interval(end_ms - start_ms)
    ahora = int(time.time() * 1000) if now_ms is None else now_ms
    if history_db is not None:
        # En un hilo: abre y escanea SQLite, y el panel comparte event loop con la ingesta.
        propias = await asyncio.to_thread(_local_candles, history_db, symbol, elegido, start_ms, end_ms, ahora)
        if propias:
            return {"interval": elegido, "source": SOURCE_LOCAL, "candles": propias,
                    "start_ms": start_ms, "end_ms": end_ms}
    velas = await fetch_klines_range(symbol, elegido, start_ms, end_ms, http_get=http_get, timeout_s=timeout_s)
    return {"interval": elegido, "source": SOURCE_REST, "candles": velas,
            "start_ms": start_ms, "end_ms": end_ms}


__all__ = ["INTERVAL_MS", "KlinesError", "LOCAL_INTERVALS", "PAD_FRACTION", "SOURCE_LOCAL", "SOURCE_REST",
           "padded_window", "window_candles"]
