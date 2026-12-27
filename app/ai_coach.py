"""MevO AI engine: history learning, chat coaching, and live opportunity scanner."""
import json
import os
import re
from typing import Any, Dict, List

import requests

DEEPSEEK_API_URL = os.environ.get("DEEPSEEK_API_URL", "https://api.deepseek.com/chat/completions")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
GEMINI_API_URL = os.environ.get(
    "GEMINI_API_URL",
    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
)
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")


def _get_llm_config() -> Dict[str, str]:
    for path in ("/config/mevo_key.json", "data/mevo_key.json"):
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                    k = str(raw.get("api_key", "")).strip()
                    if k:
                        is_gemini = k.startswith("AIza") or str(raw.get("provider", "")).lower() == "gemini"
                        url = str(raw.get("api_url", "")).strip() or (GEMINI_API_URL if is_gemini else DEEPSEEK_API_URL)
                        model = str(raw.get("model", "")).strip() or (GEMINI_MODEL if is_gemini else DEEPSEEK_MODEL)
                        return {"api_key": k, "api_url": url, "model": model}
            except Exception:
                pass
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if gemini_key:
        return {"api_key": gemini_key, "api_url": GEMINI_API_URL, "model": GEMINI_MODEL}
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    return {"api_key": deepseek_key, "api_url": DEEPSEEK_API_URL, "model": DEEPSEEK_MODEL}


def _get_api_key() -> str:
    return _get_llm_config()["api_key"]


def _call_deepseek(messages: List[Dict[str, str]], temperature: float = 0.3) -> str:
    cfg = _get_llm_config()
    api_key = cfg["api_key"]
    if not api_key:
        raise RuntimeError("AI API anahtarı (GEMINI_API_KEY veya DEEPSEEK_API_KEY) tanımlı değil.")
    resp = requests.post(
        cfg["api_url"],
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": cfg["model"],
            "messages": messages,
            "temperature": temperature,
            "max_tokens": 4096,
        },
        timeout=50,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"].strip()


def _build_context(account: Dict[str, Any], analysis: Dict[str, Any], lessons: List[Dict[str, Any]]) -> str:
    compact = {
        "hesap": {
            "login": account.get("login"),
            "server": account.get("server"),
            "currency": account.get("currency"),
            "balance": account.get("balance"),
            "equity": account.get("equity"),
        },
        "ozet": analysis.get("summary", {}),
        "hata_kaliplari": analysis.get("mistakes", {}),
        "semboller": analysis.get("by_symbol", [])[:10],
        "saatler_tr": analysis.get("by_hour", []),
        "en_iyi_5_islem": analysis.get("top_wins", []),
        "en_kotu_5_islem": analysis.get("top_losses", []),
        "son_15_islem": analysis.get("recent_trades", [])[:15],
        "kayitli_dersler": [
            {"kategori": l["category"], "baslik": l["title"], "detay": l["detail"]}
            for l in lessons[:12]
        ],
    }
    return json.dumps(compact, ensure_ascii=False)


def run_learning_analysis(
    account: Dict[str, Any],
    analysis: Dict[str, Any],
    existing_lessons: List[Dict[str, Any]],
) -> Dict[str, Any]:
    ctx = _build_context(account, analysis, existing_lessons)
    system_prompt = (
        "Sen kullanıcının kişisel MetaTrader 5 asistanı MevO'sun. "
        "Sana verilen GERÇEK hesap istatistiklerini, başarılı işlemlerini ve tespit edilen hata kalıplarını analiz et. "
        "Veri dışı hiçbir şey uydurma; sadece verilen sayılara dayan. "
        "Yanıtını mutlaka geçerli JSON olarak ver, başka hiçbir metin ekleme:\n"
        '{"summary": "2-3 cümlelik genel değerlendirme", '
        '"lessons": [{"category": "basari|hata|kural", "title": "Kısa başlık", "detail": "Sayısal veriye dayalı net ders/tavsiye"}]} '
        "(En fazla 5 adet yüksek etkili lesson üret; Türkçe yaz.)"
    )
    raw = _call_deepseek(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"MT5 Geçmiş Verisi:\n{ctx}"},
        ],
        temperature=0.25,
    )
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return {"summary": raw, "lessons": []}
    try:
        parsed = json.loads(match.group(0))
        return {
            "summary": str(parsed.get("summary", "")),
            "lessons": list(parsed.get("lessons", []))[:5],
        }
    except json.JSONDecodeError:
        return {"summary": raw, "lessons": []}


