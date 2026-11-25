"""mt5_connector REMOTE_SCRIPT: MT5-identical indicators, closed bars, broker clock and spread context."""
import json
import math
import random
import time
import types

import pytest

from app import mt5_connector


# Independent MT5 reference implementations (iMA MODE_EMA, iRSI, iATR) as full series, written
# differently from the connector (bar-by-bar arrays) so the test is not the code checking itself.
def ref_ema(closes, period):
    k, out = 2.0 / (period + 1.0), [float(closes[0])]
    for c in closes[1:]:
        out.append(c * k + out[-1] * (1.0 - k))
    return out[-1]


def ref_rsi(closes, period):
    diffs = [b - a for a, b in zip(closes, closes[1:])]
    ag = sum(max(d, 0.0) for d in diffs[:period]) / period
    al = sum(max(-d, 0.0) for d in diffs[:period]) / period
    for d in diffs[period:]:
        ag, al = (ag * (period - 1) + max(d, 0.0)) / period, (al * (period - 1) + max(-d, 0.0)) / period
    return 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)


def ref_atr(rates, period):
    tr = [max(r['high'], p['close']) - min(r['low'], p['close']) for p, r in zip(rates, rates[1:])]
    return sum(tr[-period:]) / period


def remote(fake_mt5):
    src = mt5_connector.REMOTE_SCRIPT.replace('import MetaTrader5 as mt5', '')
    ns = {}
    exec(compile(src, 'REMOTE_SCRIPT', 'exec'), ns)
    ns['mt5'] = fake_mt5
    return ns


def bars(n, seed=1, start=1_700_000_000, step=900, spread=20):
    rnd = random.Random(seed)
    price, out = 100.0, []
    for i in range(n):
        o = price
        c = o + rnd.uniform(-1, 1)
        out.append({'time': start + i * step, 'open': o, 'high': max(o, c) + rnd.random(),
                    'low': min(o, c) - rnd.random(), 'close': c, 'spread': spread})
        price = c
    return out


def test_indicators_match_mt5_formulas():
    ns = remote(types.SimpleNamespace())
    rates = bars(300)
    closes = [r['close'] for r in rates]
    for period in (20, 50):
        assert math.isclose(ns['_ema'](closes, period), ref_ema(closes, period), rel_tol=1e-12)
    assert math.isclose(ns['_rsi'](closes, 14), ref_rsi(closes, 14), rel_tol=1e-12)
    assert math.isclose(ns['_atr'](rates, 14), ref_atr(rates, 14), rel_tol=1e-12)


def fake_mt5(rates, *, tick_time, trade_mode=0, spread=1000, point=0.01, visible_times=()):
    calls = []

    def copy_rates_from_pos(sym, tf, pos, count):
        calls.append(pos)
        # MT5 returns the `count` bars ending at position `pos` (0 = forming bar = rates[-1]).
        end = len(rates) - pos
        return rates[max(0, end - count):end]
    sinfo = types.SimpleNamespace(trade_mode=trade_mode, digits=2, point=point, spread=spread,
                                  trade_stops_level=0, volume_min=0.01, volume_step=0.01)
    return types.SimpleNamespace(
        TIMEFRAME_M1=1, TIMEFRAME_M5=5, TIMEFRAME_M15=15, TIMEFRAME_M30=30, TIMEFRAME_H1=60,
        TIMEFRAME_H4=240, TIMEFRAME_D1=1440,
        SYMBOL_TRADE_MODE_DISABLED=0, SYMBOL_TRADE_MODE_LONGONLY=1, SYMBOL_TRADE_MODE_SHORTONLY=2,
        SYMBOL_TRADE_MODE_CLOSEONLY=3, SYMBOL_TRADE_MODE_FULL=4,
        initialize=lambda timeout=0: True, account_info=lambda: object(),
        symbol_select=lambda s, v: True, symbol_info=lambda s: sinfo,
        symbol_info_tick=lambda s: types.SimpleNamespace(bid=59489.0, ask=59499.0, time=tick_time),
        symbols_get=lambda: [types.SimpleNamespace(visible=True, time=t) for t in visible_times],
        copy_rates_from_pos=copy_rates_from_pos, calls=calls)


def test_crypto_open_with_utc_plus_2_broker_and_closed_bars_only():
    now = time.time()
    server_tick = int(now + 2 * 3600) - 5          # broker in winter time (UTC+2), fresh BTC tick
    rates = bars(600)
    forming = dict(rates[-1], close=999999.0, high=999999.0)
    rates = rates[:-1] + [forming]
    mt5 = fake_mt5(rates, tick_time=server_tick, trade_mode=4, visible_times=[server_tick])
    m = json.loads(remote(mt5)['fetch_market_data'](['BTCUSD'], 'H1', 'H4'))['markets'][0]
    assert m['market_open'] is True                 # old fixed UTC+3 made this False
    assert set(mt5.calls) == {1}                    # never the forming bar
    assert m['entry_candle']['high20'] < 999999.0
    closed = [r['close'] for r in rates[:-1]][-500:]
    assert m['entry_candle']['ema50'] == round(ref_ema(closed, 50), 2)
    # Spread context: 1000 pt is BTCUSD's normal; judged against its own bars and ATR, not raw points.
    assert m['spread_price'] == 10.0 and m['spread_typical_points'] == 20 and m['spread_vs_typical'] == 50.0
    assert m['spread_atr_pct'] is not None


def test_long_only_symbol_is_open_and_configured_offset_wins():
    now = time.time()
    mt5 = fake_mt5(bars(600), tick_time=int(now + 3 * 3600), trade_mode=1, visible_times=[])
    m = json.loads(remote(mt5)['fetch_market_data'](['X'], 'M15', 'H1', 0, '', '', 10800))['markets'][0]
    assert m['market_open'] is True


@pytest.mark.parametrize('mode', [0, 3])
def test_disabled_or_close_only_is_closed(mode):
    now = time.time()
    t = int(now + 2 * 3600)
    mt5 = fake_mt5(bars(600), tick_time=t, trade_mode=mode, visible_times=[t])
    m = json.loads(remote(mt5)['fetch_market_data'](['X']))['markets'][0]
    assert m['market_open'] is False


def test_stale_forex_quote_is_closed():
    now = time.time()
    fresh = int(now + 2 * 3600)
    mt5 = fake_mt5(bars(600), tick_time=fresh - 3 * 3600, trade_mode=4, visible_times=[fresh, fresh - 3 * 3600])
    m = json.loads(remote(mt5)['fetch_market_data'](['EURUSD']))['markets'][0]
    assert m['market_open'] is False


def test_server_clock_falls_back_when_no_fresh_quote():
    now = time.time()
    ns = remote(fake_mt5([], tick_time=0, visible_times=[int(now + 2 * 3600) - 20000]))
    assert abs(ns['_server_now']() - (now + 3 * 3600)) < 5


def test_one_bad_timestamp_cannot_decide_the_server_clock():
    now = time.time()
    real = int(now + 2 * 3600)                     # broker UTC+2, quotes a few seconds old
    bogus = int(now + 3 * 3600) - 10               # one symbol with a wrong (+3 h) timestamp, now the newest
    mt5 = fake_mt5(bars(600), tick_time=real - 5, trade_mode=4,
                   visible_times=[real - 3, real - 8, real - 20, bogus])
    res = json.loads(remote(mt5)['fetch_market_data'](['BTCUSD']))
    assert res['clock'] == {'utc_offset_hours': 2.0, 'source': 'detected', 'votes': 3}
    m = res['markets'][0]
    assert m['market_open'] is True and 0 <= m['tick_age_seconds'] < 60
