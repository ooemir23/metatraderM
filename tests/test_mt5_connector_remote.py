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


def test_fetch_live_reports_mt5_values_without_history():
    pos = types.SimpleNamespace(ticket=7, symbol='XAUUSD', price_current=2345.678, sl=0.0, tp=2400.0,
                                profit=12.345, swap=-0.5)
    info = types.SimpleNamespace(login=1, balance=1000.0, equity=1012.0, profit=12.345, margin_free=900.0)
    m = types.SimpleNamespace(
        initialize=lambda timeout=0: True, account_info=lambda: info, positions_get=lambda: [pos],
        symbol_info=lambda s: types.SimpleNamespace(digits=2),
        history_deals_get=lambda *a: pytest.fail('live path must not read history'))
    out = json.loads(remote(m)['fetch_live']())
    assert out['ok'] and out['account']['equity'] == 1012.0
    assert out['positions'] == [{'ticket': 7, 'symbol': 'XAUUSD', 'price_current': 2345.68, 'sl': 0.0,
                                 'tp': 2400.0, 'profit': 12.35, 'swap': -0.5}]


def test_connector_keeps_connection_and_replaces_dead_one(monkeypatch):
    opened = []

    class Conn:
        def __init__(self): self.alive, self.ran = True, []
        def ping(self, timeout=0):
            if not self.alive: raise EOFError
        def execute(self, code): self.ran.append(code)
        def eval(self, expr): return '{"ok": true}'
        def close(self): pass

    def connect_stream(stream, *a, **k):
        opened.append(Conn()); return opened[-1]
    monkeypatch.setattr(mt5_connector.rpyc.SocketStream, 'connect', lambda *a, **k: object())
    monkeypatch.setattr(mt5_connector.rpyc.utils.factory, 'connect_stream', connect_stream)
    c = mt5_connector.MT5Connector()
    assert c.fetch_live()['ok'] and c.fetch_live()['ok']
    assert len(opened) == 1                      # second call reused the open connection
    opened[0].alive = False
    assert c.fetch_live()['ok'] and len(opened) == 2   # dead one replaced before the call
    assert c.fetch_market_data(['EURUSD'])['ok'] and len(opened) == 3  # other channel has its own


def test_snapshot_reuses_history_until_positions_change():
    calls = []
    pos = [{'ticket': 1, 'volume': 0.1, 'profit': 5.0, 'swap': -1.0, 'commission': 0.0, 'net_profit': 4.0}]

    c = mt5_connector.MT5Connector()

    def fake(days, with_history):
        calls.append(with_history)
        p = dict(pos[0], commission=-0.7 if with_history else 0.0)
        return {'ok': True, 'deals': [1] if with_history else [], 'orders': [], 'open_positions': [p]}
    c._snapshot = fake
    assert c.fetch_snapshot(90, max_history_age=60)['open_positions'][0]['commission'] == -0.7
    s = c.fetch_snapshot(90, max_history_age=60)           # light call, history from cache
    assert calls == [False, True, False] and s['deals'] == [1]
    assert s['open_positions'][0]['net_profit'] == 3.3     # profit + swap + cached commission
    pos[0]['volume'] = 0.05                                # partial close -> history is refetched
    c.fetch_snapshot(90, max_history_age=60)
    assert calls[-2:] == [False, True]


