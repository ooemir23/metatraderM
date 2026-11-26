"""Compare a live opportunity with the user's own past trades: how did similar setups end?

A setup is described by three numbers measured on the entry timeframe at the moment of the (past or present)
decision, all from closed bars: RSI14, the distance of the last close to EMA20 in ATR units, and whether
EMA20 is above (1) or below (-1) EMA50. Past trades are matched on the same symbol and direction.
"""
from typing import Any, Dict, List, Optional

RSI_TOL = 8.0        # RSI points
DIST_TOL = 0.75      # ATR units
MIN_SIMILAR = 5      # fewer similar trades than this is "not enough evidence"
MIN_WIN_RATE = 0.60  # share of similar trades that closed with a profit


def current_features(candle: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """Features of the live setup from the entry candle (MT5 closed-bar values)."""
    atr, close, rsi = candle.get("atr14"), candle.get("close"), candle.get("rsi14")
    if not atr or close is None or rsi is None:
        return None
    e20, e50 = float(candle["ema20"]), float(candle["ema50"])
    return {"rsi": float(rsi), "dist20": round((float(close) - e20) / float(atr), 3), "trend": 1 if e20 > e50 else -1}


def similar_stats(feat: Dict[str, float], symbol: str, direction: str, past: List[Dict[str, Any]]) -> Dict[str, Any]:
    """past items: {symbol, direction, net_pnl, feat: {rsi, dist20, trend}}."""
    hits = [
        t for t in past
        if t["symbol"] == symbol and t["direction"] == direction and t.get("feat")
        and abs(t["feat"]["rsi"] - feat["rsi"]) <= RSI_TOL
        and abs(t["feat"]["dist20"] - feat["dist20"]) <= DIST_TOL
        and t["feat"]["trend"] == feat["trend"]
    ]
    n = len(hits)
    wins = sum(1 for t in hits if t["net_pnl"] > 0)
    return {
        "similar": n, "wins": wins,
        "win_rate": round(100.0 * wins / n, 1) if n else 0.0,
        "net_pnl": round(sum(t["net_pnl"] for t in hits), 2),
        "strong": n >= MIN_SIMILAR and wins / n >= MIN_WIN_RATE,
    }


def history_allows(opp: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    """Autopilot may open this opportunity on the strength of its history even below the confidence threshold."""
    return bool(cfg.get("history_auto")) and (opp.get("history") or {}).get("strong") is True
