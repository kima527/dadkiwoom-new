import os
import sys
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for p in (PROJECT_ROOT, CURRENT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from execution.indicators import calculate_1m_tema_indicators, calculate_rsi
from execution.strategy import ThemeGate60mStrategy, StrategyState, PositionTracker
from execution.trading_bot_holdings_only import SafeHoldingsThemeGateBot
from execution.find_top5_volatile_stocks import score_1m_volatility_candidate, refresh_intraday_top5


def _make_1m_bars_from_closes(closes: list[float], highs=None, lows=None, opens=None, start_dt=None) -> pd.DataFrame:
    n = len(closes)
    if start_dt is None:
        start_dt = datetime(2026, 12, 2, 9, 0, 0)
    dts = [start_dt + timedelta(minutes=i) for i in range(n)]
    c_arr = np.asarray(closes, dtype=float)
    o_arr = np.asarray(opens, dtype=float) if opens is not None else np.r_[c_arr[0], c_arr[:-1]]
    h_arr = np.asarray(highs, dtype=float) if highs is not None else np.maximum(o_arr, c_arr) * 1.002
    l_arr = np.asarray(lows, dtype=float) if lows is not None else np.minimum(o_arr, c_arr) * 0.998
    vol = np.full(n, 50_000.0)
    return pd.DataFrame(
        {
            "open": o_arr,
            "high": h_arr,
            "low": l_arr,
            "close": c_arr,
            "volume": vol,
            "datetime": [d.strftime("%Y%m%d%H%M%S") for d in dts],
        },
        index=pd.DatetimeIndex(dts),
    )


def _dummy_60m_and_daily():
    row_60m = pd.Series(
        {
            "close": 10000.0,
            "open": 9900.0,
            "high": 10100.0,
            "low": 9850.0,
            "sma5": 10000.0,
            "sma20": 9950.0,
            "sma60": 9800.0,
            "theme_gate": 9900.0,
            "theme_gate_high": 10100.0,
            "theme_gijun": 10000.0,
            "is_gate_up": False,
        }
    )
    df_daily = pd.DataFrame(
        {
            "date": ["20261130", "20261201", "20261202"],
            "open": [9800.0, 9900.0, 10000.0],
            "high": [10000.0, 10100.0, 10300.0],
            "low": [9700.0, 9850.0, 9950.0],
            "close": [9900.0, 10000.0, 10200.0],
            "volume": [1_500_000.0, 1_800_000.0, 2_000_000.0],
            "trading_value": [15_000_000_000.0, 18_000_000_000.0, 20_400_000_000.0],
        }
    )
    return row_60m, df_daily


def _patched_indicators_df(bars_spec: list[dict]) -> pd.DataFrame:
    """Build deterministic 1m dataframe preserving explicit indicator columns."""
    n = len(bars_spec)
    start_dt = datetime(2026, 12, 2, 9, 0, 0)
    dts = [start_dt + timedelta(minutes=i) for i in range(n)]
    df = pd.DataFrame(bars_spec, index=pd.DatetimeIndex(dts))
    if "datetime" not in df.columns:
        df["datetime"] = [d.strftime("%Y%m%d%H%M%S") for d in dts]
    if "volume" not in df.columns:
        df["volume"] = 80_000.0
    if "tema240" not in df.columns:
        df["tema240"] = np.nan
    if "sma1" not in df.columns:
        df["sma1"] = df["close"].astype(float)
    if "sma5" not in df.columns:
        df["sma5"] = df["close"]
    if "sma20" not in df.columns:
        df["sma20"] = df["close"] * 0.995
    if "sma40" not in df.columns:
        df["sma40"] = df["close"] * 0.99
    if "sma60" not in df.columns:
        df["sma60"] = df["close"] * 0.985
    if "sma120" not in df.columns:
        df["sma120"] = df["close"] * 0.98
    if "theme_gate" not in df.columns:
        df["theme_gate"] = df["theme_gate_high"] * 0.995
    return df


class _MockKiwoomApi:
    def __init__(self):
        self.holdings = {}
        self.unexec = []
        self.buy_orders = []
        self.sell_orders = []
        self._ord_seq = 1000
        self.df_1m = pd.DataFrame()
        self.df_daily = pd.DataFrame()
        self.df_60m = pd.DataFrame()
        self.df_120t = pd.DataFrame()

    def get_account_holdings(self):
        return {k: dict(v) for k, v in self.holdings.items()}

    def get_cash_balance(self):
        return 10_000_000.0

    def get_unexecuted_orders(self):
        return list(self.unexec)

    def cancel_order(self, order_no, code, qty):
        return True

    def place_buy_order(self, code, qty, price=0, order_type="00"):
        self._ord_seq += 1
        ord_no = f"B{self._ord_seq}"
        self.buy_orders.append({"order_no": ord_no, "code": code, "qty": qty, "price": price})
        cur = self.holdings.get(code, {"name": "테스트주", "qty": 0, "buy_price": price, "current_price": price})
        cur["qty"] = int(cur.get("qty", 0)) + int(qty)
        cur["buy_price"] = price
        cur["current_price"] = price
        self.holdings[code] = cur
        return ord_no

    def place_sell_order(self, code, qty, price=0, order_type="03"):
        self._ord_seq += 1
        ord_no = f"S{self._ord_seq}"
        self.sell_orders.append({"order_no": ord_no, "code": code, "qty": qty, "price": price, "order_type": order_type})
        if code in self.holdings:
            rem = max(0, int(self.holdings[code]["qty"]) - int(qty))
            if rem == 0:
                self.holdings.pop(code, None)
            else:
                self.holdings[code]["qty"] = rem
        return ord_no

    def get_1m_candles(self, code, limit=2400):
        return self.df_1m.copy()

    def get_daily_candles(self, code):
        return self.df_daily.copy()

    def get_60m_candles(self, code):
        return self.df_60m.copy()

    def get_120t_candles(self, code):
        return self.df_120t.copy()

    def get_30m_candles(self, code):
        return self.df_60m.copy()

    def get_last_minute_fetch_ts(self, code):
        return 1_700_000_000.0

    def get_last_tick_fetch_ts(self, code):
        return 1_700_000_000.0


class TestHoldings1mStrategy(unittest.TestCase):
    def test_01_1m_indicators_include_seryek_and_rsi14(self):
        # 120 bars down-then-up-then-breakout so TEMA5-20 GC, seryek, gijun, and RSI14 populate cleanly
        base = [10000 - i * 5 for i in range(60)]
        wave1 = [9700 + i * 25 for i in range(40)]   # creates aligned peak for theme_gijun
        pullback = [10680 - i * 15 for i in range(30)]
        surge = [10230 + i * 30 for i in range(50)]
        closes = base + wave1 + pullback + surge
        df_1m = _make_1m_bars_from_closes(closes)
        calc = calculate_1m_tema_indicators(df_1m)

        for col in (
            "theme_gate",
            "theme_gate_high",
            "theme_gijun",
            "theme_seryek",
            "seryek_breakout_signal",
            "rsi14",
            "is_rsi70_cross_up",
            "is_rsi_above_70",
            "sma1",
            "sma5",
            "sma40",
            "sma60",
            "sma120",
            "is_sma120_lt_40_60",
            "is_sma1_120_bull",
            "is_sma1_120_gc",
            "bars_since_sma1_120_gc",
            "is_sma5_120_bull",
            "is_sma5_120_gc",
            "bars_since_sma5_120_gc",
            "is_sma40_120_bull",
            "is_sma40_120_dc",
            "is_sma40_120_dead",
            "is_tema5_20_bull",
            "is_sma20_40_60_aligned",
            "is_tema5_60_bull",
            "is_tema5_60_dc",
            "is_tema5_60_dead",
            "is_tema20_120_bull",
            "is_tema20_120_gc",
            "is_tema20_120_dc",
            "is_tema20_120_dead",
            "bars_since_tema20_120_gc",
            "is_gate_high_breakout",
            "atr14",
            "atr14_pct",
        ):
            self.assertIn(col, calc.columns, f"Missing column {col}")
        self.assertGreater(float(calc["atr14_pct"].iloc[-1]), 0.0)

        last_rsi = float(calc["rsi14"].iloc[-1])
        self.assertGreater(last_rsi, 70.0, f"Expected late surge RSI14 > 70, got {last_rsi}")
        self.assertTrue(bool(calc["is_sma20_40_60_aligned"].iloc[-1]))
        self.assertTrue(bool(calc["is_sma40_120_bull"].iloc[-1]))
        self.assertTrue(bool(calc["is_sma120_lt_40_60"].iloc[-1]))
        self.assertTrue(bool(calc["is_sma1_120_bull"].iloc[-1]))
        self.assertTrue(bool(calc["is_sma5_120_bull"].iloc[-1]))
        self.assertTrue(pd.notna(calc["theme_gate_high"].iloc[-1]))
        self.assertTrue(pd.notna(calc["theme_seryek"].iloc[-1]))
        self.assertGreater(float(calc["theme_seryek"].iloc[-1]), 0.0)

        # Verify SMA 40-120 dead-cross triggers on sustained downtrend
        drop_bars = [surge[-1] - i * 80 for i in range(1, 80)]
        calc_drop = calculate_1m_tema_indicators(_make_1m_bars_from_closes(closes + drop_bars))
        self.assertTrue(bool(calc_drop["is_sma40_120_dead"].iloc[-1]))
        self.assertTrue(bool(calc_drop["is_sma40_120_dc"].any()))

        # Verify RSI bounds edge cases
        flat_rsi = calculate_rsi(pd.Series([1000.0] * 30))
        self.assertAlmostEqual(float(flat_rsi.iloc[-1]), 50.0, places=4)
        up_rsi = calculate_rsi(pd.Series([1000.0 + i for i in range(30)]))
        self.assertAlmostEqual(float(up_rsi.iloc[-1]), 100.0, places=4)

    def test_02_lifecycle_sma120_regime_1gt120_buy1_5gt120_buy2_and_sma40_120_dc_exit(self):
        row_60m, df_daily = _dummy_60m_and_daily()
        strat = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=2)

        def _row(
            c, o, h, l, s5, s40, s60, s120, rsi=56.0,
            gc1_120=False, dc40_120=False, bars_gc1=np.nan,
            t5=None, t20=None, t60=None, t120=None, gh=10030.0, sr=10600.0, gj=10800.0,
        ):
            return {
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "sma1": float(c),
                "sma5": s5,
                "sma20": (s5 + s40) / 2.0,
                "sma40": s40,
                "sma60": s60,
                "sma120": s120,
                "tema5": t5 if t5 is not None else c,
                "tema20": t20 if t20 is not None else c,
                "tema60": t60 if t60 is not None else s40,
                "tema120": t120 if t120 is not None else s120,
                "theme_gate_high": gh,
                "theme_seryek": sr,
                "theme_gijun": gj,
                "rsi14": rsi,
                "is_sma120_lt_40_60": (s120 > 0 and s120 < s60 and s120 < s40),
                "is_sma1_120_bull": (c > s120),
                "is_sma1_120_gc": gc1_120,
                "bars_since_sma1_120_gc": bars_gc1,
                "is_sma5_120_bull": (s5 > s120),
                "is_sma40_120_bull": (s40 > s120),
                "is_sma40_120_dc": dc40_120,
                "is_sma40_120_dead": (dc40_120 or s40 < s120),
            }

        # Warmup in pullback under 120 while 120 < 60, 120 < 40 -> NO BUY before 1 > 120
        bars = [_row(9960, 9950, 9980, 9940, 9970, 10080, 10060, 10000, t60=9990, rsi=48.0) for _ in range(19)]
        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            o0 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9960.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNone(o0, "Must not buy before 1 > 120 breakout")
            self.assertEqual(strat.position.state, StrategyState.IDLE)

            # Even if 1 > 120 crosses, if SMA 120 >= SMA 60 or SMA 120 >= SMA 40 -> MUST NOT BUY
            bad_reg = bars + [_row(10060, 9980, 10070, 9970, 9990, 9990, 10050, 10000, t60=10080, gc1_120=True, bars_gc1=0.0)]
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10060.0, df_1m=_patched_indicators_df(bad_reg)))
            bad_reg2 = bars + [_row(10060, 9980, 10070, 9970, 9990, 10050, 9995, 10000, t60=10080, gc1_120=True, bars_gc1=0.0)]
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10060.0, df_1m=_patched_indicators_df(bad_reg2)))

            # Bottom confirmation filter: 1 > 120 BUT TEMA60 <= max(theme_gate, theme_gate_high) OR TEMA60 declining -> MUST NOT BUY
            unbottomed = bars + [_row(10040, 9970, 10050, 9960, 9985, 10080, 10060, 10000, t60=10025, gh=10050, gc1_120=True, bars_gc1=0.0)]
            self.assertIsNone(
                strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10040.0, df_1m=_patched_indicators_df(unbottomed)),
                "Must block BUY_1 when TEMA60 has not cleared 급등관문선/고가돌파선",
            )
            falling_t60 = bars[:-1] + [
                _row(10010, 9980, 10020, 9970, 9975, 10080, 10060, 10000, t60=10120, gh=10030),
                _row(10040, 9990, 10050, 9980, 9985, 10080, 10060, 10000, t60=10080, gh=10030, gc1_120=True, bars_gc1=0.0),
            ]
            self.assertIsNone(
                strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10040.0, df_1m=_patched_indicators_df(falling_t60)),
                "Must block BUY_1 while TEMA60 is falling down",
            )

            # Tiny < +0.02% buffer touch (10001 vs 10000 = +0.01%) -> noise MUST BE BLOCKED
            tiny_touch = bars + [_row(10001, 9980, 10010, 9975, 9985, 10080, 10060, 10000, gc1_120=True, bars_gc1=0.0)]
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10001.0, df_1m=_patched_indicators_df(tiny_touch)))

            # Stale late trend (bars_since_sma1_120_gc = 8 with no fresh T60 gate cross) -> MUST NOT CHASE
            stale_trend = bars[:-1] + [
                _row(10160, 10140, 10170, 10130, 10110, 10080, 10060, 10000, bars_gc1=7.0),
                _row(10200, 10180, 10210, 10170, 10150, 10085, 10065, 10000, bars_gc1=8.0),
            ]
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10200.0, df_1m=_patched_indicators_df(stale_trend)))

            # Bar 19: Fresh 1 > 120 under SMA 120<60 & 120<40 + TEMA60(10080) > gate_high(10030) -> BUY_1 (1 share)
            bars.append(_row(10040, 9970, 10050, 9960, 9985, 10080, 10060, 10000, gc1_120=True, bars_gc1=0.0))
            o1 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10040.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o1)
            self.assertEqual(o1.action, "BUY_1")
            self.assertEqual(o1.qty, 1)
            self.assertIn("1(", o1.reason)
            self.assertEqual(strat.position.state, StrategyState.FIRST_BUY_DONE)
            self.assertEqual(strat.position.entry_mode, "1M_SMA120_CROSS")

            # While SMA5 <= SMA120 (s5=9995 <= s120=10002), BUY_2 must wait
            wait_b2 = bars + [_row(10080, 10040, 10090, 10030, 9995, 10080, 10060, 10002, bars_gc1=1.0)]
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10080.0, df_1m=_patched_indicators_df(wait_b2)))

            # Bar 20: 5 > 120 (s5=10030 > s120=10005, profit ~ +0.40% even without old +0.8% floor) -> BUY_2 (1 share)
            bars.append(_row(10080, 10040, 10090, 10030, 10030, 10085, 10065, 10005, bars_gc1=1.0))
            o2 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10080.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o2)
            self.assertEqual(o2.action, "BUY_2")
            self.assertEqual(o2.qty, 1)
            self.assertEqual(strat.position.total_qty, 2)
            self.assertEqual(strat.position.state, StrategyState.FULL_POSITION)
            self.assertTrue(strat.position.rsi_buy2_done)

            # Bar 21~22: Post-inflection shakeout pullback test! Even if TEMA20 < TEMA120 OR +1.4%->+0.2% BEP pullback OR -1.8% dip, while SMA40 > SMA120 -> HOLDS 100%!
            b21 = _row(10200, 10100, 10220, 10090, 10110, 10090, 10070, 10010, t20=10000, t120=10050)
            b21["theme_gijun"] = 10250.0
            b21["is_gijun_peak"] = True
            bars.append(b21)
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10200.0, df_1m=_patched_indicators_df(bars)))
            bars.append(_row(9880, 10180, 10190, 9870, 10020, 10060, 10055, 10010, t20=9950, t120=10050))
            o_hold = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9880.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNone(o_hold, "Must NOT shake out on TEMA DC or -1.8% pullback while SMA40 > SMA120")
            self.assertEqual(strat.position.total_qty, 2)

            # Bar 23: Live intra-bar SMA 40-120 Dead Cross (s40=9990 < s120=10020) -> 1st tick waits, 2nd confirming tick exits 100%!
            bars.append(_row(9890, 9910, 9930, 9880, 9950, 9990, 10015, 10020, dc40_120=True))
            df_dc = _patched_indicators_df(bars)
            o_single_tick = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9890.0, df_1m=df_dc)
            self.assertIsNone(o_single_tick, "1st intra-bar live SMA 40-120 DC tick must require 2nd confirmation tick")
            o_exit = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9890.0, df_1m=df_dc)
            self.assertIsNotNone(o_exit)
            self.assertEqual(o_exit.action, "STOP_LOSS")
            self.assertIn("SMA 40-120", o_exit.reason)
            self.assertEqual(o_exit.qty, 2)
            self.assertEqual(strat.position.total_qty, 0)
            self.assertEqual(strat.position.state, StrategyState.STOPPED_OUT)

            # Same 1>120 bar wave key must NOT immediately re-enter while STOPPED_OUT
            bars_re = bars + [_row(10050, 9950, 10060, 9940, 10010, 10040, 10035, 10010, bars_gc1=4.0)]
            o_re = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10050.0, df_1m=_patched_indicators_df(bars_re))
            self.assertIsNone(o_re, "Must not re-buy stale wave while STOPPED_OUT")

    def test_03_unified_sma40_120_dc_exits_100_percent_in_profit_and_loss(self):
        row_60m, df_daily = _dummy_60m_and_daily()
        strat = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=0)  # capital-based 50% sizing

        def _row(c, o, h, l, s5, s40, s60, s120, rsi=56.0, gc1_120=False, dc40_120=False):
            return {
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "sma1": float(c),
                "sma5": s5,
                "sma20": (s5 + s40) / 2.0,
                "sma40": s40,
                "sma60": s60,
                "sma120": s120,
                "tema5": c,
                "tema20": c,
                "tema60": s40,
                "tema120": s120,
                "theme_gate_high": 9980.0,
                "theme_seryek": 10600.0,
                "theme_gijun": 10800.0,
                "rsi14": rsi,
                "is_sma120_lt_40_60": (s120 > 0 and s120 < s60 and s120 < s40),
                "is_sma1_120_bull": (c > s120),
                "is_sma1_120_gc": gc1_120,
                "bars_since_sma1_120_gc": 0.0 if gc1_120 else (1.0 if c > s120 else np.nan),
                "is_sma5_120_bull": (s5 > s120),
                "is_sma40_120_bull": (s40 > s120),
                "is_sma40_120_dc": dc40_120,
                "is_sma40_120_dead": (dc40_120 or s40 < s120),
            }

        bars = [_row(9960, 9950, 9980, 9940, 9960, 10060, 10050, 10000, rsi=50.0) for _ in range(19)]
        # Fresh 1 > 120 -> BUY_1 50% (~492 shares @ 10,150)
        bars.append(_row(10150, 9990, 10160, 9980, 9990, 10070, 10055, 10000, rsi=60.0, gc1_120=True))
        # 5 > 120 -> BUY_2 remaining ~50%
        bars.append(_row(10320, 10200, 10340, 10190, 10050, 10085, 10065, 10010, rsi=64.0))

        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            o1 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10150.0, df_1m=_patched_indicators_df(bars[:-1]))
            self.assertIsNotNone(o1)
            self.assertEqual(o1.action, "BUY_1")
            expected_q1 = int((10_000_000 * 0.50) // 10150.0)
            self.assertEqual(o1.qty, expected_q1)

            o2 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10320.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o2)
            self.assertEqual(o2.action, "BUY_2")
            full_qty = strat.position.total_qty

            # Surge +1.8% then pullback to +0.25% while SMA40 > SMA120 -> MUST HOLD (no early BEP shakeout!)
            bars.append(_row(10420, 10350, 10430, 10340, 10200, 10110, 10080, 10020, rsi=68.0))
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10420.0, df_1m=_patched_indicators_df(bars)))
            bars.append(_row(10260, 10380, 10390, 10250, 10190, 10105, 10080, 10025, rsi=55.0))
            o_hold = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10260.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNone(o_hold, "Unified SMA 40-120 exit must NOT shake out on +1.8% -> +0.25% pullback while SMA40 > SMA120")
            self.assertEqual(strat.position.total_qty, full_qty)

            # Closed-bar + live SMA 40-120 Dead Cross while in profit -> 100% TAKE_PROFIT
            bars.append(_row(10370, 10420, 10430, 10360, 10140, 10095, 10090, 10105, rsi=50.0, dc40_120=True))
            bars.append(_row(10340, 10370, 10380, 10330, 10120, 10090, 10085, 10110, rsi=48.0))
            o_tp = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10340.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o_tp)
            self.assertEqual(o_tp.action, "TAKE_PROFIT")
            self.assertEqual(o_tp.qty, full_qty)
            self.assertIn("SMA 40-120", o_tp.reason)
            self.assertEqual(strat.position.total_qty, 0)
            self.assertEqual(strat.position.state, StrategyState.PROFIT_TAKEN)

    def test_04_real_bot_run_cycle_handles_buy1_buy2_unified_exit_and_pending_cancel(self):
        api = _MockKiwoomApi()
        row_60m, df_daily = _dummy_60m_and_daily()
        api.df_60m = pd.DataFrame(
            [
                {
                    "open": 9900,
                    "high": 10100,
                    "low": 9850,
                    "close": 10050,
                    "volume": 200000,
                    "datetime": "20261202100000",
                }
                for _ in range(30)
            ]
        )
        api.df_daily = df_daily
        api.df_120t = _make_1m_bars_from_closes([10000.0 + i * 5 for i in range(30)])

        with patch("execution.trading_bot_holdings_only.RealAPIAdapter", return_value=api):
            bot = SafeHoldingsThemeGateBot(
                is_real=True,
                dry_run=False,
                condition_name="Traiding,traiding,Traiding1,traiding1",
                enable_ws=False,
                min_overlap=2,
                fixed_qty=2,
                min_cond_stay_sec=0.0,
                auto_top5_upgrade=False,
            )
        bot.stock_name_cache["005930"] = "삼성전자"
        bot._on_condition_insert("005930", "Traiding")
        bot._on_condition_insert("005930", "traiding")

        def _row(c, o, h, l, s5, s40, s60, s120, rsi=58.0, gc1_120=False, dc40_120=False):
            return {
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "sma1": float(c),
                "sma5": s5,
                "sma20": (s5 + s40) / 2.0,
                "sma40": s40,
                "sma60": s60,
                "sma120": s120,
                "tema5": c,
                "tema20": c,
                "tema60": s40,
                "tema120": s120,
                "theme_gate_high": 9980.0,
                "theme_seryek": 10600.0,
                "theme_gijun": 10800.0,
                "rsi14": rsi,
                "is_sma120_lt_40_60": (s120 > 0 and s120 < s60 and s120 < s40),
                "is_sma1_120_bull": (c > s120),
                "is_sma1_120_gc": gc1_120,
                "bars_since_sma1_120_gc": 0.0 if gc1_120 else (1.0 if c > s120 else np.nan),
                "is_sma5_120_bull": (s5 > s120),
                "is_sma40_120_bull": (s40 > s120),
                "is_sma40_120_dc": dc40_120,
                "is_sma40_120_dead": (dc40_120 or s40 < s120),
            }

        bars = [_row(9960, 9950, 9980, 9940, 9960, 10070, 10050, 10000, rsi=50.0) for _ in range(19)]
        bars.append(_row(10080, 9990, 10090, 9980, 9990, 10075, 10055, 10000, rsi=58.0, gc1_120=True))

        mock_60m_calc = pd.DataFrame([row_60m] * 30)
        mock_daily_calc = df_daily.copy()
        mock_daily_calc["daily_dead_cross"] = False
        mock_daily_calc["daily_trend_bull"] = True

        with (
            patch("execution.trading_bot_holdings_only.get_market_session", return_value=(True, "KRX정규장", "KRX")),
            patch("execution.trading_bot_holdings_only.calculate_all_60m_indicators", return_value=mock_60m_calc),
            patch("execution.trading_bot_holdings_only.calculate_daily_tema_deadcross", return_value=mock_daily_calc),
            patch("execution.trading_bot_holdings_only.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()),
            patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()),
            patch.object(bot, "evaluate_liquidity_activity", return_value=(True, "OK")),
        ):
            def _sync_market(bars_list):
                api.df_1m = _patched_indicators_df(bars_list)
                last_c = float(bars_list[-1]["close"])
                api.df_120t = _make_1m_bars_from_closes([last_c] * 30)
                bot._m1_cache.clear()
                bot._last_account_refresh_time = 0.0

            # Cycle 1: 1 > 120 -> BUY_1 (1 share)
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.buy_orders), 1)
            self.assertEqual(api.buy_orders[0]["qty"], 1)
            self.assertEqual(bot.focus_stock_code, "005930")

            # Cycle 2: 5 > 120 while 120 < 60, 120 < 40 -> BUY_2 (1 share)
            bars.append(_row(10150, 10080, 10160, 10070, 10040, 10085, 10065, 10005, rsi=61.5))
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.buy_orders), 2, f"Expected BUY_2 to execute via run_cycle, got {api.buy_orders}")
            self.assertEqual(api.buy_orders[1]["qty"], 1)
            self.assertEqual(api.holdings["005930"]["qty"], 2)

            # Cycle 3: Post-inflection wave (기준선 상향 변곡) then minor dip while SMA40 > SMA120 -> HOLDS ALL 2 shares
            bar_c3 = _row(10020, 10140, 10150, 10010, 10030, 10080, 10060, 10010, rsi=51.0)
            bar_c3["theme_gijun"] = 10200.0
            bar_c3["is_gijun_peak"] = True
            bars.append(bar_c3)
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 0, "Unified SMA 40-120 exit must hold while SMA40 > SMA120")
            self.assertEqual(api.holdings["005930"]["qty"], 2)
            self.assertEqual(bot.strategies["005930"].position.state, StrategyState.FULL_POSITION)

            # Cycle 4: Confirmed SMA 40-120 Dead Cross (s40 < s120 across closed+live) -> Full 2-share exit + preserves consecutive_losses!
            bars.append(_row(9960, 10010, 10020, 9950, 10010, 10005, 10025, 10030, rsi=43.0, dc40_120=True))
            bars.append(_row(9940, 9960, 9970, 9930, 9990, 9995, 10020, 10030, rsi=41.0))
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 1, "SMA 40-120 DC must liquidate entire position")
            self.assertEqual(api.sell_orders[0]["qty"], 2)
            self.assertNotIn("005930", api.holdings)
            self.assertIsNone(bot.focus_stock_code)
            self.assertEqual(bot.strategies["005930"].position.state, StrategyState.STOPPED_OUT)
            self.assertEqual(bot.strategies["005930"].position.consecutive_losses, 1)

            # Cycle 5: Pending buy early cancel guard triggers when SMA 40 < SMA 120 for 1M_SMA120_CROSS
            import time as _t
            cancelled_buys = []
            api.cancel_order = lambda ord_no, code, qty: cancelled_buys.append((ord_no, code, qty))
            api.unexec = [{"stock_code": "005930", "order_no": "B9999", "unfilled_qty": 1}]
            st_chk = bot.strategies["005930"]
            st_chk.position.entry_mode = "1M_SMA120_CROSS"
            bot.pending_buy_orders["005930"] = {
                "order_no": "B9999",
                "qty": 1,
                "action": "BUY_1",
                "timestamp": _t.time(),
                "order": None,
                "prev_pos": st_chk.position,
                "prev_cash": st_chk.cash,
            }
            bars.append(_row(9980, 9990, 10010, 9970, 9995, 9990, 10020, 10040, rsi=45.0, dc40_120=True))
            _sync_market(bars)
            bot.run_cycle()
            api.unexec = []
            self.assertEqual(cancelled_buys, [("B9999", "005930", 1)])
            self.assertNotIn("005930", bot.pending_buy_orders)

    def test_05_top5_volatile_scorer_rejects_dumps_and_ranks_upward_range(self):
        # Construct realistic 25 daily bars with wide upper-lower range and strong liquidity
        d_rows = []
        for i in range(25):
            base = 8000.0 + i * 120.0
            d_rows.append(
                {
                    "date": f"202611{i+1:02d}",
                    "open": base,
                    "high": base * 1.10,
                    "low": base * 0.96,
                    "close": base * 1.07,
                    "volume": 2_500_000.0,
                }
            )
        df_daily_bull = pd.DataFrame(d_rows)

        # Construct 180 1m bars creating golden wave -> breakout
        base = [10000 - i * 4 for i in range(60)]
        wave1 = [9760 + i * 28 for i in range(40)]
        pullback = [10840 - i * 14 for i in range(30)]
        surge = [10420 + i * 32 for i in range(50)]
        df_1m_bull = _make_1m_bars_from_closes(base + wave1 + pullback + surge)

        res_ok = score_1m_volatility_candidate(
            "104620",
            df_daily_bull,
            df_1m_bull,
            current_price=float(df_1m_bull["close"].iloc[-1]),
            quote_meta={"day_ret_pct": 7.5, "supply_eok": 350.0, "sel_bid": 100},
        )
        self.assertTrue(res_ok["passed"], f"Expected constructive volatile setup to pass, got {res_ok}")
        self.assertGreater(res_ok["score"], 60.0)

        # Reject falling/dump ret
        res_dump = score_1m_volatility_candidate(
            "999001",
            df_daily_bull,
            df_1m_bull,
            current_price=float(df_1m_bull["close"].iloc[-1]),
            quote_meta={"day_ret_pct": -5.5, "supply_eok": 350.0, "sel_bid": 100},
        )
        self.assertFalse(res_dump["passed"])

        # Reject overheated near limit-up (+26%)
        res_hot = score_1m_volatility_candidate(
            "999002",
            df_daily_bull,
            df_1m_bull,
            current_price=float(df_1m_bull["close"].iloc[-1]),
            quote_meta={"day_ret_pct": 26.0, "supply_eok": 350.0, "sel_bid": 100},
        )
        self.assertFalse(res_hot["passed"])

        # Reject low-liquidity microcap (< 100 eok)
        df_daily_thin = df_daily_bull.copy()
        df_daily_thin["volume"] = 1_000.0
        res_thin = score_1m_volatility_candidate(
            "999003",
            df_daily_thin,
            df_1m_bull,
            current_price=float(df_1m_bull["close"].iloc[-1]),
            quote_meta={"day_ret_pct": 8.0, "supply_eok": 20.0, "sel_bid": 100},
        )
        self.assertFalse(res_thin["passed"])
        self.assertEqual(res_thin["reason"], "low_liquidity_lt_100eok")

    def test_06_watchlist_mode_skips_condition_and_protects_base_holdings(self):
        api = _MockKiwoomApi()
        api.last_holdings_fetch_ok = True
        # Existing 1-share account marker ("003350") must NEVER be traded or added to watchlist buys
        api.holdings["003350"] = {"name": "한국화장품제조", "qty": 1, "buy_price": 15000.0, "current_price": 15190.0}

        row_60m, df_daily = _dummy_60m_and_daily()
        api.df_60m = pd.DataFrame(
            [
                {"open": 9900, "high": 10100, "low": 9850, "close": 10050, "volume": 200000, "datetime": "20261202100000"}
                for _ in range(30)
            ]
        )
        api.df_daily = df_daily
        api.df_120t = _make_1m_bars_from_closes([10200.0] * 30)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(
                {
                    "candidates": [
                        {"code": "104620", "name": "노랑풍선", "score": 82.5},
                        {"code": "003350", "name": "한국화장품제조", "score": 80.9},
                    ]
                },
                tf,
                ensure_ascii=False,
            )
            wl_path = tf.name

        try:
            with patch("execution.trading_bot_holdings_only.RealAPIAdapter", return_value=api):
                bot = SafeHoldingsThemeGateBot(
                    is_real=True,
                    dry_run=False,
                    condition_name="",
                    enable_ws=False,
                    fixed_qty=2,
                    watchlist_file=wl_path,
                    auto_top5_upgrade=False,
                )
            self.assertTrue(bot.is_watchlist_mode)
            self.assertEqual(list(bot.watchlist_picks.keys()), ["104620", "003350"])

            def _row(c, o, h, l, s5, s40, s60, s120, rsi=58.0, gc1_120=False, dc40_120=False):
                return {
                    "open": o, "high": h, "low": l, "close": c,
                    "sma1": float(c), "sma5": s5, "sma20": (s5 + s40) / 2.0, "sma40": s40, "sma60": s60, "sma120": s120,
                    "tema5": c, "tema20": c, "tema60": s40, "tema120": s120,
                    "theme_gate_high": 9980.0, "theme_seryek": 10600.0, "theme_gijun": 10800.0,
                    "rsi14": rsi,
                    "is_sma120_lt_40_60": (s120 > 0 and s120 < s60 and s120 < s40),
                    "is_sma1_120_bull": (c > s120),
                    "is_sma1_120_gc": gc1_120,
                    "bars_since_sma1_120_gc": 0.0 if gc1_120 else (1.0 if c > s120 else np.nan),
                    "is_sma5_120_bull": (s5 > s120),
                    "is_sma40_120_bull": (s40 > s120),
                    "is_sma40_120_dc": dc40_120,
                    "is_sma40_120_dead": (dc40_120 or s40 < s120),
                }

            bars = [_row(9960, 9950, 9980, 9940, 9960, 10070, 10050, 10000, rsi=52.0) for _ in range(19)]
            bars.append(_row(10120, 9990, 10130, 9980, 9985, 10080, 10060, 10000, rsi=60.0, gc1_120=True))

            mock_60m_calc = pd.DataFrame([row_60m] * 30)
            mock_daily_calc = df_daily.copy()
            mock_daily_calc["daily_dead_cross"] = False
            mock_daily_calc["daily_trend_bull"] = True

            with (
                patch("execution.trading_bot_holdings_only.get_market_session", return_value=(True, "KRX정규장", "KRX")),
                patch("execution.trading_bot_holdings_only.calculate_all_60m_indicators", return_value=mock_60m_calc),
                patch("execution.trading_bot_holdings_only.calculate_daily_tema_deadcross", return_value=mock_daily_calc),
                patch("execution.trading_bot_holdings_only.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()),
                patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()),
                patch.object(bot, "evaluate_liquidity_activity", return_value=(True, "OK")),
            ):
                api.df_1m = _patched_indicators_df(bars)
                bot.run_cycle()
                # Existing holding 003350 must remain completely untouched in base_holdings_qty
                self.assertEqual(bot.base_holdings_qty.get("003350"), 1)
                self.assertNotIn("003350", bot.strategies)
                self.assertEqual(api.holdings["003350"]["qty"], 1)
                # 104620 enters BUY_1 cleanly without condition search
                self.assertEqual(len(api.buy_orders), 1)
                self.assertEqual(api.buy_orders[0]["code"], "104620")
                self.assertEqual(api.buy_orders[0]["qty"], 1)

                # Simulate transient get_account_holdings failure before sell -> position must NOT be wiped!
                api.last_holdings_fetch_ok = False
                bars.append(_row(10200, 10120, 10220, 10110, 9990, 10085, 10065, 10005, rsi=64.0))
                api.df_1m = _patched_indicators_df(bars)
                api.df_120t = _make_1m_bars_from_closes([10850.0] * 30)
                bot._m1_cache.clear()
                bot._last_account_refresh_time = 0.0
                bot.run_cycle()
                self.assertIn("104620", bot.strategies)
                self.assertEqual(bot.strategies["104620"].position.state, StrategyState.FIRST_BUY_DONE)
                self.assertEqual(bot.strategies["104620"].position.total_qty, 1)
        finally:
            if os.path.exists(wl_path):
                os.unlink(wl_path)

    def test_07_aftermarket_session_and_auto_daily_top5_upgrade(self):
        from datetime import datetime as real_dt
        from execution.trading_bot_holdings_only import get_market_session
        import importlib
        kc_mod = importlib.import_module("kiwoom_client")

        # 1) 2026 통합 애프터마켓 (16:00~20:00): KRX/NXT 모두 실시간 접속매매 (지정가 필수)
        fake_1605 = real_dt(2026, 12, 2, 16, 5, 0)
        with patch("execution.trading_bot_holdings_only.datetime") as mock_dt:
            mock_dt.now.return_value = fake_1605
            active, name, ex_hint = get_market_session()
            self.assertTrue(active)
            self.assertEqual(ex_hint, "AFTER")
            self.assertIn("통합 애프터마켓", name)

        # KiwoomRealClient routing at 16:05: NXT-enabled -> SOR, KRX-only -> KRX, both forced to limit ("00")
        rc = kc_mod.KiwoomRealClient.__new__(kc_mod.KiwoomRealClient)
        rc._nxt_enable_cache = {"005930": True, "104620": False}
        fake_dt_utc_aware = fake_1605
        with patch("datetime.datetime") as mock_kc_dt:
            mock_kc_dt.now.return_value = fake_dt_utc_aware
            mock_kc_dt.time = kc_mod.datetime.time if hasattr(kc_mod, "datetime") else None
            ex_nxt, tp_nxt, px_nxt = rc._determine_exchange_and_order_type("03", 70000, stock_code="005930")
            ex_krx, tp_krx, px_krx = rc._determine_exchange_and_order_type("03", 4830, stock_code="104620")
            self.assertEqual((ex_nxt, tp_nxt, px_nxt), ("SOR", "00", 70000))
            self.assertEqual((ex_krx, tp_krx, px_krx), ("KRX", "00", 4830))

        # 2) 평일 정규장 마감 후(15:32+) 자동 Top 5 업그레이드: 봇의 self.api 세션을 재사용하며 1일 1회만 실행
        api = _MockKiwoomApi()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump({"scanned_at": "2026-12-01 15:35:00", "candidates": [{"code": "999999", "name": "기존주", "score": 50.0}]}, tf)
            wl_path = tf.name

        try:
            with patch("execution.trading_bot_holdings_only.RealAPIAdapter", return_value=api):
                bot = SafeHoldingsThemeGateBot(
                    is_real=True,
                    dry_run=False,
                    condition_name="",
                    enable_ws=False,
                    fixed_qty=2,
                    watchlist_file=wl_path,
                    auto_top5_upgrade=True,
                )
            self.assertIsNone(bot._last_top5_auto_upgrade_date)

            # Before 15:32 -> must NOT trigger
            ran_early = bot.maybe_auto_upgrade_top5(now_dt=real_dt(2026, 12, 2, 15, 29, 0))
            self.assertFalse(ran_early)

            # After 15:32 -> MUST call run_find_top5 with client=bot.api and reload watchlist_picks cleanly
            upgraded_payload = {
                "scanned_at": "2026-12-02 15:32:10",
                "candidates": [{"code": "104620", "name": "노랑풍선", "score": 82.5}],
            }

            def _fake_find_top5(**kwargs):
                self.assertIs(kwargs.get("client"), api)
                with open(wl_path, "w", encoding="utf-8") as wf:
                    json.dump(upgraded_payload, wf, ensure_ascii=False)
                return upgraded_payload

            with patch("execution.find_top5_volatile_stocks.run_find_top5", side_effect=_fake_find_top5) as mock_scan:
                ran_ok = bot.maybe_auto_upgrade_top5(now_dt=real_dt(2026, 12, 2, 15, 33, 0))
                self.assertTrue(ran_ok)
                self.assertEqual(mock_scan.call_count, 1)
                self.assertIn("104620", bot.watchlist_picks)
                self.assertNotIn("999999", bot.watchlist_picks)
                # Calling again same day -> must NOT duplicate
                ran_again = bot.maybe_auto_upgrade_top5(now_dt=real_dt(2026, 12, 2, 16, 10, 0))
                self.assertFalse(ran_again)
                self.assertEqual(mock_scan.call_count, 1)
        finally:
            if os.path.exists(wl_path):
                os.unlink(wl_path)

    def test_08_aftermarket_retry_ws_routing_and_nonblocking_upgrade(self):
        import asyncio
        import importlib
        import time
        from datetime import datetime as real_dt
        from unittest.mock import AsyncMock

        kc_mod = importlib.import_module("kiwoom_client")
        ws_mod = importlib.import_module("websocket_client")

        # 1) Unfilled sell retry in AFTER session must submit limit order ("00"), not market ("03")
        api = _MockKiwoomApi()
        api.holdings["104620"] = {"name": "노랑풍선", "qty": 1, "buy_price": 4800.0, "current_price": 4830.0}
        api.get_unexecuted_orders = lambda: [{"stock_code": "104620", "order_no": "S9001", "unfilled_qty": 1}]
        cancelled = []
        api.cancel_order = lambda ord_no, code, qty: cancelled.append((ord_no, code, qty))

        with patch("execution.trading_bot_holdings_only.RealAPIAdapter", return_value=api):
            bot = SafeHoldingsThemeGateBot(
                is_real=True,
                dry_run=False,
                condition_name="",
                enable_ws=False,
                fixed_qty=2,
                auto_top5_upgrade=True,
            )

        bot.pending_sell_orders["104620"] = {
            "order_no": "S9001",
            "qty": 1,
            "price": 4830.0,
            "timestamp": time.time() - 12.0,
        }
        with patch("execution.trading_bot_holdings_only.get_market_session", return_value=(True, "통합 애프터마켓(16:00~20:00)", "AFTER")):
            bot.refresh_holdings()

        self.assertEqual(cancelled, [("S9001", "104620", 1)])
        self.assertEqual(len(api.sell_orders), 1)
        self.assertEqual(api.sell_orders[0]["order_type"], "00")

        # 2) Auto upgrade must defer while an active position is open, and run once flat
        strat = bot.strategies["104620"] = ThemeGate60mStrategy(fixed_qty=2)
        strat.position.state = StrategyState.FIRST_BUY_DONE
        strat.position.entry_mode = "1M_TEMA5_20_GATE_HIGH"
        strat.position.total_qty = 1
        bot.pending_sell_orders.clear()

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump({"scanned_at": "2026-12-01 15:35:00", "candidates": [{"code": "999999", "name": "구종목", "score": 50.0}]}, tf)
            wl_path = tf.name
        bot.watchlist_file = wl_path
        try:
            with patch("execution.find_top5_volatile_stocks.run_find_top5") as mock_scan:
                self.assertFalse(bot.maybe_auto_upgrade_top5(now_dt=real_dt(2026, 12, 2, 16, 10, 0)))
                self.assertEqual(mock_scan.call_count, 0)

                strat.position.state = StrategyState.IDLE
                strat.position.total_qty = 0
                strat.position.entry_mode = ""
                mock_scan.return_value = {
                    "scanned_at": "2026-12-02 16:10:05",
                    "candidates": [{"code": "104620", "name": "노랑풍선", "score": 82.6}],
                }
                self.assertTrue(bot.maybe_auto_upgrade_top5(now_dt=real_dt(2026, 12, 2, 16, 10, 5)))
                self.assertEqual(mock_scan.call_count, 1)
        finally:
            if os.path.exists(wl_path):
                os.unlink(wl_path)

        # 3) KiwoomWebSocketClient AFTER vs NXT 0B+0D & focus 0D subscription
        ws = ws_mod.KiwoomWebSocketClient("", lambda *a: None, lambda *a: None, token_manager=object())
        ws.send_message = AsyncMock()
        asyncio.run(ws.sync_top10_stream(["104620", "002240"], exchange_hint="AFTER"))
        sent_after = ws.send_message.call_args[0][0]
        self.assertEqual(sent_after["data"][0]["item"], ["104620", "002240", "104620_NX", "002240_NX"])

        asyncio.run(ws.subscribe_focus_orderbook("104620", exchange_hint="AFTER"))
        sent_ob = ws.send_message.call_args[0][0]
        self.assertEqual(sent_ob["data"][0]["item"], ["104620", "104620_NX"])

        # 4) is_nxt_enabled must not cache False on transient None/failure
        rc = kc_mod.KiwoomRealClient.__new__(kc_mod.KiwoomRealClient)
        rc._nxt_enable_cache = {}
        class _StubInfoApi:
            def __init__(self):
                self.calls = 0
            def stock_information_inquiry_request_ka10100(self, stock_code):
                self.calls += 1
                return None if self.calls == 1 else {"return_code": 0, "nxtEnable": "Y"}
        rc.stock_info_api = _StubInfoApi()
        self.assertFalse(rc.is_nxt_enabled("002240"))
        self.assertNotIn("002240", rc._nxt_enable_cache)
        self.assertTrue(rc.is_nxt_enabled("002240"))
        self.assertTrue(rc._nxt_enable_cache.get("002240"))

    def test_09_launchers_crlf_and_cli_no_condition(self):
        """Launchers use pure-ASCII safe wrappers and trading_bot_holdings_only accepts --no-condition."""
        import subprocess
        from execution.launch_bot import build_bot_command

        top5_cmd = build_bot_command("top5")
        self.assertIn("--no-condition", top5_cmd)
        self.assertTrue(any("top5_volatile_watchlist.json" in p for p in top5_cmd))

        cond_cmd = build_bot_command("condition")
        self.assertIn("--condition", cond_cmd)

        for bat_name in ("holdings_bot_top5.bat", "holdings_bot.bat"):
            bat_path = os.path.join(PROJECT_ROOT, bat_name)
            self.assertTrue(os.path.exists(bat_path), msg=f"Missing launcher: {bat_name}")
            with open(bat_path, "rb") as bf:
                raw = bf.read()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), msg=f"{bat_name} must not have UTF-8 BOM")
            self.assertTrue(raw.decode("ascii"), msg=f"{bat_name} must remain pure ASCII")

        py_exe = sys.executable
        bot_script = os.path.join(PROJECT_ROOT, "execution", "trading_bot_holdings_only.py")

        # CLI must accept --no-condition, empty --condition, and bare --condition safely
        for args_tail in (["--no-condition", "--help"], ["--condition", "", "--help"], ["--condition", "--help"]):
            res = subprocess.run(
                [py_exe, "-X", "utf8", bot_script, *args_tail],
                cwd=PROJECT_ROOT,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr.decode("utf-8", errors="replace"))

        if sys.platform.startswith("win"):
            for bat_name in ("holdings_bot_top5.bat", "holdings_bot.bat"):
                bat_path = os.path.join(PROJECT_ROOT, bat_name)
                res = subprocess.run(
                    ["cmd.exe", "/d", "/c", bat_path, "--help"],
                    cwd=PROJECT_ROOT,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=20,
                )
                stdout = res.stdout.decode("utf-8", errors="replace")
                stderr = res.stderr.decode("utf-8", errors="replace")
                self.assertEqual(res.returncode, 0, msg=f"{bat_name} failed: stdout={stdout}\nstderr={stderr}")
                self.assertIn("--no-condition", stdout)

    def test_10_unified_sma40_120_loss_stop_and_no_youtube_remnants(self):
        # 1) Loss exit on SMA 40-120 Dead Cross triggers STOP_LOSS with 100% qty
        row_60m, df_daily = _dummy_60m_and_daily()
        strat = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=2)

        def _row(c, s5, s40, s60, s120, rsi=55.0, gc1_120=False, dc40_120=False):
            return {
                "open": c, "high": c * 1.002, "low": c * 0.998, "close": c,
                "sma1": float(c), "sma5": s5, "sma20": (s5 + s40) / 2.0, "sma40": s40, "sma60": s60, "sma120": s120,
                "tema5": c, "tema20": c, "tema60": s40, "tema120": s120,
                "theme_gate_high": 9980.0, "theme_seryek": 10600.0, "theme_gijun": 10800.0,
                "rsi14": rsi,
                "is_sma120_lt_40_60": (s120 > 0 and s120 < s60 and s120 < s40),
                "is_sma1_120_bull": (c > s120),
                "is_sma1_120_gc": gc1_120,
                "bars_since_sma1_120_gc": 0.0 if gc1_120 else np.nan,
                "is_sma5_120_bull": (s5 > s120),
                "is_sma40_120_bull": (s40 > s120),
                "is_sma40_120_dc": dc40_120,
                "is_sma40_120_dead": (dc40_120 or s40 < s120),
            }

        bars = [_row(9960, 9970, 10060, 10050, 10000, rsi=52.0) for _ in range(19)]
        bars.append(_row(10080, 9985, 10070, 10055, 10000, rsi=60.0, gc1_120=True))
        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            o1 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10080.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o1)
            self.assertEqual(o1.action, "BUY_1")
            b_inf = _row(10120, 9990, 10080, 10060, 10010, rsi=62.0)
            b_inf["theme_gijun"] = 10180.0
            b_inf["is_gijun_peak"] = True
            bars.append(b_inf)
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10120.0, df_1m=_patched_indicators_df(bars)))
            bars.append(_row(9950, 9980, 10005, 10020, 10030, rsi=43.0, dc40_120=True))
            bars.append(_row(9940, 9960, 9995, 10015, 10030, rsi=41.0))
            o_sl = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9940.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o_sl)
            self.assertEqual(o_sl.action, "STOP_LOSS")
            self.assertEqual(o_sl.qty, 1)
            self.assertIn("SMA 40-120", o_sl.reason)

        # 2) Verify requirements.txt & .gitignore no longer carry YouTube/Shorts/video tooling
        with open(os.path.join(PROJECT_ROOT, "requirements.txt"), encoding="utf-8") as rf:
            req_text = rf.read().lower()
        for dead_pkg in ("moviepy", "imageio", "opencv-python", "google-api-python-client", "google-auth-oauthlib"):
            self.assertNotIn(dead_pkg, req_text)
        with open(os.path.join(PROJECT_ROOT, ".gitignore"), encoding="utf-8") as gf:
            gi_text = gf.read().lower()
        self.assertNotIn("*.mp4", gi_text)
        self.assertNotIn("*.glb", gi_text)

    def test_11_shakeout_immunity_hysteresis_and_emergency_crash_protection(self):
        row_60m, df_daily = _dummy_60m_and_daily()

        def _row(c, s5, s40, s60, s120, rsi=55.0, gc1_120=False, dc40_120=False, o=None):
            return {
                "open": o if o is not None else c,
                "high": c * 1.003,
                "low": c * 0.997,
                "close": c,
                "sma1": float(c),
                "sma5": s5,
                "sma20": (s5 + s40) / 2.0,
                "sma40": s40,
                "sma60": s60,
                "sma120": s120,
                "tema5": c,
                "tema20": c,
                "tema60": s40,
                "tema120": s120,
                "theme_gate_high": c * 0.99,
                "theme_seryek": c * 1.04,
                "theme_gijun": c * 1.06,
                "rsi14": rsi,
                "is_sma120_lt_40_60": (s120 > 0 and s120 < s60 and s120 < s40),
                "is_sma1_120_bull": (c > s120),
                "is_sma1_120_gc": gc1_120,
                "bars_since_sma1_120_gc": 0.0 if gc1_120 else np.nan,
                "is_sma5_120_bull": (s5 > s120),
                "is_sma40_120_bull": (s40 > s120),
                "is_sma40_120_dc": dc40_120,
                "is_sma40_120_dead": (dc40_120 or s40 < s120),
                "atr14_pct": 0.60,
            }

        # 1) Reject 0.00% 1-120 boundary & price <= SMA 120
        strat0 = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=2)
        base0 = [_row(9960, 9970, 10060, 10050, 10000, rsi=52.0) for _ in range(19)]
        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            b_zero_gap = base0 + [_row(10000, 9980, 10060, 10050, 10000, rsi=55.0, gc1_120=True)]
            self.assertIsNone(strat0.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10000.0, df_1m=_patched_indicators_df(b_zero_gap)))
            b_below_120 = base0 + [_row(9980, 9970, 10060, 10050, 10000, rsi=54.0, gc1_120=True)]
            self.assertIsNone(strat0.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9980.0, df_1m=_patched_indicators_df(b_below_120)))

        # 2) Sub-hysteresis 1원 (-0.025%) live intra-bar SMA40-120 flicker must NOT panic sell & holds through +1.4%->+0.25% & -1.9% shakeout dips
        strat = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=2)
        bars = [_row(3950, 3955, 3985, 3980, 3960, rsi=52.0) for _ in range(19)]
        bars.append(_row(4000, 3960, 3985, 3980, 3965, rsi=60.0, gc1_120=True))  # 1>120 under 120<60,40 -> BUY_1
        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            o1 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=4000.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o1)
            self.assertEqual(o1.action, "BUY_1")

            # Live intra-bar 1원 (-0.025% < 0.036% hyst_ratio) flicker must hold even across 3 cycles!
            bars_1won = bars + [_row(3995, 3962, 3969, 3972, 3970, rsi=49.0, dc40_120=True)]
            for _ in range(3):
                o_whipsaw = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=3995.0, df_1m=_patched_indicators_df(bars_1won))
                self.assertIsNone(o_whipsaw, "Sub-hysteresis intra-bar SMA40-120 flicker must NEVER panic sell")

            # +1.4% rally (4056, s5=s120 holds FIRST_BUY_DONE), then 5>120 (4010, s5=3980>3972) triggers BUY_2 -> FULL_POSITION
            bars.append(_row(4056, 3970, 3995, 3990, 3970, rsi=65.0))
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=4056.0, df_1m=_patched_indicators_df(bars)))
            bars.append(_row(4010, 3980, 3992, 3988, 3972, rsi=53.0))
            o2_t11 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=4010.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o2_t11)
            self.assertEqual(o2_t11.action, "BUY_2")

            # After FULL_POSITION: +1.4% rally -> +0.25% dip -> -1.9% dip while SMA40 > SMA120 -> MUST HOLD (no early BEP / -1.5% shakeout!)
            bars.append(_row(4062, 3990, 3996, 3991, 3973, rsi=66.0))
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=4062.0, df_1m=_patched_indicators_df(bars)))
            bars.append(_row(4015, 3985, 3993, 3989, 3973, rsi=52.0))
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=4015.0, df_1m=_patched_indicators_df(bars)))
            bars.append(_row(3928, 3960, 3985, 3982, 3972, rsi=44.0))
            self.assertIsNone(strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=3928.0, df_1m=_patched_indicators_df(bars)))

            # 3) Emergency catastrophe crash (-3.1% <= -3.0%) triggers emergency STOP_LOSS even before slow SMA40 crosses 120
            bars.append(_row(3875, 3930, 3980, 3978, 3972, rsi=34.0))
            o_crash = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=3875.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o_crash)
            self.assertEqual(o_crash.action, "STOP_LOSS")
            self.assertIn("비상 급락 방어", o_crash.reason)

    def test_12_entry_strength_gate_anti_rechase_alpha_and_account_loss_limit(self):
        import time as _t
        from datetime import time as _dtime
        from types import SimpleNamespace

        api = _MockKiwoomApi()
        row_60m, df_daily = _dummy_60m_and_daily()
        with patch("execution.trading_bot_holdings_only.RealAPIAdapter", return_value=api):
            bot = SafeHoldingsThemeGateBot(
                is_real=True, dry_run=False, condition_name="", enable_ws=False, fixed_qty=2
            )
        bot.enforce_entry_strength_gate = True
        bot.stock_name_cache["005930"] = "삼성전자"
        strat = bot.strategies["005930"] = ThemeGate60mStrategy(fixed_qty=2)
        order_b1 = SimpleNamespace(action="BUY_1", price=10200.0, qty=1, reason="test")
        order_b2 = SimpleNamespace(action="BUY_2", price=10300.0, qty=1, reason="test")
        liq = {"today_val_eok": 300.0, "prev_day_val_eok": 200.0, "t120_today_bars": 20}

        with patch.object(bot, "evaluate_liquidity_activity", return_value=(True, "OK")):
            # 1) CLV_WARMUP blocked outside first 60s, allowed only at 09:00:20 with net_buy_3m > 0
            st_warmup_bad = {"source": "CLV_WARMUP", "rvp_60s": 140.0, "rvp_180s": 120.0, "net_buy_3m": 50_000_000.0, "close_pos_5m": 0.8}
            ok_late, _ = bot._validate_entry_gates("005930", "삼성전자", order_b1, 10200.0, "NORMAL_BULL", "NORMAL_BULL", 3.0, 2.0, _dtime(9, 15, 0), "KRX", True, strat, df_daily, api.df_60m, api.df_120t, liq, st_warmup_bad)
            self.assertFalse(ok_late)
            ok_early, _ = bot._validate_entry_gates("005930", "삼성전자", order_b1, 10200.0, "NORMAL_BULL", "NORMAL_BULL", 3.0, 2.0, _dtime(9, 0, 20), "KRX", True, strat, df_daily, api.df_60m, api.df_120t, liq, st_warmup_bad)
            self.assertTrue(ok_early)

            # 2) Weak net_buy_3m (< 3천만) or weak RVP60 (< 115%) blocked even LIVE_WS
            st_weak = {"source": "LIVE_WS", "rvp_60s": 110.0, "rvp_180s": 110.0, "net_buy_3m": 15_000_000.0, "close_pos_5m": 0.75}
            ok_weak, _ = bot._validate_entry_gates("005930", "삼성전자", order_b1, 10200.0, "NORMAL_BULL", "NORMAL_BULL", 3.0, 2.0, _dtime(9, 15, 0), "KRX", True, strat, df_daily, api.df_60m, api.df_120t, liq, st_weak)
            self.assertFalse(ok_weak)

            # 3) day_alpha < 0 (-4.0%p V-turnaround) ALLOWED for BUY_1 when live strength passes, BLOCKED for BUY_2 if < -2.0%p
            st_strong = {"source": "LIVE_WS", "rvp_60s": 145.0, "rvp_180s": 120.0, "net_buy_3m": 80_000_000.0, "close_pos_5m": 0.80}
            ok_neg_b1, _ = bot._validate_entry_gates("005930", "삼성전자", order_b1, 10200.0, "NORMAL_BULL", "NORMAL_BULL", 1.5, -4.0, _dtime(9, 15, 0), "KRX", True, strat, df_daily, api.df_60m, api.df_120t, liq, st_strong)
            self.assertTrue(ok_neg_b1, "V-turnaround BUY_1 must still be allowed even when day_alpha < 0")
            ok_neg_b2, _ = bot._validate_entry_gates("005930", "삼성전자", order_b2, 10300.0, "NORMAL_BULL", "NORMAL_BULL", 1.5, -4.0, _dtime(9, 15, 0), "KRX", True, strat, df_daily, api.df_60m, api.df_120t, liq, st_strong)
            self.assertFalse(ok_neg_b2)

            # 4) 15s unfilled cancel triggers 60s canceled_buy_guard against chasing higher limit (5440 -> 5490)
            api.unexec = [{"stock_code": "005930", "order_no": "B777", "unfilled_qty": 1}]
            bot.pending_buy_orders["005930"] = {
                "order_no": "B777", "action": "BUY_1", "qty": 1, "price": 5440.0,
                "timestamp": _t.time() - 20.0, "prev_pos": PositionTracker(), "prev_cash": 10_000_000.0, "order": None,
            }
            bot._check_and_cleanup_unfilled_orders({})
            api.unexec = []
            ok_rechase, _ = bot._validate_entry_gates("005930", "삼성전자", order_b1, 5490.0, "NORMAL_BULL", "NORMAL_BULL", 3.0, 2.0, _dtime(9, 15, 0), "KRX", True, strat, df_daily, api.df_60m, api.df_120t, liq, st_strong)
            self.assertFalse(ok_rechase, "Must block chasing above canceled limit price for 60s")

            # 5) Account-level daily realized loss <= -2.5% blocks all entries across watchlist
            bot.canceled_buy_guard.clear()
            bot.account_realized_pnl_pct_today = -2.6
            ok_acc_limit, _ = bot._validate_entry_gates("005930", "삼성전자", order_b1, 10200.0, "NORMAL_BULL", "NORMAL_BULL", 3.0, 2.0, _dtime(9, 15, 0), "KRX", True, strat, df_daily, api.df_60m, api.df_120t, liq, st_strong)
            self.assertFalse(ok_acc_limit, "Account daily realized PnL <= -2.5% circuit breaker must block entries")

    def test_13_screener_wall_rejection_tv5_floor_and_intraday_refresh(self):
        d_rows = [
            {"date": f"202611{i+1:02d}", "open": 8000.0 + i * 120.0, "high": (8000.0 + i * 120.0) * 1.10, "low": (8000.0 + i * 120.0) * 0.96, "close": (8000.0 + i * 120.0) * 1.07, "volume": 2_500_000.0}
            for i in range(25)
        ]
        df_daily = pd.DataFrame(d_rows)
        base = [10000 - i * 4 for i in range(60)]
        wave1 = [9760 + i * 28 for i in range(40)]
        pullback = [10840 - i * 14 for i in range(30)]
        surge = [10420 + i * 32 for i in range(50)]
        df_1m = _make_1m_bars_from_closes(base + wave1 + pullback + surge)
        p0 = float(df_1m["close"].iloc[-1])

        # 1) Reject 5d avg turnover < 30 eok even when 1-day supply spikes > 100 eok
        d_low_tv5 = df_daily.copy()
        d_low_tv5.loc[d_low_tv5.index[:-1], "volume"] = 1_000.0
        res_tv5 = score_1m_volatility_candidate("999010", d_low_tv5, df_1m, current_price=p0, quote_meta={"day_ret_pct": 8.0, "supply_eok": 150.0, "sel_bid": 100})
        self.assertFalse(res_tv5["passed"])
        self.assertEqual(res_tv5["reason"], "low_liquidity_lt_100eok")

        # 2) Reject bull_cloud_share < 0.35 unconditionally
        ind_mock = calculate_1m_tema_indicators(df_1m, current_price=p0)
        ind_mock["is_yellow_cloud"] = False
        ind_mock.iloc[-5:, ind_mock.columns.get_loc("is_yellow_cloud")] = True
        with patch("execution.find_top5_volatile_stocks.calculate_1m_tema_indicators", return_value=ind_mock):
            res_cloud = score_1m_volatility_candidate("999011", df_daily, df_1m, current_price=p0, quote_meta={"day_ret_pct": 6.0, "supply_eok": 200.0, "sel_bid": 100})
        self.assertFalse(res_cloud["passed"])
        self.assertEqual(res_cloud["reason"], "1m_bearish_dump")

        # 3) Reject trapped_below_gijun_wall when 기준선 is > 3.5% overhead
        ind_wall = calculate_1m_tema_indicators(df_1m, current_price=p0)
        ind_wall["is_yellow_cloud"] = True
        ind_wall["theme_gijun"] = p0 * 1.06
        ind_wall["theme_seryek"] = p0 * 1.02
        with patch("execution.find_top5_volatile_stocks.calculate_1m_tema_indicators", return_value=ind_wall):
            res_wall = score_1m_volatility_candidate("999012", df_daily, df_1m, current_price=p0, quote_meta={"day_ret_pct": 6.0, "supply_eok": 200.0, "sel_bid": 100})
        self.assertFalse(res_wall["passed"])
        self.assertEqual(res_wall["reason"], "trapped_below_gijun_wall")

        # 4) refresh_intraday_top5 evicts dead-turnover stock at 10:00 while preserving protected holdings
        class _StubClient:
            def __init__(self):
                class _StockApi:
                    @staticmethod
                    def watchlist_stock_information_request_ka10095(stock_code):
                        return {
                            "return_code": 0,
                            "atn_stk_infr": [
                                {"stk_cd": "003350", "stk_nm": "한국화장품제조", "cur_prc": "15000", "open_pric": "14900", "high_pric": "15100", "low_pric": "14800", "trde_qty": "1000", "trde_prica": "150", "flu_rt": "1.0", "sel_bid": "100"},
                                {"stk_cd": "014910", "stk_nm": "세명전기", "cur_prc": "8000", "open_pric": "8000", "high_pric": "8050", "low_pric": "7950", "trde_qty": "50000", "trde_prica": "400", "flu_rt": "0.5", "sel_bid": "100"},
                            ],
                        }
                class _RC:
                    stock_info_api = _StockApi()
                self.real_client = _RC()
            @staticmethod
            def get_1m_candles(cc, limit=240):
                return df_1m

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump({
                "candidates": [
                    {"code": "003350", "name": "한국화장품제조", "tv5_eok": 120.0, "score": 80.0},
                    {"code": "014910", "name": "세명전기", "tv5_eok": 200.0, "score": 78.0},
                ]
            }, tf, ensure_ascii=False)
            wl_path = tf.name
        try:
            with (
                patch("execution.find_top5_volatile_stocks.collect_market_stocks", return_value={}),
                patch("execution.find_top5_volatile_stocks._collect_multi_source_seeds", return_value=({}, {})),
            ):
                ref = refresh_intraday_top5(
                    watchlist_path=wl_path, protected_codes={"003350"}, top_n=5,
                    client=_StubClient(), mark_label="10:00", now_dt=datetime(2026, 12, 3, 10, 0, 5),
                )
            self.assertTrue(ref["changed"])
            self.assertEqual(ref["evicted"], ["014910"])
            self.assertIn("003350", ref["payload"]["codes"])
            self.assertNotIn("014910", ref["payload"]["codes"])
        finally:
            for ext in ("", ".csv"):
                p_rm = os.path.splitext(wl_path)[0] + ".csv" if ext else wl_path
                if os.path.exists(p_rm):
                    os.unlink(p_rm)

    def test_14_futures_regime_502_preservation_and_kiwoom_timeout_retry(self):
        import importlib

        adapter_mod = importlib.import_module("real_api_adapter")
        kc_mod = importlib.import_module("kiwoom_client")

        # 1) Futures regime preserves prior valid CAUTION_DEFENSE when API raises HTTP 502 instead of caching 0.00% NORMAL_BULL
        adapter = adapter_mod.RealAPIAdapter.__new__(adapter_mod.RealAPIAdapter)
        call_state = {"calls": 0}
        class _StubFutStockApi:
            @staticmethod
            def basic_stock_information_request_ka10001(stock_code):
                call_state["calls"] += 1
                if call_state["calls"] <= 4:
                    if stock_code in ("069500", "229200"):
                        return {"flu_rt": "-1.15", "cur_prc": "10000", "open_pric": "10100", "high_pric": "10120"}
                    return {"flu_rt": "1.15", "cur_prc": "10000", "open_pric": "9900", "high_pric": "10020"}
                raise RuntimeError("API Error (HTTP 502): Bad Gateway")
        class _StubRC:
            stock_info_api = _StubFutStockApi()
        adapter.real_client = _StubRC()
        with patch.object(adapter_mod, "datetime") as mock_adt:
            mock_adt.now.return_value = datetime(2026, 12, 3, 10, 0, 0)
            r1 = adapter.get_futures_market_regime(cache_ttl=25.0)
            self.assertEqual(r1["KOSPI"]["regime"], "CAUTION_DEFENSE")
            self.assertTrue(r1["KOSPI"]["fetch_ok"])

            # Expire cache TTL and trigger 502 error -> must preserve CAUTION_DEFENSE!
            adapter._futures_regime_ts -= 30.0
            r2 = adapter.get_futures_market_regime(cache_ttl=25.0)
            self.assertEqual(r2["KOSPI"]["regime"], "CAUTION_DEFENSE")
            self.assertTrue(r2["KOSPI"].get("stale_preserved"))

        # 2) KiwoomRealClient._install_api_instance_patch enforces 6.0s timeout & retries read APIs once on 502 (never order_api)
        class _DummyApi:
            def __init__(self, url, fail_once=True):
                self.resource_url = url
                self.calls = 0
                self.fail_once = fail_once
                self.last_kwargs = {}
            def _execute_request(self, method, resource_url=None, **kwargs):
                self.calls += 1
                self.last_kwargs = dict(kwargs)
                if self.fail_once and self.calls == 1:
                    raise RuntimeError("API Error (HTTP 502): Bad Gateway")
                return {"return_code": 0}

        stk_api = _DummyApi("/api/dostk/stkinfo", fail_once=True)
        ord_api = _DummyApi("/api/dostk/ordr", fail_once=True)

        with (
            patch.object(kc_mod, "_enforce_kiwoom_rate_limit"),
            patch.object(kc_mod.config, "KIWOOM_ACCOUNT_NUM", "12345678", create=True),
        ):
            kc_mod.KiwoomRealClient._install_api_instance_patch(stk_api, is_account=False)
            kc_mod.KiwoomRealClient._install_api_instance_patch(ord_api, is_account=False)

            res_info = stk_api._execute_request("POST", json={"stk_cd": "005930"})
            self.assertEqual(res_info["return_code"], 0)
            self.assertEqual(stk_api.calls, 2, "Read API must retry once on transient HTTP 502")
            self.assertEqual(stk_api.last_kwargs.get("timeout"), 6.0)

            with self.assertRaises(RuntimeError):
                ord_api._execute_request("POST", json={"stk_cd": "005930"})
            self.assertEqual(ord_api.calls, 1, "Order API must NEVER double-retry POST inside _execute_request")
            self.assertEqual(ord_api.last_kwargs.get("timeout"), 6.0)

    def test_15_hts_5day_overlap_and_4bar_defense_selector_and_10_cap(self):
        from execution.find_hts_overlap_defense_stocks import (
            evaluate_4bar_defense_setup,
            filter_hts_recent_overlap,
            run_hts_overlap_defense_scan,
        )

        # 1) Recent 5 trading-day groups overlap ranking (5 > 4 > 3 > 2, exclude 1-only and 6th+ old group)
        groups_meta = [
            {"name": "12-02", "codes": ["111111", "222222", "333333", "666666"]},
            {"name": "11-30", "codes": ["111111", "222222", "333333", "444444"]},
            {"name": "11-27", "codes": ["111111", "222222", "444444", "555555"]},
            {"name": "11-26", "codes": ["111111", "222222", "555555"]},
            {"name": "11-24", "codes": ["111111"]},
            {"name": "11-23", "codes": ["666666", "444444"]},  # 6th group -> ignored!
        ]
        st1, gnames = filter_hts_recent_overlap(groups_meta, lookback_days=5, min_overlap=2)
        self.assertEqual(gnames, ["12-02", "11-30", "11-27", "11-26", "11-24"])
        codes_order = [r["code"] for r in st1]
        self.assertEqual(codes_order[0], "111111")  # 5 overlap
        self.assertEqual(codes_order[1], "222222")  # 4 overlap
        self.assertNotIn("666666", codes_order)     # only 1 in recent 5 days

        # 2) 4-bar defense rule (settled -4 bar bullish + subsequent 3 closed days >= max(open, mid))
        def _daily_df(bars):
            return pd.DataFrame(bars)

        now_intra = datetime(2026, 12, 3, 13, 30, 0)
        # Anchor (11-27): open=10000, high=11000, low=9800, close=10800 -> mid=10400, defense=10400
        # Live today (12-03) included as unclosed last bar -> settled[-4] is 11-27!
        ok_bars = [
            {"date": "20261126", "open": 9500, "high": 10000, "low": 9400, "close": 9900, "volume": 100000},
            {"date": "20261127", "open": 10000, "high": 11000, "low": 9800, "close": 10800, "volume": 500000},
            {"date": "20261130", "open": 10700, "high": 10900, "low": 10300, "close": 10500, "volume": 200000},
            {"date": "20261201", "open": 10500, "high": 10750, "low": 10350, "close": 10420, "volume": 180000},
            {"date": "20261202", "open": 10420, "high": 10800, "low": 10380, "close": 10650, "volume": 220000},
            {"date": "20261203", "open": 10650, "high": 10750, "low": 10500, "close": 10700, "volume": 120000},
        ]
        r_ok = evaluate_4bar_defense_setup(_daily_df(ok_bars), current_price=10700.0, now_dt=now_intra)
        self.assertTrue(r_ok["passed"], f"Expected 3d defense above mid(10400) to pass, got {r_ok}")
        self.assertEqual(r_ok["anchor_date"], "20261127")
        self.assertEqual(r_ok["defense_line"], 10400.0)

        # Break midpoint on day 2 (12-01 close=10350 < mid 10400, even though > open 10000) -> MUST REJECT!
        broke_mid_bars = [dict(x) for x in ok_bars]
        broke_mid_bars[3]["close"] = 10350
        r_mid = evaluate_4bar_defense_setup(_daily_df(broke_mid_bars), current_price=10700.0, now_dt=now_intra)
        self.assertFalse(r_mid["passed"])
        self.assertEqual(r_mid["reason"], "broke_4bar_midpoint")

        # Bearish 4bar anchor -> MUST REJECT!
        bear_anchor_bars = [dict(x) for x in ok_bars]
        bear_anchor_bars[1]["open"] = 10900
        bear_anchor_bars[1]["close"] = 10500
        r_bear = evaluate_4bar_defense_setup(_daily_df(bear_anchor_bars), current_price=10700.0, now_dt=now_intra)
        self.assertFalse(r_bear["passed"])
        self.assertEqual(r_bear["reason"], "4bar_anchor_not_bullish")

        # Break open when long lower tail has open > mid -> MUST REJECT!
        tail_anchor_bars = [dict(x) for x in ok_bars]
        tail_anchor_bars[1] = {"date": "20261127", "open": 10500, "high": 10900, "low": 9500, "close": 10850, "volume": 500000}
        tail_anchor_bars[3]["close"] = 10400  # > mid(10200), < open(10500)
        r_open = evaluate_4bar_defense_setup(_daily_df(tail_anchor_bars), current_price=10700.0, now_dt=now_intra)
        self.assertFalse(r_open["passed"])
        self.assertEqual(r_open["reason"], "broke_4bar_open")

        # 3) SafeHoldingsThemeGateBot._reload_watchlist accepts up to 10 picks (not truncated to 5)
        api = _MockKiwoomApi()
        ten_cands = [{"code": f"10000{i}", "name": f"방어주{i}", "score": 80.0 - i, "target_tag": f"🎯HTS{5 - (i // 2)}중첩"} for i in range(8)]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump({"source": "hts_5d_overlap_4bar_defense", "candidates": ten_cands}, tf, ensure_ascii=False)
            wl_path = tf.name
        try:
            with patch("execution.trading_bot_holdings_only.RealAPIAdapter", return_value=api):
                bot = SafeHoldingsThemeGateBot(
                    is_real=True, dry_run=False, condition_name="", enable_ws=False, fixed_qty=2, watchlist_file=wl_path
                )
            self.assertEqual(len(bot.watchlist_picks), 8, "Bot must monitor all 5~10 defense watchlist picks without 5-stock truncation")
            # Ensure intraday Top5 refresh does not clobber hts_5d_overlap_4bar_defense watchlist
            self.assertFalse(bot.maybe_intraday_refresh_top5(now_dt=datetime(2026, 12, 3, 10, 0, 5)))
        finally:
            if os.path.exists(wl_path):
                os.unlink(wl_path)

        # 4) End-to-end run_hts_overlap_defense_scan dry_run ranks overlap count first and excludes broken stocks
        class _StubDefenseClient:
            last_holdings_fetch_ok = True
            @staticmethod
            def get_account_holdings():
                return {"999999": {"qty": 1}}
            @staticmethod
            def get_daily_candles(code):
                if code == "222222":
                    return _daily_df(broke_mid_bars)
                return _daily_df(ok_bars)
            @staticmethod
            def get_1m_candles(code, limit=300):
                return _make_1m_bars_from_closes([10650.0 + i * 2 for i in range(120)])

        mock_stocks = {
            "111111": {"code": "111111", "name": "강한중첩주", "market": "KOSDAQ"},
            "222222": {"code": "222222", "name": "중심선이탈주", "market": "KOSDAQ"},
            "333333": {"code": "333333", "name": "이중첩방어주", "market": "KOSPI"},
        }
        with (
            patch("execution.find_hts_overlap_defense_stocks.load_hts_portfolio_groups", return_value=(groups_meta, {})),
            patch("execution.find_hts_overlap_defense_stocks.collect_market_stocks", return_value=mock_stocks),
            patch("execution.find_hts_overlap_defense_stocks._fetch_ka10095_quotes", return_value={
                "111111": {"name": "강한중첩주", "close": 10700.0, "day_ret_pct": 1.0, "supply_eok": 120.0},
                "222222": {"name": "중심선이탈주", "close": 10700.0, "day_ret_pct": 1.0, "supply_eok": 200.0},
                "333333": {"name": "이중첩방어주", "close": 10700.0, "day_ret_pct": 1.0, "supply_eok": 100.0},
            }),
        ):
            payload = run_hts_overlap_defense_scan(
                top_n=10, dry_run=True, client=_StubDefenseClient(), now_dt=now_intra
            )
        self.assertEqual(payload["source"], "hts_5d_overlap_4bar_defense")
        cand_codes = [c["code"] for c in payload["candidates"]]
        self.assertEqual(cand_codes, ["111111", "333333"])
        self.assertNotIn("222222", cand_codes)

    def test_16_manual_pinned_5stock_watchlist_allows_base_marker_and_protects_1share(self):
        api = _MockKiwoomApi()
        pinned_stocks = [
            ("006340", "대원전선", 11690.0),
            ("003350", "한국화장품제조", 15000.0),
            ("007660", "이수페타시스", 84700.0),
            ("020120", "키다리스튜디오", 3685.0),
            ("100790", "미래에셋벤처투자", 21500.0),
        ]
        # User already holds 1 scouting share of all 5 stocks
        api.holdings = {
            c: {"name": nm, "qty": 1, "buy_price": px, "current_price": px}
            for c, nm, px in pinned_stocks
        }
        row_60m, df_daily = _dummy_60m_and_daily()
        api.df_60m = pd.DataFrame(
            [
                {"open": 11500, "high": 11750, "low": 11450, "close": 11680, "volume": 200000, "datetime": "20261203150000"}
                for _ in range(30)
            ]
        )
        api.df_daily = df_daily
        api.df_120t = _make_1m_bars_from_closes([11680.0] * 30)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(
                {
                    "source": "manual_user_watchlist",
                    "pinned": True,
                    "candidates": [
                        {
                            "code": c,
                            "name": nm,
                            "score": 100.0 - i,
                            "allow_base_marker_entry": True,
                            "pinned": True,
                            "target_tag": f"🎯지정#{i+1}(20-120)",
                        }
                        for i, (c, nm, _) in enumerate(pinned_stocks)
                    ],
                },
                tf,
                ensure_ascii=False,
            )
            wl_path = tf.name

        try:
            with patch("execution.trading_bot_holdings_only.RealAPIAdapter", return_value=api):
                bot = SafeHoldingsThemeGateBot(
                    is_real=True,
                    dry_run=False,
                    condition_name="",
                    enable_ws=False,
                    fixed_qty=2,
                    watchlist_file=wl_path,
                    auto_top5_upgrade=False,
                )

            self.assertEqual(list(bot.watchlist_picks.keys()), [c for c, _, _ in pinned_stocks])
            for c, _, _ in pinned_stocks:
                self.assertTrue(bot.watchlist_picks[c].get("allow_base_marker_entry"))

            # Pinned manual watchlist must NOT be overwritten by intraday or post-close auto-upgrades
            self.assertFalse(bot.maybe_intraday_refresh_top5(now_dt=datetime(2026, 12, 3, 10, 0, 5)))
            self.assertFalse(bot.maybe_auto_upgrade_top5(now_dt=datetime(2026, 12, 3, 15, 35, 0)))

            def _row_by_code(code, base_px, step):
                return {
                    "open": base_px, "high": base_px * 1.003, "low": base_px * 0.997, "close": base_px,
                    "sma1": float(base_px), "sma5": base_px * 0.996, "sma20": base_px * 1.002,
                    "sma40": base_px * 1.006, "sma60": base_px * 1.004, "sma120": base_px * 1.001,
                    "tema5": base_px, "tema20": base_px * 0.995, "tema60": base_px * 0.997, "tema120": base_px * 0.999,
                    "theme_gate_high": base_px * 0.992, "theme_seryek": base_px * 1.03, "theme_gijun": base_px * 1.05,
                    "rsi14": 54.0,
                    "is_sma120_lt_40_60": True, "is_sma1_120_bull": False, "is_sma1_120_gc": False,
                    "bars_since_sma1_120_gc": np.nan, "is_sma5_120_bull": False,
                    "is_sma40_120_bull": True, "is_sma40_120_dc": False, "is_sma40_120_dead": False,
                }

            # Build per-code 1m feeds: 006340 triggers fresh 1>120 under SMA 120<60,40 while others stay below SMA 120
            bars_006340 = [_row_by_code("006340", 11600, i) for i in range(19)]
            bars_006340.append({
                "open": 11610, "high": 11720, "low": 11600, "close": 11700,
                "sma1": 11700.0, "sma5": 11610.0, "sma20": 11660.0, "sma40": 11700.0, "sma60": 11680.0, "sma120": 11630.0,
                "tema5": 11680, "tema20": 11660, "tema60": 11645, "tema120": 11640,
                "theme_gate_high": 11600, "theme_seryek": 11900, "theme_gijun": 12100, "rsi14": 60.0,
                "is_sma120_lt_40_60": True, "is_sma1_120_bull": True, "is_sma1_120_gc": True,
                "bars_since_sma1_120_gc": 0.0, "is_sma5_120_bull": False,
                "is_sma40_120_bull": True, "is_sma40_120_dc": False, "is_sma40_120_dead": False,
            })

            other_bars = [_row_by_code("OTHER", 10000, i) for i in range(20)]
            api.get_1m_candles = lambda code, limit=2400: _patched_indicators_df(bars_006340 if code == "006340" else other_bars)

            mock_60m_calc = pd.DataFrame([row_60m] * 30)
            mock_daily_calc = df_daily.copy()
            mock_daily_calc["daily_dead_cross"] = False
            mock_daily_calc["daily_trend_bull"] = True

            with (
                patch("execution.trading_bot_holdings_only.get_market_session", return_value=(True, "KRX정규장", "KRX")),
                patch("execution.trading_bot_holdings_only.calculate_all_60m_indicators", return_value=mock_60m_calc),
                patch("execution.trading_bot_holdings_only.calculate_daily_tema_deadcross", return_value=mock_daily_calc),
                patch("execution.trading_bot_holdings_only.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()),
                patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()),
                patch.object(bot, "evaluate_liquidity_activity", return_value=(True, "OK")),
            ):
                # Cycle 1: 006340 buys BUY_1 (1 share) despite pre-existing 1-share marker -> holdings qty becomes 2
                api.df_120t = _make_1m_bars_from_closes([11700.0] * 30)
                bot.run_cycle()
                self.assertEqual(bot.base_holdings_qty.get("006340"), 1)
                self.assertEqual(len(api.buy_orders), 1)
                self.assertEqual(api.buy_orders[0]["code"], "006340")
                self.assertEqual(api.buy_orders[0]["qty"], 1)
                self.assertEqual(api.holdings["006340"]["qty"], 2)

                # Cycle 2: BUY_2 when 5 > 120 (SMA5 11680 > SMA120 11640) + 기준선 변곡 -> total holdings qty = 3 (1 base + 2 bot)
                bars_006340.append({
                    "open": 11700, "high": 11820, "low": 11690, "close": 11790,
                    "sma1": 11790.0, "sma5": 11680.0, "sma20": 11690.0, "sma40": 11720.0, "sma60": 11695.0, "sma120": 11640.0,
                    "tema5": 11820, "tema20": 11760, "tema60": 11690, "tema120": 11650,
                    "theme_gate_high": 11600, "theme_seryek": 11900, "theme_gijun": 11820, "is_gijun_peak": True, "rsi14": 62.0,
                    "is_sma120_lt_40_60": True, "is_sma1_120_bull": True, "is_sma1_120_gc": False,
                    "bars_since_sma1_120_gc": 1.0, "is_sma5_120_bull": True,
                    "is_sma40_120_bull": True, "is_sma40_120_dc": False, "is_sma40_120_dead": False,
                })
                api.df_120t = _make_1m_bars_from_closes([11790.0] * 30)
                bot._m1_cache.clear()
                bot._last_account_refresh_time = 0.0
                bot.run_cycle()
                self.assertEqual(len(api.buy_orders), 2)
                self.assertEqual(api.buy_orders[1]["qty"], 1)
                self.assertEqual(api.holdings["006340"]["qty"], 3)

                # Cycle 3: Confirmed SMA 40-120 DC exits ONLY the 2 bot shares, leaving the 1 base share intact!
                bars_006340.append({
                    "open": 11790, "high": 11790, "low": 11600, "close": 11630,
                    "sma1": 11630.0, "sma5": 11660.0, "sma20": 11665.0, "sma40": 11650.0, "sma60": 11680.0, "sma120": 11670.0,
                    "tema5": 11640, "tema20": 11670, "tema60": 11660, "tema120": 11710,
                    "theme_gate_high": 11600, "theme_seryek": 11900, "theme_gijun": 11820, "rsi14": 44.0,
                    "is_sma120_lt_40_60": False, "is_sma1_120_bull": False, "is_sma1_120_gc": False,
                    "bars_since_sma1_120_gc": np.nan, "is_sma5_120_bull": False,
                    "is_sma40_120_bull": False, "is_sma40_120_dc": True, "is_sma40_120_dead": True,
                })
                bars_006340.append({
                    "open": 11630, "high": 11650, "low": 11580, "close": 11600,
                    "sma1": 11600.0, "sma5": 11630.0, "sma20": 11640.0, "sma40": 11640.0, "sma60": 11670.0, "sma120": 11675.0,
                    "tema5": 11620, "tema20": 11650, "tema60": 11640, "tema120": 11710,
                    "theme_gate_high": 11600, "theme_seryek": 11900, "theme_gijun": 11820, "rsi14": 42.0,
                    "is_sma120_lt_40_60": False, "is_sma1_120_bull": False, "is_sma1_120_gc": False,
                    "bars_since_sma1_120_gc": np.nan, "is_sma5_120_bull": False,
                    "is_sma40_120_bull": False, "is_sma40_120_dc": False, "is_sma40_120_dead": True,
                })
                api.df_120t = _make_1m_bars_from_closes([11600.0] * 30)
                bot._m1_cache.clear()
                bot._last_account_refresh_time = 0.0
                bot.run_cycle()
                self.assertEqual(len(api.sell_orders), 1)
                self.assertEqual(api.sell_orders[0]["qty"], 2, "Must sell ONLY the 2 bot shares and preserve 1 base share")
                self.assertEqual(api.holdings["006340"]["qty"], 1, "Pre-existing 1-share scouting marker must remain untouched")
        finally:
            if os.path.exists(wl_path):
                os.unlink(wl_path)

    def test_17_hybrid_tema60_lower_gs_partial_tp_and_pre_inflection_2pct_buffer(self):
        row_60m, df_daily = _dummy_60m_and_daily()

        def _row(
            c, s5, s40, s60, s120, t60, gj, sr, rsi=56.0,
            gc1_120=False, dc40_120=False, gj_peak=False, sr_cross=False,
        ):
            return {
                "open": c, "high": c * 1.002, "low": c * 0.998, "close": c,
                "sma1": float(c), "sma5": s5, "sma20": (s5 + s40) / 2.0, "sma40": s40, "sma60": s60, "sma120": s120,
                "tema5": c, "tema20": c, "tema60": t60, "tema120": s120,
                "theme_gate_high": 9980.0, "theme_gijun": gj, "theme_seryek": sr,
                "is_gijun_peak": gj_peak, "seryek_cross_up": sr_cross,
                "rsi14": rsi,
                "is_sma120_lt_40_60": (s120 > 0 and s120 < s60 and s120 < s40),
                "is_sma1_120_bull": (c > s120),
                "is_sma1_120_gc": gc1_120,
                "bars_since_sma1_120_gc": 0.0 if gc1_120 else (1.0 if c > s120 else np.nan),
                "is_sma5_120_bull": (s5 > s120),
                "is_sma40_120_bull": (s40 > s120),
                "is_sma40_120_dc": dc40_120,
                "is_sma40_120_dead": (dc40_120 or s40 < s120),
                "atr14_pct": 0.40,
            }

        # 0) Bottom-confirmation filter: block when TEMA60 <= max(theme_gate, theme_gate_high), trigger BUY_1 once TEMA60 breaks above both
        strat_btm = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=2)
        b_btm = [_row(9960, 9970, 10070, 10050, 10000, 9990, 10300.0, 10400.0) for _ in range(19)]
        for idx in range(len(b_btm)):
            b_btm[idx]["theme_gate_high"] = 10025.0
        # Bar 19: 1 > 120 crosses, but TEMA60(10,005) still <= gate_high(10,025) -> MUST BLOCK falling knife
        b_wait_t60 = dict(_row(10040, 9985, 10075, 10055, 10000, 10005, 10300.0, 10400.0, gc1_120=True))
        b_wait_t60["theme_gate_high"] = 10025.0
        b_btm.append(b_wait_t60)
        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            self.assertIsNone(
                strat_btm.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10040.0, df_1m=_patched_indicators_df(b_btm)),
                "BUY_1 must wait while TEMA60 is still below 급등관문·고가돌파선",
            )
            # Later (even 4 bars past 1>120 GC): TEMA60 turns up cleanly across gate_high(10,025) -> fires BUY_1!
            b_btm_ok = dict(_row(10070, 10000, 10080, 10060, 10005, 10045, 10300.0, 10400.0, gc1_120=False))
            b_btm_ok["bars_since_sma1_120_gc"] = 4.0
            b_btm_ok["theme_gate_high"] = 10025.0
            b_btm.append(b_btm_ok)
            o_btm = strat_btm.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10070.0, df_1m=_patched_indicators_df(b_btm))
            self.assertIsNotNone(o_btm, "Delayed TEMA60 > gate/gate_high cross should trigger BUY_1")
            self.assertEqual(o_btm.action, "BUY_1")
            self.assertIn("관문·고가", o_btm.reason)

        # 1) Pre-inflection -2% buffer: even if SMA40 < SMA120 at -1.39%, holds until <= -2.00%
        strat_pre = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=2)
        b_pre = [_row(9960, 9970, 10070, 10050, 10000, 9990, 10300.0, 10400.0) for _ in range(19)]
        b_pre.append(_row(10040, 9985, 10075, 10055, 10000, 10010, 10300.0, 10400.0, gc1_120=True))
        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            self.assertEqual(
                strat_pre.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10040.0, df_1m=_patched_indicators_df(b_pre)).action,
                "BUY_1",
            )
            self.assertFalse(strat_pre.position.gs_inflection_seen)
            # -1.39% pullback with early SMA40 < SMA120 before any 기준·세력선 inflection -> HOLDS inside -2% buffer
            b_pre.append(_row(9900, 9940, 9990, 10030, 10010, 9920, 10300.0, 10400.0, dc40_120=True))
            self.assertIsNone(strat_pre.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9900.0, df_1m=_patched_indicators_df(b_pre)))
            b_pre.append(_row(9890, 9930, 9985, 10025, 10010, 9910, 10300.0, 10400.0))
            self.assertIsNone(
                strat_pre.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9890.0, df_1m=_patched_indicators_df(b_pre)),
                "Before 기준선/세력선 inflection, losses inside -2% buffer must hold even if SMA40 < SMA120",
            )
            # Breaching -2.00% (-2.19% @ 9820) triggers STOP_LOSS cleanly
            b_pre.append(_row(9820, 9900, 9975, 10020, 10010, 9850, 10300.0, 10400.0))
            o_buf = strat_pre.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9820.0, df_1m=_patched_indicators_df(b_pre))
            self.assertIsNotNone(o_buf)
            self.assertEqual(o_buf.action, "STOP_LOSS")
            self.assertIn("여유구간", o_buf.reason)

        # 2) Post-inflection hybrid exit end-to-end via bot.run_cycle():
        #    BUY_1 (1주) -> BUY_2 (1주) -> TEMA60 < min(기준선, 세력선) => 50% PARTIAL_TAKE_PROFIT (1주)
        #    -> remaining 1주 rides until SMA 40-120 DC => final TAKE_PROFIT (1주)
        api = _MockKiwoomApi()
        api.df_60m = pd.DataFrame(
            [{"open": 9900, "high": 10100, "low": 9850, "close": 10050, "volume": 200000, "datetime": "20261202100000"} for _ in range(30)]
        )
        api.df_daily = df_daily
        api.df_120t = _make_1m_bars_from_closes([10040.0] * 30)
        with patch("execution.trading_bot_holdings_only.RealAPIAdapter", return_value=api):
            bot = SafeHoldingsThemeGateBot(
                is_real=True, dry_run=False, condition_name="Traiding,traiding", enable_ws=False, min_overlap=2, fixed_qty=2, min_cond_stay_sec=0.0, auto_top5_upgrade=False
            )
        bot.stock_name_cache["005930"] = "삼성전자"
        bot._on_condition_insert("005930", "Traiding")
        bot._on_condition_insert("005930", "traiding")

        bars = [_row(9960, 9970, 10070, 10050, 10000, 9990, 10300.0, 10400.0) for _ in range(19)]
        bars.append(_row(10040, 9985, 10075, 10055, 10000, 10010, 10300.0, 10400.0, gc1_120=True))

        mock_60m_calc = pd.DataFrame([row_60m] * 30)
        mock_daily_calc = df_daily.copy()
        mock_daily_calc["daily_dead_cross"] = False
        mock_daily_calc["daily_trend_bull"] = True

        with (
            patch("execution.trading_bot_holdings_only.get_market_session", return_value=(True, "KRX정규장", "KRX")),
            patch("execution.trading_bot_holdings_only.calculate_all_60m_indicators", return_value=mock_60m_calc),
            patch("execution.trading_bot_holdings_only.calculate_daily_tema_deadcross", return_value=mock_daily_calc),
            patch("execution.trading_bot_holdings_only.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()),
            patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()),
            patch.object(bot, "evaluate_liquidity_activity", return_value=(True, "OK")),
        ):
            def _sync(b):
                api.df_1m = _patched_indicators_df(b)
                api.df_120t = _make_1m_bars_from_closes([float(b[-1]["close"])] * 30)
                bot._m1_cache.clear()
                bot._last_account_refresh_time = 0.0

            # BUY_1 (1주 @ 10,040)
            _sync(bars)
            bot.run_cycle()
            self.assertEqual(len(api.buy_orders), 1)

            # BUY_2 (1주 @ 10,080 -> avg 10,060, 2주)
            bars.append(_row(10080, 10030, 10080, 10060, 10005, 10050, 10300.0, 10400.0))
            _sync(bars)
            bot.run_cycle()
            self.assertEqual(len(api.buy_orders), 2)
            self.assertEqual(api.holdings["005930"]["qty"], 2)

            # Rally + inflection: 기준선=10,200 (gj_peak=True), 세력선=10,240 (sr_cross=True), TEMA60=10,260 >= lower_gs(10,200) -> holds & arms
            bars.append(_row(10300, 10180, 10100, 10080, 10010, 10260, 10200.0, 10240.0, rsi=66.0, gj_peak=True, sr_cross=True))
            _sync(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 0)
            self.assertTrue(bot.strategies["005930"].position.gs_inflection_seen)
            self.assertTrue(bot.strategies["005930"].position.t60_above_gs_armed)

            # TEMA60 dips under higher 세력선(10,240) to 10,210, still > lower 기준선(10,200) -> MUST STILL HOLD 2 shares
            bars.append(_row(10230, 10210, 10120, 10090, 10020, 10210, 10200.0, 10240.0, rsi=60.0))
            _sync(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 0)

            # Confirmed TEMA60 < min(10,200, 10,240) = 10,200 while profitable (+0.99%) and SMA40(10,120) > SMA120(10,025) -> 50% PARTIAL_TAKE_PROFIT (1주)!
            bars.append(_row(10180, 10190, 10125, 10095, 10022, 10180, 10200.0, 10240.0, rsi=55.0))
            bars.append(_row(10160, 10170, 10120, 10095, 10025, 10165, 10200.0, 10240.0, rsi=52.0))
            _sync(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 1)
            self.assertEqual(api.sell_orders[0]["qty"], 1, "Must sell 50% (1 of 2 shares) on TEMA60 < min(기준선, 세력선)")
            self.assertEqual(api.holdings["005930"]["qty"], 1)
            st_rem = bot.strategies["005930"].position
            self.assertEqual(st_rem.state, StrategyState.REENTRY_HOLDING)
            self.assertTrue(st_rem.partial_tp_done)
            self.assertEqual(st_rem.total_qty, 1)

            # Residual 1주 holds while TEMA60 < 10,200 and SMA40 > SMA120
            bars.append(_row(10150, 10140, 10110, 10090, 10028, 10120, 10200.0, 10240.0, rsi=50.0))
            _sync(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 1)

            # Final SMA 40-120 Dead Cross -> liquidates remaining 1주!
            bars.append(_row(10120, 10110, 10015, 10040, 10030, 10080, 10200.0, 10240.0, rsi=46.0, dc40_120=True))
            bars.append(_row(10100, 10090, 10005, 10035, 10030, 10060, 10200.0, 10240.0, rsi=44.0))
            _sync(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 2)
            self.assertEqual(api.sell_orders[1]["qty"], 1)
            self.assertNotIn("005930", api.holdings)
            self.assertEqual(bot.strategies["005930"].position.state, StrategyState.PROFIT_TAKEN)


if __name__ == "__main__":
    unittest.main(verbosity=2)
