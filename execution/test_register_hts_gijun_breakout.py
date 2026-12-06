"""
test_register_hts_gijun_breakout.py - HTS 11·12월 관심종목 일봉 기준선 근접 + 기준·세력선 돌파 2회+ 등록기 검증
"""

import configparser
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for p in (PROJECT_ROOT, CURRENT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from execution.register_hts_gijun_breakout_stocks import (
    _detect_running_kiwoom_processes,
    _fetch_daily_candles_with_retry,
    evaluate_daily_gijun_seryek_breakouts,
    is_nov_dec_date_group_name,
    load_nov_dec_hts_watchlist,
    normalize_krx_code,
    restore_from_saved_json,
    update_hts_portfolio_group,
)


def _make_daily_df(closes):
    dates = pd.bdate_range("2025-10-01", periods=len(closes)).strftime("%Y%m%d").tolist()
    return pd.DataFrame(
        {
            "date": dates,
            "open": [float(c) * 0.99 for c in closes],
            "high": [float(c) * 1.01 for c in closes],
            "low": [float(c) * 0.98 for c in closes],
            "close": [float(c) for c in closes],
            "volume": [100000] * len(closes),
        }
    )


def _build_two_breakout_closes(final_close: float = 135.0):
    """
    기준선(peak) 140.0 & 세력선(143.2) 형성 후:
      Wave 1: 기준·세력선 상향 돌파 (146 -> 154 -> 158)
      조정: 두 선 하회 (136 -> 128 -> 122 -> 120)
      Wave 2: 재상향 돌파 (134 -> 142 -> 146 -> 148)
      마지막 눌림목: final_close (기준선 140 대비 이격도 경계 검증용)
    """
    closes = [100.0] * 65
    # 1차 정배열 상승 -> K 피크 140.0 형성 -> 하락 조정으로 기준선(140.0) 확정
    closes += [100.0 + i * 1.0 for i in range(1, 41)]  # 마지막 140.0
    closes += [136.0, 130.0, 124.0, 118.0, 112.0] + [105.0] * 30
    # 반등하여 sma5 > 기준선(140) -> 세력선(143.2) 형성 + Wave 1 돌파
    closes += [122.0, 136.0, 146.0, 154.0, 158.0, 152.0]
    # 다시 조정 (< 기준선 140, < 세력선 143.2)
    closes += [136.0, 128.0, 122.0, 120.0]
    # Wave 2 재돌파 (> 기준선 & 세력선)
    closes += [134.0, 142.0, 146.0, 148.0]
    # 마지막 기준선 근접 테스트 종가
    closes += [139.0, float(final_close)]
    return closes


class TestRegisterHTSGijunBreakout(unittest.TestCase):
    def test_nov_dec_group_name_filter(self):
        for ok in ("11-06", "11-30", "12-01", "12-04", "11/17", "12월04일", "11월 9일"):
            self.assertTrue(is_nov_dec_date_group_name(ok), ok)
        for bad in ("10-31", "10월20%", "800억이상(9월)", "0510", "0513", "0514", "Traidng", "반도체", "12-99"):
            self.assertFalse(is_nov_dec_date_group_name(bad), bad)

    def test_normalize_krx_code_handles_alphanumeric_and_blank(self):
        self.assertEqual(normalize_krx_code("005930"), "005930")
        self.assertEqual(normalize_krx_code("0039P0"), "0039P0")
        self.assertEqual(normalize_krx_code("A0120G0"), "0120G0")
        self.assertEqual(normalize_krx_code("0009K0_AL"), "0009K0")
        self.assertEqual(normalize_krx_code("BLANK"), "")
        self.assertEqual(normalize_krx_code("BAD"), "")

    def test_load_nov_dec_only_and_preserve_percent_update(self):
        ini_text = (
            "[Version]\r\n"
            "Ver=100\r\n"
            "[001]\r\n"
            "GName=Traidng\r\n"
            "GCode=003\r\n"
            "Version=100\r\n"
            "ItemCnt=1\r\n"
            "000=999999;;;14791151;0;1;0;0;0;2\r\n"
            "[007]\r\n"
            "GName=10월20%\r\n"
            "GCode=014\r\n"
            "Version=99\r\n"
            "ItemCnt=1\r\n"
            "000=111111;;;14791151;0;1;0;0;0;2\r\n"
            "[011]\r\n"
            "GName=11-17\r\n"
            "GCode=026\r\n"
            "Version=99\r\n"
            "ItemCnt=2\r\n"
            "000=005930;;;14791151;0;1;0;0;0;2\r\n"
            "001=0039P0;;;14791151;0;1;0;0;0;2\r\n"
            "[023]\r\n"
            "GName=12-04\r\n"
            "GCode=012\r\n"
            "Version=99\r\n"
            "ItemCnt=2\r\n"
            "000=005930;;;14791151;0;1;0;0;0;2\r\n"
            "001=BLANK;;;14791151;0;1;0;0;0;2\r\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            dat_path = os.path.join(tmpdir, "Portfolio.dat")
            bak_dir = os.path.join(tmpdir, "bak")
            with open(dat_path, "wb") as f:
                f.write(ini_text.encode("cp949"))

            resolved, groups, code_map = load_nov_dec_hts_watchlist(portfolio_path=dat_path)
            self.assertEqual(resolved, dat_path)
            self.assertEqual([g["name"] for g in groups], ["12-04", "11-17"])
            self.assertEqual(sorted(code_map.keys()), ["0039P0", "005930"])
            self.assertEqual(code_map["005930"], ["12-04", "11-17"])
            self.assertNotIn("111111", code_map)

            upd = update_hts_portfolio_group(
                portfolio_path=dat_path,
                target_group="Traiding",
                codes=["005930", "0039P0", "005930"],
                backup_dir=bak_dir,
            )
            self.assertEqual(upd["section"], "001")
            self.assertEqual(upd["gname"], "Traidng")
            self.assertEqual(upd["registered_count"], 2)
            self.assertTrue(os.path.exists(upd["backup_path"]))

            parser = configparser.RawConfigParser()
            parser.optionxform = str
            with open(dat_path, "r", encoding="cp949") as rf:
                parser.read_file(rf)
            self.assertEqual(parser.get("001", "ItemCnt"), "2")
            self.assertEqual(parser.get("001", "GCode"), "003")
            self.assertTrue(parser.get("001", "000").startswith("005930;"))
            self.assertTrue(parser.get("001", "001").startswith("0039P0;"))
            self.assertEqual(parser.get("007", "GName"), "10월20%")
            self.assertTrue(parser.get("007", "000").startswith("111111;"))

    def test_evaluate_two_breakouts_and_proximity_bounds(self):
        # Wave 1 & Wave 2 돌파 후 기준선 대비 -5% 부근에 안착 시 통과
        closes_ok = _build_two_breakout_closes(final_close=135.0)
        df_ok = _make_daily_df(closes_ok)
        res_ok = evaluate_daily_gijun_seryek_breakouts(df_ok, dist_min_pct=-15.0, dist_max_pct=3.0, min_breakouts=2)
        self.assertTrue(res_ok["passed"], res_ok)
        self.assertGreaterEqual(res_ok["both_breakout_count"], 2)
        self.assertGreaterEqual(res_ok["dist_gijun_pct"], -15.0)
        self.assertLessEqual(res_ok["dist_gijun_pct"], 3.0)

        # +3.0% 초과(+4.73%, 155.0 vs 기준선 148.0) 시 기준선 근접 이탈로 거부
        closes_far_hi = _build_two_breakout_closes(final_close=155.0)
        res_hi = evaluate_daily_gijun_seryek_breakouts(_make_daily_df(closes_far_hi), dist_min_pct=-15.0, dist_max_pct=3.0, min_breakouts=2)
        self.assertFalse(res_hi["passed"], res_hi)
        self.assertFalse(res_hi["in_gijun_zone"], res_hi)

        # -15.0% 미만(-17.86%, 115.0) 시 거부
        closes_far_lo = _build_two_breakout_closes(final_close=115.0)
        res_lo = evaluate_daily_gijun_seryek_breakouts(_make_daily_df(closes_far_lo), dist_min_pct=-15.0, dist_max_pct=3.0, min_breakouts=2)
        self.assertFalse(res_lo["passed"])
        self.assertFalse(res_lo["in_gijun_zone"])

        # 1회 돌파만 있는 경우 거부
        closes_one = [100.0] * 65 + [100.0 + i for i in range(1, 41)] + [136.0, 130.0, 124.0, 118.0, 112.0] + [105.0] * 30
        closes_one += [122.0, 136.0, 146.0, 154.0, 158.0, 135.0]
        res_one = evaluate_daily_gijun_seryek_breakouts(_make_daily_df(closes_one), dist_min_pct=-15.0, dist_max_pct=3.0, min_breakouts=2)
        self.assertFalse(res_one["passed"])
        self.assertLess(res_one["both_breakout_count"], 2)

    def test_fetch_daily_candles_with_retry_recovers_after_empty(self):
        expected_df = _make_daily_df([100.0] * 70)

        class _FlakyClient:
            def __init__(self):
                self.calls = 0

            def get_daily_candles(self, _code):
                self.calls += 1
                if self.calls < 3:
                    return pd.DataFrame()
                return expected_df

        client = _FlakyClient()
        res = _fetch_daily_candles_with_retry(client, "005930", max_attempts=3, base_backoff_sec=0.0)
        self.assertEqual(client.calls, 3)
        self.assertEqual(len(res), 70)

    def test_detect_nkrunlite_and_restore_from_json(self):
        with patch("execution.register_hts_gijun_breakout_stocks.subprocess.run") as mock_run:
            mock_run.return_value.stdout = "nkrunlite.exe                40964 Console\n"
            hits = _detect_running_kiwoom_processes()
            self.assertIn("nkrunlite.exe", hits)

        with tempfile.TemporaryDirectory() as tmpdir:
            dat_path = os.path.join(tmpdir, "Portfolio.dat")
            json_path = os.path.join(tmpdir, "res.json")
            hts_csv_path = os.path.join(tmpdir, "hts.csv")
            codes_only_csv_path = os.path.join(tmpdir, "codes_only.csv")
            with open(dat_path, "wb") as df:
                df.write(
                    (
                        "[Version]\r\nVer=1\r\n"
                        "[001]\r\nGName=Traidng\r\nGCode=003\r\nVersion=1\r\nItemCnt=0\r\n"
                    ).encode("cp949")
                )
            with open(json_path, "w", encoding="utf-8") as jf:
                jf.write('{"candidates": [{"code": "005930", "name": "삼성전자"}, {"code": "000660", "name": "SK하이닉스"}]}')

            with patch("execution.register_hts_gijun_breakout_stocks._detect_running_kiwoom_processes", return_value=[]):
                with patch("execution.register_hts_gijun_breakout_stocks.DEFAULT_TMP_DIR", tmpdir):
                    res = restore_from_saved_json(
                        json_path=json_path,
                        portfolio_path=dat_path,
                        target_group="Traiding",
                        hts_csv_path=hts_csv_path,
                        codes_only_csv_path=codes_only_csv_path,
                    )
            self.assertEqual(res["hts_update"]["registered_count"], 2)
            with open(hts_csv_path, "rb") as tf2:
                raw2 = tf2.read()
            self.assertEqual(
                raw2.decode("cp949").splitlines(),
                ["순번,종목코드,종목명,", "1,'005930,삼성전자,", "2,'000660,SK하이닉스,"],
            )
            self.assertEqual(
                _simulate_kiwoom_nkinterestmgr_csv_import(raw2, {"005930", "000660"}),
                ["005930", "000660"],
            )

            with open(codes_only_csv_path, "rb") as tf1:
                raw1 = tf1.read()
            self.assertEqual(
                raw1.decode("cp949").splitlines(),
                ["순번,종목코드,", "1,'005930,", "2,'000660,"],
            )
            self.assertEqual(
                _simulate_kiwoom_nkinterestmgr_csv_import(raw1, {"005930", "000660"}),
                ["005930", "000660"],
            )


def _simulate_kiwoom_nkinterestmgr_csv_import(csv_bytes: bytes, valid_codes):
    """
    C:\\KiwoomHero4\\bin\\nkinterestmgr.dll (0x4dd53~0x4e250)의 실제 CSV 파서 상태 머신 시뮬레이션:
      - CP949 디코딩, 1행(헤더)은 Phase A·B 모두 건너뜀
      - Find(',') 루프이므로 마지막 쉼표 뒤 텍스트는 미검사
      - col_idx > 0 (0열 거부), Col 0 == 'BLANK'이면 별도 삽입되므로 주의
      - 선행 ' 제거 후 종목코드 검증
    """
    lines = csv_bytes.decode("cp949").splitlines()
    if len(lines) < 2:
        return []

    def _resolve_token(tok: str) -> str:
        if tok.startswith("'"):
            cand = tok[1:]
            return cand if cand in valid_codes else ""
        return ""

    # Phase A: Line 1 스킵, Line 2~에서 col_idx > 0 탐색
    col_idx = -1
    for line in lines[1:]:
        rem = line
        edi = 0
        while True:
            pos = rem.find(",")
            if pos == -1:
                break
            tok = rem[:pos]
            if _resolve_token(tok):
                col_idx = edi
                break
            rem = rem[pos + 1 :]
            edi += 1
        if col_idx > 0:
            break
    if col_idx <= 0:
        return []

    # Phase B: Seek(0,0) -> Line 1 스킵 -> Line 2~ 추출
    imported = []
    for line in lines[1:]:
        rem = line
        for esi in range(col_idx + 1):
            pos = rem.find(",")
            if esi == 0:
                tok0 = rem[:pos] if pos >= 0 else rem
                tok0 = tok0.split("|", 1)[0]
                if tok0.upper() == "BLANK":
                    imported.append("BLANK")
            if pos == -1:
                break
            if esi == col_idx:
                tok = rem[:pos]
                code = _resolve_token(tok)
                if code:
                    imported.append(code)
            rem = rem[pos + 1 :]
    return imported


if __name__ == "__main__":
    unittest.main()
