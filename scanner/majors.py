"""Read the "majors" paper bot (Freqtrade) for the digest and `scanner majors`.

The majors bot is a separate program (see majors/ and 'scanner majors-install')
that paper-trades big coins on Kraken prices. This module only READS its
results through Freqtrade's local web API (127.0.0.1 - never reachable from
the internet) and its strategy-test file. It can't place, change or cancel
anything.

    python -m scanner.majors       status, results, open and recent trades
"""
from __future__ import annotations

import html
import json
import sys
from datetime import datetime
from pathlib import Path

import httpx

from .config import PROJECT_ROOT, Config, ConfigError, load_config

USER_DATA = PROJECT_ROOT / "majors" / "user_data"
API_FILE = USER_DATA / "api.json"        # written by the installer (random login, chmod 600)
LAB_FILE = USER_DATA / "lab.json"        # written by 'scanner majors-test'


def _usd(v: float) -> str:
    return f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"


def _midnight(now: float) -> float:
    return datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class MajorsBot:
    def __init__(self, cfg: Config, api_file: Path | None = None, lab_file: Path | None = None,
                 transport: httpx.BaseTransport | None = None):
        self.cfg = cfg
        self.api_file = Path(api_file or API_FILE)
        self.lab_file = Path(lab_file or LAB_FILE)
        self.transport = transport
        self.error = ""

    # ------------------------------------------------------------------ access
    @property
    def installed(self) -> bool:
        return self.cfg.majors.enabled and self.api_file.exists()

    def _login(self) -> tuple[str, tuple[str, str]] | None:
        try:
            api = json.loads(self.api_file.read_text(encoding="utf-8"))["api_server"]
            host = api.get("listen_ip_address") or "127.0.0.1"
            if host in ("0.0.0.0", "::"):
                host = "127.0.0.1"
            return f"http://{host}:{int(api.get('listen_port', 8080))}/api/v1", \
                (str(api["username"]), str(api["password"]))
        except (OSError, ValueError, KeyError, TypeError):
            self.error = "its login file majors/user_data/api.json is missing or damaged"
            return None

    def snapshot(self) -> dict | None:
        """Everything the reports need, or None if the bot isn't answering."""
        login = self._login()
        if not login:
            return None
        base, auth = login
        out = {}
        try:
            with httpx.Client(auth=auth, timeout=self.cfg.majors.timeout_seconds,
                              transport=self.transport) as c:
                for key, path in (("config", "show_config"), ("profit", "profit"),
                                  ("balance", "balance"), ("open", "status"),
                                  ("trades", "trades?limit=500&order_by_id=false")):
                    r = c.get(f"{base}/{path}")
                    r.raise_for_status()
                    out[key] = r.json()
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            self.error = ("the login was refused - run 'scanner majors-install' again"
                          if code == 401 else f"it answered with error {code}")
            return None
        except (httpx.HTTPError, ValueError) as exc:
            self.error = f"it isn't answering ({type(exc).__name__})"
            return None
        trades = out["trades"]
        out["trades"] = trades.get("trades", []) if isinstance(trades, dict) else list(trades or [])
        return out

    # ------------------------------------------------------------------ numbers
    @staticmethod
    def closed_since(snap: dict, since: float) -> list[dict]:
        rows = []
        for t in snap.get("trades", []):
            ts = t.get("close_timestamp")
            if t.get("is_open") or not ts:
                continue
            if ts / 1000 >= since:
                rows.append(t)
        rows.sort(key=lambda t: t["close_timestamp"])
        return rows

    @staticmethod
    def profit_of(t: dict) -> float:
        v = t.get("close_profit_abs")
        if v is None:
            v = t.get("profit_abs")
        return float(v or 0.0)

    def summary(self, snap: dict, now: float) -> dict:
        cfg_ = snap.get("config", {})
        prof = snap.get("profit", {})
        bal = snap.get("balance", {})
        today = self.closed_since(snap, _midnight(now))
        total = float(bal.get("total") or 0.0)
        # Freqtrade's "starting_capital" leaves out the 1% it keeps back for fees, so
        # work the start out from today's balance minus everything gained or lost.
        if "profit_all_coin" in prof and total:
            start = total - float(prof.get("profit_all_coin") or 0.0)
        else:
            start = float(bal.get("starting_capital") or 0.0)
        max_open = cfg_.get("max_open_trades")
        if isinstance(max_open, float) and max_open.is_integer():
            max_open = int(max_open)
        closed = int(prof.get("closed_trade_count") or 0)
        wins = int(prof.get("winning_trades") or 0)
        return {
            "dry_run": bool(cfg_.get("dry_run", False)),
            "strategy": cfg_.get("strategy") or "?",
            "exchange": cfg_.get("exchange") or "?",
            "state": str(cfg_.get("state") or ""),
            "max_open": max_open,
            "open": len(snap.get("open") or []),
            "start": start,
            "balance": total,
            "total_pct": ((total - start) / start * 100) if start else 0.0,
            "today_pnl": sum(self.profit_of(t) for t in today),
            "today_n": len(today),
            "today_wins": sum(1 for t in today if self.profit_of(t) > 0),
            "closed": closed,
            "win_pct": (wins / closed * 100) if closed else None,
            "closed_pnl": float(prof.get("profit_closed_coin") or 0.0),
            "profit_factor": prof.get("profit_factor"),
            "max_dd_pct": float(prof.get("max_drawdown") or 0.0) * 100,
        }

    def lab(self) -> dict | None:
        try:
            return json.loads(self.lab_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    # ------------------------------------------------------------------ Telegram lines
    def lines(self, now: float, daily: bool = False) -> list[str]:
        """HTML lines for the digest / end-of-day summary. Empty if not installed."""
        if not self.installed:
            return []
        snap = self.snapshot()
        if snap is None:
            return [f"🏦 <b>Majors bot</b>: {html.escape(self.error, quote=False)}. Check with 'scanner majors-status'."]
        s = self.summary(snap, now)
        out = []
        if not s["dry_run"]:
            out.append("⚠️ <b>The majors bot is NOT in paper mode.</b> It was set up to be paper-only - "
                       "run 'scanner majors-stop' now.")
        state = "" if s["state"] in ("", "running", "State.RUNNING", "RUNNING") else f" · {html.escape(s['state'], quote=False)}"
        out.append(f"🏦 <b>Majors bot</b> (paper · {html.escape(s['strategy'], quote=False)} · "
                   f"{html.escape(s['exchange'].capitalize(), quote=False)}){state}")
        wins = f" ({s['win_pct']:.0f}% wins)" if s["win_pct"] is not None else ""
        if daily:
            out.append(f"Today {_usd(s['today_pnl'])} over {s['today_n']} closed trades "
                       f"({s['today_wins']} wins) · balance ${s['balance']:,.2f} "
                       f"({s['total_pct']:+.1f}% since start)")
        else:
            out.append(f"Balance ${s['balance']:,.2f} ({s['total_pct']:+.1f}%) · today {_usd(s['today_pnl'])}"
                       f" · open {s['open']}/{s['max_open']} · {s['closed']} closed{wins}")
        lab = self.lab_line()
        if lab:
            out.append(html.escape(lab, quote=False))
        return out

    def lab_line(self) -> str | None:
        lab = self.lab()
        if not lab:
            return None
        when = datetime.fromtimestamp(lab.get("ran_at", 0)).strftime("%b %d")
        if lab.get("note"):
            return f"🧪 Majors lab ({when}): not tested yet - {lab['note']}"
        parts = []
        hold = None
        for name, r in (lab.get("results") or {}).items():
            f = r.get("full") or {}
            parts.append(f"{name} {r.get('verdict', '?')} {f.get('profit_pct', 0):+.1f}%")
            hold = f.get("market_change_pct", hold)
        tail = f" · holding {hold:+.1f}%" if hold is not None else ""
        return f"🧪 Majors lab ({when}, {lab.get('days', 0):g} days): " + " · ".join(parts) + tail


# ---------------------------------------------------------------------- CLI
def _fmt_ts(ms) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%m-%d %H:%M") if ms else "-"


def print_status(bot: MajorsBot, now: float, out=print) -> int:
    if not bot.api_file.exists():
        out("The majors bot isn't installed. Install it with:  scanner majors-install")
        return 1
    snap = bot.snapshot()
    if snap is None:
        out(f"The majors bot is installed but {bot.error}.")
        out("Check it with 'scanner majors-status' and 'scanner majors-logs'.")
        lab = bot.lab_line()
        if lab:
            out(lab)
        return 1
    s = bot.summary(snap, now)
    out("MAJORS BOT - paper trading big coins with Freqtrade (nothing real is bought or sold)")
    if not s["dry_run"]:
        out("!!! WARNING: it is NOT in paper mode. Run 'scanner majors-stop' now. !!!")
    out(f"Strategy {s['strategy']} on {s['exchange']} · state {s['state'] or '?'}")
    out(f"Balance ${s['balance']:,.2f} (started ${s['start']:,.2f}, {s['total_pct']:+.1f}%)")
    pf = s["profit_factor"]
    out(f"Closed trades {s['closed']}"
        + (f" · {s['win_pct']:.0f}% wins" if s["win_pct"] is not None else "")
        + f" · closed profit {_usd(s['closed_pnl'])}"
        + (f" · profit factor {pf:.2f}" if isinstance(pf, (int, float)) and pf else "")
        + f" · worst drawdown {s['max_dd_pct']:.1f}%")
    out(f"Today {_usd(s['today_pnl'])} over {s['today_n']} closed trades")
    out("")
    out(f"Open trades ({s['open']}/{s['max_open']}):")
    for t in snap.get("open") or []:
        out(f"  {t.get('pair', '?'):<10} opened {_fmt_ts(t.get('open_timestamp'))}  "
            f"stake ${float(t.get('stake_amount') or 0):,.2f}  "
            f"now {float(t.get('profit_pct') or (t.get('profit_ratio') or 0) * 100):+.2f}%")
    if not snap.get("open"):
        out("  none")
    recent = bot.closed_since(snap, 0)[-10:]
    out("")
    out("Last closed trades:")
    for t in reversed(recent):
        out(f"  {t.get('pair', '?'):<10} closed {_fmt_ts(t.get('close_timestamp'))}  "
            f"{float(t.get('close_profit') or 0) * 100:+.2f}%  {_usd(bot.profit_of(t))}  "
            f"({t.get('exit_reason') or '-'})")
    if not recent:
        out("  none yet")
    lab = bot.lab_line()
    out("")
    out(lab or "🧪 Majors lab: not run yet - try 'scanner majors-test'.")
    return 0


def main(argv=None) -> int:
    import time
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"Settings problem: {exc}")
        return 1
    return print_status(MajorsBot(cfg), time.time())


if __name__ == "__main__":
    sys.exit(main())
