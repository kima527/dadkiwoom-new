"""
premarket_stage2_3_scanner.py - Stage 2(08:30~08:59 동시호가) & Stage 3(09:02:05~09:30 장초반 1군 압축) 엔진.

- Stage 2:
  * ka10029(stex_tp='1' KRX 동시호가, 08:50:30에는 NXT 대조 병행) 예상체결 등락률 + 예상거래대금 산출
  * 08:55 -> 08:57:30 허수 취소 검증(persist >= 0.70, gap 급락 배제)
  * 갭 구간 분류: +2%~+7%(TIER_A_PRIME), +7%~+15%(TIER_B_PULLBACK), >=15%(HARD_SKIP_GAP / 조건부 RECLAIM_WATCH)
  * Stage 1 재료 + 일봉 5대선(급등관문고가선 돌파 + 기준선/세력선 돌파·준비) 우선 가점
- Stage 3:
  * REST 휴지기(08:59:30~09:02:30) 절대 준수 후 09:02:30~09:30 주기 스캔
  * ka10032(거래대금 상위) + ka10023(전일대비 거래량 급증) + ka10054(최초 상승VI) + ka90001/ka90002(테마) 결합
  * 동일 테마 내 최초 VI / 거래대금 1등 대장주 3~5개 압축 및 Scalp120tBot.seed_priority_picks() 주입
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, time as dtime
from typing import Any, Dict, List, Optional, Set, Tuple

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")

for _p in (PROJECT_ROOT, CURRENT_DIR, REAL_TRADING_PATH):
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from execution.indicators import evaluate_daily_5lines_priority
from execution.refresh_daily_universe import is_excluded_instrument, normalize_code
from execution.stage1_catalyst_pipeline import _atomic_write_json, load_daily5_excluded

try:
    from kiwoom_client import KiwoomRealClient, is_global_rest_quiet_window
except Exception:
    KiwoomRealClient = None
    is_global_rest_quiet_window = lambda dt=None: False

logger = logging.getLogger("Stage2_3_Scanner")


def _calc_tick_pct(price: float) -> float:
    px = float(price or 0.0)
    if px <= 0:
        return 999.0
    if px < 2_000:
        tick = 1.0
    elif px < 5_000:
        tick = 5.0
    elif px < 20_000:
        tick = 10.0
    elif px < 50_000:
        tick = 50.0
    elif px < 200_000:
        tick = 100.0
    elif px < 500_000:
        tick = 500.0
    else:
        tick = 1000.0
    return (tick / px) * 100.0


def _scale(x: float, lo: float, hi: float) -> float:
    if hi <= lo:
        return 0.0
    return max(0.0, min(1.0, (float(x) - lo) / (hi - lo)))


def _trap(x: float, a: float, b: float, c: float, d: float, floor: float = 0.0) -> float:
    xv = float(x)
    if xv <= a or xv >= d:
        return floor
    if b <= xv <= c:
        return 1.0
    if xv < b:
        return max(floor, (xv - a) / max(b - a, 1e-6))
    return max(floor, (d - xv) / max(d - c, 1e-6))


def load_stage1_payload(target_date: Optional[str] = None, tmp_dir: Optional[str] = None) -> Dict[str, Any]:
    td = (target_date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
    tdir = tmp_dir or os.path.join(PROJECT_ROOT, ".tmp")
    path = os.path.join(tdir, f"stage1_overnight_catalyst_{td}.json")
    if not os.path.exists(path):
        return {"candidates": [], "veto_codes": {}, "market_regime": {"overall_regime": "NORMAL_BULL"}}
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def classify_gap_tier(gap_pct: float, stage1_score: float = 0.0) -> str:
    g = float(gap_pct)
    if 2.0 <= g <= 7.0:
        return "TIER_A_PRIME"
    if 7.0 < g < 15.0:
        return "TIER_B_PULLBACK"
    if g >= 15.0:
        return "RECLAIM_WATCH" if float(stage1_score) >= 80.0 else "HARD_SKIP_GAP"
    if 0.0 <= g < 2.0 and float(stage1_score) >= 65.0:
        return "WATCH_LOW_GAP"
    return "SKIP"


def _d5_bonus(d5_tier: str) -> float:
    if d5_tier == "S_TRIPLE_BREAK":
        return 15.0
    if d5_tier == "A_GATE_AND_PREP":
        return 10.0
    if d5_tier == "B_GATE_HIGH_ONLY":
        return 5.0
    if d5_tier == "C_PARTIAL":
        return 2.0
    return 0.0


def run_stage2_premarket(
    real_client: Optional[Any] = None,
    api_adapter: Optional[Any] = None,
    prev_snapshot: Optional[Dict[str, Dict[str, float]]] = None,
    target_date: Optional[str] = None,
    min_exp_tv_eok: float = 30.0,
    output_dir: Optional[str] = None,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Stage 2 (08:30~08:59) KRX 예상체결 스캔 + 허수 제거 + 갭 분류 + Stage 1/일봉 5대선 결합.
    """
    now = now_dt or datetime.now()
    td = (target_date or now.strftime("%Y%m%d")).replace("-", "")[:8]
    tdir = output_dir or os.path.join(PROJECT_ROOT, ".tmp")
    out_path = os.path.join(tdir, "stage2_premarket_picks.json")

    stage1 = load_stage1_payload(target_date=td, tmp_dir=tdir)
    s1_map: Dict[str, Dict[str, Any]] = {
        normalize_code(c.get("code", "")): c
        for c in (stage1.get("candidates") or [])
        if normalize_code(c.get("code", ""))
    }
    veto_codes: Set[str] = {normalize_code(k) for k in (stage1.get("veto_codes") or {}).keys() if k}
    excluded_daily5 = load_daily5_excluded(target_date=td)

    rc = real_client
    if rc is None and KiwoomRealClient is not None and not is_global_rest_quiet_window(now):
        rc = KiwoomRealClient()

    raw_rows: List[Dict[str, Any]] = []
    seen_codes: Set[str] = set()
    if rc is not None and hasattr(rc, "get_expected_execution_ranking_ka10029"):
        for mrkt in ("001", "101"):
            rows = rc.get_expected_execution_ranking_ka10029(
                mrkt_tp=mrkt, sort_tp="1", trde_qty_cnd="10", stk_cnd="4", pric_cnd="8", stex_tp="1", limit=80
            )
            for row in rows:
                cc = normalize_code(row.get("code", ""))
                if cc and cc not in seen_codes:
                    seen_codes.add(cc)
                    raw_rows.append({**row, "market": "KOSPI" if mrkt == "001" else "KOSDAQ"})

    prev_snap = prev_snapshot or {}
    picks: List[Dict[str, Any]] = []
    current_snap: Dict[str, Dict[str, float]] = {}

    for row in raw_rows:
        cc = normalize_code(row.get("code", ""))
        nm = str(row.get("name") or cc).strip()
        if cc in excluded_daily5 or cc in veto_codes:
            continue
        is_bad, _ = is_excluded_instrument(cc, nm)
        if is_bad:
            continue

        exp_prc = float(row.get("exp_prc") or 0.0)
        exp_qty = int(row.get("exp_qty") or 0)
        buy_bid = float(row.get("buy_bid") or 0.0)
        sel_req = int(row.get("sel_req") or 0)
        flu_rt = float(row.get("flu_rt") or 0.0)
        exp_tv_eok = float(row.get("exp_tv_eok") or (exp_prc * exp_qty / 1e8))
        imbal = float(row.get("imbal_ratio") or 1.0)

        current_snap[cc] = {"exp_tv_eok": exp_tv_eok, "flu_rt": flu_rt}

        # 기본 호가·유동성 가드 및 허수 차단
        if exp_prc < 1000.0 or _calc_tick_pct(exp_prc) > 0.20:
            continue
        if exp_qty <= 0 or buy_bid <= 0:
            continue
        if sel_req == 0 and flu_rt >= 25.0:
            continue

        s1_info = s1_map.get(cc) or {}
        s1_score = float(s1_info.get("stage1_score", 0.0) or 0.0)
        req_tv = 20.0 if (cc in s1_map and s1_score >= 60.0) else float(min_exp_tv_eok)
        if exp_tv_eok < req_tv:
            continue

        # 08:55 -> 08:57:30 허수 취소 검증
        persist = 1.0
        if cc in prev_snap:
            prev_tv = float(prev_snap[cc].get("exp_tv_eok", 0.0) or 0.0)
            prev_gap = float(prev_snap[cc].get("flu_rt", flu_rt) or flu_rt)
            persist = exp_tv_eok / max(prev_tv, 1e-6) if prev_tv > 0 else 1.0
            if persist < 0.70 or flu_rt < (prev_gap - 2.0):
                continue

        gap_class = classify_gap_tier(flu_rt, stage1_score=s1_score)
        if gap_class in ("HARD_SKIP_GAP", "SKIP"):
            continue

        gap_fit = _trap(flu_rt, 0.5, 2.0, 7.0, 15.0, floor=0.0)
        tv_s = _scale(exp_tv_eok, 20.0, 300.0)
        pers_s = _scale(persist, 0.70, 1.20)
        imbal_s = _trap(imbal, 0.3, 1.2, 5.0, 15.0, floor=0.2)
        s2_supply = 100.0 * (0.35 * gap_fit + 0.35 * tv_s + 0.15 * pers_s + 0.15 * imbal_s)
        if imbal > 15.0 and exp_tv_eok < 20.0:
            s2_supply = max(0.0, s2_supply - 20.0)
        elif imbal < 0.30:
            s2_supply = max(0.0, s2_supply - 15.0)

        # 일봉 5대선(급등관문고가선 + 기준선/세력선) 우선순위 조회 (Stage 1 상속 또는 adapter 재조회)
        d5_info = s1_info.get("daily_5line")
        if d5_info is None and api_adapter is not None and hasattr(api_adapter, "get_daily_candles"):
            try:
                d5_info = evaluate_daily_5lines_priority(api_adapter.get_daily_candles(cc), current_price=exp_prc, as_of_date=td)
            except Exception:
                d5_info = None
        d5_info = d5_info or {"score": 0.0, "tier": "NONE", "reason": ""}

        multi_bonus = 8.0 if (cc in s1_map and exp_tv_eok >= 30.0) else 0.0
        combo = round(min(100.0, 0.45 * s1_score + 0.55 * s2_supply + multi_bonus + _d5_bonus(d5_info.get("tier", "NONE"))), 2)

        picks.append({
            "code": cc,
            "name": nm,
            "market": row.get("market", "KOSDAQ"),
            "exp_prc": exp_prc,
            "price": exp_prc,
            "gap_pct": round(flu_rt, 2),
            "gap_class": gap_class,
            "exp_tv_eok": round(exp_tv_eok, 2),
            "persist_ratio": round(persist, 3),
            "imbal_ratio": round(imbal, 2),
            "s1_score": round(s1_score, 1),
            "s2_supply": round(s2_supply, 1),
            "daily_5line_score": float(d5_info.get("score", 0.0) or 0.0),
            "daily_5line_tier": str(d5_info.get("tier", "NONE") or "NONE"),
            "stage2_combo": combo,
            "theme_name": ((s1_info.get("theme_match") or {}).get("krx_theme_nm") or ""),
            "role": ((s1_info.get("theme_match") or {}).get("role") or ""),
        })

    picks.sort(
        key=lambda x: (
            1 if x["gap_class"] == "TIER_A_PRIME" else 0,
            float(x["daily_5line_score"]),
            float(x["stage2_combo"]),
        ),
        reverse=True,
    )
    for idx, p in enumerate(picks, start=1):
        p["priority_rank"] = idx

    payload = {
        "target_date": td,
        "as_of": now.isoformat(timespec="seconds"),
        "regime": ((stage1.get("market_regime") or {}).get("overall_regime") or "NORMAL_BULL"),
        "picks": picks[:25],
        "snapshot": current_snap,
    }
    _atomic_write_json(out_path, payload)
    logger.info(f"🌅 [Stage 2 완료] 유효 후보:{len(picks)}건 (Top1: {picks[0]['name'] if picks else '-'})")
    return payload


