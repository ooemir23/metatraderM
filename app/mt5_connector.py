"""RPyC connector to MetaTrader 5 for history, live market data, order execution, and SL/TP management."""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List

import rpyc

MEVO_MAGIC = 202611

REMOTE_SCRIPT = """
import json
import math
import time
from datetime import datetime, timedelta, timezone
import MetaTrader5 as mt5

_ENFORCE_LOGIN = False   # set by MT5Connector when an account was chosen in the panel

def _init_mt5():
    if mt5.initialize(timeout=10000):
        return True
    try:
        return bool(mt5.initialize(path="C:\\\\Program Files\\\\MetaTrader 5\\\\terminal64.exe", timeout=10000))
    except TypeError:
        return False

def _ensure_ready(login_id=0, password="", server=""):
    if not _init_mt5():
        return None, f"MT5 initialize failed: {mt5.last_error()}"
    info = mt5.account_info()
    # Panel-selected account: if the terminal is on another account (e.g. after a restart), log back in.
    if (_ENFORCE_LOGIN and info is not None and login_id and password and server
            and (int(info.login) != int(login_id) or str(info.server) != str(server))):
        mt5.login(login=int(login_id), password=str(password), server=str(server))
        info = mt5.account_info()
        if info is None or int(info.login) != int(login_id):
            return None, f"MT5 hesabına ({login_id}) yeniden giriş yapılamadı: {mt5.last_error()}"
    if info is None and login_id and password and server:
        mt5.login(login=int(login_id), password=str(password), server=str(server))
        info = mt5.account_info()
    if info is None:
        return None, f"MT5 account_info unavailable: {mt5.last_error()}"
    return info, None

def _server_clock(configured_offset=None):
    # MT5 tick/bar times are broker server clock. The offset is NOT a fixed UTC+3: most brokers run
    # UTC+2 in winter and UTC+3 in summer. A wrong offset makes every symbol look ~1 h stale ("market
    # closed"), even 24/7 crypto. Use the configured offset (MT5_TICK_CLOCK_OFFSET_SECONDS) or vote:
    # every Market Watch quote from the last 5 minutes proposes a whole-hour offset, the majority wins
    # (one symbol with a wrong/future timestamp can no longer decide it).
    utc = time.time()
    if configured_offset is not None:
        return {"now": int(utc + int(configured_offset)), "offset": int(configured_offset), "source": "configured", "votes": 0}
    votes = {}
    for s in (mt5.symbols_get() or ()):
        t = int(getattr(s, "time", 0) or 0)
        if not getattr(s, "visible", False) or t <= 0:
            continue
        offset = int(round((t - utc) / 3600.0)) * 3600
        lag = (t - utc) - offset           # how old the quote is under that offset
        if abs(offset) <= 14 * 3600 and -60 <= lag < 300:
            votes[offset] = votes.get(offset, 0) + 1
    if votes:
        offset = max(votes, key=lambda k: (votes[k], -abs(k - 3 * 3600)))
        return {"now": int(utc + offset), "offset": offset, "source": "detected", "votes": votes[offset]}
    return {"now": int(utc + 3 * 3600), "offset": 3 * 3600, "source": "fallback", "votes": 0}

def _server_now(configured_offset=None):
    return _server_clock(configured_offset)["now"]

def fetch_mt5_snapshot(days=90, login_id=0, password="", server="", clock_offset=None, with_history=True):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})

    # Add +2 days ahead for broker UTC+3 clock and +60 days extra lookback
    # so positions opened before the window and closed inside the window have their entry deal!
    now = datetime.now(timezone.utc) + timedelta(days=2)
    window_cutoff_days = int(days)
    fetch_start = now - timedelta(days=window_cutoff_days + 62)

    # with_history=False: the caller reuses its cached deals/orders (history is the slow part)
    deals = (mt5.history_deals_get(fetch_start, now) or ()) if with_history else ()
    orders = (mt5.history_orders_get(fetch_start, now) or ()) if with_history else ()
    positions = mt5.positions_get() or ()

    # Broker server 'now' (detected offset, not a fixed UTC+3)
    broker_now_ts = _server_now(clock_offset)
    for p in positions:
        sym_tick = mt5.symbol_info_tick(p.symbol)
        if sym_tick and int(sym_tick.time) > broker_now_ts - 86400:
            broker_now_ts = max(broker_now_ts, int(sym_tick.time))

    deal_list = [{
        "ticket": int(d.ticket), "order": int(d.order), "time": int(d.time),
        "type": int(d.type), "entry": int(d.entry), "magic": int(d.magic),
        "position_id": int(d.position_id), "reason": int(getattr(d, "reason", 0)),
        "volume": float(d.volume), "price": float(d.price),
        "sl": float(getattr(d, "sl", 0.0) or 0.0),
        "tp": float(getattr(d, "tp", 0.0) or 0.0),
        "commission": float(d.commission), "swap": float(d.swap),
        "profit": float(d.profit), "fee": float(getattr(d, "fee", 0.0)),
        "symbol": str(d.symbol), "comment": str(d.comment),
    } for d in deals]

    order_list = [{
        "ticket": int(o.ticket), "position_id": int(o.position_id),
        "time_setup": int(o.time_setup), "time_done": int(o.time_done),
        "type": int(o.type), "state": int(o.state),
        "sl": float(o.sl), "tp": float(o.tp),
        "volume_initial": float(o.volume_initial),
        "symbol": str(o.symbol), "comment": str(o.comment),
    } for o in orders]

    # Sum entry commission for open positions from deals
    comm_by_pos = {}
    for d in deal_list:
        if d["entry"] == 0:
            comm_by_pos[d["position_id"]] = comm_by_pos.get(d["position_id"], 0.0) + d["commission"] + d["fee"]

    open_positions = []
    for p in positions:
        sinfo = mt5.symbol_info(p.symbol)
        digits = int(sinfo.digits) if sinfo else 5
        point = float(sinfo.point) if sinfo else 0.0001
        pid = int(getattr(p, "identifier", p.ticket))
        comm = round(comm_by_pos.get(pid, 0.0), 2)
        net_floating = round(float(p.profit) + float(p.swap) + comm, 2)
        open_positions.append({
            "ticket": int(p.ticket),
            "position_id": pid,
            "symbol": str(p.symbol),
            "digits": digits,
            "point": point,
            "type": int(p.type),
            "direction": "BUY" if int(p.type) == 0 else "SELL",
            "volume": float(p.volume),
            "price_open": round(float(p.price_open), digits),
            "price_current": round(float(p.price_current), digits),
            "sl": round(float(p.sl), digits) if float(p.sl) > 0 else 0.0,
            "tp": round(float(p.tp), digits) if float(p.tp) > 0 else 0.0,
            "profit": round(float(p.profit), 2),
            "swap": round(float(p.swap), 2),
            "commission": comm,
            "net_profit": net_floating,
            "magic": int(getattr(p, "magic", 0)),
            "time": int(p.time),
            "comment": str(getattr(p, "comment", "")),
        })

    return json.dumps({
        "ok": True,
        "broker_now_ts": broker_now_ts,
        "window_days": window_cutoff_days,
        "account": {
            "login": int(info.login), "server": str(info.server),
            "name": str(info.name), "currency": str(info.currency),
            "balance": float(info.balance), "equity": float(info.equity),
            "profit": float(info.profit), "margin_free": float(getattr(info, "margin_free", 0.0)),
            "leverage": int(info.leverage),
            "trade_mode": int(info.trade_mode),
        },
        "deals": deal_list,
        "orders": order_list,
        "open_positions": open_positions,
    }, allow_nan=False)

def fetch_live(login_id=0, password="", server=""):
    # Light real-time view: account numbers + open positions only, no history (fast path for the panel).
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    items = []
    for p in (mt5.positions_get() or ()):
        sinfo = mt5.symbol_info(p.symbol)
        digits = int(sinfo.digits) if sinfo else 5
        items.append({
            "ticket": int(p.ticket), "symbol": str(p.symbol),
            "price_current": round(float(p.price_current), digits),
            "sl": round(float(p.sl), digits) if float(p.sl) > 0 else 0.0,
            "tp": round(float(p.tp), digits) if float(p.tp) > 0 else 0.0,
            "profit": round(float(p.profit), 2), "swap": round(float(p.swap), 2),
        })
    return json.dumps({
        "ok": True,
        "account": {
            "login": int(info.login), "balance": float(info.balance), "equity": float(info.equity),
            "profit": float(info.profit), "margin_free": float(getattr(info, "margin_free", 0.0)),
            "margin": float(getattr(info, "margin", 0.0)), "margin_level": float(getattr(info, "margin_level", 0.0)),
        },
        "positions": items,
    }, allow_nan=False)

# Indicators identical to MT5 (iMA EMA, iRSI, iATR; inlined because this script runs in the
# remote MT5 Python process). Computed on the whole closed-bar history, no rounding (display rounds).
HISTORY_BARS = 500   # recursive EMA/RSI need a long history to match the MT5 chart value

def _ema(vals, period):
    # iMA MODE_EMA: seeded with the FIRST price, then price*k + prev*(1-k) on every bar.
    if not vals:
        return 0.0
    k = 2.0 / (period + 1.0)
    e = float(vals[0])
    for v in vals[1:]:
        e = float(v) * k + e * (1.0 - k)
    return e

def _rsi(vals, period=14):
    # iRSI (Wilder): SMA of the first `period` gains/losses, then (prev*(n-1)+x)/n smoothing. No rounding.
    if len(vals) < period + 1:
        return None
    g = [max(0.0, vals[i] - vals[i - 1]) for i in range(1, period + 1)]
    l = [max(0.0, vals[i - 1] - vals[i]) for i in range(1, period + 1)]
    ag, al = sum(g) / period, sum(l) / period
    for i in range(period + 1, len(vals)):
        d = vals[i] - vals[i - 1]
        ag = (ag * (period - 1) + max(0.0, d)) / period
        al = (al * (period - 1) + max(0.0, -d)) / period
    return 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)

def _atr(rates, period=14):
    # iATR: simple average of the last `period` True Ranges (not Wilder).
    if len(rates) <= period:
        return 0.0
    trs = []
    for i in range(1, len(rates)):
        h, l, pc = float(rates[i]["high"]), float(rates[i]["low"]), float(rates[i - 1]["close"])
        trs.append(max(h, pc) - min(l, pc))
    return sum(trs[-period:]) / period

def _median(vals):
    vals = sorted(vals)
    if not vals:
        return 0
    m = len(vals) // 2
    return vals[m] if len(vals) % 2 else (vals[m - 1] + vals[m]) / 2.0

def _candle(rates, tf, digits, mrt_period=80, ema_fast=10):
    # Closed-bar snapshot (MT5 EA rule: the forming bar never gives a signal).
    closes = [float(x["close"]) for x in rates]
    rsi = _rsi(closes, 14)
    e_fast = _ema_series(closes, int(ema_fast))
    mrt = _mrtalg_series(closes, int(mrt_period), "LWMA")
    ema_now = e_fast[-1] if e_fast else None
    ema_prev = e_fast[-2] if len(e_fast) >= 2 else None
    mrt_now = mrt[-1] if mrt else None
    mrt_prev = mrt[-2] if len(mrt) >= 2 else None
    mrt_slope = "FLAT"
    if mrt_now is not None and mrt_prev is not None:
        if mrt_now > mrt_prev:
            mrt_slope = "UP"
        elif mrt_now < mrt_prev:
            mrt_slope = "DOWN"
    mrt_cross = "NONE"
    mrt_side = "NONE"
    if ema_now is not None and mrt_now is not None:
        mrt_side = "ABOVE" if ema_now > mrt_now else ("BELOW" if ema_now < mrt_now else "EQUAL")
        if ema_prev is not None and mrt_prev is not None:
            if ema_prev <= mrt_prev and ema_now > mrt_now:
                mrt_cross = "BULL"
            elif ema_prev >= mrt_prev and ema_now < mrt_now:
                mrt_cross = "BEAR"
    return {
        "tf": tf,
        "bar_time": int(rates[-1]["time"]),
        "bar_hour": (int(rates[-1]["time"]) // 3600) % 24,
        "close": round(closes[-1], digits),
        "ema20": round(_ema(closes, 20), digits),
        "ema50": round(_ema(closes, 50), digits),
        "rsi14": round(rsi, 2) if rsi is not None else None,
        "atr14": round(_atr(rates, 14), digits),
        "high20": round(max(float(x["high"]) for x in rates[-20:]), digits),
        "low20": round(min(float(x["low"]) for x in rates[-20:]), digits),
        "ema_fast": round(ema_now, digits) if ema_now is not None else None,
        "ema_fast_prev": round(ema_prev, digits) if ema_prev is not None else None,
        "ema_fast_period": int(ema_fast),
        "mrtalg": round(mrt_now, digits) if mrt_now is not None else None,
        "mrtalg_prev": round(mrt_prev, digits) if mrt_prev is not None else None,
        "mrtalg_period": int(mrt_period),
        "mrtalg_slope": mrt_slope,
        "mrtalg_cross": mrt_cross,
        "mrtalg_side": mrt_side,
    }

def fetch_market_data(symbols, entry_tf="H1", trend_tf="H4", login_id=0, password="", server="", clock_offset=None, mrt_period=80, ema_fast=10):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    mrt_p = max(10, min(int(mrt_period or 80), 200))
    ema_p = max(2, min(int(ema_fast or 10), 100))
    tf_map = {
        "M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5, "M15": mt5.TIMEFRAME_M15,
        "M30": mt5.TIMEFRAME_M30, "H1": mt5.TIMEFRAME_H1, "H4": mt5.TIMEFRAME_H4,
        "D1": mt5.TIMEFRAME_D1,
    }
    e_key = str(entry_tf or "H1").upper()
    t_key = str(trend_tf or "H4").upper()
    e_code = tf_map.get(e_key, mt5.TIMEFRAME_M15)
    t_code = tf_map.get(t_key, mt5.TIMEFRAME_H1)
    clock = _server_clock(clock_offset)
    broker_now = clock["now"]
    # Tradeable = FULL, LONGONLY or SHORTONLY (DISABLED/CLOSEONLY are not); BTCUSD etc. trade 24/7.
    open_modes = {int(mt5.SYMBOL_TRADE_MODE_FULL), int(mt5.SYMBOL_TRADE_MODE_LONGONLY),
                  int(mt5.SYMBOL_TRADE_MODE_SHORTONLY)}

    out = []
    for sym in symbols:
        sym = str(sym).strip()
        if not sym:
            continue
        mt5.symbol_select(sym, True)
        sinfo = mt5.symbol_info(sym)
        tick = mt5.symbol_info_tick(sym)
        if not sinfo or not tick:
            continue
        # Start at position 1 = last CLOSED bar (position 0 is the forming bar).
        r_e = mt5.copy_rates_from_pos(sym, e_code, 1, HISTORY_BARS)
        r_t = mt5.copy_rates_from_pos(sym, t_code, 1, HISTORY_BARS)
        if r_e is None or len(r_e) < 51 or r_t is None or len(r_t) < 51:
            continue
        digits = int(sinfo.digits)
        point = float(sinfo.point)
        entry_c = _candle(r_e, e_key, digits, mrt_p, ema_p)
        trend_c = _candle(r_t, t_key, digits, mrt_p, ema_p)
        # Spread context: points are not comparable across symbols (BTCUSD 1000 pt = 10 USD is normal).
        # Typical = median spread of the last 100 closed entry bars (MT5 bar spread field, points).
        spread_pts = int(sinfo.spread)
        try:
            bar_spreads = [int(x["spread"]) for x in r_e[-100:]]
        except Exception:
            bar_spreads = []
        typical = _median([v for v in bar_spreads if v > 0])
        atr_e = entry_c["atr14"]
        tick_age = broker_now - int(tick.time)
        market_open = (int(sinfo.trade_mode) in open_modes) and (tick_age < 600)
        out.append({
            "symbol": sym,
            "market_open": bool(market_open),
            "tick_age_seconds": int(tick_age),
            "trade_mode": int(sinfo.trade_mode),
            "entry_tf": e_key,
            "trend_tf": t_key,
            "digits": digits,
            "point": point,
            "stops_level": int(getattr(sinfo, "trade_stops_level", 0)),
            "volume_min": float(sinfo.volume_min),
            "volume_step": float(sinfo.volume_step),
            "bid": round(float(tick.bid), digits),
            "ask": round(float(tick.ask), digits),
            "spread_points": spread_pts,
            "spread_price": round(spread_pts * point, digits),
            "spread_typical_points": typical,
            "spread_vs_typical": round(spread_pts / typical, 2) if typical else None,
            "spread_atr_pct": round(spread_pts * point / atr_e * 100.0, 1) if atr_e else None,
            "entry_candle": entry_c,
            "trend_candle": trend_c,
        })
    return json.dumps({"ok": True, "markets": out, "clock": {"utc_offset_hours": clock["offset"] / 3600.0,
                       "source": clock["source"], "votes": clock["votes"]}}, allow_nan=False)

# --- Chart data (same indicator maths as above, as full series; bars include the forming one, like the MT5 chart)
CHART_TFS = ["M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1", "MN1"]
CHART_WARMUP = 500   # extra bars before the visible window so EMA/RSI settle like on the MT5 chart

def _ema_series(vals, period):
    k, out, e = 2.0 / (period + 1.0), [], None
    for v in vals:
        e = float(v) if e is None else float(v) * k + e * (1.0 - k)
        out.append(e)
    return out

def _sma_series(vals, period):
    # MT4/MT5 iMA MODE_SMA: simple average of last `period` values. None until a full window exists.
    out, acc = [None] * len(vals), 0.0
    for i, v in enumerate(vals):
        acc += float(v)
        if i >= period:
            acc -= float(vals[i - period])
        if i >= period - 1:
            out[i] = acc / period
    return out

def _smma_series(vals, period):
    # MT4/MT5 iMA MODE_SMMA: seeded with SMA of first `period` values, then (prev*(n-1)+x)/n.
    out = [None] * len(vals)
    if len(vals) < period:
        return out
    prev = sum(float(v) for v in vals[:period]) / period
    out[period - 1] = prev
    for i in range(period, len(vals)):
        prev = (prev * (period - 1) + float(vals[i])) / period
        out[i] = prev
    return out

def _lwma_series(vals, period):
    # MT4/MT5 iMA MODE_LWMA: weights period..1, newest bar heaviest. None until a full window exists.
    out, den = [None] * len(vals), period * (period + 1) / 2.0
    for i in range(period - 1, len(vals)):
        out[i] = sum(float(vals[i - k]) * (period - k) for k in range(period)) / den
    return out

def _ma_series(vals, period, method="LWMA"):
    m = str(method or "LWMA").upper()
    if m == "SMA":
        return _sma_series(vals, period)
    if m == "EMA":
        return _ema_series(vals, period)
    if m == "SMMA":
        return _smma_series(vals, period)
    return _lwma_series(vals, period)

def _applied_price(rates, price="TYPICAL"):
    # MT4/MT5 ENUM_APPLIED_PRICE definitions.
    p = str(price or "TYPICAL").upper()
    if p == "OPEN":
        return [float(r["open"]) for r in rates]
    if p == "HIGH":
        return [float(r["high"]) for r in rates]
    if p == "LOW":
        return [float(r["low"]) for r in rates]
    if p == "MEDIAN":
        return [(float(r["high"]) + float(r["low"])) / 2.0 for r in rates]
    if p == "TYPICAL":
        return [(float(r["high"]) + float(r["low"]) + float(r["close"])) / 3.0 for r in rates]
    if p == "WEIGHTED":
        return [(float(r["high"]) + float(r["low"]) + 2.0 * float(r["close"])) / 4.0 for r in rates]
    return [float(r["close"]) for r in rates]

def _hma_series(vals, period=13, method="LWMA"):
    # MT4 HMA (matches HMA2 / standard MQL4 Hull MA):
    # medp = floor(period / 2), p = floor(sqrt(period)),
    # diff = 2 * iMA(medp, method) - iMA(period, method),
    # HMA = LWMA(diff, p).
    half = max(1, int(math.floor(period / 2.0)))
    root = max(1, int(math.floor(math.sqrt(period))))
    a, b = _ma_series(vals, half, method), _ma_series(vals, period, method)
    start = period - 1                                   # first bar where both inner averages exist
    if start >= len(vals):
        return [None] * len(vals)
    raw = [2.0 * a[i] - b[i] for i in range(start, len(vals))]
    out = [None] * len(vals)
    for i, v in enumerate(_lwma_series(raw, root)):
        if v is not None:
            out[start + i] = v
    return out

def _mrtalg_series(vals, period=80, method="LWMA"):
    # Exact MRTALG.mq4 (Slope Direction Line):
    # p = int(sqrt(period)), vect = 2*iMA(period/2, method) - iMA(period, method),
    # ExtMapBuffer = iMAOnArray(vect, p, method)  (both stages use `method`).
    half = max(1, int(period) // 2)
    root = max(1, int(math.floor(math.sqrt(period))))
    a, b = _ma_series(vals, half, method), _ma_series(vals, period, method)
    start = period - 1
    if start >= len(vals):
        return [None] * len(vals)
    vect = [2.0 * a[i] - b[i] for i in range(start, len(vals))]
    out = [None] * len(vals)
    for i, v in enumerate(_ma_series(vect, root, method)):
        if v is not None:
            out[start + i] = v
    return out

def _rsi_series(vals, period=14):
    out = [None] * len(vals)
    if len(vals) < period + 1:
        return out
    ag = sum(max(0.0, vals[i] - vals[i - 1]) for i in range(1, period + 1)) / period
    al = sum(max(0.0, vals[i - 1] - vals[i]) for i in range(1, period + 1)) / period
    for i in range(period, len(vals)):
        if i > period:
            d = vals[i] - vals[i - 1]
            ag = (ag * (period - 1) + max(0.0, d)) / period
            al = (al * (period - 1) + max(0.0, -d)) / period
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out

def _atr_series(rates, period=14):
    out = [None] * len(rates)
    trs = [0.0]
    for i in range(1, len(rates)):
        h, l, pc = float(rates[i]["high"]), float(rates[i]["low"]), float(rates[i - 1]["close"])
        trs.append(max(h, pc) - min(l, pc))
    for i in range(period, len(rates)):
        out[i] = sum(trs[i - period + 1:i + 1]) / period
    return out

def _chart_tf(name):
    code = getattr(mt5, "TIMEFRAME_" + str(name).upper(), None)
    return code if str(name).upper() in CHART_TFS else None

def _chart_rates(symbol, tf, count):
    code = _chart_tf(tf)
    if code is None:
        return None, "Geçersiz zaman dilimi: " + str(tf)
    rates = mt5.copy_rates_from_pos(symbol, code, 0, int(count))   # pos 0 = forming bar
    if rates is None or len(rates) == 0:
        mt5.symbol_select(symbol, True)
        rates = mt5.copy_rates_from_pos(symbol, code, 0, int(count))
    if rates is None or len(rates) == 0:
        return None, "Mum verisi alınamadı (" + str(symbol) + "): " + str(mt5.last_error())
    return rates, None

def _chart_quote(symbol):
    tick = mt5.symbol_info_tick(symbol)
    return {"bid": float(tick.bid), "ask": float(tick.ask), "time": int(tick.time)} if tick else None

CHART_PERIODS = {"hma": 13, "mrtalg": 80, "ema20": 20, "ema50": 50, "ema200": 200, "rsi": 14, "atr": 14}   # slot names; the period is user-set
HMA_METHODS = ("LWMA", "SMA", "EMA", "SMMA")
HMA_PRICES = ("TYPICAL", "CLOSE", "OPEN", "HIGH", "LOW", "MEDIAN", "WEIGHTED")
TF_SECONDS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400, "W1": 604800, "MN1": 2592000}

def fetch_chart(symbol, tf="H1", bars=500, login_id=0, password="", server="", periods=None, hma_cfg=None, mrtalg_cfg=None):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    P = dict(CHART_PERIODS)
    for k, v in (periods or {}).items():
        if k in P:
            P[k] = max(2, min(int(v), 400))
    hc = hma_cfg or {}
    hma_method = str(hc.get("method", "LWMA")).upper()
    if hma_method not in HMA_METHODS:
        hma_method = "LWMA"
    hma_price = str(hc.get("price", "TYPICAL")).upper()
    if hma_price not in HMA_PRICES:
        hma_price = "TYPICAL"
    try:
        hma_shift = max(-100, min(int(hc.get("shift", 0)), 100))
    except Exception:
        hma_shift = 0
    mc = mrtalg_cfg or {}
    mrt_method = str(mc.get("method", "LWMA")).upper()
    if mrt_method not in HMA_METHODS:
        mrt_method = "LWMA"
    mrt_price = str(mc.get("price", "CLOSE")).upper()
    if mrt_price not in HMA_PRICES:
        mrt_price = "CLOSE"
    bars = max(50, min(int(bars), 3000))
    rates, err = _chart_rates(symbol, tf, bars + CHART_WARMUP)
    if err:
        return json.dumps({"ok": False, "error": err})
    closes = [float(r["close"]) for r in rates]
    cut = max(0, len(rates) - bars)
    times = [int(r["time"]) for r in rates]
    tf_key = str(tf).upper()
    tf_sec = TF_SECONDS.get(tf_key, 3600)
    def line(vals):
        return [[times[i], vals[i]] for i in range(cut, len(rates)) if vals[i] is not None]
    def shifted_line(vals, shift):
        if shift == 0:
            return line(vals)
        n = len(rates)
        out = []
        for i in range(n):
            v = vals[i]
            if v is None:
                continue
            dst = i + shift
            if dst < cut:
                continue
            if dst < n:
                out.append([times[dst], v])
            else:
                out.append([times[-1] + (dst - (n - 1)) * tf_sec, v])
        return out
    hma_src = _applied_price(rates, hma_price)
    hma_vals = _hma_series(hma_src, P["hma"], hma_method)
    mrt_src = _applied_price(rates, mrt_price)
    mrt_vals = _mrtalg_series(mrt_src, P["mrtalg"], mrt_method)
    sinfo = mt5.symbol_info(symbol)
    return json.dumps({
        "ok": True, "symbol": symbol, "tf": tf_key,
        "digits": int(sinfo.digits) if sinfo else 5,
        "candles": [[times[i], float(rates[i]["open"]), float(rates[i]["high"]), float(rates[i]["low"]),
                     float(rates[i]["close"]), int(rates[i]["tick_volume"])] for i in range(cut, len(rates))],
        "ema20": line(_ema_series(closes, P["ema20"])), "ema50": line(_ema_series(closes, P["ema50"])),
        "ema200": line(_ema_series(closes, P["ema200"])), "hma": shifted_line(hma_vals, hma_shift),
        "mrtalg": line(mrt_vals),
        "rsi": line(_rsi_series(closes, P["rsi"])), "atr": line(_atr_series(rates, P["atr"])),
        "periods": P,
        "hma_cfg": {"period": P["hma"], "method": hma_method, "price": hma_price, "shift": hma_shift},
        "mrtalg_cfg": {"period": P["mrtalg"], "method": mrt_method, "price": mrt_price},
        "quote": _chart_quote(symbol),
    }, allow_nan=False)

def fetch_chart_tail(symbol, tf="H1", login_id=0, password="", server=""):
    # Cheap per-second update: the last two bars (forming + previous) and the live quote.
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    rates, err = _chart_rates(symbol, tf, 2)
    if err:
        return json.dumps({"ok": False, "error": err})
    return json.dumps({
        "ok": True,
        "candles": [[int(r["time"]), float(r["open"]), float(r["high"]), float(r["low"]),
                     float(r["close"]), int(r["tick_volume"])] for r in rates],
        "quote": _chart_quote(symbol),
    }, allow_nan=False)

# --- Market hours: symbol facts straight from MT5; trading hours inferred from MT5 bars (the Python API has
# --- no session call), in broker server time
def _infer_sessions(rates):
    # A 30-minute slot counts as open on a weekday when at least half of the sampled days had bars in it.
    # Monday = 0. Bar times are broker clock seconds; 1970-01-01 was a Thursday.
    days, count = {}, {}
    for r in rates:
        tm = int(r["time"])
        dow, slot = (tm // 86400 + 3) % 7, (tm % 86400) // 1800
        days.setdefault(dow, set()).add(tm // 86400)
        count[(dow, slot)] = count.get((dow, slot), 0) + 1
    out = {}
    for dow, ds in days.items():
        need = max(1, (len(ds) + 1) // 2)
        slots = sorted(s for (d, s), c in count.items() if d == dow and c >= need)
        ranges = []
        for s in slots:
            if ranges and ranges[-1][1] == s * 30:
                ranges[-1][1] = (s + 1) * 30
            else:
                ranges.append([s * 30, (s + 1) * 30])
        if ranges:
            out[str(dow)] = ranges
    return out

def fetch_market_hours(symbols, session_symbols=(), login_id=0, password="", server="", clock_offset=None):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    clock = _server_clock(clock_offset)
    open_modes = {int(mt5.SYMBOL_TRADE_MODE_FULL), int(mt5.SYMBOL_TRADE_MODE_LONGONLY),
                  int(mt5.SYMBOL_TRADE_MODE_SHORTONLY)}
    want = set(session_symbols)
    out = []
    for sym in symbols:
        sym = str(sym).strip()
        if not sym:
            continue
        mt5.symbol_select(sym, True)
        sinfo = mt5.symbol_info(sym)
        if not sinfo:
            continue
        tick = mt5.symbol_info_tick(sym)
        age = clock["now"] - int(tick.time) if tick else None
        item = {
            "symbol": sym, "description": str(getattr(sinfo, "description", "") or ""),
            "path": str(getattr(sinfo, "path", "") or ""), "exchange": str(getattr(sinfo, "exchange", "") or ""),
            "trade_mode": int(sinfo.trade_mode), "tick_age_seconds": age,
            "market_open": bool(int(sinfo.trade_mode) in open_modes and age is not None and age < 600),
        }
        if sym in want:
            rates = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_M30, 0, 1344)   # ~4 weeks
            item["sessions"] = _infer_sessions(rates) if rates is not None else {}
        out.append(item)
    return json.dumps({"ok": True, "server_offset": clock["offset"], "server_clock": clock["source"],
                       "symbols": out}, allow_nan=False)

# --- Indicator context of a past trade (closed bars before its open time), for history matching
TF_SECONDS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}

def fetch_trade_features(trades, entry_tf="H1", login_id=0, password="", server=""):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    key = str(entry_tf).upper()
    code = getattr(mt5, "TIMEFRAME_" + key, None)
    if key not in TF_SECONDS or code is None:
        return json.dumps({"ok": False, "error": "Geçersiz zaman dilimi: " + key})
    out = {}
    for pid, sym, ts in trades:
        mt5.symbol_select(sym, True)
        rates = mt5.copy_rates_from(sym, code, int(ts), 400)
        if rates is None:
            continue
        rates = [r for r in rates if int(r["time"]) + TF_SECONDS[key] <= int(ts)]   # closed bars only
        if len(rates) < 60:
            continue
        closes = [float(r["close"]) for r in rates]
        atr, rsi = _atr(rates, 14), _rsi(closes, 14)
        if not atr or rsi is None:
            continue
        e20, e50 = _ema(closes, 20), _ema(closes, 50)
        out[str(pid)] = {"rsi": round(rsi, 2), "dist20": round((closes[-1] - e20) / atr, 3), "trend": 1 if e20 > e50 else -1}
    return json.dumps({"ok": True, "features": out}, allow_nan=False)

def switch_account(login_id, password, server):
    # Log the terminal into another MT5 account and verify it (mt5.login, then account_info).
    if not _init_mt5():
        return json.dumps({"ok": False, "error": f"MT5 initialize failed: {mt5.last_error()}"})
    ok = mt5.login(login=int(login_id), password=str(password), server=str(server), timeout=20000)
    info = mt5.account_info()
    if not ok or info is None or int(info.login) != int(login_id):
        return json.dumps({"ok": False, "error": f"MT5 girişi başarısız: {mt5.last_error()}"})
    return json.dumps({"ok": True, "account": {
        "login": int(info.login), "server": str(info.server), "name": str(info.name),
        "currency": str(info.currency), "trade_mode": int(info.trade_mode),
        "balance": float(info.balance)}}, allow_nan=False)

def list_broker_symbols(query="", limit=80, login_id=0, password="", server=""):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    syms = mt5.symbols_get() or ()
    q = str(query or "").strip().lower()
    out = []
    for s in syms:
        name = str(s.name)
        desc = str(getattr(s, "description", ""))
        path = str(getattr(s, "path", ""))
        if q and q not in name.lower() and q not in desc.lower() and q not in path.lower():
            continue
        out.append({"symbol": name, "description": desc, "path": path})
    out.sort(key=lambda x: (0 if q and x["symbol"].lower().startswith(q) else 1, x["symbol"]))
    return json.dumps({"ok": True, "symbols": out[:int(limit)]}, allow_nan=False)

def _filling_modes(sinfo):
    # Pick the broker's supported filling mode first (MT5 bitmask: 1=FOK, 2=IOC) to avoid 10030 retries.
    fm = int(getattr(sinfo, "filling_mode", 0) or 0)
    out = []
    if fm & 2:
        out.append(mt5.ORDER_FILLING_IOC)
    if fm & 1:
        out.append(mt5.ORDER_FILLING_FOK)
    for m in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
        if m not in out:
            out.append(m)
    return out

def execute_order(symbol, direction, volume, sl=0.0, tp=0.0, comment="MevO", magic=202611, login_id=0, password="", server=""):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    sinfo = mt5.symbol_info(symbol)
    if not sinfo or not getattr(sinfo, "visible", True):
        mt5.symbol_select(symbol, True)
        sinfo = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if not sinfo or not tick:
        return json.dumps({"ok": False, "error": f"Sembol bulunamadı veya fiyat yok: {symbol}"})

    is_buy = str(direction).upper() == "BUY"
    price = float(tick.ask if is_buy else tick.bid)
    digits = int(sinfo.digits)
    step = float(sinfo.volume_step) or 0.01
    vol = max(float(sinfo.volume_min), round(round(float(volume) / step) * step, 4))
    sl_val = round(float(sl), digits) if sl and float(sl) > 0 else 0.0
    tp_val = round(float(tp), digits) if tp and float(tp) > 0 else 0.0

    if sl_val > 0:
        if is_buy and sl_val >= price:
            return json.dumps({"ok": False, "error": f"BUY için SL ({sl_val}) güncel fiyattan ({price}) küçük olmalı"})
        if not is_buy and sl_val <= price:
            return json.dumps({"ok": False, "error": f"SELL için SL ({sl_val}) güncel fiyattan ({price}) büyük olmalı"})
    if tp_val > 0:
        if is_buy and tp_val <= price:
            return json.dumps({"ok": False, "error": f"BUY için TP ({tp_val}) güncel fiyattan ({price}) büyük olmalı"})
        if not is_buy and tp_val >= price:
            return json.dumps({"ok": False, "error": f"SELL için TP ({tp_val}) güncel fiyattan ({price}) küçük olmalı"})

    last_err = ""
    for filling in _filling_modes(sinfo):
        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": vol,
            "type": mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL,
            "price": price,
            "sl": sl_val,
            "tp": tp_val,
            "deviation": 40,
            "magic": int(magic),
            "comment": str(comment)[:31],
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": filling,
        }
        chk = mt5.order_check(req)
        if chk is None:
            last_err = f"order_check başarısız: {mt5.last_error()}"
            continue
        if int(chk.retcode) not in (0, 10009):
            last_err = f"retcode={chk.retcode} ({chk.comment})"
            if int(chk.retcode) == 10030:
                continue
            return json.dumps({"ok": False, "error": last_err})
        res = mt5.order_send(req)
        if res is None:
            return json.dumps({"ok": False, "error": f"order_send başarısız: {mt5.last_error()}"})
        if int(res.retcode) == 10009:
            return json.dumps({
                "ok": True,
                "order": int(res.order),
                "deal": int(res.deal),
                "price": float(res.price),
                "volume": float(res.volume),
                "symbol": symbol,
                "direction": "BUY" if is_buy else "SELL",
                "sl": sl_val,
                "tp": tp_val,
            })
        last_err = f"retcode={res.retcode} ({res.comment})"
        if int(res.retcode) != 10030:
            break
    return json.dumps({"ok": False, "error": last_err or "Emir gönderilemedi"})

def modify_position_sltp(ticket, sl=0.0, tp=0.0, login_id=0, password="", server=""):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    positions = mt5.positions_get(ticket=int(ticket))
    if not positions:
        return json.dumps({"ok": False, "error": f"Açık pozisyon bulunamadı: #{ticket}"})
    p = positions[0]
    sinfo = mt5.symbol_info(p.symbol)
    tick = mt5.symbol_info_tick(p.symbol)
    if not sinfo or not tick:
        return json.dumps({"ok": False, "error": "Sembol/fiyat bilgisi alınamadı"})
    digits = int(sinfo.digits)
    is_buy = int(p.type) == 0
    cur_price = float(tick.bid if is_buy else tick.ask)
    sl_val = round(float(sl), digits) if sl and float(sl) > 0 else 0.0
    tp_val = round(float(tp), digits) if tp and float(tp) > 0 else 0.0

    if sl_val > 0:
        if is_buy and sl_val >= cur_price:
            return json.dumps({"ok": False, "error": f"BUY pozisyonda SL ({sl_val}) güncel Bid fiyatından ({cur_price}) düşük olmalı"})
        if not is_buy and sl_val <= cur_price:
            return json.dumps({"ok": False, "error": f"SELL pozisyonda SL ({sl_val}) güncel Ask fiyatından ({cur_price}) yüksek olmalı"})
    if tp_val > 0:
        if is_buy and tp_val <= cur_price:
            return json.dumps({"ok": False, "error": f"BUY pozisyonda TP ({tp_val}) güncel Bid fiyatından ({cur_price}) yüksek olmalı"})
        if not is_buy and tp_val >= cur_price:
            return json.dumps({"ok": False, "error": f"SELL pozisyonda TP ({tp_val}) güncel Ask fiyatından ({cur_price}) düşük olmalı"})

    req = {
        "action": mt5.TRADE_ACTION_SLTP,
        "position": int(p.ticket),
        "symbol": str(p.symbol),
        "sl": sl_val,
        "tp": tp_val,
    }
    res = mt5.order_send(req)
    if res is not None and int(res.retcode) in (10009, 10025):
        return json.dumps({
            "ok": True,
            "ticket": int(p.ticket),
            "symbol": str(p.symbol),
            "sl": sl_val,
            "tp": tp_val,
        })
    err_txt = f"retcode={res.retcode} ({res.comment})" if res else str(mt5.last_error())
    return json.dumps({"ok": False, "error": err_txt})

def close_position_by_ticket(ticket, volume=0.0, login_id=0, password="", server=""):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    positions = mt5.positions_get(ticket=int(ticket))
    if not positions:
        return json.dumps({"ok": False, "error": f"Pozisyon bulunamadı: #{ticket}"})
    p = positions[0]
    sinfo = mt5.symbol_info(p.symbol)
    step = float(sinfo.volume_step) if sinfo and float(sinfo.volume_step) > 0 else 0.01
    vol_min = float(sinfo.volume_min) if sinfo else 0.01
    close_vol = float(p.volume)
    if volume and 0 < float(volume) < float(p.volume):
        close_vol = max(vol_min, round(round(float(volume) / step) * step, 4))
        close_vol = min(close_vol, float(p.volume))

    is_buy = int(p.type) == 0
    tick = mt5.symbol_info_tick(p.symbol)
    if not tick:
        return json.dumps({"ok": False, "error": "Fiyat alınamadı"})
    price = float(tick.bid if is_buy else tick.ask)
    last_err = ""
    for filling in (_filling_modes(sinfo) if sinfo else (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN)):
        req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "position": int(p.ticket),
            "symbol": str(p.symbol),
            "volume": close_vol,
            "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
            "price": price,
            "deviation": 50,
            "magic": int(getattr(p, "magic", 0)),
            "comment": "MevO Close",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": filling,
        }
        res = mt5.order_send(req)
        if res is not None and int(res.retcode) == 10009:
            ratio = close_vol / float(p.volume) if float(p.volume) > 0 else 1.0
            return json.dumps({
                "ok": True,
                "ticket": int(p.ticket),
                "symbol": str(p.symbol),
                "closed_volume": close_vol,
                "remaining_volume": round(max(0.0, float(p.volume) - close_vol), 4),
                "profit": round(float(p.profit) * ratio, 2),
            })
        last_err = f"retcode={res.retcode} ({res.comment})" if res else str(mt5.last_error())
        if res is not None and int(res.retcode) != 10030:
            break
    return json.dumps({"ok": False, "error": last_err or "Pozisyon kapatılamadı"})
"""


