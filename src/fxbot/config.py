"""Typed configuration: settings.yaml + hard_limits.yaml + .env secrets."""

from __future__ import annotations

from datetime import time
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = PROJECT_ROOT / "config"

Timeframe = Literal["M1", "M5", "M15", "M30", "H1", "H4", "D1"]
FailAction = Literal["alert", "tighten", "close_all"]


class Secrets(BaseSettings):
    """Secrets from .env (or real environment variables)."""

    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    mt5_login: int | None = None
    mt5_password: SecretStr | None = None
    mt5_server: str | None = None
    mt5_terminal_path: str = r"C:\Program Files\MetaTrader 5\terminal64.exe"
    openrouter_api_key: SecretStr | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_allowed_chat_ids: str = ""
    dashboard_user: str | None = None
    dashboard_password_hash: SecretStr | None = None  # scrypt hash, never the plain password

    @field_validator("mt5_login", "dashboard_user", "dashboard_password_hash", mode="before")
    @classmethod
    def _empty_to_none(cls, v):
        return None if v in ("", None) else v

    @property
    def allowed_chat_ids(self) -> set[int]:
        return {int(x) for x in self.telegram_allowed_chat_ids.replace(" ", "").split(",") if x}


class Timeframes(BaseModel):
    trend: Timeframe = "H1"
    entry: Timeframe = "M15"


class EmaCfg(BaseModel):
    fast: int = 21
    slow: int = 50
    trend: int = 200


class FibCfg(BaseModel):
    levels: list[float] = [0.382, 0.5, 0.618]
    extensions: list[float] = [1.272, 1.618]
    swing_lookback: int = 100
    swing_strength: int = 3


class SupertrendCfg(BaseModel):
    period: int = 10
    multiplier: float = 3.0


class MacdCfg(BaseModel):
    fast: int = 12
    slow: int = 26
    signal: int = 9


class RsiBandCfg(BaseModel):
    period: int = Field(14, ge=2)
    buy_min: float = Field(50, ge=0, le=100)  # a buy needs RSI in [buy_min, buy_max]; a sell the mirror image
    buy_max: float = Field(70, ge=0, le=100)  # (100 - buy_max to 100 - buy_min), so 50 to 70 means sells 30 to 50


class IndicatorFilterCfg(BaseModel):
    """Client indicator checks (2 Dec 2026) on every automated entry (main rule set, crossover, add-ons):
    trend TF close beyond EMA ``ema.trend`` and EMA ``ema.fast`` beyond EMA ``ema.slow`` (9 / 36 / 200), entry TF
    MACD histogram on the trade's side of 0 and RSI inside the band. See ``strategy/filters.py``."""
    enabled: bool = False
    ema: bool = True
    macd: bool = True
    rsi: RsiBandCfg = RsiBandCfg()


class RetestCfg(BaseModel):
    """Client point 5 (2 Dec 2026): do not enter on the breakout / cross bar itself. Wait up to ``max_bars`` entry
    bars for price to come back to the broken level (within ``touch_atr`` ATR) and close back beyond it in the
    trade's direction, then enter at that close. See ``strategy/retest.py``."""
    enabled: bool = False
    max_bars: int = Field(8, ge=1, le=48)
    touch_atr: float = Field(0.3, ge=0, le=2)


class VolumeCfg(BaseModel):
    ma_period: int = 20
    min_ratio: float = 1.0


class LondonCfg(BaseModel):
    """London breakout of the Asian range (strategy/research_rules.py, strategy C, passed its gate on 17 Nov 2026)."""
    trend: Literal["none", "trend"] = "trend"  # trend: only in the trend-TF direction
    sl: Literal["range", "mid"] = "range"  # stop at the other side of the Asian range, or its middle
    tp_r: float = Field(2.5, gt=0)
    end_hour: int = Field(13, ge=8, le=20)  # last UTC hour (exclusive) in which a bar may open and signal


