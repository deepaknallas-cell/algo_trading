"""BOSChoCH_strategy4 trading bot for Delta Exchange India (BTCUSD perpetual).

  python main.py                     dry run (paper), runs forever, one cycle per closed 15m candle
  python main.py --once              one cycle and exit (for Task Scheduler / cron every 15 minutes)
  python main.py --v3 --live         LIVE trading, strategy 3 only (needs DELTA_API_KEY / DELTA_API_SECRET in env or .env)
  python main.py --status            show open trades, closed trades, PnL and analytics (works while the bot runs)
  python main.py --flatten           close everything the bot holds and cancel its stops
  python main.py --clear-safe-mode

Strategy 4 is the default and PAPER ONLY. Add --v3 to any command for strategy 3 (paper, or live with --live).
Each strategy has its own state, trades, log and data files, so both can run at the same time.

Stop trading at any time: create a file named STOP in this folder (no new entries; exits and stops still work).
"""
import argparse
import json
import logging
import logging.handlers
import os
import shutil
import sys
import time
import traceback

import pandas as pd

import BOSChoCH_strategy1 as S1
import report
from BOSChoCH_strategy4 import RISK4
from delta_client import DeltaClient, DeltaError
from engine import LEGS, LEGS_V4, Bot, SafeMode
from executors import DeltaExchange, PaperExchange

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CFG = {
    "base_url": "https://api.india.delta.exchange",
    "symbol": "BTCUSD",
    "risk_per_leg": 0.01,            # strategy 3: equity risked at each leg's stop
    "risk_per_leg_v4": round(RISK4, 5),  # strategy 4: 3 legs, the same 2% in total
    "max_leverage": 5.0,             # cap per leg (notional / equity)
    "max_contracts_per_leg": 5000,   # hard cap (5000 contracts = 5 BTC)
    "exchange_leverage": 10,         # margin setting on Delta; real exposure is set by the sizing above
    "daily_loss_limit": 0.05,        # no NEW entries after -5% in a UTC day
    "entry_grace_minutes": 15,       # still take a signal up to one candle late
    "candle_delay_seconds": 15,      # wait after the 15m close for the candle to be published
    "candle_wait_max_seconds": 180,  # give up on a candle after this
    "paper_balance": 10000.0,
    "kill_file": "STOP",
}
log = logging.getLogger("main")


def load_config():
    path = os.path.join(HERE, "config.json")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CFG, f, indent=2)
    with open(path, encoding="utf-8") as f:
        cfg = {**DEFAULT_CFG, **json.load(f)}
    cfg["kill_file"] = os.path.join(HERE, cfg["kill_file"])
    for k in ("risk_per_leg", "risk_per_leg_v4"):
        assert 0 < cfg[k] <= 0.05, f"{k} must be in (0, 5%]"
    assert 0 < cfg["max_leverage"] <= 10, "max_leverage must be in (0, 10]"
    return cfg


def load_keys():
    env = {}
    p = os.path.join(HERE, ".env")
    if os.path.exists(p):
        for ln in open(p, encoding="utf-8"):
            if "=" in ln and not ln.lstrip().startswith("#"):
                k, v = ln.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    key = os.environ.get("DELTA_API_KEY") or env.get("DELTA_API_KEY")
    sec = os.environ.get("DELTA_API_SECRET") or env.get("DELTA_API_SECRET")
    return key, sec


def setup_logging(name="bot.log"):
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(os.path.join(HERE, "logs", name), maxBytes=5_000_000,
                                              backupCount=5, encoding="utf-8")
    sh = logging.StreamHandler(sys.stdout)
    for h in (fh, sh):
        h.setFormatter(fmt)
    logging.basicConfig(level=logging.INFO, handlers=[fh, sh])
    logging.Formatter.converter = time.gmtime                       # log in UTC like the candles


