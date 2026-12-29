"""Prueba barata de que las API keys de LLM sirven de verdad, no solo de que estan cargadas.

El 2026-12-27 el panel y los logs decian "ANTHROPIC_API_KEY: si" mientras la API la rechazaba con
401 `invalid x-api-key` desde hacia dias: tener la variable cargada no es tener acceso. Y la key de
Gemini, que respondia 200, estaba comentada en `.env`, asi que el proceso nunca la veia. Con las dos
cosas juntas el grafo se quedo sin LLM y nada lo decia.

Se le pregunta al proveedor por su endpoint mas barato (listar modelos: no gasta tokens ni credito):
  - Anthropic  GET /v1/models        -> 200 autentica, 401 rechaza la key
  - Gemini     GET /v1beta/models    -> 200 autentica, 400/403 rechaza la key

Un 200 dice que la key es valida, NO que haya credito: eso recien se sabe cuando corre una llamada de
verdad (`llm_factory` marca "sin credito" y enfria el modelo). El panel lo aclara.

La key nunca sale de aca: lo que se devuelve es el estado, el codigo HTTP y el mensaje del proveedor.
Igual que el resumen de la base historica, no bloquea: devuelve lo ultimo que haya y refresca atras.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

log = logging.getLogger("heatsignal.agents.llm_probe")

TTL_S = 900.0  # 15 min: la validez de una key no cambia a cada rato y /api/system se pollea cada 45 s
TIMEOUT_S = 8.0
ANTHROPIC_URL = "https://api.anthropic.com/v1/models?limit=1"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1&key="

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_TASK: asyncio.Task | None = None


def _keys() -> dict[str, str | None]:
    return {"anthropic": os.environ.get("ANTHROPIC_API_KEY") or None,
            "gemini": os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or None}


async def _ask(url: str, headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout_s) as c:
            r = await c.get(url, headers=headers)
    except Exception as exc:  # noqa: BLE001 - sin red tampoco sabemos si la key sirve, y hay que decirlo
        return {"estado": "sin_respuesta", "http": None, "detalle": f"{type(exc).__name__}: {exc}"[:200]}
    cuerpo = " ".join(r.text.split())[:200]
    if r.status_code == 200:
        return {"estado": "ok", "http": 200, "detalle": "la key autentica (el credito no se prueba aca)"}
    if r.status_code in (400, 401, 403):
        return {"estado": "rechazada", "http": r.status_code, "detalle": cuerpo}
    return {"estado": "sin_respuesta", "http": r.status_code, "detalle": cuerpo}


async def check(provider: str, key: str, *, timeout_s: float = TIMEOUT_S) -> dict[str, Any]:
    """Una sola key contra su proveedor. No cachea: la cache la maneja `probe()`."""
    if provider == "anthropic":
        out = await _ask(ANTHROPIC_URL, {"x-api-key": key, "anthropic-version": "2023-06-01"}, timeout_s)
    elif provider == "gemini":
        out = await _ask(GEMINI_URL + key, {}, timeout_s)
    else:
        raise ValueError(f"proveedor sin prueba: {provider!r}")
    return {**out, "ts_ms": int(time.time() * 1000)}


async def _refresh(timeout_s: float) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for provider, key in _keys().items():
        if key is None:
            out[provider] = {"estado": "sin_key", "http": None, "detalle": "la variable de entorno no esta cargada",
                            "ts_ms": int(time.time() * 1000)}
            continue
        try:
            out[provider] = await check(provider, key, timeout_s=timeout_s)
        except Exception as exc:  # noqa: BLE001 - una prueba rota no rompe el resto
            out[provider] = {"estado": "sin_respuesta", "http": None, "detalle": f"{type(exc).__name__}: {exc}"[:200],
                            "ts_ms": int(time.time() * 1000)}
    _CACHE["v"] = (time.time(), out)
    return out


def probe(*, ttl_s: float = TTL_S, timeout_s: float = TIMEOUT_S) -> dict[str, Any] | None:
    """Ultimo resultado conocido, y manda a refrescar atras si vencio. None la primera vez.

    No espera a la red: el panel se dibuja igual y la proxima vuelta ya tiene el dato.
    """
    global _TASK

    hit = _CACHE.get("v")
    if hit is None or time.time() - hit[0] > ttl_s:
        if _TASK is None or _TASK.done():
            async def run() -> None:
                try:
                    await _refresh(timeout_s)
                except Exception:  # noqa: BLE001 - el panel no se cae porque falle la prueba
                    log.exception("no se pudo probar las API keys de LLM")

            try:
                _TASK = asyncio.get_running_loop().create_task(run())
            except RuntimeError:  # sin loop corriendo (scripts, tests sincronos): se prueba a pedido
                _TASK = None
    if hit is None:
        return None
    return {"providers": hit[1], "age_s": round(time.time() - hit[0], 1)}


def reset() -> None:
    """Olvida la cache (tests, y para reprobar al toque despues de cambiar una key)."""
    global _TASK

    _CACHE.clear()
    _TASK = None
