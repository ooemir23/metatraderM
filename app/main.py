"""FastAPI web application for MevO — MT5 Trading Assistant, Live Position Coach & Autopilot."""
import hashlib
import hmac
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import Body, Cookie, Depends, FastAPI, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

from app.ai_coach import chat_with_coach, run_learning_analysis
from app.analyzer import analyze_snapshot, trade_source
from app.autopilot import MevOAutopilot, compute_today_pnl, now_tr_str
from app.coach_db import RISK_MODES, VALID_TIMEFRAMES, CoachDB
from app.mt5_connector import MEVO_MAGIC, MT5Connector
from app.position_coach import evaluate_open_positions

connector = MT5Connector()
db = CoachDB()
autopilot = MevOAutopilot(connector, db)


@asynccontextmanager
async def lifespan(_: FastAPI):
    _bootstrap_users()
    _restore_mt5_account()
    autopilot.start()
    yield
    autopilot.stop()


app = FastAPI(title="MevO", version="3.0.0", lifespan=lifespan)
security = HTTPBasic(auto_error=False)

STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_COOKIE = "mt5_coach_session"


ROLES = {"admin": "Yönetici", "user": "Kullanıcı"}
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD = 8


def _bootstrap_users() -> None:
    """First start: the DASHBOARD_USER / DASHBOARD_PASSWORD account becomes the first admin.
    DASHBOARD_RESET_PASSWORD=1 resets that account's password back to the env value (recovery)."""
    env_user = os.environ.get("DASHBOARD_USER", "admin").strip() or "admin"
    env_pass = os.environ.get("DASHBOARD_PASSWORD", "").strip()   # copy-paste spaces / newlines are not part of it
    if not env_pass:
        return
    reset = os.environ.get("DASHBOARD_RESET_PASSWORD", "").strip().lower() in ("1", "true", "yes", "evet")
    user = db.get_user(env_user)
    if user is None and (reset or db.count_users() == 0):
        # First start, or recovery for a user name that is not in the database yet.
        db.create_user(env_user, env_pass, "admin")
        if reset:
            db.add_log("WARN", f"Yönetici ortam değişkeninden oluşturuldu: {env_user}")
    elif user is not None and reset:
        db.set_password(env_user, env_pass)
        db.set_role(env_user, "admin")   # recovery must give back admin rights too
        db.add_log("WARN", f"Kullanıcı şifresi ortam değişkeninden sıfırlandı: {env_user}")


def _restore_mt5_account() -> None:
    """Keep using the MT5 account chosen in the panel after a restart."""
    active = db.get_kv("mt5_active_account")
    if active:
        saved = db.get_mt5_account(int(active["login"]), str(active["server"]))
        if saved:
            connector.use_account(saved["login"], saved["password"], saved["server"])


def _auth_open() -> bool:
    """No users and no DASHBOARD_PASSWORD: local development without login (as before)."""
    return db.count_users() == 0 and not os.environ.get("DASHBOARD_PASSWORD", "")


def _token_sig(user: Dict[str, Any]) -> str:
    # The password-change time is signed too: changing the password logs out every old session.
    msg = f"{user['username']}|{user['pw_changed_at']!r}".encode()
    return hmac.new(db.session_secret(), msg, hashlib.sha256).hexdigest()


def _make_token(username: str) -> str:
    user = db.get_user(username)
    return f"{username}:{_token_sig(user)}"


def _verify_token(token: Optional[str]) -> Optional[str]:
    if not token or ":" not in token:
        return None
    username, sig = token.rsplit(":", 1)
    user = db.get_user(username)
    if user and secrets.compare_digest(sig, _token_sig(user)):
        return username
    return None


def _check_credentials(username: str, password: str) -> bool:
    if _auth_open():
        return True
    return db.check_password(username, password) is not None


def verify_auth(
    credentials: Optional[HTTPBasicCredentials] = Depends(security),
    session_token: Optional[str] = Cookie(default=None, alias=SESSION_COOKIE),
) -> str:
    user = _verify_token(session_token)
    if user:
        return user
    if credentials and _check_credentials(credentials.username, credentials.password):
        return credentials.username
    if _auth_open():
        return "admin"
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Oturum açmanız gerekiyor",
        headers={"WWW-Authenticate": 'Basic realm="MevO"'},
    )


def _role(username: str) -> str:
    user = db.get_user(username)
    return user["role"] if user else ("admin" if _auth_open() else "user")


def require_admin(username: str = Depends(verify_auth)) -> str:
    if _role(username) != "admin":
        raise HTTPException(status_code=403, detail="Bu işlem için yönetici yetkisi gerekiyor")
    return username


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


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


