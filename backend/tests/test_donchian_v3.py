"""
DonchianEnsembleV3: la v2 con la banda del stop recalibrada para 4h (2026-12-30).

Lo que se verifica sin levantar Freqtrade: que la banda de la estrategia sea EXACTAMENTE la que midio el
laboratorio para 4h, que la v2 quede congelada, y que una operacion abierta por la v2 siga teniendo niveles
bajo la v3. Esto ultimo es lo que importa en produccion: si la v3 no pudiera leer un tag `dch:800`,
`custom_exit` cerraria las 4 posiciones abiertas al instante por "tag invalido".
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
V3_PATH = ROOT / "freqtrade/user_data/strategies/DonchianEnsembleV3.py"


def _attrs(path: Path, clase: str, consts: dict | None = None) -> dict:
    """Atributos de clase. `consts` resuelve los que son una referencia a una constante del modulo (SL_LO =
    SL_MIN_4H): `ast.literal_eval` solo entiende literales, y sin esto el atributo desaparecia en silencio."""
    consts = consts or {}
    tree = ast.parse(path.read_text())
    for node in tree.body:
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


def _consts(path: Path) -> dict:
    out = {}
    for st in ast.parse(path.read_text()).body:
        if isinstance(st, ast.Assign) and isinstance(st.targets[0], ast.Name):
            try:
                out[st.targets[0].id] = ast.literal_eval(st.value)
            except ValueError:
                pass
    return out


def test_the_band_is_exactly_what_the_lab_measured_for_4h() -> None:
    """Los numeros estan copiados a mano porque el venv de Freqtrade no tiene heatsignal. Si los dos lados se
    separan, el bot en vivo deja de operar la regla que el laboratorio simula y no hay contra que comparar."""
    from heatsignal.lab import sltp

    c = _consts(V3_PATH)
    lo_lab, hi_lab = sltp.BANDA_MEDIDA["4h"]
    assert c["SL_MIN_4H"] == pytest.approx(lo_lab)
    assert c["SL_MAX_4H"] == pytest.approx(hi_lab)
    # Y el piso por costo no manda en 4h: si algun dia mandara, la copia de arriba dejaria de ser la banda real.
    assert sltp.banda("4h") == (pytest.approx(lo_lab), pytest.approx(hi_lab))


def test_the_class_only_changes_the_band_and_the_safety_floor() -> None:
    """La v3 NO puede tocar nada mas: si cambiara las senales, la comparacion con la v2 no mediria el efecto de
    la calibracion sino dos estrategias distintas."""
    c = _consts(V3_PATH)
    a = _attrs(V3_PATH, "DonchianEnsembleV3", c)
    assert a["SL_LO"] == pytest.approx(c["SL_MIN_4H"]) and a["SL_HI"] == pytest.approx(c["SL_MAX_4H"])
    assert a["stoploss"] == pytest.approx(-c["SL_MAX_4H"], abs=1e-6), "el piso es el f mas ancho de esta version"
    assert set(a) <= {"INTERFACE_VERSION", "SL_LO", "SL_HI", "stoploss"}, (
        f"la v3 define atributos de mas: {sorted(set(a) - {'INTERFACE_VERSION', 'SL_LO', 'SL_HI', 'stoploss'})}")
    cuerpo = V3_PATH.read_text()
    for prohibido in ("populate_entry_trend", "populate_exit_trend", "custom_exit", "custom_stake_amount"):
        assert prohibido not in cuerpo, f"la v3 no puede redefinir {prohibido}: cambiaria la estrategia"


def test_v2_stays_frozen() -> None:
    """La v2 sigue con su banda: se versiona, no se edita (CLAUDE.md, anti-p-hacking)."""
    v2 = ROOT / "freqtrade/user_data/strategies/DonchianEnsembleV2.py"
    c2 = _consts(v2)
    assert c2["SL_MIN"] == 0.08 and c2["SL_MAX"] == 0.20
    assert _attrs(v2, "DonchianEnsembleV2")["stoploss"] == -0.20


def test_a_v2_trade_keeps_its_levels_under_v3() -> None:
    """Las 4 posiciones abiertas el 2026-12-30 tienen tag dch:800. Bajo la v3 tienen que seguir teniendo
    niveles: el tag se valida contra el rango de sanidad de la familia, no contra la banda de entrada."""
    from test_donchian_v2 import V2  # mismo cargador por ast, sin freqtrade

    assert V2.decode_tag("dch:800") == pytest.approx(0.08)
    assert V2.TAG_MIN <= 0.08 <= V2.TAG_MAX
    # Y un f de la v3 tambien se lee: las dos versiones conviven en la misma base de Freqtrade.
    c = _consts(V3_PATH)
    medio = (c["SL_MIN_4H"] + c["SL_MAX_4H"]) / 2
    assert V2.decode_tag(V2.encode_tag(medio)) == pytest.approx(medio, abs=1e-4)


def test_the_new_band_lets_the_atr_decide_instead_of_the_clip() -> None:
    """El punto de todo esto: con el ATR tipico de 4h el stop ya no queda pegado al borde.

    Antes, 3*ATR/precio = 5,25 % (el p50 medido) se recortaba al piso de 8 % y la operacion nacia con un stop
    mas ancho que el mercado y un objetivo a +16 % que casi nunca llegaba.
    """
    from test_donchian_v2 import V2

    c = _consts(V3_PATH)
    precio = 47_800.0
    atr_tipico = precio * 0.0525 / V2.SL_ATR
    f_v3 = V2.sl_fraction(precio, atr_tipico, c["SL_MIN_4H"], c["SL_MAX_4H"])
    assert f_v3 == pytest.approx(0.0525, abs=1e-4)
    assert c["SL_MIN_4H"] < f_v3 < c["SL_MAX_4H"], "el ATR manda, no el recorte"
    assert V2.sl_fraction(precio, atr_tipico) == pytest.approx(V2.SL_MIN), "la v2 lo recortaba al piso"
    # Y el objetivo baja de +16 % a ~+10,5 %, que es alcanzable en 4h.
    assert V2.RR * f_v3 == pytest.approx(0.105, abs=1e-3)


def test_it_is_registered_in_the_panel_exits_table() -> None:
    """El panel muestra las salidas de cada bot leyendo este registro: sin dar de alta la v3, se mostraria como
    si no tuviera stop, que es justo lo que paso el 2026-12-30 con la v2 (la VM tenia un exits.py viejo)."""
    from heatsignal.lab import exits

    c = _consts(V3_PATH)
    reg = exits.FREQTRADE_EXITS["DonchianEnsembleV3"]
    assert reg["strategy_id"] == "donchian-ensemble-v3"
    assert reg["stoploss"] == pytest.approx(_attrs(V3_PATH, "DonchianEnsembleV3", c)["stoploss"])
    assert reg["nota"] and "recalibrada" in reg["nota"].lower()
