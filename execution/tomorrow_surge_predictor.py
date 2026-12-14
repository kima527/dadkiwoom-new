# -*- coding: utf-8 -*-
"""
tomorrow_surge_predictor.py - 축적 데이터·수식 기반 내일의 급등유망주 통합 선별·검증기.

축적 데이터 4종을 하나의 결정론적 스코어러로 통합합니다:
  1) 일봉 차트·수급 수식 (126종목 55,993일 실증 백테스트 기반):
     - 일봉 수급폭발 양봉 ((H+L+O+C)/4 * V / 1e8 >= 20억, 3배 급증, 장대양봉)
     - 기준선/세력선 당일 첫 돌파 (CrossUp) + 거래대금 급증 + 고가마감
     - 일봉 5대선 S_TRIPLE_BREAK (급등관문고가선 + 기준선 + 세력선 3선 돌파)
  2) Stage 1 장후 오버나잇·테마·업종 RS (.tmp/stage1_overnight_catalyst_{YYYYMMDD}.json)
  3) 장중 조건검색(Traiding)·체결강도 Top 5(RVP60)·Top-1 대장주 로그 (logs/scalp_120t_*.log)
  4) 일봉 5대선 100종목 유니버스 (execution/daily_5lines_universe.json)

사용 예:
  python execution/tomorrow_surge_predictor.py --mode scan
  python execution/tomorrow_surge_predictor.py --mode backtest
"""

from __future__ import annotations

import argparse
import glob
import importlib.util
import json
import logging
import math
import os
import re
import sys
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")
MOVING_AVERAGE_TRAID = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")

for _p in (PROJECT_ROOT, CURRENT_DIR, MOVING_AVERAGE_TRAID, REAL_TRADING_PATH):
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from execution.indicators import (  # noqa: E402
    calculate_daily_seryek_gijun_lines,
    calculate_sma,
    calculate_tema,
    calculate_theme_gate_high,
    calculate_theme_gijun_line,
    calculate_theme_seryek_line,
    evaluate_daily_5lines_priority,
)
from execution.refresh_daily_universe import (  # noqa: E402
    _atomic_write_json,
    is_excluded_instrument,
    normalize_code,
)

DEFAULT_UNIVERSE_PATH = os.path.join(CURRENT_DIR, "daily_5lines_universe.json")
DEFAULT_STAGE1_DIR = os.path.join(PROJECT_ROOT, ".tmp")
DEFAULT_LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
DEFAULT_CACHE_1D_DIR = os.path.join(PROJECT_ROOT, ".tmp", "backtest_5m_100_cache")
DEFAULT_CACHE_100_DIR = os.path.join(PROJECT_ROOT, ".tmp", "backtest_100_cache")

INDEX_PROXY_CODES = {"122630", "233740", "069500", "229200"}

logger = logging.getLogger("TomorrowSurgePredictor")


def configure_predictor_logger(log_dir: str = DEFAULT_LOG_DIR, target_date: Optional[str] = None) -> None:
    """로거 설정 (pythonw.exe 무창 실행 시 stdout=None 안전 처리)."""
    os.makedirs(log_dir, exist_ok=True)
    dt = (target_date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
    log_path = os.path.join(log_dir, f"tomorrow_surge_{dt}.log")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s")
    if not any(
        isinstance(h, logging.FileHandler)
        and os.path.abspath(getattr(h, "baseFilename", "")) == os.path.abspath(log_path)
        for h in root.handlers
    ):
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    if (
        sys.stdout is not None
        and not getattr(sys.stdout, "closed", False)
        and getattr(sys.stdout, "name", "") != os.devnull
        and not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers)
    ):
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)


