"""Strategy lab: test trading setups honestly on the data the bot already saved.

The scanner stores a snapshot of every token it watches (~every 90 seconds,
kept 14 days). The lab replays that history:

1. **Signals.** For every stored snapshot it rebuilds the score the bot
   would have given at that moment (momentum + safety, from the safety
   result known then) and keeps the moments a token qualified.
2. **Setups.** Each combination of minimum score (e.g. 70-90), entry style
   and exit style is a "setup":
     * entry now      - buy at the signal (what the bot did so far)
     * entry pullback - wait for a small dip from the high, don't chase
     * entry confirm  - buy a few minutes later only if it's still rising
     * exits fixed      - take-profit / stop-loss from the risk rating
     * exits volatility - stop sized from the coin's normal 5-minute swings
3. **Trades.** For each setup, every signal becomes a simulated $10 trade
   (one at a time per token, with the alert cooldown) using the real
   recorded prices after it, the same 4-hour exit rules as the live paper
   trades, and estimated fees + slippage.
4. **Honest scoring.** Average result per trade with a 95% range, win
   rate, profit factor, worst drawdown, and whether it made money in each
   time period separately. **Walk-forward test:** at each period the lab
   picks the setup that did best *before* it, then measures that pick on
   the period it hadn't seen. If picking doesn't work out-of-sample, the
   lab doesn't trust any pick.
5. **Acting on it** (mode auto): the live paper trading switches to the best
   setup that is PROVEN or PROMISING and passes the walk-forward test. If
   the live setup is clearly LOSING and nothing better qualifies, new paper
   trades pause until something does. Minimum scores below your
   min_trade_score are tested and shown, but never used live.

    python -m scanner.lab              run the lab now and show the results
    python -m scanner.lab --no-apply   test only, change nothing

Honest limits: prices are only every ~90 s; tokens can drop out of the data
(those trades are left out and counted as "incomplete"); social buzz isn't
replayed; account rules (max open trades, daily loss limit) are left out so
each setup's per-trade edge is measured. With many setups tested, the best
one looks good partly by luck - that's what the walk-forward test is for.
"""
from __future__ import annotations

import argparse
import bisect
import json
import logging
import math
import statistics
import sys
import time
from dataclasses import dataclass
from itertools import groupby

from .config import Config, ConfigError, StrategyLevel, load_config
from .storage import Storage
from .tracker import GRACE, HORIZON, HIT_SL, HIT_TP, evaluate

log = logging.getLogger(__name__)

KEY_STATE = "lab_state"
KEY_LAST_SIGNAL = "lab_last_signal_ts"
KEY_LAST_RUN = "lab_last_run_ts"

PROVEN, PROMISING, UNCLEAR, LOSING, TOO_FEW = "PROVEN", "PROMISING", "UNCLEAR", "LOSING", "TOO FEW TRADES"
ENTRY_NAMES = {"now": "buy at signal", "pullback": "wait for pullback", "confirm": "wait for confirmation"}
EXIT_NAMES = {"fixed": "fixed exits", "volatility": "volatility exits"}

# ==========================================================================
# trading rules shared by live trading and the lab (so both behave the same)
# ==========================================================================


def typical_move(series: list[tuple[float, float]], at_ts: float) -> float | None:
    """Median size (percent) of the token's 5-minute price moves in the hour
    before at_ts. None when there are too few readings."""
    pts = [(t, p) for t, p in series if at_ts - 3600 <= t <= at_ts and p > 0]
    if len(pts) < 4:
        return None
    times = [t for t, _ in pts]
    moves = []
    for t, p in pts:
        i = bisect.bisect_right(times, t - 300) - 1      # last reading at least 5 min earlier
        if i >= 0 and times[i] >= t - 480:
            moves.append(abs(p / pts[i][1] - 1) * 100)
    if len(moves) < 3:
        return None
    return statistics.median(moves)


