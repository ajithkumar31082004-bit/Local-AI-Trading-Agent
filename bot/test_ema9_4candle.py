#!/usr/bin/env python3
"""Synthetic 4-candle unit test for EMA9_CANDLE_CROSS strategy.

Indexing contract from strategy.py `evaluate()`:

    bar           = df.iloc[-2]   # last CLOSED candle  <- signal is judged on this
    prev          = df.iloc[-3]
    ema9_current  = ema9.iloc[-2]
    ema9_prev     = ema9.iloc[-3]

The final row (df.iloc[-1]) is the still-forming candle and is NEVER read.
So each fixture below has 10 rows where row index 8 is `bar`, index 7 is
`prev`, and index 9 is throwaway filler.

Predicates actually implemented (verified against strategy.py lines 235-343):

  ENTER_LONG   bar.close  >  ema9_current + buffer  AND  prev.close < ema9_prev + buffer
  ENTER_SHORT  bar.close  <  ema9_current - buffer  AND  prev.close > ema9_prev - buffer
  EXIT_LONG    bar RED    AND bar.close < ema9_current - buffer AND prev.close < ema9_prev - buffer
  EXIT_SHORT   bar GREEN  AND bar.close > ema9_current + buffer AND prev.close > ema9_prev + buffer

Entries have NO candle-colour requirement; exits do.
"""
import pandas as pd
from datetime import datetime, timedelta, timezone
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import settings
from candles import CandleData
from strategy import Ema9CandleCrossStrategy, SignalType

BUFFER = settings.min_ema9_cross_buffer
EMERGENCY_SL = settings.emergency_sl_usd


def get_ist_tz():
    return timezone(timedelta(hours=5, minutes=30))


def build_frame(closes):
    """One 1-minute candle per close, starting 09:01 IST.

    Each open is the previous close, so a candle's colour is exactly the
    direction of its close move; high/low bracket open and close.
    """
    tz = get_ist_tz()
    n = len(closes)
    opens = [closes[0]] + closes[:-1]

    highs = [max(opens[i], closes[i]) + 0.5 for i in range(n)]
    lows = [min(opens[i], closes[i]) - 0.5 for i in range(n)]

    idx = pd.DatetimeIndex(
        [datetime(2025, 1, 6, 9, i + 1, 0, tzinfo=tz) for i in range(n)],
        name='timestamp',
    )
    return pd.DataFrame(
        {
            'open': opens,
            'high': highs,
            'low': lows,
            'close': closes,
            'volume': [100] * n,
        },
        index=idx,
    )


def make_candle_data(df):
    return CandleData(
        df=df,
        last_closed_time=df.index[-2],
        ema_fast=df['close'].ewm(span=20, adjust=False).mean(),
        ema_slow=df['close'].ewm(span=50, adjust=False).mean(),
        ema9=df['close'].ewm(span=9, adjust=False).mean(),
        anti_chop_flag=False,
    )


def dump(title, cd, position, signal):
    df, ema9 = cd.df, cd.ema9
    bar, prev = df.iloc[-2], df.iloc[-3]
    e_cur, e_prev = float(ema9.iloc[-2]), float(ema9.iloc[-3])

    print("=" * 64)
    print(f"TEST: {title}   (position={position})")
    print("=" * 64)
    print(f"  closes  prev={prev['close']:.2f}  bar={bar['close']:.2f}  forming={df['close'].iloc[-1]:.2f}")
    print(f"  bar     open={bar['open']:.2f} close={bar['close']:.2f}  green={bar['close'] > bar['open']}")
    print(f"  ema9    prev={e_prev:.4f}  current={e_cur:.4f}   buffer={BUFFER:.2f}  sl={EMERGENCY_SL:.2f}")
    print(f"  bar above ema9+buf? {bar['close'] > e_cur + BUFFER}   "
          f"bar below ema9-buf? {bar['close'] < e_cur - BUFFER}")
    print(f"  prev above ema9+buf? {prev['close'] > e_prev + BUFFER}   "
          f"prev below ema9-buf? {prev['close'] < e_prev - BUFFER}")

    if signal is None:
        print("  -> signal: None\n")
    else:
        print(f"  -> signal: {signal.action.name} side={signal.side} entry={signal.entry_price:.2f} "
              f"sl={signal.stop_loss:.2f} tp={signal.take_profit:.2f} rr={signal.rr}")
        print(f"  -> reason: {signal.reason}\n")


def check(signal, expected):
    ok = signal is not None and signal.action == expected
    print(f"  [{'PASS' if ok else 'FAIL'}] expected {expected.name}, "
          f"got {signal.action.name if signal else 'None'}\n")
    return ok


def test_entry_long():
    # rows 0-6 flat at 100 -> ema9 ~100; prev(7) stays at 100 (inside band);
    # bar(8) jumps to 101.5, clearing ema9_current + 0.35.
    closes = [100.0] * 8 + [101.5, 101.8]
    cd = make_candle_data(build_frame(closes))
    s = Ema9CandleCrossStrategy().evaluate(cd, position="FLAT")
    dump("ENTER_LONG", cd, "FLAT", s)
    ok = check(s, SignalType.ENTER_LONG)
    if ok:
        # entry=101.5, SL must sit BELOW entry by the emergency amount,
        # TP above by 2x risk.
        e, sl, tp = s.entry_price, s.stop_loss, s.take_profit
        geom = sl < e and tp > e and abs((e - sl) - EMERGENCY_SL) < 1e-6 and abs((tp - e) - 2 * EMERGENCY_SL) < 1e-6
        print(f"  [{'PASS' if geom else 'FAIL'}] long geometry sl<entry<tp and rr=2 "
              f"(sl={sl}, entry={e}, tp={tp}, risk={s.risk}, rr={s.rr})\n")
        ok = ok and geom
    return ok


