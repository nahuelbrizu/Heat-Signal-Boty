"""Prueba de validez de las API keys de LLM (agents/llm_probe.py): una key cargada no es una key que sirva."""

from __future__ import annotations

import asyncio

import pytest

from heatsignal.agents import llm_probe as P


class _Resp:
    def __init__(self, status: int, text: str = "") -> None:
        self.status_code, self.text = status, text


class _Client:
    """Reemplaza httpx.AsyncClient: anota las URLs y los headers que se piden."""

    pedidos: list[tuple[str, dict]] = []
    respuestas: dict[str, object] = {}

    def __init__(self, *a, **kw) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a) -> None:
        return None

    async def get(self, url, headers=None):
        _Client.pedidos.append((url, dict(headers or {})))
        for marca, r in _Client.respuestas.items():
            if marca in url:
                if isinstance(r, Exception):
                    raise r
                return r
        return _Resp(200, "{}")


@pytest.fixture(autouse=True)
def _limpio(monkeypatch):
    import httpx

    P.reset()
    _Client.pedidos = []
    _Client.respuestas = {}
    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    yield
    P.reset()


async def test_tells_a_rejected_key_apart_from_a_missing_one(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-vencida")
    _Client.respuestas = {"api.anthropic.com": _Resp(401, '{"error":{"message":"invalid x-api-key"}}')}

    out = await P._refresh(timeout_s=1.0)
    assert out["anthropic"]["estado"] == "rechazada" and out["anthropic"]["http"] == 401
    assert "invalid x-api-key" in out["anthropic"]["detalle"]
    assert out["gemini"]["estado"] == "sin_key"  # no cargada: distinto de rechazada
    assert out["anthropic"]["ts_ms"] > 0

    # La key viaja en el header, no en la URL, y no vuelve en la respuesta.
    (url, headers), = [p for p in _Client.pedidos if "anthropic" in p[0]]
    assert headers["x-api-key"] == "sk-ant-vencida" and "sk-ant-vencida" not in url
    assert "sk-ant-vencida" not in str(out)


async def test_a_working_key_is_ok_and_says_credit_is_not_checked(monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "AQ.clave-vertex")
    _Client.respuestas = {"generativelanguage": _Resp(200, '{"models":[]}')}

    out = await P._refresh(timeout_s=1.0)
    assert out["gemini"]["estado"] == "ok" and "credito no se prueba" in out["gemini"]["detalle"]
    assert out["anthropic"]["estado"] == "sin_key"


async def test_a_network_failure_is_reported_not_swallowed(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    _Client.respuestas = {"api.anthropic.com": OSError("sin red")}

    out = await P._refresh(timeout_s=1.0)
    assert out["anthropic"]["estado"] == "sin_respuesta" and "sin red" in out["anthropic"]["detalle"]
    assert out["anthropic"]["http"] is None


async def test_probe_never_blocks_and_serves_the_cached_answer(monkeypatch) -> None:
    """Primera vuelta: None y refresca atras. Segunda: el dato, sin volver a preguntar hasta que venza."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    _Client.respuestas = {"api.anthropic.com": _Resp(200, "{}")}

    assert P.probe() is None  # cache frio: no espera a la red
    for _ in range(50):  # la tarea de fondo corre en este mismo loop
        if P._CACHE.get("v"):
            break
        await asyncio.sleep(0.01)
    got = P.probe()
    assert got is not None and got["providers"]["anthropic"]["estado"] == "ok" and got["age_s"] >= 0
    pedidos = len(_Client.pedidos)
    assert P.probe()["providers"]["anthropic"]["estado"] == "ok" and len(_Client.pedidos) == pedidos  # cache

    P.probe(ttl_s=0.0)  # vencido: dispara otro refresco y devuelve lo viejo igual
    for _ in range(50):
        if len(_Client.pedidos) > pedidos:
            break
        await asyncio.sleep(0.01)
    assert len(_Client.pedidos) > pedidos


def test_probe_without_a_running_loop_does_not_explode(monkeypatch) -> None:
    """El panel no es el unico que importa esto: en un script sincrono no hay loop al que colgarle la tarea."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert P.probe() is None


async def test_unknown_provider_is_a_programming_error(monkeypatch) -> None:
    with pytest.raises(ValueError, match="proveedor sin prueba"):
        await P.check("openai", "x")
