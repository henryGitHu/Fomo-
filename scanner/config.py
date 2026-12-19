"""Load config.yaml + .env, validate, and expose typed settings.

Errors are raised as ConfigError with a plain-English message pointing at the
setting that needs fixing, so a non-programmer can correct config.yaml.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"

# Secrets read from .env (used by later phases). Missing ones are simply None.
SECRET_NAMES = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "DISCORD_WEBHOOK_URL",
    "REDDIT_CLIENT_ID",
    "REDDIT_CLIENT_SECRET",
    "REDDIT_USER_AGENT",
    "TELEGRAM_API_ID",
    "TELEGRAM_API_HASH",
    "GOPLUS_API_KEY",
)


class ConfigError(Exception):
    """A problem in config.yaml or .env, described in plain English."""


@dataclass
class Chain:
    name: str
    type: str  # "solana" or "evm"
    dexscreener_id: str
    geckoterminal_id: str
    enabled: bool = True
    chain_id: int | None = None  # EVM chain number (1 = Ethereum, 56 = BNB, ...)


@dataclass
class ScanSettings:
    interval_seconds: int
    max_candidates_per_chain: int
    candidate_memory_minutes: int
    fast_check_seconds: int = 20      # price checks for open paper trades between scans (0 = off)


@dataclass
class DexScreenerSettings:
    enabled: bool
    use_boosts_latest: bool
    use_boosts_top: bool
    use_token_profiles: bool
    requests_per_minute_discovery: int
    requests_per_minute_pairs: int


@dataclass
class GeckoTerminalSettings:
    enabled: bool
    use_trending: bool
    use_new_pools: bool
    pages: int
    requests_per_minute: int


@dataclass
class TelegramChannelSettings:
    enabled: bool
    channels: list[str]
    poll_every_seconds: int
    messages_per_poll: int


@dataclass
class SocialSettings:
    recent_minutes: int
    baseline_hours: float
    full_score_acceleration: float
    full_score_sources: int
    ticker_only_weight: float
    new_account_days: float
    new_account_weight: float
    ignore_tickers: list[str]
    keep_mentions_days: int


@dataclass
class Filters:
    min_liquidity_usd: float
    min_volume_1h_usd: float
    min_pair_age_minutes: float


@dataclass
class SolanaSafety:
    require_mint_authority_revoked: bool
    require_freeze_authority_revoked: bool
    min_lp_locked_pct: float
    fail_on_rugcheck_danger: bool
    rpc_url: str
    rugcheck_requests_per_minute: int
    rpc_requests_per_minute: int


@dataclass
class EvmSafety:
    max_buy_tax_pct: float
    max_sell_tax_pct: float
    fail_if_not_open_source: bool
    fail_on_owner_privileges: bool
    use_honeypot_is: bool
    goplus_requests_per_minute: int
    honeypot_is_requests_per_minute: int


@dataclass
class SafetySettings:
    enabled: bool
    max_checks_per_scan: int
    recheck_minutes_pass: int
    recheck_minutes_fail: int
    recheck_minutes_unverified: int
    hide_failed: bool
    strict_mode: bool
    max_top10_holders_pct: float
    solana: SolanaSafety
    evm: EvmSafety


@dataclass
class ScoringSettings:
    weights: dict[str, float]
    unverified_safety_multiplier: float


@dataclass
class SummarySettings:
    digest: bool
    digest_every_minutes: int
    digest_top_n: int
    pnl_chart: bool
    pnl_every_hours: float
    pnl_daily_time: str   # "HH:MM" or ""


@dataclass
class AlertSettings:
    instant: bool
    score_threshold: float
    cooldown_minutes: int
    realert_score_jump: float
    send_unverified: bool
    max_alerts_per_scan: int
    telegram: bool
    discord: bool


@dataclass
class StrategyLevel:
    take_profit_pct: float
    stop_loss_pct: float


@dataclass
class StrategySettings:
    enabled: bool
    starting_balance_usd: float
    position_usd: float
    min_position_usd: float
    max_open_trades: int
    min_trade_score: float
    daily_loss_limit_pct: float
    weekly_target_min_pct: float
    weekly_target_max_pct: float
    levels: dict[str, StrategyLevel]      # keys: LOW / MEDIUM / HIGH
    high_risk_per_day: int
    high_risk_win_earns_extra: bool
    runner_enabled: bool
    runner_trail_pct: float
    runner_min_momentum: float
    runner_max_hold_hours: float
    reentry_min_score: float
    reentry_require_new_high: bool
    reentry_require_volume_spike: bool


@dataclass
class LearningSettings:
    enabled: bool = True
    mode: str = "auto"                  # auto = apply what it learns, suggest = only tell you
    retrain_every_hours: float = 6
    min_trades_for_exits: int = 20
    min_trades_per_pattern: int = 12
    max_score_penalty: float = 20
    tp_min_pct: float = 5
    tp_max_pct: float = 30
    sl_min_pct: float = 3
    sl_max_pct: float = 15
    max_step_pct: float = 3
    send_trade_reviews: bool = True
    send_updates: bool = True


ENTRY_MODES = ("now", "pullback", "confirm")
EXIT_MODES = ("fixed", "volatility")


@dataclass
class EntrySettings:
    """How a trade is entered once a token qualifies (strategy.entry)."""
    mode: str = "now"                   # now / pullback / confirm
    pullback_dip_pct: float = 3.0       # buy after this dip from the high since the signal...
    pullback_max_dip_pct: float = 10.0  # ...but not a dip bigger than this (falling knife)
    pullback_window_minutes: float = 20
    confirm_after_minutes: float = 3    # buy when, this long after the signal, price is still >= signal price
    confirm_window_minutes: float = 15


@dataclass
class ExitSettings:
    """How take-profit / stop-loss are set (strategy.exits)."""
    mode: str = "fixed"                 # fixed = per risk level; volatility = from the coin's normal swings
    vol_stop_mult: float = 2.5          # stop = this x the typical 5-minute move
    vol_reward_risk: float = 1.6        # target = this x the stop
    min_stop_pct: float = 4.0
    max_stop_pct: float = 15.0
    min_target_pct: float = 5.0
    max_target_pct: float = 30.0


@dataclass
class LabSettings:
    enabled: bool = True
    mode: str = "auto"                  # auto = switch the live setup to what tests best; suggest = only tell you
    run_every_hours: float = 6
    days: float = 14
    min_trades: int = 30
    folds: int = 4
    thresholds: list = field(default_factory=lambda: [70, 75, 78, 82, 86, 90])
    entries: list = field(default_factory=lambda: list(ENTRY_MODES))
    exits: list = field(default_factory=lambda: list(EXIT_MODES))
    watch_min_score: float = 65
    pause_when_all_losing: bool = True
    send_updates: bool = True


@dataclass
class MajorsSettings:
    """The optional Freqtrade "majors" paper bot (installed with 'scanner majors-install')."""
    enabled: bool = True                # show its results when it's installed
    in_digest: bool = True              # a line in every hourly digest
    in_daily: bool = True               # its day in the end-of-day summary
    timeout_seconds: float = 5


@dataclass
class TimeMachineSettings:
    enabled: bool = True
    mode: str = "gate"                  # gate = skip trades whose replays lose, info = only show
    replays: int = 2000
    lookback_hours: float = 24
    min_history_bars: int = 24          # 2 hours of 5-minute candles
    min_expected_pct: float = 0.0
    max_checks_per_scan: int = 4
    seed: int = 19


@dataclass
class TradeSettings:
    position_usd: float
    take_profit_pct: float
    stop_loss_pct: float
    round_trip_fee_pct: float
    warn_if_costs_exceed_pct_of_tp: float


@dataclass
class MomentumSettings:
    weights: dict[str, float]
    baseline_minutes: int
    volume_acceleration_full_score_ratio: float
    buy_ratio_full_score: float
    price_change_1h_full_score_pct: float
    giant_candle_pct_5m: float
    giant_candle_share_of_1h: float
    giant_candle_penalty: float


@dataclass
class DisplaySettings:
    top_n: int
    only_passing_filters: bool


@dataclass
class StorageSettings:
    database_path: Path
    keep_snapshots_days: int


@dataclass
class NetworkSettings:
    timeout_seconds: float
    max_retries: int


@dataclass
class LoggingSettings:
    log_file: Path
    max_file_mb: float
    backup_count: int
    level: str


@dataclass
class Config:
    chains: list[Chain]
    scan: ScanSettings
    dexscreener: DexScreenerSettings
    geckoterminal: GeckoTerminalSettings
    telegram_channels: TelegramChannelSettings
    social: SocialSettings
    filters: Filters
    safety: SafetySettings
    momentum: MomentumSettings
    scoring: ScoringSettings
    alerts: AlertSettings
    summaries: SummarySettings
    strategy: StrategySettings
    trade: TradeSettings
    display: DisplaySettings
    storage: StorageSettings
    network: NetworkSettings
    logging: LoggingSettings
    secrets: dict[str, str | None] = field(default_factory=dict)
    learning: LearningSettings = field(default_factory=LearningSettings)
    timemachine: TimeMachineSettings = field(default_factory=TimeMachineSettings)
    entry: EntrySettings = field(default_factory=EntrySettings)
    exits: ExitSettings = field(default_factory=ExitSettings)
    lab: LabSettings = field(default_factory=LabSettings)
    majors: MajorsSettings = field(default_factory=MajorsSettings)

    @property
    def enabled_chains(self) -> list[Chain]:
        return [c for c in self.chains if c.enabled]

    def chain_by_dexscreener_id(self, ds_id: str) -> Chain | None:
        for c in self.enabled_chains:
            if c.dexscreener_id and c.dexscreener_id == ds_id:
                return c
        return None


# --------------------------------------------------------------------------
# validation helpers
# --------------------------------------------------------------------------

def _section(raw: dict, name: str) -> dict:
    value = raw.get(name)
    if value is None:
        raise ConfigError(f"config.yaml is missing the '{name}:' section.")
    if not isinstance(value, dict):
        raise ConfigError(f"'{name}:' in config.yaml should contain indented settings.")
    return value


def _get(sec: dict, path: str, key: str, kind: type, *, minimum: float | None = None,
         maximum: float | None = None) -> Any:
    if key not in sec:
        raise ConfigError(f"config.yaml is missing the setting '{path}.{key}'.")
    value = sec[key]
    if kind is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"'{path}.{key}' must be true or false (got {value!r}).")
        return value
    if kind in (int, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"'{path}.{key}' must be a number (got {value!r}).")
        if kind is int and float(value) != int(value):
            raise ConfigError(f"'{path}.{key}' must be a whole number (got {value!r}).")
        value = kind(value)
        if minimum is not None and value < minimum:
            raise ConfigError(f"'{path}.{key}' must be at least {minimum} (got {value}).")
        if maximum is not None and value > maximum:
            raise ConfigError(f"'{path}.{key}' must be at most {maximum} (got {value}).")
        return value
    if kind is str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ConfigError(f"'{path}.{key}' must be text (got {value!r}).")
        return value.strip()
    if kind is list:
        if not isinstance(value, list):
            raise ConfigError(f"'{path}.{key}' must be a list like [a, b] (got {value!r}).")
        return value
    raise TypeError(kind)


def _parse_chains(raw: dict) -> list[Chain]:
    items = raw.get("chains")
    if not isinstance(items, list) or not items:
        raise ConfigError("config.yaml needs a 'chains:' list with at least one chain.")
    chains: list[Chain] = []
    seen: set[str] = set()
    for i, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ConfigError(f"Chain #{i} in config.yaml is not written correctly.")
        path = f"chains[{i}]"
        name = _get(item, path, "name", str)
        if not name:
            raise ConfigError(f"Chain #{i} in config.yaml has no name.")
        ctype = _get(item, path, "type", str).lower()
        if ctype not in ("solana", "evm"):
            raise ConfigError(f"Chain '{name}': type must be \"solana\" or \"evm\" (got {ctype!r}).")
        ds_id = str(item.get("dexscreener_id") or "").strip()
        gt_id = str(item.get("geckoterminal_id") or "").strip()
        if not ds_id and not gt_id:
            raise ConfigError(f"Chain '{name}' needs a dexscreener_id or a geckoterminal_id.")
        if name.lower() in seen:
            raise ConfigError(f"Chain '{name}' is listed twice in config.yaml.")
        seen.add(name.lower())
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"Chain '{name}': enabled must be true or false.")
        chain_id = item.get("chain_id")
        if chain_id in ("", None):
            chain_id = None
        elif isinstance(chain_id, bool) or not isinstance(chain_id, int) or chain_id <= 0:
            raise ConfigError(f"Chain '{name}': chain_id must be a whole number like 1 or 56.")
        chains.append(Chain(name=name, type=ctype, dexscreener_id=ds_id,
                            geckoterminal_id=gt_id, enabled=enabled, chain_id=chain_id))
    if not any(c.enabled for c in chains):
        raise ConfigError("Every chain in config.yaml is disabled - enable at least one.")
    return chains


def _resolve(path_text: str) -> Path:
    p = Path(path_text)
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_config(config_path: Path | str | None = None,
                env_path: Path | str | None = None) -> Config:
    config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    env_path = Path(env_path) if env_path else DEFAULT_ENV_PATH

    if not config_path.exists():
        raise ConfigError(f"Can't find the settings file: {config_path}")
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" near line {mark.line + 1}" if mark else ""
        raise ConfigError(f"config.yaml has a formatting mistake{where}. "
                          f"Check indentation and colons. ({exc})") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config.yaml is empty or not written correctly.")

    if env_path.exists():
        load_dotenv(env_path, override=False)
    secrets = {name: (os.getenv(name) or None) for name in SECRET_NAMES}

    scan = _section(raw, "scan")
    sources = _section(raw, "sources")
    ds = _section(sources, "dexscreener")
    gt = _section(sources, "geckoterminal")
    tgc = _section(raw, "telegram_channels")
    soc = _section(raw, "social")
    flt = _section(raw, "filters")
    channels_raw = tgc.get("channels") or []
    if not isinstance(channels_raw, list):
        raise ConfigError("'telegram_channels.channels' must be a list (each line starting with '- ').")
    channels = []
    for ch in channels_raw:
        name = str(ch or "").strip()
        name = re.sub(r"^(https?://)?(www\.)?(t|telegram)\.me/", "", name).strip("/@ ")
        if name:
            channels.append(name)
    ignore_raw = soc.get("ignore_tickers") or []
    if not isinstance(ignore_raw, list):
        raise ConfigError("'social.ignore_tickers' must be a list like [BTC, ETH].")
    saf = _section(raw, "safety")
    saf_sol = _section(saf, "solana")
    saf_evm = _section(saf, "evm")
    mom = _section(raw, "momentum")
    sco = _section(raw, "scoring")
    alr = _section(raw, "alerts")
    trd = _section(raw, "trade")
    smr = _section(raw, "summaries")
    stg = _section(raw, "strategy")
    stg_levels = _section(stg, "levels")
    stg_runner = _section(stg, "runner")
    stg_re = _section(stg, "reentry")
    levels = {}
    for key in ("low", "medium", "high"):
        lv = _section(stg_levels, key)
        levels[key.upper()] = StrategyLevel(
            take_profit_pct=_get(lv, f"strategy.levels.{key}", "take_profit_pct", float, minimum=0.5, maximum=1000),
            stop_loss_pct=_get(lv, f"strategy.levels.{key}", "stop_loss_pct", float, minimum=0.5, maximum=95),
        )
    daily_time = _get(smr, "summaries", "pnl_daily_time", str)
    if daily_time:
        import re as _re
        m = _re.fullmatch(r"(\d{1,2}):(\d{2})", daily_time)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise ConfigError("'summaries.pnl_daily_time' must look like \"21:00\" (or \"\" for off).")
        daily_time = f"{int(m.group(1)):02d}:{m.group(2)}"
    disp = _section(raw, "display")
    sto = _section(raw, "storage")
    net = _section(raw, "network")
    log = _section(raw, "logging")

    weights_raw = mom.get("weights")
    expected_weights = ("volume_acceleration", "buy_pressure", "price_trend")
    if not isinstance(weights_raw, dict):
        raise ConfigError("'momentum.weights' must list: " + ", ".join(expected_weights))
    weights = {k: _get(weights_raw, "momentum.weights", k, float, minimum=0)
               for k in expected_weights}
    if sum(weights.values()) <= 0:
        raise ConfigError("'momentum.weights' can't all be zero.")

    sw_raw = sco.get("weights")
    if not isinstance(sw_raw, dict):
        raise ConfigError("'scoring.weights' must list: momentum, social, safety")
    score_weights = {k: _get(sw_raw, "scoring.weights", k, float, minimum=0)
                     for k in ("momentum", "social", "safety")}
    if score_weights["momentum"] + score_weights["safety"] <= 0:
        raise ConfigError("'scoring.weights' for momentum and safety can't both be zero.")

    level = _get(log, "logging", "level", str).upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError("'logging.level' must be DEBUG, INFO, WARNING or ERROR.")

    cfg = Config(
        chains=_parse_chains(raw),
        scan=ScanSettings(
            interval_seconds=_get(scan, "scan", "interval_seconds", int, minimum=10),
            max_candidates_per_chain=_get(scan, "scan", "max_candidates_per_chain", int, minimum=1, maximum=500),
            candidate_memory_minutes=_get(scan, "scan", "candidate_memory_minutes", int, minimum=0),
            fast_check_seconds=(_get(scan, "scan", "fast_check_seconds", int, minimum=0, maximum=600)
                                if "fast_check_seconds" in scan else 20),
        ),
        dexscreener=DexScreenerSettings(
            enabled=_get(ds, "sources.dexscreener", "enabled", bool),
            use_boosts_latest=_get(ds, "sources.dexscreener", "use_boosts_latest", bool),
            use_boosts_top=_get(ds, "sources.dexscreener", "use_boosts_top", bool),
            use_token_profiles=_get(ds, "sources.dexscreener", "use_token_profiles", bool),
            requests_per_minute_discovery=_get(ds, "sources.dexscreener", "requests_per_minute_discovery", int, minimum=1, maximum=60),
            requests_per_minute_pairs=_get(ds, "sources.dexscreener", "requests_per_minute_pairs", int, minimum=1, maximum=300),
        ),
        geckoterminal=GeckoTerminalSettings(
            enabled=_get(gt, "sources.geckoterminal", "enabled", bool),
            use_trending=_get(gt, "sources.geckoterminal", "use_trending", bool),
            use_new_pools=_get(gt, "sources.geckoterminal", "use_new_pools", bool),
            pages=_get(gt, "sources.geckoterminal", "pages", int, minimum=1, maximum=10),
            requests_per_minute=_get(gt, "sources.geckoterminal", "requests_per_minute", int, minimum=1, maximum=30),
        ),
        telegram_channels=TelegramChannelSettings(
            enabled=_get(tgc, "telegram_channels", "enabled", bool),
            channels=channels,
            poll_every_seconds=_get(tgc, "telegram_channels", "poll_every_seconds", int, minimum=30),
            messages_per_poll=_get(tgc, "telegram_channels", "messages_per_poll", int, minimum=10, maximum=1000),
        ),
        social=SocialSettings(
            recent_minutes=_get(soc, "social", "recent_minutes", int, minimum=5, maximum=240),
            baseline_hours=_get(soc, "social", "baseline_hours", float, minimum=0.5, maximum=72),
            full_score_acceleration=_get(soc, "social", "full_score_acceleration", float, minimum=1.1),
            full_score_sources=_get(soc, "social", "full_score_sources", int, minimum=1),
            ticker_only_weight=_get(soc, "social", "ticker_only_weight", float, minimum=0, maximum=1),
            new_account_days=_get(soc, "social", "new_account_days", float, minimum=0),
            new_account_weight=_get(soc, "social", "new_account_weight", float, minimum=0, maximum=1),
            ignore_tickers=[str(t).upper().lstrip("$") for t in ignore_raw],
            keep_mentions_days=_get(soc, "social", "keep_mentions_days", int, minimum=1),
        ),
        filters=Filters(
            min_liquidity_usd=_get(flt, "filters", "min_liquidity_usd", float, minimum=0),
            min_volume_1h_usd=_get(flt, "filters", "min_volume_1h_usd", float, minimum=0),
            min_pair_age_minutes=_get(flt, "filters", "min_pair_age_minutes", float, minimum=0),
        ),
        safety=SafetySettings(
            enabled=_get(saf, "safety", "enabled", bool),
            max_checks_per_scan=_get(saf, "safety", "max_checks_per_scan", int, minimum=0, maximum=200),
            recheck_minutes_pass=_get(saf, "safety", "recheck_minutes_pass", int, minimum=1),
            recheck_minutes_fail=_get(saf, "safety", "recheck_minutes_fail", int, minimum=1),
            recheck_minutes_unverified=_get(saf, "safety", "recheck_minutes_unverified", int, minimum=1),
            hide_failed=_get(saf, "safety", "hide_failed", bool),
            strict_mode=_get(saf, "safety", "strict_mode", bool),
            max_top10_holders_pct=_get(saf, "safety", "max_top10_holders_pct", float, minimum=0, maximum=100),
            solana=SolanaSafety(
                require_mint_authority_revoked=_get(saf_sol, "safety.solana", "require_mint_authority_revoked", bool),
                require_freeze_authority_revoked=_get(saf_sol, "safety.solana", "require_freeze_authority_revoked", bool),
                min_lp_locked_pct=_get(saf_sol, "safety.solana", "min_lp_locked_pct", float, minimum=0, maximum=100),
                fail_on_rugcheck_danger=_get(saf_sol, "safety.solana", "fail_on_rugcheck_danger", bool),
                rpc_url=_get(saf_sol, "safety.solana", "rpc_url", str) or "https://api.mainnet-beta.solana.com",
                rugcheck_requests_per_minute=_get(saf_sol, "safety.solana", "rugcheck_requests_per_minute", int, minimum=1, maximum=120),
                rpc_requests_per_minute=_get(saf_sol, "safety.solana", "rpc_requests_per_minute", int, minimum=1, maximum=600),
            ),
            evm=EvmSafety(
                max_buy_tax_pct=_get(saf_evm, "safety.evm", "max_buy_tax_pct", float, minimum=0, maximum=100),
                max_sell_tax_pct=_get(saf_evm, "safety.evm", "max_sell_tax_pct", float, minimum=0, maximum=100),
                fail_if_not_open_source=_get(saf_evm, "safety.evm", "fail_if_not_open_source", bool),
                fail_on_owner_privileges=_get(saf_evm, "safety.evm", "fail_on_owner_privileges", bool),
                use_honeypot_is=_get(saf_evm, "safety.evm", "use_honeypot_is", bool),
                goplus_requests_per_minute=_get(saf_evm, "safety.evm", "goplus_requests_per_minute", int, minimum=1, maximum=30),
                honeypot_is_requests_per_minute=_get(saf_evm, "safety.evm", "honeypot_is_requests_per_minute", int, minimum=1, maximum=120),
            ),
        ),
        momentum=MomentumSettings(
            weights=weights,
            baseline_minutes=_get(mom, "momentum", "baseline_minutes", int, minimum=5),
            volume_acceleration_full_score_ratio=_get(mom, "momentum", "volume_acceleration_full_score_ratio", float, minimum=1.01),
            buy_ratio_full_score=_get(mom, "momentum", "buy_ratio_full_score", float, minimum=0.51, maximum=1.0),
            price_change_1h_full_score_pct=_get(mom, "momentum", "price_change_1h_full_score_pct", float, minimum=0.1),
            giant_candle_pct_5m=_get(mom, "momentum", "giant_candle_pct_5m", float, minimum=0),
            giant_candle_share_of_1h=_get(mom, "momentum", "giant_candle_share_of_1h", float, minimum=0, maximum=1),
            giant_candle_penalty=_get(mom, "momentum", "giant_candle_penalty", float, minimum=0, maximum=1),
        ),
        scoring=ScoringSettings(
            weights=score_weights,
            unverified_safety_multiplier=_get(sco, "scoring", "unverified_safety_multiplier", float, minimum=0, maximum=1),
        ),
        alerts=AlertSettings(
            instant=_get(alr, "alerts", "instant", bool),
            score_threshold=_get(alr, "alerts", "score_threshold", float, minimum=0, maximum=100),
            cooldown_minutes=_get(alr, "alerts", "cooldown_minutes", int, minimum=0),
            realert_score_jump=_get(alr, "alerts", "realert_score_jump", float, minimum=0, maximum=100),
            send_unverified=_get(alr, "alerts", "send_unverified", bool),
            max_alerts_per_scan=_get(alr, "alerts", "max_alerts_per_scan", int, minimum=1, maximum=50),
            telegram=_get(alr, "alerts", "telegram", bool),
            discord=_get(alr, "alerts", "discord", bool),
        ),
        summaries=SummarySettings(
            digest=_get(smr, "summaries", "digest", bool),
            digest_every_minutes=_get(smr, "summaries", "digest_every_minutes", int, minimum=10),
            digest_top_n=_get(smr, "summaries", "digest_top_n", int, minimum=1, maximum=20),
            pnl_chart=_get(smr, "summaries", "pnl_chart", bool),
            pnl_every_hours=_get(smr, "summaries", "pnl_every_hours", float, minimum=0.25),
            pnl_daily_time=daily_time,
        ),
        strategy=StrategySettings(
            enabled=_get(stg, "strategy", "enabled", bool),
            starting_balance_usd=_get(stg, "strategy", "starting_balance_usd", float, minimum=1),
            position_usd=_get(stg, "strategy", "position_usd", float, minimum=0.5),
            min_position_usd=_get(stg, "strategy", "min_position_usd", float, minimum=0),
            max_open_trades=_get(stg, "strategy", "max_open_trades", int, minimum=1, maximum=100),
            min_trade_score=_get(stg, "strategy", "min_trade_score", float, minimum=0, maximum=100),
            daily_loss_limit_pct=_get(stg, "strategy", "daily_loss_limit_pct", float, minimum=0.5, maximum=100),
            weekly_target_min_pct=_get(stg, "strategy", "weekly_target_min_pct", float, minimum=0),
            weekly_target_max_pct=_get(stg, "strategy", "weekly_target_max_pct", float, minimum=0),
            levels=levels,
            high_risk_per_day=_get(stg, "strategy", "high_risk_per_day", int, minimum=0),
            high_risk_win_earns_extra=_get(stg, "strategy", "high_risk_win_earns_extra", bool),
            runner_enabled=_get(stg_runner, "strategy.runner", "enabled", bool),
            runner_trail_pct=_get(stg_runner, "strategy.runner", "trail_pct", float, minimum=0.5, maximum=90),
            runner_min_momentum=_get(stg_runner, "strategy.runner", "min_momentum", float, minimum=0, maximum=100),
            runner_max_hold_hours=_get(stg_runner, "strategy.runner", "max_hold_hours", float, minimum=4, maximum=72),
            reentry_min_score=_get(stg_re, "strategy.reentry", "min_score", float, minimum=0, maximum=100),
            reentry_require_new_high=_get(stg_re, "strategy.reentry", "require_new_high", bool),
            reentry_require_volume_spike=_get(stg_re, "strategy.reentry", "require_volume_spike", bool),
        ),
        trade=TradeSettings(
            position_usd=_get(trd, "trade", "position_usd", float, minimum=1),
            take_profit_pct=_get(trd, "trade", "take_profit_pct", float, minimum=0.1, maximum=10000),
            stop_loss_pct=_get(trd, "trade", "stop_loss_pct", float, minimum=0.1, maximum=99),
            round_trip_fee_pct=_get(trd, "trade", "round_trip_fee_pct", float, minimum=0, maximum=50),
            warn_if_costs_exceed_pct_of_tp=_get(trd, "trade", "warn_if_costs_exceed_pct_of_tp", float, minimum=0, maximum=100),
        ),
        display=DisplaySettings(
            top_n=_get(disp, "display", "top_n", int, minimum=1),
            only_passing_filters=_get(disp, "display", "only_passing_filters", bool),
        ),
        storage=StorageSettings(
            database_path=_resolve(_get(sto, "storage", "database_path", str) or "data/scanner.db"),
            keep_snapshots_days=_get(sto, "storage", "keep_snapshots_days", int, minimum=1),
        ),
        network=NetworkSettings(
            timeout_seconds=_get(net, "network", "timeout_seconds", float, minimum=1),
            max_retries=_get(net, "network", "max_retries", int, minimum=0, maximum=10),
        ),
        logging=LoggingSettings(
            log_file=_resolve(_get(log, "logging", "log_file", str) or "logs/scanner.log"),
            max_file_mb=_get(log, "logging", "max_file_mb", float, minimum=0.1),
            backup_count=_get(log, "logging", "backup_count", int, minimum=0),
            level=level,
        ),
        secrets=secrets,
    )
    cfg.learning = _learning(raw)
    cfg.timemachine = _timemachine(raw)
    cfg.entry, cfg.exits = _entry_exits(raw.get("strategy") or {})
    cfg.lab = _lab(raw)
    cfg.majors = _majors(raw)
    if not cfg.dexscreener.enabled and not cfg.geckoterminal.enabled:
        raise ConfigError("Both DexScreener and GeckoTerminal are disabled - enable at least one.")
    return cfg


def _learning(raw: dict) -> LearningSettings:
    """The learning: section is optional (older config files don't have it)."""
    sec = raw.get("learning")
    if sec is None:
        return LearningSettings()
    if not isinstance(sec, dict):
        raise ConfigError("'learning:' in config.yaml should contain indented settings.")
    d = LearningSettings()
    p = "learning"

    def opt(key, kind, **kw):
        return _get(sec, p, key, kind, **kw) if key in sec else getattr(d, key)

    mode = str(opt("mode", str)).strip().lower()
    if mode not in ("auto", "suggest"):
        raise ConfigError(f"'learning.mode' must be auto or suggest (got {mode!r}).")
    out = LearningSettings(
        enabled=opt("enabled", bool), mode=mode,
        retrain_every_hours=opt("retrain_every_hours", float, minimum=0.5, maximum=168),
        min_trades_for_exits=opt("min_trades_for_exits", int, minimum=5),
        min_trades_per_pattern=opt("min_trades_per_pattern", int, minimum=5),
        max_score_penalty=opt("max_score_penalty", float, minimum=0, maximum=50),
        tp_min_pct=opt("tp_min_pct", float, minimum=1, maximum=100),
        tp_max_pct=opt("tp_max_pct", float, minimum=1, maximum=200),
        sl_min_pct=opt("sl_min_pct", float, minimum=1, maximum=50),
        sl_max_pct=opt("sl_max_pct", float, minimum=1, maximum=50),
        max_step_pct=opt("max_step_pct", float, minimum=0.5, maximum=20),
        send_trade_reviews=opt("send_trade_reviews", bool),
        send_updates=opt("send_updates", bool),
    )
    if out.tp_min_pct > out.tp_max_pct or out.sl_min_pct > out.sl_max_pct:
        raise ConfigError("In 'learning:', each *_min_pct must be no bigger than its *_max_pct.")
    return out


def _timemachine(raw: dict) -> TimeMachineSettings:
    """The timemachine: section is optional (older config files don't have it)."""
    sec = raw.get("timemachine")
    if sec is None:
        return TimeMachineSettings()
    if not isinstance(sec, dict):
        raise ConfigError("'timemachine:' in config.yaml should contain indented settings.")
    d = TimeMachineSettings()

    def opt(key, kind, **kw):
        return _get(sec, "timemachine", key, kind, **kw) if key in sec else getattr(d, key)

    mode = str(opt("mode", str)).strip().lower()
    if mode not in ("gate", "info"):
        raise ConfigError(f"'timemachine.mode' must be gate or info (got {mode!r}).")
    return TimeMachineSettings(
        enabled=opt("enabled", bool), mode=mode,
        replays=opt("replays", int, minimum=100, maximum=20000),
        lookback_hours=opt("lookback_hours", float, minimum=2, maximum=80),
        min_history_bars=opt("min_history_bars", int, minimum=6, maximum=900),
        min_expected_pct=opt("min_expected_pct", float, minimum=-20, maximum=20),
        max_checks_per_scan=opt("max_checks_per_scan", int, minimum=1, maximum=20),
        seed=opt("seed", int, minimum=0),
    )


def _optional(sec, path: str, defaults):
    """Read an optional settings block: missing keys keep their defaults."""
    if sec is None:
        return lambda key, kind, **kw: getattr(defaults, key)
    if not isinstance(sec, dict):
        raise ConfigError(f"'{path}:' in config.yaml should contain indented settings.")
    return lambda key, kind, **kw: (_get(sec, path, key, kind, **kw) if key in sec
                                    else getattr(defaults, key))


def _choice(value, path: str, allowed) -> str:
    v = str(value).strip().lower()
    if v not in allowed:
        raise ConfigError(f"'{path}' must be one of: {', '.join(allowed)} (got {value!r}).")
    return v


def _entry_exits(stg: dict) -> tuple[EntrySettings, ExitSettings]:
    e = _optional(stg.get("entry"), "strategy.entry", EntrySettings())
    entry = EntrySettings(
        mode=_choice(e("mode", str), "strategy.entry.mode", ENTRY_MODES),
        pullback_dip_pct=e("pullback_dip_pct", float, minimum=0.5, maximum=50),
        pullback_max_dip_pct=e("pullback_max_dip_pct", float, minimum=1, maximum=80),
        pullback_window_minutes=e("pullback_window_minutes", float, minimum=2, maximum=240),
        confirm_after_minutes=e("confirm_after_minutes", float, minimum=1, maximum=60),
        confirm_window_minutes=e("confirm_window_minutes", float, minimum=2, maximum=240),
    )
    if entry.pullback_max_dip_pct <= entry.pullback_dip_pct:
        raise ConfigError("'strategy.entry.pullback_max_dip_pct' must be bigger than pullback_dip_pct.")
    x = _optional(stg.get("exits"), "strategy.exits", ExitSettings())
    exits = ExitSettings(
        mode=_choice(x("mode", str), "strategy.exits.mode", EXIT_MODES),
        vol_stop_mult=x("vol_stop_mult", float, minimum=0.5, maximum=20),
        vol_reward_risk=x("vol_reward_risk", float, minimum=0.5, maximum=10),
        min_stop_pct=x("min_stop_pct", float, minimum=1, maximum=50),
        max_stop_pct=x("max_stop_pct", float, minimum=1, maximum=60),
        min_target_pct=x("min_target_pct", float, minimum=1, maximum=100),
        max_target_pct=x("max_target_pct", float, minimum=1, maximum=300),
    )
    if exits.min_stop_pct > exits.max_stop_pct or exits.min_target_pct > exits.max_target_pct:
        raise ConfigError("In 'strategy.exits', each min_* must be no bigger than its max_*.")
    return entry, exits


def _lab(raw: dict) -> LabSettings:
    g = _optional(raw.get("lab"), "lab", LabSettings())

    def num_list(key):
        v = g(key, list)
        if not isinstance(v, list) or not v or not all(isinstance(x, (int, float)) and 0 <= x <= 100 for x in v):
            raise ConfigError(f"'lab.{key}' must be a list of scores like [70, 78, 85].")
        return sorted({float(x) for x in v})

    def mode_list(key, allowed):
        v = g(key, list)
        if not isinstance(v, list) or not v:
            raise ConfigError(f"'lab.{key}' must be a list like [{', '.join(allowed)}].")
        return [_choice(x, f"lab.{key}", allowed) for x in v]

    return LabSettings(
        enabled=g("enabled", bool), mode=_choice(g("mode", str), "lab.mode", ("auto", "suggest")),
        run_every_hours=g("run_every_hours", float, minimum=0.5, maximum=168),
        days=g("days", float, minimum=1, maximum=60),
        min_trades=g("min_trades", int, minimum=5, maximum=10000),
        folds=g("folds", int, minimum=2, maximum=10),
        thresholds=num_list("thresholds"),
        entries=mode_list("entries", ENTRY_MODES), exits=mode_list("exits", EXIT_MODES),
        watch_min_score=g("watch_min_score", float, minimum=0, maximum=100),
        pause_when_all_losing=g("pause_when_all_losing", bool),
        send_updates=g("send_updates", bool),
    )


def _majors(raw: dict) -> MajorsSettings:
    g = _optional(raw.get("majors"), "majors", MajorsSettings())
    return MajorsSettings(enabled=g("enabled", bool), in_digest=g("in_digest", bool),
                          in_daily=g("in_daily", bool),
                          timeout_seconds=g("timeout_seconds", float, minimum=1, maximum=60))
