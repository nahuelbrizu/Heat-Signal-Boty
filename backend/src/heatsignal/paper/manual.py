"""
Operaciones manuales desde el panel (etapa 1 de "editar desde la UI", 2026-12-08). Nunca plata real.

Dos destinos:
  - "manual": Freqtrade dry-run propio (`heatsignal-freqtrade-manual`, API 127.0.0.1:18084, ManualV1 no opera sola).
    Largo o corto, apalancamiento hasta el limite, stop y toma de ganancia por operacion.
  - "demo": la demo de Bybit (`heatsignal-freqtrade-bybitdemo`, donchian-ensemble-v1; ordenes reales, fondos
    ficticios). Solo largo, 1x, y solo en pares donde la estrategia no tiene posicion. La estrategia ignora los trades
    con tag manual, pero mientras uno esta abierto no puede entrar en ese par (se avisa).

Tag (`enter_tag`): man:<id8>:<apalancamiento>:<stop_bp>:<toma_bp> (bp = centesimos de % del movimiento del precio).
Bloque identico en ManualV1.py y DonchianEnsembleV1.py (test_manual.py lo verifica). Las estadisticas de las
estrategias excluyen estos trades (freqtrade_db.paper_state / brief / demo_vs_dryrun).

Revision de riesgo, adaptada de trader-risk y trader-budget (github.com/Jakeschincariol/day-trader-skill, MIT) a cripto
24/7: stop obligatorio, perdida maxima al stop por operacion y por dia UTC (suma de las perdidas maximas de las
operaciones abiertas hoy, ganen o pierdan), operaciones por dia, ganancia/riesgo minima, apalancamiento maximo por
destino, monto minimo/maximo, par ocupado. Cerrar nunca se bloquea. Los limites se editan desde el panel: cada
version queda guardada (risk_limits, append-only) y cada operacion guarda los limites con que paso.

Registro: cada accion (revisar no; abrir, cerrar, editar limites), aceptada, rechazada o con error, es una fila de
`panel_actions` (data/panel_actions.sqlite, append-only con triggers). Es la base del registro de actividad.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# >>> tag manual: bloque identico en ManualV1.py, DonchianEnsembleV1.py y heatsignal/paper/manual.py (test_manual.py)
MANUAL_TAG_RE = re.compile(r"^man:([0-9a-f]{8}):([1-9]):([0-9]{1,4}):([0-9]{1,5})$")
MANUAL_EXIT_STOP = "manual_stop"
MANUAL_EXIT_TAKE = "manual_toma"


def is_manual_tag(tag) -> bool:
    return bool(tag) and str(tag).startswith("man:")


def decode_manual_tag(tag):
    """'man:1a2b3c4d:2:150:300' -> {'id': '1a2b3c4d', 'leverage': 2, 'stop': 0.015, 'take': 0.03}; None si no es valido.

    stop / take: movimiento del precio desde la entrada (fraccion; 150 bp = 1,5 %). 0 = sin stop / sin toma."""
    m = MANUAL_TAG_RE.match(str(tag or "").strip())
    if not m:
        return None
    return {"id": m.group(1), "leverage": int(m.group(2)), "stop": int(m.group(3)) / 10_000,
            "take": int(m.group(4)) / 10_000}


def manual_exit_reason(tag, current_profit, leverage):
    """Stop o toma de una operacion manual. current_profit es el de Freqtrade (sobre el margen: incluye apalancamiento
    y comisiones); dividido por el apalancamiento da ~ el movimiento del precio a favor."""
    d = decode_manual_tag(tag)
    if d is None:
        return None
    move = float(current_profit) / max(float(leverage or 1.0), 1.0)
    if d["stop"] and move <= -d["stop"]:
        return MANUAL_EXIT_STOP
    if d["take"] and move >= d["take"]:
        return MANUAL_EXIT_TAKE
    return None
# <<< tag manual


FEE_ROUNDTRIP = 0.001  # ~0,05 % por lado (taker de futuros): se suma a la perdida al stop
DAY_MS = 86_400_000
SECTION = "operaciones"

DEFAULT_LIMITS: dict[str, Any] = {
    "max_loss_trade_usd": 50.0,
    "max_loss_day_usd": 150.0,
    "max_trades_day": 5,
    "min_reward_risk": 1.0,
    "require_stop": True,
    "max_leverage_manual": 3,
    "max_leverage_demo": 1,
    "min_stake_usd": 10.0,
    "max_stake_usd": 5000.0,
}
# (tipo, minimo, maximo) de cada limite editable
LIMIT_BOUNDS: dict[str, tuple[type, float, float]] = {
    "max_loss_trade_usd": (float, 1, 10_000),
    "max_loss_day_usd": (float, 1, 50_000),
    "max_trades_day": (int, 1, 100),
    "min_reward_risk": (float, 0, 10),
    "require_stop": (bool, 0, 1),
    "max_leverage_manual": (int, 1, 5),
    "max_leverage_demo": (int, 1, 1),  # donchian-ensemble-v1 opera a 1x: la demo no admite otro
    "min_stake_usd": (float, 5, 1000),
    "max_stake_usd": (float, 10, 100_000),
}
LIMIT_LABELS = {
    "max_loss_trade_usd": "Perdida maxima por operacion (US$, al stop)",
    "max_loss_day_usd": "Perdida maxima por dia UTC (US$, suma al stop)",
    "max_trades_day": "Operaciones por dia UTC",
    "min_reward_risk": "Ganancia / riesgo minima",
    "require_stop": "Stop obligatorio",
    "max_leverage_manual": "Apalancamiento maximo (bot manual)",
    "max_leverage_demo": "Apalancamiento maximo (demo Bybit)",
    "min_stake_usd": "Monto minimo (US$ de margen)",
    "max_stake_usd": "Monto maximo (US$ de margen)",
}


class ManualError(Exception):
    """Error para el panel: status HTTP + mensaje en espanol."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


