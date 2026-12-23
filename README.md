# ONYX AI Trader V1

A private, mobile-friendly dashboard and a continuous $1,000 paper ledger for Kalshi crypto prediction contracts. The app retrieves public market data with HTTP GET and has no Kalshi credentials, order endpoint, or execution switch.

## Run locally

Use Python 3.12 on macOS or Linux. From the project folder:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -v
export ONYX_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
export ONYX_SESSION_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
printf 'Local dashboard password: %s\n' "$ONYX_PASSWORD"
python app.py
```

Open http://127.0.0.1:8080. Only the local machine can connect in local mode. Set `ONYX_DB` to change the ledger location from `data/onyx.sqlite`. Restarting retains cash, fills, positions, risk stops and performance data. The strategy rebuilds its short-term quote history after each restart.

The committed release ZIP is the complete source snapshot. Render extracts and runs it. Regenerate the ZIP when publishing an updated release.

## Deploy to Render

1. Put these files at the root of `bitcon2026/Aitraderbot`, preserving the existing repository history. Link the repository to your Render workspace and create a Blueprint from `render.yaml`.
2. Review the quote before provisioning. The Blueprint uses one always-on 512 MB web service and a 1 GB persistent disk. Published base pricing is $7.25/month at the time of packaging. Workspace fees, taxes and usage can affect the invoice.
3. Render generates separate values for `ONYX_PASSWORD` and `ONYX_SESSION_KEY`. Retrieve the dashboard password from the Render service’s Environment page and store it in your password manager. Leave both values out of Git and chat.
4. Once deployed, check `/healthz`, then open the Render HTTPS URL on your phone and sign in. Confirm that the last cycle advances without keeping the dashboard open and that the ledger survives a restart. Use just one service instance per ledger. The app requires the mounted disk in Render and fails to start if it is missing.

This small deployment runs the scanner and dashboard in the same process. Keep Render's automated disk snapshots enabled and retain an independent copy of any performance CSV you need. Redeploys and provider outages can interrupt observations.

## Strategy and execution assumptions

- BTC, ETH, SOL, XRP and DOGE watch Kalshi's 15-minute and above/below series. AVAX watches the `KXAVAXD` above/below series. Each asset can track up to three eligible contracts with an independent quote history for each ticker. An open position takes priority until it exits or settles. The dashboard reports unavailable or ineligible markets and does not synthesize quotes.
- The hybrid rule uses changes in the same contract's midpoint. It follows directional momentum in trending conditions and takes a mean-reversion signal after a sufficiently large reversal in choppy conditions. This is a deterministic adaptive heuristic. It does not use a trained model, predict spot prices or imply profitability.
- The scanner runs about every 30 seconds and needs eight distinct observation cycles on a contract before it can enter. Public-data errors prevent fills for the affected market. HTTP 429 responses cause a cooldown. Unavailable exchange liquidity can delay a stop or leave a position open until settlement.
- Simulated buys and sells cross the visible Kalshi book, with an additional 1¢ adverse slippage per contract. Buys cap quantity at the top executable level and exits can walk up to ten levels. The default quadratic taker fee uses the series multiplier, average fill price and centicent rounding. Maker rebates, exact exchange execution latency and order queue effects are excluded. Fees and depth are estimates.
- Each position costs at most 2% of current marked equity, including entry fees. At inception that means up to $20 of maximum contract loss plus no additional settlement fee. Limits include available cash, three concurrent positions, one position per asset, one entry per ticker, and a 90-second stale-mark entry gate when there is open exposure.
- Exit rules include a 10¢ stop, half-size profit-taking at a bid 11¢ above entry (before slippage), a 6¢ trailing exit once the best bid has gained 8¢, and an exit attempt in the final minute. The remaining contracts use the published final YES/NO result if they settle. Results outside YES/NO are flagged for review. A 3% UTC daily loss and an 8% high-water drawdown suspend new entries. The drawdown halt persists across restarts. Existing positions continue through normal exit rules.
- Equity is cash plus estimated liquidating value of open positions. Price and liquidity changes can cause drawdown to exceed the entry-halt thresholds.

## Learning model

The model tracks after-cost outcomes for new paper positions. It groups setups by contract type, entry signal, trade side, and bid/ask spread. It uses a shrinkage estimate of net return on dollars committed. Earlier closes without these setup features stay in the portfolio history.

The first fit requires at least 40 completed full-size training positions and 20 later full-size validation positions. Training excludes outcomes that were unavailable when the validation period began. To pass, the sizing rule must improve simulated average return in both halves of the validation sample, cover at least five validation positions, and improve by at least 0.5 percentage points overall. This is a counterfactual size estimate, so it cannot prove actual revised fills or results.

Once validated, the model can halve the 2% budget on alternating entries in flagged setups. Full-size entries in those setups provide comparison data. The model refits on rolling outcomes and returns to shadow mode if the gate fails. Entry signals, exits and existing risk halts remain rule based.

## Strategy lab

Three concurrent forward experiments test a hybrid benchmark, momentum-only entries, and mean-reversion-only entries. Each starts with $1,000 and uses its own persistent SQLite ledger on the same disk. They use the same simulated fees, exit rules and position caps, with no learned size changes in the experiments. They share the main scanner’s candidate quotes and obtain a bounded number of extra marks for experimental positions. The labs can miss quotes during feed outages or when the primary worker is focused on exits. They do not automatically replace or fund the primary strategy.

The dashboard compares equity, fee-adjusted P&L, closed trades, wins and drawdown. For a new strategy or materially changed rule, add a new versioned entry to `EXPERIMENTS` in `lab.py` with a new ledger key so its results start independently. Compare against a concurrent hybrid cohort before promoting a variant.

## Stock-index experiment

The Stock-index hybrid account starts with a separate $1,000 paper balance and records S&P 500 and Nasdaq-100 Kalshi binary prediction contracts. The S&P 500 watchlist uses the 15-minute, hourly and daily close series. The Nasdaq-100 uses the 15-minute and hourly series. The worker alternates the index it scans, gives open crypto positions priority, watches at most one candidate per index per turn, and shares the public feed cooldown. It uses the hybrid entry rules with the same position cap, exits, fee model and drawdown limits as the other experiments. It does not place orders, simulate index futures, or buy ETFs. Market openings and liquidity determine when it can place paper trades.

## Performance tracking

SQLite records fills and closed positions, and stores one equity snapshot per five-minute bucket. The dashboard shows rolling 90-day net change, return, drawdown, realized P&L, fees and wins. The CSV includes a stale-position count for every retained observation. The chart excludes stale marks and breaks across longer gaps. The evaluation begins with the first running service and builds forward. No historical performance is prefilled.

## Verification

```sh
python -m unittest discover -s tests -v
```

The test suite uses deterministic market inputs and temporary SQLite ledgers. It covers simulated fills and fees, both strategy regimes, position sizing, persistence, partial profit and trailing exits, settlement, exposure safeguards, transaction rollback and dashboard authentication. Live public data is checked separately.

References: [Kalshi public market data](https://docs.kalshi.com/getting_started/quick_start_market_data) · [Kalshi fee schedule](https://kalshi.com/docs/kalshi-fee-schedule.pdf) · [Render Blueprint spec](https://render.com/docs/blueprint-spec) · [Render pricing](https://render.com/pricing)
