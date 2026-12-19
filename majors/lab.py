"""Candle collector + strategy tester for the "majors" paper bot.

Runs with the bot's own Python (.venv-majors), because it uses Freqtrade:

    python majors/lab.py collect            save the latest Kraken 1h candles
    python majors/lab.py test               collect, then backtest every strategy
    python majors/lab.py test --no-collect  backtest on the candles already saved
    python majors/lab.py use DipBuyer       choose the strategy the bot trades with
    python majors/lab.py current            show the chosen strategy

Why it collects its own candles: Kraken only hands out its latest 720
candles (30 days of 1h candles), so Freqtrade can't download months of
history for it. Saving them every day builds the history up over time.

The test is Freqtrade's own backtester (with Kraken's real fees), run three
times per strategy: on all saved candles, and on the older and newer half
separately. A strategy only counts as working if it made money overall
AND in both halves - one lucky week isn't an edge. Results go to
majors/user_data/lab.json, which the scanner shows in its Telegram digest.
Nothing here ever places a real order.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent            # .../majors
PROJECT = ROOT.parent
CONFIG = ROOT / "config.json"
STRATEGY_PATH = ROOT / "strategies"
USER_DATA = ROOT / "user_data"
LOCAL = USER_DATA / "local.json"                  # your choices; survives "scanner update"
LAB_FILE = USER_DATA / "lab.json"
TIMEFRAME = "1h"
EXCHANGE = "kraken"
STRATEGIES = ("TrendRider", "DipBuyer")
STARTUP_DAYS = 11                                 # the 200-hour average needs ~9 days to warm up
MIN_TRADES = 20


# ------------------------------------------------------------------ settings
def base_config() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def current_strategy() -> str:
    try:
        name = json.loads(LOCAL.read_text(encoding="utf-8")).get("strategy")
    except (OSError, ValueError):
        name = None
    return name if name in STRATEGIES else base_config()["strategy"]


def use_strategy(name: str) -> str:
    match = {s.lower(): s for s in STRATEGIES}.get(name.strip().lower())
    if not match:
        raise SystemExit(f"Unknown strategy {name!r}. Choose one of: {', '.join(STRATEGIES)}")
    USER_DATA.mkdir(parents=True, exist_ok=True)
    try:
        local = json.loads(LOCAL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        local = {}
    local["strategy"] = match
    LOCAL.write_text(json.dumps(local, indent=2) + "\n", encoding="utf-8")
    return match


def datadir() -> Path:
    return USER_DATA / "data" / EXCHANGE


# ------------------------------------------------------------------ candles
def collect(pairs=None, fetch=None, out=print) -> dict[str, int]:
    """Fetch the latest candles for each pair and merge them into the saved
    history. `fetch(pair) -> ccxt-style rows` can be swapped out in tests.
    Returns the number of saved candles per pair."""
    from pandas import concat

    from freqtrade.data.converter import clean_ohlcv_dataframe, ohlcv_to_dataframe
    from freqtrade.data.history import get_datahandler
    from freqtrade.enums import CandleType

    pairs = pairs or base_config()["exchange"]["pair_whitelist"]
    if fetch is None:
        import ccxt
        ex = ccxt.kraken({"enableRateLimit": True})   # ccxt waits between calls itself
        fetch = lambda p: ex.fetch_ohlcv(p, TIMEFRAME, limit=720)  # noqa: E731

    datadir().mkdir(parents=True, exist_ok=True)
    dh = get_datahandler(datadir(), "feather")
    counts = {}
    for pair in pairs:
        try:
            rows = fetch(pair)
        except Exception as exc:                         # one bad pair shouldn't stop the rest
            out(f"  {pair}: couldn't download ({type(exc).__name__}: {exc})")
            continue
        new = ohlcv_to_dataframe(rows, TIMEFRAME, pair, fill_missing=False, drop_incomplete=True)
        old = dh.ohlcv_load(pair, TIMEFRAME, CandleType.SPOT, fill_missing=False, warn_no_data=False)
        merged = new if old.empty else concat([old, new], ignore_index=True)
        merged = clean_ohlcv_dataframe(merged, TIMEFRAME, pair, fill_missing=False, drop_incomplete=False)
        dh.ohlcv_store(pair, TIMEFRAME, merged, CandleType.SPOT)
        counts[pair] = len(merged)
    if counts:
        days = min(counts.values()) / 24
        out(f"Saved candles for {len(counts)} pairs (shortest history: {days:.0f} days).")
    return counts


def data_range(pairs=None) -> tuple[datetime, datetime] | None:
    """The time span every pair has candles for."""
    from freqtrade.data.history import get_datahandler
    from freqtrade.enums import CandleType

    pairs = pairs or base_config()["exchange"]["pair_whitelist"]
    dh = get_datahandler(datadir(), "feather")
    starts, ends = [], []
    for pair in pairs:
        lo, hi, n = dh.ohlcv_data_min_max(pair, TIMEFRAME, CandleType.SPOT)
        if n:
            starts.append(lo)
            ends.append(hi)
    if not starts:
        return None
    return min(starts), max(ends)


def test_windows(start: datetime, end: datetime) -> dict[str, tuple[datetime, datetime]] | None:
    """Full test window (after the warm-up candles) plus its older/newer halves."""
    first = (start + timedelta(days=STARTUP_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)
    last = end.replace(hour=0, minute=0, second=0, microsecond=0)
    if (last - first).days < 4:
        return None
    mid = first + (last - first) / 2
    mid = mid.replace(hour=0, minute=0, second=0, microsecond=0)
    return {"full": (first, last), "older": (first, mid), "newer": (mid, last)}


def _tr(a: datetime, b: datetime) -> str:
    return f"{a:%Y%m%d}-{b:%Y%m%d}"


# ------------------------------------------------------------------ backtests
def run_backtest(strategies, timerange: str, outdir: Path) -> dict[str, dict]:
    """Run Freqtrade's backtester; return its per-strategy stats."""
    from freqtrade.data.btanalysis import load_backtest_stats

    outdir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "freqtrade", "backtesting",
           "--config", str(CONFIG)]
    if LOCAL.exists():
        cmd += ["--config", str(LOCAL)]
    cmd += ["--userdir", str(USER_DATA), "--strategy-path", str(STRATEGY_PATH),
            "--datadir", str(datadir()), "--timeframe", TIMEFRAME,
            "--strategy-list", *strategies, "--timerange", timerange,
            "--backtest-directory", str(outdir), "--export", "trades", "--cache", "none"]
    proc = subprocess.run(cmd, cwd=PROJECT, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout).strip().splitlines()[-15:])
        raise RuntimeError(f"Freqtrade backtesting failed:\n{tail}")
    stats = load_backtest_stats(outdir)
    return {name: stats["strategy"][name] for name in strategies if name in stats.get("strategy", {})}


