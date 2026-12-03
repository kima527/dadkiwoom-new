"""
find_hts_overlap_defense_stocks.py
====================================================================================================
최근 5거래일 HTS 관심종목(Portfolio.dat) 중첩 상위 종목 중,
4봉전 양봉 포착 이후 최근 3거래일 동안 종가 기준으로 포착 당일(4봉전) 시가와 중심선((고가+저가)/2)을
이탈하지 않고 수급·세력이 방어한 당일 감시 대상(5~10종목 이내)을 자동 선별합니다.

[2단계 선별 파이프라인]
1) 1차 필터링: 최근 5개 HTS 날짜 그룹(Portfolio.dat)에 2회 이상 중첩 등록된 종목 추출 및 중첩횟수 내림차순 정렬
   (계좌 기존 보유/1주 마커 및 ETF/ETN/스팩/우선주/관리종목 제외)
2) 2차 필터링: 키움 일봉(ka10081) 기준 4봉전 양봉의 시가(open) 및 중심선((high+low)/2) 대비
   지난 3거래일 동안 단 한 번도 종가 기준으로 이탈하지 않고 가격을 방어한 종목만 선별
3) 감시풀 반영: 최대 10종목(5~10종목 이내)을 execution/top5_volatile_watchlist.json 및 CSV에 저장
"""

from __future__ import annotations

import os
import sys
import json
import time
import logging
import argparse
from datetime import datetime, time as dtime
from typing import Any, Dict, List, Optional, Tuple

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
    _fetch_ka10095_quotes,
    collect_market_stocks,
    load_hts_portfolio_groups,
    normalize_code,
)

TOP5_JSON_PATH = os.path.join(CURRENT_DIR, "top5_volatile_watchlist.json")
TOP5_CSV_PATH = os.path.join(CURRENT_DIR, "top5_volatile_watchlist.csv")

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s")
logger = logging.getLogger("HTSOverlapDefenseFinder")


def _normalize_bar_date(raw_val: Any) -> str:
    s = str(raw_val or "").replace("-", "").replace("/", "").strip()
    return s[:8]


def _extract_settled_and_live_daily(
    df_daily: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    now_dt: Optional[datetime] = None,
) -> Tuple[pd.DataFrame, Optional[Dict[str, Any]]]:
    """
    일봉 DataFrame을 날짜 오름차순으로 정규화하고,
    장중(15:30 이전) 당일 미확정 봉이 있으면 settled_bars와 live_bar로 분리합니다.
    """
    if df_daily is None or df_daily.empty:
        return pd.DataFrame(), None

    dfd = df_daily.copy()
    dfd.columns = [str(c).lower() for c in dfd.columns]
    for col in ("open", "high", "low", "close", "volume"):
        if col not in dfd.columns:
            return pd.DataFrame(), None
        dfd[col] = pd.to_numeric(dfd[col], errors="coerce").abs()

    if "date" in dfd.columns:
        dfd["_ymd"] = dfd["date"].apply(_normalize_bar_date)
    else:
        dfd["_ymd"] = pd.Series(dfd.index, index=dfd.index).apply(_normalize_bar_date)

    dfd = dfd.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    if dfd.empty:
        return pd.DataFrame(), None

    # 최신순으로 들어온 경우 과거 -> 최신 오름차순 보정
    valid_dates = [d for d in dfd["_ymd"].tolist() if len(d) == 8 and d.isdigit()]
    if len(valid_dates) >= 2 and valid_dates[0] > valid_dates[-1]:
        dfd = dfd.iloc[::-1].reset_index(drop=True)

    ref_dt = now_dt or datetime.now()
    today_ymd = ref_dt.strftime("%Y%m%d")
    is_intraday_before_close = (ref_dt.weekday() < 5) and (ref_dt.time() < dtime(15, 30, 0))
    last_ymd = str(dfd["_ymd"].iloc[-1] or "")

    live_bar: Optional[Dict[str, Any]] = None
    if is_intraday_before_close and last_ymd == today_ymd and len(dfd) >= 2:
        last_row = dfd.iloc[-1]
        live_c = float(current_price) if (current_price and float(current_price) > 0) else float(last_row["close"])
        live_bar = {
            "date": last_ymd,
            "open": float(last_row["open"]),
            "high": max(float(last_row["high"]), live_c),
            "low": min(float(last_row["low"]), live_c),
            "close": live_c,
            "volume": float(last_row.get("volume", 0.0) or 0.0),
        }
        settled_df = dfd.iloc[:-1].reset_index(drop=True)
    else:
        settled_df = dfd.reset_index(drop=True)
        if not settled_df.empty and current_price and float(current_price) > 0:
            live_c = float(current_price)
            last_settled = settled_df.iloc[-1]
            live_bar = {
                "date": str(last_settled["_ymd"] or today_ymd),
                "open": float(last_settled["open"]),
                "high": max(float(last_settled["high"]), live_c),
                "low": min(float(last_settled["low"]), live_c),
                "close": live_c,
                "volume": float(last_settled.get("volume", 0.0) or 0.0),
            }

    return settled_df, live_bar


