"""Motor de validación anti-overfitting:
1) Corte 70% IS / 30% OOS
2) Walk-Forward (12m IS / 3m OOS)
3) Doble nivel de costes (0,60% operativo y 1,20% estrés)
4) Bootstrap Monte Carlo (2.000 simulaciones con reemplazo, percentil p5)
5) Deflated Sharpe Ratio (DSR)
"""

from __future__ import annotations

import json
import math
from typing import Any

import numpy as np
import pandas as pd

from backtests.strategies import SimulatedTrade, simulate_strategy_on_symbol
from bot.ingest_history import load_ohlcv_arctic
from bot.state_store import DATA_DIR, atomic_write_json, load_limits


def compute_deflated_sharpe(r_multiples: list[float], n_trials: int = 10) -> dict[str, float]:
    """Ajusta el Sharpe por operación descontando el sesgo por selección múltiple (K ensayos)."""
    n = len(r_multiples)
    if n < 5:
        return {"sharpe": 0.0, "sr0_threshold": 0.0, "dsr_excess": 0.0}
    arr = np.asarray(r_multiples, dtype=float)
    std = float(arr.std(ddof=1))
    if std <= 1e-12:
        return {"sharpe": 0.0, "sr0_threshold": 0.0, "dsr_excess": 0.0}
    sharpe = float(arr.mean() / std)
    sr0 = math.sqrt(2.0 * math.log(max(n_trials, 2)) / n)
    return {
        "sharpe": round(sharpe, 4),
        "sr0_threshold": round(sr0, 4),
        "dsr_excess": round(sharpe - sr0, 4),
    }


def run_monte_carlo_bootstrap(
    r_multiples: list[float],
    n_sims: int = 2000,
    seed: int = 42,
) -> dict[str, float]:
    """Bootstrap Monte Carlo con reemplazo (2.000 simulaciones): evalúa percentil 5 (p5)."""
    if not r_multiples:
        return {"p5_total_r": 0.0, "median_total_r": 0.0, "p95_max_dd_r": 0.0}
    rng = np.random.default_rng(seed)
    arr = np.asarray(r_multiples, dtype=float)
    n = len(arr)
    totals = np.empty(n_sims, dtype=float)
    max_dds = np.empty(n_sims, dtype=float)

    for s in range(n_sims):
        sample = rng.choice(arr, size=n, replace=True)
        cum = np.cumsum(sample)
        totals[s] = cum[-1]
        peaks = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]
        dds = cum - peaks
        max_dds[s] = float(dds.min())

    return {
        "p5_total_r": round(float(np.percentile(totals, 5)), 2),
        "median_total_r": round(float(np.percentile(totals, 50)), 2),
        "p95_max_dd_r": round(float(np.percentile(max_dds, 5)), 2),
    }


def summarize_r_series(r_multiples: list[float], n_trials: int = 10) -> dict[str, Any]:
    n = len(r_multiples)
    if n == 0:
        return {
            "trades": 0,
            "total_r": 0.0,
            "expectancy_r": 0.0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "t_stat": 0.0,
            "mc_p5_r": 0.0,
            "mc_max_dd_p95_r": 0.0,
            "dsr_excess": 0.0,
        }
    arr = np.asarray(r_multiples, dtype=float)
    mean_r = float(arr.mean())
    std_r = float(arr.std(ddof=1)) if n > 1 else 0.0
    t_stat = (mean_r / (std_r / math.sqrt(n))) if std_r > 1e-12 else 0.0
    gross_win = float(arr[arr > 0].sum())
    gross_loss = abs(float(arr[arr < 0].sum()))
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (99.0 if gross_win > 0 else 0.0)
    mc = run_monte_carlo_bootstrap(r_multiples, n_sims=2000)
    dsr = compute_deflated_sharpe(r_multiples, n_trials=n_trials)
    return {
        "trades": n,
        "total_r": round(float(arr.sum()), 2),
        "expectancy_r": round(mean_r, 3),
        "win_rate_pct": round(float((arr > 0).mean() * 100.0), 1),
        "profit_factor": round(pf, 2),
        "t_stat": round(t_stat, 2),
        "mc_p5_r": mc["p5_total_r"],
        "mc_max_dd_p95_r": mc["p95_max_dd_r"],
        "dsr_excess": dsr["dsr_excess"],
    }


def evaluate_walk_forward(trades: list[SimulatedTrade]) -> dict[str, Any]:
    """Walk-Forward 12m IS / 3m OOS sobre la cronología real de operaciones."""
    if not trades:
        return {"windows": 0, "positive_oos_windows": 0, "wf_oos_total_r": 0.0}
    start = trades[0].entry_time
    end = trades[-1].entry_time
    cursor = start + pd.DateOffset(months=12)
    win_results: list[float] = []
    while cursor < end:
        next_cursor = cursor + pd.DateOffset(months=3)
        oos_slice = [t.r_multiple for t in trades if cursor <= t.entry_time < next_cursor]
        if oos_slice:
            win_results.append(round(float(sum(oos_slice)), 2))
        cursor = next_cursor
    pos_wins = sum(1 for r in win_results if r > 0)
    return {
        "windows": len(win_results),
        "positive_oos_windows": pos_wins,
        "wf_oos_total_r": round(float(sum(win_results)), 2),
        "window_r": win_results,
    }


