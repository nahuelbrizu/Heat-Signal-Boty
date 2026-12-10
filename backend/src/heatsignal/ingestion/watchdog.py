"""
Perro guardian de la ingesta (2026-12-09, aprobado por el usuario). Motivo: el 2026-12-09 heatsignal-ingestion quedo
colgada 12 h (proceso vivo, hilo principal esperando un lock, sin velas nuevas ni panel). `Restart=always` solo cubre
caidas, no cuelgues.

Cada 5 min (heatsignal-watchdog.timer) mira la ultima vela de bars_1m y si el panel responde. Si falla dos veces
seguidas (y la ingesta lleva mas de 10 min arriba), reinicia heatsignal-ingestion. Cada chequeo y cada reinicio
quedan en el journal. Nunca toca otra unidad.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path

UNIT = "heatsignal-ingestion.service"
STALE_MIN = 10
GRACE_S = 600


def bars_age_min(history_db: str | Path, now: float) -> float | None:
    try:
        c = sqlite3.connect(f"file:{history_db}?mode=ro", uri=True, timeout=10)
        try:
            m = c.execute("SELECT MAX(minute_ms) FROM bars_1m WHERE minute_ms > ?", ((now - 2 * 86400) * 1000,)).fetchone()[0]
        finally:
            c.close()
    except sqlite3.Error:
        return None
    return None if m is None else (now * 1000 - m) / 60000


def panel_ok(url: str = "http://127.0.0.1:18001/", timeout: float = 30) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 - localhost fijo
            return r.status < 500
    except Exception:  # noqa: BLE001
        return False


def decide(age_min: float | None, panel: bool, prev_fails: int, up_s: float | None) -> tuple[int, bool, list[str]]:
    """(fallas seguidas, reiniciar?, motivos)."""
    why = []
    if age_min is None or age_min > STALE_MIN:
        why.append("sin velas nuevas" + (f" hace {age_min:.0f} min" if age_min is not None else ""))
    if not panel:
        why.append("el panel no responde")
    if not why:
        return 0, False, []
    fails = prev_fails + 1
    if up_s is not None and up_s < GRACE_S:
        return fails, False, why + [f"ingesta recien arrancada ({up_s:.0f} s): espero"]
    return fails, fails >= 2, why


def _uptime_s(now: float) -> float | None:
    out = subprocess.run(["systemctl", "--user", "show", UNIT, "-p", "ExecMainStartTimestamp", "--timestamp=unix", "--value"],
                         capture_output=True, text=True, timeout=20, check=False).stdout.strip()
    return now - float(out[1:]) if out.startswith("@") else None


def main() -> int:
    now = time.time()
    data = Path(os.environ.get("HEATSIGNAL_DATA_DIR", "~/heatsignal/data")).expanduser()
    state_f = data / "watchdog_state.json"
    prev = json.loads(state_f.read_text()).get("fails", 0) if state_f.exists() else 0
    age = bars_age_min(data / "heatsignal_history.sqlite", now)
    fails, restart, why = decide(age, panel_ok(), prev, _uptime_s(now))
    state_f.write_text(json.dumps({"fails": 0 if restart else fails, "ts": now, "why": why}))
    print(json.dumps({"bars_age_min": None if age is None else round(age, 1), "fails": fails, "restart": restart,
                      "why": why}, ensure_ascii=False))
    if restart:
        subprocess.run(["systemctl", "--user", "restart", "--no-block", UNIT], timeout=20, check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
