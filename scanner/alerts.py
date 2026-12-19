"""Alerts: decide what to alert on, build the message, and deliver it.

Delivery:
  * Telegram bot (primary) - https://api.telegram.org/bot<token>/sendMessage
  * Discord webhook (optional) - POST {"content": ...} to the webhook URL
  * --dry-run prints alerts to the console instead of sending them.

Every alert is saved in the database (with the suggested trade) so phase 4
can paper-trade it. Nothing here ever places a trade.
"""
from __future__ import annotations

import html
import json
import logging
import re
import time
from dataclasses import dataclass

from .config import Config, TradeSettings
from .http import HttpClient
from .models import ScanRow, Snapshot
from .safety import FAIL, PASS, STATUS_FAIL, STATUS_PASS, STATUS_UNVERIFIED, UNKNOWN
from .storage import Storage

log = logging.getLogger(__name__)

TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
BUCKET_TELEGRAM = "telegram"
BUCKET_DISCORD = "discord"
TELEGRAM_LIMIT = 4096
DISCORD_LIMIT = 2000


# --------------------------------------------------------------------------
# suggested trade + cost estimate
# --------------------------------------------------------------------------

@dataclass
class TradeSuggestion:
    entry: float
    take_profit: float
    stop_loss: float
    position_usd: float
    fee_pct: float
    slippage_pct: float
    cost_pct: float          # fees + slippage, round trip
    costs_eat_target: bool   # costs above the configured share of the TP gain
    take_profit_pct: float = 0.0
    stop_loss_pct: float = 0.0


def estimate_slippage_pct(position_usd: float, liquidity_usd: float | None) -> float:
    """Rough round-trip price impact for a constant-product pool.

    Buying moves the price by about (size / tokens-side depth); a pool's USD
    liquidity is split about half and half, so one side ~= 2 * size / liquidity.
    Selling costs about the same again."""
    if not liquidity_usd or liquidity_usd <= 0:
        return 100.0
    return min(100.0, 2 * (2 * position_usd / liquidity_usd) * 100)


def trade_cost_pct(t: TradeSettings, position_usd: float, liquidity_usd: float | None) -> float:
    return t.round_trip_fee_pct + estimate_slippage_pct(position_usd, liquidity_usd)


def suggest_trade(snap: Snapshot, t: TradeSettings, position_usd: float | None = None,
                  take_profit_pct: float | None = None,
                  stop_loss_pct: float | None = None) -> TradeSuggestion | None:
    """Trade plan. Size/targets default to the "trade:" settings; the strategy
    passes its own (size from the paper account, targets by risk rating)."""
    if not snap.price_usd:
        return None
    size = t.position_usd if position_usd is None else position_usd
    tp_pct = t.take_profit_pct if take_profit_pct is None else take_profit_pct
    sl_pct = t.stop_loss_pct if stop_loss_pct is None else stop_loss_pct
    slip = estimate_slippage_pct(size, snap.liquidity_usd)
    cost = t.round_trip_fee_pct + slip
    return TradeSuggestion(
        entry=snap.price_usd,
        take_profit=snap.price_usd * (1 + tp_pct / 100),
        stop_loss=snap.price_usd * (1 - sl_pct / 100),
        position_usd=size,
        fee_pct=t.round_trip_fee_pct,
        slippage_pct=slip,
        cost_pct=cost,
        costs_eat_target=cost > tp_pct * t.warn_if_costs_exceed_pct_of_tp / 100,
        take_profit_pct=tp_pct,
        stop_loss_pct=sl_pct,
    )


# --------------------------------------------------------------------------
# message formatting (Telegram HTML; converted to plain text elsewhere)
# --------------------------------------------------------------------------

def _money(v: float | None) -> str:
    if v is None:
        return "?"
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(v) >= div:
            return f"${v / div:.1f}{suffix}"
    return f"${v:,.0f}"