class MT5Connector:
    """Thread-safe RPyC client for MetaTrader 5."""
    def __init__(self) -> None:
        self.host = os.environ.get("MT5_HOST", "metatrader5")
        self.port = int(os.environ.get("MT5_PORT", "8001"))
        self.login_id = int(os.environ.get("MT5_LOGIN", "0") or 0)
        self.password = os.environ.get("MT5_PASSWORD", "")
        self.server = os.environ.get("MT5_SERVER", "")
        self.enforce_login = False   # True once an account is chosen in the panel (use_account)
        # Broker server - UTC in seconds (same setting as MT5Client); unset = detect from live quotes.
        raw_offset = os.environ.get("MT5_TICK_CLOCK_OFFSET_SECONDS", "").strip()
        self.clock_offset = int(raw_offset) if raw_offset else None
        self._lock = threading.Lock()
        self._channels: Dict[str, Dict[str, Any]] = {}
        self._history_cache: Dict[str, Any] | None = None

    def _channel(self, name: str) -> Dict[str, Any]:
        return self._channels.setdefault(name, {"lock": threading.Lock(), "conn": None, "stream": None})

    @staticmethod
    def _drop(ch: Dict[str, Any]) -> None:
        for key in ("conn", "stream"):
            if ch[key] is not None:
                try:
                    ch[key].close()
                except Exception:
                    pass
            ch[key] = None

    def _run_remote(self, expr: str, channel: str = "main") -> Dict[str, Any]:
        """Run expr on MT5 over a kept-open rpyc connection (one per channel, so live polling and
        orders never wait behind a slow scan). A dead connection is replaced before the call, never retried after it."""
        ch = self._channel(channel)
        with ch["lock"]:
            try:
                conn = ch["conn"]
                if conn is not None:
                    try:
                        conn.ping(timeout=3)
                    except Exception:
                        self._drop(ch)
                        conn = None
                if conn is None:
                    ch["stream"] = rpyc.SocketStream.connect(self.host, self.port, timeout=6)
                    conn = ch["conn"] = rpyc.utils.factory.connect_stream(
                        ch["stream"], rpyc.classic.SlaveService, config={"sync_request_timeout": 25},
                    )
                    conn.execute(REMOTE_SCRIPT)
                enforce = bool(self.enforce_login)
                if ch.get("enforce") != enforce:
                    conn.execute(f"_ENFORCE_LOGIN = {enforce!r}")
                    ch["enforce"] = enforce
                return json.loads(str(conn.eval(expr)))
            except Exception as exc:
                self._drop(ch)
                ch.pop("enforce", None)
                return {"ok": False, "error": f"MT5 RPyC bağlantı hatası ({self.host}:{self.port}): {exc}"}

    def use_account(self, login: int, password: str, server: str) -> None:
        """Make every later call run on this account (the terminal is logged back in if it drifts)."""
        with self._lock:
            self.login_id, self.password, self.server = int(login), str(password), str(server)
            self.enforce_login = True

    def switch_account(self, login: int, password: str, server: str) -> Dict[str, Any]:
        return self._run_remote(f"switch_account({int(login)}, {str(password)!r}, {str(server)!r})")

    def _snapshot(self, days: int, with_history: bool) -> Dict[str, Any]:
        return self._run_remote(
            f"fetch_mt5_snapshot({int(days)}, {self.login_id}, {self.password!r}, {self.server!r}, "
            f"{self.clock_offset!r}, {bool(with_history)})"
        )

    def fetch_snapshot(self, days: int = 90, max_history_age: float = 0.0) -> Dict[str, Any]:
        """Full snapshot. With max_history_age > 0 the slow deal/order history is reused while the open
        positions (ticket + volume) are unchanged and the cache is younger than that many seconds."""
        if max_history_age <= 0:
            return self._snapshot(days, True)
        light = self._snapshot(days, False)
        if not light.get("ok"):
            return light
        key = (self.login_id, self.server, int(days),
               tuple(sorted((p["ticket"], p["volume"]) for p in light["open_positions"])))
        c = self._history_cache
        if c and c["key"] == key and time.time() - c["at"] < max_history_age:
            comm = {p["ticket"]: p["commission"] for p in c["snap"]["open_positions"]}
            for p in light["open_positions"]:
                p["commission"] = comm.get(p["ticket"], 0.0)
                p["net_profit"] = round(p["profit"] + p["swap"] + p["commission"], 2)
            light["deals"], light["orders"] = c["snap"]["deals"], c["snap"]["orders"]
            return light
        full = self._snapshot(days, True)
        if full.get("ok"):
            self._history_cache = {"key": key, "at": time.time(), "snap": full}
        return full

    def fetch_market_data(
        self,
        symbols: List[str],
        entry_tf: str = "H1",
        trend_tf: str = "H4",
        mrt_period: int = 80,
        ema_fast: int = 10,
    ) -> Dict[str, Any]:
        return self._run_remote(
            f"fetch_market_data({list(symbols)!r}, {entry_tf!r}, {trend_tf!r}, {self.login_id}, {self.password!r}, "
            f"{self.server!r}, {self.clock_offset!r}, {int(mrt_period)}, {int(ema_fast)})"
        )

    def fetch_chart(
        self,
        symbol: str,
        tf: str = "H1",
        bars: int = 500,
        periods: Dict[str, int] | None = None,
        hma_cfg: Dict[str, Any] | None = None,
        mrtalg_cfg: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        return self._run_remote(
            f"fetch_chart({str(symbol)!r}, {str(tf)!r}, {int(bars)}, {self.login_id}, {self.password!r}, {self.server!r}, "
            f"{ {k: int(v) for k, v in (periods or {}).items()}!r}, {dict(hma_cfg or {})!r}, {dict(mrtalg_cfg or {})!r})",
            channel="chart",
        )

    def fetch_chart_tail(self, symbol: str, tf: str = "H1") -> Dict[str, Any]:
        return self._run_remote(
            f"fetch_chart_tail({str(symbol)!r}, {str(tf)!r}, {self.login_id}, {self.password!r}, {self.server!r})",
            channel="fast",
        )

    def fetch_market_hours(self, symbols: List[str], session_symbols: List[str] | None = None) -> Dict[str, Any]:
        return self._run_remote(
            f"fetch_market_hours({list(symbols)!r}, {list(session_symbols or [])!r}, {self.login_id}, "
            f"{self.password!r}, {self.server!r}, {self.clock_offset!r})",
            channel="chart",
        )

    def fetch_trade_features(self, trades: List[tuple], entry_tf: str = "H1") -> Dict[str, Any]:
        return self._run_remote(
            f"fetch_trade_features({[tuple(t) for t in trades]!r}, {str(entry_tf)!r}, {self.login_id}, "
            f"{self.password!r}, {self.server!r})",
            channel="chart",
        )

    def list_symbols(self, query: str = "", limit: int = 80) -> Dict[str, Any]:
        return self._run_remote(
            f"list_broker_symbols({query!r}, {int(limit)}, {self.login_id}, {self.password!r}, {self.server!r})"
        )

    def place_order(
        self,
        symbol: str,
        direction: str,
        volume: float,
        sl: float = 0.0,
        tp: float = 0.0,
        comment: str = "MevO",
        magic: int = MEVO_MAGIC,
    ) -> Dict[str, Any]:
        return self._run_remote(
            f"execute_order({symbol!r}, {direction!r}, {float(volume)}, {float(sl)}, {float(tp)}, "
            f"{comment!r}, {int(magic)}, {self.login_id}, {self.password!r}, {self.server!r})",
            channel="trade",
        )

    def modify_position(self, ticket: int, sl: float = 0.0, tp: float = 0.0) -> Dict[str, Any]:
        return self._run_remote(
            f"modify_position_sltp({int(ticket)}, {float(sl)}, {float(tp)}, {self.login_id}, {self.password!r}, {self.server!r})",
            channel="trade",
        )

    def close_position(self, ticket: int, volume: float = 0.0) -> Dict[str, Any]:
        return self._run_remote(
            f"close_position_by_ticket({int(ticket)}, {float(volume)}, {self.login_id}, {self.password!r}, {self.server!r})",
            channel="trade",
        )

    def fetch_live(self) -> Dict[str, Any]:
        return self._run_remote(f"fetch_live({self.login_id}, {self.password!r}, {self.server!r})", channel="fast")
