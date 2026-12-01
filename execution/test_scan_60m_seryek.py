"""
test_scan_60m_seryek.py - 키움 HTS 날짜별 그룹 로딩 + 60분봉 세력선 돌파/임박 스캔 + CSV/JSON 저장 검증
"""

import csv
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

from execution.indicators import evaluate_60m_seryek_breakout_setup
from execution.scan_tomorrow_watchlist import (
    export_candidates_csv,
    load_hts_portfolio_groups,
    run_scan,
)


def _make_60m_df(closes):
    idx = pd.date_range("2026-10-01 09:00", periods=len(closes), freq="60min")
    return pd.DataFrame(
        {
            "open": [c * 0.995 for c in closes],
            "high": [c * 1.005 for c in closes],
            "low": [c * 0.99 for c in closes],
            "close": [float(c) for c in closes],
            "volume": [10000] * len(closes),
        },
        index=idx,
    )


def _build_seryek_base_closes():
    """
    theme_gate < theme_gijun(140.0) < theme_seryek(143.0) 를 형성한 뒤
    2봉 연속 세력선 직전(~141.5)에 안착한 60분봉 종가 시퀀스 생성.
    """
    closes = [100.0] * 70
    # 1차 상승: 정배열 + TEMA GC + K 정점(140) 형성
    closes += [100.0 + i * 1.0 for i in range(1, 41)]  # 마지막 140.0
    # 눌림목: K 정점(theme_gijun=140.0) 확정 후 sma20 < sma60 구간으로 하강
    closes += [138.0, 134.0, 128.0, 120.0, 112.0] + [100.0] * 22
    # 급반등: TEMA GC 및 sma5(143.0) > 기준선(140.0) 돌파 -> theme_seryek=143.0
    # 이후 2봉 연속 141.5 안착 (관문선·기준선 위, 세력선 직전 임박 + 다음봉/현재가 돌파 시 CrossUp 가능)
    closes += [118.0, 130.0, 144.0, 158.0, 165.0, 141.5, 141.5]
    return closes


