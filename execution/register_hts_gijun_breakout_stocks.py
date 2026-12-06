"""
register_hts_gijun_breakout_stocks.py
====================================
키움 영웅문 HTS 관심종목(Portfolio.dat) 중 **11월·12월 날짜 그룹(11-XX, 12-XX)** 에
등록된 종목만을 대상으로 일봉을 분석하여:
  1) 현재(일봉 최신) 주가가 일봉 기준선 대비 -15.0% ~ +3.0% 범위 내에 근접해 있고
  2) 일봉 전체(조회 가능 범위) 이력에서 기준선과 세력선을 모두 상향 돌파했던 이력이 2회 이상인
종목을 추출하여 HTS 1번 관심종목 그룹(`Traidng` / `Traiding`, `[001]`)에 안전하게 등록합니다.
"""

from __future__ import annotations

import argparse
import configparser
import csv
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for p in (PROJECT_ROOT, CURRENT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from execution.scan_tomorrow_watchlist import (
    HTS_PORTFOLIO_GLOB,
    RealAPIAdapter,
    _clean_num,
    _clean_signed_num,
)

DEFAULT_ITEM_SUFFIX = ";;;14791151;0;1;0;0;0;2"
MAX_HTS_GROUP_ITEMS = 100
DEFAULT_TMP_DIR = os.path.join(PROJECT_ROOT, ".tmp")
DEFAULT_RESULT_JSON = os.path.join(DEFAULT_TMP_DIR, "hts_nov_dec_gijun_breakout_result.json")
DEFAULT_RESULT_CSV = os.path.join(DEFAULT_TMP_DIR, "hts_nov_dec_gijun_breakout_result.csv")
DEFAULT_HTS_IMPORT_CSV = os.path.join(DEFAULT_TMP_DIR, "traiding_100_hts.csv")
DEFAULT_HTS_CODES_ONLY_CSV = os.path.join(DEFAULT_TMP_DIR, "traiding_100_codes_only.csv")

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s")
logger = logging.getLogger("HTSGijunBreakoutRegistrar")


def normalize_krx_code(raw_code: Any) -> str:
    """
    키움 Portfolio.dat / REST API 종목코드를 6자리 KRX 코드로 정규화.
    숫자 6자리(005930)뿐 아니라 영숫자 6자리(0039P0, 0009K0, 0120G0 등)도 허용하며,
    BLANK 등 비종목 토큰은 빈 문자열 반환.
    """
    s = str(raw_code or "").strip().upper()
    for suffix in ("_AL", "_NX"):
        if s.endswith(suffix):
            s = s[: -len(suffix)]
    if s.startswith("A") and len(s) == 7 and re.fullmatch(r"[0-9A-Z]{6}", s[1:]):
        s = s[1:]
    if not s or s == "BLANK":
        return ""
    if re.fullmatch(r"[0-9][0-9A-Z]{5}", s):
        return s
    return ""


def is_nov_dec_date_group_name(gname: str) -> bool:
    """
    11월 또는 12월 날짜 그룹명 여부 판별.
    예: '11-06', '11-30', '12-01', '12-04', '11/17', '12월04일' -> True
    제외: '10월20%', '800억이상(9월)', '0510', '0513', 'Traidng', '반도체' -> False
    """
    name = str(gname or "").strip()
    if re.fullmatch(r"(?:11|12)[-/.](?:0[1-9]|[12]\d|3[01])", name):
        return True
    if re.fullmatch(r"(?:11|12)월(?:\s*(?:0?[1-9]|[12]\d|3[01])일?)?", name):
        return True
    return False


def _levenshtein_max1(a: str, b: str) -> bool:
    """길이가 같거나 1 차이인 두 소문자 문자열의 편집거리(또는 인접 문자 전위) <= 1 여부."""
    a = a.lower().strip()
    b = b.lower().strip()
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    # 인접 문자 전위 (e.g. traiding <-> traidng 같은 길이 1스왑 포함)
    if la == lb:
        diffs = [i for i in range(la) if a[i] != b[i]]
        if len(diffs) == 1:
            return True
        if len(diffs) == 2 and diffs[1] == diffs[0] + 1 and a[diffs[0]] == b[diffs[1]] and a[diffs[1]] == b[diffs[0]]:
            return True
        return False
    # 1글자 삽입/삭제
    short, long_s = (a, b) if la < lb else (b, a)
    i = j = mismatches = 0
    while i < len(short) and j < len(long_s):
        if short[i] == long_s[j]:
            i += 1
            j += 1
        else:
            mismatches += 1
            if mismatches > 1:
                return False
            j += 1
    return True


def _is_target_group_match(gname: str, target_group: str) -> bool:
    gn = str(gname or "").strip()
    tg = str(target_group or "").strip()
    if not gn or not tg:
        return False
    if gn.lower() == tg.lower():
        return True
    # 'Traiding' vs 'Traidng' 등 철자 1회 오타(편집거리<=1 또는 인접 2자 스왑) 허용
    if len(tg) >= 5 and _levenshtein_max1(gn, tg):
        return True
    # 'Traidng' <-> 'Traiding' 길이 1 삭제 + 스왑 케이스 보완 (문자 멀티셋 및 접두 4자 일치)
    gn_l, tg_l = gn.lower(), tg.lower()
    if len(gn_l) >= 5 and len(tg_l) >= 5 and gn_l[:4] == tg_l[:4]:
        # 공통 문자 유사도 (e.g. 'traidng' in 'traiding')
        if gn_l.rstrip("g") == tg_l.rstrip("g") or sorted(gn_l) == sorted(tg_l) or (
            abs(len(gn_l) - len(tg_l)) <= 1 and len(set(gn_l) ^ set(tg_l)) == 0
        ):
            return True
    return False


def resolve_target_hts_portfolio_path(
    explicit_path: Optional[str] = None,
    target_group: str = "Traiding",
) -> str:
    """
    키움 HTS Portfolio.dat 경로 탐색.
    여러 사용자 프로필이 있을 경우:
      1) 명시 경로가 있으면 해당 경로 사용
      2) target_group(예: Traiding/Traidng)과 11·12월 그룹을 모두 보유한 최신 파일 우선
      3) 없으면 가장 최근 수정된 Portfolio.dat 선택
    """
    if explicit_path:
        if not os.path.exists(explicit_path):
            raise FileNotFoundError(f"지정한 Portfolio.dat 경로가 존재하지 않습니다: {explicit_path}")
        return explicit_path

    candidates = [p for p in glob.glob(HTS_PORTFOLIO_GLOB) if os.path.isfile(p)]
    if not candidates:
        raise FileNotFoundError(f"키움 HTS Portfolio.dat 파일을 찾을 수 없습니다: {HTS_PORTFOLIO_GLOB}")

    scored: List[Tuple[int, float, int, str]] = []
    for path in candidates:
        has_target = 0
        has_nov_dec = 0
        try:
            with open(path, "r", encoding="cp949", errors="replace") as f:
                parser = configparser.RawConfigParser()
                parser.optionxform = str
                parser.read_file(f)
            for sec in parser.sections():
                if sec == "Version":
                    continue
                gname = parser.get(sec, "GName", fallback="").strip()
                if _is_target_group_match(gname, target_group):
                    has_target = 1
                if is_nov_dec_date_group_name(gname):
                    has_nov_dec = 1
        except Exception:
            pass
        st = os.stat(path)
        scored.append((has_target + has_nov_dec, float(st.st_mtime), int(st.st_size), path))

    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return scored[0][3]


def _read_ini_sections(portfolio_path: str) -> configparser.RawConfigParser:
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    with open(portfolio_path, "r", encoding="cp949", errors="replace") as f:
        parser.read_file(f)
    return parser


def load_nov_dec_hts_watchlist(
    portfolio_path: Optional[str] = None,
    target_group: str = "Traiding",
) -> Tuple[str, List[Dict[str, Any]], Dict[str, List[str]]]:
    """
    HTS Portfolio.dat에서 11월·12월 날짜 그룹만 읽어 종목별 소속 그룹 목록 반환.
    Returns:
        (resolved_path, groups_meta, code_to_groups)
    """
    resolved = resolve_target_hts_portfolio_path(portfolio_path, target_group=target_group)
    parser = _read_ini_sections(resolved)

    groups_meta: List[Dict[str, Any]] = []
    code_to_groups: Dict[str, List[str]] = {}

    for sec in parser.sections():
        if sec.strip().lower() == "version":
            continue
        gname = parser.get(sec, "GName", fallback="").strip()
        if not is_nov_dec_date_group_name(gname):
            continue
        gcode = parser.get(sec, "GCode", fallback="").strip()
        codes: List[str] = []
        seen_in_group = set()
        for k, v in parser.items(sec):
            if k in ("GName", "GCode", "Version", "ItemCnt"):
                continue
            token = str(v).split(";", 1)[0].strip()
            code = normalize_krx_code(token)
            if not code or code in seen_in_group:
                continue
            seen_in_group.add(code)
            codes.append(code)
        groups_meta.append(
            {
                "section": sec,
                "gcode": gcode,
                "name": gname,
                "count": len(codes),
                "codes": codes,
            }
        )

    # 최신 날짜 그룹이 앞에 오도록 정렬 (12-04 -> 12-01 -> 11-30 -> 11-06)
    groups_meta.sort(key=lambda g: g["name"], reverse=True)
    for gm in groups_meta:
        gname = gm["name"]
        for code in gm["codes"]:
            code_to_groups.setdefault(code, []).append(gname)

    return resolved, groups_meta, code_to_groups


def evaluate_daily_gijun_seryek_breakouts(
    df_daily: Optional[pd.DataFrame],
    dist_min_pct: float = -15.0,
    dist_max_pct: float = 3.0,
    min_breakouts: int = 2,
    min_gap_bars: int = 3,
    min_retest_dip_pct: float = 2.0,
    current_price: Optional[float] = None,
    as_of_date: Optional[str] = None,
) -> Dict[str, Any]:
    """
    일봉 기준선·세력선 계산 및 조건 판정:
      1) 최신 일봉 종가가 기준선 대비 [dist_min_pct, dist_max_pct] (-15.0% ~ +3.0%) 범위 내
      2) 일봉 이력에서 종가가 기준선과 세력선을 모두 돌파했던 이력이 min_breakouts (2회) 이상

    이격% = (종가 - 기준선) / 기준선 * 100.0
    돌파 이력 판정:
      - 기준선(theme_gijun)과 세력선(theme_seryek)이 모두 형성된 봉에서
        전일 대비 상승하며(close[t] > close[t-1])
        전일까지는 두 선을 모두 상회하지 못하다가(not prev_both_above)
        당일 두 선을 모두 상향 돌파한(close[t] > gijun[t] and close[t] > seryek[t]) 날을 탐색.
      - 하루 차이 초단기 1틱 횡보 노이즈(예: 0.1% 걸침 등락) 중복 카운트를 방지하기 위해
        직전 돌파 이후 `min_gap_bars`봉 이상 경과했거나 직전 상단 저항선 대비
        `min_retest_dip_pct`% 이상 눌림 후 재돌파한 경우만 독립 돌파 이력으로 카운트합니다.
    """
    empty: Dict[str, Any] = {
        "passed": False,
        "reason": "일봉데이터부족",
        "bar_count": 0,
        "bar_date": "",
        "close": 0.0,
        "day_ret_pct": 0.0,
        "gijun": 0.0,
        "seryek": 0.0,
        "dist_gijun_pct": 999.0,
        "dist_seryek_pct": 999.0,
        "in_gijun_zone": False,
        "both_breakout_count": 0,
        "both_breakout_raw_count": 0,
        "both_breakout_dates": [],
        "gijun_breakout_count": 0,
        "seryek_breakout_count": 0,
        "last_breakout_date": "",
        "today_tv_eok": 0.0,
    }
    if df_daily is None or len(df_daily) < 65:
        return empty

    df = df_daily.copy()
    df.columns = [str(col).lower() for col in df.columns]
    if "close" not in df.columns:
        empty["reason"] = "종가컬럼누락"
        return empty

    if "date" in df.columns:
        df["date"] = (
            df["date"]
            .astype(str)
            .str.replace("-", "", regex=False)
            .str.replace("/", "", regex=False)
            .str.strip()
            .str[:8]
        )
        df = df[df["date"].str.len() == 8]
        df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    else:
        df["date"] = [f"BAR{i:04d}" for i in range(len(df))]

    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = df.dropna(subset=["close"]).copy()
    df = df[df["close"] > 0].reset_index(drop=True)
    if len(df) < 65:
        return empty

    # 장중 실시간 현재가가 주어지고 오늘 봉이 아직 없을 때만 오늘 봉으로 보강 (장마감 후에는 ka10081 일봉 종가 유지)
    today_str = (as_of_date or datetime.now().strftime("%Y%m%d")).replace("-", "").replace("/", "").strip()[:8]
    last_dt = str(df["date"].iloc[-1])
    if current_price is not None and float(current_price) > 0 and last_dt != today_str:
        new_row = {col: np.nan for col in df.columns}
        new_row["date"] = today_str
        new_row["close"] = float(current_price)
        df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)

    close_s = df["close"].astype(float).reset_index(drop=True)
    dates = df["date"].astype(str).tolist()

    sma5 = close_s.rolling(5).mean()
    sma20 = close_s.rolling(20).mean()
    sma60 = close_s.rolling(60).mean()

    jeongbae = (sma5 > sma20) & (sma20 > sma60) & (sma5 > sma60)
    k_s = pd.Series(np.where(jeongbae, close_s, np.nan), index=close_s.index).ffill()
    is_peak = (k_s.shift(2) < k_s.shift(1)) & (k_s.shift(1) > k_s)
    gijun_s = pd.Series(np.where(is_peak, k_s.shift(1), np.nan), index=close_s.index).ffill()

    cross_up_seryek = (sma5.shift(1) <= gijun_s.shift(1)) & (sma5 > gijun_s)
    seryek_s = pd.Series(np.where(cross_up_seryek, sma5, np.nan), index=close_s.index).ffill()

    c_now = float(close_s.iloc[-1])
    prev_c_now = float(close_s.iloc[-2]) if len(close_s) >= 2 else c_now
    day_ret_pct = ((c_now - prev_c_now) / prev_c_now * 100.0) if prev_c_now > 0 else 0.0

    g_now = float(gijun_s.iloc[-1]) if pd.notna(gijun_s.iloc[-1]) else 0.0
    s_now = float(seryek_s.iloc[-1]) if pd.notna(seryek_s.iloc[-1]) else 0.0

    today_tv_eok = 0.0
    if "trde_prica" in df.columns and pd.notna(df["trde_prica"].iloc[-1]):
        today_tv_eok = abs(float(df["trde_prica"].iloc[-1])) / 100.0
    elif "volume" in df.columns and pd.notna(df["volume"].iloc[-1]):
        today_tv_eok = (c_now * abs(float(df["volume"].iloc[-1]))) / 100_000_000.0

    if g_now <= 0:
        empty.update({
            "reason": "기준선미형성",
            "bar_count": len(df),
            "bar_date": dates[-1],
            "close": round(c_now, 2),
            "day_ret_pct": round(day_ret_pct, 2),
            "today_tv_eok": round(today_tv_eok, 1),
        })
        return empty

    dist_gijun_pct = (c_now - g_now) / g_now * 100.0
    dist_seryek_pct = ((c_now - s_now) / s_now * 100.0) if s_now > 0 else 999.0

    # 전체 일봉 구간에서 기준선·세력선 돌파 이력 집계
    raw_both_indices: List[int] = []
    distinct_both_indices: List[int] = []
    gijun_cross_cnt = 0
    seryek_cross_cnt = 0

    g_arr = gijun_s.to_numpy(dtype=float)
    s_arr = seryek_s.to_numpy(dtype=float)
    c_arr = close_s.to_numpy(dtype=float)

    both_above = np.isfinite(g_arr) & (g_arr > 0) & np.isfinite(s_arr) & (s_arr > 0) & (c_arr > g_arr) & (c_arr > s_arr)

    min_c_since_last = float("inf")
    last_distinct_idx = -999
    last_distinct_upper = 0.0

    for i in range(1, len(c_arr)):
        c_i, c_prev = c_arr[i], c_arr[i - 1]
        g_i, g_prev = g_arr[i], g_arr[i - 1]
        s_i, s_prev = s_arr[i], s_arr[i - 1]

        if last_distinct_idx >= 0 and c_i < min_c_since_last:
            min_c_since_last = c_i

        if np.isfinite(g_prev) and g_prev > 0 and np.isfinite(g_i) and g_i > 0:
            if c_prev <= g_prev and c_i > g_i and c_i > c_prev:
                gijun_cross_cnt += 1
        if np.isfinite(s_prev) and s_prev > 0 and np.isfinite(s_i) and s_i > 0:
            if c_prev <= s_prev and c_i > s_i and c_i > c_prev:
                seryek_cross_cnt += 1

        # 두 선을 모두 상향 돌파(both_above: False -> True) 판정
        if both_above[i] and not both_above[i - 1] and c_i > c_prev:
            # 첫 세력선 탄생일(s_prev NaN -> s_i 유효)도 기준선이 이미 존재했다면 1차 돌파 이력으로 포함
            if np.isfinite(g_prev) and g_prev > 0:
                raw_both_indices.append(i)
                cur_upper = max(g_i, s_i)
                if last_distinct_idx < 0:
                    distinct_both_indices.append(i)
                    last_distinct_idx = i
                    last_distinct_upper = cur_upper
                    min_c_since_last = c_i
                else:
                    bars_elapsed = i - last_distinct_idx
                    had_dip = (
                        last_distinct_upper > 0
                        and min_c_since_last <= last_distinct_upper * (1.0 - float(min_retest_dip_pct) / 100.0)
                    )
                    if bars_elapsed >= int(min_gap_bars) or had_dip:
                        distinct_both_indices.append(i)
                        last_distinct_idx = i
                        last_distinct_upper = cur_upper
                        min_c_since_last = c_i

    in_gijun_zone = bool(float(dist_min_pct) <= dist_gijun_pct <= float(dist_max_pct))
    has_seryek = bool(s_now > 0)
    both_breakout_count = len(distinct_both_indices)
    both_breakout_dates = [dates[idx] for idx in distinct_both_indices]

    passed = bool(has_seryek and in_gijun_zone and both_breakout_count >= int(min_breakouts))
    fails: List[str] = []
    if not has_seryek:
        fails.append("세력선미형성")
    if not in_gijun_zone:
        fails.append(f"기준선이격범위밖({dist_gijun_pct:+.2f}%)")
    if both_breakout_count < int(min_breakouts):
        fails.append(f"기준·세력선돌파이력부족({both_breakout_count}회<{min_breakouts}회)")

    return {
        "passed": passed,
        "reason": "통과" if passed else ", ".join(fails),
        "bar_count": len(df),
        "bar_date": dates[-1],
        "close": round(c_now, 2),
        "day_ret_pct": round(day_ret_pct, 2),
        "gijun": round(g_now, 2),
        "seryek": round(s_now, 2),
        "dist_gijun_pct": round(dist_gijun_pct, 2),
        "dist_seryek_pct": round(dist_seryek_pct, 2),
        "in_gijun_zone": in_gijun_zone,
        "both_breakout_count": both_breakout_count,
        "both_breakout_raw_count": len(raw_both_indices),
        "both_breakout_dates": both_breakout_dates,
        "gijun_breakout_count": gijun_cross_cnt,
        "seryek_breakout_count": seryek_cross_cnt,
        "last_breakout_date": both_breakout_dates[-1] if both_breakout_dates else "",
        "today_tv_eok": round(today_tv_eok, 1),
    }


