"""
find_top5_volatile_stocks.py - 3인 AI 매니저 합의 기반 조건검색 무의존 상하이격도 Top 5 발굴기
====================================================================================================
조건검색식(Traiding/traiding 등) 수신을 배제하고, 1분봉 전략
(TEMA 5-20 GC + SMA 20>40>60 -> 급등관문고가선 50% + RSI 70 50% -> TEMA 5-60 DC 일원화 매도)에
최적화된 "최근 상하이격도(고저진폭·이격) + 유동성 + 정배열 파동 여유폭" 상위 5종목을 자동 선별합니다.

[3인 AI 매니저 합의 파이프라인]
- Stage 0 (ka10099): 코스피/코스닥 보통주 마스터 (ETF/ETN/스팩/우선주/관리종목 제외)
- Stage 1 (다중 시드): 거래대금(ka10032) + 시가/고가대비(ka10028) + 등락률(ka10027) + 회전율(ka10030) + VI발동(ka10054) + HTS 날짜별그룹
- Stage 2 (ka10095): 50종목 일괄 시세로 일중 진폭·유동성·급락/상한가/윗꼬리·기존계좌보유(base_holdings) 1차 배제 후 상위 후보 압축
- Stage 3 (1분봉 + 일봉 정밀 스코어링, 0~100점):
    Pillar 1 (30점): 최근 상하이격도 (10일 양봉가중 고저진폭 + 일봉 ATR%/BBW + 20일/5일 이격도 & 채널 확장)
    Pillar 2 (20점): 1분봉 미시 파동 진폭 & 수수료(0.23%) 극복비
    Pillar 3 (25점): 1분봉 지표 통로 여유폭 (급등관문고가선 -> 세력선 -> 기준선 헤드룸 및 진입 접근성)
    Pillar 4 (25점): 1분봉 파동 활성도 (TEMA 5-20 GC · RSI 70 도달성 · TEMA 60>120 정배열/기울기/안정성)
"""