def test_entry_short():
    # prev(7) stays at 100 (inside band); bar(8) drops to 98.0, below
    # ema9_current - 0.35.
    closes = [100.0] * 8 + [98.0, 98.3]
    cd = make_candle_data(build_frame(closes))
    s = Ema9CandleCrossStrategy().evaluate(cd, position="FLAT")
    dump("ENTER_SHORT", cd, "FLAT", s)
    ok = check(s, SignalType.ENTER_SHORT)
    if ok:
        e, sl, tp = s.entry_price, s.stop_loss, s.take_profit
        geom = sl > e and tp < e and abs((sl - e) - EMERGENCY_SL) < 1e-6 and abs((e - tp) - 2 * EMERGENCY_SL) < 1e-6
        print(f"  [{'PASS' if geom else 'FAIL'}] short geometry tp<entry<sl and rr=2 "
              f"(tp={tp}, entry={e}, sl={sl}, risk={s.risk}, rr={s.rr})\n")
        ok = ok and geom
    return ok


def test_exit_long():
    # prev(7) close 96.5 is already below ema9_prev-0.35 (ema9_prev=99.30);
    # bar(8) opens at 96.5 and closes 94.0 -> red, and below ema9_cur-0.35
    # (ema9_cur=98.24). All three EXIT_LONG gates satisfied.
    closes = [100.0] * 7 + [96.5, 94.0, 94.0]
    cd = make_candle_data(build_frame(closes))
    s = Ema9CandleCrossStrategy().evaluate(cd, position="LONG")
    dump("EXIT_LONG", cd, "LONG", s)
    ok = check(s, SignalType.EXIT_LONG)
    if ok:
        # exit SL is a protective stop above the exit price (strategy.py:246)
        geom = s.stop_loss > s.entry_price and s.take_profit == 0.0 and s.rr == 0.0
        print(f"  [{'PASS' if geom else 'FAIL'}] exit geometry sl>entry, tp=0, rr=0 "
              f"(entry={s.entry_price}, sl={s.stop_loss}, tp={s.take_profit})\n")
        ok = ok and geom
    return ok


def test_exit_short():
    # Mirror of test_exit_long: prev(7) green close 103.5 already above
    # ema9_prev+0.35 (ema9_prev=100.70); bar(8) green close 106.0 above
    # ema9_cur+0.35 (ema9_cur=101.76).
    closes = [100.0] * 7 + [103.5, 106.0, 106.0]
    cd = make_candle_data(build_frame(closes))
    s = Ema9CandleCrossStrategy().evaluate(cd, position="SHORT")
    dump("EXIT_SHORT", cd, "SHORT", s)
    ok = check(s, SignalType.EXIT_SHORT)
    if ok:
        geom = s.stop_loss < s.entry_price and s.take_profit == 0.0 and s.rr == 0.0
        print(f"  [{'PASS' if geom else 'FAIL'}] exit geometry sl<entry, tp=0, rr=0 "
              f"(entry={s.entry_price}, sl={s.stop_loss}, tp={s.take_profit})\n")
        ok = ok and geom
    return ok


def test_green_candle_does_not_exit_long():
    # Position LONG, bar is GREEN and far above EMA9: no exit gate can pass,
    # and entries are unreachable while in a position. Must be None.
    closes = [100.0] * 8 + [106.0, 106.5]
    cd = make_candle_data(build_frame(closes))
    s = Ema9CandleCrossStrategy().evaluate(cd, position="LONG")
    dump("NO SIGNAL: green bar while LONG", cd, "LONG", s)
    ok = s is None
    print(f"  [{'PASS' if ok else 'FAIL'}] expected None, "
          f"got {s.action.name if s else 'None'}\n")
    return ok


def test_flat_bar_below_band_is_short_not_long():
    # Bar below the band but prev also below it -> no fresh cross, so no entry.
    closes = [100.0] * 7 + [97.0, 94.0, 93.5]
    cd = make_candle_data(build_frame(closes))
    s = Ema9CandleCrossStrategy().evaluate(cd, position="FLAT")
    dump("NO SIGNAL: already below band, no cross", cd, "FLAT", s)
    ok = s is None
    print(f"  [{'PASS' if ok else 'FAIL'}] expected None, "
          f"got {s.action.name if s else 'None'}\n")
    return ok


def main():
    print("\n" + "#" * 64)
    print("# EMA9_CANDLE_CROSS synthetic candle test suite")
    print(f"# buffer={BUFFER}  emergency_sl={EMERGENCY_SL}")
    print("#" * 64 + "\n")

    results = [
        test_entry_long(),
        test_entry_short(),
        test_exit_long(),
        test_exit_short(),
        test_green_candle_does_not_exit_long(),
        test_flat_bar_below_band_is_short_not_long(),
    ]

    print("#" * 64)
    print(f"Total: {len(results)}  Passed: {sum(results)}  Failed: {len(results) - sum(results)}")
    print("[ALL TESTS PASSED]" if all(results) else "[SOME TESTS FAILED]")
    print("#" * 64)
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
