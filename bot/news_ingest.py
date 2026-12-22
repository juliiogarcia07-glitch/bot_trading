"""Ingesta horaria de noticias RSS (4 fuentes) con filtro L1 y caché anti-consumo seen_titles.

Mantiene en data/news_cache.json:
- items: últimos 40 titulares relevantes (RIESGO_ALTO / ALCISTA) con TTL < 36h.
- seen_titles: cola circular con los últimos 150 titulares ya evaluados (incluidos IRRELEVANTE)
  para evitar llamadas repetidas a Gemini.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import feedparser
import requests

from bot.ai_router import GatekeeperOutput, classify_news_headline
from bot.state_store import (
    INCIDENTS_PATH,
    NEWS_CACHE_PATH,
    atomic_write_json,
    log_incident,
    read_json,
    utc_iso,
    utc_now,
)

RSS_FEEDS: dict[str, str] = {
    "CoinTelegraph": "https://cointelegraph.com/rss",
    "Decrypt": "https://decrypt.co/feed",
    "BitcoinMagazine": "https://bitcoinmagazine.com/.rss/full/",
    "CNBC_Economy": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
}

MAX_ITEMS_PER_FEED = 8
FEED_TIMEOUT_SECONDS = 10
MAX_RELEVANT_ITEMS = 40
MAX_SEEN_TITLES = 150
ITEM_TTL_HOURS = 36


def _normalize_title(title: str) -> str:
    return " ".join(title.strip().split())


def _prune_items(items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    cutoff = now - timedelta(hours=ITEM_TTL_HOURS)
    kept: list[dict[str, Any]] = []
    for item in items:
        ts_raw = item.get("ingested_utc")
        if not ts_raw:
            continue
        try:
            dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")).astimezone(
                timezone.utc
            )
        except ValueError:
            continue
        if dt >= cutoff:
            kept.append(item)
    return kept[-MAX_RELEVANT_ITEMS:]


def fetch_feed_headlines(
    source_name: str,
    url: str,
    timeout: int = FEED_TIMEOUT_SECONDS,
    max_items: int = MAX_ITEMS_PER_FEED,
) -> list[dict[str, str]]:
    """Descarga hasta `max_items` titulares recientes de un feed RSS con timeout estricto."""
    headers = {"User-Agent": "QuantDeskNewsBot/1.0 (+Spot1x-MiCA)"}
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.content)
    results: list[dict[str, str]] = []
    for entry in parsed.entries[:max_items]:
        title = _normalize_title(str(entry.get("title", "")))
        if not title:
            continue
        results.append(
            {
                "source": source_name,
                "title": title,
                "link": str(entry.get("link", "")),
                "published": str(entry.get("published", "")),
            }
        )
    return results


def run_news_ingest(
    *,
    feeds: dict[str, str] | None = None,
    cache_path: Path = NEWS_CACHE_PATH,
    incidents_path: Path = INCIDENTS_PATH,
    fetcher: Callable[[str, str], list[dict[str, str]]] | None = None,
    classifier: Callable[[str, str], GatekeeperOutput] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Ejecuta un ciclo horario completo de ingesta RSS + filtro L1 + deduplicación."""
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    active_feeds = feeds if feeds is not None else RSS_FEEDS
    fetch_fn = fetcher or (
        lambda name, url: fetch_feed_headlines(
            name, url, timeout=FEED_TIMEOUT_SECONDS, max_items=MAX_ITEMS_PER_FEED
        )
    )
    classify_fn = classifier or (lambda h, s: classify_news_headline(h, s))

    cache = read_json(cache_path, default={}) or {}
    items: list[dict[str, Any]] = _prune_items(list(cache.get("items", [])), now)
    seen_titles: list[str] = list(cache.get("seen_titles", []))[-MAX_SEEN_TITLES:]
    seen_set = set(seen_titles)

    evaluated_count = 0
    skipped_seen_count = 0
    new_relevant_count = 0

    for source_name, url in active_feeds.items():
        try:
            headlines = fetch_fn(source_name, url)
        except Exception as exc:
            log_incident(
                "WARNING",
                "news_ingest",
                f"RSS fetch failed ({source_name}): {exc}",
                incidents_path=incidents_path,
            )
            continue

        for entry in headlines[:MAX_ITEMS_PER_FEED]:
            title = _normalize_title(entry.get("title", ""))
            if not title:
                continue
            if title in seen_set:
                skipped_seen_count += 1
                continue

            verdict = classify_fn(title, source_name)
            evaluated_count += 1
            seen_titles.append(title)
            seen_set.add(title)
            if len(seen_titles) > MAX_SEEN_TITLES:
                removed = seen_titles.pop(0)
                if removed not in seen_titles:
                    seen_set.discard(removed)

            if verdict.classification in ("RIESGO_ALTO", "ALCISTA"):
                items.append(
                    {
                        "source": source_name,
                        "title": title,
                        "link": entry.get("link", ""),
                        "classification": verdict.classification,
                        "reason": verdict.reason,
                        "ingested_utc": utc_iso(now),
                    }
                )
                new_relevant_count += 1

    items = _prune_items(items, now)
    updated_cache = {
        "last_updated_utc": utc_iso(now),
        "items": items[-MAX_RELEVANT_ITEMS:],
        "seen_titles": seen_titles[-MAX_SEEN_TITLES:],
    }
    atomic_write_json(cache_path, updated_cache)
    return {
        "evaluated": evaluated_count,
        "skipped_seen": skipped_seen_count,
        "new_relevant": new_relevant_count,
        "total_cached_relevant": len(updated_cache["items"]),
        "total_seen": len(updated_cache["seen_titles"]),
    }


def main() -> None:
    stats = run_news_ingest()
    print(
        f"[news_ingest] Evaluados={stats['evaluated']} | "
        f"Saltados(cache)={stats['skipped_seen']} | "
        f"Relevantes nuevos={stats['new_relevant']} | "
        f"Activos(<36h)={stats['total_cached_relevant']}"
    )


if __name__ == "__main__":
    main()
