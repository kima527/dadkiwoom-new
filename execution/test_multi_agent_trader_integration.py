"""
test_multi_agent_trader_integration.py - multi_agent_trader.py & swing_60m_bot Shadow 사이드카 연동 검증
"""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")
MOVING_AVG_PATH = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")

for p in (PROJECT_ROOT, CURRENT_DIR, MOVING_AVG_PATH, REAL_TRADING_PATH):
    if p not in sys.path:
        sys.path.insert(0, p)

from execution.indicators import calculate_all_60m_indicators, calculate_theme_gate_line
from execution.multi_agent_trader import (
    HOLY_GRAIL_WATCHLIST_PATH,
    AsyncAgentClient,
    MultiAgentShadowSidecar,
    StockMarketSnapshot,
    build_sector_peers_summary,
    build_stock_market_snapshot,
    evaluate_single_stock,
    load_holy_grail_all_entries,
    load_holy_grail_immediate_candidates,
)
from execution.swing_60m_bot import STATE_PATH, Swing60mBot
from execution.test_swing_60m_bot import (
    _FakeAPI,
    _make_60m_df,
    _make_daily_df,
    _make_seryek_gc_60m_closes,
    _warmup_rvp,
)
from news_agent import RealtimeNewsAgent


class _SlowMockClient(AsyncAgentClient):
    """비차단 실행과 거부권(VETO) 비개입을 검증하기 위한 지연 Mock 클라이언트."""

    def __init__(self, force_veto: bool = True, delay_sec: float = 0.08):
        super().__init__(live=False)
        self.force_veto = force_veto
        self.delay_sec = delay_sec
        self.calls = []

    async def call_json_agent(self, agent_name: str, system_prompt: str, payload: dict) -> dict:
        self.calls.append((agent_name, payload.get("ticker") or (payload.get("chart_json") or {}).get("ticker")))
        if self.force_veto and agent_name == "theme_analyst":
            import asyncio

            await asyncio.sleep(self.delay_sec)
            return {
                "agent": "theme_analyst",
                "ticker": payload["ticker"],
                "theme_name": "테스트테마",
                "catalyst_grade": "F",
                "sector_role": "LAGGARD",
                "theme_score": 10,
                "key_catalyst": "테스트 유상증자 악재 Veto",
                "veto": True,
                "veto_reason": "테스트용 강제 VETO",
            }
        return await super().call_json_agent(agent_name, system_prompt, payload)


