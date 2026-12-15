"""
test_scalp_120t_bot.py - 조건검색 기반 120틱 단타 봇(scalp_120t_bot.py) 종합 검증 테스트
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections import deque
from datetime import datetime, time as dtime, timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for _p in (PROJECT_ROOT, CURRENT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from execution.scalp_120t_bot import (  # noqa: E402
    MARKET_INDEX_PROXY_CODES,
    MarketIndexFilter,
    Scalp120tBot,
    calc_tick_pct,
    check_120t_entry_filter,
    check_exit_signal,
    compute_entry_stop_price,
    is_overheated_entry,
    is_rest_quiet_window,
    snap_price_to_krx_tick,
    to_hhmmss,
)


class _DummyAPI:
    def __init__(self, orderable_cash: float = 10_000_000.0):
        self.orderable_cash = float(orderable_cash)
        self.prices = {}
        self.daily_dfs = {}
        self.m60_dfs = {}
        self.m30_dfs = {}
        self.m5_dfs = {}
        self.m2_dfs = {}
        self.m1_dfs = {}
        self.t120_dfs = {}
        self.markets = {}
        self.holdings = {}
        self.holdings_calls = 0
        self.last_holdings_fetch_ok = True
        self.filled_orders = []
        self.last_filled_orders_fetch_ok = True
        self.unfilled_orders = []
        self.buy_calls = []
        self.sell_calls = []
        self.cancel_calls = []
        self.real_client = None

    def get_orderable_cash_100pct(self) -> float:
        return self.orderable_cash

    def get_current_price(self, code: str) -> float:
        return float(self.prices.get(code, 0.0))

    def get_stock_name(self, code: str) -> str:
        return f"테스트_{code}"

    def get_daily_candles(self, code: str) -> pd.DataFrame:
        return self.daily_dfs.get(code, pd.DataFrame())

    def get_60m_candles(self, code: str) -> pd.DataFrame:
        return self.m60_dfs.get(code, pd.DataFrame())

    def get_30m_candles(self, code: str) -> pd.DataFrame:
        return self.m30_dfs.get(code, pd.DataFrame())

    def get_5m_candles(self, code: str) -> pd.DataFrame:
        return self.m5_dfs.get(code, pd.DataFrame())

    def get_2m_candles(self, code: str) -> pd.DataFrame:
        return self.m2_dfs.get(code, pd.DataFrame())

    def get_1m_candles(self, code: str) -> pd.DataFrame:
        return self.m1_dfs.get(code, pd.DataFrame())

    def get_120t_candles(self, code: str) -> pd.DataFrame:
        return self.t120_dfs.get(code, pd.DataFrame())

    def get_account_holdings(self) -> dict:
        self.holdings_calls += 1
        return {k: dict(v) for k, v in self.holdings.items()}

    def get_today_filled_orders(self) -> list:
        return list(self.filled_orders)

    def get_unexecuted_orders(self) -> list:
        return list(self.unfilled_orders)

    def cancel_order(self, order_no: str, stock_code: str, qty: int, exchange_override: str = None):
        self.cancel_calls.append((order_no, stock_code, qty, exchange_override))
        self.unfilled_orders = [u for u in self.unfilled_orders if str(u.get("order_no", "")) != str(order_no)]
        return {"return_code": 0}

    def place_buy_order(self, stock_code: str, qty: int, price: float, order_type: str = "03", exchange_override: str = None):
        self.buy_calls.append((stock_code, qty, price, order_type))
        return f"ORD_BUY_{len(self.buy_calls)}"

    def place_sell_order(self, stock_code: str, qty: int, price: float, order_type: str = "03", exchange_override: str = None):
        self.sell_calls.append((stock_code, qty, price, order_type))
        return f"ORD_SELL_{len(self.sell_calls)}"


class _DummyWSClient:
    def __init__(self):
        self.connected = True
        self._subscribed_tick_codes = set()
        self._last_top10_sync_key = None
        self._focus_ob_code = None
        self.top10_sync_calls = []
        self.focus_ob_calls = []

    def sync_top10_stream_sync(self, codes: list, exchange_hint: str = "KRX"):
        self.top10_sync_calls.append((list(codes), exchange_hint))
        self._last_top10_sync_key = (tuple(codes), exchange_hint)

    def subscribe_focus_orderbook_sync(self, code: str, exchange_hint: str = "KRX"):
        self.focus_ob_calls.append((code, exchange_hint))
        self._focus_ob_code = (code, exchange_hint)

    def simulate_reconnect_reset(self):
        self._subscribed_tick_codes.clear()
        self._last_top10_sync_key = None
        self._focus_ob_code = None


def _make_gate_above_df(n: int = 40, gate_base: float = 10000.0, final_price: float = 10500.0, freq: str = "2min") -> pd.DataFrame:
    """TEMA 5-20 골든크로스(theme_gate)가 형성되고 종가가 그 위(final_price)에 있는 데이터프레임."""
    closes = (
        list(np.linspace(gate_base * 1.03, gate_base * 0.96, 15))
        + list(np.linspace(gate_base * 0.96, gate_base * 1.03, 12))
        + list(np.linspace(gate_base * 1.03, final_price, n - 27))
    )
    times = pd.date_range("2026-12-05 09:00:00", periods=len(closes), freq=freq)
    return pd.DataFrame({
        "open": [c * 0.997 for c in closes],
        "high": [c * 1.003 for c in closes],
        "low": [c * 0.995 for c in closes],
        "close": closes,
        "volume": [10000] * len(closes),
    }, index=times)


def _make_120t_sma10_60_gc_df(entry_price: float = 10500.0) -> pd.DataFrame:
    """
    120틱 단순 10-60 골든크로스(최근 1봉전 SMA10 > SMA60 교차, TEMA60>TEMA120 우상향, 이격 정상) 시계열.
    """
    scale = float(entry_price) / 10500.0 if entry_price else 1.0
    closes = (
        [10500.0 * scale] * 65
        + [(10500.0 - 4.0 * i) * scale for i in range(40)]
        + [(10340.0 + 10.0 * i) * scale for i in range(16)]
    )
    t0 = datetime(2026, 12, 5, 9, 5, 0)
    return pd.DataFrame([
        {
            "time": (t0 + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": round(c * 0.999, 2),
            "high": round(c * 1.002, 2),
            "low": round(c * 0.998, 2),
            "close": round(c, 2),
            "volume": 5000,
        }
        for i, c in enumerate(closes)
    ])


def _make_120t_sma10_wma_valuewhen_df(
    entry_price: float = 10500.0,
    prior_low_mult: float = 0.992,
) -> pd.DataFrame:
    """
    120틱 매수 수식1(SMA10 × ValueWhen(CrossUp(WMA5, WMA20), WMA5) 상향돌파 & SMA40 <= C < SMA120)
    검증용 결정론적 121봉 시계열 (SMA10 ~= 0.9907 * entry_price, WMA60 이격 ~+2.29%).
    """
    scale = float(entry_price) / 10500.0 if entry_price else 1.0
    closes = (
        [11500.0 * scale] * 66
        + [9850.0 * scale] * 22
        + [(9900.0 + 45.0 * i) * scale for i in range(12)]
        + [10450.0 * scale] * 6
        + [10380.0 * scale] * 6
        + [
            c * scale
            for c in (10360.0, 10370.0, 10385.0, 10450.0, 10400.0, 10390.0, 10390.0, 10395.0)
        ]
        + [float(entry_price)]
    )
    t0 = datetime(2026, 12, 5, 9, 5, 0)
    rows = []
    n_tot = len(closes)
    for i, c in enumerate(closes):
        low_px = round(float(entry_price) * float(prior_low_mult), 2) if i == n_tot - 2 else round(c * 0.998, 2)
        rows.append({
            "time": (t0 + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": round(c * 0.999, 2),
            "high": round(c * 1.002, 2),
            "low": low_px,
            "close": round(c, 2),
            "volume": 5000,
        })
    return pd.DataFrame(rows)


def _make_120t_sma10_20_gc_df(entry_price: float = 10500.0) -> pd.DataFrame:
    """
    120틱 매수 수식2(CrossUp(SMA10, SMA20) && C < SMA120, 수식1·3은 미충족) 전용 결정론적 123봉 시계열.
    entry_price=10500.0 기준 SMA10 = 10410.0, SMA20 = 10404.0, C < SMA40, C < SMA120(~11,154), S60 하락 유지.
    """
    scale = float(entry_price) / 10500.0 if entry_price else 1.0
    closes = (
        [10000.0 * scale] * 50
        + [12500.0 * scale] * 52
        + [10420.0 * scale] * 10
        + [10200.0 * scale]
        + [10400.0 * scale] * 9
        + [float(entry_price)]
    )
    t0 = datetime(2026, 12, 5, 9, 10, 0)
    return pd.DataFrame([
        {
            "time": (t0 + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": round(c * 0.999, 2),
            "high": round(c * 1.002, 2),
            "low": round(c * 0.998, 2),
            "close": round(c, 2),
            "volume": 5000,
        }
        for i, c in enumerate(closes)
    ])


def _make_120t_sma40_60_dc_turn_df(
    entry_price: float = 10050.0,
    low_early_for_sma120: bool = False,
) -> pd.DataFrame:
    """
    120틱 매수 수식3(SMA40-60 DC 이후 두 선 하락 추세 중 SMA60 상승 전환, 수식1·2는 미충족) 122봉 시계열.
    entry_price=10050.0 기준 SMA10 = 9999.6(스냅 9,990), S40 < S60 하락 중 S60 상승 전환.
    """
    scale = float(entry_price) / 10050.0 if entry_price else 1.0
    early = 9600.0 if low_early_for_sma120 else 10500.0
    closes = (
        [early * scale] * 55
        + [10400.0 * scale] * 6
        + [9700.0 * scale] * 2
        + [10800.0 * scale] * 19
        + [(10300.0 - 9.0 * i) * scale for i in range(39)]
        + [float(entry_price)]
    )
    t0 = datetime(2026, 12, 5, 9, 20, 0)
    return pd.DataFrame([
        {
            "time": (t0 + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": round(c * 0.999, 2),
            "high": round(c * 1.002, 2),
            "low": round(c * 0.998, 2),
            "close": round(c, 2),
            "volume": 5000,
        }
        for i, c in enumerate(closes)
    ])


def _make_120t_vwap_sma3_5_gc_df(entry_price: float = 10500.0) -> pd.DataFrame:
    """
    120틱 VWAP 안착 + 마지막 봉에서 SMA3 > SMA5 첫 전환(curr_ok=True, prev_ok=False)을 형성하는 120틱 봉.
    """
    scale = float(entry_price) / 10500.0 if entry_price else 1.0
    closes = (
        [10500.0 * scale] * 65
        + [(10500.0 - 4.0 * i) * scale for i in range(40)]
        + [(10340.0 + 10.0 * i) * scale for i in range(11)]
        + [c * scale for c in (10440.0, 10435.0, 10430.0, 10425.0, 10420.0, 10490.0)]
    )
    t0 = datetime(2026, 12, 5, 9, 5, 0)
    return pd.DataFrame([
        {
            "time": (t0 + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": round(c * 0.999, 2),
            "high": round(c * 1.002, 2),
            "low": round(c * 0.998, 2),
            "close": round(c, 2),
            "volume": 5000,
        }
        for i, c in enumerate(closes)
    ])


def _make_120t_sma10_60_dc_df(base_price: float = 10000.0) -> pd.DataFrame:
    """120틱 단순 10 > 60 상승 후 마지막 구간에서 단순 10 < 60 데드크로스로 꺾이는 120틱 봉."""
    closes = (
        [base_price] * 50
        + [base_price + 20.0 * i for i in range(60)]
        + [base_price + 1100.0 - 95.0 * i for i in range(12)]
    )
    t0 = datetime(2026, 12, 5, 9, 10, 0)
    return pd.DataFrame([
        {
            "time": (t0 + timedelta(seconds=5 * i)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": round(c * 1.001, 2),
            "high": round(c * 1.003, 2),
            "low": round(c * 0.997, 2),
            "close": round(c, 2),
            "volume": 3000,
        }
        for i, c in enumerate(closes)
    ])


def _seed_strong_orderflow_and_accel(bot: Scalp120tBot, code: str, price: float, now_dt: datetime, n_ticks: int = 32) -> None:
    """rvp_60s >= 120% 및 3초 가속도 >= 30 충족하도록 0B 매수체결 틱 주입."""
    t_end = now_dt.timestamp()
    for i in range(n_ticks):
        # 첫 틱은 coverage >= 35s 확보용 40초 전, 이후 최근 2초 내 31건 집중 체결
        tick_ts = (t_end - 40.0) if i == 0 else (t_end - 1.5 + i * 0.03)
        tick_dt = datetime.fromtimestamp(tick_ts)
        bot.on_real_tick(
            {
                "code": code,
                "exchange": "KRX",
                "price": price,
                "qty": 500,
                "raw_15": "+500",
                "accum_volume": 10000 + (i + 1) * 500,
                "time": tick_dt.strftime("%H%M%S"),
                "gangdo": 150.0,
            },
            now_dt=tick_dt,
            now_ts=tick_ts,
        )


class TestScalp120tBot(unittest.TestCase):
    def _new_bot(self, tmp: str, api=None, **kwargs) -> Scalp120tBot:
        kwargs.setdefault("universe_path", os.path.join(tmp, "universe.json"))
        kwargs.setdefault("chart_timeframe", "120t")
        kwargs.setdefault("entry_formula", "legacy")
        kwargs.setdefault("block_reverse_alignment", False)
        kwargs.setdefault("require_flow_all_trades", False)
        return Scalp120tBot(
            api=api or _DummyAPI(),
            enable_ws=False,
            state_path=os.path.join(tmp, "scalp_120t_state.json"),
            daily5_state_path=os.path.join(tmp, "daily_5lines_state.json"),
            daily5_plan_path=os.path.join(tmp, "daily_5lines_plan.json"),
            tick_cache_dir=os.path.join(tmp, "tick_cache"),
            log_dir=os.path.join(tmp, "logs"),
            **kwargs,
        )

    def test_01_condition_insert_daily5_isolation_and_tick_pct_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "daily_5lines_state.json"), "w", encoding="utf-8") as fp:
                json.dump({
                    "bucket_a": {"positions": [{"code": "005930", "name": "삼성전자", "qty": 10}]},
                    "bucket_b": {"positions": [{"code": "247540", "name": "에코프로비엠", "qty": 5}]},
                }, fp)
            with open(os.path.join(tmp, "daily_5lines_plan.json"), "w", encoding="utf-8") as fp:
                json.dump({
                    "open_exec_done": False,
                    "planned_buys": [{"code": "000660", "name": "SK하이닉스"}],
                }, fp)

            bot = self._new_bot(tmp, min_price=1000.0, max_tick_pct=0.255)

            # 일봉 봇 보유 및 매수 예정 종목 무조건 제외
            self.assertFalse(bot.on_condition_insert("005930", "Traiding", price_hint=70000.0, name_hint="삼성전자"))
            self.assertFalse(bot.on_condition_insert("247540", "Traiding", price_hint=150000.0, name_hint="에코프로비엠"))
            self.assertFalse(bot.on_condition_insert("000660", "Traiding", price_hint=200000.0, name_hint="SK하이닉스"))

            # 기본(규제 해제) 봇은 동전주/고호가 규제도 적용하지 않음 확인
            with tempfile.TemporaryDirectory() as tmp_noreg:
                bot_noreg = self._new_bot(tmp_noreg)
                self.assertEqual(bot_noreg.min_price, 0.0)
                self.assertEqual(bot_noreg.max_tick_pct, 0.0)
                self.assertTrue(bot_noreg.on_condition_insert("300010", "Traiding", price_hint=900.0, name_hint="동전주"))

            # ETF / 우선주 / 명시적 min_price=1,000원 미만 / 1호가 > max_tick_pct(0.255%, 엄격 0.20%) 제외
            self.assertFalse(bot.on_condition_insert("069500", "Traiding", price_hint=40000.0, name_hint="KODEX 200"))
            self.assertFalse(bot.on_condition_insert("005935", "Traiding", price_hint=60000.0, name_hint="삼성전자우"))
            self.assertFalse(bot.on_condition_insert("300010", "Traiding", price_hint=900.0, name_hint="동전주"))
            self.assertGreater(calc_tick_pct(21000.0), 0.20)
            self.assertLessEqual(calc_tick_pct(21000.0), 0.255)
            # 기본 max_tick_pct=0.255에서는 20,000~24,950원대 주도주 편입 허용, 0.20% 엄격 설정 시에는 차단
            self.assertTrue(bot.on_condition_insert("300020", "Traiding", price_hint=21000.0, name_hint="이만원대주도주"))
            bot_strict = self._new_bot(tmp, max_tick_pct=0.20)
            self.assertFalse(bot_strict.on_condition_insert("300020", "Traiding", price_hint=21000.0, name_hint="고호가주"))

            # 정상 주도주(1호가 <= 0.20%) 편입 및 이탈 처리
            self.assertLessEqual(calc_tick_pct(10500.0), 0.20)
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=10500.0, name_hint="한미반도체"))
            self.assertTrue(bot.condition_picks["042700"]["active"])

            bot.on_condition_delete("042700", "Traiding")
            self.assertFalse(bot.condition_picks["042700"]["active"])

    def test_02_triple_filter_entry_golden_time_and_budget_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            df_120t = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0, prior_low_mult=0.992)
            fin_px = float(df_120t["close"].iloc[-1])
            api.prices["042700"] = fin_px
            api.daily_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 1.026, final_price=fin_px, freq="1D")
            api.m2_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 1.026, final_price=fin_px, freq="2min")
            api.m1_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 0.99, final_price=fin_px, freq="1min")
            api.t120_dfs["042700"] = df_120t

            # 1) 명시적 budget_cap=1,000,000 설정 시 100만원 내 1차(20%)+2차(80%) 분할
            bot = self._new_bot(tmp, api=api, budget_cap=1_000_000.0, strict_first_buy=False)
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))

            now_gold = datetime(2026, 12, 5, 9, 35, 0)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=now_gold, n_ticks=32)

            # 명시적 09:03~10:30 시간대 제한 봇에서는 09:02:59 및 10:31:00 진입 차단
            with tempfile.TemporaryDirectory() as tmp_narrow:
                bot_narrow = self._new_bot(
                    tmp_narrow, api=api, budget_cap=1_000_000.0,
                    entry_start_time="09:03", entry_end_time="10:30", force_exit_time="15:15",
                    strict_first_buy=False,
                )
                self.assertTrue(bot_narrow.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))
                _seed_strong_orderflow_and_accel(bot_narrow, "042700", price=fin_px, now_dt=now_gold, n_ticks=32)
                early_res = bot_narrow.evaluate_entry_candidate(
                    "042700", "한미반도체", fin_px, df_120t, api.m2_dfs["042700"], api.daily_dfs["042700"], api.m1_dfs["042700"],
                    now_dt=datetime(2026, 12, 5, 9, 2, 59), now_ts=now_gold.timestamp(),
                )
                self.assertFalse(early_res["should_buy"])

                late_res = bot_narrow.evaluate_entry_candidate(
                    "042700", "한미반도체", fin_px, df_120t, api.m2_dfs["042700"], api.daily_dfs["042700"], api.m1_dfs["042700"],
                    now_dt=datetime(2026, 12, 5, 10, 31, 0), now_ts=now_gold.timestamp(),
                )
                self.assertFalse(late_res["should_buy"])

            # 기본(09:02~20:00) 봇은 08:15/09:01 차단(데이터 수합 전용), 09:02+/13:00/16:30/19:50 허용
            for h_blk, m_blk in ((8, 15), (9, 1)):
                blk_win, _ = bot.is_entry_time_allowed(dtime(h_blk, m_blk, 0))
                self.assertFalse(blk_win, (h_blk, m_blk))
            for h_ok, m_ok in ((9, 2), (13, 0), (16, 30), (19, 50)):
                ok_win, _ = bot.is_entry_time_allowed(dtime(h_ok, m_ok, 0))
                self.assertTrue(ok_win, (h_ok, m_ok))

            cyc = bot.run_cycle(now_dt=now_gold, now_ts=now_gold.timestamp())
            self.assertEqual(cyc["status"], "ENTERED")
            pos = cyc["position"]
            self.assertEqual(pos["code"], "042700")
            self.assertEqual(pos["qty"], int(200_000.0 // fin_px))
            self.assertTrue(str(pos["entry_gc_key"]).startswith("SMA10_WMA_VW|"))
            self.assertIsNotNone(pos["pending_buy2"])
            self.assertEqual(pos["pending_buy2"]["price"], 10400.0)
            self.assertEqual(pos["pending_buy2"]["qty"], int(800_000.0 // 10400.0))
            self.assertEqual(len(api.buy_calls), 0)  # 기본값 --dry-run 검증

            # 2) 기본 무제한(budget_cap=0.0) 모드: 총 예수금 100% 기준 1차=20%(60만), 2차=~80%(237.6만)
            with tempfile.TemporaryDirectory() as tmp_full:
                bot_full = self._new_bot(tmp_full, api=api)
                api.orderable_cash = 3_000_000.0
                b1, b2, tot, _ = bot_full.compute_split_entry_budgets()
                self.assertEqual(b1, 600_000.0)
                self.assertAlmostEqual(b2, 2_376_000.0, delta=1.0)
                self.assertAlmostEqual(tot, 2_976_000.0, delta=1.0)

    def test_03_live_pending_sell_qty_isolation_and_broker_partial_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            # 계좌에 타 전략 물량 포함 50주가 있어도 자체 체결 수량(10주) 한도 내에서만 매도해야 함
            api.holdings = {"042700": {"qty": 50, "current_price": 10040.0}}
            bot = self._new_bot(tmp, api=api, dry_run=False)  # _resolve_sellable_qty + live PENDING 검증
            t0 = datetime(2026, 12, 5, 9, 40, 0)
            bot.state["position"] = {
                "code": "042700",
                "name": "한미반도체",
                "qty": 10,
                "orig_qty": 10,
                "entry_price": 10000.0,
                "entry_notional": 100000.0,
                "entry_time": t0.timestamp(),
                "max_price": 10120.0,
                "max_profit_pct": 1.2,
                "gate_line_at_entry": 9900.0,
                "entry_stop_price": 9900.0,
                "sma10_60_armed": True,
                "half_sold": False,
                "bep_armed": False,
                "bep_floor_pct": 0.3,
                "partial_realized_won": 0.0,
            }
            df_dc = _make_120t_sma10_60_dc_df(base_price=10000.0)

            # +1.2% 도달 이후 단순10-60 DC 발생 -> 전량 10주(50주 중 봇 몫 한정) 매도 발송 & CLOSING_PENDING 유지
            r1_pending = bot.evaluate_position_exit(
                current_price=10040.0,
                df_120t=df_dc,
                now_dt=t0 + timedelta(seconds=60),
                now_ts=t0.timestamp() + 60.0,
                holdings=api.holdings,
            )
            self.assertIsNotNone(r1_pending)
            self.assertTrue(r1_pending["pending"])
            self.assertEqual(r1_pending["exit_state"], "CLOSING_PENDING")
            self.assertEqual(r1_pending["qty"], 10)
            self.assertEqual(bot.state["position"]["qty"], 10)
            self.assertEqual(len(api.sell_calls), 1)

            # 체결 전 1초 뒤 재호출 시 중복 매도 차단
            r1_dup = bot.evaluate_position_exit(
                current_price=10035.0,
                df_120t=df_dc,
                now_dt=t0 + timedelta(seconds=61),
                now_ts=t0.timestamp() + 61.0,
                holdings=api.holdings,
            )
            self.assertTrue(r1_dup["pending"])
            self.assertEqual(len(api.sell_calls), 1)

            # 브로커 측 4주 부분체결 + 미체결 소멸 확인 시 잔여 6주 유지
            api.holdings["042700"]["qty"] = 46
            api.filled_orders = [{"order_no": "ORD_SELL_1", "code": "042700", "filled_qty": 4, "filled_price": 10040.0}]
            r1 = bot.evaluate_position_exit(
                current_price=10040.0,
                df_120t=df_dc,
                now_dt=t0 + timedelta(seconds=62),
                now_ts=t0.timestamp() + 62.0,
                holdings=api.holdings,
            )
            self.assertIsNotNone(r1)
            self.assertFalse(r1["pending"])
            self.assertTrue(r1["partial"])
            self.assertEqual(r1["exit_type"], "TAKE_PROFIT_SMA10_60_DC")
            self.assertEqual(r1["qty"], 4)
            self.assertEqual(bot.state["position"]["qty"], 6)
            self.assertEqual(bot.state["position"]["exit_state"], "OPEN")

            # 잔여 6주 재매도 발송 -> CLOSING_PENDING -> 잔고 확정(46->40) 후 최종 포지션 종료
            r2_pending = bot.evaluate_position_exit(
                current_price=10030.0,
                df_120t=df_dc,
                now_dt=t0 + timedelta(seconds=65),
                now_ts=t0.timestamp() + 65.0,
                holdings=api.holdings,
            )
            self.assertTrue(r2_pending["pending"])
            self.assertEqual(r2_pending["exit_state"], "CLOSING_PENDING")
            self.assertEqual(r2_pending["qty"], 6)
            self.assertIsNotNone(bot.state["position"])

            api.holdings["042700"]["qty"] = 40
            api.filled_orders.append({"order_no": "ORD_SELL_2", "code": "042700", "filled_qty": 6, "filled_price": 10030.0})
            r2 = bot.evaluate_position_exit(
                current_price=10030.0,
                df_120t=df_dc,
                now_dt=t0 + timedelta(seconds=66),
                now_ts=t0.timestamp() + 66.0,
                holdings=api.holdings,
            )
            self.assertIsNotNone(r2)
            self.assertFalse(r2["pending"])
            self.assertEqual(r2["exit_type"], "TAKE_PROFIT_SMA10_60_DC")
            self.assertEqual(r2["qty"], 6)
            self.assertIsNone(bot.state["position"])
            self.assertEqual(bot.state["consecutive_losses"], 0)
            self.assertEqual(api.sell_calls, [("042700", 10, 10040, "03"), ("042700", 6, 10030, "03")])

    def test_04_gate_stop_2pct_cap_whipsaw_hold_and_1515_force_eod(self):
        with tempfile.TemporaryDirectory() as tmp:
            t0 = datetime(2026, 12, 5, 9, 45, 0)

            # 4A: 명시적 관문선 손절(-2.0% 상한 9,800원) 검증 (기본값은 매수가 대비 -2.5% 9,750원 고정)
            bot_sl = self._new_bot(tmp, use_gate_stop=True, hard_sl_pct=2.0, require_profit_for_sma_dc=True)
            bot_sl.state["position"] = {
                "code": "042700", "name": "A", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t0.timestamp(),
                "max_price": 10000.0, "max_profit_pct": 0.0, "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
            }
            self.assertIsNone(bot_sl.evaluate_position_exit(current_price=9900.0, now_dt=t0 + timedelta(seconds=20), now_ts=t0.timestamp() + 20.0))
            self.assertEqual(bot_sl.state["position"]["entry_stop_price"], 9800.0)
            r_sl = bot_sl.evaluate_position_exit(current_price=9790.0, now_dt=t0 + timedelta(seconds=25), now_ts=t0.timestamp() + 25.0)
            self.assertIsNotNone(r_sl)
            self.assertEqual(r_sl["exit_type"], "STOP_LOSS_GATE")
            self.assertIn("관문선 이탈 손절", r_sl["reason"])
            self.assertIsNone(bot_sl.state["position"])

            # 4B: +0.5% 미도달 구간에서 require_profit_for_sma_dc=True 시 매도 금지 유지
            bot_hold = self._new_bot(tmp, use_gate_stop=True, hard_sl_pct=2.0, require_profit_for_sma_dc=True)
            bot_hold.state["position"] = {
                "code": "042700", "name": "A", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t0.timestamp(),
                "max_price": 10030.0, "max_profit_pct": 0.3, "entry_stop_price": 9900.0,
                "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
            }
            df_dc = _make_120t_sma10_60_dc_df(base_price=10000.0)
            self.assertIsNone(bot_hold.evaluate_position_exit(
                current_price=9950.0, df_120t=df_dc, now_dt=t0 + timedelta(seconds=260), now_ts=t0.timestamp() + 260.0
            ))
            self.assertIsNotNone(bot_hold.state["position"])

            # 4C: 15:15(KRX 모드) 및 19:59(기본 08~20 확장 모드) 오버나잇 금지 강제 청산 검증
            bot_eod_1515 = self._new_bot(tmp, force_exit_time="15:15")
            bot_eod_1515.state["position"] = {
                "code": "042700", "name": "A", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t0.timestamp(),
                "max_price": 10050.0, "max_profit_pct": 0.5, "entry_stop_price": 9800.0,
                "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
            }
            t_1515 = datetime(2026, 12, 5, 15, 15, 0)
            r_eod = bot_eod_1515.evaluate_position_exit(current_price=10030.0, now_dt=t_1515, now_ts=t_1515.timestamp())
            self.assertEqual(r_eod["exit_type"], "FORCE_EOD_1515")
            self.assertIsNone(bot_eod_1515.state["position"])

            with tempfile.TemporaryDirectory() as tmp_eod2:
                bot_eod_1959 = self._new_bot(tmp_eod2)
                bot_eod_1959.state["position"] = {
                    "code": "042700", "name": "A", "qty": 10, "orig_qty": 10,
                    "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t0.timestamp(),
                    "max_price": 10050.0, "max_profit_pct": 0.5, "entry_stop_price": 9800.0,
                    "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
                }
                # 15:15에는 강제청산하지 않고 애프터마켓까지 유지하다 19:59에 강제청산
                self.assertIsNone(bot_eod_1959.evaluate_position_exit(
                    current_price=10030.0, now_dt=t_1515, now_ts=t_1515.timestamp()
                ))
                t_1959 = datetime(2026, 12, 5, 19, 59, 0)
                r_eod_late = bot_eod_1959.evaluate_position_exit(
                    current_price=10030.0, now_dt=t_1959, now_ts=t_1959.timestamp()
                )
                self.assertEqual(r_eod_late["exit_type"], "FORCE_EOD")
                self.assertIn("19:59", r_eod_late["reason"])
                self.assertIsNone(bot_eod_1959.state["position"])

    def test_05_no_circuit_breaker_after_3_losses_and_daily_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            t0 = datetime(2026, 12, 5, 9, 30, 0)

            # 5A: 3연속 관문선 손절 이후에도 서킷 브레이커가 발동하지 않고 봇이 계속 실행 상태를 유지함
            bot_3l = self._new_bot(tmp, use_gate_stop=True)
            for k in range(3):
                tk = t0 + timedelta(minutes=k * 5)
                bot_3l.state["position"] = {
                    "code": f"04270{k}", "name": "A", "qty": 10, "orig_qty": 10,
                    "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": tk.timestamp(),
                    "max_price": 10000.0, "max_profit_pct": 0.0, "entry_stop_price": 9960.0,
                    "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
                }
                res = bot_3l.evaluate_position_exit(
                    current_price=9950.0,  # -0.5% 관문선(9960) 이탈 손절
                    now_dt=tk + timedelta(seconds=30),
                    now_ts=tk.timestamp() + 30.0,
                )
                self.assertEqual(res["exit_type"], "STOP_LOSS_GATE")

            self.assertEqual(bot_3l.state["consecutive_losses"], 3)
            self.assertNotIn("circuit_breaker_triggered", bot_3l.state)
            self.assertFalse(bot_3l.should_stop)
            cyc = bot_3l.run_cycle(now_dt=t0 + timedelta(minutes=20))
            self.assertNotEqual(cyc["status"], "CIRCUIT_BREAKER")

            # 5B: 당일 누적 손실 -2.0% 이하 도달(-3.0%) 시에도 서킷 브레이커 미발동 · 계속 매매 가능
            with tempfile.TemporaryDirectory() as tmp2:
                bot_2p = self._new_bot(tmp2)
                for k in range(3):
                    tk = t0 + timedelta(minutes=k * 5)
                    bot_2p.state["position"] = {
                        "code": f"05000{k}", "name": "B", "qty": 10, "orig_qty": 10,
                        "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": tk.timestamp(),
                        "max_price": 10000.0, "max_profit_pct": 0.0, "entry_stop_price": 9920.0,
                        "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
                    }
                    bot_2p.evaluate_position_exit(
                        current_price=9900.0,
                        now_dt=tk + timedelta(seconds=30),
                        now_ts=tk.timestamp() + 30.0,
                    )
                self.assertEqual(bot_2p.state["daily_realized_pnl_pct"], -3.0)
                self.assertNotIn("circuit_breaker_triggered", bot_2p.state)
                self.assertFalse(bot_2p.should_stop)

    def test_06_tick_recorder_0B_0D_120t_bar_and_trade_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            bot = self._new_bot(tmp, api=api, use_gate_stop=True, hard_sl_pct=2.0)
            dt_base = datetime(2026, 12, 5, 9, 32, 0)

            bot.on_orderbook({"code": "042700", "exchange": "KRX", "ask1": 10550.0, "bid1": 10500.0}, now_dt=dt_base, now_ts=dt_base.timestamp())

            # 120개 원시 체결 주입 -> 120틱 완성봉 1개 생성 확인
            for i in range(120):
                px = 10500.0 + (i % 5) * 10.0
                dt_i = dt_base + timedelta(milliseconds=100 * (i + 1))
                bot.on_real_tick(
                    {
                        "code": "042700",
                        "exchange": "KRX",
                        "price": px,
                        "qty": 10,
                        "raw_15": "+10",
                        "accum_volume": 1000 + (i + 1) * 10,
                        "time": dt_i.strftime("%H%M%S"),
                    },
                    now_dt=dt_i,
                    now_ts=dt_i.timestamp(),
                )

            rec_path = os.path.join(tmp, "tick_cache", "20261205", "042700_120t.jsonl")
            self.assertTrue(os.path.exists(rec_path))
            with open(rec_path, "r", encoding="utf-8") as fp:
                lines = [json.loads(line) for line in fp if line.strip()]

            by_type = {}
            for rec in lines:
                by_type.setdefault(rec["record_type"], []).append(rec)

            self.assertEqual(len(by_type.get("0D", [])), 1)
            self.assertEqual(len(by_type.get("0B", [])), 120)
            self.assertEqual(len(by_type.get("120t_bar", [])), 1)
            bar = by_type["120t_bar"][0]
            self.assertEqual(bar["open"], 10500.0)
            self.assertEqual(bar["high"], 10540.0)
            self.assertEqual(bar["low"], 10500.0)
            self.assertEqual(bar["close"], 10540.0)
            self.assertEqual(bar["volume"], 1200)

            # Dry-Run 거래 로그 jsonl 기록 확인 (관문선 -0.2% 버퍼 -> 10400 * 0.998 = 10379.2)
            bot._enter_position({"code": "042700", "name": "한미반도체", "price": 10500.0, "gate_line_at_entry": 10400.0, "reason": "TEST"}, now_dt=dt_base, now_ts=dt_base.timestamp())
            self.assertEqual(bot.state["position"]["entry_stop_price"], 10379.2)
            bot.evaluate_position_exit(current_price=10370.0, now_dt=dt_base + timedelta(seconds=10), now_ts=dt_base.timestamp() + 10.0)
            log_jsonl = os.path.join(tmp, "logs", "scalp_120t_20261205.jsonl")
            self.assertTrue(os.path.exists(log_jsonl))
            with open(log_jsonl, "r", encoding="utf-8") as fp:
                events = [json.loads(line) for line in fp if line.strip()]
            self.assertEqual([e["event"] for e in events], ["BUY", "SELL"])
            self.assertEqual(events[0]["entry_stop_price"], 10379.2)
            self.assertTrue(all(e["dry_run"] is True for e in events))

    def test_07_rest_quiet_window_and_cli_help_from_system32(self):
        self.assertTrue(is_rest_quiet_window(datetime(2026, 12, 5, 9, 0, 30)))
        self.assertTrue(is_rest_quiet_window(datetime(2026, 12, 5, 15, 35, 0)))
        self.assertFalse(is_rest_quiet_window(datetime(2026, 12, 5, 9, 3, 0)))
        self.assertFalse(is_rest_quiet_window(datetime(2026, 12, 5, 15, 15, 0)))

        proc = subprocess.run(
            [sys.executable, os.path.join(CURRENT_DIR, "scalp_120t_bot.py"), "--help"],
            cwd=r"C:\Windows\System32",
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for opt in (
            "--condition-name",
            "--entry-start",
            "--entry-end",
            "--budget-cap",
            "--disable-market-filter",
            "--dry-run",
            "--live",
        ):
            self.assertIn(opt, proc.stdout)

    def test_08_holding_ws_resubscribes_after_reconnect_or_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            bot = self._new_bot(tmp, api=api, dry_run=True)
            bot.market_index_filter.vwap_buffer_pct = 0.0015
            ws = _DummyWSClient()
            bot.ws_client = ws

            t0 = datetime(2026, 12, 5, 10, 40, 0)
            bot._live_prices["042700"] = 10020.0
            bot.state["position"] = {
                "code": "042700",
                "name": "한미반도체",
                "qty": 10,
                "orig_qty": 10,
                "entry_price": 10000.0,
                "entry_notional": 100000.0,
                "entry_time": t0.timestamp(),
                "max_price": 10020.0,
                "max_profit_pct": 0.2,
                "half_sold": False,
                "bep_armed": False,
                "partial_realized_won": 0.0,
            }
            # 조건검색 풀에 16개 이상 다른 활성 종목이 있고 042700은 조건 이탈(active=False)인 상황
            for i in range(18):
                c = f"300{i:03d}"
                bot.condition_picks[c] = {"code": c, "name": c, "active": True}
            bot.condition_picks["042700"] = {"code": "042700", "name": "한미반도체", "active": False}

            # 이미 WS 0B/0D에 042700이 구독되어 있으면 중복 sync 호출 없음
            ws.sync_top10_stream_sync(["042700", "300000"])
            ws.subscribe_focus_orderbook_sync("042700")
            ws.top10_sync_calls.clear()
            ws.focus_ob_calls.clear()

            cyc1 = bot.run_cycle(now_dt=t0 + timedelta(seconds=10), now_ts=t0.timestamp() + 10.0)
            self.assertEqual(cyc1["status"], "HOLDING")
            self.assertEqual(len(ws.top10_sync_calls), 0)

            # WS 재연결로 구독 집합 초기화 발생 -> HOLDING 분기에서 042700 0B/0D 즉시 재구독
            ws.simulate_reconnect_reset()
            cyc2 = bot.run_cycle(now_dt=t0 + timedelta(seconds=15), now_ts=t0.timestamp() + 15.0)
            self.assertEqual(cyc2["status"], "HOLDING")
            self.assertEqual(len(ws.top10_sync_calls), 1)
            synced_codes, ex_hint = ws.top10_sync_calls[0]
            self.assertEqual(ex_hint, "KRX")
            self.assertEqual(synced_codes[0], "042700")
            self.assertEqual(len(synced_codes), 15)
            self.assertEqual(ws.focus_ob_calls[-1], ("042700", "KRX"))

    def test_09_live_pending_sell_timeout_requery_and_no_breaker_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            api.holdings = {"042700": {"qty": 10, "current_price": 9790.0}}
            api.prices["042700"] = 9790.0
            bot = self._new_bot(tmp, api=api, dry_run=False, pending_sell_timeout_sec=5.0)

            t0 = datetime(2026, 12, 5, 9, 50, 0)
            bot.state["position"] = {
                "code": "042700",
                "name": "한미반도체",
                "qty": 10,
                "orig_qty": 10,
                "entry_price": 10000.0,
                "entry_notional": 100000.0,
                "entry_time": t0.timestamp(),
                "max_price": 10000.0,
                "max_profit_pct": 0.0,
                "entry_stop_price": 9800.0,
                "half_sold": False,
                "bep_armed": False,
                "partial_realized_won": 0.0,
            }

            # 1) -2.0% 손절라인 이탈 주문 전송 -> CLOSING_PENDING 진입 (즉시 position=None 금지)
            cyc_send = bot.run_cycle(now_dt=t0 + timedelta(seconds=10), now_ts=t0.timestamp() + 10.0)
            self.assertEqual(cyc_send["status"], "PENDING_EXIT")
            self.assertEqual(len(api.sell_calls), 1)
            self.assertEqual(bot.state["position"]["exit_state"], "CLOSING_PENDING")
            api.unfilled_orders = [{"order_no": "ORD_SELL_1", "stock_code": "042700", "side": "매도", "unfilled_qty": 10}]

            # state.json에도 PENDING 상태가 영속 저장되었는지 확인
            with open(bot.state_path, "r", encoding="utf-8") as fp:
                saved = json.load(fp)
            self.assertIsNotNone(saved["position"])
            self.assertEqual(saved["position"]["pending_sell"]["order_no"], "ORD_SELL_1")

            # 2) 5초 미만(4초 경과) 미체결 상태 -> 중복 매도 차단
            holdings_before = api.holdings_calls
            cyc_wait = bot.run_cycle(now_dt=t0 + timedelta(seconds=14), now_ts=t0.timestamp() + 14.0)
            self.assertEqual(cyc_wait["status"], "PENDING_EXIT")
            self.assertEqual(len(api.sell_calls), 1)

            # 3) 5초 타임아웃 도달 + 잔고 재조회(10주 그대로) -> 미체결 취소 후 PENDING 해제
            cyc_to_unfilled = bot.run_cycle(now_dt=t0 + timedelta(seconds=15.5), now_ts=t0.timestamp() + 15.5)
            self.assertGreater(api.holdings_calls, holdings_before)
            self.assertEqual(cyc_to_unfilled["status"], "HOLDING")
            self.assertIsNone(bot.state["position"]["pending_sell"])
            self.assertEqual(bot.state["position"]["exit_state"], "OPEN")
            self.assertEqual(len(api.cancel_calls), 1)

            # 4) 재주문 후 체결내역 없이 5초 타임아웃 도달 + 잔고 재조회로 0주 확인 -> 청산 확정 후에도 서킷 브레이커 종료 없이 계속 가동
            bot.state["consecutive_losses"] = 2
            bot._save_state()
            api.filled_orders = []  # 체결내역 응답 없이 잔고 delta로만 확인되는 케이스 검증
            cyc_resend = bot.run_cycle(now_dt=t0 + timedelta(seconds=16.5), now_ts=t0.timestamp() + 16.5)
            self.assertEqual(cyc_resend["status"], "PENDING_EXIT")
            self.assertEqual(len(api.sell_calls), 2)

            api.holdings["042700"]["qty"] = 0
            # 타임아웃 시점(16.5 + 5.2 = 21.7s)에 잔고 강제 재조회로 0주 확인 + 3연속 손절에도 서킷 브레이커 미발동
            holdings_calls_before_to = api.holdings_calls
            cyc_confirm = bot.run_cycle(now_dt=t0 + timedelta(seconds=21.7), now_ts=t0.timestamp() + 21.7)
            self.assertGreater(api.holdings_calls, holdings_calls_before_to)
            self.assertEqual(cyc_confirm["status"], "POSITION_EXITED")
            self.assertIsNone(bot.state["position"])
            self.assertEqual(bot.state["consecutive_losses"], 3)
            self.assertNotIn("circuit_breaker_triggered", bot.state)
            self.assertFalse(bot.should_stop)

    def test_10_entry_gate_stop_and_check_exit_signal_unit(self):
        # 1) compute_entry_stop_price: 기본 매수가 대비 -2.5%(9,750원) & 옵트인 관문선 -0.2% 버퍼(-2.0% 상한) 검증
        self.assertEqual(compute_entry_stop_price(10000.0, 9910.0), 9750.0)
        self.assertEqual(compute_entry_stop_price(10000.0, 9910.0, hard_sl_pct=2.0, use_gate_stop=True), 9890.18)
        self.assertEqual(compute_entry_stop_price(10000.0, 9600.0, hard_sl_pct=2.0, use_gate_stop=True), 9800.0)
        self.assertEqual(compute_entry_stop_price(10000.0, 0.0, hard_sl_pct=2.0, use_gate_stop=True), 9800.0)
        self.assertEqual(compute_entry_stop_price(10000.0, 10050.0, hard_sl_pct=2.0, use_gate_stop=True), 9800.0)

        # 2) extract_entry_gate_line: 120t/2m/daily 중 price * 1.002(-0.2% 허용) 이하의 최고 테마급등관문선 선택
        df_120t_g = pd.DataFrame([{"close": 10000.0, "theme_gate": 9920.0}])
        df_2m_g = pd.DataFrame([{"close": 10000.0, "theme_gate": 9700.0}])
        df_daily_over = pd.DataFrame([{"close": 10000.0, "theme_gate": 10050.0}])
        gl_best, gl_src = Scalp120tBot.extract_entry_gate_line(
            10000.0, df_120t=df_120t_g, df_2m=df_2m_g, df_daily=df_daily_over
        )
        self.assertEqual(gl_best, 9920.0)
        self.assertEqual(gl_src, "120t:theme_gate")

        # -0.2%~0% 구간(10,015 <= 10,000 * 1.002) 2분봉 관문선이 있으면 일봉(9,000)으로 떨어지지 않고 2분봉 선택
        df_2m_near = pd.DataFrame([{"close": 10000.0, "theme_gate": 10015.0}])
        df_daily_far = pd.DataFrame([{"close": 10000.0, "theme_gate": 9000.0}])
        gl_near, gl_near_src = Scalp120tBot.extract_entry_gate_line(
            10000.0, df_2m=df_2m_near, df_daily=df_daily_far
        )
        self.assertEqual(gl_near, 10015.0)
        self.assertEqual(gl_near_src, "2m:theme_gate")

        gl_none, _ = Scalp120tBot.extract_entry_gate_line(10000.0, df_daily=df_daily_over)
        self.assertEqual(gl_none, 0.0)

        # 3) check_exit_signal 분기 (관문선 버퍼 손절 + 기준선 1차/세력선 2차 + 본전(+0.1%) 보호 + DC fallback)
        sell_sl, msg_sl = check_exit_signal(9890.0, 10000.0, 9900.0, max_profit_pct=0.2, is_sma_dc=False)
        self.assertTrue(sell_sl)
        self.assertEqual(msg_sl, "관문선 이탈 손절(9,890 < 9,900, -1.10%)")

        sell_tp1, msg_tp1 = check_exit_signal(
            10120.0, 10000.0, 9900.0, max_profit_pct=1.2, base_line=10100.0, whale_line=10300.0, half_sold=False
        )
        self.assertTrue(sell_tp1)
        self.assertIn("기준선 1차 익절(10,100", msg_tp1)

        hold_after_half, _ = check_exit_signal(
            10020.0, 10000.0, 9900.0, max_profit_pct=1.2, base_line=10100.0, whale_line=10300.0, half_sold=True
        )
        self.assertFalse(hold_after_half)

        sell_bep, msg_bep = check_exit_signal(
            10005.0, 10000.0, 9900.0, max_profit_pct=1.2, base_line=10100.0, whale_line=10300.0, half_sold=True
        )
        self.assertTrue(sell_bep)
        self.assertIn("본전보호 청산", msg_bep)

        sell_tp2, msg_tp2 = check_exit_signal(
            10300.0, 10000.0, 9900.0, max_profit_pct=3.0, base_line=10100.0, whale_line=10300.0, half_sold=True
        )
        self.assertTrue(sell_tp2)
        self.assertIn("세력선 전량 익절(10,300", msg_tp2)

        # (b) 무목표 포지션 DC fallback 검증
        hold_whip, msg_whip = check_exit_signal(9900.0, 10000.0, 9900.0, max_profit_pct=0.49, is_sma_dc=True)
        self.assertFalse(hold_whip)
        self.assertEqual(msg_whip, "관문선 지지 중(매도 금지)")

        sell_tp, msg_tp = check_exit_signal(10040.0, 10000.0, 9800.0, max_profit_pct=0.5, is_sma_dc=True)
        self.assertTrue(sell_tp)
        self.assertEqual(msg_tp, "수익 구간 단순10-60 DC 익절(+0.40%)")

        sell_tp_alias, _ = check_exit_signal(10040.0, 10000.0, 9800.0, max_profit_pct=0.5, is_tema_dc=True)
        self.assertTrue(sell_tp_alias)

        hold_profit, msg_hold = check_exit_signal(10100.0, 10000.0, 9800.0, max_profit_pct=1.2, is_sma_dc=False)
        self.assertFalse(hold_profit)
        self.assertEqual(msg_hold, "수익 구간 보유 유지")

    def test_11_gate_stop_whipsaw_guard_and_sma10_60_dc_integration(self):
        t0 = datetime(2026, 12, 5, 9, 45, 0)
        df_dc = _make_120t_sma10_60_dc_df(base_price=10000.0)
        closes_bull = [10000.0] * 80 + [10000.0 + 3.0 * i for i in range(45)]
        df_bull = pd.DataFrame([
            {
                "time": (t0 + timedelta(seconds=5 * i)).strftime("%Y-%m-%d %H:%M:%S"),
                "open": round(c * 0.999, 2),
                "high": round(c * 1.001, 2),
                "low": round(c * 0.998, 2),
                "close": round(c, 2),
                "volume": 3000,
            }
            for i, c in enumerate(closes_bull)
        ])

        # 11A: 관문선 -0.2% 버퍼(9,910*0.998 = 9,890.18 > -2% 9,800) 고정(옵트인) -> 9,900원 생존, 9,885원 이탈 시 손절
        with tempfile.TemporaryDirectory() as tmp:
            bot = self._new_bot(tmp, api=_DummyAPI(), dry_run=True, use_gate_stop=True, hard_sl_pct=2.0, require_profit_for_sma_dc=True)
            pos = bot._enter_position(
                {"code": "042700", "name": "한미반도체", "price": 10000.0, "gate_line_at_entry": 9910.0},
                now_dt=t0,
                now_ts=t0.timestamp(),
            )
            self.assertEqual(pos["gate_line_at_entry"], 9910.0)
            self.assertEqual(pos["entry_stop_price"], 9890.18)

            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10030.0, df_120t=df_bull, now_dt=t0 + timedelta(seconds=5), now_ts=t0.timestamp() + 5.0
            ))
            # +0.5% 미도달 상태에서 단순10-60 DC 차트가 들어와도 관문선 버퍼 위(9,900 >= 9,890.18)면 매도 금지
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=9900.0, df_120t=df_dc, now_dt=t0 + timedelta(seconds=20), now_ts=t0.timestamp() + 20.0
            ))
            self.assertIsNotNone(bot.state["position"])

            # 관문선 버퍼 9,890.18 이탈(9,885) -> 관문선 이탈 손절 즉시 매도
            r_sl = bot.evaluate_position_exit(
                current_price=9885.0, df_120t=df_bull, now_dt=t0 + timedelta(seconds=25), now_ts=t0.timestamp() + 25.0
            )
            self.assertIsNotNone(r_sl)
            self.assertEqual(r_sl["exit_type"], "STOP_LOSS_GATE")
            self.assertIn("관문선 이탈 손절(9,885 < 9,890, -1.15%)", r_sl["reason"])
            self.assertIsNone(bot.state["position"])

        # 11B: 관문선(-4% 9,600) < -2%(9,800) 시 -2% 상한 고정 -> +0.5% 돌파 후 단순10-60 DC 전량 익절
        with tempfile.TemporaryDirectory() as tmp2:
            bot2 = self._new_bot(tmp2, api=_DummyAPI(), dry_run=True, use_gate_stop=True, hard_sl_pct=2.0, require_profit_for_sma_dc=True)
            pos2 = bot2._enter_position(
                {"code": "042700", "name": "한미반도체", "price": 10000.0, "gate_line_at_entry": 9600.0},
                now_dt=t0,
                now_ts=t0.timestamp(),
            )
            self.assertEqual(pos2["entry_stop_price"], 9800.0)
            qty2 = pos2["qty"]

            # -1.5%(9,850 >= 9,800)에서는 홀딩 유지
            self.assertIsNone(bot2.evaluate_position_exit(
                current_price=9850.0, df_120t=df_bull, now_dt=t0 + timedelta(seconds=10), now_ts=t0.timestamp() + 10.0
            ))
            # +1.2%(10,120) 수익 확보 후에도 SMA10>SMA60 정배열이면 홀딩
            self.assertIsNone(bot2.evaluate_position_exit(
                current_price=10120.0, df_120t=df_bull, now_dt=t0 + timedelta(seconds=30), now_ts=t0.timestamp() + 30.0
            ))
            self.assertGreaterEqual(bot2.state["position"]["max_profit_pct"], 0.5)

            # 120틱 단순10-60 DC 발생 시(수익 구간) 전량 추세 익절
            r_tp = bot2.evaluate_position_exit(
                current_price=10060.0, df_120t=df_dc, now_dt=t0 + timedelta(seconds=60), now_ts=t0.timestamp() + 60.0
            )
            self.assertIsNotNone(r_tp)
            self.assertEqual(r_tp["exit_type"], "TAKE_PROFIT_SMA10_60_DC")
            self.assertIn("수익 구간 단순10-60 DC 익절(+0.60%)", r_tp["reason"])
            self.assertEqual(r_tp["qty"], qty2)
            self.assertFalse(r_tp["partial"])
            self.assertIsNone(bot2.state["position"])

        # 11C: 진입 시 미정배열(sma10_60_armed=False) 포지션은 정배열 안착 전 +0.6%에서 오발동 익절하지 않음
        with tempfile.TemporaryDirectory() as tmp3:
            bot3 = self._new_bot(tmp3, api=_DummyAPI(), dry_run=True)
            bot3.state["position"] = {
                "code": "042700", "name": "한미반도체", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t0.timestamp(),
                "max_price": 10000.0, "max_profit_pct": 0.0, "entry_stop_price": 9800.0,
                "sma10_60_armed": False,
                "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
            }
            df_still_bear = pd.DataFrame([
                {"close": 10000.0, "sma10": 9950.0, "sma60": 10020.0},
                {"close": 10060.0, "sma10": 9990.0, "sma60": 10015.0},
            ])
            self.assertIsNone(bot3.evaluate_position_exit(
                current_price=10060.0, df_120t=df_still_bear, now_dt=t0 + timedelta(seconds=15), now_ts=t0.timestamp() + 15.0
            ))
            # SMA10 >= SMA60 안착 시 arming 활성화 후, 이후 DC 발생 시 익절
            df_recover = pd.DataFrame([
                {"close": 10060.0, "sma10": 10000.0, "sma60": 10010.0},
                {"close": 10120.0, "sma10": 10040.0, "sma60": 10015.0},
            ])
            self.assertIsNone(bot3.evaluate_position_exit(
                current_price=10120.0, df_120t=df_recover, now_dt=t0 + timedelta(seconds=25), now_ts=t0.timestamp() + 25.0
            ))
            self.assertTrue(bot3.state["position"]["sma10_60_armed"])

            df_dc_now = pd.DataFrame([
                {"close": 10120.0, "sma10": 10040.0, "sma60": 10015.0},
                {"close": 10050.0, "sma10": 10005.0, "sma60": 10012.0},
            ])
            r_dc3 = bot3.evaluate_position_exit(
                current_price=10050.0, df_120t=df_dc_now, now_dt=t0 + timedelta(seconds=40), now_ts=t0.timestamp() + 40.0
            )
            self.assertIsNotNone(r_dc3)
            self.assertEqual(r_dc3["exit_type"], "TAKE_PROFIT_SMA10_60_DC")

    def test_12_market_index_filter_pinning_isolation_and_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            api.markets = {"300100": "KOSPI", "042700": "KOSDAQ"}
            df_120t = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0)
            fin_px = float(df_120t["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="1D")
            df_2m = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="2min")
            df_1m = _make_gate_above_df(n=40, gate_base=fin_px * 0.99, final_price=fin_px, freq="1min")

            bot = self._new_bot(tmp, api=api, dry_run=True, enable_market_filter=True, enable_market_vwap_block=True, strict_first_buy=False)
            bot.market_index_filter.vwap_buffer_pct = 0.0015
            ws = _DummyWSClient()
            bot.ws_client = ws

            # 1) 122630/233740 매매 후보·조건검색 편입·포지션 진입 완전 격리 및 Top15 WS 0B 핀닝 검증
            self.assertEqual(MARKET_INDEX_PROXY_CODES, ("122630", "233740"))
            self.assertFalse(bot.on_condition_insert("122630", "Traiding", price_hint=20000.0, name_hint="KODEX 레버리지"))
            self.assertFalse(bot.on_condition_insert("233740", "Traiding", price_hint=10000.0, name_hint=""))
            self.assertNotIn("122630", bot.condition_picks)
            self.assertNotIn("233740", bot.condition_picks)

            for i in range(20):
                c = f"310{i:03d}"
                bot.condition_picks[c] = {"code": c, "name": c, "active": True}
            bot._sync_ws_subscriptions()
            synced_top15, _ = ws.top10_sync_calls[-1]
            self.assertEqual(len(synced_top15), 15)
            self.assertIn("122630", synced_top15)
            self.assertIn("233740", synced_top15)

            # 조건검색 풀 비우고 후보 종목(300100 KOSPI, 042700 KOSDAQ, 999999 시장미확인->KOSDAQ) 준비
            bot.condition_picks.clear()
            for sym, nm in (("300100", "코스피주도주"), ("042700", "한미반도체"), ("320010", "미확인종목")):
                self.assertTrue(bot.on_condition_insert(sym, "Traiding", price_hint=fin_px, name_hint=nm))

            t_gold = datetime(2026, 12, 5, 9, 40, 0)
            for sym in ("300100", "042700", "320010"):
                _seed_strong_orderflow_and_accel(bot, sym, price=fin_px, now_dt=t_gold, n_ticks=32)

            # 122630/233740은 evaluate_entry_candidate 및 _enter_position에서 직접 호출해도 차단
            for proxy_code in MARKET_INDEX_PROXY_CODES:
                r_px = bot.evaluate_entry_candidate(
                    proxy_code, proxy_code, fin_px, df_120t, df_2m, df_daily, df_1m,
                    now_dt=t_gold, now_ts=t_gold.timestamp(), require_condition_pick=False,
                )
                self.assertFalse(r_px["should_buy"])
                self.assertIsNone(bot._enter_position({"code": proxy_code, "name": proxy_code, "price": fin_px}, now_dt=t_gold))

            # 2) 워밍업(< 5틱)에서는 오차단 금지, 122630 VWAP 하단 도달 시 코스피(300100)만 차단 & 코스닥(042700) 정상 통과
            for k in range(4):
                tk = t_gold - timedelta(seconds=200 - k * 2)
                bot.on_real_tick({"code": "122630", "price": 20000.0, "qty": 1000, "time": tk.strftime("%H%M%S")}, now_dt=tk, now_ts=tk.timestamp())
            self.assertTrue(bot.market_index_filter.evaluate("KOSPI", now_dt=t_gold, now_ts=t_gold.timestamp())["warming_up"])

            # 5번째 틱: 20,000 대량 거래 후 소폭 하락 19,960 (-0.2% > -0.5%지만 VWAP(~19,998) 하단)
            t_k5 = t_gold - timedelta(seconds=5)
            bot.on_real_tick({"code": "122630", "price": 19960.0, "qty": 50, "time": t_k5.strftime("%H%M%S")}, now_dt=t_k5, now_ts=t_k5.timestamp())

            # 코스닥 프록시(233740)는 정상 상승(VWAP 상단) 흐름 6틱 주입
            for k in range(6):
                tq = t_gold - timedelta(seconds=190 - k * 35)
                px_q = 10000.0 + k * 15.0
                bot.on_real_tick({"code": "233740", "price": px_q, "qty": 200, "time": tq.strftime("%H%M%S")}, now_dt=tq, now_ts=tq.timestamp())

            # 코스피 종목(300100) -> 122630 VWAP 하단으로 차단 + 로그 기록 확인
            with self.assertLogs(logger="Scalp120tBot", level="INFO") as cm:
                res_kp = bot.evaluate_entry_candidate(
                    "300100", "코스피주도주", fin_px, df_120t, df_2m, df_daily, df_1m,
                    now_dt=t_gold, now_ts=t_gold.timestamp(),
                )
            self.assertFalse(res_kp["should_buy"])
            self.assertIn("MARKET_INDEX_BLOCK", res_kp["reason"])
            self.assertIn("VWAP 하단", res_kp["reason"])
            self.assertTrue(any("MARKET_INDEX_BLOCK" in line for line in cm.output))

            # 코스닥 종목(042700) 및 시장 미확인(999999 -> 기본값 233740) -> VWAP 상단·정상 흐름으로 통과
            res_kq_ok = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m,
                now_dt=t_gold, now_ts=t_gold.timestamp(),
            )
            self.assertTrue(res_kq_ok["should_buy"], res_kq_ok)
            self.assertEqual(res_kq_ok["market"], "KOSDAQ")

            res_unk_ok = bot.evaluate_entry_candidate(
                "320010", "미확인종목", fin_px, df_120t, df_2m, df_daily, df_1m,
                now_dt=t_gold, now_ts=t_gold.timestamp(),
            )
            self.assertTrue(res_unk_ok["should_buy"], res_unk_ok)

            # 3) 233740 레버리지 보정(drop_3m=-0.9%): -0.60%는 3분 급락 미발동, -1.00% 급락 시 코스닥·미확인 차단
            t_plunge_mild = t_gold + timedelta(seconds=10)
            bot.on_real_tick(
                {"code": "233740", "price": 9940.0, "qty": 50, "time": t_plunge_mild.strftime("%H%M%S")},
                now_dt=t_plunge_mild,
                now_ts=t_plunge_mild.timestamp(),
            )
            ev_mild = bot.market_index_filter.evaluate("KOSDAQ", now_dt=t_plunge_mild, now_ts=t_plunge_mild.timestamp())
            self.assertNotIn("3분 -0.9% 급락", ev_mild["reason"])

            t_plunge = t_gold + timedelta(seconds=15)
            bot.on_real_tick(
                {"code": "233740", "price": 9900.0, "qty": 500, "time": t_plunge.strftime("%H%M%S")},
                now_dt=t_plunge,
                now_ts=t_plunge.timestamp(),
            )
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_plunge, n_ticks=32)
            _seed_strong_orderflow_and_accel(bot, "320010", price=fin_px, now_dt=t_plunge, n_ticks=32)

            res_kq_drop = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m,
                now_dt=t_plunge, now_ts=t_plunge.timestamp(),
            )
            self.assertFalse(res_kq_drop["should_buy"])
            self.assertIn("MARKET_INDEX_BLOCK", res_kq_drop["reason"])
            self.assertIn("3분 -0.9% 급락", res_kq_drop["reason"])

            res_unk_drop = bot.evaluate_entry_candidate(
                "320010", "미확인종목", fin_px, df_120t, df_2m, df_daily, df_1m,
                now_dt=t_plunge, now_ts=t_plunge.timestamp(),
            )
            self.assertFalse(res_unk_drop["should_buy"])
            self.assertIn("MARKET_INDEX_BLOCK", res_unk_drop["reason"])

            # 4) --disable-market-filter (enable_market_filter=False) 시 차단 해제 검증 + 완성 1분봉 3연속 음봉 단독 차단 검증
            bot.enable_market_filter = False
            res_disabled = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m,
                now_dt=t_plunge, now_ts=t_plunge.timestamp(),
            )
            self.assertTrue(res_disabled["should_buy"], res_disabled)

            # 별도 인스턴스: 완성 1분봉 3연속 음봉(close < open), 단 현재가는 VWAP 위 & 3분 변동률 > -0.5%
            with tempfile.TemporaryDirectory() as tmp2:
                bot_bear = self._new_bot(tmp2, api=api, dry_run=True, enable_market_filter=True, strict_first_buy=False)
                self.assertTrue(bot_bear.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))
                t_b = datetime(2026, 12, 5, 9, 40, 0)
                # 09:37(10020->10010), 09:38(10010->10000), 09:39(10000->9990) 3연속 음봉 후 09:40 10030 반등 35초 안착
                bars_ticks = [
                    (datetime(2026, 12, 5, 9, 37, 10), 10020.0, 100),
                    (datetime(2026, 12, 5, 9, 37, 50), 10010.0, 100),
                    (datetime(2026, 12, 5, 9, 38, 10), 10010.0, 100),
                    (datetime(2026, 12, 5, 9, 38, 50), 10000.0, 100),
                    (datetime(2026, 12, 5, 9, 39, 10), 10000.0, 100),
                    (datetime(2026, 12, 5, 9, 39, 50), 9990.0, 100),
                    (datetime(2026, 12, 5, 9, 40, 5), 10030.0, 50),
                    (datetime(2026, 12, 5, 9, 40, 40), 10030.0, 50),
                ]
                for dt_x, px_x, q_x in bars_ticks:
                    bot_bear.on_real_tick(
                        {"code": "233740", "price": px_x, "qty": q_x, "time": dt_x.strftime("%H%M%S")},
                        now_dt=dt_x,
                        now_ts=dt_x.timestamp(),
                    )
                t_eval = datetime(2026, 12, 5, 9, 40, 40)
                _seed_strong_orderflow_and_accel(bot_bear, "042700", price=fin_px, now_dt=t_eval, n_ticks=32)
                res_3bear = bot_bear.evaluate_entry_candidate(
                    "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m,
                    now_dt=t_eval, now_ts=t_eval.timestamp(),
                )
                self.assertFalse(res_3bear["should_buy"])
                self.assertEqual(res_3bear["reason"], "MARKET_INDEX_BLOCK: 1분봉 3연속 음봉")

    def test_13_vwap_hysteresis_hold_timer_and_pre_rest_skip_throttle(self):
        # 1) +0.15% 버퍼 및 30초 연속 안착 타이머·이탈 초기화 검증
        f = MarketIndexFilter(vwap_buffer_pct=0.0015, hold_sec=30.0)
        ok0, msg0 = f.is_vwap_confirmed("233740", 0.0, 10000.0, now=100.0)
        self.assertFalse(ok0)
        self.assertEqual(msg0, "VWAP 데이터 미준비")

        # VWAP(10000) 위지만 +0.10%(10010 < 기준 10015.0)면 VWAP 하단 처리
        ok_buf, msg_buf = f.is_vwap_confirmed("233740", 10010.0, 10000.0, now=100.0)
        self.assertFalse(ok_buf)
        self.assertIn("VWAP 하단", msg_buf)
        self.assertIsNone(f._above_since.get("233740"))

        # +0.15% 이상(10020 >= 10015) 진입 -> 0/30s, 20/30s 대기 후 이탈 시 타이머 초기화
        ok_s0, msg_s0 = f.is_vwap_confirmed("233740", 10020.0, 10000.0, now=100.0)
        self.assertFalse(ok_s0)
        self.assertIn("VWAP 안착 대기중(0/30s)", msg_s0)

        ok_s20, msg_s20 = f.is_vwap_confirmed("233740", 10020.0, 10000.0, now=120.0)
        self.assertFalse(ok_s20)
        self.assertIn("VWAP 안착 대기중(20/30s)", msg_s20)

        ok_dip, _ = f.is_vwap_confirmed("233740", 10012.0, 10000.0, now=125.0)
        self.assertFalse(ok_dip)
        self.assertIsNone(f._above_since.get("233740"))

        # 재돌파 후 25초 미달 -> 30초 경과 시 안착 완료
        ok_r0, _ = f.is_vwap_confirmed("233740", 10020.0, 10000.0, now=130.0)
        self.assertFalse(ok_r0)
        ok_r25, msg_r25 = f.is_vwap_confirmed("233740", 10020.0, 10000.0, now=155.0)
        self.assertFalse(ok_r25)
        self.assertIn("VWAP 안착 대기중(25/30s)", msg_r25)
        ok_r30, msg_r30 = f.is_vwap_confirmed("233740", 10020.0, 10000.0, now=160.0)
        self.assertTrue(ok_r30)
        self.assertIn("VWAP 안착 완료(30s)", msg_r30)

        # 2) run_cycle 미보유 시 REST 차트/ka10003 조회 전 지수 차단 선검사 + 15초 로그 스로틀 + 보유 시 차트 허용
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            api.markets = {"042700": "KOSDAQ"}
            rest_counts = {"daily": 0, "m2": 0, "m1": 0, "t120": 0, "ka10003": 0, "price": 0}
            df_120t = _make_120t_sma10_60_gc_df(entry_price=10500.0)
            fin_px = float(df_120t["close"].iloc[-1])
            api.prices["042700"] = fin_px

            def _c_daily(code):
                rest_counts["daily"] += 1
                return _make_gate_above_df(n=40, gate_base=fin_px * 0.94, final_price=fin_px, freq="1D")

            def _c_m2(code):
                rest_counts["m2"] += 1
                return _make_gate_above_df(n=40, gate_base=fin_px * 0.95, final_price=fin_px, freq="2min")

            def _c_m1(code):
                rest_counts["m1"] += 1
                return _make_gate_above_df(n=40, gate_base=fin_px * 0.99, final_price=fin_px, freq="1min")

            def _c_t120(code):
                rest_counts["t120"] += 1
                return df_120t

            def _c_ka10003(code, limit=80):
                rest_counts["ka10003"] += 1
                return []

            def _c_price(code):
                rest_counts["price"] += 1
                return fin_px

            api.get_daily_candles = _c_daily
            api.get_2m_candles = _c_m2
            api.get_1m_candles = _c_m1
            api.get_120t_candles = _c_t120
            api.get_recent_ticks_ka10003 = _c_ka10003
            api.get_current_price = _c_price

            bot = self._new_bot(tmp, api=api, dry_run=True, enable_market_filter=True, enable_market_vwap_block=True, strict_first_buy=False)
            bot.market_index_filter.vwap_buffer_pct = 0.0015
            ws = _DummyWSClient()
            bot.ws_client = ws
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))

            # 지수 프록시(233740) 워밍업 완료 후 VWAP 안착 대기중 상태(0/30s -> 16/30s < 30s) 조성
            t0 = datetime(2026, 12, 5, 9, 40, 0)
            for k in range(5):
                tk = t0 - timedelta(seconds=60 - k * 5)
                bot.on_real_tick({"code": "233740", "price": 10000.0, "qty": 200, "time": tk.strftime("%H%M%S")}, now_dt=tk, now_ts=tk.timestamp())
            # VWAP(10000) 대비 +0.30%(10030) 막 돌파 -> t0 시점 안착 0초(대기중 차단)
            bot.on_real_tick({"code": "233740", "price": 10030.0, "qty": 10, "time": t0.strftime("%H%M%S")}, now_dt=t0, now_ts=t0.timestamp())

            # t=0s, +5s, +10s, +16s 모두 지수 안착 대기중(<30s) -> REST 차트/틱 폴링 0건, 로그는 t=0 & t=+16s 총 2회만 출력
            with self.assertLogs(logger="Scalp120tBot", level="INFO") as cm:
                for sec in (0, 5, 10, 16):
                    ti = t0 + timedelta(seconds=sec)
                    res_i = bot.run_cycle(now_dt=ti, now_ts=ti.timestamp())
                    self.assertEqual(res_i["status"], "SCANNING")

            self.assertEqual(rest_counts, {"daily": 0, "m2": 0, "m1": 0, "t120": 0, "ka10003": 0, "price": 0})
            skip_logs = [line for line in cm.output if "차트 폴링 생략" in line and "MARKET_INDEX_BLOCK" in line]
            self.assertEqual(len(skip_logs), 2, f"15초 스로틀 로그 횟수 오류: {skip_logs}")
            # 차단 중에도 WS 0B 프록시 핀닝 동기화는 계속 동작
            synced, _ = ws.top10_sync_calls[-1]
            self.assertIn("122630", synced)
            self.assertIn("233740", synced)

            # t=+35s: VWAP 안착 30초 완료 후에는 차트 폴링 정상 개시
            t_ok = t0 + timedelta(seconds=35)
            bot.on_real_tick({"code": "233740", "price": 10030.0, "qty": 10, "time": t_ok.strftime("%H%M%S")}, now_dt=t_ok, now_ts=t_ok.timestamp())
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_ok, n_ticks=32)
            bot.run_cycle(now_dt=t_ok, now_ts=t_ok.timestamp())
            self.assertGreater(rest_counts["t120"], 0)
            self.assertGreater(rest_counts["m2"], 0)
            self.assertGreater(rest_counts["m1"], 0)

            # 3) 포지션 보유 중일 때는 지수가 VWAP 하단으로 붕괴해도 청산 감시/차트 조회가 절대 차단되지 않음
            bot._enter_position(
                {"code": "042700", "name": "한미반도체", "price": fin_px, "target_pivot_line": fin_px * 1.01},
                now_dt=t_ok,
                now_ts=t_ok.timestamp(),
            )
            t_hold = t_ok + timedelta(seconds=5)
            bot._live_prices["042700"] = fin_px * 1.009  # PIVOT_TESTING 구간 진입 -> 120틱 완성봉 확인 위해 _get_120t_df 호출
            bot.on_real_tick({"code": "233740", "price": 9800.0, "qty": 100, "time": t_hold.strftime("%H%M%S")}, now_dt=t_hold, now_ts=t_hold.timestamp())
            t120_before = rest_counts["t120"]
            bot._t120_cache.clear()
            res_hold = bot.run_cycle(now_dt=t_hold, now_ts=t_hold.timestamp())
            self.assertEqual(res_hold["status"], "HOLDING")
            self.assertGreater(rest_counts["t120"], t120_before)

    def test_14_overheated_entry_guard_vwap_ma60_5m_surge(self):
        # 1) 순수 함수 is_overheated_entry 3가지 과열 조건 및 대폭 완화된 기본 허용(VWAP<=8.0%, WMA60<=3.0%) 검증
        ok_n, msg_n = is_overheated_entry(10150.0, vwap=10000.0, ma60_120t=10000.0, recent_5m_low=9900.0)
        self.assertFalse(ok_n)
        self.assertEqual(msg_n, "정상 구간")

        ok_vwap_mid, _ = is_overheated_entry(10750.0, vwap=10000.0, ma60_120t=10550.0, recent_5m_low=10300.0)
        self.assertFalse(ok_vwap_mid)
        ov_vwap, msg_vwap = is_overheated_entry(10850.0, vwap=10000.0, ma60_120t=10600.0, recent_5m_low=10400.0)
        self.assertTrue(ov_vwap)
        self.assertIn("VWAP 과열 이격", msg_vwap)

        ok_ma60_mid, _ = is_overheated_entry(10260.0, vwap=10100.0, ma60_120t=10000.0, recent_5m_low=9900.0)
        self.assertFalse(ok_ma60_mid)
        ov_ma60, msg_ma60 = is_overheated_entry(10310.0, vwap=10100.0, ma60_120t=10000.0, recent_5m_low=9900.0)
        self.assertTrue(ov_ma60)
        self.assertIn("120틱 60이평 과열 이격", msg_ma60)

        ov_5m, msg_5m = is_overheated_entry(10510.0, vwap=10300.0, ma60_120t=10350.0, recent_5m_low=10000.0)
        self.assertTrue(ov_5m)
        self.assertIn("단기 5분 수직급등 피로", msg_5m)

        # 2) evaluate_entry_candidate 연동 검증 (각 과열 사례 차단 & VWAP +4.0% 허용, +5.5% 차단)
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            df_120t = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0)
            fin_px = float(df_120t["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="1D")
            df_2m = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="2min")

            bot = self._new_bot(tmp, api=api, dry_run=True, max_vwap_disp_pct=8.0, f2_signal_vwap_bonus_pct=3.0, strict_first_buy=False)
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))
            t_gold = datetime(2026, 12, 5, 9, 40, 0)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_gold, n_ticks=32)

            # (a) F2 수식 통과 종목은 VWAP 기본(+8.0%)+예외(+3.0%)=+11.0%까지 허용, +11.8%는 차단
            times_1m = pd.date_range("2026-12-05 09:00:00", periods=40, freq="1min")
            vwap_10pct = round(fin_px / 1.10, 2)
            df_1m_vwap_ok = pd.DataFrame({
                "open": [vwap_10pct] * 35 + [vwap_10pct * 1.01] * 5,
                "high": [vwap_10pct * 1.005] * 35 + [fin_px] * 5,
                "low": [vwap_10pct * 0.998] * 40,
                "close": [vwap_10pct] * 39 + [fin_px],
                "volume": [10000] * 39 + [100],
            }, index=times_1m)
            r_v_ok = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m_vwap_ok,
                now_dt=t_gold, now_ts=t_gold.timestamp(),
            )
            self.assertTrue(r_v_ok["should_buy"], r_v_ok)

            vwap_118pct = round(fin_px / 1.118, 2)
            df_1m_vwap = pd.DataFrame({
                "open": [vwap_118pct] * 35 + [vwap_118pct * 1.01] * 5,
                "high": [vwap_118pct * 1.005] * 35 + [fin_px] * 5,
                "low": [vwap_118pct * 0.998] * 40,
                "close": [vwap_118pct] * 39 + [fin_px],
                "volume": [10000] * 39 + [100],
            }, index=times_1m)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_gold, n_ticks=32)
            with self.assertLogs(logger="Scalp120tBot", level="INFO") as cm_v:
                r_v = bot.evaluate_entry_candidate(
                    "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m_vwap,
                    now_dt=t_gold, now_ts=t_gold.timestamp(),
                )
            self.assertFalse(r_v["should_buy"])
            self.assertIn("OVERHEAT_BLOCK", r_v["reason"])
            self.assertIn("VWAP 과열 이격", r_v["reason"])
            self.assertTrue(any("OVERHEAT_BLOCK" in ln for ln in cm_v.output))

            # (b) 기본 봇은 WMA60(+3.5%)·5분저점(+5.5%) 중복 이격을 차단하지 않고 VWAP(+5%)+관문선(+1.5%)만 검증,
            #     명시적으로 임계값 설정한 엄격 봇에서만 각각 차단 확인
            df_1m_ok = pd.DataFrame({
                "open": [fin_px * 0.99] * 40,
                "high": [fin_px * 1.002] * 40,
                "low": [fin_px * 0.985] * 40,
                "close": [fin_px * 0.99] * 39 + [fin_px],
                "volume": [5000] * 40,
            }, index=times_1m)
            df_120t_lag = df_120t.copy()
            t_b = t_gold + timedelta(seconds=20)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_b, n_ticks=32)
            r_m_default = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t_lag, df_2m, df_daily, df_1m_ok,
                now_dt=t_b, now_ts=t_b.timestamp(),
            )
            self.assertTrue(r_m_default["should_buy"], r_m_default)

            with tempfile.TemporaryDirectory() as tmp_strict:
                bot_strict = self._new_bot(
                    tmp_strict, api=api, dry_run=True, max_ma60_disp_pct=2.0, max_5m_surge_pct=5.0,
                    strict_first_buy=False,
                )
                bot_strict.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체")
                _seed_strong_orderflow_and_accel(bot_strict, "042700", price=fin_px, now_dt=t_b, n_ticks=32)
                r_m = bot_strict.evaluate_entry_candidate(
                    "042700", "한미반도체", fin_px, df_120t_lag, df_2m, df_daily, df_1m_ok,
                    now_dt=t_b, now_ts=t_b.timestamp(),
                )
                self.assertFalse(r_m["should_buy"])
                self.assertIn("OVERHEAT_BLOCK", r_m["reason"])
                self.assertIn("120틱 60이평 과열 이격", r_m["reason"])

                # (c) 최근 5분 저점 대비 +5.5% 급등 -> 기본 봇 통과, 엄격 봇 차단
                df_1m_5m = df_1m_ok.copy()
                df_1m_5m.iloc[-2, df_1m_5m.columns.get_loc("low")] = round(fin_px / 1.055, 2)
                t_c = t_gold + timedelta(seconds=40)
                _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_c, n_ticks=32)
                r_5m_default = bot.evaluate_entry_candidate(
                    "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m_5m,
                    now_dt=t_c, now_ts=t_c.timestamp(),
                )
                self.assertTrue(r_5m_default["should_buy"], r_5m_default)

                with tempfile.TemporaryDirectory() as tmp_strict_5m:
                    bot_strict_5m = self._new_bot(
                        tmp_strict_5m, api=api, dry_run=True, max_ma60_disp_pct=3.5, max_5m_surge_pct=5.0,
                        strict_first_buy=False,
                    )
                    bot_strict_5m.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체")
                    _seed_strong_orderflow_and_accel(bot_strict_5m, "042700", price=fin_px, now_dt=t_c, n_ticks=32)
                    r_5m = bot_strict_5m.evaluate_entry_candidate(
                        "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m_5m,
                        now_dt=t_c, now_ts=t_c.timestamp(),
                    )
                    self.assertFalse(r_5m["should_buy"])
                    self.assertIn("OVERHEAT_BLOCK", r_5m["reason"])
                    self.assertIn("단기 5분 수직급등 피로", r_5m["reason"])

            # (d) 정상 이격 구간에서는 진입 통과
            t_d = t_gold + timedelta(seconds=60)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_d, n_ticks=32)
            r_ok = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m_ok,
                now_dt=t_d, now_ts=t_d.timestamp(),
            )
            self.assertTrue(r_ok["should_buy"], r_ok)

    def test_15_check_120t_entry_filter_sma60_tema_align_rising_spread(self):
        # 1) 봉 수 부족 (< 75봉 기본) 차단 & 75~119봉 완화면역 통과(엄격모드만 <120 차단)
        ok_n, msg_n = check_120t_entry_filter(None)
        self.assertFalse(ok_n)
        self.assertIn("120틱 봉 수 부족", msg_n)
        ok_74, msg_74 = check_120t_entry_filter(pd.DataFrame({"close": [10000.0] * 74}))
        self.assertFalse(ok_74)
        self.assertIn("74 < 75", msg_74)
        ok_80, msg_80 = check_120t_entry_filter(pd.DataFrame({"close": [10000.0] * 80}))
        self.assertTrue(ok_80, msg_80)
        self.assertIn("TEMA생략:80봉", msg_80)
        ok_119_strict, msg_119_strict = check_120t_entry_filter(
            pd.DataFrame({"close": [10000.0] * 119}), require_tema_align=True
        )
        self.assertFalse(ok_119_strict)
        self.assertIn("119 < 120", msg_119_strict)

        # 2) 단순60(주황선) +3.0% 초과 과열 차단 (+2.24%는 허용)
        df_sma60_ok = pd.DataFrame({"close": [10000.0] * 115 + [10250.0] * 4 + [10240.0]})
        ok_sma_mid, _ = check_120t_entry_filter(df_sma60_ok)
        self.assertTrue(ok_sma_mid)
        df_sma60 = pd.DataFrame({"close": [10000.0] * 115 + [10360.0] * 4 + [10350.0]})
        ok_sma, msg_sma = check_120t_entry_filter(df_sma60)
        self.assertFalse(ok_sma)
        self.assertIn("단순60 과열", msg_sma)

        # 3) TEMA 역배열 (TEMA60 <= TEMA120): 기본 완화 모드 허용 / 엄격(require_tema_align=True) 시 차단
        df_rev = pd.DataFrame({"close": [10500.0] * 80 + [10200.0] * 40})
        ok_rev_relax, msg_rev_relax = check_120t_entry_filter(df_rev)
        self.assertTrue(ok_rev_relax, msg_rev_relax)
        self.assertIn("[TEMA완화]", msg_rev_relax)
        ok_rev, msg_rev = check_120t_entry_filter(df_rev, require_tema_align=True)
        self.assertFalse(ok_rev)
        self.assertIn("TEMA 역배열", msg_rev)

        # 4) TEMA60 꺾임(t60_cur <= t60_prev): require_tema60_rising=True 시 차단, 기본(False) 시 허용
        df_turn = pd.DataFrame({
            "close": [10000.0] * 90 + [10300.0] * 25 + [10240.0, 10200.0, 10160.0, 10120.0, 10100.0],
        })
        ok_turn, msg_turn = check_120t_entry_filter(df_turn, require_tema_align=True, require_tema60_rising=True)
        self.assertFalse(ok_turn)
        self.assertIn("TEMA60 꺾임", msg_turn)
        ok_turn_off, _ = check_120t_entry_filter(df_turn)
        self.assertTrue(ok_turn_off)

        # 5) TEMA60-120 과열 이격 (+1.5% 초과) 차단
        df_spread = pd.DataFrame({"close": [10000.0] * 100 + [11100.0] * 25 + [10650.0] * 5})
        ok_sp, msg_sp = check_120t_entry_filter(df_spread, require_tema60_rising=False)
        self.assertFalse(ok_sp)
        self.assertIn("TEMA60-120 과열", msg_sp)

        # 6) check_120t_entry_filter 단위 유지 + evaluate_entry_candidate가 VWAP+SMA3-5로 전환되었는지 통합 검증
        df_120t_sma = _make_120t_sma10_60_gc_df(entry_price=10500.0)
        ok_pass, msg_pass = check_120t_entry_filter(df_120t_sma)
        self.assertTrue(ok_pass, msg_pass)
        self.assertIn("통과(SMA60이격:", msg_pass)
        self.assertIn("TEMA이격:", msg_pass)

        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            df_120t = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0)
            fin_px = float(df_120t["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="1D")
            df_2m = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="2min")
            times_1m = pd.date_range("2026-12-05 09:00:00", periods=40, freq="1min")
            df_1m_ok = pd.DataFrame({
                "open": [fin_px * 0.99] * 40,
                "high": [fin_px * 1.002] * 40,
                "low": [fin_px * 0.985] * 40,
                "close": [fin_px * 0.99] * 39 + [fin_px],
                "volume": [5000] * 40,
            }, index=times_1m)

            # TEMA60-120 / max_sma60_disp 엄격 설정이어도 evaluate_entry_candidate는 새 수식 전환으로 통과
            bot = self._new_bot(tmp, api=api, dry_run=True, max_ma60_disp_pct=3.5, max_sma60_disp=0.4, strict_first_buy=False)
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))
            t_pass = datetime(2026, 12, 5, 9, 40, 20)
            api.prices["042700"] = fin_px
            api.daily_dfs["042700"] = df_daily
            api.m2_dfs["042700"] = df_2m
            api.m1_dfs["042700"] = df_1m_ok
            api.t120_dfs["042700"] = df_120t
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_pass, n_ticks=32)
            with self.assertLogs(logger="Scalp120tBot", level="INFO") as cm_buy:
                cyc = bot.run_cycle(now_dt=t_pass, now_ts=t_pass.timestamp())
            self.assertEqual(cyc["status"], "ENTERED")
            self.assertIn("SMA10×WMA5-20(B) 돌파", cyc["signal"]["filter_msg"])
            buy_logs = [ln for ln in cm_buy.output if "[120틱 " in ln and "매수" in ln]
            self.assertTrue(buy_logs and "SMA10×WMA5-20(B) 돌파" in buy_logs[0])

    def test_16_120t_sma10_60_gc_entry_filter_and_dedup(self):
        # 1) 봉 수 부족 (< 62봉)
        ok_n, msg_n = Scalp120tBot.check_120t_sma10_60_entry(None)
        self.assertFalse(ok_n)
        self.assertIn("120틱 봉 부족", msg_n)

        # 2) 단순10 <= 단순60 역배열 차단
        df_rev = pd.DataFrame({"close": [10500.0] * 60 + [10200.0] * 10})
        ok_rev, msg_rev = Scalp120tBot.check_120t_sma10_60_entry(df_rev)
        self.assertFalse(ok_rev)
        self.assertIn("단순10-60 역배열", msg_rev)

        # 3) 오래된 정배열(최근 3봉 이내 신규 GC 아님) 차단
        df_stale = pd.DataFrame({"close": [10000.0] * 50 + [10100.0 + 5.0 * i for i in range(40)]})
        ok_stale, msg_stale = Scalp120tBot.check_120t_sma10_60_entry(df_stale)
        self.assertFalse(ok_stale)
        self.assertIn("신규 GC 미충족", msg_stale)

        # 4) 단순10 기울기 꺾임 및 현재가 < 단순60 차단
        df_slope_drop = pd.DataFrame([
            {"sma10": 10020.0, "sma60": 10010.0, "close": 10030.0},
            {"sma10": 10025.0, "sma60": 10025.0, "close": 10030.0},  # GC 1봉전
            {"sma10": 10040.0, "sma60": 10026.0, "close": 10045.0},
            {"sma10": 10035.0, "sma60": 10027.0, "close": 10035.0},  # s10 꺾임
        ])
        ok_slp, msg_slp = Scalp120tBot.check_120t_sma10_60_entry(df_slope_drop)
        self.assertFalse(ok_slp)
        self.assertIn("단순10 기울기 꺾임", msg_slp)

        df_below_60 = pd.DataFrame([
            {"sma10": 10010.0, "sma60": 10020.0, "close": 10025.0},
            {"sma10": 10030.0, "sma60": 10022.0, "close": 10030.0},
        ])
        ok_b60, msg_b60 = Scalp120tBot.check_120t_sma10_60_entry(df_below_60, current_price=10010.0)
        self.assertFalse(ok_b60)
        self.assertIn("< 단순60", msg_b60)

        # 5) 새 수식(SMA10×WMA5-20 ValueWhen) 진입 통과 + 손절 후 동일 파동 재진입 중복 차단 검증
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            df_120t = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0)
            fin_px = float(df_120t["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="1D")
            df_2m = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="2min")
            times_1m = pd.date_range("2026-12-05 09:00:00", periods=40, freq="1min")
            df_1m = pd.DataFrame({
                "open": [fin_px * 0.99] * 40,
                "high": [fin_px * 1.002] * 40,
                "low": [fin_px * 0.985] * 40,
                "close": [fin_px * 0.99] * 39 + [fin_px],
                "volume": [5000] * 40,
            }, index=times_1m)

            bot = self._new_bot(tmp, api=api, dry_run=True, hard_sl_pct=2.0, use_gate_stop=True, enable_gate_stop_eod_lock=True, strict_first_buy=False)
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))
            t_gold = datetime(2026, 12, 5, 9, 40, 0)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_gold, n_ticks=32)

            api.prices["042700"] = fin_px
            api.daily_dfs["042700"] = df_daily
            api.m2_dfs["042700"] = df_2m
            api.m1_dfs["042700"] = df_1m
            api.t120_dfs["042700"] = df_120t

            cyc_enter = bot.run_cycle(now_dt=t_gold, now_ts=t_gold.timestamp())
            self.assertEqual(cyc_enter["status"], "ENTERED")
            gc_key = cyc_enter["position"]["entry_gc_key"]
            self.assertTrue(gc_key.startswith("SMA10_WMA_VW|"))

            # 손절선(-2% = 10,290원) 이탈 손절(10,280) 후 같은 파동 재진입 차단 확인
            bot.evaluate_position_exit(
                current_price=10280.0,
                now_dt=t_gold + timedelta(seconds=10),
                now_ts=t_gold.timestamp() + 10.0,
            )
            self.assertIsNone(bot.state["position"])
            self.assertFalse(bot.should_stop)
            self.assertEqual(bot.state["last_entry_gc_key"], gc_key)

            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_gold + timedelta(seconds=20), n_ticks=32)
            r_dup = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m,
                now_dt=t_gold + timedelta(seconds=20), now_ts=t_gold.timestamp() + 20.0,
            )
            self.assertFalse(r_dup["should_buy"])
            self.assertIn("필터2 중복차단", r_dup["reason"])

    def test_21_state_date_persists_on_zero_trade_rollover(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "scalp_120t_state.json")
            with open(state_path, "w", encoding="utf-8") as fp:
                json.dump(
                    {
                        "date": "20200101",
                        "position": None,
                        "daily_realized_pnl_pct": -1.5,
                        "trade_count": 1,
                        "trade_history": [{"code": "136540", "side": "SELL"}],
                    },
                    fp,
                )

            bot = self._new_bot(tmp)
            today_s = datetime.now().strftime("%Y%m%d")
            self.assertEqual(bot.state["date"], today_s)
            self.assertEqual(bot._persisted_state_date, "20200101")

            # 매매가 0건이어도 첫 run_cycle 호출 시 디스크 상태 파일 날짜·당일 카운터 즉시 갱신
            now_dt = datetime.now().replace(hour=9, minute=5, second=0, microsecond=0)
            res = bot.run_cycle(now_dt=now_dt, now_ts=now_dt.timestamp())
            self.assertIn(res["status"], ("SCANNING", "OUTSIDE_ENTRY_WINDOW", "REST_QUIET_WINDOW"))

            with open(state_path, "r", encoding="utf-8") as fp:
                saved = json.load(fp)
            self.assertEqual(saved["date"], today_s)
            self.assertEqual(saved["trade_count"], 0)
            self.assertEqual(saved["trade_history"], [])
            self.assertEqual(bot._persisted_state_date, today_s)

            # 자정/다음날 롤오버(오버나잇 포지션 보존 + 날짜 갱신)
            bot.state["position"] = {"code": "005930", "qty": 1, "entry_price": 70000.0}
            next_day = now_dt + timedelta(days=1)
            bot._ensure_today_state(next_day)
            with open(state_path, "r", encoding="utf-8") as fp:
                saved_next = json.load(fp)
            self.assertEqual(saved_next["date"], next_day.strftime("%Y%m%d"))
            self.assertEqual(saved_next["position"]["code"], "005930")

    def test_22_rest_ttl_45s_and_accel_rvp_composite_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            calls = {"m2": 0, "m1": 0}
            df_m2 = _make_gate_above_df(n=30, gate_base=10000.0, final_price=10500.0, freq="2min")
            df_m1 = _make_gate_above_df(n=30, gate_base=10000.0, final_price=10500.0, freq="1min")

            def _get_m2(code):
                calls["m2"] += 1
                return df_m2

            def _get_m1(code):
                calls["m1"] += 1
                return df_m1

            api.get_2m_candles = _get_m2
            api.get_1m_candles = _get_m1

            bot = self._new_bot(tmp, api=api, use_gate_stop=True, hard_sl_pct=2.0)

            # 1) 1분/2분봉 REST 캐시 TTL 45초 검증
            with patch("execution.scalp_120t_bot.is_rest_quiet_window", return_value=False), \
                 patch("execution.scalp_120t_bot.time.time", side_effect=[1000.0, 1000.0, 1040.0, 1040.0, 1046.0, 1046.0]):
                bot._get_2m_df("042700")
                bot._get_1m_df("042700")
                bot._get_2m_df("042700")
                bot._get_1m_df("042700")
                self.assertEqual(calls, {"m2": 1, "m1": 1})
                bot._get_2m_df("042700")
                bot._get_1m_df("042700")
                self.assertEqual(calls, {"m2": 2, "m1": 2})

            # 2) 기본 완화 가속도(min_accel_3s=12, min_rvp_60s=115) & 엄격(min_accel_3s=30) 복합 판정 검증
            t0 = datetime(2026, 12, 8, 9, 50, 0).timestamp()
            with patch.object(bot.strength_engine, "evaluate_entry_strength", return_value={"rvp_valid": True, "rvp_60s": 116.0}):
                bot.accel_engine.rankings["042000"] = 12.0
                ok_relaxed, info_relaxed = bot.check_order_flow_and_accel("042000", df_m1, now_ts=t0)
                self.assertTrue(ok_relaxed)
                self.assertFalse(info_relaxed["accel_combo_used"])

                bot.accel_engine.rankings["042000"] = 7.0
                ok_low_rvp_rel, _ = bot.check_order_flow_and_accel("042000", df_m1, now_ts=t0)
                self.assertFalse(ok_low_rvp_rel)

            with patch.object(bot.strength_engine, "evaluate_entry_strength", return_value={"rvp_valid": True, "rvp_60s": 135.0}):
                bot.accel_engine.rankings["042000"] = 7.0
                ok_rel_combo, info_rel_combo = bot.check_order_flow_and_accel("042000", df_m1, now_ts=t0)
                self.assertTrue(ok_rel_combo)
                self.assertTrue(info_rel_combo["accel_combo_used"])

            # 엄격 모드(min_accel_3s=30)에서는 accel_3s=22일 때 RVP60=130% 실패, >=150% 통과 / accel_3s=19 실패
            bot.min_accel_3s = 30
            with patch.object(bot.strength_engine, "evaluate_entry_strength", return_value={"rvp_valid": True, "rvp_60s": 130.0}):
                bot.accel_engine.rankings["042000"] = 22.0
                ok_low_rvp, info_low = bot.check_order_flow_and_accel("042000", df_m1, now_ts=t0)
                self.assertFalse(ok_low_rvp)
                self.assertFalse(info_low["accel_combo_used"])

            with patch.object(bot.strength_engine, "evaluate_entry_strength", return_value={"rvp_valid": True, "rvp_60s": 162.5}):
                bot.accel_engine.rankings["042000"] = 22.0
                ok_combo, info_combo = bot.check_order_flow_and_accel("042000", df_m1, now_ts=t0)
                self.assertTrue(ok_combo)
                self.assertTrue(info_combo["accel_combo_used"])

                bot.accel_engine.rankings["042000"] = 19.0
                ok_too_slow, _ = bot.check_order_flow_and_accel("042000", df_m1, now_ts=t0)
                self.assertFalse(ok_too_slow)

    def test_23_market_index_vwap_vrebound_override_and_crash_guard(self):
        f = MarketIndexFilter(enable_vwap_block=True)  # 옵트인 VWAP 차단 + V반등 예외(+0.8% & 3분+0.20% & 양봉) 검증
        base_dt = datetime(2026, 12, 8, 9, 4, 0)

        # 계단식 하락: 09:04 VWAP 상단 대량(4050 x 1000) -> 09:05~09:07 하락 후 음봉 마감 (저점 3900)
        seq = [
            (datetime(2026, 12, 8, 9, 4, 10), 4050.0, 1000),
            (datetime(2026, 12, 8, 9, 5, 10), 4000.0, 200),
            (datetime(2026, 12, 8, 9, 5, 50), 3950.0, 200),
            (datetime(2026, 12, 8, 9, 6, 10), 3950.0, 200),
            (datetime(2026, 12, 8, 9, 6, 50), 3900.0, 200),  # 09:06 음봉(3950->3900) 확정용
        ]
        for dt_i, px_i, v_i in seq:
            f.on_tick("233740", px_i, v_i, now_dt=dt_i, now_ts=dt_i.timestamp(), time_hhmmss=dt_i.strftime("%H%M%S"))

        # 09:07:05 아직 직전 완성봉(09:06) 음봉 -> 여전히 VWAP 하단 차단
        t_down = datetime(2026, 12, 8, 9, 7, 5)
        f.on_tick("233740", 3920.0, 10, now_dt=t_down, now_ts=t_down.timestamp(), time_hhmmss=t_down.strftime("%H%M%S"))
        ev_down = f.evaluate("KOSDAQ", now_dt=t_down, now_ts=t_down.timestamp())
        self.assertTrue(ev_down["blocked"])
        self.assertFalse(ev_down["vwap_rebound_override"])
        self.assertIn("VWAP 하단", ev_down["reason"])

        # 09:08 양봉 완성(3910 -> 3945) 후 09:09:10 현재가 3960 (저점 3900 대비 +1.54% >= 0.8%, 3분 +1.54% >= 0.20%, VWAP ~4006 하단)
        f.on_tick("233740", 3910.0, 20, now_dt=datetime(2026, 12, 8, 9, 8, 10), now_ts=datetime(2026, 12, 8, 9, 8, 10).timestamp(), time_hhmmss="090810")
        f.on_tick("233740", 3945.0, 20, now_dt=datetime(2026, 12, 8, 9, 8, 50), now_ts=datetime(2026, 12, 8, 9, 8, 50).timestamp(), time_hhmmss="090850")
        t_reb = datetime(2026, 12, 8, 9, 9, 10)
        f.on_tick("233740", 3960.0, 20, now_dt=t_reb, now_ts=t_reb.timestamp(), time_hhmmss="090910")

        ev_reb = f.evaluate("KOSDAQ", now_dt=t_reb, now_ts=t_reb.timestamp())
        self.assertFalse(ev_reb["blocked"], ev_reb)
        self.assertFalse(ev_reb["vwap_confirmed"])
        self.assertTrue(ev_reb["vwap_rebound_override"])
        self.assertGreaterEqual(ev_reb["rebound_from_low_pct"], 0.8)

    def test_24_tema_mild_inverse_entry_and_overheat_thresholds(self):
        # 1) TEMA60 <= TEMA120 역배열이라도 상승 전환 중이고 -0.5% 이내(-0.43%)면 초기 진입 허용
        closes_mild = [10400.0] * 40 + [11000.0] * 75 + [10300.0] * 50 + [10300.0 + 28.0 * i for i in range(1, 7)]
        t0 = datetime(2026, 12, 8, 9, 30, 0)
        df_mild = pd.DataFrame([
            {
                "time": (t0 + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"),
                "open": round(c * 0.999, 2),
                "high": round(c * 1.002, 2),
                "low": round(c * 0.998, 2),
                "close": round(c, 2),
                "volume": 5000,
            }
            for i, c in enumerate(closes_mild)
        ])
        ok_mild_rel, msg_mild_rel = check_120t_entry_filter(df_mild)
        self.assertTrue(ok_mild_rel, msg_mild_rel)
        self.assertIn("[TEMA완화]", msg_mild_rel)

        ok_mild, msg_mild = check_120t_entry_filter(df_mild, require_tema_align=True, require_tema60_rising=True)
        self.assertTrue(ok_mild, msg_mild)
        self.assertIn("[초기상승]", msg_mild)

        # 엄격 모드(require_tema_align=True, min_tema_spread=0.0)에서는 여전히 차단
        ok_strict, msg_strict = check_120t_entry_filter(
            df_mild, min_tema_spread=0.0, require_tema_align=True, require_tema60_rising=True
        )
        self.assertFalse(ok_strict)
        self.assertIn("TEMA 역배열", msg_strict)

        # 2) -0.5% 이내라도 TEMA60이 상승 중이 아니면(엄격 모드) 차단
        closes_flat = [10500.0] * 70 + [10500.0 - 4.0 * i for i in range(45)] + [10324.0, 10324.0, 10324.0, 10323.0, 10322.0]
        ok_nr, msg_nr = check_120t_entry_filter(
            pd.DataFrame({"close": closes_flat}), require_tema_align=True, require_tema60_rising=True
        )
        self.assertFalse(ok_nr)
        self.assertIn("T60미상승", msg_nr)

        # 2-b) 현재가가 단순60(SMA60) 아래에 머문 채 TEMA 미세 반등만 나타난 경우(엄격 모드) 차단
        df_below_sma = pd.DataFrame({"close": [10500.0] * 80 + [10200.0] * 40})
        ok_below, msg_below = check_120t_entry_filter(
            df_below_sma, require_tema_align=True, require_tema60_rising=True
        )
        self.assertFalse(ok_below)
        self.assertIn("SMA60하회", msg_below)

        # 3) 단순60 상회 + TEMA60 상승 전환 중이어도 역배열 이격 -0.5% 초과(-1.05%)는(엄격 모드) 차단
        closes_deep = [10400.0] * 40 + [11600.0] * 75 + [10300.0] * 50 + [10300.0 + 35.0 * i for i in range(1, 7)]
        ok_deep, msg_deep = check_120t_entry_filter(
            pd.DataFrame({"close": closes_deep}), require_tema_align=True, require_tema60_rising=True
        )
        self.assertFalse(ok_deep)
        self.assertIn("TEMA 역배열", msg_deep)
        self.assertIn("<-0.50%", msg_deep)
        # 반면 완화 모드 기본에서는 deep inverse라도 SMA60 이하로 과열되지 않으면 통과
        ok_deep_relax, _ = check_120t_entry_filter(pd.DataFrame({"close": closes_deep}))
        self.assertTrue(ok_deep_relax)

        # 4) evaluate_entry_candidate 통합 검증: TEMA 역배열 구간에서도 새 수식(SMA10×WMA5-20) & VWAP +3.1% 통과
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            df_mild_v = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0)
            bot = self._new_bot(tmp, api=api, dry_run=True, strict_first_buy=False)
            fin_px = float(df_mild_v["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="1D")
            df_2m = _make_gate_above_df(n=40, gate_base=fin_px * 1.034, final_price=fin_px, freq="2min")
            times_1m = pd.date_range("2026-12-08 09:00:00", periods=40, freq="1min")
            vwap_ok = round(fin_px / 1.031, 2)  # VWAP +3.1% 이격(<= 5.0%)
            df_1m = pd.DataFrame({
                "open": [vwap_ok] * 35 + [vwap_ok * 1.01] * 5,
                "high": [fin_px * 1.002] * 40,
                "low": [vwap_ok * 0.995] * 40,
                "close": [vwap_ok] * 39 + [fin_px],
                "volume": [10000] * 39 + [100],
            }, index=times_1m)

            self.assertTrue(bot.on_condition_insert("006340", "Traiding", price_hint=fin_px, name_hint="대원전선"))
            t_ev = datetime(2026, 12, 8, 9, 36, 40)
            _seed_strong_orderflow_and_accel(bot, "006340", price=fin_px, now_dt=t_ev, n_ticks=32)
            r_enter = bot.evaluate_entry_candidate(
                "006340", "대원전선", fin_px, df_mild_v, df_2m, df_daily, df_1m,
                now_dt=t_ev, now_ts=t_ev.timestamp(),
            )
            self.assertTrue(r_enter["should_buy"], r_enter)
            self.assertIn("SMA10×WMA5-20(B) 돌파", r_enter["filter_msg"])

    def test_25_filter_reject_logging_60s_pullback_gc_and_vwap_buffers(self):
        # 1) MarketIndexFilter -0.12% VWAP 버퍼(옵트인): VWAP 56,939.2 대비 56,885(-0.095%) 허용, 56,800(-0.24%) 차단
        f_idx = MarketIndexFilter(hold_sec=0.0, min_warmup_ticks=3, enable_vwap_block=True)
        t0_idx = datetime(2026, 12, 9, 11, 20, 0)
        for k, px_k, v_k in [(0, 56939.2, 1000), (1, 56939.2, 1000), (2, 57020.0, 100)]:
            tk = t0_idx + timedelta(seconds=k * 5)
            f_idx.on_tick("122630", px_k, v_k, now_dt=tk, now_ts=tk.timestamp(), time_hhmmss=tk.strftime("%H%M%S"))
        ev_above = f_idx.evaluate("KOSPI", now_dt=t0_idx + timedelta(seconds=10), now_ts=(t0_idx + timedelta(seconds=10)).timestamp())
        self.assertFalse(ev_above["blocked"], ev_above)

        t_dip = t0_idx + timedelta(seconds=20)
        f_idx.on_tick("122630", 56885.0, 10, now_dt=t_dip, now_ts=t_dip.timestamp(), time_hhmmss=t_dip.strftime("%H%M%S"))
        ev_buf = f_idx.evaluate("KOSPI", now_dt=t_dip, now_ts=t_dip.timestamp())
        self.assertFalse(ev_buf["blocked"], ev_buf)

        t_low = t0_idx + timedelta(seconds=30)
        f_idx.on_tick("122630", 56800.0, 10, now_dt=t_low, now_ts=t_low.timestamp(), time_hhmmss=t_low.strftime("%H%M%S"))
        ev_low = f_idx.evaluate("KOSPI", now_dt=t_low, now_ts=t_low.timestamp())
        self.assertTrue(ev_low["blocked"])
        self.assertIn("VWAP 하단", ev_low["reason"])

        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            bot = self._new_bot(
                tmp, api=api, dry_run=True, enable_market_filter=False,
                enable_flow_filter=True, enable_eviction=True,
                tp_exit_cooldown_sec=600.0, sl_exit_cooldown_sec=1800.0,
                strict_first_buy=False,
            )

            # 2) [필터1/2/3 미달] 60초 간격 Throttled logger.info 로깅 + 새 120틱 수식 점심(12:15) 진입 검증
            df_80 = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0)
            fin_px = float(df_80["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 0.99, final_price=fin_px, freq="1D")
            df_2m_bad = _make_gate_above_df(n=40, gate_base=fin_px * 1.10, final_price=fin_px, freq="2min")
            df_daily_bad = _make_gate_above_df(n=40, gate_base=fin_px * 1.10, final_price=fin_px, freq="1D")
            df_2m_ok = _make_gate_above_df(n=40, gate_base=fin_px * 0.992, final_price=fin_px, freq="2min")
            df_2m_ok["theme_gate"] = round(fin_px * 0.992, 2)
            times_1m = pd.date_range("2026-12-09 09:00:00", periods=40, freq="1min")
            df_1m_ok = pd.DataFrame({
                "open": [fin_px * 0.99] * 40,
                "high": [fin_px * 1.002] * 40,
                "low": [fin_px * 0.985] * 40,
                "close": [fin_px * 0.99] * 39 + [fin_px],
                "volume": [5000] * 40,
            }, index=times_1m)

            self.assertTrue(bot.on_condition_insert("004310", "Traiding1", price_hint=fin_px, name_hint="현대약품"))
            with bot._cond_lock:
                bot.condition_picks["004310"]["catalyst_tier"] = "BREAKING_CATALYST"
            t_ev = datetime(2026, 12, 9, 12, 15, 0)

            with self.assertLogs(logger="Scalp120tBot", level="INFO") as cm_f1:
                for sec in (0, 30, 61):
                    ti = t_ev + timedelta(seconds=sec)
                    r1 = bot.evaluate_entry_candidate(
                        "004310", "현대약품", fin_px, df_80, df_2m_bad, df_daily_bad, df_1m_ok,
                        now_dt=ti, now_ts=ti.timestamp(),
                    )
                    self.assertIn("[필터1 미달]", r1["reason"])
            f1_logs = [ln for ln in cm_f1.output if "[현대약품(004310)] 필터1 미달" in ln]
            self.assertEqual(len(f1_logs), 2, f"60초 스로틀 위반: {f1_logs}")

            # 필터2 미달 1회, 필터3 미달(점심 115% 기준) 1회 로깅 확인 후 점심 RVP60=116%, accel=12 통과 확인
            df_80_flat = pd.DataFrame({"close": [fin_px] * 80})
            with self.assertLogs(logger="Scalp120tBot", level="INFO") as cm_f23:
                r2 = bot.evaluate_entry_candidate(
                    "004310", "현대약품", fin_px, df_80_flat, df_2m_ok, df_daily, df_1m_ok,
                    now_dt=t_ev, now_ts=t_ev.timestamp(),
                )
                self.assertIn("[필터2 미달]", r2["reason"])
                with patch.object(bot.strength_engine, "evaluate_entry_strength", return_value={"rvp_valid": True, "rvp_60s": 110.0}):
                    bot.accel_engine.rankings["004310"] = 12.0
                    r3 = bot.evaluate_entry_candidate(
                        "004310", "현대약품", fin_px, df_80, df_2m_ok, df_daily, df_1m_ok,
                        now_dt=t_ev, now_ts=t_ev.timestamp(),
                    )
                    self.assertIn("[필터3 미달]", r3["reason"])
            self.assertTrue(any("필터2 미달:" in ln for ln in cm_f23.output))
            self.assertTrue(any("필터3 미달:" in ln for ln in cm_f23.output))

            with patch.object(bot.strength_engine, "evaluate_entry_strength", return_value={"rvp_valid": True, "rvp_60s": 116.0}):
                bot.accel_engine.rankings["004310"] = 12.0
                r_ok = bot.evaluate_entry_candidate(
                    "004310", "현대약품", fin_px, df_80, df_2m_ok, df_daily, df_1m_ok,
                    now_dt=t_ev, now_ts=t_ev.timestamp(),
                )
                self.assertTrue(r_ok["should_buy"], r_ok)
                self.assertIn("SMA10×WMA5-20(B) 돌파", r_ok["filter_msg"])

            # 3) _evict_stale_candidates BELOW_VWAP: 캐시 1분봉 VWAP(10,000) 기준 -0.5% 여유 -> 9,965 생존, 9,940 퇴출
            from collections import deque

            bot.on_condition_insert("005010", "Traiding1", price_hint=10000.0, name_hint="생존종목")
            t_evict = datetime(2026, 12, 9, 11, 30, 0)
            df_m1_vw = pd.DataFrame({
                "close": [10000.0] * 10,
                "volume": [10000] * 10,
            }, index=pd.date_range("2026-12-09 09:00:00", periods=10, freq="1min"))
            bot._m1_cache["005010"] = (t_evict.timestamp(), df_m1_vw)
            bot._live_prices["005010"] = 9965.0  # -0.35% (> -0.5%)
            bot._bar_120t_ts["005010"] = deque([t_evict.timestamp() - 10.0])
            bot._stock_vwap_state["005010"] = {"date": "20261209", "cum_pv": 10050.0 * 100, "cum_vol": 100, "ticks": 5}
            with bot._cond_lock:
                bot.condition_picks["005010"]["first_seen"] = t_evict.timestamp() - 200.0
                bot.condition_picks["005010"]["evict_after"] = t_evict.timestamp() + 900.0
            ev_surv = bot._evict_stale_candidates(now_dt=t_evict, now_ts=t_evict.timestamp())
            self.assertEqual(ev_surv, [])

            bot._live_prices["005010"] = 9940.0  # -0.60% (< 9,950)
            ev_drop = bot._evict_stale_candidates(now_dt=t_evict, now_ts=t_evict.timestamp())
            self.assertEqual(ev_drop, ["005010"])
            self.assertIn("BELOW_VWAP(9,940<9,950, VWAP:10,000)", bot.condition_picks["005010"]["evict_reason"])

    def test_26_vwap_sma3_5_chase_rr_and_gijun_seryek_split_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            bot = self._new_bot(
                tmp, api=api, dry_run=True, enable_market_filter=False,
                max_gate_chase_pct=6.0, enable_rr_filter=True, enable_gijun_ladder_exit=True,
                use_gate_stop=True, hard_sl_pct=2.0,
                strict_first_buy=False,
            )
            t_ev = datetime(2026, 12, 9, 9, 35, 0)
            entry_px = 10000.0

            # 1) 필터1 관문선 추격 상한(+6.0%) 검증: +2.04%(gate=9,800 -> 10,000)는 통과, +7.5%(gate=9,300 -> 10,000) 차단
            df_daily_low = _make_gate_above_df(n=40, gate_base=9700.0, final_price=entry_px, freq="1D")
            df_daily_low["theme_gate"] = 9700.0
            df_2m_low = _make_gate_above_df(n=40, gate_base=9900.0, final_price=entry_px, freq="2min")
            df_2m_low["theme_gate"] = 9800.0
            df_daily_far = df_daily_low.copy()
            df_daily_far["theme_gate"] = 9200.0
            df_2m_far = df_2m_low.copy()
            df_2m_far["theme_gate"] = 9300.0
            df_120t_v = _make_120t_sma10_wma_valuewhen_df(entry_price=entry_px, prior_low_mult=0.992)
            df_1m = pd.DataFrame({
                "close": [9900.0] * 10,
                "volume": [10000] * 10,
            }, index=pd.date_range("2026-12-09 09:20:00", periods=10, freq="1min"))
            bot.on_condition_insert("005020", "Traiding1", price_hint=entry_px, name_hint="목표테스트")
            _seed_strong_orderflow_and_accel(bot, "005020", price=entry_px, now_dt=t_ev, n_ticks=20)

            r_within_chase = bot.evaluate_entry_candidate(
                "005020", "목표테스트", entry_px, df_120t_v, df_2m_low, df_daily_low, df_1m,
                now_dt=t_ev, now_ts=t_ev.timestamp(),
            )
            self.assertTrue(r_within_chase["should_buy"], r_within_chase)

            _seed_strong_orderflow_and_accel(bot, "005020", price=entry_px, now_dt=t_ev + timedelta(seconds=2), n_ticks=20)
            r_chase = bot.evaluate_entry_candidate(
                "005020", "목표테스트", entry_px, df_120t_v, df_2m_far, df_daily_far, df_1m,
                now_dt=t_ev + timedelta(seconds=2), now_ts=t_ev.timestamp() + 2.0,
            )
            self.assertFalse(r_chase["should_buy"])
            self.assertIn("관문선 추격 상한 초과", r_chase["reason"])

            # 1-b) -0.12% 허용 구간(2분봉 계산 관문선 ~10,012 <= 10,000*1.002)에서 일봉(5,800) 폴백 추격오차단 없이 통과 검증
            from execution.indicators import calculate_theme_gate_line as _calc_tgl

            df_daily_deep = _make_gate_above_df(n=40, gate_base=5800.0, final_price=entry_px, freq="1D")
            closes_2m_seed = [10050.0] * 15 + [9920.0] * 10 + [10015.0] * 15
            df_2m_seed = pd.DataFrame({
                "open": [c * 0.999 for c in closes_2m_seed],
                "high": [c * 1.002 for c in closes_2m_seed],
                "low": [c * 0.998 for c in closes_2m_seed],
                "close": closes_2m_seed,
                "volume": [10000] * len(closes_2m_seed),
            }, index=pd.date_range("2026-12-09 09:00:00", periods=len(closes_2m_seed), freq="2min"))
            seed_gv = float(_calc_tgl(df_2m_seed, p1=5, p2=20)["theme_gate"].iloc[-1])
            scale_k = 10012.0 / seed_gv
            df_2m_edge = df_2m_seed.copy()
            for col in ("open", "high", "low", "close"):
                df_2m_edge[col] = df_2m_edge[col] * scale_k
            edge_gv = float(_calc_tgl(df_2m_edge, p1=5, p2=20)["theme_gate"].iloc[-1])
            self.assertGreater(edge_gv, entry_px)
            self.assertLessEqual(edge_gv, entry_px * 1.002)
            _seed_strong_orderflow_and_accel(bot, "005020", price=entry_px, now_dt=t_ev, n_ticks=20)
            r_edge_ok = bot.evaluate_entry_candidate(
                "005020", "목표테스트", entry_px, df_120t_v, df_2m_edge, df_daily_deep, df_1m,
                now_dt=t_ev, now_ts=t_ev.timestamp(),
            )
            self.assertTrue(r_edge_ok["should_buy"], r_edge_ok)
            self.assertEqual(r_edge_ok["gate_line_source"], "2m:theme_gate")
            self.assertAlmostEqual(r_edge_ok["gate_price"], edge_gv, delta=0.05)

            # 2) 필터5 손익비 체크: 기준선(10,030)이 +0.4%(10,040) 미만이면 차단
            df_2m_tight = _make_gate_above_df(n=40, gate_base=9950.0, final_price=entry_px, freq="2min")
            df_2m_tight["theme_gate"] = 9900.0
            df_2m_tight["theme_gijun"] = 10030.0
            df_2m_tight["theme_seryek"] = 10300.0
            r_rr = bot.evaluate_entry_candidate(
                "005020", "목표테스트", entry_px, df_120t_v, df_2m_tight, df_daily_low, df_1m,
                now_dt=t_ev, now_ts=t_ev.timestamp(),
            )
            self.assertFalse(r_rr["should_buy"])
            self.assertIn("목표가 여력 부족", r_rr["reason"])

            # 3) 실제 수식 기반(80봉 2분봉 theme_gijun/theme_seryek) 추출 + 다단 기준선 추격(10,120 -> 10,350) 및 실패 시 세력선(10,220) 이탈 전량 익절
            closes_80 = (
                [9800.0] * 25
                + [9800.0 + 25.0 * i for i in range(42)]
                + [10825.0 - 40.0 * i for i in range(1, 6)]
                + [10625.0 + 20.0 * i for i in range(8)]
            )
            df_2m_calc = pd.DataFrame({
                "open": [c * 0.998 for c in closes_80],
                "high": [c * 1.003 for c in closes_80],
                "low": [c * 0.997 for c in closes_80],
                "close": closes_80,
                "volume": [10000] * len(closes_80),
            }, index=pd.date_range("2026-12-09 09:00:00", periods=len(closes_80), freq="2min"))
            gj_calc, gj_src, sy_calc, _ = Scalp120tBot._extract_tf_gijun_seryek(df_2m_calc, allow_compute=True)
            self.assertEqual(gj_calc, 10825.0)
            self.assertEqual(gj_src, "calc:theme_gijun")

            df_2m_good = _make_gate_above_df(n=40, gate_base=9950.0, final_price=entry_px, freq="2min")
            df_2m_good["theme_gate"] = 9900.0
            df_2m_good["theme_gijun"] = 10120.0
            df_2m_good["theme_seryek"] = 10220.0
            df_daily_multi = df_daily_low.copy()
            df_daily_multi["theme_gijun"] = 10350.0
            r_ok = bot.evaluate_entry_candidate(
                "005020", "목표테스트", entry_px, df_120t_v, df_2m_good, df_daily_multi, df_1m,
                now_dt=t_ev, now_ts=t_ev.timestamp(),
            )
            self.assertTrue(r_ok["should_buy"], r_ok)
            self.assertEqual(r_ok["gate_price"], 9900.0)
            self.assertEqual(r_ok["gijun_levels"], [10120.0, 10350.0])
            self.assertEqual(r_ok["entry_stop_price"], 9880.2)

            api.prices["005020"] = entry_px
            api.daily_dfs["005020"] = df_daily_multi
            api.m2_dfs["005020"] = df_2m_good
            api.m1_dfs["005020"] = df_1m
            api.t120_dfs["005020"] = df_120t_v

            cyc = bot.run_cycle(now_dt=t_ev, now_ts=t_ev.timestamp())
            self.assertEqual(cyc["status"], "ENTERED")
            pos = bot.state["position"]
            self.assertEqual(pos["target_gijun"], 10120.0)
            self.assertEqual(pos["trailing_gijun_floor"], 0.0)
            orig_qty = pos["qty"]

            # 1차 기준선 돌파 전: 관문선 9,900 하단 -0.2%(9,925 >= 9,880.2, 2차대기저가=9,920 위) 생존
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=9925.0, now_dt=t_ev + timedelta(seconds=10), now_ts=t_ev.timestamp() + 10.0
            ))

            # 1번째 기준선(10,120) 확실 돌파(10,150 >= 10,120*1.002) -> 분할매도 없이 지지선(10,104.8) 승격 + 다음 기준선(10,350) 추격!
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10150.0, now_dt=t_ev + timedelta(seconds=20), now_ts=t_ev.timestamp() + 20.0
            ))
            self.assertEqual(bot.state["position"]["cleared_gijun_levels"], [10120.0])
            self.assertEqual(bot.state["position"]["target_gijun"], 10350.0)
            self.assertAlmostEqual(bot.state["position"]["trailing_gijun_floor"], 10104.82, delta=0.1)

            # 세력선(10,220) 상회(10,250) 후 2차 기준선(10,350) 돌파 실패 -> 세력선(10,220) 하향 이탈(10,190) 시 전량 익절
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10250.0, now_dt=t_ev + timedelta(seconds=30), now_ts=t_ev.timestamp() + 30.0
            ))
            r_tp_fb = bot.evaluate_position_exit(
                current_price=10190.0, now_dt=t_ev + timedelta(seconds=40), now_ts=t_ev.timestamp() + 40.0
            )
            self.assertIsNotNone(r_tp_fb)
            self.assertFalse(r_tp_fb["partial"])
            self.assertEqual(r_tp_fb["exit_type"], "TAKE_PROFIT_GIJUN_FAIL_FALLBACK")
            self.assertEqual(r_tp_fb["qty"], orig_qty)
            self.assertIn("세력선(10,220) 이탈", r_tp_fb["reason"])
            self.assertIsNone(bot.state["position"])

            # 4) 돌파 기준선 추격 지지선(10,104.82) 이탈 익절 + LIVE 매도 전 2차 저점 대기주문 자동취소 검증
            with tempfile.TemporaryDirectory() as tmp2:
                api2 = _DummyAPI()
                api2.holdings = {"005020": {"qty": 10, "current_price": 10090.0}}
                bot_live = self._new_bot(
                    tmp2, api=api2, dry_run=False,
                    enable_gijun_ladder_exit=True, use_gate_stop=True,
                )
                bot_live.state["position"] = {
                    "code": "005020", "name": "목표테스트", "qty": 10, "orig_qty": 10,
                    "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t_ev.timestamp(),
                    "max_price": 10160.0, "max_profit_pct": 1.6,
                    "gate_price": 9900.0, "entry_stop_price": 9880.2,
                    "gijun_levels": [10120.0, 10350.0],
                    "cleared_gijun_levels": [10120.0],
                    "target_gijun": 10350.0,
                    "trailing_gijun_floor": 10104.82,
                    "buy2_done": False,
                    "pending_buy2": {"order_no": "ORD_BUY2_LIVE", "price": 9920.0, "qty": 40, "filled_qty": 0},
                    "half_sold": False,
                    "partial_realized_won": 0.0,
                }
                r_trail_live = bot_live.evaluate_position_exit(
                    current_price=10090.0, now_dt=t_ev + timedelta(seconds=50), now_ts=t_ev.timestamp() + 50.0,
                    holdings=api2.holdings,
                )
                self.assertTrue(r_trail_live["pending"])
                self.assertEqual(r_trail_live["exit_type"], "TAKE_PROFIT_GIJUN_TRAIL")
                self.assertEqual(r_trail_live["qty"], 10)
                self.assertIn(("ORD_BUY2_LIVE", "005020", 40, None), api2.cancel_calls)

                api2.holdings["005020"]["qty"] = 0
                api2.filled_orders = [{"order_no": "ORD_SELL_1", "code": "005020", "filled_qty": 10, "filled_price": 10090.0}]
                r_done = bot_live.evaluate_position_exit(
                    current_price=10090.0, now_dt=t_ev + timedelta(seconds=51), now_ts=t_ev.timestamp() + 51.0,
                    holdings=api2.holdings,
                )
                self.assertFalse(r_done["pending"])
                self.assertEqual(r_done["exit_type"], "TAKE_PROFIT_GIJUN_TRAIL")
                self.assertIsNone(bot_live.state["position"])

    def test_27_continuous_top5_strength_worker_dedup_vref_and_pinning(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            # 1) _v_ref_cache가 하드코딩 20M이 아니라 실제 1분봉 거래대금 기준으로 계산되는지 검증
            t_bars = pd.date_range("2026-12-05 09:00:00", periods=25, freq="1min")
            api.m1_dfs["042000"] = pd.DataFrame({
                "time": [dt.strftime("%Y-%m-%d %H:%M:%S") for dt in t_bars],
                "open": [20000.0] * 25,
                "high": [20100.0] * 25,
                "low": [19900.0] * 25,
                "close": [20000.0] * 25,
                "volume": [5000] * 25,  # 20,000 * 5,000 = 100,000,000원/분
            })

            bot = self._new_bot(tmp, api=api, enable_market_filter=False)
            df_1m = bot._get_1m_df("042000")
            self.assertFalse(df_1m.empty)
            self.assertIn("042000", bot._v_ref_cache)
            self.assertGreater(bot._v_ref_cache["042000"], 90_000_000.0)

            # 2) grp_no='3'+'5' 중복 0B 틱 수신 시 strength_engine / accel_engine / 120틱 중복 집계 차단 검증
            t_tick = datetime(2026, 12, 5, 9, 50, 10)
            bot.on_condition_insert(
                "042000", "Traiding", price_hint=20000.0, name_hint="카페24",
                now_dt=t_tick - timedelta(seconds=2), now_ts=t_tick.timestamp() - 2.0,
            )
            base_tick = {
                "code": "042000",
                "exchange": "KRX",
                "price": 20000.0,
                "qty": 500,
                "raw_15": "+500",
                "accum_volume": 54000,
                "time": "095009",
                "gangdo": 150.0,
            }
            bot.on_real_tick(base_tick, now_dt=t_tick - timedelta(seconds=1), now_ts=t_tick.timestamp() - 1.0)
            dup_tick = {
                "code": "042000",
                "exchange": "KRX",
                "price": 20000.0,
                "qty": 1000,
                "raw_15": "+1000",
                "accum_volume": 55000,
                "time": "095010",
                "gangdo": 160.0,
            }
            bot.on_real_tick(dict(dup_tick), now_dt=t_tick, now_ts=t_tick.timestamp())
            bot.on_real_tick(dict(dup_tick), now_dt=t_tick, now_ts=t_tick.timestamp() + 0.01)
            snap_after_dup = bot.strength_engine.evaluate_entry_strength(
                "042000", df_1m=df_1m, now_ts=t_tick.timestamp() + 0.02, enforce_min_turnover=False, mutate_state=False
            )
            self.assertEqual(snap_after_dup["live_ticks"], 2)
            # base(500*20,000=10M) + 1회 dup(1000*20,000=20M) = ~30M (중복이면 50M)
            self.assertAlmostEqual(bot.strength_engine._states["042000"].b_60, 30_000_000.0, delta=300_000.0)
            self.assertEqual(bot.accel_engine.rankings.get("042000", 0.0), 1.0)
            self.assertEqual(len(bot.data_managers["042000"].current_120t_buffer), 2)
            self.assertEqual(bot._stock_vwap_state["042000"]["ticks"], 2)

            # 동일 초(095010) 내 누적거래량이 증가한 실제 다음 체결은 정상 반영
            next_tick = {**dup_tick, "qty": 500, "raw_15": "+500", "accum_volume": 55500}
            bot.on_real_tick(next_tick, now_dt=t_tick, now_ts=t_tick.timestamp() + 0.05)
            snap_after_next = bot.strength_engine.evaluate_entry_strength(
                "042000", df_1m=df_1m, now_ts=t_tick.timestamp() + 0.06, enforce_min_turnover=False, mutate_state=False
            )
            self.assertEqual(snap_after_next["live_ticks"], 3)
            self.assertAlmostEqual(bot.strength_engine._states["042000"].b_60, 40_000_000.0, delta=400_000.0)
            self.assertEqual(bot.accel_engine.rankings.get("042000", 0.0), 2.0)
            self.assertEqual(len(bot.data_managers["042000"].current_120t_buffer), 3)
            self.assertEqual(bot._stock_vwap_state["042000"]["ticks"], 3)

            # ExecutionStrengthEngine.on_tick 직접 중복 호출(accum_volume + time 동일) 방어 확인
            bot.strength_engine.on_tick(next_tick, v_ref_1m=bot._v_ref_cache["042000"], now_ts=t_tick.timestamp() + 0.07)
            snap_direct_dup = bot.strength_engine.evaluate_entry_strength(
                "042000", df_1m=df_1m, now_ts=t_tick.timestamp() + 0.08, enforce_min_turnover=False, mutate_state=False
            )
            self.assertEqual(snap_direct_dup["live_ticks"], 3)
            self.assertAlmostEqual(bot.strength_engine._states["042000"].b_60, 40_000_000.0, delta=400_000.0)

            # 3) 3초 이상 침묵 종목의 accel_3s 왜곡(고정값 잔존) 방지 & mocking 호환 검증
            bot.accel_engine.tick_buffers["005010"] = deque([time.time() - 5.0, time.time() - 4.0])
            bot.accel_engine.rankings["005010"] = 35.0
            self.assertEqual(bot._prune_and_get_accel_3s("005010"), 0.0)
            self.assertEqual(bot.accel_engine.rankings["005010"], 0.0)
            bot.accel_engine.rankings["005020"] = 22.0  # tick_buffers 없는 mock 값 보존
            self.assertEqual(bot._prune_and_get_accel_3s("005020"), 22.0)

            # 4) 10개 후보 중 grp_no='5' 감시 풀 상시 체결강도 측정 -> 항상 Top 5 선정 & WS 핀닝 검증
            ws = _DummyWSClient()
            bot2 = self._new_bot(tmp, api=_DummyAPI(), enable_market_filter=False, top1_leader_only=False)
            bot2.ws_client = ws
            t_scan = datetime(2026, 12, 5, 9, 40, 0)
            codes_10 = [f"0051{i}0" for i in range(10)]
            for idx, cc in enumerate(codes_10):
                bot2.on_condition_insert(
                    cc,
                    "Traiding",
                    price_hint=10500.0,
                    name_hint=f"후보{idx}",
                    now_dt=t_scan,
                    now_ts=t_scan.timestamp() + idx * 0.01,
                )

            # 체결 틱 워밍 전에도 항상 5개 Top 5 선정 보장
            cold_top5 = bot2.refresh_watch_pool_strength(now_dt=t_scan, now_ts=t_scan.timestamp(), allow_rest_seed=False)
            self.assertEqual(len(cold_top5), 5)
            self.assertEqual(len(bot2.get_top5_strength_picks()), 5)

            # 앞쪽 5종목(005100~005140: 초기 cold_top5에 없던 종목들)에 강한 30초+ 실체결 수급 유입
            # -> 히스테리시스(*1.08+2)를 뚫고 Top 5 자동 승격 + grp_no='5'(최대 15슬롯=지수2+후보13) 핀닝 검증
            surge_codes = codes_10[:5]
            for s_idx, cc in enumerate(surge_codes):
                _seed_strong_orderflow_and_accel(bot2, cc, 10500.0, t_scan, n_ticks=32 + s_idx)

            # 추가 후보 6종목 편입 -> 총 16개 후보(>13) 상황에서도 Top 5 + 지수2가 15슬롯 안에 고정되는지 확인
            extra_codes = [f"0052{i}0" for i in range(6)]
            for idx, cc in enumerate(extra_codes):
                bot2.on_condition_insert(
                    cc, "Traiding", price_hint=10500.0, name_hint=f"추가{idx}",
                    now_dt=t_scan, now_ts=t_scan.timestamp() + 0.5 + idx * 0.01,
                )

            warm_top5 = bot2.refresh_watch_pool_strength(now_dt=t_scan, now_ts=t_scan.timestamp(), allow_rest_seed=False)
            self.assertEqual(len(warm_top5), 5)
            self.assertEqual(set(p["code"] for p in warm_top5), set(surge_codes))
            self.assertEqual(warm_top5[0]["code"], surge_codes[-1])

            bot2._sync_ws_subscriptions()
            self.assertTrue(ws.top10_sync_calls)
            synced = ws.top10_sync_calls[-1][0]
            self.assertEqual(len(synced), 15)
            for proxy in MARKET_INDEX_PROXY_CODES:
                self.assertIn(proxy, synced)
            for cc in surge_codes:
                self.assertIn(cc, synced)
            self.assertEqual(ws._focus_ob_code[0], warm_top5[0]["code"])

            # 4-b) KiwoomWebSocketClient.receive_messages 단계에서 0B 중복 프레임 사전 차단 검증
            from execution.test_p0_catalyst_foundation import _import_ws_client_class
            WSCls = _import_ws_client_class()

            class _FakeWS:
                def __init__(self, msgs, client):
                    self.msgs = list(msgs)
                    self.client = client

                async def recv(self):
                    if not self.msgs:
                        self.client.connected = False
                        self.client.keep_running = False
                        raise asyncio.CancelledError()
                    return self.msgs.pop(0)

            ws_got = []
            with patch("websocket_client.TokenManager"):
                real_ws = WSCls(
                    "Traiding",
                    lambda *a: None,
                    lambda *a: None,
                    on_real_tick=lambda d: ws_got.append(d),
                    token_manager=MagicMock(),
                )
            f1 = json.dumps({"trnm": "REAL", "data": [{"name": "주식체결", "item": "042000", "values": {"10": "+20000", "13": "55000", "15": "+1000", "20": "095010", "228": "160.0"}}]})
            f2 = json.dumps({"trnm": "REAL", "data": [{"name": "주식체결", "item": "042000", "values": {"10": "+20000", "13": "55500", "15": "+500", "20": "095010", "228": "162.0"}}]})
            real_ws.connected = True
            real_ws.keep_running = True
            real_ws.websocket = _FakeWS([f1, f1, f2], real_ws)

            async def _run_ws():
                try:
                    await asyncio.wait_for(real_ws.receive_messages(), timeout=2.0)
                except asyncio.CancelledError:
                    pass

            asyncio.run(_run_ws())
            self.assertEqual([g.get("accum_volume") for g in ws_got], [55000, 55500])

            # 5) run_cycle에서 Top 5 후보가 비-Top 5보다 먼저 evaluate_entry_candidate 평가되는지 검증
            eval_order = []

            def _record_eval(*args, **kwargs):
                eval_order.append(kwargs.get("code") or (args[0] if args else ""))
                return {"should_buy": False, "code": kwargs.get("code", ""), "reason": "TEST_STOP"}

            for cc in codes_10 + extra_codes:
                bot2._live_prices[cc] = 10500.0
            with patch.object(bot2, "evaluate_entry_candidate", side_effect=_record_eval):
                bot2.run_cycle(now_dt=t_scan, now_ts=t_scan.timestamp())
            self.assertGreaterEqual(len(eval_order), 5)
            self.assertEqual(set(eval_order[:5]), set(surge_codes))

            # 6) run_loop에서 백그라운드 strength_thread 시작 및 깔끔한 종료 검증
            bot_bg = self._new_bot(
                tmp,
                api=_DummyAPI(),
                enable_market_filter=False,
                enable_strength_worker=True,
                strength_worker_interval_sec=0.3,
            )
            bot_bg.on_condition_insert("005930", "Traiding", price_hint=70000.0, name_hint="삼성전자", now_dt=t_scan, now_ts=t_scan.timestamp())
            cycles = {"n": 0}

            def _stop_after_one(**kwargs):
                cycles["n"] += 1
                time.sleep(0.15)
                bot_bg.should_stop = True
                return {"status": "SCANNING"}

            with patch.object(bot_bg, "run_cycle", side_effect=_stop_after_one):
                with patch("execution.scalp_120t_bot.datetime") as mock_dt:
                    mock_dt.now.return_value = t_scan
                    bot_bg.run_loop(interval_sec=0.05, once=False)
            self.assertIsNotNone(bot_bg.strength_thread)
            self.assertFalse(bot_bg.strength_thread.is_alive())

    def test_28_vwap_unblocked_overheat_simplified_small_trail_and_10m_tp_cooldown(self):
        # 1) 기본 MarketIndexFilter(enable_vwap_block=False): VWAP 하단·안착 대기에서는 허용하고 3분 -0.9% 급락·3연속 음봉만 차단
        f = MarketIndexFilter(min_warmup_ticks=3)
        t0 = datetime(2026, 12, 9, 12, 28, 0)
        for idx, (px, vol) in enumerate([(56900.0, 1000), (56890.0, 500), (56700.0, 50), (56750.0, 50)]):
            ti = t0 + timedelta(seconds=idx * 10)
            f.on_tick("122630", px, vol, now_dt=ti, now_ts=ti.timestamp(), time_hhmmss=ti.strftime("%H%M%S"))
        ev_below_vwap = f.evaluate("KOSPI", now_dt=t0 + timedelta(seconds=35), now_ts=t0.timestamp() + 35.0)
        self.assertFalse(ev_below_vwap["vwap_confirmed"])
        self.assertFalse(ev_below_vwap["blocked"], ev_below_vwap)
        self.assertIn("VWAP차단해제", ev_below_vwap["vwap_status"])

        # 3분 -0.9% 급락 시에는 여전히 즉시 차단
        t_drop = t0 + timedelta(seconds=50)
        f.on_tick("122630", 56300.0, 100, now_dt=t_drop, now_ts=t_drop.timestamp(), time_hhmmss=t_drop.strftime("%H%M%S"))
        ev_drop = f.evaluate("KOSPI", now_dt=t_drop, now_ts=t_drop.timestamp())
        self.assertTrue(ev_drop["blocked"])
        self.assertIn("3분 -0.9% 급락", ev_drop["reason"])

        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            bot = self._new_bot(
                tmp, api=api, dry_run=True, enable_market_filter=True,
                max_vwap_disp_pct=5.0, small_trail_trigger_pct=0.5, small_trail_floor_pct=0.15,
                tp_exit_cooldown_sec=600.0, sl_exit_cooldown_sec=1800.0,
                use_gate_stop=True, hard_sl_pct=2.0, enable_gate_stop_eod_lock=True,
                strict_first_buy=False,
            )

            # 2) 오후장 BREAKING_WINDOW에서도 WMA60 +1.5% / 5분저점 +3.5% 감축 없이 VWAP(+5.0%) + 관문선(+1.5%)만 적용
            df_120t_wma_high = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0, prior_low_mult=0.985)
            fin_px = float(df_120t_wma_high["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 0.99, final_price=fin_px, freq="1D")
            df_daily["theme_gate"] = fin_px * 0.99
            df_2m = _make_gate_above_df(n=40, gate_base=fin_px * 0.992, final_price=fin_px, freq="2min")
            df_2m["theme_gate"] = fin_px * 0.992
            times_1m = pd.date_range("2026-12-09 09:00:00", periods=40, freq="1min")
            df_1m_surge = pd.DataFrame({
                "open": [fin_px * 0.99] * 40,
                "high": [fin_px * 1.002] * 40,
                "low": [round(fin_px / 1.045, 2)] * 40,  # 최근 5분 저점 대비 +4.5% (> 기존 오후장 3.5%)
                "close": [fin_px * 0.99] * 39 + [fin_px],
                "volume": [5000] * 40,
            }, index=times_1m)

            t_pm = datetime(2026, 12, 9, 13, 15, 0)
            self.assertTrue(bot.on_condition_insert("005930", "Traiding1", price_hint=fin_px, name_hint="삼성전자"))
            with bot._cond_lock:
                bot.condition_picks["005930"]["catalyst_tier"] = "BREAKING_CATALYST"
            _seed_strong_orderflow_and_accel(bot, "005930", price=fin_px, now_dt=t_pm, n_ticks=32)

            r_pm_ok = bot.evaluate_entry_candidate(
                "005930", "삼성전자", fin_px, df_120t_wma_high, df_2m, df_daily, df_1m_surge,
                now_dt=t_pm, now_ts=t_pm.timestamp(),
            )
            self.assertTrue(r_pm_ok["should_buy"], r_pm_ok)

            # 3) 1슬롯 유지 + 소익 트레일링(+0.5% 터치 후 +0.15% 반락 시 전량 청산) + 익절 후 쿨다운 10분(600s) 단축
            entered = bot._enter_position(r_pm_ok, now_dt=t_pm, now_ts=t_pm.timestamp())
            self.assertIsNotNone(entered)
            ep = float(entered["entry_price"])
            qty = int(entered["qty"])

            # +0.55% 상승 터치 -> bep_armed=True 활성화, 아직 보유
            px_touch = round(ep * 1.0055, 2)
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=px_touch, now_dt=t_pm + timedelta(seconds=20), now_ts=t_pm.timestamp() + 20.0
            ))
            self.assertTrue(bot.state["position"]["bep_armed"])
            self.assertGreaterEqual(bot.state["position"]["max_profit_pct"], 0.5)

            # +0.20% 반락까지는 보유 유지
            px_hold = round(ep * 1.0020, 2)
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=px_hold, now_dt=t_pm + timedelta(seconds=30), now_ts=t_pm.timestamp() + 30.0
            ))

            # +0.15% 이하(실제 정수 호가 10,505원 = +0.143%) 반락 -> TAKE_PROFIT_SMALL_TRAIL 전량 소익 청산
            px_trail_exit = float(int(ep * 1.0015))
            t_exit = t_pm + timedelta(seconds=45)
            r_trail = bot.evaluate_position_exit(
                current_price=px_trail_exit, now_dt=t_exit, now_ts=t_exit.timestamp()
            )
            self.assertIsNotNone(r_trail)
            self.assertEqual(r_trail["exit_type"], "TAKE_PROFIT_SMALL_TRAIL")
            self.assertIn("소익 트레일링 익절", r_trail["reason"])
            self.assertEqual(r_trail["qty"], qty)
            self.assertIsNone(bot.state["position"])

            # 익절 쿨다운이 30분(1800s)이 아닌 10분(600s)으로 기록되었는지 검증
            cd = bot.state["recent_exit_cooldowns"]["005930"]
            self.assertAlmostEqual(float(cd["until_ts"]) - t_exit.timestamp(), 600.0, delta=1.0)
            self.assertTrue(bot._is_code_in_exit_or_evict_cooldown("005930", ts=t_exit.timestamp() + 590.0))
            self.assertFalse(bot._is_code_in_exit_or_evict_cooldown("005930", ts=t_exit.timestamp() + 601.0))

            # 반면 관문선 손절은 여전히 EOD 잠금 유지
            bot.state["position"] = {
                "code": "042000", "name": "카페24", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t_exit.timestamp() + 700.0,
                "max_price": 10000.0, "max_profit_pct": 0.0,
                "gate_price": 9900.0, "entry_stop_price": 9880.2,
                "base_line": 10150.0, "whale_line": 10300.0, "half_sold": False,
                "partial_realized_won": 0.0,
            }
            r_sl = bot.evaluate_position_exit(
                current_price=9870.0,
                now_dt=t_exit + timedelta(seconds=720),
                now_ts=t_exit.timestamp() + 720.0,
            )
            self.assertEqual(r_sl["exit_type"], "STOP_LOSS_GATE")
            self.assertEqual(bot.state["recent_exit_cooldowns"]["042000"]["until_ts"], "EOD")

    def test_29_full_session_0800_to_2000_nxt_after_and_force_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            bot = self._new_bot(tmp, api=api, dry_run=True)
            ws = _DummyWSClient()
            bot.ws_client = ws

            # 1) 기본(09:02~20:00)은 08:00~08:50(프리마켓) · 09:00~09:01(장초 2분) · 동시호가 · 19:59+ 매수 제외
            for t_ok in (dtime(9, 2), dtime(10, 35), dtime(15, 29), dtime(15, 45), dtime(16, 30), dtime(19, 58)):
                allowed, tag = bot.is_entry_time_allowed(t_ok)
                self.assertTrue(allowed, (t_ok, tag))
            for t_blk in (dtime(7, 59), dtime(8, 0), dtime(8, 49), dtime(8, 55), dtime(9, 0), dtime(9, 1), dtime(15, 35), dtime(19, 59), dtime(20, 1)):
                allowed, tag = bot.is_entry_time_allowed(t_blk)
                self.assertFalse(allowed, (t_blk, tag))

            # 2) 시간대별 WS exchange_hint (NXT / KRX / AFTER) 자동 전환 검증
            self.assertTrue(bot.on_condition_insert("005930", "Traiding", price_hint=70000.0, name_hint="삼성전자"))
            for dt_s, expected_hint in (
                (datetime(2026, 12, 9, 8, 15, 0), "NXT"),
                (datetime(2026, 12, 9, 10, 40, 0), "KRX"),
                (datetime(2026, 12, 9, 15, 45, 0), "NXT"),
                (datetime(2026, 12, 9, 16, 30, 0), "AFTER"),
            ):
                bot._sync_ws_subscriptions(now_dt=dt_s)
                self.assertEqual(ws.top10_sync_calls[-1][1], expected_hint)
                self.assertEqual(ws.focus_ob_calls[-1][1], expected_hint)

            # 3) 15:30~15:40 전환 공백 직후(15:45:05)에 정규장 직전 활성 후보가 일괄 STAGNANT_120T 퇴출되지 않음 검증
            t_krx_end = datetime(2026, 12, 9, 15, 29, 0)
            t_after_resume = datetime(2026, 12, 9, 15, 45, 5)
            bot.condition_picks["005930"]["first_seen"] = (t_krx_end - timedelta(minutes=10)).timestamp()
            bot._bar_120t_ts["005930"] = deque([t_krx_end.timestamp()])
            evicted = bot._evict_stale_candidates(now_dt=t_after_resume, now_ts=t_after_resume.timestamp())
            self.assertNotIn("005930", evicted)

            # 4) run_loop이 15:25(과거 마감)에는 종료되지 않고 16:30에도 계속 돌다가 20:05(loop_end_time)에만 종료
            seen_times = []
            seq_dts = [
                datetime(2026, 12, 9, 15, 26, 0),
                datetime(2026, 12, 9, 16, 30, 0),
                datetime(2026, 12, 9, 20, 5, 0),
            ]

            def _fake_cycle(now_dt=None, now_ts=None):
                seen_times.append(now_dt)
                return {"status": "SCANNING"}

            bot.enable_strength_worker = False
            with patch.object(bot, "run_cycle", side_effect=_fake_cycle):
                with patch("execution.scalp_120t_bot.datetime") as mock_dt:
                    mock_dt.now.side_effect = lambda: seq_dts.pop(0) if seq_dts else datetime(2026, 12, 9, 20, 5, 0)
                    mock_dt.combine = datetime.combine
                    with patch("execution.scalp_120t_bot.time.sleep", return_value=None):
                        bot.run_loop(interval_sec=0.01, once=False)
            self.assertEqual(len(seen_times), 2)
            self.assertEqual(seen_times[0].hour, 15)
            self.assertEqual(seen_times[1].hour, 16)

    def test_30_momentum_quality_0d_depth_block_buy_and_post_1400_strict_gate(self):
        import asyncio
        import json as _json
        import sys as _sys
        if os.path.join(PROJECT_ROOT, "real trading") not in _sys.path:
            _sys.path.insert(0, os.path.join(PROJECT_ROOT, "real trading"))
        from websocket_client import KiwoomWebSocketClient

        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            bot = self._new_bot(
                tmp,
                api=api,
                dry_run=True,
                enable_market_filter=False,
                enable_flow_filter=True,
                enable_late_power_filter=True,
                min_accel_3s=12,
                min_rvp_60s=115.0,
                strict_first_buy=False,
            )

            # 1) WS 0D 호가잔량 깊이(ask1_vol/bid1_vol/total_ask_vol/total_bid_vol) 파싱 -> 매도벽 소진 추적
            ws = KiwoomWebSocketClient(
                target_condition_name="Traiding",
                on_insert=lambda *a, **k: None,
                on_delete=lambda *a, **k: None,
                on_orderbook=lambda d: bot.on_orderbook(
                    d,
                    now_dt=datetime(2026, 12, 9, 17, 30, 5),
                    now_ts=datetime(2026, 12, 9, 17, 30, 5).timestamp(),
                ),
            )
            frames = [
                _json.dumps({
                    "trnm": "REAL",
                    "data": [{
                        "name": "주식호가잔량",
                        "item": "0039P0_NX",
                        "values": {
                            "9001": "0039P0_NX", "41": "+10050", "51": "+10000",
                            "61": "10000", "71": "3000", "121": "40000", "125": "35000",
                        },
                    }],
                }),
                _json.dumps({
                    "trnm": "REAL",
                    "data": [{
                        "name": "주식호가잔량",
                        "item": "0039P0_NX",
                        "values": {
                            "9001": "0039P0_NX", "41": "+10050", "51": "+10000",
                            "61": "1000", "71": "9000", "121": "31000", "125": "65000",
                        },
                    }],
                }),
                _json.dumps({
                    "trnm": "REAL",
                    "data": [{
                        "name": "주식호가잔량",
                        "item": "0039P0_NX",
                        "values": {
                            "9001": "0039P0_NX", "41": "+10100", "51": "+10050",
                            "61": "2000", "71": "8000", "121": "29000", "125": "72000",
                        },
                    }],
                }),
            ]

            class _FakeWS:
                def __init__(self, msgs):
                    self._msgs = list(msgs)

                async def recv(self):
                    if self._msgs:
                        return self._msgs.pop(0)
                    ws.keep_running = False
                    ws.connected = False
                    return _json.dumps({"trnm": "NOOP"})

            ws.connected = True
            ws.keep_running = True
            ws.websocket = _FakeWS(frames)
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(ws.receive_messages())
            finally:
                loop.close()

            cached_ob = ws._last_orderbook[("0039P0", "NXT")]
            self.assertEqual(cached_ob["ask1_vol"], 2000)
            self.assertEqual(cached_ob["bid1_vol"], 8000)
            self.assertEqual(cached_ob["total_ask_vol"], 29000)
            self.assertEqual(cached_ob["total_bid_vol"], 72000)

            # 2) NXT 시간대(17:30) 틱 주입 시 exchange 미기재여도 NXT 세션과 축소 c0가 정확히 적용됨을 검증
            t_nxt = datetime(2026, 12, 9, 17, 30, 5)
            bot.on_condition_insert("0039P0", "Traiding", price_hint=10100.0, name_hint="매드업", now_dt=t_nxt, now_ts=t_nxt.timestamp())
            bot._v_ref_cache["0039P0"] = 5_000_000.0
            for i in range(6):
                t_i = t_nxt - timedelta(seconds=35 - i * 7)
                bot.on_real_tick({
                    "code": "0039P0",
                    "price": 10050.0 + i * 10.0,
                    "qty": 500,
                    "raw_15": "+500",
                    "accum_volume": 10000 + i * 500,
                    "time": t_i.strftime("%H%M%S"),
                }, now_dt=t_i, now_ts=t_i.timestamp())
            m_nxt = bot.strength_engine.evaluate_entry_strength(
                "0039P0", df_1m=None, v_ref_1m=5_000_000.0, is_nxt=True, now_ts=t_nxt.timestamp(), mutate_state=False
            )
            self.assertIn("NXT_", bot.strength_engine.get_state("0039P0").session_key)
            self.assertGreaterEqual(m_nxt["c0"], 1_000_000.0)
            self.assertLess(m_nxt["c0"], 2_000_000.0)
            self.assertGreater(m_nxt["ask_depletion"], 0.3)
            self.assertGreater(m_nxt["ob_pressure"], 0.2)

            # 3) 1주 분할 틱 스푸핑 차단 vs 큰손 블록매수 예외 통과
            t_krx = datetime(2026, 12, 9, 9, 45, 0)
            bot._v_ref_cache["111110"] = 5_000_000.0
            for i in range(36):
                t_i = t_krx - timedelta(seconds=35) if i == 0 else t_krx - timedelta(seconds=1, microseconds=i * 1000)
                bot.on_real_tick({
                    "code": "111110", "exchange": "KRX", "price": 10000.0, "qty": 1,
                    "raw_15": "+1", "accum_volume": 1000 + i, "time": t_i.strftime("%H%M%S"),
                }, now_dt=t_i, now_ts=t_i.timestamp() + i * 0.01)
            f3_spoof_ok, f3_spoof_info = bot.check_order_flow_and_accel("111110", df_1m=None, now_ts=t_krx.timestamp() + 1.0, is_nxt=False)
            self.assertFalse(f3_spoof_ok)
            self.assertTrue(f3_spoof_info["spoof_blocked"])

            bot._v_ref_cache["222220"] = 10_000_000.0
            for i, dt_off in enumerate((35, 25, 18, 10, 1)):
                t_i = t_krx - timedelta(seconds=dt_off)
                bot.on_real_tick({
                    "code": "222220", "exchange": "KRX", "price": 10000.0 + i * 20.0, "qty": 1500,
                    "raw_15": "+1500", "accum_volume": 20000 + i * 1500, "time": t_i.strftime("%H%M%S"),
                }, now_dt=t_i, now_ts=t_i.timestamp())
            f3_blk_ok, f3_blk_info = bot.check_order_flow_and_accel("222220", df_1m=None, now_ts=t_krx.timestamp(), is_nxt=False)
            self.assertTrue(f3_blk_ok, f3_blk_info)
            self.assertTrue(f3_blk_info["block_buy_used"])
            self.assertLess(f3_blk_info["accel_3s"], 12.0)

            # 4) Top 5 순위: 깔끔한 전고돌파 + 윗꼬리 없는 상단70%+ 주도주(005930)가 허수 횡보 틱폭발주(000660)를 제치고 1위 차지
            bot.on_condition_insert("005930", "Traiding", price_hint=10300.0, name_hint="깔끔주도주", now_dt=t_krx, now_ts=t_krx.timestamp())
            bot.on_condition_insert("000660", "Traiding", price_hint=10010.0, name_hint="횡보틱허수주", now_dt=t_krx, now_ts=t_krx.timestamp())
            times_1m = pd.date_range("2026-12-09 09:30:00", periods=16, freq="1min")
            api.m1_dfs["005930"] = pd.DataFrame({
                "open":   [10000.0]*12 + [10020.0, 10090.0, 10160.0, 10240.0],
                "high":   [10080.0]*12 + [10100.0, 10170.0, 10250.0, 10310.0],
                "low":    [9980.0]*12  + [10010.0, 10080.0, 10150.0, 10230.0],
                "close":  [10050.0]*12 + [10090.0, 10160.0, 10240.0, 10305.0],
                "volume": [1000]*12    + [2500, 2600, 2800, 3000],
            }, index=times_1m)
            api.m1_dfs["000660"] = pd.DataFrame({
                "open":   [10200.0]*12 + [10010.0, 10030.0, 10020.0, 10010.0],
                "high":   [10250.0]*12 + [10140.0, 10150.0, 10140.0, 10120.0],  # 긴 윗꼬리 + 전고(10250) 하회
                "low":    [9960.0]*12  + [9980.0, 9980.0, 9980.0, 9980.0],
                "close":  [10020.0]*12 + [10005.0, 10010.0, 10005.0, 10005.0],
                "volume": [2000]*12    + [2000, 2000, 2000, 2000],
            }, index=times_1m)
            for idx_t in range(15):
                t_i = t_krx - timedelta(seconds=35 if idx_t == 0 else 1)
                bot.on_real_tick({
                    "code": "005930", "exchange": "KRX", "price": 10305.0, "qty": 600,
                    "raw_15": "+600", "accum_volume": 50000 + idx_t * 600, "time": t_i.strftime("%H%M%S"),
                }, now_dt=t_i, now_ts=t_i.timestamp() + idx_t * 0.02)
            for idx_t in range(28):
                t_i = t_krx - timedelta(seconds=35 if idx_t == 0 else 1)
                bot.on_real_tick({
                    "code": "000660", "exchange": "KRX", "price": 10005.0, "qty": 320,
                    "raw_15": "+320", "accum_volume": 60000 + idx_t * 320, "time": t_i.strftime("%H%M%S"),
                }, now_dt=t_i, now_ts=t_i.timestamp() + idx_t * 0.02)

            top5 = bot.refresh_watch_pool_strength(now_dt=t_krx + timedelta(seconds=1), now_ts=t_krx.timestamp() + 1.0, allow_rest_seed=True)
            top5_map = {p["code"]: p for p in top5}
            self.assertEqual(top5[0]["code"], "005930", top5)
            self.assertGreater(top5_map["005930"]["quality_score"], 55.0)
            self.assertLess(top5_map["000660"]["quality_score"], 30.0)

            # 5) 14:00 이후 엄격 슈퍼파워 게이트: 보통 수급/윗꼬리 종목 차단 vs 압도적 수급+전고돌파+70%+상단만 허용
            df_2m = _make_gate_above_df(n=40, gate_base=10660.0, final_price=10305.0, freq="2min")
            df_daily = _make_gate_above_df(n=40, gate_base=10660.0, final_price=10305.0, freq="1D")
            df_120t = _make_120t_sma10_wma_valuewhen_df(entry_price=10305.0)

            t_1415 = datetime(2026, 12, 9, 14, 15, 0)
            bot.on_condition_insert("333330", "Traiding", price_hint=10305.0, name_hint="오후보통주", now_dt=t_1415, now_ts=t_1415.timestamp())
            bot._v_ref_cache["333330"] = 20_000_000.0
            df_1m_1415_ok = pd.DataFrame({
                "open":   [10000.0]*12 + [10020.0, 10090.0, 10160.0, 10240.0],
                "high":   [10080.0]*12 + [10100.0, 10170.0, 10250.0, 10310.0],
                "low":    [9980.0]*12  + [10010.0, 10080.0, 10150.0, 10230.0],
                "close":  [10050.0]*12 + [10090.0, 10160.0, 10240.0, 10305.0],
                "volume": [1000]*12    + [2000, 2200, 2500, 3000],
            }, index=pd.date_range("2026-12-09 14:00:00", periods=16, freq="1min"))

            # 5a) 14:15 보통 RVP (~143%) -> 필터3에서 180% 기준 미달로 거부
            for i in range(15):
                t_i = t_1415 - timedelta(seconds=35 if i == 0 else 1)
                is_b = i < 9
                bot.on_real_tick({
                    "code": "333330", "exchange": "KRX", "price": 10305.0, "qty": 300,
                    "raw_15": "+300" if is_b else "-300",
                    "accum_volume": 30000 + i * 300, "time": t_i.strftime("%H%M%S"),
                }, now_dt=t_i, now_ts=t_i.timestamp() + i * 0.02)
            r_1415_weak = bot.evaluate_entry_candidate(
                "333330", "오후보통주", 10305.0, df_120t, df_2m, df_daily, df_1m_1415_ok,
                now_dt=t_1415, now_ts=t_1415.timestamp() + 0.5,
            )
            self.assertFalse(r_1415_weak["should_buy"], r_1415_weak)
            self.assertIn("필터3 미달", r_1415_weak["reason"])

            # 5b) 14:15 RVP >= 200% & 1억 순매수지만, 윗꼬리(close_pos_5m < 0.70)·전고 미돌파 -> 필터4 오후장슈퍼파워 거부
            df_2m_wick = _make_gate_above_df(n=40, gate_base=10460.0, final_price=10120.0, freq="2min")
            df_daily_wick = _make_gate_above_df(n=40, gate_base=10460.0, final_price=10120.0, freq="1D")
            bot.on_condition_insert("444440", "Traiding", price_hint=10120.0, name_hint="오후윗꼬리주", now_dt=t_1415, now_ts=t_1415.timestamp())
            bot._v_ref_cache["444440"] = 20_000_000.0
            df_1m_1415_wick = pd.DataFrame({
                "open":   [10050.0]*12 + [10050.0, 10060.0, 10070.0, 10060.0],
                "high":   [10350.0]*12 + [10290.0, 10300.0, 10280.0, 10300.0],
                "low":    [9980.0]*12  + [10040.0, 10040.0, 10050.0, 10040.0],
                "close":  [10080.0]*12 + [10100.0, 10110.0, 10100.0, 10100.0],
                "volume": [1000]*12    + [2000, 2000, 2000, 2000],
            }, index=pd.date_range("2026-12-09 14:00:00", periods=16, freq="1min"))
            df_120t_wick = _make_120t_sma10_wma_valuewhen_df(entry_price=10120.0)
            for i in range(18):
                t_i = t_1415 - timedelta(seconds=35 if i == 0 else 1)
                bot.on_real_tick({
                    "code": "444440", "exchange": "KRX", "price": 10120.0, "qty": 600,
                    "raw_15": "+600", "accum_volume": 40000 + i * 600, "time": t_i.strftime("%H%M%S"),
                }, now_dt=t_i, now_ts=t_i.timestamp() + i * 0.02)
            r_1415_wick = bot.evaluate_entry_candidate(
                "444440", "오후윗꼬리주", 10120.0, df_120t_wick, df_2m_wick, df_daily_wick, df_1m_1415_wick,
                now_dt=t_1415, now_ts=t_1415.timestamp() + 0.5,
            )
            self.assertFalse(r_1415_wick["should_buy"], r_1415_wick)
            self.assertIn("필터4 오후장슈퍼파워", r_1415_wick["reason"])

            # 5c) 14:15 압도적 슈퍼파워(RVP>=180%, 거래배율>=2.0x, 5천만+ 순매수, 5분박스70%+, 전고돌파, 품질>=55) -> 진입 승인
            bot.on_condition_insert("555550", "Traiding", price_hint=10305.0, name_hint="오후슈퍼리더", now_dt=t_1415, now_ts=t_1415.timestamp())
            bot._v_ref_cache["555550"] = 20_000_000.0
            for i in range(20):
                t_i = t_1415 - timedelta(seconds=35 if i == 0 else 1)
                bot.on_real_tick({
                    "code": "555550", "exchange": "KRX", "price": 10305.0, "qty": 650,
                    "raw_15": "+650", "accum_volume": 70000 + i * 650, "time": t_i.strftime("%H%M%S"),
                }, now_dt=t_i, now_ts=t_i.timestamp() + i * 0.02)
            r_1415_super = bot.evaluate_entry_candidate(
                "555550", "오후슈퍼리더", 10305.0, df_120t, df_2m, df_daily, df_1m_1415_ok,
                now_dt=t_1415, now_ts=t_1415.timestamp() + 0.5,
            )
            self.assertTrue(r_1415_super["should_buy"], r_1415_super)
            self.assertGreaterEqual(r_1415_super["quality_score"], 55.0)
            self.assertGreaterEqual(r_1415_super["close_pos_5m"], 0.70)
            self.assertTrue(r_1415_super["is_high_breakout"])

            # 5d) 완화된 14:15 기준(RVP>=135%, 배율>=1.15x, 1.5천만+ 순매수, 박스55%+, 전고미돌파 허용)으로 중강도 오후장 반등주도 승인
            bot.on_condition_insert("666660", "Traiding", price_hint=10305.0, name_hint="오후중강주", now_dt=t_1415, now_ts=t_1415.timestamp())
            bot._v_ref_cache["666660"] = 20_000_000.0
            df_1m_1415_mid = pd.DataFrame({
                "open":   [10450.0] * 11 + [10060.0, 10100.0, 10150.0, 10200.0, 10250.0],
                "high":   [10550.0] * 11 + [10120.0, 10180.0, 10230.0, 10280.0, 10320.0],
                "low":    [10050.0] * 11 + [10050.0, 10090.0, 10140.0, 10190.0, 10240.0],
                "close":  [10200.0] * 11 + [10100.0, 10160.0, 10210.0, 10260.0, 10305.0],
                "volume": [1000] * 11    + [1200, 1800, 2200, 2600, 3200],
            }, index=pd.date_range("2026-12-09 14:00:00", periods=16, freq="1min"))
            for i in range(16):
                t_i = t_1415 - timedelta(seconds=35 if i == 0 else 1)
                is_b = i < 13
                bot.on_real_tick({
                    "code": "666660", "exchange": "KRX", "price": 10305.0, "qty": 320,
                    "raw_15": "+320" if is_b else "-320",
                    "accum_volume": 40000 + i * 320, "time": t_i.strftime("%H%M%S"),
                }, now_dt=t_i, now_ts=t_i.timestamp() + i * 0.02)
            r_1415_mid = bot.evaluate_entry_candidate(
                "666660", "오후중강주", 10305.0, df_120t, df_2m, df_daily, df_1m_1415_mid,
                now_dt=t_1415, now_ts=t_1415.timestamp() + 0.5,
            )
            self.assertTrue(r_1415_mid["should_buy"], r_1415_mid)
            self.assertFalse(r_1415_mid.get("is_high_breakout", True))

    def test_31_sma10_wma5_20_entry_20_80_bar_low_and_gijun_ladder_exit(self):
        # 1) 새 수식 단독 검증: A=MA(10,단순), B=ValueWhen(CrossUp(WMA5,WMA20), WMA5), CrossUp(A,B) && SMA40 <= C < SMA120
        ok_len, msg_len, _, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(pd.DataFrame({"close": [10000.0] * 100}))
        self.assertFalse(ok_len)
        self.assertIn("120틱 봉 부족", msg_len)

        df_valid = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0, prior_low_mult=0.992)
        ok_good, msg_good, key_good, sma10_good = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_valid, current_price=10500.0)
        self.assertTrue(ok_good, msg_good)
        self.assertTrue(key_good.startswith("SMA10_WMA_VW|"))
        self.assertEqual(sma10_good, 10400.0)  # 10500*0.9907 -> SMA10=10402.5 -> 호가 10원 스냅 = 10400

        # SMA120 +3.0% 이내 상회 구간은 허용, +5.0% 초과는 거부
        s120_s1 = float(df_valid["close"].rolling(120).mean().iloc[-1])
        px_s1_above120 = round(s120_s1 * 1.02, 0)
        ok_near120, msg_near120, _, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(
            df_valid, current_price=px_s1_above120
        )
        self.assertTrue(ok_near120, msg_near120)
        self.assertIn("<=S120한도", msg_near120)

        ok_over120, msg_over120, _, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_valid, current_price=12000.0)
        self.assertFalse(ok_over120)
        self.assertIn("SMA120 상회 제외", msg_over120)

        # C < SMA40이면 거부
        df_sub40 = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0)
        ok_sub40, msg_sub40, _, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_sub40, current_price=9600.0)
        self.assertFalse(ok_sub40)
        self.assertTrue(any(k in msg_sub40 for k in ("미충족", "미돌파", "SMA40 하회")), msg_sub40)

        # 2) 예수금 20% 1차 매수 + 직전 봉 최저가 80% 2차 매수(--dry-run 터치 체결 평단 합산) + 다단 기준선 추격 & SMA10-60 DC 청산
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            bot = self._new_bot(
                tmp, api=api, dry_run=True, enable_market_filter=False,
                enable_gijun_ladder_exit=True, require_profit_for_sma_dc=True,
            )
            t0 = datetime(2026, 12, 10, 9, 35, 0)
            sig = {
                "code": "042700",
                "name": "한미반도체",
                "price": 10500.0,
                "gate_line_at_entry": 10200.0,
                "entry_stop_price": 10180.0,
                "buy2_target_price": 10410.0,
                "gijun_levels": [10650.0, 10900.0, 11200.0],
                "fallback_lines": [
                    {"label": "급등관문고가선", "price": 10460.0},
                    {"label": "세력선", "price": 10760.0},
                ],
                "entry_gc_key": "SMA10_WMA_VW|TEST|1",
                "trigger": "SMA10×WMA5-20(B) 돌파",
                "reason": "TEST",
            }
            pos = bot._enter_position(sig, now_dt=t0, now_ts=t0.timestamp())
            self.assertIsNotNone(pos)
            self.assertEqual(pos["buy1_qty"], 190)       # 10,000,000 * 20% // 10,500 = 190주
            self.assertEqual(pos["pending_buy2"]["qty"], 760)   # 7,920,000 // 10,410 = 760주
            self.assertEqual(pos["pending_buy2"]["price"], 10410.0)
            self.assertFalse(pos["buy2_done"])

            # 직전 봉 최저가(10,410) 도달 -> 2차 80%(760주) 체결, 누적 950주 & 가중 평단가(10,428원)로 갱신
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10410.0, now_dt=t0 + timedelta(seconds=10), now_ts=t0.timestamp() + 10.0
            ))
            pos_after_b2 = bot.state["position"]
            self.assertTrue(pos_after_b2["buy2_done"])
            self.assertEqual(pos_after_b2["qty"], 950)
            self.assertAlmostEqual(pos_after_b2["entry_price"], (190 * 10500.0 + 760 * 10410.0) / 950.0, delta=0.1)

            # 1차 기준선(10,650) 돌파 -> 10,900 추격, 2차 기준선(10,900) 돌파 -> 11,200 추격 (지지하한 10,883.65)
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10680.0, now_dt=t0 + timedelta(seconds=20), now_ts=t0.timestamp() + 20.0
            ))
            self.assertEqual(bot.state["position"]["cleared_gijun_levels"], [10650.0])
            self.assertEqual(bot.state["position"]["target_gijun"], 10900.0)

            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10930.0, now_dt=t0 + timedelta(seconds=30), now_ts=t0.timestamp() + 30.0
            ))
            self.assertEqual(bot.state["position"]["cleared_gijun_levels"], [10650.0, 10900.0])
            self.assertEqual(bot.state["position"]["target_gijun"], 11200.0)

            # 기준선(11,200) 추격 중이라도 120틱 SMA 10-60 DC 발생 시 950주 전량 추세 익절!
            df_dc_exit = _make_120t_sma10_60_dc_df(base_price=10000.0)
            bot.state["position"]["sma10_60_armed"] = True
            r_dc_all = bot.evaluate_position_exit(
                current_price=11020.0, df_120t=df_dc_exit,
                now_dt=t0 + timedelta(seconds=45), now_ts=t0.timestamp() + 45.0,
            )
            self.assertIsNotNone(r_dc_all)
            self.assertEqual(r_dc_all["exit_type"], "TAKE_PROFIT_SMA10_60_DC")
            self.assertEqual(r_dc_all["qty"], 950)
            self.assertIsNone(bot.state["position"])

            # 3) --live 1차 시장가 + 2차 직전 봉 최저가 지정가("00") 발송 & 체결 반영 검증
            with tempfile.TemporaryDirectory() as tmp_l:
                api_l = _DummyAPI(orderable_cash=5_000_000.0)
                bot_l = self._new_bot(tmp_l, api=api_l, dry_run=False, enable_market_filter=False)
                pos_l = bot_l._enter_position(sig, now_dt=t0, now_ts=t0.timestamp())
                self.assertEqual(len(api_l.buy_calls), 2)
                self.assertEqual(api_l.buy_calls[0][3], "03")     # 1차(20%) 시장가
                self.assertEqual(api_l.buy_calls[1][2], 10410)    # 2차(80%) 직전 봉 최저가
                self.assertEqual(api_l.buy_calls[1][3], "00")     # 지정가
                b2_ord = pos_l["pending_buy2"]["order_no"]
                b2_q = pos_l["pending_buy2"]["qty"]
                api_l.filled_orders = [{"order_no": b2_ord, "code": "042700", "filled_qty": b2_q, "filled_price": 10410.0}]
                api_l.holdings = {"042700": {"qty": pos_l["buy1_qty"] + b2_q, "current_price": 10450.0}}
                self.assertIsNone(bot_l.evaluate_position_exit(
                    current_price=10450.0, now_dt=t0 + timedelta(seconds=15), now_ts=t0.timestamp() + 15.0,
                    holdings=api_l.holdings,
                ))
                self.assertTrue(bot_l.state["position"]["buy2_done"])
                self.assertEqual(bot_l.state["position"]["qty"], pos_l["buy1_qty"] + b2_q)

            # 4) 1차 기준선 돌파 실패 후 직전 급등관문고가선(10,460) 이탈 매도 검증
            bot.state["position"] = bot._enter_position({
                **sig, "buy2_target_price": 0.0,
            }, now_dt=t0 + timedelta(minutes=2), now_ts=t0.timestamp() + 120.0)
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10610.0, now_dt=t0 + timedelta(minutes=2, seconds=5), now_ts=t0.timestamp() + 125.0
            ))  # 기준선(10,650) 터치 후 미돌파
            r_gh_fail = bot.evaluate_position_exit(
                current_price=10430.0, now_dt=t0 + timedelta(minutes=2, seconds=10), now_ts=t0.timestamp() + 130.0
            )
            self.assertIsNotNone(r_gh_fail)
            self.assertEqual(r_gh_fail["exit_type"], "TAKE_PROFIT_GIJUN_FAIL_FALLBACK")
            self.assertIn("급등관문고가선(10,460) 이탈", r_gh_fail["reason"])

    def test_32_decision_logger_unified_metrics_and_http_suppression(self):
        import logging
        from execution.scalp_120t_bot import configure_scalp_logger, decision_logger

        # 1) configure_scalp_logger가 httpx/httpcore/urllib3 INFO 억제 및 decision_120t_{today}.log 핸들러 분리
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = os.path.join(tmp, "logs")
            root_logger = logging.getLogger()
            prev_root_handlers = list(root_logger.handlers)
            prev_dec_handlers = list(decision_logger.handlers)
            try:
                configure_scalp_logger(log_dir=log_dir)
                for noisy in ("httpx", "httpcore", "urllib3"):
                    self.assertGreaterEqual(logging.getLogger(noisy).level, logging.WARNING)
                self.assertFalse(decision_logger.propagate)

                today_str = datetime.now().strftime("%Y%m%d")
                dec_path = os.path.join(log_dir, f"decision_120t_{today_str}.log")
                scalp_path = os.path.join(log_dir, f"scalp_120t_{today_str}.log")

                # 2) 필터1 탈락 시에도 F1/F2/F3 수치가 모두 통합 로그로 기록되고 10초 스로틀/상태변화 즉시 기록 동작
                bot = self._new_bot(tmp, api=_DummyAPI(orderable_cash=5_000_000.0), enable_market_filter=False, strict_first_buy=False)
                t0 = datetime(2026, 12, 10, 10, 55, 0)
                price_low = 10000.0
                df_120t = _make_120t_sma10_wma_valuewhen_df(entry_price=price_low, prior_low_mult=0.992)
                df_2m_high = _make_gate_above_df(n=40, gate_base=11000.0, final_price=10800.0, freq="2min")
                df_daily_high = _make_gate_above_df(n=40, gate_base=11000.0, final_price=10800.0, freq="1D")
                df_1m = pd.DataFrame({
                    "open": [9950.0] * 10, "high": [10020.0] * 10, "low": [9920.0] * 10,
                    "close": [9980.0] * 10, "volume": [10000] * 10,
                }, index=pd.date_range("2026-12-10 09:30:00", periods=10, freq="1min"))

                bot.on_condition_insert("042700", "Traiding", price_hint=price_low, name_hint="한미반도체")
                _seed_strong_orderflow_and_accel(bot, "042700", price=price_low, now_dt=t0, n_ticks=32)

                r_f1_fail = bot.evaluate_entry_candidate(
                    "042700", "한미반도체", price_low, df_120t, df_2m_high, df_daily_high, df_1m,
                    now_dt=t0, now_ts=t0.timestamp(),
                )
                self.assertFalse(r_f1_fail["should_buy"])
                self.assertIn("필터1 미달", r_f1_fail["reason"])

                # 동일 상태 2초 후 재평가 -> 10초 스로틀로 중복 출력 억제
                bot.evaluate_entry_candidate(
                    "042700", "한미반도체", price_low, df_120t, df_2m_high, df_daily_high, df_1m,
                    now_dt=t0 + timedelta(seconds=2), now_ts=t0.timestamp() + 2.0,
                )

                # 관문선 정상 통과 조건으로 전이(t0+3s) -> 상태 변화이므로 스로틀 무시 즉시 BUY_SIGNAL + BUY_1 기록
                df_2m_ok = _make_gate_above_df(n=40, gate_base=price_low * 1.026, final_price=price_low, freq="2min")
                df_daily_ok = _make_gate_above_df(n=40, gate_base=price_low * 1.026, final_price=price_low, freq="1D")
                _seed_strong_orderflow_and_accel(bot, "042700", price=price_low, now_dt=t0 + timedelta(seconds=3), n_ticks=32)
                sig_ok = bot.evaluate_entry_candidate(
                    "042700", "한미반도체", price_low, df_120t, df_2m_ok, df_daily_ok, df_1m,
                    now_dt=t0 + timedelta(seconds=3), now_ts=t0.timestamp() + 3.0,
                )
                self.assertTrue(sig_ok["should_buy"], sig_ok)
                bot._enter_position(sig_ok, now_dt=t0 + timedelta(seconds=4), now_ts=t0.timestamp() + 4.0)

                for h in list(decision_logger.handlers):
                    h.flush()
                with open(dec_path, "r", encoding="utf-8") as fp:
                    dec_lines = [ln.strip() for ln in fp.read().splitlines() if ln.strip()]
                with open(scalp_path, "r", encoding="utf-8") as fp:
                    scalp_txt = fp.read()

                # REJECT(F1) 1줄 + BUY_SIGNAL 1줄 + BUY_1 1줄 = 3줄 (2초 후 동일 REJECT 스로틀 확인)
                self.assertEqual(len(dec_lines), 3, dec_lines)
                self.assertIn("[REJECT] 한미반도체(042700) | 현재가:10,000 | F1_관문괴리:-", dec_lines[0])
                self.assertIn("(False) | F2_지표:SMA10×WMA5-20(B) 돌파", dec_lines[0])
                self.assertIn("(True) | F3_RVP:", dec_lines[0])
                self.assertIn("A3s:", dec_lines[0])
                self.assertIn("순매수:", dec_lines[0])
                self.assertIn("[BUY_SIGNAL] 한미반도체(042700)", dec_lines[1])
                self.assertIn("[BUY_1 [DRY-RUN]] 한미반도체(042700)", dec_lines[2])
                # propagate=False 분리로 scalp_120t 로그에 decision 전용 줄이 중복 기록되지 않음
                self.assertNotIn("F1_관문괴리:", scalp_txt)
            finally:
                for h in list(decision_logger.handlers):
                    if h not in prev_dec_handlers:
                        h.close()
                        decision_logger.removeHandler(h)
                for h in list(root_logger.handlers):
                    if h not in prev_root_handlers:
                        h.close()
                        root_logger.removeHandler(h)

    def test_33_sma10_sma20_gc_entry_and_sma10_80pct_buy2_execution(self):
        # 1) 수식2(CrossUp(SMA10, SMA20) && C < SMA120) 단독 충족(수식1 미충족·C < SMA40 상태) 검증
        df_s2 = _make_120t_sma10_20_gc_df(entry_price=10500.0)
        ok_s2, msg_s2, key_s2, sma10_px = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_s2, current_price=10500.0)
        self.assertTrue(ok_s2, msg_s2)
        self.assertIn("SMA10×SMA20(B) 돌파", msg_s2)
        self.assertTrue(key_s2.startswith("SMA10_20_GC|"))
        self.assertEqual(sma10_px, 10410.0)

        # SMA120 +3.0% 이내 상회는 수식2에서도 허용, +5.0% 초과만 차단됨
        s120_s2 = float(df_s2["close"].rolling(120).mean().iloc[-1])
        ok_s2_above, msg_s2_above, _, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(
            df_s2, current_price=round(s120_s2 * 1.025, 0)
        )
        self.assertTrue(ok_s2_above, msg_s2_above)
        ok_hi, msg_hi, _, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_s2, current_price=12000.0)
        self.assertFalse(ok_hi)
        self.assertIn("SMA120 상회 제외", msg_hi)

        # 2) run_cycle 전체 통합: 수식2 진입 -> 1차 20% @ 10,500 + 2차 80% @ SMA10(10,410) 대기 및 체결
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            bot = self._new_bot(tmp, api=api, dry_run=True, enable_market_filter=False, strict_first_buy=False)
            fin_px = 10500.0
            api.prices["042700"] = fin_px
            api.daily_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 1.026, final_price=fin_px, freq="1D")
            api.m2_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 1.026, final_price=fin_px, freq="2min")
            api.m1_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 0.99, final_price=fin_px, freq="1min")
            api.t120_dfs["042700"] = df_s2

            bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체")
            t0 = datetime(2026, 12, 10, 9, 40, 0)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t0, n_ticks=32)

            cyc = bot.run_cycle(now_dt=t0, now_ts=t0.timestamp())
            self.assertEqual(cyc["status"], "ENTERED")
            pos = cyc["position"]
            self.assertTrue(pos["entry_gc_key"].startswith("SMA10_20_GC|"))
            self.assertEqual(pos["buy1_qty"], 190)                 # 2,000,000 // 10,500
            self.assertEqual(pos["pending_buy2"]["price"], 10410.0)
            self.assertEqual(pos["pending_buy2"]["qty"], 760)      # 7,920,000 // 10,410

            # SMA10(10,410) 도달 시 2차 80% 체결 및 평단 합산
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10410.0, now_dt=t0 + timedelta(seconds=10), now_ts=t0.timestamp() + 10.0
            ))
            pos_b2 = bot.state["position"]
            self.assertTrue(pos_b2["buy2_done"])
            self.assertEqual(pos_b2["qty"], 950)
            self.assertAlmostEqual(pos_b2["entry_price"], (190 * 10500.0 + 760 * 10410.0) / 950.0, delta=0.1)

            # 3) _enter_position에 buy2_target_price 미전달 시에도 직전봉 저가가 아닌 cached_120t SMA10 가격 사용 검증
            with tempfile.TemporaryDirectory() as tmp2:
                bot2 = self._new_bot(tmp2, api=_DummyAPI(orderable_cash=10_000_000.0), dry_run=True, enable_market_filter=False)
                bot2._t120_cache["042700"] = (t0.timestamp(), df_s2)
                pos_fb = bot2._enter_position(
                    {"code": "042700", "name": "한미반도체", "price": 10500.0, "gate_line_at_entry": 10300.0},
                    now_dt=t0, now_ts=t0.timestamp(),
                )
                self.assertEqual(pos_fb["buy2_target_price"], 10410.0)
                self.assertEqual(pos_fb["pending_buy2"]["price"], 10410.0)

    def test_34_sma40_60_dc_downtrend_sma60_turn_up_entry(self):
        # 1) 수식3(SMA40-60 DC 이후 두 선 연속 하락 추세 중 SMA60 상승 전환) 단독 충족 검증
        df_s3 = _make_120t_sma40_60_dc_turn_df(entry_price=10050.0, low_early_for_sma120=False)
        ok_s3, msg_s3, key_s3, sma10_s3 = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_s3, current_price=10050.0)
        self.assertTrue(ok_s3, msg_s3)
        self.assertIn("SMA40-60 DC 후 60선 상승전환", msg_s3)
        self.assertTrue(key_s3.startswith("SMA60_TURN_DC|"))
        self.assertEqual(sma10_s3, 9990.0)

        # C >= SMA120 구간이라도 수식3(40-60 DC 하락 중 60선 상승 전환)은 유효 허용
        df_s3_above120 = _make_120t_sma40_60_dc_turn_df(entry_price=10050.0, low_early_for_sma120=True)
        ok_above120, msg_above120, key_above120, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(
            df_s3_above120, current_price=10050.0
        )
        self.assertTrue(ok_above120, msg_above120)
        self.assertTrue(key_above120.startswith("SMA60_TURN_DC|"))

        # SMA60 아직 미전환(9,640 < C[-61]=9,700 계속 하락) 시 차단
        ok_no_turn, msg_no_turn, _, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_s3, current_price=9640.0)
        self.assertFalse(ok_no_turn)
        self.assertIn("미충족", msg_no_turn)

        # SMA40 >= SMA60 정배열 상태에서는 수식3 미발동
        df_bull_40_60 = pd.DataFrame({"close": [10000.0] * 65 + [9800.0] * 40 + [10200.0 - 5.0 * i for i in range(18)] + [10250.0]})
        ok_no_dc, _, _, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_bull_40_60)
        self.assertFalse(ok_no_dc)

        # 2) run_cycle 통합: 수식3 진입 -> 1차 20% @ 10,050 + 2차 80% @ SMA10(9,990) 대기·체결
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            bot = self._new_bot(tmp, api=api, dry_run=True, enable_market_filter=False, strict_first_buy=False)
            fin_px = 10050.0
            api.prices["042700"] = fin_px
            api.daily_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 1.026, final_price=fin_px, freq="1D")
            api.m2_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 1.026, final_price=fin_px, freq="2min")
            api.m1_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 0.99, final_price=fin_px, freq="1min")
            api.t120_dfs["042700"] = df_s3

            bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체")
            t0 = datetime(2026, 12, 10, 9, 40, 0)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t0, n_ticks=32)

            cyc = bot.run_cycle(now_dt=t0, now_ts=t0.timestamp())
            self.assertEqual(cyc["status"], "ENTERED")
            pos = cyc["position"]
            self.assertTrue(pos["entry_gc_key"].startswith("SMA60_TURN_DC|"))
            self.assertEqual(pos["buy1_qty"], int(2_000_000.0 // fin_px))
            self.assertEqual(pos["pending_buy2"]["price"], 9990.0)
            self.assertEqual(pos["pending_buy2"]["qty"], int(7_920_000.0 // 9990.0))

            self.assertIsNone(bot.evaluate_position_exit(
                current_price=9990.0, now_dt=t0 + timedelta(seconds=10), now_ts=t0.timestamp() + 10.0
            ))
            self.assertTrue(bot.state["position"]["buy2_done"])
            self.assertEqual(bot.state["position"]["qty"], pos["buy1_qty"] + int(7_920_000.0 // 9990.0))

    def test_35_no_nxt_premarket_buy_and_2m_opening_range_low_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            bot = self._new_bot(
                tmp, api=api, dry_run=True, enable_market_filter=False,
                opening_range_max_pos=0.50, strict_first_buy=False,
            )
            ws = _DummyWSClient()
            bot.ws_client = ws

            # 1) 08:15 NXT 프리마켓: 매수 없이 데이터/체결강도 수합 & NXT WS 구독 동기화만 수행
            t_pre = datetime(2026, 12, 11, 8, 15, 0)
            bot.on_condition_insert("042700", "Traiding", price_hint=10100.0, name_hint="한미반도체", now_dt=t_pre, now_ts=t_pre.timestamp())
            bot.on_real_tick({
                "code": "042700", "exchange": "NXT", "price": 10100.0, "qty": 100,
                "raw_15": "+100", "accum_volume": 100, "time": "081500",
            }, now_dt=t_pre, now_ts=t_pre.timestamp())
            cyc_pre = bot.run_cycle(now_dt=t_pre, now_ts=t_pre.timestamp())
            self.assertEqual(cyc_pre["status"], "OUTSIDE_ENTRY_WINDOW")
            self.assertIsNone(bot.state.get("position"))
            self.assertEqual(ws.top10_sync_calls[-1][1], "NXT")

            # 2) 09:00:10 ~ 09:01:40 (장초 2분간): REST 없이 KRX WS 전환 + 고점(10,500)/저점(10,000) 수합
            t_o1 = datetime(2026, 12, 11, 9, 0, 15)
            bot.on_real_tick({
                "code": "042700", "exchange": "KRX", "price": 10000.0, "qty": 200,
                "raw_15": "+200", "accum_volume": 200, "time": "090015",
            }, now_dt=t_o1, now_ts=t_o1.timestamp())
            t_o2 = datetime(2026, 12, 11, 9, 1, 20)
            bot.on_real_tick({
                "code": "042700", "exchange": "KRX", "price": 10500.0, "qty": 300,
                "raw_15": "+300", "accum_volume": 500, "time": "090120",
            }, now_dt=t_o2, now_ts=t_o2.timestamp())
            cyc_open = bot.run_cycle(now_dt=t_o2, now_ts=t_o2.timestamp())
            self.assertEqual(cyc_open["status"], "REST_QUIET_WINDOW")
            self.assertIsNone(bot.state.get("position"))
            self.assertEqual(ws.top10_sync_calls[-1][1], "KRX")
            orng = bot._get_opening_range("042700", now_dt=t_o2)
            self.assertIsNotNone(orng)
            self.assertEqual(orng["open_low"], 10000.0)
            self.assertEqual(orng["open_high"], 10500.0)

            # 3) 09:05: 장초 2분 고저범위 상단(10,450 -> 위치 90% > 50%)에서는 추격 보류([장초 저점대기])
            t_hi = datetime(2026, 12, 11, 9, 5, 0)
            df_hi = _make_120t_sma10_wma_valuewhen_df(entry_price=10450.0)
            df_daily_hi = _make_gate_above_df(n=40, gate_base=10300.0, final_price=10450.0, freq="1D")
            df_2m_hi = _make_gate_above_df(n=40, gate_base=10300.0, final_price=10450.0, freq="2min")
            df_1m_hi = pd.DataFrame({"close": [10100.0] * 10, "volume": [5000] * 10}, index=pd.date_range("2026-12-11 08:52:00", periods=10, freq="1min"))
            _seed_strong_orderflow_and_accel(bot, "042700", price=10450.0, now_dt=t_hi, n_ticks=32)
            r_hi = bot.evaluate_entry_candidate(
                "042700", "한미반도체", 10450.0, df_hi, df_2m_hi, df_daily_hi, df_1m_hi,
                now_dt=t_hi, now_ts=t_hi.timestamp(),
            )
            self.assertFalse(r_hi["should_buy"], r_hi)
            self.assertIn("장초 저점대기", r_hi["reason"])
            self.assertGreater(r_hi["open_pos"], 0.50)

            # 4) 09:08: 저점 눌림(10,120 -> 위치 24% <= 50%) + 기본 로직(관문선+F2+F3) 충족 시 매수 승인
            t_lo = datetime(2026, 12, 11, 9, 8, 0)
            df_lo = _make_120t_sma10_wma_valuewhen_df(entry_price=10120.0)
            df_daily_lo = _make_gate_above_df(n=40, gate_base=10000.0, final_price=10120.0, freq="1D")
            df_2m_lo = _make_gate_above_df(n=40, gate_base=10000.0, final_price=10120.0, freq="2min")
            _seed_strong_orderflow_and_accel(bot, "042700", price=10120.0, now_dt=t_lo, n_ticks=32)
            r_lo = bot.evaluate_entry_candidate(
                "042700", "한미반도체", 10120.0, df_lo, df_2m_lo, df_daily_lo, df_1m_hi,
                now_dt=t_lo, now_ts=t_lo.timestamp(),
            )
            self.assertTrue(r_lo["should_buy"], r_lo)
            self.assertLessEqual(r_lo["open_pos"], 0.50)
            self.assertEqual(r_lo["open_low"], 10000.0)
            self.assertEqual(r_lo["open_high"], 10500.0)

    def test_36_pure_baseline_2_5pct_stop_10_60_dc_and_no_regulations(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            bot = self._new_bot(tmp, api=api, dry_run=True, strict_first_buy=False)

            # 1) 순수 기본 모드 기본값 검증 (모든 추가 규제 기본 해제 + -2.5% 손절 + 10-60 DC 전용)
            self.assertFalse(bot.enable_market_filter)
            self.assertEqual(bot.max_vwap_disp_pct, 0.0)
            self.assertEqual(bot.max_gate_chase_pct, 0.0)
            self.assertFalse(bot.enable_eviction)
            self.assertFalse(bot.enable_flow_filter)
            self.assertFalse(bot.enable_late_power_filter)
            self.assertEqual(bot.opening_range_max_pos, 0.0)
            self.assertFalse(bot.enable_rr_filter)
            self.assertFalse(bot.enable_gijun_ladder_exit)
            self.assertFalse(bot.require_profit_for_sma_dc)
            self.assertEqual(bot.small_trail_trigger_pct, 0.0)
            self.assertEqual(bot.tp_exit_cooldown_sec, 0.0)
            self.assertEqual(bot.sl_exit_cooldown_sec, 0.0)
            self.assertEqual(bot.max_tick_pct, 0.0)
            self.assertEqual(bot.min_price, 0.0)
            self.assertEqual(bot.hard_sl_pct, 2.5)
            self.assertFalse(bot.use_gate_stop)

            # 2) 극단적 규제 조건(VWAP +20%, 관문선 +15%, 장초상단 95%, 오후 14:30 약수급, DART VETO 플래그, 지수 급락)에서도 F1+F2 기본 로직만 통과하면 즉시 진입
            t_pm = datetime(2026, 12, 11, 14, 30, 0)
            bot.on_condition_insert("042700", "Traiding", price_hint=10500.0, name_hint="한미반도체", now_dt=t_pm, now_ts=t_pm.timestamp())
            with bot._cond_lock:
                bot.condition_picks["042700"]["is_emergency_block"] = True
                bot.condition_picks["042700"]["catalyst_tier"] = "BLOCKED"
            bot._opening_ranges["042700"] = {"date": "20261211", "open_low": 9000.0, "open_high": 10600.0, "open_first": 9200.0, "ticks": 5}
            bot._opening_ranges_date = "20261211"
            bot.market_index_filter.on_tick("233740", 10000.0, 1000, now_dt=t_pm - timedelta(seconds=60), now_ts=t_pm.timestamp() - 60)
            bot.market_index_filter.on_tick("233740", 9500.0, 1000, now_dt=t_pm, now_ts=t_pm.timestamp())

            df_120t = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0, prior_low_mult=0.992)
            fin_px = float(df_120t["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=round(fin_px / 1.15, 1), final_price=fin_px, freq="1D")
            df_2m = _make_gate_above_df(n=40, gate_base=round(fin_px / 1.15, 1), final_price=fin_px, freq="2min")
            df_2m["theme_gate"] = round(fin_px / 1.15, 1)
            df_2m["theme_gijun"] = fin_px + 20.0  # +0.19% 근접 기준선 (구 RR +0.4% 규제였으면 차단될 조건)
            df_2m["theme_seryek"] = fin_px + 10.0
            df_1m_vw = pd.DataFrame({
                "open": [round(fin_px / 1.20, 1)] * 10,
                "high": [round(fin_px / 1.20, 1)] * 9 + [fin_px],
                "low": [round(fin_px / 1.20, 1)] * 10,
                "close": [round(fin_px / 1.20, 1)] * 9 + [fin_px],
                "volume": [10000] * 9 + [10],
            }, index=pd.date_range("2026-12-11 09:00:00", periods=10, freq="1min"))

            r_entry = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m_vw,
                now_dt=t_pm, now_ts=t_pm.timestamp(),
            )
            self.assertTrue(r_entry["should_buy"], r_entry)
            self.assertEqual(r_entry["entry_stop_price"], round(fin_px * 0.975, 2))
            self.assertEqual(r_entry["gijun_levels"], [])

            bot._t120_cache["042700"] = (t_pm.timestamp(), df_120t)
            pos = bot._enter_position(r_entry, now_dt=t_pm, now_ts=t_pm.timestamp())
            self.assertIsNotNone(pos)
            self.assertEqual(pos["entry_stop_price"], round(fin_px * 0.975, 2))

            # 3) 보유 중 기준선/세력선/소익 트레일링(+0.6% -> +0.05%)에도 전혀 매도하지 않고, -2.0%(10,290)에서도 버티다 -2.5%(10,237.5) 이탈 시에만 손절
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=round(fin_px * 1.006, 0),
                now_dt=t_pm + timedelta(seconds=10), now_ts=t_pm.timestamp() + 10.0,
            ))
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=round(fin_px * 1.0005, 0),
                now_dt=t_pm + timedelta(seconds=20), now_ts=t_pm.timestamp() + 20.0,
            ))
            # buy2 미체결 취소 시 buy2_done=False 정확 유지 + 2차 매수 전 -2.5% 손절(1차만 체결 시)
            # 테스트 위해 pending_buy2 취소 전 2차 가격(10,400) 터치 안 하게 10,410 유지 후 별도 포지션으로 -2.5% 검증
            r_dc_low_profit = bot.evaluate_position_exit(
                current_price=round(fin_px * 1.002, 0),
                df_120t=_make_120t_sma10_60_dc_df(base_price=fin_px),
                now_dt=t_pm + timedelta(seconds=30), now_ts=t_pm.timestamp() + 30.0,
            )
            self.assertIsNotNone(r_dc_low_profit)
            self.assertEqual(r_dc_low_profit["exit_type"], "TAKE_PROFIT_SMA10_60_DC")
            self.assertIn("단순 10-60 데드크로스 매도", r_dc_low_profit["reason"])
            self.assertFalse(pos["buy2_done"])

            # 4) 마이너스 구간(-0.3%, > -2.5%)에서도 단순 10-60 DC 발생 시 즉시 매도 + 재진입 쿨다운 없음
            pos2 = bot._enter_position({
                **r_entry,
                "price": 10000.0,
                "buy2_target_price": 0.0,
                "entry_stop_price": 0.0,
                "entry_gc_key": "SMA10_WMA_VW|TEST2|1",
            }, now_dt=t_pm + timedelta(minutes=1), now_ts=t_pm.timestamp() + 60.0)
            self.assertEqual(pos2["entry_stop_price"], 9750.0)
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=9800.0,  # -2.0% 구간에서는 -2.5%(9,750) 전이므로 홀딩
                now_dt=t_pm + timedelta(minutes=1, seconds=10), now_ts=t_pm.timestamp() + 70.0,
            ))
            r_sl = bot.evaluate_position_exit(
                current_price=9740.0,  # -2.6% < 9,750 -> -2.5% 고정 손절
                now_dt=t_pm + timedelta(minutes=1, seconds=20), now_ts=t_pm.timestamp() + 80.0,
            )
            self.assertIsNotNone(r_sl)
            self.assertEqual(r_sl["exit_type"], "STOP_LOSS_FIXED")
            self.assertIn("매수가 대비 -2.5% 손절", r_sl["reason"])
            self.assertFalse(bot._is_code_in_exit_or_evict_cooldown("042700", ts=t_pm.timestamp() + 81.0))

    def test_37_top1_condition_leader_only_and_strict_first_buy_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            bot = self._new_bot(tmp, api=api, dry_run=True)

            # 1) 기본값 검증: 조건검색 Top-1 대장주 집중(True) + 첫 번째 매수 무패 가드(True)
            self.assertTrue(bot.top1_leader_only)
            self.assertTrue(bot.strict_first_buy)
            self.assertEqual(bot.leader_switch_margin, 1.25)

            t0 = datetime(2026, 12, 11, 9, 12, 0)
            ts0 = t0.timestamp()

            # 120틱 중기 정배열(SMA60 > SMA120) + SMA10-20 GC + C <= SMA120*1.05 충족 시리즈
            closes_uptrend = [10000.0] * 60 + [10680.0] * 44 + [10400.0] * 6 + [10490.0] * 10 + [10800.0]
            t120_start = t0 - timedelta(seconds=10 * len(closes_uptrend))
            df_120t_leader = pd.DataFrame([
                {
                    "time": (t120_start + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"),
                    "open": round(c * 0.999, 2),
                    "high": round(c * 1.002, 2),
                    "low": round(c * 0.998, 2),
                    "close": float(c),
                    "volume": 5000,
                }
                for i, c in enumerate(closes_uptrend)
            ])
            # 일봉: 전일(20261210) 종가 9,500 -> 현재 10,800 (+13.68% 대장주)
            daily_dates = pd.date_range("2026-10-15", periods=40, freq="B")
            daily_dates = daily_dates[daily_dates < pd.Timestamp("2026-12-11")][-39:]
            df_daily_strong = pd.DataFrame({
                "date": [d.strftime("%Y%m%d") for d in daily_dates] + ["20261211"],
                "open": [9400.0] * len(daily_dates) + [9800.0],
                "high": [9600.0] * len(daily_dates) + [10900.0],
                "low": [9300.0] * len(daily_dates) + [9750.0],
                "close": [9500.0] * len(daily_dates) + [10800.0],
                "volume": [100000] * len(daily_dates) + [800000],
                "theme_gate": [9600.0] * (len(daily_dates) + 1),
            })
            df_2m_strong = _make_gate_above_df(n=40, gate_base=9800.0, final_price=10800.0, freq="2min")
            df_2m_strong["theme_gate"] = 9900.0
            df_1m_strong = pd.DataFrame({
                "open": [10300.0] * 10,
                "high": [10820.0] * 10,
                "low": [10250.0] * 10,
                "close": [10350.0] * 9 + [10790.0],
                "volume": [50000] * 9 + [120000],
            }, index=pd.date_range("2026-12-11 09:02:00", periods=10, freq="1min"))

            # 비조건 priority_picks 전용 강세 종목("999000")이 있어도 condition_picks 외 종목은 무시
            bot.seed_priority_picks([{
                "code": "999000", "name": "비조건테마주", "price": 10800.0,
                "catalyst_tier": "BREAKING_CATALYST", "leader_score": 500.0, "daily_5line_score": 30.0,
            }], now_ts=ts0)
            api.t120_dfs["999000"] = df_120t_leader
            api.daily_dfs["999000"] = df_daily_strong
            api.m2_dfs["999000"] = df_2m_strong
            api.m1_dfs["999000"] = df_1m_strong
            api.prices["999000"] = 10800.0
            _seed_strong_orderflow_and_accel(bot, "999000", price=10800.0, now_dt=t0, n_ticks=40)

            # 조건검색 2종목: 대장주("111000", +13.68% 강세) vs 약한 2등주("222000", +0.5% 보합)
            bot.on_condition_insert("222000", "Traiding", price_hint=10500.0, name_hint="약한후보주", now_dt=t0, now_ts=ts0 - 2.0)
            bot.on_condition_insert("111000", "Traiding", price_hint=10800.0, name_hint="실전대장주", now_dt=t0, now_ts=ts0 - 1.0)
            api.t120_dfs["222000"] = _make_120t_sma10_wma_valuewhen_df(entry_price=10500.0)
            df_daily_weak = df_daily_strong.copy()
            df_daily_weak["close"] = [10450.0] * len(daily_dates) + [10500.0]
            api.daily_dfs["222000"] = df_daily_weak
            api.m2_dfs["222000"] = _make_gate_above_df(n=40, gate_base=9800.0, final_price=10500.0, freq="2min")
            api.m2_dfs["222000"]["theme_gate"] = 9900.0
            api.m1_dfs["222000"] = pd.DataFrame({
                "open": [10600.0] * 10, "high": [10650.0] * 10, "low": [10480.0] * 10,
                "close": [10600.0] * 9 + [10490.0], "volume": [10000] * 10,
            }, index=pd.date_range("2026-12-11 09:02:00", periods=10, freq="1min"))
            api.prices["222000"] = 10500.0

            api.t120_dfs["111000"] = df_120t_leader
            api.daily_dfs["111000"] = df_daily_strong
            api.m2_dfs["111000"] = df_2m_strong
            # Step (2)에서는 아직 1분 거래량 확장/0B 수급이 약한 상태로 설정해 첫매수 무패가드 대기 검증
            df_1m_quiet = df_1m_strong.copy()
            df_1m_quiet.iloc[-1, df_1m_quiet.columns.get_loc("volume")] = 30000
            api.m1_dfs["111000"] = df_1m_quiet
            api.prices["111000"] = 10800.0

            # 2) #1 대장주("111000")가 첫매수 수급·거래량 미충족 시 -> 2순위("222000") 또는 비조건("999000")으로 폴백하지 않고 차단
            evaluated_codes: list = []
            orig_eval = bot.evaluate_entry_candidate

            def _spy_eval(*args, **kwargs):
                evaluated_codes.append(kwargs.get("code") or args[0])
                return orig_eval(*args, **kwargs)

            with patch.object(bot, "evaluate_entry_candidate", side_effect=_spy_eval):
                cyc_wait = bot.run_cycle(now_dt=t0, now_ts=ts0)
            self.assertEqual(cyc_wait["status"], "SCANNING")
            self.assertEqual(evaluated_codes, ["111000"])  # 1등만 평가, 2등·비조건주 폴백 차단!
            api.m1_dfs["111000"] = df_1m_strong
            bot._m1_cache.pop("111000", None)

            # 3) 첫매수 무패 가드 개별 차단 검증:
            #   (a) 약한 0B 매도 수급 (rvp_valid=True, RVP60 < 115%, 3분 순매수 음전) -> 차단
            bot.first_buy_min_rvp_60s = 115.0
            t_low_rvp = t0 + timedelta(seconds=10)
            for s_i in range(8):
                tk_ts = (t_low_rvp.timestamp() - 40.0) if s_i == 0 else (t_low_rvp.timestamp() - 5.0 + s_i * 0.4)
                tk_dt = datetime.fromtimestamp(tk_ts)
                bot.on_real_tick({
                    "code": "111000", "exchange": "KRX", "price": 10800.0, "qty": 500,
                    "raw_15": "-500", "accum_volume": 10000 + (s_i + 1) * 500,
                    "time": tk_dt.strftime("%H%M%S"), "gangdo": 80.0,
                }, now_dt=tk_dt, now_ts=tk_ts)
            r_bad_flow = bot.evaluate_entry_candidate(
                "111000", "실전대장주", 10800.0, df_120t_leader, df_2m_strong, df_daily_strong, df_1m_strong,
                now_dt=t_low_rvp, now_ts=t_low_rvp.timestamp(),
            )
            self.assertFalse(r_bad_flow["should_buy"], r_bad_flow)
            self.assertTrue(r_bad_flow.get("first_buy_blocked"))

            #   (b) 중기 역배열(SMA60 <= SMA120) 및 상승탄력 부족(+0.5%) -> 차단
            _seed_strong_orderflow_and_accel(bot, "222000", price=10500.0, now_dt=t_low_rvp, n_ticks=32)
            r_downtrend = bot.evaluate_entry_candidate(
                "222000", "약한후보주", 10500.0, api.t120_dfs["222000"], api.m2_dfs["222000"], df_daily_weak, df_1m_strong,
                now_dt=t_low_rvp, now_ts=t_low_rvp.timestamp(),
            )
            self.assertFalse(r_downtrend["should_buy"])
            self.assertIn("중기역배열", r_downtrend["reason"])
            self.assertIn("당일상승탄력부족", r_downtrend["reason"])

            # 4) 고확신 첫 매수 수급 주입 후 Trade #1 진입 성공 + active_leader_code / last_traded_leader_code 고정
            t_enter = t0 + timedelta(seconds=30)
            _seed_strong_orderflow_and_accel(bot, "111000", price=10800.0, now_dt=t_enter, n_ticks=36)
            bot.data_managers.pop("111000", None)
            bot._t120_cache.pop("111000", None)
            bot._live_prices["111000"] = 10800.0
            cyc_enter = bot.run_cycle(now_dt=t_enter, now_ts=t_enter.timestamp())
            self.assertEqual(cyc_enter["status"], "ENTERED")
            self.assertEqual(cyc_enter["position"]["code"], "111000")
            self.assertEqual(bot.state["active_leader_code"], "111000")
            self.assertEqual(bot.state["last_traded_leader_code"], "111000")

            # 5) 10-60 정배열 전환(armed) -> 10-60 DC 익절 후(trade_count=1): 약한 도전자에 흔들리지 않고 기존 대장주("111000") 순환 재매수
            t_arm = t_enter + timedelta(minutes=2)
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=11200.0,
                df_120t=_make_120t_sma10_60_gc_df(entry_price=11200.0),
                now_dt=t_arm,
                now_ts=t_arm.timestamp(),
            ))
            self.assertTrue(bot.state["position"]["sma10_60_armed"])
            t_exit = t_enter + timedelta(minutes=3)
            dc_res = bot.evaluate_position_exit(
                current_price=10850.0,
                df_120t=_make_120t_sma10_60_dc_df(base_price=10800.0),
                now_dt=t_exit,
                now_ts=t_exit.timestamp(),
            )
            self.assertIsNotNone(dc_res)
            self.assertEqual(bot.state["trade_count"], 1)

            t_round2 = t_exit + timedelta(minutes=2)
            api.t120_dfs["111000"] = _make_120t_sma10_wma_valuewhen_df(entry_price=11100.0)
            bot._t120_cache.pop("111000", None)
            api.prices["111000"] = 11100.0
            bot._live_prices["111000"] = 11100.0
            cyc_round2 = bot.run_cycle(now_dt=t_round2, now_ts=t_round2.timestamp())
            self.assertEqual(cyc_round2["status"], "ENTERED")
            self.assertEqual(cyc_round2["position"]["code"], "111000")

            # 6) 청산 후 기존 대장주가 조건검색 이탈하면("333000" 등 신규 #1) 즉시 대장주 교체
            bot.state["position"] = None
            bot.on_condition_delete("111000", "Traiding")
            bot.on_condition_insert("333000", "Traiding", price_hint=10800.0, name_hint="신규교체대장", now_dt=t_round2, now_ts=t_round2.timestamp())
            api.t120_dfs["333000"] = df_120t_leader
            api.daily_dfs["333000"] = df_daily_strong
            api.m2_dfs["333000"] = df_2m_strong
            api.m1_dfs["333000"] = df_1m_strong
            api.prices["333000"] = 10800.0
            bot._live_prices["333000"] = 10800.0
            _seed_strong_orderflow_and_accel(bot, "333000", price=10800.0, now_dt=t_round2 + timedelta(seconds=10), n_ticks=36)
            bot.data_managers.pop("333000", None)
            bot._t120_cache.pop("333000", None)
            cyc_switch = bot.run_cycle(now_dt=t_round2 + timedelta(seconds=10), now_ts=t_round2.timestamp() + 10.0)
            self.assertEqual(cyc_switch["status"], "ENTERED")
            self.assertEqual(cyc_switch["position"]["code"], "333000")
            self.assertEqual(bot.state["active_leader_code"], "333000")

            # 7) 보유 중에는 1슬롯 유지 + 청산 후 도전자("444000")가 1.25x & +40점 압도 시 조건유지 중에도 대장주 교체
            bot.state["position"] = None
            bot.on_condition_insert("444000", "Traiding", price_hint=12000.0, name_hint="상한가슈퍼도전자", now_dt=t_round2 + timedelta(seconds=20), now_ts=t_round2.timestamp() + 20.0)
            closes_super = [10000.0] * 60 + [10680.0] * 44 + [10400.0] * 6 + [10490.0] * 10 + [10800.0]
            api.t120_dfs["444000"] = pd.DataFrame([
                {"time": (t120_start + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"), "open": c * 0.999, "high": c * 1.002, "low": c * 0.998, "close": float(c), "volume": 5000}
                for i, c in enumerate(closes_super)
            ])
            df_daily_super = df_daily_strong.copy()
            df_daily_super["close"] = [8300.0] * len(daily_dates) + [10800.0]  # 전일 8,300 -> +30.1% 초강세
            api.daily_dfs["444000"] = df_daily_super
            api.m2_dfs["444000"] = df_2m_strong
            df_1m_super = df_1m_strong.copy()
            df_1m_super["volume"] = [500000] * 10  # 대규모 거래대금 유입
            api.m1_dfs["444000"] = df_1m_super
            api.prices["444000"] = 10800.0
            bot._live_prices["444000"] = 10800.0
            bot.condition_picks["444000"]["catalyst_tier"] = "BREAKING_CATALYST"
            _seed_strong_orderflow_and_accel(bot, "444000", price=10800.0, now_dt=t_round2 + timedelta(seconds=25), n_ticks=50)
            bot.data_managers.pop("444000", None)
            bot._t120_cache.pop("444000", None)
            cyc_overtake = bot.run_cycle(now_dt=t_round2 + timedelta(seconds=25), now_ts=t_round2.timestamp() + 25.0)
            self.assertEqual(cyc_overtake["status"], "ENTERED")
            self.assertEqual(cyc_overtake["position"]["code"], "444000")
            self.assertEqual(bot.state["active_leader_code"], "444000")

    def test_38_stale_cache_reverse_entry_true_crossdown_and_intrabar_dup_key(self):
        """2026-12-11 025770/125490/448900 즉시청산·기관총 재진입 버그 회귀 테스트."""
        t0 = datetime(2026, 12, 11, 9, 19, 40)
        # 실시간(라이브) 역배열 시리즈: SMA10 < SMA60 (반등 초입)
        closes_bear = [12630.0] * 60 + [12630.0 - 4.0 * i for i in range(50)] + [12430.0] * 10 + [12440.0]
        df_live_bear = pd.DataFrame({"close": closes_bear})
        # 동결된 초기 REST 스냅샷: SMA10 > SMA60 (정배열)
        closes_bull = [12400.0] * 60 + [12400.0 + 4.0 * i for i in range(61)]
        df_stale_bull = pd.DataFrame({"close": closes_bull})

        b_live, _, _ = Scalp120tBot._eval_sma10_60_series(df_live_bear, cur_px=12440.0)
        b_stale, _, _ = Scalp120tBot._eval_sma10_60_series(df_stale_bull, cur_px=12440.0)
        self.assertFalse(b_live)
        self.assertTrue(b_stale)

        with tempfile.TemporaryDirectory() as tmp:
            bot = self._new_bot(tmp, api=_DummyAPI(orderable_cash=10_000_000.0), dry_run=True)
            # (A) 동결 캐시가 정배열이어도 실시간 df_120t(역배열) 기준으로 armed=False 초기화
            bot._t120_cache["025770"] = (t0.timestamp() - 800.0, df_stale_bull)
            pos = bot._enter_position(
                {"code": "025770", "name": "한국정보통신", "price": 12440.0,
                 "gate_line_at_entry": 12000.0, "buy2_target_price": 12430.0,
                 "entry_gc_key": "SMA10_20_GC|seq:100|1"},
                now_dt=t0, now_ts=t0.timestamp(), df_120t=df_live_bear,
            )
            self.assertIsNotNone(pos)
            self.assertIs(pos["sma10_60_armed"], False)

            # (B) 0.24초 뒤 BUY_2(12,430) 체결 + 여전히 역배열 -> 즉시 청산 금지 (dc_bar 우회 불가)
            closes_b2 = closes_bear[:-1] + [12430.0]
            r_b2 = bot.evaluate_position_exit(
                current_price=12430.0, df_120t=pd.DataFrame({"close": closes_b2}),
                now_dt=t0 + timedelta(milliseconds=240), now_ts=t0.timestamp() + 0.24,
            )
            self.assertIsNone(r_b2)
            self.assertTrue(bot.state["position"]["buy2_done"])
            r_b2b = bot.evaluate_position_exit(
                current_price=12410.0, df_120t=pd.DataFrame({"close": closes_bear[:-1] + [12410.0]}),
                now_dt=t0 + timedelta(milliseconds=280), now_ts=t0.timestamp() + 0.28,
            )
            self.assertIsNone(r_b2b)
            self.assertIsNotNone(bot.state["position"])

            # (C) dc_bar=True 차트가 들어와도 armed=False 상태면 매도 금지
            df_dc = _make_120t_sma10_60_dc_df(base_price=12000.0)
            bot.state["position"]["sma10_60_armed"] = False
            bot.state["position"]["sma10_60_last_bull"] = False
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=12450.0, df_120t=df_dc,
                now_dt=t0 + timedelta(seconds=5), now_ts=t0.timestamp() + 5.0,
            ))

            # (D) SMA10 >= SMA60 안착(arming) 후 실제 CrossDown 발생 시에만 청산
            df_gc = _make_120t_sma10_60_gc_df(entry_price=12600.0)
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=12600.0, df_120t=df_gc,
                now_dt=t0 + timedelta(minutes=2), now_ts=t0.timestamp() + 120.0,
            ))
            self.assertIs(bot.state["position"]["sma10_60_armed"], True)
            r_dc = bot.evaluate_position_exit(
                current_price=12500.0, df_120t=_make_120t_sma10_60_dc_df(base_price=12000.0),
                now_dt=t0 + timedelta(minutes=18), now_ts=t0.timestamp() + 1080.0,
            )
            self.assertIsNotNone(r_dc)
            self.assertIn(r_dc["exit_type"], ("TAKE_PROFIT_SMA10_60_DC", "EXIT_SMA10_60_DC"))

        # (E) 순수 상태 비교 금지: armed=True & last_bull=True 이후 DC로 disarm되면 역배열 지속만으로 재매도 없음
        with tempfile.TemporaryDirectory() as tmp2:
            bot2 = self._new_bot(tmp2, api=_DummyAPI(), dry_run=True, require_profit_for_sma_dc=True)
            bot2.state["position"] = {
                "code": "448900", "name": "한국피아이엠", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t0.timestamp(),
                "max_price": 10020.0, "max_profit_pct": 0.2, "entry_stop_price": 9750.0,
                "sma10_60_armed": True, "sma10_60_last_bull": True,
                "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
            }
            df_dc2 = _make_120t_sma10_60_dc_df(base_price=10000.0)
            # +0.5% 미달(profit_gate 차단) 상태에서 DC -> 매도 없이 disarm
            self.assertIsNone(bot2.evaluate_position_exit(
                current_price=10010.0, df_120t=df_dc2, now_dt=t0, now_ts=t0.timestamp(),
            ))
            self.assertIs(bot2.state["position"]["sma10_60_armed"], False)
            # 이후 +0.8% 반등했지만 여전히 SMA10 < SMA60 (신규 교차 없음) -> 매도 금지
            closes_still_bear = [10000.0] * 50 + [10000.0 + 20.0 * i for i in range(60)] + [11100.0 - 95.0 * i for i in range(11)] + [10080.0]
            self.assertIsNone(bot2.evaluate_position_exit(
                current_price=10080.0, df_120t=pd.DataFrame({"close": closes_still_bear}),
                now_dt=t0 + timedelta(seconds=30), now_ts=t0.timestamp() + 30.0,
            ))
            self.assertIsNotNone(bot2.state["position"])

        # (F) 형성 중(is_forming) 120틱 봉의 time이 매 틱 바뀌어도 gc_key 불변 -> F2_DUP로 동일 봉 재진입 차단
        df_s2 = _make_120t_sma10_20_gc_df(entry_price=10500.0).copy()
        df_s2["bar_seq"] = list(range(1, len(df_s2) + 1))
        df_s2["is_forming"] = [False] * (len(df_s2) - 1) + [True]
        ok1, _, key1, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_s2, current_price=10500.0)
        df_s2b = df_s2.copy()
        df_s2b.iloc[-1, df_s2b.columns.get_loc("time")] = "2026-12-05 09:30:59"
        ok2, _, key2, _ = Scalp120tBot.evaluate_120t_sma10_wma5_20_entry(df_s2b, current_price=10500.0)
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(key1, key2)

        # (G) RealtimeDataManager: 형성봉 메타데이터(bar_seq/start_time/is_forming) 고정
        from data_manager import RealtimeDataManager
        dm = RealtimeDataManager("025770", "한국정보통신", 12440.0)
        for i in range(125):
            dm.process_realtime_tick(12440.0 + (i % 3), 10, 100.0, f"0919{i % 60:02d}", "20261211")
        bars = dm.get_completed_and_current_120t_candles()
        self.assertEqual(len(bars), 2)
        self.assertFalse(bars[0]["is_forming"])
        self.assertEqual(bars[0]["bar_seq"], 1)
        self.assertTrue(bars[1]["is_forming"])
        self.assertEqual(bars[1]["bar_seq"], 2)
        self.assertEqual(len(dm.get_completed_and_current_120t_candles(include_forming=False)), 1)

    def test_39_reverse_alignment_and_all_trades_flow_guard(self):
        """필터2 통과 후 역배열(SMA10 < SMA60) 차단(#4.8) 및 전 매매 공통 수급 검사(#4.9) 검증."""
        t0 = datetime(2026, 12, 11, 9, 40, 0)
        with tempfile.TemporaryDirectory() as tmp_def:
            bot_def = Scalp120tBot(
                api=_DummyAPI(),
                enable_ws=False,
                enable_strength_worker=False,
                state_path=os.path.join(tmp_def, "s.json"),
                daily5_state_path=os.path.join(tmp_def, "d5.json"),
                daily5_plan_path=os.path.join(tmp_def, "dp.json"),
                universe_path=os.path.join(tmp_def, "u.json"),
                tick_cache_dir=os.path.join(tmp_def, "tc"),
                log_dir=os.path.join(tmp_def, "logs"),
            )
            self.assertEqual(bot_def.chart_timeframe, "5m")
            self.assertEqual(bot_def.entry_formula, "h60_vwap_m5_tema_gc")
            self.assertEqual(bot_def.exit_mode_config, "5m_tema10_60_dc")
            self.assertFalse(bot_def.enable_macro_gate_filter)
            self.assertEqual(bot_def.h60_gc_lookback_bars, 5)
            self.assertEqual(bot_def.m5_gc_lookback_bars, 1)
            self.assertEqual(bot_def.gate_tema_p1, 5)
            self.assertEqual(bot_def.gate_tema_p2, 20)
            self.assertEqual(bot_def.tema_turn_period, 90)
            self.assertEqual(bot_def.max_gijun_gate_disp_pct, 2.0)
            self.assertTrue(bot_def.block_reverse_alignment)
            self.assertTrue(bot_def.require_flow_all_trades)
            self.assertEqual(bot_def.flow_min_rvp_60s, 100.0)
            self.assertEqual(bot_def.entry_signal_cutoff_time, dtime(14, 30, 0))

        # SMA10 × SMA20 돌파는 충족하지만 SMA10 < SMA60 역배열 상태인 120틱 차트 구성
        closes_rev = [12000.0] * 70 + [10000.0] * 35 + [9800.0] * 10 + [9900.0] * 5 + [10200.0]
        df_rev = pd.DataFrame([
            {
                "time": (t0 - timedelta(seconds=10 * (len(closes_rev) - i))).strftime("%Y-%m-%d %H:%M:%S"),
                "open": c * 0.999, "high": c * 1.002, "low": c * 0.998, "close": float(c), "volume": 5000,
            }
            for i, c in enumerate(closes_rev)
        ])
        bull_rev, _, _ = Scalp120tBot._eval_sma10_60_series(df_rev, cur_px=10200.0)
        self.assertFalse(bull_rev)

        fin_px = 10200.0
        df_daily = _make_gate_above_df(n=40, gate_base=9500.0, final_price=fin_px, freq="1D")
        df_2m = _make_gate_above_df(n=40, gate_base=9500.0, final_price=fin_px, freq="2min")
        df_1m = _make_gate_above_df(n=40, gate_base=9500.0, final_price=fin_px, freq="1min")

        with tempfile.TemporaryDirectory() as tmp:
            bot = self._new_bot(
                tmp,
                api=_DummyAPI(),
                entry_formula="legacy",
                block_reverse_alignment=True,
                require_flow_all_trades=True,
                strict_first_buy=False,
            )
            bot.on_condition_insert("025770", "Traiding", price_hint=fin_px, name_hint="한국정보통신", now_dt=t0, now_ts=t0.timestamp())
            _seed_strong_orderflow_and_accel(bot, "025770", price=fin_px, now_dt=t0, n_ticks=32)

            r_rev = bot.evaluate_entry_candidate(
                "025770", "한국정보통신", fin_px, df_rev, df_2m, df_daily, df_1m, now_dt=t0, now_ts=t0.timestamp(),
            )
            self.assertFalse(r_rev["should_buy"], r_rev)
            self.assertTrue(r_rev.get("reverse_align_blocked"))
            self.assertIn("역배열 차단", r_rev["reason"])

            # block_reverse_alignment=False 전환 후 trade_count>=1에서 수급 미달 차단(#4.9) 확인
            bot.block_reverse_alignment = False
            bot.state["trade_count"] = 1
            t_bad = t0 + timedelta(seconds=90)
            for s_i in range(8):
                tk_ts = (t_bad.timestamp() - 40.0) if s_i == 0 else (t_bad.timestamp() - 5.0 + s_i * 0.4)
                tk_dt = datetime.fromtimestamp(tk_ts)
                bot.on_real_tick({
                    "code": "025770", "exchange": "KRX", "price": fin_px, "qty": 500,
                    "raw_15": "-500", "accum_volume": 50000 + (s_i + 1) * 500,
                    "time": tk_dt.strftime("%H%M%S"), "gangdo": 75.0,
                }, now_dt=tk_dt, now_ts=tk_ts)
            r_flow_bad = bot.evaluate_entry_candidate(
                "025770", "한국정보통신", fin_px, df_rev, df_2m, df_daily, df_1m, now_dt=t_bad, now_ts=t_bad.timestamp(),
            )
            self.assertFalse(r_flow_bad["should_buy"], r_flow_bad)
            self.assertTrue(r_flow_bad.get("flow_blocked"))
            self.assertIn("수급 미달 차단", r_flow_bad["reason"])

            t_good = t_bad + timedelta(minutes=4)
            _seed_strong_orderflow_and_accel(bot, "025770", price=fin_px, now_dt=t_good, n_ticks=36)
            r_flow_ok = bot.evaluate_entry_candidate(
                "025770", "한국정보통신", fin_px, df_rev, df_2m, df_daily, df_1m, now_dt=t_good, now_ts=t_good.timestamp(),
            )
            self.assertTrue(r_flow_ok["should_buy"], r_flow_ok)

    def test_40_to_hhmmss_and_tema90_turn_blue_arrow_formula(self):
        """to_hhmmss 시각 파싱 및 신규 TEMA90 연두삼각형 / 파란화살표 / 14:30 마감 수식 검증."""
        # 1) to_hhmmss 다양한 입력 포맷 검증 (datetime64 / numeric / 문자열 / mixed / 결측치)
        dt_s = pd.Series(pd.to_datetime(["2026-12-11 09:05:00", "2026-12-11 14:30:01"]))
        self.assertEqual(to_hhmmss(dt_s).tolist(), [90500, 143001])

        num_s = pd.Series([20261211093000, 90500, 143000])
        self.assertEqual(to_hhmmss(num_s).tolist(), [93000, 90500, 143000])

        str_s = pd.Series(["0905", "090500", "20261211093000", "2026-12-11 14:30:00", "14:35:00", None, "bad"])
        res_hh = to_hhmmss(str_s)
        self.assertEqual(res_hh.iloc[:5].tolist(), [90500, 90500, 93000, 143000, 143500])
        self.assertTrue(pd.isna(res_hh.iloc[5]))
        self.assertTrue(pd.isna(res_hh.iloc[6]))

        # 2) [1] 연두삼각형: TEMA(90) 하락 후 바닥 상승 전환(t0 > t1 <= t2) & 14:30 마감 검증
        closes_turn = [11000.0] * 70 + [11000.0 - 20.0 * i for i in range(60)] + [9820.0 + 180.0 * i for i in range(40)]
        t_start = datetime(2026, 12, 11, 9, 10, 0)
        df_turn_full = pd.DataFrame([
            {"time": (t_start + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"), "close": float(c)}
            for i, c in enumerate(closes_turn)
        ])
        sig_turn_df = Scalp120tBot.compute_tema_turn_blue_arrow_signals(df_turn_full)
        turn_indices = [int(i) for i in sig_turn_df.index[sig_turn_df["green_tri"]] if i >= 121]
        self.assertTrue(len(turn_indices) >= 1, "연두삼각형 전환 봉이 최소 1개 존재해야 함")
        t_idx = turn_indices[0]

        df_exact_turn = df_turn_full.iloc[: t_idx + 1].copy()
        ok_t, msg_t, key_t, _ = Scalp120tBot.evaluate_120t_tema_turn_blue_arrow_entry(
            df_exact_turn, now_time=dtime(14, 30, 0),
        )
        self.assertTrue(ok_t, msg_t)
        self.assertTrue(key_t.startswith("TEMA90_TURN|") or key_t.startswith("TEMA_BLUE|"))

        # 전환 직후 봉(t1 > t2)에서는 연두삼각형 False
        if t_idx + 2 < len(df_turn_full) and not bool(sig_turn_df["blue_arrow"].iloc[t_idx + 1]):
            ok_after, _, _, _ = Scalp120tBot.evaluate_120t_tema_turn_blue_arrow_entry(
                df_turn_full.iloc[: t_idx + 2].copy(), now_time=dtime(14, 29, 0),
            )
            self.assertFalse(ok_after)

        # 14:30:00 이후(now_time=14:30:01 및 df time='143001' with now_time=None) 차단
        ok_late_now, msg_late_now, _, _ = Scalp120tBot.evaluate_120t_tema_turn_blue_arrow_entry(
            df_exact_turn, now_time=dtime(14, 30, 1),
        )
        self.assertFalse(ok_late_now)
        self.assertIn("시간마감", msg_late_now)

        df_late_bar = df_exact_turn.copy()
        df_late_bar.iloc[-1, df_late_bar.columns.get_loc("time")] = "20261211143001"
        ok_late_bar, msg_late_bar, _, _ = Scalp120tBot.evaluate_120t_tema_turn_blue_arrow_entry(
            df_late_bar, now_time=None,
        )
        self.assertFalse(ok_late_bar)
        self.assertIn("시간마감", msg_late_bar)

        # 3) [2] 파란화살표: W기준선 -> 선행(S3×S5<W기준선) -> 신호1(CountSince==1) -> 5봉이내 신호2(S10×S20 & C<S120)
        #    또한 blue_lookback_bars 축소 시(BarsSince 초과) 미발동 및 C<S120 조건 검증
        closes_blue = (
            [11500.0] * 68
            + [9850.0] * 16
            + [10250.0] * 12  # WMA5 × WMA20 골든 -> W기준선(~9,983) 형성
            + [10280.0 - 25.0 * i for i in range(18)]  # 9,855까지 하락 (W기준선 하회, SMA20 > SMA10)
            + [9880.0, 9910.0, 9950.0, 10000.0, 10050.0, 10100.0, 10150.0, 10200.0, 10250.0, 10300.0]
        )
        df_blue = pd.DataFrame([
            {"time": (t_start + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"), "close": float(c)}
            for i, c in enumerate(closes_blue)
        ])
        sig_b_df = Scalp120tBot.compute_tema_turn_blue_arrow_signals(df_blue)
        blue_indices = [int(i) for i in sig_b_df.index[sig_b_df["blue_arrow"]] if i >= 121]
        self.assertTrue(len(blue_indices) >= 1, f"파란화살표 시그널이 존재해야 함: sig1={int(sig_b_df['sig1'].sum())}, sig2={int(sig_b_df['sig2'].sum())}")
        b_idx = blue_indices[0]
        self.assertLessEqual(float(sig_b_df["bars_since_sig1"].iloc[b_idx]), 5.0)
        self.assertTrue(float(sig_b_df["close_calc"].iloc[b_idx]) < float(sig_b_df["s120"].iloc[b_idx]))

        df_exact_blue = df_blue.iloc[: b_idx + 1].copy()
        ok_b, msg_b, key_b, _ = Scalp120tBot.evaluate_120t_tema_turn_blue_arrow_entry(
            df_exact_blue, now_time=dtime(10, 0, 0),
        )
        self.assertTrue(ok_b, msg_b)
        self.assertTrue("BLUE_ARROW" in key_b or "TEMA_BLUE" in key_b)

        # blue_lookback_bars=-1 또는 strict cutoff 시 파란화살표 제외 확인
        sig_b_nolook = Scalp120tBot.compute_tema_turn_blue_arrow_signals(df_exact_blue, blue_lookback_bars=-1)
        self.assertFalse(bool(sig_b_nolook["blue_arrow"].iloc[-1]))

        # 4) production 기본 설정(entry_formula='tema_blue', block_reverse_alignment=True, require_flow_all_trades=True) 통합 진입 검증
        #   - 바닥권(SMA10 < SMA60) TEMA90 전환은 block_reverse_alignment=True 시 역배열 차단, 해제 시 통과
        #   - 상승 눌림목(SMA10 >= SMA60) TEMA90 전환은 production 기본값 그대로 통과
        closes_aligned_turn = [9000.0] * 95 + [9000.0 + 30.0 * i for i in range(15)] + [9420.0 - 30.0 * i for i in range(12)] + [9090.0 + 65.0 * i for i in range(25)]
        df_aligned_full = pd.DataFrame([
            {"time": (t_start + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"), "close": float(c)}
            for i, c in enumerate(closes_aligned_turn)
        ])
        sig_a_df = Scalp120tBot.compute_tema_turn_blue_arrow_signals(df_aligned_full)
        aligned_idx = [int(i) for i in sig_a_df.index[sig_a_df["green_tri"]] if i >= 121][0]
        df_aligned_turn = df_aligned_full.iloc[: aligned_idx + 1].copy()
        fin_a = float(df_aligned_turn["close"].iloc[-1])

        fin_t = float(df_exact_turn["close"].iloc[-1])
        df_daily_t = _make_gate_above_df(n=40, gate_base=fin_t * 0.90, final_price=fin_t, freq="1D")
        df_2m_t = _make_gate_above_df(n=40, gate_base=fin_t * 0.90, final_price=fin_t, freq="2min")
        df_1m_t = _make_gate_above_df(n=40, gate_base=fin_t * 0.90, final_price=fin_t, freq="1min")
        df_daily_a = _make_gate_above_df(n=40, gate_base=fin_a * 0.90, final_price=fin_a, freq="1D")
        df_2m_a = _make_gate_above_df(n=40, gate_base=fin_a * 0.90, final_price=fin_a, freq="2min")
        df_1m_a = _make_gate_above_df(n=40, gate_base=fin_a * 0.90, final_price=fin_a, freq="1min")
        t_enter = datetime(2026, 12, 11, 10, 15, 0)
        with tempfile.TemporaryDirectory() as tmp_p:
            bot_prod = Scalp120tBot(
                api=_DummyAPI(),
                enable_ws=False,
                enable_strength_worker=False,
                chart_timeframe="120t",
                entry_formula="tema_blue",
                strict_first_buy=False,
                state_path=os.path.join(tmp_p, "s.json"),
                daily5_state_path=os.path.join(tmp_p, "d5.json"),
                daily5_plan_path=os.path.join(tmp_p, "dp.json"),
                universe_path=os.path.join(tmp_p, "u.json"),
                tick_cache_dir=os.path.join(tmp_p, "tc"),
                log_dir=os.path.join(tmp_p, "logs"),
            )
            bot_prod.on_condition_insert("448900", "Traiding", price_hint=fin_t, name_hint="한국피아이엠", now_dt=t_enter, now_ts=t_enter.timestamp())
            _seed_strong_orderflow_and_accel(bot_prod, "448900", price=fin_t, now_dt=t_enter, n_ticks=36)
            res_rev = bot_prod.evaluate_entry_candidate(
                "448900", "한국피아이엠", fin_t, df_exact_turn, df_2m_t, df_daily_t, df_1m_t,
                now_dt=t_enter, now_ts=t_enter.timestamp(),
            )
            self.assertFalse(res_rev["should_buy"])
            self.assertTrue(res_rev.get("reverse_align_blocked"))

            _seed_strong_orderflow_and_accel(bot_prod, "448900", price=fin_a, now_dt=t_enter + timedelta(seconds=5), n_ticks=36)
            res_prod = bot_prod.evaluate_entry_candidate(
                "448900", "한국피아이엠", fin_a, df_aligned_turn, df_2m_a, df_daily_a, df_1m_a,
                now_dt=t_enter + timedelta(seconds=5), now_ts=t_enter.timestamp() + 5.0,
            )
            bull_a, _, _ = Scalp120tBot._eval_sma10_60_series(df_aligned_turn, cur_px=fin_a)
            self.assertTrue(bull_a)
            self.assertTrue(res_prod["should_buy"], res_prod)

    def test_41_5m_gijun_gate_tema90_entry_and_crossdown_exit(self):
        """5분봉 메인 전환(기준선·관문선 이격<=2.0% + TEMA90 상승전환 매수, CrossDown(C,기준선) 및 -2.5% 손절, WS병합) 통합 검증."""
        # 1) 5분봉 시계열에서 기준선 형성(a>b>d 정배열 피크 K(1)), 관문선(TEMA5×20) 이격<=2%, TEMA90 상승전환 및 CrossDown 매도 시그널 검증
        closes_5m = (
            [9000.0] * 65
            + [9000.0 + 45.0 * i for i in range(25)]      # 정배열 구간 -> 피크 K=10080 (기준선=10080)
            + [10040.0 - 6.0 * i for i in range(32)]      # 완만한 조정 -> 이격<=2% 유지 + TEMA90 하락 기울기
            + [9850.0 + 35.0 * i for i in range(22)]      # 반등 -> 관문선(9901.9) 이격 1.77% + TEMA90 상승전환(bar 123)
            + [10580.0 - 120.0 * i for i in range(8)]     # CrossDown(C, 기준선) 이탈 구간(bar 144)
        )
        t0_5m = datetime(2026, 12, 10, 9, 0, 0)
        df_5m_full = pd.DataFrame([
            {
                "time": (t0_5m + timedelta(minutes=5 * i)).strftime("%Y-%m-%d %H:%M:%S"),
                "open": float(c * 0.998),
                "high": float(c * 1.002),
                "low": float(c * 0.997),
                "close": float(c),
                "volume": 25000 + i * 100,
            }
            for i, c in enumerate(closes_5m)
        ])

        sig_df = Scalp120tBot.compute_5m_gijun_tema_signals(
            df_5m_full, gate_p1=5, gate_p2=20, tema_period=90, max_disp_pct=2.0
        )
        self.assertFalse(sig_df.empty)
        buy_indices = [int(i) for i in sig_df.index[sig_df["buy_signal"]] if i >= 65]
        self.assertTrue(len(buy_indices) >= 1, f"5분봉 매수 신호 필요: turn={int(sig_df['turn'].sum())}, gijun_valid={int((sig_df['gijun'] > 0).sum())}")
        b_idx = buy_indices[0]
        self.assertEqual(b_idx, 123)
        self.assertLessEqual(float(sig_df["disp_pct"].iloc[b_idx]), 2.0)

        sell_indices = [int(i) for i in sig_df.index[sig_df["sell_signal"]] if i > b_idx]
        self.assertTrue(len(sell_indices) >= 1, "매수봉 이후 CrossDown(C, 기준선) 매도 신호가 1회 이상 발생해야 함")
        # 매수 이전이나 동일 봉에서는 매도 신호가 발생하면 안 됨 (매수봉(1) > 매도봉(1))
        self.assertFalse(bool(sig_df["sell_signal"].iloc[: b_idx + 1].any()))

        # 2) 이격도 초과(>2.0%), TEMA90 미전환, 봉 부족(<65) 거절 확인
        ok_short, msg_short, _, _ = Scalp120tBot.evaluate_5m_gijun_tema_entry(df_5m_full.iloc[:40])
        self.assertFalse(ok_short)
        self.assertIn("부족", msg_short)

        ok_disp, msg_disp, _, _ = Scalp120tBot.evaluate_5m_gijun_tema_entry(
            df_5m_full.iloc[: b_idx + 1], max_disp_pct=0.5
        )
        self.assertFalse(ok_disp)
        self.assertIn("이격률 초과", msg_disp)

        df_flat = df_5m_full.iloc[:70].copy()
        df_flat["close"] = 9000.0
        ok_flat, _, _, _ = Scalp120tBot.evaluate_5m_gijun_tema_entry(df_flat)
        self.assertFalse(ok_flat)

        # 3) WS 실시간 5분봉 병합 + 5분봉 메인 진입/이중매수(5분봉 SMA10)/미무장→돌파→CrossDown(C, 기준선) 청산/-2.5% 손절 검증
        df_5m_entry = df_5m_full.iloc[: b_idx + 1].copy()
        entry_px = float(df_5m_entry["close"].iloc[-1])        # 9885.0
        gj_entry_val = float(sig_df["gijun"].iloc[b_idx])       # 10080.0
        s10_entry_val = float(sig_df["s10"].iloc[b_idx])

        api = _DummyAPI()
        api.m5_dfs["042000"] = df_5m_entry.iloc[:-1].copy()
        df_daily = _make_gate_above_df(n=40, gate_base=entry_px * 0.90, final_price=entry_px, freq="1D")
        df_2m = _make_gate_above_df(n=40, gate_base=entry_px * 0.90, final_price=entry_px, freq="2min")
        df_1m = _make_gate_above_df(n=40, gate_base=entry_px * 0.90, final_price=entry_px, freq="1min")
        api.daily_dfs["042000"] = df_daily
        api.m2_dfs["042000"] = df_2m
        api.m1_dfs["042000"] = df_1m
        api.t120_dfs["042000"] = pd.DataFrame()  # 120틱 없어도 5분봉 메인으로 정상 매매해야 함

        t_last = pd.to_datetime(df_5m_entry["time"].iloc[-1]).to_pydatetime()
        with tempfile.TemporaryDirectory() as tmp:
            bot = Scalp120tBot(
                api=api,
                entry_formula="5m_gijun_tema",
                enable_ws=False,
                enable_strength_worker=False,
                strict_first_buy=False,
                state_path=os.path.join(tmp, "s.json"),
                daily5_state_path=os.path.join(tmp, "d5.json"),
                daily5_plan_path=os.path.join(tmp, "dp.json"),
                universe_path=os.path.join(tmp, "u.json"),
                tick_cache_dir=os.path.join(tmp, "tc"),
                log_dir=os.path.join(tmp, "logs"),
            )
            bot.on_condition_insert("042000", "Traiding", price_hint=entry_px, name_hint="카페24", now_dt=t_last, now_ts=t_last.timestamp())
            # 실시간 WS 5분봉 버퍼 형성 확인 + _get_5m_df 병합 확인 + 수급 미달 시 #4.9 차단 확인
            t_ws = t_last + timedelta(seconds=10)
            for s_i in range(6):
                tk_ts = (t_ws.timestamp() - 40.0) if s_i == 0 else (t_ws.timestamp() - 5.0 + s_i * 0.4)
                tk_dt = datetime.fromtimestamp(tk_ts)
                bot.on_real_tick(
                    {
                        "code": "042000",
                        "exchange": "KRX",
                        "price": entry_px,
                        "qty": 500,
                        "raw_15": "-500",
                        "accum_volume": 100_000 + (s_i + 1) * 500,
                        "time": tk_dt.strftime("%H%M%S"),
                        "gangdo": 75.0,
                    },
                    now_dt=tk_dt,
                    now_ts=tk_ts,
                )
            merged_5m = bot._get_5m_df("042000")
            self.assertGreaterEqual(len(merged_5m), len(df_5m_entry))
            self.assertEqual(float(merged_5m["close"].iloc[-1]), entry_px)

            res_flow_fail = bot.evaluate_entry_candidate(
                "042000", "카페24", entry_px, None, df_2m, df_daily, df_1m,
                now_dt=t_ws, now_ts=t_ws.timestamp(), df_5m=df_5m_entry,
            )
            self.assertFalse(res_flow_fail["should_buy"], res_flow_fail)
            self.assertTrue(res_flow_fail.get("flow_blocked"), res_flow_fail)

            # 수급 정상 시(4분 후 매도체결 창 만료 + 강한 매수유입) 5분봉 메인 진입 통과 + 2차 목표가(5m SMA10) 검증
            t_buy = t_last + timedelta(minutes=4)
            _seed_strong_orderflow_and_accel(bot, "042000", price=entry_px, now_dt=t_buy, n_ticks=36)
            res_buy = bot.evaluate_entry_candidate(
                "042000", "카페24", entry_px, None, df_2m, df_daily, df_1m,
                now_dt=t_buy, now_ts=t_buy.timestamp(), df_5m=df_5m_entry,
            )
            self.assertTrue(res_buy["should_buy"], res_buy)
            self.assertAlmostEqual(
                float(res_buy["buy2_target_price"]),
                float(snap_price_to_krx_tick(min(s10_entry_val, entry_px))),
                delta=10.0,
            )

            pos = bot._enter_position(res_buy, now_dt=t_last, now_ts=t_last.timestamp(), df_5m=df_5m_entry)
            self.assertIsNotNone(pos)
            self.assertEqual(pos["exit_mode"], "5m_gijun_cross")
            self.assertEqual(pos["chart_timeframe"], "5m")
            # 진입가(9885) < 기준선(10080) 이므로 초기 gijun_cross_armed == False
            self.assertFalse(bool(pos["gijun_cross_armed"]))

            # 3-a) 기준선 하단 미무장 상태에서 -2.5% 손절 위(예: 9840) 하락 시 CrossDown 오발동 금지
            df_unarmed_next = pd.concat([
                df_5m_entry,
                pd.DataFrame([{
                    "time": (t_last + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"),
                    "open": 9880.0, "high": 9900.0, "low": 9820.0, "close": 9840.0, "volume": 9000,
                }]),
            ], ignore_index=True)
            no_exit_unarmed = bot.evaluate_position_exit(
                current_price=9840.0,
                now_dt=t_last + timedelta(minutes=5),
                now_ts=t_last.timestamp() + 300.0,
                df_5m=df_unarmed_next,
            )
            self.assertIsNone(no_exit_unarmed)

            # 3-b) 기준선 상향 돌파(10120 >= 10080) 시 gijun_cross_armed == True로 무장(매도 없음)
            df_above_bar = pd.concat([
                df_5m_entry,
                pd.DataFrame([{
                    "time": (t_last + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),
                    "open": 10020.0, "high": 10150.0, "low": 10010.0, "close": 10120.0, "volume": 15000,
                }]),
            ], ignore_index=True)
            no_exit_above = bot.evaluate_position_exit(
                current_price=10120.0,
                now_dt=t_last + timedelta(minutes=10),
                now_ts=t_last.timestamp() + 600.0,
                df_5m=df_above_bar,
            )
            self.assertIsNone(no_exit_above)
            self.assertTrue(bool(bot.state["position"]["gijun_cross_armed"]))

            # 3-c) 동일 5분봉(entry_bar_key) 내에서는 무장 상태라도 CrossDown 즉시 청산 금지 (매수봉(1) > 매도봉(1))
            bot.state["position"]["entry_bar_key"] = Scalp120tBot._stable_5m_bar_key(df_above_bar)
            exit_same_bar = bot.evaluate_position_exit(
                current_price=gj_entry_val - 20.0,
                now_dt=t_last + timedelta(minutes=11),
                now_ts=t_last.timestamp() + 660.0,
                df_5m=df_above_bar,
            )
            self.assertIsNone(exit_same_bar)

            # 3-d) 다음 5분봉 진행 후 기준선 하향돌파 시 CrossDown(C, 기준선) 전량 익절/청산
            bot.state["position"]["gijun_cross_armed"] = True
            bot.state["position"]["gijun_last_above"] = True
            sell_px = float(snap_price_to_krx_tick(gj_entry_val - 20.0))  # 10060 (+1.77% > entry 9885, SL 9637.9)
            df_cross_bar = pd.concat([
                df_above_bar,
                pd.DataFrame([{
                    "time": (t_last + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S"),
                    "open": 10120.0, "high": 10130.0, "low": sell_px - 10.0, "close": sell_px, "volume": 12000,
                }]),
            ], ignore_index=True)
            exit_cross = bot.evaluate_position_exit(
                current_price=sell_px,
                now_dt=t_last + timedelta(minutes=15),
                now_ts=t_last.timestamp() + 900.0,
                df_5m=df_cross_bar,
            )
            self.assertIsNotNone(exit_cross)
            self.assertEqual(exit_cross.get("exit_type"), "TAKE_PROFIT_5M_GIJUN_CROSSDOWN")
            self.assertIsNone(bot.state.get("position"))

            # 3-e) 기준선 아래 보유 중 -2.5% 고정 손절 확인
            pos2 = bot._enter_position(res_buy, now_dt=t_last + timedelta(minutes=20), now_ts=t_last.timestamp() + 1200.0, df_5m=df_5m_entry)
            self.assertIsNotNone(pos2)
            sl_px = float(snap_price_to_krx_tick(entry_px * 0.970))
            exit_sl = bot.evaluate_position_exit(
                current_price=sl_px,
                now_dt=t_last + timedelta(minutes=25),
                now_ts=t_last.timestamp() + 1500.0,
                df_5m=df_unarmed_next,
            )
            self.assertIsNotNone(exit_sl)
            self.assertEqual(exit_sl.get("exit_type"), "STOP_LOSS_FIXED")

    def test_42_5m_3pct_high_break_and_tema10_60_dc_exit(self):
        """5분봉 3%+ 기준봉(하락후 고가돌파) 매수 기본값 전환 및 5분봉 TEMA10-60 데드크로스 청산 검증."""
        # 1) 65봉 기초 데이터 구성: 전반부 하락 -> 후반부 반등 구간에서 3%+ 기준봉(09:10) -> 눌림(09:15) -> 돌파(09:20)
        t_start = datetime(2026, 12, 14, 9, 0, 0)
        bars_hist = []
        # 전일(12/11) 62봉: TEMA10 < TEMA60 역배열로 시작하도록 높은 가격에서 완만 하락
        t_prev = datetime(2026, 12, 11, 9, 0, 0)
        for i in range(62):
            px = 12000.0 - i * 35.0
            bars_hist.append({
                "time": (t_prev + timedelta(minutes=5 * i)).strftime("%Y-%m-%d %H:%M:%S"),
                "open": px, "high": px * 1.003, "low": px * 0.997, "close": px, "volume": 10000,
            })

        # 당일(12/14): 09:00, 09:05(3%+ 기준봉 H=10,350), 09:10(눌림 음봉)
        today_bars_no_pullback = [
            {"time": "2026-12-14 09:00:00", "open": 9850.0, "high": 9920.0, "low": 9820.0, "close": 9900.0, "volume": 12000},
            {"time": "2026-12-14 09:05:00", "open": 9920.0, "high": 10350.0, "low": 9910.0, "close": 10200.0, "volume": 50000},  # +4.44% 진폭 기준봉
            {"time": "2026-12-14 09:10:00", "open": 10200.0, "high": 10400.0, "low": 10180.0, "close": 10380.0, "volume": 20000}, # 하락(눌림) 없이 바로 고가 넘음
        ]
        ok_np, msg_np, _, _ = Scalp120tBot.evaluate_5m_3pct_high_break_entry(
            pd.DataFrame(bars_hist + today_bars_no_pullback), current_price=10380.0, now_dt=datetime(2026, 12, 14, 9, 10, 0)
        )
        self.assertFalse(ok_np)
        self.assertIn("하락(눌림) 대기", msg_np)

        # 눌림(09:10 음봉) 발생 후 09:15 아직 고가 미돌파 -> 대기, 10,380 돌파 시 PASS
        today_bars_pullback = [
            today_bars_no_pullback[0],
            today_bars_no_pullback[1],
            {"time": "2026-12-14 09:10:00", "open": 10200.0, "high": 10220.0, "low": 10050.0, "close": 10080.0, "volume": 15000},  # 음봉 눌림
            {"time": "2026-12-14 09:15:00", "open": 10090.0, "high": 10300.0, "low": 10070.0, "close": 10250.0, "volume": 18000},
        ]
        df_pb = pd.DataFrame(bars_hist + today_bars_pullback)
        ok_wait, msg_wait, _, _ = Scalp120tBot.evaluate_5m_3pct_high_break_entry(
            df_pb, current_price=10300.0, now_dt=datetime(2026, 12, 14, 9, 15, 0)
        )
        self.assertFalse(ok_wait)
        self.assertIn("고가 돌파 대기", msg_wait)

        ok_hit, msg_hit, gc_key, s10_px = Scalp120tBot.evaluate_5m_3pct_high_break_entry(
            df_pb, current_price=10380.0, now_dt=datetime(2026, 12, 14, 9, 16, 0)
        )
        self.assertTrue(ok_hit, msg_hit)
        self.assertTrue(gc_key.startswith("5M_3PCT_HIGH_BRK|"))
        self.assertGreater(s10_px, 0.0)

        # 2) 기본 설정 Scalp120tBot 진입 -> TEMA10<TEMA60 역배열 진입 시 즉시 매도 금지 -> 상승 안착 후 TEMA10-60 DC 청산 검증
        api = _DummyAPI()
        entry_px = 10380.0
        api.m5_dfs["042000"] = df_pb
        df_daily = _make_gate_above_df(n=40, gate_base=entry_px * 0.90, final_price=entry_px, freq="1D")
        df_2m = _make_gate_above_df(n=40, gate_base=entry_px * 0.90, final_price=entry_px, freq="2min")
        df_1m = _make_gate_above_df(n=40, gate_base=entry_px * 0.90, final_price=entry_px, freq="1min")
        api.daily_dfs["042000"] = df_daily
        api.m2_dfs["042000"] = df_2m
        api.m1_dfs["042000"] = df_1m
        api.t120_dfs["042000"] = pd.DataFrame()

        t_entry = datetime(2026, 12, 14, 9, 16, 0)
        with tempfile.TemporaryDirectory() as tmp:
            bot = Scalp120tBot(
                api=api,
                entry_formula="5m_3pct_high_break",
                enable_ws=False,
                enable_strength_worker=False,
                strict_first_buy=False,
                block_reverse_alignment=False,
                state_path=os.path.join(tmp, "s.json"),
                daily5_state_path=os.path.join(tmp, "d5.json"),
                daily5_plan_path=os.path.join(tmp, "dp.json"),
                universe_path=os.path.join(tmp, "u.json"),
                tick_cache_dir=os.path.join(tmp, "tc"),
                log_dir=os.path.join(tmp, "logs"),
            )
            self.assertEqual(bot.entry_formula, "5m_3pct_high_break")
            self.assertEqual(bot.exit_mode_config, "5m_tema10_60_dc")
            bot.on_condition_insert("042000", "Traiding", price_hint=entry_px, name_hint="카페24", now_dt=t_entry, now_ts=t_entry.timestamp())
            _seed_strong_orderflow_and_accel(bot, "042000", price=entry_px, now_dt=t_entry, n_ticks=36)

            res_buy = bot.evaluate_entry_candidate(
                "042000", "카페24", entry_px, None, df_2m, df_daily, df_1m,
                now_dt=t_entry, now_ts=t_entry.timestamp(), df_5m=df_pb,
            )
            self.assertTrue(res_buy["should_buy"], res_buy)
            pos = bot._enter_position(res_buy, now_dt=t_entry, now_ts=t_entry.timestamp(), df_5m=df_pb)
            self.assertIsNotNone(pos)
            self.assertEqual(pos["exit_mode"], "5m_tema10_60_dc")
            # 진입 봉(entry_bar_key)과 동일 5분봉에서는 TEMA10-60 DC 즉시 청산 금지
            self.assertEqual(
                bot.evaluate_position_exit(
                    current_price=10300.0,
                    now_dt=t_entry,
                    now_ts=t_entry.timestamp() + 10.0,
                    df_5m=df_pb,
                ),
                None,
            )

            # 역배열(TEMA10 < TEMA60) 상태에서 진입한 포지션도 안착 전에는 절대 즉시 매도되지 않음을 별도 검증
            rev_hist = [
                {
                    "time": (datetime(2026, 12, 11, 9, 0, 0) + timedelta(minutes=5 * k)).strftime("%Y-%m-%d %H:%M:%S"),
                    "open": 13000.0, "high": 13020.0, "low": 12980.0, "close": 13000.0, "volume": 10000,
                }
                for k in range(55)
            ] + [
                {
                    "time": (datetime(2026, 12, 14, 9, 0, 0) + timedelta(minutes=5 * k)).strftime("%Y-%m-%d %H:%M:%S"),
                    "open": 10000.0, "high": 10050.0, "low": 9980.0, "close": 10020.0, "volume": 10000,
                }
                for k in range(8)
            ]
            d_rev_t = Scalp120tBot._eval_5m_tema10_60_details(pd.DataFrame(rev_hist), cur_px=10020.0)
            self.assertFalse(bool(d_rev_t["is_bull_now"]))
            pos_rev = dict(pos)
            pos_rev["tema10_60_armed"] = False
            pos_rev["tema10_60_last_bull"] = False
            self.assertFalse(bot._check_5m_tema10_60_dc("042000", 10000.0, pos_rev, df_5m=pd.DataFrame(rev_hist)))

            # 강한 상승봉들 추가 -> TEMA10 >= TEMA60 안착(arm)
            rise_rows = [
                {
                    "time": (datetime(2026, 12, 14, 9, 20, 0) + timedelta(minutes=5 * k)).strftime("%Y-%m-%d %H:%M:%S"),
                    "open": 10380.0 + k * 80.0,
                    "high": 10520.0 + k * 80.0,
                    "low": 10350.0 + k * 80.0,
                    "close": 10500.0 + k * 80.0,
                    "volume": 25000,
                }
                for k in range(12)
            ]
            df_armed = pd.concat([df_pb, pd.DataFrame(rise_rows)], ignore_index=True)
            d_arm = Scalp120tBot._eval_5m_tema10_60_details(df_armed, cur_px=float(rise_rows[-1]["close"]))
            self.assertTrue(d_arm["is_bull_now"])
            no_exit_arm = bot.evaluate_position_exit(
                current_price=float(rise_rows[-1]["close"]),
                now_dt=datetime(2026, 12, 14, 10, 20, 0),
                now_ts=datetime(2026, 12, 14, 10, 20, 0).timestamp(),
                df_5m=df_armed,
            )
            self.assertIsNone(no_exit_arm)
            self.assertTrue(bool(bot.state["position"]["tema10_60_armed"]))

            # 하락 전환 -> TEMA10 < TEMA60 데드크로스 시 청산 발동 확인
            drop_rows = [
                {
                    "time": (datetime(2026, 12, 14, 10, 20, 0) + timedelta(minutes=5 * k)).strftime("%Y-%m-%d %H:%M:%S"),
                    "open": 11300.0 - k * 90.0,
                    "high": 11310.0 - k * 90.0,
                    "low": 11180.0 - k * 90.0,
                    "close": 11200.0 - k * 90.0,
                    "volume": 20000,
                }
                for k in range(1, 10)
            ]
            df_dc = df_armed.copy()
            exit_res = None
            for dr in drop_rows:
                df_dc = pd.concat([df_dc, pd.DataFrame([dr])], ignore_index=True)
                dt_dr = datetime.strptime(dr["time"], "%Y-%m-%d %H:%M:%S")
                exit_res = bot.evaluate_position_exit(
                    current_price=float(dr["close"]),
                    now_dt=dt_dr,
                    now_ts=dt_dr.timestamp(),
                    df_5m=df_dc,
                )
                if exit_res is not None:
                    break
            self.assertIsNotNone(exit_res, "5분봉 TEMA10-60 데드크로스 청산이 발동해야 함")
            self.assertIn("TEMA10_60_DC", str(exit_res.get("exit_type") or ""))
            self.assertIsNone(bot.state.get("position"))

    def test_43_h60_tema10_60_vwap_m5_tema10_60_gc_entry_and_dc_exit(self):
        """60분봉 TEMA10>=TEMA60(5봉 이내 GC) + VWAP 상단 + 5분봉 TEMA10-60 GC 매수 및 5분봉 TEMA10-60 DC 매도 통합 검증."""
        from execution.indicators import calculate_tema

        def _make_gc_series(anchor_gc_dt: datetime, step_min: int) -> tuple:
            # 60봉 횡보(13,000) -> 12봉 급락(10,000: 확실한 TEMA10<TEMA60 역배열) -> 반등(TEMA10 x TEMA60 골든크로스)
            closes = (
                [13000.0] * 60
                + [10000.0] * 12
                + [10150.0 + 220.0 * i for i in range(20)]
            )
            tmp_s = pd.Series(closes, dtype=float)
            t10 = calculate_tema(tmp_s, 10)
            t60 = calculate_tema(tmp_s, 60)
            gc_indices = [
                k for k in range(62, len(closes))
                if float(t10.iloc[k - 1]) <= float(t60.iloc[k - 1]) and float(t10.iloc[k]) > float(t60.iloc[k])
            ]
            self.assertTrue(gc_indices, "테스트 시계열에 TEMA10-60 골든크로스가 포함되어야 함")
            gc_idx = gc_indices[-1]
            rows = []
            for i, c in enumerate(closes):
                ts_i = anchor_gc_dt + timedelta(minutes=step_min * (i - gc_idx))
                rows.append({
                    "time": ts_i.strftime("%Y-%m-%d %H:%M:%S"),
                    "open": float(c * 0.996),
                    "high": float(c * 1.005),
                    "low": float(c * 0.995),
                    "close": float(c),
                    "volume": 20000 + i * 200,
                })
            df_all = pd.DataFrame(rows)
            return df_all, gc_idx

        t_gc_dt = datetime(2026, 12, 15, 11, 10, 0)
        df60_all, gc60_idx = _make_gc_series(datetime(2026, 12, 15, 11, 0, 0), step_min=60)
        df5_all, gc5_idx = _make_gc_series(t_gc_dt, step_min=5)

        df60_0 = df60_all.iloc[: gc60_idx + 1].copy()   # 0봉전 GC
        df60_5 = df60_all.iloc[: gc60_idx + 6].copy()   # 5봉전 GC (허용 상한)
        df60_6 = df60_all.iloc[: gc60_idx + 7].copy()   # 6봉전 GC (초과 차단)
        df60_rev = df60_all.iloc[: gc60_idx].copy()     # 역배열 (TEMA10 <= TEMA60)

        df5_0 = df5_all.iloc[: gc5_idx + 1].copy()      # 5분봉 0봉전 GC
        df5_1 = df5_all.iloc[: gc5_idx + 2].copy()      # 5분봉 1봉전 GC (허용)
        df5_2 = df5_all.iloc[: gc5_idx + 3].copy()      # 5분봉 2봉전 (만료)

        t_gc5_dt = pd.to_datetime(df5_0["time"].iloc[-1]).to_pydatetime()
        entry_px = float(df5_0["close"].iloc[-1])
        df60_0_cur = df60_0.copy()
        df60_0_cur.iloc[-1, df60_0_cur.columns.get_loc("time")] = t_gc5_dt.strftime("%Y-%m-%d %H:00:00")
        df60_0_cur.iloc[-1, df60_0_cur.columns.get_loc("close")] = entry_px
        vwap_good = round(entry_px * 0.98, 1)
        vwap_high = round(entry_px * 1.02, 1)

        # 1) 단독 수식 경계값 검증
        ok_0, msg_0, gc_key_0, s10_px = Scalp120tBot.evaluate_60m_vwap_5m_tema_gc_entry(
            df60_0_cur, df5_0, vwap_val=vwap_good, current_price=entry_px, now_dt=t_gc5_dt,
        )
        self.assertTrue(ok_0, msg_0)
        self.assertIn("60분봉 테마10-60 GC", msg_0)
        self.assertIn("VWAP상단", msg_0)
        self.assertIn("5분봉 테마10-60 GC", msg_0)
        self.assertTrue(gc_key_0.startswith("H60_VWAP_M5_TEMA_GC|"))
        self.assertGreater(s10_px, 0.0)

        # 60분봉 5봉전 통과 / 6봉전 거절 / 역배열 거절
        df60_5_cur = df60_5.copy()
        df60_5_cur.iloc[-1, df60_5_cur.columns.get_loc("time")] = t_gc5_dt.strftime("%Y-%m-%d %H:00:00")
        px_60_5 = float(df60_5_cur["close"].iloc[-1])
        ok_60_5, msg_60_5, _, _ = Scalp120tBot.evaluate_60m_vwap_5m_tema_gc_entry(
            df60_5_cur, df5_0, vwap_val=vwap_good, current_price=px_60_5, now_dt=t_gc5_dt,
        )
        self.assertTrue(ok_60_5, msg_60_5)

        df60_6_cur = df60_6.copy()
        df60_6_cur.iloc[-1, df60_6_cur.columns.get_loc("time")] = t_gc5_dt.strftime("%Y-%m-%d %H:00:00")
        px_60_6 = float(df60_6_cur["close"].iloc[-1])
        ok_60_6, msg_60_6, _, _ = Scalp120tBot.evaluate_60m_vwap_5m_tema_gc_entry(
            df60_6_cur, df5_0, vwap_val=vwap_good, current_price=px_60_6, now_dt=t_gc5_dt,
        )
        self.assertFalse(ok_60_6)
        self.assertIn("5봉 이내 골든크로스 없음", msg_60_6)

        df60_rev_cur = df60_all.iloc[: gc60_idx - 2].copy()
        df60_rev_cur.iloc[-1, df60_rev_cur.columns.get_loc("time")] = t_gc5_dt.strftime("%Y-%m-%d %H:00:00")
        px_60_rev = float(df60_rev_cur["close"].iloc[-1])
        ok_60_rev, msg_60_rev, _, _ = Scalp120tBot.evaluate_60m_vwap_5m_tema_gc_entry(
            df60_rev_cur, df5_0, vwap_val=vwap_good, current_price=px_60_rev, now_dt=t_gc5_dt,
        )
        self.assertFalse(ok_60_rev)
        self.assertIn("60분봉 테마10-60 조건 미충족", msg_60_rev)

        # VWAP 하단 / 미산출 거절
        ok_vw_fail, msg_vw_fail, _, _ = Scalp120tBot.evaluate_60m_vwap_5m_tema_gc_entry(
            df60_0_cur, df5_0, vwap_val=vwap_high, current_price=entry_px, now_dt=t_gc5_dt,
        )
        self.assertFalse(ok_vw_fail)
        self.assertIn("VWAP 하단", msg_vw_fail)

        ok_vw_none, msg_vw_none, _, _ = Scalp120tBot.evaluate_60m_vwap_5m_tema_gc_entry(
            df60_0_cur, df5_0, vwap_val=0.0, current_price=entry_px, now_dt=t_gc5_dt,
        )
        self.assertFalse(ok_vw_none)
        self.assertIn("당일 VWAP 미산출", msg_vw_none)

        # 5분봉 1봉전 허용 + 동일 gc_key 유지, 2봉전 거절
        px_1 = float(df5_1["close"].iloc[-1])
        ok_5_1, msg_5_1, gc_key_1, _ = Scalp120tBot.evaluate_60m_vwap_5m_tema_gc_entry(
            df60_0_cur, df5_1, vwap_val=vwap_good, current_price=px_1, now_dt=t_gc5_dt + timedelta(minutes=5),
        )
        self.assertTrue(ok_5_1, msg_5_1)
        self.assertEqual(gc_key_0, gc_key_1)

        px_2 = float(df5_2["close"].iloc[-1])
        ok_5_2, msg_5_2, _, _ = Scalp120tBot.evaluate_60m_vwap_5m_tema_gc_entry(
            df60_0_cur, df5_2, vwap_val=vwap_good, current_price=px_2, now_dt=t_gc5_dt + timedelta(minutes=10),
        )
        self.assertFalse(ok_5_2)
        self.assertIn("5분봉 테마10-60 골든크로스 대기", msg_5_2)

        # 2) 기본 Scalp120tBot 통합: 2분/일봉 관문선 하단 & 5m SMA60<SMA120(지표 후행)에서도 매수 -> 5m TEMA10-60 DC 매도
        api = _DummyAPI()
        api.m60_dfs["294570"] = df60_0_cur.set_index(pd.to_datetime(df60_0_cur["time"]))
        api.m5_dfs["294570"] = df5_0.set_index(pd.to_datetime(df5_0["time"]))
        # 2분봉/일봉 관문선이 현재가보다 위에 있어도(과거 고점 관문선) 60분봉+VWAP+5분봉 전략은 차단하지 않아야 함
        df_daily = _make_gate_above_df(n=40, gate_base=entry_px * 1.10, final_price=entry_px, freq="1D")
        df_daily.iloc[-2, df_daily.columns.get_loc("close")] = round(entry_px * 0.96, 1)  # 전일 종가 대비 상승(+4.2%)
        df_2m = _make_gate_above_df(n=40, gate_base=entry_px * 1.05, final_price=entry_px, freq="2min")
        # 당일 1분봉 VWAP = vwap_good (< entry_px), 전일종가 대비 플러스
        df_1m_rows = [
            {"time": f"{t_gc5_dt.strftime('%Y-%m-%d')} 09:00:00", "open": vwap_good, "high": vwap_good, "low": vwap_good, "close": vwap_good, "volume": 100000},
            {"time": t_gc5_dt.strftime("%Y-%m-%d %H:%M:%S"), "open": entry_px, "high": entry_px, "low": entry_px, "close": entry_px, "volume": 1000},
        ]
        df_1m = pd.DataFrame(df_1m_rows)
        api.daily_dfs["294570"] = df_daily
        api.m2_dfs["294570"] = df_2m
        api.m1_dfs["294570"] = df_1m

        with tempfile.TemporaryDirectory() as tmp:
            bot = Scalp120tBot(
                api=api,
                enable_ws=False,
                enable_strength_worker=False,
                state_path=os.path.join(tmp, "s.json"),
                daily5_state_path=os.path.join(tmp, "d5.json"),
                daily5_plan_path=os.path.join(tmp, "dp.json"),
                universe_path=os.path.join(tmp, "u.json"),
                tick_cache_dir=os.path.join(tmp, "tc"),
                log_dir=os.path.join(tmp, "logs"),
            )
            t_eval = t_gc5_dt + timedelta(seconds=50)
            bot.on_condition_insert("294570", "Traiding", price_hint=entry_px, name_hint="쿠콘", now_dt=t_eval, now_ts=t_eval.timestamp())
            _seed_strong_orderflow_and_accel(bot, "294570", price=entry_px, now_dt=t_eval, n_ticks=36)

            res_buy = bot.evaluate_entry_candidate(
                "294570", "쿠콘", entry_px, None, df_2m, df_daily, df_1m,
                now_dt=t_eval, now_ts=t_eval.timestamp(),
            )
            self.assertTrue(res_buy["should_buy"], res_buy)
            self.assertEqual(res_buy["entry_gc_key"], gc_key_0)

            pos = bot._enter_position(res_buy, now_dt=t_eval, now_ts=t_eval.timestamp())
            self.assertIsNotNone(pos)
            self.assertEqual(pos["exit_mode"], "5m_tema10_60_dc")
            self.assertTrue(bool(pos["tema10_60_armed"]))

            # 진입과 동일 봉 내 즉시 매도 금지
            self.assertIsNone(
                bot.evaluate_position_exit(current_price=entry_px * 0.99, now_dt=t_eval, now_ts=t_eval.timestamp() + 10.0)
            )

            # 이후 5분봉 급락 -> TEMA10 < TEMA60 데드크로스 시 청산
            drop_start = t_gc5_dt + timedelta(minutes=5)
            df_dc = df5_0.copy()
            exit_res = None
            for step_k in range(12):
                bar_t = drop_start + timedelta(minutes=5 * step_k)
                px_drop = round(entry_px - 160.0 * (step_k + 1), 0)
                df_dc = pd.concat([
                    df_dc,
                    pd.DataFrame([{
                        "time": bar_t.strftime("%Y-%m-%d %H:%M:%S"),
                        "open": px_drop + 40.0, "high": px_drop + 50.0, "low": px_drop - 20.0, "close": px_drop, "volume": 20000,
                    }]),
                ], ignore_index=True)
                exit_res = bot.evaluate_position_exit(
                    current_price=px_drop,
                    now_dt=bar_t,
                    now_ts=bar_t.timestamp(),
                    df_5m=df_dc,
                )
                if exit_res is not None:
                    break
            self.assertIsNotNone(exit_res, "5분봉 TEMA10-60 데드크로스 매도가 발동해야 함")
            self.assertIsNone(bot.state.get("position"))

            # 동일 진입 파동 중복 매수 차단(F2_DUP) 확인
            res_dup = bot.evaluate_entry_candidate(
                "294570", "쿠콘", entry_px, None, df_2m, df_daily, df_1m,
                now_dt=t_eval, now_ts=t_eval.timestamp(),
            )
            self.assertFalse(res_dup["should_buy"])
            self.assertIn("중복차단", res_dup["reason"])

            # get_60m_candles 미구현 시 30분봉 -> 60분봉 리샘플링 폴백 확인
            del api.m60_dfs["294570"]
            bot._m60_cache.clear()
            api.m30_dfs["294570"] = df60_0_cur.set_index(pd.to_datetime(df60_0_cur["time"]))
            res_fb = bot._get_60m_df("294570")
            self.assertGreaterEqual(len(res_fb), 62)


if __name__ == "__main__":
    unittest.main()
