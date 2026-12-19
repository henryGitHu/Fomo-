"""Strategy lab: replaying saved data, honest scoring, walk-forward, and the live
entry/exit modes it can switch on (pullback / confirm entries, volatility stops)."""
from __future__ import annotations

import json
import time

import pytest
from rich.console import Console

from scanner import lab as lab_mod
from scanner.config import ConfigError, load_config
from scanner.lab import (LOSING, PROVEN, Lab, Variant, entry_step, exit_levels, stats_for,
                         typical_move, Trade)
from scanner.storage import Storage
from scanner.strategy import HIT_SL, Strategy
from scanner.tracker import Tracker

from test_phase1 import ROOT
from test_phase3 import CHAT, TOKEN, hot_snap, make_row, passed
from test_strategy import Sent, noon

M = 60


@pytest.fixture
def cfg():
    c = load_config(ROOT / "config.yaml", env_path=ROOT / "none.env")
    c.secrets = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT}
    c.timemachine.enabled = False
    c.learning.enabled = False
    c.lab.min_trades = 10
    assert c.lab.enabled and c.lab.mode == "auto"
    return c


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("scanner.http.time.sleep", lambda s: None)


# A token that spikes, dips 3.5% from its high, drops to the 5% stop of a
# buyer who chased it, then rallies 7% and goes flat.
RALLY = [(0, 1.00, True), (1.5, 1.02, True), (3, 0.985, False), (4.5, 0.95, False),
         (10, 1.07, False), (12, 1.07, False)]
# Same start, but it just keeps falling.
DUMP = [(0, 1.00, True), (1.5, 1.02, True), (3, 0.985, False), (4.5, 0.95, False),
        (10, 0.85, False), (12, 0.80, False)]


def add_token(storage, t0, addr, path, flat):
    """Snapshots every 90 s: the path above, then flat for 4.6 hours."""
    storage.save_safety("Solana", addr, passed(now=t0 - 600))
    pts = list(path) + [(m, flat, False) for m in [12 + 1.5 * k for k in range(1, 186)]]
    snaps = []
    for m, price, hot in pts:
        kw = {} if hot else dict(volume_m5=100, price_change_m5=0, price_change_h1=0,
                                 buys_m5=50, sells_m5=50)
        snaps.append(hot_snap(ts=t0 + m * M, token_address=addr, price_usd=price,
                              pair_created_at=t0 - 3 * 86400, **kw))
    storage.add_snapshots(snaps)


def seeded(tmp_path, n=40, kind=RALLY, flat=1.07, now=None):
    storage = Storage(tmp_path / "lab.db")
    now = now or time.time()
    for i in range(n):
        add_token(storage, now - 13 * 86400 + i * 7 * 3600, f"Tok{i}", kind, flat)
    storage.commit()
    return storage, now


def result(state, threshold, entry, exit_):
    return next(r for r in state["results"] if r["variant"] == {"threshold": threshold, "entry": entry,
                                                                  "exit": exit_})


# ------------------------------------------------------------------ shared rules

def test_entry_rules(cfg):
    assert entry_step(cfg, "pullback", 0, 1.0, 1.02, 90, 1.01) == ("wait", 1.02)
    assert entry_step(cfg, "pullback", 0, 1.0, 1.02, 180, 0.985) == ("fill", 0.985)
    assert entry_step(cfg, "pullback", 0, 1.0, 1.02, 180, 0.80)[0] == "drop"      # falling knife
    assert entry_step(cfg, "pullback", 0, 1.0, 1.0, 25 * M, 0.96)[0] == "drop"    # too late
    assert entry_step(cfg, "confirm", 0, 1.0, 1.0, 60, 1.05)[0] == "wait"         # too early
    assert entry_step(cfg, "confirm", 0, 1.0, 1.0, 4 * M, 1.01) == ("fill", 1.01)
    assert entry_step(cfg, "confirm", 0, 1.0, 1.0, 4 * M, 0.99)[0] == "wait"


