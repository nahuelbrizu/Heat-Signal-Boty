"""Editar estrategias (api/strategy_edit_api.py): pausar, reanudar, archivar, version nueva. Append-only."""

from __future__ import annotations

import sqlite3

import httpx
import pytest
from fastapi import FastAPI

from heatsignal.api.panel_api import action_body
from heatsignal.api.strategy_edit_api import next_status, register_strategy_edit
from heatsignal.evaluation.strategy_registry import StrategyHypothesis, StrategyRegistry, StrategyStatus as S
from heatsignal.paper.manual import ActionLog, ManualSources
from heatsignal.pipeline.analysis import active_strategies

H = {"X-HeatSignal-Action": "1"}


def test_transitions():
    assert next_status(S.RUNNING, [S.RUNNING], "pause") == S.PAUSED
    assert next_status(S.PAUSED, [S.PENDING, S.RUNNING, S.PAUSED], "resume") == S.RUNNING
    assert next_status(S.PAUSED, [S.PAUSED], "resume") == S.PENDING
    assert next_status(S.EVALUATED, [S.EVALUATED], "archive") == S.ARCHIVED
    for cur, act in [(S.ARCHIVED, "resume"), (S.ARCHIVED, "archive"), (S.RUNNING, "resume"), (S.EVALUATED, "pause")]:
        with pytest.raises(ValueError):
            next_status(cur, [cur], act)


class Ctx:
    def __init__(self, tmp):
        self.registry = StrategyRegistry(tmp / "eval.sqlite")
        self.manual = ManualSources(log_path=tmp / "actions.sqlite", bots={}, call=None)


async def test_endpoints(tmp_path):
    ctx = Ctx(tmp_path)
    s = StrategyHypothesis(description="x-v1: algo", entry_conditions={"symbol": "BTC-USDT", "k": 1},
                           exit_conditions={"horizon_s": 3600}, author="nahue")
    ctx.registry.register(s)
    ctx.registry.set_status(s.strategy_id, S.RUNNING)
    app = FastAPI()
    register_strategy_edit(app, ctx, lambda x: x, action_body)
    base = f"/api/strategies/{s.strategy_id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p") as c:
        assert (await c.post(base + "/status", json={"action": "pause", "note": "ok"})).status_code == 403  # sin header
        assert (await c.post(base + "/status", json={"action": "pause", "note": ""}, headers=H)).status_code == 422
        r = await c.post(base + "/status", json={"action": "pause", "note": "ruido"}, headers=H)
        assert r.json()["status"] == "paused"
        assert active_strategies(ctx.registry) == []
        r = await c.post(base + "/status", json={"action": "resume", "note": "vuelve"}, headers=H)
        assert r.json()["status"] == "running" and len(active_strategies(ctx.registry)) == 1
        body = {"description": "x-v1: otra", "entry_conditions": {"symbol": "BTC-USDT", "k": 2},
                "exit_conditions": {"horizon_s": 3600}, "note": "k=2"}
        r = await c.post(base + "/version", json=body, headers=H)
        assert r.status_code == 400 and "nombre" in r.json()["detail"]
        same = {**body, "description": "x-v1: algo", "entry_conditions": {"symbol": "BTC-USDT", "k": 1}}
        assert (await c.post(base + "/version", json=same, headers=H)).status_code == 400
        r = await c.post(base + "/version", json={**body, "description": "x-v2: otra"}, headers=H)
        assert r.status_code == 201, r.text
        new = ctx.registry.get(__import__("uuid").UUID(r.json()["strategy_id"]))
        assert new.entry_conditions == {"symbol": "BTC-USDT", "k": 2, "version_of": str(s.strategy_id)}
        assert ctx.registry.get(s.strategy_id).status == S.ARCHIVED
        assert [a.strategy_id for a in active_strategies(ctx.registry)] == [new.strategy_id]
        r = await c.post(base + "/status", json={"action": "resume", "note": "otra vez"}, headers=H)
        assert r.status_code == 400 and "archivada" in r.json()["detail"]
        assert (await c.post("/api/strategies/00000000-0000-0000-0000-000000000000/status",
                             json={"action": "pause", "note": "x y"}, headers=H)).status_code == 404
    acts = ActionLog(ctx.manual.log_path).recent(20, "estrategias")
    assert [a["action"] for a in acts][:3] == ["resume", "nueva version", "resume"]
    assert acts[0]["status"] == "rechazada"
    with sqlite3.connect(tmp_path / "eval.sqlite") as c, pytest.raises(sqlite3.DatabaseError):
        c.execute("DELETE FROM strategy_status_events")
