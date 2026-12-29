"""Runtime-settable values (moved here from ``telegram/logic.py`` so every channel shares one whitelist).

A change is validated on a copy (type, field range, hard limits) before it is applied, and saved to
``data/runtime_overrides.json``, which is re-validated at startup.
"""

from __future__ import annotations

import html
import json
from dataclasses import dataclass
from pathlib import Path

from fxbot.config import PROJECT_ROOT, HardLimits, LimitViolation, Settings, check_hard_limits

OVERRIDES_FILE = PROJECT_ROOT / "data" / "runtime_overrides.json"

# Settings that may be changed from Telegram or the dashboard, with their type. Everything else needs a file edit.
SETTABLE: dict[str, type] = {
    "risk.risk_per_trade_pct": float,
    "risk.max_daily_loss_pct": float,
    "risk.max_total_drawdown_pct": float,
    "risk.max_trades_per_day": int,
    "risk.max_open_positions": int,
    "risk.max_positions_per_symbol": int,
    "risk.max_total_open_risk_pct": float,
    "risk.min_entry_spacing_atr": float,
    "risk.min_reward_risk": float,
    "risk.max_spread_atr": float,
    "risk.max_lots": float,
    "risk.max_bot_positions": int,
    "risk.max_total_bot_lots": float,
    "strategy.min_rule_score": float,
    "ai.max_risk_pct": float,
    "ai.on_outage": str,
    "ai.confidence.skip_below": float,
    "ai.confidence.half_size_below": int,
    "news.blackout.high_minutes_before": int,
    "news.blackout.high_minutes_after": int,
    "news.sentiment.strong": float,
    "news.sentiment.moderate": float,
    "trade_management.breakeven_at_r": float,
    "trade_management.max_trade_duration_hours": float,
    "trade_management.live_trail.start_profit": float,
    "trade_management.live_trail.gap_start": float,
    "trade_management.live_trail.gap_end": float,
    "trade_management.live_trail.gap_end_profit": float,
    "trade_management.live_trail.target_r": float,
    "trade_management.consolidation.bars": int,
    "trade_management.consolidation.max_range_atr": float,
    "telegram.approval_timeout_minutes": int,
}


# Which direction of a change raises risk. The dashboard saves a change straight away when it does not raise risk
# and asks for a confirm when it does. A key missing from both sets always counts as raising risk.
RISK_UP_WHEN_HIGHER: frozenset[str] = frozenset({
    "risk.risk_per_trade_pct", "risk.max_daily_loss_pct", "risk.max_total_drawdown_pct", "risk.max_trades_per_day",
    "risk.max_open_positions", "risk.max_positions_per_symbol", "risk.max_total_open_risk_pct",
    "risk.max_spread_atr", "risk.max_lots", "ai.max_risk_pct", "news.sentiment.strong", "news.sentiment.moderate",
    "trade_management.breakeven_at_r",
    "trade_management.max_trade_duration_hours", "risk.max_bot_positions", "risk.max_total_bot_lots",
    # A later start, a wider gap and a further target give back more open profit; a longer or tighter flat test books
    # part of the profit less often.
    "trade_management.live_trail.start_profit", "trade_management.live_trail.gap_start",
    "trade_management.live_trail.gap_end", "trade_management.live_trail.gap_end_profit",
    "trade_management.live_trail.target_r", "trade_management.consolidation.bars",
})
RISK_UP_WHEN_LOWER: frozenset[str] = frozenset({
    "risk.min_entry_spacing_atr", "risk.min_reward_risk", "strategy.min_rule_score", "ai.confidence.skip_below",
    "ai.confidence.half_size_below", "news.blackout.high_minutes_before", "news.blackout.high_minutes_after",
    "trade_management.consolidation.max_range_atr",
})
RISK_NEUTRAL: frozenset[str] = frozenset({"telegram.approval_timeout_minutes"})


def raises_risk(key: str, old, new) -> bool:
    """True when changing ``key`` from ``old`` to ``new`` lets the bot take more risk (or the key is unknown)."""
    if old == new or key in RISK_NEUTRAL:
        return False
    if key == "ai.on_outage":  # "skip" is the safe choice; anything else trades without the AI gate's answer
        return new != "skip"
    try:
        if key in RISK_UP_WHEN_HIGHER:
            return float(new) > float(old)
        if key in RISK_UP_WHEN_LOWER:
            return float(new) < float(old)
    except (TypeError, ValueError):
        return True
    return True


def e(x) -> str:
    return html.escape(str(x))


def get_value(obj, dotted: str):
    for part in dotted.split("."):
        obj = getattr(obj, part)
    return obj


def set_value(obj, dotted: str, value) -> None:
    *path, last = dotted.split(".")
    for part in path:
        obj = getattr(obj, part)
    setattr(obj, last, value)


_get, _set = get_value, set_value  # old private names


@dataclass
class SettingChange:
    key: str
    old: object
    new: object


def prepare_setting(settings: Settings, limits: HardLimits, key: str, raw: str) -> SettingChange:
    """Validate a change on a copy. Raises ValueError with a readable message."""
    if key not in SETTABLE:
        raise ValueError(f"{key} cannot be changed from Telegram. Allowed: " + ", ".join(sorted(SETTABLE)))
    try:
        value = SETTABLE[key](raw)
    except ValueError as err:
        raise ValueError(f"{key} needs a {SETTABLE[key].__name__}, got {raw!r}") from err
    trial = settings.model_copy(deep=True)
    set_value(trial, key, value)
    trial = Settings.model_validate(trial.model_dump())  # field constraints (ranges)
    try:
        check_hard_limits(trial, limits)
    except LimitViolation as err:
        raise ValueError(str(err)) from err
    return SettingChange(key, get_value(settings, key), value)


def apply_setting(settings: Settings, change: SettingChange, path: Path = OVERRIDES_FILE) -> None:
    set_value(settings, change.key, change.new)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data[change.key] = change.new
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def load_overrides(settings: Settings, limits: HardLimits, path: Path = OVERRIDES_FILE) -> list[str]:
    """Apply saved overrides at startup (re-validated; invalid ones are skipped)."""
    applied = []
    if not path.exists():
        return applied
    for key, value in json.loads(path.read_text(encoding="utf-8")).items():
        try:
            change = prepare_setting(settings, limits, key, str(value))
        except ValueError:
            continue
        set_value(settings, key, change.new)
        applied.append(f"{key}={change.new}")
    return applied


def settings_text(s: Settings) -> str:
    """Telegram HTML listing of the mode and every settable value."""
    lines = [f"<b>Mode</b> {e(s.mode)} | account {e(s.account_type)} | symbols {e(', '.join(s.symbols))}"]
    for key in sorted(SETTABLE):
        lines.append(f"{e(key)} = <code>{e(get_value(s, key))}</code>")
    return "\n".join(lines)


def settings_items(s: Settings) -> list[dict]:
    """Every settable value with its type, for the dashboard settings page."""
    return [{"key": k, "type": t.__name__, "value": get_value(s, k)} for k, t in sorted(SETTABLE.items())]
