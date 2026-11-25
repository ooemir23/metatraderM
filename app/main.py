"""FastAPI web application for MevO — MT5 Trading Assistant, Live Position Coach & Autopilot."""
import hashlib
import hmac
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import Body, Cookie, Depends, FastAPI, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

from app.ai_coach import analyze_open_positions_ai, chat_with_coach, run_learning_analysis
from app.analyzer import analyze_snapshot, trade_source
from app.autopilot import MevOAutopilot, compute_today_pnl, now_tr_str
from app.coach_db import RISK_MODES, VALID_TIMEFRAMES, CoachDB
from app.mt5_connector import MEVO_MAGIC, MT5Connector
from app.position_coach import evaluate_open_positions

connector = MT5Connector()
db = CoachDB()
autopilot = MevOAutopilot(connector, db)
last_ai_pos_coach: Dict[str, Any] = {"overall_advice": "", "by_ticket": {}, "updated_at": ""}


@asynccontextmanager
async def lifespan(_: FastAPI):
    autopilot.start()
    yield
    autopilot.stop()


app = FastAPI(title="MevO", version="3.0.0", lifespan=lifespan)
security = HTTPBasic(auto_error=False)

STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_COOKIE = "mt5_coach_session"


def _session_secret() -> bytes:
    raw = os.environ.get("DASHBOARD_PASSWORD", "") + "|" + os.environ.get("DEEPSEEK_API_KEY", "")
    return hashlib.sha256(raw.encode()).digest()


def _make_token(username: str) -> str:
    sig = hmac.new(_session_secret(), username.encode(), hashlib.sha256).hexdigest()
    return f"{username}:{sig}"


def _verify_token(token: Optional[str]) -> Optional[str]:
    if not token or ":" not in token:
        return None
    username, sig = token.split(":", 1)
    expected = hmac.new(_session_secret(), username.encode(), hashlib.sha256).hexdigest()
    if secrets.compare_digest(sig, expected):
        return username
    return None


def _check_credentials(username: str, password: str) -> bool:
    expected_user = os.environ.get("DASHBOARD_USER", "admin")
    expected_pass = os.environ.get("DASHBOARD_PASSWORD", "")
    if not expected_pass:
        return True
    return secrets.compare_digest(username.encode(), expected_user.encode()) and secrets.compare_digest(
        password.encode(), expected_pass.encode()
    )


def verify_auth(
    credentials: Optional[HTTPBasicCredentials] = Depends(security),
    session_token: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE),
) -> str:
    user = _verify_token(session_token)
    if user:
        return user
    if credentials and _check_credentials(credentials.username, credentials.password):
        return credentials.username
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Oturum açmanız gerekiyor",
        headers={"WWW-Authenticate": 'Basic realm="MevO"'},
    )


