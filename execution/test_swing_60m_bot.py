"""
test_swing_60m_bot.py - 60분봉 TEMA 5-20 전용 스윙 봇 단위/통합 검증 테스트
"""

import os
import sys
import time as _t
from datetime import datetime, timedelta
import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, CURRENT_DIR)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "real trading"))

from execution.indicators import (
    calculate_daily_seryek_gijun_lines,
    calculate_all_60m_indicators,
)
from execution.order_flow import (
    ExecutionStrengthEngine,
    classify_tick_direction,
    compute_c0_180_scale,
    get_session_info,
    is_auction_tick,
)
from execution.swing_60m_bot import (
    Swing60mBot,
    get_venue_session_state,
    get_open_stabilization_block,
    get_rvp_entry_requirements,
    inject_live_price_60m,
    evaluate_60m_signals,
    evaluate_60m_exit,
    score_60m_entry_candidate,
)


def _warmup_rvp(bot, code: str, now_dt: datetime, is_nxt: bool = False, price: float = 51200.0, qty: int = 300, n_ticks: int = 6):
    now_ts = now_dt.timestamp()
    for i in range(n_ticks):
        t_tick = now_ts - 90.0 + i * (80.0 / max(1, n_ticks - 1))
        tm_s = datetime.fromtimestamp(t_tick).strftime("%H%M%S")
        bot.strength_engine.on_tick(
            {
                "code": code,
                "price": price,
                "qty": qty,
                "raw_15": f"+{qty}",
                "accum_volume": 10000 + i * qty,
                "gangdo": 135.0,
                "time": tm_s,
            },
            v_ref_1m=2_500_000.0,
            now_ts=t_tick,
            is_nxt=is_nxt,
            prior_5d_1m_amt=2_500_000.0,
        )


def _make_daily_df(closes, base_tv_m=1000.0, start_dt=datetime(2026, 9, 13)):
    rows = []
    for i, c in enumerate(closes):
        dt = (start_dt + timedelta(days=i)).strftime("%Y%m%d")
        tv = base_tv_m * (3.5 if i == len(closes) - 1 else 1.0)
        rows.append({
            "date": dt,
            "open": c * 0.99,
            "high": c * 1.02,
            "low": c * 0.98,
            "close": float(c),
            "volume": int((tv * 1_000_000) / max(1.0, c)),
            "trde_prica": tv,
        })
    return pd.DataFrame(rows)


def _make_60m_df(closes, start_dt=datetime(2026, 11, 20, 9, 0)):
    rows = []
    ts = start_dt
    for c in closes:
        rows.append({
            "time": ts,
            "open": float(c) * 0.998,
            "high": float(c) * 1.005,
            "low": float(c) * 0.995,
            "close": float(c),
            "volume": 50000.0,
        })
        ts += timedelta(hours=1)
    return pd.DataFrame(rows).set_index("time")


def test_venue_session_rules():
    wed_0830 = datetime(2026, 11, 25, 8, 30, 0)
    ok_n, _, ex_n = get_venue_session_state("NXT", wed_0830)
    ok_k, _, ex_k = get_venue_session_state("KRX", wed_0830)
    assert ok_n and ex_n == "NXT", f"08:30 NXT failed: {(ok_n, ex_n)}"
    assert (not ok_k) and ex_k == "", f"08:30 KRX must wait until 09:00: {(ok_k, ex_k)}"

    wed_0915 = datetime(2026, 11, 25, 9, 15, 0)
    ok_n2, _, ex_n2 = get_venue_session_state("NXT", wed_0915)
    ok_k2, _, ex_k2 = get_venue_session_state("KRX", wed_0915)
    assert ok_n2 and ex_n2 == "KRX"
    assert ok_k2 and ex_k2 == "KRX"

    # 15:19:30 KRX 종가 동시호가 차단 -> 15:40:00 애프터장 재개 검증
    wed_151929 = datetime(2026, 11, 25, 15, 19, 29)
    wed_151930 = datetime(2026, 11, 25, 15, 19, 30)
    wed_152500 = datetime(2026, 11, 25, 15, 25, 0)
    wed_154000 = datetime(2026, 11, 25, 15, 40, 0)
    assert get_venue_session_state("KRX", wed_151929)[0] is True
    assert get_venue_session_state("NXT", wed_151929)[0] is True
    assert get_venue_session_state("KRX", wed_151930)[0] is False
    assert get_venue_session_state("NXT", wed_151930)[0] is False
    assert get_venue_session_state("KRX", wed_152500)[0] is False
    assert get_venue_session_state("NXT", wed_152500)[0] is False
    assert get_venue_session_state("NXT", wed_154000) == (True, "NXT 애프터마켓(15:40~20:00)", "NXT")
    assert get_venue_session_state("KRX", wed_154000) == (True, "SOR 애프터마켓(15:40~20:00)", "SOR")

    wed_1630 = datetime(2026, 11, 25, 16, 30, 0)
    ok_n3, _, ex_n3 = get_venue_session_state("NXT", wed_1630)
    ok_k3, _, ex_k3 = get_venue_session_state("KRX", wed_1630, allow_krx_aftermarket=True)
    ok_k3_off, _, _ = get_venue_session_state("KRX", wed_1630, allow_krx_aftermarket=False)
    assert ok_n3 and ex_n3 == "NXT"
    assert ok_k3 and ex_k3 == "SOR"
    assert not ok_k3_off

    sat = datetime(2026, 11, 28, 10, 0, 0)
    assert not get_venue_session_state("NXT", sat)[0]
    print("PASS test_venue_session_rules")


def test_daily_seryek_gijun_formula():
    # Build >70 bars: uptrend -> peak K -> pullback -> bounce breaking previous gijun M with sma5 > M
    closes = (
        [10000 + i * 100 for i in range(65)]   # up to 16400 (5>20>60정배열)
        + [16800, 17200, 17000, 16200, 15400]  # peak K1=17200, then lower K=17000 -> gijun=17200
        + [15000, 15600, 16400, 17400, 17800, 18100, 18400]  # SMA5 crosses above 17200 -> seryek set
    )
    df = _make_daily_df(closes)
    m = calculate_daily_seryek_gijun_lines(df)
    assert m["gijun"] == 17200.0, f"expected gijun=17200, got {m['gijun']}"
    assert m["seryek"] > 17000.0, f"expected seryek > 17000, got {m['seryek']}"
    assert m["sma3_gt_5"] is True
    assert round(m["tv_ratio_pct"]) == 350, f"expected 350%, got {m['tv_ratio_pct']}"
    print("PASS test_daily_seryek_gijun_formula")


def test_60m_tema_gc_and_live_injection():
    # Steady base (30 bars) -> accelerating drop (TEMA5 < TEMA20) -> sharp turnaround crossing upward on final bar
    closes = [10000.0] * 30 + [9900, 9750, 9550, 9320, 9080, 8860, 8720, 8680, 8760, 8920]
    base_time = datetime(2026, 11, 25, 9, 0)
    df = _make_60m_df(closes, start_dt=base_time)

    last_bar_time = df.index[-1].to_pydatetime()
    same_hour = last_bar_time.replace(minute=30)
    next_hour = last_bar_time + timedelta(hours=1, minutes=10)

    df_same = inject_live_price_60m(df, current_price=9050.0, now_dt=same_hour)
    df_next = inject_live_price_60m(df, current_price=9050.0, now_dt=next_hour)
    assert len(df_same) == len(df), "Same-hour update must not append a bar"
    assert len(df_next) == len(df) + 1, "Next-hour live injection must append a bar"
    assert df_next.iloc[-2]["close"] == 8920.0, "Prior completed bar close must stay preserved"

    sig = evaluate_60m_signals(df, current_price=9050.0, now_dt=next_hour)
    assert sig["valid"] and sig["is_gc_bull"] and sig["is_entry_gc_ready"], f"Expected fresh 60m GC: {sig}"
    sig_chased = evaluate_60m_signals(df, current_price=9250.0, now_dt=next_hour)
    assert sig_chased["is_gc_bull"] and not sig_chased["is_entry_gc_ready"], "Over-chased +3% GC must be blocked"

    # 프리마켓/장초반에서 직전봉(8,920) 대비 +3.3%(9,215) 부근에서야 비로소 TEMA5>TEMA20 교차하는 깊은 역배열 반등 재현:
    # P_cross 기준 과추격 판정으로 교차 직후(+0.5% past cross)는 정상 진입, 교차점 대비 +3.5% 급등 스파이크는 차단!
    closes_deep = [10000.0] * 30 + [9900, 9750, 9550, 9320, 9080, 8860, 8700, 8620, 8640, 8680]
    df_deep = _make_60m_df(closes_deep, start_dt=base_time)
    next_deep = df_deep.index[-1].to_pydatetime() + timedelta(hours=1, minutes=5)
    # 8,680 -> ~9,020(+3.9%) 근처에서 교차 발생: 9,060은 교차 직후라 진입 허용되어야 함
    sig_deep_ok = evaluate_60m_signals(df_deep, current_price=9060.0, now_dt=next_deep)
    assert sig_deep_ok["is_gc_bull"] and sig_deep_ok["gc_bars_ago"] == 0 and sig_deep_ok["is_entry_gc_ready"], (
        f"Premarket crossover at +3.9% over prior close (but <+1% past exact P_cross) must NOT be branded GC지남: {sig_deep_ok}"
    )
    sig_deep_spike = evaluate_60m_signals(df_deep, current_price=9450.0, now_dt=next_deep)
    assert sig_deep_spike["is_gc_bull"] and not sig_deep_spike["is_entry_gc_ready"], (
        f"Over-chased +4%+ above exact P_cross must still be blocked: {sig_deep_spike}"
    )
    print("PASS test_60m_tema_gc_and_live_injection")


