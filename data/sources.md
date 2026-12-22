# Fuentes de Datos del Desk (`data/sources.md`)

## 1. Datos de Mercado (OHLCV y Orderbook)
- **Primaria y Ejecución**: Bitvavo API REST (`ccxt.bitvavo`) en pares nativos `/EUR`.
- **Proxy Histórico Exclusivo**: Binance pares nativos `/EUR` únicamente para completar historial antiguo en backtesting (`4+` años). Prohibido mezclar `/USDT` o `/USDC`.
- **Persistencia**: ArcticDB LMDB en `data/arctic/` con librerías inmutables `ohlcv_4h` y `ohlcv_1d`.

## 2. Noticias Cripto y Macroeconómicas (RSS Horario, Timeout 10s, máx. 8 titulares/fuente)
1. **CoinTelegraph**: `https://cointelegraph.com/rss` (cripto general).
2. **Decrypt**: `https://decrypt.co/feed` (ecosistema Web3/DeFi/hacks).
3. **BitcoinMagazine**: `https://bitcoinmagazine.com/.rss/full/` (macro Bitcoin/regulación).
4. **CNBC_Economy**: `https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258` (macroeconomía global: Fed/BCE, inflación, petróleo/geopolítica, estrés de crédito).

## 3. Calendario Macroeconómico (Sincronización cada 12h)
- **FairEconomy JSON** (coste 0 EUR):
  - `https://nfs.faireconomy.media/ff_calendar_thisweek.json`
  - `https://nfs.faireconomy.media/ff_calendar_nextweek.json`
- Filtrado estricto: `impact == "high"` en divisas `USD` y `EUR`, preservando eventos futuros `MANUAL` en `calendar.md`.