class CrossoverCfg(BaseModel):
    """Demo experiment (18 Nov 2026, research round s5 rule set J, which FAILED its gate): EMA ``fast`` crosses the
    SMA ``slow`` on ``entry`` with the ``trend`` TF trend, ATR stop, R target. Runs next to the main rule set; its
    trades carry ``Trade.strategy = "crossover"`` and are managed on ``entry`` bars with ``max_hours``."""
    enabled: bool = False
    entry: Timeframe = "H1"
    trend: Timeframe = "H4"
    pair: Literal["9/21", "21/50"] = "9/21"
    trend_filter: bool = True
    sl_atr: float = Field(3.0, gt=0)
    tp_r: float = Field(2.5, gt=0)
    max_hours: float = Field(48, gt=0)
    risk_pct: float | None = Field(None, gt=0)  # None = risk.risk_per_trade_pct
    filters: bool = True  # also the client EMA / MACD / RSI checks (strategy.filters)
    one_per_day: bool = True  # True: one decision per day and direction; False: one per cross


class SetupCfg(BaseModel):
    """One price-action setup of strategy/setups.py (16 Dec 2026, multi-strategy): smc, zone, tline or emafib. Runs
    next to the London breakout and the crossover, at each close of its ``entry`` bar, under the same limits,
    verification, news blackout and Jev; its trades carry ``Trade.strategy`` = the setup's name. ``params`` are
    ``SetupParams`` fields (k, lookback, max_bars, tp_r, sl, zone, mode, touches, tol_atr, ema, min_leg_atr, trend,
    sl_buf_atr, min_sl_atr, hours as [start, end] UTC)."""
    enabled: bool = False
    entry: Timeframe = "M15"
    trend: Timeframe = "H1"
    filters: bool = False  # also the client EMA / MACD / RSI checks (strategy.filters)
    risk_pct: float | None = Field(None, gt=0)  # None = risk.risk_per_trade_pct
    max_hours: float | None = Field(None, gt=0)  # None = trade_management.max_trade_duration_hours
    params: dict = Field(default_factory=dict)


class DailyMinCfg(BaseModel):
    """Daily minimum trade (3 Dec 2026, Nishit): demo testing wants at least one trade a server day. When nothing
    has opened by ``after_utc_hour``, a small trend trade (H1 EMA direction, market entry, ATR stop) is placed on a
    later entry bar, and retried every bar until ``until_utc_hour``. It skips the retest / MACD / RSI checks but
    keeps every safety check (spread, news blackout, margin, lot cap, daily and weekly loss rules, kill switch),
    and Jev may only shrink it, except when Jev rates the news risk high. Trades carry strategy = daily_min."""
    enabled: bool = False
    after_utc_hour: int = Field(12, ge=0, le=23)  # first UTC hour in which the trade may be placed
    until_utc_hour: int = Field(20, ge=1, le=24)  # no minimum trade at or after this UTC hour
    risk_pct: float = Field(0.5, gt=0)  # own, smaller risk per trade (% of equity); hard ceiling in hard_limits.yaml
    sl_atr: float = Field(1.5, gt=0)  # stop this many entry-TF ATR from entry
    tp_r: float = Field(1.5, gt=0)  # target in R (never below risk.min_reward_risk)

    @model_validator(mode="after")
    def _window(self):
        if self.until_utc_hour <= self.after_utc_hour:
            raise ValueError("daily_min.until_utc_hour must be after after_utc_hour")
        return self


