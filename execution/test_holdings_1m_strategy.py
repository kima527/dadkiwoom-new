import os
import sys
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
            "is_gate_high_breakout",
        ):
            self.assertIn(col, calc.columns, f"Missing column {col}")

        last_rsi = float(calc["rsi14"].iloc[-1])
        self.assertGreater(last_rsi, 70.0, f"Expected late surge RSI14 > 70, got {last_rsi}")
        self.assertTrue(pd.notna(calc["theme_gate_high"].iloc[-1]))
        self.assertTrue(pd.notna(calc["theme_seryek"].iloc[-1]))
        self.assertGreater(float(calc["theme_seryek"].iloc[-1]), 0.0)

        # Verify RSI bounds edge cases
        flat_rsi = calculate_rsi(pd.Series([1000.0] * 30))
        self.assertAlmostEqual(float(flat_rsi.iloc[-1]), 50.0, places=4)
        up_rsi = calculate_rsi(pd.Series([1000.0 + i for i in range(30)]))
        self.assertAlmostEqual(float(up_rsi.iloc[-1]), 100.0, places=4)

    def test_02_lifecycle_gate_high_50_rsi70_50_seryek_gijun_partial_and_60_120_abs_stop(self):
        row_60m, df_daily = _dummy_60m_and_daily()
        strat = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=2)

        def _row(c, o, h, l, t5, t20, t60, t120, gh, sr, gj, rsi, gc5=False, rsi_cu=False, dc60=False):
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
                "is_gate_high_breakout": (c > gh),
                "is_rsi70_cross_up": rsi_cu,
                "is_rsi_above_70": (rsi >= 70.0),
                "is_tema60_120_gc": False,
                "is_tema60_120_dc": dc60,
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

            # Bar 20: close breaks 급등관문고가선 (10250 > 10200) -> BUY_1 50% (1 share of fixed_qty=2)
            bars.append(_row(10250, 10180, 10260, 10170, 10160, 10080, 10030, 9950, 10200, 10400, 10800, 65.0))
            df_b1 = _patched_indicators_df(bars)
            o1 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10250.0, df_1m=df_b1)
            self.assertIsNotNone(o1)
            self.assertEqual(o1.action, "BUY_1")
            self.assertEqual(o1.qty, 1)
            self.assertEqual(strat.position.state, StrategyState.FIRST_BUY_DONE)
            self.assertEqual(strat.position.entry_mode, "1M_TEMA5_20_GATE_HIGH")

            # Bar 21: RSI jumps to 72.5 (> 70) -> BUY_2 50% (remaining 1 share)
            bars.append(_row(10320, 10250, 10340, 10240, 10230, 10120, 10060, 9980, 10200, 10400, 10800, 72.5, rsi_cu=True))
            df_b2 = _patched_indicators_df(bars)
            o2 = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10320.0, df_1m=df_b2)
            self.assertIsNotNone(o2)
            self.assertEqual(o2.action, "BUY_2")
            self.assertEqual(o2.qty, 1)
            self.assertEqual(strat.position.total_qty, 2)
            self.assertEqual(strat.position.state, StrategyState.FULL_POSITION)
            self.assertTrue(strat.position.rsi_buy2_done)

            # Bar 22: Breaks 세력선 (10400) -> 10550 (below 기준선 10800) -> holds
            bars.append(_row(10550, 10320, 10580, 10310, 10380, 10210, 10120, 10010, 10200, 10400, 10800, 76.0))
            df_sr = _patched_indicators_df(bars)
            o_hold = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10550.0, df_1m=df_sr)
            self.assertIsNone(o_hold)
            self.assertTrue(strat.position.seryek_cleared)

            # Bar 23: Reaches/breaks 기준선 (10850 >= 10800) -> 50% PARTIAL_TAKE_PROFIT (1 share) -> REENTRY_HOLDING
            bars.append(_row(10850, 10550, 10880, 10540, 10620, 10360, 10200, 10050, 10200, 10400, 10800, 81.0))
            df_gj = _patched_indicators_df(bars)
            o_ptp = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10850.0, df_1m=df_gj)
            self.assertIsNotNone(o_ptp)
            self.assertEqual(o_ptp.action, "PARTIAL_TAKE_PROFIT")
            self.assertEqual(o_ptp.qty, 1)
            self.assertEqual(strat.position.total_qty, 1)
            self.assertEqual(strat.position.state, StrategyState.REENTRY_HOLDING)
            self.assertTrue(strat.position.partial_tp_done)

            # Bar 24: Absolute Stop-Loss TEMA 60-120 Dead Cross (10100 < 10150) -> exit remaining 50% (1 share)
            bars.append(_row(10120, 10400, 10420, 10100, 10180, 10280, 10100, 10150, 10200, 10400, 10800, 44.0, dc60=True))
            df_dc = _patched_indicators_df(bars)
            o_exit = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10120.0, df_1m=df_dc)
            self.assertIsNotNone(o_exit)
            self.assertIn(o_exit.action, ("STOP_LOSS", "TAKE_PROFIT"))
            self.assertEqual(o_exit.qty, 1)
            self.assertEqual(strat.position.total_qty, 0)
            self.assertEqual(strat.position.state, StrategyState.PROFIT_TAKEN)

            # Bar 25: Same 5-20 GC wave key must NOT immediately re-enter while PROFIT_TAKEN
            bars.append(_row(10260, 10120, 10280, 10110, 10210, 10190, 10160, 10140, 10200, 10400, 10800, 58.0))
            df_re = _patched_indicators_df(bars)
            o_re = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10260.0, df_1m=df_re)
            self.assertIsNone(o_re, "Must not re-buy inside same finished 5-20 GC wave")

    def test_03_seryek_cleared_then_fails_gijun_sells_100_percent(self):
        row_60m, df_daily = _dummy_60m_and_daily()
        strat = ThemeGate60mStrategy(initial_capital=10_000_000, fixed_qty=0)  # capital-based 50% sizing

        def _row(c, o, h, l, t5, t20, t60, t120, gh, sr, gj, rsi, gc5=False, rsi_cu=False):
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
            self.assertTrue(strat.position.seryek_cleared)
            full_qty = strat.position.total_qty

            # Approach 기준선 (10800 * 0.995 = 10746) via high 10760, close fails & turns down (10670 < open 10740) -> 100% EXIT
            bars.append(_row(10670, 10740, 10760, 10660, 10520, 10350, 10180, 10040, 10100, 10300, 10800, 66.0))
            o_fail = strat.evaluate_bar(row_60m, False, True, df_daily=df_daily, current_price=10670.0, df_1m=_patched_indicators_df(bars))
            self.assertIsNotNone(o_fail)
            self.assertIn(o_fail.action, ("TAKE_PROFIT", "STOP_LOSS"))
            self.assertEqual(o_fail.qty, full_qty)
            self.assertIn("미돌파", o_fail.reason)
            self.assertEqual(strat.position.total_qty, 0)
            self.assertEqual(strat.position.state, StrategyState.PROFIT_TAKEN)

    def test_04_real_bot_run_cycle_handles_buy1_buy2_partial_tp_and_final_1share_exit(self):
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

        def _row(c, o, h, l, t5, t20, t60, t120, gh, sr, gj, rsi, gc5=False, rsi_cu=False, dc60=False):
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
                "is_tema60_120_dc": dc60,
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

            # Cycle 3: 세력선 돌파 -> 기준선 (10850 >= 10800) -> 50% PARTIAL_TAKE_PROFIT (1 share)
            bars.append(_row(10850, 10350, 10870, 10340, 10550, 10280, 10150, 10020, 10100, 10400, 10800, 80.0))
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 1)
            self.assertEqual(api.sell_orders[0]["qty"], 1)
            self.assertEqual(api.holdings["005930"]["qty"], 1)
            self.assertEqual(bot.strategies["005930"].position.state, StrategyState.REENTRY_HOLDING)

            # Cycle 4: TEMA 60-120 Dead Cross -> Final 1 share MUST NOT be blocked by is_scout_one!
            bars.append(_row(10100, 10400, 10420, 10080, 10150, 10250, 10090, 10140, 10100, 10400, 10800, 42.0, dc60=True))
            _sync_market(bars)
            bot.run_cycle()
            self.assertEqual(len(api.sell_orders), 2, "Final 1-share core exit must not be blocked by scouting guard")
            self.assertEqual(api.sell_orders[1]["qty"], 1)
            self.assertNotIn("005930", api.holdings)
            self.assertIsNone(bot.focus_stock_code)


if __name__ == "__main__":
    unittest.main(verbosity=2)
