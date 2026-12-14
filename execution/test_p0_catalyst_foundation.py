import asyncio
import importlib.util
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")
MOVING_AVG_PATH = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")

for _p in (PROJECT_ROOT, CURRENT_DIR, REAL_TRADING_PATH, MOVING_AVG_PATH):
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from execution.indicators import (
    calculate_daily_seryek_gijun_lines,
    calculate_theme_gate_high,
    evaluate_daily_5lines_priority,
)
from execution.scalp_120t_bot import Scalp120tBot
from MovingAveragelineTraid.execution.news_agent import RealtimeNewsAgent


def _import_ws_client_class():
    cfg_path = os.path.join(REAL_TRADING_PATH, "config.py")
    if os.path.exists(cfg_path) and "config" not in sys.modules:
        spec = importlib.util.spec_from_file_location("config", cfg_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["config"] = mod
        spec.loader.exec_module(mod)
    from websocket_client import KiwoomWebSocketClient

    return KiwoomWebSocketClient


class _DummyWSForP0:
    def __init__(self):
        self.connected = True
        self._subscribed_tick_codes = set()
        self._last_top10_sync_key = None
        self._focus_ob_code = None
        self.unreg_calls = []
        self.top10_calls = []

    def subscribe_real_tick_sync(self, codes):
        for c in (codes or []):
            self._subscribed_tick_codes.add(str(c))
        return True

    def unsubscribe_real_tick_sync(self, codes):
        lst = [str(c) for c in (codes or [])]
        self.unreg_calls.append(lst)
        for c in lst:
            self._subscribed_tick_codes.discard(c)
        return True

    def sync_top10_stream_sync(self, codes, exchange_hint="KRX"):
        self.top10_calls.append((list(codes), exchange_hint))
        self._last_top10_sync_key = (tuple(codes), exchange_hint)

    def subscribe_focus_orderbook_sync(self, code, exchange_hint="KRX"):
        self._focus_ob_code = (code, exchange_hint)


class _DummyAPIForP0:
    def __init__(self):
        self.real_client = None
        self.t120_calls = 0
        self.t120_df = pd.DataFrame()
        self.daily_dfs = {}
        self.prices = {}

    def get_account_balance(self):
        return 10_000_000.0

    def get_holdings(self):
        return {}

    def get_stock_market(self, code):
        return "KOSDAQ"

    def get_stock_name(self, code):
        return f"테스트_{code}"

    def get_current_price(self, code):
        return self.prices.get(code, 10000.0)

    def get_daily_candles(self, code):
        return self.daily_dfs.get(code, pd.DataFrame())

    def get_120t_candles(self, code):
        self.t120_calls += 1
        return self.t120_df.copy()


def _build_120t_df(n=150, base=10000.0):
    times = pd.date_range("2026-12-07 09:03:00", periods=n, freq="15s")
    closes = [base + (i * 2.0) for i in range(n)]
    return pd.DataFrame({
        "time": [t.strftime("%Y-%m-%d %H:%M:%S") for t in times],
        "open": [c - 5.0 for c in closes],
        "high": [c + 10.0 for c in closes],
        "low": [c - 10.0 for c in closes],
        "close": closes,
        "volume": [1000] * n,
    })


def _build_daily_5line_sample(mode: str = "triple"):
    """
    일봉 5대선(급등관문고가선 + 기준선 + 세력선)이 모두 생성되는 합성 150일 일봉 생성.
    """
    dates = pd.date_range("2026-04-01", periods=150, freq="B")
    closes = []
    for i in range(150):
        if i < 55:
            px = 8000.0 + i * 15.0
        elif i < 85:
            px = 8000.0 + 55 * 15.0 + (i - 55) * 120.0
        elif i < 102:
            px = 8000.0 + 55 * 15.0 + 30 * 120.0 - (i - 85) * 110.0
        elif i < 128:
            px = 8000.0 + 55 * 15.0 + 30 * 120.0 - 17 * 110.0 + (i - 102) * 115.0
        else:
            px = 8000.0 + 55 * 15.0 + 30 * 120.0 - 17 * 110.0 + 26 * 115.0 - (i - 128) * 40.0 + (max(0, i - 142) * 95.0)
        closes.append(round(px, 1))

    df = pd.DataFrame({
        "date": [d.strftime("%Y%m%d") for d in dates],
        "open": [c * 0.995 for c in closes],
        "high": [c * 1.01 for c in closes],
        "low": [c * 0.99 for c in closes],
        "close": closes,
        "volume": [500_000] * 150,
    })
    gh_df = calculate_theme_gate_high(df, p1=5, p2=20)
    gate_high = float(gh_df["theme_gate_high"].iloc[-1])
    sg = calculate_daily_seryek_gijun_lines(df)
    gijun = float(sg["gijun"])
    seryek = float(sg["seryek"])
    assert gate_high > 0 and gijun > 0 and seryek > 0, (gate_high, gijun, seryek)

    if mode == "triple":
        target = max(gate_high, gijun, seryek) * 1.03
    elif mode == "prep":
        target = max(gate_high * 1.005, max(gijun, seryek) * 0.99)
    else:
        target = min(gate_high, gijun, seryek) * 0.90
    return df, target


class TestP0CatalystFoundation(unittest.TestCase):
    def test_01_news_agent_model_and_30m_freshness_filter(self):
        agent = RealtimeNewsAgent(init_ai=False, cache_ttl_sec=60)
        self.assertEqual(agent.gemini_model, os.getenv("GEMINI_MODEL", "gemini-2.5-flash"))

        ref_now = datetime(2026, 12, 7, 11, 0, 0)
        stale_dt = (ref_now - timedelta(minutes=90)).strftime("%Y%m%d%H%M")
        fresh_dt = (ref_now - timedelta(minutes=10)).strftime("%Y%m%d%H%M")

        # 1) 90분 지난 호재는 max_age_minutes=30.0 적용 시 걸러져야 함
        mock_stale_good = MagicMock(status_code=200)
        mock_stale_good.json.return_value = [
            {"items": [{"title": "[특징주] 대규모 수주 계약 체결", "datetime": stale_dt}]}
        ]
        with patch("MovingAveragelineTraid.execution.news_agent.requests.get", return_value=mock_stale_good):
            res_stale = agent.fetch_news_score("042700", "한미반도체", max_age_minutes=30.0, now_dt=ref_now)
        self.assertEqual(res_stale["score"], 50)
        self.assertEqual(res_stale["fresh_count"], 0)
        self.assertTrue(res_stale["stale_filtered"])
        self.assertFalse(res_stale["is_emergency_block"])

        # 2) 10분 전 신선한 호재는 정상 가점
        mock_fresh_good = MagicMock(status_code=200)
        mock_fresh_good.json.return_value = [
            {"items": [{"title": "한미반도체 대규모 수주 계약 체결", "datetime": fresh_dt}]}
        ]
        with patch("MovingAveragelineTraid.execution.news_agent.requests.get", return_value=mock_fresh_good):
            res_fresh = agent.fetch_news_score("000660", "SK하이닉스", max_age_minutes=30.0, now_dt=ref_now)
        self.assertGreaterEqual(res_fresh["score"], 75)
        self.assertEqual(res_fresh["fresh_count"], 1)
        self.assertFalse(res_fresh["is_emergency_block"])

        # 3) 90분 지난 기사라도 유상증자·CB 등 치명적 악재는 24시간 내 무조건 차단
        mock_stale_bad = MagicMock(status_code=200)
        mock_stale_bad.json.return_value = [
            {"items": [{"title": "A사 운영자금 조달 목적 전환사채 CB 발행 결정", "datetime": stale_dt}]}
        ]
        with patch("MovingAveragelineTraid.execution.news_agent.requests.get", return_value=mock_stale_bad):
            res_bad = agent.fetch_news_score("999990", "테스트", max_age_minutes=30.0, now_dt=ref_now)
        self.assertTrue(res_bad["is_emergency_block"])

    def test_02_websocket_unsubscribe_real_tick_unreg(self):
        KiwoomWebSocketClient = _import_ws_client_class()
        with patch("websocket_client.TokenManager"):
            ws = KiwoomWebSocketClient("Traiding", lambda *a: None, lambda *a: None, token_manager=MagicMock())
        ws.connected = True
        ws._subscribed_tick_codes = {"042700", "005930"}
        sent = []

        async def _fake_send(msg):
            sent.append(msg)

        ws.send_message = _fake_send
        unreg = asyncio.run(ws.unsubscribe_real_tick(["042700", "A005930"]))
        self.assertEqual(unreg, ["042700", "005930"])
        self.assertEqual(ws._subscribed_tick_codes, set())
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["trnm"], "UNREG")
        self.assertEqual(sent[0]["grp_no"], "3")
        self.assertEqual(sent[0]["data"], [{"item": ["042700", "005930"], "type": ["0B"]}])

    def test_03_daily_5lines_priority_gate_high_gijun_seryek(self):
        df_base, px_triple = _build_daily_5line_sample("triple")
        res_triple = evaluate_daily_5lines_priority(df_base, current_price=px_triple, as_of_date="20261207")
        self.assertEqual(res_triple["tier"], "S_TRIPLE_BREAK")
        self.assertTrue(res_triple["gate_high_broken"])
        self.assertEqual(res_triple["gijun_status"], "PASSED")
        self.assertEqual(res_triple["seryek_status"], "PASSED")
        self.assertGreaterEqual(res_triple["score"], 90.0)

        _, px_prep = _build_daily_5line_sample("prep")
        res_prep = evaluate_daily_5lines_priority(df_base, current_price=px_prep, as_of_date="20261207")
        self.assertEqual(res_prep["tier"], "A_GATE_AND_PREP")
        self.assertTrue(res_prep["gate_high_broken"])
        self.assertEqual(res_prep["gijun_status"], "PREPARING")
        self.assertGreater(res_prep["score"], 75.0)

        _, px_low = _build_daily_5line_sample("below")
        res_low = evaluate_daily_5lines_priority(df_base, current_price=px_low, as_of_date="20261207")
        self.assertEqual(res_low["tier"], "NONE")
        self.assertFalse(res_low["gate_high_broken"])
        self.assertLess(res_low["score"], res_prep["score"])

    def test_04_ws_first_120t_cache_and_10am_eviction_and_cooldowns(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = _DummyAPIForP0()
            api.t120_df = _build_120t_df(n=150, base=10000.0)
            ws = _DummyWSForP0()
            bot = Scalp120tBot(
                dry_run=True,
                api=api,
                enable_ws=True,
                enable_market_filter=False,
                enable_eviction=True,
                enable_gate_stop_eod_lock=True,
                max_tick_pct=0.255,
                t120_rest_ttl_sec=15.0,
                state_path=os.path.join(tmp, "state.json"),
                daily5_state_path=os.path.join(tmp, "d5_s.json"),
                daily5_plan_path=os.path.join(tmp, "d5_p.json"),
                universe_path=os.path.join(tmp, "univ.json"),
                tick_cache_dir=os.path.join(tmp, "ticks"),
                log_dir=os.path.join(tmp, "logs"),
            )
            bot.ws_client = ws

            # 1) WS 우선 검증: 첫 조회 시 REST 1회 + dm 시딩, 이후 TTL 경과 후 재조회 시 REST 호출 0회 증가
            df1 = bot._get_120t_df("042700")
            self.assertEqual(len(df1), 150)
            self.assertEqual(api.t120_calls, 1)
            self.assertGreaterEqual(len(bot.data_managers["042700"].candles_120t), 120)

            # 캐시 timestamp를 100초 과거로 돌려 TTL 만료 시뮬레이션 -> WS 버퍼 우선 반환으로 REST 호출 0회
            ts_old = 1.0
            bot._t120_cache["042700"] = (ts_old, df1)
            df2 = bot._get_120t_df("042700")
            self.assertGreaterEqual(len(df2), 120)
            self.assertEqual(api.t120_calls, 1)

            # _t120_cache 명시 초기화 시에만 REST 재조회
            bot._t120_cache.clear()
            bot._get_120t_df("042700")
            self.assertEqual(api.t120_calls, 2)

            # 2) 10:00 이후 비보유 식은 종목 퇴출 + 보유 포지션 불변 보호
            t_old = datetime(2026, 12, 7, 9, 10, 0).timestamp()
            t_now_dt = datetime(2026, 12, 7, 10, 5, 0)
            t_now = t_now_dt.timestamp()

            bot.condition_picks["042700"] = {
                "code": "042700", "name": "보유종목", "cond_names": ["Traiding"], "active": True,
                "price": 10000.0, "first_seen": t_old, "last_seen": t_old,
            }
            bot.condition_picks["000660"] = {
                "code": "000660", "name": "식은종목", "cond_names": ["Traiding"], "active": True,
                "price": 20000.0, "first_seen": t_old, "last_seen": t_old,
            }
            ws._subscribed_tick_codes.update({"042700", "000660"})
            bot._ensure_data_manager("000660", "식은종목", 20000.0)
            bot.state["position"] = {
                "code": "042700", "name": "보유종목", "qty": 10, "orig_qty": 10,
                "entry_price": 10000.0, "entry_notional": 100000.0,
            }

            evicted = bot._evict_stale_candidates(now_dt=t_now_dt, now_ts=t_now)
            self.assertEqual(evicted, ["000660"])
            self.assertFalse(bot.condition_picks["000660"]["active"])
            self.assertNotIn("000660", bot.data_managers)
            self.assertIn(["000660"], ws.unreg_calls)
            self.assertTrue(bot.condition_picks["042700"]["active"])

            # 퇴출된 종목은 30분 쿨다운 동안 일반 조건검색 재편입 차단 (20,000원은 0.255% 호가가드는 통과하므로 순수 쿨다운 차단 검증)
            self.assertFalse(
                bot.on_condition_insert(
                    "000660",
                    "Traiding",
                    price_hint=20000.0,
                    name_hint="식은종목",
                    now_dt=t_now_dt,
                    now_ts=t_now + 60.0,
                )
            )

            # 3) 관문선 칼손절 시 EOD 재진입 잠금 기록 확인
            bot._record_closed_trade(
                bot.state["position"],
                total_pnl_won=-1500.0,
                reason="관문선 칼손절",
                now=t_now_dt,
                exit_type="STOP_LOSS_GATE",
            )
            self.assertEqual(bot.state["recent_exit_cooldowns"]["042700"]["until_ts"], "EOD")
            self.assertTrue(bot._is_code_in_exit_or_evict_cooldown("042700", ts=t_now + 3600.0))

    def test_05_ws_sync_top10_order_insensitive_dedup_and_debounce(self):
        KiwoomWebSocketClient = _import_ws_client_class()
        client = KiwoomWebSocketClient(
            target_condition_name="Traiding",
            on_insert=lambda *a, **kw: None,
            on_delete=lambda *a, **kw: None,
            token_manager=MagicMock(),
        )
        client.connected = True
        client.websocket = MagicMock()
        sent = []

        async def _fake_send(msg):
            sent.append(msg)

        client.send_message = _fake_send

        async def _scenario():
            fake_now = [1000.0]
            with patch("websocket_client.time.time", side_effect=lambda: fake_now[0]):
                await client.sync_top10_stream(["005930", "000660"], exchange_hint="KRX")
                self.assertEqual(len(sent), 1)

                # 동일 15종목 내 순서만 바뀐 재호출은 추가 REG 패킷을 보내지 않아야 함
                await client.sync_top10_stream(["000660", "005930"], exchange_hint="KRX")
                self.assertEqual(len(sent), 1)

                # 2초 디바운스 창 내(<2.0s) 종목 변경은 과다 REG 방지를 위해 스킵되어야 함
                fake_now[0] = 1000.5
                await client.sync_top10_stream(["005930", "035420"], exchange_hint="KRX")
                self.assertEqual(len(sent), 1)

                # 2초 경과 후에는 변경된 집합이 정상 전송되어야 함
                fake_now[0] = 1002.6
                await client.sync_top10_stream(["005930", "035420"], exchange_hint="KRX")
                self.assertEqual(len(sent), 2)

                # sync_custom_stream 역시 2초 이후 새 집합 전송 & 순서 swap 중복 차단
                fake_now[0] = 1005.0
                await client.sync_custom_stream(["005930_NX", "000660"])
                self.assertEqual(len(sent), 3)
                await client.sync_custom_stream(["000660", "005930_NX"])
                self.assertEqual(len(sent), 3)

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
