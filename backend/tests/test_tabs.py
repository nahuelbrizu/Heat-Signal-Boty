"""Subsecciones en pestañas (core.js tabs / tabsFrom) con el DOM minimo de los tests de vistas."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

CORE = Path(__file__).parents[1] / "src/heatsignal/api/static/app/core.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="sin node")
def test_tabs_behaviour():
    res = subprocess.run(["node", str(Path(__file__).parent / "js" / "tabs_check.mjs"), CORE.as_uri()],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    d = json.loads(res.stdout)
    assert d["labels"] == ["Uno", "Dos3"]  # la seccion vacia se omite; el badge se muestra
    assert d["first"] == [False, True]  # arranca en la primera
    assert d["afterClick"] == [True, False] and d["selected"] == ["false", "true"]
    assert d["remembered"] == [True, False]  # se recuerda la pestaña elegida por clave
    assert d["forced"] == [False, True]  # force: manda la inicial (ej. al abrir una semana o una estrategia)
    assert d["grouped"][:2] == ["cabeza", "arriba"] and "x1x2" in d["grouped"][2] and "y1" in d["grouped"][2]
    assert d["none"] is None
