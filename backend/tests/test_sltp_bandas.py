"""Banda de stop por temporalidad (recalibrada el 2026-12-30).

Que se verifica: que los numeros de `BANDA_MEDIDA` sean coherentes entre si y con el costo de ejecucion, y que
`banda()` se niegue a devolver algo para las temporalidades donde la comision decide la operacion. Los valores
salieron de medir 3*ATR(14)/precio sobre 439 dias y 7 simbolos (4,4 M de velas de 1m propias); el script de
medicion no corre aca porque necesita la base de historia de la VM, pero estos tests atan sus invariantes.

La pregunta que contestan: si alguien toca un numero de la tabla, >sigue teniendo sentido? Una banda que no
crece con la temporalidad, un piso por debajo del costo o un techo por debajo del piso son errores que no se
ven leyendo, y cualquiera de los tres deja al bot con un stop que no puede funcionar.
"""

from __future__ import annotations

import pytest

from heatsignal.lab import sltp


def test_the_band_grows_with_the_timeframe() -> None:
    """Una vela mas larga se mueve mas: piso y techo tienen que crecer en orden. Si se cruzan, alguien copio
    mal un numero."""
    orden = ["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1D"]
    assert list(sltp.BANDA_MEDIDA) == orden, "la tabla tiene que estar en orden de temporalidad"
    los = [sltp.BANDA_MEDIDA[t][0] for t in orden]
    his = [sltp.BANDA_MEDIDA[t][1] for t in orden]
    assert los == sorted(los) and his == sorted(his)
    for t in orden:
        lo, hi = sltp.BANDA_MEDIDA[t]
        assert 0 < lo < hi, f"{t}: el piso tiene que ser positivo y menor que el techo"


def test_the_old_flat_band_was_only_right_for_daily_candles() -> None:
    """La banda vieja [8 %, 20 %] no se tira: se documenta que era la de 1D. En 1D el p10/p90 medidos la
    rodean; en 4h el piso viejo queda POR ENCIMA del techo util, que es el bug que esto arregla."""
    lo_d, hi_d = sltp.BANDA_MEDIDA["1D"]
    assert lo_d > sltp.SL_MIN and hi_d > sltp.SL_MAX, "en 1D la banda vieja quedaba apenas por debajo: razonable"
    assert abs(lo_d - sltp.SL_MIN) < 0.03 and abs(hi_d - sltp.SL_MAX) < 0.03, "y cerca, no en otro orden"

    lo_4h, hi_4h = sltp.banda("4h")
    assert hi_4h < 0.09, "en 4h el techo real esta en ~8,4 %"
    assert sltp.SL_MIN >= hi_4h * 0.95, (
        "el piso viejo (8 %) estaba pegado al TECHO de 4h: por eso el ATR casi nunca mandaba y las 4 posiciones "
        "abiertas tenian todas el tag dch:800")


def test_the_floor_is_never_shorter_than_the_cost_of_trading() -> None:
    """Un stop mas corto que unas pocas veces el costo de ida y vuelta lo decide la comision, no el mercado."""
    assert sltp.PISO_COSTO == pytest.approx(0.0070)
    for tf in sltp.BANDA_MEDIDA:
        if tf in sltp.NO_VIABLES:
            continue
        lo, hi = sltp.banda(tf)
        assert lo >= sltp.PISO_COSTO, f"{tf}: el piso quedo por debajo del costo"
        assert lo >= sltp.BANDA_MEDIDA[tf][0], f"{tf}: el piso nunca baja del p10 medido"
        assert lo < hi, f"{tf}: el piso de costo se comio el techo; esa temporalidad no es viable"


def test_timeframes_the_cost_kills_are_refused_not_silently_used() -> None:
    """En 1m el stop tipico (0,239 %) es 1,7x el costo (0,14 %), y en TRX/XLM el costo IGUALA al stop entero.
    Devolver una banda igual seria dejar operar algo que no puede ganar: se levanta y se dice por que."""
    for tf in ("1m", "3m"):
        with pytest.raises(ValueError, match="costo de ida y vuelta"):
            sltp.banda(tf)
    with pytest.raises(ValueError, match="sin banda medida"):
        sltp.banda("7m")


def test_only_timeframes_the_exchange_actually_serves() -> None:
    """Bybit no sirve 10m, 20m ni 55m (verificado con ccxt el 2026-12-30): se pueden backtestear con nuestras
    velas de 1m, pero no operar. Que no esten en la tabla evita calibrar algo que nunca va a poder correr."""
    assert not ({"10m", "20m", "55m"} & set(sltp.BANDA_MEDIDA))


def test_params_para_swaps_only_the_band() -> None:
    """`params_para` cambia la banda y NADA mas: si se llevara puesto el rr o el atr_n, cambiaria la regla
    entera sin que se note."""
    p = sltp.params_para("4h")
    lo, hi = sltp.banda("4h")
    assert (p["sl_min"], p["sl_max"]) == (lo, hi)
    for k in ("sl_atr", "atr_n", "rr", "mmr", "liq_buffer"):
        assert p[k] == sltp.PARAMS[k], f"params_para no puede tocar {k}"


def test_the_fraction_lands_inside_the_band_of_its_timeframe() -> None:
    """Lo que importa en la practica: con el ATR tipico de 4h el stop cae DENTRO de la banda y no pegado a un
    borde, que es justo lo que pasaba antes (siempre el piso)."""
    precio = 47_800.0
    atr_tipico = precio * 0.0525 / sltp.SL_ATR   # p50 medido en 4h: 3*ATR/precio = 5,25 %
    p = sltp.params_para("4h")
    f = sltp.sl_fraction(precio, atr_tipico, p)
    assert f == pytest.approx(0.0525, abs=1e-4)
    lo, hi = sltp.banda("4h")
    assert lo < f < hi, "el ATR tiene que mandar en el caso tipico, no el recorte"
    # Con la banda vieja ese mismo ATR se recortaba al piso y perdia toda la informacion del ATR.
    assert sltp.sl_fraction(precio, atr_tipico, sltp.PARAMS) == pytest.approx(sltp.SL_MIN)


def test_the_target_stays_at_two_to_one() -> None:
    """La recalibracion mueve la distancia del stop, no la relacion 1:2 que pidio el usuario."""
    assert sltp.PARAMS["rr"] == 2.0 and sltp.params_para("1h")["rr"] == 2.0
