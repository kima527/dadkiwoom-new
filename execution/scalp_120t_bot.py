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
     2) 120틱 기준선/세력선 눌림 반등 OR strategy_120t_wma60 순차돌파 충족
     3) order_flow ExecutionStrengthEngine rvp_60s >= 120% AND tick_acceleration_agent 3초 체결 가속도 충족
   - 청산:
     1) +1.5% 도달 시 50% 반분할 익절 + 잔여 50% 본전 보호선(+0.3%) 가동 후 120틱 WMA60 기울기 반전/데드크로스 시 전량 청산
     2) 비상 칼손절: -1.0% 도달 시 즉시 시장가 손절
     3) 타임컷: 진입 후 240초(4분) 경과 시점까지 +0.5% 미도달 시 즉시 시장가 탈출
     4) 오버나잇 금지: 15:15:00 미청산 전량 시장가 강제 청산
   - 일일 서킷 브레이커: 당일 누적 손실 <= -2.0% 또는 연속 3회 손절 시 신규 매수 중단 및 자동 종료.
4. 내장 틱 레코더 & 안전 기본값:
   - WS 0B/0D 원시 틱 및 120틱 완성봉 -> .tmp/tick_cache/YYYYMMDD/{code}_120t.jsonl 기록.
   - 기본값 --dry-run (모의 체결·손익만 logs/scalp_120t_YYYYMMDD.jsonl 기록), --live 명시 시에만 실주문 발송.
