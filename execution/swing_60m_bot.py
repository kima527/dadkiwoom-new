"""
swing_60m_bot.py - 계좌 1주 마커 감시종목 + HTS 조건검색식 `Swing60m` 전용 60분봉 TEMA 5-20 1종목 풀매수/전량매도 봇

[핵심 매매 규칙]
1. 감시 대상: 계좌 보유 마커(1주+) + `swing_60m_watchlist.json` 9종목 고정 감시 풀 (HTS 조건검색 `Swing60m` 은 감시 풀 내 종목 교집합 필터로만 사용하며 0주 미보유 외부 종목은 절대 합류시키지 않음)
   - 정규장(09:00~15:30) `Swing60m` 서버 연동 활성 시: 감시 풀 종목 중 `Swing60m` 편입(`active=True`) 종목만 신규 진입 허용(미편입 종목은 관망)
   - 프리/애프터장(08:00~08:50, 15:40~20:00) 또는 조건검색 미등록/오프라인 시: 9종목 감시 풀 + 자체(일 SMA3>5 & 전일종가<현재가) 필터 자동 폴백
   - KRX 전용(042510 라온시큐어, 281740 레이크머티리얼즈, 340450 지씨지놈):
     * 08:00~08:59 프리마켓 제외, 09:00 정규장부터 매매(15:40~20:00 애프터장은 SOR 자동 라우팅)
   - NXT 가능(181710 NHN, 099320 쎄트렉아이, 323280 태성, 065350 신성델타테크, 056190 SFA, 218410 RFHIC):
     * 08:00 NXT 프리마켓 ~ 15:30 KRX 정규장 ~ 20:00 NXT 애프터마켓 전 세션 매매
2. 매수 진입 (1종목 현금 100% 풀매수):
   - 필수 타점: 60분봉 `TEMA 5-20` 골든크로스(GC 0~2봉 초입, 과추격 <= +2.5%)
   - 동시 다발 GC 시 100점 대장주 스코어로 딱 1종목 선정:
     * 실시간 상승률(35점) + 5일 평균 거래대금 대비 비율/규모(30점) + 일봉 기준선·세력선 돌파/SMA3-5(20점) + RVP체결강도·TEMA5기울기(15점)
   - 매수 수량: 미수 없는 현금 100% 주문가능액(`kt00001 100stk_ord_alow_amt`) 기준 풀매수
   - 기본 `1주` 관종 마커 보존: 진입 전 계좌 보유 수량을 `marker_qty`로 잠금 보존
3. 매도 청산 (전량 시장가 매도 · 기본 1주 마커 제외 · 조건검색 이탈 시에도 청산 추적 유지):
   - 수익 발생 전 손절: 수익(`+0.5%` 이상) 미발생 구간에서는 `TEMA 5-20 DC`를 유예하고 `60분봉 TEMA 5-60` 데드크로스(`TEMA5 < TEMA60`)를 손절라인으로 적용 (단, 진입 시부터 `TEMA5 < TEMA60`인 미돌파 구간은 실패 시 `5-20 DC` 폴백)
   - 수익 발생 후 청산: 수익 확인(`+0.5%` 이상 도달) 이후부터는 `60분봉 TEMA 5-20` 데드크로스 시 추세 청산, `5-20` DC 미발생 & 수익 중 기준선(`theme_gijun`) **상향 변곡** 시 전량 익절
   - 당일 재매수 금지: 금일 1회 매도한 종목은 당일 추가 재매수 금지(익일 장 개시 시 자동 해제)
   - 매도 완료 시 기본 1주 마커만 계좌에 남기고 즉시 슬롯 개방
"""

import os
import sys
import json
import time
import queue
import asyncio
import threading
import logging
import importlib.util
from datetime import datetime, time as dtime
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd
import numpy as np

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
MOVING_AVERAGE_TRAID = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")

for p in [PROJECT_ROOT, CURRENT_DIR, MOVING_AVERAGE_TRAID, REAL_TRADING_PATH]:
    if os.path.exists(p) and p not in sys.path:
        sys.path.insert(0, p)

from execution.indicators import (
    calculate_all_60m_indicators,
    calculate_daily_seryek_gijun_lines,
    calculate_tema,
)
from execution.order_flow import ExecutionStrengthEngine, get_session_info

try:
    from execution.multi_agent_trader import (
        HOLY_GRAIL_WATCHLIST_PATH,
        MultiAgentShadowSidecar,
        StockMarketSnapshot,
        build_stock_market_snapshot,
    )
    HAS_MULTI_AGENT_SHADOW = True
except Exception as _ma_err:
    HOLY_GRAIL_WATCHLIST_PATH = os.path.join(CURRENT_DIR, "holy_grail_watchlist.json")
    MultiAgentShadowSidecar = None
    StockMarketSnapshot = None
    build_stock_market_snapshot = None
    HAS_MULTI_AGENT_SHADOW = False
    _MA_SHADOW_ERR = _ma_err

try:
    from news_agent import RealtimeNewsAgent
    HAS_NEWS_AGENT = True
except Exception:
    try:
        from MovingAveragelineTraid.execution.news_agent import RealtimeNewsAgent
        HAS_NEWS_AGENT = True
    except Exception:
        RealtimeNewsAgent = None
        HAS_NEWS_AGENT = False

# real trading/config.py 를 sys.modules['config']에 바인딩 (어댑터 로드 이전 필수)
_real_cfg_path = os.path.join(REAL_TRADING_PATH, "config.py")
if os.path.exists(_real_cfg_path):
    _real_spec = importlib.util.spec_from_file_location("config", _real_cfg_path)
    _real_cfg_mod = importlib.util.module_from_spec(_real_spec)
    sys.modules["config"] = _real_cfg_mod
    _real_spec.loader.exec_module(_real_cfg_mod)

try:
    from real_api_adapter import RealAPIAdapter
    HAS_REAL_API = True
except Exception as e:
    RealAPIAdapter = None
    HAS_REAL_API = False
    _REAL_API_ERR = e

try:
    from websocket_client import KiwoomWebSocketClient
    HAS_WS_CLIENT = True
except Exception:
    KiwoomWebSocketClient = None
    HAS_WS_CLIENT = False

WATCHLIST_PATH = os.path.join(CURRENT_DIR, "swing_60m_watchlist.json")
TOMORROW_WATCHLIST_PATH = os.path.join(CURRENT_DIR, "tomorrow_watchlist.json")
STATE_PATH = os.path.join(CURRENT_DIR, "swing_60m_state.json")
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
SWING_LOG_PATH = os.path.join(LOG_DIR, f"swing_60m_bot_{datetime.now().strftime('%Y%m%d')}.log")

logger = logging.getLogger("Swing60mBot")


def configure_swing_logger() -> None:
    """전용 60분봉 봇 로거 파일/콘솔 핸들러 설정"""
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    fmt = logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s")

    if not any(
        isinstance(h, logging.FileHandler)
        and os.path.abspath(getattr(h, "baseFilename", "")) == os.path.abspath(SWING_LOG_PATH)
        for h in root_logger.handlers
    ):
        fh = logging.FileHandler(SWING_LOG_PATH, encoding="utf-8")
        fh.setFormatter(fmt)
        root_logger.addHandler(fh)

    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root_logger.handlers):
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root_logger.addHandler(sh)


DEFAULT_KRX_ONLY_CODES: Dict[str, str] = {
    "042510": "라온시큐어",
    "281740": "레이크머티리얼즈",
    "340450": "지씨지놈",
}

DEFAULT_NXT_CODES: Dict[str, str] = {
    "181710": "NHN",
    "099320": "쎄트렉아이",
    "323280": "태성",
    "065350": "신성델타테크",
    "056190": "SFA",
    "218410": "RFHIC",
}


def normalize_code(code: Any) -> str:
    """종목코드 6자리 정규화 (_AL/_NX 및 선행 'A' 제거)"""
    clean = str(code or "").replace("_AL", "").replace("_NX", "").strip()
    if clean.startswith("A") and len(clean) == 7:
        clean = clean[1:]
    if clean.isdigit() and len(clean) < 6:
        clean = clean.zfill(6)
    return clean


