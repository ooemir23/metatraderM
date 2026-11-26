"""Real-time Open Position Coach: deterministic technical guardrails + actionable 1-click SL/TP advice."""
from typing import Any, Dict, List


def evaluate_open_positions(
    open_positions: List[Dict[str, Any]],
    markets_by_symbol: Dict[str, Dict[str, Any]],
    broker_now_ts: int = 0,
) -> Dict[str, Any]:
    """Generate instant, actionable coaching items and correlation warnings for every open position."""
    items: List[Dict[str, Any]] = []
    usd_exposure = 0.0  # + for Long USD, - for Short USD

    for p in open_positions:
        sym = p["symbol"]
        is_buy = p["direction"] == "BUY"
        digits = int(p.get("digits", 5))
        point = float(p.get("point", 0.0001)) or 0.0001
        entry = float(p["price_open"])
        cur = float(p["price_current"])
        sl = float(p.get("sl") or 0.0)
        tp = float(p.get("tp") or 0.0)
        vol = float(p["volume"])
        net_pnl = float(p.get("net_profit", p.get("profit", 0.0)))
        age_min = max(0, round((broker_now_ts - int(p.get("time", broker_now_ts))) / 60)) if broker_now_ts else 0

        # Rough USD directional exposure tracking
        s_up = sym.upper()
        if s_up.endswith("USD") and len(s_up) >= 6:
            usd_exposure += (-vol if is_buy else vol)
        elif s_up.startswith("USD") and len(s_up) >= 6:
            usd_exposure += (vol if is_buy else -vol)

        m = markets_by_symbol.get(sym)
        atr = float(m["entry_candle"]["atr14"]) if m and m.get("entry_candle") else 0.0
        ema20 = float(m["entry_candle"]["ema20"]) if m and m.get("entry_candle") else 0.0
        ema50 = float(m["entry_candle"]["ema50"]) if m and m.get("entry_candle") else 0.0
        rsi = float(m["entry_candle"]["rsi14"]) if m and m.get("entry_candle") else 50.0
        trend_ema20 = float(m["trend_candle"]["ema20"]) if m and m.get("trend_candle") else 0.0
        trend_ema50 = float(m["trend_candle"]["ema50"]) if m and m.get("trend_candle") else 0.0
        entry_tf = m["entry_tf"] if m else "H1"
        trend_tf = m["trend_tf"] if m else "H4"

        move = (cur - entry) if is_buy else (entry - cur)
        r_mult = None
        if sl > 0:
            risk_dist = abs(entry - sl)
            if risk_dist > 0:
                # Check if SL is already in profit/breakeven!
                sl_locked = (sl >= entry) if is_buy else (sl <= entry)
                if not sl_locked:
                    r_mult = round(move / risk_dist, 2)
                else:
                    # Estimate R using ATR or locked profit
                    base_dist = atr * 1.3 if atr > 0 else max(abs(tp - entry) / 2.0, point * 50)
                    r_mult = round(move / base_dist, 2) if base_dist > 0 else 0.0
        elif atr > 0:
            r_mult = round(move / (atr * 1.3), 2)

        status = "TUT"
        severity = "info"  # info | ok | warn | danger
        headline = "Pozisyon plan dahilinde ilerliyor."
        detail = ""
        suggested_sl = sl
        suggested_tp = tp
        quick_action = None  # None | "SET_SLTP" | "BREAKEVEN" | "TRAIL_SL" | "PARTIAL_CLOSE" | "CLOSE"
        quick_label = ""

        # 1) CRITICAL: No Stop Loss set!
        if sl <= 0:
            status = "ACİL SL KOY"
            severity = "danger"
            dist = (atr * 1.5) if atr > 0 else abs(cur) * 0.004
            suggested_sl = round((cur - dist) if is_buy else (cur + dist), digits)
            if tp <= 0:
                suggested_tp = round((cur + dist * 1.8) if is_buy else (cur - dist * 1.8), digits)
            headline = "Stop Loss (SL) tanımlı değil — korumasız açık risk!"
            detail = f"Canlı {entry_tf} ATR volatilitesine göre önerilen koruma SL: {suggested_sl}" + (
                f", TP: {suggested_tp}." if tp <= 0 else "."
            )
            quick_action = "SET_SLTP"
            quick_label = f"Önerilen SL Koy ({suggested_sl})"

        # 2) Strong Profit >= +1.8R -> Lock profit (Trailing SL + Partial close option)
        elif r_mult is not None and r_mult >= 1.8:
            lock_price = round(entry + (move * 0.5 if is_buy else -move * 0.5), digits)
            better_than_current = (lock_price > sl) if is_buy else (lock_price < sl)
            if better_than_current:
                status = "KÂR KİLİTLE"
                severity = "ok"
                suggested_sl = lock_price
                headline = f"Harika gidiyor (+{r_mult}R kârda) — kârın yarısını kilitle!"
                detail = f"SL seviyesini {sl} -> {lock_price} çekerek kârı garantiye alabilir veya %50 kısmi kâr alabilirsin."
                quick_action = "TRAIL_SL"
                quick_label = f"Kârı Kilitle (SL -> {lock_price})"
            else:
                status = "KÂRDA KORUNUYOR"
                severity = "ok"
                headline = f"Pozisyon +{r_mult}R kârda ve SL kâr bölgesinde ({sl})."
                detail = "Trend devam ettikçe TP hedefini bekleyebilirsin."

        # 3) Solid Profit >= +1.0R and SL still in loss -> Move SL to Breakeven!
        elif r_mult is not None and r_mult >= 1.0 and ((is_buy and sl < entry) or (not is_buy and sl > entry)):
            buf = point * 5
            be_price = round((entry + buf) if is_buy else (entry - buf), digits)
            # Ensure valid side of current price
            if (is_buy and be_price < cur) or (not is_buy and be_price > cur):
                status = "BAŞABAŞA ÇEK"
                severity = "ok"
                suggested_sl = be_price
                headline = f"Pozisyon +{r_mult}R kâra ulaştı — SL'i girişe çekip riski sıfırla!"
                detail = f"SL {sl} seviyesinden {be_price} (Başabaş+) seviyesine çekilebilir."
                quick_action = "BREAKEVEN"
                quick_label = f"Başabaşa Çek ({be_price})"

        # 4) Trend Reversal / Structure Breakdown while in drawdown
        elif m:
            against_entry_tf = (is_buy and cur < ema20 < ema50) or (not is_buy and cur > ema20 > ema50)
            against_trend_tf = (is_buy and trend_ema20 < trend_ema50) or (not is_buy and trend_ema20 > trend_ema50)
            rsi_against = (is_buy and rsi < 38) or (not is_buy and rsi > 62)

            if against_entry_tf and against_trend_tf and net_pnl < 0:
                status = "TREND TERS DÖNDÜ"
                severity = "danger"
                headline = f"Dikkat: Hem {entry_tf} hem {trend_tf} trendi pozisyonun tersine döndü!"
                detail = (
                    f"{entry_tf} RSI: {rsi}. Fiyat EMA20 ve EMA50'nin ters tarafında; "
                    f"SL ({sl}) beklenmeden erken çıkış veya pozisyon küçültme düşünülebilir."
                )
                quick_action = "PARTIAL_CLOSE" if vol >= 0.02 else "CLOSE"
                quick_label = "%50 Küçült" if vol >= 0.02 else "Pozisyonu Kapat"
            elif against_entry_tf and rsi_against:
                status = "MOMENTUM ZAYIF"
                severity = "warn"
                headline = f"{entry_tf} zaman diliminde kısa vadeli baskı var (RSI {rsi})."
                detail = f"Üst zaman dilimi ({trend_tf}) bozulmadıysa SL ({sl}) korunarak izlenebilir."
            else:
                sl_locked = (is_buy and sl >= entry) or (not is_buy and sl <= entry)
                if sl_locked:
                    status = "RİSKSİZ TAŞINIYOR"
                    severity = "ok"
                    headline = f"SL başabaş/kâr bölgesinde ({sl}) — risksiz taşınıyor."
                else:
                    r_txt = f"{r_mult:+.2f}R" if r_mult is not None else ""
                    headline = f"Teknik yapı uyumlu ({entry_tf} RSI: {rsi}) {r_txt}".strip()
                    detail = f"Giriş: {entry} · Güncel: {cur} · SL: {sl} · TP: {tp or 'Yok'}"

        items.append({
            "ticket": p["ticket"],
            "symbol": sym,
            "source": p.get("source", "Orijinal MT5"),
            "in_watchlist": p.get("in_watchlist", True),
            "direction": p["direction"],
            "volume": vol,
            "price_open": entry,
            "price_current": cur,
            "sl": sl,
            "tp": tp,
            "net_profit": net_pnl,
            "r_multiple": r_mult,
            "age_min": age_min,
            "open_time": int(p.get("time", 0)),   # broker clock seconds, as MT5 shows it
            "status": status,
            "severity": severity,
            "headline": headline,
            "detail": detail,
            "suggested_sl": suggested_sl,
            "suggested_tp": suggested_tp,
            "quick_action": quick_action,
            "quick_label": quick_label,
        })

    portfolio_warnings: List[str] = []
    if len(open_positions) >= 2 and abs(usd_exposure) >= 0.25:
        side = "USD Alım (Long USD)" if usd_exposure > 0 else "USD Satış (Short USD)"
        portfolio_warnings.append(
            f"Korelasyon Uyarısı: Açık pozisyonlarınızda toplam {abs(usd_exposure):.2f} lot yönlü {side} birikimi var. Olası ABD verisinde tüm işlemler aynı anda etkilenebilir."
        )
    no_sl_open = sum(1 for p in open_positions if float(p.get("sl") or 0) <= 0)
    if no_sl_open > 0:
        portfolio_warnings.append(f"Acil Risk Uyarısı: {no_sl_open} adet açık pozisyonunuzda Stop Loss (SL) bulunmuyor!")

    return {
        "items": items,
        "portfolio_warnings": portfolio_warnings,
    }