def test_volatility_exits(cfg):
    assert exit_levels(cfg, "fixed", "LOW", 3.0)[:2] == (8, 5)
    tp, sl, how = exit_levels(cfg, "volatility", "LOW", 3.0)
    assert sl == 7.5 and tp == 12.0 and "3.0%" in how
    assert exit_levels(cfg, "volatility", "LOW", 20.0)[:2] == (24.0, 15)          # capped
    assert exit_levels(cfg, "volatility", "MEDIUM", None)[:2] == (15, 7)          # no data: fixed


def test_typical_move():
    series = [(k * 90, 1.005 ** k) for k in range(30)]               # +0.5% every 90 s
    assert typical_move(series, 29 * 90) == pytest.approx(2.0, abs=0.1)   # = ~2% per 5-6 minutes
    assert typical_move(series[:3], 2 * 90) is None


def test_stats_and_verdicts():
    edges = [0, 100, 200, 300, 400]
    good = [Trade("t", 10 + i * 10, 5.0 + (i % 3), "TP") for i in range(39)]
    st = stats_for(good, edges, 10, 30)
    assert st.verdict == PROVEN and st.lo > 0 and st.folds_positive == 4 and st.profit_factor is None
    bad = [Trade("t", 10 + i * 10, -6.0 + (i % 2), "SL") for i in range(39)]
    st = stats_for(bad, edges, 10, 30)
    assert st.verdict == LOSING and st.max_drawdown_usd > 20
    assert stats_for(good[:5], edges, 10, 30).verdict == "TOO FEW TRADES"


# ------------------------------------------------------------------ the lab on saved data

def test_lab_finds_that_waiting_for_a_pullback_works(cfg, tmp_path):
    storage, now = seeded(tmp_path)
    sent = Sent()
    from scanner.alerts import AlertSender
    lab = Lab(cfg, storage)
    state = None
    while state is None:                                  # catches up in chunks, then runs
        state = lab.maybe_run(now, AlertSender(cfg, sent.http(), False))
    assert state["signals"] >= 40 and state["tokens"] == 40
    chase = result(state, 78.0, "now", "fixed")
    dip = result(state, 78.0, "pullback", "fixed")
    confirm = result(state, 78.0, "confirm", "fixed")
    assert chase["n"] == 40 and chase["avg"] < -5 and chase["verdict"] == LOSING
    assert dip["n"] == 40 and dip["avg"] > 6 and dip["verdict"] == PROVEN
    assert confirm["avg"] < 0
    assert result(state, 70.0, "now", "fixed")["n"] == 40      # tested even below the minimum
    wf = state["walk_forward"]
    assert wf["n"] > 0 and wf["avg"] > 0
    # Auto mode switched the live setup, never below the 78 minimum.
    live = Lab(cfg, storage).live_variant()
    assert live.entry == "pullback" and live.threshold >= 78
    assert "Switched to" in sent.texts[-1] and "Walk-forward" in sent.texts[-1]
    assert Lab(cfg, storage).maybe_run(now + 60) is None          # not due again yet


def test_lab_pauses_when_everything_loses(cfg, tmp_path):
    storage, now = seeded(tmp_path, kind=DUMP, flat=0.8)
    state = Lab(cfg, storage).run(now)
    assert state["paused"] and any(c["kind"] == "pause" for c in state["changes"])
    strat = Strategy(cfg, storage)
    d = strat.decide(make_row(cfg), strat.state(noon()), lambda s: 1.0, noon())
    assert not d.ok and "paused by the strategy lab" in d.reason
    assert "paused" in Lab(cfg, storage).status_line()


def test_suggest_mode_changes_nothing(cfg, tmp_path):
    cfg.lab.mode = "suggest"
    storage, now = seeded(tmp_path)
    state = Lab(cfg, storage).run(now)
    assert any(c["kind"] == "switch" for c in state["changes"])
    assert Lab(cfg, storage).live_variant() == Variant(78.0, "now", "fixed")


