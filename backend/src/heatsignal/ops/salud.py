"""
Salud de los servicios y los bots: detecta que algo esta caido, trabado o reiniciandose en bucle, y lo deja
anotado para que el panel lo muestre.

Por que existe (2026-12-27): el bot de Bybit se murio solo el 2026-12-15 con 53 minutos de desfasaje de reloj
(`InvalidNonce`), reintento cinco veces, se dio por vencido... y nadie se entero por doce dias. El
`ingestion/watchdog.py` solo mira la ingesta, y las `alerts/` son de oportunidades de mercado, no de
infraestructura. Entre medio la Mac durmio ocho dias y el panel tampoco lo dijo.

Que mira, por unidad de systemd:
  - `failed`                        -> caida
  - viva pero sin escribir el log   -> trabada (el caso del 2026-12-27: 11 min para arrancar con la VM saturada)
  - NRestarts subiendo              -> bucle de reinicios
  - oneshot con Result != success   -> la ultima corrida fallo
  - patrones fatales en el log      -> el bot sigue "activo" pero no puede operar (auth, reloj, "Giving up")

Las funciones de decision son puras y reciben lo que leyo otro: se prueban sin systemd ni disco.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

# Un bot escribe su latido cada ~60 s. 15 min es holgado incluso con la VM saturada, donde arrancar le llevo 11.
LOG_MUDO_MIN = 15.0
# Arrancar Freqtrade importando numpy/pandas tarda minutos en esta VM: no se lo acusa de trabado antes de esto.
GRACIA_ARRANQUE_S = 900.0
#: Lineas que significan "sigue vivo pero no puede operar". El texto va tal cual como viene del log.
PATRONES_FATALES = (
    ("reloj", r"InvalidNonce|check your server timestamp"),
    ("autenticacion", r"invalid api key|API key is invalid|AuthenticationError|Invalid API-key|retCode\":10003"),
    ("permisos", r"PermissionDenied|insufficient permission|retCode\":10005"),
    ("se dio por vencido", r"Giving up"),
)
SEVERIDADES = ("caido", "trabado", "degradado")


@dataclass(frozen=True)
class Problema:
    unidad: str
    severidad: str  # caido | trabado | degradado
    que: str        # etiqueta corta y estable: sirve de clave del episodio
    detalle: str

    def clave(self) -> str:
        return f"{self.unidad}|{self.que}"


@dataclass(frozen=True)
class Unidad:
    """Lo que systemd dice de una unidad, ya parseado."""

    nombre: str
    active: str = "inactive"       # active | inactive | failed | activating | deactivating
    sub: str = "dead"              # running | exited | dead | failed | start
    result: str = "success"
    n_restarts: int = 0
    arrancada_hace_s: float | None = None
    servicio_largo: bool = False   # un bot/daemon (deberia estar siempre running), no un oneshot de timer
    log: str | None = None         # archivo de log propio (Freqtrade), si tiene
    log_mudo_min: float | None = None
    log_cola: str = ""             # ultimas lineas, para buscar patrones fatales


def _fatales(cola: str) -> list[tuple[str, str]]:
    out = []
    for etiqueta, patron in PATRONES_FATALES:
        m = re.search(patron, cola, re.IGNORECASE)
        if m:
            linea = next((l for l in reversed(cola.splitlines()) if re.search(patron, l, re.IGNORECASE)), m.group(0))
            out.append((etiqueta, " ".join(linea.split())[:300]))
    return out


def revisar_unidad(u: Unidad, n_restarts_previo: int | None = None) -> list[Problema]:
    """Todos los problemas de UNA unidad. Lista vacia = esta bien."""
    if u.active == "failed" or u.result not in ("success", ""):
        detalle = f"systemd: ActiveState={u.active} SubState={u.sub} Result={u.result}"
        return [Problema(u.nombre, "caido", "la unidad fallo", detalle)]

    problemas: list[Problema] = []
    arrancando = u.arrancada_hace_s is not None and u.arrancada_hace_s < GRACIA_ARRANQUE_S

    if u.servicio_largo:
        if u.active != "active" or u.sub != "running":
            problemas.append(Problema(u.nombre, "caido", "no esta corriendo",
                                      f"systemd: ActiveState={u.active} SubState={u.sub}"))
        elif u.log_mudo_min is not None and u.log_mudo_min > LOG_MUDO_MIN and not arrancando:
            problemas.append(Problema(u.nombre, "trabado", "no escribe el log",
                                      f"ultima linea hace {u.log_mudo_min:.0f} min (vivo pero sin avanzar)"))
        if n_restarts_previo is not None and u.n_restarts > n_restarts_previo:
            problemas.append(Problema(u.nombre, "degradado", "se reinicio solo",
                                      f"NRestarts paso de {n_restarts_previo} a {u.n_restarts}"))

    for etiqueta, linea in _fatales(u.log_cola):
        problemas.append(Problema(u.nombre, "degradado", f"error de {etiqueta} en el log", linea))
    return problemas


def revisar(unidades: Iterable[Unidad], previos: dict[str, int] | None = None) -> list[Problema]:
    previos = previos or {}
    out: list[Problema] = []
    for u in unidades:
        out.extend(revisar_unidad(u, previos.get(u.nombre)))
    return sorted(out, key=lambda p: (SEVERIDADES.index(p.severidad), p.unidad))


# --------------------------------------------------------------------------- lectura real de systemd

_CAMPOS = ("ActiveState", "SubState", "Result", "NRestarts", "ExecMainStartTimestamp", "Restart", "ExecStart")


def leer_unidad(nombre: str, ahora: float, correr: Callable[[list[str]], str] | None = None,
                leer_log: Callable[[str], tuple[float, str]] | None = None) -> Unidad:
    correr = correr or _correr
    salida = correr(["systemctl", "--user", "show", nombre, "--timestamp=unix",
                     "-p", ",".join(_CAMPOS)])
    d: dict[str, str] = {}
    for linea in salida.splitlines():
        if "=" in linea:
            k, _, v = linea.partition("=")
            d[k] = v
    arranque = d.get("ExecMainStartTimestamp", "")
    hace = ahora - float(arranque[1:]) if arranque.startswith("@") else None
    # Restart=always/on-failure => se espera que este siempre arriba. Un oneshot de timer no.
    largo = d.get("Restart", "no") not in ("", "no")
    log = None
    m = re.search(r"--logfile[= ](\S+)", d.get("ExecStart", ""))
    if m:
        log = m.group(1).rstrip('"')
    mudo, cola = (None, "")
    if log:
        try:
            mudo, cola = (leer_log or _leer_log)(log)
        except OSError:
            mudo, cola = (None, "")
    return Unidad(nombre=nombre, active=d.get("ActiveState", "inactive"), sub=d.get("SubState", "dead"),
                  result=d.get("Result", "success"), n_restarts=int(d.get("NRestarts") or 0),
                  arrancada_hace_s=hace, servicio_largo=largo, log=log, log_mudo_min=mudo, log_cola=cola)


def _correr(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False).stdout


def _leer_log(path: str, bytes_cola: int = 20_000, ventana_min: float = 30.0) -> tuple[float, str]:
    """(minutos desde la ultima escritura, ultimas lineas recientes).

    Solo se devuelven las lineas de los ultimos `ventana_min`: si no, un error de hace una semana seguiria
    disparando la misma alerta para siempre.
    """
    p = Path(path)
    mudo = (time.time() - p.stat().st_mtime) / 60
    with p.open("rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - bytes_cola))
        cola = f.read().decode("utf-8", "replace")
    corte = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - ventana_min * 60))
    recientes = [l for l in cola.splitlines() if l[:19] >= corte or not l[:4].isdigit()]
    return mudo, "\n".join(recientes)


# --------------------------------------------------------------------------- episodios

SCHEMA = """
CREATE TABLE IF NOT EXISTS episodios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clave TEXT NOT NULL,
    unidad TEXT NOT NULL,
    severidad TEXT NOT NULL,
    que TEXT NOT NULL,
    detalle TEXT NOT NULL,
    abierto_ms INTEGER NOT NULL,
    visto_ms INTEGER NOT NULL,
    cerrado_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ep_abierto ON episodios (abierto_ms);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ep_abierta ON episodios (clave) WHERE cerrado_ms IS NULL;