class StrategyCfg(BaseModel):
    # pullback = EMA + Fibonacci rules (strategy/rules.py); london = London breakout (strategy/research_rules.py)
    rule_set: Literal["pullback", "london"] = "pullback"
    london: LondonCfg = LondonCfg()
    crossover: CrossoverCfg = CrossoverCfg()
    crossover_m5: CrossoverCfg = CrossoverCfg()  # second crossover (24 Dec 2026), trades: strategy = crossover_m5
    daily_min: DailyMinCfg = DailyMinCfg()
    setups: dict[str, SetupCfg] = Field(default_factory=dict)  # smc | zone | tline | emafib
    ema: EmaCfg = EmaCfg()
    filters: IndicatorFilterCfg = IndicatorFilterCfg()
    retest: RetestCfg = RetestCfg()
    fibonacci: FibCfg = FibCfg()
    supertrend: SupertrendCfg = SupertrendCfg()
    macd: MacdCfg = MacdCfg()
    volume: VolumeCfg = VolumeCfg()
    atr_period: int = 14
    min_rule_score: float = Field(0.8, ge=0, le=1)
    sl_atr_buffer: float = Field(0.3, ge=0)  # SL beyond the pullback extreme, in ATR
    min_sl_atr: float = Field(0.5, gt=0)  # SL at least this many ATR from entry
    min_sl_price: float | None = Field(None, ge=0)  # optional floor on the stop distance in price (USD for gold)
    min_trend_slope_atr: float = Field(0.0, ge=0)  # trend-strength filter, 0 = off
    trend_slope_bars: int = Field(10, ge=1)

    @property
    def crossovers(self) -> dict[str, CrossoverCfg]:
        """Every crossover strategy by its name (= ``Trade.strategy``)."""
        return {"crossover": self.crossover, "crossover_m5": self.crossover_m5}

    @model_validator(mode="after")
    def _setups_known(self):
        from fxbot.strategy.setups import setup_params  # here: strategy.setups imports this module

        for kind, cfg in self.setups.items():
            setup_params(kind, cfg)  # raises on an unknown setup or parameter
        return self


class CooldownCfg(BaseModel):
    losses: int = 3
    minutes: int = 120


class SessionCfg(BaseModel):
    """Clock-based entry blocks, in broker server time.

    ``daily_break_*`` is the gold daily break around the server day change (end exclusive; the window may cross
    midnight). ``rollover_*`` is the old forex rollover window, kept only for old configs and backtests.
    """

    daily_break_start: time | None = None
    daily_break_end: time | None = None
    rollover_start: time | None = None
    rollover_end: time | None = None
    friday_cutoff_hour: int = Field(21, ge=0, le=23)
    monday_start_hour: int = Field(1, ge=0, le=23)
    entry_utc_start: int | None = Field(None, ge=0, le=23)  # optional entry window in UTC hours
    entry_utc_end: int | None = Field(None, ge=1, le=24)


