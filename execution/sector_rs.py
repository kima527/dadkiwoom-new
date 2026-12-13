"""
sector_rs.py - Layer 1 KRX 업종지수 & 테마 상대강도(Sector RS) 계산/폴백 엔진

역할:
  1) 스윙 호라이즌 RS (ka20006 업종일봉 기준):
     RS_swing = 0.6 * (5D 업종 - 5D 지수) + 0.4 * (20D 업종 - 20D 지수) > 0
     AND RS_Ratio > EMA10(RS_Ratio)
     AND 업종지수 > EMA20(업종지수)
  2) 장중 호라이즌 RS (ka20001 / ka20005 vs 122630/233740 현물환산 수익률)
  3) 세분화 업종 미매칭 폴백 체계:
     - 1차 폴백: ka90001 테마 등락률(flu_rt) vs 지수 + 상승종목 비율(rising_stk_num / stk_num >= 0.60)
     - 2차 폴백: 유니버스 내 동일 테마/바스켓 종목군 합성 바스켓 RS
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# 지수 전체·시가총액 크기 분류 코드는 개별 종목 업종 매핑 시 제외
BROAD_MARKET_SECTOR_CODES = {
    "001", "002", "003", "004", "027", "028", "029", "030", "037", "038", "039", "040",
    "101", "102", "103", "104", "105", "106", "145", "146", "147", "148",
}


def compute_swing_sector_rs(df_sector: pd.DataFrame, df_bench: pd.DataFrame) -> Dict[str, Any]:
    """
    업종 일봉(df_sector) vs 벤치마크(KOSPI 001 / KOSDAQ 101) 일봉 스윙 RS 계산.
    조건: RS_swing > 0 AND RS_Ratio > EMA10(RS_Ratio) AND Sector_Close > EMA20(Sector_Close)
    """
    if df_sector is None or df_sector.empty or df_bench is None or df_bench.empty:
        return {"available": False, "passed": False, "rs_swing": 0.0}

    s_w = df_sector[["date", "close"]].copy()
    b_w = df_bench[["date", "close"]].copy()
    s_w["close"] = pd.to_numeric(s_w["close"], errors="coerce")
    b_w["close"] = pd.to_numeric(b_w["close"], errors="coerce")
    merged = pd.merge(s_w, b_w, on="date", suffixes=("_s", "_b")).dropna().sort_values("date").reset_index(drop=True)
    if len(merged) < 22:
        return {"available": False, "passed": False, "rs_swing": 0.0}

    cs = merged["close_s"].astype(float)
    cb = merged["close_b"].astype(float)
    if (cs <= 0).any() or (cb <= 0).any():
        return {"available": False, "passed": False, "rs_swing": 0.0}

    r5_s = (float(cs.iloc[-1]) / float(cs.iloc[-6]) - 1.0) * 100.0
    r5_b = (float(cb.iloc[-1]) / float(cb.iloc[-6]) - 1.0) * 100.0
    r20_s = (float(cs.iloc[-1]) / float(cs.iloc[-21]) - 1.0) * 100.0
    r20_b = (float(cb.iloc[-1]) / float(cb.iloc[-21]) - 1.0) * 100.0

    spread_5d = r5_s - r5_b
    spread_20d = r20_s - r20_b
    rs_swing = 0.6 * spread_5d + 0.4 * spread_20d

    rs_ratio = cs / cb
    rs_ratio_ema10 = rs_ratio.ewm(span=10, adjust=False).mean()
    sec_ema20 = cs.ewm(span=20, adjust=False).mean()

    ratio_above_ema10 = bool(float(rs_ratio.iloc[-1]) > float(rs_ratio_ema10.iloc[-1]))
    sec_above_ema20 = bool(float(cs.iloc[-1]) > float(sec_ema20.iloc[-1]))
    passed = bool((rs_swing > 0.0) and ratio_above_ema10 and sec_above_ema20)

    return {
        "available": True,
        "passed": passed,
        "source": "SECTOR_INDEX_KA20006",
        "rs_swing": round(rs_swing, 3),
        "spread_5d_pct": round(spread_5d, 3),
        "spread_20d_pct": round(spread_20d, 3),
        "rs_ratio": round(float(rs_ratio.iloc[-1]), 6),
        "rs_ratio_ema10": round(float(rs_ratio_ema10.iloc[-1]), 6),
        "ratio_above_ema10": ratio_above_ema10,
        "sec_above_ema20": sec_above_ema20,
    }


def compute_intraday_sector_rs(
    sector_flu_pct: float,
    bench_eff_pct: float,
    prev_rs_intra: Optional[float] = None,
    threshold_pct: float = 0.30,
) -> Dict[str, Any]:
    """장중 업종 RS 계산 (122630/233740 2x ETF 사용 시 호출측에서 /2.0 환산 후 전달)."""
    rs_intra = float(sector_flu_pct) - float(bench_eff_pct)
    slope_ok = True if prev_rs_intra is None else (rs_intra - float(prev_rs_intra) > 0.0)
    passed = bool((rs_intra > float(threshold_pct)) and slope_ok)
    return {
        "passed": passed,
        "rs_intra_pct": round(rs_intra, 3),
        "slope_positive": slope_ok,
    }


def evaluate_theme_fallback_rs(theme_group: Dict[str, Any], bench_eff_pct: float = 0.0) -> Dict[str, Any]:
    """1차 폴백: ka90001 테마 등락률(flu_rt) vs 지수 + 상승종목 비율(>= 60%)."""
    stk_num = max(0, int(theme_group.get("stk_num", 0) or 0))
    rising_num = max(0, int(theme_group.get("rising_stk_num", 0) or 0))
    flu_rt = float(theme_group.get("flu_rt", 0.0) or 0.0)
    rising_ratio = (rising_num / stk_num) if stk_num > 0 else 0.0
    rs_spread = flu_rt - float(bench_eff_pct)
    passed = bool((rs_spread > 0.0) and (rising_ratio >= 0.60))
    return {
        "available": stk_num > 0,
        "passed": passed,
        "source": "THEME_KA90001_FALLBACK",
        "rs_swing": round(rs_spread, 3),
        "flu_rt": round(flu_rt, 3),
        "rising_ratio": round(rising_ratio, 3),
    }


def evaluate_basket_fallback_rs(
    basket_returns: List[Tuple[float, float]],
    bench_eff_pct: float = 0.0,
) -> Dict[str, Any]:
    """2차 폴백: 유니버스 합성 바스켓 RS [(stock_ret_pct, weight_tv_eok), ...]."""
    valid = [(float(r), max(0.0, float(w))) for r, w in basket_returns if np.isfinite(r)]
    if len(valid) < 2:
        return {"available": False, "passed": False, "source": "BASKET_FALLBACK", "rs_swing": 0.0}
    w_sum = sum(w for _, w in valid)
    if w_sum > 0:
        basket_ret = sum(r * w for r, w in valid) / w_sum
    else:
        basket_ret = float(np.mean([r for r, _ in valid]))
    rs_spread = basket_ret - float(bench_eff_pct)
    return {
        "available": True,
        "passed": bool(rs_spread > 0.0),
        "source": "BASKET_FALLBACK",
        "rs_swing": round(rs_spread, 3),
        "basket_ret_pct": round(basket_ret, 3),
        "basket_count": len(valid),
    }


def build_sector_code_map(
    real_client: Any,
    target_codes: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, str]]:
    """
    ka20003(전업종지수) + ka20002(업종별주가)를 통해 종목코드 -> {inds_cd, inds_nm} 매핑 생성.
    """
    if real_client is None or not hasattr(real_client, "get_all_sector_indices_ka20003"):
        return {}
    out: Dict[str, Dict[str, str]] = {}
    targets = {str(c).zfill(6) for c in target_codes} if target_codes else None

    for root_cd, mrkt_tp in (("001", "0"), ("101", "1")):
        sectors = real_client.get_all_sector_indices_ka20003(inds_cd=root_cd)
        for sec in sectors:
            icd = str(sec.get("inds_cd", "") or "").strip()
            inm = str(sec.get("inds_nm", "") or "").strip()
            if not icd or icd in BROAD_MARKET_SECTOR_CODES:
                continue
            rows = real_client.get_sector_stocks_ka20002(mrkt_tp=mrkt_tp, inds_cd=icd, stex_tp="3")
            for row in rows:
                cc = str(row.get("code", "") or "").zfill(6)
                if not cc or cc == "000000":
                    continue
                if targets is not None and cc not in targets:
                    continue
                if cc not in out:
                    out[cc] = {"inds_cd": icd, "inds_nm": inm}
    return out


def evaluate_universe_sector_rs(
    real_client: Any,
    universe_stocks: List[Dict[str, Any]],
    theme_groups: Optional[List[Dict[str, Any]]] = None,
    base_dt: str = "",
) -> Dict[str, Any]:
    """
    유니버스 종목별 업종 RS(ka20006) 평가 + 1차(ka90001)/2차(합성 바스켓) 폴백 적용.
    """
    by_sector: Dict[str, Dict[str, Any]] = {}
    by_code: Dict[str, Dict[str, Any]] = {}

    if real_client is not None and hasattr(real_client, "get_sector_daily_chart_ka20006"):
        df_kp = real_client.get_sector_daily_chart_ka20006(inds_cd="001", base_dt=base_dt)
        df_kq = real_client.get_sector_daily_chart_ka20006(inds_cd="101", base_dt=base_dt)

        unique_sectors: Dict[str, Tuple[str, str]] = {}
        for st in universe_stocks:
            icd = str(st.get("inds_cd") or "").strip()
            inm = str(st.get("inds_nm") or "").strip()
            mkt = str(st.get("market") or "KOSPI").upper()
            if icd:
                unique_sectors[icd] = (inm, mkt)

        for icd, (inm, mkt) in unique_sectors.items():
            df_s = real_client.get_sector_daily_chart_ka20006(inds_cd=icd, base_dt=base_dt)
            df_b = df_kq if (icd.startswith("1") or mkt == "KOSDAQ") else df_kp
            rs_res = compute_swing_sector_rs(df_s, df_b)
            rs_res["inds_cd"] = icd
            rs_res["inds_nm"] = inm
            by_sector[icd] = rs_res

        for st in universe_stocks:
            cc = str(st.get("code") or "").zfill(6)
            icd = str(st.get("inds_cd") or "").strip()
            if icd and icd in by_sector and by_sector[icd].get("available"):
                by_code[cc] = dict(by_sector[icd])

    # 1차 폴백: 테마 그룹(ka90001) RS
    theme_rs_list = []
    for tg in (theme_groups or []):
        t_rs = evaluate_theme_fallback_rs(tg, bench_eff_pct=0.0)
        t_rs["thema_grp_cd"] = tg.get("thema_grp_cd", "")
        t_rs["thema_nm"] = tg.get("thema_nm", "")
        theme_rs_list.append(t_rs)

    passed_sectors = [
        {"inds_cd": k, "inds_nm": v.get("inds_nm", ""), "rs_swing": v.get("rs_swing", 0.0)}
        for k, v in by_sector.items()
        if v.get("passed")
    ]
    passed_sectors.sort(key=lambda x: float(x.get("rs_swing", 0.0)), reverse=True)
    return {
        "by_sector": by_sector,
        "by_code": by_code,
        "passed_sectors": passed_sectors,
        "theme_fallback_rs": theme_rs_list,
    }