LOGIN_HTML = """<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="color-scheme" content="dark light" />
  <title>Giriş · MevO</title>
  <style>
    :root { --bg:#0a0e17; --surface:#131a2a; --input:#0d1320; --border:#222d47; --text:#eaf0ff; --muted:#7f8cab;
      --accent:#4f8bff; --accent-strong:#3a73e8; --red:#f2555a; --red-soft:rgba(242,85,90,.14); --glow:rgba(79,139,255,.18); }
    @media (prefers-color-scheme: light) {
      :root { --bg:#f3f5fa; --surface:#ffffff; --input:#f7f9fd; --border:#e1e6f1; --text:#121a2f; --muted:#66738f;
        --accent:#2f6df0; --accent-strong:#1f56cc; --red:#d93a40; --red-soft:rgba(217,58,64,.1); --glow:rgba(47,109,240,.12); }
    }
    * { box-sizing: border-box; }
    body { margin:0; min-height:100vh; display:grid; place-items:center; padding:20px;
      background: radial-gradient(900px 500px at 50% -10%, var(--glow), transparent 70%), var(--bg);
      color:var(--text); font-family:Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; -webkit-font-smoothing:antialiased; }
    .box { width:100%; max-width:392px; background:var(--surface); border:1px solid var(--border); border-radius:18px;
      padding:30px 28px 26px; box-shadow:0 24px 60px rgba(0,0,0,.28); }
    .brand { display:flex; align-items:center; gap:12px; margin-bottom:22px; }
    .mark { width:42px; height:42px; border-radius:12px; display:grid; place-items:center; color:#fff; font-weight:800; font-size:1.2rem;
      background:linear-gradient(135deg,#4f8bff,#8b6bff); box-shadow:0 8px 22px rgba(79,139,255,.38); }
    .name { font-weight:800; font-size:1.25rem; letter-spacing:-.02em; line-height:1.1; }
    .tag { font-size:.78rem; color:var(--muted); }
    h1 { margin:0 0 4px; font-size:1.2rem; letter-spacing:-.01em; }
    p { margin:0 0 20px; color:var(--muted); font-size:.88rem; }
    label { display:block; font-size:.78rem; font-weight:600; color:var(--muted); margin-bottom:6px; }
    .pw { position:relative; margin-bottom:16px; }
    input { width:100%; background:var(--input); color:var(--text); border:1px solid var(--border); border-radius:10px;
      padding:12px 14px; font-size:1rem; font-family:inherit; transition:border-color .15s, box-shadow .15s; }
    input#u { margin-bottom:16px; }
    input:focus { outline:none; border-color:var(--accent); box-shadow:0 0 0 3px var(--glow); }
    .pw input { padding-right:68px; }
    .show { position:absolute; right:6px; top:50%; transform:translateY(-50%); width:auto; background:none; border:none; color:var(--muted);
      font-size:.78rem; font-weight:700; padding:8px 10px; cursor:pointer; border-radius:8px; }
    .show:hover { color:var(--text); }
    button.go { width:100%; background:var(--accent); color:#fff; border:none; border-radius:10px; min-height:46px; padding:12px;
      font-size:.98rem; font-weight:700; font-family:inherit; cursor:pointer; transition:background .15s, transform .05s; }
    button.go:hover { background:var(--accent-strong); }
    button.go:active { transform:translateY(1px); }
    .err { background:var(--red-soft); border:1px solid var(--red); color:var(--red); padding:10px 12px; border-radius:10px; font-size:.85rem; font-weight:600; margin-bottom:16px; }
    .foot { margin-top:18px; text-align:center; font-size:.74rem; color:var(--muted); }
    :focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
  </style>
</head>
<body>
  <form class="box" method="post" action="/login">
    <div class="brand"><div class="mark" aria-hidden="true">M</div><div><div class="name">MevO</div><div class="tag">MT5 İşlem Asistanı</div></div></div>
    <h1>Tekrar hoş geldiniz</h1>
    <p>Panele erişmek için giriş yapın.</p>
    {ERR}
    <label for="u">Kullanıcı adı</label>
    <input id="u" name="username" type="text" autocomplete="username" required autofocus />
    <label for="p">Şifre</label>
    <div class="pw">
      <input id="p" name="password" type="password" autocomplete="current-password" required />
      <button class="show" type="button" onclick="var i=document.getElementById('p');var s=i.type==='password';i.type=s?'text':'password';this.textContent=s?'Gizle':'Göster';">Göster</button>
    </div>
    <button class="go" type="submit">Giriş yap</button>
    <div class="foot">Bağlantınız yalnızca yetkili kullanıcılar içindir.</div>
  </form>
</body>
</html>"""


def _account_key(account: Dict[str, Any]) -> str:
    return f"{account.get('login', 0)}@{account.get('server', 'unknown')}"


def _watchlist_and_active(cfg: Dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    raw_active = [s.strip() for s in str(cfg.get("symbols", "")).split(",") if s.strip()]
    watchlist: list[str] = []
    for s in (cfg.get("watchlist_symbols") or raw_active):
        v = str(s).strip()
        if v and v not in watchlist:
            watchlist.append(v)
    for s in raw_active:
        if s not in watchlist:
            watchlist.append(s)
    disabled = [str(s).strip() for s in (cfg.get("disabled_symbols") or []) if str(s).strip() in watchlist]
    active = [s for s in watchlist if s not in disabled]
    return watchlist, disabled, active


def _prepare_filtered_analysis(days: int) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], list[str]]:
    snap = connector.fetch_snapshot(days=days)
    if not snap.get("ok"):
        raise HTTPException(status_code=503, detail=snap.get("error", "MT5 bağlantısı kurulamadı"))
    cfg = db.get_autopilot_settings()
    _, _, selected = _watchlist_and_active(cfg)
    sel_set = set(selected)
    filtered_snap = {
        **snap,
        "deals": [d for d in snap.get("deals", []) if not sel_set or d.get("symbol") in sel_set],
        "orders": [o for o in snap.get("orders", []) if not sel_set or o.get("symbol") in sel_set],
    }
    analysis = analyze_snapshot(filtered_snap, window_days=days)
    return snap, cfg, analysis, selected


