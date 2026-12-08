"""Notas y etiquetas de hipotesis y ciclos (api/notes_api.py): append-only, no tocan resultados."""

from __future__ import annotations

import sqlite3

import httpx
import pytest
from fastapi import FastAPI

from heatsignal.api.notes_api import register_notes
from heatsignal.api.panel_api import action_body
from heatsignal.paper.manual import ActionLog, ManualSources

H = {"X-HeatSignal-Action": "1"}


class Ctx:
    def __init__(self, tmp):
        self.manual = ManualSources(log_path=tmp / "a.sqlite", bots={}, call=None)


async def test_notes_flow(tmp_path):
    app = FastAPI()
    register_notes(app, Ctx(tmp_path), action_body)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p") as c:
        b = {"kind": "hypothesis", "target": "abc-123", "note": "entro con noticia", "tags": ["Noticia", "revisar", "noticia"]}
        assert (await c.post("/api/notes", json=b)).status_code == 403
        r = await c.post("/api/notes", json=b, headers=H)
        assert r.status_code == 201 and r.json()["tags"] == ["noticia", "revisar"]
        await c.post("/api/notes", json={**b, "note": "", "tags": ["noticia"]}, headers=H)  # cambia etiquetas
        d = (await c.get("/api/notes", params={"kind": "hypothesis", "target": "abc-123"})).json()
        assert d["tags"] == ["noticia"] and len(d["notes"]) == 2 and d["notes"][1]["note"] == "entro con noticia"
        assert (await c.get("/api/notes/tags", params={"kind": "hypothesis"})).json()["tags"] == {"abc-123": ["noticia"]}
        assert (await c.post("/api/notes", json={**b, "tags": ["con espacio"]}, headers=H)).status_code == 422
        assert (await c.post("/api/notes", json={**b, "target": "../x y"}, headers=H)).status_code == 422
        assert (await c.post("/api/notes", json={"kind": "cycle", "target": "c1", "note": " ", "tags": []}, headers=H)).status_code == 400
        assert (await c.get("/api/notes", params={"kind": "cycle", "target": "c1"})).json() == {"kind": "cycle", "target": "c1", "tags": [], "notes": []}
    assert ActionLog(tmp_path / "a.sqlite").recent(10, "hipotesis")[0]["action"] == "nota"
    with sqlite3.connect(tmp_path / "a.sqlite") as con, pytest.raises(sqlite3.DatabaseError, match="append-only"):
        con.execute("UPDATE panel_notes SET note = 1")
