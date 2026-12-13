import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")
MOVING_AVG_PATH = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")

for _p in (PROJECT_ROOT, CURRENT_DIR, REAL_TRADING_PATH, MOVING_AVG_PATH):
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from execution.dart_disclosure_scanner import (
    DartDisclosureScanner,
    DartRssProvider,
    KrxKindProvider,
    OpenDartApiProvider,
    classify_disclosure,
)
from execution.intraday_catalyst_worker import IntradayDiscoveryWorker
from execution.premarket_stage2_3_scanner import (
    inject_stage3_leaders_into_bot,
    run_stage2_premarket,
    run_stage3_leaders,
)
from execution.scalp_120t_bot import Scalp120tBot
from execution.stage1_catalyst_pipeline import run_stage1_pipeline
from execution.test_p0_catalyst_foundation import _build_daily_5line_sample
from kiwoom_client import KiwoomRealClient, is_global_rest_quiet_window
from MovingAveragelineTraid.execution.news_agent import RealtimeNewsAgent


class _MockKiwoomRealClient:
    """stage1~stage4 테스트용 KiwoomRealClient 모의 객체 (TR 스펙 동일 포맷)."""

    def __init__(self):
        self.ah_rows = []
        self.ah_detail = {}
        self.exp_rows = []
        self.tv_rows = {"001": [], "101": []}
        self.surge_rows = []
        self.vi_rows = []
        self.theme_groups = []
        self.theme_components = {}

    def get_after_market_ranking_ka10098(self, mrkt_tp="001", **kwargs):
        return [r for r in self.ah_rows if r.get("mrkt_tp", "101") == mrkt_tp]

    def get_after_hours_single_price_ka10087(self, stock_code: str):
        return dict(self.ah_detail.get(stock_code, {}))

    def get_expected_execution_ranking_ka10029(self, mrkt_tp="001", **kwargs):
        return [r for r in self.exp_rows if r.get("mrkt_tp", "101") == mrkt_tp]

    def get_top_trading_value_rows_ka10032(self, mrkt_tp="000", **kwargs):
        return list(self.tv_rows.get(mrkt_tp, []))

    def get_sudden_volume_surge_ka10023(self, **kwargs):
        return list(self.surge_rows)

    def get_vi_triggered_stocks_ka10054(self, **kwargs):
        return list(self.vi_rows)

    def get_theme_groups_ka90001(self, **kwargs):
        return list(self.theme_groups)

    def get_theme_components_ka90002(self, thema_grp_cd: str, **kwargs):
        return dict(self.theme_components.get(thema_grp_cd, {"flu_rt": 0.0, "stocks": []}))


class _MockAPIAdapter:
    def __init__(self):
        self.real_client = _MockKiwoomRealClient()
        self.daily_dfs = {}
        self.m2_dfs = {}
        self.m1_dfs = {}
        self.t120_dfs = {}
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

    def get_2m_candles(self, code):
        return self.m2_dfs.get(code, pd.DataFrame())

    def get_1m_candles(self, code):
        return self.m1_dfs.get(code, pd.DataFrame())

    def get_120t_candles(self, code):
        return self.t120_dfs.get(code, pd.DataFrame())


def _make_120t_sma10_60_bull_gc(entry_price: float = 10500.0, n: int = 135, day_str: str = "2026-12-07", dip_mult: float = 0.985) -> pd.DataFrame:
    closes = [entry_price * 0.992] * (n - 30) + [entry_price * dip_mult] * 24 + [
        entry_price * min(0.990, dip_mult + 0.005),
        entry_price * 0.993,
        entry_price * 0.995,
        entry_price * 0.997,
        entry_price * 0.999,
        entry_price,
    ]
    base_t = pd.date_range(f"{day_str} 09:00:00", periods=n, freq="20s")
    return pd.DataFrame({
        "time": [t.strftime("%Y-%m-%d %H:%M:%S") for t in base_t],
        "open": [c * 0.999 for c in closes],
        "high": [c * 1.002 for c in closes],
        "low": [c * 0.998 for c in closes],
        "close": closes,
        "volume": [1200] * n,
    })


