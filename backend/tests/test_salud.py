"""Vigilancia de servicios y bots (ops/salud.py): que detecta, que NO, y que no repita el mismo aviso."""

from __future__ import annotations

import time

import pytest

from heatsignal.ops import salud as S

AHORA_MS = 1_798_000_000_000


def _u(nombre="heatsignal-freqtrade-bybitdemo.service", **kw) -> S.Unidad:
    base = {"active": "active", "sub": "running", "result": "success", "servicio_largo": True,
            "arrancada_hace_s": 7200.0}
    return S.Unidad(nombre=nombre, **{**base, **kw})


def test_a_failed_unit_is_the_worst_kind_of_problem() -> None:
    (p,) = S.revisar_unidad(_u(active="failed", sub="failed", result="exit-code"))
    assert p.severidad == "caido" and p.que == "la unidad fallo"
    assert "Result=exit-code" in p.detalle


def test_a_bot_alive_but_not_writing_its_log_is_stuck() -> None:
    """El caso del 2026-12-27: systemd decia 'active' y el bot llevaba 11 min sin escribir una linea."""
    (p,) = S.revisar_unidad(_u(log_mudo_min=40.0))
    assert p.severidad == "trabado" and p.que == "no escribe el log" and "40 min" in p.detalle
    assert S.revisar_unidad(_u(log_mudo_min=3.0)) == []


def test_a_bot_that_just_started_gets_a_grace_period() -> None:
    """Arrancar Freqtrade con la VM saturada llevo 11 minutos: acusarlo de trabado seria una falsa alarma."""
    assert S.revisar_unidad(_u(log_mudo_min=40.0, arrancada_hace_s=60.0)) == []
    assert S.revisar_unidad(_u(log_mudo_min=40.0, arrancada_hace_s=S.GRACIA_ARRANQUE_S + 1)) != []


def test_a_oneshot_between_runs_is_not_a_problem() -> None:
    """Los de timer estan 'inactive (dead)' casi todo el tiempo: eso es lo normal, no una caida."""
    assert S.revisar_unidad(_u("heatsignal-eval.service", active="inactive", sub="dead",
                               servicio_largo=False, log_mudo_min=600.0)) == []
    # pero si la ultima corrida fallo, si.
    (p,) = S.revisar_unidad(_u("heatsignal-eval.service", active="inactive", sub="dead",
                               servicio_largo=False, result="exit-code"))
    assert p.severidad == "caido"


def test_restart_loop_is_caught_by_comparing_with_the_previous_run() -> None:
    assert S.revisar_unidad(_u(n_restarts=5), n_restarts_previo=5) == []
    (p,) = S.revisar_unidad(_u(n_restarts=6), n_restarts_previo=5)
    assert p.severidad == "degradado" and "5 a 6" in p.detalle
    assert S.revisar_unidad(_u(n_restarts=6), n_restarts_previo=None) == []  # primera corrida: sin con que comparar


def test_a_bot_that_cannot_trade_is_caught_even_while_systemd_says_active() -> None:
    """Lo del 2026-12-15: vivo, 'active', y sin poder pedir el balance por el reloj corrido."""
    cola = ('2026-12-15 15:09:09,335 - freqtrade.exchange.common - WARNING - get_balances() returned exception: '
            '"Could not get balance due to InvalidNonce. Message: bybit {"retCode":10002,"retMsg":"invalid request, '
            'please check your server timestamp or recv_window param"}". Giving up.')
    ps = S.revisar_unidad(_u(log_cola=cola))
    assert {p.que for p in ps} == {"error de reloj en el log", "error de se dio por vencido en el log"}
    assert all(p.severidad == "degradado" for p in ps)
    assert "InvalidNonce" in ps[0].detalle

    auth = '2026-12-27 10:00:00 - ccxt - ERROR - bybit {"retCode":10003,"retMsg":"API key is invalid."}'
    (p,) = S.revisar_unidad(_u(log_cola=auth))
    assert p.que == "error de autenticacion en el log"


def test_a_clean_log_raises_nothing() -> None:
    assert S.revisar_unidad(_u(log_cola="Bot heartbeat. PID=1055, state='RUNNING'\n" * 20)) == []


def test_problems_are_sorted_worst_first() -> None:
    ps = S.revisar([_u("b.service", log_cola='retCode":10003'), _u("a.service", active="failed")])
    assert [p.severidad for p in ps] == ["caido", "degradado"]


