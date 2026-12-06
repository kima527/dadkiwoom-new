"""
test_refresh_daily_universe.py - refresh_daily_universe.py 및 daily_5lines_bot 연동 테스트
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for _p in (PROJECT_ROOT, CURRENT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from execution.daily_5lines_bot import Daily5LinesBot  # noqa: E402
from execution.refresh_daily_universe import (  # noqa: E402
    KiwoomServerUnavailableError,
    refresh_daily_universe,
)


class _DummyStockInfoAPI:
    def __init__(self, master_0, master_10, master_8, error_mode: bool = False):
        self.master_0 = master_0
        self.master_10 = master_10
        self.master_8 = master_8
        self.error_mode = error_mode

    def stock_information_list_request_ka10099(self, market_type: str, cont_yn: str = "N", next_key: str = ""):
        if self.error_mode:
            return {"return_code": -1, "return_msg": "서버 점검 중"}
        if str(market_type) == "0":
            return {"return_code": 0, "list": self.master_0}
        if str(market_type) == "10":
            return {"return_code": 0, "list": self.master_10}
        if str(market_type) == "8":
            return {"return_code": 0, "list": self.master_8}
        return {"return_code": 0, "list": []}


class _DummyRankAPI:
    def __init__(self, r32_k, r32_q, r27_k=None, r27_q=None, r30_k=None, r30_q=None, error_mode: bool = False):
        self.r32_k = r32_k
        self.r32_q = r32_q
        self.r27_k = r27_k or []
        self.r27_q = r27_q or []
        self.r30_k = r30_k or []
        self.r30_q = r30_q or []
        self.error_mode = error_mode

    def top_trading_value_request_ka10032(self, mrkt_tp: str, mang_stk_incls: str = "0", stex_tp: str = "3", cont_yn: str = "N", next_key: str = ""):
        if self.error_mode:
            return {"return_code": 900, "return_msg": "시스템 점검 중"}
        rows = self.r32_k if mrkt_tp == "001" else self.r32_q
        return {"return_code": 0, "cont-yn": "N", "next-key": "", "trde_prica_upper": rows}

    def top_day_over_day_change_rate_request_ka10027(self, mrkt_tp: str, **kwargs):
        if self.error_mode:
            return {"return_code": 900, "return_msg": "시스템 점검 중"}
        rows = self.r27_k if mrkt_tp == "001" else self.r27_q
        return {"return_code": 0, "pred_pre_flu_rt_upper": rows}

    def top_trading_volume_today_request_ka10030(self, mrkt_tp: str, **kwargs):
        if self.error_mode:
            return {"return_code": 900, "return_msg": "시스템 점검 중"}
        rows = self.r30_k if mrkt_tp == "001" else self.r30_q
        return {"return_code": 0, "tdy_trde_qty_upper": rows}


class _DummyRealClient:
    def __init__(self, stock_info_api, rank_api, conn_ok: bool = True):
        self.stock_info_api = stock_info_api
        self.rank_api = rank_api
        self.conn_ok = conn_ok

    def test_connection(self) -> bool:
        return self.conn_ok


class _DummyAdapter:
    def __init__(self, real_client, daily_map=None):
        self.real_client = real_client
        self.daily_map = daily_map or {}

    def get_daily_candles(self, code: str) -> pd.DataFrame:
        return self.daily_map.get(code, pd.DataFrame())


def _make_daily_df(close: float, avg_tv_eok: float, days: int = 25) -> pd.DataFrame:
    dates = [f"202611{i + 1:02d}" for i in range(days)]
    trde_prica_m = avg_tv_eok * 100.0
    return pd.DataFrame({
        "date": dates,
        "open": [close * 0.99] * days,
        "high": [close * 1.01] * days,
        "low": [close * 0.98] * days,
        "close": [close] * days,
        "volume": [int((avg_tv_eok * 1e8) / max(close, 1.0))] * days,
        "trde_prica": [trde_prica_m] * days,
    })


def _build_fixture_api(n_kospi: int = 60, n_kosdaq: int = 60, include_junk: bool = True):
    master_0 = []
    master_10 = []
    master_8 = []
    r32_k = []
    r32_q = []
    daily_map = {}

    for i in range(n_kospi):
        code = f"{10000 + i * 10:06d}"
        name = "BNK금융지주" if i == 0 else f"코스피정상{i:03d}"
        px = 15000.0 + i * 100
        tv_eok = 800.0 - i * 5.0
        master_0.append({
            "code": code,
            "name": name,
            "state": "정상",
            "auditInfo": "정상",
            "companyClassName": "",
            "kind": "A",
            "lastPrice": str(int(px)),
        })
        r32_k.append({
            "stk_cd": f"{code}_AL",
            "stk_nm": name,
            "cur_prc": str(int(px)),
            "flu_rt": "+1.50",
            "trde_prica": str(int(tv_eok * 100)),
        })
        daily_map[code] = _make_daily_df(px, tv_eok)

    for i in range(n_kosdaq):
        code = f"{20000 + i * 10:06d}"
        name = "파워로직스" if i == 0 else f"코스닥정상{i:03d}"
        px = 12000.0 + i * 80
        tv_eok = 650.0 - i * 4.0
        master_10.append({
            "code": code,
            "name": name,
            "state": "정상",
            "auditInfo": "정상",
            "companyClassName": "우량기업",
            "kind": "A",
            "lastPrice": str(int(px)),
        })
        r32_q.append({
            "stk_cd": code,
            "stk_nm": name,
            "cur_prc": str(int(px)),
            "flu_rt": "+2.30",
            "trde_prica": str(int(tv_eok * 100)),
        })
        daily_map[code] = _make_daily_df(px, tv_eok)

    if include_junk:
        junk_specs = [
            # ETF (ka10099('8') + 브랜드명)
            ("069500", "KODEX 200", 40000, 9999, "KOSPI", {"in_etf_master": True}),
            ("0007N0", "아이엠에셋 200", 15000, 3000, "KOSPI", {"in_etf_master": True}),
            ("910010", "TIGER 미국나스닥100", 25000, 2000, "KOSPI", {}),
            # ETN (kind='Q')
            ("500060", "신한 레버리지 ETN", 12000, 1500, "KOSPI", {"kind": "Q"}),
            # SPAC
            ("0037T0", "KB제32호스팩", 2200, 600, "KOSDAQ", {"companyClassName": "스팩"}),
            ("478110", "이베스트스팩6호", 2100, 500, "KOSDAQ", {}),
            # 우선주 (끝자리 != '0')
            ("005935", "삼성전자우", 60000, 8000, "KOSPI", {}),
            ("00088K", "한화3우B", 18000, 700, "KOSPI", {}),
            # 관리 / 정리매매
            ("300010", "관리대상주식", 5000, 900, "KOSDAQ", {"state": "관리종목"}),
            ("300020", "정리매매주식", 3000, 800, "KOSPI", {"auditInfo": "정리매매"}),
            # 동전주 (< 1,000원)
            ("300030", "동전소형주", 850, 900, "KOSDAQ", {}),
            # 일평균 거래대금 50억 미만 (당일만 90억이지만 20일 평균은 35억)
            ("300040", "저유동소형주", 8000, 90, "KOSDAQ", {"avg_tv_eok": 35.0}),
        ]
        for cc, nm, px, today_tv, mkt, opts in junk_specs:
            item = {
                "code": cc,
                "name": nm,
                "state": opts.get("state", "정상"),
                "auditInfo": opts.get("auditInfo", "정상"),
                "companyClassName": opts.get("companyClassName", ""),
                "kind": opts.get("kind", "A"),
                "lastPrice": str(px),
            }
            if opts.get("in_etf_master"):
                master_8.append({"code": cc, "name": nm})
            if mkt == "KOSPI":
                master_0.append(item)
                r32_k.append({
                    "stk_cd": cc,
                    "stk_nm": nm,
                    "cur_prc": str(px),
                    "flu_rt": "+4.0",
                    "trde_prica": str(int(today_tv * 100)),
                })
            else:
                master_10.append(item)
                r32_q.append({
                    "stk_cd": cc,
                    "stk_nm": nm,
                    "cur_prc": str(px),
                    "flu_rt": "+4.0",
                    "trde_prica": str(int(today_tv * 100)),
                })
            daily_map[cc] = _make_daily_df(px, opts.get("avg_tv_eok", today_tv))

    s_api = _DummyStockInfoAPI(master_0, master_10, master_8)
    rk_api = _DummyRankAPI(r32_k, r32_q)
    rc = _DummyRealClient(s_api, rk_api, conn_ok=True)
    return _DummyAdapter(rc, daily_map)


class TestRefreshDailyUniverse(unittest.TestCase):
    def test_01_excludes_etf_etn_spac_preferred_bad_status_penny_and_low_avg_tv(self):
        with tempfile.TemporaryDirectory() as tmp:
            uni_path = os.path.join(tmp, "daily_5lines_universe.json")
            state_path = os.path.join(tmp, "daily_5lines_state.json")
            backup_dir = os.path.join(tmp, ".tmp")

            api = _build_fixture_api(n_kospi=60, n_kosdaq=60, include_junk=True)
            res = refresh_daily_universe(
                api=api,
                universe_path=uni_path,
                state_path=state_path,
                backup_dir=backup_dir,
                now_dt=datetime(2026, 12, 5, 15, 32, 0),
            )

            self.assertEqual(res["status"], "OK")
            self.assertTrue(res["saved"])
            self.assertEqual(res["total_count"], 100)
            self.assertEqual(res["kospi_count"], 50)
            self.assertEqual(res["kosdaq_count"], 50)

            with open(uni_path, "r", encoding="utf-8") as fp:
                saved = json.load(fp)
            codes = {s["code"] for s in saved["stocks"]}
            names = {s["name"] for s in saved["stocks"]}

            # 제외 대상 검증
            for bad_code in ("069500", "0007N0", "910010", "500060", "0037T0", "478110", "005935", "00088K", "300010", "300020", "300030", "300040"):
                self.assertNotIn(bad_code, codes, f"제외 종목 {bad_code}가 포함됨")

            # 오탐 없는 정상 종목 포함 검증 (BNK금융지주, 파워로직스)
            self.assertIn("BNK금융지주", names)
            self.assertIn("파워로직스", names)

            # 필수 필드 검증
            first = saved["stocks"][0]
            for key in ("code", "name", "market", "updated_at"):
                self.assertTrue(first.get(key))

    def test_02_force_preserves_held_positions_and_creates_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            uni_path = os.path.join(tmp, "daily_5lines_universe.json")
            state_path = os.path.join(tmp, "daily_5lines_state.json")
            backup_dir = os.path.join(tmp, ".tmp")

            old_payload = {"updated_at": "2026-11-28T15:32:00", "stocks": [{"code": "999990", "name": "OLD"}]}
            with open(uni_path, "w", encoding="utf-8") as fp:
                json.dump(old_payload, fp)

            # 순위 밖 + 저유동 보유 종목 2개 (Bucket A & Bucket B)
            state_payload = {
                "bucket_a": {
                    "positions": [{"code": "880010", "name": "보유종목A", "qty": 10, "market": "KOSPI"}],
                },
                "bucket_b": {
                    "positions": [{"code": "880020", "name": "보유종목B", "qty": 5, "market": "KOSDAQ"}],
                },
            }
            with open(state_path, "w", encoding="utf-8") as fp:
                json.dump(state_payload, fp)

            api = _build_fixture_api(n_kospi=60, n_kosdaq=60, include_junk=False)
            res = refresh_daily_universe(
                api=api,
                universe_path=uni_path,
                state_path=state_path,
                backup_dir=backup_dir,
                now_dt=datetime(2026, 12, 5, 15, 32, 0),
            )

            self.assertTrue(res["saved"])
            self.assertEqual(res["total_count"], 100)
            self.assertTrue(res["backup_path"] and os.path.exists(res["backup_path"]))
            self.assertTrue(os.path.abspath(res["backup_path"]).startswith(os.path.abspath(backup_dir)))

            with open(res["backup_path"], "r", encoding="utf-8") as fp:
                bak = json.load(fp)
            self.assertEqual(bak["stocks"][0]["code"], "999990")

            with open(uni_path, "r", encoding="utf-8") as fp:
                new_uni = json.load(fp)
            by_code = {s["code"]: s for s in new_uni["stocks"]}
            self.assertIn("880010", by_code)
            self.assertIn("880020", by_code)
            self.assertTrue(by_code["880010"]["held_protected"])
            self.assertTrue(by_code["880020"]["held_protected"])

    def test_03_aborts_without_overwriting_below_50_valid_or_server_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            uni_path = os.path.join(tmp, "daily_5lines_universe.json")
            state_path = os.path.join(tmp, "daily_5lines_state.json")
            backup_dir = os.path.join(tmp, ".tmp")

            sentinel = {"updated_at": "2026-11-28T15:32:00", "stocks": [{"code": "005930", "name": "삼성전자", "market": "KOSPI"}]}
            with open(uni_path, "w", encoding="utf-8") as fp:
                json.dump(sentinel, fp, ensure_ascii=False)

            # 3A: 유효 종목 40개 (< 50개) + state에 보유종목 20개가 있어도 덮어쓰기 중단해야 함
            with open(state_path, "w", encoding="utf-8") as fp:
                json.dump({
                    "bucket_a": {"positions": [{"code": f"7700{i:02d}", "name": f"H{i}", "qty": 1} for i in range(20)]},
                    "bucket_b": {"positions": []},
                }, fp)

            api_small = _build_fixture_api(n_kospi=20, n_kosdaq=20, include_junk=False)
            res = refresh_daily_universe(
                api=api_small,
                universe_path=uni_path,
                state_path=state_path,
                backup_dir=backup_dir,
            )
            self.assertFalse(res["saved"])
            self.assertEqual(res["status"], "ABORTED_INSUFFICIENT_CANDIDATES")
            self.assertEqual(res["valid_count"], 40)
            self.assertFalse(os.path.exists(backup_dir))
            with open(uni_path, "r", encoding="utf-8") as fp:
                self.assertEqual(json.load(fp), sentinel)

            # 3B: 키움 서버 장애/점검 시 예외 발생 & 기존 파일 유지
            api_down = _build_fixture_api(n_kospi=60, n_kosdaq=60, include_junk=False)
            api_down.real_client.conn_ok = False
            with self.assertRaises(KiwoomServerUnavailableError):
                refresh_daily_universe(
                    api=api_down,
                    universe_path=uni_path,
                    state_path=state_path,
                    backup_dir=backup_dir,
                )
            with open(uni_path, "r", encoding="utf-8") as fp:
                self.assertEqual(json.load(fp), sentinel)

    def test_04_daily_5lines_bot_prefers_universe_json_and_falls_back_to_traiding_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            uni_path = os.path.join(tmp, "daily_5lines_universe.json")
            state_path = os.path.join(tmp, "daily_5lines_state.json")
            plan_path = os.path.join(tmp, "daily_5lines_plan.json")

            with open(uni_path, "w", encoding="utf-8") as fp:
                json.dump({
                    "updated_at": "2026-12-05T15:32:00",
                    "stocks": [
                        {"code": "005930", "name": "삼성전자", "market": "KOSPI"},
                        {"code": "000660", "name": "SK하이닉스", "market": "KOSPI"},
                    ],
                }, fp, ensure_ascii=False)

            dummy_api = _DummyAdapter(None)
            bot1 = Daily5LinesBot(
                api=dummy_api,
                universe_path=uni_path,
                state_path=state_path,
                plan_path=plan_path,
            )
            self.assertEqual(bot1.universe_source, "daily_5lines_universe.json")
            self.assertEqual([u["code"] for u in bot1.universe], ["005930", "000660"])

            # JSON 파일 없으면 Traiding.csv(load_selected_100_universe) 폴백
            missing_path = os.path.join(tmp, "missing_universe.json")
            with patch(
                "execution.daily_5lines_bot.load_selected_100_universe",
                return_value=[{"code": "009580", "name": "무림P&P"}],
            ) as mock_fb:
                bot2 = Daily5LinesBot(
                    api=dummy_api,
                    universe_path=missing_path,
                    state_path=state_path,
                    plan_path=plan_path,
                )
            mock_fb.assert_called_once()
            self.assertEqual(bot2.universe_source, "Traiding.csv")
            self.assertEqual([u["code"] for u in bot2.universe], ["009580"])

    def test_05_cli_help_from_system32_cwd(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(CURRENT_DIR, "refresh_daily_universe.py"), "--help"],
            cwd=r"C:\Windows\System32",
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