class TestScan60mSeryek(unittest.TestCase):
    def test_load_hts_portfolio_date_groups_and_dedup(self):
        ini_text = """[Version]
Ver=3

[001]
GName=에이아이%특수그룹
GCode=001
ItemCnt=3
000=005930;;;0;0
001=BLANK;;;0;0
002=A000660;;;0;0

[011]
GName=11-17
GCode=011
ItemCnt=2
000=035720;;;0;0
001=005930;;;0;0

[019]
GName=11-30
GCode=019
ItemCnt=3
000=005930;;;0;0
001=000660;;;0;0
002=BADCODE;;;0;0
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            dat_path = os.path.join(tmpdir, "Portfolio.dat")
            with open(dat_path, "w", encoding="cp949") as f:
                f.write(ini_text)

            groups, code_to_groups = load_hts_portfolio_groups(
                portfolio_path=dat_path,
                date_groups_only=True,
            )
            self.assertEqual([g["name"] for g in groups], ["11-30", "11-17"])
            self.assertEqual(code_to_groups["005930"], ["11-30", "11-17"])
            self.assertEqual(code_to_groups["000660"], ["11-30"])
            self.assertEqual(code_to_groups["035720"], ["11-17"])
            self.assertNotIn("BLANK", code_to_groups)

            # 특정 그룹명 직접 지정 시 '%' 포함 비날짜 그룹도 오류 없이 파싱되는지 검증
            named_groups, named_map = load_hts_portfolio_groups(
                portfolio_path=dat_path,
                group_names=["에이아이%특수그룹"],
                date_groups_only=False,
            )
            self.assertEqual(len(named_groups), 1)
            self.assertEqual(named_map["000660"], ["에이아이%특수그룹"])

    def test_evaluate_60m_seryek_breakout_imminent_and_reject(self):
        base = _build_seryek_base_closes()
        df_base = _make_60m_df(base)

        # 우선 지표로 형성된 세력선 수준 확인
        probe = evaluate_60m_seryek_breakout_setup(df_base, near_min_pct=-10.0)
        seryek = probe["seryek_60m"]
        gijun = probe["gijun_60m"]
        self.assertGreater(seryek, gijun)
        self.assertGreater(probe["gate_60m"], 0)

        # 1) 임박(IMMINENT): 세력선 바로 아래 (-1.0%) 위치
        imminent_closes = base[:-1] + [round(seryek * 0.99, 2)]
        res_imminent = evaluate_60m_seryek_breakout_setup(
            _make_60m_df(imminent_closes),
            near_min_pct=-3.5,
        )
        self.assertTrue(res_imminent["passed"], msg=str(res_imminent))
        self.assertEqual(res_imminent["signal_type"], "IMMINENT")
        self.assertLessEqual(res_imminent["dist_seryek_pct"], 0.0)
        self.assertGreaterEqual(res_imminent["dist_seryek_pct"], -3.5)

        # 2) 실시간 현재가 주입만으로 즉시 돌파(BREAKOUT) 전환 검증
        res_live_break = evaluate_60m_seryek_breakout_setup(
            _make_60m_df(imminent_closes),
            current_price=round(seryek * 1.02, 2),
            near_min_pct=-3.5,
            max_bars_ago=1,
        )
        self.assertTrue(res_live_break["passed"], msg=str(res_live_break))
        self.assertEqual(res_live_break["signal_type"], "BREAKOUT")
        self.assertTrue(res_live_break["seryek_breakout_now"])
        self.assertEqual(res_live_break["seryek_breakout_bars_ago"], 0)

        # 3) 급락 이탈(REJECT): 세력선 대비 -8% 아래
        far_closes = base[:-1] + [round(seryek * 0.92, 2)]
        res_reject = evaluate_60m_seryek_breakout_setup(
            _make_60m_df(far_closes),
            near_min_pct=-3.5,
        )
        self.assertFalse(res_reject["passed"])
        self.assertEqual(res_reject["signal_type"], "")

        # 4) 봉 수 부족 방어
        res_short = evaluate_60m_seryek_breakout_setup(_make_60m_df([100.0] * 20))
        self.assertFalse(res_short["passed"])
        self.assertEqual(res_short["reason"], "insufficient_60m_bars")

    def test_run_scan_60m_seryek_hts_json_and_csv(self):
        base = _build_seryek_base_closes()
        probe = evaluate_60m_seryek_breakout_setup(_make_60m_df(base), near_min_pct=-10.0)
        seryek = probe["seryek_60m"]

        df_imminent = _make_60m_df(base[:-1] + [round(seryek * 0.992, 2)])
        df_breakout = _make_60m_df(base[:-1] + [round(seryek * 1.02, 2)])
        df_reject = _make_60m_df(base[:-1] + [round(seryek * 0.90, 2)])

        candles_map = {
            "005930": df_breakout,
            "000660": df_imminent,
            "035720": df_reject,
        }

        class _FakeClient:
            def __init__(self):
                self.real_client = object()

            def get_60m_candles(self, code):
                return candles_map.get(code, pd.DataFrame())

        fake_stocks = {
            "005930": {"code": "005930", "name": "삼성전자", "market": "KOSPI"},
            "000660": {"code": "000660", "name": "SK하이닉스", "market": "KOSPI"},
            "035720": {"code": "035720", "name": "카카오", "market": "KOSPI"},
        }
        fake_quotes = {
            "005930": {"name": "삼성전자", "close": float(df_breakout["close"].iloc[-1]), "day_ret_pct": 2.4, "supply_eok": 520.0},
            "000660": {"name": "SK하이닉스", "close": float(df_imminent["close"].iloc[-1]), "day_ret_pct": 0.8, "supply_eok": 310.0},
            "035720": {"name": "카카오", "close": float(df_reject["close"].iloc[-1]), "day_ret_pct": -3.1, "supply_eok": 90.0},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            dat_path = os.path.join(tmpdir, "Portfolio.dat")
            with open(dat_path, "w", encoding="cp949") as f:
                f.write("[019]\nGName=11-30\nGCode=019\n000=005930;;;0;0\n001=000660;;;0;0\n")
                f.write("[018]\nGName=11-27\nGCode=018\n000=005930;;;0;0\n001=035720;;;0;0\n")

            json_out = os.path.join(tmpdir, "out.json")
            csv_out = os.path.join(tmpdir, "out.csv")

            with (
                patch("execution.scan_tomorrow_watchlist.RealAPIAdapter", return_value=_FakeClient()),
                patch("execution.scan_tomorrow_watchlist.collect_market_stocks", return_value=fake_stocks),
                patch("execution.scan_tomorrow_watchlist._fetch_ka10095_quotes", return_value=fake_quotes),
                patch("execution.scan_tomorrow_watchlist.detect_venue", side_effect=lambda _, c, __: "NXT" if c == "005930" else "KRX"),
                patch("execution.scan_tomorrow_watchlist._load_known_venues", return_value={}),
            ):
                payload = run_scan(
                    mode="60m-seryek",
                    hts_date_groups=True,
                    hts_portfolio_path=dat_path,
                    near_min_pct=-3.5,
                    seryek_max_bars=1,
                    output_path=json_out,
                    csv_path=csv_out,
                )

            self.assertEqual(payload["mode"], "60m-seryek")
            self.assertEqual(payload["source"], "hts_date_groups")
            self.assertEqual(payload["summary"]["total_matched"], 2)
            self.assertEqual(payload["summary"]["breakout_count"], 1)
            self.assertEqual(payload["summary"]["imminent_count"], 1)
            self.assertEqual(payload["candidates"][0]["code"], "005930")
            self.assertEqual(payload["candidates"][0]["signal_type"], "BREAKOUT")
            self.assertEqual(payload["candidates"][0]["hts_groups"], ["11-30", "11-27"])
            self.assertEqual(payload["candidates"][1]["code"], "000660")
            self.assertEqual(payload["candidates"][1]["signal_type"], "IMMINENT")
            self.assertIn("005930", payload["nxt_codes"])
            self.assertIn("000660", payload["krx_only_codes"])

            with open(json_out, "r", encoding="utf-8") as f:
                saved_json = json.load(f)
            self.assertEqual(len(saved_json["candidates"]), 2)

            with open(csv_out, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0][1], "신호유형")
            self.assertEqual(rows[0][2], "HTS그룹")
            self.assertEqual(rows[1][1], "돌파")
            self.assertEqual(rows[1][2], "11-30,11-27")
            self.assertEqual(rows[2][1], "임박")


if __name__ == "__main__":
    unittest.main(verbosity=2)
