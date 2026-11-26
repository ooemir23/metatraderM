"""History matching: similar past trades on opportunity cards, and the optional history-based auto trade."""
import pytest

from app import autopilot as autopilot_mod
from app.autopilot import MevOAutopilot
from app.coach_db import CoachDB
from app.history_match import (MIN_SIMILAR, current_features, history_allows, similar_stats)


def trade(pnl, rsi=55.0, dist=0.2, trend=1, symbol="XAUUSD", direction="BUY"):
    return {"symbol": symbol, "direction": direction, "net_pnl": pnl, "feat": {"rsi": rsi, "dist20": dist, "trend": trend}}


NOW = {"rsi": 55.0, "dist20": 0.2, "trend": 1}


def test_similar_stats_matches_symbol_direction_and_setup():
    past = [trade(10)] * 4 + [trade(-5)] * 2                      # 6 similar, 4 profitable
    past += [trade(99, rsi=80), trade(99, dist=2.0), trade(99, trend=-1),   # outside the tolerances
             trade(99, symbol="EURUSD"), trade(99, direction="SELL")]        # other symbol / direction
    s = similar_stats(NOW, "XAUUSD", "BUY", past)
    assert (s["similar"], s["wins"], s["win_rate"], s["net_pnl"]) == (6, 4, 66.7, 30.0)
    assert s["strong"] is True


def test_not_enough_or_not_profitable_is_not_strong():
    assert similar_stats(NOW, "XAUUSD", "BUY", [trade(10)] * (MIN_SIMILAR - 1))["strong"] is False   # too few
    assert similar_stats(NOW, "XAUUSD", "BUY", [trade(10)] * 2 + [trade(-5)] * 4)["strong"] is False  # 33 %
    assert similar_stats(NOW, "XAUUSD", "BUY", [])["similar"] == 0


def test_current_features_use_closed_bar_values():
    f = current_features({"ema20": 100.0, "ema50": 98.0, "rsi14": 61.0, "atr14": 2.0, "close": 101.0})
    assert f == {"rsi": 61.0, "dist20": 0.5, "trend": 1}
    assert current_features({"ema20": 1, "ema50": 1, "rsi14": None, "atr14": 2, "close": 1}) is None


def test_history_allows_needs_the_setting_and_a_strong_match():
    opp = {"history": {"strong": True}}
    assert history_allows(opp, {"history_auto": True}) is True
    assert history_allows(opp, {"history_auto": False}) is False
    assert history_allows({"history": {"strong": False}}, {"history_auto": True}) is False
    assert history_allows({}, {"history_auto": True}) is False


# ---- autopilot: low confidence opens only through a strong history match, and only when the setting is on
def deals_for(pid, pnl, t0):
    base = {"order": pid, "magic": 202611, "position_id": pid, "volume": 0.1, "sl": 0.0, "tp": 0.0,
            "commission": 0.0, "swap": 0.0, "fee": 0.0, "symbol": "XAUUSD", "comment": "MevO Auto", "reason": 0}
    return [dict(base, ticket=pid * 10, time=t0, type=0, entry=0, price=2300.0, profit=0.0),
            dict(base, ticket=pid * 10 + 1, time=t0 + 3600, type=1, entry=1, price=2310.0, profit=pnl)]


class FakeConnector:
    def __init__(self):
        self.orders = []
        self.asked = None

    def fetch_snapshot(self, days=90, **kw):
        deals = []
        for i in range(6):
            deals += deals_for(i + 1, 50.0, 1_700_000_000 + i * 86400)
        return {"ok": True, "account": {"login": 1, "server": "S"}, "broker_now_ts": 1_700_000_000 + 10 * 86400,
                "deals": deals, "orders": [], "open_positions": []}

    def fetch_market_data(self, symbols, entry_tf="H1", trend_tf="H4"):
        candle = {"ema20": 100.0, "ema50": 98.0, "rsi14": 55.0, "atr14": 2.0, "close": 100.4}
        return {"ok": True, "clock": {}, "markets": [{"symbol": "XAUUSD", "market_open": True, "entry_candle": candle}]}

    def fetch_trade_features(self, trades, entry_tf="H1"):
        self.asked = list(trades)
        return {"ok": True, "features": {str(pid): {"rsi": 55.0, "dist20": 0.2, "trend": 1} for pid, _, _ in trades}}

    def place_order(self, **kw):
        self.orders.append(kw)
        return {"ok": True, "volume": kw["volume"], "price": 2300.0, "sl": kw["sl"], "tp": kw["tp"]}


@pytest.fixture
def run_autopilot(monkeypatch, tmp_path):
    def run(history_auto, confidence=40):
        db = CoachDB(str(tmp_path / f"c{history_auto}{confidence}.db"))
        db.save_autopilot_settings({"enabled": True, "history_auto": history_auto, "min_confidence": 75,
                                    "symbols": "XAUUSD", "watchlist_symbols": ["XAUUSD"]})
        opp = {"symbol": "XAUUSD", "action": "BUY", "confidence": confidence, "market_open": True, "sl": 2290.0, "tp": 2320.0}
        monkeypatch.setattr(autopilot_mod, "scan_opportunities", lambda *a, **k: {"opportunities": [dict(opp)], "market_brief": ""})
        conn = FakeConnector()
        res = MevOAutopilot(conn, db).run_once(execute_trades=True)
        return conn, res
    return run


def test_card_gets_history_and_setting_on_opens_below_min_confidence(run_autopilot):
    conn, res = run_autopilot(history_auto=True)
    h = res["opportunities"][0]["history"]
    assert (h["similar"], h["wins"], h["strong"]) == (6, 6, True)
    assert len(conn.orders) == 1 and "geçmişe benzer" in res["actions_taken"][0]


def test_setting_off_keeps_the_confidence_rule(run_autopilot):
    conn, res = run_autopilot(history_auto=False)
    assert res["opportunities"][0]["history"]["strong"] is True        # still shown on the card
    assert conn.orders == []                                           # but 40 % < 75 % opens nothing


def test_scan_due_follows_enabled_or_auto_scan():
    due = MevOAutopilot._scan_due
    assert due({"enabled": False, "auto_scan": True}, False, 900, 900) is True      # opportunities refresh with the autopilot off
    assert due({"enabled": False, "auto_scan": True}, False, 100, 900) is False     # not yet due
    assert due({"enabled": False, "auto_scan": False}, False, 9999, 900) is False   # switched off
    assert due({"enabled": True, "auto_scan": False}, False, 900, 900) is True      # a running autopilot always scans
    assert due({"enabled": True}, True, 0, 900) is True                             # forced scan
    assert due({"enabled": False, "auto_scan": False}, True, 0, 900) is False


def test_log_says_why_an_opportunity_was_not_opened(run_autopilot, tmp_path):
    conn, res = run_autopilot(history_auto=False)            # 40 % < 75 %, setting off
    db = CoachDB(str(tmp_path / "cFalse40.db"))
    assert any("güven %40 < %75" in l["message"] for l in db.list_logs(25))


def test_chart_period_query_is_parsed_safely(monkeypatch, tmp_path):
    monkeypatch.setenv("COACH_DB_PATH", str(tmp_path / "coach.db"))
    from app.main import _parse_periods
    assert _parse_periods("hma:200,ema20:9,rsi:abc,bogus:5,atr:-3,ema50:9999") == {"hma": 200, "ema20": 9, "ema50": 400}
    assert _parse_periods("") == {}