def exit_levels(cfg: Config, mode: str, risk: str, vol: float | None,
                fixed: StrategyLevel | None = None) -> tuple[float, float, str]:
    """(take_profit_pct, stop_loss_pct, how). Fixed = the risk level (or the
    learned level passed in); volatility = stop from the coin's swings."""
    if fixed is None:
        fixed = cfg.strategy.levels.get((risk or "HIGH").upper(), cfg.strategy.levels["HIGH"])
    x = cfg.exits
    if mode == "volatility" and vol:
        sl = min(x.max_stop_pct, max(x.min_stop_pct, x.vol_stop_mult * vol))
        tp = min(x.max_target_pct, max(x.min_target_pct, x.vol_reward_risk * sl))
        return round(tp, 1), round(sl, 1), f"sized from its {vol:.1f}% typical 5-min move"
    return fixed.take_profit_pct, fixed.stop_loss_pct, "fixed"


def entry_step(cfg: Config, mode: str, signal_ts: float, signal_price: float, high: float,
               ts: float, price: float) -> tuple[str, float]:
    """One price reading for a trade waiting to be entered.
    Returns ("fill", price), ("wait", new_high) or ("drop", 0)."""
    e = cfg.entry
    if mode == "now":
        return "fill", price
    if mode == "pullback":
        if ts > signal_ts + e.pullback_window_minutes * 60:
            return "drop", 0.0
        high = max(high, price)
        dip = (1 - price / high) * 100 if high else 0.0
        if dip > e.pullback_max_dip_pct:
            return "drop", 0.0
        if dip >= e.pullback_dip_pct:
            return "fill", price
        return "wait", high
    # confirm
    if ts > signal_ts + e.confirm_window_minutes * 60:
        return "drop", 0.0
    if ts - signal_ts >= e.confirm_after_minutes * 60 and price >= signal_price:
        return "fill", price
    return "wait", max(high, price)


# ==========================================================================
# the lab
# ==========================================================================


@dataclass(frozen=True)
class Variant:
    threshold: float
    entry: str
    exit: str

    @property
    def name(self) -> str:
        return f"score {self.threshold:g}+ · {ENTRY_NAMES[self.entry]} · {EXIT_NAMES[self.exit]}"

    def as_dict(self) -> dict:
        return {"threshold": self.threshold, "entry": self.entry, "exit": self.exit}

    @classmethod
    def from_dict(cls, d: dict) -> "Variant":
        return cls(float(d["threshold"]), d["entry"], d["exit"])


@dataclass
class Trade:
    token: str
    entry_ts: float
    net_pct: float
    hit: str


@dataclass
class Stats:
    n: int = 0
    win_pct: float = 0.0
    avg: float = 0.0
    lo: float = 0.0                 # 95% range of the average
    hi: float = 0.0
    profit_factor: float | None = None
    max_drawdown_usd: float = 0.0
    total_usd: float = 0.0
    folds_positive: int = 0
    folds_with_data: int = 0
    verdict: str = TOO_FEW

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def stats_for(trades: list[Trade], fold_edges: list[float], position_usd: float,
              min_trades: int) -> Stats:
    st = Stats(n=len(trades))
    if not trades:
        return st
    nets = [t.net_pct for t in trades]
    st.avg = sum(nets) / len(nets)
    st.win_pct = sum(1 for x in nets if x > 0) / len(nets) * 100
    sd = statistics.stdev(nets) if len(nets) > 1 else 0.0
    half = 1.96 * sd / math.sqrt(len(nets)) if len(nets) > 1 else float("inf")
    st.lo, st.hi = st.avg - half, st.avg + half
    gains = sum(x for x in nets if x > 0)
    losses = -sum(x for x in nets if x < 0)
    st.profit_factor = gains / losses if losses > 0 else None
    bal = peak = 0.0
    for t in sorted(trades, key=lambda t: t.entry_ts):
        bal += position_usd * t.net_pct / 100
        peak = max(peak, bal)
        st.max_drawdown_usd = max(st.max_drawdown_usd, peak - bal)
    st.total_usd = bal
    for a, b in zip(fold_edges, fold_edges[1:]):
        fold = [t.net_pct for t in trades if a <= t.entry_ts < b]
        if len(fold) >= 3:
            st.folds_with_data += 1
            st.folds_positive += sum(fold) > 0
    st.verdict = verdict(st, min_trades)
    return st