def resolve_active_watchlist_path(
    explicit_path: Optional[str] = None, now_dt: Optional[datetime] = None
) -> str:
    """
    활성 워치리스트 경로 결정:
    1) --watchlist 로 명시 지정된 경우 해당 파일 사용
    2) tomorrow_watchlist.json 에 종목이 등록되어 있고 target_date 가 도래(또는 미지정)한 경우 우선 사용
    3) 그 외 기본 swing_60m_watchlist.json 사용
    """
    if explicit_path:
        return explicit_path

    if os.path.exists(TOMORROW_WATCHLIST_PATH):
        try:
            with open(TOMORROW_WATCHLIST_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                krx_c = data.get("krx_only_codes") or {}
                nxt_c = data.get("nxt_codes") or {}
                if (isinstance(krx_c, dict) and len(krx_c) > 0) or (isinstance(nxt_c, dict) and len(nxt_c) > 0):
                    target_dt = str(data.get("target_date", "") or "").replace("-", "").replace("/", "").strip()[:8]
                    today_str = (now_dt or datetime.now()).strftime("%Y%m%d")
                    if not target_dt or today_str >= target_dt:
                        return TOMORROW_WATCHLIST_PATH
        except Exception:
            pass
    return WATCHLIST_PATH


def load_watchlist_config(path: str = WATCHLIST_PATH) -> Tuple[Dict[str, str], Dict[str, str]]:
    """워치리스트 JSON 로드 (미존재 시 기본 9종목 반환)"""
    krx_map = dict(DEFAULT_KRX_ONLY_CODES)
    nxt_map = dict(DEFAULT_NXT_CODES)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                if isinstance(data.get("krx_only_codes"), dict):
                    krx_map = {normalize_code(k): str(v) for k, v in data["krx_only_codes"].items() if normalize_code(k)}
                if isinstance(data.get("nxt_codes"), dict):
                    nxt_map = {normalize_code(k): str(v) for k, v in data["nxt_codes"].items() if normalize_code(k)}
        except Exception as e:
            logger.warning(f"watchlist 설정 로드 실패(기본값 사용): {e}")
    return krx_map, nxt_map


def get_krx_tick_size(price: float) -> int:
    """한국거래소 호가 단위 반환"""
    if price is None or (isinstance(price, float) and np.isnan(price)) or price <= 0:
        return 1
    if price < 2000:
        return 1
    if price < 5000:
        return 5
    if price < 20000:
        return 10
    if price < 50000:
        return 50
    if price < 200000:
        return 100
    if price < 500000:
        return 500
    return 1000


def align_to_tick(price: float) -> int:
    if price is None or (isinstance(price, float) and np.isnan(price)) or price <= 0:
        return 0
    tick = get_krx_tick_size(price)
    return int((int(price) // tick) * tick)


def get_smart_buy_price(price: float) -> int:
    """+1~2호가 공격적 지정가 (슬리피지 +0.35% 이내)"""
    base_p = align_to_tick(price)
    if base_p <= 0:
        return 0
    tick = get_krx_tick_size(base_p)
    if (tick * 2) / base_p <= 0.003:
        return base_p + (tick * 2)
    if tick / base_p <= 0.0035:
        return base_p + tick
    return base_p


def get_smart_sell_price(price: float, best_bid: float = 0.0) -> int:
    """시간외 지정가 매도 체결률 확보용 -1~2호가 지정가 (슬리피지 -0.35% 이내)"""
    ref_p = best_bid if best_bid and best_bid > 0 else price
    base_p = align_to_tick(ref_p)
    if base_p <= 0:
        return 0
    tick = get_krx_tick_size(max(1, base_p - 1))
    if (tick * 2) / base_p <= 0.003:
        return max(tick, base_p - (tick * 2))
    if tick / base_p <= 0.0035:
        return max(tick, base_p - tick)
    return base_p


def get_venue_session_state(
    venue: str,
    now_dt: Optional[datetime] = None,
    allow_krx_aftermarket: bool = True,
) -> Tuple[bool, str, str]:
    """
    종목 구분(NXT vs KRX)별 현재 매매 가능 여부 및 주문 거래소 반환:
    - NXT: 08:00~08:50(NXT), 09:00~15:30(KRX), 15:40~20:00(NXT)
    - KRX: 08:00~08:59 대기(매매불가), 09:00~15:30(KRX), 15:40~20:00(SOR 애프터장)
    """
    dt = now_dt or datetime.now()
    if dt.weekday() >= 5:
        return False, "주말휴장", ""

    now_t = dt.time()
    v = "KRX" if str(venue).upper() == "KRX" else "NXT"

    if dtime(8, 0, 0) <= now_t < dtime(8, 50, 0):
        if v == "NXT":
            return True, "NXT 프리마켓(08:00~08:50)", "NXT"
        return False, "KRX 정규장 대기(09:00개시)", ""

    if dtime(8, 50, 0) <= now_t < dtime(9, 0, 0):
        return False, "정규장 동시호가(08:50~09:00)", ""

    if dtime(9, 0, 0) <= now_t < dtime(15, 19, 30):
        return True, "KRX 정규장(09:00~15:19:30)", "KRX"

    if dtime(15, 19, 30) <= now_t < dtime(15, 30, 0):
        return False, "KRX 종가 동시호가(15:19:30~15:30:00)", ""

    if dtime(15, 30, 0) <= now_t < dtime(15, 40, 0):
        return False, "장후 동시호가 전환(15:30~15:40)", ""

    if dtime(15, 40, 0) <= now_t < dtime(20, 0, 0):
        if v == "NXT":
            return True, "NXT 애프터마켓(15:40~20:00)", "NXT"
        if allow_krx_aftermarket:
            return True, "SOR 애프터마켓(15:40~20:00)", "SOR"
        return False, "KRX 장마감", ""

    return False, "장운영 시간외", ""


def get_open_stabilization_block(
    now_dt: Optional[datetime],
    venue: str,
    blackout_minutes: int = 3,
) -> Tuple[bool, str]:
    """
    개장 극초반(프리마켓 08:00~08:03, 정규장 09:00~09:03) 신규 풀매수 진입 블랙아웃 여부 반환.
    - 보유 포지션의 청산 감시(60m DC / 기준선 이탈)는 블랙아웃 대상에서 제외해 항상 즉시 대응.
    """
    if blackout_minutes <= 0:
        return False, ""
    dt = now_dt or datetime.now()
    if dt.weekday() >= 5:
        return False, ""
    now_t = dt.time()
    v = "KRX" if str(venue).upper() == "KRX" else "NXT"
    bm = min(15, max(1, int(blackout_minutes)))

    if v == "NXT" and dtime(8, 0, 0) <= now_t < dtime(8, bm, 0):
        return True, f"프리마켓 개시 {bm}분 안정화 대기(08:{bm:02d}개시)"
    if dtime(9, 0, 0) <= now_t < dtime(9, bm, 0):
        return True, f"정규장 시초 {bm}분 안정화 대기(09:{bm:02d}개시)"
    return False, ""


def get_rvp_entry_requirements(now_dt: Optional[datetime] = None) -> Dict[str, Any]:
    """
    시간대별 RVP 최소 허들 & 횡보장(10:00~14:30) 돌파 필터 기준 반환:
      - 08:00~09:30 (프리마켓·개장 초반): rvp60 >= 85%, rvp180 >= 80%
      - 09:30~10:00 (오전 2차 수급전환) : rvp60 >= 100%, rvp180 >= 95%
      - 10:00~14:30 (장중 순환매 선별) : rvp60 >= 120%, rvp180 >= 105%, 3m 활동성 >= 1.20x, 3m 순매수 > 0
      - 14:30~20:00 (장후반·애프터)    : rvp60 >= 100%, rvp180 >= 95%
    """
    dt = now_dt or datetime.now()
    now_t = dt.time()
    if dtime(8, 0, 0) <= now_t < dtime(9, 30, 0):
        return {
            "rvp60_min": 85.0,
            "rvp180_min": 80.0,
            "activity_min": 0.0,
            "require_net_buy_pos": False,
            "label": "초반(>=85%)",
        }
    if dtime(9, 30, 0) <= now_t < dtime(10, 0, 0):
        return {
            "rvp60_min": 100.0,
            "rvp180_min": 95.0,
            "activity_min": 0.0,
            "require_net_buy_pos": False,
            "label": "오전전환(>=100%)",
        }
    if dtime(10, 0, 0) <= now_t < dtime(14, 30, 0):
        return {
            "rvp60_min": 120.0,
            "rvp180_min": 105.0,
            "activity_min": 1.20,
            "require_net_buy_pos": True,
            "label": "장중순환매(>=120%·활동>=1.2x)",
        }
    if dtime(14, 30, 0) <= now_t < dtime(20, 0, 0):
        return {
            "rvp60_min": 100.0,
            "rvp180_min": 95.0,
            "activity_min": 0.0,
            "require_net_buy_pos": False,
            "label": "후반·애프터(>=100%)",
        }
    return {
        "rvp60_min": 85.0,
        "rvp180_min": 80.0,
        "activity_min": 0.0,
        "require_net_buy_pos": False,
        "label": "시간외(>=85%)",
    }


def inject_live_price_60m(
    df_60m: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    now_dt: Optional[datetime] = None,
) -> pd.DataFrame:
    """
    60분봉 DataFrame에 실시간 현재가 반영:
    - 현재 시(HH:00)의 봉이 이미 존재하면 종가/고가/저가 실시간 갱신
    - 현재 시가 직전 완성봉보다 뒤라면 직전 완성봉을 덮어쓰지 않고 새 실시간 봉 추가
    """
    if df_60m is None or df_60m.empty:
        return pd.DataFrame()

    df = df_60m.copy()
    has_dt_index = isinstance(df.index, pd.DatetimeIndex)
    if not has_dt_index and "time" in df.columns:
        df["time"] = pd.to_datetime(df["time"], errors="coerce")
        df = df.dropna(subset=["time"]).set_index("time")
        has_dt_index = isinstance(df.index, pd.DatetimeIndex)

    if has_dt_index:
        df = df.sort_index()

    for col in ("open", "high", "low", "close"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").ffill().astype(float)
    if "volume" in df.columns:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0).astype(float)
    else:
        df["volume"] = 0.0

    if current_price is None or float(current_price) <= 0 or len(df) == 0:
        return df

    cp = float(current_price)
    if has_dt_index and now_dt is not None:
        cur_hour_ts = pd.Timestamp(now_dt.replace(minute=0, second=0, microsecond=0))
        last_ts = pd.Timestamp(df.index[-1])
        if cur_hour_ts > last_ts:
            new_row = pd.DataFrame(
                {"open": [cp], "high": [cp], "low": [cp], "close": [cp], "volume": [0.0]},
                index=[cur_hour_ts],
            )
            df = pd.concat([df, new_row])
            return df

    last_idx = df.index[-1]
    df.at[last_idx, "close"] = cp
    if cp > float(df.at[last_idx, "high"]):
        df.at[last_idx, "high"] = cp
    if cp < float(df.at[last_idx, "low"]):
        df.at[last_idx, "low"] = cp
    return df


def _estimate_tema_gc_cross_price(
    price_cur: float, t5_cur: float, t20_cur: float, p1: int = 5, p2: int = 20
) -> float:
    """
    현재 봉(gc_bars_ago == 0)에서 TEMA(p1)==TEMA(p2)가 교차한 정확한 이론 분기가격(P_cross) 산출.
    - TEMA_p(P) = base_p + w_p * P (w_p = 1 - (1 - 2/(p+1))^3) 로 선형이므로,
      P_cross = price_cur - (t5_cur - t20_cur) / (w1 - w2).
    - 직전 봉 종가(closes[idx-1]) 대비 이격으로 과추격을 재면, 하락 조정 뒤 골든크로스 자체가
      +2.6%~+4% 상승 지점에서 발생하는 프리마켓·장초반 타점이 영구 차단되는 버그를 방지한다.
    """
    if price_cur <= 0:
        return 0.0
    a1 = 2.0 / (float(p1) + 1.0)
    a2 = 2.0 / (float(p2) + 1.0)
    w1 = 1.0 - (1.0 - a1) ** 3
    w2 = 1.0 - (1.0 - a2) ** 3
    dw = w1 - w2
    if dw <= 1e-9:
        return price_cur
    p_cross = float(price_cur) - float(t5_cur - t20_cur) / dw
    return p_cross if p_cross > 0 else price_cur


def evaluate_60m_signals(
    df_60m: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    max_gc_bars_ago: int = 2,
    max_chase_pct: float = 2.5,
    max_seryek_bars_ago: int = 1,
    gate_high_band_pct: float = 1.5,
) -> Dict[str, Any]:
    """
    60분봉 TEMA 5-20 / 5-60 크로스 및 60분봉 급등관문선·급등관문고가선·기준선(theme_gijun)·세력선(theme_seryek) 산출
    """
    empty = {
        "valid": False,
        "price": 0.0,
        "tema5": 0.0,
        "tema20": 0.0,
        "tema60": 0.0,
        "tema5_prev": 0.0,
        "tema20_prev": 0.0,
        "tema60_prev": 0.0,
        "t5_slope": 0.0,
        "gap_pct": 0.0,
        "gap_5_60_pct": 0.0,
        "gate_60m": 0.0,
        "gate_high_60m": 0.0,
        "dist_gate_high_60m_pct": 0.0,
        "is_near_gate_high_60m": False,
        "gijun_60m": 0.0,
        "seryek_60m": 0.0,
        "dist_seryek_60m_pct": 0.0,
        "is_above_gate_gijun_60m": False,
        "seryek_breakout_now": False,
        "seryek_breakout_bars_ago": None,
        "is_seryek_entry_ready": False,
        "is_gc_bull": False,
        "is_5_60_bull": False,
        "cross_dn_5_60_recent": False,
        "gc_bars_ago": None,
        "gc_close": 0.0,
        "price_vs_gc_pct": 0.0,
        "is_entry_gc_ready": False,
        "dc_sell_signal": False,
        "dc_reason": "",
        "dc_5_60_sell_signal": False,
        "dc_5_60_reason": "",
    }
    if df_60m is None or len(df_60m) < 25:
        return empty

    df_live = inject_live_price_60m(df_60m, current_price=current_price, now_dt=now_dt)
    if df_live.empty or len(df_live) < 25:
        return empty

    df_ind = calculate_all_60m_indicators(df_live, p1=5, p2=20, p_slow=60)
    t5 = df_ind["tema_fast"]
    t20 = df_ind["tema_slow"]
    closes = df_ind["close"]
    t60 = df_ind["tema60"] if "tema60" in df_ind.columns else calculate_tema(closes, 60)

    t5_cur = float(t5.iloc[-1])
    t20_cur = float(t20.iloc[-1])
    t60_cur = float(t60.iloc[-1]) if pd.notna(t60.iloc[-1]) else 0.0
    t5_prev = float(t5.iloc[-2])
    t20_prev = float(t20.iloc[-2])
    t60_prev = float(t60.iloc[-2]) if pd.notna(t60.iloc[-2]) else 0.0
    price_cur = float(closes.iloc[-1])

    if any(np.isnan(v) for v in (t5_cur, t20_cur, t5_prev, t20_prev, price_cur)) or t20_cur <= 0:
        return empty

    gate_val = 0.0
    if "theme_gate" in df_ind.columns and pd.notna(df_ind["theme_gate"].iloc[-1]):
        gate_val = float(df_ind["theme_gate"].iloc[-1])

    gate_high_val = 0.0
    if "theme_gate_high" in df_ind.columns and pd.notna(df_ind["theme_gate_high"].iloc[-1]):
        gate_high_val = float(df_ind["theme_gate_high"].iloc[-1])
    dist_gate_high_60m_pct = ((price_cur - gate_high_val) / gate_high_val * 100.0) if gate_high_val > 0 else 0.0
    is_near_gate_high_60m = bool(
        gate_high_band_pct > 0
        and gate_high_val > 0
        and abs(dist_gate_high_60m_pct) <= float(gate_high_band_pct)
    )

    gijun_val = 0.0
    if "theme_gijun" in df_ind.columns and pd.notna(df_ind["theme_gijun"].iloc[-1]):
        gijun_val = float(df_ind["theme_gijun"].iloc[-1])

    seryek_val = 0.0
    if "theme_seryek" in df_ind.columns and pd.notna(df_ind["theme_seryek"].iloc[-1]):
        seryek_val = float(df_ind["theme_seryek"].iloc[-1])

    is_above_gate_gijun_60m = bool(
        gate_val > 0 and gijun_val > 0 and price_cur > gate_val and price_cur > gijun_val
    )
    dist_seryek_60m_pct = ((price_cur - seryek_val) / seryek_val * 100.0) if seryek_val > 0 else 0.0

    seryek_breakout_s = (
        df_ind["seryek_breakout_signal"].fillna(False)
        if "seryek_breakout_signal" in df_ind.columns
        else pd.Series(False, index=df_ind.index)
    )
    seryek_breakout_now = bool(seryek_breakout_s.iloc[-1])
    seryek_breakout_bars_ago = None
    for idx in range(len(df_ind) - 1, 0, -1):
        if bool(seryek_breakout_s.iloc[idx]):
            seryek_breakout_bars_ago = (len(df_ind) - 1) - idx
            break

    is_seryek_entry_ready = bool(
        is_above_gate_gijun_60m
        and seryek_val > 0
        and price_cur > seryek_val
        and seryek_breakout_bars_ago is not None
        and seryek_breakout_bars_ago <= max_seryek_bars_ago
    )

    gap_pct = (t5_cur - t20_cur) / t20_cur * 100.0
    t5_slope = t5_cur - t5_prev
    is_gc_bull = t5_cur > t20_cur

    cross_up_s = (t5.shift(1) <= t20.shift(1)) & (t5 > t20)
    cross_dn_s = (t5.shift(1) >= t20.shift(1)) & (t5 < t20)

    gap_5_60_pct = ((t5_cur - t60_cur) / t60_cur * 100.0) if t60_cur > 0 else 0.0
    is_5_60_bull = bool(t60_cur > 0 and t5_cur > t60_cur)
    cross_dn_5_60_s = (t5.shift(1) >= t60.shift(1)) & (t5 < t60)
    cross_dn_5_60_recent = bool(
        t60_cur > 0
        and (
            bool(cross_dn_5_60_s.iloc[-1])
            or (len(df_ind) >= 3 and bool(cross_dn_5_60_s.iloc[-2]))
        )
    )

    gc_bars_ago = None
    gc_close = 0.0
    gc_ref_price = 0.0
    if is_gc_bull:
        for idx in range(len(df_ind) - 1, 0, -1):
            if bool(cross_up_s.iloc[idx]):
                gc_bars_ago = (len(df_ind) - 1) - idx
                gc_close = float(closes.iloc[idx])
                # ② gc_bars_ago == 0 일 때 자기 자신(0.0% 우회)도, 직전봉 종가(반등 GC 원천차단)도 아닌
                #    현재 봉 내 정확한 TEMA 5==TEMA 20 교차 이론가격(P_cross) 기준으로 순수 과추격(+2.5%) 판정!
                if gc_bars_ago == 0:
                    gc_ref_price = _estimate_tema_gc_cross_price(price_cur, t5_cur, t20_cur, p1=5, p2=20)
                else:
                    gc_ref_price = gc_close
                break

    price_vs_gc_pct = ((price_cur - gc_ref_price) / gc_ref_price * 100.0) if gc_ref_price > 0 else 0.0
    is_entry_gc_ready = bool(
        is_gc_bull
        and gc_bars_ago is not None
        and gc_bars_ago <= max_gc_bars_ago
        and price_vs_gc_pct <= max_chase_pct
    )

    dc_sell_signal = False
    dc_reason = ""
    if not is_gc_bull:
        if bool(cross_dn_s.iloc[-1]) and gap_pct <= -0.10:
            dc_sell_signal = True
            dc_reason = f"60분봉 TEMA 5-20 실시간 데드크로스(이격 {gap_pct:+.2f}%)"
        elif len(df_ind) >= 3 and bool(cross_dn_s.iloc[-2]):
            dc_sell_signal = True
            dc_reason = f"60분봉 TEMA 5-20 직전완성봉 확정 데드크로스(이격 {gap_pct:+.2f}%)"
        elif gap_pct <= -0.15:
            dc_sell_signal = True
            dc_reason = f"60분봉 TEMA 5-20 하향 이탈({gap_pct:+.2f}%)"

    dc_5_60_sell_signal = False
    dc_5_60_reason = ""
    if t60_cur > 0 and not is_5_60_bull:
        if bool(cross_dn_5_60_s.iloc[-1]) and gap_5_60_pct <= -0.10:
            dc_5_60_sell_signal = True
            dc_5_60_reason = f"60분봉 TEMA 5-60 실시간 데드크로스(이격 {gap_5_60_pct:+.2f}%)"
        elif len(df_ind) >= 3 and bool(cross_dn_5_60_s.iloc[-2]):
            dc_5_60_sell_signal = True
            dc_5_60_reason = f"60분봉 TEMA 5-60 직전완성봉 확정 데드크로스(이격 {gap_5_60_pct:+.2f}%)"
        elif gap_5_60_pct <= -0.15:
            dc_5_60_sell_signal = True
            dc_5_60_reason = f"60분봉 TEMA 5-60 하향 이탈({gap_5_60_pct:+.2f}%)"

    return {
        "valid": True,
        "price": price_cur,
        "tema5": t5_cur,
        "tema20": t20_cur,
        "tema60": t60_cur,
        "tema5_prev": t5_prev,
        "tema20_prev": t20_prev,
        "tema60_prev": t60_prev,
        "t5_slope": t5_slope,
        "gap_pct": gap_pct,
        "gap_5_60_pct": gap_5_60_pct,
        "gate_60m": gate_val,
        "gate_high_60m": gate_high_val,
        "dist_gate_high_60m_pct": dist_gate_high_60m_pct,
        "is_near_gate_high_60m": is_near_gate_high_60m,
        "gijun_60m": gijun_val,
        "seryek_60m": seryek_val,
        "dist_seryek_60m_pct": dist_seryek_60m_pct,
        "is_above_gate_gijun_60m": is_above_gate_gijun_60m,
        "seryek_breakout_now": seryek_breakout_now,
        "seryek_breakout_bars_ago": seryek_breakout_bars_ago,
        "is_seryek_entry_ready": is_seryek_entry_ready,
        "is_gc_bull": is_gc_bull,
        "is_5_60_bull": is_5_60_bull,
        "cross_dn_5_60_recent": cross_dn_5_60_recent,
        "gc_bars_ago": gc_bars_ago,
        "gc_close": gc_close,
        "price_vs_gc_pct": price_vs_gc_pct,
        "is_entry_gc_ready": is_entry_gc_ready,
        "dc_sell_signal": dc_sell_signal,
        "dc_reason": dc_reason,
        "dc_5_60_sell_signal": dc_5_60_sell_signal,
        "dc_5_60_reason": dc_5_60_reason,
    }


def evaluate_60m_exit(
    sig_60m: Dict[str, Any],
    live_price: float,
    was_above_60m_gijun: bool,
    gijun_buffer_pct: float = 0.0,
    take_profit_pct: float = 0.0,
    entry_price: float = 0.0,
    ref_gijun_60m: Optional[float] = None,
    min_profit_pct: float = 1.5,
    was_in_profit: Optional[bool] = None,
    was_t5_above_t60: Optional[bool] = None,
    state_out: Optional[Dict[str, Any]] = None,
    bep_armed: Optional[bool] = None,
    bep_trigger_pct: float = 1.2,
    bep_floor_pct: float = 0.4,
    hard_stop_pct: float = 4.0,
) -> Tuple[bool, str, bool]:
    """
    60분봉 보유 청산 판정:
      1) 선택 목표 수익률(`take_profit_pct > 0`) 도달 시 전량 시장가 익절
      2) 본전 보호선: 고점 `+1.2%` 도달 시 `bep_armed=True` 활성화, 이후 `+0.4%` 이하로 회귀 시 즉시 익절
      3) 비상 하드 손절 캡: 수익(`+1.5%`) 도달 전(`effective_profitable == False`) 진입가 대비 `-4.0%` 이하 급락 시 즉시 손절
      4) 수익 발생 전(`effective_profitable == False`, 누적 수익 >= min_profit_pct 미도달):
         - TEMA 5-20 DC는 유예하고 **TEMA 5-60 데드크로스**를 손절라인으로 적용
         - (단, 진입 시부터 TEMA5 < TEMA60 이고 아직 60선 상향 돌파 이력이 없는 미돌파 구간은 5-20 DC 폴백)
      5) 수익 발생 후(`effective_profitable == True`, 또는 매수가 미상 레거시):
         - 60분봉 TEMA 5-20 데드크로스 시 즉시 전량 시장가 추세 청산
         - 5-20 DC 미발생 & 현재 수익중(`>= min_profit_pct`) 상태에서 60분봉 기준선 상향 변곡 발생 시 전량 익절
    """
    gijun_60m = float(sig_60m.get("gijun_60m", 0.0) or 0.0)
    updated_above = bool(was_above_60m_gijun or (gijun_60m > 0 and live_price >= gijun_60m * 1.001))

    has_entry = bool(entry_price and entry_price > 0)
    pnl_pct = 0.0
    if has_entry and live_price > 0:
        pnl_pct = (live_price - entry_price) / entry_price * 100.0

    cur_bep_hit = bool(has_entry and live_price > 0 and bep_trigger_pct > 0 and pnl_pct >= float(bep_trigger_pct))
    updated_bep_armed = bool(bep_armed) or cur_bep_hit
    cur_profitable = bool(has_entry and live_price > 0 and pnl_pct >= float(min_profit_pct))
    effective_profitable = bool(was_in_profit or cur_profitable) if has_entry else True

    t60_val = float(sig_60m.get("tema60", 0.0) or 0.0)
    t5_val = float(sig_60m.get("tema5", 0.0) or 0.0)
    has_5_60_data = bool(t60_val > 0 or ("dc_5_60_sell_signal" in sig_60m))
    is_5_60_bull_sig = bool(sig_60m.get("is_5_60_bull", (t60_val > 0 and t5_val > t60_val)))
    cross_5_60_recent = bool(sig_60m.get("cross_dn_5_60_recent", False))
    if was_t5_above_t60 is None:
        updated_t5_above_t60 = bool(is_5_60_bull_sig or cross_5_60_recent or ("dc_5_60_sell_signal" in sig_60m and t60_val <= 0))
    else:
        updated_t5_above_t60 = bool(was_t5_above_t60 or is_5_60_bull_sig)

    if effective_profitable:
        stop_mode = "5-20DC(수익발생후)" if has_entry else "5-20DC(기본)"
    elif has_5_60_data and updated_t5_above_t60:
        stop_mode = "5-60DC(수익발생전)"
    else:
        stop_mode = "5-20DC(60선미돌파폴백)"

    if state_out is not None:
        state_out["was_in_profit"] = bool(was_in_profit or cur_profitable)
        state_out["bep_armed"] = updated_bep_armed
        state_out["was_t5_above_t60"] = updated_t5_above_t60
        state_out["stop_mode"] = stop_mode

    if take_profit_pct and take_profit_pct > 0 and has_entry and live_price > 0:
        if pnl_pct >= float(take_profit_pct):
            return True, f"목표 수익률(+{take_profit_pct:.1f}%) 도달 익절({pnl_pct:+.2f}%)", updated_above

    if updated_bep_armed and has_entry and live_price > 0 and bep_trigger_pct > 0:
        if pnl_pct <= float(bep_floor_pct):
            return (
                True,
                f"본전보호선(+{float(bep_floor_pct):.1f}%) 방어 청산(고점+{float(bep_trigger_pct):.1f}% 도달 후 {pnl_pct:+.2f}%)",
                updated_above,
            )

    if not effective_profitable:
        if hard_stop_pct and hard_stop_pct > 0 and has_entry and live_price > 0:
            if pnl_pct <= -abs(float(hard_stop_pct)):
                return (
                    True,
                    f"비상 하드손절(-{abs(float(hard_stop_pct)):.1f}% 캡 도달 · {pnl_pct:+.2f}%)",
                    updated_above,
                )
        if has_5_60_data and updated_t5_above_t60:
            if sig_60m.get("dc_5_60_sell_signal"):
                reason_560 = sig_60m.get("dc_5_60_reason") or "60분봉 TEMA 5-60 데드크로스"
                return True, f"수익발생전 손절: {reason_560} ({pnl_pct:+.2f}%)", updated_above
            return False, "", updated_above
        # 진입 시부터 60선 아래에 머문 미돌파 구간 폴백 손절
        if sig_60m.get("dc_sell_signal"):
            base_dc = sig_60m.get("dc_reason") or "60분봉 TEMA 5-20 데드크로스"
            return True, f"수익발생전(60선미돌파) {base_dc}", updated_above
        return False, "", updated_above

    if sig_60m.get("dc_sell_signal"):
        return True, sig_60m.get("dc_reason") or "60분봉 TEMA 5-20 데드크로스", updated_above

    # 5-20 데드크로스 미발생 & 현재 수익중 상태에서 60분봉 기준선 상향 변곡 발생 시 전량 익절
    if (
        ref_gijun_60m is not None
        and sig_60m.get("is_gc_bull")
        and has_entry
        and cur_profitable
        and gijun_60m > 0
    ):
        ref_g = float(ref_gijun_60m)
        if ref_g > 0:
            stepped_up = (gijun_60m > ref_g * 1.002) and (gijun_60m > entry_price * 1.003)
        else:
            stepped_up = gijun_60m > entry_price * 1.005
        if stepped_up:
            return (
                True,
                f"60분봉 기준선 상향 변곡({ref_g:,.0f}→{gijun_60m:,.0f}원) 전량 익절({pnl_pct:+.2f}%)",
                updated_above,
            )

    return False, "", updated_above


def _size_score_from_eok(tv_eok: float) -> float:
    if tv_eok >= 300.0:
        return 8.0
    if tv_eok >= 150.0:
        return 6.0
    if tv_eok >= 70.0:
        return 4.0
    if tv_eok >= 25.0:
        return 2.0
    return 1.0


def _flow_size_score_from_v3m(v_3m_krw: float, is_nxt: bool = False) -> float:
    """최근 3분 거래대금 절대 규모(0~8점): NXT는 유동성 0.2배 보정, KRX 3분 25억(분당 ~8.3억) 이상 만점"""
    s = 0.2 if is_nxt else 1.0
    v_equiv_eok = (max(0.0, float(v_3m_krw)) / 1e8) / s
    if v_equiv_eok >= 25.0:
        return 8.0
    if v_equiv_eok >= 12.0:
        return 6.0
    if v_equiv_eok >= 5.0:
        return 4.0
    if v_equiv_eok >= 2.0:
        return 2.0
    return 1.0


def score_60m_entry_candidate(
    day_ret_pct: float,
    daily_metrics: Dict[str, Any],
    sig_60m: Dict[str, Any],
    rvp_info: Optional[Dict[str, Any]] = None,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    9종목 풀 중 1종목 풀매수 우선순위 100점 스코어링:
      1) 당일 상승률(힘)         : 35점
      2) 거래대금 비율·규모       : 30점 (비율 22 + 절대대금 8)
         - 프리/애프터 및 09:00~09:30 장초반: 실시간 3분 거래대금(v_3m)·동시간대 대비 폭증비율(activity_3m) 근거
         - 09:30~15:30 정규장 중반 이후   : 일봉 당일 누적과 3분 수급 폭증 점진 결합(오후 순환매 즉시 포착)
      3) 일봉 기준·세력선 & 3-5 GC : 20점
      4) 실시간 체결강도(RVP)·각도  : 15점
    """
    # 1) 상승률 (35점)
    score_ret = min(35.0, max(0.0, (float(day_ret_pct) + 1.0) / 21.0 * 35.0))

    # 2) 거래대금 비율 + 규모 (30점)
    rvp_info = rvp_info or {}
    rvp_valid = bool(rvp_info.get("rvp_valid", False))
    v_3m = float(rvp_info.get("v_3m", 0.0) or 0.0)
    act_3m = float(rvp_info.get("activity_3m", 0.0) or 0.0)
    flow_is_nxt = bool(rvp_info.get("is_nxt", False))

    tv_ratio = float(daily_metrics.get("tv_ratio_pct", 0.0) or 0.0)
    today_tv_eok = float(daily_metrics.get("today_tv_eok", 0.0) or 0.0)
    today_tv_is_live = bool(daily_metrics.get("today_tv_is_live", True))

    daily_ratio_score = min(22.0, max(0.0, (tv_ratio - 50.0) / 350.0 * 22.0)) if today_tv_is_live else 0.0
    daily_size_score = _size_score_from_eok(today_tv_eok) if today_tv_is_live else 1.0

    has_flow_tv = rvp_valid and v_3m > 0.0 and act_3m > 0.0
    flow_ratio_pct = act_3m * 100.0
    flow_ratio_score = min(22.0, max(0.0, (flow_ratio_pct - 50.0) / 350.0 * 22.0)) if has_flow_tv else 0.0
    flow_size_score = _flow_size_score_from_v3m(v_3m, is_nxt=flow_is_nxt) if has_flow_tv else 1.0

    if not has_flow_tv:
        score_tv_ratio = daily_ratio_score
        score_tv_size = daily_size_score
        eff_ratio_pct = tv_ratio if today_tv_is_live else 0.0
        tv_mode = "일봉" if today_tv_is_live else "대기"
    elif now_dt is None:
        score_tv_ratio = max(daily_ratio_score, flow_ratio_score)
        score_tv_size = max(daily_size_score, flow_size_score)
        eff_ratio_pct = max(tv_ratio, flow_ratio_pct)
        tv_mode = "일봉+3m"
    else:
        t_cur = now_dt.time()
        in_regular = dtime(9, 0, 0) <= t_cur < dtime(15, 30, 0)
        mins_from_0900 = (t_cur.hour * 60 + t_cur.minute + t_cur.second / 60.0) - 540.0
        if (not in_regular) or (not today_tv_is_live) or (mins_from_0900 < 30.0):
            # 프리마켓·애프터마켓·정규장 초반 30분(09:00~09:30): 3분 실시간 동시간대 수급 근거 사용
            score_tv_ratio = flow_ratio_score
            score_tv_size = flow_size_score
            eff_ratio_pct = flow_ratio_pct
            tv_mode = "3m수급"
        else:
            # 09:30 이후: 일봉 누적 점수와 3분 급증 점수를 부드럽게 결합해 오후 순환매도 놓치지 않음
            w_day = min(1.0, max(0.0, (mins_from_0900 - 30.0) / 30.0))
            blended_ratio = daily_ratio_score * w_day + flow_ratio_score * (1.0 - w_day)
            blended_size = daily_size_score * w_day + flow_size_score * (1.0 - w_day)
            score_tv_ratio = max(flow_ratio_score, blended_ratio)
            score_tv_size = max(flow_size_score, blended_size)
            eff_ratio_pct = max(flow_ratio_pct, tv_ratio * w_day + flow_ratio_pct * (1.0 - w_day))
            tv_mode = "일봉+3m"

    score_tv = score_tv_ratio + score_tv_size

    # 3) 일봉 기준선/세력선 & SMA 3-5 (20점)
    line_scores = []
    for key in ("dist_gijun_pct", "dist_seryek_pct"):
        d = float(daily_metrics.get(key, 999.0) or 999.0)
        if abs(d) > 200.0:
            continue
        if 0.0 <= d <= 8.0:
            line_scores.append(16.0)
        elif -3.5 <= d < 0.0:
            line_scores.append(12.5)
        elif (8.0 < d <= 16.0) or (-10.0 <= d < -3.5):
            line_scores.append(7.0)
        else:
            line_scores.append(2.0)
    score_line = max(line_scores) if line_scores else 2.0
    score_sma35 = 4.0 if daily_metrics.get("sma3_gt_5") else 0.0
    score_daily = min(20.0, score_line + score_sma35)

    # 4) 60m TEMA5 상승 기울기 & RVP 체결강도 (15점)
    score_slope = 5.0 if float(sig_60m.get("t5_slope", 0.0) or 0.0) > 0 else 0.0
    rvp_val = max(float(rvp_info.get("rvp60", 0.0) or 0.0), float(rvp_info.get("rvp180", 0.0) or 0.0))
    if not rvp_valid:
        score_rvp = 0.0  # 워밍업 미충족 종목 중립 5점 역설 제거 (Hard Gate와 일관 유지)
    elif rvp_val >= 140.0:
        score_rvp = 10.0
    elif rvp_val >= 110.0:
        score_rvp = 7.0
    elif rvp_val >= 85.0:
        score_rvp = 4.0
    else:
        score_rvp = 0.0
    score_flow = score_slope + score_rvp

    total = round(score_ret + score_tv + score_daily + score_flow, 2)
    return {
        "total": total,
        "score_ret": round(score_ret, 1),
        "score_tv": round(score_tv, 1),
        "score_daily": round(score_daily, 1),
        "score_flow": round(score_flow, 1),
        "eff_tv_ratio_pct": round(eff_ratio_pct, 1),
        "tv_mode": tv_mode,
    }


class Swing60mBot:
    """계좌 보유 마커(1주) 종목 + HTS 조건검색식 `Swing60m` 전용 60분봉 TEMA 5-20 멀티슬롯(기본 2슬롯×49%) 스윙 봇"""

    def __init__(
        self,
        dry_run: bool = False,
        enable_ws: bool = True,
        max_budget_pct: float = 49.0,
        max_slots: int = 2,
        allow_krx_aftermarket: bool = True,
        gijun_buffer_pct: float = 0.002,
        take_profit_pct: float = 0.0,
        min_profit_pct: float = 1.5,
        bep_trigger_pct: float = 1.2,
        bep_floor_pct: float = 0.4,
        hard_stop_pct: float = 4.0,
        gate_high_band_pct: float = 1.5,
        condition_name: str = "Swing60m",
        strict_condition: bool = False,
        api: Optional[Any] = None,
        watchlist_path: Optional[str] = None,
        only_watchlist: bool = False,
        require_seryek_breakout: bool = True,
        enable_shadow_ai: Optional[bool] = None,
        shadow_watchlist_path: str = HOLY_GRAIL_WATCHLIST_PATH,
        shadow_ttl_sec: float = 300.0,
        shadow_live: bool = False,
        shadow_client: Optional[Any] = None,
    ):
        if not HAS_REAL_API and api is None:
            raise RuntimeError(f"RealAPIAdapter 로드 실패: {_REAL_API_ERR}")

        self.dry_run = dry_run
        self.enable_ws = enable_ws and HAS_WS_CLIENT and (api is None)
        self.max_budget_pct = max(10.0, min(99.8, float(max_budget_pct)))
        self.max_slots = max(1, min(10, int(max_slots)))
        self.allow_krx_aftermarket = allow_krx_aftermarket
        self.gijun_buffer_pct = max(0.0, float(gijun_buffer_pct))
        self.take_profit_pct = max(0.0, float(take_profit_pct))
        self.min_profit_pct = max(0.0, float(min_profit_pct))
        self.bep_trigger_pct = max(0.0, float(bep_trigger_pct))
        self.bep_floor_pct = float(bep_floor_pct)
        self.hard_stop_pct = max(0.0, float(hard_stop_pct))
        self.gate_high_band_pct = max(0.0, float(gate_high_band_pct))
        self.condition_name = (condition_name or "").strip()
        self.strict_condition = bool(strict_condition)
        self._explicit_watchlist_path = watchlist_path
        self.only_watchlist = bool(only_watchlist)
        self.require_seryek_breakout = bool(require_seryek_breakout)

        self.api = api if api is not None else RealAPIAdapter()
        self._active_watchlist_path = resolve_active_watchlist_path(self._explicit_watchlist_path)
        self._watchlist_mtime = (
            os.path.getmtime(self._active_watchlist_path)
            if os.path.exists(self._active_watchlist_path)
            else 0.0
        )
        self.krx_map, self.nxt_map = load_watchlist_config(self._active_watchlist_path)
        self.strength_engine = ExecutionStrengthEngine()
        self._api_lock = threading.RLock()
        self.live_ticks: Dict[str, Dict[str, float]] = {}
        self.live_orderbooks: Dict[str, Dict[str, float]] = {}
        self._v_ref_cache: Dict[str, float] = {}
        self._daily_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._m60_cache: Dict[str, Tuple[float, int, pd.DataFrame]] = {}
        self._m1_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._investor_flow_cache: Dict[str, Tuple[float, Dict[str, int]]] = {}
        self._ka10003_seeded: set[str] = set()
        self._held_codes: set[str] = set()
        self._last_session_key: str = ""
        self._shadow_now_dt: Optional[datetime] = None
        self._tick_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._flow_worker_thread: Optional[threading.Thread] = None
        self._cond_lock = threading.Lock()
        self.cond_picks: Dict[str, Dict[str, Any]] = {}
        self._cond_date: str = datetime.now().strftime("%Y%m%d")
        self.ws_client = None
        self.ws_thread: Optional[threading.Thread] = None

        self.state = self._load_state()
        if self.enable_ws:
            self._start_ws_daemon()

        self.news_agent = RealtimeNewsAgent(init_ai=False) if HAS_NEWS_AGENT else None
        self.shadow_sidecar: Optional[Any] = None
        shadow_enabled = (
            bool(enable_shadow_ai)
            if enable_shadow_ai is not None
            else bool(HAS_MULTI_AGENT_SHADOW and api is None)
        )
        if shadow_enabled and HAS_MULTI_AGENT_SHADOW and MultiAgentShadowSidecar is not None:
            self.shadow_sidecar = MultiAgentShadowSidecar(
                snapshot_fetcher=self._build_shadow_snapshot,
                watchlist_path=shadow_watchlist_path,
                live=shadow_live,
                ttl_sec=shadow_ttl_sec,
                client=shadow_client,
                auto_fallback_local=True,
            )
            self.shadow_sidecar.start()

    def _default_state(self) -> Dict[str, Any]:
        return {
            "positions": [],
            "active_code": None,
            "active_name": "",
            "marker_qty": 0,
            "bot_qty": 0,
            "entry_price": 0.0,
            "entry_time": "",
            "entry_venue": "",
            "was_above_60m_gijun": False,
            "was_in_profit": False,
            "bep_armed": False,
            "was_t5_above_t60": None,
            "ref_gijun_60m": None,
            "pending_buy": None,
            "pending_sell": None,
            "venue_overrides": {},
            "sold_today_date": "",
            "sold_today": [],
        }

    def _get_positions(self) -> List[Dict[str, Any]]:
        """멀티슬롯 보유 리스트 조회 (레거시 active_code 단일 필드 자동 호환)"""
        raw_list = self.state.get("positions")
        valid_positions: List[Dict[str, Any]] = []
        if isinstance(raw_list, list) and len(raw_list) > 0:
            for item in raw_list:
                if isinstance(item, dict) and item.get("code"):
                    item["code"] = normalize_code(item["code"])
                    valid_positions.append(item)
            if valid_positions:
                return valid_positions

        legacy_code = normalize_code(self.state.get("active_code") or "")
        if legacy_code:
            legacy_pos = {
                "code": legacy_code,
                "name": self.state.get("active_name", legacy_code),
                "marker_qty": self.state.get("marker_qty", 1),
                "bot_qty": int(self.state.get("bot_qty", 0) or 0),
                "entry_price": float(self.state.get("entry_price", 0.0) or 0.0),
                "entry_time": self.state.get("entry_time", ""),
                "entry_venue": self.state.get("entry_venue", "KRX"),
                "was_above_60m_gijun": bool(self.state.get("was_above_60m_gijun", False)),
                "was_in_profit": bool(self.state.get("was_in_profit", False)),
                "bep_armed": bool(self.state.get("bep_armed", False)),
                "was_t5_above_t60": self.state.get("was_t5_above_t60"),
                "ref_gijun_60m": self.state.get("ref_gijun_60m"),
            }
            self.state["positions"] = [legacy_pos]
            return [legacy_pos]
        return []

    def _sync_legacy_fields_from_positions(self) -> None:
        """positions[0] 상태를 레거시 단일 슬롯 state 필드와 동기화"""
        pos_list = self.state.get("positions")
        if isinstance(pos_list, list) and len(pos_list) > 0:
            p0 = pos_list[0]
            self.state["active_code"] = p0.get("code")
            self.state["active_name"] = p0.get("name", "")
            self.state["marker_qty"] = p0.get("marker_qty", 0)
            self.state["bot_qty"] = p0.get("bot_qty", 0)
            self.state["entry_price"] = p0.get("entry_price", 0.0)
            self.state["entry_time"] = p0.get("entry_time", "")
            self.state["entry_venue"] = p0.get("entry_venue", "")
            self.state["was_above_60m_gijun"] = bool(p0.get("was_above_60m_gijun", False))
            self.state["was_in_profit"] = bool(p0.get("was_in_profit", False))
            self.state["bep_armed"] = bool(p0.get("bep_armed", False))
            self.state["was_t5_above_t60"] = p0.get("was_t5_above_t60")
            self.state["ref_gijun_60m"] = p0.get("ref_gijun_60m")
        else:
            self.state["active_code"] = None
            self.state["active_name"] = ""
            self.state["marker_qty"] = 0
            self.state["bot_qty"] = 0
            self.state["entry_price"] = 0.0
            self.state["entry_time"] = ""
            self.state["entry_venue"] = ""
            self.state["was_above_60m_gijun"] = False
            self.state["was_in_profit"] = False
            self.state["bep_armed"] = False
            self.state["was_t5_above_t60"] = None
            self.state["ref_gijun_60m"] = None

    def _upsert_position(self, pos: Dict[str, Any], save: bool = True) -> None:
        cc = normalize_code(pos.get("code", ""))
        if not cc:
            return
        pos["code"] = cc
        positions = [p for p in self._get_positions() if normalize_code(p.get("code", "")) != cc]
        positions.append(pos)
        self.state["positions"] = positions
        self._sync_legacy_fields_from_positions()
        if save:
            self._save_state()

    def _remove_position(self, code: str, save: bool = True) -> None:
        cc = normalize_code(code)
        positions = [p for p in self._get_positions() if normalize_code(p.get("code", "")) != cc]
        self.state["positions"] = positions
        self._sync_legacy_fields_from_positions()
        if save:
            self._save_state()

    def _load_state(self) -> Dict[str, Any]:
        st = self._default_state()
        if os.path.exists(STATE_PATH):
            try:
                with open(STATE_PATH, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    st.update(loaded)
            except Exception as e:
                logger.warning(f"상태 파일 로드 실패(초기 상태 사용): {e}")
        return st

    def _save_state(self) -> None:
        if self.dry_run:
            return
        try:
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"상태 파일 저장 에러: {e}")

    def _sync_sold_today(self, now_dt: Optional[datetime] = None) -> set:
        """금일 매도 종목 차단 목록의 영업일 경계를 동기화하고 정규화된 set 반환 (익일 자동 초기화)"""
        dt = now_dt or datetime.now()
        cur_date = dt.strftime("%Y%m%d")
        prev_date = str(self.state.get("sold_today_date", "") or "")
        raw_list = self.state.get("sold_today")
        if prev_date != cur_date or not isinstance(raw_list, list):
            had_stale = bool(prev_date or raw_list)
            self.state["sold_today_date"] = cur_date
            self.state["sold_today"] = []
            if had_stale:
                self._save_state()
            return set()
        normalized = []
        seen = set()
        for item in raw_list:
            cc = normalize_code(str(item))
            if cc and cc not in seen:
                seen.add(cc)
                normalized.append(cc)
        if len(normalized) != len(raw_list):
            self.state["sold_today"] = normalized
            self._save_state()
        return seen

    def _record_sold_today(self, code: str, now_dt: Optional[datetime] = None) -> None:
        """당일 1회 매도한 종목을 금일 재매수 금지 목록에 영속 기록"""
        dt = now_dt or datetime.now()
        cc = normalize_code(code)
        if not cc:
            return
        sold_set = self._sync_sold_today(dt)
        if cc not in sold_set:
            sold_list = list(self.state.get("sold_today") or [])
            sold_list.append(cc)
            self.state["sold_today"] = sold_list
            self._save_state()

    def _reset_cond_picks_if_new_day(self, now_dt: datetime) -> None:
        cur_date = now_dt.strftime("%Y%m%d")
        if cur_date != self._cond_date:
            with self._cond_lock:
                self.cond_picks.clear()
                self._cond_date = cur_date

    def _on_cond_insert(self, code: str, cond_name: str = "") -> None:
        """HTS 조건검색 편입 콜백 (WS 스레드에서 호출됨 — 비블로킹 유지, 0주 외부 종목은 감시풀 제외)"""
        cc = normalize_code(code)
        if not cc:
            return
        label = (cond_name or self.condition_name or "Swing60m").strip()
        now_ts = time.time()
        with self._cond_lock:
            prev = self.cond_picks.get(cc, {})
            self.cond_picks[cc] = {
                "code": cc,
                "cond_name": label,
                "active": True,
                "first_inserted_at": float(prev.get("first_inserted_at") or now_ts),
                "inserted_at": now_ts,
            }
        if cc in self.krx_map or cc in self.nxt_map or cc in self._held_codes:
            logger.info(f"📡 [{label}] 감시종목 조건검색 편입: {cc}")
        else:
            logger.debug(f"📡 [{label}] 미관리 0주 종목 편입 수신(감시풀 합류 차단): {cc}")

    def _on_cond_delete(self, code: str, cond_name: str = "") -> None:
        """HTS 조건검색 이탈 콜백 — 신규 진입 후보에서만 제외하며 보유 포지션 청산 추적을 끊지 않음"""
        cc = normalize_code(code)
        if not cc:
            return
        label = (cond_name or self.condition_name or "Swing60m").strip()
        with self._cond_lock:
            entry = self.cond_picks.get(cc)
            if entry is not None:
                entry["active"] = False
                entry["deleted_at"] = time.time()
            else:
                self.cond_picks[cc] = {
                    "code": cc,
                    "cond_name": label,
                    "active": False,
                    "deleted_at": time.time(),
                }
        if cc in self.krx_map or cc in self.nxt_map or cc in self._held_codes:
            logger.info(f"📡 [{label}] 감시종목 조건검색 이탈(보유 시 60m 청산감시 유지): {cc}")
        else:
            logger.debug(f"📡 [{label}] 미관리 0주 종목 이탈 수신: {cc}")

    def _is_condition_stream_ready(self) -> bool:
        """키움 WS에 목표 조건식이 등록되었거나 실시간 포착 이력이 있는지 반환"""
        if not self.condition_name:
            return False
        ws_map = getattr(self.ws_client, "target_condition_map", None) if self.ws_client else None
        if ws_map:
            return True
        with self._cond_lock:
            return bool(self.cond_picks)

    def _evaluate_condition_gate(
        self,
        code: str,
        venue: str,
        now_dt: datetime,
        d_metrics: Dict[str, Any],
        day_ret_pct: float,
    ) -> Tuple[bool, str]:
        """
        하이브리드 조건검색 게이트:
        - 정규장(09:00~15:30) + 조건검색 서버 연동 시: `Swing60m` 현재 편입(`active`) 종목만 진입 허용
        - 장전/애프터마켓(08:00~08:50, 15:40~20:00) 또는 미등록/오프라인 시:
          `Swing60m` 편입 종목은 즉시 통과, 그 외는 자체 등가 필터(일 SMA3>5 & 전일종가<현재가)로 폴백 평가
        """
        if not self.condition_name:
            return True, "조건미사용"

        cc = normalize_code(code)
        with self._cond_lock:
            entry = dict(self.cond_picks.get(cc) or {})
        is_cond_active = bool(entry.get("active", False))
        stream_ready = self._is_condition_stream_ready()
        now_t = now_dt.time()
        in_regular = dtime(9, 0, 0) <= now_t < dtime(15, 30, 0)

        if self.strict_condition or (stream_ready and in_regular):
            if is_cond_active:
                return True, f"{self.condition_name}:편입중"
            return False, f"{self.condition_name}:미편입"

        if is_cond_active:
            return True, f"{self.condition_name}:편입중"

        sma_ok = bool(d_metrics.get("sma3_gt_5", False))
        up_ok = float(day_ret_pct) > 0.0
        if sma_ok and up_ok:
            return True, f"폴백:SMA3>5+상승({venue})"
        reasons = []
        if not sma_ok:
            reasons.append("SMA3<=5")
        if not up_ok:
            reasons.append("전일종가이하")
        return False, f"폴백탈락:{'+'.join(reasons)}"

    def _start_ws_daemon(self) -> None:
        def _flow_worker():
            while True:
                kind, payload = self._tick_queue.get()
                try:
                    if kind == "OB":
                        code, ask1, bid1, ob_ts = payload
                        self.strength_engine.on_orderbook(code, ask1, bid1, now_ts=ob_ts)
                    elif kind == "TICK":
                        tick_data, tick_ts = payload
                        code = normalize_code(tick_data.get("code", ""))
                        if not code:
                            continue
                        v_ref = self._v_ref_cache.get(code, 5_000_000.0)
                        now_t = datetime.fromtimestamp(tick_ts).time()
                        ex_meta = str(tick_data.get("exchange", "") or "").upper()
                        if ex_meta in ("NXT", "KRX"):
                            is_nxt_code = (ex_meta == "NXT")
                        else:
                            is_nxt_sess = (dtime(8, 0, 0) <= now_t < dtime(8, 50, 0)) or (dtime(15, 40, 0) <= now_t < dtime(20, 0, 0))
                            is_nxt_code = self.get_venue(code) == "NXT" and is_nxt_sess
                        self.strength_engine.on_tick(
                            tick_data,
                            v_ref_1m=v_ref,
                            now_ts=tick_ts,
                            is_nxt=is_nxt_code,
                            prior_5d_1m_amt=v_ref,
                        )
                except Exception:
                    pass

        if self._flow_worker_thread is None or not self._flow_worker_thread.is_alive():
            self._flow_worker_thread = threading.Thread(target=_flow_worker, daemon=True, name="Swing60mFlowWorker")
            self._flow_worker_thread.start()

        def _on_tick(tick_data: dict):
            try:
                code = normalize_code(tick_data.get("code", ""))
                px = float(tick_data.get("price", 0) or 0)
                if not code or px <= 0:
                    return
                now_ts = time.time()
                self.live_ticks[code] = {"price": px, "ts": now_ts}
                self._tick_queue.put(("TICK", (tick_data, now_ts)))
            except Exception:
                pass

        def _on_ob(ob_data: dict):
            try:
                code = normalize_code(ob_data.get("code", ""))
                if not code:
                    return
                ask1 = float(ob_data.get("ask1", 0) or 0)
                bid1 = float(ob_data.get("bid1", 0) or 0)
                if ask1 > 0 and bid1 > 0 and ask1 < bid1:
                    return
                ob_ts = time.time()
                now_t = datetime.fromtimestamp(ob_ts).time()
                ob_ex = str(ob_data.get("exchange", "") or "").upper()
                if ob_ex != "NXT" and dtime(8, 50, 0) <= now_t < dtime(9, 0, 0):
                    return
                self.live_orderbooks[code] = {
                    "ask1": ask1,
                    "bid1": bid1,
                    "ts": ob_ts,
                }
                self._tick_queue.put(("OB", (code, ask1, bid1, ob_ts)))
            except Exception:
                pass

        self.ws_client = KiwoomWebSocketClient(
            target_condition_name=self.condition_name,
            on_insert=self._on_cond_insert,
            on_delete=self._on_cond_delete,
            on_real_tick=_on_tick,
            on_orderbook=_on_ob,
        )

        def _runner():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self.ws_client.run())
            except Exception as e:
                logger.error(f"웹소켓 스레드 예외: {e}")

        self.ws_thread = threading.Thread(target=_runner, daemon=True, name="Swing60mWS")
        self.ws_thread.start()
        if self.condition_name and getattr(self.ws_client, "init_sync_event", None) is not None:
            self.ws_client.init_sync_event.wait(timeout=2.5)

    def get_venue(self, code: str) -> str:
        """종목의 시장 구분('KRX' vs 'NXT') 판별"""
        cc = normalize_code(code)
        if cc in self.krx_map:
            return "KRX"
        if cc in self.nxt_map:
            return "NXT"
        overrides = self.state.get("venue_overrides") or {}
        if cc in overrides:
            return str(overrides[cc])

        # 미등록 계좌 보유 종목이면 1회 NXT 호가 유무 조회
        try:
            rc = getattr(self.api, "real_client", None)
            if rc and hasattr(rc, "get_nxt_hoga"):
                nxt = rc.get_nxt_hoga(cc)
                venue = "NXT" if nxt and (nxt.get("best_ask", 0) > 0 or nxt.get("best_bid", 0) > 0) else "KRX"
                overrides[cc] = venue
                self.state["venue_overrides"] = overrides
                self._save_state()
                return venue
        except Exception:
            pass
        return "KRX"

    def _get_state_marker_qty(self, code: Optional[str] = None) -> int:
        """저장된 마커 수량 안전 조회 (무마커 0주가 '0 or 1'로 1주로 왜곡되는 현상 방지)"""
        raw = None
        if code:
            cc = normalize_code(code)
            for p in self._get_positions():
                if normalize_code(p.get("code", "")) == cc:
                    raw = p.get("marker_qty")
                    break
        if raw is None:
            raw = self.state.get("marker_qty")
        if raw is None or raw == "":
            return 1
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 1

    def _refresh_watchlist_if_needed(self, now_dt: datetime) -> None:
        """tomorrow_watchlist.json 도래 또는 파일 갱신 시 감시종목 자동 핫리로드"""
        new_path = resolve_active_watchlist_path(self._explicit_watchlist_path, now_dt=now_dt)
        new_mtime = os.path.getmtime(new_path) if os.path.exists(new_path) else 0.0
        if new_path != self._active_watchlist_path or new_mtime != self._watchlist_mtime:
            self._active_watchlist_path = new_path
            self._watchlist_mtime = new_mtime
            self.krx_map, self.nxt_map = load_watchlist_config(new_path)
            logger.info(
                f"📋 [워치리스트 갱신] {os.path.basename(new_path)} 로드 완료 "
                f"(NXT {len(self.nxt_map)}종목 + KRX {len(self.krx_map)}종목)"
            )

    def _get_watched_universe(self, holdings: Dict[str, dict]) -> Dict[str, dict]:
        """감시종목 JSON(tomorrow_watchlist / swing_60m_watchlist) + 계좌 보유 마커 감시 풀 구성"""
        universe: Dict[str, dict] = {}
        for code, name in self.nxt_map.items():
            universe[code] = {"code": code, "name": name, "venue": "NXT", "held_qty": 0, "current_price": 0.0}
        for code, name in self.krx_map.items():
            universe[code] = {"code": code, "name": name, "venue": "KRX", "held_qty": 0, "current_price": 0.0}

        active_codes = {normalize_code(p.get("code", "")) for p in self._get_positions()}
        held_codes: set[str] = set()
        for raw_c, h in (holdings or {}).items():
            cc = normalize_code(raw_c)
            qty = int(h.get("qty", 0) or 0)
            if qty <= 0:
                continue
            held_codes.add(cc)
            venue = self.get_venue(cc)
            if cc in universe:
                universe[cc]["held_qty"] = qty
                universe[cc]["current_price"] = float(h.get("current_price", 0) or 0)
                if h.get("name"):
                    universe[cc]["name"] = str(h["name"])
            elif (not self.only_watchlist) or (cc in active_codes):
                universe[cc] = {
                    "code": cc,
                    "name": str(h.get("name") or cc),
                    "venue": venue,
                    "held_qty": qty,
                    "current_price": float(h.get("current_price", 0) or 0),
                }
        self._held_codes = held_codes
        return universe

    def _sync_ws_stream(self, universe: Dict[str, dict], now_dt: datetime) -> None:
        if not self.ws_client or not getattr(self.ws_client, "connected", False):
            return
        now_t = now_dt.time()
        is_ext = (dtime(8, 0, 0) <= now_t < dtime(8, 50, 0)) or (dtime(15, 40, 0) <= now_t < dtime(20, 0, 0))
        items = []
        for code, info in universe.items():
            if info["venue"] == "NXT" and is_ext:
                items.append(f"{code}_NX")
            else:
                items.append(code)
        self.ws_client.sync_custom_stream_sync(items)

    def _seed_ka10003_if_needed(self, code: str, now_dt: Optional[datetime] = None, pref_ex: str = "") -> None:
        with self._api_lock:
            if code in self._ka10003_seeded or not hasattr(self.api, "get_recent_ticks_ka10003"):
                return
            dt = now_dt or datetime.now()
            now_t = dt.time()
            # 동시호가 휴지기(08:50~09:00, 15:30~15:40) 중에는 시딩 보류
            if dtime(8, 50, 0) <= now_t < dtime(9, 0, 0) or dtime(15, 30, 0) <= now_t < dtime(15, 40, 0):
                return
            try:
                ticks = self.api.get_recent_ticks_ka10003(code, limit=120)
                v_ref = self._v_ref_cache.get(code, 5_000_000.0)
                is_ext_sess = (dtime(8, 0, 0) <= now_t < dtime(8, 50, 0)) or (dtime(15, 40, 0) <= now_t < dtime(20, 0, 0))
                is_nxt_flag = (pref_ex == "NXT") if pref_ex else (self.get_venue(code) == "NXT" and is_ext_sess)
                inserted = 0
                if ticks:
                    inserted = self.strength_engine.seed_from_ka10003(
                        code,
                        ticks,
                        v_ref_1m=v_ref,
                        now_ts=dt.timestamp(),
                        is_nxt=is_nxt_flag,
                        prior_5d_1m_amt=v_ref,
                    )
                _, sess_open_ts, _, _ = get_session_info(dt.timestamp(), is_nxt=is_nxt_flag)
                if inserted > 0 or sess_open_ts <= 0.0 or (dt.timestamp() - sess_open_ts) > 240.0:
                    self._ka10003_seeded.add(code)
            except Exception:
                pass

    def _get_daily_df(self, code: str) -> pd.DataFrame:
        with self._api_lock:
            now_ts = time.time()
            cached = self._daily_cache.get(code)
            if cached and (now_ts - cached[0]) < 120.0:
                return cached[1]
            df = None
            rc = getattr(self.api, "real_client", None)
            if rc and hasattr(rc, "get_daily_candles"):
                raw_d = rc.get_daily_candles(code, last_n_days=600)
                if raw_d:
                    df = pd.DataFrame(raw_d)
            if df is None or df.empty:
                df = self.api.get_daily_candles(code)
            if df is not None and not df.empty:
                self._daily_cache[code] = (now_ts, df)
            return df if df is not None else pd.DataFrame()

    def _get_60m_df(self, code: str) -> pd.DataFrame:
        with self._api_lock:
            now_dt = datetime.now()
            now_ts = time.time()
            cached = self._m60_cache.get(code)
            if cached and cached[1] == now_dt.hour and (now_ts - cached[0]) < 20.0:
                return cached[2]
            df = self.api.get_60m_candles(code)
            if df is not None and not df.empty:
                self._m60_cache[code] = (now_ts, now_dt.hour, df)
            return df if df is not None else pd.DataFrame()

    def _get_1m_df(self, code: str) -> pd.DataFrame:
        """Shadow AI 체결강도 CLV 워밍업용 1분봉 캐시 조회 (API 보유 시 60초 TTL)."""
        with self._api_lock:
            now_ts = time.time()
            cached = self._m1_cache.get(code)
            if cached and (now_ts - cached[0]) < 60.0:
                return cached[1]
            if not hasattr(self.api, "get_1m_candles"):
                return pd.DataFrame()
            try:
                df = self.api.get_1m_candles(code, last_n_days=2, limit=30)
            except Exception:
                df = pd.DataFrame()
            if df is not None and not df.empty:
                self._m1_cache[code] = (now_ts, df)
            return df if df is not None else pd.DataFrame()

    def _get_live_quote(self, code: str, venue: str, exchange_hint: str, fallback_price: float = 0.0) -> Tuple[float, float, float]:
        """(cur_price, best_ask, best_bid) 조회"""
        lt = self.live_ticks.get(code)
        ws_px = float(lt["price"]) if lt and (time.time() - lt["ts"]) <= 20.0 else 0.0
        ob = self.live_orderbooks.get(code)
        ws_ask = float(ob["ask1"]) if ob and (time.time() - ob["ts"]) <= 20.0 else 0.0
        ws_bid = float(ob["bid1"]) if ob and (time.time() - ob["ts"]) <= 20.0 else 0.0

        if ws_px > 0 and ws_ask > 0 and ws_bid > 0:
            return ws_px, ws_ask, ws_bid

        with self._api_lock:
            rc = getattr(self.api, "real_client", None)
            if rc:
                try:
                    from kiwoom_rest_api.koreanstock.market_condition import MarketCondition
                    mc = MarketCondition(base_url=rc.base_url, token_manager=rc.token_manager)
                    q_code = (code + "_NX") if (venue == "NXT" and exchange_hint == "NXT") else code
                    q = mc.stock_quote_request_ka10004(stock_code=q_code)
                    if (not q or not q.get("sel_fpr_bid")) and q_code != code:
                        q = mc.stock_quote_request_ka10004(stock_code=code)
                    if q and q.get("return_code", 0) == 0:
                        ask = abs(float(str(q.get("sel_fpr_bid", "0")).replace("+", "").replace("-", "").strip() or 0))
                        bid = abs(float(str(q.get("buy_fpr_bid", "0")).replace("+", "").replace("-", "").strip() or 0))
                        px = ws_px or ask or bid or fallback_price
                        return px, (ask or px), (bid or px)
                except Exception:
                    pass
        px = ws_px or fallback_price
        return px, px, px

    def _get_investor_net_buy(self, code: str, ttl_sec: Optional[float] = None) -> Dict[str, int]:
        """사이드카 큐에 편입된 후보 종목에 한해 _api_lock 보호 + TTL 캐시로 ka10059 수급을 조회합니다."""
        empty = {
            "foreign_net_buy_krw_m": 0,
            "inst_net_buy_krw_m": 0,
            "retail_net_buy_krw_m": 0,
            "program_net_buy_krw_m": 0,
        }
        cc = normalize_code(code)
        if not cc:
            return dict(empty)
        eff_ttl = float(
            ttl_sec
            if ttl_sec is not None
            else (getattr(self.shadow_sidecar, "ttl_sec", 300.0) if self.shadow_sidecar is not None else 300.0)
        )
        with self._api_lock:
            now_ts = time.time()
            cached = self._investor_flow_cache.get(cc)
            if cached and (now_ts - cached[0]) < eff_ttl:
                return dict(cached[1])
            flow: Optional[Dict[str, Any]] = None
            try:
                if hasattr(self.api, "get_investor_net_buy"):
                    flow = self.api.get_investor_net_buy(cc)
                else:
                    rc = getattr(self.api, "real_client", None)
                    if rc is not None and hasattr(rc, "get_investor_net_buy"):
                        flow = rc.get_investor_net_buy(cc)
            except Exception:
                flow = None
            parsed = (
                {k: int(flow.get(k, 0) or 0) for k in empty}
                if isinstance(flow, dict)
                else dict(empty)
            )
            self._investor_flow_cache[cc] = (now_ts, parsed)
            return dict(parsed)

    def _build_shadow_snapshot(self, code: str, candidate: Dict[str, Any]) -> Optional[Any]:
        """백그라운드 AI Shadow 스레드용 StockMarketSnapshot 빌더 (swing_60m_state.json 미변경)."""
        if build_stock_market_snapshot is None:
            return None
        now = self._shadow_now_dt or datetime.now()
        cc = normalize_code(code)
        name = str(candidate.get("name") or self.nxt_map.get(cc) or self.krx_map.get(cc) or cc).strip()

        overrides = self.state.get("venue_overrides") or {}
        if cc in self.nxt_map:
            venue = "NXT"
        elif cc in self.krx_map:
            venue = "KRX"
        else:
            venue = str(overrides.get(cc, "KRX"))
        _, _, pref_ex = get_venue_session_state(venue, now, self.allow_krx_aftermarket)

        df_daily = self._get_daily_df(cc)
        df_60m = self._get_60m_df(cc)
        fb_px = float(candidate.get("price", 0.0) or 0.0)
        cur_px, _, _ = self._get_live_quote(cc, venue, pref_ex or venue, fallback_price=fb_px)
        if cur_px <= 0 and df_60m is not None and not df_60m.empty and "close" in df_60m.columns:
            cur_px = float(df_60m["close"].iloc[-1])

        df_60m_live = inject_live_price_60m(df_60m, current_price=cur_px, now_dt=now) if (df_60m is not None and not df_60m.empty) else df_60m
        d_metrics = calculate_daily_seryek_gijun_lines(
            df_daily,
            current_price=(cur_px if cur_px > 0 else None),
            as_of_date=now.strftime("%Y%m%d"),
        )
        if d_metrics.get("prev5_tv_eok", 0.0) > 0:
            v_ref_val = (float(d_metrics["prev5_tv_eok"]) * 1e8) / 390.0
            with self._api_lock:
                self._v_ref_cache[cc] = v_ref_val
        else:
            v_ref_val = self._v_ref_cache.get(cc, 5_000_000.0)

        is_nxt_flow = (venue == "NXT" and pref_ex == "NXT")
        rvp_raw = self.strength_engine.evaluate_entry_strength(
            cc,
            df_1m=None,
            v_ref_1m=v_ref_val,
            is_nxt=is_nxt_flow,
            now_ts=now.timestamp(),
            prior_5d_1m_amt=v_ref_val,
            mutate_state=False,
        )
        if not bool(rvp_raw.get("rvp_valid", rvp_raw.get("source") == "LIVE_WS")):
            df_1m = self._get_1m_df(cc)
            if df_1m is not None and not df_1m.empty:
                rvp_raw = self.strength_engine.evaluate_entry_strength(
                    cc,
                    df_1m=df_1m,
                    v_ref_1m=v_ref_val,
                    is_nxt=is_nxt_flow,
                    now_ts=now.timestamp(),
                    prior_5d_1m_amt=v_ref_val,
                    mutate_state=False,
                )
        exec_strength = float(rvp_raw.get("rvp_60s", 100.0) or 100.0)

        headlines: List[str] = []
        if self.news_agent is not None:
            try:
                if hasattr(self.news_agent, "fetch_recent_headlines"):
                    headlines = list(self.news_agent.fetch_recent_headlines(cc, limit=5) or [])
                elif hasattr(self.news_agent, "fetch_news_score"):
                    ns = self.news_agent.fetch_news_score(cc, name) or {}
                    hl = str(ns.get("headline", "") or "").strip()
                    if hl:
                        headlines = [hl]
            except Exception:
                headlines = []

        inv_flow = self._get_investor_net_buy(cc)

        return build_stock_market_snapshot(
            code=cc,
            name=name,
            df_daily=df_daily,
            df_60m=df_60m_live,
            current_price=cur_px,
            execution_strength=exec_strength,
            recent_news=headlines,
            fallback_candidate=candidate,
            as_of_date=now.strftime("%Y%m%d"),
            sector_peers_summary=candidate.get("sector_peers_summary"),
            investor_flow=inv_flow,
        )

    def _place_buy_with_fallback(self, code: str, qty: int, price: int, preferred_ex: str) -> Tuple[Optional[str], str]:
        ord_no = self.api.place_buy_order(code, qty, price=price, order_type="00", exchange_override=preferred_ex)
        if ord_no:
            return ord_no, preferred_ex
        if preferred_ex == "NXT":
            logger.warning(f"🔄 [{code}] NXT 매수 거절 ➔ SOR 자동 폴백 재시도")
            time.sleep(0.35)
            ord_no = self.api.place_buy_order(code, qty, price=price, order_type="00", exchange_override="SOR")
            if ord_no:
                return ord_no, "SOR"
        return None, preferred_ex

    def _place_sell_with_fallback(
        self, code: str, qty: int, cur_price: float, best_bid: float, preferred_ex: str
    ) -> Tuple[Optional[str], str, float]:
        if preferred_ex == "KRX":
            ord_no = self.api.place_sell_order(code, qty, price=cur_price, order_type="03", exchange_override="KRX")
            return ord_no, "KRX", cur_price

        sell_px = get_smart_sell_price(cur_price, best_bid=best_bid)
        ord_no = self.api.place_sell_order(code, qty, price=sell_px, order_type="00", exchange_override=preferred_ex)
        if ord_no:
            return ord_no, preferred_ex, sell_px
        if preferred_ex == "NXT":
            logger.warning(f"🔄 [{code}] NXT 매도 거절 ➔ SOR 자동 폴백 재시도")
            time.sleep(0.35)
            ord_no = self.api.place_sell_order(code, qty, price=sell_px, order_type="00", exchange_override="SOR")
            if ord_no:
                return ord_no, "SOR", sell_px
        return None, preferred_ex, sell_px

    def _activate_filled_position(
        self, pb: Dict[str, Any], holdings: Dict[str, dict], filled_bot_qty: int, now_dt: datetime
    ) -> None:
        """체결 확정된 매수 포지션 상태 기록 (과거 1주 마커 매입가 혼입 방지를 위해 신규 주문단가 pb['price'] 우선)"""
        code = normalize_code(pb["code"])
        marker_qty = int(pb.get("marker_qty", 0) or 0)
        order_px = float(pb.get("price", 0.0) or 0.0)
        broker_avg_px = float(holdings.get(code, {}).get("buy_price", 0.0) or 0.0)
        entry_px = order_px if order_px > 0 else broker_avg_px

        pos_entry = {
            "code": code,
            "name": pb.get("name", code),
            "marker_qty": marker_qty,
            "bot_qty": filled_bot_qty,
            "entry_price": entry_px,
            "entry_time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "entry_venue": pb.get("venue", "NXT"),
            "was_above_60m_gijun": bool(pb.get("init_above_60m_gijun", False)),
            "was_in_profit": False,
            "bep_armed": False,
            "was_t5_above_t60": bool(pb.get("init_t5_above_t60", False)),
            "ref_gijun_60m": float(pb.get("init_gijun_60m", 0.0) or 0.0),
        }
        self._upsert_position(pos_entry, save=False)

    def _reconcile_pending_orders(self, holdings: Dict[str, dict], now_dt: datetime) -> bool:
        """미체결 매수/매도 주문 감시 (매수 20초 초과 취소, 매도 10초 초과 호가 정정). 작업 있으면 True 반환."""
        pb = self.state.get("pending_buy")
        ps = self.state.get("pending_sell")
        if not pb and not ps:
            return False

        unfilled_list = self.api.get_unexecuted_orders() if hasattr(self.api, "get_unexecuted_orders") else []
        unfilled_by_no = {str(u.get("order_no", "")): u for u in unfilled_list}
        time.sleep(0.35)

        if pb:
            code = pb["code"]
            ord_no = str(pb["order_no"])
            u = unfilled_by_no.get(ord_no)
            held_qty = int(holdings.get(code, {}).get("qty", 0) or 0)
            marker_qty = int(pb.get("marker_qty", 0) or 0)
            filled_bot_qty = max(0, held_qty - marker_qty)

            if u is None:
                # 주문 완료(전량 체결 또는 취소)
                if filled_bot_qty > 0:
                    self._activate_filled_position(pb, holdings, filled_bot_qty, now_dt)
                    matched_pos = next((p for p in self._get_positions() if normalize_code(p.get("code", "")) == normalize_code(code)), {})
                    logger.info(
                        f"✅ [풀매수 실체결 확정] [{matched_pos.get('name', code)}({code})] "
                        f"봇진입 {filled_bot_qty}주 @ {matched_pos.get('entry_price', 0.0):,.0f}원 (마커 {marker_qty}주 보존)"
                    )
                else:
                    logger.info(f"ℹ️ [매수 미체결 종료] [{pb.get('name', code)}({code})] 체결 수량 없음 ➔ 슬롯 복귀")
                self.state["pending_buy"] = None
                self._save_state()
                return True

            elapsed = time.time() - float(pb.get("timestamp", 0.0))
            if elapsed >= 20.0:
                u_qty = int(u.get("unfilled_qty", 0) or 0)
                logger.warning(f"⏰ [매수 20초 미체결 취소] [{pb.get('name', code)}({code})] 주문번호:{ord_no} 미체결:{u_qty}주")
                if not self.dry_run and u_qty > 0:
                    self.api.cancel_order(ord_no, code, u_qty, exchange_override=pb.get("exchange"))
                    time.sleep(0.6)
                    refetch_ok, refetched = self._fetch_verified_holdings()
                    if not refetch_ok:
                        logger.warning(f"⚠️ [{pb.get('name', code)}({code})] 취소 후 잔고 재조회 실패 ➔ 다음 사이클에서 체결 수량 재확인")
                        return True
                    holdings = refetched
                    held_qty = int(holdings.get(code, {}).get("qty", 0) or 0)
                    filled_bot_qty = max(0, held_qty - marker_qty)
                if filled_bot_qty > 0:
                    self._activate_filled_position(pb, holdings, filled_bot_qty, now_dt)
                    matched_pos = next((p for p in self._get_positions() if normalize_code(p.get("code", "")) == normalize_code(code)), {})
                    logger.info(
                        f"✅ [부분체결 확정] [{matched_pos.get('name', code)}({code})] "
                        f"봇진입 {filled_bot_qty}주 @ {matched_pos.get('entry_price', 0.0):,.0f}원 유지"
                    )
                self.state["pending_buy"] = None
                self._save_state()
            return True

        if ps:
            code = ps["code"]
            ord_no = str(ps["order_no"])
            u = unfilled_by_no.get(ord_no)
            held_qty = int(holdings.get(code, {}).get("qty", 0) or 0)
            marker_qty = self._get_state_marker_qty(code)
            rem_bot_qty = max(0, held_qty - marker_qty)

            if u is None and rem_bot_qty == 0:
                logger.info(f"🎉 [전량 매도 완료 · 슬롯 개방] [{ps.get('name', code)}({code})] 기본 {marker_qty}주 마커 보존 · 당일 재매수 금지 적용")
                self._record_sold_today(code, now_dt)
                self._remove_position(code, save=False)
                self.state["pending_sell"] = None
                self._save_state()
                return True

            elapsed = time.time() - float(ps.get("timestamp", 0.0))
            if u is not None and elapsed >= 10.0 and not self.dry_run:
                u_qty = int(u.get("unfilled_qty", 0) or 0)
                ex_used = ps.get("exchange", "NXT")
                logger.warning(f"🔄 [매도 10초 미체결 호가 재정정] [{ps.get('name', code)}({code})] {u_qty}주 취소 후 재전송")
                self.api.cancel_order(ord_no, code, u_qty, exchange_override=ex_used)
                time.sleep(0.6)
                venue = self.get_venue(code)
                tradable, _, pref_ex = get_venue_session_state(venue, now_dt, self.allow_krx_aftermarket)
                if tradable:
                    cur_px, _, best_bid = self._get_live_quote(code, venue, pref_ex, ps.get("price", 0.0))
                    new_no, used_ex, new_px = self._place_sell_with_fallback(code, u_qty, cur_px, best_bid, pref_ex)
                    if new_no:
                        self.state["pending_sell"] = {
                            "order_no": str(new_no),
                            "code": code,
                            "name": ps.get("name", code),
                            "qty": u_qty,
                            "price": new_px,
                            "exchange": used_ex,
                            "timestamp": time.time(),
                        }
                        self._save_state()
                else:
                    self.state["pending_sell"] = None
                    self._save_state()
            elif u is None and rem_bot_qty > 0:
                # 주문번호는 종결됐으나 봇 수량이 남아있으면 pending_sell만 해제해 다음 틱에 마저 매도
                cc_ps = normalize_code(code)
                for p in self._get_positions():
                    if normalize_code(p.get("code", "")) == cc_ps:
                        p["bot_qty"] = rem_bot_qty
                self._sync_legacy_fields_from_positions()
                self.state["pending_sell"] = None
                self._save_state()
            return True

        return False

    def _clear_active_position(self) -> None:
        self.state["positions"] = []
        self._sync_legacy_fields_from_positions()
        self.state["pending_buy"] = None
        self.state["pending_sell"] = None
        self._save_state()

    def _fetch_verified_holdings(self) -> Tuple[bool, Dict[str, dict]]:
        """계좌 잔고 조회 및 API 오류(502 등)로 인한 빈 잔고({}) 오인 방지"""
        raw = self.api.get_account_holdings()
        ok = bool(getattr(self.api, "last_holdings_fetch_ok", True)) and isinstance(raw, dict)
        if not ok:
            return False, {}
        return True, raw

    def _recover_orphaned_position(
        self, holdings: Dict[str, dict], sold_today_set: set, now_dt: datetime
    ) -> bool:
        """
        active_code가 비어 있으나 당일 봇 매수 후 미청산 상태로 계좌에 남은 고아 포지션을
        당일 체결내역(ka10076) 대조를 통해 안전 복구하여 60m 청산 감시로 즉시 편입한다.
        """
        cur_positions = self._get_positions()
        if (
            self.dry_run
            or len(cur_positions) >= self.max_slots
            or self.state.get("pending_buy")
            or self.state.get("pending_sell")
        ):
            return False

        active_codes = {normalize_code(p.get("code", "")) for p in cur_positions}
        watched_multi: Dict[str, int] = {}
        for raw_c, h in (holdings or {}).items():
            cc = normalize_code(raw_c)
            if cc in active_codes:
                continue
            qty = int(h.get("qty", 0) or 0)
            if qty >= 2 and (cc in self.krx_map or cc in self.nxt_map or cc in sold_today_set):
                watched_multi[cc] = qty
        if not watched_multi:
            return False

        buy_stats: Dict[str, Dict[str, float]] = {}
        filled_ok = False
        if hasattr(self.api, "get_today_filled_orders"):
            fills = self.api.get_today_filled_orders()
            filled_ok = bool(getattr(self.api, "last_filled_orders_fetch_ok", True)) and isinstance(fills, list)
            for o in (fills or []):
                cc = normalize_code(o.get("code", ""))
                if cc not in watched_multi:
                    continue
                side = str(o.get("side", "") or "")
                fq = int(o.get("filled_qty", 0) or 0)
                fp = float(o.get("filled_price", 0.0) or 0.0)
                if fq <= 0:
                    continue
                st = buy_stats.setdefault(cc, {"buy_qty": 0.0, "buy_amt": 0.0, "sell_qty": 0.0})
                if "매수" in side:
                    st["buy_qty"] += fq
                    if fp > 0:
                        st["buy_amt"] += fq * fp
                elif "매도" in side:
                    st["sell_qty"] += fq

        recovered = None
        for cc, held_qty in watched_multi.items():
            st = buy_stats.get(cc)
            if not st:
                continue
            net_qty = int(st["buy_qty"] - st["sell_qty"])
            if net_qty > 0:
                marker_qty = max(0, held_qty - net_qty)
                bot_qty = max(0, held_qty - marker_qty)
                if bot_qty > 0:
                    avg_buy = (st["buy_amt"] / st["buy_qty"]) if (st["buy_qty"] > 0 and st["buy_amt"] > 0) else 0.0
                    recovered = (cc, held_qty, marker_qty, bot_qty, avg_buy)
                    break

        if recovered is None:
            orphan_candidates = [
                (cc, q)
                for cc, q in watched_multi.items()
                if cc in sold_today_set and (not filled_ok or cc not in buy_stats)
            ]
            if len(orphan_candidates) == 1:
                cc, held_qty = orphan_candidates[0]
                recovered = (cc, held_qty, 1, held_qty - 1, 0.0)

        if recovered is None:
            return False

        rec_code, held_qty, marker_qty, bot_qty, fill_avg_px = recovered
        h_info = next((v for k, v in (holdings or {}).items() if normalize_code(k) == rec_code), {})
        rec_name = str(h_info.get("name") or self.nxt_map.get(rec_code) or self.krx_map.get(rec_code) or rec_code)
        rec_venue = self.get_venue(rec_code)
        broker_buy_px = float(h_info.get("buy_price", 0.0) or 0.0)
        entry_px = fill_avg_px if fill_avg_px > 0 else broker_buy_px
        cur_px = float(h_info.get("current_price", 0.0) or 0.0)

        df_60m = self._get_60m_df(rec_code)
        sig60 = evaluate_60m_signals(df_60m, current_price=cur_px, now_dt=now_dt, gate_high_band_pct=self.gate_high_band_pct)
        gijun_60m = float(sig60.get("gijun_60m", 0.0) or 0.0) if sig60.get("valid") else 0.0
        live_px = float(sig60.get("price", 0.0) or cur_px) if sig60.get("valid") else cur_px

        rec_pos = {
            "code": rec_code,
            "name": rec_name,
            "marker_qty": marker_qty,
            "bot_qty": bot_qty,
            "entry_price": round(entry_px, 2),
            "entry_time": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "entry_venue": rec_venue,
            "was_above_60m_gijun": bool(gijun_60m > 0 and live_px >= gijun_60m),
            "was_in_profit": bool(entry_px > 0 and live_px >= entry_px * (1.0 + self.min_profit_pct / 100.0)),
            "bep_armed": bool(entry_px > 0 and self.bep_trigger_pct > 0 and live_px >= entry_px * (1.0 + self.bep_trigger_pct / 100.0)),
            "was_t5_above_t60": None,
            "ref_gijun_60m": gijun_60m if gijun_60m > 0 else None,
        }
        if isinstance(self.state.get("sold_today"), list):
            self.state["sold_today"] = [c for c in self.state["sold_today"] if normalize_code(c) != rec_code]
        self._upsert_position(rec_pos, save=True)

        logger.warning(
            f"🔄 [고아 포지션 자동 복구] [{rec_name}({rec_code})] 계좌 {held_qty}주 중 "
            f"봇수량 {bot_qty}주 @ {entry_px:,.0f}원 (마커 {marker_qty}주 보존) ➔ 60m 청산감시 재개"
        )
        return True

    def run_cycle(self, now_dt: Optional[datetime] = None) -> None:
        now = now_dt or datetime.now()
        self._shadow_now_dt = now_dt
        self._reset_cond_picks_if_new_day(now)
        sold_today_set = self._sync_sold_today(now)
        sess_key, _, _, _ = get_session_info(now.timestamp(), is_nxt=False)
        if self._last_session_key and self._last_session_key != sess_key:
            self._ka10003_seeded.clear()
        self._last_session_key = sess_key
        holdings_ok, holdings = self._fetch_verified_holdings()
        if not holdings_ok:
            logger.warning("⚠️ [잔고 조회 실패] 키움 API 일시 오류(502 등) ➔ 보유 포지션·미체결 상태 유지 및 이번 사이클 건너뜀")
            return
        time.sleep(0.35)

        self._refresh_watchlist_if_needed(now)
        if self.shadow_sidecar is not None:
            self.shadow_sidecar.enqueue_from_watchlist(now_ts=now.timestamp())
        universe = self._get_watched_universe(holdings)
        self._sync_ws_stream(universe, now)

        if self._reconcile_pending_orders(holdings, now):
            return

        self._recover_orphaned_position(holdings, sold_today_set, now)

        # ── [CASE 1] 보유 슬롯 청산 감시 (최대 max_slots 종목) ──
        positions = self._get_positions()
        if positions:
            for slot_idx, pos in enumerate(list(positions), start=1):
                active_code = normalize_code(pos.get("code") or "")
                if not active_code:
                    continue
                info = universe.get(
                    active_code,
                    {
                        "code": active_code,
                        "name": pos.get("name", active_code),
                        "venue": self.get_venue(active_code),
                        "held_qty": 0,
                        "current_price": 0.0,
                    },
                )
                h_active = holdings.get(active_code) or next(
                    (v for k, v in holdings.items() if normalize_code(k) == active_code), {}
                )
                held_qty = int(h_active.get("qty", 0) or 0)
                marker_qty = self._get_state_marker_qty(active_code)
                avail_sell = max(0, held_qty - marker_qty)
                bot_qty = min(int(pos.get("bot_qty", avail_sell) or avail_sell), avail_sell)

                if bot_qty <= 0 and not self.dry_run:
                    if hasattr(self.api, "last_holdings_fetch_ok"):
                        time.sleep(0.4)
                        verify_ok, verify_holdings = self._fetch_verified_holdings()
                        if not verify_ok:
                            logger.warning(f"⚠️ [{info['name']}({active_code})] 보유 0주 재확인 중 잔고 조회 실패 ➔ 슬롯 정리 보류")
                            return
                        h_verify = verify_holdings.get(active_code) or next(
                            (v for k, v in verify_holdings.items() if normalize_code(k) == active_code), {}
                        )
                        held_qty = int(h_verify.get("qty", 0) or 0)
                        avail_sell = max(0, held_qty - marker_qty)
                        bot_qty = min(int(pos.get("bot_qty", avail_sell) or avail_sell), avail_sell)
                    if bot_qty <= 0:
                        logger.info(
                            f"ℹ️ [포지션 자동 정리] [{info['name']}({active_code})] 계좌 보유({held_qty}주) <= 마커({marker_qty}주) ➔ 슬롯 개방(당일 재매수 금지)"
                        )
                        self._record_sold_today(active_code, now)
                        self._remove_position(active_code)
                        return

                tradable, sess_label, pref_ex = get_venue_session_state(info["venue"], now, self.allow_krx_aftermarket)
                cur_px, _, best_bid = self._get_live_quote(
                    active_code, info["venue"], pref_ex or info["venue"], info.get("current_price", 0.0)
                )
                df_60m = self._get_60m_df(active_code)
                sig60 = evaluate_60m_signals(
                    df_60m,
                    current_price=cur_px,
                    now_dt=now,
                    gate_high_band_pct=self.gate_high_band_pct,
                )

                if not sig60["valid"]:
                    logger.warning(f"⚠️ [{info['name']}({active_code})] 60분봉 데이터 부족으로 청산 판단 보류")
                    continue

                entry_px = float(pos.get("entry_price", 0.0) or 0.0)
                cur_gijun_60m = float(sig60.get("gijun_60m", 0.0) or 0.0)
                if pos.get("ref_gijun_60m") is None:
                    pos["ref_gijun_60m"] = cur_gijun_60m
                    self._upsert_position(pos, save=True)
                ref_gijun = float(pos.get("ref_gijun_60m") or 0.0)

                exit_meta: Dict[str, Any] = {}
                should_sell, reason, updated_above = evaluate_60m_exit(
                    sig60,
                    live_price=sig60["price"],
                    was_above_60m_gijun=bool(pos.get("was_above_60m_gijun", False)),
                    gijun_buffer_pct=self.gijun_buffer_pct,
                    take_profit_pct=self.take_profit_pct,
                    entry_price=entry_px,
                    ref_gijun_60m=ref_gijun,
                    min_profit_pct=self.min_profit_pct,
                    was_in_profit=bool(pos.get("was_in_profit", False)),
                    was_t5_above_t60=pos.get("was_t5_above_t60"),
                    state_out=exit_meta,
                    bep_armed=bool(pos.get("bep_armed", False)),
                    bep_trigger_pct=self.bep_trigger_pct,
                    bep_floor_pct=self.bep_floor_pct,
                    hard_stop_pct=self.hard_stop_pct,
                )
                state_dirty = False
                if updated_above != bool(pos.get("was_above_60m_gijun", False)):
                    pos["was_above_60m_gijun"] = updated_above
                    state_dirty = True
                new_in_profit = bool(exit_meta.get("was_in_profit", False))
                if new_in_profit != bool(pos.get("was_in_profit", False)):
                    pos["was_in_profit"] = new_in_profit
                    state_dirty = True
                new_bep_armed = bool(exit_meta.get("bep_armed", False))
                if new_bep_armed != bool(pos.get("bep_armed", False)):
                    pos["bep_armed"] = new_bep_armed
                    state_dirty = True
                new_t5_above_t60 = exit_meta.get("was_t5_above_t60")
                if new_t5_above_t60 is not None and new_t5_above_t60 != pos.get("was_t5_above_t60"):
                    pos["was_t5_above_t60"] = new_t5_above_t60
                    state_dirty = True
                if (not should_sell) and cur_gijun_60m > 0 and (ref_gijun <= 0 or cur_gijun_60m < ref_gijun):
                    pos["ref_gijun_60m"] = cur_gijun_60m
                    ref_gijun = cur_gijun_60m
                    state_dirty = True
                if state_dirty:
                    self._upsert_position(pos, save=True)

                pnl_pct = ((sig60["price"] - entry_px) / entry_px * 100.0) if entry_px > 0 else 0.0
                stop_mode = exit_meta.get("stop_mode", "5-20DC")
                tp_tag = f"·목표+{self.take_profit_pct:.1f}%" if self.take_profit_pct > 0 else ""
                bep_tag = f"·BEP(+{self.bep_floor_pct:.1f}%)" if new_bep_armed else ""
                scan_tag = "신규스캔중단" if len(positions) >= self.max_slots else f"슬롯{slot_idx}/{self.max_slots}"
                t60_val = float(sig60.get("tema60", 0.0) or 0.0)
                g560 = float(sig60.get("gap_5_60_pct", 0.0) or 0.0)
                logger.info(
                    f"🔒 [보유 청산감시({scan_tag}·손절:{stop_mode}{bep_tag}{tp_tag})] [{info['name']}({active_code})][{info['venue']}·{sess_label}] "
                    f"봇수량:{bot_qty}주(마커:{marker_qty}주) | 현재:{sig60['price']:,.0f}({pnl_pct:+.2f}%) | "
                    f"60m T5:{sig60['tema5']:,.0f} vs T20:{sig60['tema20']:,.0f}({sig60['gap_pct']:+.2f}%) T60:{t60_val:,.0f}({g560:+.2f}%) | "
                    f"60m기준선:{cur_gijun_60m:,.0f}(기준:{ref_gijun:,.0f}·안착:{updated_above})"
                )

                if should_sell:
                    if not tradable:
                        logger.info(f"⏳ [매도 신호 대기] [{info['name']}({active_code})] {reason} ➔ 현재 {sess_label} (개시 즉시 전량 매도)")
                        continue
                    if self.dry_run:
                        logger.info(f"💻 [DRY-RUN 전량 매도] [{info['name']}({active_code})] {bot_qty}주(마커 {marker_qty}주 보존 · 당일 재매수 금지) | 사유: {reason}")
                        self._record_sold_today(active_code, now)
                        self._remove_position(active_code)
                        return

                    ord_no, used_ex, exec_px = self._place_sell_with_fallback(
                        active_code, bot_qty, sig60["price"], best_bid, pref_ex
                    )
                    if ord_no:
                        logger.warning(f"🚨 [전량 매도 발송] [{info['name']}({active_code})] {bot_qty}주 @ {exec_px:,.0f}원 ({used_ex} · 당일 재매수 금지 등록) | 사유: {reason}")
                        self._record_sold_today(active_code, now)
                        self.state["pending_sell"] = {
                            "order_no": str(ord_no),
                            "code": active_code,
                            "name": info["name"],
                            "qty": bot_qty,
                            "price": exec_px,
                            "exchange": used_ex,
                            "timestamp": time.time(),
                        }
                        self._save_state()
                    return

            positions = self._get_positions()
            if len(positions) >= self.max_slots:
                return

        # ── [CASE 2] 여유 슬롯 존재 ➔ 조건검색/감시풀 평가 후 60m 대장주 매수 ──
        active_codes = {normalize_code(p.get("code") or "") for p in positions}
        in_reg = dtime(9, 0, 0) <= now.time() < dtime(15, 30, 0)
        cond_stream_ready = self._is_condition_stream_ready()
        if not self.condition_name:
            mode_desc = "조건미사용(감시풀 전체)"
        elif self.strict_condition or (cond_stream_ready and in_reg):
            with self._cond_lock:
                n_act = sum(1 for c, v in self.cond_picks.items() if v.get("active", False) and c in universe)
            mode_desc = f"HTS 조건식 '{self.condition_name}' 실시간 교집합(감시풀 내 편입 {n_act}종목)"
        else:
            mode_desc = f"시간외/오프라인 자동 폴백(자체 일봉 SMA3>5 & 상승 + '{self.condition_name}')"

        logger.info("===============================================================================")
        logger.info(f" 🔎 [60분봉 스윙 스캔] 감시 {len(universe)}종목 ({now.strftime('%H:%M:%S')}) | {mode_desc}")
        logger.info("===============================================================================")

        gc_candidates = []
        for code, info in universe.items():
            if code in active_codes:
                continue
            name = info["name"]
            venue = info["venue"]
            is_sold_today = code in sold_today_set
            tradable, sess_label, pref_ex = get_venue_session_state(venue, now, self.allow_krx_aftermarket)

            df_daily = self._get_daily_df(code)
            df_60m = self._get_60m_df(code)

            cur_px, best_ask, _ = self._get_live_quote(code, venue, pref_ex or venue, info.get("current_price", 0.0))
            if cur_px <= 0 and not df_60m.empty:
                cur_px = float(df_60m["close"].iloc[-1])

            d_metrics = calculate_daily_seryek_gijun_lines(
                df_daily,
                current_price=cur_px,
                as_of_date=now.strftime("%Y%m%d"),
            )
            if d_metrics["prev5_tv_eok"] > 0:
                self._v_ref_cache[code] = (d_metrics["prev5_tv_eok"] * 1e8) / 390.0

            # 반드시 일봉 기반 _v_ref_cache 계산 후에 ka10003 시딩 호출! (금일 매도 금지 종목은 TR 절약)
            if not is_sold_today:
                self._seed_ka10003_if_needed(code, now_dt=now, pref_ex=pref_ex)

            sig60 = evaluate_60m_signals(
                df_60m,
                current_price=cur_px,
                now_dt=now,
                gate_high_band_pct=self.gate_high_band_pct,
            )
            if not sig60["valid"]:
                continue

            last_daily_dt = ""
            if not df_daily.empty and "date" in df_daily.columns:
                last_daily_dt = str(df_daily["date"].iloc[-1]).replace("-", "").replace("/", "").strip()[:8]
            if not df_daily.empty and "close" in df_daily.columns:
                if last_daily_dt == now.strftime("%Y%m%d") and len(df_daily) >= 2:
                    prev_close = float(df_daily["close"].iloc[-2])
                else:
                    prev_close = float(df_daily["close"].iloc[-1])
            else:
                prev_close = float(d_metrics["close"] or 0.0)
            day_ret_pct = ((sig60["price"] - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0
            cond_ok, cond_tag = self._evaluate_condition_gate(code, venue, now, d_metrics, day_ret_pct)

            v_ref_val = self._v_ref_cache.get(code, 5_000_000.0)
            rvp_ts = now.timestamp() if now_dt is not None else time.time()
            is_nxt_flow = (venue == "NXT" and pref_ex == "NXT")
            rvp_raw = self.strength_engine.evaluate_entry_strength(
                code,
                df_1m=None,
                v_ref_1m=v_ref_val,
                is_nxt=is_nxt_flow,
                now_ts=rvp_ts,
                prior_5d_1m_amt=v_ref_val,
            )
            rvp_valid = bool(rvp_raw.get("rvp_valid", rvp_raw.get("source") == "LIVE_WS"))
            rvp60 = float(rvp_raw.get("rvp_60s", 100.0) or 100.0)
            rvp180 = float(rvp_raw.get("rvp_180s", 100.0) or 100.0)
            v_3m = float(rvp_raw.get("v_3m", 0.0) or 0.0)
            net_buy_3m = float(rvp_raw.get("net_buy_3m", 0.0) or 0.0)
            activity_3m = float(rvp_raw.get("activity_3m", 0.0) or 0.0)
            live_ticks_cnt = int(rvp_raw.get("live_ticks", 0) or 0)
            live_cov_sec = float(rvp_raw.get("live_coverage_sec", 0.0) or 0.0)
            rvp_info = {
                "rvp_valid": rvp_valid,
                "rvp60": rvp60,
                "rvp180": rvp180,
                "v_3m": v_3m,
                "net_buy_3m": net_buy_3m,
                "activity_3m": activity_3m,
                "is_nxt": is_nxt_flow,
            }
            scores = score_60m_entry_candidate(day_ret_pct, d_metrics, sig60, rvp_info=rvp_info, now_dt=now)

            if self.require_seryek_breakout:
                entry_sig_ready = bool(
                    sig60["is_gc_bull"]
                    and not sig60["dc_sell_signal"]
                    and sig60["is_seryek_entry_ready"]
                )
                entry_sig_label = "60m 세력선 돌파"
                if entry_sig_ready:
                    gc_tag = (
                        f"🔥60m 세력선돌파({sig60['seryek_breakout_bars_ago']}봉·"
                        f"세력:{sig60['seryek_60m']:,.0f}/{sig60['dist_seryek_60m_pct']:+.2f}%·TEMA5>20)"
                    )
                elif not sig60["is_gc_bull"]:
                    gc_tag = f"60m DC({sig60['gap_pct']:+.2f}%)"
                elif sig60["seryek_60m"] <= 0 or sig60["gijun_60m"] <= 0 or sig60["gate_60m"] <= 0:
                    gc_tag = f"세력선미형성(TEMA5>20·{sig60['gc_bars_ago']}봉)"
                elif not sig60["is_above_gate_gijun_60m"]:
                    gc_tag = f"관문/기준미돌파(기준:{sig60['gijun_60m']:,.0f}·세력:{sig60['seryek_60m']:,.0f})"
                else:
                    gc_tag = f"세력선대기(세력:{sig60['seryek_60m']:,.0f}·{sig60['dist_seryek_60m_pct']:+.2f}%)"
            else:
                entry_sig_ready = bool(sig60["is_entry_gc_ready"])
                entry_sig_label = "60m GC"
                gc_tag = (
                    f"🔥60m GC({sig60['gc_bars_ago']}봉·+{sig60['price_vs_gc_pct']:.2f}%)"
                    if sig60["is_entry_gc_ready"]
                    else (f"GC지남({sig60['gc_bars_ago']}봉)" if sig60["is_gc_bull"] else f"60m DC({sig60['gap_pct']:+.2f}%)")
                )

            rvp_str = (
                f"RVP:{rvp60:.0f}%({live_ticks_cnt}t/{live_cov_sec:.0f}s·{activity_3m*100:.0f}%활동)"
                if rvp_valid
                else f"RVP:대기({live_ticks_cnt}/5t,{live_cov_sec:.0f}/30s)"
            )
            cond_tag_disp = f"{cond_tag}·당일매도금지" if is_sold_today else cond_tag
            logger.info(
                f"  · [{name}({code})][{venue}{'(거래가능)' if tradable else '(대기:'+sess_label+')'}][{cond_tag_disp}] "
                f"총점:{scores['total']:5.1f} [상승{scores['score_ret']:.0f}·대금{scores['score_tv']:.0f}·일봉{scores['score_daily']:.0f}·수급{scores['score_flow']:.0f}] | "
                f"현재:{sig60['price']:,.0f}({day_ret_pct:+.2f}%) | 거래비율:{scores['eff_tv_ratio_pct']:.0f}%({scores['tv_mode']}·누적{d_metrics['today_tv_eok']:.0f}억) | "
                f"기준:{d_metrics['gijun']:,.0f}({d_metrics['dist_gijun_pct']:+.1f}%) 세력:{d_metrics['seryek']:,.0f}({d_metrics['dist_seryek_pct']:+.1f}%) | "
                f"{gc_tag} | {rvp_str}"
            )

            # 매수 자격: 당일 재매수 금지 + 거래 가능 + 조건검색 + 60m 세력선 돌파(TEMA5>20) + 장초반 안정화 + RVP Hard Gate + 시간대별 RVP/순환매 허들 + 감속 차단
            if is_sold_today:
                if entry_sig_ready and cond_ok and tradable:
                    logger.info(f"    ⛔ [{name}] {entry_sig_label} 발생했으나 금일 1회 매도 이력으로 당일 재매수 금지")
                continue

            if not tradable or not cond_ok or not entry_sig_ready:
                continue

            if self.gate_high_band_pct > 0 and sig60.get("is_near_gate_high_60m"):
                logger.info(
                    f"    ⏭️ [{name}] {entry_sig_label} 발생했으나 60m 급등관문고가선"
                    f"({sig60['gate_high_60m']:,.0f}원) ±{self.gate_high_band_pct:.1f}%({sig60['dist_gate_high_60m_pct']:+.2f}%) 저항 근접 회피"
                )
                continue

            stab_blocked, stab_reason = get_open_stabilization_block(now, venue)
            if stab_blocked:
                logger.info(f"    ⏭️ [{name}] {entry_sig_label} 대기 ({stab_reason})")
                continue

            if not rvp_valid:
                logger.info(
                    f"    ⏭️ [{name}] {entry_sig_label} 발생했으나 RVP 워밍업 미충족"
                    f"({live_ticks_cnt}/5틱 · {live_cov_sec:.0f}/30s) — Hard Gate 대기"
                )
                continue

            rvp_req = get_rvp_entry_requirements(now)
            fail_msgs = []
            if rvp60 < rvp_req["rvp60_min"]:
                fail_msgs.append(f"RVP60:{rvp60:.0f}%<{rvp_req['rvp60_min']:.0f}%")
            if rvp180 < rvp_req["rvp180_min"]:
                fail_msgs.append(f"RVP180:{rvp180:.0f}%<{rvp_req['rvp180_min']:.0f}%")
            if rvp_req["activity_min"] > 0 and activity_3m < rvp_req["activity_min"]:
                fail_msgs.append(f"3m활동성:{activity_3m:.2f}x<{rvp_req['activity_min']:.2f}x")
            if rvp_req["require_net_buy_pos"] and net_buy_3m <= 0.0:
                fail_msgs.append(f"3m순매수:{net_buy_3m/1e6:+.1f}M<=0")
            if rvp60 < rvp180 * 0.90 and net_buy_3m <= 0.0:
                fail_msgs.append("수급감속투매")

            if fail_msgs:
                logger.info(
                    f"    ⏭️ [{name}] {entry_sig_label} 발생했으나 시간대 수급허들[{rvp_req['label']}] 미달"
                    f"({', '.join(fail_msgs)})로 관망"
                )
                continue

            gc_candidates.append({
                "code": code,
                "name": name,
                "venue": venue,
                "exchange": pref_ex,
                "sess_label": sess_label,
                "held_qty": int(info.get("held_qty", 0) or 0),
                "price": sig60["price"],
                "best_ask": best_ask or sig60["price"],
                "sig60": sig60,
                "scores": scores,
                "day_ret_pct": day_ret_pct,
            })

        if not gc_candidates:
            return

        gc_candidates.sort(key=lambda x: x["scores"]["total"], reverse=True)
        winner = gc_candidates[0]
        w_code = winner["code"]
        w_name = winner["name"]
        buy_price = get_smart_buy_price(winner["best_ask"] or winner["price"])
        if buy_price <= 0:
            return

        cash_100 = self.api.get_orderable_cash_100pct() if hasattr(self.api, "get_orderable_cash_100pct") else 0.0
        if cash_100 <= 0 and hasattr(self.api, "get_cash_balance"):
            # Fallback 시 계좌 보유 평가금액 제외 안전 예산 추정
            est_tot = float(self.api.get_cash_balance() or 0.0)
            held_val = sum(float(v.get("qty", 0)) * float(v.get("current_price", 0)) for v in (holdings or {}).values())
            cash_100 = max(0.0, est_tot - held_val)

        held_bot_val = sum(
            max(0, int(p.get("bot_qty", 0) or 0))
            * float((holdings.get(p.get("code", "")) or {}).get("current_price") or p.get("entry_price") or 0.0)
            for p in positions
        )
        total_bot_eq = cash_100 + held_bot_val
        if self.max_slots <= 1:
            order_budget = cash_100 * (self.max_budget_pct / 100.0)
        else:
            order_budget = min(cash_100 * 0.992, total_bot_eq * (self.max_budget_pct / 100.0))
        buy_qty = int(order_budget // buy_price)
        if buy_qty <= 0:
            logger.warning(f"⚠️ [{w_name}({w_code})] 1등 선정되었으나 현금 100% 주문가능액({cash_100:,.0f}원) < 매수가({buy_price:,}원)")
            return

        marker_qty = int(winner["held_qty"])
        gijun_60m = float(winner["sig60"].get("gijun_60m", 0.0) or 0.0)
        init_above_gijun = bool(gijun_60m > 0 and buy_price >= gijun_60m)
        init_t5_above_t60 = bool(winner["sig60"].get("is_5_60_bull", False))

        logger.info(
            f"👑 [1등 풀매수 선정] [{w_name}({w_code})] 총점:{winner['scores']['total']:.1f}점 | "
            f"{winner['sess_label']} ({winner['exchange']}) | 수량:{buy_qty}주 @ {buy_price:,}원 (예산:{order_budget:,.0f}원, 기존마커:{marker_qty}주)"
        )

        if self.dry_run:
            logger.info(f"💻 [DRY-RUN 풀매수 가상체결] [{w_name}({w_code})] {buy_qty}주 @ {buy_price:,}원")
            return

        ord_no, used_ex = self._place_buy_with_fallback(w_code, buy_qty, buy_price, winner["exchange"])
        if not ord_no:
            logger.error(f"❌ [풀매수 주문 실패] [{w_name}({w_code})]")
            return

        self.state["pending_buy"] = {
            "order_no": str(ord_no),
            "code": w_code,
            "name": w_name,
            "venue": winner["venue"],
            "exchange": used_ex,
            "qty": buy_qty,
            "marker_qty": marker_qty,
            "price": buy_price,
            "init_above_60m_gijun": init_above_gijun,
            "init_gijun_60m": gijun_60m,
            "init_t5_above_t60": init_t5_above_t60,
            "timestamp": time.time(),
        }
        self._save_state()

    def start_loop(self, interval_sec: int = 10) -> None:
        cond_disp = f"조건검색:{self.condition_name}" if self.condition_name else "조건검색:미사용"
        if self.strict_condition and self.condition_name:
            cond_disp += "(엄격)"
        wl_name = os.path.basename(self._active_watchlist_path)
        wl_mode = "·전용" if self.only_watchlist else ""
        entry_mode = "방식A:60m세력선돌파(TEMA5>20)" if self.require_seryek_breakout else "TEMA 5-20 GC"
        logger.info(
            f"🚀 [60분봉 스윙 봇 가동 ({entry_mode})] 주기: {interval_sec}초 | 감시:{wl_name}{wl_mode} | {cond_disp} | "
            f"NXT(08:00~20:00) / KRX(09:00~15:19:30 + 15:40~20:00 애프터 SOR) | "
            f"{self.max_slots}슬롯 × {self.max_budget_pct:.1f}% | 래치+{self.min_profit_pct:.1f}%·BEP+{self.bep_trigger_pct:.1f}→+{self.bep_floor_pct:.1f}%·캡-{self.hard_stop_pct:.1f}%·고가대역±{self.gate_high_band_pct:.1f}%"
        )
        try:
            while True:
                t0 = time.time()
                try:
                    self.run_cycle()
                except Exception as e:
                    logger.error(f"감시 루프 예외: {e}", exc_info=True)
                sleep_sec = max(2.0, float(interval_sec) - (time.time() - t0))
                time.sleep(sleep_sec)
        except KeyboardInterrupt:
            logger.info("🛑 사용자 요청으로 60분봉 스윙 봇을 종료합니다.")
        finally:
            if self.shadow_sidecar is not None:
                self.shadow_sidecar.stop()


if __name__ == "__main__":
    import argparse

    configure_swing_logger()
    parser = argparse.ArgumentParser(description="마커/tomorrow_watchlist 기반 60분봉 TEMA 5-20 멀티슬롯 스윙 봇")
    parser.add_argument("--once", action="store_true", help="1회 스캔/평가 후 종료")
    parser.add_argument("--dry-run", action="store_true", help="모의 검증 모드(주문 미전송)")
    parser.add_argument("--interval", type=int, default=10, help="감시 주기(초, 기본 10초)")
    parser.add_argument("--max-budget-pct", type=float, default=49.0, help="총자산 대비 슬롯당 투자 비중(%%, 기본 49.0)")
    parser.add_argument("--max-slots", type=int, default=2, help="최대 동시 보유 슬롯 수(기본 2)")
    parser.add_argument("--min-profit-pct", type=float, default=1.5, help="수익 발생 래치(%%, 기본 1.5)")
    parser.add_argument("--bep-trigger-pct", type=float, default=1.2, help="본전 보호선 활성화 수익률(%%, 기본 1.2)")
    parser.add_argument("--bep-floor-pct", type=float, default=0.4, help="본전 보호선 청산 하한(%%, 기본 0.4)")
    parser.add_argument("--hard-stop-pct", type=float, default=4.0, help="수익 발생 전 비상 하드 손절 캡(%%, 기본 4.0)")
    parser.add_argument("--gate-high-band-pct", type=float, default=1.5, help="60m 급등관문고가선 ±%% 저항 근접 진입 회피(기본 1.5, 0이면 해제)")
    parser.add_argument("--no-ws", action="store_true", help="실시간 웹소켓 비활성화")
    parser.add_argument("--no-aftermarket-krx", action="store_true", help="15:40~20:00 KRX 종목 SOR 매매 비활성화")
    parser.add_argument("--take-profit-pct", type=float, default=0.0, help="목표 수익 실현 %% (기본 0=비활성화·60m 데드크로스/기준선 추세추종)")
    parser.add_argument("--condition", type=str, default="Swing60m", help="연동할 HTS 조건검색식명 (기본 Swing60m, 빈문자열이면 비활성화)")
    parser.add_argument("--strict-condition", action="store_true", help="프리/애프터 포함 전 시간 HTS 조건식 편입 종목만 진입 허용")
    parser.add_argument("--watchlist", type=str, default=None, help="감시종목 JSON 경로 (미지정 시 tomorrow_watchlist.json 활성 시 자동 우선 사용)")
    parser.add_argument("--only-watchlist", action="store_true", help="계좌 내 기존 1주 마커 종목은 감시에서 제외하고 워치리스트 파일 종목만 매매")
    parser.add_argument("--no-seryek-breakout", action="store_true", help="방식 A(60m 급등관문·기준선 위 세력선 돌파 필수) 해제하고 기존 TEMA 5-20 GC 단독 모드 사용")
    parser.add_argument("--no-shadow-ai", action="store_true", help="멀티 에이전트 Shadow AI 백그라운드 사이드카 비활성화")
    parser.add_argument("--shadow-live", action="store_true", help="Shadow AI를 .env GEMINI_API_KEY 실전 Gemini LLM 모드로 실행(오류 시 로컬 규칙 자동 폴백)")
    parser.add_argument("--shadow-mock", action="store_true", help="Shadow AI를 토큰 없는 로컬 규칙 모드로 강제 실행(기본값)")
    parser.add_argument("--shadow-ttl", type=float, default=300.0, help="Shadow AI TTL 캐시 유지 시간(초, 기본 300초)")
    args = parser.parse_args()

    _lock_fp = None
    if not args.once:
        try:
            lock_path = os.path.join(LOG_DIR, "swing_60m_bot.lock")
            _lock_fp = open(lock_path, "a+", encoding="utf-8")
            if sys.platform.startswith("win"):
                import msvcrt
                _lock_fp.seek(0)
                msvcrt.locking(_lock_fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(_lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            _lock_fp.seek(0)
            _lock_fp.truncate()
            _lock_fp.write(f"pid={os.getpid()} started={datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            _lock_fp.flush()
        except Exception as lock_err:
            logger.error(f"⛔ 이미 다른 swing_60m_bot 인스턴스가 실행 중입니다: {lock_err}")
            sys.exit(1)

    bot = Swing60mBot(
        dry_run=args.dry_run,
        enable_ws=(not args.no_ws),
        max_budget_pct=args.max_budget_pct,
        max_slots=args.max_slots,
        allow_krx_aftermarket=(not args.no_aftermarket_krx),
        take_profit_pct=args.take_profit_pct,
        min_profit_pct=args.min_profit_pct,
        bep_trigger_pct=args.bep_trigger_pct,
        bep_floor_pct=args.bep_floor_pct,
        hard_stop_pct=args.hard_stop_pct,
        gate_high_band_pct=args.gate_high_band_pct,
        condition_name=args.condition,
        strict_condition=args.strict_condition,
        watchlist_path=args.watchlist,
        only_watchlist=args.only_watchlist,
        require_seryek_breakout=(not args.no_seryek_breakout),
        enable_shadow_ai=(not args.no_shadow_ai),
        shadow_ttl_sec=args.shadow_ttl,
        shadow_live=bool(args.shadow_live and not args.shadow_mock),
    )
    if args.once:
        try:
            bot.run_cycle()
            if bot.shadow_sidecar is not None:
                bot.shadow_sidecar.flush(timeout=25.0)
        finally:
            if bot.shadow_sidecar is not None:
                bot.shadow_sidecar.stop()
    else:
        bot.start_loop(interval_sec=args.interval)