class ChatRequest(BaseModel):
    message: str
    days: int = 90


class AnalyzeRequest(BaseModel):
    days: int = 90
    replace_old: bool = False


class OrderRequest(BaseModel):
    symbol: str
    direction: str
    volume: float
    sl: float = 0.0
    tp: float = 0.0
    comment: str = "MevO Panel"


class ModifyPositionRequest(BaseModel):
    sl: float = 0.0
    tp: float = 0.0


class ClosePositionRequest(BaseModel):
    volume: float = 0.0


class SelectedSymbolsRequest(BaseModel):
    symbols: list[str]
    disabled: list[str] = []


class AutopilotConfigRequest(BaseModel):
    enabled: bool
    risk_mode: str = "normal"
    entry_tf: str = "M15"
    trend_tf: str = "H1"
    lot_size: float
    max_lot: float
    max_open_positions: int
    daily_loss_limit: float
    min_confidence: int
    interval_minutes: int


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {"status": "ok"}


@app.get("/login", response_class=HTMLResponse)
def login_page() -> HTMLResponse:
    return HTMLResponse(LOGIN_HTML.replace("{ERR}", ""))


_LOGIN_FAILS: Dict[str, Dict[str, float]] = {}
_LOGIN_MAX_FAILS = 5
_LOGIN_LOCK_SECONDS = 300


def _login_client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.post("/login")
def do_login(request: Request, username: str = Form(...), password: str = Form(...)) -> Response:
    now = time.time()
    client = _login_client(request)
    rec = _LOGIN_FAILS.get(client)
    if rec and rec.get("until", 0) > now:
        wait = int(rec["until"] - now) + 1
        return HTMLResponse(
            LOGIN_HTML.replace("{ERR}", f'<div class="err">Çok fazla hatalı deneme. {wait} sn sonra tekrar deneyin.</div>'),
            status_code=429,
        )
    if not _check_credentials(username, password):
        rec = _LOGIN_FAILS.setdefault(client, {"count": 0, "until": 0})
        rec["count"] += 1
        if rec["count"] >= _LOGIN_MAX_FAILS:
            rec["count"] = 0
            rec["until"] = now + _LOGIN_LOCK_SECONDS
        if len(_LOGIN_FAILS) > 1000:
            for k in [k for k, v in _LOGIN_FAILS.items() if v.get("until", 0) < now and not v.get("count")]:
                _LOGIN_FAILS.pop(k, None)
        return HTMLResponse(
            LOGIN_HTML.replace("{ERR}", '<div class="err">Kullanıcı adı veya şifre hatalı.</div>'),
            status_code=401,
        )
    _LOGIN_FAILS.pop(client, None)
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(
        key=SESSION_COOKIE,
        value=_make_token(username),
        httponly=True,
        samesite="lax",
        max_age=30 * 24 * 3600,
    )
    return resp


@app.get("/logout")
def logout() -> Response:
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.get("/")
def index(
    request: Request,
    credentials: Optional[HTTPBasicCredentials] = Depends(security),
    session_token: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE),
) -> Response:
    if _verify_token(session_token) or (credentials and _check_credentials(credentials.username, credentials.password)):
        # no-cache: the browser must revalidate, so a new deploy shows the new UI without Ctrl+F5.
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})
    return RedirectResponse(url="/login", status_code=303)


@app.get("/api/symbols")
def search_symbols(q: str = Query("", max_length=40), _: str = Depends(verify_auth)) -> Dict[str, Any]:
    res = connector.list_symbols(query=q, limit=60)
    if not res.get("ok"):
        raise HTTPException(status_code=503, detail=res.get("error", "Sembol listesi alınamadı"))
    return res


@app.post("/api/symbols/selected")
def set_selected_symbols(req: SelectedSymbolsRequest, _: str = Depends(verify_auth)) -> Dict[str, Any]:
    watchlist: list[str] = []
    for s in req.symbols:
        v = str(s).strip()
        if v and v not in watchlist:
            watchlist.append(v)
    if not watchlist:
        raise HTTPException(status_code=400, detail="En az 1 sembol listede olmalı")
    disabled = [str(s).strip() for s in req.disabled if str(s).strip() in watchlist]
    active = [s for s in watchlist if s not in disabled]
    if not active:
        raise HTTPException(status_code=400, detail="En az 1 sembol aktif kalmalı")
    cfg = db.save_autopilot_settings({
        "watchlist_symbols": watchlist,
        "disabled_symbols": disabled,
        "symbols": ",".join(active),
    })
    sel_set = set(active)
    autopilot.last_opportunities = [o for o in autopilot.last_opportunities if o.get("symbol") in sel_set]
    if not autopilot.last_opportunities:
        autopilot.last_market_brief = ""
    db.add_log("INFO", f"Aktif semboller güncellendi -> {cfg['symbols']}")
    if cfg.get("enabled"):
        autopilot.request_immediate_scan()
    return {"watchlist_symbols": watchlist, "disabled_symbols": disabled, "selected_symbols": active, "autopilot": cfg}


