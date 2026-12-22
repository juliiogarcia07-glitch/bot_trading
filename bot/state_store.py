"""Persistencia atómica, bloqueos transaccionales, libro mayor CSV e interruptor ./KILL.

Regla AGENTS.md: Nunca escribir state.json directamente sin archivo temporal
<archivo>.<PID>.tmp + flush + os.fsync + os.replace bajo FileLock.
"""

from __future__ import annotations

import csv
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from filelock import FileLock

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
BOT_DIR = ROOT_DIR / "bot"

STATE_PATH = ROOT_DIR / "state.json"
LIMITS_PATH = ROOT_DIR / "limits.json"
MODELS_PATH = ROOT_DIR / "models.json"
KILL_PATH = ROOT_DIR / "KILL"
INCIDENTS_PATH = ROOT_DIR / "incidents.md"
CALENDAR_PATH = ROOT_DIR / "calendar.md"
LEARNING_PATH = ROOT_DIR / "learning.md"
TRADES_CSV_PATH = BOT_DIR / "trades.csv"

NEWS_CACHE_PATH = DATA_DIR / "news_cache.json"
SCANNER_STATUS_PATH = DATA_DIR / "scanner_status.json"
HEARTBEAT_STATUS_PATH = DATA_DIR / "heartbeat_status.json"
PORTFOLIO_HISTORY_PATH = DATA_DIR / "portfolio_history.json"

