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
import sys
import csv
import json
import time
import logging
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


def export_candidates_csv(matched: List[Dict[str, Any]], csv_path: str, mode: str = "gate-to-gijun") -> None:
    """스캔 결과를 엑셀 호환(utf-8-sig) CSV 파일로 저장"""
    parent_dir = os.path.dirname(os.path.abspath(csv_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    if mode == "gate-to-gijun":
        headers = [
            "순위",
            "종목코드",
            "종목명",
            "시장구분",
            "거래소",
            "기준일",
            "현재가",
            "등락률(%)",
            "급등관문고가선",
            "고가선이격(%)",
            "기준선",
            "기준선이격(%)",
            "당일고가선돌파",
            "관문돌파일",
            "5일평균거래량비(%)",
            "오늘수급(억)",
            "몸통/윗꼬리(배)",
        ]
    else:
        headers = [
            "순위",
            "종목코드",
            "종목명",
            "시장구분",
            "거래소",
            "기준일",
            "현재가",
            "등락률(%)",
            "급등관문고가선",
            "고가선이격(%)",
            "관문돌파일",
            "오늘수급(억)",
            "전2일평균수급(억)",
            "수급폭증(배)",
            "몸통/윗꼬리(배)",
        ]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for rank, m in enumerate(matched, start=1):
            if mode == "gate-to-gijun":
                writer.writerow([
                    rank,
                    m.get("code", ""),
                    m.get("name", ""),
                    m.get("market", ""),
                    m.get("venue", ""),
                    m.get("bar_date", ""),
                    int(round(float(m.get("close", 0) or 0))),
                    m.get("day_ret_pct", 0.0),
                    round(float(m.get("gate_high", 0) or 0), 2),
                    m.get("dist_gate_high_pct", 0.0),
                    round(float(m.get("gijun", 0) or 0), 2),
                    m.get("dist_gijun_pct", 0.0),
                    "Y" if m.get("broke_gate_today") else "N",
                    m.get("gate_cross_date", ""),
                    m.get("vol_ratio_5d_pct", 0.0),
                    m.get("supply_eok", 0.0),
                    m.get("body_to_tail", 0.0),
                ])
            else:
                writer.writerow([
                    rank,
                    m.get("code", ""),
                    m.get("name", ""),
                    m.get("market", ""),
                    m.get("venue", ""),
                    m.get("bar_date", ""),
                    int(round(float(m.get("close", 0) or 0))),
                    m.get("day_ret_pct", 0.0),
                    round(float(m.get("gate_high", 0) or 0), 2),
                    m.get("dist_gate_high_pct", 0.0),
                    m.get("gate_cross_date", ""),
                    m.get("supply_eok", 0.0),
                    m.get("prev2_supply_avg_eok", 0.0),
                    m.get("supply_surge_mult", 0.0),
                    m.get("body_to_tail", 0.0),
                ])
    logger.info(f"📄 CSV 저장 완료: {csv_path} ({len(matched)}종목)")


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
) -> Dict[str, Any]:
    start_ts = time.time()
    now_dt = datetime.now()
    target_date = resolve_target_date(now_dt, force_today=force_today)

    logger.info("=" * 75)
    if mode == "gate-to-gijun":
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

    parser = argparse.ArgumentParser(description="일봉 급등관문고가선 + 수급/거래량 내일 공략주 스캐너")
    parser.add_argument("--mode", type=str, default="gate-to-gijun", choices=("gate-to-gijun", "gate-range"), help="스캔 모드 (gate-to-gijun: 관문고가선 돌파~기준선전+5일거래량, gate-range: 관문고가선±이격+2일수급폭증)")
    parser.add_argument("--gate-min", type=float, default=-5.0, help="급등관문고가선 하한 이격 %% (gate-range 모드용, 기본 -5.0)")
    parser.add_argument("--gate-max", type=float, default=5.0, help="급등관문고가선 상한 이격 %% (gate-range 모드용, 기본 +5.0)")
    parser.add_argument("--min-supply", type=float, default=20.0, help="당일 최소 수급(억원, 기본 20.0)")
    parser.add_argument("--body-ratio", type=float, default=1.2, help="양봉 몸통 / 윗꼬리 최소 배수 (기본 1.2, 0이면 미적용)")
    parser.add_argument("--surge-mult", type=float, default=3.0, help="직전 2거래일 평균 수급 대비 최소 배수 (gate-range 모드용, 기본 3.0)")
    parser.add_argument("--min-vol-ratio", type=float, default=150.0, help="직전 5일 평균 거래량 대비 최소 %% (gate-to-gijun 모드용, 기본 150.0)")
    parser.add_argument("--today", action="store_true", help="적용 예정일을 오늘로 설정해 즉시 60m 봇에 반영")
    parser.add_argument("--dry-run", action="store_true", help="JSON 파일을 덮어쓰지 않고 콘솔 출력만 수행")
    parser.add_argument("--full-yf", action="store_true", help="ka10095 외에 yfinance 전종목 병행 스캔 강제")
    parser.add_argument("--output", type=str, default=TOMORROW_WATCHLIST_PATH, help="저장할 JSON 경로")
    parser.add_argument("--csv", type=str, default=None, help="추가로 저장할 CSV 파일 경로")
    args = parser.parse_args()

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
    )
