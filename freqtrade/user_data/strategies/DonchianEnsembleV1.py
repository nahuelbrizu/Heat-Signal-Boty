"""
donchian-ensemble-v1 en Freqtrade (paper trading / dry-run).

Misma regla aprobada y congelada en el laboratorio de HeatSignal (backend/src/heatsignal/lab/strategies.py,
spec_hash 86061813c7d1691c; decisions.md "Lote 1"):
  - velas de 4h; para N en (20, 40, 80, 160): el estado N se enciende cuando el close supera el maximo de las
    N velas ANTERIORES y se apaga cuando el close cae bajo el minimo de las N/2 velas anteriores;
  - objetivo bruto = promedio de los 4 estados (0, .25, .5, .75 o 1);
  - tamano por volatilidad: objetivo * target_vol / (desvio de retornos log de 180 velas * sqrt(velas por anio)),
    con tope 1x. target_vol = 0.15 (lo que eligio el walk-forward en la ultima ventana antes del holdout);
  - solo long; capital repartido en partes iguales entre los 7 pares (como el simulador del laboratorio).

Diferencias con el laboratorio (documentadas, para medir la paridad):
  - Freqtrade ejecuta al open de la vela siguiente (igual que el lab), pero los ajustes de tamano se hacen solo si
    el cambio supera REBALANCE_MIN (5% del capital del par), para no mandar ordenes minusculas.
  - El dry-run no modela slippage (el lab cargaba 2 bps por lado).

Operaciones manuales del panel (2026-12-08, solo en la demo de Bybit): un trade con tag `man:...` no es de la
estrategia. La estrategia no lo dimensiona (custom_stake_amount respeta el monto pedido), no lo ajusta
(adjust_trade_position) y no lo cierra por canal (confirm_trade_exit solo deja salir a mano, por el stop/toma del
tag o por liquidacion). Con los trades de la estrategia todo sigue igual. Mientras un trade manual esta abierto, la
estrategia no puede entrar en ese par (Freqtrade admite uno por par): el panel lo avisa antes de mandarlo.
"""

from __future__ import annotations

import re
from datetime import datetime

import numpy as np
import pandas as pd
from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy

CHANNELS = (20, 40, 80, 160)
VOL_WINDOW = 180
TARGET_VOL = 0.15
MAX_LEVERAGE = 1.0
BARS_PER_YEAR = 6 * 365
N_PAIRS = 7
REBALANCE_MIN = 0.05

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


# salidas que se aceptan para un trade manual (no la senal de canal de la estrategia)
MANUAL_OK_EXITS = {"force_exit", "emergency_exit", "liquidation", "stop_loss", "stoploss_on_exchange",
                   MANUAL_EXIT_STOP, MANUAL_EXIT_TAKE}


def barras_por_ano(timeframe: str) -> float:
    """Cuantas velas de `timeframe` entran en un ano. Identico a como lo calcula el laboratorio
    (`heatsignal.lab.strategies.donchian_ensemble`: `pd.Timedelta("365D") / pd.Timedelta(timeframe)`).

    Existe porque BARS_PER_YEAR es un literal de 4h y la misma regla corriendo en otra temporalidad necesita
    el suyo: con el numero equivocado la volatilidad anualizada sale mal por sqrt(razon) y el dimensionado por
    volatilidad deja de dimensionar (a 30m con el valor de 4h, `scale` se clava en MAX_LEVERAGE siempre).
    """
    return pd.Timedelta("365D") / pd.Timedelta(timeframe)