def test_exit_60m_dc_and_no_backup_gijun():
    # 1) Backup downside gijun exit REMOVED: crossing below gijun_60m while TEMA 5-20 stays GC must NOT trigger premature sell
    sig_bull_above_to_below = {
        "valid": True,
        "price": 9900.0,
        "tema5": 10200.0,
        "tema20": 10100.0,
        "gap_pct": 0.99,
        "gijun_60m": 10000.0,
        "is_gc_bull": True,
        "dc_sell_signal": False,
        "dc_reason": "",
    }
    sell_no, _, _ = evaluate_60m_exit(sig_bull_above_to_below, 9900.0, was_above_60m_gijun=False, gijun_buffer_pct=0.002)
    assert not sell_no, "Must not false-trigger when never crossed above gijun"

    sell_below_kept, reason_kept, _ = evaluate_60m_exit(
        sig_bull_above_to_below,
        9900.0,
        was_above_60m_gijun=True,
        gijun_buffer_pct=0.002,
        entry_price=9800.0,
        ref_gijun_60m=10000.0,
    )
    assert not sell_below_kept, f"Downside gijun crossing while TEMA5>20 must NOT sell prematurely: {reason_kept}"

    # 2) Primary 60m TEMA 5-20 DC always triggers
    sig_dc = dict(sig_bull_above_to_below, dc_sell_signal=True, dc_reason="60분봉 TEMA 5-20 실시간 데드크로스(-0.20%)")
    sell_dc, reason_dc, _ = evaluate_60m_exit(sig_dc, 10050.0, was_above_60m_gijun=True)
    assert sell_dc and "데드크로스" in reason_dc
    print("PASS test_exit_60m_dc_and_no_backup_gijun")


def test_9stock_leader_ranking():
    leader_daily = {"tv_ratio_pct": 520.0, "today_tv_eok": 450.0, "dist_gijun_pct": 1.2, "dist_seryek_pct": 2.5, "sma3_gt_5": True}
    laggard_daily = {"tv_ratio_pct": 95.0, "today_tv_eok": 40.0, "dist_gijun_pct": -18.0, "dist_seryek_pct": -22.0, "sma3_gt_5": False}
    sig_strong = {"t5_slope": 250.0}
    sig_weak = {"t5_slope": 5.0}
    s1 = score_60m_entry_candidate(18.5, leader_daily, sig_strong, {"rvp_valid": True, "rvp60": 165.0, "rvp180": 140.0})
    s2 = score_60m_entry_candidate(2.5, laggard_daily, sig_weak, {"rvp_valid": True, "rvp60": 95.0, "rvp180": 90.0})
    assert s1["total"] > s2["total"] + 30.0, f"Leader should strongly outscore laggard: {s1} vs {s2}"
    s_unwarmed = score_60m_entry_candidate(18.5, leader_daily, sig_strong, {"rvp_valid": False, "rvp60": 100.0, "rvp180": 100.0})
    assert s_unwarmed["score_flow"] == 5.0, f"Unwarmed rvp_valid=False must get 0 RVP pts (only slope 5): {s_unwarmed}"
    print(f"PASS test_9stock_leader_ranking (leader={s1['total']}, laggard={s2['total']})")


def _make_seryek_gc_60m_closes():
    """60m 급등관문선·기준선 위 + 세력선 돌파 + TEMA5>20(직전 51,200 실시간봉에서 세력선 돌파 완성) 테스트용 60분봉 시계열"""
    return (
        [42000.0 + i * 110.0 for i in range(60)]  # 0..59: 42,000 -> 48,490 (5>20>60 정배열 형성)
        + [48900.0, 49200.0, 48600.0]             # 60..62: 피크 49,200 -> 기준선=49,200
        + [47500.0, 46500.0, 46000.0, 46200.0, 47000.0, 48200.0, 48900.0, 49000.0, 49100.0, 49150.0]
        # 63..72(73봉): TEMA5<TEMA20 눌림 후 49,150 회복 (SMA5=48,870 <= 기준선 49,200),
        # 다음 실시간 봉(cur_px=51,200)에서 SMA5=49,470 > 49,200으로 세력선(49,470) 생성 & 종가 상향 돌파!
    )


class _FakeAPI:
    def __init__(self):
        self.holdings = {
            "042510": {"name": "라온시큐어", "qty": 1, "buy_price": 19050.0, "current_price": 19200.0},
            "323280": {"name": "태성", "qty": 1, "buy_price": 51300.0, "current_price": 52000.0},
            "181710": {"name": "NHN", "qty": 1, "buy_price": 60200.0, "current_price": 61000.0},
        }
        self.cash_100 = 4_490_000.0
        self.orders = []
        self.unfilled = []
        self.state_mode = "BUY_READY"  # switches to "SELL_READY" on second phase

        base_d = [40000 + i * 100 for i in range(65)] + [48000, 49000, 48500, 47000, 46000] + [45500, 46500, 48000, 50500, 52000]
        self.daily_df = _make_daily_df(base_d)

        # 60m 급등관문선·기준선 위 세력선 돌파 + TEMA5>20(태성/라온시큐어) vs 하락 DC(NHN)
        gc_closes = _make_seryek_gc_60m_closes()
        dc_closes = [50000.0] * 30 + [50800, 51900, 53200, 54500, 55000, 54200, 53100, 51800, 50500, 49500]
        self.m60_gc = _make_60m_df(gc_closes, start_dt=datetime(2026, 11, 20, 9, 0))
        self.m60_dc = _make_60m_df(dc_closes, start_dt=datetime(2026, 11, 24, 9, 0))

    def get_account_holdings(self):
        return {k: dict(v) for k, v in self.holdings.items()}

    def get_unexecuted_orders(self):
        return list(self.unfilled)

    def get_orderable_cash_100pct(self):
        return self.cash_100

    def get_daily_candles(self, code):
        return self.daily_df.copy()

    def get_60m_candles(self, code):
        if self.state_mode == "SELL_READY" and code == "323280":
            return self.m60_dc.copy()
        if code in ("323280", "042510"):
            return self.m60_gc.copy()
        return self.m60_dc.copy()

    def place_buy_order(self, code, qty, price, order_type="00", exchange_override=None):
        self.orders.append(("BUY", code, qty, price, order_type, exchange_override))
        return "ORD_BUY_1"

    def place_sell_order(self, code, qty, price, order_type="00", exchange_override=None):
        self.orders.append(("SELL", code, qty, price, order_type, exchange_override))
        return "ORD_SELL_1"


def test_mocked_full_cycle_marker_preservation():
    fake_api = _FakeAPI()
    bot = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api)
    bot._clear_active_position()

    # 1) At 08:30 Thursday premarket: 라온시큐어(KRX) must be blocked; 태성(NXT) buys 100% cash with NXT limit
    dt_0830 = datetime(2026, 11, 26, 8, 30, 0)
    now_epoch = _t.time()
    bot.live_ticks["323280"] = {"price": 51200.0, "ts": now_epoch}
    bot.live_ticks["042510"] = {"price": 19200.0, "ts": now_epoch}
    bot.live_ticks["181710"] = {"price": 49500.0, "ts": now_epoch}
    for cd in ("323280", "042510", "181710"):
        bot.live_orderbooks[cd] = {"ask1": bot.live_ticks[cd]["price"], "bid1": bot.live_ticks[cd]["price"], "ts": now_epoch}
    _warmup_rvp(bot, "323280", dt_0830, is_nxt=True, price=51200.0)

    bot.run_cycle(now_dt=dt_0830)
    assert len(fake_api.orders) == 1, f"Expected exactly 1 buy order at 08:30, got {fake_api.orders}"
    side, code, qty, px, otype, ex = fake_api.orders[0]
    assert side == "BUY" and code == "323280" and otype == "00" and ex == "NXT"
    exp_qty_49 = int((4_490_000.0 * 0.49) // px)
    assert qty == exp_qty_49 and qty >= 40, f"Expected default 49% slot buy qty ({exp_qty_49}), got {qty}"
    assert bot.state["pending_buy"]["marker_qty"] == 1

    # 2) Simulate fill completion -> active_code=323280, held = 1 + qty
    fake_api.holdings["323280"]["qty"] = 1 + qty
    dt_0915 = dt_0830.replace(hour=9, minute=15)
    bot.run_cycle(now_dt=dt_0915)
    assert bot.state["active_code"] == "323280" and bot.state["bot_qty"] == qty and bot.state["marker_qty"] == 1

    # 3) Switch 태성 60m to DC at 09:25 -> bot sells EXACT `qty` (NOT qty+1!), using KRX market order "03"
    fake_api.state_mode = "SELL_READY"
    bot._m60_cache.clear()
    bot.live_ticks["323280"] = {"price": 49500.0, "ts": _t.time()}
    dt_0925 = dt_0830.replace(hour=9, minute=25)
    bot.run_cycle(now_dt=dt_0925)
    assert len(fake_api.orders) == 2, f"Expected sell order at 09:25, got {fake_api.orders}"
    s_side, s_code, s_qty, _, s_type, s_ex = fake_api.orders[1]
    assert s_side == "SELL" and s_code == "323280" and s_qty == qty, f"Must preserve 1-share marker! sell={s_qty}, bot={qty}"
    assert s_type == "03" and s_ex == "KRX", f"Regular session sell must be market order '03' KRX: {(s_type, s_ex)}"

    # 4) Simulate sell filled leaving 1 share marker -> bot clears slot back to IDLE & marks sold_today
    fake_api.holdings["323280"]["qty"] = 1
    bot.run_cycle(now_dt=dt_0925)
    assert bot.state["active_code"] is None and bot.state["bot_qty"] == 0
    assert "323280" in bot.state.get("sold_today", []) and bot.state.get("sold_today_date") == "20261126"
    bot._clear_active_position()
    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print(f"PASS test_mocked_full_cycle_marker_preservation (bought/sold {qty}주, preserved 1주 marker)")


def test_kiwoom_unfilled_oso_parsing():
    from kiwoom_client import KiwoomRealClient

    class _DummyAcc:
        def unfilled_orders_request_ka10075(self, **kwargs):
            return {
                "oso": [
                    {
                        "ord_no": "0561004",
                        "stk_cd": "088280",
                        "stk_nm": "쏘닉스",
                        "io_tp_nm": "+매수",
                        "oso_qty": "1",
                        "ord_pric": "3645",
                        "tm": "171909",
                        "stex_tp_txt": "SOR",
                    }
                ],
                "return_code": 0,
            }

    client = KiwoomRealClient.__new__(KiwoomRealClient)
    client.account_api = _DummyAcc()
    out = client.get_unfilled_orders()
    assert len(out) == 1 and out[0]["code"] == "088280" and out[0]["unfilled_qty"] == 1 and out[0]["exchange"] == "SOR"
    print("PASS test_kiwoom_unfilled_oso_parsing")


def test_swing60m_condition_search_regular_and_fallback():
    class _DummyWS:
        target_condition_map = {"12": "Swing60m"}

    class _FakeAPIWithExtGC(_FakeAPI):
        def get_60m_candles(self, code):
            if code == "005930":
                return self.m60_gc.copy()
            return super().get_60m_candles(code)

    fake_api = _FakeAPIWithExtGC()
    bot = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api, condition_name="Swing60m")
    bot._clear_active_position()
    bot.ws_client = _DummyWS()

    dt_0930 = datetime(2026, 11, 26, 9, 30, 0)
    now_epoch = _t.time()
    for cd, px in [("323280", 51200.0), ("042510", 51200.0), ("181710", 49500.0), ("005930", 51200.0)]:
        bot.live_ticks[cd] = {"price": px, "ts": now_epoch}
        bot.live_orderbooks[cd] = {"ask1": px, "bid1": px, "ts": now_epoch}

    # 1) 정규장(09:30)에 Swing60m 등록되어 있지만 323280/042510 모두 아직 미편입 -> 매수 차단(관망)
    bot.run_cycle(now_dt=dt_0930)
    assert len(fake_api.orders) == 0, f"Must wait while Swing60m has 0 active matches: {fake_api.orders}"

    # 2) Swing60m 에 비-마커 0주 외부 종목(005930, 심지어 60m GC)이 편입돼도 감시풀 합류 및 매수 절대 차단!
    bot._on_cond_insert("005930", "Swing60m")
    uni = bot._get_watched_universe(fake_api.get_account_holdings())
    assert "005930" not in uni, f"0-share uncurated stock must NEVER enter watched universe: {list(uni)}"
    bot.run_cycle(now_dt=dt_0930)
    assert len(fake_api.orders) == 0, f"0-share stock from Swing60m must never be bought: {fake_api.orders}"

    # 3) 기존 감시 마커 라온시큐어(042510)가 Swing60m 편입 + 워밍업 완료 시 라온시큐어 즉시 풀매수
    bot._on_cond_insert("042510", "Swing60m")
    _warmup_rvp(bot, "042510", dt_0930, is_nxt=False, price=51200.0)
    bot.run_cycle(now_dt=dt_0930)
    assert len(fake_api.orders) == 1 and fake_api.orders[0][1] == "042510", f"Expected 042510 entry via Swing60m: {fake_api.orders}"

    # 4) 장전/폴백 검증: 08:30에 전일종가 이하(-1.0%) 종목은 폴백 필터에 걸리고, 전일종가 초과+SMA3>5 종목만 매수
    fake_api2 = _FakeAPI()
    bot2 = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api2, condition_name="Swing60m")
    bot2._clear_active_position()
    dt_0830 = datetime(2026, 11, 26, 8, 30, 0)
    _warmup_rvp(bot2, "323280", dt_0830, is_nxt=True, price=51200.0)
    # 323280 live price 50000 < prev_close 50500 (전일종가 이하) -> 폴백 필터 차단
    bot2.live_ticks["323280"] = {"price": 50000.0, "ts": now_epoch}
    bot2.live_orderbooks["323280"] = {"ask1": 50000.0, "bid1": 50000.0, "ts": now_epoch}
    bot2.live_ticks["181710"] = {"price": 49500.0, "ts": now_epoch}
    bot2.live_orderbooks["181710"] = {"ask1": 49500.0, "bid1": 49500.0, "ts": now_epoch}
    bot2.run_cycle(now_dt=dt_0830)
    assert len(fake_api2.orders) == 0, f"Premarket fallback must filter day_ret <= 0: {fake_api2.orders}"

    # 다시 전일종가 초과(51200 > 50500) + SMA3>5 -> NXT 프리마켓 매수 정상 동작
    bot2.live_ticks["323280"] = {"price": 51200.0, "ts": now_epoch}
    bot2.live_orderbooks["323280"] = {"ask1": 51200.0, "bid1": 51200.0, "ts": now_epoch}
    bot2.run_cycle(now_dt=dt_0830)
    assert len(fake_api2.orders) == 1 and fake_api2.orders[0][1] == "323280"

    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print("PASS test_swing60m_condition_search_regular_and_fallback")


