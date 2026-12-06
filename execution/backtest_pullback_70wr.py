"""
backtest_pullback_70wr.py - 고승률(70%+) 저빈도 눌림목 스윙 전략 백테스트
================================================================================
- 대상: .tmp/backtest_100_cache/ 에 캐시된 100종목 2년치 데이터 (일봉 + 60분봉)
- 비용: 왕복 거래비용 0.30% (편도 0.15% 슬리피지·수수료)
- 포트폴리오: 2슬롯 (종목당 총자산 49.0% 제한, 보유 청산 후 다음 봉부터 재진입 허용)
- 시장 국면: 당일(D-1 확정 종가 기준) 100종목 중 종가 > 20일 SMA 비율 >= 50% (또는 55%)
- 일봉 주도주: D-1 기준 SMA5>SMA20>SMA60 정배열 & 종가>일봉기준선 & 최근 20거래일 일봉 급등관문선 돌파 이력
- 60분봉 눌림목: 직전 60분봉 저가가 60m 기준선/세력선 ±1.5% 지지 접촉 OR RSI(14)<=45 눌림 후
                 현재 60분봉 양봉(종가>시가) & 60m 기준선·세력선 위 안착
- 청산 비교:
    * 조합 A: 익절 +3.0% (또는 60m 기준선 상향 변곡) / 손절 -5.0% / 최대 10거래일 타임컷
    * 조합 B: 익절 +3.5% (또는 60m 기준선 상향 변곡) / 손절 -5.5% / 최대 15거래일 타임컷
    * 조합 C: 익절 +4.0% (또는 60m 급등관문고가선 도달) / 손절 -6.0% / 일봉 기준선 종가 이탈 시 즉시 손절
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import warnings
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for p in (PROJECT_ROOT, CURRENT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from execution.backtest_swing_60m_100 import (  # noqa: E402
    TradeRecord,
    _summarize_trades,
    build_point_in_time_daily_metrics,
    fetch_and_cache_universe,
    load_selected_100_universe,
    precompute_daily_lookup,
)
from execution.indicators import (  # noqa: E402
    calculate_all_60m_indicators,
    calculate_rsi,
    calculate_sma,
    calculate_theme_gate_line,
)
from execution.swing_60m_bot import score_60m_entry_candidate  # noqa: E402

REPORT_JSON_PATH = os.path.join(PROJECT_ROOT, ".tmp", "pullback_70wr_report.json")


@dataclass(frozen=True)
class ExitComboConfig:
    """조합 A / B / C / D1~D4 청산·국면 설정."""

    name: str
    breadth_min_pct: float
    tp_pct: Optional[float]
    sl_pct: float
    use_gijun_upward_tp: bool = False
    use_gate_high_tp: bool = False
    max_hold_days: Optional[int] = None
    use_daily_gijun_close_stop: bool = False
    support_reclaim_mode: str = "all"  # "all": 기준선·세력선 모두 상회 / "any": 터치·유효선 중 상회
    # D3 분할 추세추종 파라미터
    partial_tp_pct: Optional[float] = None
    partial_ratio: float = 0.5
    partial_bep_floor_pct: float = 0.5
    final_tp_pct: Optional[float] = None
    # D4 순수 일봉 트레일링 스톱 파라미터
    trail_trigger_pct: Optional[float] = None
    trail_drop_pct: float = 2.5


def precompute_pullback_60m_table(df_60m: pd.DataFrame) -> pd.DataFrame:
    """
    미래 참조 없이(인과적) 60분봉 눌림목 진입 및 청산 판단용 지표 테이블 사전 계산.
    """
    df_ind = calculate_all_60m_indicators(df_60m, p1=5, p2=20, p_slow=60)
    rsi14 = calculate_rsi(df_ind["close"], period=14)

    o_arr = pd.to_numeric(df_ind["open"], errors="coerce").to_numpy(dtype=float)
    h_arr = pd.to_numeric(df_ind["high"], errors="coerce").to_numpy(dtype=float)
    l_arr = pd.to_numeric(df_ind["low"], errors="coerce").to_numpy(dtype=float)
    c_arr = pd.to_numeric(df_ind["close"], errors="coerce").to_numpy(dtype=float)
    t5_arr = pd.to_numeric(df_ind["tema_fast"], errors="coerce").to_numpy(dtype=float)
    t20_arr = pd.to_numeric(df_ind["tema_slow"], errors="coerce").to_numpy(dtype=float)
    gate_arr = pd.to_numeric(df_ind.get("theme_gate"), errors="coerce").to_numpy(dtype=float)
    gate_high_arr = pd.to_numeric(df_ind.get("theme_gate_high"), errors="coerce").to_numpy(dtype=float)
    gijun_arr = pd.to_numeric(df_ind.get("theme_gijun"), errors="coerce").to_numpy(dtype=float)
    seryek_arr = pd.to_numeric(df_ind.get("theme_seryek"), errors="coerce").to_numpy(dtype=float)
    rsi_arr = pd.to_numeric(rsi14, errors="coerce").to_numpy(dtype=float)
    ts_arr = df_ind.index.to_pydatetime()

    n = len(df_ind)
    records: List[Dict[str, Any]] = []
    for i in range(n):
        ts = ts_arr[i]
        date_str = ts.strftime("%Y%m%d")
        c_cur = float(c_arr[i])
        o_cur = float(o_arr[i]) if np.isfinite(o_arr[i]) else c_cur
        h_cur = float(h_arr[i]) if np.isfinite(h_arr[i]) else c_cur
        l_cur = float(l_arr[i]) if np.isfinite(l_arr[i]) else c_cur
        g_cur = float(gijun_arr[i]) if np.isfinite(gijun_arr[i]) else 0.0
        s_cur = float(seryek_arr[i]) if np.isfinite(seryek_arr[i]) else 0.0
        gh_cur = float(gate_high_arr[i]) if np.isfinite(gate_high_arr[i]) else 0.0
        gt_cur = float(gate_arr[i]) if np.isfinite(gate_arr[i]) else 0.0
        t5_c = float(t5_arr[i]) if np.isfinite(t5_arr[i]) else 0.0
        t5_p = float(t5_arr[i - 1]) if i > 0 and np.isfinite(t5_arr[i - 1]) else np.nan
        t20_c = float(t20_arr[i]) if np.isfinite(t20_arr[i]) else 0.0
        rsi_cur = float(rsi_arr[i]) if np.isfinite(rsi_arr[i]) else 50.0

        valid = bool(
            i >= 65
            and np.isfinite(c_cur)
            and c_cur > 0
            and np.isfinite(o_cur)
            and np.isfinite(t5_p)
            and t20_c > 0
        )
        if not valid:
            records.append({"timestamp": ts, "date_str": date_str, "valid": False, "price": c_cur})
            continue

        # 직전 60분봉 눌림 조건 (인과적 i-1 확정봉 기준)
        l_prev = float(l_arr[i - 1]) if np.isfinite(l_arr[i - 1]) else 0.0
        g_prev = float(gijun_arr[i - 1]) if np.isfinite(gijun_arr[i - 1]) else 0.0
        s_prev = float(seryek_arr[i - 1]) if np.isfinite(seryek_arr[i - 1]) else 0.0
        rsi_prev = float(rsi_arr[i - 1]) if np.isfinite(rsi_arr[i - 1]) else 50.0

        touch_gijun = bool(g_prev > 0 and l_prev > 0 and (g_prev * 0.985 <= l_prev <= g_prev * 1.015))
        touch_seryek = bool(s_prev > 0 and l_prev > 0 and (s_prev * 0.985 <= l_prev <= s_prev * 1.015))
        rsi_pullback = bool(rsi_prev <= 45.0)
        prev_pullback_ok = bool(touch_gijun or touch_seryek or rsi_pullback)

        # 현재 60분봉 양봉 반등 및 지지선 위 안착
        is_bull_candle = bool(c_cur > o_cur)
        above_gijun = bool(g_cur > 0 and c_cur > g_cur)
        above_seryek = bool(s_cur > 0 and c_cur > s_cur)
        settled_all = bool(above_gijun and (s_cur <= 0 or above_seryek))
        settled_any = bool(above_gijun or above_seryek)

        is_last_bar_of_day = bool(i == n - 1 or ts_arr[i + 1].strftime("%Y%m%d") != date_str)

        records.append({
            "timestamp": ts,
            "date_str": date_str,
            "dt_str": ts.strftime("%Y-%m-%d %H:%M"),
            "valid": True,
            "price": c_cur,
            "open": o_cur,
            "high": h_cur,
            "low": l_cur,
            "rsi14": rsi_cur,
            "prev_rsi14": rsi_prev,
            "t5_slope": t5_c - t5_p,
            "gate_60m": gt_cur,
            "gate_high_60m": gh_cur,
            "gijun_60m": g_cur,
            "seryek_60m": s_cur,
            "touch_gijun": touch_gijun,
            "touch_seryek": touch_seryek,
            "rsi_pullback": rsi_pullback,
            "entry_pullback_all": bool(prev_pullback_ok and is_bull_candle and settled_all),
            "entry_pullback_any": bool(prev_pullback_ok and is_bull_candle and settled_any),
            "is_last_bar_of_day": is_last_bar_of_day,
        })

    return pd.DataFrame(records).set_index("timestamp")


def precompute_daily_leader_table(df_daily: pd.DataFrame) -> Dict[str, Dict[str, Any]]:
    """
    일자 D별로 'D-1 확정 종가 기준' 일봉 주도주 필터 & 당일 D 마감 기준 종가 이탈 판정용 데이터 사전 계산.
    - 일봉 정배열: SMA5 > SMA20 > SMA60 (완전 정배열)
    - 일봉 종가 > 일봉 기준선 (theme_gijun)
    - 최근 20거래일 내 일봉 급등관문선 돌파 이력 존재:
      (Close 상향 돌파 OR TEMA5-20 GC 관문선 갱신 시 종가 > 관문선)
    """
    df_d = df_daily.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    closes = pd.to_numeric(df_d["close"], errors="coerce").ffill()

    sma5 = calculate_sma(closes, 5)
    sma20 = calculate_sma(closes, 20)
    sma60 = calculate_sma(closes, 60)

    jeongbae = (sma5 > sma20) & (sma20 > sma60) & (sma5 > sma60)
    k_s = pd.Series(np.where(jeongbae, closes, np.nan), index=closes.index).ffill()
    k1 = k_s.shift(1)
    k2 = k_s.shift(2)
    is_peak = (k2 < k1) & (k1 > k_s)
    gijun_s = pd.Series(np.where(is_peak, k1, np.nan), index=closes.index).ffill()

    df_gate = calculate_theme_gate_line(df_d[["close"]].assign(close=closes), p1=5, p2=20)
    gate_s = pd.to_numeric(df_gate["theme_gate"], errors="coerce")
    gate_cu = df_gate["gate_cross_up"].fillna(False)

    # 최근 20거래일 내 일봉 급등관문선 상향 돌파 이력
    cross_above_gate = (closes.shift(1) <= gate_s.shift(1)) & (closes > gate_s)
    fresh_gate_break = gate_cu & (closes > gate_s)
    gate_break_any = (cross_above_gate | fresh_gate_break).fillna(False).astype(int)
    recent_20d_gate_break = gate_break_any.rolling(window=20, min_periods=1).max() > 0

    above_sma20 = (closes > sma20) & sma20.notna() & (sma20 > 0)
    leader_ok_series = (
        jeongbae.fillna(False)
        & gijun_s.notna()
        & (gijun_s > 0)
        & (closes > gijun_s)
        & recent_20d_gate_break.fillna(False)
    )

    dates = df_d["date"].astype(str).tolist()
    c_arr = closes.to_numpy(dtype=float)
    gijun_arr = gijun_s.to_numpy(dtype=float)
    sma20_arr = sma20.to_numpy(dtype=float)
    leader_arr = leader_ok_series.to_numpy(dtype=bool)
    above20_arr = above_sma20.to_numpy(dtype=bool)

    table: Dict[str, Dict[str, Any]] = {}
    for i in range(1, len(dates)):
        p = i - 1  # D-1 확정 종가 기준 (매수 판정용 - 미래 참조 차단)
        table[dates[i]] = {
            "d_minus_1_valid_sma20": bool(np.isfinite(sma20_arr[p]) and sma20_arr[p] > 0),
            "d_minus_1_above_sma20": bool(above20_arr[p]),
            "d_minus_1_leader_ok": bool(i >= 65 and leader_arr[p]),
            "d_minus_1_gijun": float(gijun_arr[p]) if np.isfinite(gijun_arr[p]) else 0.0,
            # 당일 D 마감 기준 일봉 기준선 (조합 C의 장마감 종가 이탈 판정용)
            "day_close_gijun": float(gijun_arr[i]) if np.isfinite(gijun_arr[i]) else 0.0,
            "day_close": float(c_arr[i]),
        }
    return table


def verify_pullback_parity(
    data_map: Dict[str, Dict[str, Any]],
    precomp_60m: Dict[str, pd.DataFrame],
    daily_leader: Dict[str, Dict[str, Dict[str, Any]]],
) -> None:
    """인과적 60분봉/일봉 지표가 슬라이스 재계산과 100% 일치하는지 검증."""
    checked = 0
    for code in list(data_map.keys())[:5]:
        df_60 = data_map[code]["df_60m"]
        df_d = data_map[code]["df_daily"].sort_values("date").drop_duplicates("date").reset_index(drop=True)
        pre_df = precomp_60m[code]
        dl = daily_leader[code]
        if len(df_60) < 250:
            continue
        for idx in (180, len(df_60) - 5, len(df_60) - 1):
            sub_60 = df_60.iloc[: idx + 1].copy()
            ind_slice = calculate_all_60m_indicators(sub_60, p1=5, p2=20, p_slow=60)
            rsi_slice = calculate_rsi(ind_slice["close"], period=14)
            row = pre_df.iloc[idx]
            assert abs(float(ind_slice["theme_gijun"].iloc[-1] or 0.0) - float(row["gijun_60m"])) < 1e-3
            assert abs(float(rsi_slice.iloc[-1]) - float(row["rsi14"])) < 1e-3

            d_str = df_60.index[idx].strftime("%Y%m%d")
            info = dl.get(d_str)
            if info:
                # D-1 슬라이스 직접 계산
                sub_d = df_d[df_d["date"].astype(str) < d_str].copy()
                if len(sub_d) >= 65:
                    sma20_s = calculate_sma(sub_d["close"], 20)
                    expected_ab20 = bool(float(sub_d["close"].iloc[-1]) > float(sma20_s.iloc[-1]))
                    assert expected_ab20 == info["d_minus_1_above_sma20"]
            checked += 1
    print(f"[눌림목 전략 인과성 정합성 검증 통과] {checked}건 100% 일치", flush=True)


def compute_daily_breadth_series(
    daily_leader: Dict[str, Dict[str, Dict[str, Any]]],
    all_dates: List[str],
) -> Dict[str, float]:
    """일자 D 기준 (D-1 확정 종가 > 20일 SMA) 시장 Breadth(%) 사전 계산."""
    out: Dict[str, float] = {}
    for d_str in all_dates:
        valid_cnt = 0
        above_cnt = 0
        for dl in daily_leader.values():
            rec = dl.get(d_str)
            if rec and rec["d_minus_1_valid_sma20"]:
                valid_cnt += 1
                if rec["d_minus_1_above_sma20"]:
                    above_cnt += 1
        out[d_str] = (above_cnt / valid_cnt * 100.0) if valid_cnt > 0 else 0.0
    return out


def simulate_pullback_portfolio(
    data_map: Dict[str, Dict[str, Any]],
    row_maps: Dict[str, Dict[Any, Dict[str, Any]]],
    cum_tv_by_code: Dict[str, Dict[Any, float]],
    sorted_timestamps: List[Any],
    daily_lookups: Dict[str, Dict[str, Dict[str, Any]]],
    daily_leader: Dict[str, Dict[str, Dict[str, Any]]],
    breadth_by_date: Dict[str, float],
    trading_day_idx: Dict[str, int],
    cfg: ExitComboConfig,
    start_date: Optional[str],
    end_date: Optional[str],
    max_slots: int = 2,
    slot_budget_pct: float = 49.0,
    one_way_cost_pct: float = 0.15,
    initial_capital: float = 10_000_000.0,
) -> Dict[str, Any]:
    """2슬롯(49%) 눌림목 스윙 전략 포트폴리오 시뮬레이터."""
    timeline = [
        ts for ts in sorted_timestamps
        if (not start_date or ts.strftime("%Y%m%d") >= start_date)
        and (not end_date or ts.strftime("%Y%m%d") <= end_date)
    ]
    if not timeline:
        return {
            "summary": _summarize_trades([], [initial_capital], initial_capital),
            "exit_reason_breakdown": {},
            "avg_hold_days": 0.0,
            "trades": [],
        }

    slip = one_way_cost_pct / 100.0
    cash = float(initial_capital)
    active_list: List[Dict[str, Any]] = []
    trades: List[TradeRecord] = []
    hold_days_list: List[int] = []
    equity_points: List[float] = [float(initial_capital)]
    sold_today_date: str = ""
    sold_today: set[str] = set()
    signal_hits = 0

    entry_key = "entry_pullback_all" if cfg.support_reclaim_mode == "all" else "entry_pullback_any"

    for ts in timeline:
        d_str = ts.strftime("%Y%m%d")
        if d_str != sold_today_date:
            sold_today_date = d_str
            sold_today.clear()

        d_idx = trading_day_idx.get(d_str, 0)

        # ── 1) 보유 슬롯 청산 점검 ───────────────────────────────────
        remaining_active: List[Dict[str, Any]] = []
        closed_count = 0

        for pos in active_list:
            ac = pos["code"]
            sig = row_maps[ac].get(ts)
            if not sig or not sig.get("valid"):
                remaining_active.append(pos)
                continue

            pos["bars_held"] += 1
            live_px = float(sig["price"])
            bar_open = float(sig["open"])
            bar_high = float(sig["high"])
            bar_low = float(sig["low"])
            pos["last_price"] = live_px

            entry_raw = pos["raw_entry_price"]
            held_days = max(0, d_idx - pos["entry_day_idx"])

            should_sell = False
            sell_raw_px = live_px
            reason = ""

            if cfg.partial_tp_pct is not None and not pos["half_sold"]:
                # D3 1차 분할 전: (1) -4.5% 하드 캡 우선 -> (2) +3.0% 도달 시 50% 분할 익절
                sl_px = entry_raw * (1.0 - cfg.sl_pct / 100.0)
                if bar_low <= sl_px:
                    should_sell = True
                    sell_raw_px = min(bar_open, sl_px)
                    reason = f"고정손절(-{cfg.sl_pct:.1f}%)"
                else:
                    ptp_px = entry_raw * (1.0 + cfg.partial_tp_pct / 100.0)
                    if bar_high >= ptp_px:
                        half_raw = max(bar_open, ptp_px)
                        half_qty = int(pos["qty"] * cfg.partial_ratio)
                        if half_qty >= 1 and (pos["qty"] - half_qty) >= 1:
                            half_exec = half_raw * (1.0 - slip)
                            half_proceeds = half_qty * half_exec
                            cash += half_proceeds
                            pos["qty"] -= half_qty
                            pos["half_sold"] = True
                            pos["partial_qty"] = half_qty
                            pos["partial_proceeds"] = half_proceeds
                            pos["partial_raw_px"] = half_raw
                        else:
                            should_sell = True
                            sell_raw_px = half_raw
                            reason = f"목표익절(+{cfg.partial_tp_pct:.1f}%)"

                # 분할 직후(잔여 50%) 동일 봉에서 +10% 갭/급등 여부 확인
                if (not should_sell) and pos["half_sold"] and (cfg.final_tp_pct is not None):
                    ftp_px = entry_raw * (1.0 + cfg.final_tp_pct / 100.0)
                    if bar_high >= ftp_px:
                        should_sell = True
                        sell_raw_px = max(bar_open, ftp_px)
                        reason = f"분할+{cfg.partial_tp_pct:.0f}%→잔여+{cfg.final_tp_pct:.0f}%"

                # 일봉 기준선 종가 이탈 (분할 전 1차 손절 및 분할 후 잔여 50% 청산 공통 적용)
                if (not should_sell) and cfg.use_daily_gijun_close_stop and sig.get("is_last_bar_of_day", False):
                    dl_rec = daily_leader[ac].get(d_str)
                    d_gijun = float(dl_rec.get("day_close_gijun", 0.0) or 0.0) if dl_rec else 0.0
                    if d_gijun > 0 and live_px < d_gijun:
                        should_sell = True
                        sell_raw_px = live_px
                        reason = (
                            f"분할+{cfg.partial_tp_pct:.0f}%→일봉기준선이탈"
                            if pos["half_sold"]
                            else "일봉 기준선 종가 이탈 손절"
                        )

            elif cfg.partial_tp_pct is not None and pos["half_sold"]:
                # D3 2차 잔여 50%: 본전보호(+0.5%) 우선 -> +10% 익절 -> 일봉 기준선 종가 이탈
                bep_px = entry_raw * (1.0 + cfg.partial_bep_floor_pct / 100.0)
                if bar_low <= bep_px:
                    should_sell = True
                    sell_raw_px = min(bar_open, bep_px)
                    reason = f"분할+{cfg.partial_tp_pct:.0f}%→본전보호(+{cfg.partial_bep_floor_pct:.1f}%)"
                elif cfg.final_tp_pct is not None:
                    ftp_px = entry_raw * (1.0 + cfg.final_tp_pct / 100.0)
                    if bar_high >= ftp_px:
                        should_sell = True
                        sell_raw_px = max(bar_open, ftp_px)
                        reason = f"분할+{cfg.partial_tp_pct:.0f}%→잔여+{cfg.final_tp_pct:.0f}%"

                if (not should_sell) and cfg.use_daily_gijun_close_stop and sig.get("is_last_bar_of_day", False):
                    dl_rec = daily_leader[ac].get(d_str)
                    d_gijun = float(dl_rec.get("day_close_gijun", 0.0) or 0.0) if dl_rec else 0.0
                    if d_gijun > 0 and live_px < d_gijun:
                        should_sell = True
                        sell_raw_px = live_px
                        reason = f"분할+{cfg.partial_tp_pct:.0f}%→일봉기준선이탈"

            else:
                # 일반(A/B/C/D1/D2/D4) 전량 청산 로직
                # (1) 고정 하드 손절 우선 점검 (동일 봉 내 손절·익절 동시 터치 시 보수적으로 손절 우선)
                sl_px = entry_raw * (1.0 - cfg.sl_pct / 100.0)
                if bar_low <= sl_px:
                    should_sell = True
                    sell_raw_px = min(bar_open, sl_px)
                    reason = f"고정손절(-{cfg.sl_pct:.1f}%)"

                # (2) D4 트레일링 스톱 점검 (직전 봉까지 +5% 도달로 이미 가동된 경우 장중 고점 -2.5% 터치)
                if (not should_sell) and (cfg.trail_trigger_pct is not None) and pos["trail_armed"]:
                    trail_px = pos["peak_price"] * (1.0 - cfg.trail_drop_pct / 100.0)
                    if bar_low <= trail_px:
                        should_sell = True
                        sell_raw_px = min(bar_open, trail_px)
                        reason = f"트레일링스톱(+{cfg.trail_trigger_pct:.0f}%/-{cfg.trail_drop_pct:.1f}%)"

                if not should_sell:
                    pos["peak_price"] = max(pos["peak_price"], bar_high)
                    if cfg.trail_trigger_pct is not None:
                        peak_ret_pct = (pos["peak_price"] / entry_raw - 1.0) * 100.0
                        if peak_ret_pct >= cfg.trail_trigger_pct:
                            pos["trail_armed"] = True

                # (3) 고정 익절 목표 도달 점검
                if (not should_sell) and (cfg.tp_pct is not None):
                    tp_px = entry_raw * (1.0 + cfg.tp_pct / 100.0)
                    if bar_high >= tp_px:
                        should_sell = True
                        sell_raw_px = max(bar_open, tp_px)
                        reason = f"목표익절(+{cfg.tp_pct:.1f}%)"

                # (4) 조합 C: 급등관문고가선 도달 익절 (진입 시점보다 +0.5% 이상 위 저항선일 때만 목표로 활용)
                if (not should_sell) and cfg.use_gate_high_tp:
                    gh_px = float(sig.get("gate_high_60m", 0.0) or 0.0)
                    if gh_px >= entry_raw * 1.005 and bar_high >= gh_px:
                        should_sell = True
                        sell_raw_px = max(bar_open, gh_px)
                        reason = "급등관문고가선 도달 익절"

                # (5) 조합 A/B: 수익중 60m 기준선 상향 변곡 익절
                cur_gijun_60m = float(sig.get("gijun_60m", 0.0) or 0.0)
                if pos["ref_gijun_60m"] is None and cur_gijun_60m > 0:
                    pos["ref_gijun_60m"] = cur_gijun_60m
                ref_g = float(pos["ref_gijun_60m"] or 0.0)

                if (not should_sell) and cfg.use_gijun_upward_tp:
                    net_if_close = (live_px * (1.0 - slip)) / pos["entry_exec_price"] - 1.0
                    if cur_gijun_60m > 0 and ref_g > 0 and cur_gijun_60m > ref_g and net_if_close > 0.0:
                        should_sell = True
                        sell_raw_px = live_px
                        reason = "60m 기준선 상향변곡 익절"

                if (not should_sell) and cur_gijun_60m > 0 and (ref_g <= 0 or cur_gijun_60m < ref_g):
                    pos["ref_gijun_60m"] = cur_gijun_60m

                # (6) 일봉 기준선 종가 이탈 시 즉시 손절 (당일 마지막 60m 봉에서 인과적 확정)
                if (not should_sell) and cfg.use_daily_gijun_close_stop and sig.get("is_last_bar_of_day", False):
                    dl_rec = daily_leader[ac].get(d_str)
                    d_gijun = float(dl_rec.get("day_close_gijun", 0.0) or 0.0) if dl_rec else 0.0
                    if d_gijun > 0 and live_px < d_gijun:
                        should_sell = True
                        sell_raw_px = live_px
                        reason = "일봉 기준선 종가 이탈 손절"

                # (7) 최대 보유 거래일 타임컷 (해당 거래일 마감 봉에서 청산)
                if (not should_sell) and (cfg.max_hold_days is not None) and sig.get("is_last_bar_of_day", False):
                    if held_days >= cfg.max_hold_days:
                        should_sell = True
                        sell_raw_px = live_px
                        reason = f"타임컷({cfg.max_hold_days}거래일)"

            if should_sell:
                exit_exec_px = sell_raw_px * (1.0 - slip)
                qty = pos["qty"]
                proceeds = qty * exit_exec_px
                cash += proceeds

                orig_qty = pos["orig_qty"]
                cost_basis = orig_qty * pos["entry_exec_price"]
                total_proceeds = pos["partial_proceeds"] + proceeds
                net_pnl = total_proceeds - cost_basis
                weighted_raw_exit = (
                    (pos["partial_qty"] * pos["partial_raw_px"] + qty * sell_raw_px) / orig_qty
                    if pos["partial_qty"] > 0
                    else sell_raw_px
                )
                gross_ret = (weighted_raw_exit / entry_raw - 1.0) * 100.0
                net_ret = (total_proceeds / cost_basis - 1.0) * 100.0
                hold_days_list.append(max(1, held_days))
                trades.append(
                    TradeRecord(
                        code=ac,
                        name=pos["name"],
                        entry_time=pos["entry_time"],
                        exit_time=sig["dt_str"],
                        entry_price=round(entry_raw, 2),
                        exit_price=round(weighted_raw_exit, 2),
                        qty=orig_qty,
                        gross_ret_pct=round(gross_ret, 3),
                        net_ret_pct=round(net_ret, 3),
                        net_pnl_krw=round(net_pnl, 0),
                        score=pos["score"],
                        reason=reason,
                        bars_held=pos["bars_held"],
                    )
                )
                sold_today.add(ac)
                closed_count += 1
            else:
                remaining_active.append(pos)

        active_list = remaining_active

        # ── 2) 여유 슬롯 + 시장 국면 필터 통과 시 눌림목 후보 스캔 ────────
        open_slots = max(0, max_slots - len(active_list) - closed_count)
        breadth_today = float(breadth_by_date.get(d_str, 0.0) or 0.0)
        if open_slots > 0 and breadth_today >= cfg.breadth_min_pct:
            active_codes = {p["code"] for p in active_list}
            candidates: List[Dict[str, Any]] = []

            for code, bundle in data_map.items():
                if code in sold_today or code in active_codes:
                    continue
                dl_rec = daily_leader[code].get(d_str)
                if not dl_rec or not dl_rec["d_minus_1_leader_ok"]:
                    continue

                sig = row_maps[code].get(ts)
                if not sig or not sig.get("valid"):
                    continue
                if not sig.get(entry_key, False):
                    continue

                day_info = daily_lookups[code].get(d_str)
                if not day_info:
                    continue

                live_px = float(sig["price"])
                cum_eok = float(cum_tv_by_code[code].get(ts, 0.0) or 0.0)
                d_metrics, day_ret_pct = build_point_in_time_daily_metrics(day_info, live_px, cum_eok, ts)

                tot_score = float(score_60m_entry_candidate(day_ret_pct, d_metrics, sig, rvp_info=None, now_dt=ts)["total"])
                # 눌림목 지지선 근접·RSI 과매도 품질 보너스(정렬 전용)
                pullback_bonus = (2.0 if sig.get("touch_seryek") else 0.0) + (1.0 if sig.get("touch_gijun") else 0.0)
                candidates.append({
                    "code": code,
                    "name": bundle["meta"]["name"],
                    "price": live_px,
                    "sig": sig,
                    "score": round(tot_score + pullback_bonus, 2),
                })

            if candidates:
                signal_hits += len(candidates)
                candidates.sort(key=lambda x: x["score"], reverse=True)
                total_eq_now = cash + sum(p["qty"] * p["last_price"] for p in active_list)
                for w in candidates[:open_slots]:
                    raw_px = w["price"]
                    exec_px = raw_px * (1.0 + slip)
                    budget = min(cash * 0.992, total_eq_now * (slot_budget_pct / 100.0))
                    qty = int(budget // exec_px)
                    if qty <= 0:
                        continue
                    cash -= qty * exec_px
                    g0 = float(w["sig"].get("gijun_60m", 0.0) or 0.0)
                    active_list.append({
                        "code": w["code"],
                        "name": w["name"],
                        "qty": qty,
                        "orig_qty": qty,
                        "half_sold": False,
                        "partial_qty": 0,
                        "partial_proceeds": 0.0,
                        "partial_raw_px": 0.0,
                        "peak_price": raw_px,
                        "trail_armed": False,
                        "raw_entry_price": raw_px,
                        "entry_exec_price": exec_px,
                        "entry_time": w["sig"]["dt_str"],
                        "entry_day_idx": d_idx,
                        "last_price": raw_px,
                        "score": w["score"],
                        "bars_held": 0,
                        "ref_gijun_60m": g0 if g0 > 0 else None,
                    })

        mtm = cash + sum(p["qty"] * p["last_price"] for p in active_list)
        equity_points.append(mtm)

    # 기간 종료 시 잔여 포지션 시가평가 청산 (통계 포함)
    if active_list and timeline:
        last_ts = timeline[-1]
        last_d_idx = trading_day_idx.get(last_ts.strftime("%Y%m%d"), 0)
        for pos in active_list:
            exit_exec_px = pos["last_price"] * (1.0 - slip)
            qty = pos["qty"]
            orig_qty = pos["orig_qty"]
            proceeds = qty * exit_exec_px
            cost_basis = orig_qty * pos["entry_exec_price"]
            total_proceeds = pos["partial_proceeds"] + proceeds
            net_pnl = total_proceeds - cost_basis
            weighted_raw_exit = (
                (pos["partial_qty"] * pos["partial_raw_px"] + qty * pos["last_price"]) / orig_qty
                if pos["partial_qty"] > 0
                else pos["last_price"]
            )
            gross_ret = (weighted_raw_exit / pos["raw_entry_price"] - 1.0) * 100.0
            net_ret = (total_proceeds / cost_basis - 1.0) * 100.0
            cash += proceeds
            hold_days_list.append(max(1, last_d_idx - pos["entry_day_idx"]))
            end_reason = (
                f"분할+{cfg.partial_tp_pct:.0f}%→기간종료정산"
                if pos["half_sold"] and cfg.partial_tp_pct is not None
                else "기간종료 강제정산"
            )
            trades.append(
                TradeRecord(
                    code=pos["code"],
                    name=pos["name"],
                    entry_time=pos["entry_time"],
                    exit_time=last_ts.strftime("%Y-%m-%d %H:%M"),
                    entry_price=round(pos["raw_entry_price"], 2),
                    exit_price=round(weighted_raw_exit, 2),
                    qty=orig_qty,
                    gross_ret_pct=round(gross_ret, 3),
                    net_ret_pct=round(net_ret, 3),
                    net_pnl_krw=round(net_pnl, 0),
                    score=pos["score"],
                    reason=end_reason,
                    bars_held=pos["bars_held"],
                )
            )
        equity_points.append(cash)

    reason_stats: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        b = reason_stats.setdefault(t.reason, {"count": 0, "wins": 0, "rets": []})
        b["count"] += 1
        if t.net_ret_pct > 0:
            b["wins"] += 1
        b["rets"].append(t.net_ret_pct)

    reason_summary = {
        k: {
            "count": v["count"],
            "win_rate_pct": round(v["wins"] / v["count"] * 100.0, 1),
            "avg_ret_pct": round(float(np.mean(v["rets"])), 3),
        }
        for k, v in reason_stats.items()
    }

    summary = _summarize_trades(trades, equity_points, initial_capital)
    avg_win = float(summary.get("avg_win_pct", 0.0) or 0.0)
    avg_loss_abs = abs(float(summary.get("avg_loss_pct", 0.0) or 0.0))
    summary["payoff_ratio"] = round(avg_win / avg_loss_abs, 3) if avg_loss_abs > 1e-9 else (99.99 if avg_win > 0 else 0.0)
    summary["avg_hold_days"] = round(float(np.mean(hold_days_list)), 2) if hold_days_list else 0.0
    summary["signal_hits"] = signal_hits
    if trades:
        summary["start_time"] = trades[0].entry_time
        summary["end_time"] = trades[-1].exit_time

    return {
        "summary": summary,
        "exit_reason_breakdown": reason_summary,
        "trades": [asdict(t) for t in trades],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="고승률(70%+) 저빈도 눌림목 스윙 전략 100종목 백테스트")
    parser.add_argument("--refresh", action="store_true", help="Yahoo Finance 데이터 강제 재다운로드")
    parser.add_argument("--cost-pct", type=float, default=0.15, help="편도 거래비용(%%, 기본 0.15 -> 왕복 0.30%%)")
    args = parser.parse_args()

    universe = load_selected_100_universe()
    print(f"[유니버스 로드] {len(universe)}종목 ({universe[0]['code']} {universe[0]['name']} 외)")

    data_map, _ = fetch_and_cache_universe(universe, refresh=args.refresh)
    if not data_map:
        raise RuntimeError("유효한 캐시 데이터가 없습니다.")

    t0 = time.time()
    precomp_60m = {c: precompute_pullback_60m_table(b["df_60m"]) for c, b in data_map.items()}
    daily_lookups = {c: precompute_daily_lookup(b["df_daily"]) for c, b in data_map.items()}
    daily_leader = {c: precompute_daily_leader_table(b["df_daily"]) for c, b in data_map.items()}
    print(f"[지표 사전계산 완료] {len(data_map)}종목 ({time.time() - t0:.1f}s)")

    verify_pullback_parity(data_map, precomp_60m, daily_leader)

    row_maps: Dict[str, Dict[Any, Dict[str, Any]]] = {}
    cum_tv_by_code: Dict[str, Dict[Any, float]] = {}
    all_ts_set = set()
    all_dates_set = set()

    for code, bundle in data_map.items():
        df60 = bundle["df_60m"]
        sig_df = precomp_60m[code]
        ts_list = list(sig_df.index)
        recs = sig_df.to_dict("records")
        rmap: Dict[Any, Dict[str, Any]] = {}
        for ts, rec in zip(ts_list, recs):
            rmap[ts] = rec
            if rec.get("valid"):
                all_ts_set.add(ts)
                all_dates_set.add(rec["date_str"])
        row_maps[code] = rmap

        bar_tv_eok = (df60["close"] * df60["volume"]) / 1e8
        day_keys = df60.index.strftime("%Y%m%d")
        cum_tv_by_code[code] = dict(zip(df60.index, bar_tv_eok.groupby(day_keys).cumsum()))

    sorted_timestamps = sorted(all_ts_set)
    sorted_dates = sorted(all_dates_set)
    trading_day_idx = {d: i for i, d in enumerate(sorted_dates)}
    breadth_by_date = compute_daily_breadth_series(daily_leader, sorted_dates)

    periods = [
        ("2Y", "20240101", None),
        ("6M", "20260605", None),
        ("1M", "20261102", None),
    ]

    b50_vals = [v for d, v in breadth_by_date.items() if d >= "20240101"]
    pass50_days = sum(1 for v in b50_vals if v >= 50.0)
    pass55_days = sum(1 for v in b50_vals if v >= 55.0)
    print(
        f"[시장 국면(Market Breadth) 분포(2Y 총 {len(b50_vals)}거래일)] "
        f">=50%: {pass50_days}일({pass50_days/max(1,len(b50_vals))*100:.1f}%) | "
        f">=55%: {pass55_days}일({pass55_days/max(1,len(b50_vals))*100:.1f}%)",
        flush=True,
    )

    configs: List[ExitComboConfig] = [
        # 기존 A/B/C 비교 기준선 (Breadth >= 50%)
        ExitComboConfig("A_50%_TP3.0_SL5.0_10D", 50.0, 3.0, 5.0, use_gijun_upward_tp=True, max_hold_days=10),
        ExitComboConfig("C_50%_TP4.0_SL6.0_D선", 50.0, 4.0, 6.0, use_gate_high_tp=True, use_daily_gijun_close_stop=True),
        # 손익비 복원 조합 D1~D4 (Breadth >= 50%)
        ExitComboConfig("D1_50%_TP3.0_SL4.5_10D", 50.0, 3.0, 4.5, max_hold_days=10, use_daily_gijun_close_stop=True),
        ExitComboConfig("D2_50%_TP4.0_SL4.5_15D", 50.0, 4.0, 4.5, max_hold_days=15, use_daily_gijun_close_stop=True),
        ExitComboConfig(
            "D3_50%_분할3+본전0.5_D선",
            50.0,
            tp_pct=None,
            sl_pct=4.5,
            use_daily_gijun_close_stop=True,
            partial_tp_pct=3.0,
            partial_ratio=0.5,
            partial_bep_floor_pct=0.5,
            final_tp_pct=10.0,
        ),
        ExitComboConfig(
            "D4_50%_트레일5/-2.5_D선",
            50.0,
            tp_pct=None,
            sl_pct=5.0,
            use_daily_gijun_close_stop=True,
            trail_trigger_pct=5.0,
            trail_drop_pct=2.5,
        ),
        # 손익비 복원 조합 D1~D4 (Breadth >= 55%)
        ExitComboConfig("D1_55%_TP3.0_SL4.5_10D", 55.0, 3.0, 4.5, max_hold_days=10, use_daily_gijun_close_stop=True),
        ExitComboConfig("D2_55%_TP4.0_SL4.5_15D", 55.0, 4.0, 4.5, max_hold_days=15, use_daily_gijun_close_stop=True),
        ExitComboConfig(
            "D3_55%_분할3+본전0.5_D선",
            55.0,
            tp_pct=None,
            sl_pct=4.5,
            use_daily_gijun_close_stop=True,
            partial_tp_pct=3.0,
            partial_ratio=0.5,
            partial_bep_floor_pct=0.5,
            final_tp_pct=10.0,
        ),
        ExitComboConfig(
            "D4_55%_트레일5/-2.5_D선",
            55.0,
            tp_pct=None,
            sl_pct=5.0,
            use_daily_gijun_close_stop=True,
            trail_trigger_pct=5.0,
            trail_drop_pct=2.5,
        ),
    ]

    report: Dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "valid_stocks": len(data_map),
        "one_way_cost_pct": args.cost_pct,
        "round_trip_cost_pct": round(args.cost_pct * 2.0, 3),
        "max_slots": 2,
        "slot_budget_pct": 49.0,
        "breadth_stats": {
            "total_days_2y": len(b50_vals),
            "days_ge_50pct": pass50_days,
            "days_ge_55pct": pass55_days,
        },
        "configs": {},
    }

    print("\n" + "=" * 124, flush=True)
    print(
        f" 고승률(70%+) 저빈도 눌림목 스윙 백테스트 ({len(data_map)}종목 | 2슬롯 49% | 왕복비용 {args.cost_pct*2:.2f}%)",
        flush=True,
    )
    print("=" * 124, flush=True)

    for cfg in configs:
        row_out: Dict[str, Any] = {}
        parts = []
        for p_label, s_dt, e_dt in periods:
            res = simulate_pullback_portfolio(
                data_map=data_map,
                row_maps=row_maps,
                cum_tv_by_code=cum_tv_by_code,
                sorted_timestamps=sorted_timestamps,
                daily_lookups=daily_lookups,
                daily_leader=daily_leader,
                breadth_by_date=breadth_by_date,
                trading_day_idx=trading_day_idx,
                cfg=cfg,
                start_date=s_dt,
                end_date=e_dt,
                max_slots=2,
                slot_budget_pct=49.0,
                one_way_cost_pct=args.cost_pct,
            )
            s = res["summary"]
            row_out[p_label] = {
                "summary": s,
                "exit_reason_breakdown": res["exit_reason_breakdown"],
                "recent_trades": res["trades"][-10:],
            }
            parts.append(
                f"{p_label}:{s['total_return_pct']:+6.1f}%({s['trade_count']:3d}회/승{s['win_rate_pct']:4.1f}%/"
                f"익{s['avg_win_pct']:+4.2f}%·손{s['avg_loss_pct']:+5.2f}%·손익비{s['payoff_ratio']:4.2f}/"
                f"PF{s['profit_factor']:4.2f}/MDD{s['mdd_pct']:5.1f}%/{s['avg_hold_days']:4.1f}일)"
            )
        report["configs"][cfg.name] = row_out
        print(f"[{cfg.name:24s}] " + " | ".join(parts), flush=True)

    os.makedirs(os.path.dirname(REPORT_JSON_PATH), exist_ok=True)
    with open(REPORT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n[리포트 저장 완료] {REPORT_JSON_PATH}", flush=True)


if __name__ == "__main__":
    main()
