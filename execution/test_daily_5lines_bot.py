"""
test_daily_5lines_bot.py - 일봉 5대 변곡선 전략 5(3B+4B 50:50) 실전 봇 단위/통합 검증
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for _p in (PROJECT_ROOT, CURRENT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from execution.backtest_daily_5lines import precompute_daily_strategy_table  # noqa: E402
from execution.daily_5lines_bot import Daily5LinesBot, normalize_code  # noqa: E402


def _build_dates(n_days: int = 90, end_dt: datetime = datetime(2026, 12, 4)) -> list[str]:
    dates = pd.bdate_range(end=end_dt, periods=n_days)
    return [d.strftime("%Y%m%d") for d in dates]


def _make_daily_uptrend_pullback_df(n_days: int = 90, base_price: float = 10000.0) -> pd.DataFrame:
    """
    3B 일봉 눌림목(SMA5>20>60 정배열 + 최근 20일 관문선 돌파 + 당일 저가 기준선/세력선 ±2% 터치 양봉 마감)
    AND 4B(기준선·세력선 위 상승) 조건을 안정적으로 생성하는 테스트용 일봉 시계열.
    """
    dates = _build_dates(n_days)
    closes = [base_price * (1.0 + 0.002 * i) for i in range(60)]
    # 60~69: 피크 형성 후 눌림 → 일봉 기준선(theme_gijun) · 세력선 생성
    p60 = closes[-1]
    closes.extend([p60 * 1.03, p60 * 1.06, p60 * 1.02, p60 * 0.99, p60 * 1.00, p60 * 1.02, p60 * 1.03, p60 * 1.04, p60 * 1.05, p60 * 1.06])
    # 70~79: 일시 눌림 (TEMA5 < TEMA20 유도) → 80~88: 반등 돌파 (최근 20일 내 일봉 급등관문선 돌파 이력 생성)
    cur = closes[-1]
    for _ in range(7):
        cur = cur * 0.990
        closes.append(cur)
    while len(closes) < n_days - 1:
        cur = cur * 1.015
        closes.append(cur)

    rows = []
    for i, c in enumerate(closes):
        rows.append({
            "date": dates[i],
            "open": round(c * 0.995, 2),
            "high": round(c * 1.012, 2),
            "low": round(c * 0.990, 2),
            "close": round(c, 2),
            "volume": 250000 if i >= n_days - 10 else 100000,
            "trde_prica": 3000.0 if i >= n_days - 10 else 1200.0,
        })

    # 마지막 봉(D일)이 기준선 또는 세력선 ±2% 이내에 저가가 닿고 양봉 마감되도록 자동 보정
    df_tmp = pd.DataFrame(rows + [{
        "date": dates[-1],
        "open": round(cur * 0.995, 2),
        "high": round(cur * 1.02, 2),
        "low": round(cur * 0.985, 2),
        "close": round(cur * 1.012, 2),
        "volume": 350000,
        "trde_prica": 4000.0,
    }])
    tbl = precompute_daily_strategy_table(df_tmp)
    gijun_last = float(tbl["gijun"].iloc[-1] or 0.0)
    seryek_last = float(tbl["seryek"].iloc[-1] or 0.0)
    support = max(gijun_last, seryek_last) if max(gijun_last, seryek_last) > 0 else cur
    touch_low = round(support * 0.995, 2)
    final_close = round(max(support * 1.015, cur * 1.008), 2)
    final_open = round(min(final_close * 0.985, support * 1.002), 2)
    rows.append({
        "date": dates[-1],
        "open": final_open,
        "high": round(final_close * 1.008, 2),
        "low": touch_low,
        "close": final_close,
        "volume": 380000,
        "trde_prica": 4500.0,
    })
    return pd.DataFrame(rows)


def _make_daily_rot_only_df(n_days: int = 90, base_price: float = 20000.0, slope: float = 0.011) -> pd.DataFrame:
    """
    기준선·세력선 위에서 강하게 상승(±2% 눌림 터치 없이 20일 모멘텀 상위 기록 -> 4B 전용 후보).
    """
    dates = _build_dates(n_days)
    closes = [base_price * (1.0 + 0.002 * i) for i in range(60)]
    p60 = closes[-1]
    closes.extend([p60 * 1.04, p60 * 1.07, p60 * 1.03, p60 * 0.98, p60 * 1.00])
    cur = closes[-1]
    while len(closes) < n_days:
        cur = cur * (1.0 + slope)
        closes.append(cur)
    rows = []
    for i, c in enumerate(closes):
        # 마지막 봉 저가를 전일과 비슷하게 높아 지지선 ±2% 아래로 안 내려오도록 구성 (4B 전용)
        low_mult = 0.997 if i == n_days - 1 else 0.990
        rows.append({
            "date": dates[i],
            "open": round(c * 0.998, 2),
            "high": round(c * 1.015, 2),
            "low": round(c * low_mult, 2),
            "close": round(c, 2),
            "volume": 300000,
            "trde_prica": 5000.0,
        })
    return pd.DataFrame(rows)


def _make_daily_downtrend_df(n_days: int = 90, base_price: float = 15000.0) -> pd.DataFrame:
    """종가 < 20일 SMA 하락/이탈 종목."""
    dates = _build_dates(n_days)
    closes = [base_price * (1.0 + 0.002 * i) for i in range(70)]
    cur = closes[-1]
    while len(closes) < n_days:
        cur = cur * 0.975
        closes.append(cur)
    rows = []
    for i, c in enumerate(closes):
        rows.append({
            "date": dates[i],
            "open": round(c * 1.005, 2),
            "high": round(c * 1.01, 2),
            "low": round(c * 0.98, 2),
            "close": round(c, 2),
            "volume": 120000,
            "trde_prica": 1500.0,
        })
    return pd.DataFrame(rows)


class _FakeDailyBrokerAPI:
    def __init__(self, daily_map: dict[str, pd.DataFrame], cash_100: float = 10_000_000.0):
        self.daily_map = {normalize_code(k): v for k, v in daily_map.items()}
        self.cash_100 = float(cash_100)
        self.holdings: dict[str, dict] = {}
        self.live_prices: dict[str, float] = {
            cc: float(df["close"].iloc[-1]) for cc, df in self.daily_map.items() if not df.empty
        }
        self.orders: list[tuple] = []
        self.inv_calls: list[str] = []
        self.investor_map: dict[str, dict[str, int]] = {}
        self.last_holdings_fetch_ok = True

    def get_account_holdings(self) -> dict:
        return {k: dict(v) for k, v in self.holdings.items()}

    def get_orderable_cash_100pct(self) -> float:
        return self.cash_100

    def get_daily_candles(self, code: str) -> pd.DataFrame:
        cc = normalize_code(code)
        df = self.daily_map.get(cc)
        return df.copy() if df is not None else pd.DataFrame()

    def get_current_price(self, code: str) -> float:
        cc = normalize_code(code)
        return float(self.live_prices.get(cc, 0.0))

    def get_investor_net_buy(self, code: str) -> dict[str, int]:
        cc = normalize_code(code)
        self.inv_calls.append(cc)
        return dict(
            self.investor_map.get(
                cc,
                {"foreign_net_buy_krw_m": 2500, "inst_net_buy_krw_m": 1200, "retail_net_buy_krw_m": -3200, "program_net_buy_krw_m": 600},
            )
        )

    def place_buy_order(self, code: str, qty: int, price: float = 0.0, order_type: str = "03", exchange_override: str = "KRX"):
        cc = normalize_code(code)
        px = float(price or self.get_current_price(cc) or 10000.0)
        self.orders.append(("BUY", cc, int(qty), px, order_type, exchange_override))
        prev = self.holdings.get(cc, {"name": cc, "qty": 0, "buy_price": px, "current_price": px})
        prev["qty"] = int(prev.get("qty", 0)) + int(qty)
        prev["current_price"] = px
        self.holdings[cc] = prev
        self.cash_100 = max(0.0, self.cash_100 - int(qty) * px)
        return f"ORD_BUY_{len(self.orders)}"

    def place_sell_order(self, code: str, qty: int, price: float = 0.0, order_type: str = "03", exchange_override: str = "KRX"):
        cc = normalize_code(code)
        px = float(price or self.get_current_price(cc) or 10000.0)
        self.orders.append(("SELL", cc, int(qty), px, order_type, exchange_override))
        if cc in self.holdings:
            self.holdings[cc]["qty"] = max(0, int(self.holdings[cc]["qty"]) - int(qty))
        self.cash_100 += int(qty) * px
        return f"ORD_SELL_{len(self.orders)}"


class _FakeNewsAgent:
    def __init__(self, news_by_code: dict[str, list[str]]):
        self.news_by_code = news_by_code
        self.calls: list[str] = []

    def fetch_recent_headlines(self, code: str, limit: int = 5) -> list[str]:
        cc = normalize_code(code)
        self.calls.append(cc)
        return list(self.news_by_code.get(cc, ["대규모 수주 계약 체결"]))[:limit]


class TestDaily5LinesBot(unittest.TestCase):
    def _make_universe_10(self) -> tuple[list[dict[str, str]], dict[str, pd.DataFrame]]:
        # 10종목 중 7종목 상승(Breadth 70% >= 50%), 3종목 하락
        # 111111, 222222: 3B 눌림목 & 4B 가능
        # 333333, 444444, 555555, 666666, 777777: 4B 전용 고모멘텀 상승
        # 888888, 999999, 000010: 하락 종목 (20SMA 이탈)
        dmap = {
            "111111": _make_daily_uptrend_pullback_df(base_price=10000.0),
            "222222": _make_daily_uptrend_pullback_df(base_price=12000.0),
            "333333": _make_daily_rot_only_df(base_price=15000.0, slope=0.015),
            "444444": _make_daily_rot_only_df(base_price=18000.0, slope=0.013),
            "555555": _make_daily_rot_only_df(base_price=20000.0, slope=0.012),
            "666666": _make_daily_rot_only_df(base_price=22000.0, slope=0.010),
            "777777": _make_daily_rot_only_df(base_price=24000.0, slope=0.008),
            "888888": _make_daily_downtrend_df(base_price=14000.0),
            "999999": _make_daily_downtrend_df(base_price=16000.0),
            "000010": _make_daily_downtrend_df(base_price=18000.0),
        }
        universe = [{"code": c, "name": f"테스트_{c}"} for c in dmap]
        return universe, dmap

    def test_pullback_fixture_triggers_3b(self):
        df = _make_daily_uptrend_pullback_df()
        tbl = precompute_daily_strategy_table(df)
        self.assertTrue(bool(tbl.iloc[-1]["sig_pullback"]), f"Fixture must trigger 3B sig_pullback: {tbl.iloc[-1].to_dict()}")

    def test_breadth_below_50pct_blocks_all_new_buys(self):
        universe, dmap = self._make_universe_10()
        # 상승 4종목 / 하락 6종목 -> Breadth = 40% (< 50%)
        for weak_code in ("555555", "666666", "777777"):
            dmap[weak_code] = _make_daily_downtrend_df(base_price=15000.0)

        api = _FakeDailyBrokerAPI(dmap, cash_100=10_000_000.0)
        news = _FakeNewsAgent({})
        with tempfile.TemporaryDirectory() as tmp:
            bot = Daily5LinesBot(
                dry_run=True,
                api=api,
                universe=universe,
                state_path=os.path.join(tmp, "state.json"),
                plan_path=os.path.join(tmp, "plan.json"),
                news_agent=news,
            )
            plan = bot.run_plan(now_dt=datetime(2026, 12, 4, 15, 40), force_weekly_rebalance=True)
            self.assertAlmostEqual(plan["breadth_pct"], 40.0, delta=0.5)
            self.assertFalse(plan["breadth_passed"])
            self.assertEqual(plan["planned_buys"], [])
            # 신규 매수 차단 시 ka10059 / 뉴스 AI 호출도 0건이어야 함
            self.assertEqual(api.inv_calls, [])
            self.assertEqual(news.calls, [])

    def test_bucket_dedup_friday_rotation_ai_shadow_vs_veto_and_candidate_only_ka10059(self):
        universe, dmap = self._make_universe_10()
        # 111111, 222222 모두 3B 눌림 + 4B 적격이지만 Bucket A가 먼저 차지하면 Bucket B는 절대 중복 매수하지 않아야 함!
        api = _FakeDailyBrokerAPI(dmap, cash_100=10_000_000.0)
        news_bad_111111 = _FakeNewsAgent({
            "111111": ["대규모 주주배정 유상증자 결정 악재"],
            "222222": ["HBM 신규 대규모 수주 계약"],
            "333333": ["글로벌 반도체 단독 공급 계약"],
            "444444": ["어닝 서프라이즈 실적 발표"],
            "555555": ["신규 수출 계약 체결"],
        })

        with tempfile.TemporaryDirectory() as tmp:
            state_p = os.path.join(tmp, "state.json")
            plan_p = os.path.join(tmp, "plan.json")

            # Bucket B에 이미 보유 중인 종목 설정:
            # 666666(Top3에서 밀려 금요일 교체 대상), 888888(20SMA 이탈 매도 대상)
            # Bucket A에도 777777 보유 중(유지)
            api.holdings = {
                "666666": {"name": "테스트_666666", "qty": 11, "buy_price": 20000.0, "current_price": api.live_prices["666666"]},
                "888888": {"name": "테스트_888888", "qty": 11, "buy_price": 15000.0, "current_price": api.live_prices["888888"]},
                "777777": {"name": "테스트_777777", "qty": 11, "buy_price": 22000.0, "current_price": api.live_prices["777777"]},
            }

            bot_shadow = Daily5LinesBot(
                dry_run=True,
                enable_ai_veto=False,
                api=api,
                universe=universe,
                state_path=state_p,
                plan_path=plan_p,
                news_agent=news_bad_111111,
            )
            bot_shadow.state["bucket_a"]["positions"] = [
                {"code": "777777", "name": "테스트_777777", "bucket": "A", "strategy": "3B", "qty": 10, "orig_qty": 10, "marker_qty": 1, "entry_price": 22000.0, "entry_date": "20261201", "half_sold": False, "bep_armed": False}
            ]
            bot_shadow.state["bucket_b"]["positions"] = [
                {"code": "666666", "name": "테스트_666666", "bucket": "B", "strategy": "4B", "qty": 10, "orig_qty": 10, "marker_qty": 1, "entry_price": 20000.0, "entry_date": "20261127"},
                {"code": "888888", "name": "테스트_888888", "bucket": "B", "strategy": "4B", "qty": 10, "orig_qty": 10, "marker_qty": 1, "entry_price": 15000.0, "entry_date": "20261127"},
            ]
            bot_shadow._save_state()

            fri_dt = datetime(2026, 12, 4, 15, 40)  # 금요일
            plan_shadow = bot_shadow.run_plan(now_dt=fri_dt)
            self.assertTrue(plan_shadow["breadth_passed"])
            self.assertTrue(plan_shadow["is_friday"])

            sell_codes = {(s["bucket"], s["code"]): s["reason"] for s in plan_shadow["planned_sells"]}
            self.assertIn(("B", "888888"), sell_codes)
            self.assertIn("20일 SMA", sell_codes[("B", "888888")])
            self.assertIn(("B", "666666"), sell_codes)
            self.assertIn("주간 로테이션 교체", sell_codes[("B", "666666")])

            buys_a = [b["code"] for b in plan_shadow["planned_buys"] if b["bucket"] == "A"]
            buys_b = [b["code"] for b in plan_shadow["planned_buys"] if b["bucket"] == "B"]
            # Bucket A 슬롯 2개 비었으므로 111111, 222222 선정 (Shadow이므로 111111 악재라도 veto 기록만 남기고 유지)
            self.assertEqual(set(buys_a), {"111111", "222222"})
            # 두 버킷 간 중복 매수 없음 확인
            self.assertEqual(set(buys_a) & set(buys_b), set())
            # Bucket B는 A가 선점한 111111, 222222를 제외한 모멘텀 상위 3종목(333333, 444444, 555555) 선정
            self.assertEqual(set(buys_b), {"333333", "444444", "555555"})

            # AI Shadow veto 기록 확인
            bad_rec = next(b for b in plan_shadow["planned_buys"] if b["code"] == "111111")
            self.assertTrue(bad_rec["ai_eval"]["veto"])

            # ka10059 & 뉴스는 전체 10종목이 아니라 선정된 소수 후보 5종목에 대해서만 호출되어야 함
            self.assertEqual(len(api.inv_calls), 5)
            self.assertEqual(set(api.inv_calls), set(buys_a) | set(buys_b))
            self.assertEqual(set(news_bad_111111.calls), set(buys_a) | set(buys_b))

            # 이제 --enable-ai-veto 활성화 시 악재 종목 111111은 실제 매수 계획에서 제외!
            api.inv_calls.clear()
            news_bad_111111.calls.clear()
            bot_veto = Daily5LinesBot(
                dry_run=True,
                enable_ai_veto=True,
                api=api,
                universe=universe,
                state_path=state_p,
                plan_path=plan_p,
                news_agent=news_bad_111111,
            )
            plan_veto = bot_veto.run_plan(now_dt=fri_dt)
            buys_a_veto = [b["code"] for b in plan_veto["planned_buys"] if b["bucket"] == "A"]
            filtered_codes = [f["code"] for f in plan_veto["ai_filtered_out"]]
            self.assertNotIn("111111", buys_a_veto)
            self.assertIn("111111", filtered_codes)
            self.assertEqual(buys_a_veto, ["222222"])

            # 화요일(비-금요일) plan은 Bucket B 주간 로테이션 신규 매수를 생성하지 않아야 함
            tue_dt = datetime(2026, 12, 1, 15, 40)
            plan_tue = bot_veto.run_plan(now_dt=tue_dt)
            self.assertFalse(plan_tue["is_friday"])
            self.assertEqual([b for b in plan_tue["planned_buys"] if b["bucket"] == "B"], [])

    def test_end_to_end_dry_run_and_live_open_exec_intraday_guard_and_marker(self):
        universe, dmap = self._make_universe_10()
        # 222222에 기존 1주 마커 보유 상태 설정
        api = _FakeDailyBrokerAPI(dmap, cash_10_000_000 := 10_000_000.0)
        api.holdings["222222"] = {"name": "테스트_222222", "qty": 1, "buy_price": 12000.0, "current_price": api.live_prices["222222"]}
        news = _FakeNewsAgent({"111111": ["단독 공급 계약"], "222222": ["실적 서프라이즈"]})

        with tempfile.TemporaryDirectory() as tmp:
            state_p = os.path.join(tmp, "state.json")
            plan_p = os.path.join(tmp, "plan.json")

            # 1) --dry-run 기본 흐름: plan -> open-exec -> intraday-guard (실주문 0건!)
            bot_dry = Daily5LinesBot(
                dry_run=True,
                api=api,
                universe=universe,
                state_path=state_p,
                plan_path=plan_p,
                news_agent=news,
            )
            plan = bot_dry.run_plan(now_dt=datetime(2026, 12, 4, 15, 40))
            self.assertGreater(len(plan["planned_buys"]), 0)

            res_open_dry = bot_dry.run_open_exec(now_dt=datetime(2026, 12, 7, 9, 0, 30))
            self.assertEqual(res_open_dry["status"], "OK")
            self.assertTrue(res_open_dry["dry_run"])
            self.assertEqual(api.orders, [], "dry-run must NEVER place live broker orders")
            self.assertEqual(len(bot_dry.state["bucket_a"]["positions"]), 2)
            self.assertEqual(len(bot_dry.state["bucket_b"]["positions"]), 3)

            # 222222 기존 1주 마커 보존 기록 + 슬롯당 16.5% 예산 확인
            pos_222 = next(p for p in bot_dry.state["bucket_a"]["positions"] if p["code"] == "222222")
            self.assertEqual(pos_222["marker_qty"], 1)
            self.assertLessEqual(pos_222["qty"] * pos_222["entry_price"], cash_10_000_000 * 0.165 + 1.0)

            # 중복 open-exec 재실행 방지 검증
            dup_res = bot_dry.run_open_exec(now_dt=datetime(2026, 12, 7, 9, 1, 0))
            self.assertEqual(dup_res["status"], "SKIPPED_ALREADY_EXECUTED")

            # dry-run intraday-guard 전체(+8% 반분할 -> +1% 본전보호 -> -7%/-8% 손절) 모의 실행 및 실주문 0건 검증
            dry_g1 = bot_dry.run_intraday_guard_cycle(
                now_dt=datetime(2026, 12, 7, 10, 10),
                live_prices={"222222": round(pos_222["entry_price"] * 1.085)},
            )
            self.assertEqual(len(dry_g1["actions"]), 1)
            self.assertTrue(dry_g1["actions"][0]["partial"])
            dry_g2 = bot_dry.run_intraday_guard_cycle(
                now_dt=datetime(2026, 12, 7, 11, 10),
                live_prices={"222222": round(pos_222["entry_price"] * 1.008)},
            )
            self.assertIn("본전보호", dry_g2["actions"][0]["reason"])
            p_dry_111 = next(p for p in bot_dry.state["bucket_a"]["positions"] if p["code"] == "111111")
            p_dry_333 = next(p for p in bot_dry.state["bucket_b"]["positions"] if p["code"] == "333333")
            dry_g3 = bot_dry.run_intraday_guard_cycle(
                now_dt=datetime(2026, 12, 7, 13, 10),
                live_prices={
                    "111111": round(p_dry_111["entry_price"] * 0.925),
                    "333333": round(p_dry_333["entry_price"] * 0.915),
                },
            )
            self.assertEqual({a["code"] for a in dry_g3["actions"]}, {"111111", "333333"})
            self.assertEqual(api.orders, [], "dry-run intraday-guard must NEVER place live orders")

            # 2) --live 흐름 검증: 동일 plan을 force로 실전 체결 후 장중 +8% 반분할 -> +1% 본전보호 -> -7%/-8% 손절 검증
            api_live = _FakeDailyBrokerAPI(dmap, cash_100=10_000_000.0)
            api_live.holdings["222222"] = {"name": "테스트_222222", "qty": 1, "buy_price": 12000.0, "current_price": api_live.live_prices["222222"]}
            bot_live = Daily5LinesBot(
                dry_run=False,
                api=api_live,
                universe=universe,
                state_path=os.path.join(tmp, "live_state.json"),
                plan_path=plan_p,
                news_agent=news,
            )
            # open_exec_done 초기화 후 live open-exec 실행
            with open(plan_p, "r", encoding="utf-8") as fp:
                pl_d = json.load(fp)
            pl_d["open_exec_done"] = False
            with open(plan_p, "w", encoding="utf-8") as fp:
                json.dump(pl_d, fp, ensure_ascii=False)

            res_open_live = bot_live.run_open_exec(now_dt=datetime(2026, 12, 7, 9, 0, 30))
            self.assertEqual(res_open_live["status"], "OK")
            self.assertEqual(len(api_live.orders), 5)  # A 2종목 + B 3종목 = 5건 실주문 발송

            p_222 = next(p for p in bot_live.state["bucket_a"]["positions"] if p["code"] == "222222")
            p_111 = next(p for p in bot_live.state["bucket_a"]["positions"] if p["code"] == "111111")
            p_333 = next(p for p in bot_live.state["bucket_b"]["positions"] if p["code"] == "333333")
            qty_222_init = p_222["qty"]
            qty_111_init = p_111["qty"]
            qty_333_init = p_333["qty"]
            self.assertEqual(api_live.holdings["222222"]["qty"], 1 + qty_222_init)

            # (a) 장중 +8.5% 도달: 222222만 50% 반분할 익절 & bep_armed=True
            px_222_tp = round(p_222["entry_price"] * 1.085)
            g1 = bot_live.run_intraday_guard_cycle(
                now_dt=datetime(2026, 12, 7, 10, 15),
                live_prices={"222222": px_222_tp},
            )
            self.assertEqual(len(g1["actions"]), 1)
            act1 = g1["actions"][0]
            self.assertEqual(act1["code"], "222222")
            self.assertTrue(act1["partial"])
            self.assertEqual(act1["qty"], qty_222_init // 2)
            p_222_after = next(p for p in bot_live.state["bucket_a"]["positions"] if p["code"] == "222222")
            self.assertTrue(p_222_after["half_sold"])
            self.assertTrue(p_222_after["bep_armed"])
            self.assertEqual(p_222_after["qty"], qty_222_init - (qty_222_init // 2))

            # (b) 분할 후 수익이 +0.8%(<= +1.0%)로 회귀 -> 본전보호 전량 매도 AND 1주 마커 보존!
            px_222_bep = round(p_222["entry_price"] * 1.008)
            g2 = bot_live.run_intraday_guard_cycle(
                now_dt=datetime(2026, 12, 7, 11, 20),
                live_prices={"222222": px_222_bep},
            )
            self.assertEqual(len(g2["actions"]), 1)
            self.assertIn("본전보호", g2["actions"][0]["reason"])
            # 매도 후 계좌에는 1주 마커만 남아있어야 함!
            self.assertEqual(api_live.holdings["222222"]["qty"], 1)
            self.assertNotIn("222222", [p["code"] for p in bot_live.state["bucket_a"]["positions"]])

            # (c) -7.2% 하락 시: Bucket A(111111, -7.0% 캡) 즉시 손절, Bucket B(333333, -8.0% 캡) 보유 유지!
            px_111_sl = round(p_111["entry_price"] * 0.928)
            px_333_m72 = round(p_333["entry_price"] * 0.928)
            g3 = bot_live.run_intraday_guard_cycle(
                now_dt=datetime(2026, 12, 7, 13, 10),
                live_prices={"111111": px_111_sl, "333333": px_333_m72},
            )
            self.assertEqual(len(g3["actions"]), 1)
            self.assertEqual(g3["actions"][0]["code"], "111111")
            self.assertEqual(g3["actions"][0]["qty"], qty_111_init)
            self.assertIn("333333", [p["code"] for p in bot_live.state["bucket_b"]["positions"]])

            # (d) 333333 -8.2% 하락 -> Bucket B(-8.0% 캡) 즉시 손절
            px_333_sl = round(p_333["entry_price"] * 0.918)
            g4 = bot_live.run_intraday_guard_cycle(
                now_dt=datetime(2026, 12, 7, 14, 5),
                live_prices={"333333": px_333_sl},
            )
            self.assertEqual(len(g4["actions"]), 1)
            self.assertEqual(g4["actions"][0]["code"], "333333")
            self.assertEqual(g4["actions"][0]["qty"], qty_333_init)
            self.assertNotIn("333333", [p["code"] for p in bot_live.state["bucket_b"]["positions"]])

    def test_cli_dry_run_default_behavior(self):
        script = os.path.join(CURRENT_DIR, "daily_5lines_bot.py")
        proc = subprocess.run(
            [sys.executable, script, "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--mode", proc.stdout)
        self.assertIn("--dry-run", proc.stdout)
        self.assertIn("--live", proc.stdout)
        self.assertIn("--enable-ai-veto", proc.stdout)
        self.assertIn("--disable-market-filter", proc.stdout)
        self.assertIn("--below-ma20-scale", proc.stdout)
        self.assertIn("--market-crash-pct", proc.stdout)

    def _make_proxy_daily_df(
        self,
        closes: list[float],
        end_date: str = "2026-12-04",
        today_forming_bar: tuple[str, float, float] | None = None,
    ) -> pd.DataFrame:
        dates = pd.bdate_range(end=end_date, periods=len(closes))
        rows = []
        for d, c in zip(dates, closes):
            rows.append({
                "date": d.strftime("%Y-%m-%d"),
                "open": float(c),
                "high": float(c) * 1.005,
                "low": float(c) * 0.995,
                "close": float(c),
                "volume": 1_000_000,
            })
        if today_forming_bar is not None:
            t_date, t_open, t_close = today_forming_bar
            rows.append({
                "date": t_date,
                "open": float(t_open),
                "high": max(float(t_open), float(t_close)) * 1.002,
                "low": min(float(t_open), float(t_close)) * 0.998,
                "close": float(t_close),
                "volume": 300_000,
            })
        return pd.DataFrame(rows)

    def _run_plan_and_open_exec_scenario(
        self,
        *,
        dmap: dict[str, pd.DataFrame],
        universe: list[dict[str, str]],
        live_prices: dict[str, float] | None = None,
        enable_market_filter: bool = True,
        below_ma20_scale: float = 0.5,
        market_crash_pct: float = -1.5,
        seed_positions: dict | None = None,
        holdings: dict | None = None,
        weak_sell_code: str | None = None,
    ):
        api = _FakeDailyBrokerAPI(dmap, cash_100=10_000_000.0)
        if live_prices:
            api.live_prices.update(live_prices)
        if holdings:
            for k, v in holdings.items():
                api.holdings[normalize_code(k)] = dict(v)

        daily_calls: list[str] = []
        price_calls: list[str] = []
        orig_daily = api.get_daily_candles
        orig_price = api.get_current_price

        def wrapped_daily(code: str):
            daily_calls.append(normalize_code(code))
            return orig_daily(code)

        def wrapped_price(code: str):
            price_calls.append(normalize_code(code))
            return orig_price(code)

        api.get_daily_candles = wrapped_daily
        api.get_current_price = wrapped_price
        news = _FakeNewsAgent({})

        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "state.json")
            plan_path = os.path.join(tmp, "plan.json")
            if seed_positions is not None:
                import json as _json
                with open(state_path, "w", encoding="utf-8") as fp:
                    _json.dump(seed_positions, fp, ensure_ascii=False)

            bot = Daily5LinesBot(
                dry_run=False,
                api=api,
                universe=universe,
                state_path=state_path,
                plan_path=plan_path,
                news_agent=news,
                enable_market_filter=enable_market_filter,
                below_ma20_scale=below_ma20_scale,
                market_crash_pct=market_crash_pct,
            )
            plan = bot.run_plan(now_dt=datetime(2026, 12, 4, 15, 45), force_weekly_rebalance=True)
            daily_calls.clear()
            price_calls.clear()

            with self.assertLogs(level="INFO") as log_cm:
                exec_res = bot.run_open_exec(now_dt=datetime(2026, 12, 7, 9, 1))

            return {
                "api": api,
                "bot": bot,
                "plan": plan,
                "exec_res": exec_res,
                "daily_calls": daily_calls,
                "price_calls": price_calls,
                "logs": "\n".join(log_cm.output),
            }

    def test_market_index_filter_normal_above_ma20_and_proxy_isolation(self):
        universe, dmap = self._make_universe_10()
        # 111111 -> KOSPI(069500), 222222 -> KOSDAQ(229200), 333333 -> 미확인(기본값 229200)
        for u in universe:
            if u["code"] == "111111":
                u["market"] = "KOSPI"
            elif u["code"] == "222222":
                u["market"] = "KOSDAQ"
        # 유니버스에 프록시 ETF가 잘못 포함돼 있어도 plan/state/후보에서 완전 격리되어야 함
        universe.extend([
            {"code": "069500", "name": "KODEX 200", "market": "KOSPI"},
            {"code": "229200", "name": "KODEX 코스닥150", "market": "KOSDAQ"},
        ])
        # MA20 상단 & 당일 정상 장세(+0.5%)
        dmap["069500"] = self._make_proxy_daily_df([10000.0] * 24 + [10500.0])
        dmap["229200"] = self._make_proxy_daily_df([20000.0] * 24 + [21000.0])

        res = self._run_plan_and_open_exec_scenario(
            dmap=dmap,
            universe=universe,
            live_prices={"069500": 10550.0, "229200": 21100.0},
        )
        buys = res["exec_res"]["executed_buys"]
        buy_codes = [b["code"] for b in buys]
        self.assertIn("111111", buy_codes)
        self.assertIn("222222", buy_codes)
        self.assertNotIn("069500", buy_codes)
        self.assertNotIn("229200", buy_codes)
        plan_codes = {x["code"] for x in res["plan"].get("planned_buys", [])}
        self.assertFalse(plan_codes & {"069500", "229200"})
        # 100% 정상 매수 검증 (total_eq=10,000,000 * 16.5% = 1,650,000)
        qty_111 = next(b["qty"] for b in buys if b["code"] == "111111")
        px_111 = next(b["price"] for b in buys if b["code"] == "111111")
        self.assertEqual(qty_111, int(1_650_000.0 // px_111))

    def test_market_index_filter_below_ma20_scales_buy_budget_50pct_and_caches(self):
        universe, dmap = self._make_universe_10()
        universe = [
            dict(u, market="KOSPI" if u["code"] in {"111111", "222222"} else "KOSDAQ")
            for u in universe
        ]
        # 코스피 069500: 직전 완성 일봉 종가(9000) < MA20(10000), 오늘 장중 시가는 9050이지만 09:01에는 완성봉에서 제외!
        dmap["069500"] = self._make_proxy_daily_df(
            [10000.0] * 20 + [10000.0, 10000.0, 10000.0, 10000.0, 9000.0],
            today_forming_bar=("2026-12-07", 9050.0, 9060.0),
        )
        # 코스닥 229200: 20일선 상단 정상(100% 매수)
        dmap["229200"] = self._make_proxy_daily_df([20000.0] * 24 + [21000.0])

        res_norm = self._run_plan_and_open_exec_scenario(
            dmap=dict(dmap, **{"069500": self._make_proxy_daily_df([10000.0] * 24 + [10500.0])}),
            universe=universe,
            live_prices={"069500": 10550.0, "229200": 21050.0},
        )
        res_scaled = self._run_plan_and_open_exec_scenario(
            dmap=dmap,
            universe=universe,
            live_prices={"069500": 9060.0, "229200": 21050.0},
            below_ma20_scale=0.5,
        )
        norm_111 = next(b["qty"] for b in res_norm["exec_res"]["executed_buys"] if b["code"] == "111111")
        scaled_111 = next(b["qty"] for b in res_scaled["exec_res"]["executed_buys"] if b["code"] == "111111")
        norm_333 = next(b["qty"] for b in res_norm["exec_res"]["executed_buys"] if b["code"] == "333333")
        scaled_333 = next(b["qty"] for b in res_scaled["exec_res"]["executed_buys"] if b["code"] == "333333")

        # 069500(MA20 하단) 영향받는 KOSPI 111111은 50% 축소, 229200(MA20 상단) 영향받는 KOSDAQ 333333은 100% 유지
        self.assertAlmostEqual(scaled_111 / norm_111, 0.5, delta=0.05)
        self.assertEqual(scaled_333, norm_333)
        self.assertIn("DAILY_MARKET_MA20_SCALE", res_scaled["logs"])
        # 당일 1회 MA20 캐시 + 60초 TTL 캐시로 open_exec 다종목 평가 시 069500/229200 각 1회씩만 조회
        self.assertEqual(res_scaled["daily_calls"].count("069500"), 1)
        self.assertEqual(res_scaled["price_calls"].count("069500"), 1)
        self.assertEqual(res_scaled["daily_calls"].count("229200"), 1)
        self.assertEqual(res_scaled["price_calls"].count("229200"), 1)

        # below_ma20_scale=0.0 지정 시 KOSPI(111111, 222222)는 전액 차단, KOSDAQ(333333)는 정상 매수
        res_zero = self._run_plan_and_open_exec_scenario(
            dmap=dmap,
            universe=universe,
            live_prices={"069500": 9060.0, "229200": 21050.0},
            below_ma20_scale=0.0,
        )
        zero_codes = {b["code"] for b in res_zero["exec_res"]["executed_buys"]}
        self.assertNotIn("111111", zero_codes)
        self.assertNotIn("222222", zero_codes)
        self.assertIn("333333", zero_codes)

    def test_market_index_crash_blocks_buys_but_never_blocks_sells_or_sl(self):
        universe, dmap = self._make_universe_10()
        universe = [
            dict(u, market="KOSPI" if u["code"] in {"111111", "888888"} else "KOSDAQ")
            for u in universe
        ]
        # 888888(KOSPI)과 999999(KOSDAQ)를 기존 보유 종목으로 세팅 (20SMA 이탈 예정 매도 + 장중 손절 검증)
        dmap["069500"] = self._make_proxy_daily_df([10000.0] * 25)
        # 229200은 시가 대비 -1.6% 급락 검증(전일종가 20000 -> 시가 20300 -> 현재 19960 => 시가대비 -1.67%)
        dmap["229200"] = self._make_proxy_daily_df(
            [20000.0] * 25,
            today_forming_bar=("2026-12-07", 20300.0, 19960.0),
        )
        seed_state = {
            "bucket_a": {
                "strategy": "3B",
                "allocated_pct": 50.0,
                "slot_pct": 16.5,
                "max_slots": 3,
                "positions": [{
                    "code": "888888",
                    "name": "테스트_888888",
                    "bucket": "A",
                    "strategy": "3B",
                    "qty": 50,
                    "orig_qty": 50,
                    "marker_qty": 1,
                    "entry_price": 15000.0,
                    "entry_date": "20261201",
                    "half_sold": False,
                    "bep_armed": False,
                    "bep_floor_pct": 1.0,
                    "tp1_pct": 8.0,
                    "partial_ratio": 0.5,
                    "sl_pct": 7.0,
                }],
            },
            "bucket_b": {
                "strategy": "4B",
                "allocated_pct": 50.0,
                "slot_pct": 16.5,
                "max_slots": 3,
                "positions": [],
            },
            "sold_today": {},
            "trade_history": [],
            "last_plan_date": None,
            "last_open_exec_date": None,
        }
        holdings = {"888888": {"code": "888888", "name": "테스트_888888", "qty": 51, "current_price": 13500.0}}

        # 069500: 전일종가(10000) 대비 -2.0% (9800), 229200: 시가(20300) 대비 -1.67% (19960)
        res = self._run_plan_and_open_exec_scenario(
            dmap=dmap,
            universe=universe,
            live_prices={"069500": 9800.0, "229200": 19960.0},
            seed_positions=seed_state,
            holdings=holdings,
        )
        # 양쪽 시장 모두 급락장 차단 -> 신규 매수는 0건!
        self.assertEqual(res["exec_res"]["executed_buys"], [])
        self.assertIn("DAILY_MARKET_INDEX_BLOCK", res["logs"])
        # 기존 보유 888888 (20SMA 이탈 예정 매도)는 지수 폭락과 무관하게 정상 청산!
        sell_codes = [s["code"] for s in res["exec_res"]["executed_sells"]]
        self.assertIn("888888", sell_codes)

        # 장중 손절(run_intraday_guard_cycle)도 지수 폭락 상태에서 정상 체결 확인!
        res["bot"].state["bucket_a"]["positions"].append({
            "code": "222222",
            "name": "테스트_222222",
            "bucket": "A",
            "strategy": "3B",
            "qty": 20,
            "orig_qty": 20,
            "marker_qty": 0,
            "entry_price": 10000.0,
            "entry_date": "20261204",
            "half_sold": False,
            "bep_armed": False,
            "bep_floor_pct": 1.0,
            "tp1_pct": 8.0,
            "partial_ratio": 0.5,
            "sl_pct": 7.0,
        })
        res["api"].holdings["222222"] = {"code": "222222", "qty": 20, "current_price": 9200.0}
        guard_res = res["bot"].run_intraday_guard_cycle(
            now_dt=datetime(2026, 12, 7, 10, 30),
            live_prices={"222222": 9200.0},
        )
        self.assertEqual(len(guard_res["actions"]), 1)
        self.assertEqual(guard_res["actions"][0]["code"], "222222")

    def test_disable_market_filter_and_rest_fallback_and_60s_ttl_clock(self):
        universe, dmap = self._make_universe_10()
        universe = [dict(u, market="KOSPI") for u in universe]
        # 폭락장(-3.0%) + MA20 하단이어도 --disable-market-filter 시 100% 정상 매수 & 프록시 미조회!
        dmap["069500"] = self._make_proxy_daily_df([10000.0] * 24 + [9000.0])
        res_disabled = self._run_plan_and_open_exec_scenario(
            dmap=dmap,
            universe=universe,
            live_prices={"069500": 8730.0},
            enable_market_filter=False,
        )
        self.assertGreater(len(res_disabled["exec_res"]["executed_buys"]), 0)
        self.assertEqual(res_disabled["daily_calls"].count("069500"), 0)
        self.assertEqual(res_disabled["price_calls"].count("069500"), 0)

        # REST 예외 및 데이터 부족(<20봉) 시 안전 폴백 (봇 중단 금지, 100% 정상 매수 유지)
        api_err = _FakeDailyBrokerAPI(dmap, cash_100=10_000_000.0)
        api_err.daily_map["069500"] = self._make_proxy_daily_df([10000.0] * 10)  # < 20봉
        orig_price_fn = api_err.get_current_price

        def broken_proxy_price(code: str):
            if normalize_code(code) in {"069500", "229200"}:
                raise RuntimeError("mock REST timeout")
            return orig_price_fn(code)

        api_err.get_current_price = broken_proxy_price
        with tempfile.TemporaryDirectory() as tmp:
            bot_err = Daily5LinesBot(
                dry_run=True,
                api=api_err,
                universe=universe,
                state_path=os.path.join(tmp, "state.json"),
                plan_path=os.path.join(tmp, "plan.json"),
                news_agent=_FakeNewsAgent({}),
            )
            bot_err.run_plan(now_dt=datetime(2026, 12, 4, 15, 45), force_weekly_rebalance=True)
            with self.assertLogs(level="WARNING") as warn_cm:
                err_exec = bot_err.run_open_exec(now_dt=datetime(2026, 12, 7, 9, 1))
            self.assertGreater(len(err_exec["executed_buys"]), 0)
            self.assertIn("안전 폴백", "\n".join(warn_cm.output))

        # 60초 TTL 캐시 검증: 동일 일자 내 30초 후 재호출=캐시 히트, 65초 후=시세만 갱신(일봉 MA20은 당일 1회 유지)
        fake_mono = [1000.0]
        api_ttl = _FakeDailyBrokerAPI(dmap, cash_100=10_000_000.0)
        api_ttl.daily_map["069500"] = self._make_proxy_daily_df([10000.0] * 25)
        api_ttl.live_prices["069500"] = 10020.0
        ttl_daily_cnt = [0]
        ttl_price_cnt = [0]
        orig_ttl_daily = api_ttl.get_daily_candles
        orig_ttl_price = api_ttl.get_current_price

        def count_daily(code: str):
            if normalize_code(code) == "069500":
                ttl_daily_cnt[0] += 1
            return orig_ttl_daily(code)

        def count_price(code: str):
            if normalize_code(code) == "069500":
                ttl_price_cnt[0] += 1
            return orig_ttl_price(code)

        api_ttl.get_daily_candles = count_daily
        api_ttl.get_current_price = count_price
        with tempfile.TemporaryDirectory() as tmp:
            bot_ttl = Daily5LinesBot(
                dry_run=True,
                api=api_ttl,
                universe=universe,
                state_path=os.path.join(tmp, "state.json"),
                plan_path=os.path.join(tmp, "plan.json"),
                news_agent=_FakeNewsAgent({}),
            )
            bot_ttl.market_index_filter._clock_fn = lambda: fake_mono[0]
            d1 = bot_ttl.market_index_filter.evaluate_buy("111111", now=datetime(2026, 12, 7, 9, 1))
            self.assertTrue(d1["allowed"])
            fake_mono[0] += 30.0
            d2 = bot_ttl.market_index_filter.evaluate_buy("111111", now=datetime(2026, 12, 7, 9, 1, 30))
            self.assertTrue(d2["allowed"])
            self.assertEqual(ttl_daily_cnt[0], 1)
            self.assertEqual(ttl_price_cnt[0], 1)
            fake_mono[0] += 35.0  # 누적 +65초 -> quote TTL 만료, 장중 -2% 급락 반영
            api_ttl.live_prices["069500"] = 9800.0
            d3 = bot_ttl.market_index_filter.evaluate_buy("111111", now=datetime(2026, 12, 7, 9, 2, 5))
            self.assertFalse(d3["allowed"])
            self.assertEqual(d3["reason"], "DAILY_MARKET_INDEX_BLOCK")
            self.assertEqual(ttl_daily_cnt[0], 1)  # 일봉 MA20은 여전히 당일 1회!
            self.assertEqual(ttl_price_cnt[0], 2)

    def test_intraday_guard_no_duplicate_holdings_calls_and_ka10001_dryrun_tracking(self):
        universe, dmap = self._make_universe_10()
        api = _FakeDailyBrokerAPI(dmap, cash_100=10_000_000.0)
        holdings_calls = [0]
        ka10001_calls: list[str] = []
        orig_get_holdings = api.get_account_holdings

        def tracked_get_holdings():
            holdings_calls[0] += 1
            return orig_get_holdings()

        def fail_if_duplicate_acnt_price(code: str):
            raise AssertionError(f"RealAPIAdapter 환경에서 중복 /api/dostk/acnt 유발 get_current_price({code}) 호출 금지")

        class _FakeStockInfoAPI:
            def basic_stock_information_request_ka10001(self, stock_code: str):
                cc = normalize_code(stock_code)
                ka10001_calls.append(cc)
                if cc == "222222":
                    # 미보유(--dry-run 가상 포지션)의 실시간 -7.5% 하락 -> 3B 손절 검증
                    return {"return_code": 0, "cur_prc": "-9250"}
                return {"return_code": 0, "cur_prc": "10000"}

        class _FakeRealClient:
            stock_info_api = _FakeStockInfoAPI()

        api.get_account_holdings = tracked_get_holdings
        api.get_current_price = fail_if_duplicate_acnt_price
        api.real_client = _FakeRealClient()
        # 111111은 실보유 잔고에 있음 -> holdings["111111"]["current_price"] 재사용 (HTTP 0회)
        api.holdings["111111"] = {"name": "테스트_111111", "qty": 10, "buy_price": 10000.0, "current_price": 10100.0}

        with tempfile.TemporaryDirectory() as tmp:
            import json as _json
            state_path = os.path.join(tmp, "state.json")
            with open(state_path, "w", encoding="utf-8") as fp:
                _json.dump({
                    "bucket_a": {
                        "strategy": "3B",
                        "allocated_pct": 50.0,
                        "max_slots": 3,
                        "slot_pct": 16.5,
                        "positions": [
                            {
                                "code": "111111",
                                "name": "테스트_111111",
                                "bucket": "A",
                                "strategy": "3B",
                                "qty": 10,
                                "orig_qty": 10,
                                "marker_qty": 0,
                                "entry_price": 10000.0,
                                "entry_date": "20261207",
                                "half_sold": False,
                                "bep_armed": False,
                                "bep_floor_pct": 1.0,
                                "tp1_pct": 8.0,
                                "partial_ratio": 0.5,
                                "sl_pct": 7.0,
                            },
                            {
                                "code": "222222",
                                "name": "테스트_222222",
                                "bucket": "A",
                                "strategy": "3B",
                                "qty": 10,
                                "orig_qty": 10,
                                "marker_qty": 0,
                                "entry_price": 10000.0,
                                "entry_date": "20261207",
                                "half_sold": False,
                                "bep_armed": False,
                                "bep_floor_pct": 1.0,
                                "tp1_pct": 8.0,
                                "partial_ratio": 0.5,
                                "sl_pct": 7.0,
                            },
                        ],
                    },
                    "bucket_b": {"strategy": "4B", "allocated_pct": 50.0, "max_slots": 3, "slot_pct": 16.5, "positions": []},
                    "sold_today": [],
                    "sold_today_date": "20261207",
                    "last_plan_date": "20261205",
                    "last_open_exec_date": "20261207",
                    "trade_history": [],
                }, fp, ensure_ascii=False)

            bot = Daily5LinesBot(
                dry_run=True,
                api=api,
                universe=universe,
                state_path=state_path,
                plan_path=os.path.join(tmp, "plan.json"),
                news_agent=_FakeNewsAgent({}),
            )
            res = bot.run_intraday_guard_cycle(now_dt=datetime(2026, 12, 7, 10, 20))
            self.assertEqual(holdings_calls[0], 1)  # 사이클당 잔고 조회(/api/dostk/acnt) 정확히 1회만!
            self.assertEqual(ka10001_calls, ["222222"])  # 보유중 111111은 holdings 재사용, 미보유 222222만 ka10001 조회!
            self.assertEqual(len(res["actions"]), 1)
            self.assertEqual(res["actions"][0]["code"], "222222")
            self.assertIn("하드손절", res["actions"][0]["reason"])

    def test_layer1_soft_ranking_bonus_and_non_blocking(self):
        """Layer 1 업종 RS + 테마 점수가 차단 없이 순위 가산점 및 AI 컨텍스트로만 반영되는지 검증."""
        universe, dmap = self._make_universe_10()
        for row in universe:
            row["market"] = "KOSPI"
            if row["code"] == "111111":
                row["inds_cd"] = "126"
                row["inds_nm"] = "운송장비/부품"
            else:
                row["inds_cd"] = "027"
                row["inds_nm"] = "금융"
        api = _FakeDailyBrokerAPI(dmap, cash_100=10_000_000.0)

        with tempfile.TemporaryDirectory() as tmp:
            import json as _json
            s1_path = os.path.join(tmp, "stage1_overnight_catalyst_20261201.json")
            with open(s1_path, "w", encoding="utf-8") as fp:
                _json.dump({
                    "candidates": [
                        {
                            "code": "111111",
                            "stage1_score": 48.0,
                            "theme_match": {"theme_score": 80.0, "krx_theme_nm": "조선_MRO"},
                            "sector_rs": {"passed": True, "rs_swing": 10.5, "inds_cd": "126", "inds_nm": "운송장비/부품"},
                        },
                        {
                            "code": "222222",
                            "stage1_score": 12.0,
                            "theme_match": {"theme_score": 0.0},
                            "sector_rs": {"passed": False, "rs_swing": -3.2, "inds_cd": "027", "inds_nm": "금융"},
                        },
                    ],
                    "sector_rs_summary": {"passed_sectors": [{"inds_cd": "126", "inds_nm": "운송장비/부품", "rs_swing": 10.5}]},
                }, fp, ensure_ascii=False)

            bot = Daily5LinesBot(
                dry_run=True,
                enable_ai_veto=False,
                api=api,
                universe=universe,
                state_path=os.path.join(tmp, "state.json"),
                plan_path=os.path.join(tmp, "plan.json"),
                stage1_dir=tmp,
                news_agent=_FakeNewsAgent({}),
                ai_client=None,
                enable_market_filter=False,
            )
            plan = bot.run_plan(now_dt=datetime(2026, 12, 1, 15, 45), force_weekly_rebalance=False)
            buys = [b for b in plan["planned_buys"] if b["bucket"] == "A"]
            self.assertEqual([b["code"] for b in buys], ["111111", "222222"])  # 222222도 차단되지 않고 2순위로 생존
            self.assertEqual(buys[0]["layer1_bonus"], 9.0)  # +5.0(업종RS) + 4.0(테마80점/20)
            self.assertEqual(buys[1]["layer1_bonus"], 0.0)
            self.assertGreater(buys[0]["score"], buys[1]["score"])
            self.assertIn("운송장비/부품", buys[0]["ai_eval"]["sector_peers_summary"])
            self.assertIn("업종RS통과", buys[0]["ai_eval"]["sector_peers_summary"])
            self.assertTrue(plan["layer1_summary"]["stage1_loaded"])


if __name__ == "__main__":
    unittest.main()
