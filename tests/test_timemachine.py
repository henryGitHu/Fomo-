"""Time Machine replay check, the 'why no trades' digest lines, and the account reset."""
from __future__ import annotations

import json
import math
import time

import pytest

from scanner import account
from scanner.alerts import KEY_SKIPS, AlertManager
from scanner.config import ConfigError, load_config
from scanner.learning import KEY_STATE
from scanner.sources.geckoterminal import parse_ohlcv
from scanner.storage import Storage
from scanner.strategy import HIT_SL, Strategy
from scanner.summaries import Summaries
from scanner.timemachine import TimeMachine, replay

from test_phase1 import ROOT
from test_phase3 import CHAT, TOKEN, hot_snap, make_row
from test_strategy import Sent, noon, seed


@pytest.fixture
def cfg():
    c = load_config(ROOT / "config.yaml", env_path=ROOT / "none.env")
    c.secrets = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT}
    assert c.timemachine.enabled and c.timemachine.mode == "gate"
    return c


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("scanner.http.time.sleep", lambda s: None)


def candles(n, drift_pct, wiggle_pct=1.5, start=1.0):
    """n 5-minute candles that move drift_pct per candle with a regular wiggle."""
    out, price = [], start
    for i in range(n):
        o = price
        c = price * (1 + drift_pct / 100 + wiggle_pct / 100 * math.sin(i * 1.7))
        h, l = max(o, c) * 1.004, min(o, c) * 0.996
        out.append((1_700_000_000 + i * 300, o, h, l, c))
        price = c
    return out


class FakeGT:
    def __init__(self, bars):
        self.bars = bars
        self.calls = 0

    def ohlcv_5m(self, chain, pool, limit=288):
        self.calls += 1
        return self.bars


# ------------------------------------------------------------------ the replay

def test_replay_uptrend_favours_target_and_is_repeatable():
    bars = candles(200, 0.3)
    a = replay(bars, 8, 5, 1.2, replays=500)
    b = replay(bars, 8, 5, 1.2, replays=500)
    assert a.ok and a == b                                   # same seed, same answer
    assert a.tp_first > a.sl_first and a.expected_pct > 0
    assert a.tp_first + a.sl_first + a.neither == pytest.approx(100)
    assert a.hist_n > 0 and a.hist_tp > a.hist_sl
    assert "target first" in a.short()


def test_replay_downtrend_favours_stop():
    r = replay(candles(200, -0.3), 8, 5, 1.2, replays=500)
    assert r.sl_first > r.tp_first and r.expected_pct < 0
    assert r.verdict() == "leans toward the stop"


def test_too_little_history_gives_no_verdict():
    r = replay(candles(10, 0.3), 8, 5, 1.2)
    assert not r.ok and "no verdict" in r.reason


def test_parse_ohlcv_sorts_oldest_first():
    data = {"data": {"attributes": {"ohlcv_list": [
        [1700000600, 1.1, 1.2, 1.0, 1.15, 500], [1700000300, 1.0, 1.1, 0.9, 1.1, 400],
        ["bad"], [1700000000, 0, 1, 1, 1, 1]]}}}
    assert parse_ohlcv(data) == [(1700000300, 1.0, 1.1, 0.9, 1.1), (1700000600, 1.1, 1.2, 1.0, 1.15)]
    assert parse_ohlcv({"errors": []}) == []


# ------------------------------------------------------------------ in the bot

def manager(cfg, storage, sent, bars):
    gt = FakeGT(bars)
    return AlertManager(cfg, storage, sent.http(), dry_run=False, geckoterminal=gt), gt


def test_gate_skips_trades_whose_replays_lose(cfg, tmp_path):
    storage, sent = Storage(tmp_path / "t.db"), Sent()
    m, gt = manager(cfg, storage, sent, candles(200, -0.3))
    assert m.process([make_row(cfg)], noon()) == []
    assert gt.calls == 1 and sent.texts == []
    skips = json.loads(storage.get_value(KEY_SKIPS))
    assert skips["time machine: replays lost money"] == ["Solana:Mint111"]


def test_good_replay_trades_and_shows_odds(cfg, tmp_path):
    storage, sent = Storage(tmp_path / "t.db"), Sent()
    m, _ = manager(cfg, storage, sent, candles(200, 0.3))
    ids = m.process([make_row(cfg)], noon())
    assert len(ids) == 1 and "Time machine (2,000 replays" in sent.texts[0]
    f = json.loads(storage.conn.execute("SELECT features FROM alerts").fetchone()[0])
    assert f["tm_ok"] and f["tm_expected"] > 0