def test_swing60m_cond_delete_does_not_affect_exit():
    class _DummyWS:
        target_condition_map = {"12": "Swing60m"}

    fake_api = _FakeAPI()
    fake_api.holdings["323280"]["qty"] = 86
    bot = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api, condition_name="Swing60m")
    bot._clear_active_position()
    bot.ws_client = _DummyWS()
    bot.state.update({
        "active_code": "323280",
        "active_name": "태성",
        "marker_qty": 1,
        "bot_qty": 85,
        "entry_price": 51200.0,
        "was_above_60m_gijun": False,
    })
    bot._save_state()

    # 1) 보유 중 Swing60m 조건식 이탈('D') 발생해도 60m GC 유지 중이면 조기 청산 금지 & 슬롯 유지
    bot._on_cond_insert("323280", "Swing60m")
    bot._on_cond_delete("323280", "Swing60m")
    assert bot.cond_picks["323280"]["active"] is False

    dt_1015 = datetime(2026, 11, 26, 10, 15, 0)
    bot.live_ticks["323280"] = {"price": 51300.0, "ts": _t.time()}
    bot.live_orderbooks["323280"] = {"ask1": 51300.0, "bid1": 51300.0, "ts": _t.time()}
    bot.run_cycle(now_dt=dt_1015)
    assert len(fake_api.orders) == 0 and bot.state["active_code"] == "323280"

    # 2) 이후 실제 60m TEMA 5-20 데드크로스 발생 시 마커 1주 남기고 85주 정상 전량 매도
    fake_api.state_mode = "SELL_READY"
    bot._m60_cache.clear()
    bot.live_ticks["323280"] = {"price": 49500.0, "ts": _t.time()}
    bot.run_cycle(now_dt=datetime(2026, 11, 26, 10, 25, 0))
    assert len(fake_api.orders) == 1
    s_side, s_code, s_qty, _, _, _ = fake_api.orders[0]
    assert s_side == "SELL" and s_code == "323280" and s_qty == 85

    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print("PASS test_swing60m_cond_delete_does_not_affect_exit")


def test_order_flow_auction_gap_ka10003_and_c0_180():
    # 1) k(T_eff) 0/0 guard & monotonic scaling
    assert compute_c0_180_scale(0.0) == 1.0
    assert compute_c0_180_scale(0.05) == 1.0
    assert compute_c0_180_scale(0.1) == 1.0
    k60 = compute_c0_180_scale(60.0)
    k180 = compute_c0_180_scale(180.0)
    assert 1.20 < k60 < 1.28 and 1.65 < k180 < 1.78, f"Unexpected k(T_eff): {k60}, {k180}"

    # classify_tick_direction signed integer symmetry
    assert classify_tick_direction(100, price=1000, prev_price=1000) is True
    assert classify_tick_direction(-100, price=1000, prev_price=1000) is False

    # NXT 08:00:01 continuous open must NOT be rejected; KRX 09:00:15 first tick MUST be rejected
    assert is_auction_tick("080001", accum_vol=100, tick_qty=100, is_nxt=True, first_session_tick=True) is False
    assert is_auction_tick("090015", accum_vol=50000, tick_qty=49000, is_nxt=False, first_session_tick=True) is True

    # 2) Bug ①: Gap Recovery must NOT swallow 09:00:15 opening auction block after premarket!
    eng = ExecutionStrengthEngine()
    t_0848 = datetime(2026, 11, 26, 8, 48, 0).timestamp()
    eng.on_tick({"code": "323280", "price": 50000, "qty": 10, "raw_15": "+10", "accum_volume": 100, "time": "084800"}, v_ref_1m=10_000_000, now_ts=t_0848, is_nxt=True)
    # KRX 09:00:15 opening print jumps accum_volume 100 -> 50000 (auction)
    t_090015 = datetime(2026, 11, 26, 9, 0, 15).timestamp()
    eng.on_tick({"code": "323280", "price": 52000, "qty": 49000, "raw_15": "+49000", "accum_volume": 50000, "gangdo": 180.0, "time": "090015"}, v_ref_1m=100_000_000, now_ts=t_090015, is_nxt=False, prior_5d_1m_amt=100_000_000)
    st = eng.get_state("323280")
    assert st.tick_count == 0 and st.b_60 == 0.0 and st.s_60 == 0.0, f"Opening auction leaked into RVP! {st.tick_count}, {st.b_60}"

    # Now continuous KRX ticks from 09:00:40..09:01:20 (t_eff = 45s >= 30s)
    for i in range(6):
        ti = (datetime(2026, 11, 26, 9, 0, 40) + timedelta(seconds=i * 8)).timestamp()
        eng.on_tick({"code": "323280", "price": 52100, "qty": 100, "raw_15": "+100", "accum_volume": 50000 + (i + 1) * 100, "time": datetime.fromtimestamp(ti).strftime("%H%M%S")}, v_ref_1m=100_000_000, now_ts=ti, is_nxt=False, prior_5d_1m_amt=100_000_000)
    m_open = eng.evaluate_entry_strength("323280", df_1m=None, v_ref_1m=100_000_000, now_ts=datetime(2026, 11, 26, 9, 1, 20).timestamp(), is_nxt=False, prior_5d_1m_amt=100_000_000)
    assert m_open["rvp_valid"] is True and m_open["live_ticks"] == 6
    assert abs(m_open["c0_180"] / m_open["c0"] - compute_c0_180_scale(45.0)) < 1e-6

    # 3) Bug ③ & Detail #2: ka10003 at 08:03 rejects yesterday 19:59 & uses tick_ts decay
    eng2 = ExecutionStrengthEngine()
    t_0803 = datetime(2026, 11, 26, 8, 3, 0).timestamp()
    sample_ticks = [
        {"price": 50000, "qty": 500, "raw_15": "+500", "time": "195950", "accum_volume": 90000},   # 전일 애프터 -> 반드시 폐기!
        {"price": 50000, "qty": 200, "raw_15": "+200", "time": "080010", "accum_volume": 200},     # 170초 전 매수 (감쇠됨)
        {"price": 50000, "qty": 200, "raw_15": "-200", "time": "080255", "accum_volume": 400},     # 5초 전 매도 (신선함)
    ]
    cnt = eng2.seed_from_ka10003("181710", sample_ticks, v_ref_1m=20_000_000, now_ts=t_0803, is_nxt=True, prior_5d_1m_amt=20_000_000)
    assert cnt == 2, f"Yesterday 19:59 tick must be rejected (expected 2, got {cnt})"
    st2 = eng2.get_state("181710")
    assert st2.s_60 > st2.b_60 * 5.0, f"08:02:55 sell must heavily outweigh decayed 08:00:10 buy: s60={st2.s_60}, b60={st2.b_60}"

    # Verify 08:20 smooth Bayesian v_ref blend eliminates step cliff
    eng3 = ExecutionStrengthEngine()
    for m_idx in range(19):
        eng3.on_1m_bar_closed("099320", 3_000_000.0, now_ts=datetime(2026, 11, 26, 8, m_idx + 1, 0).timestamp())
    v_19 = eng3._get_effective_v_ref(eng3.get_state("099320"), 0.0, 20_000_000.0, datetime(2026, 11, 26, 8, 19, 30).timestamp(), is_nxt=True)[0]
    eng3.on_1m_bar_closed("099320", 3_000_000.0, now_ts=datetime(2026, 11, 26, 8, 20, 0).timestamp())
    v_20 = eng3._get_effective_v_ref(eng3.get_state("099320"), 0.0, 20_000_000.0, datetime(2026, 11, 26, 8, 20, 30).timestamp(), is_nxt=True)[0]
    assert abs(v_20 - v_19) / max(1.0, v_19) < 0.05, f"v_ref must not cliff jump at bar 20: {v_19} -> {v_20}"
    print("PASS test_order_flow_auction_gap_ka10003_and_c0_180")


