"""Deterministic MT5 trade history analyzer: accurate position reconstruction, broker/TR clock, and mistake detection."""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timezone
from statistics import median
from typing import Any, Dict, List


def trade_source(magic: int, comment: str) -> str:
    c = (comment or "").lower()
    if magic in (202611, 123462) or "mevo" in c:
        # Same magic for all panel orders; the order comment says who opened it.
        if "firsat" in c:                       # opportunity card: "MevO Firsat"
            return "Fırsat Manuel"
        if "manuel" in c or "panel" in c:       # order form: "MevO Manuel" / "MevO Panel"
            return "Panel Manuel"
        return "MevO"                           # autopilot: "MevO Auto"
    if magic == 123461 or "hma" in c:
        return "HMA Bot"
    if magic == 123460:
        return "Web Panel"
    return "Orijinal MT5"


def _fmt_broker_ts(ts: int) -> str:
    """Format MT5 deal/position timestamp directly in Broker/TR clock (MT5 timestamps are already server time)."""
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d %H:%M")


def analyze_snapshot(snapshot: Dict[str, Any], window_days: int | None = None) -> Dict[str, Any]:
    """Build closed trade records within the requested window, KPIs, and mistake patterns."""
    deals = snapshot.get("deals", [])
    orders = snapshot.get("orders", [])
    open_ids = {int(p.get("position_id", p.get("ticket", 0))) for p in snapshot.get("open_positions", [])}

    days = int(window_days or snapshot.get("window_days") or 90)
    broker_now = int(snapshot.get("broker_now_ts") or 0)
    if broker_now <= 0 and deals:
        broker_now = max(int(d["time"]) for d in deals)
    cutoff_ts = (broker_now - days * 86400) if broker_now > 0 else 0

    orders_by_pos: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for o in orders:
        pid = int(o.get("position_id", 0))
        if pid:
            orders_by_pos[pid].append(o)

    deals_by_pos: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for d in deals:
        pid = int(d.get("position_id", 0))
        if pid and int(d.get("type", -1)) in (0, 1):
            deals_by_pos[pid].append(d)

    closed_trades: List[Dict[str, Any]] = []
    for pid, pos_deals in deals_by_pos.items():
        if pid in open_ids:
            continue  # still currently open in MT5!

        pos_deals.sort(key=lambda r: (r["time"], r["ticket"]))
        entries_in = [r for r in pos_deals if int(r["entry"]) == 0]
        entries_out = [r for r in pos_deals if int(r["entry"]) in (1, 2, 3)]
        if not entries_in or not entries_out:
            continue

        net_vol = sum(r["volume"] * (1 if r["type"] == 0 else -1) for r in pos_deals)
        if not math.isclose(net_vol, 0.0, abs_tol=1e-5):
            continue

        open_deal = entries_in[0]
        close_deal = entries_out[-1]
        close_ts = int(close_deal["time"])
        if cutoff_ts > 0 and close_ts < cutoff_ts:
            continue  # closed before the selected lookback window

        open_ts = int(open_deal["time"])
        direction = "BUY" if int(open_deal["type"]) == 0 else "SELL"
        volume = round(sum(float(r["volume"]) for r in entries_in), 4)
        net_pnl = round(
            sum(float(r["profit"]) + float(r["commission"]) + float(r["swap"]) + float(r.get("fee", 0.0)) for r in pos_deals),
            2,
        )
        duration_min = max(0, round((close_ts - open_ts) / 60))

        pos_orders = orders_by_pos.get(pid, [])
        all_comments = " ".join((str(r.get("comment", "")) for r in pos_deals)).lower()
        close_reason = int(close_deal.get("reason", 0))  # 4=SL, 5=TP in MT5
        sl_hit = close_reason == 4 or "[sl" in all_comments
        tp_hit = close_reason == 5 or "[tp" in all_comments

        had_sl = (
            sl_hit
            or any(float(o.get("sl", 0)) > 0 for o in pos_orders)
            or any(float(d.get("sl", 0)) > 0 for d in pos_deals)
        )
        had_tp = (
            tp_hit
            or any(float(o.get("tp", 0)) > 0 for o in pos_orders)
            or any(float(d.get("tp", 0)) > 0 for d in pos_deals)
        )

        magic = int(open_deal.get("magic") or 0)   # who OPENED it; a MevO panel close carries MevO's magic and comment
        comment_txt = close_deal.get("comment") or open_deal.get("comment") or ""
        exit_tag = "TP" if tp_hit else ("SL" if sl_hit else "Manuel")

        closed_trades.append({
            "position_id": pid,
            # Who opened it: the opening deal's comment ("MevO Auto", "MevO Firsat"...), not "MevO Close" / "[sl ...]".
            "source": trade_source(magic, open_deal.get("comment") or ""),
            "magic": magic,
            "symbol": open_deal["symbol"],
            "direction": direction,
            "volume": volume,
            "open_ts": open_ts,
            "close_ts": close_ts,
            "open_time": _fmt_broker_ts(open_ts),
            "close_time": _fmt_broker_ts(close_ts),
            "open_hour_tr": datetime.fromtimestamp(open_ts, timezone.utc).hour,
            "duration_min": duration_min,
            "open_price": open_deal["price"],
            "close_price": close_deal["price"],
            "net_pnl": net_pnl,
            "had_sl": had_sl,
            "had_tp": had_tp,
            "sl_hit": sl_hit,
            "tp_hit": tp_hit,
            "exit_tag": exit_tag,
            "comment": comment_txt,
        })

    closed_trades.sort(key=lambda t: t["close_ts"])

    volumes = [t["volume"] for t in closed_trades if t["volume"] > 0]
    med_vol = median(volumes) if volumes else 0.0

    loss_streak = 0
    prev_loss_close = None
    prev_loss_vol = 0.0
    revenge_trades: List[Dict[str, Any]] = []
    after_streak_trades: List[Dict[str, Any]] = []
    no_sl_losses: List[Dict[str, Any]] = []
    oversized_losses: List[Dict[str, Any]] = []

    for t in closed_trades:
        t["loss_streak_before"] = loss_streak
        is_revenge = (
            prev_loss_close is not None
            and 0 <= (t["open_ts"] - prev_loss_close) <= 15 * 60
            and t["volume"] > prev_loss_vol
        )
        t["is_revenge"] = is_revenge
        t["is_oversized"] = med_vol > 0 and t["volume"] >= med_vol * 2.0

        if is_revenge:
            revenge_trades.append(t)
        if loss_streak >= 2:
            after_streak_trades.append(t)
        if t["net_pnl"] < 0 and not t["had_sl"]:
            no_sl_losses.append(t)
        if t["net_pnl"] < 0 and t["is_oversized"]:
            oversized_losses.append(t)

        if t["net_pnl"] < 0:
            loss_streak += 1
            prev_loss_close = t["close_ts"]
            prev_loss_vol = t["volume"]
        elif t["net_pnl"] > 0:
            loss_streak = 0
            prev_loss_close = None
            prev_loss_vol = 0.0

    wins = [t for t in closed_trades if t["net_pnl"] > 0]
    losses = [t for t in closed_trades if t["net_pnl"] < 0]
    gross_profit = round(sum(t["net_pnl"] for t in wins), 2)
    gross_loss = round(abs(sum(t["net_pnl"] for t in losses)), 2)
    net_total = round(sum(t["net_pnl"] for t in closed_trades), 2)
    total_count = len(closed_trades)
    win_rate = round((len(wins) / total_count) * 100, 1) if total_count else 0.0
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)
    avg_win = round(gross_profit / len(wins), 2) if wins else 0.0
    avg_loss = round(gross_loss / len(losses), 2) if losses else 0.0

    peak = 0.0
    cum = 0.0
    max_dd = 0.0
    for t in closed_trades:
        cum += t["net_pnl"]
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd

    sym_map: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"trades": 0, "wins": 0, "net_pnl": 0.0})
    for t in closed_trades:
        s = sym_map[t["symbol"]]
        s["trades"] += 1
        if t["net_pnl"] > 0:
            s["wins"] += 1
        s["net_pnl"] = round(s["net_pnl"] + t["net_pnl"], 2)

    by_symbol = [
        {
            "symbol": sym,
            "trades": d["trades"],
            "win_rate": round(d["wins"] / d["trades"] * 100, 1),
            "net_pnl": d["net_pnl"],
        }
        for sym, d in sorted(sym_map.items(), key=lambda kv: kv[1]["net_pnl"], reverse=True)
    ]

    hr_map: Dict[int, Dict[str, Any]] = defaultdict(lambda: {"trades": 0, "wins": 0, "net_pnl": 0.0})
    for t in closed_trades:
        h = hr_map[t["open_hour_tr"]]
        h["trades"] += 1
        if t["net_pnl"] > 0:
            h["wins"] += 1
        h["net_pnl"] = round(h["net_pnl"] + t["net_pnl"], 2)

    by_hour = [
        {
            "hour_tr": hr,
            "trades": d["trades"],
            "win_rate": round(d["wins"] / d["trades"] * 100, 1),
            "net_pnl": d["net_pnl"],
        }
        for hr, d in sorted(hr_map.items())
    ]

    mistakes = {
        "revenge_count": len(revenge_trades),
        "revenge_pnl": round(sum(t["net_pnl"] for t in revenge_trades), 2),
        "after_loss_streak_count": len(after_streak_trades),
        "after_loss_streak_pnl": round(sum(t["net_pnl"] for t in after_streak_trades), 2),
        "no_sl_loss_count": len(no_sl_losses),
        "no_sl_loss_pnl": round(sum(t["net_pnl"] for t in no_sl_losses), 2),
        "oversized_loss_count": len(oversized_losses),
        "oversized_loss_pnl": round(sum(t["net_pnl"] for t in oversized_losses), 2),
        "median_lot": round(med_vol, 4),
    }

    return {
        "summary": {
            "total_trades": total_count,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": win_rate,
            "net_pnl": net_total,
            "gross_profit": gross_profit,
            "gross_loss": gross_loss,
            "profit_factor": profit_factor,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "max_drawdown": round(max_dd, 2),
        },
        "mistakes": mistakes,
        "by_symbol": by_symbol,
        "by_hour": by_hour,
        "top_wins": sorted(wins, key=lambda t: t["net_pnl"], reverse=True)[:5],
        "top_losses": sorted(losses, key=lambda t: t["net_pnl"])[:5],
        "recent_trades": list(reversed(closed_trades[-150:])),
    }