@app.get("/api/dashboard")
def dashboard(days: int = Query(90, ge=7, le=365), _: str = Depends(verify_auth)) -> Dict[str, Any]:
    snap = connector.fetch_snapshot(days=days)
    if not snap.get("ok"):
        raise HTTPException(status_code=503, detail=snap.get("error", "MT5 bağlantısı kurulamadı"))
    cfg = db.get_autopilot_settings()
    watchlist, disabled, selected = _watchlist_and_active(cfg)
    sel_set = set(selected)

    # IMPORTANT: NEVER hide real open positions — always show ALL live open positions with source & watchlist tag!
    all_open_tagged = []
    for p in snap.get("open_positions", []):
        src = trade_source(int(p.get("magic", 0)), str(p.get("comment", "")))
        all_open_tagged.append({
            **p,
            "source": src,
            "in_watchlist": (not sel_set) or (p.get("symbol") in sel_set),
        })

    # Compute real-time deterministic Open Position Coaching using live candles for open symbols
    mkt_map: Dict[str, Dict[str, Any]] = {}
    if all_open_tagged:
        open_syms = sorted({p["symbol"] for p in all_open_tagged})
        mkt_res = connector.fetch_market_data(
            open_syms,
            entry_tf=str(cfg.get("entry_tf", "M15")),
            trend_tf=str(cfg.get("trend_tf", "H1")),
        )
        if mkt_res.get("ok"):
            mkt_map = {m["symbol"]: m for m in mkt_res.get("markets", [])}

    pos_coaching = evaluate_open_positions(
        all_open_tagged,
        mkt_map,
        broker_now_ts=int(snap.get("broker_now_ts") or 0),
    )
    # Merge cached AI commentary per open ticket if available
    ai_by_ticket = last_ai_pos_coach.get("by_ticket", {})
    for item in pos_coaching["items"]:
        ai_note = ai_by_ticket.get(int(item["ticket"]))
        if ai_note:
            item["ai_advice"] = ai_note

    # Closed trade analytics filtered to active selected symbols, PLUS full closed list for optional inspection
    filtered_snap = {
        **snap,
        "deals": [d for d in snap.get("deals", []) if not sel_set or d.get("symbol") in sel_set],
        "orders": [o for o in snap.get("orders", []) if not sel_set or o.get("symbol") in sel_set],
    }
    analysis = analyze_snapshot(filtered_snap, window_days=days)
    full_analysis = analyze_snapshot(snap, window_days=days)

    account = snap["account"]
    acc_key = _account_key(account)
    filtered_opps = [o for o in autopilot.last_opportunities if not sel_set or o.get("symbol") in sel_set]

    return {
        "account": account,
        "watchlist_symbols": watchlist,
        "disabled_symbols": disabled,
        "selected_symbols": selected,
        "timeframes": VALID_TIMEFRAMES,
        "today_pnl": compute_today_pnl(snap),
        "open_positions": all_open_tagged,
        "position_coaching": {
            **pos_coaching,
            "ai_overall": last_ai_pos_coach.get("overall_advice", ""),
            "ai_updated_at": last_ai_pos_coach.get("updated_at", ""),
        },
        "analysis": analysis,
        "all_closed_trades": full_analysis["recent_trades"][:100],
        "all_closed_total": full_analysis["summary"]["total_trades"],
        "lessons": db.list_lessons(acc_key),
        "messages": db.list_messages(acc_key),
        "autopilot": cfg,
        "risk_modes": list(RISK_MODES.values()),
        "market_brief": autopilot.last_market_brief,
        "opportunities": filtered_opps,
        "last_scan_at": autopilot.last_scan_at,
        "logs": db.list_logs(25),
    }


