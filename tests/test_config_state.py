from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from fxbot.config import CONFIG_DIR, LimitViolation, Settings, load_settings
from fxbot.core.state import RunState
from fxbot.storage.db import Database


def test_default_config_loads_within_hard_limits():
    s, h = load_settings()
    assert s.account_type == "demo"
    assert s.risk.risk_per_trade_pct <= h.risk_per_trade_pct_max
    assert s.symbols


def test_hard_limit_violation_rejected(tmp_path: Path):
    shutil.copytree(CONFIG_DIR, tmp_path / "config")
    p = tmp_path / "config" / "settings.yaml"
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    data["risk"]["risk_per_trade_pct"] = 15.0  # ceiling is 10% (hard_limits.yaml, 18 Nov 2026)
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(LimitViolation, match="risk_per_trade_pct"):
        load_settings(tmp_path / "config")


def test_live_requires_allow_live():
    base = yaml.safe_load((CONFIG_DIR / "settings.yaml").read_text(encoding="utf-8"))
    base["account_type"] = "live"
    base["allow_live"] = False
    with pytest.raises(ValueError, match="allow_live"):
        Settings.model_validate(base)


def test_kill_switch_persists_across_restart(tmp_path: Path):
    db_path = tmp_path / "t.db"
    flag = tmp_path / "kill.flag"
    st = RunState(Database(db_path), flag)
    assert st.can_open_new_trades() == (True, "ok")
    st.engage_kill_switch("test", actor="pytest")
    assert flag.exists()

    st2 = RunState(Database(db_path), flag)
    assert st2.kill_switch_on
    assert st2.can_open_new_trades()[0] is False

    st2.reset_kill_switch(actor="pytest")
    assert not flag.exists() and not st2.kill_switch_on


def test_flag_file_alone_engages_kill_switch(tmp_path: Path):
    flag = tmp_path / "kill.flag"
    flag.write_text("from MT5 panel", encoding="utf-8")
    st = RunState(Database(tmp_path / "t.db"), flag)
    assert st.kill_switch_on


def test_pause_and_symbol_pause(tmp_path: Path):
    from datetime import UTC, datetime, timedelta

    st = RunState(Database(tmp_path / "t.db"), tmp_path / "kill.flag")
    st.pause("manual", actor="pytest")
    assert st.can_open_new_trades() == (False, "paused")
    st.resume(actor="pytest")
    st.pause_symbol("EURUSD", datetime.now(UTC) + timedelta(minutes=60), actor="pytest")
    assert st.can_open_new_trades("EURUSD") == (False, "EURUSD paused")
    assert st.can_open_new_trades("GBPUSD") == (True, "ok")
