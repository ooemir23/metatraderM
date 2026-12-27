"""Unit tests for the deterministic MRTALG x EMA(10) scanner and autopilot integration."""
from __future__ import annotations

import json
import time
import types

from app import mt5_connector
from app.ai_coach import scan_mrtalg_ema_opportunities
from app.autopilot import MevOAutopilot
from app.coach_db import CoachDB


def _mk_market(
    symbol: str = "XAUUSD",
    bid: float = 3600.0,
    ask: float = 3600.5,
    digits: int = 2,
    cross: str = "BULL",
    slope: str = "UP",
    side: str = "ABOVE",
    mrtalg: float = 3595.0,
    ema_fast: float = 3598.0,
    atr14: float = 12.0,
    bar_hour: int = 10,
    bar_time: int = 1_750_000_000,
    market_open: bool = True,
):
    return {
        "symbol": symbol,
        "market_open": market_open,
        "entry_tf": "H1",
        "trend_tf": "H4",
        "digits": digits,
        "bid": bid,
        "ask": ask,
        "entry_candle": {
            "tf": "H1",
            "bar_time": bar_time,
            "bar_hour": bar_hour,
            "close": bid,
            "ema20": bid,
            "ema50": bid,
            "rsi14": 55.0,
            "atr14": atr14,
            "high20": bid + 20,
            "low20": bid - 20,
            "ema_fast": ema_fast,
            "ema_fast_prev": mrtalg - 1.0 if cross == "BULL" else mrtalg + 1.0,
            "ema_fast_period": 10,
            "mrtalg": mrtalg,
            "mrtalg_prev": mrtalg - 0.5 if slope == "UP" else mrtalg + 0.5,
            "mrtalg_period": 80,
            "mrtalg_slope": slope,
            "mrtalg_cross": cross,
            "mrtalg_side": side,
        },
        "trend_candle": {
            "tf": "H4",
            "bar_time": bar_time,
            "bar_hour": bar_hour,
            "rsi14": 58.0,
            "mrtalg_side": side,
        },
    }


def test_mrtalg_scanner_bull_bear_session_and_fallback_sl():
    cfg = {
        "mrtalg_period": 80,
        "mrtalg_ema_period": 10,
        "mrtalg_sl_price": 20.0,
        "mrtalg_tp_price": 0.0,
        "mrtalg_close_on_reverse": True,
        "mrtalg_skip_us_uk_overlap": True,
    }
    # Bullish crossover outside 15:00-19:00 -> BUY with fixed $20 SL, no fixed TP
    res = scan_mrtalg_ema_opportunities([_mk_market(cross="BULL", bar_hour=10)], cfg)
    o = res["opportunities"][0]
    assert o["action"] == "BUY" and o["sl"] == 3580.5 and o["tp"] == 0.0 and o["confidence"] == 90

    # Same crossover inside 15:00-19:00 overlap -> WAIT
    res_skip = scan_mrtalg_ema_opportunities([_mk_market(cross="BULL", bar_hour=16)], cfg)
    assert res_skip["opportunities"][0]["action"] == "WAIT"
    assert "15:00–19:00" in res_skip["opportunities"][0]["reason"]

    # EURUSD with sl_price=20.0 (> 50% of 1.10) falls back safely to 1.5x ATR instead of negative SL
    res_fx = scan_mrtalg_ema_opportunities(
        [_mk_market(symbol="EURUSD", bid=1.1000, ask=1.1002, digits=5, cross="BEAR", slope="DOWN", side="BELOW",
                    mrtalg=1.1010, ema_fast=1.1005, atr14=0.0020, bar_hour=9)],
        cfg,
    )
    fx = res_fx["opportunities"][0]
    assert fx["action"] == "SELL" and fx["sl"] == round(1.1000 + 1.5 * 0.0020, 5) and fx["tp"] == 0.0


