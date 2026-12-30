# Why forex, stocks, metals and indices sent no signals (30 Dec 2026)

Last signals: commodities 6 Oct, stocks 9 Nov, forex 23 Nov, indices 8 Dec.

## Faults found and fixed

| Fault | Effect | Fix |
|---|---|---|
| One hole anywhere in the last 200 candles refused the whole chart | Yahoo's 9 missing hours on 24 Dec blocked gold, silver, oil and gas on 1h and 4h; one missing Coinbase candle on 19 Dec blocked 4h for every coin | A hole of up to 5 % of the candles, at least 20 candles old, is allowed. Bigger or recent holes are still refused |
| Stored candles carry no source, so stored index charts were always refused as "ambiguous" | US500, NAS100, US30 and US2000 had no usable stored chart | The candles show it: only bars in the home session means a cash index. Round-the-clock prices are still refused |
| Stored charts with old holes were served, and refused, on every scan | Daily charts of gold, silver, oil and EURCAD | They are refetched from the provider and the hole is filled |
| Refused charts were never saved | Stored gold, silver and oil 1h stopped at 24 Dec | Charts refused only for holes are saved |

After the fixes, all 44 charts tried (11 markets, 4 timeframes, live prices) pass. Nine of them failed before.

## Not a fault: forex and stocks

Their charts were fine. All 28 forex pairs and 20 stocks were scanned. Between 28 and 30 Dec the ML filter
refused 16,810 forex and 4,253 stock checks. Refused setups that finished in the last 4 days reached
their first target this often:

| Market | Finished | First target reached |
|---|---|---|
| Forex | 21,636 | 18% |
| Stocks | 4,502 | 19% |
| Crypto | 56,200 | 25% |
| Commodities | 246 | 25% |
| Indices | 1,170 | 30% |

The gate study of 25 Dec found setups like these need about 26 % to break even. Repeated checks of one setup
count more than once here. No gate was loosened: that would send mostly losing forex and stock signals.