@app.post("/api/positions/coach")
def coach_open_positions(_: str = Depends(verify_auth)) -> Dict[str, Any]:
    snap = connector.fetch_snapshot(days=14)
    if not snap.get("ok"):
        raise HTTPException(status_code=503, detail=snap.get("error", "MT5 bağlantısı kurulamadı"))
    open_pos = snap.get("open_positions", [])
    if not open_pos:
        return {"overall_advice": "Şu an açık pozisyonunuz bulunmuyor.", "position_advice": [], "updated_at": now_tr_str()}
    cfg = db.get_autopilot_settings()
    open_syms = sorted({p["symbol"] for p in open_pos})
    mkt = connector.fetch_market_data(
        open_syms,
        entry_tf=str(cfg.get("entry_tf", "M15")),
        trend_tf=str(cfg.get("trend_tf", "H1")),
    )
    try:
        res = analyze_open_positions_ai(open_pos, mkt.get("markets", []), snap["account"])
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI pozisyon analizi hatası: {exc}")

    ts = now_tr_str()
    last_ai_pos_coach["overall_advice"] = res.get("overall_advice", "")
    last_ai_pos_coach["by_ticket"] = {
        int(x["ticket"]): x for x in res.get("position_advice", []) if str(x.get("ticket", "")).isdigit() or isinstance(x.get("ticket"), int)
    }
    last_ai_pos_coach["updated_at"] = ts
    return {**res, "updated_at": ts}


@app.post("/api/analyze")
def analyze_and_learn(req: AnalyzeRequest, _: str = Depends(verify_auth)) -> Dict[str, Any]:
    snap, _, analysis, _ = _prepare_filtered_analysis(req.days)
    account = snap["account"]
    acc_key = _account_key(account)
    if req.replace_old:
        db.clear_lessons(acc_key)
    existing = db.list_lessons(acc_key)
    try:
        result = run_learning_analysis(account, analysis, existing)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI analiz hatası: {exc}")
    if result.get("lessons"):
        db.add_lessons(acc_key, result["lessons"])
    return {
        "summary": result.get("summary", ""),
        "lessons": db.list_lessons(acc_key),
    }


@app.post("/api/chat")
def chat(req: ChatRequest, _: str = Depends(verify_auth)) -> Dict[str, Any]:
    text = req.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Mesaj boş olamaz")
    snap, _, analysis, _ = _prepare_filtered_analysis(req.days)
    account = snap["account"]
    acc_key = _account_key(account)
    lessons = db.list_lessons(acc_key)
    history = db.list_messages(acc_key)
    try:
        reply = chat_with_coach(text, account, analysis, lessons, history)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AI yanıt hatası: {exc}")
    db.add_message(acc_key, "user", text)
    db.add_message(acc_key, "assistant", reply)
    return {"reply": reply, "messages": db.list_messages(acc_key)}


@app.post("/api/opportunities/scan")
def scan_now(_: str = Depends(verify_auth)) -> Dict[str, Any]:
    res = autopilot.run_once(execute_trades=False)
    if not res.get("ok"):
        raise HTTPException(status_code=502, detail=res.get("error", "Tarama başarısız"))
    return res


@app.post("/api/trade/order")
def submit_order(req: OrderRequest, _: str = Depends(verify_auth)) -> Dict[str, Any]:
    cfg = db.get_autopilot_settings()
    max_lot = float(cfg.get("max_lot", 0.20))
    if req.volume <= 0 or req.volume > max_lot:
        raise HTTPException(
            status_code=400,
            detail=f"Lot sınırı aşıldı (0 < lot <= {max_lot}). Otopilot ayarlarından Maks. Lot değerini güncelleyebilirsiniz.",
        )
    direction = req.direction.strip().upper()
    if direction not in ("BUY", "SELL"):
        raise HTTPException(status_code=400, detail="Yön BUY veya SELL olmalı")
    res = connector.place_order(
        symbol=req.symbol.strip(),
        direction=direction,
        volume=req.volume,
        sl=req.sl,
        tp=req.tp,
        comment=req.comment or "MevO Panel",
        magic=MEVO_MAGIC,
    )
    if not res.get("ok"):
        db.add_log("ERROR", f"EMİR REDDEDİLDİ ({req.symbol} {direction}): {res.get('error')}")
        raise HTTPException(status_code=400, detail=res.get("error", "Emir gönderilemedi"))
    db.add_log(
        "TRADE",
        f"PANEL EMİR: {res['symbol']} {res['direction']} {res['volume']} lot @ {res['price']} (SL:{res['sl']} TP:{res['tp']})",
    )
    return res