def test_gc_zero_chase_and_hard_gate_blackout():
    # 1) Bug ②: gc_bars_ago == 0 spike (+8.8%) must NOT bypass max_chase_pct as 0.0%
    base_closes = [10000.0] * 35 + [9800, 9600, 9400, 9200, 9100]  # still TEMA5 < TEMA20 up to iloc[-1]
    df_60 = _make_60m_df(base_closes, start_dt=datetime(2026, 11, 24, 9, 0))
    next_hr = df_60.index[-1].to_pydatetime() + timedelta(hours=1, minutes=5)
    sig_spike = evaluate_60m_signals(df_60, current_price=9900.0, now_dt=next_hr)
    assert sig_spike["is_gc_bull"] and sig_spike["gc_bars_ago"] == 0
    assert sig_spike["price_vs_gc_pct"] > 7.0 and not sig_spike["is_entry_gc_ready"], (
        f"gc_bars_ago==0 +8.8% spike must be blocked by max_chase_pct! {sig_spike}"
    )

    # 2) Opening stabilization blackout (08:01 NXT, 09:01 KRX)
    assert get_open_stabilization_block(datetime(2026, 11, 26, 8, 1, 0), "NXT")[0] is True
    assert get_open_stabilization_block(datetime(2026, 11, 26, 9, 1, 0), "KRX")[0] is True
    assert get_open_stabilization_block(datetime(2026, 11, 26, 8, 4, 0), "NXT")[0] is False

    # 3) Detail #3 Hard Gate: unwarmed (3 ticks < 5) must block even with 60m GC; warmed & 08:01 blackout also blocked
    fake_api = _FakeAPI()
    bot = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api)
    bot._clear_active_position()
    dt_0830 = datetime(2026, 11, 26, 8, 30, 0)
    now_epoch = _t.time()
    bot.live_ticks["323280"] = {"price": 51200.0, "ts": now_epoch}
    bot.live_ticks["042510"] = {"price": 19200.0, "ts": now_epoch}
    bot.live_ticks["181710"] = {"price": 49500.0, "ts": now_epoch}
    for cd in ("323280", "042510", "181710"):
        bot.live_orderbooks[cd] = {"ask1": bot.live_ticks[cd]["price"], "bid1": bot.live_ticks[cd]["price"], "ts": now_epoch}

    # Only 3 ticks -> Hard Gate must block
    _warmup_rvp(bot, "323280", dt_0830, is_nxt=True, n_ticks=3)
    bot.run_cycle(now_dt=dt_0830)
    assert len(fake_api.orders) == 0, f"Hard Gate must block < 5 ticks unwarmed stock: {fake_api.orders}"

    # Fully warmed at 08:01 -> blocked by opening stabilization blackout
    dt_0801 = datetime(2026, 11, 26, 8, 1, 0)
    _warmup_rvp(bot, "323280", dt_0801, is_nxt=True, n_ticks=6)
    bot.run_cycle(now_dt=dt_0801)
    assert len(fake_api.orders) == 0, f"Must block 08:01 opening blackout: {fake_api.orders}"

    # Decelerating sell shock (buy early then sudden big sell -> RVP60 < 75%) -> blocked even when warmed
    fake_api_dump = _FakeAPI()
    bot_dump = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api_dump)
    bot_dump._clear_active_position()
    for cd, px in [("323280", 51200.0), ("042510", 19200.0), ("181710", 49500.0)]:
        bot_dump.live_ticks[cd] = {"price": px, "ts": now_epoch}
        bot_dump.live_orderbooks[cd] = {"ask1": px, "bid1": px, "ts": now_epoch}
    base_t = dt_0830.timestamp()
    for i in range(4):
        bot_dump.strength_engine.on_tick({"code": "323280", "price": 51200, "qty": 50, "raw_15": "+50", "accum_volume": 1000 + i * 50, "time": "082800"}, v_ref_1m=2_500_000, now_ts=base_t - 100.0 + i * 10.0, is_nxt=True, prior_5d_1m_amt=2_500_000)
    for j in range(3):
        bot_dump.strength_engine.on_tick({"code": "323280", "price": 51200, "qty": 300, "raw_15": "-300", "accum_volume": 1300 + j * 300, "time": "082955"}, v_ref_1m=2_500_000, now_ts=base_t - 5.0 + j, is_nxt=True, prior_5d_1m_amt=2_500_000)
    bot_dump.run_cycle(now_dt=dt_0830)
    assert len(fake_api_dump.orders) == 0, f"Deceleration/dump RVP filter must block entry: {fake_api_dump.orders}"

    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print("PASS test_gc_zero_chase_and_hard_gate_blackout")


def test_3m_early_turnover_scoring_and_time_tiered_rvp_hurdles():
    # 1) 일봉 날짜 불일치(08:03 프리마켓 등 오늘 일봉 미생성) 시 어제 거래대금 오독 차단
    base_d = [40000 + i * 100 for i in range(65)] + [48000, 49000, 48500, 47000, 46000] + [45500, 46500, 48000, 50500, 52000]
    df_prev = _make_daily_df(base_d, start_dt=datetime(2026, 9, 13))  # last_dt = 20261126
    m_pre = calculate_daily_seryek_gijun_lines(df_prev, current_price=52500.0, as_of_date="20261127")
    assert m_pre["today_tv_is_live"] is False and m_pre["today_tv_eok"] == 0.0, f"Must not misread yesterday TV at premarket: {m_pre}"

    # 2) 09:03 정규장 초반 3분 스코어링: 일봉은 15%(15억)여도 실시간 3분 수급 폭증(320%·30억) 근거로 정상 배점!
    early_daily = {
        "tv_ratio_pct": 15.0,
        "today_tv_eok": 15.0,
        "today_tv_is_live": True,
        "dist_gijun_pct": 1.0,
        "dist_seryek_pct": 2.0,
        "sma3_gt_5": True,
    }
    sig_ok = {"t5_slope": 120.0}
    rvp_early = {"rvp_valid": True, "rvp60": 145.0, "rvp180": 130.0, "v_3m": 3_000_000_000.0, "activity_3m": 3.2, "is_nxt": False}
    sc_0903 = score_60m_entry_candidate(6.5, early_daily, sig_ok, rvp_early, now_dt=datetime(2026, 11, 26, 9, 3, 30))
    assert sc_0903["tv_mode"] == "3m수급" and abs(sc_0903["eff_tv_ratio_pct"] - 320.0) < 0.5
    assert sc_0903["score_tv"] >= 24.0, f"Expected >=24/30 on 3m surge at 09:03, got {sc_0903}"

    # 2-B) NXT 0.2배 보정은 8점 절대규모에만 적용되고 activity_3m(22점 비율)에 이중 적용되지 않음 검증
    rvp_nxt_eq = {"rvp_valid": True, "rvp60": 145.0, "rvp180": 130.0, "v_3m": 500_000_000.0, "activity_3m": 2.0, "is_nxt": True}
    rvp_krx_eq = {"rvp_valid": True, "rvp60": 145.0, "rvp180": 130.0, "v_3m": 2_500_000_000.0, "activity_3m": 2.0, "is_nxt": False}
    sc_nxt = score_60m_entry_candidate(5.0, early_daily, sig_ok, rvp_nxt_eq, now_dt=datetime(2026, 11, 26, 8, 5, 0))
    sc_krx = score_60m_entry_candidate(5.0, early_daily, sig_ok, rvp_krx_eq, now_dt=datetime(2026, 11, 26, 9, 5, 0))
    assert sc_nxt["eff_tv_ratio_pct"] == 200.0 and sc_krx["eff_tv_ratio_pct"] == 200.0
    assert sc_nxt["score_tv"] == sc_krx["score_tv"], f"0.2x scale must equalize 8pt size only, no double scale on activity_3m: {sc_nxt} vs {sc_krx}"

    # 3) 시간대별 RVP 허들 점검
    req_0830 = get_rvp_entry_requirements(datetime(2026, 11, 26, 8, 30, 0))
    req_0935 = get_rvp_entry_requirements(datetime(2026, 11, 26, 9, 35, 0))
    req_1130 = get_rvp_entry_requirements(datetime(2026, 11, 26, 11, 30, 0))
    req_1600 = get_rvp_entry_requirements(datetime(2026, 11, 26, 16, 0, 0))
    assert req_0830["rvp60_min"] == 85.0
    assert req_0935["rvp60_min"] == 100.0
    assert req_1130["rvp60_min"] == 120.0 and req_1130["activity_min"] == 1.20 and req_1130["require_net_buy_pos"] is True
    assert req_1600["rvp60_min"] == 100.0

    # 4) 11:30 횡보장 차단 vs 오후 진짜 순환매 진입 테스트
    dt_1130 = datetime(2026, 11, 26, 11, 30, 0)
    fake_chop = _FakeAPI()
    bot_chop = Swing60mBot(dry_run=False, enable_ws=False, api=fake_chop, condition_name="")
    bot_chop._clear_active_position()
    now_epoch = _t.time()
    for cd, px in [("323280", 51200.0), ("042510", 19200.0), ("181710", 49500.0)]:
        bot_chop.live_ticks[cd] = {"price": px, "ts": now_epoch}
        bot_chop.live_orderbooks[cd] = {"ask1": px, "bid1": px, "ts": now_epoch}

    # 4-A) 11:30 혼조 매수세 (rvp60 ~103% < 120%) -> 오전(<09:30) 허들은 통과할 수준이지만 10:00~14:30 허들에서 차단!
    t_b = dt_1130.timestamp()
    for i in range(6):
        ti = t_b - 90.0 + i * 15.0
        q_sign = "+80" if i % 2 == 0 else "-60"
        bot_chop.strength_engine.on_tick(
            {"code": "323280", "price": 51200, "qty": abs(int(q_sign)), "raw_15": q_sign, "accum_volume": 1000 + i * 100, "time": datetime.fromtimestamp(ti).strftime("%H%M%S")},
            v_ref_1m=2_500_000.0, now_ts=ti, is_nxt=False, prior_5d_1m_amt=2_500_000.0,
        )
    bot_chop.run_cycle(now_dt=dt_1130)
    assert len(fake_chop.orders) == 0, f"Midday <120% RVP must be blocked at 11:30: {fake_chop.orders}"

    # 4-B) 11:30 저거래량 틱(activity_3m < 1.20x) -> 거래량 없는 횡보 돌파 차단!
    fake_thin = _FakeAPI()
    bot_thin = Swing60mBot(dry_run=False, enable_ws=False, api=fake_thin, condition_name="")
    bot_thin._clear_active_position()
    for cd, px in [("323280", 51200.0), ("042510", 19200.0), ("181710", 49500.0)]:
        bot_thin.live_ticks[cd] = {"price": px, "ts": now_epoch}
        bot_thin.live_orderbooks[cd] = {"ask1": px, "bid1": px, "ts": now_epoch}
    _warmup_rvp(bot_thin, "323280", dt_1130, is_nxt=False, price=51200.0, qty=3, n_ticks=6)
    bot_thin.run_cycle(now_dt=dt_1130)
    assert len(fake_thin.orders) == 0, f"Low-activity midday breakout (<1.2x) must be blocked at 11:30: {fake_thin.orders}"

    # 11:30 진짜 순환매 (대량 매수 집중 -> RVP60 >= 120% & activity >= 1.2x) -> 정상 진입!
    fake_rot = _FakeAPI()
    bot_rot = Swing60mBot(dry_run=False, enable_ws=False, api=fake_rot, condition_name="")
    bot_rot._clear_active_position()
    for cd, px in [("323280", 51200.0), ("042510", 19200.0), ("181710", 49500.0)]:
        bot_rot.live_ticks[cd] = {"price": px, "ts": now_epoch}
        bot_rot.live_orderbooks[cd] = {"ask1": px, "bid1": px, "ts": now_epoch}
    _warmup_rvp(bot_rot, "323280", dt_1130, is_nxt=False, price=51200.0, qty=300, n_ticks=6)
    bot_rot.run_cycle(now_dt=dt_1130)
    assert len(fake_rot.orders) == 1 and fake_rot.orders[0][1] == "323280", f"Afternoon rotational leader must enter at 11:30: {fake_rot.orders}"

    # 5) 선택 목표 수익률(--take-profit-pct) 익절 판정 확인
    sig_bull = {"valid": True, "price": 56250.0, "tema5": 54000.0, "tema20": 52000.0, "gijun_60m": 51000.0, "dc_sell_signal": False, "dc_reason": ""}
    tp_off, _, _ = evaluate_60m_exit(sig_bull, 56250.0, True, take_profit_pct=0.0, entry_price=50000.0)
    tp_on, tp_reason, _ = evaluate_60m_exit(sig_bull, 56250.0, True, take_profit_pct=12.0, entry_price=50000.0)
    assert not tp_off and tp_on and "목표 수익률" in tp_reason

    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print("PASS test_3m_early_turnover_scoring_and_time_tiered_rvp_hurdles")


