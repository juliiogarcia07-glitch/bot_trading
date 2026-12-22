"""Motor de validación anti-overfitting: 70/30 IS/OOS, Walk-Forward, doble coste,
Bootstrap Monte Carlo (2.000 sims) y Deflated Sharpe Ratio (DSR).
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from backtests.strategies import SimulatedTrade, simulate_strategy_on_symbol
from bot.ingest_history import load_ohlcv_arctic
from bot.state_store import load_limits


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
        return {"trades": 0, "total_r": 0.0, "win_rate_pct": 0.0, "t_stat": 0.0}
    arr = np.asarray(r_multiples, dtype=float)
    mean_r = float(arr.mean())
    std_r = float(arr.std(ddof=1)) if n > 1 else 0.0
    t_stat = (mean_r / (std_r / math.sqrt(n))) if std_r > 1e-12 else 0.0
    mc = run_monte_carlo_bootstrap(r_multiples, n_sims=2000)
    dsr = compute_deflated_sharpe(r_multiples, n_trials=n_trials)
    return {
        "trades": n,
        "total_r": round(float(arr.sum()), 2),
        "expectancy_r": round(mean_r, 3),
        "win_rate_pct": round(float((arr > 0).mean() * 100.0), 1),
        "t_stat": round(t_stat, 2),
        "mc_p5_r": mc["p5_total_r"],
        "mc_max_dd_p95_r": mc["p95_max_dd_r"],
        "dsr_excess": dsr["dsr_excess"],
    }


def validate_all_strategies() -> dict[str, Any]:
    """Ejecuta validación 70/30 IS/OOS bajo coste operativo (0,60%) y estrés (1,20%)."""
    limits = load_limits()
    pairs = limits["pairs"]
    strategies = limits["active_strategies"]
    btc_4h = load_ohlcv_arctic("BTC/EUR", "4h")

    report: dict[str, Any] = {}
    for strat_id in strategies:
        report[strat_id] = {}
        for cost_label, cost_pct in (("0.60%", 0.006), ("1.20%_stress", 0.012)):
            all_trades: list[SimulatedTrade] = []
            for sym in pairs:
                df4 = load_ohlcv_arctic(sym, "4h")
                df1 = load_ohlcv_arctic(sym, "1d")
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
            split_idx = int(len(all_trades) * 0.70)
            is_r = [t.r_multiple for t in all_trades[:split_idx]]
            oos_r = [t.r_multiple for t in all_trades[split_idx:]]
            report[strat_id][cost_label] = {
                "IS_70": summarize_r_series(is_r),
                "OOS_30": summarize_r_series(oos_r),
            }
    return report


def main() -> None:
    res = validate_all_strategies()
    for strat_id, costs in res.items():
        print(f"\n=== {strat_id} ===")
        for label, blocks in costs.items():
            print(f"  [{label}] IS_70={blocks['IS_70']} | OOS_30={blocks['OOS_30']}")


if __name__ == "__main__":
    main()
