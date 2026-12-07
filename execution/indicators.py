import pandas as pd
import numpy as np
from datetime import datetime
from typing import Tuple, Optional

def calculate_tema(series: pd.Series, period: int) -> pd.Series:
    """
    영웅문(키움 HTS) TEMA(Triple Exponential Moving Average) 계산
    TEMA = 3*eavg(c, 기간) - 3*eavg(eavg(c, 기간), 기간) + eavg(eavg(eavg(c, 기간), 기간), 기간)
    """
    if series is None or len(series) == 0:
        return pd.Series(dtype=float)
    if period <= 0:
        return pd.Series(np.nan, index=series.index, dtype=float)
        
    ema1 = series.ewm(span=period, adjust=False).mean()
    ema2 = ema1.ewm(span=period, adjust=False).mean()
    ema3 = ema2.ewm(span=period, adjust=False).mean()
    tema = 3.0 * ema1 - 3.0 * ema2 + ema3
    return tema

def calculate_sma(series: pd.Series, period: int) -> pd.Series:
    """단순 이동평균 (SMA)"""
    return series.rolling(window=period).mean()

def calculate_wma(series: pd.Series, period: int) -> pd.Series:
    """가중 이동평균 (WMA / 영웅문 MA(C, 기간, 가중))"""
    if series is None or period <= 0 or len(series) < period:
        return pd.Series(np.nan, index=getattr(series, 'index', None), dtype=float)
    vals = np.asarray(series, dtype=float)
    weights = np.arange(1, period + 1, dtype=float)
    w_sum = weights.sum()
    out = np.full(len(vals), np.nan, dtype=float)
    windows = np.lib.stride_tricks.sliding_window_view(vals, period)
    out[period - 1:] = (windows @ weights) / w_sum
    return pd.Series(out, index=series.index, dtype=float)

def calculate_theme_gate_line(df: pd.DataFrame, p1: int = 5, p2: int = 20) -> pd.DataFrame:
    """
    수식 1: 테마급등관문선 (기간1=5, 기간2=20)
    TEMA1 = 3*eavg(c,기간1)-3*eavg(eavg(c,기간1),기간1)+eavg(eavg(eavg(c,기간1),기간1),기간1);
    TEMA2 = 3*eavg(c,기간2)-3*eavg(eavg(c,기간2),기간2)+eavg(eavg(eavg(c,기간2),기간2),기간2);
    조건 = CrossUp(TEMA1, TEMA2);
    ValueWhen(1, 조건, TEMA1)
    """
    df = df.copy()
    tema1 = calculate_tema(df['close'], p1)
    tema2 = calculate_tema(df['close'], p2)
    
    df['tema_fast'] = tema1
    df['tema_slow'] = tema2
    
    # 골든크로스 판별 (CrossUp)
    cross_up = (tema1.shift(1) <= tema2.shift(1)) & (tema1 > tema2)
    df['gate_cross_up'] = cross_up
    
    # ValueWhen(1, 조건, TEMA1)
    gate_values = np.where(cross_up, tema1, np.nan)
    df['theme_gate'] = pd.Series(gate_values, index=df.index).ffill()
    
    return df

def calculate_theme_gate_high(df: pd.DataFrame, p1: int = 5, p2: int = 20) -> pd.DataFrame:
    """
    수식 2: 급등관문고가선 (종류=테마이동평균)
    MM = MA(C,기간1,종류);
    MN = MA(C,기간2,종류);
    조건 = CrossUp(MM,MN);
    HH = ValueWhen(1, 조건, H);
    """
    df = df.copy()
    if 'tema_fast' not in df.columns or 'tema_slow' not in df.columns:
        df['tema_fast'] = calculate_tema(df['close'], p1)
        df['tema_slow'] = calculate_tema(df['close'], p2)
        
    cross_up = (df['tema_fast'].shift(1) <= df['tema_slow'].shift(1)) & (df['tema_fast'] > df['tema_slow'])
    df['gate_cross_up'] = cross_up
    
    # HH = ValueWhen(1, 조건, H)
    hh_values = np.where(cross_up, df['high'], np.nan)
    df['theme_gate_high'] = pd.Series(hh_values, index=df.index).ffill()
    
    return df

def calculate_theme_gijun_line(df: pd.DataFrame, p_fast: int = 5, p_mid: int = 20, p_slow: int = 60) -> pd.DataFrame:
    """
    수식 3: 테마기준선 (테마급등관문선 조건적용)
    a=avg(c,5); b=avg(c,20); d=avg(c,60);
    K=valuewhen(1, a>b && b>d && a>d, C);
    valuewhen(1, K(2)<K(1) && K(1)>K, K(1))
    """
    df = df.copy()
    a = calculate_sma(df['close'], p_fast)
    b = calculate_sma(df['close'], p_mid)
    d = calculate_sma(df['close'], p_slow)
    
    df['sma5'] = a
    df['sma20'] = b
    df['sma60'] = d
    
    # 5 > 20 > 60 완전 정배열
    jeongbae = (a > b) & (b > d) & (a > d)
    k_vals = np.where(jeongbae, df['close'], np.nan)
    df['K'] = pd.Series(k_vals, index=df.index).ffill()
    
    # K의 피크(변곡점): K(2) < K(1) && K(1) > K
    k_prev1 = df['K'].shift(1)
    k_prev2 = df['K'].shift(2)
    is_peak = (k_prev2 < k_prev1) & (k_prev1 > df['K'])
    df['is_gijun_peak'] = is_peak
    
    # valuewhen(1, 피크, K(1))
    gijun_vals = np.where(is_peak, k_prev1, np.nan)
    df['theme_gijun'] = pd.Series(gijun_vals, index=df.index).ffill()
    
    return df

def calculate_theme_seryek_line(
    df: pd.DataFrame,
    p_fast: int = 5,
    p_mid: int = 20,
    p_slow: int = 60,
    gate_p1: int = 5,
    gate_p2: int = 20,
) -> pd.DataFrame:
    """
    수식 4: 세력선 & 60분봉 돌파 신호 (테마급등관문선·기준선 위 + 세력선 상향 돌파)
      a = avg(c, 5)
      M = 테마기준선(theme_gijun)
      세력선 = ValueWhen(1, CrossUp(a, M), a)
      breakout_signal = (C > 급등관문선) & (C > 기준선) & CrossUp(C, 세력선)
    """
    df = df.copy()
    if 'theme_gate' not in df.columns:
        df = calculate_theme_gate_line(df, gate_p1, gate_p2)
    if 'sma5' not in df.columns or 'theme_gijun' not in df.columns:
        df = calculate_theme_gijun_line(df, p_fast, p_mid, p_slow)

    closes = pd.to_numeric(df['close'], errors='coerce').astype(float)
    a = pd.to_numeric(df['sma5'], errors='coerce').astype(float)
    gijun = pd.to_numeric(df['theme_gijun'], errors='coerce').astype(float)
    gate = pd.to_numeric(df['theme_gate'], errors='coerce').astype(float)

    cross_force = (a.shift(1) <= gijun.shift(1)) & (a > gijun)
    df['seryek_cross_up'] = cross_force.fillna(False)

    seryek_vals = np.where(cross_force, a, np.nan)
    seryek_s = pd.Series(seryek_vals, index=df.index).ffill()
    df['theme_seryek'] = seryek_s

    # 세력선이 최초 생성되는 봉에서는 직전 봉 seryek(shift(1))가 NaN이므로 현 봉 세력선으로 보완해 첫 돌파 누락 방지
    prev_seryek = seryek_s.shift(1).where(seryek_s.shift(1).notna(), seryek_s)
    above_base = (closes > gate) & (closes > gijun)
    cross_price_force = (closes.shift(1) <= prev_seryek) & (closes > seryek_s)
    df['seryek_breakout_signal'] = (above_base & cross_price_force).fillna(False)

    return df

def detect_gate_inflection(df: pd.DataFrame) -> pd.DataFrame:
    """
    하락변곡을 하던 테마급등관문선이 상승변곡을 시작할 때 감지:
    
    1) 골든크로스 발생 시마다 테마급등관문선의 고유 레벨(Level) 기록
    2) 직전 골든크로스 레벨 시퀀스 추적:
       - 이전 2번의 골든크로스: G[k-2] > G[k-1] (하락 추세)
       - 이번 골든크로스: G[k] > G[k-1] (상승 변곡 / 저점 상승 U턴)
    3) 보조 지표: TEMA1(5) 자체의 U턴 변곡 (하락 후 상승 전환)
    """
    df = df.copy()
    
    # 골든크로스 시점의 gate 값들만 추출하여 변곡 확인 (중복 타임스탬프 방지를 위해 정수 위치 기반 iloc 사용)
    gate_levels = []
    cross_positions = np.flatnonzero(df['gate_cross_up'].fillna(False).to_numpy())
    turnaround_flags = np.zeros(len(df), dtype=bool)
    gate_arr = df['theme_gate'].to_numpy(dtype=float)

    for pos in cross_positions:
        curr_gate = float(gate_arr[pos])
        gate_levels.append((pos, curr_gate))

        # 최소 3번의 골든크로스 기록이 있으면 변곡 판정 가능
        if len(gate_levels) >= 3:
            prev2_gate = gate_levels[-3][1]
            prev1_gate = gate_levels[-2][1]
            curr_val = gate_levels[-1][1]

            # G[k-2] > G[k-1] (하락하던 테마급등관문선) and G[k] > G[k-1] (상승변곡 시작)
            if prev2_gate > prev1_gate and curr_val > prev1_gate:
                turnaround_flags[pos] = True
        elif len(gate_levels) == 2:
            # 기록이 2개일 때는 직전보다 상승 시 변곡 시작으로 인정
            prev1_gate = gate_levels[-2][1]
            curr_val = gate_levels[-1][1]
            if curr_val > prev1_gate:
                turnaround_flags[pos] = True

    df['gate_up_turnaround'] = turnaround_flags
                
    # 보조: 60분봉 TEMA 5선의 U턴 변곡
    # TEMA1(t-2) > TEMA1(t-1) and TEMA1(t-1) < TEMA1(t)
    tema_fast = df['tema_fast']
    df['tema_fast_uturn'] = (tema_fast.shift(2) > tema_fast.shift(1)) & (tema_fast.shift(1) < tema_fast)
    
    return df

