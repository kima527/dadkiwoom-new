"""
scan_tomorrow_watchlist.py - 일봉 급등관문고가선 + 수급폭발 양봉 내일 공략주 스캐너
====================================================================================
[선별 조건 (일봉 기준)]
1. 급등관문고가선 (TEMA5-TEMA20 CrossUp 시점 고가 HH) 대비 종가 이격: -5.0% ~ +5.0%
2. 수급 = (H + L + O + C) / 4 * V / 100_000_000 (억원) >= 20.0
3. 양봉: O < C
4. 강한 양봉 몸통: (C - O) > (H - C) * 1.2
5. 수급 폭증: 수급 >= (수급(1) + 수급(2)) / 2 * 3

실행 후 통과 종목을 execution/tomorrow_watchlist.json 에 NXT / KRX 구분하여 자동 저장하며,
swing_60m_bot.py 가 target_date 도래 시(또는 --watchlist 지정 시) 무마커(0주) 60분봉 로직으로 매매합니다.
"""

import os
import re
import sys
import csv
import glob
import json
import time
import logging
import configparser
import importlib.util
from datetime import datetime, timedelta, time as dtime
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
MOVING_AVERAGE_TRAID = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")

for p in [PROJECT_ROOT, CURRENT_DIR, MOVING_AVERAGE_TRAID, REAL_TRADING_PATH]:
    if os.path.exists(p) and p not in sys.path:
        sys.path.insert(0, p)

# real trading/config.py 를 sys.modules['config']에 바인딩 (RealAPIAdapter 로드 전 필수)
_real_cfg_path = os.path.join(REAL_TRADING_PATH, "config.py")
if os.path.exists(_real_cfg_path):
    _real_spec = importlib.util.spec_from_file_location("config", _real_cfg_path)
    _real_cfg_mod = importlib.util.module_from_spec(_real_spec)
    sys.modules["config"] = _real_cfg_mod
    _real_spec.loader.exec_module(_real_cfg_mod)

from execution.indicators import (
    evaluate_60m_seryek_breakout_setup,
    evaluate_daily_gate_high_supply_setup,
    evaluate_daily_gate_to_gijun_setup,
)
from real_api_adapter import RealAPIAdapter

try:
    import yfinance as yf
except ImportError:
    yf = None

TOMORROW_WATCHLIST_PATH = os.path.join(CURRENT_DIR, "tomorrow_watchlist.json")
SWING_WATCHLIST_PATH = os.path.join(CURRENT_DIR, "swing_60m_watchlist.json")
HTS_PORTFOLIO_GLOB = r"C:\KiwoomHero*\user\*\Portfolio.dat"

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s")
logger = logging.getLogger("TomorrowWatchlistScanner")

EXCLUDE_KEYWORDS = (
    "KODEX", "TIGER", "KBSTAR", "KINDEX", "ARIRANG", "KOSEF", "HANARO",
    "ACE", "ETN", "ETF", "스팩", "SOL", "인버스", "레버리지", "선물", "KOACT",
    "TIMEFOLIO", "WOORI", "히어로즈", "PLUS", "WON", "2X", "3X", "KRX", "합병",
    "RISE", "리츠", "VIX", "채권", "액티브", "KIWOOM", "BNK", "FOCUS", "TREX",
    "KTOP", "SMART", "마이티", "파워", "커버드콜",
)
EXCLUDE_PREFIXES = (
    "KODEX", "TIGER", "KBSTAR", "KINDEX", "ARIRANG", "KOSEF", "HANARO",
    "ACE", "SOL", "KOACT", "TIMEFOLIO", "WOORI", "RISE", "PLUS", "WON",
    "KIWOOM", "BNK", "1Q", "HK ", "FOCUS", "TREX", "KTOP", "VITA",
    "히어로즈", "마이티", "파워", "SMART", "ITF",
)
EXCLUDE_STATE_TOKENS = ("거래정지", "관리종목", "정리매매", "투자위험")


def normalize_code(code: Any) -> str:
    clean = str(code or "").replace("_AL", "").replace("_NX", "").strip()
    if clean.startswith("A") and len(clean) == 7:
        clean = clean[1:]
    if clean.isdigit() and len(clean) < 6:
        clean = clean.zfill(6)
    return clean


def resolve_target_date(now_dt: Optional[datetime] = None, force_today: bool = False) -> str:
    """장전(08:55 이전) 실행 시 당일, 장중/장후 실행 시 다음 영업일(YYYYMMDD) 반환"""
    dt = now_dt or datetime.now()
    if force_today and dt.weekday() < 5:
        return dt.strftime("%Y%m%d")
    if dt.weekday() < 5 and dt.time() < dtime(8, 55, 0):
        return dt.strftime("%Y%m%d")
    nxt = dt + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt.strftime("%Y%m%d")


def _clean_num(val: Any) -> float:
    if val is None:
        return 0.0
    s = str(val).replace(",", "").strip()
    if not s:
        return 0.0
    try:
        return abs(float(s))
    except (TypeError, ValueError):
        return 0.0