def _make_gate_above_df(final_px: float, gate_px: float, freq: str = "2min", n: int = 45, day_str: str = "2026-12-07") -> pd.DataFrame:
    closes = [gate_px * 1.01] * 5 + [gate_px * 0.98] * 10 + [gate_px * 1.02] * (n - 16) + [final_px]
    idx = pd.date_range(f"{day_str} 09:00:00", periods=n, freq=freq)
    return pd.DataFrame({
        "time": [t.strftime("%Y-%m-%d %H:%M:%S") for t in idx],
        "open": [c * 0.999 for c in closes],
        "high": [c * 1.003 for c in closes],
        "low": [c * 0.997 for c in closes],
        "close": closes,
        "volume": [4000] * n,
    }, index=idx)


def _seed_flow(bot: Scalp120tBot, code: str, price: float, now_dt: datetime, n_ticks: int = 34) -> None:
    bot.strength_engine.seed_from_ka10003(
        code, [{"price": price * 0.995, "qty": 10, "time": (now_dt - timedelta(minutes=2)).strftime("%H%M%S")}],
        v_ref_1m=1_000_000.0, now_ts=now_dt.timestamp(),
    )
    bot._v_ref_cache[code] = 1_000_000.0
    bot.accel_engine.rankings[code] = float(n_ticks)
    for k in range(n_ticks):
        tk_dt = now_dt - timedelta(seconds=max(0, 35 - k))
        bot.on_real_tick({
            "code": code,
            "price": price,
            "qty": 50,
            "raw_15": "+50",
            "time": tk_dt.strftime("%H%M%S"),
        }, now_dt=tk_dt, now_ts=tk_dt.timestamp())