def donchian_target(df: pd.DataFrame, channels: tuple[int, ...] = CHANNELS, vol_window: int = VOL_WINDOW,
                    target_vol: float = TARGET_VOL, max_leverage: float = MAX_LEVERAGE,
                    bars_per_year: float = BARS_PER_YEAR) -> pd.Series:
    """Objetivo de posicion (0..1) por vela, decidido al CIERRE de esa vela (Freqtrade ejecuta en la siguiente).

    Los parametros existen para que la misma regla corra en otra temporalidad (ver DonchianIntradiaV1); los
    valores por defecto son los de la v1 en 4h, asi que llamarla sin argumentos da exactamente lo de siempre.
    """
    close, high, low = df["close"].to_numpy(), df["high"], df["low"]
    states = []
    for n in channels:
        upper = high.shift(1).rolling(n, min_periods=n).max().to_numpy()
        lower = low.shift(1).rolling(max(2, n // 2), min_periods=max(2, n // 2)).min().to_numpy()
        st = np.zeros(len(df))
        on = False
        for i in range(len(df)):
            if not on and np.isfinite(upper[i]) and close[i] > upper[i]:
                on = True
            elif on and np.isfinite(lower[i]) and close[i] < lower[i]:
                on = False
            st[i] = 1.0 if on else 0.0
        states.append(st)
    raw = pd.Series(np.mean(states, axis=0), index=df.index)
    vol = np.log(df["close"] / df["close"].shift(1)).rolling(vol_window, min_periods=vol_window).std() * np.sqrt(bars_per_year)
    scale = (target_vol / vol).clip(upper=max_leverage)
    return (raw * scale).fillna(0.0)


class DonchianEnsembleV1(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "4h"
    can_short = False
    stoploss = -0.99            # sin stop: la salida es por canal (como en el laboratorio)
    minimal_roi = {"0": 100}    # sin toma de ganancia por ROI
    use_exit_signal = True
    exit_profit_only = False
    position_adjustment_enable = True
    max_entry_position_adjustment = -1
    process_only_new_candles = True
    startup_candle_count = 400  # 160 velas de canal + 180 de volatilidad + margen

    def _target(self, dataframe: pd.DataFrame) -> pd.Series:
        """Objetivo de posicion de esta version. Un solo punto de extension: una version en otra temporalidad
        sobrescribe esto y hereda sin tocar nada mas (la v2 le agrega el ATR encima de este mismo valor)."""
        return donchian_target(dataframe)

    def populate_indicators(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        dataframe["target"] = self._target(dataframe)
        return dataframe

    def populate_entry_trend(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        dataframe.loc[dataframe["target"] > 0, ["enter_long", "enter_tag"]] = (1, "donchian")
        return dataframe

    def populate_exit_trend(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        dataframe.loc[dataframe["target"] <= 0, ["exit_long", "exit_tag"]] = (1, "canal")
        return dataframe

    def _target_now(self, pair: str) -> float:
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        return float(df["target"].iloc[-1]) if len(df) else 0.0

    def _pair_capital(self) -> float:
        return self.wallets.get_total_stake_amount() / N_PAIRS

    def custom_stake_amount(self, pair: str, current_time: datetime, current_rate: float, proposed_stake: float,
                            min_stake: float | None, max_stake: float, leverage: float, entry_tag: str | None,
                            side: str, **kwargs) -> float:
        if is_manual_tag(entry_tag):  # operacion manual del panel: el monto lo eligio el usuario
            return float(min(max(proposed_stake, min_stake or 0.0), max_stake))
        stake = self._pair_capital() * self._target_now(pair)
        return float(min(max(stake, min_stake or 0.0), max_stake))

    def adjust_trade_position(self, trade: Trade, current_time: datetime, current_rate: float, current_profit: float,
                              min_stake: float | None, max_stake: float, current_entry_rate: float,
                              current_exit_rate: float, current_entry_profit: float, current_exit_profit: float,
                              **kwargs):
        if is_manual_tag(trade.enter_tag):
            return None  # operacion manual: la estrategia no la toca
        base = self._pair_capital()
        target = self._target_now(trade.pair)
        if target <= 0:
            return None  # la salida total la hace populate_exit_trend
        delta = base * target - trade.stake_amount
        if abs(delta) < REBALANCE_MIN * base:
            return None
        if delta > 0:
            return min(delta, max_stake), "ajuste+"
        if min_stake and -delta < min_stake:
            return None
        return delta, "ajuste-"

    def leverage(self, pair: str, current_time: datetime, current_rate: float, proposed_leverage: float,
                 max_leverage: float, entry_tag: str | None, side: str, **kwargs) -> float:
        return 1.0

    def custom_exit(self, pair: str, trade: Trade, current_time: datetime, current_rate: float, current_profit: float,
                    **kwargs):
        if is_manual_tag(trade.enter_tag):
            return manual_exit_reason(trade.enter_tag, current_profit, trade.leverage)
        return None

    def confirm_trade_exit(self, pair: str, trade: Trade, order_type: str, amount: float, rate: float,
                           time_in_force: str, exit_reason: str, current_time: datetime, **kwargs) -> bool:
        if is_manual_tag(trade.enter_tag):
            return exit_reason in MANUAL_OK_EXITS
        return True
