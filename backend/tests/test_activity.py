"""Registro de actividad (api/activity_api.py) con systemctl/journalctl falsos."""

from __future__ import annotations

import json

import httpx
from fastapi import FastAPI

from heatsignal.api import activity_api as A

SHOW = """Id=heatsignal-eval.service
Description=HeatSignal evaluation job
Type=oneshot
ActiveState=inactive
SubState=dead
Result=success
ExecMainStartTimestamp=@1000
ExecMainExitTimestamp=@1012
ExecMainStatus=0
NRestarts=0
MemoryCurrent=[not set]

Id=heatsignal-ingestion.service
Description=HeatSignal ingestion
Type=simple
ActiveState=active
SubState=running
Result=success
ExecMainStartTimestamp=@900
ExecMainExitTimestamp=
ExecMainStatus=0
NRestarts=2
MemoryCurrent=1048576

Id=heatsignal-backup.service
Description=Backup
Type=oneshot
ActiveState=failed
SubState=failed
Result=exit-code
ExecMainStartTimestamp=@950
ExecMainExitTimestamp=@960
ExecMainStatus=1
NRestarts=0
MemoryCurrent=[not set]
"""


def fake(cmd):
    if "list-units" in cmd:
        return ("heatsignal-eval.service loaded inactive dead x\nheatsignal-eval.timer loaded active waiting x\n"
                "heatsignal-ingestion.service loaded active running x\nheatsignal-backup.service loaded failed failed x\n"
                "evil.service loaded x\n")
    if "list-timers" in cmd:
        return json.dumps([{"unit": "heatsignal-eval.timer", "activates": "heatsignal-eval.service",
                            "next": 2_000_000_000, "last": 1_000_000_000}])
    if cmd[1] == "--user" and cmd[2] == "show":
        assert "evil.service" not in cmd
        return SHOW
    if cmd[0] == "journalctl":
        return "linea 1\nlinea 2\n"
    raise AssertionError(cmd)


def test_units_parse_state_duration_and_timer():
    us = {u["name"]: u for u in A.units(fake)}
    assert set(us) == {"eval", "ingestion", "backup"}
    ev = us["eval"]
    assert ev["kind"] == "programado" and ev["duration_s"] == 12 and ev["next_ms"] == 2_000_000 and ev["ok"]
    assert "hipótesis" in ev["what"]
    ing = us["ingestion"]
    assert ing["kind"] == "permanente" and ing["duration_s"] is None and ing["restarts"] == 2 and ing["memory_bytes"] == 1048576
    assert not us["backup"]["ok"] and us["backup"]["exit_status"] == 1
    assert [u["kind"] for u in A.units(fake)][0] == "permanente"


def test_timeline_merges_and_sorts():
    us = A.units(fake)
    ev = A.timeline(us, [{"ts_ms": 2_000_000, "run_id": "r1", "status": "ran", "n_hypotheses": 3, "detail": "x"}],
                    [{"ts_ms": 1_500_000, "section": "operaciones", "action": "abrir", "target": "BTC", "status": "ok"}])
    assert [e["kind"] for e in ev[:2]] == ["ciclo del grafo", "acción del panel"]
    assert any(e["status"] == "error" and e["who"] == "backup" for e in ev)


class Ctx:
    cycle_log = None
    manual = None


async def test_endpoints_and_unit_whitelist():
    app = FastAPI()
    A.register_activity(app, Ctx(), lambda x: x, run=fake)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p") as c:
        d = (await c.get("/api/activity")).json()
        assert d["summary"]["failed"] == ["backup"] and d["errors"] == []
        r = await c.get("/api/activity/logs/heatsignal-eval.service")
        assert r.json()["lines"] == ["linea 1", "linea 2"]
        assert (await c.get("/api/activity/logs/sshd.service")).status_code == 400


async def test_systemd_down_is_declared():
    def broken(cmd):
        raise RuntimeError("Failed to connect to bus")

    app = FastAPI()
    A.register_activity(app, Ctx(), lambda x: x, run=broken)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p") as c:
        d = (await c.get("/api/activity")).json()
        assert d["units"] == [] and "bus" in d["errors"][0]
        assert (await c.get("/api/activity/logs/heatsignal-eval.service")).status_code == 503
