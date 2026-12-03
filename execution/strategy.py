from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, List, Dict, Any
import time
import pandas as pd
import numpy as np

try:
    from indicators import (
        calculate_day3_m_line,
        calculate_120t_tema_indicators,
        calculate_1m_tema_indicators,
        calculate_2m_tema_indicators,
        check_daily_ma3_5_eligible,
        calculate_3m_sma5_20_status,
    )
except ImportError:
    from execution.indicators import (
        calculate_day3_m_line,
        calculate_120t_tema_indicators,
        calculate_1m_tema_indicators,
        calculate_2m_tema_indicators,
        check_daily_ma3_5_eligible,
        calculate_3m_sma5_20_status,
    )

def calculate_wma(series: pd.Series, period: int = 60) -> pd.Series:
    """WMA(가중이동평균) 고속 연산 (120틱 WMA 순차돌파 및 고점 반전 연산)"""
    if series is None or period <= 0 or len(series) < period:
        return pd.Series(np.nan, index=getattr(series, 'index', None), dtype=float)
    clean_vals = np.asarray(series.ffill().bfill(), dtype=float)
    weights = np.arange(1, period + 1, dtype=float)
    w_sum = weights.sum()
    out = np.full(len(clean_vals), np.nan, dtype=float)
    windows = np.lib.stride_tricks.sliding_window_view(clean_vals, period)
    out[period - 1:] = (windows @ weights) / w_sum
    return pd.Series(out, index=series.index, dtype=float)

class StrategyState(str, Enum):
    IDLE = "IDLE"                                     # 대기 중 (1차 진입 탐색)
    FIRST_BUY_DONE = "FIRST_BUY_DONE"                 # 1차 매수 완료 (50% 보유)
    FULL_POSITION = "FULL_POSITION"                   # 2차 매수 완료 (100% 보유)
    PROFIT_TAKEN = "PROFIT_TAKEN"                     # 익절 완료 (다음 관문선 재매수 대기)
    STOPPED_OUT = "STOPPED_OUT"                       # 손절 완료 (냉각/연속손실 방어 대기)
    REENTRY_HOLDING = "REENTRY_HOLDING"               # 재매수 완료 보유 중
    TERMINATED = "TERMINATED"                         # 일봉 데드크로스로 전략 완전 종료

@dataclass
class TradeOrder:
    timestamp: Any
    action: str                     # "BUY_1", "BUY_2", "TAKE_PROFIT", "RE_BUY", "RE_SELL", "STOP_LOSS", "TERMINATE_EXIT"
    price: float
    qty: int
    amount: float
    reason: str
    stage: str

@dataclass
class PositionTracker:
    state: StrategyState = StrategyState.IDLE
    total_qty: int = 0
    avg_price: float = 0.0
    first_buy_price: float = 0.0
    first_buy_qty: int = 0
    second_buy_price: float = 0.0
    second_buy_qty: int = 0
    second_buy_time: float = 0.0
    max_profit_pct: float = 0.0
    bep_locked: bool = False
    reentry_qty: int = 0
    reentry_price: float = 0.0
    last_gate_line: float = 0.0
    last_gate_high: float = 0.0
    last_gijun_line: float = 0.0
    entry_mode: str = ""                # "GATE_SUPPORT" (노란선 1차) or "HIGH_BREAKOUT" (검정점선/기준선 1차)
    first_cross_type: str = ""          # "TEMA60_120_GC" or "SMA40_60_GC"
    first_cross_price: float = 0.0      # 골든크로스 시점의 가격
    first_gijun_cleared: bool = False   # 1번째 분홍색 기준선 돌파 완료 여부
    cleared_gijun_price: float = 0.0    # 돌파 완료한 1번째 분홍색 기준선 가격
    second_gijun_price: float = 0.0     # 고점에서 새로 형성된 2번째 분홍색 기준선 가격
    touched_first_gijun: bool = False   # 1번째 분홍색 기준선 부근(-0.8% 이내) 도달 여부
    reentry_count: int = 0
    base_account_qty: int = 0
    entry_time: float = 0.0
    low_5m: float = 0.0                 # 첫 5분봉 저가 (제1전략 손절선 기준)
    open_5m: float = 0.0                # 첫 5분봉 시가 (제1전략 지지선 기준)
    trade_count_today: int = 0          # 당일 매매 완료 횟수 (제1전략 ➔ 제2전략 회전 전환용)
    tema60_bull_armed: bool = False     # 매수 진입 이후 테마60 > 테마120 정배열 안착 확인 여부 (사자마자 즉시 매도 원천 방지)
    tema60_120_armed: bool = False      # 1분봉 TEMA 60-120 정배열 안착 여부
    last_entry_gc_key: str = ""         # 직전 진입한 1분봉 TEMA 60-120 GC 봉 키 (동일 파동 중복 재진입 방지)
    tema30_60_armed: bool = False       # 매수 진입 이후 테마30 >= 테마60 정배열 안착 확인 여부
    tema15_120_armed: bool = False      # 매수 진입 이후 테마15 >= 테마120 안착 확인 여부
    sma5_60_armed: bool = False         # 매수 진입 이후 120틱 단순5이평 >= 단순60이평 안착 확인 여부
    sma5_60_buy2_armed: bool = True     # 1차 매수 시점 기준 신규 5-60 GC 2차 매수 대기 가능 여부
    m1_tema5_20_armed: bool = False     # 매수 진입 이후 1분봉 테마 5 >= 20 정배열 안착 이력
    m1_tema5_sma20_armed: bool = False  # 매수 진입 이후 1분봉 테마 5 >= 단순 20 안착 이력 (수익률 <= 2% 또는 5-60 GC전 매도용)
    m1_tema5_60_armed: bool = False     # 매수 진입 이후 1분봉 테마 5 >= 테마 60 골든크로스/정배열 안착 이력 (5-60 DC 매도용)
    m1_tema20_120_armed: bool = False   # 매수 진입 이후 1분봉 테마 20 >= 테마 120 골든크로스/정배열 안착 이력 (20-120 DC 매도용)
    m1_sma40_120_armed: bool = False    # 매수 진입 이후 1분봉 SMA 40 >= SMA 120 정배열 안착 이력 (40-120 DC 매도용)
    m3_sma5_20_armed: bool = False      # 3분봉 단순 5 >= 20 정배열 안착 이력 (오판정 방지용)
    m3_dead_cross_seen: bool = False    # 보유 중 3분봉 SMA 5-20 데드크로스 발생 기록 (청산 후 타종목 전환용)
    # ── [3관문선(테마관문·WMA관문·WMA고가) + 기준선 파동 연속 대응 필드] ──
    entry_tri_ceiling: float = 0.0      # 진입 당시 3관문 천장 가격
    entry_tri_floor: float = 0.0        # 진입 당시 3관문 바닥 가격
    entry_theme_gate: float = 0.0       # 진입 당시 테마 급등관문선 가격
    highest_theme_gate: float = 0.0     # 진입 이후 상향 갱신된 최고 테마 급등관문선
    ratchet_prev_theme_gate: float = 0.0  # 상향 래칫 기반 바로 이전 테마 급등관문선 (트레일링 스탑로스 기준)
    tri_gate_cleared: bool = False      # 3관문 돌파 완료 여부
    target_gijun_price: float = 0.0     # 현재 목표로 삼고 있는 변곡 기준선 가격
    touched_target_gijun: bool = False  # 목표 기준선 부근(99.5%~) 접근 이력
    support_gijun_price: float = 0.0    # 돌파 완료 후 지지선으로 승격된 직전 기준선 가격
    failed_gijun_price: float = 0.0     # 돌파 실패 후 하락을 야기한 기준선 가격
    gijun_cleared_count: int = 0        # 당일 연속 기준선 돌파 횟수
    wave_no: int = 1                    # 당일 해당 종목 파동 차수 (1=바닥 1차, 2+=3관문 재돌파)
    wave_high_price: float = 0.0        # 현재 보유 파동 중 최고가
    session_high_price: float = 0.0     # 당일 포착 이후 최고가
    prev_wave_tri_floor: float = 0.0    # 직전 상승 파동의 3관문 바닥 가격 (계단 하향 비교용)
    saw_gate_pullback: bool = False     # PROFIT_TAKEN 후 관문선 아래/근접 조정 경유 여부
    saw_rebound_to_gate: bool = False   # 조정 후 3관문 재도전 반등 시작 여부
    consecutive_losses: int = 0         # 당일 연속 손실 횟수
    realized_pnl_pct_today: float = 0.0 # 당일 누적 실현손익 (%)
    last_exit_price: float = 0.0        # 직전 매도 체결가
    last_exit_time: float = 0.0         # 직전 매도 시각
    last_exit_pnl_pct: float = 0.0      # 직전 매도 수익률 (%)
    top_confirmed_reason: str = ""      # 3관문 재돌파 실패 시 고점 확정 사유
    watch_initialized: bool = False     # 120틱 관찰 시작 기록 여부 (포착 즉시 매수 차단용)
    watch_start_bar_key: str = ""       # 관찰 시작 시점 120틱 마지막 봉 식별자
    saw_decline_phase: bool = False     # 관찰 이후 120틱 하락(파란색 음운: TEMA60 < TEMA120) 경유 확인 여부
    saw_15_30_cooling: bool = False     # 관찰 이후 120틱 단기 눌림/조정(TEMA15 <= TEMA30) 확인 여부
    peak_price_since_watch: float = 0.0 # IDLE 관찰 기간 최고가
    # ── [1분봉 TEMA 5-20 관문고가선 + RSI 70 분할매수 / 세력선·기준선 분할익절 / TEMA 60-120 손절] ──
    entry_gate_high: float = 0.0        # 진입 당시 1분봉 급등관문고가선 가격
    entry_bar_key: str = ""             # 1차 매수 진입 봉 키
    seryek_cleared: bool = False        # 1분봉 세력선 돌파 완료 여부
    seryek_clear_price: float = 0.0     # 세력선 돌파 당시 세력선 값
    partial_tp_done: bool = False       # 세력선/기준선 50% 하이브리드 분할익절 완료 여부
    rsi_buy2_done: bool = False         # 2차 50% 피라미딩 매수 완료 여부
    entry_gijun_price: float = 0.0      # 매수 진입 시점 1분봉 기준선 스냅샷
    entry_seryek_price: float = 0.0     # 매수 진입 시점 1분봉 세력선 스냅샷
    gs_inflection_seen: bool = False    # 매수 이후 기준선·세력선 변곡/상향안착 확인 여부 (-2% 초기 여유구간 해제 기준)
    t60_above_gs_armed: bool = False    # 보유 중 1분봉 TEMA60 >= min(기준선, 세력선) 상향 안착 이력
    t60_gs_dc_streak: int = 0           # 1분봉 TEMA60 < min(기준선, 세력선) 연속 이탈 확인 카운트 (노이즈 방어)
    t5_60_dc_streak: int = 0            # 장중 1분봉 TEMA 5-60 데드크로스 연속 확인 카운트 (노이즈 방어)
    t20_120_dc_streak: int = 0          # 장중 1분봉 TEMA 20-120 데드크로스 연속 확인 카운트 (노이즈 방어)
    s40_120_dc_streak: int = 0          # 장중 1분봉 SMA 40-120 데드크로스 연속 확인 카운트 (노이즈 방어)
    atr_1m_pct: float = 0.0             # 최근 1분봉 ATR(14) 대비 주가 비율 (%)
    rsi_peak_in_pos: float = 0.0        # 1차 매수 후 포지션 내 최고 RSI(14) 기록

