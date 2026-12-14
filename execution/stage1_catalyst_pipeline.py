"""
stage1_catalyst_pipeline.py - Stage 1 (16:00 ~ 익일 08:20) 장후 시간외·DART 공시·미국장 테마 파이프라인.

역할:
  1) 시간외 단일가(ka10098 + ka10087) 상승률 +3%+ & 유동성(일평균 50억+ & 시간외 15억+) 스캔
  2) DART(todayRSS.xml + KRX KIND 옵션 B, OPENDART_API_KEY 있으면 옵션 A) 공시 호재/악재 VETO 수집
  3) 간밤 미국 6대 주도 섹터(반도체/AI/바이오/전력기기/방산/원전) -> KRX 테마(ka90001/ka90002) 매핑
  4) 일봉 5대선(급등관문고가선 시원한 돌파 + 기준선/세력선 돌파·임박 준비) 우선순위 가산
  5) .tmp/stage1_overnight_catalyst_{YYYYMMDD}.json 원자적 저장 (daily5 격리·ETF/SPAC 제외 포함)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")

for _p in (PROJECT_ROOT, CURRENT_DIR, REAL_TRADING_PATH):
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from execution.dart_disclosure_scanner import DartDisclosureScanner
from execution.indicators import evaluate_daily_5lines_priority
from execution.overnight_market_radar import (
    KRX_THEME_KEYWORDS_BY_SECTOR,
    fetch_overnight_us_sectors,
    get_overnight_market_radar,
    score_theme_100pt,
)
from execution.refresh_daily_universe import is_excluded_instrument, normalize_code
from execution.sector_rs import evaluate_theme_fallback_rs, evaluate_universe_sector_rs

try:
    from kiwoom_client import KiwoomRealClient, is_global_rest_quiet_window
except Exception:
    KiwoomRealClient = None
    is_global_rest_quiet_window = lambda dt=None: False

try:
    from kiwoom_client import KiwoomRealClient, is_global_rest_quiet_window
except Exception:
    KiwoomRealClient = None
    is_global_rest_quiet_window = lambda dt=None: False

logger = logging.getLogger("Stage1Catalyst")


def _daily_rows_to_df(rows: Any) -> Optional[pd.DataFrame]:
    if isinstance(rows, pd.DataFrame):
        return rows
    if not rows or not isinstance(rows, list):
        return None
    norm = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        dt_v = str(r.get("date") or r.get("dt") or r.get("time") or "").replace("-", "").replace("/", "").strip()[:8]
        c_v = abs(float(r.get("close") or r.get("cur_prc") or 0.0))
        if c_v <= 0:
            continue
        norm.append({
            "date": dt_v,
            "open": abs(float(r.get("open") or c_v)),
            "high": abs(float(r.get("high") or c_v)),
            "low": abs(float(r.get("low") or c_v)),
            "close": c_v,
            "volume": abs(float(r.get("volume") or r.get("trde_qty") or 0.0)),
            **({"trde_prica": abs(float(r["trde_prica"]))} if r.get("trde_prica") is not None else {}),
        })
    return pd.DataFrame(norm) if norm else None


def _load_ka10099_master_map(real_client: Any) -> Dict[str, Dict[str, Any]]:
    """ka10099로 코스피/코스닥 전종목(약 2,500+) 메타데이터를 로드해 DART 기업명 매핑 누락을 제거."""
    out: Dict[str, Dict[str, Any]] = {}
    stock_api = getattr(real_client, "stock_info_api", None)
    if stock_api is None or not hasattr(stock_api, "stock_information_list_request_ka10099"):
        return out
    for mkt_tp, mkt_lbl in (("0", "KOSPI"), ("10", "KOSDAQ")):
        try:
            res = stock_api.stock_information_list_request_ka10099(market_type=mkt_tp)
            for item in (res or {}).get("list") or []:
                cc = normalize_code(item.get("code", ""))
                nm = str(item.get("name") or "").strip()
                if not cc or not nm:
                    continue
                is_bad, _ = is_excluded_instrument(cc, nm)
                if is_bad:
                    continue
                out[cc] = {
                    "code": cc,
                    "name": nm,
                    "market": mkt_lbl,
                    "nxt_enabled": str(item.get("nxtEnable", "")).strip().upper() == "Y",
                }
        except Exception as exc:
            logger.debug(f"ka10099 마스터 조회 예외({mkt_tp}): {exc}")
    return out


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_daily5_excluded(
    state_path: Optional[str] = None,
    plan_path: Optional[str] = None,
    target_date: Optional[str] = None,
) -> Set[str]:
    sp = state_path or os.path.join(CURRENT_DIR, "daily_5lines_state.json")
    pp = plan_path or os.path.join(CURRENT_DIR, "daily_5lines_plan.json")
    today_s = target_date or datetime.now().strftime("%Y%m%d")
    excluded: Set[str] = set()
    if os.path.exists(sp):
        try:
            with open(sp, "r", encoding="utf-8") as fp:
                st = json.load(fp)
            for bk in ("bucket_a", "bucket_b"):
                for pos in ((st or {}).get(bk) or {}).get("positions") or []:
                    cc = normalize_code((pos or {}).get("code", ""))
                    if cc:
                        excluded.add(cc)
        except Exception:
            pass
    if os.path.exists(pp):
        try:
            with open(pp, "r", encoding="utf-8") as fp:
                plan = json.load(fp)
            if isinstance(plan, dict):
                open_done = bool(plan.get("open_exec_done", False))
                open_date = str(plan.get("open_exec_date") or "").strip()
                if (not open_done) or (not open_date) or (open_date >= today_s):
                    for item in plan.get("planned_buys") or []:
                        cc = normalize_code((item or {}).get("code", ""))
                        if cc:
                            excluded.add(cc)
        except Exception:
            pass
    return excluded


def load_universe_lookup(universe_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """daily_5lines_universe.json에서 {code: {name, market, avg20_tv_eok}} 및 name->code 맵 로드."""
    up = universe_path or os.path.join(CURRENT_DIR, "daily_5lines_universe.json")
    by_code: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(up):
        try:
            with open(up, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            for row in (data or {}).get("stocks") or []:
                cc = normalize_code((row or {}).get("code", ""))
                if not cc:
                    continue
                by_code[cc] = {
                    "code": cc,
                    "name": str((row or {}).get("name") or cc).strip(),
                    "market": str((row or {}).get("market") or "").strip(),
                    "inds_cd": str((row or {}).get("inds_cd") or "").strip(),
                    "inds_nm": str((row or {}).get("inds_nm") or "").strip(),
                    "avg20_tv_eok": float((row or {}).get("avg_tv_eok") or (row or {}).get("avg20_tv_eok") or 0.0),
                }
        except Exception:
            pass
    return by_code


def _extract_avg20_tv_eok(df_daily: Any) -> float:
    if df_daily is None or len(df_daily) < 5:
        return 0.0
    try:
        tail = df_daily.tail(20)
        if "trde_prica" in tail.columns:
            return float(tail["trde_prica"].astype(float).abs().mean() / 100.0)
        if "close" in tail.columns and "volume" in tail.columns:
            tv = tail["close"].astype(float).abs() * tail["volume"].astype(float).abs()
            return float(tv.mean() / 1e8)
    except Exception:
        pass
    return 0.0


def run_stage1_pipeline(
    target_date: Optional[str] = None,
    phase: str = "evening",
    real_client: Optional[Any] = None,
    api_adapter: Optional[Any] = None,
    dart_scanner: Optional[DartDisclosureScanner] = None,
    output_dir: Optional[str] = None,
    use_overnight_fetch: bool = True,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Stage 1 장후 시간외 + 공시 + 미국장 섹터/KRX 테마 + 일봉 5대선 우선순위 파이프라인 실행.
    """
    now = now_dt or datetime.now()
    tgt_dt = (target_date or now.strftime("%Y%m%d")).replace("-", "")[:8]
    out_dir = output_dir or os.path.join(PROJECT_ROOT, ".tmp")
    out_path = os.path.join(out_dir, f"stage1_overnight_catalyst_{tgt_dt}.json")

    universe_by_code = load_universe_lookup()
    excluded_daily5 = load_daily5_excluded(target_date=tgt_dt)

    if real_client is None and KiwoomRealClient is not None and not is_global_rest_quiet_window(now):
        try:
            real_client = KiwoomRealClient()
        except Exception as exc:
            logger.warning(f"KiwoomRealClient 초기화 생략(오프라인/모의 모드): {exc}")
            real_client = None

    master_by_code = _load_ka10099_master_map(real_client) if real_client is not None else {}
    for cc, meta in master_by_code.items():
        cur_u = universe_by_code.get(cc)
        if cur_u is None:
            universe_by_code[cc] = {**meta, "avg20_tv_eok": 0.0}
        else:
            cur_u.setdefault("market", meta.get("market", ""))
            cur_u["nxt_enabled"] = meta.get("nxt_enabled", False)
    name_to_code = {meta["name"]: cc for cc, meta in universe_by_code.items() if meta.get("name")}

    # 1) DART / KRX KIND 공시 스캔
    scanner = dart_scanner
    if scanner is None:
        scanner = DartDisclosureScanner(name_to_code=name_to_code)
    else:
        scanner.update_name_map(name_to_code)
    dart_res = scanner.scan(target_date=now.strftime("%Y%m%d"))
    veto_codes: Dict[str, str] = dict(dart_res.get("veto_codes") or {})
    dart_by_code: Dict[str, Dict[str, Any]] = dict(dart_res.get("by_code") or {})

    # 2) 미국장 레짐 & 6대 섹터 프록시 수집
    if use_overnight_fetch:
        radar = get_overnight_market_radar(force_refresh=True)
        us_sectors = fetch_overnight_us_sectors()
    else:
        radar = {"overall_regime": "NORMAL_BULL", "kospi_fut": {"flu_pct": 0.0}, "kosdaq_fut": {"flu_pct": 0.0}}
        us_sectors = {}

    active_us_sectors = [sec for sec, info in us_sectors.items() if info.get("active")]

    # 3) KRX 테마 동적 매핑 (ka90001 / ka90002) + 100점 스코어링 (US 45% + KRX 40% + 정책 +15 - Trap -25)
    expected_themes: List[Dict[str, Any]] = []
    theme_stock_bonus: Dict[str, Dict[str, Any]] = {}
    groups: List[Dict[str, Any]] = []
    if real_client is not None and hasattr(real_client, "get_theme_groups_ka90001") and not is_global_rest_quiet_window(now):
        groups = real_client.get_theme_groups_ka90001(qry_tp="0", date_tp="1", flu_pl_amt_tp="3", stex_tp="3")
        for g in groups:
            t_name = str(g.get("thema_nm") or "")
            matched_sectors = [
                sec for sec, kws in KRX_THEME_KEYWORDS_BY_SECTOR.items()
                if any(kw in t_name for kw in kws)
            ]
            active_matched = [sec for sec in matched_sectors if sec in active_us_sectors]
            flu_rt_g = float(g.get("flu_rt", 0.0) or 0.0)
            if not active_matched and flu_rt_g < 1.5 and not matched_sectors:
                continue
            stk_n = max(0, int(g.get("stk_num", 0) or 0))
            ris_n = max(0, int(g.get("rising_stk_num", 0) or 0))
            rising_ratio = (ris_n / stk_n) if stk_n > 0 else None
            theme_rs_fb = evaluate_theme_fallback_rs(g, bench_eff_pct=0.0)

            comp = real_client.get_theme_components_ka90002(g["thema_grp_cd"], stex_tp="3", date_tp="1")
            comps = sorted(comp.get("stocks") or [], key=lambda x: float(x.get("est_tv_eok", 0.0)), reverse=True)
            leader_codes = []
            top_score_in_grp = 0.0
            for rank_i, st in enumerate(comps[:3], start=1):
                sc = st["code"]
                is_bad, _ = is_excluded_instrument(sc, st.get("name", ""))
                if is_bad or sc in excluded_daily5:
                    continue
                leader_codes.append(sc)
                role = "LEADER" if rank_i == 1 else "SECOND" if rank_i == 2 else "CANDIDATE"
                scored = score_theme_100pt(
                    matched_sectors=matched_sectors,
                    us_sectors=us_sectors,
                    krx_flu_rt=flu_rt_g,
                    rank_in_theme=rank_i,
                    rising_ratio=rising_ratio,
                )
                bonus = float(scored["theme_score"])
                top_score_in_grp = max(top_score_in_grp, bonus)
                cur_meta = theme_stock_bonus.get(sc)
                if cur_meta is None or bonus > cur_meta["theme_score"]:
                    theme_stock_bonus[sc] = {
                        "name": st.get("name", sc),
                        "krx_theme_nm": t_name,
                        "us_sectors": matched_sectors,
                        "active_us_sectors": active_matched,
                        "role": role,
                        "theme_score": bonus,
                        "theme_tier": scored["tier"],
                        "theme_score_detail": scored,
                        "theme_fallback_rs": theme_rs_fb,
                        "cur_prc": float(st.get("cur_prc") or 0.0),
                    }
            if leader_codes:
                expected_themes.append({
                    "krx_theme_cd": g["thema_grp_cd"],
                    "krx_theme_nm": t_name,
                    "us_sectors": matched_sectors,
                    "active_us_sectors": active_matched,
                    "flu_rt": flu_rt_g,
                    "rising_ratio": round(rising_ratio, 3) if rising_ratio is not None else None,
                    "theme_rs_passed": bool(theme_rs_fb.get("passed")),
                    "theme_score": round(top_score_in_grp, 2),
                    "leader_codes": leader_codes,
                })
        expected_themes.sort(key=lambda x: float(x.get("theme_score", 0.0)), reverse=True)

    # 3.5) 업종지수 RS (ka20006 + 1/2차 폴백) 평가
    sector_rs_eval: Dict[str, Any] = {"by_sector": {}, "by_code": {}, "passed_sectors": [], "theme_fallback_rs": []}
    if real_client is not None and not is_global_rest_quiet_window(now):
        try:
            u_list = [{"code": c, **meta} for c, meta in universe_by_code.items() if meta.get("inds_cd")]
            if u_list or groups:
                sector_rs_eval = evaluate_universe_sector_rs(
                    real_client, u_list, theme_groups=groups, base_dt=tgt_dt
                )
        except Exception as exc:
            logger.debug(f"업종지수 RS 평가 예외: {exc}")

    # 4) 시간외 단일가 (ka10098 + ka10087) 스캔 + 18:10+ 이후 공백 시 NXT 애프터 vs KRX 15:30 괴리 폴백
    ah_by_code: Dict[str, Dict[str, Any]] = {}
    ah_mode = "KRX_10098"
    if real_client is not None and hasattr(real_client, "get_after_market_ranking_ka10098") and not is_global_rest_quiet_window(now):
        seen_ah: Set[str] = set()
        for mrkt in ("001", "101"):
            rows = real_client.get_after_market_ranking_ka10098(mrkt_tp=mrkt, sort_base="1", stk_cnd="16", trde_prica="30")
            for r in rows:
                cc = r["code"]
                if cc in seen_ah or cc in excluded_daily5:
                    continue
                seen_ah.add(cc)
                is_bad, _ = is_excluded_instrument(cc, r.get("name", ""))
                if is_bad or float(r.get("flu_rt", 0.0) or 0.0) < 3.0:
                    continue
                detail = real_client.get_after_hours_single_price_ka10087(cc)
                ah_tv_eok = float(detail.get("ah_tv_eok", 0.0) or 0.0)
                avg20_eok = float((universe_by_code.get(cc) or {}).get("avg20_tv_eok", 0.0) or 0.0)
                if ah_tv_eok < 15.0:
                    continue
                if avg20_eok > 0 and avg20_eok < 50.0:
                    continue
                flu_rt = float(detail.get("flu_rt") or r.get("flu_rt") or 0.0)
                if flu_rt < 3.0:
                    continue
                ah_by_code[cc] = {
                    "code": cc,
                    "name": r.get("name") or (universe_by_code.get(cc) or {}).get("name") or cc,
                    "market": "KOSPI" if mrkt == "001" else "KOSDAQ",
                    "cur_prc": float(detail.get("cur_prc") or r.get("cur_prc") or 0.0),
                    "flu_rt": round(flu_rt, 2),
                    "ah_tv_eok": round(ah_tv_eok, 2),
                    "is_limit_up": bool(detail.get("is_limit_up", False)),
                    "fake_bid_flag": bool(detail.get("fake_bid_flag", False)),
                    "source": "KA10098_10087",
                }

        # 18:10 이후 ka10098 미반환 시 NXT(stex_tp="2") vs KRX(stex_tp="1") 애프터 괴리(+3%↑) 교차 보완
        if not ah_by_code and hasattr(real_client, "rank_api"):
            try:
                ah_mode = "NXT_DELTA_FALLBACK"
                k_krx = real_client.rank_api.top_day_over_day_change_rate_request_ka10027(
                    mrkt_tp="000", sort_tp="1", trde_qty_cnd="0000", stk_cnd="16", crd_cnd="0",
                    updown_incls="1", pric_cnd="8", trde_prica_cnd="0", stex_tp="1",
                )
                k_nxt = real_client.rank_api.top_day_over_day_change_rate_request_ka10027(
                    mrkt_tp="000", sort_tp="1", trde_qty_cnd="0000", stk_cnd="16", crd_cnd="0",
                    updown_incls="1", pric_cnd="8", trde_prica_cnd="0", stex_tp="2",
                )
                krx_flu = {
                    normalize_code(r.get("stk_cd", "")): float(str(r.get("flu_rt", "0")).replace("+", "") or 0.0)
                    for r in ((k_krx or {}).get("pred_pre_flu_rt_upper") or [])
                    if normalize_code(r.get("stk_cd", ""))
                }
                for r in ((k_nxt or {}).get("pred_pre_flu_rt_upper") or []):
                    cc = normalize_code(r.get("stk_cd", ""))
                    if not cc or cc in excluded_daily5:
                        continue
                    nm = str(r.get("stk_nm", "") or cc).strip()
                    is_bad, _ = is_excluded_instrument(cc, nm)
                    if is_bad:
                        continue
                    nxt_flu = float(str(r.get("flu_rt", "0")).replace("+", "") or 0.0)
                    base_flu = krx_flu.get(cc)
                    if base_flu is None:
                        continue
                    after_delta = nxt_flu - base_flu
                    cur_p = abs(float(str(r.get("cur_prc", "0")).replace("+", "").replace(",", "") or 0.0))
                    qty = abs(int(float(str(r.get("now_trde_qty", "0")).replace(",", "") or 0)))
                    tv_eok = (cur_p * qty) / 1e8
                    if after_delta >= 3.0 and tv_eok >= 50.0:
                        ah_by_code[cc] = {
                            "code": cc,
                            "name": nm,
                            "market": (universe_by_code.get(cc) or {}).get("market") or "",
                            "cur_prc": cur_p,
                            "flu_rt": round(after_delta, 2),
                            "ah_tv_eok": round(tv_eok, 2),
                            "is_limit_up": nxt_flu >= 29.0,
                            "fake_bid_flag": False,
                            "source": "NXT_VS_KRX_DELTA",
                        }
            except Exception as exc:
                logger.debug(f"NXT 애프터 폴백 조회 예외: {exc}")

    # 5) 전체 후보 풀 병합 + 일봉 5대선(급등관문고가선 돌파 + 기준선·세력선 돌파/준비) 우선 채점
    all_codes = sorted(set(ah_by_code) | set(dart_by_code) | set(theme_stock_bonus))
    adapter = api_adapter

    candidates: List[Dict[str, Any]] = []
    for cc in all_codes:
        if cc in excluded_daily5:
            continue
        ah = ah_by_code.get(cc)
        df_info = dart_by_code.get(cc)
        tm = theme_stock_bonus.get(cc)
        nm = (
            (ah or {}).get("name")
            or (df_info or {}).get("name")
            or (tm or {}).get("name")
            or (universe_by_code.get(cc) or {}).get("name")
            or cc
        )
        is_bad, _ = is_excluded_instrument(cc, nm)
        if is_bad:
            continue

        if cc in veto_codes or (df_info and df_info.get("hard_veto")):
            continue

        df_daily = None
        if adapter is not None and hasattr(adapter, "get_daily_candles"):
            try:
                df_daily = adapter.get_daily_candles(cc)
            except Exception:
                df_daily = None
        elif real_client is not None and hasattr(real_client, "get_daily_candles") and not is_global_rest_quiet_window(now):
            try:
                df_daily = _daily_rows_to_df(real_client.get_daily_candles(cc, last_n_days=200))
            except Exception:
                df_daily = None

        cur_px = float((ah or {}).get("cur_prc") or (tm or {}).get("cur_prc") or 0.0)
        if cur_px <= 0 and df_daily is not None and not df_daily.empty and "close" in df_daily.columns:
            try:
                cur_px = abs(float(df_daily["close"].iloc[-1]))
            except Exception:
                cur_px = 0.0
        d5 = evaluate_daily_5lines_priority(df_daily, current_price=cur_px if cur_px > 0 else None, as_of_date=tgt_dt)
        avg20_eok = float((universe_by_code.get(cc) or {}).get("avg20_tv_eok") or _extract_avg20_tv_eok(df_daily) or 0.0)

        # 시간외(35%) + DART 공시(35%) + 미국/KRX 테마(30%) + 일봉 5대선 우선 가산점(최대 +18점)
        ah_score = 0.0
        if ah:
            ah_score = min(100.0, 40.0 + ah["flu_rt"] * 4.5 + min(30.0, ah["ah_tv_eok"] * 0.4))
            if ah.get("fake_bid_flag"):
                ah_score = max(0.0, ah_score - 20.0)
        dart_score = float((df_info or {}).get("dart_score", 0.0) or 0.0)
        theme_score = float((tm or {}).get("theme_score", 0.0) or 0.0)

        base_s1 = 0.35 * ah_score + 0.35 * dart_score + 0.30 * theme_score
        # 일봉 급등관문고가선 시원한 통과 + 기준선/세력선 통과·준비 우선 가산
        d5_bonus = 0.0
        if d5["tier"] == "S_TRIPLE_BREAK":
            d5_bonus = 18.0
        elif d5["tier"] == "A_GATE_AND_PREP":
            d5_bonus = 13.0
        elif d5["tier"] == "B_GATE_HIGH_ONLY":
            d5_bonus = 7.0
        elif d5["tier"] == "C_PARTIAL":
            d5_bonus = 3.0

        multi_bonus = 8.0 if (ah and (df_info or tm)) else 0.0
        sec_rs = (sector_rs_eval.get("by_code") or {}).get(cc)
        if not sec_rs and tm and tm.get("theme_fallback_rs"):
            sec_rs = tm.get("theme_fallback_rs")
        sec_rs_bonus = 6.0 if (sec_rs and sec_rs.get("passed")) else (-5.0 if (sec_rs and sec_rs.get("available") and not sec_rs.get("passed")) else 0.0)
        s1_score = round(max(0.0, min(100.0, base_s1 + d5_bonus + multi_bonus + sec_rs_bonus)), 2)
        tier = "TIER_1" if (s1_score >= 55.0 or (d5["tier"] in ("S_TRIPLE_BREAK", "A_GATE_AND_PREP") and s1_score >= 42.0)) else "WATCH"

        u_meta = universe_by_code.get(cc) or {}
        candidates.append({
            "code": cc,
            "name": nm,
            "market": (ah or {}).get("market") or u_meta.get("market") or "",
            "inds_cd": u_meta.get("inds_cd", ""),
            "inds_nm": u_meta.get("inds_nm", ""),
            "cur_prc": cur_px,
            "avg20_tv_eok": round(avg20_eok, 2),
            "after_hours": ah,
            "dart_filings": (df_info or {}).get("filings") or [],
            "dart_score": round(dart_score, 1),
            "theme_match": tm,
            "theme_score": round(theme_score, 2),
            "sector_rs": sec_rs,
            "daily_5line": d5,
            "daily_5line_score": d5["score"],
            "daily_5line_tier": d5["tier"],
            "stage1_score": s1_score,
            "tier": tier,
            "hard_veto": False,
        })

    candidates.sort(
        key=lambda x: (
            1 if x["tier"] == "TIER_1" else 0,
            float((x.get("daily_5line") or {}).get("score", 0.0)),
            float(x["stage1_score"]),
        ),
        reverse=True,
    )

    payload = {
        "target_date": tgt_dt,
        "generated_at": now.isoformat(timespec="seconds"),
        "phase": str(phase),
        "after_hours_mode": ah_mode,
        "dart_providers": dart_res.get("providers_used") or [],
        "market_regime": {
            "overall_regime": radar.get("overall_regime", "NORMAL_BULL"),
            "kospi_eff_pct": ((radar.get("kospi_fut") or {}).get("flu_pct", 0.0)),
            "kosdaq_eff_pct": ((radar.get("kosdaq_fut") or {}).get("flu_pct", 0.0)),
            "us_sectors": us_sectors,
        },
        "expected_themes": expected_themes,
        "sector_rs_summary": {
            "passed_sectors": sector_rs_eval.get("passed_sectors") or [],
            "evaluated_sector_count": len(sector_rs_eval.get("by_sector") or {}),
        },
        "candidates": candidates,
        "veto_codes": veto_codes,
    }
    _atomic_write_json(out_path, payload)
    logger.info(
        f"🌙 [Stage 1 완료({phase})] 후보:{len(candidates)}건 (TIER_1:{sum(1 for c in candidates if c['tier']=='TIER_1')}) "
        f"| VETO:{len(veto_codes)}건 | {out_path}"
    )
    return payload


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    log_dir = os.path.join(PROJECT_ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"stage1_catalyst_{datetime.now().strftime('%Y%m%d')}.log")
    handlers: List[logging.Handler] = [logging.FileHandler(log_path, encoding="utf-8")]
    if getattr(sys.stdout, "name", "") != os.devnull:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(message)s",
        handlers=handlers,
        force=True,
    )
    parser = argparse.ArgumentParser(description="Stage 1 장후 시간외·DART·미국장 테마 스캐너")
    parser.add_argument("--date", type=str, default=None, help="대상 영업일(YYYYMMDD)")
    parser.add_argument("--phase", type=str, default="evening", choices=["evening", "morning"])
    parser.add_argument("--no-overnight-fetch", action="store_true", help="외부 미국지수/야후 조회 생략")
    args = parser.parse_args()
    run_stage1_pipeline(
        target_date=args.date,
        phase=args.phase,
        use_overnight_fetch=not args.no_overnight_fetch,
    )


if __name__ == "__main__":
    main()
