# polylab: polycombo

A command-line tool that finds Polymarket markets and prices multi-leg combos from live order books.
It needs only Python 3.9+, with no installs, keys or wallet. It reads public market data only and never places orders.

## On your phone (no coding)

`index.html` is a web page version for Polymarket US: open it in your phone's browser, tap picks, and it prices the combo.
Once GitHub Pages is on (Settings → Pages → Deploy from branch → `main`, `/ (root)`), it's at
**https://sshoaiba.github.io/polylab/**. Add it to your home screen to use it like an app.

## Command-line tool

It works with two exchanges. Choose one with `-x`:

| | `-x us` (default) | `-x intl` |
| - | - | - |
| Exchange | Polymarket US (CFTC-regulated) | Polymarket international |
| Combos | A real combo order (2–10 legs in the app) | No combo order: you buy each leg and roll the winnings |
| Market ID | market slug, e.g. `aec-nba-bos-bkn-2026-12-13` | numeric id or slug |
| Fees | Polymarket US combo fee, applied to your stake | Spread and slippage only |

## Commands

```bash
python3 polycombo.py search celtics
python3 polycombo.py top --tag nba
python3 polycombo.py show aec-nba-tor-okc-2026-12-13
python3 polycombo.py combo aec-nba-lac-sa-2026-12-13:Spurs aec-nba-bos-bkn-2026-12-13:Celtics --stake 25
python3 polycombo.py combo ... --mine 75,78          # your own odds per leg, which gives expected value
python3 polycombo.py suggest --tag nba --legs 3 --min-prob 0.6 --max-prob 0.85 --hours 36
python3 polycombo.py -x intl suggest                 # the international exchange
```

A leg is written as `<market>:<outcome>`. The outcome can be its name (`Celtics`, `Yes`, `No`) or its position (`0`, `1`).

### Fee options (US)

| Option | Fee coefficient (Θ) | When to use it |
| - | - | - |
| default | 0.11 | App or website, under $10k of taking volume in the last 30 days |
| `--theta 0.10` / `0.09` / `0.0695` | as given | Higher app volume tiers |
| `--api` | 0.0695 | Trading through the API; includes the 70% fee rebate until Dec 31, 2026 |
| `--rebate N` | – | Your taker rebate, in percent |

## How a US combo is priced

- **Estimated combo price**: the legs' buy prices multiplied together. Real combo prices come from market makers, so the quote in the app can differ.
- **Combo taker fee**: `C × p × [Θ(1−p) + 0.06(1−p)^4]`. C is the number of contracts and p is the combo price. From Dec 17, 2026 at 1:00 PM ET, it adds `0.60 × p^8 × C × p(1−p)`. The fee is rounded to the cent with banker's rounding.
- **Contracts and payout**: your stake pays for the contracts plus the fee, after any rebate. Each contract pays $1 if every leg wins.
- **One by one**: what the same legs would pay as separate trades, with the straight fee `Θ × C × p(1−p)` charged on each leg.
- **If a leg can't resolve** (cancelled or postponed), it settles at its last fair price, and the payout is multiplied by that price.
- **Warnings**:
  - two outcomes of the same market (rejected) or linked legs from the same event
  - markets that can't go in combos
  - wide spreads
  - near-certain legs that add risk for almost no extra payout

## How it works

At market prices, a combo's expected value is about zero, minus spreads and fees. You only gain where your own odds beat the market's, and `--mine` checks that.

Data sources:
- Polymarket US: `gateway.polymarket.us`
- Polymarket international: `gamma-api.polymarket.com` and `clob.polymarket.com`

Fee rules are from docs.polymarket.us/fees.md, read on Dec 13, 2026.
