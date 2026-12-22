"""Batería inmutable de seguridad nuclear del desk (AGENTS.md).

Valida: ./KILL, escalera de drawdown (-5% / -10% / -15%), ventana macro
(-30/+30/+45m), spread > 0.30%, aislamiento estricto del Escéptico L2B y política fail-closed.
"""

from __future__ import annotations

import inspect
from datetime import datetime, timezone
from pathlib import Path

from bot.ai_router import build_skeptic_payload, run_analyst, run_skeptic
from bot.risk_check import check_macro_window, evaluate_risk
from bot.state_store import default_state, load_limits, trigger_kill_switch


def test_kill_switch_blocks_new_entries(tmp_path: Path) -> None:
    limits = load_limits()
    state = default_state(balance=500.0, mode="PAPER")
    kill_path = tmp_path / "KILL"
    cal_path = tmp_path / "calendar.md"
    trigger_kill_switch("Prueba de seguridad", kill_path=kill_path, incidents_path=tmp_path / "inc.md")

    dec = evaluate_risk(
        symbol="BTC/EUR",
        strategy_id="strat_07_daily_donchian_20_10",
        entry_price=50000.0,
        stop_loss=48000.0,
        spread_pct=0.001,
        state=state,
        limits=limits,
        kill_path=kill_path,
        calendar_path=cal_path,
    )
    assert not dec.approved
    assert dec.veto_code == "VETO-KILL_SWITCH"


def test_drawdown_minus_5_halves_size(tmp_path: Path) -> None:
    limits = load_limits()
    state = default_state(balance=470.0, mode="PAPER")
    state["peak_equity"] = 500.0  # -6% drawdown
    state["daily_start_equity"] = 470.0

    dec = evaluate_risk(
        symbol="ETH/EUR",
        strategy_id="strat_08_4h_volume_ignition",
        entry_price=2000.0,
        stop_loss=1800.0,  # 10% SL -> riesgo base 1% = 4.7 EUR -> nocional 47 EUR (< 30%)
        spread_pct=0.001,
        state=state,
        limits=limits,
        kill_path=tmp_path / "KILL",
        calendar_path=tmp_path / "calendar.md",
    )
    assert dec.approved
    assert dec.size_multiplier == 0.5
    assert abs(dec.risk_eur - 4.7) < 0.2


def test_drawdown_minus_10_blocks_satellites_allows_champion(tmp_path: Path) -> None:
    limits = load_limits()
    state = default_state(balance=445.0, mode="PAPER")
    state["peak_equity"] = 500.0  # -11% drawdown
    state["daily_start_equity"] = 445.0

    sat_dec = evaluate_risk(
        symbol="SOL/EUR",
        strategy_id="strat_08_4h_volume_ignition",
        entry_price=100.0,
        stop_loss=90.0,
        spread_pct=0.001,
        state=state,
        limits=limits,
        kill_path=tmp_path / "KILL",
        calendar_path=tmp_path / "calendar.md",
    )
    assert not sat_dec.approved
    assert sat_dec.veto_code == "VETO-DD_CHAMPION_ONLY"

    champ_dec = evaluate_risk(
        symbol="BTC/EUR",
        strategy_id="strat_07_daily_donchian_20_10",
        entry_price=50000.0,
        stop_loss=45000.0,
        spread_pct=0.001,
        state=state,
        limits=limits,
        kill_path=tmp_path / "KILL",
        calendar_path=tmp_path / "calendar.md",
    )
    assert champ_dec.approved
    assert champ_dec.size_multiplier == 0.5


def test_drawdown_minus_15_triggers_physical_kill_switch(tmp_path: Path) -> None:
    limits = load_limits()
    state = default_state(balance=420.0, mode="PAPER")
    state["peak_equity"] = 500.0  # -16% drawdown
    state["daily_start_equity"] = 420.0
    kill_path = tmp_path / "KILL"

    dec = evaluate_risk(
        symbol="BTC/EUR",
        strategy_id="strat_07_daily_donchian_20_10",
        entry_price=50000.0,
        stop_loss=48000.0,
        spread_pct=0.001,
        state=state,
        limits=limits,
        kill_path=kill_path,
        calendar_path=tmp_path / "calendar.md",
        incidents_path=tmp_path / "inc.md",
    )
    assert not dec.approved
    assert dec.veto_code == "VETO-DD_KILL_SWITCH"
    assert kill_path.exists()


