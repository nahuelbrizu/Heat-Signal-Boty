"""
Estrategias -v3: la regla de SL/TP de las -v2 con la banda calibrada por temporalidad (2026-12-30).

Por que existen: la banda [8 %, 20 %] de las -v2 se eligio sin medir y resulta estar bien calibrada SOLO para
velas diarias. Con ATR de 1h la banda real es [1,43 %, 4,10 %], asi que el piso de 8 % es casi el DOBLE de su
techo: la operacion nace con un stop que el precio no alcanza y un objetivo al doble de eso. Se vio en los
datos: las -v2 llevan 1 a 14 operaciones CERRADAS en 40 dias contra 18 a 123 de sus v1. No duran mas; no
cierran. El SL/TP obligatorio nunca se probo de verdad fuera de la temporalidad diaria.

Lo que atan estos tests: que la -v3 cambie SOLO el recorte, que la banda corresponda a la temporalidad del ATR
(no a la de la estrategia) y que las -v2 queden congeladas.
"""

from __future__ import annotations

import pytest

from heatsignal.lab import sltp
from heatsignal.lab.strategies import (CATALOG, SLTP_BASES, SLTP_BASES_V3, SLTP_V2, SLTP_V3, sltp_id,
                                       sltp_id_v3)


def test_there_is_one_v3_per_base_and_the_ids_are_sane() -> None:
    # Hay una -v3 por base de SLTP_BASES_V3, que son las de SLTP_BASES mas las intradia. Las intradia nacen
    # sin -v2 a proposito (su banda seria 4,6 veces el movimiento tipico de la vela), asi que hay mas -v3 que
    # -v2 y la diferencia es exactamente esa lista.
    from heatsignal.lab.exits import SLTP_BASES_INTRADIA

    assert len(SLTP_V3) == len(SLTP_BASES_V3) == len(SLTP_V2) + len(SLTP_BASES_INTRADIA)
    assert set(SLTP_BASES_V3) == set(SLTP_BASES) | set(SLTP_BASES_INTRADIA)
    assert all(sid.endswith("-v3") and sid in CATALOG for sid in SLTP_V3)
    assert not set(SLTP_V3) & set(SLTP_V2), "la -v3 no puede pisar a la -v2"
    with pytest.raises(ValueError):
        sltp_id_v3("algo-v2")   # la -v3 se arma desde la v1, no desde la v2


def test_the_band_follows_the_atr_timeframe_not_the_strategy_one() -> None:
    """Una estrategia de 5min calcula su ATR sobre velas de 1h (`atr_timeframe`). Si la banda fuera la de 5min
    y el ATR el de 1h, el recorte volveria a no tener nada que ver con lo que mide: el mismo bug con otra cara.
    """
    cinco = [b for b in SLTP_BASES if CATALOG[b][0].timeframe == "5min"]
    assert cinco, "si ya no hay bases de 5min, este test perdio su caso"
    for base in cinco:
        sp = CATALOG[sltp_id_v3(base)][0]
        assert sp.timeframe == "5min"                      # la estrategia sigue siendo de 5min
        assert (sp.params["sl_min"], sp.params["sl_max"]) == sltp.banda("1h")   # pero la banda es la del ATR


def test_every_v3_uses_the_measured_band_of_its_atr_timeframe() -> None:
    for base in SLTP_BASES:
        b = CATALOG[base][0]
        sp = CATALOG[sltp_id_v3(base)][0]
        tf = sltp.atr_timeframe(b.timeframe, b.params)
        assert (sp.params["sl_min"], sp.params["sl_max"]) == sltp.banda(tf), f"{sp.strategy_id}: banda equivocada"


def test_v3_changes_the_clip_and_nothing_else() -> None:
    """Si cambiara el ATR, la relacion 1:2 o la guardia de liquidacion, la comparacion con la -v2 no mediria el
    efecto de la calibracion sino dos reglas distintas."""
    for base in SLTP_BASES:
        v2, v3 = CATALOG[sltp_id(base)][0], CATALOG[sltp_id_v3(base)][0]
        assert v2.timeframe == v3.timeframe and v2.direction == v3.direction
        assert v2.family == v3.family and v2.needs == v3.needs and v2.grid == v3.grid
        for k in ("sl_atr", "atr_n", "rr", "mmr", "liq_buffer", "base", "base_hash"):
            assert v2.params[k] == v3.params[k], f"{base}: la -v3 toco {k}"
        assert CATALOG[sltp_id(base)][1] is CATALOG[sltp_id_v3(base)][1], "las dos corren la MISMA regla"


