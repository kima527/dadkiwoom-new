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
from execution.strategy import ThemeGate60mStrategy, StrategyState
from execution.trading_bot_holdings_only import SafeHoldingsThemeGateBot
from execution.find_top5_volatile_stocks import score_1m_volatility_candidate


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
    if "sma5" not in df.columns:
        df["sma5"] = df["close"]
    if "sma20" not in df.columns:
        df["sma20"] = df["close"] * 0.995
    if "sma40" not in df.columns:
        df["sma40"] = df["close"] * 0.99
    if "sma60" not in df.columns:
        df["sma60"] = df["close"] * 0.985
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
            "is_tema5_20_bull",
            "is_sma20_40_60_aligned",
            "is_tema5_60_bull",
            "is_tema5_60_dc",
            "is_tema5_60_dead",
            "is_gate_high_breakout",
        ):
            self.assertIn(col, calc.columns, f"Missing column {col}")

        last_rsi = float(calc["rsi14"].iloc[-1])
        self.assertGreater(last_rsi, 70.0, f"Expected late surge RSI14 > 70, got {last_rsi}")
        self.assertTrue(bool(calc["is_sma20_40_60_aligned"].iloc[-1]))
        self.assertTrue(bool(calc["is_tema5_60_bull"].iloc[-1]))
        self.assertTrue(pd.notna(calc["theme_gate_high"].iloc[-1]))
        self.assertTrue(pd.notna(calc["theme_seryek"].iloc[-1]))
        self.assertGreater(float(calc["theme_seryek"].iloc[-1]), 0.0)

        # Verify TEMA 5-60 dead-cross triggers on sharp reversal
        drop_bars = [surge[-1] - i * 120 for i in range(1, 20)]
        calc_drop = calculate_1m_tema_indicators(_make_1m_bars_from_closes(closes + drop_bars))
        self.assertTrue(bool(calc_drop["is_tema5_60_dead"].iloc[-1]))
        self.assertTrue(bool(calc_drop["is_tema5_60_dc"].any()))

        # Verify RSI bounds edge cases
        flat_rsi = calculate_rsi(pd.Series([1000.0] * 30))
        self.assertAlmostEqual(float(flat_rsi.iloc[-1]), 50.0, places=4)
        up_rsi = calculate_rsi(pd.Series([1000.0 + i for i in range(30)]))
        self.assertAlmostEqual(float(up_rsi.iloc[-1]), 100.0, places=4)

    def test_02_lifecycle_sma20_40_60_gate_high_50_rsi70_50_and_tema5_60_dc_exit(self):
        row_60m, df_daily = _dummy_60m_and_daily()
        strat = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=2)

        def _row(
            c, o, h, l, t5, t20, t60, t120, gh, sr, gj, rsi,
            gc5=False, rsi_cu=False, dc5_60=False, s20=None, s40=None, s60=None,
        ):
            return {
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "sma20": s20 if s20 is not None else c * 0.995,
                "sma40": s40 if s40 is not None else c * 0.990,
                "sma60": s60 if s60 is not None else c * 0.985,
                "tema5": t5,
                "tema20": t20,
                "tema60": t60,
                "tema120": t120,
                "theme_gate_high": gh,
                "theme_seryek": sr,
                "theme_gijun": gj,
                "rsi14": rsi,
                "gate_cross_up": gc5,
                "is_gate_high_breakout": (c > gh),
                "is_rsi70_cross_up": rsi_cu,
                "is_rsi_above_70": (rsi >= 70.0),
                "is_tema5_60_bull": (t5 > t60),
                "is_tema5_60_dc": dc5_60,
                "is_tema5_60_dead": (dc5_60 or t5 < t60),
                "is_tema60_120_gc": False,
                "is_tema60_120_dc": False,
                "bars_since_tema60_120_gc": 10.0,
            }

        # 20 warmup bars ending at bar 19: TEMA5 > TEMA20 crossed at bar 18 (gate_high = 10200), price still <= 10200 -> NO BUY
        bars = [_row(10000, 9980, 10020, 9960, 9950, 9980, 9950, 9900, 10200, 10400, 10800, 52.0) for _ in range(18)]
        bars.append(_row(10150, 10020, 10200, 10000, 10060, 10020, 9980, 9920, 10200, 10400, 10800, 58.0, gc5=True))
        bars.append(_row(10180, 10150, 10190, 10140, 10100, 10040, 10000, 9930, 10200, 10400, 10800, 61.0))

        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            df_pre = _patched_indicators_df(bars)
            o0 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10180.0, df_1m=df_pre)
            self.assertIsNone(o0, "Must not buy before breaking theme_gate_high (10200)")
            self.assertEqual(strat.position.state, StrategyState.IDLE)

            # Breaks 급등관문고가선 (10250 > 10200) WITHOUT SMA 20 > 40 > 60 alignment -> MUST NOT BUY
            unaligned_bars = bars + [
                _row(10250, 10180, 10260, 10170, 10160, 10080, 10030, 9950, 10200, 10400, 10800, 65.0, s20=10100, s40=10130, s60=10050)
            ]
            o_unaligned = strat.evaluate_bar(
                row_60m, False, True, df_daily=df_daily, current_price=10250.0, df_1m=_patched_indicators_df(unaligned_bars)
            )
            self.assertIsNone(o_unaligned, "BUY_1 must be blocked when SMA 20 > 40 > 60 is not satisfied")
            self.assertEqual(strat.position.state, StrategyState.IDLE)

            # Bar 20: close breaks 급등관문고가선 (10250 > 10200) WITH SMA 20 > 40 > 60 -> BUY_1 50% (1 share)
            bars.append(_row(10250, 10180, 10260, 10170, 10160, 10080, 10030, 9950, 10200, 10400, 10800, 65.0))
            df_b1 = _patched_indicators_df(bars)
            o1 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10250.0, df_1m=df_b1)
            self.assertIsNotNone(o1)
            self.assertEqual(o1.action, "BUY_1")
            self.assertEqual(o1.qty, 1)
            self.assertIn("SMA20", o1.reason)
            self.assertEqual(strat.position.state, StrategyState.FIRST_BUY_DONE)
            self.assertEqual(strat.position.entry_mode, "1M_TEMA5_20_GATE_HIGH")

            # RSI > 70 while sma40 <= sma60 -> BUY_2 MUST BE BLOCKED
            unaligned_b2 = bars + [
                _row(10320, 10250, 10340, 10240, 10230, 10120, 10060, 9980, 10200, 10400, 10800, 72.5, rsi_cu=True, s20=10250, s40=10100, s60=10140)
            ]
            o2_blocked = strat.evaluate_bar(
                row_60m, False, True, df_daily=df_daily, current_price=10320.0, df_1m=_patched_indicators_df(unaligned_b2)
            )
            self.assertIsNone(o2_blocked, "BUY_2 must be blocked when SMA 40 <= SMA 60")
            self.assertEqual(strat.position.state, StrategyState.FIRST_BUY_DONE)

            # Bar 21: RSI jumps to 72.5 (> 70) WITH SMA 20 > 40 > 60 -> BUY_2 50% (remaining 1 share)
            bars.append(_row(10320, 10250, 10340, 10240, 10230, 10120, 10060, 9980, 10200, 10400, 10800, 72.5, rsi_cu=True))
            df_b2 = _patched_indicators_df(bars)
            o2 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10320.0, df_1m=df_b2)
            self.assertIsNotNone(o2)
            self.assertEqual(o2.action, "BUY_2")
            self.assertEqual(o2.qty, 1)
            self.assertEqual(strat.position.total_qty, 2)
            self.assertEqual(strat.position.state, StrategyState.FULL_POSITION)
            self.assertTrue(strat.position.rsi_buy2_done)

            # Bar 22: Breaks 세력선 & 기준선 (10850 >= 10800) with TEMA 5 > TEMA 60 -> NO partial exit (unified hold!)
            bars.append(_row(10850, 10550, 10880, 10540, 10620, 10360, 10200, 10050, 10200, 10400, 10800, 81.0))
            df_gj = _patched_indicators_df(bars)
            o_hold1 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10850.0, df_1m=df_gj)
            self.assertIsNone(o_hold1, "Must hold 100% across 기준선 when TEMA 5 >= TEMA 60")
            self.assertEqual(strat.position.total_qty, 2)
            self.assertEqual(strat.position.state, StrategyState.FULL_POSITION)

            # Bar 23: Pullback below 세력선/기준선 while TEMA 5 >= TEMA 60 (10260 >= 10230) -> STILL HOLDS
            bars.append(_row(10300, 10850, 10850, 10290, 10260, 10250, 10230, 10240, 10200, 10400, 10800, 51.0))
            df_hold2 = _patched_indicators_df(bars)
            o_hold2 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10300.0, df_1m=df_hold2)
            self.assertIsNone(o_hold2, "Must not sell before 1m TEMA 5-60 DC")
            self.assertEqual(strat.position.total_qty, 2)

            # Bar 24: Unified Sell TEMA 5-60 Dead Cross (10180 < 10220) -> 100% EXIT (2 shares)
            bars.append(_row(10180, 10300, 10320, 10160, 10180, 10240, 10220, 10210, 10200, 10400, 10800, 44.0, dc5_60=True))
            df_dc = _patched_indicators_df(bars)
            o_exit = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10180.0, df_1m=df_dc)
            self.assertIsNotNone(o_exit)
            self.assertEqual(o_exit.action, "STOP_LOSS")
            self.assertIn("TEMA 5-60", o_exit.reason)
            self.assertEqual(o_exit.qty, 2)
            self.assertEqual(strat.position.total_qty, 0)
            self.assertEqual(strat.position.state, StrategyState.PROFIT_TAKEN)

            # Bar 25: Same 5-20 GC wave key must NOT immediately re-enter while PROFIT_TAKEN
            bars.append(_row(10260, 10180, 10280, 10170, 10250, 10210, 10190, 10150, 10200, 10400, 10800, 58.0))
            df_re = _patched_indicators_df(bars)
            o_re = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10260.0, df_1m=df_re)
            self.assertIsNone(o_re, "Must not re-buy inside same finished 5-20 GC wave")

    def test_03_unified_tema5_60_dc_exits_100_percent_in_profit_and_loss(self):
        row_60m, df_daily = _dummy_60m_and_daily()
        strat = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=0)  # capital-based 50% sizing

        def _row(c, o, h, l, t5, t20, t60, t120, gh, sr, gj, rsi, gc5=False, rsi_cu=False, dc5_60=False):
            return {
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "tema5": t5,
                "tema20": t20,
                "tema60": t60,
                "tema120": t120,
                "theme_gate_high": gh,
                "theme_seryek": sr,
                "theme_gijun": gj,
                "rsi14": rsi,
                "gate_cross_up": gc5,
                "is_tema5_60_bull": (t5 > t60),
                "is_tema5_60_dc": dc5_60,
                "is_tema5_60_dead": (dc5_60 or t5 < t60),
                "is_tema60_120_dc": False,
            }

        bars = [_row(10000, 9990, 10020, 9980, 9970, 9990, 9960, 9900, 10100, 10300, 10800, 52.0) for _ in range(18)]
        bars.append(_row(10080, 10010, 10100, 10000, 10040, 10010, 9980, 9920, 10100, 10300, 10800, 56.0, gc5=True))
        bars.append(_row(10090, 10080, 10100, 10070, 10070, 10025, 9995, 9930, 10100, 10300, 10800, 59.0))
        # Break gate_high -> BUY_1 50% of 10,000,000 (~5,000,000 / 10150 = 492 shares)
        bars.append(_row(10150, 10090, 10160, 10080, 10110, 10045, 10010, 9940, 10100, 10300, 10800, 64.0))
        # RSI > 70 -> BUY_2 remaining ~50%
        bars.append(_row(10450, 10150, 10460, 10140, 10260, 10110, 10050, 9960, 10100, 10300, 10800, 73.0, rsi_cu=True))

        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            o1 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10150.0, df_1m=_patched_indicators_df(bars[:-1]))
            self.assertEqual(o1.action, "BUY_1")
            expected_q1 = int((10_000_000 * 0.50) // 10150.0)
            self.assertEqual(o1.qty, expected_q1)

            o2 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10450.0, df_1m=_patched_indicators_df(bars))
            self.assertEqual(o2.action, "BUY_2")
            full_qty = strat.position.total_qty

            # Dips below 기준선 (10800) & 세력선 (10300 -> 10270) while TEMA5 >= TEMA60 -> HOLDS
            bars.append(_row(10670, 10740, 10760, 10660, 10400, 10350, 10180, 10040, 10100, 10300, 10800, 66.0))
            o_hold = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10670.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNone(o_hold, "Unified sell must hold above TEMA 5-60 even on 기준선 rejection")
            self.assertEqual(strat.position.total_qty, full_qty)

            # TEMA 5-60 Dead Cross while in profit (10550 > avg ~10300) -> 100% TAKE_PROFIT
            bars.append(_row(10550, 10670, 10680, 10540, 10200, 10320, 10230, 10060, 10100, 10300, 10800, 48.0, dc5_60=True))
            o_tp = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10550.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o_tp)
            self.assertEqual(o_tp.action, "TAKE_PROFIT")
            self.assertEqual(o_tp.qty, full_qty)
            self.assertIn("TEMA 5-60", o_tp.reason)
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
            )
        bot.stock_name_cache["005930"] = "삼성전자"
        bot._on_condition_insert("005930", "Traiding")
        bot._on_condition_insert("005930", "traiding")

        def _row(c, o, h, l, t5, t20, t60, t120, gh, sr, gj, rsi, gc5=False, rsi_cu=False, dc5_60=False, s20=None, s40=None, s60=None):
            return {
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "sma20": s20 if s20 is not None else c * 0.995,
                "sma40": s40 if s40 is not None else c * 0.990,
                "sma60": s60 if s60 is not None else c * 0.985,
                "tema5": t5,
                "tema20": t20,
                "tema60": t60,
                "tema120": t120,
                "theme_gate_high": gh,
                "theme_seryek": sr,
                "theme_gijun": gj,
                "rsi14": rsi,
                "gate_cross_up": gc5,
                "is_tema5_60_dc": dc5_60,
                "is_tema5_60_dead": (dc5_60 or t5 < t60),
                "is_tema60_120_dc": False,
            }

        bars = [_row(10000, 9980, 10010, 9970, 9960, 9980, 9950, 9900, 10100, 10400, 10800, 52.0) for _ in range(18)]
        bars.append(_row(10080, 10010, 10100, 10000, 10040, 10010, 9980, 9920, 10100, 10400, 10800, 57.0, gc5=True))
        bars.append(_row(10200, 10100, 10220, 10090, 10130, 10050, 10020, 9950, 10100, 10400, 10800, 64.0))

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

            # Cycle 1: BUY_1 (1 share)
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.buy_orders), 1)
            self.assertEqual(api.buy_orders[0]["qty"], 1)
            self.assertEqual(bot.focus_stock_code, "005930")

            # Cycle 2: RSI > 70 -> BUY_2 (1 share) dispatched through run_cycle!
            bars.append(_row(10350, 10200, 10360, 10190, 10250, 10110, 10060, 9980, 10100, 10400, 10800, 73.5, rsi_cu=True))
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.buy_orders), 2, f"Expected BUY_2 to execute via run_cycle, got {api.buy_orders}")
            self.assertEqual(api.buy_orders[1]["qty"], 1)
            self.assertEqual(api.holdings["005930"]["qty"], 2)

            # Cycle 3: Above 세력선 & 기준선 (10850 >= 10800) with TEMA 5 > TEMA 60 -> HOLDS ALL 2 shares
            bars.append(_row(10850, 10350, 10870, 10340, 10550, 10280, 10150, 10020, 10100, 10400, 10800, 80.0))
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 0, "Unified TEMA 5-60 exit must not partial-sell on 기준선")
            self.assertEqual(api.holdings["005930"]["qty"], 2)
            self.assertEqual(bot.strategies["005930"].position.state, StrategyState.FULL_POSITION)

            # Cycle 4: TEMA 5-60 Dead Cross (10120 < 10180) -> Full 2-share exit!
            bars.append(_row(10100, 10400, 10420, 10080, 10120, 10250, 10180, 10140, 10100, 10400, 10800, 42.0, dc5_60=True))
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 1, "Unified TEMA 5-60 DC must liquidate entire position")
            self.assertEqual(api.sell_orders[0]["qty"], 2)
            self.assertNotIn("005930", api.holdings)
            self.assertIsNone(bot.focus_stock_code)

            # Cycle 5: Pending buy early cancel guard triggers when SMA 20 > 40 > 60 breaks
            import time as _t
            cancelled_buys = []
            api.cancel_order = lambda ord_no, code, qty: cancelled_buys.append((ord_no, code, qty))
            api.unexec = [{"stock_code": "005930", "order_no": "B9999", "unfilled_qty": 1}]
            st_chk = bot.strategies["005930"]
            bot.pending_buy_orders["005930"] = {
                "order_no": "B9999",
                "qty": 1,
                "action": "BUY_1",
                "timestamp": _t.time(),
                "order": None,
                "prev_pos": st_chk.position,
                "prev_cash": st_chk.cash,
            }
            bars.append(_row(10280, 10180, 10290, 10170, 10260, 10220, 10180, 10140, 10100, 10400, 10800, 62.0, s20=10150, s40=10180, s60=10120))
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
                )
            self.assertTrue(bot.is_watchlist_mode)
            self.assertEqual(list(bot.watchlist_picks.keys()), ["104620", "003350"])

            def _row(c, o, h, l, t5, t20, t60, t120, gh, sr, gj, rsi, gc5=False, rsi_cu=False, dc60=False):
                return {
                    "open": o, "high": h, "low": l, "close": c,
                    "tema5": t5, "tema20": t20, "tema60": t60, "tema120": t120,
                    "theme_gate_high": gh, "theme_seryek": sr, "theme_gijun": gj,
                    "rsi14": rsi, "gate_cross_up": gc5, "is_tema60_120_dc": dc60,
                }

            bars = [_row(10000, 9980, 10010, 9970, 9960, 9980, 9950, 9900, 10100, 10400, 10800, 52.0) for _ in range(18)]
            bars.append(_row(10080, 10010, 10100, 10000, 10040, 10010, 9980, 9920, 10100, 10400, 10800, 57.0, gc5=True))
            bars.append(_row(10200, 10100, 10220, 10090, 10130, 10050, 10020, 9950, 10100, 10400, 10800, 64.0))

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
                bars.append(_row(10850, 10350, 10870, 10340, 10550, 10280, 10150, 10020, 10100, 10400, 10800, 80.0))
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

    def test_10_unified_tema5_60_loss_stop_and_no_youtube_remnants(self):
        # 1) Loss exit on TEMA 5-60 Dead Cross triggers STOP_LOSS with 100% qty
        row_60m, df_daily = _dummy_60m_and_daily()
        strat = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=2)

        def _row(c, t5, t20, t60, t120, gh, rsi, gc5=False, dc5_60=False):
            return {
                "open": c, "high": c * 1.002, "low": c * 0.998, "close": c,
                "sma20": c * 0.995, "sma40": c * 0.990, "sma60": c * 0.985,
                "tema5": t5, "tema20": t20, "tema60": t60, "tema120": t120,
                "theme_gate_high": gh, "theme_seryek": c * 1.05, "theme_gijun": c * 1.08,
                "rsi14": rsi, "gate_cross_up": gc5,
                "is_tema5_60_bull": (t5 > t60), "is_tema5_60_dc": dc5_60,
                "is_tema5_60_dead": (dc5_60 or t5 < t60),
            }

        bars = [_row(10000, 9960, 9980, 9950, 9900, 10100, 52.0) for _ in range(18)]
        bars.append(_row(10080, 10040, 10010, 9980, 9920, 10100, 57.0, gc5=True))
        bars.append(_row(10200, 10130, 10050, 10020, 9950, 10100, 64.0))
        with patch("execution.strategy.calculate_1m_tema_indicators", side_effect=lambda d, current_price=0: d.copy()):
            o1 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10200.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o1)
            self.assertEqual(o1.action, "BUY_1")
            bars.append(_row(9950, 10010, 10070, 10040, 10000, 10100, 41.0, dc5_60=True))
            o_sl = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=9950.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o_sl)
            self.assertEqual(o_sl.action, "STOP_LOSS")
            self.assertEqual(o_sl.qty, 1)
            self.assertIn("TEMA 5-60", o_sl.reason)

        # 2) Verify requirements.txt & .gitignore no longer carry YouTube/Shorts/video tooling
        with open(os.path.join(PROJECT_ROOT, "requirements.txt"), encoding="utf-8") as rf:
            req_text = rf.read().lower()
        for dead_pkg in ("moviepy", "imageio", "opencv-python", "google-api-python-client", "google-auth-oauthlib"):
            self.assertNotIn(dead_pkg, req_text)
        with open(os.path.join(PROJECT_ROOT, ".gitignore"), encoding="utf-8") as gf:
            gi_text = gf.read().lower()
        self.assertNotIn("*.mp4", gi_text)
        self.assertNotIn("*.glb", gi_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