class TestStage1To4CatalystPipeline(unittest.TestCase):
    def test_01_dart_option_b_rss_kind_and_classify_rules(self):
        # 1) DART RSS XML 파서 (옵션 B)
        rss_xml = """<?xml version="1.0" encoding="utf-8"?>
        <rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
          <channel>
            <item>
              <title>[코]테스트반도체 - 단일판매ㆍ공급계약체결</title>
              <link>https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261207000123</link>
              <pubDate>Mon, 07 Dec 2026 16:40:00 +0900</pubDate>
              <dc:creator>테스트반도체</dc:creator>
            </item>
          </channel>
        </rss>""".encode("utf-8")
        mock_rss = MagicMock(status_code=200, content=rss_xml)
        with patch("execution.dart_disclosure_scanner.requests.get", return_value=mock_rss):
            rows_rss = DartRssProvider().fetch_recent("20261207")
        self.assertEqual(len(rows_rss), 1)
        self.assertEqual(rows_rss[0]["rcept_no"], "20261207000123")
        self.assertEqual(rows_rss[0]["corp_name"], "테스트반도체")

        # 2) KRX KIND HTML 테이블 파서 (옵션 B)
        kind_html = """
        <table class="list"><tbody>
          <tr>
            <td>16:35</td>
            <td><a onclick="companysummary_open('042700')">한미반도체</a></td>
            <td><a onclick="openDisclsViewer('20261207000888')">유상증자결정(주주배정후 실권주 일반공모)</a></td>
          </tr>
        </tbody></table>"""
        rows_kind = KrxKindProvider.parse_kind_html(kind_html)
        self.assertEqual(len(rows_kind), 1)
        self.assertEqual(rows_kind[0]["stock_code"], "042700")
        self.assertEqual(rows_kind[0]["rcept_no"], "20261207000888")

        # 3) 옵션 A(OpenDART) 미설정 시 비활성, 키 주입 시 자동 활성 확인
        self.assertFalse(OpenDartApiProvider(api_key="").is_configured)
        self.assertTrue(OpenDartApiProvider(api_key="DUMMY_OPENDART_KEY").is_configured)

        # 4) 공시 질적 분류 규칙 (Rule 0 해지/정정, 4대 호재, 악재 VETO)
        c_big = classify_disclosure("단일판매ㆍ공급계약체결", "최근매출액 대비 35.4% 해외 빅테크 공급")
        self.assertEqual(c_big["grade"], "S")
        self.assertFalse(c_big["hard_veto"])
        self.assertGreaterEqual(c_big["score_delta"], 30.0)

        c_small = classify_disclosure("단일판매ㆍ공급계약체결", "매출액 대비 4.2%")
        self.assertLessEqual(c_small["score_delta"], 5.0)

        c_amend = classify_disclosure("[기재정정] 단일판매ㆍ공급계약체결")
        self.assertEqual(c_amend["score_delta"], 0.0)

        c_cancel = classify_disclosure("단일판매ㆍ공급계약 해지 결정")
        self.assertTrue(c_cancel["hard_veto"])

        c_cb = classify_disclosure("전환사채권발행결정", "운영자금 조달 목적 CB발행")
        self.assertTrue(c_cb["hard_veto"])

        c_3p = classify_disclosure("유상증자결정(제3자배정)", "시설자금 목적 제3자배정")
        self.assertFalse(c_3p["hard_veto"])

        c_burn = classify_disclosure("주식소각결정(자기주식 소각)", "시가총액 대비 3.5%")
        self.assertGreaterEqual(c_burn["score_delta"], 18.0)

    def test_02_stage1_pipeline_daily5line_priority_and_veto(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc = _MockKiwoomRealClient()
            rc.ah_rows = [
                {"code": "100010", "name": "일봉5선대장", "mrkt_tp": "101", "cur_prc": 14000, "flu_rt": 5.2},
                {"code": "100020", "name": "일봉미돌파", "mrkt_tp": "101", "cur_prc": 10000, "flu_rt": 5.2},
                {"code": "100030", "name": "악재공시주", "mrkt_tp": "101", "cur_prc": 11000, "flu_rt": 6.5},
            ]
            rc.ah_detail = {
                "100010": {"cur_prc": 14000, "ah_tv_eok": 25.0, "flu_rt": 5.2, "is_limit_up": False, "fake_bid_flag": False},
                "100020": {"cur_prc": 10000, "ah_tv_eok": 25.0, "flu_rt": 5.2, "is_limit_up": False, "fake_bid_flag": False},
                "100030": {"cur_prc": 11000, "ah_tv_eok": 30.0, "flu_rt": 6.5, "is_limit_up": False, "fake_bid_flag": False},
            }

            df_triple, px_triple = _build_daily_5line_sample("triple")
            df_low, px_low = _build_daily_5line_sample("below")
            adapter = _MockAPIAdapter()
            adapter.daily_dfs["100010"] = df_triple
            adapter.daily_dfs["100020"] = df_low
            rc.ah_detail["100010"]["cur_prc"] = px_triple
            rc.ah_detail["100020"]["cur_prc"] = px_low

            fake_prov = MagicMock()
            fake_prov.fetch_recent.return_value = [
                {"provider": "KRX_KIND", "rcept_no": "1", "stock_code": "100030", "corp_name": "악재공시주", "title": "전환사채(CB) 발행결정(운영자금)"},
            ]
            scanner = DartDisclosureScanner(providers=[fake_prov])

            res1 = run_stage1_pipeline(
                target_date="20261207",
                phase="evening",
                real_client=rc,
                api_adapter=adapter,
                dart_scanner=scanner,
                output_dir=tmp,
                use_overnight_fetch=False,
                now_dt=datetime(2026, 12, 7, 18, 15, 0),
            )
            codes = [c["code"] for c in res1["candidates"]]
            self.assertIn("100030", res1["veto_codes"])
            self.assertNotIn("100030", codes)
            self.assertEqual(codes[0], "100010")
            self.assertEqual(res1["candidates"][0]["daily_5line_tier"], "S_TRIPLE_BREAK")
            self.assertGreater(res1["candidates"][0]["stage1_score"], res1["candidates"][1]["stage1_score"])

    def test_03_stage2_spoof_filter_and_stage3_leader_compression(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc = _MockKiwoomRealClient()
            df_triple, px_triple = _build_daily_5line_sample("triple")
            adapter = _MockAPIAdapter()
            adapter.daily_dfs["200010"] = df_triple

            # Stage 1 데이터 시드
            s1_prov = MagicMock()
            s1_prov.fetch_recent.return_value = []
            run_stage1_pipeline(
                target_date="20261207", phase="morning", real_client=rc, api_adapter=adapter,
                dart_scanner=DartDisclosureScanner(providers=[s1_prov]), output_dir=tmp,
                use_overnight_fetch=False, now_dt=datetime(2026, 12, 7, 8, 10, 0),
            )

            # Stage 2: 200010(+4.5% TIER_A_PRIME), 200020(+18% 과도 갭), 200030(허수 취소 50억->10억)
            rc.exp_rows = [
                {"code": "200010", "name": "적정갭대장", "mrkt_tp": "101", "exp_prc": px_triple, "exp_qty": 30000, "exp_tv_eok": 45.0, "flu_rt": 4.5, "buy_bid": px_triple, "sel_req": 5000, "buy_req": 15000, "imbal_ratio": 3.0},
                {"code": "200020", "name": "과도갭스킵", "mrkt_tp": "101", "exp_prc": 12000.0, "exp_qty": 40000, "exp_tv_eok": 48.0, "flu_rt": 18.0, "buy_bid": 12000.0, "sel_req": 5000, "buy_req": 10000, "imbal_ratio": 2.0},
                {"code": "200030", "name": "허수취소주", "mrkt_tp": "101", "exp_prc": 11000.0, "exp_qty": 10000, "exp_tv_eok": 11.0, "flu_rt": 5.0, "buy_bid": 11000.0, "sel_req": 4000, "buy_req": 8000, "imbal_ratio": 2.0},
            ]
            prev_snap = {"200030": {"exp_tv_eok": 50.0, "flu_rt": 5.5}}
            res2 = run_stage2_premarket(
                real_client=rc, api_adapter=adapter, prev_snapshot=prev_snap,
                target_date="20261207", min_exp_tv_eok=30.0, output_dir=tmp,
                now_dt=datetime(2026, 12, 7, 8, 57, 30),
            )
            p2_codes = [p["code"] for p in res2["picks"]]
            self.assertEqual(p2_codes, ["200010"])
            self.assertEqual(res2["picks"][0]["gap_class"], "TIER_A_PRIME")

            # Stage 3: 09:01 REST 금지구간 스킵 확인 후 09:10 테마 1등 압축 확인
            quiet_res = run_stage3_leaders(
                real_client=rc, target_date="20261207", output_dir=tmp,
                now_dt=datetime(2026, 12, 7, 9, 1, 0),
            )
            self.assertTrue(quiet_res["skipped"])

            rc.theme_groups = [{"thema_grp_cd": "T10", "thema_nm": "전력설비", "flu_rt": 5.5}]
            rc.theme_components = {
                "T10": {
                    "flu_rt": 5.5,
                    "stocks": [
                        {"code": "200010", "name": "전력1등", "est_tv_eok": 320.0},
                        {"code": "200110", "name": "전력2등", "est_tv_eok": 120.0},
                        {"code": "200120", "name": "전력3등", "est_tv_eok": 80.0},
                    ],
                }
            }
            rc.tv_rows["101"] = [
                {"code": "200010", "name": "전력1등", "rank": 1, "cur_prc": px_triple, "flu_rt": 8.5, "sel_bid": px_triple + 50, "tv_eok": 320.0},
                {"code": "200110", "name": "전력2등", "rank": 5, "cur_prc": 12000.0, "flu_rt": 5.0, "sel_bid": 12050.0, "tv_eok": 120.0},
                {"code": "200120", "name": "전력3등", "rank": 12, "cur_prc": 9000.0, "flu_rt": 3.5, "sel_bid": 9010.0, "tv_eok": 80.0},
            ]
            rc.surge_rows = [
                {"code": "200010", "name": "전력1등", "sdnin_rt": 950.0},
                {"code": "200110", "name": "전력2등", "sdnin_rt": 400.0},
                {"code": "200120", "name": "전력3등", "sdnin_rt": 250.0},
            ]
            rc.vi_rows = [
                {"code": "200010", "name": "전력1등", "proc_time": "090512", "release_time": "090712", "vimotn_cnt": 1},
            ]
            res3 = run_stage3_leaders(
                real_client=rc, api_adapter=adapter, target_date="20261207", top_n=5, output_dir=tmp,
                now_dt=datetime(2026, 12, 7, 9, 10, 0),
            )
            leader_codes = [x["code"] for x in res3["leaders"]]
            self.assertIn("200010", leader_codes)
            self.assertNotIn("200120", leader_codes)  # 동일 테마 3등 후발주 배제

            # Scalp120tBot priority_picks 주입 검증
            bot = Scalp120tBot(
                dry_run=True, api=adapter, enable_ws=False, enable_market_filter=False,
                state_path=os.path.join(tmp, "st.json"), daily5_state_path=os.path.join(tmp, "d5s.json"),
                daily5_plan_path=os.path.join(tmp, "d5p.json"), universe_path=os.path.join(tmp, "u.json"),
                tick_cache_dir=os.path.join(tmp, "tc"), log_dir=os.path.join(tmp, "lg"),
            )
            seeded = inject_stage3_leaders_into_bot(bot, tmp_dir=tmp)
            self.assertEqual(seeded, 1)
            self.assertIn("200010", bot.priority_picks)

    def test_04_stage4_breaking_catalyst_1420_dryrun_vs_live_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = _MockAPIAdapter()
            t_afternoon = datetime(2026, 12, 7, 11, 45, 0)
            fresh_dt = (t_afternoon - timedelta(minutes=8)).strftime("%Y%m%d%H%M")
            fin_px = 14000.0
            df_120t = _make_120t_sma10_60_bull_gc(entry_price=fin_px, day_str="2026-12-07")
            df_2m = _make_gate_above_df(final_px=fin_px, gate_px=13200.0, freq="2min", day_str="2026-12-07")
            df_1m = _make_gate_above_df(final_px=fin_px, gate_px=13850.0, freq="1min", day_str="2026-12-07")
            df_daily, _ = _build_daily_5line_sample("triple")
            df_daily.loc[df_daily.index[-1], "close"] = fin_px

            adapter.prices["042700"] = fin_px
            adapter.t120_dfs["042700"] = df_120t
            adapter.m2_dfs["042700"] = df_2m
            adapter.m1_dfs["042700"] = df_1m
            adapter.daily_dfs["042700"] = df_daily
            adapter.real_client.surge_rows = [
                {"code": "042700", "name": "한미반도체", "cur_prc": fin_px, "flu_rt": 6.2, "sdnin_rt": 380.0},
            ]

            bot_dry = Scalp120tBot(
                dry_run=True, api=adapter, enable_ws=False, enable_market_filter=False,
                max_vwap_disp_pct=2.5, max_ma60_disp_pct=2.0, max_5m_surge_pct=5.0,
                state_path=os.path.join(tmp, "st_dry.json"), daily5_state_path=os.path.join(tmp, "d5s.json"),
                daily5_plan_path=os.path.join(tmp, "d5p.json"), universe_path=os.path.join(tmp, "u.json"),
                tick_cache_dir=os.path.join(tmp, "tc"), log_dir=os.path.join(tmp, "lg"),
            )

            # 1) 10:30 이후 일반 후보(BASE)는 무조건 차단
            bot_dry.condition_picks["000660"] = {
                "code": "000660", "name": "일반종목", "cond_names": ["Traiding"], "active": True,
                "price": fin_px, "first_seen": t_afternoon.timestamp(), "last_seen": t_afternoon.timestamp(),
                "catalyst_tier": "BASE",
            }
            r_base = bot_dry.evaluate_entry_candidate(
                "000660", "일반종목", fin_px, df_120t, df_2m, df_daily, df_1m,
                now_dt=t_afternoon, now_ts=t_afternoon.timestamp(),
            )
            self.assertFalse(r_base["should_buy"])
            self.assertIn("골든타임 외", r_base["reason"])

            # 2) 장중 돌발재료 워커가 042700 신선 뉴스(8분전) + 3분 급증(380%) 포착 -> BREAKING_CATALYST 승격 (000660은 뉴스 없음)
            news_agent = RealtimeNewsAgent(cache_ttl_sec=45, init_ai=False)
            mock_news = MagicMock(status_code=200)
            mock_news.json.return_value = [
                {"items": [{"title": "한미반도체 대규모 수주 단독 공급 계약 체결", "datetime": fresh_dt}]}
            ]
            empty_news = MagicMock(status_code=200)
            empty_news.json.return_value = [{"items": []}]
            empty_prov = MagicMock()
            empty_prov.fetch_recent.return_value = []
            worker = IntradayDiscoveryWorker(
                bot_dry, news_agent=news_agent, dart_scanner=DartDisclosureScanner(providers=[empty_prov])
            )
            with patch(
                "MovingAveragelineTraid.execution.news_agent.requests.get",
                side_effect=lambda url, **kw: mock_news if "042700" in url else empty_news,
            ):
                poll_res = worker.poll_once(now_dt=t_afternoon, now_ts=t_afternoon.timestamp())
            self.assertEqual(poll_res["promoted"], ["042700"])
            self.assertEqual(bot_dry.priority_picks["042700"]["catalyst_tier"], "BREAKING_CATALYST")

            # 3) --dry-run에서는 10:30~14:20 BREAKING_CATALYST 진입 허용 (보수화 이격 1.5% 초과 시에는 과열 차단 확인)
            _seed_flow(bot_dry, "042700", fin_px, t_afternoon, n_ticks=34)
            df_overheat = _make_120t_sma10_60_bull_gc(entry_price=fin_px, day_str="2026-12-07", dip_mult=0.96)
            r_overheat = bot_dry.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_overheat, df_2m, df_daily, df_1m,
                now_dt=t_afternoon, now_ts=t_afternoon.timestamp(),
            )
            self.assertFalse(r_overheat["should_buy"])
            self.assertIn("OVERHEAT_BLOCK", r_overheat["reason"])

            r_dry = bot_dry.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m,
                now_dt=t_afternoon, now_ts=t_afternoon.timestamp(),
            )
            self.assertTrue(r_dry["should_buy"], f"예상 통과 실패: {r_dry}")

            # 4) --live 기본값(allow_live_breaking=False)에서는 10:30 이후 BREAKING_CATALYST 차단
            bot_live = Scalp120tBot(
                dry_run=False, allow_live_breaking=False, api=adapter, enable_ws=False, enable_market_filter=False,
                state_path=os.path.join(tmp, "st_live.json"), daily5_state_path=os.path.join(tmp, "d5s.json"),
                daily5_plan_path=os.path.join(tmp, "d5p.json"), universe_path=os.path.join(tmp, "u.json"),
                tick_cache_dir=os.path.join(tmp, "tc"), log_dir=os.path.join(tmp, "lg"),
            )
            bot_live.seed_priority_picks([dict(bot_dry.priority_picks["042700"])], now_ts=t_afternoon.timestamp())
            _seed_flow(bot_live, "042700", fin_px, t_afternoon, n_ticks=34)
            r_live_blocked = bot_live.evaluate_entry_candidate(
                "042700", "한미반도체", fin_px, df_120t, df_2m, df_daily, df_1m,
                now_dt=t_afternoon, now_ts=t_afternoon.timestamp(),
            )
            self.assertFalse(r_live_blocked["should_buy"])
            self.assertIn("골든타임 외", r_live_blocked["reason"])

    def test_05_kiwoom_client_quiet_windows_and_tr_parsers(self):
        self.assertTrue(is_global_rest_quiet_window(datetime(2026, 12, 7, 9, 0, 30)))
        self.assertTrue(is_global_rest_quiet_window(datetime(2026, 12, 7, 15, 35, 0)))
        self.assertFalse(is_global_rest_quiet_window(datetime(2026, 12, 7, 9, 3, 0)))

        # TokenManager 네트워크 없이 파서 유닛 테스트
        client = object.__new__(KiwoomRealClient)
        client.market_condition_api = MagicMock()
        client.rank_api = MagicMock()
        client.stock_info_api = MagicMock()
        client.theme_api = MagicMock()

        client.market_condition_api.after_hours_single_price_request_ka10087.return_value = {
            "return_code": 0,
            "ovt_sigpric_cur_prc": "15000",
            "ovt_sigpric_acc_trde_qty": "200000",
            "ovt_sigpric_flu_rt": "+4.50",
            "ovt_sigpric_buy_bid_tot_req": "50000",
            "ovt_sigpric_sel_bid_tot_req": "12000",
            "ovt_sigpric_buy_bid_qty_1": "25000",
            "ovt_sigpric_buy_bid_qty_4": "1000",
            "ovt_sigpric_buy_bid_qty_5": "1000",
            "ovt_sigpric_buy_bid_1": "15000",
        }
        ah = client.get_after_hours_single_price_ka10087("042700")
        self.assertEqual(ah["ah_tv_eok"], 30.0)
        self.assertFalse(ah["fake_bid_flag"])

        client.rank_api.top_expected_execution_change_rate_request_ka10029.return_value = {
            "return_code": 0,
            "exp_cntr_flu_rt_upper": [{
                "stk_cd": "042700", "stk_nm": "한미반도체", "exp_cntr_pric": "+20000",
                "base_pric": "19000", "flu_rt": "+5.26", "exp_cntr_qty": "200000",
                "sel_req": "10000", "buy_req": "25000", "sel_bid": "20050", "buy_bid": "20000",
            }],
        }
        exp = client.get_expected_execution_ranking_ka10029()
        self.assertEqual(len(exp), 1)
        self.assertEqual(exp[0]["exp_tv_eok"], 40.0)

    def test_06_layer1_theme_100pt_and_sector_rs_fallbacks(self):
        """Layer 1 테마/ETF 확장, 100점 스코어링, ka20003/ka20006 업종 RS 및 1·2차 폴백 검증."""
        from execution.overnight_market_radar import (
            KRX_THEME_KEYWORDS_BY_SECTOR,
            US_SECTOR_ETFS,
            score_theme_100pt,
        )
        from execution.sector_rs import (
            compute_intraday_sector_rs,
            compute_swing_sector_rs,
            evaluate_basket_fallback_rs,
            evaluate_theme_fallback_rs,
        )

        # 1) 누락 섹터·ETF 확장 확인
        self.assertIn("BOAT", US_SECTOR_ETFS["SHIPBUILDING_MRO"]["symbols"])
        self.assertIn("BOTZ", US_SECTOR_ETFS["ROBOTICS_PHYSICAL_AI"]["symbols"])
        self.assertIn("GRID", US_SECTOR_ETFS["POWER_GRID_INFRA"]["symbols"])
        self.assertIn("XLF", US_SECTOR_ETFS["FINANCE_VALUEUP"]["symbols"])
        self.assertIn("MRO", KRX_THEME_KEYWORDS_BY_SECTOR["SHIPBUILDING_MRO"])
        self.assertIn("피지컬AI", KRX_THEME_KEYWORDS_BY_SECTOR["ROBOTICS_PHYSICAL_AI"])

        # 2) 100점 스코어링 (정책 가산 +15 vs Trap 감점 -25)
        us_mock = {
            "SHIPBUILDING_MRO": {"available": True, "pct": 2.5, "threshold_pct": 1.0},
            "BIO_HEALTH": {"available": True, "pct": 1.5, "threshold_pct": 1.2},
        }
        s_policy = score_theme_100pt(
            matched_sectors=["SHIPBUILDING_MRO"],
            us_sectors=us_mock,
            krx_flu_rt=4.0,
            rank_in_theme=1,
            rising_ratio=0.75,
        )
        self.assertEqual(s_policy["policy_bonus"], 15.0)
        self.assertEqual(s_policy["trap_penalty"], 0.0)
        self.assertGreaterEqual(s_policy["theme_score"], 80.0)
        self.assertEqual(s_policy["tier"], "TIER_S")

        s_trap = score_theme_100pt(
            matched_sectors=["BIO_HEALTH"],
            us_sectors=us_mock,
            krx_flu_rt=1.0,
            rank_in_theme=2,
            rising_ratio=0.40,
        )
        self.assertEqual(s_trap["trap_penalty"], 25.0)
        self.assertLess(s_trap["theme_score"], s_policy["theme_score"])

        # 3) 스윙/장중 업종 RS 검증
        dates = pd.date_range("2026-11-01", periods=30, freq="B").strftime("%Y%m%d").tolist()
        df_b = pd.DataFrame({"date": dates, "close": [2500.0 + i * 2.0 for i in range(30)]})
        df_s_strong = pd.DataFrame({"date": dates, "close": [1000.0 + i * 15.0 for i in range(30)]})
        df_s_weak = pd.DataFrame({"date": dates, "close": [1000.0 - i * 4.0 for i in range(30)]})

        rs_strong = compute_swing_sector_rs(df_s_strong, df_b)
        rs_weak = compute_swing_sector_rs(df_s_weak, df_b)
        self.assertTrue(rs_strong["available"] and rs_strong["passed"])
        self.assertGreater(rs_strong["rs_swing"], 0.0)
        self.assertTrue(rs_weak["available"] and not rs_weak["passed"])

        intra = compute_intraday_sector_rs(1.20, 0.40, prev_rs_intra=0.50, threshold_pct=0.30)
        self.assertTrue(intra["passed"])

        # 4) 1차(ka90001) & 2차(바스켓) 폴백 검증
        fb1_ok = evaluate_theme_fallback_rs({"stk_num": 10, "rising_stk_num": 7, "flu_rt": 2.5}, bench_eff_pct=0.5)
        fb1_low = evaluate_theme_fallback_rs({"stk_num": 10, "rising_stk_num": 4, "flu_rt": 2.5}, bench_eff_pct=0.5)
        self.assertTrue(fb1_ok["passed"])
        self.assertFalse(fb1_low["passed"])

        fb2 = evaluate_basket_fallback_rs([(3.0, 500.0), (1.0, 200.0)], bench_eff_pct=0.5)
        self.assertTrue(fb2["passed"])

        # 5) KiwoomRealClient 업종 래퍼 파서 테스트
        client = object.__new__(KiwoomRealClient)
        client.sector_api = MagicMock()
        client.chart_api = MagicMock()
        client.chart_api.industry_daily_chart_request_ka20006.return_value = {
            "return_code": 0,
            "inds_dt_pole_qry": [
                {"dt": "20261211", "open_pric": "513976", "high_pric": "519266", "low_pric": "506408", "cur_prc": "506432", "trde_qty": "213598"},
                {"dt": "20261210", "open_pric": "500000", "high_pric": "510000", "low_pric": "495000", "cur_prc": "505000", "trde_qty": "180000"},
            ],
        }
        df_sec = client.get_sector_daily_chart_ka20006("001", base_dt="20261211")
        self.assertEqual(len(df_sec), 2)
        self.assertEqual(df_sec["date"].iloc[0], "20261210")
        self.assertAlmostEqual(float(df_sec["close"].iloc[-1]), 5064.32, places=2)



if __name__ == "__main__":
    unittest.main()