class RiskCfg(BaseModel):
    risk_per_trade_pct: float = Field(1.0, gt=0)
    max_daily_loss_pct: float = Field(3.0, gt=0)
    max_total_drawdown_pct: float = Field(10.0, gt=0)
    max_trades_per_day: int = Field(5, ge=1)
    max_open_positions: int = Field(5, ge=1)
    max_positions_per_symbol: int = Field(5, ge=1)
    max_total_open_risk_pct: float = Field(3.0, gt=0)  # sum of the open positions' risk, % of equity
    min_entry_spacing_atr: float = Field(1.0, ge=0)  # distance from the newest open entry on the symbol, 0 = off
    same_direction_only: bool = True
    max_positions_per_currency: int | None = Field(None, ge=1)  # forex exposure cap; None = off (one instrument)
    min_reward_risk: float = Field(1.5, gt=0)
    # Spread at most this fraction of the entry timeframe's ATR(14). G0 measured 0.10 on M15; use less on higher
    # entry timeframes (about 0.05 on H1, 0.025 on H4) because ATR grows with the timeframe and spread does not.
    max_spread_atr: float | None = Field(0.10, gt=0)
    max_spread_price: float | None = Field(0.60, gt=0)  # absolute spread ceiling in price (USD for gold)
    max_spread_points: int | None = Field(None, ge=0)  # legacy fixed-points limit, None = off
    min_free_margin_pct: float = Field(50, ge=0, le=100)  # free margin left after the trade, % of equity
    # Lot ceiling per 1,000 of equity (client rule: 0.05 lot per 1,000 USD on gold); None = off
    max_lots_per_1000_equity: float | None = Field(None, gt=0)
    min_lot_budget_multiple: float = Field(1.0, ge=1.0)  # min lot allowed if it risks up to this x the budget
    max_lots: float | None = Field(None, gt=0)  # absolute lot ceiling per trade (client: 0.5 on gold); None = off
    manual_max_lots: float | None = Field(None, gt=0)  # the same for manual trades; None = max_lots
    # Scale-in (29 Dec 2026), bot trades only, manual trades are not counted: at most this many bot trades open at once,
    # at most this many lots in total, and a further bot trade only while every open bot trade is in profit.
    max_bot_positions: int | None = Field(None, ge=1)
    max_total_bot_lots: float | None = Field(None, gt=0)
    scale_in_only_in_profit: bool = False
    loss_streak_cooldown: CooldownCfg = CooldownCfg()
    # Client rules (2 Dec 2026): this many losing trades in a row on one server day = no more entries that day;
    # this many losing trades in one week (Mon to Fri, server time) = no entries until next week (review). None = off
    max_losses_in_row_per_day: int | None = Field(None, ge=1)
    max_losses_per_week: int | None = Field(None, ge=1)
    session: SessionCfg = SessionCfg()

    @property
    def manual_lot_cap(self) -> float | None:
        return self.max_lots if self.manual_max_lots is None else self.manual_max_lots


class TrailingCfg(BaseModel):
    enabled: bool = False
    atr_mult: float = 1.5


class PartialCfg(BaseModel):
    """Book part of the profit: at ``at_r`` close ``fraction`` of the position and move the stop to breakeven."""
    enabled: bool = False
    at_r: float = Field(1.5, gt=0)
    fraction: float = Field(0.5, gt=0, lt=1)
    remove_tp: bool = True  # the rest has no fixed target and runs on the trailing stop


class LockProfitCfg(BaseModel):
    """Client point 4 (2 Dec 2026): the first move of the stop is above the entry. At ``at_r`` the stop goes to
    entry + ``lock_r`` R (plus costs), then the trailing stop takes over."""
    enabled: bool = False
    at_r: float = Field(1.0, gt=0)
    lock_r: float = Field(0.2, ge=0)


class LiveTrailCfg(BaseModel):
    """Trailing stop in price units (USD for gold), checked every ``check_seconds`` on the live price (29 Dec 2026).

    Starts once the trade is ``start_profit`` in profit. The stop then follows ``gap_start`` behind price, and the gap
    narrows in a straight line to ``gap_end`` at ``gap_end_profit``. The stop never moves back. When it starts, the
    target of a bot trade moves out to ``target_r`` (None = leave the target alone)."""
    enabled: bool = False
    start_profit: float = Field(10.0, gt=0)
    gap_start: float = Field(8.0, gt=0)
    gap_end: float = Field(5.0, gt=0)
    gap_end_profit: float = Field(20.0, gt=0)
    min_step: float = Field(0.5, ge=0)  # move the stop only when it improves by at least this much
    target_r: float | None = Field(2.5, gt=0)
    check_seconds: float = Field(2.0, ge=1)

    @model_validator(mode="after")
    def _gaps(self):
        if self.gap_start > self.start_profit:
            raise ValueError("live_trail.gap_start may not be above start_profit (the first stop would be a loss)")
        if self.gap_end > self.gap_start:
            raise ValueError("live_trail.gap_end may not be above gap_start (the gap narrows as profit grows)")
        if self.gap_end_profit <= self.start_profit:
            raise ValueError("live_trail.gap_end_profit must be above start_profit")
        return self