def _fetch_batch_quotes_and_names(client: RealAPIAdapter, codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """ka10095 50종목 일괄 조회로 종목명·전일비 등락률·거래대금을 한 번에 수집."""
    quotes: Dict[str, Dict[str, Any]] = {}
    stock_info_api = getattr(getattr(client, "real_client", None), "stock_info_api", None)
    if stock_info_api is None or not codes:
        return quotes

    for idx in range(0, len(codes), 50):
        chunk = codes[idx : idx + 50]
        try:
            res = stock_info_api.watchlist_stock_information_request_ka10095(stock_code="|".join(chunk))
            if not res or res.get("return_code", 0) != 0:
                continue
            for item in res.get("atn_stk_infr") or []:
                code = normalize_krx_code(item.get("stk_cd", ""))
                if not code:
                    continue
                quotes[code] = {
                    "name": str(item.get("stk_nm") or "").strip(),
                    "close": float(_clean_num(item.get("cur_prc") or item.get("clos_prc"))),
                    "day_ret_pct": float(_clean_signed_num(item.get("flu_rt")) or 0.0),
                    "trde_prica_eok": round(float(_clean_num(item.get("trde_prica"))) / 100.0, 1),
                }
        except Exception as e:
            logger.debug(f"ka10095 chunk 조회 예외({idx}): {e}")
    return quotes


def _detect_running_kiwoom_processes() -> List[str]:
    """영웅문 HTS 본체(nkrunlite.exe 등)가 실행 중인지 점검."""
    hits: List[str] = []
    try:
        res = subprocess.run(["tasklist"], capture_output=True, text=True, errors="replace", timeout=5)
        targets = ("nkrunlite.exe", "nkmini.exe", "ncstarter.exe", "khmini.exe", "nfstarter.exe", "hero4.exe")
        for line in res.stdout.splitlines():
            low = line.lower()
            for t in targets:
                if low.startswith(t):
                    hits.append(t)
    except Exception:
        pass
    return sorted(set(hits))


def _infer_default_item_suffix(lines: List[str]) -> str:
    counts: Counter = Counter()
    for line in lines:
        s = line.strip()
        if "=" not in s or s.startswith("["):
            continue
        k, v = s.split("=", 1)
        if not k.isdigit() or ";" not in v:
            continue
        tok, rest = v.split(";", 1)
        if tok.strip() and tok.strip().upper() != "BLANK":
            counts[";" + rest] += 1
    if counts:
        return counts.most_common(1)[0][0]
    return DEFAULT_ITEM_SUFFIX


def _find_target_section_bounds(
    lines: List[str],
    target_group: str = "Traiding",
    fallback_section: Optional[str] = "001",
) -> Tuple[int, int, str, str, str]:
    """
    Portfolio.dat 줄 리스트에서 target_group 섹션의 [start_idx, end_idx) 범위와 메타 반환.
    Returns: (start_idx, end_idx, section_name, gname, gcode)
    """
    sections: List[Tuple[int, int, str, str, str]] = []
    cur_sec = ""
    cur_start = -1
    cur_gname = ""
    cur_gcode = ""

    for i, raw in enumerate(lines):
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            if cur_sec:
                sections.append((cur_start, i, cur_sec, cur_gname, cur_gcode))
            cur_sec = s[1:-1].strip()
            cur_start = i
            cur_gname = ""
            cur_gcode = ""
        elif cur_sec and "=" in s:
            k, v = s.split("=", 1)
            if k.strip() == "GName":
                cur_gname = v.strip()
            elif k.strip() == "GCode":
                cur_gcode = v.strip()

    if cur_sec:
        sections.append((cur_start, len(lines), cur_sec, cur_gname, cur_gcode))

    # 1) 정확 일치
    for sec_tuple in sections:
        if sec_tuple[2].lower() == "version":
            continue
        if sec_tuple[3].lower() == target_group.strip().lower():
            return sec_tuple

    # 2) 오타 허용 일치 ('Traiding' <-> 'Traidng' 등)
    for sec_tuple in sections:
        if sec_tuple[2].lower() == "version":
            continue
        if _is_target_group_match(sec_tuple[3], target_group):
            return sec_tuple

    # 3) fallback 섹션([001]) 검사 — 이름이 유사할 때만 허용
    if fallback_section:
        for sec_tuple in sections:
            if sec_tuple[2] == fallback_section and _is_target_group_match(sec_tuple[3], target_group):
                return sec_tuple

    available = [f"[{s[2]}]({s[3]})" for s in sections if s[2].lower() != "version"]
    raise ValueError(f"대상 관심그룹 '{target_group}'을 Portfolio.dat에서 찾을 수 없습니다. 보유 그룹: {', '.join(available[:15])}")


def update_hts_portfolio_group(
    portfolio_path: str,
    target_group: str,
    codes: List[str],
    backup_dir: str = DEFAULT_TMP_DIR,
    max_items: int = MAX_HTS_GROUP_ITEMS,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Portfolio.dat의 다른 그룹은 1바이트도 건드리지 않고,
    [Version] Ver 값과 대상 그룹([001] Traidng 등)의 종목 목록만 안전하게 갱신합니다.
    """
    with open(portfolio_path, "rb") as bf:
        raw_bytes = bf.read()
    newline = "\r\n" if b"\r\n" in raw_bytes else "\n"
    text = raw_bytes.decode("cp949", errors="replace")
    lines = text.splitlines()

    suffix = _infer_default_item_suffix(lines)
    start_idx, end_idx, sec_name, gname, gcode = _find_target_section_bounds(lines, target_group=target_group)

    # 중복 제거 및 최대 100종목 제한 (영웅문 1그룹당 최대 100종목)
    deduped_codes: List[str] = []
    seen = set()
    for c in codes:
        nc = normalize_krx_code(c)
        if nc and nc not in seen:
            seen.add(nc)
            deduped_codes.append(nc)

    truncated = max(0, len(deduped_codes) - int(max_items))
    final_codes = deduped_codes[: int(max_items)]

    # 기존 Ver/Version 추출 후 +1 이상 증가
    old_ver = 0
    for ln in lines:
        s = ln.strip()
        if s.startswith("Ver=") or s.startswith("Version="):
            try:
                old_ver = max(old_ver, int(s.split("=", 1)[1].strip()))
            except ValueError:
                pass
    new_ver = max(old_ver + 1, int(time.time()))

    # [Version] 섹션의 Ver 값 갱신 + 대상 섹션 재구성
    new_section_lines = [
        f"[{sec_name}]",
        f"GName={gname}",
        f"GCode={gcode or sec_name}",
        f"Version={new_ver}",
        f"ItemCnt={len(final_codes)}",
    ]
    for idx, code in enumerate(final_codes):
        new_section_lines.append(f"{idx:03d}={code}{suffix}")

    updated_lines = lines[:start_idx] + new_section_lines + lines[end_idx:]
    in_ver_sec = False
    for idx, ln in enumerate(updated_lines):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            in_ver_sec = s[1:-1].strip().lower() == "version"
        elif in_ver_sec and s.startswith("Ver="):
            updated_lines[idx] = f"Ver={new_ver}"
            break

    backup_path = ""
    if not dry_run:
        os.makedirs(backup_dir, exist_ok=True)
        ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(backup_dir, f"Portfolio.dat.bak_{ts_tag}")
        shutil.copy2(portfolio_path, backup_path)

        out_text = newline.join(updated_lines) + (newline if text.endswith(("\n", "\r")) else "")
        with open(portfolio_path, "wb") as wf:
            wf.write(out_text.encode("cp949"))

        # 저장 직후 파서 무결성 왕복 검증
        verify_parser = _read_ini_sections(portfolio_path)
        assert verify_parser.get(sec_name, "GName").strip() == gname
        assert int(verify_parser.get(sec_name, "ItemCnt").strip()) == len(final_codes)
        for idx, code in enumerate(final_codes):
            written_tok = verify_parser.get(sec_name, f"{idx:03d}").split(";", 1)[0].strip()
            assert written_tok == code

    return {
        "portfolio_path": portfolio_path,
        "backup_path": backup_path,
        "section": sec_name,
        "gname": gname,
        "gcode": gcode,
        "registered_count": len(final_codes),
        "truncated_count": truncated,
        "registered_codes": final_codes,
        "new_version": new_ver,
        "dry_run": dry_run,
    }


def _sanitize_kiwoom_csv_cell(value: Any) -> str:
    """영웅문4 [0130] CSV 파서(단순 ',' 분할, 따옴표 미해제)에 안전하도록 쉼표·따옴표·개행을 제거합니다."""
    text = str(value or "").replace(",", " ").replace('"', "").replace("\r", " ").replace("\n", " ").strip()
    return text.encode("cp949", errors="replace").decode("cp949")


def _export_hts_import_csvs(
    candidates: List[Dict[str, Any]],
    registered_codes: List[str],
    hts_csv_path: str = DEFAULT_HTS_IMPORT_CSV,
    codes_only_csv_path: str = DEFAULT_HTS_CODES_ONLY_CSV,
) -> None:
    """
    영웅문4 [0130] 'Excel화일에서 관심종목 가져오기' (nkinterestmgr.dll) 호환 CP949 CSV 2종 생성 (최대 100종목):
      1) traiding_100_hts.csv        : 1행 헤더(스킵됨) + '순번,\\'종목코드,종목명,' (Col>=1, 선행 따옴표 ', 행말 쉼표 필수)
      2) traiding_100_codes_only.csv : 1행 헤더(스킵됨) + '순번,\\'종목코드,' (최소 2열 + 행말 쉼표 필수)
    """
    name_map = {str(c.get("code", "")): str(c.get("name", "")) for c in candidates if c.get("code")}
    rows = [
        (idx, code.lstrip("'"), _sanitize_kiwoom_csv_cell(name_map.get(code, code)))
        for idx, code in enumerate(registered_codes[:MAX_HTS_GROUP_ITEMS], start=1)
        if code
    ]

    for path in (hts_csv_path, codes_only_csv_path):
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)

    # nkinterestmgr.dll CSV 파서 규칙 (0x4dd6a~0x4e229 검증):
    # - 1행(헤더)은 무조건 건너뜀
    # - Find(',') 기반 분할이므로 마지막 열 뒤에도 반드시 ',' 필요
    # - 종목 컬럼 인덱스는 반드시 1 이상(> 0)이어야 인식됨 (0열 'BLANK' 제외)
    # - 숫자 종목코드는 선행 ' (예: '009580)가 있어야 Mid(1) 후 GetJongmokInfoAll 조회됨
    with open(hts_csv_path, "wb") as f2:
        lines2 = ["순번,종목코드,종목명,"]
        lines2.extend(f"{idx},'{code},{name}," for idx, code, name in rows)
        f2.write(("\r\n".join(lines2) + "\r\n").encode("cp949"))

    with open(codes_only_csv_path, "wb") as f1:
        lines1 = ["순번,종목코드,"]
        lines1.extend(f"{idx},'{code}," for idx, code, _ in rows)
        f1.write(("\r\n".join(lines1) + "\r\n").encode("cp949"))


def _export_results(
    payload: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    json_path: str = DEFAULT_RESULT_JSON,
    csv_path: str = DEFAULT_RESULT_CSV,
    hts_csv_path: str = DEFAULT_HTS_IMPORT_CSV,
    codes_only_csv_path: str = DEFAULT_HTS_CODES_ONLY_CSV,
) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
    with open(json_path, "w", encoding="utf-8") as jf:
        json.dump(payload, jf, ensure_ascii=False, indent=2)

    os.makedirs(os.path.dirname(os.path.abspath(csv_path)), exist_ok=True)
    headers = [
        "순위",
        "종목코드",
        "종목명",
        "현재가(종가)",
        "등락률(%)",
        "일봉기준선",
        "기준선이격(%)",
        "일봉세력선",
        "세력선이격(%)",
        "기준·세력선돌파횟수",
        "최근돌파일",
        "돌파일목록",
        "당일거래대금(억)",
        "11·12월관심그룹",
    ]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as cf:
        writer = csv.writer(cf)
        writer.writerow(headers)
        for rank, item in enumerate(candidates, start=1):
            writer.writerow([
                rank,
                item["code"],
                item["name"],
                int(round(item["close"])),
                item["day_ret_pct"],
                round(item["gijun"], 2),
                item["dist_gijun_pct"],
                round(item["seryek"], 2),
                item["dist_seryek_pct"],
                item["both_breakout_count"],
                item["last_breakout_date"],
                ", ".join(item["both_breakout_dates"]),
                item["today_tv_eok"],
                ", ".join(item["hts_groups"]),
            ])

    registered = (payload.get("hts_update") or {}).get("registered_codes") or [c["code"] for c in candidates[:MAX_HTS_GROUP_ITEMS]]
    _export_hts_import_csvs(
        candidates,
        registered,
        hts_csv_path=hts_csv_path,
        codes_only_csv_path=codes_only_csv_path,
    )


def restore_from_saved_json(
    json_path: str = DEFAULT_RESULT_JSON,
    portfolio_path: Optional[str] = None,
    target_group: str = "Traiding",
    max_items: int = MAX_HTS_GROUP_ITEMS,
    dry_run: bool = False,
    hts_csv_path: str = DEFAULT_HTS_IMPORT_CSV,
    codes_only_csv_path: str = DEFAULT_HTS_CODES_ONLY_CSV,
) -> Dict[str, Any]:
    """기존 스캔 결과 JSON을 재사용해 API 재조회 없이 Portfolio.dat 및 영웅문 CSV 불러오기 파일을 즉시 갱신합니다."""
    if not os.path.exists(json_path):
        raise FileNotFoundError(f"저장된 스캔 결과 JSON이 없습니다: {json_path}")
    with open(json_path, "r", encoding="utf-8") as jf:
        payload = json.load(jf)
    candidates = payload.get("candidates") or []
    codes = [c.get("code", "") for c in candidates if c.get("code")]
    resolved = resolve_target_hts_portfolio_path(portfolio_path, target_group=target_group)
    running_hts = _detect_running_kiwoom_processes()
    update_info = update_hts_portfolio_group(
        portfolio_path=resolved,
        target_group=target_group,
        codes=codes,
        max_items=max_items,
        dry_run=dry_run,
    )
    _export_hts_import_csvs(
        candidates,
        update_info["registered_codes"],
        hts_csv_path=hts_csv_path,
        codes_only_csv_path=codes_only_csv_path,
    )
    logger.info(
        f" ♻️ JSON 복원 등록 완료: [{update_info['section']}] '{update_info['gname']}' "
        f"{update_info['registered_count']}종목 -> {resolved} (실행 중 HTS: {running_hts or '없음'})"
    )
    logger.info(f" 📄 영웅문 [0130] CSV 불러오기 파일: {hts_csv_path} / {codes_only_csv_path}")
    return {
        "running_kiwoom_processes": running_hts,
        "hts_update": update_info,
        "hts_csv_path": hts_csv_path,
        "codes_only_csv_path": codes_only_csv_path,
    }


def _fetch_daily_candles_with_retry(
    client: RealAPIAdapter,
    code: str,
    max_attempts: int = 3,
    base_backoff_sec: float = 0.8,
) -> pd.DataFrame:
    """일시적 연결 끊김(WinError 10054) 등으로 빈 DataFrame 반환 시 백오프 후 재시도."""
    for attempt in range(1, int(max_attempts) + 1):
        try:
            df_daily = client.get_daily_candles(code)
            if df_daily is not None and not df_daily.empty:
                return df_daily
        except Exception as e:
            logger.debug(f"일봉 조회 예외 ({code}, {attempt}/{max_attempts}): {e}")
        if attempt < int(max_attempts):
            time.sleep(float(base_backoff_sec) * attempt)
    return pd.DataFrame()


def run_hts_nov_dec_gijun_breakout_registration(
    portfolio_path: Optional[str] = None,
    target_group: str = "Traiding",
    dist_min_pct: float = -15.0,
    dist_max_pct: float = 3.0,
    min_breakouts: int = 2,
    min_gap_bars: int = 3,
    min_retest_dip_pct: float = 2.0,
    max_items: int = MAX_HTS_GROUP_ITEMS,
    dry_run: bool = False,
    json_path: str = DEFAULT_RESULT_JSON,
    csv_path: str = DEFAULT_RESULT_CSV,
) -> Dict[str, Any]:
    start_ts = time.time()
    running_hts = _detect_running_kiwoom_processes()
    if running_hts:
        logger.warning(f"⚠️ 키움 HTS 프로세스 실행 감지({', '.join(running_hts)}) — 종료 시 메모리상 관심종목으로 덮어쓸 수 있습니다.")

    resolved_path, groups_meta, code_to_groups = load_nov_dec_hts_watchlist(
        portfolio_path=portfolio_path,
        target_group=target_group,
    )
    all_codes = list(code_to_groups.keys())
    logger.info("=" * 78)
    logger.info(
        f" 📁 HTS 11·12월 그룹 로드 완료: {len(groups_meta)}개 그룹 ({', '.join(g['name'] for g in groups_meta)})"
    )
    logger.info(
        f" 📋 중복 제거 유니버스: {len(all_codes)}종목 | 조건: 기준선 이격 {dist_min_pct:+.1f}%~{dist_max_pct:+.1f}% & "
        f"기준·세력선 돌파 {min_breakouts}회+ -> '{target_group}' 등록"
    )
    logger.info(f" 📄 대상 파일: {resolved_path}")
    logger.info("=" * 78)

    client = RealAPIAdapter()
    quotes = _fetch_batch_quotes_and_names(client, all_codes)
    logger.info(f" 💬 ka10095 일괄 시세/종목명 수신: {len(quotes)}/{len(all_codes)}종목")

    matched: List[Dict[str, Any]] = []
    zone_only: List[Dict[str, Any]] = []
    fail_counts: Counter = Counter()
    api_empty_codes: List[str] = []

    for idx, code in enumerate(all_codes, start=1):
        q = quotes.get(code) or {}
        name = q.get("name") or code
        df_daily = _fetch_daily_candles_with_retry(client, code, max_attempts=3, base_backoff_sec=0.8)
        if df_daily is None or df_daily.empty:
            api_empty_codes.append(code)
            fail_counts["일봉조회실패"] += 1
            continue

        res = evaluate_daily_gijun_seryek_breakouts(
            df_daily,
            dist_min_pct=dist_min_pct,
            dist_max_pct=dist_max_pct,
            min_breakouts=min_breakouts,
            min_gap_bars=min_gap_bars,
            min_retest_dip_pct=min_retest_dip_pct,
        )
        if res["passed"]:
            item = {
                "code": code,
                "name": name,
                "hts_groups": code_to_groups.get(code, []),
                **res,
            }
            if q.get("day_ret_pct") is not None and res["day_ret_pct"] == 0.0:
                item["day_ret_pct"] = round(float(q["day_ret_pct"]), 2)
            matched.append(item)
            logger.info(
                f"  ✅ [{idx:3d}/{len(all_codes)}] {name}({code}) | 종가:{res['close']:,.0f}({item['day_ret_pct']:+.2f}%) | "
                f"기준:{res['gijun']:,.0f}({res['dist_gijun_pct']:+.2f}%) | 세력:{res['seryek']:,.0f}({res['dist_seryek_pct']:+.2f}%) | "
                f"돌파:{res['both_breakout_count']}회({res['last_breakout_date']})"
            )
        else:
            for part in str(res.get("reason", "")).split(", "):
                tag = part.split("(")[0].strip()
                if tag:
                    fail_counts[tag] += 1
            if res.get("in_gijun_zone"):
                zone_only.append(
                    {
                        "code": code,
                        "name": name,
                        "dist_gijun_pct": res["dist_gijun_pct"],
                        "both_breakout_count": res["both_breakout_count"],
                        "hts_groups": code_to_groups.get(code, []),
                    }
                )
        if idx % 100 == 0:
            logger.info(f" ... 진행 {idx}/{len(all_codes)}종목 (현재 통과 {len(matched)}종목)")

    # 정렬: 기준선 근접도(절대이격도 오름차순) + 돌파횟수 내림차순 + 소속 11·12월 그룹수 내림차순
    matched.sort(
        key=lambda x: (
            abs(float(x["dist_gijun_pct"])),
            -int(x["both_breakout_count"]),
            -len(x["hts_groups"]),
            -float(x["today_tv_eok"]),
        )
    )

    update_info = update_hts_portfolio_group(
        portfolio_path=resolved_path,
        target_group=target_group,
        codes=[m["code"] for m in matched],
        max_items=max_items,
        dry_run=dry_run,
    )

    elapsed = round(time.time() - start_ts, 1)
    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": elapsed,
        "portfolio_path": resolved_path,
        "running_kiwoom_processes": running_hts,
        "source_groups": [{"name": g["name"], "gcode": g["gcode"], "count": g["count"]} for g in groups_meta],
        "universe_unique_count": len(all_codes),
        "criteria": {
            "dist_gijun_min_pct": dist_min_pct,
            "dist_gijun_max_pct": dist_max_pct,
            "min_breakouts": min_breakouts,
            "min_gap_bars": min_gap_bars,
            "min_retest_dip_pct": min_retest_dip_pct,
        },
        "matched_count": len(matched),
        "zone_only_rejected_count": len(zone_only),
        "fail_counts": dict(fail_counts),
        "api_empty_codes": api_empty_codes,
        "hts_update": update_info,
        "candidates": matched,
    }
    _export_results(payload, matched, json_path=json_path, csv_path=csv_path)

    logger.info("=" * 78)
    logger.info(
        f" 🎉 완료 ({elapsed:.1f}초): 11·12월 {len(all_codes)}종목 중 {len(matched)}종목 선정 -> "
        f"[{update_info['section']}] '{update_info['gname']}' {update_info['registered_count']}종목 "
        f"{'(DRY-RUN)' if dry_run else '등록 완료'}"
    )
    if update_info["truncated_count"] > 0:
        logger.warning(f" ⚠️ 영웅문 그룹 100종목 상한으로 {update_info['truncated_count']}종목은 CSV/JSON에만 저장되었습니다.")
    if update_info["backup_path"]:
        logger.info(f" 💾 원본 백업: {update_info['backup_path']}")
    logger.info(f" 📄 상세 리포트: {json_path} / {csv_path}")
    logger.info(f" 📊 탈락 사유 분포: {dict(fail_counts)}")
    logger.info("=" * 78)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="HTS 11·12월 관심종목 일봉 기준선 근접 + 기준·세력선 2회+ 돌파 등록기")
    parser.add_argument("--hts-portfolio", type=str, default=None, help="Portfolio.dat 경로 직접 지정")
    parser.add_argument("--target-group", type=str, default="Traiding", help="등록할 대상 관심그룹 이름 (기본 Traiding)")
    parser.add_argument("--dist-min", type=float, default=-15.0, help="기준선 이격 하한 %% (기본 -15.0)")
    parser.add_argument("--dist-max", type=float, default=3.0, help="기준선 이격 상한 %% (기본 3.0)")
    parser.add_argument("--min-breakouts", type=int, default=2, help="기준선+세력선 최소 돌파 이력 횟수 (기본 2)")
    parser.add_argument("--min-gap-bars", type=int, default=3, help="독립 돌파 간 최소 거래일 간격 (기본 3)")
    parser.add_argument("--max-items", type=int, default=MAX_HTS_GROUP_ITEMS, help="HTS 그룹 최대 등록 종목 수 (기본 100)")
    parser.add_argument("--dry-run", action="store_true", help="Portfolio.dat 수정 없이 스캔 및 리포트만 생성")
    parser.add_argument("--restore-from-json", action="store_true", help="직전 스캔 JSON 결과로 API 재조회 없이 Portfolio.dat 즉시 재적용")
    args = parser.parse_args()

    if args.restore_from_json:
        restore_from_saved_json(
            portfolio_path=args.hts_portfolio,
            target_group=args.target_group,
            max_items=args.max_items,
            dry_run=args.dry_run,
        )
        return

    run_hts_nov_dec_gijun_breakout_registration(
        portfolio_path=args.hts_portfolio,
        target_group=args.target_group,
        dist_min_pct=args.dist_min,
        dist_max_pct=args.dist_max,
        min_breakouts=args.min_breakouts,
        min_gap_bars=args.min_gap_bars,
        max_items=args.max_items,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