def _price(v: float | None) -> str:
    if v is None:
        return "?"
    if v >= 1:
        return f"${v:,.4f}"
    import math
    decimals = min(18, -math.floor(math.log10(abs(v))) + 3) if v else 2
    return f"${v:.{decimals}f}"


def _pct(v: float | None) -> str:
    return "?" if v is None else f"{v:+.1f}%"


SAFETY_ICON = {PASS: "✅", FAIL: "❌", UNKNOWN: "❔"}
STATUS_TEXT = {STATUS_PASS: "PASSED", STATUS_UNVERIFIED: "UNVERIFIED ⚠️", STATUS_FAIL: "FAILED"}
SIGNAL_TEXT = {"volume_spike": "volume spike", "buy_pressure": "buyers dominating",
               "price_uptrend": "steady uptrend", "giant_candle": "one giant candle (caution)"}


def format_alert(row: ScanRow, trade: TradeSuggestion | None, cfg: Config,
                 account_line: str | None = None) -> str:
    s, mom, comp, saf = row.snap, row.momentum, row.composite, row.safety
    e = html.escape
    name = e(s.symbol or s.token_address[:8])
    lines = [
        f"🚨 <b>{name}</b> ({e(s.name)}) · {e(s.chain)}",
        f"Score <b>{comp.score:.0f}/100</b> · Risk <b>{comp.risk}</b> · Safety {STATUS_TEXT.get(saf.status, saf.status)}",
        f"<code>{e(s.token_address)}</code>",
        "",
        f"Price {_price(s.price_usd)} | 5m {_pct(s.price_change_m5)} | 1h {_pct(s.price_change_h1)}",
    ]
    vol_x = f" ({mom.volume_ratio:.1f}x normal)" if mom.volume_ratio else ""
    lines.append(f"Volume 5m {_money(s.volume_m5)} | 1h {_money(s.volume_h1)}{vol_x}")
    age = s.age_minutes()
    age_txt = "?" if age is None else (f"{age:.0f}m" if age < 120 else
                                        f"{age / 60:.0f}h" if age < 2880 else f"{age / 1440:.0f}d")
    lines.append(f"Liquidity {_money(s.liquidity_usd)} | MCap {_money(s.market_cap_usd or s.fdv_usd)} | Age {age_txt}")
    if s.buys_m5 is not None and s.sells_m5 is not None:
        ratio = f" ({mom.buy_ratio_m5 * 100:.0f}% buys)" if mom.buy_ratio_m5 is not None else ""
        lines.append(f"Buys/sells 5m: {s.buys_m5}/{s.sells_m5}{ratio}")
    if row.social is not None:
        chans = ", ".join(row.social.channels[:3])
        lines.append("Social: " + e(row.social.describe(cfg.social.recent_minutes))
                     + (f" ({e(chans)})" if chans else ""))
    else:
        lines.append("Social: no Telegram mentions" if cfg.telegram_channels.enabled
                     else "Social: not tracked (Telegram channels off)")
    if mom.signals:
        lines.append("Signals: " + ", ".join(SIGNAL_TEXT.get(x, x) for x in mom.signals))

    lines += ["", "<b>Safety</b>"]
    for c in saf.checks:
        lines.append(f"{SAFETY_ICON.get(c.status, '•')} {e(c.detail)}")

    parts = comp.parts
    breakdown = " · ".join(f"{k} {'n/a' if v is None else f'{v:.0f}'}" for k, v in parts.items())
    lines += ["", f"<b>Score breakdown</b>: {breakdown}"]
    if comp.risk_reasons:
        lines.append("Risk factors: " + ", ".join(comp.risk_reasons))

    if trade:
        tp_pct = trade.take_profit_pct or cfg.trade.take_profit_pct
        sl_pct = trade.stop_loss_pct or cfg.trade.stop_loss_pct
        title = ("💡 <b>Suggested trade</b> <i>(your strategy, " + e(comp.risk.lower()) + " risk - you decide)</i>"
                 if account_line else "💡 <b>Suggested trade</b> <i>(a suggestion only - you decide)</i>")
        lines += [
            "",
            title,
            f"Entry ~{_price(trade.entry)}",
            f"Take profit {_price(trade.take_profit)} (+{tp_pct:g}%)",
            f"Stop loss {_price(trade.stop_loss)} (-{sl_pct:g}%)",
            f"Size ${trade.position_usd:,.2f}",
            f"Est. costs ~{trade.cost_pct:.1f}% round trip "
            f"(fees {trade.fee_pct:g}% + slippage ~{trade.slippage_pct:.1f}%) vs +{tp_pct:g}% target",
        ]
        s_cfg = cfg.strategy
        if account_line and s_cfg.runner_enabled:
            lines.append(f"🏃 If momentum is still strong at +{tp_pct:g}%, hold with a trailing stop "
                         f"{s_cfg.runner_trail_pct:g}% below the peak (never below +{tp_pct:g}%).")
        if trade.costs_eat_target:
            lines.append("⚠️ <b>Costs would eat most of the profit target</b> - consider skipping or a smaller size")

    if account_line:
        lines += ["", "📒 " + e(account_line)]
    if s.url:
        lines += ["", f'<a href="{e(s.url, quote=True)}">Chart on DexScreener</a>']
    return "\n".join(lines)


