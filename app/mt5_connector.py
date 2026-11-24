"""RPyC connector to MetaTrader 5 for history, live market data, order execution, and SL/TP management."""
import json
import os
import threading
from typing import Any, Dict, List

import rpyc

MEVO_MAGIC = 202611

REMOTE_SCRIPT = """
import json
import math
import time
from datetime import datetime, timedelta, timezone
import MetaTrader5 as mt5

def _ensure_ready(login_id=0, password="", server=""):
    if not mt5.initialize(timeout=10000):
        return None, f"MT5 initialize failed: {mt5.last_error()}"
    info = mt5.account_info()
    if info is None and login_id and password and server:
        mt5.login(login=int(login_id), password=str(password), server=str(server))
        info = mt5.account_info()
    if info is None:
        return None, f"MT5 account_info unavailable: {mt5.last_error()}"
    return info, None

def fetch_mt5_snapshot(days=90, login_id=0, password="", server=""):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})

    # Add +2 days ahead for broker UTC+3 clock and +60 days extra lookback
    # so positions opened before the window and closed inside the window have their entry deal!
    now = datetime.now(timezone.utc) + timedelta(days=2)
    window_cutoff_days = int(days)
    fetch_start = now - timedelta(days=window_cutoff_days + 62)

    deals = mt5.history_deals_get(fetch_start, now) or ()
    orders = mt5.history_orders_get(fetch_start, now) or ()
    positions = mt5.positions_get() or ()

    # Determine broker server 'now' from latest tick/deal or UTC+3
    broker_now_ts = int((datetime.now(timezone.utc) + timedelta(hours=3)).timestamp())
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

def _ema(vals, period):
    if len(vals) < period:
        return vals[-1] if vals else 0.0
    k = 2.0 / (period + 1)
    e = sum(vals[:period]) / period
    for v in vals[period:]:
        e = v * k + e * (1 - k)
    return e

def _rsi(vals, period=14):
    if len(vals) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(vals)):
        diff = vals[i] - vals[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_g = sum(gains[-period:]) / period
    avg_l = sum(losses[-period:]) / period
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return round(100.0 - (100.0 / (1.0 + rs)), 2)

def _atr(rates, period=14):
    if len(rates) <= period:
        return 0.0
    trs = []
    for i in range(1, len(rates)):
        h, l, pc = float(rates[i]["high"]), float(rates[i]["low"]), float(rates[i - 1]["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-period:]) / period

def fetch_market_data(symbols, entry_tf="M15", trend_tf="H1", login_id=0, password="", server=""):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
    tf_map = {
        "M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5, "M15": mt5.TIMEFRAME_M15,
        "M30": mt5.TIMEFRAME_M30, "H1": mt5.TIMEFRAME_H1, "H4": mt5.TIMEFRAME_H4,
        "D1": mt5.TIMEFRAME_D1,
    }
    e_key = str(entry_tf or "M15").upper()
    t_key = str(trend_tf or "H1").upper()
    e_code = tf_map.get(e_key, mt5.TIMEFRAME_M15)
    t_code = tf_map.get(t_key, mt5.TIMEFRAME_H1)
    broker_now = int((datetime.now(timezone.utc) + timedelta(hours=3)).timestamp())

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
        r_e = mt5.copy_rates_from_pos(sym, e_code, 0, 60)
        r_t = mt5.copy_rates_from_pos(sym, t_code, 0, 60)
        if r_e is None or len(r_e) < 20 or r_t is None or len(r_t) < 20:
            continue
        ce = [float(x["close"]) for x in r_e]
        ct = [float(x["close"]) for x in r_t]
        digits = int(sinfo.digits)
        tick_age = abs(broker_now - int(tick.time))
        market_open = (int(sinfo.trade_mode) == int(mt5.SYMBOL_TRADE_MODE_FULL)) and (tick_age < 600)
        out.append({
            "symbol": sym,
            "market_open": bool(market_open),
            "entry_tf": e_key,
            "trend_tf": t_key,
            "digits": digits,
            "point": float(sinfo.point),
            "stops_level": int(getattr(sinfo, "trade_stops_level", 0)),
            "volume_min": float(sinfo.volume_min),
            "volume_step": float(sinfo.volume_step),
            "bid": round(float(tick.bid), digits),
            "ask": round(float(tick.ask), digits),
            "spread_points": int(sinfo.spread),
            "entry_candle": {
                "tf": e_key,
                "ema20": round(_ema(ce, 20), digits),
                "ema50": round(_ema(ce, 50), digits),
                "rsi14": _rsi(ce, 14),
                "atr14": round(_atr(r_e, 14), digits),
                "high20": round(max(float(x["high"]) for x in r_e[-20:]), digits),
                "low20": round(min(float(x["low"]) for x in r_e[-20:]), digits),
            },
            "trend_candle": {
                "tf": t_key,
                "ema20": round(_ema(ct, 20), digits),
                "ema50": round(_ema(ct, 50), digits),
                "rsi14": _rsi(ct, 14),
                "atr14": round(_atr(r_t, 14), digits),
                "high20": round(max(float(x["high"]) for x in r_t[-20:]), digits),
                "low20": round(min(float(x["low"]) for x in r_t[-20:]), digits),
            },
        })
    return json.dumps({"ok": True, "markets": out}, allow_nan=False)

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

def execute_order(symbol, direction, volume, sl=0.0, tp=0.0, comment="MevO", magic=202611, login_id=0, password="", server=""):
    info, err = _ensure_ready(login_id, password, server)
    if err:
        return json.dumps({"ok": False, "error": err})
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
    for filling in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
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
    for filling in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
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
        self._lock = threading.Lock()

    def _run_remote(self, expr: str) -> Dict[str, Any]:
        with self._lock:
            conn = stream = None
            try:
                stream = rpyc.SocketStream.connect(self.host, self.port, timeout=6)
                conn = rpyc.utils.factory.connect_stream(
                    stream,
                    rpyc.classic.SlaveService,
                    config={"sync_request_timeout": 25},
                )
                conn.execute(REMOTE_SCRIPT)
                raw = conn.eval(expr)
                return json.loads(str(raw))
            except Exception as exc:
                return {"ok": False, "error": f"MT5 RPyC bağlantı hatası ({self.host}:{self.port}): {exc}"}
            finally:
                for obj in (conn, stream):
                    if obj is not None:
                        try:
                            obj.close()
                        except Exception:
                            pass

    def fetch_snapshot(self, days: int = 90) -> Dict[str, Any]:
        return self._run_remote(
            f"fetch_mt5_snapshot({int(days)}, {self.login_id}, {self.password!r}, {self.server!r})"
        )

    def fetch_market_data(self, symbols: List[str], entry_tf: str = "M15", trend_tf: str = "H1") -> Dict[str, Any]:
        return self._run_remote(
            f"fetch_market_data({list(symbols)!r}, {entry_tf!r}, {trend_tf!r}, {self.login_id}, {self.password!r}, {self.server!r})"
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
            f"{comment!r}, {int(magic)}, {self.login_id}, {self.password!r}, {self.server!r})"
        )

    def modify_position(self, ticket: int, sl: float = 0.0, tp: float = 0.0) -> Dict[str, Any]:
        return self._run_remote(
            f"modify_position_sltp({int(ticket)}, {float(sl)}, {float(tp)}, {self.login_id}, {self.password!r}, {self.server!r})"
        )

    def close_position(self, ticket: int, volume: float = 0.0) -> Dict[str, Any]:
        return self._run_remote(
            f"close_position_by_ticket({int(ticket)}, {float(volume)}, {self.login_id}, {self.password!r}, {self.server!r})"
        )