def test_60m_gijun_upward_inflection_take_profit():
    # 1) evaluate_60m_exit 단위 검증:
    #    - 5-20 GC 유지(데드크로스 미발생) + 수익중(+10.4%) + 기준선 상향 변곡(48,000 -> 56,000) -> 전량 익절!
    sig_up = {
        "valid": True,
        "price": 55200.0,
        "tema5": 54500.0,
        "tema20": 51000.0,
        "gijun_60m": 56000.0,
        "is_gc_bull": True,
        "dc_sell_signal": False,
        "dc_reason": "",
    }
    sell_tp, reason_tp, _ = evaluate_60m_exit(sig_up, 55200.0, False, entry_price=50000.0, ref_gijun_60m=48000.0)
    assert sell_tp and "상향 변곡" in reason_tp, f"Expected gijun upward inflection take profit: {(sell_tp, reason_tp)}"

    #    - 소폭 손실(-1.95%, -4.0% 하드손절 미도달)에서는 상향 변곡 익절 미작동
    sell_loss, _, _ = evaluate_60m_exit(sig_up, 55200.0, False, entry_price=56300.0, ref_gijun_60m=48000.0)
    assert not sell_loss, "Must NOT take-profit-exit when position is in slight loss"
    #    - -4.83%(entry=58,000 -> live=55,200)는 상향 변곡 익절이 아닌 -4.0% 비상 하드손절로 청산(hard_stop_pct=0이면 보유)
    sell_hard, reason_hard, _ = evaluate_60m_exit(sig_up, 55200.0, False, entry_price=58000.0, ref_gijun_60m=48000.0)
    assert sell_hard and "비상 하드손절" in reason_hard, f"Expected emergency hard stop at -4.83%: {(sell_hard, reason_hard)}"
    sell_nocap, _, _ = evaluate_60m_exit(sig_up, 55200.0, False, entry_price=58000.0, ref_gijun_60m=48000.0, hard_stop_pct=0.0)
    assert not sell_nocap, "Must NOT take-profit-exit in loss when hard_stop_pct=0.0"

    #    - 하향 변곡(58,000 -> 53,000)은 상향 변곡이 아니므로 유지
    sig_down = dict(sig_up, gijun_60m=53000.0)
    sell_dn, _, _ = evaluate_60m_exit(sig_down, 55200.0, False, entry_price=50000.0, ref_gijun_60m=58000.0)
    assert not sell_dn, "Downward gijun step must NOT trigger upward inflection exit"

    # 2) 실제 60분봉 DataFrame 피크 생성 + Swing60mBot 엔드투엔드 전량 익절 검증 (1주 마커 보존!)
    # 60봉 완만 상승(5>20>60 정배열, 46,000 -> 49,000 피크 후 48,000으로 꺾여 gijun=49,000) -> 진입(50,000)
    # -> 54,000 -> 58,000 급등 후 57,200 소폭 눌림(TEMA5 > TEMA20 유지, gijun이 49,000 -> 58,000 상향 변곡!)
    hist = (
        [40000.0 + i * 100.0 for i in range(60)]  # up to 45900
        + [46500.0, 47800.0, 49000.0, 48200.0, 48600.0, 50000.0]  # peak at 49,000 -> gijun_60m=49,000
        + [53000.0, 55500.0, 58000.0]
    )
    df_hold = _make_60m_df(hist, start_dt=datetime(2026, 11, 20, 9, 0))
    last_bar_dt = df_hold.index[-1].to_pydatetime()

    class _FakeUpInflectAPI(_FakeAPI):
        def get_60m_candles(self, code):
            if code == "323280":
                return df_hold.copy()
            return super().get_60m_candles(code)

    fake_api = _FakeUpInflectAPI()
    fake_api.holdings["323280"]["qty"] = 86
    bot = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api, condition_name="")
    bot._clear_active_position()
    bot.state.update({
        "active_code": "323280",
        "active_name": "태성",
        "marker_qty": 1,
        "bot_qty": 85,
        "entry_price": 50000.0,
        "ref_gijun_60m": 49000.0,
        "was_above_60m_gijun": True,
    })
    bot._save_state()

    # 아직 직전봉 고점(58,000) 위에서 계속 상승(59,500)할 때는 변곡 미발생 -> 보유 유지
    now_ep = _t.time()
    bot.live_ticks["323280"] = {"price": 59500.0, "ts": now_ep}
    bot.live_orderbooks["323280"] = {"ask1": 59500.0, "bid1": 59500.0, "ts": now_ep}
    t_next_hr = last_bar_dt + timedelta(hours=1, minutes=10)
    bot.run_cycle(now_dt=t_next_hr.replace(year=2026, month=11, day=26, hour=10, minute=10))
    assert len(fake_api.orders) == 0, f"Must hold while rising cleanly with no inflection: {fake_api.orders}"

    # 58,000 -> 57,200 소폭 눌림(아직 5-20 GC & +14.4% 수익중) -> 기준선 49,000 -> 58,000 상향 변곡 즉시 전량 익절(85주, 1주 보존)!
    bot.live_ticks["323280"] = {"price": 57200.0, "ts": _t.time()}
    bot.live_orderbooks["323280"] = {"ask1": 57200.0, "bid1": 57200.0, "ts": _t.time()}
    bot.run_cycle(now_dt=datetime(2026, 11, 26, 10, 20))
    assert len(fake_api.orders) == 1, f"Expected full take-profit sell on upward gijun inflection: {fake_api.orders}"
    assert fake_api.orders[0][:3] == ("SELL", "323280", 85)

    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print("PASS test_60m_gijun_upward_inflection_take_profit")


