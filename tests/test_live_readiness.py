"""Tests de preparación para producción LIVE: precisión Bitvavo, SEPA, no duplicación y strat_10."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from bot.executor import compute_live_realized_equity, round_order_params, sync_capital_flows
from bot.quant_metrics import evaluate_strat_10
from bot.risk_check import evaluate_risk
from bot.state_store import default_state, load_limits


def test_bitvavo_floor_rounding_and_min_cost() -> None:
    market_info = {
        "precision": {"amount": 0.0001, "price": 0.01},
        "limits": {"amount": {"min": 0.001}, "cost": {"min": 5.0}},
    }
    qty, px, ok, msg = round_order_params(0.12349, 100.569, market_info)
    assert ok and msg == "OK"
    assert qty == 0.1234
    assert px == 100.56

    # Bajo mínimo de 5 EUR -> rechazado
    _, _, ok_low, _ = round_order_params(0.02, 100.0, market_info)
    assert not ok_low


def test_live_realized_equity_invariant_when_buying_crypto() -> None:
    # 500 EUR iniciales -> compramos 150 EUR en cripto -> 350 EUR libres + 150 nocional = 500 EUR
    eq = compute_live_realized_equity(350.0, [{"symbol": "BTC/EUR", "notional_eur": 150.0}])
    assert eq == 500.0


def test_sepa_capital_flows_adjusts_balance_peak_and_daily_equally(tmp_path: Path) -> None:
    class FakeBitvavo:
        def __init__(self, deposits, withdrawals, free_eur):
            self._deps = deposits
            self._wds = withdrawals
            self._free = free_eur

        def fetch_deposits(self, code):
            return self._deps

        def fetch_withdrawals(self, code):
            return self._wds

        def fetch_balance(self):
            return {"free": {"EUR": self._free}}

    state = default_state(balance=500.0, mode="LIVE")
    # Primer arranque LIVE con depósito base previo
    ex1 = FakeBitvavo([{"id": "1", "status": "ok", "amount": 500.0}], [], 500.0)
    state = sync_capital_flows(state, ex1, incidents_path=tmp_path / "inc.md")
    assert state["live_initialized"] is True
    assert state["balance"] == 500.0
    assert state["peak_equity"] == 500.0

    # Nuevo depósito SEPA de +200 EUR -> sube balance, peak_equity y daily_start_equity
    ex2 = FakeBitvavo(
        [
            {"id": "1", "status": "ok", "amount": 500.0},
            {"id": "2", "status": "completed", "amount": 200.0},
        ],
        [],
        700.0,
    )
    state = sync_capital_flows(state, ex2, incidents_path=tmp_path / "inc.md")
    assert state["balance"] == 700.0
    assert state["peak_equity"] == 700.0
    assert state["daily_start_equity"] == 700.0


def test_no_duplicate_open_symbol(tmp_path: Path) -> None:
    limits = load_limits()
    state = default_state(balance=500.0, mode="PAPER")
    state["open_positions"].append(
        {
            "trade_id": "TRD-001",
            "symbol": "ETH/EUR",
            "strategy_id": "strat_08_4h_volume_ignition",
            "qty": 0.05,
            "entry_price": 2000.0,
            "stop_loss": 1900.0,
            "notional_eur": 100.0,
            "risk_eur": 5.0,
        }
    )
    dec = evaluate_risk(
        symbol="ETH/EUR",
        strategy_id="strat_09_4h_giro_suelo",
        entry_price=2050.0,
        stop_loss=1950.0,
        spread_pct=0.001,
        state=state,
        limits=limits,
        kill_path=tmp_path / "KILL",
        calendar_path=tmp_path / "calendar.md",
    )
    assert not dec.approved
    assert dec.veto_code == "VETO-DUPLICATE"


def _make_btc_and_asset_frames(exact_cross: bool) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    idx_4h = pd.date_range(
        datetime(2026, 1, 1, tzinfo=timezone.utc), periods=80, freq="4h"
    )
    # BTC cae fuerte (RSI < 35 en últimas 18 velas) y luego rebota > +2% por encima de EMA12
    btc_closes = [100.0] * 58 + [95, 90, 86, 82, 79, 77, 75, 74, 73, 72, 72.5, 73.5, 75, 76, 77, 78, 79, 80, 81, 82, 83, 84]
    btc_4h = pd.DataFrame(
        {
            "open": [c * 0.995 for c in btc_closes],
            "high": [c * 1.01 for c in btc_closes],
            "low": [c * 0.99 for c in btc_closes],
            "close": btc_closes,
            "volume": [1000.0] * len(btc_closes),
        },
        index=idx_4h,
    )

    # Activo alternativo
    if exact_cross:
        # Cae junto a BTC, penúltima vela <= EMA12, última vela cruza EMA12 al alza con fuerza y vol >= 1.2x
        asset_closes = [10.0] * 60 + [9.5, 9.0, 8.6, 8.2, 8.0, 7.9, 7.8, 7.7, 7.6, 7.5, 7.4, 7.45, 7.5, 7.55, 7.6, 7.65, 7.7, 7.75, 7.80, 9.20]
    else:
        # Ya llevaba varias velas muy por encima de EMA12 (NO hay cruce exacto en la última vela)
        asset_closes = [10.0] * 60 + [9.5, 9.0, 8.6, 8.2, 8.0, 7.9, 7.8, 7.7, 7.6, 7.5, 8.5, 8.7, 8.9, 9.1, 9.3, 9.5, 9.7, 9.9, 10.1, 10.3]

    vols = [500.0] * (len(asset_closes) - 1) + [900.0]
    opens = [c * 0.998 for c in asset_closes]
    opens[-1] = asset_closes[-2]
    asset_4h = pd.DataFrame(
        {
            "open": opens,
            "high": [c * 1.015 for c in asset_closes],
            "low": [min(o, c) * 0.99 for o, c in zip(opens, asset_closes)],
            "close": asset_closes,
            "volume": vols,
        },
        index=idx_4h,
    )

    idx_1d = pd.date_range(datetime(2025, 11, 1, tzinfo=timezone.utc), periods=60, freq="1D")
    asset_1d = pd.DataFrame(
        {
            "open": np.linspace(12.0, 9.0, 60),
            "high": np.linspace(12.5, 9.5, 60),
            "low": np.linspace(11.5, 8.5, 60),
            "close": np.linspace(12.0, 9.0, 60),
            "volume": [3000.0] * 60,
        },
        index=idx_1d,
    )
    return btc_4h, asset_4h, asset_1d


def test_strat_10_triggers_on_exact_ema12_cross() -> None:
    btc_4h, asset_4h, asset_1d = _make_btc_and_asset_frames(exact_cross=True)
    sig = evaluate_strat_10("SOL/EUR", asset_4h, asset_1d, btc_4h=btc_4h)
    assert sig is not None
    assert sig.strategy_id == "strat_10_4h_btc_leader_rebound"
    assert sig.stop_loss < sig.entry_price


def test_strat_10_rejects_late_entry_without_exact_ema12_cross() -> None:
    btc_4h, asset_4h, asset_1d = _make_btc_and_asset_frames(exact_cross=False)
    sig = evaluate_strat_10("SOL/EUR", asset_4h, asset_1d, btc_4h=btc_4h)
    assert sig is None


def test_strat_08_retired_from_active_strategies() -> None:
    limits = load_limits()
    assert "strat_08_4h_volume_ignition" not in limits["active_strategies"]
    assert set(limits["active_strategies"]) == {
        "strat_07_daily_donchian_20_10",
        "strat_09_4h_giro_suelo",
        "strat_10_4h_btc_leader_rebound",
    }


def test_maker_sell_filled_immediately_uses_maker_fee(tmp_path: Path) -> None:
    from bot.executor import execute_maker_sell_with_fallback

    class FakeMakerExchange:
        def __init__(self):
            self.orders_created = []

        def fetch_order_book(self, symbol, limit=5):
            return {"bids": [[99.9, 10]], "asks": [[100.0, 10]]}

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            self.orders_created.append((type, side, amount, price, params))
            return {"id": "LMT-1", "status": "closed", "filled": amount, "average": price}

    ex = FakeMakerExchange()
    market_info = {
        "precision": {"amount": 0.0001, "price": 0.01},
        "limits": {"amount": {"min": 0.001}, "cost": {"min": 5.0}},
    }
    px, qty, fee, tag = execute_maker_sell_with_fallback(
        ex,
        "SOL/EUR",
        1.0,
        100.0,
        market_info,
        maker_fee_pct=0.0015,
        taker_fee_pct=0.0025,
        timeout_seconds=1.0,
        poll_interval=0.0,
        incidents_path=tmp_path / "inc.md",
    )
    assert tag == "MAKER"
    assert px == 100.0 and qty == 1.0
    assert abs(fee - 0.15) < 1e-6  # 0.15% Maker
    assert len(ex.orders_created) == 1
    assert ex.orders_created[0][0] == "limit"
    assert ex.orders_created[0][4]["postOnly"] is True


def test_maker_sell_timeout_falls_back_to_market(tmp_path: Path) -> None:
    from bot.executor import execute_maker_sell_with_fallback

    class FakeUnfilledExchange:
        def __init__(self):
            self.orders_created = []
            self.canceled = []

        def fetch_order_book(self, symbol, limit=5):
            return {"bids": [[99.9, 10]], "asks": [[100.0, 10]]}

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            self.orders_created.append((type, side, amount, price, params))
            if type == "limit":
                return {"id": "LMT-2", "status": "open", "filled": 0.0, "average": None}
            return {"id": "MKT-1", "status": "closed", "filled": amount, "average": 99.9}

        def fetch_order(self, order_id, symbol):
            return {"id": order_id, "status": "open", "filled": 0.0, "average": None}

        def cancel_order(self, order_id, symbol, params=None):
            self.canceled.append(order_id)

    ex = FakeUnfilledExchange()
    market_info = {
        "precision": {"amount": 0.0001, "price": 0.01},
        "limits": {"amount": {"min": 0.001}, "cost": {"min": 5.0}},
    }
    px, qty, fee, tag = execute_maker_sell_with_fallback(
        ex,
        "SOL/EUR",
        1.0,
        100.0,
        market_info,
        maker_fee_pct=0.0015,
        taker_fee_pct=0.0025,
        timeout_seconds=0.0,
        poll_interval=0.0,
        incidents_path=tmp_path / "inc.md",
    )
    assert tag == "MARKET_FALLBACK"
    assert "LMT-2" in ex.canceled
    assert [o[0] for o in ex.orders_created] == ["limit", "market"]
    assert px == 99.9 and qty == 1.0
    assert abs(fee - round(99.9 * 0.0025, 4)) < 1e-6


def test_reconcile_native_sl_restores_canceled_order(tmp_path: Path) -> None:
    from bot.heartbeat import reconcile_native_sl

    class FakeLiveExchange:
        def __init__(self):
            self.created_sl = []

        def fetch_order(self, order_id, symbol):
            return {"id": order_id, "status": "canceled"}

        def fetch_balance(self):
            return {"free": {"ETH": 0.5}}

        def create_order(self, symbol, type, side, amount, price=None, params=None):
            self.created_sl.append((symbol, type, side, amount, params))
            return {"id": "SL-RESTORED-99", "status": "open"}

    ex = FakeLiveExchange()
    limits = load_limits()
    limits["mode"] = "LIVE"
    markets = {
        "ETH/EUR": {
            "precision": {"amount": 0.0001, "price": 0.01},
            "limits": {"amount": {"min": 0.001}, "cost": {"min": 5.0}},
        }
    }
    pos = {
        "trade_id": "TRD-REC1",
        "symbol": "ETH/EUR",
        "strategy_id": "strat_07_daily_donchian_20_10",
        "qty": 0.5,
        "entry_price": 2000.0,
        "stop_loss": 1900.0,
        "initial_stop_loss": 1900.0,
        "sl_order_id": "SL-OLD-1",
        "notional_eur": 1000.0,
        "risk_eur": 50.0,
    }
    status, pnl = reconcile_native_sl(
        ex,
        pos,
        last_price=2010.0,
        markets=markets,
        limits=limits,
        trades_csv_path=tmp_path / "trades.csv",
        incidents_path=tmp_path / "inc.md",
        retry_delay_seconds=0.0,
    )
    assert status == "RESTORED"
    assert pnl == 0.0
    assert pos["sl_order_id"] == "SL-RESTORED-99"
    assert len(ex.created_sl) == 1
    assert ex.created_sl[0][1] == "stopLoss"