"""


class SaludStore:
    """Un episodio por problema: se abre cuando aparece, se cierra cuando deja de verse.

    Asi el panel puede decir "hace 3 h" y no repetir el mismo aviso en cada corrida, que es lo que vuelve
    inservible a un sistema de alertas.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        import sqlite3

        self._sqlite3 = sqlite3
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self):
        return self._sqlite3.connect(str(self.path), timeout=10)

    def sincronizar(self, problemas: list[Problema], ahora_ms: int) -> tuple[list[Problema], list[str]]:
        """Abre los nuevos, refresca los que siguen, cierra los que se arreglaron. (nuevos, claves cerradas)."""
        vistos = {p.clave(): p for p in problemas}
        nuevos: list[Problema] = []
        with self._conn() as c:
            abiertos = {r[0] for r in c.execute("SELECT clave FROM episodios WHERE cerrado_ms IS NULL")}
            for clave, p in vistos.items():
                if clave in abiertos:
                    c.execute("UPDATE episodios SET visto_ms = ?, detalle = ? WHERE clave = ? AND cerrado_ms IS NULL",
                              (ahora_ms, p.detalle, clave))
                else:
                    c.execute("INSERT INTO episodios (clave, unidad, severidad, que, detalle, abierto_ms, visto_ms)"
                              " VALUES (?,?,?,?,?,?,?)",
                              (clave, p.unidad, p.severidad, p.que, p.detalle, ahora_ms, ahora_ms))
                    nuevos.append(p)
            cerradas = sorted(abiertos - set(vistos))
            for clave in cerradas:
                c.execute("UPDATE episodios SET cerrado_ms = ? WHERE clave = ? AND cerrado_ms IS NULL",
                          (ahora_ms, clave))
        return nuevos, cerradas

    def abiertos(self) -> list[dict[str, Any]]:
        with self._conn() as c:
            filas = c.execute("SELECT unidad, severidad, que, detalle, abierto_ms, visto_ms FROM episodios"
                              " WHERE cerrado_ms IS NULL ORDER BY abierto_ms").fetchall()
        return [{"unidad": f[0], "severidad": f[1], "que": f[2], "detalle": f[3], "abierto_ms": f[4],
                 "visto_ms": f[5]} for f in filas]

    def recientes(self, limite: int = 30) -> list[dict[str, Any]]:
        with self._conn() as c:
            filas = c.execute("SELECT unidad, severidad, que, detalle, abierto_ms, cerrado_ms FROM episodios"
                              " ORDER BY abierto_ms DESC LIMIT ?", (limite,)).fetchall()
        return [{"unidad": f[0], "severidad": f[1], "que": f[2], "detalle": f[3], "abierto_ms": f[4],
                 "cerrado_ms": f[5]} for f in filas]