class ConsolidationCfg(BaseModel):
    """Book part of the profit when price goes flat (29 Dec 2026): the last ``bars`` entry bars together stayed inside
    ``max_range_atr`` x the ATR measured just before them. See ``trading.management.plan_consolidation``."""
    enabled: bool = False
    bars: int = Field(6, ge=2, le=100)
    max_range_atr: float = Field(1.5, gt=0)
    min_profit: float = Field(2.0, ge=0)  # only trades at least this far in profit (price units) are touched


class AddOnCfg(BaseModel):
    """Same-direction add-on trades in a strong trend (AFS, 18 Nov meeting). Only when every open trade on the
    symbol is already safe (stop at breakeven or better), and only if Jev takes it at the entry gate."""
    enabled: bool = False
    sl_atr: float = Field(2.0, gt=0)  # stop this many entry-TF ATR from entry
    tp_r: float = Field(2.5, gt=0)


class TradeMgmtCfg(BaseModel):
    breakeven_at_r: float = 1.0
    lock_profit: LockProfitCfg = LockProfitCfg()
    trailing: TrailingCfg = TrailingCfg()
    partial: PartialCfg = PartialCfg()
    add_ons: AddOnCfg = AddOnCfg()
    live_trail: LiveTrailCfg = LiveTrailCfg()
    consolidation: ConsolidationCfg = ConsolidationCfg()
    max_trade_duration_hours: float = 24
    exit_on_supertrend_flip: bool = True


class BlackoutCfg(BaseModel):
    high_minutes_before: int = 30
    high_minutes_after: int = 30
    medium: bool = False


class SentimentCfg(BaseModel):
    lookback_hours: int = 6
    max_headlines: int = 40
    min_confidence: float = Field(0.4, ge=0, le=1)  # ignore less confident currency scores
    max_age_minutes: int = 120  # ignore sentiment older than this
    strong: float = Field(0.6, gt=0)  # pair sentiment this far against the trade: skip
    moderate: float = Field(0.3, gt=0)  # this far against: half size
    usd_weight: float = Field(0.5, ge=0, le=1)  # gold: weight of the (inverted) USD score next to the XAU score


class ProtectCfg(BaseModel):
    """Before a high-impact event that blocks the symbol, move profitable open trades to breakeven."""
    enabled: bool = False
    minutes_before: int = Field(15, ge=1, le=240)


class NewsCfg(BaseModel):
    forexfactory_url: str = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    refresh_minutes: int = 60
    blackout: BlackoutCfg = BlackoutCfg()
    # Metals (XAU, XAG) have no calendar events of their own, so their blackout follows these currencies.
    blackout_currencies: list[str] = ["USD"]
    always_avoid: list[str] = []
    protect_open_trades: ProtectCfg = ProtectCfg()
    rss_feeds: list[str] = []
    sentiment_refresh_minutes: int = 15
    sentiment: SentimentCfg = SentimentCfg()


class ConfidenceCfg(BaseModel):
    skip_below: float = Field(4, ge=0, le=10)  # decimals allowed since 11 Dec 2026 (2.5)
    half_size_below: int = Field(7, ge=0, le=10)


class ManageCfg(BaseModel):
    """Jev manages open trades at every entry bar close: hold, tighten the stop, book half, or close.
    It can only lower risk: a stop is never loosened and nothing is added here (add-ons go through the gate)."""
    enabled: bool = False
    min_prob: float = Field(0.55, ge=0, le=1)  # an action other than hold needs at least this probability
    tighten_atr_mult: float = Field(1.5, gt=0)  # "tighten": stop this many entry-TF ATR behind price


class MemoryCfg(BaseModel):
    """Past trades Jev sees (only this account's closed trades, see ``storage.models.Trade.account_login``)."""
    enabled: bool = True
    last_n: int = Field(8, ge=0, le=30)
    lookback_trades: int = Field(200, ge=1)