class UserCreateRequest(BaseModel):
    username: str
    password: str
    role: str = "user"


class PasswordResetRequest(BaseModel):
    password: str


class MT5SwitchRequest(BaseModel):
    login: int
    server: str
    password: str = ""      # empty = use the saved password of this account
    save: bool = True
    label: str = ""


class AutopilotConfigRequest(BaseModel):
    enabled: bool
    risk_mode: str = "normal"
    strategy_mode: str = "ai"
    mrtalg_period: int = 80
    mrtalg_ema_period: int = 10
    mrtalg_sl_price: float = 20.0
    mrtalg_tp_price: float = 0.0
    mrtalg_close_on_reverse: bool = True
    mrtalg_skip_us_uk_overlap: bool = True
    entry_tf: str = "H1"
    trend_tf: str = "H4"
    lot_size: float
    max_lot: float
    max_open_positions: int
    daily_loss_limit: float
    min_confidence: int
    interval_minutes: int
    history_auto: bool = False
    auto_scan: bool = True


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
    username = username.strip()   # "admin " typed or autofilled with a trailing space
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
    if db.get_user(username) is None:   # open development mode: no account, no cookie
        return resp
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
    if _verify_token(session_token) or _auth_open() or (credentials and _check_credentials(credentials.username, credentials.password)):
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


UI_VERSION = "4"   # must match UI_VERSION in static/index.html


@app.get("/api/live")
def live(_: str = Depends(verify_auth)) -> Any:
    """Light real-time numbers (account + open positions, no history) for fast panel updates."""
    res = connector.fetch_live()
    if not res.get("ok"):
        raise HTTPException(status_code=503, detail=res.get("error", "MT5 bağlantısı kurulamadı"))
    return res


CHART_TFS = ["M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1", "MN1"]
CHART_PERIOD_KEYS = ("hma", "mrtalg", "ema20", "ema50", "ema200", "rsi", "atr")
HMA_METHODS = ("LWMA", "SMA", "EMA", "SMMA")
HMA_PRICES = ("TYPICAL", "CLOSE", "OPEN", "HIGH", "LOW", "MEDIAN", "WEIGHTED")


def _parse_periods(raw: str) -> Dict[str, int]:
    """"hma:13,mrtalg:80,ema20:20" -> {"hma": 13, "mrtalg": 80, "ema20": 20}; unknown keys and non-numbers are dropped, periods kept in 2..400."""
    out: Dict[str, int] = {}
    for part in raw.split(","):
        k, _, v = part.partition(":")
        if k.strip() in CHART_PERIOD_KEYS and v.strip().isdigit():
            out[k.strip()] = max(2, min(int(v), 400))
    return out


@app.get("/api/chart")
def chart(symbol: str = Query(..., min_length=1, max_length=40), tf: str = Query("H1"),
          bars: int = Query(500, ge=50, le=3000), periods: str = Query("", max_length=160),
          hma_method: str = Query("LWMA"), hma_price: str = Query("TYPICAL"),
          hma_shift: int = Query(0, ge=-100, le=100),
          mrtalg_method: str = Query("LWMA"), mrtalg_price: str = Query("CLOSE"),
          _: str = Depends(verify_auth)) -> Any:
    if tf.upper() not in CHART_TFS:
        raise HTTPException(status_code=400, detail="Geçersiz zaman dilimi")
    method = hma_method.strip().upper()
    if method not in HMA_METHODS:
        raise HTTPException(status_code=400, detail="Geçersiz HMA yöntemi")
    price = hma_price.strip().upper()
    if price not in HMA_PRICES:
        raise HTTPException(status_code=400, detail="Geçersiz HMA fiyat türü")
    m_method = mrtalg_method.strip().upper()
    if m_method not in HMA_METHODS:
        raise HTTPException(status_code=400, detail="Geçersiz MRTALG yöntemi")
    m_price = mrtalg_price.strip().upper()
    if m_price not in HMA_PRICES:
        raise HTTPException(status_code=400, detail="Geçersiz MRTALG fiyat türü")
    hma_cfg = {"method": method, "price": price, "shift": hma_shift}
    mrtalg_cfg = {"method": m_method, "price": m_price}
    res = connector.fetch_chart(symbol, tf.upper(), bars, _parse_periods(periods), hma_cfg, mrtalg_cfg)
    if not res.get("ok"):
        raise HTTPException(status_code=503, detail=res.get("error", "Grafik verisi alınamadı"))
    return res