def chat_with_coach(
    question: str,
    account: Dict[str, Any],
    analysis: Dict[str, Any],
    lessons: List[Dict[str, Any]],
    history: List[Dict[str, Any]],
) -> str:
    ctx = _build_context(account, analysis, lessons)
    system_prompt = (
        "Sen kullanıcının kişisel MetaTrader 5 asistanı MevO'sun. Türkçe konuş, net ve uygulanabilir tavsiyeler ver. "
        "Sadece aşağıdaki gerçek MT5 işlem geçmişi verilerine ve kayıtlı derslere dayanarak yanıt ver; "
        "veri yoksa bunu açıkça söyle.\n\n"
        f"Güncel MT5 Verisi:\n{ctx}"
    )
    msgs = [{"role": "system", "content": system_prompt}]
    for h in history[-10:]:
        if h["role"] in ("user", "assistant"):
            msgs.append({"role": h["role"], "content": h["content"]})
    msgs.append({"role": "user", "content": question})
    return _call_deepseek(msgs, temperature=0.35)


MODE_PROMPTS: Dict[str, str] = {
    "cilgin": (
        "AKTİF MOD: ÇILGIN (MURAT) — Çok agresif, yüksek risk/yüksek getiri modu. "
        "Kısa vadeli giriş mumu kırılımlarını, sert momentum dalgalarını ve yüksek getirili (2.5–4.0x ATR TP, 1.0–1.5x ATR SL) "
        "fırsatları aktif şekilde yakala. Net yön sinyali varsa WAIT yerine cesurca BUY/SELL öner."
    ),
    "riskli": (
        "AKTİF MOD: RİSKLİ — Agresif büyüme modu. giriş mumu momentumu ve trend mumu yön sinyallerini hızlı değerlendir, "
        "1.2x ATR SL ve 2.0–3.0x ATR TP hedefleriyle fırsatları öne çıkar."
    ),
    "normal": (
        "AKTİF MOD: NORMAL — Standart dengeli mod. giriş ve trend mumu uyumu ara, "
        "1.3–1.5x ATR SL ve 2.0–2.5x ATR TP (en az 1.4 R:R) ile dengeli işlemler öner; belirsiz piyasada WAIT ver."
    ),
    "garantici": (
        "AKTİF MOD: GARANTİCİ (ONUR) — Yüksek seçicilik modu. Yalnızca giriş ve trend mumu tam uyumluysa, "
        "RSI aşırı bölgede değilse ve net destek/direnç kırılımı/geri çekilmesi varsa BUY/SELL ver; aksi halde WAIT ver."
    ),
    "guvenli": (
        "AKTİF MOD: GÜVENLİ — En korumacı sermaye koruma modu. Şüpheli veya yatay piyasada kesinlikle WAIT ver. "
        "Yalnızca çok güçlü, yüksek olasılıklı (en az 1.8 R:R) trend yönlü kurulumlarda sinyal üret."
    ),
}