def test_first_run_catches_up_in_chunks(cfg, tmp_path):
    storage, now = seeded(tmp_path, n=40)
    lab = Lab(cfg, storage)
    runs = [lab.maybe_run(now) for _ in range(8)]
    assert runs[0] is None and not all(r is None for r in runs)     # chunks first, then a real run
    first = next(r for r in runs if r is not None)
    assert result(first, 78.0, "pullback", "fixed")["n"] == 40


def test_incremental_signals(cfg, tmp_path):
    storage, now = seeded(tmp_path, n=3)
    lab = Lab(cfg, storage)
    first = lab.build_signals(now)
    assert first >= 3 and lab.build_signals(now + 1) == 0            # nothing new


def test_lab_report_and_cli(cfg, tmp_path):
    storage, now = seeded(tmp_path, n=12)
    Lab(cfg, storage).run(now)
    out = Console(record=True, width=200)
    lab_mod.lab_report(cfg, storage, out)
    text = out.export_text()
    for part in ("Strategy lab", "wait for pullback", "Verdict", "◀ live", "Walk-forward",
                 "below your minimum"):
        assert part in text, part
    storage.close()
    cfgfile = tmp_path / "config.yaml"
    cfgfile.write_text((ROOT / "config.yaml").read_text()
                       .replace("data/scanner.db", (tmp_path / "lab.db").as_posix()))
    assert lab_mod.main(["--config", str(cfgfile), "--no-apply"]) == 0


# ------------------------------------------------------------------ live trading follows the lab

def apply(storage, **variant):
    storage.set_value(lab_mod.KEY_STATE, json.dumps({"applied": variant, "paused": False}))


def test_live_pullback_entry(cfg, tmp_path):
    from test_strategy import manager
    storage, sent = Storage(tmp_path / "s.db"), Sent()
    apply(storage, threshold=78, entry="pullback", exit="fixed")
    m = manager(cfg, storage, sent)
    t = noon()
    assert m.process([make_row(cfg, snap=hot_snap(price_usd=1.0))], t) == []      # signal: wait
    assert len(storage.pending_entries()) == 1 and sent.texts == []
    assert m.process([make_row(cfg, snap=hot_snap(price_usd=1.02))], t + 90) == []  # new high: wait
    ids = m.process([make_row(cfg, snap=hot_snap(price_usd=0.985))], t + 180)      # 3.4% dip: buy
    assert len(ids) == 1 and storage.pending_entries() == []
    a = storage.conn.execute("SELECT price_usd FROM alerts").fetchone()
    assert a["price_usd"] == 0.985 and "entered on a pullback" in sent.texts[-1]


def test_live_pullback_that_never_comes(cfg, tmp_path):
    from test_strategy import manager
    storage, sent = Storage(tmp_path / "s.db"), Sent()
    apply(storage, threshold=78, entry="pullback", exit="fixed")
    m = manager(cfg, storage, sent)
    t = noon()
    m.process([make_row(cfg, snap=hot_snap(price_usd=1.0))], t)
    assert m.process([make_row(cfg, snap=hot_snap(price_usd=1.05))], t + 25 * M) == []
    skips = json.loads(storage.get_value("skip_reasons"))
    assert "no clean pullback in time" in skips and sent.texts == []


def test_live_volatility_stop(cfg, tmp_path):
    from test_strategy import manager
    storage, sent = Storage(tmp_path / "s.db"), Sent()
    apply(storage, threshold=78, entry="now", exit="volatility")
    t = noon()
    storage.add_snapshots([hot_snap(ts=t - 3600 + k * 90, price_usd=1.0075 ** k)
                           for k in range(40)])                            # ~3% per 6 minutes
    manager(cfg, storage, sent).process([make_row(cfg, snap=hot_snap(price_usd=1.0))], t)
    a = storage.conn.execute("SELECT stop_loss_usd, features FROM alerts").fetchone()
    vol = json.loads(a["features"])["vol_pct"]
    assert vol == pytest.approx(3.0, abs=0.1)
    assert a["stop_loss_usd"] == pytest.approx(1.0 * (1 - round(2.5 * vol, 1) / 100), rel=1e-6)


