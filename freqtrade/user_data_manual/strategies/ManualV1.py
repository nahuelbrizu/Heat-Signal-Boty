"""
Operaciones MANUALES del panel en Freqtrade DRY-RUN (`heatsignal-freqtrade-manual`, API 127.0.0.1:18084).

Cuarta instancia, separada de los bots de estrategias: dinero simulado, precios reales de Binance futuros, sin API
keys. Esta estrategia NO opera sola:
  - no genera senales de entrada ni de salida;
  - `confirm_trade_entry` rechaza todo lo que no tenga un tag manual valido (solo entra lo que manda el panel por
    forceenter, `heatsignal/paper/manual.py`);
  - el apalancamiento sale del tag (el panel lo limita con la revision de riesgo);
  - stop y toma de ganancia por operacion, del tag, en `custom_exit` (se revisa en cada iteracion del bot, con el
    precio actual; no es una orden en el exchange: en un salto el cierre puede quedar peor que el stop);
  - el cierre a mano es `forceexit` desde el panel.

Solo libreria estandar + la interfaz de Freqtrade (corre en el venv de Freqtrade, sin el paquete heatsignal).
"""

from __future__ import annotations

import re

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy

# >>> tag manual: bloque identico en ManualV1.py, DonchianEnsembleV1.py y heatsignal/paper/manual.py (test_manual.py)
MANUAL_TAG_RE = re.compile(r"^man:([0-9a-f]{8}):([1-9]):([0-9]{1,4}):([0-9]{1,5})$")
MANUAL_EXIT_STOP = "manual_stop"
MANUAL_EXIT_TAKE = "manual_toma"


def is_manual_tag(tag) -> bool:
    return bool(tag) and str(tag).startswith("man:")


def decode_manual_tag(tag):
    """'man:1a2b3c4d:2:150:300' -> {'id': '1a2b3c4d', 'leverage': 2, 'stop': 0.015, 'take': 0.03}; None si no es valido.

    stop / take: movimiento del precio desde la entrada (fraccion; 150 bp = 1,5 %). 0 = sin stop / sin toma."""
    m = MANUAL_TAG_RE.match(str(tag or "").strip())
    if not m:
        return None
    return {"id": m.group(1), "leverage": int(m.group(2)), "stop": int(m.group(3)) / 10_000,
            "take": int(m.group(4)) / 10_000}


def manual_exit_reason(tag, current_profit, leverage):
    """Stop o toma de una operacion manual. current_profit es el de Freqtrade (sobre el margen: incluye apalancamiento
    y comisiones); dividido por el apalancamiento da ~ el movimiento del precio a favor."""
    d = decode_manual_tag(tag)
    if d is None:
        return None
    move = float(current_profit) / max(float(leverage or 1.0), 1.0)
    if d["stop"] and move <= -d["stop"]:
        return MANUAL_EXIT_STOP
    if d["take"] and move >= d["take"]:
        return MANUAL_EXIT_TAKE
    return None
# <<< tag manual


class ManualV1(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "5m"
    can_short = True
    stoploss = -0.99            # el stop de cada operacion va en el tag (custom_exit)
    minimal_roi = {"0": 100.0}  # sin ROI
    use_exit_signal = False
    process_only_new_candles = True
    startup_candle_count = 0

    def populate_indicators(self, dataframe, metadata: dict):
        return dataframe

    def populate_entry_trend(self, dataframe, metadata: dict):
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        return dataframe

    def populate_exit_trend(self, dataframe, metadata: dict):
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        return dataframe

    def custom_exit(self, pair: str, trade: Trade, current_time, current_rate: float, current_profit: float,
                    **kwargs):
        return manual_exit_reason(trade.enter_tag, current_profit, trade.leverage)

    def confirm_trade_entry(self, pair: str, order_type: str, amount: float, rate: float, time_in_force: str,
                            current_time, entry_tag, side: str, **kwargs) -> bool:
        return decode_manual_tag(entry_tag) is not None

    def leverage(self, pair: str, current_time, current_rate: float, proposed_leverage: float, max_leverage: float,
                 entry_tag, side: str, **kwargs) -> float:
        d = decode_manual_tag(entry_tag)
        return float(min(d["leverage"], max_leverage)) if d else 1.0
