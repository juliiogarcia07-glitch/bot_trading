"""Tests de ingesta RSS: fuente macro CNBC_Economy, caché seen_titles (0 llamadas) y TTL 36h."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from bot.ai_router import GatekeeperOutput
from bot.news_ingest import MAX_SEEN_TITLES, RSS_FEEDS, run_news_ingest
from bot.state_store import read_json


def test_cnbc_economy_source_is_registered() -> None:
    assert "CNBC_Economy" in RSS_FEEDS
    assert set(RSS_FEEDS.keys()) == {
        "CoinTelegraph",
        "Decrypt",
        "BitcoinMagazine",
        "CNBC_Economy",
    }


def test_seen_titles_skips_irrelevant_with_zero_gemini_calls(tmp_path: Path) -> None:
    cache_path = tmp_path / "news_cache.json"
    inc_path = tmp_path / "incidents.md"
    calls: list[str] = []

    def fake_fetcher(source: str, url: str):
        if source == "CNBC_Economy":
            return [
                {"source": source, "title": "Fed signals surprise emergency hike", "link": "", "published": ""},
                {"source": source, "title": "Opinion: markets might move sideways", "link": "", "published": ""},
            ]
        return []

    def fake_classifier(title: str, source: str) -> GatekeeperOutput:
        calls.append(title)
        if "emergency hike" in title:
            return GatekeeperOutput(classification="RIESGO_ALTO", reason="Giro abrupto de tipos")
        return GatekeeperOutput(classification="IRRELEVANTE", reason="Ruido de opinión")

    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    s1 = run_news_ingest(
        cache_path=cache_path,
        incidents_path=inc_path,
        fetcher=fake_fetcher,
        classifier=fake_classifier,
        now_utc=t0,
    )
    assert s1["evaluated"] == 2
    assert s1["new_relevant"] == 1
    assert len(calls) == 2

    # Segunda ejecución con los mismos titulares (incluido el IRRELEVANTE): 0 llamadas a Gemini
    s2 = run_news_ingest(
        cache_path=cache_path,
        incidents_path=inc_path,
        fetcher=fake_fetcher,
        classifier=fake_classifier,
        now_utc=t0 + timedelta(hours=1),
    )
    assert s2["evaluated"] == 0
    assert s2["skipped_seen"] == 2
    assert len(calls) == 2

    cache = read_json(cache_path)
    assert len(cache["items"]) == 1
    assert "Opinion: markets might move sideways" in cache["seen_titles"]


def test_seen_titles_circular_cap_and_36h_ttl(tmp_path: Path) -> None:
    cache_path = tmp_path / "news_cache.json"
    inc_path = tmp_path / "incidents.md"
    t0 = datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)

    # Sembrar 160 titulares en ciclos para comprobar el tope circular de 150
    for batch in range(20):
        def make_fetcher(b=batch):
            return lambda s, u: (
                [{"source": s, "title": f"Headline {b}-{i}", "link": "", "published": ""} for i in range(8)]
                if s == "CoinTelegraph"
                else []
            )

        run_news_ingest(
            cache_path=cache_path,
            incidents_path=inc_path,
            fetcher=make_fetcher(),
            classifier=lambda h, s: GatekeeperOutput(classification="ALCISTA", reason="test"),
            now_utc=t0,
        )

    cache_after_fill = read_json(cache_path)
    assert len(cache_after_fill["seen_titles"]) == MAX_SEEN_TITLES
    assert len(cache_after_fill["items"]) == 40

    # 37 horas después todos los items antiguos deben caducar por TTL 36h
    run_news_ingest(
        cache_path=cache_path,
        incidents_path=inc_path,
        fetcher=lambda s, u: [],
        classifier=lambda h, s: GatekeeperOutput(classification="IRRELEVANTE", reason=""),
        now_utc=t0 + timedelta(hours=37),
    )
    cache_pruned = read_json(cache_path)
    assert len(cache_pruned["items"]) == 0
