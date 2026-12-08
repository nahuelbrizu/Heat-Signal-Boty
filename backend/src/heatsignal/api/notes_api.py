"""
Notas y etiquetas de hipotesis y ciclos (etapa 5, 2026-12-08). Solo anotan: NO cambian estados ni resultados
(anti-p-hacking: una hipotesis se resuelve contra el precio real, nunca a mano).

  GET  /api/notes?kind=hypothesis|cycle&target=ID   notas (mas nuevas primero) y etiquetas vigentes
  GET  /api/notes/tags?kind=...                      etiquetas vigentes de todos los objetivos (para filtrar)
  POST /api/notes  {kind, target, note, tags}        agrega una nota; `tags` = etiquetas vigentes desde ahora

Append-only en data/panel_actions.sqlite (tabla panel_notes): una nota no se edita ni se borra; las etiquetas
vigentes son las de la ultima nota del objetivo. Cada nota tambien va al registro de acciones.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

TARGET_RE = r"^[A-Za-z0-9_.:-]{1,80}$"
TAG_RE = re.compile(r"^[a-z0-9áéíóúñü_-]{1,24}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS panel_notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
  note TEXT NOT NULL, tags TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_panel_notes_target ON panel_notes (kind, target, id);
CREATE TRIGGER IF NOT EXISTS panel_notes_no_update BEFORE UPDATE ON panel_notes
BEGIN SELECT RAISE(ABORT, 'panel_notes es append-only'); END;
CREATE TRIGGER IF NOT EXISTS panel_notes_no_delete BEFORE DELETE ON panel_notes
BEGIN SELECT RAISE(ABORT, 'panel_notes es append-only'); END;
"""


class NoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["hypothesis", "cycle"]
    target: str = Field(pattern=TARGET_RE)
    note: str = Field("", max_length=1000)
    tags: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("tags")
    @classmethod
    def _tags(cls, v: list[str]) -> list[str]:
        out = list(dict.fromkeys(t.strip().lower() for t in v if t.strip()))
        bad = [t for t in out if not TAG_RE.match(t)]
        if bad:
            raise ValueError(f"etiquetas invalidas {bad}: minusculas, numeros, - o _, hasta 24")
        return out


class NoteStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5.0)

    def add(self, kind: str, target: str, note: str, tags: list[str], now_ms: int | None = None) -> dict[str, Any]:
        ts = now_ms or int(time.time() * 1000)
        with self._conn() as c:
            cur = c.execute("INSERT INTO panel_notes (ts_ms, kind, target, note, tags) VALUES (?,?,?,?,?)",
                            (ts, kind, target, note, json.dumps(tags)))
        return {"id": cur.lastrowid, "ts_ms": ts, "kind": kind, "target": target, "note": note, "tags": tags}

    def get(self, kind: str, target: str) -> dict[str, Any]:
        with self._conn() as c:
            rows = c.execute("SELECT id, ts_ms, note, tags FROM panel_notes WHERE kind=? AND target=? ORDER BY id DESC",
                             (kind, target)).fetchall()
        notes = [{"id": i, "ts_ms": t, "note": n, "tags": json.loads(g)} for i, t, n, g in rows]
        return {"kind": kind, "target": target, "tags": notes[0]["tags"] if notes else [], "notes": notes}

    def tags(self, kind: str) -> dict[str, list[str]]:
        with self._conn() as c:
            rows = c.execute("SELECT target, tags FROM panel_notes WHERE id IN (SELECT MAX(id) FROM panel_notes "
                             "WHERE kind=? GROUP BY target)", (kind,)).fetchall()
        return {t: json.loads(g) for t, g in rows if json.loads(g)}


def register_notes(app: FastAPI, ctx: Any, action_body: Any) -> None:
    state: dict[str, Any] = {}

    def store() -> NoteStore:
        man = getattr(ctx, "manual", None)
        if man is None:
            raise HTTPException(status_code=503, detail="notas no disponibles (sin registro de acciones)")
        if state.get("path") != man.log_path:
            state["store"], state["path"] = NoteStore(man.log_path), man.log_path
        return state["store"]

    @app.get("/api/notes/tags")
    async def notes_tags(kind: Literal["hypothesis", "cycle"]) -> Any:
        return {"kind": kind, "tags": store().tags(kind)}

    @app.get("/api/notes")
    async def notes_get(kind: Literal["hypothesis", "cycle"],
                        target: str = Query(..., pattern=TARGET_RE)) -> Any:
        return store().get(kind, target)

    @app.post("/api/notes", status_code=201)
    async def notes_add(request: Request) -> Any:
        body = await action_body(request, NoteBody)
        if not body.note.strip() and not body.tags and not store().get(body.kind, body.target)["tags"]:
            raise HTTPException(status_code=400, detail="escribi una nota o una etiqueta")
        out = store().add(body.kind, body.target, body.note.strip(), body.tags)
        from ..paper.manual import ActionLog

        ActionLog(ctx.manual.log_path).record("nota", "ok", target=f"{body.kind} {body.target}",
                                              params={"tags": body.tags, "note": body.note.strip()[:200]},
                                              section="hipotesis" if body.kind == "hypothesis" else "ciclos")
        return out
