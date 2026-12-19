"""SQLite storage: tokens, snapshots, mentions, alerts, outcomes.

The mentions / alerts / outcomes tables are created now so the database
layout is stable; they are filled in by later phases.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import asdict, fields
from pathlib import Path

from .models import Snapshot

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    chain              TEXT NOT NULL,
    token_address      TEXT NOT NULL,
    symbol             TEXT,
    name               TEXT,
    first_seen         REAL NOT NULL,
    last_seen_in_feed  REAL NOT NULL,
    last_feeds         TEXT,
    PRIMARY KEY (chain, token_address)
);

CREATE TABLE IF NOT EXISTS snapshots (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                REAL NOT NULL,
    chain             TEXT NOT NULL,
    token_address     TEXT NOT NULL,
    symbol            TEXT,
    name              TEXT,
    pair_address      TEXT,
    dex               TEXT,
    url               TEXT,
    source            TEXT,
    price_usd         REAL,
    price_change_m5   REAL,
    price_change_h1   REAL,
    price_change_h6   REAL,
    volume_m5         REAL,
    volume_h1         REAL,
    volume_h6         REAL,
    volume_h24        REAL,
    buys_m5           INTEGER,
    sells_m5          INTEGER,
    buys_h1           INTEGER,
    sells_h1          INTEGER,
    liquidity_usd     REAL,
    fdv_usd           REAL,
    market_cap_usd    REAL,
    pair_created_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_snapshots_token_ts ON snapshots (chain, token_address, ts);
CREATE INDEX IF NOT EXISTS idx_snapshots_ts ON snapshots (ts);

CREATE TABLE IF NOT EXISTS safety_checks (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             REAL NOT NULL,
    chain          TEXT NOT NULL,
    token_address  TEXT NOT NULL,
    status         TEXT NOT NULL,      -- PASS / FAIL / UNVERIFIED
    details        TEXT                -- JSON: individual checks + sources
);
CREATE INDEX IF NOT EXISTS idx_safety_token_ts ON safety_checks (chain, token_address, ts);

CREATE TABLE IF NOT EXISTS mentions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             REAL NOT NULL,
    source         TEXT NOT NULL,      -- reddit / telegram / ...
    channel        TEXT,               -- subreddit or channel name
    author         TEXT,
    author_age_days REAL,
    chain          TEXT,
    token_address  TEXT,
    ticker         TEXT,
    match_type     TEXT,               -- address / ticker
    text_hash      TEXT,
    url            TEXT
);
CREATE INDEX IF NOT EXISTS idx_mentions_token_ts ON mentions (chain, token_address, ts);
CREATE INDEX IF NOT EXISTS idx_mentions_ticker_ts ON mentions (ticker, ts);
CREATE INDEX IF NOT EXISTS idx_mentions_ts ON mentions (ts);

CREATE TABLE IF NOT EXISTS alerts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    ts               REAL NOT NULL,
    chain            TEXT NOT NULL,
    token_address    TEXT NOT NULL,
    symbol           TEXT,
    score            REAL,
    score_breakdown  TEXT,             -- JSON
    signals          TEXT,             -- JSON list of signals that fired
    safety_status    TEXT,             -- PASS / UNVERIFIED
    safety_details   TEXT,             -- JSON
    price_usd        REAL,
    take_profit_usd  REAL,
    stop_loss_usd    REAL,
    position_usd     REAL,
    est_cost_pct     REAL,
    message          TEXT,
    delivered        INTEGER DEFAULT 0,
    pair_address     TEXT,
    liquidity_usd    REAL,
    risk             TEXT,
    dry_run          INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_alerts_token_ts ON alerts (chain, token_address, ts);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS alert_prices (
    alert_id  INTEGER NOT NULL REFERENCES alerts(id),
    ts        REAL NOT NULL,
    price_usd REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alert_prices ON alert_prices (alert_id, ts);

CREATE TABLE IF NOT EXISTS outcomes (
    alert_id         INTEGER PRIMARY KEY REFERENCES alerts(id),
    price_5m         REAL,
    price_15m        REAL,
    price_60m        REAL,
    price_4h         REAL,
    hit              TEXT,             -- TP / SL / OPEN / EXPIRED
    hit_ts           REAL,
    gross_return_pct REAL,
    net_return_pct   REAL,
    updated_ts       REAL
);

-- Self-learning: one review per closed strategy trade.
CREATE TABLE IF NOT EXISTS trade_reviews (
    alert_id        INTEGER PRIMARY KEY REFERENCES alerts(id),
    ts              REAL NOT NULL,      -- when the review was (re)written
    final           INTEGER DEFAULT 0,  -- 1 = after-exit watching finished
    mfe_pct         REAL,               -- best gain seen while the trade was open
    mae_pct         REAL,               -- worst dip seen while the trade was open
    after_high_pct  REAL,               -- best price after the exit (vs entry)
    after_low_pct   REAL,               -- worst price after the exit (vs entry)
    minutes_to_exit REAL,
    tags            TEXT,               -- JSON list
    positives       TEXT,               -- JSON list of sentences
    negatives       TEXT,               -- JSON list of sentences
    lesson          TEXT,
    sent            INTEGER DEFAULT 0
);

-- Strategy lab: every moment a token qualified (score >= lab.watch_min_score,
-- filters passed, safety not failed), rebuilt from the stored snapshots.
CREATE TABLE IF NOT EXISTS lab_signals (
    chain          TEXT NOT NULL,
    token_address  TEXT NOT NULL,
    ts             REAL NOT NULL,
    price_usd      REAL NOT NULL,
    score          REAL NOT NULL,
    risk           TEXT,
    liquidity_usd  REAL,
    vol_pct        REAL,               -- typical 5-minute move (percent), NULL if too little history
    PRIMARY KEY (chain, token_address, ts)
);
CREATE INDEX IF NOT EXISTS idx_lab_signals_ts ON lab_signals (ts);

-- Tokens the lab keeps pricing for 4.5 hours after they qualified, so it
-- can see how a trade would have ended.
CREATE TABLE IF NOT EXISTS lab_watch (
    chain          TEXT NOT NULL,
    token_address  TEXT NOT NULL,
    until          REAL NOT NULL,
    PRIMARY KEY (chain, token_address)
);

-- Live trades waiting for their entry (pullback / confirm modes).
CREATE TABLE IF NOT EXISTS pending_entries (
    chain          TEXT NOT NULL,
    token_address  TEXT NOT NULL,
    mode           TEXT NOT NULL,
    signal_ts      REAL NOT NULL,
    signal_price   REAL NOT NULL,
    high_price     REAL NOT NULL,
    score          REAL NOT NULL,
    expires        REAL NOT NULL,
    PRIMARY KEY (chain, token_address)
);

-- Every change the learner made (or suggested), with the reason.
CREATE TABLE IF NOT EXISTS learning_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    kind    TEXT NOT NULL,              -- exits / pattern / note
    change  TEXT NOT NULL,
    reason  TEXT
);
"""