def calculate_daily_tema_deadcross(df_daily: pd.DataFrame, p1: int = 5, p2: int = 20) -> pd.DataFrame:
    """
    일봉 기준 TEMA 5-20 데드크로스 감지
    Dead Cross: TEMA1이 TEMA2를 하향 이탈할 때 True
    """
    df = df_daily.copy()
    tema1 = calculate_tema(df['close'], p1)
    tema2 = calculate_tema(df['close'], p2)
    
    df['daily_tema_fast'] = tema1
    df['daily_tema_slow'] = tema2
    
    # 일봉 데드크로스
    dead_cross = (tema1.shift(1) >= tema2.shift(1)) & (tema1 < tema2)
    df['daily_dead_cross'] = dead_cross
    
    # 일봉 추세 상태 (골든 유지: True, 데드 상태: False)
    df['daily_trend_bull'] = tema1 > tema2
    
    return df

def calculate_all_60m_indicators(df_60m: pd.DataFrame, p1: int = 5, p2: int = 20, p_slow: int = 60) -> pd.DataFrame:
    """60분봉 지표 전체 계산 파이프라인"""
    df = df_60m.copy()
    df = calculate_theme_gate_line(df, p1, p2)
    df = calculate_theme_gate_high(df, p1, p2)
    df = calculate_theme_gijun_line(df, p1, p2, p_slow)
    df = calculate_theme_seryek_line(df, p_fast=p1, p_mid=p2, p_slow=p_slow, gate_p1=p1, gate_p2=p2)
    df['tema60'] = calculate_tema(df['close'], p_slow)
    df = detect_gate_inflection(df)
    return df


def _finite_pos(val: Any) -> float:
    """NaN/Inf/음수 방어용 양수 float 변환 헬퍼."""
    try:
        num = float(val)
        return num if np.isfinite(num) and num > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def evaluate_60m_seryek_breakout_setup(
    df_60m: pd.DataFrame,
    current_price: Optional[float] = None,
    near_min_pct: float = -3.5,
    max_bars_ago: int = 1,
    p1: int = 5,
    p2: int = 20,
    p_slow: int = 60,
    min_bars: int = 65,
) -> Dict[str, Any]:
    """
    60분봉 방식 A(급등관문선·기준선 위 세력선 돌파) 및 돌파 임박 종목 판별.

    Returns:
        signal_type: 'BREAKOUT' (최근 max_bars_ago봉 이내 세력선 상향 돌파 + 관문/기준 위 + TEMA 정배열)
                     'IMMINENT' (세력선 직전 [near_min_pct%, 0%] 이격 + 관문/기준 근접·상회 + 추세/턴어라운드)
                     ''         (미충족)
    """
    empty: Dict[str, Any] = {
        "passed": False,
        "signal_type": "",
        "reason": "insufficient_60m_bars",
        "close": 0.0,
        "gate_60m": 0.0,
        "gijun_60m": 0.0,
        "seryek_60m": 0.0,
        "dist_seryek_pct": -999.0,
        "dist_gijun_pct": -999.0,
        "dist_gate_pct": -999.0,
        "tema_fast": 0.0,
        "tema_slow": 0.0,
        "is_gc_bull": False,
        "is_above_gate_gijun": False,
        "seryek_breakout_now": False,
        "seryek_breakout_bars_ago": 999,
        "bars": 0 if df_60m is None else int(len(df_60m)),
    }
    if df_60m is None or df_60m.empty or len(df_60m) < min_bars or "close" not in df_60m.columns:
        return empty

    work = df_60m.sort_index().copy()
    for col in ("open", "high", "low", "close", "volume"):
        if col in work.columns:
            work[col] = pd.to_numeric(work[col], errors="coerce")
    work = work.dropna(subset=["close"])
    if len(work) < min_bars:
        empty["bars"] = int(len(work))
        return empty

    live_px = _finite_pos(current_price)
    if live_px > 0:
        last_idx = work.index[-1]
        work.loc[last_idx, "close"] = live_px
        if "high" in work.columns and pd.notna(work.loc[last_idx, "high"]):
            work.loc[last_idx, "high"] = max(float(work.loc[last_idx, "high"]), live_px)
        if "low" in work.columns and pd.notna(work.loc[last_idx, "low"]):
            work.loc[last_idx, "low"] = min(float(work.loc[last_idx, "low"]), live_px)

    ind = calculate_all_60m_indicators(work, p1=p1, p2=p2, p_slow=p_slow)
    curr = ind.iloc[-1]
    prev = ind.iloc[-2]

    close = _finite_pos(curr["close"])
    prev_close = _finite_pos(prev["close"])
    gate_60m = _finite_pos(curr.get("theme_gate"))
    gijun_60m = _finite_pos(curr.get("theme_gijun"))
    seryek_60m = _finite_pos(curr.get("theme_seryek"))
    tema_fast = float(curr.get("tema_fast", 0.0) or 0.0)
    prev_tema_fast = float(prev.get("tema_fast", 0.0) or 0.0)
    tema_slow = float(curr.get("tema_slow", 0.0) or 0.0)

    is_gc_bull = bool(tema_fast > tema_slow)
    tema_fast_slope = tema_fast - prev_tema_fast
    is_above_gate_gijun = bool(gate_60m > 0 and gijun_60m > 0 and close > gate_60m and close > gijun_60m)

    dist_seryek_pct = ((close / seryek_60m) - 1.0) * 100.0 if seryek_60m > 0 else -999.0
    dist_gijun_pct = ((close / gijun_60m) - 1.0) * 100.0 if gijun_60m > 0 else -999.0
    dist_gate_pct = ((close / gate_60m) - 1.0) * 100.0 if gate_60m > 0 else -999.0

    prev_seryek = _finite_pos(prev.get("theme_seryek"))
    cross_now = bool(
        seryek_60m > 0
        and prev_seryek > 0
        and prev_close <= prev_seryek
        and close > seryek_60m
    )

    lookback = min(len(ind) - 1, max(10, int(max_bars_ago) + 3))
    breakout_bars_ago = 999
    if "seryek_breakout_signal" in ind.columns:
        sig_col = ind["seryek_breakout_signal"]
        for offset in range(lookback + 1):
            if bool(sig_col.iloc[-1 - offset]):
                breakout_bars_ago = offset
                break
    elif is_above_gate_gijun and cross_now:
        breakout_bars_ago = 0

    lines_ready = gate_60m > 0 and gijun_60m > 0 and seryek_60m > 0
    is_breakout = bool(
        lines_ready
        and is_gc_bull
        and is_above_gate_gijun
        and close > seryek_60m
        and breakout_bars_ago <= max(0, int(max_bars_ago))
    )

    is_imminent = bool(
        not is_breakout
        and lines_ready
        and float(near_min_pct) <= dist_seryek_pct <= 0.0
        and dist_gijun_pct >= float(near_min_pct)
        and dist_gate_pct >= float(near_min_pct)
        and (is_gc_bull or tema_fast_slope > 0)
    )

    signal_type = "BREAKOUT" if is_breakout else ("IMMINENT" if is_imminent else "")
    reason = (
        f"breakout_{breakout_bars_ago}bar"
        if is_breakout
        else (
            f"imminent_{dist_seryek_pct:+.2f}%"
            if is_imminent
            else ("lines_not_ready" if not lines_ready else "out_of_setup")
        )
    )

    return {
        "passed": bool(signal_type),
        "signal_type": signal_type,
        "reason": reason,
        "close": round(close, 2),
        "gate_60m": round(gate_60m, 2),
        "gijun_60m": round(gijun_60m, 2),
        "seryek_60m": round(seryek_60m, 2),
        "dist_seryek_pct": round(dist_seryek_pct, 2),
        "dist_gijun_pct": round(dist_gijun_pct, 2),
        "dist_gate_pct": round(dist_gate_pct, 2),
        "tema_fast": round(tema_fast, 2),
        "tema_slow": round(tema_slow, 2),
        "is_gc_bull": is_gc_bull,
        "is_above_gate_gijun": is_above_gate_gijun,
        "seryek_breakout_now": bool(is_breakout and (breakout_bars_ago == 0 or cross_now)),
        "seryek_breakout_bars_ago": int(breakout_bars_ago),
        "bars": int(len(ind)),
    }

