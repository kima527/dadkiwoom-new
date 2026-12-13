import os
import sys
import unittest
import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from execution.screen_early_uptrend_30m import (
    evaluate_daily_early_uptrend,
    evaluate_intraday_alignment_and_inflow,
)


class TestScreenEarlyUptrend30m(unittest.TestCase):
    def test_daily_early_uptrend_detects_tema_gc_and_gate_high_without_gijun_drop(self):
        # 150봉: 초반 110봉 하락 후 최근 40봉 완만히 반등 -> 최근 10봉 내 TEMA60-120 GC + gate_high 3봉 이상 돌파 + 기준선 미하락
        n = 160
        dates = pd.date_range("2026-04-01", periods=n, freq="B").strftime("%Y%m%d")
        closes = np.concatenate([
            np.linspace(20000, 14000, 100),
            np.linspace(14100, 16000, 20),
            np.linspace(15800, 15200, 10),
            np.linspace(15400, 19200, 30),
        ])
        df = pd.DataFrame({
            "date": dates,
            "open": closes * 0.995,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "volume": np.full(n, 200_000.0),
        })
        res = evaluate_daily_early_uptrend(df, gc_lookback=10, min_above_gh_bars=3)
        self.assertIn("has_gc_10d", res)
        self.assertIn("cnt_above_gh_10d", res)
        self.assertFalse(res["has_gj_down_10d"])
        self.assertGreaterEqual(res["cnt_above_gh_10d"], 3)

    def test_intraday_alignment_and_inflow_surge(self):
        n = 140
        # 139봉까지 완만히 하락 후(이격 음수 -> 0 근처) 마지막 구간에서 6이평 정배열 & 마지막 봉 수급 폭발 양봉
        closes = np.concatenate([
            np.full(40, 10000.0),
            np.linspace(10005, 10300, 99),
            [10500.0],
        ])
        opens = closes * 0.999
        highs = closes * 1.001
        lows = closes * 0.998
        vols = np.full(n, 10_000.0)  # 평시 수급 약 1억
        # 마지막 봉: 강한 양봉(윗꼬리 짧음) + 거래량 250,000주 (~26억 >= 20억 & 직전 2봉 평균의 3배+)
        opens[-1] = 10220.0
        closes[-1] = 10500.0
        highs[-1] = 10520.0
        lows[-1] = 10200.0
        vols[-1] = 250_000.0

        df_30m = pd.DataFrame({
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": vols,
        })
        res = evaluate_intraday_alignment_and_inflow(df_30m)
        self.assertTrue(res["ok"])
        self.assertTrue(res["aligned_now"])
        self.assertTrue(res["disp_ok"])
        self.assertTrue(res["inflow_surge_now"])
        self.assertGreaterEqual(res["inflow_eok_now"], 20.0)
        self.assertEqual(res["inflow_surge_recent30"], 1)


if __name__ == "__main__":
    unittest.main()
