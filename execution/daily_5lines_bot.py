"""
daily_5lines_bot.py - 전략 5 (3B 눌림목 반분할 50% + 4B 금요일 모멘텀 Top3 50%) 실전 일봉 스윙 봇
====================================================================================================
[1. 계좌·슬롯 논리 분리 구조] (execution/daily_5lines_state.json)
  * Bucket A (50%, 최대 3슬롯, 슬롯당 16.5%): 전략 3B
    - Breadth >= 50%, 일봉 SMA5>20>60 정배열 + 20일 내 일봉 급등관문선 돌파
      + 당일 저가 일봉 기준선/세력선 ±2% 터치 후 양봉 마감
    - 장중 +8.0% 도달 시 50% 반분할 익절 -> 본전보호(+1.0%) 작동 -> 종가 20SMA 이탈 시 익일 시가 청산 / -7.0% 하드손절
  * Bucket B (50%, 최대 3슬롯, 슬롯당 16.5%): 전략 4B
    - Breadth >= 50%, 매주 금요일 종가 기준 일봉 기준선·세력선 위 최근 20일 수익률 Top3 로테이션
    - 금요일 교체 탈락 / 종가 20일 SMA 이탈 시 익일 시가 청산 / -8.0% 하드손절
  * 두 버킷 간 동일 종목 중복 매수 방지 및 기존 계좌 마커(1주) 매도 수량 제외·보존

[2. 실행 모드 3단계]
  - --mode plan           (장후 15:40): 100종목 일봉 + Breadth 계산 -> daily_5lines_plan.json 저장
                          선정된 소수 후보 종목만 ka10059(순매수) + news_agent + multi_agent_trader 평가
                          (Shadow 기본 기록, --enable-ai-veto 옵션 시 악재/이탈 Veto 제외)
  - --mode open-exec      (익일 09:00:30): daily_5lines_plan.json 기반 예정 매도 우선 체결 후 신규 매수 체결
  - --mode intraday-guard (장중 실시간): 3B(+8% 반분할, 분할후 +1% 본전보호, -7% 손절) / 4B(-8% 손절) 실시간 감시
  - 안전 기본값: --dry-run (실주문 미발송) / --live 명시 시에만 실주문 발송
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, time as dtime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")
MOVING_AVERAGE_TRAID = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")

for _p in (PROJECT_ROOT, CURRENT_DIR, MOVING_AVERAGE_TRAID, REAL_TRADING_PATH):
    if os.path.exists(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

from execution.backtest_daily_5lines import precompute_daily_strategy_table  # noqa: E402
from execution.backtest_swing_60m_100 import load_selected_100_universe  # noqa: E402

try:
    from execution.multi_agent_trader import (  # noqa: E402
        AsyncAgentClient,
        build_sector_peers_summary,
        build_stock_market_snapshot,
        evaluate_single_stock,
    )
    HAS_MULTI_AGENT = True
except Exception as _ma_err:
    AsyncAgentClient = None
    build_sector_peers_summary = None
    build_stock_market_snapshot = None
    evaluate_single_stock = None
    HAS_MULTI_AGENT = False
    _MA_ERR = _ma_err

try:
    from news_agent import RealtimeNewsAgent  # noqa: E402
    HAS_NEWS_AGENT = True
except Exception:
    try:
        from MovingAveragelineTraid.execution.news_agent import RealtimeNewsAgent  # noqa: E402
        HAS_NEWS_AGENT = True
    except Exception:
        RealtimeNewsAgent = None
        HAS_NEWS_AGENT = False

_real_cfg_path = os.path.join(REAL_TRADING_PATH, "config.py")
if os.path.exists(_real_cfg_path) and "config" not in sys.modules:
    _real_spec = importlib.util.spec_from_file_location("config", _real_cfg_path)
    _real_cfg_mod = importlib.util.module_from_spec(_real_spec)
    sys.modules["config"] = _real_cfg_mod
    _real_spec.loader.exec_module(_real_cfg_mod)

try:
    from real_api_adapter import RealAPIAdapter  # noqa: E402
    HAS_REAL_API = True
except Exception as _api_err:
    RealAPIAdapter = None
    HAS_REAL_API = False
    _API_ERR = _api_err

DEFAULT_STATE_PATH = os.path.join(CURRENT_DIR, "daily_5lines_state.json")
DEFAULT_PLAN_PATH = os.path.join(CURRENT_DIR, "daily_5lines_plan.json")
DEFAULT_UNIVERSE_PATH = os.path.join(CURRENT_DIR, "daily_5lines_universe.json")
CACHE_DIR = os.path.join(PROJECT_ROOT, ".tmp", "backtest_100_cache")
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
BOT_LOG_PATH = os.path.join(LOG_DIR, f"daily_5lines_bot_{datetime.now().strftime('%Y%m%d')}.log")

KOSPI_INDEX_PROXY_CODE = "069500"
KOSDAQ_INDEX_PROXY_CODE = "229200"
MARKET_INDEX_PROXY_CODES = frozenset({KOSPI_INDEX_PROXY_CODE, KOSDAQ_INDEX_PROXY_CODE})
DEFAULT_BELOW_MA20_SCALE = 0.5
DEFAULT_MARKET_CRASH_PCT = -1.5
MARKET_QUOTE_CACHE_TTL_SEC = 60.0


def _parse_clean_float(val: Any, abs_val: bool = False) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).replace(",", "").strip()
    if not s:
        return None
    try:
        v = float(s)
        if not np.isfinite(v):
            return None
        return abs(v) if abs_val else v
    except Exception:
        return None


def _normalize_ymd_str(val: Any) -> str:
    digits = "".join(ch for ch in str(val or "") if ch.isdigit())
    return digits[:8] if len(digits) >= 8 else ""


class DailyMarketIndexFilter:
    """
    웹소켓 없이 REST API만 사용하는 일봉 봇 신규 매수 전용 거시 지수 필터.
    - KOSPI -> 069500 (KODEX 200), KOSDAQ/미확인 -> 229200 (KODEX 코스닥150)
    - 일봉 MA20: 당일 1회 캐시 (직전 완성 일봉 기준)
    - 장중 현재가·시초가·전일종가: 60초 TTL 캐시
    - 기존 보유 포지션 매도/청산/손절은 절대 차단하지 않음
    """

    def __init__(
        self,
        api: Any,
        api_lock: threading.RLock,
        market_map: Optional[Dict[str, str]] = None,
        enabled: bool = True,
        below_ma20_scale: float = DEFAULT_BELOW_MA20_SCALE,
        crash_pct: float = DEFAULT_MARKET_CRASH_PCT,
        quote_ttl_sec: float = MARKET_QUOTE_CACHE_TTL_SEC,
        clock_fn: Optional[Any] = None,
    ) -> None:
        self.api = api
        self._api_lock = api_lock
        self._market_map: Dict[str, str] = dict(market_map or {})
        self.enabled = bool(enabled)
        self.below_ma20_scale = max(0.0, float(below_ma20_scale))
        self.crash_pct = float(crash_pct)
        self.quote_ttl_sec = max(1.0, float(quote_ttl_sec))
        self._clock_fn = clock_fn or time.monotonic

        # 일봉 MA20 당일 1회 캐시: proxy_code -> {"date": ymd, "ma20": float, "last_close": float, ...}
        self._ma20_cache: Dict[str, Dict[str, Any]] = {}
        # 실패/데이터 부족 시 동일 사이클 중복 조회 방지용 60초 백오프 캐시
        self._ma20_fail_cache: Dict[str, float] = {}
        # 장중 시세 60초 TTL 캐시: proxy_code -> {"date": ymd, "fetched_at": mono_ts, ...}
        self._quote_cache: Dict[str, Dict[str, Any]] = {}
        # 종목 -> 시장 타입 캐시
        self._stock_market_cache: Dict[str, str] = {}

    def resolve_market(self, stock_code: str, stock_item: Optional[Dict[str, Any]] = None) -> str:
        cc = normalize_code(stock_code)
        candidates = []
        if isinstance(stock_item, dict):
            candidates.append(stock_item.get("market"))
        if cc in self._market_map:
            candidates.append(self._market_map[cc])
        if cc in self._stock_market_cache:
            candidates.append(self._stock_market_cache[cc])
        api_markets = getattr(self.api, "markets", None)
        if isinstance(api_markets, dict) and cc in api_markets:
            candidates.append(api_markets[cc])

        for raw_m in candidates:
            m_up = str(raw_m or "").strip().upper()
            if not m_up:
                continue
            if "KOSPI" in m_up or "코스피" in m_up or "거래소" in m_up:
                self._stock_market_cache[cc] = "KOSPI"
                return "KOSPI"
            if "KOSDAQ" in m_up or "코스닥" in m_up:
                self._stock_market_cache[cc] = "KOSDAQ"
                return "KOSDAQ"

        if hasattr(self.api, "get_stock_market_type"):
            try:
                with self._api_lock:
                    raw_remote = self.api.get_stock_market_type(cc)
                m_up = str(raw_remote or "").strip().upper()
                resolved = "KOSPI" if ("KOSPI" in m_up or "코스피" in m_up or "거래소" in m_up) else "KOSDAQ"
                self._stock_market_cache[cc] = resolved
                return resolved
            except Exception as exc:
                logger.debug(f"[{cc}] 소속 시장 REST 조회 실패(코스닥 기본 폴백): {exc}")

        self._stock_market_cache[cc] = "KOSDAQ"
        return "KOSDAQ"

    @staticmethod
    def proxy_for_market(market: str) -> str:
        m_up = str(market or "").strip().upper()
        if "KOSPI" in m_up or "코스피" in m_up or "거래소" in m_up:
            return KOSPI_INDEX_PROXY_CODE
        return KOSDAQ_INDEX_PROXY_CODE

    def _fetch_proxy_daily_df(self, proxy_code: str) -> pd.DataFrame:
        df = pd.DataFrame()
        try:
            with self._api_lock:
                if hasattr(self.api, "get_daily_candles"):
                    res = self.api.get_daily_candles(proxy_code)
                    if isinstance(res, pd.DataFrame):
                        df = res.copy()
                    elif isinstance(res, list) and res:
                        df = pd.DataFrame(res)
        except Exception as exc:
            logger.warning(f"⚠️ [거시 지수 필터] {proxy_code} 일봉 REST 조회 실패(안전 폴백): {exc}")
            return pd.DataFrame()

        if df is None or df.empty:
            return pd.DataFrame()

        df = df.copy()
        df.columns = [str(c).lower() for c in df.columns]
        if "date" not in df.columns and isinstance(df.index, pd.DatetimeIndex):
            df["date"] = df.index.strftime("%Y%m%d")
        if "close" not in df.columns:
            return pd.DataFrame()

        df["_close_num"] = pd.to_numeric(df["close"], errors="coerce")
        df = df[df["_close_num"].notna() & (df["_close_num"] > 0)].copy()
        if df.empty:
            return pd.DataFrame()
        df["_close_num"] = df["_close_num"].abs()

        if "open" in df.columns:
            df["_open_num"] = pd.to_numeric(df["open"], errors="coerce").abs().fillna(0.0)
        else:
            df["_open_num"] = 0.0

        if "date" in df.columns:
            df["_norm_date"] = df["date"].map(_normalize_ymd_str)
            if (df["_norm_date"].str.len() == 8).all():
                df = df.sort_values("_norm_date", kind="stable").reset_index(drop=True)
        else:
            df["_norm_date"] = ""
        return df

    def _get_daily_ma20(self, proxy_code: str, now: datetime) -> Dict[str, Any]:
        today_s = now.strftime("%Y%m%d")
        cached = self._ma20_cache.get(proxy_code)
        if cached and cached.get("date") == today_s:
            return cached

        mono_now = float(self._clock_fn())
        fail_ts = self._ma20_fail_cache.get(proxy_code)
        if fail_ts is not None and (mono_now - fail_ts) < self.quote_ttl_sec:
            return {"ok": False, "date": today_s, "last_close": 0.0, "ma20": 0.0, "today_open": 0.0}

        df = self._fetch_proxy_daily_df(proxy_code)
        if df.empty:
            self._ma20_fail_cache[proxy_code] = mono_now
            logger.warning(f"⚠️ [거시 지수 필터] {proxy_code} 일봉 데이터 없음(안전 폴백 · 정상 매수 유지)")
            return {"ok": False, "date": today_s, "last_close": 0.0, "ma20": 0.0, "today_open": 0.0}

        has_dates = bool((df["_norm_date"].str.len() == 8).all())
        today_open = 0.0
        if has_dates:
            today_rows = df[df["_norm_date"] == today_s]
            if not today_rows.empty:
                open_val = float(today_rows["_open_num"].iloc[-1] or 0.0)
                if open_val > 0:
                    today_open = open_val
            if now.time() < dtime(15, 30):
                completed = df[df["_norm_date"] < today_s]
            else:
                completed = df[df["_norm_date"] <= today_s]
        else:
            completed = df

        prev_close_fallback = float(completed["_close_num"].iloc[-1]) if not completed.empty else 0.0
        if len(completed) < 20:
            self._ma20_fail_cache[proxy_code] = mono_now
            logger.warning(
                f"⚠️ [거시 지수 필터] {proxy_code} 완성 일봉 부족({len(completed)}/20봉, 안전 폴백 · 정상 매수 유지)"
            )
            return {
                "ok": False,
                "date": today_s,
                "last_close": prev_close_fallback,
                "ma20": 0.0,
                "today_open": today_open,
            }

        last_close = float(completed["_close_num"].iloc[-1])
        ma20 = float(completed["_close_num"].tail(20).mean())
        last_date = str(completed["_norm_date"].iloc[-1] or "")
        info = {
            "ok": bool(last_close > 0 and ma20 > 0),
            "date": today_s,
            "last_date": last_date,
            "last_close": last_close,
            "ma20": ma20,
            "below_ma20": bool(last_close < ma20),
            "today_open": today_open,
        }
        if info["ok"]:
            self._ma20_cache[proxy_code] = info
            self._ma20_fail_cache.pop(proxy_code, None)
        else:
            self._ma20_fail_cache[proxy_code] = mono_now
            logger.warning(f"⚠️ [거시 지수 필터] {proxy_code} MA20 산출 무효(안전 폴백)")
        return info

    def _get_intraday_quote(
        self,
        proxy_code: str,
        prev_close_hint: float,
        today_open_hint: float,
        now: datetime,
    ) -> Dict[str, Any]:
        today_s = now.strftime("%Y%m%d")
        mono_now = float(self._clock_fn())
        cached = self._quote_cache.get(proxy_code)
        if (
            cached
            and cached.get("date") == today_s
            and (mono_now - float(cached.get("fetched_at", -1e9))) < self.quote_ttl_sec
        ):
            return cached

        cur_prc = 0.0
        open_prc = float(today_open_hint or 0.0)
        prev_close = float(prev_close_hint or 0.0)
        flu_rt: Optional[float] = None

        try:
            real_client = getattr(self.api, "real_client", None)
            stock_info_api = getattr(real_client, "stock_info_api", None) if real_client is not None else None
            ka10001 = getattr(stock_info_api, "basic_stock_information_request_ka10001", None) if stock_info_api is not None else None

            if callable(ka10001):
                with self._api_lock:
                    res = ka10001(stock_code=proxy_code)
                if isinstance(res, dict):
                    rc = res.get("return_code", 0)
                    if rc in (0, "0", None):
                        cp = _parse_clean_float(res.get("cur_prc"), abs_val=True)
                        op = _parse_clean_float(res.get("open_pric"), abs_val=True)
                        bp = _parse_clean_float(res.get("base_pric"), abs_val=True)
                        fr = _parse_clean_float(res.get("flu_rt"), abs_val=False)
                        if cp and cp > 0:
                            cur_prc = cp
                        if op and op > 0:
                            open_prc = op
                        if bp and bp > 0:
                            prev_close = bp
                        if fr is not None:
                            flu_rt = fr
            elif hasattr(self.api, "get_current_price"):
                with self._api_lock:
                    raw_px = self.api.get_current_price(proxy_code)
                if isinstance(raw_px, dict):
                    cp = _parse_clean_float(raw_px.get("current_price") or raw_px.get("cur_prc"), abs_val=True)
                    op = _parse_clean_float(raw_px.get("open_price") or raw_px.get("open_pric"), abs_val=True)
                    pc = _parse_clean_float(raw_px.get("prev_close") or raw_px.get("base_pric"), abs_val=True)
                    fr = _parse_clean_float(raw_px.get("flu_rt"), abs_val=False)
                    if cp and cp > 0:
                        cur_prc = cp
                    if op and op > 0:
                        open_prc = op
                    if pc and pc > 0:
                        prev_close = pc
                    if fr is not None:
                        flu_rt = fr
                else:
                    cp = _parse_clean_float(raw_px, abs_val=True)
                    if cp and cp > 0:
                        cur_prc = cp

            if open_prc <= 0:
                api_opens = getattr(self.api, "open_prices", None)
                if isinstance(api_opens, dict) and proxy_code in api_opens:
                    op = _parse_clean_float(api_opens.get(proxy_code), abs_val=True)
                    if op and op > 0:
                        open_prc = op

            if prev_close <= 0 and cur_prc > 0 and flu_rt is not None and (1.0 + flu_rt / 100.0) > 1e-6:
                prev_close = cur_prc / (1.0 + flu_rt / 100.0)
        except Exception as exc:
            logger.warning(f"⚠️ [거시 지수 필터] {proxy_code} 장중 시세 REST 조회 실패(안전 폴백): {exc}")
            quote = {
                "ok": False,
                "date": today_s,
                "fetched_at": mono_now,
                "current_price": 0.0,
                "open_price": open_prc,
                "prev_close": prev_close,
                "pct_vs_prev": None,
                "pct_vs_open": None,
            }
            self._quote_cache[proxy_code] = quote
            return quote

        if cur_prc <= 0:
            logger.warning(f"⚠️ [거시 지수 필터] {proxy_code} 현재가 미수신(안전 폴백 · 정상 매수 유지)")
            quote = {
                "ok": False,
                "date": today_s,
                "fetched_at": mono_now,
                "current_price": 0.0,
                "open_price": open_prc,
                "prev_close": prev_close,
                "pct_vs_prev": None,
                "pct_vs_open": None,
            }
            self._quote_cache[proxy_code] = quote
            return quote

        pct_vs_prev: Optional[float] = None
        if prev_close > 0:
            pct_vs_prev = ((cur_prc - prev_close) / prev_close) * 100.0
        elif flu_rt is not None:
            pct_vs_prev = flu_rt

        pct_vs_open: Optional[float] = None
        if open_prc > 0:
            pct_vs_open = ((cur_prc - open_prc) / open_prc) * 100.0

        quote_ok = (pct_vs_prev is not None) or (pct_vs_open is not None)
        if not quote_ok:
            logger.warning(f"⚠️ [거시 지수 필터] {proxy_code} 전일종가·시초가 부족(안전 폴백 · 정상 매수 유지)")

        quote = {
            "ok": quote_ok,
            "date": today_s,
            "fetched_at": mono_now,
            "current_price": cur_prc,
            "open_price": open_prc,
            "prev_close": prev_close,
            "pct_vs_prev": pct_vs_prev,
            "pct_vs_open": pct_vs_open,
        }
        self._quote_cache[proxy_code] = quote
        return quote

    def evaluate_buy(
        self,
        stock_code: str,
        stock_item: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """신규 매수 직전 시장 지수 2중 필터 평가. 매도/청산에는 호출하지 않음."""
        if not self.enabled:
            return {
                "allowed": True,
                "scale": 1.0,
                "reason": "DISABLED",
                "market": "",
                "proxy_code": "",
            }

        cur_now = now or datetime.now()
        market = self.resolve_market(stock_code, stock_item=stock_item)
        proxy_code = self.proxy_for_market(market)

        ma20_info = self._get_daily_ma20(proxy_code, cur_now)
        quote = self._get_intraday_quote(
            proxy_code,
            prev_close_hint=float(ma20_info.get("last_close", 0.0) or 0.0),
            today_open_hint=float(ma20_info.get("today_open", 0.0) or 0.0),
            now=cur_now,
        )

        pct_vs_prev = quote.get("pct_vs_prev")
        pct_vs_open = quote.get("pct_vs_open")
        crash_reasons = []
        crash_limit = self.crash_pct + 1e-9
        if pct_vs_prev is not None and float(pct_vs_prev) <= crash_limit:
            crash_reasons.append(f"전일대비 {float(pct_vs_prev):+.2f}%<={self.crash_pct:+.2f}%")
        if pct_vs_open is not None and float(pct_vs_open) <= crash_limit:
            crash_reasons.append(f"시가대비 {float(pct_vs_open):+.2f}%<={self.crash_pct:+.2f}%")

        if crash_reasons:
            detail = ", ".join(crash_reasons)
            logger.warning(
                f"⛔ DAILY_MARKET_INDEX_BLOCK [{stock_code}] ({market}->{proxy_code}) "
                f"당일 폭락장 신규 매수 차단: {detail}"
            )
            return {
                "allowed": False,
                "scale": 0.0,
                "reason": "DAILY_MARKET_INDEX_BLOCK",
                "market": market,
                "proxy_code": proxy_code,
                "detail": detail,
                "pct_vs_prev": pct_vs_prev,
                "pct_vs_open": pct_vs_open,
            }

        if bool(ma20_info.get("ok", False)) and bool(ma20_info.get("below_ma20", False)):
            scale = self.below_ma20_scale
            last_close = float(ma20_info.get("last_close", 0.0) or 0.0)
            ma20_val = float(ma20_info.get("ma20", 0.0) or 0.0)
            if scale <= 0.0:
                logger.warning(
                    f"⛔ DAILY_MARKET_MA20_SCALE [{stock_code}] ({market}->{proxy_code}) "
                    f"직전종가({last_close:,.0f}) < 일봉MA20({ma20_val:,.0f}) ➔ 비중배수 0.00 (전액 차단)"
                )
                return {
                    "allowed": False,
                    "scale": 0.0,
                    "reason": "DAILY_MARKET_MA20_SCALE",
                    "market": market,
                    "proxy_code": proxy_code,
                    "last_close": last_close,
                    "ma20": ma20_val,
                }
            logger.warning(
                f"📉 DAILY_MARKET_MA20_SCALE [{stock_code}] ({market}->{proxy_code}) "
                f"직전종가({last_close:,.0f}) < 일봉MA20({ma20_val:,.0f}) ➔ 신규 매수 예산 {scale * 100:.0f}%로 축소"
            )
            return {
                "allowed": True,
                "scale": scale,
                "reason": "DAILY_MARKET_MA20_SCALE",
                "market": market,
                "proxy_code": proxy_code,
                "last_close": last_close,
                "ma20": ma20_val,
            }

        return {
            "allowed": True,
            "scale": 1.0,
            "reason": "OK" if (ma20_info.get("ok") or quote.get("ok")) else "FALLBACK",
            "market": market,
            "proxy_code": proxy_code,
        }

logger = logging.getLogger("Daily5LinesBot")


def configure_daily_logger() -> None:
    """일봉 5대선 봇 로거 설정."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s")
    if not any(
        isinstance(h, logging.FileHandler)
        and os.path.abspath(getattr(h, "baseFilename", "")) == os.path.abspath(BOT_LOG_PATH)
        for h in root.handlers
    ):
        fh = logging.FileHandler(BOT_LOG_PATH, encoding="utf-8")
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


