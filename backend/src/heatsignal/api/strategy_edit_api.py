"""
Editar estrategias desde el panel (etapa 3, 2026-12-08). Anti-p-hacking: nada se borra ni se reescribe.

  POST /api/strategies/{id}/status   {action: pause|resume|archive, note}  -> evento de estado nuevo
  POST /api/strategies/{id}/version  {description, entry_conditions, exit_conditions, note}
                                     -> registra una estrategia NUEVA (entry_conditions.version_of = id vieja)
                                        y archiva la vieja; sus hipotesis y estadisticas quedan como estan.

Pausada o archivada: el grafo no la instancia (pipeline.analysis.active_strategies). Archivada es final.
Toda accion queda en el registro de acciones del panel (seccion "estrategias"). El registro SQLite es del hilo del
loop: se usa sin to_thread, como el resto de /api/strategies.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..evaluation.strategy_registry import StrategyHypothesis, StrategyStatus

STOPPED = {StrategyStatus.PAUSED, StrategyStatus.ARCHIVED}


class StatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["pause", "resume", "archive"]
    note: str = Field(min_length=3, max_length=500)


class VersionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str = Field(min_length=5, max_length=2000)
    entry_conditions: dict[str, Any]
    exit_conditions: dict[str, Any]
    note: str = Field(min_length=3, max_length=500)


def next_status(current: StrategyStatus, history: list[StrategyStatus], action: str) -> StrategyStatus:
    """Transicion pedida -> estado nuevo, o ValueError con el motivo."""
    if current == StrategyStatus.ARCHIVED:
        raise ValueError("la estrategia esta archivada (es final): para seguir, crea una version nueva")
    if action == "archive":
        return StrategyStatus.ARCHIVED
    if action == "pause":
        if current not in (StrategyStatus.PENDING, StrategyStatus.RUNNING):
            raise ValueError(f"solo se pausa una estrategia registrada o activa (esta {current.value})")
        return StrategyStatus.PAUSED
    if current != StrategyStatus.PAUSED:
        raise ValueError(f"solo se reanuda una estrategia pausada (esta {current.value})")
    before = [s for s in history if s not in STOPPED]
    return before[-1] if before else StrategyStatus.PENDING


def register_strategy_edit(app: FastAPI, ctx: Any, json_safe: Any, action_body: Any) -> None:
    def registry() -> Any:
        if getattr(ctx, "registry", None) is None:
            raise HTTPException(status_code=503, detail="registro de estrategias no disponible (evaluacion apagada)")
        return ctx.registry

    def record(action: str, status: str, target: str, params: dict[str, Any], detail: str = "",
               result: dict[str, Any] | None = None) -> None:
        man = getattr(ctx, "manual", None)
        if man is None:
            return
        from ..paper.manual import ActionLog

        ActionLog(man.log_path).record(action, status, target=target, params=params, detail=detail, result=result,
                                       section="estrategias")

    @app.post("/api/strategies/{strategy_id}/status")
    async def strategy_status(strategy_id: UUID, request: Request) -> Any:
        body = await action_body(request, StatusBody)
        reg = registry()
        s = reg.get(strategy_id)
        if s is None:
            raise HTTPException(status_code=404, detail=f"estrategia {strategy_id} no esta registrada")
        try:
            new = next_status(s.status, [st for st, _ in reg.status_history(strategy_id)], body.action)
        except ValueError as exc:
            record(body.action, "rechazada", str(strategy_id), body.model_dump(), detail=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from None
        reg.set_status(strategy_id, new)
        record(body.action, "ok", f"{s.description.split(':')[0]} ({strategy_id})", body.model_dump(),
               result={"from": s.status.value, "to": new.value})
        return {"strategy_id": str(strategy_id), "from": s.status.value, "status": new.value}

    @app.post("/api/strategies/{strategy_id}/version", status_code=201)
    async def strategy_version(strategy_id: UUID, request: Request) -> Any:
        body = await action_body(request, VersionBody)
        reg = registry()
        old = reg.get(strategy_id)
        if old is None:
            raise HTTPException(status_code=404, detail=f"estrategia {strategy_id} no esta registrada")
        entry = {k: v for k, v in body.entry_conditions.items() if k != "version_of"}
        same = (body.description.strip() == old.description and
                entry == {k: v for k, v in old.entry_conditions.items() if k != "version_of"} and
                body.exit_conditions == old.exit_conditions)
        if same:
            raise HTTPException(status_code=400, detail="la version nueva es igual a la actual: no hay nada que registrar")
        if body.description.split(":")[0].strip() == old.description.split(":")[0].strip():
            raise HTTPException(status_code=400, detail="cambia el nombre (ej. -v2): dos versiones no pueden llamarse igual")
        new = StrategyHypothesis(description=body.description.strip(), entry_conditions={**entry, "version_of": str(strategy_id)},
                                 exit_conditions=body.exit_conditions, author="panel")
        reg.register(new)
        if old.status != StrategyStatus.ARCHIVED:
            reg.set_status(strategy_id, StrategyStatus.ARCHIVED)
        record("nueva version", "ok", f"{new.description.split(':')[0]} ({new.strategy_id})",
               {"version_of": str(strategy_id), "note": body.note},
               result={"new": str(new.strategy_id), "archived": str(strategy_id)})
        return json_safe({"strategy_id": str(new.strategy_id), "version_of": str(strategy_id), "archived_old": True})