_SNAPSHOT_COLS = [f.name for f in fields(Snapshot)]

# Columns added after a table was first released: (table, column, type).
# Older databases get them added automatically on startup.
_MIGRATIONS = [
    ("alerts", "pair_address", "TEXT"),
    ("alerts", "liquidity_usd", "REAL"),
    ("alerts", "risk", "TEXT"),
    ("alerts", "dry_run", "INTEGER DEFAULT 0"),
    ("alerts", "strategy_trade", "INTEGER DEFAULT 0"),   # 1 = a trade in the strategy's paper account
    ("alerts", "runner_state", "INTEGER"),               # NULL undecided, 0 normal exit, 1 runner
    ("alerts", "trail_pct", "REAL"),
    ("alerts", "runner_hold_hours", "REAL"),
    ("alerts", "features", "TEXT"),                      # JSON: what the token looked like at entry
    ("alerts", "learn_adjust", "REAL"),                  # score points the learner added/removed
]


class Storage:
    def __init__(self, path: Path | str):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        for table, column, ctype in _MIGRATIONS:
            existing = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ctype}")

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ tokens
    def upsert_token(self, chain: str, address: str, symbol: str, name: str,
                     feeds: set[str], now: float) -> None:
        self.conn.execute(
            """INSERT INTO tokens (chain, token_address, symbol, name, first_seen,
                                   last_seen_in_feed, last_feeds)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(chain, token_address) DO UPDATE SET
                   symbol = COALESCE(NULLIF(excluded.symbol, ''), tokens.symbol),
                   name = COALESCE(NULLIF(excluded.name, ''), tokens.name),
                   last_seen_in_feed = excluded.last_seen_in_feed,
                   last_feeds = excluded.last_feeds""",
            (chain, address, symbol, name, now, now, ",".join(sorted(feeds))),
        )

    def recent_tokens(self, chain: str, since: float) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT * FROM tokens WHERE chain = ? AND last_seen_in_feed >= ?
               ORDER BY last_seen_in_feed DESC""",
            (chain, since),
        ).fetchall()

    # ------------------------------------------------------------------ snapshots
    def add_snapshots(self, snaps: list[Snapshot]) -> None:
        if not snaps:
            return
        placeholders = ",".join("?" for _ in _SNAPSHOT_COLS)
        self.conn.executemany(
            f"INSERT INTO snapshots ({','.join(_SNAPSHOT_COLS)}) VALUES ({placeholders})",
            [tuple(asdict(s)[c] for c in _SNAPSHOT_COLS) for s in snaps],
        )

    def snapshot_history(self, chain: str, address: str, since: float,
                         before: float | None = None) -> list[Snapshot]:
        before = before if before is not None else time.time() + 1
        rows = self.conn.execute(
            f"""SELECT {','.join(_SNAPSHOT_COLS)} FROM snapshots
                WHERE chain = ? AND token_address = ? AND ts >= ? AND ts < ?
                ORDER BY ts""",
            (chain, address, since, before),
        ).fetchall()
        return [Snapshot(**dict(r)) for r in rows]

    def prune_snapshots(self, older_than: float) -> int:
        cur = self.conn.execute("DELETE FROM snapshots WHERE ts < ?", (older_than,))
        self.conn.execute("DELETE FROM safety_checks WHERE ts < ?", (older_than,))
        self.conn.execute("DELETE FROM lab_signals WHERE ts < ?", (older_than,))
        self.conn.execute("DELETE FROM lab_watch WHERE until < ?", (time.time(),))
        return cur.rowcount

    # ------------------------------------------------------------------ safety
    def save_safety(self, chain: str, address: str, result) -> None:
        self.conn.execute(
            "INSERT INTO safety_checks (ts, chain, token_address, status, details) VALUES (?, ?, ?, ?, ?)",
            (result.checked_at, chain, address, result.status, result.to_json()),
        )
        self.conn.commit()

    def latest_safety(self, chain: str, address: str):
        from .safety import SafetyResult
        row = self.conn.execute(
            """SELECT ts, status, details FROM safety_checks
               WHERE chain = ? AND token_address = ? ORDER BY ts DESC LIMIT 1""",
            (chain, address),
        ).fetchone()
        if row is None:
            return None
        return SafetyResult.from_json(row["status"], row["details"], row["ts"])

    def commit(self) -> None:
        self.conn.commit()

    # ------------------------------------------------------------------ alerts
    def add_alert(self, **values) -> int:
        cols = list(values)
        cur = self.conn.execute(
            f"INSERT INTO alerts ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            [values[c] for c in cols],
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def mark_delivered(self, alert_id: int) -> None:
        self.conn.execute("UPDATE alerts SET delivered = 1 WHERE id = ?", (alert_id,))
        self.conn.commit()

    def last_alert(self, chain: str, address: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT * FROM alerts WHERE chain = ? AND token_address = ?
               ORDER BY ts DESC LIMIT 1""",
            (chain, address),
        ).fetchone()

    # ------------------------------------------------------------------ paper trades
    def alerts_to_track(self, since: float) -> list[sqlite3.Row]:
        """Alerts still inside their tracking window, plus any never evaluated."""
        return self.conn.execute(
            """SELECT a.*, o.hit AS cur_hit, o.hit_ts AS cur_hit_ts FROM alerts a LEFT JOIN outcomes o ON o.alert_id = a.id
               WHERE a.ts >= ? OR o.alert_id IS NULL ORDER BY a.ts""",
            (since,),
        ).fetchall()

    def add_alert_price(self, alert_id: int, ts: float, price: float) -> None:
        self.conn.execute("INSERT INTO alert_prices (alert_id, ts, price_usd) VALUES (?, ?, ?)",
                          (alert_id, ts, price))

    def price_observations(self, alert_id: int, chain: str, address: str,
                           start: float, end: float) -> list[tuple[float, float]]:
        """(ts, price) after the alert, from the tracker and from regular scans."""
        rows = self.conn.execute(
            """SELECT ts, price_usd FROM alert_prices WHERE alert_id = ? AND ts > ? AND ts <= ?
               UNION
               SELECT ts, price_usd FROM snapshots
               WHERE chain = ? AND token_address = ? AND ts > ? AND ts <= ? AND price_usd IS NOT NULL
               ORDER BY ts""",
            (alert_id, start, end, chain, address, start, end),
        ).fetchall()
        return [(r[0], r[1]) for r in rows if r[1] and r[1] > 0]

    def recently_snapshotted(self, chain: str, address: str, since: float) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM snapshots WHERE chain = ? AND token_address = ? AND ts >= ? LIMIT 1",
            (chain, address, since),
        ).fetchone() is not None

    def save_outcome(self, alert_id: int, **values) -> None:
        cols = ["alert_id"] + list(values)
        updates = ", ".join(f"{c} = excluded.{c}" for c in values)
        self.conn.execute(
            f"""INSERT INTO outcomes ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})
                ON CONFLICT(alert_id) DO UPDATE SET {updates}""",
            [alert_id] + [values[c] for c in values],
        )

    def alerts_with_outcomes(self, since: float = 0) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT a.*, o.price_5m, o.price_15m, o.price_60m, o.price_4h, o.hit, o.hit_ts,
                      o.gross_return_pct, o.net_return_pct
               FROM alerts a LEFT JOIN outcomes o ON o.alert_id = a.id
               WHERE a.ts >= ? ORDER BY a.ts""",
            (since,),
        ).fetchall()

    # ------------------------------------------------------------------ small state
    def get_value(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_value(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO kv (key, value) VALUES (?, ?) "
                          "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        self.conn.commit()

    def alerts_since(self, since: float) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM alerts WHERE ts >= ?", (since,)).fetchone()[0]

    # ------------------------------------------------------------------ mentions
    def add_mentions(self, rows: list[dict]) -> None:
        if not rows:
            return
        cols = ["ts", "source", "channel", "author", "author_age_days", "chain",
                "token_address", "ticker", "match_type", "text_hash", "url"]
        self.conn.executemany(
            f"INSERT INTO mentions ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            [tuple(r.get(c) for c in cols) for r in rows],
        )
        self.conn.commit()

    def mentions_since(self, since: float) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM mentions WHERE ts > ?", (since,)).fetchall()

    def prune_mentions(self, older_than: float) -> int:
        return self.conn.execute("DELETE FROM mentions WHERE ts < ?", (older_than,)).rowcount

    def set_runner_state(self, alert_id: int, state: int) -> None:
        self.conn.execute("UPDATE alerts SET runner_state = ? WHERE id = ?", (state, alert_id))
        self.conn.commit()

    def strategy_trades(self) -> list[sqlite3.Row]:
        """Every trade in the strategy's paper account, with its outcome."""
        return self.conn.execute(
            """SELECT a.*, o.hit, o.hit_ts, o.gross_return_pct, o.net_return_pct
               FROM alerts a LEFT JOIN outcomes o ON o.alert_id = a.id
               WHERE a.strategy_trade = 1 ORDER BY a.ts"""
        ).fetchall()

    def last_strategy_trade(self, chain: str, address: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """SELECT a.*, o.hit, o.hit_ts, o.gross_return_pct, o.net_return_pct
               FROM alerts a LEFT JOIN outcomes o ON o.alert_id = a.id
               WHERE a.strategy_trade = 1 AND a.chain = ? AND a.token_address = ?
               ORDER BY a.ts DESC LIMIT 1""",
            (chain, address),
        ).fetchone()

    # ------------------------------------------------------------------ learning
    def save_review(self, alert_id: int, **values) -> None:
        cols = ["alert_id"] + list(values)
        updates = ", ".join(f"{c} = excluded.{c}" for c in values)
        self.conn.execute(
            f"""INSERT INTO trade_reviews ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})
                ON CONFLICT(alert_id) DO UPDATE SET {updates}""",
            [alert_id] + [values[c] for c in values],
        )

    def review(self, alert_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM trade_reviews WHERE alert_id = ?", (alert_id,)).fetchone()

    def mark_review_sent(self, alert_id: int) -> None:
        self.conn.execute("UPDATE trade_reviews SET sent = 1 WHERE alert_id = ?", (alert_id,))

    def reviewed_trades(self, since: float = 0) -> list[sqlite3.Row]:
        """Closed strategy trades with their outcome and review, oldest first."""
        return self.conn.execute(
            """SELECT a.*, o.hit, o.hit_ts, o.gross_return_pct, o.net_return_pct,
                      r.final, r.mfe_pct, r.mae_pct, r.after_high_pct, r.after_low_pct,
                      r.minutes_to_exit, r.tags, r.positives, r.negatives, r.lesson
               FROM alerts a JOIN outcomes o ON o.alert_id = a.id
               JOIN trade_reviews r ON r.alert_id = a.id
               WHERE a.strategy_trade = 1 AND o.hit_ts >= ? ORDER BY o.hit_ts""",
            (since,),
        ).fetchall()

    def add_learning_log(self, ts: float, kind: str, change: str, reason: str = "") -> None:
        self.conn.execute("INSERT INTO learning_log (ts, kind, change, reason) VALUES (?, ?, ?, ?)",
                          (ts, kind, change, reason))

    def learning_log(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM learning_log ORDER BY ts DESC, id DESC LIMIT ?",
                                 (limit,)).fetchall()

    # ------------------------------------------------------------------ strategy lab
    def safety_history(self, chain: str, address: str) -> list:
        """All stored safety results for a token, oldest first."""
        from .safety import SafetyResult
        rows = self.conn.execute(
            "SELECT ts, status, details FROM safety_checks WHERE chain = ? AND token_address = ? ORDER BY ts",
            (chain, address)).fetchall()
        return [SafetyResult.from_json(r["status"], r["details"], r["ts"]) for r in rows]

    def price_series(self, chain: str, address: str, start: float = 0,
                     end: float = 1e18) -> list[tuple[float, float]]:
        rows = self.conn.execute(
            """SELECT ts, price_usd FROM snapshots WHERE chain = ? AND token_address = ?
               AND ts >= ? AND ts <= ? AND price_usd > 0 ORDER BY ts""",
            (chain, address, start, end)).fetchall()
        return [(r[0], r[1]) for r in rows]

    def add_lab_signals(self, rows: list[tuple]) -> None:
        self.conn.executemany(
            """INSERT OR REPLACE INTO lab_signals
               (chain, token_address, ts, price_usd, score, risk, liquidity_usd, vol_pct)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", rows)

    def lab_signals(self, since: float) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM lab_signals WHERE ts >= ? ORDER BY chain, token_address, ts",
                                 (since,)).fetchall()

    def watch_tokens(self, items: list[tuple[str, str]], until: float) -> None:
        self.conn.executemany(
            """INSERT INTO lab_watch (chain, token_address, until) VALUES (?, ?, ?)
               ON CONFLICT(chain, token_address) DO UPDATE SET until = MAX(until, excluded.until)""",
            [(c, a, until) for c, a in items])

    def watched_tokens(self, now: float) -> list[tuple[str, str]]:
        return [(r[0], r[1]) for r in self.conn.execute(
            "SELECT chain, token_address FROM lab_watch WHERE until >= ?", (now,))]

    # ------------------------------------------------------------------ pending entries
    def pending_entries(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM pending_entries ORDER BY signal_ts").fetchall()

    def add_pending_entry(self, **values) -> None:
        cols = list(values)
        self.conn.execute(
            f"INSERT OR REPLACE INTO pending_entries ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            [values[c] for c in cols])
        self.conn.commit()

    def update_pending_high(self, chain: str, address: str, high: float) -> None:
        self.conn.execute("UPDATE pending_entries SET high_price = ? WHERE chain = ? AND token_address = ?",
                          (high, chain, address))

    def drop_pending_entry(self, chain: str, address: str) -> None:
        self.conn.execute("DELETE FROM pending_entries WHERE chain = ? AND token_address = ?", (chain, address))
        self.conn.commit()
