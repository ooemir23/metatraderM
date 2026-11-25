"""MevO AI engine: history learning, chat coaching, and live opportunity scanner."""
import json
import os
import re
from typing import Any, Dict, List

import requests

DEEPSEEK_API_URL = os.environ.get("DEEPSEEK_API_URL", "https://api.deepseek.com/chat/completions")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")


def _get_api_key() -> str:
    for path in ("/config/mevo_key.json", "data/mevo_key.json"):
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    k = str(json.load(fh).get("api_key", "")).strip()
                    if k:
                        return k
            except Exception:
                pass
    return os.environ.get("DEEPSEEK_API_KEY", "").strip()


def _call_deepseek(messages: List[Dict[str, str]], temperature: float = 0.3) -> str:
    api_key = _get_api_key()
    if not api_key:
        raise RuntimeError("DEEPSEEK_API_KEY tanımlı değil.")
    resp = requests.post(
        DEEPSEEK_API_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": DEEPSEEK_MODEL,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": 1500,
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
        "Kısa vadeli M15 kırılımlarını, sert momentum dalgalarını ve yüksek getirili (2.5–4.0x ATR TP, 1.0–1.5x ATR SL) "
        "fırsatları aktif şekilde yakala. Net yön sinyali varsa WAIT yerine cesurca BUY/SELL öner."
    ),
    "riskli": (
        "AKTİF MOD: RİSKLİ — Agresif büyüme modu. M15 momentum ve H1 yön sinyallerini hızlı değerlendir, "
        "1.2x ATR SL ve 2.0–3.0x ATR TP hedefleriyle fırsatları öne çıkar."
    ),
    "normal": (
        "AKTİF MOD: NORMAL — Standart dengeli mod. M15 ve H1 trend/momentum uyumu ara, "
        "1.3–1.5x ATR SL ve 2.0–2.5x ATR TP (en az 1.4 R:R) ile dengeli işlemler öner; belirsiz piyasada WAIT ver."
    ),
    "garantici": (
        "AKTİF MOD: GARANTİCİ (ONUR) — Yüksek seçicilik modu. Yalnızca H1 ve M15 trendi tam uyumluysa, "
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
        "(EMA20, EMA50, RSI14, ATR14, High20/Low20, spread, volatilite) dayanan kendi piyasa araştırman ve fikrin.\n\n"
        f"{MODE_PROMPTS[mode_key]}\n\n"
        "Zorunlu kurallar:\n"
        "- BUY için mutlaka sl < ask < tp olmalı; SELL için mutlaka tp < bid < sl olmalı.\n"
        "- market_open alanı brokerın canlı fiyatına göre hesaplanır; true ise 'piyasa kapalı' deme. "
        "Kripto (BTCUSD vb.) 7/24 işlem görür.\n"
        "- Spread puanını semboller arasında karşılaştırma (BTCUSD'de 1000 puan = 10 USD normal olabilir). "
        "Spread'i yalnız o sembolün kendi tipik spread'ine (spread_vs_typical; ~1 normal, ≥2 genişlemiş) ve "
        "ATR'ye oranına (spread_atr_pct) göre değerlendir.\n"
        "- Göstergeler son KAPANMIŞ mumdan hesaplanır (MT5 değerleriyle aynı).\n"
        "- Yanıtı SADECE geçerli JSON olarak ver:\n"
        '{"market_brief": "Seçili semboller için 2-3 cümlelik genel bağımsız piyasa yorumu ve günün strateji fikri", '
        '"opportunities": [{"symbol": "XAUUSD", "action": "BUY|SELL|WAIT", "entry": 0.0, '
        '"sl": 0.0, "tp": 0.0, "confidence": 0, '
        '"reason": "Seçili moda ve geçmişe göre karar gerekçesi", '
        '"independent_view": "Kullanıcı geçmişinden bağımsız saf teknik piyasa görüşü ve fikir"}]}'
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
            "entry_tf": m.get("entry_tf", "M15"),
            "trend_tf": m.get("trend_tf", "H1"),
            "rsi_entry": m["entry_candle"]["rsi14"],
            "rsi_trend": m["trend_candle"]["rsi14"],
            "reason": reason,
            "independent_view": ind_view,
            "risk_mode": mode_key,
        })
    return {"market_brief": market_brief, "opportunities": validated}


def analyze_open_positions_ai(
    open_positions: List[Dict[str, Any]],
    markets: List[Dict[str, Any]],
    account: Dict[str, Any],
) -> Dict[str, Any]:
    """DeepSeek live coaching specifically for currently open MT5 positions."""
    if not open_positions:
        return {"overall_advice": "Şu an açık pozisyon bulunmuyor.", "position_advice": []}
    payload = {
        "hesap": {
            "balance": account.get("balance"),
            "equity": account.get("equity"),
            "currency": account.get("currency"),
        },
        "acik_pozisyonlar": open_positions,
        "canli_teknik_veriler": markets,
    }
    system_prompt = (
        "Sen MetaTrader 5 Canlı Açık Pozisyon Koçu MevO'sun. "
        "Kullanıcının ŞU AN AÇIK OLAN işlemlerini, anlık kâr/zararını, SL/TP durumunu ve sembollerin canlı "
        "EMA20, EMA50, RSI14, ATR14 verilerini değerlendirerek her pozisyon için net aksiyon tavsiyesi ver.\n"
        "Kurallar:\n"
        "- Aksiyonlar: 'TUT', 'BAŞABAŞA_ÇEK', 'SL_GÜNCELLE', 'KISMİ_KAPAT', 'KAPAT'.\n"
        "- BUY için önerilen SL güncel bid fiyatından küçük, SELL için güncel ask fiyatından büyük olmalı.\n"
        "- Aynı yönde birden fazla döviz/altın pozisyonu varsa korelasyon riskini overall_advice içinde belirt.\n"
        "- Yanıtı SADECE geçerli JSON olarak ver:\n"
        '{"overall_advice": "Portföy geneli 2-3 cümlelik net canlı risk ve yönetim değerlendirmesi", '
        '"position_advice": [{"ticket": 123, "symbol": "BTCUSD", "action": "TUT|BAŞABAŞA_ÇEK|SL_GÜNCELLE|KISMİ_KAPAT|KAPAT", '
        '"recommended_sl": 0.0, "recommended_tp": 0.0, "comment": "Net Türkçe gerekçe ve tavsiye"}]}'
    )
    raw = _call_deepseek(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
        temperature=0.2,
    )
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return {"overall_advice": raw, "position_advice": []}
    try:
        parsed = json.loads(match.group(0))
        return {
            "overall_advice": str(parsed.get("overall_advice", "")),
            "position_advice": list(parsed.get("position_advice", [])),
        }
    except json.JSONDecodeError:
        return {"overall_advice": raw, "position_advice": []}