class AiCfg(BaseModel):
    base_url: str = "https://openrouter.ai/api/v1"
    llm_model: str
    jev_model: str
    jev_base: str = "https://openrouter.ai"
    timeout_seconds: float = 20
    confidence: ConfidenceCfg = ConfidenceCfg()
    # Jev may raise a strong setup's risk from risk.risk_per_trade_pct up to this (None = never above the base).
    max_risk_pct: float | None = Field(None, gt=0)
    strong_confidence_min: float = Field(7.0, ge=0, le=10)  # the raise starts above this confidence (0..10)
    manage: ManageCfg = ManageCfg()
    memory: MemoryCfg = MemoryCfg()
    monthly_budget_usd: float = 30
    on_outage: Literal["approval", "skip"] = "approval"  # Jev unreachable: approval card, or skip the trade
    jev_enabled: bool = True  # false: no Jev gate at all (full size, no approval card)
    sentiment_enabled: bool = True  # false: the news-sentiment filter is not applied (calendar blackout still is)


class JumpCfg(BaseModel):
    atr_mult: float = 3.0
    window_seconds: int = 60


class FailsafeCfg(BaseModel):
    jump: JumpCfg = JumpCfg()
    on_jump: FailAction = "tighten"
    on_failure: FailAction = "tighten"
    heartbeat_seconds: int = 30


class TelegramCfg(BaseModel):
    approval_timeout_minutes: int = 5
    daily_report_time: str = "22:00"
    timezone: str = "Asia/Kolkata"


class BacktestCfg(BaseModel):
    start: str = "2023-01-01"
    initial_balance: float = 100_000
    commission_per_lot: float = 0.0  # round turn, account currency
    slippage_points: float = 2
    min_spread_points: float = 5  # spread floor; MT5 bar spreads are minimums (often 0)
    spread_floor_points: dict[str, float] = {}  # per-symbol floor, overrides min_spread_points
    in_sample_fraction: float = Field(0.7, gt=0, lt=1)
    news_filter: bool = True
    # Swap per 1.0 lot per night in account currency (negative = cost), charged at the server day change.
    # XAUUSD on MetaQuotes-Demo (G0): long -12.60, short -4.60 USD, triple on Wednesday nights.
    swap_long_per_lot: dict[str, float] = {"XAUUSD": -12.60}
    swap_short_per_lot: dict[str, float] = {"XAUUSD": -4.60}
    swap_triple_weekday: int = Field(2, ge=0, le=6)  # 0 = Monday; 2 = Wednesday


class DashboardCfg(BaseModel):
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = Field(8080, ge=1, le=65535)
    remote: bool = False  # true = login required (DASHBOARD_USER / DASHBOARD_PASSWORD_HASH in .env)
    session_hours: float = Field(12, gt=0)
    restart_seconds: float = Field(60, ge=0)  # retry the web server this often after a failure, 0 = never
    # HTTPS (needed for a login from another machine: the session cookie is Secure and browsers drop it over plain
    # HTTP). Paths are relative to the project folder. ``scripts/make_dashboard_cert.py`` makes a self-signed pair.
    tls_cert: str | None = None
    tls_key: str | None = None

    @model_validator(mode="after")
    def _tls_pair(self):
        if (self.tls_cert is None) != (self.tls_key is None):
            raise ValueError("dashboard.tls_cert and dashboard.tls_key must be set together")
        return self

    @property
    def tls(self) -> bool:
        return self.tls_cert is not None and self.tls_key is not None


class StorageCfg(BaseModel):
    db_path: str = "data/fxbot.db"
    log_dir: str = "logs"

    def db_file(self) -> Path:
        return (PROJECT_ROOT / self.db_path).resolve()

    def log_path(self) -> Path:
        return (PROJECT_ROOT / self.log_dir).resolve()