def test_higher_lab_threshold_applies(cfg, tmp_path):
    storage = Storage(tmp_path / "s.db")
    apply(storage, threshold=86, entry="now", exit="fixed")
    strat = Strategy(cfg, storage)
    row = make_row(cfg)
    row.composite.score = 82
    d = strat.decide(row, strat.state(noon()), lambda s: 1.0, noon())
    assert not d.ok and "below the 86 minimum" in d.reason
    apply(storage, threshold=60, entry="now", exit="fixed")                       # never below 78
    row.composite.score = 70
    assert "below the 78 minimum" in strat.decide(row, strat.state(noon()), lambda s: 1.0, noon()).reason


# ------------------------------------------------------------------ faster checks + watch list

class FakeDex:
    def __init__(self, price):
        self.price = price
        self.calls = []

    def snapshots(self, chain, addresses):
        self.calls.append(list(addresses))
        return {a: hot_snap(token_address=a, price_usd=self.price) for a in addresses}


def test_quick_update_closes_a_stopped_trade(cfg, tmp_path):
    from test_strategy import seed
    storage = Storage(tmp_path / "s.db")
    now = time.time()
    aid = seed(storage, now - 600, None, 0, addr="Open1", price=1.0)
    Tracker(cfg, storage).update(now - 300)
    dex = FakeDex(0.90)
    assert Tracker(cfg, storage, dex).quick_update(now) == 1
    hit = storage.conn.execute("SELECT hit FROM outcomes WHERE alert_id = ?", (aid,)).fetchone()[0]
    assert hit == HIT_SL and dex.calls == [["Open1"]]


def test_quick_update_leaves_target_hits_for_the_runner_decision(cfg, tmp_path):
    from test_strategy import seed
    storage = Storage(tmp_path / "s.db")
    now = time.time()
    aid = seed(storage, now - 600, None, 0, addr="Open2", price=1.0)
    Tracker(cfg, storage, FakeDex(1.20)).quick_update(now)
    row = storage.conn.execute("SELECT hit FROM outcomes WHERE alert_id = ?", (aid,)).fetchone()
    assert row is None or row[0] not in ("TP",)


def test_watched_tokens_keep_being_priced(cfg, tmp_path):
    storage = Storage(tmp_path / "s.db")
    now = time.time()
    storage.watch_tokens([("Solana", "Watch1")], now + 3600)
    dex = FakeDex(2.0)
    Tracker(cfg, storage, dex).update(now)
    assert dex.calls == [["Watch1"]]
    assert storage.price_series("Solana", "Watch1") == [(now, 2.0)]
    cfg.lab.enabled = False
    Tracker(cfg, storage, FakeDex(2.0)).update(now + 120)
    assert len(storage.price_series("Solana", "Watch1")) == 1


# ------------------------------------------------------------------ config

def test_lab_and_entry_settings_validated(tmp_path):
    text = (ROOT / "config.yaml").read_text()
    p = tmp_path / "config.yaml"
    for bad, msg in (("    mode: now", "strategy.entry.mode"), ("  mode: auto\n  run_every", "lab.mode"),
                     ("  thresholds: [70, 75, 78, 82, 86, 90]", "lab.thresholds")):
        repl = {"    mode: now": "    mode: yolo", "  mode: auto\n  run_every": "  mode: maybe\n  run_every",
                "  thresholds: [70, 75, 78, 82, 86, 90]": "  thresholds: high"}[bad]
        p.write_text(text.replace(bad, repl, 1))
        with pytest.raises(ConfigError, match=msg):
            load_config(p, env_path=tmp_path / "none.env")
    start = text.index("lab:\n")
    p.write_text(text[:start] + text[text.index("# ----", start):])
    assert load_config(p, env_path=tmp_path / "none.env").lab.enabled          # optional section
