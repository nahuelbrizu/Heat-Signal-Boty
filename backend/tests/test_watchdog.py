"""Perro guardian de la ingesta (ingestion/watchdog.py): logica de decision, sin systemd."""

from pathlib import Path

import pytest

from heatsignal.ingestion.watchdog import decide


def test_healthy_resets():
    assert decide(1.5, True, 3, 9999) == (0, False, [])


def test_two_consecutive_failures_restart():
    f, r, why = decide(30, True, 0, 9999)
    assert (f, r) == (1, False) and "30 min" in why[0]
    assert decide(30, False, f, 9999)[:2] == (2, True)


def test_grace_after_start_and_missing_bars():
    f, r, why = decide(None, False, 5, 120)
    assert r is False and any("espero" in w for w in why)


def test_an_overloaded_vm_is_slowness_not_a_hang() -> None:
    """El 2026-12-27 el watchdog reinicio la ingesta por lenta y el reinicio la dejo mas lenta todavia.

    Los dos sintomas que mira (velas viejas, panel mudo) son exactamente lo que produce la falta de CPU, asi
    que con la VM saturada no alcanzan para concluir que hay un cuelgue.
    """
    from heatsignal.ingestion.watchdog import SATURADA, decide

    # Sin saturacion: dos fallas seguidas reinician, como siempre.
    assert decide(11.0, False, 1, 7200.0, carga=1.2)[1] is True
    assert decide(None, False, 1, 7200.0, carga=None)[1] is True  # sin dato de carga, el comportamiento no cambia

    # Saturada: no reinicia, y dice por que.
    fails, restart, why = decide(11.0, False, 1, 7200.0, carga=SATURADA)
    assert restart is False and fails == 2
    assert any("saturada" in w and "lentitud, no un cuelgue" in w for w in why)
    assert "sin velas nuevas hace 11 min" in why and "el panel no responde" in why

    # La falla se sigue contando: si la carga baja y el problema persiste, reinicia en el chequeo siguiente.
    assert decide(11.0, False, fails, 7200.0, carga=1.0)[1] is True

    # Y si todo esta bien, la carga no inventa un problema.
    assert decide(2.0, True, 3, 7200.0, carga=9.9) == (0, False, [])


def test_carga_por_cpu_reads_loadavg(monkeypatch, tmp_path) -> None:
    from heatsignal.ingestion import watchdog as W

    fake = tmp_path / "loadavg"
    fake.write_text("12.00 11.50 10.00 5/900 1234\n")
    monkeypatch.setattr(W, "Path", lambda p: fake if str(p) == "/proc/loadavg" else Path(p))
    monkeypatch.setattr(W.os, "cpu_count", lambda: 3)
    assert W.carga_por_cpu() == pytest.approx(4.0)

    fake.write_text("roto\n")
    assert W.carga_por_cpu() is None
