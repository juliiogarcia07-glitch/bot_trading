# Estrategias Retiradas (`strat_01` a `strat_06`) — Registro de Investigación Descartada

Todas las variantes siguientes fueron descartadas tras fallar en el corte fuera de muestra (`30% OOS`) o bajo estrés de doble comisión (`1,20%`) sobre los 4,3 años de datos `/EUR`:

- **`strat_01_mean_reversion_leves` (RETIRADA)**: Comprar sobreventas leves (`RSI < 28` o `Z < -2,2`) en tendencia bajista atrapaba goteos bajistas con esperanza negativa.
- **`strat_02_breadth_thrust` (RETIRADA)**: Comprar "días verdes generalizados" (`>= 9/12` monedas sobre `EMA12` o 3 velas verdes `+4%` bajo `EMA50_1D`) perdió entre `-59R` y `-104R` en OOS (trampas alcistas de bajo volumen).
- **`strat_03_low_vol_breakout` (RETIRADA)**: Rupturas 4h exigiendo solo `vol_ratio >= 1,5x` o `2,0x` multiplicaron las falsas rupturas y degradaron el OOS hasta `-30,0R`.
- **`strat_04_late_btc_chase` (RETIRADA)**: Rebotes siguiendo a BTC sin exigir el cruce exacto de `EMA12` en la misma vela hundieron el OOS de `+15,7R` (WR `62,2%`) a `-9,9R` por perseguir precios ya extendidos.
- **`strat_05_rsi_divergence_4h` (RETIRADA)**: Exceso de ruido y degradación severa al aplicar doble comisión (`1,20%`).
- **`strat_06_multi_ema_ribbon` (RETIRADA)**: Alta correlación con `strat_07` sin aportar mejora de DSR ni de p5 Monte Carlo.
