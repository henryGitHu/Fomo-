"""Time Machine: replay a trade thousands of times before taking it.

Idea from the MIT-licensed "trader-timemachine" skill in
github.com/Jakeschincariol/day-trader-skill, rebuilt here for 24/7 crypto
pools (the original is for US stocks during market hours).

Before a paper trade is opened:

1. Get the pool's recent 5-minute candles (GeckoTerminal, free, up to 24h).
2. Turn every candle into four ratios to the candle before it
   (open, high, low, close over the previous close).
3. **Replays:** starting at the entry price, build the next 4 hours (48
   candles) by drawing past candles at random, in short runs of 3 so quick
   streaks stay together, scaled to the current price. Each candle checks
   the stop first, then the target (a candle touching both counts as the
   stop). Do that 2,000 times with a fixed seed, so the same data always
   gives the same answer.
4. **History:** run the same target/stop from every past candle in the
   window and count what really happened.
5. **Verdict:** the average result per trade after costs. With the default
   settings a trade whose replays average below 0% is skipped.

Honest limits: this is built from the token's own last hours, not a
prediction. A coin that has only gone up recently replays mostly green, and
a rug pull or news can do things those hours never did. Young pools with
less than 2 hours of candles get no verdict and are not blocked.
"""
from __future__ import annotations

import logging
import random
import statistics
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

HORIZON_BARS = 48          # 4 hours of 5-minute candles, the paper trade's lifetime
BLOCK = 3                  # candles drawn together


@dataclass
class Replay:
    ok: bool                       # a verdict was possible
    reason: str = ""               # why not, when ok is False
    replays: int = 0
    bars: int = 0
    tp_first: float = 0.0          # % of replays
    sl_first: float = 0.0
    neither: float = 0.0
    expected_pct: float = 0.0      # average net % per trade after costs
    median_end_pct: float = 0.0    # where the price is after 4 hours (median)
    p5_end_pct: float = 0.0
    p95_end_pct: float = 0.0
    hist_n: int = 0                # past starting points checked
    hist_tp: int = 0
    hist_sl: int = 0
    seed: int = 19

    def verdict(self, min_expected: float = 0.0) -> str:
        if not self.ok:
            return "no verdict"
        if self.expected_pct >= min_expected + 3:
            return "leans strongly toward the target"
        if self.expected_pct >= min_expected:
            return "leans toward the target"
        if self.expected_pct >= min_expected - 2:
            return "close to break-even"
        return "leans toward the stop"

    def short(self) -> str:
        if not self.ok:
            return f"Time machine: {self.reason}"
        hist = (f" · past {self.hist_n} starts: target {self.hist_tp}, stop {self.hist_sl}"
                if self.hist_n else "")
        return (f"Time machine ({self.replays:,} replays of {self.bars} candles): target first "
                f"{self.tp_first:.0f}%, stop first {self.sl_first:.0f}%, neither {self.neither:.0f}% · "
                f"avg {self.expected_pct:+.1f}% per trade{hist}")


def to_ratios(bars: list[tuple]) -> list[tuple[float, float, float, float]]:
    """(ts, o, h, l, c) candles -> (o, h, l, c) / previous close."""
    out = []
    for prev, cur in zip(bars, bars[1:]):
        pc = prev[4]
        if pc <= 0:
            continue
        _, o, h, l, c = cur
        out.append((o / pc, max(h, o, c) / pc, min(l, o, c) / pc, c / pc))
    return out


def _walk(path, tp_mult: float, sl_mult: float) -> tuple[str, float]:
    """Follow candle ratios from 1.0. Returns (TP|SL|NONE, final multiple)."""
    price = 1.0
    for o, h, l, c in path:
        if price * l <= sl_mult:
            return "SL", sl_mult
        if price * h >= tp_mult:
            return "TP", tp_mult
        price *= c
    return "NONE", price


