"""
backtest_daily_5lines.py - 일봉 5대 변곡선 스윙 & 모멘텀 로테이션 백테스트 (100종목 3년 캐시)
================================================================================
- 데이터: .tmp/backtest_100_cache/ 100종목 3년 일봉 (2023-12 ~ 2026-12)
- 비용·비중: 왕복 거래비용 0.30%(편도 0.15%), 최대 3슬롯(종목당 33.0%)
- 체결 원칙: 미래 참조 없는 100% 인과적 D일 종가 신호 → D+1일 시가(Open) 체결
  (단, 보유 중 장중 목표익절/고정손절은 D일 고가·저가 기준 보수적 손절 우선 판정)
- 공통 시장 필터: 당일 D 종가 기준 100종목 중 종가 > 20일 SMA 비율(Breadth) >= 50%

[비교 전략]
1. 전략 1 (일봉 고승률 눌림목):
   - SMA20 > SMA60 & 최근 20거래일 내 일봉 급등관문선 돌파 이력
     & 당일 저가가 일봉 기준선 또는 세력선 대비 ±2% 터치 후 양봉 마감
   - 익절 +8.0% / 손절 -7.0% / 최대 20거래일 타임컷
2. 전략 2 (일봉 5대선 돌파 추세추종):
   - 일봉 종가 기준 급등관문선 & 세력선 상향 돌파 + 거래량 20일 평균 >= 1.5배 + 등락률 +2%~+12%
   - 고정 익절 없음, 종가 20일 SMA 이탈(D+1 시가) 또는 장중 -8.0% 하드손절
3. 전략 3 (일봉 분할 하이브리드 - 3A 돌파진입 / 3B 눌림진입 / 3A_세력선이탈 변형):
   - +8.0% 도달 시 50% 분할 익절 + 잔여 50% 본전보호(+1.0%) & 20일 SMA(또는 세력선) 이탈 시 청산 / 손절 -7.0%
4. 전략 4 (일봉 모멘텀 로테이션 - 주간 금요일 리밸런싱):
   - 매주 마지막 거래일(금요일) 종가 기준 일봉 기준선·세력선 상회 종목 중 20일 수익률 상위 3종목 보유
   - 보유 중 일봉 종가가 기준선 이탈 시 D+1 시가 현금화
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
from typing import Any, Dict, List, Optional, Set, Tuple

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
    fetch_and_cache_universe,
    load_selected_100_universe,
)
from execution.indicators import (  # noqa: E402
    calculate_sma,
    calculate_theme_gate_line,
    calculate_theme_gijun_line,
    calculate_theme_seryek_line,
)

REPORT_JSON_PATH = os.path.join(PROJECT_ROOT, ".tmp", "daily_5lines_report.json")


@dataclass(frozen=True)
class DailyStrategyConfig:
    """일봉 5대 변곡선 전략 설정."""

    name: str
    kind: str  # "pullback", "breakout", "hybrid", "rotation"
    entry_mode: str = "breakout"  # "pullback" or "breakout"
    tp_pct: Optional[float] = None
    sl_pct: Optional[float] = 7.0
    max_hold_days: Optional[int] = None
    exit_below_sma20: bool = False
    exit_below_seryek: bool = False
    exit_below_gijun: bool = False
    partial_tp_pct: Optional[float] = None
    partial_ratio: float = 0.5
    partial_bep_floor_pct: float = 1.0
    breadth_min_pct: float = 50.0
    max_slots: int = 3
    slot_budget_pct: float = 33.0


def precompute_daily_strategy_table(df_daily: pd.DataFrame) -> pd.DataFrame:
    """
    종목별 3년 일봉 DataFrame에서 전략 1~4 판정에 필요한 모든 인과적 지표 사전 계산.
    """
    df_d = df_daily.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    df_d["date"] = df_d["date"].astype(str)

    close = pd.to_numeric(df_d["close"], errors="coerce").ffill()
    open_ = pd.to_numeric(df_d["open"], errors="coerce").fillna(close)
    high = pd.to_numeric(df_d["high"], errors="coerce").fillna(close)
    low = pd.to_numeric(df_d["low"], errors="coerce").fillna(close)
    vol = pd.to_numeric(df_d["volume"], errors="coerce").fillna(0.0)
    tv_m = pd.to_numeric(df_d.get("trde_prica", pd.Series(0.0, index=df_d.index)), errors="coerce").fillna(0.0)

    work = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": vol})
    work = calculate_theme_gate_line(work, p1=5, p2=20)
    work = calculate_theme_gijun_line(work, p_fast=5, p_mid=20, p_slow=60)
    work = calculate_theme_seryek_line(work, p_fast=5, p_mid=20, p_slow=60, gate_p1=5, gate_p2=20)

    sma20 = work["sma20"]
    sma60 = work["sma60"]
    gate = work["theme_gate"].fillna(0.0)
    gate_cu = work["gate_cross_up"].fillna(False)
    gijun = work["theme_gijun"].fillna(0.0)
    seryek = work["theme_seryek"].fillna(0.0)

    vol_ma20 = vol.rolling(20).mean()
    prev5_tv_m = tv_m.rolling(5).mean().shift(1)
    tv_ratio = np.where((prev5_tv_m > 0) & (tv_m > 0), tv_m / prev5_tv_m * 100.0, 100.0)

    prev_close = close.shift(1)
    day_ret_pct = np.where(prev_close > 0, (close / prev_close - 1.0) * 100.0, 0.0)
    mom20_pct = np.where(close.shift(20) > 0, (close / close.shift(20) - 1.0) * 100.0, np.nan)

    # 최근 20거래일 일봉 급등관문선 돌파 이력
    cross_above_gate = (close.shift(1) <= gate.shift(1)) & (close > gate) & (gate > 0) & (gate.shift(1) > 0)
    fresh_gate_break = gate_cu & (close > gate) & (gate > 0)
    recent_20d_gate_break = (cross_above_gate | fresh_gate_break).fillna(False).astype(int).rolling(20, min_periods=1).max() > 0

    # 전략 1 눌림목 진입: SMA20 > SMA60 & 최근 20일 관문 돌파 & 저가가 기준선/세력선 ±2% 터치 & 양봉 마감
    touch_gijun = (gijun > 0) & (low >= gijun * 0.98) & (low <= gijun * 1.02)
    touch_seryek = (seryek > 0) & (low >= seryek * 0.98) & (low <= seryek * 1.02)
    is_bull_candle = close > open_
    sig_pullback = (
        (sma20 > sma60)
        & recent_20d_gate_break
        & (touch_gijun | touch_seryek)
        & is_bull_candle
    ).fillna(False)

    # 전략 2/3A 돌파 진입: 급등관문선 AND 세력선 상향 돌파 + 거래량 20일평균 >= 1.5x + 등락률 2%~12%
    both_above_now = (gate > 0) & (seryek > 0) & (close > gate) & (close > seryek)
    crossed_today = ((close.shift(1) <= gate.shift(1)) | (close.shift(1) <= seryek.shift(1)) | (gate.shift(1) <= 0) | (seryek.shift(1) <= 0))
    vol_surge = (vol_ma20 > 0) & (vol >= vol_ma20 * 1.5)
    ret_range = (day_ret_pct >= 2.0) & (day_ret_pct <= 12.0)
    sig_breakout = (both_above_now & crossed_today & vol_surge & ret_range).fillna(False)

    # 전략 4 로테이션 대상: 일봉 기준선·세력선 모두 위 + 20일 모멘텀 유효
    rot_eligible = ((gijun > 0) & (seryek > 0) & (close > gijun) & (close > seryek) & pd.notna(mom20_pct)).fillna(False)

    valid_idx = np.arange(len(df_d)) >= 65
    valid_series = pd.Series(valid_idx, index=df_d.index) & sma60.notna() & sma20.notna() & (close > 0) & (open_ > 0)

    out = pd.DataFrame({
        "date": df_d["date"],
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "sma20": sma20.fillna(0.0),
        "sma60": sma60.fillna(0.0),
        "gate": gate,
        "gijun": gijun,
        "seryek": seryek,
        "day_ret_pct": day_ret_pct,
        "mom20_pct": pd.Series(mom20_pct).fillna(-999.0),
        "tv_ratio": tv_ratio,
        "above_sma20": ((close > sma20) & sma20.notna() & (sma20 > 0)).fillna(False),
        "valid_sma20": (sma20.notna() & (sma20 > 0)).fillna(False),
        "sig_pullback": sig_pullback,
        "sig_breakout": sig_breakout,
        "rot_eligible": rot_eligible,
        "valid": valid_series.fillna(False),
    })
    return out.set_index("date")


def verify_daily_indicators_parity(
    data_map: Dict[str, Dict[str, Any]],
    tables: Dict[str, pd.DataFrame],
) -> None:
    """사전 계산 일봉 테이블과 슬라이스 재계산 간 100% 인과 일치 검증."""
    checked = 0
    for code in list(data_map.keys())[:5]:
        df_d = data_map[code]["df_daily"].sort_values("date").drop_duplicates("date").reset_index(drop=True)
        df_d["date"] = df_d["date"].astype(str)
        tbl = tables[code]
        if len(df_d) < 120:
            continue
        for idx in (90, len(df_d) - 10, len(df_d) - 1):
            sub = df_d.iloc[: idx + 1].copy()
            d_str = str(sub["date"].iloc[-1])
            w = calculate_theme_seryek_line(sub.copy(), p_fast=5, p_mid=20, p_slow=60, gate_p1=5, gate_p2=20)
            sma20_s = calculate_sma(sub["close"], 20)
            row = tbl.loc[d_str]
            gt_v = float(w["theme_gate"].iloc[-1]) if pd.notna(w["theme_gate"].iloc[-1]) else 0.0
            gj_v = float(w["theme_gijun"].iloc[-1]) if pd.notna(w["theme_gijun"].iloc[-1]) else 0.0
            sr_v = float(w["theme_seryek"].iloc[-1]) if pd.notna(w["theme_seryek"].iloc[-1]) else 0.0
            assert abs(gt_v - float(row["gate"])) < 1e-3
            assert abs(gj_v - float(row["gijun"])) < 1e-3
            assert abs(sr_v - float(row["seryek"])) < 1e-3
            assert abs(float(sma20_s.iloc[-1]) - float(row["sma20"])) < 1e-3
            checked += 1
    print(f"[일봉 5대선 인과성 정합성 검증 통과] {checked}건 100% 일치", flush=True)


def _compute_daily_breadth(tables: Dict[str, pd.DataFrame], all_dates: List[str]) -> Dict[str, float]:
    """각 거래일 D 종가 기준 100종목 중 종가 > 20일 SMA 비율(%)."""
    out: Dict[str, float] = {}
    for d_str in all_dates:
        v_cnt = 0
        ab_cnt = 0
        for tbl in tables.values():
            if d_str in tbl.index:
                r = tbl.loc[d_str]
                if bool(r["valid_sma20"]):
                    v_cnt += 1
                    if bool(r["above_sma20"]):
                        ab_cnt += 1
        out[d_str] = (ab_cnt / v_cnt * 100.0) if v_cnt > 0 else 0.0
    return out


def _close_position(
    pos: Dict[str, Any],
    exit_raw_px: float,
    exit_date: str,
    reason: str,
    slip: float,
    cash: float,
    trades: List[TradeRecord],
    hold_days_list: List[int],
    d_idx: int,
) -> float:
    """보유 포지션 잔량 청산 및 분할 거래 통합 손익 집계."""
    exit_exec_px = exit_raw_px * (1.0 - slip)
    rem_qty = pos["qty"]
    proceeds = rem_qty * exit_exec_px
    cash += proceeds

    orig_qty = pos["orig_qty"]
    cost_basis = orig_qty * pos["entry_exec_price"]
    total_proceeds = pos["partial_proceeds"] + proceeds
    net_pnl = total_proceeds - cost_basis
    weighted_raw_exit = (
        (pos["partial_qty"] * pos["partial_raw_px"] + rem_qty * exit_raw_px) / orig_qty
        if pos["partial_qty"] > 0
        else exit_raw_px
    )
    gross_ret = (weighted_raw_exit / pos["raw_entry_price"] - 1.0) * 100.0
    net_ret = (total_proceeds / cost_basis - 1.0) * 100.0
    hold_days_list.append(max(1, d_idx - pos["entry_day_idx"]))

    trades.append(
        TradeRecord(
            code=pos["code"],
            name=pos["name"],
            entry_time=pos["entry_date"],
            exit_time=exit_date,
            entry_price=round(pos["raw_entry_price"], 2),
            exit_price=round(weighted_raw_exit, 2),
            qty=orig_qty,
            gross_ret_pct=round(gross_ret, 3),
            net_ret_pct=round(net_ret, 3),
            net_pnl_krw=round(net_pnl, 0),
            score=pos["score"],
            reason=reason,
            bars_held=max(1, d_idx - pos["entry_day_idx"]),
        )
    )
    return cash


def simulate_daily_strategy(
    data_map: Dict[str, Dict[str, Any]],
    row_maps: Dict[str, Dict[str, Dict[str, Any]]],
    breadth_by_date: Dict[str, float],
    all_dates: List[str],
    date_to_idx: Dict[str, int],
    week_close_dates: Set[str],
    cfg: DailyStrategyConfig,
    start_date: Optional[str],
    end_date: Optional[str],
    max_slots: Optional[int] = None,
    slot_budget_pct: Optional[float] = None,
    one_way_cost_pct: float = 0.15,
    initial_capital: float = 10_000_000.0,
) -> Dict[str, Any]:
    """
    D일 종가 신호 → D+1일 시가(Open) 체결 일봉 스윙/로테이션 포트폴리오 시뮬레이터.
    """
    eff_slots = int(cfg.max_slots if max_slots is None else max_slots)
    eff_budget_pct = float(cfg.slot_budget_pct if slot_budget_pct is None else slot_budget_pct)
    timeline = [
        d for d in all_dates
        if (not start_date or d >= start_date) and (not end_date or d <= end_date)
    ]
    if not timeline:
        return {
            "summary": _summarize_trades([], [initial_capital], initial_capital),
            "exit_reason_breakdown": {},
            "equity_curve": [float(initial_capital)],
            "trades_raw": [],
            "trades": [],
        }

    slip = one_way_cost_pct / 100.0
    cash = float(initial_capital)
    active_list: List[Dict[str, Any]] = []
    pending_sells: Dict[str, str] = {}   # code -> reason (D-1 종가 신호 → D 시가 매도)
    pending_buys: List[Dict[str, Any]] = []  # D-1 종가 신호 → D 시가 매수
    trades: List[TradeRecord] = []
    hold_days_list: List[int] = []
    equity_points: List[float] = [float(initial_capital)]

    for d_str in timeline:
        d_idx = date_to_idx[d_str]

        # ── [Phase A] D일 장 시작 시가(Open): D-1 종가 예약 주문 체결 ──────────
        # 1) D-1 예약 매도 체결 (현금 및 슬롯 즉시 확보)
        if pending_sells and active_list:
            new_active: List[Dict[str, Any]] = []
            for pos in active_list:
                ac = pos["code"]
                if ac in pending_sells:
                    bar = row_maps[ac].get(d_str)
                    sell_open = float(bar["open"]) if bar and bar["open"] > 0 else pos["last_price"]
                    cash = _close_position(
                        pos, sell_open, d_str, pending_sells[ac], slip, cash, trades, hold_days_list, d_idx
                    )
                else:
                    new_active.append(pos)
            active_list = new_active
        pending_sells.clear()

        # 2) D-1 예약 매수 체결 (당일 시가 Open + 편도 0.15% 슬리피지)
        if pending_buys:
            active_codes_now = {p["code"] for p in active_list}
            total_eq_open = cash + sum(
                p["qty"] * (float(row_maps[p["code"]][d_str]["open"]) if d_str in row_maps[p["code"]] else p["last_price"])
                for p in active_list
            )
            for req in pending_buys:
                if len(active_list) >= eff_slots:
                    break
                bc = req["code"]
                if bc in active_codes_now:
                    continue
                bar = row_maps[bc].get(d_str)
                if not bar or not bar.get("valid") or bar["open"] <= 0:
                    continue
                raw_open = float(bar["open"])
                exec_px = raw_open * (1.0 + slip)
                budget = min(cash * 0.992, total_eq_open * (eff_budget_pct / 100.0))
                qty = int(budget // exec_px)
                if qty <= 0:
                    continue
                cash -= qty * exec_px
                active_list.append({
                    "code": bc,
                    "name": req["name"],
                    "qty": qty,
                    "orig_qty": qty,
                    "half_sold": False,
                    "partial_qty": 0,
                    "partial_proceeds": 0.0,
                    "partial_raw_px": 0.0,
                    "raw_entry_price": raw_open,
                    "entry_exec_price": exec_px,
                    "entry_date": d_str,
                    "entry_day_idx": d_idx,
                    "last_price": raw_open,
                    "score": req["score"],
                })
                active_codes_now.add(bc)
        pending_buys.clear()

        # ── [Phase B] D일 장중(Low/High) 익절·손절 + D일 종가 청산 신호 산출 ──────
        remaining_active: List[Dict[str, Any]] = []
        for pos in active_list:
            ac = pos["code"]
            bar = row_maps[ac].get(d_str)
            if not bar or not bar.get("valid"):
                remaining_active.append(pos)
                continue

            b_open = float(bar["open"])
            b_high = float(bar["high"])
            b_low = float(bar["low"])
            b_close = float(bar["close"])
            pos["last_price"] = b_close
            entry_raw = pos["raw_entry_price"]
            held_days = max(1, d_idx - pos["entry_day_idx"] + 1)

            closed_intraday = False
            sell_raw_px = b_close
            reason = ""

            if cfg.kind == "hybrid" and cfg.partial_tp_pct is not None:
                if not pos["half_sold"]:
                    sl_px = entry_raw * (1.0 - float(cfg.sl_pct or 7.0) / 100.0)
                    if b_low <= sl_px:
                        closed_intraday = True
                        sell_raw_px = min(b_open, sl_px)
                        reason = f"고정손절(-{cfg.sl_pct:.1f}%)"
                    else:
                        ptp_px = entry_raw * (1.0 + cfg.partial_tp_pct / 100.0)
                        if b_high >= ptp_px:
                            half_raw = max(b_open, ptp_px)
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
                                closed_intraday = True
                                sell_raw_px = half_raw
                                reason = f"목표익절(+{cfg.partial_tp_pct:.1f}%)"
                else:
                    # 잔여 50%: +1.0% 본전 보호선 우선 점검
                    bep_px = entry_raw * (1.0 + cfg.partial_bep_floor_pct / 100.0)
                    if b_low <= bep_px:
                        closed_intraday = True
                        sell_raw_px = min(b_open, bep_px)
                        reason = f"분할+{cfg.partial_tp_pct:.0f}%→본전보호(+{cfg.partial_bep_floor_pct:.1f}%)"
            else:
                # 일반 장중 고정손절 / 목표익절 점검 (손절 우선)
                if cfg.sl_pct is not None:
                    sl_px = entry_raw * (1.0 - cfg.sl_pct / 100.0)
                    if b_low <= sl_px:
                        closed_intraday = True
                        sell_raw_px = min(b_open, sl_px)
                        reason = f"고정손절(-{cfg.sl_pct:.1f}%)"
                if (not closed_intraday) and (cfg.tp_pct is not None):
                    tp_px = entry_raw * (1.0 + cfg.tp_pct / 100.0)
                    if b_high >= tp_px:
                        closed_intraday = True
                        sell_raw_px = max(b_open, tp_px)
                        reason = f"목표익절(+{cfg.tp_pct:.1f}%)"

            if closed_intraday:
                cash = _close_position(pos, sell_raw_px, d_str, reason, slip, cash, trades, hold_days_list, d_idx)
                continue

            # D일 종가 청산 조건 점검 → 해당 시 D+1 시가 매도 예약
            close_exit_reason = ""
            if cfg.exit_below_sma20 and bar["sma20"] > 0 and b_close < float(bar["sma20"]):
                close_exit_reason = (
                    f"분할+{cfg.partial_tp_pct:.0f}%→20SMA이탈"
                    if pos["half_sold"] and cfg.partial_tp_pct is not None
                    else "20일 SMA 종가 이탈"
                )
            if (not close_exit_reason) and cfg.exit_below_seryek and bar["seryek"] > 0 and b_close < float(bar["seryek"]):
                close_exit_reason = (
                    f"분할+{cfg.partial_tp_pct:.0f}%→세력선이탈"
                    if pos["half_sold"] and cfg.partial_tp_pct is not None
                    else "일봉 세력선 이탈"
                )
            if (not close_exit_reason) and cfg.exit_below_gijun and bar["gijun"] > 0 and b_close < float(bar["gijun"]):
                close_exit_reason = "일봉 기준선 이탈(현금화)"
            if (not close_exit_reason) and (cfg.max_hold_days is not None) and held_days >= cfg.max_hold_days:
                close_exit_reason = f"타임컷({cfg.max_hold_days}거래일)"

            if close_exit_reason:
                pending_sells[ac] = close_exit_reason

            remaining_active.append(pos)

        active_list = remaining_active

        # ── [Phase C] D일 종가 기준 신규 매수 (또는 주간 로테이션) 신호 탐색 → D+1 시가 체결 ──
        breadth_today = float(breadth_by_date.get(d_str, 0.0) or 0.0)
        held_after_sells = {p["code"] for p in active_list if p["code"] not in pending_sells}

        if cfg.kind == "rotation":
            if d_str in week_close_dates:
                # 금요일 종가 기준: 기준선·세력선 위 + 20일 수익률 상위 3종목 선정
                eligible: List[Dict[str, Any]] = []
                for code, bundle in data_map.items():
                    bar = row_maps[code].get(d_str)
                    if not bar or not bar.get("valid") or not bar.get("rot_eligible"):
                        continue
                    eligible.append({
                        "code": code,
                        "name": bundle["meta"]["name"],
                        "score": round(float(bar["mom20_pct"]), 2),
                    })
                eligible.sort(key=lambda x: x["score"], reverse=True)
                top_n = eligible[:eff_slots]
                top_codes = {x["code"] for x in top_n}

                # 상위 N종목에서 탈락한 기존 보유 종목은 월요일 시가 매도 예약
                for pos in active_list:
                    ac = pos["code"]
                    if ac not in pending_sells and ac not in top_codes:
                        pending_sells[ac] = f"주간 로테이션 교체(상위{eff_slots} 탈락)"

                # Breadth 기준 충족 시에만 신규 편입 종목 월요일 시가 매수 예약
                if breadth_today >= cfg.breadth_min_pct:
                    held_keep = {p["code"] for p in active_list if p["code"] not in pending_sells}
                    for cand in top_n:
                        if cand["code"] not in held_keep and cand["code"] not in pending_sells:
                            pending_buys.append(cand)
        else:
            open_slots_next = max(0, eff_slots - len(held_after_sells))
            if open_slots_next > 0 and breadth_today >= cfg.breadth_min_pct:
                sig_col = "sig_pullback" if cfg.entry_mode == "pullback" else "sig_breakout"
                cands: List[Dict[str, Any]] = []
                for code, bundle in data_map.items():
                    if code in held_after_sells or code in pending_sells:
                        continue
                    bar = row_maps[code].get(d_str)
                    if not bar or not bar.get("valid") or not bar.get(sig_col):
                        continue
                    # 동점/다중 후보 시 거래대금 비율 + 20일 모멘텀 + 당일등락률 순 정렬
                    rank_score = float(bar["tv_ratio"]) * 0.25 + float(bar["mom20_pct"]) + float(bar["day_ret_pct"])
                    cands.append({
                        "code": code,
                        "name": bundle["meta"]["name"],
                        "score": round(rank_score, 2),
                    })
                if cands:
                    cands.sort(key=lambda x: x["score"], reverse=True)
                    pending_buys.extend(cands[:open_slots_next])

        mtm = cash + sum(p["qty"] * p["last_price"] for p in active_list)
        equity_points.append(mtm)

    # 기간 종료 시 잔여 포지션 시가평가 정산
    if active_list and timeline:
        last_d = timeline[-1]
        last_idx = date_to_idx[last_d]
        for pos in active_list:
            end_reason = (
                f"분할+{cfg.partial_tp_pct:.0f}%→기간종료정산"
                if pos["half_sold"] and cfg.partial_tp_pct is not None
                else "기간종료 강제정산"
            )
            cash = _close_position(pos, pos["last_price"], last_d, end_reason, slip, cash, trades, hold_days_list, last_idx)
        equity_points[-1] = cash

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
    win_krw = sum(t.net_pnl_krw for t in trades if t.net_pnl_krw > 0)
    loss_krw = abs(sum(t.net_pnl_krw for t in trades if t.net_pnl_krw <= 0))
    summary["krw_profit_factor"] = round(win_krw / loss_krw, 3) if loss_krw > 1e-9 else (99.99 if win_krw > 0 else 0.0)
    summary["payoff_ratio"] = round(avg_win / avg_loss_abs, 3) if avg_loss_abs > 1e-9 else (99.99 if avg_win > 0 else 0.0)
    summary["avg_hold_days"] = round(float(np.mean(hold_days_list)), 2) if hold_days_list else 0.0
    if trades:
        summary["start_time"] = trades[0].entry_time
        summary["end_time"] = trades[-1].exit_time

    return {
        "summary": summary,
        "exit_reason_breakdown": reason_summary,
        "equity_curve": equity_points,
        "trades_raw": trades,
        "trades": [asdict(t) for t in trades],
    }


def combine_half_portfolios(
    res_a: Dict[str, Any],
    res_b: Dict[str, Any],
    initial_capital: float = 10_000_000.0,
) -> Dict[str, Any]:
    """자금 50:50 배분 두 서브 포트폴리오의 일별 MTM 자산곡선 및 거래 내역 통합 산출."""
    eq_a = res_a["equity_curve"]
    eq_b = res_b["equity_curve"]
    n = min(len(eq_a), len(eq_b))
    combined_eq = [float(eq_a[i]) + float(eq_b[i]) for i in range(n)]

    merged_trades: List[TradeRecord] = sorted(
        list(res_a.get("trades_raw", [])) + list(res_b.get("trades_raw", [])),
        key=lambda t: (t.exit_time, t.entry_time, t.code),
    )

    reason_stats: Dict[str, Dict[str, Any]] = {}
    for t in merged_trades:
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

    summary = _summarize_trades(merged_trades, combined_eq, initial_capital)
    avg_win = float(summary.get("avg_win_pct", 0.0) or 0.0)
    avg_loss_abs = abs(float(summary.get("avg_loss_pct", 0.0) or 0.0))
    win_krw = sum(t.net_pnl_krw for t in merged_trades if t.net_pnl_krw > 0)
    loss_krw = abs(sum(t.net_pnl_krw for t in merged_trades if t.net_pnl_krw <= 0))
    summary["krw_profit_factor"] = round(win_krw / loss_krw, 3) if loss_krw > 1e-9 else (99.99 if win_krw > 0 else 0.0)
    summary["payoff_ratio"] = round(avg_win / avg_loss_abs, 3) if avg_loss_abs > 1e-9 else (99.99 if avg_win > 0 else 0.0)
    summary["avg_hold_days"] = (
        round(float(np.mean([t.bars_held for t in merged_trades])), 2) if merged_trades else 0.0
    )
    if merged_trades:
        summary["start_time"] = merged_trades[0].entry_time
        summary["end_time"] = merged_trades[-1].exit_time

    return {
        "summary": summary,
        "exit_reason_breakdown": reason_summary,
        "trades": [asdict(t) for t in merged_trades],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="일봉 5대 변곡선 스윙 & 모멘텀 로테이션 100종목 3년 백테스트")
    parser.add_argument("--refresh", action="store_true", help="Yahoo Finance 데이터 강제 재다운로드")
    parser.add_argument("--cost-pct", type=float, default=0.15, help="편도 거래비용(%%, 기본 0.15 -> 왕복 0.30%%)")
    args = parser.parse_args()

    universe = load_selected_100_universe()
    print(f"[유니버스 로드] {len(universe)}종목 ({universe[0]['code']} {universe[0]['name']} 외)")

    data_map, _ = fetch_and_cache_universe(universe, refresh=args.refresh)
    if not data_map:
        raise RuntimeError("유효한 일봉 데이터가 없습니다.")

    t0 = time.time()
    tables = {c: precompute_daily_strategy_table(b["df_daily"]) for c, b in data_map.items()}
    print(f"[일봉 5대선 지표 사전계산 완료] {len(data_map)}종목 ({time.time() - t0:.2f}s)")

    verify_daily_indicators_parity(data_map, tables)

    row_maps: Dict[str, Dict[str, Dict[str, Any]]] = {}
    all_dates_set: Set[str] = set()
    for code, tbl in tables.items():
        recs = tbl.to_dict("index")
        row_maps[code] = recs
        for d_str, r in recs.items():
            if r.get("valid"):
                all_dates_set.add(str(d_str))

    all_dates = sorted(all_dates_set)
    date_to_idx = {d: i for i, d in enumerate(all_dates)}
    breadth_by_date = _compute_daily_breadth(tables, all_dates)

    # 주간 마지막 거래일(통상 금요일, 공휴일 시 해당 주 마지막 거래일) 계산
    week_close_dates: Set[str] = set()
    for i, d_str in enumerate(all_dates):
        iso_cur = datetime.strptime(d_str, "%Y%m%d").isocalendar()[:2]
        if i == len(all_dates) - 1:
            week_close_dates.add(d_str)
        else:
            iso_nxt = datetime.strptime(all_dates[i + 1], "%Y%m%d").isocalendar()[:2]
            if iso_cur != iso_nxt:
                week_close_dates.add(d_str)

    b50_days = sum(1 for d in all_dates if breadth_by_date.get(d, 0.0) >= 50.0)
    print(
        f"[일봉 백테스트 기간] {all_dates[0]} ~ {all_dates[-1]} (유효 {len(all_dates)}거래일) | "
        f"Breadth>=50%: {b50_days}일({b50_days/max(1,len(all_dates))*100:.1f}%)",
        flush=True,
    )

    periods = [
        ("3Y", None, None),
        ("2Y", "20241205", None),
        ("6M", "20260605", None),
        ("1M", "20261102", None),
    ]

    cfg_3b = DailyStrategyConfig(
        "3B_분할하이브리드(눌림+8/20SMA)",
        kind="hybrid",
        entry_mode="pullback",
        sl_pct=7.0,
        partial_tp_pct=8.0,
        partial_bep_floor_pct=1.0,
        exit_below_sma20=True,
    )
    cfg_3b_5s = DailyStrategyConfig(
        "3B_5S_눌림분할(5슬롯20%_B45%)",
        kind="hybrid",
        entry_mode="pullback",
        sl_pct=7.0,
        partial_tp_pct=8.0,
        partial_bep_floor_pct=1.0,
        exit_below_sma20=True,
        breadth_min_pct=45.0,
        max_slots=5,
        slot_budget_pct=20.0,
    )
    cfg_4b = DailyStrategyConfig(
        "4B_주간로테이션(20SMA/-8%)",
        kind="rotation",
        sl_pct=8.0,
        exit_below_sma20=True,
        exit_below_gijun=False,
    )

    configs = [
        DailyStrategyConfig(
            "1_고승률눌림목(+8/-7/20D)",
            kind="pullback",
            entry_mode="pullback",
            tp_pct=8.0,
            sl_pct=7.0,
            max_hold_days=20,
        ),
        DailyStrategyConfig(
            "2_5대선돌파추세(20SMA/-8%)",
            kind="breakout",
            entry_mode="breakout",
            tp_pct=None,
            sl_pct=8.0,
            exit_below_sma20=True,
        ),
        DailyStrategyConfig(
            "3A_분할하이브리드(돌파+8/20SMA)",
            kind="hybrid",
            entry_mode="breakout",
            sl_pct=7.0,
            partial_tp_pct=8.0,
            partial_bep_floor_pct=1.0,
            exit_below_sma20=True,
        ),
        cfg_3b,
        cfg_3b_5s,
        DailyStrategyConfig(
            "4_금요일모멘텀Top3로테이션",
            kind="rotation",
            sl_pct=None,
            exit_below_gijun=True,
        ),
        cfg_4b,
    ]

    report: Dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "valid_stocks": len(data_map),
        "date_range": f"{all_dates[0]}~{all_dates[-1]}",
        "total_valid_days": len(all_dates),
        "breadth_ge_50_days": b50_days,
        "one_way_cost_pct": args.cost_pct,
        "round_trip_cost_pct": round(args.cost_pct * 2.0, 3),
        "max_slots": 3,
        "slot_budget_pct": 33.0,
        "strategies": {},
    }

    print("\n" + "=" * 140, flush=True)
    print(
        f" 일봉 5대 변곡선 스윙 백테스트 ({len(data_map)}종목 3년 일봉 | D종가신호→D+1시가체결 | 왕복 {args.cost_pct*2:.2f}%)",
        flush=True,
    )
    print("=" * 140, flush=True)

    for cfg in configs:
        row_out: Dict[str, Any] = {}
        parts = []
        for p_label, s_dt, e_dt in periods:
            res = simulate_daily_strategy(
                data_map=data_map,
                row_maps=row_maps,
                breadth_by_date=breadth_by_date,
                all_dates=all_dates,
                date_to_idx=date_to_idx,
                week_close_dates=week_close_dates,
                cfg=cfg,
                start_date=s_dt,
                end_date=e_dt,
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
                f"익{s['avg_win_pct']:+5.2f}%·손{s['avg_loss_pct']:+5.2f}%·비{s['payoff_ratio']:4.2f}/"
                f"PF{s['profit_factor']:4.2f}/MDD{s['mdd_pct']:5.1f}%/{s['avg_hold_days']:4.1f}일)"
            )
        report["strategies"][cfg.name] = row_out
        print(f"[{cfg.name:28s}] " + " | ".join(parts), flush=True)

    # 전략 5: 50:50 결합 포트폴리오 (기본 3B+4B 및 3B_5S+4B 둘 다 계산)
    blend_pairs = [
        ("5_결합50:50(3B + 4B)", cfg_3b, cfg_4b),
        ("5B_결합50:50(3B_5S + 4B)", cfg_3b_5s, cfg_4b),
    ]
    for b_name, ca, cb in blend_pairs:
        row_out_b: Dict[str, Any] = {}
        parts_b = []
        for p_label, s_dt, e_dt in periods:
            ra = simulate_daily_strategy(
                data_map=data_map,
                row_maps=row_maps,
                breadth_by_date=breadth_by_date,
                all_dates=all_dates,
                date_to_idx=date_to_idx,
                week_close_dates=week_close_dates,
                cfg=ca,
                start_date=s_dt,
                end_date=e_dt,
                one_way_cost_pct=args.cost_pct,
                initial_capital=5_000_000.0,
            )
            rb = simulate_daily_strategy(
                data_map=data_map,
                row_maps=row_maps,
                breadth_by_date=breadth_by_date,
                all_dates=all_dates,
                date_to_idx=date_to_idx,
                week_close_dates=week_close_dates,
                cfg=cb,
                start_date=s_dt,
                end_date=e_dt,
                one_way_cost_pct=args.cost_pct,
                initial_capital=5_000_000.0,
            )
            comb = combine_half_portfolios(ra, rb, initial_capital=10_000_000.0)
            s = comb["summary"]
            row_out_b[p_label] = {
                "summary": s,
                "exit_reason_breakdown": comb["exit_reason_breakdown"],
                "recent_trades": comb["trades"][-10:],
            }
            parts_b.append(
                f"{p_label}:{s['total_return_pct']:+6.1f}%({s['trade_count']:3d}회/승{s['win_rate_pct']:4.1f}%/"
                f"익{s['avg_win_pct']:+5.2f}%·손{s['avg_loss_pct']:+5.2f}%·비{s['payoff_ratio']:4.2f}/"
                f"PF{s['profit_factor']:4.2f}(원{s['krw_profit_factor']:4.2f})/MDD{s['mdd_pct']:5.1f}%/{s['avg_hold_days']:4.1f}일)"
            )
        report["strategies"][b_name] = row_out_b
        print(f"[{b_name:28s}] " + " | ".join(parts_b), flush=True)

    os.makedirs(os.path.dirname(REPORT_JSON_PATH), exist_ok=True)
    with open(REPORT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n[일봉 5대선 리포트 저장 완료] {REPORT_JSON_PATH}", flush=True)


if __name__ == "__main__":
    main()
