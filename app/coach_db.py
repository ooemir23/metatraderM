"""Lightweight SQLite persistence for MevO memory, autopilot settings, and logs."""
import json
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

TR_TZ = timezone(timedelta(hours=3))


def _default_db_path() -> str:
    env_path = os.environ.get("COACH_DB_PATH", "").strip()
    if env_path:
        return env_path
    if os.path.isdir("/config"):
        return "/config/coach.db"
    return str(Path(__file__).resolve().parent.parent / "data" / "coach.db")


RISK_MODES: Dict[str, Dict[str, Any]] = {
    "cilgin": {
        "key": "cilgin",
        "label": "Çılgın (Murat)",
        "desc": "En agresif mod: yüksek risk, yüksek getiri hedefi, hızlı momentum & kırılım girişleri (M5/M15).",
        "lot_size": 0.15,
        "max_lot": 0.50,
        "max_open_positions": 5,
        "daily_loss_limit": 1200.0,
        "min_confidence": 55,
        "interval_minutes": 5,
        "entry_tf": "M5",
        "trend_tf": "M15",
    },
    "riskli": {
        "key": "riskli",
        "label": "Riskli",
        "desc": "Agresif mod: güçlü momentum fırsatlarına hızlı giriş, geniş hedef (M5/H1).",
        "lot_size": 0.10,
        "max_lot": 0.30,
        "max_open_positions": 4,
        "daily_loss_limit": 800.0,
        "min_confidence": 65,
        "interval_minutes": 10,
        "entry_tf": "M5",
        "trend_tf": "H1",
    },
    "normal": {
        "key": "normal",
        "label": "Normal",
        "desc": "Standart dengeli ayar: M15/H1 trend uyumu ve dengeli R:R.",
        "lot_size": 0.05,
        "max_lot": 0.20,
        "max_open_positions": 3,
        "daily_loss_limit": 500.0,
        "min_confidence": 75,
        "interval_minutes": 15,
        "entry_tf": "M15",
        "trend_tf": "H1",
    },
    "garantici": {
        "key": "garantici",
        "label": "Garantici (Onur)",
        "desc": "Seçici mod: yalnızca net trend, güçlü onay ve yüksek risk/ödül oranı (M15/H4).",
        "lot_size": 0.03,
        "max_lot": 0.10,
        "max_open_positions": 2,
        "daily_loss_limit": 300.0,
        "min_confidence": 82,
        "interval_minutes": 20,
        "entry_tf": "M15",
        "trend_tf": "H4",
    },
    "guvenli": {
        "key": "guvenli",
        "label": "Güvenli",
        "desc": "En korumacı mod: küçük lot, sıkı zarar sınırı, sadece çok yüksek güvenli kurulumlar (H1/H4).",
        "lot_size": 0.02,
        "max_lot": 0.05,
        "max_open_positions": 1,
        "daily_loss_limit": 150.0,
        "min_confidence": 88,
        "interval_minutes": 30,
        "entry_tf": "H1",
        "trend_tf": "H4",
    },
}

VALID_TIMEFRAMES = ["M1", "M5", "M15", "M30", "H1", "H4", "D1"]

DEFAULT_AUTOPILOT: Dict[str, Any] = {
    "enabled": False,
    "risk_mode": "normal",
    "symbols": "XAUUSD,EURUSD,GBPUSD,USDJPY",
    "watchlist_symbols": ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY"],
    "disabled_symbols": [],
    "entry_tf": "M15",
    "trend_tf": "H1",
    "lot_size": 0.05,
    "max_lot": 0.20,
    "max_open_positions": 3,
    "daily_loss_limit": 500.0,
    "min_confidence": 75,
    "interval_minutes": 15,
}


class CoachDB:
    """Thread-safe SQLite store for MevO memory, settings, and bot logs."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or _default_db_path()
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lessons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_key TEXT NOT NULL,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_key TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS kv_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def add_lessons(self, account_key: str, items: List[Dict[str, str]]) -> None:
        now = datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M TR")
        with self._lock, closing(self._connect()) as conn:
            for item in items:
                conn.execute(
                    "INSERT INTO lessons (account_key, category, title, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                    (
                        account_key,
                        item.get("category", "kural"),
                        item.get("title", "Not"),
                        item.get("detail", ""),
                        now,
                    ),
                )
            conn.commit()

    def list_lessons(self, account_key: str, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, category, title, detail, created_at FROM lessons WHERE account_key = ? ORDER BY id DESC LIMIT ?",
                (account_key, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_lesson(self, lesson_id: int) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute("DELETE FROM lessons WHERE id = ?", (lesson_id,))
            conn.commit()

    def clear_lessons(self, account_key: str) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute("DELETE FROM lessons WHERE account_key = ?", (account_key,))
            conn.commit()

    def add_message(self, account_key: str, role: str, content: str) -> None:
        now = datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M TR")
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO chat_messages (account_key, role, content, created_at) VALUES (?, ?, ?, ?)",
                (account_key, role, content, now),
            )
            conn.commit()

    def list_messages(self, account_key: str, limit: int = 24) -> List[Dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, role, content, created_at FROM chat_messages WHERE account_key = ? ORDER BY id DESC LIMIT ?",
                (account_key, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def clear_messages(self, account_key: str) -> None:
        with self._lock, closing(self._connect()) as conn:
            conn.execute("DELETE FROM chat_messages WHERE account_key = ?", (account_key,))
            conn.commit()

    def get_autopilot_settings(self) -> Dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT value FROM kv_settings WHERE key = 'autopilot'").fetchone()
            cfg = dict(DEFAULT_AUTOPILOT)
            if row:
                try:
                    cfg.update(json.loads(row["value"]))
                except Exception:
                    pass
            return cfg

    def save_autopilot_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self.get_autopilot_settings()
        cfg.update(updates)
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO kv_settings (key, value) VALUES ('autopilot', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(cfg, ensure_ascii=False),),
            )
            conn.commit()
        return cfg

    def add_log(self, level: str, message: str) -> None:
        now = datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M:%S TR")
        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO bot_logs (level, message, created_at) VALUES (?, ?, ?)",
                (level, message, now),
            )
            conn.execute(
                "DELETE FROM bot_logs WHERE id NOT IN (SELECT id FROM bot_logs ORDER BY id DESC LIMIT 100)"
            )
            conn.commit()

    def list_logs(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, level, message, created_at FROM bot_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