"""

import argparse
import asyncio
import importlib.util
import json
import logging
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
    calculate_120t_tema_indicators,
    calculate_theme_gate_high,
    calculate_theme_gate_line,
    calculate_theme_gijun_line,
)
from execution.order_flow import ExecutionStrengthEngine  # noqa: E402
from execution.refresh_daily_universe import is_excluded_instrument, normalize_code  # noqa: E402
from MovingAveragelineTraid.execution.strategy_120t_wma60 import (  # noqa: E402
    WMA60TickParams,
    calculate_tema as calc_tema,
    calculate_wma,
    evaluate_120t_wma60_entry,
    evaluate_120t_wma60_exit,
)
from data_manager import RealtimeDataManager  # noqa: E402
from tick_acceleration_agent import MIN_TICK_COUNT_3S, TickAccelerationEngine  # noqa: E402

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

DEFAULT_ENTRY_START = dtime(9, 3, 0)
DEFAULT_ENTRY_END = dtime(10, 30, 0)
FORCE_EXIT_TIME = dtime(15, 15, 0)

REST_QUIET_MORNING = (dtime(9, 0, 0), dtime(9, 2, 0))
REST_QUIET_AFTER = (dtime(15, 30, 0), dtime(15, 45, 0))

logger = logging.getLogger("Scalp120tBot")


def configure_scalp_logger(log_dir: str = DEFAULT_LOG_DIR) -> None:
    """120틱 단타 봇 로거 설정."""
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"scalp_120t_{datetime.now().strftime('%Y%m%d')}.log")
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
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)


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
    max_vwap_disp_pct: float = 2.5,   # VWAP 대비 최대 허용 이격 (+2.5%)
    max_ma60_disp_pct: float = 2.0,   # 120틱 60이평 대비 최대 허용 이격 (+2.0%)
    max_5m_surge_pct: float = 5.0,    # 최근 5분 저점 대비 최대 급등폭 (+5.0%)
) -> Tuple[bool, str]:
    """1파 수직 급등 꼭지(과열) 진입 여부 판별."""
    if current_price <= 0:
        return False, "정상 구간"

    if vwap > 0:
        vwap_disp = (current_price - vwap) / vwap * 100.0
        if vwap_disp > max_vwap_disp_pct:
            return True, f"VWAP 과열 이격(+{vwap_disp:.2f}% > +{max_vwap_disp_pct}%)"

    if ma60_120t > 0:
        ma60_disp = (current_price - ma60_120t) / ma60_120t * 100.0
        if ma60_disp > max_ma60_disp_pct:
            return True, f"120틱 60이평 과열 이격(+{ma60_disp:.2f}% > +{max_ma60_disp_pct}%)"

    if recent_5m_low > 0:
        surge_5m = (current_price - recent_5m_low) / recent_5m_low * 100.0
        if surge_5m > max_5m_surge_pct:
            return True, f"단기 5분 수직급등 피로(+{surge_5m:.2f}% > +{max_5m_surge_pct}%)"

    return False, "정상 구간"


def check_120t_entry_filter(
    df_120t: Optional[pd.DataFrame],
    max_sma60_disp: float = 2.0,       # 단순60(주황선) 대비 최대 이격 (+2.0%)
    max_tema_spread: float = 1.5,      # TEMA60(빨강) vs TEMA120(파랑) 최대 이격 (+1.5%)
    require_tema60_rising: bool = True, # TEMA60 우상향 유지 여부
    current_price: Optional[float] = None,
) -> Tuple[bool, str]:
    """
    120틱 진입 필터:
      - True: 진입 허용
      - False: 진입 차단 (사유 반환)
    """
    df_c = _normalize_candle_df(df_120t)
    if df_c.empty or "close" not in df_c.columns or len(df_c) < 120:
        n_bars = 0 if df_120t is None else len(df_c) if not df_c.empty else len(df_120t)
        return False, f"120틱 봉 수 부족({n_bars} < 120)"

    close = pd.to_numeric(df_c["close"], errors="coerce").dropna().astype(float)
    if len(close) < 120:
        return False, f"120틱 봉 수 부족({len(close)} < 120)"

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

    # 2) 하단 지표: TEMA60(빨강) vs TEMA120(파랑) 정배열 및 과열 이격 검사
    tema60 = calc_tema(close, 60)
    tema120 = calc_tema(close, 120)
    t60_cur, t60_prev = float(tema60.iloc[-1]), float(tema60.iloc[-2])
    t120_cur = float(tema120.iloc[-1])

    if not (np.isfinite(t60_cur) and np.isfinite(t60_prev) and np.isfinite(t120_cur)) or t120_cur <= 0:
        return False, "TEMA 계산 불가"

    if t60_cur <= t120_cur:
        return False, f"TEMA 역배열(T60:{t60_cur:,.1f} <= T120:{t120_cur:,.1f})"

    if require_tema60_rising and t60_cur <= t60_prev:
        return False, f"TEMA60 꺾임({t60_prev:,.1f} -> {t60_cur:,.1f})"

    tema_spread = (t60_cur - t120_cur) / t120_cur * 100.0
    if tema_spread > max_tema_spread:
        return False, f"TEMA60-120 과열(+{tema_spread:.2f}% > +{max_tema_spread}%)"

    return True, f"통과(SMA60이격:{disp_sma60:+.2f}%, TEMA이격:{tema_spread:+.2f}%)"


class MarketIndexFilter:
    """
    별도 선물 API 없이 기존 주식 0B 웹소켓(KODEX 레버리지 122630 / KODEX 코스닥150레버리지 233740)만으로
    실시간 시장 지수 추세(VWAP, 3분 변동률, 완성 1분봉 3연속 음봉)를 감시하는 진입 차단 필터.
    """

    def __init__(
        self,
        min_warmup_ticks: int = 5,
        drop_3m_threshold_pct: float = -0.5,
        consec_bear_bars: int = 3,
        vwap_buffer_pct: float = 0.0015,
        hold_sec: float = 30.0,
    ) -> None:
        self.min_warmup_ticks = max(1, int(min_warmup_ticks))
        self.drop_3m_threshold_pct = -abs(float(drop_3m_threshold_pct))
        self.consec_bear_bars = max(1, int(consec_bear_bars))
        self.vwap_buffer_pct = max(0.0, float(vwap_buffer_pct))
        self.hold_sec = max(0.0, float(hold_sec))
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

        reasons: List[str] = []
        if not vwap_ok:
            reasons.append(vwap_msg)
        if change_3m_pct <= self.drop_3m_threshold_pct:
            reasons.append(f"3분 -0.5% 급락({change_3m_pct:+.2f}%)")
        if three_consec_bear:
            reasons.append("1분봉 3연속 음봉")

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
            "vwap": round(vwap, 2),
            "vwap_threshold": round(vwap * (1.0 + self.vwap_buffer_pct), 2),
            "vwap_confirmed": vwap_ok,
            "vwap_status": vwap_msg,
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
        budget_cap: float = 1_000_000.0,
        max_tick_pct: float = 0.20,
        min_price: float = 1000.0,
        min_rvp_60s: float = 120.0,
        min_accel_3s: int = MIN_TICK_COUNT_3S,
        tp1_pct: float = 1.5,
        bep_floor_pct: float = 0.3,
        hard_sl_pct: float = 1.0,
        time_cut_sec: float = 240.0,
        time_cut_min_pct: float = 0.5,
        daily_loss_limit_pct: float = -2.0,
        max_consec_losses: int = 3,
        pending_sell_timeout_sec: float = 5.0,
        entry_start_time: Any = DEFAULT_ENTRY_START,
        entry_end_time: Any = DEFAULT_ENTRY_END,
        condition_name: str = DEFAULT_CONDITION_NAME,
        api: Optional[Any] = None,
        enable_ws: bool = True,
        enable_market_filter: bool = True,
        max_vwap_disp_pct: float = 2.5,
        max_ma60_disp_pct: float = 2.0,
        max_5m_surge_pct: float = 5.0,
        max_sma60_disp: float = 2.0,
        max_tema_spread: float = 1.5,
        require_tema60_rising: bool = True,
        state_path: str = DEFAULT_STATE_PATH,
        daily5_state_path: str = DEFAULT_DAILY5_STATE_PATH,
        daily5_plan_path: str = DEFAULT_DAILY5_PLAN_PATH,
        universe_path: str = DEFAULT_UNIVERSE_PATH,
        tick_cache_dir: str = DEFAULT_TICK_CACHE_DIR,
        log_dir: str = DEFAULT_LOG_DIR,
        wma_params: Optional[WMA60TickParams] = None,
    ) -> None:
        if (not HAS_REAL_API or RealAPIAdapter is None) and api is None:
            raise RuntimeError(f"RealAPIAdapter 로드 실패: {_API_ERR}")

        self.dry_run = bool(dry_run)
        self.budget_cap = float(budget_cap)
        self.max_tick_pct = float(max_tick_pct)
        self.min_price = float(min_price)
        self.min_rvp_60s = float(min_rvp_60s)
        self.min_accel_3s = max(1, int(min_accel_3s))
        self.tp1_pct = float(tp1_pct)
        self.bep_floor_pct = float(bep_floor_pct)
        self.hard_sl_pct = abs(float(hard_sl_pct))
        self.time_cut_sec = float(time_cut_sec)
        self.time_cut_min_pct = float(time_cut_min_pct)
        self.daily_loss_limit_pct = -abs(float(daily_loss_limit_pct))
        self.max_consec_losses = max(1, int(max_consec_losses))
        self.pending_sell_timeout_sec = max(0.5, float(pending_sell_timeout_sec))

        self.entry_start_time = parse_hhmm_time(entry_start_time, DEFAULT_ENTRY_START)
        self.entry_end_time = parse_hhmm_time(entry_end_time, DEFAULT_ENTRY_END)
        self.condition_name = str(condition_name or "").strip()

        self.api = api if api is not None else RealAPIAdapter()
        self.enable_ws = bool(enable_ws)
        self.enable_market_filter = bool(enable_market_filter)
        self.max_vwap_disp_pct = float(max_vwap_disp_pct)
        self.max_ma60_disp_pct = float(max_ma60_disp_pct)
        self.max_5m_surge_pct = float(max_5m_surge_pct)
        self.max_sma60_disp = float(max_sma60_disp)
        self.max_tema_spread = float(max_tema_spread)
        self.require_tema60_rising = bool(require_tema60_rising)
        self.state_path = state_path
        self.daily5_state_path = daily5_state_path
        self.daily5_plan_path = daily5_plan_path
        self.universe_path = universe_path
        self.tick_cache_dir = tick_cache_dir
        self.log_dir = log_dir
        self.wma_params = wma_params or WMA60TickParams(require_gate_break=False, use_xray_filter=False)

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
        self.market_index_filter = MarketIndexFilter()

        # 실시간 조건검색 편입 후보 풀 ({code: {...}})
        self.condition_picks: Dict[str, Dict[str, Any]] = {}
        self._name_cache: Dict[str, str] = {}
        self._market_cache: Dict[str, str] = self._load_universe_market_map()
        self._ka10099_master_loaded: bool = False
        self._daily_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._m2_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._m1_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._t120_cache: Dict[str, Tuple[float, pd.DataFrame]] = {}
        self._live_prices: Dict[str, float] = {}
        self._raw_ticks_recent: Dict[str, List[Dict[str, Any]]] = {}
        self._synthetic_accum_vol: Dict[str, int] = {}
        self._stock_vwap_state: Dict[str, Dict[str, Any]] = {}
        self._ka10003_seeded: Set[str] = set()
        self._v_ref_cache: Dict[str, float] = {}
        self._last_block_log_ts: Dict[str, float] = {}
        self._last_overheat_log_ts: Dict[str, float] = {}
        self._last_120t_filter_log: Dict[str, Tuple[float, str]] = {}
        self._block_log_throttle_sec: float = 15.0

        # 웹소켓 단일 소유 관련 핸들
        self.ws_client: Optional[Any] = None
        self.ws_thread: Optional[threading.Thread] = None
        self.should_stop: bool = False
        self._breaker_cancel_done: bool = False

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
            "circuit_breaker_triggered": False,
            "circuit_breaker_reason": "",
            "trade_history": [],
        }

    def _load_state(self, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        today_s = (now_dt or datetime.now()).strftime("%Y%m%d")
        base = self._default_state(today_s)
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as fp:
                    loaded = json.load(fp)
                if isinstance(loaded, dict):
                    saved_date = str(loaded.get("date") or "")
                    if saved_date == today_s:
                        base.update(loaded)
                    else:
                        base["position"] = loaded.get("position")
            except Exception as exc:
                logger.warning(f"단타 상태 파일 로드 실패({self.state_path}), 초기화: {exc}")
        return base

    def _save_state(self) -> None:
        with self._state_lock:
            _atomic_write_json(self.state_path, self.state)

    def _ensure_today_state(self, now: datetime) -> None:
        today_s = now.strftime("%Y%m%d")
        with self._state_lock:
            cur_date = str(self.state.get("date") or "")
            if (not cur_date) or (today_s > cur_date):
                pos = self.state.get("position")
                self.state = self._default_state(today_s)
                self.state["position"] = pos
                self._breaker_cancel_done = False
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

    def compute_entry_budget(self) -> Tuple[float, float]:
        """단타 1슬롯 예산 = min(--budget-cap, 주문가능현금 * 20%). 반환: (budget, orderable_cash)."""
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
            return 0.0, 0.0
        budget = min(float(self.budget_cap), orderable * 0.20, orderable * 0.992)
        return max(0.0, budget), orderable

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

    def _is_holding_ws_subscribed(self, code: str) -> bool:
        """보유 종목이 현재 WS 0B/0D 구독 집합에 실제로 포함되어 있는지 확인."""
        if self.ws_client is None or not getattr(self.ws_client, "connected", True):
            return False
        cc = normalize_code(code)
        if not cc:
            return False

        top10_key = getattr(self.ws_client, "_last_top10_sync_key", None)
        top10_items: Set[str] = set()
        if isinstance(top10_key, (tuple, list)) and len(top10_key) >= 1 and isinstance(top10_key[0], (tuple, list, set)):
            top10_items = {normalize_code(str(x)) for x in top10_key[0] if x}

        focus_ob = getattr(self.ws_client, "_focus_ob_code", None)
        if isinstance(focus_ob, (tuple, list)) and focus_ob:
            focus_code = normalize_code(str(focus_ob[0]))
        else:
            focus_code = normalize_code(str(focus_ob or ""))

        if top10_items and cc in top10_items:
            if not hasattr(self.ws_client, "subscribe_focus_orderbook_sync") or focus_code == cc:
                return True
        return False

    def _sync_ws_subscriptions(self) -> None:
        """조건검색 편입 활성 풀 + 지수 프록시(122630/233740) + 보유 포지션에 대해 WS 0B/0D 스트림 동기화."""
        if self.ws_client is None:
            return
        with self._cond_lock:
            cond_codes = [
                c
                for c, info in self.condition_picks.items()
                if info.get("active") and normalize_code(c) not in MARKET_INDEX_PROXY_SET
            ]
        pos = self.state.get("position")
        held_code = normalize_code(pos["code"]) if (isinstance(pos, dict) and pos.get("code")) else ""

        ordered: List[str] = []
        seen: Set[str] = set()

        def _push(c: str) -> None:
            nc = normalize_code(c)
            if nc and nc not in seen:
                seen.add(nc)
                ordered.append(nc)

        # 1) 보유 종목(있다면) 또는 최우선 후보를 인덱스 0에 배치해 집중 호가 0D 대상 유지
        if held_code:
            _push(held_code)
        elif cond_codes:
            _push(cond_codes[0])

        # 2) 코스피/코스닥 지수 프록시(122630, 233740) 항상 0B 구독 핀닝 (Top15 교체 시 해제 금지)
        for proxy_code in MARKET_INDEX_PROXY_CODES:
            _push(proxy_code)

        # 3) 나머지 조건검색 활성 후보
        for c in cond_codes:
            _push(c)

        if not ordered:
            return
        focus_code = held_code or (cond_codes[0] if cond_codes else ordered[0])
        try:
            if hasattr(self.ws_client, "sync_top10_stream_sync"):
                self.ws_client.sync_top10_stream_sync(ordered[:15], exchange_hint="KRX")
            if focus_code and hasattr(self.ws_client, "subscribe_focus_orderbook_sync"):
                self.ws_client.subscribe_focus_orderbook_sync(focus_code, exchange_hint="KRX")
        except Exception as exc:
            logger.debug(f"WS 0B/0D 구독 동기화 예외: {exc}")

    def on_condition_insert(self, code: str, cond_name: str = "", price_hint: Optional[float] = None, name_hint: str = "") -> bool:
        """
        키움 실시간 조건검색식 편입(CNSR) 콜백 (웹소켓 이벤트루프 블로킹 방지를 위해 무차단 인메모리 처리):
        1) 지수 프록시 ETF(122630/233740) 및 일봉 봇 보유·매수 예정 종목 무조건 제외
        2) code/name 기반 ETF/ETN/스팩/우선주/관리종목 제외
        3) price_hint/실시간 체결가 기반 <1,000원 or 1호가 > 0.20% 제외 (가격 미수신 시 run_cycle에서 2차 검증)
        """
        cc = normalize_code(code)
        if not cc or len(cc) != 6 or not cc.isalnum() or cc == "000000":
            return False

        if cc in MARKET_INDEX_PROXY_SET:
            logger.debug(f"🛡️ [지수 프록시 매매 격리 제외] 조건검색 편입({cc}, {cond_name}) 차단")
            return False

        now = datetime.now()
        if cc in self.load_daily5_excluded_codes(now_dt=now):
            logger.info(f"🛡️ [일봉 봇 격리 제외] 조건검색 편입({cc}, {cond_name}) 차단")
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
            tick_pct = calc_tick_pct(px)
            if px < self.min_price or tick_pct > self.max_tick_pct:
                logger.info(
                    f"⏭️ [유동성·호가 가드 제외] {nm}({cc}) 현재가:{px:,.0f}원, 1호가비율:{tick_pct:.3f}% (기준: >=1,000원, <={self.max_tick_pct:.2f}%)"
                )
                return False

        label = str(cond_name or self.condition_name or "CNSR").strip()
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
                    "first_seen": time.time(),
                    "last_seen": time.time(),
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
                entry["last_seen"] = time.time()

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

        self._live_prices[cc] = price
        raw_t = str(tick_data.get("time") or dt.strftime("%H%M%S")).replace(":", "").strip()
        time_hhmmss = raw_t[:6] if len(raw_t) >= 6 and raw_t[:6].isdigit() else dt.strftime("%H%M%S")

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

        accum_vol = int(_abs_float(tick_data.get("accum_volume", 0)))
        if accum_vol <= 0:
            accum_vol = self._synthetic_accum_vol.get(cc, 0) + qty
        self._synthetic_accum_vol[cc] = accum_vol

        date_s = dt.strftime("%Y%m%d")
        vw_st = self._stock_vwap_state.get(cc)
        if vw_st is None or vw_st.get("date") != date_s:
            vw_st = {"date": date_s, "cum_pv": 0.0, "cum_vol": 0}
            self._stock_vwap_state[cc] = vw_st
        vw_st["cum_pv"] += price * qty
        vw_st["cum_vol"] += qty

        tick_for_engines = {
            **tick_data,
            "code": cc,
            "price": price,
            "qty": qty,
            "accum_volume": accum_vol,
            "time": time_hhmmss,
        }
        v_ref = float(self._v_ref_cache.get(cc, 20_000_000.0))
        is_nxt = str(tick_data.get("exchange", "KRX")).upper() == "NXT"
        self.strength_engine.on_tick(tick_for_engines, v_ref_1m=v_ref, now_ts=ts, is_nxt=is_nxt)
        self._run_accel_process_tick(tick_for_engines)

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

        # 120틱 완성 봉 생성 시 .tmp/tick_cache/YYYYMMDD/{code}_120t.jsonl 에 즉시 기록
        cur_len = len(dm.candles_120t)
        if cur_len > 0:
            latest_bar = dm.candles_120t[-1]
            completed = (cur_len > prev_len) or (
                prev_len == dm.candles_120t.maxlen and latest_bar.get("time") != prev_tail_time
            )
            if completed:
                self._append_tick_cache_record(cc, "120t_bar", latest_bar, now_dt=dt)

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
                cc, ticks, v_ref_1m=float(self._v_ref_cache.get(cc, 20_000_000.0)), now_ts=ts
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
            return self._get_cached_df(self._m2_cache, code, ttl_sec=10.0, fetcher=self.api.get_2m_candles)
        return pd.DataFrame()

    def _get_1m_df(self, code: str) -> pd.DataFrame:
        if hasattr(self.api, "get_1m_candles"):
            return self._get_cached_df(self._m1_cache, code, ttl_sec=10.0, fetcher=self.api.get_1m_candles)
        return pd.DataFrame()

    def _get_120t_df(self, code: str) -> pd.DataFrame:
        cc = normalize_code(code)
        df_rest = pd.DataFrame()
        if hasattr(self.api, "get_120t_candles"):
            df_rest = self._get_cached_df(self._t120_cache, cc, ttl_sec=2.0, fetcher=self.api.get_120t_candles)
        if not df_rest.empty:
            return df_rest
        dm = self.data_managers.get(cc)
        if dm is not None:
            local_bars = dm.get_completed_and_current_120t_candles()
            if local_bars:
                return _normalize_candle_df(pd.DataFrame(local_bars))
        return pd.DataFrame()

    def _get_completed_120t_close(
        self,
        cc: str,
        pos: Dict[str, Any],
        df_120t: Optional[pd.DataFrame] = None,
    ) -> Optional[float]:
        """가장 최근 120틱 완성봉(진행중 미완성 버퍼 제외)의 종가를 반환합니다."""
        if df_120t is not None and not df_120t.empty:
            df_c = _normalize_candle_df(df_120t)
            if not df_c.empty and "is_completed" in df_c.columns:
                df_c = df_c[df_c["is_completed"].astype(bool)]
            if not df_c.empty and "close" in df_c.columns:
                val = float(df_c["close"].iloc[-1])
                return val if val > 0 else None

        dm = self.data_managers.get(cc)
        if dm is not None and len(dm.candles_120t) > 0:
            entry_cnt = pos.get("_entry_120t_count")
            entry_last_tm = pos.get("_entry_120t_last_time")
            last_bar = dm.candles_120t[-1]
            has_new_bar = (
                (entry_cnt is None and entry_last_tm is None)
                or (len(dm.candles_120t) > int(entry_cnt or 0))
                or (last_bar.get("time") != entry_last_tm)
            )
            if has_new_bar:
                val = float(last_bar.get("close", 0.0) or 0.0)
                return val if val > 0 else None

        if hasattr(self.api, "get_120t_candles"):
            df_rest = self._get_cached_df(self._t120_cache, cc, ttl_sec=2.0, fetcher=self.api.get_120t_candles)
            if not df_rest.empty and "close" in df_rest.columns:
                df_done = df_rest.iloc[:-1] if (getattr(self.api, "real_client", None) is not None and len(df_rest) >= 2) else df_rest
                if getattr(self.api, "real_client", None) is not None and len(df_rest) < 2:
                    df_done = pd.DataFrame()
                if not df_done.empty and "is_completed" in df_done.columns:
                    df_done = df_done[df_done["is_completed"].astype(bool)]
                if not df_done.empty:
                    entry_at = str(pos.get("entry_at") or "").replace("T", " ").strip()
                    if entry_at and "time" in df_done.columns and getattr(self.api, "real_client", None) is not None:
                        last_tm = str(df_done["time"].iloc[-1] or "").strip()
                        if last_tm and len(last_tm) >= 19 and last_tm[:19] < entry_at[:19]:
                            return None
                    val = float(df_done["close"].iloc[-1])
                    return val if val > 0 else None
        return None

    # -----------------------------------------------------------------------
    # 3중 진입 필터 & 신호 평가
    # -----------------------------------------------------------------------

    @staticmethod
    def extract_target_pivot_line(
        entry_price: float,
        df_120t: Optional[pd.DataFrame] = None,
        df_2m: Optional[pd.DataFrame] = None,
        df_daily: Optional[pd.DataFrame] = None,
        min_pct: float = 0.8,
        max_pct: float = 4.0,
    ) -> Tuple[Optional[float], str]:
        """
        진입가 대비 +0.8% ~ +4.0% 구간 내 가장 가까운 상단 변곡기준선(gijun_line/gate_line)을 탐색합니다.
        반환: (target_pivot_line, source_tag) 또는 (None, "")
        """
        ep = float(entry_price or 0.0)
        if ep <= 0:
            return None, ""
        low_bound = ep * (1.0 + float(min_pct) / 100.0)
        high_bound = ep * (1.0 + float(max_pct) / 100.0)
        candidates: List[Tuple[float, str]] = []

        def _collect_col(df_in: pd.DataFrame, col: str, label: str) -> None:
            if col not in df_in.columns:
                return
            s = pd.to_numeric(df_in[col], errors="coerce").dropna()
            if s.empty:
                return
            val = float(s.iloc[-1])
            if np.isfinite(val) and low_bound <= val <= high_bound:
                candidates.append((val, label))

        for tf_label, raw_df in (("120t", df_120t), ("2m", df_2m), ("daily", df_daily)):
            df_c = _normalize_candle_df(raw_df)
            if df_c.empty:
                continue
            for col in (
                "gijun_line",
                "gate_line",
                "theme_gijun",
                "theme_gate",
                "theme_gate_high",
                "wma_gate",
                "wma_gate_high",
                "prev_theme_gijun",
                "prev_theme_gate",
            ):
                _collect_col(df_c, col, f"{tf_label}:{col}")

            if "close" not in df_c.columns:
                continue
            if tf_label == "120t" and len(df_c) >= 62:
                ind_120 = calculate_120t_tema_indicators(df_c, current_price=None)
                for col in (
                    "theme_gijun",
                    "prev_theme_gijun",
                    "theme_gate",
                    "prev_theme_gate",
                    "theme_gate_high",
                    "wma_gate",
                    "wma_gate_high",
                ):
                    _collect_col(ind_120, col, f"{tf_label}:{col}")
            else:
                if len(df_c) >= 21:
                    ind_g = calculate_theme_gate_line(df_c, p1=5, p2=20)
                    _collect_col(ind_g, "theme_gate", f"{tf_label}:theme_gate")
                    ind_gh = calculate_theme_gate_high(df_c, p1=5, p2=20)
                    _collect_col(ind_gh, "theme_gate_high", f"{tf_label}:theme_gate_high")
                if len(df_c) >= 62:
                    ind_gj = calculate_theme_gijun_line(df_c, p_fast=5, p_mid=20, p_slow=60)
                    _collect_col(ind_gj, "theme_gijun", f"{tf_label}:theme_gijun")

        if not candidates:
            return None, ""
        best_val, best_lbl = min(candidates, key=lambda x: x[0])
        return round(float(best_val), 2), best_lbl

    @staticmethod
    def check_macro_theme_gate_above(
        price: float,
        df_2m: Optional[pd.DataFrame] = None,
        df_daily: Optional[pd.DataFrame] = None,
    ) -> Tuple[bool, str]:
        """
        필터 1: 2분봉 또는 일봉 급등관문선(theme_gate) 상단 위치 확인.
        유효하게 산출된 관문선이 존재하고 현재가가 관문선 이상(오차 0.2% 이내 허용)일 때 통과.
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

        if not checks:
            return False, "급등관문선 미형성"
        failed = [f"{lbl}({gv:,.0f})" for lbl, gv, ok in checks if not ok]
        if failed:
            return False, f"급등관문선 하단({', '.join(failed)} > 현재가 {price:,.0f})"
        passed_lbl = ", ".join(f"{lbl}({gv:,.0f})" for lbl, gv, _ in checks)
        return True, f"급등관문선 상단({passed_lbl})"

    @staticmethod
    def check_120t_gijun_seryek_pullback(
        df_120t: Optional[pd.DataFrame],
        current_price: float,
        touch_tol_pct: float = 0.8,
    ) -> Tuple[bool, str]:
        """
        필터 2 경로 A: 120틱 기준선(theme_gijun) 또는 세력선(theme_seryek) ±0.8% 눌림 후 양봉 반등 확인.
        """
        df_c = _normalize_candle_df(df_120t)
        if df_c.empty or len(df_c) < 62:
            return False, "120틱 봉 부족"
        ind = calculate_120t_tema_indicators(df_c, current_price=current_price)
        if ind.empty or len(ind) < 3:
            return False, "120틱 지표 산출 불가"

        last = ind.iloc[-1]
        prev = ind.iloc[-2]
        cur_open = float(last.get("open", current_price) or current_price)
        prev_close = float(prev.get("close", current_price) or current_price)
        is_rebound_candle = (current_price > cur_open) and (current_price >= prev_close)
        if not is_rebound_candle:
            return False, "양봉 반등 미확인"

        recent = ind.tail(3)
        for col, label in (("theme_seryek", "120틱 세력선"), ("theme_gijun", "120틱 기준선")):
            raw_lvl = last.get(col, np.nan)
            if pd.isna(raw_lvl):
                continue
            lvl = float(raw_lvl)
            if lvl <= 0:
                continue
            lows = pd.to_numeric(recent["low"], errors="coerce").dropna()
            if lows.empty:
                continue
            touched = bool(((lows >= lvl * (1.0 - touch_tol_pct / 100.0)) & (lows <= lvl * (1.0 + touch_tol_pct / 100.0))).any())
            if touched and current_price >= lvl:
                return True, f"{label}({lvl:,.0f}원) 눌림 반등"
        return False, "기준선/세력선 눌림 반등 미충족"

    def check_order_flow_and_accel(
        self,
        code: str,
        df_1m: Optional[pd.DataFrame],
        now_ts: Optional[float] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        필터 3: ExecutionStrengthEngine rvp_60s >= 120% AND TickAccelerationEngine 3초 가속도 기준 충족.
        """
        cc = normalize_code(code)
        ts = float(now_ts if now_ts is not None else time.time())
        metrics = self.strength_engine.evaluate_entry_strength(
            cc,
            df_1m=_normalize_candle_df(df_1m),
            v_ref_1m=self._v_ref_cache.get(cc),
            now_ts=ts,
            enforce_min_turnover=False,
            mutate_state=False,
        )
        rvp_60s = float(metrics.get("rvp_60s", 0.0) or 0.0)
        rvp_valid = bool(metrics.get("rvp_valid", False))
        accel_3s = float(self.accel_engine.rankings.get(cc, 0.0) or 0.0)

        passed = bool(rvp_valid and rvp_60s >= self.min_rvp_60s and accel_3s >= float(self.min_accel_3s))
        info = {
            **metrics,
            "rvp_60s": round(rvp_60s, 2),
            "accel_3s": accel_3s,
            "min_rvp_60s": self.min_rvp_60s,
            "min_accel_3s": self.min_accel_3s,
            "filter3_passed": passed,
        }
        return passed, info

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
        vwap_val = 0.0
        ma60_val = 0.0
        low_candidates: List[float] = []

        # 1) 1분봉 기준 당일 VWAP & 최근 5분 저점
        df1 = _normalize_candle_df(df_1m)
        if not df1.empty and "close" in df1.columns:
            today_df1 = df1
            has_time_meta = False
            if isinstance(df1.index, pd.DatetimeIndex):
                has_time_meta = True
                mask_today = df1.index.strftime("%Y%m%d") == today_ymd
                today_df1 = df1[mask_today]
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

            if not today_df1.empty:
                if "volume" in today_df1.columns:
                    vol_s = today_df1["volume"].fillna(0.0).astype(float)
                    cls_s = today_df1["close"].astype(float)
                    valid_v = (vol_s > 0) & (cls_s > 0)
                    if valid_v.any():
                        v_sum = float(vol_s[valid_v].sum())
                        if v_sum > 0:
                            vwap_val = float((cls_s[valid_v] * vol_s[valid_v]).sum() / v_sum)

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

        # 2) 120틱 60이평 (WMA60)
        df120 = _normalize_candle_df(df_120t)
        if df120.empty and cc in self.data_managers:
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
    ) -> Dict[str, Any]:
        """조건검색 편입 후보 종목에 대한 시장 지수 필터 + 3중 진입 필터 종합 판정."""
        cc = normalize_code(code)
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())

        # 시간대 게이트 (기본 09:03:00 ~ 10:30:00 골든타임, CLI 조정 가능)
        if not (self.entry_start_time <= now.time() <= self.entry_end_time):
            return {"should_buy": False, "code": cc, "reason": f"골든타임 외({now.strftime('%H:%M:%S')})"}
        if self.state.get("circuit_breaker_triggered"):
            return {"should_buy": False, "code": cc, "reason": "일일 서킷 브레이커 발동 상태"}
        if self.state.get("position") is not None:
            return {"should_buy": False, "code": cc, "reason": "1슬롯 이미 보유 중"}

        if cc in MARKET_INDEX_PROXY_SET:
            return {"should_buy": False, "code": cc, "reason": "지수 프록시 ETF 매매 격리 제외"}

        # 조건검색 편입 여부 확인
        if require_condition_pick:
            with self._cond_lock:
                pick = self.condition_picks.get(cc)
            if not pick or not pick.get("active"):
                return {"should_buy": False, "code": cc, "reason": "실시간 조건검색 미편입 종목"}

        # 일봉 봇 보유·예정 종목 실시간 재확인 격리
        if cc in self.load_daily5_excluded_codes(now_dt=now):
            return {"should_buy": False, "code": cc, "reason": "일봉 봇 보유/예정 종목 격리 제외"}

        # 유동성·호가 가드 (주가 >= 1,000원 AND 1호가 <= 0.20%)
        tick_pct = calc_tick_pct(price)
        if price < self.min_price or tick_pct > self.max_tick_pct:
            return {"should_buy": False, "code": cc, "reason": f"유동성·호가 가드 미달({price:,.0f}원, {tick_pct:.3f}%>{self.max_tick_pct:.2f}%)"}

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

        # 과열 추격 매수 방지 가드 (VWAP 이격 / 120틱 60이평 이격 / 5분 급등)
        vwap_val, ma60_val, low_5m_val = self._compute_overheat_metrics(
            cc, df_120t=df_120t, df_1m=df_1m, now_dt=now, now_ts=ts
        )
        overheated, overheat_reason = is_overheated_entry(
            current_price=price,
            vwap=vwap_val,
            ma60_120t=ma60_val,
            recent_5m_low=low_5m_val,
            max_vwap_disp_pct=self.max_vwap_disp_pct,
            max_ma60_disp_pct=self.max_ma60_disp_pct,
            max_5m_surge_pct=self.max_5m_surge_pct,
        )
        if overheated:
            self._log_overheat_block(cc, name, price, overheat_reason, now_ts=ts)
            return {
                "should_buy": False,
                "code": cc,
                "market": mkt,
                "overheat_reason": overheat_reason,
                "reason": f"OVERHEAT_BLOCK: {overheat_reason}",
            }

        # 필터 1: 2분봉/일봉 급등관문선 상단 위치
        gate_ok, gate_msg = self.check_macro_theme_gate_above(price, df_2m=df_2m, df_daily=df_daily)
        if not gate_ok:
            return {"should_buy": False, "code": cc, "reason": f"[필터1 미달] {gate_msg}"}

        # 필터 2: 120틱 기준선/세력선 눌림 반등 OR strategy_120t_wma60 순차돌파
        pullback_ok, pullback_msg = self.check_120t_gijun_seryek_pullback(df_120t, current_price=price)
        wma_res = evaluate_120t_wma60_entry(
            df_120t=_normalize_candle_df(df_120t),
            current_price=price,
            params=self.wma_params,
            df_2m=_normalize_candle_df(df_2m),
            ticks=self._raw_ticks_recent.get(cc),
        )
        wma_ok = bool(wma_res.get("should_buy", False))
        if not (pullback_ok or wma_ok):
            return {"should_buy": False, "code": cc, "reason": f"[필터2 미달] {pullback_msg} / {wma_res.get('reason', '')}"}

        trigger_tag = pullback_msg if pullback_ok else str(wma_res.get("reason") or "120틱 WMA60 순차돌파")

        # 필터 3: order_flow RVP_60s >= 120% AND TickAcceleration 3초 가속도
        f3_ok, f3_info = self.check_order_flow_and_accel(cc, df_1m=df_1m, now_ts=ts)
        if not f3_ok:
            return {
                "should_buy": False,
                "code": cc,
                "reason": (
                    f"[필터3 미달] rvp_valid={f3_info.get('rvp_valid')}, "
                    f"rvp60={f3_info.get('rvp_60s')}%<{self.min_rvp_60s}%, "
                    f"accel3s={f3_info.get('accel_3s')}<{self.min_accel_3s}"
                ),
            }

        # 기존 매수 조건 충족 후 최종 120틱 진입 필터 검사
        ok_120t, filter_msg = check_120t_entry_filter(
            df_120t,
            max_sma60_disp=self.max_sma60_disp,
            max_tema_spread=self.max_tema_spread,
            require_tema60_rising=self.require_tema60_rising,
            current_price=price,
        )
        if not ok_120t:
            self._log_120t_entry_block(cc, name, filter_msg, now_ts=ts)
            return {
                "should_buy": False,
                "code": cc,
                "market": mkt,
                "filter_msg": filter_msg,
                "reason": f"120T_OVERHEAT_BLOCK: {filter_msg}",
            }

        # 목표 상단 변곡기준선 (+0.8% ~ +4.0% 구간 내 가장 가까운 gijun_line / gate_line)
        target_pivot, pivot_src = self.extract_target_pivot_line(
            price,
            df_120t=df_120t,
            df_2m=df_2m,
            df_daily=df_daily,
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
            "target_pivot_line": target_pivot,
            "target_pivot_source": pivot_src,
            "rvp_60s": f3_info.get("rvp_60s"),
            "accel_3s": f3_info.get("accel_3s"),
            "filter_msg": filter_msg,
            "reason": f"✅ {gate_msg} + {trigger_tag} + RVP60={f3_info.get('rvp_60s')}% / 3초가속={f3_info.get('accel_3s')} | {filter_msg}",
        }

    # -----------------------------------------------------------------------
    # 주문 실행 · 청산 평가 · 서킷 브레이커
    # -----------------------------------------------------------------------

    def _enter_position(self, signal: Dict[str, Any], now_dt: Optional[datetime] = None, now_ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())
        cc = normalize_code(signal["code"])
        if cc in MARKET_INDEX_PROXY_SET:
            logger.warning(f"🛡️ [지수 프록시 매매 격리] {cc} 신규 매수 주문 차단")
            return None
        price = float(signal["price"])
        budget, orderable = self.compute_entry_budget()
        qty = int(budget // price)
        if qty <= 0:
            logger.warning(f"⚠️ [{cc}] 1슬롯 예산 부족 (budget={budget:,.0f}원, orderable={orderable:,.0f}원, 현재가={price:,.0f}원)")
            return None

        sig_name = signal.get("name") or cc
        sig_reason = signal.get("reason", "")
        mode_tag = "[DRY-RUN]" if self.dry_run else "[LIVE]"
        if self.dry_run:
            ord_no = f"DRY_SCALP_BUY_{cc}_{now.strftime('%H%M%S')}"
            logger.info(
                f"💻 {mode_tag} [120틱 매수] {sig_name}({cc}) {qty}주 @ {price:,.0f}원 "
                f"(예산:{budget:,.0f}원, 가용현금:{orderable:,.0f}원) | {sig_reason}"
            )
        else:
            with self._api_lock:
                ord_no = self.api.place_buy_order(cc, qty, price=int(price), order_type="03", exchange_override="KRX")
            if not ord_no:
                logger.error(f"❌ [LIVE 120틱 매수 실패] {sig_name}({cc}) {qty}주")
                return None
            logger.info(
                f"🚀 {mode_tag} [120틱 매수 발송] {sig_name}({cc}) {qty}주 @ 시장가 | 주문:{ord_no} | {sig_reason}"
            )

        target_pivot = signal.get("target_pivot_line")
        pivot_src = str(signal.get("target_pivot_source") or "")
        if target_pivot is None:
            cached_120t = self._t120_cache.get(cc, (0.0, None))[1]
            cached_2m = self._m2_cache.get(cc, (0.0, None))[1]
            cached_daily = self._daily_cache.get(cc, (0.0, None))[1]
            if (cached_120t is None or (isinstance(cached_120t, pd.DataFrame) and cached_120t.empty)) and cc in self.data_managers:
                bars = list(self.data_managers[cc].candles_120t)
                if bars:
                    cached_120t = pd.DataFrame(bars)
            target_pivot, pivot_src = self.extract_target_pivot_line(
                price,
                df_120t=cached_120t,
                df_2m=cached_2m,
                df_daily=cached_daily,
            )

        dm = self.data_managers.get(cc)
        entry_120t_count = len(dm.candles_120t) if dm is not None else 0
        entry_120t_last_time = dm.candles_120t[-1].get("time") if (dm is not None and dm.candles_120t) else None

        entry_notional = float(qty * price)
        pos = {
            "code": cc,
            "name": signal.get("name") or cc,
            "qty": qty,
            "orig_qty": qty,
            "entry_price": price,
            "entry_notional": entry_notional,
            "entry_time": ts,
            "entry_at": now.isoformat(timespec="seconds"),
            "max_price": price,
            "max_profit_pct": 0.0,
            "target_pivot_line": float(target_pivot) if target_pivot and float(target_pivot) > 0 else None,
            "target_pivot_source": pivot_src,
            "pivot_state": "IDLE" if (target_pivot and float(target_pivot) > 0) else None,
            "pivot_test_started_at": None,
            "pivot_test_high": None,
            "pivot_broken_at": None,
            "half_sold": False,
            "bep_armed": False,
            "bep_floor_pct": self.bep_floor_pct,
            "partial_realized_won": 0.0,
            "exit_state": "OPEN",
            "pending_sell": None,
            "_entry_120t_count": entry_120t_count,
            "_entry_120t_last_time": entry_120t_last_time,
            "order_no": ord_no,
            "trigger": signal.get("trigger", ""),
        }
        with self._state_lock:
            self.state["position"] = pos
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
            "budget": round(budget, 2),
            "order_no": ord_no,
            "reason": signal.get("reason", ""),
        }, now_dt=now)
        return pos

    def _cancel_unfilled_orders_on_breaker(self, reason: str = "") -> int:
        """서킷 브레이커 종료 직전(--live) 미체결 주문을 일괄 취소합니다 (일봉 봇 격리 종목 제외)."""
        if self.dry_run:
            self._breaker_cancel_done = True
            return 0
        if self._breaker_cancel_done:
            return 0

        cancelled = 0
        excluded_daily5 = self.load_daily5_excluded_codes()
        own_order_nos: Set[str] = {
            str(h.get("order_no") or "").strip()
            for h in (self.state.get("trade_history") or [])
            if isinstance(h, dict) and h.get("order_no")
        }
        pos = self.state.get("position")
        if isinstance(pos, dict):
            if pos.get("order_no"):
                own_order_nos.add(str(pos.get("order_no")).strip())
            ps = pos.get("pending_sell")
            if isinstance(ps, dict) and ps.get("order_no"):
                own_order_nos.add(str(ps.get("order_no")).strip())

        unfilled_ok, unfilled = self._fetch_unfilled_orders()
        if unfilled_ok and unfilled and hasattr(self.api, "cancel_order"):
            for u in unfilled:
                ord_no = str(u.get("order_no") or "").strip()
                cc = normalize_code(u.get("stock_code") or u.get("code") or "")
                u_qty = int(_abs_float(u.get("unfilled_qty", 0)))
                if not ord_no or not cc or u_qty <= 0:
                    continue
                if cc in excluded_daily5 and ord_no not in own_order_nos:
                    logger.info(f"🛡️ [서킷 브레이커 취소 제외] 일봉 봇 격리 종목 미체결({cc}, 주문:{ord_no}) 보존")
                    continue
                with self._api_lock:
                    try:
                        self.api.cancel_order(ord_no, cc, u_qty)
                        cancelled += 1
                        logger.warning(f"🧹 [서킷 브레이커 미체결 일괄취소] {cc} {u_qty}주 (주문:{ord_no}) | 사유:{reason}")
                    except Exception as exc:
                        logger.error(f"❌ [서킷 브레이커 취소 실패] {cc} (주문:{ord_no}): {exc}")
        elif not unfilled_ok and hasattr(self.api, "cancel_all_open_orders"):
            with self._api_lock:
                try:
                    self.api.cancel_all_open_orders()
                    cancelled += 1
                    logger.warning(f"🧹 [서킷 브레이커 미체결 일괄취소] 전체 호출 완료 | 사유:{reason}")
                except Exception as exc:
                    logger.error(f"❌ [서킷 브레이커 일괄취소 예외]: {exc}")

        self._breaker_cancel_done = True
        return cancelled

    def _record_closed_trade_and_check_breaker(
        self,
        pos: Dict[str, Any],
        total_pnl_won: float,
        reason: str,
        now: datetime,
    ) -> None:
        init_notional = float(pos.get("entry_notional") or (pos.get("orig_qty", 1) * pos.get("entry_price", 1.0)))
        trade_ret_pct = (total_pnl_won / init_notional * 100.0) if init_notional > 0 else 0.0
        is_loss = total_pnl_won < 0

        breaker_reason = ""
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

            cum_pct = float(self.state["daily_realized_pnl_pct"])
            consec = int(self.state["consecutive_losses"])

            if cum_pct <= self.daily_loss_limit_pct:
                breaker_reason = f"당일 누적 손실 한도 도달 ({cum_pct:+.2f}% <= {self.daily_loss_limit_pct:+.2f}%)"
            elif consec >= self.max_consec_losses:
                breaker_reason = f"연속 손절 {consec}회 도달 (>= {self.max_consec_losses}회)"

            if breaker_reason:
                self.state["circuit_breaker_triggered"] = True
                self.state["circuit_breaker_reason"] = breaker_reason
                logger.error(f"🛑 [일일 서킷 브레이커 발동] {breaker_reason} ➔ 금일 신규 매수 영구 중단 및 종료!")

            self.state["position"] = None
            self._save_state()

        if breaker_reason:
            self._cancel_unfilled_orders_on_breaker(reason=breaker_reason)
            self.should_stop = True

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
        """체결 확정된 매도 수량을 state / 거래 로그 / 서킷 브레이커에 반영합니다."""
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
            self._record_closed_trade_and_check_breaker(pos, total_pnl_won=total_trade_won, reason=sell_reason, now=now)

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
            "circuit_breaker_triggered": bool(self.state.get("circuit_breaker_triggered", False)),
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
            "circuit_breaker_triggered": bool(self.state.get("circuit_breaker_triggered", False)),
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

    def _check_wma60_reversal_exit(
        self,
        cc: str,
        cur_px: float,
        entry_px: float,
        holding_sec: float,
        max_profit_pct: float,
        df_120t: Optional[pd.DataFrame] = None,
    ) -> Optional[str]:
        """120틱 WMA60 기울기 반전 또는 WMA20-60 데드크로스 여부를 점검합니다."""
        df_exit = _normalize_candle_df(df_120t)
        if df_exit.empty:
            df_exit = self._get_120t_df(cc)
        if df_exit.empty:
            return None
        wma_exit = evaluate_120t_wma60_exit(
            df_120t=df_exit,
            current_price=cur_px,
            buy_price=entry_px,
            params=self.wma_params,
            target_m_line=None,
            tema_sl=None,
            holding_seconds=max(holding_sec, 181.0),
            max_profit_pct=max_profit_pct,
        )
        if wma_exit.get("should_sell"):
            return str(wma_exit.get("reason", "") or "WMA60 하락반전")
        return None

    def evaluate_position_exit(
        self,
        current_price: Optional[float] = None,
        df_120t: Optional[pd.DataFrame] = None,
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
        holdings: Optional[Dict[str, dict]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        보유 중인 1슬롯 단타 포지션 청산 규칙 평가 및 주문 집행:
          1) 15:15:00 이후 오버나잇 방지 전량 강제 시장가 청산
          2) -1.0% 비상 칼손절
          3) pos["target_pivot_line"] 존재 시 '변곡기준선 돌파 시도 후 실패/이탈 청산':
             - cur_px >= target_pivot_line * 0.998 -> PIVOT_TESTING (pivot_test_started_at, pivot_test_high)
             - PIVOT_TESTING 중 ① cur_px < target_pivot_line & 고점 대비 -0.5% 이상 반락 OR ② 60초 경과 미돌파
               -> EXIT_PIVOT_BREAKOUT_FAIL 전량 시장가 매도
             - 120틱 완성봉 종가 >= target_pivot_line * 1.003 안착 -> PIVOT_BROKEN 전환 홀딩
             - PIVOT_BROKEN 후 cur_px < target_pivot_line * 0.998 이탈 OR WMA60 반전 -> 전량 시장가 청산
             - 240초 타임컷(PIVOT_BROKEN 이전 +0.5% 미도달 시) 유지
          4) target_pivot_line 미존재 시 폴백: 240초 타임컷 / +1.5% 반분할 + +0.3% BEP / WMA60 반전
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

        ret_pct = ((cur_px - entry_px) / entry_px) * 100.0
        max_px = max(float(pos.get("max_price", entry_px) or entry_px), cur_px)
        max_profit_pct = max(float(pos.get("max_profit_pct", 0.0) or 0.0), ((max_px - entry_px) / entry_px) * 100.0)
        pos["max_price"] = max_px
        pos["max_profit_pct"] = round(max_profit_pct, 4)

        # --live PENDING 주문이 이미 진행 중이면 중복 매도 없이 체결/잔고 확인 우선 수행
        if (not self.dry_run) and isinstance(pos.get("pending_sell"), dict) and pos["pending_sell"].get("order_no"):
            return self._reconcile_live_pending_sell(pos, cur_px=cur_px, now=now, ts=ts, holdings=holdings)

        holding_sec = max(0.0, ts - float(pos.get("entry_time", ts) or ts))
        half_sold = bool(pos.get("half_sold", False))
        bep_armed = bool(pos.get("bep_armed", False))
        bep_floor = float(pos.get("bep_floor_pct", self.bep_floor_pct) or self.bep_floor_pct)
        pivot_px = float(pos.get("target_pivot_line") or 0.0)

        avail_qty = self._resolve_sellable_qty(pos, holdings=holdings)
        if avail_qty <= 0:
            return None

        sell_qty = 0
        sell_reason = ""
        exit_type = ""
        is_partial = False

        # 1) 15:15:00 이후 오버나잇 금지 강제 청산
        if now.time() >= FORCE_EXIT_TIME:
            sell_qty = avail_qty
            exit_type = "FORCE_EOD_1515"
            sell_reason = f"🕒 [15:15 오버나잇 금지 강제청산] 잔여 전량 시장가 청산 ({ret_pct:+.2f}%)"

        # 2) 비상 칼손절 (-1.0%)
        elif ret_pct <= -self.hard_sl_pct:
            sell_qty = avail_qty
            exit_type = "STOP_LOSS_HARD_1PCT"
            sell_reason = f"🚨 [비상 칼손절 -{self.hard_sl_pct:.1f}%] {cur_px:,.0f}원 ({ret_pct:+.2f}%)"

        # 3) 목표 상단 변곡기준선(target_pivot_line) 돌파 시도 · 실패 · 안착 추세 홀딩 구조
        elif pivot_px > 0:
            pivot_state = str(pos.get("pivot_state") or "IDLE").upper()
            if pivot_state not in ("IDLE", "PIVOT_TESTING", "PIVOT_BROKEN"):
                pivot_state = "IDLE"

            # 3-A) IDLE -> PIVOT_TESTING 시작 (target_pivot_line * 0.998 이상 도달 시)
            if pivot_state == "IDLE" and cur_px >= pivot_px * 0.998:
                pivot_state = "PIVOT_TESTING"
                pos["pivot_state"] = "PIVOT_TESTING"
                pos["pivot_test_started_at"] = ts
                pos["pivot_test_high"] = cur_px
                logger.info(
                    f"🎯 [{cc}] 변곡기준선 돌파 시도 시작(PIVOT_TESTING): 현재가 {cur_px:,.0f}원 >= 기준선*0.998({pivot_px * 0.998:,.1f}원, 목표:{pivot_px:,.0f}원)"
                )

            if pivot_state == "PIVOT_TESTING":
                prev_test_high = float(pos.get("pivot_test_high") or cur_px)
                test_high = max(prev_test_high, cur_px)
                pos["pivot_test_high"] = test_high
                if pos.get("pivot_test_started_at") is None:
                    pos["pivot_test_started_at"] = ts

                # 120틱 완성봉 종가가 target_pivot_line * 1.003 이상 안착 시 PIVOT_BROKEN 전환
                completed_close = self._get_completed_120t_close(cc, pos, df_120t=df_120t)
                if completed_close is not None and completed_close >= pivot_px * 1.003:
                    pivot_state = "PIVOT_BROKEN"
                    pos["pivot_state"] = "PIVOT_BROKEN"
                    pos["pivot_broken_at"] = ts
                    logger.info(
                        f"🚀 [{cc}] 변곡기준선 120틱 완성봉 안착(PIVOT_BROKEN): 종가 {completed_close:,.0f}원 >= {pivot_px * 1.003:,.1f}원 ➔ 추세 홀딩"
                    )

            if pivot_state == "PIVOT_BROKEN":
                # 돌파 안착 이후: target_pivot_line * 0.998 지지 이탈 OR 120틱 WMA60 반전 시 전량 청산
                if cur_px < pivot_px * 0.998:
                    sell_qty = avail_qty
                    exit_type = "EXIT_PIVOT_SUPPORT_LOSS"
                    sell_reason = (
                        f"📉 [변곡기준선 안착 후 지지 이탈] 현재가 {cur_px:,.0f}원 < 기준선*0.998({pivot_px * 0.998:,.1f}원, 기준선:{pivot_px:,.0f}원, {ret_pct:+.2f}%)"
                    )
                else:
                    wma_reason = self._check_wma60_reversal_exit(cc, cur_px, entry_px, holding_sec, max_profit_pct, df_120t=df_120t)
                    if wma_reason:
                        sell_qty = avail_qty
                        exit_type = "WMA60_REVERSAL_OR_DC"
                        sell_reason = f"📉 [안착 후 120틱 추세반전 청산] {wma_reason}"
            else:
                if pivot_state == "PIVOT_TESTING":
                    test_high = float(pos.get("pivot_test_high") or cur_px)
                    test_started = float(pos.get("pivot_test_started_at") or ts)
                    test_elapsed = max(0.0, ts - test_started)
                    pullback_fail = (cur_px < pivot_px) and (cur_px <= test_high * 0.995)
                    timeout_fail = (test_elapsed >= 60.0) and (cur_px <= pivot_px)
                    if pullback_fail:
                        dd_pct = ((cur_px - test_high) / test_high) * 100.0 if test_high > 0 else 0.0
                        sell_qty = avail_qty
                        exit_type = "EXIT_PIVOT_BREAKOUT_FAIL"
                        sell_reason = (
                            f"⚡ [변곡기준선 돌파 실패(고점 반락)] {cur_px:,.0f}원 < 기준선 {pivot_px:,.0f}원 "
                            f"(테스트고점 {test_high:,.0f}원 대비 {dd_pct:+.2f}%, {ret_pct:+.2f}%)"
                        )
                    elif timeout_fail:
                        sell_qty = avail_qty
                        exit_type = "EXIT_PIVOT_BREAKOUT_FAIL"
                        sell_reason = (
                            f"⏱️ [변곡기준선 돌파 실패(60초 미돌파)] {test_elapsed:.0f}s 경과 현재가 {cur_px:,.0f}원 <= 기준선 {pivot_px:,.0f}원 ({ret_pct:+.2f}%)"
                        )

                # 240초 타임컷은 변곡기준선 모드에서도 미안착 구간에 동일 유지
                if sell_qty == 0 and holding_sec >= self.time_cut_sec and ret_pct < self.time_cut_min_pct:
                    sell_qty = avail_qty
                    exit_type = "TIME_CUT_240S"
                    sell_reason = f"⏱️ [240초 타임컷] {holding_sec:.0f}s 경과 수익률 {ret_pct:+.2f}% < +{self.time_cut_min_pct:.1f}%"

        # 4) 폴백 모드 (target_pivot_line 미존재 시 기존 +1.5% 반분할 + +0.3% BEP / WMA60 유지)
        elif (not half_sold) and holding_sec >= self.time_cut_sec and ret_pct < self.time_cut_min_pct:
            sell_qty = avail_qty
            exit_type = "TIME_CUT_240S"
            sell_reason = f"⏱️ [240초 타임컷] {holding_sec:.0f}s 경과 수익률 {ret_pct:+.2f}% < +{self.time_cut_min_pct:.1f}%"

        elif (not half_sold) and ret_pct >= self.tp1_pct:
            if avail_qty >= 2:
                sell_qty = avail_qty // 2
                is_partial = True
                exit_type = "PARTIAL_TP_1_5PCT"
                sell_reason = f"💰 [+{self.tp1_pct:.1f}% 반분할 익절 50%] {sell_qty}주 @ {cur_px:,.0f}원 (+{ret_pct:.2f}%), BEP +{bep_floor:.1f}% 가동"
            else:
                sell_qty = avail_qty
                exit_type = "TAKE_PROFIT_1_5PCT_SINGLE"
                sell_reason = f"💰 [+{self.tp1_pct:.1f}% 소량 전량익절] {sell_qty}주 @ {cur_px:,.0f}원 (+{ret_pct:.2f}%)"

        elif half_sold:
            if bep_armed and ret_pct <= bep_floor:
                sell_qty = avail_qty
                exit_type = "TAKE_PROFIT_BEP_0_3PCT"
                sell_reason = f"🛡️ [본전 보호선 +{bep_floor:.1f}% 익절] 잔여 {sell_qty}주 @ {cur_px:,.0f}원 ({ret_pct:+.2f}%)"
            else:
                wma_reason = self._check_wma60_reversal_exit(cc, cur_px, entry_px, holding_sec, max_profit_pct, df_120t=df_120t)
                if wma_reason:
                    sell_qty = avail_qty
                    exit_type = "WMA60_REVERSAL_OR_DC"
                    sell_reason = f"📉 [120틱 추세반전 청산] {wma_reason}"

        if sell_qty <= 0 or not sell_reason:
            self._save_state()
            return None

        mode_tag = "[DRY-RUN]" if self.dry_run else "[LIVE]"
        if self.dry_run:
            ord_no = f"DRY_SCALP_SELL_{cc}_{now.strftime('%H%M%S')}"
            logger.info(f"💻 {mode_tag} [120틱 매도] {pos.get('name')}({cc}) {sell_qty}주 @ {cur_px:,.0f}원 ({ret_pct:+.2f}%) | {sell_reason}")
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

        with self._api_lock:
            ord_no = self.api.place_sell_order(cc, sell_qty, price=int(cur_px), order_type="03", exchange_override="KRX")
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
            "circuit_breaker_triggered": bool(self.state.get("circuit_breaker_triggered", False)),
        }

    # -----------------------------------------------------------------------
    # 메인 1사이클 / 장중 루프
    # -----------------------------------------------------------------------

    def run_cycle(self, now_dt: Optional[datetime] = None, now_ts: Optional[float] = None) -> Dict[str, Any]:
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())
        self._ensure_today_state(now)

        # 1) 보유 포지션 감시 및 청산 (WS 0B/0D 구독 누락 시 재구독 + 오버나잇 방지 15:15 포함)
        pos_now = self.state.get("position")
        if pos_now is not None:
            pc = normalize_code(pos_now.get("code", ""))
            if self.ws_client is not None and pc and not self._is_holding_ws_subscribed(pc):
                self._sync_ws_subscriptions()
            holdings = None
            if not self.dry_run and not is_rest_quiet_window(now):
                ok_h, fetched_h = self._fetch_verified_holdings()
                holdings = fetched_h if ok_h else None
            exit_res = self.evaluate_position_exit(now_dt=now, now_ts=ts, holdings=holdings)
            if exit_res and exit_res.get("pending"):
                return {"status": "PENDING_EXIT", "exit": exit_res}
            return {"status": "POSITION_EXITED" if exit_res else "HOLDING", "exit": exit_res}

        # 2) 서킷 브레이커 체크 (종료 직전 미체결 주문 일괄 취소 보장)
        if self.state.get("circuit_breaker_triggered"):
            self._cancel_unfilled_orders_on_breaker(reason=str(self.state.get("circuit_breaker_reason") or "CIRCUIT_BREAKER"))
            self.should_stop = True
            return {"status": "CIRCUIT_BREAKER", "reason": self.state.get("circuit_breaker_reason")}

        # 3) REST 휴지기 또는 매매 시간대(골든타임) 외 진입 금지 (단, 비휴지기 중엔 0B/0D 틱 녹화용 WS 구독 유지)
        if is_rest_quiet_window(now):
            return {"status": "REST_QUIET_WINDOW"}
        if not (self.entry_start_time <= now.time() <= self.entry_end_time):
            self._sync_ws_subscriptions()
            return {"status": "OUTSIDE_ENTRY_WINDOW"}

        # 4) 실시간 조건검색 편입 후보만 순회 평가 (메인 스레드에서 종목명/호가 가드/0B·0D·ka10003 지연 보강)
        with self._cond_lock:
            active_picks = [
                dict(info)
                for info in self.condition_picks.values()
                if info.get("active")
            ]

        excluded_daily5 = self.load_daily5_excluded_codes(now_dt=now)
        eligible_picks: List[Dict[str, Any]] = []
        for cand in active_picks:
            cc = cand["code"]
            if cc in MARKET_INDEX_PROXY_SET or cc in excluded_daily5:
                with self._cond_lock:
                    if cc in self.condition_picks:
                        self.condition_picks[cc]["active"] = False
                continue

            nm = str(cand.get("name") or cc)
            if nm == cc:
                nm = self._resolve_stock_name(cc)
                with self._cond_lock:
                    if cc in self.condition_picks:
                        self.condition_picks[cc]["name"] = nm
            is_bad, _ = is_excluded_instrument(cc, nm)
            if is_bad:
                with self._cond_lock:
                    if cc in self.condition_picks:
                        self.condition_picks[cc]["active"] = False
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
                if live_px < self.min_price or calc_tick_pct(live_px) > self.max_tick_pct:
                    with self._cond_lock:
                        if cc in self.condition_picks:
                            self.condition_picks[cc]["active"] = False
                    continue

            self._seed_ka10003_if_needed(cc, now_dt=now)
            eligible_picks.append({**cand, "name": nm, "live_px": live_px})

        self._sync_ws_subscriptions()

        # 가속도·최근성 상위 순으로 우선 검사
        eligible_picks.sort(
            key=lambda x: (
                float(self.accel_engine.rankings.get(x["code"], 0.0) or 0.0),
                float(x.get("last_seen", 0.0) or 0.0),
            ),
            reverse=True,
        )

        for cand in eligible_picks:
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
            )
            if sig.get("should_buy"):
                entered = self._enter_position(sig, now_dt=now, now_ts=ts)
                if entered:
                    return {"status": "ENTERED", "position": entered, "signal": sig}

        return {"status": "SCANNING", "condition_picks": len(eligible_picks)}

    def run_loop(self, interval_sec: float = 1.0, once: bool = False) -> None:
        logger.info(
            f"⚡ [120틱 단타 봇 시작] 모드:{'DRY-RUN(모의)' if self.dry_run else 'LIVE(실전)'} | "
            f"조건검색:[{self.condition_name}] | 예산상한:{self.budget_cap:,.0f}원(또는 가용현금 20%) | "
            f"진입:{self.entry_start_time.strftime('%H:%M')}~{self.entry_end_time.strftime('%H:%M')} | 강제청산:15:15"
        )
        if not once and self.enable_ws:
            self._start_ws_daemon()

        try:
            if once:
                self.run_cycle()
                return
            while not self.should_stop:
                t0 = time.time()
                now = datetime.now()
                if now.time() >= dtime(15, 25, 0) and self.state.get("position") is None:
                    logger.info("🏁 장 마감(15:25) & 포지션 없음 ➔ 120틱 단타 봇을 종료합니다.")
                    break
                try:
                    self.run_cycle(now_dt=now, now_ts=t0)
                except Exception as exc:
                    logger.error(f"120틱 루프 예외: {exc}", exc_info=True)
                time.sleep(max(0.2, float(interval_sec) - (time.time() - t0)))
        except KeyboardInterrupt:
            logger.info("🛑 사용자 요청으로 120틱 단타 봇을 종료합니다.")
        finally:
            self._stop_ws_daemon()


def main() -> None:
    try:
        os.chdir(PROJECT_ROOT)
    except OSError:
        pass
    configure_scalp_logger()

    parser = argparse.ArgumentParser(description="조건검색 기반 120틱 단타 봇 (daily_5lines_bot 병행 전용)")
    parser.add_argument("--dry-run", action="store_true", help="모의 검증 모드(기본값, 실주문 미발송)")
    parser.add_argument("--live", action="store_true", help="실전 주문 활성화 (--dry-run 미지정 시에만 적용)")
    parser.add_argument("--condition-name", type=str, default=DEFAULT_CONDITION_NAME, help="키움 실시간 조건검색식 이름(쉼표 구분 다중 지정 가능)")
    parser.add_argument("--entry-start", type=str, default="09:03", help="신규 진입 시작 시각(HH:MM, 기본 09:03)")
    parser.add_argument("--entry-end", type=str, default="10:30", help="신규 진입 종료 시각(HH:MM, 기본 10:30)")
    parser.add_argument("--budget-cap", type=float, default=1_000_000.0, help="1슬롯 단타 최대 예산(원, 기본 1,000,000)")
    parser.add_argument("--min-rvp-60s", type=float, default=120.0, help="최소 RVP 60초 기준(%%, 기본 120.0)")
    parser.add_argument("--min-accel", type=int, default=MIN_TICK_COUNT_3S, help="최소 3초 체결 가속도(건, 기본 30)")
    parser.add_argument("--no-ws", action="store_true", help="웹소켓 비활성화(테스트/점검용)")
    parser.add_argument(
        "--disable-market-filter",
        action="store_true",
        help="시장 지수 프록시(122630/233740) 진입 차단 필터 비활성화 (기본값 False: 필터 활성화)",
    )
    parser.add_argument("--max-vwap-disp-pct", type=float, default=2.5, help="VWAP 대비 최대 허용 이격(%%, 기본 2.5)")
    parser.add_argument("--max-ma60-disp-pct", type=float, default=2.0, help="120틱 WMA60 대비 최대 허용 이격(%%, 기본 2.0)")
    parser.add_argument("--max-5m-surge-pct", type=float, default=5.0, help="최근 5분 저점 대비 최대 급등폭(%%, 기본 5.0)")
    parser.add_argument("--max-sma60-disp", type=float, default=2.0, help="120틱 단순60(주황) 대비 최대 허용 이격(%%, 기본 2.0)")
    parser.add_argument("--max-tema-spread", type=float, default=1.5, help="120틱 TEMA60-TEMA120 최대 허용 이격(%%, 기본 1.5)")
    parser.add_argument("--no-require-tema60-rising", action="store_true", help="TEMA60 우상향 유지 필수 조건 해제")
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
            min_rvp_60s=args.min_rvp_60s,
            min_accel_3s=args.min_accel,
            entry_start_time=args.entry_start,
            entry_end_time=args.entry_end,
            condition_name=args.condition_name,
            enable_ws=not args.no_ws,
            enable_market_filter=not args.disable_market_filter,
            max_vwap_disp_pct=args.max_vwap_disp_pct,
            max_ma60_disp_pct=args.max_ma60_disp_pct,
            max_5m_surge_pct=args.max_5m_surge_pct,
            max_sma60_disp=args.max_sma60_disp,
            max_tema_spread=args.max_tema_spread,
            require_tema60_rising=not args.no_require_tema60_rising,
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