def test_same_day_rebuy_ban_and_next_day_reset():
    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))

    # 1) Start with 태성(323280) + NHN(181710, DC) only -> buy 태성 at 08:30, fill at 09:15, sell via DC at 09:25
    fake_api = _FakeAPI()
    fake_api.holdings.pop("042510", None)
    bot = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api, condition_name="")

    dt_0830 = datetime(2026, 11, 26, 8, 30, 0)
    now_ep = _t.time()
    bot.live_ticks["323280"] = {"price": 51200.0, "ts": now_ep}
    bot.live_orderbooks["323280"] = {"ask1": 51200.0, "bid1": 51200.0, "ts": now_ep}
    _warmup_rvp(bot, "323280", dt_0830, is_nxt=True, price=51200.0)
    bot.run_cycle(now_dt=dt_0830)
    assert len(fake_api.orders) == 1 and fake_api.orders[0][:2] == ("BUY", "323280")
    bought_qty = fake_api.orders[0][2]

    fake_api.holdings["323280"]["qty"] = 1 + bought_qty
    bot.run_cycle(now_dt=datetime(2026, 11, 26, 9, 15, 0))
    assert bot.state["active_code"] == "323280"

    fake_api.state_mode = "SELL_READY"
    bot._m60_cache.clear()
    bot.live_ticks["323280"] = {"price": 49500.0, "ts": _t.time()}
    bot.run_cycle(now_dt=datetime(2026, 11, 26, 9, 25, 0))
    assert len(fake_api.orders) == 2 and fake_api.orders[1][:2] == ("SELL", "323280")

    # Fill sell -> back to IDLE, 태성 must be registered in sold_today for 20261126
    fake_api.holdings["323280"]["qty"] = 1
    bot.run_cycle(now_dt=datetime(2026, 11, 26, 9, 25, 30))
    assert bot.state["active_code"] is None
    assert "323280" in bot.state.get("sold_today", []) and bot.state.get("sold_today_date") == "20261126"

    # 2) Same day 11:00: 태성 turns back to strong 60m GC + high RVP -> MUST STILL BE BLOCKED!
    fake_api.state_mode = "BUY_READY"
    bot._m60_cache.clear()
    dt_1100 = datetime(2026, 11, 26, 11, 0, 0)
    bot.live_ticks["323280"] = {"price": 51200.0, "ts": _t.time()}
    bot.live_orderbooks["323280"] = {"ask1": 51200.0, "bid1": 51200.0, "ts": _t.time()}
    _warmup_rvp(bot, "323280", dt_1100, is_nxt=False, price=51200.0, qty=400, n_ticks=8)
    bot.run_cycle(now_dt=dt_1100)
    assert len(fake_api.orders) == 2, f"Sold-today stock 323280 must NOT be re-bought same day: {fake_api.orders}"

    # 3) Bot restart on SAME day (reloads swing_60m_state.json) -> 323280 remains banned,
    #    while untouched stock 라온시큐어(042510) IS allowed to buy!
    bot2 = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api, condition_name="")
    assert "323280" in bot2.state.get("sold_today", []), "Same-day ban must persist across restarts"
    dt_1400 = datetime(2026, 11, 26, 14, 0, 0)
    bot2.live_ticks["323280"] = {"price": 51200.0, "ts": _t.time()}
    _warmup_rvp(bot2, "323280", dt_1400, is_nxt=False, price=51200.0, qty=400, n_ticks=8)
    bot2.run_cycle(now_dt=dt_1400)
    assert len(fake_api.orders) == 2, "Persisted same-day ban must still block 323280 after restart"

    # Untouched 042510 enters cleanly while 323280 stays banned
    fake_api.holdings["042510"] = {"name": "라온시큐어", "qty": 1, "buy_price": 50500.0, "current_price": 51200.0}
    bot2.live_ticks["042510"] = {"price": 51200.0, "ts": _t.time()}
    bot2.live_orderbooks["042510"] = {"ask1": 51200.0, "bid1": 51200.0, "ts": _t.time()}
    _warmup_rvp(bot2, "042510", dt_1400, is_nxt=False, price=51200.0, qty=400, n_ticks=8)
    bot2.run_cycle(now_dt=dt_1400)
    assert len(fake_api.orders) == 3 and fake_api.orders[2][:2] == ("BUY", "042510"), (
        f"Untouched stock 042510 should enter while 323280 is banned: {fake_api.orders}"
    )

    # 4) Next trading day (2026-11-27 08:30): sold_today resets automatically & 323280 can enter again
    bot2._clear_active_position()
    fake_api.holdings.pop("042510", None)
    dt_next = datetime(2026, 11, 27, 8, 30, 0)
    bot2.live_ticks["323280"] = {"price": 51200.0, "ts": _t.time()}
    bot2.live_orderbooks["323280"] = {"ask1": 51200.0, "bid1": 51200.0, "ts": _t.time()}
    _warmup_rvp(bot2, "323280", dt_next, is_nxt=True, price=51200.0, qty=400, n_ticks=8)
    bot2.run_cycle(now_dt=dt_next)
    assert bot2.state.get("sold_today_date") == "20261127" and bot2.state.get("sold_today") == []
    assert len(fake_api.orders) == 4 and fake_api.orders[3][:2] == ("BUY", "323280"), (
        f"Next day should reset ban and allow 323280 entry: {fake_api.orders}"
    )

    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print("PASS test_same_day_rebuy_ban_and_next_day_reset")


def test_pre_profit_tema_5_60_stop_loss():
    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))

    # 1) 수익 발생 전(was_in_profit=False, entry=50,000, live=49,800) + TEMA5 > TEMA60 이력 있음:
    #    TEMA 5-20 DC가 발생해도 5 > 60 유지 중이면 손절 보류(홀딩), 5-60 DC 발생 시에만 손절!
    sig_5_20_dc_only = {
        "valid": True,
        "price": 49800.0,
        "tema5": 50200.0,
        "tema20": 50500.0,
        "tema60": 49500.0,
        "gap_pct": -0.59,
        "gap_5_60_pct": 1.41,
        "gijun_60m": 49000.0,
        "is_gc_bull": False,
        "is_5_60_bull": True,
        "dc_sell_signal": True,
        "dc_reason": "60분봉 TEMA 5-20 하향 이탈(-0.59%)",
        "dc_5_60_sell_signal": False,
        "dc_5_60_reason": "",
    }
    meta1 = {}
    sell_hold, _, _ = evaluate_60m_exit(
        sig_5_20_dc_only,
        live_price=49800.0,
        was_above_60m_gijun=True,
        entry_price=50000.0,
        was_in_profit=False,
        was_t5_above_t60=True,
        state_out=meta1,
    )
    assert not sell_hold and meta1["stop_mode"] == "5-60DC(수익발생전)", (
        f"Before profit, 5-20 DC alone must NOT stop out when 5>60: {(sell_hold, meta1)}"
    )

    sig_5_60_dc = dict(
        sig_5_20_dc_only,
        price=48800.0,
        tema5=49000.0,
        tema60=49400.0,
        is_5_60_bull=False,
        dc_5_60_sell_signal=True,
        dc_5_60_reason="60분봉 TEMA 5-60 실시간 데드크로스(이격 -0.81%)",
    )
    meta2 = {}
    sell_560, reason_560, _ = evaluate_60m_exit(
        sig_5_60_dc,
        live_price=48800.0,
        was_above_60m_gijun=True,
        entry_price=50000.0,
        was_in_profit=False,
        was_t5_above_t60=True,
        state_out=meta2,
    )
    assert sell_560 and "5-60" in reason_560, f"Expected pre-profit 5-60 DC stop: {(sell_560, reason_560)}"

    # 2) 수익 발생 후(was_in_profit=True): 같은 5-20 DC(5>60)라도 수익 보호를 위해 5-20 DC 즉시 청산!
    meta3 = {}
    sell_post_profit, reason_post, _ = evaluate_60m_exit(
        sig_5_20_dc_only,
        live_price=50400.0,
        was_above_60m_gijun=True,
        entry_price=50000.0,
        was_in_profit=True,
        was_t5_above_t60=True,
        state_out=meta3,
    )
    assert sell_post_profit and "5-20" in reason_post and meta3["stop_mode"] == "5-20DC(수익발생후)"

    # 3) 진입 시 이미 5<60 바닥 GC 타점(was_t5_above_t60=False): bar 0에서 즉시 오손절 금지!
    sig_bottom_gc = dict(sig_5_20_dc_only, price=50100.0, is_gc_bull=True, is_5_60_bull=False, dc_sell_signal=False, dc_5_60_sell_signal=True)
    meta4 = {}
    sell_bar0, _, _ = evaluate_60m_exit(
        sig_bottom_gc,
        live_price=50100.0,
        was_above_60m_gijun=False,
        entry_price=50000.0,
        was_in_profit=False,
        was_t5_above_t60=False,
        state_out=meta4,
    )
    assert not sell_bar0 and meta4["was_t5_above_t60"] is False, "Bottom GC below TEMA60 must not instant-sell on entry"

    # 4) 실제 60분봉 DataFrame + Swing60mBot 엔드투엔드 검증
    #    횡보(40,000) 후 급등(->54,200) 뒤 소폭 눌림(53,500): cur=52,600에서 TEMA5(53,183)<TEMA20(54,473)이나 TEMA5>TEMA60(48,245) 유지
    hist = [40000.0] * 45 + [41500.0, 43500.0, 46000.0, 48500.0, 50800.0, 52500.0, 53600.0, 54200.0, 54000.0, 53500.0]
    df_hold_560 = _make_60m_df(hist, start_dt=datetime(2026, 11, 20, 9, 0))
    last_dt = df_hold_560.index[-1].to_pydatetime()

    # Check indicator topology: cur=52,600 -> TEMA5 < TEMA20 (5-20 DC) while TEMA5 > TEMA60 (5-60 bull)
    sig_chk = evaluate_60m_signals(df_hold_560, current_price=52600.0, now_dt=last_dt + timedelta(hours=1))
    assert sig_chk["valid"] and sig_chk["dc_sell_signal"] and sig_chk["is_5_60_bull"], f"Unexpected test fixture: {sig_chk}"

    class _Fake560API(_FakeAPI):
        def get_60m_candles(self, code):
            if code == "323280":
                return df_hold_560.copy()
            return super().get_60m_candles(code)

    fake_api = _Fake560API()
    fake_api.holdings["323280"]["qty"] = 86
    bot = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api, condition_name="")
    bot._clear_active_position()
    bot.state.update({
        "active_code": "323280",
        "active_name": "태성",
        "marker_qty": 1,
        "bot_qty": 85,
        "entry_price": 53500.0,  # 현재가 52,600 -> -1.68% (수익 발생 전!)
        "was_above_60m_gijun": True,
        "was_in_profit": False,
        "was_t5_above_t60": True,
        "ref_gijun_60m": 49000.0,
    })
    bot._save_state()

    dt_chk = (last_dt + timedelta(hours=1)).replace(year=2026, month=11, day=26, hour=10, minute=10)
    bot.live_ticks["323280"] = {"price": 52600.0, "ts": _t.time()}
    bot.live_orderbooks["323280"] = {"ask1": 52600.0, "bid1": 52600.0, "ts": _t.time()}
    bot.run_cycle(now_dt=dt_chk)
    assert len(fake_api.orders) == 0, f"Pre-profit 5-20 DC must hold while 5>60: {fake_api.orders}"

    # 급락(43,000)으로 TEMA 5-60 데드크로스 발생 시 전량 손절(85주 매도, 1주 보존)
    bot._m60_cache.clear()
    bot.live_ticks["323280"] = {"price": 43000.0, "ts": _t.time()}
    bot.live_orderbooks["323280"] = {"ask1": 43000.0, "bid1": 43000.0, "ts": _t.time()}
    bot.run_cycle(now_dt=dt_chk + timedelta(minutes=10))
    assert len(fake_api.orders) == 1 and fake_api.orders[0][:3] == ("SELL", "323280", 85), (
        f"Pre-profit 5-60 DC must trigger full stop loss: {fake_api.orders}"
    )

    # 5) 동일 52,600원 5-20 DC 구간이라도 수익 발생 후(entry=50,000 -> +5.2%)에는 5-20 DC 즉시 추세 청산
    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    fake_api2 = _Fake560API()
    fake_api2.holdings["323280"]["qty"] = 86
    bot2 = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api2, condition_name="")
    bot2._clear_active_position()
    bot2.state.update({
        "active_code": "323280",
        "active_name": "태성",
        "marker_qty": 1,
        "bot_qty": 85,
        "entry_price": 50000.0,
        "was_above_60m_gijun": True,
        "was_in_profit": False,
        "was_t5_above_t60": True,
        "ref_gijun_60m": 49000.0,
    })
    bot2._save_state()
    bot2.live_ticks["323280"] = {"price": 52600.0, "ts": _t.time()}
    bot2.live_orderbooks["323280"] = {"ask1": 52600.0, "bid1": 52600.0, "ts": _t.time()}
    bot2.run_cycle(now_dt=dt_chk)
    assert len(fake_api2.orders) == 1 and fake_api2.orders[0][:3] == ("SELL", "323280", 85), (
        f"Post-profit 5-20 DC must exit to protect profit: {fake_api2.orders}"
    )

    # 6) 회귀 검증: 기존 1주 마커 매입가(예: 37,500) 때문에 계좌 buy_price(52,000)가 낮아지더라도
    #    신규 매수단가 pb["price"](53,500)를 우선 사용해 52,600원 눌림에서 허위 수익(+1.15%) 오인 방지!
    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    fake_api3 = _Fake560API()
    fake_api3.holdings["323280"] = {"name": "태성", "qty": 86, "buy_price": 52000.0, "current_price": 52600.0}
    bot3 = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api3, condition_name="")
    bot3._clear_active_position()
    bot3.state["pending_buy"] = {
        "order_no": "ORD_BUY_MARKER_SKEW",
        "code": "323280",
        "name": "태성",
        "venue": "NXT",
        "exchange": "NXT",
        "qty": 85,
        "marker_qty": 1,
        "price": 53500.0,
        "init_above_60m_gijun": True,
        "init_gijun_60m": 49000.0,
        "init_t5_above_t60": True,
        "timestamp": _t.time(),
    }
    bot3.run_cycle(now_dt=dt_chk)
    assert bot3.state["entry_price"] == 53500.0, (
        f"Must prefer pb['price'](53,500) over marker-skewed holdings buy_price(52,000): {bot3.state['entry_price']}"
    )
    assert bot3.state["was_in_profit"] is False
    bot3.live_ticks["323280"] = {"price": 52600.0, "ts": _t.time()}
    bot3.live_orderbooks["323280"] = {"ask1": 52600.0, "bid1": 52600.0, "ts": _t.time()}
    bot3.run_cycle(now_dt=dt_chk + timedelta(seconds=10))
    assert bot3.state["was_in_profit"] is False and len(fake_api3.orders) == 0, (
        f"52,600원(-1.68% vs 53,500) must stay pre-profit and hold 5-20 DC: {(bot3.state['was_in_profit'], fake_api3.orders)}"
    )

    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print("PASS test_pre_profit_tema_5_60_stop_loss")


