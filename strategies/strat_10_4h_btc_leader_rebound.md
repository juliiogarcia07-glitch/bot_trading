# Strategy Card: `strat_10_4h_btc_leader_rebound`

- **Estado**: `ACTIVA` — **Rebote Liderado por BTC (Prioridad Tier 1)**
- **Timeframe**: `4h` (sin requerir `EMA50_1D`; diseñada para mercados bajistas/transición).
- **Condición matemática**:
  - **Liderazgo de BTC**: `min_RSI14_18bars(BTC) < 35`, `BTC_Close > BTC_EMA12(4h)` y `Ret_24h(BTC) > +2,0%`.
  - **Arranque exacto del activo**: Cruce exacto de `EMA12(4h)` al alza en esa misma vela (`prev_Close <= prev_EMA12` y `Close > EMA12`), cierre en verde (`Close > Open`), fuerza relativa `Ret_24h(activo) >= 0,9 * Ret_24h(BTC)` y `vol_ratio >= 1,2x`.
- **Stop Loss inicial**: `entry_price - 2,0 * ATR(14)_4h`.
- **Salidas**:
  - Break-Even (`+0,60%`) y Trailing `0,9R` al alcanzar `+0,9R`.
  - Take Profit completo (`100%`) en `+2,0R`.
  - Time-Stop rápido a las `18` velas `4h` (3 días) solo si `< +0,8R`.