class TestMultiAgentTraderIntegration(unittest.TestCase):
    def tearDown(self):
        if os.path.exists(STATE_PATH):
            try:
                os.remove(STATE_PATH)
            except OSError:
                pass

    def test_load_holy_grail_filters_only_immediate_buy_zone(self):
        cands = load_holy_grail_immediate_candidates(HOLY_GRAIL_WATCHLIST_PATH)
        codes = {c["code"] for c in cands}
        self.assertEqual(codes, {"085660", "029460", "302440", "232140", "005180", "218410"})
        self.assertNotIn("069960", codes)
        self.assertNotIn("111770", codes)

    def test_five_lines_orderflow_news_and_ka10059_defaults_mapping(self):
        daily_closes = [42000.0 + i * 180.0 for i in range(60)] + [52800.0, 52000.0, 51000.0, 50200.0, 51500.0, 52400.0]
        df_daily = _make_daily_df(daily_closes)
        closes_60m = _make_seryek_gc_60m_closes() + [51200.0]
        df_60m = _make_60m_df(closes_60m, start_dt=datetime(2026, 11, 20, 9, 0))

        exp_60m = calculate_all_60m_indicators(df_60m.copy(), p1=5, p2=20, p_slow=60)
        exp_daily_gate = calculate_theme_gate_line(df_daily.copy(), p1=5, p2=20)

        snap = build_stock_market_snapshot(
            code="A323280_NX",
            name="태성",
            df_daily=df_daily,
            df_60m=df_60m,
            current_price=51200.0,
            execution_strength=142.8,
            recent_news=["HBM 유리기판 검사장비 신규 수주", "2차전지 동박 장비 공급 확대"],
            as_of_date="20261126",
        )
        self.assertEqual(snap.ticker, "323280")
        self.assertEqual(snap.surge_gateway, int(round(float(exp_60m["theme_gate"].dropna().iloc[-1]))))
        self.assertEqual(snap.surge_gateway_high, int(round(float(exp_60m["theme_gate_high"].dropna().iloc[-1]))))
        self.assertEqual(snap.theme_gateway, int(round(float(exp_daily_gate["theme_gate"].dropna().iloc[-1]))))
        self.assertEqual(snap.baseline, int(round(float(exp_60m["theme_gijun"].dropna().iloc[-1]))))
        self.assertEqual(snap.smart_money_line, int(round(float(exp_60m["theme_seryek"].dropna().iloc[-1]))))
        self.assertEqual(snap.execution_strength, 142.8)
        self.assertEqual(snap.recent_news, ["HBM 유리기판 검사장비 신규 수주", "2차전지 동박 장비 공급 확대"])
        self.assertEqual(snap.sector_peers_summary, "미수집")
        self.assertEqual(snap.foreign_net_buy_krw_m, 0)
        self.assertEqual(snap.inst_net_buy_krw_m, 0)
        self.assertEqual(snap.program_net_buy_krw_m, 0)
        self.assertEqual(snap.retail_net_buy_krw_m, 0)

    def test_realtime_news_agent_fetch_recent_headlines_and_live_gemini_fence_strip(self):
        agent = RealtimeNewsAgent(api_key="dummy_key", init_ai=False)
        self.assertIsNone(agent.ai_client)

        class _FakeResp:
            status_code = 200

            @staticmethod
            def json():
                return [
                    {
                        "items": [
                            {"title": "삼성전자 &amp; 하이닉스 HBM4 &quot;수주&quot; 확대"},
                            {"title": "코스닥 AI 테마 강세"},
                        ]
                    }
                ]

        with patch("requests.get", return_value=_FakeResp()):
            hl1 = agent.fetch_recent_headlines("005930", limit=2)
            hl2 = agent.fetch_recent_headlines("005930", limit=2)
        self.assertEqual(hl1, ['삼성전자 & 하이닉스 HBM4 "수주" 확대', "코스닥 AI 테마 강세"])
        self.assertEqual(hl1, hl2)

        client = AsyncAgentClient(live=False)
        client.live = True
        client.api_key = "test-key-123"
        gemini_body = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": '```json\n{"action": "BUY", "total_score": 82.0}\n```'}
                        ]
                    }
                }
            ]
        }

        class _FakeUrlOpen:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return json.dumps(gemini_body).encode("utf-8")

        with patch("urllib.request.urlopen", return_value=_FakeUrlOpen()):
            parsed = client._sync_gemini_call("sys", "{}")
        self.assertEqual(parsed, {"action": "BUY", "total_score": 82.0})

    def test_swing60m_bot_shadow_sidecar_nonblocking_ttl_and_no_order_interference(self):
        if os.path.exists(STATE_PATH):
            os.remove(STATE_PATH)

        with tempfile.TemporaryDirectory() as tmpdir:
            hg_path = os.path.join(tmpdir, "holy_grail_watchlist.json")
            log_path = os.path.join(tmpdir, "shadow.jsonl")
            hg_payload = {
                "323280": {
                    "code": "323280",
                    "name": "태성",
                    "price": 51200.0,
                    "fit_score": 95.0,
                    "is_immediate_buy_zone": True,
                    "gate_line": 49000.0,
                    "gijun_line": 49200.0,
                },
                "069960": {
                    "code": "069960",
                    "name": "현대백화점",
                    "price": 93100.0,
                    "fit_score": 85.0,
                    "is_immediate_buy_zone": False,
                    "gate_line": 91243.0,
                    "gijun_line": 89500.0,
                },
            }
            with open(hg_path, "w", encoding="utf-8") as fp:
                json.dump(hg_payload, fp, ensure_ascii=False)

            api = _FakeAPI()
            slow_client = _SlowMockClient(force_veto=True, delay_sec=0.08)

            with patch.object(
                RealtimeNewsAgent,
                "fetch_recent_headlines",
                return_value=["대규모 수주 공시", "유상증자 악재 루머"],
            ):
                bot = Swing60mBot(
                    dry_run=False,
                    enable_ws=False,
                    api=api,
                    condition_name="",
                    enable_shadow_ai=True,
                    shadow_watchlist_path=hg_path,
                    shadow_ttl_sec=300.0,
                    shadow_live=False,
                    shadow_client=slow_client,
                )
                bot.shadow_sidecar.log_path = log_path
                try:
                    bot._clear_active_position()
                    dt_0830 = datetime(2026, 11, 26, 8, 30, 0)
                    now_ep = time.time()
                    bot.live_ticks["323280"] = {"price": 51200.0, "ts": now_ep}
                    bot.live_orderbooks["323280"] = {"ask1": 51200.0, "bid1": 51200.0, "ts": now_ep}
                    _warmup_rvp(bot, "323280", dt_0830, is_nxt=True, price=51200.0)

                    # run_cycle은 백그라운드 AI 평가를 기다리지 않고 즉시 본연의 정량 매매를 수행해야 함
                    t0 = time.perf_counter()
                    bot.run_cycle(now_dt=dt_0830)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertLess(elapsed_ms, 2000.0)

                    # AI가 강제 VETO(SKIP)를 반환하더라도 Shadow 전용이므로 매수 주문은 정상 발송됨
                    self.assertEqual(len(api.orders), 1)
                    self.assertEqual(api.orders[0][:2], ("BUY", "323280"))

                    # 사이드카 백그라운드 완료 대기 후 캐시·JSONL 검증
                    done = bot.shadow_sidecar.flush(timeout=10.0)
                    self.assertTrue(done)
                    cached_323280 = bot.shadow_sidecar.get_cached_decision("323280")
                    self.assertIsNotNone(cached_323280)
                    self.assertEqual(cached_323280["result"]["decision"]["action"], "SKIP")
                    self.assertEqual(cached_323280["result"]["snapshot"]["sector_peers_summary"], "미수집")
                    self.assertEqual(cached_323280["result"]["snapshot"]["foreign_net_buy_krw_m"], 0)
                    self.assertIsNone(bot.shadow_sidecar.get_cached_decision("069960"))

                    # TTL 유효기간 내 재호출 시 중복 큐 투입 0건 확인
                    calls_before = len(slow_client.calls)
                    re_added = bot.shadow_sidecar.enqueue_from_watchlist()
                    self.assertEqual(re_added, [])
                    self.assertEqual(len(slow_client.calls), calls_before)

                    with open(log_path, "r", encoding="utf-8") as lfp:
                        log_rows = [json.loads(line) for line in lfp if line.strip()]
                    self.assertEqual(len(log_rows), 1)
                    self.assertEqual(log_rows[0]["mode"], "SHADOW")
                    self.assertEqual(log_rows[0]["ticker"], "323280")
                finally:
                    bot.shadow_sidecar.stop()

    def test_shadow_sidecar_billing_402_error_applies_cooldown_without_blocking(self):
        class _Fail402Client(AsyncAgentClient):
            def __init__(self):
                super().__init__(live=False)
                self.attempts = 0

            async def call_json_agent(self, agent_name: str, system_prompt: str, payload: dict) -> dict:
                self.attempts += 1
                raise RuntimeError("Gemini API HTTP 402: RESOURCE_EXHAUSTED")

        with tempfile.TemporaryDirectory() as tmpdir:
            hg_path = os.path.join(tmpdir, "holy_grail_watchlist.json")
            with open(hg_path, "w", encoding="utf-8") as fp:
                json.dump(
                    {"085660": {"code": "085660", "name": "차바이오텍", "price": 7900, "is_immediate_buy_zone": True}},
                    fp,
                    ensure_ascii=False,
                )

            fail_client = _Fail402Client()
            sidecar = MultiAgentShadowSidecar(
                snapshot_fetcher=lambda code, cand: StockMarketSnapshot(
                    ticker=code,
                    name="차바이오텍",
                    current_price=7900,
                    volume_ratio_20d=1.2,
                    baseline=7670,
                    smart_money_line=7670,
                    smart_money_slope=0.0,
                    surge_gateway=7630,
                    surge_gateway_high=7950,
                    theme_gateway=7630,
                    recent_news=["최근 뉴스 없음"],
                    sector_peers_summary="미수집",
                    foreign_net_buy_krw_m=0,
                    inst_net_buy_krw_m=0,
                    program_net_buy_krw_m=0,
                    retail_net_buy_krw_m=0,
                    execution_strength=100.0,
                ),
                watchlist_path=hg_path,
                ttl_sec=300.0,
                client=fail_client,
                log_path=os.path.join(tmpdir, "shadow_fail.jsonl"),
            )
            sidecar.start()
            try:
                added1 = sidecar.enqueue_from_watchlist()
                self.assertEqual(added1, ["085660"])
                self.assertTrue(sidecar.flush(timeout=5.0))
                self.assertIsNone(sidecar.get_cached_decision("085660"))
                self.assertEqual(sidecar.get_all_cached_decisions(), {})
                attempts_after_first = fail_client.attempts
                self.assertGreaterEqual(attempts_after_first, 1)

                # TTL 쿨다운 중 재큐잉 시 반복 HTTP 402 스팸 차단 확인
                added2 = sidecar.enqueue_from_watchlist()
                self.assertEqual(added2, [])
                self.assertEqual(fail_client.attempts, attempts_after_first)
            finally:
                sidecar.stop()

    def test_realtime_nlp_keywords_and_third_party_exception(self):
        import asyncio

        client = AsyncAgentClient(live=False)
        snap_bad = StockMarketSnapshot(
            ticker="123456",
            name="악재테스트주",
            current_price=10500,
            volume_ratio_20d=2.0,
            baseline=10000,
            smart_money_line=10100,
            smart_money_slope=0.5,
            surge_gateway=10300,
            surge_gateway_high=12000,
            theme_gateway=10200,
            recent_news=["경영진 횡령·배임 혐의 압수수색 발생"],
            sector_peers_summary="미수집",
            foreign_net_buy_krw_m=0,
            inst_net_buy_krw_m=0,
            program_net_buy_krw_m=0,
            retail_net_buy_krw_m=0,
            execution_strength=130.0,
        )
        res_bad = asyncio.run(evaluate_single_stock(client, snap_bad))
        self.assertTrue(res_bad["agents"]["theme"]["veto"])
        self.assertEqual(res_bad["agents"]["theme"]["catalyst_grade"], "F")
        self.assertEqual(res_bad["decision"]["action"], "SKIP")

        # 제3자배정 유상증자 + 초강력 호재(FDA 승인)는 차단되지 않고 정상 가점 확인
        snap_good = StockMarketSnapshot(
            ticker="234567",
            name="호재테스트주",
            current_price=10500,
            volume_ratio_20d=2.0,
            baseline=10000,
            smart_money_line=10100,
            smart_money_slope=0.5,
            surge_gateway=10300,
            surge_gateway_high=12000,
            theme_gateway=10200,
            recent_news=["제3자배정 유상증자 납입 완료 및 FDA 승인 획득"],
            sector_peers_summary="미수집",
            foreign_net_buy_krw_m=0,
            inst_net_buy_krw_m=0,
            program_net_buy_krw_m=0,
            retail_net_buy_krw_m=0,
            execution_strength=130.0,
        )
        res_good = asyncio.run(evaluate_single_stock(client, snap_good))
        self.assertFalse(res_good["agents"]["theme"]["veto"])
        self.assertEqual(res_good["agents"]["theme"]["catalyst_grade"], "A")
        self.assertEqual(res_good["decision"]["action"], "BUY")

    def test_live_http_402_auto_fallbacks_to_local_rule_engine(self):
        import urllib.error

        with tempfile.TemporaryDirectory() as tmpdir:
            hg_path = os.path.join(tmpdir, "holy_grail_watchlist.json")
            log_path = os.path.join(tmpdir, "fallback.jsonl")
            with open(hg_path, "w", encoding="utf-8") as fp:
                json.dump(
                    {"085660": {"code": "085660", "name": "차바이오텍", "price": 7900, "is_immediate_buy_zone": True}},
                    fp,
                    ensure_ascii=False,
                )

            with patch.dict(os.environ, {"GEMINI_API_KEY": "dummy-live-key"}):
                client = AsyncAgentClient(live=True, auto_fallback_local=True)

            sidecar = MultiAgentShadowSidecar(
                snapshot_fetcher=lambda code, cand: StockMarketSnapshot(
                    ticker=code,
                    name="차바이오텍",
                    current_price=7900,
                    volume_ratio_20d=1.8,
                    baseline=7670,
                    smart_money_line=7700,
                    smart_money_slope=0.4,
                    surge_gateway=7630,
                    surge_gateway_high=9000,
                    theme_gateway=7630,
                    recent_news=["대규모 수주 계약 체결"],
                    sector_peers_summary="미수집",
                    foreign_net_buy_krw_m=0,
                    inst_net_buy_krw_m=0,
                    program_net_buy_krw_m=0,
                    retail_net_buy_krw_m=0,
                    execution_strength=125.0,
                ),
                watchlist_path=hg_path,
                ttl_sec=300.0,
                client=client,
                log_path=log_path,
                auto_fallback_local=True,
            )

            err_402 = urllib.error.HTTPError(
                url="https://example.invalid",
                code=402,
                msg="Payment Required",
                hdrs=None,
                fp=io.BytesIO(b'{"error": {"code": 402, "status": "RESOURCE_EXHAUSTED"}}'),
            )
            with patch("urllib.request.urlopen", side_effect=err_402):
                sidecar.start()
                try:
                    sidecar.enqueue_from_watchlist()
                    self.assertTrue(sidecar.flush(timeout=8.0))
                finally:
                    sidecar.stop()

            self.assertFalse(client.live)
            self.assertIn("402", client.fallback_reason)
            cached = sidecar.get_cached_decision("085660")
            self.assertIsNotNone(cached)
            self.assertEqual(cached["result"]["eval_mode"], "LOCAL_RULE_FALLBACK")
            self.assertEqual(cached["result"]["decision"]["action"], "BUY")

    def test_swing60m_bot_default_shadow_uses_token_free_local_rule(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            bot = Swing60mBot(
                dry_run=True,
                enable_ws=False,
                api=_FakeAPI(),
                condition_name="",
                enable_shadow_ai=True,
            )
            try:
                self.assertIsNotNone(bot.shadow_sidecar)
                self.assertTrue(bot.shadow_sidecar.enabled)
                self.assertFalse(bot.shadow_sidecar.client.live)
            finally:
                bot.shadow_sidecar.stop()

    def test_kiwoom_ka10059_parsing_rate_limit_and_adapter(self):
        from kiwoom_client import KiwoomRealClient
        from real_api_adapter import RealAPIAdapter

        class _MockStockInfoAPI:
            def __init__(self, payload):
                self.payload = payload
                self.calls = []
                self.resource_url = "/api/dostk/stkinfo"

            def _execute_request(self, method, resource_url=None, **kwargs):
                return self.payload

            def stock_data_by_investor_institution_request_ka10059(
                self, date, stock_code, amount_quantity_type, trade_type, unit_type
            ):
                self.calls.append((date, stock_code, amount_quantity_type, trade_type, unit_type))
                return self._execute_request("POST", json={"dt": date, "stk_cd": stock_code})

        # 1) 당일 행 선택 + '--' 부호 파싱 + 프로그램 미제공 시 0 폴백 + 레이트리미터 호출 확인
        sample_res = {
            "return_code": 0,
            "stk_invsr_orgn": [
                {
                    "dt": "20261204",
                    "ind_invsr": "+100",
                    "frgnr_invsr": "-50",
                    "orgn": "-50",
                },
                {
                    "dt": "20261205",
                    "ind_invsr": "--1234",
                    "frgnr_invsr": "+5,678",
                    "orgn": "-4444",
                },
            ],
        }
        client = KiwoomRealClient.__new__(KiwoomRealClient)
        stock_api = _MockStockInfoAPI(sample_res)
        with patch("kiwoom_client._enforce_kiwoom_rate_limit") as mock_rl:
            KiwoomRealClient._install_api_instance_patch(stock_api, is_account=False)
            client.stock_info_api = stock_api
            flow = client.get_investor_net_buy("A005930_NX", date="20261205")
        mock_rl.assert_called_with(is_account=False)
        self.assertEqual(stock_api.calls[-1], ("20261205", "005930", "1", "0", "1"))
        self.assertEqual(
            flow,
            {
                "foreign_net_buy_krw_m": 5678,
                "inst_net_buy_krw_m": -4444,
                "retail_net_buy_krw_m": -1234,
                "program_net_buy_krw_m": 0,
            },
        )

        # 2) RealAPIAdapter 래퍼 전달 및 프로그램 항목 존재 시 파싱 확인
        prog_res = {
            "stk_invsr_orgn": [
                {
                    "dt": "20261205",
                    "frgnr_invsr": "850",
                    "orgn": "320",
                    "ind_invsr": "-1170",
                    "prgrm_trde": "+410",
                }
            ]
        }
        stock_api.payload = prog_res
        adapter = RealAPIAdapter.__new__(RealAPIAdapter)
        adapter.real_client = client
        flow_adapter = adapter.get_investor_net_buy("005930", date="20261205")
        self.assertEqual(flow_adapter["program_net_buy_krw_m"], 410)
        self.assertEqual(flow_adapter["foreign_net_buy_krw_m"], 850)

    def test_kiwoom_ka10059_error_timeout_empty_returns_zero_without_crash(self):
        from kiwoom_client import KiwoomRealClient
        from real_api_adapter import RealAPIAdapter

        class _ErrStockInfoAPI:
            def __init__(self, exc=None, resp=None):
                self.exc = exc
                self.resp = resp

            def stock_data_by_investor_institution_request_ka10059(self, **kwargs):
                if self.exc is not None:
                    raise self.exc
                return self.resp

        expected_zero = {
            "foreign_net_buy_krw_m": 0,
            "inst_net_buy_krw_m": 0,
            "retail_net_buy_krw_m": 0,
            "program_net_buy_krw_m": 0,
        }

        client = KiwoomRealClient.__new__(KiwoomRealClient)
        for bad_api in (
            _ErrStockInfoAPI(exc=TimeoutError("Read timed out")),
            _ErrStockInfoAPI(resp={"return_code": 0, "stk_invsr_orgn": []}),
            _ErrStockInfoAPI(resp={"return_code": -1, "return_msg": "error"}),
            _ErrStockInfoAPI(resp=None),
        ):
            client.stock_info_api = bad_api
            self.assertEqual(client.get_investor_net_buy("085660"), expected_zero)
            adapter = RealAPIAdapter.__new__(RealAPIAdapter)
            adapter.real_client = client
            self.assertEqual(adapter.get_investor_net_buy("085660"), expected_zero)

    def test_shadow_sidecar_ka10059_queue_only_ttl_and_sector_peers_summary(self):
        all_entries = load_holy_grail_all_entries(HOLY_GRAIL_WATCHLIST_PATH)
        peers_085660 = build_sector_peers_summary("085660", entries=all_entries)
        # 085660(+5.61%) 본인 제외 나머지 중 상위 3개: 케이씨(+6.43%), SK바이오사이언스(+5.52%), 와이씨(+5.47%)
        self.assertEqual(peers_085660, "케이씨 +6.43%, SK바이오사이언스 +5.52%, 와이씨 +5.47%")

        with tempfile.TemporaryDirectory() as tmpdir:
            hg_path = os.path.join(tmpdir, "holy_grail_watchlist.json")
            log_path = os.path.join(tmpdir, "ka10059_shadow.jsonl")
            with open(hg_path, "w", encoding="utf-8") as fp:
                json.dump(
                    {
                        "323280": {
                            "code": "323280",
                            "name": "태성",
                            "price": 51200.0,
                            "day_ret_pct": 3.20,
                            "fit_score": 95.0,
                            "is_immediate_buy_zone": True,
                        },
                        "069960": {
                            "code": "069960",
                            "name": "현대백화점",
                            "price": 93100.0,
                            "day_ret_pct": 6.10,
                            "fit_score": 85.0,
                            "is_immediate_buy_zone": False,
                        },
                        "029460": {
                            "code": "029460",
                            "name": "케이씨",
                            "price": 43050.0,
                            "day_ret_pct": 6.43,
                            "fit_score": 94.0,
                            "is_immediate_buy_zone": False,
                        },
                    },
                    fp,
                    ensure_ascii=False,
                )

            class _FakeAPIWithFlow(_FakeAPI):
                def __init__(self):
                    super().__init__()
                    self.inv_calls = []

                def get_investor_net_buy(self, code):
                    self.inv_calls.append(code)
                    if code == "323280":
                        return {
                            "foreign_net_buy_krw_m": 6200,
                            "inst_net_buy_krw_m": 1800,
                            "retail_net_buy_krw_m": -7500,
                            "program_net_buy_krw_m": 950,
                        }
                    raise TimeoutError("simulated timeout")

            api_flow = _FakeAPIWithFlow()
            with patch.object(RealtimeNewsAgent, "fetch_recent_headlines", return_value=["단독 공급 계약 체결"]):
                bot = Swing60mBot(
                    dry_run=True,
                    enable_ws=False,
                    api=api_flow,
                    condition_name="",
                    enable_shadow_ai=True,
                    shadow_watchlist_path=hg_path,
                    shadow_ttl_sec=300.0,
                    shadow_live=False,
                )
                bot.shadow_sidecar.log_path = log_path
                try:
                    bot._clear_active_position()
                    dt_0830 = datetime(2026, 11, 26, 8, 30, 0)
                    bot.run_cycle(now_dt=dt_0830)
                    self.assertTrue(bot.shadow_sidecar.flush(timeout=8.0))
                    # 2번째 사이클 재실행 시 TTL 300초 내 추가 ka10059 TR 호출 없음
                    bot.run_cycle(now_dt=dt_0830 + timedelta(seconds=10))
                    self.assertTrue(bot.shadow_sidecar.flush(timeout=8.0))

                    # is_immediate_buy_zone == True인 323280만 정확히 1회 호출, False인 069960/029460 및 감시풀 9종목 미호출
                    self.assertEqual(api_flow.inv_calls, ["323280"])
                    cached = bot.shadow_sidecar.get_cached_decision("323280")
                    self.assertIsNotNone(cached)
                    snap = cached["result"]["snapshot"]
                    self.assertEqual(snap["foreign_net_buy_krw_m"], 6200)
                    self.assertEqual(snap["inst_net_buy_krw_m"], 1800)
                    self.assertEqual(snap["retail_net_buy_krw_m"], -7500)
                    self.assertEqual(snap["program_net_buy_krw_m"], 950)
                    self.assertEqual(snap["sector_peers_summary"], "케이씨 +6.43%, 현대백화점 +6.10%")
                    self.assertEqual(cached["result"]["agents"]["flow"]["smart_money_trend"], "STRONG_INFLOW")

                    # API 예외 발생 종목도 0 폴백으로 봇이 멈추지 않고 계속 동작해야 함
                    self.assertEqual(
                        bot._get_investor_net_buy("999999"),
                        {
                            "foreign_net_buy_krw_m": 0,
                            "inst_net_buy_krw_m": 0,
                            "retail_net_buy_krw_m": 0,
                            "program_net_buy_krw_m": 0,
                        },
                    )
                finally:
                    bot.shadow_sidecar.stop()

    def test_gate_high_proximity_penalty_without_veto(self):
        import asyncio

        client = AsyncAgentClient(live=False)

        base_kwargs = dict(
            ticker="323280",
            name="태성",
            current_price=51200,
            volume_ratio_20d=2.4,
            baseline=49200,
            smart_money_line=49470,
            smart_money_slope=1.2,
            surge_gateway=49000,
            theme_gateway=48500,
            recent_news=["HBM 단독 공급 계약"],
            sector_peers_summary="태성 +6.5%",
            foreign_net_buy_krw_m=3000,
            inst_net_buy_krw_m=1500,
            program_net_buy_krw_m=800,
            retail_net_buy_krw_m=-4800,
            execution_strength=135.0,
        )

        # 1) 급등관문고가선 +1.5% 상회 돌파(51,200 vs 48,441) -> 기존 >= 0.985 무조건 VETO 제거로 통과 & 무감점
        snap_clear = StockMarketSnapshot(surge_gateway_high=48441, **base_kwargs)
        res_clear = asyncio.run(evaluate_single_stock(client, snap_clear))
        c_clear = res_clear["agents"]["chart"]
        self.assertFalse(c_clear["veto"])
        self.assertEqual(c_clear["phase"], "GATEWAY_BREAKOUT")
        self.assertGreaterEqual(c_clear["chart_score"], 88)

        # 2) 급등관문고가선 ±1.5% 저항대(51,200 vs 51,000, +0.39%) -> VETO는 False 유지, chart_score만 15점 감점
        snap_near = StockMarketSnapshot(surge_gateway_high=51000, **base_kwargs)
        res_near = asyncio.run(evaluate_single_stock(client, snap_near))
        c_near = res_near["agents"]["chart"]
        self.assertFalse(c_near["veto"])
        self.assertIsNone(c_near["veto_reason"])
        self.assertEqual(c_near["chart_score"], c_clear["chart_score"] - 15)
        self.assertIn("±1.5% 저항대 -15점", c_near["entry_trigger"])

        # 3) 하단 경계(-1.35%: 51,200 vs 51,900)도 VETO 없이 -15점 감점만 적용
        snap_near_low = StockMarketSnapshot(surge_gateway_high=51900, **base_kwargs)
        res_near_low = asyncio.run(evaluate_single_stock(client, snap_near_low))
        c_near_low = res_near_low["agents"]["chart"]
        self.assertFalse(c_near_low["veto"])
        self.assertEqual(c_near_low["chart_score"], c_clear["chart_score"] - 15)


if __name__ == "__main__":
    unittest.main()