class ThemeGate60mStrategy:
    """
    60분봉 테마급등관문선 & 테마기준선 분할/순환 매매 전략 엔진
    """
    def __init__(self, initial_capital: float = 10_000_000, 
                 gate_sl_pct: float = 0.015,
                 max_reentry: int = 0,
                 fixed_qty: int = 2):
        self.initial_capital = initial_capital
        self.cash = initial_capital
        self.gate_sl_pct = gate_sl_pct
        self.max_reentry = max_reentry
        self.fixed_qty = fixed_qty
        self.last_sell_time: float = 0.0
        self.position = PositionTracker()
        self.trade_history: List[TradeOrder] = []

    def _update_idle_decline_phase(
        self,
        df_120t: Optional[pd.DataFrame],
        df_120t_calc: pd.DataFrame,
        tick_close: float
    ) -> None:
        """
        조건검색 포착 즉시 매수('이미 진행 중인 15>30 추격 매수')를 방지하고,
        관찰 시작 이후 120틱 하락(파란색 음운: 60<120) 또는 단기 눌림(15<=30) 경유 여부를 추적.
        """
        if df_120t_calc is None or df_120t_calc.empty:
            return

        ts_list = None
        if df_120t is not None and len(df_120t) == len(df_120t_calc):
            if 'time' in df_120t.columns:
                ts_list = df_120t['time'].astype(str).str[:19].tolist()
            elif isinstance(df_120t.index, pd.DatetimeIndex):
                ts_list = df_120t.index.strftime('%Y-%m-%d %H:%M:%S').tolist()

        if ts_list:
            last_ts = ts_list[-1]
            same_last_cnt = sum(1 for t in ts_list if t == last_ts)
            cur_key = f"TS|{last_ts}|{same_last_cnt}"
        else:
            cur_key = f"IDX|{len(df_120t_calc)}"

        last_row = df_120t_calc.iloc[-1]
        cur_yellow = bool(last_row.get('is_yellow_cloud', False))
        t60_val = float(last_row.get('tema60', np.nan))
        t120_val = float(last_row.get('tema120', np.nan))
        t15_val = float(last_row.get('tema15', np.nan))
        t30_val = float(last_row.get('tema30', np.nan))
        cur_clear_blue = (not cur_yellow) and (
            np.isnan(t60_val) or np.isnan(t120_val) or t120_val <= 0 or t60_val < t120_val * 0.9998
        )
        cur_15_cooling = (
            not np.isnan(t15_val) and not np.isnan(t30_val) and t15_val <= t30_val
        )

        if not self.position.watch_initialized:
            self.position.watch_initialized = True
            self.position.watch_start_bar_key = cur_key
            self.position.peak_price_since_watch = tick_close
            self.position.saw_decline_phase = bool(cur_clear_blue)
            self.position.saw_15_30_cooling = bool(cur_15_cooling)
            return

        if tick_close > self.position.peak_price_since_watch:
            self.position.peak_price_since_watch = tick_close

        if cur_clear_blue:
            self.position.saw_decline_phase = True
        if cur_15_cooling:
            self.position.saw_15_30_cooling = True

        if self.position.saw_decline_phase and self.position.saw_15_30_cooling:
            return

        # 3~5초 폴링 사이클 사이에 발생한 단기 눌림(15<=30) 또는 음운(60<120) 구간까지 타임스탬프 기준으로 누락 없이 포착
        start_key = str(self.position.watch_start_bar_key or "")
        if ts_list and start_key.startswith("TS|"):
            parts = start_key.split("|")
            if len(parts) == 3:
                start_ts = parts[1]
                start_cnt = int(parts[2])
                seen_same = 0
                after_indices = []
                for idx_pos, t_str in enumerate(ts_list):
                    if t_str > start_ts:
                        after_indices.append(idx_pos)
                    elif t_str == start_ts:
                        seen_same += 1
                        if seen_same > start_cnt:
                            after_indices.append(idx_pos)
                if after_indices:
                    post_df = df_120t_calc.iloc[after_indices]
                    blue_mask = ~post_df['is_yellow_cloud'].astype(bool)
                    deep_blue = (post_df['tema60'] < post_df['tema120'] * 0.9995)
                    if int(blue_mask.sum()) >= 2 or bool((blue_mask & deep_blue).any()):
                        self.position.saw_decline_phase = True
                    if 'is_tema15_30_bull' in post_df.columns and bool((~post_df['is_tema15_30_bull'].astype(bool)).any()):
                        self.position.saw_15_30_cooling = True
        elif start_key.startswith("IDX|"):
            try:
                start_len = int(start_key.split("|")[1])
                if len(df_120t_calc) > start_len:
                    post_df = df_120t_calc.iloc[-(len(df_120t_calc) - start_len):]
                    blue_mask = ~post_df['is_yellow_cloud'].astype(bool)
                    if bool(blue_mask.any()):
                        self.position.saw_decline_phase = True
                    if 'is_tema15_30_bull' in post_df.columns and bool((~post_df['is_tema15_30_bull'].astype(bool)).any()):
                        self.position.saw_15_30_cooling = True
            except Exception:
                pass
        
    def evaluate_bar(
        self, 
        row: pd.Series, 
        daily_dead_cross: bool = False, 
        daily_bull: bool = True, 
        row_120t: Optional[pd.Series] = None,
        df_daily: Optional[pd.DataFrame] = None,
        day3_m_line: Optional[float] = None,
        current_price: Optional[float] = None,
        **kwargs
    ) -> Optional[TradeOrder]:
        """
        단일 60분봉 및 일봉 데이터에 대한 상태 전이 및 주문 발생 평가 (120틱 및 재매수 로직 완전 배제)
        - 매수: 1차 매수(관문선 지지/변곡 또는 기준선 돌파) -> 2차 매수(기준선 돌파 50% 불타기)
        - 매도 2대 원칙:
          1) M = 종가 + nPreDayClose(1) + nPreDayClose(2); M/3 실시간 3일선 수식선 이탈 즉시 전량 매도
          2) 60분봉 기준선 변곡선(M선) 넘지 못할 경우 즉시 전량 매도
        - 매도 후: 재매수 없이 즉시 전량 청산 완료(IDLE 복귀) 및 슬롯 반환
        """
        timestamp = row.name if hasattr(row, 'name') else row.get('timestamp')
        close = row['close']
        high = row['high']
        low = row['low']
        open_price = row['open']
        
        gate_line = row.get('theme_gate', np.nan)
        gate_high = row.get('theme_gate_high', np.nan)
        gijun_line = row.get('theme_gijun', np.nan)
        is_gate_up = row.get('gate_up_turnaround', False)
        gate_cross_up = row.get('gate_cross_up', False)

        # 현재가 결정 (120틱 배제): current_price 우선, 전달된 row_120t close fallback, 기본값 60분봉 close
        if current_price is not None and float(current_price) > 0:
            tick_close = float(current_price)
        elif row_120t is not None and 'close' in row_120t and pd.notna(row_120t['close']) and float(row_120t['close']) > 0:
            tick_close = float(row_120t['close'])
        else:
            tick_close = float(close)

        # 실시간 3일선 M/3 수식선 계산: M = 종가 + nPreDayClose(1) + nPreDayClose(2); 수식선 = M / 3.0
        m_val = 0.0
        pred1 = 0.0
        pred2 = 0.0
        if day3_m_line is None or day3_m_line <= 0:
            if df_daily is not None and not df_daily.empty:
                day3_m_line, m_val, pred1, pred2 = calculate_day3_m_line(df_daily, tick_close)
            else:
                day3_m_line = 0.0
        else:
            m_val = day3_m_line * 3.0

        # ⚡ [120틱 상·하단 통합 파동 및 단순 이평(SMA 5/40/60) 연산 (하위 호환 df_3m/df_10m fallback 지원)]:
        # 핵심: 120틱 단순 5-40 GC(1차 매수), 단순 5-60 GC(2차 매수), 단순 5-60 DC(전량 매도)
        df_120t_explicit = kwargs.get('df_120t', None)
        df_3m_raw = kwargs.get('df_3m', None) if df_120t_explicit is not None else None
        df_1m_raw = kwargs.get('df_1m', None)
        has_3m_sma, m3_s5, m3_s20, m3_is_dc_bar, m3_is_bull = calculate_3m_sma5_20_status(
            df_3m_raw, current_price=tick_close
        )
        if self.position.state != StrategyState.IDLE and has_3m_sma and (m3_s5 >= m3_s20 or m3_is_dc_bar):
            self.position.m3_sma5_20_armed = True
        is_3m_sma5_20_dc_now = bool(
            has_3m_sma and (m3_is_dc_bar or (self.position.m3_sma5_20_armed and m3_s5 < m3_s20))
        )
        if self.position.state in (StrategyState.FIRST_BUY_DONE, StrategyState.FULL_POSITION) and is_3m_sma5_20_dc_now:
            self.position.m3_dead_cross_seen = True

        # ⚡ [1분봉 주력 파동·매매 지표]:
        #    - 관심: 1분봉 TEMA 5-20 골든크로스 & 단순이평 SMA 20>40>60 정배열
        #    - 1차(50%): 급등관문고가선(theme_gate_high) 돌파 / 2차(50%): SMA 20>40>60 + RSI(14) 70 돌파
        #    - 매도 일원화: 1분봉 TEMA 5-60 데드크로스(TEMA5 < TEMA60) 시 전량 매도
        df_2m_raw = kwargs.get('df_2m', None)
        has_2m_wave = False
        df_2m_calc = None
        m1_t5 = np.nan
        m1_t20 = np.nan
        m1_t60 = np.nan
        m1_t120 = np.nan
        m1_t240 = np.nan
        prev_m1_t5 = np.nan
        prev_m1_t20 = np.nan
        prev_m1_t60 = np.nan
        prev_m1_t120 = np.nan
        prev_m1_t240 = np.nan
        m1_s1 = np.nan
        m1_s5 = np.nan
        m1_s20 = np.nan
        m1_s40 = np.nan
        m1_s60 = np.nan
        m1_s120 = np.nan
        prev_m1_s1 = np.nan
        prev_m1_s5 = np.nan
        prev_m1_s40 = np.nan
        prev_m1_s60 = np.nan
        prev_m1_s120 = np.nan
        prev_1m_close = np.nan
        gate_1m = np.nan
        settled_gate_1m = np.nan
        active_1m_gate = np.nan
        gate_high_1m = np.nan
        prev_gate_high_1m = np.nan
        active_1m_gate_high = np.nan
        gijun_1m = np.nan
        prev_gijun_1m = np.nan
        active_1m_gijun = np.nan
        seryek_1m = np.nan
        prev_seryek_1m = np.nan
        active_1m_seryek = np.nan
        rsi14_1m = np.nan
        prev_rsi14_1m = np.nan
        is_1m_rsi70_cross_up = False
        is_1m_rsi_above_70 = False
        last_1m_open = tick_close
        last_1m_high = tick_close
        prev_1m_low = tick_close
        atr1m_pct = 0.0
        is_1m_gate_cross_up = False
        bars_since_1m_gate_gc = np.nan
        m1_gate_gc_bar_key = ""
        is_m1_tema5_20_bull = False
        is_m1_tema5_20_gc_bar = False
        is_m1_tema5_20_dc_bar = False
        is_m1_tema5_20_dead = False
        is_m1_tema5_sma20_dc_bar = False
        is_m1_tema5_sma20_dead = False
        is_m1_tema5_60_dc_bar = False
        is_m1_tema5_60_dead = False
        is_m1_tema20_120_bull = False
        is_m1_tema20_120_gc_bar = False
        is_m1_tema20_120_dc_bar = False
        is_m1_tema20_120_dead = False
        bars_since_m1_20_120_gc = np.nan
        m1_gc_20_120_bar_key = ""
        is_m1_tema60_120_bull = False
        is_m1_tema60_120_gc_bar = False
        is_m1_tema60_120_dc_bar = False
        is_m1_tema60_120_dead = False
        is_m2_tema60_rising = False
        bars_since_m1_60_120_gc = np.nan
        m1_gc_60_120_bar_key = ""
        m2_cur_bar_key = ""
        is_m1_tema60_240_dc_bar = False
        is_m1_tema60_240_dead = False
        is_m1_tema5_rising = False
        is_m1_wma5_20_bull = False
        is_m1_sma40_gt_60 = False
        is_m1_sma20_40_60_bull = False
        is_m1_sma120_lt_40_60 = False
        is_m1_sma1_120_bull = False
        is_m1_sma1_120_gc_bar = False
        bars_since_m1_1_120_gc = np.nan
        m1_gc_1_120_bar_key = ""
        is_m1_sma5_120_bull = False
        is_m1_sma5_120_gc_bar = False
        is_m1_sma40_120_bull = False
        is_m1_sma40_120_dc_bar = False
        is_m1_sma40_120_dead = False
        is_m1_gijun_peak_bar = False
        is_m1_seryek_cross_bar = False
        is_m1_sma5_60_bull = False
        is_m1_sma5_60_gc_bar = False
        is_m1_sma5_60_dc_bar = False
        is_m1_sma5_60_dead = False
        m1_bars_since_5_60_gc = np.nan

        wave_raw = df_1m_raw
        if not (isinstance(wave_raw, pd.DataFrame) and not wave_raw.empty and len(wave_raw) >= 20 and 'close' in wave_raw):
            wave_raw = df_2m_raw

        def _extract_wave_bar_key(df_src: pd.DataFrame, pos: int) -> str:
            if pos < 0 or pos >= len(df_src):
                return ""
            if 'datetime' in df_src.columns:
                return str(df_src['datetime'].iloc[pos])
            if 'time' in df_src.columns:
                return str(df_src['time'].iloc[pos])
            return str(df_src.index[pos])

        if isinstance(wave_raw, pd.DataFrame) and not wave_raw.empty and len(wave_raw) >= 20 and 'close' in wave_raw:
            df_2m_calc = calculate_1m_tema_indicators(wave_raw, current_price=tick_close)
            if not df_2m_calc.empty:
                has_2m_wave = True
                last_1m = df_2m_calc.iloc[-1]
                prev_1m = df_2m_calc.iloc[-2] if len(df_2m_calc) >= 2 else last_1m
                prev_1m_close = float(prev_1m.get('close', np.nan))
                m1_t5 = float(last_1m.get('tema5', np.nan))
                m1_t20 = float(last_1m.get('tema20', np.nan))
                m1_t60 = float(last_1m.get('tema60', np.nan))
                m1_t120 = float(last_1m.get('tema120', np.nan))
                m1_t240 = float(last_1m.get('tema240', np.nan))
                prev_m1_t5 = float(prev_1m.get('tema5', np.nan))
                prev_m1_t20 = float(prev_1m.get('tema20', np.nan))
                prev_m1_t60 = float(prev_1m.get('tema60', np.nan))
                prev_m1_t120 = float(prev_1m.get('tema120', np.nan))
                prev_m1_t240 = float(prev_1m.get('tema240', np.nan))

                m2_cur_bar_key = _extract_wave_bar_key(wave_raw, len(wave_raw) - 1)

                is_m2_tema60_rising = bool(
                    not np.isnan(m1_t60) and not np.isnan(prev_m1_t60) and m1_t60 > prev_m1_t60
                )
                is_m1_tema60_120_bull = bool(
                    not np.isnan(m1_t60) and not np.isnan(m1_t120) and m1_t120 > 0 and m1_t60 > m1_t120
                )
                is_m1_tema60_120_gc_bar = bool(last_1m.get('is_tema60_120_gc', False)) or bool(
                    not any(np.isnan(x) for x in (prev_m1_t60, prev_m1_t120, m1_t60, m1_t120))
                    and prev_m1_t60 <= prev_m1_t120
                    and m1_t60 > m1_t120
                )
                is_m1_tema60_120_dc_bar = bool(last_1m.get('is_tema60_120_dc', False)) or bool(
                    not any(np.isnan(x) for x in (prev_m1_t60, prev_m1_t120, m1_t60, m1_t120))
                    and prev_m1_t60 >= prev_m1_t120
                    and m1_t60 < m1_t120
                )
                is_m1_tema60_120_dead = bool(
                    is_m1_tema60_120_dc_bar
                    or (not np.isnan(m1_t60) and not np.isnan(m1_t120) and m1_t120 > 0 and m1_t60 < m1_t120)
                )
                bars_since_m1_60_120_gc = float(last_1m.get('bars_since_tema60_120_gc', np.nan))
                if (np.isnan(bars_since_m1_60_120_gc)) and is_m1_tema60_120_gc_bar:
                    bars_since_m1_60_120_gc = 0.0
                if not np.isnan(bars_since_m1_60_120_gc) and bars_since_m1_60_120_gc >= 0:
                    gc_pos = len(df_2m_calc) - 1 - int(bars_since_m1_60_120_gc)
                    m1_gc_60_120_bar_key = _extract_wave_bar_key(wave_raw, gc_pos)

                is_m1_tema60_240_dc_bar = bool(last_1m.get('is_tema60_240_dc', False)) or bool(
                    not any(np.isnan(x) for x in (prev_m1_t60, prev_m1_t240, m1_t60, m1_t240))
                    and prev_m1_t60 >= prev_m1_t240
                    and m1_t60 < m1_t240
                )
                is_m1_tema60_240_dead = bool(
                    is_m1_tema60_240_dc_bar
                    or (not np.isnan(m1_t60) and not np.isnan(m1_t240) and m1_t240 > 0 and m1_t60 < m1_t240)
                )
                is_m1_tema5_60_dc_bar = bool(
                    not any(np.isnan(x) for x in (prev_m1_t5, prev_m1_t60, m1_t5, m1_t60))
                    and prev_m1_t5 >= prev_m1_t60
                    and m1_t5 < m1_t60
                )
                is_m1_tema5_60_dead = bool(
                    is_m1_tema5_60_dc_bar
                    or (not np.isnan(m1_t5) and not np.isnan(m1_t60) and m1_t60 > 0 and m1_t5 < m1_t60)
                )
                is_m1_tema20_120_bull = bool(
                    not np.isnan(m1_t20) and not np.isnan(m1_t120) and m1_t120 > 0 and m1_t20 > m1_t120
                )
                is_m1_tema20_120_gc_bar = bool(last_1m.get('is_tema20_120_gc', False)) or bool(
                    not any(np.isnan(x) for x in (prev_m1_t20, prev_m1_t120, m1_t20, m1_t120))
                    and prev_m1_t120 > 0
                    and m1_t120 > 0
                    and prev_m1_t20 <= prev_m1_t120
                    and m1_t20 > m1_t120
                )
                is_m1_tema20_120_dc_bar = bool(last_1m.get('is_tema20_120_dc', False)) or bool(
                    not any(np.isnan(x) for x in (prev_m1_t20, prev_m1_t120, m1_t20, m1_t120))
                    and prev_m1_t120 > 0
                    and m1_t120 > 0
                    and prev_m1_t20 >= prev_m1_t120
                    and m1_t20 < m1_t120
                )
                is_m1_tema20_120_dead = bool(
                    is_m1_tema20_120_dc_bar
                    or (not np.isnan(m1_t20) and not np.isnan(m1_t120) and m1_t120 > 0 and m1_t20 < m1_t120)
                )
                bars_since_m1_20_120_gc = float(last_1m.get('bars_since_tema20_120_gc', np.nan))
                if np.isnan(bars_since_m1_20_120_gc) and is_m1_tema20_120_gc_bar:
                    bars_since_m1_20_120_gc = 0.0
                elif not np.isnan(bars_since_m1_20_120_gc) and not is_m1_tema20_120_bull:
                    bars_since_m1_20_120_gc = np.nan
                if not np.isnan(bars_since_m1_20_120_gc) and bars_since_m1_20_120_gc >= 0:
                    gc20_pos = len(df_2m_calc) - 1 - int(bars_since_m1_20_120_gc)
                    m1_gc_20_120_bar_key = _extract_wave_bar_key(wave_raw, gc20_pos)
                is_m1_tema5_20_bull = bool(not np.isnan(m1_t5) and not np.isnan(m1_t20) and m1_t20 > 0 and m1_t5 > m1_t20)
                is_m1_tema5_rising = bool(not np.isnan(m1_t5) and not np.isnan(prev_m1_t5) and m1_t5 > prev_m1_t5)
                is_m1_tema5_20_gc_bar = bool(
                    not any(np.isnan(x) for x in (prev_m1_t5, prev_m1_t20, m1_t5, m1_t20))
                    and prev_m1_t5 <= prev_m1_t20
                    and m1_t5 > m1_t20
                )
                is_m1_tema5_20_dc_bar = bool(
                    not any(np.isnan(x) for x in (prev_m1_t5, prev_m1_t20, m1_t5, m1_t20))
                    and prev_m1_t5 >= prev_m1_t20
                    and m1_t5 < m1_t20
                )
                is_m1_tema5_20_dead = bool(
                    is_m1_tema5_20_dc_bar
                    or (not np.isnan(m1_t5) and not np.isnan(m1_t20) and m1_t20 > 0 and m1_t5 < m1_t20)
                )
                is_1m_gate_cross_up = bool(last_1m.get('gate_cross_up', False)) or is_m1_tema5_20_gc_bar
                if 'gate_cross_up' in df_2m_calc.columns:
                    gc5_series = df_2m_calc['gate_cross_up'].fillna(False).to_numpy(dtype=bool)
                    gc5_indices = np.flatnonzero(gc5_series)
                    if len(gc5_indices) > 0:
                        gc5_pos = int(gc5_indices[-1])
                        bars_since_1m_gate_gc = float(len(df_2m_calc) - 1 - gc5_pos)
                        m1_gate_gc_bar_key = _extract_wave_bar_key(wave_raw, gc5_pos)
                elif is_m1_tema5_20_gc_bar:
                    bars_since_1m_gate_gc = 0.0
                    m1_gate_gc_bar_key = m2_cur_bar_key

                gate_1m = float(last_1m.get('theme_gate', np.nan))
                settled_gate_1m = float(prev_1m.get('theme_gate', np.nan))
                active_1m_gate = (
                    gate_1m
                    if (is_1m_gate_cross_up or np.isnan(settled_gate_1m) or settled_gate_1m <= 0)
                    else settled_gate_1m
                )
                gate_high_1m = float(last_1m.get('theme_gate_high', np.nan))
                prev_gate_high_1m = float(prev_1m.get('theme_gate_high', np.nan))
                active_1m_gate_high = (
                    gate_high_1m
                    if (not np.isnan(gate_high_1m) and gate_high_1m > 0)
                    else prev_gate_high_1m
                )
                gijun_1m = float(last_1m.get('theme_gijun', np.nan))
                prev_gijun_1m = float(prev_1m.get('theme_gijun', np.nan))
                active_1m_gijun = (
                    gijun_1m
                    if (not np.isnan(gijun_1m) and gijun_1m > 0)
                    else prev_gijun_1m
                )
                seryek_1m = float(last_1m.get('theme_seryek', np.nan))
                prev_seryek_1m = float(prev_1m.get('theme_seryek', np.nan))
                active_1m_seryek = (
                    seryek_1m
                    if (not np.isnan(seryek_1m) and seryek_1m > 0)
                    else prev_seryek_1m
                )
                is_m1_gijun_peak_bar = bool(last_1m.get('is_gijun_peak', False))
                is_m1_seryek_cross_bar = bool(last_1m.get('seryek_cross_up', False))
                rsi14_1m = float(last_1m.get('rsi14', np.nan))
                prev_rsi14_1m = float(prev_1m.get('rsi14', np.nan))
                is_1m_rsi_above_70 = bool(not np.isnan(rsi14_1m) and rsi14_1m >= 70.0)
                is_1m_rsi70_cross_up = bool(last_1m.get('is_rsi70_cross_up', False)) or bool(
                    not np.isnan(prev_rsi14_1m)
                    and not np.isnan(rsi14_1m)
                    and prev_rsi14_1m <= 70.0
                    and rsi14_1m > 70.0
                )

                is_m1_wma5_20_bull = bool(last_1m.get('is_wma5_20_bull', False))
                m1_s5 = float(last_1m.get('sma5', np.nan))
                m1_s20 = float(last_1m.get('sma20', np.nan))
                prev_m1_s20 = float(prev_1m.get('sma20', np.nan))
                is_m1_tema5_sma20_dc_bar = bool(
                    not any(np.isnan(x) for x in (prev_m1_t5, prev_m1_s20, m1_t5, m1_s20))
                    and prev_m1_t5 >= prev_m1_s20
                    and m1_t5 < m1_s20
                )
                is_m1_tema5_sma20_dead = bool(
                    is_m1_tema5_sma20_dc_bar
                    or (not np.isnan(m1_t5) and not np.isnan(m1_s20) and m1_s20 > 0 and m1_t5 < m1_s20)
                )
                m1_s40 = float(last_1m.get('sma40', np.nan))
                m1_s60 = float(last_1m.get('sma60', np.nan))
                is_m1_sma40_gt_60 = bool(
                    not np.isnan(m1_s40) and not np.isnan(m1_s60) and m1_s60 > 0 and m1_s40 > m1_s60
                )
                is_m1_sma20_40_60_bull = bool(
                    not any(np.isnan(x) for x in (m1_s20, m1_s40, m1_s60))
                    and m1_s60 > 0
                    and (m1_s20 > m1_s40 > m1_s60)
                )
                is_m1_sma5_60_gc_bar = bool(last_1m.get('is_sma5_60_gc', False))
                is_m1_sma5_60_dc_bar = bool(last_1m.get('is_sma5_60_dc', False))
                is_m1_sma5_60_bull = bool(
                    not np.isnan(m1_s5) and not np.isnan(m1_s60) and m1_s60 > 0 and m1_s5 > m1_s60
                )
                is_m1_sma5_60_dead = bool(
                    is_m1_sma5_60_dc_bar
                    or (not np.isnan(m1_s5) and not np.isnan(m1_s60) and m1_s60 > 0 and m1_s5 < m1_s60)
                )
                m1_bars_since_5_60_gc = float(last_1m.get('bars_since_sma5_60_gc', np.nan))

                # ── 1분봉 SMA 120<60 & 120<40 -> 1>120(1차) · 5>120(2차) / SMA 40-120 DC(매도) ──
                m1_s1 = float(last_1m.get('sma1', tick_close))
                if np.isnan(m1_s1) or m1_s1 <= 0:
                    m1_s1 = tick_close
                m1_s120 = float(last_1m.get('sma120', np.nan))
                if len(df_2m_calc) >= 2:
                    _prev_1m_row = df_2m_calc.iloc[-2]
                    prev_m1_s1 = float(_prev_1m_row.get('sma1', _prev_1m_row.get('close', np.nan)))
                    prev_m1_s5 = float(_prev_1m_row.get('sma5', np.nan))
                    prev_m1_s40 = float(_prev_1m_row.get('sma40', np.nan))
                    prev_m1_s60 = float(_prev_1m_row.get('sma60', np.nan))
                    prev_m1_s120 = float(_prev_1m_row.get('sma120', np.nan))
                is_m1_sma120_lt_40_60 = bool(
                    not any(np.isnan(x) for x in (m1_s40, m1_s60, m1_s120))
                    and m1_s120 > 0
                    and (m1_s120 < m1_s60)
                    and (m1_s120 < m1_s40)
                )
                is_m1_sma1_120_bull = bool(
                    not np.isnan(m1_s120) and m1_s120 > 0 and tick_close > m1_s120
                )
                is_m1_sma1_120_gc_bar = bool(last_1m.get('is_sma1_120_gc', False)) or bool(
                    not np.isnan(prev_m1_s1)
                    and not np.isnan(prev_m1_s120)
                    and prev_m1_s120 > 0
                    and prev_m1_s1 <= prev_m1_s120
                    and is_m1_sma1_120_bull
                )
                bars_since_m1_1_120_gc = float(last_1m.get('bars_since_sma1_120_gc', np.nan))
                if np.isnan(bars_since_m1_1_120_gc) and is_m1_sma1_120_gc_bar:
                    bars_since_m1_1_120_gc = 0.0
                if 'is_sma1_120_gc' in df_2m_calc.columns and is_m1_sma1_120_bull:
                    _gc1_mask = df_2m_calc['is_sma1_120_gc'].fillna(False).to_numpy(dtype=bool)
                    _gc1_idxs = np.where(_gc1_mask)[0]
                    if len(_gc1_idxs) > 0:
                        _gc1_pos = int(_gc1_idxs[-1])
                        _gc1_row = df_2m_calc.iloc[_gc1_pos]
                        m1_gc_1_120_bar_key = str(_gc1_row.get('datetime', '') or df_2m_calc.index[_gc1_pos])
                if not m1_gc_1_120_bar_key and is_m1_sma1_120_bull and not np.isnan(bars_since_m1_1_120_gc):
                    _gc1_pos = len(df_2m_calc) - 1 - int(round(bars_since_m1_1_120_gc))
                    if 0 <= _gc1_pos < len(df_2m_calc):
                        _gc1_row = df_2m_calc.iloc[_gc1_pos]
                        m1_gc_1_120_bar_key = str(_gc1_row.get('datetime', '') or df_2m_calc.index[_gc1_pos])
                is_m1_sma5_120_bull = bool(
                    not np.isnan(m1_s5) and not np.isnan(m1_s120) and m1_s120 > 0 and m1_s5 > m1_s120
                )
                is_m1_sma5_120_gc_bar = bool(last_1m.get('is_sma5_120_gc', False)) or bool(
                    not np.isnan(prev_m1_s5)
                    and not np.isnan(prev_m1_s120)
                    and prev_m1_s120 > 0
                    and prev_m1_s5 <= prev_m1_s120
                    and is_m1_sma5_120_bull
                )
                is_m1_sma40_120_bull = bool(
                    not np.isnan(m1_s40) and not np.isnan(m1_s120) and m1_s120 > 0 and m1_s40 > m1_s120
                )
                is_m1_sma40_120_dc_bar = bool(last_1m.get('is_sma40_120_dc', False)) or bool(
                    not np.isnan(prev_m1_s40)
                    and not np.isnan(prev_m1_s120)
                    and prev_m1_s120 > 0
                    and prev_m1_s40 >= prev_m1_s120
                    and not np.isnan(m1_s40)
                    and not np.isnan(m1_s120)
                    and m1_s120 > 0
                    and m1_s40 < m1_s120
                )
                is_m1_sma40_120_dead = bool(
                    is_m1_sma40_120_dc_bar
                    or (not np.isnan(m1_s40) and not np.isnan(m1_s120) and m1_s120 > 0 and m1_s40 < m1_s120)
                )
                last_1m_open = float(last_1m.get('open', tick_close))
                last_1m_high = float(last_1m.get('high', tick_close))
                prev_1m_low = float(prev_1m.get('low', tick_close))
                raw_atr_pct = float(last_1m.get('atr14_pct', np.nan))
                if not np.isnan(raw_atr_pct) and raw_atr_pct > 0:
                    atr1m_pct = raw_atr_pct
                else:
                    try:
                        tail_df = df_2m_calc.tail(14)
                        rng_pct = ((tail_df['high'].astype(float) - tail_df['low'].astype(float)).abs() / tail_df['close'].astype(float).clip(lower=1.0)) * 100.0
                        atr1m_pct = float(rng_pct.mean()) if not rng_pct.empty else 0.5
                    except Exception:
                        atr1m_pct = 0.5

        is_1m_entry_assist_ok = True if not has_2m_wave else bool(
            is_m1_tema5_20_bull
            or (
                is_m1_tema5_rising
                and not np.isnan(m1_t5)
                and not np.isnan(m1_t20)
                and m1_t20 > 0
                and m1_t5 >= m1_t20 * 0.9985
            )
        )

        df_120t = df_120t_explicit
        if df_120t is None:
            df_120t = kwargs.get('df_3m', None)
        if df_120t is None:
            df_120t = kwargs.get('df_10m', None)
        is_condition_pick = bool(kwargs.get('is_condition_pick', False))
        day_alpha = float(kwargs.get('day_alpha', 0.0) or 0.0)
        is_replacement_mode = bool(kwargs.get('is_replacement_mode', False))
        allow_new_buys = bool(kwargs.get('allow_new_buys', True))

        day_ret_kw = kwargs.get('day_ret_pct', None)
        if day_ret_kw is not None:
            day_ret_pct = float(day_ret_kw)
        elif pred1 > 0:
            day_ret_pct = ((tick_close - pred1) / pred1) * 100.0
        else:
            day_ret_pct = 0.0

        daily_3_5_kw = kwargs.get('is_daily_3_5_eligible', None)
        if daily_3_5_kw is not None:
            is_daily_3_5_ok = bool(daily_3_5_kw)
            daily_3_5_label = str(kwargs.get('daily_3_5_label', '일봉 3-5 충족'))
        else:
            is_daily_3_5_ok, daily_3_5_label = check_daily_ma3_5_eligible(df_daily, tick_close)

        has_120t_wave = False
        df_120t_calc = None
        gate_120t = np.nan
        gate_high_120t = np.nan
        gijun_120t = np.nan
        is_gate_up_120t = False
        recent_gate_cross_up_120t = False
        is_yellow_cloud_120t = False
        recent_tema60_120_gc = False
        tema60_120_gc_price = np.nan
        recent_sma40_60_gc = False
        is_sma40_60_bull_120t = False
        sma40_60_gc_price = np.nan
        upper_shadow_ratio_120t = 0.0
        t5 = np.nan
        t15 = np.nan
        t20 = np.nan
        t30 = np.nan
        t60 = 0.0
        t120 = 0.0
        t240 = 0.0
        s5 = np.nan
        s40 = np.nan
        s60 = np.nan
        is_sma40_lt_60 = False
        is_sma40_60_bull = False
        is_sma40_60_dc_bar = False
        is_sma60_rising = False
        is_sma5_40_bull = False
        is_sma5_40_gc_bar = False
        is_sma5_40_dc_bar = False
        bars_since_5_40_gc = np.nan
        sma5_40_gc_price = np.nan
        is_sma5_60_bull = False
        is_sma5_60_gc_bar = False
        is_sma5_60_dc_bar = False
        is_sma5_60_dead = False
        bars_since_5_60_gc = np.nan
        sma5_60_gc_price = np.nan
        wma_gate_120t = np.nan
        wma_gate_high_120t = np.nan
        tri_gate_ceiling_120t = np.nan
        tri_gate_floor_120t = np.nan
        settled_gijun_120t = np.nan
        settled_gate_120t = np.nan
        settled_tri_ceiling_120t = np.nan
        settled_tri_floor_120t = np.nan
        is_wma5_20_bull = False
        is_wma5_20_dead = False
        is_tema5_20_dead = False
        last_120t_high = tick_close
        last_120t_open = tick_close
        is_tema60_120_dead = False
        is_tema60_120_gc_bar = False
        is_tema60_120_dc_bar = False
        bars_since_gc = np.nan
        is_tema60_240_bull = False
        is_tema60_240_gc_bar = False
        bars_since_60_240_gc = np.nan
        is_tema60_rising = False
        is_tema15_30_bull = False
        is_tema15_30_gc_bar = False
        is_tema15_30_dc_bar = False
        is_tema15_30_dead = False
        is_tema30_60_bull = False
        is_tema30_60_dc_bar = False
        is_tema30_60_dead = False
        is_tema_aligned_15_30_60_120 = False
        is_tema15_120_dc_bar = False
        is_tema15_120_dead = False
        is_tema15_rising = False
        bars_since_15_30_gc = np.nan
        tema15_30_gc_price = np.nan

        if df_120t is not None and not df_120t.empty and len(df_120t) >= 40 and 'close' in df_120t:
            df_120t_calc = calculate_120t_tema_indicators(df_120t, current_price=tick_close)
            if not df_120t_calc.empty:
                has_120t_wave = True
                last_120t = df_120t_calc.iloc[-1]
                gate_120t = float(last_120t.get('theme_gate', np.nan))
                gate_high_120t = float(last_120t.get('theme_gate_high', np.nan))
                gijun_120t = float(last_120t.get('theme_gijun', np.nan))
                is_gate_up_120t = bool(last_120t.get('gate_up_turnaround', False))
                recent_gate_cross_up_120t = bool(df_120t_calc['gate_cross_up'].tail(5).any()) if 'gate_cross_up' in df_120t_calc else False
                is_yellow_cloud_120t = bool(last_120t.get('is_yellow_cloud', False))
                t5 = float(last_120t.get('tema5', np.nan))
                t15 = float(last_120t.get('tema15', np.nan))
                t20 = float(last_120t.get('tema20', np.nan))
                t30 = float(last_120t.get('tema30', np.nan))
                t60 = float(last_120t.get('tema60', np.nan))
                t120 = float(last_120t.get('tema120', np.nan))
                t240 = float(last_120t.get('tema240', np.nan))
                s5 = float(last_120t.get('sma5', np.nan))
                s40 = float(last_120t.get('sma40', np.nan))
                s60 = float(last_120t.get('sma60', np.nan))
                is_sma40_lt_60 = bool(
                    not np.isnan(s40) and not np.isnan(s60) and s60 > 0 and s40 < s60
                )
                is_sma5_40_gc_bar = bool(last_120t.get('is_sma5_40_gc', False))
                is_sma5_40_dc_bar = bool(last_120t.get('is_sma5_40_dc', False))
                is_sma5_40_bull = bool(
                    not np.isnan(s5) and not np.isnan(s40) and s40 > 0 and s5 > s40
                )
                bars_since_5_40_gc = float(last_120t.get('bars_since_sma5_40_gc', np.nan))
                sma5_40_gc_price = float(last_120t.get('sma5_40_gc_price', np.nan))
                is_sma5_60_gc_bar = bool(last_120t.get('is_sma5_60_gc', False))
                is_sma5_60_dc_bar = bool(last_120t.get('is_sma5_60_dc', False))
                is_sma5_60_bull = bool(
                    not np.isnan(s5) and not np.isnan(s60) and s60 > 0 and s5 > s60
                )
                is_sma5_60_dead = bool(
                    is_sma5_60_dc_bar
                    or (not np.isnan(s5) and not np.isnan(s60) and s60 > 0 and s5 < s60)
                )
                bars_since_5_60_gc = float(last_120t.get('bars_since_sma5_60_gc', np.nan))
                sma5_60_gc_price = float(last_120t.get('sma5_60_gc_price', np.nan))
                is_sma40_60_bull = bool(last_120t.get('is_sma40_60_bull', False))
                is_sma40_60_dc_bar = bool(last_120t.get('is_sma40_60_dc', False))
                is_sma60_rising = bool(last_120t.get('is_sma60_rising', False))
                wma_gate_120t = float(last_120t.get('wma_gate', np.nan))
                wma_gate_high_120t = float(last_120t.get('wma_gate_high', np.nan))
                tri_gate_ceiling_120t = float(last_120t.get('tri_gate_ceiling', np.nan))
                tri_gate_floor_120t = float(last_120t.get('tri_gate_floor', np.nan))
                is_wma5_20_bull = bool(last_120t.get('is_wma5_20_bull', False))
                is_wma5_20_dead = bool(last_120t.get('is_wma5_20_dc', False))
                is_tema5_20_dead = bool(last_120t.get('is_tema_dead_5_20', False))
                last_120t_high = float(last_120t.get('high', tick_close))
                last_120t_open = float(last_120t.get('open', tick_close))

                # 120틱 미완성 봉 떨림(Flicker) 방지: 레벨 확정은 직전 완성봉(-2) 우선 참조
                # 단, 직전봉에 WMA 5-20 GC가 먼저 완료된 뒤 현재봉(-1)에서 TEMA 5-20 GC(gate_cross_up)가 발생한 경우
                # 이전 고점 파동의 구버전 theme_gate 대신 현재 바닥 파동의 신규 theme_gate / 3관문 천장을 즉시 반영
                ref_bar_120t = df_120t_calc.iloc[-2] if len(df_120t_calc) >= 2 else last_120t
                is_cur_120t_gate_cross = bool(last_120t.get('gate_cross_up', False))
                is_cur_120t_wma_cross = bool(last_120t.get('wma_cross_up', False))
                _sg = float(ref_bar_120t.get('theme_gijun', np.nan))
                settled_gijun_120t = _sg if (not np.isnan(_sg) and _sg > 0) else gijun_120t
                _sgate = float(ref_bar_120t.get('theme_gate', np.nan))
                settled_gate_120t = (
                    gate_120t
                    if (is_cur_120t_gate_cross and not np.isnan(gate_120t) and gate_120t > 0)
                    else (_sgate if (not np.isnan(_sgate) and _sgate > 0) else gate_120t)
                )
                _stc = float(ref_bar_120t.get('tri_gate_ceiling', np.nan))
                settled_tri_ceiling_120t = (
                    tri_gate_ceiling_120t
                    if (is_cur_120t_gate_cross and not is_cur_120t_wma_cross and not np.isnan(tri_gate_ceiling_120t) and tri_gate_ceiling_120t > 0)
                    else (_stc if (not np.isnan(_stc) and _stc > 0) else tri_gate_ceiling_120t)
                )
                _stf = float(ref_bar_120t.get('tri_gate_floor', np.nan))
                settled_tri_floor_120t = (
                    tri_gate_floor_120t
                    if (is_cur_120t_gate_cross and not is_cur_120t_wma_cross and not np.isnan(tri_gate_floor_120t) and tri_gate_floor_120t > 0)
                    else (_stf if (not np.isnan(_stf) and _stf > 0) else tri_gate_floor_120t)
                )
                is_tema60_120_gc_bar = bool(last_120t.get('is_tema60_120_gc', False))
                is_tema60_120_dc_bar = bool(last_120t.get('is_tema60_120_dc', False))
                is_tema60_120_dead = bool(
                    is_tema60_120_dc_bar
                    or (not np.isnan(t60) and not np.isnan(t120) and t120 > 0 and t60 < t120)
                )
                bars_since_gc = float(last_120t.get('bars_since_tema60_120_gc', np.nan))
                is_tema60_240_gc_bar = bool(last_120t.get('is_tema60_240_gc', False))
                is_tema60_240_bull = bool(
                    last_120t.get('is_tema60_240_bull', False)
                    or (not np.isnan(t60) and not np.isnan(t240) and t240 > 0 and t60 > t240)
                )
                bars_since_60_240_gc = float(last_120t.get('bars_since_tema60_240_gc', np.nan))
                is_tema60_rising = bool(last_120t.get('is_tema60_rising', False))
                is_tema15_30_bull = bool(last_120t.get('is_tema15_30_bull', False))
                is_tema15_30_gc_bar = bool(last_120t.get('is_tema15_30_gc', False))
                is_tema15_30_dc_bar = bool(last_120t.get('is_tema15_30_dc', False))
                is_tema15_rising = bool(last_120t.get('is_tema15_rising', False))
                bars_since_15_30_gc = float(last_120t.get('bars_since_tema15_30_gc', np.nan))
                tema15_30_gc_price = float(last_120t.get('tema15_30_gc_price', np.nan))
                is_tema15_30_dead = bool(
                    is_tema15_30_dc_bar
                    or (not np.isnan(t15) and not np.isnan(t30) and t30 > 0 and t15 < t30)
                )
                is_tema30_60_bull = bool(
                    last_120t.get('is_tema30_60_bull', False)
                    or (not np.isnan(t30) and not np.isnan(t60) and t60 > 0 and t30 > t60)
                )
                is_tema30_60_dc_bar = bool(last_120t.get('is_tema30_60_dc', False))
                is_tema30_60_dead = bool(
                    is_tema30_60_dc_bar
                    or (not np.isnan(t30) and not np.isnan(t60) and t60 > 0 and t30 < t60)
                )
                is_tema_aligned_15_30_60_120 = bool(
                    not np.isnan(t15) and not np.isnan(t30) and not np.isnan(t60) and not np.isnan(t120)
                    and t120 > 0 and (t15 > t30 > t60 > t120)
                )
                is_tema15_120_dc_bar = bool(last_120t.get('is_tema15_120_dc', False))
                is_tema15_120_dead = bool(
                    is_tema15_120_dc_bar
                    or (not np.isnan(t15) and not np.isnan(t120) and t120 > 0 and t15 < t120)
                )

                recent_tema60_120_gc = bool(df_120t_calc['is_tema60_120_gc'].tail(8).any()) if 'is_tema60_120_gc' in df_120t_calc else False
                tema60_120_gc_price = float(last_120t.get('tema60_120_gc_price', np.nan))

                is_sma40_60_bull_120t = bool(last_120t.get('is_sma40_60_bull', False))
                recent_sma40_60_gc = bool(df_120t_calc['is_sma40_60_gc'].tail(5).any()) if 'is_sma40_60_gc' in df_120t_calc else False
                sma40_60_gc_price = float(last_120t.get('sma40_60_gc_price', np.nan))

                h_120 = float(last_120t.get('high', tick_close))
                l_120 = float(last_120t.get('low', tick_close))
                o_120 = float(last_120t.get('open', tick_close))
                rng_120 = max(h_120 - l_120, 1.0)
                upper_shadow_ratio_120t = max(h_120 - max(o_120, tick_close), 0.0) / rng_120

        # 유효 관문선(노란선) · 관문고가선(검정점선) · 기준선(분홍선) · 3관문 결정 (120틱 완성봉 레벨 우선)
        active_gate = (
            settled_gate_120t
            if (has_120t_wave and not np.isnan(settled_gate_120t) and settled_gate_120t > 0)
            else (gate_120t if (has_120t_wave and not np.isnan(gate_120t) and gate_120t > 0) else gate_line)
        )
        active_gate_high = gate_high_120t if (has_120t_wave and not np.isnan(gate_high_120t) and gate_high_120t > 0) else gate_high
        active_gijun = (
            settled_gijun_120t
            if (has_120t_wave and not np.isnan(settled_gijun_120t) and settled_gijun_120t > 0)
            else (gijun_120t if (has_120t_wave and not np.isnan(gijun_120t) and gijun_120t > 0) else gijun_line)
        )
        active_tri_ceiling = (
            settled_tri_ceiling_120t
            if (has_120t_wave and not np.isnan(settled_tri_ceiling_120t) and settled_tri_ceiling_120t > 0)
            else tri_gate_ceiling_120t
        )
        active_tri_floor = (
            settled_tri_floor_120t
            if (has_120t_wave and not np.isnan(settled_tri_floor_120t) and settled_tri_floor_120t > 0)
            else tri_gate_floor_120t
        )

        # 무규제 원칙: 과거 TERMINATED 상태가 남아 있어도 즉시 PROFIT_TAKEN으로 복원하여 반복 매매 허용
        if self.position.state == StrategyState.TERMINATED:
            self.position.state = StrategyState.PROFIT_TAKEN

        if tick_close > self.position.session_high_price:
            self.position.session_high_price = tick_close
        if self.position.state in (StrategyState.FIRST_BUY_DONE, StrategyState.FULL_POSITION, StrategyState.REENTRY_HOLDING):
            if tick_close > self.position.wave_high_price:
                self.position.wave_high_price = tick_close
            if last_120t_high > self.position.wave_high_price:
                self.position.wave_high_price = last_120t_high
            if has_2m_wave and last_1m_high > self.position.wave_high_price:
                self.position.wave_high_price = last_1m_high

        enable_core_swing_split = bool(kwargs.get('enable_core_swing_split', True))

        def _sync_wave_targets(cur_p: float, hi_p: float):
            """보유 중 3관문 돌파, 기준선 추적, 및 상향 래칫 기반 바로 이전 테마급등관문선 스탑로스 갱신"""
            if not np.isnan(active_tri_ceiling) and active_tri_ceiling > 0:
                if cur_p >= active_tri_ceiling * 1.001:
                    self.position.tri_gate_cleared = True

            # 🛡️ [2번 트레일링 스탑로스]: 테마급등관문선(theme_gate)이 진입 이후 +0.3%↑ 상향 계단 갱신될 때만
            # 직전 테마급등관문선을 트레일링 스탑으로 끌어올림 (하락 중 낮아지는 관문선으로 역주행 절대 금지)
            if not np.isnan(active_gate) and active_gate > 0:
                cur_g = float(active_gate)
                if self.position.highest_theme_gate <= 0:
                    self.position.highest_theme_gate = cur_g
                elif cur_g >= self.position.highest_theme_gate * 1.003:
                    self.position.ratchet_prev_theme_gate = self.position.highest_theme_gate
                    self.position.highest_theme_gate = cur_g

            if not np.isnan(active_gijun) and active_gijun > 0:
                ref_floor = self.position.support_gijun_price if self.position.support_gijun_price > 0 else self.position.avg_price
                if self.position.target_gijun_price <= 0:
                    if ref_floor > 0 and active_gijun > ref_floor * 1.003:
                        self.position.target_gijun_price = active_gijun
                        self.position.touched_target_gijun = (max(cur_p, hi_p) >= active_gijun * 0.995)
                else:
                    if max(cur_p, hi_p) >= self.position.target_gijun_price * 0.995:
                        self.position.touched_target_gijun = True
                    if cur_p >= self.position.target_gijun_price * 1.002:
                        self.position.support_gijun_price = self.position.target_gijun_price
                        self.position.cleared_gijun_price = self.position.target_gijun_price
                        self.position.first_gijun_cleared = True
                        self.position.gijun_cleared_count += 1
                        self.position.touched_target_gijun = False
                        if active_gijun > self.position.support_gijun_price * 1.003:
                            self.position.target_gijun_price = active_gijun
                        else:
                            self.position.target_gijun_price = 0.0

        strength_metrics = kwargs.get('strength_metrics', None)
        is_opening_3m = bool(kwargs.get('is_opening_3m', False))
        fut_regime = str(kwargs.get('fut_regime', 'NORMAL_BULL') or 'NORMAL_BULL').upper()
        overnight_regime = str(kwargs.get('overnight_regime', fut_regime) or fut_regime).upper()

        open_5m = float(kwargs.get('open_5m', 0.0) or 0.0)
        low_5m = float(kwargs.get('low_5m', 0.0) or 0.0)
        day_open_val = float(kwargs.get('day_open', 0.0) or open_price or 0.0)
        ref_low_fallback = low_5m if low_5m > 0 else (open_5m if open_5m > 0 else day_open_val)
        ref_open_fallback = day_open_val if day_open_val > 0 else (open_5m if open_5m > 0 else tick_close)

        if "CRASH_LOCK" in (fut_regime, overnight_regime):
            effective_open_regime = "CRASH_LOCK"
        elif "CAUTION_DEFENSE" in (fut_regime, overnight_regime):
            effective_open_regime = "CAUTION_DEFENSE"
        elif "STRONG_BULL" in (fut_regime, overnight_regime):
            effective_open_regime = "STRONG_BULL"
        else:
            effective_open_regime = "NORMAL_BULL"

        def _is_1m_tema20_120_buy_ready() -> tuple[bool, str, str]:
            """
            1분봉 TEMA 20-120 골든크로스 1차(50%) 매수 판정:
              1) 1분봉 TEMA 20 > TEMA 120 상향 돌파 (is_tema20_120_bull)
              2) 최소 이격 버퍼 +0.02% 확보 (수평 맞닿음 노이즈 차단)
              3) 현재가 >= TEMA 120 지지 확인
              4) 신선한 골든크로스 (당봉 GC 또는 GC 후 0~2봉 이내)만 진입
              5) 동일 20-120 골든크로스 파동 중복 재진입 방지 (last_entry_gc_key)
            """
            if not has_2m_wave:
                return False, "", ""
            if np.isnan(m1_t20) or np.isnan(m1_t120) or m1_t120 <= 0:
                return False, "", ""
            if not is_m1_tema20_120_bull or is_m1_tema20_120_dead:
                return False, "", ""
            if ((m1_t20 - m1_t120) / m1_t120) < 0.0002:
                return False, "", ""
            if tick_close < m1_t120:
                return False, "", ""

            is_fresh_gc = bool(
                is_m1_tema20_120_gc_bar
                or (not np.isnan(bars_since_m1_20_120_gc) and 0 <= bars_since_m1_20_120_gc <= 2)
            )
            if not is_fresh_gc:
                return False, "", ""

            dedup_key = m1_gc_20_120_bar_key or m2_cur_bar_key
            if dedup_key and dedup_key == getattr(self.position, 'last_entry_gc_key', ''):
                return False, "", ""

            return True, "", "1M_TEMA20_120_GC"

        def _build_buy1_order(
            qual_prefix: str = "",
            is_reentry_wave: bool = False,
            entry_mode_val: str = "1M_TEMA20_120_GC",
            cross_type_val: str = "1M_TEMA20_120_GC",
            bar_dedup_key: str = "",
        ) -> Optional[TradeOrder]:
            """1분봉 TEMA 20-120 골든크로스 1차 50% 매수 주문 생성"""
            buy_price = tick_close
            if getattr(self, 'fixed_qty', 0) > 0:
                qty = max(1, self.fixed_qty // 2) if self.fixed_qty >= 2 else self.fixed_qty
                cost = qty * buy_price
            else:
                budget = self.cash * 0.50
                qty = int(budget // buy_price)
                cost = qty * buy_price
            if qty <= 0:
                return None

            self.cash = max(0.0, self.cash - cost)
            self.position.total_qty = qty
            self.position.avg_price = buy_price
            self.position.first_buy_price = buy_price
            self.position.first_buy_qty = qty
            self.position.second_buy_price = 0.0
            self.position.second_buy_qty = 0
            self.position.second_buy_time = 0.0
            self.position.entry_time = time.time()
            self.position.max_profit_pct = 0.0
            self.position.bep_locked = False
            if is_reentry_wave:
                self.position.wave_no += 1
            self.position.wave_high_price = max(buy_price, last_1m_high)
            if self.position.wave_high_price > self.position.session_high_price:
                self.position.session_high_price = self.position.wave_high_price
            self.position.state = StrategyState.FIRST_BUY_DONE
            self.position.entry_mode = entry_mode_val
            self.position.first_cross_type = cross_type_val
            self.position.first_cross_price = buy_price
            self.position.entry_gate_high = float(active_1m_gate_high) if not np.isnan(active_1m_gate_high) else 0.0
            self.position.entry_bar_key = m2_cur_bar_key
            self.position.tema60_bull_armed = bool(is_m1_tema60_120_bull)
            self.position.tema60_120_armed = bool(is_m1_tema60_120_bull)
            self.position.m1_tema5_20_armed = bool(is_m1_tema5_20_bull)
            self.position.m1_tema5_60_armed = bool(
                not np.isnan(m1_t5) and not np.isnan(m1_t60) and m1_t60 > 0 and m1_t5 >= m1_t60
            )
            self.position.m1_tema20_120_armed = bool(is_m1_tema20_120_bull)
            self.position.m1_sma40_120_armed = bool(is_m1_sma40_120_bull)
            self.position.seryek_cleared = bool(
                not np.isnan(active_1m_seryek) and active_1m_seryek > 0 and buy_price >= active_1m_seryek * 1.0005
            )
            self.position.seryek_clear_price = float(active_1m_seryek) if self.position.seryek_cleared else 0.0
            self.position.entry_gijun_price = (
                float(active_1m_gijun) if (not np.isnan(active_1m_gijun) and active_1m_gijun > 0) else 0.0
            )
            self.position.entry_seryek_price = (
                float(active_1m_seryek) if (not np.isnan(active_1m_seryek) and active_1m_seryek > 0) else 0.0
            )
            self.position.gs_inflection_seen = False
            self.position.t60_above_gs_armed = False
            self.position.partial_tp_done = False
            self.position.first_gijun_cleared = False
            self.position.touched_target_gijun = False
            self.position.target_gijun_price = (
                float(active_1m_gijun) if (not np.isnan(active_1m_gijun) and active_1m_gijun > 0) else 0.0
            )
            self.position.rsi_buy2_done = bool(getattr(self, 'fixed_qty', 0) == 1)
            self.position.t5_60_dc_streak = 0
            self.position.t20_120_dc_streak = 0
            self.position.s40_120_dc_streak = 0
            self.position.t60_gs_dc_streak = 0
            self.position.atr_1m_pct = float(atr1m_pct)
            self.position.rsi_peak_in_pos = float(rsi14_1m) if not np.isnan(rsi14_1m) else 0.0
            self.position.last_entry_gc_key = (
                bar_dedup_key
                or (m1_gc_1_120_bar_key if entry_mode_val == "1M_SMA120_CROSS" else m1_gc_20_120_bar_key)
                or m2_cur_bar_key
            )
            self.position.low_5m = ref_low_fallback if ref_low_fallback > 0 else buy_price * 0.992
            self.position.open_5m = ref_open_fallback if ref_open_fallback > 0 else buy_price

            cond_tag = "🔔[실시간조건검색] " if is_condition_pick else ""
            wave_lbl = f"{self.position.wave_no}파 반복매수" if is_reentry_wave else "1파 매수"
            rsi_txt = f"{rsi14_1m:.1f}" if not np.isnan(rsi14_1m) else "N/A"
            if entry_mode_val == "1M_SMA120_CROSS":
                _gate_ceil = self._select_valid_level(active_1m_gate, active_1m_gate_high, pick_max=True)
                _t60_note = (
                    f" · T60({m1_t60:,.0f})>관문·고가({_gate_ceil:,.0f})"
                    if (not np.isnan(_gate_ceil) and _gate_ceil > 0 and not np.isnan(m1_t60))
                    else ""
                )
                trigger_str = (
                    f"⚡ [1분봉 {wave_lbl}·1차 50% 매수] "
                    f"SMA120({m1_s120:,.0f})<60({m1_s60:,.0f})·40({m1_s40:,.0f}) & 1({tick_close:,.0f}원)>120 돌파{_t60_note} "
                    f"➔ 가격 {buy_price:,.0f}원 {qty}주 (RSI14:{rsi_txt})"
                )
            else:
                trigger_str = (
                    f"⚡ [1분봉 {wave_lbl}·1차 50% 매수] "
                    f"TEMA20({m1_t20:,.0f}원) > TEMA120({m1_t120:,.0f}원) 골든크로스 돌파 "
                    f"➔ 가격 {buy_price:,.0f}원 {qty}주 (RSI14:{rsi_txt})"
                )
            order = TradeOrder(
                timestamp=timestamp,
                action="BUY_1",
                price=buy_price,
                qty=qty,
                amount=cost,
                reason=f"{cond_tag}{qual_prefix}{trigger_str}",
                stage="FIRST_BUY_DONE"
            )
            self.trade_history.append(order)
            return order

        # ─────────────────────────────────────────────────────────────
        # 1. IDLE / PROFIT_TAKEN / STOPPED_OUT 상태:
        #    1분봉 SMA 120<60 & 120<40 상태에서 1(현재가)>SMA120 + 보조(TEMA60 > 관문선·고가선) 시 1차 50% 매수
        # ─────────────────────────────────────────────────────────────
        if self.position.state in (StrategyState.IDLE, StrategyState.PROFIT_TAKEN, StrategyState.STOPPED_OUT):
            if not allow_new_buys or not has_2m_wave:
                return None

            # 매도 직후 주문 정산 안정화 최소 간격(5초)만 유지
            if self.last_sell_time > 0 and (time.time() - self.last_sell_time < 5.0):
                return None

            is_repeat = (
                self.position.state in (StrategyState.PROFIT_TAKEN, StrategyState.STOPPED_OUT)
                or self.position.trade_count_today > 0
            )
            b1_ok, b1_prefix, b1_type = self._is_1m_sma120_buy1_ready(
                tick_close=tick_close,
                m1_s120=m1_s120,
                is_m1_sma120_lt_40_60=is_m1_sma120_lt_40_60,
                is_m1_sma1_120_bull=is_m1_sma1_120_bull,
                is_m1_sma1_120_gc_bar=is_m1_sma1_120_gc_bar,
                bars_since_m1_1_120_gc=bars_since_m1_1_120_gc,
                m1_gc_1_120_bar_key=m1_gc_1_120_bar_key,
                m2_cur_bar_key=m2_cur_bar_key,
                rsi14_1m=rsi14_1m,
                m1_t60=m1_t60,
                prev_m1_t60=prev_m1_t60,
                active_gate=active_1m_gate,
                active_gate_high=active_1m_gate_high,
                prev_gate=settled_gate_1m,
                prev_gate_high=prev_gate_high_1m,
            )
            if b1_ok:
                return _build_buy1_order(
                    qual_prefix=b1_prefix,
                    is_reentry_wave=is_repeat,
                    entry_mode_val="1M_SMA120_CROSS",
                    cross_type_val=b1_type,
                    bar_dedup_key=m1_gc_1_120_bar_key or m2_cur_bar_key,
                )
            return None

        # ─────────────────────────────────────────────────────────────
        # 2. 보유 중 상태 (FIRST_BUY_DONE / FULL_POSITION / REENTRY_HOLDING):
        #    - 일원화 전량 매도: 1분봉 TEMA 20-120 데드크로스(TEMA20 < TEMA120) 시 즉시 전량 매도
        #    - FIRST_BUY_DONE 상태에서 TEMA20>120 지속 & +0.8% & RSI[45,68) 시: 잔여 50% 2차 매수 (BUY_2)
        # ─────────────────────────────────────────────────────────────
        elif self.position.state in (StrategyState.FIRST_BUY_DONE, StrategyState.FULL_POSITION, StrategyState.REENTRY_HOLDING):
            bot_entry_price = self.position.avg_price if self.position.avg_price > 0 else self.position.first_buy_price
            profit_rate = ((tick_close - bot_entry_price) / bot_entry_price) * 100.0 if bot_entry_price > 0 else 0.0
            if profit_rate > self.position.max_profit_pct:
                self.position.max_profit_pct = profit_rate
            if tick_close > self.position.wave_high_price:
                self.position.wave_high_price = tick_close
            if tick_close > self.position.session_high_price:
                self.position.session_high_price = tick_close
            if self.position.max_profit_pct >= 1.20:
                self.position.bep_locked = True
            self.position.atr_1m_pct = float(atr1m_pct)
            if has_2m_wave and not np.isnan(rsi14_1m) and rsi14_1m > self.position.rsi_peak_in_pos:
                self.position.rsi_peak_in_pos = float(rsi14_1m)
            holding_sec = (time.time() - self.position.entry_time) if self.position.entry_time > 0 else 999.0

            if has_2m_wave:
                if not np.isnan(m1_t60) and not np.isnan(m1_t120) and m1_t120 > 0 and m1_t60 >= m1_t120:
                    self.position.tema60_120_armed = True
                if not np.isnan(m1_t5) and not np.isnan(m1_t20) and m1_t20 > 0 and m1_t5 >= m1_t20:
                    self.position.m1_tema5_20_armed = True
                if not np.isnan(m1_t5) and not np.isnan(m1_t60) and m1_t60 > 0 and m1_t5 >= m1_t60:
                    self.position.m1_tema5_60_armed = True
                if not np.isnan(m1_t20) and not np.isnan(m1_t120) and m1_t120 > 0 and m1_t20 >= m1_t120:
                    self.position.m1_tema20_120_armed = True
                if is_m1_sma40_120_bull:
                    self.position.m1_sma40_120_armed = True
                if not self.position.seryek_cleared and not np.isnan(active_1m_seryek) and active_1m_seryek > 0:
                    crossed_seryek = bool(
                        not np.isnan(prev_1m_close)
                        and not np.isnan(prev_seryek_1m)
                        and prev_seryek_1m > 0
                        and prev_1m_close <= prev_seryek_1m
                        and tick_close > active_1m_seryek
                    )
                    if crossed_seryek or tick_close >= active_1m_seryek * 1.0005 or last_1m_high >= active_1m_seryek * 1.001:
                        self.position.seryek_cleared = True
                        self.position.seryek_clear_price = float(active_1m_seryek)
                if (
                    self.position.seryek_cleared
                    and not self.position.partial_tp_done
                    and not np.isnan(active_1m_gijun)
                    and active_1m_gijun > 0
                ):
                    self.position.target_gijun_price = float(active_1m_gijun)
                    peak_seen = max(tick_close, last_1m_high, self.position.wave_high_price)
                    if peak_seen >= active_1m_gijun * 0.995 and tick_close < active_1m_gijun:
                        self.position.touched_target_gijun = True

            exit_order = self._evaluate_exit(
                timestamp, tick_close, bot_entry_price, profit_rate, holding_sec, s5, s60, is_sma5_60_dead,
                active_tri_floor=active_tri_floor,
                m1_t5=m1_t5,
                m1_t20=m1_t20,
                m1_t60=m1_t60,
                m1_t120=m1_t120,
                m1_t240=m1_t240,
                m1_s40=m1_s40,
                m1_s60=m1_s60,
                m1_s120=m1_s120,
                prev_m1_t5=prev_m1_t5,
                prev_m1_t20=prev_m1_t20,
                prev_m1_t60=prev_m1_t60,
                prev_m1_t120=prev_m1_t120,
                prev_m1_s40=prev_m1_s40,
                prev_m1_s120=prev_m1_s120,
                atr_1m_pct=atr1m_pct,
                is_m1_tema5_20_dead=is_m1_tema5_20_dead,
                is_m1_tema5_20_dc_bar=is_m1_tema5_20_dc_bar,
                is_m1_tema5_60_dc_bar=is_m1_tema5_60_dc_bar,
                is_m1_tema5_60_dead=is_m1_tema5_60_dead,
                is_m1_tema20_120_dc_bar=is_m1_tema20_120_dc_bar,
                is_m1_tema20_120_dead=is_m1_tema20_120_dead,
                is_m1_tema60_120_dc_bar=is_m1_tema60_120_dc_bar,
                is_m1_tema60_120_dead=is_m1_tema60_120_dead,
                is_m1_sma40_120_dc_bar=is_m1_sma40_120_dc_bar,
                is_m1_sma40_120_dead=is_m1_sma40_120_dead,
                active_1m_seryek=active_1m_seryek,
                active_1m_gijun=active_1m_gijun,
                prev_1m_seryek=prev_seryek_1m,
                prev_1m_gijun=prev_gijun_1m,
                is_m1_gijun_peak_bar=is_m1_gijun_peak_bar,
                is_m1_seryek_cross_bar=is_m1_seryek_cross_bar,
                last_1m_open=last_1m_open,
                cur_bar_key=m2_cur_bar_key,
                has_2m_wave=has_2m_wave,
            )
            if exit_order is not None:
                return exit_order

            # 2차 50% 피라미딩 매수:
            #  - 1M_SMA120_CROSS: sma 120<60 & 120<40 상태 유지 + 1>=120 + sma5 > sma120 (+0.01% 이상) 돌파일 때
            #  - 레거시(TEMA20-120): TEMA20>120(+0.10%) & +0.8% & 45<=RSI<68
            if (
                self.position.state == StrategyState.FIRST_BUY_DONE
                and not self.position.rsi_buy2_done
                and allow_new_buys
                and has_2m_wave
            ):
                buy2_ready = False
                buy2_reason_body = ""
                if self.position.entry_mode == "1M_SMA120_CROSS":
                    has_s5_120_margin = bool(
                        not np.isnan(m1_s5)
                        and not np.isnan(m1_s120)
                        and m1_s120 > 0
                        and ((m1_s5 - m1_s120) / m1_s120) >= 0.0001
                    )
                    bar_or_price_advanced = bool(
                        (bool(m2_cur_bar_key) and m2_cur_bar_key != getattr(self.position, 'entry_bar_key', ''))
                        or tick_close >= self.position.first_buy_price * 1.003
                    )
                    rsi_safe_b2 = bool(np.isnan(rsi14_1m) or rsi14_1m < 80.0)
                    if (
                        is_m1_sma120_lt_40_60
                        and is_m1_sma5_120_bull
                        and has_s5_120_margin
                        and tick_close >= m1_s120
                        and not is_m1_sma40_120_dead
                        and rsi_safe_b2
                        and bar_or_price_advanced
                    ):
                        buy2_ready = True
                        buy2_reason_body = (
                            f"🔥 [1분봉 2차 50% 매수·5>120 골든돌파] "
                            f"SMA120({m1_s120:,.0f})<60({m1_s60:,.0f})·40({m1_s40:,.0f}) & SMA5({m1_s5:,.0f})>SMA120"
                        )
                else:
                    has_t20_t120_margin = bool(
                        not np.isnan(m1_t20)
                        and not np.isnan(m1_t120)
                        and m1_t120 > 0
                        and ((m1_t20 - m1_t120) / m1_t120) >= 0.0010
                    )
                    pullback_rebound_ok = bool(
                        (tick_close >= last_1m_open)
                        or (not np.isnan(prev_m1_t20) and m1_t20 >= prev_m1_t20)
                    )
                    bar_or_price_advanced = bool(
                        (bool(m2_cur_bar_key) and m2_cur_bar_key != getattr(self.position, 'entry_bar_key', ''))
                        or tick_close > self.position.first_buy_price * 1.008
                    )
                    if (
                        is_m1_tema20_120_bull
                        and has_t20_t120_margin
                        and day_alpha >= -2.0
                        and profit_rate >= 0.80
                        and not np.isnan(rsi14_1m)
                        and (45.0 <= rsi14_1m < 68.0)
                        and not is_m1_tema20_120_dc_bar
                        and not (self.position.m1_tema20_120_armed and is_m1_tema20_120_dead)
                        and pullback_rebound_ok
                        and bar_or_price_advanced
                    ):
                        buy2_ready = True
                        buy2_reason_body = (
                            f"🔥 [1분봉 2차 50% 매수·추세 재상승 피라미딩] "
                            f"TEMA20({m1_t20:,.0f})>TEMA120({m1_t120:,.0f}) · 수익({profit_rate:+.2f}%>=+0.8%) · RSI14({rsi14_1m:.1f}∈[45,68))"
                        )

                if buy2_ready:
                    buy_price = tick_close
                    if getattr(self, 'fixed_qty', 0) >= 2:
                        qty_2 = max(1, self.fixed_qty - self.position.first_buy_qty)
                    elif getattr(self, 'fixed_qty', 0) == 1:
                        qty_2 = 0
                    else:
                        qty_2 = int((self.cash * 0.98) // buy_price)

                    if qty_2 > 0:
                        cost_2 = qty_2 * buy_price
                        prev_tot = self.position.total_qty
                        prev_avg = self.position.avg_price if self.position.avg_price > 0 else self.position.first_buy_price
                        new_tot = prev_tot + qty_2
                        self.cash = max(0.0, self.cash - cost_2)
                        self.position.total_qty = new_tot
                        self.position.avg_price = (
                            ((prev_tot * prev_avg) + (qty_2 * buy_price)) / new_tot
                            if new_tot > 0 and prev_tot > 0 and prev_avg > 0
                            else buy_price
                        )
                        self.position.second_buy_price = buy_price
                        self.position.second_buy_qty = qty_2
                        self.position.second_buy_time = time.time()
                        self.position.rsi_buy2_done = True
                        self.position.state = StrategyState.FULL_POSITION

                        cond_tag = "🔔[실시간조건검색] " if is_condition_pick else ""
                        order2 = TradeOrder(
                            timestamp=timestamp,
                            action="BUY_2",
                            price=buy_price,
                            qty=qty_2,
                            amount=cost_2,
                            reason=f"{cond_tag}{buy2_reason_body} ➔ 가격 {buy_price:,.0f}원 {qty_2}주 추가 매수",
                            stage="FULL_POSITION",
                        )
                        self.trade_history.append(order2)
                        return order2

            return None

        return None

    def _is_1m_sma120_buy1_ready(
        self,
        tick_close: float,
        m1_s120: float,
        is_m1_sma120_lt_40_60: bool,
        is_m1_sma1_120_bull: bool,
        is_m1_sma1_120_gc_bar: bool,
        bars_since_m1_1_120_gc: float,
        m1_gc_1_120_bar_key: str,
        m2_cur_bar_key: str,
        rsi14_1m: float,
        m1_t60: float = np.nan,
        prev_m1_t60: float = np.nan,
        active_gate: float = np.nan,
        active_gate_high: float = np.nan,
        prev_gate: float = np.nan,
        prev_gate_high: float = np.nan,
    ) -> tuple[bool, str, str]:
        """1분봉 SMA 120<60 & 120<40 상태에서 1>120 + 바닥 보조(TEMA60 > 급등관문·고가돌파선) 판별."""
        if not is_m1_sma120_lt_40_60 or np.isnan(m1_s120) or m1_s120 <= 0:
            return False, "", ""
        if not is_m1_sma1_120_bull or tick_close <= m1_s120:
            return False, "", ""
        if ((tick_close - m1_s120) / m1_s120) < 0.0002:
            return False, "", ""
        if not np.isnan(rsi14_1m) and rsi14_1m >= 82.0:
            return False, "", ""

        gate_ceil = self._select_valid_level(active_gate, active_gate_high, pick_max=True)
        prev_gate_ceil = self._select_valid_level(prev_gate, prev_gate_high, pick_max=True)
        t60_gate_fresh_cross = False
        if not np.isnan(gate_ceil) and gate_ceil > 0:
            if np.isnan(m1_t60) or m1_t60 <= gate_ceil:
                return False, "", ""
            if not np.isnan(prev_m1_t60) and prev_m1_t60 > 0 and m1_t60 < prev_m1_t60:
                return False, "", ""
            if not np.isnan(prev_m1_t60) and not np.isnan(prev_gate_ceil) and prev_gate_ceil > 0:
                t60_gate_fresh_cross = bool(prev_m1_t60 <= prev_gate_ceil and m1_t60 > gate_ceil)

        is_fresh = bool(
            is_m1_sma1_120_gc_bar
            or (not np.isnan(bars_since_m1_1_120_gc) and 0.0 <= bars_since_m1_1_120_gc <= 2.0)
            or (
                t60_gate_fresh_cross
                and not np.isnan(bars_since_m1_1_120_gc)
                and 0.0 <= bars_since_m1_1_120_gc <= 10.0
            )
        )
        if not is_fresh:
            return False, "", ""
        cur_gc_key = m1_gc_1_120_bar_key or m2_cur_bar_key
        if (
            self.position.state in (StrategyState.PROFIT_TAKEN, StrategyState.STOPPED_OUT)
            and cur_gc_key
            and getattr(self.position, 'last_entry_gc_key', '') == cur_gc_key
        ):
            return False, "", ""
        return True, "", "1M_SMA120_1_GT_120"

    @staticmethod
    def _select_valid_level(val_a: float, val_b: float, pick_max: bool = False) -> float:
        """두 지표선 중 유효값(>0)의 최저(pick_max=False) 또는 최고(pick_max=True) 레벨 반환."""
        vals = [float(v) for v in (val_a, val_b) if not np.isnan(v) and float(v) > 0]
        if not vals:
            return np.nan
        return max(vals) if pick_max else min(vals)

    @staticmethod
    def _eval_hybrid_dead_cross(
        fast_val: float,
        slow_val: float,
        prev_fast: float,
        prev_slow: float,
        cur_streak: int,
        atr_1m_pct: float,
        armed: bool,
        is_cross_bar: bool = False,
        allow_closed_unarmed: bool = False,
        hyst_min: float = 0.0003,
        hyst_atr_mult: float = 0.0006,
    ) -> tuple[bool, int]:
        """하이브리드 데드크로스 판정(직전·현재 연속 완성봉 확정 또는 ATR 히스테리시스 2연속 이탈)."""
        is_below_now = bool(
            not np.isnan(fast_val) and not np.isnan(slow_val) and slow_val > 0 and fast_val < slow_val
        )
        new_streak = (cur_streak + 1) if is_below_now else 0
        if not is_below_now:
            return False, 0

        prev_dead = bool(
            not np.isnan(prev_fast) and not np.isnan(prev_slow) and prev_slow > 0 and prev_fast < prev_slow
        )
        confirmed_closed = bool(prev_dead and is_below_now)
        hyst_ratio = max(hyst_min, hyst_atr_mult * max(0.0, atr_1m_pct))
        deep_live = bool(fast_val <= slow_val * (1.0 - hyst_ratio))

        triggered = bool(
            (confirmed_closed and (armed or is_cross_bar or allow_closed_unarmed))
            or (deep_live and new_streak >= 2 and (armed or is_cross_bar))
        )
        return triggered, new_streak

    def _evaluate_exit(
        self,
        timestamp: Any,
        tick_close: float,
        entry_ref_price: float,
        profit_rate: float,
        holding_sec: float,
        s5: float,
        s60: float,
        is_sma5_60_dead: bool,
        **kwargs
    ) -> Optional[TradeOrder]:
        """
        1분봉 청산 평가 규칙:
          - 1M_SMA120_CROSS (하이브리드 익절 + 초기 -2% 여유):
            1) 매수 초기(기준선·세력선 변곡 전): 매수가 대비 -2.0% 여유 구간 유지 (-2.0% 이탈 시 전량 손절)
            2) 변곡 이후 상승 중 TEMA60 < min(기준선, 세력선) 데드크로스 시 보유 50% 1차 분할 익절
            3) 잔량(또는 미분할) 1분봉 SMA 40-120 데드크로스 시 전량 청산 (+ 비상 급락 -3.0% 방어)
          - 레거시(TEMA 20-120): 하드 손절(-1.5%) + BEP/트레일링 보존 + 하이브리드 TEMA 20-120 데드크로스
        """
        if not self.position.entry_mode or self.position.total_qty <= 0:
            return None

        has_2m_wave = bool(kwargs.get('has_2m_wave', kwargs.get('has_1m_wave', False)))
        m1_t5 = float(kwargs.get('m1_t5', np.nan))
        m1_t20 = float(kwargs.get('m1_t20', np.nan))
        m1_t60 = float(kwargs.get('m1_t60', np.nan))
        m1_t120 = float(kwargs.get('m1_t120', np.nan))
        m1_s40 = float(kwargs.get('m1_s40', np.nan))
        m1_s120 = float(kwargs.get('m1_s120', np.nan))
        prev_m1_t5 = float(kwargs.get('prev_m1_t5', np.nan))
        prev_m1_t20 = float(kwargs.get('prev_m1_t20', np.nan))
        prev_m1_t60 = float(kwargs.get('prev_m1_t60', np.nan))
        prev_m1_t120 = float(kwargs.get('prev_m1_t120', np.nan))
        prev_m1_s40 = float(kwargs.get('prev_m1_s40', np.nan))
        prev_m1_s120 = float(kwargs.get('prev_m1_s120', np.nan))
        active_1m_gijun = float(kwargs.get('active_1m_gijun', np.nan))
        active_1m_seryek = float(kwargs.get('active_1m_seryek', np.nan))
        prev_1m_gijun = float(kwargs.get('prev_1m_gijun', np.nan))
        prev_1m_seryek = float(kwargs.get('prev_1m_seryek', np.nan))
        is_m1_gijun_peak_bar = bool(kwargs.get('is_m1_gijun_peak_bar', False))
        is_m1_seryek_cross_bar = bool(kwargs.get('is_m1_seryek_cross_bar', False))
        atr_1m_pct = float(kwargs.get('atr_1m_pct', getattr(self.position, 'atr_1m_pct', 0.0)) or 0.0)
        is_m1_tema5_20_dead = bool(kwargs.get('is_m1_tema5_20_dead', False))
        is_m1_tema5_60_dc_bar = bool(kwargs.get('is_m1_tema5_60_dc_bar', False))
        is_m1_tema5_60_dead = bool(kwargs.get('is_m1_tema5_60_dead', False))
        is_m1_tema20_120_dc_bar = bool(kwargs.get('is_m1_tema20_120_dc_bar', False))
        is_m1_tema20_120_dead = bool(kwargs.get('is_m1_tema20_120_dead', False))
        is_m1_sma40_120_dc_bar = bool(kwargs.get('is_m1_sma40_120_dc_bar', False))
        cur_bar_key = str(kwargs.get('cur_bar_key', '') or '')

        has_5 = not np.isnan(m1_t5) and m1_t5 > 0
        has_20 = not np.isnan(m1_t20) and m1_t20 > 0
        has_60 = not np.isnan(m1_t60) and m1_t60 > 0
        has_120 = not np.isnan(m1_t120) and m1_t120 > 0
        has_s40 = not np.isnan(m1_s40) and m1_s40 > 0
        has_s120 = not np.isnan(m1_s120) and m1_s120 > 0

        if has_2m_wave and has_5 and has_20 and m1_t5 >= m1_t20:
            self.position.m1_tema5_20_armed = True
        if has_2m_wave and has_5 and has_60 and m1_t5 >= m1_t60:
            self.position.m1_tema5_60_armed = True
        if has_2m_wave and has_20 and has_120 and m1_t20 >= m1_t120:
            self.position.m1_tema20_120_armed = True
        if has_2m_wave and has_60 and has_120 and m1_t60 >= m1_t120:
            self.position.tema60_120_armed = True
        if has_2m_wave and has_s40 and has_s120 and m1_s40 >= m1_s120:
            self.position.m1_sma40_120_armed = True
        if profit_rate >= 1.20 or self.position.max_profit_pct >= 1.20:
            self.position.bep_locked = True

        bar_advanced = bool(cur_bar_key) and (cur_bar_key != getattr(self.position, 'entry_bar_key', ''))
        ready_for_fast_exit = bar_advanced or (holding_sec >= 2.0)
        ready_for_exit = bar_advanced or (holding_sec >= 5.0)

        hard_sl_pct = -abs(float(getattr(self, 'gate_sl_pct', 0.015) or 0.015)) * 100.0
        action_type = ""
        sell_reason = ""

        if self.position.entry_mode == "1M_SMA120_CROSS":
            lower_gs = self._select_valid_level(active_1m_gijun, active_1m_seryek, pick_max=False)
            prev_lower_gs = self._select_valid_level(prev_1m_gijun, prev_1m_seryek, pick_max=False)
            if (
                has_2m_wave
                and has_60
                and not np.isnan(lower_gs)
                and lower_gs > 0
                and m1_t60 >= lower_gs
                and (bar_advanced or profit_rate >= 0.25)
            ):
                self.position.t60_above_gs_armed = True

            if not self.position.gs_inflection_seen and has_2m_wave and (bar_advanced or profit_rate >= 0.50):
                eg = float(getattr(self.position, 'entry_gijun_price', 0.0) or 0.0)
                es = float(getattr(self.position, 'entry_seryek_price', 0.0) or 0.0)
                gijun_inflected = bool(
                    is_m1_gijun_peak_bar
                    or (
                        not np.isnan(active_1m_gijun)
                        and active_1m_gijun > 0
                        and (eg <= 0 or abs(active_1m_gijun - eg) / eg >= 0.0005)
                    )
                )
                seryek_inflected = bool(
                    is_m1_seryek_cross_bar
                    or (
                        not np.isnan(active_1m_seryek)
                        and active_1m_seryek > 0
                        and (es <= 0 or abs(active_1m_seryek - es) / es >= 0.0005)
                    )
                )
                trend_inflected = bool(
                    (self.position.t60_above_gs_armed and profit_rate >= 0.50)
                    or (self.position.max_profit_pct >= 1.50)
                )
                if gijun_inflected or seryek_inflected or trend_inflected:
                    self.position.gs_inflection_seen = True

            s40_below_s120_now = bool(has_s40 and has_s120 and m1_s40 < m1_s120)
            if not self.position.gs_inflection_seen:
                # [매수 초기] 기준선·세력선 변곡 전: 매수가 대비 -2.00% 여유 구간 보장 (이탈 시에만 손절)
                if ready_for_fast_exit and profit_rate <= -2.00:
                    action_type = "STOP_LOSS"
                    s40_note = " · SMA 40-120 데드크로스 동반" if s40_below_s120_now else ""
                    sell_reason = (
                        f"🚨 [매수초기 변곡전 -2.00% 여유구간 이탈{s40_note}] "
                        f"즉시 전량 손절 (체결가: {tick_close:,.0f}원, 수익률: {profit_rate:+.2f}%)"
                    )
            else:
                # [변곡 이후] 1) 비상 급락 방어(-3.0%) 2) SMA 40-120 DC 전량청산 3) TEMA60 < 기준·세력하단선 50% 분할익절
                emergency_sl_pct = -max(3.0, abs(hard_sl_pct) * 2.0)
                if ready_for_fast_exit and profit_rate <= emergency_sl_pct:
                    action_type = "STOP_LOSS"
                    s40_note = " · SMA 40-120 데드크로스 동반" if s40_below_s120_now else ""
                    sell_reason = (
                        f"🚨 [비상 급락 방어 {emergency_sl_pct:+.2f}% 한도 도달{s40_note}] "
                        f"즉시 전량 손절 (체결가: {tick_close:,.0f}원, 수익률: {profit_rate:+.2f}%)"
                    )
                elif has_2m_wave and ready_for_exit and has_s40 and has_s120:
                    unified_s40_exit, self.position.s40_120_dc_streak = self._eval_hybrid_dead_cross(
                        m1_s40,
                        m1_s120,
                        prev_m1_s40,
                        prev_m1_s120,
                        self.position.s40_120_dc_streak,
                        atr_1m_pct,
                        self.position.m1_sma40_120_armed,
                        is_cross_bar=is_m1_sma40_120_dc_bar,
                        allow_closed_unarmed=(profit_rate <= -0.5),
                    )
                    if unified_s40_exit:
                        action_type = "TAKE_PROFIT" if profit_rate >= 0.0 else "STOP_LOSS"
                        exit_badge = (
                            "🎯 [익절·1분봉 SMA 40-120 데드크로스]"
                            if profit_rate >= 0.0
                            else "🚨 [손절·1분봉 SMA 40-120 데드크로스]"
                        )
                        sell_reason = (
                            f"{exit_badge} "
                            f"SMA40({m1_s40:,.0f}원) < SMA120({m1_s120:,.0f}원) 전량 매도 "
                            f"(체결가: {tick_close:,.0f}원, 수익률: {profit_rate:+.2f}%)"
                        )

                if (
                    not action_type
                    and not self.position.partial_tp_done
                    and self.position.total_qty >= 2
                    and has_2m_wave
                    and ready_for_exit
                    and has_60
                    and not np.isnan(lower_gs)
                    and lower_gs > 0
                    and self.position.t60_above_gs_armed
                    and profit_rate >= 0.25
                ):
                    is_t60_gs_dc_bar = bool(
                        not np.isnan(prev_m1_t60)
                        and not np.isnan(prev_lower_gs)
                        and prev_lower_gs > 0
                        and prev_m1_t60 >= prev_lower_gs
                        and m1_t60 < lower_gs
                    )
                    partial_t60_exit, self.position.t60_gs_dc_streak = self._eval_hybrid_dead_cross(
                        m1_t60,
                        lower_gs,
                        prev_m1_t60,
                        prev_lower_gs,
                        self.position.t60_gs_dc_streak,
                        atr_1m_pct,
                        self.position.t60_above_gs_armed,
                        is_cross_bar=is_t60_gs_dc_bar,
                    )
                    if partial_t60_exit:
                        qty_part = max(1, self.position.total_qty // 2)
                        rem_qty = self.position.total_qty - qty_part
                        sell_amt = qty_part * tick_close
                        self.cash += sell_amt
                        self.position.total_qty = rem_qty
                        self.position.partial_tp_done = True
                        self.position.rsi_buy2_done = True
                        self.position.state = StrategyState.REENTRY_HOLDING
                        order = TradeOrder(
                            timestamp=timestamp,
                            action="PARTIAL_TAKE_PROFIT",
                            price=tick_close,
                            qty=qty_part,
                            amount=sell_amt,
                            reason=(
                                f"🌗 [1차 50% 분할익절·TEMA60<기준/세력하단선] "
                                f"TEMA60({m1_t60:,.0f}원) < 하단선({lower_gs:,.0f}원) "
                                f"➔ {qty_part}주 익절 확정 / 잔여 {rem_qty}주 SMA 40-120 홀딩 "
                                f"(체결가: {tick_close:,.0f}원, 수익률: {profit_rate:+.2f}%)"
                            ),
                            stage=StrategyState.REENTRY_HOLDING.value,
                        )
                        self.trade_history.append(order)
                        return order
        else:
            t20_below_t120_now = bool(has_20 and has_120 and m1_t20 < m1_t120)
            # [Layer 1] 하드 손절 플로어 (-1.5% 등 설정값): 봉 마감/지표 지연과 무관하게 즉시 손절
            if ready_for_fast_exit and profit_rate <= hard_sl_pct:
                action_type = "STOP_LOSS"
                t20_120_note = " · TEMA 20-120 이탈" if t20_below_t120_now else ""
                sell_reason = (
                    f"🚨 [하드 손절 {hard_sl_pct:+.2f}% 한도 도달{t20_120_note}] "
                    f"즉시 전량 손절 (체결가: {tick_close:,.0f}원, 수익률: {profit_rate:+.2f}%)"
                )
            # [Layer 2] 수익 보존 잠금 (트레일링 +2.0% -> max(+0.50%, 최고-1.0%) / BEP +1.2% -> +0.30%)
            elif ready_for_fast_exit and self.position.max_profit_pct >= 2.00:
                trail_floor = max(0.50, self.position.max_profit_pct - 1.00)
                if profit_rate <= trail_floor:
                    action_type = "TAKE_PROFIT"
                    t20_120_note = " (TEMA 20-120 데드크로스 동반)" if t20_below_t120_now else ""
                    sell_reason = (
                        f"🎯 [트레일링 익절보존{t20_120_note}] 최고 +{self.position.max_profit_pct:.2f}% 대비 "
                        f"하한 +{trail_floor:.2f}% 이탈 ➔ 전량 익절 (체결가: {tick_close:,.0f}원, 수익률: {profit_rate:+.2f}%)"
                    )
            elif ready_for_fast_exit and self.position.bep_locked and profit_rate <= 0.30:
                action_type = "TAKE_PROFIT"
                t20_120_note = " (TEMA 20-120 데드크로스 동반)" if t20_below_t120_now else ""
                sell_reason = (
                    f"🛡️ [본전·수수료 익절보존{t20_120_note}] 최고 +{self.position.max_profit_pct:.2f}% 달성 후 "
                    f"+0.30% 하한 도달 ➔ 전량 보존 익절 (체결가: {tick_close:,.0f}원, 수익률: {profit_rate:+.2f}%)"
                )

            # [Layer 3] 하이브리드 1분봉 TEMA 20-120 데드크로스 (직전 완성봉 확정 또는 ATR 히스테리시스 2회 연속 확인)
            if not action_type and has_2m_wave and ready_for_exit and has_20 and has_120:
                if t20_below_t120_now:
                    self.position.t20_120_dc_streak += 1
                else:
                    self.position.t20_120_dc_streak = 0

                prev_t20_120_dead = bool(
                    not np.isnan(prev_m1_t20) and not np.isnan(prev_m1_t120) and prev_m1_t120 > 0 and prev_m1_t20 < prev_m1_t120
                )
                confirmed_closed_dc = bool(prev_t20_120_dead and t20_below_t120_now)
                hyst_ratio = max(0.0005, 0.0010 * max(0.0, atr_1m_pct))
                deep_live_dc = bool(t20_below_t120_now and m1_t20 <= m1_t120 * (1.0 - hyst_ratio))

                unified_t20_120_exit = bool(
                    (confirmed_closed_dc and (self.position.m1_tema20_120_armed or is_m1_tema20_120_dc_bar or profit_rate <= -0.5))
                    or (
                        deep_live_dc
                        and self.position.t20_120_dc_streak >= 2
                        and (self.position.m1_tema20_120_armed or is_m1_tema20_120_dc_bar)
                    )
                )
                if unified_t20_120_exit:
                    action_type = "TAKE_PROFIT" if profit_rate >= 0.0 else "STOP_LOSS"
                    exit_badge = (
                        "🎯 [익절·1분봉 TEMA 20-120 데드크로스]"
                        if profit_rate >= 0.0
                        else "🚨 [손절·1분봉 TEMA 20-120 데드크로스]"
                    )
                    sell_reason = (
                        f"{exit_badge} "
                        f"TEMA20({m1_t20:,.0f}원) < TEMA120({m1_t120:,.0f}원) 전량 매도 "
                        f"(체결가: {tick_close:,.0f}원, 수익률: {profit_rate:+.2f}%)"
                    )

        if not action_type:
            return None

        now_ts = time.time()
        self.last_sell_time = now_ts

        sell_qty = self.position.total_qty
        sell_amt = sell_qty * tick_close
        self.cash += sell_amt
        prev_trades = self.position.trade_count_today + 1
        prev_losses = self.position.consecutive_losses + 1 if profit_rate < 0 else 0
        cum_pnl = self.position.realized_pnl_pct_today + profit_rate
        saved_session_hi = max(self.position.session_high_price, self.position.wave_high_price, tick_close)
        saved_wave_no = self.position.wave_no
        saved_gc_key = getattr(self.position, 'last_entry_gc_key', '')

        next_state = StrategyState.STOPPED_OUT if action_type == "STOP_LOSS" else StrategyState.PROFIT_TAKEN
        order = TradeOrder(
            timestamp=timestamp,
            action=action_type,
            price=tick_close,
            qty=sell_qty,
            amount=sell_amt,
            reason=sell_reason,
            stage=next_state.value
        )
        self.trade_history.append(order)

        self.position = PositionTracker(
            state=next_state,
            trade_count_today=prev_trades,
            wave_no=saved_wave_no,
            wave_high_price=self.position.wave_high_price,
            session_high_price=saved_session_hi,
            consecutive_losses=prev_losses,
            realized_pnl_pct_today=cum_pnl,
            last_exit_price=tick_close,
            last_exit_time=now_ts,
            last_exit_pnl_pct=profit_rate,
            last_entry_gc_key=saved_gc_key,
        )
        return order