def to_plain(text_html: str) -> str:
    text = re.sub(r'<a href="([^"]+)">([^<]+)</a>', r"\2: \1", text_html)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


# --------------------------------------------------------------------------
# delivery
# --------------------------------------------------------------------------

class AlertSender:
    def __init__(self, cfg: Config, http: HttpClient, dry_run: bool):
        self.cfg = cfg
        self.http = http
        self.dry_run = dry_run
        http.add_bucket(BUCKET_TELEGRAM, 20)
        http.add_bucket(BUCKET_DISCORD, 20)
        sec = cfg.secrets
        self.telegram_ready = bool(cfg.alerts.telegram and sec.get("TELEGRAM_BOT_TOKEN")
                                   and sec.get("TELEGRAM_CHAT_ID"))
        self.discord_ready = bool(cfg.alerts.discord and sec.get("DISCORD_WEBHOOK_URL"))

    def setup_problems(self) -> list[str]:
        sec, a = self.cfg.secrets, self.cfg.alerts
        problems = []
        if a.telegram and not (sec.get("TELEGRAM_BOT_TOKEN") and sec.get("TELEGRAM_CHAT_ID")):
            problems.append("Telegram is switched on but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID "
                            "are missing from .env")
        if a.discord and not sec.get("DISCORD_WEBHOOK_URL"):
            problems.append("Discord is switched on but DISCORD_WEBHOOK_URL is missing from .env")
        if not a.telegram and not a.discord:
            problems.append("Both telegram and discord are false in config.yaml")
        return problems

    def send(self, text_html: str, label: str = "ALERT") -> bool:
        """Deliver to every configured channel. True if at least one worked."""
        if self.dry_run:
            from .display import console
            console.rule(f"[bold yellow]{label} (dry run - not sent)[/bold yellow]")
            console.print(to_plain(text_html), markup=False, highlight=False)
            console.rule()
            return False
        ok = False
        if self.telegram_ready:
            ok |= self._telegram(text_html) is None
        if self.discord_ready:
            ok |= self._discord(to_plain(text_html)) is None
        if not (self.telegram_ready or self.discord_ready):
            from .display import console
            console.rule(f"[bold yellow]{label} (no delivery set up - shown here)[/bold yellow]")
            console.print(to_plain(text_html), markup=False, highlight=False)
            console.rule()
        return ok

    def send_photo(self, png: bytes | None, caption_html: str, save_path=None) -> bool:
        """Send a chart image with a caption (text only if there's no image)."""
        if png and save_path is not None:
            try:
                save_path.parent.mkdir(parents=True, exist_ok=True)
                save_path.write_bytes(png)
            except OSError:
                log.warning("Couldn't save chart to %s", save_path)
        if self.dry_run or not (self.telegram_ready or self.discord_ready):
            from .display import console
            note = f"\n(chart saved to {save_path})" if png and save_path is not None else ""
            console.rule("[bold yellow]SUMMARY (not sent)[/bold yellow]")
            console.print(to_plain(caption_html) + note, markup=False, highlight=False)
            console.rule()
            return False
        if png is None:
            return self.send(caption_html)
        ok = False
        if self.telegram_ready:
            ok |= self._telegram_photo(png, caption_html) is None
        if self.discord_ready:
            status, _ = self.http.post_multipart_status(
                self.cfg.secrets["DISCORD_WEBHOOK_URL"].strip(),
                {"content": to_plain(caption_html)[:DISCORD_LIMIT]},
                {"file": ("pnl.png", png, "image/png")}, bucket=BUCKET_DISCORD, expected=(400, 401, 404))
            ok |= status in (200, 204)
        return ok

    def _telegram_photo(self, png: bytes, caption_html: str) -> str | None:
        sec = self.cfg.secrets
        url = TELEGRAM_URL.format(token=sec["TELEGRAM_BOT_TOKEN"].strip()).replace("/sendMessage", "/sendPhoto")
        status, data = self.http.post_multipart_status(
            url, {"chat_id": sec["TELEGRAM_CHAT_ID"].strip(), "caption": caption_html[:1024],
                  "parse_mode": "HTML"},
            {"photo": ("pnl.png", png, "image/png")}, bucket=BUCKET_TELEGRAM, expected=(400, 401, 403, 404))
        if status == 200 and isinstance(data, dict) and data.get("ok"):
            return None
        log.warning("Telegram photo failed (%s): %s", status, (data or {}).get("description") if isinstance(data, dict) else "")
        return "photo failed"

    def _telegram(self, text_html: str) -> str | None:
        """Returns None on success, else a plain-English error."""
        sec = self.cfg.secrets
        url = TELEGRAM_URL.format(token=sec["TELEGRAM_BOT_TOKEN"].strip())
        body = {"chat_id": sec["TELEGRAM_CHAT_ID"].strip(), "text": text_html[:TELEGRAM_LIMIT],
                "parse_mode": "HTML", "disable_web_page_preview": True}
        status, data = self.http.post_json_status(url, body, bucket=BUCKET_TELEGRAM,
                                                  expected=(400, 401, 403, 404))
        if status == 200 and isinstance(data, dict) and data.get("ok"):
            return None
        desc = str((data or {}).get("description", "")) if isinstance(data, dict) else ""
        if status in (401, 404):
            err = "Telegram rejected the bot token - check TELEGRAM_BOT_TOKEN in .env"
        elif status == 400 and "chat not found" in desc.lower():
            err = ("Telegram says the chat wasn't found - check TELEGRAM_CHAT_ID in .env, "
                   "and make sure you pressed Start in your bot's chat")
        elif status == 403:
            err = "Telegram says the bot was blocked - open your bot's chat and press Start/Unblock"
        elif status is None:
            err = "Couldn't reach Telegram (network problem)"
        else:
            err = f"Telegram error {status}: {desc or 'unknown'}"
        log.warning(err)
        return err

    def _discord(self, text: str) -> str | None:
        status, _ = self.http.post_json_status(self.cfg.secrets["DISCORD_WEBHOOK_URL"].strip(),
                                               {"content": text[:DISCORD_LIMIT]},
                                               bucket=BUCKET_DISCORD, expected=(400, 401, 404))
        if status in (200, 204):
            return None
        err = ("Discord rejected the webhook - check DISCORD_WEBHOOK_URL in .env"
               if status in (401, 404) else f"Discord error {status}")
        log.warning(err)
        return err

    def send_test(self) -> list[str]:
        """Send a test message; returns a list of result lines for the user."""
        msg = ("✅ <b>Crypto Momentum Scanner</b> test message.\n"
               "If you can read this, alerts will reach you here. "
               "This tool never trades - it only sends suggestions.")
        results = [f"Problem: {p}" for p in self.setup_problems()]
        if self.telegram_ready:
            err = self._telegram(msg)
            results.append("Telegram: test message sent - check your phone!" if err is None
                           else f"Telegram: FAILED - {err}")
        if self.discord_ready:
            err = self._discord(to_plain(msg))
            results.append("Discord: test message sent." if err is None else f"Discord: FAILED - {err}")
        return results