@app.post("/api/trade/modify/{ticket}")
def modify_trade(ticket: int, req: ModifyPositionRequest, _: str = Depends(verify_auth)) -> Dict[str, Any]:
    res = connector.modify_position(ticket=ticket, sl=req.sl, tp=req.tp)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "SL/TP güncellenemedi"))
    db.add_log("TRADE", f"SL/TP GÜNCELLENDİ: #{ticket} {res['symbol']} -> SL:{res['sl']} TP:{res['tp']}")
    return res


@app.post("/api/trade/close/{ticket}")
def close_trade(
    ticket: int,
    req: Optional[ClosePositionRequest] = Body(default=None),
    _: str = Depends(verify_auth),
) -> Dict[str, Any]:
    vol = float(req.volume) if req and req.volume else 0.0
    res = connector.close_position(ticket, volume=vol)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Pozisyon kapatılamadı"))
    if res.get("remaining_volume", 0) > 0:
        db.add_log("TRADE", f"KISMİ KAPATILDI: #{ticket} ({res['closed_volume']} lot kapatıldı, kalan: {res['remaining_volume']}, P/L: {res.get('profit', 0):.2f})")
    else:
        db.add_log("TRADE", f"POZİSYON KAPATILDI: #{ticket} ({res['closed_volume']} lot, P/L: {res.get('profit', 0):.2f})")
    last_ai_pos_coach.get("by_ticket", {}).pop(int(ticket), None)
    return res


@app.post("/api/autopilot/mode/{mode_key}")
def apply_risk_mode(mode_key: str, _: str = Depends(verify_auth)) -> Dict[str, Any]:
    preset = RISK_MODES.get(mode_key)
    if not preset:
        raise HTTPException(status_code=400, detail="Geçersiz risk modu")
    updates = {
        "risk_mode": preset["key"],
        "lot_size": preset["lot_size"],
        "max_lot": preset["max_lot"],
        "max_open_positions": preset["max_open_positions"],
        "daily_loss_limit": preset["daily_loss_limit"],
        "min_confidence": preset["min_confidence"],
        "interval_minutes": preset["interval_minutes"],
        "entry_tf": preset["entry_tf"],
        "trend_tf": preset["trend_tf"],
    }
    cfg = db.save_autopilot_settings(updates)
    db.add_log(
        "INFO",
        f"Risk modu değiştirildi -> {preset['label']} (Mum:{cfg['entry_tf']}/{cfg['trend_tf']}, Lot:{cfg['lot_size']}, Güven:%{cfg['min_confidence']})",
    )
    if cfg.get("enabled"):
        autopilot.request_immediate_scan()
    return {"autopilot": cfg, "logs": db.list_logs(25)}


@app.post("/api/autopilot")
def update_autopilot(req: AutopilotConfigRequest, _: str = Depends(verify_auth)) -> Dict[str, Any]:
    if req.lot_size <= 0 or req.max_lot <= 0 or req.lot_size > req.max_lot:
        raise HTTPException(status_code=400, detail="Lot boyutu, Maks. Lot sınırından büyük olamaz")
    data = req.model_dump()
    if data.get("risk_mode") not in RISK_MODES:
        data["risk_mode"] = "normal"
    if data.get("entry_tf") not in VALID_TIMEFRAMES:
        data["entry_tf"] = "M15"
    if data.get("trend_tf") not in VALID_TIMEFRAMES:
        data["trend_tf"] = "H1"
    cfg = db.save_autopilot_settings(data)
    mode_lbl = RISK_MODES[cfg["risk_mode"]]["label"]
    state_txt = "AÇILDI" if cfg["enabled"] else "DURDURULDU"
    db.add_log(
        "INFO",
        f"Otopilot {state_txt} · Mod:{mode_lbl} · Mum:{cfg['entry_tf']}/{cfg['trend_tf']} · Semboller:{cfg['symbols']} · Lot:{cfg['lot_size']}",
    )
    if cfg.get("enabled"):
        autopilot.request_immediate_scan()
    return {"autopilot": cfg, "logs": db.list_logs(25)}


@app.delete("/api/lessons/{lesson_id}")
def delete_lesson(lesson_id: int, _: str = Depends(verify_auth)) -> Dict[str, str]:
    db.delete_lesson(lesson_id)
    return {"status": "deleted"}


@app.delete("/api/chat")
def clear_chat(_: str = Depends(verify_auth)) -> Dict[str, str]:
    snap = connector.fetch_snapshot(days=7)
    if snap.get("ok"):
        db.clear_messages(_account_key(snap["account"]))
    return {"status": "cleared"}