def test_mrtalg_autopilot_opens_dedupes_and_closes_on_reverse(tmp_path):
    db = CoachDB(str(tmp_path / "coach.db"))
    db.save_autopilot_settings({
        "enabled": True,
        "strategy_mode": "mrtalg_ema",
        "symbols": "XAUUSD",
        "entry_tf": "H1",
        "trend_tf": "H4",
        "lot_size": 0.10,
        "max_lot": 0.50,
        "max_open_positions": 3,
        "daily_loss_limit": 5000.0,
        "mrtalg_period": 80,
        "mrtalg_ema_period": 10,
        "mrtalg_sl_price": 20.0,
        "mrtalg_tp_price": 0.0,
        "mrtalg_close_on_reverse": True,
        "mrtalg_skip_us_uk_overlap": True,
    })

    state = {"open_positions": [], "market": _mk_market(cross="BULL", side="ABOVE", bar_time=1_750_003_600, bar_hour=10)}
    placed, closed = [], []

    class FakeConn:
        def fetch_snapshot(self, days=90, max_history_age=0.0):
            return {
                "ok": True,
                "broker_now_ts": int(time.time()),
                "account": {"login": 1, "server": "Demo", "currency": "USD", "balance": 10000.0, "equity": 10000.0},
                "open_positions": list(state["open_positions"]),
                "deals": [],
                "orders": [],
            }

        def fetch_market_data(self, symbols, entry_tf="H1", trend_tf="H4", mrt_period=80, ema_fast=10):
            return {"ok": True, "markets": [state["market"]], "clock": {"utc_offset_hours": 3.0, "source": "detected"}}

        def fetch_trade_features(self, missing, entry_tf):
            return {"ok": True, "features": {}}

        def place_order(self, **kw):
            placed.append(kw)
            state["open_positions"].append({
                "ticket": 9001, "symbol": kw["symbol"], "type": 0 if kw["direction"] == "BUY" else 1,
                "direction": kw["direction"], "volume": kw["volume"], "magic": kw["magic"],
                "comment": kw["comment"], "profit": 50.0, "swap": 0.0,
            })
            return {"ok": True, "price": 3600.5, "volume": kw["volume"], "sl": kw["sl"], "tp": kw["tp"]}

        def close_position(self, ticket, volume=0.0):
            closed.append(ticket)
            state["open_positions"] = [p for p in state["open_positions"] if p["ticket"] != ticket]
            return {"ok": True, "ticket": ticket, "profit": 50.0}

    ap = MevOAutopilot(FakeConn(), db)

    # 1. Bullish cross opens 1 BUY position with comment "MevO MRTALG"
    r1 = ap.run_once(execute_trades=True)
    assert r1["ok"] and len(placed) == 1 and placed[0]["direction"] == "BUY" and placed[0]["comment"] == "MevO MRTALG"

    # 2. If position closed manually on the same bar, same bar_time must not re-open
    state["open_positions"] = []
    ap.run_once(execute_trades=True)
    assert len(placed) == 1

    # 3. Restore open BUY; bearish cross arrives during 16:00 (overlap): closes BUY, does NOT open new SELL!
    state["open_positions"] = [{
        "ticket": 9001, "symbol": "XAUUSD", "type": 0, "direction": "BUY",
        "volume": 0.10, "magic": 202611, "comment": "MevO MRTALG", "profit": 50.0, "swap": 0.0,
    }]
    state["market"] = _mk_market(cross="BEAR", slope="DOWN", side="BELOW", bar_time=1_750_007_200, bar_hour=16)
    ap.run_once(execute_trades=True)
    assert closed == [9001]
    assert len(placed) == 1   # new SELL skipped due to 15:00-19:00 filter


def test_remote_fetch_market_data_emits_mrtalg_and_ema_fast():
    src = mt5_connector.REMOTE_SCRIPT.replace("import MetaTrader5 as mt5", "")
    ns = {}
    exec(compile(src, "REMOTE_SCRIPT", "exec"), ns)
    # Build a flat-then-sharp-rally series so EMA(10) jumps cleanly above MRTALG(80)
    rates = []
    p = 200.0
    for i in range(250):
        p = 200.0 if i < 235 else p + 4.0
        rates.append({"time": 1_700_000_000 + i * 3600, "open": p, "high": p + 1.0, "low": p - 1.0, "close": p, "spread": 20})
    now = int(time.time()) + 3 * 3600
    sinfo = types.SimpleNamespace(trade_mode=4, digits=2, point=0.01, spread=20, trade_stops_level=0, volume_min=0.01, volume_step=0.01)
    ns["mt5"] = types.SimpleNamespace(
        TIMEFRAME_M1=1, TIMEFRAME_M5=5, TIMEFRAME_M15=15, TIMEFRAME_M30=30, TIMEFRAME_H1=60, TIMEFRAME_H4=240, TIMEFRAME_D1=1440,
        SYMBOL_TRADE_MODE_FULL=4, SYMBOL_TRADE_MODE_LONGONLY=1, SYMBOL_TRADE_MODE_SHORTONLY=2,
        initialize=lambda timeout=0: True, account_info=lambda: object(),
        symbol_select=lambda *a: True, symbol_info=lambda s: sinfo,
        symbol_info_tick=lambda s: types.SimpleNamespace(bid=p, ask=p + 0.2, time=now - 5),
        symbols_get=lambda: [types.SimpleNamespace(visible=True, time=now - 5)],
        copy_rates_from_pos=lambda s, tf, pos, n: rates[max(0, len(rates) - pos - n):len(rates) - pos],
    )
    out = json.loads(ns["fetch_market_data"](["XAUUSD"], "H1", "H4", 0, "", "", 10800, 80, 10))
    ec = out["markets"][0]["entry_candle"]
    assert ec["mrtalg_period"] == 80 and ec["ema_fast_period"] == 10
    assert ec["mrtalg"] is not None and ec["ema_fast"] is not None
    assert ec["mrtalg_side"] == "ABOVE" and ec["mrtalg_slope"] == "UP"