def scan_opportunities(
    markets: List[Dict[str, Any]],
    analysis: Dict[str, Any],
    lessons: List[Dict[str, Any]],
    risk_mode: str = "normal",
) -> Dict[str, Any]:
    """Use live M15/H1 technical data + user's learned style AND independent market research."""
    if not markets:
        return {"market_brief": "", "opportunities": []}
    market_map = {m["symbol"]: m for m in markets}
    mode_key = risk_mode if risk_mode in MODE_PROMPTS else "normal"
    payload = {
        "risk_modu": mode_key,
        "canli_piyasa": markets,
        "kullanici_sembol_gecmisi": analysis.get("by_symbol", [])[:10],
        "ogrenilen_dersler": [
            {"kategori": l["category"], "baslik": l["title"], "detay": l["detail"]}
            for l in lessons[:10]
        ],
    }
    system_prompt = (
        "Sen MetaTrader 5 işlem asistanı MevO'sun. İKİ ayrı bakış açısıyla analiz yapacaksın:\n"
        "1) Seçili risk moduna ve kullanıcının geçmiş performansına göre BUY/SELL/WAIT kararı ve SL/TP seviyeleri.\n"
        "2) Kullanıcının geçmiş algoritmasından TAMAMEN BAĞIMSIZ olarak, saf canlı piyasa teknik verilerine "
        "(EMA20, EMA50, EMA10/ema_fast, MRTALG/mrtalg_slope/mrtalg_cross, RSI14, ATR14, High20/Low20, spread, volatilite) dayanan kendi piyasa araştırman ve fikrin.\n\n"
        f"{MODE_PROMPTS[mode_key]}\n\n"
        "Zorunlu kurallar:\n"
        "- BUY için mutlaka sl < ask < tp olmalı; SELL için mutlaka tp < bid < sl olmalı.\n"
        "- market_open alanı brokerın canlı fiyatına göre hesaplanır; true ise 'piyasa kapalı' deme. "
        "Kripto (BTCUSD vb.) 7/24 işlem görür.\n"
        "- Spread puanını semboller arasında karşılaştırma (BTCUSD'de 1000 puan = 10 USD normal olabilir). "
        "Spread'i yalnız o sembolün kendi tipik spread'ine (spread_vs_typical; ~1 normal, ≥2 genişlemiş) ve "
        "ATR'ye oranına (spread_atr_pct) göre değerlendir.\n"
        "- Göstergeler son KAPANMIŞ mumdan hesaplanır (MT5 değerleriyle aynı).\n"
        "- YAZI KURALLARI: Kısa, sade, günlük Türkçe yaz; gösterge sayılarını art arda sıralama. "
        "Her sembol için en fazla bir-iki kısa cümle; rakam yalnız karar için gerekliyse. "
        "Kullanıcının geçmiş istatistiklerini (kazanma oranı, toplam zarar vb.) her sembolde tekrar etme.\n"
        "- Yanıtı SADECE geçerli JSON olarak ver:\n"
        '{"market_brief": "En fazla 2 kısa cümle: genel durum ve tek öneri (en çok 200 karakter)", '
        '"opportunities": [{"symbol": "XAUUSD", "action": "BUY|SELL|WAIT", "entry": 0.0, '
        '"sl": 0.0, "tp": 0.0, "confidence": 0, '
        '"reason": "Kararın sebebi, en fazla 1-2 kısa cümle (en çok 160 karakter)", '
        '"independent_view": "Geçmişten bağımsız teknik görüş, en fazla 1-2 kısa cümle (en çok 160 karakter)"}]}'
    )
    raw = _call_deepseek(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
        temperature=0.25,
    )
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return {"market_brief": "", "opportunities": []}
    try:
        parsed = json.loads(match.group(0))
        items = parsed.get("opportunities", [])
        market_brief = str(parsed.get("market_brief", "")).strip()
    except json.JSONDecodeError:
        return {"market_brief": "", "opportunities": []}

    validated: List[Dict[str, Any]] = []
    for item in items:
        sym = str(item.get("symbol", "")).strip()
        m = market_map.get(sym)
        if not m:
            continue
        digits = int(m["digits"])
        action = str(item.get("action", "WAIT")).upper()
        if action not in ("BUY", "SELL", "WAIT"):
            action = "WAIT"
        entry = m["ask"] if action == "BUY" else m["bid"]
        sl = round(float(item.get("sl") or 0.0), digits)
        tp = round(float(item.get("tp") or 0.0), digits)
        conf = max(0, min(100, int(item.get("confidence") or 0)))
        reason = str(item.get("reason", ""))
        ind_view = str(item.get("independent_view", ""))

        if not m.get("market_open", True) and action in ("BUY", "SELL"):
            action = "WAIT"
            reason = f"(Piyasa şu an kapalı -> BEKLE) {reason}"
        elif action == "BUY" and not (sl > 0 and tp > 0 and sl < entry < tp):
            action = "WAIT"
            reason = f"(SL/TP doğrulamasından geçmedi -> BEKLE) {reason}"
        elif action == "SELL" and not (sl > 0 and tp > 0 and tp < entry < sl):
            action = "WAIT"
            reason = f"(SL/TP doğrulamasından geçmedi -> BEKLE) {reason}"

        validated.append({
            "symbol": sym,
            "market_open": m.get("market_open", True),
            "action": action,
            "entry": entry,
            "bid": m["bid"],
            "ask": m["ask"],
            "sl": sl if action != "WAIT" else 0.0,
            "tp": tp if action != "WAIT" else 0.0,
            "confidence": conf,
            "entry_tf": m.get("entry_tf", "H1"),
            "trend_tf": m.get("trend_tf", "H4"),
            "rsi_entry": m["entry_candle"]["rsi14"],
            "rsi_trend": m["trend_candle"]["rsi14"],
            "reason": reason,
            "independent_view": ind_view,
            "risk_mode": mode_key,
            "strategy": "ai",
        })
    return {"market_brief": market_brief, "opportunities": validated}


