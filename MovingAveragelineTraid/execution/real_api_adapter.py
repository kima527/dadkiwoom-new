import os
import sys
import time
import logging
from typing import Optional, Dict, Any, List
import pandas as pd
from datetime import datetime

logger = logging.getLogger(__name__)

# 진짜 실전 API를 가져오기 위한 경로 설정 (드라이브/PC 이동 시에도 100% 자동 인식되는 상대 경로)
_adapter_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
real_trading_path = os.path.join(_adapter_root, "real trading")
if real_trading_path not in sys.path:
    sys.path.append(real_trading_path)

try:
    from kiwoom_client import KiwoomRealClient
except ImportError as e:
    logger.error(f"실전 API(KiwoomRealClient)를 불러올 수 없습니다: {e}")
    sys.exit(1)

try:
    from execution.overnight_market_radar import get_overnight_market_radar, get_stock_theme_alignment_score
except ImportError:
    try:
        from overnight_market_radar import get_overnight_market_radar, get_stock_theme_alignment_score
    except ImportError:
        get_overnight_market_radar = None
        get_stock_theme_alignment_score = None

class RealAPIAdapter:
    """
    모의 API(KiwoomRESTClient)와 완전히 동일한 함수(메서드)를 제공하지만,
    내부적으로는 실전 API(KiwoomRealClient)를 호출하여 진짜 통신을 수행하는 어댑터 클래스입니다.
    """
    def __init__(self):
        logger.info("==================================================")
        logger.info(" ⚠️ [실전 연동 완료] 진짜 계좌로 매매가 전송됩니다 ⚠️")
        logger.info("==================================================")
        self.real_client = KiwoomRealClient()
        self.last_holdings_fetch_ok: bool = False
        self.last_filled_orders_fetch_ok: bool = False
        connected = False
        for attempt in range(1, 5):
            if self.real_client.test_connection():
                connected = True
                break
            if attempt < 4:
                wait_sec = attempt * 1.5
                logger.warning(f"⚠️ 실전 API 연결 테스트 실패 ({attempt}/4) ➔ {wait_sec:.1f}초 후 재시도 (일시적 502/네트워크 장애 방어)")
                time.sleep(wait_sec)
        if not connected:
            logger.error("❌ 실전 API 연결 테스트 최종 실패(4회 시도). 토큰이나 인증 설정을 확인하세요.")
            sys.exit(1)

    def extract_order_no(self, result):
        if not result:
            logger.error("❌ [키움 주문 응답 없음] result가 비어 있습니다.")
            return None
        for k, v in result.items():
            if 'ord_no' in k.lower() and str(v).strip():
                return str(v).strip()
        ret_code = result.get('return_code', '')
        ret_msg = result.get('return_msg', '')
        logger.error(f"❌ [키움 주문 거절 상세] return_code={ret_code} | return_msg={ret_msg} | 응답={result}")
        return None

    def get_cash_balance(self) -> float:
        """실제 예수금 조회"""
        try:
            return self.real_client.get_cash_balance()
        except Exception as e:
            logger.error(f"예수금 조회 에러: {e}")
            return 0.0

    def get_1m_candles(self, stock_code: str, last_n_days: int = 7, limit: int = 2400) -> pd.DataFrame:
        """실전 1분봉 데이터를 가져와서 Pandas DataFrame으로 변환 (2분봉 합성 및 TEMA 240 수렴용 최대 2400봉)"""
        try:
            raw_candles = []
            if hasattr(self.real_client, 'get_1min_candles'):
                try:
                    raw_candles = self.real_client.get_1min_candles(stock_code, last_n_days=last_n_days, limit=limit)
                except TypeError:
                    raw_candles = self.real_client.get_1min_candles(stock_code, last_n_days=min(5, last_n_days))
            elif hasattr(self.real_client, '_fetch_minute_candles'):
                raw_candles = self.real_client._fetch_minute_candles(stock_code, tic_scope="1", last_n_days=last_n_days, limit=limit)
            return self._convert_raw_candles_to_df(raw_candles, stock_code, "1분봉")
        except Exception as e:
            logger.error(f"1분봉 변환 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    @staticmethod
    def resample_1m_to_2m(df_1m: Optional[pd.DataFrame]) -> pd.DataFrame:
        """1분봉 DataFrame을 정확한 짝수분 경계(08:00, 09:00, 15:40 기준) 2분봉 OHLCV로 합성"""
        if df_1m is None or df_1m.empty:
            return pd.DataFrame()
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

    def get_2m_candles(self, stock_code: str, df_1m_preloaded: Optional[pd.DataFrame] = None) -> pd.DataFrame:
        """실전 2분봉 데이터를 반환합니다. (2분봉 직접 지원 불가·부족 시 1분봉 2400봉 ➔ 1200개 2분봉 정확 합성)"""
        try:
            df = pd.DataFrame()
            if getattr(self.real_client, "_tic2_supported", None) is not False:
                raw_candles = []
                if hasattr(self.real_client, 'get_2min_candles'):
                    try:
                        raw_candles = self.real_client.get_2min_candles(stock_code, last_n_days=7, limit=1500)
                    except TypeError:
                        raw_candles = self.real_client.get_2min_candles(stock_code, last_n_days=4)
                df_raw2 = self._convert_raw_candles_to_df(raw_candles, stock_code, "2분봉") if raw_candles else pd.DataFrame()
                if not df_raw2.empty and len(df_raw2) >= 20 and isinstance(df_raw2.index, pd.DatetimeIndex):
                    diffs = df_raw2.index.to_series().diff().dt.total_seconds().dropna()
                    if not diffs.empty and float(diffs.median()) >= 100.0:
                        df = df_raw2

            if df.empty or len(df) < 20:
                df_1m = df_1m_preloaded if (isinstance(df_1m_preloaded, pd.DataFrame) and not df_1m_preloaded.empty) else self.get_1m_candles(stock_code)
                if isinstance(df_1m, pd.DataFrame) and not df_1m.empty:
                    df = self.resample_1m_to_2m(df_1m)
            return df
        except Exception as e:
            logger.error(f"2분봉 변환 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def get_15m_candles(self, stock_code: str) -> pd.DataFrame:
        """실전 15분봉 데이터를 가져와서 trading_bot이 쓰는 Pandas DataFrame으로 변환"""
        try:
            raw_candles = self.real_client.get_15min_candles(stock_code, last_n_days=14)
            
            if not raw_candles:
                return pd.DataFrame()
                
            df = pd.DataFrame(raw_candles)
            df.columns = [col.lower() for col in df.columns]
            
            # 최신순(미래->과거)으로 오는 데이터를 과거->현재순으로 뒤집기
            df = df.iloc[::-1].reset_index(drop=True)
            
            if 'time' in df.columns:
                # 키움 API: "2026-08-01 09:15:00" 형태 문자열 → datetime 변환
                df['time'] = pd.to_datetime(df['time'], errors='coerce')
                df.set_index('time', inplace=True)
                df.sort_index(inplace=True)  # ★ 시간순 정렬 보장 (WMA/shift 계산 필수)
                
            for col in ['open', 'high', 'low', 'close', 'volume']:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce')
            
            # date 컬럼은 전략 계산에 불필요하므로 제거
            if 'date' in df.columns:
                df.drop(columns=['date'], inplace=True)
                    
            return df
        except Exception as e:
            logger.error(f"15분봉 변환 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def _convert_raw_candles_to_df(self, raw_candles: list, stock_code: str, label: str) -> pd.DataFrame:
        """분봉·틱·일봉 데이터(dict 리스트)를 과거→현재 오름차순 DataFrame으로 변환하는 공통 메서드"""
        try:
            if not raw_candles:
                return pd.DataFrame()

            df = pd.DataFrame(raw_candles)
            df.columns = [col.lower() for col in df.columns]

            if 'time' in df.columns:
                df['time'] = pd.to_datetime(df['time'], errors='coerce')
                df = df.dropna(subset=['time']).reset_index(drop=True)
                if df.empty:
                    return pd.DataFrame()

                # 이미 과거→현재 오름차순이면 절대 뒤집거나 재정렬하지 않음 (동일 초 120틱 순서 100% 보존)
                if not df['time'].is_monotonic_increasing:
                    if df['time'].is_monotonic_decreasing:
                        df = df.iloc[::-1].reset_index(drop=True)
                    else:
                        df = df.sort_values('time', kind='mergesort').reset_index(drop=True)
                df.set_index('time', inplace=True)
            elif 'date' in df.columns:
                d_parsed = pd.to_datetime(df['date'], errors='coerce')
                if d_parsed.notna().all() and not d_parsed.is_monotonic_increasing:
                    if d_parsed.is_monotonic_decreasing:
                        df = df.iloc[::-1].reset_index(drop=True)
                    else:
                        df = df.assign(_d_sort=d_parsed).sort_values('_d_sort', kind='mergesort').drop(columns=['_d_sort']).reset_index(drop=True)
            else:
                df = df.iloc[::-1].reset_index(drop=True)

            for col in ['open', 'high', 'low', 'close', 'volume']:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce')

            if 'date' in df.columns:
                df.drop(columns=['date'], inplace=True)

            return df
        except Exception as e:
            logger.error(f"{label} 변환 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def get_daily_candles(self, stock_code: str) -> pd.DataFrame:
        """실전 일봉 데이터를 가져와서 DataFrame으로 변환"""
        try:
            # _get_data_code를 쓰지 않아도 일봉은 보통 종목코드 원형으로 조회 가능
            clean_code = stock_code.replace('_AL', '').replace('_NX', '').strip()
            if clean_code.startswith('A') and len(clean_code) == 7:
                clean_code = clean_code[1:]
                
            base_dt = datetime.now().strftime('%Y%m%d')
            result = self.real_client.chart_api.stock_daily_chart_request_ka10081(
                stk_cd=clean_code,
                base_dt=base_dt,
                upd_stkpc_tp='1'
            )
            
            if not result or "stk_dt_pole_chart_qry" not in result:
                return pd.DataFrame()
                
            raw_candles = result["stk_dt_pole_chart_qry"]
            if not raw_candles:
                return pd.DataFrame()
                
            parsed_candles = []
            for item in raw_candles:
                dt_str = item.get("dt", "").strip()
                if not dt_str:
                    continue
                try:
                    close_prc = abs(float(item.get("cur_prc", 0.0)))
                    open_prc = abs(float(item.get("open_pric", 0.0)))
                    high_prc = abs(float(item.get("high_pric", 0.0)))
                    low_prc = abs(float(item.get("low_pric", 0.0)))
                    volume = int(item.get("trde_qty", 0))
                    trde_prica = abs(float(item.get("trde_prica", 0.0) or 0.0))
                except (ValueError, TypeError):
                    continue
                    
                parsed_candles.append({
                    "date": dt_str,
                    "open": open_prc,
                    "high": high_prc,
                    "low": low_prc,
                    "close": close_prc,
                    "volume": volume,
                    "trde_prica": trde_prica if trde_prica > 0 else (close_prc * volume) / 1_000_000.0,
                })
                
            # 최신 데이터가 맨 뒤로 오도록 정렬
            parsed_candles.sort(key=lambda x: x["date"])
            df = pd.DataFrame(parsed_candles)
            return df
            
        except Exception as e:
            logger.error(f"일봉 변환 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def get_5m_candles(self, stock_code: str, last_n_days: int = 15, limit: int = 1200) -> pd.DataFrame:
        """실전 5분봉 데이터를 가져와서 Pandas DataFrame으로 변환 (부족 시 1분봉 리샘플링 보강)"""
        try:
            raw_candles = []
            if hasattr(self.real_client, 'get_5min_candles'):
                try:
                    raw_candles = self.real_client.get_5min_candles(stock_code, last_n_days=last_n_days, limit=limit)
                except TypeError:
                    raw_candles = self.real_client.get_5min_candles(stock_code, last_n_days=last_n_days)
            elif hasattr(self.real_client, '_fetch_minute_candles'):
                raw_candles = self.real_client._fetch_minute_candles(
                    stock_code, tic_scope="5", last_n_days=last_n_days, limit=limit
                )
            df = self._convert_raw_candles_to_df(raw_candles, stock_code, "5분봉") if raw_candles else pd.DataFrame()
            if df.empty or len(df) < 120:
                df_1m = self.get_1m_candles(stock_code, last_n_days=max(10, last_n_days), limit=2400)
                if isinstance(df_1m, pd.DataFrame) and not df_1m.empty:
                    src = df_1m.copy()
                    if not isinstance(src.index, pd.DatetimeIndex):
                        t_col = 'time' if 'time' in src.columns else ('datetime' if 'datetime' in src.columns else None)
                        if t_col is not None:
                            src[t_col] = pd.to_datetime(src[t_col], errors='coerce')
                            src = src.dropna(subset=[t_col]).set_index(t_col)
                    if isinstance(src.index, pd.DatetimeIndex) and not src.empty:
                        src = src.sort_index()
                        agg_spec = {'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last'}
                        if 'volume' in src.columns:
                            agg_spec['volume'] = 'sum'
                        df_res = src.resample('5min').agg(agg_spec).dropna(subset=['close'])
                        if len(df_res) > len(df):
                            df = df_res
            return df
        except Exception as e:
            logger.error(f"5분봉 변환 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def get_3m_candles(self, stock_code: str) -> pd.DataFrame:
        """실전 3분봉 데이터를 가져와서 Pandas DataFrame으로 변환 (TEMA 60·120·240 HTS 정합용 2400봉 확보)"""
        try:
            raw_candles = []
            if hasattr(self.real_client, 'get_3min_candles'):
                try:
                    raw_candles = self.real_client.get_3min_candles(stock_code, last_n_days=30, limit=2400)
                except TypeError:
                    raw_candles = self.real_client.get_3min_candles(stock_code, last_n_days=30)
            elif hasattr(self.real_client, '_fetch_minute_candles'):
                raw_candles = self.real_client._fetch_minute_candles(stock_code, tic_scope="3", last_n_days=30, limit=2400)
            return self._convert_raw_candles_to_df(raw_candles, stock_code, "3분봉")
        except Exception as e:
            logger.error(f"3분봉 조회 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def get_30m_candles(self, stock_code: str) -> pd.DataFrame:
        """실전 30분봉 데이터를 가져와서 Pandas DataFrame으로 변환 (SMA260 계산을 위해 30일치 조회)"""
        try:
            raw_candles = self.real_client._fetch_minute_candles(stock_code, tic_scope="30", last_n_days=30) if hasattr(self.real_client, '_fetch_minute_candles') else []
            if not raw_candles and hasattr(self.real_client, 'get_30min_candles'):
                raw_candles = self.real_client.get_30min_candles(stock_code, last_n_days=30)
            return self._convert_raw_candles_to_df(raw_candles, stock_code, "30분봉")
        except Exception as e:
            logger.error(f"30분봉 조회 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def get_60m_candles(self, stock_code: str, limit: int = 900) -> pd.DataFrame:
        """실전 60분봉 데이터를 가져와서 Pandas DataFrame으로 변환 (opt10080/ka10080 기본 900봉 전체 사용 · HTS 차트 일치)"""
        try:
            raw_candles = []
            if hasattr(self.real_client, '_fetch_minute_candles'):
                raw_candles = self.real_client._fetch_minute_candles(
                    stock_code, tic_scope="60", last_n_days=0, limit=limit
                )
            elif hasattr(self.real_client, 'get_60min_candles'):
                raw_candles = self.real_client.get_60min_candles(stock_code, last_n_days=30)

            df = self._convert_raw_candles_to_df(raw_candles, stock_code, "60분봉") if raw_candles else pd.DataFrame()

            # 직접 조회가 부족할 경우 30분봉 데이터를 60분봉으로 리샘플링하여 안전 합성
            if df.empty or len(df) < 10:
                df_30m = self.get_30m_candles(stock_code)
                if not df_30m.empty and len(df_30m) >= 2:
                    df = df_30m.resample('60min').agg({
                        'open': 'first',
                        'high': 'max',
                        'low': 'min',
                        'close': 'last',
                        'volume': 'sum'
                    }).dropna()
            return df
        except Exception as e:
            logger.error(f"60분봉 조회 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def get_current_price(self, stock_code: str) -> float:
        """현재가 조회 (계좌 잔고 캐시 우선)"""
        try:
            holdings = self.get_account_holdings()
            clean_code = stock_code.replace('_AL', '').replace('_NX', '').lstrip('A').strip()
            if clean_code in holdings and holdings[clean_code].get('current_price', 0) > 0:
                return float(holdings[clean_code]['current_price'])
        except Exception as e:
            logger.debug(f"현재가 조회 에러 ({stock_code}): {e}")
        return 0.0

    def get_10m_candles(self, stock_code: str) -> pd.DataFrame:
        """실전 10분봉 데이터를 가져와서 Pandas DataFrame으로 변환 (TEMA 15·30·60·120 HTS 정합용 1500봉 확보)"""
        try:
            raw_candles = []
            if hasattr(self.real_client, 'get_10min_candles'):
                raw_candles = self.real_client.get_10min_candles(stock_code, last_n_days=60, limit=1500)
            elif hasattr(self.real_client, '_fetch_minute_candles'):
                raw_candles = self.real_client._fetch_minute_candles(stock_code, tic_scope="10", last_n_days=60, limit=1500)
            return self._convert_raw_candles_to_df(raw_candles, stock_code, "10분봉")
        except Exception as e:
            logger.error(f"10분봉 데이터 조회 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def get_last_minute_fetch_ts(self, stock_code: str, tic_scope: str = "10") -> float:
        try:
            if hasattr(self.real_client, "get_last_minute_fetch_ts"):
                return float(self.real_client.get_last_minute_fetch_ts(stock_code, tic_scope=tic_scope))
        except Exception:
            pass
        return 0.0

    def get_120t_candles(self, stock_code: str) -> pd.DataFrame:
        """실전 120틱 데이터를 가져와서 Pandas DataFrame으로 변환 (TEMA 15·30·60·120 HTS 정합용 1800봉 확보)"""
        try:
            # TEMA(120) 3중 EMA 완전 수렴 및 15/30선 실차트 일치를 위해 연속조회 포함 1800봉 요청
            raw_candles = self.real_client.get_tick_data(stock_code, tick_unit="120", limit=1800)
            return self._convert_raw_candles_to_df(raw_candles, stock_code, "120틱")
        except Exception as e:
            logger.error(f"120틱 데이터 조회 에러 ({stock_code}): {e}")
            return pd.DataFrame()

    def get_last_tick_fetch_ts(self, stock_code: str, tick_unit: str = "120") -> float:
        try:
            if hasattr(self.real_client, "get_last_tick_fetch_ts"):
                return float(self.real_client.get_last_tick_fetch_ts(stock_code, tick_unit=tick_unit))
        except Exception:
            pass
        return 0.0

    def get_tick_data(self, stock_code: str) -> list:
        try:
            return self.real_client.get_tick_data(stock_code, tick_unit="1", limit=30)
        except Exception as e:
            logger.error(f"틱 데이터 조회 에러 ({stock_code}): {e}")
            return []

    def get_recent_ticks_ka10003(self, stock_code: str, limit: int = 80) -> list:
        """웹소켓 편입 초기 체결강도 RVP 워밍업용 ka10003 최근 체결 내역 1회 조회"""
        try:
            if hasattr(self.real_client, "get_recent_ticks_ka10003"):
                return self.real_client.get_recent_ticks_ka10003(stock_code, limit=limit)
        except Exception as e:
            logger.debug(f"ka10003 틱 워밍업 조회 에러 ({stock_code}): {e}")
        return []

    def calculate_momentum(self, stock_code: str) -> float:
        """체결 가속도 (모의 로직과 동일하게 유지하거나 실전 틱 활용)"""
        ticks = self.get_tick_data(stock_code)
        if not ticks:
            return 1.0
        total_vol = sum(float(t.get('volume', 0) or t.get('cnt', 0)) for t in ticks)
        return float(total_vol) / 1000.0

    def get_tick_size(self, price: float) -> int:
        if price < 2000: return 1
        elif price < 5000: return 5
        elif price < 20000: return 10
        elif price < 50000: return 50
        elif price < 200000: return 100
        elif price < 500000: return 500
        else: return 1000

    def calculate_safety_zone(self, stock_code: str, sma20_price: float) -> float:
        """안전마진 매수호가 산출 (틱 호가 보정)"""
        target_price = sma20_price
        ticks = self.get_tick_data(stock_code)
        if ticks:
            try:
                recent_low = min(float(t.get('price', t.get('close', sma20_price))) for t in ticks)
                target_price = max(recent_low * 0.99, sma20_price)
            except Exception as e:
                logger.error(f"안전마진 매수호가 산출 에러: {e}")
                pass
        tick_size = self.get_tick_size(target_price)
        return float((int(target_price) // tick_size) * tick_size)

    def get_orderable_cash_100pct(self) -> float:
        """미수(신용) 없는 현금 100% 주문가능금액(kt00001 '100stk_ord_alow_amt') 조회"""
        try:
            if hasattr(self.real_client, "get_orderable_cash_100pct"):
                return float(self.real_client.get_orderable_cash_100pct() or 0.0)
        except Exception as e:
            logger.error(f"주문가능현금 조회 에러: {e}")
        return 0.0

    def place_buy_order(self, stock_code: str, qty: int, price: float, order_type: str = "00", exchange_override: Optional[str] = None):
        """실전 매수 주문"""
        logger.info(f"🚀 [실전 매수 쏨!] 종목:{stock_code}, 수량:{qty}, 단가:{price}, 타입:{order_type}, 거래소:{exchange_override or 'AUTO'}")
        result = self.real_client.place_buy_order(stock_code, qty, price=price, order_type=order_type, exchange_override=exchange_override)
        return self.extract_order_no(result)

    def place_sell_order(self, stock_code: str, qty: int, price: float, order_type: str = "00", exchange_override: Optional[str] = None):
        """실전 매도 주문"""
        logger.info(f"🚨 [실전 매도 쏨!] 종목:{stock_code}, 수량:{qty}, 단가:{price}, 타입:{order_type}, 거래소:{exchange_override or 'AUTO'}")
        result = self.real_client.place_sell_order(stock_code, qty, price=price, order_type=order_type, exchange_override=exchange_override)
        return self.extract_order_no(result)

    def get_account_holdings(self) -> dict:
        """실전 계좌 잔고 리스트를 봇이 원하는 dict 형태로 변환 (API 실패 시 last_holdings_fetch_ok=False 유지)"""
        holdings_dict = {}
        self.last_holdings_fetch_ok = False
        try:
            holdings = self.real_client.get_holdings()
            client_ok = getattr(self.real_client, "_last_holdings_ok", True)
            if holdings is None or not client_ok:
                logger.error("잔고 조회 실패 (API 오류/502 등) — 빈 잔고(0주) 오인 방지를 위해 실패 상태 유지")
                return {}
            for h in holdings:
                raw_c = str(h.get('code', '') or '').replace('_AL', '').replace('_NX', '').lstrip('A').strip()
                code = raw_c.zfill(6) if raw_c.isdigit() and len(raw_c) < 6 else raw_c
                if code:
                    holdings_dict[code] = {
                        'name': str(h.get('name', '')).strip(),
                        'qty': int(h.get('quantity', h.get('qty', 0))),
                        'buy_price': float(h.get('buy_price', 0)),
                        'current_price': float(h.get('current_price', 0)),
                        'return_rate': float(h.get('return_rate', 0.0))
                    }
            self.last_holdings_fetch_ok = True
        except Exception as e:
            logger.error(f"잔고 조회 에러: {e}")
        return holdings_dict

    def get_today_filled_orders(self) -> list:
        """실전 계좌의 당일 전체 체결 내역 조회"""
        self.last_filled_orders_fetch_ok = False
        try:
            if hasattr(self.real_client, "get_today_filled_orders"):
                orders = self.real_client.get_today_filled_orders()
                client_ok = getattr(self.real_client, "_last_filled_orders_ok", orders is not None)
                if orders is not None and client_ok:
                    self.last_filled_orders_fetch_ok = True
                    return orders
        except Exception as e:
            logger.error(f"당일 체결 내역 조회 에러: {e}")
        return []

    def get_unexecuted_orders(self) -> list:
        """실전 미체결 주문 목록 조회"""
        try:
            unfilled = self.real_client.get_unfilled_orders()
            res = []
            for u in unfilled:
                code = str(u.get('code', '')).replace('_AL', '').replace('_NX', '').lstrip('A').strip()
                if code:
                    res.append({
                        'stock_code': code,
                        'order_no': u.get('order_no', ''),
                        'side': u.get('side', ''),
                        'unfilled_qty': u.get('unfilled_qty', 0)
                    })
            return res
        except Exception as e:
            logger.error(f"미체결 주문 목록 조회 에러: {e}")
            return []

    def cancel_order(self, order_no: str, stock_code: str, qty: int, exchange_override: Optional[str] = None):
        """실전 매수/매도 주문 취소"""
        logger.info(f"취소 주문 전송: {order_no} ({stock_code})")
        return self.real_client.cancel_order(order_no, stock_code, qty, exchange_override=exchange_override)

    # 테마나 종목 이름 등은 기존 모의 스크립트 그대로 유지 (또는 실전 API 기능 사용)
    def get_stock_name(self, stock_code: str) -> str:
        try:
            return self.real_client.get_stock_name(stock_code)
        except Exception as e:
            logger.error(f"종목명 조회 에러 ({stock_code}): {e}")
            return f"Stock_{stock_code}"

    def get_investor_net_buy(self, stock_code: str, date: Optional[str] = None) -> Dict[str, int]:
        """
        종목별 투자자(외국인·기관·개인·프로그램) 당일 순매수(ka10059, 백만원 단위 int) 조회.
        예외/빈 응답 시 4개 필드 모두 0을 반환합니다.
        """
        empty = {
            "foreign_net_buy_krw_m": 0,
            "inst_net_buy_krw_m": 0,
            "retail_net_buy_krw_m": 0,
            "program_net_buy_krw_m": 0,
        }
        try:
            if hasattr(self.real_client, "get_investor_net_buy"):
                res = self.real_client.get_investor_net_buy(stock_code, date=date)
                if isinstance(res, dict):
                    return {k: int(res.get(k, 0) or 0) for k in empty}
        except Exception as e:
            logger.debug(f"투자자별 순매수 조회 에러 ({stock_code}): {e}")
        return empty

    def get_market_cap(self, stock_code: str) -> float:
        """
        종목의 시가총액(원 단위)을 조회합니다. (캐시 활용)
        Kiwoom basic_stock_information_request_ka10001의 'mac' 필드는 '억원' 단위.
        """
        if not hasattr(self, '_market_cap_cache'):
            self._market_cap_cache = {}

        code = stock_code.replace("_AL", "").replace("_NX", "").lstrip("A").strip()
        if code in self._market_cap_cache:
            return self._market_cap_cache[code]

        try:
            res = self.real_client.stock_info_api.basic_stock_information_request_ka10001(stock_code=code)
            if res and 'mac' in res:
                mac_val = str(res['mac']).replace(',', '').replace('+', '').replace('-', '').strip()
                if mac_val.isdigit():
                    # 억원 -> 원 변환 (1억원 = 100,000,000원)
                    cap_won = float(mac_val) * 100_000_000.0
                    self._market_cap_cache[code] = cap_won
                    return cap_won
        except Exception as e:
            logger.debug(f"시가총액 조회 에러 ({stock_code}): {e}")

        return 0.0

    def get_stock_credit_info(self, stock_code: str) -> dict:
        """
        종목의 신용 정보(신용비율, 신용한도초과 여부)를 조회합니다. (캐시 활용)
        """
        if not hasattr(self, '_credit_info_cache'):
            self._credit_info_cache = {}

        code = stock_code.replace("_AL", "").replace("_NX", "").lstrip("A").strip()
        if code in self._credit_info_cache:
            return self._credit_info_cache[code]

        res_info = {'code': code, 'crd_rt': 0.0, 'is_limit_exceeded': False, 'margin_status': '정상'}
        try:
            res = self.real_client.stock_info_api.basic_stock_information_request_ka10001(stock_code=code)
            if res and res.get('return_code') == 0:
                crd_str = str(res.get('crd_rt', '0.0')).replace('+', '').replace('-', '').strip()
                crd_val = float(crd_str) if crd_str else 0.0
                res_info['crd_rt'] = crd_val

                state_str = str(res.get('stk_state', '')) + str(res.get('return_msg', ''))
                if crd_val >= 10.0 or '신용한도초과' in state_str or '신용불가' in state_str:
                    res_info['is_limit_exceeded'] = True
                    res_info['margin_status'] = '신용한도초과'

                self._credit_info_cache[code] = res_info
                return res_info
        except Exception as e:
            logger.debug(f"신용정보 조회 에러 ({stock_code}): {e}")

        self._credit_info_cache[code] = res_info
        return res_info

    def is_credit_limit_exceeded(self, stock_code: str) -> bool:
        """종목의 신용 한도 초과 여부를 반환합니다."""
        info = self.get_stock_credit_info(stock_code)
        return info.get('is_limit_exceeded', False)

    def get_stock_market_type(self, stock_code: str) -> str:
        """
        종목의 소속 시장('KOSPI' 또는 'KOSDAQ')을 조회하여 반환합니다. (영구 메모리 캐시 활용)
        - 키움 ka10100 API의 marketCode('0': 거래소/코스피, '10': 코스닥) 및 marketName 기준
        """
        if not hasattr(self, '_market_type_cache'):
            self._market_type_cache = {}

        code = stock_code.replace("_AL", "").replace("_NX", "").lstrip("A").strip()
        if code in self._market_type_cache:
            return self._market_type_cache[code]

        market_type = "KOSDAQ"  # 개별 테마주 기본값
        try:
            res = self.real_client.stock_info_api.stock_information_inquiry_request_ka10100(stock_code=code)
            if res and isinstance(res, dict):
                m_code = str(res.get('marketCode', '')).strip()
                m_name = str(res.get('marketName', '')).strip()
                if m_code == '10' or '코스닥' in m_name:
                    market_type = "KOSDAQ"
                elif m_code == '0' or '거래소' in m_name or '코스피' in m_name:
                    market_type = "KOSPI"
                self._market_type_cache[code] = market_type
                return market_type
        except Exception as e:
            logger.debug(f"소속 시장 조회 에러 ({stock_code}): {e}")

        return market_type

    def _parse_nxt_overnight_basket(self, label: str, nx_codes: list[str], is_premarket: bool = True) -> dict:
        """
        🌅 [08:00~08:50 NXT 프리마켓 & 15:40~20:00 애프터마켓 전용: 야간선물 연동 실시간 대표지수 바스켓 파서]
        - KRX 상장 ETF(069500, 229200 등)는 09:00 정규장 전까지 거래되지 않아 전일 종가(0.00%)에 멈춰 있는 맹점을 해결합니다.
        - 08:00 프리마켓 개장과 동시에 전거래일 야간 코스피200선물·야간 코스닥150선물 마감 방향이 100% 직결 반영되는
          NXT 시총 최상위 대표주 바스켓(_NX 실시간 시세)을 통해 프리마켓/애프터마켓 시장 온도를 정밀 판독합니다.
        """
        session_tag = "야간선물·프리" if is_premarket else "NXT애프터"
        default_state = {
            'label': label,
            'flu_rt': 0.0,
            'intraday_chg_pct': 0.0,
            'drawdown_from_high_pct': 0.0,
            'is_bull_candle': True,
            'regime': 'NORMAL_BULL',
            'badge': f'🟢{session_tag}정상',
            'reason': '정상 흐름',
            'fetch_ok': False,
        }

        def _clean_float(val, abs_val=False):
            if val is None:
                return 0.0
            s = str(val).replace(',', '').strip()
            if not s:
                return 0.0
            try:
                v = float(s)
                return abs(v) if abs_val else v
            except Exception:
                return 0.0

        flu_list = []
        intra_list = []
        dd_list = []

        for c in nx_codes:
            try:
                r = self.real_client.stock_info_api.basic_stock_information_request_ka10001(stock_code=c)
                if not r or not isinstance(r, dict):
                    continue
                f_rt = _clean_float(r.get('flu_rt', 0.0))
                cur_p = _clean_float(r.get('cur_prc', 0.0), abs_val=True)
                open_p = _clean_float(r.get('open_pric', 0.0), abs_val=True)
                high_p = _clean_float(r.get('high_pric', 0.0), abs_val=True)

                if cur_p > 0:
                    flu_list.append(f_rt)
                    if open_p > 0:
                        intra_list.append(((cur_p - open_p) / open_p) * 100.0)
                    if high_p > 0 and high_p >= cur_p:
                        dd_list.append(((high_p - cur_p) / high_p) * 100.0)
                time.sleep(0.05)
            except Exception:
                continue

        if not flu_list:
            return default_state

        flu_rt = round(sum(flu_list) / len(flu_list), 2)
        intraday_chg_pct = round(sum(intra_list) / len(intra_list), 2) if intra_list else 0.0
        drawdown_from_high_pct = round(sum(dd_list) / len(dd_list), 2) if dd_list else 0.0
        is_bull_candle = (intraday_chg_pct >= -0.05)

        # 🌐 [글로벌 선행 지수 & 증권플러스 2612 야간선물 레이더 연동]:
        # 코스피 종목 ➔ 코스피200 선물 2612, 코스닥 종목 ➔ 코스닥150선물 2612 1:1 분리 연동!
        global_radar = None
        if get_overnight_market_radar:
            try:
                global_radar = get_overnight_market_radar()
            except Exception:
                pass

        if "코스닥" in label:
            target_fut = global_radar.get('kosdaq_fut', {}) if global_radar else {}
            fut_name = "코스닥150선물 2612"
            global_aux_pct = global_radar.get('ixic_pct', 0.0) if global_radar else 0.0
        else:
            target_fut = global_radar.get('kospi_fut', {}) if global_radar else {}
            fut_name = "코스피200 선물 2612"
            global_aux_pct = global_radar.get('sox_pct', 0.0) if global_radar else 0.0

        fut_pct = float(target_fut.get('flu_pct', 0.0) or 0.0)
        radar_regime = str(target_fut.get('regime', 'NORMAL_BULL'))

        # 🌅 [야간선물 2612 & 프리마켓 바스켓 융합 4단계 날씨 판정]:
        # 🔴 4단계 (CRASH_LOCK - 야간선물 폭락 프리마켓 서킷브레이커):
        if (
            radar_regime == "CRASH_LOCK"
            or flu_rt <= -1.50
            or (flu_rt <= -1.00 and intraday_chg_pct <= -0.30)
            or (drawdown_from_high_pct >= 1.50 and flu_rt < 0.0)
        ):
            regime = "CRASH_LOCK"
            badge = f"🔴{session_tag}폭락잠금(바스켓 {flu_rt:+.2f}% | 선물 {fut_pct:+.2f}%)"
            reason = (
                f"{fut_name}({session_tag}) 급락(바스켓 {flu_rt:+.2f}%, 야간선물 {fut_pct:+.2f}%, 글로벌보조 {global_aux_pct:+.2f}%) "
                f"➔ 프리마켓 신규매수 잠금(09:00 정규장 투매 소화 대기)"
            )
        # 🟡 3단계 (CAUTION_DEFENSE - 야간선물 하락 주의 / 역행 대장주 초엄격 선별):
        elif (
            radar_regime == "CAUTION_DEFENSE"
            or flu_rt <= -0.70
            or intraday_chg_pct <= -0.40
            or drawdown_from_high_pct >= 1.00
        ):
            regime = "CAUTION_DEFENSE"
            badge = f"🟡{session_tag}하락방어(바스켓 {flu_rt:+.2f}% | 선물 {fut_pct:+.2f}%)"
            reason = (
                f"{fut_name}({session_tag}) 약세(바스켓 {flu_rt:+.2f}%, 야간선물 {fut_pct:+.2f}%) "
                f"➔ 노란선 단순줍기 금지 & 야간선물 역행 검정점선 돌파 대장주(78점+)만 허용"
            )
        # 🔥 1단계 (STRONG_BULL - 야간선물 강세장 / 프리마켓 공격적 선취매):
        elif (
            radar_regime == "STRONG_BULL"
            or (flu_rt >= 0.50 and intraday_chg_pct >= -0.15)
            or (global_aux_pct >= 1.50 and flu_rt >= 0.20)
        ):
            regime = "STRONG_BULL"
            badge = f"🔥{session_tag}강세(바스켓 {flu_rt:+.2f}% | 선물 {fut_pct:+.2f}%)"
            reason = f"{fut_name}({session_tag}) 강세(바스켓 {flu_rt:+.2f}%, 야간선물 {fut_pct:+.2f}%, 글로벌보조 {global_aux_pct:+.2f}%) ➔ 프리마켓 노란선 1차·검정점선 2차 적극 선취매"
        # 🟢 2단계 (NORMAL_BULL - 야간선물 보합/정상장):
        else:
            regime = "NORMAL_BULL"
            badge = f"🟢{session_tag}보합/정상(바스켓 {flu_rt:+.2f}%)"
            reason = f"{fut_name}({session_tag}) 양호({flu_rt:+.2f}%, 시가대비 {intraday_chg_pct:+.2f}%) ➔ 정석 파동 매매 가동"

        return {
            'label': label,
            'flu_rt': flu_rt,
            'intraday_chg_pct': intraday_chg_pct,
            'drawdown_from_high_pct': drawdown_from_high_pct,
            'is_bull_candle': is_bull_candle,
            'regime': regime,
            'badge': badge,
            'reason': reason,
            'fetch_ok': True,
        }

    def _parse_futures_benchmark(self, label: str, long_code: str, inv_code: str, nx_basket: Optional[list[str]] = None) -> dict:
        """
        코스피200 선물(F-KOSPI200) / 코스닥150 선물(F-KOSDAQ150) 실시간 상태 파싱:
        - [08:00~09:00 프리마켓 & 15:40~20:00 애프터마켓]: KRX ETF 미개장 시간대이므로
          전거래일 야간선물 마감 방향이 직결 반영되는 NXT 실시간 대표주 바스켓(_NX)으로 판독!
        - [09:00~15:30 KRX 정규장]: 정방향 지수/선물 ETF(long_code)와 순수 선물지수 1:1 인버스 ETF(inv_code)를 교차 검증하여
          4단계 시장 날씨(STRONG_BULL / NORMAL_BULL / CAUTION_DEFENSE / CRASH_LOCK)를 판정합니다.
        """
        now_t = datetime.now().time()
        from datetime import time as dtime
        is_premarket_time = (dtime(8, 0, 0) <= now_t < dtime(9, 0, 0))
        is_aftermarket_time = (dtime(15, 40, 0) <= now_t < dtime(20, 0, 0))

        if (is_premarket_time or is_aftermarket_time) and nx_basket:
            return self._parse_nxt_overnight_basket(label, nx_basket, is_premarket=is_premarket_time)

        default_state = {
            'label': label,
            'flu_rt': 0.0,
            'intraday_chg_pct': 0.0,
            'drawdown_from_high_pct': 0.0,
            'is_bull_candle': True,
            'regime': 'NORMAL_BULL',
            'badge': '🟢정상',
            'reason': '정상 흐름',
            'fetch_ok': False,
        }
        try:
            r_long = self.real_client.stock_info_api.basic_stock_information_request_ka10001(stock_code=long_code)
            r_inv = self.real_client.stock_info_api.basic_stock_information_request_ka10001(stock_code=inv_code)

            def _clean_float(val, abs_val=False):
                if val is None:
                    return 0.0
                s = str(val).replace(',', '').strip()
                if not s:
                    return 0.0
                v = float(s)
                return abs(v) if abs_val else v

            # 1) 순수 선물지수(F-KOSPI200: 114800 / F-KOSDAQ150: 251340) 역산값 및 정방향(069500 / 229200) 결합
            long_flu = _clean_float(r_long.get('flu_rt', 0.0)) if r_long else 0.0
            inv_flu = _clean_float(r_inv.get('flu_rt', 0.0)) if r_inv else 0.0

            # 선물 등락률: 선물지수 1:1 추종 인버스(-inv_flu)와 대표지수(long_flu) 평균(일방 누락 시 유효값 사용)
            if inv_flu != 0.0 and long_flu != 0.0:
                flu_rt = round(((-inv_flu) + long_flu) / 2.0, 2)
            elif inv_flu != 0.0:
                flu_rt = round(-inv_flu, 2)
            else:
                flu_rt = round(long_flu, 2)

            # 만약 09:00 직후 등 ETF 시세가 아직 0.00%일 경우 NXT 대표 바스켓으로 즉시 보완
            if flu_rt == 0.0 and nx_basket:
                return self._parse_nxt_overnight_basket(label, nx_basket, is_premarket=False)

            cur_p = _clean_float(r_long.get('cur_prc', 0.0), abs_val=True) if r_long else 0.0
            open_p = _clean_float(r_long.get('open_pric', 0.0), abs_val=True) if r_long else 0.0
            high_p = _clean_float(r_long.get('high_pric', 0.0), abs_val=True) if r_long else 0.0

            if cur_p > 0 and open_p > 0:
                intraday_chg_pct = round(((cur_p - open_p) / open_p) * 100.0, 2)
            else:
                # fallback via inverse ETF
                inv_cur = _clean_float(r_inv.get('cur_prc', 0.0), abs_val=True) if r_inv else 0.0
                inv_open = _clean_float(r_inv.get('open_pric', 0.0), abs_val=True) if r_inv else 0.0
                intraday_chg_pct = round(-((inv_cur - inv_open) / inv_open) * 100.0, 2) if (inv_cur > 0 and inv_open > 0) else 0.0

            if cur_p > 0 and high_p > 0 and high_p >= cur_p:
                drawdown_from_high_pct = round(((high_p - cur_p) / high_p) * 100.0, 2)
            else:
                drawdown_from_high_pct = 0.0

            is_bull_candle = (intraday_chg_pct >= -0.05)

            # 🌡️ [4단계 선물지수 날씨 판정 공식]:
            # 🔴 4단계 (CRASH_LOCK - 신규 매수 전면 잠금 서킷브레이커):
            #   Case A: 전일 대비 -1.5% 이하 하락 중이면서 동시에 당일 시가 아래 음봉 투매(intraday_chg_pct < -0.20%) 지속
            #   Case B: 전일 대비 -2.5% 이하 급락장이면서 당일 고점 대비 -0.8%p 이상 되밀리는 하락 파동 진행 중
            #   Case C: 전일 대비 -3.5% 이하 패닉 폭락장 (야간선물 폭락 후 투매장)
            #   Case D: 장중 고점 대비 -1.8%p 이상 급투매(Intraday Flash Dump) 발생 구간
            if (
                (flu_rt <= -1.50 and intraday_chg_pct < -0.20)
                or (flu_rt <= -2.50 and drawdown_from_high_pct >= 0.80)
                or (flu_rt <= -3.50)
                or (drawdown_from_high_pct >= 1.80 and flu_rt < 0.0)
            ):
                regime = "CRASH_LOCK"
                badge = f"🔴투매서킷브레이커({flu_rt:+.2f}%)"
                reason = f"{label} 급락/투매({flu_rt:+.2f}%, 시가대비 {intraday_chg_pct:+.2f}%, 고점대비 -{drawdown_from_high_pct:.2f}%p) ➔ 신규매수 잠금"
            # 🟡 3단계 (CAUTION_DEFENSE - 하락 주의 / 대장주 초엄격 선별 방어모드):
            elif (
                flu_rt <= -0.80
                or intraday_chg_pct <= -0.50
                or drawdown_from_high_pct >= 1.00
            ):
                regime = "CAUTION_DEFENSE"
                badge = f"🟡하락방어({flu_rt:+.2f}%)"
                reason = f"{label} 약세/주의({flu_rt:+.2f}%, 시가대비 {intraday_chg_pct:+.2f}%) ➔ 노란선 줍기 차단 & 검정점선 돌파 대장주(78점+)만 허용"
            # 🔥 1단계 (STRONG_BULL - 선물 강세장):
            elif flu_rt >= 0.60 and intraday_chg_pct >= -0.10:
                regime = "STRONG_BULL"
                badge = f"🔥선물강세({flu_rt:+.2f}%)"
                reason = f"{label} 강세({flu_rt:+.2f}%, 시가대비 {intraday_chg_pct:+.2f}%) ➔ 정석 파동 적극 공략"
            # 🟢 2단계 (NORMAL_BULL - 선물 정상/보합장):
            else:
                regime = "NORMAL_BULL"
                badge = f"🟢정상/보합({flu_rt:+.2f}%)"
                reason = f"{label} 양호({flu_rt:+.2f}%, 시가대비 {intraday_chg_pct:+.2f}%) ➔ 정석 파동 매매(노란선 1차 ➔ 검정점선 2차)"

            return {
                'label': label,
                'flu_rt': flu_rt,
                'intraday_chg_pct': intraday_chg_pct,
                'drawdown_from_high_pct': drawdown_from_high_pct,
                'is_bull_candle': is_bull_candle,
                'regime': regime,
                'badge': badge,
                'reason': reason,
                'fetch_ok': True,
            }
        except Exception as e:
            logger.debug(f"{label} 상태 조회 에러: {e}")
            return default_state

    def get_futures_market_regime(self, cache_ttl: float = 25.0) -> dict:
        """
        코스피200 선물(F-KOSPI200) 및 코스닥150 선물(F-KOSDAQ150) 실시간 시장 날씨 조회 (기본 25초 캐시)
        - 08:00~09:00 NXT 프리마켓 및 15:40~20:00 애프터마켓에서는 야간선물 마감 방향이 직결 반영되는
          NXT 시총 대표주 바스켓(_NX)으로 실시간 판독합니다.
        - API 502/통신 장애로 0.00% 더미 상태가 반환되면 이전 유효 캐시(최대 5분)를 보존하고 5초 후 재조회합니다.
        - 반환: {'KOSPI': {...}, 'KOSDAQ': {...}}
        """
        now_ts = time.time()
        prev_cache = getattr(self, '_futures_regime_cache', None)
        prev_ts = float(getattr(self, '_futures_regime_ts', 0.0) or 0.0)
        if prev_cache and (now_ts - prev_ts) < cache_ttl:
            return prev_cache

        kospi_nx_basket = ["005930_NX", "000660_NX", "005380_NX"]
        kosdaq_nx_basket = ["247540_NX", "196170_NX", "028300_NX"]

        kospi_fut = self._parse_futures_benchmark(
            "코스피200 선물 2612", long_code="069500", inv_code="114800", nx_basket=kospi_nx_basket
        )
        time.sleep(0.10)
        kosdaq_fut = self._parse_futures_benchmark(
            "코스닥150선물 2612", long_code="229200", inv_code="251340", nx_basket=kosdaq_nx_basket
        )

        has_prev_valid = bool(prev_cache and (now_ts - prev_ts) <= 300.0)
        if has_prev_valid:
            if not kospi_fut.get('fetch_ok', False) and isinstance(prev_cache.get('KOSPI'), dict) and prev_cache['KOSPI'].get('fetch_ok', False):
                kospi_fut = dict(prev_cache['KOSPI'])
                kospi_fut['stale_preserved'] = True
            if not kosdaq_fut.get('fetch_ok', False) and isinstance(prev_cache.get('KOSDAQ'), dict) and prev_cache['KOSDAQ'].get('fetch_ok', False):
                kosdaq_fut = dict(prev_cache['KOSDAQ'])
                kosdaq_fut['stale_preserved'] = True

        res = {
            'KOSPI': kospi_fut,
            'KOSDAQ': kosdaq_fut,
            'updated_at': now_ts
        }
        any_fresh_ok = bool(kospi_fut.get('fetch_ok', False) or kosdaq_fut.get('fetch_ok', False))
        self._futures_regime_cache = res
        self._futures_regime_ts = now_ts if any_fresh_ok else (now_ts - max(0.0, cache_ttl - 5.0))
        return res


