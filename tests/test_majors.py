"""Phase 2: the Freqtrade "majors" paper bot - the scanner's reader, the
digest lines, the strategy tester's grading, and (when Freqtrade is
installed) the strategies themselves."""
from __future__ import annotations

import importlib.util
import json
import math
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from scanner import majors as majors_mod
from scanner.config import ConfigError, load_config
from scanner.majors import MajorsBot

from test_phase1 import ROOT
from test_summaries import Recorder, build, cfg, no_sleep, noon_today  # noqa: F401 (fixtures)

LAB_PATH = ROOT / "majors" / "lab.py"


def load_lab():
    spec = importlib.util.spec_from_file_location("majors_lab", LAB_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- fake Freqtrade API
def api_file(tmp_path, password="pw"):
    p = tmp_path / "api.json"
    p.write_text(json.dumps({"api_server": {"listen_ip_address": "127.0.0.1", "listen_port": 8080,
                                            "username": "scanner", "password": password}}))
    return p


def fake_api(now, dry_run=True, seen=None):
    noon_ms = int(now * 1000)
    yesterday_ms = noon_ms - 30 * 3600 * 1000
    trades = [
        {"pair": "ETH/USD", "is_open": False, "close_timestamp": noon_ms - 3600_000,
         "close_profit_abs": 0.80, "close_profit": 0.048, "exit_reason": "trailing_stop_loss"},
        {"pair": "SOL/USD", "is_open": False, "close_timestamp": noon_ms - 1800_000,
         "close_profit_abs": -0.30, "close_profit": -0.018, "exit_reason": "trend_break"},
        {"pair": "BTC/USD", "is_open": False, "close_timestamp": yesterday_ms,
         "close_profit_abs": 1.10, "close_profit": 0.066, "exit_reason": "roi"},
    ]
    responses = {
        "/api/v1/show_config": {"dry_run": dry_run, "strategy": "TrendRider", "exchange": "kraken",
                                "state": "running", "max_open_trades": 3.0},
        "/api/v1/profit": {"profit_all_coin": 2.0, "profit_closed_coin": 1.6, "closed_trade_count": 3,
                           "winning_trades": 2, "losing_trades": 1, "profit_factor": 6.33,
                           "max_drawdown": 0.012},
        "/api/v1/balance": {"total": 52.0, "starting_capital": 49.5},
        "/api/v1/status": [{"pair": "LINK/USD", "open_timestamp": noon_ms - 600_000,
                            "stake_amount": 16.5, "profit_pct": 1.2}],
        "/api/v1/trades": {"trades": trades, "trades_count": 3},
    }

    def handler(request):
        if seen is not None:
            seen.append(request)
        if request.headers.get("authorization") != httpx.BasicAuth("scanner", "pw")._auth_header:
            return httpx.Response(401, json={"detail": "Unauthorized"})
        return httpx.Response(200, json=responses[request.url.path])
    return httpx.MockTransport(handler)


def test_not_installed_means_no_lines(cfg, tmp_path):
    bot = MajorsBot(cfg, api_file=tmp_path / "missing.json", lab_file=tmp_path / "lab.json")
    assert bot.lines(noon_today()) == []


def test_digest_lines_from_api(cfg, tmp_path):
    now = noon_today()
    seen = []
    bot = MajorsBot(cfg, api_file=api_file(tmp_path), lab_file=tmp_path / "lab.json",
                    transport=fake_api(now, seen=seen))
    lines = bot.lines(now)
    text = "\n".join(lines)
    assert "paper · TrendRider · Kraken" in text
    assert "Balance $52.00 (+4.0%)" in text            # start = 52 - 2 = $50, not Freqtrade's 49.50
    assert "today +$0.50" in text                       # yesterday's BTC trade isn't today
    assert "open 1/3 · 3 closed (67% wins)" in text
    assert "NOT in paper mode" not in text
    assert all(str(r.url).startswith("http://127.0.0.1:8080/api/v1/") for r in seen)
    assert all(r.method == "GET" for r in seen)         # read-only

    daily = "\n".join(bot.lines(now, daily=True))
    assert "Today +$0.50 over 2 closed trades (1 wins)" in daily


def test_live_mode_is_flagged(cfg, tmp_path):
    now = noon_today()
    bot = MajorsBot(cfg, api_file=api_file(tmp_path), lab_file=tmp_path / "lab.json",
                    transport=fake_api(now, dry_run=False))
    assert "NOT in paper mode" in bot.lines(now)[0]


def test_bad_login_and_down_bot(cfg, tmp_path):
    now = noon_today()
    bad = MajorsBot(cfg, api_file=api_file(tmp_path, password="wrong"), lab_file=tmp_path / "x",
                    transport=fake_api(now))
    assert "login was refused" in bad.lines(now)[0]

    def down(request):
        raise httpx.ConnectError("refused")
    off = MajorsBot(cfg, api_file=api_file(tmp_path), lab_file=tmp_path / "x",
                    transport=httpx.MockTransport(down))
    assert "isn't answering" in off.lines(now)[0]

    (tmp_path / "broken.json").write_text("{")
    assert "missing or damaged" in MajorsBot(cfg, api_file=tmp_path / "broken.json",
                                             lab_file=tmp_path / "x").lines(now)[0]


def test_lab_line(cfg, tmp_path):
    lab = tmp_path / "lab.json"
    lab.write_text(json.dumps({"ran_at": noon_today(), "days": 34, "current": "TrendRider", "note": "",
                               "results": {"TrendRider": {"verdict": "LOSING", "full": {
                                   "profit_pct": -2.8, "market_change_pct": 2.4}, "halves": []},
                                   "DipBuyer": {"verdict": "TOO FEW TRADES", "full": {
                                       "profit_pct": 0.5, "market_change_pct": 2.4}, "halves": []}}}))
    line = MajorsBot(cfg, api_file=tmp_path / "none", lab_file=lab).lab_line()
    assert "34 days" in line and "TrendRider LOSING -2.8%" in line and "holding +2.4%" in line
    lab.write_text(json.dumps({"ran_at": noon_today(), "note": "no candles saved yet"}))
    assert "not tested yet - no candles saved yet" in MajorsBot(cfg, lab_file=lab).lab_line()


def test_digest_and_end_of_day_include_majors(cfg, tmp_path, monkeypatch):
    now = noon_today()
    monkeypatch.setattr(majors_mod, "API_FILE", api_file(tmp_path))
    monkeypatch.setattr(majors_mod, "LAB_FILE", tmp_path / "lab.json")
    real_init = MajorsBot.__init__

    def init(self, c, api_file=None, lab_file=None, transport=None):
        real_init(self, c, api_file, lab_file, transport or fake_api(now))
    monkeypatch.setattr(MajorsBot, "__init__", init)
    rec = Recorder()
    s, _ = build(cfg, tmp_path, rec)
    assert "Majors bot" in s.digest_text([], now)
    cfg.majors.in_digest = False
    assert "Majors bot" not in s.digest_text([], now)

    cfg.summaries.pnl_daily_time = "21:00"
    evening = datetime.fromtimestamp(now).replace(hour=21, minute=5).timestamp()
    s.maybe_send([], evening)
    texts = [c[2].decode("utf-8", "replace") for c in rec.calls]
    assert any("Majors bot - end of day" in t for t in texts)


def test_majors_settings(tmp_path):
    c = load_config(ROOT / "config.yaml", env_path=ROOT / "none.env")
    assert c.majors.enabled and c.majors.in_digest and c.majors.in_daily
    text = (ROOT / "config.yaml").read_text().replace("  timeout_seconds: 5\n", "  timeout_seconds: 0\n")
    bad = tmp_path / "c.yaml"
    bad.write_text(text)
    with pytest.raises(ConfigError, match="majors.timeout_seconds"):
        load_config(bad, env_path=ROOT / "none.env")


# ---------------------------------------------------------------- the tester's grading (no Freqtrade needed)
def r(trades, pct, pf=1.5):
    return {"trades": trades, "profit_pct": pct, "profit_factor": pf}


def test_verdicts():
    lab = load_lab()
    assert lab.verdict(r(5, 9.0), [r(2, 4), r(3, 5)], 30) == "TOO FEW TRADES"
    assert lab.verdict(r(30, -4.0, 0.7), [r(15, -2), r(15, -2)], 30) == "LOSING"
    assert lab.verdict(r(30, 6.0), [r(15, 4), r(15, 2)], 30) == "PROMISING"
    assert lab.verdict(r(45, 6.0), [r(20, 4), r(25, 2)], 90) == "PROVEN"
    assert lab.verdict(r(30, 6.0), [r(15, 9), r(15, -3)], 30) == "UNCLEAR"   # one half lost
    assert lab.verdict(r(30, 6.0, 1.05), [r(15, 4), r(15, 2)], 30) == "UNCLEAR"  # too thin
    res = {"A": {"verdict": "PROMISING", "full": r(30, 3)}, "B": {"verdict": "PROVEN", "full": r(40, 5)},
           "C": {"verdict": "UNCLEAR", "full": r(40, 9)}}
    assert lab.pick_best(res) == "B"
    assert lab.pick_best({"C": res["C"]}) is None


def test_test_windows():
    lab = load_lab()
    start = datetime(2026, 11, 1, 5, tzinfo=timezone.utc)
    assert lab.test_windows(start, start + timedelta(days=12)) is None     # warm-up eats it all
    w = lab.test_windows(start, start + timedelta(days=31))
    a, b = w["full"]
    assert a == datetime(2026, 11, 12, tzinfo=timezone.utc) and b == datetime(2026, 12, 2, tzinfo=timezone.utc)
    assert w["older"][0] == a and w["newer"][1] == b and w["older"][1] == w["newer"][0]


def test_use_strategy(tmp_path, monkeypatch):
    lab = load_lab()
    monkeypatch.setattr(lab, "USER_DATA", tmp_path)
    monkeypatch.setattr(lab, "LOCAL", tmp_path / "local.json")
    assert lab.current_strategy() == "TrendRider"                          # from config.json
    assert lab.use_strategy("dipbuyer") == "DipBuyer"
    assert lab.current_strategy() == "DipBuyer"
    with pytest.raises(SystemExit):
        lab.use_strategy("YoloBot")


def test_freqtrade_config_is_paper_only():
    c = json.loads((ROOT / "majors" / "config.json").read_text())
    assert c["dry_run"] is True
    assert c["exchange"]["key"] == "" and c["exchange"]["secret"] == ""
    assert "api_server" not in c                         # its login lives in user_data/api.json
    assert c["telegram"]["enabled"] is False
    assert c["trading_mode"] == "spot" and c["force_entry_enable"] is False
    unit = (ROOT / "deploy" / "crypto-majors.service").read_text()
    assert "trade --dry-run" in unit


def test_lab_without_candles(tmp_path, monkeypatch):
    pytest.importorskip("freqtrade")
    lab = load_lab()
    for name, val in (("USER_DATA", tmp_path), ("LOCAL", tmp_path / "local.json"),
                      ("LAB_FILE", tmp_path / "lab.json")):
        monkeypatch.setattr(lab, name, val)
    out = []
    rep = lab.run_lab(do_collect=False, out=out.append, backtest=lambda *a: pytest.fail("no backtest"))
    assert rep["note"] == "no candles saved yet"
    assert json.loads((tmp_path / "lab.json").read_text())["note"]


# ---------------------------------------------------------------- strategies (only where Freqtrade is installed)
def candles(n=900, seed=1):
    import numpy as np
    import pandas as pd
    rng = np.random.default_rng(seed)
    p, rows = 100.0, []
    t0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
    for i in range(n):
        o = p
        c = p * math.exp(0.0008 * math.sin(i / 120) + rng.normal(0, 0.009))
        rows.append({"date": t0 + timedelta(hours=i), "open": o, "high": max(o, c) * 1.003,
                     "low": min(o, c) * 0.997, "close": c, "volume": float(rng.uniform(50, 150))})
        p = c
    return pd.DataFrame(rows)


def signals(strategy_cls, df):
    s = strategy_cls.__new__(strategy_cls)              # no config needed for the populate_* calls
    meta = {"pair": "BTC/USD"}
    df = s.populate_indicators(df.copy(), meta)
    df = s.populate_entry_trend(df, meta)
    return s.populate_exit_trend(df, meta)


def test_strategies_never_look_ahead():
    pytest.importorskip("freqtrade")
    import sys
    sys.path.insert(0, str(ROOT / "majors" / "strategies"))
    try:
        from majors_strategies import DipBuyer, TrendRider
    finally:
        sys.path.pop(0)
    full = candles()
    for cls in (TrendRider, DipBuyer):
        whole = signals(cls, full)
        assert whole.get("enter_long", 0).fillna(0).sum() > 0, f"{cls.__name__} never buys"
        for cut in (400, 650, 899):
            part = signals(cls, full.iloc[:cut])
            cols = ["ema50", "ema200", "rsi", "high20", "bb_low", "enter_long", "exit_long"]
            a = whole.iloc[:cut][cols].fillna(-1).reset_index(drop=True)
            b = part[cols].fillna(-1).reset_index(drop=True)
            # Adding later candles must not change any earlier value or signal.
            assert (a - b).abs().max().max() < 1e-9, f"{cls.__name__} peeks ahead at cut {cut}"


def test_collect_merges_history(tmp_path, monkeypatch):
    pytest.importorskip("freqtrade")
    lab = load_lab()
    monkeypatch.setattr(lab, "USER_DATA", tmp_path)
    df = candles(1000)
    rows = [[int(r.date.timestamp() * 1000), r.open, r.high, r.low, r.close, r.volume]
            for r in df.itertuples()]
    lab.collect(pairs=["BTC/USD"], fetch=lambda p: rows[:720], out=lambda *_: None)
    got = lab.collect(pairs=["BTC/USD"], fetch=lambda p: rows[280:], out=lambda *_: None)
    assert got["BTC/USD"] == 999                         # newest candle is still forming -> dropped
    lo, hi = lab.data_range(["BTC/USD"])
    assert (hi - lo) == timedelta(hours=998)

    def boom(p):
        raise RuntimeError("network down")
    msgs = []
    assert lab.collect(pairs=["ETH/USD"], fetch=boom, out=msgs.append) == {}
    assert "couldn't download" in msgs[0]