def verdict(st: Stats, min_trades: int) -> str:
    if st.n < min_trades:
        return TOO_FEW
    if st.hi < 0:
        return LOSING
    consistent = st.folds_with_data and st.folds_positive / st.folds_with_data
    if st.lo > 0 and consistent and consistent >= 0.75:
        return PROVEN
    if st.avg > 0 and consistent and consistent > 0.5:
        return PROMISING
    return UNCLEAR


class Lab:
    def __init__(self, cfg: Config, storage: Storage):
        self.cfg = cfg
        self.L = cfg.lab
        self.storage = storage

    # ------------------------------------------------------------------ state
    def state(self) -> dict:
        try:
            return json.loads(self.storage.get_value(KEY_STATE) or "{}")
        except ValueError:
            return {}

    def config_variant(self) -> Variant:
        return Variant(float(self.cfg.strategy.min_trade_score), self.cfg.entry.mode, self.cfg.exits.mode)

    def live_variant(self) -> Variant:
        """The setup live paper trading uses right now."""
        st = self.state()
        if self.L.enabled and self.L.mode == "auto" and st.get("applied"):
            v = Variant.from_dict(st["applied"])
            return Variant(max(v.threshold, float(self.cfg.strategy.min_trade_score)), v.entry, v.exit)
        return self.config_variant()

    def paused(self) -> bool:
        return bool(self.L.enabled and self.L.mode == "auto" and self.state().get("paused"))

    def variants(self) -> list[Variant]:
        ths = sorted(set(self.L.thresholds) | {float(self.cfg.strategy.min_trade_score)})
        entries = list(dict.fromkeys(self.L.entries + [self.cfg.entry.mode]))
        exits = list(dict.fromkeys(self.L.exits + [self.cfg.exits.mode]))
        return [Variant(float(t), e, x) for t in ths for e in entries for x in exits]

    # ------------------------------------------------------------------ data
    def caught_up(self, now: float) -> bool:
        return float(self.storage.get_value(KEY_LAST_SIGNAL, "0") or 0) >= now - 3600

    def build_signals(self, now: float, max_span: float | None = None) -> int:
        """Score every stored snapshot not processed yet; keep the ones that qualified.
        max_span: only process this many seconds of history per call (catch-up in chunks)."""
        from .safety import STATUS_FAIL
        from .scoring import basic_filters, composite_score, momentum_score

        since = float(self.storage.get_value(KEY_LAST_SIGNAL, "0") or 0)
        since = max(since, now - self.L.days * 86400)
        if max_span is not None:
            now = min(now, since + max_span)
        base = self.cfg.momentum.baseline_minutes * 60
        tokens = self.storage.conn.execute(
            "SELECT DISTINCT chain, token_address FROM snapshots WHERE ts > ? AND ts <= ?",
            (since, now)).fetchall()
        out = []
        for chain, addr in tokens:
            snaps = self.storage.snapshot_history(chain, addr, since=since - max(base, 3600), before=now + 1e-6)
            if not snaps:
                continue
            safety = self.storage.safety_history(chain, addr)
            s_times = [r.checked_at for r in safety]
            series = [(s.ts, s.price_usd) for s in snaps if s.price_usd]
            lo = 0
            for k, snap in enumerate(snaps):
                while snaps[lo].ts < snap.ts - base:
                    lo += 1
                if snap.ts <= since or not snap.price_usd:
                    continue
                if not basic_filters(snap, self.cfg.filters, snap.ts).passed:
                    continue
                i = bisect.bisect_right(s_times, snap.ts) - 1
                if i < 0 or safety[i].status == STATUS_FAIL:
                    continue
                mom = momentum_score(snap, snaps[lo:k], self.cfg.momentum)
                comp = composite_score(snap, mom, safety[i], self.cfg, social=None, now=snap.ts)
                if comp.score < self.L.watch_min_score:
                    continue
                out.append((chain, addr, snap.ts, snap.price_usd, comp.score, comp.risk,
                            snap.liquidity_usd, typical_move(series, snap.ts)))
        self.storage.add_lab_signals(out)
        self.storage.set_value(KEY_LAST_SIGNAL, str(now))
        self.storage.commit()
        return len(out)

    # ------------------------------------------------------------------ simulation
    def simulate(self, v: Variant, signals: dict, series: dict, now: float) -> tuple[list[Trade], int]:
        """Trades this setup would have made. Returns (complete trades, incomplete count)."""
        from .alerts import trade_cost_pct
        cooldown = self.cfg.alerts.cooldown_minutes * 60
        size = self.cfg.strategy.position_usd
        trades, incomplete = [], 0
        for key, sigs in signals.items():
            pts = series.get(key) or []
            times = [t for t, _ in pts]
            next_ok = 0.0
            for s in sigs:
                if s["score"] < v.threshold or s["ts"] < next_ok:
                    continue
                # --- entry
                entry_ts, entry_px = s["ts"], s["price_usd"]
                if v.entry != "now":
                    high, filled, done = s["price_usd"], False, False
                    i0 = bisect.bisect_right(times, s["ts"])
                    i1 = bisect.bisect_right(times, s["ts"] + self._entry_window())
                    for t, p in pts[i0:i1 + 1]:
                        what, val = entry_step(self.cfg, v.entry, s["ts"], s["price_usd"], high, t, p)
                        if what == "fill":
                            entry_ts, entry_px, filled = t, p, True
                            break
                        if what == "drop":
                            done = True
                            next_ok = t
                            break
                        high = val
                    if not filled:
                        if not done:
                            next_ok = s["ts"] + self._entry_window()
                        continue
                # --- exit
                tp, sl, _ = exit_levels(self.cfg, v.exit, s["risk"], s["vol_pct"])
                end = entry_ts + HORIZON + GRACE
                obs = pts[bisect.bisect_right(times, entry_ts):bisect.bisect_right(times, end)]
                alert = {"ts": entry_ts, "price_usd": entry_px, "take_profit_usd": entry_px * (1 + tp / 100),
                         "stop_loss_usd": entry_px * (1 - sl / 100),
                         "est_cost_pct": trade_cost_pct(self.cfg.trade, size, s["liquidity_usd"])}
                out = evaluate(alert, obs, end + 1, self.cfg.trade.round_trip_fee_pct)
                decided = out["hit"] in (HIT_TP, HIT_SL)
                if not decided and now < end:
                    next_ok = end                     # still running at the end of the data
                    continue
                if not decided and not (obs and obs[-1][0] >= entry_ts + HORIZON - GRACE):
                    incomplete += 1                   # the data stopped before the trade ended
                    next_ok = end
                    continue
                exit_ts = out["hit_ts"] or end
                trades.append(Trade(f"{key[0]}:{key[1]}", entry_ts, out["net_return_pct"], out["hit"]))
                next_ok = max(exit_ts, entry_ts + cooldown)
        return trades, incomplete

    def _entry_window(self) -> float:
        return max(self.cfg.entry.pullback_window_minutes, self.cfg.entry.confirm_window_minutes) * 60

    def _load(self, now: float) -> tuple[dict, dict]:
        since = now - self.L.days * 86400
        signals: dict = {}
        for key, grp in groupby(self.storage.lab_signals(since), key=lambda r: (r["chain"], r["token_address"])):
            signals[key] = [dict(r) for r in grp]
        series = {key: self.storage.price_series(key[0], key[1], since) for key in signals}
        return signals, series

    # ------------------------------------------------------------------ run
    def run(self, now: float | None = None, apply: bool = True) -> dict:
        now = now or time.time()
        n_new = self.build_signals(now)
        signals, series = self._load(now)
        all_ts = sorted(s["ts"] for sigs in signals.values() for s in sigs)
        k = self.L.folds
        if all_ts:
            edges = [all_ts[0]] + [all_ts[min(len(all_ts) - 1, int(len(all_ts) * i / k))] for i in range(1, k)] \
                    + [now + 1]
        else:
            edges = [now, now + 1]
        size = self.cfg.strategy.position_usd
        results, trades_by = [], {}
        incomplete_total = 0
        for v in self.variants():
            trades, inc = self.simulate(v, signals, series, now)
            trades_by[v] = trades
            incomplete_total = max(incomplete_total, inc)
            st = stats_for(trades, edges, size, self.L.min_trades)
            results.append({"variant": v.as_dict(), "name": v.name, "incomplete": inc, **st.as_dict()})
        results.sort(key=lambda r: (r["n"] >= self.L.min_trades, r["avg"]), reverse=True)

        # Walk-forward: pick on the past, score on the next period.
        allowed = [v for v in trades_by if v.threshold >= self.cfg.strategy.min_trade_score]
        need = max(5, self.L.min_trades // 2)
        oos, picks = [], []
        for i in range(1, len(edges) - 1):
            best, best_avg = None, None
            for v in allowed:
                past = [t.net_pct for t in trades_by[v] if t.entry_ts < edges[i]]
                if len(past) >= need and (best_avg is None or sum(past) / len(past) > best_avg):
                    best, best_avg = v, sum(past) / len(past)
            if best is not None:
                picks.append(best.name)
                oos += [t for t in trades_by[best] if edges[i] <= t.entry_ts < edges[i + 1]]
        oos_st = stats_for(oos, edges, size, max(5, self.L.min_trades // 2))

        live = self.live_variant()
        live_row = next((r for r in results if Variant.from_dict(r["variant"]) == live), None)
        candidates = [r for r in results if Variant.from_dict(r["variant"]) in allowed
                      and r["verdict"] in (PROVEN, PROMISING)]
        candidates.sort(key=lambda r: (r["verdict"] == PROVEN, r["avg"]), reverse=True)
        pick = candidates[0] if candidates and oos_st.n >= need and oos_st.avg > 0 else None

        old = self.state()
        state = {"updated": now, "signals": len(all_ts), "new_signals": n_new,
                 "tokens": len(signals), "incomplete": incomplete_total,
                 "results": results, "walk_forward": {**oos_st.as_dict(), "picks": picks},
                 "live": live.as_dict(), "applied": old.get("applied"), "paused": old.get("paused", False),
                 "mode": self.L.mode}
        changes = []
        if pick is not None:
            pv = Variant.from_dict(pick["variant"])
            better = (live_row is None or live_row["verdict"] not in (PROVEN, PROMISING)
                      or pick["avg"] - live_row["avg"] >= 0.5)
            if pv != live and better:
                changes.append({"kind": "switch", "to": pick, "from": live_row})
                state["applied"] = pv.as_dict()
            if state["paused"]:
                changes.append({"kind": "resume", "to": pick})
            state["paused"] = False
        elif live_row and live_row["verdict"] == LOSING and self.L.pause_when_all_losing:
            if not state["paused"]:
                changes.append({"kind": "pause", "from": live_row})
            state["paused"] = True
        elif state["paused"] and not (live_row and live_row["verdict"] == LOSING):
            changes.append({"kind": "resume", "to": live_row})
            state["paused"] = False
        state["changes"] = changes
        if apply and self.L.mode == "auto":
            self.storage.set_value(KEY_STATE, json.dumps(state))
        else:
            state["applied"], state["paused"] = old.get("applied"), old.get("paused", False)
            self.storage.set_value(KEY_STATE, json.dumps(state))
        self.storage.set_value(KEY_LAST_RUN, str(now))
        log.info("Strategy lab: %d signals, %d setups tested, %d change(s)", len(all_ts), len(results), len(changes))
        return state

    def maybe_run(self, now: float, sender=None) -> dict | None:
        if not (self.L.enabled and self.cfg.strategy.enabled):
            return None
        last = float(self.storage.get_value(KEY_LAST_RUN, "0") or 0)
        if now - last < self.L.run_every_hours * 3600:
            return None
        if not self.caught_up(now):
            # First run on a big database: score old data 2 days at a time,
            # one chunk per scan, so the scanner never stalls for minutes.
            n = self.build_signals(now, max_span=2 * 86400)
            log.info("Strategy lab: catching up on saved data (%d signals so far this chunk)", n)
            return None
        state = self.run(now)
        if state["changes"] and sender is not None and self.L.send_updates:
            sender.send(self.changes_message(state), label="STRATEGY LAB")
        return state

    # ------------------------------------------------------------------ text
    def changes_message(self, state: dict) -> str:
        import html
        e = html.escape
        auto = self.L.mode == "auto"
        lines = ["🧪 <b>Strategy lab</b>" + ("" if auto else " (suggest mode - nothing was changed)")]
        for c in state["changes"]:
            if c["kind"] == "switch":
                to, fr = c["to"], c.get("from")
                lines.append(f"{'Switched' if auto else 'Suggest switching'} to: <b>{e(to['name'])}</b>")
                lines.append(f"   Tested: {_fmt(to)}")
                if fr:
                    lines.append(f"   Old setup: {e(fr['name'])} - {_fmt(fr)}")
            elif c["kind"] == "pause":
                lines.append("⏸ <b>New paper trades paused</b> - the current setup is clearly losing in "
                             f"testing ({_fmt(c['from'])}) and no other setup has proven itself yet. "
                             "The lab keeps testing and resumes automatically.")
            elif c["kind"] == "resume":
                to = c.get("to")
                lines.append("▶️ <b>Paper trading resumed</b>" + (f" with {e(to['name'])}" if to else ""))
        wf = state["walk_forward"]
        if wf["n"]:
            lines.append(f"Walk-forward check (picks measured on data they hadn't seen): "
                         f"{wf['avg']:+.1f}% per trade over {wf['n']} trades.")
        lines.append("<i>Paper trading only. Safety checks, the daily loss limit, trade size and your "
                     "minimum score are never loosened by the lab.</i>")
        return "\n".join(lines)

    def status_line(self) -> str | None:
        if not (self.L.enabled and self.cfg.strategy.enabled):
            return None
        v = self.live_variant()
        st = self.state()
        row = next((r for r in st.get("results", []) if Variant.from_dict(r["variant"]) == v), None)
        tested = f" · tested {row['avg']:+.1f}%/trade over {row['n']} ({row['verdict']})" if row else ""
        if self.paused():
            return f"🧪 Lab: ⏸ new trades paused - current setup is losing in testing{tested}"
        return f"🧪 Lab setup: {v.name}{tested}"


def _fmt(r: dict) -> str:
    return (f"{r['avg']:+.1f}% per trade over {r['n']} trades (95% range {r['lo']:+.1f} to {r['hi']:+.1f}), "
            f"won {r['win_pct']:.0f}%, profitable in {r['folds_positive']} of {r['folds_with_data']} periods")


# ==========================================================================
# report
# ==========================================================================

def lab_report(cfg: Config, storage: Storage, out=None, top: int = 12) -> None:
    from datetime import datetime

    from rich import box
    from rich.console import Console
    from rich.table import Table
    out = out or Console()
    lab = Lab(cfg, storage)
    st = lab.state()
    out.rule("[bold]Strategy lab[/bold]")
    if not cfg.lab.enabled:
        out.print("The strategy lab is switched off (lab.enabled: false).\n")
        return
    if not st.get("results"):
        out.print("The lab hasn't run yet. It runs every few hours, or right now with "
                  "'scanner lab' / lab.bat.\n")
        return
    when = datetime.fromtimestamp(st["updated"]).strftime("%b %d %H:%M")
    out.print(f"Last run {when} · {st['signals']:,} signals from {st['tokens']} tokens over the last "
              f"{cfg.lab.days:g} days · minimum {cfg.lab.min_trades} trades to judge a setup")
    out.print(lab.status_line() or "", highlight=False)
    t = Table(box=box.SIMPLE_HEAD, header_style="bold cyan")
    for col, j in (("Setup", "left"), ("Trades", "right"), ("Won", "right"), ("Avg/trade", "right"),
                   ("95% range", "right"), ("Profit factor", "right"), ("Worst drop", "right"),
                   ("Good periods", "right"), ("Verdict", "left")):
        t.add_column(col, justify=j)
    live = lab.live_variant()
    colors = {PROVEN: "green", PROMISING: "cyan", LOSING: "red", UNCLEAR: "yellow", TOO_FEW: "dim"}
    rows = st["results"][:top]
    live_row = next((r for r in st["results"] if Variant.from_dict(r["variant"]) == live), None)
    if live_row and live_row not in rows:
        rows.append(live_row)
    for r in rows:
        name = r["name"] + ("  [bold]◀ live[/bold]" if Variant.from_dict(r["variant"]) == live else "")
        below = r["variant"]["threshold"] < cfg.strategy.min_trade_score
        if below:
            name += " [dim](below your minimum - info only)[/dim]"
        pf = "-" if r["profit_factor"] is None else f"{r['profit_factor']:.2f}"
        rng = "-" if r["n"] < 2 else f"{r['lo']:+.1f} to {r['hi']:+.1f}%"
        c = colors.get(r["verdict"], "white")
        t.add_row(name, str(r["n"]), f"{r['win_pct']:.0f}%" if r["n"] else "-",
                  f"{r['avg']:+.1f}%" if r["n"] else "-", rng, pf, f"${r['max_drawdown_usd']:.2f}",
                  f"{r['folds_positive']}/{r['folds_with_data']}", f"[{c}]{r['verdict']}[/{c}]")
    out.print(t)
    wf = st["walk_forward"]
    if wf["n"]:
        out.print(f"Walk-forward check: picking the best setup from past data and trading it on the next "
                  f"period made [bold]{wf['avg']:+.1f}%[/bold] per trade over {wf['n']} trades "
                  f"(95% range {wf['lo']:+.1f} to {wf['hi']:+.1f}%). "
                  + ("Picking works on unseen data." if wf["avg"] > 0 else
                     "[red]Picking did NOT work on unseen data - no setup is trusted yet.[/red]"))
    else:
        out.print("Walk-forward check: not enough data yet.")
    if st.get("incomplete"):
        out.print(f"[dim]Up to {st['incomplete']} trades per setup were left out because the price data "
                  f"stopped before the trade ended.[/dim]")
    out.print("[dim]Each trade is $10 with estimated fees + slippage. Account rules (max open trades, "
              "daily loss limit) are left out here.[/dim]\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Strategy lab: test setups on saved data")
    parser.add_argument("--no-apply", action="store_true", help="test only, don't change the live setup")
    parser.add_argument("--config", help="path to config.yaml")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"SETTINGS PROBLEM: {exc}", file=sys.stderr)
        return 2
    if not cfg.storage.database_path.exists():
        print("No data yet - start the scanner first.")
        return 0
    storage = Storage(cfg.storage.database_path)
    try:
        print("Testing setups on saved data (the first run can take a minute)...")
        state = Lab(cfg, storage).run(apply=not args.no_apply)
        for c in state["changes"]:
            print(f"Change: {c['kind']}" + (f" -> {c['to']['name']}" if c.get("to") else ""))
        lab_report(cfg, storage)
    finally:
        storage.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