def evaluate_4bar_defense_setup(
    df_daily: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    require_bullish_anchor: bool = True,
) -> Dict[str, Any]:
    """
    [4봉전 포착 양봉 기준 3거래일 종가 방어 검증]
    - 확정 일봉 기준 4번째 이전 봉(settled_df.iloc[-4], 즉 장중 live 포함 5번째 이전 봉)이 양봉(close > open)인지 확인
    - 방어 기준선 = max(4봉전 시가, 4봉전 중심선((고가+저가)/2))
    - 이후 지난 3거래일(settled_df.iloc[-3:]) 모든 종가가 방어 기준선 이상 유지 시 통과
    """
    def _fail(reason: str, anchor_date: str = "") -> Dict[str, Any]:
        return {
            "passed": False,
            "reason": reason,
            "anchor_date": anchor_date,
            "anchor_open": 0.0,
            "anchor_high": 0.0,
            "anchor_low": 0.0,
            "anchor_close": 0.0,
            "anchor_midpoint": 0.0,
            "defense_line": 0.0,
            "min_3d_close": 0.0,
            "latest_settled_close": 0.0,
            "defense_margin_pct": 0.0,
            "live_above_defense": False,
            "defense_dates": [],
        }

    settled_df, live_bar = _extract_settled_and_live_daily(df_daily, current_price=current_price, now_dt=now_dt)
    if settled_df.empty or len(settled_df) < 4:
        return _fail("insufficient_daily_bars")

    anchor = settled_df.iloc[-4]
    a_ymd = str(anchor.get("_ymd", "") or "")
    a_open = float(anchor["open"])
    a_high = float(anchor["high"])
    a_low = float(anchor["low"])
    a_close = float(anchor["close"])

    if min(a_open, a_high, a_low, a_close) <= 0:
        return _fail("invalid_anchor_ohlc", anchor_date=a_ymd)

    if require_bullish_anchor and a_close <= a_open:
        return _fail("4bar_anchor_not_bullish", anchor_date=a_ymd)

    a_mid = (a_high + a_low) / 2.0
    defense_line = max(a_open, a_mid)

    last3 = settled_df.iloc[-3:]
    closes_3d = [float(v) for v in last3["close"].tolist()]
    dates_3d = [str(v or "") for v in last3["_ymd"].tolist()]
    min_3d_close = min(closes_3d)
    latest_settled_close = closes_3d[-1]

    broke_open = any(c < a_open for c in closes_3d)
    broke_mid = any(c < a_mid for c in closes_3d)
    if broke_open or broke_mid:
        if broke_open and broke_mid:
            r_tag = "broke_4bar_open_and_midpoint"
        elif broke_open:
            r_tag = "broke_4bar_open"
        else:
            r_tag = "broke_4bar_midpoint"
        return _fail(r_tag, anchor_date=a_ymd)

    cur_ref = float(live_bar["close"]) if live_bar else latest_settled_close
    live_above = bool(cur_ref >= defense_line)
    margin_pct = ((latest_settled_close - defense_line) / defense_line) * 100.0
    prev_4_close = float(settled_df.iloc[-5]["close"]) if len(settled_df) >= 5 else a_open
    latest_prev = closes_3d[-2] if len(closes_3d) >= 2 else latest_settled_close
    day_ret = ((cur_ref - (latest_settled_close if live_bar and live_bar["date"] != dates_3d[-1] else latest_prev)) / max(latest_settled_close, 1e-9)) * 100.0

    # 최근 10일 일봉 진폭(매매 매력도 보조 지표)
    last10 = settled_df.tail(10)
    avg10d_range = float((((last10["high"] - last10["low"]) / last10["low"].replace(0, pd.NA)) * 100.0).fillna(0.0).mean())

    return {
        "passed": True,
        "reason": "ok",
        "anchor_date": a_ymd,
        "anchor_mm_dd": f"{a_ymd[4:6]}-{a_ymd[6:8]}" if len(a_ymd) == 8 else "",
        "anchor_open": round(a_open, 2),
        "anchor_high": round(a_high, 2),
        "anchor_low": round(a_low, 2),
        "anchor_close": round(a_close, 2),
        "anchor_midpoint": round(a_mid, 2),
        "anchor_ret_pct": round(((a_close - prev_4_close) / max(prev_4_close, 1e-9)) * 100.0, 2),
        "defense_line": round(defense_line, 2),
        "min_3d_close": round(min_3d_close, 2),
        "latest_settled_close": round(latest_settled_close, 2),
        "current_price": round(cur_ref, 2),
        "day_ret_approx_pct": round(day_ret, 2),
        "defense_margin_pct": round(margin_pct, 2),
        "live_margin_pct": round(((cur_ref - defense_line) / defense_line) * 100.0, 2),
        "live_above_defense": live_above,
        "defense_dates": dates_3d,
        "avg10d_range_pct": round(avg10d_range, 2),
    }


