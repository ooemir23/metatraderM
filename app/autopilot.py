"""Background Autopilot engine for MevO with strict risk guardrails and TR/Broker clock alignment."""
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from app.ai_coach import scan_opportunities
from app.analyzer import analyze_snapshot
from app.coach_db import CoachDB
from app.mt5_connector import MEVO_MAGIC, MT5Connector

TR_TZ = timezone(timedelta(hours=3))


def now_tr_str(with_sec: bool = False) -> str:
    fmt = "%Y-%m-%d %H:%M:%S TR" if with_sec else "%Y-%m-%d %H:%M TR"
    return datetime.now(TR_TZ).strftime(fmt)


def compute_today_pnl(snapshot: Dict[str, Any]) -> float:
    """Sum realized profit/loss for deals closed today in Broker/TR clock plus floating PnL."""
    broker_now = int(snapshot.get("broker_now_ts") or int(datetime.now(TR_TZ).timestamp()))
    today = datetime.fromtimestamp(broker_now, timezone.utc).strftime("%Y-%m-%d")
    realized = 0.0
    for d in snapshot.get("deals", []):
        if int(d.get("type", -1)) in (0, 1) and int(d.get("entry", 0)) in (1, 2, 3):
            day = datetime.fromtimestamp(int(d["time"]), timezone.utc).strftime("%Y-%m-%d")
            if day == today:
                realized += float(d["profit"]) + float(d["commission"]) + float(d["swap"]) + float(d.get("fee", 0.0))
    floating = sum(float(p.get("net_profit", float(p["profit"]) + float(p["swap"]))) for p in snapshot.get("open_positions", []))
    return round(realized + floating, 2)


