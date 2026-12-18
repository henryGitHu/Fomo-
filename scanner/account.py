"""Paper-account housekeeping.

    python -m scanner.account --reset          start over at the starting balance ($50)
    python -m scanner.account --reset --keep-learning

A reset archives the old paper trades, it doesn't delete them: they stop
counting toward the balance, the daily loss limit, the reports and the
learner, but they stay in the database. A backup copy of the database is
saved first (data/backup-YYYYMMDD-HHMM.db).

Without --keep-learning, what the bot learned (exit levels and entry-pattern
penalties) is cleared too, so it learns again from the new trades only.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

from .config import ConfigError, load_config
from .storage import Storage

KEY_ACCOUNT_START = "account_start_ts"
ARCHIVED = 2                       # alerts.strategy_trade value for trades from before a reset
LEARNING_KEYS = ("learned_state", "last_learn_ts")
DAILY_KEYS = ("limit_notice_date", "skip_reasons")


def account_start(storage: Storage) -> float:
    """When the current paper account started (0 = never reset)."""
    return float(storage.get_value(KEY_ACCOUNT_START, "0") or 0)


def backup(storage: Storage, db_path: Path, now: float) -> Path:
    dest = db_path.parent / f"backup-{datetime.fromtimestamp(now):%Y%m%d-%H%M%S}.db"
    target = sqlite3.connect(str(dest))
    try:
        storage.conn.backup(target)
    finally:
        target.close()
    return dest


def reset_account(storage: Storage, now: float | None = None, keep_learning: bool = False) -> int:
    """Archive every current strategy trade and start a fresh paper account.
    Returns how many trades were archived."""
    now = now or time.time()
    n = storage.conn.execute("UPDATE alerts SET strategy_trade = ? WHERE strategy_trade = 1",
                             (ARCHIVED,)).rowcount
    for key in DAILY_KEYS + (() if keep_learning else LEARNING_KEYS):
        storage.conn.execute("DELETE FROM kv WHERE key = ?", (key,))
    storage.set_value(KEY_ACCOUNT_START, str(now))
    storage.add_learning_log(now, "note", "Paper account reset to the starting balance"
                             + (" (learning kept)" if keep_learning else " - learning starts fresh"),
                             f"{n} earlier trades archived")
    storage.commit()
    return n


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Paper-account housekeeping")
    parser.add_argument("--reset", action="store_true", help="start over at the starting balance")
    parser.add_argument("--keep-learning", action="store_true",
                        help="keep what the bot has learned so far")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    parser.add_argument("--config", help="path to config.yaml")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"SETTINGS PROBLEM: {exc}", file=sys.stderr)
        return 2
    if not args.reset:
        parser.print_help()
        return 0
    db = cfg.storage.database_path
    if not db.exists():
        print("No database yet - nothing to reset.")
        return 0
    start = cfg.strategy.starting_balance_usd
    if not args.yes:
        what = "" if args.keep_learning else " and clear what the bot has learned"
        answer = input(f"Reset the paper account to ${start:,.2f}{what}? Old trades are archived, "
                       f"not deleted. Type yes to continue: ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing changed.")
            return 1
    storage = Storage(db)
    try:
        now = time.time()
        saved = backup(storage, db, now)
        n = reset_account(storage, now, keep_learning=args.keep_learning)
    finally:
        storage.close()
    print(f"Backup saved: {saved}")
    print(f"Paper account reset to ${start:,.2f}. {n} earlier trades archived.")
    print("Learning kept." if args.keep_learning else "Learning starts fresh from the next trades.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