class HardLimits(BaseModel):
    risk_per_trade_pct_max: float | None = None  # None = no ceiling
    max_daily_loss_pct_max: float | None = None  # None = no ceiling
    max_total_drawdown_pct_max: float | None = None  # None = no ceiling
    max_trades_per_day_max: int | None = None  # None = no ceiling
    max_open_positions_max: int | None = None  # None = no ceiling
    max_positions_per_symbol_max: int | None = None  # None = no ceiling
    max_total_open_risk_pct_max: float | None = None  # None = no ceiling
    max_spread_atr_max: float | None = None  # None = no ceiling
    min_free_margin_pct_min: float
    min_reward_risk_min: float
    max_lots_max: float | None = None  # absolute lot ceiling; checked when set
    max_total_bot_lots_max: float | None = None  # all open bot trades together; checked when set, and then not "off"
    max_losses_in_row_per_day_max: int | None = None  # client loss rules: checked when set, and then not "off"
    max_losses_per_week_max: int | None = None
    daily_min_risk_pct_max: float | None = None  # ceiling for strategy.daily_min.risk_pct, checked when set
    max_positions_per_currency_max: int | None = None  # legacy forex ceilings, checked only when both are set
    max_spread_points_max: int | None = None


class Settings(BaseModel):
    mode: Literal["backtest", "paper", "semi_auto", "auto"] = "auto"
    display_name: str = "Gold Bot"
    account_type: Literal["demo", "live"] = "demo"
    allow_live: bool = False
    symbols: list[str]
    symbol_alias: dict[str, str] = {}  # config symbol -> broker symbol, e.g. {XAUUSD: "XAUUSD.m"}
    timeframes: Timeframes = Timeframes()
    strategy: StrategyCfg = StrategyCfg()
    risk: RiskCfg = RiskCfg()
    trade_management: TradeMgmtCfg = TradeMgmtCfg()
    news: NewsCfg = NewsCfg()
    ai: AiCfg
    failsafe: FailsafeCfg = FailsafeCfg()
    telegram: TelegramCfg = TelegramCfg()
    backtest: BacktestCfg = BacktestCfg()
    dashboard: DashboardCfg = DashboardCfg()
    storage: StorageCfg = StorageCfg()

    @model_validator(mode="after")
    def _live_guard(self):
        if self.account_type == "live" and not self.allow_live:
            raise ValueError("account_type is 'live' but allow_live is false. Set allow_live: true by hand.")
        return self

    @model_validator(mode="after")
    def _alias_unique(self):
        # Two config symbols on one broker symbol would make positions impossible to map back.
        brokers = [self.symbol_alias.get(s, s) for s in self.symbols]
        if len(set(brokers)) != len(brokers):
            raise ValueError(f"symbol_alias maps several symbols to one broker symbol: {brokers}")
        return self

    def broker_symbol(self, symbol: str) -> str:
        """The broker's name for a configured symbol (``symbol_alias``), e.g. XAUUSD -> XAUUSD.m."""
        return self.symbol_alias.get(symbol, symbol)


class LimitViolation(ValueError):
    pass