def test_an_episode_is_opened_once_and_closed_when_it_heals(tmp_path) -> None:
    """Sin esto, un problema de tres dias dispararia el mismo aviso cada 5 minutos y se dejaria de mirar."""
    st = S.SaludStore(tmp_path / "salud.sqlite")
    p = S.Problema("bot.service", "caido", "la unidad fallo", "primera vez")

    nuevos, cerrados = st.sincronizar([p], AHORA_MS)
    assert [x.unidad for x in nuevos] == ["bot.service"] and cerrados == []

    # Sigue mal 5 min despues: NO es nuevo, pero se refresca el detalle y se mantiene el inicio.
    otra = S.Problema("bot.service", "caido", "la unidad fallo", "sigue mal")
    nuevos, cerrados = st.sincronizar([otra], AHORA_MS + 300_000)
    assert nuevos == [] and cerrados == []
    (ab,) = st.abiertos()
    assert ab["abierto_ms"] == AHORA_MS and ab["visto_ms"] == AHORA_MS + 300_000 and ab["detalle"] == "sigue mal"

    # Se arreglo.
    nuevos, cerrados = st.sincronizar([], AHORA_MS + 600_000)
    assert nuevos == [] and cerrados == ["bot.service|la unidad fallo"] and st.abiertos() == []

    # Y si vuelve a pasar, es un episodio nuevo (se avisa de nuevo).
    nuevos, _ = st.sincronizar([p], AHORA_MS + 900_000)
    assert len(nuevos) == 1 and len(st.recientes()) == 2


def test_the_webhook_only_fires_for_new_problems_and_never_breaks_the_check(monkeypatch) -> None:
    enviados = []

    class _Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return None

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: enviados.append(req) or _Resp())
    p = S.Problema("bot.service", "caido", "x", "y")

    assert S.avisar([], "https://ejemplo.test/hook") is None and enviados == []  # nada nuevo: no molesta
    assert S.avisar([p], None) is None and enviados == []                        # sin webhook: no es un error
    assert "aviso enviado" in (S.avisar([p], "https://ejemplo.test/hook") or "")
    assert b"bot.service" in enviados[0].data

    def explota(req, timeout=0):
        raise OSError("sin red")

    monkeypatch.setattr(urllib.request, "urlopen", explota)
    assert "no se pudo avisar" in (S.avisar([p], "https://ejemplo.test/hook") or "")


def test_leer_unidad_parses_systemctl_and_finds_the_bot_logfile() -> None:
    salida = ("ActiveState=active\nSubState=running\nResult=success\nNRestarts=2\n"
              "ExecMainStartTimestamp=@1798000000\nRestart=always\n"
              "ExecStart={ path=/x/freqtrade ; argv[]=/x/freqtrade trade -c /c.json --logfile /l/bot.log }")
    leidos = []

    def leer_log(p):
        leidos.append(p)
        return 2.5, "todo bien"

    u = S.leer_unidad("bot.service", 1798000600.0, correr=lambda cmd: salida, leer_log=leer_log)
    assert u.active == "active" and u.n_restarts == 2 and u.servicio_largo is True
    assert u.arrancada_hace_s == pytest.approx(600.0)
    assert u.log == "/l/bot.log" and leidos == ["/l/bot.log"] and u.log_mudo_min == 2.5

    # Un oneshot de timer no tiene Restart ni logfile propio: no se lo trata como servicio largo.
    u2 = S.leer_unidad("eval.service", 1798000600.0,
                       correr=lambda cmd: "ActiveState=inactive\nSubState=dead\nResult=success\nRestart=no\n")
    assert u2.servicio_largo is False and u2.log is None and u2.arrancada_hace_s is None


def test_leer_log_only_returns_recent_lines(tmp_path) -> None:
    """Un error de la semana pasada no puede seguir disparando la alerta de hoy."""
    f = tmp_path / "bot.log"
    viejo = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 86400))
    nuevo = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 60))
    f.write_text(f"{viejo},000 - InvalidNonce de ayer\n{nuevo},000 - Bot heartbeat\n")
    mudo, cola = S._leer_log(str(f))
    assert mudo < 1 and "InvalidNonce" not in cola and "heartbeat" in cola