# ---- tags --------------------------------------------------------------------------------------------------


def encode_manual_tag(trade_id8: str, leverage: int, stop_pct: float | None, take_pct: float | None) -> str:
    """Porcentajes (1.5 = 1,5 %) -> tag. None o 0 = sin stop / sin toma."""
    tag = f"man:{trade_id8}:{int(leverage)}:{round((stop_pct or 0) * 100)}:{round((take_pct or 0) * 100)}"
    if decode_manual_tag(tag) is None:
        raise ValueError(f"tag manual invalido: {tag}")
    return tag


def to_pair(symbol: str) -> str:
    """'BTC-USDT' -> 'BTC/USDT:USDT' (perpetuo lineal de Freqtrade)."""
    base, quote = symbol.upper().split("-")
    return f"{base}/{quote}:{quote}"


def to_symbol(pair: str | None) -> str | None:
    if not pair:
        return None
    return pair.split(":")[0].replace("/", "-").upper()


# ---- limites y registro (data/panel_actions.sqlite) --------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS panel_actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_ms INTEGER NOT NULL,
  section TEXT NOT NULL,
  action TEXT NOT NULL,
  target TEXT,
  params TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL CHECK (status IN ('ok', 'rechazada', 'error')),
  detail TEXT,
  result TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_panel_actions_ts ON panel_actions (ts_ms);
CREATE TRIGGER IF NOT EXISTS panel_actions_no_update BEFORE UPDATE ON panel_actions
  BEGIN SELECT RAISE(ABORT, 'panel_actions es append-only'); END;
CREATE TRIGGER IF NOT EXISTS panel_actions_no_delete BEFORE DELETE ON panel_actions
  BEGIN SELECT RAISE(ABORT, 'panel_actions es append-only'); END;
CREATE TABLE IF NOT EXISTS risk_limits (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_ms INTEGER NOT NULL,
  limits TEXT NOT NULL,
  note TEXT
);
CREATE TRIGGER IF NOT EXISTS risk_limits_no_update BEFORE UPDATE ON risk_limits
  BEGIN SELECT RAISE(ABORT, 'risk_limits es append-only'); END;
CREATE TRIGGER IF NOT EXISTS risk_limits_no_delete BEFORE DELETE ON risk_limits
  BEGIN SELECT RAISE(ABORT, 'risk_limits es append-only'); END;