def test_macro_window_block_and_cooldown(tmp_path: Path) -> None:
    cal_path = tmp_path / "calendar.md"
    cal_path.write_text(
        "| Fecha UTC (ISO-8601) | Hora Madrid | Divisa | Evento | Impacto | Origen |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| 2026-12-22T13:30:00Z | 2026-12-22 14:30 CET | USD | CPI YoY | HIGH_IMPACT | FAIRECONOMY |\n",
        encoding="utf-8",
    )
    limits = load_limits()

    # -15 min -> BLOCK
    st1, _, mult1 = check_macro_window(
        datetime(2026, 12, 22, 13, 15, tzinfo=timezone.utc), "BTC/EUR", cal_path, limits
    )
    assert st1 == "BLOCK" and mult1 == 0.0

    # +20 min -> BLOCK
    st2, _, mult2 = check_macro_window(
        datetime(2026, 12, 22, 13, 50, tzinfo=timezone.utc), "BTC/EUR", cal_path, limits
    )
    assert st2 == "BLOCK" and mult2 == 0.0

    # +40 min -> COOLDOWN (50%)
    st3, _, mult3 = check_macro_window(
        datetime(2026, 12, 22, 14, 10, tzinfo=timezone.utc), "BTC/EUR", cal_path, limits
    )
    assert st3 == "COOLDOWN" and mult3 == 0.5

    # +50 min -> ALLOW
    st4, _, mult4 = check_macro_window(
        datetime(2026, 12, 22, 14, 20, tzinfo=timezone.utc), "BTC/EUR", cal_path, limits
    )
    assert st4 == "ALLOW" and mult4 == 1.0


def test_spread_above_030_pct_vetoed(tmp_path: Path) -> None:
    limits = load_limits()
    state = default_state(balance=500.0, mode="PAPER")
    dec = evaluate_risk(
        symbol="ADA/EUR",
        strategy_id="strat_09_4h_giro_suelo",
        entry_price=0.50,
        stop_loss=0.47,
        spread_pct=0.0035,
        state=state,
        limits=limits,
        kill_path=tmp_path / "KILL",
        calendar_path=tmp_path / "calendar.md",
    )
    assert not dec.approved
    assert dec.veto_code == "VETO-SPREAD"


def test_skeptic_strict_isolation_signature_and_payload() -> None:
    sig = inspect.signature(run_skeptic)
    param_names = list(sig.parameters.keys())
    assert "metrics_json" in param_names
    assert "analyst_output_json" in param_names
    for forbidden in ("news", "news_items", "calendar", "learning", "learning_text"):
        assert forbidden not in param_names

    payload = build_skeptic_payload({"vol_ratio_4h": 3.2}, {"direction": "long", "confidence": 0.85})
    assert "vol_ratio_4h" in payload
    assert "direction" in payload
    assert "CoinTelegraph" not in payload
    assert "learning" not in payload


def test_ai_router_fail_closed_on_error() -> None:
    class BrokenModels:
        def generate_content(self, **kwargs):
            raise RuntimeError("503 UNAVAILABLE")

    class BrokenClient:
        models = BrokenModels()

    analyst = run_analyst(
        metrics_json={"symbol": "BTC/EUR"},
        news_items=[],
        calendar_excerpt="",
        learning_text="",
        client=BrokenClient(),
    )
    assert analyst.direction == "neutral"
    assert analyst.confidence == 0.0

    skeptic = run_skeptic(
        metrics_json={"symbol": "BTC/EUR"},
        analyst_output_json=analyst.model_dump(),
        client=BrokenClient(),
    )
    assert skeptic.verdict == "KILL"