def test_young_pool_is_not_blocked(cfg, tmp_path):
    storage, sent = Storage(tmp_path / "t.db"), Sent()
    m, _ = manager(cfg, storage, sent, candles(8, -1))
    assert len(m.process([make_row(cfg)], noon())) == 1
    assert "no verdict" in sent.texts[0]


def test_info_mode_never_blocks(cfg, tmp_path):
    cfg.timemachine.mode = "info"
    storage, sent = Storage(tmp_path / "t.db"), Sent()
    m, _ = manager(cfg, storage, sent, candles(200, -0.3))
    assert len(m.process([make_row(cfg)], noon())) == 1
    assert "stop first" in sent.texts[0]


def test_checks_are_cached_and_limited_per_scan(cfg):
    gt = FakeGT(candles(200, 0.3))
    tm = TimeMachine(cfg, gt)
    snap = hot_snap()
    tm.new_scan()
    tm.check(snap, 8, 5, 1.0)
    tm.check(snap, 8, 5, 1.0)                                 # cached
    assert gt.calls == 1
    for i in range(10):
        tm.check(hot_snap(pair_address=f"P{i}"), 8, 5, 1.0)
    assert gt.calls == cfg.timemachine.max_checks_per_scan


def test_digest_explains_missing_trades(cfg, tmp_path):
    from scanner.alerts import AlertSender
    storage, sent = Storage(tmp_path / "t.db"), Sent()
    m, _ = manager(cfg, storage, sent, candles(200, 0.3))
    low = make_row(cfg, snap=hot_snap(token_address="Low"))
    low.composite.score = 70
    m.process([low], noon())
    s = Summaries(cfg, storage, AlertSender(cfg, sent.http(), False))
    text = s.digest_text([low, make_row(cfg)], noon())
    assert "Latest scan:</b> 2 tokens" in text and "scored 78+" in text
    assert "score below the trade minimum (1)" in text
    assert s.maybe_send([], noon()) and storage.get_value(KEY_SKIPS) == "{}"   # reset each period


# ------------------------------------------------------------------ reset

def test_reset_account(cfg, tmp_path):
    storage = Storage(tmp_path / "t.db")
    seed(storage, noon() - 7200, HIT_SL, -30.0, size=10, addr="Old")
    storage.set_value(KEY_STATE, json.dumps({"patterns": {"x": {"adj": -10}}}))
    assert Strategy(cfg, storage).state(noon()).balance == pytest.approx(47)
    assert account.reset_account(storage, noon()) == 1
    st = Strategy(cfg, storage).state(noon())
    assert st.balance == 50 and st.today_pnl == 0
    assert storage.get_value(KEY_STATE) is None
    assert account.account_start(storage) == noon()
    assert storage.conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 1   # archived, not deleted


def test_reset_can_keep_learning(cfg, tmp_path):
    storage = Storage(tmp_path / "t.db")
    storage.set_value(KEY_STATE, "{}")
    account.reset_account(storage, keep_learning=True)
    assert storage.get_value(KEY_STATE) == "{}"


def test_reset_cli_makes_a_backup(cfg, tmp_path):
    db = tmp_path / "data" / "x.db"
    storage = Storage(db)
    seed(storage, time.time() - 3600, HIT_SL, -8.0)
    storage.close()
    cfgfile = tmp_path / "config.yaml"
    cfgfile.write_text((ROOT / "config.yaml").read_text().replace("data/scanner.db", db.as_posix()))
    assert account.main(["--config", str(cfgfile), "--reset", "--yes"]) == 0
    assert list(db.parent.glob("backup-*.db"))
    storage = Storage(db)
    assert storage.strategy_trades() == []


def test_timemachine_section_optional_and_validated(tmp_path):
    text = (ROOT / "config.yaml").read_text()
    start = text.index("timemachine:\n")
    end = text.index("# ----", start)
    p = tmp_path / "config.yaml"
    p.write_text(text[:start] + text[end:])
    assert load_config(p, env_path=tmp_path / "none.env").timemachine.mode == "gate"
    p.write_text(text.replace("  mode: gate", "  mode: maybe"))
    with pytest.raises(ConfigError, match="timemachine.mode"):
        load_config(p, env_path=tmp_path / "none.env")
