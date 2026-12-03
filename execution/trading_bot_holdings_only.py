"""
trading_bot_holdings_only.py - 키움 실시간 1종목 집중 매매 봇

[안전장치 및 운영 규칙]
1. 장운영 시간 안전장치: NXT 프리마켓(08:00~08:50) + KRX 정규장(09:00~15:30) + 통합 애프터마켓(15:40~20:00) 자동 연동 (세션 외 및 주말 주문 원천 차단)
2. 모의/실전 안전 모드: DRY_RUN 플래그로 실제 주문 없이 신호 검증 가능
3. 매수 대상: 지정 관심종목 또는 키움 실시간 조건검색식 수신 종목 신규 매수 (비핀드 기존 보유/1주 종목은 원천 배제, 핀드 지정종목은 기존 1주 보존·봇 매수분만 운용)
4. 분할 매수: 1분봉 TEMA 20-120 골든크로스(TEMA20 > TEMA120) 1차 50% / 추세 지속·눌림 재상승 2차 50%
5. 매도 일원화: 하드 손절(-1.5%) · BEP/트레일링 보존 · 1분봉 TEMA 20-120 데드크로스(TEMA20 < TEMA120) 시 보유 전량 매도
6. 매도 후 원칙: 5초 정산 대기 후 현금화(PROFIT_TAKEN 복귀) 및 1종목 슬롯 즉시 개방
"""

import os
import sys
import csv
import json
import time
import copy
import asyncio
import threading
import logging
import importlib.util
from datetime import datetime, time as dtime
from typing import Tuple, Dict, Any, Optional
import pandas as pd
import numpy as np

# 경로 설정 (어느 드라이브/폴더나 다른 PC로 옮겨도 100% 자동 인식되도록 상대 경로화)
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
PYTHON_WORKSPLACE = PROJECT_ROOT
MOVING_AVERAGE_TRAID = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")
REAL_TRADING_PATH = os.path.join(PROJECT_ROOT, "real trading")

for p in [PROJECT_ROOT, CURRENT_DIR, MOVING_AVERAGE_TRAID, REAL_TRADING_PATH]:
    if os.path.exists(p) and p not in sys.path:
        sys.path.insert(0, p)

# 1) 전략 설정(DEFAULT_CONFIG)을 execution/config.py에서 명시적으로 로드 (이름 충돌 원천 방지)
_exec_cfg_path = os.path.join(CURRENT_DIR, "config.py")
_exec_spec = importlib.util.spec_from_file_location("execution_strategy_config", _exec_cfg_path)
_exec_cfg_mod = importlib.util.module_from_spec(_exec_spec)
_exec_spec.loader.exec_module(_exec_cfg_mod)
DEFAULT_CONFIG = _exec_cfg_mod.DEFAULT_CONFIG

try:
    from execution.indicators import (
        calculate_all_60m_indicators,
        calculate_daily_tema_deadcross,
        calculate_day3_m_line,
        calculate_daily_ma3_5_gc_m3_line,
        check_daily_ma3_5_eligible,
        calculate_pred_volume_ratio,
        calculate_120t_tema_indicators,
        calculate_1m_tema_indicators,
        calculate_2m_tema_indicators,
    )
    from execution.strategy import ThemeGate60mStrategy, TradeOrder, StrategyState, PositionTracker
    from execution.overnight_market_radar import get_overnight_market_radar, get_stock_theme_alignment_score
    from execution.order_flow import ExecutionStrengthEngine, compute_v_ref_1m
except ImportError:
    from indicators import (
        calculate_all_60m_indicators,
        calculate_daily_tema_deadcross,
        calculate_day3_m_line,
        calculate_daily_ma3_5_gc_m3_line,
        check_daily_ma3_5_eligible,
        calculate_pred_volume_ratio,
        calculate_120t_tema_indicators,
        calculate_1m_tema_indicators,
        calculate_2m_tema_indicators,
    )
    from strategy import ThemeGate60mStrategy, TradeOrder, StrategyState, PositionTracker
    from overnight_market_radar import get_overnight_market_radar, get_stock_theme_alignment_score
    from order_flow import ExecutionStrengthEngine, compute_v_ref_1m

# 2) 실전 API(KiwoomRealClient)가 참조하는 real trading/config.py를 sys.modules['config']에 확정 바인딩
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
    logging.error(f"❌ 실전 API 어댑터(RealAPIAdapter) 로드 실패: {e}", exc_info=True)
    HAS_REAL_API = False

try:
    from websocket_client import KiwoomWebSocketClient
    HAS_WS_CLIENT = True
except Exception as e:
    logging.warning(f"⚠️ 실시간 조건검색 웹소켓(KiwoomWebSocketClient) 로드 실패: {e}")
    HAS_WS_CLIENT = False

# 로깅 (콘솔 + 일별 로그 파일 자동 영구 기록 — 선행 모듈의 basicConfig 유무와 무관하게 파일 핸들러 강제 바인딩)
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
DAILY_LOG_PATH = os.path.join(LOG_DIR, f"trading_bot_{datetime.now().strftime('%Y%m%d')}.log")

_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)
_log_formatter = logging.Formatter('[%(asctime)s] [%(levelname)s] %(message)s')

if not any(isinstance(h, logging.FileHandler) and os.path.abspath(getattr(h, 'baseFilename', '')) == os.path.abspath(DAILY_LOG_PATH) for h in _root_logger.handlers):
    _fh = logging.FileHandler(DAILY_LOG_PATH, encoding="utf-8")
    _fh.setFormatter(_log_formatter)
    _root_logger.addHandler(_fh)

if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in _root_logger.handlers):
    _sh = logging.StreamHandler(sys.stdout)
    _sh.setFormatter(_log_formatter)
    _root_logger.addHandler(_sh)

logger = logging.getLogger("ThemeGateHoldingsBot")

def get_market_session() -> tuple[bool, str, str]:
    """
    현재 시장 운영 세션 반환: (is_active, session_name, exchange_hint)
    
    세션 정의 (2026년 9월 KRX 애프터마켓 도입 반영):
    1. NXT 프리마켓:    평일 08:00 ~ 08:50 (거래소: NXT, 지정가 전용)
    2. KRX 정규장:      평일 09:00 ~ 15:30 (거래소: KRX, 시장가/지정가)
    3. NXT 애프터마켓:  평일 15:40 ~ 16:00 (거래소: NXT, 지정가 전용)
    4. 통합 애프터마켓: 평일 16:00 ~ 20:00 (KRX·NXT 구분 없이 보통주 실시간 접속매매, 지정가 전용)
    
    비운영/준비 시간:
    - 08:50 ~ 09:00: 정규장 개장 준비시간 (주문 차단)
    - 15:30 ~ 15:40: 애프터마켓 전환 준비시간 (주문 차단)
    - 20:00 ~ 익일 08:00 및 주말: 야간/휴장 (주문 차단)
    """
    now = datetime.now()
    # 주말(토요일=5, 일요일=6)
    if now.weekday() >= 5:
        return False, "주말(휴장)", "NONE"
        
    cur_t = now.time()
    
    # 1. NXT 프리마켓 (08:00 ~ 08:50)
    if dtime(8, 0, 0) <= cur_t < dtime(8, 50, 0):
        return True, "NXT 프리마켓(08:00~08:50)", "NXT"
        
    # 2. KRX 정규장 (09:00 ~ 15:30)
    if dtime(9, 0, 0) <= cur_t <= dtime(15, 30, 0):
        return True, "KRX 정규장(09:00~15:30)", "KRX"
        
    # 3. NXT 조기 애프터마켓 (15:40 ~ 16:00)
    if dtime(15, 40, 0) <= cur_t < dtime(16, 0, 0):
        return True, "NXT 애프터마켓(15:40~16:00)", "NXT"

    # 4. 통합 애프터마켓 (16:00 ~ 20:00 — KRX·NXT 구분 없이 실시간 접속매매)
    if dtime(16, 0, 0) <= cur_t < dtime(20, 0, 0):
        return True, "통합 애프터마켓(16:00~20:00)", "AFTER"
        
    # 준비 및 차단 시간대
    if dtime(8, 50, 0) <= cur_t < dtime(9, 0, 0):
        return False, "정규장 개장 준비시간(08:50~09:00)", "NONE"
    elif dtime(15, 30, 0) < cur_t < dtime(15, 40, 0):
        return False, "애프터마켓 전환 준비시간(15:30~15:40)", "NONE"
    else:
        return False, "야간/장마감(주문차단)", "NONE"

def is_market_open() -> bool:
    """시장 운영 여부 (NXT 프리/애프터 및 KRX 정규장 포함)"""
    is_active, _, _ = get_market_session()
    return is_active

def get_session_volume_target() -> tuple[float, str]:
    """
    ⚡ [세션별 차등 거래량 기준]:
    - NXT 프리마켓 (08:00 ~ 08:50): 전일 대비 1.5%
    - KRX 정규장   (09:00 ~ 15:30): 전일 대비 3.0%
    - 조기 애프터  (15:40 ~ 16:00): 전일 대비 1.0% (NXT)
    - 통합 애프터  (16:00 ~ 20:00): 전일 대비 1.0% (KRX+NXT 통합)
    """
    cur_t = datetime.now().time()
    if dtime(8, 0, 0) <= cur_t < dtime(8, 50, 0):
        return 1.5, "NXT 프리마켓(1.5%)"
    elif dtime(15, 40, 0) <= cur_t < dtime(16, 0, 0):
        return 1.0, "NXT 조기애프터(1.0%)"
    elif dtime(16, 0, 0) <= cur_t < dtime(20, 0, 0):
        return 1.0, "통합 애프터마켓(1.0%)"
    else:
        return 3.0, "KRX 정규장(3.0%)"

def get_krx_tick_size(price: float) -> int:
    """한국거래소 호가 단위 반환"""
    if price is None or np.isnan(price) or price <= 0:
        return 1
    if price < 2000: return 1
    elif price < 5000: return 5
    elif price < 20000: return 10
    elif price < 50000: return 50
    elif price < 200000: return 100
    elif price < 500000: return 500
    else: return 1000