def replay(bars: list[tuple], tp_pct: float, sl_pct: float, cost_pct: float, *,
           replays: int = 2000, seed: int = 19, min_bars: int = 24,
           horizon: int = HORIZON_BARS) -> Replay:
    ratios = to_ratios(bars)
    if len(ratios) < min_bars:
        return Replay(False, f"only {len(ratios) * 5} minutes of price history (needs "
                             f"{min_bars * 5}) - no verdict", bars=len(ratios), seed=seed)
    tp_m, sl_m = 1 + tp_pct / 100, 1 - sl_pct / 100
    rng = random.Random(seed)
    counts = {"TP": 0, "SL": 0, "NONE": 0}
    nets, ends = [], []
    n = len(ratios)
    for _ in range(replays):
        path = []
        while len(path) < horizon:
            i = rng.randrange(n)
            path.extend(ratios[i:i + BLOCK])
        hit, end = _walk(path[:horizon], tp_m, sl_m)
        counts[hit] += 1
        nets.append((end - 1) * 100 - cost_pct)
        if hit == "NONE":
            ends.append((end - 1) * 100)
    # What really happened: the same plan from every past candle with 4 hours after it.
    h_tp = h_sl = h_n = 0
    for start in range(0, n - horizon + 1):
        hit, _ = _walk(ratios[start:start + horizon], tp_m, sl_m)
        h_n += 1
        h_tp += hit == "TP"
        h_sl += hit == "SL"
    q = statistics.quantiles(ends, n=20) if len(ends) >= 20 else [0.0] * 19
    return Replay(
        True, replays=replays, bars=n, seed=seed,
        tp_first=counts["TP"] / replays * 100, sl_first=counts["SL"] / replays * 100,
        neither=counts["NONE"] / replays * 100, expected_pct=sum(nets) / replays,
        median_end_pct=statistics.median(ends) if ends else 0.0,
        p5_end_pct=q[0], p95_end_pct=q[-1], hist_n=h_n, hist_tp=h_tp, hist_sl=h_sl)


class TimeMachine:
    """Runs the replay check for trade candidates, with a cache and a
    per-scan limit so it stays inside GeckoTerminal's free rate limit."""

    def __init__(self, cfg, geckoterminal):
        self.cfg = cfg
        self.s = cfg.timemachine
        self.gt = geckoterminal
        self._cache: dict[tuple, tuple[float, Replay]] = {}
        self._checks_this_scan = 0

    def new_scan(self) -> None:
        self._checks_this_scan = 0

    @property
    def active(self) -> bool:
        return self.s.enabled and self.gt is not None

    def check(self, snap, tp_pct: float, sl_pct: float, cost_pct: float,
              now: float | None = None) -> Replay:
        now = now or time.time()
        key = (snap.chain, snap.pair_address, round(tp_pct, 2), round(sl_pct, 2))
        hit = self._cache.get(key)
        if hit and now - hit[0] < 600:
            return hit[1]
        if self._checks_this_scan >= self.s.max_checks_per_scan:
            return Replay(False, "check limit for this scan reached - no verdict")
        self._checks_this_scan += 1
        bars = self.gt.ohlcv_5m(snap.chain, snap.pair_address,
                                limit=int(self.s.lookback_hours * 12) + 1)
        if bars is None:
            result = Replay(False, "price history unavailable - no verdict")
        else:
            result = replay(bars, tp_pct, sl_pct, cost_pct, replays=self.s.replays,
                            seed=self.s.seed, min_bars=self.s.min_history_bars)
        self._cache[key] = (now, result)
        if len(self._cache) > 500:
            for k, _ in sorted(self._cache.items(), key=lambda kv: kv[1][0])[:250]:
                self._cache.pop(k, None)
        log.info("%s %s: %s", snap.chain, snap.symbol, result.short())
        return result

    def blocks(self, result: Replay) -> bool:
        return (self.s.mode == "gate" and result.ok
                and result.expected_pct < self.s.min_expected_pct)