def normalize_code(code: Any) -> str:
    """종목코드 6자리 표준화."""
    clean = str(code or "").replace("_AL", "").replace("_NX", "").strip().upper()
    if clean.startswith("A") and len(clean) == 7:
        clean = clean[1:]
    if clean.isdigit() and len(clean) < 6:
        clean = clean.zfill(6)
    return clean


def round_krx_tick(price: float) -> int:
    """KRX 호가 단위 내림 정규화."""
    px = float(price or 0.0)
    if px <= 0:
        return 0
    if px < 2000:
        tick = 1
    elif px < 5000:
        tick = 5
    elif px < 20000:
        tick = 10
    elif px < 50000:
        tick = 50
    elif px < 200000:
        tick = 100
    elif px < 500000:
        tick = 500
    else:
        tick = 1000
    return int((int(px) // tick) * tick)


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def load_daily_5lines_universe(universe_path: str = DEFAULT_UNIVERSE_PATH) -> Tuple[List[Dict[str, str]], str]:
    """
    일봉 5대선 봇 종목 풀을 최우선(daily_5lines_universe.json)으로 로드하고,
    없거나 유효하지 않으면 기존 Traiding.csv(load_selected_100_universe)로 폴백합니다.
    """
    if universe_path and os.path.exists(universe_path):
        try:
            with open(universe_path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            updated_at = str(data.get("updated_at") or "") if isinstance(data, dict) else ""
            raw_rows = data.get("stocks", data.get("universe", [])) if isinstance(data, dict) else data
            items: List[Dict[str, str]] = []
            seen: set[str] = set()
            if isinstance(raw_rows, list):
                for row in raw_rows:
                    if not isinstance(row, dict):
                        continue
                    cc = normalize_code(row.get("code", ""))
                    if not cc or cc in seen or cc in MARKET_INDEX_PROXY_CODES:
                        continue
                    seen.add(cc)
                    items.append({
                        "code": cc,
                        "name": str(row.get("name") or cc).strip(),
                        "market": str(row.get("market") or "").strip().upper(),
                        "inds_cd": str(row.get("inds_cd") or "").strip(),
                        "inds_nm": str(row.get("inds_nm") or "").strip(),
                        "updated_at": str(row.get("updated_at") or updated_at),
                    })
            if items:
                logger.info(f"📌 일봉 5대선 유니버스 로드: {len(items)}종목 ({universe_path}, updated={updated_at or 'N/A'})")
                return items, "daily_5lines_universe.json"
            logger.warning(f"⚠️ {universe_path} 내 유효 종목이 비어 있어 Traiding.csv로 폴백합니다.")
        except Exception as exc:
            logger.warning(f"⚠️ {universe_path} 로드 실패({exc}) -> Traiding.csv로 폴백합니다.")
    else:
        logger.info(f"ℹ️ {universe_path} 없음 -> 기존 Traiding.csv 폴백 로드")

    fallback_items = [
        {"code": normalize_code(u["code"]), "name": str(u.get("name") or u["code"])}
        for u in load_selected_100_universe()
        if normalize_code(u.get("code", "")) and normalize_code(u.get("code", "")) not in MARKET_INDEX_PROXY_CODES
    ]
    return fallback_items, "Traiding.csv"


class Daily5LinesBot:
    """
    전략 5 (Bucket A: 3B 눌림목 반분할 50% + Bucket B: 4B 주간 모멘텀 Top3 50%) 전용 봇.
    """

    def __init__(
        self,
        dry_run: bool = True,
        enable_ai_veto: bool = False,
        ai_live: bool = False,
        breadth_min_pct: float = 50.0,
        api: Optional[Any] = None,
        universe: Optional[List[Dict[str, str]]] = None,
        universe_path: str = DEFAULT_UNIVERSE_PATH,
        state_path: str = DEFAULT_STATE_PATH,
        plan_path: str = DEFAULT_PLAN_PATH,
        news_agent: Optional[Any] = None,
        ai_client: Optional[Any] = None,
        use_cache_fallback: bool = False,
        rate_limit_sec: float = 0.25,
        enable_market_filter: bool = True,
        below_ma20_scale: float = DEFAULT_BELOW_MA20_SCALE,
        market_crash_pct: float = DEFAULT_MARKET_CRASH_PCT,
        stage1_dir: Optional[str] = None,
        enable_layer1_bonus: bool = True,
    ) -> None:
        if (not HAS_REAL_API) and api is None:
            raise RuntimeError(f"RealAPIAdapter 로드 실패: {_API_ERR}")

        self.dry_run = bool(dry_run)
        self.enable_ai_veto = bool(enable_ai_veto)
        self.ai_live = bool(ai_live)
        self.breadth_min_pct = float(breadth_min_pct)
        self.api = api if api is not None else RealAPIAdapter()
        self.universe_path = universe_path
        self.state_path = state_path
        self.plan_path = plan_path
        self.use_cache_fallback = bool(use_cache_fallback)
        self.rate_limit_sec = max(0.0, float(rate_limit_sec)) if api is None else 0.0
        self._api_lock = threading.RLock()
        self.enable_market_filter = bool(enable_market_filter)
        self.below_ma20_scale = max(0.0, float(below_ma20_scale))
        self.market_crash_pct = float(market_crash_pct)
        self.stage1_dir = stage1_dir or os.path.join(PROJECT_ROOT, ".tmp")
        self.enable_layer1_bonus = bool(enable_layer1_bonus)

        if universe is not None:
            self.universe = [
                {
                    "code": normalize_code(u["code"]),
                    "name": str(u.get("name") or u["code"]),
                    "market": str(u.get("market") or "").strip().upper(),
                    "inds_cd": str(u.get("inds_cd") or "").strip(),
                    "inds_nm": str(u.get("inds_nm") or "").strip(),
                }
                for u in universe
                if normalize_code(u.get("code", "")) and normalize_code(u.get("code", "")) not in MARKET_INDEX_PROXY_CODES
            ]
            self.universe_source = "custom"
        else:
            self.universe, self.universe_source = load_daily_5lines_universe(universe_path=universe_path)
        self._name_map: Dict[str, str] = {u["code"]: u["name"] for u in self.universe}
        self._market_map: Dict[str, str] = {
            u["code"]: str(u.get("market") or "").strip().upper()
            for u in self.universe
            if u.get("market")
        }
        self._sector_map: Dict[str, Dict[str, str]] = {
            u["code"]: {
                "inds_cd": str(u.get("inds_cd") or "").strip(),
                "inds_nm": str(u.get("inds_nm") or "").strip(),
            }
            for u in self.universe
            if u.get("inds_cd") or u.get("inds_nm")
        }
        self.market_index_filter = DailyMarketIndexFilter(
            api=self.api,
            api_lock=self._api_lock,
            market_map=self._market_map,
            enabled=self.enable_market_filter,
            below_ma20_scale=self.below_ma20_scale,
            crash_pct=self.market_crash_pct,
        )

        self.news_agent = (
            news_agent
            if news_agent is not None
            else (RealtimeNewsAgent(init_ai=False) if HAS_NEWS_AGENT else None)
        )
        if ai_client is not None:
            self.ai_client = ai_client
        elif HAS_MULTI_AGENT and AsyncAgentClient is not None:
            self.ai_client = AsyncAgentClient(live=self.ai_live, auto_fallback_local=True)
        else:
            self.ai_client = None

        self.state = self._load_state()

    # -----------------------------------------------------------------------
    # 영속 상태 관리 (Bucket A / Bucket B 50:50 논리 분리)
    # -----------------------------------------------------------------------

    @staticmethod
    def _default_state() -> Dict[str, Any]:
        return {
            "bucket_a": {
                "strategy": "3B",
                "allocated_pct": 50.0,
                "max_slots": 3,
                "slot_pct": 16.5,
                "positions": [],
            },
            "bucket_b": {
                "strategy": "4B",
                "allocated_pct": 50.0,
                "max_slots": 3,
                "slot_pct": 16.5,
                "positions": [],
            },
            "sold_today": [],
            "sold_today_date": "",
            "last_plan_date": "",
            "last_open_exec_date": "",
            "trade_history": [],
        }

    def _load_state(self) -> Dict[str, Any]:
        base = self._default_state()
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as fp:
                    loaded = json.load(fp)
                if isinstance(loaded, dict):
                    for key in ("bucket_a", "bucket_b"):
                        if isinstance(loaded.get(key), dict):
                            merged = dict(base[key])
                            merged.update(loaded[key])
                            merged["positions"] = list(loaded[key].get("positions") or [])
                            base[key] = merged
                    for k in ("sold_today", "sold_today_date", "last_plan_date", "last_open_exec_date", "trade_history"):
                        if k in loaded:
                            base[k] = loaded[k]
            except Exception as exc:
                logger.warning(f"상태 파일 로드 실패({self.state_path}), 기본 상태 초기화: {exc}")
        return base

    def _save_state(self) -> None:
        _atomic_write_json(self.state_path, self.state)

    def _get_bucket(self, bucket_key: str) -> Dict[str, Any]:
        return self.state["bucket_a"] if bucket_key.upper() in ("A", "BUCKET_A") else self.state["bucket_b"]

    def _all_active_codes(self) -> set[str]:
        codes: set[str] = set()
        for key in ("bucket_a", "bucket_b"):
            for p in self.state[key].get("positions", []):
                cc = normalize_code(p.get("code", ""))
                if cc:
                    codes.add(cc)
        return codes

    def _sync_sold_today(self, now_dt: datetime) -> set[str]:
        today_s = now_dt.strftime("%Y%m%d")
        if self.state.get("sold_today_date") != today_s:
            self.state["sold_today"] = []
            self.state["sold_today_date"] = today_s
            self._save_state()
        return {normalize_code(c) for c in (self.state.get("sold_today") or []) if normalize_code(c)}

    def _mark_sold_today(self, code: str, now_dt: datetime) -> None:
        cc = normalize_code(code)
        sold = self._sync_sold_today(now_dt)
        sold.add(cc)
        self.state["sold_today"] = sorted(sold)
        self.state["sold_today_date"] = now_dt.strftime("%Y%m%d")

    def _fetch_verified_holdings(self) -> Tuple[bool, Dict[str, dict]]:
        with self._api_lock:
            holdings = self.api.get_account_holdings() or {}
            if hasattr(self.api, "last_holdings_fetch_ok") and not bool(self.api.last_holdings_fetch_ok):
                return False, {}
        normed: Dict[str, dict] = {}
        for k, v in holdings.items():
            cc = normalize_code(k)
            if cc:
                normed[cc] = dict(v)
        return True, normed

    def _fetch_orderable_cash(self) -> float:
        with self._api_lock:
            if hasattr(self.api, "get_orderable_cash_100pct"):
                val = float(self.api.get_orderable_cash_100pct() or 0.0)
                if val > 0:
                    return val
            if hasattr(self.api, "get_cash_balance"):
                return float(self.api.get_cash_balance() or 0.0)
        return 0.0

    def _fetch_live_price(self, code: str, holdings: Optional[Dict[str, dict]] = None, fallback: float = 0.0) -> float:
        cc = normalize_code(code)
        real_client = getattr(self.api, "real_client", None)
        stock_info_api = getattr(real_client, "stock_info_api", None) if real_client is not None else None
        ka10001 = (
            getattr(stock_info_api, "basic_stock_information_request_ka10001", None)
            if stock_info_api is not None
            else None
        )

        # 실전 API 어댑터에서는 get_current_price()가 get_account_holdings(/api/dostk/acnt)를 재호출해
        # 429 레이트 리밋을 유발하므로, 이미 조회한 holdings 가격을 우선 재사용하고 미보유(--dry-run 등)만 ka10001 사용
        if callable(ka10001):
            if holdings and cc in holdings:
                px = float(holdings[cc].get("current_price", 0.0) or 0.0)
                if px > 0:
                    return px
            try:
                with self._api_lock:
                    res = ka10001(stock_code=cc)
                if isinstance(res, dict) and res.get("return_code", 0) in (0, "0", None):
                    px = _parse_clean_float(res.get("cur_prc"), abs_val=True)
                    if px and px > 0:
                        return float(px)
            except Exception as exc:
                logger.debug(f"[{cc}] ka10001 현재가 조회 실패(폴백 사용): {exc}")
            return float(fallback or 0.0)

        with self._api_lock:
            if hasattr(self.api, "get_current_price"):
                try:
                    px = float(self.api.get_current_price(cc) or 0.0)
                    if px > 0:
                        return px
                except Exception:
                    pass
        if holdings and cc in holdings:
            px = float(holdings[cc].get("current_price", 0.0) or 0.0)
            if px > 0:
                return px
        return float(fallback or 0.0)

    def _fetch_daily_df(self, code: str) -> pd.DataFrame:
        cc = normalize_code(code)
        df = pd.DataFrame()
        with self._api_lock:
            try:
                if hasattr(self.api, "get_daily_candles"):
                    res = self.api.get_daily_candles(cc)
                    if isinstance(res, pd.DataFrame):
                        df = res.copy()
            except Exception as exc:
                logger.debug(f"[{cc}] 일봉 API 조회 실패: {exc}")
        if self.rate_limit_sec > 0:
            time.sleep(self.rate_limit_sec)

        if (df is None or df.empty or len(df) < 65) and self.use_cache_fallback:
            cache_csv = os.path.join(CACHE_DIR, f"{cc}_daily.csv")
            if os.path.exists(cache_csv):
                try:
                    cdf = pd.read_csv(cache_csv)
                    cdf["date"] = cdf["date"].astype(str)
                    df = cdf
                except Exception:
                    pass
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.copy()
        df.columns = [str(c).lower() for c in df.columns]
        if "date" not in df.columns and isinstance(df.index, pd.DatetimeIndex):
            df["date"] = df.index.strftime("%Y%m%d")
        if "date" in df.columns:
            df["date"] = df["date"].astype(str)
        return df

    def _compute_bucket_values(self, holdings: Dict[str, dict]) -> Tuple[float, float]:
        """각 버킷이 현재 점유 중인 시장 평가액 합산."""
        val_a = 0.0
        val_b = 0.0
        for bucket_key, acc in (("bucket_a", "A"), ("bucket_b", "B")):
            sub = 0.0
            for p in self.state[bucket_key].get("positions", []):
                cc = normalize_code(p.get("code", ""))
                qty = int(p.get("qty", 0) or 0)
                if qty <= 0:
                    continue
                px = float(holdings.get(cc, {}).get("current_price", 0.0) or p.get("entry_price", 0.0) or 0.0)
                sub += qty * px
            if acc == "A":
                val_a = sub
            else:
                val_b = sub
        return val_a, val_b

    def _resolve_sellable_qty(self, pos: Dict[str, Any], holdings: Dict[str, dict], target_qty: Optional[int] = None) -> int:
        """계좌 기본 마커(1주)를 제외한 순수 봇 매도 가능 수량 계산."""
        cc = normalize_code(pos.get("code", ""))
        bot_qty = int(pos.get("qty", 0) or 0)
        want = bot_qty if target_qty is None else min(bot_qty, int(target_qty))
        if want <= 0:
            return 0
        marker_qty = max(0, int(pos.get("marker_qty", 0) or 0))
        h_qty = int(holdings.get(cc, {}).get("qty", 0) or 0)

        if self.dry_run:
            # dry-run에서 계좌에 실제 매수 미체결 상태면 봇 state 수량을 모의 매도하되, 계좌에 마커+봇수량 실보유 시엔 마커 보존
            if h_qty > marker_qty:
                return min(want, h_qty - marker_qty)
            return want

        avail = max(0, h_qty - marker_qty)
        return min(want, avail)

    # -----------------------------------------------------------------------
    # AI 평가 (소수 선정 후보 종목에 대해서만 ka10059 + news + multi_agent 실행)
    # -----------------------------------------------------------------------

    def _get_investor_net_buy(self, code: str) -> Dict[str, int]:
        empty = {
            "foreign_net_buy_krw_m": 0,
            "inst_net_buy_krw_m": 0,
            "retail_net_buy_krw_m": 0,
            "program_net_buy_krw_m": 0,
        }
        cc = normalize_code(code)
        with self._api_lock:
            try:
                if hasattr(self.api, "get_investor_net_buy"):
                    res = self.api.get_investor_net_buy(cc)
                elif getattr(self.api, "real_client", None) is not None and hasattr(self.api.real_client, "get_investor_net_buy"):
                    res = self.api.real_client.get_investor_net_buy(cc)
                else:
                    res = None
                if isinstance(res, dict):
                    return {k: int(res.get(k, 0) or 0) for k in empty}
            except Exception as exc:
                logger.warning(f"⚠️ [{cc}] ka10059 수급 조회 오류(0 폴백): {exc}")
        return empty

    def _fetch_recent_news(self, code: str, name: str) -> List[str]:
        if self.news_agent is None:
            return []
        try:
            if hasattr(self.news_agent, "fetch_recent_headlines"):
                return list(self.news_agent.fetch_recent_headlines(normalize_code(code), limit=5) or [])
            if hasattr(self.news_agent, "fetch_news_score"):
                ns = self.news_agent.fetch_news_score(normalize_code(code), name) or {}
                hl = str(ns.get("headline", "") or "").strip()
                return [hl] if hl else []
        except Exception as exc:
            logger.debug(f"[{code}] 뉴스 조회 오류: {exc}")
        return []

    def _load_layer1_context(self, as_of_date: str) -> Dict[str, Any]:
        """
        Stage 1(테마 100점 스코어링 + 업종 RS) 결과를 로드하고, 필요 시 ka20006 업종 RS를 보완 계산합니다.
        차단(Hard Filter) 용도가 아닌 랭킹 가산점 및 AI 컨텍스트 참고용으로만 사용합니다.
        """
        ctx: Dict[str, Any] = {
            "stage1_loaded": False,
            "stage1_path": "",
            "theme_by_code": {},
            "sector_rs_by_code": {},
            "passed_sectors": [],
        }
        if not self.enable_layer1_bonus:
            return ctx

        s1_path = os.path.join(self.stage1_dir, f"stage1_overnight_catalyst_{as_of_date}.json")
        if os.path.exists(s1_path):
            try:
                with open(s1_path, "r", encoding="utf-8") as fp:
                    s1_data = json.load(fp)
                if isinstance(s1_data, dict):
                    ctx["stage1_loaded"] = True
                    ctx["stage1_path"] = s1_path
                    for c_row in (s1_data.get("candidates") or []):
                        if not isinstance(c_row, dict):
                            continue
                        cc = normalize_code(c_row.get("code", ""))
                        if not cc:
                            continue
                        raw_ts = c_row.get("theme_score")
                        if raw_ts is None and isinstance(c_row.get("theme_match"), dict):
                            raw_ts = c_row["theme_match"].get("theme_score")
                        if raw_ts is not None:
                            ctx["theme_by_code"][cc] = float(raw_ts or 0.0)
                        if isinstance(c_row.get("sector_rs"), dict):
                            ctx["sector_rs_by_code"][cc] = dict(c_row["sector_rs"])
                    s1_summary = s1_data.get("sector_rs_summary") or {}
                    if isinstance(s1_summary.get("passed_sectors"), list):
                        ctx["passed_sectors"] = list(s1_summary["passed_sectors"])
            except Exception as exc:
                logger.debug(f"⚠️ Stage1 컨텍스트 로드 생략({s1_path}): {exc}")

        real_client = getattr(self.api, "real_client", None)
        has_missing_rs = any(
            (u.get("inds_cd") and u["code"] not in ctx["sector_rs_by_code"])
            for u in self.universe
        )
        if has_missing_rs and real_client is not None and hasattr(real_client, "get_sector_daily_chart_ka20006"):
            try:
                from execution.sector_rs import evaluate_universe_sector_rs
                rs_eval = evaluate_universe_sector_rs(real_client, self.universe, base_dt=as_of_date)
                for cc, rs_info in (rs_eval.get("by_code") or {}).items():
                    norm_cc = normalize_code(cc)
                    if norm_cc and norm_cc not in ctx["sector_rs_by_code"]:
                        ctx["sector_rs_by_code"][norm_cc] = dict(rs_info)
                if not ctx["passed_sectors"]:
                    ctx["passed_sectors"] = list(rs_eval.get("passed_sectors") or [])
            except Exception as exc:
                logger.debug(f"⚠️ 업종 RS 직접 계산 생략: {exc}")
        return ctx

    def _compute_layer1_bonus(self, code: str, l1_ctx: Dict[str, Any]) -> Dict[str, Any]:
        """업종 RS 통과(+5.0) 및 Stage1 테마 점수(최대 +5.0) 기반 비차단 랭킹 가산점을 계산합니다."""
        cc = normalize_code(code)
        sec_meta = self._sector_map.get(cc, {})
        sec_rs = (l1_ctx.get("sector_rs_by_code") or {}).get(cc) or {}
        theme_score = float((l1_ctx.get("theme_by_code") or {}).get(cc, 0.0) or 0.0)
        rs_passed = bool(sec_rs.get("passed", False))
        rs_swing = float(sec_rs.get("rs_swing", 0.0) or 0.0)
        inds_cd = str(sec_rs.get("inds_cd") or sec_meta.get("inds_cd") or "").strip()
        inds_nm = str(sec_rs.get("inds_nm") or sec_meta.get("inds_nm") or "").strip()

        if not self.enable_layer1_bonus:
            return {
                "inds_cd": inds_cd,
                "inds_nm": inds_nm,
                "sector_rs_passed": rs_passed,
                "rs_swing": round(rs_swing, 2),
                "theme_score": round(theme_score, 2),
                "layer1_bonus": 0.0,
            }

        sector_bonus = 5.0 if rs_passed else 0.0
        theme_bonus = max(0.0, min(5.0, theme_score / 20.0))
        return {
            "inds_cd": inds_cd,
            "inds_nm": inds_nm,
            "sector_rs_passed": rs_passed,
            "rs_swing": round(rs_swing, 2),
            "theme_score": round(theme_score, 2),
            "layer1_bonus": round(sector_bonus + theme_bonus, 2),
        }

    def _evaluate_candidate_with_ai(
        self,
        cand: Dict[str, Any],
        df_daily: pd.DataFrame,
        peer_entries: List[Dict[str, Any]],
        as_of_date: str,
    ) -> Dict[str, Any]:
        cc = cand["code"]
        inv_flow = self._get_investor_net_buy(cc)
        headlines = self._fetch_recent_news(cc, cand["name"])
        peers_txt = (
            build_sector_peers_summary(cc, entries=peer_entries)
            if build_sector_peers_summary is not None
            else "미수집"
        )
        l1_tags = []
        if cand.get("inds_nm"):
            l1_tags.append(f"업종:{cand['inds_nm']}({cand.get('inds_cd', '')})")
        if cand.get("sector_rs_passed"):
            l1_tags.append(f"업종RS통과(RS={float(cand.get('rs_swing', 0.0)):+.2f})")
        if float(cand.get("theme_score", 0.0) or 0.0) > 0:
            l1_tags.append(f"테마점수={float(cand['theme_score']):.1f}")
        if l1_tags:
            peers_txt = f"[{' | '.join(l1_tags)}] {peers_txt}"

        ai_out: Dict[str, Any] = {
            "enabled": bool(self.ai_client is not None and evaluate_single_stock is not None),
            "veto": False,
            "veto_reason": None,
            "action": "SHADOW_SKIP",
            "total_score": 0.0,
            "investor_flow": inv_flow,
            "recent_news": headlines,
            "sector_peers_summary": peers_txt,
            "inds_cd": cand.get("inds_cd", ""),
            "inds_nm": cand.get("inds_nm", ""),
            "sector_rs_passed": bool(cand.get("sector_rs_passed", False)),
            "layer1_theme_score": float(cand.get("theme_score", 0.0) or 0.0),
        }
        if self.ai_client is None or evaluate_single_stock is None or build_stock_market_snapshot is None:
            return ai_out

        snapshot = build_stock_market_snapshot(
            code=cc,
            name=cand["name"],
            df_daily=df_daily,
            df_60m=None,
            current_price=float(cand.get("ref_price", 0.0) or 0.0),
            execution_strength=100.0,
            recent_news=headlines,
            fallback_candidate={"code": cc, "name": cand["name"], "price": cand.get("ref_price", 0.0)},
            as_of_date=as_of_date,
            sector_peers_summary=peers_txt,
            investor_flow=inv_flow,
        )
        try:
            eval_res = asyncio.run(evaluate_single_stock(self.ai_client, snapshot))
        except Exception as exc:
            logger.warning(f"⚠️ [{cc}] AI 평가 실패(Shadow 통과 처리): {exc}")
            ai_out["error"] = str(exc)
            return ai_out

        dec = eval_res.get("decision") or {}
        agents = eval_res.get("agents") or {}
        chart_v = bool((agents.get("chart") or {}).get("veto", False))
        theme_v = bool((agents.get("theme") or {}).get("veto", False))
        flow_v = bool((agents.get("flow") or {}).get("veto", False))
        dec_veto = bool(dec.get("veto_triggered", False))
        any_veto = bool(dec_veto or chart_v or theme_v or flow_v)
        reasons = [
            str(r).strip()
            for r in (
                (agents.get("chart") or {}).get("veto_reason"),
                (agents.get("theme") or {}).get("veto_reason"),
                (agents.get("flow") or {}).get("veto_reason"),
                dec.get("reasoning") if dec_veto else None,
            )
            if r
        ]
        ai_out.update({
            "action": dec.get("action", "HOLD"),
            "total_score": float(dec.get("total_score", 0.0) or 0.0),
            "confidence": float(dec.get("confidence", 0.0) or 0.0),
            "veto": any_veto,
            "veto_reason": reasons[0] if reasons else None,
            "reasoning": dec.get("reasoning", ""),
            "chart_score": (agents.get("chart") or {}).get("chart_score"),
            "theme_score": (agents.get("theme") or {}).get("theme_score"),
            "flow_score": (agents.get("flow") or {}).get("flow_score"),
        })
        return ai_out

    # -----------------------------------------------------------------------
    # [MODE 1] --mode plan (장후 15:40 실행 → 익일 시초가 주문표 생성)
    # -----------------------------------------------------------------------

    def run_plan(
        self,
        now_dt: Optional[datetime] = None,
        force_weekly_rebalance: Optional[bool] = None,
    ) -> Dict[str, Any]:
        now = now_dt or datetime.now()
        as_of_date = now.strftime("%Y%m%d")
        is_friday = bool(now.weekday() == 4) if force_weekly_rebalance is None else bool(force_weekly_rebalance)

        holdings_ok, holdings = self._fetch_verified_holdings()
        if not holdings_ok:
            raise RuntimeError("계좌 잔고 조회 실패로 plan 생성을 중단합니다.")

        cash_avail = self._fetch_orderable_cash()
        val_a, val_b = self._compute_bucket_values(holdings)
        total_eq = cash_avail + val_a + val_b

        codes_to_fetch = list(
            dict.fromkeys(
                [
                    c
                    for c in ([u["code"] for u in self.universe] + list(self._all_active_codes()))
                    if c not in MARKET_INDEX_PROXY_CODES
                ]
            )
        )
        daily_dfs: Dict[str, pd.DataFrame] = {}
        latest_rows: Dict[str, Dict[str, Any]] = {}
        peer_entries: List[Dict[str, Any]] = []

        valid_sma20_cnt = 0
        above_sma20_cnt = 0

        for cc in codes_to_fetch:
            df_d = self._fetch_daily_df(cc)
            if df_d.empty or len(df_d) < 65:
                continue
            tbl = precompute_daily_strategy_table(df_d)
            if tbl.empty:
                continue
            last_row = tbl.iloc[-1].to_dict()
            if not bool(last_row.get("valid", False)):
                continue

            daily_dfs[cc] = df_d
            latest_rows[cc] = last_row
            name = self._name_map.get(cc) or str(holdings.get(cc, {}).get("name") or cc)
            self._name_map[cc] = name

            if bool(last_row.get("valid_sma20", False)):
                valid_sma20_cnt += 1
                if bool(last_row.get("above_sma20", False)):
                    above_sma20_cnt += 1

            peer_entries.append({
                "code": cc,
                "name": name,
                "day_ret_pct": float(last_row.get("day_ret_pct", 0.0) or 0.0),
                "price": float(last_row.get("close", 0.0) or 0.0),
            })

        breadth_pct = (above_sma20_cnt / valid_sma20_cnt * 100.0) if valid_sma20_cnt > 0 else 0.0
        breadth_passed = bool(breadth_pct >= self.breadth_min_pct)
        l1_ctx = self._load_layer1_context(as_of_date)

        # 1) 예정 매도 산출 (Bucket A: 20일 SMA 이탈 / Bucket B: 20일 SMA 이탈 or 금요일 Top3 탈락)
        planned_sells: List[Dict[str, Any]] = []
        planned_sell_codes_a: set[str] = set()
        planned_sell_codes_b: set[str] = set()

        for pos in self.state["bucket_a"].get("positions", []):
            cc = normalize_code(pos.get("code", ""))
            r = latest_rows.get(cc)
            if r and float(r.get("sma20", 0.0) or 0.0) > 0 and float(r["close"]) < float(r["sma20"]):
                planned_sells.append({
                    "bucket": "A",
                    "strategy": "3B",
                    "code": cc,
                    "name": pos.get("name") or self._name_map.get(cc, cc),
                    "qty": int(pos.get("qty", 0) or 0),
                    "marker_qty": int(pos.get("marker_qty", 0) or 0),
                    "ref_price": float(r["close"]),
                    "sma20": float(r["sma20"]),
                    "reason": "20일 SMA 종가 이탈",
                })
                planned_sell_codes_a.add(cc)

        retained_a = {
            normalize_code(p.get("code", ""))
            for p in self.state["bucket_a"].get("positions", [])
            if normalize_code(p.get("code", "")) not in planned_sell_codes_a
        }
        held_b_map = {
            normalize_code(p.get("code", "")): p
            for p in self.state["bucket_b"].get("positions", [])
            if normalize_code(p.get("code", ""))
        }

        # Bucket B 20일 SMA 이탈 체크
        for cc, pos in held_b_map.items():
            r = latest_rows.get(cc)
            if r and float(r.get("sma20", 0.0) or 0.0) > 0 and float(r["close"]) < float(r["sma20"]):
                planned_sells.append({
                    "bucket": "B",
                    "strategy": "4B",
                    "code": cc,
                    "name": pos.get("name") or self._name_map.get(cc, cc),
                    "qty": int(pos.get("qty", 0) or 0),
                    "marker_qty": int(pos.get("marker_qty", 0) or 0),
                    "ref_price": float(r["close"]),
                    "sma20": float(r["sma20"]),
                    "reason": "20일 SMA 종가 이탈",
                })
                planned_sell_codes_b.add(cc)

        # Bucket A 잔여 슬롯 및 후보 선별 (3B)
        b_a = self.state["bucket_a"]
        b_b = self.state["bucket_b"]
        avail_slots_a = max(0, int(b_a["max_slots"]) - len(retained_a))

        shortlist_a: List[Dict[str, Any]] = []
        reserved_for_a: set[str] = set(retained_a) | set(planned_sell_codes_a) | set(held_b_map.keys())
        if breadth_passed and avail_slots_a > 0:
            raw_a = []
            for cc, r in latest_rows.items():
                if cc in reserved_for_a:
                    continue
                if not bool(r.get("sig_pullback", False)):
                    continue
                base_score = float(r.get("tv_ratio", 0.0)) * 0.25 + float(r.get("mom20_pct", 0.0)) + float(r.get("day_ret_pct", 0.0))
                l1_meta = self._compute_layer1_bonus(cc, l1_ctx)
                score = base_score + float(l1_meta["layer1_bonus"])
                raw_a.append({
                    "bucket": "A",
                    "strategy": "3B",
                    "code": cc,
                    "name": self._name_map.get(cc, cc),
                    "ref_price": float(r["close"]),
                    "score": round(score, 2),
                    "base_score": round(base_score, 2),
                    "day_ret_pct": round(float(r.get("day_ret_pct", 0.0)), 2),
                    "mom20_pct": round(float(r.get("mom20_pct", 0.0)), 2),
                    "gijun": float(r.get("gijun", 0.0) or 0.0),
                    "seryek": float(r.get("seryek", 0.0) or 0.0),
                    **l1_meta,
                })
            raw_a.sort(key=lambda x: x["score"], reverse=True)
            take_a = avail_slots_a + (2 if self.enable_ai_veto else 0)
            shortlist_a = raw_a[:take_a]

        # AI 검증 (Bucket A 선정 소수 후보만 평가)
        planned_buys_a: List[Dict[str, Any]] = []
        ai_filtered_out: List[Dict[str, Any]] = []
        for cand in shortlist_a:
            ai_eval = self._evaluate_candidate_with_ai(cand, daily_dfs[cand["code"]], peer_entries, as_of_date)
            cand_out = dict(cand, ai_eval=ai_eval)
            if self.enable_ai_veto and bool(ai_eval.get("veto", False)):
                ai_filtered_out.append(cand_out)
                logger.warning(f"⛔ [AI VETO 제외 · Bucket A] {cand['name']}({cand['code']}): {ai_eval.get('veto_reason')}")
                continue
            if len(planned_buys_a) < avail_slots_a:
                planned_buys_a.append(cand_out)

        planned_a_codes = {c["code"] for c in planned_buys_a}

        # Bucket B (전략 4B): 금요일 주간 로테이션 (Bucket A 보유/신규예정 종목 제외해 버킷 간 중복 차단)
        top3_b_codes: set[str] = set()
        shortlist_b: List[Dict[str, Any]] = []
        if is_friday:
            exclude_from_b = retained_a | planned_a_codes | planned_sell_codes_a | planned_sell_codes_b
            eligible_b = []
            for cc, r in latest_rows.items():
                if cc in exclude_from_b:
                    continue
                if not bool(r.get("rot_eligible", False)):
                    continue
                base_score_b = float(r.get("mom20_pct", 0.0))
                l1_meta_b = self._compute_layer1_bonus(cc, l1_ctx)
                eligible_b.append({
                    "bucket": "B",
                    "strategy": "4B",
                    "code": cc,
                    "name": self._name_map.get(cc, cc),
                    "ref_price": float(r["close"]),
                    "score": round(base_score_b + float(l1_meta_b["layer1_bonus"]), 2),
                    "base_score": round(base_score_b, 2),
                    "day_ret_pct": round(float(r.get("day_ret_pct", 0.0)), 2),
                    "mom20_pct": round(float(r.get("mom20_pct", 0.0)), 2),
                    "gijun": float(r.get("gijun", 0.0) or 0.0),
                    "seryek": float(r.get("seryek", 0.0) or 0.0),
                    **l1_meta_b,
                })
            eligible_b.sort(key=lambda x: x["score"], reverse=True)
            top3_b = eligible_b[: int(b_b["max_slots"])]
            top3_b_codes = {c["code"] for c in top3_b}

            # Top3에서 탈락한 기존 Bucket B 보유 종목은 금요일 교체 매도
            for cc, pos in held_b_map.items():
                if cc in planned_sell_codes_b:
                    continue
                if cc not in top3_b_codes:
                    r = latest_rows.get(cc)
                    planned_sells.append({
                        "bucket": "B",
                        "strategy": "4B",
                        "code": cc,
                        "name": pos.get("name") or self._name_map.get(cc, cc),
                        "qty": int(pos.get("qty", 0) or 0),
                        "marker_qty": int(pos.get("marker_qty", 0) or 0),
                        "ref_price": float(r["close"]) if r else float(pos.get("entry_price", 0.0) or 0.0),
                        "reason": "주간 로테이션 교체(상위3 탈락)",
                    })
                    planned_sell_codes_b.add(cc)

            retained_b = {cc for cc in held_b_map if cc not in planned_sell_codes_b}
            avail_slots_b = max(0, int(b_b["max_slots"]) - len(retained_b))
            if breadth_passed and avail_slots_b > 0:
                shortlist_b = [c for c in eligible_b if c["code"] not in held_b_map]

        planned_buys_b: List[Dict[str, Any]] = []
        if is_friday and breadth_passed and shortlist_b:
            retained_b = {cc for cc in held_b_map if cc not in planned_sell_codes_b}
            avail_slots_b = max(0, int(b_b["max_slots"]) - len(retained_b))
            take_b = avail_slots_b + (2 if self.enable_ai_veto else 0)
            for cand in shortlist_b[:take_b]:
                ai_eval = self._evaluate_candidate_with_ai(cand, daily_dfs[cand["code"]], peer_entries, as_of_date)
                cand_out = dict(cand, ai_eval=ai_eval)
                if self.enable_ai_veto and bool(ai_eval.get("veto", False)):
                    ai_filtered_out.append(cand_out)
                    logger.warning(f"⛔ [AI VETO 제외 · Bucket B] {cand['name']}({cand['code']}): {ai_eval.get('veto_reason')}")
                    continue
                if len(planned_buys_b) < avail_slots_b:
                    planned_buys_b.append(cand_out)

        planned_buys = planned_buys_a + planned_buys_b
        plan_payload = {
            "plan_date": as_of_date,
            "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "dry_run_default": self.dry_run,
            "enable_ai_veto": self.enable_ai_veto,
            "valid_stocks": valid_sma20_cnt,
            "above_sma20_count": above_sma20_cnt,
            "breadth_pct": round(breadth_pct, 2),
            "breadth_min_pct": self.breadth_min_pct,
            "breadth_passed": breadth_passed,
            "is_friday": is_friday,
            "total_equity_est": round(total_eq, 0),
            "orderable_cash": round(cash_avail, 0),
            "open_exec_done": False,
            "planned_sells": planned_sells,
            "planned_buys": planned_buys,
            "ai_filtered_out": ai_filtered_out,
            "layer1_summary": {
                "enabled": self.enable_layer1_bonus,
                "stage1_loaded": bool(l1_ctx.get("stage1_loaded", False)),
                "sector_rs_count": len(l1_ctx.get("sector_rs_by_code") or {}),
                "passed_sectors": l1_ctx.get("passed_sectors") or [],
            },
        }
        _atomic_write_json(self.plan_path, plan_payload)
        self.state["last_plan_date"] = as_of_date
        self._save_state()

        logger.info(
            f"📋 [PLAN 저장] 일자:{as_of_date} | 유효:{valid_sma20_cnt}종목 | Breadth:{breadth_pct:.1f}%({above_sma20_cnt}/{valid_sma20_cnt}, 통과:{breadth_passed}) | "
            f"금요일:{is_friday} | 예정매도:{len(planned_sells)}건 · 예정매수:{len(planned_buys)}건(A:{len(planned_buys_a)}/B:{len(planned_buys_b)})"
        )
        return plan_payload

    # -----------------------------------------------------------------------
    # [MODE 2] --mode open-exec (익일 09:00:30 실행 → 매도 먼저, 매수 나중)
    # -----------------------------------------------------------------------

    def run_open_exec(self, now_dt: Optional[datetime] = None, force: bool = False) -> Dict[str, Any]:
        # 작업 스케줄러가 09:00 정각에 기동된 경우 시초가 단일가 확정(09:00:30)까지 안전 대기
        if now_dt is None:
            rt_now = datetime.now()
            if dtime(8, 59, 45) <= rt_now.time() < dtime(9, 0, 30):
                target_dt = rt_now.replace(hour=9, minute=0, second=30, microsecond=0)
                wait_sec = max(0.0, (target_dt - rt_now).total_seconds())
                if wait_sec > 0:
                    logger.info(f"⏳ [시초가 확정 대기] 09:00:30 체결을 위해 {wait_sec:.1f}초 대기합니다...")
                    time.sleep(wait_sec)
        now = now_dt or datetime.now()
        exec_date = now.strftime("%Y%m%d")
        if not os.path.exists(self.plan_path):
            raise FileNotFoundError(f"주문 계획 파일이 없습니다: {self.plan_path} (먼저 --mode plan을 실행하세요)")

        with open(self.plan_path, "r", encoding="utf-8") as fp:
            plan = json.load(fp)

        if bool(plan.get("open_exec_done", False)) and not force:
            logger.info("ℹ️ 이미 실행 완료된 주문표입니다(open_exec_done=True). 중복 주문을 방지합니다.")
            return {"status": "SKIPPED_ALREADY_EXECUTED", "executed_sells": [], "executed_buys": []}

        holdings_ok, holdings = self._fetch_verified_holdings()
        if not holdings_ok:
            raise RuntimeError("계좌 잔고 조회 실패로 open-exec 실행을 중단합니다.")

        cash_avail = self._fetch_orderable_cash()
        val_a, val_b = self._compute_bucket_values(holdings)
        mode_tag = "[DRY-RUN]" if self.dry_run else "[LIVE]"

        executed_sells: List[Dict[str, Any]] = []
        executed_buys: List[Dict[str, Any]] = []

        # 1) 예정 매도 우선 체결 (20일 SMA 이탈 · 금요일 교체)
        for item in plan.get("planned_sells", []):
            cc = normalize_code(item.get("code", ""))
            b_key = "bucket_a" if str(item.get("bucket", "")).upper() == "A" else "bucket_b"
            positions = self.state[b_key].get("positions", [])
            pos = next((p for p in positions if normalize_code(p.get("code", "")) == cc), None)
            if pos is None:
                continue

            sell_qty = self._resolve_sellable_qty(pos, holdings)
            if sell_qty <= 0:
                logger.warning(f"⚠️ {mode_tag} [{cc}] 매도 가능 수량 0주 (마커 보존 보호) ➔ 스킵")
                continue

            live_px = self._fetch_live_price(cc, holdings=holdings, fallback=float(item.get("ref_price", 0.0) or 0.0))
            if self.dry_run:
                logger.info(
                    f"💻 {mode_tag} [시가 매도] Bucket {item.get('bucket')} | {pos.get('name')}({cc}) "
                    f"{sell_qty}주(마커:{pos.get('marker_qty', 0)}주 보존) @ {live_px:,.0f}원 | 사유:{item.get('reason')}"
                )
                ord_no = f"DRY_SELL_{cc}_{exec_date}"
            else:
                with self._api_lock:
                    ord_no = self.api.place_sell_order(
                        cc, sell_qty, price=int(live_px), order_type="03", exchange_override="KRX"
                    )
                if not ord_no:
                    logger.error(f"❌ [LIVE 시가 매도 실패] {pos.get('name')}({cc}) {sell_qty}주")
                    continue
                logger.warning(
                    f"🚨 {mode_tag} [시가 매도 발송] Bucket {item.get('bucket')} | {pos.get('name')}({cc}) "
                    f"{sell_qty}주 @ 시장가 | 주문번호:{ord_no} | 사유:{item.get('reason')}"
                )

            cash_avail += sell_qty * live_px
            if b_key == "bucket_a":
                val_a = max(0.0, val_a - sell_qty * live_px)
            else:
                val_b = max(0.0, val_b - sell_qty * live_px)

            self.state[b_key]["positions"] = [
                p for p in positions if normalize_code(p.get("code", "")) != cc
            ]
            self._mark_sold_today(cc, now)
            self.state.setdefault("trade_history", []).append({
                "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "side": "SELL",
                "bucket": item.get("bucket"),
                "code": cc,
                "name": pos.get("name"),
                "qty": sell_qty,
                "price": live_px,
                "reason": item.get("reason"),
                "dry_run": self.dry_run,
            })
            executed_sells.append({"bucket": item.get("bucket"), "code": cc, "qty": sell_qty, "price": live_px, "order_no": ord_no})

        # 2) 예정 매수 체결 (버킷 50:50 분리 + 슬롯당 16.5% + 버킷 간 중복 차단)
        active_all = self._all_active_codes()
        for item in plan.get("planned_buys", []):
            cc = normalize_code(item.get("code", ""))
            b_flag = str(item.get("bucket", "A")).upper()
            b_key = "bucket_a" if b_flag == "A" else "bucket_b"
            bucket = self.state[b_key]

            if not cc or cc in MARKET_INDEX_PROXY_CODES or cc in active_all:
                if cc in MARKET_INDEX_PROXY_CODES:
                    logger.warning(f"⏭️ [{cc}] 지수 관측 전용 프록시 ETF는 매수 대상에서 격리됩니다.")
                elif cc:
                    logger.info(f"⏭️ [{cc}] 이미 다른 버킷/슬롯 보유 중 ➔ 중복 매수 방지")
                continue
            if len(bucket["positions"]) >= int(bucket["max_slots"]):
                logger.info(f"⏭️ Bucket {b_flag} 슬롯 포화({len(bucket['positions'])}/{bucket['max_slots']}) ➔ [{cc}] 스킵")
                continue

            market_decision = self.market_index_filter.evaluate_buy(cc, stock_item=item, now=now)
            if not bool(market_decision.get("allowed", True)):
                continue
            budget_scale = max(0.0, float(market_decision.get("scale", 1.0)))

            live_px = self._fetch_live_price(cc, holdings=holdings, fallback=float(item.get("ref_price", 0.0) or 0.0))
            if live_px <= 0:
                continue

            total_eq = cash_avail + val_a + val_b
            cur_bucket_val = val_a if b_flag == "A" else val_b
            bucket_cap = total_eq * (float(bucket.get("allocated_pct", 50.0)) / 100.0)
            rem_bucket = max(0.0, bucket_cap - cur_bucket_val)
            slot_budget = min(
                cash_avail * 0.992,
                rem_bucket,
                total_eq * (float(bucket.get("slot_pct", 16.5)) / 100.0),
            ) * budget_scale
            buy_qty = int(slot_budget // live_px)
            if buy_qty <= 0:
                logger.warning(f"⚠️ [{cc}] 가용 예산 부족({slot_budget:,.0f}원 < 1주 {live_px:,.0f}원)")
                continue

            marker_qty = max(0, int(holdings.get(cc, {}).get("qty", 0) or 0))
            if self.dry_run:
                logger.info(
                    f"💻 {mode_tag} [시가 매수] Bucket {b_flag}({bucket['strategy']}) | {item.get('name')}({cc}) "
                    f"{buy_qty}주 @ {live_px:,.0f}원 (예산:{slot_budget:,.0f}원, 기존마커:{marker_qty}주)"
                )
                ord_no = f"DRY_BUY_{cc}_{exec_date}"
            else:
                with self._api_lock:
                    ord_no = self.api.place_buy_order(
                        cc, buy_qty, price=int(live_px), order_type="03", exchange_override="KRX"
                    )
                if not ord_no:
                    logger.error(f"❌ [LIVE 시가 매수 실패] {item.get('name')}({cc}) {buy_qty}주")
                    continue
                logger.info(
                    f"🚀 {mode_tag} [시가 매수 발송] Bucket {b_flag}({bucket['strategy']}) | {item.get('name')}({cc}) "
                    f"{buy_qty}주 @ 시장가 | 주문번호:{ord_no} (예산:{slot_budget:,.0f}원, 기존마커:{marker_qty}주)"
                )

            cash_avail = max(0.0, cash_avail - buy_qty * live_px)
            if b_flag == "A":
                val_a += buy_qty * live_px
            else:
                val_b += buy_qty * live_px

            pos_entry = {
                "code": cc,
                "name": item.get("name") or self._name_map.get(cc, cc),
                "bucket": b_flag,
                "strategy": bucket["strategy"],
                "qty": buy_qty,
                "orig_qty": buy_qty,
                "marker_qty": marker_qty,
                "entry_price": live_px,
                "entry_date": exec_date,
                "half_sold": False,
                "bep_armed": False,
                "bep_floor_pct": 1.0,
                "tp1_pct": 8.0 if b_flag == "A" else None,
                "partial_ratio": 0.5 if b_flag == "A" else None,
                "sl_pct": 7.0 if b_flag == "A" else 8.0,
            }
            bucket["positions"].append(pos_entry)
            active_all.add(cc)
            self.state.setdefault("trade_history", []).append({
                "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                "side": "BUY",
                "bucket": b_flag,
                "code": cc,
                "name": pos_entry["name"],
                "qty": buy_qty,
                "price": live_px,
                "marker_qty": marker_qty,
                "dry_run": self.dry_run,
            })
            executed_buys.append({"bucket": b_flag, "code": cc, "qty": buy_qty, "price": live_px, "order_no": ord_no})

        plan["open_exec_done"] = True
        plan["open_exec_date"] = exec_date
        plan["open_exec_dry_run"] = self.dry_run
        _atomic_write_json(self.plan_path, plan)
        self.state["last_open_exec_date"] = exec_date
        self._save_state()

        return {
            "status": "OK",
            "dry_run": self.dry_run,
            "executed_sells": executed_sells,
            "executed_buys": executed_buys,
        }

    # -----------------------------------------------------------------------
    # [MODE 3] --mode intraday-guard (장중 실시간 감시: 3B 반분할·BEP·손절 / 4B 손절)
    # -----------------------------------------------------------------------

    def run_intraday_guard_cycle(
        self,
        now_dt: Optional[datetime] = None,
        live_prices: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        now = now_dt or datetime.now()
        holdings_ok, holdings = self._fetch_verified_holdings()
        if not holdings_ok:
            logger.warning("⚠️ [장중 감시] 계좌 잔고 조회 실패 ➔ 이번 사이클 건너뜀")
            return {"status": "HOLDINGS_FETCH_FAILED", "actions": []}

        mode_tag = "[DRY-RUN]" if self.dry_run else "[LIVE]"
        actions: List[Dict[str, Any]] = []
        state_changed = False

        # Bucket A (3B): -7.0% 하드손절, +8.0% 50% 반분할 익절, 분할 후 +1.0% 본전보호
        new_pos_a: List[Dict[str, Any]] = []
        for pos in list(self.state["bucket_a"].get("positions", [])):
            cc = normalize_code(pos.get("code", ""))
            entry_px = float(pos.get("entry_price", 0.0) or 0.0)
            if not cc or entry_px <= 0:
                continue

            cur_px = (
                float(live_prices[cc])
                if live_prices and cc in live_prices
                else self._fetch_live_price(cc, holdings=holdings, fallback=entry_px)
            )
            if cur_px <= 0:
                new_pos_a.append(pos)
                continue

            ret_pct = (cur_px - entry_px) / entry_px * 100.0
            half_sold = bool(pos.get("half_sold", False))
            bep_armed = bool(pos.get("bep_armed", False))
            sl_pct = float(pos.get("sl_pct", 7.0) or 7.0)
            tp1_pct = float(pos.get("tp1_pct", 8.0) or 8.0)
            bep_floor = float(pos.get("bep_floor_pct", 1.0) or 1.0)

            sell_qty = 0
            sell_reason = ""
            is_partial = False

            if not half_sold:
                if ret_pct <= -sl_pct:
                    sell_qty = self._resolve_sellable_qty(pos, holdings)
                    sell_reason = f"3B 비상 하드손절(-{sl_pct:.1f}%)"
                elif ret_pct >= tp1_pct:
                    avail = self._resolve_sellable_qty(pos, holdings)
                    half_q = int(avail * float(pos.get("partial_ratio", 0.5) or 0.5))
                    if half_q >= 1 and (avail - half_q) >= 1:
                        sell_qty = half_q
                        sell_reason = f"3B +8.0% 반분할 익절(50%)"
                        is_partial = True
                    elif avail >= 1:
                        sell_qty = avail
                        sell_reason = f"3B +8.0% 소량 전량익절"
            else:
                if bep_armed and ret_pct <= bep_floor:
                    sell_qty = self._resolve_sellable_qty(pos, holdings)
                    sell_reason = f"3B 분할후 본전보호(+{bep_floor:.1f}%)"

            if sell_qty > 0 and sell_reason:
                if self.dry_run:
                    logger.info(
                        f"💻 {mode_tag} [장중 가드 매도] Bucket A | {pos.get('name')}({cc}) "
                        f"{sell_qty}주 @ {cur_px:,.0f}원 ({ret_pct:+.2f}%) | 사유:{sell_reason}"
                    )
                    ord_no = f"DRY_GUARD_{cc}_{now.strftime('%H%M%S')}"
                else:
                    with self._api_lock:
                        ord_no = self.api.place_sell_order(
                            cc, sell_qty, price=int(cur_px), order_type="03", exchange_override="KRX"
                        )
                    if not ord_no:
                        logger.error(f"❌ [LIVE 장중 가드 매도 실패] {pos.get('name')}({cc}) {sell_qty}주")
                        new_pos_a.append(pos)
                        continue
                    logger.warning(
                        f"🚨 {mode_tag} [장중 가드 매도 발송] Bucket A | {pos.get('name')}({cc}) "
                        f"{sell_qty}주 @ {cur_px:,.0f}원 ({ret_pct:+.2f}%) | 주문:{ord_no} | 사유:{sell_reason}"
                    )

                state_changed = True
                actions.append({
                    "bucket": "A",
                    "code": cc,
                    "qty": sell_qty,
                    "price": cur_px,
                    "ret_pct": round(ret_pct, 2),
                    "reason": sell_reason,
                    "partial": is_partial,
                    "order_no": ord_no,
                })
                self.state.setdefault("trade_history", []).append({
                    "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                    "side": "SELL_PARTIAL" if is_partial else "SELL",
                    "bucket": "A",
                    "code": cc,
                    "name": pos.get("name"),
                    "qty": sell_qty,
                    "price": cur_px,
                    "ret_pct": round(ret_pct, 2),
                    "reason": sell_reason,
                    "dry_run": self.dry_run,
                })

                if is_partial:
                    pos["qty"] = max(0, int(pos.get("qty", 0)) - sell_qty)
                    pos["half_sold"] = True
                    pos["bep_armed"] = True
                    new_pos_a.append(pos)
                else:
                    self._mark_sold_today(cc, now)
            else:
                new_pos_a.append(pos)

        self.state["bucket_a"]["positions"] = new_pos_a

        # Bucket B (4B): -8.0% 비상 하드손절만 실시간 감시
        new_pos_b: List[Dict[str, Any]] = []
        for pos in list(self.state["bucket_b"].get("positions", [])):
            cc = normalize_code(pos.get("code", ""))
            entry_px = float(pos.get("entry_price", 0.0) or 0.0)
            if not cc or entry_px <= 0:
                continue

            cur_px = (
                float(live_prices[cc])
                if live_prices and cc in live_prices
                else self._fetch_live_price(cc, holdings=holdings, fallback=entry_px)
            )
            if cur_px <= 0:
                new_pos_b.append(pos)
                continue

            ret_pct = (cur_px - entry_px) / entry_px * 100.0
            sl_pct = float(pos.get("sl_pct", 8.0) or 8.0)
            if ret_pct <= -sl_pct:
                sell_qty = self._resolve_sellable_qty(pos, holdings)
                if sell_qty > 0:
                    sell_reason = f"4B 비상 하드손절(-{sl_pct:.1f}%)"
                    if self.dry_run:
                        logger.info(
                            f"💻 {mode_tag} [장중 가드 매도] Bucket B | {pos.get('name')}({cc}) "
                            f"{sell_qty}주 @ {cur_px:,.0f}원 ({ret_pct:+.2f}%) | 사유:{sell_reason}"
                        )
                        ord_no = f"DRY_GUARD_{cc}_{now.strftime('%H%M%S')}"
                    else:
                        with self._api_lock:
                            ord_no = self.api.place_sell_order(
                                cc, sell_qty, price=int(cur_px), order_type="03", exchange_override="KRX"
                            )
                        if not ord_no:
                            logger.error(f"❌ [LIVE 장중 가드 매도 실패] {pos.get('name')}({cc}) {sell_qty}주")
                            new_pos_b.append(pos)
                            continue
                        logger.warning(
                            f"🚨 {mode_tag} [장중 가드 매도 발송] Bucket B | {pos.get('name')}({cc}) "
                            f"{sell_qty}주 @ {cur_px:,.0f}원 ({ret_pct:+.2f}%) | 주문:{ord_no} | 사유:{sell_reason}"
                        )

                    state_changed = True
                    actions.append({
                        "bucket": "B",
                        "code": cc,
                        "qty": sell_qty,
                        "price": cur_px,
                        "ret_pct": round(ret_pct, 2),
                        "reason": sell_reason,
                        "partial": False,
                        "order_no": ord_no,
                    })
                    self.state.setdefault("trade_history", []).append({
                        "time": now.strftime("%Y-%m-%d %H:%M:%S"),
                        "side": "SELL",
                        "bucket": "B",
                        "code": cc,
                        "name": pos.get("name"),
                        "qty": sell_qty,
                        "price": cur_px,
                        "ret_pct": round(ret_pct, 2),
                        "reason": sell_reason,
                        "dry_run": self.dry_run,
                    })
                    self._mark_sold_today(cc, now)
                    continue
            new_pos_b.append(pos)

        self.state["bucket_b"]["positions"] = new_pos_b
        if state_changed:
            self._save_state()

        return {"status": "OK", "dry_run": self.dry_run, "actions": actions}

    def run_intraday_guard_loop(self, interval_sec: int = 10, once: bool = False) -> None:
        logger.info(
            f"🛡️ [Daily5Lines 장중 감시 시작] 모드:{'DRY-RUN(모의)' if self.dry_run else 'LIVE(실전주문)'} | "
            f"A(3B:{len(self.state['bucket_a']['positions'])}종목) · B(4B:{len(self.state['bucket_b']['positions'])}종목)"
        )
        if once:
            self.run_intraday_guard_cycle()
            return
        try:
            while True:
                t0 = time.time()
                now = datetime.now()
                if now.time() >= dtime(15, 25, 0):
                    logger.info("🏁 정규장 마감(15:25)으로 intraday-guard 루프를 종료합니다.")
                    break
                try:
                    self.run_intraday_guard_cycle(now_dt=now)
                except Exception as exc:
                    logger.error(f"장중 가드 예외: {exc}", exc_info=True)
                time.sleep(max(2.0, float(interval_sec) - (time.time() - t0)))
        except KeyboardInterrupt:
            logger.info("🛑 사용자 요청으로 intraday-guard를 종료합니다.")


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    try:
        os.chdir(PROJECT_ROOT)
    except OSError:
        pass
    configure_daily_logger()
    parser = argparse.ArgumentParser(description="전략 5 (3B 눌림반분할 50%% + 4B 주간Top3 50%%) 일봉 스윙 봇")
    parser.add_argument(
        "--mode",
        type=str,
        required=True,
        choices=["plan", "open-exec", "intraday-guard"],
        help="실행 단계: plan(장후 15:40), open-exec(익일 09:00:30), intraday-guard(장중 실시간)",
    )
    parser.add_argument("--dry-run", action="store_true", help="모의 검증 모드(기본값, 실주문 미발송)")
    parser.add_argument("--live", action="store_true", help="실전 주문 활성화 (--dry-run 미지정 시에만 적용)")
    parser.add_argument("--enable-ai-veto", action="store_true", help="plan 단계 AI Veto 발생 후보 실제 제외 (기본 Shadow 기록만)")
    parser.add_argument("--ai-live", action="store_true", help="AI 평가를 Gemini 실전 API로 실행 (기본 로컬 규칙 엔진)")
    parser.add_argument("--breadth-min-pct", type=float, default=50.0, help="시장 Breadth 최소 기준(%%, 기본 50.0)")
    parser.add_argument("--universe-path", type=str, default=DEFAULT_UNIVERSE_PATH, help="종목 풀 JSON 경로(기본 daily_5lines_universe.json)")
    parser.add_argument("--force-friday", action="store_true", help="금요일이 아니어도 주간 로테이션 강제 실행")
    parser.add_argument("--force-reexec", action="store_true", help="이미 체결 처리된 plan 재실행 허용")
    parser.add_argument("--use-cache-fallback", action="store_true", help="API 일봉 부족/미연결 시 .tmp/backtest_100_cache 폴백 허용")
    parser.add_argument("--once", action="store_true", help="intraday-guard 1회만 실행 후 종료")
    parser.add_argument("--interval", type=int, default=10, help="intraday-guard 폴링 주기(초, 기본 10)")
    parser.add_argument(
        "--disable-market-filter",
        action="store_true",
        help="거시 시장 지수 필터(069500/229200) 비활성화 (기본: 활성화)",
    )
    parser.add_argument(
        "--below-ma20-scale",
        type=float,
        default=DEFAULT_BELOW_MA20_SCALE,
        help="지수 일봉 MA20 하단 시 신규 매수 예산 축소 배수(기본 0.5, 0.0 지정 시 전액 차단)",
    )
    parser.add_argument(
        "--market-crash-pct",
        type=float,
        default=DEFAULT_MARKET_CRASH_PCT,
        help="당일 지수 폭락장 차단 기준 등락률(%%, 기본 -1.5)",
    )
    args = parser.parse_args()

    # 안전 기본값: --live 명시 AND --dry-run 미지정 시에만 실주문 허용
    dry_run = bool(args.dry_run or not args.live)

    bot = Daily5LinesBot(
        dry_run=dry_run,
        enable_ai_veto=args.enable_ai_veto,
        ai_live=args.ai_live,
        breadth_min_pct=args.breadth_min_pct,
        universe_path=args.universe_path,
        use_cache_fallback=args.use_cache_fallback,
        enable_market_filter=not args.disable_market_filter,
        below_ma20_scale=args.below_ma20_scale,
        market_crash_pct=args.market_crash_pct,
    )

    if args.mode == "plan":
        force_fri = True if args.force_friday else None
        bot.run_plan(force_weekly_rebalance=force_fri)
    elif args.mode == "open-exec":
        bot.run_open_exec(force=args.force_reexec)
    elif args.mode == "intraday-guard":
        _lock_fp = None
        if not args.once:
            try:
                lock_path = os.path.join(LOG_DIR, "daily_5lines_guard.lock")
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
                logger.error(f"⛔ 이미 다른 daily_5lines_bot intraday-guard 인스턴스가 실행 중입니다: {lock_err}")
                sys.exit(1)
        try:
            bot.run_intraday_guard_loop(interval_sec=args.interval, once=args.once)
        finally:
            if _lock_fp is not None:
                try:
                    _lock_fp.close()
                except Exception:
                    pass


if __name__ == "__main__":
    main()