def summarize(s: dict | None) -> dict | None:
    if not s:
        return None
    return {
        "trades": int(s.get("total_trades", 0)),
        "profit_pct": round(float(s.get("profit_total", 0.0)) * 100, 2),
        "profit_usd": round(float(s.get("profit_total_abs", 0.0)), 2),
        "win_pct": round(float(s.get("winrate", 0.0)) * 100, 1),
        "profit_factor": round(float(s.get("profit_factor", 0.0) or 0.0), 2),
        "max_dd_pct": round(float(s.get("max_drawdown_account", 0.0)) * 100, 2),
        "market_change_pct": round(float(s.get("market_change", 0.0) or 0.0) * 100, 2),
    }


def verdict(full: dict | None, halves: list, days: float, min_trades: int = MIN_TRADES) -> str:
    """Plain-English grade for one strategy (same words as the memecoin lab)."""
    if not full or full["trades"] < min_trades:
        return "TOO FEW TRADES"
    p, pf = full["profit_pct"], full["profit_factor"]
    hp = [h["profit_pct"] for h in halves if h and h["trades"] > 0]
    if p <= 0 and pf < 1:
        return "LOSING"
    if p > 0 and pf >= 1.2 and len(hp) == 2 and all(x > 0 for x in hp):
        return "PROVEN" if days >= 60 and full["trades"] >= 2 * min_trades else "PROMISING"
    return "UNCLEAR"