def test_chart_series_match_mt5_indicators_and_include_forming_bar():
    rates = bars(900, seed=3)
    rates_np = [dict(r, tick_volume=5) for r in rates]
    sinfo = types.SimpleNamespace(digits=2)
    m = types.SimpleNamespace(
        TIMEFRAME_H1=16385, initialize=lambda timeout=0: True,
        account_info=lambda: types.SimpleNamespace(login=1), symbol_select=lambda *a: True,
        copy_rates_from_pos=lambda s, tf, pos, n: rates_np[-n:] if pos == 0 else None,
        symbol_info=lambda s: sinfo,
        symbol_info_tick=lambda s: types.SimpleNamespace(bid=1.0, ask=1.1, time=5),
        last_error=lambda: (0, ''))
    ns = remote(m)
    out = json.loads(ns['fetch_chart']('X', 'H1', 300))
    closes = [r['close'] for r in rates]
    assert len(out['candles']) == 300 and out['candles'][-1][0] == rates[-1]['time']   # forming bar included
    assert out['ema50'][-1][1] == pytest.approx(ref_ema(closes, 50), rel=1e-6)
    assert out['rsi'][-1][1] == pytest.approx(ref_rsi(closes, 14), rel=1e-9)
    assert out['atr'][-1][1] == pytest.approx(ref_atr(rates, 14), rel=1e-9)
    assert json.loads(ns['fetch_chart']('X', 'BAD'))['ok'] is False
    tail = json.loads(ns['fetch_chart_tail']('X', 'H1'))
    assert len(tail['candles']) == 2 and tail['quote']['bid'] == 1.0