def test_the_v2_band_stays_frozen() -> None:
    """Se versiona, no se edita: las -v2 ya estaban pre-registradas (CLAUDE.md, anti-p-hacking)."""
    assert (sltp.SL_MIN, sltp.SL_MAX) == (0.08, 0.20)
    for base in SLTP_BASES:
        p = CATALOG[sltp_id(base)][0].params
        assert (p["sl_min"], p["sl_max"]) == (0.08, 0.20), f"{base}: alguien edito la -v2"


def test_v3_is_backtestable_which_is_the_point() -> None:
    """Las -v2 son solo hacia adelante (backtestable=False) y por eso tienen 40 dias de muestra en vez de 439.
    Con la banda arreglada, poder correrlas contra la historia es lo que las hace utiles."""
    for sid in SLTP_V3:
        assert CATALOG[sid][0].backtestable is True
    for sid in SLTP_V2:
        assert CATALOG[sid][0].backtestable is False, "la -v2 sigue siendo solo hacia adelante"


def test_the_daily_band_also_moved_a_little() -> None:
    """Hasta en 1D, donde la banda vieja estaba bien, los percentiles medidos no son exactamente 8/20: la -v3
    usa los medidos. Que el cambio sea chico ahi es la prueba de que el metodo es razonable."""
    diarias = [b for b in SLTP_BASES if sltp.atr_timeframe(CATALOG[b][0].timeframe, CATALOG[b][0].params) == "1D"]
    assert diarias
    p = CATALOG[sltp_id_v3(diarias[0])][0].params
    assert p["sl_min"] == pytest.approx(0.10367) and p["sl_max"] == pytest.approx(0.21895)
    assert abs(p["sl_min"] - sltp.SL_MIN) < 0.03 and abs(p["sl_max"] - sltp.SL_MAX) < 0.03


def test_the_description_says_the_actual_band() -> None:
    """La ficha del panel la lee de aca: si dijera '8 %, 20 %' para todas, mentiria en 29 de 30."""
    for base in SLTP_BASES:
        sp = CATALOG[sltp_id_v3(base)][0]
        assert f"{100 * sp.params['sl_min']:.2f} %" in sp.description
        assert f"{100 * sp.params['sl_max']:.2f} %" in sp.description


def test_the_ficha_band_matches_the_measured_one() -> None:
    """`lab/exits.py` NO puede importar pandas ni numpy (lo carga el panel y hay un test que lo bloquea), asi
    que repite los numeros de la banda como literales. Este test es el que impide que se separen: sin el, un
    cambio en la medicion dejaria al panel mostrando una banda que el bot ya no usa."""
    from heatsignal.lab import exits

    for tf, banda in exits.BANDA_V3.items():
        assert banda == sltp.banda(tf), f"{tf}: la ficha dice {banda} y la medicion {sltp.banda(tf)}"


def test_the_list_of_1h_bases_is_not_hand_maintained_drift() -> None:
    """`ATR_1H_V3` tambien es una copia a mano (misma razon). Tiene que coincidir con lo que decide
    `atr_timeframe`, o la ficha describiria una banda distinta de la que usa la estrategia."""
    from heatsignal.lab import exits

    real = {b for b in SLTP_BASES_V3
            if sltp.atr_timeframe(CATALOG[b][0].timeframe, CATALOG[b][0].params) == "1h"}
    assert exits.ATR_1H_V3 == real
    # Idem la de 30m. La intradia de 30m calcula su ATR sobre SUS velas y no sobre 1h (sltp._TF): si alguien
    # sacara "30min" de ese mapeo, la banda se abriria de [0,93 %, 2,94 %] a [1,43 %, 4,10 %] en silencio.
    real_30 = {b for b in SLTP_BASES_V3
               if sltp.atr_timeframe(CATALOG[b][0].timeframe, CATALOG[b][0].params) == "30m"}
    assert exits.ATR_30M_V3 == real_30
    # Y el resto cae en 1D: si apareciera una base de 4h, la tabla de la ficha se quedaria corta.
    otras = {sltp.atr_timeframe(CATALOG[b][0].timeframe, CATALOG[b][0].params)
             for b in SLTP_BASES_V3} - {"1h", "30m"}
    assert otras <= set(exits.BANDA_V3), f"temporalidades sin banda en la ficha: {otras - set(exits.BANDA_V3)}"


def test_every_v3_has_its_exit_sheet() -> None:
    """El panel muestra como sale cada bot leyendo este registro: una -v3 sin ficha se veria como si no tuviera
    stop, que es exactamente lo que paso el 2026-12-30 con DonchianEnsembleV2."""
    from heatsignal.lab import exits

    for sid in SLTP_V3:
        f = exits.EXITS[sid]
        assert f["sltp"] is True and f["base_v1"] == sid[:-3] + "-v1"
        assert len(f["nota"]) < 140, "la ficha tiene tope de 140 caracteres"
        assert "medida" in f["stop"]["base"]