class InstanceLock:
    """One bot per mode. Uses an OS file lock, so a crashed bot never leaves a stale lock behind."""

    def __init__(self, path):
        self.f = open(path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit(f"another bot instance is already running ({path})")


def closed_candles(cfg):
    """Update data/btcusd_15m.csv and return closed 15m candles; None if the latest one isn't published yet."""
    deadline = time.time() + cfg["candle_wait_max_seconds"]
    while True:
        try:
            S1.update_data()
        except Exception as e:
            log.warning("candle update failed: %s", e)
        df = S1.load()
        expected = pd.Timestamp((int(time.time()) // 900) * 900 - 900, unit="s", tz="UTC")
        if df.index[-1] >= expected:
            df = df[~df.index.duplicated()].sort_index()
            bad = df[(df.high < df.low) | (df.close <= 0) | df.isna().any(axis=1)]
            if len(bad):
                log.warning("dropping %d malformed candles", len(bad))
                df = df.drop(bad.index)
            return df
        if time.time() > deadline:
            log.error("candle %s not published after %ss - skipping this cycle", expected, cfg["candle_wait_max_seconds"])
            return None
        time.sleep(10)


def make_bot(args, cfg):
    mode = "live" if args.live else "paper"
    sfx = "" if args.v3 else "_v4"
    if args.live:
        key, sec = load_keys()
        if not (key and sec):
            raise SystemExit("LIVE mode needs DELTA_API_KEY and DELTA_API_SECRET (environment or .env file)")
        trading = not (args.status or args.clear_safe_mode)            # read-only commands never change settings
        ex = DeltaExchange(DeltaClient(cfg["base_url"], key, sec), cfg["symbol"],
                           cfg["exchange_leverage"] if trading else None)
    else:
        ex = PaperExchange(cfg["paper_balance"])
    bot = Bot(ex, cfg, os.path.join(HERE, f"state_{mode}{sfx}.json"), os.path.join(HERE, f"bot_trades_{mode}{sfx}.csv"), mode,
              LEGS if args.v3 else LEGS_V4)
    if not args.live:
        ex.load(bot.state.get("paper"))
    return bot, mode


def feed_paper(bot, df):
    """Paper exchange: replay candles closed since the last cycle so its stop orders can trigger."""
    if not isinstance(bot.ex, PaperExchange):
        return
    last = bot.state.get("paper_last_candle")
    new = df[df.index > pd.Timestamp(last)] if last else df.tail(1)
    for o, h, l, c in new[["open", "high", "low", "close"]].itertuples(index=False):
        bot.ex.on_candle(o, h, l, c)
    bot.state["paper_last_candle"] = str(df.index[-1])


def status_text(bot, cfg, price=None):
    now = getattr(bot, "now", None) or pd.Timestamp(bot.state["last_decision"] or pd.Timestamp.now("UTC"))
    paper = isinstance(bot.ex, PaperExchange)
    if price is None:                                                  # --status: paper uses the last candle it has seen
        price = (bot.ex.last or float(S1.load().close.iloc[-1])) if paper else float(bot.ex.c.ticker(cfg["symbol"])["mark_price"])
    return report.build(bot, price, now, cfg["paper_balance"] if paper else None)


def run_cycle(bot, cfg):
    df = closed_candles(cfg)
    if df is None:
        return
    feed_paper(bot, df)
    bot.cycle(df)
    bot.save()
    log.info("status\n%s", status_text(bot, cfg, float(df.close.iloc[-1])))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--yes", action="store_true", help="skip the live confirmation prompt")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--flatten", action="store_true")
    ap.add_argument("--clear-safe-mode", action="store_true")
    ap.add_argument("--v3", action="store_true", help="run strategy 3 instead of strategy 4")
    args = ap.parse_args()
    if args.live and not args.v3:
        raise SystemExit("strategy 4 is paper only; for live trading with strategy 3 use --v3 --live")
    setup_logging("bot.log" if args.v3 else "bot_v4.log")
    cfg = load_config()
    if not args.v3:
        cfg["risk_per_leg"] = cfg["risk_per_leg_v4"]
        v3_data, S1.DATA = S1.DATA, S1.DATA.replace(".csv", "_v4.csv")   # two bots must not write one file
        if os.path.exists(v3_data) and not os.path.exists(S1.DATA):
            shutil.copyfile(v3_data, S1.DATA)
    mode = "live" if args.live else "paper"
    _lock = None if args.status else InstanceLock(                  # --status only reads, so it works while the bot runs
        os.path.join(HERE, f".bot_{mode}{'' if args.v3 else '_v4'}.lock"))
    try:
        bot, mode = make_bot(args, cfg)
    except SafeMode as e:
        raise SystemExit(f"SAFE MODE: {e}")
    except DeltaError as e:
        raise SystemExit(f"exchange error at startup: {e}")

    if args.status:
        try:
            print(status_text(bot, cfg))
            print(f"exchange position: {bot.ex.position()} contracts, equity {bot.ex.balance():.2f}")
        except DeltaError as e:
            raise SystemExit(f"exchange error: {e}")
        return
    if args.clear_safe_mode:
        bot.state.update(safe_mode=False, safe_reason="")
        bot.save(); log.info("safe mode cleared"); return
    if args.flatten:
        bot.flatten(); bot.save(); return
    if args.live and not args.yes:
        if input(f"LIVE trading {cfg['symbol']} on Delta with {cfg['risk_per_leg']:.1%} risk per leg. Type LIVE: ") != "LIVE":
            raise SystemExit("aborted")

    log.info("bot started: strategy %d mode=%s symbol=%s risk/leg=%.2f%% %s", 3 if args.v3 else 4, mode, cfg["symbol"], 100 * cfg["risk_per_leg"],
             "(single cycle)" if args.once else "")
    fails = 0
    while True:
        try:
            run_cycle(bot, cfg)
            fails = 0
        except KeyboardInterrupt:
            bot.save(); log.info("stopped by user"); return
        except Exception:
            fails += 1
            log.error("cycle failed (%d in a row):\n%s", fails, traceback.format_exc())
            try:
                bot.save()
            except Exception:
                log.error("could not save state:\n%s", traceback.format_exc())
        if args.once:
            return
        nxt = (int(time.time()) // 900 + 1) * 900 + cfg["candle_delay_seconds"]
        try:
            log.info("next check at %s UTC", time.strftime("%H:%M:%S", time.gmtime(nxt)))
            while time.time() < nxt:
                time.sleep(min(5, max(0.0, nxt - time.time())))
        except KeyboardInterrupt:
            bot.save(); log.info("stopped by user"); return


if __name__ == "__main__":
    main()