@app.get("/api/chart/tail")
def chart_tail(symbol: str = Query(..., min_length=1, max_length=40), tf: str = Query("H1"),
               _: str = Depends(verify_auth)) -> Any:
    if tf.upper() not in CHART_TFS:
        raise HTTPException(status_code=400, detail="Geçersiz zaman dilimi")
    res = connector.fetch_chart_tail(symbol, tf.upper())
    if not res.get("ok"):
        raise HTTPException(status_code=503, detail=res.get("error", "Grafik verisi alınamadı"))
    return res


_hours_cache: Dict[str, Any] = {}   # "server:symbol" -> (time, sessions); trading hours change rarely


@app.get("/api/market-hours")
def market_hours(symbols: str = Query("", max_length=400), sessions: int = Query(0), _: str = Depends(verify_auth)) -> Any:
    """Per symbol: open/closed now, description, group/exchange and (sessions=1) weekly trading hours, all from MT5."""
    syms = [s.strip() for s in symbols.split(",") if s.strip()][:30]
    now = time.time()
    key = lambda s: f"{connector.server}:{s}"
    need = [s for s in syms if sessions and now - _hours_cache.get(key(s), (0, None))[0] > 3600]
    res = connector.fetch_market_hours(syms, need)
    if not res.get("ok"):
        raise HTTPException(status_code=503, detail=res.get("error", "MT5 bağlantısı kurulamadı"))
    for item in res["symbols"]:
        if "sessions" in item:
            _hours_cache[key(item["symbol"])] = (now, item["sessions"])
        elif sessions and key(item["symbol"]) in _hours_cache:
            item["sessions"] = _hours_cache[key(item["symbol"])][1]
    return res


@app.get("/api/dashboard")
def dashboard(request: Request, days: int = Query(90, ge=7, le=365), _: str = Depends(verify_auth)) -> Any:
    # STALE_PAGE: an old copy of the page kept in a browser cache polls this endpoint without the version header.
    # Tell it to reload and make the browser drop its cached copy, so the reload gets the current page.
    if request.headers.get("x-mevo-ui") != UI_VERSION:
        return JSONResponse(
            {"detail": "Panel güncellendi. Yeni sürüm için sayfayı yenileyin (Ctrl+F5)."},
            status_code=409, headers={"Clear-Site-Data": '"cache"', "Cache-Control": "no-store"},
        )
    snap = connector.fetch_snapshot(days=days, max_history_age=60)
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
            entry_tf=str(cfg.get("entry_tf", "H1")),
            trend_tf=str(cfg.get("trend_tf", "H4")),
        )
        if mkt_res.get("ok"):
            mkt_map = {m["symbol"]: m for m in mkt_res.get("markets", [])}

    pos_coaching = evaluate_open_positions(
        all_open_tagged,
        mkt_map,
        broker_now_ts=int(snap.get("broker_now_ts") or 0),
    )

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
        "position_coaching": pos_coaching,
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
def scan_now(
    entry_tf: Optional[str] = Query(None),
    trend_tf: Optional[str] = Query(None),
    strategy: Optional[str] = Query(None),
    _: str = Depends(verify_auth),
) -> Dict[str, Any]:
    """Manual scan; entry_tf / trend_tf / strategy override the autopilot settings for this scan only."""
    for tf in (entry_tf, trend_tf):
        if tf is not None and tf.upper() not in VALID_TIMEFRAMES:
            raise HTTPException(status_code=400, detail=f"Geçersiz mum: {tf}")
    strat = None
    if strategy is not None:
        if strategy not in ("ai", "mrtalg_ema"):
            raise HTTPException(status_code=400, detail=f"Geçersiz strateji: {strategy}")
        strat = strategy
    try:
        if strat is not None:
            res = autopilot.run_once(execute_trades=False, entry_tf=entry_tf, trend_tf=trend_tf, strategy_mode=strat)
        else:
            res = autopilot.run_once(execute_trades=False, entry_tf=entry_tf, trend_tf=trend_tf)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Tarama hatası: {exc}")
    if not res.get("ok"):
        raise HTTPException(status_code=502, detail=res.get("error", "Tarama başarısız"))
    return res


@app.post("/api/trade/order")
def submit_order(req: OrderRequest, user: str = Depends(verify_auth)) -> Dict[str, Any]:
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
        f"PANEL EMİR: {res['symbol']} {res['direction']} {res['volume']} lot @ {res['price']} (SL:{res['sl']} TP:{res['tp']}) · {user}",
    )
    return res


@app.post("/api/trade/modify/{ticket}")
def modify_trade(ticket: int, req: ModifyPositionRequest, user: str = Depends(verify_auth)) -> Dict[str, Any]:
    res = connector.modify_position(ticket=ticket, sl=req.sl, tp=req.tp)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "SL/TP güncellenemedi"))
    db.add_log("TRADE", f"SL/TP GÜNCELLENDİ: #{ticket} {res['symbol']} -> SL:{res['sl']} TP:{res['tp']} · {user}")
    return res


