"""
DonchianEnsembleV2: SL/TP obligatorio en cada operacion (pedido del usuario 2026-10-26 y 2026-12-27).

Lo que se verifica sin levantar Freqtrade (el venv del backend no lo tiene): la aritmetica de los niveles y la
codificacion del tag, que son lo unico que la estrategia decide por su cuenta. El archivo se lee con `ast` para
comprobar los atributos de clase, igual que hace `test_lab_exits.py`.

La pregunta que contestan estos tests es una sola: dado un precio de entrada y un ATR, >donde quedan el stop y el
objetivo, y coinciden con los que pone el laboratorio para la misma operacion? Si los dos lados no dan lo mismo, la
simulacion -v2 del lab deja de ser el benchmark del bot en vivo y no hay contra que comparar.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
V2_PATH = ROOT / "freqtrade/user_data/strategies/DonchianEnsembleV2.py"


def _load_module():
    """Carga el archivo de la estrategia SIN importar freqtrade: solo las funciones de nivel de modulo.

    La clase hereda de IStrategy y de DonchianEnsembleV1, asi que importar el modulo entero exigiria freqtrade.
    Se compila el arbol dejando fuera los imports de freqtrade y la clase; lo que queda (atr_wilder, sl_fraction,
    encode_tag, decode_tag y las constantes) es justamente lo que se quiere probar.
    """
    tree = ast.parse(V2_PATH.read_text())
    tree.body = [n for n in tree.body
                 if not (isinstance(n, (ast.Import, ast.ImportFrom))
                         and any(a.name.startswith(("freqtrade", "DonchianEnsembleV1")) for a in
                                 (n.names if isinstance(n, ast.Import) else [ast.alias(name=n.module or "")])))
                 and not isinstance(n, ast.ClassDef)]
    mod = type(sys)("dchv2")
    exec(compile(tree, str(V2_PATH), "exec"), mod.__dict__)  # noqa: S102 - archivo del propio repo
    return mod


V2 = _load_module()


def _attrs() -> dict:
    tree = ast.parse(V2_PATH.read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "DonchianEnsembleV2":
            out = {}
            for st in node.body:
                if isinstance(st, ast.Assign) and isinstance(st.targets[0], ast.Name):
                    try:
                        out[st.targets[0].id] = ast.literal_eval(st.value)
                    except ValueError:
                        pass
            return out
    raise AssertionError("no se encontro la clase DonchianEnsembleV2")


# --------------------------------------------------------------------------- niveles

def test_stop_and_target_match_the_lab_formula() -> None:
    """La misma entrada y el mismo ATR tienen que dar el mismo stop y el mismo objetivo que `lab/sltp.py`."""
    from heatsignal.lab import sltp

    assert (V2.SL_ATR, V2.ATR_N, V2.SL_MIN, V2.SL_MAX, V2.RR) == (
        sltp.SL_ATR, sltp.ATR_N, sltp.SL_MIN, sltp.SL_MAX, sltp.RR), "las constantes se separaron del laboratorio"

    for ref, atr in ((60000.0, 1800.0), (0.27, 0.012), (150.0, 3.0), (1.0, 0.9)):
        assert V2.sl_fraction(ref, atr) == pytest.approx(sltp.sl_fraction(ref, atr))


def test_the_stop_is_three_atr_but_never_wider_than_20_or_tighter_than_8_percent() -> None:
    # 3 ATR cae dentro de la banda: manda el ATR
    assert V2.sl_fraction(1000.0, 40.0) == pytest.approx(0.12)   # 3*40/1000 = 12 %
    # ATR chico -> se usa el piso del 8 %, no un stop pegado al precio que salte con cualquier ruido
    assert V2.sl_fraction(1000.0, 5.0) == pytest.approx(V2.SL_MIN)
    # ATR enorme -> se usa el techo del 20 %: la perdida maxima por operacion queda acotada pase lo que pase
    assert V2.sl_fraction(1000.0, 500.0) == pytest.approx(V2.SL_MAX)


def test_the_target_is_always_twice_the_stop_distance() -> None:
    """La relacion 1:2 es el nucleo del pedido: saber cuanto se gana y cuanto se puede perder."""
    for ref, atr in ((60000.0, 1800.0), (0.27, 0.012), (150.0, 3.0)):
        f = V2.sl_fraction(ref, atr)
        stop, objetivo = ref * (1 - f), ref * (1 + V2.RR * f)
        assert (objetivo - ref) == pytest.approx(2 * (ref - stop))
        assert stop < ref < objetivo


def test_no_levels_without_atr_so_the_trade_is_not_opened() -> None:
    """Sin ATR no hay stop; sin stop no se abre nada. Es lo que impide una operacion sin red en el calentamiento."""
    assert V2.sl_fraction(1000.0, float("nan")) is None
    assert V2.sl_fraction(float("nan"), 10.0) is None
    assert V2.sl_fraction(1000.0, 0.0) is None
    assert V2.sl_fraction(0.0, 10.0) is None
    assert V2.sl_fraction(None, 10.0) is None


# --------------------------------------------------------------------------- tag

def test_the_tag_carries_f_so_it_survives_a_restart() -> None:
    """f viaja en el enter_tag, no en memoria: si el bot se reinicia, el stop de un trade abierto sigue siendo el
    mismo. Guardarlo en memoria significaria perder los niveles justo cuando hay posiciones abiertas."""
    for f in (0.08, 0.1234, 0.2):
        assert V2.decode_tag(V2.encode_tag(f)) == pytest.approx(f, abs=1e-4)
    assert V2.encode_tag(0.1234) == "dch:1234"


def test_a_tag_that_is_not_ours_is_rejected_instead_of_guessed() -> None:
    """Un tag de otra estrategia no se interpreta: inventarle un stop seria peor que no tenerlo."""
    for malo in (None, "", "donchian", "man:1a2b3c4d:1:200:400", "hyp:1a2b3c4d:1792000000", "dch:", "dch:abc"):
        assert V2.decode_tag(malo) is None
    # fuera de la banda 8-20 %: no lo pudo haber escrito esta estrategia, asi que no se usa
    assert V2.decode_tag("dch:700") is None
    assert V2.decode_tag("dch:2500") is None


# --------------------------------------------------------------------------- configuracion de la clase

def test_the_class_cannot_exit_by_channel_or_pyramid() -> None:
    """Las tres diferencias con la v1 que definen la -v2 del laboratorio, atadas por test para que no se vuelvan
    atras sin querer: sale solo por stop/objetivo, no piramida, y el stop esta activo."""
    a = _attrs()
    assert a["position_adjustment_enable"] is False, "la -v2 congela el tamano de la entrada"
    assert a["use_custom_stoploss"] is True
    # use_exit_signal va en True A PROPOSITO, aunque la -v2 no salga por senal: en freqtrade/strategy/interface.py
    # (should_exit) la llamada a `custom_exit` esta DENTRO de `if self.use_exit_signal:`. Ponerlo en False parece
    # lo natural -- "no quiero salida por senal" -- y deja al bot con stop pero SIN objetivo, en silencio.
    assert a["use_exit_signal"] is True, "con False, freqtrade no llama a custom_exit y el objetivo nunca dispara"
    # La salida por canal se anula de la otra forma: no emitiendo la senal.
    cuerpo = ast.unparse(next(n for n in ast.parse(V2_PATH.read_text()).body
                              if isinstance(n, ast.ClassDef) and n.name == "DonchianEnsembleV2"))
    assert "dataframe['exit_long'] = 0" in cuerpo, "populate_exit_trend tiene que dejar la senal de canal apagada"


def test_the_safety_floor_equals_the_widest_possible_stop() -> None:
    """El atributo `stoploss` es el piso: tiene que ser exactamente el f mas ancho (20 %). Si fuera mas chico,
    Freqtrade cortaria operaciones antes que su propio stop; si fuera mas grande, el piso no protegeria nada."""
    assert _attrs()["stoploss"] == pytest.approx(-V2.SL_MAX)


def test_it_is_registered_in_the_panel_exits_table() -> None:
    """El panel muestra las salidas de cada bot leyendo este registro: una estrategia sin dar de alta se mostraria
    como si no tuviera stop."""
    from heatsignal.lab import exits

    reg = exits.FREQTRADE_EXITS["DonchianEnsembleV2"]
    assert reg["stoploss"] == _attrs()["stoploss"]
    assert reg["strategy_id"] == "donchian-ensemble-v2"
