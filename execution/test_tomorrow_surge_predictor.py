# -*- coding: utf-8 -*-
import json
import os
import subprocess
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from execution.tomorrow_surge_predictor import (
    evaluate_daily_surge_features,
    load_stage1_candidates,
    parse_scalp_logs,
    scan_tomorrow_surge_picks,
    score_tomorrow_surge_candidate,
)


def _make_breakout_daily_df(n: int = 160) -> pd.DataFrame:
    dates = pd.date_range("2026-04-01", periods=n, freq="B").strftime("%Y%m%d").tolist()
    # 초반 하락 -> 완만 반등해 5>20>60 기준선·세력선 형성 -> 눌림 -> 마지막 날 거래·수급 폭발 재돌파
    closes = np.concatenate([
        np.linspace(20000, 14000, 60),
        np.linspace(14200, 18000, 45),
        np.linspace(17900, 16200, 30),
        np.linspace(16250, 17400, 24),
        [19200.0],
    ])
    opens = closes * 0.992
    highs = closes * 1.008
    lows = closes * 0.985
    vols = np.full(n, 80_000.0)

    # 마지막 봉: 강한 장대양봉 + 거래량/수급 5배 급증
    opens[-1] = 17500.0
    lows[-1] = 17450.0
    highs[-1] = 19300.0
    closes[-1] = 19200.0
    vols[-1] = 450_000.0

    return pd.DataFrame({
        "date": dates,
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": vols,
    })


class _FakeDailyAPI:
    def __init__(self, dfs):
        self.dfs = dfs

    def get_daily_candles(self, code):
        return self.dfs.get(code, pd.DataFrame())

    def get_stock_name(self, code):
        return f"테스트_{code}"


