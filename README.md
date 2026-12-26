# algo_trading — BOSChoCH strategy 4 bot for Delta Exchange India

Trades the **BTCUSD perpetual** on Delta Exchange India with *BOSChoCH_strategy4* (**paper only**).
Strategy 3 (legs A and B) is still available with `--v3` and is the only one that can trade live.

| Leg | Timeframe | Rules |
|---|---|---|
| **A** | 15m | Break of structure (BOS) in the daily-trend direction (yesterday's close vs EMA 20). Stop just beyond the breakout leg's order block; skip if an opposing order block sits within 2 ATR. Exit on the opposite CHoCH. |
| **B** | 4h | Trend Breakout Engine "Steady": close beyond the prior 25-bar high/low with EMA 125 trend. First stop 4 ATR, then a 6 ATR trailing stop; exit after 90 bars. |
| **C** | 1h / 15m | Strategy 4 only. 1h close through a trendline over the last two swing points, entered when a 15m candle retests the broken line. Stop 2 ATR(1h), then a 3 ATR trailing stop; exit after 15 days. |

Backtest on Delta data, 365 days to 23 Dec 2026, with fees, slippage and an assumed funding rate of 0.01% per 8h:

| Strategy | Risk per leg | Profit | Max drawdown | Trades |
|---|---|---|---|---|
| 3 | 1% | +48.7% | −11.9% | 125 |
| 4 | 0.67% | +62.1% | −10.1% | 220 |

Leg C's settings were picked after seeing all the backtest data, so its numbers are probably flattering: judge it on paper
results. Paper mode does not charge funding. About 6 of 10 trades lose; a few big winners make the profit.
Past results do not guarantee future results.

## Files

| File | What it is |
|---|---|
| `main.py` | Entry point: scheduler loop, CLI, logging, instance lock |
| `engine.py` | Turns strategy signals into orders, reconciles with the exchange, safety rules |
| `executors.py` | `PaperExchange` (dry run) and `DeltaExchange` (live) |
| `delta_client.py` | Delta India REST client (HMAC auth, retries) |
| `BOSChoCH_strategy1/2/3/4.py` | Strategy versions + backtests (`python BOSChoCH_strategy4.py --update`) |
| `pine/BOSChoCH_strategy1.pine` | TradingView version of strategy 1 |
| `report.py` | Status report: open trades, closed trades with PnL, analytics |
| `tests/` | Edge-case tests and a candle-by-candle replay dry run |

## Setup

```bash
pip install -r requirements.txt
python BOSChoCH_strategy4.py --update   # download the price history (the tests need it) and run the backtest
python -m pytest tests                  # edge-case and strategy 4 tests
python tests/replay_dryrun.py 14 4      # replay the last 14 days through the bot vs the backtest
```

Price history is stored in `data/` (strategy 4's bot keeps its own copy, `btcusd_15m_v4.csv`).

## Running

```bash
python main.py                 # strategy 4, DRY RUN (paper money), one cycle per closed 15m candle, runs forever
python main.py --once          # one cycle, then exit — for Windows Task Scheduler / cron every 15 min
python main.py --status        # open trades, closed trades, PnL, analytics (works while the bot runs)
python main.py --v3            # strategy 3, dry run (can run next to strategy 4)
python main.py --v3 --live     # strategy 3, LIVE trading (asks you to type LIVE; --yes skips the prompt)
python main.py --v3 --flatten --live          # close all bot positions and cancel its stops
python main.py --v3 --clear-safe-mode --live  # resume after you have checked a safe-mode alert
```

Live mode reads `DELTA_API_KEY` and `DELTA_API_SECRET` from the environment or a local `.env` file
(never commit it). The API key must allow trading (not withdrawals) and must whitelist the IP of the machine running
the bot. Settings are in `config.json` (created with defaults on first run).

The bot prints the same report after every 15m candle and writes it to `logs/bot_v4.log`. Every order is also saved in
`bot_trades_paper_v4.csv`. PnL is after fees, without funding.

## Safety behaviour

* **Stops live on the exchange** — every leg gets its own stop order right after entry; if the stop can't be placed,
  the position is closed immediately.
* **One net position** — all legs share the BTCUSD position. Every cycle the exchange position is compared with
  the legs: a gap explained by a stop fill is corrected, anything else (e.g. a manual trade) turns on **safe mode**
  (no new orders) until you run `--clear-safe-mode`.
* **No chasing** — signals that fired while the bot was offline are skipped (grace: 15 minutes).
* **No double orders** — each candle is processed once; order POSTs are never blindly retried (they are looked up
  by client order id after a timeout).
* **Kill switch** — create a file named `STOP` in this folder: no new entries (open trades keep their stops).
* **Daily loss limit** — no new entries after −5% in a UTC day. Size cap: 5x leverage and 5,000 contracts per leg.
* Corrupted state file, missing candles, API/network errors: logged to `logs/bot_v4.log` (strategy 3: `logs/bot.log`), the cycle is skipped,
  the bot never guesses.
