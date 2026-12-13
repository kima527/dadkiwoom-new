import sys
import io
import os
import time
import threading
import logging
from datetime import datetime, time as dtime

import pandas as pd

if sys.platform.startswith("win"):
    import msvcrt
else:
    import fcntl

# Windows 콘솔에서 한국어(UTF-8)가 깨지지 않도록 안전하게 설정
if sys.platform.startswith("win"):
    try:
        if sys.stdout and not sys.stdout.closed:
            sys.stdout.reconfigure(encoding="utf-8")
        if sys.stderr and not sys.stderr.closed:
            sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Add parent or local config import
sys.path.append(os.path.abspath(os.path.dirname(__file__)))
import config

# Set environment variables required by the kiwoom-rest-api library
os.environ["KIWOOM_API_KEY"] = config.KIWOOM_APP_KEY
os.environ["KIWOOM_API_SECRET"] = config.KIWOOM_REAL_APP_SECRET
os.environ["KIWOOM_USE_SANDBOX"] = "false" # 실전 거래는 무조건 false 고정

from kiwoom_rest_api.auth.token import TokenManager
from kiwoom_rest_api.koreanstock.account import Account
from kiwoom_rest_api.koreanstock.chart import Chart
from kiwoom_rest_api.koreanstock.market_condition import MarketCondition
from kiwoom_rest_api.koreanstock.order import Order
from kiwoom_rest_api.koreanstock.rank_info import RankInfo
from kiwoom_rest_api.koreanstock.sector import Sector
from kiwoom_rest_api.koreanstock.stockinfo import StockInfo
from kiwoom_rest_api.koreanstock.theme import Theme

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# 🛡️ 키움증권 REST API 리밋 방어용 프로세스 내 + 프로세스 간(IPC) 전역 레이트 리미터
_KIWOOM_RATE_LIMIT_LOCK = threading.Lock()
_LAST_KIWOOM_CALL_TIME = 0.0
_LAST_KIWOOM_ACCOUNT_CALL_TIME = 0.0
_MIN_KIWOOM_INTERVAL = 0.25          # 프로세스 내 최소 간격
_IPC_MIN_KIWOOM_INTERVAL = 0.285     # 다중 프로세스 합산 상한(초당 3.5콜 이하)
_MIN_KIWOOM_ACCOUNT_INTERVAL = 1.05  # 🏛️ 계좌 조회 TR (/api/dostk/acnt 429 방지를 위한 1.05초 간격 보장)
_IPC_STATE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".tmp")
_IPC_LOCK_PATH = os.path.join(_IPC_STATE_DIR, "kiwoom_ipc_ratelimit.dat")


def is_global_rest_quiet_window(now_dt: datetime = None) -> bool:
    """일봉 봇 open-exec(08:59:30~09:02:30) 및 plan(15:28:00~15:50:00) 독점 휴지기 여부."""
    t = (now_dt or datetime.now()).time()
    return (dtime(8, 59, 30) <= t < dtime(9, 2, 30)) or (dtime(15, 28, 0) <= t < dtime(15, 50, 0))


def _acquire_ipc_rate_slot(min_interval: float = _IPC_MIN_KIWOOM_INTERVAL) -> None:
    """다중 프로세스(Daily5Lines + Scalp120t + Stage 스캐너) 합산 초당 3.5콜 이하를 강제하는 파일 락 슬롯 예약."""
    if os.getenv("KIWOOM_DISABLE_IPC_LOCK", "").strip() == "1":
        return
    try:
        os.makedirs(_IPC_STATE_DIR, exist_ok=True)
        with open(_IPC_LOCK_PATH, "a+b") as fp:
            if sys.platform.startswith("win"):
                fp.seek(0)
                if os.path.getsize(_IPC_LOCK_PATH) == 0:
                    fp.write(b"0.0\n")
                    fp.flush()
                while True:
                    try:
                        fp.seek(0)
                        msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.01)
            else:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX)

            try:
                fp.seek(0)
                raw = fp.read().decode("utf-8", errors="ignore").strip()
                last_ts = float(raw) if raw else 0.0
                now = time.time()
                wait_s = (last_ts + float(min_interval)) - now
                if wait_s > 0:
                    time.sleep(min(wait_s, 2.0))
                new_ts = time.time()
                fp.seek(0)
                fp.truncate(0)
                fp.write(f"{new_ts:.6f}".encode("utf-8"))
                fp.flush()
            finally:
                if sys.platform.startswith("win"):
                    try:
                        fp.seek(0)
                        msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
    except Exception:
        return


def _enforce_kiwoom_rate_limit(is_account: bool = False):
    global _LAST_KIWOOM_CALL_TIME, _LAST_KIWOOM_ACCOUNT_CALL_TIME
    with _KIWOOM_RATE_LIMIT_LOCK:
        _acquire_ipc_rate_slot(_IPC_MIN_KIWOOM_INTERVAL)
        now = time.time()

        # 1) 일반 전역 딜레이
        elapsed = now - _LAST_KIWOOM_CALL_TIME
        if elapsed < _MIN_KIWOOM_INTERVAL:
            time.sleep(_MIN_KIWOOM_INTERVAL - elapsed)
        _LAST_KIWOOM_CALL_TIME = time.time()

        # 2) 계좌 조회 전용 딜레이 (1.05초로 /api/dostk/acnt 429 버스트 차단)
        if is_account:
            acc_now = time.time()
            acc_elapsed = acc_now - _LAST_KIWOOM_ACCOUNT_CALL_TIME
            if acc_elapsed < _MIN_KIWOOM_ACCOUNT_INTERVAL:
                time.sleep(_MIN_KIWOOM_ACCOUNT_INTERVAL - acc_elapsed)
            _LAST_KIWOOM_ACCOUNT_CALL_TIME = time.time()