def round_krx_tick(price: float) -> int:
    """KRX 호가 단위 내림 정규화."""
    px = float(price or 0.0)
    if px <= 0:
        return 0
    if px < 2000:
        tick = 1
    elif px < 5000:
        tick = 5
    elif px < 20000:
        tick = 10
    elif px < 50000:
        tick = 50
    elif px < 200000:
        tick = 100
    elif px < 500000:
        tick = 500
    else:
        tick = 1000
    return int((int(px) // tick) * tick)


def _is_valid_equity_code(code: str, name: str = "") -> bool:
    cc = normalize_code(code)
    if not cc or len(cc) != 6 or not cc.isdigit() or cc in INDEX_PROXY_CODES:
        return False
    bad, _ = is_excluded_instrument(cc, name or cc)
    return not bad


def parse_scalp_logs(
    log_dir: str = DEFAULT_LOG_DIR,
    target_date: Optional[str] = None,
    lookback_days: int = 3,
) -> Dict[str, Dict[str, Any]]:
    """
    최근 장중 scalp_120t_*.log에서 조건검색(Traiding)·체결강도 Top 5(RVP60)·Top-1 대장주 이력을 추출합니다.
    반환: {code: {"name": ..., "cond_hits": int, "top5_hits": int, "max_rvp": float, "top1_hits": int, "multi_day_cond_days": int}}
    """
    if not log_dir or not os.path.exists(log_dir):
        return {}

    tgt = (target_date or "").replace("-", "")[:8]
    files = sorted(glob.glob(os.path.join(log_dir, "scalp_120t_*.log")))
    dated_files: List[Tuple[str, str]] = []
    for p in files:
        m = re.search(r"scalp_120t_(\d{8})\.log$", os.path.basename(p))
        if not m or os.path.getsize(p) == 0:
            continue
        dt = m.group(1)
        if tgt and dt > tgt:
            continue
        dated_files.append((dt, p))

    if not dated_files:
        return {}

    recent_files = dated_files[-max(1, int(lookback_days)):]
    latest_dt = tgt if any(dt == tgt for dt, _ in recent_files) else recent_files[-1][0]

    per_day_codes: Dict[str, set[str]] = {}
    today_stats: Dict[str, Dict[str, Any]] = {}
    name_hints: Dict[str, str] = {}

    pat_insert = re.compile(r"조건검색 편입\]\s*([^\(\]\n]+?)\((\d{6})\)")
    pat_top5 = re.compile(r"(?:\|\s*|\s|\))\d+\.([^\(\|\n]+?)\((\d{6})\s+RVP:([\d.]+)%")
    pat_top1 = re.compile(r"조건검색 Top-1 대장주\]\s*([^\(\]\n]+?)\((\d{6})\)")

    def _ensure_rec(cc: str, nm: str = "") -> Dict[str, Any]:
        nm = nm.strip()
        if nm and nm != cc and not nm.isdigit():
            name_hints[cc] = nm
        rec = today_stats.setdefault(
            cc,
            {
                "code": cc,
                "name": name_hints.get(cc, nm or cc),
                "cond_hits": 0,
                "top5_hits": 0,
                "max_rvp": 0.0,
                "top1_hits": 0,
                "recent_cond_hits": 0,
                "multi_day_cond_days": 0,
            },
        )
        if name_hints.get(cc):
            rec["name"] = name_hints[cc]
        return rec

    for dt, path in recent_files:
        day_set = per_day_codes.setdefault(dt, set())
        is_latest = (dt == latest_dt)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fp:
                for line in fp:
                    if "일봉 봇 격리" in line:
                        continue
                    if "조건검색 편입" in line:
                        for nm, cc in pat_insert.findall(line):
                            cc = normalize_code(cc)
                            if not _is_valid_equity_code(cc, nm):
                                continue
                            day_set.add(cc)
                            rec = _ensure_rec(cc, nm)
                            rec["recent_cond_hits"] += 1
                            if is_latest:
                                rec["cond_hits"] += 1
                    elif "체결강도 Top 5" in line:
                        for nm, cc, rvp_s in pat_top5.findall(line):
                            cc = normalize_code(cc)
                            if not _is_valid_equity_code(cc, nm):
                                continue
                            day_set.add(cc)
                            rec = _ensure_rec(cc, nm)
                            if is_latest:
                                rec["top5_hits"] += 1
                                try:
                                    rec["max_rvp"] = max(rec["max_rvp"], float(rvp_s))
                                except ValueError:
                                    pass
                    elif "조건검색 Top-1 대장주" in line:
                        for nm, cc in pat_top1.findall(line):
                            cc = normalize_code(cc)
                            if not _is_valid_equity_code(cc, nm):
                                continue
                            day_set.add(cc)
                            rec = _ensure_rec(cc, nm)
                            if is_latest:
                                rec["top1_hits"] += 1
        except OSError:
            continue

    for cc, rec in today_stats.items():
        rec["multi_day_cond_days"] = sum(1 for s in per_day_codes.values() if cc in s)
        if name_hints.get(cc):
            rec["name"] = name_hints[cc]
    return today_stats


def load_stage1_candidates(stage1_dir: str = DEFAULT_STAGE1_DIR, target_date: Optional[str] = None) -> Dict[str, Any]:
    """Stage 1 JSON 로드 (최상위 theme_score 및 중첩 theme_match.theme_score 동시 지원)."""
    tgt = (target_date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
    candidates_by_code: Dict[str, Dict[str, Any]] = {}
    path = os.path.join(stage1_dir, f"stage1_overnight_catalyst_{tgt}.json")
    if not os.path.exists(path):
        # 지정 일자 파일이 없으면 가장 최근 stage1 JSON 탐색
        matches = sorted(glob.glob(os.path.join(stage1_dir, "stage1_overnight_catalyst_*.json")))
        matches = [m for m in matches if os.path.basename(m)[26:34] <= tgt]
        if matches:
            path = matches[-1]
        else:
            return {"loaded": False, "path": "", "target_date": tgt, "by_code": {}}

    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception:
        return {"loaded": False, "path": path, "target_date": tgt, "by_code": {}}

    for row in (data.get("candidates") or []):
        if not isinstance(row, dict):
            continue
        cc = normalize_code(row.get("code", ""))
        nm = str(row.get("name") or cc).strip()
        if not _is_valid_equity_code(cc, nm):
            continue
        tm = row.get("theme_match") if isinstance(row.get("theme_match"), dict) else {}
        raw_ts = row.get("theme_score")
        if raw_ts is None:
            raw_ts = tm.get("theme_score")
        candidates_by_code[cc] = {
            "code": cc,
            "name": nm,
            "market": str(row.get("market") or "").strip(),
            "inds_cd": str(row.get("inds_cd") or "").strip(),
            "inds_nm": str(row.get("inds_nm") or "").strip(),
            "cur_prc": float(row.get("cur_prc") or 0.0),
            "avg20_tv_eok": float(row.get("avg20_tv_eok") or 0.0),
            "stage1_score": float(row.get("stage1_score") or 0.0),
            "tier": str(row.get("tier") or "WATCH"),
            "theme_score": float(raw_ts or 0.0),
            "theme_name": str(tm.get("krx_theme_nm") or ""),
            "sector_rs": row.get("sector_rs") if isinstance(row.get("sector_rs"), dict) else {},
            "after_hours": row.get("after_hours") if isinstance(row.get("after_hours"), dict) else {},
            "dart_score": float(row.get("dart_score") or 0.0),
            "hard_veto": bool(row.get("hard_veto", False)),
            "daily_5line": row.get("daily_5line") if isinstance(row.get("daily_5line"), dict) else {},
        }
    return {
        "loaded": True,
        "path": path,
        "target_date": str(data.get("target_date") or tgt),
        "generated_at": str(data.get("generated_at") or ""),
        "regime": str((data.get("market_regime") or {}).get("overall_regime") or "NORMAL"),
        "by_code": candidates_by_code,
    }


def load_universe_stocks(universe_path: str = DEFAULT_UNIVERSE_PATH) -> Dict[str, Dict[str, Any]]:
    if not universe_path or not os.path.exists(universe_path):
        return {}
    try:
        with open(universe_path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception:
        return {}
    rows = data.get("stocks", data.get("universe", [])) if isinstance(data, dict) else data
    out: Dict[str, Dict[str, Any]] = {}
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        cc = normalize_code(r.get("code", ""))
        nm = str(r.get("name") or cc).strip()
        if not _is_valid_equity_code(cc, nm):
            continue
        out[cc] = {
            "code": cc,
            "name": nm,
            "rank": int(r.get("rank") or 999),
            "market": str(r.get("market") or "").strip(),
            "inds_cd": str(r.get("inds_cd") or "").strip(),
            "inds_nm": str(r.get("inds_nm") or "").strip(),
            "avg20_tv_eok": float(r.get("avg20_tv_eok") or 0.0),
        }
    return out


def _normalize_daily_df(df_raw: Optional[pd.DataFrame], as_of_date: Optional[str] = None) -> pd.DataFrame:
    if df_raw is None or df_raw.empty:
        return pd.DataFrame()
    df = df_raw.copy()
    df.columns = [str(c).lower() for c in df.columns]
    for req in ("open", "high", "low", "close"):
        if req not in df.columns:
            return pd.DataFrame()
    if "volume" not in df.columns:
        df["volume"] = 0.0
    if "date" in df.columns:
        df["date"] = (
            df["date"].astype(str)
            .str.replace("-", "", regex=False)
            .str.replace("/", "", regex=False)
            .str.strip()
            .str[:8]
        )
        if as_of_date:
            tgt = as_of_date.replace("-", "")[:8]
            df = df[df["date"] <= tgt]
        df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).copy()
    df["volume"] = df["volume"].fillna(0.0).abs()
    df = df[(df["close"] > 0) & (df["open"] > 0)].reset_index(drop=True)
    return df


def evaluate_daily_surge_features(
    df_daily: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    as_of_date: Optional[str] = None,
) -> Dict[str, Any]:
    """일봉 5대선 · 당일 첫 돌파 · 일봉 수급폭발 양봉 · 거래대금 배율 · 고가마감 품질을 추출합니다."""
    empty = {"ok": False, "reason": "일봉 부족"}
    df = _normalize_daily_df(df_daily, as_of_date=as_of_date)
    if df.empty or len(df) < 25:
        return empty

    if current_price is not None and float(current_price) > 0:
        cp = float(current_price)
        idx = len(df) - 1
        df.at[idx, "close"] = cp
        df.at[idx, "high"] = max(float(df.at[idx, "high"]), cp)
        df.at[idx, "low"] = min(float(df.at[idx, "low"]), cp)

    d5 = evaluate_daily_5lines_priority(df, current_price=None, as_of_date=as_of_date)
    sg = calculate_daily_seryek_gijun_lines(df, current_price=None, as_of_date=as_of_date)

    # 전체 시계열 기준 CrossUp(C, 기준/세력/관문고가선) 정확 판정
    df_ind = calculate_theme_gate_high(df, p1=5, p2=20)
    df_ind = calculate_theme_gijun_line(df_ind, p_fast=5, p_mid=20, p_slow=60)
    df_ind = calculate_theme_seryek_line(df_ind, p_fast=5, p_mid=20, p_slow=60, gate_p1=5, gate_p2=20)

    c = df_ind["close"]
    o = df_ind["open"]
    h = df_ind["high"]
    l = df_ind["low"]
    v = df_ind["volume"]
    gh = df_ind["theme_gate_high"]
    gj = df_ind["theme_gijun"]
    sy = df_ind["theme_seryek"]

    def _crossed_today(line_s: pd.Series) -> bool:
        if len(line_s) < 2:
            return False
        l0, l1 = line_s.iloc[-1], line_s.iloc[-2]
        if pd.isna(l0) or pd.isna(l1) or float(l0) <= 0 or float(l1) <= 0:
            return False
        return bool(float(c.iloc[-2]) <= float(l1) and float(c.iloc[-1]) > float(l0))

    cross_gh = _crossed_today(gh)
    cross_gj = _crossed_today(gj)
    cross_sy = _crossed_today(sy)

    # 일봉 수급폭발 ((H+L+O+C)/4 * V / 1e8)
    supply_s = ((h + l + o + c) / 4.0) * v / 100_000_000.0
    s0 = float(supply_s.iloc[-1]) if pd.notna(supply_s.iloc[-1]) else 0.0
    s1 = float(supply_s.iloc[-2]) if len(supply_s) >= 2 and pd.notna(supply_s.iloc[-2]) else 0.0
    s2 = float(supply_s.iloc[-3]) if len(supply_s) >= 3 and pd.notna(supply_s.iloc[-3]) else 0.0
    prev2_avg_s = (s1 + s2) / 2.0
    supply_mult = (s0 / prev2_avg_s) if prev2_avg_s > 0 else 0.0

    c_now = float(c.iloc[-1])
    o_now = float(o.iloc[-1])
    h_now = float(h.iloc[-1])
    l_now = float(l.iloc[-1])
    prev_c = float(c.iloc[-2]) if len(c) >= 2 else o_now

    body = c_now - o_now
    upper_tail = max(0.0, h_now - c_now)
    body_to_tail = (body / upper_tail) if upper_tail > 0 else (99.0 if body > 0 else 0.0)
    bar_range = max(1e-9, h_now - l_now)
    close_pos = (c_now - l_now) / bar_range

    supply_bull_full = bool(o_now < c_now and s0 >= 20.0 and prev2_avg_s > 0 and supply_mult >= 3.0 and body > upper_tail * 1.2)
    supply_bull_mid = bool(not supply_bull_full and o_now < c_now and s0 >= 20.0 and prev2_avg_s > 0 and supply_mult >= 2.0 and body > upper_tail * 1.0)

    tv_eok = c_now * float(v.iloc[-1]) / 100_000_000.0
    prev5_tv = float((c * v / 100_000_000.0).iloc[-6:-1].mean()) if len(df_ind) >= 6 else tv_eok
    tv_ratio = (tv_eok / prev5_tv) if prev5_tv > 0 else 0.0

    day_ret_pct = ((c_now / prev_c) - 1.0) * 100.0 if prev_c > 0 else 0.0
    mom5_pct = ((c_now / float(c.iloc[-6])) - 1.0) * 100.0 if len(c) >= 6 and float(c.iloc[-6]) > 0 else 0.0
    mom20_pct = ((c_now / float(c.iloc[-21])) - 1.0) * 100.0 if len(c) >= 21 and float(c.iloc[-21]) > 0 else 0.0

    sma5 = df_ind["sma5"]
    sma20 = df_ind["sma20"]
    sma60 = df_ind["sma60"]
    sma5_gt_20_gt_60 = bool(
        pd.notna(sma5.iloc[-1]) and pd.notna(sma20.iloc[-1]) and pd.notna(sma60.iloc[-1])
        and float(sma5.iloc[-1]) > float(sma20.iloc[-1]) > float(sma60.iloc[-1])
    )

    has_tema_gc_10d = False
    if len(c) >= 122:
        t60 = calculate_tema(c, 60)
        t120 = calculate_tema(c, 120)
        gc_t = (t60.shift(1) <= t120.shift(1)) & (t60 > t120)
        has_tema_gc_10d = bool(gc_t.tail(10).any())

    sma3_5_gc_today = bool(sg.get("sma3_gt_5") and sg.get("gc_bars_ago") == 0)

    return {
        "ok": True,
        "bar_date": str(df["date"].iloc[-1]) if "date" in df.columns else "",
        "close": round(c_now, 2),
        "day_ret_pct": round(day_ret_pct, 2),
        "mom5_pct": round(mom5_pct, 2),
        "mom20_pct": round(mom20_pct, 2),
        "tv_eok": round(tv_eok, 2),
        "tv_ratio": round(tv_ratio, 2),
        "supply_eok": round(s0, 2),
        "supply_mult": round(supply_mult, 2),
        "body_to_tail": round(body_to_tail, 2),
        "close_pos": round(close_pos, 3),
        "supply_bull_full": supply_bull_full,
        "supply_bull_mid": supply_bull_mid,
        "cross_gh": cross_gh,
        "cross_gj": cross_gj,
        "cross_sy": cross_sy,
        "d5_tier": d5["tier"],
        "d5_score": float(d5["score"]),
        "d5_reason": d5["reason"],
        "gate_high": float(d5["gate_high"]),
        "gijun": float(d5["gijun"]),
        "seryek": float(d5["seryek"]),
        "dist_gh_pct": float(d5["gate_high_dist_pct"]),
        "dist_gj_pct": float(d5["dist_gijun_pct"]),
        "dist_sy_pct": float(d5["dist_seryek_pct"]),
        "sma3_5_gc_today": sma3_5_gc_today,
        "sma5_gt_20_gt_60": sma5_gt_20_gt_60,
        "has_tema_gc_10d": has_tema_gc_10d,
    }


def score_tomorrow_surge_candidate(
    features: Dict[str, Any],
    stage1_meta: Optional[Dict[str, Any]] = None,
    log_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    실증 검증된 수식 가중치(0~55) + Stage1 재료·테마·업종RS(0~30) + 장중 조건검색·수급 이력(0~15)을 합산해
    내일 급등유망주 종합 점수(0~100)와 등급·근거·기준가를 산출합니다.
    """
    if not features.get("ok"):
        return {"surge_score": 0.0, "tier": "INVALID", "reasons": []}

    reasons: List[str] = []
    f_score = 0.0

    # 1) 일봉 5대선 구조 (실증: S_TRIPLE 17.7% >=7%, Stage1 결합 36.4%)
    d5_tier = str(features.get("d5_tier") or "NONE")
    if d5_tier == "S_TRIPLE_BREAK":
        f_score += 16.0
        reasons.append("일봉5대선 S_TRIPLE")
    elif d5_tier == "A_GATE_AND_PREP":
        f_score += 9.0
        reasons.append("일봉5대선 A_PREP")
    elif d5_tier == "B_GATE_HIGH_ONLY":
        f_score += 5.0
        reasons.append("관문고가선상단")
    elif d5_tier == "C_PARTIAL":
        f_score += 3.0

    # 2) 당일 기준선·세력선 첫 돌파 + 거래대금/고가마감 동반 (실증: 익일 >=7% 26.7%)
    cross_gj_or_sy = bool(features.get("cross_gj") or features.get("cross_sy"))
    tv_ratio = float(features.get("tv_ratio") or 0.0)
    close_pos = float(features.get("close_pos") or 0.0)
    if cross_gj_or_sy:
        which = "기준선&세력선" if (features.get("cross_gj") and features.get("cross_sy")) else ("기준선" if features.get("cross_gj") else "세력선")
        f_score += 14.0
        if tv_ratio >= 1.8 and close_pos >= 0.65:
            f_score += 6.0
            reasons.append(f"{which} 당일첫돌파+강수급(거래{tv_ratio:.1f}x)")
        else:
            reasons.append(f"{which} 당일첫돌파")
    elif features.get("cross_gh"):
        f_score += 5.0
        reasons.append("관문고가선 당일돌파")

    # 3) 일봉 수급폭발 양봉 (실증: 익일 >=7% 29.6%, >=10% 17.9%)
    if features.get("supply_bull_full"):
        f_score += 18.0
        reasons.append(f"일봉수급폭발({features['supply_eok']:.0f}억·{features['supply_mult']:.1f}x)")
    elif features.get("supply_bull_mid"):
        f_score += 10.0
        reasons.append(f"일봉수급강세({features['supply_eok']:.0f}억·{features['supply_mult']:.1f}x)")

    # 4) 고가 마감 밀집도 · 거래대금 배율 · 탄력 & 추세 초입
    if close_pos >= 0.70 and float(features.get("day_ret_pct") or 0.0) > 0:
        f_score += 5.0
        reasons.append(f"고가마감({close_pos * 100:.0f}%)")
    if tv_ratio >= 2.0:
        f_score += 6.0
        if not cross_gj_or_sy:
            reasons.append(f"거래대금{tv_ratio:.1f}x")
    elif tv_ratio >= 1.5:
        f_score += 3.0

    day_ret = float(features.get("day_ret_pct") or 0.0)
    overheat = bool(day_ret >= 15.0 or float(features.get("dist_gj_pct") or 0.0) >= 35.0)
    if 2.0 <= day_ret < 15.0:
        f_score += 5.0
    elif day_ret >= 15.0:
        f_score += 6.0
        reasons.append(f"당일급등연속(+{day_ret:.1f}%·추격주의)")

    if features.get("sma5_gt_20_gt_60") or features.get("has_tema_gc_10d"):
        f_score += 4.0
        if features.get("has_tema_gc_10d"):
            reasons.append("TEMA60-120GC")
    if features.get("sma3_5_gc_today"):
        f_score += 2.0

    f_score = min(55.0, f_score)

    # 5) Stage 1 재료 · 테마 · 업종 RS · 시간외 (최대 30점)
    s1 = stage1_meta or {}
    c_score = 0.0
    theme_sc = float(s1.get("theme_score") or 0.0)
    if theme_sc > 0:
        c_score += min(12.0, theme_sc / 100.0 * 12.0)
        tm_nm = str(s1.get("theme_name") or "").strip()
        reasons.append(f"테마({tm_nm or f'{theme_sc:.0f}점'})")
    sec_rs = s1.get("sector_rs") if isinstance(s1.get("sector_rs"), dict) else {}
    if sec_rs.get("passed"):
        c_score += 6.0
        reasons.append(f"업종RS통과(+{float(sec_rs.get('rs_swing') or 0.0):.1f})")
    elif float(sec_rs.get("rs_swing") or 0.0) > 0:
        c_score += 2.0
    ah = s1.get("after_hours") if isinstance(s1.get("after_hours"), dict) else {}
    ah_flu = float(ah.get("flu_rt") or 0.0)
    ah_tv = float(ah.get("ah_tv_eok") or 0.0)
    if ah_flu >= 2.0 and ah_tv >= 5.0:
        c_score += min(8.0, 3.0 + ah_flu * 0.7)
        reasons.append(f"시간외+{ah_flu:.1f}%({ah_tv:.0f}억)")
    dart_sc = float(s1.get("dart_score") or 0.0)
    if dart_sc > 0:
        c_score += min(4.0, dart_sc / 100.0 * 4.0)
        reasons.append("DART호재")
    c_score = min(30.0, c_score)

    # 6) 장중 조건검색(Traiding) · Top5 체결강도 · Top-1 대장주 이력 (최대 15점)
    lg = log_meta or {}
    i_score = 0.0
    cond_hits = int(lg.get("cond_hits") or 0)
    top5_hits = int(lg.get("top5_hits") or 0)
    max_rvp = float(lg.get("max_rvp") or 0.0)
    top1_hits = int(lg.get("top1_hits") or 0)
    multi_days = int(lg.get("multi_day_cond_days") or 0)

    if cond_hits > 0:
        i_score += 4.0 + (2.0 if cond_hits >= 5 else 0.0)
        reasons.append(f"조건검색포착({cond_hits}회)")
    if top5_hits > 0 and max_rvp >= 120.0:
        i_score += 5.0 + (2.0 if max_rvp >= 180.0 else 0.0)
        reasons.append(f"Top5강도(RVP{max_rvp:.0f}%)")
    if top1_hits > 0 or multi_days >= 2:
        i_score += 4.0
        if top1_hits > 0:
            reasons.append(f"Top1대장주({top1_hits}회)")
        elif multi_days >= 2:
            reasons.append(f"연속포착({multi_days}일)")
    i_score = min(15.0, i_score)

    total = round(f_score + c_score + i_score, 2)
    if s1.get("hard_veto"):
        total = max(0.0, round(total - 30.0, 2))
        reasons.append("DART악재감점")

    tier = "PRIME_SURGE" if total >= 50.0 else ("STRONG_WATCH" if total >= 35.0 else "WATCH")
    px = float(features.get("close") or 0.0)
    return {
        "surge_score": total,
        "formula_score": round(f_score, 2),
        "catalyst_score": round(c_score, 2),
        "intraday_flow_score": round(i_score, 2),
        "tier": tier,
        "overheat_warning": overheat,
        "ref_stop_2_5pct": round_krx_tick(px * 0.975) if px > 0 else 0,
        "reasons": reasons,
    }


def _load_cached_daily_df(code: str) -> pd.DataFrame:
    cc = normalize_code(code)
    p1 = os.path.join(DEFAULT_CACHE_1D_DIR, f"{cc}_1d.pkl")
    if os.path.exists(p1):
        try:
            df = pd.read_pickle(p1)
            if isinstance(df, pd.DataFrame) and not df.empty:
                return df
        except Exception:
            pass
    p2 = os.path.join(DEFAULT_CACHE_100_DIR, f"{cc}_daily.csv")
    if os.path.exists(p2):
        try:
            df = pd.read_csv(p2, dtype={"date": str})
            if isinstance(df, pd.DataFrame) and not df.empty:
                return df
        except Exception:
            pass
    return pd.DataFrame()


def run_empirical_backtest(
    cache_dir: str = DEFAULT_CACHE_1D_DIR,
    save_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    보유 일봉 캐시(*_1d.pkl) 전체에서 비예측(OOS) 수식 점수 구간별 익일 급등 적중률을 검증합니다.
    (순수 일봉 수식점수 0~55 기준 버킷 검증)
    """
    pkl_files = sorted(glob.glob(os.path.join(cache_dir, "*_1d.pkl")))
    records: List[Dict[str, Any]] = []
    for p in pkl_files:
        cc = os.path.basename(p).split("_")[0]
        raw = pd.read_pickle(p)
        df = _normalize_daily_df(raw)
        if len(df) < 145:
            continue

        df_ind = calculate_theme_gate_high(df, p1=5, p2=20)
        df_ind = calculate_theme_gijun_line(df_ind, p_fast=5, p_mid=20, p_slow=60)
        df_ind = calculate_theme_seryek_line(df_ind, p_fast=5, p_mid=20, p_slow=60, gate_p1=5, gate_p2=20)

        c, o, h, l, v = df_ind["close"], df_ind["open"], df_ind["high"], df_ind["low"], df_ind["volume"]
        gh, gj, sy = df_ind["theme_gate_high"], df_ind["theme_gijun"], df_ind["theme_seryek"]
        supply = ((h + l + o + c) / 4.0) * v / 100_000_000.0
        prev2_s = (supply.shift(1) + supply.shift(2)) / 2.0
        tv_eok = c * v / 100_000_000.0
        tv_ratio = np.where(tv_eok.shift(1).rolling(5).mean() > 0, tv_eok / tv_eok.shift(1).rolling(5).mean(), 0.0)
        close_pos = (c - l) / (h - l).clip(lower=1e-9)
        body = c - o
        tail = (h - c).clip(lower=0.0)
        day_ret = (c / c.shift(1) - 1.0) * 100.0

        s_triple = (gh > 0) & (c > gh) & (gj > 0) & (c > gj) & (sy > 0) & (c > sy)
        a_prep = (gh > 0) & (c > gh) & (~s_triple) & (
            ((gj > 0) & ((c / gj - 1.0) * 100.0 >= -3.0))
            | ((sy > 0) & ((c / sy - 1.0) * 100.0 >= -3.0))
        )
        cross_gj = (c.shift(1) <= gj.shift(1)) & (c > gj) & (gj > 0)
        cross_sy = (c.shift(1) <= sy.shift(1)) & (c > sy) & (sy > 0)
        cross_gh = (c.shift(1) <= gh.shift(1)) & (c > gh) & (gh > 0)
        sup_full = (o < c) & (supply >= 20.0) & (prev2_s > 0) & (supply >= prev2_s * 3.0) & (body > tail * 1.2)
        sup_mid = (~sup_full) & (o < c) & (supply >= 20.0) & (prev2_s > 0) & (supply >= prev2_s * 2.0) & (body > tail)

        f_sc = (
            np.where(s_triple, 16.0, np.where(a_prep, 9.0, np.where((gh > 0) & (c > gh), 5.0, 0.0)))
            + np.where(cross_gj | cross_sy, np.where((tv_ratio >= 1.8) & (close_pos >= 0.65), 20.0, 14.0), np.where(cross_gh, 5.0, 0.0))
            + np.where(sup_full, 18.0, np.where(sup_mid, 10.0, 0.0))
            + np.where((close_pos >= 0.70) & (day_ret > 0), 5.0, 0.0)
            + np.where(tv_ratio >= 2.0, 6.0, np.where(tv_ratio >= 1.5, 3.0, 0.0))
            + np.where((day_ret >= 2.0) & (day_ret < 15.0), 5.0, np.where(day_ret >= 15.0, 6.0, 0.0))
        )
        f_sc = np.minimum(55.0, f_sc)
        nxt_high = (h.shift(-1) / c - 1.0) * 100.0
        nxt_close = (c.shift(-1) / c - 1.0) * 100.0

        sl = slice(130, len(df_ind) - 1)
        sub = pd.DataFrame({
            "score": f_sc[sl],
            "next_high_pct": nxt_high.iloc[sl].values,
            "next_close_pct": nxt_close.iloc[sl].values,
        }).dropna()
        records.append(sub)

    all_df = pd.concat(records, ignore_index=True) if records else pd.DataFrame(columns=["score", "next_high_pct", "next_close_pct"])
    buckets = []
    for label, lo, hi in [
        ("LOW (< 15점)", -1.0, 15.0),
        ("MID (15 ~ 25점)", 15.0, 25.0),
        ("HIGH (25 ~ 35점)", 25.0, 35.0),
        ("PRIME (>= 35점)", 35.0, 999.0),
    ]:
        sub = all_df[(all_df["score"] >= lo) & (all_df["score"] < hi)]
        n = int(len(sub))
        buckets.append({
            "bucket": label,
            "n": n,
            "avg_next_high": round(float(sub["next_high_pct"].mean()), 2) if n else 0.0,
            "avg_next_close": round(float(sub["next_close_pct"].mean()), 2) if n else 0.0,
            "hit_5pct": round(float((sub["next_high_pct"] >= 5.0).mean() * 100.0), 1) if n else 0.0,
            "hit_7pct": round(float((sub["next_high_pct"] >= 7.0).mean() * 100.0), 1) if n else 0.0,
            "hit_10pct": round(float((sub["next_high_pct"] >= 10.0).mean() * 100.0), 1) if n else 0.0,
        })

    out = {"stock_count": len(pkl_files), "stock_days": int(len(all_df)), "buckets": buckets}
    if save_path:
        _atomic_write_json(save_path, out)
    return out


def scan_tomorrow_surge_picks(
    target_date: Optional[str] = None,
    top_n: int = 10,
    min_tv_eok: float = 10.0,
    min_price: float = 1000.0,
    stage1_dir: str = DEFAULT_STAGE1_DIR,
    log_dir: str = DEFAULT_LOG_DIR,
    universe_path: str = DEFAULT_UNIVERSE_PATH,
    out_dir: str = DEFAULT_STAGE1_DIR,
    api: Any = None,
    use_api: bool = True,
    max_candidates: int = 240,
) -> Dict[str, Any]:
    """
    장후 Stage1 + 당일/최근 120틱 조건검색 로그 + 100종목 유니버스를 통합해
    내일 급등유망주 Top-N을 선별하고 JSON으로 저장합니다.
    """
    tgt = (target_date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
    s1 = load_stage1_candidates(stage1_dir=stage1_dir, target_date=tgt)
    log_map = parse_scalp_logs(log_dir=log_dir, target_date=tgt, lookback_days=3)
    univ_map = load_universe_stocks(universe_path=universe_path)

    s1_by_code: Dict[str, Dict[str, Any]] = s1.get("by_code") or {}

    # 후보 우선 풀 구성: (1) 조건검색·Top1/Top5 로그 (2) Stage1 (3) 100종목 유니버스
    pool_order: List[str] = []
    seen: set[str] = set()
    for src in (
        sorted(log_map.keys(), key=lambda c: (log_map[c]["top1_hits"], log_map[c]["cond_hits"], log_map[c]["max_rvp"]), reverse=True),
        list(s1_by_code.keys()),
        list(univ_map.keys()),
    ):
        for cc in src:
            if cc not in seen and _is_valid_equity_code(cc):
                seen.add(cc)
                pool_order.append(cc)
                if len(pool_order) >= int(max_candidates):
                    break
        if len(pool_order) >= int(max_candidates):
            break

    if api is None and use_api:
        try:
            cfg_path = os.path.join(REAL_TRADING_PATH, "config.py")
            if os.path.exists(cfg_path) and "config" not in sys.modules:
                spec = importlib.util.spec_from_file_location("config", cfg_path)
                mod = importlib.util.module_from_spec(spec)
                sys.modules["config"] = mod
                spec.loader.exec_module(mod)
            from real_api_adapter import RealAPIAdapter  # noqa: E402
            api = RealAPIAdapter()
        except Exception as exc:
            logger.warning(f"⚠️ RealAPIAdapter 초기화 생략(캐시 폴백 사용): {exc}")
            api = None

    results: List[Dict[str, Any]] = []
    for cc in pool_order:
        s1_meta = s1_by_code.get(cc)
        log_meta = log_map.get(cc)
        u_meta = univ_map.get(cc)

        df_daily = pd.DataFrame()
        if api is not None and hasattr(api, "get_daily_candles"):
            try:
                df_daily = api.get_daily_candles(cc)
                time.sleep(0.16)
            except Exception:
                df_daily = pd.DataFrame()
        if df_daily is None or df_daily.empty:
            df_daily = _load_cached_daily_df(cc)
        if df_daily is None or df_daily.empty:
            continue

        cur_hint = float((s1_meta or {}).get("cur_prc") or 0.0)
        feat = evaluate_daily_surge_features(df_daily, current_price=(cur_hint if cur_hint > 0 else None), as_of_date=tgt)
        if not feat.get("ok"):
            continue
        if float(feat["close"]) < float(min_price):
            continue
        # 유동성 가드: 당일 거래대금 또는 평시 20일 거래대금이 기준 이상 (단 Stage1/Top1/조건검색 포착주는 당일 5억+ 허용)
        tv_ok = (float(feat["tv_eok"]) >= float(min_tv_eok)) or (float((s1_meta or {}).get("avg20_tv_eok") or 0.0) >= float(min_tv_eok))
        has_signal = bool(s1_meta or (log_meta and (log_meta.get("cond_hits", 0) > 0 or log_meta.get("top1_hits", 0) > 0)))
        if not tv_ok and not (has_signal and float(feat["tv_eok"]) >= 5.0):
            continue

        nm = ""
        if s1_meta and s1_meta.get("name"):
            nm = str(s1_meta["name"])
        elif u_meta and u_meta.get("name"):
            nm = str(u_meta["name"])
        elif log_meta and log_meta.get("name") and not str(log_meta["name"]).isdigit():
            nm = str(log_meta["name"])
        elif api is not None and hasattr(api, "get_stock_name"):
            try:
                nm = str(api.get_stock_name(cc) or cc)
            except Exception:
                nm = cc
        else:
            nm = cc

        if not _is_valid_equity_code(cc, nm):
            continue

        scored = score_tomorrow_surge_candidate(feat, stage1_meta=s1_meta, log_meta=log_meta)
        results.append({
            "code": cc,
            "name": nm,
            "market": (s1_meta or u_meta or {}).get("market", ""),
            "inds_nm": (s1_meta or u_meta or {}).get("inds_nm", ""),
            "surge_score": scored["surge_score"],
            "tier": scored["tier"],
            "formula_score": scored["formula_score"],
            "catalyst_score": scored["catalyst_score"],
            "intraday_flow_score": scored["intraday_flow_score"],
            "overheat_warning": scored["overheat_warning"],
            "close": feat["close"],
            "day_ret_pct": feat["day_ret_pct"],
            "tv_eok": feat["tv_eok"],
            "tv_ratio": feat["tv_ratio"],
            "supply_eok": feat["supply_eok"],
            "supply_mult": feat["supply_mult"],
            "close_pos": feat["close_pos"],
            "d5_tier": feat["d5_tier"],
            "d5_score": feat["d5_score"],
            "gate_high": feat["gate_high"],
            "gijun": feat["gijun"],
            "seryek": feat["seryek"],
            "ref_stop_2_5pct": scored["ref_stop_2_5pct"],
            "in_stage1": bool(s1_meta),
            "in_cond_log": bool(log_meta and log_meta.get("cond_hits", 0) > 0),
            "cond_hits": int((log_meta or {}).get("cond_hits") or 0),
            "top5_hits": int((log_meta or {}).get("top5_hits") or 0),
            "max_rvp": float((log_meta or {}).get("max_rvp") or 0.0),
            "reasons": scored["reasons"],
        })

    results.sort(key=lambda r: (float(r["surge_score"]), float(r["tv_eok"])), reverse=True)
    picks = results[: max(1, int(top_n))]

    payload = {
        "as_of_date": tgt,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "stage1_loaded": bool(s1.get("loaded")),
        "stage1_path": str(s1.get("path") or ""),
        "regime": str(s1.get("regime") or "NORMAL"),
        "evaluated_count": len(results),
        "cond_log_codes": len(log_map),
        "stage1_codes": len(s1_by_code),
        "universe_codes": len(univ_map),
        "top_picks": picks,
        "all_ranked": results[:50],
    }
    os.makedirs(out_dir, exist_ok=True)
    date_out = os.path.join(out_dir, f"tomorrow_surge_picks_{tgt}.json")
    latest_out = os.path.join(out_dir, "tomorrow_surge_picks_latest.json")
    _atomic_write_json(date_out, payload)
    _atomic_write_json(latest_out, payload)
    logger.info(
        f"🚀 [내일의 급등유망주 스캔 완료] 기준일:{tgt} | 평가:{len(results)}종목 | "
        f"Top{len(picks)} 1위:{picks[0]['name']}({picks[0]['code']} {picks[0]['surge_score']}점) -> {date_out}"
        if picks else f"⚠️ [내일의 급등유망주 스캔] 기준일:{tgt} | 평가종목 0건"
    )
    return payload


def main(argv: Optional[List[str]] = None) -> int:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="축적 데이터·수식 기반 내일의 급등유망주 선별·검증기")
    parser.add_argument("--mode", choices=["scan", "backtest"], default="scan")
    parser.add_argument("--date", type=str, default=None, help="기준일 YYYYMMDD (기본: 오늘)")
    parser.add_argument("--top-n", type=int, default=10, help="상위 추천 종목 수(기본 10)")
    parser.add_argument("--no-api", action="store_true", help="키움 REST 호출 없이 로컬 캐시만 사용")
    args = parser.parse_args(argv)

    tgt = (args.date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
    configure_predictor_logger(target_date=tgt)

    if args.mode == "backtest":
        out_bt = os.path.join(DEFAULT_STAGE1_DIR, "tomorrow_surge_backtest_calibration.json")
        res = run_empirical_backtest(save_path=out_bt)
        print(f"OOS Backtest ({res['stock_count']} stocks, {res['stock_days']:,} stock-days):")
        for b in res["buckets"]:
            print(
                f"  {b['bucket']:18s} | n={b['n']:5d} | 평균고가:{b['avg_next_high']:+5.2f}% | "
                f"익일>=5%:{b['hit_5pct']:4.1f}% >=7%:{b['hit_7pct']:4.1f}% >=10%:{b['hit_10pct']:4.1f}%"
            )
        return 0

    res = scan_tomorrow_surge_picks(
        target_date=tgt,
        top_n=args.top_n,
        use_api=not args.no_api,
    )
    print(f"=== 내일의 급등유망주 Top {len(res['top_picks'])} (기준일: {res['as_of_date']}, 평가: {res['evaluated_count']}종목) ===")
    for i, p in enumerate(res["top_picks"], 1):
        print(
            f"  #{i:2d} [{p['tier']:12s}] {p['name']}({p['code']}) | 종합 {p['surge_score']:5.1f}점 "
            f"(수식{p['formula_score']:.0f}/재료{p['catalyst_score']:.0f}/수급{p['intraday_flow_score']:.0f}) | "
            f"종가:{p['close']:,.0f}({p['day_ret_pct']:+.2f}%) | 거래대금:{p['tv_eok']:.0f}억({p['tv_ratio']:.1f}x) | "
            f"5대선:{p['d5_tier']} | 손절(-2.5%):{p['ref_stop_2_5pct']:,} | {', '.join(p['reasons'])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