def avisar(nuevos: list[Problema], url: str | None = None, timeout: float = 10.0) -> str | None:
    """Manda los problemas NUEVOS a un webhook, si hay uno configurado. Sin url no hace nada y no es un error.

    Solo los nuevos: repetir el mismo aviso cada 5 min es la forma mas rapida de que se deje de mirar.
    """
    url = url or os.environ.get("HEATSIGNAL_SALUD_WEBHOOK") or None
    if not url or not nuevos:
        return None
    import urllib.error
    import urllib.request

    texto = "HeatSignal: " + "; ".join(f"{p.unidad} {p.severidad} ({p.que})" for p in nuevos)
    cuerpo = json.dumps({"texto": texto, "problemas": [asdict(p) for p in nuevos]}).encode()
    req = urllib.request.Request(url, data=cuerpo, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - url que puso el usuario
            return f"aviso enviado ({r.status})"
    except Exception as exc:  # noqa: BLE001 - que falle el aviso no puede romper la revision
        return f"no se pudo avisar: {type(exc).__name__}: {exc}"[:200]


UNIDADES_POR_DEFECTO = (
    "heatsignal-ingestion.service",
    "heatsignal-freqtrade.service",
    "heatsignal-freqtrade-bybitdemo.service",
    # Intradia de Bybit en dry-run (2026-12-31): van aca por la misma razon que todo lo demas, el bot de la
    # demo se murio una vez y nadie se entero por doce dias.
    "heatsignal-freqtrade-bybit30m.service",
    "heatsignal-freqtrade-bybit1h.service",
    "heatsignal-freqtrade-hyp.service",
    "heatsignal-freqtrade-manual.service",
    "heatsignal-eval.service",
    "heatsignal-ft-bridge.service",
    "heatsignal-desks.service",
    "heatsignal-paperbot.service",
    "heatsignal-alerts.service",
    "heatsignal-macro.service",
    "heatsignal-history.service",
    "heatsignal-research.service",
    "heatsignal-lab-worker.service",
)


def main() -> int:
    ahora = time.time()
    ahora_ms = int(ahora * 1000)
    data = Path(os.environ.get("HEATSIGNAL_DATA_DIR", "~/heatsignal/data")).expanduser()
    nombres = [n.strip() for n in (os.environ.get("HEATSIGNAL_SALUD_UNIDADES") or "").split(",") if n.strip()]
    nombres = nombres or list(UNIDADES_POR_DEFECTO)

    estado_f = data / "salud_restarts.json"
    previos: dict[str, int] = {}
    if estado_f.exists():
        try:
            previos = json.loads(estado_f.read_text())
        except ValueError:
            previos = {}

    unidades = [leer_unidad(n, ahora) for n in nombres]
    problemas = revisar(unidades, previos)

    store = SaludStore(data / "salud.sqlite")
    nuevos, cerrados = store.sincronizar(problemas, ahora_ms)
    estado_f.write_text(json.dumps({u.nombre: u.n_restarts for u in unidades}))
    aviso = avisar(nuevos)

    print(json.dumps({"revisadas": len(unidades), "problemas": len(problemas), "nuevos": len(nuevos),
                      "cerrados": cerrados, "aviso": aviso,
                      "detalle": [asdict(p) for p in problemas]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
