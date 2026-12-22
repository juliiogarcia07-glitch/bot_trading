"""Panel web FastAPI ultraligero (~5-7 MB RAM) para 127.0.0.1:8080 (túnel SSH).

Regla AGENTS.md inquebrantable:
- NUNCA importar pandas ni arcticdb en este módulo.
- Servir exclusivamente en 127.0.0.1:8080 (nunca exponer a Internet).
"""

from __future__ import annotations

import csv
import html
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from bot.state_store import (
    CALENDAR_PATH,
    HEARTBEAT_STATUS_PATH,
    INCIDENTS_PATH,
    KILL_PATH,
    LEARNING_PATH,
    NEWS_CACHE_PATH,
    PORTFOLIO_HISTORY_PATH,
    SCANNER_STATUS_PATH,
    STATE_PATH,
    TRADES_CSV_PATH,
    is_kill_switch_active,
    load_state,
    read_json,
)

app = FastAPI(title="Quant Desk Spot 1x — Panel de Control", docs_url=None, redoc_url=None)


def _read_recent_trades(csv_path: Path = TRADES_CSV_PATH, limit: int = 30) -> list[dict[str, str]]:
    if not csv_path.exists():
        return []
    rows: list[dict[str, str]] = []
    with open(csv_path, "r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            rows.append(dict(row))
    return list(reversed(rows[-limit:]))


def _read_text_tail(path: Path, max_lines: int = 25) -> str:
    if not path.exists():
        return ""
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(lines[-max_lines:])


def _build_status_payload() -> dict[str, Any]:
    state = load_state(path=STATE_PATH, create_if_missing=True)
    heartbeat = read_json(HEARTBEAT_STATUS_PATH, default={}) or {}
    scanner = read_json(SCANNER_STATUS_PATH, default={}) or {}
    news = read_json(NEWS_CACHE_PATH, default={"items": []}) or {"items": []}
    history = read_json(PORTFOLIO_HISTORY_PATH, default=[]) or []
    return {
        "kill_active": is_kill_switch_active(KILL_PATH),
        "state": state,
        "heartbeat": heartbeat,
        "scanner": scanner,
        "news": news.get("items", [])[-15:],
        "portfolio_history": history[-240:],
        "recent_trades": _read_recent_trades(TRADES_CSV_PATH, limit=30),
        "calendar_md": _read_text_tail(CALENDAR_PATH, max_lines=30),
        "learning_md": _read_text_tail(LEARNING_PATH, max_lines=30),
        "incidents_md": _read_text_tail(INCIDENTS_PATH, max_lines=25),
    }


def _render_equity_svg(history: list[dict[str, Any]], fallback_equity: float) -> str:
    if len(history) < 2:
        pts = [fallback_equity, fallback_equity]
    else:
        pts = [float(p.get("equity_eur", fallback_equity)) for p in history]
    min_v = min(pts)
    max_v = max(pts)
    span = max(max_v - min_v, 1.0)
    w, h, pad = 760, 150, 14
    coords = []
    for idx, val in enumerate(pts):
        x = pad + (idx / max(len(pts) - 1, 1)) * (w - 2 * pad)
        y = h - pad - ((val - min_v) / span) * (h - 2 * pad)
        coords.append(f"{x:.1f},{y:.1f}")
    poly = " ".join(coords)
    stroke = "#22c55e" if pts[-1] >= pts[0] else "#ef4444"
    return (
        f'<svg viewBox="0 0 {w} {h}" style="width:100%;height:150px;background:#0f172a;border-radius:8px;">'
        f'<polyline fill="none" stroke="{stroke}" stroke-width="2.5" points="{poly}" />'
        f'<text x="14" y="20" fill="#94a3b8" font-size="11">Max: {max_v:.2f} €</text>'
        f'<text x="14" y="{h - 6}" fill="#94a3b8" font-size="11">Min: {min_v:.2f} €</text>'
        f"</svg>"
    )


@app.get("/api/status", response_class=JSONResponse)
def api_status() -> dict[str, Any]:
    return _build_status_payload()


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    data = _build_status_payload()
    state = data["state"]
    hb = data["heartbeat"]
    scan = data["scanner"]
    mode = html.escape(str(state.get("mode", "PAPER")))
    kill_badge = (
        '<span class="badge red">./KILL ACTIVO</span>'
        if data["kill_active"]
        else '<span class="badge green">OPERATIVO</span>'
    )
    equity = float(hb.get("equity_mtm_eur", state.get("balance", 0.0)))
    free_cash = float(hb.get("free_cash_eur", state.get("balance", 0.0)))
    peak = float(state.get("peak_equity", equity))
    dd_pct = float(hb.get("drawdown_pct", 0.0)) * 100.0
    svg = _render_equity_svg(data["portfolio_history"], equity)

    pos_rows = ""
    for p in state.get("open_positions", []):
        pos_rows += (
            f"<tr><td>{html.escape(str(p.get('symbol')))}</td>"
            f"<td>{html.escape(str(p.get('strategy_id')))}</td>"
            f"<td>{p.get('entry_price')}</td>"
            f"<td>{p.get('stop_loss')}</td>"
            f"<td>{p.get('notional_eur')} €</td>"
            f"<td>{'Sí' if p.get('breakeven_active') else 'No'} / {'Sí' if p.get('partial_taken') else 'No'}</td>"
            f"<td>{p.get('candles_4h_held', 0)}</td></tr>"
        )
    if not pos_rows:
        pos_rows = '<tr><td colspan="7" class="muted">Sin posiciones abiertas actualmente.</td></tr>'

    nm_rows = ""
    for nm in scan.get("near_misses", []):
        nm_rows += (
            f"<tr><td>{html.escape(str(nm.get('symbol')))}</td>"
            f"<td>{html.escape(str(nm.get('strategy_id')))}</td>"
            f"<td>{html.escape(str(nm.get('reason')))}</td></tr>"
        )
    if not nm_rows:
        nm_rows = '<tr><td colspan="3" class="muted">Sin activos a punto de entrar en el último escaneo.</td></tr>'

    trade_rows = ""
    for t in data["recent_trades"][:15]:
        trade_rows += (
            f"<tr><td>{html.escape(t.get('timestamp_utc', ''))}</td>"
            f"<td>{html.escape(t.get('symbol', ''))}</td>"
            f"<td>{html.escape(t.get('strategy_id', ''))}</td>"
            f"<td>{html.escape(t.get('status', ''))}</td>"
            f"<td>{html.escape(t.get('pnl_eur', ''))}</td>"
            f"<td>{html.escape(t.get('r_multiple', ''))}</td>"
            f"<td>{html.escape(t.get('reason_and_version', '')[:90])}</td></tr>"
        )
    if not trade_rows:
        trade_rows = '<tr><td colspan="7" class="muted">Libro mayor bot/trades.csv sin registros todavía.</td></tr>'

    news_rows = ""
    for item in reversed(data["news"]):
        cls = item.get("classification", "")
        color = "red" if cls == "RIESGO_ALTO" else "green"
        news_rows += (
            f'<tr><td><span class="badge {color}">{html.escape(cls)}</span></td>'
            f"<td>{html.escape(str(item.get('source', '')))}</td>"
            f"<td>{html.escape(str(item.get('title', '')))}</td></tr>"
        )
    if not news_rows:
        news_rows = '<tr><td colspan="3" class="muted">Sin noticias relevantes (<36h) en caché.</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8" />
<meta http-equiv="refresh" content="30" />
<title>Quant Desk Spot 1x — {mode}</title>
<style>
  body {{ font-family: -apple-system, Segoe UI, Roboto, sans-serif; background:#020617; color:#e2e8f0; margin:0; padding:20px; }}
  h1, h2 {{ margin:0 0 12px 0; font-weight:600; }}
  .header {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:18px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(190px, 1fr)); gap:12px; margin-bottom:18px; }}
  .card {{ background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:14px; margin-bottom:16px; }}
  .kpi-label {{ color:#94a3b8; font-size:12px; text-transform:uppercase; }}
  .kpi-val {{ font-size:24px; font-weight:700; margin-top:4px; }}
  .badge {{ padding:4px 10px; border-radius:999px; font-size:12px; font-weight:600; }}
  .green {{ background:#14532d; color:#86efac; }}
  .red {{ background:#7f1d1d; color:#fca5a5; }}
  .blue {{ background:#1e3a8a; color:#93c5fd; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ padding:8px; border-bottom:1px solid #1e293b; text-align:left; }}
  th {{ color:#94a3b8; font-weight:600; }}
  .muted {{ color:#64748b; text-align:center; padding:14px; }}
  pre {{ background:#020617; padding:10px; border-radius:6px; overflow-x:auto; font-size:12px; color:#cbd5e1; white-space:pre-wrap; }}
</style>
</head>
<body>
  <div class="header">
    <div>
      <h1>Desk Cuantitativo Spot 1x (Bitvavo /EUR)</h1>
      <span class="badge blue">MODO: {mode}</span> {kill_badge}
    </div>
    <div style="color:#94a3b8;font-size:12px;">
      Heartbeat: {html.escape(str(hb.get('last_beat_utc', 'N/A')))} |
      Último escaneo 4h: {html.escape(str(scan.get('last_scan_utc', 'N/A')))}
    </div>
  </div>

  <div class="grid">
    <div class="card"><div class="kpi-label">Patrimonio MTM</div><div class="kpi-val">{equity:.2f} €</div></div>
    <div class="card"><div class="kpi-label">Efectivo Libre</div><div class="kpi-val">{free_cash:.2f} €</div></div>
    <div class="card"><div class="kpi-label">Peak Equity</div><div class="kpi-val">{peak:.2f} €</div></div>
    <div class="card"><div class="kpi-label">Drawdown</div><div class="kpi-val">{dd_pct:.2f}%</div></div>
    <div class="card"><div class="kpi-label">Posiciones Abiertas</div><div class="kpi-val">{len(state.get('open_positions', []))} / 3</div></div>
  </div>

  <div class="card">
    <h2>Evolución de Patrimonio (últimos 240 puntos)</h2>
    {svg}
  </div>

  <div class="card">
    <h2>Posiciones Abiertas</h2>
    <table>
      <thead><tr><th>Par</th><th>Estrategia</th><th>Entrada</th><th>Stop Loss</th><th>Nocional</th><th>BE / Parcial</th><th>Velas 4h</th></tr></thead>
      <tbody>{pos_rows}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>A Punto de Entrar (Near-Misses)</h2>
    <table>
      <thead><tr><th>Par</th><th>Estrategia</th><th>Motivo</th></tr></thead>
      <tbody>{nm_rows}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Libro Mayor Reciente (bot/trades.csv)</h2>
    <table>
      <thead><tr><th>UTC</th><th>Par</th><th>Estrategia</th><th>Estado</th><th>PnL €</th><th>R</th><th>Detalle</th></tr></thead>
      <tbody>{trade_rows}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Noticias Clasificadas (&lt;36h)</h2>
    <table>
      <thead><tr><th>Impacto</th><th>Fuente</th><th>Titular</th></tr></thead>
      <tbody>{news_rows}</tbody>
    </table>
  </div>

  <div class="grid" style="grid-template-columns:repeat(auto-fit, minmax(320px, 1fr));">
    <div class="card"><h2>Calendario Macro (calendar.md)</h2><pre>{html.escape(data['calendar_md'])}</pre></div>
    <div class="card"><h2>Memoria Viva (learning.md)</h2><pre>{html.escape(data['learning_md'])}</pre></div>
  </div>

  <div class="card">
    <h2>Bitácora de Incidentes (incidents.md)</h2>
    <pre>{html.escape(data['incidents_md'])}</pre>
  </div>
</body>
</html>"""
