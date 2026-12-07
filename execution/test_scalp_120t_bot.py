"""
test_scalp_120t_bot.py - 조건검색 기반 120틱 단타 봇(scalp_120t_bot.py) 종합 검증 테스트
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for _p in (PROJECT_ROOT, CURRENT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from execution.indicators import calculate_120t_tema_indicators  # noqa: E402
from execution.scalp_120t_bot import (  # noqa: E402
    MARKET_INDEX_PROXY_CODES,
    MarketIndexFilter,
    Scalp120tBot,
    calc_tick_pct,
    check_120t_entry_filter,
    is_overheated_entry,
    is_rest_quiet_window,
)


class _DummyAPI:
    def __init__(self, orderable_cash: float = 10_000_000.0):
        self.orderable_cash = float(orderable_cash)
        self.prices = {}
        self.daily_dfs = {}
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


def _make_120t_gijun_pullback_df(entry_price: float = 10500.0) -> pd.DataFrame:
    """
    120틱 기준선(theme_gijun) / 세력선(theme_seryek) 형성 후 지지선 눌림 양봉 반등(130봉, TEMA60>TEMA120 우상향, 이격 정상) 시계열.
    """
    scale = float(entry_price) / 10500.0 if entry_price else 1.0
    closes = [(10850.0 + i * 2.0) * scale for i in range(100)]
    p0 = closes[-1]
    # 피크 형성 -> theme_gijun / theme_seryek 생성 -> 지지선 부근 완만한 유지 후 반등
    closes.extend([p0 * 1.005, p0 * 1.012, p0 * 0.997, p0 * 0.988, p0 * 0.994, p0 * 1.003, p0 * 1.011, p0 * 1.015])
    while len(closes) < 128:
        closes.append(closes[-1] * 1.0005)

    rows = []
    t0 = datetime(2026, 12, 5, 9, 5, 0)
    for i, c in enumerate(closes):
        rows.append({
            "time": (t0 + timedelta(seconds=10 * i)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": round(c * 0.998, 2),
            "high": round(c * 1.004, 2),
            "low": round(c * 0.996, 2),
            "close": round(c, 2),
            "volume": 5000,
        })

    df_tmp = pd.DataFrame(rows)
    ind = calculate_120t_tema_indicators(df_tmp)
    gijun_v = float(ind["theme_gijun"].dropna().iloc[-1]) if not ind["theme_gijun"].dropna().empty else entry_price * 0.995
    seryek_v = float(ind["theme_seryek"].dropna().iloc[-1]) if not ind["theme_seryek"].dropna().empty else gijun_v
    support = max(gijun_v, seryek_v) if max(gijun_v, seryek_v) > 0 else entry_price * 0.995

    # 직전 봉(-2): 지지선 터치 눌림
    rows.append({
        "time": (t0 + timedelta(seconds=10 * len(rows))).strftime("%Y-%m-%d %H:%M:%S"),
        "open": round(support * 1.006, 2),
        "high": round(support * 1.007, 2),
        "low": round(support * 0.997, 2),
        "close": round(support * 1.004, 2),
        "volume": 6000,
    })
    # 현재 봉(-1): 지지선 터치 후 직전 종가·시가 돌파 양봉 반등 (TEMA60 우상향 유지)
    close_fin = round(support * 1.008, 2)
    rows.append({
        "time": (t0 + timedelta(seconds=10 * len(rows))).strftime("%Y-%m-%d %H:%M:%S"),
        "open": round(support * 1.001, 2),
        "high": round(close_fin * 1.002, 2),
        "low": round(support * 0.999, 2),
        "close": close_fin,
        "volume": 9000,
    })
    return pd.DataFrame(rows)


def _make_120t_wma60_reversal_df() -> pd.DataFrame:
    """WMA60이 상승하다가 마지막 2봉에서 고점 하락반전(prev_slope >= +0.001% -> last_slope < -0.002%)하는 120틱 봉."""
    closes = [10000.0] * 60 + [10000.0 + 18.0 * i for i in range(60)]
    # 최근 급락하여 WMA60 기울기를 상승에서 하락으로 반전시킴
    closes.extend([10800.0, 10500.0, 10100.0, 9700.0, 9300.0, 8900.0])
    # 직전 봉과 현재 봉 기울기 조건이 정확히 충족되는지 확인·보정
    s = pd.Series(closes, dtype=float)
    weights = np.arange(1, 61, dtype=float)
    w60 = s.rolling(60).apply(lambda p: np.dot(p, weights) / weights.sum(), raw=True)
    pct_slope = (w60.diff() / w60.shift(1)) * 100.0
    # 상승 -> 하락 전환 인덱스 찾기
    turn_idx = None
    for i in range(62, len(pct_slope)):
        if pct_slope.iloc[i - 1] >= 0.001 and pct_slope.iloc[i] < -0.002:
            turn_idx = i
            break
    if turn_idx is not None:
        closes = closes[: turn_idx + 1]
    t0 = datetime(2026, 12, 5, 9, 10, 0)
    return pd.DataFrame([
        {
            "time": (t0 + timedelta(seconds=5 * i)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": round(c * 1.002, 2),
            "high": round(c * 1.004, 2),
            "low": round(c * 0.996, 2),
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

            bot = self._new_bot(tmp)

            # 일봉 봇 보유 및 매수 예정 종목 무조건 제외
            self.assertFalse(bot.on_condition_insert("005930", "Traiding", price_hint=70000.0, name_hint="삼성전자"))
            self.assertFalse(bot.on_condition_insert("247540", "Traiding", price_hint=150000.0, name_hint="에코프로비엠"))
            self.assertFalse(bot.on_condition_insert("000660", "Traiding", price_hint=200000.0, name_hint="SK하이닉스"))

            # ETF / 우선주 / 1,000원 미만 / 1호가 > 0.20% 제외
            self.assertFalse(bot.on_condition_insert("069500", "Traiding", price_hint=40000.0, name_hint="KODEX 200"))
            self.assertFalse(bot.on_condition_insert("005935", "Traiding", price_hint=60000.0, name_hint="삼성전자우"))
            self.assertFalse(bot.on_condition_insert("300010", "Traiding", price_hint=900.0, name_hint="동전주"))
            self.assertGreater(calc_tick_pct(21000.0), 0.20)
            self.assertFalse(bot.on_condition_insert("300020", "Traiding", price_hint=21000.0, name_hint="고호가주"))

            # 정상 주도주(1호가 <= 0.20%) 편입 및 이탈 처리
            self.assertLessEqual(calc_tick_pct(10500.0), 0.20)
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=10500.0, name_hint="한미반도체"))
            self.assertTrue(bot.condition_picks["042700"]["active"])

            bot.on_condition_delete("042700", "Traiding")
            self.assertFalse(bot.condition_picks["042700"]["active"])

    def test_02_triple_filter_entry_golden_time_and_budget_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI(orderable_cash=10_000_000.0)
            df_120t = _make_120t_gijun_pullback_df(entry_price=10500.0)
            fin_px = float(df_120t["close"].iloc[-1])
            api.prices["042700"] = fin_px
            api.daily_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 0.94, final_price=fin_px, freq="1D")
            api.m2_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 0.95, final_price=fin_px, freq="2min")
            api.m1_dfs["042700"] = _make_gate_above_df(n=40, gate_base=fin_px * 0.99, final_price=fin_px, freq="1min")
            api.t120_dfs["042700"] = df_120t

            bot = self._new_bot(tmp, api=api, budget_cap=1_000_000.0)
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))

            now_gold = datetime(2026, 12, 5, 9, 35, 0)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=now_gold, n_ticks=32)

            # 09:02:59 및 10:31:00 골든타임 외 진입 차단
            early_res = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, api.m2_dfs["042700"], api.daily_dfs["042700"], api.m1_dfs["042700"],
                now_dt=datetime(2026, 12, 5, 9, 2, 59), now_ts=now_gold.timestamp(),
            )
            self.assertFalse(early_res["should_buy"])

            late_res = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, api.m2_dfs["042700"], api.daily_dfs["042700"], api.m1_dfs["042700"],
                now_dt=datetime(2026, 12, 5, 10, 31, 0), now_ts=now_gold.timestamp(),
            )
            self.assertFalse(late_res["should_buy"])

            # 09:35:00 골든타임 run_cycle 진입 확인 (예산: min(100만, 1000만*20%) = 100만 -> 95주)
            cyc = bot.run_cycle(now_dt=now_gold, now_ts=now_gold.timestamp())
            self.assertEqual(cyc["status"], "ENTERED")
            pos = cyc["position"]
            self.assertEqual(pos["code"], "042700")
            self.assertEqual(pos["qty"], int(1_000_000.0 // fin_px))
            self.assertEqual(len(api.buy_calls), 0)  # 기본값 --dry-run 검증

            # 가용현금 300만원(20%=60만원 < 100만원)일 때는 60만원으로 축소 검증
            api.orderable_cash = 3_000_000.0
            budget2, _ = bot.compute_entry_budget()
            self.assertEqual(budget2, 600_000.0)

    def test_03_partial_tp_1_5pct_bep_0_3pct_and_wma60_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            # 계좌에 타 전략 물량 포함 50주가 있어도 자체 체결 수량(10주) 한도 내에서만 매도해야 함
            api.holdings = {"042700": {"qty": 50, "current_price": 10150.0}}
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
                "max_price": 10000.0,
                "max_profit_pct": 0.0,
                "half_sold": False,
                "bep_armed": False,
                "bep_floor_pct": 0.3,
                "partial_realized_won": 0.0,
            }

            # +1.5% 도달 -> 50% 반분할 매도 주문 전송 직후 PENDING 유지(즉시 half_sold=True 금지)
            r1_pending = bot.evaluate_position_exit(
                current_price=10150.0,
                now_dt=t0 + timedelta(seconds=60),
                now_ts=t0.timestamp() + 60.0,
                holdings=api.holdings,
            )
            self.assertIsNotNone(r1_pending)
            self.assertTrue(r1_pending["pending"])
            self.assertEqual(r1_pending["exit_state"], "PARTIAL_CLOSING_PENDING")
            self.assertEqual(r1_pending["qty"], 5)
            self.assertFalse(bot.state["position"]["half_sold"])
            self.assertEqual(bot.state["position"]["qty"], 10)
            self.assertEqual(len(api.sell_calls), 1)

            # 체결 전 1초 뒤 재호출 시 중복 매도 차단
            r1_dup = bot.evaluate_position_exit(
                current_price=10155.0,
                now_dt=t0 + timedelta(seconds=61),
                now_ts=t0.timestamp() + 61.0,
                holdings=api.holdings,
            )
            self.assertTrue(r1_dup["pending"])
            self.assertEqual(len(api.sell_calls), 1)

            # 체결 내역 + 잔고 감소(50->45) 확인 후 반분할 및 +0.3% BEP 확정
            api.holdings["042700"]["qty"] = 45
            api.filled_orders = [{"order_no": "ORD_SELL_1", "code": "042700", "filled_qty": 5, "filled_price": 10150.0}]
            r1 = bot.evaluate_position_exit(
                current_price=10150.0,
                now_dt=t0 + timedelta(seconds=62),
                now_ts=t0.timestamp() + 62.0,
                holdings=api.holdings,
            )
            self.assertIsNotNone(r1)
            self.assertFalse(r1["pending"])
            self.assertEqual(r1["exit_type"], "PARTIAL_TP_1_5PCT")
            self.assertEqual(r1["qty"], 5)
            self.assertTrue(bot.state["position"]["half_sold"])
            self.assertTrue(bot.state["position"]["bep_armed"])
            self.assertEqual(bot.state["position"]["qty"], 5)
            self.assertEqual(bot.state["position"]["exit_state"], "OPEN_AFTER_PARTIAL")

            # +0.25% 하락 -> +0.3% BEP 매도 주문 전송 직후 CLOSING_PENDING(즉시 position=None 금지)
            r2_pending = bot.evaluate_position_exit(
                current_price=10025.0,
                now_dt=t0 + timedelta(seconds=120),
                now_ts=t0.timestamp() + 120.0,
                holdings=api.holdings,
            )
            self.assertTrue(r2_pending["pending"])
            self.assertEqual(r2_pending["exit_state"], "CLOSING_PENDING")
            self.assertIsNotNone(bot.state["position"])

            # 체결 확정(45->40) 후 최종 포지션 종료
            api.holdings["042700"]["qty"] = 40
            api.filled_orders.append({"order_no": "ORD_SELL_2", "code": "042700", "filled_qty": 5, "filled_price": 10025.0})
            r2 = bot.evaluate_position_exit(
                current_price=10025.0,
                now_dt=t0 + timedelta(seconds=121),
                now_ts=t0.timestamp() + 121.0,
                holdings=api.holdings,
            )
            self.assertIsNotNone(r2)
            self.assertFalse(r2["pending"])
            self.assertEqual(r2["exit_type"], "TAKE_PROFIT_BEP_0_3PCT")
            self.assertEqual(r2["qty"], 5)
            self.assertIsNone(bot.state["position"])
            self.assertEqual(bot.state["consecutive_losses"], 0)
            self.assertEqual(api.sell_calls, [("042700", 5, 10150, "03"), ("042700", 5, 10025, "03")])

            # Subcase: --dry-run에서는 기존 즉시 체결 유지 + 반분할 후 +0.3% BEP 위 120틱 WMA60 반전 청산
            bot2 = self._new_bot(tmp, api=_DummyAPI(), dry_run=True)
            bot2.state["position"] = {
                "code": "042700",
                "name": "한미반도체",
                "qty": 5,
                "orig_qty": 10,
                "entry_price": 10000.0,
                "entry_notional": 100000.0,
                "entry_time": t0.timestamp(),
                "max_price": 10200.0,
                "max_profit_pct": 2.0,
                "half_sold": True,
                "bep_armed": True,
                "bep_floor_pct": 0.3,
                "partial_realized_won": 750.0,
            }
            df_rev = _make_120t_wma60_reversal_df()
            r_wma = bot2.evaluate_position_exit(
                current_price=10090.0,  # +0.9% (> BEP +0.3%)
                df_120t=df_rev,
                now_dt=t0 + timedelta(seconds=200),
                now_ts=t0.timestamp() + 200.0,
            )
            self.assertIsNotNone(r_wma)
            self.assertFalse(r_wma["pending"])
            self.assertEqual(r_wma["exit_type"], "WMA60_REVERSAL_OR_DC")
            self.assertIsNone(bot2.state["position"])

    def test_04_hard_sl_1pct_4min_timecut_and_1515_force_eod(self):
        with tempfile.TemporaryDirectory() as tmp:
            t0 = datetime(2026, 12, 5, 9, 45, 0)

            # 4A: -1.0% 칼손절
            bot_sl = self._new_bot(tmp)
            bot_sl.state["position"] = {
                "code": "042700", "name": "A", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t0.timestamp(),
                "max_price": 10000.0, "max_profit_pct": 0.0, "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
            }
            r_sl = bot_sl.evaluate_position_exit(current_price=9900.0, now_dt=t0 + timedelta(seconds=20), now_ts=t0.timestamp() + 20.0)
            self.assertEqual(r_sl["exit_type"], "STOP_LOSS_HARD_1PCT")
            self.assertIsNone(bot_sl.state["position"])

            # 4B: 240초(4분) 타임컷 (+0.5% 미도달 탈출 / 도달 시 홀딩)
            bot_tc = self._new_bot(tmp)
            bot_tc.state["position"] = {
                "code": "042700", "name": "A", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t0.timestamp(),
                "max_price": 10030.0, "max_profit_pct": 0.3, "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
            }
            # 239초 경과 +0.3% -> 대기
            self.assertIsNone(bot_tc.evaluate_position_exit(current_price=10030.0, now_dt=t0 + timedelta(seconds=239), now_ts=t0.timestamp() + 239.0))
            # 240초 경과 +0.6% -> 통과(홀딩)
            self.assertIsNone(bot_tc.evaluate_position_exit(current_price=10060.0, now_dt=t0 + timedelta(seconds=240), now_ts=t0.timestamp() + 240.0))
            # 241초 경과 +0.4% (< +0.5%) -> 타임컷 청산
            r_tc = bot_tc.evaluate_position_exit(current_price=10040.0, now_dt=t0 + timedelta(seconds=241), now_ts=t0.timestamp() + 241.0)
            self.assertEqual(r_tc["exit_type"], "TIME_CUT_240S")

            # 4C: 15:15 오버나잇 금지 전량 강제 청산
            bot_eod = self._new_bot(tmp)
            bot_eod.state["position"] = {
                "code": "042700", "name": "A", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": t0.timestamp(),
                "max_price": 10050.0, "max_profit_pct": 0.5, "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
            }
            t_1515 = datetime(2026, 12, 5, 15, 15, 0)
            r_eod = bot_eod.evaluate_position_exit(current_price=10030.0, now_dt=t_1515, now_ts=t_1515.timestamp())
            self.assertEqual(r_eod["exit_type"], "FORCE_EOD_1515")
            self.assertIsNone(bot_eod.state["position"])

    def test_05_3_consec_losses_and_daily_2pct_circuit_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            t0 = datetime(2026, 12, 5, 9, 30, 0)

            # 5A: 3연속 손절 시(누적 -1.5% > -2.0%) 서킷 브레이커 발동
            bot_3l = self._new_bot(tmp)
            for k in range(3):
                tk = t0 + timedelta(minutes=k * 5)
                bot_3l.state["position"] = {
                    "code": "042700", "name": "A", "qty": 10, "orig_qty": 10,
                    "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": tk.timestamp(),
                    "max_price": 10000.0, "max_profit_pct": 0.0, "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
                }
                res = bot_3l.evaluate_position_exit(
                    current_price=9950.0,  # -0.5% 4분 타임컷 손절
                    now_dt=tk + timedelta(seconds=245),
                    now_ts=tk.timestamp() + 245.0,
                )
                self.assertEqual(res["exit_type"], "TIME_CUT_240S")

            self.assertEqual(bot_3l.state["consecutive_losses"], 3)
            self.assertTrue(bot_3l.state["circuit_breaker_triggered"])
            self.assertTrue(bot_3l.should_stop)
            cyc = bot_3l.run_cycle(now_dt=t0 + timedelta(minutes=20))
            self.assertEqual(cyc["status"], "CIRCUIT_BREAKER")

            # 5B: 당일 누적 손실 -2.0% 도달 (2회 * -1.0%) 서킷 브레이커 발동 (독립 상태 파일)
            with tempfile.TemporaryDirectory() as tmp2:
                bot_2p = self._new_bot(tmp2)
                for k in range(2):
                    tk = t0 + timedelta(minutes=k * 5)
                    bot_2p.state["position"] = {
                        "code": "042700", "name": "A", "qty": 10, "orig_qty": 10,
                        "entry_price": 10000.0, "entry_notional": 100000.0, "entry_time": tk.timestamp(),
                        "max_price": 10000.0, "max_profit_pct": 0.0, "half_sold": False, "bep_armed": False, "partial_realized_won": 0.0,
                    }
                    bot_2p.evaluate_position_exit(
                        current_price=9900.0,
                        now_dt=tk + timedelta(seconds=30),
                        now_ts=tk.timestamp() + 30.0,
                    )
                self.assertEqual(bot_2p.state["daily_realized_pnl_pct"], -2.0)
                self.assertTrue(bot_2p.state["circuit_breaker_triggered"])
                self.assertTrue(bot_2p.should_stop)

    def test_06_tick_recorder_0B_0D_120t_bar_and_trade_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            bot = self._new_bot(tmp, api=api)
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

            # Dry-Run 거래 로그 jsonl 기록 확인
            bot._enter_position({"code": "042700", "name": "한미반도체", "price": 10500.0, "reason": "TEST"}, now_dt=dt_base, now_ts=dt_base.timestamp())
            bot.evaluate_position_exit(current_price=10390.0, now_dt=dt_base + timedelta(seconds=10), now_ts=dt_base.timestamp() + 10.0)
            log_jsonl = os.path.join(tmp, "logs", "scalp_120t_20261205.jsonl")
            self.assertTrue(os.path.exists(log_jsonl))
            with open(log_jsonl, "r", encoding="utf-8") as fp:
                events = [json.loads(line) for line in fp if line.strip()]
            self.assertEqual([e["event"] for e in events], ["BUY", "SELL"])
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

    def test_09_live_pending_sell_timeout_requery_and_breaker_cancel_open_orders(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            api.holdings = {"042700": {"qty": 10, "current_price": 9890.0}}
            api.prices["042700"] = 9890.0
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
                "half_sold": False,
                "bep_armed": False,
                "partial_realized_won": 0.0,
            }

            # 1) -1.0% 손절 주문 전송 -> CLOSING_PENDING 진입 (즉시 position=None 금지)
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

            # 4) 재주문 후 체결내역 없이 5초 타임아웃 도달 + 잔고 재조회로 0주 확인 -> 청산 확정 + 서킷 브레이커 미체결 취소 검증
            with open(os.path.join(tmp, "daily_5lines_state.json"), "w", encoding="utf-8") as fp:
                json.dump({"bucket_a": {"positions": [{"code": "005930", "qty": 1}]}, "bucket_b": {"positions": []}}, fp)

            bot.state["consecutive_losses"] = 2
            bot._save_state()
            api.filled_orders = []  # 체결내역 응답 없이 잔고 delta로만 확인되는 케이스 검증
            cyc_resend = bot.run_cycle(now_dt=t0 + timedelta(seconds=16.5), now_ts=t0.timestamp() + 16.5)
            self.assertEqual(cyc_resend["status"], "PENDING_EXIT")
            self.assertEqual(len(api.sell_calls), 2)

            # 브로커 측에서는 실제로 체결되어 잔고가 0주가 됐으나, 일봉봇(005930) + 타 미체결(123456)이 남아있는 상황
            api.holdings["042700"]["qty"] = 0
            api.unfilled_orders = [
                {"order_no": "DAILY5_ORD_99", "stock_code": "005930", "side": "매수", "unfilled_qty": 2},
                {"order_no": "SCALP_EXTRA_77", "stock_code": "123456", "side": "매수", "unfilled_qty": 5},
            ]
            # 타임아웃 시점(16.5 + 5.2 = 21.7s)에 잔고 강제 재조회로 0주 확인 + 3연속 손절 서킷 브레이커 발동
            holdings_calls_before_to = api.holdings_calls
            cyc_confirm = bot.run_cycle(now_dt=t0 + timedelta(seconds=21.7), now_ts=t0.timestamp() + 21.7)
            self.assertGreater(api.holdings_calls, holdings_calls_before_to)
            self.assertEqual(cyc_confirm["status"], "POSITION_EXITED")
            self.assertIsNone(bot.state["position"])
            self.assertTrue(bot.state["circuit_breaker_triggered"])
            self.assertTrue(bot.should_stop)
            # 서킷 브레이커 should_stop=True 직전 미체결 취소: 123456은 취소, daily_5lines(005930)는 보존
            canceled_pairs = [(c[0], c[1], c[2]) for c in api.cancel_calls]
            self.assertIn(("SCALP_EXTRA_77", "123456", 5), canceled_pairs)
            self.assertNotIn("005930", [c[1] for c in api.cancel_calls])

    def test_10_pivot_target_extraction_and_breakout_fail_full_sell(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 10A: 진입가 대비 +0.8% ~ +4.0% 구간 내 가장 가까운 상단 변곡기준선 선택 및 폴백
            df_with_lines = pd.DataFrame([
                {"close": 10000.0, "gijun_line": 10030.0, "gate_line": 10550.0},  # +0.3%, +5.5% (모두 구간 외)
                {"close": 10000.0, "gijun_line": 10030.0, "gate_line": 10290.0},  # +2.9%만 구간 내
            ])
            df_2m_lines = pd.DataFrame([
                {"close": 10000.0, "gijun_line": 10140.0, "gate_line": 10450.0},  # +1.4% (더 가까움), +4.5% (구간 외)
            ])
            lvl, src = Scalp120tBot.extract_target_pivot_line(10000.0, df_120t=df_with_lines, df_2m=df_2m_lines)
            self.assertEqual(lvl, 10140.0)
            self.assertIn("2m:gijun_line", src)

            lvl_none, _ = Scalp120tBot.extract_target_pivot_line(
                10000.0,
                df_120t=pd.DataFrame([{"close": 10000.0, "gijun_line": 10050.0, "gate_line": 10450.0}]),
            )
            self.assertIsNone(lvl_none)

            # 10B: --live 모드에서 target_pivot_line 돌파 시도(PIVOT_TESTING) -> 고점 대비 -0.5% 반락 시 EXIT_PIVOT_BREAKOUT_FAIL 전량 PENDING 매도
            api_live = _DummyAPI()
            bot_fail1 = self._new_bot(tmp, api=api_live, dry_run=False)
            t0 = datetime(2026, 12, 5, 9, 40, 0)
            pos = bot_fail1._enter_position(
                {
                    "code": "042700",
                    "name": "한미반도체",
                    "price": 10000.0,
                    "trigger": "TEST",
                    "target_pivot_line": 10200.0,
                    "target_pivot_source": "2m:gijun_line",
                },
                now_dt=t0,
                now_ts=t0.timestamp(),
            )
            api_live.holdings = {"042700": {"qty": pos["qty"], "current_price": 10000.0}}
            self.assertEqual(pos["target_pivot_line"], 10200.0)
            self.assertEqual(pos["pivot_state"], "IDLE")

            # 아직 10200 * 0.998 (=10179.6) 미도달 -> IDLE 유지
            self.assertIsNone(bot_fail1.evaluate_position_exit(
                current_price=10170.0, now_dt=t0 + timedelta(seconds=10), now_ts=t0.timestamp() + 10.0, holdings=api_live.holdings
            ))
            self.assertEqual(bot_fail1.state["position"]["pivot_state"], "IDLE")

            # 10185 도달 -> PIVOT_TESTING 시작 후 10195 고점 갱신
            self.assertIsNone(bot_fail1.evaluate_position_exit(
                current_price=10185.0, now_dt=t0 + timedelta(seconds=20), now_ts=t0.timestamp() + 20.0, holdings=api_live.holdings
            ))
            self.assertEqual(bot_fail1.state["position"]["pivot_state"], "PIVOT_TESTING")
            self.assertEqual(bot_fail1.state["position"]["pivot_test_started_at"], t0.timestamp() + 20.0)
            self.assertEqual(bot_fail1.state["position"]["pivot_test_high"], 10185.0)

            self.assertIsNone(bot_fail1.evaluate_position_exit(
                current_price=10195.0, now_dt=t0 + timedelta(seconds=25), now_ts=t0.timestamp() + 25.0, holdings=api_live.holdings
            ))
            self.assertEqual(bot_fail1.state["position"]["pivot_test_high"], 10195.0)

            # 10140 하락 (< 10200 AND 10195 대비 -0.54%) -> EXIT_PIVOT_BREAKOUT_FAIL 전량 PENDING 주문
            qty_all = pos["qty"]
            res_pending = bot_fail1.evaluate_position_exit(
                current_price=10140.0, now_dt=t0 + timedelta(seconds=30), now_ts=t0.timestamp() + 30.0, holdings=api_live.holdings
            )
            self.assertIsNotNone(res_pending)
            self.assertTrue(res_pending["pending"])
            self.assertEqual(res_pending["exit_type"], "EXIT_PIVOT_BREAKOUT_FAIL")
            self.assertEqual(res_pending["qty"], qty_all)
            self.assertFalse(res_pending["partial"])
            self.assertEqual(api_live.sell_calls, [("042700", qty_all, 10140, "03")])

            # 실체결 반영 확인 후 포지션 종료
            api_live.holdings["042700"]["qty"] = 0
            api_live.filled_orders = [{"order_no": "ORD_SELL_1", "code": "042700", "filled_qty": qty_all, "filled_price": 10140.0}]
            res_done = bot_fail1.evaluate_position_exit(
                current_price=10140.0, now_dt=t0 + timedelta(seconds=31), now_ts=t0.timestamp() + 31.0, holdings=api_live.holdings
            )
            self.assertIsNotNone(res_done)
            self.assertFalse(res_done["pending"])
            self.assertEqual(res_done["exit_type"], "EXIT_PIVOT_BREAKOUT_FAIL")
            self.assertIsNone(bot_fail1.state["position"])

            # 10C: PIVOT_TESTING 시작 후 60초 경과 미돌파 시 EXIT_PIVOT_BREAKOUT_FAIL 전량 청산
            with tempfile.TemporaryDirectory() as tmp2:
                bot_to = self._new_bot(tmp2, api=_DummyAPI(), dry_run=True)
                bot_to._enter_position(
                    {"code": "042700", "name": "한미반도체", "price": 10000.0, "target_pivot_line": 10200.0},
                    now_dt=t0,
                    now_ts=t0.timestamp(),
                )
                self.assertIsNone(bot_to.evaluate_position_exit(
                    current_price=10185.0, now_dt=t0 + timedelta(seconds=10), now_ts=t0.timestamp() + 10.0
                ))
                # 59초 경과 시 유지
                self.assertIsNone(bot_to.evaluate_position_exit(
                    current_price=10170.0, now_dt=t0 + timedelta(seconds=69), now_ts=t0.timestamp() + 69.0
                ))
                # 60초 경과 + target_pivot_line 미돌파(<= 10200) -> EXIT_PIVOT_BREAKOUT_FAIL 전량 매도
                r_to = bot_to.evaluate_position_exit(
                    current_price=10170.0, now_dt=t0 + timedelta(seconds=70), now_ts=t0.timestamp() + 70.0
                )
                self.assertIsNotNone(r_to)
                self.assertEqual(r_to["exit_type"], "EXIT_PIVOT_BREAKOUT_FAIL")
                self.assertFalse(r_to["partial"])
                self.assertIsNone(bot_to.state["position"])

            # 10D: target_pivot_line 설정 상태에서도 -1.0% 칼손절 및 240초 타임컷 정상 유지
            with tempfile.TemporaryDirectory() as tmp3:
                bot_keep = self._new_bot(tmp3, api=_DummyAPI(), dry_run=True)
                bot_keep._enter_position(
                    {"code": "042700", "name": "A", "price": 10000.0, "target_pivot_line": 10200.0},
                    now_dt=t0,
                    now_ts=t0.timestamp(),
                )
                r_tc = bot_keep.evaluate_position_exit(
                    current_price=10030.0, now_dt=t0 + timedelta(seconds=241), now_ts=t0.timestamp() + 241.0
                )
                self.assertEqual(r_tc["exit_type"], "TIME_CUT_240S")

                bot_keep._enter_position(
                    {"code": "042700", "name": "A", "price": 10000.0, "target_pivot_line": 10200.0},
                    now_dt=t0,
                    now_ts=t0.timestamp(),
                )
                r_sl = bot_keep.evaluate_position_exit(
                    current_price=9900.0, now_dt=t0 + timedelta(seconds=15), now_ts=t0.timestamp() + 15.0
                )
                self.assertEqual(r_sl["exit_type"], "STOP_LOSS_HARD_1PCT")

    def test_11_pivot_breakout_settled_support_loss_and_wma60_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            t0 = datetime(2026, 12, 5, 9, 45, 0)
            bot = self._new_bot(tmp, api=_DummyAPI(), dry_run=True)
            bot._enter_position(
                {"code": "042700", "name": "한미반도체", "price": 10000.0, "target_pivot_line": 10200.0},
                now_dt=t0,
                now_ts=t0.timestamp(),
            )
            qty0 = bot.state["position"]["qty"]

            # 1) 실시간 틱 119개(< 120틱 미완성 봉)로 10240 도달: PIVOT_TESTING만 시작되고 PIVOT_BROKEN 미전환
            for i in range(119):
                px_i = 10190.0 if i == 0 else 10240.0
                dt_i = t0 + timedelta(seconds=5 + i * 0.1)
                bot.on_real_tick(
                    {"code": "042700", "exchange": "KRX", "price": px_i, "qty": 10, "time": dt_i.strftime("%H%M%S")},
                    now_dt=dt_i,
                    now_ts=dt_i.timestamp(),
                )
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10240.0, now_dt=t0 + timedelta(seconds=20), now_ts=t0.timestamp() + 20.0
            ))
            self.assertEqual(bot.state["position"]["pivot_state"], "PIVOT_TESTING")

            # 2) 120번째 틱으로 120틱 완성봉 종가 10235 (>= 10200 * 1.003 = 10230.6) 확정 -> PIVOT_BROKEN 안착 & 홀딩
            dt_120 = t0 + timedelta(seconds=25)
            bot.on_real_tick(
                {"code": "042700", "exchange": "KRX", "price": 10235.0, "qty": 10, "time": dt_120.strftime("%H%M%S")},
                now_dt=dt_120,
                now_ts=dt_120.timestamp(),
            )
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10235.0, now_dt=dt_120, now_ts=dt_120.timestamp()
            ))
            self.assertEqual(bot.state["position"]["pivot_state"], "PIVOT_BROKEN")

            # 3) 안착 후 10185(>= 10200*0.998 = 10179.6)까지는 홀딩 유지, 10175 이탈 시 전량 시장가 청산
            self.assertIsNone(bot.evaluate_position_exit(
                current_price=10185.0, now_dt=t0 + timedelta(seconds=40), now_ts=t0.timestamp() + 40.0
            ))
            r_sup = bot.evaluate_position_exit(
                current_price=10175.0, now_dt=t0 + timedelta(seconds=45), now_ts=t0.timestamp() + 45.0
            )
            self.assertIsNotNone(r_sup)
            self.assertEqual(r_sup["exit_type"], "EXIT_PIVOT_SUPPORT_LOSS")
            self.assertEqual(r_sup["qty"], qty0)
            self.assertFalse(r_sup["partial"])
            self.assertIsNone(bot.state["position"])

            # 11B: PIVOT_BROKEN 안착 후 기준선*0.998 위에서 120틱 WMA60 반전 시 전량 시장가 청산
            with tempfile.TemporaryDirectory() as tmp2:
                bot2 = self._new_bot(tmp2, api=_DummyAPI(), dry_run=True)
                bot2._enter_position(
                    {"code": "042700", "name": "한미반도체", "price": 10000.0, "target_pivot_line": 10100.0},
                    now_dt=t0,
                    now_ts=t0.timestamp(),
                )
                bot2.state["position"]["pivot_state"] = "PIVOT_BROKEN"
                bot2.state["position"]["max_profit_pct"] = 2.0
                df_rev = _make_120t_wma60_reversal_df()
                qty2 = bot2.state["position"]["qty"]
                r_wma = bot2.evaluate_position_exit(
                    current_price=10150.0,  # >= 10100 * 0.998 (=10079.8) 지지선 위
                    df_120t=df_rev,
                    now_dt=t0 + timedelta(seconds=120),
                    now_ts=t0.timestamp() + 120.0,
                )
                self.assertIsNotNone(r_wma)
                self.assertEqual(r_wma["exit_type"], "WMA60_REVERSAL_OR_DC")
                self.assertEqual(r_wma["qty"], qty2)
                self.assertFalse(r_wma["partial"])
                self.assertIsNone(bot2.state["position"])

    def test_12_market_index_filter_pinning_isolation_and_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            api.markets = {"300100": "KOSPI", "042700": "KOSDAQ"}
            df_120t = _make_120t_gijun_pullback_df(entry_price=10500.0)
            fin_px = float(df_120t["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 0.94, final_price=fin_px, freq="1D")
            df_2m = _make_gate_above_df(n=40, gate_base=fin_px * 0.95, final_price=fin_px, freq="2min")
            df_1m = _make_gate_above_df(n=40, gate_base=fin_px * 0.99, final_price=fin_px, freq="1min")

            bot = self._new_bot(tmp, api=api, dry_run=True)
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

            # 3) 233740 최근 3분(180초) 변동률 <= -0.5% 급락 시 코스닥(042700) 및 미확인(999999) 진입 차단
            t_plunge = t_gold + timedelta(seconds=10)
            bot.on_real_tick(
                {"code": "233740", "price": 9940.0, "qty": 500, "time": t_plunge.strftime("%H%M%S")},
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
            self.assertIn("3분 -0.5% 급락", res_kq_drop["reason"])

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
                bot_bear = self._new_bot(tmp2, api=api, dry_run=True)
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
            df_120t = _make_120t_gijun_pullback_df(entry_price=10500.0)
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

            bot = self._new_bot(tmp, api=api, dry_run=True)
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
        # 1) 순수 함수 is_overheated_entry 3가지 과열 조건 및 정상 구간 검증
        ok_n, msg_n = is_overheated_entry(10150.0, vwap=10000.0, ma60_120t=10000.0, recent_5m_low=9900.0)
        self.assertFalse(ok_n)
        self.assertEqual(msg_n, "정상 구간")

        ov_vwap, msg_vwap = is_overheated_entry(10260.0, vwap=10000.0, ma60_120t=10100.0, recent_5m_low=9900.0)
        self.assertTrue(ov_vwap)
        self.assertIn("VWAP 과열 이격", msg_vwap)

        ov_ma60, msg_ma60 = is_overheated_entry(10210.0, vwap=10100.0, ma60_120t=10000.0, recent_5m_low=9900.0)
        self.assertTrue(ov_ma60)
        self.assertIn("120틱 60이평 과열 이격", msg_ma60)

        ov_5m, msg_5m = is_overheated_entry(10510.0, vwap=10300.0, ma60_120t=10350.0, recent_5m_low=10000.0)
        self.assertTrue(ov_5m)
        self.assertIn("단기 5분 수직급등 피로", msg_5m)

        # 2) evaluate_entry_candidate 연동 검증 (각 과열 사례 차단 & 정상 구간 진입 허용)
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            df_120t = _make_120t_gijun_pullback_df(entry_price=10500.0)
            fin_px = float(df_120t["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 0.94, final_price=fin_px, freq="1D")
            df_2m = _make_gate_above_df(n=40, gate_base=fin_px * 0.95, final_price=fin_px, freq="2min")

            bot = self._new_bot(tmp, api=api, dry_run=True)
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))
            t_gold = datetime(2026, 12, 5, 9, 40, 0)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_gold, n_ticks=32)

            # (a) 1분봉 당일 VWAP 대비 +3.0% 이격 -> OVERHEAT_BLOCK: VWAP 과열 이격
            times_1m = pd.date_range("2026-12-05 09:00:00", periods=40, freq="1min")
            vwap_low = round(fin_px / 1.03, 2)
            df_1m_vwap = pd.DataFrame({
                "open": [vwap_low] * 35 + [vwap_low * 1.01] * 5,
                "high": [vwap_low * 1.005] * 35 + [fin_px] * 5,
                "low": [vwap_low * 0.998] * 40,
                "close": [vwap_low] * 39 + [fin_px],
                "volume": [10000] * 39 + [100],
            }, index=times_1m)
            with self.assertLogs(logger="Scalp120tBot", level="INFO") as cm_v:
                r_v = bot.evaluate_entry_candidate(
                    "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m_vwap,
                    now_dt=t_gold, now_ts=t_gold.timestamp(),
                )
            self.assertFalse(r_v["should_buy"])
            self.assertIn("OVERHEAT_BLOCK", r_v["reason"])
            self.assertIn("VWAP 과열 이격", r_v["reason"])
            self.assertTrue(any("OVERHEAT_BLOCK" in ln for ln in cm_v.output))

            # (b) 120틱 WMA60 대비 +3.5% 이격 -> OVERHEAT_BLOCK: 120틱 60이평 과열 이격
            df_1m_ok = pd.DataFrame({
                "open": [fin_px * 0.99] * 40,
                "high": [fin_px * 1.002] * 40,
                "low": [fin_px * 0.985] * 40,
                "close": [fin_px * 0.99] * 39 + [fin_px],
                "volume": [5000] * 40,
            }, index=times_1m)
            df_120t_lag = df_120t.copy()
            df_120t_lag["close"] = float(fin_px / 1.035)
            df_120t_lag.iloc[-1, df_120t_lag.columns.get_loc("close")] = fin_px
            t_b = t_gold + timedelta(seconds=20)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_b, n_ticks=32)
            r_m = bot.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t_lag, df_2m, df_daily, df_1m_ok,
                now_dt=t_b, now_ts=t_b.timestamp(),
            )
            self.assertFalse(r_m["should_buy"])
            self.assertIn("OVERHEAT_BLOCK", r_m["reason"])
            self.assertIn("120틱 60이평 과열 이격", r_m["reason"])

            # (c) 최근 5분 저점 대비 +5.5% 급등 -> OVERHEAT_BLOCK: 단기 5분 수직급등 피로
            df_1m_5m = df_1m_ok.copy()
            df_1m_5m.iloc[-2, df_1m_5m.columns.get_loc("low")] = round(fin_px / 1.055, 2)
            t_c = t_gold + timedelta(seconds=40)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_c, n_ticks=32)
            r_5m = bot.evaluate_entry_candidate(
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
        # 1) 봉 수 부족 (< 120봉) 차단
        ok_n, msg_n = check_120t_entry_filter(None)
        self.assertFalse(ok_n)
        self.assertIn("120틱 봉 수 부족", msg_n)
        ok_119, msg_119 = check_120t_entry_filter(pd.DataFrame({"close": [10000.0] * 119}))
        self.assertFalse(ok_119)
        self.assertIn("119 < 120", msg_119)

        # 2) 단순60(주황선) +2.0% 초과 과열 차단
        df_sma60 = pd.DataFrame({"close": [10000.0] * 115 + [10250.0] * 4 + [10240.0]})
        ok_sma, msg_sma = check_120t_entry_filter(df_sma60)
        self.assertFalse(ok_sma)
        self.assertIn("단순60 과열", msg_sma)

        # 3) TEMA 역배열 (TEMA60 <= TEMA120) 차단
        df_rev = pd.DataFrame({"close": [10500.0] * 80 + [10200.0] * 40})
        ok_rev, msg_rev = check_120t_entry_filter(df_rev)
        self.assertFalse(ok_rev)
        self.assertIn("TEMA 역배열", msg_rev)

        # 4) TEMA60 꺾임(t60_cur <= t60_prev) 차단 및 require_tema60_rising=False 해제 확인
        df_turn = pd.DataFrame({
            "close": [10000.0] * 90 + [10300.0] * 25 + [10240.0, 10200.0, 10160.0, 10120.0, 10100.0],
        })
        ok_turn, msg_turn = check_120t_entry_filter(df_turn, require_tema60_rising=True)
        self.assertFalse(ok_turn)
        self.assertIn("TEMA60 꺾임", msg_turn)
        ok_turn_off, _ = check_120t_entry_filter(df_turn, require_tema60_rising=False)
        self.assertTrue(ok_turn_off)

        # 5) TEMA60-120 과열 이격 (+1.5% 초과) 차단
        df_spread = pd.DataFrame({"close": [10000.0] * 100 + [11100.0] * 25 + [10650.0] * 5})
        ok_sp, msg_sp = check_120t_entry_filter(df_spread, require_tema60_rising=False)
        self.assertFalse(ok_sp)
        self.assertIn("TEMA60-120 과열", msg_sp)

        # 6) 정상 통과 케이스 & 기존 매수 조건 충족 후 최종 필터 연동(차단 로그 / 매수 로그 포함) 검증
        df_120t = _make_120t_gijun_pullback_df(entry_price=10500.0)
        ok_pass, msg_pass = check_120t_entry_filter(df_120t)
        self.assertTrue(ok_pass, msg_pass)
        self.assertIn("통과(SMA60이격:", msg_pass)
        self.assertIn("TEMA이격:", msg_pass)

        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPI()
            fin_px = float(df_120t["close"].iloc[-1])
            df_daily = _make_gate_above_df(n=40, gate_base=fin_px * 0.94, final_price=fin_px, freq="1D")
            df_2m = _make_gate_above_df(n=40, gate_base=fin_px * 0.95, final_price=fin_px, freq="2min")
            times_1m = pd.date_range("2026-12-05 09:00:00", periods=40, freq="1min")
            df_1m_ok = pd.DataFrame({
                "open": [fin_px * 0.99] * 40,
                "high": [fin_px * 1.002] * 40,
                "low": [fin_px * 0.985] * 40,
                "close": [fin_px * 0.99] * 39 + [fin_px],
                "volume": [5000] * 40,
            }, index=times_1m)

            # WMA60 이격은 허용(<=3.5%), Filter1/2/3 통과 후 최종 check_120t_entry_filter에서 차단되는 케이스 검증
            bot = self._new_bot(tmp, api=api, dry_run=True, max_ma60_disp_pct=3.5)
            self.assertTrue(bot.on_condition_insert("042700", "Traiding", price_hint=fin_px, name_hint="한미반도체"))
            t_gold = datetime(2026, 12, 5, 9, 40, 0)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_gold, n_ticks=32)

            # (a) 필터 1/2/3 모두 통과 후 최종 check_120t_entry_filter에서 차단(120T_OVERHEAT_BLOCK) 검증
            bot.max_sma60_disp = 0.8
            with self.assertLogs(logger="Scalp120tBot", level="INFO") as cm_blk:
                r_blk = bot.evaluate_entry_candidate(
                    "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m_ok,
                    now_dt=t_gold, now_ts=t_gold.timestamp(),
                )
            self.assertFalse(r_blk["should_buy"])
            self.assertIn("120T_OVERHEAT_BLOCK", r_blk["reason"])
            self.assertIn("단순60 과열", r_blk["reason"])
            self.assertTrue(any("120T_OVERHEAT_BLOCK" in ln for ln in cm_blk.output))
            bot.max_sma60_disp = 2.0

            # (b) Filter1/2/3 + check_120t_entry_filter 모두 통과 시 주문 로그에 filter_msg 포함 확인
            api.prices["042700"] = fin_px
            api.daily_dfs["042700"] = df_daily
            api.m2_dfs["042700"] = df_2m
            api.m1_dfs["042700"] = df_1m_ok
            api.t120_dfs["042700"] = df_120t
            t_pass = t_gold + timedelta(seconds=20)
            _seed_strong_orderflow_and_accel(bot, "042700", price=fin_px, now_dt=t_pass, n_ticks=32)
            with self.assertLogs(logger="Scalp120tBot", level="INFO") as cm_buy:
                cyc = bot.run_cycle(now_dt=t_pass, now_ts=t_pass.timestamp())
            self.assertEqual(cyc["status"], "ENTERED")
            self.assertIn("통과(SMA60이격:", cyc["signal"]["filter_msg"])
            buy_logs = [ln for ln in cm_buy.output if "[120틱 매수]" in ln]
            self.assertTrue(buy_logs and "통과(SMA60이격:" in buy_logs[0] and "TEMA이격:" in buy_logs[0])


if __name__ == "__main__":
    unittest.main()