"""


def _dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)


class ActionLog:
    """Registro append-only de acciones del panel y versiones de los limites de riesgo. Una conexion por llamada
    (se usa desde hilos)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=5.0)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def record(self, action: str, status: str, *, target: str | None = None, params: dict[str, Any] | None = None,
               detail: str | None = None, result: dict[str, Any] | None = None, section: str = SECTION,
               now_ms: int | None = None) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO panel_actions (ts_ms, section, action, target, params, status, detail, result) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (now_ms or int(time.time() * 1000), section, action, target, _dumps(params or {}), status,
                 (detail or None) and str(detail)[:500], _dumps(result or {})))
            return int(cur.lastrowid)

    def recent(self, limit: int = 50, section: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT id, ts_ms, section, action, target, params, status, detail, result FROM panel_actions"
        args: list[Any] = []
        if section:
            q += " WHERE section = ?"
            args.append(section)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        with self._conn() as c:
            rows = c.execute(q, args).fetchall()
        return [{"id": r[0], "ts_ms": r[1], "section": r[2], "action": r[3], "target": r[4],
                 "params": json.loads(r[5] or "{}"), "status": r[6], "detail": r[7],
                 "result": json.loads(r[8] or "{}")} for r in rows]

    def opens_since(self, since_ms: int) -> list[dict[str, Any]]:
        """Aperturas aceptadas desde `since_ms` (para los limites del dia)."""
        with self._conn() as c:
            rows = c.execute("SELECT ts_ms, target, params FROM panel_actions WHERE section = ? AND action = 'abrir' "
                             "AND status = 'ok' AND ts_ms >= ? ORDER BY id", (SECTION, since_ms)).fetchall()
        return [{"ts_ms": r[0], "target": r[1], **json.loads(r[2] or "{}")} for r in rows]

    def limits(self) -> dict[str, Any]:
        """Limites vigentes (los por defecto si nunca se editaron) + cuando y por que cambiaron."""
        with self._conn() as c:
            row = c.execute("SELECT id, ts_ms, limits, note FROM risk_limits ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return {"limits": dict(DEFAULT_LIMITS), "version": 0, "since_ms": None, "note": "valores por defecto"}
        return {"limits": {**DEFAULT_LIMITS, **json.loads(row[2])}, "version": row[0], "since_ms": row[1],
                "note": row[3]}

    def limits_history(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT id, ts_ms, limits, note FROM risk_limits ORDER BY id DESC LIMIT ?",
                             (limit,)).fetchall()
        return [{"version": r[0], "ts_ms": r[1], "limits": json.loads(r[2]), "note": r[3]} for r in rows]

    def set_limits(self, changes: dict[str, Any], note: str = "", now_ms: int | None = None) -> dict[str, Any]:
        """Valida y guarda una version nueva. ManualError(400) si algun valor no tiene sentido."""
        cur = self.limits()["limits"]
        new = dict(cur)
        errors = []
        for k, v in changes.items():
            if k not in LIMIT_BOUNDS:
                errors.append(f"{k}: no es un limite editable")
                continue
            typ, lo, hi = LIMIT_BOUNDS[k]
            try:
                if typ is bool:
                    if not isinstance(v, bool):
                        raise ValueError
                    val: Any = v
                elif typ is int:
                    if isinstance(v, bool) or float(v) != int(float(v)):
                        raise ValueError
                    val = int(float(v))
                else:
                    if isinstance(v, bool):
                        raise ValueError
                    val = float(v)
            except (TypeError, ValueError):
                errors.append(f"{LIMIT_LABELS[k]}: valor invalido ({v!r})")
                continue
            if typ is not bool and not (lo <= val <= hi):
                errors.append(f"{LIMIT_LABELS[k]}: tiene que estar entre {lo:g} y {hi:g}")
                continue
            new[k] = val
        if not errors and new["min_stake_usd"] > new["max_stake_usd"]:
            errors.append("el monto minimo no puede ser mayor que el maximo")
        if not errors and new["max_loss_trade_usd"] > new["max_loss_day_usd"]:
            errors.append("la perdida maxima por operacion no puede superar la del dia")
        changed = {k: [cur.get(k), new[k]] for k in new if new[k] != cur.get(k)}
        if errors:
            self.record("editar limites", "rechazada", params=changes, detail="; ".join(errors), now_ms=now_ms)
            raise ManualError(400, "; ".join(errors))
        if not changed:
            raise ManualError(400, "no cambio ningun limite")
        now_ms = now_ms or int(time.time() * 1000)
        with self._conn() as c:
            vid = c.execute("INSERT INTO risk_limits (ts_ms, limits, note) VALUES (?,?,?)",
                            (now_ms, _dumps(new), (note or "").strip()[:300] or None)).lastrowid
        self.record("editar limites", "ok", target=f"version {vid}", params={"cambios": changed, "nota": note},
                    now_ms=now_ms)
        return {"version": vid, "limits": new, "changed": changed}


# ---- revision de riesgo (pura) -----------------------------------------------------------------------------


@dataclass(frozen=True)
class BotSpec:
    key: str                     # "manual" | "demo"
    label: str
    api_url: str | None
    secrets_path: Path | None
    can_short: bool
    shared: bool                 # True = la cuenta la comparte una estrategia (demo de Bybit)

    def max_leverage(self, limits: dict[str, Any]) -> int:
        return int(limits["max_leverage_demo" if self.shared else "max_leverage_manual"])


def max_loss_usd(stake: float, leverage: float, stop_pct: float | None) -> float | None:
    """Perdida aproximada si toca el stop: nocional x (distancia al stop + comisiones de ida y vuelta)."""
    if not stop_pct:
        return None
    return stake * leverage * (stop_pct / 100 + FEE_ROUNDTRIP)


def suggest_stake(limits: dict[str, Any], leverage: float, stop_pct: float | None) -> float | None:
    """Monto de margen para que la perdida al stop sea la maxima por operacion (trader-budget)."""
    if not stop_pct or stop_pct <= 0:
        return None
    s = limits["max_loss_trade_usd"] / (max(leverage, 1) * (stop_pct / 100 + FEE_ROUNDTRIP))
    return float(max(min(s, limits["max_stake_usd"]), 0.0))


def check_open(req: dict[str, Any], bot: BotSpec, limits: dict[str, Any], *, today_opens: list[dict[str, Any]],
               open_trades: list[dict[str, Any]], whitelist: list[str] | None) -> dict[str, Any]:
    """PASS / BLOCK de una apertura con los motivos. req: symbol, side, stake, leverage, stop_pct, take_pct.

    open_trades: trades abiertos del bot (de su API), con pair y enter_tag. today_opens: aperturas aceptadas hoy
    (todas las de operaciones manuales, de los dos destinos)."""
    blocks: list[str] = []
    warnings: list[str] = []
    stake, lev = float(req["stake"]), int(req.get("leverage") or 1)
    stop, take = req.get("stop_pct") or None, req.get("take_pct") or None
    pair = to_pair(req["symbol"])
    if whitelist is not None and pair not in whitelist:
        blocks.append(f"{req['symbol']} no esta en la lista de pares del bot")
    if req["side"] == "short" and not bot.can_short:
        blocks.append(f"{bot.label}: solo largo (la estrategia de esa cuenta no opera en corto)")
    if lev > bot.max_leverage(limits):
        blocks.append(f"apalancamiento {lev}x: el maximo para {bot.label} es {bot.max_leverage(limits)}x")
    if stake < limits["min_stake_usd"] or stake > limits["max_stake_usd"]:
        blocks.append(f"monto US${stake:,.2f}: tiene que estar entre US${limits['min_stake_usd']:,.2f} y "
                      f"US${limits['max_stake_usd']:,.2f}")
    if stop is not None and not (0.05 <= stop <= 50):
        blocks.append("el stop tiene que estar entre 0,05 % y 50 % del precio de entrada")
    if take is not None and not (0.05 <= take <= 500):
        blocks.append("la toma de ganancia tiene que estar entre 0,05 % y 500 %")
    if limits["require_stop"] and not stop:
        blocks.append("stop obligatorio: poné un stop (se puede desactivar en los limites)")
    loss = max_loss_usd(stake, lev, stop)
    if loss is not None and loss > limits["max_loss_trade_usd"]:
        sug = suggest_stake(limits, lev, stop)
        blocks.append(f"perdida al stop ~US${loss:,.2f}: supera la maxima por operacion "
                      f"(US${limits['max_loss_trade_usd']:,.2f})" + (f"; con este stop, monto maximo ~US${sug:,.2f}"
                                                                      if sug else ""))
    rr = (take / stop) if (stop and take) else None
    if stop and take and rr < limits["min_reward_risk"]:
        blocks.append(f"ganancia/riesgo {rr:.2f}: menor que la minima ({limits['min_reward_risk']:g})")
    if stop and not take:
        warnings.append("sin toma de ganancia: solo sale por el stop o a mano")
    used_loss = sum(float(o.get("max_loss_usd") or 0) for o in today_opens)
    if len(today_opens) >= limits["max_trades_day"]:
        blocks.append(f"ya hay {len(today_opens)} operaciones hoy (maximo {limits['max_trades_day']})")
    if loss is not None and used_loss + loss > limits["max_loss_day_usd"]:
        blocks.append(f"perdida del dia al stop: US${used_loss:,.2f} usados + US${loss:,.2f} = "
                      f"US${used_loss + loss:,.2f}, supera el limite diario (US${limits['max_loss_day_usd']:,.2f})")
    busy = next((t for t in open_trades if t.get("pair") == pair), None)
    if busy is not None:
        if is_manual_tag(busy.get("enter_tag")):
            blocks.append(f"ya hay una operacion manual abierta en {req['symbol']} en {bot.label} (Freqtrade admite "
                          "una por par): cerrala primero")
        else:
            blocks.append(f"la estrategia tiene una posicion abierta en {req['symbol']} en {bot.label}: no se mezcla")
    elif bot.shared:
        warnings.append(f"mientras esta operacion este abierta, la estrategia no puede entrar en {req['symbol']} "
                        "en la demo")
    if lev > 1 and stop:
        warnings.append("con apalancamiento, un salto de precio puede cerrar peor que el stop (no es una orden en el "
                        "exchange: el bot lo revisa cada 15 s)")
    return {
        "ok": not blocks, "blocks": blocks, "warnings": warnings, "pair": pair,
        "notional_usd": stake * lev, "max_loss_usd": loss, "reward_risk": rr,
        "suggested_stake": suggest_stake(limits, lev, stop),
        "day": {"trades": len(today_opens), "max_trades": limits["max_trades_day"], "loss_used_usd": used_loss,
                "max_loss_usd": limits["max_loss_day_usd"]},
    }


def utc_day_start(now_ms: int) -> int:
    return now_ms - now_ms % DAY_MS


# ---- acciones contra Freqtrade -----------------------------------------------------------------------------


def client_for(bot: BotSpec, *, call: Any = None):
    """FtClient del bot con las credenciales de su secrets.json. ManualError(503) si no esta configurado."""
    from .freqtrade_db import read_credentials
    from .ft_bridge import FtClient

    if not bot.api_url or not bot.secrets_path:
        raise ManualError(503, f"{bot.label}: sin API configurada")
    try:
        user, pw = read_credentials(bot.secrets_path)
    except FileNotFoundError:
        raise ManualError(503, f"{bot.label}: no existe {Path(bot.secrets_path).name}") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise ManualError(503, f"{bot.label}: {Path(bot.secrets_path).name} ilegible") from None
    return FtClient(bot.api_url, user, pw, call=call, timeout=20.0)


def _api_down(exc: Exception) -> ManualError:
    return ManualError(503, f"la API del bot no respondio: {exc}")


def open_trade(log: ActionLog, bot: BotSpec, client: Any, req: dict[str, Any], *, now_ms: int | None = None
               ) -> dict[str, Any]:
    """Revisa el riesgo y, si pasa, manda forceenter con el tag manual. Toda salida queda en el registro."""
    from .ft_bridge import ApiDown, _msg

    now_ms = now_ms or int(time.time() * 1000)
    lim = log.limits()
    params = {"bot": bot.key, **{k: req.get(k) for k in ("symbol", "side", "stake", "leverage", "stop_pct",
                                                         "take_pct", "note")}, "limits_version": lim["version"]}
    try:
        open_trades = client.open_trades()
        whitelist = client.whitelist()
    except ApiDown as exc:
        log.record("abrir", "error", target=f"{bot.key} {req['symbol']}", params=params, detail=str(exc),
                   now_ms=now_ms)
        raise _api_down(exc) from None
    chk = check_open(req, bot, lim["limits"], today_opens=log.opens_since(utc_day_start(now_ms)),
                     open_trades=open_trades, whitelist=whitelist)
    params["max_loss_usd"] = chk["max_loss_usd"]
    if not chk["ok"]:
        log.record("abrir", "rechazada", target=f"{bot.key} {req['symbol']}", params=params,
                   detail="; ".join(chk["blocks"]), now_ms=now_ms)
        return {"status": "rechazada", "check": chk}
    tag = encode_manual_tag(uuid.uuid4().hex[:8], int(req.get("leverage") or 1), req.get("stop_pct"),
                            req.get("take_pct"))
    params["tag"] = tag
    try:
        status, data = client.forceenter(chk["pair"], req["side"], float(req["stake"]), tag,
                                         leverage=int(req.get("leverage") or 1))
    except ApiDown as exc:
        log.record("abrir", "error", target=f"{bot.key} {req['symbol']}", params=params, detail=str(exc),
                   now_ms=now_ms)
        raise _api_down(exc) from None
    if status != 200 or not isinstance(data, dict) or "trade_id" not in data:
        detail = f"Freqtrade rechazo la orden: HTTP {status} {_msg(data)}"
        log.record("abrir", "error", target=f"{bot.key} {req['symbol']}", params=params, detail=detail, now_ms=now_ms)
        raise ManualError(502, detail)
    result = {"trade_id": data.get("trade_id"), "open_rate": data.get("open_rate"), "amount": data.get("amount")}
    log.record("abrir", "ok", target=f"{bot.key} {req['symbol']}", params=params, result=result, now_ms=now_ms)
    return {"status": "ok", "check": chk, "trade": result, "tag": tag}


def close_trade(log: ActionLog, bot: BotSpec, client: Any, trade_id: int, note: str = "", *,
                now_ms: int | None = None) -> dict[str, Any]:
    """Cierre a mercado de una operacion MANUAL abierta. Nunca cierra trades de una estrategia."""
    from .ft_bridge import ApiDown, _msg

    params = {"bot": bot.key, "trade_id": trade_id, "note": note}
    try:
        trades = client.open_trades()
    except ApiDown as exc:
        log.record("cerrar", "error", target=f"{bot.key} #{trade_id}", params=params, detail=str(exc), now_ms=now_ms)
        raise _api_down(exc) from None
    t = next((t for t in trades if t.get("trade_id") == trade_id), None)
    if t is None:
        log.record("cerrar", "rechazada", target=f"{bot.key} #{trade_id}", params=params,
                   detail="no hay una operacion abierta con ese id", now_ms=now_ms)
        raise ManualError(404, f"{bot.label}: no hay una operacion abierta #{trade_id}")
    target = f"{bot.key} {to_symbol(t.get('pair'))} #{trade_id}"
    if not is_manual_tag(t.get("enter_tag")):
        log.record("cerrar", "rechazada", target=target, params=params,
                   detail="es de la estrategia: desde aca solo se cierran operaciones manuales", now_ms=now_ms)
        raise ManualError(400, "esa operacion es de la estrategia: desde el panel solo se cierran las manuales")
    try:
        status, data = client.forceexit(trade_id)
    except ApiDown as exc:
        log.record("cerrar", "error", target=target, params=params, detail=str(exc), now_ms=now_ms)
        raise _api_down(exc) from None
    if status != 200:
        detail = f"Freqtrade no cerro: HTTP {status} {_msg(data)}"
        log.record("cerrar", "error", target=target, params=params, detail=detail, now_ms=now_ms)
        raise ManualError(502, detail)
    result = {"rate": t.get("current_rate"), "profit_abs": t.get("profit_abs"), "profit_ratio": t.get("profit_ratio")}
    log.record("cerrar", "ok", target=target, params=params, result=result, now_ms=now_ms)
    return {"status": "ok", "trade_id": trade_id, "at_close": result}


# ---- estado para el panel ----------------------------------------------------------------------------------


def _ms(v: Any) -> int | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return int(v if v > 1e11 else v * 1000)


def _trade_view(t: dict[str, Any]) -> dict[str, Any]:
    dec = decode_manual_tag(t.get("enter_tag")) or {}
    is_open = bool(t.get("is_open"))
    return {
        "trade_id": t.get("trade_id"), "symbol": to_symbol(t.get("pair")), "pair": t.get("pair"),
        "direction": "short" if t.get("is_short") else "long", "is_open": is_open,
        "manual": is_manual_tag(t.get("enter_tag")), "tag": t.get("enter_tag"),
        "leverage": t.get("leverage"), "stake": t.get("stake_amount"),
        "stop_pct": dec.get("stop", 0) * 100 or None, "take_pct": dec.get("take", 0) * 100 or None,
        "open_ms": _ms(t.get("open_timestamp")), "open_rate": t.get("open_rate"),
        "current_rate": t.get("current_rate"), "close_ms": _ms(t.get("close_timestamp")),
        "close_rate": t.get("close_rate"), "exit_reason": t.get("exit_reason"),
        "pnl": t.get("profit_abs") if is_open else (t.get("close_profit_abs") if t.get("close_profit_abs") is not None
                                                    else t.get("profit_abs")),
        "pnl_ratio": t.get("profit_ratio") if is_open else (t.get("close_profit") if t.get("close_profit") is not None
                                                            else t.get("profit_ratio")),
    }


def bot_state(bot: BotSpec, client: Any) -> dict[str, Any]:
    """Abiertas (manuales y, en la demo, de la estrategia), ultimas manuales cerradas y saldo. Nunca lanza: si la API
    no responde devuelve api_ok=False con el motivo."""
    from .ft_bridge import ApiDown

    out: dict[str, Any] = {"key": bot.key, "label": bot.label, "can_short": bot.can_short, "shared": bot.shared,
                           "api_ok": False, "error": None, "open": [], "strategy_pairs": [], "closed": [],
                           "balance": None, "whitelist": []}
    if client is None:
        out["error"] = "sin API configurada"
        return out
    try:
        status = client.open_trades()
        out["whitelist"] = [to_symbol(p) for p in client.whitelist()]
        st, data = client.trades(500)
        bal = client.get_ok("balance")
    except ApiDown as exc:
        out["error"] = str(exc)
        return out
    out["api_ok"] = True
    for t in status:
        if is_manual_tag(t.get("enter_tag")):
            out["open"].append(_trade_view(t))
        else:
            out["strategy_pairs"].append(to_symbol(t.get("pair")))
    hist = (data or {}).get("trades") if st == 200 and isinstance(data, dict) else []
    closed = [_trade_view(t) for t in hist or [] if not t.get("is_open") and is_manual_tag(t.get("enter_tag"))]
    closed.sort(key=lambda t: t["close_ms"] or 0, reverse=True)
    out["closed"] = closed[:50]
    pnl = [c["pnl"] for c in closed if c["pnl"] is not None]
    out["stats"] = {"closed": len(closed), "wins": sum(1 for p in pnl if p > 0), "pnl": sum(pnl) if pnl else 0.0}
    if isinstance(bal, dict):
        out["balance"] = {k: bal.get(k) for k in ("total", "total_bot", "starting_capital", "stake") if k in bal}
    return out


@dataclass
class ManualSources:
    """Lo que el panel necesita para las operaciones manuales (ingestion/run.py lo arma)."""
    log_path: Path
    bots: dict[str, BotSpec]
    call: Any = None  # inyectable en tests: (method, url, headers, body, timeout) -> (status, bytes)