class MevOAutopilot:
    """Periodic background scanner that executes high-confidence MevO setups when enabled."""

    def __init__(self, connector: MT5Connector, db: CoachDB) -> None:
        self.connector = connector
        self.db = db
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_opportunities: List[Dict[str, Any]] = []
        self.last_market_brief: str = ""
        self.last_scan_at: str = ""
        self._scan_lock = threading.Lock()
        self._closed_key: Any = None

    def _note_closed_markets(self, mkt: Dict[str, Any]) -> None:
        """Log why a symbol counted as closed (quote age, trade mode, broker clock), once per change."""
        closed = [m for m in mkt.get("markets", []) if not m.get("market_open", True)]
        clock = mkt.get("clock") or {}
        offset = clock.get("utc_offset_hours")
        clock_txt = f"sunucu saati UTC{offset:+g} ({clock.get('source', '?')})" if offset is not None else "sunucu saati ?"
        parts = [f"{m['symbol']} (son fiyat {m.get('tick_age_seconds', '?')} sn önce, işlem modu {m.get('trade_mode', '?')})"
                 for m in closed]
        note = ", ".join(parts) + " · " + clock_txt if parts else ""
        key = (tuple(m["symbol"] for m in closed), clock.get("source"), offset)
        if key != self._closed_key:
            self._closed_key = key
            if note:
                self.db.add_log("INFO", f"Piyasa kapalı sayıldı: {note}")

    def request_immediate_scan(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="mevo-autopilot", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _loop(self) -> None:
        last_run = 0.0
        while not self._stop.is_set():
            cfg = self.db.get_autopilot_settings()
            interval_sec = max(60, int(cfg.get("interval_minutes", 15)) * 60)
            forced = self._wake.is_set()
            if forced:
                self._wake.clear()
            if cfg.get("enabled") and (forced or (time.time() - last_run >= interval_sec)):
                last_run = time.time()
                try:
                    res = self.run_once(execute_trades=True)
                    if res.get("ok") and not res.get("actions_taken"):
                        syms = ", ".join(o["symbol"] for o in res.get("opportunities", [])) or cfg.get("symbols", "")
                        self.db.add_log("INFO", f"Otopilot taradı ({syms}) · Mod:{cfg.get('risk_mode','normal')} · Yeni işlem açılmadı.")
                except Exception as exc:
                    self.db.add_log("ERROR", f"Otopilot tarama hatası: {exc}")
            self._wake.wait(timeout=5)

    def run_once(self, execute_trades: bool = False, entry_tf: str | None = None, trend_tf: str | None = None) -> Dict[str, Any]:
        with self._scan_lock:
            cfg = self.db.get_autopilot_settings()
            symbols = [s.strip() for s in str(cfg.get("symbols", "")).split(",") if s.strip()]
            if not symbols:
                symbols = ["XAUUSD", "EURUSD", "GBPUSD"]

            snap = self.connector.fetch_snapshot(days=90)
            if not snap.get("ok"):
                return {"ok": False, "error": snap.get("error", "MT5 bağlantı hatası"), "opportunities": []}

            entry_tf = str(entry_tf or cfg.get("entry_tf", "H1")).upper()
            trend_tf = str(trend_tf or cfg.get("trend_tf", "H4")).upper()
            mkt = self.connector.fetch_market_data(symbols, entry_tf=entry_tf, trend_tf=trend_tf)
            if not mkt.get("ok"):
                return {"ok": False, "error": mkt.get("error", "Piyasa verisi alınamadı"), "opportunities": []}
            self._note_closed_markets(mkt)

            sel_set = set(symbols)
            filtered_snap = {
                **snap,
                "deals": [d for d in snap.get("deals", []) if d.get("symbol") in sel_set],
                "orders": [o for o in snap.get("orders", []) if o.get("symbol") in sel_set],
            }
            analysis = analyze_snapshot(filtered_snap, window_days=90)
            acc = snap["account"]
            acc_key = f"{acc['login']}@{acc['server']}"
            lessons = self.db.list_lessons(acc_key)

            risk_mode = str(cfg.get("risk_mode", "normal"))
            scan_res = scan_opportunities(mkt.get("markets", []), analysis, lessons, risk_mode=risk_mode)
            opps = scan_res.get("opportunities", [])
            self.last_opportunities = opps
            self.last_market_brief = scan_res.get("market_brief", "")
            self.last_scan_at = now_tr_str()

            actions_taken: List[str] = []
            if execute_trades and cfg.get("enabled"):
                today_pnl = compute_today_pnl(snap)  # Full account daily PnL for risk safety!
                daily_limit = float(cfg.get("daily_loss_limit", 500.0))
                if daily_limit > 0 and today_pnl <= -abs(daily_limit):
                    msg = f"Günlük zarar limiti aşıldı ({today_pnl:.2f} <= -{daily_limit:.2f}). Otopilot durduruldu."
                    self.db.save_autopilot_settings({"enabled": False})
                    self.db.add_log("WARN", msg)
                    actions_taken.append(msg)
                else:
                    open_pos = snap.get("open_positions", [])
                    mevo_open = [p for p in open_pos if int(p.get("magic", 0)) == MEVO_MAGIC]
                    open_symbols = {p["symbol"] for p in mevo_open}
                    max_pos = int(cfg.get("max_open_positions", 3))
                    min_conf = int(cfg.get("min_confidence", 75))
                    lot = min(float(cfg.get("lot_size", 0.05)), float(cfg.get("max_lot", 0.20)))

                    for opp in opps:
                        if not opp.get("market_open", True):
                            continue
                        if opp["action"] not in ("BUY", "SELL"):
                            continue
                        if opp["confidence"] < min_conf:
                            continue
                        if opp["symbol"] in open_symbols:
                            continue
                        if len(mevo_open) >= max_pos:
                            self.db.add_log("INFO", f"Maksimum açık pozisyon sınırına ({max_pos}) ulaşıldı.")
                            break
                        res = self.connector.place_order(
                            symbol=opp["symbol"],
                            direction=opp["action"],
                            volume=lot,
                            sl=opp["sl"],
                            tp=opp["tp"],
                            comment="MevO Auto",
                            magic=MEVO_MAGIC,
                        )
                        if res.get("ok"):
                            msg = (
                                f"OTOPİLOT AÇTI: {opp['symbol']} {opp['action']} {res['volume']} lot "
                                f"@ {res['price']} (SL:{res['sl']} TP:{res['tp']}, güven:%{opp['confidence']})"
                            )
                            self.db.add_log("TRADE", msg)
                            actions_taken.append(msg)
                            open_symbols.add(opp["symbol"])
                            mevo_open.append({"symbol": opp["symbol"]})
                        else:
                            msg = f"OTOPİLOT HATA ({opp['symbol']} {opp['action']}): {res.get('error')}"
                            self.db.add_log("ERROR", msg)
                            actions_taken.append(msg)

            return {
                "ok": True,
                "scanned_at": self.last_scan_at,
                "risk_mode": risk_mode,
                "entry_tf": entry_tf,
                "trend_tf": trend_tf,
                "market_brief": self.last_market_brief,
                "opportunities": opps,
                "actions_taken": actions_taken,
            }
