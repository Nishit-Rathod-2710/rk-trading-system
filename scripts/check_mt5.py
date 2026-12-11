"""Phase 0: check the MT5 connection, account, automated-trading permission and symbol data.

Read-only: it never places, modifies or closes orders.
Run:  .venv\\Scripts\\python.exe scripts\\check_mt5.py
"""

from __future__ import annotations

from fxbot.config import load_secrets, load_settings
from fxbot.mt5.gateway import MT5Error, MT5Gateway
from fxbot.mt5.market_data import MarketData


def main() -> int:
    settings, _ = load_settings()
    secrets = load_secrets()
    gw = MT5Gateway(secrets)
    ok = True
    try:
        gw.connect_sync()
        a = gw.account_summary_sync()
        t = gw.call_sync("terminal_info")
        print(f"Account  : {a.login} @ {a.server} ({a.company})")
        print(f"Type     : {'DEMO' if a.is_demo else 'LIVE  <-- WARNING'}")
        print(f"Balance  : {a.balance:.2f} {a.currency}  equity {a.equity:.2f}  leverage 1:{a.leverage}")
        print(f"Terminal : build {t.build}, connected={t.connected}, algo trading button={a.terminal_algo_enabled}")
        print(f"Account  : trading allowed={a.trade_allowed}, API/EA trading allowed={a.expert_allowed}")
        if not a.trade_allowed:
            print("ERROR: the broker does not allow trading on this account.")
            ok = False
        print(f"Common files folder: {t.commondata_path}\\Files")
        if not a.is_demo and settings.account_type == "demo":
            print("ERROR: settings say demo but the terminal is logged into a LIVE account.")
            ok = False
        if not t.trade_allowed:
            print("NOTE: enable the 'Algo Trading' button in the MT5 toolbar before demo trading.")
        if not a.expert_allowed:
            print("ERROR: this account does not allow automated trading.")
            ok = False

        md = MarketData(gw)
        offset = None
        print("\nSymbols:")
        for sym in settings.symbols:
            try:
                spec = md.ensure_symbol_sync(sym)
                for tf in (settings.timeframes.trend, settings.timeframes.entry):
                    df = md.bars_sync(sym, tf, 1000)
                    print(f"  {sym:7} {tf:3} bars={len(df):4} last closed={df.index[-1]} "
                          f"close={df['close'].iloc[-1]:.{spec.digits}f}")
                tick = gw.call_sync("symbol_info_tick", sym)
                spread_pts = round((tick.ask - tick.bid) / spec.point) if tick else None
                print(
                    f"          digits={spec.digits} tick_value={spec.tick_value} vol_min={spec.volume_min} "
                    f"step={spec.volume_step} stops_level={spec.stops_level} filling={spec.filling_mode} "
                    f"spread_pts={spread_pts} tradeable={spec.trade_allowed}"
                )
                offset = offset or md.estimate_server_utc_offset_sync(sym)
            except MT5Error as e:
                ok = False
                print(f"  {sym}: ERROR {e}")
        print(f"\nServer time offset vs UTC: {offset if offset is not None else 'unknown (market closed?)'}")
    except MT5Error as e:
        print(f"ERROR: {e}")
        print("Check MT5_LOGIN / MT5_PASSWORD / MT5_SERVER in .env, or log into the demo account in the terminal.")
        ok = False
    finally:
        gw.shutdown()
    print("\nRESULT:", "OK" if ok else "PROBLEMS FOUND")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