def test_mode_a_60m_seryek_breakout():
    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))

    # 1) 지표 정합성: 급등관문선·기준선·세력선 & 최초 세력선 돌파(prev_seryek NaN) 비누락 검증
    closes_s = _make_seryek_gc_60m_closes() + [51200.0]
    df_ind = calculate_all_60m_indicators(_make_60m_df(closes_s, start_dt=datetime(2026, 11, 20, 9, 0)))
    assert abs(float(df_ind["theme_gijun"].iloc[-1]) - 49200.0) < 1e-6
    assert abs(float(df_ind["theme_seryek"].iloc[-1]) - 49470.0) < 1e-6
    assert bool(df_ind["seryek_breakout_signal"].iloc[-1]) is True

    # 2) 방식 A 차단 검증: TEMA 5-20 GC는 발생했지만 60m 세력선이 미형성(40봉)이면 방식 A에서는 매수 차단!
    class _FakePureGCOnlyAPI(_FakeAPI):
        def __init__(self):
            super().__init__()
            pure_gc = [55000.0] * 30 + [54500, 53800, 52900, 51900, 50900, 50100, 49600, 49500, 50100, 50900]
            self.m60_gc = _make_60m_df(pure_gc, start_dt=datetime(2026, 11, 24, 9, 0))

    api_block = _FakePureGCOnlyAPI()
    bot_a = Swing60mBot(dry_run=False, enable_ws=False, api=api_block, condition_name="")
    bot_a._clear_active_position()
    dt_0830 = datetime(2026, 11, 26, 8, 30, 0)
    now_ep = _t.time()
    bot_a.live_ticks["323280"] = {"price": 51200.0, "ts": now_ep}
    bot_a.live_orderbooks["323280"] = {"ask1": 51200.0, "bid1": 51200.0, "ts": now_ep}
    _warmup_rvp(bot_a, "323280", dt_0830, is_nxt=True, price=51200.0)
    bot_a.run_cycle(now_dt=dt_0830)
    assert len(api_block.orders) == 0, f"Mode A must block pure GC without 60m seryek breakout: {api_block.orders}"

    # 3) --no-seryek-breakout(require_seryek_breakout=False) 전환 시 기본 gate_high_band_pct=1.5 저항대 회피 + 비활성(0.0) 시 순수 GC 단독 진입 검증
    bot_legacy_band = Swing60mBot(
        dry_run=False, enable_ws=False, api=api_block, condition_name="", require_seryek_breakout=False
    )
    bot_legacy_band._clear_active_position()
    bot_legacy_band.live_ticks["323280"] = {"price": 51200.0, "ts": _t.time()}
    bot_legacy_band.live_orderbooks["323280"] = {"ask1": 51200.0, "bid1": 51200.0, "ts": _t.time()}
    _warmup_rvp(bot_legacy_band, "323280", dt_0830, is_nxt=True, price=51200.0)
    bot_legacy_band.run_cycle(now_dt=dt_0830)
    assert len(api_block.orders) == 0, f"Default ±1.5% gate_high band must block 51,200 near 51,154: {api_block.orders}"

    bot_legacy = Swing60mBot(
        dry_run=False,
        enable_ws=False,
        api=api_block,
        condition_name="",
        require_seryek_breakout=False,
        gate_high_band_pct=0.0,
    )
    bot_legacy._clear_active_position()
    bot_legacy.live_ticks["323280"] = {"price": 51200.0, "ts": _t.time()}
    bot_legacy.live_orderbooks["323280"] = {"ask1": 51200.0, "bid1": 51200.0, "ts": _t.time()}
    _warmup_rvp(bot_legacy, "323280", dt_0830, is_nxt=True, price=51200.0)
    bot_legacy.run_cycle(now_dt=dt_0830)
    assert len(api_block.orders) == 1 and api_block.orders[0][1] == "323280"

    # 4) 상한선(+2.5%) 미적용 검증: 장초반 세력선(49,470원) 대비 +6.5% 강한 돌파(52,700원)도 방식 A로 즉시 매수
    api_gap = _FakeAPI()
    bot_gap = Swing60mBot(dry_run=False, enable_ws=False, api=api_gap, condition_name="")
    bot_gap._clear_active_position()
    bot_gap.live_ticks["323280"] = {"price": 52700.0, "ts": _t.time()}
    bot_gap.live_orderbooks["323280"] = {"ask1": 52700.0, "bid1": 52700.0, "ts": _t.time()}
    _warmup_rvp(bot_gap, "323280", dt_0830, is_nxt=True, price=52700.0)
    bot_gap.run_cycle(now_dt=dt_0830)
    assert len(api_gap.orders) == 1 and api_gap.orders[0][:2] == ("BUY", "323280"), (
        f"Mode A without seryek upper chase cap must allow strong +6.5% breakout: {api_gap.orders}"
    )

    # 5) 세력선 위 돌파 후 실패해 다시 기준선 아래로 내려가면(48,800 < 49,200) 진입 차단
    sig_fail = evaluate_60m_signals(api_gap.m60_gc, current_price=48800.0, now_dt=dt_0830)
    assert sig_fail["valid"] and not sig_fail["is_seryek_entry_ready"]

    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print("PASS test_mode_a_60m_seryek_breakout")


