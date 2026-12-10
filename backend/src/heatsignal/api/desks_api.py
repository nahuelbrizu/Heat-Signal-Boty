"""
Mesa de traders autonomos (desks/job.py) en el panel. Solo lectura: las mesas deciden solas (heatsignal-desks.timer).

  GET /api/desks   mesas (mandato, rendimiento con IC de Wilson, abiertas), ultimas decisiones (operar, pasar,
                   bloqueada, sin LLM, error) y el gasto de LLM de las mesas. Resuelve las operaciones vencidas.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from fastapi import FastAPI, Query


def register_desks(app: FastAPI, ctx: Any, json_safe: Any) -> None:
    def work(limit: int) -> dict[str, Any]:
        from ..desks import job as J
        from ..paper.hunches import stats

        path = J.default_db()
        if not path.exists():
            return {"status": "missing", "reason": "las mesas todavía no corrieron (heatsignal-desks.timer)",
                    "desks": [], "runs": [], "rules": J.RISK}
        store = J.DeskStore(path)
        gaps = []
        hist = getattr(ctx, "db_paths", {}).get("history")
        if hist:
            store.trades.resolve_due(hist)
        else:
            gaps.append("sin base histórica: las operaciones vencidas no se resuelven desde el panel")
        by = store.trades_by_desk()
        runs = store.runs(limit)
        desks = []
        for k, d in J.DESKS.items():
            mine = by.get(k, [])
            dr = [r for r in runs if r["desk"] == k]
            desks.append({"id": k, "name": d["name"], "mandate": d["mandate"], "stats": stats(mine),
                          "sum_r": round(sum(h["outcome"]["r"] for h in mine if h["outcome"] and h["outcome"]["r"] is not None), 2),
                          "trades": mine[:50], "last_run": dr[0] if dr else None,
                          "counts": {s: sum(1 for r in dr if r["status"] == s)
                                     for s in ("operó", "pasó", "bloqueada", "vetada", "sin_llm", "error")}})
        man = getattr(ctx, "manual", None)
        if man is not None:
            try:
                from ..paper.hunches import HunchStore

                hs = HunchStore(man.log_path)
                if hist:
                    hs.resolve_due(hist)
                mine = hs.list(limit=5000)
                desks.append({"id": "discrecional", "name": "Discrecional (vos)", "human": True,
                              "mandate": "Tus corazonadas: las cargás vos en #/corazonadas y se miden con la misma vara (R, guardadas antes del resultado).",
                              "stats": stats(mine), "trades": mine[:50], "last_run": None,
                              "sum_r": round(sum(h["outcome"]["r"] for h in mine if h["outcome"] and h["outcome"]["r"] is not None), 2),
                              "counts": {s: 0 for s in ("operó", "pasó", "bloqueada", "vetada", "sin_llm", "error")}})
            except Exception as exc:  # noqa: BLE001 - se declara
                gaps.append(f"corazonadas no disponibles: {type(exc).__name__}")
        budget: dict[str, Any] = {"cap_usd": float(os.environ.get("HEATSIGNAL_DESK_WEEKLY_USD", "1"))}
        try:
            from ..agents.spend import budget_state

            b = budget_state()
            budget.update(used_usd=round(sum(v for s, v in b.by_source.items() if s.startswith("desk")), 4),
                          total_used_usd=round(b.spent_usd, 4), total_limit_usd=b.limit_usd, reason=b.reason)
        except Exception as exc:  # noqa: BLE001 - se declara
            gaps.append(f"gasto de LLM no disponible: {type(exc).__name__}")
        jr = [r for r in runs if r["desk"] == J.JEFE]
        return {"jefe": {"id": J.JEFE, "last": jr[0] if jr else None, "n": len(jr)}, "status": "ok", "model_id": J.MODEL_ID, "desks": desks, "runs": runs, "rules": J.RISK,
                "budget": budget, "data_gaps": gaps}

    @app.get("/api/desks")
    async def desks(limit: int = Query(200, ge=10, le=1000)) -> Any:
        return json_safe(await asyncio.to_thread(work, limit))