def align_to_tick(price: float) -> int:
    """한국거래소 및 대체거래소 호가 단위 정렬"""
    if price is None or np.isnan(price) or price <= 0:
        return 0
    tick = get_krx_tick_size(price)
    return int((int(price) // tick) * tick)

def get_smart_buy_price(price: float) -> int:
    """
    ⚡ [실전 호가 역선택 방지 스마트 지정가 산출 (+1~2호가 공격적 지정가, 상한 슬리피지 +0.3% 제한)]
    진짜 급등하는 대장주가 돌파 순간 1~2호가 위로 튀어 미체결('Ghost Lock')되는 현상을 원천 방지하고,
    힘없이 밀리는 가짜 돌파만 체결되는 역선택(Adverse Selection)을 차단합니다.
    """
    base_p = align_to_tick(price)
    if base_p <= 0:
        return 0
    tick = get_krx_tick_size(base_p)
    if (tick * 2) / base_p <= 0.003:
        return base_p + (tick * 2)
    elif tick / base_p <= 0.0035:
        return base_p + tick
    return base_p


def get_smart_sell_price(price: float, best_bid: float = 0.0) -> int:
    """
    NXT 지정가 매도 체결률 확보용 스마트 지정가 산출 (-1~2호가 공격적 지정가, 상한 슬리피지 -0.3% 이내)
    """
    ref_p = best_bid if best_bid and best_bid > 0 else price
    base_p = align_to_tick(ref_p)
    if base_p <= 0:
        return 0
    tick = get_krx_tick_size(max(1, base_p - 1))
    if (tick * 2) / base_p <= 0.003:
        return max(tick, base_p - (tick * 2))
    elif tick / base_p <= 0.0035:
        return max(tick, base_p - tick)
    return base_p


class BigOrderStreakTracker:
    """
    👑 [대표님 비기]: 실시간 순간체결대금 3,000만 원 이상 매수 연속 체결(세력 입성) 추적기
    - 단일 체결대금 = 체결가 * 순간체결량 >= 30,000,000원 (3천만 원 이상)
    - 매도호가를 위로 긁어먹는 적극적 매수 체결(빨간 체결) 기준
    - 직전 3천만+ 체결 이후 5.0초 이내에 연달아 터지면 streak + 1 연속 카운팅!
    - 5초 초과 시 streak 0 리셋
    """
    def __init__(self, threshold_won: float = 30_000_000.0, streak_window_sec: float = 5.0):
        self.threshold_won = threshold_won
        self.streak_window_sec = streak_window_sec
        self.streaks: dict[str, dict] = {}
        self._lock = threading.Lock()

    def on_tick(self, code: str, current_price: float, tick_qty: int, is_buy_tick: bool = True, chegyul_gangdo: float = 0.0) -> int:
        amt = current_price * tick_qty
        now_ts = time.time()
        
        with self._lock:
            info = self.streaks.setdefault(code, {
                'streak': 0,
                'last_ts': 0.0,
                'last_amt': 0.0,
                'gangdo': 0.0,
                'total_big_amt': 0.0
            })
            
            # 3,000만 원 이상 매수 체결 발생!
            if amt >= self.threshold_won and is_buy_tick:
                if now_ts - info['last_ts'] <= self.streak_window_sec:
                    info['streak'] += 1
                else:
                    info['streak'] = 1  # 신규 연속 체결 시작
                    
                info['last_ts'] = now_ts
                info['last_amt'] = amt
                info['gangdo'] = chegyul_gangdo
                info['total_big_amt'] += amt
                return info['streak']
            else:
                if now_ts - info['last_ts'] > self.streak_window_sec:
                    info['streak'] = 0
                return info['streak']

    def get_streak(self, code: str) -> int:
        now_ts = time.time()
        with self._lock:
            info = self.streaks.get(code)
            if not info:
                return 0
            if now_ts - info.get('last_ts', 0.0) > self.streak_window_sec:
                info['streak'] = 0
            return info['streak']

    def get_info(self, code: str) -> dict:
        now_ts = time.time()
        with self._lock:
            info = self.streaks.get(code, {})
            streak = info.get('streak', 0)
            if now_ts - info.get('last_ts', 0.0) > self.streak_window_sec:
                streak = 0
            return {
                'streak': streak,
                'last_amt': info.get('last_amt', 0.0),
                'gangdo': info.get('gangdo', 0.0),
                'total_big_amt': info.get('total_big_amt', 0.0)
            }


class SafeHoldingsThemeGateBot:
    BOT_ENTRY_MODES = (
        "1M_SMA120_CROSS",
        "1M_TEMA20_120_GC",
        "1M_TEMA5_20_GATE_HIGH",
        "2M_TEMA60_120",
        "2M_OPEN3M",
        "1M_TEMA60_120",
        "STAGE1_5M_ANCHOR",
        "STAGE1_M3_BREAKOUT",
        "STAGE2_120T_GATE",
        "120T_SMA",
        "120T_TEMA",
        "120T_ROTATION",
        "10M_TEMA",
        "3M_TEMA",
        "1M_TEMA",
    )

    def __init__(
        self,
        is_real: bool = True,
        dry_run: bool = False,
        condition_name: str = "Traiding,traiding,Traiding1,traiding1",
        enable_ws: bool = True,
        min_overlap: int = 2,
        fixed_qty: int = 2,
        min_cond_stay_sec: float = 30.0,
        watchlist_file: str = "",
        watchlist_codes: Optional[list[str]] = None,
        auto_top5_upgrade: bool = True,
    ):
        """
        is_real: 키움 실전 API 연동 여부
        dry_run: True이면 신호는 계산하되 실제 주문 전송만 건너뜀 (안전 모의 테스트용)
        condition_name: 키움 실시간 조건검색식 이름 (빈 문자열이면 조건검색 미사용 · 시세전용 웹소켓 가동)
        enable_ws: 키움 웹소켓(0B 체결 / 0D 호가 / 조건검색) 수신 데몬 활성화 여부
        min_overlap: 신규 매수 허용 최소 조건식 중복 포착 수 (기본 2 = 중복 4·3·2순 Top10 엄선)
        fixed_qty: 고정 매수 수량 (기본값: 2주, 계좌 예수금 조회 TR 생략)
        min_cond_stay_sec: 조건식 최소 연속 체류 인증 시간(초, 기본 30초 — 1~5초 휩소 들락날락 차단)
        watchlist_file: 조건검색 대신 감시할 관심종목 JSON/CSV 경로 (예: execution/top5_volatile_watchlist.json)
        watchlist_codes: 직접 지정할 관심종목 코드 리스트 (최대 5개)
        auto_top5_upgrade: 평일 정규장 마감 후(15:32+) 자동으로 Top 5 관심종목 업그레이드 실행 여부
        """
        self.dry_run = dry_run
        self.condition_name = condition_name or ""
        self.fixed_qty = fixed_qty
        self.min_cond_stay_sec = max(0.0, float(min_cond_stay_sec))
        self.watchlist_file = str(watchlist_file or "").strip()
        self._explicit_watchlist_codes = [self._normalize_stock_code(c) for c in (watchlist_codes or []) if c]
        self._watchlist_mtime: float = 0.0
        self.watchlist_picks: dict[str, dict] = {}
        self.is_watchlist_mode: bool = bool(self.watchlist_file or self._explicit_watchlist_codes)
        self.auto_top5_upgrade: bool = bool(auto_top5_upgrade)
        self._auto_top5_upgrade_time: dtime = dtime(15, 32, 0)
        self._last_top5_auto_upgrade_date = None
        self._last_top5_upgrade_attempt_ts: float = 0.0
        # 조건식 중복 포착 집계: 4개 조건식 체류 인증 중복 4·3·2 순으로 나열하여 09:30 기준 Top10 엄선
        self.condition_total = max(1, len({n.strip() for n in str(self.condition_name).split(',') if n.strip()}))
        self.min_overlap = max(1, min(int(min_overlap), self.condition_total))
        self.enable_ws = enable_ws and HAS_WS_CLIENT
        if is_real and not HAS_REAL_API:
            logger.error("❌ [치명적 오류] 실전 계좌 전용 봇(holdings_bot.bat)에서 키움 실전 API(RealAPIAdapter) 로드에 실패했습니다.")
            logger.error("   가상/시뮬레이션 모드로 임의 전환하지 않고 안전 종료합니다. (.env 및 키움 실전 API 설정을 확인하세요)")
            sys.exit(1)

        self.is_real = is_real and HAS_REAL_API

        logger.info("==================================================")
        if self.dry_run:
            wl_tag = "관심종목 Top5(조건검색 제외)" if self.is_watchlist_mode else "09:30 조건검색 Top10(중복 4·3·2순)"
            logger.info(f" 🛡️ [실전 계좌 연동 + 모의 안전 모드(DRY-RUN)] 실계좌 잔고 + {wl_tag} 감시 (주문 미전송)")
        elif self.is_real:
            qty_tag = f"고정 {self.fixed_qty}주 실전 매매 (예수금 TR 생략)" if self.fixed_qty > 0 else "예수금 100% 매매"
            src_tag = (
                f"🎯 AI 선별 관심종목 Top5({os.path.basename(self.watchlist_file) or '직접지정'}, 조건검색 미사용)"
                if self.is_watchlist_mode
                else f"실시간 조건검색({self.condition_name}) 중복 4·3·2순 Top10 엄선"
            )
            logger.info(
                f" 🚀 [키움 실전 계좌 거래 모드] {qty_tag} + {src_tag} + 1분봉 SMA(120<60,40 -> 1>120/5>120) 매수 / 하이브리드 익절(TEMA60·기준/세력 + SMA40-120)"
            )
        else:
            logger.info(" 🧪 [시뮬레이션 모드] 가상 데이터 모드")
        logger.info("==================================================")
        
        if self.is_real:
            self.api = RealAPIAdapter()
        else:
            self.api = None
            
        self.strategies: dict[str, ThemeGate60mStrategy] = {}
        self.active_holdings: dict = {}
        self.condition_picks: dict[str, dict] = {}
        self.condition_lock = threading.Lock()
        self.condition_wakeup_event = threading.Event()
        self.condition_init_event = threading.Event()
        self.top10_cutoff_time: dtime = dtime(9, 30, 0)
        self.top10_locked: bool = False
        self.locked_top10_picks: list[dict] = []
        self.locked_top10_codes: set[str] = set()
        self._bot_start_ts: float = time.time()
        self.ws_client = None
        self.ws_thread: Optional[threading.Thread] = None
        self.pending_buy_orders: dict[str, dict] = {}
        self.pending_sell_orders: dict[str, dict] = {}
        self._last_account_refresh_time: float = 0.0  # 🏛️ 키움 계좌 TR(초당 3회 제한) 방어용 캐시 타임스탬프
        self._cached_real_holdings: dict = {}
        self._cached_cash: float = 0.0
        self._m60_cache: dict[str, tuple[float, int, pd.DataFrame]] = {}   # 60분봉 단기 캐시 (20초 TTL / 시간 경계 갱신)
        self._m1_cache: dict[str, tuple[float, tuple[int, int], pd.DataFrame]] = {}  # 1분봉 단기 캐시 (1.5~6초 TTL / 분 경계 즉시 갱신)
        self._m2_cache: dict[str, tuple[float, tuple[int, int], pd.DataFrame]] = {}  # 2분봉 단기 캐시 (1.5~6초 TTL / 2분 경계 즉시 갱신)
        self._m3_cache: dict[str, tuple[float, pd.DataFrame]] = {}          # 3분봉 단기 캐시
        self._daily_cache: dict[str, tuple[float, pd.DataFrame]] = {}       # 일봉 단기 캐시 (60초 TTL)
        self._v_ref_1m_cache: dict[str, float] = {}                         # 1분봉 기준 거래대금(V_ref_1m) 캐시
        self._ka10003_seeded_codes: set[str] = set()                        # ka10003 초기 워밍업 1회 완료 종목
        self._ka10003_warmup_lock = threading.Lock()
        self._ka10003_warmup_queue: list[str] = []
        self._ka10003_worker_running: bool = False
        self._last_ws_session_exchange: str = ""
        self._last_idle_scan_ts: float = 0.0                                 # 보유 중 비활성 후보 순환 평가 타임스탬프
        self.sold_cooldowns: dict[str, float] = {}  # 매도 직후 재진입 냉각 쿨다운 (익절 5초 / 손절 120초)
        self.canceled_buy_guard: dict[str, dict] = {}  # 15초 미체결 취소 후 60초간 취소 지정가 이상 추격 재진입 차단
        self.account_realized_pnl_pct_today: float = 0.0  # 당일 계좌 전체 누적 실현손익 (%)
        self._intraday_refresh_marks_done: set[str] = set()  # 장중 Top5 동적 교체 완료 시각 마크
        self.completed_trades_today: int = 0          # 당일 매도 완료 횟수
        self.current_trading_date = datetime.now().date()
        self.m5_anchors: dict[str, dict] = {}        # 🎯 첫 5분봉 앵커 캐시
        self.base_holdings_qty: dict[str, int] = {}   # 🛡️ 계좌 기존 보유/관종 1주 마커 수량 (매도 시 절대 보존)
        self.focus_stock_code: Optional[str] = None   # 🎯 현재 보유/주문 집중 중인 1종목 코드 (매도 완료 시 즉시 해제)
        self.sticky_leader: Optional[dict] = None     # 🏆 직전 매도 종목 정보
        self.stock_wave_context: dict[str, dict] = {} # 🌊 당일 종목별 파동·손익 영속 컨텍스트
        self._live_tick_prices: dict[str, dict] = {} # ⚡ 웹소켓 0B 실시간 체결 현재가 캐시 (price, ts)
        # 👑 실시간 순간체결대금 3,000만 원 이상 매수 연속 체결 추적기 & 근본 RVP 체결강도 엔진
        self.big_order_tracker = BigOrderStreakTracker(threshold_won=30_000_000.0, streak_window_sec=5.0)
        self.strength_engine = ExecutionStrengthEngine()
        self.dryrun_stats: dict[str, Any] = {
            'initial_seed': 0.0,
            'virtual_cash': 0.0,
            'realized_net_pnl': 0.0,
            'wins': 0,
            'losses': 0,
            'trades': 0,
            'log_path': os.path.join(CURRENT_DIR, "dryrun_trade_history.log")
        }
        self.stock_name_cache: dict[str, str] = {
            '035900': 'JYP Ent.',
            '052260': '현대바이오랜드',
            '138360': '앤로보틱스',
            '263750': '펄어비스',
            '263860': '지니언스',
            '281820': '케이씨텍',
            '386380': '스카이랩스',
            '393210': '토마토시스템',
            '411080': '샌즈랩',
            '425040': '티이엠씨',
            '476830': '알지노믹스',
        }

        if self.is_watchlist_mode:
            self._reload_watchlist(force=True)

        if self.is_real and self.enable_ws:
            self._start_condition_ws_daemon()

    @staticmethod
    def _normalize_stock_code(code: str) -> str:
        """종목코드 정규화 (_AL/_NX 및 선행 'A' 1글자만 제거하여 6자리 영문/숫자 코드 보존)"""
        clean_code = str(code or "").replace("_AL", "").replace("_NX", "").strip()
        if clean_code.startswith("A") and len(clean_code) == 7:
            clean_code = clean_code[1:]
        if clean_code.isdigit() and len(clean_code) < 6:
            clean_code = clean_code.zfill(6)
        return clean_code

    def _compute_cond_pick_metrics(self, pick: dict, now_ts: Optional[float] = None) -> dict:
        """
        종목의 조건식별 체류시간·인증중복(confirmed_overlap)·현재유지(active_overlap)·들락날락(churn_count) 동적 산출
        - 연속 min_cond_stay_sec(기본 30초) 이상 또는 누적 1.5배(45초) 이상 유지된 조건만 인증(confirmed)
        - 인증된 조건은 이후 주가 눌림(하락) 중 조건식을 일시 이탈('D')하더라도 confirmed_overlap 유지
        """
        cur_ts = float(now_ts if now_ts is not None else time.time())
        min_stay = max(0.0, float(getattr(self, 'min_cond_stay_sec', 30.0)))
        cum_stay_req = min_stay * 1.5
        cond_stats = pick.get('cond_stats')

        if not isinstance(cond_stats, dict):
            ov = int(pick.get('overlap', len(pick.get('seen_conds', [])) or 0))
            act = int(pick.get('active_overlap', ov))
            return {
                'confirmed_conds': list(pick.get('confirmed_conds', pick.get('seen_conds', []))),
                'confirmed_overlap': ov,
                'active_overlap': act,
                'seen_overlap': len(pick.get('seen_conds', [])) or ov,
                'total_stay_sec': float(pick.get('total_stay_sec', 0.0) or 0.0),
                'churn_count': int(pick.get('churn_count', 0) or 0),
                'durability_score': float(pick.get('durability_score', 0.0) or 0.0),
            }

        confirmed_conds = []
        active_cnt = 0
        total_stay = 0.0
        total_churn = 0
        for cname, st in cond_stats.items():
            is_act = bool(st.get('is_active', False))
            live_sec = max(0.0, cur_ts - float(st.get('active_since', cur_ts) or cur_ts)) if is_act else 0.0
            accum_sec = float(st.get('accum_stay_sec', 0.0) or 0.0)
            c_total = accum_sec + live_sec
            is_conf = bool(st.get('confirmed', False)) or (live_sec >= min_stay) or (c_total >= cum_stay_req)
            if is_act:
                active_cnt += 1
            if is_conf:
                confirmed_conds.append(cname)
            total_stay += c_total
            total_churn += int(st.get('churn_count', 0) or 0)

        confirmed_conds.sort()
        durability = total_stay - (total_churn * 30.0)
        return {
            'confirmed_conds': confirmed_conds,
            'confirmed_overlap': len(confirmed_conds),
            'active_overlap': active_cnt,
            'seen_overlap': len(cond_stats),
            'total_stay_sec': total_stay,
            'churn_count': total_churn,
            'durability_score': durability,
        }

    def _on_condition_insert(self, code: str, cond_name: str = ""):
        """키움 실시간 조건검색(Traiding, traiding, Traiding1, traiding1) 편입 콜백 (최소 체류시간 인증 기반 중복 4·3·2순 Top10)"""
        clean_code = self._normalize_stock_code(code)
        if not clean_code.isalnum() or len(clean_code) != 6 or clean_code == "000000":
            return

        # 09:30 정각 이후에는 이미 확정된 Top 10 외 신규 조건검색 유입 차단
        self._maybe_lock_top10()
        if getattr(self, 'top10_locked', False) and clean_code not in getattr(self, 'locked_top10_codes', set()):
            logger.debug(f"🔒 [09:30 Top10 확정 이후 제외] {clean_code} ({cond_name}) 신규 편입 무시")
            return

        effective_cond = cond_name.strip() if cond_name and cond_name.strip() else "Traiding"
        now_ts = time.time()
        min_stay = max(0.0, float(getattr(self, 'min_cond_stay_sec', 30.0)))

        with self.condition_lock:
            is_new_stock = clean_code not in self.condition_picks
            existing = self.condition_picks.get(clean_code, {})
            if not isinstance(existing, dict):
                existing = {}

            cond_stats = {k: dict(v) for k, v in (existing.get('cond_stats') or {}).items()}
            is_new_cond_for_stock = effective_cond not in cond_stats
            st = cond_stats.get(effective_cond)
            is_reentry_bounce = False

            if st is None:
                st = {
                    'is_active': True,
                    'first_seen': now_ts,
                    'active_since': now_ts,
                    'accum_stay_sec': 0.0,
                    'max_cont_sec': 0.0,
                    'confirmed': (min_stay <= 0.0),
                    'churn_count': 0,
                }
            else:
                if not st.get('is_active', False):
                    # 이탈('D') 후 재편입('I') → 들락날락(churn) 카운트 증가
                    st['churn_count'] = int(st.get('churn_count', 0) or 0) + 1
                    st['is_active'] = True
                    st['active_since'] = now_ts
                    is_reentry_bounce = True
                else:
                    live_sec = max(0.0, now_ts - float(st.get('active_since', now_ts) or now_ts))
                    st['max_cont_sec'] = max(float(st.get('max_cont_sec', 0.0) or 0.0), live_sec)
                    if live_sec >= min_stay or (float(st.get('accum_stay_sec', 0.0) or 0.0) + live_sec) >= min_stay * 1.5:
                        st['confirmed'] = True
            cond_stats[effective_cond] = st

            active_conds = sorted(c for c, s in cond_stats.items() if s.get('is_active'))
            seen_conds = sorted(cond_stats.keys())
            pick_obj = {
                'code': clean_code,
                'name': self.stock_name_cache.get(clean_code, existing.get('name', '')),
                'cond_names': active_conds,
                'seen_conds': seen_conds,
                'cond_stats': cond_stats,
                'day_val_eok': float(existing.get('day_val_eok', 0.0) or 0.0),
                'captured_at': existing.get('captured_at', now_ts),
                'last_update': now_ts,
            }
            metrics = self._compute_cond_pick_metrics(pick_obj, now_ts=now_ts)
            pick_obj['confirmed_conds'] = metrics['confirmed_conds']
            pick_obj['confirmed_overlap'] = metrics['confirmed_overlap']
            pick_obj['overlap'] = metrics['confirmed_overlap']
            pick_obj['active_overlap'] = metrics['active_overlap']
            pick_obj['seen_overlap'] = metrics['seen_overlap']
            pick_obj['total_stay_sec'] = metrics['total_stay_sec']
            pick_obj['churn_count'] = metrics['churn_count']
            pick_obj['durability_score'] = metrics['durability_score']
            cond_label = ", ".join(metrics['confirmed_conds'] or seen_conds)
            pick_obj['target_tag'] = (
                f"🔔확정중복{metrics['confirmed_overlap']}/{self.condition_total}"
                f"(활성{metrics['active_overlap']}·{cond_label})"
            )
            self.condition_picks[clean_code] = pick_obj

        cached_nm = self.stock_name_cache.get(clean_code, f"종목_{clean_code}")
        min_ov = int(getattr(self, 'min_overlap', 2))
        seen_ov = len(seen_conds)
        conf_ov = metrics['confirmed_overlap']

        if is_new_stock:
            logger.info(
                f"🔔 [조건검색 포착·체류검증 시작] [{cached_nm}({clean_code})] ({effective_cond}) "
                f"➔ {min_stay:.0f}초 연속 유지 + 중복 {min_ov}개↑ 인증 시 Top10 편입 (1분봉 SMA120/하이브리드 감시)"
            )
        elif is_reentry_bounce:
            logger.debug(
                f"🔁 [조건식 재편입(들락날락 {metrics['churn_count']}회)] [{cached_nm}({clean_code})] "
                f"'{effective_cond}' 재진입 (인증중복 {conf_ov}/{self.condition_total}, 누적체류 {metrics['total_stay_sec']:.0f}초)"
            )
        elif is_new_cond_for_stock and seen_ov >= min_ov:
            logger.info(
                f"🔥 [조건식 다중 포착 관찰(포착 {seen_ov}/{self.condition_total} · 확정 {conf_ov}/{self.condition_total})] "
                f"[{cached_nm}({clean_code})] '{effective_cond}' 추가 ➔ {min_stay:.0f}초 체류 인증 후 4·3·2순 Top10 반영"
            )
        if conf_ov >= min_ov and (is_new_stock or is_new_cond_for_stock):
            self.condition_wakeup_event.set()

    def _on_condition_delete(self, code: str, cond_name: str = ""):
        """키움 실시간 조건검색 이탈('D') 콜백: 해당 조건식 체류시간 정산 및 인증여부 확정 (이미 30초+ 인증된 조건은 하락 보호 유지)"""
        clean_code = self._normalize_stock_code(code)
        effective_cond = cond_name.strip() if cond_name else ""
        now_ts = time.time()
        min_stay = max(0.0, float(getattr(self, 'min_cond_stay_sec', 30.0)))

        with self.condition_lock:
            pick = self.condition_picks.get(clean_code)
            if isinstance(pick, dict) and effective_cond:
                cond_stats = pick.get('cond_stats')
                if isinstance(cond_stats, dict) and effective_cond in cond_stats:
                    st = cond_stats[effective_cond]
                    if st.get('is_active', False):
                        session_sec = max(0.0, now_ts - float(st.get('active_since', now_ts) or now_ts))
                        st['accum_stay_sec'] = float(st.get('accum_stay_sec', 0.0) or 0.0) + session_sec
                        st['max_cont_sec'] = max(float(st.get('max_cont_sec', 0.0) or 0.0), session_sec)
                        if session_sec >= min_stay or st['accum_stay_sec'] >= min_stay * 1.5:
                            st['confirmed'] = True
                        st['is_active'] = False
                        st['active_since'] = 0.0
                    pick['cond_names'] = sorted(c for c, s in cond_stats.items() if s.get('is_active'))
                    metrics = self._compute_cond_pick_metrics(pick, now_ts=now_ts)
                    pick['confirmed_conds'] = metrics['confirmed_conds']
                    pick['confirmed_overlap'] = metrics['confirmed_overlap']
                    pick['overlap'] = metrics['confirmed_overlap']
                    pick['active_overlap'] = metrics['active_overlap']
                    pick['total_stay_sec'] = metrics['total_stay_sec']
                    pick['churn_count'] = metrics['churn_count']
                    pick['durability_score'] = metrics['durability_score']
                    pick['last_update'] = now_ts
                elif effective_cond in pick.get('cond_names', []):
                    remaining = [c for c in pick['cond_names'] if c != effective_cond]
                    pick['cond_names'] = remaining
                    pick['active_overlap'] = len(remaining)
                    pick['last_update'] = now_ts
        logger.debug(f"🔕 [실시간 조건검색 이탈] 종목코드: {clean_code} 조건식: {effective_cond or '-'} (체류시간 정산 완료)")

    def get_condition_overlap(self, code: str) -> int:
        """해당 종목이 4가지 조건검색식 중 최소 체류시간을 통과해 인증된 중복 조건식 수 반환 (0 = 미인증/미포착)"""
        now_ts = time.time()
        with self.condition_lock:
            pick = self.condition_picks.get(code)
            if isinstance(pick, dict):
                return int(self._compute_cond_pick_metrics(pick, now_ts=now_ts)['confirmed_overlap'])
            return len(pick) if pick else 0

    def _select_top10_condition_picks(self) -> list[dict]:
        """
        최소 체류시간 인증 완료 종목 중 아래 우선순위로 정예 Top 10 엄선:
        ① confirmed_overlap (4 → 3 → 2)
        ② 현재 이탈하지 않고 살아있는 active_overlap
        ③ 누적 체류시간 합계(total_stay_sec) - 들락날락(churn_count * 30초) 페널티
        """
        if getattr(self, 'top10_locked', False):
            return [dict(p) for p in getattr(self, 'locked_top10_picks', [])]

        now_ts = time.time()
        min_ov = max(2, int(getattr(self, 'min_overlap', 2)))
        with self.condition_lock:
            raw_picks = [dict(p) for p in self.condition_picks.values() if isinstance(p, dict)]

        eligible = []
        for p in raw_picks:
            m = self._compute_cond_pick_metrics(p, now_ts=now_ts)
            if m['confirmed_overlap'] >= min_ov:
                enriched = dict(p)
                enriched['confirmed_conds'] = m['confirmed_conds']
                enriched['confirmed_overlap'] = m['confirmed_overlap']
                enriched['overlap'] = m['confirmed_overlap']
                enriched['active_overlap'] = m['active_overlap']
                enriched['total_stay_sec'] = m['total_stay_sec']
                enriched['churn_count'] = m['churn_count']
                enriched['durability_score'] = m['durability_score']
                cond_label = ", ".join(m['confirmed_conds'] or p.get('seen_conds', []))
                enriched['target_tag'] = (
                    f"🔔확정중복{m['confirmed_overlap']}/{self.condition_total}"
                    f"(활성{m['active_overlap']}·체류{m['total_stay_sec']:.0f}s·재이탈{m['churn_count']})"
                    f"[{cond_label}]"
                )
                eligible.append(enriched)

        eligible.sort(
            key=lambda x: (
                int(x['confirmed_overlap']),
                int(x['active_overlap']),
                round(float(x['durability_score']), 3),
                float(x.get('day_val_eok', 0.0)),
                -float(x.get('captured_at', 0.0)),
            ),
            reverse=True,
        )
        return eligible[:10]

    def _maybe_lock_top10(self, now_t: Optional[dtime] = None):
        """09:30:00 도달 시 체류 인증 완료된 조건검색 중복 4·3·2순 Top 10 확정 락온 (이후 신규 잡주 편입 차단)"""
        if getattr(self, 'top10_locked', False):
            return
        cur_t = now_t or datetime.now().time()
        cutoff = getattr(self, 'top10_cutoff_time', dtime(9, 30, 0))
        if cur_t < cutoff:
            return

        init_evt = getattr(self, 'condition_init_event', None)
        uptime = time.time() - float(getattr(self, '_bot_start_ts', 0.0) or 0.0)
        if init_evt is not None and not init_evt.is_set() and uptime < 8.5 and not self.condition_picks:
            return

        top10 = self._select_top10_condition_picks()
        min_stay = max(0.0, float(getattr(self, 'min_cond_stay_sec', 30.0)))
        # 장중 늦은 재시작 직후(<min_stay+5초)에는 모든 조건식 초기 편입 종목들이 최소 체류 시간을 채울 때까지 대기
        if self.condition_picks and min_stay > 0 and uptime < (min_stay + 5.0):
            return
        # 09:30 이후라도 선정된 Top 10이 비어있다면(웹소켓 재연결 직후/체류 인증 대기 등) 빈 리스트로 영구 락온하지 않고 대기
        if not top10:
            return

        self.locked_top10_picks = top10
        self.locked_top10_codes = {p['code'] for p in top10}
        self.top10_locked = True
        summary = ", ".join(
            f"{self.get_stock_name(p['code'])}({p['code']}:확정{p.get('confirmed_overlap', 0)}/활성{p.get('active_overlap', 0)}·체류{p.get('total_stay_sec', 0.0):.0f}s·들락{p.get('churn_count', 0)})"
            for p in top10
        ) or "체류인증 중복2+ 포착종목 없음"
        logger.info(
            f"🔒 [09:30 조건검색 Top10 최종 확정 락온] 체류인증 중복 4·3·2순 {len(top10)}개 엄선 완료 "
            f"(신규 포착 마감 ➔ 120틱 단순 5-40 골든크로스 대기): [{summary}]"
        )

    def get_5m_anchor(self, code: str, df_60m: Optional[pd.DataFrame], df_daily: Optional[pd.DataFrame], tick_close: float) -> dict:
        """
        09:00~09:05 첫 5분봉의 시가(open_5m), 저가(low_5m), 고가(high_5m) 반환 및 캐싱.
        - 09:05 정각 이후에는 고정 앵커로 확정 보존.
        - API 5분봉(get_5m_candles) 조회 시 당일 09:00 첫 5분봉 캔들 추출.
        - 부재 시 당일 일봉 시가(day_open) 및 저가 기반 백업.
        """
        clean_code = str(code).replace("_AL", "").replace("_NX", "").lstrip("A").strip().zfill(6)
        if clean_code in self.m5_anchors:
            cached = self.m5_anchors[clean_code]
            if cached.get('locked', False):
                return cached

        now_t = datetime.now().time()
        today_str = datetime.now().strftime("%Y-%m-%d")
        today_nodash = datetime.now().strftime("%Y%m%d")

        anchor = {'open': 0.0, 'low': 0.0, 'high': 0.0, 'locked': False}

        # 1) API 5분봉 직접 조회 시도 (_convert_raw_candles_to_df가 time을 index로 변환하므로 DatetimeIndex 우선 확인)
        if self.is_real and self.api and hasattr(self.api, 'get_5m_candles'):
            try:
                df_5m = self.api.get_5m_candles(clean_code)
                if df_5m is not None and not df_5m.empty:
                    df_today = pd.DataFrame()
                    if isinstance(df_5m.index, pd.DatetimeIndex):
                        idx_str = df_5m.index.strftime("%Y%m%d")
                        df_today = df_5m[idx_str == today_nodash]
                    else:
                        date_col = 'date' if 'date' in df_5m.columns else ('time' if 'time' in df_5m.columns else None)
                        if date_col:
                            s_date = df_5m[date_col].astype(str)
                            df_today = df_5m[s_date.str.contains(today_str) | s_date.str.contains(today_nodash)]
                    if not df_today.empty:
                        first_bar = df_today.iloc[0]
                        anchor['open'] = float(first_bar.get('open', 0.0) or 0.0)
                        anchor['low'] = float(first_bar.get('low', 0.0) or 0.0)
                        anchor['high'] = float(first_bar.get('high', 0.0) or 0.0)
            except Exception as e:
                logger.debug(f"5분봉 앵커 조회 예외 ({clean_code}): {e}")

        # 2) Fallback: 금일 캔들이 실제로 존재할 때만 당일 일봉/60분봉 활용 (전일 저가 오인 방지!)
        has_today_bar = False
        if anchor['open'] > 0:
            has_today_bar = True
        else:
            day_open = 0.0
            day_low = 0.0
            day_high = 0.0
            if df_daily is not None and not df_daily.empty:
                last_d = df_daily.iloc[-1]
                last_d_dt = str(last_d.get('date', '')).replace('-', '').replace('/', '').strip()[:8]
                if last_d_dt == today_nodash:
                    day_open = float(last_d.get('open', 0.0) or 0.0)
                    day_low = float(last_d.get('low', 0.0) or 0.0)
                    day_high = float(last_d.get('high', 0.0) or 0.0)
                    has_today_bar = True
            if day_open <= 0 and df_60m is not None and not df_60m.empty:
                if isinstance(df_60m.index, pd.DatetimeIndex):
                    df_60_today = df_60m[df_60m.index.strftime("%Y%m%d") == today_nodash]
                    if not df_60_today.empty:
                        first_60 = df_60_today.iloc[0]
                        day_open = float(first_60.get('open', 0.0) or 0.0)
                        day_low = float(first_60.get('low', 0.0) or 0.0)
                        day_high = float(first_60.get('high', 0.0) or 0.0)
                        has_today_bar = True
            if has_today_bar and day_open > 0:
                anchor['open'] = day_open
                anchor['low'] = day_low if day_low > 0 else min(day_open * 0.992, tick_close)
                anchor['high'] = day_high if day_high > 0 else max(day_open * 1.015, tick_close)

        # 09:05 이후 금일 첫 5분봉이 정상 확보된 경우에만 앵커 영구 고정
        if has_today_bar and anchor['open'] > 0 and now_t >= dtime(9, 5, 0):
            anchor['locked'] = True

        self.m5_anchors[clean_code] = anchor
        return anchor

    def _on_real_tick(self, tick_data: dict):
        """
        👑 [대표님 비기]: 실시간 주식체결(0B) 패킷 수신 콜백
        ➔ 순간체결대금 3,000만 원 이상 매수 연속 체결(세력 입성) 실시간 카운팅!
        """
        raw_code = str(tick_data.get('code', '')).strip()
        code = self._normalize_stock_code(raw_code)
        if not code or not code.isalnum() or len(code) != 6 or code == "000000":
            return
        price = float(tick_data.get('price', 0.0) or 0.0)
        qty = int(tick_data.get('qty', 0) or 0)
        is_buy = bool(tick_data.get('is_buy', True))
        gangdo = float(tick_data.get('gangdo', 0.0) or 0.0)
        amt = float(tick_data.get('amount', price * qty) or 0.0)

        if price > 0:
            self._live_tick_prices[code] = {'price': price, 'ts': time.time()}

        if hasattr(self, 'strength_engine') and self.strength_engine is not None:
            try:
                _, _, ex_hint = get_market_session()
                v_ref = getattr(self, '_v_ref_1m_cache', {}).get(code, 0.0)
                self.strength_engine.on_tick(tick_data, v_ref_1m=v_ref, is_nxt=(ex_hint in ("NXT", "AFTER")))
            except Exception as se_err:
                logger.debug(f"체결강도 엔진 틱 반영 예외 ({code}): {se_err}")

        is_big_buy_hit = (amt >= self.big_order_tracker.threshold_won) and is_buy
        streak = self.big_order_tracker.on_tick(code, price, qty, is_buy_tick=is_buy, chegyul_gangdo=gangdo)
        if is_big_buy_hit and streak >= 2:
            name = self.get_stock_name(code)
            logger.info(
                f"🔥 [세력 3,000만+ 연속 체결 {streak}연타 포착!] [{name}({code})] "
                f"단가: {price:,.0f}원 | 순간체결: {amt/10000:,.0f}만 원({qty:,}주) (체결강도: {gangdo:.1f}%) "
                f"➔ 2분봉 TEMA 60-120 GC & RVP 체결강도 타점 평가"
            )
            self.condition_wakeup_event.set()

    def _on_orderbook(self, ob_data: dict):
        """실시간 호가잔량(0D) 수신 콜백 ➔ ExecutionStrengthEngine 최우선 호가 갱신"""
        try:
            code = self._normalize_stock_code(str(ob_data.get('code', '')).strip())
            if not code:
                return
            ask1 = float(ob_data.get('ask1', 0.0) or 0.0)
            bid1 = float(ob_data.get('bid1', 0.0) or 0.0)
            if hasattr(self, 'strength_engine') and self.strength_engine is not None:
                self.strength_engine.on_orderbook(code, ask1, bid1)
        except Exception:
            pass

    def _reload_watchlist(self, force: bool = False):
        """조건검색 대신 감시할 관심종목(JSON/CSV/직접코드, 최대 10종목) 로드 및 mtime 감지 갱신"""
        picks: dict[str, dict] = {}
        if self._explicit_watchlist_codes:
            for c in self._explicit_watchlist_codes[:10]:
                if len(c) == 6 and c.isalnum():
                    picks[c] = {
                        'code': c,
                        'name': self.stock_name_cache.get(c, ''),
                        'target_tag': '🎯AI선별_관심',
                    }
        wf = self.watchlist_file
        if wf:
            cand_path = wf if os.path.isabs(wf) else os.path.join(PROJECT_ROOT, wf)
            if not os.path.exists(cand_path) and os.path.exists(wf):
                cand_path = wf
            if os.path.exists(cand_path):
                try:
                    mtime = os.path.getmtime(cand_path)
                    if force or not self.watchlist_picks or mtime != self._watchlist_mtime:
                        self._watchlist_mtime = mtime
                        loaded: dict[str, dict] = {}
                        if cand_path.lower().endswith('.json'):
                            with open(cand_path, 'r', encoding='utf-8') as jf:
                                data = json.load(jf)
                            if isinstance(data, dict):
                                file_source = str(data.get('source', '') or '').strip()
                                file_pinned = bool(data.get('pinned', False) or (file_source == 'manual_user_watchlist'))
                                self._watchlist_meta = {
                                    'source': file_source,
                                    'pinned': file_pinned,
                                }
                                raw_cands = data.get('candidates') or []
                                if isinstance(raw_cands, list) and raw_cands:
                                    for idx_c, item in enumerate(raw_cands[:10], start=1):
                                        if not isinstance(item, dict):
                                            continue
                                        cc = self._normalize_stock_code(item.get('code', ''))
                                        if len(cc) == 6 and cc.isalnum():
                                            nm = str(item.get('name', '') or '').strip()
                                            if nm:
                                                self.stock_name_cache[cc] = nm
                                            sc_val = float(item.get('score', 0.0) or 0.0)
                                            custom_tag = str(item.get('target_tag', '') or '').strip()
                                            allow_marker = bool(
                                                item.get('allow_base_marker_entry')
                                                if 'allow_base_marker_entry' in item
                                                else file_pinned
                                            )
                                            loaded[cc] = {
                                                'code': cc,
                                                'name': nm,
                                                'target_tag': custom_tag or f"🎯관심#{idx_c}({sc_val:.0f}점)",
                                                'allow_base_marker_entry': allow_marker,
                                                'pinned': bool(item.get('pinned', file_pinned)),
                                            }
                                elif isinstance(data.get('codes'), dict):
                                    for idx_c, (raw_c, raw_n) in enumerate(list(data['codes'].items())[:10], start=1):
                                        cc = self._normalize_stock_code(raw_c)
                                        if len(cc) == 6 and cc.isalnum():
                                            nm = str(raw_n or '').strip()
                                            if nm:
                                                self.stock_name_cache[cc] = nm
                                            loaded[cc] = {
                                                'code': cc,
                                                'name': nm,
                                                'target_tag': f"🎯관심#{idx_c}",
                                                'allow_base_marker_entry': file_pinned,
                                                'pinned': file_pinned,
                                            }
                        elif cand_path.lower().endswith('.csv'):
                            with open(cand_path, 'r', encoding='utf-8-sig') as cf:
                                reader = csv.DictReader(cf)
                                for idx_c, row in enumerate(reader, start=1):
                                    if idx_c > 10:
                                        break
                                    cc = self._normalize_stock_code(row.get('종목코드') or row.get('code') or '')
                                    if len(cc) == 6 and cc.isalnum():
                                        nm = str(row.get('종목명') or row.get('name') or '').strip()
                                        if nm:
                                            self.stock_name_cache[cc] = nm
                                        row_src = str(row.get('선정방식') or row.get('source') or '').strip()
                                        row_pin = str(row.get('고정관심') or row.get('pinned') or '').strip().lower() in ('1', 'true', 'yes', 'y')
                                        loaded[cc] = {
                                            'code': cc,
                                            'name': nm,
                                            'target_tag': f"🎯관심#{idx_c}",
                                            'allow_base_marker_entry': bool(row_pin or row_src == 'manual_user_watchlist'),
                                            'pinned': bool(row_pin or row_src == 'manual_user_watchlist'),
                                        }
                        for k, v in loaded.items():
                            if k not in picks:
                                picks[k] = v
                except Exception as wl_err:
                    logger.warning(f"⚠️ 관심종목 파일({cand_path}) 로드 실패: {wl_err}")
                    if self.watchlist_picks:
                        return
            else:
                if force or not self.watchlist_picks:
                    logger.warning(f"⚠️ 관심종목 파일을 찾을 수 없습니다: {cand_path}")
        if picks:
            self.watchlist_picks = dict(list(picks.items())[:10])
        self._sync_auto_upgrade_date_from_file()

    def _sync_auto_upgrade_date_from_file(self, now_dt: Optional[datetime] = None):
        """오늘 정규장 마감(15:32) 이후 이미 Top 5 업그레이드 파일이 생성됐는지 확인해 불필요한 재스캔 방지"""
        cur_dt = now_dt or datetime.now()
        if self._last_top5_auto_upgrade_date == cur_dt.date():
            return
        target_path = self.watchlist_file or os.path.join(CURRENT_DIR, "top5_volatile_watchlist.json")
        if not os.path.isabs(target_path):
            abs_p = os.path.join(PROJECT_ROOT, target_path)
            if os.path.exists(abs_p):
                target_path = abs_p
        if not os.path.exists(target_path) or not target_path.lower().endswith(".json"):
            return
        try:
            with open(target_path, "r", encoding="utf-8") as jf:
                data = json.load(jf)
            raw_ts = str(data.get("scanned_at", "") or "").strip()
            if not raw_ts:
                return
            scanned_dt = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S")
            if (
                scanned_dt.date() == cur_dt.date()
                and scanned_dt.time() >= self._auto_top5_upgrade_time
                and len(data.get("candidates") or []) >= 1
            ):
                self._last_top5_auto_upgrade_date = cur_dt.date()
        except Exception:
            pass

    def maybe_auto_upgrade_top5(self, now_dt: Optional[datetime] = None) -> bool:
        """
        매일 평일 정규장 마감 후(15:32+) 기존 봇의 self.api 세션을 그대로 재사용해
        Top 5 관심종목을 자동 업그레이드합니다 (토큰 중복 발급 및 8005 충돌 원천 차단).
        보유 포지션/주문 대기 중에는 매도 모니터링을 막지 않기 위해 청산 후 즉시 실행합니다.
        """
        if not getattr(self, 'auto_top5_upgrade', True):
            return False
        if not (self.is_real and self.api):
            return False
        cur_dt = now_dt or datetime.now()
        if cur_dt.weekday() >= 5:
            return False
        if cur_dt.time() < self._auto_top5_upgrade_time:
            return False
        target_wl_path = self.watchlist_file or os.path.join(CURRENT_DIR, "top5_volatile_watchlist.json")
        if os.path.exists(target_wl_path):
            try:
                with open(target_wl_path, "r", encoding="utf-8") as wf_pin:
                    wf_pin_meta = json.load(wf_pin)
                if wf_pin_meta.get("pinned") or wf_pin_meta.get("source") == "manual_user_watchlist":
                    return False
            except Exception:
                pass
        today_d = cur_dt.date()
        self._sync_auto_upgrade_date_from_file(now_dt=cur_dt)
        if self._last_top5_auto_upgrade_date == today_d:
            return False
        if (
            self.get_active_stock_code()
            or getattr(self, 'pending_buy_orders', None)
            or getattr(self, 'pending_sell_orders', None)
        ):
            return False
        now_ts = time.time()
        if (now_ts - float(getattr(self, '_last_top5_upgrade_attempt_ts', 0.0) or 0.0)) < 60.0:
            return False

        self._last_top5_upgrade_attempt_ts = now_ts
        try:
            try:
                from execution.find_top5_volatile_stocks import run_find_top5
            except ImportError:
                from find_top5_volatile_stocks import run_find_top5
            logger.info("🔄 [정규장 마감 후 자동 관심종목 업그레이드 시작] 기존 API 세션을 재사용해 HTS 5일중첩·4봉방어 감시풀을 갱신합니다...")
            payload = run_find_top5(
                top_n=10,
                include_hts_groups=True,
                dry_run=False,
                client=self.api,
            )
            cands = (payload or {}).get("candidates") or []
            if cands:
                self._last_top5_auto_upgrade_date = today_d
                self._watchlist_mtime = 0.0
                if self.is_watchlist_mode:
                    self._reload_watchlist(force=True)
                top_summary = ", ".join(f"{m.get('name', '')}({m.get('code', '')}:{float(m.get('score', 0)):.1f})" for m in cands[:10])
                logger.info(f"✅ [정규장 마감 후 관심종목 자동 업그레이드 완료({len(cands)}개)] {top_summary}")
                return True
            logger.warning("⚠️ [Top 5 자동 업그레이드] 통과 종목 0개 — 기존 관심종목 유지 후 60초 뒤 재시도")
        except Exception as upg_err:
            logger.warning(f"⚠️ [Top 5 자동 업그레이드 예외] {upg_err} (기존 풀 유지 · 60초 후 재시도)")
        return False

    def maybe_intraday_refresh_top5(self, now_dt: Optional[datetime] = None) -> bool:
        """
        🔄 [장중 09:30 / 10:00 / 10:30 동적 Top 5 리프레시]
        - 거래대금 소외·고착 종목을 퇴출하고, 장중 실거래대금/상승탄력 주도주로 빈 슬롯만 교체합니다.
        - 포지션 보유 중(1/1 슬롯 점유)이거나 미체결 주문 대기 중일 때는 절대 개입하지 않고 대기합니다.
        """
        if not (self.is_watchlist_mode and getattr(self, 'auto_top5_upgrade', True) and self.is_real):
            return False
        cur_dt = now_dt or datetime.now()
        if cur_dt.weekday() >= 5:
            return False
        cur_t = cur_dt.time()
        marks = (
            ("09:30", dtime(9, 30, 0), dtime(9, 55, 0)),
            ("10:00", dtime(10, 0, 0), dtime(10, 25, 0)),
            ("10:30", dtime(10, 30, 0), dtime(11, 0, 0)),
        )
        today_str = cur_dt.strftime("%Y%m%d")
        done_marks = getattr(self, '_intraday_refresh_marks_done', None)
        if done_marks is None:
            done_marks = set()
            self._intraday_refresh_marks_done = done_marks

        target_mark = None
        for m_lbl, t_start, t_end in marks:
            m_key = f"{today_str}_{m_lbl}"
            if m_key not in done_marks and t_start <= cur_t < t_end:
                target_mark = (m_lbl, m_key)
                break
        if target_mark is None:
            return False
        if (
            self.get_active_stock_code()
            or getattr(self, 'pending_buy_orders', None)
            or getattr(self, 'pending_sell_orders', None)
        ):
            return False

        m_lbl, m_key = target_mark
        done_marks.add(m_key)
        try:
            try:
                from execution.find_top5_volatile_stocks import refresh_intraday_top5
            except ImportError:
                from find_top5_volatile_stocks import refresh_intraday_top5

            protected = set(getattr(self, 'base_holdings_qty', {}).keys())
            active_c = self.get_active_stock_code()
            if active_c:
                protected.add(active_c)

            target_path = self.watchlist_file or os.path.join(CURRENT_DIR, "top5_volatile_watchlist.json")
            if os.path.exists(target_path):
                try:
                    with open(target_path, "r", encoding="utf-8") as wf_chk:
                        wf_meta = json.load(wf_chk)
                    if wf_meta.get("pinned") or wf_meta.get("source") in ("hts_5d_overlap_4bar_defense", "manual_user_watchlist"):
                        return False
                except Exception:
                    pass
            res = refresh_intraday_top5(
                watchlist_path=target_path,
                protected_codes=protected,
                top_n=5,
                client=self.api,
                mark_label=m_lbl,
                now_dt=cur_dt,
            )
            if isinstance(res, dict) and res.get("changed"):
                self._watchlist_mtime = 0.0
                self._reload_watchlist(force=True)
                self._last_account_refresh_time = 0.0
                evicted = res.get("evicted") or []
                added = res.get("added") or []
                logger.info(
                    f"🔄 [장중 {m_lbl} Top5 동적 교체 완료] 퇴출: {evicted or '없음'} ➔ 신규편입: {added or '없음'}"
                )
                return True
        except Exception as ref_err:
            logger.debug(f"장중 Top5 리프레시({m_lbl}) 스킵/예외: {ref_err}")
        return False

    def _start_condition_ws_daemon(self):
        """백그라운드 데몬 스레드에서 KiwoomWebSocketClient 실시간 조건검색 / 시세전용(0B/0D) 수신 루프 구동"""
        def _ws_worker():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                shared_tm = getattr(getattr(self.api, 'real_client', None), 'token_manager', None)
                try:
                    self.ws_client = KiwoomWebSocketClient(
                        target_condition_name=self.condition_name,
                        on_insert=self._on_condition_insert,
                        on_delete=self._on_condition_delete,
                        on_real_tick=self._on_real_tick,
                        on_orderbook=self._on_orderbook,
                        token_manager=shared_tm,
                    )
                except TypeError:
                    self.ws_client = KiwoomWebSocketClient(
                        target_condition_name=self.condition_name,
                        on_insert=self._on_condition_insert,
                        on_delete=self._on_condition_delete,
                        on_real_tick=self._on_real_tick,
                        on_orderbook=self._on_orderbook,
                    )
                self.ws_client.init_sync_event = self.condition_init_event
                if str(self.condition_name or "").strip():
                    logger.info(f"📡 [실시간 조건검색 웹소켓 가동] 목표 조건식: [{self.condition_name}] 실시간 수신 대기 중...")
                else:
                    logger.info("📡 [실시간 시세 전용(0B/0D) 웹소켓 가동] 조건검색 미사용 · AI 선별 관심종목 감시 모드...")
                loop.run_until_complete(self.ws_client.run())
            except Exception as ws_err:
                logger.error(f"❌ 실시간 조건검색 웹소켓 데몬 예외: {ws_err}")
                self.condition_init_event.set()
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

        self.ws_thread = threading.Thread(target=_ws_worker, name="KiwoomConditionWSDaemon", daemon=True)
        self.ws_thread.start()
        # 모든 목표 조건식(CNSRREQ) 초기 포착 응답이 수신될 때까지 최대 8.0초 대기
        self.condition_init_event.wait(timeout=8.0)
        self.condition_wakeup_event.clear()

    def get_stock_name(self, code: str) -> str:
        """종목명 캐시 및 조회 (429 API 제한 방지)"""
        if code in self.stock_name_cache:
            return self.stock_name_cache[code]
        if self.is_real and self.api:
            try:
                name = self.api.get_stock_name(code)
                if name and name.strip():
                    self.stock_name_cache[code] = name.strip()
                    return name.strip()
            except Exception:
                pass
        return f"종목_{code}"

    def get_stock_market_type(self, code: str) -> str:
        """종목의 소속 시장('KOSPI' vs 'KOSDAQ') 조회 및 영구 캐싱"""
        if not hasattr(self, 'stock_market_cache'):
            self.stock_market_cache: dict[str, str] = {
                '005930': 'KOSPI',
                '000660': 'KOSPI',
                '263750': 'KOSDAQ',
            }
        clean_code = str(code).replace("_AL", "").replace("_NX", "").lstrip("A").strip()
        if clean_code in self.stock_market_cache:
            return self.stock_market_cache[clean_code]
        if self.is_real and self.api and hasattr(self.api, 'get_stock_market_type'):
            try:
                m_type = self.api.get_stock_market_type(clean_code)
                if m_type in ("KOSPI", "KOSDAQ"):
                    self.stock_market_cache[clean_code] = m_type
                    return m_type
            except Exception:
                pass
        return "KOSDAQ"

    def get_futures_market_regime(self) -> dict:
        """
        코스피200 선물(F-KOSPI200) 및 코스닥150 선물(F-KOSDAQ150) 실시간 시장 날씨 조회
        - 코스피 종목은 'KOSPI' (코스피200선물), 코스닥 종목은 'KOSDAQ' (코스닥150선물)에 1:1 매칭
        """
        default_regimes = {
            'KOSPI': {
                'label': '코스피200선물',
                'flu_rt': 0.0,
                'intraday_chg_pct': 0.0,
                'drawdown_from_high_pct': 0.0,
                'is_bull_candle': True,
                'regime': 'NORMAL_BULL',
                'badge': '🟢정상(0.00%)',
                'reason': '정상 흐름'
            },
            'KOSDAQ': {
                'label': '코스닥150선물',
                'flu_rt': 0.0,
                'intraday_chg_pct': 0.0,
                'drawdown_from_high_pct': 0.0,
                'is_bull_candle': True,
                'regime': 'NORMAL_BULL',
                'badge': '🟢정상(0.00%)',
                'reason': '정상 흐름'
            }
        }
        if self.is_real and self.api and hasattr(self.api, 'get_futures_market_regime'):
            try:
                return self.api.get_futures_market_regime()
            except Exception as e:
                logger.debug(f"선물지수 시장온도계 조회 예외: {e}")
        return default_regimes

    def _save_stock_wave_context(self, code: str, pos: Optional[PositionTracker]):
        """당일 종목별 파동 횟수·연속손실·고점확정 상태를 영속 저장 (Top10 일시 이탈 후 재편입 시 리스크 기억 보존)"""
        if not pos or not code:
            return
        self.stock_wave_context[code] = {
            'state': pos.state,
            'trade_count_today': int(getattr(pos, 'trade_count_today', 0) or 0),
            'wave_no': int(getattr(pos, 'wave_no', 1) or 1),
            'wave_high_price': float(getattr(pos, 'wave_high_price', 0.0) or 0.0),
            'session_high_price': float(getattr(pos, 'session_high_price', 0.0) or 0.0),
            'prev_wave_tri_floor': float(getattr(pos, 'prev_wave_tri_floor', 0.0) or 0.0),
            'failed_gijun_price': float(getattr(pos, 'failed_gijun_price', 0.0) or 0.0),
            'consecutive_losses': int(getattr(pos, 'consecutive_losses', 0) or 0),
            'realized_pnl_pct_today': float(getattr(pos, 'realized_pnl_pct_today', 0.0) or 0.0),
            'last_exit_price': float(getattr(pos, 'last_exit_price', 0.0) or 0.0),
            'last_exit_time': float(getattr(pos, 'last_exit_time', 0.0) or 0.0),
            'last_exit_pnl_pct': float(getattr(pos, 'last_exit_pnl_pct', 0.0) or 0.0),
            'm3_sma5_20_armed': bool(getattr(pos, 'm3_sma5_20_armed', False)),
            'm3_dead_cross_seen': bool(getattr(pos, 'm3_dead_cross_seen', False)),
            'top_confirmed_reason': str(getattr(pos, 'top_confirmed_reason', '') or ''),
            'last_entry_gc_key': str(getattr(pos, 'last_entry_gc_key', '') or ''),
        }

    def _restore_stock_wave_context(self, code: str, strat: Optional[ThemeGate60mStrategy]):
        """당일 재편입 종목에 이전 파동/손익/고점확정(TERMINATED) 상태를 복원합니다."""
        ctx = self.stock_wave_context.get(code)
        if not ctx or not strat:
            return
        pos = strat.position
        pos.trade_count_today = ctx.get('trade_count_today', 0)
        pos.wave_no = ctx.get('wave_no', 1)
        pos.wave_high_price = ctx.get('wave_high_price', 0.0)
        pos.session_high_price = ctx.get('session_high_price', 0.0)
        pos.prev_wave_tri_floor = ctx.get('prev_wave_tri_floor', 0.0)
        pos.failed_gijun_price = ctx.get('failed_gijun_price', 0.0)
        pos.consecutive_losses = ctx.get('consecutive_losses', 0)
        pos.realized_pnl_pct_today = ctx.get('realized_pnl_pct_today', 0.0)
        pos.last_exit_price = ctx.get('last_exit_price', 0.0)
        pos.last_exit_time = ctx.get('last_exit_time', 0.0)
        pos.last_exit_pnl_pct = ctx.get('last_exit_pnl_pct', 0.0)
        pos.m3_sma5_20_armed = bool(ctx.get('m3_sma5_20_armed', False))
        pos.m3_dead_cross_seen = bool(ctx.get('m3_dead_cross_seen', False))
        pos.top_confirmed_reason = ctx.get('top_confirmed_reason', '')
        pos.last_entry_gc_key = str(ctx.get('last_entry_gc_key', '') or '')
        saved_state = ctx.get('state')
        # 무규제 원칙: 기존 TERMINATED 상태가 저장돼 있더라도 PROFIT_TAKEN으로 복원, STOPPED_OUT은 그대로 복원
        if saved_state == StrategyState.TERMINATED:
            pos.state = StrategyState.PROFIT_TAKEN
        elif saved_state in (StrategyState.PROFIT_TAKEN, StrategyState.STOPPED_OUT):
            pos.state = saved_state

    def _check_and_cleanup_unfilled_orders(self, real_holdings: dict):
        """
        🛡️ [15초 미체결 매수 주문 자동 취소/롤백 & NXT 10초 미체결 매도 호가 재주문]
        """
        pending_sells = getattr(self, 'pending_sell_orders', {})
        if not (self.is_real and not self.dry_run and self.api and (self.pending_buy_orders or pending_sells)):
            return

        try:
            unexecuted_list = self.api.get_unexecuted_orders() or []
            unexec_by_code: dict[str, dict] = {}
            for u in unexecuted_list:
                c = str(u.get('stock_code', '')).strip()
                u_qty = int(u.get('unfilled_qty', 0) or 0)
                if c and u_qty > 0:
                    unexec_by_code[c] = u

            now_ts = time.time()
            # 1) NXT 지정가 매도 미체결 10초 초과 시 호가 재조정(bid - 1~2호가) 재전송
            for code, ps_info in list(pending_sells.items()):
                name = self.get_stock_name(code)
                acc_qty = int(real_holdings.get(code, {}).get('qty', 0))
                base_q = int(getattr(self, 'base_holdings_qty', {}).get(code, 0))
                bot_acc_qty = max(0, acc_qty - base_q)
                if code not in unexec_by_code or bot_acc_qty <= 0:
                    logger.info(f"✅ [NXT 매도 실체결 완료 확인] [{name}({code})]")
                    pending_sells.pop(code, None)
                    continue
                elapsed_s = now_ts - float(ps_info.get('timestamp', now_ts))
                if elapsed_s >= 10.0:
                    u_item = unexec_by_code[code]
                    ord_no = str(u_item.get('order_no', ps_info.get('order_no', '')))
                    u_qty = min(bot_acc_qty, int(u_item.get('unfilled_qty', bot_acc_qty)))
                    if ord_no and u_qty > 0:
                        self.api.cancel_order(ord_no, code, u_qty)
                        live_ref = self._live_tick_prices.get(code, {}).get('price', 0.0) or ps_info.get('price', 0.0)
                        best_bid = self.strength_engine.get_state(code).bid1 if hasattr(self, 'strength_engine') else 0.0
                        new_px = get_smart_sell_price(float(live_ref), best_bid=best_bid) or align_to_tick(float(live_ref))
                        is_act, _, ex_hint = get_market_session()
                        if is_act and new_px > 0:
                            o_type = "00" if ex_hint in ("NXT", "AFTER") else "03"
                            new_ord_no = self.api.place_sell_order(code, u_qty, price=new_px, order_type=o_type)
                            if new_ord_no:
                                pending_sells[code] = {'order_no': str(new_ord_no), 'qty': u_qty, 'price': new_px, 'timestamp': time.time()}
                                logger.warning(f"🔄 [애프터/NXT 미체결 10초 정정 매도] [{name}({code})] {u_qty}주 @ {new_px:,.0f}원 (주문번호:{new_ord_no})")
                                continue
                    pending_sells.pop(code, None)

            for code, p_info in list(self.pending_buy_orders.items()):
                name = self.get_stock_name(code)
                acc_qty = int(real_holdings.get(code, {}).get('qty', 0))
                base_q = int(getattr(self, 'base_holdings_qty', {}).get(code, 0))
                bot_acc_qty = max(0, acc_qty - base_q)
                if code not in unexec_by_code:
                    # 미체결 목록에 없으면 전량 체결 완료된 것!
                    logger.info(f"✅ [매수 실체결 확인 완료] [{name}({code})] {p_info.get('action')} 주문 체결 완료 (실계좌: {acc_qty}주 / 봇운용: {bot_acc_qty}주)")
                    acc_buy_prc = float(real_holdings.get(code, {}).get('buy_price', 0.0) or 0.0)
                    strat = self.strategies.get(code)
                    if strat and base_q == 0 and bot_acc_qty > 0 and acc_buy_prc > 0 and strat.position.base_account_qty == 0:
                        strat.position.avg_price = acc_buy_prc
                        if p_info.get('action') == "BUY_1":
                            strat.position.first_buy_price = acc_buy_prc
                        elif p_info.get('action') == "BUY_2":
                            strat.position.second_buy_price = acc_buy_prc
                    self.pending_buy_orders.pop(code, None)
                    continue

                elapsed_sec = now_ts - float(p_info.get('timestamp', now_ts))
                if elapsed_sec >= 15.0:
                    u_item = unexec_by_code[code]
                    ord_no = str(u_item.get('order_no', p_info.get('order_no', '')))
                    u_qty = int(u_item.get('unfilled_qty', p_info.get('qty', 0)))
                    logger.warning(
                        f"⏱️ [미체결 15초 초과 자동 취소] [{name}({code})] 주문번호:{ord_no} 미체결잔량:{u_qty}주 "
                        f"➔ 유령 잠금(Ghost Lock) 방지를 위해 주문을 취소하고 슬롯을 복원합니다."
                    )
                    if ord_no and u_qty > 0:
                        self.api.cancel_order(ord_no, code, u_qty)

                    strat = self.strategies.get(code)
                    canceled_px = float(p_info.get('price', 0.0) or 0.0)
                    order_obj = p_info.get('order')
                    if canceled_px <= 0 and order_obj is not None:
                        canceled_px = float(getattr(order_obj, 'price', 0.0) or 0.0)
                    if canceled_px > 0:
                        if not hasattr(self, 'canceled_buy_guard'):
                            self.canceled_buy_guard = {}
                        self.canceled_buy_guard[code] = {
                            'price': canceled_px,
                            'until': time.time() + 60.0,
                        }
                        logger.info(
                            f"   🛡️ [미체결 취소 60초 추격금지 가동] [{name}({code})] 취소지정가({canceled_px:,.0f}원) 초과 재진입 차단"
                        )
                    if strat:
                        prev_pos_obj = p_info.get('prev_pos')
                        prev_bot_qty = int(prev_pos_obj.total_qty) if prev_pos_obj is not None else 0
                        if p_info.get('action') == "BUY_2":
                            if bot_acc_qty <= prev_bot_qty:
                                self._rollback_strategy_state(strat, p_info.get('order'), prev_pos_obj, p_info.get('prev_cash'))
                                logger.info(f"   🔓 [{name}({code})] 2차 미체결 전량 취소 완료 ➔ 전략 상태 {strat.position.state.value} 복원!")
                            else:
                                strat.position.total_qty = bot_acc_qty
                                logger.info(f"   ➕ [{name}({code})] 2차 부분 체결 수량({bot_acc_qty}주) 실계좌 동기화 완료 (잔여 미체결분 취소)")
                        else:
                            if bot_acc_qty <= 0 and acc_qty <= 1:
                                self._rollback_strategy_state(strat, p_info.get('order'), prev_pos_obj, p_info.get('prev_cash'))
                                logger.info(f"   🔓 [{name}({code})] 미체결 전량 취소 완료 ➔ 전략 상태 {strat.position.state.value} 복원 및 1종목 슬롯 개방!")
                            elif bot_acc_qty <= 0 and base_q > 0:
                                self._rollback_strategy_state(strat, p_info.get('order'), prev_pos_obj, p_info.get('prev_cash'))
                                logger.info(f"   🔓 [{name}({code})] 미체결 전량 취소 완료 ➔ 기존보유({base_q}주) 보존 · 상태 복원!")
                            else:
                                strat.position.total_qty = bot_acc_qty if base_q > 0 else acc_qty
                                logger.info(f"   ➕ [{name}({code})] 부분 체결 수량({strat.position.total_qty}주) 실계좌 동기화 완료 (잔여 미체결분 취소)")
                    self.pending_buy_orders.pop(code, None)
        except Exception as e:
            logger.debug(f"미체결 주문 점검 중 예외: {e}")

    def refresh_holdings(self):
        """실전 계좌 보유종목 + 통합 성배 로직 최적합 자동발굴 관심종목 통합 갱신"""
        now_ts = time.time()
        # 🛡️ 키움증권 계좌 조회 TR(1초당 3회 제한) 완벽 보호:
        # 최근 2.5초 이내에 계좌 조회를 완료했고, 대기 중인 미체결 주문이 없다면 캐시된 잔고를 재사용하여 TR 차단을 원천 방지합니다.
        can_use_cache = (
            self.is_real 
            and (now_ts - self._last_account_refresh_time < 2.5)
            and not self.pending_buy_orders
            and not getattr(self, 'pending_sell_orders', None)
            and bool(self._cached_real_holdings or self._cached_cash > 0)
        )
        if can_use_cache:
            real_holdings = self._cached_real_holdings
            cash = self._cached_cash
        elif self.is_real:
            fetched_holdings = self.api.get_account_holdings()
            fetch_ok = bool(getattr(self.api, 'last_holdings_fetch_ok', True))
            if not fetch_ok and self._cached_real_holdings:
                logger.warning("⚠️ [계좌 잔고 조회 일시 실패] 기존 캐시 잔고·보호 목록 유지 (미체결 정리 스킵)")
                real_holdings = self._cached_real_holdings
                cash = self._cached_cash if self._cached_cash > 0 else (10_000_000.0 if self.fixed_qty > 0 else 0.0)
            else:
                real_holdings = fetched_holdings if isinstance(fetched_holdings, dict) else {}
                # 🌟 [대표님 지시]: "계좌예수금 조회하지말고 그냥 2주로 매매를 해보자"
                # ➔ 고정 수량 매매 모드(fixed_qty > 0) 시 계좌 예수금 조회 TR(opw00001/kt00001)을 아예 호출하지 않아 1초 3회 제한 완전 방어!
                if self.fixed_qty > 0:
                    cash = 10_000_000.0  # 고정 2주 매매용 가상 예수금 (TR 호출 생략)
                else:
                    cash = self.api.get_cash_balance()
                if fetch_ok:
                    self._check_and_cleanup_unfilled_orders(real_holdings)
                    self._cached_real_holdings = real_holdings
                self._cached_cash = cash
                self._last_account_refresh_time = now_ts
        else:
            real_holdings = {}
            cash = 10_000_000

        # 💻 [노트북/DRY-RUN 가상매매 감시 모드 시드머니 관리]:
        # 실계좌 예수금이 10만 원 미만이더라도 가상매매 검증이 가능하도록 기본 1,000만 원 시드 보장,
        # 가상 매매 체결 시에는 복리로 누적된 virtual_cash를 유지합니다.
        if self.dry_run:
            if self.dryrun_stats['initial_seed'] <= 0:
                init_seed = float(cash) if float(cash) >= 100_000 else 10_000_000.0
                self.dryrun_stats['initial_seed'] = init_seed
                self.dryrun_stats['virtual_cash'] = init_seed
            cash = self.dryrun_stats['virtual_cash']

        # 1) 우선순위 정렬된 통합 감시 딕셔너리 구성:
        #    [1순위] 봇 당일 진입 운용종목 -> [2순위] AI Top5 관심종목 또는 🔔키움 실시간 조건검색 Top10
        holdings: dict[str, dict] = {}

        # (A) 봇이 당일 직접 매수한 실계좌 보유 종목만 감시 편입 (기존 계좌 보유·1주 종목은 100% 배제하여 원천 보호)
        for code, h in real_holdings.items():
            h_qty = int(h.get('qty', 0))
            is_bot_trade = (
                code in self.strategies
                and self.strategies[code].position.entry_mode in self.BOT_ENTRY_MODES
            )
            if not is_bot_trade and code not in self.base_holdings_qty:
                self.base_holdings_qty[code] = h_qty
            base_q = int(getattr(self, 'base_holdings_qty', {}).get(code, 0))
            if is_bot_trade and h_qty > base_q and (base_q > 0 or h_qty > 1 or self.strategies[code].position.total_qty == 1):
                h_copy = dict(h)
                if code in self.condition_picks:
                    h_copy['is_condition_pick'] = True
                    h_copy['target_tag'] = self.condition_picks[code].get('target_tag', '🔔실시간조건(Traiding)')
                elif code in self.watchlist_picks:
                    h_copy['is_watchlist_pick'] = True
                    h_copy['target_tag'] = self.watchlist_picks[code].get('target_tag', '🎯AI_Top5')
                holdings[code] = h_copy

        # (B) 🎯 AI 선별 Top 5 관심종목 모드 OR 🔔 키움 실시간 조건검색 중복 4·3·2순 Top10 엄선 풀
        cond_added_count = 0
        if getattr(self, 'is_watchlist_mode', False):
            self._reload_watchlist()
            for w_code, w_pick in self.watchlist_picks.items():
                has_base_holding = int(self.base_holdings_qty.get(w_code, 0) or 0) > 0
                allow_base_marker = bool(w_pick.get('allow_base_marker_entry', False))
                if has_base_holding and not allow_base_marker:
                    logger.warning(f"🛡️ [기존 계좌 자산 보호] 관심종목 [{self.get_stock_name(w_code)}({w_code})] 기존 보유분 존재 ➔ 매수 풀 제외")
                    continue
                if w_code not in holdings:
                    holdings[w_code] = {
                        'name': w_pick.get('name', self.get_stock_name(w_code)),
                        'qty': 0,
                        'buy_price': 0.0,
                        'current_price': 0.0,
                        'is_condition_pick': False,
                        'is_watchlist_pick': True,
                        'target_tag': w_pick.get('target_tag', '🎯AI_Top5'),
                    }
                    cond_added_count += 1
        else:
            self._maybe_lock_top10()
            sorted_cond_picks = self._select_top10_condition_picks()
            for c_pick in sorted_cond_picks:
                code = c_pick['code']
                if int(self.base_holdings_qty.get(code, 0) or 0) > 0:
                    continue
                if code not in holdings:
                    real_h = real_holdings.get(code, {})
                    holdings[code] = {
                        'name': c_pick.get('name', real_h.get('name', '')),
                        'qty': int(real_h.get('qty', 0)),
                        'buy_price': float(real_h.get('buy_price', 0.0) or 0.0),
                        'current_price': float(real_h.get('current_price', 0.0) or 0.0),
                        'is_condition_pick': True,
                        'is_watchlist_pick': False,
                        'target_tag': c_pick.get('target_tag', '🔔실시간조건(Traiding)'),
                    }
                    cond_added_count += 1

        # (C) 지정가 주문 발송 직후 미반영 / 분할익절 잔여 코어(REENTRY_HOLDING) / Sticky Leader 대장주 감시 보호
        for code, st in self.strategies.items():
            if code not in holdings and st.position.state in [
                StrategyState.FIRST_BUY_DONE,
                StrategyState.FULL_POSITION,
                StrategyState.REENTRY_HOLDING,
            ]:
                holdings[code] = {
                    'name': self.get_stock_name(code),
                    'qty': st.position.total_qty,
                    'buy_price': st.position.avg_price,
                    'current_price': st.position.avg_price,
                    'is_condition_pick': (code in self.condition_picks),
                    'is_watchlist_pick': (code in self.watchlist_picks),
                }
            elif (
                code not in holdings
                and st.position.state in (StrategyState.PROFIT_TAKEN, StrategyState.STOPPED_OUT)
                and (
                    getattr(self, 'focus_stock_code', None) == code
                    or (self.sticky_leader and self.sticky_leader.get('code') == code)
                )
            ):
                exit_ref = float(st.position.last_exit_price or (self.sticky_leader.get('exit_price', 0.0) if self.sticky_leader else 0.0) or 0.0)
                holds_exit = {
                    'name': self.get_stock_name(code),
                    'qty': 0,
                    'buy_price': 0.0,
                    'current_price': exit_ref,
                    'is_condition_pick': (code in self.condition_picks),
                    'is_watchlist_pick': (code in self.watchlist_picks),
                    'target_tag': '🔄1분봉 반복대기',
                }
                holdings[code] = holds_exit

        self.active_holdings = holdings
        self._ensure_top10_background_strength(list(holdings.keys()))
        cash_str = f"고정 {self.fixed_qty}주 실전 매매 (예수금 조회 TR 생략)" if self.fixed_qty > 0 else f"가용 예수금: {cash:,.0f}원"
        if getattr(self, 'is_watchlist_mode', False):
            pool_hdr = f"🎯AI Top5 관심종목: {cond_added_count}개"
            lock_badge = "🎯Top5고정"
        else:
            lock_badge = "🔒09:30락온" if getattr(self, 'top10_locked', False) else "🔄09:30까지수집중"
            pool_hdr = f"🔥Top10(중복 4·3·2순): {cond_added_count}개"
        logger.info(
            f"💼 [계좌 잔고 & 감시풀({lock_badge}) 갱신] {cash_str} | "
            f"실계좌 보유: {len(real_holdings)}개 + {pool_hdr} (총 감시: {len(holdings)}개)"
        )

        # 우선순위 순서(실보유 -> 감시풀)에 맞춰 strategies 순서 정렬 유지
        ordered_strategies: dict[str, ThemeGate60mStrategy] = {}

        for code, h in holdings.items():
            if h.get('name'):
                self.stock_name_cache[code] = str(h['name']).strip()
            name = self.get_stock_name(code)
            account_qty = int(h.get('qty', 0))
            buy_prc = float(h.get('buy_price', 0.0))
            is_cond_pick = bool(h.get('is_condition_pick', False))
            is_wl_pick = bool(h.get('is_watchlist_pick', False))
            target_tag = h.get('target_tag', '')
            
            # 최초 1회만 전략 상태 등록 (이미 있으면 기존 진행 상태 유지)
            if code not in self.strategies:
                strat = ThemeGate60mStrategy(
                    initial_capital=cash,
                    gate_sl_pct=DEFAULT_CONFIG.GATE_STOP_LOSS_PCT,
                    max_reentry=0,
                    fixed_qty=self.fixed_qty
                )
                if (is_cond_pick or is_wl_pick) and account_qty == 0:
                    base_q_init = int(self.base_holdings_qty.get(code, 0) or 0)
                    strat.position.state = StrategyState.IDLE
                    strat.position.total_qty = 0
                    strat.position.base_account_qty = base_q_init
                    self._restore_stock_wave_context(code, strat)
                    pool_lbl = "지정 관심종목 편입" if is_wl_pick else "조건검색 Top10 후보 편입"
                    base_note = f" [기존 {base_q_init}주 보존·봇분 매매허용]" if base_q_init > 0 else ""
                    logger.info(
                        f"   🔔 [{name}({code})] {pool_lbl} ({target_tag} | {strat.position.state.value} 대기{base_note} ➔ 1분봉 SMA(120<60,40 -> 1>120/5>120) 감시)"
                    )
                else:
                    # 🛡️ [기존 계좌 보유 자산 절대 보호 원칙]
                    # 봇이 이번 세션에 직접 매수한 주식이 아닌 계좌 보유분(예: 관종 1주 마커)은 base_holdings_qty로 잠그고 보호
                    strat.position.state = StrategyState.IDLE
                    strat.position.total_qty = 0
                    strat.position.base_account_qty = account_qty
                    strat.position.entry_mode = ""
                    if code not in self.base_holdings_qty:
                        self.base_holdings_qty[code] = account_qty
                    self._restore_stock_wave_context(code, strat)
                    logger.info(f"   🛡️ [{name}({code})] 기존 계좌 보유 자산 감지 (보유: {account_qty}주 | 매수가: {buy_prc:,.0f}원) ➔ 기존분 보존 ({strat.position.state.value})")
                ordered_strategies[code] = strat
            else:
                # 이미 등록된 전략 객체에도 최신 예수금 및 고정 수량 반영
                existing_strat = self.strategies[code]
                existing_strat.fixed_qty = self.fixed_qty
                if self.is_real and not self.dry_run:
                    existing_strat.cash = cash

                # 🛡️ [사자마자 즉시 손절 원천 차단]:
                # 봇이 당일 매수한 포지션(FIRST_BUY_DONE / FULL_POSITION / REENTRY_HOLDING)의 avg_price 및 total_qty를
                # 계좌 전체 합산 평단가(buy_prc)로 덮어쓰지 않고 봇 자체 체결 단가를 100% 보존합니다!
                ordered_strategies[code] = existing_strat

        # 고점 확정(TERMINATED) 종목은 일시적으로 빠져도 당일 재진입 차단을 위해 영구 기억 유지 + 이탈 전 파동 보존
        for code, existing_strat in self.strategies.items():
            if code not in ordered_strategies:
                if hasattr(self, '_save_stock_wave_context'):
                    self._save_stock_wave_context(code, existing_strat.position)
                if existing_strat.position.state == StrategyState.TERMINATED:
                    ordered_strategies[code] = existing_strat

        self.strategies = ordered_strategies

    def get_60m_candles(self, code: str) -> pd.DataFrame:
        """60분봉 데이터 조회 (키움 실전 60분봉 API + 20초 단기 캐시로 120틱 고속 폴링 대역폭 확보)"""
        if self.is_real and self.api:
            now_dt = datetime.now()
            now_ts = time.time()
            cur_hour = now_dt.hour
            if hasattr(self, '_m60_cache') and code in self._m60_cache:
                c_ts, c_hr, c_df = self._m60_cache[code]
                if c_hr == cur_hour and (now_ts - c_ts) < 20.0 and c_df is not None and not c_df.empty:
                    return c_df.copy()
            try:
                if hasattr(self.api, 'get_60m_candles'):
                    df_60m = self.api.get_60m_candles(code)
                    if df_60m is not None and not df_60m.empty and len(df_60m) >= 4:
                        if not hasattr(self, '_m60_cache'):
                            self._m60_cache = {}
                        self._m60_cache[code] = (now_ts, cur_hour, df_60m)
                        return df_60m
                df_30m = self.api.get_30m_candles(code)
                if df_30m is not None and not df_30m.empty and len(df_30m) >= 4:
                    # 60분 단위 리샘플링
                    df_60m = df_30m.resample('60min').agg({
                        'open': 'first',
                        'high': 'max',
                        'low': 'min',
                        'close': 'last',
                        'volume': 'sum'
                    }).dropna().reset_index()
                    if not hasattr(self, '_m60_cache'):
                        self._m60_cache = {}
                    self._m60_cache[code] = (now_ts, cur_hour, df_60m)
                    return df_60m
            except Exception as e:
                logger.error(f"60분봉 조회 에러 ({code}): {e}")
            # 🛡️ 실전 계좌 모드에서는 API 일시 지연 시 절대 가상 샘플 데이터를 섞지 않고 빈 DataFrame 반환
            return pd.DataFrame()

        # Fallback 데이터 (비실전 순수 시뮬레이션 전용)
        try:
            from generate_sample_data import generate_realistic_sample_data
        except ImportError:
            from execution.generate_sample_data import generate_realistic_sample_data
        df_60m, _ = generate_realistic_sample_data(num_days=30)
        return df_60m

    def get_daily_candles(self, code: str) -> pd.DataFrame:
        """일봉 데이터 조회 (60초 단기 캐시로 120틱 고속 조회 여력 확보)"""
        if self.is_real and self.api:
            now_ts = time.time()
            if hasattr(self, '_daily_cache') and code in self._daily_cache:
                c_ts, c_df = self._daily_cache[code]
                if (now_ts - c_ts) < 60.0 and c_df is not None and not c_df.empty:
                    return c_df.copy()
            df_d = self.api.get_daily_candles(code)
            if df_d is not None and not df_d.empty:
                if not hasattr(self, '_daily_cache'):
                    self._daily_cache = {}
                self._daily_cache[code] = (now_ts, df_d)
                return df_d
            # 🛡️ 실전 계좌 모드에서는 API 일시 지연 시 절대 가상 샘플 데이터를 섞지 않고 빈 DataFrame 반환
            return pd.DataFrame()
        try:
            from generate_sample_data import generate_realistic_sample_data
        except ImportError:
            from execution.generate_sample_data import generate_realistic_sample_data
        _, df_d = generate_realistic_sample_data(num_days=40)
        return df_d

    def get_1m_candles(self, code: str, fast_mode: bool = False) -> pd.DataFrame:
        """실전 1분봉 데이터 조회 (분 경계 즉시 갱신 + 1.5~6초 단기 캐시 · RVP 체결강도 및 2분봉 정밀 합성 원천 데이터)"""
        if self.is_real and self.api:
            now_dt = datetime.now()
            now_ts = time.time()
            cur_min = (now_dt.hour, now_dt.minute)
            ttl_sec = 1.5 if fast_mode else 6.0
            if hasattr(self, '_m1_cache') and code in self._m1_cache:
                c_ts, c_min, c_df = self._m1_cache[code]
                if (
                    c_min == cur_min
                    and (now_ts - c_ts) < ttl_sec
                    and isinstance(c_df, pd.DataFrame)
                    and not c_df.empty
                ):
                    return c_df.copy()
            try:
                if hasattr(self.api, 'get_1m_candles'):
                    df_1m = self.api.get_1m_candles(code)
                    if isinstance(df_1m, pd.DataFrame) and not df_1m.empty and len(df_1m) >= 10:
                        if not hasattr(self, '_m1_cache'):
                            self._m1_cache = {}
                        self._m1_cache[code] = (now_ts, cur_min, df_1m)
                        return df_1m
                elif hasattr(self.api, 'real_client') and hasattr(self.api.real_client, 'get_1min_candles'):
                    try:
                        raw = self.api.real_client.get_1min_candles(code, last_n_days=7, limit=2400)
                    except TypeError:
                        raw = self.api.real_client.get_1min_candles(code, last_n_days=5)
                    if raw:
                        df_raw = pd.DataFrame(raw)
                        df_raw.columns = [c.lower() for c in df_raw.columns]
                        if 'time' in df_raw.columns:
                            t_parsed = pd.to_datetime(df_raw['time'], errors='coerce')
                            if not t_parsed.is_monotonic_increasing and t_parsed.is_monotonic_decreasing:
                                df_raw = df_raw.iloc[::-1]
                            df_raw['time'] = t_parsed
                            df_raw = df_raw.dropna(subset=['time']).set_index('time')
                        if isinstance(df_raw, pd.DataFrame) and not df_raw.empty and len(df_raw) >= 10:
                            if not hasattr(self, '_m1_cache'):
                                self._m1_cache = {}
                            self._m1_cache[code] = (now_ts, cur_min, df_raw)
                            return df_raw
            except Exception as e:
                logger.debug(f"1분봉 데이터 조회 에러 ({code}): {e}")
        return pd.DataFrame()

    @staticmethod
    def _resample_1m_to_2m(df_1m: Optional[pd.DataFrame]) -> pd.DataFrame:
        """1분봉 DataFrame을 정확한 2분봉(08:00, 09:00 등 짝수분 경계) OHLCV로 합성"""
        if df_1m is None or df_1m.empty:
            return pd.DataFrame()
        if HAS_REAL_API and 'RealAPIAdapter' in globals() and hasattr(RealAPIAdapter, 'resample_1m_to_2m'):
            return RealAPIAdapter.resample_1m_to_2m(df_1m)
        src = df_1m.copy()
        if not isinstance(src.index, pd.DatetimeIndex):
            t_col = 'time' if 'time' in src.columns else ('datetime' if 'datetime' in src.columns else None)
            if t_col is None:
                return pd.DataFrame()
            src[t_col] = pd.to_datetime(src[t_col], errors='coerce')
            src = src.dropna(subset=[t_col]).set_index(t_col)
        src = src.sort_index()
        agg_spec = {'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last'}
        if 'volume' in src.columns:
            agg_spec['volume'] = 'sum'
        return src.resample('2min').agg(agg_spec).dropna(subset=['close'])

    def get_2m_candles(
        self,
        code: str,
        fast_mode: bool = False,
        df_1m_preloaded: Optional[pd.DataFrame] = None,
    ) -> pd.DataFrame:
        """실전 2분봉 데이터 조회 (2분 경계 즉시 갱신 + 1.5~6초 캐시 · 1분봉 정밀 2분 합성 폴백)"""
        now_dt = datetime.now()
        now_ts = time.time()
        cur_bucket = (now_dt.hour, now_dt.minute // 2)
        ttl_sec = 1.5 if fast_mode else 6.0

        if self.is_real and self.api:
            if hasattr(self, '_m2_cache') and code in self._m2_cache:
                c_ts, c_bucket, c_df = self._m2_cache[code]
                if (
                    c_bucket == cur_bucket
                    and (now_ts - c_ts) < ttl_sec
                    and isinstance(c_df, pd.DataFrame)
                    and not c_df.empty
                ):
                    return c_df.copy()
            try:
                df_2m = pd.DataFrame()
                if hasattr(self.api, 'get_2m_candles'):
                    try:
                        df_2m = self.api.get_2m_candles(code, df_1m_preloaded=df_1m_preloaded)
                    except TypeError:
                        df_2m = self.api.get_2m_candles(code)
                    # 어댑터 반환값이 실제로 2분 간격인지 재확인 (1분봉 혼입 원천 차단)
                    if (
                        isinstance(df_2m, pd.DataFrame)
                        and not df_2m.empty
                        and isinstance(df_2m.index, pd.DatetimeIndex)
                        and len(df_2m) >= 5
                    ):
                        diffs = df_2m.index.to_series().diff().dt.total_seconds().dropna()
                        if not diffs.empty and float(diffs.median()) < 90.0:
                            df_2m = self._resample_1m_to_2m(df_2m)
                if not (isinstance(df_2m, pd.DataFrame) and not df_2m.empty and len(df_2m) >= 10):
                    src_1m = (
                        df_1m_preloaded
                        if (isinstance(df_1m_preloaded, pd.DataFrame) and not df_1m_preloaded.empty)
                        else self.get_1m_candles(code, fast_mode=fast_mode)
                    )
                    if isinstance(src_1m, pd.DataFrame) and not src_1m.empty:
                        df_2m = self._resample_1m_to_2m(src_1m)
                if isinstance(df_2m, pd.DataFrame) and not df_2m.empty and len(df_2m) >= 10:
                    if not hasattr(self, '_m2_cache'):
                        self._m2_cache = {}
                    self._m2_cache[code] = (now_ts, cur_bucket, df_2m)
                    return df_2m
            except Exception as e:
                logger.debug(f"2분봉 데이터 조회 에러 ({code}): {e}")

        if isinstance(df_1m_preloaded, pd.DataFrame) and not df_1m_preloaded.empty:
            return self._resample_1m_to_2m(df_1m_preloaded)
        return pd.DataFrame()

    def get_3m_candles(self, code: str) -> pd.DataFrame:
        """실전 3분봉 데이터 조회 (10초 단기 캐시 적용 · 3분봉 SMA 5-20 데드크로스 판정용)"""
        if self.is_real and self.api:
            now_ts = time.time()
            if hasattr(self, '_m3_cache') and code in self._m3_cache:
                c_ts, c_df = self._m3_cache[code]
                if (now_ts - c_ts) < 10.0 and c_df is not None and not c_df.empty:
                    return c_df.copy()
            try:
                if hasattr(self.api, 'get_3m_candles'):
                    df_3m = self.api.get_3m_candles(code)
                    if df_3m is not None and not df_3m.empty and len(df_3m) >= 10:
                        if not hasattr(self, '_m3_cache'):
                            self._m3_cache = {}
                        self._m3_cache[code] = (now_ts, df_3m)
                        return df_3m
                elif hasattr(self.api, 'real_client') and hasattr(self.api.real_client, 'get_3min_candles'):
                    try:
                        raw = self.api.real_client.get_3min_candles(code, last_n_days=30, limit=2400)
                    except TypeError:
                        raw = self.api.real_client.get_3min_candles(code, last_n_days=30)
                    if raw:
                        df_raw = pd.DataFrame(raw)
                        df_raw.columns = [c.lower() for c in df_raw.columns]
                        if 'time' in df_raw.columns:
                            t_parsed = pd.to_datetime(df_raw['time'], errors='coerce')
                            if not t_parsed.is_monotonic_increasing and t_parsed.is_monotonic_decreasing:
                                df_raw = df_raw.iloc[::-1]
                            df_raw['time'] = t_parsed
                            df_raw = df_raw.dropna(subset=['time']).set_index('time')
                        if not df_raw.empty and len(df_raw) >= 10:
                            if not hasattr(self, '_m3_cache'):
                                self._m3_cache = {}
                            self._m3_cache[code] = (now_ts, df_raw)
                        return df_raw
            except Exception as e:
                logger.debug(f"3분봉 데이터 조회 에러 ({code}): {e}")
        return pd.DataFrame()

    def get_10m_candles(self, code: str) -> pd.DataFrame:
        """실전 10분봉 데이터 조회 (TEMA 15·30·60·120 실차트 일치용 1500봉 확보)"""
        if self.is_real and self.api:
            try:
                if hasattr(self.api, 'get_10m_candles'):
                    df_10m = self.api.get_10m_candles(code)
                    if df_10m is not None and not df_10m.empty and len(df_10m) >= 10:
                        return df_10m
                elif hasattr(self.api, 'real_client') and hasattr(self.api.real_client, 'get_10min_candles'):
                    raw = self.api.real_client.get_10min_candles(code, last_n_days=60, limit=1500)
                    if raw:
                        df_raw = pd.DataFrame(raw)
                        df_raw.columns = [c.lower() for c in df_raw.columns]
                        if 'time' in df_raw.columns:
                            t_parsed = pd.to_datetime(df_raw['time'], errors='coerce')
                            if not t_parsed.is_monotonic_increasing and t_parsed.is_monotonic_decreasing:
                                df_raw = df_raw.iloc[::-1]
                            df_raw['time'] = t_parsed
                            df_raw = df_raw.dropna(subset=['time']).set_index('time')
                        return df_raw
            except Exception as e:
                logger.debug(f"10분봉 데이터 조회 에러 ({code}): {e}")
        return pd.DataFrame()

    def get_120t_candles(self, code: str) -> pd.DataFrame:
        """실전 120틱 데이터 조회 (TEMA 15·30·60·120 실차트 일치용 1800봉 확보)"""
        if self.is_real and self.api:
            try:
                if hasattr(self.api, 'get_120t_candles'):
                    df_120t = self.api.get_120t_candles(code)
                    if df_120t is not None and not df_120t.empty and len(df_120t) >= 10:
                        return df_120t
                elif hasattr(self.api, 'real_client') and hasattr(self.api.real_client, 'get_tick_data'):
                    raw = self.api.real_client.get_tick_data(code, tick_unit="120", limit=1800)
                    if raw:
                        df_raw = pd.DataFrame(raw)
                        df_raw.columns = [c.lower() for c in df_raw.columns]
                        if 'time' in df_raw.columns:
                            t_parsed = pd.to_datetime(df_raw['time'], errors='coerce')
                            if not t_parsed.is_monotonic_increasing and t_parsed.is_monotonic_decreasing:
                                df_raw = df_raw.iloc[::-1]
                        return df_raw.reset_index(drop=True)
            except Exception as e:
                logger.debug(f"120틱 데이터 조회 에러 ({code}): {e}")
        return pd.DataFrame()

    def _rollback_strategy_state(self, strat: Optional[ThemeGate60mStrategy], order: Optional[TradeOrder],
                                 prev_pos: Optional[PositionTracker], prev_cash: Optional[float]):
        """주문 미발송/API 거절 시 전략 포지션 및 예수금 원자적 롤백(Atomic Rollback)"""
        if not strat:
            return
        if prev_pos is not None:
            strat.position = copy.deepcopy(prev_pos)
        if prev_cash is not None:
            strat.cash = prev_cash
        if order is not None and strat.trade_history and strat.trade_history[-1] == order:
            strat.trade_history.pop()
        if strat.position.state in (StrategyState.IDLE, StrategyState.TERMINATED):
            f_code = getattr(self, 'focus_stock_code', None)
            if f_code and self.strategies.get(f_code) is strat:
                self.focus_stock_code = None

    def execute_order(
        self,
        code: str,
        name: str,
        order: TradeOrder,
        prev_pos: Optional[PositionTracker] = None,
        prev_cash: Optional[float] = None
    ):
        """실전 주문 전송 (안전 장치 검사 및 실패 시 원자적 롤백 보장)"""
        is_active, session_name, exchange_hint = get_market_session()
        strat = self.strategies.get(code)
        
        # 1. 장운영 시간 안전 검사 (실전 모드 시 장외 주문 원천 차단 및 상태 롤백)
        if not is_active and not self.dry_run:
            logger.warning(
                f"⏸️ [장외/준비 시간 주문 차단] [{name}({code})] {order.action} 신호 감지됨. "
                f"현재 상태는 '{session_name}'이므로 실전 주문을 발송하지 않고 이전 상태로 안전 복원합니다."
            )
            self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
            return

        # 2. 매수 집행 (1차 50% 또는 2차 50%)
        if order.action in ["BUY_1", "BUY_2"]:
            if order.qty <= 0:
                logger.warning(f"⚠️ [매수 스킵] [{name}({code})] 매수 수량이 0주 이하({order.qty})이므로 주문을 발송하지 않습니다.")
                self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                return

            # ⚡ 돌파 역선택(Adverse Selection) 및 미체결 방지: +1~2호가 공격적 스마트 지정가 산출 (상한 슬리피지 +0.3% 이내)
            buy_price = get_smart_buy_price(order.price) if order.price > 0 else 0
            if buy_price <= 0:
                logger.warning(f"⚠️ [매수 스킵] [{name}({code})] 유효 매수가 산출 실패({buy_price}) ➔ 이전 상태로 복원합니다.")
                self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                return
            if strat and buy_price > 0:
                if order.action == "BUY_1":
                    strat.position.avg_price = buy_price
                    strat.position.first_buy_price = buy_price
                elif order.action == "BUY_2":
                    strat.position.second_buy_price = buy_price
                    p_qty = prev_pos.total_qty if prev_pos else max(0, strat.position.total_qty - order.qty)
                    p_avg = prev_pos.avg_price if (prev_pos and prev_pos.avg_price > 0) else strat.position.first_buy_price
                    tot_q = strat.position.total_qty if strat.position.total_qty > 0 else (p_qty + order.qty)
                    if tot_q > 0 and p_qty > 0 and p_avg > 0:
                        strat.position.avg_price = ((p_qty * p_avg) + (order.qty * buy_price)) / tot_q
                    else:
                        strat.position.avg_price = buy_price

            if order.action == "BUY_1":
                self.focus_stock_code = code
                if getattr(self, 'sticky_leader', None) and self.sticky_leader.get('code') == code:
                    self.sticky_leader = None

            if self.dry_run:
                buy_msg = (
                    f"💻 [가상매매(DRY-RUN) 매수 체결] [{name}({code})] {order.action} | 세션: {session_name} | "
                    f"수량: {order.qty}주 | 체결가: {buy_price:,.0f}원 | 사유: {order.reason}"
                )
                logger.info(buy_msg)
                try:
                    with open(self.dryrun_stats['log_path'], "a", encoding="utf-8") as lf:
                        lf.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {buy_msg}\n")
                except Exception:
                    pass
                return

            logger.info(f"🚀 [실전 매수 발송(+1~2호가 스마트지정가)] [{name}({code})] {order.action} | 세션: {session_name} ({exchange_hint}) | 수량: {order.qty}주 | 지정가: {buy_price:,.0f}원")
            if self.is_real and self.api:
                if not hasattr(self, 'base_holdings_qty'):
                    self.base_holdings_qty = {}
                if code not in self.base_holdings_qty:
                    cached_h = self._cached_real_holdings.get(code, {})
                    self.base_holdings_qty[code] = int(cached_h.get('qty', 0) or 0)
                order_no = self.api.place_buy_order(code, order.qty, price=buy_price, order_type="00")
                if not order_no:
                    logger.error(f"   ❌ [매수 주문 실패/거부] [{name}({code})] API 응답 없음 ➔ 전략 상태를 주문 이전으로 안전 롤백합니다.")
                    self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                    return
                if getattr(self, 'ws_client', None) is not None and hasattr(self.ws_client, 'subscribe_focus_orderbook_sync'):
                    try:
                        self.ws_client.subscribe_focus_orderbook_sync(code, exchange_hint=exchange_hint)
                    except TypeError:
                        self.ws_client.subscribe_focus_orderbook_sync(code)
                logger.info(f"   ✅ [매수 접수 완료] 주문번호: {order_no} (15초 미체결 감시 타이머 가동)")
                self.pending_buy_orders[code] = {
                    'order_no': str(order_no),
                    'action': order.action,
                    'qty': order.qty,
                    'price': buy_price,
                    'timestamp': time.time(),
                    'prev_pos': copy.deepcopy(prev_pos) if prev_pos is not None else None,
                    'prev_cash': prev_cash,
                    'order': order
                }

        # 3. 매도 집행 (분할 익절/전량 청산 · 봇 진입 수량 한정 매도 및 기존 계좌 자산 절대 보호)
        elif order.action in ["PARTIAL_TAKE_PROFIT", "TAKE_PROFIT", "STOP_LOSS", "TERMINATE_EXIT"]:
            self.pending_buy_orders.pop(code, None)

            # 🛡️ [철통 자산 보호 1단계: 봇 직접 매수 포지션 검증 (매도 시 초기화된 strat.position 대비 prev_pos 병행 참조)]
            entry_mode = (
                strat.position.entry_mode
                if (strat and strat.position.entry_mode)
                else (prev_pos.entry_mode if prev_pos else "")
            )
            if not entry_mode or entry_mode not in self.BOT_ENTRY_MODES:
                logger.error(
                    f"🛑 [기존 계좌 보유 자산 보호 긴급 차단] [{name}({code})] 봇이 당일 매수한 포지션이 아닙니다 (entry_mode: '{entry_mode}'). "
                    f"대표님의 기존 투자 자산(한화에어로스페이스 등) 보호를 위해 매도 주문 발송을 100% 원천 차단합니다!"
                )
                if strat:
                    strat.position = PositionTracker()
                    strat.position.state = StrategyState.IDLE
                return

            account_holding_qty = 0
            if self.is_real and self.api:
                cur_holdings = self.api.get_account_holdings()
                if not bool(getattr(self.api, 'last_holdings_fetch_ok', True)):
                    logger.warning(f"⚠️ [{name}({code})] 매도 전 계좌 조회 일시 실패 ➔ 기존 포지션 보호를 위해 이번 매도 사이클 보류(상태 복원)")
                    self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                    return
                account_holding_qty = cur_holdings.get(code, {}).get('qty', 0)
            else:
                account_holding_qty = self.active_holdings.get(code, {}).get('qty', 0)

            base_q = int(getattr(self, 'base_holdings_qty', {}).get(code, 0))
            if base_q == 0 and prev_pos and int(getattr(prev_pos, 'base_account_qty', 0) or 0) > 0:
                base_q = int(prev_pos.base_account_qty)
            elif base_q == 0 and strat and int(getattr(strat.position, 'base_account_qty', 0) or 0) > 0:
                base_q = int(strat.position.base_account_qty)

            strat_qty = strat.position.total_qty if strat else 0
            prev_qty = prev_pos.total_qty if prev_pos else 0
            order_qty = order.qty if order else 0
            bot_sellable_real = max(0, account_holding_qty - base_q)
            effective_qty = bot_sellable_real if (self.is_real and not self.dry_run) else max(bot_sellable_real, strat_qty, prev_qty, order_qty)

            # 🛡️ [관종 1주 마커 및 미체결 계좌 보유 0주 보호 원칙]
            is_unprotected_scouting_one = (
                base_q == 0
                and effective_qty == 1
                and not (prev_pos and prev_pos.total_qty == 1 and prev_pos.entry_mode in self.BOT_ENTRY_MODES)
            )
            if effective_qty <= 0 or is_unprotected_scouting_one:
                logger.warning(
                    f"🛡️ [기존보유/관종 1주 절대 보호] [{name}({code})] 계좌 {account_holding_qty}주 중 봇 매도 가능 수량={effective_qty}주(기존보존={base_q}주). "
                    f"매도 주문 발송을 원천 차단하고 기존 자산을 보존합니다."
                )
                if strat and strat.position.state not in (StrategyState.PROFIT_TAKEN, StrategyState.TERMINATED):
                    strat.position = PositionTracker()
                    strat.position.state = StrategyState.IDLE
                    strat.position.base_account_qty = max(base_q, account_holding_qty)
                return

            # 실전 매도시 실계좌 보유수량이 기존분 이하이면 매도 차단
            if self.is_real and not self.dry_run and bot_sellable_real <= 0:
                logger.warning(f"⚠️ [매도 스킵] [{name}({code})] 실계좌 봇 매수 가능 수량이 0주(기존 {base_q}주 보존)이므로 상태를 동기화합니다.")
                if strat and strat.position.state not in (StrategyState.PROFIT_TAKEN, StrategyState.TERMINATED):
                    strat.position = PositionTracker()
                return

            # 🛡️ [철통 자산 보호 2단계: 분할익절/전량청산 수량 봇 매수분 한정 엄격 제한]
            if order.action == "PARTIAL_TAKE_PROFIT":
                bot_target_qty = order_qty if order_qty > 0 else (prev_qty // 2 if prev_qty >= 2 else 1)
            else:
                bot_target_qty = (
                    prev_qty if prev_qty > 0
                    else (order_qty if order_qty > 0 else (strat_qty if strat_qty > 0 else self.fixed_qty))
                )
            max_bot_qty = max(bot_target_qty, self.fixed_qty * 2) if self.fixed_qty > 0 else effective_qty
            final_sell_qty = min(effective_qty, bot_target_qty, max_bot_qty)
            if final_sell_qty <= 0:
                logger.warning(f"⚠️ [매도 스킵] [{name}({code})] 매도 가능 수량이 0주이므로 주문을 발송하지 않습니다.")
                return

            # 매도가 결정 (포지션 초기화 전 스냅샷 단가까지 안전하게 확보)
            fallback_price = 0.0
            if strat and strat.position.avg_price > 0:
                fallback_price = strat.position.avg_price
            elif prev_pos and prev_pos.avg_price > 0:
                fallback_price = prev_pos.avg_price
            raw_price = order.price if (order.price and order.price > 0) else fallback_price
            sell_price = align_to_tick(raw_price) if raw_price > 0 else 0
            is_partial = (order.action == "PARTIAL_TAKE_PROFIT")

            avg_buy_p = fallback_price if fallback_price > 0 else sell_price
            est_net_pnl_pct = ((sell_price - avg_buy_p) / avg_buy_p * 100.0 - 0.23) if avg_buy_p > 0 else 0.0

            if self.dry_run:
                gross_pnl = (sell_price - avg_buy_p) * final_sell_qty
                fee_tax = (sell_price * final_sell_qty) * 0.0023
                net_pnl = gross_pnl - fee_tax
                net_pnl_pct = est_net_pnl_pct

                self.dryrun_stats['trades'] += 1
                if net_pnl >= 0:
                    self.dryrun_stats['wins'] += 1
                else:
                    self.dryrun_stats['losses'] += 1
                self.dryrun_stats['realized_net_pnl'] += net_pnl
                self.dryrun_stats['virtual_cash'] = self.dryrun_stats['initial_seed'] + self.dryrun_stats['realized_net_pnl']

                tot_t = self.dryrun_stats['trades']
                win_rate = (self.dryrun_stats['wins'] / tot_t * 100.0) if tot_t > 0 else 0.0
                cum_ret = (self.dryrun_stats['realized_net_pnl'] / self.dryrun_stats['initial_seed'] * 100.0) if self.dryrun_stats['initial_seed'] > 0 else 0.0
                act_tag = "50% 분할 익절" if is_partial else "전량 매도"

                sell_msg = (
                    f"💻 [가상매매(DRY-RUN) {act_tag} 체결] [{name}({code})] {order.action} | 수량: {final_sell_qty}주 | "
                    f"매수가: {avg_buy_p:,.0f}원 ➔ 매도가: {sell_price:,.0f}원 | 순수익: {net_pnl:+,.0f}원 ({net_pnl_pct:+.2f}%) | "
                    f"사유: {order.reason} | 📊 누적성적: {self.dryrun_stats['wins']}승 {self.dryrun_stats['losses']}패(승률 {win_rate:.1f}%), "
                    f"누적순손익: {self.dryrun_stats['realized_net_pnl']:+,.0f}원({cum_ret:+.2f}%)"
                )
                logger.info(sell_msg)
                try:
                    with open(self.dryrun_stats['log_path'], "a", encoding="utf-8") as lf:
                        lf.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {sell_msg}\n")
                except Exception:
                    pass

                # 전략 상태 보존: REENTRY_HOLDING(분할익절 코어) / PROFIT_TAKEN(익절대기) / STOPPED_OUT(손절냉각)
                if strat:
                    if not is_partial and strat.position.state not in (
                        StrategyState.PROFIT_TAKEN,
                        StrategyState.STOPPED_OUT,
                        StrategyState.TERMINATED,
                    ):
                        exit_st = StrategyState.STOPPED_OUT if order.action == "STOP_LOSS" else StrategyState.PROFIT_TAKEN
                        strat.position = PositionTracker(
                            state=exit_st,
                            trade_count_today=strat.position.trade_count_today,
                            wave_no=strat.position.wave_no,
                            session_high_price=strat.position.session_high_price,
                            consecutive_losses=strat.position.consecutive_losses,
                            realized_pnl_pct_today=strat.position.realized_pnl_pct_today,
                            last_exit_price=sell_price,
                            last_exit_time=time.time(),
                            last_exit_pnl_pct=net_pnl_pct,
                            base_account_qty=getattr(strat.position, 'base_account_qty', 0),
                            last_entry_gc_key=getattr(strat.position, 'last_entry_gc_key', ''),
                        )
                    if hasattr(self, '_save_stock_wave_context'):
                        self._save_stock_wave_context(code, strat.position)
                for st_obj in self.strategies.values():
                    if st_obj.position.state in (StrategyState.IDLE, StrategyState.PROFIT_TAKEN, StrategyState.STOPPED_OUT):
                        st_obj.cash = self.dryrun_stats['virtual_cash']

                if not is_partial:
                    self.account_realized_pnl_pct_today = float(getattr(self, 'account_realized_pnl_pct_today', 0.0) or 0.0) + net_pnl_pct
                    cd_sec = 120.0 if order.action == "STOP_LOSS" else 5.0
                    self.sold_cooldowns[code] = time.time() + cd_sec
                    if getattr(self, 'focus_stock_code', None) == code:
                        self.focus_stock_code = None
                    if getattr(self, 'sticky_leader', None) and self.sticky_leader.get('code') == code:
                        self.sticky_leader = None
                    self._last_idle_scan_ts = 0.0
                    logger.info(
                        f"   ✅ [{name}({code})] 모의 전량 매도 완료 ({cd_sec:.0f}s 냉각 대기 후 1/1 슬롯 개방 · 계좌일손익 {self.account_realized_pnl_pct_today:+.2f}%)"
                    )
                    self.completed_trades_today += 1
                else:
                    rem_q = strat.position.total_qty if strat else 0
                    logger.info(f"   🌗 [{name}({code})] 모의 50% 분할 익절 완료 ➔ 잔여 코어 {rem_q}주 홀딩 & 재불타기 감시(REENTRY_HOLDING)")
                return

            if exchange_hint in ("NXT", "AFTER"):
                sell_order_type = "00"  # 애프터·프리마켓 지정가 필수 (2026 통합 애프터마켓 포함)
                best_bid = self.strength_engine.get_state(code).bid1 if hasattr(self, 'strength_engine') else 0.0
                nxt_sell_price = get_smart_sell_price(sell_price, best_bid=best_bid) or sell_price
                exec_sell_price = nxt_sell_price
                if exec_sell_price <= 0:
                    logger.warning(f"⚠️ [매도 스킵] [{name}({code})] 지정가 세션 유효 매도가 산출 실패({exec_sell_price}) ➔ 포지션 복원")
                    self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                    return
                logger.info(f"🚨 [실전 매도 발송({exchange_hint} 지정가)] [{name}({code})] {order.action} | 세션: {session_name} | 수량: {final_sell_qty}주 (봇 매수분 한정) | 지정가: {exec_sell_price:,.0f}원 | 사유: {order.reason}")
            else:
                sell_order_type = "03"  # KRX 정규장 시장가
                exec_sell_price = sell_price
                logger.info(f"🚨 [실전 매도 발송(KRX 시장가)] [{name}({code})] {order.action} | 세션: {session_name} | 수량: {final_sell_qty}주 (봇 매수분 한정) | 기준가: {exec_sell_price:,.0f}원 | 사유: {order.reason}")

            if self.is_real and self.api:
                order_no = self.api.place_sell_order(code, final_sell_qty, price=exec_sell_price, order_type=sell_order_type)
                if not order_no:
                    logger.error(f"   ❌ [{'분할 익절' if is_partial else '전량 매도'} 주문 실패/거부] [{name}({code})] API 응답 없음 ➔ 다음 사이클 즉시 재시도를 위해 포지션 상태를 보존합니다.")
                    self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                    return
                logger.info(f"   ✅ [{'50% 분할 익절' if is_partial else '전량 매도'} 접수 완료] 주문번호: {order_no}")
                if exchange_hint in ("NXT", "AFTER") and not self.dry_run and hasattr(self, 'pending_sell_orders'):
                    self.pending_sell_orders[code] = {
                        'order_no': str(order_no),
                        'qty': final_sell_qty,
                        'price': exec_sell_price,
                        'timestamp': time.time(),
                    }

            if strat:
                if not is_partial and strat.position.state not in (
                    StrategyState.PROFIT_TAKEN,
                    StrategyState.STOPPED_OUT,
                    StrategyState.TERMINATED,
                ):
                    exit_st = StrategyState.STOPPED_OUT if order.action == "STOP_LOSS" else StrategyState.PROFIT_TAKEN
                    strat.position = PositionTracker(
                        state=exit_st,
                        trade_count_today=strat.position.trade_count_today,
                        wave_no=strat.position.wave_no,
                        session_high_price=strat.position.session_high_price,
                        consecutive_losses=strat.position.consecutive_losses,
                        realized_pnl_pct_today=strat.position.realized_pnl_pct_today,
                        last_exit_price=exec_sell_price,
                        last_exit_time=time.time(),
                        last_exit_pnl_pct=est_net_pnl_pct,
                        base_account_qty=getattr(strat.position, 'base_account_qty', 0),
                        last_entry_gc_key=getattr(strat.position, 'last_entry_gc_key', ''),
                    )
                if hasattr(self, '_save_stock_wave_context'):
                    self._save_stock_wave_context(code, strat.position)

            if not is_partial:
                real_pnl_pct = (
                    float(strat.position.last_exit_pnl_pct)
                    if (strat and getattr(strat.position, 'last_exit_pnl_pct', None) is not None and strat.position.last_exit_time > 0)
                    else est_net_pnl_pct
                )
                self.account_realized_pnl_pct_today = float(getattr(self, 'account_realized_pnl_pct_today', 0.0) or 0.0) + real_pnl_pct
                cd_sec = 120.0 if order.action == "STOP_LOSS" else 5.0
                self.sold_cooldowns[code] = time.time() + cd_sec
                if getattr(self, 'focus_stock_code', None) == code:
                    self.focus_stock_code = None
                if getattr(self, 'sticky_leader', None) and self.sticky_leader.get('code') == code:
                    self.sticky_leader = None
                self._last_idle_scan_ts = 0.0
                logger.info(
                    f"   ✅ [{name}({code})] 전량 매도 완료 (당일 순환 {self.completed_trades_today + 1}회 · "
                    f"{cd_sec:.0f}s 대기 · 계좌일손익 {self.account_realized_pnl_pct_today:+.2f}%)"
                )
                self.completed_trades_today += 1
            else:
                rem_q = strat.position.total_qty if strat else 0
                logger.info(f"   🌗 [{name}({code})] 50% 분할 익절 완료 ➔ 잔여 코어 {rem_q}주 홀딩 & 재불타기 감시(REENTRY_HOLDING)")

    def _ensure_top10_background_strength(self, target_codes: list[str]):
        """
        Top 10 및 보유 전 종목의 실시간 체결강도(0B+0D 스트림 + 직렬 ka10003 워밍업)가
        보유 중에도 백그라운드에서 끊김 없이 계측되도록 보장합니다.
        """
        if not target_codes:
            return
        is_act, _, ex_hint = get_market_session()
        ex = ex_hint if is_act and ex_hint in ("KRX", "NXT", "AFTER") else "KRX"
        prev_ex = getattr(self, '_last_ws_session_exchange', '')
        if prev_ex and prev_ex != ex:
            if hasattr(self, '_ka10003_seeded_codes'):
                self._ka10003_seeded_codes.clear()
        self._last_ws_session_exchange = ex

        if getattr(self, 'ws_client', None) is not None and hasattr(self.ws_client, 'sync_top10_stream_sync'):
            self.ws_client.sync_top10_stream_sync(target_codes, exchange_hint=ex)

        if not (self.is_real and self.api and hasattr(self.api, 'get_recent_ticks_ka10003')):
            return
        if not hasattr(self, 'strength_engine') or self.strength_engine is None:
            return

        seeded_set = getattr(self, '_ka10003_seeded_codes', None)
        q_lock = getattr(self, '_ka10003_warmup_lock', None)
        q_list = getattr(self, '_ka10003_warmup_queue', None)
        if seeded_set is None or q_lock is None or q_list is None:
            return

        added = False
        with q_lock:
            for code in target_codes[:12]:
                cc = self._normalize_stock_code(code)
                if not cc or cc in seeded_set or cc in q_list:
                    continue
                st = self.strength_engine.get_state(cc)
                if st.tick_count >= 10 and (time.time() - st.last_tick_ts) < 30.0:
                    seeded_set.add(cc)
                    continue
                q_list.append(cc)
                added = True

            if (added or q_list) and not getattr(self, '_ka10003_worker_running', False):
                self._ka10003_worker_running = True
                threading.Thread(target=self._run_ka10003_warmup_worker, name="KA10003WarmupWorker", daemon=True).start()

    def _run_ka10003_warmup_worker(self):
        """Top 10 후보에 한해 ka10003 체결 내역을 단일 스레드 직렬로 완만히 시드합니다."""
        try:
            while True:
                with self._ka10003_warmup_lock:
                    if not self._ka10003_warmup_queue:
                        self._ka10003_worker_running = False
                        break
                    c_code = self._ka10003_warmup_queue.pop(0)
                    self._ka10003_seeded_codes.add(c_code)
                try:
                    ticks = self.api.get_recent_ticks_ka10003(c_code, limit=80)
                    if ticks:
                        _, _, ex_hint = get_market_session()
                        v_ref = getattr(self, '_v_ref_1m_cache', {}).get(c_code, 0.0)
                        self.strength_engine.seed_from_ka10003(
                            c_code, ticks, v_ref_1m=v_ref, is_nxt=(ex_hint in ("NXT", "AFTER"))
                        )
                except Exception:
                    pass
                time.sleep(0.30)
        finally:
            with self._ka10003_warmup_lock:
                self._ka10003_worker_running = False

    def get_active_stock_code(self, exclude_codes: Optional[set[str]] = None) -> str | None:
        """
        👑 [대표님 지시]: 로직으로 사지 않은 기존 보유종목은 100% 완전 제외하고,
        '봇이 로직으로 직접 매수한 활성 종목(1종목)'만 반환합니다.
        - 봇 직접 매수 증표:
          1) entry_mode 가 self.BOT_ENTRY_MODES (예: "3M_TEMA") 중 하나여야 함
          2) 전략 상태가 FIRST_BUY_DONE 또는 FULL_POSITION 이어야 함
          3) 봇 매수 수량(total_qty) > 0 이어야 함
        - 로직으로 사지 않은 기존 중장기 보유주식(한화에어로스페이스 등) 및 관심 1주 마커는 슬롯을 점유하지 않습니다!
        """
        for code, strat in self.strategies.items():
            if exclude_codes and code in exclude_codes:
                continue
            
            entry_mode = getattr(strat.position, 'entry_mode', '')
            is_bot_trade = entry_mode in self.BOT_ENTRY_MODES
            is_active_state = strat.position.state in [
                StrategyState.FIRST_BUY_DONE,
                StrategyState.FULL_POSITION,
                StrategyState.REENTRY_HOLDING,
            ]
            has_qty = strat.position.total_qty > 0

            if is_bot_trade and is_active_state and has_qty:
                return code
        return None

    def get_focused_stock_code(self, exclude_codes: Optional[set[str]] = None) -> str | None:
        """
        현재 보유 또는 미체결 매수 진행 중인 1종목 코드를 반환합니다.
        무규제 1종목 슬롯 원칙에 따라 전량 매도 완료 시 즉시 해제되어 모든 Top10 종목이 공정하게 다음 2분봉 TEMA 60-120 GC · 시가 3분 진입 기회를 가집니다.
        """
        active = self.get_active_stock_code(exclude_codes=exclude_codes)
        if active:
            self.focus_stock_code = active
            return active

        f_code = getattr(self, 'focus_stock_code', None)
        if f_code:
            if f_code in getattr(self, 'pending_buy_orders', {}):
                if not exclude_codes or f_code not in exclude_codes:
                    return f_code
            self.focus_stock_code = None
            if getattr(self, 'sticky_leader', None) and self.sticky_leader.get('code') == f_code:
                self.sticky_leader = None
        return None

    @staticmethod
    def _extract_today_rows(df: Optional[pd.DataFrame], today_str: str) -> pd.DataFrame:
        """일중 분봉/120틱 DataFrame에서 당일(today_str: YYYYMMDD) 행만 안전하게 추출합니다."""
        if df is None or df.empty:
            return pd.DataFrame()
        try:
            if isinstance(df.index, pd.DatetimeIndex):
                mask = df.index.strftime('%Y%m%d') == today_str
                return df.loc[mask]
            for col in ('date', 'time', 'dt', 'cntr_tm'):
                if col in df.columns:
                    norm = (
                        df[col].astype(str)
                        .str.replace('-', '', regex=False)
                        .str.replace('/', '', regex=False)
                        .str.strip()
                        .str[:8]
                    )
                    return df.loc[norm == today_str]
            if not isinstance(df.index, pd.RangeIndex):
                idx_norm = (
                    df.index.astype(str)
                    .str.replace('-', '', regex=False)
                    .str.replace('/', '', regex=False)
                    .str.strip()
                    .str[:8]
                )
                return df.loc[idx_norm == today_str]
        except Exception:
            pass
        return pd.DataFrame()

    def _compute_liquidity_metrics(
        self,
        tick_close: float,
        df_daily: Optional[pd.DataFrame] = None,
        df_60m: Optional[pd.DataFrame] = None,
        df_120t: Optional[pd.DataFrame] = None,
        today_str: Optional[str] = None,
        df_10m: Optional[pd.DataFrame] = None,
        df_3m: Optional[pd.DataFrame] = None,
    ) -> Dict[str, Any]:
        """당일 거래량/거래대금(억원), 전일 거래대금(억원), 당일 3분봉(또는 10분/120틱) 형성 봉수를 산출합니다. (NXT 0원 일봉 보정 포함)"""
        today_str = (today_str or datetime.now().strftime('%Y%m%d')).replace('-', '').replace('/', '').strip()[:8]

        def _safe_float(val: Any, default: float = 0.0) -> float:
            try:
                f = float(val)
                return f if np.isfinite(f) else default
            except (TypeError, ValueError):
                return default

        def _row_date_str(row: pd.Series, idx_val: Any = None) -> str:
            raw = row.get('date', '') if hasattr(row, 'get') else ''
            s = str(raw).replace('-', '').replace('/', '').strip()[:8]
            if not s and idx_val is not None:
                s = str(idx_val).replace('-', '').replace('/', '').strip()[:8]
            return s

        vol_daily_today = 0.0
        val_daily_today = 0.0
        prev_day_vol = 0.0
        prev_day_val_eok = 0.0
        day_open_p = 0.0
        has_today_daily = False

        if df_daily is not None and not df_daily.empty:
            last_daily = df_daily.iloc[-1]
            last_daily_dt = _row_date_str(last_daily, df_daily.index[-1])
            has_today_daily = (last_daily_dt == today_str)

            if has_today_daily:
                vol_daily_today = _safe_float(last_daily.get('volume', 0.0))
                raw_tv = _safe_float(last_daily.get('trading_value', 0.0))
                if raw_tv > 0:
                    val_daily_today = raw_tv
                elif vol_daily_today > 0:
                    val_daily_today = vol_daily_today * _safe_float(last_daily.get('close', tick_close), tick_close)
                day_open_p = _safe_float(last_daily.get('open', 0.0))
                prev_row = df_daily.iloc[-2] if len(df_daily) >= 2 else None
            else:
                prev_row = last_daily

            if prev_row is not None:
                prev_close = _safe_float(prev_row.get('close', 0.0))
                prev_day_vol = _safe_float(prev_row.get('volume', 0.0))
                raw_prev_tv = _safe_float(prev_row.get('trading_value', 0.0))
                if raw_prev_tv > 0:
                    prev_day_val_eok = raw_prev_tv / 100_000_000.0
                elif prev_close > 0 and prev_day_vol > 0:
                    prev_day_val_eok = (prev_day_vol * prev_close) / 100_000_000.0

        def _sum_intraday(df: Optional[pd.DataFrame]) -> Tuple[float, float, int, float]:
            today_df = self._extract_today_rows(df, today_str)
            if today_df.empty:
                return 0.0, 0.0, 0, 0.0
            vols = pd.to_numeric(today_df['volume'], errors='coerce').fillna(0.0) if 'volume' in today_df else pd.Series(0.0, index=today_df.index)
            closes = pd.to_numeric(today_df['close'], errors='coerce').fillna(_safe_float(tick_close)) if 'close' in today_df else pd.Series(_safe_float(tick_close), index=today_df.index)
            first_open = _safe_float(today_df.iloc[0].get('open', 0.0)) if 'open' in today_df else 0.0
            return float(vols.sum()), float((vols * closes).sum()), int(len(today_df)), first_open

        df_intraday = df_3m if df_3m is not None else (df_10m if df_10m is not None else df_120t)
        bar_timeframe = "3m" if df_3m is not None else ("10m" if df_10m is not None else "120t")
        vol_60m_today, val_60m_today, bars_60m_today, open_60m_today = _sum_intraday(df_60m)
        vol_120t_today, val_120t_today, t120_today_bars, _ = _sum_intraday(df_intraday)

        if day_open_p <= 0 and open_60m_today > 0:
            day_open_p = open_60m_today

        # NXT 프리마켓(08:00~08:50)에는 일봉 volume이 0이므로 60분봉/3분봉 당일 합산치로 자동 보정
        today_vol = max(vol_daily_today, vol_60m_today, vol_120t_today)
        today_val_won = max(val_daily_today, val_60m_today, val_120t_today)
        if today_val_won <= 0 and today_vol > 0:
            today_val_won = today_vol * float(tick_close or 0.0)
        today_val_eok = today_val_won / 100_000_000.0

        return {
            'today_str': today_str,
            'has_today_daily': has_today_daily,
            'day_open_p': day_open_p,
            'today_vol': today_vol,
            'today_val_eok': today_val_eok,
            'prev_day_vol': prev_day_vol,
            'prev_day_val_eok': prev_day_val_eok,
            'bars_60m_today': bars_60m_today,
            't120_today_bars': t120_today_bars,
            'm10_today_bars': t120_today_bars,
            'm3_today_bars': t120_today_bars,
            'bar_timeframe': bar_timeframe,
        }

    def evaluate_liquidity_activity(
        self,
        tick_close: float,
        df_daily: Optional[pd.DataFrame] = None,
        df_60m: Optional[pd.DataFrame] = None,
        df_120t: Optional[pd.DataFrame] = None,
        metrics: Optional[Dict[str, Any]] = None,
        now_t: Optional[dtime] = None,
        today_str: Optional[str] = None,
        df_10m: Optional[pd.DataFrame] = None,
        df_3m: Optional[pd.DataFrame] = None,
    ) -> Tuple[bool, str]:
        """
        💧 [실시간 유동성·거래대금 및 3분봉(또는 10분/120틱) 체결 활성도 게이트]
        당일 실제 체결량·거래대금이 미미해 지표가 전일 봉에 멈춰있는 초저유동성 종목이
        1/1 회전 슬롯을 선점하여 조건중복 대장주 진입을 막는 현상을 차단합니다.
        """
        m = metrics or self._compute_liquidity_metrics(
            tick_close, df_daily=df_daily, df_60m=df_60m, df_120t=df_120t, today_str=today_str, df_10m=df_10m, df_3m=df_3m
        )
        cur_t = now_t or datetime.now().time()
        today_val_eok = float(m['today_val_eok'])
        prev_val_eok = float(m['prev_day_val_eok'])
        default_tf = '3m' if df_3m is not None else ('10m' if df_10m is not None else '120t')
        bar_tf = str(m.get('bar_timeframe', default_tf))
        intraday_bars = int(m.get('m3_today_bars', m.get('m10_today_bars', m.get('t120_today_bars', 0))))
        tf_short = "3m" if bar_tf == "3m" else ("10m" if bar_tf == "10m" else "120t")
        tf_kr = "3분봉" if bar_tf == "3m" else ("10분봉" if bar_tf == "10m" else "120틱")

        is_premarket = cur_t < dtime(9, 0, 0)
        is_early_nxt = dtime(8, 0, 0) <= cur_t < dtime(8, 3, 0)
        is_early_krx = dtime(9, 0, 0) <= cur_t < dtime(9, 3, 0)

        min_bars_active = 1 if bar_tf in ("3m", "10m") else 3
        min_today_val_active = 3.0 if is_premarket else 10.0

        # 장초반 3분 내더라도 이미 활성 세션 유동성(거래대금·당일 봉수)을 돌파한 주도주는 즉시 허용
        if (
            intraday_bars >= min_bars_active
            and today_val_eok >= min_today_val_active
            and (prev_val_eok >= 10.0 or today_val_eok >= 10.0)
        ):
            return True, f"당일 {today_val_eok:.1f}억 / 전일 {prev_val_eok:.1f}억 / {tf_short} {intraday_bars}봉"

        if is_early_nxt or is_early_krx:
            min_val_early = 0.5 if is_early_nxt else 2.0
            min_prev_early = 10.0
            reasons = []
            if intraday_bars < 1:
                reasons.append(f"당일 {tf_kr} {intraday_bars}봉 < 1봉")
            if today_val_eok < min_val_early:
                reasons.append(f"금일거래대금 {today_val_eok:.2f}억 < {min_val_early:.1f}억")
            if prev_val_eok < min_prev_early:
                reasons.append(f"장초반 전일거래대금 {prev_val_eok:.1f}억 < {min_prev_early:.0f}억")
            if reasons:
                return False, " | ".join(reasons)
            return True, f"장초반 유동성 충족 (당일 {today_val_eok:.1f}억 / 전일 {prev_val_eok:.1f}억 / {tf_short} {intraday_bars}봉)"

        reasons = []
        if intraday_bars < min_bars_active:
            reasons.append(f"당일 {tf_kr} 형성 {intraday_bars}봉 < {min_bars_active}봉(체결 부재)")
        if today_val_eok < min_today_val_active:
            reasons.append(f"금일거래대금 {today_val_eok:.2f}억 < {min_today_val_active:.0f}억")
        if prev_val_eok < 10.0 and today_val_eok < 10.0:
            reasons.append(f"전일({prev_val_eok:.1f}억)·금일({today_val_eok:.2f}억) 모두 10억 미만 초소형주")

        if reasons:
            return False, " | ".join(reasons)
        return True, f"당일 {today_val_eok:.1f}억 / 전일 {prev_val_eok:.1f}억 / {tf_short} {intraday_bars}봉"

    def calculate_priority_score(
        self,
        code: str,
        name: str,
        tick_close: float,
        last_60m: pd.Series,
        last_daily: pd.Series,
        df_60m: pd.DataFrame,
        pre_day_close: Optional[float] = None,
        df_daily: Optional[pd.DataFrame] = None,
        vol_ratio_prev: Optional[float] = None,
        session_target_vol: Optional[float] = None,
        df_120t: Optional[pd.DataFrame] = None,
        today_str: Optional[str] = None,
        df_10m: Optional[pd.DataFrame] = None,
        df_3m: Optional[pd.DataFrame] = None,
    ) -> Tuple[float, Dict[str, Any]]:
        """
        ⚡ [세션별 차등 번개 돌파 + 실제 거래대금 검증 1위 선정 체계 - 100.0점 정규화]
        1. 🥇 세션별 전일 거래량 돌파 속도 및 실제 거래대금 상한 검증 (40점 만점)
           - 금일 거래대금 3억 미만은 % 착시 방지를 위해 속도점수 0점, 10억 미만 15점 상한, 30억 미만 28점 상한
        2. 🥈 시가 무훼손 양봉 순도 (20점 만점, 3억 미만 보합/1호가 캔들은 0점)
        3. 🥉 기준선(M선) 안착 이격도 (20점 만점)
        4. ⚡ 120틱 단순 5-40·5-60 골든크로스 (10점 만점)
        5. 🔥 시초가 모멘텀 (+1.5%, 10점 만점) + 유동성 규모 가산점 (+0~+10점)
        """
        # 세션별 차등 목표 거래량 기준 설정 (프리 1.5%, 정규장 3.0%, 애프터 1.0%)
        if session_target_vol is not None and session_target_vol > 0:
            target_vol = float(session_target_vol)
            target_name = f"지정세션({target_vol:.1f}%)"
        else:
            target_vol, target_name = get_session_volume_target()

        liq = self._compute_liquidity_metrics(
            tick_close, df_daily=df_daily, df_60m=df_60m, df_120t=df_120t, today_str=today_str, df_10m=df_10m, df_3m=df_3m
        )
        today_str = liq['today_str']
        day_val_eok = liq['today_val_eok']
        prev_day_val_eok = liq['prev_day_val_eok']
        t120_today_bars = liq['t120_today_bars']

        # 1. 전일 거래량 돌파 속도 점수 (40점 만점, 실제 거래대금 기반 상한 적용)
        last_daily_dt = str(last_daily.get('date', '')).replace('-', '').replace('/', '').strip()[:8]
        if vol_ratio_prev is None:
            vol_ratio_prev, pre_day_vol = calculate_pred_volume_ratio(df_daily, liq['today_vol'])
        else:
            pre_day_vol = liq['prev_day_vol']

        attainment_ratio = (vol_ratio_prev / target_vol) if target_vol > 0 else 1.0

        if attainment_ratio >= 1.5:
            score_speed = 40.0
        elif attainment_ratio >= 1.0:
            score_speed = 35.0
        elif attainment_ratio >= 0.7:
            score_speed = 25.0
        elif attainment_ratio >= 0.4:
            score_speed = 15.0
        else:
            score_speed = 5.0

        # 극소 거래량 종목의 전일대비 % 착시 원천 차단
        if day_val_eok < 3.0:
            score_speed = 0.0
        elif day_val_eok < 10.0:
            score_speed = min(score_speed, 15.0)
        elif day_val_eok < 30.0:
            score_speed = min(score_speed, 28.0)

        # 2. 당일 시가·60분봉 양봉 순도 및 실시간 3일선(M/3) 안착 점수 (20점 만점)
        day_open_p = liq['day_open_p']
        c_open = float(last_60m.get('open', tick_close))
        c_high = float(last_60m.get('high', tick_close))
        c_low = float(last_60m.get('low', tick_close))
        c_close = float(last_60m.get('close', tick_close))
        c_range = max(c_high - c_low, 1.0)
        c_body = max(c_close - c_open, 0.0)
        body_ratio = c_body / c_range
        upper_shadow = max(c_high - max(c_open, c_close), 0.0)
        upper_shadow_ratio = upper_shadow / c_range

        is_day_yang = (day_open_p > 0 and tick_close >= day_open_p)
        if day_val_eok < 3.0 and c_body <= 0:
            score_shape = 0.0
        elif is_day_yang and tick_close >= c_open and upper_shadow_ratio <= 0.25 and body_ratio >= 0.40:
            score_shape = 20.0
        elif is_day_yang and tick_close >= c_open:
            score_shape = 16.0
        elif is_day_yang:
            score_shape = 12.0
        elif tick_close >= c_open and upper_shadow_ratio <= 0.40:
            score_shape = 10.0
        elif tick_close < c_open:
            score_shape = 0.0
        else:
            score_shape = 5.0

        # 3. 기준선(M선) 및 실시간 3일선(M/3) 안착 이격도 (20점 만점 — NaN 안전 처리)
        raw_gijun = last_60m.get('theme_gijun', np.nan)
        raw_gate = last_60m.get('theme_gate', np.nan)
        if pd.notna(raw_gijun) and float(raw_gijun) > 0:
            gijun_val = float(raw_gijun)
        elif pd.notna(raw_gate) and float(raw_gate) > 0:
            gijun_val = float(raw_gate)
        else:
            gijun_val = tick_close

        gijun_diff_pct = ((tick_close - gijun_val) / gijun_val * 100.0) if gijun_val > 0 else 0.0

        if 0.3 <= gijun_diff_pct <= 3.5:
            score_anchor = 20.0
        elif 3.5 < gijun_diff_pct <= 7.0:
            score_anchor = 15.0
        elif 0.0 <= gijun_diff_pct < 0.3:
            score_anchor = 10.0
        elif gijun_diff_pct > 12.0:
            score_anchor = 4.0
        else:
            score_anchor = 6.0

        if pre_day_close is not None and pre_day_close > 0:
            pre_close = float(pre_day_close)
        elif df_daily is not None and len(df_daily) >= 2 and last_daily_dt == today_str:
            pre_close = float(df_daily['close'].iloc[-2])
        else:
            pre_close = float(last_daily.get('close', tick_close))
        day_ret_pct = ((tick_close - pre_close) / pre_close * 100.0) if pre_close > 0 else 0.0

        df_wave_intraday = df_120t if df_120t is not None else (df_3m if df_3m is not None else df_10m)
        score_120t = 0.0
        if df_wave_intraday is not None and len(df_wave_intraday) >= 40 and 'close' in df_wave_intraday:
            df_120t_calc = calculate_120t_tema_indicators(df_wave_intraday, current_price=tick_close)
            if not df_120t_calc.empty:
                last_120 = df_120t_calc.iloc[-1]
                is_sma40_lt_60 = bool(last_120.get('is_sma40_lt_60', False))
                is_sma5_40_bull = bool(last_120.get('is_sma5_40_bull', False))
                is_sma5_60_bull = bool(last_120.get('is_sma5_60_bull', False))
                is_sma_bull = bool(last_120.get('is_sma40_60_bull', False))
                bs_gc5_40 = float(last_120.get('bars_since_sma5_40_gc', np.nan))
                gc5_40_1bar = (not np.isnan(bs_gc5_40) and 0 <= bs_gc5_40 <= 1)
                sma5_40_gc_recent = bool(df_120t_calc['is_sma5_40_gc'].tail(6).any()) if 'is_sma5_40_gc' in df_120t_calc else False
                sma_gc_recent = bool(df_120t_calc['is_sma40_60_gc'].tail(8).any()) if 'is_sma40_60_gc' in df_120t_calc else False

                if is_sma40_lt_60 and (gc5_40_1bar or sma5_40_gc_recent) and is_sma5_60_bull:
                    score_120t = 10.0  # 120틱 SMA 40<60 & 5-40 GC·5>60 정배열
                elif is_sma40_lt_60 and (gc5_40_1bar or sma5_40_gc_recent):
                    score_120t = 9.0   # 120틱 SMA 40<60 & 5-40 골든크로스 신규 진입 구간
                elif is_sma40_lt_60 and is_sma5_40_bull:
                    score_120t = 6.0   # 120틱 SMA 40<60 & 5>40 정배열 유지
                elif is_sma40_lt_60:
                    score_120t = 4.0   # SMA 40<60 매수 대기 후보

        # 5. 시초가 모멘텀 락온 점수 (+1.5% 돌파, 10점 만점 - NXT 프리마켓 08:03~08:30 & KRX 정규장 09:00~09:30)
        score_morning = 0.0
        if c_open > 0:
            change_from_open = ((tick_close - c_open) / c_open) * 100.0
            cur_t = datetime.now().time()
            is_early_session = (dtime(8, 3, 0) <= cur_t <= dtime(8, 30, 0)) or (dtime(9, 0, 0) <= cur_t <= dtime(9, 30, 0))
            if is_early_session and change_from_open >= 1.5:
                score_morning = 10.0
            elif change_from_open >= 1.0:
                score_morning = 5.0

        # 6. 🌐 글로벌 선행 지수 주도 섹터(필반지수 강세 시 반도체주 등) 연동 가산점 (+0.0 ~ +5.0점)
        score_global = 0.0
        try:
            score_global = get_stock_theme_alignment_score(code)
        except Exception:
            score_global = 0.0

        # 7. 👑 [대표님 비기]: 실시간 순간체결대금 3,000만 원 이상 매수 연속 체결(세력 입성) 가산점 (+0.0 ~ +15.0점)
        score_big_streak = 0.0
        streak_info = self.big_order_tracker.get_info(code)
        b_streak = streak_info.get('streak', 0)
        if b_streak >= 3:
            score_big_streak = 15.0  # 3연타 이상 슈퍼 세력 시장가 쓸어담기 폭발! (최고 가산점)
        elif b_streak == 2:
            score_big_streak = 10.0  # 2연타 세력 매집 확인
        elif b_streak == 1:
            score_big_streak = 5.0   # 1회 3천만+ 체결 포착

        # 8. 💧 실제 거래대금 규모 유동성 가산점 (+0.0 ~ +10.0점)
        if day_val_eok >= 300.0:
            score_liquidity = 10.0
        elif day_val_eok >= 100.0:
            score_liquidity = 7.0
        elif day_val_eok >= 30.0:
            score_liquidity = 4.0
        elif day_val_eok >= 10.0:
            score_liquidity = 2.0
        else:
            score_liquidity = 0.0

        total_score = min(
            100.0,
            score_speed + score_shape + score_anchor + score_120t
            + score_morning + score_global + score_big_streak + score_liquidity
        )
        details = {
            'total_score': total_score,
            'vol_ratio_prev': vol_ratio_prev,
            'target_vol': target_vol,
            'target_name': target_name,
            'attainment_ratio': attainment_ratio,
            'score_speed': score_speed,
            'gijun_diff_pct': gijun_diff_pct,
            'score_anchor': score_anchor,
            'body_ratio': body_ratio,
            'upper_shadow_ratio': upper_shadow_ratio,
            'score_shape': score_shape,
            'score_120t': score_120t,
            'score_10m': score_120t,
            'score_3m': score_120t,
            'score_morning': score_morning,
            'score_global': score_global,
            'score_big_streak': score_big_streak,
            'score_liquidity': score_liquidity,
            'big_order_streak': b_streak,
            'big_order_last_amt': streak_info.get('last_amt', 0.0),
            'score_candle': score_shape + score_anchor,
            'day_ret_pct': day_ret_pct,
            'day_val_eok': day_val_eok,
            'prev_day_val_eok': prev_day_val_eok,
            't120_today_bars': t120_today_bars,
            'm10_today_bars': liq.get('m10_today_bars', t120_today_bars),
            'm3_today_bars': liq.get('m3_today_bars', t120_today_bars),
        }
        return total_score, details

    def _validate_entry_gates(
        self,
        code: str,
        name: str,
        order,
        tick_close: float,
        fut_regime: str,
        ov_regime: str,
        day_ret_pct: float,
        day_alpha: float,
        cur_t,
        exchange_hint: str,
        is_active: bool,
        strat,
        df_daily,
        df_60m,
        df_120t,
        liq_metrics: dict,
        strength_metrics: dict,
    ) -> tuple[bool, str]:
        """
        🛡️ [공통 Layer-2 진입/불타기 방어 게이트 (BUY_1 · BUY_2 일괄 적용)]
        - 기존 보유 보호 · 선물 CRASH_LOCK · 급락/과열 · 계좌 일손실 한도(-2.5%) · 종목 2연패/일손실(-3.0%)
        - 동시호가 블랙아웃 · 호가 스프레드 · 미체결 취소 60초 추격금지 · 실시간 체결강도(RVP60>=115, RVP180>=105, 순매수>=0.3억, CLV>=0.60) · 유동성
        """
        base_q_chk = int(self.base_holdings_qty.get(code, 0) or 0)
        allow_base_marker = bool(getattr(self, 'watchlist_picks', {}).get(code, {}).get('allow_base_marker_entry', False))
        if base_q_chk > 0 and not allow_base_marker:
            return False, "🛡️ [기존 계좌 자산 보호 차단] 기존 보유(또는 1주 마커) 종목 ➔ 신규 매수 차단"
        if "CRASH_LOCK" in (fut_regime, ov_regime):
            return False, "🚨 [선물 CRASH_LOCK 차단] 시장 급락 경보로 매수 보류"
        if day_ret_pct < -3.0 or day_ret_pct > 23.0:
            return False, f"🚫 [급락/상한과열 구간 매수 차단] 등락률 {day_ret_pct:+.2f}% 허용범위(-3%~+23%) 이탈"

        acc_pnl = float(getattr(self, 'account_realized_pnl_pct_today', 0.0) or 0.0)
        if acc_pnl <= -2.5:
            return False, f"🛑 [계좌 당일 손실 한도(-2.5%) 서킷브레이커] 누적실현손익 {acc_pnl:+.2f}% <= -2.50% ➔ 당일 추가 매수 전면 차단"

        if (
            int(getattr(strat.position, 'consecutive_losses', 0) or 0) >= 2
            or float(getattr(strat.position, 'realized_pnl_pct_today', 0.0) or 0.0) <= -3.0
        ):
            return False, "🛑 [종목 손절 한도 도달 차단] 2연패 또는 종목 일손실 -3.0% 도달 ➔ 당일 재진입 차단"

        if getattr(order, 'action', '') == "BUY_2" and day_alpha < -2.0:
            return False, f"🚫 [지수 약세 종목 2차 불타기 차단] 지수대비 {day_alpha:+.2f}%p < -2.0%p"

        if self.is_real and not self.dry_run and is_active:
            in_transition_blackout = (
                (dtime(8, 47, 0) <= cur_t < dtime(8, 50, 0))
                or (dtime(15, 18, 0) <= cur_t < dtime(15, 30, 0))
                or (dtime(19, 55, 0) <= cur_t < dtime(20, 0, 0))
            )
            if in_transition_blackout:
                return False, f"⏸️ [동시호가/장마감 직전 차단] {cur_t.strftime('%H:%M:%S')} 진입 보류"

        guard_map = getattr(self, 'canceled_buy_guard', {})
        if code in guard_map:
            g_info = guard_map[code]
            now_g = time.time()
            if now_g >= float(g_info.get('until', 0.0) or 0.0):
                guard_map.pop(code, None)
            elif float(g_info.get('price', 0.0) or 0.0) > 0 and tick_close > float(g_info['price']):
                return False, (
                    f"🛡️ [미체결 취소 60초 추격매수 차단] 현재가({tick_close:,.0f}원) > 취소 지정가({g_info['price']:,.0f}원)"
                )

        if hasattr(self, 'strength_engine') and self.strength_engine is not None:
            ob_st = self.strength_engine.get_state(code)
            if ob_st and getattr(ob_st, 'ask1', 0.0) > 0 and getattr(ob_st, 'bid1', 0.0) > 0:
                q_ts = float(getattr(ob_st, 'quote_ts', 0.0) or 0.0)
                if q_ts > 0 and (time.time() - q_ts) <= 15.0:
                    mid_q = 0.5 * (ob_st.ask1 + ob_st.bid1)
                    spread_q = (ob_st.ask1 - ob_st.bid1) / max(mid_q, 1.0)
                    max_spread = 0.006 if exchange_hint in ("NXT", "AFTER") else 0.005
                    if spread_q > max_spread:
                        return False, f"🚫 [호가 스프레드 과대 차단] 스프레드 {spread_q*100:.2f}% > {max_spread*100:.1f}%"

        enforce_strength = getattr(self, 'enforce_entry_strength_gate', None)
        if enforce_strength is None:
            enforce_strength = bool(getattr(self, 'enable_ws', False))
        if enforce_strength and isinstance(strength_metrics, dict):
            src = str(strength_metrics.get('source', 'CLV_WARMUP') or 'CLV_WARMUP')
            rvp_60 = float(strength_metrics.get('rvp_60s', 0.0) or 0.0)
            rvp_180 = float(strength_metrics.get('rvp_180s', 0.0) or 0.0)
            net_buy_3m = float(strength_metrics.get('net_buy_3m', 0.0) or 0.0)
            close_pos_5m = float(strength_metrics.get('close_pos_5m', 0.0) or 0.0)
            in_session_first_60s = bool(
                (dtime(8, 0, 0) <= cur_t < dtime(8, 1, 0))
                or (dtime(9, 0, 0) <= cur_t < dtime(9, 1, 0))
                or (dtime(15, 40, 0) <= cur_t < dtime(15, 41, 0))
            )
            if src == "CLV_WARMUP" and not (in_session_first_60s and net_buy_3m > 0.0):
                return False, (
                    f"🚫 [체결강도 워밍업 미충족 차단] source={src}, 3분순매수 {net_buy_3m/1e8:+.2f}억"
                )
            if rvp_60 < 115.0 or rvp_180 < 105.0 or net_buy_3m < 30_000_000.0:
                return False, (
                    f"🚫 [실시간 체결강도/순매수 미달 차단] RVP60:{rvp_60:.1f}%(>=115), "
                    f"RVP180:{rvp_180:.1f}%(>=105), 3분순매수:{net_buy_3m/1e8:+.2f}억(>=0.30억)"
                )
            if not in_session_first_60s and close_pos_5m < 0.60:
                return False, f"🚫 [5분 종가위치(CLV) 미달 차단] CLV:{close_pos_5m:.2f} < 0.60"

        is_liq_ok, liq_reason = self.evaluate_liquidity_activity(
            tick_close, df_daily=df_daily, df_60m=df_60m, df_120t=df_120t, metrics=liq_metrics
        )
        if not is_liq_ok:
            return False, f"🚫 [유동성·체결량 미달 차단] {liq_reason}"

        return True, "OK"

    def run_cycle(self):
        """1회 감시 사이클"""
        # 🌅 날짜 변경 시 전일 조건검색 및 쿨다운/앵커 자동 초기화
        today_date = datetime.now().date()
        if today_date != self.current_trading_date:
            with self.condition_lock:
                old_cond_count = len(self.condition_picks)
                self.condition_picks.clear()
            self.sold_cooldowns.clear()
            if hasattr(self, 'canceled_buy_guard'):
                self.canceled_buy_guard.clear()
            self.account_realized_pnl_pct_today = 0.0
            if hasattr(self, '_intraday_refresh_marks_done'):
                self._intraday_refresh_marks_done.clear()
            self.completed_trades_today = 0
            self.m5_anchors.clear()
            self.focus_stock_code = None
            self.sticky_leader = None
            if hasattr(self, '_m1_cache'):
                self._m1_cache.clear()
            if hasattr(self, '_m2_cache'):
                self._m2_cache.clear()
            if hasattr(self, '_m3_cache'):
                self._m3_cache.clear()
            if hasattr(self, '_m60_cache'):
                self._m60_cache.clear()
            if hasattr(self, '_daily_cache'):
                self._daily_cache.clear()
            self.stock_wave_context.clear()
            active_protected_codes = {
                c for c, s in self.strategies.items()
                if s.position.state in (
                    StrategyState.FIRST_BUY_DONE,
                    StrategyState.FULL_POSITION,
                    StrategyState.REENTRY_HOLDING,
                )
            }
            for k in list(self.base_holdings_qty.keys()):
                if k not in active_protected_codes:
                    self.base_holdings_qty.pop(k, None)
            for st_obj in self.strategies.values():
                if st_obj.position.state in (StrategyState.PROFIT_TAKEN, StrategyState.STOPPED_OUT, StrategyState.TERMINATED):
                    st_obj.position = PositionTracker()
            if hasattr(self, 'top10_locked'):
                self.top10_locked = False
            if hasattr(self, 'locked_top10_picks'):
                self.locked_top10_picks.clear()
            if hasattr(self, 'locked_top10_codes'):
                self.locked_top10_codes.clear()
            logger.info(
                f"🌅 [영업일 변경 감지] {self.current_trading_date} ➔ {today_date} | "
                f"전일 조건검색({old_cond_count}개), Top10 락온, 순환 카운트 초기화 완료 ➔ 09:30까지 신규 조건검색 수집 시작!"
            )
            self.current_trading_date = today_date

        self.maybe_auto_upgrade_top5()
        self.maybe_intraday_refresh_top5()
        self.refresh_holdings()

        if not self.strategies:
            logger.info("ℹ️ 현재 등록된 감시 종목이 없습니다.")
            return

        is_active, session_name, exchange_hint = get_market_session()
        cur_t = datetime.now().time()
        is_buy_cutoff = False  # 무규제: 시간 기반 매수 차단 전면 해제

        market_status_str = f"🟢 {session_name} (무규제 전일관 가동)" if is_active else f"🔴 {session_name}"
        logger.info(f"⏱️ 감시 루프 실행 중... [현재 시장 상태: {market_status_str}]")

        # 🌐 [글로벌 선행지수 & 코스피/코스닥 야간선물 2612 · EWY/NQ 기상도 실시간 브리핑]
        overnight_radar: dict = {}
        overnight_regimes: dict = {}
        if cur_t < dtime(9, 30, 0):
            try:
                g_radar = get_overnight_market_radar()
                if isinstance(g_radar, dict):
                    overnight_radar = g_radar
                    overnight_regimes = g_radar.get('regimes', {}) or {}
                sox_pct = overnight_radar.get('sox_pct', 0.0)
                ixic_pct = overnight_radar.get('ixic_pct', 0.0)
                ewy_pct = overnight_radar.get('ewy_pct', 0.0)
                nq_pct = overnight_radar.get('nq_fut_pct', 0.0)
                kp_pct = overnight_radar.get('kospi_fut', {}).get('flu_pct', 0.0)
                kq_pct = overnight_radar.get('kosdaq_fut', {}).get('flu_pct', 0.0)
                ov_badge = overnight_radar.get('kospi_fut', {}).get('badge', '')
                lead_th = ", ".join(overnight_radar.get('lead_themes', [])) or "전체"
                logger.info(
                    f"🌐 [야간선물·글로벌 기상도 {ov_badge}] "
                    f"코스피200(2612): {kp_pct:+.2f}% | 코스닥150(2612): {kq_pct:+.2f}% | "
                    f"EWY: {ewy_pct:+.2f}% | NQ선물: {nq_pct:+.2f}% | 필반(SOX): {sox_pct:+.2f}% | 나스닥: {ixic_pct:+.2f}% | 주도: [{lead_th}]"
                )
            except Exception as e:
                logger.debug(f"글로벌 기상도 브리핑 예외: {e}")

        is_opening_3m = (
            (dtime(8, 0, 5) <= cur_t < dtime(8, 3, 0) and exchange_hint == "NXT")
            or (dtime(9, 0, 5) <= cur_t < dtime(9, 3, 0) and exchange_hint == "KRX")
        )
        if is_opening_3m:
            ov_overall = str(overnight_radar.get('overall_regime', 'NORMAL_BULL'))
            logger.info(
                f"⏱️ [장 시작 3분 시가 대응 윈도우 가동] ({exchange_hint} {cur_t.strftime('%H:%M:%S')}) "
                f"➔ 야간선물 레짐 [{ov_overall}] 기반 2분봉 시가 3분 대장주 타점 점검!"
            )

        # 🌡️ [코스피200선물 & 코스닥150선물 실시간 1:1 시장 온도계 점검]
        futures_regimes = self.get_futures_market_regime()
        kp_fut = futures_regimes.get('KOSPI', {})
        kq_fut = futures_regimes.get('KOSDAQ', {})
        logger.info(
            f"🌡️ [선물지수 1:1 매칭 온도계] "
            f"코스피200선물: {kp_fut.get('badge', '🟢정상')} (시가대비 {kp_fut.get('intraday_chg_pct', 0.0):+.2f}%, 고점대비 -{kp_fut.get('drawdown_from_high_pct', 0.0):.2f}%p) | "
            f"코스닥150선물: {kq_fut.get('badge', '🟢정상')} (시가대비 {kq_fut.get('intraday_chg_pct', 0.0):+.2f}%, 고점대비 -{kq_fut.get('drawdown_from_high_pct', 0.0):.2f}%p)"
        )
        if kp_fut.get('regime') == "CRASH_LOCK":
            logger.warning(f"   🚨 [코스피 서킷브레이커 알림] {kp_fut.get('reason')} (시가 3분 추격 차단 · 개별 2분봉 정석 돌파만 허용)")
        if kq_fut.get('regime') == "CRASH_LOCK":
            logger.warning(f"   🚨 [코스닥 서킷브레이커 알림] {kq_fut.get('reason')} (시가 3분 추격 차단 · 개별 2분봉 정석 돌파만 허용)")

        active_code = self.get_active_stock_code()
        focus_code = self.get_focused_stock_code()

        if active_code:
            act_name = self.get_stock_name(active_code)
            act_pos = self.strategies[active_code].position
            act_state = act_pos.state.value
            sell_mode_lbl = (
                "변곡전 -2%여유 / TEMA60·기준·세력(50%) + SMA 40-120(전량)"
                if act_pos.entry_mode == "1M_SMA120_CROSS"
                else "TEMA 20-120 데드크로스"
            )
            logger.info(
                f"🔒 [1종목 순환매매 슬롯 1/1 점유] 봇 운용 종목: [{act_name}({active_code})] 상태: {act_state}(W{act_pos.wave_no}) "
                f"➔ 1분봉 {sell_mode_lbl} 감시 중"
            )
        elif focus_code:
            f_name = self.get_stock_name(focus_code)
            f_pos = self.strategies[focus_code].position
            logger.info(
                f"🎯 [1종목 주문 체결 대기중] [{f_name}({focus_code})] 상태: {f_pos.state.value}(W{f_pos.wave_no}) "
                f"➔ 미체결 확인 및 1분봉 DC 취소 감시 중"
            )
        else:
            lock_note = "09:30 Top10 확정" if getattr(self, 'top10_locked', False) else "09:30까지 4·3·2중복 Top10 엄선 중"
            open3m_tag = " · ⚡시가3분 대응 가동" if is_opening_3m else ""
            logger.info(
                f"🔓 [1종목 순환매매 슬롯 0/1 비어있음] 봇 운용·집중 종목 없음 ({lock_note}{open3m_tag}) "
                "➔ 1분봉 SMA 120<60·120<40 상태에서 1>120(+TEMA60>관문·고가 바닥확인 1차) · 5>120(2차) 진입 대기"
            )

        buy_candidates = []
        now_cycle_ts = time.time()
        last_idle_scan = float(getattr(self, '_last_idle_scan_ts', 0.0) or 0.0)
        lock_target = focus_code or active_code
        skip_idle_for_fast_exit = bool(lock_target and (now_cycle_ts - last_idle_scan) < 12.0)
        if not lock_target or not skip_idle_for_fast_exit:
            self._last_idle_scan_ts = now_cycle_ts

        eval_keys = list(self.strategies.keys())
        if focus_code and focus_code in self.strategies:
            eval_keys = [focus_code] + [c for c in eval_keys if c != focus_code]

        for code in eval_keys:
            name = self.get_stock_name(code)
            strat = self.strategies.get(code)
            if not strat:
                continue
            if strat.position.state == StrategyState.TERMINATED:
                strat.position.state = StrategyState.PROFIT_TAKEN

            # ⚡ [보유·집중 종목 초고속 2초 감시]: 보유 중에는 비활성 후보 REST 스캔을 12초마다 분산하되,
            #    v_ref_1m 기준 거래대금이 아직 한 번도 산출되지 않은 종목은 1회 즉시 계측해 백그라운드 RVP 정확도를 보장합니다.
            v_ref_cache = getattr(self, '_v_ref_1m_cache', {})
            if (
                skip_idle_for_fast_exit
                and code != lock_target
                and strat.position.state in (StrategyState.IDLE, StrategyState.PROFIT_TAKEN, StrategyState.STOPPED_OUT)
                and code in v_ref_cache
            ):
                continue

            # 💡 쿨다운 확인: 매도 직후 단기 쿨다운(20초) 중인지 체크 (종목을 버리지 않고 계속 들여다봄)
            now_ts = time.time()
            cooldown_rem = max(0.0, self.sold_cooldowns.get(code, 0.0) - now_ts)

            # ⏱️ 키움 API 초당 5회(TR 제한) 방어 및 네트워크 부하 분산 딜레이
            time.sleep(0.15)

            try:
                df_60m = self.get_60m_candles(code)
                df_daily = self.get_daily_candles(code)

                if df_60m is None or df_60m.empty or df_daily is None or df_daily.empty:
                    logger.warning(f"⚠️ [{name}({code})] 실전 차트 데이터(60분봉/일봉) 수신 대기 중 ➔ 이번 사이클 평가 스킵")
                    continue

                # ⚡ [120틱 TR 선조회 및 실시간 현재가 시각 동기화]:
                # REST 120틱 조회시각보다 더 최신인 0B 패킷만 덧씌워 구버전 0B가 최신 120틱 종가를 덮어쓰는 현상 원천 차단
                h_info = self.active_holdings.get(code, {})
                acc_price = float(h_info.get('current_price', 0.0) or 0.0)
                is_cond_pick = bool(h_info.get('is_condition_pick', False)) or (code in self.condition_picks)
                is_wl_pick = bool(h_info.get('is_watchlist_pick', False)) or (code in getattr(self, 'watchlist_picks', {}))
                need_120t = (
                    strat.position.state in [
                        StrategyState.FIRST_BUY_DONE,
                        StrategyState.FULL_POSITION,
                        StrategyState.REENTRY_HOLDING,
                        StrategyState.PROFIT_TAKEN,
                        StrategyState.STOPPED_OUT,
                    ]
                    or is_cond_pick
                )
                df_120t = self.get_120t_candles(code) if need_120t else pd.DataFrame()
                need_3m = False
                df_3m = pd.DataFrame()
                need_1m = True
                is_fast_stock = bool(code == focus_code or strat.position.state != StrategyState.IDLE)
                df_1m = (
                    self.get_1m_candles(
                        code,
                        fast_mode=is_fast_stock,
                    )
                    if need_1m
                    else pd.DataFrame()
                )
                df_2m = self.get_2m_candles(
                    code,
                    fast_mode=is_fast_stock,
                    df_1m_preloaded=df_1m,
                )
                bar_fetch_ts = 0.0
                if need_120t and self.is_real and self.api:
                    if hasattr(self.api, 'get_last_tick_fetch_ts'):
                        bar_fetch_ts = float(self.api.get_last_tick_fetch_ts(code) or 0.0)
                    elif hasattr(self.api, 'get_last_minute_fetch_ts'):
                        bar_fetch_ts = float(self.api.get_last_minute_fetch_ts(code) or 0.0)
                if (
                    ((isinstance(df_2m, pd.DataFrame) and not df_2m.empty) or (isinstance(df_1m, pd.DataFrame) and not df_1m.empty))
                    and self.is_real
                    and self.api
                    and hasattr(self.api, 'get_last_minute_fetch_ts')
                ):
                    for scope_chk in ("2", "1"):
                        try:
                            m_ts = float(self.api.get_last_minute_fetch_ts(code, tic_scope=scope_chk) or 0.0)
                            if m_ts > bar_fetch_ts:
                                bar_fetch_ts = m_ts
                        except Exception:
                            pass

                candle_120t_close = (
                    float(df_120t.iloc[-1]['close'])
                    if (df_120t is not None and not df_120t.empty and 'close' in df_120t.columns)
                    else 0.0
                )
                candle_2m_close = (
                    float(df_2m.iloc[-1]['close'])
                    if (isinstance(df_2m, pd.DataFrame) and not df_2m.empty and 'close' in df_2m.columns)
                    else 0.0
                )
                candle_1m_close = (
                    float(df_1m.iloc[-1]['close'])
                    if (isinstance(df_1m, pd.DataFrame) and not df_1m.empty and 'close' in df_1m.columns)
                    else 0.0
                )
                candle_close = float(df_60m.iloc[-1]['close']) if not df_60m.empty else 0.0
                ws_tick = self._live_tick_prices.get(code)
                ws_ts = float(ws_tick.get('ts', 0.0) or 0.0) if ws_tick else 0.0
                is_ws_fresh = bool(
                    ws_tick
                    and (time.time() - ws_ts) <= 15.0
                    and float(ws_tick.get('price', 0.0) or 0.0) > 0
                    and (bar_fetch_ts <= 0.0 or ws_ts >= bar_fetch_ts)
                )
                if is_ws_fresh:
                    tick_close = float(ws_tick['price'])
                elif candle_120t_close > 0:
                    tick_close = candle_120t_close
                elif candle_1m_close > 0:
                    tick_close = candle_1m_close
                elif candle_2m_close > 0:
                    tick_close = candle_2m_close
                elif exchange_hint in ("NXT", "AFTER") and candle_close > 0:
                    tick_close = candle_close
                elif acc_price > 0:
                    tick_close = acc_price
                elif candle_close > 0:
                    tick_close = candle_close
                else:
                    tick_close = acc_price

                # 💡 [실시간 60분봉 캔들 합성]: 장중 진행 중인 마지막 60분봉에 실시간 현재가 즉시 반영
                # ➔ 60분이 끝나기를 기다릴 필요 없이 실시간 기준선 변곡 및 TEMA 지표 즉각 연산
                if df_60m is not None and not df_60m.empty and tick_close > 0:
                    df_60m = df_60m.copy()
                    c_col = df_60m.columns.get_loc('close')
                    h_col = df_60m.columns.get_loc('high')
                    l_col = df_60m.columns.get_loc('low')
                    df_60m.iat[-1, c_col] = tick_close
                    if tick_close > float(df_60m.iat[-1, h_col]):
                        df_60m.iat[-1, h_col] = tick_close
                    if tick_close < float(df_60m.iat[-1, l_col]):
                        df_60m.iat[-1, l_col] = tick_close

                df_60m_calc = calculate_all_60m_indicators(
                    df_60m,
                    p1=DEFAULT_CONFIG.TEMA_FAST,
                    p2=DEFAULT_CONFIG.TEMA_SLOW,
                    p_slow=DEFAULT_CONFIG.SMA_SLOW
                )
                df_daily_calc = calculate_daily_tema_deadcross(
                    df_daily,
                    p1=DEFAULT_CONFIG.TEMA_FAST,
                    p2=DEFAULT_CONFIG.TEMA_SLOW
                )

                last_60m = df_60m_calc.iloc[-1]
                last_daily = df_daily_calc.iloc[-1]

                daily_dead_cross = bool(last_daily.get('daily_dead_cross', False)) if pd.notna(last_daily.get('daily_dead_cross')) else False
                daily_bull = bool(last_daily.get('daily_trend_bull', True)) if pd.notna(last_daily.get('daily_trend_bull')) else True
                close_val = last_60m['close']

                # M/3 수식선 계산: M = 종가 + nPreDayClose(1) + nPreDayClose(2); 수식선 = M / 3.0
                day3_m_line, m_val, pred1, pred2 = calculate_day3_m_line(df_daily, tick_close)
                is_daily_3_5_ok, daily_3_5_label = check_daily_ma3_5_eligible(df_daily, tick_close)

                gate_val = last_60m.get('theme_gate', 0.0)
                high_val = last_60m.get('theme_gate_high', 0.0)
                gijun_val = last_60m.get('theme_gijun', 0.0)
                sma5_val = last_60m.get('sma5', 0.0)
                sma20_val = last_60m.get('sma20', 0.0)
                sma60_val = last_60m.get('sma60', 0.0)

                # 🌡️ [종목 소속 시장(KOSPI vs KOSDAQ) 1:1 선물지수 매칭 & 금일 지수 대비 상대강도(RS Alpha) 산출]
                stock_market = self.get_stock_market_type(code)
                matched_fut = futures_regimes.get(stock_market, {})
                fut_regime = str(matched_fut.get('regime', 'NORMAL_BULL'))
                fut_label = str(matched_fut.get('label', '코스피200선물' if stock_market == 'KOSPI' else '코스닥150선물'))
                fut_badge = str(matched_fut.get('badge', '🟢정상'))
                fut_flu_rt = float(matched_fut.get('flu_rt', 0.0) or 0.0)
                fut_intraday_chg = float(matched_fut.get('intraday_chg_pct', 0.0) or 0.0)
                ov_matched = overnight_regimes.get(stock_market, {}) if isinstance(overnight_regimes, dict) else {}
                ov_regime = str(ov_matched.get('regime', fut_regime) or fut_regime)
                ov_flu_rt = float(ov_matched.get('flu_rt', 0.0) or 0.0)
                effective_fut_flu_rt = fut_flu_rt if abs(fut_flu_rt) > 1e-6 else ov_flu_rt

                today_str_cur = datetime.now().strftime("%Y%m%d")
                last_daily_dt = ""
                if not df_daily.empty:
                    raw_dt = last_daily.get('date', '') if hasattr(last_daily, 'get') else ''
                    last_daily_dt = str(raw_dt or df_daily.index[-1]).replace('-', '').replace('/', '').strip()[:8]
                if last_daily_dt == today_str_cur and float(last_daily.get('open', 0.0) or 0.0) > 0:
                    day_open = float(last_daily['open'])
                else:
                    day_open = 0.0
                    for _df_o in (df_2m, df_1m, df_60m):
                        if isinstance(_df_o, pd.DataFrame) and not _df_o.empty:
                            _t_rows = self._extract_today_rows(_df_o, today_str_cur)
                            if not _t_rows.empty and 'open' in _t_rows.columns:
                                _cand_o = float(_t_rows.iloc[0]['open'] or 0.0)
                                if _cand_o > 0:
                                    day_open = _cand_o
                                    break
                    if day_open <= 0:
                        day_open = float(last_daily.get('open', last_60m.get('open', tick_close)) or tick_close)

                day_ret_pct = ((tick_close - pred1) / pred1 * 100.0) if pred1 > 0 else 0.0
                stock_intraday_chg = ((tick_close - day_open) / day_open * 100.0) if day_open > 0 else 0.0
                day_alpha = day_ret_pct - effective_fut_flu_rt
                intraday_alpha = stock_intraday_chg - fut_intraday_chg

                # 🛡️ evaluate_bar 호출 전 포지션/예수금 원자적 스냅샷 보존
                # (장외/준비시간 상태 변이 방지 및 매도/슬롯차단/주문실패 시 완벽 복원용)
                prev_pos = copy.deepcopy(strat.position)
                prev_cash = strat.cash

                now_t = datetime.now().time()
                is_opening_whipsaw_window = (
                    (dtime(8, 0, 0) <= now_t < dtime(8, 0, 15) and exchange_hint == "NXT")
                    or (dtime(9, 0, 0) <= now_t < dtime(9, 0, 15) and exchange_hint == "KRX")
                )
                is_replacement_mode = (self.completed_trades_today > 0)
                allow_new_buys = True
                cur_qty = h_info.get('qty', 0)

                # 📊 [근본 실시간 체결강도(ExecutionStrengthEngine RVP) 산출 및 v_ref_1m 갱신]
                v_ref_1m, _ = compute_v_ref_1m(df_1m)
                if v_ref_1m > 0:
                    self._v_ref_1m_cache[code] = v_ref_1m
                b_streak = self.big_order_tracker.get_streak(code) if hasattr(self, 'big_order_tracker') else 0
                strength_metrics = self.strength_engine.evaluate_entry_strength(
                    code,
                    df_1m,
                    v_ref_1m=v_ref_1m,
                    big_order_streak=b_streak,
                    is_nxt=(exchange_hint in ("NXT", "AFTER")),
                    opening_3m_mode=is_opening_3m,
                ) if hasattr(self, 'strength_engine') else {'passed': True}

                # 🛡️ [미체결 매수 주문 조기 취소 방어]: 체결 전 1분봉 TEMA 20-120 데드크로스 발생 시 미체결 매수 즉시 취소
                df_1m_guard = df_1m if (isinstance(df_1m, pd.DataFrame) and len(df_1m) >= 20) else pd.DataFrame()
                if code in self.pending_buy_orders and not df_1m_guard.empty:
                    try:
                        df1m_pend = calculate_1m_tema_indicators(df_1m_guard, current_price=tick_close)
                        if not df1m_pend.empty:
                            lp = df1m_pend.iloc[-1]
                            p_t5 = float(lp.get('tema5', np.nan))
                            p_t20 = float(lp.get('tema20', np.nan))
                            p_t60 = float(lp.get('tema60', np.nan))
                            p_t120 = float(lp.get('tema120', np.nan))
                            p_s20 = float(lp.get('sma20', np.nan))
                            p_s40 = float(lp.get('sma40', np.nan))
                            p_s60 = float(lp.get('sma60', np.nan))
                            p_s120 = float(lp.get('sma120', np.nan))
                            entry_m = str(getattr(strat.position, 'entry_mode', '') or '')
                            if entry_m == "1M_SMA120_CROSS":
                                is_40_120_dc = bool(not np.isnan(p_s40) and not np.isnan(p_s120) and p_s120 > 0 and p_s40 < p_s120)
                                is_drop_below_120 = bool(not np.isnan(p_s120) and p_s120 > 0 and tick_close < p_s120 * 0.997)
                                should_cancel_dc = is_40_120_dc or is_drop_below_120
                                dc_lbl = "SMA 40-120 DC" if is_40_120_dc else "SMA120 하향이탈(-0.3%)"
                            elif entry_m == "1M_TEMA20_120_GC":
                                is_20_120_dc = bool(not np.isnan(p_t20) and not np.isnan(p_t120) and p_t120 > 0 and p_t20 < p_t120)
                                should_cancel_dc = is_20_120_dc
                                dc_lbl = "TEMA 20-120 DC"
                            else:
                                is_5_20_dc = bool(not np.isnan(p_t5) and not np.isnan(p_t20) and p_t20 > 0 and p_t5 < p_t20)
                                is_5_60_dc = bool(
                                    getattr(strat.position, 'm1_tema5_60_armed', False)
                                    and not np.isnan(p_t5)
                                    and not np.isnan(p_t60)
                                    and p_t60 > 0
                                    and p_t5 < p_t60
                                )
                                is_sma_broken = bool(
                                    not any(np.isnan(x) for x in (p_s20, p_s40, p_s60))
                                    and p_s60 > 0
                                    and not (p_s20 > p_s40 > p_s60)
                                )
                                should_cancel_dc = is_5_20_dc or is_5_60_dc or is_sma_broken
                                dc_lbl = (
                                    "TEMA 5-60 DC"
                                    if is_5_60_dc
                                    else ("TEMA 5-20 DC" if is_5_20_dc else "SMA 20>40>60 이탈")
                                )
                            if should_cancel_dc:
                                p_pend = self.pending_buy_orders.get(code, {})
                                ord_no_b = str(p_pend.get('order_no', ''))
                                qty_b = int(p_pend.get('qty', 0))
                                if self.is_real and not self.dry_run and self.api and ord_no_b and qty_b > 0:
                                    self.api.cancel_order(ord_no_b, code, qty_b)
                                self._rollback_strategy_state(strat, p_pend.get('order'), p_pend.get('prev_pos'), p_pend.get('prev_cash'))
                                self.pending_buy_orders.pop(code, None)
                                logger.warning(f"🚫 [미체결 중 1분봉 {dc_lbl} 발생 ➔ 매수 취소] [{name}({code})] 주문번호:{ord_no_b}")
                                continue
                    except Exception:
                        pass

                # 🎯 [첫 5분봉 앵커 산출]
                anchor_5m = self.get_5m_anchor(code, df_60m, df_daily, tick_close)
                open_5m = float(anchor_5m.get('open', 0.0) or 0.0)
                low_5m = float(anchor_5m.get('low', 0.0) or 0.0)
                high_5m = float(anchor_5m.get('high', 0.0) or 0.0)

                # 장 운영 시간(또는 DRY-RUN 테스트 모드)에만 전략 상태 전이 평가 실행
                if is_active or self.dry_run:
                    order = strat.evaluate_bar(
                        last_60m, 
                        daily_dead_cross=daily_dead_cross, 
                        daily_bull=daily_bull,
                        df_daily=df_daily,
                        day3_m_line=day3_m_line,
                        current_price=tick_close,
                        df_120t=df_120t,
                        df_2m=df_2m,
                        df_1m=df_1m,
                        df_3m=df_3m,
                        is_condition_pick=is_cond_pick,
                        day_alpha=day_alpha,
                        open_5m=open_5m,
                        low_5m=low_5m,
                        high_5m=high_5m,
                        day_open=day_open,
                        day_ret_pct=day_ret_pct,
                        is_daily_3_5_eligible=is_daily_3_5_ok,
                        daily_3_5_label=daily_3_5_label,
                        is_replacement_mode=is_replacement_mode,
                        allow_new_buys=allow_new_buys,
                        strength_metrics=strength_metrics,
                        is_opening_3m=is_opening_3m,
                        fut_regime=fut_regime,
                        overnight_regime=ov_regime,
                    )
                else:
                    order = None

                # 60분봉 정배열/지지 상태 가시화
                if sma5_val > sma20_val > sma60_val:
                    align_str = "🟢완전정배열(5>20>60)"
                elif close_val >= sma20_val * 0.995:
                    align_str = "🟡20선상단지지"
                else:
                    align_str = "🔴역배열/매물저항"

                # 60분봉 기준선 변곡선 상태 실시간 모니터링 가시화
                if gijun_val > 0:
                    gijun_diff_pct = ((tick_close - gijun_val) / gijun_val) * 100.0
                    if tick_close >= gijun_val:
                        gijun_status = f"🟢변곡선돌파(+{gijun_diff_pct:.2f}%)"
                    else:
                        gijun_status = f"🚨변곡선미달매도({gijun_diff_pct:.2f}%)"
                    gijun_str = f"기준선(M): {gijun_val:,.0f} [{gijun_status}]"
                else:
                    gijun_str = f"기준선(M): {gijun_val:,.0f} [산출대기]"

                # M/3 수식선 상태 실시간 모니터링 가시화
                if day3_m_line > 0:
                    m3_diff_pct = ((tick_close - day3_m_line) / day3_m_line) * 100.0
                    if tick_close >= day3_m_line:
                        m3_status = f"🟢M/3선지지({m3_diff_pct:+.2f}%)"
                    else:
                        m3_status = f"🚨M/3선이탈매도({m3_diff_pct:+.2f}%)"
                    m3_str = f"M/3선: {day3_m_line:,.0f} [{m3_status}]"
                else:
                    m3_str = "M/3선: 산출대기"

                # 무위험 본절 락인 및 보유 수익률 가시화 (매수 확정 전 후보 및 매도 직후에도 직전 상태가 정확히 표시되도록 스냅샷 참조)
                ref_pos = prev_pos if (order and order.action in ["BUY_1", "PARTIAL_TAKE_PROFIT", "TAKE_PROFIT", "STOP_LOSS", "TERMINATE_EXIT"]) else strat.position
                bep_tag = " [🔒본절락]" if ref_pos.bep_locked else ""
                profit_tag = ""
                if ref_pos.avg_price > 0 and ref_pos.total_qty > 0:
                    cur_pnl = ((tick_close - ref_pos.avg_price) / ref_pos.avg_price) * 100.0
                    profit_tag = f" [수익률: {cur_pnl:+.2f}%(최고 +{ref_pos.max_profit_pct:.2f}%)]"

                if is_cond_pick:
                    cond_overlap_now = self.get_condition_overlap(code)
                    star = "🔥" if cond_overlap_now >= 3 else "🔔"
                    with self.condition_lock:
                        p_ref = self.condition_picks.get(code)
                        c_met = self._compute_cond_pick_metrics(p_ref) if isinstance(p_ref, dict) else None
                    if c_met:
                        source_badge = (
                            f"{star}[확정중복 {cond_overlap_now}/{self.condition_total}"
                            f"·활성{c_met['active_overlap']}·체류{c_met['total_stay_sec']:.0f}s·들락{c_met['churn_count']}] "
                        )
                    else:
                        source_badge = f"{star}[조건중복 {cond_overlap_now}/{self.condition_total}] "
                else:
                    source_badge = ""
                rs_status = f"🔥지수초과({day_alpha:+.2f}%p)"
                mkt_tag = f"[{stock_market}·{fut_badge}·{rs_status}]"
                if order and order.action == "BUY_1":
                    state_display = f"{ref_pos.state.value}➔BUY_1후보(W{strat.position.wave_no})"
                elif order and order.action == "BUY_2":
                    state_display = f"{ref_pos.state.value}➔BUY_2(W{strat.position.wave_no})"
                elif order and order.action == "PARTIAL_TAKE_PROFIT":
                    state_display = f"{ref_pos.state.value}➔50%분할익절"
                elif ref_pos.state in (StrategyState.IDLE, StrategyState.PROFIT_TAKEN, StrategyState.STOPPED_OUT) and cooldown_rem > 0:
                    state_display = f"{ref_pos.state.value}(쿨다운 {cooldown_rem:.0f}초)"
                else:
                    state_display = f"{ref_pos.state.value}(W{ref_pos.wave_no})" if ref_pos.wave_no > 1 else ref_pos.state.value

                qual_str = f"교체가능(<=20%)" if is_replacement_mode else daily_3_5_label
                gate_120t_str = "산출대기"
                if df_120t is not None and not df_120t.empty and len(df_120t) >= 40 and 'close' in df_120t:
                    try:
                        df120_view = calculate_120t_tema_indicators(df_120t, current_price=tick_close)
                        if not df120_view.empty:
                            l120 = df120_view.iloc[-1]
                            s120 = df120_view.iloc[-2] if len(df120_view) >= 2 else l120
                            tc_v = float(s120.get('tri_gate_ceiling', l120.get('tri_gate_ceiling', np.nan)))
                            tf_v = float(s120.get('tri_gate_floor', l120.get('tri_gate_floor', np.nan)))
                            g120 = float(s120.get('theme_gate', l120.get('theme_gate', np.nan)))
                            s5_v = float(l120.get('sma5', np.nan))
                            s40_v = float(l120.get('sma40', np.nan))
                            s60_v = float(l120.get('sma60', np.nan))
                            bull5_40 = bool(l120.get('is_sma5_40_bull', False))
                            bull5_60 = bool(l120.get('is_sma5_60_bull', False))
                            bs_5_40 = float(l120.get('bars_since_sma5_40_gc', np.nan))
                            bs_5_60 = float(l120.get('bars_since_sma5_60_gc', np.nan))
                            gc5_40_badge = f"[5-40GC {int(bs_5_40)}봉]" if (bull5_40 and not np.isnan(bs_5_40)) else ""
                            if not np.isnan(bs_5_60) and bs_5_60 <= 1:
                                tag5_60 = f"5-60GC[{int(bs_5_60)}봉·2차타점]"
                            elif bull5_60:
                                tag5_60 = "5>60"
                            else:
                                tag5_60 = "5<=60(2차대기)"
                            arr_tag = (
                                "40<60(허용)"
                                if (not np.isnan(s40_v) and not np.isnan(s60_v) and s40_v < s60_v)
                                else "40>=60"
                            )
                            sma_tag = f"단순5>40{gc5_40_badge}·{tag5_60}·{arr_tag}" if bull5_40 else f"단순5<=40·{tag5_60}·{arr_tag}"
                            sma_nums = ""
                            if not any(np.isnan(x) for x in (s5_v, s40_v, s60_v)):
                                sma_nums = f" [5:{s5_v:,.0f}/40:{s40_v:,.0f}/60:{s60_v:,.0f}]"
                            tri_badge = ""
                            if not np.isnan(tc_v) and tc_v > 0:
                                tc_diff = ((tick_close - tc_v) / tc_v) * 100.0
                                tri_badge = f" · 3관문{'돌파' if tick_close >= tc_v * 1.001 else '대기'} {tc_v:,.0f}({tc_diff:+.2f}%)"
                            gj_badge = ""
                            if getattr(strat.position, 'ratchet_prev_theme_gate', 0.0) > 0:
                                gj_badge = f" · 직전관문스탑:{strat.position.ratchet_prev_theme_gate:,.0f}"
                            elif getattr(strat.position, 'highest_theme_gate', 0.0) > 0:
                                gj_badge = f" · 관문스탑대기(기준:{strat.position.highest_theme_gate:,.0f})"
                            if not np.isnan(g120) and g120 > 0:
                                g120_diff = ((tick_close - g120) / g120) * 100.0
                                gate_120t_str = f"{sma_tag}{tri_badge}{gj_badge} 관문 {g120:,.0f}({g120_diff:+.2f}%){sma_nums}"
                            else:
                                gate_120t_str = f"{sma_tag}{tri_badge}{gj_badge}{sma_nums}"
                    except Exception:
                        pass

                has_t120_today = (
                    isinstance(df_120t, pd.DataFrame)
                    and not df_120t.empty
                    and not self._extract_today_rows(df_120t, today_str_cur).empty
                )
                if has_t120_today:
                    df_liq_intraday = df_120t
                elif isinstance(df_1m, pd.DataFrame) and not df_1m.empty and not self._extract_today_rows(df_1m, today_str_cur).empty:
                    df_liq_intraday = df_1m
                elif isinstance(df_2m, pd.DataFrame) and not df_2m.empty and not self._extract_today_rows(df_2m, today_str_cur).empty:
                    df_liq_intraday = df_2m
                else:
                    df_liq_intraday = (
                        df_120t
                        if (isinstance(df_120t, pd.DataFrame) and not df_120t.empty)
                        else (df_2m if (isinstance(df_2m, pd.DataFrame) and not df_2m.empty) else df_1m)
                    )
                liq_metrics = self._compute_liquidity_metrics(
                    tick_close, df_daily=df_daily, df_60m=df_60m, df_120t=df_liq_intraday
                )
                with self.condition_lock:
                    c_entry = self.condition_picks.get(code)
                    if isinstance(c_entry, dict):
                        c_entry['day_val_eok'] = float(liq_metrics.get('today_val_eok', 0.0) or 0.0)
                liq_tag = (
                    f"거래: {liq_metrics['today_val_eok']:,.1f}억"
                    f"(전일 {liq_metrics['prev_day_val_eok']:,.1f}억·120t {liq_metrics.get('t120_today_bars', 0)}봉)"
                    if need_120t
                    else f"거래: {liq_metrics['today_val_eok']:,.1f}억(전일 {liq_metrics['prev_day_val_eok']:,.1f}억)"
                )

                m1_str = "산출대기"
                df_1m_view_src = df_1m if (isinstance(df_1m, pd.DataFrame) and len(df_1m) >= 20) else pd.DataFrame()
                if not df_1m_view_src.empty and 'close' in df_1m_view_src:
                    try:
                        df1m_view = calculate_1m_tema_indicators(df_1m_view_src, current_price=tick_close)
                        if not df1m_view.empty:
                            l1m = df1m_view.iloc[-1]
                            s5_1m = float(l1m.get('sma5', np.nan))
                            s40_1m = float(l1m.get('sma40', np.nan))
                            s60_1m = float(l1m.get('sma60', np.nan))
                            s120_1m = float(l1m.get('sma120', np.nan))
                            t60_1m = float(l1m.get('tema60', np.nan))
                            gj_1m = float(l1m.get('theme_gijun', np.nan))
                            sr_1m = float(l1m.get('theme_seryek', np.nan))
                            rsi_1m = float(l1m.get('rsi14', np.nan))
                            regime_ok = bool(
                                not any(np.isnan(x) for x in (s40_1m, s60_1m, s120_1m))
                                and s120_1m > 0
                                and s120_1m < s60_1m
                                and s120_1m < s40_1m
                            )
                            s1_gt_120 = bool(not np.isnan(s120_1m) and s120_1m > 0 and tick_close > s120_1m)
                            s5_gt_120 = bool(not np.isnan(s5_1m) and not np.isnan(s120_1m) and s120_1m > 0 and s5_1m > s120_1m)
                            if regime_ok:
                                sma_tag = "1>120·5>120" if (s1_gt_120 and s5_gt_120) else ("1>120돌파" if s1_gt_120 else "120<60,40대기")
                            elif not np.isnan(s40_1m) and not np.isnan(s120_1m) and s120_1m > 0 and s40_1m < s120_1m:
                                sma_tag = "40<120역배열"
                            else:
                                sma_tag = "120이평대기"
                            valid_gs = [v for v in (gj_1m, sr_1m) if not np.isnan(v) and v > 0]
                            low_gs_txt = f"{min(valid_gs):,.0f}" if valid_gs else "N/A"
                            t60_txt = f"{t60_1m:,.0f}" if not np.isnan(t60_1m) else "N/A"
                            rsi_txt = f"{rsi_1m:.1f}" if not np.isnan(rsi_1m) else "N/A"
                            s5_txt = f"{s5_1m:,.0f}" if not np.isnan(s5_1m) else "N/A"
                            s40_txt = f"{s40_1m:,.0f}" if not np.isnan(s40_1m) else "N/A"
                            s60_txt = f"{s60_1m:,.0f}" if not np.isnan(s60_1m) else "N/A"
                            s120_txt = f"{s120_1m:,.0f}" if not np.isnan(s120_1m) else "N/A"
                            m1_str = f"{sma_tag} [S5:{s5_txt}/S40:{s40_txt}/S60:{s60_txt}/S120:{s120_txt}|T60:{t60_txt}/하단:{low_gs_txt}|RSI:{rsi_txt}]"
                    except Exception:
                        pass

                rvp60_v = float(strength_metrics.get('rvp_60s', 100.0))
                rvp180_v = float(strength_metrics.get('rvp_180s', 100.0))
                nb3m_eok = float(strength_metrics.get('net_buy_3m', 0.0)) / 100_000_000.0
                rng5_v = float(strength_metrics.get('range_5m', 0.0))
                cp5_v = float(strength_metrics.get('close_pos_5m', 0.0))
                src_s = strength_metrics.get('source', 'WARMUP')
                str_badge = "🟢" if strength_metrics.get('passed') else "⚪"
                strength_str = f"{str_badge}RVP60:{rvp60_v:.0f}%/180:{rvp180_v:.0f}%·순매수{nb3m_eok:+.2f}억·5m폭{rng5_v:.2f}%(종가{cp5_v:.2f})[{src_s}]"

                logger.info(
                    f"📊 {source_badge}[{name}]{mkt_tag} 상태: {state_display}{bep_tag}{profit_tag} | 현재가: {tick_close:,.0f}({day_ret_pct:+.2f}%) | "
                    f"1분: {m1_str} | 체결강도: {strength_str} | {liq_tag}"
                )

                eff_qty = cur_qty if (self.is_real and not self.dry_run) else max(
                    cur_qty, strat.position.total_qty, prev_pos.total_qty, order.qty if order else 0
                )

                if order:
                    # 1) 매도 주문(분할 익절/전량 청산): 봇이 직접 매수한 포지션에 한해 집행 (기존 계좌 보유 자산 100% 보호)
                    if order.action in ["PARTIAL_TAKE_PROFIT", "TAKE_PROFIT", "STOP_LOSS", "TERMINATE_EXIT"]:
                        # 🛡️ 미체결 매수 주문 처리: BUY_2 미체결 중 매도 신호 시 BUY_2만 취소 후 1차 보유분 즉시 청산
                        if code in self.pending_buy_orders:
                            p_pend = self.pending_buy_orders[code]
                            if p_pend.get('action') == "BUY_2":
                                ord_no_2 = str(p_pend.get('order_no', ''))
                                qty_2 = int(p_pend.get('qty', 0))
                                if self.is_real and not self.dry_run and self.api and ord_no_2 and qty_2 > 0:
                                    try:
                                        self.api.cancel_order(ord_no_2, code, qty_2)
                                    except Exception as ce:
                                        logger.warning(f"2차 미체결 취소 중 예외 ({code}): {ce}")
                                self.pending_buy_orders.pop(code, None)
                                base_q = int(getattr(self, 'base_holdings_qty', {}).get(code, 0))
                                held_bot_q = max(0, cur_qty - base_q) if (self.is_real and not self.dry_run) else (prev_pos.first_buy_qty if prev_pos else 0)
                                if held_bot_q > 0 and order.qty > held_bot_q:
                                    order.qty = held_bot_q
                                logger.info(f"   🔓 [{name}({code})] 2차 미체결 취소 ➔ 기보유 1차분({order.qty}주) 즉시 매도 집행!")
                            else:
                                logger.info(f"   ⏳ [{name}({code})] 1차 매수 주문 체결 확인 대기 중 ➔ 조기 매도 평가 보류 (상태 복원)")
                                self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                                continue
                        # 🛡️ [계좌 기존 보유 자산 절대 보호]: 봇이 직접 매수한 포지션(entry_mode != "")이 아니면 매도 신호 차단
                        active_entry_mode = strat.position.entry_mode if strat.position.entry_mode else (prev_pos.entry_mode if prev_pos else "")
                        if not active_entry_mode:
                            logger.info(f"   🛡️ [{name}({code})] 봇 매수 포지션 아님 (계좌 기존 자산) ➔ 매도 주문 발송 차단 및 자산 보존")
                            continue
                        base_q = int(getattr(self, 'base_holdings_qty', {}).get(code, 0))
                        bot_eff_qty = max(0, cur_qty - base_q) if (self.is_real and not self.dry_run) else eff_qty
                        is_scout_one = (
                            base_q == 0
                            and bot_eff_qty == 1
                            and not (prev_pos and prev_pos.total_qty == 1 and prev_pos.entry_mode in self.BOT_ENTRY_MODES)
                        )
                        if bot_eff_qty <= 0 or is_scout_one:
                            logger.info(f"   🛡️ [{name}({code})] 관종/기존 보유 종목(매도가능 {bot_eff_qty}주) ➔ 매도 신호 무시 (기존분 보존)")
                            self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                            continue
                        self.execute_order(code, name, order, prev_pos=prev_pos, prev_cash=prev_cash)
                    # 2) 2차 추가 매수 (눌림목 재상승 피라미딩 50%): 현재 집중 운용 종목 & Layer-2/체결강도 게이트 통과 시 집행
                    elif order.action == "BUY_2":
                        active_focus = self.get_focused_stock_code()
                        if code in self.pending_buy_orders:
                            logger.info(f"   ⏳ [{name}({code})] 1차 매수 체결 확인 중 ➔ 2차 매수 대기 (상태 보존)")
                            self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                            continue
                        if active_focus and active_focus != code:
                            logger.info(f"   🔒 [{name}({code})] 타 종목({active_focus}) 집중 운용 중 ➔ 2차 매수 보류 (상태 보존)")
                            self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                            continue
                        gate_ok_b2, gate_msg_b2 = self._validate_entry_gates(
                            code=code, name=name, order=order, tick_close=tick_close,
                            fut_regime=fut_regime, ov_regime=ov_regime, day_ret_pct=day_ret_pct,
                            day_alpha=day_alpha, cur_t=cur_t, exchange_hint=exchange_hint,
                            is_active=is_active, strat=strat, df_daily=df_daily, df_60m=df_60m,
                            df_120t=df_120t, liq_metrics=liq_metrics, strength_metrics=strength_metrics,
                        )
                        if not gate_ok_b2:
                            logger.info(f"   {gate_msg_b2} [{name}({code})] (BUY_2 차단 · 상태 보존)")
                            self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                            continue
                        logger.info(f"🔥 [1분봉 2차 50% 피라미딩 집행] [{name}({code})] {order.reason}")
                        self.execute_order(code, name, order, prev_pos=prev_pos, prev_cash=prev_cash)
                    # 3) 1차 신규 매수: 정산 쿨다운 및 조건검색/Layer-2·체결강도·유동성 확인 후 우선순위 수집
                    elif order.action == "BUY_1":
                        if cooldown_rem > 0:
                            logger.info(
                                f"   ⏳ [매도 후 주문 정산 대기] [{name}({code})] 잔여 {cooldown_rem:.0f}초 "
                                f"➔ 정산 안정화 후 즉시 매수 평가 (상태 보존)"
                            )
                            self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                            continue

                        # 🔔 [실시간 조건검색 전용 게이트]: 관심종목(Top5) 모드가 아닐 때만 조건검색식 수신/Top10/중복 게이트 적용
                        if not (is_wl_pick or getattr(self, 'is_watchlist_mode', False)):
                            require_cond_pick = bool(self.condition_name and self.condition_name.strip() and self.enable_ws)
                            if require_cond_pick and not is_cond_pick and strat.position.trade_count_today == 0:
                                logger.info(
                                    f"   🚫 [조건검색식 미수신 종목 매수 차단] [{name}({code})] 타점 충족이나 "
                                    f"실시간 조건검색({self.condition_name}) 미포착 종목 ➔ 조건검색 대장주 전용 원칙에 따라 매수 보류"
                                )
                                self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                                continue

                            # 🔥 [09:30 Top10 확정 & 조건식 중복(4·3·2순) 게이트]
                            if getattr(self, 'top10_locked', False) and getattr(self, 'locked_top10_codes', None):
                                if code not in self.locked_top10_codes and strat.position.trade_count_today == 0:
                                    logger.info(
                                        f"   🚫 [09:30 Top10 확정 외 종목 차단] [{name}({code})] "
                                        f"➔ 09:30 엄선 Top10 외 종목 매수 보류"
                                    )
                                    self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                                    continue

                            cond_overlap = self.get_condition_overlap(code) if is_cond_pick else 0
                            if is_cond_pick and cond_overlap < self.min_overlap:
                                logger.info(
                                    f"   ⏸️ [조건 중복 부족 매수 보류] [{name}({code})] 조건식 {cond_overlap}/{self.condition_total}곳 포착 "
                                    f"< 최소 {self.min_overlap}곳 (중복 4·3·2순 원칙) ➔ 진입 보류"
                                )
                                self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                                continue
                        else:
                            cond_overlap = 0

                        gate_ok_b1, gate_msg_b1 = self._validate_entry_gates(
                            code=code, name=name, order=order, tick_close=tick_close,
                            fut_regime=fut_regime, ov_regime=ov_regime, day_ret_pct=day_ret_pct,
                            day_alpha=day_alpha, cur_t=cur_t, exchange_hint=exchange_hint,
                            is_active=is_active, strat=strat, df_daily=df_daily, df_60m=df_60m,
                            df_120t=df_120t, liq_metrics=liq_metrics, strength_metrics=strength_metrics,
                        )
                        if not gate_ok_b1:
                            logger.info(f"   {gate_msg_b1} [{name}({code})]")
                            self._rollback_strategy_state(strat, order, prev_pos, prev_cash)
                            continue

                        p_score, p_details = self.calculate_priority_score(
                            code, name, tick_close, last_60m, last_daily, df_60m, pre_day_close=pred1, df_daily=df_daily, df_120t=df_120t
                        )
                        p_details['day_val_eok'] = max(float(p_details.get('day_val_eok', 0.0) or 0.0), float(liq_metrics.get('today_val_eok', 0.0) or 0.0))
                        p_details['t120_today_bars'] = max(int(p_details.get('t120_today_bars', 0) or 0), int(liq_metrics.get('t120_today_bars', 0) or 0))
                        # 🏆 [1) 금일 지수 대비 초과강도(RS Alpha) 가산점 (+4~+10점) & 실시간 조건검색 중복 포착 가산점]
                        rs_alpha_bonus = 0.0
                        if day_alpha >= 3.5 and intraday_alpha >= 1.5:
                            rs_alpha_bonus = 10.0
                        elif day_alpha >= 2.5 and intraday_alpha >= 1.0:
                            rs_alpha_bonus = 7.0
                        elif day_alpha >= 1.5 and intraday_alpha >= 0.5:
                            rs_alpha_bonus = 4.0
                        # 조건식 중복 수 가산점: 1곳 +5 / 2곳 +8 / 3곳 +12 / 4곳 +15
                        cond_bonus = {0: 0.0, 1: 5.0, 2: 8.0, 3: 12.0}.get(cond_overlap, 15.0) if is_cond_pick else 0.0

                        # 🏆 [2) 야간/장중 코스피200선물 vs 코스닥150선물 상대강도 우위 시장 가산점 (+5.0점)]:
                        other_market = "KOSDAQ" if stock_market == "KOSPI" else "KOSPI"
                        other_fut = futures_regimes.get(other_market, {})
                        my_flu = float(matched_fut.get('flu_rt', 0.0) or 0.0)
                        other_flu = float(other_fut.get('flu_rt', 0.0) or 0.0)
                        rel_bonus = 0.0
                        if (
                            my_flu >= 0.30
                            and bool(matched_fut.get('is_bull_candle', True))
                            and (my_flu - other_flu) >= 0.50
                        ):
                            rel_bonus = 5.0

                        p_score = min(100.0, p_score + rs_alpha_bonus + cond_bonus + rel_bonus)
                        p_details['rs_alpha_bonus'] = rs_alpha_bonus
                        p_details['cond_bonus'] = cond_bonus
                        p_details['cond_overlap'] = cond_overlap
                        p_details['day_alpha'] = day_alpha
                        p_details['rel_market_bonus'] = rel_bonus

                        buy_candidates.append({
                            'code': code,
                            'name': name,
                            'market': stock_market,
                            'cond_overlap': cond_overlap,
                            'is_cond_pick': is_cond_pick,
                            'fut_regime': fut_regime,
                            'overnight_regime': ov_regime,
                            'fut_label': fut_label,
                            'fut_badge': fut_badge,
                            'order': order,
                            'strat': strat,
                            'prev_pos': prev_pos,
                            'prev_cash': prev_cash,
                            'priority_score': p_score,
                            'rvp_60s': float(strength_metrics.get('rvp_60s', 100.0) or 100.0),
                            'net_buy_3m': float(strength_metrics.get('net_buy_3m', 0.0) or 0.0),
                            'details': p_details
                        })

            except Exception as stock_err:
                logger.error(f"❌ [{name}({code})] 사이클 처리 중 오류 발생: {stock_err}", exc_info=True)

        # ─────────────────────────────────────────────────────────────
        # 동시 기준선 돌파 종목 우선순위(Priority Score) 1위 선별 및 즉시 매수 집행
        # ─────────────────────────────────────────────────────────────
        if buy_candidates:
            # 👑 [대표님 지시]: 1종목 순환매매 (로직으로 사지 않은 기존 보유종목은 100% 완전 제외!)
            # 1. 봇이 직접 매수한 활성 종목이 이미 1개 운용 중인지 확인 (기존 계좌 잔고는 슬롯 점유에서 완전 배제!)
            candidate_codes = {c['code'] for c in buy_candidates}
            current_active = self.get_active_stock_code(exclude_codes=candidate_codes)

            if current_active:
                cur_act_name = self.get_stock_name(current_active)
                cur_act_state = self.strategies[current_active].position.state.value
                for cand in buy_candidates:
                    logger.info(
                        f"   🔒 [1종목 순환매매 대기] 현재 봇 운용 종목 [{cur_act_name}] 포지션({cur_act_state}) 보유 중 ➔ "
                        f"[{cand['name']}] (점수: {cand['priority_score']:.1f}점) 전량 매도 완료 전까지 신규 매수 대기"
                    )
                    self._rollback_strategy_state(cand['strat'], cand['order'], cand['prev_pos'], cand['prev_cash'])
            else:
                # 2. 봇 운용 슬롯이 비어있음 (0/1): 전략 타점을 통과한 후보 중 [우선순위 1위 단 1종목 즉시 2주 매수 집행]
                # (장초반 거래량/점수 미성숙으로 인해 실제 매수 기회 자체를 차단하던 불필요한 45~50점 하드 커트라인 제거!)
                buy_candidates.sort(
                    key=lambda x: (
                        x.get('cond_overlap', 0),
                        x['priority_score'],
                        x['details'].get('day_val_eok', 0.0),
                        x.get('rvp_60s', 100.0),
                    ),
                    reverse=True,
                )

                # 🏆 1종목 슬롯 잠금은 실제 활성 보유 또는 미체결 매수 주문 진행 중일 때만 적용 (전량 매도 후 즉시 개방)
                if self.pending_buy_orders:
                    for cand in buy_candidates:
                        self._rollback_strategy_state(cand['strat'], cand['order'], cand['prev_pos'], cand['prev_cash'])
                    buy_candidates = []

                if not buy_candidates:
                    return

                winner = buy_candidates[0]
                w_code = winner['code']
                w_name = winner['name']
                w_score = winner['priority_score']
                w_order = winner['order']
                w_strat = winner['strat']
                w_fut_label = winner.get('fut_label', '선물지수')
                w_fut_badge = winner.get('fut_badge', '🟢정상')
                w_d = winner['details']

                w_entry_mode = str(getattr(w_strat.position, 'entry_mode', '') or '')
                if w_entry_mode == "1M_SMA120_CROSS":
                    mode_tag = f"{w_fut_label} {w_fut_badge} 1분봉 SMA 120<60,40 · 1>120 1차 50%"
                elif w_entry_mode == "1M_TEMA20_120_GC":
                    mode_tag = f"{w_fut_label} {w_fut_badge} 1분봉 TEMA 20-120 골든크로스 1차 50%"
                elif w_entry_mode == "1M_TEMA5_20_GATE_HIGH":
                    mode_tag = f"{w_fut_label} {w_fut_badge} 1분봉 TEMA5-20 GC · SMA20>40>60 · 급등관문고가선 돌파 1차 50%"
                elif w_entry_mode == "2M_OPEN3M":
                    mode_tag = f"{w_fut_label} {w_fut_badge} 시가3분 야간선물({winner.get('overnight_regime', w_fut_label)})·2분봉 RVP"
                else:
                    mode_tag = f"{w_fut_label} {w_fut_badge} 1분봉 {w_entry_mode}"

                streak_tag = f", 🔥세력3천만+: {w_d.get('big_order_streak')}연타(+{w_d.get('score_big_streak', 0.0):.0f}점)" if w_d.get('big_order_streak', 0) > 0 else ""
                logger.info(
                    f"👑 [1종목 순환매매 1위 매수 집행] [{w_name}({w_code})] [🔥조건중복 {winner.get('cond_overlap', 0)}/{self.condition_total}] "
                    f"점수 1위: {w_score:.1f}점 ({mode_tag}) ➔ {w_order.qty}주 1차 50% 실전 매수 집행! "
                    f"[💧거래대금: {w_d.get('day_val_eok', 0.0):,.1f}억(120t {w_d.get('t120_today_bars', 0)}봉), "
                    f"⚡전일대비 거래량: {w_d.get('vol_ratio_prev', 0.0):.1f}%, "
                    f"시가지지 캔들순도: {w_d.get('score_shape', 0.0):.0f}점, "
                    f"기준선안착: {w_d.get('gijun_diff_pct', 0.0):+.2f}%, 120틱SMA: {w_d.get('score_120t', 0.0):.0f}점{streak_tag}]"
                )
                self.execute_order(
                    w_code,
                    w_name,
                    w_order,
                    prev_pos=winner['prev_pos'],
                    prev_cash=winner['prev_cash']
                )

                # 1위 종목 진입으로 슬롯(1/1) 점유 ➔ 2위 이하 탈락 후보들은 상태 안전 원복 후 대기 (매도 후 다음 순환 때 매수 가능)
                for other in buy_candidates[1:]:
                    logger.info(
                        f"   ⏸️ [{other['name']}({other['code']})] (점수: {other['priority_score']:.1f}점) - "
                        f"1위 [{w_name}] 진입으로 슬롯(1/1) 마감 ➔ 매도 후 다음 순환매매 대기"
                    )
                    self._rollback_strategy_state(other['strat'], other['order'], other['prev_pos'], other['prev_cash'])

    def start_loop(self, interval_sec: int = 5):
        """실시간 반복 감시 시작 (1분봉 SMA 120<60,40 -> 1>120/5>120 · 변곡전 -2%여유 · TEMA60 50% 분할익절 + SMA 40-120 잔량매도)"""
        logger.info(
            f"🔄 실시간 감시({self.condition_name or '지정 관심종목'}) "
            f"1분봉 SMA(120<60,40 -> 1>120 1차·5>120 2차) / 변곡전 -2% 여유 / TEMA60·기준·세력(50%) + SMA 40-120(잔량) 감시를 시작합니다 (대기 {interval_sec}초, 보유중 2초)."
        )
        try:
            while True:
                try:
                    self.run_cycle()
                except Exception as cycle_err:
                    logger.error(f"❌ [사이클 에러] 주기 실행 중 예외 발생: {cycle_err}", exc_info=True)
                is_focused_mode = bool(self.get_active_stock_code() or (self.get_focused_stock_code() if hasattr(self, 'get_focused_stock_code') else None))
                wait_sec = min(interval_sec, 2) if is_focused_mode else interval_sec
                woke_early = self.condition_wakeup_event.wait(timeout=wait_sec)
                if woke_early:
                    self.condition_wakeup_event.clear()
                    logger.info("⚡ [실시간 후보/수급 갱신] 후보 등록 및 1분봉 SMA120/SMA40-120 타점 점검!")
        except KeyboardInterrupt:
            logger.info("🛑 사용자에 의해 감시 루프가 정상 종료되었습니다.")


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description="키움 실시간 조건검색 전용 1종목 집중 매매 봇")
    parser.add_argument("--once", action="store_true", help="1회 감시만 실행 후 종료")
    parser.add_argument("--dry-run", action="store_true", help="모의 안전 모드(주문 미전송)")
    parser.add_argument("--interval", type=int, default=5, help="루프 감시 주기(초, 기본 5초·보유중 2초)")
    parser.add_argument("--condition", nargs="?", const="", type=str, default="Traiding,traiding,Traiding1,traiding1",
                        help="키움 실시간 조건검색식 이름 (빈 문자열이면 조건검색 미사용·시세전용 웹소켓)")
    parser.add_argument("--no-condition", action="store_true",
                        help="조건검색 미사용 강제 (시세전용 웹소켓 + 관심종목 Top5 모드)")
    parser.add_argument("--watchlist-file", type=str, default="",
                        help="조건검색 대신 감시할 관심종목 JSON/CSV 파일 경로 (예: execution/top5_volatile_watchlist.json)")
    parser.add_argument("--watchlist", type=str, default="",
                        help="직접 지정할 쉼표 구분 관심종목 코드 (최대 5개, 예: 104620,003350,225190)")
    parser.add_argument("--min-overlap", type=int, default=2,
                        help="신규 매수 허용 최소 조건식 중복 포착 수 (기본 2=중복 4·3·2순 Top10 엄선)")
    parser.add_argument("--min-stay-sec", type=float, default=30.0,
                        help="조건식 최소 연속 체류 인증 시간(초, 기본 30초 — 1~5초 휩소 들락날락 차단)")
    parser.add_argument("--fixed-qty", type=int, default=2,
                        help="고정 매수 수량 (기본값: 2주, 계좌 예수금 조회 TR 생략)")
    parser.add_argument("--no-ws", action="store_true", help="실시간 조건검색 웹소켓 비활성화")
    parser.add_argument("--no-auto-top5-upgrade", action="store_true",
                        help="정규장 마감 후(15:32+) Top 5 관심종목 자동 업그레이드 비활성화")

    args = parser.parse_args()

    # 🛡️ 동일 AppKey 웹소켓 세션 충돌(R10001) 방지를 위한 OS 파일 락 (중복 실행 차단)
    _instance_lock_fp = None
    if not args.once:
        try:
            os.makedirs("logs", exist_ok=True)
            lock_path = os.path.join("logs", "trading_bot_holdings_only.lock")
            pid_info_path = os.path.join("logs", "trading_bot_holdings_only.pid")
            _instance_lock_fp = open(lock_path, "a+", encoding="utf-8")
            if sys.platform.startswith("win"):
                import msvcrt
                _instance_lock_fp.seek(0)
                msvcrt.locking(_instance_lock_fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(_instance_lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_meta = f"pid={os.getpid()} started={datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            _instance_lock_fp.seek(0)
            _instance_lock_fp.truncate()
            _instance_lock_fp.write(lock_meta + "\n")
            _instance_lock_fp.flush()
            try:
                with open(pid_info_path, "w", encoding="utf-8") as pf:
                    pf.write(lock_meta + "\n")
            except Exception:
                pass
        except Exception as lock_err:
            existing_info = ""
            try:
                pid_info_path = os.path.join("logs", "trading_bot_holdings_only.pid")
                if os.path.exists(pid_info_path):
                    with open(pid_info_path, "r", encoding="utf-8") as pf:
                        existing_info = pf.read().strip()
            except Exception:
                pass
            if not existing_info:
                try:
                    if _instance_lock_fp is not None:
                        _instance_lock_fp.seek(0)
                        existing_info = _instance_lock_fp.read().strip()
                        _instance_lock_fp.close()
                except Exception:
                    pass
            else:
                try:
                    if _instance_lock_fp is not None:
                        _instance_lock_fp.close()
                except Exception:
                    pass
            logger.error(
                f"⛔ 이미 다른 자동매매 봇 인스턴스가 실행 중입니다({existing_info or lock_err}). "
                "동일 AppKey 웹소켓 충돌(R10001) 방지를 위해 새 프로세스를 종료합니다."
            )
            sys.exit(1)

    effective_condition = "" if args.no_condition else str(args.condition or "")
    explicit_wl_codes = [c.strip() for c in str(args.watchlist or "").split(",") if c.strip()]
    try:
        bot = SafeHoldingsThemeGateBot(
            is_real=True,
            dry_run=args.dry_run,
            condition_name=effective_condition,
            enable_ws=(not args.no_ws),
            min_overlap=args.min_overlap,
            fixed_qty=args.fixed_qty,
            min_cond_stay_sec=args.min_stay_sec,
            watchlist_file=args.watchlist_file,
            watchlist_codes=explicit_wl_codes,
            auto_top5_upgrade=(not args.no_auto_top5_upgrade),
        )

        if args.once:
            bot.run_cycle()
        else:
            bot.start_loop(interval_sec=args.interval)
    except Exception as fatal_err:
        logger.exception(f"❌ [치명적 오류] 봇 실행 중 예외로 종료되었습니다: {fatal_err}")
        sys.exit(1)