def filter_hts_recent_overlap(
    groups_meta: List[Dict[str, Any]],
    lookback_days: int = 5,
    min_overlap: int = 2,
    allowed_codes: Optional[set] = None,
    excluded_codes: Optional[set] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    최근 lookback_days개 HTS 날짜 그룹 중 min_overlap회 이상 중첩된 종목을
    중첩 횟수 순(동률 시 최신 날짜 포함 가중치)으로 1차 필터링합니다.
    """
    recent_groups = list(groups_meta[: max(1, int(lookback_days))])
    recent_group_names = [str(g.get("name", "")) for g in recent_groups]
    n_days = len(recent_groups)

    stats: Dict[str, Dict[str, Any]] = {}
    excl = excluded_codes or set()

    for idx_g, grp in enumerate(recent_groups):
        gname = str(grp.get("name", ""))
        recency_wt = float(n_days - idx_g)
        for raw_c in grp.get("codes") or []:
            cc = normalize_code(raw_c)
            if not cc or len(cc) != 6 or not cc.isalnum():
                continue
            if cc in excl:
                continue
            if allowed_codes is not None and cc not in allowed_codes:
                continue
            entry = stats.setdefault(
                cc,
                {
                    "code": cc,
                    "overlap_count": 0,
                    "hts_groups": [],
                    "recency_score": 0.0,
                },
            )
            if gname not in entry["hts_groups"]:
                entry["hts_groups"].append(gname)
                entry["overlap_count"] += 1
                entry["recency_score"] += recency_wt

    overlapped = [
        item for item in stats.values()
        if int(item["overlap_count"]) >= int(min_overlap)
    ]
    overlapped.sort(
        key=lambda r: (
            -int(r["overlap_count"]),
            -float(r["recency_score"]),
            r["code"],
        )
    )
    return overlapped, recent_group_names


def _detect_venue_info(client: RealAPIAdapter, code: str) -> Tuple[str, bool, str]:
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


def _save_watchlist_files(
    payload: Dict[str, Any],
    selected: List[Dict[str, Any]],
    json_path: str = TOP5_JSON_PATH,
    csv_path: str = TOP5_CSV_PATH,
) -> None:
    try:
        from execution.find_top5_volatile_stocks import _save_top5_outputs
        _save_top5_outputs(payload, selected, json_path=json_path, csv_path=csv_path)
    except Exception:
        with open(json_path, "w", encoding="utf-8") as jf:
            json.dump(payload, jf, ensure_ascii=False, indent=2)
        logger.info(f"💾 감시목록 JSON 저장 완료: {json_path} ({len(selected)}종목)")


def _was_overlap_updated_after_close_today(json_path: str = TOP5_JSON_PATH) -> bool:
    if not os.path.exists(json_path):
        return False
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("source") != "hts_5d_overlap_4bar_defense":
            return False
        raw_ts = str(data.get("scanned_at", "") or "").strip()
        if not raw_ts:
            return False
        scanned_dt = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S")
        now_dt = datetime.now()
        return (
            scanned_dt.date() == now_dt.date()
            and scanned_dt.time() >= dtime(15, 30, 0)
            and len(data.get("candidates") or []) >= 1
        )
    except Exception:
        return False


def run_hts_overlap_defense_scan(
    top_n: int = 10,
    lookback_days: int = 5,
    min_overlap: int = 2,
    dry_run: bool = False,
    client: Optional[RealAPIAdapter] = None,
    hts_portfolio_path: Optional[str] = None,
    skip_if_updated_today: bool = False,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    HTS 최근 5거래일 중첩 + 4봉전 양봉 시가/중심선 3거래일 방어 종목을 선별하여
    기존 Top 5 관심종목 파일(top5_volatile_watchlist.json / .csv)을 대체 저장합니다.
    """
    if skip_if_updated_today and _was_overlap_updated_after_close_today():
        logger.info("⏭️ 오늘 장 마감 후 이미 HTS 5일중첩·4봉방어 감시목록이 갱신되어 스킵합니다.")
        with open(TOP5_JSON_PATH, "r", encoding="utf-8") as f:
            return json.load(f)

    cur_dt = now_dt or datetime.now()
    groups_meta, _ = load_hts_portfolio_groups(
        portfolio_path=hts_portfolio_path,
        date_groups_only=True,
    )
    if not groups_meta:
        raise RuntimeError("HTS Portfolio.dat에서 날짜별 관심종목(MM-DD) 그룹을 찾을 수 없습니다.")

    if client is None:
        client = RealAPIAdapter()

    protected_codes: set = set()
    try:
        acc_h = client.get_account_holdings()
        if getattr(client, "last_holdings_fetch_ok", True) and isinstance(acc_h, dict):
            protected_codes = {normalize_code(c) for c, v in acc_h.items() if int(v.get("qty", 0) or 0) > 0}
    except Exception:
        pass
    logger.info(f"🛡️ 계좌 기존 보유/1주 마커 보호 제외: {len(protected_codes)}개")

    stocks = collect_market_stocks(client)
    allowed_set = set(stocks.keys()) if stocks else None

    stage1_list, recent_group_names = filter_hts_recent_overlap(
        groups_meta=groups_meta,
        lookback_days=lookback_days,
        min_overlap=min_overlap,
        allowed_codes=allowed_set,
        excluded_codes=protected_codes,
    )
    logger.info(
        f"📋 1차 HTS 최근 {len(recent_group_names)}거래일({', '.join(recent_group_names)}) "
        f"{min_overlap}회+ 중첩 필터링 완료: {len(stage1_list)}종목"
    )

    cand_codes = [item["code"] for item in stage1_list]
    live_quotes = _fetch_ka10095_quotes(client, cand_codes) if cand_codes else {}

    passed_candidates: List[Dict[str, Any]] = []
    fail_counts: Dict[str, int] = {}

    for idx, item in enumerate(stage1_list, start=1):
        cc = item["code"]
        q = live_quotes.get(cc, {})
        nm = str(q.get("name") or (stocks.get(cc, {}).get("name", "") if stocks else "") or cc).strip()
        live_px = float(q.get("close", 0.0) or 0.0)
        supply_eok = float(q.get("supply_eok", 0.0) or 0.0)
        day_ret_q = q.get("day_ret_pct")

        try:
            df_daily = client.get_daily_candles(cc)
            def_res = evaluate_4bar_defense_setup(
                df_daily,
                current_price=live_px if live_px > 0 else None,
                now_dt=cur_dt,
                require_bullish_anchor=True,
            )
            if not def_res.get("passed"):
                rs = str(def_res.get("reason", "unknown"))
                fail_counts[rs] = fail_counts.get(rs, 0) + 1
                continue

            cur_px = live_px if live_px > 0 else float(def_res["current_price"] or 0.0)
            if cur_px < 2000.0:
                fail_counts["price_lt_2000"] = fail_counts.get("price_lt_2000", 0) + 1
                continue

            # 4봉전 당일이 실제 해당 HTS 날짜 그룹에도 포함됐는지 표기
            a_mmdd = str(def_res.get("anchor_mm_dd", "") or "")
            captured_on_4bar_group = bool(a_mmdd and a_mmdd in item["hts_groups"])

            # 5일 평균 일거래대금(억) 산출
            tv5_eok = 0.0
            tv0_eok = supply_eok
            if isinstance(df_daily, pd.DataFrame) and not df_daily.empty:
                dfd_n = df_daily.copy()
                dfd_n.columns = [str(c).lower() for c in dfd_n.columns]
                if "trde_prica" in dfd_n.columns:
                    tv_s = pd.to_numeric(dfd_n["trde_prica"], errors="coerce").fillna(0.0).abs() / 100.0
                elif all(c in dfd_n.columns for c in ("high", "low", "open", "close", "volume")):
                    tv_s = (
                        (pd.to_numeric(dfd_n["high"], errors="coerce").abs()
                         + pd.to_numeric(dfd_n["low"], errors="coerce").abs()
                         + pd.to_numeric(dfd_n["open"], errors="coerce").abs()
                         + pd.to_numeric(dfd_n["close"], errors="coerce").abs()) / 4.0
                        * pd.to_numeric(dfd_n["volume"], errors="coerce").abs()
                        / 100_000_000.0
                    ).fillna(0.0)
                else:
                    tv_s = pd.Series(dtype=float)
                if len(tv_s) >= 2:
                    tv5_eok = float(tv_s.iloc[-6:-1].mean()) if len(tv_s) >= 6 else float(tv_s.iloc[:-1].mean())
                    tv0_eok = max(tv0_eok, float(tv_s.iloc[-1]))

            # 1분봉 지표/거래소 판별은 최종 Top 10 압축 후 수행 (API 레이트 리밋 절약)
            day_ret_val = float(day_ret_q) if day_ret_q is not None else float(def_res["day_ret_approx_pct"])
            live_bonus = 10.0 if def_res["live_above_defense"] else 0.0
            anchor_group_bonus = 5.0 if captured_on_4bar_group else 0.0
            composite_score = round(
                min(
                    100.0,
                    item["overlap_count"] * 15.0
                    + live_bonus
                    + anchor_group_bonus
                    + min(15.0, max(0.0, def_res["defense_margin_pct"]) * 1.5)
                    + min(10.0, tv0_eok / 100.0),
                ),
                4,
            )

            ov_cnt = int(item["overlap_count"])
            passed_candidates.append({
                "code": cc,
                "name": nm,
                "market": stocks.get(cc, {}).get("market", "KOSDAQ") if stocks else "KOSDAQ",
                "venue": "KRX",
                "nxt_enabled": False,
                "aftermarket_tradable": True,
                "session_scope": "09:00~15:30+16:00~20:00(KRX애프터)",
                "passed": True,
                "score": composite_score,
                "close": round(cur_px, 2),
                "day_ret_pct": round(day_ret_val, 2),
                "day_range_pct": float(def_res["avg10d_range_pct"]),
                "avg10d_range_pct": float(def_res["avg10d_range_pct"]),
                "atr_daily_pct": 0.0,
                "atr_1m_pct": 0.0,
                "disp20_pct": 0.0,
                "corridor_eff_pct": 0.0,
                "fee_clearance": 0.0,
                "gate_high_1m": 0.0,
                "seryek_1m": 0.0,
                "gijun_1m": 0.0,
                "rsi14_1m": 50.0,
                "bull_cloud_share_pct": 0.0,
                "tv0_eok": round(tv0_eok, 1),
                "tv5_eok": round(tv5_eok, 1),
                "overlap_count": ov_cnt,
                "recency_score": item["recency_score"],
                "captured_on_4bar_group": captured_on_4bar_group,
                "anchor_date": def_res["anchor_date"],
                "anchor_open": def_res["anchor_open"],
                "anchor_midpoint": def_res["anchor_midpoint"],
                "defense_line": def_res["defense_line"],
                "min_3d_close": def_res["min_3d_close"],
                "defense_margin_pct": def_res["defense_margin_pct"],
                "live_margin_pct": def_res["live_margin_pct"],
                "live_above_defense": def_res["live_above_defense"],
                "defense_dates": def_res["defense_dates"],
                "hts_groups": item["hts_groups"],
                "sources": [f"HTS_{len(recent_group_names)}일중첩_{ov_cnt}회", "4봉전양봉_3일방어"],
                "target_tag": f"🎯HTS{ov_cnt}중첩·4봉방어({def_res['defense_margin_pct']:+.1f}%)",
                "reason": "ok",
            })
            time.sleep(0.05)
        except Exception as e:
            fail_counts["exception"] = fail_counts.get("exception", 0) + 1
            logger.warning(f"[{nm}({cc})] 일봉 방어 검증 예외: {e}")

    # 정렬: 1) 중첩횟수 내림차순 2) 당일 라이브 방어선 상회 3) 4봉전 HTS그룹 직접포착 4) 방어선 이격(%) 5) 당일 거래대금
    passed_candidates.sort(
        key=lambda r: (
            -int(r["overlap_count"]),
            -int(bool(r.get("live_above_defense"))),
            -int(bool(r.get("captured_on_4bar_group"))),
            -float(r.get("defense_margin_pct", 0.0)),
            -float(r.get("tv0_eok", 0.0)),
            r["code"],
        )
    )

    cap = max(5, min(10, int(top_n)))
    selected = passed_candidates[:cap]

    # 최종 선별(<=10종목)에 한해 NXT 여부 및 1분봉 최신 지표 보강
    for m in selected:
        cc = m["code"]
        cur_px = float(m["close"])
        try:
            venue, nxt_enabled, session_scope = _detect_venue_info(client, cc)
            m["venue"] = venue
            m["nxt_enabled"] = nxt_enabled
            m["session_scope"] = session_scope
        except Exception:
            pass
        try:
            df_1m = client.get_1m_candles(cc, limit=300)
            if isinstance(df_1m, pd.DataFrame) and len(df_1m) >= 60:
                ind_1m = calculate_1m_tema_indicators(df_1m, current_price=cur_px)
                if not ind_1m.empty:
                    l1 = ind_1m.iloc[-1]
                    gh = round(float(l1.get("theme_gate_high", 0.0) or 0.0), 2)
                    sy = round(float(l1.get("theme_seryek", 0.0) or 0.0), 2)
                    gj = round(float(l1.get("theme_gijun", 0.0) or 0.0), 2)
                    m["gate_high_1m"] = gh
                    m["seryek_1m"] = sy
                    m["gijun_1m"] = gj
                    m["rsi14_1m"] = round(float(l1.get("rsi14", 50.0) or 50.0), 1)
                    m["atr_1m_pct"] = round(float(l1.get("atr14_pct", 0.0) or 0.0), 2)
                    m["bull_cloud_share_pct"] = round(float(ind_1m["is_yellow_cloud"].tail(120).fillna(False).mean() * 100.0), 1)
                    m["corridor_eff_pct"] = round(max(0.0, (gj - gh) / gh * 100.0), 2) if (gh > 0 and gj > gh) else 0.0
        except Exception:
            pass

    payload = {
        "description": (
            f"최근 {len(recent_group_names)}거래일 HTS 관심종목 중첩 + "
            f"4봉전 양봉 시가/중심선 3거래일 종가 방어 당일 감시종목 ({len(selected)}/{cap}종목)"
        ),
        "scanned_at": cur_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "hts_5d_overlap_4bar_defense",
        "recent_hts_groups": recent_group_names,
        "universe_counts": {
            "stage1_hts_overlap": len(stage1_list),
            "stage2_4bar_defense_passed": len(passed_candidates),
            "selected": len(selected),
        },
        "fail_counts": fail_counts,
        "codes": {m["code"]: m["name"] for m in selected},
        "aftermarket_codes": {m["code"]: m["name"] for m in selected},
        "krx_only_codes": {m["code"]: m["name"] for m in selected if not m.get("nxt_enabled")},
        "nxt_codes": {m["code"]: m["name"] for m in selected if m.get("nxt_enabled")},
        "candidates": selected,
    }

    print("\n" + "=" * 124)
    print(
        f" 🏆 [HTS 최근 {len(recent_group_names)}거래일 중첩 + 4봉전 양봉 시가/중심선 3일 방어 감시목록 ({len(selected)}종목)] "
        f"({payload['scanned_at']})"
    )
    print(f"    대상 날짜그룹: {', '.join(recent_group_names)} | 1차 중첩: {len(stage1_list)}개 ➔ 2차 방어 통과: {len(passed_candidates)}개 ➔ 최종 {len(selected)}개")
    if fail_counts:
        print(f"    2차 탈락 사유: {dict(sorted(fail_counts.items(), key=lambda kv: -kv[1]))}")
    print("-" * 124)
    for rk, m in enumerate(selected, start=1):
        live_tag = "방어중" if m["live_above_defense"] else "장중이탈주의"
        print(
            f" {rk:>2}. [{m['name']}({m['code']})][{m['market']}/{m['session_scope']}] "
            f"중첩:{m['overlap_count']}회({','.join(m['hts_groups'])}) | "
            f"현재:{m['close']:>8,.0f}({m['day_ret_pct']:+5.2f}%) | "
            f"4봉전({m['anchor_date']}) 시가:{m['anchor_open']:>8,.0f} · 중심:{m['anchor_midpoint']:>8,.0f} "
            f"➔ 방어선:{m['defense_line']:>8,.0f}({m['defense_margin_pct']:+5.2f}%/{live_tag}) | "
            f"3일최저종가:{m['min_3d_close']:>8,.0f} | 대금:{m['tv0_eok']:>6.0f}억"
        )
    print("=" * 124 + "\n")

    if not dry_run:
        _save_watchlist_files(payload, selected, json_path=TOP5_JSON_PATH, csv_path=TOP5_CSV_PATH)

    return payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="HTS 5거래일 중첩 + 4봉전 양봉 시가/중심선 3거래일 방어 감시종목 선별기")
    parser.add_argument("--top-n", type=int, default=10, help="최종 남길 당일 감시 종목 최대 수 (기본 10, 5~10 이내)")
    parser.add_argument("--lookback-days", type=int, default=5, help="최근 HTS 날짜 그룹 수 (기본 5)")
    parser.add_argument("--min-overlap", type=int, default=2, help="최소 중첩 횟수 (기본 2)")
    parser.add_argument("--hts-portfolio", type=str, default=None, help="HTS Portfolio.dat 경로 직접 지정")
    parser.add_argument("--skip-if-updated-today", action="store_true", help="금일 장 마감 후 이미 갱신된 경우 스킵")
    parser.add_argument("--dry-run", action="store_true", help="JSON/CSV 파일 미저장 테스트")
    args = parser.parse_args()

    run_hts_overlap_defense_scan(
        top_n=args.top_n,
        lookback_days=args.lookback_days,
        min_overlap=args.min_overlap,
        dry_run=args.dry_run,
        hts_portfolio_path=args.hts_portfolio,
        skip_if_updated_today=args.skip_if_updated_today,
    )