KEY_SKIPS = "skip_reasons"


def skip_key(reason: str) -> str:
    """Group skip reasons: drop the numbers that differ token to token."""
    if reason.startswith("score "):
        return "score below the trade minimum"
    if reason.startswith("learned caution"):
        return "learned caution (a losing pattern)"
    if reason.startswith("time machine"):
        return "time machine: replays lost money"
    return re.sub(r"\s*\(.*\)", "", reason).strip()


# --------------------------------------------------------------------------
# deciding what to alert on
# --------------------------------------------------------------------------

class AlertManager:
    def __init__(self, cfg: Config, storage: Storage, http: HttpClient, dry_run: bool,
                 safety_checker=None, geckoterminal=None):
        self.cfg = cfg
        self.storage = storage
        self.sender = AlertSender(cfg, http, dry_run)
        self.dry_run = dry_run
        self.safety_checker = safety_checker
        from .strategy import Strategy
        self.strategy = Strategy(cfg, storage) if cfg.strategy.enabled else None
        from .timemachine import TimeMachine
        self.timemachine = (TimeMachine(cfg, geckoterminal)
                            if cfg.timemachine.enabled and geckoterminal is not None else None)

    def _skip(self, row: ScanRow, reason: str) -> None:
        """Remember why a token wasn't traded (one entry per token and reason),
        for the 'why no trades' line in the hourly digest."""
        log.info("Strategy skipped %s %s: %s", row.snap.chain, row.snap.symbol, reason)
        key = skip_key(reason)
        try:
            data = json.loads(self.storage.get_value(KEY_SKIPS) or "{}")
        except ValueError:
            data = {}
        tokens = data.setdefault(key, [])
        token = f"{row.snap.chain}:{row.snap.token_address}"
        if token not in tokens and len(tokens) < 500:
            tokens.append(token)
            self.storage.set_value(KEY_SKIPS, json.dumps(data))

    def eligible(self, row: ScanRow, now: float) -> str | None:
        """None if the row should alert, else the reason it shouldn't."""
        a = self.cfg.alerts
        if not row.filters.passed:
            return "basic filters"
        if row.safety is None:
            return "not safety-checked yet"
        if row.safety.status == STATUS_FAIL:
            return "failed safety"
        if row.safety.status == STATUS_UNVERIFIED and not a.send_unverified:
            return "unverified"
        if self.safety_checker and not self.safety_checker.is_fresh(row.safety, now):
            return "safety result is stale (re-check pending)"
        if row.composite is None or row.composite.score < a.score_threshold:
            return "score below threshold"
        last = self.storage.last_alert(row.snap.chain, row.snap.token_address)
        if last is not None and now - last["ts"] < a.cooldown_minutes * 60:
            if row.composite.score < (last["score"] or 0) + a.realert_score_jump:
                return "cooldown"
        return None

    def process(self, rows: list[ScanRow], now: float | None = None) -> list[int]:
        now = now or time.time()
        if not self.cfg.alerts.instant:
            return []
        ready = [r for r in rows if self.eligible(r, now) is None]
        ready.sort(key=lambda r: r.composite.score, reverse=True)
        if self.timemachine is not None:
            self.timemachine.new_scan()
        if self.strategy is None:
            return [self._plain_alert(r, now) for r in ready[: self.cfg.alerts.max_alerts_per_scan]]

        state = self.strategy.state(now)
        if state.limit_hit:
            self._notify_daily_limit(state, now)
            return []
        limit = self.cfg.alerts.max_alerts_per_scan
        sent_ids: list[int] = []
        sent_ids += self._fill_pending(rows, state, now, limit)
        mode = self.strategy.lab.live_variant().entry
        pending = {(p["chain"], p["token_address"]) for p in self.storage.pending_entries()}
        for row in ready:
            if len(sent_ids) >= limit:
                break
            key = (row.snap.chain, row.snap.token_address)
            if mode == "now":
                alert_id = self._open(row, state, now)
                if alert_id is not None:
                    sent_ids.append(alert_id)
                continue
            if key in pending:
                continue
            pre = self.strategy.decide(row, state, self._cost_fn(row), now)
            if not pre.ok:
                self._skip(row, pre.reason)
                continue
            e = self.cfg.entry
            window = e.pullback_window_minutes if mode == "pullback" else e.confirm_window_minutes
            self.storage.add_pending_entry(
                chain=key[0], token_address=key[1], mode=mode, signal_ts=now,
                signal_price=row.snap.price_usd, high_price=row.snap.price_usd,
                score=row.composite.score, expires=now + window * 60)
            self._skip(row, "waiting for a pullback" if mode == "pullback" else "waiting for confirmation")
        return sent_ids

    def _cost_fn(self, row: ScanRow):
        liq = row.snap.liquidity_usd
        return lambda size: trade_cost_pct(self.cfg.trade, size, liq)

    def _fill_pending(self, rows: list[ScanRow], state, now: float, limit: int) -> list[int]:
        """Pullback / confirm entries: buy when the entry rule says so (the
        same rule the strategy lab tests), drop them when the window passes."""
        from .lab import entry_step
        by_key = {(r.snap.chain, r.snap.token_address): r for r in rows}
        ids: list[int] = []
        for p in self.storage.pending_entries():
            key = (p["chain"], p["token_address"])
            row = by_key.get(key)
            if row is None or not row.snap.price_usd:
                if now > p["expires"]:
                    self.storage.drop_pending_entry(*key)
                continue
            if row.safety is None or row.safety.status == STATUS_FAIL:
                self.storage.drop_pending_entry(*key)
                continue
            what, val = entry_step(self.cfg, p["mode"], p["signal_ts"], p["signal_price"],
                                   p["high_price"], now, row.snap.price_usd)
            if what == "wait":
                self.storage.update_pending_high(*key, val)
                continue
            if what == "fill" and len(ids) >= limit:
                continue                       # alert limit for this scan reached: try next scan
            self.storage.drop_pending_entry(*key)
            if what == "drop":
                self._skip(row, "no clean pullback in time" if p["mode"] == "pullback"
                           else "not confirmed in time")
                continue
            alert_id = self._open(row, state, now, score_override=p["score"],
                                  note=f"entered on a {p['mode']} after a score-{p['score']:.0f} signal "
                                       f"at {_price(p['signal_price'])}")
            if alert_id is not None:
                ids.append(alert_id)
        self.storage.commit()
        return ids

    def _open(self, row: ScanRow, state, now: float, score_override: float | None = None,
              note: str = "") -> int | None:
        """Run the strategy rules on one token and, if they pass, open the paper trade + alert."""
        vol = None
        if self.strategy.lab.live_variant().exit == "volatility":
            from .lab import typical_move
            series = self.storage.price_series(row.snap.chain, row.snap.token_address, now - 3700, now)
            vol = typical_move(series + [(now, row.snap.price_usd)], now)
        decision = self.strategy.decide(row, state, self._cost_fn(row), now,
                                        score_override=score_override, vol_pct=vol)
        if not decision.ok:
            self._skip(row, decision.reason)
            return None
        trade = suggest_trade(row.snap, self.cfg.trade, decision.position_usd,
                              decision.take_profit_pct, decision.stop_loss_pct)
        if trade is None:
            return None
        tm = None
        if self.timemachine is not None:
            tm = self.timemachine.check(row.snap, decision.take_profit_pct,
                                        decision.stop_loss_pct, trade.cost_pct, now)
            if self.timemachine.blocks(tm):
                self._skip(row, f"time machine: replays averaged {tm.expected_pct:+.1f}% "
                                f"(target first {tm.tp_first:.0f}%, stop first {tm.sl_first:.0f}%)")
                return None
            if decision.features is not None:
                decision.features.update(
                    tm_ok=tm.ok, tm_expected=round(tm.expected_pct, 2) if tm.ok else None,
                    tm_tp_first=round(tm.tp_first, 1) if tm.ok else None)
        if decision.features is not None:
            decision.features.update(vol_pct=vol, entry_mode=self.strategy.lab.live_variant().entry)
        self.strategy.register(state, row, decision, trade.cost_pct)
        account_line = self.strategy.status_line(state)
        if note:
            account_line += f"\n🧪 {note}"
        if decision.learn_note:
            account_line += f"\n🧠 {decision.learn_note}"
        if tm is not None:
            account_line += f"\n⏳ {tm.short()}"
        extra = dict(strategy_trade=1, trail_pct=self.cfg.strategy.runner_trail_pct,
                     runner_hold_hours=self.cfg.strategy.runner_max_hold_hours,
                     features=json.dumps(decision.features), learn_adjust=decision.learn_adjust)
        return self._record(row, trade, account_line, now, extra)

    def _plain_alert(self, row: ScanRow, now: float) -> int:
        from .learning import features_from_row
        trade = suggest_trade(row.snap, self.cfg.trade)
        return self._record(row, trade, None, now, dict(features=json.dumps(features_from_row(row, now))))

    def _record(self, row: ScanRow, trade, account_line, now: float, extra: dict) -> int:
        text = format_alert(row, trade, self.cfg, account_line)
        signals = list(row.momentum.signals) + sorted(row.feeds) + [f"safety_{row.safety.status.lower()}"]
        if row.social is not None and row.social.score >= 50:
            signals.append("social_buzz")
        alert_id = self.storage.add_alert(
            ts=now, chain=row.snap.chain, token_address=row.snap.token_address,
            symbol=row.snap.symbol, score=row.composite.score,
            score_breakdown=json.dumps(row.composite.parts), signals=json.dumps(signals),
            safety_status=row.safety.status, safety_details=row.safety.to_json(),
            price_usd=row.snap.price_usd,
            take_profit_usd=trade.take_profit if trade else None,
            stop_loss_usd=trade.stop_loss if trade else None,
            position_usd=trade.position_usd if trade else None,
            est_cost_pct=trade.cost_pct if trade else None,
            message=text, pair_address=row.snap.pair_address,
            liquidity_usd=row.snap.liquidity_usd, risk=row.composite.risk,
            dry_run=int(self.dry_run), **extra,
        )
        if self.sender.send(text):
            self.storage.mark_delivered(alert_id)
        log.info("ALERT %s %s score=%.0f safety=%s (id %d)", row.snap.chain, row.snap.symbol,
                 row.composite.score, row.safety.status, alert_id)
        return alert_id

    def _notify_daily_limit(self, state, now: float) -> None:
        """Tell the user once per day that the loss limit stopped new trades."""
        from datetime import datetime
        today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        if self.storage.get_value("limit_notice_date") == today:
            return
        self.storage.set_value("limit_notice_date", today)
        pct = self.cfg.strategy.daily_loss_limit_pct
        self.sender.send(
            f"🛑 <b>Daily loss limit reached</b>\n"
            f"Today: -${state.loss_today:,.2f} (limit ${state.daily_limit_usd:,.2f} = {pct:g}% of "
            f"${state.day_start_balance:,.2f}).\n"
            f"No new paper trades until midnight. Open trades keep running to their exits.\n"
            f"Paper account: ${state.balance:,.2f}", label="DAILY LIMIT")
        log.warning("Daily loss limit reached: -$%.2f of $%.2f", state.loss_today, state.daily_limit_usd)