def _load_known_venues() -> Dict[str, str]:
    venues: Dict[str, str] = {}
    if os.path.exists(SWING_WATCHLIST_PATH):
        try:
            with open(SWING_WATCHLIST_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            for c in (data.get("krx_only_codes") or {}):
                venues[normalize_code(c)] = "KRX"
            for c in (data.get("nxt_codes") or {}):
                venues[normalize_code(c)] = "NXT"
        except Exception:
            pass
    return venues


def collect_market_stocks(client: RealAPIAdapter) -> Dict[str, Dict[str, Any]]:
    """코스피/코스닥 보통주 유니버스 수집 (ETF/ETN/스팩/우선주/관리종목 제외)"""
    stocks: Dict[str, Dict[str, Any]] = {}
    for market_type, yf_suffix in (("0", ".KS"), ("10", ".KQ")):
        try:
            res = client.real_client.stock_info_api.stock_information_list_request_ka10099(
                market_type=market_type
            )
            items = (res or {}).get("list") or []
            for item in items:
                code = normalize_code(item.get("code", ""))
                name = str(item.get("name", "") or "").strip()
                name_up = name.upper()
                state = str(item.get("state", "") or "").strip()
                company_cls = str(item.get("companyClassName", "") or "").upper()
                up_name = str(item.get("upName", "") or "").upper()
                if not code or len(code) != 6 or not code.isalnum() or not name:
                    continue
                if "ETF" in company_cls or "ETN" in company_cls or "ETF" in up_name or "ETN" in up_name:
                    continue
                if any(kw in name_up for kw in EXCLUDE_KEYWORDS):
                    continue
                if any(name_up.startswith(px) for px in EXCLUDE_PREFIXES):
                    continue
                if name.endswith(("우", "우B", "우C", "우(전환)")) or "(우)" in name:
                    continue
                if any(tok in state for tok in EXCLUDE_STATE_TOKENS):
                    continue
                stocks[code] = {
                    "code": code,
                    "name": name,
                    "yf_ticker": f"{code}{yf_suffix}",
                    "market": "KOSPI" if market_type == "0" else "KOSDAQ",
                }
        except Exception as e:
            logger.warning(f"종목 마스터 조회 실패(market={market_type}): {e}")
    return stocks


def _prescreen_with_ka10095(
    client: RealAPIAdapter, stocks: Dict[str, Dict[str, Any]], min_supply_buffer_eok: float
) -> Tuple[set, bool]:
    """ka10095 50종목 일괄 시세를 이용한 초고속 1차 필터"""
    codes = list(stocks.keys())
    shortlist: set = set()
    ohlcv_hits = 0
    chunk_size = 50
    total_chunks = (len(codes) + chunk_size - 1) // chunk_size

    for idx in range(0, len(codes), chunk_size):
        chunk = codes[idx: idx + chunk_size]
        try:
            res = client.real_client.stock_info_api.watchlist_stock_information_request_ka10095(
                stock_code="|".join(chunk)
            )
            if not res or res.get("return_code", 0) != 0:
                continue
            for item in (res.get("atn_stk_infr") or []):
                cc = normalize_code(item.get("stk_cd", ""))
                if cc not in stocks:
                    continue
                o = _clean_num(item.get("open_pric") or item.get("open_prc") or item.get("opn_prc"))
                h = _clean_num(item.get("high_pric") or item.get("high_prc") or item.get("hg_prc"))
                l = _clean_num(item.get("low_pric") or item.get("low_prc") or item.get("lw_prc"))
                c = _clean_num(item.get("cur_prc") or item.get("clos_prc"))
                v = _clean_num(item.get("trde_qty"))
                trde_prica_m = _clean_num(item.get("trde_prica"))

                if o > 0 and h > 0 and l > 0 and c > 0 and v > 0:
                    ohlcv_hits += 1
                    est_supply = ((h + l + o + c) / 4.0) * v / 1e8
                    if c > o and max(est_supply, trde_prica_m / 100.0) >= min_supply_buffer_eok:
                        shortlist.add(cc)
                elif c > 0 and trde_prica_m / 100.0 >= min_supply_buffer_eok:
                    ohlcv_hits += 1
                    shortlist.add(cc)
        except Exception as e:
            logger.debug(f"ka10095 청크({idx}) 조회 예외: {e}")

        if (idx // chunk_size + 1) % 15 == 0:
            logger.info(f"  1차 시세 스캔(ka10095): [{idx // chunk_size + 1}/{total_chunks}] 진행 중 (후보 {len(shortlist)}개)")

    has_ohlcv = ohlcv_hits >= min(50, max(10, len(codes) // 10))
    logger.info(f"  1차 시세 스캔(ka10095) 완료: 유효시세 {ohlcv_hits}/{len(codes)}종목 ➔ 1차 후보 {len(shortlist)}개")
    return shortlist, has_ohlcv


def _collect_rank_candidates(client: RealAPIAdapter, stocks: Dict[str, Dict[str, Any]]) -> set:
    """거래대금 상위(ka10032) + 등락률 상위(ka10027) 종목 보강 수집"""
    picks: set = set()
    for m_tp in ("001", "101", "000"):
        try:
            for c in client.real_client.get_top_trading_value_stocks(market_type=m_tp, limit=150):
                cc = normalize_code(c)
                if cc in stocks:
                    picks.add(cc)
        except Exception:
            pass
    for m_tp in ("001", "101"):
        try:
            rates = client.real_client.get_top_fluctuation_stocks_with_rates(market_type=m_tp, limit=150)
            for c, rt in (rates or {}).items():
                cc = normalize_code(c)
                if cc in stocks and float(rt or 0.0) > 0:
                    picks.add(cc)
        except Exception:
            pass
    return picks


def _prescreen_with_yfinance(stocks: Dict[str, Dict[str, Any]], min_supply_buffer_eok: float) -> set:
    """yfinance 배치로 당일 양봉·수급 후보 1차 추리기"""
    if yf is None:
        return set()
    shortlist: set = set()
    tickers = [info["yf_ticker"] for info in stocks.values()]
    t_map = {info["yf_ticker"]: code for code, info in stocks.items()}
    batch_size = 150

    for i in range(0, len(tickers), batch_size):
        batch = tickers[i: i + batch_size]
        try:
            df = yf.download(batch, period="5d", progress=False, threads=True)
            if df is None or df.empty or "Close" not in df:
                continue
            close_df = df["Close"]
            open_df = df["Open"]
            high_df = df["High"]
            low_df = df["Low"]
            vol_df = df["Volume"]

            if isinstance(close_df, pd.Series) and len(batch) == 1:
                tk = batch[0]
                s_c = close_df.dropna()
                if len(s_c) >= 1:
                    last_dt = s_c.index[-1]
                    o = float(open_df.get(last_dt, 0.0) or 0.0)
                    h = float(high_df.get(last_dt, 0.0) or 0.0)
                    l = float(low_df.get(last_dt, 0.0) or 0.0)
                    c = float(s_c.iloc[-1] or 0.0)
                    v = float(vol_df.get(last_dt, 0.0) or 0.0)
                    if o > 0 and c > o and v > 0:
                        est_sup = ((h + l + o + c) / 4.0) * v / 1e8
                        if est_sup >= min_supply_buffer_eok:
                            shortlist.add(t_map[tk])
                continue

            for tk in batch:
                if tk not in close_df.columns:
                    continue
                s_c = close_df[tk].dropna()
                if len(s_c) < 1:
                    continue
                last_dt = s_c.index[-1]
                o = float(open_df[tk].get(last_dt, 0.0) or 0.0)
                h = float(high_df[tk].get(last_dt, 0.0) or 0.0)
                l = float(low_df[tk].get(last_dt, 0.0) or 0.0)
                c = float(s_c.iloc[-1] or 0.0)
                v = float(vol_df[tk].get(last_dt, 0.0) or 0.0)
                if o > 0 and c > o and v > 0:
                    est_sup = ((h + l + o + c) / 4.0) * v / 1e8
                    if est_sup >= min_supply_buffer_eok:
                        shortlist.add(t_map[tk])
        except Exception as e:
            logger.debug(f"yfinance 배치({i}) 예외: {e}")
    return shortlist


def detect_venue(client: RealAPIAdapter, code: str, known_venues: Dict[str, str]) -> str:
    if code in known_venues:
        return known_venues[code]
    try:
        nxt = client.real_client.get_nxt_hoga(code)
        if nxt and (float(nxt.get("best_ask", 0) or 0) > 0 or float(nxt.get("best_bid", 0) or 0) > 0):
            return "NXT"
    except Exception:
        pass
    return "KRX"


def _clean_signed_num(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    s = str(val).replace(",", "").strip()
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def resolve_hts_portfolio_path(explicit_path: Optional[str] = None) -> str:
    """키움 영웅문 HTS Portfolio.dat 경로 탐색."""
    candidate_path = explicit_path or os.environ.get("HTS_PORTFOLIO_PATH", "").strip() or None
    if candidate_path:
        expanded = os.path.expanduser(candidate_path)
        if os.path.exists(expanded):
            return expanded
        raise FileNotFoundError(f"지정한 HTS 관심종목 파일을 찾을 수 없습니다: {candidate_path}")

    candidates = glob.glob(HTS_PORTFOLIO_GLOB)
    if candidates:
        candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return candidates[0]

    raise FileNotFoundError(
        f"키움 HTS 관심종목 파일(Portfolio.dat)을 찾을 수 없습니다. 탐색 경로: {HTS_PORTFOLIO_GLOB}"
    )


def _date_group_sort_key(name: str, ref_month: Optional[int] = None) -> Tuple[int, int]:
    """MM-DD 형식 그룹명을 최신 날짜 순(내림차순)으로 정렬하기 위한 키."""
    mm_str, dd_str = name.split("-", 1)
    mm, dd = int(mm_str), int(dd_str)
    cur_mm = ref_month if ref_month is not None else datetime.now().month
    # 연초(1~3월)에 전년 말(10~12월) 그룹이 섞인 경우 연도 경계 보정
    adj_mm = mm - 12 if (cur_mm <= 3 and mm >= 10) else mm
    return (adj_mm, dd)


def load_hts_portfolio_groups(
    portfolio_path: Optional[str] = None,
    group_names: Optional[List[str]] = None,
    date_groups_only: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    """
    키움 HTS Portfolio.dat(CP949 INI)에서 관심종목 그룹 및 종목코드 목록 로드.

    Returns:
        (groups_meta, code_to_groups)
        - groups_meta: [{"section", "gcode", "name", "codes", "count"}, ...]
        - code_to_groups: {normalized_6digit_code: [group_name, ...]}
    """
    resolved = resolve_hts_portfolio_path(portfolio_path)
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    with open(resolved, "r", encoding="cp949", errors="replace") as f:
        parser.read_file(f)

    target_names = {g.strip() for g in (group_names or []) if g and g.strip()}
    raw_groups: List[Dict[str, Any]] = []

    for section in parser.sections():
        if section.lower() == "version":
            continue
        sec_map = dict(parser.items(section))
        gname = str(sec_map.get("GName", "") or "").strip()
        gcode = str(sec_map.get("GCode", "") or "").strip()
        if not gname:
            continue

        is_date_group = bool(re.fullmatch(r"\d{2}-\d{2}", gname))
        if date_groups_only and not is_date_group:
            continue
        if target_names and gname not in target_names:
            continue

        codes: List[str] = []
        seen_in_group = set()
        for key, raw_val in parser.items(section):
            if key in ("GName", "GCode", "ItemCnt"):
                continue
            token = str(raw_val or "").split(";", 1)[0].strip()
            if not token or token.upper() == "BLANK":
                continue
            code = normalize_code(token)
            if len(code) != 6 or not code.isalnum():
                continue
            if code not in seen_in_group:
                seen_in_group.add(code)
                codes.append(code)

        raw_groups.append({
            "section": section,
            "gcode": gcode,
            "name": gname,
            "is_date_group": is_date_group,
            "codes": codes,
            "count": len(codes),
        })

    if date_groups_only:
        raw_groups.sort(key=lambda g: _date_group_sort_key(g["name"]), reverse=True)

    code_to_groups: Dict[str, List[str]] = {}
    for grp in raw_groups:
        gname = grp["name"]
        for code in grp["codes"]:
            lst = code_to_groups.setdefault(code, [])
            if gname not in lst:
                lst.append(gname)

    return raw_groups, code_to_groups


def _fetch_ka10095_quotes(client: RealAPIAdapter, codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """ka10095 50종목 일괄 시세 조회로 현재가/거래대금 보강."""
    quotes: Dict[str, Dict[str, Any]] = {}
    stock_info_api = getattr(getattr(client, "real_client", None), "stock_info_api", None)
    if stock_info_api is None or not hasattr(stock_info_api, "watchlist_stock_information_request_ka10095"):
        return quotes

    chunk_size = 50
    for idx in range(0, len(codes), chunk_size):
        chunk = codes[idx: idx + chunk_size]
        try:
            res = stock_info_api.watchlist_stock_information_request_ka10095(stock_code="|".join(chunk))
            if not res or res.get("return_code", 0) != 0:
                continue
            for item in (res.get("atn_stk_infr") or []):
                cc = normalize_code(item.get("stk_cd", ""))
                if not cc:
                    continue
                cur_prc = _clean_num(item.get("cur_prc") or item.get("clos_prc"))
                open_prc = _clean_num(item.get("open_pric") or item.get("open_prc") or item.get("opn_prc"))
                high_prc = _clean_num(item.get("high_pric") or item.get("high_prc") or item.get("hg_prc"))
                low_prc = _clean_num(item.get("low_pric") or item.get("low_prc") or item.get("lw_prc"))
                vol = _clean_num(item.get("trde_qty"))
                trde_prica_m = _clean_num(item.get("trde_prica"))
                est_supply = ((high_prc + low_prc + open_prc + cur_prc) / 4.0) * vol / 1e8 if (cur_prc > 0 and vol > 0 and high_prc > 0) else 0.0
                supply_eok = max(est_supply, trde_prica_m / 100.0)
                flu_rt = _clean_signed_num(item.get("flu_rt"))
                quotes[cc] = {
                    "name": str(item.get("stk_nm", "") or "").strip(),
                    "close": cur_prc,
                    "day_ret_pct": flu_rt,
                    "supply_eok": round(supply_eok, 1),
                }
        except Exception as e:
            logger.debug(f"ka10095 시세 보강 chunk({idx}) 예외: {e}")
    return quotes


def _extract_prev_day_ret_pct(df_60m: pd.DataFrame, close_price: float) -> float:
    """60분봉 인덱스에서 직전 거래일 종가 대비 당일 등락률(%) 계산."""
    if df_60m is None or df_60m.empty or close_price <= 0:
        return 0.0
    try:
        dates = [str(idx)[:10] for idx in df_60m.index]
        latest_date = dates[-1]
        for pos in range(len(dates) - 2, -1, -1):
            if dates[pos] != latest_date:
                prev_close = float(df_60m["close"].iloc[pos] or 0)
                if prev_close > 0:
                    return round(((close_price / prev_close) - 1.0) * 100.0, 2)
                break
    except Exception:
        pass
    return 0.0


_CSV_COLUMNS_BY_MODE = {
    "60m-seryek": [
        ("순위", lambda r, m: r),
        ("신호유형", lambda _, m: "돌파" if m.get("signal_type") == "BREAKOUT" else "임박"),
        ("HTS그룹", lambda _, m: ",".join(m.get("hts_groups") or [])),
        ("종목코드", lambda _, m: m.get("code", "")),
        ("종목명", lambda _, m: m.get("name", "")),
        ("시장구분", lambda _, m: m.get("market", "")),
        ("거래소", lambda _, m: m.get("venue", "")),
        ("기준봉시각", lambda _, m: m.get("bar_time", m.get("bar_date", ""))),
        ("현재가", lambda _, m: int(round(float(m.get("close", 0) or 0)))),
        ("등락률(%)", lambda _, m: m.get("day_ret_pct", 0.0)),
        ("60m급등관문선", lambda _, m: round(float(m.get("gate_60m", 0) or 0), 2)),
        ("60m기준선", lambda _, m: round(float(m.get("gijun_60m", 0) or 0), 2)),
        ("60m세력선", lambda _, m: round(float(m.get("seryek_60m", 0) or 0), 2)),
        ("세력선이격(%)", lambda _, m: m.get("dist_seryek_pct", 0.0)),
        ("관문·기준상회", lambda _, m: "Y" if m.get("is_above_gate_gijun") else "N"),
        ("TEMA정배열", lambda _, m: "Y" if m.get("is_gc_bull") else "N"),
        ("돌파경과봉", lambda _, m: m.get("seryek_breakout_bars_ago", "") if m.get("signal_type") == "BREAKOUT" else ""),
        ("당일거래대금(억)", lambda _, m: m.get("supply_eok", 0.0)),
    ],
    "gate-to-gijun": [
        ("순위", lambda r, m: r),
        ("종목코드", lambda _, m: m.get("code", "")),
        ("종목명", lambda _, m: m.get("name", "")),
        ("시장구분", lambda _, m: m.get("market", "")),
        ("거래소", lambda _, m: m.get("venue", "")),
        ("기준일", lambda _, m: m.get("bar_date", "")),
        ("현재가", lambda _, m: int(round(float(m.get("close", 0) or 0)))),
        ("등락률(%)", lambda _, m: m.get("day_ret_pct", 0.0)),
        ("급등관문고가선", lambda _, m: round(float(m.get("gate_high", 0) or 0), 2)),
        ("고가선이격(%)", lambda _, m: m.get("dist_gate_high_pct", 0.0)),
        ("기준선", lambda _, m: round(float(m.get("gijun", 0) or 0), 2)),
        ("기준선이격(%)", lambda _, m: m.get("dist_gijun_pct", 0.0)),
        ("당일고가선돌파", lambda _, m: "Y" if m.get("broke_gate_today") else "N"),
        ("관문돌파일", lambda _, m: m.get("gate_cross_date", "")),
        ("5일평균거래량비(%)", lambda _, m: m.get("vol_ratio_5d_pct", 0.0)),
        ("오늘수급(억)", lambda _, m: m.get("supply_eok", 0.0)),
        ("몸통/윗꼬리(배)", lambda _, m: m.get("body_to_tail", 0.0)),
    ],
    "gate-range": [
        ("순위", lambda r, m: r),
        ("종목코드", lambda _, m: m.get("code", "")),
        ("종목명", lambda _, m: m.get("name", "")),
        ("시장구분", lambda _, m: m.get("market", "")),
        ("거래소", lambda _, m: m.get("venue", "")),
        ("기준일", lambda _, m: m.get("bar_date", "")),
        ("현재가", lambda _, m: int(round(float(m.get("close", 0) or 0)))),
        ("등락률(%)", lambda _, m: m.get("day_ret_pct", 0.0)),
        ("급등관문고가선", lambda _, m: round(float(m.get("gate_high", 0) or 0), 2)),
        ("고가선이격(%)", lambda _, m: m.get("dist_gate_high_pct", 0.0)),
        ("관문돌파일", lambda _, m: m.get("gate_cross_date", "")),
        ("오늘수급(억)", lambda _, m: m.get("supply_eok", 0.0)),
        ("전2일평균수급(억)", lambda _, m: m.get("prev2_supply_avg_eok", 0.0)),
        ("수급폭증(배)", lambda _, m: m.get("supply_surge_mult", 0.0)),
        ("몸통/윗꼬리(배)", lambda _, m: m.get("body_to_tail", 0.0)),
    ],
}


def export_candidates_csv(matched: List[Dict[str, Any]], csv_path: str, mode: str = "gate-to-gijun") -> None:
    """스캔 결과를 엑셀 호환(utf-8-sig) CSV 파일로 저장"""
    parent_dir = os.path.dirname(os.path.abspath(csv_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    cols = _CSV_COLUMNS_BY_MODE.get(mode, _CSV_COLUMNS_BY_MODE["gate-range"])
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([header for header, _ in cols])
        for rank, item in enumerate(matched, start=1):
            writer.writerow([getter(rank, item) for _, getter in cols])
    logger.info(f"📄 CSV 저장 완료: {csv_path} ({len(matched)}종목)")


def _save_watchlist_outputs(
    payload: Dict[str, Any],
    matched: List[Dict[str, Any]],
    mode: str,
    output_path: str,
    csv_path: Optional[str],
    dry_run: bool,
    start_ts: float,
) -> None:
    if not dry_run:
        out_dir = os.path.dirname(os.path.abspath(output_path))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        logger.info(f"💾 저장 완료: {output_path} ({len(matched)}종목, 소요 {time.time() - start_ts:.1f}초)")
    else:
        logger.info(f"💻 DRY-RUN 완료 (JSON 미저장, 소요 {time.time() - start_ts:.1f}초)")

    if csv_path:
        export_candidates_csv(matched, csv_path, mode=mode)


def _run_60m_seryek_scan(
    client: RealAPIAdapter,
    stocks: Dict[str, Dict[str, Any]],
    known_venues: Dict[str, str],
    now_dt: datetime,
    target_date: str,
    start_ts: float,
    hts_date_groups: bool = False,
    hts_groups: Optional[List[str]] = None,
    hts_portfolio_path: Optional[str] = None,
    near_min_pct: float = -3.5,
    seryek_max_bars: int = 1,
    min_supply_eok: float = 20.0,
    dry_run: bool = False,
    output_path: str = TOMORROW_WATCHLIST_PATH,
    csv_path: Optional[str] = None,
) -> Dict[str, Any]:
    """60분봉 세력선 돌파(BREAKOUT) / 임박(IMMINENT) 전종목 스캔."""
    groups_meta: List[Dict[str, Any]] = []
    code_to_groups: Dict[str, List[str]] = {}
    source_tag = "market_prescreen"

    if hts_date_groups or hts_groups:
        date_only = bool(hts_date_groups and not hts_groups)
        groups_meta, code_to_groups = load_hts_portfolio_groups(
            portfolio_path=hts_portfolio_path,
            group_names=hts_groups,
            date_groups_only=date_only,
        )
        source_tag = "hts_date_groups" if date_only else "hts_groups"
        raw_codes = list(code_to_groups.keys())
        if stocks:
            sorted_candidates = [c for c in raw_codes if c in stocks]
        else:
            sorted_candidates = raw_codes
        skipped_non_common = len(raw_codes) - len(sorted_candidates)
        logger.info(
            f"📁 HTS 관심그룹 로드({len(groups_meta)}개 그룹): 원본 {len(raw_codes)}종목 "
            f"➔ 보통주 스캔대상 {len(sorted_candidates)}종목 (제외 {skipped_non_common}개)"
        )
    else:
        supply_buf = max(5.0, min_supply_eok * 0.5) if min_supply_eok > 0 else 5.0
        shortlist, _ = _prescreen_with_ka10095(client, stocks, min_supply_buffer_eok=supply_buf)
        rank_picks = _collect_rank_candidates(client, stocks)
        shortlist.update(rank_picks)
        sorted_candidates = sorted(shortlist)
        logger.info(f"⚡ 1차 전종목 활성 스크리닝 통과: {len(sorted_candidates)}종목 ➔ 60분봉 정밀 검증 시작")

    quotes = _fetch_ka10095_quotes(client, sorted_candidates) if sorted_candidates else {}

    matched: List[Dict[str, Any]] = []
    fail_counts: Dict[str, int] = {}
    latest_bar_date = ""
    latest_bar_time = ""

    for idx, code in enumerate(sorted_candidates, start=1):
        meta = stocks.get(code) or {}
        quote = quotes.get(code) or {}
        name = meta.get("name") or quote.get("name") or code
        market = meta.get("market") or "KOSPI/KOSDAQ"
        live_px = float(quote.get("close", 0.0) or 0.0)

        try:
            df_60m = client.get_60m_candles(code)
            res = evaluate_60m_seryek_breakout_setup(
                df_60m,
                current_price=live_px if live_px > 0 else None,
                near_min_pct=near_min_pct,
                max_bars_ago=seryek_max_bars,
            )

            bar_time = str(df_60m.index[-1])[:16] if df_60m is not None and not df_60m.empty else ""
            bar_date = bar_time[:10]
            if bar_time and bar_time > latest_bar_time:
                latest_bar_time = bar_time
            if bar_date and bar_date > latest_bar_date:
                latest_bar_date = bar_date

            if res["passed"]:
                venue = detect_venue(client, code, known_venues)
                q_ret = quote.get("day_ret_pct")
                day_ret_pct = float(q_ret) if q_ret is not None else _extract_prev_day_ret_pct(df_60m, res["close"])
                item = {
                    "code": code,
                    "name": name,
                    "venue": venue,
                    "market": market,
                    "signal_type": res["signal_type"],
                    "hts_groups": code_to_groups.get(code, []),
                    "bar_date": bar_date,
                    "bar_time": bar_time,
                    "close": res["close"],
                    "day_ret_pct": round(day_ret_pct, 2),
                    "gate_60m": res["gate_60m"],
                    "gijun_60m": res["gijun_60m"],
                    "seryek_60m": res["seryek_60m"],
                    "dist_seryek_pct": res["dist_seryek_pct"],
                    "dist_gijun_pct": res["dist_gijun_pct"],
                    "dist_gate_pct": res["dist_gate_pct"],
                    "is_gc_bull": res["is_gc_bull"],
                    "is_above_gate_gijun": res["is_above_gate_gijun"],
                    "seryek_breakout_now": res["seryek_breakout_now"],
                    "seryek_breakout_bars_ago": res["seryek_breakout_bars_ago"],
                    "supply_eok": float(quote.get("supply_eok", 0.0) or 0.0),
                    "reason": res["reason"],
                }
                matched.append(item)
                tag = "🚀돌파" if res["signal_type"] == "BREAKOUT" else "⏳임박"
                grp_lbl = ",".join(item["hts_groups"][:3]) if item["hts_groups"] else "-"
                logger.info(
                    f"  ✅ [{tag}] [{name}({code})][{venue}][그룹:{grp_lbl}] "
                    f"현재가:{res['close']:,.0f}({item['day_ret_pct']:+.2f}%) | "
                    f"세력:{res['seryek_60m']:,.0f}({res['dist_seryek_pct']:+.2f}%) | "
                    f"관문:{res['gate_60m']:,.0f} | 기준:{res['gijun_60m']:,.0f}"
                )
            else:
                reason = str(res.get("reason", "unknown"))
                fail_counts[reason] = fail_counts.get(reason, 0) + 1
        except Exception as e:
            logger.debug(f"[{name}({code})] 60분봉 스캔 예외: {e}")

        if idx % 50 == 0 or idx == len(sorted_candidates):
            b_cnt = sum(1 for m in matched if m["signal_type"] == "BREAKOUT")
            i_cnt = sum(1 for m in matched if m["signal_type"] == "IMMINENT")
            logger.info(
                f"  ⏳ 60분봉 스캔 진행: [{idx}/{len(sorted_candidates)}] | "
                f"돌파 {b_cnt} / 임박 {i_cnt}"
            )

    matched.sort(
        key=lambda x: (
            0 if x.get("signal_type") == "BREAKOUT" else 1,
            int(x.get("seryek_breakout_bars_ago", 999)) if x.get("signal_type") == "BREAKOUT" else 0,
            -int(bool(x.get("is_above_gate_gijun"))) if x.get("signal_type") == "IMMINENT" else 0,
            -int(bool(x.get("is_gc_bull"))) if x.get("signal_type") == "IMMINENT" else 0,
            abs(float(x.get("dist_seryek_pct", 999.0))),
        )
    )

    krx_only_codes = {m["code"]: m["name"] for m in matched if m["venue"] == "KRX"}
    nxt_codes = {m["code"]: m["name"] for m in matched if m["venue"] == "NXT"}
    breakout_codes = {m["code"]: m["name"] for m in matched if m["signal_type"] == "BREAKOUT"}
    imminent_codes = {m["code"]: m["name"] for m in matched if m["signal_type"] == "IMMINENT"}

    payload = {
        "description": (
            f"60분봉 방식 A(급등관문선·기준선 위 세력선 돌파 <= {seryek_max_bars}봉) "
            f"및 돌파 임박({near_min_pct:+.1f}%~0.0%) [{source_tag}]"
        ),
        "scanned_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "bar_date": latest_bar_date,
        "bar_time": latest_bar_time,
        "target_date": target_date,
        "mode": "60m-seryek",
        "source": source_tag,
        "hts_group_summary": [{"name": g["name"], "count": g["count"]} for g in groups_meta],
        "criteria": {
            "near_min_pct": near_min_pct,
            "max_bars_ago": seryek_max_bars,
            "hts_date_groups": hts_date_groups,
            "hts_groups": hts_groups or [],
        },
        "summary": {
            "scanned_count": len(sorted_candidates),
            "total_matched": len(matched),
            "breakout_count": len(breakout_codes),
            "imminent_count": len(imminent_codes),
            "nxt_count": len(nxt_codes),
            "krx_count": len(krx_only_codes),
        },
        "krx_only_codes": krx_only_codes,
        "nxt_codes": nxt_codes,
        "breakout_codes": breakout_codes,
        "imminent_codes": imminent_codes,
        "candidates": matched,
    }

    if fail_counts:
        logger.info(f"📊 60분봉 탈락 분포: {dict(sorted(fail_counts.items(), key=lambda kv: kv[1], reverse=True))}")

    print("\n" + "=" * 116)
    print(
        f" 🏆 [60분봉 세력선 돌파/임박 스캔 ({source_tag})] 기준봉: {latest_bar_time or 'N/A'} | "
        f"적용일: {target_date} | 대상 {len(sorted_candidates)}종목 ➔ 포착 {len(matched)}종목 "
        f"(돌파 {len(breakout_codes)} / 임박 {len(imminent_codes)} | NXT {len(nxt_codes)} / KRX {len(krx_only_codes)})"
    )
    print("-" * 116)
    for rank, m in enumerate(matched, start=1):
        sig_lbl = f"돌파({m['seryek_breakout_bars_ago']}봉)" if m["signal_type"] == "BREAKOUT" else "돌파임박 "
        grp_lbl = ",".join(m.get("hts_groups") or []) or "-"
        if len(grp_lbl) > 14:
            grp_lbl = grp_lbl[:12] + ".."
        up_tag = "O" if m.get("is_above_gate_gijun") else "X"
        print(
            f" {rank:>2}. [{sig_lbl}] [{m['name']}({m['code']})][{m['venue']}][{grp_lbl:<14}] "
            f"현재가:{m['close']:>8,.0f}({m['day_ret_pct']:+5.2f}%) | "
            f"세력선:{m['seryek_60m']:>8,.0f}({m['dist_seryek_pct']:+5.2f}%) | "
            f"관문:{m['gate_60m']:>8,.0f} | 기준:{m['gijun_60m']:>8,.0f} | 관문기준상회:{up_tag}"
        )
    print("=" * 116 + "\n")

    _save_watchlist_outputs(payload, matched, "60m-seryek", output_path, csv_path, dry_run, start_ts)
    return payload


def run_scan(
    mode: str = "gate-to-gijun",
    gate_min_pct: float = -5.0,
    gate_max_pct: float = 5.0,
    min_supply_eok: float = 20.0,
    body_tail_ratio: float = 1.2,
    prev2_surge_mult: float = 3.0,
    min_vol_ratio_pct: float = 150.0,
    force_today: bool = False,
    dry_run: bool = False,
    full_yf: bool = False,
    output_path: str = TOMORROW_WATCHLIST_PATH,
    csv_path: Optional[str] = None,
    hts_date_groups: bool = False,
    hts_groups: Optional[List[str]] = None,
    hts_portfolio_path: Optional[str] = None,
    near_min_pct: float = -3.5,
    seryek_max_bars: int = 1,
) -> Dict[str, Any]:
    start_ts = time.time()
    now_dt = datetime.now()
    target_date = resolve_target_date(now_dt, force_today=force_today)

    logger.info("=" * 75)
    if mode == "60m-seryek":
        src_desc = "HTS 날짜별그룹" if hts_date_groups else ("HTS 지정그룹" if hts_groups else "전종목")
        logger.info(
            f" 🔎 [60분봉 세력선 돌파/임박 스캐너 ({src_desc})] "
            f"방식 A 돌파(최근 {seryek_max_bars}봉 이내) + 임박({near_min_pct:+.1f}%~0.0%)"
        )
    elif mode == "gate-to-gijun":
        logger.info(
            f" 🔎 [내일 공략주 스캐너(고가선돌파~기준선전)] 관문고가선<종가<기준선 + "
            f"5일평균거래량 {min_vol_ratio_pct:.0f}%+ (수급 {min_supply_eok:.0f}억+ / 몸통비율>{body_tail_ratio}x)"
        )
    else:
        logger.info(
            f" 🔎 [내일 공략주 스캐너(이격범위)] 일봉 급등관문고가선({gate_min_pct:+.1f}%~{gate_max_pct:+.1f}%) + "
            f"수급({min_supply_eok:.0f}억+ / 2일평균 {prev2_surge_mult:.1f}x+)"
        )
    logger.info(f"    스캔 시각: {now_dt.strftime('%Y-%m-%d %H:%M:%S')} | 적용 예정일: {target_date}")
    logger.info("=" * 75)

    client = RealAPIAdapter()
    known_venues = _load_known_venues()
    stocks = collect_market_stocks(client)
    logger.info(f"📋 코스피/코스닥 일반 종목 유니버스 수집 완료: {len(stocks)}개")

    if mode == "60m-seryek":
        return _run_60m_seryek_scan(
            client=client,
            stocks=stocks,
            known_venues=known_venues,
            now_dt=now_dt,
            target_date=target_date,
            start_ts=start_ts,
            hts_date_groups=hts_date_groups,
            hts_groups=hts_groups,
            hts_portfolio_path=hts_portfolio_path,
            near_min_pct=near_min_pct,
            seryek_max_bars=seryek_max_bars,
            min_supply_eok=min_supply_eok,
            dry_run=dry_run,
            output_path=output_path,
            csv_path=csv_path,
        )

    # 1단계: 고속 후보군 축소 (수급 >= 15억 버퍼 + 양봉)
    supply_buf = max(10.0, min_supply_eok * 0.75)
    shortlist, ka95_ok = _prescreen_with_ka10095(client, stocks, min_supply_buffer_eok=supply_buf)
    rank_picks = _collect_rank_candidates(client, stocks)
    shortlist.update(rank_picks)

    if (not ka95_ok) or full_yf:
        logger.info("📡 yfinance 병행 1차 수급 스크리닝 진행 중...")
        yf_picks = _prescreen_with_yfinance(stocks, min_supply_buffer_eok=supply_buf)
        shortlist.update(yf_picks)

    sorted_candidates = sorted(shortlist)
    logger.info(f"⚡ 1차 수급/양봉 스크리닝 통과: {len(sorted_candidates)}종목 ➔ 키움 일봉(ka10081) 정밀 검증 시작")

    matched: List[Dict[str, Any]] = []
    relaxed_zone: List[Dict[str, Any]] = []
    near_misses: List[Dict[str, Any]] = []
    fail_counts: Dict[str, int] = {}
    latest_bar_date = ""

    for idx, code in enumerate(sorted_candidates, start=1):
        name = stocks[code]["name"]
        try:
            df_daily = client.get_daily_candles(code)
            if mode == "gate-to-gijun":
                res = evaluate_daily_gate_to_gijun_setup(
                    df_daily,
                    min_vol_ratio_pct=min_vol_ratio_pct,
                    min_supply_eok=min_supply_eok,
                    body_tail_ratio=body_tail_ratio,
                )
            else:
                res = evaluate_daily_gate_high_supply_setup(
                    df_daily,
                    gate_dist_min_pct=gate_min_pct,
                    gate_dist_max_pct=gate_max_pct,
                    min_supply_eok=min_supply_eok,
                    body_tail_ratio=body_tail_ratio,
                    prev2_surge_mult=prev2_surge_mult,
                )
            if res.get("bar_date") and res["bar_date"] > latest_bar_date:
                latest_bar_date = res["bar_date"]

            if res["passed"]:
                venue = detect_venue(client, code, known_venues)
                if mode == "gate-to-gijun":
                    item = {
                        "code": code,
                        "name": name,
                        "venue": venue,
                        "market": stocks[code]["market"],
                        "bar_date": res["bar_date"],
                        "close": res["close"],
                        "day_ret_pct": res["day_ret_pct"],
                        "supply_eok": res["supply_eok"],
                        "vol_ratio_5d_pct": res["vol_ratio_5d_pct"],
                        "prev5_vol_avg": res["prev5_vol_avg"],
                        "body_to_tail": res["body_to_tail"],
                        "gate_high": res["gate_high"],
                        "dist_gate_high_pct": res["dist_gate_high_pct"],
                        "gate_cross_date": res["gate_cross_date"],
                        "is_today_cross": res["is_today_cross"],
                        "broke_gate_today": res["broke_gate_today"],
                        "gijun": res["gijun"],
                        "dist_gijun_pct": res["dist_gijun_pct"],
                    }
                    matched.append(item)
                    br_tag = "★당일관문돌파" if res["broke_gate_today"] else "돌파유지"
                    logger.info(
                        f"  ✅ 포착 [{name}({code})][{venue}][{br_tag}] 종가:{res['close']:,.0f}({res['day_ret_pct']:+.2f}%) | "
                        f"관문:{res['gate_high']:,.0f}({res['dist_gate_high_pct']:+.2f}%) ~ 기준:{res['gijun']:,.0f}({res['dist_gijun_pct']:+.2f}%) | "
                        f"5일거래비:{res['vol_ratio_5d_pct']:.0f}% | 수급:{res['supply_eok']:.1f}억 | 몸통:{res['body_to_tail']:.2f}x"
                    )
                else:
                    item = {
                        "code": code,
                        "name": name,
                        "venue": venue,
                        "market": stocks[code]["market"],
                        "bar_date": res["bar_date"],
                        "close": res["close"],
                        "day_ret_pct": res["day_ret_pct"],
                        "supply_eok": res["supply_eok"],
                        "prev2_supply_avg_eok": res["prev2_supply_avg_eok"],
                        "supply_surge_mult": res["supply_surge_mult"],
                        "body_to_tail": res["body_to_tail"],
                        "gate_high": res["gate_high"],
                        "dist_gate_high_pct": res["dist_gate_high_pct"],
                        "gate_cross_date": res["gate_cross_date"],
                        "is_today_cross": res["is_today_cross"],
                    }
                    matched.append(item)
                    logger.info(
                        f"  ✅ 포착 [{name}({code})][{venue}] 종가:{res['close']:,.0f}({res['day_ret_pct']:+.2f}%) | "
                        f"관문고가:{res['gate_high']:,.0f}({res['dist_gate_high_pct']:+.2f}%) | "
                        f"수급:{res['supply_eok']:.1f}억({res['supply_surge_mult']:.1f}x) | 몸통/꼬리:{res['body_to_tail']:.2f}x"
                    )
            else:
                reason_str = str(res.get("reason", ""))
                for part in reason_str.split(", "):
                    tag = part.split("(")[0].strip()
                    if tag:
                        fail_counts[tag] = fail_counts.get(tag, 0) + 1
                if mode == "gate-to-gijun":
                    if res.get("passed_no_body"):
                        relaxed_zone.append({
                            "code": code,
                            "name": name,
                            "market": stocks[code]["market"],
                            "close": res["close"],
                            "day_ret_pct": res["day_ret_pct"],
                            "gate_high": res["gate_high"],
                            "dist_gate_high_pct": res["dist_gate_high_pct"],
                            "gijun": res["gijun"],
                            "dist_gijun_pct": res["dist_gijun_pct"],
                            "vol_ratio_5d_pct": res["vol_ratio_5d_pct"],
                            "supply_eok": res["supply_eok"],
                            "body_to_tail": res["body_to_tail"],
                            "broke_gate_today": res["broke_gate_today"],
                        })
                    elif res.get("is_today_cross") and res.get("prev_gate_high", 0) > 0 and res["close"] > res["prev_gate_high"] and res["gijun"] > 0 and res["close"] < res["gijun"] and res["vol_ratio_5d_pct"] >= min_vol_ratio_pct:
                        near_misses.append({
                            "code": code,
                            "name": name,
                            "market": stocks[code]["market"],
                            "close": res["close"],
                            "day_ret_pct": res["day_ret_pct"],
                            "gate_high": res["gate_high"],
                            "dist_gate_high_pct": res["dist_gate_high_pct"],
                            "supply_eok": res["supply_eok"],
                            "supply_surge_mult": res["vol_ratio_5d_pct"],
                            "body_to_tail": res["body_to_tail"],
                            "fail_reason": f"당일CrossUp고가선갱신({res['prev_gate_high']:,.0f}돌파·5일비{res['vol_ratio_5d_pct']:.0f}%)",
                        })
                elif (
                    res["supply_eok"] >= min_supply_eok
                    and res["open"] < res["close"]
                    and res["body_to_tail"] > body_tail_ratio
                    and res["gate_high"] > 0
                ):
                    if res["supply_surge_mult"] >= prev2_surge_mult or (gate_min_pct <= res["dist_gate_high_pct"] <= gate_max_pct):
                        near_misses.append({
                            "code": code,
                            "name": name,
                            "market": stocks[code]["market"],
                            "close": res["close"],
                            "day_ret_pct": res["day_ret_pct"],
                            "gate_high": res["gate_high"],
                            "dist_gate_high_pct": res["dist_gate_high_pct"],
                            "supply_eok": res["supply_eok"],
                            "supply_surge_mult": res["supply_surge_mult"],
                            "body_to_tail": res["body_to_tail"],
                            "fail_reason": reason_str,
                        })
        except Exception as e:
            logger.debug(f"[{name}({code})] 정밀 검증 실패: {e}")

        if idx % 50 == 0 or idx == len(sorted_candidates):
            logger.info(f"  ⏳ 2차 일봉 정밀 검증: [{idx}/{len(sorted_candidates)}] | 최종 포착 {len(matched)}종목")

    if fail_counts:
        logger.info(f"📊 2차 탈락 사유 분포: {dict(sorted(fail_counts.items(), key=lambda kv: kv[1], reverse=True))}")
    if relaxed_zone:
        relaxed_zone.sort(key=lambda x: (-int(bool(x["broke_gate_today"])), abs(float(x["dist_gate_high_pct"])), -float(x["vol_ratio_5d_pct"])))
        logger.info(f"💡 [윗꼬리 몸통비율 완화 시 추가 포착(o<c · 5일거래량{min_vol_ratio_pct:.0f}%+ · 고가선<C<기준선)]: {len(relaxed_zone)}종목")
        for rm in relaxed_zone[:15]:
            logger.info(
                f"   · [{rm['name']}({rm['code']})] 종가:{rm['close']:,.0f}({rm['day_ret_pct']:+.2f}%) | "
                f"관문:{rm['gate_high']:,.0f}({rm['dist_gate_high_pct']:+.2f}%) ~ 기준:{rm['gijun']:,.0f}({rm['dist_gijun_pct']:+.2f}%) | "
                f"5일비:{rm['vol_ratio_5d_pct']:.0f}% | 수급:{rm['supply_eok']:.1f}억 | 몸통:{rm['body_to_tail']:.2f}x"
            )
    if near_misses:
        near_misses.sort(key=lambda x: (abs(float(x["dist_gate_high_pct"])), -float(x["supply_surge_mult"])))
        logger.info("💡 [참고 근접 종목 상위 10개]:")
        for nm in near_misses[:10]:
            logger.info(
                f"   · [{nm['name']}({nm['code']})] 종가:{nm['close']:,.0f}({nm['day_ret_pct']:+.2f}%) | "
                f"관문:{nm['gate_high']:,.0f}({nm['dist_gate_high_pct']:+.2f}%) | "
                f"수급:{nm['supply_eok']:.1f}억({nm['supply_surge_mult']:.2f}) | {nm['fail_reason']}"
            )

    if mode == "gate-to-gijun":
        matched.sort(
            key=lambda x: (
                -int(bool(x.get("broke_gate_today"))),
                float(x.get("dist_gate_high_pct", 999.0)),
                -float(x.get("vol_ratio_5d_pct", 0.0)),
            )
        )
    else:
        matched.sort(
            key=lambda x: (
                abs(float(x["dist_gate_high_pct"])),
                -float(x["supply_surge_mult"]),
                -float(x["supply_eok"]),
            )
        )

    krx_only_codes = {m["code"]: m["name"] for m in matched if m["venue"] == "KRX"}
    nxt_codes = {m["code"]: m["name"] for m in matched if m["venue"] == "NXT"}

    desc = (
        f"일봉 급등관문고가선 돌파~기준선 돌파전 + 5일평균거래량 {min_vol_ratio_pct:.0f}%+ (수급>={min_supply_eok:.0f}억)"
        if mode == "gate-to-gijun"
        else (
            f"일봉 급등관문고가선({gate_min_pct:+.1f}%~{gate_max_pct:+.1f}%) + "
            f"수급>={min_supply_eok:.0f}억 + 양봉몸통>{body_tail_ratio}x + 2일평균 {prev2_surge_mult}x폭증 스캔"
        )
    )
    payload = {
        "description": desc,
        "scanned_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "bar_date": latest_bar_date,
        "target_date": target_date,
        "mode": mode,
        "criteria": {
            "gate_dist_min_pct": gate_min_pct,
            "gate_dist_max_pct": gate_max_pct,
            "min_supply_eok": min_supply_eok,
            "body_tail_ratio": body_tail_ratio,
            "prev2_surge_mult": prev2_surge_mult,
            "min_vol_ratio_pct": min_vol_ratio_pct,
        },
        "krx_only_codes": krx_only_codes,
        "nxt_codes": nxt_codes,
        "candidates": matched,
    }

    print("\n" + "=" * 108)
    print(f" 🏆 [tomorrow_watchlist 스캔 결과({mode})] 기준봉: {latest_bar_date or 'N/A'} | 적용일: {target_date} | 총 {len(matched)}종목 (NXT {len(nxt_codes)} / KRX {len(krx_only_codes)})")
    print("-" * 108)
    for rank, m in enumerate(matched, start=1):
        if mode == "gate-to-gijun":
            br = "★당일돌파" if m.get("broke_gate_today") else "돌파유지 "
            print(
                f" {rank:>2}. [{m['name']}({m['code']})][{m['venue']}][{br}] "
                f"종가:{m['close']:>8,.0f}({m['day_ret_pct']:+5.2f}%) | "
                f"관문:{m['gate_high']:>8,.0f}({m['dist_gate_high_pct']:+5.2f}%) ~ "
                f"기준:{m['gijun']:>8,.0f}({m['dist_gijun_pct']:+5.2f}%) | "
                f"5일비:{m['vol_ratio_5d_pct']:>5.0f}% | 수급:{m['supply_eok']:>6.1f}억 | 몸통:{m['body_to_tail']:.2f}x"
            )
        else:
            cross_tag = "(당일돌파)" if m["is_today_cross"] else f"({m['gate_cross_date']})"
            print(
                f" {rank:>2}. [{m['name']}({m['code']})][{m['venue']}] "
                f"종가:{m['close']:>9,.0f}({m['day_ret_pct']:+5.2f}%) | "
                f"관문고가:{m['gate_high']:>9,.0f}({m['dist_gate_high_pct']:+5.2f}%){cross_tag} | "
                f"수급:{m['supply_eok']:>6.1f}억({m['supply_surge_mult']:>5.1f}x) | 몸통:{m['body_to_tail']:.2f}x"
            )
    print("=" * 108 + "\n")

    if not dry_run:
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        logger.info(f"💾 저장 완료: {output_path} ({len(matched)}종목, 소요 {time.time() - start_ts:.1f}초)")
    else:
        logger.info(f"💻 DRY-RUN 완료 (JSON 미저장, 소요 {time.time() - start_ts:.1f}초)")

    if csv_path:
        export_candidates_csv(matched, csv_path, mode=mode)

    return payload


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="일봉 급등관문고가선 / 60분봉 세력선 돌파·임박 공략주 스캐너")
    parser.add_argument(
        "--mode",
        type=str,
        default="gate-to-gijun",
        choices=("gate-to-gijun", "gate-range", "60m-seryek"),
        help="스캔 모드 (gate-to-gijun / gate-range / 60m-seryek: 60분봉 방식 A 세력선 돌파·임박)",
    )
    parser.add_argument("--gate-min", type=float, default=-5.0, help="급등관문고가선 하한 이격 %% (gate-range 모드용, 기본 -5.0)")
    parser.add_argument("--gate-max", type=float, default=5.0, help="급등관문고가선 상한 이격 %% (gate-range 모드용, 기본 +5.0)")
    parser.add_argument("--min-supply", type=float, default=20.0, help="당일 최소 수급(억원, 기본 20.0)")
    parser.add_argument("--body-ratio", type=float, default=1.2, help="양봉 몸통 / 윗꼬리 최소 배수 (기본 1.2, 0이면 미적용)")
    parser.add_argument("--surge-mult", type=float, default=3.0, help="직전 2거래일 평균 수급 대비 최소 배수 (gate-range 모드용, 기본 3.0)")
    parser.add_argument("--min-vol-ratio", type=float, default=150.0, help="직전 5일 평균 거래량 대비 최소 %% (gate-to-gijun 모드용, 기본 150.0)")
    parser.add_argument("--hts-date-groups", action="store_true", help="키움 HTS Portfolio.dat 내 날짜별 그룹(MM-DD) 전종목 대상 스캔")
    parser.add_argument("--hts-groups", type=str, default=None, help="키움 HTS 관심그룹명 직접 지정 (쉼표 구분, 예: 11-30,11-27)")
    parser.add_argument("--hts-portfolio", type=str, default=None, help="키움 HTS Portfolio.dat 파일 경로 직접 지정")
    parser.add_argument("--near-min", type=float, default=-3.5, help="60분봉 세력선 돌파 임박 하한 이격 %% (60m-seryek 모드용, 기본 -3.5)")
    parser.add_argument("--seryek-max-bars", type=int, default=1, help="60분봉 세력선 돌파 허용 최근 경과 봉 수 (60m-seryek 모드용, 기본 1)")
    parser.add_argument("--today", action="store_true", help="적용 예정일을 오늘로 설정해 즉시 60m 봇에 반영")
    parser.add_argument("--dry-run", action="store_true", help="JSON 파일을 덮어쓰지 않고 콘솔 출력만 수행")
    parser.add_argument("--full-yf", action="store_true", help="ka10095 외에 yfinance 전종목 병행 스캔 강제")
    parser.add_argument("--output", type=str, default=TOMORROW_WATCHLIST_PATH, help="저장할 JSON 경로")
    parser.add_argument("--csv", type=str, default=None, help="추가로 저장할 CSV 파일 경로")
    args = parser.parse_args()

    parsed_hts_groups = (
        [g.strip() for g in args.hts_groups.split(",") if g.strip()]
        if args.hts_groups
        else None
    )

    run_scan(
        mode=args.mode,
        gate_min_pct=args.gate_min,
        gate_max_pct=args.gate_max,
        min_supply_eok=args.min_supply,
        body_tail_ratio=args.body_ratio,
        prev2_surge_mult=args.surge_mult,
        min_vol_ratio_pct=args.min_vol_ratio,
        force_today=args.today,
        dry_run=args.dry_run,
        full_yf=args.full_yf,
        output_path=args.output,
        csv_path=args.csv,
        hts_date_groups=args.hts_date_groups,
        hts_groups=parsed_hts_groups,
        hts_portfolio_path=args.hts_portfolio,
        near_min_pct=args.near_min,
        seryek_max_bars=args.seryek_max_bars,
    )
