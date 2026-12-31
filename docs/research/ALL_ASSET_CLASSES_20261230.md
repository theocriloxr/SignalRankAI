# Every asset class in the broker list (30 Dec 2026)

The owner's broker shows 13 folders. `core/market_catalog.py` is now the one table for markets that
were missing. All prices below were read on 30 Dec 2026 between 23:45 and 24:00 UTC.

| Folder | Scanned now | Notes |
|---|---|---|
| Crypto | as before | |
| Forex major, minor, exotic | 31 more pairs | HKD and DKK pairs are pegged and stay out |
| Forex micro | same pairs | account suffix only, matched by name |
| Metals | platinum, palladium, copper added | palladium has no free live quote |
| Energies | natural gas added | see "futures" below |
| Soft commodities | coffee, cocoa, sugar, cotton, orange juice; also corn, wheat, soybeans | |
| Indices, stock indices | Spain, Italy, Netherlands, Switzerland, Singapore added | |
| Equities | 39 more liquid US shares | |
| ETFs | 20 | |
| Conversions | no | helper pairs for account currencies, not trade ideas |

The new markets take one extra slot per cycle (`ENGINE_EXTENDED_SLOTS`, 0 = off) on 1h, 4h and 1d
charts, so the existing list is not scanned less often.

## Futures candles against spot quotes

Yahoo's metals, oil and grains are futures. Ratio of spot to futures at the opening of the same hour:

| Market | Ratio | Market | Ratio |
|---|---|---|---|
| Gold | 0.99621 | Copper | 0.98598 |
| Silver | 0.99560 | WTI | 0.99961 |
| Platinum | 0.99855 | Brent | 0.99988 |
| Palladium | 0.97111 | Natural gas | 1.11678 |

Levels from these charts were therefore off by that amount (gold: 13 dollars), and the final price
check compared a futures entry with a spot price. `data/spot_basis.py` restates the candles at spot.
A gap above 3% (natural gas) is a different contract and is not adjusted; the price check refuses it.
Candles stored before this release are not rewritten beyond the 200 bars each refresh replaces.

## Markets that can be analysed but not sent yet

A signal needs a live price at most 15 seconds old (30 for shares and indices). No free source gave
one for palladium, coffee, cocoa, cotton, orange juice or the S&P 500. An OANDA key adds most
metals, sugar and grains, not coffee, cocoa, cotton or orange juice. Cotton's hourly chart also has too many holes and is refused.

## Gates

No signal gate was loosened. One was added, for the new markets only: when the usual spread is more
than 20% of the distance to the stop the idea is refused (`QUALITY_MAX_SPREAD_SHARE_OF_RISK`).
The new markets have no evidence of their own yet, so the evidence filter may refuse them at first.

## Other faults fixed

- TradingView's bid and ask stood still for over 40 seconds while its last price moved (NAS100 0.18%
  away). The last price is used; bid and ask only while they surround it.
- The record of each cycle's market list failed its own check in every cycle.
- A chart with fewer than 200 bars has no 200-bar average; that empty value voided the whole learning input.
- The adaptive learning loop slept six hours when the database was busy for a moment.
- One web-only account stopped the refresh of Telegram menus for everybody after it.
- A quiet holiday week in the news calendar was reported as a failure of all providers.
- Australia's index was refused on every chart while its market was open: Sydney opens at 23:00 UTC,
  so its nights lie inside one UTC day and were read as missing data. The market's own day decides now.
