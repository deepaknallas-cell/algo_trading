# algo_trading — BOSChoCH strategy 3 bot for Delta Exchange India

Trades the **BTCUSD perpetual** on Delta Exchange India with *BOSChoCH_strategy3*:

| Leg | Timeframe | Rules |
|---|---|---|
| **A** | 15m | Break of structure (BOS) in the daily-trend direction (yesterday's close vs EMA 20). Stop just beyond the breakout leg's order block; skip if an opposing order block sits within 2 ATR. Exit on the opposite CHoCH. |
| **B** | 4h | Trend Breakout Engine "Steady": close beyond the prior 25-bar high/low with EMA 125 trend. First stop 4 ATR, then a 6 ATR trailing stop; exit after 90 bars. |

Each leg risks 1% of equity at its stop. Backtest (Delta data, fees + slippage): last 365 days **+54.5%**, max drawdown −11.3%;
2023 out-of-sample (Binance data) +34.7%. Past results do not guarantee future results.

## Files

| File | What it is |
|---|---|
| `main.py` | Entry point: scheduler loop, CLI, logging, instance lock |
| `engine.py` | Turns strategy signals into orders, reconciles with the exchange, safety rules |
| `executors.py` | `PaperExchange` (dry run) and `DeltaExchange` (live) |
| `delta_client.py` | Delta India REST client (HMAC auth, retries) |
| `BOSChoCH_strategy1/2/3.py` | Strategy versions + backtests (`python BOSChoCH_strategy3.py --update`) |
| `pine/BOSChoCH_strategy1.pine` | TradingView version of strategy 1 |
| `tests/` | Edge-case tests and a candle-by-candle replay dry run |

## Setup

```bash
pip install -r requirements.txt
python -m pytest tests/test_bot.py      # edge-case tests
python tests/replay_dryrun.py 14        # replay the last 14 days through the bot vs the backtest
```

Price history is downloaded to `data/btcusd_15m.csv` on the first run.

## Running

```bash
python main.py                 # DRY RUN (paper money), one cycle per closed 15m candle, runs forever
python main.py --once          # one cycle, then exit — for Windows Task Scheduler / cron every 15 min
python main.py --status        # state + position
python main.py --live          # LIVE trading (asks you to type LIVE; --yes skips the prompt)
python main.py --flatten --live          # close all bot positions and cancel its stops
python main.py --clear-safe-mode --live  # resume after you have checked a safe-mode alert
```

Live mode reads `DELTA_API_KEY` and `DELTA_API_SECRET` from the environment or a local `.env` file
(never commit it). The API key must allow trading (not withdrawals) and must whitelist the IP of the machine running
the bot. Settings are in `config.json` (created with defaults on first run).

## Safety behaviour

* **Stops live on the exchange** — every leg gets its own stop order right after entry; if the stop can't be placed,
  the position is closed immediately.
* **One net position** — both legs share the BTCUSD position. Every cycle the exchange position is compared with
  the legs: a gap explained by a stop fill is corrected, anything else (e.g. a manual trade) turns on **safe mode**
  (no new orders) until you run `--clear-safe-mode`.
* **No chasing** — signals that fired while the bot was offline are skipped (grace: 15 minutes).
* **No double orders** — each candle is processed once; order POSTs are never blindly retried (they are looked up
  by client order id after a timeout).
* **Kill switch** — create a file named `STOP` in this folder: no new entries (open trades keep their stops).
* **Daily loss limit** — no new entries after −5% in a UTC day. Size cap: 5x leverage and 5,000 contracts per leg.
* Corrupted state file, missing candles, API/network errors: logged to `logs/bot.log`, the cycle is skipped,
  the bot never guesses.