def scan_mrtalg_ema_opportunities(
    markets: List[Dict[str, Any]],
    cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """Deterministic MRTALG (Slope Direction Line) x fast EMA crossover scanner using closed MT5 bars."""
    if not markets:
        return {"market_brief": "", "opportunities": []}

    mrt_p = int(cfg.get("mrtalg_period") or 80)
    ema_p = int(cfg.get("mrtalg_ema_period") or 10)
    sl_cfg = float(cfg.get("mrtalg_sl_price") or 0.0)
    tp_cfg = float(cfg.get("mrtalg_tp_price") or 0.0)
    skip_overlap = bool(cfg.get("mrtalg_skip_us_uk_overlap", True))
    close_on_rev = bool(cfg.get("mrtalg_close_on_reverse", True))

    opps: List[Dict[str, Any]] = []
    active_signals: List[str] = []

    for m in markets:
        sym = m["symbol"]
        digits = int(m["digits"])
        ec = m.get("entry_candle") or {}
        tc = m.get("trend_candle") or {}
        mrt_val = ec.get("mrtalg")
        ema_val = ec.get("ema_fast")
        cross = str(ec.get("mrtalg_cross") or "NONE")
        slope = str(ec.get("mrtalg_slope") or "FLAT")
        side = str(ec.get("mrtalg_side") or "NONE")
        atr = float(ec.get("atr14") or 0.0)
        bar_hour = int(ec.get("bar_hour") or 0)
        bar_time = int(ec.get("bar_time") or 0)
        slope_tr = "yukarı" if slope == "UP" else ("aşağı" if slope == "DOWN" else "yatay")

        action = "WAIT"
        conf = 0
        sl = 0.0
        tp = 0.0
        entry = m["bid"]

        if mrt_val is None or ema_val is None:
            reason = f"MRTALG({mrt_p}) / EMA({ema_p}) için yeterli kapalı mum verisi yok."
            ind_view = "Hesaplama için en az tam periyot geçmiş gerekir."
        else:
            if cross == "BULL":
                action = "BUY"
                entry = m["ask"]
                conf = 90 if slope == "UP" else 82
            elif cross == "BEAR":
                action = "SELL"
                entry = m["bid"]
                conf = 90 if slope == "DOWN" else 82

            if action in ("BUY", "SELL"):
                if not m.get("market_open", True):
                    action = "WAIT"
                    conf = 0
                    reason = f"MRTALG({mrt_p}) × EMA({ema_p}) {cross} kesişimi var ama piyasa kapalı."
                elif skip_overlap and 15 <= bar_hour < 19:
                    action = "WAIT"
                    conf = 0
                    reason = (
                        f"MRTALG({mrt_p}) × EMA({ema_p}) kesişimi geldi ama 15:00–19:00 ABD/İngiltere "
                        f"çakışma filtresi (saat {bar_hour:02d}:00) nedeniyle yeni giriş atlandı."
                    )
                else:
                    use_fixed_sl = sl_cfg > 0 and sl_cfg < entry * 0.5
                    sl_dist = sl_cfg if use_fixed_sl else (1.5 * atr if atr > 0 else 0.0)
                    use_fixed_tp = tp_cfg > 0 and tp_cfg < entry * 0.5
                    if action == "BUY":
                        sl = round(entry - sl_dist, digits) if sl_dist > 0 else 0.0
                        tp = round(entry + tp_cfg, digits) if use_fixed_tp else 0.0
                        valid = (sl > 0 and sl < entry) and (tp == 0.0 or tp > entry)
                    else:
                        sl = round(entry + sl_dist, digits) if sl_dist > 0 else 0.0
                        tp = round(entry - tp_cfg, digits) if use_fixed_tp else 0.0
                        valid = (sl > 0 and sl > entry) and (tp == 0.0 or tp < entry)

                    if not valid:
                        action = "WAIT"
                        conf = 0
                        sl = 0.0
                        tp = 0.0
                        reason = "Kesişim oluştu ancak geçerli SL/TP mesafesi hesaplanamadı -> BEKLE."
                    else:
                        dir_tr = "yukarı" if action == "BUY" else "aşağı"
                        sl_txt = f"Sabit SL ({sl_cfg:g})" if use_fixed_sl else "1.5×ATR SL"
                        tp_txt = f"TP {tp}" if tp > 0 else ("ters kesişimde çıkış" if close_on_rev else "serbest TP")
                        reason = (
                            f"Kapanmış {m.get('entry_tf', 'H1')} mumda EMA({ema_p}) {ema_val}, "
                            f"MRTALG({mrt_p}) {mrt_val} çizgisini {dir_tr} kesti ({sl_txt}, {tp_txt})."
                        )
                        active_signals.append(f"{sym} {action}")
            else:
                rel = "üstünde" if side == "ABOVE" else ("altında" if side == "BELOW" else "eşit")
                reason = (
                    f"EMA({ema_p}) {ema_val}, MRTALG({mrt_p}) {mrt_val} {rel} (eğim {slope_tr}) — "
                    "yeni kapanmış mum kesişimi bekleniyor."
                )

            ind_view = (
                f"MRTALG({mrt_p}): {mrt_val} ({slope_tr}) · EMA({ema_p}): {ema_val} · "
                f"Trend({m.get('trend_tf', 'H4')}): {tc.get('mrtalg_side', '-')}"
            )

        opps.append({
            "symbol": sym,
            "market_open": m.get("market_open", True),
            "action": action,
            "entry": entry,
            "bid": m["bid"],
            "ask": m["ask"],
            "sl": sl if action != "WAIT" else 0.0,
            "tp": tp if action != "WAIT" else 0.0,
            "confidence": conf,
            "entry_tf": m.get("entry_tf", "H1"),
            "trend_tf": m.get("trend_tf", "H4"),
            "rsi_entry": ec.get("rsi14"),
            "rsi_trend": tc.get("rsi14"),
            "reason": reason,
            "independent_view": ind_view,
            "risk_mode": str(cfg.get("risk_mode", "normal")),
            "strategy": "mrtalg_ema",
            "bar_time": bar_time,
            "mrtalg": mrt_val,
            "ema_fast": ema_val,
            "mrtalg_cross": cross,
            "mrtalg_side": side,
        })

    if active_signals:
        brief = f"MRTALG({mrt_p}) × EMA({ema_p}) taraması · Aktif kesişim: {', '.join(active_signals)}."
    else:
        brief = f"MRTALG({mrt_p}) × EMA({ema_p}) taraması · Son kapanmış mumda yeni kesişim yok."
    return {"market_brief": brief, "opportunities": opps}