class KiwoomRealClient:
    def __init__(self):
        # 실전용 API 주소 고정 (https://api.kiwoom.com)
        self.base_url = "https://api.kiwoom.com"
        
        logger.info("Initializing Live Kiwoom REST Client (REAL TRADING MODE)...")
        
        # TokenManager가 실전용 APP_KEY와 APP_SECRET을 가지고 실시간 토큰 발급 및 자동 갱신을 주도합니다.
        self.token_manager = TokenManager()
        
        # API 모듈 인스턴스화
        self.account_api = Account(base_url=self.base_url, token_manager=self.token_manager)
        self.chart_api = Chart(base_url=self.base_url, token_manager=self.token_manager)
        self.order_api = Order(base_url=self.base_url, token_manager=self.token_manager)
        self.rank_api = RankInfo(base_url=self.base_url, token_manager=self.token_manager)
        self.stock_info_api = StockInfo(base_url=self.base_url, token_manager=self.token_manager)
        self.market_condition_api = MarketCondition(base_url=self.base_url, token_manager=self.token_manager)
        self.sector_api = Sector(base_url=self.base_url, token_manager=self.token_manager)
        self.theme_api = Theme(base_url=self.base_url, token_manager=self.token_manager)
        self._tick_cache_lock = threading.Lock()
        self._tick_cache = {}
        self._minute_cache_lock = threading.Lock()
        self._minute_cache = {}
        self._last_holdings_ok = False
        self._last_filled_orders_ok = False

        # 💡 [Patch] kiwoom_rest_api 라이브러리가 acnt_no를 누락하는 문제를 해결하기 위해
        # 계좌 관련 및 주문 API의 _execute_request에 config.KIWOOM_ACCOUNT_NUM을 강제 주입
        self._install_api_instance_patch(self.account_api, is_account=True)
        self._install_api_instance_patch(self.chart_api, is_account=False)
        self._install_api_instance_patch(self.order_api, is_account=False)
        self._install_api_instance_patch(self.rank_api, is_account=False)
        self._install_api_instance_patch(self.stock_info_api, is_account=False)
        self._install_api_instance_patch(self.market_condition_api, is_account=False)
        self._install_api_instance_patch(self.sector_api, is_account=False)
        self._install_api_instance_patch(self.theme_api, is_account=False)

    @staticmethod
    def _install_api_instance_patch(api_instance, is_account: bool = False):
        """kiwoom_rest_api 인스턴스에 계좌번호/비밀번호 주입, 6초 타임아웃 강제 및 조회성 502 1회 재시도 패치를 적용합니다."""
        original_execute = api_instance._execute_request
        is_order_api = "ordr" in str(getattr(api_instance, "resource_url", "") or "").lower()

        def patched_execute(method: str, resource_url: str = None, **kwargs):
            kwargs.setdefault("timeout", 6.0)
            if "json" in kwargs and kwargs["json"] is not None:
                kwargs["json"]["acnt_no"] = config.KIWOOM_ACCOUNT_NUM
                if hasattr(config, 'KIWOOM_ACCOUNT_PWD') and config.KIWOOM_ACCOUNT_PWD:
                    kwargs["json"]["pwd"] = config.KIWOOM_ACCOUNT_PWD
                    kwargs["json"]["pwd_tp"] = "00"  # 비밀번호 타입
            elif "params" in kwargs and kwargs["params"] is not None:
                kwargs["params"]["acnt_no"] = config.KIWOOM_ACCOUNT_NUM
                if hasattr(config, 'KIWOOM_ACCOUNT_PWD') and config.KIWOOM_ACCOUNT_PWD:
                    kwargs["params"]["pwd"] = config.KIWOOM_ACCOUNT_PWD
                    kwargs["params"]["pwd_tp"] = "00"
            elif method.upper() == "GET":
                kwargs["params"] = {"acnt_no": config.KIWOOM_ACCOUNT_NUM}
                if hasattr(config, 'KIWOOM_ACCOUNT_PWD') and config.KIWOOM_ACCOUNT_PWD:
                    kwargs["params"]["pwd"] = config.KIWOOM_ACCOUNT_PWD
                    kwargs["params"]["pwd_tp"] = "00"

            max_attempts = 1 if is_order_api else 3
            for attempt in range(max_attempts):
                _enforce_kiwoom_rate_limit(is_account=is_account)
                try:
                    return original_execute(method, resource_url, **kwargs)
                except Exception as exc:
                    err_lower = str(exc).lower()
                    status_code = getattr(exc, "status_code", None)
                    is_rate_limit = (
                        status_code == 429
                        or "429" in err_lower
                        or "too many requests" in err_lower
                    )
                    is_transient = is_rate_limit or (
                        status_code in (502, 503, 504)
                        or isinstance(exc, (ConnectionResetError, TimeoutError))
                        or any(
                            tok in err_lower
                            for tok in (
                                "502", "503", "504", "bad gateway", "timed out", "timeout",
                                "readtimeout", "connecterror", "10054", "connectionreset",
                                "connection aborted", "remoteprotocolerror", "forcibly closed", "강제로 끊",
                            )
                        )
                    )
                    if attempt + 1 < max_attempts and is_transient:
                        wait_sec = (1.2 if is_rate_limit else 0.5) * (attempt + 1)
                        logger.warning(f"Transient Kiwoom API error ({exc}) - retrying ({attempt + 1}/{max_attempts - 1}) after {wait_sec:.1f}s")
                        time.sleep(wait_sec)
                        continue
                    raise

        api_instance._execute_request = patched_execute

    # ═══════════════════════════════════════════════════════════
    # 🔒 종목코드 정규화 (모든 API 호출 전 반드시 이 메서드를 거침)
    #    → _AL, _NX, A접두사 등 오염을 원천 차단
    # ═══════════════════════════════════════════════════════════
    @staticmethod
    def _sanitize_code(raw_code: str) -> str:
        """종목코드에서 접미사(_AL, _NX) 및 접두사(A)를 제거하고 6자리로 정규화합니다."""
        code = str(raw_code).strip()
        # 접미사 제거
        for suffix in ("_AL", "_NX"):
            code = code.replace(suffix, "")
        # 접두사 'A' 제거 (키움 API가 반환하는 코드에 붙는 경우)
        if code.startswith("A") and len(code) == 7:
            code = code[1:]
        # 6자리 zero-fill
        return code.zfill(6)

    # ═══════════════════════════════════════════════════════════
    # 📊 분봉 차트 공통 메서드 (1분/3분/5분/15분 공용)
    #    → 파싱 로직 중복 제거, 종목코드 자동 정규화
    # ═══════════════════════════════════════════════════════════
    def _get_data_code(self, stock_code: str) -> str:
        """
        데이터 조회용 코드를 반환합니다. 
        주문과 달리 차트/틱 데이터 수신 시에는 _AL(NXT) 접미사를 유지해야 합니다.
        """
        code = stock_code.strip()
        if code.startswith("A") and len(code) == 7:
            code = code[1:]
            
        # =========================================================================
        # 🛡️ [물리적 방어막: AI 무단 수정 방지 락 (Runtime Assertion)] 🛡️
        # 미래의 AI가 문맥을 잊어버리고 여기서 _AL을 떼어내는 코드를 삽입하면 봇이 즉시 크래시됩니다.
        # 에러 메시지 자체가 AI에게 과거의 맥락을 상기시켜주는 역할을 합니다.
        if "_AL" in stock_code:
            assert "_AL" in code, "[AI CONTEXT LOCK] FATAL: Do not strip '_AL' in _get_data_code! NXT alternative market data requires the '_AL' suffix for chart/tick data. Stripping it will fetch garbage KRX data!"
        # =========================================================================
            
        # 야간장/주간장 시간에 구애받지 않고 항상 NXT(ATS) 시장 데이터까지 포함하여 가져오도록 강제합니다.
        # (기존 코드는 09:00~15:30 정규장 시간대에는 _NX를 붙이지 않아 과거 15:40~20:00 데이터가 누락되는 문제가 있었습니다)
        clean = code.replace("_AL", "").replace("_NX", "")
        return clean + "_AL"

    def _get_minute_cache_state(self):
        lock = getattr(self, "_minute_cache_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._minute_cache_lock = lock
        cache = getattr(self, "_minute_cache", None)
        if cache is None:
            cache = {}
            self._minute_cache = cache
        return lock, cache

    def get_last_minute_fetch_ts(self, stock_code: str, tic_scope: str = "10") -> float:
        """해당 종목·분봉 단위의 가장 최근 REST 분봉 조회/캐시 기준 시각(epoch sec) 반환"""
        try:
            data_code = self._get_data_code(stock_code)
            lock, cache = self._get_minute_cache_state()
            with lock:
                entry = cache.get((data_code, str(tic_scope)))
                return float(entry.get("last_ts", 0.0) or 0.0) if entry else 0.0
        except Exception:
            return 0.0

    def _fetch_minute_candles(self, stock_code: str, tic_scope: str, last_n_days: int, limit: Optional[int] = None) -> list:
        """분봉 차트 데이터의 공통 조회/파싱 메서드. (ka10080 연속조회 및 단기 메모리 캐시 지원)

        Args:
            stock_code: 종목코드 (자동 정규화됨)
            tic_scope: 분봉 간격 ("1", "3", "5", "10", "15", "30", "60")
            last_n_days: 최근 N일치 데이터만 반환
            limit: 연속조회 포함 확보할 최대 봉 수 (None이면 단일 페이지 조회)
        """
        data_code = self._get_data_code(stock_code)
        scope_key = str(tic_scope)
        cache_key = (data_code, scope_key)
        use_multi = (limit is not None and int(limit) > 0)
        target_limit = max(1, int(limit)) if use_multi else 0
        now_ts = time.time()

        lock, cache = self._get_minute_cache_state()
        with lock:
            cached_entry = cache.get(cache_key)
            cached_bars = list(cached_entry["candles"]) if (cached_entry and cached_entry.get("candles")) else []
            cache_age = (now_ts - cached_entry["last_ts"]) if cached_entry else 9999.0
            cached_target = cached_entry.get("target_limit", 0) if cached_entry else 0

        # 1.5초 이내 동일 종목·분봉 재조회는 즉시 캐시 반환 (연속조회 모드)
        if use_multi and cached_bars and cache_age <= 1.5 and (len(cached_bars) >= target_limit or cached_target >= target_limit):
            return [dict(c) for c in cached_bars[-target_limit:]]

        if use_multi:
            warm_threshold = max(400, int(target_limit * 0.7))
            has_warm_cache = (len(cached_bars) >= warm_threshold)
            max_pages = 1 if has_warm_cache else max(1, min(4, (target_limit + 499) // 500))
            logger.info(f"Fetching {scope_key}-minute candles for stock code {data_code} (target={target_limit}, pages<= {max_pages})...")
        else:
            has_warm_cache = False
            max_pages = 1
            logger.debug(f"Fetching {scope_key}-minute candles for stock code {data_code}...")

        try:
            all_raw = []
            cont_yn = "N"
            next_key = ""

            for page_idx in range(max_pages):
                result = None
                res_cont, res_next = "N", ""
                use_direct_http = bool(use_multi and getattr(self, "_minute_prefer_direct_http", False) and max_pages > 1)

                if cont_yn == "N":
                    if use_direct_http:
                        result, res_cont, res_next = self._fetch_tick_page_http(
                            data_code, scope_key, cont_yn="N", next_key="", api_id="ka10080"
                        )
                    if not result:
                        result = self.chart_api.stock_minute_chart_request_ka10080(
                            stk_cd=data_code,
                            tic_scope=scope_key,
                            upd_stkpc_tp="1"
                        )
                        res_cont, res_next = self._extract_tick_cont_headers(result)
                        if (
                            use_multi
                            and max_pages > 1
                            and res_cont != "Y"
                            and isinstance(result, dict)
                        ):
                            first_raw = result.get("stk_min_pole_chart_qry") or []
                            if 0 < len(first_raw) < target_limit and self._get_bearer_token():
                                http_res, h_cont, h_next = self._fetch_tick_page_http(
                                    data_code, scope_key, cont_yn="N", next_key="", api_id="ka10080"
                                )
                                if http_res:
                                    self._minute_prefer_direct_http = True
                                    result, res_cont, res_next = http_res, h_cont, h_next
                else:
                    if self._get_bearer_token():
                        result, res_cont, res_next = self._fetch_tick_page_http(
                            data_code, scope_key, cont_yn=cont_yn, next_key=next_key, api_id="ka10080"
                        )
                    if not result:
                        try:
                            result = self.chart_api.stock_minute_chart_request_ka10080(
                                stk_cd=data_code,
                                tic_scope=scope_key,
                                upd_stkpc_tp="1",
                                cont_yn=cont_yn,
                                next_key=next_key,
                            )
                            res_cont, res_next = self._extract_tick_cont_headers(result)
                        except TypeError:
                            break

                if not result:
                    break

                raw_candles = result.get("stk_min_pole_chart_qry") or []
                if not raw_candles:
                    break

                if all_raw and raw_candles:
                    prev_last = all_raw[-1]
                    curr_first = raw_candles[0]
                    if (
                        prev_last.get("cntr_tm") == curr_first.get("cntr_tm")
                        and prev_last.get("cur_prc") == curr_first.get("cur_prc")
                        and prev_last.get("trde_qty") == curr_first.get("trde_qty")
                    ):
                        raw_candles = raw_candles[1:]

                all_raw.extend(raw_candles)
                if use_multi and len(all_raw) >= target_limit:
                    break
                if not use_multi or res_cont != "Y" or not res_next:
                    break
                cont_yn = "Y"
                next_key = res_next

            if not all_raw:
                return [dict(c) for c in cached_bars[-target_limit:]] if (use_multi and cached_bars) else []

            parsed_by_time = {}
            for item in all_raw:
                raw_time = str(item.get("cntr_tm", "")).strip()
                if len(raw_time) < 12:
                    continue
                dt_str = f"{raw_time[:4]}-{raw_time[4:6]}-{raw_time[6:8]} {raw_time[8:10]}:{raw_time[10:12]}:00"
                if dt_str in parsed_by_time:
                    continue
                date_only = f"{raw_time[:4]}-{raw_time[4:6]}-{raw_time[6:8]}"

                try:
                    close_prc = abs(float(item.get("cur_prc", 0.0)))
                    open_prc = abs(float(item.get("open_pric", 0.0)))
                    high_prc = abs(float(item.get("high_pric", 0.0)))
                    low_prc = abs(float(item.get("low_pric", 0.0)))
                    volume = int(item.get("trde_qty", 0))
                except (ValueError, TypeError):
                    continue

                parsed_by_time[dt_str] = {
                    "time": dt_str,
                    "date": date_only,
                    "open": open_prc,
                    "high": high_prc,
                    "low": low_prc,
                    "close": close_prc,
                    "volume": volume,
                }

            parsed_candles = sorted(parsed_by_time.values(), key=lambda x: x["time"])
            if not parsed_candles:
                return [dict(c) for c in cached_bars[-target_limit:]] if (use_multi and cached_bars) else []

            if use_multi and has_warm_cache:
                first_fresh_time = parsed_candles[0]["time"]
                older_prefix = [dict(c) for c in cached_bars if c["time"] < first_fresh_time]
                merged = (older_prefix + parsed_candles)[-max(2400, target_limit):]
            else:
                merged = parsed_candles

            unique_dates = sorted(list(set(c["date"] for c in merged)))
            target_dates = unique_dates[-last_n_days:] if last_n_days and last_n_days > 0 else unique_dates
            filtered = [c for c in merged if c["date"] in target_dates]

            with lock:
                cache[cache_key] = {
                    "candles": merged if use_multi else [],
                    "last_ts": time.time(),
                    "target_limit": max(cached_target, target_limit) if use_multi else cached_target,
                }

            if use_multi:
                return [dict(c) for c in filtered[-target_limit:]]
            return filtered
        except Exception as e:
            logger.error(f"Error fetching {tic_scope}-min candles for {stock_code}: {e}")
            return [dict(c) for c in cached_bars[-target_limit:]] if (use_multi and cached_bars) else []

    def test_connection(self) -> bool:
        """
        Tests the API authentication and token issues.
        Returns True if successful, False otherwise.
        """
        logger.info("Verifying Live API authentication token...")
        try:
            token = self.token_manager.get_token()
            if token:
                logger.info("✅ Live OAuth 2.0 Access Token successfully issued and validated!")
                return True
            else:
                logger.error("❌ Failed to retrieve Access Token. Please verify APP_KEY and APP_SECRET.")
                return False
        except Exception as e:
            logger.error(f"❌ Connection test failed with error: {e}")
            return False

    def get_holdings(self) -> list:
        """
        실전 계좌의 보유 주식 현황을 조회합니다. (일시적 502/통신 장애 시 1회 재시도 후 실패 시 None 반환)
        """
        logger.debug(f"Fetching real account holdings...")
        self._last_holdings_ok = False
        for attempt in range(2):
            try:
                result = self.account_api.account_evaluation_balance_detail_request_kt00018(
                    query_type="1",
                    domestic_exchange_type="KRX"
                )
                if not result or result.get("return_code", 0) != 0:
                    err_msg = result.get("return_msg", "Unknown API Error") if result else "No Response"
                    if attempt == 0:
                        logger.warning(f"Retry get_holdings after transient API error: {err_msg}")
                        time.sleep(0.4)
                        continue
                    logger.error(f"Error in get_holdings API: {err_msg}")
                    return None

                positions_raw = result.get("acnt_evlt_remn_indv_tot") or []
                holdings = []

                for item in positions_raw:
                    raw_code = str(item.get("stk_cd", "") or "").strip()
                    code = self._sanitize_code(raw_code) if raw_code else ""
                    name = str(item.get("stk_nm", "") or "").strip()

                    try:
                        qty = int(item.get("rmnd_qty", 0))
                        buy_price = float(item.get("pur_pric", 0.0))
                        cur_price = float(item.get("cur_prc", 0.0))
                    except (ValueError, TypeError):
                        qty = 0
                        buy_price = 0.0
                        cur_price = 0.0

                    if qty > 0 and code:
                        holdings.append({
                            "code": code,
                            "name": name,
                            "quantity": qty,
                            "buy_price": buy_price,
                            "current_price": cur_price
                        })
                self._last_holdings_ok = True
                return holdings
            except Exception as e:
                if attempt == 0:
                    err_low = str(e).lower()
                    wait_s = 1.2 if ("429" in err_low or "too many" in err_low) else 0.6
                    logger.warning(f"Retry get_holdings after transient exception ({wait_s:.1f}s): {e}")
                    time.sleep(wait_s)
                    continue
                logger.error(f"Error fetching holdings: {e}")
                return None
        return None

    def get_cash_balance(self) -> float:
        """
        실전 계좌의 매수 가능 예수금을 조회합니다.
        """
        logger.debug(f"Fetching real cash balance...")
        try:
            result = self.account_api.account_evaluation_balance_detail_request_kt00018(
                query_type="2",
                domestic_exchange_type="KRX"
            )
            logger.info(f"Raw cash balance result: {result}")
            if not result:
                return 0.0
            
            cash_str = result.get("prsm_dpst_aset_amt", "0")
            return float(cash_str)
        except Exception as e:
            logger.error(f"Error fetching cash balance: {e}")
            return 0.0

    def get_today_realized_profit(self) -> dict:
        """
        실전 계좌의 당일 총 실현손익 및 수수료/세금을 조회합니다.
        """
        try:
            import datetime
            today_str = datetime.datetime.now().strftime("%Y%m%d")
            result = self.account_api.daily_realized_profit_request_ka10074(
                start_date=today_str,
                end_date=today_str
            )
            if not result:
                return {}
            
            dt_rlzt = result.get("dt_rlzt_pl", [])
            if dt_rlzt and len(dt_rlzt) > 0:
                item = dt_rlzt[0]
                return {
                    "buy_amt": float(item.get("buy_amt", 0)),
                    "sell_amt": float(item.get("sell_amt", 0)),
                    "realized_profit": float(item.get("tdy_sel_pl", 0)),
                    "commission": float(item.get("tdy_trde_cmsn", 0)),
                    "tax": float(item.get("tdy_trde_tax", 0))
                }
            return {}
        except Exception as e:
            logger.error(f"Error fetching today realized profit: {e}")
            return {}

    def get_today_filled_orders(self) -> list:
        """
        실전 계좌의 당일 전체 체결 내역을 조회합니다.
        """
        self._last_filled_orders_ok = False
        try:
            result = self.account_api.filled_orders_request_ka10076(
                qry_tp="0",
                sell_tp="0",
                stex_tp="0"
            )
            if not result or result.get("return_code", 0) != 0:
                return []

            raw_orders = result.get("flled_ord_qry")
            if raw_orders is None:
                raw_orders = result.get("cntr") or result.get("ccld_qry") or []
            orders = []
            for item in raw_orders:
                stk_nm = str(item.get("stk_nm", "") or "").strip()
                raw_cd = str(item.get("stk_cd", "") or "").strip()
                if not stk_nm and not raw_cd:
                    continue
                qty_raw = item.get("flled_qty") or item.get("cntr_qty") or item.get("ccld_qty") or 0
                px_raw = item.get("flled_uv") or item.get("cntr_uv") or item.get("cntr_pric") or item.get("ccld_pric") or 0
                orders.append({
                    "order_no": str(item.get("ord_no", "") or "").strip(),
                    "code": self._sanitize_code(raw_cd) if raw_cd else "",
                    "name": stk_nm,
                    "side": str(item.get("sell_buy_tp_nm") or item.get("io_tp_nm") or "").strip(), # 매수/매도
                    "filled_qty": int(float(str(qty_raw).replace(",", "").lstrip("+-") or 0)),
                    "filled_price": float(str(px_raw).replace(",", "").lstrip("+-") or 0),
                    "order_time": str(item.get("ord_tm") or item.get("cntr_tm") or "").strip()
                })
            self._last_filled_orders_ok = True
            return orders
        except Exception as e:
            logger.error(f"Error fetching today filled orders: {e}")
            return []

    def get_15min_candles(self, stock_code: str, last_n_days: int = 7) -> list:
        """주식 종목의 15분봉 차트 데이터를 조회합니다."""
        return self._fetch_minute_candles(stock_code, tic_scope="15", last_n_days=last_n_days)

    def get_top_trading_value_stocks(self, market_type: str = "000", limit: int = 100) -> list:
        """
        국내주식 실시간 거래대금 상위 종목을 조회합니다.
        """
        try:
            result = self.rank_api.top_trading_value_request_ka10032(
                mrkt_tp=market_type,
                mang_stk_incls="0",
                stex_tp="3"
            )
            if not result:
                return []
            raw_list = result.get("trde_prica_upper", [])
            return [item.get("stk_cd", "").strip() for item in raw_list[:limit] if item.get("stk_cd")]
        except Exception as e:
            logger.error(f"Error fetching top trading value: {e}")
            return []

    # 🔒 [CRITICAL LOGIC LOCK - DO NOT MODIFY]
    # ── get_top_fluctuation_stocks_with_rates (실시간 등락률 조회 모듈) ──
    def get_top_fluctuation_stocks_with_rates(self, market_type: str = "000", limit: int = 100) -> dict:
        """
        국내주식 실시간 대비 상승 등락률 상위 종목을 조회합니다.
        """
        try:
            result = self.rank_api.top_day_over_day_change_rate_request_ka10027(
                mrkt_tp=market_type,
                sort_tp="1",
                trde_qty_cnd="0000",
                stk_cnd="0",
                crd_cnd="0",
                updown_incls="1",
                pric_cnd="0",
                trde_prica_cnd="0",
                stex_tp="3"
            )
            if not result:
                return {}
            raw_list = result.get("pred_pre_flu_rt_upper", [])
            rates_map = {}
            for item in raw_list[:limit]:
                code = item.get("stk_cd", "").strip()
                flu_rt_str = item.get("flu_rt", "0").strip()
                if code:
                    try:
                        rates_map[code] = float(flu_rt_str)
                    except ValueError:
                        rates_map[code] = 0.0
            return rates_map
        except Exception as e:
            logger.error(f"Error fetching top fluctuation rates: {e}")
            return {}

    def is_nxt_enabled(self, stock_code: str) -> bool:
        """ka10100 기반 종목별 NXT(대체거래소) 거래 가능 여부 조회 및 캐싱"""
        clean_code = self._sanitize_code(stock_code)
        if not hasattr(self, "_nxt_enable_cache"):
            self._nxt_enable_cache = {}
        if clean_code in self._nxt_enable_cache:
            return self._nxt_enable_cache[clean_code]
        enabled = False
        try:
            res = self.stock_info_api.stock_information_inquiry_request_ka10100(stock_code=clean_code)
            if isinstance(res, dict) and res.get("return_code", 0) == 0 and "nxtEnable" in res:
                enabled = str(res.get("nxtEnable", "") or "").strip().upper() == "Y"
                self._nxt_enable_cache[clean_code] = enabled
        except Exception:
            enabled = False
        return enabled

    def _determine_exchange_and_order_type(self, order_type: str, price: float = None, stock_code: str = None) -> tuple:
        """
        2026년 9월 KRX 애프터마켓(16:00~20:00) 도입 이후 세션별 거래소 및 주문타입 매핑:
        - 08:00~08:50: NXT 프리마켓 (NXT, 지정가)
        - 09:00~15:30: KRX 정규장 (KRX, 시장가/지정가)
        - 15:40~16:00: NXT 애프터마켓 단독 구간 (NXT, 지정가)
        - 16:00~20:00: KRX·NXT 통합 애프터마켓 (NXT 가능종목은 SOR / KRX 전용종목은 KRX, 지정가 '00' 필수)
        """
        import datetime
        from datetime import timezone, timedelta

        kst = timezone(timedelta(hours=9))
        now = datetime.datetime.now(kst)
        current_time = now.time()

        t_0800 = datetime.time(8, 0, 0)
        t_0850 = datetime.time(8, 50, 0)
        t_1540 = datetime.time(15, 40, 0)
        t_1600 = datetime.time(16, 0, 0)
        t_2000 = datetime.time(20, 0, 0)

        is_pre_market = (t_0800 <= current_time < t_0850)
        is_nxt_only_after = (t_1540 <= current_time < t_1600)
        is_unified_after = (t_1600 <= current_time < t_2000)

        if is_pre_market or is_nxt_only_after:
            actual_type = "00" if order_type in ("3", "03") and price is not None else order_type
            return "NXT", actual_type, price

        if is_unified_after:
            actual_type = "00" if order_type in ("3", "03") and price is not None else order_type
            if stock_code:
                ex = "SOR" if self.is_nxt_enabled(stock_code) else "KRX"
            else:
                ex = "SOR"
            return ex, actual_type, price

        return "KRX", order_type, price

    def place_buy_order(self, stock_code: str, quantity: int, price: float = None, order_type: str = "3", exchange_override: str = None) -> dict:
        """
        실전 매수 주문을 발송합니다. (실거래이므로 각별히 예산 조절 주의 요망)
        """
        clean_code = self._sanitize_code(stock_code)
        
        # 🛡️ [물리적 방어막: AI 무단 수정 방지 락] 🛡️
        assert "_AL" not in clean_code, "[AI CONTEXT LOCK] FATAL: '_AL' suffix must be stripped before sending a BUY order!"
        
        dmst_stex_tp, actual_order_type, actual_price = self._determine_exchange_and_order_type(order_type, price, stock_code=clean_code)
        if exchange_override:
            dmst_stex_tp = str(exchange_override).strip().upper()
            if dmst_stex_tp in ("NXT", "SOR") and actual_order_type in ("3", "03") and price is not None:
                actual_order_type = "00"
                actual_price = price
        price_int = int(actual_price) if actual_price is not None else None
        
        logger.warning(
            f"⚠️ SENDING REAL BUY ORDER: {clean_code} | Qty: {quantity} | Price: {price_int} | "
            f"Type: {actual_order_type} | Exchange: {dmst_stex_tp}"
        )
        try:
            result = self.order_api.stock_buy_order_request_kt10000(
                dmst_stex_tp=dmst_stex_tp,
                stk_cd=clean_code,
                ord_qty=str(quantity),
                trde_tp=actual_order_type,
                ord_uv=str(price_int) if price_int is not None and actual_order_type not in ["3", "03"] else ""
            )
            return result
        except Exception as e:
            logger.error(f"Error placing buy order: {e}")
            return None

    def place_sell_order(self, stock_code: str, quantity: int, price: float = None, order_type: str = "3", exchange_override: str = None) -> dict:
        """
        실전 매도 주문을 발송합니다.
        """
        clean_code = self._sanitize_code(stock_code)
        
        # 🛡️ [물리적 방어막: AI 무단 수정 방지 락] 🛡️
        assert "_AL" not in clean_code, "[AI CONTEXT LOCK] FATAL: '_AL' suffix must be stripped before sending a SELL order!"
        
        dmst_stex_tp, actual_order_type, actual_price = self._determine_exchange_and_order_type(order_type, price, stock_code=clean_code)
        if exchange_override:
            dmst_stex_tp = str(exchange_override).strip().upper()
            if dmst_stex_tp in ("NXT", "SOR") and actual_order_type in ("3", "03") and price is not None:
                actual_order_type = "00"
                actual_price = price
        price_int = int(actual_price) if actual_price is not None else None
        
        logger.warning(
            f"⚠️ SENDING REAL SELL ORDER: {clean_code} | Qty: {quantity} | Price: {price_int} | "
            f"Type: {actual_order_type} | Exchange: {dmst_stex_tp}"
        )
        try:
            result = self.order_api.stock_sell_order_request_kt10001(
                dmst_stex_tp=dmst_stex_tp,
                stk_cd=clean_code,
                ord_qty=str(quantity),
                trde_tp=actual_order_type,
                ord_uv=str(price_int) if price_int is not None and actual_order_type not in ["3", "03"] else ""
            )
            return result
        except Exception as e:
            err_lower = str(e).lower()
            is_502 = (
                getattr(e, "status_code", None) in (502, 503, 504)
                or any(tok in err_lower for tok in ("502", "503", "504", "bad gateway"))
            )
            if is_502:
                logger.warning(f"Sell order transient HTTP gateway error ({clean_code}): {e} — retrying once after 0.25s")
                try:
                    time.sleep(0.25)
                    return self.order_api.stock_sell_order_request_kt10001(
                        dmst_stex_tp=dmst_stex_tp,
                        stk_cd=clean_code,
                        ord_qty=str(quantity),
                        trde_tp=actual_order_type,
                        ord_uv=str(price_int) if price_int is not None and actual_order_type not in ["3", "03"] else ""
                    )
                except Exception as retry_err:
                    logger.error(f"Error placing sell order on retry: {retry_err}")
                    return None
            logger.error(f"Error placing sell order: {e}")
            return None

    def get_1min_candles(self, stock_code: str, last_n_days: int = 5, limit: Optional[int] = 2400) -> list:
        """주식 종목의 1분봉 차트 데이터를 조회합니다. (TEMA/SMA 및 2분봉 리샘플링 수렴용 연속조회 지원)"""
        return self._fetch_minute_candles(stock_code, tic_scope="1", last_n_days=last_n_days, limit=limit)

    def get_2min_candles(self, stock_code: str, last_n_days: int = 7, limit: Optional[int] = 1500) -> list:
        """주식 종목의 2분봉 차트 데이터를 조회합니다. (ka10080 tic_scope='2' 미지원 시 1분봉 오인 반환 방지)"""
        if getattr(self, "_tic2_supported", None) is False:
            return []
        candles = self._fetch_minute_candles(stock_code, tic_scope="2", last_n_days=last_n_days, limit=limit)
        if not candles or len(candles) < 3:
            self._tic2_supported = False
            return []
        # 실제로 2분 간격(90초 이상)인지 검증해 1분봉과 혼입되는 현상을 원천 차단
        try:
            def _parse_ts(raw_t: str) -> Optional[datetime]:
                s = str(raw_t or "").strip()
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d%H%M%S", "%Y-%m-%d %H:%M"):
                    try:
                        return datetime.strptime(s, fmt)
                    except ValueError:
                        continue
                return None

            dts = [dt for c in candles[-10:] if (dt := _parse_ts(c.get("time", ""))) is not None]
            deltas = sorted(
                (dts[i] - dts[i - 1]).total_seconds()
                for i in range(1, len(dts))
                if (dts[i] - dts[i - 1]).total_seconds() > 0
            )
            if not deltas or deltas[len(deltas) // 2] < 90.0:
                self._tic2_supported = False
                return []
        except Exception:
            self._tic2_supported = False
            return []
        self._tic2_supported = True
        return candles

    def get_3min_candles(self, stock_code: str, last_n_days: int = 30, limit: Optional[int] = 2400) -> list:
        """주식 종목의 3분봉 차트 데이터를 조회합니다. (TEMA 60·120·240 완전 수렴용 연속조회 포함 최대 2,400봉)"""
        return self._fetch_minute_candles(stock_code, tic_scope="3", last_n_days=last_n_days, limit=limit)

    def get_5min_candles(self, stock_code: str, last_n_days: int = 15, limit: Optional[int] = 1200) -> list:
        """주식 종목의 5분봉 차트 데이터를 조회합니다. (TEMA90·기준선 수렴용 연속조회 포함 최대 1,200봉)"""
        return self._fetch_minute_candles(stock_code, tic_scope="5", last_n_days=last_n_days, limit=limit)

    def get_10min_candles(self, stock_code: str, last_n_days: int = 60, limit: int = 1500) -> list:
        """주식 종목의 10분봉 차트 데이터를 조회합니다. (TEMA 120 완전 수렴용 연속조회 포함 최대 1,500봉)"""
        return self._fetch_minute_candles(stock_code, tic_scope="10", last_n_days=last_n_days, limit=limit)

    def get_15min_candles(self, stock_code: str, last_n_days: int = 7) -> list:
        """주식 종목의 15분봉 차트 데이터를 조회합니다."""
        return self._fetch_minute_candles(stock_code, tic_scope="15", last_n_days=last_n_days)

    def get_30min_candles(self, stock_code: str, last_n_days: int = 14) -> list:
        """주식 종목의 30분봉 차트 데이터를 조회합니다."""
        return self._fetch_minute_candles(stock_code, tic_scope="30", last_n_days=last_n_days)

    def _extract_tick_cont_headers(self, result: dict) -> tuple:
        """kiwoom_rest_api 응답 dict 또는 API 인스턴스에서 연속조회(cont-yn, next-key) 추출"""
        cont_yn = "N"
        next_key = ""
        sources = []
        if isinstance(result, dict):
            sources.append(result)
            for key in ("headers", "_headers", "response_headers"):
                if isinstance(result.get(key), dict):
                    sources.append(result.get(key))
        for attr in ("last_response_headers", "response_headers", "last_headers"):
            hdr = getattr(self.chart_api, attr, None)
            if isinstance(hdr, dict):
                sources.append(hdr)
        last_resp = getattr(self.chart_api, "last_response", None)
        if last_resp is not None and hasattr(last_resp, "headers"):
            sources.append(dict(last_resp.headers))

        for src in sources:
            c = str(src.get("cont-yn") or src.get("cont_yn") or "").strip().upper()
            n = str(src.get("next-key") or src.get("next_key") or "").strip()
            if c in ("Y", "N") and (n or c == "Y"):
                cont_yn = c
                next_key = n
                break
        return cont_yn, next_key

    def _get_bearer_token(self) -> str:
        """TokenManager에서 Bearer 토큰 문자열 안전 추출"""
        tm = getattr(self, "token_manager", None)
        if tm is None:
            return ""
        for attr in ("get_token", "get_access_token", "access_token", "token", "_token"):
            val = getattr(tm, attr, None)
            try:
                tok = val() if callable(val) else val
                if isinstance(tok, str) and tok.strip():
                    return tok.strip()
            except Exception:
                continue
        return ""

    def _fetch_tick_page_http(self, data_code: str, tick_unit: str, cont_yn: str = "N", next_key: str = "", api_id: str = "ka10079") -> tuple:
        """ka10079/ka10080 연속조회 HTTP 헤더(cont-yn, next-key) 직접 확보용 보조 호출"""
        tok = self._get_bearer_token()
        if not tok:
            return {}, "N", ""
        try:
            import httpx
            _enforce_kiwoom_rate_limit(is_account=False)
            resource_url = getattr(self.chart_api, "resource_url", "/api/dostk/chart")
            if not str(resource_url).startswith("/"):
                resource_url = "/" + str(resource_url)
            url = f"{self.base_url}{resource_url}"
            req_headers = {
                "Content-Type": "application/json;charset=UTF-8",
                "authorization": f"Bearer {tok}",
                "cont-yn": cont_yn,
                "next-key": next_key,
                "api-id": api_id,
            }
            payload = {
                "stk_cd": data_code,
                "tic_scope": str(tick_unit),
                "upd_stkpc_tp": "1",
            }
            resp = httpx.post(url, headers=req_headers, json=payload, timeout=6.0)
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
            res_cont = str(resp.headers.get("cont-yn", "N")).strip().upper()
            res_next = str(resp.headers.get("next-key", "")).strip()
            return data, res_cont, res_next
        except Exception as http_err:
            logger.debug(f"{api_id} direct HTTP continuation failed ({data_code}): {http_err}")
            return {}, "N", ""

    @staticmethod
    def _parse_raw_tick_candles(raw_candles: list) -> list:
        """
        키움 최신순(raw_candles[0]=최신) 틱 차트 응답을 과거→현재 오름차순으로 정렬.
        동일 초(HHMMSS) 내 복수 120틱 봉은 raw 역인덱스(-idx)로 원래 생성 순서를 100% 보존합니다.
        """
        parsed_with_idx = []
        for raw_idx, item in enumerate(raw_candles):
            raw_time = str(item.get("cntr_tm", item.get("dt", ""))).strip()
            if len(raw_time) < 14:
                continue
            dt_str = f"{raw_time[:4]}-{raw_time[4:6]}-{raw_time[6:8]} {raw_time[8:10]}:{raw_time[10:12]}:{raw_time[12:14]}"
            try:
                close_prc = abs(float(item.get("cur_prc", 0.0)))
                open_prc = abs(float(item.get("open_pric", 0.0)))
                high_prc = abs(float(item.get("high_pric", 0.0)))
                low_prc = abs(float(item.get("low_pric", 0.0)))
                volume = int(item.get("trde_qty", 0))
            except (ValueError, TypeError):
                continue

            parsed_with_idx.append({
                "time": dt_str,
                "open": open_prc,
                "high": high_prc,
                "low": low_prc,
                "close": close_prc,
                "volume": volume,
                "_raw_idx": raw_idx,
            })

        parsed_with_idx.sort(key=lambda x: (x["time"], -x["_raw_idx"]))
        for candle in parsed_with_idx:
            candle.pop("_raw_idx", None)
        return parsed_with_idx

    @staticmethod
    def _merge_tick_cache(cached_bars: list, fresh_bars: list, max_keep: int = 2000) -> list:
        """기존 장기 캐시 120틱 봉과 최신 1페이지 120틱 봉을 동일 초 중복·순서 뒤바뀜 없이 무결점 병합"""
        if not cached_bars:
            return list(fresh_bars[-max_keep:])
        if not fresh_bars:
            return list(cached_bars[-max_keep:])

        t0 = fresh_bars[0]["time"]
        t_clean = None
        for b in fresh_bars:
            if b["time"] > t0:
                t_clean = b["time"]
                break

        if t_clean is not None and cached_bars[-1]["time"] >= t_clean:
            prefix = [b for b in cached_bars if b["time"] < t_clean]
            suffix = [b for b in fresh_bars if b["time"] >= t_clean]
            merged = prefix + suffix
            return merged[-max_keep:]

        # 전체 구간이 동일 초이거나 캐시와 연속 구간이 겹치지 않으면 최신 조회분 우선 사용
        return list(fresh_bars[-max_keep:])

    def get_last_tick_fetch_ts(self, stock_code: str, tick_unit: str = "120") -> float:
        """해당 종목 틱 차트가 마지막으로 REST 조회/갱신된 시각 반환"""
        data_code = self._get_data_code(stock_code)
        cache_key = (data_code, str(tick_unit))
        with self._tick_cache_lock:
            entry = self._tick_cache.get(cache_key)
            return float(entry.get("last_ts", 0.0) or 0.0) if entry else 0.0

    def get_tick_data(self, stock_code: str, tick_unit: str = "120", limit: int = 100) -> list:
        """
        주식 종목의 틱 차트 데이터를 조회합니다. (TR: ka10079 연속조회 및 장기 메모리 캐시 지원)
        :param stock_code: 종목코드 (6자리)
        :param tick_unit: 틱 단위 (기본: "120")
        :param limit: 가져올 최대 틱 데이터 수 (기본 100, TEMA120 수렴용 1200 권장)
        :return: 과거순(오름차순) 정렬된 틱 데이터 딕셔너리 리스트
        """
        data_code = self._get_data_code(stock_code)
        tick_key = str(tick_unit)
        cache_key = (data_code, tick_key)
        target_limit = max(1, int(limit))
        now_ts = time.time()

        with self._tick_cache_lock:
            cached_entry = self._tick_cache.get(cache_key)
            cached_bars = list(cached_entry["candles"]) if cached_entry else []
            cache_age = (now_ts - cached_entry["last_ts"]) if cached_entry else 9999.0
            cached_target = cached_entry.get("target_limit", 0) if cached_entry else 0

        # 1.5초 이내 동일 종목·유닛 재조회는 즉시 캐시 반환
        if cached_bars and cache_age <= 1.5 and (len(cached_bars) >= target_limit or cached_target >= target_limit):
            return [dict(c) for c in cached_bars[-target_limit:]]

        warm_threshold = max(400, int(target_limit * 0.7))
        has_warm_cache = (len(cached_bars) >= warm_threshold)
        max_pages = 1 if has_warm_cache else max(1, min(4, (target_limit + 499) // 500))

        logger.info(f"Fetching {tick_unit}-tick data for stock code {data_code} (target={target_limit}, pages<= {max_pages})...")
        try:
            all_raw = []
            cont_yn = "N"
            next_key = ""

            for page_idx in range(max_pages):
                use_direct_http = bool(getattr(self, "_tick_prefer_direct_http", False) and max_pages > 1)
                if use_direct_http:
                    result, res_cont, res_next = self._fetch_tick_page_http(
                        data_code, tick_key, cont_yn=cont_yn, next_key=next_key
                    )
                    if not result:
                        result = self.chart_api.stock_tick_chart_request_ka10079(
                            stk_cd=data_code,
                            tic_scope=tick_key,
                            upd_stkpc_tp="1",
                            cont_yn=cont_yn,
                            next_key=next_key,
                        )
                        res_cont, res_next = self._extract_tick_cont_headers(result)
                else:
                    result = self.chart_api.stock_tick_chart_request_ka10079(
                        stk_cd=data_code,
                        tic_scope=tick_key,
                        upd_stkpc_tp="1",
                        cont_yn=cont_yn,
                        next_key=next_key,
                    )
                    res_cont, res_next = self._extract_tick_cont_headers(result)

                    # chart_api가 HTTP 연속키 헤더를 숨긴 경우 1회 직접 HTTP로 전환해 page1부터 연속조회 수행
                    if (
                        page_idx == 0
                        and max_pages > 1
                        and res_cont != "Y"
                        and isinstance(result, dict)
                    ):
                        first_raw = result.get("stk_tic_chart_qry") or result.get("stk_dt_pole_chart_qry") or []
                        if 0 < len(first_raw) < target_limit and self._get_bearer_token():
                            http_res, h_cont, h_next = self._fetch_tick_page_http(
                                data_code, tick_key, cont_yn="N", next_key=""
                            )
                            if http_res:
                                self._tick_prefer_direct_http = True
                                result, res_cont, res_next = http_res, h_cont, h_next

                if not result:
                    break

                raw_candles = result.get("stk_tic_chart_qry") or result.get("stk_dt_pole_chart_qry") or []
                if not raw_candles:
                    break

                # 페이지 경계 1봉 중복 제거
                if all_raw and raw_candles:
                    prev_last = all_raw[-1]
                    curr_first = raw_candles[0]
                    if (
                        prev_last.get("cntr_tm") == curr_first.get("cntr_tm")
                        and prev_last.get("cur_prc") == curr_first.get("cur_prc")
                        and prev_last.get("trde_qty") == curr_first.get("trde_qty")
                    ):
                        raw_candles = raw_candles[1:]

                all_raw.extend(raw_candles)
                if len(all_raw) >= target_limit:
                    break
                if res_cont != "Y" or not res_next:
                    break
                cont_yn = "Y"
                next_key = res_next

            if not all_raw:
                return [dict(c) for c in cached_bars[-target_limit:]] if cached_bars else []

            fresh_sorted = self._parse_raw_tick_candles(all_raw)
            if has_warm_cache:
                merged = self._merge_tick_cache(cached_bars, fresh_sorted, max_keep=max(2400, target_limit))
            else:
                merged = fresh_sorted[-max(2400, target_limit):]

            with self._tick_cache_lock:
                self._tick_cache[cache_key] = {
                    "candles": merged,
                    "last_ts": time.time(),
                    "target_limit": max(cached_target, target_limit),
                }

            return [dict(c) for c in merged[-target_limit:]]
        except Exception as e:
            logger.error(f"Error fetching tick data for {stock_code}: {e}")
            return [dict(c) for c in cached_bars[-target_limit:]] if cached_bars else []


    def get_daily_candles(self, stock_code: str, last_n_days: int = 200) -> list:
        """
        주식 종목의 일봉 차트 데이터를 조회합니다.
        """
        data_code = self._get_data_code(stock_code)
        logger.info(f"Fetching daily candles for stock code {data_code}...")
        try:
            import datetime
            today_str = datetime.datetime.now().strftime("%Y%m%d")
            result = self.chart_api.stock_daily_chart_request_ka10081(
                stk_cd=data_code,
                base_dt=today_str,
                upd_stkpc_tp="1"
            )
            if not result:
                return []
                
            raw_candles = result.get("stk_dt_pole_chart_qry", [])
            if not raw_candles:
                return []
                
            parsed_candles = []
            for item in raw_candles:
                raw_time = item.get("dt", "").strip()
                if len(raw_time) < 8:
                    continue
                date_only = f"{raw_time[:4]}-{raw_time[4:6]}-{raw_time[6:8]}"
                dt_str = f"{date_only} 09:00:00"
                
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
                    "time": dt_str,
                    "date": date_only,
                    "open": open_prc,
                    "high": high_prc,
                    "low": low_prc,
                    "close": close_prc,
                    "volume": volume,
                    "trde_prica": trde_prica if trde_prica > 0 else (close_prc * volume) / 1_000_000.0,
                })
                
            parsed_candles.sort(key=lambda x: x["time"])
            return parsed_candles[-last_n_days:]
        except Exception as e:
            logger.error(f"Error fetching daily candles: {e}")
            return []

    def get_weekly_candles_from_daily(self, daily_candles: list) -> list:
        """
        일봉 캔들 데이터를 바탕으로 주봉 캔들을 합성(Synthesize)합니다.
        ISO 주차(Calendar week)를 기준으로 월요일~일요일 데이터를 묶습니다.
        """
        if not daily_candles:
            return []
            
        import datetime
        
        weekly_dict = {}
        for c in daily_candles:
            date_str = c["date"]  # "YYYY-MM-DD"
            try:
                dt_obj = datetime.datetime.strptime(date_str, "%Y-%m-%d")
                # ISO 주차 기준 (year, week, weekday)
                iso_year, iso_week, _ = dt_obj.isocalendar()
                week_key = f"{iso_year}-W{iso_week:02d}"
            except Exception:
                continue
                
            if week_key not in weekly_dict:
                weekly_dict[week_key] = {
                    "time": c["time"], # 주차의 첫 거래일 시간
                    "date": date_str,
                    "open": c["open"],
                    "high": c["high"],
                    "low": c["low"],
                    "close": c["close"],
                    "volume": c["volume"]
                }
            else:
                w = weekly_dict[week_key]
                w["high"] = max(w["high"], c["high"])
                w["low"] = min(w["low"], c["low"])
                w["close"] = c["close"] # 마지막 날의 종가
                w["volume"] += c["volume"]
                w["date"] = date_str # 주차의 마지막 거래일 기준
                w["time"] = c["time"]
                
        # 딕셔너리 값을 리스트로 변환하고 시간순으로 정렬
        sorted_weeks = sorted(weekly_dict.values(), key=lambda x: x["time"])
        return sorted_weeks

    def get_stock_name(self, stock_code: str) -> str:
        """
        주식 종목의 이름을 조회합니다.
        """
        logger.info(f"Fetching stock name for stock code {stock_code}...")
        try:
            # 데이터 조회용이므로 원본 코드를 그대로 사용
            code = stock_code
            result = self.stock_info_api.basic_stock_information_request_ka10001(stock_code=code)
            if result and result.get("return_code") == 0:
                name = result.get("stk_nm", "").strip()
                if name:
                    return name
            err_msg = result.get("return_msg") if result else "Empty API response"
            logger.error(f"Failed to fetch stock name for {code}: {err_msg}")
            return None
        except Exception as e:
            logger.error(f"Error in get_stock_name for {stock_code}: {e}")
            return None

    def get_stock_basic_info(self, stock_code: str) -> dict:
        """
        주식 종목의 기본 정보(유통주식수 등)를 조회합니다.
        """
        try:
            code = stock_code
            result = self.stock_info_api.basic_stock_information_request_ka10001(stock_code=code)
            if result and result.get("return_code") == 0:
                dstr_stk_str = str(result.get("dstr_stk", "")).strip()
                dstr_rt_str = str(result.get("dstr_rt", "")).strip()
                flo_stk_str = str(result.get("flo_stk", "")).strip()
                mac_str = str(result.get("mac", "")).strip()
                
                return {
                    "name": result.get("stk_nm", "").strip(),
                    "dstr_stk": int(dstr_stk_str) if dstr_stk_str else 0,
                    "dstr_rt": float(dstr_rt_str) if dstr_rt_str else 0.0,
                    "flo_stk": int(flo_stk_str) if flo_stk_str else 0,
                    "mac": mac_str
                }
            return None
        except Exception as e:
            logger.error(f"Error in get_stock_basic_info for {stock_code}: {e}")
            return None

    def get_stock_names(self, stock_codes: list) -> dict:
        """
        여러 주식 종목의 이름을 일괄 조회합니다.
        """
        if not stock_codes:
            return {}
            
        logger.info(f"Fetching stock names for {len(stock_codes)} codes in batch...")
        # 데이터 조회용이므로 원본 코드를 그대로 사용
        codes = [c for c in stock_codes if c]
        chunk_size = 50
        result_map = {}
        
        for i in range(0, len(codes), chunk_size):
            chunk = codes[i:i + chunk_size]
            code_str = "|".join(chunk)
            try:
                result = self.stock_info_api.watchlist_stock_information_request_ka10095(stock_code=code_str)
                if result and result.get("return_code") == 0:
                    items = result.get("atn_stk_infr", [])
                    for item in items:
                        cd = item.get("stk_cd", "").strip()
                        nm = item.get("stk_nm", "").strip()
                        if cd and nm:
                            result_map[cd] = nm
                else:
                    err_msg = result.get("return_msg") if result else "No response"
                    logger.error(f"Batch stock info request failed for chunk {i}: {err_msg}")
            except Exception as e:
                logger.error(f"Error in batch stock info query for chunk {i}: {e}")
                
        return result_map

    def get_top_fluctuation_stocks(self, market_type: str = "000", limit: int = 100) -> list:
        """
        대비 상승률 상위 종목 코드를 조회합니다.
        """
        logger.info("Fetching top price change rate stocks...")
        try:
            result = self.rank_api.top_day_over_day_change_rate_request_ka10027(
                mrkt_tp=market_type,
                sort_tp="1",
                trde_qty_cnd="0000",
                stk_cnd="0",
                crd_cnd="0",
                updown_incls="1",
                pric_cnd="0",
                trde_prica_cnd="0",
                stex_tp="3"
            )
            if not result:
                return []
            
            raw_list = result.get("pred_pre_flu_rt_upper", [])
            codes = []
            for item in raw_list[:limit]:
                code = item.get("stk_cd", "").strip()
                if code:
                    codes.append(code)
            return codes
        except Exception as e:
            logger.error(f"Error fetching top price change rate stocks: {e}")
            return []

    def _get_market_condition_api(self):
        mc = getattr(self, "market_condition_api", None)
        if mc is None:
            mc = MarketCondition(base_url=self.base_url, token_manager=self.token_manager)
            self.market_condition_api = mc
        return mc

    def get_nxt_hoga(self, stock_code: str) -> dict:
        """
        NXT 시장의 실시간 최우선 매수/매도 호가를 조회합니다.
        """
        try:
            mc = self._get_market_condition_api()
            clean_code = self._sanitize_code(stock_code)
            nxt_code = clean_code + "_NX"
            
            result = mc.stock_quote_request_ka10004(stock_code=nxt_code)
            if not result or result.get("return_code") != 0:
                return None
                
            def _safe_hoga_num(raw_v) -> float:
                s = str(raw_v or "").replace(",", "").replace("+", "").replace("-", "").strip()
                return float(s) if s else 0.0

            return {
                "best_ask": _safe_hoga_num(result.get("sel_fpr_bid")), # 최우선 매도호가
                "best_bid": _safe_hoga_num(result.get("buy_fpr_bid")), # 최우선 매수호가
            }
        except Exception as e:
            logger.debug(f"NXT hoga unavailable for {stock_code}: {e}")
            return None

    def get_hoga_ask_volume(self, stock_code: str) -> dict:
        """
        특정 종목의 실시간 호가 잔량을 조회하여, 매도 1호가~5호가의 총 잔량 금액을 계산합니다.
        """
        try:
            mc = self._get_market_condition_api()
            clean_code = self._sanitize_code(stock_code)
            
            # 주간/야간 자동 판별 (기존 로직 재사용)
            data_code = self._get_data_code(clean_code)
            
            result = mc.stock_quote_request_ka10004(stock_code=data_code)
            if not result or result.get("return_code") != 0:
                return None

            def _h_num(raw_v) -> float:
                s = str(raw_v or "").replace(",", "").replace("+", "").replace("-", "").strip()
                return float(s) if s else 0.0

            ask_amount = 0.0
            
            # 1호가
            price1 = abs(_h_num(result.get("sel_fpr_bid")))
            vol1 = abs(_h_num(result.get("sel_fpr_req")))
            ask_amount += (price1 * vol1)
            
            # 2~5호가
            for i in range(2, 6):
                price = abs(_h_num(result.get(f"sel_{i}th_pre_bid")))
                vol = abs(_h_num(result.get(f"sel_{i}th_pre_req")))
                ask_amount += (price * vol)
                
            return {
                "total_ask_5_amount": ask_amount
            }
            
        except Exception as e:
            logger.error(f"Error fetching hoga ask volume for {stock_code}: {e}")
            return None

    def get_orderable_cash_100pct(self) -> float:
        """
        미수(신용) 없는 현금 100% 주문가능금액(kt00001 '100stk_ord_alow_amt') 조회.
        실패 시 kt00018 추정자산에서 안전 폴백.
        """
        try:
            res = self.account_api.deposit_detail_status_request_kt00001(qry_tp="3")
            if res and res.get("return_code", 0) == 0:
                amt = float(str(res.get("100stk_ord_alow_amt", "0") or "0"))
                if amt >= 0:
                    return amt
        except Exception as e:
            logger.debug(f"kt00001 주문가능현금 조회 예외: {e}")
        return 0.0

    def get_unfilled_orders(self) -> list:
        """
        실전 계좌의 미체결 주문 목록을 조회합니다. (ka10075 'oso' 및 'ccld_nccld_qry' 응답 모두 호환)
        """
        try:
            result = self.account_api.unfilled_orders_request_ka10075(
                all_stk_tp="0", # 0: 전체
                trde_tp="0",    # 0: 전체
                stex_tp="0"     # 0: 전체
            )
            if not result:
                return []
                
            raw_list = result.get("oso") or result.get("ccld_nccld_qry") or []
            unfilled = []
            for item in raw_list:
                qty_str = str(item.get("oso_qty", item.get("nccld_qty", "0")) or "0").strip()
                try:
                    u_qty = int(float(qty_str))
                except ValueError:
                    u_qty = 0
                if u_qty > 0:
                    px_str = str(item.get("ord_pric", item.get("ord_uv", "0")) or "0").lstrip("+-").strip()
                    unfilled.append({
                        "order_no": str(item.get("ord_no", "")).strip(),
                        "code": self._sanitize_code(item.get("stk_cd", "")),
                        "name": str(item.get("stk_nm", "")).strip(),
                        "side": str(item.get("io_tp_nm", item.get("sell_buy_tp_nm", ""))).strip(),
                        "unfilled_qty": u_qty,
                        "order_price": float(px_str or "0"),
                        "order_time": str(item.get("tm", item.get("ord_tm", ""))).strip(),
                        "exchange": str(item.get("stex_tp_txt", "")).strip(),
                    })
            return unfilled
        except Exception as e:
            logger.error(f"Error fetching unfilled orders: {e}")
            return []

    def cancel_order(self, order_no: str, stock_code: str, cancel_qty: int, exchange_override: str = None) -> dict:
        """
        미체결 주문을 취소합니다.
        """
        clean_code = self._sanitize_code(stock_code)
        dmst_stex_tp, _, _ = self._determine_exchange_and_order_type("0", stock_code=clean_code)
        if exchange_override:
            dmst_stex_tp = str(exchange_override).strip().upper()
        logger.warning(f"⚠️ SENDING CANCEL ORDER: No={order_no}, Code={clean_code}, Qty={cancel_qty}, Exchange={dmst_stex_tp}")
        try:
            result = self.order_api.stock_cancel_order_request_kt10003(
                dmst_stex_tp=dmst_stex_tp,
                orig_ord_no=order_no,
                stk_cd=clean_code,
                cncl_qty=str(cancel_qty)
            )
            return result
        except Exception as e:
            logger.error(f"Error cancelling order {order_no}: {e}")
            return None

    def get_recent_ticks_ka10003(self, stock_code: str, limit: int = 80) -> list:
        """
        최근 체결 내역(ka10003)을 1회 조회하여 웹소켓 신규 편입 직후 ExecutionStrengthEngine 워밍업에 사용합니다.
        반환: 과거->최신 순 틱 리스트 (price, qty, raw_15, time, gangdo, accum_volume)
        """
        data_code = self._get_data_code(stock_code)
        try:
            res = self.stock_info_api.daily_stock_price_request_ka10003(stock_code=data_code)
            if not res or not isinstance(res, dict):
                return []
            items = res.get("cntr_infr") or []
            parsed = []
            for item in items[:max(1, int(limit))]:
                raw_q = str(item.get("cntr_trde_qty", "0") or "0").strip()
                raw_p = str(item.get("cur_prc", "0") or "0").strip()
                try:
                    price = abs(float(raw_p.lstrip("+-")))
                    qty = abs(int(float(raw_q.lstrip("+-"))))
                except (ValueError, TypeError):
                    continue
                if price <= 0 or qty <= 0:
                    continue
                parsed.append({
                    "price": price,
                    "qty": qty,
                    "raw_15": raw_q,
                    "time": str(item.get("tm", "") or "").strip(),
                    "gangdo": abs(float(str(item.get("cntr_str", "0") or "0").lstrip("+-") or 0)),
                    "accum_volume": abs(int(float(str(item.get("acc_trde_qty", "0") or "0").lstrip("+-") or 0))),
                })
            parsed.reverse()
            return parsed
        except Exception as e:
            logger.debug(f"ka10003 체결 내역 조회 예외 ({stock_code}): {e}")
            return []

    @staticmethod
    def _parse_signed_int(raw_val) -> int:
        """키움 TR 부호 포함 숫자 문자열(예: '+60195', '-61779', '--28837')을 부호 유지 int로 파싱합니다."""
        s = str(raw_val or "").replace(",", "").strip()
        if not s:
            return 0
        neg = s.startswith("-")
        s_num = s.lstrip("+-").strip()
        if not s_num:
            return 0
        try:
            val = int(round(float(s_num)))
            return -val if neg else val
        except (ValueError, TypeError):
            return 0

    def get_investor_net_buy(self, stock_code: str, date: str = None) -> dict:
        """
        종목별 투자자·기관 매매동향(ka10059, 금액=백만원 단위) 당일 순매수 조회.
        응답 오류·타임아웃·장전 빈 응답 시 예외 없이 4개 필드 모두 0을 반환합니다.
        """
        empty = {
            "foreign_net_buy_krw_m": 0,
            "inst_net_buy_krw_m": 0,
            "retail_net_buy_krw_m": 0,
            "program_net_buy_krw_m": 0,
        }
        try:
            clean_code = self._sanitize_code(stock_code)
            if not clean_code:
                return dict(empty)
            query_dt = str(date or datetime.now().strftime("%Y%m%d")).replace("-", "").replace("/", "").strip()[:8]
            res = self.stock_info_api.stock_data_by_investor_institution_request_ka10059(
                date=query_dt,
                stock_code=clean_code,
                amount_quantity_type="1",
                trade_type="0",
                unit_type="1",
            )
            if not isinstance(res, dict):
                return dict(empty)
            if "return_code" in res and res.get("return_code") not in (0, "0", None):
                return dict(empty)
            rows = res.get("stk_invsr_orgn")
            if not isinstance(rows, list) or not rows:
                return dict(empty)

            target_row = None
            for row in rows:
                if not isinstance(row, dict):
                    continue
                row_dt = str(row.get("dt", "") or "").replace("-", "").replace("/", "").strip()[:8]
                if row_dt and row_dt == query_dt:
                    target_row = row
                    break
            if target_row is None:
                valid_rows = [r for r in rows if isinstance(r, dict)]
                if not valid_rows:
                    return dict(empty)
                valid_rows.sort(
                    key=lambda r: str(r.get("dt", "") or "").replace("-", "").replace("/", "").strip()[:8],
                    reverse=True,
                )
                target_row = valid_rows[0]

            prog_raw = None
            for k in ("prgrm_trde", "prgrm", "program", "prgrm_net_buy", "prg_trde"):
                if k in target_row and target_row.get(k) not in (None, ""):
                    prog_raw = target_row.get(k)
                    break

            return {
                "foreign_net_buy_krw_m": self._parse_signed_int(target_row.get("frgnr_invsr")),
                "inst_net_buy_krw_m": self._parse_signed_int(target_row.get("orgn")),
                "retail_net_buy_krw_m": self._parse_signed_int(target_row.get("ind_invsr")),
                "program_net_buy_krw_m": self._parse_signed_int(prog_raw),
            }
        except Exception as e:
            logger.debug(f"ka10059 투자자별 순매수 조회 예외 ({stock_code}): {e}")
            return dict(empty)

    @staticmethod
    def _parse_signed_float(raw) -> float:
        if raw is None:
            return 0.0
        s = str(raw).strip().replace(",", "").replace("+", "")
        if not s:
            return 0.0
        try:
            return float(s)
        except (ValueError, TypeError):
            return 0.0

    def get_after_market_ranking_ka10098(
        self,
        mrkt_tp: str = "001",
        sort_base: str = "1",
        stk_cnd: str = "16",
        trde_qty_cnd: str = "0",
        crd_cnd: str = "0",
        trde_prica: str = "30",
        limit: int = 80,
    ) -> list:
        """시간외 단일가 등락율 순위 조회(ka10098)."""
        try:
            res = self.rank_api.after_market_price_change_rate_ranking_request_ka10098(
                mrkt_tp=mrkt_tp,
                sort_base=sort_base,
                stk_cnd=stk_cnd,
                trde_qty_cnd=trde_qty_cnd,
                crd_cnd=crd_cnd,
                trde_prica=trde_prica,
            )
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return []
            out = []
            for row in (res.get("ovt_sigpric_flu_rt_rank") or [])[:limit]:
                cc = self._sanitize_code(row.get("stk_cd", ""))
                if not cc or cc == "000000":
                    continue
                out.append({
                    "code": cc,
                    "name": str(row.get("stk_nm", "") or cc).strip(),
                    "rank": self._parse_signed_int(row.get("rank")),
                    "cur_prc": abs(self._parse_signed_float(row.get("cur_prc"))),
                    "flu_rt": self._parse_signed_float(row.get("flu_rt")),
                    "sel_tot_req": abs(self._parse_signed_int(row.get("sel_tot_req"))),
                    "buy_tot_req": abs(self._parse_signed_int(row.get("buy_tot_req"))),
                    "acc_trde_qty": abs(self._parse_signed_int(row.get("acc_trde_qty"))),
                    "acc_trde_prica_raw": abs(self._parse_signed_float(row.get("acc_trde_prica"))),
                    "tdy_close_pric": abs(self._parse_signed_float(row.get("tdy_close_pric"))),
                    "tdy_close_flu_rt": self._parse_signed_float(row.get("tdy_close_pric_flu_rt")),
                })
            return out
        except Exception as e:
            logger.debug(f"ka10098 시간외 단일가 순위 조회 예외 ({mrkt_tp}): {e}")
            return []

    def get_after_hours_single_price_ka10087(self, stock_code: str) -> dict:
        """종목별 시간외 단일가 상세 호가/체결 조회(ka10087) + 허매수·거래대금 산출."""
        clean_code = self._sanitize_code(stock_code)
        if not clean_code or clean_code == "000000":
            return {}
        try:
            res = self.market_condition_api.after_hours_single_price_request_ka10087(stock_code=clean_code)
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return {}
            cur_prc = abs(self._parse_signed_float(res.get("ovt_sigpric_cur_prc")))
            acc_qty = abs(self._parse_signed_int(res.get("ovt_sigpric_acc_trde_qty")))
            flu_rt = self._parse_signed_float(res.get("ovt_sigpric_flu_rt"))
            buy_tot = abs(self._parse_signed_int(res.get("ovt_sigpric_buy_bid_tot_req")))
            sel_tot = abs(self._parse_signed_int(res.get("ovt_sigpric_sel_bid_tot_req")))
            buy_1 = abs(self._parse_signed_int(res.get("ovt_sigpric_buy_bid_qty_1")))
            buy_4 = abs(self._parse_signed_int(res.get("ovt_sigpric_buy_bid_qty_4")))
            buy_5 = abs(self._parse_signed_int(res.get("ovt_sigpric_buy_bid_qty_5")))
            buy_bid_1 = abs(self._parse_signed_float(res.get("ovt_sigpric_buy_bid_1")))

            ah_tv_krw = cur_prc * float(acc_qty)
            is_limit_up = bool(flu_rt >= 9.5 and sel_tot == 0 and buy_bid_1 > 0)
            bid1_conc = (buy_1 / buy_tot) if buy_tot > 0 else 0.0
            tail_conc = ((buy_4 + buy_5) / buy_tot) if buy_tot > 0 else 0.0
            buy_notional_krw = float(buy_tot) * cur_prc
            fake_bid_flag = bool(
                (not is_limit_up and buy_tot > 0 and bid1_conc < 0.15 and tail_conc > 0.65)
                or (ah_tv_krw < 100_000_000.0 and buy_notional_krw / max(ah_tv_krw, 1.0) > 15.0)
            )
            return {
                "code": clean_code,
                "cur_prc": cur_prc,
                "acc_trde_qty": acc_qty,
                "ah_tv_krw": ah_tv_krw,
                "ah_tv_eok": ah_tv_krw / 100_000_000.0,
                "flu_rt": flu_rt,
                "buy_tot_req": buy_tot,
                "sel_tot_req": sel_tot,
                "bid1_concentration": round(bid1_conc, 4),
                "is_limit_up": is_limit_up,
                "fake_bid_flag": fake_bid_flag,
            }
        except Exception as e:
            logger.debug(f"ka10087 시간외 단일가 상세 조회 예외 ({stock_code}): {e}")
            return {}

    def get_expected_execution_ranking_ka10029(
        self,
        mrkt_tp: str = "001",
        sort_tp: str = "1",
        trde_qty_cnd: str = "10",
        stk_cnd: str = "4",
        crd_cnd: str = "0",
        pric_cnd: str = "8",
        stex_tp: str = "1",
        limit: int = 80,
    ) -> list:
        """동시호가 예상체결 등락률 상위 조회(ka10029)."""
        try:
            res = self.rank_api.top_expected_execution_change_rate_request_ka10029(
                mrkt_tp=mrkt_tp,
                sort_tp=sort_tp,
                trde_qty_cnd=trde_qty_cnd,
                stk_cnd=stk_cnd,
                crd_cnd=crd_cnd,
                pric_cnd=pric_cnd,
                stex_tp=stex_tp,
            )
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return []
            out = []
            for row in (res.get("exp_cntr_flu_rt_upper") or [])[:limit]:
                cc = self._sanitize_code(row.get("stk_cd", ""))
                if not cc or cc == "000000":
                    continue
                exp_prc = abs(self._parse_signed_float(row.get("exp_cntr_pric")))
                base_prc = abs(self._parse_signed_float(row.get("base_pric")))
                exp_qty = abs(self._parse_signed_int(row.get("exp_cntr_qty")))
                sel_req = abs(self._parse_signed_int(row.get("sel_req")))
                buy_req = abs(self._parse_signed_int(row.get("buy_req")))
                sel_bid = abs(self._parse_signed_float(row.get("sel_bid")))
                buy_bid = abs(self._parse_signed_float(row.get("buy_bid")))
                exp_tv_krw = exp_prc * float(exp_qty)
                out.append({
                    "code": cc,
                    "name": str(row.get("stk_nm", "") or cc).strip(),
                    "exp_prc": exp_prc,
                    "base_prc": base_prc,
                    "flu_rt": self._parse_signed_float(row.get("flu_rt")),
                    "exp_qty": exp_qty,
                    "exp_tv_krw": exp_tv_krw,
                    "exp_tv_eok": exp_tv_krw / 100_000_000.0,
                    "sel_req": sel_req,
                    "buy_req": buy_req,
                    "sel_bid": sel_bid,
                    "buy_bid": buy_bid,
                    "imbal_ratio": buy_req / max(sel_req, 1),
                })
            return out
        except Exception as e:
            logger.debug(f"ka10029 예상체결 순위 조회 예외 ({mrkt_tp}, stex={stex_tp}): {e}")
            return []

    def get_top_trading_value_rows_ka10032(
        self,
        mrkt_tp: str = "000",
        mang_stk_incls: str = "0",
        stex_tp: str = "3",
        limit: int = 60,
    ) -> list:
        """거래대금 상위 정형 리스트(ka10032)."""
        try:
            res = self.rank_api.top_trading_value_request_ka10032(
                mrkt_tp=mrkt_tp,
                mang_stk_incls=mang_stk_incls,
                stex_tp=stex_tp,
            )
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return []
            out = []
            for idx, row in enumerate((res.get("trde_prica_upper") or [])[:limit], start=1):
                cc = self._sanitize_code(row.get("stk_cd", ""))
                if not cc or cc == "000000":
                    continue
                cur_prc = abs(self._parse_signed_float(row.get("cur_prc")))
                qty = abs(self._parse_signed_int(row.get("now_trde_qty")))
                raw_tp = abs(self._parse_signed_float(row.get("trde_prica")))
                tv_eok = (raw_tp / 100.0) if raw_tp > 0 else (cur_prc * qty / 100_000_000.0)
                out.append({
                    "code": cc,
                    "name": str(row.get("stk_nm", "") or cc).strip(),
                    "rank": self._parse_signed_int(row.get("now_rank")) or idx,
                    "cur_prc": cur_prc,
                    "flu_rt": self._parse_signed_float(row.get("flu_rt")),
                    "sel_bid": abs(self._parse_signed_float(row.get("sel_bid"))),
                    "buy_bid": abs(self._parse_signed_float(row.get("buy_bid"))),
                    "now_trde_qty": qty,
                    "tv_eok": tv_eok,
                })
            return out
        except Exception as e:
            logger.debug(f"ka10032 거래대금 상위 정형 조회 예외 ({mrkt_tp}): {e}")
            return []

    def get_sudden_volume_surge_ka10023(
        self,
        mrkt_tp: str = "000",
        sort_tp: str = "2",
        tm_tp: str = "2",
        tm: str = "",
        trde_qty_tp: str = "10",
        stk_cnd: str = "20",
        pric_tp: str = "8",
        stex_tp: str = "3",
        limit: int = 60,
    ) -> list:
        """거래량 급증 종목 조회(ka10023, tm_tp='1':분 / '2':전일)."""
        try:
            res = self.rank_api.sudden_increase_trading_volume_request_ka10023(
                mrkt_tp=mrkt_tp,
                sort_tp=sort_tp,
                tm_tp=tm_tp,
                trde_qty_tp=trde_qty_tp,
                stk_cnd=stk_cnd,
                pric_tp=pric_tp,
                stex_tp=stex_tp,
                tm=tm,
            )
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return []
            out = []
            for row in (res.get("trde_qty_sdnin") or [])[:limit]:
                cc = self._sanitize_code(row.get("stk_cd", ""))
                if not cc or cc == "000000":
                    continue
                out.append({
                    "code": cc,
                    "name": str(row.get("stk_nm", "") or cc).strip(),
                    "cur_prc": abs(self._parse_signed_float(row.get("cur_prc"))),
                    "flu_rt": self._parse_signed_float(row.get("flu_rt")),
                    "prev_trde_qty": abs(self._parse_signed_int(row.get("prev_trde_qty"))),
                    "now_trde_qty": abs(self._parse_signed_int(row.get("now_trde_qty"))),
                    "sdnin_qty": abs(self._parse_signed_int(row.get("sdnin_qty"))),
                    "sdnin_rt": self._parse_signed_float(row.get("sdnin_rt")),
                })
            return out
        except Exception as e:
            logger.debug(f"ka10023 거래량 급증 조회 예외 ({mrkt_tp}, tm_tp={tm_tp}): {e}")
            return []

    def get_vi_triggered_stocks_ka10054(
        self,
        market_type: str = "000",
        before_market_type: str = "1",
        motion_direction: str = "1",
        motion_type: str = "0",
        stock_exchange_type: str = "3",
    ) -> list:
        """변동성완화장치(VI) 발동 종목 조회(ka10054)."""
        try:
            res = self.stock_info_api.volatility_mitigation_device_triggered_stocks_request_ka10054(
                market_type=market_type,
                before_market_type=before_market_type,
                motion_type=motion_type,
                motion_direction=motion_direction,
                stock_exchange_type=stock_exchange_type,
            )
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return []
            out = []
            for row in (res.get("motn_stk") or []):
                cc = self._sanitize_code(row.get("stk_cd", ""))
                if not cc or cc == "000000":
                    continue
                out.append({
                    "code": cc,
                    "name": str(row.get("stk_nm", "") or cc).strip(),
                    "motn_pric": abs(self._parse_signed_float(row.get("motn_pric"))),
                    "acc_trde_qty": abs(self._parse_signed_int(row.get("acc_trde_qty"))),
                    "proc_time": str(row.get("trde_cntr_proc_time", "") or "").strip(),
                    "release_time": str(row.get("virelis_time", "") or "").strip(),
                    "viaplc_tp": str(row.get("viaplc_tp", "") or "").strip(),
                    "vimotn_cnt": abs(self._parse_signed_int(row.get("vimotn_cnt"))),
                    "open_pre_flu_rt": self._parse_signed_float(row.get("open_pric_pre_flu_rt")),
                    "stex_tp": str(row.get("stex_tp", "") or "").strip(),
                })
            return out
        except Exception as e:
            logger.debug(f"ka10054 VI 발동 조회 예외: {e}")
            return []

    def get_theme_groups_ka90001(
        self,
        qry_tp: str = "0",
        date_tp: str = "1",
        flu_pl_amt_tp: str = "3",
        stex_tp: str = "3",
        thema_nm: str = "",
        stk_cd: str = "",
    ) -> list:
        """테마 그룹 순위/목록 조회(ka90001)."""
        try:
            res = self.theme_api.theme_group_list_request_ka90001(
                qry_tp=qry_tp,
                date_tp=date_tp,
                flu_pl_amt_tp=flu_pl_amt_tp,
                stex_tp=stex_tp,
                stk_cd=stk_cd,
                thema_nm=thema_nm,
            )
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return []
            out = []
            for row in (res.get("thema_grp") or []):
                grp_cd = str(row.get("thema_grp_cd", "") or "").strip()
                nm = str(row.get("thema_nm", "") or "").strip()
                if not grp_cd:
                    continue
                out.append({
                    "thema_grp_cd": grp_cd,
                    "thema_nm": nm,
                    "stk_num": self._parse_signed_int(row.get("stk_num")),
                    "flu_rt": self._parse_signed_float(row.get("flu_rt")),
                    "rising_stk_num": self._parse_signed_int(row.get("rising_stk_num")),
                    "fall_stk_num": self._parse_signed_int(row.get("fall_stk_num")),
                    "dt_prft_rt": self._parse_signed_float(row.get("dt_prft_rt")),
                    "main_stk": str(row.get("main_stk", "") or "").strip(),
                })
            return out
        except Exception as e:
            logger.debug(f"ka90001 테마 그룹 조회 예외: {e}")
            return []

    def get_theme_components_ka90002(
        self,
        thema_grp_cd: str,
        stex_tp: str = "3",
        date_tp: str = "1",
    ) -> dict:
        """테마 구성종목 조회(ka90002)."""
        grp = str(thema_grp_cd or "").strip()
        if not grp:
            return {"flu_rt": 0.0, "stocks": []}
        try:
            res = self.theme_api.theme_component_stocks_request_ka90002(
                thema_grp_cd=grp,
                stex_tp=stex_tp,
                date_tp=date_tp,
            )
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return {"flu_rt": 0.0, "stocks": []}
            stocks = []
            for row in (res.get("thema_comp_stk") or []):
                cc = self._sanitize_code(row.get("stk_cd", ""))
                if not cc or cc == "000000":
                    continue
                cur_prc = abs(self._parse_signed_float(row.get("cur_prc")))
                qty = abs(self._parse_signed_int(row.get("acc_trde_qty")))
                stocks.append({
                    "code": cc,
                    "name": str(row.get("stk_nm", "") or cc).strip(),
                    "cur_prc": cur_prc,
                    "flu_rt": self._parse_signed_float(row.get("flu_rt")),
                    "acc_trde_qty": qty,
                    "est_tv_eok": (cur_prc * float(qty)) / 100_000_000.0,
                })
            return {
                "flu_rt": self._parse_signed_float(res.get("flu_rt")),
                "dt_prft_rt": self._parse_signed_float(res.get("dt_prft_rt")),
                "stocks": stocks,
            }
        except Exception as e:
            logger.debug(f"ka90002 테마 구성종목 조회 예외 ({thema_grp_cd}): {e}")
            return {"flu_rt": 0.0, "stocks": []}

    # -----------------------------------------------------------------------
    # 업종 지수 · 구성종목 · 차트 래퍼 (ka20001 ~ ka20009)
    # -----------------------------------------------------------------------

    def get_sector_current_price_ka20001(self, mrkt_tp: str = "0", inds_cd: str = "001") -> dict:
        """업종 현재가 및 장중 시간대별 흐름 조회(ka20001)."""
        try:
            res = self.sector_api.industry_current_price_request_ka20001(
                mrkt_tp=str(mrkt_tp),
                inds_cd=str(inds_cd).zfill(3),
            )
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return {}
            return {
                "inds_cd": str(inds_cd).zfill(3),
                "cur_prc": abs(self._parse_signed_float(res.get("cur_prc"))),
                "pred_pre": self._parse_signed_float(res.get("pred_pre")),
                "flu_rt": self._parse_signed_float(res.get("flu_rt")),
                "trde_qty": abs(self._parse_signed_int(res.get("trde_qty"))),
                "trde_prica": abs(self._parse_signed_int(res.get("trde_prica"))),
                "open_pric": abs(self._parse_signed_float(res.get("open_pric"))),
                "high_pric": abs(self._parse_signed_float(res.get("high_pric"))),
                "low_pric": abs(self._parse_signed_float(res.get("low_pric"))),
                "rising": abs(self._parse_signed_int(res.get("rising"))),
                "fall": abs(self._parse_signed_int(res.get("fall"))),
                "timeline": list(res.get("inds_cur_prc_tm") or []),
            }
        except Exception as e:
            logger.debug(f"ka20001 업종현재가 조회 예외 ({inds_cd}): {e}")
            return {}

    def get_sector_stocks_ka20002(self, mrkt_tp: str = "0", inds_cd: str = "001", stex_tp: str = "3", max_pages: int = 4) -> list:
        """업종별 구성종목 현재가 조회(ka20002, 연속조회 포함)."""
        out = []
        seen = set()
        cont_yn = "N"
        next_key = ""
        try:
            for _ in range(max(1, int(max_pages))):
                res = self.sector_api.industrywise_stock_price_request_ka20002(
                    mrkt_tp=str(mrkt_tp),
                    inds_cd=str(inds_cd).zfill(3),
                    stex_tp=str(stex_tp),
                    cont_yn=cont_yn,
                    next_key=next_key,
                )
                if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                    break
                for row in (res.get("inds_stkpc") or []):
                    cc = self._sanitize_code(row.get("stk_cd", ""))
                    if not cc or cc == "000000" or cc in seen:
                        continue
                    seen.add(cc)
                    out.append({
                        "code": cc,
                        "name": str(row.get("stk_nm", "") or cc).strip(),
                        "cur_prc": abs(self._parse_signed_float(row.get("cur_prc"))),
                        "flu_rt": self._parse_signed_float(row.get("flu_rt")),
                        "now_trde_qty": abs(self._parse_signed_int(row.get("now_trde_qty"))),
                    })
                if str(res.get("cont-yn", "N")).upper() != "Y" or not str(res.get("next-key", "") or "").strip():
                    break
                cont_yn = "Y"
                next_key = str(res.get("next-key", "")).strip()
            return out
        except Exception as e:
            logger.debug(f"ka20002 업종별주가 조회 예외 ({inds_cd}): {e}")
            return out

    def get_all_sector_indices_ka20003(self, inds_cd: str = "001") -> list:
        """전업종 지수 조회(ka20003). inds_cd='001'(코스피 계열) 또는 '101'(코스닥 계열)."""
        try:
            res = self.sector_api.all_industries_index_request_ka20003(inds_cd=str(inds_cd).zfill(3))
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return []
            out = []
            for row in (res.get("all_inds_idex") or []):
                cd = str(row.get("stk_cd", "") or "").strip()
                if not cd:
                    continue
                out.append({
                    "inds_cd": cd,
                    "inds_nm": str(row.get("stk_nm", "") or "").strip(),
                    "cur_prc": abs(self._parse_signed_float(row.get("cur_prc"))),
                    "pred_pre": self._parse_signed_float(row.get("pred_pre")),
                    "flu_rt": self._parse_signed_float(row.get("flu_rt")),
                    "trde_qty": abs(self._parse_signed_int(row.get("trde_qty"))),
                    "trde_prica": abs(self._parse_signed_int(row.get("trde_prica"))),
                    "rising": abs(self._parse_signed_int(row.get("rising"))),
                    "fall": abs(self._parse_signed_int(row.get("fall"))),
                    "flo_stk_num": abs(self._parse_signed_int(row.get("flo_stk_num"))),
                })
            return out
        except Exception as e:
            logger.debug(f"ka20003 전업종지수 조회 예외 ({inds_cd}): {e}")
            return []

    def _parse_sector_chart_rows(self, rows: list, *, scale_100: bool = True) -> pd.DataFrame:
        if not rows or not isinstance(rows, list):
            return pd.DataFrame()
        div = 100.0 if scale_100 else 1.0
        parsed = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            dt_v = str(row.get("dt") or row.get("cntr_tm") or "").strip()
            c_v = abs(self._parse_signed_float(row.get("cur_prc"))) / div
            if not dt_v or c_v <= 0:
                continue
            parsed.append({
                "date": dt_v,
                "open": abs(self._parse_signed_float(row.get("open_pric"))) / div or c_v,
                "high": abs(self._parse_signed_float(row.get("high_pric"))) / div or c_v,
                "low": abs(self._parse_signed_float(row.get("low_pric"))) / div or c_v,
                "close": c_v,
                "volume": abs(self._parse_signed_int(row.get("trde_qty"))),
            })
        if not parsed:
            return pd.DataFrame()
        df = pd.DataFrame(parsed)
        df = df.sort_values("date").reset_index(drop=True)
        return df

    def get_sector_tick_chart_ka20004(self, inds_cd: str = "001", tic_scope: str = "1") -> pd.DataFrame:
        """업종 틱 차트 조회(ka20004)."""
        try:
            res = self.chart_api.industry_tick_chart_request_ka20004(
                inds_cd=str(inds_cd).zfill(3), tic_scope=str(tic_scope)
            )
            return self._parse_sector_chart_rows((res or {}).get("inds_tic_chart_qry") or [])
        except Exception as e:
            logger.debug(f"ka20004 업종틱차트 조회 예외 ({inds_cd}): {e}")
            return pd.DataFrame()

    def get_sector_minute_chart_ka20005(self, inds_cd: str = "001", tic_scope: str = "5") -> pd.DataFrame:
        """업종 분봉 차트 조회(ka20005)."""
        try:
            res = self.chart_api.industry_minute_chart_request_ka20005(
                inds_cd=str(inds_cd).zfill(3), tic_scope=str(tic_scope)
            )
            return self._parse_sector_chart_rows((res or {}).get("inds_min_pole_qry") or [])
        except Exception as e:
            logger.debug(f"ka20005 업종분봉차트 조회 예외 ({inds_cd}): {e}")
            return pd.DataFrame()

    def get_sector_daily_chart_ka20006(self, inds_cd: str = "001", base_dt: str = "") -> pd.DataFrame:
        """업종 일봉 차트 조회(ka20006)."""
        try:
            bdt = base_dt or datetime.now().strftime("%Y%m%d")
            res = self.chart_api.industry_daily_chart_request_ka20006(
                inds_cd=str(inds_cd).zfill(3), base_dt=str(bdt)
            )
            return self._parse_sector_chart_rows((res or {}).get("inds_dt_pole_qry") or [])
        except Exception as e:
            logger.debug(f"ka20006 업종일봉차트 조회 예외 ({inds_cd}): {e}")
            return pd.DataFrame()

    def get_sector_weekly_chart_ka20007(self, inds_cd: str = "001", base_dt: str = "") -> pd.DataFrame:
        """업종 주봉 차트 조회(ka20007)."""
        try:
            bdt = base_dt or datetime.now().strftime("%Y%m%d")
            res = self.chart_api.industry_weekly_chart_request_ka20007(
                inds_cd=str(inds_cd).zfill(3), base_dt=str(bdt)
            )
            return self._parse_sector_chart_rows((res or {}).get("inds_stk_wk_pole_qry") or [])
        except Exception as e:
            logger.debug(f"ka20007 업종주봉차트 조회 예외 ({inds_cd}): {e}")
            return pd.DataFrame()

    def get_sector_monthly_chart_ka20008(self, inds_cd: str = "001", base_dt: str = "") -> pd.DataFrame:
        """업종 월봉 차트 조회(ka20008)."""
        try:
            bdt = base_dt or datetime.now().strftime("%Y%m%d")
            res = self.chart_api.industry_monthly_chart_request_ka20008(
                inds_cd=str(inds_cd).zfill(3), base_dt=str(bdt)
            )
            return self._parse_sector_chart_rows((res or {}).get("inds_mth_pole_qry") or [])
        except Exception as e:
            logger.debug(f"ka20008 업종월봉차트 조회 예외 ({inds_cd}): {e}")
            return pd.DataFrame()

    def get_sector_daily_price_ka20009(self, mrkt_tp: str = "0", inds_cd: str = "001") -> list:
        """업종별 일별 주가 조회(ka20009)."""
        try:
            res = self.sector_api.industry_daily_current_price_request_ka20009(
                mrkt_tp=str(mrkt_tp), inds_cd=str(inds_cd).zfill(3)
            )
            if not isinstance(res, dict) or res.get("return_code") not in (0, "0", None):
                return []
            return list(res.get("inds_dt_cur_prc") or [])
        except Exception as e:
            logger.debug(f"ka20009 업종일별주가 조회 예외 ({inds_cd}): {e}")
            return []

KiwoomClient = KiwoomRealClient

if __name__ == "__main__":
    client = KiwoomRealClient()
    # 실행 시 간단한 로그인 테스트 진행
    client.test_connection()