def pick_best(results: dict) -> str | None:
    good = [(r["full"]["profit_pct"], name) for name, r in results.items()
            if r["verdict"] in ("PROVEN", "PROMISING")]
    return max(good)[1] if good else None


def run_lab(do_collect: bool = True, out=print, backtest=run_backtest) -> dict:
    if do_collect:
        collect(out=out)
    rng = data_range()
    current = current_strategy()
    report = {"ran_at": time.time(), "current": current, "results": {}, "best": None,
              "days": 0.0, "note": ""}
    if rng is None:
        report["note"] = "no candles saved yet"
    else:
        windows = test_windows(*rng)
        if windows is None:
            report["note"] = f"need at least {STARTUP_DAYS + 4} days of candles (have {(rng[1] - rng[0]).days})"
        else:
            a, b = windows["full"]
            report.update(days=round((b - a).total_seconds() / 86400, 1),
                          data_from=a.isoformat(), data_to=b.isoformat())
            outdir = USER_DATA / "backtest_results"
            runs = {k: backtest(STRATEGIES, _tr(*w), outdir) for k, w in windows.items()}
            for name in STRATEGIES:
                full = summarize(runs["full"].get(name))
                halves = [summarize(runs["older"].get(name)), summarize(runs["newer"].get(name))]
                report["results"][name] = {"full": full, "halves": halves,
                                           "verdict": verdict(full, halves, report["days"])}
            report["best"] = pick_best(report["results"])
    USER_DATA.mkdir(parents=True, exist_ok=True)
    LAB_FILE.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print_report(report, out)
    return report


def print_report(report: dict, out=print) -> None:
    out("")
    out("MAJORS LAB - backtests of each strategy on the saved Kraken candles (paper only)")
    if report.get("note"):
        out(f"Not tested yet: {report['note']}. Run again in a few days.")
        return
    out(f"Tested {report['days']:g} days ({report['data_from'][:10]} to {report['data_to'][:10]}); "
        f"older/newer half shown separately.")
    out(f"{'Strategy':<14}{'Verdict':<16}{'Trades':>7}{'Profit':>9}{'Win%':>7}{'PF':>6}"
        f"{'MaxDD':>8}{'Older':>9}{'Newer':>9}{'Hold':>9}")
    for name, r in report["results"].items():
        f = r["full"] or {"trades": 0, "profit_pct": 0, "win_pct": 0, "profit_factor": 0,
                          "max_dd_pct": 0, "market_change_pct": 0}
        h = [x["profit_pct"] if x else 0.0 for x in r["halves"]]
        mark = " *" if name == report["current"] else ""
        out(f"{name + mark:<14}{r['verdict']:<16}{f['trades']:>7}{f['profit_pct']:>+8.1f}%"
            f"{f['win_pct']:>6.0f}%{f['profit_factor']:>6.2f}{-f['max_dd_pct']:>+7.1f}%"
            f"{h[0]:>+8.1f}%{h[1]:>+8.1f}%{f['market_change_pct']:>+8.1f}%")
    out("* = the strategy the bot trades with now.  PF = profit factor (wins $ / losses $).")
    out("Hold = what simply holding all the coins did over the same time.")
    best = report.get("best")
    if best and best != report["current"]:
        out(f"Best-tested strategy is {best}. To switch: scanner majors-use {best}")
    elif not best:
        out("No strategy has shown an edge yet - keep paper trading and test again later.")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="majors-lab", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("collect")
    t = sub.add_parser("test")
    t.add_argument("--no-collect", action="store_true")
    u = sub.add_parser("use")
    u.add_argument("name")
    sub.add_parser("current")
    a = ap.parse_args(argv)
    if a.cmd == "collect":
        collect()
    elif a.cmd == "test":
        try:
            run_lab(do_collect=not a.no_collect)
        except RuntimeError as exc:
            print(exc)
            return 1
    elif a.cmd == "use":
        print(f"The majors bot will trade with {use_strategy(a.name)} after its next restart.")
    elif a.cmd == "current":
        print(current_strategy())
    return 0


if __name__ == "__main__":
    sys.exit(main())