def check_hard_limits(s: Settings, h: HardLimits) -> None:
    """Raise LimitViolation if any setting is outside the hard ceilings."""
    r = s.risk
    checks = []

    def cap(value, ceiling, name):  # a ceiling that is None (removed 11 Dec 2026) is not checked
        if ceiling is not None:
            checks.append((value is not None and value <= ceiling, name, ceiling))

    cap(r.risk_per_trade_pct, h.risk_per_trade_pct_max, "risk_per_trade_pct")
    cap(r.max_daily_loss_pct, h.max_daily_loss_pct_max, "max_daily_loss_pct")
    cap(r.max_total_drawdown_pct, h.max_total_drawdown_pct_max, "max_total_drawdown_pct")
    cap(r.max_trades_per_day, h.max_trades_per_day_max, "max_trades_per_day")
    cap(r.max_open_positions, h.max_open_positions_max, "max_open_positions")
    cap(r.max_positions_per_symbol, h.max_positions_per_symbol_max, "max_positions_per_symbol")
    cap(r.max_total_open_risk_pct, h.max_total_open_risk_pct_max, "max_total_open_risk_pct")
    cap(r.max_spread_atr, h.max_spread_atr_max, "max_spread_atr")  # switching it off counts as above a ceiling
    checks += [
        (r.min_free_margin_pct >= h.min_free_margin_pct_min, "min_free_margin_pct", h.min_free_margin_pct_min),
        (r.min_reward_risk >= h.min_reward_risk_min, "min_reward_risk", h.min_reward_risk_min),
    ]
    for name, cx in s.strategy.crossovers.items():
        if cx.risk_pct is not None:
            cap(cx.risk_pct, h.risk_per_trade_pct_max, f"strategy.{name}.risk_pct")
    if h.daily_min_risk_pct_max is not None and s.strategy.daily_min.enabled:
        checks.append((s.strategy.daily_min.risk_pct <= h.daily_min_risk_pct_max, "strategy.daily_min.risk_pct",
                       h.daily_min_risk_pct_max))
    if s.ai.max_risk_pct is not None:  # Jev's raised risk counts as a risk_per_trade_pct
        cap(s.ai.max_risk_pct, h.risk_per_trade_pct_max, "ai.max_risk_pct")
    if h.max_lots_max is not None:  # switching the lot cap off counts as above the ceiling
        checks.append((r.max_lots is not None and r.max_lots <= h.max_lots_max, "max_lots", h.max_lots_max))
        if r.manual_max_lots is not None:
            checks.append((r.manual_max_lots <= h.max_lots_max, "manual_max_lots", h.max_lots_max))
    if h.max_total_bot_lots_max is not None:
        checks.append((r.max_total_bot_lots is not None and r.max_total_bot_lots <= h.max_total_bot_lots_max,
                       "max_total_bot_lots", h.max_total_bot_lots_max))
    if h.max_losses_in_row_per_day_max is not None:  # switching the rule off counts as above the ceiling
        checks.append((r.max_losses_in_row_per_day is not None and
                       r.max_losses_in_row_per_day <= h.max_losses_in_row_per_day_max, "max_losses_in_row_per_day",
                       h.max_losses_in_row_per_day_max))
    if h.max_losses_per_week_max is not None:
        checks.append((r.max_losses_per_week is not None and r.max_losses_per_week <= h.max_losses_per_week_max,
                       "max_losses_per_week", h.max_losses_per_week_max))
    if r.max_positions_per_currency is not None and h.max_positions_per_currency_max is not None:
        checks.append((r.max_positions_per_currency <= h.max_positions_per_currency_max,
                       "max_positions_per_currency", h.max_positions_per_currency_max))
    if r.max_spread_points is not None and h.max_spread_points_max is not None:
        checks.append((r.max_spread_points <= h.max_spread_points_max, "max_spread_points",
                       h.max_spread_points_max))
    bad = [f"{name} (limit {lim})" for ok, name, lim in checks if not ok]
    if bad:
        raise LimitViolation("Settings exceed hard limits: " + ", ".join(bad))


def _read_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _deep_merge(base: dict, over: dict) -> dict:
    """``over`` on top of ``base``: nested dicts are merged key by key, everything else is replaced."""
    out = dict(base)
    for k, v in over.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_settings(config_dir: Path = CONFIG_DIR) -> tuple[Settings, HardLimits]:
    """config/settings.yaml, with the optional git-ignored config/settings.local.yaml merged on top. The local file
    holds what differs on one machine (e.g. the VPS dashboard login and HTTPS), so updating the code never overwrites
    it. The hard limits are checked after the merge, so a local file cannot loosen them."""
    raw = _read_yaml(config_dir / "settings.yaml")
    local = config_dir / "settings.local.yaml"
    if local.exists():
        raw = _deep_merge(raw, _read_yaml(local))
    settings = Settings.model_validate(raw)
    limits = HardLimits.model_validate(_read_yaml(config_dir / "hard_limits.yaml"))
    check_hard_limits(settings, limits)
    return settings, limits


def load_secrets() -> Secrets:
    return Secrets()