def test_market_hours_sessions_come_from_mt5_bars_and_status_from_tick():
    day = 86400
    start = 1_700_000_000 // day * day                      # a UTC midnight, bars treated as broker clock
    rates = [{'time': start + d * day + s * 1800} for d in range(28) for s in range(2, 48)
             if ((start // day + d + 3) % 7) < 5]           # Mon-Fri 01:00-24:00
    sinfo = types.SimpleNamespace(trade_mode=4, description='Gold', path='Metals\\XAUUSD', exchange='')
    m = types.SimpleNamespace(
        SYMBOL_TRADE_MODE_FULL=4, SYMBOL_TRADE_MODE_LONGONLY=2, SYMBOL_TRADE_MODE_SHORTONLY=3, TIMEFRAME_M30=30,
        initialize=lambda timeout=0: True, account_info=lambda: types.SimpleNamespace(login=1),
        symbol_select=lambda *a: True, symbol_info=lambda s: sinfo, symbols_get=lambda: [],
        symbol_info_tick=lambda s: types.SimpleNamespace(time=int(time.time()) + 3 * 3600 - 5),
        copy_rates_from_pos=lambda *a: rates)
    out = json.loads(remote(m)['fetch_market_hours'](['XAUUSD'], ['XAUUSD'], 0, '', '', 3 * 3600))
    item = out['symbols'][0]
    assert item['market_open'] and item['path'] == 'Metals\\XAUUSD'
    assert item['sessions'] == {str(d): [[60, 1440]] for d in range(5)}       # no Saturday/Sunday
    stale = types.SimpleNamespace(**{**m.__dict__, 'symbol_info_tick': lambda s: types.SimpleNamespace(time=int(time.time()))})
    assert json.loads(remote(stale)['fetch_market_hours'](['XAUUSD'], [], 0, '', '', 3 * 3600))['symbols'][0]['market_open'] is False


def test_trade_features_use_only_bars_closed_before_the_open_time():
    rates = bars(500, seed=5)
    open_ts = rates[400]['time'] + 600                      # 10 minutes into bar 400 (still forming)
    m = types.SimpleNamespace(
        TIMEFRAME_M15=15, initialize=lambda timeout=0: True, account_info=lambda: types.SimpleNamespace(login=1),
        symbol_select=lambda *a: True,
        copy_rates_from=lambda s, tf, ts, n: [r for r in rates if r['time'] <= ts][-n:])
    out = json.loads(remote(m)['fetch_trade_features']([(7, 'X', open_ts)], 'M15'))
    closed = [r for r in rates if r['time'] + 900 <= open_ts]
    assert closed[-1] is rates[399]                         # the forming bar 400 is excluded
    closes = [r['close'] for r in closed]
    f = out['features']['7']
    assert f['rsi'] == pytest.approx(ref_rsi(closes, 14), abs=0.01)
    assert f['dist20'] == pytest.approx((closes[-1] - ref_ema(closes, 20)) / ref_atr(closed, 14), abs=0.001)
    assert f['trend'] == (1 if ref_ema(closes, 20) > ref_ema(closes, 50) else -1)
    assert json.loads(remote(m)['fetch_trade_features']([(8, 'X', rates[10]['time'])], 'M15'))['features'] == {}   # too little history


def test_hma_series_matches_mt4_hull_definition():
    closes = [r['close'] for r in bars(120, seed=9)]
    def wma(window):                                         # independent: explicit weights newest = n
        n = len(window)
        return sum(v * (i + 1) for i, v in enumerate(window)) / (n * (n + 1) / 2)
    for n in (13, 21):                                       # MT4 uses floor(n/2) and floor(sqrt(n))
        half, root = n // 2, int(math.floor(math.sqrt(n)))
        raw = [2 * wma(closes[i - half + 1:i + 1]) - wma(closes[i - n + 1:i + 1]) for i in range(n - 1, len(closes))]
        want = wma(raw[-root:])
        ns = remote(types.SimpleNamespace())
        got = ns['_hma_series'](closes, n, 'LWMA')
        assert got[-1] == pytest.approx(want, rel=1e-12)
        assert got[:n - 1 + root - 1] == [None] * (n - 1 + root - 1) and got[n - 1 + root - 1] is not None


def test_hma_supports_mt4_methods_applied_prices_and_shift():
    rates = [dict(r, tick_volume=5) for r in bars(900, seed=11)]
    m = types.SimpleNamespace(
        TIMEFRAME_H1=16385, initialize=lambda timeout=0: True, account_info=lambda: types.SimpleNamespace(login=1),
        symbol_select=lambda *a: True, copy_rates_from_pos=lambda s, tf, pos, n: rates[-n:],
        symbol_info=lambda s: types.SimpleNamespace(digits=2), symbol_info_tick=lambda s: None, last_error=lambda: (0, ''))
    ns = remote(m)

    # Default MT4 config: period 13, LWMA, TYPICAL = (H+L+C)/3, shift 0
    out_typ = json.loads(ns['fetch_chart']('X', 'H1', 300, 0, '', '', {'hma': 13}, {'method': 'LWMA', 'price': 'TYPICAL', 'shift': 0}))
    assert out_typ['hma_cfg'] == {'period': 13, 'method': 'LWMA', 'price': 'TYPICAL', 'shift': 0}
    typical = [(r['high'] + r['low'] + r['close']) / 3.0 for r in rates]
    assert out_typ['hma'][-1][1] == pytest.approx(ns['_hma_series'](typical, 13, 'LWMA')[-1], rel=1e-12)

    # Alternative methods (SMA, EMA, SMMA) and applied price (CLOSE)
    closes = [r['close'] for r in rates]
    for method in ('SMA', 'EMA', 'SMMA'):
        out_m = json.loads(ns['fetch_chart']('X', 'H1', 300, 0, '', '', {'hma': 13}, {'method': method, 'price': 'CLOSE', 'shift': 0}))
        assert out_m['hma_cfg']['method'] == method and out_m['hma_cfg']['price'] == 'CLOSE'
        assert out_m['hma'][-1][1] == pytest.approx(ns['_hma_series'](closes, 13, method)[-1], rel=1e-12)

    # Positive shift projects +2 bars right (including 2 future H1 timestamps); negative shifts left
    out_pos = json.loads(ns['fetch_chart']('X', 'H1', 300, 0, '', '', {'hma': 13}, {'method': 'LWMA', 'price': 'TYPICAL', 'shift': 2}))
    assert out_pos['hma'][-1][0] == rates[-1]['time'] + 2 * 3600
    assert out_pos['hma'][-1][1] == pytest.approx(out_typ['hma'][-1][1], rel=1e-12)

    out_neg = json.loads(ns['fetch_chart']('X', 'H1', 300, 0, '', '', {'hma': 13}, {'method': 'LWMA', 'price': 'TYPICAL', 'shift': -2}))
    assert out_neg['hma'][-1][0] == rates[-3]['time']
    assert out_neg['hma'][-1][1] == pytest.approx(out_typ['hma'][-1][1], rel=1e-12)


def test_mrtalg_matches_mq4_slope_direction_line():
    rates = [dict(r, tick_volume=5) for r in bars(900, seed=17)]
    m = types.SimpleNamespace(
        TIMEFRAME_H1=16385, initialize=lambda timeout=0: True, account_info=lambda: types.SimpleNamespace(login=1),
        symbol_select=lambda *a: True, copy_rates_from_pos=lambda s, tf, pos, n: rates[-n:],
        symbol_info=lambda s: types.SimpleNamespace(digits=2), symbol_info_tick=lambda s: None, last_error=lambda: (0, ''))
    ns = remote(m)
    closes = [r['close'] for r in rates]

    # Default MRTALG.mq4: period 80, method=3 (LWMA), price=0 (CLOSE)
    out = json.loads(ns['fetch_chart']('X', 'H1', 300, 0, '', '', {}, None, None))
    assert out['mrtalg_cfg'] == {'period': 80, 'method': 'LWMA', 'price': 'CLOSE'}
    assert out['mrtalg'][-1][1] == pytest.approx(ns['_hma_series'](closes, 80, 'LWMA')[-1], rel=1e-12)

    # With SMA, MRTALG.mq4 uses SMA in stage 2 (iMAOnArray(..., method)), whereas HMA uses LWMA in stage 2
    out_sma = json.loads(ns['fetch_chart']('X', 'H1', 300, 0, '', '', {'mrtalg': 80}, None, {'method': 'SMA', 'price': 'CLOSE'}))
    half, root = 40, int(math.floor(math.sqrt(80)))
    sma_h = ns['_sma_series'](closes, half)
    sma_f = ns['_sma_series'](closes, 80)
    vect = [2.0 * sma_h[i] - sma_f[i] for i in range(79, len(closes))]
    want_sma = sum(vect[-root:]) / root
    assert out_sma['mrtalg'][-1][1] == pytest.approx(want_sma, rel=1e-12)


def test_chart_periods_are_user_set_and_clamped():
    rates = bars(900, seed=4)
    rates_np = [dict(r, tick_volume=5) for r in rates]
    m = types.SimpleNamespace(
        TIMEFRAME_H1=16385, initialize=lambda timeout=0: True, account_info=lambda: types.SimpleNamespace(login=1),
        symbol_select=lambda *a: True, copy_rates_from_pos=lambda s, tf, pos, n: rates_np[-n:],
        symbol_info=lambda s: types.SimpleNamespace(digits=2), symbol_info_tick=lambda s: None, last_error=lambda: (0, ''))
    ns = remote(m)
    out = json.loads(ns['fetch_chart']('X', 'H1', 300, 0, '', '', {'ema20': 30, 'rsi': 9, 'atr': 7, 'hma': 55, 'bogus': 5}))
    closes = [r['close'] for r in rates]
    assert out['periods'] == {'hma': 55, 'mrtalg': 80, 'ema20': 30, 'ema50': 50, 'ema200': 200, 'rsi': 9, 'atr': 7}
    assert out['ema20'][-1][1] == pytest.approx(ref_ema(closes, 30), rel=1e-6)
    assert out['rsi'][-1][1] == pytest.approx(ref_rsi(closes, 9), rel=1e-9)
    assert out['atr'][-1][1] == pytest.approx(ref_atr(rates, 7), rel=1e-9)
    big = json.loads(ns['fetch_chart']('X', 'H1', 300, 0, '', '', {'ema20': 9999, 'rsi': 1}))
    assert big['periods']['ema20'] == 400 and big['periods']['rsi'] == 2
