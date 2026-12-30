"""
Ruteo de modelos (regla de `phase-2-agents.md`): modelo economico para los
analistas (tarea repetitiva) y modelo fuerte para debate, sintesis y redactor.

Proveedor por defecto: Anthropic via `langchain-anthropic` (`ChatAnthropic`).
DECISION PROPUESTA, no cerrada (ver `decisions.md` -> Abiertas).

- Importar este modulo NO requiere API key ni importa `langchain_anthropic`:
  ambos se resuelven recien al llamar `make_llms` (lazy).
- Sin `ANTHROPIC_API_KEY` (ni `api_key` explicito), `make_llms` falla con
  `MissingApiKeyError` — explicito, no una falla diferida en el primer call.
- `with_structured_output` usa por defecto `method="json_schema"` (structured
  outputs nativos de Claude). El metodo por defecto de langchain-anthropic
  ("function_calling") fuerza `tool_choice`, que Claude Sonnet 5.5 / Opus 5.5
  rechazan; json_schema evita esa dependencia.
- No se setea `temperature` (Sonnet 5.5 / Haiku 5.5 rechazan valores no default).

Fallback a Gemini (decisions.md, 2026-10-17): si hay `GOOGLE_API_KEY` (o `GEMINI_API_KEY`), cada pedido va
primero a Anthropic y, si falla (sin credito, caida, rate limit), el MISMO pedido estructurado va a Gemini
(`langchain-google-genai`, `with_structured_output(method="json_schema")`, verificado contra la API real
el 2026-10-17: gemini-3.5-flash-lite y gemini-3.5-flash devuelven JSON segun schema). Con una sola key se
usa ese proveedor solo. `ModelRouting.providers` dice cual es el orden, para el log y el panel.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from langchain_core.language_models import BaseChatModel

logger = logging.getLogger("heatsignal.agents.llm")

DEFAULT_CHEAP_MODEL = "claude-haiku-5-5"
DEFAULT_STRONG_MODEL = "claude-sonnet-5-5"
DEFAULT_MAX_TOKENS = 16_000  # sin streaming: se mantiene bajo el timeout HTTP del SDK
DEFAULT_GEMINI_CHEAP = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_STRONG = "gemini-3.5-flash"
# Segundo escalon dentro de Gemini: los modelos nuevos devuelven 503 "high demand" en picos (visto el
# 2026-10-17); los 2.5 son estables. Vacio en la variable de entorno = sin segundo escalon.
# Los 2.5 dejaron de estar disponibles para cuentas nuevas (404, verificado el 2026-10-17 desde la VM);
# respaldos verificados: gemini-3.1-flash-lite y gemini-3.8-flash.
DEFAULT_GEMINI_CHEAP_BACKUP = "gemini-3.1-flash-lite"
DEFAULT_GEMINI_STRONG_BACKUP = "gemini-3.8-flash"
# Ultimo recurso (otro modelo, otra cola de demanda): flash-lite para todos los roles.
DEFAULT_GEMINI_LAST_RESORT = "gemini-3.1-flash-lite"


class MissingApiKeyError(RuntimeError):
    """No hay API key del proveedor configurada."""


class UnsupportedProviderError(ValueError):
    """Proveedor de LLM no soportado por la factory."""


@dataclass(frozen=True)
class ModelRouting:
    cheap: Any  # analistas (BaseChatModel o FallbackChatModel)
    strong: Any  # debate, sintetizador, redactor
    providers: tuple[str, ...] = ("anthropic",)


class AllProvidersFailedError(RuntimeError):
    """Fallaron todos los modelos de la cadena; el mensaje trae el error de CADA uno."""


def _model_name(m: Any) -> str:
    return str(getattr(m, "model", None) or getattr(m, "model_name", None) or type(m).__name__)


# Errores transitorios (saturacion, rate limit): se reintenta el MISMO modelo con espera antes de pasar al
# siguiente. El 2026-10-17 los dos Flash de Gemini dieron 503 "high demand" a la vez y el ciclo se perdio.
# Los definitivos (sin credito, modelo inexistente, request invalido) pasan al siguiente sin esperar.
TRANSIENT_MARKERS = ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "overloaded", "Overloaded", "high demand",
                     "timeout", "Timeout", "temporarily", "RateLimit", "rate limit", "quota")
RETRY_DELAYS_S = (10.0, 30.0)
# Enfriamiento: un modelo que agoto sus reintentos por saturacion/rate limit se saltea por este tiempo, asi los
# pedidos siguientes del mismo ciclo van directo al que responde (antes cada nodo perdia ~40 s reintentandolo).
COOLDOWN_S = 600.0
_cooldown_until: dict[str, float] = {}
# Enfriamientos "duros": no se arreglan esperando un rato. Mientras duran el modelo se saltea SIEMPRE, incluso si
# es el ultimo de la cadena (reintentar solo gasta tiempo y ensucia el log).
#  - Cuota DIARIA de Gemini (capa gratis: 20 pedidos/dia/modelo; quotaId GenerateRequestsPerDay...): se renueva a
#    la medianoche del Pacifico (America/Los_Angeles).
#  - Anthropic sin credito: se reprueba cada hora (cuando se carga credito vuelve solo).
DAILY_QUOTA_MARKERS = ("PerDay", "per day", "RequestsPerDay")
NO_CREDIT_MARKERS = ("credit balance is too low",)
NO_CREDIT_COOLDOWN_S = 3600.0
_hard_cooldown: dict[str, str] = {}  # modelo -> motivo, mientras dure su enfriamiento


def is_transient(exc: BaseException) -> bool:
    text = f"{type(exc).__name__} {exc}"
    return any(m in text for m in TRANSIENT_MARKERS) and hard_cooldown(exc, 0.0) is None


def _seconds_to_pacific_midnight(now_utc: float) -> float:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    now = datetime.fromtimestamp(now_utc, ZoneInfo("America/Los_Angeles"))
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (nxt - now).total_seconds() + 120.0  # margen: la renovacion no es exacta al segundo


def hard_cooldown(exc: BaseException, now_utc: float) -> tuple[float, str] | None:
    """(segundos, motivo) si el error no se arregla reintentando: cuota diaria agotada o cuenta sin credito."""
    text = f"{type(exc).__name__} {exc}"
    if any(m in text for m in DAILY_QUOTA_MARKERS):
        return _seconds_to_pacific_midnight(now_utc), "cuota diaria agotada (se renueva a medianoche del Pacifico)"
    if any(m in text for m in NO_CREDIT_MARKERS):
        return NO_CREDIT_COOLDOWN_S, "sin credito (se reprueba cada hora)"
    return None


def llm_status() -> dict[str, dict[str, Any]]:
    """Modelos en enfriamiento ahora: {modelo: {"segundos": s, "motivo": m}} (para logs y el panel)."""
    import time

    now = time.monotonic()
    return {n: {"segundos": round(u - now), "motivo": _hard_cooldown.get(n, "saturado / rate limit")}
            for n, u in _cooldown_until.items() if u > now}


class _FallbackStructured:
    def __init__(self, pairs: list[tuple[str, Any]], retry_delays: tuple[float, ...] = RETRY_DELAYS_S) -> None:
        self.pairs = pairs
        self.retry_delays = retry_delays

    # `invoke` y `ainvoke` son el MISMO recorrido con distinta mecanica (bloqueante o no). Toda la politica
    # -- a quien saltear y que hacer despues de una falla -- vive en los dos helpers de abajo, una sola vez: si
    # estuviera copiada en los dos lados, un cambio en los enfriamientos se aplicaria a la mitad del sistema.

    def _saltear(self, i: int, name: str) -> str | None:
        """Motivo por el que NO se le pide a este modelo, o None si hay que intentarlo.

        Al ultimo de la lista se le pide igual aunque este enfriandose (es eso o no contestar nadie), salvo que
        el enfriamiento sea duro: ahi se sabe que va a fallar y pedirlo solo gasta tiempo.
        """
        import time

        until = _cooldown_until.get(name, 0.0)
        if until > time.monotonic() and (i < len(self.pairs) - 1 or name in _hard_cooldown):
            return (f"{name}: en enfriamiento {until - time.monotonic():.0f}s"
                    + (f" ({_hard_cooldown[name]})" if name in _hard_cooldown else ""))
        _hard_cooldown.pop(name, None)
        return None

    def _tras_fallo(self, exc: Exception, name: str, attempt: int) -> float | None:
        """Segundos a esperar para reintentar con el MISMO modelo, o None para pasar al siguiente.

        Ademas anota los enfriamientos: es la unica copia de esa contabilidad.
        """
        import time

        hard = hard_cooldown(exc, time.time())
        if hard is not None:
            _cooldown_until[name] = time.monotonic() + hard[0]
            _hard_cooldown[name] = hard[1]
            logger.warning("LLM: %s %s; se saltea %.0f min", name, hard[1], hard[0] / 60)
            return None
        if is_transient(exc) and attempt < len(self.retry_delays):
            delay = self.retry_delays[attempt]
            logger.warning("LLM: %s saturado (%s); reintento en %.0fs", name, type(exc).__name__, delay)
            return delay
        if is_transient(exc):
            _cooldown_until[name] = time.monotonic() + COOLDOWN_S
            logger.warning("LLM: %s en enfriamiento %.0fs", name, COOLDOWN_S)
        logger.warning("LLM: fallo %s (%s); paso al siguiente", name, type(exc).__name__)
        return None

    def _ok(self, name: str, i: int, attempt: int, errors: list[str]) -> None:
        if i > 0 or attempt > 0:  # contesto un respaldo o un reintento: queda en el log con lo que fallo antes
            logger.warning("LLM: respondio %s (intento %d; antes: %s)", name, attempt + 1, "; ".join(errors) or "-")

    def invoke(self, messages: Any, config: Any = None, **kwargs: Any) -> Any:
        """Version sincronica, para los trabajos que no son async.

        TIENE que existir: la mesa de traders (`desks/job.py`) llama `with_structured_output(...).invoke(...)`
        desde codigo sincronico, y `make_llms` devuelve SIEMPRE un `FallbackChatModel`, asi que siempre cae
        aca. Sin este metodo la mesa levantaba `AttributeError: '_FallbackStructured' object has no attribute
        'invoke'` en cada ronda: 100 errores y 18 dias sin una sola decision, del 2026-12-11 al 2026-12-29.
        """
        import time

        errors: list[str] = []
        for i, (name, runnable) in enumerate(self.pairs):
            motivo = self._saltear(i, name)
            if motivo is not None:
                errors.append(motivo)
                continue
            for attempt in range(len(self.retry_delays) + 1):
                try:
                    out = runnable.invoke(messages, config, **kwargs)
                    self._ok(name, i, attempt, errors)
                    return out
                except Exception as exc:  # noqa: BLE001 - cualquier falla pasa al siguiente proveedor
                    errors.append(f"{name}#{attempt + 1}: {type(exc).__name__}: {str(exc)[:160]}")
                    espera = self._tras_fallo(exc, name, attempt)
                    if espera is None:
                        break
                    time.sleep(espera)
        raise AllProvidersFailedError("fallaron todos los modelos -> " + " | ".join(errors))

    async def ainvoke(self, messages: Any, config: Any = None, **kwargs: Any) -> Any:
        import asyncio

        errors: list[str] = []
        for i, (name, runnable) in enumerate(self.pairs):
            motivo = self._saltear(i, name)
            if motivo is not None:
                errors.append(motivo)
                continue
            for attempt in range(len(self.retry_delays) + 1):
                try:
                    out = await runnable.ainvoke(messages, config, **kwargs)
                    self._ok(name, i, attempt, errors)
                    return out
                except Exception as exc:  # noqa: BLE001 - cualquier falla pasa al siguiente proveedor
                    errors.append(f"{name}#{attempt + 1}: {type(exc).__name__}: {str(exc)[:160]}")
                    espera = self._tras_fallo(exc, name, attempt)
                    if espera is None:
                        break
                    await asyncio.sleep(espera)
        raise AllProvidersFailedError("fallaron todos los modelos -> " + " | ".join(errors))


class FallbackChatModel:
    """Lo minimo que usan los nodos (`with_structured_output(schema).ainvoke(msgs)`), con fallback.

    El primario se intenta primero; ante CUALQUIER excepcion el pedido se repite con el siguiente modelo y la
    falla queda en el log. Si fallan todos, se lanza `AllProvidersFailedError` con el error de cada uno (antes
    solo se veia el del primero, y eso escondio que el respaldo de Gemini no existia).
    """

    def __init__(self, *models: Any) -> None:
        if not models:
            raise ValueError("hace falta al menos un modelo")
        self.models = models

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        return _FallbackStructured([(_model_name(m), m.with_structured_output(schema, **kwargs)) for m in self.models])


@lru_cache(maxsize=1)
def gemini_uses_vertex(key: str) -> bool:
    """Las keys de Vertex AI en modo expres (formato `AQ.`) no sirven contra la API de AI Studio (403) y si contra
    aiplatform.googleapis.com. `HEATSIGNAL_GEMINI_VERTEX` = 1/0 fuerza el modo; sin definir, se decide por el formato.
    Verificado 2026-10-18: 3.5-flash, 3.8-flash y 3.1-flash-lite con json_schema via Vertex expres (ON_DEMAND, se
    factura por uso en el proyecto de la key: no tiene el tope gratis de 20 pedidos/dia/modelo de AI Studio)."""
    forced = os.environ.get("HEATSIGNAL_GEMINI_VERTEX", "").strip().lower()
    if forced in ("1", "true", "si", "yes"):
        return True
    if forced in ("0", "false", "no"):
        return False
    return key.startswith("AQ.")


def _gemini_chat_class() -> type:
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI


@lru_cache(maxsize=1)
def _anthropic_chat_class() -> type:
    from langchain_anthropic import ChatAnthropic

    class _StructuredJsonChatAnthropic(ChatAnthropic):
        """ChatAnthropic con `method="json_schema"` por defecto en `with_structured_output`."""

        def with_structured_output(self, schema: Any, *, method: str = "json_schema", **kwargs: Any):  # type: ignore[override]
            return super().with_structured_output(schema, method=method, **kwargs)

    return _StructuredJsonChatAnthropic


def make_llms(
    provider: str = "anthropic",
    cheap_model: str | None = None,
    strong_model: str | None = None,
    *,
    api_key: str | None = None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    max_retries: int = 2,
    source: str = "graph",
    track_spend: bool = True,
) -> ModelRouting:
    """Construye el par (cheap, strong). Las keys se leen del entorno en ESTE momento.

    Orden: Anthropic (si hay key) y despues Gemini (si hay key) como fallback.
    Cada modelo anota sus tokens y su costo de lista en el registro de gasto (`agents/spend.py`, `source`), que es
    lo que usa el tope semanal.
    """
    # Modelos de Anthropic: argumento > HEATSIGNAL_ANTHROPIC_{CHEAP,STRONG}_MODEL > default (2026-11-19: en la PC el
    # grafo corre cada hora con Haiku tambien en debate/CIO/redactor para entrar en el tope semanal).
    cheap_model = cheap_model or os.environ.get("HEATSIGNAL_ANTHROPIC_CHEAP_MODEL") or DEFAULT_CHEAP_MODEL
    strong_model = strong_model or os.environ.get("HEATSIGNAL_ANTHROPIC_STRONG_MODEL") or DEFAULT_STRONG_MODEL
    if provider not in ("anthropic", "gemini"):
        raise UnsupportedProviderError(f"proveedor {provider!r} no soportado ('anthropic' o 'gemini')")
    a_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
    g_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    chains: list[tuple[str, Any, Any]] = []
    cb: dict[str, Any] = {}
    if track_spend:
        from .spend import make_callback

        cb = {"callbacks": [make_callback(source)]}
    if a_key and provider == "anthropic":
        chat_cls = _anthropic_chat_class()
        chains.append(("anthropic",
                       chat_cls(model=cheap_model, api_key=a_key, max_tokens=max_tokens, max_retries=max_retries, **cb),
                       chat_cls(model=strong_model, api_key=a_key, max_tokens=max_tokens, max_retries=max_retries, **cb)))
    if g_key:
        base_cls = _gemini_chat_class()
        if gemini_uses_vertex(g_key):
            import functools

            g_cls = functools.partial(base_cls, vertexai=True)
        else:
            g_cls = base_cls
        g_cheap = os.environ.get("HEATSIGNAL_GEMINI_CHEAP_MODEL", DEFAULT_GEMINI_CHEAP)
        g_strong = os.environ.get("HEATSIGNAL_GEMINI_STRONG_MODEL", DEFAULT_GEMINI_STRONG)
        chains.append(("gemini",
                       g_cls(model=g_cheap, google_api_key=g_key, max_output_tokens=max_tokens, max_retries=max_retries, **cb),
                       g_cls(model=g_strong, google_api_key=g_key, max_output_tokens=max_tokens, max_retries=max_retries, **cb)))
        b_cheap = os.environ.get("HEATSIGNAL_GEMINI_CHEAP_BACKUP", DEFAULT_GEMINI_CHEAP_BACKUP)
        b_strong = os.environ.get("HEATSIGNAL_GEMINI_STRONG_BACKUP", DEFAULT_GEMINI_STRONG_BACKUP)
        if b_cheap and b_strong:
            chains.append(("gemini-backup",
                           g_cls(model=b_cheap, google_api_key=g_key, max_output_tokens=max_tokens, max_retries=max_retries, **cb),
                           g_cls(model=b_strong, google_api_key=g_key, max_output_tokens=max_tokens, max_retries=max_retries, **cb)))
        last = os.environ.get("HEATSIGNAL_GEMINI_LAST_RESORT", DEFAULT_GEMINI_LAST_RESORT)
        if last:
            m = g_cls(model=last, google_api_key=g_key, max_output_tokens=max_tokens, max_retries=max_retries, **cb)
            chains.append(("gemini-last", m, m))
    if not chains:
        raise MissingApiKeyError("falta ANTHROPIC_API_KEY o GOOGLE_API_KEY (variable de entorno o argumento api_key)")
    names = tuple(c[0] for c in chains)
    if len(chains) == 1:
        return ModelRouting(cheap=chains[0][1], strong=chains[0][2], providers=names)
    return ModelRouting(cheap=FallbackChatModel(*(c[1] for c in chains)),
                        strong=FallbackChatModel(*(c[2] for c in chains)), providers=names)