import os
import sys
import csv
import json
import time
import logging
import argparse
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for p in (PROJECT_ROOT, CURRENT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from execution.indicators import calculate_1m_tema_indicators
from execution.scan_tomorrow_watchlist import (
    RealAPIAdapter,
    _clean_num,
    _clean_signed_num,
    _load_known_venues,
    collect_market_stocks,
    detect_venue,
    load_hts_portfolio_groups,
    normalize_code,
)

TOP5_JSON_PATH = os.path.join(CURRENT_DIR, "top5_volatile_watchlist.json")
TOP5_CSV_PATH = os.path.join(CURRENT_DIR, "top5_volatile_watchlist.csv")

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s")
logger = logging.getLogger("Top5VolatileFinder")


def _clip01(x: float) -> float:
    return float(min(1.0, max(0.0, x)))


def _scale(x: float, a: float, b: float) -> float:
    if not np.isfinite(x) or b == a:
        return 0.0
    return _clip01((x - a) / (b - a))


def _trap(x: float, a: float, b: float, c: float, d: float, floor: float = 0.0) -> float:
    if not np.isfinite(x) or x <= a:
        return 0.0
    if x <= b:
        return _clip01((x - a) / max(b - a, 1e-9))
    if x <= c:
        return 1.0
    return max(floor, 1.0 - (1.0 - floor) * _clip01((x - c) / max(d - c, 1e-9)))


def score_1m_volatility_candidate(
    code: str,
    df_daily: Optional[pd.DataFrame],
    df_1m: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    quote_meta: Optional[Dict[str, Any]] = None,
    window_1m: int = 120,
    min_daily_ret_pct: float = 0.5,
    max_daily_ret_pct: float = 23.0,
) -> Dict[str, Any]:
    """
    AI 매니저 위원회 합의 정량 스코어러 (0~100점 + 리스크 절대 배제 게이트).
    """
    def _reject(reason: str) -> Dict[str, Any]:
        return {
            "code": code,
            "passed": False,
            "score": 0.0,
            "reason": reason,
            "c_eff": 0.0,
            "cloud_rsi": 0.0,
            "tv5_eok": 0.0,
        }

    if df_daily is None or df_1m is None or len(df_daily) < 20 or len(df_1m) < 120:
        return _reject("insufficient_bars")

    dfd = df_daily.copy()
    dfd.columns = [str(c).lower() for c in dfd.columns]
    for col in ("open", "high", "low", "close", "volume"):
        if col not in dfd.columns:
            return _reject(f"missing_daily_{col}")
        dfd[col] = pd.to_numeric(dfd[col], errors="coerce").abs() if col in ("open", "high", "low", "close", "volume") else dfd[col]
    dfd = dfd.dropna(subset=["open", "high", "low", "close", "volume"]).reset_index(drop=True)
    if len(dfd) < 20:
        return _reject("insufficient_clean_daily")

    ind = calculate_1m_tema_indicators(df_1m, current_price=current_price)
    if ind.empty or len(ind) < 120:
        return _reject("insufficient_1m_ind")

    p0 = float(current_price) if (current_price is not None and current_price > 0) else float(ind["close"].iloc[-1])
    if not np.isfinite(p0) or p0 < 2000.0:
        return _reject("price_lt_2000")

    # 실시간 시세를 일봉 마지막 봉에 반영 (quote_meta가 당일 OHLC를 주면 반영)
    q = quote_meta or {}
    dfd.at[len(dfd) - 1, "close"] = p0
    q_open = float(q.get("open", 0.0) or 0.0)
    q_high = float(q.get("high", 0.0) or 0.0)
    q_low = float(q.get("low", 0.0) or 0.0)
    if q_open > 0:
        dfd.at[len(dfd) - 1, "open"] = q_open
    if q_high > 0:
        dfd.at[len(dfd) - 1, "high"] = max(q_high, p0)
    else:
        dfd.at[len(dfd) - 1, "high"] = max(float(dfd["high"].iloc[-1]), p0)
    if q_low > 0:
        dfd.at[len(dfd) - 1, "low"] = min(q_low, p0)
    else:
        dfd.at[len(dfd) - 1, "low"] = min(float(dfd["low"].iloc[-1]), p0)

    gh = float(ind["theme_gate_high"].iloc[-1])
    gj = float(ind["theme_gijun"].iloc[-1])
    sy = float(ind["theme_seryek"].iloc[-1])
    t5 = float(ind["tema5"].iloc[-1])
    t20 = float(ind["tema20"].iloc[-1])
    t60 = float(ind["tema60"].iloc[-1])
    t120 = float(ind["tema120"].iloc[-1])
    if any(not np.isfinite(v) or v <= 0 for v in (gh, gj, sy, t5, t20, t60, t120)):
        return _reject("strategy_lines_not_ready")

    # 유동성 게이트 (금일 50억+ AND 5일/금일 중 100억+ 실거래대금 확보)
    if "trde_prica" in dfd.columns:
        tv_eok = pd.to_numeric(dfd["trde_prica"], errors="coerce").fillna(0.0).abs() / 100.0
    else:
        tv_eok = ((dfd["high"] + dfd["low"] + dfd["open"] + dfd["close"]) / 4.0) * dfd["volume"] / 100_000_000.0
    tv5_eok = float(tv_eok.iloc[-6:-1].mean()) if len(tv_eok) >= 6 else float(tv_eok.tail(5).mean())
    tv0_eok = max(float(tv_eok.iloc[-1]), float(q.get("supply_eok", 0.0) or 0.0))
    if tv0_eok < 50.0 or tv5_eok < 30.0 or max(tv5_eok, tv0_eok) < 100.0:
        return _reject("low_liquidity_lt_100eok")

    w = min(window_1m, len(ind))
    win = ind.iloc[-w:]
    fast_win = ind.iloc[-min(60, w):]

    vol_1m = pd.to_numeric(ind["volume"], errors="coerce").iloc[-w:] if "volume" in ind.columns else pd.Series(1.0, index=win.index)
    zero_bar_ratio = float(((win["high"] <= win["low"]) | (vol_1m.values <= 0)).mean())
    if zero_bar_ratio > 0.35:
        return _reject("frozen_1m_bars")

    # 1분봉 하락 역배열 및 구름 정배열 비율 부족(35% 미만) 무조건 배제
    t60_slope5 = t60 - float(ind["tema60"].iloc[-6])
    bull_cloud_share = float(win["is_yellow_cloud"].fillna(False).astype(bool).mean())
    if (t60 < t120 * 0.997 and t60_slope5 <= 0) or (bull_cloud_share < 0.35):
        return _reject("1m_bearish_dump")

    # 일봉 하락/투매/과열 상한 배제 (Risk Manager 합의)
    h0 = float(dfd["high"].iloc[-1])
    l0 = float(dfd["low"].iloc[-1])
    o0 = float(dfd["open"].iloc[-1])
    c0 = float(dfd["close"].iloc[-1])
    prev_c = float(dfd["close"].iloc[-2])
    ret_1d = float(q["day_ret_pct"]) if q.get("day_ret_pct") is not None else (((c0 - prev_c) / prev_c * 100.0) if prev_c > 0 else 0.0)
    clv0 = (c0 - l0) / max(h0 - l0, 1e-9)
    upper_wick_ratio = (h0 - max(o0, c0)) / max(h0 - l0, 1e-9)
    day_range_pct = (h0 - l0) / max(l0, 1e-9) * 100.0

    if ret_1d < min_daily_ret_pct:
        return _reject("falling_or_flat_ret")
    if ret_1d > max_daily_ret_pct:
        return _reject("overheated_near_limit_up")
    if ret_1d < 0.0 and clv0 < 0.35:
        return _reject("daily_waterfall_dump")
    if day_range_pct >= 5.0 and c0 < o0 and upper_wick_ratio > 0.60:
        return _reject("blowoff_upper_shadow_dump")
    if q.get("sel_bid") is not None and float(q.get("sel_bid", 1) or 0) == 0 and ret_1d >= 27.0:
        return _reject("limit_up_locked")

    # 수수료(0.23% + 슬리피지) 극복 최소 변동성 게이트
    tr_1m = pd.concat(
        [
            ind["high"] - ind["low"],
            (ind["high"] - ind["close"].shift(1)).abs(),
            (ind["low"] - ind["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr1m_pct = float(tr_1m.rolling(14).mean().iloc[-1]) / p0 * 100.0
    daily_ranges = ((dfd["high"] - dfd["low"]) / dfd["low"].replace(0, np.nan) * 100.0).fillna(0.0)
    avg10d_range = float(daily_ranges.tail(10).mean())
    if not np.isfinite(atr1m_pct) or atr1m_pct < 0.25 or avg10d_range < 3.0:
        return _reject("insufficient_volatility_for_fees")
    if atr1m_pct > 2.0:
        return _reject("extreme_1m_noise_atr_gt_2pct")

    # ── Pillar 1 (30 pts): 최근 상하이격도 (일봉 고저진폭·ATR·BBW·20d 이격도) ──
    clv_s = (dfd["close"] - dfd["low"]) / (dfd["high"] - dfd["low"]).replace(0, np.nan)
    w_clv = 0.40 + 0.60 * clv_s.fillna(0.5).clip(0.0, 1.0)
    last10_w = np.array([0.80 ** k for k in range(10)], dtype=float)
    r10_vals = (w_clv * daily_ranges).iloc[-10:].to_numpy(dtype=float)[::-1]
    r10_bull = float(np.dot(last10_w[: len(r10_vals)], r10_vals) / last10_w[: len(r10_vals)].sum())
    r_eff = 0.60 * r10_bull + 0.40 * float(w_clv.iloc[-1] * daily_ranges.iloc[-1])
    s1_1 = 10.0 * _scale(r_eff, 3.0, 12.0)

    tr_d = pd.concat(
        [
            dfd["high"] - dfd["low"],
            (dfd["high"] - dfd["close"].shift(1)).abs(),
            (dfd["low"] - dfd["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atrd_pct = float(tr_d.rolling(14).mean().iloc[-1]) / p0 * 100.0
    sma20_d = float(dfd["close"].rolling(20).mean().iloc[-1])
    sma5_d = float(dfd["close"].rolling(5).mean().iloc[-1])
    std20_d = float(dfd["close"].rolling(20).std().iloc[-1])
    bbw_d = (4.0 * std20_d / max(sma20_d, 1e-9)) * 100.0
    s1_2 = 8.0 * (0.60 * _scale(atrd_pct, 2.5, 9.0) + 0.40 * _scale(bbw_d, 12.0, 55.0))

    disp20 = (p0 / max(sma20_d, 1e-9) - 1.0) * 100.0
    disp5 = (p0 / max(sma5_d, 1e-9) - 1.0) * 100.0
    hi20 = float(dfd["high"].tail(20).max())
    lo20 = float(dfd["low"].tail(20).min())
    hl_span20 = (hi20 - lo20) / max(lo20, 1e-9) * 100.0
    pos20 = (p0 - lo20) / max(hi20 - lo20, 1e-9)
    s_chan = _scale(hl_span20, 12.0, 45.0) * (0.30 + 0.70 * _scale(pos20, 0.25, 0.85))
    s1_3 = 12.0 * (
        0.45 * _trap(disp20, -2.0, 3.0, 18.0, 35.0, 0.20)
        + 0.25 * _trap(disp5, -1.5, 1.0, 10.0, 22.0, 0.25)
        + 0.30 * s_chan
    )
    s1 = s1_1 + s1_2 + s1_3

    # ── Pillar 2 (20 pts): 1분봉 미시 파동 진폭 & 수수료 극복비 (최적 0.50~1.50%, >2.0% 초노이즈 감점) ──
    r1m_arr = ((win["high"] - win["low"]) / win["low"].replace(0, np.nan) * 100.0).dropna()
    r1m_p75 = float(np.percentile(r1m_arr, 75)) if len(r1m_arr) > 0 else 0.0
    s2_1 = 10.0 * (0.60 * _trap(atr1m_pct, 0.25, 0.50, 1.50, 2.00, 0.25) + 0.40 * _trap(r1m_p75, 0.30, 0.65, 1.80, 3.00, 0.30))

    swing_hi15 = win["high"].rolling(15, min_periods=5).max()
    swing_lo15 = win["low"].rolling(15, min_periods=5).min()
    swing15_pct = ((swing_hi15 - swing_lo15) / swing_lo15.replace(0, np.nan) * 100.0).dropna()
    fee_clear = (float(swing15_pct.median()) / 0.23) if len(swing15_pct) > 0 else 0.0
    disp1m_120 = (p0 / t120 - 1.0) * 100.0
    s2_2 = 10.0 * (0.65 * _scale(fee_clear, 3.0, 12.0) + 0.35 * _trap(disp1m_120, -0.5, 0.4, 4.0, 9.0, 0.25))
    s2 = s2_1 + s2_2

    # ── Pillar 3 (25 pts): 매물벽·저항역전 차단 + 기준선·세력선 돌파 지지 및 상단 여유 공간 ──
    overhead_gijun_pct = ((gj - p0) / p0 * 100.0) if gj > p0 else 0.0
    overhead_seryek_pct = ((sy - p0) / p0 * 100.0) if sy > p0 else 0.0
    overhead_wall_pct = max(overhead_gijun_pct, overhead_seryek_pct)
    if overhead_wall_pct > 3.5:
        return _reject("trapped_below_gijun_wall")

    c_now = max(0.0, (gj - gh) / gh * 100.0)
    hist_mask = (
        win["theme_gijun"].notna()
        & win["theme_gate_high"].notna()
        & (win["theme_gate_high"] > 0)
        & (win["theme_gijun"] > win["theme_gate_high"])
    )
    c_hist = (
        float(((win.loc[hist_mask, "theme_gijun"] - win.loc[hist_mask, "theme_gate_high"]) / win.loc[hist_mask, "theme_gate_high"] * 100.0).median())
        if hist_mask.any()
        else 0.0
    )
    c_eff = (0.65 * c_now + 0.35 * c_hist) if c_now > 0.0 else (0.70 * c_hist)

    support_floor = min(gj, sy)
    support_anchor_pct = ((p0 - support_floor) / max(support_floor, 1e-9)) * 100.0
    headroom_hi20 = max(0.0, (hi20 - p0) / max(p0, 1e-9) * 100.0)
    s_support = _trap(support_anchor_pct, -2.0, 0.2, 4.0, 9.0, 0.25)
    s_headroom = _trap(headroom_hi20, 0.5, 2.5, 12.0, 22.0, 0.45)
    s3_1 = 11.0 * (0.55 * s_support + 0.45 * s_headroom)

    d_gh_sy = (sy - gh) / gh * 100.0
    d_sy_gj = (sy - gj) / max(gj, 1e-9) * 100.0
    s_reach_sy = 1.0 if (-1.0 <= d_gh_sy <= 1.2) else (_scale(d_gh_sy, 3.5, 1.2) if d_gh_sy > 1.2 else _scale(d_gh_sy, -4.0, -1.0))
    s_sy_gj = _scale(d_sy_gj, -0.5, 1.5)
    s_nr = _trap(c_eff / max(atr1m_pct, 0.25), 0.5, 1.2, 3.5, 6.0, 0.40) if p0 >= gj else _scale(3.5 - overhead_wall_pct, 0.0, 3.5)
    s3_2 = 7.0 * (0.40 * s_reach_sy + 0.30 * s_sy_gj + 0.30 * s_nr)

    dist_gh = (p0 - gh) / gh * 100.0
    s3_3 = 7.0 * _trap(dist_gh, -2.5, 0.0, 2.5, 5.0, 0.15)
    s3 = s3_1 + s3_2 + s3_3

    # ── Pillar 4 (25 pts): 1분봉 파동 활성도 & TEMA 60>120 정배열 안정성 ──
    n_gc = int(win["gate_cross_up"].fillna(False).sum())
    n_bo = int(win["is_gate_high_breakout"].fillna(False).sum())
    s4_1 = 8.0 * (0.55 * _trap(float(n_gc), 0.5, 2.0, 8.0, 15.0, 0.30) + 0.45 * _scale(float(n_bo), 0.0, 3.0))

    n_rsi70 = int(win["is_rsi70_cross_up"].fillna(False).sum())
    share_70 = float(win["is_rsi_above_70"].fillna(False).mean())
    rsi_max60 = float(fast_win["rsi14"].max())
    rsi_now = float(ind["rsi14"].iloc[-1])
    s4_2 = 7.0 * (0.50 * _scale(float(n_rsi70), 0.0, 3.0) + 0.25 * _trap(share_70, 0.0, 0.05, 0.35, 0.65, 0.40) + 0.25 * _scale(rsi_max60, 58.0, 75.0))

    spread_60_120 = float(ind["tema60_120_spread_pct"].iloc[-1])
    t60_prev10 = float(ind["tema60"].iloc[-11])
    t120_prev10 = float(ind["tema120"].iloc[-11])
    slope60 = ((t60 - t60_prev10) / t60_prev10 * 100.0) if (np.isfinite(t60_prev10) and t60_prev10 > 0) else 0.0
    slope120 = ((t120 - t120_prev10) / t120_prev10 * 100.0) if (np.isfinite(t120_prev10) and t120_prev10 > 0) else 0.0
    n_dc = int(win["is_tema60_120_dc"].fillna(False).sum())
    s_stab = 1.0 - _scale(float(n_dc), 1.0, 4.0)
    s4_3 = 10.0 * (
        0.30 * _trap(spread_60_120, -0.20, 0.15, 2.00, 5.00, 0.35)
        + 0.25 * _scale(bull_cloud_share, 0.30, 0.90)
        + 0.25 * _scale(0.6 * slope60 + 0.4 * slope120, -0.10, 1.20)
        + 0.20 * s_stab
    )
    s4 = s4_1 + s4_2 + s4_3

    total = round(s1 + s2 + s3 + s4, 4)
    return {
        "code": code,
        "passed": True,
        "score": total,
        "close": round(p0, 2),
        "day_ret_pct": round(ret_1d, 2),
        "day_range_pct": round(day_range_pct, 2),
        "avg10d_range_pct": round(avg10d_range, 2),
        "atr_daily_pct": round(atrd_pct, 2),
        "atr_1m_pct": round(atr1m_pct, 2),
        "bbw_daily_pct": round(bbw_d, 2),
        "disp20_pct": round(disp20, 2),
        "disp5_pct": round(disp5, 2),
        "fee_clearance": round(fee_clear, 2),
        "corridor_eff_pct": round(c_eff, 2),
        "dist_gate_high_pct": round(dist_gh, 2),
        "gate_high_1m": round(gh, 2),
        "seryek_1m": round(sy, 2),
        "gijun_1m": round(gj, 2),
        "rsi14_1m": round(rsi_now, 1),
        "rsi70_cross_cnt": n_rsi70,
        "bull_cloud_share_pct": round(bull_cloud_share * 100.0, 1),
        "tema60_120_spread_pct": round(spread_60_120, 2),
        "tv5_eok": round(tv5_eok, 1),
        "tv0_eok": round(tv0_eok, 1),
        "s1_daily_disparity": round(s1, 2),
        "s2_1m_wave_amp": round(s2, 2),
        "s3_line_headroom": round(s3, 2),
        "s4_wave_bull_bias": round(s4, 2),
        "c_eff": round(c_eff, 4),
        "support_anchor": round(support_anchor_pct, 4),
        "overhead_wall_pct": round(overhead_wall_pct, 4),
        "cloud_rsi": round(bull_cloud_share * (n_rsi70 + 1), 4),
        "reason": "ok",
    }


def _collect_multi_source_seeds(
    client: RealAPIAdapter,
    stocks: Dict[str, Dict[str, Any]],
    include_hts_groups: bool = True,
) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    """조건검색을 제외한 시장 다중 TR + HTS 날짜별 그룹 시드 수집."""
    rc = client.real_client
    sources_map: Dict[str, List[str]] = {}
    code_to_groups: Dict[str, List[str]] = {}

    def _tag(code_raw: Any, src_label: str):
        cc = normalize_code(code_raw)
        if cc in stocks:
            lst = sources_map.setdefault(cc, [])
            if src_label not in lst:
                lst.append(src_label)

    # 1) 거래대금 상위 (ka10032: 코스피 + 코스닥 통합)
    for mrkt_tp, lbl in (("001", "거래대금_KOSPI"), ("101", "거래대금_KOSDAQ")):
        try:
            res = rc.rank_api.top_trading_value_request_ka10032(mrkt_tp=mrkt_tp, mang_stk_incls="0", stex_tp="3")
            for item in (res or {}).get("trde_prica_upper") or []:
                _tag(item.get("stk_cd"), lbl)
        except Exception as e:
            logger.debug(f"ka10032({mrkt_tp}) 조회 예외: {e}")

    # 2) 시가/고가 대비 등락율 상위 (ka10028: 장중 시가-고저 변동 주도주)
    for sort_tp, lbl in (("1", "시가대비상위"), ("2", "고가대비상위")):
        try:
            res = rc.stock_info_api.rate_of_change_compared_to_opening_price_request_ka10028(
                sort_type=sort_tp,
                trade_quantity_condition="0000",
                market_type="000",
                updown_include="0",
                stock_condition="16",
                credit_condition="0",
                trade_price_condition="100",
                fluctuation_condition="1",
                stock_exchange_type="3",
            )
            for item in (res or {}).get("open_pric_pre_flu_rt") or []:
                _tag(item.get("stk_cd"), lbl)
        except Exception as e:
            logger.debug(f"ka10028({sort_tp}) 조회 예외: {e}")

    # 3) 전일대비 등락률 상위 (ka10027: ETF/ETN 제외, 10억+)
    try:
        res = rc.rank_api.top_day_over_day_change_rate_request_ka10027(
            mrkt_tp="000",
            sort_tp="1",
            trde_qty_cnd="0000",
            stk_cnd="16",
            crd_cnd="0",
            updown_incls="0",
            pric_cnd="0",
            trde_prica_cnd="100",
            stex_tp="3",
        )
        for item in (res or {}).get("pred_pre_flu_rt_upper") or []:
            _tag(item.get("stk_cd"), "등락률상위")
    except Exception as e:
        logger.debug(f"ka10027 조회 예외: {e}")

    # 4) 당일 거래회전율 상위 (ka10030)
    try:
        res = rc.rank_api.top_trading_volume_today_request_ka10030(
            mrkt_tp="000",
            sort_tp="2",
            mang_stk_incls="16",
            crd_tp="0",
            trde_qty_tp="0",
            pric_tp="0",
            trde_prica_tp="100",
            mrkt_open_tp="0",
            stex_tp="3",
        )
        for item in (res or {}).get("tdy_trde_qty_upper") or []:
            _tag(item.get("stk_cd"), "회전율상위")
    except Exception as e:
        logger.debug(f"ka10030 조회 예외: {e}")

    # 5) 변동성완화장치(VI) 상승 발동 종목 (ka10054)
    try:
        res = rc.stock_info_api.volatility_mitigation_device_triggered_stocks_request_ka10054(
            market_type="000",
            before_market_type="0",
            motion_type="0",
            motion_direction="1",
            stock_exchange_type="3",
        )
        for item in (res or {}).get("motn_stk") or []:
            _tag(item.get("stk_cd"), "VI변동성")
    except Exception as e:
        logger.debug(f"ka10054 조회 예외: {e}")

    # 6) 로컬 HTS 날짜별 그룹 (0 API call)
    if include_hts_groups:
        try:
            _, code_to_groups = load_hts_portfolio_groups(date_groups_only=True)
            for cc in code_to_groups:
                _tag(cc, "HTS날짜그룹")
        except Exception as e:
            logger.debug(f"HTS Portfolio.dat 로드 스킵: {e}")

    return sources_map, code_to_groups


def _prescreen_stage2_ka10095(
    client: RealAPIAdapter,
    candidate_codes: List[str],
    stocks: Dict[str, Dict[str, Any]],
    sources_map: Dict[str, List[str]],
    protected_codes: set,
    min_supply_eok: float = 30.0,
) -> Dict[str, Dict[str, Any]]:
    """ka10095 50종목 일괄 시세로 일중 진폭·양봉우위·거래대금·계좌보호 1차 스크리닝."""
    quotes: Dict[str, Dict[str, Any]] = {}
    stock_info_api = getattr(getattr(client, "real_client", None), "stock_info_api", None)
    if stock_info_api is None:
        return quotes

    for idx in range(0, len(candidate_codes), 50):
        chunk = candidate_codes[idx: idx + 50]
        try:
            res = stock_info_api.watchlist_stock_information_request_ka10095(stock_code="|".join(chunk))
            if not res or res.get("return_code", 0) != 0:
                continue
            for item in res.get("atn_stk_infr") or []:
                cc = normalize_code(item.get("stk_cd", ""))
                if not cc or cc not in stocks or cc in protected_codes:
                    continue
                cur_prc = _clean_num(item.get("cur_prc") or item.get("clos_prc"))
                open_prc = _clean_num(item.get("open_pric") or item.get("open_prc") or item.get("opn_prc"))
                high_prc = _clean_num(item.get("high_pric") or item.get("high_prc") or item.get("hg_prc"))
                low_prc = _clean_num(item.get("low_pric") or item.get("low_prc") or item.get("lw_prc"))
                vol = _clean_num(item.get("trde_qty"))
                trde_prica_m = _clean_num(item.get("trde_prica"))
                flu_rt = float(_clean_signed_num(item.get("flu_rt")) or 0.0)
                sel_bid = _clean_num(item.get("sel_bid"))

                if cur_prc < 2000.0 or open_prc <= 0 or high_prc <= 0 or low_prc <= 0:
                    continue
                est_supply = ((high_prc + low_prc + open_prc + cur_prc) / 4.0) * vol / 1e8 if vol > 0 else 0.0
                supply_eok = max(est_supply, trde_prica_m / 100.0)
                if supply_eok < min_supply_eok:
                    continue

                range_pct = (high_prc - low_prc) / max(low_prc, 1e-9) * 100.0
                clv = (cur_prc - low_prc) / max(high_prc - low_prc, 1e-9)
                upper_shadow = (high_prc - max(open_prc, cur_prc)) / max(high_prc - low_prc, 1e-9)

                # 명백한 하락/투매/상한가 잠김 사전 배제
                if flu_rt < 0.0 or flu_rt > 24.5:
                    continue
                if cur_prc < open_prc and clv < 0.40:
                    continue
                if range_pct >= 5.0 and cur_prc < open_prc and upper_shadow > 0.65:
                    continue
                if sel_bid == 0 and flu_rt >= 27.0:
                    continue

                prelim = range_pct * (0.45 + 0.55 * clv) * min(2.0, 1.0 + 0.1 * len(sources_map.get(cc, [])))
                quotes[cc] = {
                    "code": cc,
                    "name": str(item.get("stk_nm") or stocks[cc]["name"]).strip(),
                    "close": cur_prc,
                    "open": open_prc,
                    "high": high_prc,
                    "low": low_prc,
                    "day_ret_pct": flu_rt,
                    "range_pct": range_pct,
                    "clv": clv,
                    "supply_eok": round(supply_eok, 1),
                    "sel_bid": sel_bid,
                    "prelim_score": round(prelim, 3),
                }
        except Exception as e:
            logger.debug(f"ka10095 2단계 예외 ({idx}): {e}")
    return quotes


def _detect_venue_info(client: RealAPIAdapter, code: str) -> Tuple[str, bool, str]:
    """2026 통합 애프터마켓 체제 반영 거래가능 세션 및 NXT 지원 여부 판정 (ka10100 글로벌 리미터 경유)"""
    nxt_ok = False
    try:
        rc = getattr(client, "real_client", None)
        if rc is not None and hasattr(rc, "is_nxt_enabled"):
            nxt_ok = bool(rc.is_nxt_enabled(code))
        elif rc is not None and hasattr(rc, "stock_info_api"):
            res = rc.stock_info_api.stock_information_inquiry_request_ka10100(stock_code=code)
            if isinstance(res, dict):
                nxt_ok = str(res.get("nxtEnable", "") or "").strip().upper() == "Y"
    except Exception:
        nxt_ok = False
    if nxt_ok:
        return "NXT+KRX", True, "08:00~20:00(NXT+KRX통합)"
    return "KRX", False, "09:00~15:30+16:00~20:00(KRX애프터)"


def _was_updated_after_close_today(json_path: str = TOP5_JSON_PATH) -> bool:
    """오늘 정규장 마감(15:30) 이후 이미 Top 5 파일이 업그레이드되었는지 확인."""
    if not os.path.exists(json_path):
        return False
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw_ts = str(data.get("scanned_at", "") or "").strip()
        if not raw_ts:
            return False
        scanned_dt = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S")
        now_dt = datetime.now()
        return (
            scanned_dt.date() == now_dt.date()
            and scanned_dt.time() >= datetime.strptime("15:30:00", "%H:%M:%S").time()
            and len(data.get("candidates") or []) >= 1
        )
    except Exception:
        return False


def run_find_top5(
    top_n: int = 10,
    deep_limit: int = 25,
    include_hts_groups: bool = True,
    dry_run: bool = False,
    client: Optional[RealAPIAdapter] = None,
    skip_if_updated_today: bool = False,
    use_hts_overlap: bool = True,
) -> Dict[str, Any]:
    if use_hts_overlap and include_hts_groups:
        try:
            try:
                from execution.find_hts_overlap_defense_stocks import run_hts_overlap_defense_scan
            except ImportError:
                from find_hts_overlap_defense_stocks import run_hts_overlap_defense_scan
            return run_hts_overlap_defense_scan(
                top_n=max(5, min(10, int(top_n))),
                dry_run=dry_run,
                client=client,
                skip_if_updated_today=skip_if_updated_today,
            )
        except FileNotFoundError as fnf:
            logger.warning(f"⚠️ HTS Portfolio.dat 미발견({fnf}) ➔ 기존 전시장 스캐너로 폴백합니다.")

    if skip_if_updated_today and _was_updated_after_close_today():
        logger.info("⏭️ 오늘 정규장 마감 이후 Top 5 업그레이드가 이미 완료되어 재실행을 스킵합니다 (토큰 보호).")
        with open(TOP5_JSON_PATH, "r", encoding="utf-8") as f:
            return json.load(f)

    if client is None:
        client = RealAPIAdapter()

    # 계좌 기존 보유/관심 1주 종목 보호용 제외 세트 확보
    protected_codes: set = set()
    try:
        acc_h = client.get_account_holdings()
        if getattr(client, "last_holdings_fetch_ok", True) and isinstance(acc_h, dict):
            protected_codes = {normalize_code(c) for c, v in acc_h.items() if int(v.get("qty", 0) or 0) > 0}
    except Exception:
        pass
    logger.info(f"🛡️ 계좌 기존 보유/관종 보호 제외 종목: {len(protected_codes)}개")

    stocks = collect_market_stocks(client)
    logger.info(f"📋 Stage 0: 보통주 유니버스 {len(stocks)}종목 확보")

    sources_map, code_to_groups = _collect_multi_source_seeds(client, stocks, include_hts_groups=include_hts_groups)
    seed_codes = list(sources_map.keys())
    logger.info(f"🌐 Stage 1: 다중 TR + HTS 시드 합집합 {len(seed_codes)}종목 수집 (조건검색 미사용)")

    stage2_quotes = _prescreen_stage2_ka10095(client, seed_codes, stocks, sources_map, protected_codes)
    ranked_stage2 = sorted(
        stage2_quotes.values(),
        key=lambda x: (-float(x["prelim_score"]), -float(x["range_pct"]), -float(x["supply_eok"])),
    )
    finalists = ranked_stage2[: max(top_n * 3, deep_limit)]
    logger.info(f"⚡ Stage 2: ka10095 필터 통과 {len(stage2_quotes)}종목 ➔ 정밀 분석 대상 상위 {len(finalists)}종목")

    known_venues = _load_known_venues()
    passed_list: List[Dict[str, Any]] = []
    fail_counts: Dict[str, int] = {}

    for idx, q in enumerate(finalists, start=1):
        cc = q["code"]
        nm = q["name"]
        try:
            df_daily = client.get_daily_candles(cc)
            df_1m = client.get_1m_candles(cc, limit=2400)
            res = score_1m_volatility_candidate(
                code=cc,
                df_daily=df_daily,
                df_1m=df_1m,
                current_price=q["close"],
                quote_meta=q,
            )
            if not res["passed"]:
                rs = str(res["reason"])
                fail_counts[rs] = fail_counts.get(rs, 0) + 1
                logger.info(f"   ⏭️ [{idx}/{len(finalists)}] {nm}({cc}) 제외: {rs}")
                continue

            venue, nxt_enabled, session_scope = _detect_venue_info(client, cc)
            res.update(
                {
                    "name": nm,
                    "market": stocks[cc]["market"],
                    "venue": venue,
                    "nxt_enabled": nxt_enabled,
                    "aftermarket_tradable": True,
                    "session_scope": session_scope,
                    "sources": sources_map.get(cc, []),
                    "hts_groups": code_to_groups.get(cc, [])[:5],
                    "prelim_score": q["prelim_score"],
                }
            )
            passed_list.append(res)
            logger.info(
                f"   ✅ [{idx}/{len(finalists)}] {nm}({cc})[{session_scope}] "
                f"총점 {res['score']:.1f} (이격:{res['s1_daily_disparity']:.1f}/1m파동:{res['s2_1m_wave_amp']:.1f}/"
                f"통로:{res['s3_line_headroom']:.1f}/추세:{res['s4_wave_bull_bias']:.1f}) | "
                f"금일진폭:{res['day_range_pct']:.1f}%·10일진폭:{res['avg10d_range_pct']:.1f}%·수급:{res['tv0_eok']:.0f}억"
            )
        except Exception as e:
            fail_counts["exception"] = fail_counts.get("exception", 0) + 1
            logger.debug(f"[{nm}({cc})] 3단계 분석 예외: {e}")

    passed_list.sort(
        key=lambda r: (
            -round(float(r["score"]), 4),
            -round(float(r.get("support_anchor", r["c_eff"])), 4),
            -round(float(r["cloud_rsi"]), 4),
            -round(float(r["tv5_eok"]), 2),
            r["code"],
        )
    )
    top5 = passed_list[:top_n]
    now_dt = datetime.now()

    payload = {
        "description": "3인 AI 매니저 합의 기반 조건검색 무의존 상하이격도 Top 5 관심종목 (1분봉 전략 · 2026 통합 애프터마켓 호환)",
        "scanned_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "multi_tr_no_condition_ai_panel",
        "universe_counts": {
            "stage0_common": len(stocks),
            "stage1_seeds": len(seed_codes),
            "stage2_prescreened": len(stage2_quotes),
            "stage3_evaluated": len(finalists),
            "stage3_passed": len(passed_list),
            "top_selected": len(top5),
        },
        "fail_counts": fail_counts,
        "codes": {m["code"]: m["name"] for m in top5},
        "aftermarket_codes": {m["code"]: m["name"] for m in top5},
        "krx_only_codes": {m["code"]: m["name"] for m in top5 if not m.get("nxt_enabled")},
        "nxt_codes": {m["code"]: m["name"] for m in top5 if m.get("nxt_enabled")},
        "candidates": top5,
    }

    print("\n" + "=" * 116)
    print(f" 🏆 [AI 매니저 합의 · 조건검색 무의존 상하이격도 TOP {len(top5)}] ({payload['scanned_at']})")
    print("-" * 116)
    for rk, m in enumerate(top5, start=1):
        print(
            f" {rk}. [{m['name']}({m['code']})][{m['market']}/{m['session_scope']}] "
            f"총점:{m['score']:>5.1f} | 종가:{m['close']:>8,.0f}({m['day_ret_pct']:+5.2f}%) | "
            f"당일진폭:{m['day_range_pct']:>5.1f}% · 10일진폭:{m['avg10d_range_pct']:>5.1f}% · 1mATR:{m['atr_1m_pct']:>4.2f}% | "
            f"20일격:{m['disp20_pct']:+5.1f}% | 여유폭:{m['corridor_eff_pct']:>4.2f}% | RSI:{m['rsi14_1m']:>4.1f} | "
            f"금일:{m['tv0_eok']:>6.0f}억(5일:{m['tv5_eok']:>5.0f}억) | 시드:{'+'.join(m['sources'][:3])}"
        )
    print("=" * 116 + "\n")

    if not dry_run:
        _save_top5_outputs(payload, top5, json_path=TOP5_JSON_PATH, csv_path=TOP5_CSV_PATH)

    return payload


def _save_top5_outputs(
    payload: Dict[str, Any],
    top5: List[Dict[str, Any]],
    json_path: str = TOP5_JSON_PATH,
    csv_path: str = TOP5_CSV_PATH,
) -> None:
    """Top 5 선정 결과를 JSON 및 CSV 파일로 일관 저장합니다."""
    with open(json_path, "w", encoding="utf-8") as jf:
        json.dump(payload, jf, ensure_ascii=False, indent=2)

    fieldnames = [
        "순위", "종목코드", "종목명", "시장", "거래가능세션", "애프터마켓(16~20)", "총점",
        "현재가", "등락률(%)", "당일상하진폭(%)", "10일평균진폭(%)", "일봉ATR(%)",
        "1분봉ATR(%)", "20일이격도(%)", "지표통로여유폭(%)", "수수료극복비(배)",
        "1분고가선", "1분세력선", "1분기준선", "1분RSI14", "1분정배열비율(%)",
        "금일거래대금(억)", "5일평균거래대금(억)", "선별출처", "HTS그룹",
    ]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as cf:
        writer = csv.DictWriter(cf, fieldnames=fieldnames)
        writer.writeheader()
        for rk, m in enumerate(top5, start=1):
            writer.writerow(
                {
                    "순위": rk,
                    "종목코드": m["code"],
                    "종목명": m["name"],
                    "시장": m.get("market", "KOSDAQ"),
                    "거래가능세션": m.get("session_scope", ""),
                    "애프터마켓(16~20)": "가능",
                    "총점": round(float(m.get("score", 0.0) or 0.0), 4),
                    "현재가": int(round(float(m.get("close", 0.0) or 0.0))),
                    "등락률(%)": m.get("day_ret_pct", 0.0),
                    "당일상하진폭(%)": m.get("day_range_pct", 0.0),
                    "10일평균진폭(%)": m.get("avg10d_range_pct", 0.0),
                    "일봉ATR(%)": m.get("atr_daily_pct", 0.0),
                    "1분봉ATR(%)": m.get("atr_1m_pct", 0.0),
                    "20일이격도(%)": m.get("disp20_pct", 0.0),
                    "지표통로여유폭(%)": m.get("corridor_eff_pct", 0.0),
                    "수수료극복비(배)": m.get("fee_clearance", 0.0),
                    "1분고가선": m.get("gate_high_1m", 0.0),
                    "1분세력선": m.get("seryek_1m", 0.0),
                    "1분기준선": m.get("gijun_1m", 0.0),
                    "1분RSI14": m.get("rsi14_1m", 0.0),
                    "1분정배열비율(%)": m.get("bull_cloud_share_pct", 0.0),
                    "금일거래대금(억)": m.get("tv0_eok", 0.0),
                    "5일평균거래대금(억)": m.get("tv5_eok", 0.0),
                    "선별출처": "|".join(m.get("sources") or []),
                    "HTS그룹": ",".join(m.get("hts_groups") or []),
                }
            )
    logger.info(f"💾 Top 5 관심종목 저장 완료: {json_path}, {csv_path}")


def refresh_intraday_top5(
    watchlist_path: str = TOP5_JSON_PATH,
    protected_codes: Optional[set] = None,
    top_n: int = 5,
    client: Optional[RealAPIAdapter] = None,
    mark_label: str = "10:00",
    now_dt: Optional[datetime] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    🔄 [장중 09:30 / 10:00 / 10:30 동적 Top 5 리밸런싱]
    - 당일 실거래대금이 장중 기준에 현저히 미달(고착/소외)하면서 추세도 무너진 기존 후보를 퇴출하고,
      당일 실제 시장을 주도하는 실시간 상하이격도 주도주로 빈 슬롯을 자동 충원합니다.
    - protected_codes(보유/기존 1주 마커) 종목은 절대 퇴출하거나 재선정하지 않습니다.
    """
    if not watchlist_path or not os.path.exists(watchlist_path):
        return {"changed": False, "evicted": [], "added": []}

    with open(watchlist_path, "r", encoding="utf-8") as rf:
        cur_payload = json.load(rf)
    cur_cands = list(cur_payload.get("candidates") or [])
    if not cur_cands:
        return {"changed": False, "evicted": [], "added": []}

    if client is None:
        client = RealAPIAdapter()

    prot = {normalize_code(c) for c in (protected_codes or set()) if c}
    rc = getattr(client, "real_client", None)
    stock_info_api = getattr(rc, "stock_info_api", None)
    cur_dt = now_dt or datetime.now()
    is_early_mark = str(mark_label).startswith("09:") or cur_dt.strftime("%H:%M") < "10:00"
    base_tv_min = 45.0 if is_early_mark else 80.0
    ratio_tv_min = 0.12 if is_early_mark else 0.18

    live_quotes: Dict[str, Dict[str, float]] = {}
    cand_codes = [normalize_code(c.get("code", "")) for c in cur_cands if c.get("code")]
    if stock_info_api is not None and cand_codes:
        try:
            q_res = stock_info_api.watchlist_stock_information_request_ka10095(stock_code="|".join(cand_codes))
            for item in (q_res or {}).get("atn_stk_infr") or []:
                cc = normalize_code(item.get("stk_cd", ""))
                if not cc:
                    continue
                cur_p = _clean_num(item.get("cur_prc") or item.get("clos_prc"))
                open_p = _clean_num(item.get("open_pric") or item.get("open_prc") or item.get("opn_prc"))
                high_p = _clean_num(item.get("high_pric") or item.get("high_prc") or item.get("hg_prc"))
                low_p = _clean_num(item.get("low_pric") or item.get("low_prc") or item.get("lw_prc"))
                vol = _clean_num(item.get("trde_qty"))
                tp_m = _clean_num(item.get("trde_prica"))
                est_val = ((high_p + low_p + open_p + cur_p) / 4.0) * vol / 1e8 if (vol > 0 and cur_p > 0) else 0.0
                live_quotes[cc] = {
                    "supply_eok": max(est_val, tp_m / 100.0),
                    "flu_rt": float(_clean_signed_num(item.get("flu_rt")) or 0.0),
                    "close": cur_p,
                }
        except Exception as qe:
            logger.debug(f"장중 Top5 기존후보 시세 조회 예외: {qe}")

    kept: List[Dict[str, Any]] = []
    evicted: List[str] = []
    for cand in cur_cands:
        cc = normalize_code(cand.get("code", ""))
        if not cc:
            continue
        if cc in prot:
            kept.append(cand)
            continue
        lq = live_quotes.get(cc)
        if not lq:
            kept.append(cand)
            continue

        prev_tv5 = float(cand.get("tv5_eok", 0.0) or cand.get("tv0_eok", 0.0) or 0.0)
        req_tv = max(base_tv_min, prev_tv5 * ratio_tv_min)
        live_tv = float(lq["supply_eok"])
        cand["tv0_eok"] = round(live_tv, 1)
        if live_tv >= req_tv and float(lq["flu_rt"]) >= -3.0:
            kept.append(cand)
            continue

        # 반등 예외: 이미 SMA 20>40>60 정배열 + TEMA5>60 이면서 최소 거래대금(25억+)이 살아있으면 잔류 허용
        keep_rebound = False
        if live_tv >= 25.0 and hasattr(client, "get_1m_candles"):
            try:
                df_1m_c = client.get_1m_candles(cc, limit=240)
                if isinstance(df_1m_c, pd.DataFrame) and len(df_1m_c) >= 60:
                    ind_c = calculate_1m_tema_indicators(df_1m_c, current_price=float(lq["close"] or 0.0))
                    if not ind_c.empty:
                        lc = ind_c.iloc[-1]
                        if bool(lc.get("is_sma20_40_60_aligned", False)) and bool(lc.get("is_tema5_60_bull", False)):
                            keep_rebound = True
            except Exception:
                pass
        if keep_rebound:
            kept.append(cand)
        else:
            evicted.append(cc)

    need_slots = max(0, top_n - len(kept))
    added_cands: List[Dict[str, Any]] = []
    if need_slots > 0:
        kept_codes = {normalize_code(c.get("code", "")) for c in kept}
        excl_codes = prot | kept_codes | set(evicted)
        try:
            stocks = collect_market_stocks(client)
            sources_map, code_to_groups = _collect_multi_source_seeds(client, stocks, include_hts_groups=True)
            seed_codes = [c for c in sources_map.keys() if c not in excl_codes]
            stage2_quotes = _prescreen_stage2_ka10095(
                client, seed_codes, stocks, sources_map, excl_codes, min_supply_eok=base_tv_min
            )
            ranked = sorted(
                stage2_quotes.values(),
                key=lambda x: (-float(x["prelim_score"]), -float(x["range_pct"]), -float(x["supply_eok"])),
            )
            for q in ranked[: max(need_slots * 5, 15)]:
                if len(added_cands) >= need_slots:
                    break
                cc = q["code"]
                try:
                    df_d = client.get_daily_candles(cc)
                    df_1m = client.get_1m_candles(cc, limit=2400)
                    res = score_1m_volatility_candidate(
                        code=cc, df_daily=df_d, df_1m=df_1m, current_price=q["close"], quote_meta=q
                    )
                    if not res.get("passed"):
                        continue
                    venue, nxt_enabled, session_scope = _detect_venue_info(client, cc)
                    res.update(
                        {
                            "name": q["name"],
                            "market": stocks.get(cc, {}).get("market", "KOSDAQ"),
                            "venue": venue,
                            "nxt_enabled": nxt_enabled,
                            "aftermarket_tradable": True,
                            "session_scope": session_scope,
                            "sources": sources_map.get(cc, []),
                            "hts_groups": code_to_groups.get(cc, [])[:5],
                            "prelim_score": q["prelim_score"],
                        }
                    )
                    added_cands.append(res)
                except Exception:
                    continue
        except Exception as re_err:
            logger.debug(f"장중 Top5 신규 후보 충원 예외: {re_err}")

    if not evicted and not added_cands:
        return {"changed": False, "evicted": [], "added": []}

    merged = (kept + added_cands)[:top_n]
    new_payload = dict(cur_payload)
    new_payload["intraday_refreshed_at"] = cur_dt.strftime("%Y-%m-%d %H:%M:%S")
    new_payload["intraday_refresh_mark"] = mark_label
    new_payload["codes"] = {m["code"]: m["name"] for m in merged}
    new_payload["aftermarket_codes"] = {m["code"]: m["name"] for m in merged}
    new_payload["krx_only_codes"] = {m["code"]: m["name"] for m in merged if not m.get("nxt_enabled")}
    new_payload["nxt_codes"] = {m["code"]: m["name"] for m in merged if m.get("nxt_enabled")}
    new_payload["candidates"] = merged

    if not dry_run:
        csv_out = os.path.splitext(watchlist_path)[0] + ".csv" if watchlist_path != TOP5_JSON_PATH else TOP5_CSV_PATH
        _save_top5_outputs(new_payload, merged, json_path=watchlist_path, csv_path=csv_out)

    return {
        "changed": True,
        "evicted": evicted,
        "added": [m["code"] for m in added_cands],
        "payload": new_payload,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="HTS 5거래일 중첩·4봉전 방어(기본) 또는 조건검색 무의존 상하이격도 관심종목 발굴기")
    parser.add_argument("--top-n", type=int, default=10, help="선별할 종목 수 (기본 10, 5~10 이내)")
    parser.add_argument("--deep-limit", type=int, default=25, help="레거시 모드 1분봉 정밀 분석 대상 수 (기본 25)")
    parser.add_argument("--no-hts", action="store_true", help="HTS 날짜별 그룹 시드 제외")
    parser.add_argument("--legacy", action="store_true", help="기존 전시장 상하이격도 스캐너 실행")
    parser.add_argument("--skip-if-updated-today", action="store_true", help="금일 정규장 마감 이후 이미 갱신된 경우 재실행 스킵")
    parser.add_argument("--dry-run", action="store_true", help="파일 저장 없이 콘솔 출력만 수행")
    args = parser.parse_args()
    run_find_top5(
        top_n=args.top_n,
        deep_limit=args.deep_limit,
        include_hts_groups=(not args.no_hts),
        dry_run=args.dry_run,
        skip_if_updated_today=args.skip_if_updated_today,
        use_hts_overlap=(not args.legacy),
    )