TRADES_CSV_COLUMNS = [
    "trade_id",
    "timestamp_utc",
    "mode",
    "symbol",
    "strategy_id",
    "status",
    "side",
    "qty",
    "entry_price",
    "exit_price",
    "stop_loss",
    "trailing_stop",
    "notional_eur",
    "risk_eur",
    "fees_slippage_eur",
    "pnl_eur",
    "r_multiple",
    "analyst_regime",
    "analyst_confidence",
    "skeptic_verdict",
    "reason_and_version",
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(dt: datetime | None = None) -> str:
    target = dt or utc_now()
    return target.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lock_path_for(path: Path) -> Path:
    return path.parent / f"{path.name}.lock"


def atomic_write_text(path: Path, content: str, timeout: float = 10.0) -> None:
    """Escribe texto de forma atómica con FileLock, PID.tmp, flush, fsync y os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(_lock_path_for(path)), timeout=timeout)
    with lock:
        tmp_path = path.parent / f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def atomic_write_json(path: Path, payload: Any, timeout: float = 10.0) -> None:
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, serialized, timeout=timeout)


def read_json(path: Path, default: Any = None, timeout: float = 10.0) -> Any:
    path = Path(path)
    if not path.exists():
        return default
    lock = FileLock(str(_lock_path_for(path)), timeout=timeout)
    with lock:
        if not path.exists():
            return default
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)


@contextmanager
def state_transaction_lock(
    state_path: Path = STATE_PATH, timeout: float = 15.0
) -> Iterator[None]:
    """Bloqueo transaccional compartido entre heartbeat.py y scanner.py (state.tx.lock)."""
    state_path = Path(state_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tx_lock = FileLock(str(state_path.parent / "state.tx.lock"), timeout=timeout)
    with tx_lock:
        yield


def load_limits(path: Path = LIMITS_PATH) -> dict[str, Any]:
    data = read_json(path)
    if not isinstance(data, dict):
        raise FileNotFoundError(f"No se pudo leer limits.json en {path}")
    return data


def load_models(path: Path = MODELS_PATH) -> dict[str, Any]:
    data = read_json(path)
    if not isinstance(data, dict):
        raise FileNotFoundError(f"No se pudo leer models.json en {path}")
    return data


def default_state(
    balance: float | None = None,
    mode: str | None = None,
    limits_path: Path = LIMITS_PATH,
) -> dict[str, Any]:
    limits = read_json(limits_path, default={}) or {}
    effective_mode = (mode or limits.get("mode") or "PAPER").upper()
    if balance is None:
        balance = float(limits.get("paper_initial_balance_eur", 500.0))
    now = utc_now()
    return {
        "mode": effective_mode,
        "balance": round(float(balance), 2),
        "initial_equity": round(float(balance), 2),
        "peak_equity": round(float(balance), 2),
        "daily_start_equity": round(float(balance), 2),
        "daily_start_date_utc": now.strftime("%Y-%m-%d"),
        "daily_loss_blocked": False,
        "champion_strategy": limits.get(
            "champion_strategy", "strat_07_daily_donchian_20_10"
        ),
        "live_initialized": False,
        "last_updated_utc": utc_iso(now),
        "transfers": [],
        "open_positions": [],
    }


def load_state(
    path: Path = STATE_PATH,
    limits_path: Path = LIMITS_PATH,
    create_if_missing: bool = True,
) -> dict[str, Any]:
    data = read_json(path, default=None)
    if isinstance(data, dict):
        return data
    state = default_state(limits_path=limits_path)
    if create_if_missing:
        save_state(state, path=path)
    return state


def save_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    state["last_updated_utc"] = utc_iso()
    atomic_write_json(path, state)


def is_kill_switch_active(kill_path: Path = KILL_PATH) -> bool:
    return Path(kill_path).exists()


def trigger_kill_switch(
    reason: str,
    kill_path: Path = KILL_PATH,
    incidents_path: Path = INCIDENTS_PATH,
) -> None:
    """Crea el interruptor físico ./KILL y registra el evento crítico."""
    payload = f"KILL ACTIVATED AT {utc_iso()}\nREASON: {reason}\n"
    atomic_write_text(kill_path, payload)
    log_incident("CRITICAL", "kill_switch", f"./KILL activado: {reason}", incidents_path)


def clear_kill_switch(
    kill_path: Path = KILL_PATH,
    incidents_path: Path = INCIDENTS_PATH,
) -> bool:
    kp = Path(kill_path)
    if kp.exists():
        kp.unlink()
        log_incident("INFO", "kill_switch", "./KILL retirado por el operador.", incidents_path)
        return True
    return False


def log_incident(
    level: str,
    module: str,
    message: str,
    incidents_path: Path = INCIDENTS_PATH,
) -> None:
    """Añade una entrada cronológica segura a incidents.md."""
    incidents_path = Path(incidents_path)
    incidents_path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(_lock_path_for(incidents_path)), timeout=10.0)
    line = f"- `{utc_iso()}` **{level.upper()}** `{module}`: {message}\n"
    with lock:
        if not incidents_path.exists():
            incidents_path.write_text("# Bitácora de Incidentes (`incidents.md`)\n\n", encoding="utf-8")
        with open(incidents_path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())


def ensure_trades_csv(csv_path: Path = TRADES_CSV_PATH) -> None:
    csv_path = Path(csv_path)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if not csv_path.exists():
        lock = FileLock(str(_lock_path_for(csv_path)), timeout=10.0)
        with lock:
            if not csv_path.exists():
                with open(csv_path, "w", encoding="utf-8", newline="") as handle:
                    writer = csv.DictWriter(handle, fieldnames=TRADES_CSV_COLUMNS)
                    writer.writeheader()


def append_trade_csv(row: dict[str, Any], csv_path: Path = TRADES_CSV_PATH) -> None:
    """Añade una fila con exactamente las 21 columnas oficiales a bot/trades.csv."""
    csv_path = Path(csv_path)
    ensure_trades_csv(csv_path)
    lock = FileLock(str(_lock_path_for(csv_path)), timeout=10.0)
    sanitized = {col: row.get(col, "") for col in TRADES_CSV_COLUMNS}
    if not sanitized["timestamp_utc"]:
        sanitized["timestamp_utc"] = utc_iso()
    with lock:
        with open(csv_path, "a", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=TRADES_CSV_COLUMNS)
            writer.writerow(sanitized)
            handle.flush()
            os.fsync(handle.fileno())


def record_portfolio_point(
    total_equity: float,
    free_cash: float,
    unrealized_pnl: float,
    drawdown_pct: float,
    history_path: Path = PORTFOLIO_HISTORY_PATH,
    max_points: int = 240,
    min_interval_seconds: int = 120,
) -> None:
    """Guarda hasta 240 puntos de evolución de patrimonio (cada ~2 min)."""
    history = read_json(history_path, default=[])
    if not isinstance(history, list):
        history = []
    now = utc_now()
    if history:
        try:
            last_ts = datetime.fromisoformat(
                str(history[-1]["timestamp_utc"]).replace("Z", "+00:00")
            )
            if (now - last_ts).total_seconds() < min_interval_seconds:
                return
        except (KeyError, ValueError):
            pass
    history.append(
        {
            "timestamp_utc": utc_iso(now),
            "equity_eur": round(float(total_equity), 2),
            "free_cash_eur": round(float(free_cash), 2),
            "unrealized_pnl_eur": round(float(unrealized_pnl), 2),
            "drawdown_pct": round(float(drawdown_pct), 4),
        }
    )
    if len(history) > max_points:
        history = history[-max_points:]
    atomic_write_json(history_path, history)