def calculate_120t_tema_indicators(df_120t: pd.DataFrame, current_price: Optional[float] = None) -> pd.DataFrame:
    """
    120틱 캔들 상·하단 통합 파동 지표 계산 파이프라인:
    [상단 차트 지표]
    - theme_gate (노란색 실선: 급등관문선 = CrossUp(TEMA5, TEMA20) 시점의 TEMA5)
    - theme_gate_high (검정색 점선: 급등관문고가돌파선 = CrossUp(TEMA5, TEMA20) 시점의 고가 H)
    - theme_gijun (분홍색 실선: 기준선 = 5>20>60 정배열 종가 K의 피크 변곡선)
    - gate_up_turnaround (노란색 급등관문선 상승 변곡 여부)
    [하단 차트 지표]
    - tema5, tema20, tema60, tema120 (테마 5, 20, 60, 120 이평선)
    - is_tema120_up (테마120/60 장기선이 하락을 멈추고 상승 전환했는지 여부)
    - is_yellow_cloud (테마60 >= 테마120 노란색 양운 구름대 구간 여부)
    - is_tema60_120_gc (테마60이 테마120을 상향 돌파하는 골든크로스 발생 여부)
    - is_tema_aligned_120t (테마 5 > 20 > 60 > 120 완전 정배열)
    - is_tema_dead_5_20 (테마 5 < 20 데드크로스/꺾임)
    """
    if df_120t is None or df_120t.empty:
        return pd.DataFrame()
        
    df = df_120t.copy().reset_index(drop=True)
    if 'close' not in df.columns:
        return pd.DataFrame()
        
    df['close'] = pd.to_numeric(df['close'], errors='coerce').ffill().bfill().astype(float)
    for col in ['open', 'high', 'low']:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce').ffill().bfill().astype(float)
        else:
            df[col] = df['close'].astype(float)

    # 실시간 현재가(current_price)가 전달된 경우 마지막 120틱 봉에 즉시 반영
    if current_price is not None and float(current_price) > 0 and len(df) > 0:
        cp = float(current_price)
        last_pos = len(df) - 1
        df.iat[last_pos, df.columns.get_loc('close')] = cp
        if cp > float(df.iat[last_pos, df.columns.get_loc('high')]):
            df.iat[last_pos, df.columns.get_loc('high')] = cp
        if cp < float(df.iat[last_pos, df.columns.get_loc('low')]):
            df.iat[last_pos, df.columns.get_loc('low')] = cp

    # 1) 상단 차트 지표: 1.테마급등관문선(theme_gate), 테마고가선(theme_gate_high), 2.WMA급등관문선(wma_gate), 3.WMA급등고가선(wma_gate_high), 4.기준선(theme_gijun), 5.세력선(theme_seryek)
    df = calculate_theme_gate_line(df, p1=5, p2=20)
    df = calculate_theme_gate_high(df, p1=5, p2=20)
    df = calculate_theme_gijun_line(df, p_fast=5, p_mid=20, p_slow=60)
    df = calculate_theme_seryek_line(df, p_fast=5, p_mid=20, p_slow=60, gate_p1=5, gate_p2=20)
    df = detect_gate_inflection(df)

    df['wma5'] = calculate_wma(df['close'], 5)
    df['wma20'] = calculate_wma(df['close'], 20)
    wma_cross_up = (df['wma5'].shift(1) <= df['wma20'].shift(1)) & (df['wma5'] > df['wma20'])
    df['wma_cross_up'] = wma_cross_up
    df['wma_gate'] = pd.Series(np.where(wma_cross_up, df['wma5'], np.nan), index=df.index).ffill()
    df['wma_gate_high'] = pd.Series(np.where(wma_cross_up, df['high'], np.nan), index=df.index).ffill()
    df['is_wma5_20_bull'] = df['wma5'] > df['wma20']
    df['is_wma5_20_dc'] = df['wma5'] < df['wma20']

    # 3중 관문 합성 천장(모두 돌파) & 하단 지지선(하락 테스트 기준)
    df['tri_gate_ceiling'] = df[['theme_gate', 'wma_gate', 'wma_gate_high']].max(axis=1, skipna=True)
    df['tri_gate_floor'] = df[['theme_gate', 'wma_gate']].min(axis=1, skipna=True)
    df['is_above_tri_gates'] = df['close'] >= (df['tri_gate_ceiling'] * 0.999)
    theme_gate_events = df['theme_gate'].where(df['gate_cross_up'])
    df['prev_theme_gate'] = theme_gate_events.dropna().shift(1).reindex(df.index).ffill()

    gijun_at_peak = df['theme_gijun'].where(df['is_gijun_peak'])
    prev_gijun_peak = gijun_at_peak.dropna().shift(1).reindex(df.index).ffill()
    df['prev_theme_gijun'] = prev_gijun_peak
    df['is_lower_gijun_peak'] = (df['theme_gijun'] < df['prev_theme_gijun'] * 0.997) & (df['close'] < df['theme_gijun'])

    # 2) 하단 차트 지표: 단순 이동평균(SMA 5, 40, 60) 및 테마 5, 15, 20, 30, 60, 120, 240
    df['tema5'] = df['tema_fast']
    df['tema15'] = calculate_tema(df['close'], 15)
    df['tema20'] = df['tema_slow']
    df['tema30'] = calculate_tema(df['close'], 30)
    df['tema60'] = calculate_tema(df['close'], 60)
    df['tema120'] = calculate_tema(df['close'], 120)
    df['tema240'] = calculate_tema(df['close'], 240)
    df['sma1'] = df['close'].astype(float)
    df['sma5'] = calculate_sma(df['close'], 5)
    df['sma20'] = calculate_sma(df['close'], 20)
    df['sma40'] = calculate_sma(df['close'], 40)
    df['sma60'] = calculate_sma(df['close'], 60)
    df['sma120'] = calculate_sma(df['close'], 120)
    df['is_sma5_20_bull'] = df['sma5'] > df['sma20']
    df['is_sma5_20_dc'] = (df['sma5'].shift(1) >= df['sma20'].shift(1)) & (df['sma5'] < df['sma20'])
    df['is_sma5_20_dead'] = df['is_sma5_20_dc'] | (df['sma5'] < df['sma20'])
    df['is_sma20_40_60_aligned'] = (
        (df['sma20'] > df['sma40']) & (df['sma40'] > df['sma60']) & (df['sma60'] > 0)
    ).fillna(False)

    # 1분봉 SMA 120<60 & 120<40 -> 1>120(1차), 5>120(2차) / SMA 40-120 데드크로스(매도)
    df['is_sma120_lt_40_60'] = (
        (df['sma120'] > 0) & (df['sma120'] < df['sma60']) & (df['sma120'] < df['sma40'])
    ).fillna(False)
    df['is_sma1_120_bull'] = ((df['sma1'] > df['sma120']) & (df['sma120'] > 0)).fillna(False)
    df['is_sma1_120_gc'] = (
        (df['sma1'].shift(1) <= df['sma120'].shift(1))
        & (df['sma1'] > df['sma120'])
        & (df['sma120'] > 0)
        & (df['sma120'].shift(1) > 0)
    ).fillna(False)
    df['is_sma5_120_bull'] = ((df['sma5'] > df['sma120']) & (df['sma120'] > 0)).fillna(False)
    df['is_sma5_120_gc'] = (
        (df['sma5'].shift(1) <= df['sma120'].shift(1))
        & (df['sma5'] > df['sma120'])
        & (df['sma120'] > 0)
        & (df['sma120'].shift(1) > 0)
    ).fillna(False)
    df['is_sma40_120_bull'] = ((df['sma40'] > df['sma120']) & (df['sma120'] > 0)).fillna(False)
    df['is_sma40_120_dc'] = (
        (df['sma40'].shift(1) >= df['sma120'].shift(1))
        & (df['sma40'] < df['sma120'])
        & (df['sma120'] > 0)
        & (df['sma120'].shift(1) > 0)
    ).fillna(False)
    df['is_sma40_120_dead'] = (
        df['is_sma40_120_dc'] | ((df['sma40'] < df['sma120']) & (df['sma120'] > 0))
    ).fillna(False)

    def _bars_since_bull(gc_col: pd.Series, bull_col: pd.Series) -> list[float]:
        out: list[float] = []
        cur = np.nan
        for is_gc, is_bull in zip(gc_col.to_numpy(), bull_col.to_numpy()):
            if bool(is_gc):
                cur = 0.0
            elif bool(is_bull):
                if not np.isnan(cur):
                    cur += 1.0
            else:
                cur = np.nan
            out.append(cur)
        return out

    df['bars_since_sma1_120_gc'] = _bars_since_bull(df['is_sma1_120_gc'], df['is_sma1_120_bull'])
    df['bars_since_sma5_120_gc'] = _bars_since_bull(df['is_sma5_120_gc'], df['is_sma5_120_bull'])

    df['tema15_slope'] = df['tema15'].diff()
    df['tema30_slope'] = df['tema30'].diff()
    df['tema60_slope'] = df['tema60'].diff()
    df['tema120_slope'] = df['tema120'].diff()
    df['tema240_slope'] = df['tema240'].diff()

    # 테마120(또는 테마60)이 하락을 멈추고 상승으로 돌아섰는지 여부
    df['is_tema120_up'] = (df['tema120_slope'] >= -0.0001) | (
        (df['tema60_slope'] > 0) & (df['tema5'] >= df['tema20'])
    )

    # 🌟 [120틱 보조 참고]: 테마60-120 골든크로스(GC) 및 데드크로스(DC), 크로스 시점 가격·경과봉 기록
    df['is_yellow_cloud'] = df['tema60'] >= df['tema120']
    df['is_tema60_120_gc'] = (df['tema60'].shift(1) <= df['tema120'].shift(1)) & (df['tema60'] > df['tema120'])
    df['is_tema60_120_dc'] = (df['tema60'].shift(1) >= df['tema120'].shift(1)) & (df['tema60'] < df['tema120'])
    df['tema60_120_gc_price'] = df['close'].where(df['is_tema60_120_gc']).ffill()
    df['is_tema60_rising'] = df['tema60_slope'] > 0
    df['tema60_120_spread_pct'] = ((df['tema60'] - df['tema120']) / df['tema120'].replace(0, np.nan)) * 100.0
    bar_idx = pd.Series(np.arange(len(df)), index=df.index, dtype=float)
    gc_bar_idx = bar_idx.where(df['is_tema60_120_gc']).ffill()
    df['bars_since_tema60_120_gc'] = np.where(df['is_yellow_cloud'] & gc_bar_idx.notna(), bar_idx - gc_bar_idx, np.nan)

    # 🌟 [120틱 주력 타점]: 단순 이평 5-40 GC(1차매수) / 단순 5-60 GC(2차매수) / 단순 5-60 DC(전량매도) (매수시점 SMA40 < SMA60 조건 포함)
    df['is_sma40_lt_60'] = df['sma40'] < df['sma60']
    df['is_sma5_40_bull'] = df['sma5'] > df['sma40']
    df['is_sma5_40_gc'] = (df['sma5'].shift(1) <= df['sma40'].shift(1)) & (df['sma5'] > df['sma40'])
    df['is_sma5_40_dc'] = (df['sma5'].shift(1) >= df['sma40'].shift(1)) & (df['sma5'] < df['sma40'])
    df['sma5_40_gc_price'] = df['close'].where(df['is_sma5_40_gc']).ffill()
    gc_sma5_40_idx = bar_idx.where(df['is_sma5_40_gc']).ffill()
    df['bars_since_sma5_40_gc'] = np.where(df['is_sma5_40_bull'] & gc_sma5_40_idx.notna(), bar_idx - gc_sma5_40_idx, np.nan)

    df['is_sma5_60_bull'] = df['sma5'] > df['sma60']
    df['is_sma5_60_gc'] = (df['sma5'].shift(1) <= df['sma60'].shift(1)) & (df['sma5'] > df['sma60'])
    df['is_sma5_60_dc'] = (df['sma5'].shift(1) >= df['sma60'].shift(1)) & (df['sma5'] < df['sma60'])
    df['sma5_60_gc_price'] = df['close'].where(df['is_sma5_60_gc']).ffill()
    gc_sma5_60_idx = bar_idx.where(df['is_sma5_60_gc']).ffill()
    df['bars_since_sma5_60_gc'] = np.where(df['is_sma5_60_bull'] & gc_sma5_60_idx.notna(), bar_idx - gc_sma5_60_idx, np.nan)

    # 🌟 [120틱 단기 참고]: 테마 15-30 골든크로스(GC) 및 데드크로스(DC)
    df['is_tema15_30_bull'] = df['tema15'] > df['tema30']
    df['is_tema15_30_gc'] = (df['tema15'].shift(1) <= df['tema30'].shift(1)) & (df['tema15'] > df['tema30'])
    df['is_tema15_30_dc'] = (df['tema15'].shift(1) >= df['tema30'].shift(1)) & (df['tema15'] < df['tema30'])
    df['tema15_30_gc_price'] = df['close'].where(df['is_tema15_30_gc']).ffill()
    df['is_tema15_rising'] = df['tema15_slope'] > 0
    gc15_bar_idx = bar_idx.where(df['is_tema15_30_gc']).ffill()
    df['bars_since_tema15_30_gc'] = np.where(df['is_tema15_30_bull'] & gc15_bar_idx.notna(), bar_idx - gc15_bar_idx, np.nan)

    # 🌟 [참고 지표]: 테마 60-240 GC/DC
    df['is_tema60_240_bull'] = df['tema60'] > df['tema240']
    df['is_tema60_240_gc'] = (df['tema60'].shift(1) <= df['tema240'].shift(1)) & (df['tema60'] > df['tema240'])
    df['is_tema60_240_dc'] = (df['tema60'].shift(1) >= df['tema240'].shift(1)) & (df['tema60'] < df['tema240'])
    gc240_bar_idx = bar_idx.where(df['is_tema60_240_gc']).ffill()
    df['bars_since_tema60_240_gc'] = np.where(df['is_tema60_240_bull'] & gc240_bar_idx.notna(), bar_idx - gc240_bar_idx, np.nan)

    # 🌟 [120틱/분봉 보조 기준]: 15>30>60>120 / (30<60)>120 / 15-120 DC
    df['is_tema30_60_bull'] = df['tema30'] > df['tema60']
    df['is_tema30_60_gc'] = (df['tema30'].shift(1) <= df['tema60'].shift(1)) & (df['tema30'] > df['tema60'])
    df['is_tema30_60_dc'] = (df['tema30'].shift(1) >= df['tema60'].shift(1)) & (df['tema30'] < df['tema60'])
    df['is_tema30_60_dc_above_120'] = (df['tema30'] < df['tema60']) & (df['tema60'] > df['tema120'])
    df['is_tema_aligned_15_30_60_120'] = (
        (df['tema15'] > df['tema30']) &
        (df['tema30'] > df['tema60']) &
        (df['tema60'] > df['tema120'])
    )

    # 🌟 [보조 참고]: 테마 15-120 골든/데드크로스(DC)
    df['is_tema15_120_bull'] = df['tema15'] > df['tema120']
    df['is_tema15_120_dc'] = (df['tema15'].shift(1) >= df['tema120'].shift(1)) & (df['tema15'] < df['tema120'])

    # 🌟 [보조 참고]: SMA 40-60 골든크로스 및 크로스 시점 가격 기록
    df['is_sma40_60_bull'] = df['sma40'] >= df['sma60']
    df['is_sma40_60_gc'] = (df['sma40'].shift(1) <= df['sma60'].shift(1)) & (df['sma40'] > df['sma60'])
    df['sma40_60_gc_price'] = df['close'].where(df['is_sma40_60_gc']).ffill()

    df['sma40_slope_3'] = df['sma40'].diff(3)
    df['sma60_slope_5'] = df['sma60'].diff(5)
    df['is_sma60_rising'] = df['sma60_slope_5'] > 0
    df['is_sma40_60_dc'] = (df['sma40'].shift(1) >= df['sma60'].shift(1)) & (df['sma40'] < df['sma60'])

    # 5 > 20 > 60 > 120 완전 정배열
    df['is_tema_aligned_120t'] = (
        (df['tema5'] > df['tema20']) & 
        (df['tema20'] > df['tema60']) & 
        (df['tema60'] > df['tema120'])
    )
    
    # 5 < 20 데드크로스/꺾임 신호
    df['is_tema_dead_5_20'] = df['tema5'] < df['tema20']
    df['is_tema5_20_bull'] = df['tema5'] > df['tema20']

    # TEMA 5-60 골든/데드크로스 신호 (일원화 매도 기준선)
    df['is_tema5_60_bull'] = ((df['tema5'] > df['tema60']) & (df['tema60'] > 0)).fillna(False)
    df['is_tema5_60_dc'] = (
        (df['tema5'].shift(1) >= df['tema60'].shift(1)) & (df['tema5'] < df['tema60'])
    ).fillna(False)
    df['is_tema5_60_dead'] = (df['is_tema5_60_dc'] | (df['tema5'] < df['tema60'])).fillna(False)

    # TEMA 20-120 골든/데드크로스 신호 (1분봉 매수/매도 주력 기준선)
    df['is_tema20_120_bull'] = ((df['tema20'] > df['tema120']) & (df['tema120'] > 0)).fillna(False)
    df['is_tema20_120_gc'] = (
        (df['tema20'].shift(1) <= df['tema120'].shift(1))
        & (df['tema20'] > df['tema120'])
        & (df['tema120'] > 0)
    ).fillna(False)
    df['is_tema20_120_dc'] = (
        (df['tema20'].shift(1) >= df['tema120'].shift(1))
        & (df['tema20'] < df['tema120'])
        & (df['tema120'] > 0)
    ).fillna(False)
    df['is_tema20_120_dead'] = (df['is_tema20_120_dc'] | (df['tema20'] < df['tema120'])).fillna(False)

    _gc_20_120_arr = df['is_tema20_120_gc'].to_numpy(dtype=bool)
    _bull_20_120_arr = df['is_tema20_120_bull'].to_numpy(dtype=bool)
    _bars_since_20_120 = []
    _last_gc_20_120_idx = None
    for _i, (_gc_flag, _bull_flag) in enumerate(zip(_gc_20_120_arr, _bull_20_120_arr)):
        if _gc_flag:
            _last_gc_20_120_idx = _i
        elif not _bull_flag:
            _last_gc_20_120_idx = None
        _bars_since_20_120.append(
            float(_i - _last_gc_20_120_idx) if _last_gc_20_120_idx is not None else float('nan')
        )
    df['bars_since_tema20_120_gc'] = _bars_since_20_120

    prev_c = df['close'].shift(1)
    prev_gh = df['theme_gate_high'].shift(1)
    df['is_gate_high_breakout'] = (
        df['theme_gate_high'].notna()
        & (df['theme_gate_high'] > 0)
        & (df['close'] > df['theme_gate_high'])
        & ((prev_c <= prev_gh) | prev_gh.isna())
    )

    df['rsi14'] = calculate_rsi(df['close'], period=14)
    prev_rsi = df['rsi14'].shift(1)
    df['is_rsi70_cross_up'] = (prev_rsi <= 70.0) & (df['rsi14'] > 70.0)
    df['is_rsi_above_70'] = df['rsi14'] >= 70.0

    # Wilder ATR(14) 및 가격 대비 ATR(%) (일중 히스테리시스·변동성 스케일링용)
    prev_c_atr = df['close'].astype(float).shift(1)
    tr_atr = pd.concat(
        [
            (df['high'].astype(float) - df['low'].astype(float)).abs(),
            (df['high'].astype(float) - prev_c_atr).abs(),
            (df['low'].astype(float) - prev_c_atr).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df['atr14'] = tr_atr.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=1).mean()
    df['atr14_pct'] = np.where(df['close'].astype(float) > 0, (df['atr14'] / df['close'].astype(float)) * 100.0, 0.0)

    return df


def calculate_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    """Wilder RSI(14) 계산 (키움 HTS 기본 RSI 수식 호환)"""
    delta = series.astype(float).diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    both_zero = (avg_gain == 0.0) & (avg_loss == 0.0)
    gain_only = (avg_gain > 0.0) & (avg_loss == 0.0)
    rsi = rsi.where(~gain_only, 100.0)
    rsi = rsi.where(~both_zero, 50.0)
    return rsi.fillna(50.0)


calculate_1m_tema_indicators = calculate_120t_tema_indicators
calculate_2m_tema_indicators = calculate_120t_tema_indicators
calculate_3m_tema_indicators = calculate_120t_tema_indicators
calculate_10m_tema_indicators = calculate_120t_tema_indicators


def calculate_3m_sma5_20_status(
    df_3m: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
) -> Tuple[bool, float, float, bool, bool]:
    """
    3분봉 단순 SMA(5) / SMA(20) 실시간 추세·데드크로스 판별 (1종목 완주 종료 판정용)

    Returns:
        Tuple[bool, float, float, bool, bool]:
        (has_valid_3m, sma5_val, sma20_val, is_dc_bar, is_bull)
    """
    if df_3m is None or df_3m.empty or len(df_3m) < 21 or 'close' not in df_3m.columns:
        return False, np.nan, np.nan, False, False

    close_s = pd.to_numeric(df_3m['close'], errors='coerce').ffill().bfill().astype(float).copy()
    if current_price is not None and float(current_price) > 0 and len(close_s) > 0:
        close_s.iloc[-1] = float(current_price)

    sma5_s = calculate_sma(close_s, 5)
    sma20_s = calculate_sma(close_s, 20)
    s5 = float(sma5_s.iloc[-1])
    s20 = float(sma20_s.iloc[-1])
    ps5 = float(sma5_s.iloc[-2])
    ps20 = float(sma20_s.iloc[-2])
    if any(np.isnan(x) or x <= 0 for x in (s5, s20, ps5, ps20)):
        return False, np.nan, np.nan, False, False

    is_bull = bool(s5 > s20)
    is_dc_bar = bool(ps5 >= ps20 and s5 < s20)
    return True, s5, s20, is_dc_bar, is_bull

def calculate_day3_m_line(df_daily: Optional[pd.DataFrame], current_price: float) -> Tuple[float, float, float, float]:
    """
    영웅문(키움 HTS) 실시간 3일선 M/3 수식선 계산:
    M = 종가 + nPreDayClose(1) + nPreDayClose(2);
    수식선 = M / 3.0

    HTS 함수 정의:
    - 종가: 당일 실시간 현재가(체결가)
    - nPreDayClose(1): 1일전 전일 종가
    - nPreDayClose(2): 2일전 전전일 종가

    Returns:
        Tuple[float, float, float, float]: (day3_m_line, m_val, pred1, pred2)
    """
    if df_daily is None or len(df_daily) < 2 or current_price <= 0:
        return 0.0, 0.0, 0.0, 0.0

    df_d = df_daily.copy()
    col_map = {col: str(col).lower() for col in df_d.columns if str(col).lower() in ('open', 'high', 'low', 'close', 'date')}
    df_d.rename(columns=col_map, inplace=True)

    today_str = datetime.now().strftime('%Y%m%d')

    if 'date' in df_d.columns:
        last_date = str(df_d['date'].iloc[-1]).replace('-', '').replace('/', '').strip()[:8]
        # 오늘 날짜 일봉 캔들이 이미 포함되어 있으면 Day-1(전일), Day-2(전전일) 사용
        if last_date == today_str and len(df_d) >= 3:
            pred1 = float(df_d['close'].iloc[-2])
            pred2 = float(df_d['close'].iloc[-3])
        else:
            pred1 = float(df_d['close'].iloc[-1])
            pred2 = float(df_d['close'].iloc[-2]) if len(df_d) >= 2 else pred1
    else:
        # date 컬럼이 없는 경우 인덱스 확인
        last_idx_str = str(df_d.index[-1]).replace('-', '').replace('/', '').strip()[:8]
        if last_idx_str == today_str and len(df_d) >= 3:
            pred1 = float(df_d['close'].iloc[-2])
            pred2 = float(df_d['close'].iloc[-3])
        else:
            pred1 = float(df_d['close'].iloc[-1])
            pred2 = float(df_d['close'].iloc[-2]) if len(df_d) >= 2 else pred1

    m_val = float(current_price) + pred1 + pred2
    day3_m_line = m_val / 3.0
    return day3_m_line, m_val, pred1, pred2


def _prepare_daily_close_series(df_daily: Optional[pd.DataFrame], current_price: Optional[float] = None) -> Optional[pd.Series]:
    """일봉 종가 시리즈를 float64로 정규화하고 당일 실시간 현재가를 반영합니다."""
    if df_daily is None or len(df_daily) < 5:
        return None

    df_d = df_daily.copy()
    col_map = {col: str(col).lower() for col in df_d.columns if str(col).lower() in ('close', 'date')}
    df_d.rename(columns=col_map, inplace=True)
    if 'close' not in df_d.columns:
        return None

    close_s = pd.to_numeric(df_d['close'], errors='coerce').ffill().bfill().astype(float).reset_index(drop=True)
    if current_price is not None and float(current_price) > 0 and len(close_s) > 0:
        cp = float(current_price)
        today_str = datetime.now().strftime('%Y%m%d')
        if 'date' in df_d.columns:
            last_dt = str(df_d['date'].iloc[-1]).replace('-', '').replace('/', '').strip()[:8]
        else:
            last_dt = str(df_d.index[-1]).replace('-', '').replace('/', '').strip()[:8]

        if last_dt == today_str:
            close_s.iloc[-1] = cp
        else:
            close_s = pd.concat([close_s, pd.Series([cp], dtype=float)], ignore_index=True)

    return close_s


def calculate_daily_ma3_5_gc_m3_line(df_daily: Optional[pd.DataFrame], current_price: Optional[float] = None) -> float:
    """
    👑 [대표님 지정 공식]: 일봉 기준 3-5 이동평균선 골든크로스 시점의 M/3 기준선 가격
    수식:
    MA3 = avg(C, 3);
    MA5 = avg(C, 5);
    조건 = CrossUp(MA3, MA5);
    M3 = (C + nPreDayClose(1) + nPreDayClose(2)) / 3.0;
    기준선 = ValueWhen(1, 조건, M3);
    
    - 이미 3>5 정배열 상태인 종목: 과거 가장 최근 CrossUp(MA3, MA5) 시점의 M/3 수평 기준선이 ffill()로 유지됨.
    - 당일 실시간 3<=5 -> 3>5 돌파 종목: current_price를 당일 종가로 실시간 반영하여 즉각 기준선 갱신!
    """
    close_s = _prepare_daily_close_series(df_daily, current_price)
    if close_s is None or len(close_s) < 6:
        return 0.0

    ma3 = close_s.rolling(3).mean()
    ma5 = close_s.rolling(5).mean()
    m3_val = (close_s + close_s.shift(1) + close_s.shift(2)) / 3.0

    # CrossUp(MA3, MA5)
    cross_up = (ma3.shift(1) <= ma5.shift(1)) & (ma3 > ma5)
    gc_m3 = np.where(cross_up, m3_val, np.nan)
    gc_m3_series = pd.Series(gc_m3, index=close_s.index).ffill()

    valid_vals = gc_m3_series.dropna()
    if not valid_vals.empty and float(valid_vals.iloc[-1]) > 0:
        return float(valid_vals.iloc[-1])

    # 3-5 GC가 아직 감지 안 된 경우 fallback M/3
    return float(m3_val.dropna().iloc[-1]) if not m3_val.dropna().empty else 0.0


def check_daily_ma3_5_eligible(df_daily: Optional[pd.DataFrame], current_price: Optional[float] = None) -> Tuple[bool, str]:
    """
    일봉 기준 3-5 이동평균선 골든크로스(CrossUp(MA3, MA5)) OR 3 > 5 정배열 여부 판정.
    (실시간 현재가를 당일 일봉 종가에 반영하여 장중 돌파도 즉시 인식)
    """
    close_s = _prepare_daily_close_series(df_daily, current_price)
    if close_s is None or len(close_s) < 5:
        return False, "일봉데이터부족"

    ma3 = close_s.rolling(3).mean()
    ma5 = close_s.rolling(5).mean()
    ma3_cur = float(ma3.iloc[-1])
    ma5_cur = float(ma5.iloc[-1])
    ma3_prev = float(ma3.iloc[-2]) if len(ma3) >= 2 else np.nan
    ma5_prev = float(ma5.iloc[-2]) if len(ma5) >= 2 else np.nan

    if np.isnan(ma3_cur) or np.isnan(ma5_cur):
        return False, "MA3/5산출중"

    is_gc = (not np.isnan(ma3_prev) and not np.isnan(ma5_prev) and ma3_prev <= ma5_prev and ma3_cur > ma5_cur)
    if is_gc:
        return True, "일봉 3-5 골든크로스"
    if ma3_cur > ma5_cur:
        return True, "일봉 3>5 정배열"
    return False, f"일봉 3<5({ma3_cur:,.0f}<{ma5_cur:,.0f})"


def calculate_pred_volume_ratio(df_daily: Optional[pd.DataFrame], curr_day_vol: float) -> Tuple[float, float]:
    """
    ⚡ [장초반 3% 번개 돌파]: 전일 거래량 대비 당일 누적 거래량 잠식률(%) 및 전일 거래량 산출
    Returns:
        Tuple[float, float]: (vol_ratio_prev, pre_day_vol)
        - vol_ratio_prev: (curr_day_vol / pre_day_vol) * 100.0 (%)
        - pre_day_vol: 전일 1일 전체 거래량 (주)
    """
    if df_daily is None or len(df_daily) < 1:
        return 0.0, 0.0

    df_d = df_daily.copy()
    col_map = {col: str(col).lower() for col in df_d.columns if str(col).lower() in ('volume', 'date')}
    df_d.rename(columns=col_map, inplace=True)

    if 'volume' not in df_d.columns:
        return 0.0, 0.0

    today_str = datetime.now().strftime('%Y%m%d')
    pre_day_vol = 0.0

    if 'date' in df_d.columns and len(df_d) >= 2:
        last_date = str(df_d['date'].iloc[-1]).replace('-', '').replace('/', '').strip()[:8]
        if last_date == today_str and len(df_d) >= 2:
            pre_day_vol = float(df_d['volume'].iloc[-2])
            if curr_day_vol <= 0:
                curr_day_vol = float(df_d['volume'].iloc[-1])
        else:
            pre_day_vol = float(df_d['volume'].iloc[-1])
    elif len(df_d) >= 2:
        pre_day_vol = float(df_d['volume'].iloc[-2])
    else:
        pre_day_vol = float(df_d['volume'].iloc[-1])

    if pre_day_vol <= 0:
        return 0.0, 0.0

    vol_ratio_prev = (float(curr_day_vol) / pre_day_vol) * 100.0
    return vol_ratio_prev, pre_day_vol


def calculate_daily_seryek_gijun_lines(
    df_daily: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    as_of_date: Optional[str] = None,
) -> dict:
    """
    대표님 지정 일봉 세력선 · 기준선 · SMA 3-5 골든크로스 · 5일 평균 거래대금 비율 산출:
      a = avg(c, 5); b = avg(c, 20); d = avg(c, 60);
      K = valuewhen(1, a>b && b>d && a>d, C);
      M = valuewhen(1, K(2)<K(1) && K(1)>K, K(1));   # 기준선
      세력선 = valuewhen(1, crossup(a, M), a);        # 세력선
    """
    empty = {
        "close": 0.0,
        "sma3": 0.0,
        "sma5": 0.0,
        "sma3_gt_5": False,
        "gc_bars_ago": None,
        "gijun": 0.0,
        "seryek": 0.0,
        "dist_gijun_pct": 999.0,
        "dist_seryek_pct": 999.0,
        "today_tv_eok": 0.0,
        "prev5_tv_eok": 0.0,
        "tv_ratio_pct": 0.0,
        "today_tv_is_live": False,
    }
    if df_daily is None or len(df_daily) < 10:
        return empty

    df_d = df_daily.copy()
    col_map = {col: str(col).lower() for col in df_d.columns}
    df_d.rename(columns=col_map, inplace=True)
    if "close" not in df_d.columns:
        return empty

    if "date" in df_d.columns:
        df_d = df_d.sort_values("date").drop_duplicates("date").reset_index(drop=True)

    close_s = pd.to_numeric(df_d["close"], errors="coerce").ffill()
    if close_s.isna().all():
        return empty

    today_str = (as_of_date or datetime.now().strftime("%Y%m%d")).replace("-", "").replace("/", "").strip()[:8]
    last_dt = ""
    if "date" in df_d.columns:
        last_dt = str(df_d["date"].iloc[-1]).replace("-", "").replace("/", "").strip()[:8]

    if current_price is not None and float(current_price) > 0:
        cp = float(current_price)
        if "date" in df_d.columns:
            if last_dt == today_str:
                close_s.iloc[-1] = cp
            else:
                close_s = pd.concat([close_s, pd.Series([cp], dtype=float)], ignore_index=True)
        else:
            close_s.iloc[-1] = cp

    sma3 = close_s.rolling(3).mean()
    sma5 = close_s.rolling(5).mean()
    sma20 = close_s.rolling(20).mean()
    sma60 = close_s.rolling(60).mean()

    jeongbae = (sma5 > sma20) & (sma20 > sma60) & (sma5 > sma60)
    k_s = pd.Series(np.where(jeongbae, close_s, np.nan), index=close_s.index).ffill()
    k1 = k_s.shift(1)
    k2 = k_s.shift(2)
    is_peak = (k2 < k1) & (k1 > k_s)
    gijun_s = pd.Series(np.where(is_peak, k1, np.nan), index=close_s.index).ffill()

    cross_up_seryek = (sma5.shift(1) <= gijun_s.shift(1)) & (sma5 > gijun_s)
    seryek_s = pd.Series(np.where(cross_up_seryek, sma5, np.nan), index=close_s.index).ffill()

    c_now = float(close_s.iloc[-1])
    s3 = float(sma3.iloc[-1]) if pd.notna(sma3.iloc[-1]) else 0.0
    s5 = float(sma5.iloc[-1]) if pd.notna(sma5.iloc[-1]) else 0.0
    gijun_val = float(gijun_s.iloc[-1]) if pd.notna(gijun_s.iloc[-1]) else 0.0
    seryek_val = float(seryek_s.iloc[-1]) if pd.notna(seryek_s.iloc[-1]) else 0.0

    sma3_gt_5 = (s3 > s5) and s3 > 0 and s5 > 0
    gc_bars_ago = None
    if sma3_gt_5:
        for idx in range(len(close_s) - 1, max(0, len(close_s) - 30), -1):
            if (
                pd.notna(sma3.iloc[idx]) and pd.notna(sma5.iloc[idx])
                and pd.notna(sma3.iloc[idx - 1]) and pd.notna(sma5.iloc[idx - 1])
                and float(sma3.iloc[idx - 1]) <= float(sma5.iloc[idx - 1])
                and float(sma3.iloc[idx]) > float(sma5.iloc[idx])
            ):
                gc_bars_ago = (len(close_s) - 1) - idx
                break

    # 거래대금(백만원) -> 억원 환산 및 직전 5일 평균 대비 비율
    if "trde_prica" in df_d.columns:
        tv_m_s = pd.to_numeric(df_d["trde_prica"], errors="coerce").fillna(0.0).abs()
    elif "volume" in df_d.columns:
        vol_s = pd.to_numeric(df_d["volume"], errors="coerce").fillna(0.0).abs()
        raw_c = pd.to_numeric(df_d["close"], errors="coerce").fillna(0.0).abs()
        tv_m_s = (raw_c * vol_s) / 1_000_000.0
    else:
        tv_m_s = pd.Series(dtype=float)

    # as_of_date가 전달됐는데 일봉 마지막 날짜가 오늘이 아니면(예: 08:00대 장전) 어제 거래대금을 오늘치로 오독하지 않음
    has_today_bar = True
    if as_of_date is not None and "date" in df_d.columns and last_dt:
        has_today_bar = (last_dt == today_str)

    if has_today_bar:
        today_tv_m = float(tv_m_s.iloc[-1]) if len(tv_m_s) >= 1 else 0.0
        if len(tv_m_s) >= 6:
            prev5_tv_m = float(tv_m_s.iloc[-6:-1].mean())
        elif len(tv_m_s) >= 2:
            prev5_tv_m = float(tv_m_s.iloc[:-1].mean())
        else:
            prev5_tv_m = 0.0
    else:
        today_tv_m = 0.0
        if len(tv_m_s) >= 5:
            prev5_tv_m = float(tv_m_s.iloc[-5:].mean())
        else:
            prev5_tv_m = float(tv_m_s.mean()) if len(tv_m_s) >= 1 else 0.0

    tv_ratio_pct = (today_tv_m / prev5_tv_m * 100.0) if prev5_tv_m > 0 else 0.0
    dist_g = ((c_now - gijun_val) / gijun_val * 100.0) if gijun_val > 0 else 999.0
    dist_s = ((c_now - seryek_val) / seryek_val * 100.0) if seryek_val > 0 else 999.0

    return {
        "close": c_now,
        "sma3": s3,
        "sma5": s5,
        "sma3_gt_5": sma3_gt_5,
        "gc_bars_ago": gc_bars_ago,
        "gijun": gijun_val,
        "seryek": seryek_val,
        "dist_gijun_pct": dist_g,
        "dist_seryek_pct": dist_s,
        "today_tv_eok": today_tv_m / 100.0,
        "prev5_tv_eok": prev5_tv_m / 100.0,
        "tv_ratio_pct": tv_ratio_pct,
        "today_tv_is_live": has_today_bar,
    }


def evaluate_daily_5lines_priority(
    df_daily: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    as_of_date: Optional[str] = None,
    prep_band_pct: float = -3.0,
) -> Dict[str, Any]:
    """
    일봉 차트 5대선 우선순위 평가:
      1) 일봉 급등관문고가선(theme_gate_high)을 시원하게 통과했는지
      2) 일봉 기준선(theme_gijun)·세력선(theme_seryek)을 통과(PASSED)했거나 통과 준비(PREPARING: [-3%, 0%]) 중인지
    등급: S_TRIPLE_BREAK > A_GATE_AND_PREP > B_GATE_HIGH_ONLY > C_PARTIAL > NONE
    """
    empty: Dict[str, Any] = {
        "score": 0.0,
        "tier": "NONE",
        "gate_high": 0.0,
        "gijun": 0.0,
        "seryek": 0.0,
        "gate_high_broken": False,
        "gate_high_dist_pct": -999.0,
        "gijun_status": "NONE",
        "seryek_status": "NONE",
        "dist_gijun_pct": -999.0,
        "dist_seryek_pct": -999.0,
        "reason": "일봉 데이터 부족",
    }
    if df_daily is None or len(df_daily) < 20:
        return empty

    df_d = df_daily.copy()
    df_d = df_d.rename(columns={c: str(c).lower() for c in df_d.columns})
    if "close" not in df_d.columns:
        return empty
    if "high" not in df_d.columns:
        df_d["high"] = df_d["close"]
    if "date" in df_d.columns:
        df_d = df_d.sort_values("date").drop_duplicates("date").reset_index(drop=True)

    today_str = (as_of_date or datetime.now().strftime("%Y%m%d")).replace("-", "").replace("/", "").strip()[:8]
    if current_price is not None and _finite_pos(current_price) > 0:
        cp = float(current_price)
        last_dt = str(df_d["date"].iloc[-1]).replace("-", "").replace("/", "").strip()[:8] if "date" in df_d.columns else ""
        if "date" in df_d.columns and last_dt != today_str:
            new_row = {col: df_d[col].iloc[-1] for col in df_d.columns}
            new_row["date"] = today_str
            new_row["close"] = cp
            new_row["high"] = max(float(new_row.get("high") or cp), cp)
            df_d = pd.concat([df_d, pd.DataFrame([new_row])], ignore_index=True)
        else:
            df_d.loc[df_d.index[-1], "close"] = cp
            df_d.loc[df_d.index[-1], "high"] = max(float(df_d["high"].iloc[-1] or cp), cp)

    gh_df = calculate_theme_gate_high(df_d, p1=5, p2=20)
    gate_high = _finite_pos(gh_df["theme_gate_high"].iloc[-1]) if "theme_gate_high" in gh_df.columns else 0.0

    sg = calculate_daily_seryek_gijun_lines(df_d, current_price=current_price, as_of_date=today_str)
    cur = _finite_pos(sg.get("close")) or _finite_pos(df_d["close"].iloc[-1])
    if cur <= 0:
        return empty

    gijun = _finite_pos(sg.get("gijun"))
    seryek = _finite_pos(sg.get("seryek"))
    dist_g = float(sg.get("dist_gijun_pct", -999.0)) if gijun > 0 else -999.0
    dist_s = float(sg.get("dist_seryek_pct", -999.0)) if seryek > 0 else -999.0
    gate_high_broken = bool(gate_high > 0 and cur > gate_high)
    gate_high_dist = ((cur - gate_high) / gate_high * 100.0) if gate_high > 0 else -999.0

    def _line_status(line_val: float, dist_pct: float) -> str:
        if line_val <= 0:
            return "NONE"
        if dist_pct > 0.0:
            return "PASSED"
        if dist_pct >= float(prep_band_pct):
            return "PREPARING"
        return "BELOW"

    g_stat = _line_status(gijun, dist_g)
    s_stat = _line_status(seryek, dist_s)

    def _prep_bonus(dist_pct: float) -> float:
        return max(0.0, min(1.0, (dist_pct - float(prep_band_pct)) / max(abs(float(prep_band_pct)), 0.5)))

    score = 0.0
    tier = "NONE"
    tags = []
    if gate_high_broken:
        # 급등관문고가선 시원한 돌파 (+0.5% 이상이면 풀 가산)
        clean_margin = min(1.0, max(0.0, gate_high_dist / 1.5))
        score += 45.0 + 10.0 * clean_margin
        tags.append(f"일봉관문고가돌파(+{gate_high_dist:.1f}%)")
    if g_stat == "PASSED":
        score += 22.5
        tags.append("기준선돌파")
    elif g_stat == "PREPARING":
        score += 12.0 + 8.0 * _prep_bonus(dist_g)
        tags.append(f"기준선임박({dist_g:+.1f}%)")

    if s_stat == "PASSED":
        score += 22.5
        tags.append("세력선돌파")
    elif s_stat == "PREPARING":
        score += 12.0 + 8.0 * _prep_bonus(dist_s)
        tags.append(f"세력선임박({dist_s:+.1f}%)")

    if gate_high_broken and g_stat == "PASSED" and s_stat == "PASSED":
        tier = "S_TRIPLE_BREAK"
    elif gate_high_broken and (g_stat in ("PASSED", "PREPARING") or s_stat in ("PASSED", "PREPARING")):
        tier = "A_GATE_AND_PREP"
    elif gate_high_broken:
        tier = "B_GATE_HIGH_ONLY"
    elif g_stat in ("PASSED", "PREPARING") or s_stat in ("PASSED", "PREPARING"):
        tier = "C_PARTIAL"
    else:
        tier = "NONE"

    return {
        "score": round(min(100.0, score), 1),
        "tier": tier,
        "gate_high": round(gate_high, 2),
        "gijun": round(gijun, 2),
        "seryek": round(seryek, 2),
        "gate_high_broken": gate_high_broken,
        "gate_high_dist_pct": round(gate_high_dist, 2),
        "gijun_status": g_stat,
        "seryek_status": s_stat,
        "dist_gijun_pct": round(dist_g, 2) if gijun > 0 else -999.0,
        "dist_seryek_pct": round(dist_s, 2) if seryek > 0 else -999.0,
        "reason": " + ".join(tags) if tags else "일봉 5대선 미돌파",
    }


def evaluate_daily_gate_high_supply_setup(
    df_daily: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    gate_dist_min_pct: float = -5.0,
    gate_dist_max_pct: float = 5.0,
    min_supply_eok: float = 20.0,
    body_tail_ratio: float = 1.2,
    prev2_surge_mult: float = 3.0,
) -> dict:
    """
    일봉 급등관문고가선(TEMA 5-20 CrossUp 시점 고가) -5%~+5% 구간 + 당일 일봉 수급폭발 양봉 판별:
      - 수급 = (H + L + O + C) / 4 * V / 100_000_000 (억원)
      - 수급 >= 20
      - O < C
      - (C - O) > (H - C) * 1.2
      - 수급 >= (수급(1) + 수급(2)) / 2 * 3
      - 급등관문고가선 대비 현재가(종가) 이격 -5.0% ~ +5.0%
    """
    empty = {
        "passed": False,
        "reason": "일봉데이터부족",
        "bar_date": "",
        "open": 0.0,
        "high": 0.0,
        "low": 0.0,
        "close": 0.0,
        "day_ret_pct": 0.0,
        "volume": 0.0,
        "supply_eok": 0.0,
        "supply_prev1_eok": 0.0,
        "supply_prev2_eok": 0.0,
        "prev2_supply_avg_eok": 0.0,
        "supply_surge_mult": 0.0,
        "gate_high": 0.0,
        "dist_gate_high_pct": 999.0,
        "gate_cross_date": "",
        "is_today_cross": False,
        "body_to_tail": 0.0,
    }
    if df_daily is None or len(df_daily) < 25:
        return empty

    df = df_daily.copy()
    df.columns = [str(col).lower() for col in df.columns]
    for req_col in ("open", "high", "low", "close", "volume"):
        if req_col not in df.columns:
            empty["reason"] = f"필수컬럼누락:{req_col}"
            return empty

    if "date" in df.columns:
        df["date"] = df["date"].astype(str).str.replace("-", "", regex=False).str.replace("/", "", regex=False).str.strip().str[:8]
        df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    else:
        df = df.reset_index(drop=True)

    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close", "volume"]).reset_index(drop=True)
    df = df[(df["close"] > 0) & (df["open"] > 0)].reset_index(drop=True)
    if len(df) < 25:
        return empty

    if current_price is not None and float(current_price) > 0:
        cp = float(current_price)
        last_i = len(df) - 1
        df.at[last_i, "close"] = cp
        if cp > float(df.at[last_i, "high"]):
            df.at[last_i, "high"] = cp
        if cp < float(df.at[last_i, "low"]):
            df.at[last_i, "low"] = cp

    df = calculate_theme_gate_high(df, p1=5, p2=20)
    if "date" in df.columns:
        cross_dates = np.where(df["gate_cross_up"].fillna(False), df["date"], np.nan)
        gate_cross_date_s = pd.Series(cross_dates, index=df.index).ffill()
        cross_date_val = str(gate_cross_date_s.iloc[-1]) if pd.notna(gate_cross_date_s.iloc[-1]) else ""
        bar_date_val = str(df["date"].iloc[-1])
    else:
        cross_date_val = ""
        bar_date_val = ""

    supply = ((df["high"] + df["low"] + df["open"] + df["close"]) / 4.0) * df["volume"] / 100_000_000.0
    o = float(df["open"].iloc[-1])
    h = float(df["high"].iloc[-1])
    l = float(df["low"].iloc[-1])
    c = float(df["close"].iloc[-1])
    v = float(df["volume"].iloc[-1])
    prev_c = float(df["close"].iloc[-2]) if len(df) >= 2 else o
    day_ret_pct = ((c - prev_c) / prev_c * 100.0) if prev_c > 0 else 0.0

    s0 = float(supply.iloc[-1]) if pd.notna(supply.iloc[-1]) else 0.0
    s1 = float(supply.iloc[-2]) if len(supply) >= 2 and pd.notna(supply.iloc[-2]) else 0.0
    s2 = float(supply.iloc[-3]) if len(supply) >= 3 and pd.notna(supply.iloc[-3]) else 0.0
    avg_prev2 = (s1 + s2) / 2.0
    surge_mult = (s0 / avg_prev2) if avg_prev2 > 0 else 0.0

    gate_high_raw = df["theme_gate_high"].iloc[-1]
    gate_high = float(gate_high_raw) if pd.notna(gate_high_raw) else 0.0
    dist_gate = ((c - gate_high) / gate_high * 100.0) if gate_high > 0 else 999.0
    is_today_cross = bool(df["gate_cross_up"].iloc[-1])

    body = c - o
    upper_tail = max(0.0, h - c)
    body_to_tail = (body / upper_tail) if upper_tail > 0 else (99.0 if body > 0 else 0.0)

    cond_gate = bool(gate_high > 0 and (float(gate_dist_min_pct) <= dist_gate <= float(gate_dist_max_pct)))
    cond_supply = bool(s0 >= float(min_supply_eok))
    cond_bull = bool(o < c)
    cond_body = bool(cond_bull and (body > upper_tail * float(body_tail_ratio)))
    cond_surge = bool(avg_prev2 > 0 and (s0 >= avg_prev2 * float(prev2_surge_mult)))

    passed = bool(cond_gate and cond_supply and cond_bull and cond_body and cond_surge)
    fails = []
    if not cond_gate:
        fails.append("관문고가선없음" if gate_high <= 0 else f"고가선이격({dist_gate:+.2f}%)")
    if not cond_supply:
        fails.append(f"수급부족({s0:.1f}억)")
    if not cond_bull:
        fails.append("음봉/도지")
    elif not cond_body:
        fails.append(f"몸통비율({body_to_tail:.2f}x<={body_tail_ratio}x)")
    if not cond_surge:
        fails.append(f"2일수급폭증미달({surge_mult:.2f}x<{prev2_surge_mult}x)")

    return {
        "passed": passed,
        "reason": "통과" if passed else ", ".join(fails),
        "bar_date": bar_date_val,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "day_ret_pct": round(day_ret_pct, 2),
        "volume": v,
        "supply_eok": round(s0, 2),
        "supply_prev1_eok": round(s1, 2),
        "supply_prev2_eok": round(s2, 2),
        "prev2_supply_avg_eok": round(avg_prev2, 2),
        "supply_surge_mult": round(surge_mult, 2),
        "gate_high": round(gate_high, 2),
        "dist_gate_high_pct": round(dist_gate, 2),
        "gate_cross_date": cross_date_val,
        "is_today_cross": is_today_cross,
        "body_to_tail": round(body_to_tail, 2),
    }


def evaluate_daily_gate_to_gijun_setup(
    df_daily: Optional[pd.DataFrame],
    current_price: Optional[float] = None,
    min_vol_ratio_pct: float = 150.0,
    min_supply_eok: float = 20.0,
    body_tail_ratio: float = 1.2,
    require_bull: bool = True,
) -> dict:
    """
    일봉 기준 [급등관문고가선 돌파(종가 > 관문고가선) ~ 기준선 돌파전(종가 < 기준선)] +
    직전 5일 평균 거래량 대비 150% 이상 종목 판별
    """
    empty = {
        "passed": False,
        "passed_no_body": False,
        "reason": "일봉데이터부족",
        "bar_date": "",
        "open": 0.0,
        "high": 0.0,
        "low": 0.0,
        "close": 0.0,
        "day_ret_pct": 0.0,
        "volume": 0.0,
        "prev5_vol_avg": 0.0,
        "vol_ratio_5d_pct": 0.0,
        "supply_eok": 0.0,
        "gate_high": 0.0,
        "prev_gate_high": 0.0,
        "dist_gate_high_pct": 999.0,
        "gate_cross_date": "",
        "is_today_cross": False,
        "broke_gate_today": False,
        "gijun": 0.0,
        "dist_gijun_pct": 999.0,
        "body_to_tail": 0.0,
    }
    if df_daily is None or len(df_daily) < 25:
        return empty

    df = df_daily.copy()
    df.columns = [str(col).lower() for col in df.columns]
    for req_col in ("open", "high", "low", "close", "volume"):
        if req_col not in df.columns:
            empty["reason"] = f"필수컬럼누락:{req_col}"
            return empty

    if "date" in df.columns:
        df["date"] = df["date"].astype(str).str.replace("-", "", regex=False).str.replace("/", "", regex=False).str.strip().str[:8]
        df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    else:
        df = df.reset_index(drop=True)

    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close", "volume"]).reset_index(drop=True)
    df = df[(df["close"] > 0) & (df["open"] > 0)].reset_index(drop=True)
    if len(df) < 25:
        return empty

    if current_price is not None and float(current_price) > 0:
        cp = float(current_price)
        last_i = len(df) - 1
        df.at[last_i, "close"] = cp
        if cp > float(df.at[last_i, "high"]):
            df.at[last_i, "high"] = cp
        if cp < float(df.at[last_i, "low"]):
            df.at[last_i, "low"] = cp

    df = calculate_theme_gate_high(df, p1=5, p2=20)
    df = calculate_theme_gijun_line(df, p_fast=5, p_mid=20, p_slow=60)

    if "date" in df.columns:
        cross_dates = np.where(df["gate_cross_up"].fillna(False), df["date"], np.nan)
        gate_cross_date_s = pd.Series(cross_dates, index=df.index).ffill()
        cross_date_val = str(gate_cross_date_s.iloc[-1]) if pd.notna(gate_cross_date_s.iloc[-1]) else ""
        bar_date_val = str(df["date"].iloc[-1])
    else:
        cross_date_val = ""
        bar_date_val = ""

    o = float(df["open"].iloc[-1])
    h = float(df["high"].iloc[-1])
    l = float(df["low"].iloc[-1])
    c = float(df["close"].iloc[-1])
    v = float(df["volume"].iloc[-1])
    prev_c = float(df["close"].iloc[-2]) if len(df) >= 2 else o
    day_ret_pct = ((c - prev_c) / prev_c * 100.0) if prev_c > 0 else 0.0

    supply_eok = ((h + l + o + c) / 4.0) * v / 100_000_000.0
    prev_vols = df["volume"].iloc[-6:-1]
    prev5_vol_avg = float(prev_vols.mean()) if len(prev_vols) >= 1 else 0.0
    vol_ratio_5d_pct = (v / prev5_vol_avg * 100.0) if prev5_vol_avg > 0 else 0.0

    gate_high_raw = df["theme_gate_high"].iloc[-1]
    prev_gate_raw = df["theme_gate_high"].iloc[-2] if len(df) >= 2 else np.nan
    gate_high = float(gate_high_raw) if pd.notna(gate_high_raw) else 0.0
    prev_gate_high = float(prev_gate_raw) if pd.notna(prev_gate_raw) else 0.0
    gijun_raw = df["theme_gijun"].iloc[-1]
    gijun = float(gijun_raw) if pd.notna(gijun_raw) else 0.0

    dist_gate = ((c - gate_high) / gate_high * 100.0) if gate_high > 0 else 999.0
    dist_gijun = ((c - gijun) / gijun * 100.0) if gijun > 0 else 999.0
    is_today_cross = bool(df["gate_cross_up"].iloc[-1])
    broke_gate_today = bool(gate_high > 0 and prev_gate_high > 0 and prev_c <= prev_gate_high and c > gate_high)

    body = c - o
    upper_tail = max(0.0, h - c)
    body_to_tail = (body / upper_tail) if upper_tail > 0 else (99.0 if body > 0 else 0.0)

    cond_gate = bool(gate_high > 0 and c > gate_high)
    cond_gijun = bool(gijun > 0 and c < gijun)
    cond_vol = bool(prev5_vol_avg > 0 and vol_ratio_5d_pct >= float(min_vol_ratio_pct))
    cond_supply = bool(supply_eok >= float(min_supply_eok))
    cond_bull = bool((not require_bull) or (o < c))
    cond_body = bool(body_tail_ratio <= 0 or (o < c and body > upper_tail * float(body_tail_ratio)))

    passed_no_body = bool(cond_gate and cond_gijun and cond_vol and cond_supply and cond_bull)
    passed = bool(passed_no_body and cond_body)

    fails = []
    if gate_high <= 0:
        fails.append("관문고가선없음")
    elif not cond_gate:
        fails.append(f"고가선미돌파({dist_gate:+.2f}%)")
    if gijun <= 0:
        fails.append("기준선없음")
    elif not cond_gijun:
        fails.append(f"기준선이미돌파({dist_gijun:+.2f}%)")
    if not cond_vol:
        fails.append(f"5일거래량비부족({vol_ratio_5d_pct:.0f}%<{min_vol_ratio_pct:.0f}%)")
    if not cond_supply:
        fails.append(f"수급부족({supply_eok:.1f}억)")
    if not cond_bull:
        fails.append("음봉/도지")
    elif not cond_body:
        fails.append(f"몸통비율({body_to_tail:.2f}x<={body_tail_ratio}x)")

    return {
        "passed": passed,
        "passed_no_body": passed_no_body,
        "reason": "통과" if passed else ", ".join(fails),
        "bar_date": bar_date_val,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "day_ret_pct": round(day_ret_pct, 2),
        "volume": v,
        "prev5_vol_avg": round(prev5_vol_avg, 1),
        "vol_ratio_5d_pct": round(vol_ratio_5d_pct, 1),
        "supply_eok": round(supply_eok, 2),
        "gate_high": round(gate_high, 2),
        "prev_gate_high": round(prev_gate_high, 2),
        "dist_gate_high_pct": round(dist_gate, 2),
        "gate_cross_date": cross_date_val,
        "is_today_cross": is_today_cross,
        "broke_gate_today": broke_gate_today,
        "gijun": round(gijun, 2),
        "dist_gijun_pct": round(dist_gijun, 2),
        "body_to_tail": round(body_to_tail, 2),
    }



