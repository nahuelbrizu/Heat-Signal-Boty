"""
donchian-ensemble-v2 en Freqtrade: la v1 congelada + SL/TP obligatorio en cada operacion.

Pedido del usuario (2026-10-26, reafirmado el 2026-12-27): "siempre tiene que poner un take profit y un stop loss
... para asi dejarlas corriendo hasta que uno salte y cierre la operacion" / "si la estrategia se cumple deberiamos
tener claras nuestras ganancias y tener claro lo que podemos perder".

SENALES: identicas a la v1. Esta clase HEREDA de DonchianEnsembleV1 y no toca `donchian_target` ni el objetivo de
posicion: si cambiara la regla de entrada, la comparacion contra la v1 del laboratorio no mediria el efecto del
SL/TP sino dos estrategias distintas. Lo unico que cambia es COMO SE SALE, con la misma regla que las -v2 del
laboratorio (backend/src/heatsignal/lab/sltp.py, constantes importadas a mano abajo porque el venv de Freqtrade no
tiene el paquete heatsignal):

  - distancia del stop  f = clip(3 * ATR(14) / precio_de_entrada, 8 %, 20 %), ATR Wilder de la ultima vela CERRADA
    de 4h (la temporalidad de la base), identico a `heatsignal.lab.features.atr`;
  - stop     = entrada * (1 - f)       (solo long: can_short = False, como la v1)
  - objetivo = entrada * (1 + 2 * f)   -> relacion fija 1:2
  - la operacion cierra SOLO por stop o por objetivo: sin salida por canal, por tiempo ni por rebalanceo;
  - una operacion por par a la vez y SIN piramidar: la v1 ajusta el tamano con el objetivo de volatilidad, la -v2
    del lab congela el tamano de la entrada ("las entradas nuevas se ignoran, una por vez").

El valor de f se congela al entrar y viaja en el `enter_tag` (`dch:<f en puntos basicos>`), no en memoria: asi
sobrevive a un reinicio del bot y queda escrito junto al trade en la base de Freqtrade. Es el mismo recurso que usa
HypothesisBridgeV1 con su vencimiento y ManualV1 con su stop/toma.

Y los dos niveles se ponen ADEMAS como ordenes en el exchange (ver el bloque RET_OK/REVALIDA_S mas abajo): los
callbacks locales solo valen mientras el proceso este vivo, y este bot ya se murio una vez sin que nadie se
enterara por doce dias.

POR QUE: la v1 cerro 30 operaciones, TODAS perdedoras, siempre por `canal`. Cuando el canal se da vuelta el precio
ya recorrio el ancho del canal en contra, asi que esa era la perdida MINIMA de cada salida; y las ganadoras nunca
cerraban (seguian abiertas hasta 19 dias). El stop corta antes en los casos malos y el objetivo cobra los buenos
sin esperar a que el canal se de vuelta.

DIFERENCIAS CONOCIDAS con el laboratorio (para medir la paridad, no para disimularlas):
  - el lab decide el toque con velas de 1m y ejecuta al open siguiente; aca el stop lo evalua Freqtrade en su
    ciclo y el objetivo se chequea en cada iteracion, a precio de mercado;
  - el lab no cobra comisiones de entrada en el nivel exacto; Freqtrade si.

Solo libreria estandar + numpy/pandas + la interfaz de Freqtrade (el venv de Freqtrade no tiene heatsignal).
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime

import pandas as pd
from DonchianEnsembleV1 import DonchianEnsembleV1, is_manual_tag, manual_exit_reason
from freqtrade.persistence import Trade
from freqtrade.strategy import stoploss_from_open

logger = logging.getLogger(__name__)

# Copia literal de heatsignal/lab/sltp.py (SL_ATR, ATR_N, SL_MIN, SL_MAX, RR). Un test compara los dos lados.
SL_ATR = 3.0
ATR_N = 14
SL_MIN = 0.08
SL_MAX = 0.20
RR = 2.0

# 1 a 5 digitos, no 3 a 5: quien decide si un f es plausible es TAG_MIN/TAG_MAX, no la cantidad de digitos.
# El {3,5} daba por sentado que el stop nunca baja del 1 % (100 bps), cierto con la banda vieja (piso 800 bps) y
# con la de 4h (piso 360 bps) pero FALSO desde las intradia: en 30m el piso de la banda es 92,5 bps, o sea dos
# digitos. Se vio en vivo el 2026-12-31 a los 4 minutos de arrancar el bot de 30m: TRX (el simbolo de menos
# volatilidad, el que se clava en el piso) entro con `dch:92`, el regex no lo reconocio como tag propio y
# `custom_exit` cerro la operacion a los 16 segundos por "tag invalido". El regex solo contesta "este tag es de
# esta familia?"; el rango de sanidad contesta "el numero es plausible?". Un test ata los dos.
TAG_RE = re.compile(r"^dch:([0-9]{1,5})$")
EXIT_TARGET = "objetivo"
EXIT_BAD_TAG = "dch_tag_invalido"

# --- stop y objetivo COMO ORDENES EN EL EXCHANGE -----------------------------------------------------------
# custom_stoploss y custom_exit solo corren mientras el proceso de Freqtrade este vivo. El 2026-12-15 este
# mismo bot se murio con 53 min de desfasaje de reloj (InvalidNonce) y nadie se entero por doce dias: en esa
# ventana las posiciones habrian quedado sin ninguna proteccion. Y el 2026-12-29 se vieron tres posiciones
# abiertas en Bybit con stopLoss='' y takeProfit='': los niveles existian solo en memoria del bot.
#
# Freqtrade sabe poner el stop en el exchange (`stoploss_on_exchange`) pero NO el objetivo: `takeProfit` no
# aparece una sola vez en todo el paquete (verificado en 2026.9). Asi que los dos van por la misma via nativa
# de Bybit, `POST /v5/position/trading-stop`, que los deja pegados a la posicion (es lo que muestra la pantalla
# de Bybit como TP/SL). Una sola llamada, un solo mecanismo: con `stoploss_on_exchange` ademas habria DOS stops
# compitiendo y una orden reduce-only colgada cuando dispara cualquiera de los dos.
#
# Los callbacks locales se dejan como estan: son la segunda linea de defensa si la llamada al exchange falla.
RET_OK = frozenset({0, 34040})  # 34040 = "not modified": ya estaban puestos con estos mismos valores
REVALIDA_S = 900.0              # se reintenta cada 15 min aunque haya dado bien: si alguien los borro, vuelven
RET_RE = re.compile(r'"retCode"\s*:\s*(-?\d+)')


def niveles_tpsl(open_rate: float, f: float, is_short: bool) -> tuple[float, float]:
    """(stop, objetivo) absolutos. Misma regla que custom_stoploss/custom_exit, sobre el precio de entrada."""
    lado = -1.0 if is_short else 1.0
    return open_rate * (1 - lado * f), open_rate * (1 + lado * RR * f)


def codigo_ret(texto: str) -> int | None:
    """retCode de un error de ccxt, que llega como texto. None si el mensaje no trae ninguno."""
    m = RET_RE.search(str(texto))
    return int(m.group(1)) if m else None


def hay_que_aplicar(previo: tuple[str, str, float] | None, sl: str, tp: str, ahora: float,
                    revalida: float = REVALIDA_S) -> bool:
    """True si hay que llamar al exchange: nunca se aplico, cambiaron los niveles, o vencio la revalidacion."""
    if previo is None:
        return True
    sl_viejo, tp_viejo, visto = previo
    return (sl_viejo, tp_viejo) != (sl, tp) or (ahora - visto) >= revalida


def atr_wilder(df: pd.DataFrame, n: int = ATR_N) -> pd.Series:
    """ATR de Wilder, identico a `heatsignal.lab.features.atr` (mismo alpha, mismo min_periods)."""
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def sl_fraction(ref: float, atr: float, lo: float = SL_MIN, hi: float = SL_MAX) -> float | None:
    """f = clip(3 * ATR / precio, lo, hi). None si no hay ATR todavia (velas de calentamiento).

    `lo`/`hi` son la banda DE ENTRADA: con que recorte se elige f al abrir. Las versiones posteriores la
    recalibran por temporalidad (ver DonchianEnsembleV3); por eso es parametro y no constante.
    """
    try:
        ref, atr = float(ref), float(atr)
    except (TypeError, ValueError):
        return None
    if not (ref > 0 and atr > 0) or ref != ref or atr != atr:  # != consigo mismo = NaN
        return None
    return float(min(max(SL_ATR * atr / ref, lo), hi))


def encode_tag(f: float) -> str:
    """0.1234 -> 'dch:1234' (puntos basicos). Redondea al bps; el error maximo es 0,005 % del precio."""
    return f"dch:{int(round(float(f) * 10_000))}"


# Rango de SANIDAD del tag, que NO es la banda de entrada. Son dos preguntas distintas y antes estaban
# mezcladas: "este tag lo escribio esta familia de estrategias?" y "el f entra en la banda que uso HOY para
# abrir?". El tag es el registro historico de con que nacio la operacion; recalibrar la banda no puede dejar
# huerfanas a las operaciones ya abiertas. Con la banda de entrada como validador, al bajar el piso de 8 % a
# 3,6 % (v3) toda operacion vieja con dch:800 habria seguido valida, pero una nueva con dch:525 la habria
# rechazado la v2 y `custom_exit` la habria cerrado al instante por "tag invalido". Esto lo separa.
TAG_MIN = 0.0010   # 0,10 %: por debajo, el costo de ida y vuelta (0,14 %) se come el stop entero
TAG_MAX = 0.30     # 30 %: ninguna version de esta familia pone un stop mas ancho


def decode_tag(tag: str | None) -> float | None:
    """'dch:1234' -> 0.1234; None si no es un tag de esta estrategia (manual, v1 vieja, vacio) o si el numero
    no es una distancia de stop plausible. NO se valida contra la banda de entrada: ver TAG_MIN/TAG_MAX."""
    if not tag:
        return None
    m = TAG_RE.match(str(tag).strip())
    if m is None:
        return None
    f = int(m.group(1)) / 10_000
    return f if TAG_MIN <= f <= TAG_MAX else None


class DonchianEnsembleV2(DonchianEnsembleV1):
    INTERFACE_VERSION = 3

    # -0.20 = el f mas ancho posible: es el PISO de seguridad. custom_stoploss lo ajusta al f real de cada
    # operacion, que siempre es <= 0.20, o sea que siempre aprieta (Freqtrade nunca afloja un stop).
    # Va como literal y no como -SL_MAX porque el panel lo lee con ast.literal_eval; un test ata los dos valores.
    stoploss = -0.20
    minimal_roi = {"0": 100}        # el objetivo lo pone custom_exit con el f del tag, no un ROI fijo
    use_custom_stoploss = True
    # TIENE que quedar en True: en freqtrade/strategy/interface.py (should_exit) `custom_exit` se llama DENTRO de
    # `if self.use_exit_signal:`. Con False el stop seguiria andando pero el OBJETIVO no se evaluaria nunca, que es
    # la mitad del pedido. La salida por canal se anula no emitiendo la senal (populate_exit_trend mas abajo):
    # como `exit_` siempre es falso, el flujo cae siempre en la rama de custom_exit.
    use_exit_signal = True
    position_adjustment_enable = False   # sin piramidar ni rebalancear (la v1 si lo hace)
    max_entry_position_adjustment = 0

    # Banda DE ENTRADA (con que recorte se elige f al abrir). Va como atributo de clase y no como constante de
    # modulo para que una version posterior la recalibre cambiando dos numeros y nada mas: la v3 la mueve a la
    # medida real de 4h. No valida tags viejos; de eso se ocupan TAG_MIN/TAG_MAX.
    SL_LO = SL_MIN
    SL_HI = SL_MAX

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        # trade_id -> (stop, objetivo, cuando se confirmo). Solo cache: si se pierde (reinicio), la proxima
        # vuelta de custom_stoploss los vuelve a mandar y Bybit contesta 34040 si ya estaban.
        self._tpsl: dict[int, tuple[str, str, float]] = {}

    def _poner_tpsl_en_el_exchange(self, trade: Trade) -> None:
        """Deja el stop y el objetivo pegados a la posicion en Bybit. No levanta: si falla, quedan los
        callbacks locales y se reintenta en la vuelta siguiente, con el motivo en el log."""
        if self.config.get("dry_run", True):
            return  # en dry-run no hay posicion que proteger; los callbacks locales alcanzan
        if is_manual_tag(trade.enter_tag):
            return  # las manuales del panel tienen su propio manejo (manual_exit_reason)
        f = decode_tag(trade.enter_tag)
        if f is None or not trade.open_rate or trade.id is None:
            return
        ex = getattr(self.dp, "_exchange", None)
        api = getattr(ex, "_api", None)
        if api is None or getattr(api, "id", "") != "bybit":
            return  # otro exchange: trading-stop es de la API v5 de Bybit
        sl, tp = niveles_tpsl(float(trade.open_rate), f, bool(trade.is_short))
        try:
            sl_s = str(ex.price_to_precision(trade.pair, sl))
            tp_s = str(ex.price_to_precision(trade.pair, tp))
            simbolo = api.market(trade.pair)["id"]
        except Exception as exc:  # par sin mercado cargado todavia
            logger.warning("tpsl %s: no se pudo armar el pedido (%s)", trade.pair, exc)
            return
        ahora = time.time()
        if not hay_que_aplicar(self._tpsl.get(trade.id), sl_s, tp_s, ahora):
            return
        try:
            resp = api.privatePostV5PositionTradingStop({
                "category": "linear", "symbol": simbolo, "tpslMode": "Full", "positionIdx": 0,
                "stopLoss": sl_s, "takeProfit": tp_s, "slTriggerBy": "LastPrice", "tpTriggerBy": "LastPrice"})
            codigo = int(resp.get("retCode") or 0)
        except Exception as exc:
            # ccxt levanta con el cuerpo de Bybit adentro: 34040 ("not modified") es exito, no una falla.
            codigo = codigo_ret(exc) if codigo_ret(exc) is not None else -1
            if codigo not in RET_OK:
                logger.warning("tpsl %s: Bybit rechazo stop=%s objetivo=%s (%s)", trade.pair, sl_s, tp_s,
                               str(exc)[:200])
                return
        if codigo in RET_OK:
            if self._tpsl.get(trade.id) is None:
                logger.info("tpsl %s: stop=%s objetivo=%s puestos en el exchange", trade.pair, sl_s, tp_s)
            self._tpsl[trade.id] = (sl_s, tp_s, ahora)
        else:
            logger.warning("tpsl %s: retCode %s al poner stop=%s objetivo=%s", trade.pair, codigo, sl_s, tp_s)

    def order_filled(self, pair: str, trade: Trade, order, current_time: datetime, **kwargs) -> None:
        # Se llama para TODA orden que se llena (entrada, salida, stop, ajuste); los niveles se ponen cuando
        # la posicion recien nace, que es el momento en que queda desprotegida.
        if getattr(order, "ft_order_side", None) == trade.entry_side:
            self._poner_tpsl_en_el_exchange(trade)

    def populate_indicators(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        dataframe = super().populate_indicators(dataframe, metadata)
        dataframe["atr"] = atr_wilder(dataframe)
        # f de la vela: se decide al cierre, igual que el objetivo de posicion, y se ejecuta en la siguiente.
        dataframe["sl_f"] = [sl_fraction(c, a, self.SL_LO, self.SL_HI)
                              for c, a in zip(dataframe["close"], dataframe["atr"])]
        return dataframe

    def populate_entry_trend(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        # Entra donde entraba la v1 Y ADEMAS hay ATR: sin ATR no hay stop, y sin stop no se abre la operacion.
        entra = (dataframe["target"] > 0) & dataframe["sl_f"].notna()
        dataframe.loc[entra, "enter_long"] = 1
        dataframe.loc[entra, "enter_tag"] = [encode_tag(f) for f in dataframe.loc[entra, "sl_f"]]
        return dataframe

    def populate_exit_trend(self, dataframe: pd.DataFrame, metadata: dict) -> pd.DataFrame:
        # Sin senal de canal: se deja la columna explicitamente en 0 (no se hereda la de la v1). Asi `exit_` es
        # siempre falso y `should_exit` cae en custom_exit, que es quien pone el objetivo.
        dataframe["exit_long"] = 0
        return dataframe

    def custom_stake_amount(self, pair: str, current_time: datetime, current_rate: float, proposed_stake: float,
                            min_stake: float | None, max_stake: float, leverage: float, entry_tag: str | None,
                            side: str, **kwargs) -> float:
        # El tamano es el de la v1 en el momento de entrar (objetivo de volatilidad); lo que la -v2 no hace es
        # moverlo despues. Se reusa tal cual para no introducir una segunda diferencia con la v1.
        return super().custom_stake_amount(pair, current_time, current_rate, proposed_stake, min_stake, max_stake,
                                           leverage, entry_tag, side, **kwargs)

    def adjust_trade_position(self, trade: Trade, current_time: datetime, current_rate: float, current_profit: float,
                              min_stake: float | None, max_stake: float, current_entry_rate: float,
                              current_exit_rate: float, current_entry_profit: float, current_exit_profit: float,
                              **kwargs):
        return None  # la -v2 no ajusta: el tamano queda como entro

    def custom_stoploss(self, pair: str, trade: Trade, current_time: datetime, current_rate: float,
                        current_profit: float, after_fill: bool = False, **kwargs) -> float:
        """Stop FIJO en entrada * (1 - f). `stoploss_from_open` lo traduce a la referencia que pide Freqtrade
        (relativa al precio actual) y se encarga del apalancamiento."""
        if is_manual_tag(trade.enter_tag):
            return -0.99  # operacion manual del panel: su stop lo maneja manual_exit_reason, no la estrategia
        # Se cura solo: esto corre en cada vuelta del bot para cada operacion abierta, asi que si la llamada de
        # order_filled fallo, el bot se reinicio o alguien borro el TP/SL a mano, vuelven a quedar puestos. La
        # cache de `hay_que_aplicar` evita pegarle a la API en cada iteracion: como mucho una vez cada 15 min.
        self._poner_tpsl_en_el_exchange(trade)
        f = decode_tag(trade.enter_tag)
        if f is None:
            return -0.99  # tag ilegible: no se inventa un stop; custom_exit la cierra en esta misma iteracion
        return stoploss_from_open(-f, current_profit, is_short=trade.is_short, leverage=trade.leverage or 1.0)

    def custom_exit(self, pair: str, trade: Trade, current_time: datetime, current_rate: float,
                    current_profit: float, **kwargs):
        if is_manual_tag(trade.enter_tag):
            return manual_exit_reason(trade.enter_tag, current_profit, trade.leverage)
        f = decode_tag(trade.enter_tag)
        if f is None:
            # Un trade sin f legible no tiene niveles: no se puede saber donde estan su stop ni su objetivo, y la
            # orden del usuario es que TODA operacion los tenga. Se cierra en vez de dejarla corriendo a ciegas.
            return EXIT_BAD_TAG
        # current_profit viene sobre el margen (incluye apalancamiento); dividirlo da el movimiento del precio.
        move = float(current_profit) / max(float(trade.leverage or 1.0), 1.0)
        return EXIT_TARGET if move >= RR * f else None

    def confirm_trade_exit(self, pair: str, trade: Trade, order_type: str, amount: float, rate: float,
                           time_in_force: str, exit_reason: str, current_time: datetime, **kwargs) -> bool:
        return super().confirm_trade_exit(pair, trade, order_type, amount, rate, time_in_force, exit_reason,
                                          current_time, **kwargs)