def run_stage3_leaders(
    real_client: Optional[Any] = None,
    api_adapter: Optional[Any] = None,
    target_date: Optional[str] = None,
    top_n: int = 5,
    sort_tp_cycle: int = 0,
    output_dir: Optional[str] = None,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Stage 3 (09:02:30~09:30) 당일 거래대금 상위 + 전일 동시간대비 거래량 급증 + 최초 상승VI + 테마 대장주 3~5개 압축.
    """
    now = now_dt or datetime.now()
    if is_global_rest_quiet_window(now):
        logger.debug("🛡️ [Stage 3] 08:59:30~09:02:30 REST 독점 휴지기 -> 스캔 스킵")
        return {"skipped": True, "reason": "REST_QUIET_WINDOW", "leaders": []}

    td = (target_date or now.strftime("%Y%m%d")).replace("-", "")[:8]
    tdir = output_dir or os.path.join(PROJECT_ROOT, ".tmp")
    out_path = os.path.join(tdir, "stage3_tier1_leaders.json")

    stage1 = load_stage1_payload(target_date=td, tmp_dir=tdir)
    veto_codes: Set[str] = {normalize_code(k) for k in (stage1.get("veto_codes") or {}).keys() if k}
    s1_d5_map: Dict[str, Dict[str, Any]] = {
        normalize_code(c.get("code", "")): dict(c.get("daily_5line") or {})
        for c in (stage1.get("candidates") or [])
        if c.get("daily_5line")
    }

    s2_path = os.path.join(tdir, "stage2_premarket_picks.json")
    s2_map: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(s2_path):
        try:
            with open(s2_path, "r", encoding="utf-8") as fp:
                s2_data = json.load(fp)
            for p in (s2_data or {}).get("picks") or []:
                cc = normalize_code(p.get("code", ""))
                if cc:
                    s2_map[cc] = p
        except Exception:
            pass

    excluded_daily5 = load_daily5_excluded(target_date=td)
    rc = real_client or (KiwoomRealClient() if KiwoomRealClient is not None else None)
    if rc is None:
        return {"leaders": [], "error": "NO_KIWOOM_CLIENT"}

    # 1) 당일 거래대금 상위 (ka10032) + 전일대비 거래량 급증 (ka10023) + 상승VI (ka10054)
    tv_map: Dict[str, Dict[str, Any]] = {}
    for mrkt in ("001", "101"):
        for r in rc.get_top_trading_value_rows_ka10032(mrkt_tp=mrkt, stex_tp="3", limit=50):
            cc = r["code"]
            cur = tv_map.get(cc)
            if cur is None or r["tv_eok"] > cur["tv_eok"]:
                tv_map[cc] = {**r, "market": "KOSPI" if mrkt == "001" else "KOSDAQ"}

    surge_sort = "1" if (sort_tp_cycle % 2 == 1) else "2"
    surge_rows = rc.get_sudden_volume_surge_ka10023(
        mrkt_tp="000", sort_tp=surge_sort, tm_tp="2", trde_qty_tp="10", stk_cnd="20", pric_tp="8", stex_tp="3", limit=60
    )
    surge_map = {r["code"]: r for r in surge_rows}

    vi_rows = rc.get_vi_triggered_stocks_ka10054(
        market_type="000", before_market_type="1", motion_direction="1", motion_type="0", stock_exchange_type="3"
    )
    vi_map: Dict[str, Dict[str, Any]] = {}
    for v in vi_rows:
        cc = v["code"]
        if cc not in vi_map or str(v.get("proc_time", "999999")) < str(vi_map[cc].get("proc_time", "999999")):
            vi_map[cc] = v

    # 2) 실시간 주도 테마 & 대장주 (ka90001 / ka90002)
    stock_theme_map: Dict[str, str] = {}
    if hasattr(rc, "get_theme_groups_ka90001"):
        for g in rc.get_theme_groups_ka90001(qry_tp="0", date_tp="1", flu_pl_amt_tp="3", stex_tp="3")[:5]:
            comp = rc.get_theme_components_ka90002(g["thema_grp_cd"], stex_tp="3", date_tp="1")
            for st in comp.get("stocks") or []:
                stock_theme_map.setdefault(st["code"], g["thema_nm"])

    # 경과시간 기반 최소 거래대금 하한
    open_dt = now.replace(hour=9, minute=0, second=0, microsecond=0)
    elapsed_min = max(2.0, (now - open_dt).total_seconds() / 60.0)
    min_tv_eok = min(150.0, 20.0 + 4.3 * elapsed_min)

    pool_codes = sorted((set(tv_map) & set(surge_map)) | (set(tv_map) & set(vi_map)) | (set(tv_map) & set(s2_map)))
    raw_cands: List[Dict[str, Any]] = []
    for cc in pool_codes:
        if cc in excluded_daily5 or cc in veto_codes:
            continue
        tv = tv_map.get(cc)
        if not tv:
            continue
        nm = tv.get("name") or cc
        is_bad, _ = is_excluded_instrument(cc, nm)
        if is_bad:
            continue
        cur_prc = float(tv.get("cur_prc") or 0.0)
        flu_rt = float(tv.get("flu_rt") or 0.0)
        sel_bid = float(tv.get("sel_bid") or 0.0)
        tv_eok = float(tv.get("tv_eok") or 0.0)

        if cur_prc < 1000.0 or _calc_tick_pct(cur_prc) > 0.20:
            continue
        if not (0.0 < flu_rt < 25.0) or sel_bid <= 0:
            continue
        if tv_eok < min_tv_eok:
            continue

        s2 = s2_map.get(cc) or {}
        sg = surge_map.get(cc) or {}
        vi = vi_map.get(cc)
        theme_nm = stock_theme_map.get(cc) or s2.get("theme_name") or f"STANDALONE_{cc}"
        raw_cands.append({
            "code": cc,
            "name": nm,
            "market": tv.get("market", s2.get("market", "KOSDAQ")),
            "price": cur_prc,
            "flu_rt": round(flu_rt, 2),
            "tv_rank": int(tv.get("rank") or 99),
            "tv_eok": round(tv_eok, 2),
            "sdnin_rt": float(sg.get("sdnin_rt") or 0.0),
            "vi_up": vi is not None,
            "vi_time": str(vi.get("proc_time", "999999")) if vi else "999999",
            "theme_name": theme_nm,
            "stage2_combo": float(s2.get("stage2_combo") or 0.0),
            "gap_class": str(s2.get("gap_class") or ""),
            "gap_pct": float(s2.get("gap_pct") or 0.0),
            "in_stage2": cc in s2_map,
        })

    # 테마별 최초 VI / 거래대금 1등 판별 (3등 이하 후발주 배제)
    by_theme: Dict[str, List[Dict[str, Any]]] = {}
    for c in raw_cands:
        by_theme.setdefault(c["theme_name"], []).append(c)

    filtered_cands: List[Dict[str, Any]] = []
    for theme_nm, members in by_theme.items():
        members_by_tv = sorted(members, key=lambda x: x["tv_eok"], reverse=True)
        vi_members = [m for m in members if m["vi_up"]]
        first_vi_code = min(vi_members, key=lambda x: x["vi_time"])["code"] if vi_members else ""
        top_tv_code = members_by_tv[0]["code"] if members_by_tv else ""

        for idx, m in enumerate(members_by_tv, start=1):
            m["first_vi_in_theme"] = (m["code"] == first_vi_code)
            m["tv_rank_in_theme"] = idx
            if theme_nm.startswith("STANDALONE_") or idx == 1 or m["first_vi_in_theme"]:
                filtered_cands.append(m)
            elif idx == 2 and members_by_tv[0]["flu_rt"] >= 23.0:
                filtered_cands.append(m)

    scored_leaders: List[Dict[str, Any]] = []
    for m in filtered_cands:
        cc = m["code"]
        s_tv = 0.6 * max(0.0, min(1.0, (41.0 - m["tv_rank"]) / 40.0)) + 0.4 * _scale(m["tv_eok"], min_tv_eok, 500.0)
        s_vol = _scale(math.log10(max(100.0, m["sdnin_rt"])), math.log10(200.0), math.log10(3000.0))
        lead_raw = (1.0 if m["first_vi_in_theme"] else (0.6 if m["vi_up"] else 0.0)) + (0.3 if m["tv_rank_in_theme"] == 1 else 0.0)
        s_lead = min(1.0, lead_raw)
        s_s12 = (m["stage2_combo"] / 100.0) if m["in_stage2"] else 0.4

        d5 = s1_d5_map.get(cc)
        if not d5 and api_adapter is not None and hasattr(api_adapter, "get_daily_candles"):
            try:
                d5 = evaluate_daily_5lines_priority(api_adapter.get_daily_candles(cc), current_price=m["price"], as_of_date=td)
            except Exception:
                d5 = None
        d5 = d5 or {"score": 0.0, "tier": "NONE", "reason": ""}

        s3_score = round(min(100.0, 100.0 * (0.35 * s_tv + 0.30 * s_vol + 0.20 * s_lead + 0.15 * s_s12) + _d5_bonus(d5.get("tier", "NONE"))), 2)
        scored_leaders.append({
            **m,
            "daily_5line_score": float(d5.get("score", 0.0) or 0.0),
            "daily_5line_tier": str(d5.get("tier", "NONE") or "NONE"),
            "daily_5line_reason": str(d5.get("reason", "") or ""),
            "s3_score": s3_score,
            "leader_score": s3_score,
            "source_stage": "STAGE3_LEADER",
            "catalyst_tier": "TIER_1",
        })

    scored_leaders.sort(
        key=lambda x: (
            1 if x["daily_5line_tier"] in ("S_TRIPLE_BREAK", "A_GATE_AND_PREP") else 0,
            float(x["s3_score"]),
            float(x["tv_eok"]),
        ),
        reverse=True,
    )
    top_leaders = scored_leaders[:max(3, min(5, int(top_n)))]

    payload = {
        "target_date": td,
        "generated_at": now.isoformat(timespec="seconds"),
        "min_tv_eok": round(min_tv_eok, 1),
        "leaders": top_leaders,
    }
    _atomic_write_json(out_path, payload)
    logger.info(
        f"👑 [Stage 3 1군 압축] {len(top_leaders)}종목 선정: {[x['name'] for x in top_leaders]}"
    )
    return payload


def inject_stage3_leaders_into_bot(
    bot: Any,
    target_date: Optional[str] = None,
    tmp_dir: Optional[str] = None,
) -> int:
    """저장된 stage3_tier1_leaders.json을 Scalp120tBot.priority_picks로 주입."""
    tdir = tmp_dir or os.path.join(PROJECT_ROOT, ".tmp")
    path = os.path.join(tdir, "stage3_tier1_leaders.json")
    if not os.path.exists(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        leaders = (data or {}).get("leaders") or []
        return int(bot.seed_priority_picks(leaders, clear_existing=False))
    except Exception as exc:
        logger.debug(f"Stage 3 리더 주입 예외: {exc}")
        return 0


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    log_dir = os.path.join(PROJECT_ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"premarket_stage2_3_{datetime.now().strftime('%Y%m%d')}.log")
    handlers: List[logging.Handler] = [logging.FileHandler(log_path, encoding="utf-8")]
    if getattr(sys.stdout, "name", "") != os.devnull:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(message)s",
        handlers=handlers,
        force=True,
    )
    parser = argparse.ArgumentParser(description="Stage 2 동시호가 + Stage 3 장초반 주도주 1군 압축 스캐너")
    parser.add_argument("--mode", type=str, default="stage3", choices=["stage2", "stage3", "daemon"])
    parser.add_argument("--date", type=str, default=None)
    parser.add_argument("--top-n", type=int, default=5)
    args = parser.parse_args()

    rc = KiwoomRealClient() if KiwoomRealClient is not None else None
    if args.mode == "stage2":
        run_stage2_premarket(real_client=rc, target_date=args.date)
        return
    if args.mode == "stage3":
        run_stage3_leaders(real_client=rc, target_date=args.date, top_n=args.top_n)
        return

    # daemon: 08:40~08:58 Stage 2 -> 09:02:30~09:30 Stage 3 (20초 주기)
    prev_snap: Dict[str, Dict[str, float]] = {}
    cycle_idx = 0
    while True:
        now = datetime.now()
        t = now.time()
        if t >= dtime(9, 31, 0):
            logger.info("🏁 Stage 2/3 시간대 종료(09:31)로 데몬 종료")
            break
        if dtime(8, 39, 0) <= t < dtime(8, 59, 0):
            res2 = run_stage2_premarket(real_client=rc, prev_snapshot=prev_snap, target_date=args.date, now_dt=now)
            prev_snap = res2.get("snapshot") or prev_snap
            time.sleep(150.0)
        elif dtime(9, 2, 30) <= t <= dtime(9, 30, 0):
            run_stage3_leaders(real_client=rc, target_date=args.date, top_n=args.top_n, sort_tp_cycle=cycle_idx, now_dt=now)
            cycle_idx += 1
            time.sleep(20.0)
        else:
            time.sleep(5.0)


if __name__ == "__main__":
    main()