class TestTomorrowSurgePredictor(unittest.TestCase):
    def test_01_parse_scalp_logs_filters_proxies_and_tracks_multiday(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = os.path.join(tmp, "scalp_120t_20261211.log")
            p2 = os.path.join(tmp, "scalp_120t_20261214.log")
            with open(p1, "w", encoding="utf-8") as fp:
                fp.write("[2026-12-11 09:05:00] [INFO] 🔔 [조건검색 편입] 리노공업(058470) <- 'Traiding' (현재가:51,300원)\n")
            with open(p2, "w", encoding="utf-8") as fp:
                fp.write(
                    "[2026-12-14 09:10:00] [INFO] 🔔 [조건검색 편입] 리노공업(058470) <- 'Traiding' (현재가:51,500원)\n"
                    "[2026-12-14 09:11:00] [INFO] 🛡️ [일봉 봇 격리 제외] 조건검색 편입(190510, Traiding) 차단\n"
                    "[2026-12-14 09:12:00] [INFO] 📊 [실시간 체결강도 Top 5] (감시풀 3종목) "
                    "1.KODEX레버리지(122630 RVP:250% A3s:10 Q:5) | 2.리노공업(058470 RVP:210.5% A3s:22 Q:80)\n"
                    "[2026-12-14 09:13:00] [INFO] 🏆 [조건검색 Top-1 대장주] 리노공업(058470) | 종합점수:310점\n"
                )
            parsed = parse_scalp_logs(log_dir=tmp, target_date="20261214", lookback_days=3)
            self.assertNotIn("122630", parsed)
            self.assertNotIn("190510", parsed)
            self.assertIn("058470", parsed)
            rec = parsed["058470"]
            self.assertEqual(rec["name"], "리노공업")
            self.assertEqual(rec["cond_hits"], 1)
            self.assertEqual(rec["top5_hits"], 1)
            self.assertAlmostEqual(rec["max_rvp"], 210.5)
            self.assertEqual(rec["top1_hits"], 1)
            self.assertEqual(rec["multi_day_cond_days"], 2)

    def test_02_load_stage1_nested_and_top_level_theme_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            s1_path = os.path.join(tmp, "stage1_overnight_catalyst_20261214.json")
            with open(s1_path, "w", encoding="utf-8") as fp:
                json.dump({
                    "target_date": "20261214",
                    "market_regime": {"overall_regime": "STRONG_BULL"},
                    "candidates": [
                        {
                            "code": "058470",
                            "name": "리노공업",
                            "stage1_score": 44.0,
                            "theme_match": {"theme_score": 68.5, "krx_theme_nm": "반도체_후공정"},
                            "sector_rs": {"passed": True, "rs_swing": 7.5},
                        },
                        {
                            "code": "122630",
                            "name": "KODEX 레버리지",
                            "stage1_score": 90.0,
                            "theme_score": 90.0,
                        },
                    ],
                }, fp, ensure_ascii=False)
            loaded = load_stage1_candidates(stage1_dir=tmp, target_date="20261214")
            self.assertTrue(loaded["loaded"])
            self.assertNotIn("122630", loaded["by_code"])
            self.assertAlmostEqual(loaded["by_code"]["058470"]["theme_score"], 68.5)
            self.assertEqual(loaded["by_code"]["058470"]["theme_name"], "반도체_후공정")

    def test_03_evaluate_daily_surge_features_and_scoring(self):
        df_strong = _make_breakout_daily_df()
        feat_s = evaluate_daily_surge_features(df_strong)
        self.assertTrue(feat_s["ok"])
        self.assertTrue(feat_s["supply_bull_full"])
        self.assertGreater(feat_s["tv_ratio"], 2.0)

        sc_strong = score_tomorrow_surge_candidate(
            feat_s,
            stage1_meta={"theme_score": 70.0, "theme_name": "AI반도체", "sector_rs": {"passed": True, "rs_swing": 6.2}, "after_hours": {"flu_rt": 3.5, "ah_tv_eok": 20.0}},
            log_meta={"cond_hits": 4, "top5_hits": 2, "max_rvp": 195.0, "top1_hits": 1, "multi_day_cond_days": 2},
        )
        self.assertGreaterEqual(sc_strong["surge_score"], 50.0)
        self.assertEqual(sc_strong["tier"], "PRIME_SURGE")
        self.assertGreater(sc_strong["ref_stop_2_5pct"], 0)

        # 약세 하락 대조군
        df_weak = df_strong.copy()
        df_weak.loc[df_weak.index[-1], ["open", "high", "low", "close"]] = [17300, 17350, 15500, 15600]
        feat_w = evaluate_daily_surge_features(df_weak)
        sc_weak = score_tomorrow_surge_candidate(feat_w)
        self.assertLess(sc_weak["surge_score"], sc_strong["surge_score"])

    def test_04_scan_tomorrow_surge_picks_e2e_and_pythonw_help(self):
        df_strong = _make_breakout_daily_df()
        df_weak = df_strong.copy()
        df_weak.loc[df_weak.index[-1], ["open", "high", "low", "close", "volume"]] = [17300, 17350, 15500, 15600, 80_000]

        with tempfile.TemporaryDirectory() as tmp:
            s1_dir = os.path.join(tmp, "tmp")
            log_dir = os.path.join(tmp, "logs")
            os.makedirs(s1_dir, exist_ok=True)
            os.makedirs(log_dir, exist_ok=True)

            with open(os.path.join(s1_dir, "stage1_overnight_catalyst_20261214.json"), "w", encoding="utf-8") as fp:
                json.dump({
                    "target_date": "20261214",
                    "candidates": [
                        {"code": "111110", "name": "강세주", "stage1_score": 55.0, "theme_match": {"theme_score": 80.0, "krx_theme_nm": "원자력"}, "sector_rs": {"passed": True, "rs_swing": 8.0}},
                        {"code": "222220", "name": "약세주", "stage1_score": 10.0, "theme_match": {"theme_score": 0.0}},
                        {"code": "111115", "name": "강세주우", "stage1_score": 99.0},
                    ],
                }, fp, ensure_ascii=False)

            univ_path = os.path.join(tmp, "universe.json")
            with open(univ_path, "w", encoding="utf-8") as fp:
                json.dump({"stocks": [{"code": "111110", "name": "강세주", "rank": 1}]}, fp, ensure_ascii=False)

            res = scan_tomorrow_surge_picks(
                target_date="20261214",
                top_n=5,
                stage1_dir=s1_dir,
                log_dir=log_dir,
                universe_path=univ_path,
                out_dir=s1_dir,
                api=_FakeDailyAPI({"111110": df_strong, "222220": df_weak, "111115": df_strong}),
                use_api=False,
            )
            self.assertEqual(res["evaluated_count"], 2)
            self.assertEqual(res["top_picks"][0]["code"], "111110")
            self.assertTrue(os.path.exists(os.path.join(s1_dir, "tomorrow_surge_picks_20261214.json")))
            self.assertTrue(os.path.exists(os.path.join(s1_dir, "tomorrow_surge_picks_latest.json")))

        # --mode scan/backtest CLI help 확인
        proc = subprocess.run(
            [sys.executable, os.path.join(CURRENT_DIR, "tomorrow_surge_predictor.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
