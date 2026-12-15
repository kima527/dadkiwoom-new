"""
scalp_120t_bot.py - 일봉 5대선 봇(daily_5lines_bot.py)과 충돌 없이 병행 운용하는 120틱 단타 봇

[핵심 아키텍처 & 격리 원칙]
1. 종목 선정 (실시간 조건검색식 CNSR 기반 + 일봉 봇 격리):
   - KiwoomWebSocketClient는 scalp_120t_bot.py가 단독 점유하고, logs/scalp_120t.lock 파일 락으로 중복 실행을 차단합니다.
   - --condition-name 조건검색식에서 실시간 편입(on_condition_insert)된 종목만 후보 풀에 등록하고 0B/0D를 구독합니다.
   - 편입되더라도 execution/daily_5lines_state.json(보유) & execution/daily_5lines_plan.json(매수 예정) 종목은 무조건 배제합니다.
   - 1호가 단위 > 0.20% 또는 주가 1,000원 미만(및 ETF/ETN/스팩/우선주/관리종목)은 제외합니다.
2. 자금·수량 격리 & REST 충돌 회피:
   - 예산 상한: min(--budget-cap, 가용현금 * 20%) 한도 내 1슬롯 단타 진입.
   - 매도 수량: execution/scalp_120t_state.json 자체 추적 체결 수량 한도 내에서만 매도.
   - REST 휴지기(09:00:00~09:02:00, 15:30:00~15:45:00)에는 대량 REST 조회를 회피하고 09:03:00부터 진입 스캔을 가동합니다.
3. 120틱 진입·청산·리스크 규칙:
   - 진입(골든타임 기본 09:03~10:30, CLI 조정 가능):
     1) 2분봉/일봉 급등관문선 상단 위치
     2) 120틱 단순 10-60 골든크로스(SMA10 > SMA60) 신규 돌파 충족
     3) order_flow ExecutionStrengthEngine rvp_60s >= 120% AND tick_acceleration_agent 3초 체결 가속도 충족
   - 청산:
     1) 매수 체결 시점 손절라인 고정: entry_stop_price = max(테마급등관문선, entry_price * 0.98) (-2.0% 상한)
     2) 최우선 칼손절: 현재가 < entry_stop_price 이탈 시 즉시 전량 시장가 손절
     3) 수익(+0.5%) 도달 전에는 관문선(손절라인) 위에서 매도 금지 (휩쏘 방어)
     4) 수익(+0.5%) 확보 이후에는 120틱 단순 10-60 데드크로스(SMA10 < SMA60) 시 추세 전량 익절
     5) 오버나잇 금지: 15:15:00 미청산 전량 시장가 강제 청산
4. 내장 틱 레코더 & 안전 기본값:
   - WS 0B/0D 원시 틱 및 120틱 완성봉 -> .tmp/tick_cache/YYYYMMDD/{code}_120t.jsonl 기록.
   - 기본값 --dry-run (모의 체결·손익만 logs/scalp_120t_YYYYMMDD.jsonl 기록), --live 명시 시에만 실주문 발송.
"""

import argparse
import asyncio
import importlib.util
import json
import logging
import math
import os
import sys
import threading
import time
from collections import deque
from datetime import datetime, time as dtime
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")
MOVING_AVERAGE_TRAID = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")

for _p in (PROJECT_ROOT, CURRENT_DIR, MOVING_AVERAGE_TRAID, REAL_TRADING_PATH):
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

_real_cfg_path = os.path.join(REAL_TRADING_PATH, "config.py")
if os.path.exists(_real_cfg_path) and "config" not in sys.modules:
    _real_spec = importlib.util.spec_from_file_location("config", _real_cfg_path)
    _real_cfg_mod = importlib.util.module_from_spec(_real_spec)
    sys.modules["config"] = _real_cfg_mod
    _real_spec.loader.exec_module(_real_cfg_mod)

from execution.indicators import (  # noqa: E402
    calculate_theme_gate_high,
    calculate_theme_gate_line,
    calculate_theme_gijun_line,
    calculate_theme_seryek_line,
    evaluate_daily_5lines_priority,
)
from execution.order_flow import (  # noqa: E402
    ExecutionStrengthEngine,
    compute_5m_box_metrics,
    compute_v_ref_1m,
    get_session_info,
)
from execution.refresh_daily_universe import is_excluded_instrument, normalize_code  # noqa: E402
from MovingAveragelineTraid.execution.strategy_120t_wma60 import (  # noqa: E402
    calculate_tema as calc_tema,
    calculate_wma,
)
from data_manager import RealtimeDataManager  # noqa: E402
from tick_acceleration_agent import (  # noqa: E402
    MIN_TICK_COUNT_3S,
    WINDOW_SECONDS as ACCEL_WINDOW_SECONDS,
    TickAccelerationEngine,
)

try:
    from real_api_adapter import RealAPIAdapter  # noqa: E402

    HAS_REAL_API = True
    _API_ERR = None
except Exception as _api_err:
    RealAPIAdapter = None
    HAS_REAL_API = False
    _API_ERR = _api_err

try:
    from websocket_client import KiwoomWebSocketClient  # noqa: E402

    HAS_WS = True
except Exception as _ws_err:
    KiwoomWebSocketClient = None
    HAS_WS = False
    _WS_ERR = _ws_err

DEFAULT_STATE_PATH = os.path.join(CURRENT_DIR, "scalp_120t_state.json")
DEFAULT_DAILY5_STATE_PATH = os.path.join(CURRENT_DIR, "daily_5lines_state.json")
DEFAULT_DAILY5_PLAN_PATH = os.path.join(CURRENT_DIR, "daily_5lines_plan.json")
DEFAULT_UNIVERSE_PATH = os.path.join(CURRENT_DIR, "daily_5lines_universe.json")
DEFAULT_TICK_CACHE_DIR = os.path.join(PROJECT_ROOT, ".tmp", "tick_cache")
DEFAULT_LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
DEFAULT_CONDITION_NAME = "Traiding,traiding,Traiding1,traiding1"

MARKET_INDEX_PROXIES: Dict[str, str] = {
    "KOSPI": "122630",   # KODEX 레버리지 (코스피 200 2x 실시간 0B 프록시)
    "KOSDAQ": "233740",  # KODEX 코스닥150레버리지 (코스닥 실시간 0B 프록시)
}
MARKET_INDEX_PROXY_CODES: Tuple[str, str] = ("122630", "233740")
MARKET_INDEX_PROXY_SET: Set[str] = set(MARKET_INDEX_PROXY_CODES)

DEFAULT_ENTRY_START = dtime(9, 2, 0)
DEFAULT_ENTRY_END = dtime(20, 0, 0)
DEFAULT_EVICTION_START = dtime(10, 0, 0)
DEFAULT_BREAKING_ENTRY_END = dtime(20, 0, 0)
DEFAULT_OPENING_RANGE_END = dtime(9, 2, 0)
DEFAULT_OPENING_RANGE_GUARD_END = dtime(9, 30, 0)
DEFAULT_FORCE_EXIT_TIME = dtime(19, 59, 0)
FORCE_EXIT_TIME = DEFAULT_FORCE_EXIT_TIME
DEFAULT_LOOP_END = dtime(20, 5, 0)

REST_QUIET_MORNING = (dtime(9, 0, 0), dtime(9, 2, 0))
REST_QUIET_AFTER = (dtime(15, 30, 0), dtime(15, 45, 0))

logger = logging.getLogger("Scalp120tBot")
decision_logger = logging.getLogger("decision")
decision_logger.setLevel(logging.INFO)
decision_logger.propagate = False


def configure_scalp_logger(log_dir: str = DEFAULT_LOG_DIR) -> None:
    """120틱 단타 봇 로거 및 매매/필터 판정 전용 파일 핸들러 설정."""
    os.makedirs(log_dir, exist_ok=True)
    today_str = datetime.now().strftime("%Y%m%d")

    # 1. httpx/requests의 반복적인 HTTP Request 로그 숨기기
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    log_path = os.path.join(log_dir, f"scalp_120t_{today_str}.log")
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

    # 2. 매매 및 필터 판정 전용 파일 핸들러 분리
    decision_log_path = os.path.join(log_dir, f"decision_120t_{today_str}.log")
    if not any(
        isinstance(h, logging.FileHandler)
        and os.path.abspath(getattr(h, "baseFilename", "")) == os.path.abspath(decision_log_path)
        for h in decision_logger.handlers
    ):
        decision_handler = logging.FileHandler(decision_log_path, encoding="utf-8")
        decision_handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s"))
        decision_logger.addHandler(decision_handler)
    decision_logger.setLevel(logging.INFO)
    decision_logger.propagate = False


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    abs_path = os.path.abspath(path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, abs_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def parse_hhmm_time(raw_val: Any, fallback: dtime) -> dtime:
    """'HH:MM' 또는 'HH:MM:SS' 문자열을 datetime.time 으로 파싱."""
    if isinstance(raw_val, dtime):
        return raw_val
    s = str(raw_val or "").strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            continue
    return fallback


def to_hhmmss(t_series: pd.Series) -> pd.Series:
    """다양한 시각 표현(datetime64/정수/숫자문자열/HH:MM:SS)을 HHMMSS Int64 시리즈로 변환합니다."""
    if pd.api.types.is_datetime64_any_dtype(t_series):
        return (
            t_series.dt.hour * 10000
            + t_series.dt.minute * 100
            + t_series.dt.second
        ).astype("Int64")

    if pd.api.types.is_numeric_dtype(t_series):
        nums = pd.to_numeric(t_series, errors="coerce").astype("Int64")
        # 20261211093000 -> 93000, 90500 -> 90500
        return nums % 1_000_000

    s = t_series.astype("string").str.strip()

    # 순수 숫자 문자열('090500', '20261211093000')은 to_datetime 전에 먼저 처리
    pure_digits = s.str.fullmatch(r"\d+").fillna(False)
    out = pd.Series(pd.NA, index=t_series.index, dtype="Int64")

    if pure_digits.any():
        d = s[pure_digits]
        # 4자리 HHMM('0905')이면 초('00') 보정
        d = d.where(d.str.len() != 4, d + "00")
        out.loc[pure_digits] = pd.to_numeric(d.str.slice(-6), errors="coerce").astype("Int64")

    rest = ~pure_digits & s.notna()
    if rest.any():
        try:
            parsed = pd.to_datetime(s[rest], errors="coerce", format="mixed")
        except TypeError:
            parsed = pd.to_datetime(s[rest], errors="coerce")
        ok = parsed.notna()
        if ok.any():
            idx_ok = parsed.index[ok]
            out.loc[idx_ok] = (
                parsed.loc[idx_ok].dt.hour * 10000
                + parsed.loc[idx_ok].dt.minute * 100
                + parsed.loc[idx_ok].dt.second
            ).astype("Int64")

        bad = parsed.index[~ok]
        if len(bad) > 0:
            digits = s.loc[bad].str.replace(r"\D", "", regex=True)
            digits = digits.where(digits.str.len() != 4, digits + "00")
            out.loc[bad] = pd.to_numeric(
                digits.str.slice(-6), errors="coerce"
            ).astype("Int64")

    return out


def get_krx_tick_size(price: float) -> int:
    """KRX 주식 호가 단위 반환."""
    px = float(price or 0.0)
    if px <= 0:
        return 1
    if px < 2000:
        return 1
    if px < 5000:
        return 5
    if px < 20000:
        return 10
    if px < 50000:
        return 50
    if px < 200000:
        return 100
    if px < 500000:
        return 500
    return 1000


def calc_tick_pct(price: float) -> float:
    """현재가 대비 1호가 비율(%) 계산."""
    px = float(price or 0.0)
    if px <= 0:
        return 999.0
    return (get_krx_tick_size(px) / px) * 100.0


def snap_price_to_krx_tick(price: float) -> float:
    """가격을 유효한 KRX 호가 단위로 내림 정렬합니다."""
    px = float(price or 0.0)
    if not np.isfinite(px) or px <= 0:
        return 0.0
    tick = get_krx_tick_size(px)
    return float(max(tick, int(px // tick) * tick))


def _abs_float(val: Any) -> float:
    if val is None:
        return 0.0
    s = str(val).replace(",", "").strip()
    if not s:
        return 0.0
    try:
        return abs(float(s))
    except (TypeError, ValueError):
        return 0.0


def is_rest_quiet_window(now_dt: Optional[datetime] = None) -> bool:
    """일봉 봇과 REST 충돌을 피해야 하는 휴지기(09:00~09:02, 15:30~15:45) 판별."""
    t = (now_dt or datetime.now()).time()
    return (REST_QUIET_MORNING[0] <= t < REST_QUIET_MORNING[1]) or (
        REST_QUIET_AFTER[0] <= t < REST_QUIET_AFTER[1]
    )


def _normalize_candle_df(df: Optional[pd.DataFrame]) -> pd.DataFrame:
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return pd.DataFrame()
    out = df.copy()
    out.columns = [str(c).lower() for c in out.columns]
    for col in ("open", "high", "low", "close", "volume"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")
    if "close" in out.columns:
        out = out.dropna(subset=["close"])
    if not isinstance(out.index, pd.DatetimeIndex):
        out = out.reset_index(drop=True)
    return out


def _normalize_market_name(raw_market: Any) -> str:
    """시장 구분 문자열을 'KOSPI' / 'KOSDAQ' 또는 ''로 정규화합니다."""
    u = str(raw_market or "").strip().upper()
    if not u:
        return ""
    if u in ("KOSPI", "코스피", "거래소", "KP", "0", "001") or "KOSPI" in u or "코스피" in u:
        return "KOSPI"
    if u in ("KOSDAQ", "코스닥", "KQ", "10", "101") or "KOSDAQ" in u or "코스닥" in u:
        return "KOSDAQ"
    return ""


def is_overheated_entry(
    current_price: float,
    vwap: float,
    ma60_120t: float,
    recent_5m_low: float,
    max_vwap_disp_pct: float = 8.0,   # VWAP 대비 최대 허용 이격 (+8.0%, <=0 비활성)
    max_ma60_disp_pct: float = 3.0,   # 120틱 60이평(WMA60) 대비 최대 허용 이격 (<=0 비활성)
    max_5m_surge_pct: float = 5.0,    # 최근 5분 저점 대비 최대 급등폭 (<=0 비활성)
) -> Tuple[bool, str]:
    """1파 수직 급등 꼭지(과열) 진입 여부 판별 (임계값 <= 0인 항목은 비활성)."""
    if current_price <= 0:
        return False, "정상 구간"

    if max_vwap_disp_pct > 0 and vwap > 0:
        vwap_disp = (current_price - vwap) / vwap * 100.0
        if vwap_disp > max_vwap_disp_pct:
            return True, f"VWAP 과열 이격(+{vwap_disp:.2f}% > +{max_vwap_disp_pct}%)"

    if max_ma60_disp_pct > 0 and ma60_120t > 0:
        ma60_disp = (current_price - ma60_120t) / ma60_120t * 100.0
        if ma60_disp > max_ma60_disp_pct:
            return True, f"120틱 60이평 과열 이격(+{ma60_disp:.2f}% > +{max_ma60_disp_pct}%)"

    if max_5m_surge_pct > 0 and recent_5m_low > 0:
        surge_5m = (current_price - recent_5m_low) / recent_5m_low * 100.0
        if surge_5m > max_5m_surge_pct:
            return True, f"단기 5분 수직급등 피로(+{surge_5m:.2f}% > +{max_5m_surge_pct}%)"

    return False, "정상 구간"


def check_120t_entry_filter(
    df_120t: Optional[pd.DataFrame],
    max_sma60_disp: float = 3.0,       # 단순60(주황선) 대비 최대 이격 (+3.0%)
    max_tema_spread: float = 1.5,      # TEMA60(빨강) vs TEMA120(파랑) 최대 이격 (+1.5%)
    require_tema60_rising: bool = False, # TEMA60 우상향 유지 필수 여부(기본 완화)
    min_tema_spread: float = -0.5,     # TEMA60 상승 전환 중 허용할 역배열 하한 이격 (-0.5%)
    current_price: Optional[float] = None,
    min_bars: int = 75,                # SMA60 검증 최소 120틱 봉 수 (65~80봉 수준)
    require_tema_align: bool = False,  # TEMA60 > TEMA120 정배열 필수 여부(기본 False: SMA10-60 GC 초입 허용)
) -> Tuple[bool, str]:
    """
    120틱 진입 필터:
      - True: 진입 허용
      - False: 진입 차단 (사유 반환)
    """
    req_bars = max(62, int(min_bars))
    df_c = _normalize_candle_df(df_120t)
    if df_c.empty or "close" not in df_c.columns or len(df_c) < req_bars:
        n_bars = 0 if df_120t is None else len(df_c) if not df_c.empty else len(df_120t)
        return False, f"120틱 봉 수 부족({n_bars} < {req_bars})"

    close = pd.to_numeric(df_c["close"], errors="coerce").dropna().astype(float)
    if len(close) < req_bars:
        return False, f"120틱 봉 수 부족({len(close)} < {req_bars})"

    cur = float(current_price) if (current_price is not None and float(current_price) > 0) else float(close.iloc[-1])
    if cur <= 0:
        return False, "단순60 계산 불가"

    # 1) 메인 차트: 단순60(주황선) 과열 이격 차단
    sma60 = float(close.rolling(60).mean().iloc[-1])
    if not np.isfinite(sma60) or sma60 <= 0:
        return False, "단순60 계산 불가"
    disp_sma60 = (cur - sma60) / sma60 * 100.0
    if disp_sma60 > max_sma60_disp:
        return False, f"단순60 과열(+{disp_sma60:.2f}% > +{max_sma60_disp}%)"

    # SMA10-60 GC 메인 트리거 모드(require_tema_align=False)에서는 75~119봉 구간 TEMA 검사 생략
    if len(close) < 120:
        if require_tema_align:
            return False, f"120틱 봉 수 부족({len(close)} < 120)"
        return True, f"통과(SMA60이격:{disp_sma60:+.2f}%, TEMA생략:{len(close)}봉)"

    # 2) 하단 지표: TEMA60(빨강) vs TEMA120(파랑) 이격 및 선택적 정배열 검사
    tema60 = calc_tema(close, 60)
    tema120 = calc_tema(close, 120)
    t60_cur, t60_prev = float(tema60.iloc[-1]), float(tema60.iloc[-2])
    t120_cur = float(tema120.iloc[-1])

    if not (np.isfinite(t60_cur) and np.isfinite(t60_prev) and np.isfinite(t120_cur)) or t120_cur <= 0:
        if not require_tema_align and not require_tema60_rising:
            return True, f"통과(SMA60이격:{disp_sma60:+.2f}%, TEMA생략)"
        return False, "TEMA 계산 불가"

    tema_spread = (t60_cur - t120_cur) / t120_cur * 100.0
    is_t60_rising = t60_cur > t60_prev
    min_spread_lim = min(0.0, float(min_tema_spread))
    if require_tema_align and t60_cur <= t120_cur:
        # 정배열 엄격 모드에서도 상승 전환 중이며 역배열 이격이 작으면(-0.5% 이내) 초기 진입 허용
        can_early_enter = (
            (min_spread_lim < 0.0)
            and (disp_sma60 >= 0.0)
            and is_t60_rising
            and (tema_spread >= min_spread_lim)
        )
        if not can_early_enter:
            if not is_t60_rising:
                detail = "T60미상승"
            elif disp_sma60 < 0.0:
                detail = f"SMA60하회({disp_sma60:+.2f}%)"
            else:
                detail = f"{tema_spread:+.2f}%<{min_spread_lim:+.2f}%"
            return False, f"TEMA 역배열(T60:{t60_cur:,.1f} <= T120:{t120_cur:,.1f}, {detail})"

    if require_tema60_rising and not is_t60_rising:
        return False, f"TEMA60 꺾임({t60_prev:,.1f} -> {t60_cur:,.1f})"

    if tema_spread > max_tema_spread:
        return False, f"TEMA60-120 과열(+{tema_spread:.2f}% > +{max_tema_spread}%)"

    if t60_cur <= t120_cur:
        early_tag = "[초기상승]" if require_tema_align else "[TEMA완화]"
    else:
        early_tag = ""
    return True, f"통과(SMA60이격:{disp_sma60:+.2f}%, TEMA이격:{tema_spread:+.2f}%{early_tag})"


def compute_entry_stop_price(
    entry_price: float,
    gate_line_at_entry: float = 0.0,
    gate_buffer_pct: float = 0.002,
    hard_sl_pct: float = 2.5,
    use_gate_stop: bool = False,
) -> float:
    """매수 체결 시점 손절라인 산출 (기본: 매수가 대비 -2.5% 고정, use_gate_stop=True 시 관문선 -0.2% 버퍼 병용)."""
    ep = float(entry_price or 0.0)
    if not np.isfinite(ep) or ep <= 0:
        return 0.0
    sl_ratio = 1.0 - (abs(float(hard_sl_pct or 2.5)) / 100.0)
    fixed_stop = ep * sl_ratio
    if not use_gate_stop:
        return round(fixed_stop, 2)
    gl = float(gate_line_at_entry or 0.0)
    buffered_gl = gl * (1.0 - max(0.0, float(gate_buffer_pct))) if (np.isfinite(gl) and gl > 0) else 0.0
    if buffered_gl >= ep:
        buffered_gl = 0.0
    return round(max(buffered_gl, fixed_stop), 2)


def check_exit_signal(
    cur_price: float,
    entry_price: float,
    entry_stop_price: float,
    max_profit_pct: float,
    is_sma_dc: bool = False,
    base_line: float = 0.0,
    whale_line: float = 0.0,
    half_sold: bool = False,
    small_trail_trigger_pct: float = 0.5,
    small_trail_floor_pct: float = 0.15,
    **kwargs: Any,
) -> Tuple[bool, str]:
    """
    보유 포지션 청산 신호 판별:
      1) 하단 손절: 1차 익절(half_sold) 전엔 관문선 -0.2% 버퍼(entry_stop_price), 후엔 본전(+0.1%) 보호
      2) 상단 1차 익절: 기준선(base_line) 도달 시 50% 분할 매도
      3) 상단 2차 익절: 세력선(whale_line) 도달 시 잔여 전량 매도
      4) 소익 트레일링: 1차 분할익절 전 +0.5% 터치 후 +0.15% 이하 반락 시 전량 소익 청산
      5) 기준선/세력선 모두 미형성 포지션에 한해 max_profit_pct >= 0.5 & 단순10-60 DC 추세 익절 fallback
    """
    profit_pct = ((cur_price - entry_price) / entry_price * 100.0) if entry_price > 0 else 0.0
    dc_active = bool(kwargs["is_tema_dc"]) if "is_tema_dc" in kwargs else bool(is_sma_dc)
    stop_line = (entry_price * 1.001) if (half_sold and entry_price > 0) else float(entry_stop_price or 0.0)

    # 1) 최우선 하단 손절/본전보호
    if stop_line > 0 and cur_price < stop_line:
        if half_sold:
            return True, f"본전보호 청산({cur_price:,.0f} < {stop_line:,.0f}, {profit_pct:+.2f}%)"
        return True, f"관문선 이탈 손절({cur_price:,.0f} < {stop_line:,.0f}, {profit_pct:+.2f}%)"

    # 2) 상단 1차 익절: 기준선 도달 시 50% 분할 매도
    if (not half_sold) and base_line > 0 and cur_price >= base_line:
        return True, f"기준선 1차 익절({base_line:,.0f}, {profit_pct:+.2f}%)"

    # 3) 상단 2차 익절: 세력선 도달 시 잔여 물량 전량 매도
    if whale_line > 0 and cur_price >= whale_line:
        return True, f"세력선 전량 익절({whale_line:,.0f}, {profit_pct:+.2f}%)"

    # 4) 소익 트레일링: +0.5% 터치 후 +0.15% 반락 시 소익 청산 (1차 분할익절 전)
    if (
        (not half_sold)
        and small_trail_trigger_pct > 0
        and max_profit_pct >= (float(small_trail_trigger_pct) - 1e-9)
        and profit_pct <= (float(small_trail_floor_pct) + 1e-9)
    ):
        return True, (
            f"소익 트레일링 익절(최고+{max_profit_pct:.2f}%→{profit_pct:+.2f}% <= +{float(small_trail_floor_pct):.2f}%)"
        )

    # 5) 목표선(기준선/세력선) 미형성 시 기존 추세 이탈 fallback
    if base_line <= 0 and whale_line <= 0 and not half_sold:
        if max_profit_pct < 0.5:
            return False, "관문선 지지 중(매도 금지)"
        if dc_active:
            return True, f"수익 구간 단순10-60 DC 익절({profit_pct:+.2f}%)"

    return False, "목표선·손절선 대기 보유" if (base_line > 0 or whale_line > 0 or half_sold) else "수익 구간 보유 유지"


class MarketIndexFilter:
    """
    별도 선물 API 없이 기존 주식 0B 웹소켓(KODEX 레버리지 122630 / KODEX 코스닥150레버리지 233740)만으로
    실시간 시장 지수 추세(VWAP, 3분 변동률, 완성 1분봉 3연속 음봉)를 감시하는 진입 차단 필터.
    """

    def __init__(
        self,
        min_warmup_ticks: int = 5,
        drop_3m_threshold_pct: float = -0.9,
        consec_bear_bars: int = 3,
        vwap_buffer_pct: float = -0.0012,
        hold_sec: float = 30.0,
        enable_vwap_rebound_override: bool = True,
        rebound_from_low_pct: float = 0.8,
        rebound_3m_pct: float = 0.20,
        enable_vwap_block: bool = False,
    ) -> None:
        self.min_warmup_ticks = max(1, int(min_warmup_ticks))
        self.drop_3m_threshold_pct = -abs(float(drop_3m_threshold_pct))
        self.consec_bear_bars = max(1, int(consec_bear_bars))
        self.vwap_buffer_pct = max(-0.02, min(0.02, float(vwap_buffer_pct)))
        self.hold_sec = max(0.0, float(hold_sec))
        self.enable_vwap_rebound_override = bool(enable_vwap_rebound_override)
        self.rebound_from_low_pct = max(0.0, float(rebound_from_low_pct))
        self.rebound_3m_pct = float(rebound_3m_pct)
        self.enable_vwap_block = bool(enable_vwap_block)
        self._lock = threading.RLock()
        self._states: Dict[str, Dict[str, Any]] = {}
        self._above_since: Dict[str, Optional[float]] = {}

    @staticmethod
    def get_proxy_code(market: Optional[str] = None) -> Tuple[str, str]:
        """코스피 -> (122630, KOSPI), 코스닥/미확인 -> (233740, KOSDAQ) 반환."""
        mkt = _normalize_market_name(market)
        if mkt == "KOSPI":
            return MARKET_INDEX_PROXIES["KOSPI"], "KOSPI"
        return MARKET_INDEX_PROXIES["KOSDAQ"], "KOSDAQ"

    def _ensure_proxy_day(self, code: str, date_str: str) -> Dict[str, Any]:
        st = self._states.get(code)
        if st is None or st.get("date") != date_str:
            st = {
                "date": date_str,
                "tick_count": 0,
                "cum_pv": 0.0,
                "cum_vol": 0.0,
                "day_low": 0.0,
                "last_price": 0.0,
                "last_ts": 0.0,
                "ticks": deque(),
                "completed_1m": deque(maxlen=30),
                "current_1m": None,
            }
            self._states[code] = st
            self._above_since[code] = None
        return st

    def is_vwap_confirmed(
        self,
        proxy_code: str,
        price: float,
        vwap: float,
        now: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """지수 프록시가 VWAP + 여유폭 상단에 hold_sec 이상 연속 안착했는지 확인."""
        cur_ts = float(time.monotonic() if now is None else now)
        if vwap <= 0 or price <= 0:
            return False, "VWAP 데이터 미준비"

        threshold = vwap * (1.0 + self.vwap_buffer_pct)
        with self._lock:
            if price >= threshold:
                since = self._above_since.get(proxy_code)
                if since is None:
                    self._above_since[proxy_code] = cur_ts
                    since = cur_ts
                elapsed = max(0.0, cur_ts - since)
                if elapsed >= self.hold_sec:
                    return True, f"VWAP 안착 완료({elapsed:.0f}s)"
                return False, f"VWAP 안착 대기중({elapsed:.0f}/{self.hold_sec:.0f}s)"
            self._above_since[proxy_code] = None
            return False, f"VWAP 하단(현재:{price:,.0f}, 기준:{threshold:,.1f})"

    def on_tick(
        self,
        code: str,
        price: float,
        volume: float,
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
        time_hhmmss: Optional[str] = None,
    ) -> None:
        cc = normalize_code(code)
        if cc not in MARKET_INDEX_PROXY_SET:
            return
        px = abs(float(price or 0.0))
        vol = abs(float(volume or 0.0))
        if px <= 0:
            return

        dt = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else dt.timestamp())
        date_str = dt.strftime("%Y%m%d")
        t_clean = str(time_hhmmss or "").replace(":", "").strip()
        minute_hhmm = t_clean[:4] if (len(t_clean) >= 4 and t_clean[:4].isdigit()) else dt.strftime("%H%M")
        minute_key = f"{date_str}_{minute_hhmm}"

        with self._lock:
            st = self._ensure_proxy_day(cc, date_str)
            st["tick_count"] += 1
            if vol > 0:
                st["cum_pv"] += px * vol
                st["cum_vol"] += vol
            if st.get("day_low", 0.0) <= 0 or px < float(st["day_low"]):
                st["day_low"] = px
            st["last_price"] = px
            st["last_ts"] = ts
            st["ticks"].append((ts, px))
            if st["cum_vol"] > 0:
                self.is_vwap_confirmed(cc, px, st["cum_pv"] / st["cum_vol"], now=ts)

            keep_cutoff = ts - 1800.0
            while len(st["ticks"]) >= 2 and st["ticks"][1][0] <= keep_cutoff:
                st["ticks"].popleft()

            cur_bar = st["current_1m"]
            if cur_bar is None:
                st["current_1m"] = {
                    "minute_key": minute_key,
                    "open": px,
                    "high": px,
                    "low": px,
                    "close": px,
                    "volume": vol,
                }
            elif minute_key == cur_bar["minute_key"]:
                cur_bar["high"] = max(cur_bar["high"], px)
                cur_bar["low"] = min(cur_bar["low"], px)
                cur_bar["close"] = px
                cur_bar["volume"] += vol
            elif minute_key > cur_bar["minute_key"]:
                st["completed_1m"].append(dict(cur_bar))
                st["current_1m"] = {
                    "minute_key": minute_key,
                    "open": px,
                    "high": px,
                    "low": px,
                    "close": px,
                    "volume": vol,
                }

    def evaluate(
        self,
        market: Optional[str] = None,
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        proxy_code, mkt_label = self.get_proxy_code(market)
        with self._lock:
            st = self._states.get(proxy_code)
            if st is None or (now_dt is not None and st.get("date") != now_dt.strftime("%Y%m%d")):
                return {
                    "allowed": True,
                    "blocked": False,
                    "warming_up": True,
                    "proxy_code": proxy_code,
                    "market": mkt_label,
                    "tick_count": 0,
                    "last_price": 0.0,
                    "vwap": 0.0,
                    "change_3m_pct": 0.0,
                    "three_consec_bear_1m": False,
                    "reasons": [],
                    "reason": "",
                }

            tick_count = int(st.get("tick_count", 0) or 0)
            if tick_count < self.min_warmup_ticks:
                return {
                    "allowed": True,
                    "blocked": False,
                    "warming_up": True,
                    "proxy_code": proxy_code,
                    "market": mkt_label,
                    "tick_count": tick_count,
                    "last_price": float(st.get("last_price", 0.0) or 0.0),
                    "vwap": 0.0,
                    "change_3m_pct": 0.0,
                    "three_consec_bear_1m": False,
                    "reasons": [],
                    "reason": "",
                }

            last_price = float(st["last_price"])
            vwap = (st["cum_pv"] / st["cum_vol"]) if st["cum_vol"] > 0 else last_price

            ref_ts = float(now_ts if now_ts is not None else (now_dt.timestamp() if now_dt is not None else st["last_ts"]))
            cutoff_ts = ref_ts - 180.0
            ticks = st["ticks"]
            ref_px_3m = ticks[0][1] if ticks else last_price
            for t_i, p_i in ticks:
                if t_i <= cutoff_ts:
                    ref_px_3m = p_i
                else:
                    break
            change_3m_pct = ((last_price - ref_px_3m) / ref_px_3m * 100.0) if ref_px_3m > 0 else 0.0

            completed = list(st["completed_1m"])
            recent_bars = completed[-self.consec_bear_bars :]
            three_consec_bear = (
                len(recent_bars) == self.consec_bear_bars
                and all(float(b["close"]) < float(b["open"]) for b in recent_bars)
            )
            vwap_ok, vwap_msg = self.is_vwap_confirmed(proxy_code, last_price, vwap, now=ref_ts)
            day_low = float(st.get("day_low", 0.0) or 0.0)
            rebound_from_low_pct = ((last_price - day_low) / day_low * 100.0) if day_low > 0 else 0.0
            last_1m_bull = bool(completed and float(completed[-1]["close"]) > float(completed[-1]["open"]))
            v_rebound_ok = bool(
                self.enable_vwap_rebound_override
                and day_low > 0
                and rebound_from_low_pct >= self.rebound_from_low_pct
                and change_3m_pct >= self.rebound_3m_pct
                and last_1m_bull
            )

        reasons: List[str] = []
        if self.enable_vwap_block and (not vwap_ok) and (not v_rebound_ok):
            reasons.append(vwap_msg)
        if change_3m_pct <= self.drop_3m_threshold_pct:
            reasons.append(f"3분 {self.drop_3m_threshold_pct:+.1f}% 급락({change_3m_pct:+.2f}%)")
        if three_consec_bear:
            reasons.append("1분봉 3연속 음봉")

        if not self.enable_vwap_block:
            eff_vwap_status = f"{vwap_msg} [VWAP차단해제]"
        elif (not vwap_ok) and v_rebound_ok:
            eff_vwap_status = f"{vwap_msg} [V반등 예외: 저점+{rebound_from_low_pct:.2f}%, 3분{change_3m_pct:+.2f}%]"
        else:
            eff_vwap_status = vwap_msg
        blocked = len(reasons) > 0
        reason_str = f"MARKET_INDEX_BLOCK: {' / '.join(reasons)}" if blocked else ""
        return {
            "allowed": not blocked,
            "blocked": blocked,
            "warming_up": False,
            "proxy_code": proxy_code,
            "market": mkt_label,
            "tick_count": tick_count,
            "last_price": round(last_price, 2),
            "day_low": round(day_low, 2),
            "rebound_from_low_pct": round(rebound_from_low_pct, 3),
            "vwap": round(vwap, 2),
            "vwap_threshold": round(vwap * (1.0 + self.vwap_buffer_pct), 2),
            "vwap_confirmed": vwap_ok,
            "vwap_rebound_override": v_rebound_ok,
            "vwap_status": eff_vwap_status,
            "change_3m_pct": round(change_3m_pct, 3),
            "three_consec_bear_1m": three_consec_bear,
            "reasons": reasons,
            "reason": reason_str,
        }


class Scalp120tBot:
    """
    일봉 5대선 봇과 웹소켓·계좌 충돌 없이 병행 운용하는 조건검색 기반 120틱 단타 봇.
    """

    def __init__(
        self,
        dry_run: bool = True,
        budget_cap: float = 0.0,
        buy1_deposit_pct: float = 0.20,
        buy2_deposit_pct: float = 0.80,
        max_tick_pct: float = 0.0,
        min_price: float = 0.0,
        min_rvp_60s: float = 115.0,
        min_accel_3s: int = 12,
        tp1_pct: float = 1.5,
        bep_floor_pct: float = 0.3,
        hard_sl_pct: float = 2.5,
        time_cut_sec: float = 240.0,
        time_cut_min_pct: float = 0.5,
        pending_sell_timeout_sec: float = 5.0,
        entry_start_time: Any = DEFAULT_ENTRY_START,
        entry_end_time: Any = DEFAULT_ENTRY_END,
        breaking_entry_end_time: Any = DEFAULT_BREAKING_ENTRY_END,
        force_exit_time: Any = DEFAULT_FORCE_EXIT_TIME,
        loop_end_time: Any = DEFAULT_LOOP_END,
        allow_live_breaking: bool = False,
        enable_discovery_worker: bool = False,
        eviction_start_time: Any = DEFAULT_EVICTION_START,
        t120_rest_ttl_sec: float = 15.0,
        enable_eviction: bool = False,
        condition_name: str = DEFAULT_CONDITION_NAME,
        api: Optional[Any] = None,
        enable_ws: bool = True,
        enable_market_filter: bool = False,
        enable_market_vwap_block: bool = False,
        max_vwap_disp_pct: float = 0.0,
        f2_signal_vwap_bonus_pct: float = 0.0,
        max_gate_chase_pct: float = 0.0,
        max_f2_sma120_disp_pct: float = 5.0,
        max_ma60_disp_pct: float = 0.0,
        max_5m_surge_pct: float = 0.0,
        tp_exit_cooldown_sec: float = 0.0,
        sl_exit_cooldown_sec: float = 0.0,
        small_trail_trigger_pct: float = 0.0,
        small_trail_floor_pct: float = 0.0,
        enable_flow_filter: bool = False,
        enable_late_power_filter: bool = False,
        enable_rr_filter: bool = False,
        enable_gijun_ladder_exit: bool = False,
        require_profit_for_sma_dc: bool = False,
        use_gate_stop: bool = False,
        enable_gate_stop_eod_lock: bool = False,
        enable_emergency_block: bool = False,
        vi_cooldown_sec: float = 0.0,
        max_sma60_disp: float = 3.0,
        max_tema_spread: float = 1.5,
        min_tema_spread: float = -0.5,
        require_tema60_rising: bool = False,
        min_120t_bars: int = 75,
        require_tema_align: bool = False,
        state_path: str = DEFAULT_STATE_PATH,
        daily5_state_path: str = DEFAULT_DAILY5_STATE_PATH,
        daily5_plan_path: str = DEFAULT_DAILY5_PLAN_PATH,
        universe_path: str = DEFAULT_UNIVERSE_PATH,
        tick_cache_dir: str = DEFAULT_TICK_CACHE_DIR,
        log_dir: str = DEFAULT_LOG_DIR,
        wma_params: Optional[Any] = None,
        enable_strength_worker: bool = True,
        strength_worker_interval_sec: float = 1.0,
        top5_limit: int = 5,
        late_session_start_time: Any = dtime(14, 0, 0),
        late_min_rvp_60s: float = 135.0,
        late_min_activity_3m: float = 1.15,
        late_min_net_buy_3m_won: float = 15_000_000.0,
        late_min_close_pos_5m: float = 0.55,
        late_min_quality_score: float = 35.0,
        late_require_high_breakout: bool = False,
        opening_range_end_time: Any = DEFAULT_OPENING_RANGE_END,
        opening_range_guard_end_time: Any = DEFAULT_OPENING_RANGE_GUARD_END,
        opening_range_max_pos: float = 0.0,
        min_v_3m_anti_spoof_won: float = 5_000_000.0,
        block_buy_min_net_won: float = 20_000_000.0,
        decision_log_throttle_sec: float = 10.0,
        top1_leader_only: bool = True,
        strict_first_buy: bool = True,
        leader_switch_margin: float = 1.25,
        first_buy_min_day_ret_pct: float = 2.0,
        first_buy_min_rvp_60s: float = 115.0,
        first_buy_min_vol_ratio_1m: float = 1.15,
        first_buy_min_close_pos_5m: float = 0.40,
        block_reverse_alignment: bool = True,
        require_flow_all_trades: bool = True,
        flow_min_rvp_60s: float = 100.0,
        chart_timeframe: str = "5m",
        entry_formula: str = "h60_vwap_m5_tema_gc",
        exit_mode: str = "auto",
        gate_tema_p1: int = 5,
        gate_tema_p2: int = 20,
        tema_turn_period: int = 90,
        max_gijun_gate_disp_pct: float = 2.0,
        m5_rest_ttl_sec: float = 30.0,
        m60_rest_ttl_sec: float = 120.0,
        h60_gc_lookback_bars: int = 5,
        m5_gc_lookback_bars: int = 1,
        enable_macro_gate_filter: Optional[bool] = None,
        blue_arrow_lookback_bars: int = 5,
        entry_signal_cutoff_time: Any = dtime(14, 30, 0),
    ) -> None:
        if (not HAS_REAL_API or RealAPIAdapter is None) and api is None:
            raise RuntimeError(f"RealAPIAdapter 로드 실패: {_API_ERR}")

        self.dry_run = bool(dry_run)
        self.budget_cap = float(budget_cap or 0.0)
        self.buy1_deposit_pct = max(0.01, min(1.0, float(buy1_deposit_pct)))
        self.buy2_deposit_pct = max(0.0, min(1.0 - self.buy1_deposit_pct, float(buy2_deposit_pct)))
        self.max_tick_pct = float(max_tick_pct)
        self.min_price = float(min_price)
        self.min_rvp_60s = float(min_rvp_60s)
        self.min_accel_3s = max(1, int(min_accel_3s))
        self.tp1_pct = float(tp1_pct)
        self.bep_floor_pct = float(bep_floor_pct)
        self.hard_sl_pct = abs(float(hard_sl_pct))
        self.time_cut_sec = float(time_cut_sec)
        self.time_cut_min_pct = float(time_cut_min_pct)
        self.pending_sell_timeout_sec = max(0.5, float(pending_sell_timeout_sec))

        self.entry_start_time = parse_hhmm_time(entry_start_time, DEFAULT_ENTRY_START)
        self.entry_end_time = parse_hhmm_time(entry_end_time, DEFAULT_ENTRY_END)
        self.breaking_entry_end_time = parse_hhmm_time(breaking_entry_end_time, DEFAULT_BREAKING_ENTRY_END)
        self.force_exit_time = parse_hhmm_time(force_exit_time, DEFAULT_FORCE_EXIT_TIME)
        self.loop_end_time = parse_hhmm_time(loop_end_time, DEFAULT_LOOP_END)
        self.allow_live_breaking = bool(allow_live_breaking)
        self.enable_discovery_worker = bool(enable_discovery_worker)
        self.eviction_start_time = parse_hhmm_time(eviction_start_time, DEFAULT_EVICTION_START)
        self.t120_rest_ttl_sec = max(1.0, float(t120_rest_ttl_sec))
        self.enable_eviction = bool(enable_eviction)
        self.condition_name = str(condition_name or "").strip()

        self.api = api if api is not None else RealAPIAdapter()
        self.enable_ws = bool(enable_ws)
        self.enable_market_filter = bool(enable_market_filter)
        self.enable_market_vwap_block = bool(enable_market_vwap_block)
        self.max_vwap_disp_pct = float(max_vwap_disp_pct)
        self.f2_signal_vwap_bonus_pct = max(0.0, float(f2_signal_vwap_bonus_pct))
        self.max_gate_chase_pct = float(max_gate_chase_pct)
        self.max_f2_sma120_disp_pct = float(max_f2_sma120_disp_pct)
        self.max_ma60_disp_pct = float(max_ma60_disp_pct)
        self.max_5m_surge_pct = float(max_5m_surge_pct)
        self.tp_exit_cooldown_sec = max(0.0, float(tp_exit_cooldown_sec))
        self.sl_exit_cooldown_sec = max(0.0, float(sl_exit_cooldown_sec))
        self.small_trail_trigger_pct = max(0.0, float(small_trail_trigger_pct))
        self.small_trail_floor_pct = float(small_trail_floor_pct)
        self.enable_flow_filter = bool(enable_flow_filter)
        self.enable_late_power_filter = bool(enable_late_power_filter)
        self.enable_rr_filter = bool(enable_rr_filter)
        self.enable_gijun_ladder_exit = bool(enable_gijun_ladder_exit)
        self.require_profit_for_sma_dc = bool(require_profit_for_sma_dc)
        self.use_gate_stop = bool(use_gate_stop)
        self.enable_gate_stop_eod_lock = bool(enable_gate_stop_eod_lock)
        self.enable_emergency_block = bool(enable_emergency_block)
        self.vi_cooldown_sec = max(0.0, float(vi_cooldown_sec))
        self.max_sma60_disp = float(max_sma60_disp)
        self.max_tema_spread = float(max_tema_spread)
        self.min_tema_spread = min(0.0, float(min_tema_spread))
        self.require_tema60_rising = bool(require_tema60_rising)
        self.min_120t_bars = max(62, int(min_120t_bars))
        self.require_tema_align = bool(require_tema_align)
        self.state_path = state_path
        self.daily5_state_path = daily5_state_path
        self.daily5_plan_path = daily5_plan_path
        self.universe_path = universe_path
        self.tick_cache_dir = tick_cache_dir
        self.log_dir = log_dir
        self.wma_params = wma_params
        self.late_session_start_time = parse_hhmm_time(late_session_start_time, dtime(14, 0, 0))
        self.late_min_rvp_60s = float(late_min_rvp_60s)
        self.late_min_activity_3m = float(late_min_activity_3m)
        self.late_min_net_buy_3m_won = float(late_min_net_buy_3m_won)
        self.late_min_close_pos_5m = float(late_min_close_pos_5m)
        self.late_min_quality_score = float(late_min_quality_score)
        self.late_require_high_breakout = bool(late_require_high_breakout)
        self.opening_range_end_time = parse_hhmm_time(opening_range_end_time, DEFAULT_OPENING_RANGE_END)
        self.opening_range_guard_end_time = parse_hhmm_time(opening_range_guard_end_time, DEFAULT_OPENING_RANGE_GUARD_END)
        self.opening_range_max_pos = float(opening_range_max_pos)
        self.min_v_3m_anti_spoof_won = max(0.0, float(min_v_3m_anti_spoof_won))
        self.block_buy_min_net_won = max(0.0, float(block_buy_min_net_won))
        self.block_reverse_alignment = bool(block_reverse_alignment)
        self.require_flow_all_trades = bool(require_flow_all_trades)
        self.flow_min_rvp_60s = float(flow_min_rvp_60s)
        tf_norm = str(chart_timeframe or "5m").strip().lower()
        self.chart_timeframe = "5m" if tf_norm in ("5m", "5min", "5분봉") else "120t"
        default_formula = "h60_vwap_m5_tema_gc" if self.chart_timeframe == "5m" else "tema_blue"
        self.entry_formula = str(entry_formula or default_formula).strip().lower()
        em_norm = str(exit_mode or "auto").strip().lower()
        if em_norm in ("", "auto"):
            if self.chart_timeframe == "5m" and self.entry_formula in ("h60_vwap_m5_tema_gc", "5m_3pct_high_break"):
                self.exit_mode_config = "5m_tema10_60_dc"
            elif self.chart_timeframe == "5m" and self.entry_formula == "5m_gijun_tema":
                self.exit_mode_config = "5m_gijun_cross"
            elif self.chart_timeframe == "5m":
                self.exit_mode_config = "5m_tema10_60_dc"
            else:
                self.exit_mode_config = "120t_sma10_60_dc"
        else:
            self.exit_mode_config = em_norm
        self.gate_tema_p1 = max(2, int(gate_tema_p1))
        self.gate_tema_p2 = max(2, int(gate_tema_p2))
        self.tema_turn_period = max(2, int(tema_turn_period))
        self.max_gijun_gate_disp_pct = max(0.0, float(max_gijun_gate_disp_pct))
        self.m5_rest_ttl_sec = max(5.0, float(m5_rest_ttl_sec))
        self.m60_rest_ttl_sec = max(15.0, float(m60_rest_ttl_sec))
        self.h60_gc_lookback_bars = max(0, int(h60_gc_lookback_bars))
        self.m5_gc_lookback_bars = max(0, int(m5_gc_lookback_bars))
        if enable_macro_gate_filter is None:
            self.enable_macro_gate_filter = bool(self.entry_formula != "h60_vwap_m5_tema_gc")
        else:
            self.enable_macro_gate_filter = bool(enable_macro_gate_filter)
        self.blue_arrow_lookback_bars = max(0, int(blue_arrow_lookback_bars))
        self.entry_signal_cutoff_time = parse_hhmm_time(entry_signal_cutoff_time, dtime(14, 30, 0))

        self._api_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._cond_lock = threading.RLock()
        self._rec_lock = threading.Lock()
        self._data_lock = threading.RLock()

        # 수급/가속도/틱캔들 엔진 + 실시간 지수 프록시 필터 결합
        self.stock_cache: Dict[str, Dict[str, Any]] = {}
        self.strength_engine = ExecutionStrengthEngine()
        self.accel_engine = TickAccelerationEngine(getattr(self.api, "real_client", None), self.stock_cache)
        self.data_managers: Dict[str, RealtimeDataManager] = {}
        self.market_index_filter = MarketIndexFilter(enable_vwap_block=self.enable_market_vwap_block)

        # 실시간 조건검색 / 외부 Tier-1 주입 후보 풀 ({code: {...}})
        self.condition_picks: Dict[str, Dict[str, Any]] = {}
        self.priority_picks: Dict[str, Dict[str, Any]] = {}
        self._name_cache: Dict[str, str] = {}
        self._market_cache: Dict[str, str] = self._load_universe_market_map()
        self._ka10099_master_loaded: bool = False
        self._daily_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._daily_5line_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._m60_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._m30_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._m5_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._m2_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._m1_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._t120_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._live_prices: Dict[str, float] = {}
        self._raw_ticks_recent: Dict[str, List[Dict[str, Any]]] = {}
        self._bar_120t_ts: Dict[str, deque] = {}
        self._last_ws_tick_ts: Dict[str, float] = {}
        self._ws_bar_count: Dict[str, int] = {}
        self._rest_120t_seeded: Set[str] = set()
        self._rest_5m_seeded: Set[str] = set()
        self._evicted_cooldowns: Dict[str, float] = {}
        self._synthetic_accum_vol: Dict[str, int] = {}
        self._last_tick_dedup: Dict[str, Tuple[str, int, str]] = {}
        self._stock_vwap_state: Dict[str, Dict[str, Any]] = {}
        self._opening_ranges: Dict[str, Dict[str, Any]] = {}
        self._opening_ranges_date: str = ""
        self._ka10003_seeded: Set[str] = set()
        self._v_ref_cache: Dict[str, float] = {}
        self._last_block_log_ts: Dict[str, float] = {}
        self._last_overheat_log_ts: Dict[str, float] = {}
        self._last_120t_filter_log: Dict[str, Tuple[float, str]] = {}
        self._block_log_throttle_sec: float = 15.0
        self._last_filter_reject_log: Dict[Tuple[str, str], float] = {}
        self._filter_reject_log_throttle_sec: float = 60.0
        self.decision_log_throttle_sec: float = max(0.0, float(decision_log_throttle_sec))
        self._last_decision_log: Dict[str, Tuple[float, Tuple[Any, ...]]] = {}
        self.top1_leader_only: bool = bool(top1_leader_only)
        self.strict_first_buy: bool = bool(strict_first_buy)
        self.leader_switch_margin: float = max(1.0, float(leader_switch_margin or 1.25))
        self.first_buy_min_day_ret_pct: float = float(first_buy_min_day_ret_pct)
        self.first_buy_min_rvp_60s: float = float(first_buy_min_rvp_60s)
        self.first_buy_min_vol_ratio_1m: float = float(first_buy_min_vol_ratio_1m)
        self.first_buy_min_close_pos_5m: float = float(first_buy_min_close_pos_5m)
        self._last_leader_log_key: str = ""
        self._last_leader_log_ts: float = 0.0

        # 실시간 Top 5 체결강도 상시 워커 상태 (grp_no='5' 감시 풀 전용)
        self.enable_strength_worker: bool = bool(enable_strength_worker)
        self.strength_worker_interval_sec: float = max(0.3, float(strength_worker_interval_sec))
        self.top5_limit: int = max(1, int(top5_limit))
        self._strength_lock = threading.RLock()
        self._accel_lock = threading.RLock()
        self.top5_strength_picks: List[Dict[str, Any]] = []
        self._top5_codes: List[str] = []
        self._live_strength_snapshots: Dict[str, Dict[str, Any]] = {}
        self._last_strength_refresh_ts: float = 0.0
        self._last_top5_log_sig: Tuple[str, ...] = ()
        self._last_top5_log_ts: float = 0.0
        self.strength_thread: Optional[threading.Thread] = None
        self._strength_stop_event = threading.Event()

        # 웹소켓 단일 소유 관련 핸들
        self.ws_client: Optional[Any] = None
        self.ws_thread: Optional[threading.Thread] = None
        self.discovery_worker: Optional[Any] = None
        self.should_stop: bool = False

        self._persisted_state_date: str = ""
        self.state = self._load_state()

    # -----------------------------------------------------------------------
    # 상태 파일 영속화 & 일일 초기화
    # -----------------------------------------------------------------------

    @staticmethod
    def _default_state(today_str: str) -> Dict[str, Any]:
        return {
            "date": today_str,
            "position": None,
            "daily_realized_pnl_pct": 0.0,
            "daily_realized_pnl_won": 0.0,
            "consecutive_losses": 0,
            "trade_count": 0,
            "win_count": 0,
            "loss_count": 0,
            "last_entry_gc_key": "",
            "last_entry_gc_code": "",
            "active_leader_code": "",
            "active_leader_name": "",
            "last_traded_leader_code": "",
            "recent_exit_cooldowns": {},
            "trade_history": [],
        }

    def _load_state(self, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        today_s = (now_dt or datetime.now()).strftime("%Y%m%d")
        base = self._default_state(today_s)
        saved_date = ""
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as fp:
                    loaded = json.load(fp)
                if isinstance(loaded, dict):
                    saved_date = str(loaded.get("date") or "")
                    if saved_date == today_s:
                        base.update(loaded)
                        base.pop("circuit_breaker_triggered", None)
                        base.pop("circuit_breaker_reason", None)
                    else:
                        base["position"] = loaded.get("position")
            except Exception as exc:
                logger.warning(f"단타 상태 파일 로드 실패({self.state_path}), 초기화: {exc}")
        self._persisted_state_date = saved_date
        return base

    def _save_state(self) -> None:
        with self._state_lock:
            _atomic_write_json(self.state_path, self.state)
            self._persisted_state_date = str(self.state.get("date") or "")

    def _ensure_today_state(self, now: datetime) -> None:
        today_s = now.strftime("%Y%m%d")
        with self._state_lock:
            cur_date = str(self.state.get("date") or "")
            persisted_date = str(getattr(self, "_persisted_state_date", "") or "")
            if (not cur_date) or (today_s > cur_date):
                pos = self.state.get("position")
                self.state = self._default_state(today_s)
                self.state["position"] = pos
                self._opening_ranges.clear()
                self._opening_ranges_date = today_s
                self._save_state()
            elif persisted_date != cur_date:
                # 전일 상태 파일이 메모리에만 당일 기본 상태로 전환된 뒤 무거래가 지속돼도
                # 디스크의 date 및 당일 누적 지표가 즉시 갱신되도록 1회 영속화한다.
                self._save_state()

    # -----------------------------------------------------------------------
    # 일봉 봇(daily_5lines_bot) 종목·자금·수량 완벽 격리
    # -----------------------------------------------------------------------

    def load_daily5_excluded_codes(self, now_dt: Optional[datetime] = None) -> Set[str]:
        """
        daily_5lines_state.json(보유 종목) 및 daily_5lines_plan.json(매수 예정 종목) 로드 -> 단타 후보에서 무조건 제외.
        """
        excluded: Set[str] = set()
        today_s = (now_dt or datetime.now()).strftime("%Y%m%d")

        if self.daily5_state_path and os.path.exists(self.daily5_state_path):
            try:
                with open(self.daily5_state_path, "r", encoding="utf-8") as fp:
                    st = json.load(fp)
                if isinstance(st, dict):
                    for bk in ("bucket_a", "bucket_b"):
                        for pos in (st.get(bk) or {}).get("positions") or []:
                            cc = normalize_code((pos or {}).get("code", ""))
                            if cc:
                                excluded.add(cc)
            except Exception as exc:
                logger.warning(f"일봉 봇 state 로드 실패({self.daily5_state_path}): {exc}")

        if self.daily5_plan_path and os.path.exists(self.daily5_plan_path):
            try:
                with open(self.daily5_plan_path, "r", encoding="utf-8") as fp:
                    plan = json.load(fp)
                if isinstance(plan, dict):
                    open_done = bool(plan.get("open_exec_done", False))
                    open_date = str(plan.get("open_exec_date") or "").strip()
                    if (not open_done) or (not open_date) or (open_date >= today_s):
                        for item in plan.get("planned_buys") or []:
                            cc = normalize_code((item or {}).get("code", ""))
                            if cc:
                                excluded.add(cc)
            except Exception as exc:
                logger.warning(f"일봉 봇 plan 로드 실패({self.daily5_plan_path}): {exc}")

        return excluded

    def compute_split_entry_budgets(self) -> Tuple[float, float, float, float]:
        """
        주문가능예수금 기준 1차(20%) + 2차(잔여 80%) 분할 예산을 산출합니다.
          - budget_cap <= 0(기본): 총 가용현금(99.2% 안전버퍼) 기준 1차=20%, 2차=잔여(~80%)
          - budget_cap > 0(명시 상한): min(budget_cap, 가용현금*99.2%) 내에서 20%/80% 분할
        반환: (buy1_budget, buy2_budget, total_budget, orderable_cash)
        """
        orderable = 0.0
        with self._api_lock:
            try:
                if hasattr(self.api, "get_orderable_cash_100pct"):
                    orderable = float(self.api.get_orderable_cash_100pct() or 0.0)
                if orderable <= 0 and hasattr(self.api, "get_cash_balance"):
                    orderable = float(self.api.get_cash_balance() or 0.0)
            except Exception as exc:
                logger.warning(f"가용현금 조회 예외: {exc}")
        if orderable <= 0:
            return 0.0, 0.0, 0.0, 0.0

        safe_cash = orderable * 0.992
        total_alloc = min(float(self.budget_cap), safe_cash) if self.budget_cap > 0.0 else safe_cash
        p1 = self.buy1_deposit_pct
        p2 = self.buy2_deposit_pct
        if self.budget_cap > 0.0:
            buy1_budget = total_alloc * p1
            rem = max(0.0, total_alloc - buy1_budget)
            buy2_budget = rem * (p2 / max(1e-9, 1.0 - p1)) if (1.0 - p1) > 0.0 else 0.0
        else:
            buy1_budget = min(safe_cash, orderable * p1)
            buy2_budget = max(0.0, min(safe_cash - buy1_budget, orderable * p2))
        return max(0.0, buy1_budget), max(0.0, buy2_budget), max(0.0, total_alloc), orderable

    def compute_entry_budget(self) -> Tuple[float, float]:
        """단타 1차 진입 예산 반환: (buy1_budget, orderable_cash)."""
        buy1_budget, _, _, orderable = self.compute_split_entry_budgets()
        return buy1_budget, orderable

    def _resolve_sellable_qty(self, pos: Dict[str, Any], holdings: Optional[Dict[str, dict]] = None) -> int:
        """자체 scalp_120t_state.json 기록 체결 수량 한도 내에서만 매도 수량 확정."""
        cc = normalize_code(pos.get("code", ""))
        tracked_qty = max(0, int(pos.get("qty", 0) or 0))
        if tracked_qty <= 0:
            return 0
        if self.dry_run or holdings is None:
            return tracked_qty
        acct_qty = max(0, int(holdings.get(cc, {}).get("qty", 0) or 0))
        return min(tracked_qty, acct_qty)

    def _fetch_verified_holdings(self) -> Tuple[bool, Dict[str, dict]]:
        """실전 계좌 잔고 조회 (API 오류 시 빈 잔고 오인 방지를 위해 ok=False 반환)."""
        if not hasattr(self.api, "get_account_holdings"):
            return False, {}
        with self._api_lock:
            try:
                raw = self.api.get_account_holdings()
                ok = bool(getattr(self.api, "last_holdings_fetch_ok", True)) and isinstance(raw, dict)
                if not ok:
                    return False, {}
                normed: Dict[str, dict] = {}
                for k, v in raw.items():
                    kc = normalize_code(k)
                    if kc and isinstance(v, dict):
                        normed[kc] = dict(v)
                return True, normed
            except Exception as exc:
                logger.warning(f"계좌 잔고 조회 예외: {exc}")
                return False, {}

    def _fetch_unfilled_orders(self) -> Tuple[bool, List[Dict[str, Any]]]:
        """실전 계좌 미체결 주문 목록 조회."""
        rc = getattr(self.api, "real_client", None)
        if hasattr(self.api, "get_unexecuted_orders"):
            with self._api_lock:
                try:
                    raw = self.api.get_unexecuted_orders()
                    return isinstance(raw, list), list(raw or [])
                except Exception as exc:
                    logger.debug(f"미체결 주문 조회 예외: {exc}")
                    return False, []
        if rc is not None and hasattr(rc, "get_unfilled_orders"):
            with self._api_lock:
                try:
                    raw = rc.get_unfilled_orders()
                    return isinstance(raw, list), list(raw or [])
                except Exception as exc:
                    logger.debug(f"real_client 미체결 주문 조회 예외: {exc}")
                    return False, []
        return False, []

    def _fetch_today_filled_orders(self) -> Tuple[bool, List[Dict[str, Any]]]:
        """실전 계좌 당일 체결 내역 조회."""
        if not hasattr(self.api, "get_today_filled_orders"):
            return False, []
        with self._api_lock:
            try:
                raw = self.api.get_today_filled_orders()
                ok = bool(getattr(self.api, "last_filled_orders_fetch_ok", True)) and isinstance(raw, list)
                return ok, list(raw or []) if ok else []
            except Exception as exc:
                logger.debug(f"당일 체결 내역 조회 예외: {exc}")
                return False, []

    # -----------------------------------------------------------------------
    # 키움 실시간 조건검색 편입(CNSR) / 이탈('D') 및 0B/0D 구독 동기화
    # -----------------------------------------------------------------------

    def _load_universe_market_map(self) -> Dict[str, str]:
        """daily_5lines_universe.json에서 KOSPI/KOSDAQ 시장 매핑을 사전 로드합니다."""
        out: Dict[str, str] = {}
        if not self.universe_path or not os.path.exists(self.universe_path):
            return out
        try:
            with open(self.universe_path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            for item in (data or {}).get("stocks") or []:
                cc = normalize_code((item or {}).get("code", ""))
                mkt = _normalize_market_name((item or {}).get("market", ""))
                if cc and mkt:
                    out[cc] = mkt
        except Exception as exc:
            logger.debug(f"유니버스 시장구분 로드 예외: {exc}")
        return out

    def _resolve_stock_market(self, code: str, explicit_market: Optional[str] = None) -> str:
        """종목의 KOSPI/KOSDAQ 시장을 판별합니다 (미확인 시 기본값 KOSDAQ)."""
        cc = normalize_code(code)
        mkt = _normalize_market_name(explicit_market)
        if mkt:
            if cc:
                self._market_cache[cc] = mkt
            return mkt
        if cc in self._market_cache:
            return self._market_cache[cc]
        with self._cond_lock:
            pick_mkt = _normalize_market_name((self.condition_picks.get(cc) or {}).get("market", ""))
        if pick_mkt:
            self._market_cache[cc] = pick_mkt
            return pick_mkt

        api_markets = getattr(self.api, "markets", None)
        if isinstance(api_markets, dict):
            m_dict = _normalize_market_name(api_markets.get(cc, ""))
            if m_dict:
                self._market_cache[cc] = m_dict
                return m_dict

        if hasattr(self.api, "get_stock_market") and (
            getattr(self.api, "real_client", None) is None or not is_rest_quiet_window()
        ):
            with self._api_lock:
                try:
                    m_api = _normalize_market_name(self.api.get_stock_market(cc))
                    if m_api:
                        self._market_cache[cc] = m_api
                        return m_api
                except Exception:
                    pass

        rc = getattr(self.api, "real_client", None)
        if (not self._ka10099_master_loaded) and rc is not None and not is_rest_quiet_window():
            stock_info_api = getattr(rc, "stock_info_api", None)
            if stock_info_api is not None and hasattr(stock_info_api, "stock_information_list_request_ka10099"):
                self._ka10099_master_loaded = True
                for mkt_tp, mkt_lbl in (("0", "KOSPI"), ("10", "KOSDAQ")):
                    with self._api_lock:
                        try:
                            res = stock_info_api.stock_information_list_request_ka10099(market_type=mkt_tp)
                            for item in (res or {}).get("list") or []:
                                ic = normalize_code(item.get("code", ""))
                                if ic:
                                    self._market_cache.setdefault(ic, mkt_lbl)
                        except Exception:
                            pass
                if cc in self._market_cache:
                    return self._market_cache[cc]

        return "KOSDAQ"

    def _resolve_stock_name(self, code: str) -> str:
        cc = normalize_code(code)
        if cc in self._name_cache:
            return self._name_cache[cc]
        if hasattr(self.api, "get_stock_name") and not is_rest_quiet_window():
            with self._api_lock:
                try:
                    nm = str(self.api.get_stock_name(cc) or "").strip()
                    if nm and not nm.startswith("Stock_"):
                        self._name_cache[cc] = nm
                        return nm
                except Exception:
                    pass
        return cc

    @staticmethod
    def _get_ws_exchange_hint(now_dt: Optional[datetime] = None) -> str:
        """08:00~20:00 시간대별 WS(0B/0D) 거래소 세션 힌트(NXT / KRX / AFTER) 반환."""
        t = (now_dt or datetime.now()).time()
        if (dtime(8, 0, 0) <= t < dtime(8, 50, 0)) or (dtime(15, 40, 0) <= t < dtime(16, 0, 0)):
            return "NXT"
        if dtime(16, 0, 0) <= t < dtime(20, 0, 0):
            return "AFTER"
        return "KRX"

    def _is_holding_ws_subscribed(self, code: str, now_dt: Optional[datetime] = None) -> bool:
        """보유 종목이 현재 WS 0B/0D 구독 집합에 실제로 포함되어 있는지 확인."""
        if self.ws_client is None or not getattr(self.ws_client, "connected", True):
            return False
        cc = normalize_code(code)
        if not cc:
            return False

        expected_ex = self._get_ws_exchange_hint(now_dt=now_dt)
        top10_key = getattr(self.ws_client, "_last_top10_sync_key", None)
        top10_items: Set[str] = set()
        top10_ex = expected_ex
        if isinstance(top10_key, (tuple, list)) and len(top10_key) >= 1 and isinstance(top10_key[0], (tuple, list, set)):
            top10_items = {normalize_code(str(x)) for x in top10_key[0] if x}
            if len(top10_key) >= 2 and top10_key[1]:
                top10_ex = str(top10_key[1]).upper()

        focus_ob = getattr(self.ws_client, "_focus_ob_code", None)
        if isinstance(focus_ob, (tuple, list)) and focus_ob:
            focus_code = normalize_code(str(focus_ob[0]))
        else:
            focus_code = normalize_code(str(focus_ob or ""))

        if top10_items and cc in top10_items and top10_ex == expected_ex:
            if not hasattr(self.ws_client, "subscribe_focus_orderbook_sync") or focus_code == cc:
                return True
        return False

    def _is_code_ws_0b_subscribed(self, code: str, now_dt: Optional[datetime] = None) -> bool:
        """종목이 현재 WS 0B 실시간 체결 구독 집합(top10_items)에 포함되는지 확인."""
        if self.ws_client is None or not getattr(self.ws_client, "connected", True):
            return False
        cc = normalize_code(code)
        if not cc:
            return False
        top10_key = getattr(self.ws_client, "_last_top10_sync_key", None)
        if not (isinstance(top10_key, (tuple, list)) and len(top10_key) >= 1 and isinstance(top10_key[0], (tuple, list, set))):
            return True
        top10_items = {normalize_code(str(x)) for x in top10_key[0] if x}
        if not top10_items:
            return True
        expected_ex = self._get_ws_exchange_hint(now_dt=now_dt)
        top10_ex = str(top10_key[1]).upper() if (len(top10_key) >= 2 and top10_key[1]) else expected_ex
        return (cc in top10_items) and (top10_ex == expected_ex)

    @staticmethod
    def _tier_priority_rank(catalyst_tier: str) -> int:
        tier_u = str(catalyst_tier or "BASE").upper()
        if tier_u == "BREAKING_CATALYST":
            return 3
        if tier_u in ("TIER_1", "HOT_FLOW"):
            return 2
        if tier_u == "BLOCKED":
            return -1
        return 1

    def _get_active_pick_meta(self, code: str) -> Optional[Dict[str, Any]]:
        """priority_picks와 condition_picks 중 활성 메타데이터를 병합해 반환."""
        cc = normalize_code(code)
        with self._cond_lock:
            prio = self.priority_picks.get(cc)
            cond = self.condition_picks.get(cc)
            prio_active = bool(prio and prio.get("active"))
            cond_active = bool(cond and cond.get("active"))
            if not prio_active and not cond_active:
                return None
            merged: Dict[str, Any] = {}
            if cond_active:
                merged.update(cond)
            if prio_active:
                for k, v in prio.items():
                    if k not in merged or v not in (None, "", 0, 0.0, False):
                        merged[k] = v
                if not merged.get("active"):
                    merged["active"] = True
            merged["in_priority_picks"] = prio_active
            merged["in_condition_picks"] = cond_active
            return merged

    def seed_priority_picks(self, picks: List[Dict[str, Any]], clear_existing: bool = False, now_ts: Optional[float] = None) -> int:
        """Stage 1~3 외부 주도주(Tier-1) 후보를 condition_picks와 분리된 priority_picks에 주입합니다."""
        ts = float(now_ts if now_ts is not None else time.time())
        excluded_daily5 = self.load_daily5_excluded_codes()
        seeded = 0
        with self._cond_lock:
            if clear_existing:
                self.priority_picks.clear()
            for raw in (picks or []):
                cc = normalize_code((raw or {}).get("code", ""))
                if not cc or cc in MARKET_INDEX_PROXY_SET or cc in excluded_daily5:
                    continue
                nm = str((raw or {}).get("name") or self._name_cache.get(cc) or cc).strip()
                is_bad, _ = is_excluded_instrument(cc, nm)
                if is_bad:
                    continue
                if self._is_code_in_exit_or_evict_cooldown(cc, ts=ts, allow_breaking=str((raw or {}).get("catalyst_tier", "")).upper() == "BREAKING_CATALYST"):
                    continue
                px = float((raw or {}).get("price") or (raw or {}).get("exp_prc") or self._live_prices.get(cc, 0.0) or 0.0)
                if nm and nm != cc:
                    self._name_cache[cc] = nm
                if px > 0:
                    self._live_prices[cc] = px
                mkt = _normalize_market_name((raw or {}).get("market", ""))
                if mkt:
                    self._market_cache[cc] = mkt
                entry = {
                    "code": cc,
                    "name": nm,
                    "market": mkt,
                    "active": True,
                    "price": px,
                    "tick_pct": round(calc_tick_pct(px), 4) if px > 0 else 0.0,
                    "first_seen": float((raw or {}).get("first_seen") or ts),
                    "last_seen": ts,
                    "source_stage": str((raw or {}).get("source_stage") or "STAGE3_LEADER"),
                    "catalyst_tier": str((raw or {}).get("catalyst_tier") or "TIER_1"),
                    "gap_class": str((raw or {}).get("gap_class") or ""),
                    "gap_pct": float((raw or {}).get("gap_pct") or 0.0),
                    "leader_score": float((raw or {}).get("leader_score") or (raw or {}).get("s3_score") or (raw or {}).get("stage2_combo") or 0.0),
                    "daily_5line_score": float((raw or {}).get("daily_5line_score") or 0.0),
                    "daily_5line_tier": str((raw or {}).get("daily_5line_tier") or "NONE"),
                    "evict_after": float((raw or {}).get("evict_after") or (ts + 1800.0)),
                    "last_120t_rate": float((raw or {}).get("last_120t_rate") or 0.0),
                    "peak_120t_rate": float((raw or {}).get("peak_120t_rate") or 0.0),
                    "news_score": int((raw or {}).get("news_score") or 50),
                    "is_emergency_block": bool((raw or {}).get("is_emergency_block", False)),
                }
                self.priority_picks[cc] = entry
                self.stock_cache[cc] = {"name": nm}
                self._ensure_data_manager(cc, name=nm, ref_price=px)
                seeded += 1
        if seeded > 0 and self.ws_client is not None:
            if hasattr(self.ws_client, "subscribe_real_tick_sync"):
                self.ws_client.subscribe_real_tick_sync(list(self.priority_picks.keys()))
            self._sync_ws_subscriptions()
        return seeded

    def _is_price_or_tick_blocked(self, price: float) -> Tuple[bool, float]:
        """최소 주가·1호가 비율 규제(0 이하 시 비활성) 충족 여부를 점검합니다."""
        px = float(price or 0.0)
        tick_pct = calc_tick_pct(px)
        min_p_bad = self.min_price > 0.0 and px < self.min_price
        tick_bad = self.max_tick_pct > 0.0 and tick_pct > self.max_tick_pct
        return bool(min_p_bad or tick_bad), tick_pct

    def compute_stop_price(self, entry_price: float, gate_line_at_entry: float = 0.0) -> float:
        """봇 설정(기본 매수가 대비 -2.5% 고정) 기반 손절 가격을 계산합니다."""
        return compute_entry_stop_price(
            entry_price,
            gate_line_at_entry=gate_line_at_entry,
            hard_sl_pct=self.hard_sl_pct,
            use_gate_stop=self.use_gate_stop,
        )

    def _is_code_in_exit_or_evict_cooldown(self, code: str, ts: float, allow_breaking: bool = False) -> bool:
        """청산 쿨다운(관문선 손절 EOD / 일반 손절 30분 / 익절 10분) 및 퇴출 쿨다운 여부 확인."""
        cc = normalize_code(code)
        cd_map = self.state.get("recent_exit_cooldowns")
        if isinstance(cd_map, dict):
            cd_info = cd_map.get(cc)
            if isinstance(cd_info, dict):
                until = cd_info.get("until_ts")
                if until == "EOD":
                    return True
                try:
                    if until is not None and ts < float(until):
                        return True
                except (TypeError, ValueError):
                    pass
        ev_until = self._evicted_cooldowns.get(cc)
        if ev_until is not None and ts < float(ev_until):
            if not allow_breaking:
                return True
        return False

    MAX_WATCH_POOL_CANDIDATES = 13

    def _collect_merged_active_picks(self) -> List[Dict[str, Any]]:
        """condition_picks + priority_picks의 active 후보를 병합해 출처 태그(in_condition_picks/in_priority_picks) 포함 반환."""
        with self._cond_lock:
            merged_active: Dict[str, Dict[str, Any]] = {}
            for src_key, src in (("in_condition_picks", self.condition_picks), ("in_priority_picks", self.priority_picks)):
                for c, info in src.items():
                    nc = normalize_code(c)
                    if not info.get("active") or not nc or nc in MARKET_INDEX_PROXY_SET:
                        continue
                    cur = merged_active.get(nc)
                    if cur is None:
                        ent = dict(info)
                        ent["code"] = nc
                        ent["in_condition_picks"] = src_key == "in_condition_picks"
                        ent["in_priority_picks"] = src_key == "in_priority_picks"
                        merged_active[nc] = ent
                    else:
                        cur.update({k: v for k, v in info.items() if v not in (None, "", 0, 0.0, False)})
                        cur[src_key] = True
            return list(merged_active.values())

    def get_top5_strength_picks(self) -> List[Dict[str, Any]]:
        """현재 grp_no='5' 감시 풀에서 상시 선정된 실시간 체결강도 Top 5 스냅샷 반환."""
        with self._strength_lock:
            return [dict(item) for item in self.top5_strength_picks]

    @staticmethod
    def _is_nxt_session(now_dt: Optional[datetime] = None, tick_exchange: Optional[str] = None) -> bool:
        exch = str(tick_exchange or "").upper().strip()
        if exch in ("NXT", "AFTER"):
            return True
        dt = now_dt or datetime.now()
        t = dt.time()
        return (dtime(8, 0, 0) <= t < dtime(9, 0, 0)) or (t >= dtime(15, 30, 0))

    def _compute_momentum_quality_metrics(
        self,
        code: str,
        price: float,
        df_1m: Optional[pd.DataFrame],
        metrics: Optional[Dict[str, Any]],
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        단순 틱수/RVP를 넘어 '동일 거래대금 대비 가격 상승 효율 · 윗꼬리 없는 5분 박스 상단(70%+) 돌파 ·
        전고/직전 고점 돌파 · 0D 매도벽 소진/호가 압력'을 종합 점수화(0~100점)한다.
        """
        norm_df = _normalize_candle_df(df_1m) if (df_1m is not None and not df_1m.empty) else pd.DataFrame()
        cur_price = float(price or 0.0)
        if cur_price <= 0.0 and not norm_df.empty and "close" in norm_df.columns:
            cur_price = float(norm_df["close"].iloc[-1] or 0.0)

        m = metrics or {}
        if "close_pos_5m" in m and "range_5m" in m:
            close_pos_5m = float(m.get("close_pos_5m", 0.5) or 0.5)
            range_5m = float(m.get("range_5m", 0.0) or 0.0)
        elif not norm_df.empty:
            range_5m, close_pos_5m = compute_5m_box_metrics(norm_df)
        else:
            range_5m, close_pos_5m = 0.0, 0.5

        net_buy_3m = float(m.get("net_buy_3m", 0.0) or 0.0)
        activity_3m = float(m.get("activity_3m", 1.0) or 1.0)
        ob_pressure = float(m.get("ob_pressure", 0.0) or 0.0)
        ask_depletion = float(m.get("ask_depletion", 0.0) or 0.0)

        df_q = norm_df
        if now_dt is not None and not norm_df.empty:
            today_df, _ = self._extract_today_df1_and_vwap(norm_df, now_dt.strftime("%Y%m%d"))
            if not today_df.empty and len(today_df) >= 2:
                df_q = today_df

        has_candle_shape = bool(
            not df_q.empty
            and len(df_q) >= 2
            and (
                range_5m > 0.05
                or (
                    "high" in df_q.columns
                    and "low" in df_q.columns
                    and float(df_q["high"].astype(float).max()) > float(df_q["low"].astype(float).min())
                )
            )
        )

        # 1) 윗꼬리 없는 5분 박스 상단 돌파 점수 (0~35점)
        if range_5m >= 0.5:
            if close_pos_5m >= 0.70:
                box_upper_score = 22.0 + min(13.0, ((close_pos_5m - 0.70) / 0.30) * 13.0)
            elif close_pos_5m >= 0.55:
                box_upper_score = 6.0 + ((close_pos_5m - 0.55) / 0.15) * 14.0
            else:
                box_upper_score = 0.0
        else:
            box_upper_score = 4.0 if close_pos_5m >= 0.70 else 0.0

        # 2) 당일 전고 / 최근 15분 스윙 고점 돌파 점수 (0~25점)
        prior_high = 0.0
        recent_15_high = 0.0
        is_high_breakout = False
        is_recent_breakout = False
        breakout_score = 0.0
        if not df_q.empty and len(df_q) >= 2 and cur_price > 0.0:
            hi_series = df_q["high"] if "high" in df_q.columns else df_q["close"]
            prior_series = hi_series.iloc[:-1].astype(float)
            if len(prior_series) > 0:
                prior_high = float(prior_series.max())
                recent_15_high = float(prior_series.iloc[-15:].max())
                is_high_breakout = bool(prior_high > 0.0 and cur_price >= prior_high * 0.9985)
                is_recent_breakout = bool(recent_15_high > 0.0 and cur_price >= recent_15_high * 0.999)
                if is_high_breakout:
                    breakout_score = 25.0
                elif is_recent_breakout:
                    breakout_score = 16.0
                elif prior_high > 0.0:
                    gap_pct = max(0.0, (prior_high - cur_price) / prior_high * 100.0)
                    breakout_score = max(0.0, 14.0 * (1.0 - gap_pct / 2.5))

        # 3) 동일 거래대금 대비 가격 밀어올림 효율 점수 (0~25점)
        gain_3m_pct = 0.0
        path_efficiency = 0.0
        price_efficiency_score = 0.0
        if not df_q.empty and len(df_q) >= 2 and cur_price > 0.0:
            w_bars = df_q.iloc[-min(4, len(df_q)) :]
            start_px = float(
                (w_bars["open"].iloc[0] if "open" in w_bars.columns else w_bars["close"].iloc[0]) or 0.0
            )
            if start_px > 0.0:
                gain_3m_pct = ((cur_price - start_px) / start_px) * 100.0
                net_move = max(0.0, cur_price - start_px)
                if "high" in w_bars.columns and "low" in w_bars.columns:
                    path_span = float((w_bars["high"].astype(float) - w_bars["low"].astype(float)).abs().sum())
                else:
                    path_span = float(w_bars["close"].astype(float).diff().abs().fillna(0.0).sum())
                path_efficiency = min(1.0, net_move / max(path_span, cur_price * 0.002, 1e-9))
                act_denom = max(0.8, min(activity_3m, 4.0))
                lift_per_flow = max(0.0, gain_3m_pct) / act_denom
                if gain_3m_pct > 0.1 and net_buy_3m >= 0.0:
                    price_efficiency_score = min(
                        25.0,
                        (path_efficiency * 15.0) + min(10.0, lift_per_flow * 12.5),
                    )

        # 4) 실시간 0D 매도벽 소진 및 호가 압력 점수 (0~15점)
        ob_depth_score = min(15.0, min(10.0, max(0.0, ask_depletion) * 10.0) + min(5.0, max(0.0, ob_pressure) * 5.0))
        quality_score = min(
            100.0,
            max(0.0, box_upper_score + breakout_score + price_efficiency_score + ob_depth_score),
        )
        return {
            "quality_score": round(quality_score, 2),
            "close_pos_5m": round(close_pos_5m, 3),
            "range_5m": round(range_5m, 3),
            "prior_high": round(prior_high, 2),
            "is_high_breakout": is_high_breakout,
            "is_recent_breakout": is_recent_breakout,
            "gain_3m_pct": round(gain_3m_pct, 3),
            "path_efficiency": round(path_efficiency, 3),
            "ob_pressure": round(ob_pressure, 3),
            "ask_depletion": round(ask_depletion, 3),
            "has_candle_shape": has_candle_shape,
        }

    def _compute_live_strength_snapshot(
        self,
        cand: Dict[str, Any],
        df_1m: pd.DataFrame,
        now_ts: float,
        prev_top5_set: Set[str],
    ) -> Dict[str, Any]:
        cc = cand["code"]
        dt_now = datetime.fromtimestamp(now_ts)
        is_nxt = self._is_nxt_session(dt_now)
        norm_df = _normalize_candle_df(df_1m) if (df_1m is not None and not df_1m.empty) else pd.DataFrame()
        if not norm_df.empty and cc not in self._v_ref_cache:
            self._update_v_ref_cache_from_df(cc, norm_df)
        metrics = self.strength_engine.evaluate_entry_strength(
            cc,
            df_1m=norm_df,
            v_ref_1m=self._v_ref_cache.get(cc),
            is_nxt=is_nxt,
            now_ts=now_ts,
            enforce_min_turnover=False,
            mutate_state=False,
        )
        rvp_60s = float(metrics.get("rvp_60s", 0.0) or 0.0)
        rvp_180s = float(metrics.get("rvp_180s", 100.0) or 100.0)
        rvp_valid = bool(metrics.get("rvp_valid", False))
        live_ticks = int(metrics.get("live_ticks", 0) or 0)
        history_sec = float(metrics.get("live_coverage_sec", 0.0) or 0.0)
        v_ref_1m = float(metrics.get("v_ref_1m", 0.0) or self._v_ref_cache.get(cc, 20_000_000.0) or 20_000_000.0)
        net_buy_3m = float(metrics.get("net_buy_3m", 0.0) or 0.0)
        activity_3m = float(metrics.get("activity_3m", 1.0) or 1.0)
        ob_pressure = float(metrics.get("ob_pressure", 0.0) or 0.0)
        ask_depletion = float(metrics.get("ask_depletion", 0.0) or 0.0)

        st = self.strength_engine._states.get(cc)
        if st is not None:
            dt_decay = max(0.0, now_ts - float(getattr(st, "last_decay_ts", now_ts) or now_ts))
            decay_w = math.exp(-math.log(2.0) * dt_decay / 60.0) if dt_decay > 0.0 else 1.0
            b_60 = float(getattr(st, "b_60", 0.0) or 0.0) * decay_w
            s_60 = float(getattr(st, "s_60", 0.0) or 0.0) * decay_w
            quote_ts = float(getattr(st, "quote_ts", 0.0) or 0.0)
            ask1 = float(getattr(st, "ask1", 0.0) or 0.0)
            bid1 = float(getattr(st, "bid1", 0.0) or 0.0)
            ob_age_sec = (now_ts - quote_ts) if quote_ts > 0.0 else None
            ob_ratio = (bid1 / ask1) if (ask1 > 0.0 and bid1 > 0.0) else 0.0
        else:
            b_60, s_60 = 0.0, 0.0
            ob_age_sec, ob_ratio = None, 0.0

        v_60 = b_60 + s_60
        imbalance = ((b_60 - s_60) / v_60) if v_60 > 0.0 else 0.0
        accel_3s = self._prune_and_get_accel_3s(cc)
        tier_rank = self._tier_priority_rank(cand.get("catalyst_tier", "BASE"))
        d5_score = float(cand.get("daily_5line_score", 0.0) or 0.0)
        leader_score = float(cand.get("leader_score", 0.0) or 0.0)
        last_seen = float(cand.get("last_seen", 0.0) or 0.0)
        cur_price = float(self._live_prices.get(cc, 0.0) or cand.get("price", 0.0) or 0.0)
        q_metrics = self._compute_momentum_quality_metrics(cc, price=cur_price, df_1m=norm_df, metrics=metrics, now_dt=dt_now)

        if rvp_valid:
            flow_score = rvp_60s + (20.0 if rvp_60s >= 80.0 else 0.0) + 0.15 * max(0.0, rvp_180s - 100.0)
            if rvp_60s >= 105.0 and net_buy_3m > 0.0:
                flow_score += min(35.0, max(0.0, activity_3m - 0.8) * 18.0)
                flow_score += min(25.0, (net_buy_3m / max(10_000_000.0, v_ref_1m * 0.5)) * 12.0)
        elif v_60 > 0.0 or live_ticks > 0:
            warm_turnover_bonus = min(30.0, (v_60 / max(1.0, v_ref_1m)) * 30.0) if v_60 > 0 else 0.0
            flow_score = (0.65 * rvp_60s if rvp_60s > 0 else 0.0) + warm_turnover_bonus
        else:
            flow_score = 0.0

        micro_bonus = max(0.0, imbalance) * 20.0 + (ask_depletion * 15.0) + max(0.0, ob_pressure) * 10.0
        if ob_age_sec is not None and float(ob_age_sec) <= 5.0 and ob_ratio > 1.0:
            micro_bonus += min(20.0, (ob_ratio - 1.0) * 10.0)

        quality_bonus = float(q_metrics["quality_score"]) * 0.85
        accel_score = min(accel_3s, 60.0) * 1.5
        prior_score = (tier_rank * 25.0) + (d5_score * 5.0) + (leader_score * 0.5)
        raw_score = flow_score + accel_score + micro_bonus + quality_bonus + prior_score
        effective_score = (raw_score * 1.08 + 2.0) if (cc in prev_top5_set) else raw_score

        snap_out = {
            "code": cc,
            "name": str(cand.get("name") or self._name_cache.get(cc) or cc),
            "price": cur_price,
            "raw_strength_score": round(raw_score, 2),
            "effective_score": round(effective_score, 2),
            "strength_score": round(raw_score, 2),
            "rvp_60s": round(rvp_60s, 2),
            "rvp_valid": rvp_valid,
            "accel_3s": round(accel_3s, 1),
            "b_60": round(b_60, 1),
            "s_60": round(s_60, 1),
            "v_60": round(v_60, 1),
            "imbalance": round(imbalance, 4),
            "ob_ratio": round(ob_ratio, 3),
            "ob_pressure": round(ob_pressure, 3),
            "ask_depletion": round(ask_depletion, 3),
            "net_buy_3m": round(net_buy_3m, 1),
            "activity_3m": round(activity_3m, 3),
            "quality_score": q_metrics["quality_score"],
            "close_pos_5m": q_metrics["close_pos_5m"],
            "range_5m": q_metrics["range_5m"],
            "is_high_breakout": q_metrics["is_high_breakout"],
            "v_ref_1m": round(v_ref_1m, 1),
            "history_sec": round(history_sec, 1),
            "catalyst_tier": str(cand.get("catalyst_tier", "BASE") or "BASE"),
            "tier_rank": tier_rank,
            "daily_5line_score": round(d5_score, 2),
            "leader_score": round(leader_score, 2),
            "in_condition_picks": bool(cand.get("in_condition_picks", False)),
            "last_seen": last_seen,
            "updated_ts": now_ts,
            "is_top5": False,
            "rank": 0,
        }
        lrank = self._compute_leader_rank_metrics(
            cc,
            price=cur_px_val if (cur_px_val := cur_price) > 0 else 0.0,
            df_daily=self._daily_cache.get(cc, (0.0, None))[1],
            df_1m=norm_df,
            snap=snap_out,
            cand=cand,
            now_dt=dt_now,
            now_ts=now_ts,
        )
        snap_out["day_ret_pct"] = lrank["day_ret_pct"]
        snap_out["vwap_dist_pct"] = lrank["vwap_dist_pct"]
        snap_out["today_turnover_won"] = lrank["today_turnover_won"]
        snap_out["leader_rank_score"] = lrank["leader_rank_score"]
        return snap_out

    @staticmethod
    def _extract_prev_close(df_daily: Optional[pd.DataFrame], today_ymd: str) -> float:
        """일봉 DataFrame에서 당일(today_ymd) 이전 최근 거래일 종가(전일 종가)를 추출."""
        if df_daily is None or not isinstance(df_daily, pd.DataFrame) or df_daily.empty:
            return 0.0
        df_d = df_daily.copy()
        df_d.columns = [str(c).lower() for c in df_d.columns]
        if "close" not in df_d.columns:
            return 0.0
        df_d["close"] = pd.to_numeric(df_d["close"], errors="coerce")
        df_d = df_d.dropna(subset=["close"])
        df_d = df_d[df_d["close"] > 0]
        if df_d.empty:
            return 0.0

        today_clean = str(today_ymd or "").replace("-", "").replace("/", "").strip()[:8]
        if "date" in df_d.columns:
            d_str = (
                df_d["date"].astype(str)
                .str.replace("-", "", regex=False)
                .str.replace("/", "", regex=False)
                .str.strip()
                .str[:8]
            )
            df_d = df_d.assign(_ymd=d_str).sort_values("_ymd").drop_duplicates("_ymd").reset_index(drop=True)
            if today_clean:
                prev_rows = df_d[df_d["_ymd"] < today_clean]
                if not prev_rows.empty:
                    return float(prev_rows["close"].iloc[-1])
            return float(df_d["close"].iloc[-2]) if len(df_d) >= 2 else 0.0

        if isinstance(df_d.index, pd.DatetimeIndex):
            df_d = df_d.sort_index()
            if today_clean:
                prev_rows = df_d[df_d.index.strftime("%Y%m%d") < today_clean]
                if not prev_rows.empty:
                    return float(prev_rows["close"].iloc[-1])
            return float(df_d["close"].iloc[-2]) if len(df_d) >= 2 else 0.0

        return float(df_d["close"].iloc[-2]) if len(df_d) >= 2 else 0.0

    def _compute_leader_rank_metrics(
        self,
        code: str,
        price: float,
        df_daily: Optional[pd.DataFrame] = None,
        df_1m: Optional[pd.DataFrame] = None,
        snap: Optional[Dict[str, Any]] = None,
        cand: Optional[Dict[str, Any]] = None,
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """조건검색 후보 중 실시간 가장 센 대장주(#1) 판별용 복합 주도주 점수 산출."""
        cc = normalize_code(code)
        now = now_dt or datetime.now()
        today_ymd = now.strftime("%Y%m%d")
        cand = cand or {}
        snap = snap or {}

        cur_px = float(price or self._live_prices.get(cc, 0.0) or cand.get("price", 0.0) or 0.0)
        if df_daily is None or (isinstance(df_daily, pd.DataFrame) and df_daily.empty):
            df_daily = self._daily_cache.get(cc, (0.0, None))[1]
        if df_1m is None or (isinstance(df_1m, pd.DataFrame) and df_1m.empty):
            df_1m = self._m1_cache.get(cc, (0.0, None))[1]

        prev_close = self._extract_prev_close(df_daily, today_ymd)
        if prev_close > 0.0 and cur_px > 0.0:
            day_ret_pct = ((cur_px - prev_close) / prev_close) * 100.0
        else:
            day_ret_pct = float(cand.get("day_ret_pct", 0.0) or 0.0)

        today_df1, vwap_val = self._extract_today_df1_and_vwap(df_1m, today_ymd)
        if vwap_val <= 0.0:
            vw_st = self._stock_vwap_state.get(cc)
            if vw_st and vw_st.get("date") == today_ymd and float(vw_st.get("cum_vol", 0) or 0) > 0:
                vwap_val = float(vw_st["cum_pv"]) / float(vw_st["cum_vol"])
        vwap_dist_pct = (((cur_px - vwap_val) / vwap_val) * 100.0) if (vwap_val > 0.0 and cur_px > 0.0) else 0.0

        today_turnover_won = 0.0
        if not today_df1.empty and "volume" in today_df1.columns and "close" in today_df1.columns:
            c_s = pd.to_numeric(today_df1["close"], errors="coerce").fillna(0.0)
            v_s = pd.to_numeric(today_df1["volume"], errors="coerce").fillna(0.0)
            today_turnover_won = float((c_s * v_s).clip(lower=0.0).sum())

        rvp_60s = float(snap.get("rvp_60s", 0.0) or 0.0)
        rvp_valid = bool(snap.get("rvp_valid", False))
        net_buy_3m = float(snap.get("net_buy_3m", 0.0) or 0.0)
        activity_3m = float(snap.get("activity_3m", 1.0) or 1.0)
        quality_score = float(snap.get("quality_score", 0.0) or 0.0)
        accel_3s = float(snap.get("accel_3s", self._prune_and_get_accel_3s(cc)) or 0.0)
        d5_score = float(cand.get("daily_5line_score", snap.get("daily_5line_score", 0.0)) or 0.0)
        tier_rank = float(snap.get("tier_rank", self._tier_priority_rank(cand.get("catalyst_tier", "BASE"))) or 0.0)
        ext_leader = float(cand.get("leader_score", snap.get("leader_score", 0.0)) or 0.0)

        ret_pts = (
            min(day_ret_pct, 30.0) * 6.0
            if day_ret_pct > 0.0
            else (-80.0 if day_ret_pct <= -1.0 else day_ret_pct * 20.0)
        )
        if vwap_val > 0.0 and cur_px > 0.0:
            vwap_pts = (25.0 + min(max(vwap_dist_pct, 0.0), 8.0) * 3.0) if cur_px >= vwap_val else -30.0
        else:
            vwap_pts = 0.0
        flow_pts = (
            min(max(rvp_60s, 0.0), 300.0) * 0.35
            if rvp_valid
            else (min(max(rvp_60s, 0.0), 200.0) * 0.15 if rvp_60s > 0.0 else 0.0)
        )
        net_pts = max(-20.0, min(50.0, (net_buy_3m / 1e7) * 2.0))
        act_pts = min(max(activity_3m - 1.0, 0.0), 3.0) * 15.0
        qual_pts = quality_score * 0.60
        acc_pts = min(max(accel_3s, 0.0), 60.0) * 0.50
        tv_pts = min(today_turnover_won / 1e10, 5.0) * 8.0
        d5_pts = d5_score * 2.5
        tier_pts = tier_rank * 15.0
        ext_pts = ext_leader * 0.20

        leader_rank_score = (
            ret_pts + vwap_pts + flow_pts + net_pts + act_pts
            + qual_pts + acc_pts + tv_pts + d5_pts + tier_pts + ext_pts
        )
        return {
            "prev_close": round(prev_close, 2),
            "day_ret_pct": round(day_ret_pct, 2),
            "vwap_val": round(vwap_val, 2),
            "vwap_dist_pct": round(vwap_dist_pct, 2),
            "today_turnover_won": round(today_turnover_won, 0),
            "leader_rank_score": round(leader_rank_score, 2),
        }

    def _select_top1_leader(
        self,
        eligible_picks: List[Dict[str, Any]],
        top5_set: Set[str],
        live_snaps: Dict[str, Dict[str, Any]],
        now_dt: datetime,
        now_ts: float,
    ) -> List[Dict[str, Any]]:
        """복합 대장주 점수로 후보를 정렬하고 top1_leader_only 시 가장 센 1종목(순환매 락+압도 교체)만 반환."""
        if not eligible_picks:
            return []

        for cand in eligible_picks:
            cc = cand["code"]
            live_px = float(cand.get("live_px", 0.0) or self._live_prices.get(cc, 0.0) or cand.get("price", 0.0) or 0.0)
            snap = live_snaps.get(cc) or {}
            lrank = self._compute_leader_rank_metrics(
                cc,
                price=live_px,
                df_daily=self._daily_cache.get(cc, (0.0, None))[1],
                df_1m=self._m1_cache.get(cc, (0.0, None))[1],
                snap=snap,
                cand=cand,
                now_dt=now_dt,
                now_ts=now_ts,
            )
            cand["leader_rank_score"] = lrank["leader_rank_score"]
            cand["day_ret_pct"] = lrank["day_ret_pct"]
            cand["leader_metrics"] = lrank

        eligible_picks.sort(
            key=lambda x: (
                float(x.get("leader_rank_score", 0.0) or 0.0),
                1 if x["code"] in top5_set else 0,
                self._tier_priority_rank(x.get("catalyst_tier", "BASE")),
                float(live_snaps.get(x["code"], {}).get("effective_score", 0.0) or 0.0),
                float(x.get("daily_5line_score", 0.0) or 0.0),
                float(x.get("leader_score", 0.0) or 0.0),
                self._prune_and_get_accel_3s(x["code"]),
                float(x.get("last_seen", 0.0) or 0.0),
            ),
            reverse=True,
        )

        if not self.top1_leader_only:
            return eligible_picks

        best = eligible_picks[0]
        prev_leader = normalize_code(self.state.get("active_leader_code") or "")
        last_traded = normalize_code(self.state.get("last_traded_leader_code") or "")
        has_traded_leader = int(self.state.get("trade_count", 0) or 0) >= 1 and bool(last_traded)
        selected = best
        switch_reason = "초기 1등 대장주 선정" if not prev_leader else ""

        if prev_leader and best["code"] != prev_leader:
            prev_cand = next((c for c in eligible_picks if c["code"] == prev_leader), None)
            if prev_cand is None:
                switch_reason = f"기존 대장주({prev_leader}) 조건이탈 -> 신규 1등 교체"
            else:
                best_sc = float(best.get("leader_rank_score", 0.0) or 0.0)
                prev_sc = float(prev_cand.get("leader_rank_score", 0.0) or 0.0)
                if has_traded_leader and prev_leader == last_traded:
                    overtaken = (prev_sc <= 0.0 and best_sc > 0.0) or (
                        best_sc >= max(prev_sc * self.leader_switch_margin, prev_sc + 40.0)
                    )
                else:
                    # 첫 매매 성사 전에는 유연한 동적 1등 추종(5% 이내 미세 경합만 유지)
                    overtaken = (prev_sc <= 0.0 and best_sc > 0.0) or (best_sc >= prev_sc * 1.05 + 5.0)

                if overtaken:
                    switch_reason = (
                        f"대장주 역전 교체({prev_cand.get('name', prev_leader)}:{prev_sc:.1f}"
                        f" -> {best.get('name', best['code'])}:{best_sc:.1f})"
                    )
                else:
                    selected = prev_cand

        sel_code = selected["code"]
        sel_name = str(selected.get("name") or sel_code)
        if sel_code != prev_leader:
            with self._state_lock:
                self.state["active_leader_code"] = sel_code
                self.state["active_leader_name"] = sel_name
                self._save_state()

        log_key = f"{sel_code}|{switch_reason}"
        if (switch_reason and sel_code != prev_leader) or (
            log_key != self._last_leader_log_key and (now_ts - self._last_leader_log_ts) >= 60.0
        ) or ((now_ts - self._last_leader_log_ts) >= 60.0):
            self._last_leader_log_key = log_key
            self._last_leader_log_ts = now_ts
            runner_up = eligible_picks[1] if len(eligible_picks) > 1 else None
            ru_txt = (
                f" | 2순위:{runner_up.get('name', runner_up['code'])}({runner_up.get('day_ret_pct', 0.0):+.2f}%, {runner_up.get('leader_rank_score', 0.0):.1f}점)"
                if runner_up is not None and runner_up["code"] != sel_code
                else ""
            )
            tag_txt = f" [{switch_reason}]" if switch_reason else ""
            logger.info(
                f"🏆 [조건검색 Top-1 대장주] {sel_name}({sel_code}) | 등락:{selected.get('day_ret_pct', 0.0):+.2f}% | "
                f"종합점수:{selected.get('leader_rank_score', 0.0):.1f}점 | 후보:{len(eligible_picks)}종목{ru_txt}{tag_txt}"
            )
        return [selected]

    def refresh_watch_pool_strength(
        self,
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
        allow_rest_seed: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        grp_no='5' 감시 풀(지수 2개 제외 상위 13후보 이내)에 한해 체결강도를 연속 측정·감쇠·정규화해
        실시간 왜곡(중복 틱, v_ref 미갱신, 3초 가속도 정체)을 차단하고 Top 5를 상시 유지한다.
        """
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else (now_dt.timestamp() if now_dt is not None else time.time()))
        active_picks = self._collect_merged_active_picks()
        if not active_picks:
            with self._strength_lock:
                self.top5_strength_picks = []
                self._top5_codes = []
                self._live_strength_snapshots.clear()
                self._last_strength_refresh_ts = ts
            return []

        with self._strength_lock:
            prev_top5_set = set(self._top5_codes)
            prev_snaps = dict(self._live_strength_snapshots)

        filtered: List[Dict[str, Any]] = []
        for cand in active_picks:
            cc = cand["code"]
            nm = str(cand.get("name") or self._name_cache.get(cc) or cc)
            is_bad, _ = is_excluded_instrument(cc, nm)
            if is_bad:
                continue
            filtered.append({**cand, "name": nm})

        if not filtered:
            with self._strength_lock:
                self.top5_strength_picks = []
                self._top5_codes = []
                self._live_strength_snapshots.clear()
                self._last_strength_refresh_ts = ts
            return []

        filtered.sort(
            key=lambda x: (
                1 if x["code"] in prev_top5_set else 0,
                self._tier_priority_rank(x.get("catalyst_tier", "BASE")),
                float(x.get("daily_5line_score", 0.0) or 0.0),
                float(x.get("leader_score", 0.0) or 0.0),
                float(prev_snaps.get(x["code"], {}).get("effective_score", 0.0) or 0.0),
                self._prune_and_get_accel_3s(x["code"]),
                float(x.get("last_seen", 0.0) or 0.0),
            ),
            reverse=True,
        )
        watch_pool = filtered[: self.MAX_WATCH_POOL_CANDIDATES]

        quiet_rest = is_rest_quiet_window(now)
        snapshots: List[Dict[str, Any]] = []
        for cand in watch_pool:
            cc = cand["code"]
            hit = self._m1_cache.get(cc)
            cached_df = hit[1] if hit is not None else pd.DataFrame()
            df_1m = cached_df
            if allow_rest_seed and not quiet_rest:
                if hasattr(self.api, "get_1m_candles") and (
                    hit is None or (time.time() - hit[0]) > 45.0 or cc not in self._v_ref_cache
                ):
                    fetched_1m = self._get_1m_df(cc)
                    if fetched_1m is not None and not fetched_1m.empty:
                        df_1m = fetched_1m
                self._seed_ka10003_if_needed(cc, now_dt=now)
            snap = self._compute_live_strength_snapshot(
                cand, df_1m=df_1m, now_ts=ts, prev_top5_set=prev_top5_set
            )
            snapshots.append(snap)

        snapshots.sort(
            key=lambda s: (
                float(s["effective_score"]),
                float(s["raw_strength_score"]),
                float(s["rvp_60s"]),
                float(s["accel_3s"]),
                int(s["tier_rank"]),
                float(s["last_seen"]),
            ),
            reverse=True,
        )
        top5_count = min(self.top5_limit, len(snapshots))
        top5_list: List[Dict[str, Any]] = []
        snap_map: Dict[str, Dict[str, Any]] = {}
        for idx, snap in enumerate(snapshots, start=1):
            snap["rank"] = idx
            snap["is_top5"] = idx <= top5_count
            snap_map[snap["code"]] = snap
            if idx <= top5_count:
                top5_list.append(snap)

        top5_codes = [p["code"] for p in top5_list]
        top5_sig = tuple(top5_codes)
        with self._strength_lock:
            self.top5_strength_picks = top5_list
            self._top5_codes = top5_codes
            self._live_strength_snapshots = snap_map
            self._last_strength_refresh_ts = ts
            should_log = (
                bool(top5_list)
                and any(
                    float(p["v_60"]) > 0 or float(p["accel_3s"]) > 0 or float(p["rvp_60s"]) > 0
                    for p in top5_list
                )
                and (
                    (top5_sig != self._last_top5_log_sig and (ts - self._last_top5_log_ts) >= 5.0)
                    or (ts - self._last_top5_log_ts) >= 30.0
                )
            )
            if should_log:
                self._last_top5_log_sig = top5_sig
                self._last_top5_log_ts = ts

        if should_log:
            summary = " | ".join(
                f"{p['rank']}.{p['name']}({p['code']} RVP:{p['rvp_60s']:.0f}%{'*' if p['rvp_valid'] else '~'} A3s:{p['accel_3s']:.0f} Q:{p.get('quality_score', 0):.0f})"
                for p in top5_list
            )
            logger.info(f"📊 [실시간 체결강도 Top 5] (감시풀 {len(watch_pool)}종목) {summary}")

        return [dict(p) for p in top5_list]

    def _sync_ws_subscriptions(self, now_dt: Optional[datetime] = None) -> None:
        """조건검색 + priority_picks 활성 풀 + 실시간 Top 5 + 지수 프록시(122630/233740) + 보유 포지션에 대해 WS 0B/0D 스트림 동기화."""
        if self.ws_client is None:
            return
        active_picks = self._collect_merged_active_picks()
        active_set = {it["code"] for it in active_picks}
        with self._strength_lock:
            top5_codes = [c for c in self._top5_codes if c in active_set]
            live_snaps = dict(self._live_strength_snapshots)
        top5_set = set(top5_codes)

        cond_items = sorted(
            active_picks,
            key=lambda x: (
                1 if x["code"] in top5_set else 0,
                self._tier_priority_rank(x.get("catalyst_tier", "BASE")),
                float(live_snaps.get(x["code"], {}).get("effective_score", 0.0) or 0.0),
                float(x.get("daily_5line_score", 0.0) or 0.0),
                float(x.get("leader_score", 0.0) or 0.0),
                self._prune_and_get_accel_3s(x["code"]),
                float(x.get("last_seen", 0.0) or 0.0),
            ),
            reverse=True,
        )
        cond_codes = [it["code"] for it in cond_items]
        pos = self.state.get("position")
        held_code = normalize_code(pos["code"]) if (isinstance(pos, dict) and pos.get("code")) else ""

        ordered: List[str] = []
        seen: Set[str] = set()

        def _push(c: str) -> None:
            nc = normalize_code(c)
            if nc and nc not in seen:
                seen.add(nc)
                ordered.append(nc)

        # 1) 보유 종목(있다면) 또는 실시간 Top 1 후보를 인덱스 0에 배치해 집중 호가 0D 대상 유지
        if held_code:
            _push(held_code)
        elif top5_codes:
            _push(top5_codes[0])
        elif cond_codes:
            _push(cond_codes[0])

        # 2) 코스피/코스닥 지수 프록시(122630, 233740) 항상 0B+0D 구독 핀닝 (Top15 교체 시 해제 금지)
        for proxy_code in MARKET_INDEX_PROXY_CODES:
            _push(proxy_code)

        # 3) 상시 선정된 실시간 체결강도 Top 5 + 현재 활성 대장주를 grp_no='5'(0B+0D)에 우선 고정
        for c in top5_codes:
            _push(c)
        active_leader = normalize_code(self.state.get("active_leader_code", ""))
        if active_leader and active_leader in active_set:
            _push(active_leader)

        # 4) 나머지 조건검색 활성 후보
        for c in cond_codes:
            _push(c)

        if not ordered:
            return
        focus_code = held_code or (top5_codes[0] if top5_codes else (cond_codes[0] if cond_codes else ordered[0]))
        ex_hint = self._get_ws_exchange_hint(now_dt=now_dt)
        try:
            if hasattr(self.ws_client, "sync_top10_stream_sync"):
                self.ws_client.sync_top10_stream_sync(ordered[:15], exchange_hint=ex_hint)
            if focus_code and hasattr(self.ws_client, "subscribe_focus_orderbook_sync"):
                self.ws_client.subscribe_focus_orderbook_sync(focus_code, exchange_hint=ex_hint)
        except Exception as exc:
            logger.debug(f"WS 0B/0D 구독 동기화 예외: {exc}")

    def on_condition_insert(
        self,
        code: str,
        cond_name: str = "",
        price_hint: Optional[float] = None,
        name_hint: str = "",
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
    ) -> bool:
        """
        키움 실시간 조건검색식 편입(CNSR) 콜백 (웹소켓 이벤트루프 블로킹 방지를 위해 무차단 인메모리 처리):
        1) 지수 프록시 ETF(122630/233740) 및 일봉 봇 보유·매수 예정 종목 무조건 제외
        2) code/name 기반 ETF/ETN/스팩/우선주/관리종목 제외
        3) price_hint/실시간 체결가 기반 <1,000원 or 1호가 > max_tick_pct(기본 0.255%) 제외 (가격 미수신 시 run_cycle에서 2차 검증)
        """
        cc = normalize_code(code)
        if not cc or len(cc) != 6 or not cc.isalnum() or cc == "000000":
            return False

        if cc in MARKET_INDEX_PROXY_SET:
            logger.debug(f"🛡️ [지수 프록시 매매 격리 제외] 조건검색 편입({cc}, {cond_name}) 차단")
            return False

        now = now_dt or datetime.now()
        now_ts = float(now_ts if now_ts is not None else (now_dt.timestamp() if now_dt is not None else time.time()))
        if cc in self.load_daily5_excluded_codes(now_dt=now):
            logger.info(f"🛡️ [일봉 봇 격리 제외] 조건검색 편입({cc}, {cond_name}) 차단")
            return False

        if self._is_code_in_exit_or_evict_cooldown(cc, ts=now_ts, allow_breaking=False):
            logger.debug(f"⏳ [재진입·퇴출 쿨다운 차단] {cc} <- '{cond_name}'")
            return False

        nm = str(name_hint or "").strip() or self._name_cache.get(cc, cc)
        if name_hint:
            self._name_cache[cc] = str(name_hint).strip()
        is_bad, bad_reason = is_excluded_instrument(cc, nm)
        if is_bad:
            logger.debug(f"⏭️ [조건검색 제외({bad_reason})] {nm}({cc})")
            return False

        px = float(price_hint or 0.0) or float(self._live_prices.get(cc, 0.0) or 0.0)
        if px > 0:
            self._live_prices[cc] = px
            blocked_pt, tick_pct = self._is_price_or_tick_blocked(px)
            if blocked_pt:
                logger.info(
                    f"⏭️ [유동성·호가 가드 제외] {nm}({cc}) 현재가:{px:,.0f}원, 1호가비율:{tick_pct:.3f}% (기준: >={self.min_price:,.0f}원, <={self.max_tick_pct:g}%)"
                )
                return False

        label = str(cond_name or self.condition_name or "CNSR").strip()
        is_morning = now.time() < self.entry_end_time
        default_src = "MORNING_CNSR" if is_morning else "INTRADAY_CNSR"
        default_evict_at = (
            datetime.combine(now.date(), self.entry_end_time).timestamp()
            if is_morning
            else (now_ts + 900.0)
        )
        with self._cond_lock:
            entry = self.condition_picks.get(cc)
            if entry is None:
                entry = {
                    "code": cc,
                    "name": nm,
                    "cond_names": [label],
                    "active": True,
                    "price": px,
                    "tick_pct": round(calc_tick_pct(px), 4) if px > 0 else 0.0,
                    "first_seen": now_ts,
                    "last_seen": now_ts,
                    "source_stage": default_src,
                    "catalyst_tier": "BASE",
                    "evict_after": default_evict_at,
                    "last_120t_rate": 0.0,
                    "peak_120t_rate": 0.0,
                    "daily_5line_score": 0.0,
                    "daily_5line_tier": "NONE",
                    "news_score": 50,
                    "is_emergency_block": False,
                    "evicted_at": None,
                    "evict_reason": "",
                }
                self.condition_picks[cc] = entry
                logger.info(f"🔔 [조건검색 편입] {nm}({cc}) <- '{label}' (현재가:{px:,.0f}원)")
            else:
                if nm and (entry.get("name") in ("", cc)):
                    entry["name"] = nm
                conds = list(entry.get("cond_names") or [])
                if label and label not in conds:
                    conds.append(label)
                entry["cond_names"] = conds
                entry["active"] = True
                if px > 0:
                    entry["price"] = px
                    entry["tick_pct"] = round(calc_tick_pct(px), 4)
                entry["last_seen"] = now_ts
                entry.setdefault("source_stage", default_src)
                entry.setdefault("catalyst_tier", "BASE")
                entry.setdefault("evict_after", default_evict_at)

        self.stock_cache[cc] = {"name": nm}
        self._ensure_data_manager(cc, name=nm, ref_price=px)
        return True

    def on_condition_delete(self, code: str, cond_name: str = "") -> None:
        """키움 실시간 조건검색 이탈('D') 콜백."""
        cc = normalize_code(code)
        label = str(cond_name or "").strip()
        with self._cond_lock:
            entry = self.condition_picks.get(cc)
            if not entry:
                return
            if label and label in (entry.get("cond_names") or []):
                entry["cond_names"] = [c for c in entry["cond_names"] if c != label]
            if not label or not entry.get("cond_names"):
                entry["active"] = False
            logger.debug(f"🔕 [조건검색 이탈] {entry.get('name', cc)}({cc}) <- '{label}'")

    # -----------------------------------------------------------------------
    # 틱 레코더 (.tmp/tick_cache/YYYYMMDD/{code}_120t.jsonl) & 체결·손익 로그
    # -----------------------------------------------------------------------

    def _append_tick_cache_record(self, code: str, record_type: str, payload: Dict[str, Any], now_dt: Optional[datetime] = None) -> None:
        cc = normalize_code(code)
        if not cc:
            return
        dt = now_dt or datetime.now()
        day_dir = os.path.join(self.tick_cache_dir, dt.strftime("%Y%m%d"))
        file_path = os.path.join(day_dir, f"{cc}_120t.jsonl")
        rec = {
            "record_type": record_type,
            "recorded_at": dt.isoformat(timespec="milliseconds"),
            "code": cc,
            **payload,
        }
        line = json.dumps(rec, ensure_ascii=False)
        with self._rec_lock:
            os.makedirs(day_dir, exist_ok=True)
            with open(file_path, "a", encoding="utf-8") as fp:
                fp.write(line + "\n")

    def _append_trade_log_jsonl(self, record: Dict[str, Any], now_dt: Optional[datetime] = None) -> None:
        dt = now_dt or datetime.now()
        os.makedirs(self.log_dir, exist_ok=True)
        path = os.path.join(self.log_dir, f"scalp_120t_{dt.strftime('%Y%m%d')}.jsonl")
        line = json.dumps(record, ensure_ascii=False)
        with self._rec_lock:
            with open(path, "a", encoding="utf-8") as fp:
                fp.write(line + "\n")

    # -----------------------------------------------------------------------
    # 웹소켓 단일 소유 및 실시간 틱/호가 수신 콜백
    # -----------------------------------------------------------------------

    def _run_accel_process_tick(self, tick_payload: Dict[str, Any]) -> None:
        """TickAccelerationEngine.process_tick을 동기/비동기 어느 스레드에서도 경고 없이 실행."""
        coro = self.accel_engine.process_tick(tick_payload)
        try:
            with self._accel_lock:
                coro.send(None)
        except StopIteration:
            return
        except Exception:
            coro.close()
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self.accel_engine.process_tick(tick_payload))
            except RuntimeError:
                asyncio.run(self.accel_engine.process_tick(tick_payload))

    def _prune_and_get_accel_3s(self, code: str, now_wall_ts: Optional[float] = None) -> float:
        """3초 이상 침묵한 종목의 accel_3s가 마지막 체결 빈도에 고정되는 왜곡을 방지."""
        cc = normalize_code(code)
        if not cc:
            return 0.0
        now_wall = float(now_wall_ts if now_wall_ts is not None else time.time())
        cutoff = now_wall - float(ACCEL_WINDOW_SECONDS)
        with self._accel_lock:
            tick_buffers = getattr(self.accel_engine, "tick_buffers", None)
            if isinstance(tick_buffers, dict) and cc in tick_buffers:
                buf = tick_buffers[cc]
                while buf and buf[0] < cutoff:
                    buf.popleft()
                live_cnt = float(len(buf))
                self.accel_engine.rankings[cc] = live_cnt
                return live_cnt
            return float(self.accel_engine.rankings.get(cc, 0.0) or 0.0)

    def _ensure_data_manager(self, code: str, name: str = "", ref_price: float = 0.0) -> RealtimeDataManager:
        cc = normalize_code(code)
        with self._data_lock:
            dm = self.data_managers.get(cc)
            if dm is None:
                dm = RealtimeDataManager(cc, name or cc, float(ref_price or 0.0))
                self.data_managers[cc] = dm
            return dm

    def on_real_tick(self, tick_data: Dict[str, Any], now_dt: Optional[datetime] = None, now_ts: Optional[float] = None) -> None:
        """웹소켓 주식체결(0B) 틱 처리: ExecutionStrengthEngine + TickAccelerationEngine + DataManager(120틱) + JSONL 레코더."""
        cc = normalize_code(tick_data.get("code", ""))
        if not cc:
            return
        dt = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else time.time())
        price = _abs_float(tick_data.get("price", 0.0))
        qty = int(_abs_float(tick_data.get("qty", 0)))
        if price <= 0 or qty <= 0:
            return

        raw_t = str(tick_data.get("time") or dt.strftime("%H%M%S")).replace(":", "").strip()
        time_hhmmss = raw_t[:6] if len(raw_t) >= 6 and raw_t[:6].isdigit() else dt.strftime("%H%M%S")
        date_s_dedup = dt.strftime("%Y%m%d")
        raw_accum = int(_abs_float(tick_data.get("accum_volume", 0)))
        if raw_accum > 0:
            dedup_key = (date_s_dedup, raw_accum, time_hhmmss)
            if self._last_tick_dedup.get(cc) == dedup_key:
                return
            self._last_tick_dedup[cc] = dedup_key

        self._live_prices[cc] = price
        self._last_ws_tick_ts[cc] = ts

        # 시장 지수 프록시(122630/233740) 0B 체결은 MarketIndexFilter로만 전달해 매매 엔진과 완전 격리
        if cc in MARKET_INDEX_PROXY_SET:
            self.market_index_filter.on_tick(
                cc,
                price=price,
                volume=qty,
                now_dt=dt,
                now_ts=ts,
                time_hhmmss=time_hhmmss,
            )
            return

        self._append_tick_cache_record(cc, "0B", tick_data, now_dt=dt)

        date_s = dt.strftime("%Y%m%d")
        tick_t = dt.time()
        if len(time_hhmmss) == 6 and time_hhmmss.isdigit():
            try:
                tick_t = dtime(int(time_hhmmss[0:2]), int(time_hhmmss[2:4]), int(time_hhmmss[4:6]))
            except ValueError:
                tick_t = dt.time()
        if dtime(9, 0, 0) <= tick_t < self.opening_range_end_time:
            self._record_opening_range_tick(cc, price=price, date_s=date_s)

        completed_bar_copy: Optional[Dict[str, Any]] = None
        rate_pm = 0.0
        with self._data_lock:
            accum_vol = int(_abs_float(tick_data.get("accum_volume", 0)))
            if accum_vol <= 0:
                accum_vol = self._synthetic_accum_vol.get(cc, 0) + qty
            self._synthetic_accum_vol[cc] = accum_vol

            vw_st = self._stock_vwap_state.get(cc)
            if vw_st is None or vw_st.get("date") != date_s:
                vw_st = {"date": date_s, "cum_pv": 0.0, "cum_vol": 0, "ticks": 0}
                self._stock_vwap_state[cc] = vw_st
            vw_st["cum_pv"] += price * qty
            vw_st["cum_vol"] += qty
            vw_st["ticks"] = int(vw_st.get("ticks", 0) or 0) + 1

            dm = self._ensure_data_manager(cc, name=str(self.stock_cache.get(cc, {}).get("name") or cc), ref_price=price)
            prev_len = len(dm.candles_120t)
            prev_tail_time = dm.candles_120t[-1]["time"] if prev_len > 0 else None
            dm.process_realtime_tick(
                current_price=price,
                volume=qty,
                volume_power=float(tick_data.get("gangdo", 100.0) or 100.0),
                time_str=time_hhmmss,
                date_str=date_s,
            )

            cur_len = len(dm.candles_120t)
            if cur_len > 0:
                latest_bar = dm.candles_120t[-1]
                completed = (cur_len > prev_len) or (
                    prev_len == dm.candles_120t.maxlen and latest_bar.get("time") != prev_tail_time
                )
                if completed:
                    completed_bar_copy = dict(latest_bar)
                    self._ws_bar_count[cc] = int(self._ws_bar_count.get(cc, 0)) + 1
                    ts_q = self._bar_120t_ts.get(cc)
                    if ts_q is None:
                        ts_q = deque(maxlen=20)
                        self._bar_120t_ts[cc] = ts_q
                    ts_q.append(ts)
                    if len(ts_q) >= 5:
                        span_min = max((ts_q[-1] - ts_q[-5]) / 60.0, 1e-3)
                        rate_pm = 4.0 / span_min

            hist = self._raw_ticks_recent.setdefault(cc, [])
            hist.append({
                "time": f"{dt.strftime('%Y-%m-%d')} {time_hhmmss[:2]}:{time_hhmmss[2:4]}:{time_hhmmss[4:6]}",
                "close": price,
                "price": price,
                "volume": qty,
                "ts": ts,
            })
            if len(hist) > 240:
                del hist[:-240]

        tick_for_engines = {
            **tick_data,
            "code": cc,
            "price": price,
            "qty": qty,
            "accum_volume": accum_vol,
            "time": time_hhmmss,
        }
        v_ref = float(self._v_ref_cache.get(cc, 20_000_000.0))
        is_nxt = self._is_nxt_session(dt, tick_exchange=tick_data.get("exchange"))
        self.strength_engine.on_tick(tick_for_engines, v_ref_1m=v_ref, now_ts=ts, is_nxt=is_nxt)
        self._run_accel_process_tick(tick_for_engines)

        if completed_bar_copy is not None:
            self._append_tick_cache_record(cc, "120t_bar", completed_bar_copy, now_dt=dt)
            with self._cond_lock:
                for pool in (self.condition_picks, self.priority_picks):
                    ent = pool.get(cc)
                    if ent is not None:
                        ent["last_seen"] = ts
                        if rate_pm > 0:
                            ent["last_120t_rate"] = round(rate_pm, 3)
                            ent["peak_120t_rate"] = round(max(float(ent.get("peak_120t_rate", 0.0) or 0.0), rate_pm), 3)

    def on_orderbook(self, ob_data: Dict[str, Any], now_dt: Optional[datetime] = None, now_ts: Optional[float] = None) -> None:
        """웹소켓 호가잔량(0D) 수신 처리 및 JSONL 레코딩."""
        cc = normalize_code(ob_data.get("code", ""))
        if not cc:
            return
        dt = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else time.time())
        self._append_tick_cache_record(cc, "0D", ob_data, now_dt=dt)
        self.strength_engine.on_orderbook(
            cc,
            ask1=_abs_float(ob_data.get("ask1", 0.0)),
            bid1=_abs_float(ob_data.get("bid1", 0.0)),
            now_ts=ts,
            ask1_vol=_abs_float(ob_data.get("ask1_vol", 0.0)),
            bid1_vol=_abs_float(ob_data.get("bid1_vol", 0.0)),
            total_ask_vol=_abs_float(ob_data.get("total_ask_vol", 0.0)),
            total_bid_vol=_abs_float(ob_data.get("total_bid_vol", 0.0)),
            is_nxt=self._is_nxt_session(dt, tick_exchange=ob_data.get("exchange")),
        )

    def _start_ws_daemon(self) -> None:
        if not self.enable_ws or not HAS_WS or KiwoomWebSocketClient is None:
            return
        if self.ws_thread is not None and self.ws_thread.is_alive():
            return

        def _ws_worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                shared_tm = getattr(getattr(self.api, "real_client", None), "token_manager", None)
                self.ws_client = KiwoomWebSocketClient(
                    target_condition_name=self.condition_name,
                    on_insert=self.on_condition_insert,
                    on_delete=self.on_condition_delete,
                    on_real_tick=self.on_real_tick,
                    on_orderbook=self.on_orderbook,
                    token_manager=shared_tm,
                )
                loop.run_until_complete(self.ws_client.run())
            except Exception as exc:
                logger.error(f"120틱 단타 웹소켓 데몬 예외: {exc}")
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

        self.ws_thread = threading.Thread(target=_ws_worker, name="Scalp120tWSDaemon", daemon=True)
        self.ws_thread.start()

    def _stop_ws_daemon(self) -> None:
        if self.ws_client is not None:
            try:
                self.ws_client.keep_running = False
                loop = getattr(self.ws_client, "_loop", None)
                if loop and not loop.is_closed():
                    asyncio.run_coroutine_threadsafe(self.ws_client.disconnect(), loop)
            except Exception:
                pass

    def _strength_worker_loop(self) -> None:
        """grp_no='5' 감시 풀(최대 13종목)의 체결강도를 백그라운드에서 상시 측정하고 Top 5를 유지."""
        while not self.should_stop and not self._strength_stop_event.is_set():
            t0 = time.time()
            try:
                now_dt = datetime.now()
                self.refresh_watch_pool_strength(now_dt=now_dt, now_ts=t0, allow_rest_seed=True)
                self._sync_ws_subscriptions(now_dt=now_dt)
            except Exception as exc:
                logger.debug(f"실시간 Top 5 체결강도 워커 예외: {exc}")
            elapsed = time.time() - t0
            wait_sec = max(0.2, self.strength_worker_interval_sec - elapsed)
            if self._strength_stop_event.wait(wait_sec):
                break

    def _start_strength_worker(self) -> None:
        if not self.enable_strength_worker:
            return
        if self.strength_thread is not None and self.strength_thread.is_alive():
            return
        self._strength_stop_event.clear()
        self.strength_thread = threading.Thread(
            target=self._strength_worker_loop,
            name="Scalp120tStrengthWorker",
            daemon=True,
        )
        self.strength_thread.start()

    def _stop_strength_worker(self) -> None:
        self._strength_stop_event.set()
        if self.strength_thread is not None and self.strength_thread.is_alive():
            try:
                self.strength_thread.join(timeout=2.0)
            except Exception:
                pass

    def _seed_ka10003_if_needed(self, code: str, now_dt: Optional[datetime] = None) -> None:
        cc = normalize_code(code)
        if cc in self._ka10003_seeded:
            return
        if now_dt and is_rest_quiet_window(now_dt):
            return
        rc = getattr(self.api, "real_client", None)
        ticks = None
        with self._api_lock:
            try:
                if hasattr(self.api, "get_recent_ticks_ka10003"):
                    ticks = self.api.get_recent_ticks_ka10003(cc, limit=80)
                elif rc is not None and hasattr(rc, "get_recent_ticks_ka10003"):
                    ticks = rc.get_recent_ticks_ka10003(cc, limit=80)
            except Exception:
                ticks = None
        if ticks:
            ts = now_dt.timestamp() if now_dt else time.time()
            self.strength_engine.seed_from_ka10003(
                cc,
                ticks,
                v_ref_1m=float(self._v_ref_cache.get(cc, 20_000_000.0)),
                now_ts=ts,
                is_nxt=self._is_nxt_session(now_dt),
            )
            self._ka10003_seeded.add(cc)

    # -----------------------------------------------------------------------
    # 차트 조회 래퍼 (TTL 캐시 + REST 휴지기 방어 + 로컬 120틱 폴백)
    # -----------------------------------------------------------------------

    def _get_cached_df(self, cache: Dict[str, Tuple[float, pd.DataFrame]], code: str, ttl_sec: float, fetcher) -> pd.DataFrame:
        cc = normalize_code(code)
        now_t = time.time()
        hit = cache.get(cc)
        if hit is not None and (now_t - hit[0]) <= ttl_sec:
            return hit[1]
        if is_rest_quiet_window():
            return hit[1] if hit is not None else pd.DataFrame()
        df = pd.DataFrame()
        with self._api_lock:
            try:
                df = _normalize_candle_df(fetcher(cc))
            except Exception as exc:
                logger.debug(f"[{cc}] 차트 조회 예외: {exc}")
        if not df.empty:
            cache[cc] = (now_t, df)
            return df
        return hit[1] if hit is not None else pd.DataFrame()

    def _get_daily_df(self, code: str) -> pd.DataFrame:
        if not hasattr(self.api, "get_daily_candles"):
            return pd.DataFrame()
        return self._get_cached_df(self._daily_cache, code, ttl_sec=60.0, fetcher=self.api.get_daily_candles)

    def _get_2m_df(self, code: str) -> pd.DataFrame:
        if hasattr(self.api, "get_2m_candles"):
            return self._get_cached_df(self._m2_cache, code, ttl_sec=45.0, fetcher=self.api.get_2m_candles)
        return pd.DataFrame()

    def _update_v_ref_cache_from_df(self, code: str, df_1m: Optional[pd.DataFrame]) -> Optional[float]:
        cc = normalize_code(code)
        if not cc or df_1m is None or df_1m.empty:
            return self._v_ref_cache.get(cc)
        try:
            norm_df = _normalize_candle_df(df_1m)
            if norm_df is not None and not norm_df.empty:
                res = compute_v_ref_1m(norm_df)
                v_ref_raw = res[0] if isinstance(res, (tuple, list)) else res
                v_ref = float(v_ref_raw or 0.0)
                if v_ref > 0:
                    self._v_ref_cache[cc] = v_ref
                    return v_ref
        except Exception:
            pass
        return self._v_ref_cache.get(cc)

    def _get_1m_df(self, code: str) -> pd.DataFrame:
        if hasattr(self.api, "get_1m_candles"):
            df = self._get_cached_df(self._m1_cache, code, ttl_sec=45.0, fetcher=self.api.get_1m_candles)
            if df is not None and not df.empty:
                self._update_v_ref_cache_from_df(code, df)
            return df
        return pd.DataFrame()

    def _seed_dm_120t_from_df(self, code: str, df_120t: pd.DataFrame, force_reseed: bool = False) -> None:
        """REST 120틱 과거 봉을 RealtimeDataManager 버퍼에 적재해 이후 WS 틱만으로 봉을 연장합니다."""
        cc = normalize_code(code)
        df_c = _normalize_candle_df(df_120t)
        if df_c.empty:
            return
        nm = self._name_cache.get(cc, cc)
        last_px = float(df_c["close"].iloc[-1]) if "close" in df_c.columns else 0.0
        with self._data_lock:
            dm = self._ensure_data_manager(cc, name=nm, ref_price=last_px)
            if (not force_reseed) and len(dm.candles_120t) >= 120:
                return
            tail = df_c.tail(min(400, len(df_c)))
            bars: List[Dict[str, Any]] = []
            for seq_i, (idx_row, row) in enumerate(tail.iterrows(), start=1):
                c_px = float(row.get("close", 0.0) or 0.0)
                if not np.isfinite(c_px) or c_px <= 0:
                    continue
                t_val = row.get("time", "") if "time" in tail.columns else ""
                if not str(t_val).strip():
                    t_val = str(idx_row)
                bars.append({
                    "time": str(t_val),
                    "open": float(row.get("open", c_px) or c_px),
                    "high": float(row.get("high", c_px) or c_px),
                    "low": float(row.get("low", c_px) or c_px),
                    "close": c_px,
                    "volume": int(float(row.get("volume", 0) or 0)),
                    "bar_seq": seq_i,
                    "is_forming": False,
                })
            if bars:
                dm.candles_120t.clear()
                dm.current_120t_buffer.clear()
                dm.seed_initial_data([], [], [], [], past_120t=bars)
                self._rest_120t_seeded.add(cc)

    def _get_120t_df(self, code: str) -> pd.DataFrame:
        """WS 로컬 120틱 버퍼(candles_120t>=120)를 최우선 사용하고, 초기 부족·WS 미구독 이탈 시 REST ka10079로 적재/갱신."""
        cc = normalize_code(code)
        with self._data_lock:
            dm = self.data_managers.get(cc)
            local_bars = dm.get_completed_and_current_120t_candles() if dm is not None else []
        no_rest_api = not hasattr(self.api, "get_120t_candles")
        ws_connected = (self.ws_client is not None) and bool(getattr(self.ws_client, "connected", True))
        ws_subscribed = True if (no_rest_api or not ws_connected) else self._is_code_ws_0b_subscribed(cc)
        if dm is not None:
            ws_native_ready = self._ws_bar_count.get(cc, 0) >= 120
            seeded_cached = (cc in self._rest_120t_seeded) and (cc in self._t120_cache)
            if local_bars and (len(local_bars) >= 120 or no_rest_api) and (ws_native_ready or seeded_cached or no_rest_api) and ws_subscribed:
                df_ws = _normalize_candle_df(pd.DataFrame(local_bars))
                if not df_ws.empty and (cc in self._t120_cache):
                    self._t120_cache[cc] = (self._t120_cache[cc][0], df_ws)
                return df_ws

        df_rest = pd.DataFrame()
        if hasattr(self.api, "get_120t_candles"):
            df_rest = self._get_cached_df(
                self._t120_cache, cc, ttl_sec=self.t120_rest_ttl_sec, fetcher=self.api.get_120t_candles
            )
        if not df_rest.empty:
            self._seed_dm_120t_from_df(cc, df_rest, force_reseed=(not ws_subscribed))
            return df_rest
        if local_bars:
            return _normalize_candle_df(pd.DataFrame(local_bars))
        return pd.DataFrame()

    @staticmethod
    def _resample_to_60m_df(df_sub: Optional[pd.DataFrame]) -> pd.DataFrame:
        """하위 분봉(30분/5분/1분) DataFrame을 60분봉 OHLCV DataFrame으로 리샘플링합니다."""
        src = _normalize_candle_df(df_sub)
        if src.empty or "close" not in src.columns:
            return pd.DataFrame()
        if not isinstance(src.index, pd.DatetimeIndex):
            if "time" not in src.columns:
                return pd.DataFrame()
            src = src.copy()
            src["_dt"] = pd.to_datetime(src["time"], errors="coerce")
            src = src.dropna(subset=["_dt"]).set_index("_dt")
        if src.empty:
            return pd.DataFrame()
        src = src.sort_index()
        agg_spec: Dict[str, str] = {"close": "last"}
        if "open" in src.columns:
            agg_spec["open"] = "first"
        if "high" in src.columns:
            agg_spec["high"] = "max"
        if "low" in src.columns:
            agg_spec["low"] = "min"
        if "volume" in src.columns:
            agg_spec["volume"] = "sum"
        res = src.resample("60min").agg(agg_spec).dropna(subset=["close"])
        if res.empty:
            return pd.DataFrame()
        res = res.reset_index().rename(columns={"index": "time", "_dt": "time"})
        if "time" not in res.columns:
            res["time"] = res.iloc[:, 0]
        res["time"] = pd.to_datetime(res["time"]).dt.strftime("%Y-%m-%d %H:%M:%S")
        res["is_forming"] = False
        return _normalize_candle_df(res)

    def _get_60m_df(self, code: str, df_5m: Optional[pd.DataFrame] = None) -> pd.DataFrame:
        """REST 60분봉(ka10080, TTL 120초)을 조회하고, 미지원/공백 시 30분·5분봉을 60분봉으로 폴백 리샘플링합니다."""
        cc = normalize_code(code)
        df_rest = pd.DataFrame()
        if hasattr(self.api, "get_60m_candles"):
            df_rest = self._get_cached_df(
                self._m60_cache, cc, ttl_sec=self.m60_rest_ttl_sec, fetcher=self.api.get_60m_candles
            )
        if df_rest.empty and hasattr(self.api, "get_30m_candles"):
            df_30m = self._get_cached_df(
                self._m30_cache, cc, ttl_sec=self.m60_rest_ttl_sec, fetcher=self.api.get_30m_candles
            )
            if not df_30m.empty:
                df_rest = self._resample_to_60m_df(df_30m)
        if df_rest.empty:
            src_5m = df_5m if (df_5m is not None and not _normalize_candle_df(df_5m).empty) else self._m5_cache.get(cc, (0.0, None))[1]
            if src_5m is not None and not _normalize_candle_df(src_5m).empty:
                df_rest = self._resample_to_60m_df(src_5m)
        return df_rest

    @staticmethod
    def _extract_5m_bucket_keys(df_work: pd.DataFrame, fallback_ymd: str = "") -> pd.Series:
        """5분봉 행별 고유 5분 버킷 식별키('YYYYMMDD_HHMM' 또는 'HHMM') 생성."""
        if df_work is None or df_work.empty:
            return pd.Series([], dtype="string")
        if "time" in df_work.columns:
            raw_t = df_work["time"]
        elif isinstance(df_work.index, pd.DatetimeIndex):
            raw_t = pd.Series(df_work.index, index=df_work.index)
        else:
            return pd.Series([f"idx#{i}" for i in range(len(df_work))], index=df_work.index, dtype="string")

        if pd.api.types.is_datetime64_any_dtype(raw_t):
            dt_s = raw_t
            return dt_s.dt.floor("5min").dt.strftime("%Y%m%d_%H%M").astype("string")

        s = raw_t.astype("string").str.strip()
        dt_out = pd.Series(pd.NaT, index=df_work.index, dtype="datetime64[ns]")
        digits14 = s.str.fullmatch(r"\d{14}")
        if digits14.any():
            dt_out.loc[digits14] = pd.to_datetime(s[digits14], format="%Y%m%d%H%M%S", errors="coerce")
        rest = dt_out.isna() & s.notna() & (~s.str.fullmatch(r"\d{4,6}"))
        if rest.any():
            dt_out.loc[rest] = pd.to_datetime(s[rest], errors="coerce")

        keys = pd.Series("", index=df_work.index, dtype="string")
        ok = dt_out.notna()
        if ok.any():
            keys.loc[ok] = dt_out.loc[ok].dt.floor("5min").dt.strftime("%Y%m%d_%H%M").astype("string")

        rem = ~ok
        if rem.any():
            hhmmss = to_hhmmss(s.loc[rem])
            ymd_prefix = f"{fallback_ymd}_" if fallback_ymd else ""
            for idx_i, hv in hhmmss.items():
                if pd.notna(hv):
                    hi = int(hv)
                    hh = (hi // 10000) % 24
                    mm = ((hi // 100) % 100) // 5 * 5
                    keys.loc[idx_i] = f"{ymd_prefix}{hh:02d}{mm:02d}"
                else:
                    keys.loc[idx_i] = f"raw:{str(s.loc[idx_i])}"
        return keys

    @classmethod
    def _stable_5m_bar_key(cls, df_work: Optional[pd.DataFrame]) -> str:
        """5분봉 최신 봉의 고정 버킷 식별자(진행 중 재오더/종목간 충돌 방지)."""
        if df_work is None or df_work.empty:
            return ""
        if "start_time" in df_work.columns and str(df_work["start_time"].iloc[-1]).strip():
            return str(df_work["start_time"].iloc[-1]).strip()
        keys = cls._extract_5m_bucket_keys(df_work.iloc[-1:])
        return str(keys.iloc[-1]) if not keys.empty and str(keys.iloc[-1]).strip() else cls._stable_120t_bar_key(df_work)

    @classmethod
    def _merge_live_5m_df(cls, df_rest: pd.DataFrame, local_bars: List[Dict[str, Any]]) -> pd.DataFrame:
        """REST 5분봉 과거 이력(15일)과 WS 실시간 5분봉(완성+형성중)을 5분 버킷 기준으로 병합합니다."""
        rest_c = _normalize_candle_df(df_rest)
        ws_c = _normalize_candle_df(pd.DataFrame(local_bars)) if local_bars else pd.DataFrame()
        if ws_c.empty:
            return rest_c
        if rest_c.empty:
            return ws_c

        rest_work = rest_c.copy()
        if "is_forming" not in rest_work.columns:
            rest_work["is_forming"] = False
        ws_work = ws_c.copy()
        if "is_forming" not in ws_work.columns:
            ws_work["is_forming"] = False

        # fallback_ymd 추출 (WS 봉이 HHMMSS만 갖는 경우 대비)
        fallback_ymd = ""
        rest_keys = cls._extract_5m_bucket_keys(rest_work)
        valid_rest_keys = [str(k) for k in rest_keys if "_" in str(k) and len(str(k).split("_")[0]) == 8]
        if valid_rest_keys:
            fallback_ymd = valid_rest_keys[-1].split("_")[0]

        ws_keys = cls._extract_5m_bucket_keys(ws_work, fallback_ymd=fallback_ymd)
        rest_work["_t5_key"] = rest_keys
        ws_work["_t5_key"] = ws_keys

        merged = pd.concat([rest_work, ws_work], ignore_index=True, sort=False)
        merged = merged[merged["_t5_key"].astype(str).str.len() > 0].copy()
        if merged.empty:
            return ws_work.drop(columns=["_t5_key"], errors="ignore")
        merged = merged.drop_duplicates(subset=["_t5_key"], keep="last")
        merged = merged.sort_values(by="_t5_key", kind="mergesort").reset_index(drop=True)
        return merged.drop(columns=["_t5_key"], errors="ignore")

    def _seed_dm_5m_from_df(self, code: str, df_5m: pd.DataFrame) -> None:
        """REST 5분봉 이력을 RealtimeDataManager.candles_5m 버퍼에 초기 시딩합니다."""
        cc = normalize_code(code)
        df_c = _normalize_candle_df(df_5m)
        if df_c.empty or "close" not in df_c.columns:
            return
        nm = self._name_cache.get(cc, cc)
        last_px = float(df_c["close"].iloc[-1])
        with self._data_lock:
            dm = self._ensure_data_manager(cc, name=nm, ref_price=last_px)
            if len(dm.candles_5m) >= 65 and cc in self._rest_5m_seeded:
                return
            tail = df_c.tail(min(600, len(df_c)))
            bars: List[Dict[str, Any]] = []
            for idx_row, row in tail.iterrows():
                c_px = float(row.get("close", 0.0) or 0.0)
                if not np.isfinite(c_px) or c_px <= 0:
                    continue
                t_val = row.get("time", "") if "time" in tail.columns else ""
                if not str(t_val).strip():
                    t_val = str(idx_row)
                bars.append({
                    "time": str(t_val),
                    "open": float(row.get("open", c_px) or c_px),
                    "high": float(row.get("high", c_px) or c_px),
                    "low": float(row.get("low", c_px) or c_px),
                    "close": c_px,
                    "volume": int(float(row.get("volume", 0) or 0)),
                    "is_forming": False,
                })
            if bars:
                dm.candles_5m.clear()
                dm.candles_5m.extend(bars)
                self._rest_5m_seeded.add(cc)

    @staticmethod
    def _resample_1m_to_5m_df(df_1m: Optional[pd.DataFrame]) -> pd.DataFrame:
        """1분봉 DataFrame을 5분봉 OHLCV DataFrame으로 리샘플링합니다."""
        df1 = _normalize_candle_df(df_1m)
        if df1.empty or "close" not in df1.columns:
            return pd.DataFrame()
        work = df1.copy()
        if isinstance(work.index, pd.DatetimeIndex):
            dt_idx = work.index
        elif "time" in work.columns:
            dt_idx = pd.to_datetime(work["time"], errors="coerce")
            if dt_idx.isna().all():
                dt_idx = pd.to_datetime(work["time"].astype(str), format="%Y%m%d%H%M%S", errors="coerce")
        else:
            return pd.DataFrame()
        valid = dt_idx.notna()
        if not valid.any():
            return pd.DataFrame()
        work = work.loc[valid].copy()
        work.index = dt_idx[valid]
        work = work.sort_index()
        o_col = work["open"] if "open" in work.columns else work["close"]
        h_col = work["high"] if "high" in work.columns else work["close"]
        l_col = work["low"] if "low" in work.columns else work["close"]
        v_col = work["volume"] if "volume" in work.columns else pd.Series(0, index=work.index)
        df_tmp = pd.DataFrame({"open": o_col, "high": h_col, "low": l_col, "close": work["close"], "volume": v_col}, index=work.index)
        res = df_tmp.resample("5min", label="left", closed="left").agg({
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }).dropna(subset=["close"])
        if res.empty:
            return pd.DataFrame()
        res = res.reset_index().rename(columns={"index": "time"})
        if "time" not in res.columns:
            res["time"] = res.iloc[:, 0]
        res["time"] = pd.to_datetime(res["time"]).dt.strftime("%Y-%m-%d %H:%M:%S")
        res["is_forming"] = False
        return _normalize_candle_df(res)

    def _get_5m_df(self, code: str) -> pd.DataFrame:
        """15일치 REST 5분봉(ka10080) 이력과 WS 실시간 5분봉(candles_5m + current_5m_candle)을 병합 반환."""
        cc = normalize_code(code)
        with self._data_lock:
            dm = self.data_managers.get(cc)
            local_bars = dm.get_completed_and_current_5m_candles() if (dm is not None and hasattr(dm, "get_completed_and_current_5m_candles")) else []

        df_rest = pd.DataFrame()
        if hasattr(self.api, "get_5m_candles"):
            df_rest = self._get_cached_df(
                self._m5_cache, cc, ttl_sec=self.m5_rest_ttl_sec, fetcher=self.api.get_5m_candles
            )
        if df_rest.empty and hasattr(self.api, "get_1m_candles"):
            df_1m = self._get_1m_df(cc)
            if not df_1m.empty:
                df_rest = self._resample_1m_to_5m_df(df_1m)

        if not df_rest.empty:
            self._seed_dm_5m_from_df(cc, df_rest)
            return self._merge_live_5m_df(df_rest, local_bars)
        if local_bars:
            return _normalize_candle_df(pd.DataFrame(local_bars))
        return pd.DataFrame()

    @staticmethod
    def _resample_to_60m_df(df_sub: Optional[pd.DataFrame]) -> pd.DataFrame:
        """하위 분봉(30분/5분/1분) DataFrame을 60분봉 OHLCV DataFrame으로 리샘플링합니다."""
        src = _normalize_candle_df(df_sub)
        if src.empty or "close" not in src.columns:
            return pd.DataFrame()
        if not isinstance(src.index, pd.DatetimeIndex):
            if "time" not in src.columns:
                return pd.DataFrame()
            src = src.copy()
            src["_dt"] = pd.to_datetime(src["time"], errors="coerce")
            src = src.dropna(subset=["_dt"]).set_index("_dt")
        if src.empty:
            return pd.DataFrame()
        src = src.sort_index()
        agg_spec: Dict[str, str] = {"close": "last"}
        if "open" in src.columns:
            agg_spec["open"] = "first"
        if "high" in src.columns:
            agg_spec["high"] = "max"
        if "low" in src.columns:
            agg_spec["low"] = "min"
        if "volume" in src.columns:
            agg_spec["volume"] = "sum"
        res = src.resample("60min").agg(agg_spec).dropna(subset=["close"])
        if res.empty:
            return pd.DataFrame()
        res = res.reset_index().rename(columns={"index": "time", "_dt": "time"})
        if "time" not in res.columns:
            res["time"] = res.iloc[:, 0]
        res["time"] = pd.to_datetime(res["time"]).dt.strftime("%Y-%m-%d %H:%M:%S")
        res["is_forming"] = False
        return _normalize_candle_df(res)

    def _get_60m_df(self, code: str, df_5m: Optional[pd.DataFrame] = None) -> pd.DataFrame:
        """REST 60분봉(ka10080, TTL 120초)을 조회하고, 미지원/공백 시 30분·5분봉을 60분봉으로 폴백 리샘플링합니다."""
        cc = normalize_code(code)
        df_rest = pd.DataFrame()
        if hasattr(self.api, "get_60m_candles"):
            df_rest = self._get_cached_df(
                self._m60_cache, cc, ttl_sec=self.m60_rest_ttl_sec, fetcher=self.api.get_60m_candles
            )
        if df_rest.empty and hasattr(self.api, "get_30m_candles"):
            df_30m = self._get_cached_df(
                self._m30_cache, cc, ttl_sec=self.m60_rest_ttl_sec, fetcher=self.api.get_30m_candles
            )
            if not df_30m.empty:
                df_rest = self._resample_to_60m_df(df_30m)
        if df_rest.empty:
            src_5m = df_5m if (df_5m is not None and not _normalize_candle_df(df_5m).empty) else self._m5_cache.get(cc, (0.0, None))[1]
            if src_5m is not None and not _normalize_candle_df(src_5m).empty:
                df_rest = self._resample_to_60m_df(src_5m)
        return df_rest

    def _get_daily_5line_eval(
        self,
        code: str,
        current_price: Optional[float] = None,
        now_dt: Optional[datetime] = None,
        df_daily: Optional[pd.DataFrame] = None,
    ) -> Dict[str, Any]:
        """일봉 급등관문고가선 돌파 + 기준선/세력선 돌파·준비 우선순위 점수 조회(60초 캐시)."""
        cc = normalize_code(code)
        now = now_dt or datetime.now()
        now_t = now.timestamp()
        hit = self._daily_5line_cache.get(cc)
        if hit is not None and (now_t - hit[0]) <= 60.0:
            return hit[1]
        df_d = df_daily if (df_daily is not None and not df_daily.empty) else self._get_daily_df(cc)
        res = evaluate_daily_5lines_priority(
            df_d,
            current_price=current_price,
            as_of_date=now.strftime("%Y%m%d"),
        )
        self._daily_5line_cache[cc] = (now_t, res)
        with self._cond_lock:
            for pool in (self.condition_picks, self.priority_picks):
                ent = pool.get(cc)
                if ent is not None:
                    ent["daily_5line_score"] = float(res.get("score", 0.0) or 0.0)
                    ent["daily_5line_tier"] = str(res.get("tier", "NONE") or "NONE")
        return res

    def _cleanup_evicted_symbol(self, code: str, reason: str, now_ts: float) -> None:
        """비보유 퇴출 종목의 인메모리 버퍼를 정리하고 WS grp_no='3' 0B 구독 슬롯을 회수합니다."""
        cc = normalize_code(code)
        self._evicted_cooldowns[cc] = float(now_ts) + 1800.0
        with self._cond_lock:
            for pool in (self.condition_picks, self.priority_picks):
                ent = pool.get(cc)
                if ent is not None:
                    ent["active"] = False
                    ent["evicted_at"] = now_ts
                    ent["evict_reason"] = reason
        with self._data_lock:
            self.data_managers.pop(cc, None)
        self._raw_ticks_recent.pop(cc, None)
        self._stock_vwap_state.pop(cc, None)
        self._bar_120t_ts.pop(cc, None)
        self._ws_bar_count.pop(cc, None)
        self._last_ws_tick_ts.pop(cc, None)
        self._last_tick_dedup.pop(cc, None)
        self._t120_cache.pop(cc, None)
        self._rest_120t_seeded.discard(cc)
        self._m60_cache.pop(cc, None)
        self._m30_cache.pop(cc, None)
        self._m5_cache.pop(cc, None)
        self._rest_5m_seeded.discard(cc)
        with self._strength_lock:
            self._live_strength_snapshots.pop(cc, None)
            self._top5_codes = [c for c in self._top5_codes if c != cc]
            self.top5_strength_picks = [p for p in self.top5_strength_picks if p.get("code") != cc]
        if self.ws_client is not None and hasattr(self.ws_client, "unsubscribe_real_tick_sync"):
            try:
                self.ws_client.unsubscribe_real_tick_sync([cc])
            except Exception as exc:
                logger.debug(f"[{cc}] WS UNREG 예외: {exc}")

    def _evict_stale_candidates(self, now_dt: Optional[datetime] = None, now_ts: Optional[float] = None) -> List[str]:
        """
        오전 10:00 이후 유동성이 식어 120틱 횡보 손절을 유발하는 비보유 후보를 자동 퇴출합니다.
        보유 포지션(position) 및 지수 프록시(122630/233740)는 절대 퇴출하지 않습니다.
        """
        if not self.enable_eviction:
            return []
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())
        t = now.time()
        if t < self.eviction_start_time:
            return []

        pos = self.state.get("position")
        held_code = normalize_code(pos.get("code", "")) if isinstance(pos, dict) else ""
        is_lunch = dtime(11, 30, 0) <= t < dtime(13, 30, 0)
        is_after = t >= dtime(15, 40, 0)
        stagnation_limit_sec = 360.0 if is_after else (240.0 if is_lunch else 180.0)
        after_open_ts = (
            datetime.combine(now.date(), dtime(15, 40, 0)).timestamp()
            if is_after
            else 0.0
        )

        with self._cond_lock:
            candidates: Dict[str, Dict[str, Any]] = {}
            for src in (self.condition_picks, self.priority_picks):
                for c, info in src.items():
                    nc = normalize_code(c)
                    if not info.get("active") or nc in MARKET_INDEX_PROXY_SET or (held_code and nc == held_code):
                        continue
                    candidates.setdefault(nc, dict(info))

        evicted: List[str] = []
        for cc, info in candidates.items():
            first_seen = float(info.get("first_seen", ts) or ts)
            if (ts - first_seen) < 180.0:
                continue

            ts_q = self._bar_120t_ts.get(cc)
            if ts_q and len(ts_q) >= 5:
                span_min = max((ts_q[-1] - ts_q[-5]) / 60.0, 1e-3)
                bar_rate = 4.0 / span_min
            else:
                bar_rate = float(info.get("last_120t_rate", 0.0) or 0.0)
            peak_rate = max(float(info.get("peak_120t_rate", 0.0) or 0.0), bar_rate)
            last_bar_ts = float(ts_q[-1]) if (ts_q and len(ts_q) > 0) else first_seen
            if is_after and after_open_ts > 0 and last_bar_ts < after_open_ts:
                # 15:30~15:40 애프터 전환 휴지기 동안 발생한 공백은 유동성 정체 시간에서 제외
                last_bar_ts = max(last_bar_ts, after_open_ts)

            is_nxt_evict = self._is_nxt_session(now)
            metrics = self.strength_engine.evaluate_entry_strength(
                cc,
                df_1m=None,
                v_ref_1m=self._v_ref_cache.get(cc),
                is_nxt=is_nxt_evict,
                now_ts=ts,
                enforce_min_turnover=False,
                mutate_state=False,
            )
            _, _, _, rho_t = get_session_info(ts, is_nxt=is_nxt_evict)
            v_3m = float(metrics.get("v_3m", 0.0) or 0.0)
            act_3m = float(metrics.get("activity_3m", 0.0) or 0.0)
            rvp_60s = float(metrics.get("rvp_60s", 0.0) or 0.0)
            accel_3s = float(self.accel_engine.rankings.get(cc, 0.0) or 0.0)

            today_ymd = now.strftime("%Y%m%d")
            m1_entry = self._m1_cache.get(cc)
            df_1m_cached = m1_entry[1] if m1_entry is not None else None
            _, vwap_val = self._extract_today_df1_and_vwap(df_1m_cached, today_ymd)
            if vwap_val <= 0:
                vw_st = self._stock_vwap_state.get(cc)
                if vw_st and vw_st.get("date") == today_ymd and float(vw_st.get("cum_vol", 0) or 0) > 0:
                    ticks_cnt = vw_st.get("ticks")
                    if ticks_cnt is None or int(ticks_cnt) >= 20:
                        vwap_val = float(vw_st["cum_pv"]) / float(vw_st["cum_vol"])
            cur_px = float(self._live_prices.get(cc, 0.0) or info.get("price", 0.0) or 0.0)
            has_flow_state = cc in getattr(self.strength_engine, "_states", {})

            reason = ""
            if bool(info.get("is_emergency_block", False)):
                reason = "EMERGENCY_NEWS_BLOCK"
            elif (ts - last_bar_ts) > stagnation_limit_sec:
                reason = f"STAGNANT_120T({ts - last_bar_ts:.0f}s>{stagnation_limit_sec:.0f}s)"
            elif ts_q and len(ts_q) >= 5 and bar_rate < 0.50:
                reason = f"LOW_120T_RATE({bar_rate:.2f}/min<0.50)"
            elif has_flow_state and (v_3m < 100_000_000.0 * rho_t and act_3m < 0.45):
                reason = f"LOW_LIQUIDITY_DECAY(v3m={v_3m/1e8:.2f}억, act3m={act_3m:.2f})"
            elif peak_rate >= 1.0 and bar_rate < peak_rate * 0.25 and accel_3s < 5.0:
                reason = f"PEAK_DECAY({bar_rate:.2f}/{peak_rate:.2f})"
            elif vwap_val > 0 and cur_px > 0 and cur_px < vwap_val * 0.995:
                vwap_floor = vwap_val * 0.995
                reason = f"BELOW_VWAP({cur_px:,.0f}<{vwap_floor:,.0f}, VWAP:{vwap_val:,.0f})"
            else:
                evict_after = info.get("evict_after")
                if evict_after is not None and ts >= float(evict_after):
                    if rvp_60s >= 120.0 and bar_rate >= 1.0:
                        with self._cond_lock:
                            for pool in (self.condition_picks, self.priority_picks):
                                if cc in pool:
                                    pool[cc]["evict_after"] = ts + 900.0
                    else:
                        reason = "TTL_EXPIRED"

            if reason:
                self._cleanup_evicted_symbol(cc, reason=reason, now_ts=ts)
                evicted.append(cc)
                logger.info(f"🧹 [10시+ 유동성 고갈 퇴출] {info.get('name', cc)}({cc}) | 사유:{reason}")

        if evicted:
            self._sync_ws_subscriptions()
        return evicted

    # -----------------------------------------------------------------------
    # 3중 진입 필터 & 신호 평가
    # -----------------------------------------------------------------------

    @staticmethod
    def extract_entry_gate_line(
        entry_price: float,
        df_120t: Optional[pd.DataFrame] = None,
        df_2m: Optional[pd.DataFrame] = None,
        df_daily: Optional[pd.DataFrame] = None,
    ) -> Tuple[float, str]:
        """
        매수 체결 시점의 지지 테마급등관문선(theme_gate <= entry_price * 1.002) 중 가장 높은 값을 반환합니다.
        check_macro_theme_gate_above(-0.2% 허용)와 기준을 일치시켜 -0.2%~0% 구간에서 일봉 관문선으로 떨어지는 추격 오차단을 방지합니다.
        """
        ep = float(entry_price or 0.0)
        if not np.isfinite(ep) or ep <= 0:
            return 0.0, ""
        max_gate = ep * 1.002
        candidates: List[Tuple[float, str]] = []

        for tf_label, raw_df in (("120t", df_120t), ("2m", df_2m), ("daily", df_daily)):
            df_c = _normalize_candle_df(raw_df)
            if df_c.empty:
                continue
            found_val: Optional[float] = None
            for col in ("theme_gate", "gate_line"):
                if col in df_c.columns:
                    s = pd.to_numeric(df_c[col], errors="coerce").dropna()
                    if not s.empty:
                        v = float(s.iloc[-1])
                        if np.isfinite(v) and 0 < v <= max_gate:
                            found_val = v
                            break
            if found_val is None and "close" in df_c.columns and len(df_c) >= 21:
                ind_g = calculate_theme_gate_line(df_c, p1=5, p2=20)
                if not ind_g.empty and "theme_gate" in ind_g.columns:
                    s = pd.to_numeric(ind_g["theme_gate"], errors="coerce").dropna()
                    if not s.empty:
                        v = float(s.iloc[-1])
                        if np.isfinite(v) and 0 < v <= max_gate:
                            found_val = v
            if found_val is not None:
                candidates.append((found_val, f"{tf_label}:theme_gate"))

        if not candidates:
            return 0.0, ""
        best_val, best_src = max(candidates, key=lambda x: x[0])
        return round(float(best_val), 2), best_src

    @staticmethod
    def _extract_tf_gijun_seryek(
        raw_df: Optional[pd.DataFrame],
        allow_compute: bool = True,
    ) -> Tuple[float, str, float, str]:
        """단일 DataFrame에서 명시 컬럼 또는 수식 3·4(theme_gijun / theme_seryek) 최신 값을 추출."""
        df_c = _normalize_candle_df(raw_df)
        if df_c.empty:
            return 0.0, "", 0.0, ""

        gijun_val, gijun_src = 0.0, ""
        seryek_val, seryek_src = 0.0, ""
        for col in ("base_line", "theme_gijun", "gijun"):
            if col in df_c.columns:
                s = pd.to_numeric(df_c[col], errors="coerce").dropna()
                if not s.empty:
                    v = float(s.iloc[-1])
                    if np.isfinite(v) and v > 0:
                        gijun_val, gijun_src = v, col
                        break
        for col in ("whale_line", "theme_seryek", "seryek"):
            if col in df_c.columns:
                s = pd.to_numeric(df_c[col], errors="coerce").dropna()
                if not s.empty:
                    v = float(s.iloc[-1])
                    if np.isfinite(v) and v > 0:
                        seryek_val, seryek_src = v, col
                        break

        if (gijun_val <= 0 or seryek_val <= 0) and allow_compute and "close" in df_c.columns and len(df_c) >= 62:
            ind_df = calculate_theme_seryek_line(df_c, p_fast=5, p_mid=20, p_slow=60, gate_p1=5, gate_p2=20)
            if gijun_val <= 0 and "theme_gijun" in ind_df.columns:
                s_gj = pd.to_numeric(ind_df["theme_gijun"], errors="coerce").dropna()
                if not s_gj.empty and np.isfinite(float(s_gj.iloc[-1])) and float(s_gj.iloc[-1]) > 0:
                    gijun_val, gijun_src = float(s_gj.iloc[-1]), "calc:theme_gijun"
            if seryek_val <= 0 and "theme_seryek" in ind_df.columns:
                s_sy = pd.to_numeric(ind_df["theme_seryek"], errors="coerce").dropna()
                if not s_sy.empty and np.isfinite(float(s_sy.iloc[-1])) and float(s_sy.iloc[-1]) > 0:
                    seryek_val, seryek_src = float(s_sy.iloc[-1]), "calc:theme_seryek"

        return gijun_val, gijun_src, seryek_val, seryek_src

    @classmethod
    def extract_entry_ladder_and_fallbacks(
        cls,
        ref_price: float,
        df_120t: Optional[pd.DataFrame] = None,
        df_2m: Optional[pd.DataFrame] = None,
        df_daily: Optional[pd.DataFrame] = None,
        df_1m: Optional[pd.DataFrame] = None,
    ) -> Dict[str, Any]:
        """
        다중 타임프레임(120t · 2m · daily · 1m)에서 상승 목표 기준선 사다리(gijun_levels)와
        돌파 실패 시 대응 청산선(세력선 · 급등관문고가선)을 추출·군집화합니다.
        """
        ep = float(ref_price or 0.0)
        if not np.isfinite(ep) or ep <= 0.0:
            return {"gijun_levels": [], "fallback_lines": []}

        raw_gijuns: List[float] = []
        raw_fallbacks: List[Dict[str, Any]] = []

        for tf_label, raw_df in (("120t", df_120t), ("2m", df_2m), ("daily", df_daily), ("1m", df_1m)):
            df_c = _normalize_candle_df(raw_df)
            if df_c.empty:
                continue

            # 1) 기준선(explicit + 계산된 모든 과거/현재 피크)
            has_exp_gj = False
            for col in ("base_line", "theme_gijun", "gijun"):
                if col in df_c.columns:
                    s = pd.to_numeric(df_c[col], errors="coerce").dropna()
                    if not s.empty:
                        has_exp_gj = True
                        for v in s.unique():
                            vf = float(v)
                            if np.isfinite(vf) and vf > 0.0:
                                raw_gijuns.append(vf)
                        break

            # 2) 세력선(explicit + 계산)
            has_exp_sy = False
            for col in ("whale_line", "theme_seryek", "seryek"):
                if col in df_c.columns:
                    s = pd.to_numeric(df_c[col], errors="coerce").dropna()
                    if not s.empty:
                        has_exp_sy = True
                        for v in s.unique():
                            vf = float(v)
                            if np.isfinite(vf) and vf > 0.0:
                                raw_fallbacks.append({"label": "세력선", "price": round(vf, 2), "src": f"{tf_label}:{col}"})
                        break

            # 3) 급등관문고가선(explicit + 계산)
            has_exp_gh = False
            for col in ("theme_gate_high", "gate_high"):
                if col in df_c.columns:
                    s = pd.to_numeric(df_c[col], errors="coerce").dropna()
                    if not s.empty:
                        has_exp_gh = True
                        for v in s.unique():
                            vf = float(v)
                            if np.isfinite(vf) and vf > 0.0:
                                raw_fallbacks.append({"label": "급등관문고가선", "price": round(vf, 2), "src": f"{tf_label}:{col}"})
                        break

            if "close" in df_c.columns:
                if (not has_exp_gj or not has_exp_sy) and len(df_c) >= 62:
                    ind_s = calculate_theme_seryek_line(df_c, p_fast=5, p_mid=20, p_slow=60, gate_p1=5, gate_p2=20)
                    if not has_exp_gj and "theme_gijun" in ind_s.columns:
                        pk_mask = ind_s.get("is_gijun_peak")
                        gj_ser = ind_s["theme_gijun"]
                        cand_gj = gj_ser.loc[pk_mask] if pk_mask is not None else gj_ser.tail(1)
                        for v in pd.concat([cand_gj, gj_ser.tail(1)]).dropna().unique():
                            vf = float(v)
                            if np.isfinite(vf) and vf > 0.0:
                                raw_gijuns.append(vf)
                    if not has_exp_sy and "theme_seryek" in ind_s.columns:
                        sy_s = pd.to_numeric(ind_s["theme_seryek"], errors="coerce").dropna()
                        if not sy_s.empty:
                            vf = float(sy_s.iloc[-1])
                            if np.isfinite(vf) and vf > 0.0:
                                raw_fallbacks.append({"label": "세력선", "price": round(vf, 2), "src": f"{tf_label}:calc"})

                if not has_exp_gh and len(df_c) >= 21:
                    df_gh_in = df_c if "high" in df_c.columns else df_c.assign(high=df_c["close"])
                    ind_gh = calculate_theme_gate_high(df_gh_in, p1=5, p2=20)
                    if "theme_gate_high" in ind_gh.columns:
                        gh_s = pd.to_numeric(ind_gh["theme_gate_high"], errors="coerce").dropna()
                        if not gh_s.empty:
                            vf = float(gh_s.iloc[-1])
                            if np.isfinite(vf) and vf > 0.0:
                                raw_fallbacks.append({"label": "급등관문고가선", "price": round(vf, 2), "src": f"{tf_label}:calc"})

        # 기준선 사다리: ref_price * 1.0015 이상인 상방 레벨만 오름차순 정렬 후 0.15% 이내 인접 값 병합
        above_gijuns = sorted(round(v, 2) for v in raw_gijuns if v >= ep * 1.0015)
        clustered_gijuns: List[float] = []
        for v in above_gijuns:
            if not clustered_gijuns or abs(v - clustered_gijuns[-1]) / max(clustered_gijuns[-1], 1e-9) > 0.0015:
                clustered_gijuns.append(v)

        # 세력선/급등관문고가선: 가격+라벨 기준 중복 최소화 (손절 하한 이상 ~ 합리적 범위)
        dedup_fb: List[Dict[str, Any]] = []
        raw_fallbacks.sort(key=lambda x: x["price"])
        for fb in raw_fallbacks:
            if fb["price"] < ep * 0.96:
                continue
            if not any(
                d["label"] == fb["label"] and abs(d["price"] - fb["price"]) / max(fb["price"], 1e-9) <= 0.001
                for d in dedup_fb
            ):
                dedup_fb.append(fb)

        return {"gijun_levels": clustered_gijuns, "fallback_lines": dedup_fb}

    @classmethod
    def extract_entry_target_lines(
        cls,
        entry_price: float,
        df_120t: Optional[pd.DataFrame] = None,
        df_2m: Optional[pd.DataFrame] = None,
        df_daily: Optional[pd.DataFrame] = None,
        df_1m: Optional[pd.DataFrame] = None,
    ) -> Tuple[float, str, float, str]:
        """
        매수 후보의 상단 목표 기준선(base_line)과 세력선(whale_line)을 추출합니다.
          - 2분봉/일봉 및 명시 컬럼을 우선해 현재가 직상방/인근(>= ep * 0.995) 기준선 중 최근접 레벨을 1차 목표로 선택
          - 세력선은 max(ep * 1.004, base_line) 상단의 최근접 레벨을 2차 목표로 선택
        반환: (base_line, base_src, whale_line, whale_src)
        """
        ep = float(entry_price or 0.0)
        if not np.isfinite(ep) or ep <= 0:
            return 0.0, "", 0.0, ""

        macro_gijun_cands: List[Tuple[float, str]] = []
        intraday_gijun_cands: List[Tuple[float, str]] = []
        seryek_cands: List[Tuple[float, str]] = []

        for tf_label, raw_df in (("2m", df_2m), ("daily", df_daily), ("1m", df_1m), ("120t", df_120t)):
            gj, gj_src, sy, sy_src = cls._extract_tf_gijun_seryek(raw_df, allow_compute=True)
            is_explicit_gj = gj_src in ("base_line", "theme_gijun", "gijun")
            if gj > 0:
                if tf_label in ("2m", "daily") or is_explicit_gj:
                    if gj >= ep * 0.995:
                        macro_gijun_cands.append((gj, f"{tf_label}:{gj_src}"))
                else:
                    if gj >= ep * 1.004:
                        intraday_gijun_cands.append((gj, f"{tf_label}:{gj_src}"))
            if sy > 0:
                seryek_cands.append((sy, f"{tf_label}:{sy_src}"))

        base_pool = macro_gijun_cands if macro_gijun_cands else intraday_gijun_cands
        if base_pool:
            base_line, base_src = min(base_pool, key=lambda x: x[0])
            base_line = round(float(base_line), 2)
        else:
            base_line, base_src = 0.0, ""

        whale_floor = max(ep * 1.004, (base_line * 1.0005) if base_line > 0 else 0.0)
        valid_whales = [(v, s) for v, s in seryek_cands if v >= whale_floor]
        if valid_whales:
            whale_line, whale_src = min(valid_whales, key=lambda x: x[0])
            whale_line = round(float(whale_line), 2)
        else:
            whale_line, whale_src = 0.0, ""

        return base_line, base_src, whale_line, whale_src

    @staticmethod
    def _inspect_macro_theme_gates(
        price: float,
        df_2m: Optional[pd.DataFrame] = None,
        df_daily: Optional[pd.DataFrame] = None,
    ) -> Tuple[bool, str, List[float]]:
        """
        필터 1 공통 산출: 2분봉/일봉 급등관문선(theme_gate) 값과 상단 통과 여부를 반환합니다.
        반환: (통과 여부, 설명 문구, 산출된 관문선 가격 목록)
        """
        checks: List[Tuple[str, float, bool]] = []
        for label, raw_df in (("2분봉", df_2m), ("일봉", df_daily)):
            df_c = _normalize_candle_df(raw_df)
            if df_c.empty or len(df_c) < 21 or "close" not in df_c.columns:
                continue
            ind = calculate_theme_gate_line(df_c, p1=5, p2=20)
            if ind.empty or "theme_gate" not in ind.columns:
                continue
            gate_s = pd.to_numeric(ind["theme_gate"], errors="coerce").dropna()
            if gate_s.empty:
                continue
            gate_val = float(gate_s.iloc[-1])
            if gate_val > 0:
                checks.append((label, gate_val, price >= gate_val * 0.998))

        gate_vals = [gv for _, gv, _ in checks]
        if not checks:
            return False, "급등관문선 미형성", gate_vals
        failed = [f"{lbl}({gv:,.0f})" for lbl, gv, ok in checks if not ok]
        if failed:
            return False, f"급등관문선 하단({', '.join(failed)} > 현재가 {price:,.0f})", gate_vals
        passed_lbl = ", ".join(f"{lbl}({gv:,.0f})" for lbl, gv, _ in checks)
        return True, f"급등관문선 상단({passed_lbl})", gate_vals

    @classmethod
    def check_macro_theme_gate_above(
        cls,
        price: float,
        df_2m: Optional[pd.DataFrame] = None,
        df_daily: Optional[pd.DataFrame] = None,
    ) -> Tuple[bool, str]:
        """
        필터 1: 2분봉 또는 일봉 급등관문선(theme_gate) 상단 위치 확인.
        유효하게 산출된 관문선이 존재하고 현재가가 관문선 이상(오차 0.2% 이내 허용)일 때 통과.
        """
        ok, msg, _ = cls._inspect_macro_theme_gates(price, df_2m=df_2m, df_daily=df_daily)
        return ok, msg

    @staticmethod
    def _stable_120t_bar_key(df_work: pd.DataFrame) -> str:
        """형성 중 120틱 봉의 틱마다 바뀌는 time 대신 bar_seq/start_time 기반 고정 봉 식별자."""
        if df_work is None or df_work.empty:
            return ""
        if "bar_seq" in df_work.columns and pd.notna(df_work["bar_seq"].iloc[-1]):
            return f"seq:{int(float(df_work['bar_seq'].iloc[-1]))}"
        if "start_time" in df_work.columns and str(df_work["start_time"].iloc[-1]).strip():
            return str(df_work["start_time"].iloc[-1]).strip()
        if (
            "is_forming" in df_work.columns
            and pd.notna(df_work["is_forming"].iloc[-1])
            and bool(df_work["is_forming"].iloc[-1])
            and "time" in df_work.columns
            and len(df_work) >= 2
        ):
            return f"{str(df_work['time'].iloc[-2]).strip()}#{len(df_work)}"
        return str(df_work["time"].iloc[-1]).strip() if "time" in df_work.columns else ""

    @classmethod
    def compute_tema_turn_blue_arrow_signals(
        cls,
        df_120t: Optional[pd.DataFrame],
        current_price: Optional[float] = None,
        tema_period: int = 90,
        blue_lookback_bars: int = 5,
        cutoff_time: Optional[dtime] = dtime(14, 30, 0),
    ) -> pd.DataFrame:
        """
        연두삼각형(TEMA 상승 전환) + 파란화살표(ValueWhen WMA 선행+골든 후 5봉 이내 SMA10×SMA20) 및
        to_hhmmss 기반 시각 제한(<= cutoff_time) 전체 시계열 신호를 계산합니다.
        """
        df_work = _normalize_candle_df(df_120t)
        if df_work.empty or "close" not in df_work.columns or len(df_work) < 121:
            return pd.DataFrame()

        close_num = pd.to_numeric(df_work["close"], errors="coerce")
        valid_mask = close_num.notna() & (close_num > 0)
        if int(valid_mask.sum()) < 121:
            return pd.DataFrame()

        df_work = df_work.loc[valid_mask].reset_index(drop=True)
        close_s = close_num.loc[valid_mask].astype(float).reset_index(drop=True)
        if current_price is not None and float(current_price) > 0:
            close_s.iloc[-1] = float(current_price)

        def _cross_up(x: pd.Series, y: pd.Series) -> pd.Series:
            return ((x.shift(1) <= y.shift(1)) & (x > y)).fillna(False).astype(bool)

        n_p = max(2, int(tema_period))
        tema = calc_tema(close_s, n_p)
        green_tri = ((tema > tema.shift(1) + 1e-12) & (tema.shift(1) <= tema.shift(2) + 1e-12)).fillna(False).astype(bool)

        m5 = calculate_wma(close_s, 5)
        m20 = calculate_wma(close_s, 20)
        w_cond = _cross_up(m5, m20)
        w_base = pd.Series(np.where(w_cond, m5, np.nan), index=close_s.index).ffill()
        s3 = close_s.rolling(3).mean()
        s5 = close_s.rolling(5).mean()
        s10 = close_s.rolling(10).mean()
        s20 = close_s.rolling(20).mean()
        s120 = close_s.rolling(120).mean()

        lead = (_cross_up(s3, s5) & (s3 < w_base).fillna(False)).astype(bool)
        golden = _cross_up(s3, s10)
        lead_gid = lead.astype(int).cumsum()
        golden_cnt = golden.astype(int).groupby(lead_gid).cumsum()
        sig1 = (golden & (lead_gid > 0) & (golden_cnt == 1)).astype(bool)
        sig2 = (_cross_up(s10, s20) & (close_s < s120).fillna(False)).astype(bool)

        idx_arr = np.arange(len(close_s), dtype=float)
        last_sig1_idx = pd.Series(np.where(sig1, idx_arr, np.nan), index=close_s.index).ffill()
        bars_since_sig1 = pd.Series(idx_arr, index=close_s.index) - last_sig1_idx
        blue_arrow = (sig2 & (bars_since_sig1 <= float(blue_lookback_bars)).fillna(False)).fillna(False).astype(bool)

        if "time" in df_work.columns:
            hhmmss = to_hhmmss(df_work["time"])
        else:
            hhmmss = pd.Series(pd.NA, index=df_work.index, dtype="Int64")

        if cutoff_time is not None:
            cutoff_int = int(cutoff_time.hour * 10000 + cutoff_time.minute * 100 + cutoff_time.second)
            time_ok = (hhmmss <= cutoff_int).fillna(True).astype(bool)
        else:
            time_ok = pd.Series(True, index=df_work.index, dtype=bool)

        out = df_work.copy()
        out["close_calc"] = close_s
        out["tema"] = tema
        out["green_tri"] = green_tri
        out["w_base"] = w_base
        out["s3"] = s3
        out["s5"] = s5
        out["s10"] = s10
        out["s20"] = s20
        out["s120"] = s120
        out["sig1"] = sig1
        out["sig2"] = sig2
        out["bars_since_sig1"] = bars_since_sig1
        out["blue_arrow"] = blue_arrow
        out["hhmmss"] = hhmmss
        out["time_ok"] = time_ok
        out["buy_signal"] = (green_tri | blue_arrow) & time_ok
        return out

    @classmethod
    def evaluate_120t_tema_turn_blue_arrow_entry(
        cls,
        df_120t: Optional[pd.DataFrame],
        current_price: Optional[float] = None,
        now_time: Optional[dtime] = None,
        tema_period: int = 90,
        blue_lookback_bars: int = 5,
        cutoff_time: Optional[dtime] = dtime(14, 30, 0),
    ) -> Tuple[bool, str, str, float]:
        """
        최종 매수 신호: (연두삼각형 or 파란화살표) and time <= 143000
        반환: (통과 여부, 사유, 진입 봉 dedup key, 2차 80% 매수 목표가 sma10_price)
        """
        if now_time is not None and cutoff_time is not None and now_time > cutoff_time:
            return False, f"매수신호 시간마감({now_time.strftime('%H:%M:%S')} > {cutoff_time.strftime('%H:%M:%S')})", "", 0.0

        sig_df = cls.compute_tema_turn_blue_arrow_signals(
            df_120t,
            current_price=current_price,
            tema_period=tema_period,
            blue_lookback_bars=blue_lookback_bars,
            cutoff_time=cutoff_time,
        )
        if sig_df.empty:
            df_chk = _normalize_candle_df(df_120t)
            n_bars = len(df_chk) if not df_chk.empty else 0
            return False, f"120틱 유효 봉 부족({n_bars} < 121)", "", 0.0

        if now_time is None and cutoff_time is not None and not bool(sig_df["time_ok"].iloc[-1]):
            hh_val = sig_df["hhmmss"].iloc[-1]
            cutoff_int = int(cutoff_time.hour * 10000 + cutoff_time.minute * 100 + cutoff_time.second)
            return False, f"매수신호 시간마감(봉시각:{hh_val} > {cutoff_int})", "", 0.0

        n_p = max(2, int(tema_period))
        t0_ = float(sig_df["tema"].iloc[-1])
        t1_ = float(sig_df["tema"].iloc[-2])
        t2_ = float(sig_df["tema"].iloc[-3])
        green_tri = bool(sig_df["green_tri"].iloc[-1])
        blue_arrow = bool(sig_df["blue_arrow"].iloc[-1])
        bs_val = sig_df["bars_since_sig1"].iloc[-1]
        bars_since_sig1: Optional[int] = int(bs_val) if pd.notna(bs_val) else None
        sig2_cur = bool(sig_df["sig2"].iloc[-1])
        a_cur = float(sig_df["s10"].iloc[-1])
        c_cur = float(sig_df["close_calc"].iloc[-1])
        s20_cur = float(sig_df["s20"].iloc[-1])
        s120_cur = float(sig_df["s120"].iloc[-1])

        if not (green_tri or blue_arrow):
            bs_txt = f"{bars_since_sig1}봉전" if bars_since_sig1 is not None else "없음"
            return False, (
                f"연두삼각형·파란화살표 미충족(TEMA{n_p}:{t2_:,.1f}→{t1_:,.1f}→{t0_:,.1f}, "
                f"신호1:{bs_txt}, 신호2:{sig2_cur}, A:{a_cur:,.1f}/B20:{s20_cur:,.1f}, C:{c_cur:,.0f}/S120:{s120_cur:,.0f})"
            ), "", 0.0

        sma10_target = snap_price_to_krx_tick(a_cur) if np.isfinite(a_cur) and a_cur > 0 else 0.0
        c_snapped = snap_price_to_krx_tick(c_cur)
        if sma10_target > 0 and c_snapped > 0:
            sma10_target = min(sma10_target, c_snapped)

        t_bar = cls._stable_120t_bar_key(sig_df)
        tags: List[str] = []
        if green_tri:
            tags.append(f"연두삼각형 TEMA{n_p} 상승전환({t2_:,.1f}→{t1_:,.1f}→{t0_:,.1f})")
        if blue_arrow:
            tags.append(f"파란화살표 SMA10×SMA20(A:{a_cur:,.1f}>B:{s20_cur:,.1f}, C<S120:{s120_cur:,.0f}, 신호1 {bars_since_sig1}봉전)")
        kind = "TEMA_BLUE" if (green_tri and blue_arrow) else ("TEMA90_TURN" if green_tri else "BLUE_ARROW")
        t1_key = round(t1_, 2)
        gc_key = f"{kind}|{t_bar or t1_key}|{t1_key}"
        return True, " + ".join(tags) + f" | C:{c_cur:,.0f}", gc_key, sma10_target

    @classmethod
    def compute_5m_gijun_tema_signals(
        cls,
        df_5m: Optional[pd.DataFrame],
        current_price: Optional[float] = None,
        gate_p1: int = 5,
        gate_p2: int = 20,
        tema_period: int = 90,
        max_disp_pct: float = 2.0,
        cutoff_time: Optional[dtime] = None,
    ) -> pd.DataFrame:
        """
        5분봉 기준 HTS 매수·매도 시계열 신호를 계산합니다.
          - 기준선: a=SMA5, b=SMA20, d=SMA60, K=ValueWhen(1, a>b && b>d && a>d, C),
                   기준선=ValueWhen(1, K(2)<K(1) && K(1)>K, K(1))
          - 관문선: TEMA1=TEMA(p1), TEMA2=TEMA(p2), 관문선=ValueWhen(1, CrossUp(TEMA1, TEMA2), TEMA1)
          - turn:   Sm60=TEMA(tema_period), turn=1 if Sm60 > Sm60(1) and Sm60(1) <= Sm60(2)
          - 이격도: abs(관문선 - 기준선) / 기준선 * 100
          - 매수:   기준선 > 0 and 관문선 > 0 and 이격도 <= max_disp_pct and turn == 1
          - 매도:   매도조건=CrossDown(C, 기준선), 매수봉=ValueWhen(1, 매수, cum(1)),
                   매도봉=ValueWhen(1, 매도조건, cum(1)),
                   sell_signal = 매도조건 and 매수봉(1) > 매도봉(1)
        """
        df_work = _normalize_candle_df(df_5m)
        if df_work.empty or "close" not in df_work.columns or len(df_work) < 65:
            return pd.DataFrame()

        close_num = pd.to_numeric(df_work["close"], errors="coerce")
        valid_mask = close_num.notna() & (close_num > 0)
        if int(valid_mask.sum()) < 65:
            return pd.DataFrame()

        df_work = df_work.loc[valid_mask].reset_index(drop=True)
        close_s = close_num.loc[valid_mask].astype(float).reset_index(drop=True)
        if current_price is not None and float(current_price) > 0:
            close_s.iloc[-1] = float(current_price)

        df_calc = pd.DataFrame({"close": close_s})
        gijun_df = calculate_theme_gijun_line(df_calc, p_fast=5, p_mid=20, p_slow=60)
        gate_df = calculate_theme_gate_line(df_calc, p1=max(2, int(gate_p1)), p2=max(2, int(gate_p2)))

        gijun_s = pd.to_numeric(gijun_df["theme_gijun"], errors="coerce").astype(float)
        gate_s = pd.to_numeric(gate_df["theme_gate"], errors="coerce").astype(float)

        n_p = max(2, int(tema_period))
        sm60 = calc_tema(close_s, n_p)
        turn = ((sm60 > sm60.shift(1) + 1e-12) & (sm60.shift(1) <= sm60.shift(2) + 1e-12)).fillna(False).astype(bool)

        disp_pct = (gate_s - gijun_s).abs() / gijun_s.where(gijun_s > 0) * 100.0
        buy_base = (
            (gijun_s > 0)
            & (gate_s > 0)
            & (disp_pct <= float(max_disp_pct) + 1e-12)
            & turn
        ).fillna(False).astype(bool)

        if "time" in df_work.columns:
            hhmmss = to_hhmmss(df_work["time"])
        else:
            hhmmss = pd.Series(pd.NA, index=df_work.index, dtype="Int64")

        if cutoff_time is not None:
            cutoff_int = int(cutoff_time.hour * 10000 + cutoff_time.minute * 100 + cutoff_time.second)
            time_ok = (hhmmss <= cutoff_int).fillna(True).astype(bool)
        else:
            time_ok = pd.Series(True, index=df_work.index, dtype=bool)

        buy_signal = (buy_base & time_ok).fillna(False).astype(bool)

        sell_cond = (
            (gijun_s > 0)
            & (gijun_s.shift(1) > 0)
            & (close_s.shift(1) >= gijun_s.shift(1))
            & (close_s < gijun_s)
        ).fillna(False).astype(bool)
        cum1 = pd.Series(np.arange(1, len(close_s) + 1, dtype=float), index=close_s.index)
        buy_bar = pd.Series(np.where(buy_base, cum1, np.nan), index=close_s.index).ffill()
        sell_bar = pd.Series(np.where(sell_cond, cum1, np.nan), index=close_s.index).ffill()
        sell_signal = (
            sell_cond
            & buy_bar.shift(1).notna()
            & (buy_bar.shift(1) > sell_bar.shift(1).fillna(0.0))
        ).fillna(False).astype(bool)

        s10 = close_s.rolling(10).mean()

        out = df_work.copy()
        out["close_calc"] = close_s
        out["gijun"] = gijun_s
        out["gate"] = gate_s
        out["disp_pct"] = disp_pct
        out["tema_turn"] = sm60
        out["turn"] = turn
        out["s10"] = s10
        out["hhmmss"] = hhmmss
        out["time_ok"] = time_ok
        out["buy_base"] = buy_base
        out["buy_signal"] = buy_signal
        out["sell_cond"] = sell_cond
        out["buy_bar"] = buy_bar
        out["sell_bar"] = sell_bar
        out["sell_signal"] = sell_signal
        return out

    @classmethod
    def evaluate_5m_gijun_tema_entry(
        cls,
        df_5m: Optional[pd.DataFrame],
        current_price: Optional[float] = None,
        now_time: Optional[dtime] = None,
        gate_p1: int = 5,
        gate_p2: int = 20,
        tema_period: int = 90,
        max_disp_pct: float = 2.0,
        cutoff_time: Optional[dtime] = None,
    ) -> Tuple[bool, str, str, float]:
        """
        5분봉 기준선-관문선 이격(<=2.0%) + TEMA90 상승전환 진입 판정.
        반환: (통과 여부, 사유, 진입 봉 dedup key, 2차 80% 매수 목표가 5m SMA10)
        """
        if now_time is not None and cutoff_time is not None and now_time > cutoff_time:
            return False, f"매수신호 시간마감({now_time.strftime('%H:%M:%S')} > {cutoff_time.strftime('%H:%M:%S')})", "", 0.0

        sig_df = cls.compute_5m_gijun_tema_signals(
            df_5m,
            current_price=current_price,
            gate_p1=gate_p1,
            gate_p2=gate_p2,
            tema_period=tema_period,
            max_disp_pct=max_disp_pct,
            cutoff_time=cutoff_time,
        )
        if sig_df.empty:
            df_chk = _normalize_candle_df(df_5m)
            n_bars = len(df_chk) if not df_chk.empty else 0
            return False, f"5분봉 유효 봉 부족({n_bars} < 65)", "", 0.0

        if now_time is None and cutoff_time is not None and not bool(sig_df["time_ok"].iloc[-1]):
            hh_val = sig_df["hhmmss"].iloc[-1]
            cutoff_int = int(cutoff_time.hour * 10000 + cutoff_time.minute * 100 + cutoff_time.second)
            return False, f"매수신호 시간마감(봉시각:{hh_val} > {cutoff_int})", "", 0.0

        n_p = max(2, int(tema_period))
        gj_cur = float(sig_df["gijun"].iloc[-1])
        gt_cur = float(sig_df["gate"].iloc[-1])
        disp_cur = float(sig_df["disp_pct"].iloc[-1])
        t0_ = float(sig_df["tema_turn"].iloc[-1])
        t1_ = float(sig_df["tema_turn"].iloc[-2])
        t2_ = float(sig_df["tema_turn"].iloc[-3])
        turn_ok = bool(sig_df["turn"].iloc[-1])
        buy_ok = bool(sig_df["buy_signal"].iloc[-1])
        s10_cur = float(sig_df["s10"].iloc[-1])
        c_cur = float(sig_df["close_calc"].iloc[-1])

        if (not np.isfinite(gj_cur)) or gj_cur <= 0:
            return False, f"5분봉 기준선 미형성(C:{c_cur:,.0f})", "", 0.0
        if (not np.isfinite(gt_cur)) or gt_cur <= 0:
            return False, f"5분봉 관문선 미형성(기준선:{gj_cur:,.0f}, C:{c_cur:,.0f})", "", 0.0
        if (not np.isfinite(disp_cur)) or disp_cur > float(max_disp_pct) + 1e-12:
            return False, (
                f"5분봉 이격률 초과(이격:{disp_cur:.2f}% > {float(max_disp_pct):g}%, "
                f"기준선:{gj_cur:,.0f}, 관문선:{gt_cur:,.0f})"
            ), "", 0.0
        if not turn_ok or not buy_ok:
            return False, (
                f"5분봉 TEMA{n_p} 상승전환 미충족({t2_:,.1f}→{t1_:,.1f}→{t0_:,.1f}, "
                f"이격:{disp_cur:.2f}%, 기준선:{gj_cur:,.0f}, 관문선:{gt_cur:,.0f})"
            ), "", 0.0

        sma10_target = snap_price_to_krx_tick(s10_cur) if np.isfinite(s10_cur) and s10_cur > 0 else 0.0
        c_snapped = snap_price_to_krx_tick(c_cur)
        if sma10_target > 0 and c_snapped > 0:
            sma10_target = min(sma10_target, c_snapped)

        t_bar = cls._stable_5m_bar_key(sig_df)
        gc_key = f"5M_GIJUN_TEMA|{t_bar or round(gj_cur, 2)}|{round(gj_cur, 2)}|{round(gt_cur, 2)}"
        msg = (
            f"5분봉 기준선({gj_cur:,.0f})·관문선({gt_cur:,.0f}) 이격{disp_cur:.2f}%<={float(max_disp_pct):g}% + "
            f"TEMA{n_p} 상승전환({t2_:,.1f}→{t1_:,.1f}→{t0_:,.1f}) | C:{c_cur:,.0f}"
        )
        return True, msg, gc_key, sma10_target

    @classmethod
    def evaluate_5m_3pct_high_break_entry(
        cls,
        df_5m: Optional[pd.DataFrame],
        current_price: Optional[float] = None,
        now_dt: Optional[datetime] = None,
        min_range_pct: float = 3.0,
    ) -> Tuple[bool, str, str, float]:
        """
        5분봉 3%+ 기준봉 -> 하락(눌림) 발생 -> 기준봉 고가 돌파 실시간 매수 진입 판정.
          - 당일(today) 완료된 5분봉 중 진폭((고가-저가)/저가*100) >= 3.0% 인 기준봉 포착
          - 기준봉 이후 하락/눌림(음봉 또는 기준봉 종가 하회 또는 기준봉 고가 대비 -0.5%+ 조정) 발생 확인
          - 이후 현재가(또는 현재 봉 종가)가 기준봉 고가를 상향 돌파 시 진입
        """
        df_work = _normalize_candle_df(df_5m)
        if df_work.empty or not all(col in df_work.columns for col in ("open", "high", "low", "close")):
            return False, "5분봉 OHLC 데이터 미비", "", 0.0

        for col in ("open", "high", "low", "close"):
            df_work[col] = pd.to_numeric(df_work[col], errors="coerce")
        df_work = df_work.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
        if len(df_work) < 2:
            return False, f"5분봉 봉 수 부족({len(df_work)} < 2)", "", 0.0

        fallback_ymd = now_dt.strftime("%Y%m%d") if now_dt is not None else ""
        keys = cls._extract_5m_bucket_keys(df_work, fallback_ymd=fallback_ymd)
        key_strs = [str(k or "") for k in keys]
        ymds = [k.split("_")[0] if ("_" in k and len(k.split("_")[0]) == 8) else "" for k in key_strs]

        if any(ymds):
            target_ymd = fallback_ymd or [y for y in ymds if y][-1]
            today_mask = pd.Series([y == target_ymd for y in ymds], index=df_work.index)
            today_df = df_work.loc[today_mask].reset_index(drop=True)
            today_keys = [key_strs[idx] for idx, keep in enumerate(today_mask) if keep]
        else:
            target_ymd = ""
            today_df = df_work
            today_keys = key_strs

        if len(today_df) < 2:
            return False, f"당일({target_ymd or 'today'}) 5분봉 부족({len(today_df)} < 2)", "", 0.0

        o = today_df["open"].to_numpy(dtype=float)
        h = today_df["high"].to_numpy(dtype=float)
        l = today_df["low"].to_numpy(dtype=float)
        c = today_df["close"].to_numpy(dtype=float)

        live_px = float(current_price) if (current_price is not None and float(current_price) > 0) else float(c[-1])
        min_rng = max(0.5, float(min_range_pct))

        ref_high = 0.0
        ref_low = 0.0
        ref_close = 0.0
        ref_rng = 0.0
        ref_key = ""
        pullback_seen = False

        for i in range(len(today_df) - 1):
            cur_o, cur_h, cur_l, cur_c = o[i], h[i], l[i], c[i]
            if ref_high > 0.0 and pullback_seen and cur_c > ref_high:
                # 이전 3%+ 기준봉 파동은 이미 직전 완료 봉에서 종가 돌파가 끝났으므로 초기화
                ref_high = 0.0
                ref_low = 0.0
                ref_close = 0.0
                ref_rng = 0.0
                ref_key = ""
                pullback_seen = False

            rng_pct = ((cur_h - cur_l) / cur_l * 100.0) if cur_l > 0.0 else 0.0
            if rng_pct >= min_rng:
                if ref_high <= 0.0 or cur_h >= ref_high:
                    ref_high = cur_h
                    ref_low = cur_l
                    ref_close = cur_c
                    ref_rng = rng_pct
                    ref_key = today_keys[i] if i < len(today_keys) else str(i)
                    pullback_seen = False
                    continue

            if ref_high > 0.0 and (not pullback_seen):
                if (cur_c < cur_o) or (cur_c < ref_close) or (cur_l <= ref_high * 0.995):
                    pullback_seen = True

        if ref_high <= 0.0:
            return False, f"5분봉 {min_rng:g}%+ 기준봉 미발생(당일:{len(today_df)}봉)", "", 0.0
        if not pullback_seen:
            return False, f"3%+ 기준봉({ref_key}, 고가:{ref_high:,.0f}) 후 하락(눌림) 대기", "", 0.0
        if live_px <= ref_high:
            return False, (
                f"3%+ 기준봉 고가 돌파 대기(현재:{live_px:,.0f} <= 고가:{ref_high:,.0f}, 기준봉:{ref_key})"
            ), "", 0.0

        close_all = df_work["close"].astype(float).copy()
        close_all.iloc[-1] = live_px
        s10_val = float(close_all.rolling(10).mean().iloc[-1]) if len(close_all) >= 10 else 0.0
        sma10_target = snap_price_to_krx_tick(s10_val) if (np.isfinite(s10_val) and s10_val > 0) else 0.0
        c_snapped = snap_price_to_krx_tick(live_px)
        if sma10_target > 0 and c_snapped > 0:
            sma10_target = min(sma10_target, c_snapped)

        gc_key = f"5M_3PCT_HIGH_BRK|{ref_key}|{round(ref_high, 2)}"
        msg = (
            f"5분봉 3%+기준봉({ref_key}, 진폭:{ref_rng:.1f}%, 고가:{ref_high:,.0f}) "
            f"하락후 돌파(C:{live_px:,.0f}>{ref_high:,.0f})"
        )
        return True, msg, gc_key, sma10_target

    @classmethod
    def _prepare_tema10_60_series(
        cls,
        df_raw: Optional[pd.DataFrame],
        cur_px: float = 0.0,
        now_dt: Optional[datetime] = None,
        bucket_hours: bool = False,
    ) -> Tuple[pd.DataFrame, Optional[pd.Series], Optional[pd.Series], Optional[pd.Series]]:
        """5분봉/60분봉 공통 형성봉 현재가 반영 및 TEMA(10)·TEMA(60) 시계열 산출."""
        df_work = _normalize_candle_df(df_raw)
        if df_work.empty or "close" not in df_work.columns or len(df_work) < 62:
            return pd.DataFrame(), None, None, None

        df_work = df_work.copy()
        if isinstance(df_work.index, pd.DatetimeIndex) and "time" not in df_work.columns:
            df_work["time"] = df_work.index.strftime("%Y-%m-%d %H:%M:%S")
        df_work = df_work.reset_index(drop=True)

        if cur_px and float(cur_px) > 0:
            c_px = float(cur_px)
            handled_hourly = False
            if bucket_hours and now_dt is not None and "time" in df_work.columns:
                last_ts = pd.to_datetime(df_work["time"].iloc[-1], errors="coerce")
                if pd.notna(last_ts):
                    last_bucket = (last_ts.date(), int(last_ts.hour))
                    now_bucket = (now_dt.date(), int(now_dt.hour))
                    if last_bucket == now_bucket:
                        df_work.iat[-1, df_work.columns.get_loc("close")] = c_px
                        if "is_forming" in df_work.columns:
                            df_work.iat[-1, df_work.columns.get_loc("is_forming")] = True
                        handled_hourly = True
                    elif last_bucket < now_bucket:
                        synth = df_work.iloc[[-1]].copy()
                        synth.iat[0, synth.columns.get_loc("close")] = c_px
                        synth.iat[0, synth.columns.get_loc("time")] = now_dt.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
                        if "is_forming" in synth.columns:
                            synth.iat[0, synth.columns.get_loc("is_forming")] = True
                        else:
                            synth["is_forming"] = True
                        df_work = pd.concat([df_work, synth], ignore_index=True)
                        handled_hourly = True
                    else:
                        handled_hourly = True

            if not handled_hourly:
                has_forming_col = "is_forming" in df_work.columns
                last_is_closed = (
                    has_forming_col
                    and pd.notna(df_work["is_forming"].iloc[-1])
                    and (not bool(df_work["is_forming"].iloc[-1]))
                )
                if last_is_closed:
                    last_close = float(pd.to_numeric(pd.Series([df_work["close"].iloc[-1]]), errors="coerce").iloc[0] or 0.0)
                    if abs(last_close - c_px) > 1e-9:
                        synth = df_work.iloc[[-1]].copy()
                        synth.iat[0, synth.columns.get_loc("close")] = c_px
                        synth.iat[0, synth.columns.get_loc("is_forming")] = True
                        df_work = pd.concat([df_work, synth], ignore_index=True)
                else:
                    df_work.iat[-1, df_work.columns.get_loc("close")] = c_px

        close_num = pd.to_numeric(df_work["close"], errors="coerce")
        valid_mask = close_num.notna() & (close_num > 0)
        if int(valid_mask.sum()) < 62:
            return pd.DataFrame(), None, None, None

        df_work = df_work.loc[valid_mask].reset_index(drop=True)
        close_s = close_num.loc[valid_mask].astype(float).reset_index(drop=True)
        t10_s = calc_tema(close_s, 10)
        t60_s = calc_tema(close_s, 60)
        return df_work, close_s, t10_s, t60_s

    @classmethod
    def _find_recent_tema10_60_gc(
        cls,
        df_work: pd.DataFrame,
        t10_s: pd.Series,
        t60_s: pd.Series,
        lookback_bars: int,
        require_strict_above: bool = False,
    ) -> Tuple[bool, Optional[int], str, float, float]:
        """TEMA10 >= TEMA60 상태와 lookback_bars 이내 무이탈 골든크로스(CrossUp) 발생 여부를 판정."""
        last_idx = len(t10_s) - 1
        cur_t10 = float(t10_s.iloc[last_idx])
        cur_t60 = float(t60_s.iloc[last_idx])
        if not (np.isfinite(cur_t10) and np.isfinite(cur_t60)) or cur_t60 <= 0:
            return False, None, "TEMA 계산 불가", cur_t10, cur_t60

        is_aligned = (cur_t10 > cur_t60) if require_strict_above else (cur_t10 >= cur_t60)
        if not is_aligned:
            return False, None, f"T10({cur_t10:,.1f}) < T60({cur_t60:,.1f})", cur_t10, cur_t60

        gc_idx: Optional[int] = None
        max_back = max(0, int(lookback_bars))
        for k in range(last_idx, max(0, last_idx - max_back - 1), -1):
            k_10, k_60 = float(t10_s.iloc[k]), float(t60_s.iloc[k])
            p_10, p_60 = float(t10_s.iloc[k - 1]), float(t60_s.iloc[k - 1])
            if not (np.isfinite(k_10) and np.isfinite(k_60) and np.isfinite(p_10) and np.isfinite(p_60)) or p_60 <= 0:
                break
            if k_10 < k_60:
                break
            if (p_10 <= p_60 and k_10 > k_60) or (p_10 < p_60 and k_10 >= k_60):
                gc_idx = k
                break

        if gc_idx is None:
            return (
                False,
                None,
                f"최근 {max_back}봉 이내 골든크로스 없음(T10:{cur_t10:,.1f}>=T60:{cur_t60:,.1f})",
                cur_t10,
                cur_t60,
            )

        bars_ago = last_idx - gc_idx
        return True, bars_ago, "", cur_t10, cur_t60

    @classmethod
    def evaluate_60m_vwap_5m_tema_gc_entry(
        cls,
        df_60m: Optional[pd.DataFrame],
        df_5m: Optional[pd.DataFrame],
        vwap_val: float = 0.0,
        current_price: Optional[float] = None,
        df_1m: Optional[pd.DataFrame] = None,
        now_dt: Optional[datetime] = None,
        h60_lookback_bars: int = 5,
        m5_lookback_bars: int = 1,
    ) -> Tuple[bool, str, str, float]:
        """
        매수 진입 판정:
          1) 60분봉 TEMA(10) >= TEMA(60) 유지 & 최근 h60_lookback_bars(기본 5봉) 이내 골든크로스
          2) 현재가 > 당일 VWAP (VWAP 선 위 안착)
          3) 5분봉 TEMA(10) × TEMA(60) 골든크로스(최근 m5_lookback_bars 기본 0~1봉) 발생
        """
        live_px = float(current_price) if (current_price is not None and float(current_price) > 0) else 0.0
        if live_px <= 0:
            df5_raw = _normalize_candle_df(df_5m)
            if not df5_raw.empty and "close" in df5_raw.columns:
                live_px = float(pd.to_numeric(df5_raw["close"].iloc[-1], errors="coerce") or 0.0)
        if live_px <= 0:
            df60_raw = _normalize_candle_df(df_60m)
            if not df60_raw.empty and "close" in df60_raw.columns:
                live_px = float(pd.to_numeric(df60_raw["close"].iloc[-1], errors="coerce") or 0.0)
        if live_px <= 0:
            return False, "현재가 데이터 미비", "", 0.0

        # 1) 60분봉 테마10 >= 테마60 (5봉 이내 골든크로스)
        df60_w, c60_s, t10_60, t60_60 = cls._prepare_tema10_60_series(
            df_60m, cur_px=live_px, now_dt=now_dt, bucket_hours=True
        )
        if t10_60 is None or t60_60 is None:
            n_60 = len(_normalize_candle_df(df_60m))
            return False, f"60분봉 유효 봉 부족({n_60} < 62)", "", 0.0
        ok_60, bars_60, fail_60, h60_t10, h60_t60 = cls._find_recent_tema10_60_gc(
            df60_w, t10_60, t60_60, lookback_bars=h60_lookback_bars, require_strict_above=False
        )
        if not ok_60 or bars_60 is None:
            return False, f"60분봉 테마10-60 조건 미충족({fail_60})", "", 0.0

        # 2) VWAP 선 위 가격 확인
        vw = float(vwap_val or 0.0)
        if (not np.isfinite(vw) or vw <= 0.0) and df_1m is not None:
            fallback_ymd = now_dt.strftime("%Y%m%d") if now_dt is not None else datetime.now().strftime("%Y%m%d")
            _, vw = cls._extract_today_df1_and_vwap(df_1m, fallback_ymd)
        if not np.isfinite(vw) or vw <= 0.0:
            return False, "당일 VWAP 미산출", "", 0.0
        if live_px <= vw:
            return False, f"VWAP 하단({live_px:,.0f} <= VWAP:{vw:,.0f})", "", 0.0

        # 3) 5분봉 테마10-60 골든크로스 시점 확인
        df5_w, c5_s, t10_5, t60_5 = cls._prepare_tema10_60_series(
            df_5m, cur_px=live_px, now_dt=now_dt, bucket_hours=False
        )
        if t10_5 is None or t60_5 is None or c5_s is None:
            n_5 = len(_normalize_candle_df(df_5m))
            return False, f"5분봉 유효 봉 부족({n_5} < 62)", "", 0.0
        ok_5, bars_5, fail_5, m5_t10, m5_t60 = cls._find_recent_tema10_60_gc(
            df5_w, t10_5, t60_5, lookback_bars=m5_lookback_bars, require_strict_above=True
        )
        if not ok_5 or bars_5 is None:
            return False, f"5분봉 테마10-60 골든크로스 대기({fail_5})", "", 0.0

        s10_val = float(c5_s.rolling(10).mean().iloc[-1]) if len(c5_s) >= 10 else 0.0
        sma10_target = snap_price_to_krx_tick(s10_val) if (np.isfinite(s10_val) and s10_val > 0) else 0.0
        c_snapped = snap_price_to_krx_tick(live_px)
        if sma10_target > 0 and c_snapped > 0:
            sma10_target = min(sma10_target, c_snapped)

        m5_gc_idx = len(df5_w) - 1 - bars_5
        h60_gc_idx = len(df60_w) - 1 - bars_60
        m5_key_series = cls._extract_5m_bucket_keys(df5_w.iloc[[m5_gc_idx]]) if not df5_w.empty else pd.Series([], dtype="string")
        m5_gc_key = str(m5_key_series.iloc[-1]).strip() if (not m5_key_series.empty and str(m5_key_series.iloc[-1]).strip()) else f"idx5:{m5_gc_idx}"
        h60_gc_key = (
            str(df60_w["time"].iloc[h60_gc_idx]).strip().replace(" ", "_")
            if ("time" in df60_w.columns and str(df60_w["time"].iloc[h60_gc_idx]).strip())
            else f"idx60:{h60_gc_idx}"
        )
        gc_key = f"H60_VWAP_M5_TEMA_GC|{m5_gc_key}|{h60_gc_key}"
        vwap_gap_pct = ((live_px - vw) / vw) * 100.0
        msg = (
            f"60분봉 테마10-60 GC({bars_60}봉전, T10:{h60_t10:,.1f}>=T60:{h60_t60:,.1f}) + "
            f"VWAP상단({live_px:,.0f}>{vw:,.0f}, +{vwap_gap_pct:.2f}%) + "
            f"5분봉 테마10-60 GC({bars_5}봉전, T10:{m5_t10:,.1f}>T60:{m5_t60:,.1f})"
        )
        return True, msg, gc_key, sma10_target

    def _evaluate_entry_formula(
        self,
        df_120t: Optional[pd.DataFrame],
        current_price: Optional[float] = None,
        now_time: Optional[dtime] = None,
        df_5m: Optional[pd.DataFrame] = None,
        now_dt: Optional[datetime] = None,
        df_60m: Optional[pd.DataFrame] = None,
        vwap_val: float = 0.0,
        df_1m: Optional[pd.DataFrame] = None,
    ) -> Tuple[bool, str, str, float]:
        """설정된 진입 수식(entry_formula)에 따라 필터2 매수 신호를 판정합니다."""
        if self.entry_formula == "h60_vwap_m5_tema_gc":
            df5_target = df_5m if df_5m is not None else df_120t
            return self.evaluate_60m_vwap_5m_tema_gc_entry(
                df_60m=df_60m,
                df_5m=df5_target,
                vwap_val=vwap_val,
                current_price=current_price,
                df_1m=df_1m,
                now_dt=now_dt,
                h60_lookback_bars=self.h60_gc_lookback_bars,
                m5_lookback_bars=self.m5_gc_lookback_bars,
            )
        if self.entry_formula == "5m_3pct_high_break":
            df_target = df_5m if df_5m is not None else df_120t
            return self.evaluate_5m_3pct_high_break_entry(
                df_target,
                current_price=current_price,
                now_dt=now_dt,
            )
        if self.entry_formula == "5m_gijun_tema":
            df_target = df_5m if df_5m is not None else df_120t
            return self.evaluate_5m_gijun_tema_entry(
                df_target,
                current_price=current_price,
                now_time=now_time,
                gate_p1=self.gate_tema_p1,
                gate_p2=self.gate_tema_p2,
                tema_period=self.tema_turn_period,
                max_disp_pct=self.max_gijun_gate_disp_pct,
                cutoff_time=None,
            )
        if self.entry_formula == "legacy":
            return self.evaluate_120t_sma10_wma5_20_entry(
                df_120t,
                current_price=current_price,
                max_sma120_disp_pct=self.max_f2_sma120_disp_pct,
            )
        return self.evaluate_120t_tema_turn_blue_arrow_entry(
            df_120t,
            current_price=current_price,
            now_time=now_time,
            tema_period=self.tema_turn_period,
            blue_lookback_bars=self.blue_arrow_lookback_bars,
            cutoff_time=self.entry_signal_cutoff_time,
        )

    @classmethod
    def evaluate_120t_sma10_wma5_20_entry(
        cls,
        df_120t: Optional[pd.DataFrame],
        current_price: Optional[float] = None,
        max_sma120_disp_pct: float = 5.0,
    ) -> Tuple[bool, str, str, float]:
        """
        필터 2(3중 OR 신호):
          수식1) A = MA(C, 10, 단순); M5 = MA(C, 5, 가중); M20 = MA(C, 20, 가중);
                 B_vw = ValueWhen(1, CrossUp(M5, M20), M5);
                 CrossUp(A, B_vw) && C >= MA(C, 40, 단순) && C <= MA(C, 120, 단순)*(1+max_sma120_disp_pct%)
          수식2) A = MA(C, 10, 단순); B_20 = MA(C, 20, 단순);
                 CrossUp(A, B_20) && C <= MA(C, 120, 단순)*(1+max_sma120_disp_pct%)
          수식3) SMA 40-60 데드크로스(SMA40 < SMA60) 이후 두 선이 연속 하락 추세일 때
                 SMA60 상승 전환(SMA60[-3] > SMA60[-2] < SMA60[-1])
        셋 중 하나 이상 충족 시 진입 허용.
        반환: (통과 여부, 사유, 진입 봉 dedup key, 2차 80% 매수 목표가 sma10_price)
        """
        df_work = _normalize_candle_df(df_120t)
        if df_work.empty or "close" not in df_work.columns or len(df_work) < 121:
            n_bars = len(df_work) if not df_work.empty else 0
            return False, f"120틱 봉 부족({n_bars} < 121)", "", 0.0

        close_num = pd.to_numeric(df_work["close"], errors="coerce")
        valid_mask = close_num.notna() & (close_num > 0)
        if int(valid_mask.sum()) < 121:
            return False, f"유효 종가 봉 부족({int(valid_mask.sum())} < 121)", "", 0.0

        df_work = df_work.loc[valid_mask].reset_index(drop=True)
        close_s = close_num.loc[valid_mask].astype(float).reset_index(drop=True)
        if current_price is not None and float(current_price) > 0:
            close_s.iloc[-1] = float(current_price)

        a = close_s.rolling(10).mean()
        b20 = close_s.rolling(20).mean()
        m5 = calculate_wma(close_s, 5)
        m20 = calculate_wma(close_s, 20)
        sma40 = close_s.rolling(40).mean()
        sma60 = close_s.rolling(60).mean()
        sma120 = close_s.rolling(120).mean()
        cond = (m5.shift(1) <= m20.shift(1)) & (m5 > m20)
        b_vw = pd.Series(np.where(cond, m5, np.nan), index=close_s.index).ffill()

        a_cur, a_prev = float(a.iloc[-1]), float(a.iloc[-2])
        b_vw_cur, b_vw_prev = float(b_vw.iloc[-1]), float(b_vw.iloc[-2])
        b20_cur, b20_prev = float(b20.iloc[-1]), float(b20.iloc[-2])
        c_cur = float(close_s.iloc[-1])
        s40_cur = float(sma40.iloc[-1])
        s120_cur = float(sma120.iloc[-1])

        if any(not np.isfinite(v) or v <= 0.0 for v in (a_cur, a_prev, c_cur, s120_cur)):
            return False, "SMA10/SMA120 계산 불가", "", 0.0

        s40_prev = float(sma40.iloc[-2]) if len(sma40) >= 2 else float("nan")
        s40_prev2 = float(sma40.iloc[-3]) if len(sma40) >= 3 else float("nan")
        s40_prev3 = float(sma40.iloc[-4]) if len(sma40) >= 4 else float("nan")
        s60_cur = float(sma60.iloc[-1]) if len(sma60) >= 1 else float("nan")
        s60_prev = float(sma60.iloc[-2]) if len(sma60) >= 2 else float("nan")
        s60_prev2 = float(sma60.iloc[-3]) if len(sma60) >= 3 else float("nan")
        s60_prev3 = float(sma60.iloc[-4]) if len(sma60) >= 4 else float("nan")

        has_vw = all(np.isfinite(v) and v > 0.0 for v in (b_vw_cur, b_vw_prev, s40_cur))
        has_b20 = all(np.isfinite(v) and v > 0.0 for v in (b20_cur, b20_prev))
        has_s40_60 = all(
            np.isfinite(v) and v > 0.0
            for v in (s40_cur, s40_prev, s40_prev2, s40_prev3, s60_cur, s60_prev, s60_prev2, s60_prev3)
        )
        if (not has_vw) and (not has_b20) and (not has_s40_60):
            return False, "SMA10/WMA5-20 ValueWhen·SMA20·SMA60 기준선 미형성", "", 0.0

        sma120_disp_pct = float(max_sma120_disp_pct or 0.0)
        sma120_limit = s120_cur * (1.0 + sma120_disp_pct / 100.0) if sma120_disp_pct > 0.0 else s120_cur
        sma120_ok = bool(c_cur <= sma120_limit) if sma120_disp_pct > 0.0 else bool(c_cur < s120_cur)

        sig1_cross = has_vw and (a_prev <= b_vw_prev) and (a_cur > b_vw_cur)
        sig1_ok = bool(sig1_cross and (c_cur >= s40_cur) and sma120_ok)

        sig2_cross = has_b20 and (a_prev <= b20_prev) and (a_cur > b20_cur)
        sig2_ok = bool(sig2_cross and sma120_ok)

        # 수식3: SMA 40-60 데드크로스(40 < 60) 이후 두 선 연속 하락 추세 중 SMA60 상승 전환
        sig3_ok = bool(
            has_s40_60
            and (s40_cur < s60_cur)
            and (s40_prev < s60_prev)
            and (
                (s40_cur <= s40_prev + 1e-9 and s40_prev < s40_prev2 - 1e-9)
                or (s40_prev < s40_prev2 - 1e-9 and s40_prev2 < s40_prev3 - 1e-9)
            )
            and (s60_prev < s60_prev2 - 1e-9 and s60_prev2 < s60_prev3 - 1e-9)
            and (s60_cur > s60_prev + 1e-9)
        )

        if not (sig1_ok or sig2_ok or sig3_ok):
            if (sig1_cross or sig2_cross) and (not sma120_ok):
                return False, f"SMA120 상회 제외(C:{c_cur:,.0f}>=S120한도:{sma120_limit:,.1f})", "", 0.0
            if sig1_cross and (not sig2_cross) and has_vw and c_cur < s40_cur:
                b20_txt = f"{b20_cur:,.1f}" if has_b20 else "미형성"
                return False, (
                    f"SMA40 하회(C:{c_cur:,.0f}<S40:{s40_cur:,.1f}, "
                    f"SMA20미돌파 A:{a_cur:,.1f}/{b20_txt})"
                ), "", 0.0
            vw_txt = f"{b_vw_cur:,.1f}" if has_vw else "미형성"
            b20_txt = f"{b20_cur:,.1f}" if has_b20 else "미형성"
            s60_txt = f"{s60_prev:,.1f}->{s60_cur:,.1f}" if has_s40_60 else "미형성"
            return False, (
                f"SMA10×WMA5-20 ValueWhen·SMA20·S60전환 미충족"
                f"(A:{a_cur:,.1f}/B_vw:{vw_txt}/B20:{b20_txt}, prev:{a_prev:,.1f}, S60:{s60_txt})"
            ), "", 0.0

        sma10_target = snap_price_to_krx_tick(a_cur)
        c_snapped = snap_price_to_krx_tick(c_cur)
        if sma10_target > 0 and c_snapped > 0:
            sma10_target = min(sma10_target, c_snapped)

        sma120_lbl = f"<S120:{s120_cur:,.0f}" if c_cur < s120_cur else f"<=S120한도:{sma120_limit:,.0f}"
        t_bar = cls._stable_120t_bar_key(df_work)

        s120_prev = float(sma120.iloc[-2]) if len(sma120) >= 2 else float("nan")
        b20_key = round(b20_prev, 2) if np.isfinite(b20_prev) else round(b20_cur, 2)
        s40_key = round(s40_prev, 2) if np.isfinite(s40_prev) else round(s40_cur, 2)
        s60_key = round(s60_prev, 2) if np.isfinite(s60_prev) else round(s60_cur, 2)
        s120_key = round(s120_prev, 2) if np.isfinite(s120_prev) else round(s120_cur, 2)

        if sig1_ok and sig2_ok and not sig3_ok:
            gc_key = f"SMA10_DUAL|{t_bar or round(a_prev, 2)}|{b20_key}"
            msg = (
                f"SMA10×WMA5-20+SMA20(B) 동시돌파(A:{a_cur:,.1f}>B_vw:{b_vw_cur:,.1f}/B20:{b20_cur:,.1f}, "
                f"S40:{s40_cur:,.0f}<=C:{c_cur:,.0f}{sma120_lbl})"
            )
        elif sig1_ok and not sig2_ok and not sig3_ok:
            gc_key = f"SMA10_WMA_VW|{t_bar or round(b_vw_prev, 2)}|{s40_key}"
            msg = (
                f"SMA10×WMA5-20(B) 돌파(A:{a_cur:,.1f}>B:{b_vw_cur:,.1f}, "
                f"S40:{s40_cur:,.0f}<=C:{c_cur:,.0f}{sma120_lbl})"
            )
        elif sig2_ok and not sig1_ok and not sig3_ok:
            gc_key = f"SMA10_20_GC|{t_bar or b20_key}|{s120_key}"
            msg = (
                f"SMA10×SMA20(B) 돌파(A:{a_cur:,.1f}>B:{b20_cur:,.1f}, "
                f"C:{c_cur:,.0f}{sma120_lbl})"
            )
        elif sig3_ok and not sig1_ok and not sig2_ok:
            gc_key = f"SMA60_TURN_DC|{t_bar or s60_key}|{s40_key}"
            msg = (
                f"SMA40-60 DC 후 60선 상승전환(S40:{s40_cur:,.1f}<S60:{s60_cur:,.1f}, "
                f"S60:{s60_prev2:,.1f}→{s60_prev:,.1f}→{s60_cur:,.1f}, C:{c_cur:,.0f})"
            )
        else:
            tags: List[str] = []
            if sig1_ok:
                tags.append(f"SMA10×WMA5-20(A:{a_cur:,.1f}>B:{b_vw_cur:,.1f})")
            if sig2_ok:
                tags.append(f"SMA10×SMA20(A:{a_cur:,.1f}>B:{b20_cur:,.1f})")
            if sig3_ok:
                tags.append(f"SMA60상승전환(S40:{s40_cur:,.1f}<S60:{s60_cur:,.1f})")
            gc_key = f"SMA10_MULTI|{t_bar or round(a_prev, 2)}|{s60_key}"
            msg = " + ".join(tags) + f" | C:{c_cur:,.0f}"
        return True, msg, gc_key, sma10_target

    @classmethod
    def evaluate_120t_vwap_sma3_5_entry(
        cls,
        df_120t: Optional[pd.DataFrame],
        vwap_val: float,
        current_price: Optional[float] = None,
    ) -> Tuple[bool, str, str]:
        """
        필터 2(개편): 120틱 VWAP 안착(종가 > VWAP * 1.001) + SMA 3-5 골든크로스/돌파 첫 전환 판별.
        반환: (통과 여부, 사유, 진입 봉 dedup key)
        """
        vw = float(vwap_val or 0.0)
        if not np.isfinite(vw) or vw <= 0:
            return False, "VWAP 미산출", ""

        df_work = _normalize_candle_df(df_120t)
        if df_work.empty or "close" not in df_work.columns or len(df_work) < 6:
            n_bars = len(df_work) if not df_work.empty else 0
            return False, f"120틱 봉 부족({n_bars} < 6)", ""

        close_num = pd.to_numeric(df_work["close"], errors="coerce")
        valid_mask = close_num.notna() & (close_num > 0)
        if int(valid_mask.sum()) < 6:
            return False, f"유효 종가 봉 부족({int(valid_mask.sum())} < 6)", ""

        df_work = df_work.loc[valid_mask].reset_index(drop=True)
        close_s = close_num.loc[valid_mask].astype(float).reset_index(drop=True)
        if current_price is not None and float(current_price) > 0:
            close_s.iloc[-1] = float(current_price)

        sma3 = close_s.rolling(3).mean()
        sma5 = close_s.rolling(5).mean()
        curr_close, prev_close = float(close_s.iloc[-1]), float(close_s.iloc[-2])
        s3_cur, s3_prev = float(sma3.iloc[-1]), float(sma3.iloc[-2])
        s5_cur, s5_prev = float(sma5.iloc[-1]), float(sma5.iloc[-2])
        if not (np.isfinite(s3_cur) and np.isfinite(s3_prev) and np.isfinite(s5_cur) and np.isfinite(s5_prev)):
            return False, "SMA3-5 계산 불가", ""

        vwap_floor = vw * 1.001
        curr_ok = (curr_close > vwap_floor) and (s3_cur > s5_cur)
        prev_ok = (prev_close > vwap_floor) and (s3_prev > s5_prev)
        if not (curr_ok and not prev_ok):
            return False, (
                f"VWAP+SMA3-5 진입 전환 미충족"
                f"(C:{curr_close:,.0f}/{vwap_floor:,.0f}, S3:{s3_cur:,.1f}/S5:{s5_cur:,.1f}, curr={curr_ok}, prev={prev_ok})"
            ), ""

        t_bar = str(df_work["time"].iloc[-1]).strip() if "time" in df_work.columns else ""
        gc_key = f"VWAP_SMA3_5|{t_bar or round(prev_close, 2)}|{round(s5_cur, 2)}"
        msg = f"VWAP+SMA3-5 첫돌파(C:{curr_close:,.0f}>{vwap_floor:,.0f}, S3:{s3_cur:,.1f}>S5:{s5_cur:,.1f})"
        return True, msg, gc_key

    @staticmethod
    def _extract_sma10_60_series(
        df_120t: Optional[pd.DataFrame],
        cur_px: float = 0.0,
    ) -> Tuple[pd.DataFrame, Optional[pd.Series], Optional[pd.Series], Optional[pd.Series]]:
        """120틱 DataFrame에서 단순 10이평·단순 60이평 및 종가 시계열을 추출합니다."""
        df_work = _normalize_candle_df(df_120t)
        if df_work.empty:
            return df_work, None, None, None

        close_s: Optional[pd.Series] = None
        s10_s: Optional[pd.Series] = None
        s60_s: Optional[pd.Series] = None

        if "close" in df_work.columns and len(df_work) >= 62:
            df_work = df_work.copy()
            if cur_px and cur_px > 0:
                has_forming_col = "is_forming" in df_work.columns
                last_is_closed = (
                    has_forming_col
                    and pd.notna(df_work["is_forming"].iloc[-1])
                    and (not bool(df_work["is_forming"].iloc[-1]))
                )
                if last_is_closed:
                    last_close = float(
                        pd.to_numeric(pd.Series([df_work["close"].iloc[-1]]), errors="coerce").iloc[0] or 0.0
                    )
                    if abs(last_close - float(cur_px)) > 1e-9:
                        synth = df_work.iloc[[-1]].copy()
                        synth.iat[0, synth.columns.get_loc("close")] = float(cur_px)
                        synth.iat[0, synth.columns.get_loc("is_forming")] = True
                        df_work = pd.concat([df_work, synth], ignore_index=True)
                else:
                    df_work.iat[-1, df_work.columns.get_loc("close")] = float(cur_px)
            close_num = pd.to_numeric(df_work["close"], errors="coerce")
            valid_mask = close_num.notna()
            if int(valid_mask.sum()) >= 62:
                df_work = df_work.loc[valid_mask].reset_index(drop=True)
                close_s = close_num.loc[valid_mask].astype(float).reset_index(drop=True)
                s10_s = close_s.rolling(10).mean()
                s60_s = close_s.rolling(60).mean()
        elif "sma10" in df_work.columns and "sma60" in df_work.columns and len(df_work) >= 2:
            df_work = df_work.copy()
            s10_s = pd.to_numeric(df_work["sma10"], errors="coerce")
            s60_s = pd.to_numeric(df_work["sma60"], errors="coerce")
            if "close" in df_work.columns:
                close_s = pd.to_numeric(df_work["close"], errors="coerce").astype(float)
                if cur_px and cur_px > 0 and len(close_s) > 0:
                    close_s.iloc[-1] = float(cur_px)

        return df_work, s10_s, s60_s, close_s

    @classmethod
    def evaluate_120t_sma10_60_gc(
        cls,
        df_120t: Optional[pd.DataFrame],
        current_price: Optional[float] = None,
        gc_lookback_bars: int = 2,
    ) -> Tuple[bool, str, str]:
        """
        필터 2: 120틱 단순 10-60 골든크로스(SMA10 > SMA60) 진입 신호 판별.
          - SMA10 > SMA60 정배열 상태 & 최근 gc_lookback_bars(기본 0~2봉) 이내 신규 골든크로스 발생
          - SMA10 비꺾임(cur_s10 >= prev_s10) 및 현재가 >= SMA60 지지 확인
        반환: (통과 여부, 사유, 골든크로스 봉 dedup key)
        """
        cp = float(current_price) if (current_price is not None and float(current_price) > 0) else 0.0
        df_work, s10_s, s60_s, close_s = cls._extract_sma10_60_series(df_120t, cur_px=cp)
        if s10_s is None or s60_s is None or len(s10_s) < 2:
            n_bars = len(df_work) if not df_work.empty else 0
            return False, f"120틱 봉 부족({n_bars} < 62)", ""

        cur_s10, prev_s10 = float(s10_s.iloc[-1]), float(s10_s.iloc[-2])
        cur_s60, prev_s60 = float(s60_s.iloc[-1]), float(s60_s.iloc[-2])
        cur_px = cp if cp > 0 else (float(close_s.iloc[-1]) if close_s is not None and len(close_s) > 0 else cur_s10)

        if not (np.isfinite(cur_s10) and np.isfinite(cur_s60) and np.isfinite(prev_s10) and np.isfinite(prev_s60)) or cur_s60 <= 0:
            return False, "단순10-60 계산 불가", ""

        if cur_s10 <= cur_s60:
            return False, f"단순10-60 역배열(S10:{cur_s10:,.1f} <= S60:{cur_s60:,.1f})", ""

        gc_idx: Optional[int] = None
        last_idx = len(s10_s) - 1
        max_back = max(0, int(gc_lookback_bars))
        for k in range(last_idx, max(0, last_idx - max_back - 1), -1):
            sk10, sk60 = float(s10_s.iloc[k]), float(s60_s.iloc[k])
            sp10, sp60 = float(s10_s.iloc[k - 1]), float(s60_s.iloc[k - 1])
            if not (np.isfinite(sk10) and np.isfinite(sk60) and np.isfinite(sp10) and np.isfinite(sp60)) or sp60 <= 0:
                break
            if sk10 <= sk60:
                break
            if sp10 <= sp60 and sk10 > sk60:
                gc_idx = k
                break

        if gc_idx is None:
            return False, f"단순10-60 신규 GC 미충족(최근 {max_back + 1}봉 내 교차 없음)", ""

        if cur_s10 < prev_s10:
            return False, f"단순10 기울기 꺾임({prev_s10:,.1f}->{cur_s10:,.1f})", ""

        if cur_px < cur_s60:
            return False, f"현재가({cur_px:,.0f}) < 단순60({cur_s60:,.1f})", ""

        bars_ago = last_idx - gc_idx
        t_gc = str(df_work["time"].iloc[gc_idx]).strip() if "time" in df_work.columns else ""
        ref_px = round(float(close_s.iloc[gc_idx]), 2) if close_s is not None and len(close_s) > gc_idx else round(cur_s10, 2)
        gc_key = f"SMA10_60|{t_gc or ref_px}|{round(float(s60_s.iloc[gc_idx]), 2)}"
        return True, f"120틱 단순10-60 GC({bars_ago}봉전, S10:{cur_s10:,.1f}>S60:{cur_s60:,.1f})", gc_key

    @classmethod
    def check_120t_sma10_60_entry(
        cls,
        df_120t: Optional[pd.DataFrame],
        current_price: Optional[float] = None,
        gc_lookback_bars: int = 2,
    ) -> Tuple[bool, str]:
        """필터 2: 120틱 단순 10-60 골든크로스 매수 신호 판별 (사유 반환 래퍼)."""
        ok, msg, _ = cls.evaluate_120t_sma10_60_gc(
            df_120t=df_120t,
            current_price=current_price,
            gc_lookback_bars=gc_lookback_bars,
        )
        return ok, msg

    def check_order_flow_and_accel(
        self,
        code: str,
        df_1m: Optional[pd.DataFrame],
        now_ts: Optional[float] = None,
        min_rvp_override: Optional[float] = None,
        is_nxt: Optional[bool] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        필터 3: ExecutionStrengthEngine rvp_60s >= min_rvp, 최소 실거래대금(1주 분할 스푸핑 차단),
        AND (3초 가속도 충족 OR 큰손 블록 순매수 예외).
        """
        cc = normalize_code(code)
        ts = float(now_ts if now_ts is not None else time.time())
        nxt_flag = bool(is_nxt) if is_nxt is not None else self._is_nxt_session(datetime.fromtimestamp(ts))
        norm_df_1m = _normalize_candle_df(df_1m)
        if norm_df_1m is not None and not norm_df_1m.empty:
            self._update_v_ref_cache_from_df(cc, norm_df_1m)
        metrics = self.strength_engine.evaluate_entry_strength(
            cc,
            df_1m=norm_df_1m,
            v_ref_1m=self._v_ref_cache.get(cc),
            is_nxt=nxt_flag,
            now_ts=ts,
            enforce_min_turnover=False,
            mutate_state=False,
        )
        rvp_60s = float(metrics.get("rvp_60s", 0.0) or 0.0)
        rvp_180s = float(metrics.get("rvp_180s", rvp_60s) or rvp_60s)
        rvp_valid = bool(metrics.get("rvp_valid", False))
        has_flow_detail = ("v_3m" in metrics) and ("net_buy_3m" in metrics)
        v_3m = float(metrics.get("v_3m", 0.0) or 0.0)
        net_buy_3m = float(metrics.get("net_buy_3m", 0.0) or 0.0)
        close_pos_5m = float(metrics.get("close_pos_5m", 0.5) or 0.5)
        range_5m = float(metrics.get("range_5m", 0.0) or 0.0)
        accel_3s = self._prune_and_get_accel_3s(cc)
        req_rvp = float(min_rvp_override if min_rvp_override is not None else self.min_rvp_60s)

        _, _, _, sess_rho = get_session_info(ts, is_nxt=nxt_flag)
        sess_s = 0.2 if nxt_flag else max(0.2, min(1.0, float(sess_rho)))
        v_3m_floor = self.min_v_3m_anti_spoof_won * sess_s

        spoof_blocked = False
        net_sell_blocked = False
        fail_reasons: List[str] = []
        if has_flow_detail:
            if self.min_v_3m_anti_spoof_won > 0.0 and v_3m < v_3m_floor:
                spoof_blocked = True
                fail_reasons.append(f"3분거래대금미달({v_3m/1e6:.1f}M<{v_3m_floor/1e6:.1f}M)")
            if net_buy_3m <= 0.0:
                net_sell_blocked = True
                fail_reasons.append(f"3분순매수음전({net_buy_3m/1e6:+.1f}M)")

        accel_combo_used = False
        block_buy_used = False
        accel_ok = accel_3s >= float(self.min_accel_3s)
        if not accel_ok:
            if self.min_accel_3s >= MIN_TICK_COUNT_3S:
                # 엄격 모드(기본30) 소폭 하회 시(20~29건), 거래량비율 RVP60>=150% 동반이면 수급 유입 인정
                if accel_3s >= 20.0 and rvp_60s >= max(req_rvp, 150.0):
                    accel_ok = True
                    accel_combo_used = True
            else:
                # 눌림목 반등 완화 모드: 3초 가속도 소폭 미달 시에도 RVP60>=130% 강세면 복합 통과
                if accel_3s >= min(float(self.min_accel_3s), 6.0) and rvp_60s >= max(req_rvp, 130.0):
                    accel_ok = True
                    accel_combo_used = True

        if not accel_ok and has_flow_detail and self.block_buy_min_net_won > 0.0:
            block_net_req = self.block_buy_min_net_won * sess_s
            box_shape_ok = (range_5m <= 0.05) or (close_pos_5m >= 0.55)
            if (
                rvp_valid
                and rvp_60s >= max(req_rvp, 140.0)
                and rvp_60s >= (rvp_180s * 0.98)
                and net_buy_3m >= block_net_req
                and box_shape_ok
            ):
                accel_ok = True
                block_buy_used = True

        passed = bool(
            rvp_valid
            and rvp_60s >= req_rvp
            and accel_ok
            and (not spoof_blocked)
            and (not net_sell_blocked)
        )
        if not passed:
            if not rvp_valid:
                fail_reasons.append(f"rvp_valid=False({metrics.get('reason') or '워밍업미달'})")
            if rvp_60s < req_rvp:
                fail_reasons.append(f"rvp60={rvp_60s:.1f}%<{req_rvp:.0f}%")
            if not accel_ok:
                fail_reasons.append(
                    f"accel3s={accel_3s:.1f}<{self.min_accel_3s}(rvp60={rvp_60s:.1f}%,net3m={net_buy_3m/1e6:+.1f}M)"
                )
        info = {
            **metrics,
            "rvp_60s": round(rvp_60s, 2),
            "accel_3s": accel_3s,
            "min_rvp_60s": req_rvp,
            "min_accel_3s": self.min_accel_3s,
            "accel_combo_used": accel_combo_used,
            "block_buy_used": block_buy_used,
            "spoof_blocked": spoof_blocked,
            "net_sell_blocked": net_sell_blocked,
            "fail_reason": ", ".join(fail_reasons) if not passed else "OK",
            "filter3_passed": passed,
        }
        return passed, info

    def is_entry_time_allowed(self, now_t: dtime, is_breaking_catalyst: bool = False) -> Tuple[bool, str]:
        """
        시간대 게이트 (기본 09:02~20:00 허용: 08:00~08:50 NXT 프리마켓 및 09:00~09:02 장초 2분은 데이터 수합/고저점 탐색 전용,
        15:30~15:40 전환 동시호가 및 force_exit 이후 제외):
          1) entry_start ~ entry_end: 모든 적격 후보 허용
          2) entry_end < t <= breaking_entry_end: BREAKING_CATALYST 등급만 조건부 개방
        """
        if self.entry_start_time < dtime(9, 0, 0) and (dtime(8, 50, 0) <= now_t < dtime(9, 0, 0)):
            return False, f"개장 동시호가 준비시간({now_t.strftime('%H:%M:%S')})"
        if now_t < self.entry_start_time:
            if dtime(8, 0, 0) <= now_t < dtime(9, 0, 0):
                return False, f"NXT 프리마켓 매수 비활성(데이터 수합 전용 {now_t.strftime('%H:%M:%S')} < {self.entry_start_time.strftime('%H:%M')})"
            return False, f"장초 고저점 탐색 대기({now_t.strftime('%H:%M:%S')} < {self.entry_start_time.strftime('%H:%M')})"
        if self.entry_end_time > dtime(15, 30, 0) and (dtime(15, 30, 0) < now_t < dtime(15, 40, 0)):
            return False, f"애프터마켓 전환 준비시간({now_t.strftime('%H:%M:%S')})"
        if self.entry_start_time <= self.force_exit_time <= self.entry_end_time and now_t >= self.force_exit_time:
            return False, f"강제청산 시간 도달 이후 신규진입 제한({now_t.strftime('%H:%M:%S')})"
        if self.entry_start_time <= now_t <= self.entry_end_time:
            return True, "NORMAL_WINDOW"
        breaking_mode_enabled = bool(self.dry_run or self.allow_live_breaking)
        if is_breaking_catalyst and breaking_mode_enabled and (self.entry_end_time < now_t <= self.breaking_entry_end_time):
            return True, "BREAKING_WINDOW"
        return False, f"진입 허용 시간 외({now_t.strftime('%H:%M:%S')})"

    def _record_opening_range_tick(self, code: str, price: float, date_s: str) -> None:
        """정규장 장초 1~2분간(09:00~opening_range_end_time)의 고점·저점을 기록합니다."""
        cc = normalize_code(code)
        if not cc or price <= 0.0:
            return
        if self._opening_ranges_date != date_s:
            self._opening_ranges.clear()
            self._opening_ranges_date = date_s
        rec = self._opening_ranges.get(cc)
        if rec is None or rec.get("date") != date_s:
            self._opening_ranges[cc] = {
                "date": date_s,
                "open_high": float(price),
                "open_low": float(price),
                "open_first": float(price),
                "ticks": 1,
            }
        else:
            if price > rec["open_high"]:
                rec["open_high"] = float(price)
            if price < rec["open_low"]:
                rec["open_low"] = float(price)
            rec["ticks"] = int(rec.get("ticks", 0) or 0) + 1

    def _get_opening_range(
        self,
        code: str,
        df_1m: Optional[pd.DataFrame] = None,
        now_dt: Optional[datetime] = None,
    ) -> Optional[Dict[str, float]]:
        """WS 장초 틱 우선, 미수신 시 당일 1분봉 [09:00, opening_range_end_time) 고저점 폴백."""
        cc = normalize_code(code)
        now = now_dt or datetime.now()
        today_ymd = now.strftime("%Y%m%d")
        rec = self._opening_ranges.get(cc)
        if rec and rec.get("date") == today_ymd and rec.get("open_high", 0.0) > 0 and rec.get("open_low", 0.0) > 0:
            hi = float(rec["open_high"])
            lo = float(rec["open_low"])
            return {
                "open_high": hi,
                "open_low": lo,
                "open_mid": (hi + lo) / 2.0,
                "range_pct": ((hi - lo) / lo * 100.0) if lo > 0 else 0.0,
            }

        today_df1, _ = self._extract_today_df1_and_vwap(df_1m, today_ymd)
        if today_df1.empty:
            return None
        try:
            times_s = None
            if isinstance(today_df1.index, pd.DatetimeIndex):
                times_s = today_df1.index.time
            elif "time" in today_df1.columns:
                t_parsed = pd.to_datetime(today_df1["time"], errors="coerce")
                if t_parsed.notna().any():
                    times_s = t_parsed.dt.time
            if times_s is None:
                return None
            mask = [(t is not None) and (dtime(9, 0, 0) <= t < self.opening_range_end_time) for t in times_s]
            sub = today_df1.loc[mask]
            if sub.empty:
                return None
            hi_col = "high" if "high" in sub.columns else "close"
            lo_col = "low" if "low" in sub.columns else "close"
            hi = float(pd.to_numeric(sub[hi_col], errors="coerce").dropna().max())
            lo = float(pd.to_numeric(sub[lo_col], errors="coerce").dropna().min())
            if hi > 0 and lo > 0 and hi >= lo:
                return {
                    "open_high": hi,
                    "open_low": lo,
                    "open_mid": (hi + lo) / 2.0,
                    "range_pct": ((hi - lo) / lo * 100.0),
                }
        except Exception:
            return None
        return None

    @staticmethod
    def _count_today_120t_bars(df_120t: Optional[pd.DataFrame], today_ymd: str) -> int:
        df_c = _normalize_candle_df(df_120t)
        if df_c.empty:
            return 0
        if "time" in df_c.columns:
            t_s = df_c["time"].astype(str).str.replace("-", "").str.replace("/", "")
            hit = t_s.str.startswith(today_ymd).sum()
            if hit > 0:
                return int(hit)
        return int(len(df_c))

    def _log_market_index_block(
        self,
        code: str,
        name: str,
        market: str,
        idx_eval: Dict[str, Any],
        now_ts: float,
        suffix: str = "",
    ) -> None:
        cc = normalize_code(code)
        last_ts = self._last_block_log_ts.get(cc)
        if last_ts is None or now_ts < last_ts or (now_ts - last_ts) >= self._block_log_throttle_sec:
            sfx = f" {suffix}" if suffix else ""
            logger.info(
                f"🚫 [{name or cc}({cc}, {market}, 프록시:{idx_eval['proxy_code']})] {idx_eval['reason']}{sfx} "
                f"(지수현재가:{idx_eval['last_price']:,.0f}, VWAP:{idx_eval['vwap']:,.1f}, 3분:{idx_eval['change_3m_pct']:+.2f}%)"
            )
            self._last_block_log_ts[cc] = now_ts

    def _log_overheat_block(
        self,
        code: str,
        name: str,
        price: float,
        reason: str,
        now_ts: float,
    ) -> None:
        cc = normalize_code(code)
        last_ts = self._last_overheat_log_ts.get(cc)
        if last_ts is None or now_ts < last_ts or (now_ts - last_ts) >= self._block_log_throttle_sec:
            logger.info(f"🔥 [{name or cc}({cc})] OVERHEAT_BLOCK: {reason} (현재가:{price:,.0f}원)")
            self._last_overheat_log_ts[cc] = now_ts

    def _log_120t_entry_block(self, code: str, name: str, filter_msg: str, now_ts: float) -> None:
        cc = normalize_code(code)
        msg_tag = str(filter_msg or "").split("(")[0].strip()
        prev = self._last_120t_filter_log.get(cc)
        if prev is None or prev[1] != msg_tag or now_ts < prev[0] or (now_ts - prev[0]) >= self._block_log_throttle_sec:
            logger.info(f"🚫 [{name or cc}({cc})] 120T_OVERHEAT_BLOCK: {filter_msg}")
            self._last_120t_filter_log[cc] = (now_ts, msg_tag)

    def _log_decision_summary(
        self,
        *,
        status: str,
        code: str,
        name: str,
        price: float,
        gate_diff_pct: float,
        f1_ok: bool,
        f2_detail: str,
        f2_ok: bool,
        rvp60: float,
        accel3s: float,
        net3m: float,
        f3_ok: bool,
        block_reason: str,
        reject_stage: str,
        now_ts: float,
    ) -> None:
        """필터 1·2·3 수치를 모두 계산한 뒤 전용 decision 로거에 통합 판정 내역을 기록합니다."""
        cc = normalize_code(code)
        sig_key = (status, bool(f1_ok), bool(f2_ok), bool(f3_ok), reject_stage)
        if status != "BUY_SIGNAL":
            prev = self._last_decision_log.get(cc)
            if (
                prev is not None
                and prev[1] == sig_key
                and now_ts >= prev[0]
                and (now_ts - prev[0]) < self.decision_log_throttle_sec
            ):
                return
        self._last_decision_log[cc] = (now_ts, sig_key)
        decision_logger.info(
            f"[{status}] {name or cc}({cc}) | 현재가:{price:,.0f} | "
            f"F1_관문괴리:{gate_diff_pct:+.2f}%({f1_ok}) | "
            f"F2_지표:{f2_detail}({f2_ok}) | "
            f"F3_RVP:{rvp60:.1f}%/A3s:{accel3s:.1f}/순매수:{net3m:+.1f}M({f3_ok}) | "
            f"사유:{block_reason}"
        )

    def _log_filter_reject(self, code: str, name: str, tag: str, reason: str, now_ts: float) -> None:
        """[필터1/2/3] 진입 탈락 사유를 종목·단계별 60초 간격으로 기록."""
        cc = normalize_code(code)
        key = (cc, str(tag))
        last_ts = self._last_filter_reject_log.get(key)
        if last_ts is None or now_ts < last_ts or (now_ts - last_ts) >= self._filter_reject_log_throttle_sec:
            logger.info(f"⏭️ [{name or cc}({cc})] {tag}: {reason}")
            self._last_filter_reject_log[key] = now_ts

    @staticmethod
    def _extract_today_df1_and_vwap(df_1m: Optional[pd.DataFrame], today_ymd: str) -> Tuple[pd.DataFrame, float]:
        """당일 1분봉 슬라이스와 거래량가중평균가격(VWAP) 산출."""
        vwap_val = 0.0
        df1 = _normalize_candle_df(df_1m)
        if df1.empty or "close" not in df1.columns:
            return df1, vwap_val

        today_df1 = df1
        has_time_meta = False
        if isinstance(df1.index, pd.DatetimeIndex):
            has_time_meta = True
            today_df1 = df1[df1.index.strftime("%Y%m%d") == today_ymd]
        elif "time" in df1.columns:
            t_parsed = pd.to_datetime(df1["time"], errors="coerce")
            if t_parsed.notna().any():
                has_time_meta = True
                today_df1 = df1[t_parsed.dt.strftime("%Y%m%d") == today_ymd]
        elif "date" in df1.columns:
            d_str = df1["date"].astype(str).str.replace("-", "").str.replace("/", "").str[:8]
            if (d_str.str.len() == 8).any():
                has_time_meta = True
                today_df1 = df1[d_str == today_ymd]

        if not has_time_meta:
            today_df1 = df1

        if not today_df1.empty and "volume" in today_df1.columns:
            vol_s = today_df1["volume"].fillna(0.0).astype(float)
            cls_s = today_df1["close"].astype(float)
            valid_v = (vol_s > 0) & (cls_s > 0)
            if valid_v.any():
                v_sum = float(vol_s[valid_v].sum())
                if v_sum > 0:
                    vwap_val = float((cls_s[valid_v] * vol_s[valid_v]).sum() / v_sum)
        return today_df1, vwap_val

    def _compute_overheat_metrics(
        self,
        code: str,
        df_120t: Optional[pd.DataFrame],
        df_1m: Optional[pd.DataFrame],
        now_dt: datetime,
        now_ts: float,
    ) -> Tuple[float, float, float]:
        """후보 종목의 (당일 VWAP, 120틱 60이평, 최근 5분 저점) 산출."""
        cc = normalize_code(code)
        today_ymd = now_dt.strftime("%Y%m%d")
        ma60_val = 0.0
        low_candidates: List[float] = []

        # 1) 1분봉 기준 당일 VWAP & 최근 5분 저점
        today_df1, vwap_val = self._extract_today_df1_and_vwap(df_1m, today_ymd)
        if not today_df1.empty and "close" in today_df1.columns:
            low_col = "low" if "low" in today_df1.columns else "close"
            low_s = pd.to_numeric(today_df1[low_col].tail(5), errors="coerce").dropna()
            low_s = low_s[low_s > 0]
            if not low_s.empty:
                low_candidates.append(float(low_s.min()))

        if vwap_val <= 0:
            vw_st = self._stock_vwap_state.get(cc)
            if vw_st and vw_st.get("date") == today_ymd and float(vw_st.get("cum_vol", 0) or 0) > 0:
                vwap_val = float(vw_st["cum_pv"]) / float(vw_st["cum_vol"])

        # 최근 5분(300초) 실시간 0B 틱 저점 병합
        for tk in self._raw_ticks_recent.get(cc, []):
            tk_ts = tk.get("ts")
            tk_px = float(tk.get("price", 0.0) or 0.0)
            if tk_px <= 0:
                continue
            if tk_ts is not None:
                if (now_ts - 300.0) <= float(tk_ts) <= now_ts:
                    low_candidates.append(tk_px)
            else:
                t_str = str(tk.get("time") or "")
                if t_str[:10].replace("-", "") == today_ymd:
                    try:
                        t_dt = datetime.strptime(t_str[:19], "%Y-%m-%d %H:%M:%S")
                        if 0.0 <= (now_dt - t_dt).total_seconds() <= 300.0:
                            low_candidates.append(tk_px)
                    except ValueError:
                        pass

        # 2) 주력 차트(5분봉 또는 120틱) 60이평 (WMA60)
        df120 = _normalize_candle_df(df_120t)
        if df120.empty and cc in self.data_managers:
            if self.chart_timeframe == "5m" and hasattr(self.data_managers[cc], "get_completed_and_current_5m_candles"):
                bars = self.data_managers[cc].get_completed_and_current_5m_candles()
            else:
                bars = list(self.data_managers[cc].candles_120t)
            if bars:
                df120 = _normalize_candle_df(pd.DataFrame(bars))
        if not df120.empty and "close" in df120.columns and len(df120) >= 60:
            if "wma60" in df120.columns:
                w60 = pd.to_numeric(df120["wma60"], errors="coerce").dropna()
            else:
                w60 = calculate_wma(df120["close"].astype(float), 60).dropna()
            if not w60.empty:
                val = float(w60.iloc[-1])
                if np.isfinite(val) and val > 0:
                    ma60_val = val

        recent_5m_low = min(low_candidates) if low_candidates else 0.0
        return vwap_val, ma60_val, recent_5m_low

    def _evaluate_first_buy_conviction(
        self,
        code: str,
        price: float,
        df_120t: Optional[pd.DataFrame],
        df_daily: Optional[pd.DataFrame],
        df_1m: Optional[pd.DataFrame],
        vwap_val: float,
        f3_info: Dict[str, Any],
        q_metrics: Dict[str, Any],
        now_dt: datetime,
    ) -> Tuple[bool, str]:
        """첫 번째 매매(trade_count == 0)만큼은 손실 확률을 최소화하는 고확신 무패 가드."""
        today_ymd = now_dt.strftime("%Y%m%d")
        fails: List[str] = []

        # 1) 주력 차트 중기 추세 정배열 (SMA60 > SMA120) — 60분봉 TEMA10-60 전략은 60분봉 정배열로 대체
        if self.entry_formula != "h60_vwap_m5_tema_gc":
            tf_lbl = "5분봉" if self.chart_timeframe == "5m" else "120틱"
            df120 = _normalize_candle_df(df_120t)
            if df120.empty or "close" not in df120.columns:
                fails.append(f"{tf_lbl} 차트 미형성")
            else:
                c120 = pd.to_numeric(df120["close"], errors="coerce").dropna().astype(float).reset_index(drop=True)
                c120 = c120[c120 > 0]
                if len(c120) < 120:
                    fails.append(f"{tf_lbl} 봉 부족({len(c120)}<120)")
                else:
                    if price > 0:
                        c120.iloc[-1] = float(price)
                    s60 = float(c120.rolling(60).mean().iloc[-1])
                    s120 = float(c120.rolling(120).mean().iloc[-1])
                    if (not np.isfinite(s60)) or (not np.isfinite(s120)) or s60 <= s120:
                        fails.append(f"중기역배열(SMA60:{s60:,.1f}<=SMA120:{s120:,.1f})")

        # 2) 일중 VWAP 상단 안착 필수
        if vwap_val <= 0.0:
            fails.append("당일VWAP 미형성")
        elif price <= vwap_val * (1.0 if self.entry_formula == "h60_vwap_m5_tema_gc" else 1.001):
            fails.append(f"VWAP하단({price:,.0f}<=VWAP:{vwap_val:,.0f})")

        # 3) 전일 종가 대비 당일 상승 탄력 (60분봉+VWAP 모드는 60m·VWAP 돌파가 대체)
        if self.entry_formula != "h60_vwap_m5_tema_gc":
            prev_close = self._extract_prev_close(df_daily, today_ymd)
            if prev_close > 0.0:
                day_ret = ((price - prev_close) / prev_close) * 100.0
                if day_ret < self.first_buy_min_day_ret_pct:
                    fails.append(f"당일상승탄력부족({day_ret:+.2f}%<+{self.first_buy_min_day_ret_pct:g}%)")

        # 4) 5분 캔들 위치 (장대 윗꼬리·5분 저점 이탈 회피)
        if q_metrics.get("has_candle_shape"):
            cpos_5m = float(q_metrics.get("close_pos_5m", 0.0) or 0.0)
            if cpos_5m < self.first_buy_min_close_pos_5m:
                fails.append(f"5분박스약세({cpos_5m:.2f}<{self.first_buy_min_close_pos_5m:.2f})")

        # 5) 실시간 매수 수급(0B RVP60+순매수) 또는 1분봉 거래량 확장 확인
        rvp_valid = bool(f3_info.get("rvp_valid", False))
        rvp_60s = float(f3_info.get("rvp_60s", 0.0) or 0.0)
        has_flow_detail = ("v_3m" in f3_info) and ("net_buy_3m" in f3_info)
        net_buy_3m = float(f3_info.get("net_buy_3m", 0.0) or 0.0)

        today_df1, _ = self._extract_today_df1_and_vwap(df_1m, today_ymd)
        vol_ratio_1m = 0.0
        if not today_df1.empty and "volume" in today_df1.columns and len(today_df1) >= 3:
            vols = pd.to_numeric(today_df1["volume"], errors="coerce").fillna(0.0)
            cur_v = float(vols.iloc[-1])
            prev_v = float(vols.iloc[-2])
            use_prev = prev_v > 0.0 and cur_v < prev_v * 0.25 and len(vols) >= 4
            eval_v = prev_v if use_prev else cur_v
            base_slice = vols.iloc[-7:-2] if use_prev else vols.iloc[-6:-1]
            pos_base = base_slice[base_slice > 0]
            if not pos_base.empty:
                vol_ratio_1m = eval_v / float(pos_base.mean())

        if rvp_valid:
            if rvp_60s < self.first_buy_min_rvp_60s:
                fails.append(f"체결강도부족(RVP60:{rvp_60s:.1f}%<{self.first_buy_min_rvp_60s:.0f}%)")
            if has_flow_detail and net_buy_3m <= 0.0:
                fails.append(f"3분순매수음전({net_buy_3m/1e6:+.1f}M)")
        elif vol_ratio_1m > 0.0:
            if vol_ratio_1m < self.first_buy_min_vol_ratio_1m:
                fails.append(f"1분거래량급감({vol_ratio_1m:.2f}x<{self.first_buy_min_vol_ratio_1m:.2f}x)")
            if has_flow_detail and net_buy_3m <= 0.0:
                fails.append(f"3분순매수음전({net_buy_3m/1e6:+.1f}M)")
        else:
            fails.append("첫매수 수급·거래량 데이터 워밍업 대기")

        if fails:
            return False, "첫매수 무패가드 미달(" + ", ".join(fails) + ")"
        return True, "OK"

    def evaluate_entry_candidate(
        self,
        code: str,
        name: str,
        price: float,
        df_120t: Optional[pd.DataFrame],
        df_2m: Optional[pd.DataFrame],
        df_daily: Optional[pd.DataFrame],
        df_1m: Optional[pd.DataFrame] = None,
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
        require_condition_pick: bool = True,
        market: Optional[str] = None,
        df_5m: Optional[pd.DataFrame] = None,
        df_60m: Optional[pd.DataFrame] = None,
    ) -> Dict[str, Any]:
        """조건검색 편입 후보 종목에 대한 시장 지수 필터 + 3중 진입 필터 종합 판정."""
        cc = normalize_code(code)
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())

        # 조건검색/Tier-1 메타 선조회 (시간대 게이트 + VI·오후 보수화 판별)
        pick = self._get_active_pick_meta(cc)
        allow_breaking = bool(pick and str(pick.get("catalyst_tier", "")).upper() == "BREAKING_CATALYST")

        # 시간대 게이트 (기본 09:03 ~ 10:30, BREAKING_CATALYST는 14:20까지 조건부 개방)
        win_ok, win_reason = self.is_entry_time_allowed(now.time(), is_breaking_catalyst=allow_breaking)
        if not win_ok:
            return {"should_buy": False, "code": cc, "reason": win_reason}
        if self.state.get("position") is not None:
            return {"should_buy": False, "code": cc, "reason": "1슬롯 이미 보유 중"}

        if cc in MARKET_INDEX_PROXY_SET:
            return {"should_buy": False, "code": cc, "reason": "지수 프록시 ETF 매매 격리 제외"}

        if require_condition_pick:
            if not pick or not pick.get("active"):
                return {"should_buy": False, "code": cc, "reason": "실시간 조건검색/Tier-1 미편입 종목"}

        if pick:
            if self.enable_emergency_block and (
                bool(pick.get("is_emergency_block", False)) or str(pick.get("catalyst_tier", "")).upper() == "BLOCKED"
            ):
                return {"should_buy": False, "code": cc, "reason": "긴급 악재/DART VETO 차단 종목"}
            vi_stat = str(pick.get("vi_status", "") or "").upper()
            vi_rel_ts = float(pick.get("vi_release_ts", 0.0) or 0.0)
            if vi_stat == "HALTED":
                return {"should_buy": False, "code": cc, "reason": "VI 발동 정지 중 매수 대기"}
            if self.vi_cooldown_sec > 0.0 and vi_rel_ts > 0.0 and 0.0 <= (ts - vi_rel_ts) < self.vi_cooldown_sec:
                return {"should_buy": False, "code": cc, "reason": f"VI 해제 {self.vi_cooldown_sec:g}초 쿨다운 중({ts - vi_rel_ts:.0f}s)"}

        # 일봉 봇 보유·예정 종목 실시간 재확인 격리
        if cc in self.load_daily5_excluded_codes(now_dt=now):
            return {"should_buy": False, "code": cc, "reason": "일봉 봇 보유/예정 종목 격리 제외"}

        # 유동성·호가 가드 (0 이하 시 규제 비활성)
        pt_blocked, tick_pct = self._is_price_or_tick_blocked(price)
        if pt_blocked:
            return {"should_buy": False, "code": cc, "reason": f"유동성·호가 가드 미달({price:,.0f}원, {tick_pct:.3f}%>{self.max_tick_pct:g}%)"}

        # 실시간 시장 지수 프록시 필터 (KOSPI=122630 / KOSDAQ·미확인=233740)
        mkt = self._resolve_stock_market(cc, explicit_market=market)
        idx_eval: Optional[Dict[str, Any]] = None
        if self.enable_market_filter:
            idx_eval = self.market_index_filter.evaluate(market=mkt, now_dt=now, now_ts=ts)
            if idx_eval.get("blocked"):
                self._log_market_index_block(cc, name, mkt, idx_eval, now_ts=ts)
                return {
                    "should_buy": False,
                    "code": cc,
                    "market": mkt,
                    "market_index": idx_eval,
                    "reason": idx_eval["reason"],
                }

        # 1) 과열 기준 정리: VWAP 대비 기본 +5.0%만 유지 (오후장 WMA60 +1.5% / 5분저점 +3.5% 감축 제거)
        is_afternoon_breaking = win_reason == "BREAKING_WINDOW"
        is_lunch = dtime(11, 30, 0) <= now.time() < dtime(13, 30, 0)
        nxt_flag = self._is_nxt_session(now)
        is_late_power_window = bool(self.enable_late_power_filter and now.time() >= self.late_session_start_time)
        eff_min_rvp = (
            max(self.min_rvp_60s, 115.0 if is_lunch else 120.0)
            if is_afternoon_breaking
            else self.min_rvp_60s
        )
        if is_late_power_window:
            eff_min_rvp = max(eff_min_rvp, self.late_min_rvp_60s)

        if self.chart_timeframe == "5m":
            df_signal = df_5m if df_5m is not None else self._get_5m_df(cc)
        else:
            df_signal = df_120t
        df_60m_sig = (
            df_60m
            if df_60m is not None
            else (self._get_60m_df(cc, df_5m=df_signal) if self.entry_formula == "h60_vwap_m5_tema_gc" else None)
        )

        vwap_val, ma60_val, low_5m_val = self._compute_overheat_metrics(
            cc, df_120t=df_signal, df_1m=df_1m, now_dt=now, now_ts=ts
        )

        # 2) 필터 1~3 지표 전체 선계산 (탈락 사유·통합 decision 로깅 시 3중 필터 수치 동시 관측)
        gate_ok, gate_msg, macro_gate_vals = self._inspect_macro_theme_gates(
            price, df_2m=df_2m, df_daily=df_daily
        )
        gate_price, gate_line_src = self.extract_entry_gate_line(
            price,
            df_120t=df_signal,
            df_2m=df_2m,
            df_daily=df_daily,
        )
        gate_chase_mult = (1.0 + self.max_gate_chase_pct / 100.0) if self.max_gate_chase_pct > 0.0 else 0.0
        f1_chase_ok = not (gate_price > 0 and gate_chase_mult > 0.0 and price > gate_price * gate_chase_mult)
        f1_ok = bool(gate_ok and f1_chase_ok) if self.enable_macro_gate_filter else True
        if gate_ok and gate_price > 0:
            ref_gate_px = gate_price
        elif macro_gate_vals:
            failed_above = [g for g in macro_gate_vals if g > 0 and price < g * 0.998]
            ref_gate_px = max(failed_above) if failed_above else (gate_price if gate_price > 0 else max(macro_gate_vals))
        else:
            ref_gate_px = gate_price
        gate_diff_pct = (((price - ref_gate_px) / ref_gate_px) * 100.0) if ref_gate_px > 0 else 0.0

        f2_formula_ok, f2_msg, entry_gc_key, sma10_buy2_px = self._evaluate_entry_formula(
            df_120t,
            current_price=price,
            now_time=now.time(),
            df_5m=df_signal if self.chart_timeframe == "5m" else None,
            now_dt=now,
            df_60m=df_60m_sig,
            vwap_val=vwap_val,
            df_1m=df_1m,
        )
        eff_vwap_disp_pct = (
            self.max_vwap_disp_pct + self.f2_signal_vwap_bonus_pct
            if (self.max_vwap_disp_pct > 0.0 and f2_formula_ok)
            else self.max_vwap_disp_pct
        )
        overheated, overheat_reason = is_overheated_entry(
            current_price=price,
            vwap=vwap_val,
            ma60_120t=ma60_val,
            recent_5m_low=low_5m_val,
            max_vwap_disp_pct=eff_vwap_disp_pct,
            max_ma60_disp_pct=self.max_ma60_disp_pct,
            max_5m_surge_pct=self.max_5m_surge_pct,
        )
        is_f2_dup = bool(
            f2_formula_ok
            and entry_gc_key
            and entry_gc_key == str(self.state.get("last_entry_gc_key") or "")
            and normalize_code(self.state.get("last_entry_gc_code") or cc) == cc
        )
        is_f2_cooldown = bool(
            f2_formula_ok
            and (not is_f2_dup)
            and self._is_code_in_exit_or_evict_cooldown(cc, ts=ts, allow_breaking=allow_breaking)
        )
        f2_ok = bool(f2_formula_ok and (not is_f2_dup) and (not is_f2_cooldown))
        trigger_tag = f2_msg

        f3_ok, f3_info = self.check_order_flow_and_accel(
            cc, df_1m=df_1m, now_ts=ts, min_rvp_override=eff_min_rvp, is_nxt=nxt_flag
        )
        rvp60 = float(f3_info.get("rvp_60s", 0.0) or 0.0)
        accel3s = float(f3_info.get("accel_3s", 0.0) or 0.0)
        net3m = float(f3_info.get("net_buy_3m", 0.0) or 0.0) / 1e6
        f3_msg = f3_info.get("fail_reason") or (
            f"rvp_valid={f3_info.get('rvp_valid')}, "
            f"rvp60={f3_info.get('rvp_60s')}%<{eff_min_rvp}%, "
            f"accel3s={f3_info.get('accel_3s')}<{self.min_accel_3s}"
        )

        # 단계별 차단 판정 및 decision_logger 통합 출력
        if overheated:
            reason_out = f"OVERHEAT_BLOCK: {overheat_reason}"
            self._log_overheat_block(cc, name, price, overheat_reason, now_ts=ts)
            self._log_decision_summary(
                status="OVERHEAT", code=cc, name=name, price=price,
                gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                f2_detail=f2_msg, f2_ok=f2_ok,
                rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                block_reason=reason_out, reject_stage="OVERHEAT", now_ts=ts,
            )
            return {
                "should_buy": False,
                "code": cc,
                "market": mkt,
                "overheat_reason": overheat_reason,
                "reason": reason_out,
            }

        if self.enable_macro_gate_filter and (not gate_ok):
            reason_out = f"[필터1 미달] {gate_msg}"
            self._log_filter_reject(cc, name, "필터1 미달", gate_msg, now_ts=ts)
            self._log_decision_summary(
                status="REJECT", code=cc, name=name, price=price,
                gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                f2_detail=f2_msg, f2_ok=f2_ok,
                rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                block_reason=reason_out, reject_stage="F1_GATE", now_ts=ts,
            )
            return {"should_buy": False, "code": cc, "reason": reason_out}

        if (self.enable_macro_gate_filter or self.max_gate_chase_pct > 0.0) and (not f1_chase_ok):
            chase_limit_px = gate_price * gate_chase_mult if gate_chase_mult > 0.0 else gate_price
            chase_msg = f"관문선 추격 상한 초과({price:,.0f} > {chase_limit_px:,.0f}, +{self.max_gate_chase_pct:g}%)"
            reason_out = f"[필터1 미달] {chase_msg}"
            self._log_filter_reject(cc, name, "필터1 추격차단", chase_msg, now_ts=ts)
            self._log_decision_summary(
                status="REJECT", code=cc, name=name, price=price,
                gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                f2_detail=f2_msg, f2_ok=f2_ok,
                rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                block_reason=reason_out, reject_stage="F1_CHASE", now_ts=ts,
            )
            return {"should_buy": False, "code": cc, "reason": reason_out}

        if not f2_formula_ok:
            reason_out = f"[필터2 미달] {f2_msg}"
            self._log_filter_reject(cc, name, "필터2 미달", f2_msg, now_ts=ts)
            self._log_decision_summary(
                status="REJECT", code=cc, name=name, price=price,
                gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                f2_detail=f2_msg, f2_ok=f2_ok,
                rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                block_reason=reason_out, reject_stage="F2_FORMULA", now_ts=ts,
            )
            return {"should_buy": False, "code": cc, "reason": reason_out}

        if is_f2_dup:
            dup_msg = f"동일 매수 신호 파동 기매매({entry_gc_key})"
            reason_out = f"[필터2 중복차단] {dup_msg}"
            self._log_filter_reject(cc, name, "필터2 중복차단", dup_msg, now_ts=ts)
            self._log_decision_summary(
                status="REJECT", code=cc, name=name, price=price,
                gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                f2_detail=f2_msg, f2_ok=f2_ok,
                rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                block_reason=reason_out, reject_stage="F2_DUP", now_ts=ts,
            )
            return {"should_buy": False, "code": cc, "reason": reason_out}

        if is_f2_cooldown:
            reason_out = "청산·퇴출 재진입 쿨다운 중"
            self._log_decision_summary(
                status="REJECT", code=cc, name=name, price=price,
                gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                f2_detail=f2_msg, f2_ok=f2_ok,
                rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                block_reason=reason_out, reject_stage="COOLDOWN", now_ts=ts,
            )
            return {"should_buy": False, "code": cc, "reason": reason_out}

        orng = self._get_opening_range(cc, df_1m=df_1m, now_dt=now)
        open_pos = 0.0
        if orng is not None:
            span = orng["open_high"] - orng["open_low"]
            open_pos = (price - orng["open_low"]) / span if span > 0 else 0.0
        if (
            orng is not None
            and self.opening_range_max_pos > 0.0
            and self.opening_range_end_time <= now.time() < self.opening_range_guard_end_time
            and orng["range_pct"] >= 0.5
        ):
            if open_pos > self.opening_range_max_pos and price > orng["open_low"] * 1.005:
                or_msg = (
                    f"장초 2분 고저범위 상단 대기(현재:{price:,.0f}, 위치:{open_pos*100:.0f}%>"
                    f"{self.opening_range_max_pos*100:.0f}%, 저:{orng['open_low']:,.0f}/고:{orng['open_high']:,.0f})"
                )
                reason_out = f"[장초 저점대기] {or_msg}"
                self._log_filter_reject(cc, name, "장초 저점대기", or_msg, now_ts=ts)
                self._log_decision_summary(
                    status="REJECT", code=cc, name=name, price=price,
                    gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                    f2_detail=f2_msg, f2_ok=f2_ok,
                    rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                    block_reason=reason_out, reject_stage="F0_OPEN_RANGE_HIGH", now_ts=ts,
                )
                return {
                    "should_buy": False,
                    "code": cc,
                    "open_low": orng["open_low"],
                    "open_high": orng["open_high"],
                    "open_pos": round(open_pos, 3),
                    "reason": reason_out,
                }

        if self.enable_flow_filter and (not f3_ok):
            reason_out = f"[필터3 미달] {f3_msg}"
            self._log_filter_reject(cc, name, "필터3 미달", f3_msg, now_ts=ts)
            self._log_decision_summary(
                status="REJECT", code=cc, name=name, price=price,
                gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                f2_detail=f2_msg, f2_ok=f2_ok,
                rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                block_reason=reason_out, reject_stage="F3_FLOW", now_ts=ts,
            )
            return {
                "should_buy": False,
                "code": cc,
                "reason": reason_out,
            }

        # 4.5) 모멘텀 품질 점수화 & 14:00 이후 슈퍼파워 게이트(압도적 수급+윗꼬리 없는 돌파만 허용)
        q_metrics = self._compute_momentum_quality_metrics(
            cc, price=price, df_1m=df_1m, metrics=f3_info, now_dt=now
        )
        if is_late_power_window:
            _, _, _, sess_rho = get_session_info(ts, is_nxt=nxt_flag)
            sess_s = 0.2 if nxt_flag else max(0.2, min(1.0, float(sess_rho)))
            req_net_won = self.late_min_net_buy_3m_won * sess_s
            act_3m = float(f3_info.get("activity_3m", 0.0) or 0.0)
            net_3m = float(f3_info.get("net_buy_3m", 0.0) or 0.0)
            rvp_60 = float(f3_info.get("rvp_60s", 0.0) or 0.0)
            rvp_180 = float(f3_info.get("rvp_180s", 0.0) or 0.0)
            cpos_5m = float(q_metrics.get("close_pos_5m", 0.0) or 0.0)
            rng_5m = float(q_metrics.get("range_5m", 0.0) or 0.0)
            q_score = float(q_metrics.get("quality_score", 0.0) or 0.0)
            brk_ok = bool(q_metrics.get("is_high_breakout", False))
            shape_ok = bool(q_metrics.get("has_candle_shape", False))

            late_fails: List[str] = []
            if rvp_180 < 105.0 or rvp_60 < rvp_180 * 0.85:
                late_fails.append(f"RVP180추세({rvp_60:.0f}%/{rvp_180:.0f}%)")
            if act_3m < self.late_min_activity_3m:
                late_fails.append(f"거래강도배율({act_3m:.2f}x<{self.late_min_activity_3m:.2f}x)")
            if net_3m < req_net_won:
                late_fails.append(f"3분순매수({net_3m/1e6:+.1f}M<{req_net_won/1e6:.1f}M)")
            if not shape_ok or rng_5m < 0.30 or cpos_5m < self.late_min_close_pos_5m:
                late_fails.append(
                    f"5분박스상단(폭{rng_5m:.2f}%/위치{cpos_5m:.2f}<{self.late_min_close_pos_5m:.2f})"
                )
            if self.late_require_high_breakout and (not brk_ok):
                late_fails.append(f"전고돌파미달(현재:{price:,.0f}<전고:{q_metrics.get('prior_high', 0):,.0f})")
            if q_score < self.late_min_quality_score:
                late_fails.append(f"모멘텀품질({q_score:.1f}<{self.late_min_quality_score:.0f})")

            if late_fails:
                super_msg = "오후장 슈퍼파워 미달(" + ", ".join(late_fails) + ")"
                reason_out = f"[필터4 오후장슈퍼파워] {super_msg}"
                self._log_filter_reject(cc, name, "필터4 오후장슈퍼파워", super_msg, now_ts=ts)
                self._log_decision_summary(
                    status="REJECT", code=cc, name=name, price=price,
                    gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                    f2_detail=f2_msg, f2_ok=f2_ok,
                    rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                    block_reason=reason_out, reject_stage="F4_LATE_POWER", now_ts=ts,
                )
                return {
                    "should_buy": False,
                    "code": cc,
                    "quality_score": q_score,
                    "close_pos_5m": cpos_5m,
                    "reason": reason_out,
                }

        # 4.7) 첫 번째 매매(trade_count == 0) 고확신 무패 가드
        if self.strict_first_buy and int(self.state.get("trade_count", 0) or 0) == 0:
            fb_ok, fb_msg = self._evaluate_first_buy_conviction(
                cc,
                price=price,
                df_120t=df_signal,
                df_daily=df_daily,
                df_1m=df_1m,
                vwap_val=vwap_val,
                f3_info=f3_info,
                q_metrics=q_metrics,
                now_dt=now,
            )
            if not fb_ok:
                reason_out = f"[필터0 첫매수무패가드] {fb_msg}"
                self._log_filter_reject(cc, name, "필터0 첫매수무패가드", fb_msg, now_ts=ts)
                self._log_decision_summary(
                    status="REJECT", code=cc, name=name, price=price,
                    gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                    f2_detail=f2_msg, f2_ok=f2_ok,
                    rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                    block_reason=reason_out, reject_stage="F0_FIRST_BUY_GUARD", now_ts=ts,
                )
                return {
                    "should_buy": False,
                    "code": cc,
                    "first_buy_blocked": True,
                    "reason": reason_out,
                }

        # 4.8) 필터2 통과 후 최종 진입 전 역배열 차단 (5m TEMA 모드는 TEMA10 < TEMA60, 기존은 SMA10 < SMA60)
        if self.block_reverse_alignment:
            if self.entry_formula == "h60_vwap_m5_tema_gc" or self.exit_mode_config == "5m_tema10_60_dc":
                td = self._eval_5m_tema10_60_details(df_signal, cur_px=price)
                if td.get("is_bull_now") is False:
                    rev_msg = f"역배열 차단: TEMA10({td.get('t10', 0.0):,.1f}) < TEMA60({td.get('t60', 0.0):,.1f})"
                    self._log_filter_reject(cc, name, "필터6 역배열차단", rev_msg, now_ts=ts)
                    self._log_decision_summary(
                        status="REJECT", code=cc, name=name, price=price,
                        gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                        f2_detail=f2_msg, f2_ok=f2_ok,
                        rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                        block_reason=rev_msg, reject_stage="F6_REVERSE_ALIGN", now_ts=ts,
                    )
                    return {"should_buy": False, "code": cc, "reverse_align_blocked": True, "reason": rev_msg}
            else:
                _, s10_s_chk, s60_s_chk, _ = self._extract_sma10_60_series(df_signal, cur_px=price)
                if s10_s_chk is not None and s60_s_chk is not None and len(s10_s_chk) > 0:
                    s10_chk = float(s10_s_chk.iloc[-1])
                    s60_chk = float(s60_s_chk.iloc[-1])
                    if np.isfinite(s10_chk) and np.isfinite(s60_chk) and s60_chk > 0 and s10_chk < s60_chk:
                        rev_msg = f"역배열 차단: SMA10({s10_chk:,.1f}) < SMA60({s60_chk:,.1f})"
                        self._log_filter_reject(cc, name, "필터6 역배열차단", rev_msg, now_ts=ts)
                        self._log_decision_summary(
                            status="REJECT", code=cc, name=name, price=price,
                            gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                            f2_detail=f2_msg, f2_ok=f2_ok,
                            rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                            block_reason=rev_msg, reject_stage="F6_REVERSE_ALIGN", now_ts=ts,
                        )
                        return {"should_buy": False, "code": cc, "reverse_align_blocked": True, "reason": rev_msg}

        # 4.9) 첫 매수 이후에도 공통 수급 검사: 3분 순매수 > 0 & RVP60 >= 100%
        if self.require_flow_all_trades:
            net_buy_3m_won = float(f3_info.get("net_buy_3m", 0.0) or 0.0)
            if net_buy_3m_won <= 0.0 or rvp60 < self.flow_min_rvp_60s:
                flow_msg = (
                    f"수급 미달 차단: 3분순매수={net_buy_3m_won:,.0f}원, "
                    f"RVP60={rvp60:.2f}% (<{self.flow_min_rvp_60s:g}% 또는 순매수<=0)"
                )
                self._log_filter_reject(cc, name, "필터7 수급미달", flow_msg, now_ts=ts)
                self._log_decision_summary(
                    status="REJECT", code=cc, name=name, price=price,
                    gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                    f2_detail=f2_msg, f2_ok=f2_ok,
                    rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                    block_reason=flow_msg, reject_stage="F7_FLOW_ALL", now_ts=ts,
                )
                return {"should_buy": False, "code": cc, "flow_blocked": True, "reason": flow_msg}

        # 5) 목표 기준선·세력선 조회 (enable_rr_filter / enable_gijun_ladder_exit 활성 시에만 사용)
        if self.enable_rr_filter or self.enable_gijun_ladder_exit:
            base_line, base_src, whale_line, whale_src = self.extract_entry_target_lines(
                price,
                df_120t=df_signal,
                df_2m=df_2m,
                df_daily=df_daily,
                df_1m=df_1m,
            )
            ladder_info = self.extract_entry_ladder_and_fallbacks(
                price,
                df_120t=df_signal,
                df_2m=df_2m,
                df_daily=df_daily,
                df_1m=df_1m,
            )
            gijun_levels = ladder_info.get("gijun_levels") or []
            fallback_lines = ladder_info.get("fallback_lines") or []
            has_higher_gijun = any(g >= price * 1.004 for g in gijun_levels)
            if self.enable_rr_filter and base_line > 0 and base_line < price * 1.004 and not has_higher_gijun:
                rr_msg = f"목표가 여력 부족(기준선:{base_line:,.0f} < {price * 1.004:,.0f})"
                self._log_filter_reject(cc, name, "필터5 목표여력부족", rr_msg, now_ts=ts)
                self._log_decision_summary(
                    status="REJECT", code=cc, name=name, price=price,
                    gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
                    f2_detail=f2_msg, f2_ok=f2_ok,
                    rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
                    block_reason=rr_msg, reject_stage="F5_RR", now_ts=ts,
                )
                return {"should_buy": False, "code": cc, "reason": rr_msg}
        else:
            base_line, base_src, whale_line, whale_src = 0.0, "", 0.0, ""
            gijun_levels, fallback_lines = [], []

        entry_s10_60_bull, _, _ = self._eval_sma10_60_series(df_signal, cur_px=price)
        tema_entry_d = self._eval_5m_tema10_60_details(df_signal, cur_px=price) if self.chart_timeframe == "5m" else {}
        entry_t10_60_bull = tema_entry_d.get("is_bull_now")
        gj_entry_details = self._eval_5m_gijun_details(df_signal, cur_px=price) if self.chart_timeframe == "5m" else {}
        entry_stop_price = self.compute_stop_price(price, gate_line_at_entry=gate_price)
        target_gijun = gijun_levels[0] if gijun_levels else (base_line if base_line >= price * 1.0015 else 0.0)
        if self.enable_gijun_ladder_exit:
            target_note = (
                f"추격기준선:{target_gijun:,.0f}원({len(gijun_levels)}단)" if target_gijun > 0 else "기준선미형성"
            ) + (f"/2차SMA10:{sma10_buy2_px:,.0f}원" if sma10_buy2_px > 0 else "")
        elif self.exit_mode_config == "5m_tema10_60_dc":
            target_note = "청산:5분봉TEMA10-60DC" + (
                f"/2차SMA10:{sma10_buy2_px:,.0f}원" if sma10_buy2_px > 0 else ""
            )
        elif self.exit_mode_config == "5m_gijun_cross":
            target_note = "청산:5분봉CrossDown(C,기준선)" + (
                f"/2차SMA10:{sma10_buy2_px:,.0f}원" if sma10_buy2_px > 0 else ""
            )
        else:
            target_note = "청산:SMA10-60DC전용" + (
                f"/2차SMA10:{sma10_buy2_px:,.0f}원" if sma10_buy2_px > 0 else ""
            )

        self._log_decision_summary(
            status="BUY_SIGNAL", code=cc, name=name, price=price,
            gate_diff_pct=gate_diff_pct, f1_ok=f1_ok,
            f2_detail=f2_msg, f2_ok=f2_ok,
            rvp60=rvp60, accel3s=accel3s, net3m=net3m, f3_ok=f3_ok,
            block_reason=f"전필터통과({target_note})", reject_stage="PASS", now_ts=ts,
        )

        return {
            "should_buy": True,
            "code": cc,
            "name": name or cc,
            "market": mkt,
            "market_index": idx_eval,
            "price": float(price),
            "tick_pct": round(tick_pct, 4),
            "trigger": trigger_tag,
            "gate_msg": gate_msg,
            "gate_price": gate_price,
            "gate_line_at_entry": gate_price,
            "gate_line_source": gate_line_src,
            "base_line": base_line,
            "base_line_source": base_src,
            "whale_line": whale_line,
            "whale_line_source": whale_src,
            "gijun_levels": gijun_levels,
            "fallback_lines": fallback_lines,
            "buy2_target_price": sma10_buy2_px,
            "entry_stop_price": entry_stop_price,
            "entry_gc_key": entry_gc_key,
            "entry_sma10_60_bull": entry_s10_60_bull,
            "entry_tema10_60_bull": entry_t10_60_bull,
            "entry_gijun_above": gj_entry_details.get("is_above_now"),
            "entry_bar_key": str(gj_entry_details.get("bar_key") or tema_entry_d.get("bar_key") or ""),
            "rvp_60s": f3_info.get("rvp_60s"),
            "accel_3s": f3_info.get("accel_3s"),
            "block_buy_used": f3_info.get("block_buy_used", False),
            "activity_3m": f3_info.get("activity_3m"),
            "open_low": orng["open_low"] if orng else 0.0,
            "open_high": orng["open_high"] if orng else 0.0,
            "open_pos": round(open_pos, 3) if orng else 0.0,
            "net_buy_3m": f3_info.get("net_buy_3m"),
            "quality_score": q_metrics.get("quality_score"),
            "close_pos_5m": q_metrics.get("close_pos_5m"),
            "range_5m": q_metrics.get("range_5m"),
            "is_high_breakout": q_metrics.get("is_high_breakout"),
            "ask_depletion": q_metrics.get("ask_depletion"),
            "ob_pressure": q_metrics.get("ob_pressure"),
            "filter_msg": trigger_tag,
            "reason": (
                f"✅ {((gate_msg + ' + ') if (self.enable_macro_gate_filter and gate_ok) else '')}{trigger_tag} + "
                f"RVP60={f3_info.get('rvp_60s')}% / "
                f"3초가속={f3_info.get('accel_3s')} / 품질={q_metrics.get('quality_score')} | "
                f"{target_note} | 손절선:{entry_stop_price:,.0f}원"
            ),
        }

    # -----------------------------------------------------------------------
    # 주문 실행 · 청산 평가 · 매매 기록
    # -----------------------------------------------------------------------

    def _enter_position(
        self,
        signal: Dict[str, Any],
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
        df_120t: Optional[pd.DataFrame] = None,
        df_5m: Optional[pd.DataFrame] = None,
    ) -> Optional[Dict[str, Any]]:
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())
        cc = normalize_code(signal["code"])
        if cc in MARKET_INDEX_PROXY_SET:
            logger.warning(f"🛡️ [지수 프록시 매매 격리] {cc} 신규 매수 주문 차단")
            return None
        price = float(signal["price"])
        budget, buy2_budget, total_alloc, orderable = self.compute_split_entry_budgets()
        qty = int(budget // price)
        if qty <= 0:
            logger.warning(f"⚠️ [{cc}] 1차 매수 예산 부족 (budget={budget:,.0f}원, orderable={orderable:,.0f}원, 현재가={price:,.0f}원)")
            return None

        # 진입 시점 주력 차트(5분봉 또는 120틱)는 동결된 REST 캐시 대신 실시간 WS/병합 조회 최우선 사용
        live_120t = _normalize_candle_df(df_120t)
        live_5m = _normalize_candle_df(df_5m)
        if self.chart_timeframe == "5m":
            if live_5m.empty:
                live_5m = _normalize_candle_df(self._get_5m_df(cc))
            if live_5m.empty and cc in self.data_managers and hasattr(self.data_managers[cc], "get_completed_and_current_5m_candles"):
                with self._data_lock:
                    bars5 = self.data_managers[cc].get_completed_and_current_5m_candles()
                if bars5:
                    live_5m = _normalize_candle_df(pd.DataFrame(bars5))
            if live_5m.empty:
                live_5m = _normalize_candle_df(self._m5_cache.get(cc, (0.0, None))[1])
            live_chart = live_5m
        else:
            if live_120t.empty:
                live_120t = _normalize_candle_df(self._get_120t_df(cc))
            if live_120t.empty and cc in self.data_managers:
                with self._data_lock:
                    bars = self.data_managers[cc].get_completed_and_current_120t_candles()
                if bars:
                    live_120t = _normalize_candle_df(pd.DataFrame(bars))
            if live_120t.empty:
                live_120t = _normalize_candle_df(self._t120_cache.get(cc, (0.0, None))[1])
            live_chart = live_120t

        cached_2m = self._m2_cache.get(cc, (0.0, None))[1]
        cached_daily = self._daily_cache.get(cc, (0.0, None))[1]

        raw_gate = signal.get("gate_price") if signal.get("gate_price") is not None else signal.get("gate_line_at_entry")
        gate_src = str(signal.get("gate_line_source") or ("signal" if raw_gate is not None else ""))
        if raw_gate is not None:
            gate_line_at_entry = float(raw_gate or 0.0)
        else:
            gate_line_at_entry, gate_src = self.extract_entry_gate_line(
                price,
                df_120t=live_chart,
                df_2m=cached_2m,
                df_daily=cached_daily,
            )

        cached_1m = self._m1_cache.get(cc, (0.0, None))[1]
        if not self.enable_gijun_ladder_exit:
            base_line, base_src, whale_line, whale_src = 0.0, "", 0.0, ""
            gijun_levels, fallback_lines, target_gijun = [], [], 0.0
        else:
            if signal.get("base_line") is not None or signal.get("whale_line") is not None:
                base_line = float(signal.get("base_line") or 0.0)
                base_src = str(signal.get("base_line_source") or "signal")
                whale_line = float(signal.get("whale_line") or 0.0)
                whale_src = str(signal.get("whale_line_source") or "signal")
            else:
                base_line, base_src, whale_line, whale_src = self.extract_entry_target_lines(
                    price,
                    df_120t=live_chart,
                    df_2m=cached_2m,
                    df_daily=cached_daily,
                    df_1m=cached_1m,
                )

            gijun_levels = [float(x) for x in (signal.get("gijun_levels") or []) if float(x) >= price * 1.0015]
            fallback_lines = [dict(x) for x in (signal.get("fallback_lines") or [])]
            if not gijun_levels or not fallback_lines:
                ladder = self.extract_entry_ladder_and_fallbacks(
                    price,
                    df_120t=live_chart,
                    df_2m=cached_2m,
                    df_daily=cached_daily,
                    df_1m=cached_1m,
                )
                if not gijun_levels:
                    gijun_levels = list(ladder.get("gijun_levels") or [])
                if not fallback_lines:
                    fallback_lines = list(ladder.get("fallback_lines") or [])
            if base_line > 0 and base_line >= price * 1.0015 and not gijun_levels:
                gijun_levels = [round(base_line, 2)]
            target_gijun = gijun_levels[0] if gijun_levels else 0.0

        raw_stop = signal.get("entry_stop_price")
        if raw_stop is not None and float(raw_stop or 0.0) > 0:
            entry_stop_price = float(raw_stop)
        else:
            entry_stop_price = self.compute_stop_price(price, gate_line_at_entry=gate_line_at_entry)

        # 2차(80%) 매수 목표가: 1차 매수 시점 주력 차트(5분봉 또는 120틱) SMA10(단순 10이평) 가격
        buy2_px = snap_price_to_krx_tick(float(signal.get("buy2_target_price") or 0.0))
        if buy2_px <= 0.0 and not live_chart.empty:
            if len(live_chart) >= 10 and "close" in live_chart.columns:
                c_s10 = pd.to_numeric(live_chart["close"], errors="coerce").dropna().astype(float)
                if len(c_s10) >= 10:
                    c_s10 = c_s10.copy()
                    c_s10.iloc[-1] = float(price)
                    raw_s10 = float(c_s10.rolling(10).mean().iloc[-1])
                    if np.isfinite(raw_s10) and raw_s10 > 0:
                        buy2_px = snap_price_to_krx_tick(raw_s10)
        if buy2_px > 0.0:
            buy2_px = min(buy2_px, snap_price_to_krx_tick(price) or buy2_px)
        buy2_qty = int(buy2_budget // buy2_px) if (buy2_px > 0.0 and buy2_budget > 0.0 and (entry_stop_price <= 0 or buy2_px > entry_stop_price)) else 0

        bull_now, _, _ = self._eval_sma10_60_series(live_chart, cur_px=price)
        if bull_now is None and signal.get("entry_sma10_60_bull") is not None:
            bull_now = bool(signal.get("entry_sma10_60_bull"))
        init_s10_60_armed = bull_now
        init_s10_60_last_bull = bull_now

        t10_60_d = self._eval_5m_tema10_60_details(live_chart, cur_px=price) if self.chart_timeframe == "5m" else {}
        t_bull_now = t10_60_d.get("is_bull_now")
        if t_bull_now is None and signal.get("entry_tema10_60_bull") is not None:
            t_bull_now = bool(signal.get("entry_tema10_60_bull"))
        init_t10_60_armed = t_bull_now
        init_t10_60_last_bull = t_bull_now

        exit_mode = str(self.exit_mode_config or "5m_tema10_60_dc")
        gj_d = self._eval_5m_gijun_details(live_chart, cur_px=price) if exit_mode == "5m_gijun_cross" else {}
        init_gj_armed = gj_d.get("is_above_now")
        if init_gj_armed is None and signal.get("entry_gijun_above") is not None:
            init_gj_armed = bool(signal.get("entry_gijun_above"))
        entry_bar_key = str(
            gj_d.get("bar_key")
            or t10_60_d.get("bar_key")
            or signal.get("entry_bar_key")
            or self._stable_5m_bar_key(live_chart)
        )

        sig_name = signal.get("name") or cc
        sig_reason = signal.get("reason", "")
        mode_tag = "[DRY-RUN]" if self.dry_run else "[LIVE]"
        tf_tag = "5분봉" if self.chart_timeframe == "5m" else "120틱"
        pending_buy2: Optional[Dict[str, Any]] = None
        if self.dry_run:
            ord_no = f"DRY_SCALP_BUY1_{cc}_{now.strftime('%H%M%S')}"
            if buy2_qty > 0 and buy2_px > 0:
                pending_buy2 = {
                    "order_no": f"DRY_BUY2_SMA10_{cc}_{now.strftime('%H%M%S')}",
                    "price": buy2_px,
                    "qty": buy2_qty,
                    "filled_qty": 0,
                    "budget": round(buy2_budget, 2),
                    "sent_ts": ts,
                }
            logger.info(
                f"💻 {mode_tag} [{tf_tag} 1차매수(20%)] {sig_name}({cc}) {qty}주 @ {price:,.0f}원 "
                f"(1차:{budget:,.0f}원, 총할당:{total_alloc:,.0f}원, 2차SMA10대기:{buy2_qty}주@{buy2_px:,.0f}원, 손절:{entry_stop_price:,.0f}원) | {sig_reason}"
            )
            decision_logger.info(
                f"[BUY_1 {mode_tag}] {sig_name}({cc}) | {qty}주 @ {price:,.0f}원 | "
                f"2차SMA10대기:{buy2_qty}주@{buy2_px:,.0f}원 | 손절:{entry_stop_price:,.0f}원 | 사유:{sig_reason}"
            )
        else:
            ex_hint = self._get_ws_exchange_hint(now_dt=now)
            buy_otype = "00" if ex_hint in ("NXT", "AFTER") else "03"
            buy_exch = "NXT" if ex_hint == "NXT" else ("SOR" if ex_hint == "AFTER" else "KRX")
            with self._api_lock:
                ord_no = self.api.place_buy_order(cc, qty, price=int(price), order_type=buy_otype, exchange_override=buy_exch)
            if not ord_no:
                logger.error(f"❌ [LIVE {tf_tag} 1차매수 실패] {sig_name}({cc}) {qty}주")
                decision_logger.warning(f"[BUY_1_FAIL {mode_tag}] {sig_name}({cc}) | {qty}주 @ {price:,.0f}원")
                return None
            logger.info(
                f"🚀 {mode_tag} [{tf_tag} 1차매수(20%) 발송] {sig_name}({cc}) {qty}주 @ 시장가 | 주문:{ord_no} | 손절:{entry_stop_price:,.0f}원 | {sig_reason}"
            )
            decision_logger.info(
                f"[BUY_1 {mode_tag}] {sig_name}({cc}) | {qty}주 @ {price:,.0f}원 | 주문:{ord_no} | "
                f"손절:{entry_stop_price:,.0f}원 | 사유:{sig_reason}"
            )
            if buy2_qty > 0 and buy2_px > 0:
                with self._api_lock:
                    buy2_ord_no = self.api.place_buy_order(
                        cc, buy2_qty, price=int(buy2_px), order_type="00", exchange_override=buy_exch
                    )
                if buy2_ord_no:
                    pending_buy2 = {
                        "order_no": str(buy2_ord_no),
                        "price": buy2_px,
                        "qty": buy2_qty,
                        "filled_qty": 0,
                        "budget": round(buy2_budget, 2),
                        "sent_ts": ts,
                        "exchange": buy_exch,
                    }
                    logger.info(
                        f"📥 {mode_tag} [{tf_tag} 2차SMA10(80%) 지정가 대기] {sig_name}({cc}) {buy2_qty}주 @ {buy2_px:,.0f}원 | 주문:{buy2_ord_no}"
                    )

        entry_notional = float(qty * price)
        pos = {
            "code": cc,
            "name": sig_name,
            "qty": qty,
            "orig_qty": qty,
            "buy1_qty": qty,
            "buy1_price": price,
            "buy2_done": bool(buy2_qty <= 0),
            "buy2_target_price": buy2_px if buy2_px > 0 else 0.0,
            "buy2_qty": 0,
            "buy2_fill_price": 0.0,
            "pending_buy2": pending_buy2,
            "entry_price": price,
            "entry_notional": entry_notional,
            "entry_time": ts,
            "entry_at": now.isoformat(timespec="seconds"),
            "max_price": price,
            "max_profit_pct": 0.0,
            "gate_price": round(float(gate_line_at_entry), 2) if gate_line_at_entry > 0 else 0.0,
            "gate_line_at_entry": round(float(gate_line_at_entry), 2) if gate_line_at_entry > 0 else 0.0,
            "gate_line_source": gate_src,
            "base_line": round(float(base_line), 2) if base_line > 0 else 0.0,
            "base_line_source": base_src,
            "whale_line": round(float(whale_line), 2) if whale_line > 0 else 0.0,
            "whale_line_source": whale_src,
            "gijun_levels": gijun_levels,
            "cleared_gijun_levels": [],
            "target_gijun": target_gijun,
            "touched_target_gijun": False,
            "trailing_gijun_floor": 0.0,
            "fallback_lines": fallback_lines,
            "armed_fallback_price": 0.0,
            "armed_fallback_label": "",
            "entry_stop_price": round(float(entry_stop_price), 2) if entry_stop_price > 0 else 0.0,
            "entry_gc_key": str(signal.get("entry_gc_key") or ""),
            "chart_timeframe": self.chart_timeframe,
            "exit_mode": exit_mode,
            "entry_bar_key": entry_bar_key,
            "gijun_cross_armed": init_gj_armed,
            "gijun_last_above": init_gj_armed,
            "gijun_cross_latched": False,
            "tema10_60_armed": init_t10_60_armed,
            "tema10_60_last_bull": init_t10_60_last_bull,
            "tema10_60_dc_latched": False,
            "sma10_60_armed": init_s10_60_armed,
            "sma10_60_last_bull": init_s10_60_last_bull,
            "half_sold": False,
            "bep_armed": False,
            "bep_floor_pct": self.bep_floor_pct,
            "partial_realized_won": 0.0,
            "exit_state": "OPEN",
            "pending_sell": None,
            "order_no": ord_no,
            "trigger": signal.get("trigger", ""),
        }
        with self._state_lock:
            self.state["position"] = pos
            self.state["active_leader_code"] = cc
            self.state["active_leader_name"] = pos["name"]
            self.state["last_traded_leader_code"] = cc
            self.state.setdefault("trade_history", []).append({
                "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "side": "BUY",
                "code": cc,
                "name": pos["name"],
                "qty": qty,
                "price": price,
                "budget": budget,
                "reason": signal.get("reason", ""),
                "order_no": ord_no,
                "dry_run": self.dry_run,
            })
            self._save_state()

        self._append_trade_log_jsonl({
            "time": now.isoformat(timespec="seconds"),
            "event": "BUY",
            "dry_run": self.dry_run,
            "code": cc,
            "name": pos["name"],
            "qty": qty,
            "price": price,
            "gate_line_at_entry": pos.get("gate_line_at_entry", 0.0),
            "entry_stop_price": pos.get("entry_stop_price", 0.0),
            "budget": round(budget, 2),
            "order_no": ord_no,
            "reason": signal.get("reason", ""),
        }, now_dt=now)
        return pos

    def _record_closed_trade(
        self,
        pos: Dict[str, Any],
        total_pnl_won: float,
        reason: str,
        now: datetime,
        exit_type: str = "",
    ) -> None:
        init_notional = float(pos.get("entry_notional") or (pos.get("orig_qty", 1) * pos.get("entry_price", 1.0)))
        trade_ret_pct = (total_pnl_won / init_notional * 100.0) if init_notional > 0 else 0.0
        is_loss = total_pnl_won < 0
        cc = normalize_code(pos.get("code", ""))
        now_ts = now.timestamp()
        et_u = str(exit_type or "").upper()
        reason_s = str(reason or "")
        if self.enable_gate_stop_eod_lock and (
            et_u == "STOP_LOSS_GATE" or "관문선 칼손절" in reason_s or "관문선 이탈 손절" in reason_s
        ):
            cooldown_until: Any = "EOD"
        elif total_pnl_won > 0:
            cooldown_until = round(now_ts + self.tp_exit_cooldown_sec, 2) if self.tp_exit_cooldown_sec > 0.0 else 0.0
        else:
            cooldown_until = round(now_ts + self.sl_exit_cooldown_sec, 2) if self.sl_exit_cooldown_sec > 0.0 else 0.0

        with self._state_lock:
            self.state["daily_realized_pnl_won"] = round(float(self.state.get("daily_realized_pnl_won", 0.0)) + total_pnl_won, 2)
            self.state["daily_realized_pnl_pct"] = round(float(self.state.get("daily_realized_pnl_pct", 0.0)) + trade_ret_pct, 4)
            self.state["trade_count"] = int(self.state.get("trade_count", 0)) + 1
            if is_loss:
                self.state["loss_count"] = int(self.state.get("loss_count", 0)) + 1
                self.state["consecutive_losses"] = int(self.state.get("consecutive_losses", 0)) + 1
            else:
                self.state["win_count"] = int(self.state.get("win_count", 0)) + 1
                self.state["consecutive_losses"] = 0

            if pos.get("entry_gc_key"):
                self.state["last_entry_gc_key"] = str(pos["entry_gc_key"])
                self.state["last_entry_gc_code"] = cc
            if cc and cooldown_until:
                cd_map = self.state.setdefault("recent_exit_cooldowns", {})
                cd_map[cc] = {
                    "exit_ts": round(now_ts, 2),
                    "exit_type": et_u or "EXIT",
                    "until_ts": cooldown_until,
                }
            self.state["position"] = None
            self._save_state()

    def _commit_sell_execution(
        self,
        pos: Dict[str, Any],
        sell_qty: int,
        fill_px: float,
        exit_type: str,
        is_partial: bool,
        sell_reason: str,
        ord_no: str,
        now: datetime,
    ) -> Dict[str, Any]:
        """체결 확정된 매도 수량을 state / 거래 로그에 반영합니다."""
        cc = normalize_code(pos.get("code", ""))
        entry_px = float(pos.get("entry_price", 0.0) or 0.0)
        ret_pct = ((fill_px - entry_px) / entry_px) * 100.0 if entry_px > 0 else 0.0
        realized_chunk_won = (fill_px - entry_px) * float(sell_qty)

        pre_qty = max(0, int(pos.get("qty", 0) or 0))
        rem_qty = max(0, pre_qty - sell_qty)
        effective_partial = bool(is_partial or rem_qty > 0)

        with self._state_lock:
            self.state.setdefault("trade_history", []).append({
                "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "side": "SELL_PARTIAL" if effective_partial else "SELL",
                "exit_type": exit_type,
                "code": cc,
                "name": pos.get("name"),
                "qty": sell_qty,
                "price": fill_px,
                "ret_pct": round(ret_pct, 2),
                "realized_won": round(realized_chunk_won, 2),
                "reason": sell_reason,
                "order_no": ord_no,
                "dry_run": self.dry_run,
            })

        decision_logger.info(
            f"[{'SELL_PARTIAL' if effective_partial else 'SELL'} {'[DRY-RUN]' if self.dry_run else '[LIVE]'}] "
            f"{pos.get('name', cc)}({cc}) | {sell_qty}주 @ {fill_px:,.0f}원 "
            f"({ret_pct:+.2f}%, {realized_chunk_won:+,.0f}원) | [{exit_type}] {sell_reason}"
        )

        self._append_trade_log_jsonl({
            "time": now.isoformat(timespec="seconds"),
            "event": "SELL_PARTIAL" if effective_partial else "SELL",
            "exit_type": exit_type,
            "dry_run": self.dry_run,
            "code": cc,
            "name": pos.get("name"),
            "qty": sell_qty,
            "price": fill_px,
            "entry_price": entry_px,
            "ret_pct": round(ret_pct, 2),
            "realized_won": round(realized_chunk_won, 2),
            "order_no": ord_no,
            "reason": sell_reason,
        }, now_dt=now)

        if rem_qty > 0:
            pos["qty"] = rem_qty
            pos["pending_sell"] = None
            pos["partial_realized_won"] = round(float(pos.get("partial_realized_won", 0.0) or 0.0) + realized_chunk_won, 2)
            if is_partial:
                pos["half_sold"] = True
                pos["bep_armed"] = True
                pos["bep_floor_pct"] = self.bep_floor_pct
                pos["exit_state"] = "OPEN_AFTER_PARTIAL"
            else:
                pos["exit_state"] = "OPEN_AFTER_PARTIAL" if pos.get("half_sold") else "OPEN"
            self._save_state()
        else:
            pos["pending_sell"] = None
            total_trade_won = float(pos.get("partial_realized_won", 0.0) or 0.0) + realized_chunk_won
            self._record_closed_trade(
                pos,
                total_pnl_won=total_trade_won,
                reason=sell_reason,
                now=now,
                exit_type=exit_type,
            )

        return {
            "exit_type": exit_type,
            "partial": effective_partial,
            "pending": False,
            "code": cc,
            "qty": sell_qty,
            "price": fill_px,
            "ret_pct": round(ret_pct, 2),
            "realized_won": round(realized_chunk_won, 2),
            "order_no": ord_no,
            "reason": sell_reason,
        }

    def _summarize_filled_order(self, ord_no: str, fallback_px: float) -> Tuple[bool, int, float]:
        """특정 주문번호의 당일 누적 체결 수량 및 가중평균 체결단가를 집계합니다."""
        filled_ok, filled_list = self._fetch_today_filled_orders()
        if not filled_ok:
            return False, 0, fallback_px
        total_qty = 0
        total_notional = 0.0
        for fo in filled_list:
            if str(fo.get("order_no", "")).strip() != ord_no:
                continue
            fq = max(0, int(fo.get("filled_qty", 0) or 0))
            fp = float(fo.get("filled_price", 0.0) or 0.0)
            total_qty += fq
            total_notional += fq * (fp if fp > 0 else fallback_px)
        vwap = (total_notional / total_qty) if total_qty > 0 else fallback_px
        return True, total_qty, vwap

    def _reconcile_live_pending_sell(
        self,
        pos: Dict[str, Any],
        cur_px: float,
        now: datetime,
        ts: float,
        holdings: Optional[Dict[str, dict]] = None,
    ) -> Optional[Dict[str, Any]]:
        """--live 매도 PENDING 상태를 체결내역/미체결/잔고 대조로 확정 (5초 타임아웃 시 잔고 재조회)."""
        ps = pos.get("pending_sell")
        if not isinstance(ps, dict):
            return None

        cc = normalize_code(pos.get("code", ""))
        ord_no = str(ps.get("order_no", "") or "").strip()
        want_qty = max(0, int(ps.get("qty", 0) or 0))
        is_partial = bool(ps.get("is_partial", False))
        exit_type = str(ps.get("exit_type", "SELL"))
        sell_reason = str(ps.get("reason", ""))
        sent_ts = float(ps.get("sent_ts", ts) or ts)
        elapsed = max(0.0, ts - sent_ts)
        pre_pos_qty = max(0, int(ps.get("pre_order_pos_qty", pos.get("qty", 0)) or 0))
        raw_pre_acct = ps.get("pre_order_acct_qty")
        pre_acct_qty = int(raw_pre_acct) if raw_pre_acct is not None else None
        fallback_px = float(ps.get("price", cur_px) or cur_px)

        unfilled_ok, unfilled_list = self._fetch_unfilled_orders()
        unfilled_match = (
            next((u for u in unfilled_list if str(u.get("order_no", "")).strip() == ord_no), None)
            if unfilled_ok
            else None
        )
        filled_ok, ord_filled_qty, ord_fill_vwap = self._summarize_filled_order(ord_no, fallback_px)

        pending_payload = {
            "exit_type": exit_type,
            "partial": is_partial,
            "pending": True,
            "status": "PENDING",
            "exit_state": pos.get("exit_state", "PARTIAL_CLOSING_PENDING" if is_partial else "CLOSING_PENDING"),
            "code": cc,
            "qty": want_qty,
            "price": cur_px,
            "order_no": ord_no,
            "reason": sell_reason,
            "elapsed_sec": round(elapsed, 2),
        }

        # 1) 5초 이내 정상 체결 확인 (중복 매도 차단 유지)
        if elapsed < self.pending_sell_timeout_sec:
            h_ok, h_map = (True, holdings) if holdings is not None else self._fetch_verified_holdings()

            if filled_ok and ord_filled_qty >= want_qty and want_qty > 0:
                return self._commit_sell_execution(pos, min(pre_pos_qty, ord_filled_qty), ord_fill_vwap, exit_type, is_partial, sell_reason, ord_no, now)

            if filled_ok and 0 < ord_filled_qty < want_qty and unfilled_ok and unfilled_match is None:
                return self._commit_sell_execution(pos, min(pre_pos_qty, ord_filled_qty), ord_fill_vwap, exit_type, is_partial, sell_reason, ord_no, now)

            if unfilled_match is None and h_ok and want_qty > 0:
                acct_qty = max(0, int(h_map.get(cc, {}).get("qty", 0) or 0))
                if pre_acct_qty is not None and max(0, pre_acct_qty - acct_qty) >= want_qty:
                    return self._commit_sell_execution(pos, min(pre_pos_qty, want_qty), fallback_px, exit_type, is_partial, sell_reason, ord_no, now)
                if pre_acct_qty is None and (not is_partial) and acct_qty == 0:
                    return self._commit_sell_execution(pos, pre_pos_qty, fallback_px, exit_type, is_partial, sell_reason, ord_no, now)

            self._save_state()
            return pending_payload

        # 2) 5초 타임아웃 도달: 잔고 강제 재조회 (+ 잔존 미체결 시 취소 후 재조회)
        refetch_ok, refetched = self._fetch_verified_holdings()
        if not refetch_ok:
            logger.warning(f"⚠️ [{cc}] 매도 PENDING {elapsed:.1f}초 타임아웃 잔고 재조회 실패 ➔ PENDING 유지")
            self._save_state()
            return pending_payload

        if unfilled_match is not None and hasattr(self.api, "cancel_order"):
            u_qty = max(0, int(_abs_float(unfilled_match.get("unfilled_qty", 0))))
            if u_qty > 0:
                logger.warning(f"⏰ [{cc}] 매도 {elapsed:.1f}초 타임아웃 미체결 취소 (주문:{ord_no}, 미체결:{u_qty}주)")
                with self._api_lock:
                    try:
                        self.api.cancel_order(ord_no, cc, u_qty)
                    except Exception as exc:
                        logger.warning(f"⚠️ [{cc}] 타임아웃 미체결 취소 예외: {exc}")
                refetch_ok, refetched = self._fetch_verified_holdings()
                if not refetch_ok:
                    logger.warning(f"⚠️ [{cc}] 미체결 취소 후 잔고 재조회 실패 ➔ PENDING 유지")
                    self._save_state()
                    return pending_payload
                filled_ok, ord_filled_qty, ord_fill_vwap = self._summarize_filled_order(ord_no, fallback_px)

        acct_qty = max(0, int(refetched.get(cc, {}).get("qty", 0) or 0))
        fill_px = ord_fill_vwap if (filled_ok and ord_filled_qty > 0) else fallback_px
        if filled_ok and ord_filled_qty > 0:
            actual_sold = min(pre_pos_qty, ord_filled_qty)
        elif pre_acct_qty is not None:
            actual_sold = min(want_qty, pre_pos_qty, max(0, pre_acct_qty - acct_qty))
        elif acct_qty == 0:
            actual_sold = pre_pos_qty
        elif acct_qty < pre_pos_qty:
            actual_sold = pre_pos_qty - acct_qty
        else:
            actual_sold = 0

        if actual_sold > 0:
            logger.info(f"✅ [{cc}] 5초 타임아웃 잔고 재조회 체결 확정: {actual_sold}주 @ {fill_px:,.0f}원 (계좌잔고:{acct_qty}주)")
            return self._commit_sell_execution(pos, actual_sold, fill_px, exit_type, is_partial, sell_reason, ord_no, now)

        logger.warning(f"🔄 [{cc}] 5초 타임아웃 잔고 재조회 결과 미체결(계좌:{acct_qty}주) ➔ PENDING 해제 후 재평가")
        pos["pending_sell"] = None
        pos["exit_state"] = "OPEN_AFTER_PARTIAL" if pos.get("half_sold") else "OPEN"
        self._save_state()
        return None

    @classmethod
    def _eval_sma10_60_details(
        cls,
        df_120t: Optional[pd.DataFrame],
        cur_px: float = 0.0,
    ) -> Dict[str, Any]:
        """120틱 DataFrame에서 단순 10/60 이평 상태·교차·괴리율·형성봉 여부를 추출합니다."""
        out: Dict[str, Any] = {
            "is_bull_now": None,
            "dc_bar": False,
            "had_bull_before": False,
            "prev_is_bull": None,
            "spread_pct": 0.0,
            "is_forming_bar": False,
        }
        df_work, s10_s, s60_s, _ = cls._extract_sma10_60_series(df_120t, cur_px=cur_px)
        if df_work.empty:
            return out

        if "is_forming" in df_work.columns and pd.notna(df_work["is_forming"].iloc[-1]):
            out["is_forming_bar"] = bool(df_work["is_forming"].iloc[-1])

        if s10_s is not None and s60_s is not None and len(s10_s) >= 2:
            cur_s10, prev_s10 = float(s10_s.iloc[-1]), float(s10_s.iloc[-2])
            cur_s60, prev_s60 = float(s60_s.iloc[-1]), float(s60_s.iloc[-2])
            if np.isfinite(cur_s10) and np.isfinite(cur_s60) and cur_s60 > 0:
                is_bull_now = cur_s10 >= cur_s60
                prev_valid = np.isfinite(prev_s10) and np.isfinite(prev_s60) and prev_s60 > 0
                prev_is_bull = bool(prev_s10 >= prev_s60) if prev_valid else None
                dc_bar = bool(prev_valid and prev_s10 >= prev_s60 and cur_s10 < cur_s60)
                had_bull_before = bool(((s10_s >= s60_s) & (s60_s > 0)).iloc[:-1].any())
                out.update({
                    "is_bull_now": is_bull_now,
                    "dc_bar": dc_bar,
                    "had_bull_before": had_bull_before,
                    "prev_is_bull": prev_is_bull,
                    "spread_pct": ((cur_s10 - cur_s60) / cur_s60) * 100.0,
                })
                return out

        for col in ("is_sma_dc", "is_sma10_60_dc", "is_tema_dc"):
            if col in df_work.columns and len(df_work) > 0:
                raw_flag = df_work[col].iloc[-1]
                if pd.notna(raw_flag) and bool(raw_flag):
                    out.update({
                        "is_bull_now": False,
                        "dc_bar": True,
                        "had_bull_before": True,
                        "prev_is_bull": True,
                        "spread_pct": -1.0,
                    })
                    return out
        return out

    @classmethod
    def _eval_sma10_60_series(
        cls,
        df_120t: Optional[pd.DataFrame],
        cur_px: float = 0.0,
    ) -> Tuple[Optional[bool], bool, bool]:
        """
        120틱 DataFrame에서 단순 10이평 vs 단순 60이평 상태(is_bull_now, dc_bar, had_bull_before)를 추출합니다.
        """
        d = cls._eval_sma10_60_details(df_120t, cur_px=cur_px)
        return d["is_bull_now"], bool(d["dc_bar"]), bool(d["had_bull_before"])

    def _check_sma10_60_dc(
        self,
        cc: str,
        cur_px: float,
        pos: Dict[str, Any],
        df_120t: Optional[pd.DataFrame] = None,
        mutate_state: bool = True,
    ) -> bool:
        """
        120틱 차트 기준 단순 10-60 데드크로스(CrossDown(SMA10, SMA60)) 여부를 점검합니다.
        - 역배열 진입(`sma10_60_armed is False`)은 `SMA10 >= SMA60` 안착 전까지 매도 금지(dc_bar 우회 불가)
        - 안착 후 실제 하락 교차 시에만 True 반환 + 즉시 disarm 처리해 단순 상태 비교(`SMA10 < SMA60`) 오발동 차단
        """
        df_exit = _normalize_candle_df(df_120t)
        if df_exit.empty:
            df_exit = self._get_120t_df(cc)
        if df_exit.empty:
            return False

        d = self._eval_sma10_60_details(df_exit, cur_px=cur_px)
        is_bull_now = d["is_bull_now"]
        dc_bar = bool(d["dc_bar"])
        had_bull_before = bool(d["had_bull_before"])
        prev_is_bull = d["prev_is_bull"]
        spread_pct = float(d["spread_pct"])
        is_forming_bar = bool(d["is_forming_bar"])

        if is_bull_now is None:
            return False

        armed_before = pos.get("sma10_60_armed")
        last_bull_before = pos.get("sma10_60_last_bull")

        if is_bull_now:
            # 실시간 형성봉에서 직전 완성봉이 역배열일 때 1틱 스침(+0.03% 미만)에 의한 즉시 arm->DC 오발동 방지
            if is_forming_bar and (armed_before is not True) and (prev_is_bull is False) and (spread_pct < 0.03):
                if mutate_state:
                    pos["sma10_60_last_bull"] = False
                return False
            if mutate_state:
                pos["sma10_60_armed"] = True
                pos["sma10_60_last_bull"] = True
                pos["sma10_60_dc_latched"] = False
            return False

        # 이미 DC 매도가 발송된 뒤(부분체결 잔량 등) 역배열 유지 중이면 잔여 물량 재매도 허용
        if pos.get("sma10_60_dc_latched") is True:
            return True

        # 실시간 형성봉에서 직전 완성봉이 정배열인데 호가 1틱 흔들림(-0.03% 이내)인 경우 완성봉 확정 또는 이탈 대기
        if is_forming_bar and (armed_before is True) and (prev_is_bull is True) and (spread_pct > -0.03):
            return False

        if mutate_state:
            pos["sma10_60_armed"] = False
            pos["sma10_60_last_bull"] = False

        if armed_before is False:
            return False
        if armed_before is True:
            return bool(dc_bar or (last_bull_before is True) or (last_bull_before is None and had_bull_before))
        return bool(dc_bar)

    @classmethod
    def _eval_5m_gijun_details(
        cls,
        df_5m: Optional[pd.DataFrame],
        cur_px: float = 0.0,
    ) -> Dict[str, Any]:
        """5분봉 기준선(calculate_theme_gijun_line) 대비 현재가 상/하 위치 및 CrossDown 상태 추출."""
        out: Dict[str, Any] = {
            "is_above_now": None,
            "cross_down_bar": False,
            "had_above_before": False,
            "prev_is_above": None,
            "gijun_val": 0.0,
            "close_val": 0.0,
            "bar_key": "",
        }
        df_work = _normalize_candle_df(df_5m)
        if df_work.empty or "close" not in df_work.columns or len(df_work) < 63:
            return out

        close_num = pd.to_numeric(df_work["close"], errors="coerce")
        valid_mask = close_num.notna() & (close_num > 0)
        if int(valid_mask.sum()) < 63:
            return out

        df_work = df_work.loc[valid_mask].reset_index(drop=True)
        close_s = close_num.loc[valid_mask].astype(float).reset_index(drop=True)
        if cur_px > 0:
            close_s.iloc[-1] = float(cur_px)

        gj_df = calculate_theme_gijun_line(pd.DataFrame({"close": close_s}), p_fast=5, p_mid=20, p_slow=60)
        gj_s = pd.to_numeric(gj_df["theme_gijun"], errors="coerce").astype(float)

        c_now = float(close_s.iloc[-1])
        gj_now = float(gj_s.iloc[-1])
        if (not np.isfinite(gj_now)) or gj_now <= 0:
            return out

        is_above_now = bool(c_now >= gj_now)
        c_prev = float(close_s.iloc[-2]) if len(close_s) >= 2 else float("nan")
        gj_prev = float(gj_s.iloc[-2]) if len(gj_s) >= 2 else float("nan")
        prev_is_above: Optional[bool] = None
        if np.isfinite(c_prev) and np.isfinite(gj_prev) and gj_prev > 0:
            prev_is_above = bool(c_prev >= gj_prev)
        cross_down_bar = bool((prev_is_above is True) and (not is_above_now))
        had_above = False
        if len(close_s) >= 2:
            tail_mask = (gj_s.iloc[:-1] > 0) & (close_s.iloc[:-1] >= gj_s.iloc[:-1])
            had_above = bool(tail_mask.iloc[-6:].any())

        out["is_above_now"] = is_above_now
        out["cross_down_bar"] = cross_down_bar
        out["had_above_before"] = had_above
        out["prev_is_above"] = prev_is_above
        out["gijun_val"] = gj_now
        out["close_val"] = c_now
        out["bar_key"] = cls._stable_5m_bar_key(df_work)
        return out

    def _check_5m_gijun_crossdown(
        self,
        cc: str,
        cur_px: float,
        pos: Dict[str, Any],
        df_5m: Optional[pd.DataFrame] = None,
        mutate_state: bool = True,
    ) -> bool:
        """
        5분봉 HTS 매도 수식:
          매도조건 = CrossDown(C, 기준선);
          매도조건 and 매수봉(1) > 매도봉(1)
        - 진입 봉(`entry_bar_key`)과 동일 5분봉에서는 즉시 청산 금지 (`매수봉(1)` 경과 보장)
        - 기준선 하단(`gijun_cross_armed is False`) 진입 시 `C >= 기준선` 상향 돌파(arm) 전까지 CrossDown 미발동
        """
        df_exit = _normalize_candle_df(df_5m)
        if df_exit.empty:
            df_exit = self._get_5m_df(cc)
        if df_exit.empty:
            return False

        d = self._eval_5m_gijun_details(df_exit, cur_px=cur_px)
        is_above_now = d["is_above_now"]
        if is_above_now is None:
            return False

        cross_down_bar = bool(d["cross_down_bar"])
        had_above_before = bool(d["had_above_before"])
        bar_key = str(d.get("bar_key") or "")
        entry_bar_key = str(pos.get("entry_bar_key") or "")
        armed_before = pos.get("gijun_cross_armed")
        last_above_before = pos.get("gijun_last_above")

        if is_above_now:
            if mutate_state:
                pos["gijun_cross_armed"] = True
                pos["gijun_last_above"] = True
                pos["gijun_cross_latched"] = False
            return False

        if entry_bar_key and bar_key and bar_key == entry_bar_key:
            if mutate_state:
                pos["gijun_last_above"] = False
            return False

        if pos.get("gijun_cross_latched") is True:
            return True

        if mutate_state:
            pos["gijun_cross_armed"] = False
            pos["gijun_last_above"] = False

        if armed_before is False:
            return False
        if armed_before is True:
            return bool(cross_down_bar or (last_above_before is True) or (last_above_before is None and had_above_before))
        return bool(cross_down_bar)

    @classmethod
    def _eval_5m_tema10_60_details(
        cls,
        df_5m: Optional[pd.DataFrame],
        cur_px: float = 0.0,
    ) -> Dict[str, Any]:
        """5분봉 TEMA(10) vs TEMA(60) 상태·하향교차(CrossDown)·괴리율·형성봉 여부를 추출합니다."""
        out: Dict[str, Any] = {
            "is_bull_now": None,
            "dc_bar": False,
            "had_bull_before": False,
            "prev_is_bull": None,
            "spread_pct": 0.0,
            "is_forming_bar": False,
            "t10": 0.0,
            "t60": 0.0,
            "bar_key": "",
        }
        df_work, close_s, t10_s, t60_s = cls._prepare_tema10_60_series(df_5m, cur_px=cur_px, bucket_hours=False)
        if t10_s is None or t60_s is None:
            return out

        if "is_forming" in df_work.columns and pd.notna(df_work["is_forming"].iloc[-1]):
            out["is_forming_bar"] = bool(df_work["is_forming"].iloc[-1])
        cur_t10, prev_t10 = float(t10_s.iloc[-1]), float(t10_s.iloc[-2])
        cur_t60, prev_t60 = float(t60_s.iloc[-1]), float(t60_s.iloc[-2])
        if np.isfinite(cur_t10) and np.isfinite(cur_t60) and cur_t60 > 0:
            is_bull_now = bool(cur_t10 >= cur_t60)
            prev_valid = np.isfinite(prev_t10) and np.isfinite(prev_t60) and prev_t60 > 0
            prev_is_bull = bool(prev_t10 >= prev_t60) if prev_valid else None
            dc_bar = bool(prev_valid and prev_t10 >= prev_t60 and cur_t10 < cur_t60)
            had_bull_before = bool(((t10_s >= t60_s) & (t60_s > 0)).iloc[:-1].any())
            out.update({
                "is_bull_now": is_bull_now,
                "dc_bar": dc_bar,
                "had_bull_before": had_bull_before,
                "prev_is_bull": prev_is_bull,
                "spread_pct": ((cur_t10 - cur_t60) / cur_t60) * 100.0,
                "t10": cur_t10,
                "t60": cur_t60,
                "bar_key": cls._stable_5m_bar_key(df_work),
            })
        return out

    def _check_5m_tema10_60_dc(
        self,
        cc: str,
        cur_px: float,
        pos: Dict[str, Any],
        df_5m: Optional[pd.DataFrame] = None,
        mutate_state: bool = True,
    ) -> bool:
        """
        5분봉 테마 10-60 데드크로스(CrossDown(TEMA10, TEMA60)) 청산 판정.
        - 역배열 진입(`tema10_60_armed is False`) 시 `TEMA10 >= TEMA60` 안착 전까지 매도 금지
        - 진입 봉(`entry_bar_key`)과 동일한 5분봉에서는 즉시 청산 금지
        - 안착 후 실제 하락 교차 시에만 True 반환 + latch 처리
        """
        df_exit = _normalize_candle_df(df_5m)
        if df_exit.empty:
            df_exit = self._get_5m_df(cc)
        if df_exit.empty:
            return False

        d = self._eval_5m_tema10_60_details(df_exit, cur_px=cur_px)
        is_bull_now = d["is_bull_now"]
        dc_bar = bool(d["dc_bar"])
        had_bull_before = bool(d["had_bull_before"])
        prev_is_bull = d["prev_is_bull"]
        spread_pct = float(d["spread_pct"])
        is_forming_bar = bool(d["is_forming_bar"])
        bar_key = str(d.get("bar_key") or "")
        entry_bar_key = str(pos.get("entry_bar_key") or "")

        if is_bull_now is None:
            return False

        armed_before = pos.get("tema10_60_armed")
        last_bull_before = pos.get("tema10_60_last_bull")

        if is_bull_now:
            if is_forming_bar and (armed_before is not True) and (prev_is_bull is False) and (spread_pct < 0.03):
                if mutate_state:
                    pos["tema10_60_last_bull"] = False
                return False
            if mutate_state:
                pos["tema10_60_armed"] = True
                pos["tema10_60_last_bull"] = True
                pos["tema10_60_dc_latched"] = False
            return False

        if entry_bar_key and bar_key and bar_key == entry_bar_key and (pos.get("tema10_60_dc_latched") is not True):
            return False

        if pos.get("tema10_60_dc_latched") is True:
            return True

        if is_forming_bar and (armed_before is True) and (prev_is_bull is True) and (spread_pct > -0.03):
            return False

        if mutate_state:
            pos["tema10_60_armed"] = False
            pos["tema10_60_last_bull"] = False

        if armed_before is False:
            return False
        if armed_before is True:
            return bool(dc_bar or (last_bull_before is True) or (last_bull_before is None and had_bull_before))
        return bool(dc_bar)

    def _check_primary_trend_exit(
        self,
        cc: str,
        cur_px: float,
        pos: Dict[str, Any],
        *,
        df_120t: Optional[pd.DataFrame] = None,
        df_5m: Optional[pd.DataFrame] = None,
        mutate_state: bool = True,
    ) -> Tuple[bool, str]:
        """포지션 exit_mode(5분봉 TEMA10-60 DC / 5분봉 CrossDown(C, 기준선) / 120틱 SMA10-60 DC)에 따라 추세 청산 판정."""
        exit_mode = str(pos.get("exit_mode") or "")
        if not exit_mode:
            if str(pos.get("chart_timeframe") or "") == "5m":
                exit_mode = self.exit_mode_config if self.exit_mode_config in ("5m_tema10_60_dc", "5m_gijun_cross") else "5m_tema10_60_dc"
            else:
                exit_mode = "120t_sma10_60_dc"
        if exit_mode == "5m_tema10_60_dc":
            hit = self._check_5m_tema10_60_dc(cc, cur_px, pos, df_5m=df_5m, mutate_state=mutate_state)
            return hit, exit_mode
        if exit_mode == "5m_gijun_cross":
            hit = self._check_5m_gijun_crossdown(cc, cur_px, pos, df_5m=df_5m, mutate_state=mutate_state)
            return hit, exit_mode
        hit = self._check_sma10_60_dc(cc, cur_px, pos, df_120t=df_120t, mutate_state=mutate_state)
        return hit, exit_mode

    def _reconcile_buy2_limit_fill(
        self,
        pos: Dict[str, Any],
        cur_px: float,
        entry_stop_price: float,
        now: datetime,
    ) -> int:
        """2차(80%) 직전 봉 최저가 지정가 대기 주문의 체결(--dry-run 터치 / --live 체결조회)을 반영합니다."""
        if pos.get("buy2_done"):
            return 0
        pb2 = pos.get("pending_buy2")
        if not isinstance(pb2, dict):
            return 0
        want_qty = int(pb2.get("qty", 0) or 0)
        target_px = float(pb2.get("price", 0.0) or 0.0)
        if want_qty <= 0 or target_px <= 0.0:
            pos["buy2_done"] = True
            pos["pending_buy2"] = None
            return 0

        cc = normalize_code(pos.get("code", ""))
        add_qty = 0
        fill_px = target_px
        fully_done = False

        if self.dry_run:
            # 손절선 아래 급락 시 2차 매수 생략 (다음 스텝에서 손절/취소 처리)
            if cur_px <= target_px and (entry_stop_price <= 0 or cur_px >= entry_stop_price):
                add_qty = want_qty
                fill_px = target_px
                fully_done = True
        else:
            ord_no = str(pb2.get("order_no", "") or "").strip()
            if not ord_no:
                return 0
            filled_ok, total_filled, avg_fill_px = self._summarize_filled_order(ord_no, target_px)
            unfilled_ok, unfilled_list = self._fetch_unfilled_orders()
            unfilled_match = (
                next((u for u in unfilled_list if str(u.get("order_no", "")).strip() == ord_no), None)
                if unfilled_ok
                else None
            )
            prev_filled = int(pb2.get("filled_qty", 0) or 0)
            if filled_ok and total_filled > prev_filled:
                add_qty = min(want_qty - prev_filled, total_filled - prev_filled)
                fill_px = avg_fill_px if avg_fill_px > 0 else target_px
                pb2["filled_qty"] = prev_filled + add_qty
            if (filled_ok and total_filled >= want_qty) or (unfilled_ok and unfilled_match is None and int(pb2.get("filled_qty", 0) or 0) > 0):
                fully_done = True

        if add_qty > 0:
            prev_qty = int(pos.get("qty", 0) or 0)
            prev_notional = float(pos.get("entry_notional") or (prev_qty * float(pos.get("entry_price", 0.0) or 0.0)))
            new_notional = prev_notional + float(add_qty) * fill_px
            new_qty = prev_qty + add_qty
            new_avg = new_notional / max(1, new_qty)
            pos["qty"] = new_qty
            pos["orig_qty"] = int(pos.get("orig_qty", prev_qty) or prev_qty) + add_qty
            pos["entry_notional"] = round(new_notional, 2)
            pos["entry_price"] = round(new_avg, 2)
            pos["buy2_qty"] = int(pos.get("buy2_qty", 0) or 0) + add_qty
            pos["buy2_fill_price"] = round(fill_px, 2)
            gate_at_entry = float(pos.get("gate_price") or pos.get("gate_line_at_entry") or 0.0)
            pos["entry_stop_price"] = self.compute_stop_price(new_avg, gate_line_at_entry=gate_at_entry)
            # 2차 저점 체결로 평단이 낮아진 직후 1차 매수가(고점)가 가짜 +0.5%+ 수익 피크로 잡혀 즉시 소익 트레일링 매도되지 않도록 기준점 재정렬
            pos["max_price"] = round(float(max(cur_px, fill_px)), 2)
            adj_ret_pct = ((cur_px - new_avg) / new_avg) * 100.0 if new_avg > 0 else 0.0
            pos["max_profit_pct"] = max(0.0, round(adj_ret_pct, 4))
            if self.small_trail_trigger_pct > 0 and pos["max_profit_pct"] < float(self.small_trail_trigger_pct):
                pos["bep_armed"] = False

            buy2_ord_no = str(pb2.get("order_no", ""))
            reason_b2 = f"🎯 SMA10 이평({target_px:,.0f}원) 2차(80%) 매수 체결 (평단:{new_avg:,.0f}원)"
            with self._state_lock:
                self.state.setdefault("trade_history", []).append({
                    "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                    "side": "BUY_2",
                    "code": cc,
                    "name": pos.get("name", cc),
                    "qty": add_qty,
                    "price": fill_px,
                    "budget": round(add_qty * fill_px, 2),
                    "reason": reason_b2,
                    "order_no": buy2_ord_no,
                    "dry_run": self.dry_run,
                })
                self._save_state()
            self._append_trade_log_jsonl({
                "time": now.isoformat(timespec="seconds"),
                "event": "BUY_2",
                "dry_run": self.dry_run,
                "code": cc,
                "name": pos.get("name", cc),
                "qty": add_qty,
                "price": fill_px,
                "avg_entry_price": pos["entry_price"],
                "total_qty": new_qty,
                "order_no": buy2_ord_no,
                "reason": reason_b2,
            }, now_dt=now)
            logger.info(
                f"{'💻 [DRY-RUN]' if self.dry_run else '🚀 [LIVE]'} [120틱 2차SMA10 80% 체결] "
                f"{pos.get('name', cc)}({cc}) +{add_qty}주 @ {fill_px:,.0f}원 ➔ 누적 {new_qty}주(평단:{new_avg:,.0f}원)"
            )
            decision_logger.info(
                f"[BUY_2 {'[DRY-RUN]' if self.dry_run else '[LIVE]'}] {pos.get('name', cc)}({cc}) | "
                f"+{add_qty}주 @ {fill_px:,.0f}원 ➔ 누적 {new_qty}주(평단:{new_avg:,.0f}원) | 사유:{reason_b2}"
            )

        if fully_done:
            pos["buy2_done"] = True
            pos["pending_buy2"] = None
            self._save_state()
        return int(add_qty)

    def _cancel_pending_buy2_before_exit(self, pos: Dict[str, Any], cc: str) -> None:
        """청산 주문 직전 미체결된 2차(80%) 지정가 매수 대기 주문을 취소합니다."""
        pb2 = pos.get("pending_buy2")
        if not isinstance(pb2, dict):
            return
        if not self.dry_run and hasattr(self.api, "cancel_order"):
            ord_no = str(pb2.get("order_no", "") or "").strip()
            rem_q = max(0, int(pb2.get("qty", 0) or 0) - int(pb2.get("filled_qty", 0) or 0))
            if ord_no and rem_q > 0:
                with self._api_lock:
                    try:
                        self.api.cancel_order(ord_no, cc, rem_q)
                        logger.info(f"🧹 [2차 SMA10매수 대기 취소] {cc} {rem_q}주 (주문:{ord_no})")
                    except Exception as exc:
                        logger.warning(f"2차 SMA10매수 대기 취소 실패({ord_no}): {exc}")
        pos["pending_buy2"] = None
        pos["buy2_done"] = bool(int(pos.get("buy2_qty", 0) or 0) > 0)

    def _refresh_and_advance_gijun_ladder(
        self,
        pos: Dict[str, Any],
        cc: str,
        cur_px: float,
        entry_px: float,
        entry_stop_price: float,
        max_profit_pct: float,
        df_120t: Optional[pd.DataFrame],
    ) -> Tuple[bool, Optional[str], str]:
        """
        기준선 사다리 추격(돌파 시 지지선 승격 + 다음 기준선 추격) 및
        기준선 미돌파 반락 시 세력선/급등관문고가선 이탈 청산 신호를 평가합니다.
        반환: (should_fallback_exit, exit_type, exit_reason)
        """
        df_2m = self._m2_cache.get(cc, (0.0, None))[1]
        df_daily = self._daily_cache.get(cc, (0.0, None))[1]
        df_1m = self._m1_cache.get(cc, (0.0, None))[1]

        gijun_levels = sorted({round(float(x), 2) for x in (pos.get("gijun_levels") or []) if float(x) > 0.0})
        fallback_lines = [dict(x) for x in (pos.get("fallback_lines") or [])]

        # 보유 중 새로 형성되는 120틱/2분/일봉 상위 기준선 동적 합류
        if df_120t is not None or df_2m is not None or df_daily is not None:
            dyn_ladder = self.extract_entry_ladder_and_fallbacks(
                entry_px,
                df_120t=df_120t,
                df_2m=df_2m,
                df_daily=df_daily,
                df_1m=df_1m,
            )
            for nv in dyn_ladder.get("gijun_levels") or []:
                if not any(abs(nv - old) / max(old, 1e-9) <= 0.0015 for old in gijun_levels):
                    gijun_levels.append(nv)
            gijun_levels.sort()
            for fb in dyn_ladder.get("fallback_lines") or []:
                if not any(
                    d["label"] == fb["label"] and abs(d["price"] - fb["price"]) / max(fb["price"], 1e-9) <= 0.001
                    for d in fallback_lines
                ):
                    fallback_lines.append(fb)
            pos["gijun_levels"] = gijun_levels
            pos["fallback_lines"] = fallback_lines

        cleared = [float(x) for x in (pos.get("cleared_gijun_levels") or [])]
        trailing_floor = float(pos.get("trailing_gijun_floor") or 0.0)
        highest_cleared = cleared[-1] if cleared else 0.0
        target_gijun = float(pos.get("target_gijun") or 0.0)
        if target_gijun <= highest_cleared * 1.002:
            next_cands = [g for g in gijun_levels if g > max(entry_px * 1.0015, highest_cleared * 1.003)]
            target_gijun = next_cands[0] if next_cands else 0.0

        last_closed_c = 0.0
        if df_120t is not None:
            df_c = _normalize_candle_df(df_120t)
            if len(df_c) >= 2 and "close" in df_c.columns:
                lv = pd.to_numeric(df_c["close"].iloc[-2], errors="coerce")
                if np.isfinite(lv) and float(lv) > 0:
                    last_closed_c = float(lv)

        # 1) 승격된 돌파 기준선 하단 이탈 시 즉시 전량 익절 (이번 틱 추가 돌파 확인 전 우선 방어)
        if trailing_floor > 0.0 and cur_px < trailing_floor:
            ret_pct = ((cur_px - entry_px) / entry_px * 100.0) if entry_px > 0 else 0.0
            last_g = cleared[-1] if cleared else trailing_floor
            return True, "TAKE_PROFIT_GIJUN_TRAIL", (
                f"🎯 돌파 기준선({last_g:,.0f}원) 지지 이탈 익절({cur_px:,.0f} < {trailing_floor:,.0f}, {ret_pct:+.2f}%)"
            )

        # 2) 현재 목표 기준선 도달/돌파 확인 ➔ 돌파 시 지지선 승격 + 다음 상위 기준선 추격!
        promoted = False
        while target_gijun > 0.0:
            if cur_px >= target_gijun * 0.996:
                pos["touched_target_gijun"] = True
            broke = (cur_px >= target_gijun * 1.002) or (last_closed_c > target_gijun * 1.0005)
            if not broke:
                break
            cleared.append(round(target_gijun, 2))
            trailing_floor = max(trailing_floor, round(target_gijun * 0.9985, 2))
            highest_cleared = target_gijun
            pos["touched_target_gijun"] = False
            pos["armed_fallback_price"] = 0.0
            pos["armed_fallback_label"] = ""
            promoted = True
            next_cands = [g for g in gijun_levels if g > highest_cleared * 1.003]
            target_gijun = next_cands[0] if next_cands else 0.0
            logger.info(
                f"🚀 [{pos.get('name', cc)}({cc})] 기준선({highest_cleared:,.0f}원) 돌파 ➔ "
                f"지지하한:{trailing_floor:,.0f}원 승격 | 다음목표:{f'{target_gijun:,.0f}원' if target_gijun > 0 else '추세끝(SMA10-60 DC)'}"
            )

        pos["cleared_gijun_levels"] = cleared
        pos["trailing_gijun_floor"] = trailing_floor
        pos["target_gijun"] = target_gijun

        if promoted:
            return False, None, ""

        # 3) 기준선 미돌파 구간 반락 시 세력선 / 급등관문고가선 이탈 매도 평가
        armed_fb_px = float(pos.get("armed_fallback_price") or 0.0)
        armed_fb_lbl = str(pos.get("armed_fallback_label") or "")
        for fb in fallback_lines:
            fb_px = float(fb.get("price", 0.0) or 0.0)
            fb_lbl = str(fb.get("label") or "세력선")
            if (
                fb_px >= max(entry_px * 1.003, trailing_floor * 1.002)
                and (target_gijun <= 0.0 or fb_px < target_gijun * 1.002)
            ):
                if cur_px >= fb_px * 1.001:
                    if fb_px > armed_fb_px:
                        armed_fb_px = fb_px
                        armed_fb_lbl = fb_lbl
        pos["armed_fallback_price"] = armed_fb_px
        pos["armed_fallback_label"] = armed_fb_lbl

        if armed_fb_px > 0.0:
            fb_floor = round(armed_fb_px * 0.9985, 2)
            if cur_px < fb_floor:
                ret_pct = ((cur_px - entry_px) / entry_px * 100.0) if entry_px > 0 else 0.0
                prefix = f"기준선({target_gijun:,.0f}) 돌파 실패 ➔ " if target_gijun > 0 else ""
                return True, "TAKE_PROFIT_GIJUN_FAIL_FALLBACK", (
                    f"🎯 {prefix}{armed_fb_lbl}({armed_fb_px:,.0f}) 이탈 매도({cur_px:,.0f} < {fb_floor:,.0f}, {ret_pct:+.2f}%)"
                )

        if not cleared and (bool(pos.get("touched_target_gijun")) or max_profit_pct >= 0.50):
            below_fbs = [
                fb for fb in fallback_lines
                if entry_stop_price < float(fb.get("price", 0.0) or 0.0) <= entry_px * 0.999
            ]
            if below_fbs:
                best_fb = max(below_fbs, key=lambda x: float(x["price"]))
                bf_px = float(best_fb["price"])
                bf_lbl = str(best_fb["label"])
                bf_floor = round(bf_px * 0.9985, 2)
                if cur_px < bf_floor:
                    ret_pct = ((cur_px - entry_px) / entry_px * 100.0) if entry_px > 0 else 0.0
                    prefix = f"기준선({target_gijun:,.0f}) 돌파 실패 ➔ " if target_gijun > 0 else ""
                    return True, "TAKE_PROFIT_GIJUN_FAIL_FALLBACK", (
                        f"🎯 {prefix}{bf_lbl}({bf_px:,.0f}) 이탈 매도({cur_px:,.0f} < {bf_floor:,.0f}, {ret_pct:+.2f}%)"
                    )

        return False, None, ""

    def evaluate_position_exit(
        self,
        current_price: Optional[float] = None,
        df_120t: Optional[pd.DataFrame] = None,
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
        holdings: Optional[Dict[str, dict]] = None,
        df_5m: Optional[pd.DataFrame] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        보유 포지션 청산 및 2차(80%) 저점 지정가 체결 대사:
          0) 직전 봉 최저가 2차(80%) 지정가 매수 체결 반영 (평단가·수량 자동 합산)
          1) 강제청산 시각 이후 오버나잇 금지 전량 강제 시장가 청산
          2) 하단 손절: 관문선 -0.2% 버퍼(-2% 상한)
          3) 기준선 사다리 추격: 기준선 돌파 시 지지하한 승격 + 다음 기준선 추격 / 이탈 시 전량 익절
          4) 기준선 미돌파 반락 시 세력선·급등관문고가선 이탈 매도
          5) 주력 추세 청산: 120틱 단순 SMA 10-60 데드크로스(SMA10 < SMA60) 전량 매도
          6) 소익 트레일링(+0.5% 도달 후 +0.15% 반락)
        """
        pos = self.state.get("position")
        if not pos:
            return None

        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())
        cc = normalize_code(pos.get("code", ""))
        entry_px = float(pos.get("entry_price", 0.0) or 0.0)
        if entry_px <= 0:
            return None

        if current_price is None or float(current_price) <= 0:
            live_px = float(self._live_prices.get(cc, 0.0) or 0.0)
            if live_px <= 0 and not is_rest_quiet_window(now) and hasattr(self.api, "get_current_price"):
                with self._api_lock:
                    try:
                        live_px = float(self.api.get_current_price(cc) or 0.0)
                    except Exception:
                        live_px = 0.0
            cur_px = live_px if live_px > 0 else entry_px
        else:
            cur_px = float(current_price)

        gate_at_entry = float(pos.get("gate_price") or pos.get("gate_line_at_entry") or 0.0)
        entry_stop_price = float(pos.get("entry_stop_price") or 0.0)
        if entry_stop_price <= 0:
            entry_stop_price = self.compute_stop_price(entry_px, gate_line_at_entry=gate_at_entry)
            if entry_stop_price > 0:
                pos["entry_stop_price"] = round(entry_stop_price, 2)

        # 0) 2차(80%) 지정가 매수 체결 대사 (직전 이미 추세청산 활성인 틱에선 드라이런 추가매수-즉시청산 동시발생 차단)
        buy2_added_qty = 0
        pb2_cur = pos.get("pending_buy2")
        armed_key = "gijun_cross_armed" if str(pos.get("exit_mode") or "") == "5m_gijun_cross" else "sma10_60_armed"
        if (
            self.dry_run
            and (not pos.get("buy2_done"))
            and isinstance(pb2_cur, dict)
            and now.time() < self.force_exit_time
        ):
            pb2_target = float(pb2_cur.get("price", 0.0) or 0.0)
            pre_dc_skip = False
            if (
                pb2_target > 0
                and cur_px <= pb2_target
                and (entry_stop_price <= 0 or cur_px >= entry_stop_price)
                and (pos.get(armed_key) is True)
            ):
                pre_max_px = max(float(pos.get("max_price", entry_px) or entry_px), cur_px)
                pre_max_pct = max(
                    float(pos.get("max_profit_pct", 0.0) or 0.0),
                    ((pre_max_px - entry_px) / entry_px) * 100.0 if entry_px > 0 else 0.0,
                )
                pre_profit_ok = True if (not self.require_profit_for_sma_dc) else (
                    pre_max_pct >= 0.5 or len(pos.get("cleared_gijun_levels") or []) > 0
                )
                hit_pre_exit, _ = self._check_primary_trend_exit(
                    cc, cur_px, pos, df_120t=df_120t, df_5m=df_5m, mutate_state=False
                )
                if pre_profit_ok and hit_pre_exit:
                    self._cancel_pending_buy2_before_exit(pos, cc)
                    pre_dc_skip = True
            if not pre_dc_skip:
                buy2_added_qty = self._reconcile_buy2_limit_fill(pos, cur_px=cur_px, entry_stop_price=entry_stop_price, now=now)
        elif now.time() < self.force_exit_time or (not self.dry_run):
            buy2_added_qty = self._reconcile_buy2_limit_fill(pos, cur_px=cur_px, entry_stop_price=entry_stop_price, now=now)

        entry_px = float(pos.get("entry_price", entry_px) or entry_px)
        entry_stop_price = float(pos.get("entry_stop_price") or entry_stop_price)

        ret_pct = ((cur_px - entry_px) / entry_px) * 100.0
        max_px = max(float(pos.get("max_price", entry_px) or entry_px), cur_px)
        max_profit_pct = max(float(pos.get("max_profit_pct", 0.0) or 0.0), ((max_px - entry_px) / entry_px) * 100.0)
        pos["max_price"] = max_px
        pos["max_profit_pct"] = round(max_profit_pct, 4)
        cleared_cnt = len(pos.get("cleared_gijun_levels") or [])
        if (
            cleared_cnt == 0
            and (not bool(pos.get("half_sold", False)))
            and self.small_trail_trigger_pct > 0.0
            and max_profit_pct >= (self.small_trail_trigger_pct - 1e-9)
        ):
            pos["bep_armed"] = True
            pos["bep_floor_pct"] = self.small_trail_floor_pct

        # --live PENDING 주문이 이미 진행 중이면 중복 매도 없이 체결/잔고 확인 우선 수행
        if (not self.dry_run) and isinstance(pos.get("pending_sell"), dict) and pos["pending_sell"].get("order_no"):
            return self._reconcile_live_pending_sell(pos, cur_px=cur_px, now=now, ts=ts, holdings=holdings)

        avail_qty = self._resolve_sellable_qty(pos, holdings=holdings)
        if avail_qty <= 0:
            return None

        sell_qty = 0
        sell_reason = ""
        exit_type = ""
        is_partial = False

        # 1) 강제청산 시각 이후 오버나잇 금지 강제 청산
        if now.time() >= self.force_exit_time:
            sell_qty = avail_qty
            exit_type = "FORCE_EOD_1515" if self.force_exit_time == dtime(15, 15, 0) else "FORCE_EOD"
            sell_reason = f"🕒 [{self.force_exit_time.strftime('%H:%M')} 오버나잇 금지 강제청산] 잔여 전량 시장가 청산 ({ret_pct:+.2f}%)"
        elif entry_stop_price > 0 and cur_px < entry_stop_price and float(pos.get("trailing_gijun_floor") or 0.0) <= 0.0:
            sell_qty = avail_qty
            if self.use_gate_stop:
                exit_type = "STOP_LOSS_GATE"
                sell_reason = f"🚨 관문선 이탈 손절({cur_px:,.0f} < {entry_stop_price:,.0f}, {ret_pct:+.2f}%)"
            else:
                exit_type = "STOP_LOSS_FIXED"
                sell_reason = f"🚨 매수가 대비 -{self.hard_sl_pct:g}% 손절({cur_px:,.0f} < {entry_stop_price:,.0f}, {ret_pct:+.2f}%)"
        else:
            # 2) (옵션) 기준선 추격 & 세력선/급등관문고가선 이탈 체크 (기본 False: 순수 10-60 DC 전용)
            if self.enable_gijun_ladder_exit:
                ladder_exit, ladder_type, ladder_msg = self._refresh_and_advance_gijun_ladder(
                    pos,
                    cc=cc,
                    cur_px=cur_px,
                    entry_px=entry_px,
                    entry_stop_price=entry_stop_price,
                    max_profit_pct=max_profit_pct,
                    df_120t=df_120t,
                )
                cleared_cnt = len(pos.get("cleared_gijun_levels") or [])
            else:
                ladder_exit, ladder_type, ladder_msg = False, None, ""
                cleared_cnt = len(pos.get("cleared_gijun_levels") or [])

            if ladder_exit and ladder_type:
                sell_qty = avail_qty
                exit_type = ladder_type
                sell_reason = ladder_msg
            else:
                # 3) 주력 추세 청산: 5분봉 CrossDown(C, 기준선) 또는 120틱 SMA 10-60 데드크로스 (profit_gate 미충족 시에도 상태 추적은 연속 갱신)
                eff_stop = float(pos.get("trailing_gijun_floor") or 0.0) or entry_stop_price
                profit_gate_ok = True if (not self.require_profit_for_sma_dc) else (max_profit_pct >= 0.5 or cleared_cnt > 0)
                is_trend_exit = False
                trend_mode = ""
                if (eff_stop <= 0 or cur_px >= eff_stop) and buy2_added_qty == 0:
                    is_trend_exit, trend_mode = self._check_primary_trend_exit(
                        cc, cur_px, pos, df_120t=df_120t, df_5m=df_5m
                    )
                if is_trend_exit and profit_gate_ok:
                    sell_qty = avail_qty
                    if trend_mode == "5m_tema10_60_dc":
                        pos["tema10_60_dc_latched"] = True
                        exit_type = "TAKE_PROFIT_TEMA10_60_DC" if ret_pct >= 0.0 else "EXIT_TEMA10_60_DC"
                        sell_reason = f"📉 5분봉 테마 10-60 데드크로스 매도({ret_pct:+.2f}%)"
                    elif trend_mode == "5m_gijun_cross":
                        pos["gijun_cross_latched"] = True
                        exit_type = "TAKE_PROFIT_5M_GIJUN_CROSSDOWN" if ret_pct >= 0.0 else "EXIT_5M_GIJUN_CROSSDOWN"
                        sell_reason = f"📉 5분봉 CrossDown(C, 기준선) 매도({ret_pct:+.2f}%)"
                    else:
                        pos["sma10_60_dc_latched"] = True
                        if self.require_profit_for_sma_dc:
                            exit_type = "TAKE_PROFIT_SMA10_60_DC"
                            sell_reason = f"🎯 수익 구간 단순10-60 DC 익절({ret_pct:+.2f}%)"
                        else:
                            exit_type = "TAKE_PROFIT_SMA10_60_DC" if ret_pct >= 0.0 else "EXIT_SMA10_60_DC"
                            sell_reason = f"📉 단순 10-60 데드크로스 매도({ret_pct:+.2f}%)"
                elif (
                    cleared_cnt == 0
                    and (not bool(pos.get("half_sold", False)))
                    and self.small_trail_trigger_pct > 0
                    and max_profit_pct >= (float(self.small_trail_trigger_pct) - 1e-9)
                    and ret_pct <= (float(self.small_trail_floor_pct) + 1e-9)
                ):
                    sell_qty = avail_qty
                    exit_type = "TAKE_PROFIT_SMALL_TRAIL"
                    sell_reason = (
                        f"🔒 소익 트레일링 익절(최고+{max_profit_pct:.2f}%→{ret_pct:+.2f}% <= +{float(self.small_trail_floor_pct):.2f}%)"
                    )

        if sell_qty <= 0 or not sell_reason:
            self._save_state()
            return None

        self._cancel_pending_buy2_before_exit(pos, cc)

        mode_tag = "[DRY-RUN]" if self.dry_run else "[LIVE]"
        pos_tf_tag = "5분봉" if (pos.get("exit_mode") == "5m_gijun_cross" or pos.get("chart_timeframe") == "5m") else "120틱"
        if self.dry_run:
            ord_no = f"DRY_SCALP_SELL_{cc}_{now.strftime('%H%M%S')}"
            logger.info(f"💻 {mode_tag} [{pos_tf_tag} 매도] {pos.get('name')}({cc}) {sell_qty}주 @ {cur_px:,.0f}원 ({ret_pct:+.2f}%) | {sell_reason}")
            return self._commit_sell_execution(pos, sell_qty, cur_px, exit_type, is_partial, sell_reason, ord_no, now)

        pre_holdings = holdings
        if pre_holdings is None and not is_rest_quiet_window(now):
            ok_pre, fetched_pre = self._fetch_verified_holdings()
            if ok_pre:
                pre_holdings = fetched_pre
        pre_acct_qty = (
            max(0, int(pre_holdings.get(cc, {}).get("qty", 0) or 0))
            if isinstance(pre_holdings, dict)
            else None
        )

        ex_hint = self._get_ws_exchange_hint(now_dt=now)
        sell_otype = "00" if ex_hint in ("NXT", "AFTER") else "03"
        sell_exch = "NXT" if ex_hint == "NXT" else ("SOR" if ex_hint == "AFTER" else "KRX")
        with self._api_lock:
            ord_no = self.api.place_sell_order(cc, sell_qty, price=int(cur_px), order_type=sell_otype, exchange_override=sell_exch)
        if not ord_no:
            logger.error(f"❌ [LIVE 120틱 매도 실패] {pos.get('name')}({cc}) {sell_qty}주")
            return None
        logger.warning(f"🚨 {mode_tag} [120틱 매도 발송 → PENDING] {pos.get('name')}({cc}) {sell_qty}주 @ 시장가 | 주문:{ord_no} | {sell_reason}")

        exit_state = "PARTIAL_CLOSING_PENDING" if is_partial else "CLOSING_PENDING"
        pos["exit_state"] = exit_state
        pos["pending_sell"] = {
            "order_no": str(ord_no),
            "code": cc,
            "qty": sell_qty,
            "price": cur_px,
            "exit_type": exit_type,
            "is_partial": is_partial,
            "reason": sell_reason,
            "sent_ts": ts,
            "sent_at": now.isoformat(timespec="seconds"),
            "pre_order_pos_qty": int(pos.get("qty", 0) or 0),
            "pre_order_acct_qty": pre_acct_qty,
        }
        self._save_state()
        return {
            "exit_type": exit_type,
            "partial": is_partial,
            "pending": True,
            "status": "PENDING",
            "exit_state": exit_state,
            "code": cc,
            "qty": sell_qty,
            "price": cur_px,
            "order_no": str(ord_no),
            "reason": sell_reason,
        }

    # -----------------------------------------------------------------------
    # 메인 1사이클 / 장중 루프
    # -----------------------------------------------------------------------

    def run_cycle(self, now_dt: Optional[datetime] = None, now_ts: Optional[float] = None) -> Dict[str, Any]:
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())
        self._ensure_today_state(now)

        # 1) 보유 포지션 감시 및 청산 (WS 0B/0D 구독 누락 시 재구독 + 오버나잇 방지 강제청산 포함)
        pos_now = self.state.get("position")
        if pos_now is not None:
            pc = normalize_code(pos_now.get("code", ""))
            if self.ws_client is not None and pc and not self._is_holding_ws_subscribed(pc, now_dt=now):
                self._sync_ws_subscriptions(now_dt=now)
            holdings = None
            if not self.dry_run and not is_rest_quiet_window(now):
                ok_h, fetched_h = self._fetch_verified_holdings()
                holdings = fetched_h if ok_h else None
            df_5m_pos = None
            if pc and (pos_now.get("exit_mode") == "5m_gijun_cross" or self.chart_timeframe == "5m"):
                df_5m_pos = self._get_5m_df(pc)
            exit_res = self.evaluate_position_exit(now_dt=now, now_ts=ts, holdings=holdings, df_5m=df_5m_pos)
            self.refresh_watch_pool_strength(now_dt=now, now_ts=ts, allow_rest_seed=False)
            if exit_res and exit_res.get("pending"):
                return {"status": "PENDING_EXIT", "exit": exit_res}
            return {"status": "POSITION_EXITED" if exit_res else "HOLDING", "exit": exit_res}

        # 2) REST 휴지기 체크(09:00~09:02 등: REST 없이 WS 스트림·장초 2분 고저 수합만 유지), 10:00 이후 퇴출, 진입 시간대 확인
        if is_rest_quiet_window(now):
            self.refresh_watch_pool_strength(now_dt=now, now_ts=ts, allow_rest_seed=False)
            self._sync_ws_subscriptions(now_dt=now)
            return {"status": "REST_QUIET_WINDOW"}
        self._evict_stale_candidates(now_dt=now, now_ts=ts)

        in_normal_window, _ = self.is_entry_time_allowed(now.time(), is_breaking_catalyst=False)
        in_breaking_window, _ = self.is_entry_time_allowed(now.time(), is_breaking_catalyst=True)
        in_breaking_only = (not in_normal_window) and in_breaking_window

        # 4) 실시간 조건검색 + priority_picks 활성 후보 병합 순회
        active_picks = self._collect_merged_active_picks()

        if in_breaking_only:
            active_picks = [
                p for p in active_picks
                if str(p.get("catalyst_tier", "")).upper() == "BREAKING_CATALYST"
            ]
        elif not in_normal_window:
            self.refresh_watch_pool_strength(now_dt=now, now_ts=ts, allow_rest_seed=False)
            self._sync_ws_subscriptions(now_dt=now)
            return {"status": "OUTSIDE_ENTRY_WINDOW"}

        if self.top1_leader_only and not in_breaking_only:
            active_picks = [p for p in active_picks if p.get("in_condition_picks")]

        if (in_breaking_only or self.top1_leader_only) and not active_picks:
            self.refresh_watch_pool_strength(now_dt=now, now_ts=ts, allow_rest_seed=False)
            self._sync_ws_subscriptions(now_dt=now)
            return {"status": "OUTSIDE_ENTRY_WINDOW" if in_breaking_only else "SCANNING", "condition_picks": 0}

        excluded_daily5 = self.load_daily5_excluded_codes(now_dt=now)
        eligible_picks: List[Dict[str, Any]] = []
        for cand in active_picks:
            cc = cand["code"]
            if cc in MARKET_INDEX_PROXY_SET or cc in excluded_daily5:
                with self._cond_lock:
                    for src in (self.condition_picks, self.priority_picks):
                        if cc in src:
                            src[cc]["active"] = False
                continue

            if self._is_code_in_exit_or_evict_cooldown(
                cc, ts=ts, allow_breaking=str(cand.get("catalyst_tier", "")).upper() == "BREAKING_CATALYST"
            ):
                continue

            nm = str(cand.get("name") or cc)
            if nm == cc:
                nm = self._resolve_stock_name(cc)
                with self._cond_lock:
                    for src in (self.condition_picks, self.priority_picks):
                        if cc in src:
                            src[cc]["name"] = nm
            is_bad, _ = is_excluded_instrument(cc, nm)
            if is_bad:
                with self._cond_lock:
                    for src in (self.condition_picks, self.priority_picks):
                        if cc in src:
                            src[cc]["active"] = False
                continue

            # 미보유 상태: 불필요한 ka10003/현재가/차트 REST 호출 전에 지수 필터부터 선검사 + 15초 로그 스로틀
            if self.enable_market_filter:
                mkt = self._resolve_stock_market(cc)
                idx_eval = self.market_index_filter.evaluate(market=mkt, now_dt=now, now_ts=ts)
                if idx_eval.get("blocked"):
                    self._log_market_index_block(
                        cc, nm, mkt, idx_eval, now_ts=ts, suffix="(차트 폴링 생략)"
                    )
                    continue

            live_px = float(self._live_prices.get(cc, 0.0) or cand.get("price", 0.0) or 0.0)
            if live_px <= 0 and hasattr(self.api, "get_current_price"):
                with self._api_lock:
                    try:
                        live_px = float(self.api.get_current_price(cc) or 0.0)
                    except Exception:
                        live_px = 0.0
            if live_px > 0:
                self._live_prices[cc] = live_px
                pt_blocked, _ = self._is_price_or_tick_blocked(live_px)
                if pt_blocked:
                    with self._cond_lock:
                        for src in (self.condition_picks, self.priority_picks):
                            if cc in src:
                                src[cc]["active"] = False
                    continue

            self._seed_ka10003_if_needed(cc, now_dt=now)
            d5_score = float(cand.get("daily_5line_score", 0.0) or 0.0)
            if hasattr(self.api, "get_daily_candles"):
                d5_res = self._get_daily_5line_eval(cc, current_price=live_px if live_px > 0 else None, now_dt=now)
                d5_score = float(d5_res.get("score", d5_score) or d5_score)
            eligible_picks.append({**cand, "name": nm, "live_px": live_px, "daily_5line_score": d5_score})

        self.refresh_watch_pool_strength(now_dt=now, now_ts=ts, allow_rest_seed=False)
        self._sync_ws_subscriptions(now_dt=now)

        with self._strength_lock:
            top5_set = set(self._top5_codes)
            live_snaps = dict(self._live_strength_snapshots)

        # 복합 대장주 점수 기반 정렬 + top1_leader_only 활성 시 조건검색 #1 대장주 1종목만 집중 순환매
        selected_candidates = self._select_top1_leader(
            eligible_picks,
            top5_set=top5_set,
            live_snaps=live_snaps,
            now_dt=now,
            now_ts=ts,
        )

        for cand in selected_candidates:
            cc = cand["code"]
            live_px = float(cand.get("live_px", 0.0) or 0.0)
            if live_px <= 0:
                continue

            if self.enable_market_filter:
                mkt = self._resolve_stock_market(cc)
                idx_eval = self.market_index_filter.evaluate(market=mkt, now_dt=now, now_ts=ts)
                if idx_eval.get("blocked"):
                    self._log_market_index_block(
                        cc, cand.get("name", cc), mkt, idx_eval, now_ts=ts, suffix="(차트 폴링 생략)"
                    )
                    continue

            df_daily = self._get_daily_df(cc)
            df_2m = self._get_2m_df(cc)
            df_1m = self._get_1m_df(cc)
            if self.chart_timeframe == "5m":
                df_5m = self._get_5m_df(cc)
                df_120t = pd.DataFrame()
            else:
                df_5m = None
                df_120t = self._get_120t_df(cc)
            sig = self.evaluate_entry_candidate(
                code=cc,
                name=cand.get("name", cc),
                price=live_px,
                df_120t=df_120t,
                df_2m=df_2m,
                df_daily=df_daily,
                df_1m=df_1m,
                now_dt=now,
                now_ts=ts,
                require_condition_pick=True,
                df_5m=df_5m,
            )
            if sig.get("should_buy"):
                entered = self._enter_position(sig, now_dt=now, now_ts=ts, df_120t=df_120t, df_5m=df_5m)
                if entered:
                    return {"status": "ENTERED", "position": entered, "signal": sig}

        return {"status": "SCANNING", "condition_picks": len(eligible_picks)}

    def run_loop(self, interval_sec: float = 1.0, once: bool = False) -> None:
        cap_desc = f"{self.budget_cap:,.0f}원 상한 내 " if self.budget_cap > 0 else "가용예수금 100% 기준 "
        sl_desc = f"관문선-0.2%(-{self.hard_sl_pct:g}%상한)" if self.use_gate_stop else f"매수가대비-{self.hard_sl_pct:g}%"
        if self.enable_gijun_ladder_exit:
            sell_desc = "기준선사다리+추세청산"
        elif self.exit_mode_config == "5m_tema10_60_dc":
            sell_desc = "5분봉테마10-60DC"
        elif self.exit_mode_config == "5m_gijun_cross":
            sell_desc = "5분봉CrossDown(C,기준선)"
        else:
            sell_desc = "단순10-60DC전용"
        reg_on = any([
            self.enable_market_filter, self.max_vwap_disp_pct > 0, self.max_gate_chase_pct > 0,
            self.enable_eviction, self.enable_flow_filter, self.enable_late_power_filter,
            self.opening_range_max_pos > 0, self.enable_rr_filter, self.max_tick_pct > 0,
            self.tp_exit_cooldown_sec > 0, self.sl_exit_cooldown_sec > 0,
        ])
        leader_desc = f"ON(조건Top1집중,교체{self.leader_switch_margin:.2f}x/+40)" if self.top1_leader_only else "OFF(다중평가)"
        fb_desc = "ON(첫매수무패가드)" if self.strict_first_buy else "OFF"
        if self.entry_formula == "h60_vwap_m5_tema_gc":
            formula_desc = f"60분봉테마10>=60({self.h60_gc_lookback_bars}봉GC)+VWAP위+5분봉테마10-60GC({self.m5_gc_lookback_bars}봉)"
        elif self.entry_formula == "5m_3pct_high_break":
            formula_desc = "5분봉3%+기준봉->하락후고가돌파"
        elif self.entry_formula == "5m_gijun_tema":
            formula_desc = (
                f"5분봉기준선-관문선({self.gate_tema_p1}/{self.gate_tema_p2})이격<={self.max_gijun_gate_disp_pct:g}%"
                f"+TEMA{self.tema_turn_period}상승전환"
            )
        elif self.entry_formula != "legacy":
            formula_desc = f"TEMA{self.tema_turn_period}+파란화살표(<={self.entry_signal_cutoff_time.strftime('%H:%M')})"
        else:
            formula_desc = "기존F2(WMA5-20/SMA20/60전환)"
        rev_desc = (
            ("차단(T10<T60)" if (self.entry_formula == "h60_vwap_m5_tema_gc" or self.exit_mode_config == "5m_tema10_60_dc") else "차단(S10<S60)")
            if self.block_reverse_alignment
            else "허용"
        )
        flow_desc = f"전매매(순매수>0&RVP>={self.flow_min_rvp_60s:g}%)" if self.require_flow_all_trades else "첫매수만"
        bot_tf_tag = "5분봉" if self.chart_timeframe == "5m" else "120틱"
        logger.info(
            f"⚡ [{bot_tf_tag} 단타 봇 시작] 모드:{'DRY-RUN(모의)' if self.dry_run else 'LIVE(실전)'} | "
            f"조건검색:[{self.condition_name}] | 수식:{formula_desc} | 역배열:{rev_desc} | 수급:{flow_desc} | "
            f"대장주1종목:{leader_desc} | 첫매수보호:{fb_desc} | "
            f"자금배분:{cap_desc}1차 {self.buy1_deposit_pct*100:.0f}% + 2차SMA10이평 {self.buy2_deposit_pct*100:.0f}% | "
            f"손절:{sl_desc} | 매도:{sell_desc} | 규제:{'일부활성' if reg_on else '전면해제(기본F1+F2로직)'} | "
            f"진입:{self.entry_start_time.strftime('%H:%M')}~{self.entry_end_time.strftime('%H:%M')} | 강제청산:{self.force_exit_time.strftime('%H:%M')} | 종료:{self.loop_end_time.strftime('%H:%M')}"
        )
        if not once and self.enable_ws:
            self._start_ws_daemon()
        if not once and self.enable_strength_worker:
            self._start_strength_worker()
            logger.info("📡 [실시간 Top 5 체결강도 워커 가동] grp_no='5' 감시 풀(지수 2+후보 13) 상시 측정 활성화")
        if not once and self.enable_discovery_worker:
            try:
                from execution.intraday_catalyst_worker import IntradayDiscoveryWorker

                self.discovery_worker = IntradayDiscoveryWorker(self)
                self.discovery_worker.start()
                logger.info("🔍 [장중 돌발재료 탐색 워커 가동] ka10023·ka10054·30분뉴스·DART 연동 완료")
            except Exception as exc:
                logger.warning(f"장중 돌발재료 워커 시작 실패: {exc}")

        try:
            if once:
                self.run_cycle()
                return
            while not self.should_stop:
                t0 = time.time()
                now = datetime.now()
                self._ensure_today_state(now)
                if now.time() >= self.loop_end_time and self.state.get("position") is None:
                    logger.info(f"🏁 장 마감({self.loop_end_time.strftime('%H:%M')}) & 포지션 없음 ➔ 120틱 단타 봇을 종료합니다.")
                    break
                try:
                    self.run_cycle(now_dt=now, now_ts=t0)
                except Exception as exc:
                    logger.error(f"120틱 루프 예외: {exc}", exc_info=True)
                time.sleep(max(0.2, float(interval_sec) - (time.time() - t0)))
        except KeyboardInterrupt:
            logger.info("🛑 사용자 요청으로 120틱 단타 봇을 종료합니다.")
        finally:
            self._stop_strength_worker()
            if self.discovery_worker is not None:
                try:
                    self.discovery_worker.stop()
                except Exception:
                    pass
            self._stop_ws_daemon()


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    try:
        os.chdir(PROJECT_ROOT)
    except OSError:
        pass
    configure_scalp_logger()

    parser = argparse.ArgumentParser(description="조건검색 기반 120틱 단타 봇 (daily_5lines_bot 병행 전용)")
    parser.add_argument("--dry-run", action="store_true", help="모의 검증 모드(기본값, 실주문 미발송)")
    parser.add_argument("--live", action="store_true", help="실전 주문 활성화 (--dry-run 미지정 시에만 적용)")
    parser.add_argument("--condition-name", type=str, default=DEFAULT_CONDITION_NAME, help="키움 실시간 조건검색식 이름(쉼표 구분 다중 지정 가능)")
    parser.add_argument("--entry-start", type=str, default="09:02", help="신규 진입 시작 시각(HH:MM, 기본 09:02: 08:00~08:50 프리마켓·09:00~09:02 장초 2분 수합 전용)")
    parser.add_argument("--entry-end", type=str, default="20:00", help="신규 진입 종료 시각(HH:MM, 기본 20:00)")
    parser.add_argument("--opening-range-end", type=str, default="09:02", help="장초 고저점 수합 종료 시각(HH:MM, 기본 09:02)")
    parser.add_argument("--opening-range-guard-end", type=str, default="09:30", help="장초 고저범위 하단 저점 매수 제한 종료 시각(HH:MM, 기본 09:30)")
    parser.add_argument("--opening-range-max-pos", type=float, default=0.0, help="장초 2분 고저범위 내 허용 최대 상단 위치(기본 0.0 비활성)")
    parser.add_argument("--breaking-entry-end", type=str, default="20:00", help="BREAKING_CATALYST 조건부 개방 종료 시각(HH:MM, 기본 20:00)")
    parser.add_argument("--force-exit", type=str, default="19:59", help="오버나잇 금지 전량 강제청산 시각(HH:MM, 기본 19:59)")
    parser.add_argument("--loop-end", type=str, default="20:05", help="장 마감 자동 종료 시각(HH:MM, 기본 20:05)")
    parser.add_argument("--allow-live-breaking", action="store_true", help="--live에서도 10:30~14:20 BREAKING_CATALYST 진입 허용(Gate 1~3 검증 완료 후 사용)")
    parser.add_argument("--enable-discovery-worker", action="store_true", help="장중 돌발재료 탐색 워커(ka10023·ka10054·뉴스·DART) 활성화")
    parser.add_argument("--budget-cap", type=float, default=0.0, help="총 슬롯 투자 상한(원, 0=예수금 100%% 기준 1차20%%+2차SMA10(80%%) 배분)")
    parser.add_argument("--buy1-pct", type=float, default=0.20, help="1차 신호가 매수 예수금 비율(기본 0.20)")
    parser.add_argument("--buy2-pct", type=float, default=0.80, help="2차 SMA10 이평 가격 매수 예수금 비율(기본 0.80)")
    parser.add_argument("--hard-sl-pct", type=float, default=2.5, help="매수 평단가 대비 고정 손절 비율(%%, 기본 2.5)")
    parser.add_argument("--use-gate-stop", action="store_true", help="관문선 이탈 손절 병용 활성화 (기본 False: 매수가 대비 고정 손절)")
    parser.add_argument("--enable-gijun-exit", action="store_true", help="기준선 사다리·세력선·고가선 조기 익절 활성화 (기본 False: 단순 10-60 DC 매도)")
    parser.add_argument("--require-profit-for-sma-dc", action="store_true", help="단순 10-60 DC 매도 시 최고 +0.5%% 이상 수익 조건 필수화 (기본 False)")
    parser.add_argument("--small-trail-trigger-pct", type=float, default=0.0, help="소익 트레일링 발동 수익률(%%, 기본 0.0 비활성)")
    parser.add_argument("--small-trail-floor-pct", type=float, default=0.0, help="소익 트레일링 익절 하한선(%%, 기본 0.0)")
    parser.add_argument("--max-tick-pct", type=float, default=0.0, help="최대 허용 1호가 비율(%%, 기본 0.0 비활성)")
    parser.add_argument("--min-price", type=float, default=0.0, help="최소 허용 주가(원, 기본 0.0 비활성)")
    parser.add_argument("--min-rvp-60s", type=float, default=115.0, help="최소 RVP 60초 기준(%%, --enable-flow-filter 시 적용)")
    parser.add_argument("--min-accel", type=int, default=12, help="최소 3초 체결 가속도(건, --enable-flow-filter 시 적용)")
    parser.add_argument("--enable-flow-filter", action="store_true", help="필터3(RVP60/3초가속도/순매수) 진입 차단 활성화 (기본 False: 관측 로깅만)")
    parser.add_argument("--enable-late-power-filter", action="store_true", help="14:00 이후 오후장 슈퍼파워 게이트 활성화 (기본 False)")
    parser.add_argument("--enable-rr-filter", action="store_true", help="목표 기준선 손익비(+0.4%%) 진입 차단 활성화 (기본 False)")
    parser.add_argument("--enable-eviction", action="store_true", help="10시 이후 비보유 후보 유동성 고갈 퇴출 활성화 (기본 False)")
    parser.add_argument("--enable-emergency-block", action="store_true", help="돌발 악재/DART VETO 진입 차단 활성화 (기본 False)")
    parser.add_argument("--tp-cooldown-sec", type=float, default=0.0, help="익절 청산 후 동일종목 재진입 쿨다운(초, 기본 0.0)")
    parser.add_argument("--sl-cooldown-sec", type=float, default=0.0, help="손절 청산 후 동일종목 재진입 쿨다운(초, 기본 0.0)")
    parser.add_argument("--vi-cooldown-sec", type=float, default=0.0, help="VI 해제 후 재진입 쿨다운(초, 기본 0.0)")
    parser.add_argument("--no-ws", action="store_true", help="웹소켓 비활성화(테스트/점검용)")
    parser.add_argument("--enable-market-filter", action="store_true", help="시장 지수 프록시(122630/233740) 진입 차단 필터 활성화 (기본 False)")
    parser.add_argument(
        "--disable-market-filter",
        action="store_true",
        help="시장 지수 프록시(122630/233740) 진입 차단 필터 비활성화 (하위호환 옵션)",
    )
    parser.add_argument(
        "--enable-market-vwap-block",
        action="store_true",
        help="시장 지수 프록시 VWAP 하단·30초 안착 대기 차단 활성화 (기본 False)",
    )
    parser.add_argument("--max-vwap-disp-pct", type=float, default=0.0, help="VWAP 대비 최대 허용 이격(%%, 기본 0.0 비활성)")
    parser.add_argument("--max-gate-chase-pct", type=float, default=0.0, help="필터1 급등관문선 대비 추격 허용 상한(%%, 기본 0.0 비활성)")
    parser.add_argument("--max-f2-sma120-disp-pct", type=float, default=5.0, help="필터2 수식1·2 SMA120 상회 허용 한도(%%, 기본 5.0)")
    parser.add_argument("--max-ma60-disp-pct", type=float, default=0.0, help="120틱 WMA60 대비 최대 허용 이격(%%, 기본 0.0 비활성)")
    parser.add_argument("--max-5m-surge-pct", type=float, default=0.0, help="최근 5분 저점 대비 최대 급등폭(%%, 기본 0.0 비활성)")
    parser.add_argument("--max-sma60-disp", type=float, default=3.0, help="120틱 단순60(주황) 대비 최대 허용 이격(%%, 기본 3.0)")
    parser.add_argument("--max-tema-spread", type=float, default=1.5, help="120틱 TEMA60-TEMA120 최대 허용 이격(%%, 기본 1.5)")
    parser.add_argument("--min-tema-spread", type=float, default=-0.5, help="120틱 TEMA60 상승 전환 시 허용 역배열 하한 이격(%%, 기본 -0.5)")
    parser.add_argument("--min-120t-bars", type=int, default=75, help="SMA60 진입 검증 최소 120틱 봉 수(기본 75)")
    parser.add_argument("--require-tema-align", action="store_true", help="TEMA60 > TEMA120 정배열 필수 조건 활성화")
    parser.add_argument("--require-tema60-rising", action="store_true", help="TEMA60 우상향 유지 필수 조건 활성화")
    parser.add_argument("--no-require-tema60-rising", action="store_true", help="TEMA60 우상향 유지 필수 조건 해제")
    parser.add_argument("--no-top1-leader-only", action="store_true", help="조건검색 1등 대장주 단독 순환매 해제(다중 후보 순차 평가)")
    parser.add_argument("--no-strict-first-buy", action="store_true", help="첫 번째 매매(trade_count=0) 고확신 무패 가드 해제")
    parser.add_argument("--leader-switch-margin", type=float, default=1.25, help="순환매 중 대장주 교체 압도 배수(기본 1.25)")
    parser.add_argument("--chart-timeframe", choices=["5m", "120t"], default="5m", help="주력 매매 차트 타임프레임(5m=5분봉 메인, 120t=120틱)")
    parser.add_argument("--entry-formula", choices=["h60_vwap_m5_tema_gc", "5m_3pct_high_break", "5m_gijun_tema", "tema_blue", "legacy"], default="h60_vwap_m5_tema_gc", help="매수 진입 수식 선택(h60_vwap_m5_tema_gc=60분봉 테마10>=60 5봉GC+VWAP위+5분봉 테마10-60GC, 5m_3pct_high_break=5분봉 3%%+ 기준봉 하락후 고가돌파, 5m_gijun_tema=5분봉 기준선-관문선 이격+TEMA90전환, tema_blue=연두삼각형 TEMA90+파란화살표, legacy=기존 3중수식)")
    parser.add_argument("--exit-mode", choices=["auto", "5m_tema10_60_dc", "5m_gijun_cross", "120t_sma10_60_dc"], default="auto", help="매도 청산 수식 선택(auto=수식별 기본매도, 5m_tema10_60_dc=5분봉 테마 10-60 데드크로스)")
    parser.add_argument("--h60-gc-lookback", type=int, default=5, help="60분봉 테마10-60 골든크로스 허용 최근 봉 수(기본 5)")
    parser.add_argument("--m5-gc-lookback", type=int, default=1, help="5분봉 테마10-60 골든크로스 허용 최근 봉 수(기본 1)")
    parser.add_argument("--enable-macro-gate-filter", action="store_true", help="2분봉/일봉 급등관문선(필터1) 진입 차단 강제 활성화")
    parser.add_argument("--disable-macro-gate-filter", action="store_true", help="2분봉/일봉 급등관문선(필터1) 진입 차단 해제")
    parser.add_argument("--gate-p1", type=int, default=5, help="관문선 TEMA1 기간(기본 5)")
    parser.add_argument("--gate-p2", type=int, default=20, help="관문선 TEMA2 기간(기본 20)")
    parser.add_argument("--tema-turn-period", type=int, default=90, help="연두삼각형 Sm60 TEMA 기간(기본 90)")
    parser.add_argument("--max-gijun-gate-disp", type=float, default=2.0, help="5분봉 관문선-기준선 허용 최대 이격률(%%, 기본 2.0)")
    parser.add_argument("--blue-arrow-lookback", type=int, default=5, help="파란화살표 신호1 이후 신호2 허용 봉 수(기본 5)")
    parser.add_argument("--entry-signal-cutoff", default="14:30", help="신규 신호 진입 마감 시각 HH:MM(기본 14:30)")
    parser.add_argument("--allow-reverse-alignment", action="store_true", help="진입 시 SMA10 < SMA60 역배열 차단 해제")
    parser.add_argument("--no-flow-all-trades", action="store_true", help="전 매매 3분순매수>0 & RVP60>=100%% 공통 수급 검사 해제")
    parser.add_argument("--flow-min-rvp", type=float, default=100.0, help="전 매매 공통 수급 최소 RVP60 비율(%%, 기본 100.0)")
    parser.add_argument("--once", action="store_true", help="1사이클만 실행 후 종료")
    parser.add_argument("--interval", type=float, default=1.0, help="루프 주기(초, 기본 1.0)")
    args = parser.parse_args()

    dry_run = bool(args.dry_run or not args.live)

    _lock_fp = None
    if not args.once:
        try:
            lock_path = os.path.join(DEFAULT_LOG_DIR, "scalp_120t.lock")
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
            logger.error(f"⛔ 이미 다른 scalp_120t_bot 인스턴스가 실행 중입니다(R10001 충돌 방지): {lock_err}")
            sys.exit(1)

    try:
        bot = Scalp120tBot(
            dry_run=dry_run,
            budget_cap=args.budget_cap,
            buy1_deposit_pct=args.buy1_pct,
            buy2_deposit_pct=args.buy2_pct,
            hard_sl_pct=args.hard_sl_pct,
            use_gate_stop=bool(args.use_gate_stop),
            enable_gijun_ladder_exit=bool(args.enable_gijun_exit),
            require_profit_for_sma_dc=bool(args.require_profit_for_sma_dc),
            small_trail_trigger_pct=args.small_trail_trigger_pct,
            small_trail_floor_pct=args.small_trail_floor_pct,
            max_tick_pct=args.max_tick_pct,
            min_price=args.min_price,
            min_rvp_60s=args.min_rvp_60s,
            min_accel_3s=args.min_accel,
            enable_flow_filter=bool(args.enable_flow_filter),
            enable_late_power_filter=bool(args.enable_late_power_filter),
            enable_rr_filter=bool(args.enable_rr_filter),
            enable_eviction=bool(args.enable_eviction),
            enable_emergency_block=bool(args.enable_emergency_block),
            tp_exit_cooldown_sec=args.tp_cooldown_sec,
            sl_exit_cooldown_sec=args.sl_cooldown_sec,
            vi_cooldown_sec=args.vi_cooldown_sec,
            entry_start_time=args.entry_start,
            entry_end_time=args.entry_end,
            opening_range_end_time=args.opening_range_end,
            opening_range_guard_end_time=args.opening_range_guard_end,
            opening_range_max_pos=args.opening_range_max_pos,
            breaking_entry_end_time=args.breaking_entry_end,
            force_exit_time=args.force_exit,
            loop_end_time=args.loop_end,
            allow_live_breaking=bool(args.allow_live_breaking),
            enable_discovery_worker=bool(args.enable_discovery_worker),
            condition_name=args.condition_name,
            enable_ws=not args.no_ws,
            enable_market_filter=bool(args.enable_market_filter and not args.disable_market_filter),
            enable_market_vwap_block=bool(args.enable_market_vwap_block),
            max_vwap_disp_pct=args.max_vwap_disp_pct,
            f2_signal_vwap_bonus_pct=(3.0 if args.max_vwap_disp_pct > 0 else 0.0),
            max_gate_chase_pct=args.max_gate_chase_pct,
            max_f2_sma120_disp_pct=args.max_f2_sma120_disp_pct,
            max_ma60_disp_pct=args.max_ma60_disp_pct,
            max_5m_surge_pct=args.max_5m_surge_pct,
            max_sma60_disp=args.max_sma60_disp,
            max_tema_spread=args.max_tema_spread,
            min_tema_spread=args.min_tema_spread,
            require_tema60_rising=bool(args.require_tema60_rising and not args.no_require_tema60_rising),
            min_120t_bars=args.min_120t_bars,
            require_tema_align=bool(args.require_tema_align),
            top1_leader_only=not args.no_top1_leader_only,
            strict_first_buy=not args.no_strict_first_buy,
            leader_switch_margin=args.leader_switch_margin,
            block_reverse_alignment=not args.allow_reverse_alignment,
            require_flow_all_trades=not args.no_flow_all_trades,
            flow_min_rvp_60s=args.flow_min_rvp,
            chart_timeframe=args.chart_timeframe,
            entry_formula=args.entry_formula,
            exit_mode=args.exit_mode,
            h60_gc_lookback_bars=args.h60_gc_lookback,
            m5_gc_lookback_bars=args.m5_gc_lookback,
            enable_macro_gate_filter=(True if args.enable_macro_gate_filter else (False if args.disable_macro_gate_filter else None)),
            gate_tema_p1=args.gate_p1,
            gate_tema_p2=args.gate_p2,
            tema_turn_period=args.tema_turn_period,
            max_gijun_gate_disp_pct=args.max_gijun_gate_disp,
            blue_arrow_lookback_bars=args.blue_arrow_lookback,
            entry_signal_cutoff_time=args.entry_signal_cutoff,
        )
        bot.run_loop(interval_sec=args.interval, once=args.once)
    finally:
        if _lock_fp is not None:
            try:
                _lock_fp.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
