"""Sincronización híbrida del calendario macroeconómico HIGH_IMPACT (USD/EUR).

Consulta cada 12h los JSON públicos de FairEconomy (coste 0 EUR) y sobrescribe
calendar.md preservando siempre los eventos futuros añadidos manualmente (MANUAL)
y reteniendo cada evento hasta 60 minutos después de su inicio.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

from bot.risk_check import parse_calendar_events
from bot.state_store import (
    CALENDAR_PATH,
    INCIDENTS_PATH,
    atomic_write_text,
    log_incident,
    utc_iso,
    utc_now,
)

FAIRECONOMY_URLS = [
    "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
    "https://nfs.faireconomy.media/ff_calendar_nextweek.json",
]

MADRID_TZ = ZoneInfo("Europe/Madrid")
RETAIN_AFTER_START_MINUTES = 60


def _parse_faireconomy_event(item: dict[str, Any]) -> dict[str, Any] | None:
    impact = str(item.get("impact", "")).strip().lower()
    currency = str(item.get("country", "")).strip().upper()
    if impact != "high" or currency not in {"USD", "EUR"}:
        return None
    raw_date = str(item.get("date", "")).strip()
    title = " ".join(str(item.get("title", "")).strip().split())
    if not raw_date or not title:
        return None
    try:
        dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None
    return {
        "timestamp_utc": dt,
        "currency": currency,
        "title": title,
        "impact": "HIGH_IMPACT",
        "origin": "FAIRECONOMY",
    }


def sync_calendar(
    *,
    calendar_path: Path = CALENDAR_PATH,
    incidents_path: Path = INCIDENTS_PATH,
    now_utc: datetime | None = None,
    raw_events_override: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Actualiza calendar.md manteniendo eventos manuales futuros y eventos recientes (<60m)."""
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    retention_cutoff = now - timedelta(minutes=RETAIN_AFTER_START_MINUTES)

    # 1. Leer eventos existentes para conservar los MANUALES (y recientes en curso)
    existing = parse_calendar_events(calendar_path)
    preserved_manual = [
        ev
        for ev in existing
        if ev.get("origin") == "MANUAL" and ev["timestamp_utc"] >= retention_cutoff
    ]

    # 2. Descargar FairEconomy (esta semana y la siguiente)
    fetched: list[dict[str, Any]] = []
    if raw_events_override is not None:
        for item in raw_events_override:
            parsed = _parse_faireconomy_event(item)
            if parsed and parsed["timestamp_utc"] >= retention_cutoff:
                fetched.append(parsed)
    else:
        headers = {"User-Agent": "QuantDeskCalendarSync/1.0"}
        for url in FAIRECONOMY_URLS:
            try:
                resp = requests.get(url, headers=headers, timeout=10)
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, list):
                    for item in data:
                        parsed = _parse_faireconomy_event(item)
                        if parsed and parsed["timestamp_utc"] >= retention_cutoff:
                            fetched.append(parsed)
            except Exception as exc:
                log_incident(
                    "WARNING",
                    "calendar_sync",
                    f"Fallo descargando {url}: {exc}",
                    incidents_path=incidents_path,
                )

    # Si no se pudo descargar nada de red, preservar también eventos previos no caducados
    if not fetched and raw_events_override is None:
        fetched = [
            ev
            for ev in existing
            if ev.get("origin") != "MANUAL" and ev["timestamp_utc"] >= retention_cutoff
        ]

    # 3. Fusionar y deduplicar por (timestamp_utc, currency, title)
    dedup: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ev in fetched + preserved_manual:
        key = (utc_iso(ev["timestamp_utc"]), ev["currency"], ev["title"])
        # Los manuales prevalecen sobre automáticos si coinciden
        if key not in dedup or ev.get("origin") == "MANUAL":
            dedup[key] = ev

    merged = sorted(dedup.values(), key=lambda e: e["timestamp_utc"])

    lines = [
        "# Calendario Macroeconómico HIGH_IMPACT (USD / EUR)",
        "",
        f"Última sincronización UTC: `{utc_iso(now)}`. Los eventos `MANUAL` se preservan automáticamente.",
        "",
        "| Fecha UTC (ISO-8601) | Hora Madrid | Divisa | Evento | Impacto | Origen |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for ev in merged:
        dt_utc: datetime = ev["timestamp_utc"]
        dt_madrid = dt_utc.astimezone(MADRID_TZ).strftime("%Y-%m-%d %H:%M %Z")
        safe_title = ev["title"].replace("|", "/")
        lines.append(
            f"| {utc_iso(dt_utc)} | {dt_madrid} | {ev['currency']} | {safe_title} | {ev['impact']} | {ev['origin']} |"
        )

    atomic_write_text(calendar_path, "\n".join(lines) + "\n")
    return {
        "total_events": len(merged),
        "manual_preserved": len(preserved_manual),
        "auto_fetched": len(fetched),
    }


def main() -> None:
    stats = sync_calendar()
    print(
        f"[calendar_sync] Total={stats['total_events']} "
        f"(Auto={stats['auto_fetched']}, Manuales={stats['manual_preserved']})"
    )


if __name__ == "__main__":
    main()