def test_new_risk_controls_and_2slot_49pct():
    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))

    # 1) 수익 래치 1.5% 상향 (+1.0%에서는 was_in_profit 미전환 -> 5-20 DC 유예, +1.6%에서 5-20 DC 전환)
    sig_dc = {
        "valid": True,
        "price": 50500.0,
        "tema5": 50200.0,
        "tema20": 50300.0,
        "tema60": 49000.0,
        "gijun_60m": 49200.0,
        "is_gc_bull": False,
        "is_5_60_bull": True,
        "dc_sell_signal": True,
        "dc_reason": "60분봉 TEMA 5-20 데드크로스",
        "dc_5_60_sell_signal": False,
        "dc_5_60_reason": "",
    }
    st_hold = {}
    sell_10, _, _ = evaluate_60m_exit(
        sig_dc,
        50500.0,
        was_above_60m_gijun=True,
        was_in_profit=False,
        entry_price=50000.0,
        state_out=st_hold,
    )
    wip_10 = bool(st_hold.get("was_in_profit", False))
    assert (not sell_10) and (not wip_10), f"+1.0% must defer 5-20 DC under 1.5% latch: {(sell_10, st_hold)}"

    st_latch = {}
    sell_16, reason_16, _ = evaluate_60m_exit(
        dict(sig_dc, price=50800.0),
        50800.0,
        was_above_60m_gijun=True,
        was_in_profit=False,
        entry_price=50000.0,
        state_out=st_latch,
    )
    wip_16 = bool(st_latch.get("was_in_profit", False))
    assert sell_16 and wip_16 and "데드크로스" in reason_16, f"+1.6% must latch profit & trigger 5-20 DC: {(sell_16, reason_16, st_latch)}"

    # 2) 본전 보호선(+1.2% 도달 -> bep_armed=True -> +0.4% 이하 회귀 시 즉시 매도)
    sig_hold = dict(sig_dc, dc_sell_signal=False, is_gc_bull=True, tema5=51000.0, tema20=50100.0, price=50650.0)
    st_bep = {}
    sell_bep_arm, _, _ = evaluate_60m_exit(
        sig_hold,
        50650.0,
        was_above_60m_gijun=True,
        was_in_profit=False,
        entry_price=50000.0,
        bep_armed=False,
        state_out=st_bep,
    )
    assert (not sell_bep_arm) and st_bep.get("bep_armed") is True, f"+1.3% must arm BEP without selling: {st_bep}"

    sell_bep_hit, reason_bep, _ = evaluate_60m_exit(
        dict(sig_hold, price=50150.0),
        50150.0,
        was_above_60m_gijun=True,
        was_in_profit=False,
        entry_price=50000.0,
        bep_armed=bool(st_bep.get("bep_armed")),
        state_out=st_bep,
    )
    assert sell_bep_hit and "본전보호선" in reason_bep, f"Pullback to +0.3% after +1.3% must trigger BEP sell: {(sell_bep_hit, reason_bep)}"

    # 3) 비상 하드손절 캡(-4.0%): -3.5%에서는 5-60 DC 대기, -4.1%에서는 즉시 손절
    sell_m35, _, _ = evaluate_60m_exit(
        dict(sig_hold, price=48250.0),
        48250.0,
        was_above_60m_gijun=True,
        was_in_profit=False,
        entry_price=50000.0,
    )
    assert not sell_m35, "-3.5% must hold waiting for 5-60 DC"
    sell_m41, reason_m41, _ = evaluate_60m_exit(
        dict(sig_hold, price=47950.0),
        47950.0,
        was_above_60m_gijun=True,
        was_in_profit=False,
        entry_price=50000.0,
    )
    assert sell_m41 and "비상 하드손절" in reason_m41, f"-4.1% must trigger -4.0% hard stop: {(sell_m41, reason_m41)}"

    # 4) 60분봉 theme_gate_high ±1.5% 저항 근접 회피 검증
    df_60m = _make_60m_df(_make_seryek_gc_60m_closes(), start_dt=datetime(2026, 11, 20, 9, 0))
    sig_ok = evaluate_60m_signals(df_60m, current_price=51200.0, now_dt=datetime(2026, 11, 26, 9, 30), gate_high_band_pct=1.5)
    assert sig_ok["valid"] and sig_ok["gate_high_60m"] > 0
    assert not sig_ok["is_near_gate_high_60m"]

    # theme_gate_high(48,441원) ±1.5% 내부 가격(+0.5% 근접 = 48,683원)에서 회피 플래그 True, band=0.0일 때 False 검증
    near_px = float(round(sig_ok["gate_high_60m"] * 1.005))
    sig_near = evaluate_60m_signals(df_60m, current_price=near_px, now_dt=datetime(2026, 11, 26, 9, 30), gate_high_band_pct=1.5)
    assert sig_near["is_near_gate_high_60m"] is True, f"Expected near theme_gate_high ±1.5% flag: {sig_near}"
    sig_band_off = evaluate_60m_signals(df_60m, current_price=near_px, now_dt=datetime(2026, 11, 26, 9, 30), gate_high_band_pct=0.0)
    assert sig_band_off["is_near_gate_high_60m"] is False

    # 5) 2슬롯 × 49% 동시 진입 & 단독 슬롯 청산(나머지 슬롯 유지) 검증
    fake_api = _FakeAPI()
    fake_api.holdings["042510"]["buy_price"] = 51300.0
    fake_api.holdings["042510"]["current_price"] = 51200.0
    bot = Swing60mBot(dry_run=False, enable_ws=False, api=fake_api, condition_name="")
    bot._clear_active_position()
    assert bot.max_slots == 2 and abs(bot.max_budget_pct - 49.0) < 1e-6
    assert abs(bot.min_profit_pct - 1.5) < 1e-6
    assert abs(bot.bep_trigger_pct - 1.2) < 1e-6 and abs(bot.bep_floor_pct - 0.4) < 1e-6
    assert abs(bot.hard_stop_pct - 4.0) < 1e-6 and abs(bot.gate_high_band_pct - 1.5) < 1e-6

    dt_0930 = datetime(2026, 11, 26, 9, 30, 0)
    now_ep = _t.time()
    for cd in ("323280", "042510"):
        bot.live_ticks[cd] = {"price": 51200.0, "ts": now_ep}
        bot.live_orderbooks[cd] = {"ask1": 51200.0, "bid1": 51200.0, "ts": now_ep}
        _warmup_rvp(bot, cd, dt_0930, is_nxt=False, price=51200.0)
    bot.live_ticks["181710"] = {"price": 49500.0, "ts": now_ep}
    bot.live_orderbooks["181710"] = {"ask1": 49500.0, "bid1": 49500.0, "ts": now_ep}

    # 사이클 1 -> 1번 슬롯 매수(49% 비중)
    bot.run_cycle(now_dt=dt_0930)
    assert len(fake_api.orders) == 1 and fake_api.orders[0][0] == "BUY", f"Expected slot 1 buy: {fake_api.orders}"
    code1 = fake_api.orders[0][1]
    qty1 = fake_api.orders[0][2]
    px1 = fake_api.orders[0][3]
    fake_api.holdings[code1]["qty"] = 1 + qty1
    fake_api.cash_100 -= qty1 * px1

    # 사이클 2 -> 1번 슬롯 체결 확정 (positions=1)
    dt_0931 = datetime(2026, 11, 26, 9, 31, 0)
    bot.run_cycle(now_dt=dt_0931)
    assert len(bot.state["positions"]) == 1 and bot.state["positions"][0]["code"] == code1

    # 사이클 3 -> 1번 슬롯 보유 감시 + 남은 1슬롯에 다른 종목 추가 매수(총 2슬롯 진입)
    dt_0932 = datetime(2026, 11, 26, 9, 32, 0)
    bot.run_cycle(now_dt=dt_0932)
    assert len(fake_api.orders) == 2 and fake_api.orders[1][0] == "BUY", f"Expected slot 2 concurrent buy: {fake_api.orders}"
    code2 = fake_api.orders[1][1]
    qty2 = fake_api.orders[1][2]
    px2 = fake_api.orders[1][3]
    assert code2 != code1, f"Slot 2 must pick different code from slot 1 ({code1}): {code2}"
    fake_api.holdings[code2]["qty"] = 1 + qty2
    fake_api.cash_100 -= qty2 * px2

    # 사이클 4 -> 2번 슬롯 체결 확정 (positions=2)
    dt_0933 = datetime(2026, 11, 26, 9, 33, 0)
    bot.run_cycle(now_dt=dt_0933)
    assert len(bot.state["positions"]) == 2

    # 사이클 5 -> 2슬롯 모두 보유 확정 -> 3번째 신규 매수 없음
    dt_0934 = datetime(2026, 11, 26, 9, 34, 0)
    bot.run_cycle(now_dt=dt_0934)
    assert len(bot.state["positions"]) == 2 and len(fake_api.orders) == 2

    # code1만 60분봉 DC 전환 -> code1만 전량 매도되고 code2 슬롯은 유지되어야 함
    class _SellOneSideAPI:
        @staticmethod
        def wrap():
            orig_get = fake_api.get_60m_candles

            def _get_60m(c):
                if c == code1:
                    return fake_api.m60_dc.copy()
                return orig_get(c)

            fake_api.get_60m_candles = _get_60m

    _SellOneSideAPI.wrap()
    bot._m60_cache.pop(code1, None)
    bot.live_ticks[code1] = {"price": 49500.0, "ts": _t.time()}
    dt_0935 = datetime(2026, 11, 26, 9, 35, 0)
    bot.run_cycle(now_dt=dt_0935)
    assert len(fake_api.orders) == 3 and fake_api.orders[2][:3] == ("SELL", code1, qty1)
    fake_api.holdings[code1]["qty"] = 1
    bot.run_cycle(now_dt=dt_0935)
    rem_codes = [p["code"] for p in bot.state["positions"]]
    assert rem_codes == [code2], f"After closing slot 1 ({code1}), slot 2 ({code2}) must remain intact: {rem_codes}"

    if os.path.exists(os.path.join(CURRENT_DIR, "swing_60m_state.json")):
        os.remove(os.path.join(CURRENT_DIR, "swing_60m_state.json"))
    print(f"PASS test_new_risk_controls_and_2slot_49pct (slot1={code1} {qty1}주, slot2={code2} {qty2}주)")


if __name__ == "__main__":
    import sys as _sys
    import traceback as _tb

    _tests = [
        test_venue_session_rules,
        test_daily_seryek_gijun_formula,
        test_60m_tema_gc_and_live_injection,
        test_exit_60m_dc_and_no_backup_gijun,
        test_9stock_leader_ranking,
        test_mocked_full_cycle_marker_preservation,
        test_kiwoom_unfilled_oso_parsing,
        test_swing60m_condition_search_regular_and_fallback,
        test_swing60m_cond_delete_does_not_affect_exit,
        test_order_flow_auction_gap_ka10003_and_c0_180,
        test_gc_zero_chase_and_hard_gate_blackout,
        test_3m_early_turnover_scoring_and_time_tiered_rvp_hurdles,
        test_60m_gijun_upward_inflection_take_profit,
        test_same_day_rebuy_ban_and_next_day_reset,
        test_pre_profit_tema_5_60_stop_loss,
        test_mode_a_60m_seryek_breakout,
        test_new_risk_controls_and_2slot_49pct,
    ]
    _failures = []
    for _fn in _tests:
        try:
            _fn()
        except Exception as _exc:
            _failures.append((_fn.__name__, _exc))
            print(f"FAIL {_fn.__name__}: {_exc}")
            _tb.print_exc()

    _passed = len(_tests) - len(_failures)
    print(f"\nSUMMARY: {_passed}/{len(_tests)} SWING_60M TESTS PASSED (failed={len(_failures)})")
    if _failures:
        print("FAILED CASES: " + ", ".join(n for n, _ in _failures))
        _sys.exit(1)
    print("ALL 17 SWING_60M TESTS PASSED!")
