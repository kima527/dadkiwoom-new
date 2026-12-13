"""
screen_early_uptrend_30m.py - 초입 반등주(TEMA60-120 GC + 급등관문고가선 + 기준선 변곡 전) & 30분봉 수급/정배열 스캐너
====================================================================================================
[선별 파이프라인]
1. 대상 풀: execution/daily_5lines_universe.json (선택 옵션: --min-rank, --max-rank, --max-mcap-eok)
2. 일봉 1차 조건 (현대모비스형 초입 패턴):
   - 최근 N봉(기본 10봉) 이내 TEMA60 - TEMA120 골든크로스 (CrossUp)
   - 최근 10봉 중 급등관문고가선(theme_gate_high) 종가 상단 돌파 3봉 이상
   - 최근 10봉 내 일봉 기준선(theme_gijun) 하방 변곡(diff < 0) 미발생
3. Layer 1 컨텍스트:
   - 업종지수 RS(ka20006) 통과 여부 및 Stage 1 테마 점수 병기
4. 30분 / 60분봉 타점 및 수급 체크:
   - 6이평 완전 정배열(5>10>20>40>60>120) + 이격((m20/m120-1)*100 <= 5%) 첫 전환
   - 30분봉 수급 폭발 양봉:
     수급 = (H+L+O+C)/4 * V / 1e8 >= 20, O < C, (C - O) > (H - C) * 1.2,
     수급 >= (수급(1) + 수급(2)) / 2 * 3
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")
MOVING_AVERAGE_TRAID = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")

for _p in (PROJECT_ROOT, CURRENT_DIR, MOVING_AVERAGE_TRAID, REAL_TRADING_PATH):
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from execution.indicators import (  # noqa: E402
    calculate_tema,
    calculate_theme_gate_high,
    calculate_theme_gijun_line,
)

DEFAULT_UNIVERSE_PATH = os.path.join(CURRENT_DIR, "daily_5lines_universe.json")
DEFAULT_CACHE_DIR = os.path.join(PROJECT_ROOT, ".tmp", "backtest_100_cache")
DEFAULT_OUT_PATH = os.path.join(PROJECT_ROOT, ".tmp", "early_uptrend_30m_screen.json")


def evaluate_daily_early_uptrend(
    df_daily: pd.DataFrame,
    gc_lookback: int = 10,
    min_above_gh_bars: int = 3,
) -> Dict[str, Any]:
    """일봉 기준 TEMA60-120 GC + 급등관문고가선 돌파 3봉+ + 기준선 하방변곡 전 여부를 판정합니다."""
    if df_daily is None or df_daily.empty or len(df_daily) < 130:
        return {"passed": False, "reason": "일봉 130봉 미만"}

    df = df_daily.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    close = pd.to_numeric(df["close"], errors="coerce").ffill()

    t60 = calculate_tema(close, 60)
    t120 = calculate_tema(close, 120)
    gc_60_120 = (t60.shift(1) <= t120.shift(1)) & (t60 > t120)

    df_gh = calculate_theme_gate_high(df, p1=5, p2=20)
    df_gj = calculate_theme_gijun_line(df_gh, p_fast=5, p_mid=20, p_slow=60)

    gh = pd.to_numeric(df_gj["theme_gate_high"], errors="coerce")
    gj = pd.to_numeric(df_gj["theme_gijun"], errors="coerce")

    above_gh = (close > gh) & (gh > 0)
    streak_gh = 0
    for val in reversed(above_gh.tolist()):
        if val:
            streak_gh += 1
        else:
            break
    cnt_above_gh = int(above_gh.tail(gc_lookback).sum())

    gc_recent = gc_60_120.tail(gc_lookback)
    has_gc = bool(gc_recent.any())
    gc_bars_ago: Optional[int] = None
    if has_gc:
        idxs = [i for i, v in enumerate(gc_recent.tolist()) if v]
        gc_bars_ago = (len(gc_recent) - 1) - idxs[-1]

    has_gj_down = bool((gj.diff().tail(gc_lookback) < -1e-6).any())
    last_c = float(close.iloc[-1])
    last_gh = float(gh.iloc[-1]) if pd.notna(gh.iloc[-1]) else 0.0
    last_gj = float(gj.iloc[-1]) if pd.notna(gj.iloc[-1]) else 0.0
    mom20 = ((last_c / float(close.iloc[-21]) - 1.0) * 100.0) if len(close) >= 21 else 0.0

    passed = bool(has_gc and (cnt_above_gh >= int(min_above_gh_bars)) and (not has_gj_down))
    return {
        "passed": passed,
        "close": round(last_c, 2),
        "gate_high": round(last_gh, 2),
        "gijun": round(last_gj, 2),
        "has_gc_10d": has_gc,
        "gc_bars_ago": gc_bars_ago,
        "cnt_above_gh_10d": cnt_above_gh,
        "streak_gh": streak_gh,
        "has_gj_down_10d": has_gj_down,
        "mom20_pct": round(mom20, 2),
    }


def evaluate_intraday_alignment_and_inflow(
    df_tf: pd.DataFrame,
    min_inflow_eok: float = 20.0,
    inflow_mult: float = 3.0,
    max_disp_pct: float = 5.0,
    recent_bars: int = 5,
) -> Dict[str, Any]:
    """30분/60분봉 6이평 정배열(+이격<=5%) 첫 전환 및 수급 폭발 양봉 여부를 판정합니다."""
    if df_tf is None or df_tf.empty or len(df_tf) < 122:
        return {"ok": False, "reason": f"봉수 부족({len(df_tf) if df_tf is not None else 0})"}

    o = pd.to_numeric(df_tf["open"], errors="coerce").ffill()
    h = pd.to_numeric(df_tf["high"], errors="coerce").ffill()
    l = pd.to_numeric(df_tf["low"], errors="coerce").ffill()
    c = pd.to_numeric(df_tf["close"], errors="coerce").ffill()
    v = pd.to_numeric(df_tf["volume"], errors="coerce").fillna(0.0)

    m5, m10, m20, m40, m60, m120 = (c.rolling(n).mean() for n in (5, 10, 20, 40, 60, 120))
    aligned = (m5 > m10) & (m10 > m20) & (m20 > m40) & (m40 > m60) & (m60 > m120)
    disp = (m20 / m120 - 1.0) * 100.0
    disp_ok = disp <= float(max_disp_pct)
    cond = aligned & disp_ok

    sig1 = aligned & (~aligned.shift(1, fill_value=False).astype(bool)) & disp_ok
    sig2 = cond & (~cond.shift(1, fill_value=False).astype(bool))

    inflow = (h + l + o + c) / 4.0 * v / 1e8
    prev_avg_inflow = (inflow.shift(1) + inflow.shift(2)) / 2.0
    inflow_cond = (
        (inflow >= float(min_inflow_eok))
        & (o < c)
        & ((c - o) > (h - c) * 1.2)
        & (inflow >= prev_avg_inflow * float(inflow_mult))
    ).fillna(False)

    return {
        "ok": True,
        "aligned_now": bool(aligned.iloc[-1]),
        "disp_pct": round(float(disp.iloc[-1]), 2) if pd.notna(disp.iloc[-1]) else None,
        "disp_ok": bool(disp_ok.iloc[-1]),
        "sig1_now": bool(sig1.iloc[-1]),
        "sig2_now": bool(sig2.iloc[-1]),
        "sig1_recent": bool(sig1.tail(recent_bars).any()),
        "sig2_recent": bool(sig2.tail(recent_bars).any()),
        "inflow_eok_now": round(float(inflow.iloc[-1]), 2),
        "inflow_surge_now": bool(inflow_cond.iloc[-1]),
        "inflow_surge_recent30": int(inflow_cond.tail(30).sum()),
    }


def _load_real_adapter():
    cfg_path = os.path.join(REAL_TRADING_PATH, "config.py")
    if os.path.exists(cfg_path) and "config" not in sys.modules:
        spec = importlib.util.spec_from_file_location("config", cfg_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["config"] = mod
        spec.loader.exec_module(mod)
    from real_api_adapter import RealAPIAdapter  # noqa: E402
    return RealAPIAdapter()


def run_screen(
    universe_path: str = DEFAULT_UNIVERSE_PATH,
    cache_dir: str = DEFAULT_CACHE_DIR,
    out_path: str = DEFAULT_OUT_PATH,
    min_rank: int = 1,
    max_rank: int = 100,
    max_mcap_eok: Optional[float] = None,
    gc_lookback: int = 10,
    min_above_gh_bars: int = 3,
    check_intraday: bool = True,
) -> Dict[str, Any]:
    with open(universe_path, "r", encoding="utf-8") as fp:
        uni_data = json.load(fp)
    stocks = [
        s for s in (uni_data.get("stocks") or [])
        if int(min_rank) <= int(s.get("rank", 0) or 0) <= int(max_rank)
    ]

    api = _load_real_adapter()
    rc = getattr(api, "real_client", None)

    rs_by_code: Dict[str, Any] = {}
    if rc is not None:
        try:
            from execution.sector_rs import evaluate_universe_sector_rs
            rs_by_code = evaluate_universe_sector_rs(rc, stocks).get("by_code", {})
        except Exception:
            rs_by_code = {}

    results: List[Dict[str, Any]] = []
    for s in stocks:
        cc = str(s.get("code") or "").zfill(6)
        df_d = pd.DataFrame()
        cache_p = os.path.join(cache_dir, f"{cc}_daily.csv")
        if os.path.exists(cache_p):
            try:
                tmp_df = pd.read_csv(cache_p, dtype={"date": str})
                if len(tmp_df) >= 130:
                    df_d = tmp_df
            except Exception:
                df_d = pd.DataFrame()
        if df_d.empty:
            df_d = api.get_daily_candles(cc)
            time.sleep(0.18)

        d_res = evaluate_daily_early_uptrend(df_d, gc_lookback=gc_lookback, min_above_gh_bars=min_above_gh_bars)
        if not d_res.get("passed"):
            continue

        mcap_eok: Optional[float] = None
        if max_mcap_eok is not None and hasattr(api, "get_market_cap"):
            raw_mc = float(api.get_market_cap(cc) or 0.0)
            mcap_eok = round(raw_mc / 1e8, 1) if raw_mc > 0 else None
            time.sleep(0.15)
            if mcap_eok is not None and mcap_eok > float(max_mcap_eok):
                continue

        tf30 = {}
        tf60 = {}
        if check_intraday:
            df_30m = api.get_30m_candles(cc)
            time.sleep(0.18)
            df_60m = api.get_60m_candles(cc, limit=200)
            time.sleep(0.18)
            tf30 = evaluate_intraday_alignment_and_inflow(df_30m)
            tf60 = evaluate_intraday_alignment_and_inflow(df_60m)

        rs_info = rs_by_code.get(cc) or {}
        results.append({
            "rank": s.get("rank"),
            "code": cc,
            "name": s.get("name", cc),
            "market": s.get("market", ""),
            "inds_cd": s.get("inds_cd", ""),
            "inds_nm": s.get("inds_nm", ""),
            "mcap_eok": mcap_eok,
            "rs_passed": bool(rs_info.get("passed", False)),
            "rs_swing": round(float(rs_info.get("rs_swing", 0.0) or 0.0), 2),
            "daily": d_res,
            "tf30": tf30,
            "tf60": tf60,
        })

    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "params": {
            "min_rank": min_rank,
            "max_rank": max_rank,
            "max_mcap_eok": max_mcap_eok,
            "gc_lookback": gc_lookback,
            "min_above_gh_bars": min_above_gh_bars,
        },
        "matched_count": len(results),
        "matches": results,
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="초입 반등주 & 30분봉 수급/정배열 스캐너")
    parser.add_argument("--universe-path", default=DEFAULT_UNIVERSE_PATH)
    parser.add_argument("--out", default=DEFAULT_OUT_PATH)
    parser.add_argument("--min-rank", type=int, default=1)
    parser.add_argument("--max-rank", type=int, default=100)
    parser.add_argument("--max-mcap-eok", type=float, default=None, help="시총 상한(억원). 예: 50000 = 5조 미만")
    parser.add_argument("--exclude-large-cap", action="store_true", help="대형주 제외(시총 5조원 미만만 유지)")
    parser.add_argument("--gc-lookback", type=int, default=10)
    parser.add_argument("--min-above-gh-bars", type=int, default=3)
    parser.add_argument("--no-intraday", action="store_true")
    args = parser.parse_args()

    max_mc = 50000.0 if (args.exclude_large_cap and args.max_mcap_eok is None) else args.max_mcap_eok
    res = run_screen(
        universe_path=args.universe_path,
        out_path=args.out,
        min_rank=args.min_rank,
        max_rank=args.max_rank,
        max_mcap_eok=max_mc,
        gc_lookback=args.gc_lookback,
        min_above_gh_bars=args.min_above_gh_bars,
        check_intraday=not args.no_intraday,
    )
    print(f"=== 스캔 완료: {res['matched_count']}종목 ({args.out}) ===")
    for m in res["matches"]:
        d = m["daily"]
        t30 = m.get("tf30") or {}
        mc_str = f"{m['mcap_eok']:,.0f}억" if m.get("mcap_eok") else "-"
        print(
            f"  #{m['rank']:>2} {m['name']}({m['code']}) | 시총:{mc_str} | "
            f"GC:{d['gc_bars_ago']}봉전 | 고가선상단:{d['cnt_above_gh_10d']}봉 | "
            f"업종RS:{'PASS' if m['rs_passed'] else 'FAIL'}({m['rs_swing']:+.2f}) | "
            f"30m이격:{t30.get('disp_pct')}% 30m수급돌파(30봉):{t30.get('inflow_surge_recent30')}회"
        )


if __name__ == "__main__":
    main()
