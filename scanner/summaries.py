"""Scheduled summaries sent to Telegram/Discord.

  * Digest (default hourly): the best tokens right now, even if none crossed
    the alert threshold.
  * P&L chart (default every 2 hours, plus end of day): today's paper-trade
    results as an image - running profit/loss and each trade's win or loss.

Send times are stored in the database, so restarting the scanner doesn't
resend everything. "Today" follows the PC's clock (midnight to midnight).
"""
from __future__ import annotations

import html
import logging
import time
from datetime import datetime

import json

from .alerts import KEY_SKIPS, AlertSender, _money, _pct
from .charts import render_pnl_chart
from .config import PROJECT_ROOT, Config
from .models import ScanRow
from .safety import STATUS_FAIL, STATUS_PASS
from .storage import Storage
from .tracker import FINISHED, STILL_OPEN

log = logging.getLogger(__name__)

KEY_DIGEST = "last_digest_ts"
KEY_PNL = "last_pnl_ts"
KEY_DAILY = "last_daily_date"
CHART_PATH = PROJECT_ROOT / "reports" / "latest-pnl.png"


def _midnight(now: float) -> float:
    return datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _usd(v: float) -> str:
    return f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"


class Summaries:
    def __init__(self, cfg: Config, storage: Storage, sender: AlertSender):
        self.cfg = cfg
        self.storage = storage
        self.sender = sender

    def account_lines(self, now: float) -> list[str]:
        """Paper-account status for the strategy (empty if the strategy is off)."""
        if not self.cfg.strategy.enabled:
            return []
        from .strategy import Strategy
        s = self.cfg.strategy
        st = Strategy(self.cfg, self.storage).state(now)
        wk = st.week_pct
        if wk >= s.weekly_target_max_pct:
            goal = "🎯 above goal"
        elif wk >= s.weekly_target_min_pct:
            goal = "✅ goal reached"
        else:
            goal = "in progress"
        limit = ("🛑 daily loss limit reached - no new trades today" if st.limit_hit else
                 f"loss limit used ${st.loss_today:,.2f} of ${st.daily_limit_usd:,.2f}")
        return [f"📒 <b>Paper account ${st.balance:,.2f}</b> (started ${s.starting_balance_usd:,.0f})",
                f"Today {_usd(st.today_pnl)} ({st.today_pct:+.1f}%) · {limit}",
                f"This week {_usd(st.week_pnl)} (<b>{wk:+.1f}%</b>) · goal "
                f"{s.weekly_target_min_pct:g}-{s.weekly_target_max_pct:g}% · {goal}",
                f"Open trades {st.open_count}/{s.max_open_trades} · high-risk trades left today {st.high_allowance}"]

    def _since(self) -> float:
        """Trades from before a paper-account reset don't count."""
        from .account import account_start
        return account_start(self.storage)

    def lessons(self, now: float) -> str | None:
        if not (self.cfg.learning.enabled and self.cfg.strategy.enabled):
            return None
        from .learning import Learner
        return Learner(self.cfg, self.storage).lessons_text(now)

    # ------------------------------------------------------------------ scheduling
    def _due(self, key: str, every_seconds: float, now: float) -> bool:
        last = float(self.storage.get_value(key, "0") or 0)
        return now - last >= every_seconds

    def maybe_send(self, rows: list[ScanRow], now: float | None = None) -> list[str]:
        """Send whatever is due. Returns the names of what was sent (for logs/tests)."""
        now = now or time.time()
        s = self.cfg.summaries
        sent = []
        if s.digest and self._due(KEY_DIGEST, s.digest_every_minutes * 60, now):
            self.sender.send(self.digest_text(rows, now), label="HOURLY DIGEST")
            self.storage.set_value(KEY_DIGEST, str(now))
            self.storage.set_value(KEY_SKIPS, "{}")             # start counting the next period
            sent.append("digest")
        if s.pnl_chart and s.pnl_daily_time:
            today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
            hh, mm = (int(x) for x in s.pnl_daily_time.split(":"))
            due_at = datetime.fromtimestamp(now).replace(hour=hh, minute=mm, second=0).timestamp()
            if now >= due_at and self.storage.get_value(KEY_DAILY) != today:
                self.send_pnl(now, end_of_day=True)
                majors = self.majors_lines(now, daily=True) if self.cfg.majors.in_daily else []
                if majors:
                    self.sender.send("\n".join(["📊 <b>Majors bot - end of day</b>"] + majors
                                               + ["<i>Simulated - nothing was bought or sold.</i>"]),
                                     label="MAJORS BOT")
                lessons = self.lessons(now)
                if lessons:
                    self.sender.send(lessons, label="TODAY'S LESSONS")
                self.storage.set_value(KEY_DAILY, today)
                self.storage.set_value(KEY_PNL, str(now))
                sent.append("daily")
        if s.pnl_chart and self._due(KEY_PNL, s.pnl_every_hours * 3600, now):
            self.send_pnl(now)
            self.storage.set_value(KEY_PNL, str(now))
            sent.append("pnl")
        return sent

    # ------------------------------------------------------------------ digest
    def digest_text(self, rows: list[ScanRow], now: float) -> str:
        e = html.escape
        n = self.cfg.summaries.digest_top_n
        good = [r for r in rows if r.filters.passed and r.safety is not None
                and r.safety.status != STATUS_FAIL and r.composite is not None]
        good.sort(key=lambda r: r.composite.score, reverse=True)
        threshold = self.cfg.alerts.score_threshold
        if self.cfg.strategy.enabled:
            threshold = max(threshold, self.cfg.strategy.min_trade_score)
        lines = [f"🕐 <b>Top tokens right now</b> · {datetime.fromtimestamp(now):%H:%M}",
                 f"<i>Trades need a score of {threshold:.0f}+. "
                 f"These are watch-list ideas, not alerts.</i>", ""]
        if not good:
            lines.append("No tokens passed the filters and safety checks in the latest scan.")
        for i, r in enumerate(good[:n], start=1):
            s = r.snap
            safety = "✅" if r.safety.status == STATUS_PASS else "⚠️ unverified"
            name = e(s.symbol or s.token_address[:8])
            link = f' · <a href="{e(s.url, quote=True)}">chart</a>' if s.url else ""
            lines.append(f"{i}. <b>{name}</b> ({e(s.chain)}) · score <b>{r.composite.score:.0f}</b> · {safety}")
            social = f" · buzz {r.social.score:.0f}" if r.social is not None else ""
            lines.append(f"    1h {_pct(s.price_change_h1)} · 5m {_pct(s.price_change_m5)} · "
                         f"liq {_money(s.liquidity_usd)} · risk {r.composite.risk}{social}{link}")
        lines += [""] + self.funnel_lines(rows, threshold)
        alerts = self.storage.alerts_since(now - self.cfg.summaries.digest_every_minutes * 60)
        open_trades = sum(1 for r in self.storage.alerts_with_outcomes(max(now - 5 * 3600, self._since()))
                          if r["hit"] in STILL_OPEN)
        lines += ["", f"Alerts in this period: {alerts} · Paper trades still open: {open_trades}"]
        acct = self.account_lines(now)
        if acct:
            lines += [""] + acct
        if self.cfg.strategy.enabled and self.cfg.lab.enabled:
            from .lab import Lab
            lab_line = Lab(self.cfg, self.storage).status_line()
            if lab_line:
                lines.append(html.escape(lab_line))
        majors = self.majors_lines(now) if self.cfg.majors.in_digest else []
        if majors:
            lines += [""] + majors
        return "\n".join(lines)

    def majors_lines(self, now: float, daily: bool = False) -> list[str]:
        """The Freqtrade majors paper bot, if it's installed (never breaks a summary)."""
        try:
            from .majors import MajorsBot
            return MajorsBot(self.cfg).lines(now, daily=daily)
        except Exception:                      # noqa: BLE001 - a summary must still go out
            log.exception("Couldn't read the majors bot")
            return []

    def funnel_lines(self, rows: list[ScanRow], trade_min: float) -> list[str]:
        """Where tokens dropped out in the latest scan, and why tokens that
        scored well enough still weren't traded this period."""
        passed = [r for r in rows if r.filters.passed]
        checked = [r for r in passed if r.safety is not None]
        failed = sum(1 for r in checked if r.safety.status == STATUS_FAIL)
        scored = [r for r in checked if r.safety.status != STATUS_FAIL and r.composite is not None]
        alert_min = self.cfg.alerts.score_threshold
        n_alert = sum(1 for r in scored if r.composite.score >= alert_min)
        n_trade = sum(1 for r in scored if r.composite.score >= trade_min)
        best = max((r.composite.score for r in scored), default=None)
        out = [f"🔎 <b>Latest scan:</b> {len(rows)} tokens · {len(passed)} passed filters · "
               f"{len(checked)} safety-checked ({failed} failed) · {n_alert} scored {alert_min:.0f}+ · "
               f"<b>{n_trade} scored {trade_min:.0f}+</b>"
               + (f" · best {best:.0f}" if best is not None else "")]
        try:
            skips = json.loads(self.storage.get_value(KEY_SKIPS) or "{}")
        except ValueError:
            skips = {}
        if skips:
            parts = sorted(((len(v), k) for k, v in skips.items() if v), reverse=True)
            out.append("Not traded this period: " + " · ".join(f"{html.escape(k)} ({n})" for n, k in parts[:5]))
        return out

    # ------------------------------------------------------------------ P&L chart
    def pnl_today(self, now: float):
        """Finished paper trades that closed today, oldest first."""
        start = _midnight(now)
        rows = self.storage.alerts_with_outcomes(max(start - 6 * 3600, self._since()))
        done = [r for r in rows if r["hit"] in FINISHED and r["net_return_pct"] is not None
                and r["hit_ts"] and start <= r["hit_ts"] <= now]
        done.sort(key=lambda r: r["hit_ts"])
        open_ = [r for r in rows if r["hit"] in STILL_OPEN]
        return done, open_

    def send_pnl(self, now: float | None = None, end_of_day: bool = False) -> bool:
        now = now or time.time()
        done, open_ = self.pnl_today(now)
        trades = [(r["hit_ts"], (r["net_return_pct"] / 100) * (r["position_usd"] or 0),
                   r["symbol"] or "?") for r in done]
        total = sum(v for _, v, _ in trades)
        wins = sum(1 for _, v, _ in trades if v > 0)
        losses = len(trades) - wins
        when = "end of day" if end_of_day else f"today so far ({datetime.fromtimestamp(now):%H:%M})"
        all_rows = [r for r in self.storage.alerts_with_outcomes(self._since())
                    if r["hit"] in FINISHED and r["net_return_pct"] is not None]
        all_total = sum((r["net_return_pct"] / 100) * (r["position_usd"] or 0) for r in all_rows)

        caption = [f"📊 <b>Paper trading - {when}</b>"]
        if trades:
            caption.append(f"Net <b>{_usd(total)}</b> · {len(trades)} trades · {wins} wins / {losses} losses"
                           f" · win rate {wins / len(trades) * 100:.0f}%")
            best = max(trades, key=lambda t: t[1])
            worst = min(trades, key=lambda t: t[1])
            caption.append(f"Best {html.escape(best[2])} {_usd(best[1])} · Worst {html.escape(worst[2])} {_usd(worst[1])}")
        else:
            caption.append("No paper trades have finished yet today.")
        caption.append(f"Still open: {len(open_)} · All-time: {_usd(all_total)} over {len(all_rows)} trades")
        acct = self.account_lines(now)
        if acct:
            caption += acct
        caption.append("<i>Simulated - nothing was bought or sold.</i>")
        text = "\n".join(caption)

        png = None
        if trades:
            subtitle = (f"Net {_usd(total)}  ·  {len(trades)} trades  ·  {wins} wins / {losses} losses")
            png = render_pnl_chart(trades, f"Paper trading - {when}", subtitle)
        return self.sender.send_photo(png, text, save_path=CHART_PATH)