def validate_all_strategies() -> dict[str, Any]:
    """Ejecuta validación 70/30 IS/OOS + Walk-Forward 12m/3m bajo 0,60% y 1,20%."""
    limits = load_limits()
    pairs = limits["pairs"]
    strategies = limits["active_strategies"]
    btc_4h = load_ohlcv_arctic("BTC/EUR", "4h")

    data_coverage: dict[str, dict[str, Any]] = {}
    frames_4h: dict[str, pd.DataFrame] = {}
    frames_1d: dict[str, pd.DataFrame] = {}
    for sym in pairs:
        df4 = load_ohlcv_arctic(sym, "4h")
        df1 = load_ohlcv_arctic(sym, "1d")
        frames_4h[sym] = df4
        frames_1d[sym] = df1
        if not df4.empty:
            data_coverage[sym] = {
                "start_4h": df4.index[0].strftime("%Y-%m-%d"),
                "end_4h": df4.index[-1].strftime("%Y-%m-%d"),
                "bars_4h": len(df4),
                "bars_1d": len(df1),
            }

    # Determinar corte temporal global 70% IS / 30% OOS sobre BTC/EUR
    if not btc_4h.empty:
        split_ts = btc_4h.index[int(len(btc_4h) * 0.70)]
    else:
        split_ts = pd.Timestamp.utcnow()

    report: dict[str, Any] = {
        "split_70_30_utc": str(split_ts),
        "coverage": data_coverage,
        "strategies": {},
        "portfolio_combined": {},
    }

    combined_by_cost: dict[str, list[SimulatedTrade]] = {"0.60%": [], "1.20%_stress": []}

    for strat_id in strategies:
        report["strategies"][strat_id] = {}
        for cost_label, cost_pct in (("0.60%", 0.006), ("1.20%_stress", 0.012)):
            all_trades: list[SimulatedTrade] = []
            for sym in pairs:
                df4 = frames_4h[sym]
                df1 = frames_1d[sym]
                if df4.empty or df1.empty:
                    continue
                all_trades.extend(
                    simulate_strategy_on_symbol(
                        sym,
                        strat_id,
                        df4,
                        df1,
                        btc_4h=btc_4h,
                        roundtrip_cost_pct=cost_pct,
                        exits_cfg=limits.get("exits"),
                    )
                )
            all_trades.sort(key=lambda t: t.entry_time)
            combined_by_cost[cost_label].extend(all_trades)
            is_r = [t.r_multiple for t in all_trades if t.entry_time < split_ts]
            oos_r = [t.r_multiple for t in all_trades if t.entry_time >= split_ts]
            report["strategies"][strat_id][cost_label] = {
                "IS_70": summarize_r_series(is_r),
                "OOS_30": summarize_r_series(oos_r),
                "WalkForward_12m_3m": evaluate_walk_forward(all_trades),
            }

    for cost_label, trades_list in combined_by_cost.items():
        trades_list.sort(key=lambda t: t.entry_time)
        is_r = [t.r_multiple for t in trades_list if t.entry_time < split_ts]
        oos_r = [t.r_multiple for t in trades_list if t.entry_time >= split_ts]
        report["portfolio_combined"][cost_label] = {
            "IS_70": summarize_r_series(is_r),
            "OOS_30": summarize_r_series(oos_r),
            "WalkForward_12m_3m": evaluate_walk_forward(trades_list),
        }

    atomic_write_json(DATA_DIR / "validation_report.json", report)
    return report


def main() -> None:
    res = validate_all_strategies()
    print(f"Corte temporal 70/30 UTC: {res['split_70_30_utc']}")
    print("\n=== COBERTURA HISTÓRICA (/EUR) ===")
    for sym, cov in res["coverage"].items():
        print(f"  {sym:8s}: {cov['start_4h']} -> {cov['end_4h']} ({cov['bars_4h']} velas 4h)")
    for strat_id, costs in res["strategies"].items():
        print(f"\n=== {strat_id} ===")
        for label, blocks in costs.items():
            is_b = blocks["IS_70"]
            oos_b = blocks["OOS_30"]
            wf = blocks["WalkForward_12m_3m"]
            print(
                f"  [{label:12s}] IS: {is_b['trades']:3d} ops, {is_b['total_r']:+6.2f}R (WR {is_b['win_rate_pct']:4.1f}%, PF {is_b['profit_factor']:.2f}, t={is_b['t_stat']:+.2f})"
            )
            print(
                f"                 OOS: {oos_b['trades']:3d} ops, {oos_b['total_r']:+6.2f}R (WR {oos_b['win_rate_pct']:4.1f}%, PF {oos_b['profit_factor']:.2f}, p5={oos_b['mc_p5_r']:+.2f}R, DSR={oos_b['dsr_excess']:+.3f}) | WF: {wf['positive_oos_windows']}/{wf['windows']} ({wf['wf_oos_total_r']:+.2f}R)"
            )
    print("\n=== CARTERA COMBINADA (4 ESTRATEGIAS) ===")
    for label, blocks in res["portfolio_combined"].items():
        is_b = blocks["IS_70"]
        oos_b = blocks["OOS_30"]
        wf = blocks["WalkForward_12m_3m"]
        print(
            f"  [{label:12s}] IS: {is_b['trades']:3d} ops, {is_b['total_r']:+6.2f}R (WR {is_b['win_rate_pct']:4.1f}%, PF {is_b['profit_factor']:.2f})"
        )
        print(
            f"                 OOS: {oos_b['trades']:3d} ops, {oos_b['total_r']:+6.2f}R (WR {oos_b['win_rate_pct']:4.1f}%, PF {oos_b['profit_factor']:.2f}, p5={oos_b['mc_p5_r']:+.2f}R, MaxDD_p95={oos_b['mc_max_dd_p95_r']:+.2f}R, DSR={oos_b['dsr_excess']:+.3f}) | WF: {wf['positive_oos_windows']}/{wf['windows']} ({wf['wf_oos_total_r']:+.2f}R)"
        )


if __name__ == "__main__":
    main()