@app.post("/api/trade/close/{ticket}")
def close_trade(
    ticket: int,
    req: Optional[ClosePositionRequest] = Body(default=None),
    user: str = Depends(verify_auth),
) -> Dict[str, Any]:
    vol = float(req.volume) if req and req.volume else 0.0
    res = connector.close_position(ticket, volume=vol)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Pozisyon kapatılamadı"))
    if res.get("remaining_volume", 0) > 0:
        db.add_log("TRADE", f"KISMİ KAPATILDI: #{ticket} ({res['closed_volume']} lot kapatıldı, kalan: {res['remaining_volume']}, P/L: {res.get('profit', 0):.2f}) · {user}")
    else:
        db.add_log("TRADE", f"POZİSYON KAPATILDI: #{ticket} ({res['closed_volume']} lot, P/L: {res.get('profit', 0):.2f}) · {user}")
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
    if data.get("strategy_mode") not in ("ai", "mrtalg_ema"):
        data["strategy_mode"] = "ai"
    data["mrtalg_period"] = max(10, min(int(data.get("mrtalg_period") or 80), 200))
    data["mrtalg_ema_period"] = max(2, min(int(data.get("mrtalg_ema_period") or 10), 100))
    data["mrtalg_sl_price"] = max(0.0, min(float(data.get("mrtalg_sl_price") or 0.0), 5000.0))
    data["mrtalg_tp_price"] = max(0.0, min(float(data.get("mrtalg_tp_price") or 0.0), 5000.0))
    data["mrtalg_close_on_reverse"] = bool(data.get("mrtalg_close_on_reverse", True))
    data["mrtalg_skip_us_uk_overlap"] = bool(data.get("mrtalg_skip_us_uk_overlap", True))
    if data.get("entry_tf") not in VALID_TIMEFRAMES:
        data["entry_tf"] = "H1"
    if data.get("trend_tf") not in VALID_TIMEFRAMES:
        data["trend_tf"] = "H4"
    cfg = db.save_autopilot_settings(data)
    mode_lbl = RISK_MODES[cfg["risk_mode"]]["label"]
    strat_lbl = f"MRTALG({cfg['mrtalg_period']})×EMA({cfg['mrtalg_ema_period']})" if cfg["strategy_mode"] == "mrtalg_ema" else f"AI ({mode_lbl})"
    state_txt = "AÇILDI" if cfg["enabled"] else "DURDURULDU"
    db.add_log(
        "INFO",
        f"Otopilot {state_txt} · Strateji:{strat_lbl} · Mum:{cfg['entry_tf']}/{cfg['trend_tf']} · Semboller:{cfg['symbols']} · Lot:{cfg['lot_size']}",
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


# ---------------------------------------------------------------- users

def _check_new_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise HTTPException(status_code=400, detail=f"Şifre en az {MIN_PASSWORD} karakter olmalı")


@app.get("/api/me")
def me(username: str = Depends(verify_auth)) -> Dict[str, Any]:
    role = _role(username)
    return {"username": username, "role": role, "role_label": ROLES.get(role, role)}


@app.post("/api/me/password")
def change_my_password(req: PasswordChangeRequest, response: Response, username: str = Depends(verify_auth)) -> Dict[str, Any]:
    if db.check_password(username, req.current_password) is None:
        raise HTTPException(status_code=400, detail="Mevcut şifre hatalı")
    _check_new_password(req.new_password)
    db.set_password(username, req.new_password)
    db.add_log("INFO", f"Şifre değiştirildi: {username}")
    # Old sessions (other browsers) are now invalid; keep this one signed in with a fresh cookie.
    response.set_cookie(key=SESSION_COOKIE, value=_make_token(username), httponly=True, samesite="lax", max_age=30 * 24 * 3600)
    return {"status": "ok"}


@app.get("/api/users")
def list_users(_: str = Depends(require_admin)) -> Dict[str, Any]:
    return {"users": [{**u, "role_label": ROLES.get(u["role"], u["role"])} for u in db.list_users()]}


@app.post("/api/users")
def create_user(req: UserCreateRequest, admin: str = Depends(require_admin)) -> Dict[str, Any]:
    name = req.username.strip()
    if not USERNAME_RE.match(name):
        raise HTTPException(status_code=400, detail="Kullanıcı adı 3-32 karakter olmalı (harf, rakam, _ . -)")
    if req.role not in ROLES:
        raise HTTPException(status_code=400, detail="Geçersiz rol")
    if db.get_user(name):
        raise HTTPException(status_code=400, detail="Bu kullanıcı adı zaten var")
    _check_new_password(req.password)
    db.create_user(name, req.password, req.role)
    db.add_log("INFO", f"Kullanıcı oluşturuldu: {name} ({ROLES[req.role]}) · {admin}")
    return list_users(admin)


@app.post("/api/users/{name}/password")
def reset_user_password(name: str, req: PasswordResetRequest, admin: str = Depends(require_admin)) -> Dict[str, Any]:
    if not db.get_user(name):
        raise HTTPException(status_code=404, detail="Kullanıcı bulunamadı")
    _check_new_password(req.password)
    db.set_password(name, req.password)
    db.add_log("INFO", f"Kullanıcı şifresi sıfırlandı: {name} · {admin}")
    return {"status": "ok"}


@app.delete("/api/users/{name}")
def delete_user(name: str, admin: str = Depends(require_admin)) -> Dict[str, Any]:
    user = db.get_user(name)
    if not user:
        raise HTTPException(status_code=404, detail="Kullanıcı bulunamadı")
    if name == admin:
        raise HTTPException(status_code=400, detail="Kendi hesabınızı silemezsiniz")
    if user["role"] == "admin" and sum(1 for u in db.list_users() if u["role"] == "admin") <= 1:
        raise HTTPException(status_code=400, detail="Son yönetici silinemez")
    db.delete_user(name)
    db.add_log("INFO", f"Kullanıcı silindi: {name} · {admin}")
    return list_users(admin)


# ---------------------------------------------------------------- MT5 accounts

@app.get("/api/mt5/accounts")
def mt5_accounts(_: str = Depends(require_admin)) -> Dict[str, Any]:
    return {"accounts": db.list_mt5_accounts(), "active": db.get_kv("mt5_active_account"),
            "current": {"login": connector.login_id, "server": connector.server}}


@app.post("/api/mt5/accounts/switch")
def mt5_switch_account(req: MT5SwitchRequest, admin: str = Depends(require_admin)) -> Dict[str, Any]:
    server = req.server.strip()
    if req.login <= 0 or not server:
        raise HTTPException(status_code=400, detail="Hesap numarası ve sunucu gerekli")
    password = req.password
    if not password:
        saved = db.get_mt5_account(req.login, server)
        if not saved:
            raise HTTPException(status_code=400, detail="Bu hesap için kayıtlı şifre yok; şifreyi girin")
        password = saved["password"]
    # No scan or autopilot order may run while the terminal changes account.
    with autopilot._scan_lock:
        prev = (connector.login_id, connector.password, connector.server)
        res = connector.switch_account(req.login, password, server)
        if not res.get("ok"):
            if prev[0] and prev[1] and prev[2]:
                connector.switch_account(*prev)   # try to return the terminal to the previous account
            db.add_log("ERROR", f"MT5 hesap değişimi başarısız: {req.login}@{server} · {admin}")
            raise HTTPException(status_code=400, detail=res.get("error", "MT5 girişi başarısız"))
        connector.use_account(req.login, password, server)
        if req.save:
            db.save_mt5_account(req.login, server, password, req.label.strip()[:40])
            db.set_kv("mt5_active_account", {"login": req.login, "server": server})
        else:
            db.set_kv("mt5_active_account", None)
        # A new account must not inherit a running autopilot or the old account's scan results.
        was_on = bool(db.get_autopilot_settings().get("enabled"))
        if was_on:
            db.save_autopilot_settings({"enabled": False})
        autopilot.last_opportunities, autopilot.last_market_brief = [], ""
    acc = res["account"]
    kind = {0: "Demo", 1: "Yarışma", 2: "Gerçek"}.get(acc.get("trade_mode"), "")
    db.add_log("WARN" if was_on else "INFO",
               f"MT5 hesabı değişti -> {acc['login']} · {acc['server']} ({kind}) · {admin}"
               + (" · Otopilot kapatıldı" if was_on else ""))
    return {"account": acc, "autopilot_disabled": was_on, **mt5_accounts(admin)}


@app.delete("/api/mt5/accounts/{login}")
def mt5_delete_account(login: int, server: str = Query(..., min_length=1), admin: str = Depends(require_admin)) -> Dict[str, Any]:
    db.delete_mt5_account(login, server)
    active = db.get_kv("mt5_active_account")
    if active and int(active["login"]) == login and active["server"] == server:
        db.set_kv("mt5_active_account", None)
    db.add_log("INFO", f"Kayıtlı MT5 hesabı silindi: {login}@{server} · {admin}")
    return mt5_accounts(admin)
