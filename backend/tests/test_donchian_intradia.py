"""
Donchian30mV1 / Donchian1hV1: la regla del canal con HORIZONTE MAS CORTO, para el bot demo de Bybit.

Pedido del usuario el 2026-12-31: "que empiece a operar en velas mas pequenas, para tener mas datos para
entrenar a nuestros traders". Temporalidades que eligio: 30m y 1h.

Lo que se verifica sin levantar Freqtrade:
  - la banda del stop de cada clase es EXACTAMENTE la que midio el laboratorio para SU temporalidad;
  - el `stoploss` de clase (que el panel lee con ast.literal_eval) coincide con el techo de esa banda;
  - los canales NO se multiplicaron: siguen contados en velas, que es lo que acorta el horizonte y da mas
    operaciones (multiplicarlos habria dado la misma cantidad con mejor precision, que no es lo pedido);
  - las barras por ano salen de la temporalidad y no del literal de 4h de la v1, que es el bug silencioso que
    clavaria el dimensionado por volatilidad en el tope;
  - la v1 y la v3 quedan intactas;
  - una operacion abierta por la v3 (tag dch:800, 4h) sigue teniendo niveles bajo las intradia: si no, al
    convivir en la misma base `custom_exit` la cerraria al instante por "tag invalido".
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STRATS = ROOT / "freqtrade/user_data/strategies"
INTRA_PATH = STRATS / "DonchianIntradia.py"
V1_PATH = STRATS / "DonchianEnsembleV1.py"

CLASES = {"Donchian30mV1": "30m", "Donchian1hV1": "1h"}


def _consts(path: Path) -> dict:
    out = {}
    for st in ast.parse(path.read_text()).body:
        if isinstance(st, ast.Assign) and isinstance(st.targets[0], ast.Name):
            try:
                out[st.targets[0].id] = ast.literal_eval(st.value)
            except ValueError:
                pass
    return out


def _attrs(path: Path, clase: str, consts: dict | None = None) -> dict:
    consts = consts or {}
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.ClassDef) and node.name == clase:
            out = {}
            for st in node.body:
                if isinstance(st, ast.Assign) and isinstance(st.targets[0], ast.Name):
                    nombre = st.targets[0].id
                    if isinstance(st.value, ast.Name) and st.value.id in consts:
                        out[nombre] = consts[st.value.id]
                        continue
                    try:
                        out[nombre] = ast.literal_eval(st.value)
                    except ValueError:
                        pass
            return out
    raise AssertionError(f"no se encontro la clase {clase}")


@pytest.mark.parametrize("clase,tf", sorted(CLASES.items()))
def test_the_band_is_exactly_what_the_lab_measured_for_that_timeframe(clase: str, tf: str) -> None:
    """Los numeros estan copiados a mano porque el venv de Freqtrade no tiene heatsignal. Si los dos lados se
    separan, el bot en vivo deja de operar la regla que el laboratorio simula y no hay contra que comparar."""
    from heatsignal.lab import sltp

    a = _attrs(INTRA_PATH, clase, _consts(INTRA_PATH))
    lo_lab, hi_lab = sltp.BANDA_MEDIDA[tf]
    assert a["timeframe"] == tf
    assert a["SL_LO"] == pytest.approx(lo_lab), f"{clase}: piso {a['SL_LO']} vs medido {lo_lab}"
    assert a["SL_HI"] == pytest.approx(hi_lab), f"{clase}: techo {a['SL_HI']} vs medido {hi_lab}"


@pytest.mark.parametrize("clase,tf", sorted(CLASES.items()))
def test_the_class_stoploss_is_the_ceiling_of_its_own_band(clase: str, tf: str) -> None:
    """El `stoploss` va como literal (el panel lo lee con ast.literal_eval, que no entiende el menos unario),
    asi que nada mas que este test impide que quede con el numero de otra temporalidad."""
    a = _attrs(INTRA_PATH, clase, _consts(INTRA_PATH))
    assert a["stoploss"] == pytest.approx(-a["SL_HI"]), f"{clase}: stoploss {a['stoploss']} vs -{a['SL_HI']}"


@pytest.mark.parametrize("clase,tf", sorted(CLASES.items()))
def test_the_panel_ficha_matches_the_strategy_file(clase: str, tf: str) -> None:
    from heatsignal.lab.exits import FREQTRADE_EXITS

    a = _attrs(INTRA_PATH, clase, _consts(INTRA_PATH))
    ficha = FREQTRADE_EXITS[clase]
    assert ficha["stoploss"] == pytest.approx(a["stoploss"])
    assert ficha["strategy_id"] == f"donchian-intradia-{tf}-v1"


def test_the_channels_were_not_rescaled_because_that_is_the_whole_point() -> None:
    """Si alguien "arregla" los canales multiplicandolos por la razon de temporalidades, el horizonte vuelve a
    ser el de 4h y el bot genera la MISMA cantidad de operaciones que antes: justo lo que se pidio cambiar."""
    arbol = ast.parse(INTRA_PATH.read_text())
    asignados: set[str] = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Assign):
            for t in nodo.targets:
                if isinstance(t, ast.Name):
                    asignados.add(t.id)
    prohibidos = {"CHANNELS", "VOL_WINDOW", "TARGET_VOL", "MAX_LEVERAGE"} & asignados
    assert not prohibidos, f"las intradia no tocan los canales ni el dimensionado, los heredan: {prohibidos}"
    assert list(_consts(V1_PATH)["CHANNELS"]) == [20, 40, 80, 160]


def test_bars_per_year_comes_from_the_timeframe_and_not_from_the_4h_literal() -> None:
    """El bug silencioso que habia que evitar: con BARS_PER_YEAR de 4h corriendo en 30m, la volatilidad
    anualizada sale subestimada por sqrt(8) y `scale` se clava en MAX_LEVERAGE, o sea que el dimensionado por
    volatilidad deja de dimensionar y toda entrada pasa a ser de tamano completo."""
    import pandas as pd

    # Sin importar la estrategia: el venv del backend no tiene freqtrade a proposito. Se verifica que la
    # formula sea la del laboratorio y que en 4h de exactamente el literal viejo.
    formula = 'pd.Timedelta("365D") / pd.Timedelta(timeframe)'
    assert formula in V1_PATH.read_text(), "barras_por_ano tiene que ser el mismo calculo que el laboratorio"
    # (`BARS_PER_YEAR = 6 * 365` es una cuenta, no un literal: ast.literal_eval no la resuelve, asi que se
    # compara el texto y la cuenta por separado.)
    assert "BARS_PER_YEAR = 6 * 365" in V1_PATH.read_text()
    assert 6 * 365 == pd.Timedelta("365D") / pd.Timedelta("4h") == 2190
    assert pd.Timedelta("365D") / pd.Timedelta("1h") == 24 * 365
    assert pd.Timedelta("365D") / pd.Timedelta("30m") == 48 * 365

    # Y que las intradia la usen de verdad, con SU temporalidad y no con una constante.
    assert "bars_per_year=barras_por_ano(self.timeframe)" in INTRA_PATH.read_text()


def test_a_trade_opened_by_the_4h_v3_still_has_levels_under_the_intraday_ones() -> None:
    """dch:800 (el tag de las 4 posiciones abiertas del 2026-12-30) tiene que seguir siendo legible: las
    intradia pueden convivir con la v3 en la misma cuenta de Bybit, y un tag ilegible = cierre inmediato."""
    c2 = _consts(STRATS / "DonchianEnsembleV2.py")
    tag_min, tag_max = c2["TAG_MIN"], c2["TAG_MAX"]

    # dch:800 = 8 %, el tag de las 4 posiciones abiertas el 2026-12-30 en 4h.
    assert tag_min <= 0.08 <= tag_max
    # Y al reves: la banda entera de cada intradia entra en el rango de sanidad de la familia, asi que los
    # tags que nacen en 30m y en 1h los puede leer cualquier version, incluida la v3 que corre al lado.
    consts = _consts(INTRA_PATH)
    for clase in CLASES:
        a = _attrs(INTRA_PATH, clase, consts)
        assert tag_min <= a["SL_LO"] <= a["SL_HI"] <= tag_max, f"{clase}: su banda se sale de TAG_MIN/TAG_MAX"
        # el tag se escribe redondeado al punto basico: el redondeo no puede sacarlo del rango
        assert tag_min <= round(a["SL_LO"] * 10_000) / 10_000 <= tag_max


def test_the_tag_regex_accepts_the_whole_sanity_range() -> None:
    """EL BUG DEL 2026-12-31. `TAG_RE` pedia 3 a 5 digitos, o sea que un stop de menos del 1 % no se reconocia
    como tag de la familia: TRX entro en 30m con `dch:92` (0,92 %, perfectamente dentro de TAG_MIN/TAG_MAX) y
    `custom_exit` cerro la operacion a los 16 segundos por "tag invalido". El regex y el rango de sanidad se
    contradecian y nadie los habia comparado. Este test los compara en los dos extremos y en el medio."""
    import re

    v2 = (STRATS / "DonchianEnsembleV2.py").read_text()
    m = re.search(r'TAG_RE = re\.compile\(r"(\^dch:[^"]+)"\)', v2)
    assert m, "no se encontro TAG_RE"
    tag_re = re.compile(m.group(1))
    c2 = _consts(STRATS / "DonchianEnsembleV2.py")

    # Todo f del rango de sanidad, escrito como lo escribe encode_tag, tiene que ser legible por el regex.
    for f in (c2["TAG_MIN"], 0.0092, 0.00925, 0.01433, 0.03603, 0.08, c2["TAG_MAX"]):
        bps = round(f * 10_000)
        assert tag_re.match(f"dch:{bps}"), f"f={f} -> dch:{bps} no lo reconoce el regex"

    # Y en particular los pisos y techos de TODAS las bandas medidas que la familia puede usar.
    from heatsignal.lab import sltp

    for tf, (lo, hi) in sltp.BANDA_MEDIDA.items():
        if tf in sltp.NO_VIABLES:
            continue
        for f in (lo, hi):
            if c2["TAG_MIN"] <= f <= c2["TAG_MAX"]:
                assert tag_re.match(f"dch:{round(f * 10_000)}"), f"{tf}: f={f} no lo reconoce el regex"


def test_v1_and_v3_were_left_alone() -> None:
    """Las intradia heredan; no pueden haber cambiado la calibracion de las que ya estaban pre-registradas."""
    from heatsignal.lab import sltp

    c1, c3 = _consts(V1_PATH), _consts(STRATS / "DonchianEnsembleV3.py")
    assert c1["TARGET_VOL"] == 0.15 and c1["VOL_WINDOW"] == 180 and c1["MAX_LEVERAGE"] == 1.0
    assert (c3["SL_MIN_4H"], c3["SL_MAX_4H"]) == sltp.BANDA_MEDIDA["4h"]
