"""
refresh_daily_universe.py - 일봉 5대선 봇(daily_5lines_bot.py) 전용 주도주 100종목 풀 주간 갱신 스크립트

[역할 및 동작]
1. 키움 실전 REST API(ka10099 종목 마스터 + ka10032 거래대금 상위 + ka10027 등락률 상위 + ka10030 회전/거래대금 보강)를
   사용해 KOSPI/KOSDAQ 유동성 상위 후보를 수집하고, ka10081 일봉 기준 최근 20일 일평균 거래대금을 검증합니다.
   (키움 서버 점검·인증 실패·API 장애 시 기존 파일 및 백업을 일절 건드리지 않고 즉시 안전 종료)
2. 제외 필터:
   - ETF (ka10099 market_type='8' 및 ETF 브랜드 접두어·키워드)
   - ETN (ka10099 kind='Q' 및 ETN 키워드)
   - 스팩(SPAC) (companyClassName == '스팩' 및 스팩/기업인수목적 패턴)
   - 우선주 (종목코드 끝자리 != '0' 또는 우선주 명칭)
   - 관리종목 · 정리매매 · 거래정지 종목
   - 주가 1,000원 미만 동전주
   - 일평균 거래대금 50억 미만 소형주
3. 안전장치 & 보유 종목 보호:
   - 유효 수집 종목 수가 50종목 미만이면 덮어쓰기를 중단하고 기존 daily_5lines_universe.json 유지
   - execution/daily_5lines_state.json(Bucket A / Bucket B) 보유 종목은 순위·필터와 무관하게 무조건 100종목 풀에 강제 포함
4. 저장 정책:
   - 기존 execution/daily_5lines_universe.json이 있으면 .tmp/에 타임스탬프 백업
   - 임시 파일 작성 + fsync 후 os.replace로 원자적 교체
"""

import argparse
import importlib.util
import json
import logging
import os
import re
import shutil
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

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

try:
    from real_api_adapter import RealAPIAdapter  # noqa: E402

    HAS_REAL_API = True
    _API_ERR = None
except Exception as _api_err:
    RealAPIAdapter = None
    HAS_REAL_API = False
    _API_ERR = _api_err

DEFAULT_UNIVERSE_PATH = os.path.join(CURRENT_DIR, "daily_5lines_universe.json")
DEFAULT_STATE_PATH = os.path.join(CURRENT_DIR, "daily_5lines_state.json")
DEFAULT_BACKUP_DIR = os.path.join(PROJECT_ROOT, ".tmp")
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")

DEFAULT_TARGET_COUNT = 100
DEFAULT_MIN_VALID_COUNT = 50
DEFAULT_MIN_PRICE = 1000.0
DEFAULT_MIN_AVG_TV_EOK = 50.0

# 공백 접두어 기반 ETF 브랜드 탐지(예: "BNK금융지주", "파워넷" 등 일반주 오탐 방지)
ETF_BRAND_PREFIXES = (
    "KODEX ",
    "TIGER ",
    "KBSTAR ",
    "KINDEX ",
    "ARIRANG ",
    "KOSEF ",
    "HANARO ",
    "ACE ",
    "SOL ",
    "KOACT ",
    "TIMEFOLIO ",
    "WOORI ",
    "RISE ",
    "PLUS ",
    "WON ",
    "KIWOOM ",
    "BNK ",
    "1Q ",
    "TREX ",
    "KTOP ",
    "FOCUS ",
    "SMART ",
    "HK ",
    "마이티 ",
    "파워 ",
    "히어로즈 ",
)
ETF_ETN_NAME_TOKENS = ("ETF", "ETN", "인버스", "레버리지")
SPAC_NAME_RE = re.compile(r"(?:스팩\d*호|제?\d+호\s*스팩|스팩$|스팩\(|기업인수목적|SPAC)", re.IGNORECASE)
PREFERRED_NAME_SUFFIXES = ("우", "우B", "우C", "우(전환)")
BAD_STATUS_TOKENS = ("관리종목", "관리주", "정리매매", "거래정지", "매매거래정지")
MAINTENANCE_MSG_TOKENS = ("점검", "서비스시간", "운영시간", "장애", "접속불가", "마감")

logger = logging.getLogger("RefreshDailyUniverse")


class KiwoomServerUnavailableError(RuntimeError):
    """키움 API 인증 실패·서버 점검·통신 장애 시 기존 유니버스 보호를 위한 중단 예외."""


def configure_refresh_logger() -> None:
    """로그 핸들러 설정."""
    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, f"refresh_daily_universe_{datetime.now().strftime('%Y%m%d')}.log")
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


def normalize_code(raw_code: Any) -> str:
    """KRX 6자리 종목코드 표준화 (_AL/_NX/선행 'A' 제거)."""
    clean = str(raw_code or "").replace("_AL", "").replace("_NX", "").strip().upper()
    if clean.startswith("A") and len(clean) == 7:
        clean = clean[1:]
    if clean.isdigit() and len(clean) < 6:
        clean = clean.zfill(6)
    return clean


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


def _signed_float(val: Any) -> float:
    if val is None:
        return 0.0
    s = str(val).replace(",", "").replace("+", "").strip()
    if not s:
        return 0.0
    try:
        return float(s)
    except (TypeError, ValueError):
        return 0.0


def _is_tr_error(res: Any) -> bool:
    """키움 TR 응답의 서버 오류/점검 여부 판별."""
    if not isinstance(res, dict):
        return True
    ret_code = res.get("return_code", 0)
    try:
        if int(ret_code or 0) != 0:
            return True
    except (TypeError, ValueError):
        return True
    return False


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    """임시 파일 작성 + fsync 후 os.replace로 원자적 JSON 저장."""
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


def _backup_existing_file(universe_path: str, backup_dir: str, now: datetime) -> Optional[str]:
    """기존 유니버스 JSON이 있으면 .tmp/에 백업 복사본 생성."""
    if not os.path.exists(universe_path):
        return None
    os.makedirs(backup_dir, exist_ok=True)
    ts = now.strftime("%Y%m%d_%H%M%S")
    backup_name = f"daily_5lines_universe_backup_{ts}.json"
    backup_path = os.path.join(backup_dir, backup_name)
    suffix = 1
    while os.path.exists(backup_path):
        backup_path = os.path.join(backup_dir, f"daily_5lines_universe_backup_{ts}_{suffix}.json")
        suffix += 1
    shutil.copy2(universe_path, backup_path)
    return backup_path


def _load_existing_universe_map(universe_path: str) -> Dict[str, Dict[str, str]]:
    """직전 유니버스 파일에서 종목명/시장구분 보조 메타 로드."""
    out: Dict[str, Dict[str, str]] = {}
    if not os.path.exists(universe_path):
        return out
    try:
        with open(universe_path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        rows = data.get("stocks", data) if isinstance(data, dict) else data
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                cc = normalize_code(row.get("code", ""))
                if cc:
                    out[cc] = {
                        "name": str(row.get("name") or "").strip(),
                        "market": str(row.get("market") or "").strip().upper(),
                    }
    except Exception as exc:
        logger.debug(f"기존 유니버스 보조 메타 로드 무시({universe_path}): {exc}")
    return out


def _load_held_positions_from_state(state_path: str) -> Dict[str, Dict[str, str]]:
    """execution/daily_5lines_state.json의 Bucket A/B 현재 보유 종목 추출."""
    held: Dict[str, Dict[str, str]] = {}
    if not state_path or not os.path.exists(state_path):
        return held
    try:
        with open(state_path, "r", encoding="utf-8") as fp:
            state = json.load(fp)
    except Exception as exc:
        logger.warning(f"상태 파일 로드 실패({state_path}), 보유 종목 추출 스킵: {exc}")
        return held

    if not isinstance(state, dict):
        return held

    for bucket_key in ("bucket_a", "bucket_b"):
        bucket = state.get(bucket_key) or {}
        for pos in bucket.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            cc = normalize_code(pos.get("code", ""))
            if not cc:
                continue
            qty = int(pos.get("qty", 0) or 0)
            if qty <= 0 and "qty" in pos:
                continue
            held[cc] = {
                "code": cc,
                "name": str(pos.get("name") or "").strip(),
                "market": str(pos.get("market") or "").strip().upper(),
                "bucket": "A" if bucket_key == "bucket_a" else "B",
            }
    return held


def is_excluded_instrument(
    code: str,
    name: str,
    master_info: Optional[Dict[str, Any]] = None,
    etf_codes: Optional[Set[str]] = None,
    extra_status: str = "",
) -> Tuple[bool, str]:
    """
    ETF, ETN, 스팩(SPAC), 우선주(코드 끝자리 != '0'), 관리·정리매매·거래정지 종목 판별.
    반환: (제외여부, 사유)
    """
    cc = normalize_code(code)
    nm = str(name or "").strip()
    nm_up = nm.upper()
    info = master_info or {}

    if len(cc) != 6 or not cc.isalnum():
        return True, "invalid_code"

    # 우선주: 종목코드 끝자리 != '0' 또는 우선주 명칭 패턴
    if not cc.endswith("0"):
        return True, "preferred_code_non_zero"
    if nm and (nm.endswith(PREFERRED_NAME_SUFFIXES) or "(우)" in nm or "우선주" in nm):
        return True, "preferred_name"

    # ETF / ETN
    if etf_codes and cc in etf_codes:
        return True, "etf_master"
    kind = str(info.get("kind") or "").strip().upper()
    if kind == "Q":
        return True, "etn_kind_q"
    cls_up = str(info.get("companyClassName") or "").strip().upper()
    up_nm_up = str(info.get("upName") or "").strip().upper()
    if any(tok in cls_up or tok in up_nm_up for tok in ("ETF", "ETN")):
        return True, "etf_etn_class"
    if any(nm_up.startswith(px) for px in ETF_BRAND_PREFIXES):
        return True, "etf_brand_prefix"
    if any(tok in nm_up for tok in ETF_ETN_NAME_TOKENS):
        return True, "etf_etn_name"

    # 스팩(SPAC)
    if "스팩" in cls_up or "SPAC" in cls_up:
        return True, "spac_class"
    if nm and SPAC_NAME_RE.search(nm):
        return True, "spac_name"

    # 관리·정리매매·거래정지
    status_blob = " ".join(
        str(x or "")
        for x in (
            info.get("state"),
            info.get("auditInfo"),
            info.get("stk_state"),
            extra_status,
            nm,
        )
    )
    for bad_tok in BAD_STATUS_TOKENS:
        if bad_tok in status_blob:
            return True, f"status_{bad_tok}"

    return False, ""


def _fetch_master_metadata(rc: Any) -> Tuple[Dict[str, Dict[str, Any]], Set[str], bool]:
    """ka10099로 KOSPI('0') · KOSDAQ('10') · ETF('8') 마스터 로드."""
    master: Dict[str, Dict[str, Any]] = {}
    etf_codes: Set[str] = set()
    stock_info_api = getattr(rc, "stock_info_api", None)
    if stock_info_api is None or not hasattr(stock_info_api, "stock_information_list_request_ka10099"):
        return master, etf_codes, True

    kospi_ok = False
    kosdaq_ok = False

    for mkt_tp, mkt_label in (("0", "KOSPI"), ("10", "KOSDAQ")):
        try:
            res = stock_info_api.stock_information_list_request_ka10099(market_type=mkt_tp)
            if _is_tr_error(res):
                logger.warning(f"ka10099({mkt_tp}) 비정상 응답: {res}")
                continue
            items = (res or {}).get("list") or []
            if not items:
                continue
            if mkt_tp == "0":
                kospi_ok = True
            else:
                kosdaq_ok = True
            for item in items:
                cc = normalize_code(item.get("code", ""))
                if not cc:
                    continue
                master[cc] = {
                    "code": cc,
                    "name": str(item.get("name") or "").strip(),
                    "market": mkt_label,
                    "state": str(item.get("state") or "").strip(),
                    "auditInfo": str(item.get("auditInfo") or "").strip(),
                    "companyClassName": str(item.get("companyClassName") or "").strip(),
                    "upName": str(item.get("upName") or "").strip(),
                    "kind": str(item.get("kind") or "").strip(),
                    "lastPrice": _abs_float(item.get("lastPrice")),
                }
        except Exception as exc:
            logger.warning(f"ka10099({mkt_tp}) 마스터 조회 예외: {exc}")

    try:
        res_etf = stock_info_api.stock_information_list_request_ka10099(market_type="8")
        if isinstance(res_etf, dict) and not _is_tr_error(res_etf):
            for item in res_etf.get("list") or []:
                cc = normalize_code(item.get("code", ""))
                if cc:
                    etf_codes.add(cc)
    except Exception as exc:
        logger.debug(f"ka10099('8') ETF 목록 조회 예외(무시): {exc}")

    master_ok = bool(kospi_ok or kosdaq_ok or len(master) > 0)
    return master, etf_codes, master_ok


def _collect_ranking_candidates(rc: Any, max_pages_32: int = 2) -> Tuple[Dict[str, Dict[str, Any]], int, int]:
    """
    ka10032(거래대금 상위) + ka10027(등락률 상위) + ka10030(거래대금 보강)으로
    KOSPI/KOSDAQ 유동성·주도주 후보 수집.
    반환: (candidates_by_code, ok_calls, err_calls)
    """
    candidates: Dict[str, Dict[str, Any]] = {}
    rank_api = getattr(rc, "rank_api", None)
    if rank_api is None:
        return candidates, 0, 1

    ok_calls = 0
    err_calls = 0

    def _upsert(
        code_raw: Any,
        name_raw: Any,
        market_label: str,
        price: float,
        today_tv_eok: float,
        flu_rt: float = 0.0,
        from_fluctuation: bool = False,
        extra_status: str = "",
    ) -> None:
        cc = normalize_code(code_raw)
        if not cc:
            return
        entry = candidates.get(cc)
        nm = str(name_raw or "").strip()
        if entry is None:
            candidates[cc] = {
                "code": cc,
                "name": nm,
                "market": market_label,
                "price": float(price or 0.0),
                "today_tv_eok": float(today_tv_eok or 0.0),
                "flu_rt": float(flu_rt or 0.0),
                "in_fluctuation": bool(from_fluctuation),
                "extra_status": extra_status,
            }
        else:
            if nm and not entry.get("name"):
                entry["name"] = nm
            if market_label and not entry.get("market"):
                entry["market"] = market_label
            if price > 0 and entry.get("price", 0.0) <= 0:
                entry["price"] = float(price)
            if today_tv_eok > float(entry.get("today_tv_eok", 0.0)):
                entry["today_tv_eok"] = float(today_tv_eok)
            if from_fluctuation:
                entry["in_fluctuation"] = True
                if flu_rt != 0.0:
                    entry["flu_rt"] = float(flu_rt)
            if extra_status:
                entry["extra_status"] = f"{entry.get('extra_status', '')} {extra_status}".strip()

    # 1) ka10032: 코스피("001") / 코스닥("101") 거래대금 상위 (최대 2페이지)
    if hasattr(rank_api, "top_trading_value_request_ka10032"):
        for mrkt_tp, mkt_label in (("001", "KOSPI"), ("101", "KOSDAQ")):
            cont_yn = "N"
            next_key = ""
            for _page in range(max_pages_32):
                try:
                    res = rank_api.top_trading_value_request_ka10032(
                        mrkt_tp=mrkt_tp,
                        mang_stk_incls="0",
                        stex_tp="3",
                        cont_yn=cont_yn,
                        next_key=next_key,
                    )
                    if _is_tr_error(res):
                        err_calls += 1
                        logger.warning(f"ka10032({mrkt_tp}) 응답 오류: {res}")
                        break
                    rows = (res or {}).get("trde_prica_upper") or []
                    if not rows:
                        break
                    ok_calls += 1
                    for row in rows:
                        px = _abs_float(row.get("cur_prc"))
                        tv_m = _abs_float(row.get("trde_prica"))
                        qty = _abs_float(row.get("now_trde_qty"))
                        tv_eok = (tv_m / 100.0) if tv_m > 0 else (px * qty / 1e8)
                        _upsert(
                            code_raw=row.get("stk_cd"),
                            name_raw=row.get("stk_nm"),
                            market_label=mkt_label,
                            price=px,
                            today_tv_eok=tv_eok,
                            flu_rt=_signed_float(row.get("flu_rt")),
                        )
                    if str((res or {}).get("cont-yn", "")).upper() == "Y" and (res or {}).get("next-key"):
                        cont_yn = "Y"
                        next_key = str(res["next-key"])
                    else:
                        break
                except Exception as exc:
                    err_calls += 1
                    logger.warning(f"ka10032({mrkt_tp}) 조회 예외: {exc}")
                    break

    # 2) ka10027: 코스피("001") / 코스닥("101") 등락률 상위 (주도 모멘텀 보강)
    if hasattr(rank_api, "top_day_over_day_change_rate_request_ka10027"):
        for mrkt_tp, mkt_label in (("001", "KOSPI"), ("101", "KOSDAQ")):
            try:
                res = rank_api.top_day_over_day_change_rate_request_ka10027(
                    mrkt_tp=mrkt_tp,
                    sort_tp="1",
                    trde_qty_cnd="0000",
                    stk_cnd="16",  # ETF+ETN 제외
                    crd_cnd="0",
                    updown_incls="1",
                    pric_cnd="8",  # 1천원 이상
                    trde_prica_cnd="500",  # 50억원 이상
                    stex_tp="3",
                )
                if _is_tr_error(res):
                    err_calls += 1
                    logger.debug(f"ka10027({mrkt_tp}) 응답 오류: {res}")
                    continue
                ok_calls += 1
                for row in (res or {}).get("pred_pre_flu_rt_upper") or []:
                    px = _abs_float(row.get("cur_prc"))
                    qty = _abs_float(row.get("now_trde_qty"))
                    tv_eok = (px * qty) / 1e8 if (px > 0 and qty > 0) else 0.0
                    _upsert(
                        code_raw=row.get("stk_cd"),
                        name_raw=row.get("stk_nm"),
                        market_label=mkt_label,
                        price=px,
                        today_tv_eok=tv_eok,
                        flu_rt=_signed_float(row.get("flu_rt")),
                        from_fluctuation=True,
                        extra_status=str(row.get("stk_cls") or ""),
                    )
            except Exception as exc:
                err_calls += 1
                logger.debug(f"ka10027({mrkt_tp}) 조회 예외: {exc}")

    # 3) ka10030: 당일 거래대금 상위(코스피·코스닥) 보강
    if hasattr(rank_api, "top_trading_volume_today_request_ka10030"):
        for mrkt_tp, mkt_label in (("001", "KOSPI"), ("101", "KOSDAQ")):
            try:
                res = rank_api.top_trading_volume_today_request_ka10030(
                    mrkt_tp=mrkt_tp,
                    sort_tp="3",
                    mang_stk_incls="16",
                    crd_tp="0",
                    trde_qty_tp="0",
                    pric_tp="2",  # 1천원 이상
                    trde_prica_tp="500",  # 50억 이상
                    mrkt_open_tp="0",
                    stex_tp="3",
                )
                if _is_tr_error(res):
                    err_calls += 1
                    continue
                ok_calls += 1
                for row in (res or {}).get("tdy_trde_qty_upper") or []:
                    px = _abs_float(row.get("cur_prc"))
                    tv_m = _abs_float(row.get("trde_amt"))
                    qty = _abs_float(row.get("trde_qty"))
                    tv_eok = (tv_m / 100.0) if tv_m > 0 else (px * qty / 1e8)
                    _upsert(
                        code_raw=row.get("stk_cd"),
                        name_raw=row.get("stk_nm"),
                        market_label=mkt_label,
                        price=px,
                        today_tv_eok=tv_eok,
                        flu_rt=_signed_float(row.get("flu_rt")),
                    )
            except Exception as exc:
                err_calls += 1
                logger.debug(f"ka10030({mrkt_tp}) 조회 예외: {exc}")

    return candidates, ok_calls, err_calls


def _verify_daily_avg_tv_and_price(
    api: Any,
    pool: List[Dict[str, Any]],
    min_price: float,
    min_avg_tv_eok: float,
    verify_daily: bool = True,
    max_daily_checks: int = 220,
) -> List[Dict[str, Any]]:
    """
    ka10081 일봉 기반 최근 20일 일평균 거래대금(50억+) 및 최근 종가(1,000원+) 정밀 검증.
    단, mock/단위테스트 등에서 get_daily_candles가 비어 있으면 수집된 당일 거래대금으로 폴백 검증합니다.
    """
    # 유동성·주도주 상위 순으로 먼저 정렬해 KOSPI/KOSDAQ 균형 있게 검증 대상 선정
    scored_pool = sorted(
        pool,
        key=lambda x: (
            float(x.get("today_tv_eok", 0.0)) * (1.20 if x.get("in_fluctuation") else 1.0),
            float(x.get("price", 0.0)),
        ),
        reverse=True,
    )
    if max_daily_checks > 0 and len(scored_pool) > max_daily_checks:
        half_check = max_daily_checks // 2
        kospi_sub = [x for x in scored_pool if x.get("market") == "KOSPI"][:half_check]
        kosdaq_sub = [x for x in scored_pool if x.get("market") == "KOSDAQ"][: max_daily_checks - len(kospi_sub)]
        picked_set = {x["code"] for x in kospi_sub + kosdaq_sub}
        ranked_pool = list(kospi_sub + kosdaq_sub)
        for x in scored_pool:
            if len(ranked_pool) >= max_daily_checks:
                break
            if x["code"] not in picked_set:
                ranked_pool.append(x)
                picked_set.add(x["code"])
    else:
        ranked_pool = scored_pool

    has_daily_fn = bool(verify_daily and hasattr(api, "get_daily_candles"))
    verified: List[Dict[str, Any]] = []
    daily_ok = 0
    daily_err = 0

    for item in ranked_pool:
        cc = item["code"]
        price = float(item.get("price", 0.0) or 0.0)
        today_tv_eok = float(item.get("today_tv_eok", 0.0) or 0.0)
        avg_tv_eok = today_tv_eok
        daily_bars = 0

        if has_daily_fn:
            df_d = None
            attempts = 2 if daily_ok > 0 else 1
            for attempt in range(attempts):
                try:
                    df_d = api.get_daily_candles(cc)
                    if isinstance(df_d, pd.DataFrame) and not df_d.empty:
                        daily_ok += 1
                        break
                except Exception as exc:
                    daily_err += 1
                    logger.debug(f"[{cc}] 일봉 조회 예외(시도 {attempt + 1}/{attempts}): {exc}")
                    df_d = None
                    if daily_ok == 0 and daily_err >= 20:
                        raise KiwoomServerUnavailableError(
                            f"키움 일봉 API 연속 실패({daily_err}건) -> 기존 목록 보호를 위해 중단"
                        )
                if attempt + 1 < attempts:
                    time.sleep(0.5)

            if isinstance(df_d, pd.DataFrame) and not df_d.empty:
                df_norm = df_d.copy()
                df_norm.columns = [str(c).lower() for c in df_norm.columns]
                if "close" in df_norm.columns:
                    close_s = pd.to_numeric(df_norm["close"], errors="coerce").abs().dropna()
                    if not close_s.empty:
                        price = float(close_s.iloc[-1])
                if "trde_prica" in df_norm.columns:
                    tv_m_s = pd.to_numeric(df_norm["trde_prica"], errors="coerce").abs().dropna()
                    if not tv_m_s.empty and float(tv_m_s.max()) > 0:
                        daily_bars = int(min(20, len(tv_m_s)))
                        avg_tv_eok = float(tv_m_s.tail(20).mean()) / 100.0
                if daily_bars == 0 and "close" in df_norm.columns and "volume" in df_norm.columns:
                    c_num = pd.to_numeric(df_norm["close"], errors="coerce").abs()
                    v_num = pd.to_numeric(df_norm["volume"], errors="coerce").abs()
                    tv_eok_s = (c_num * v_num / 1e8).dropna()
                    if not tv_eok_s.empty and float(tv_eok_s.max()) > 0:
                        daily_bars = int(min(20, len(tv_eok_s)))
                        avg_tv_eok = float(tv_eok_s.tail(20).mean())

        if price < min_price:
            continue
        if avg_tv_eok < min_avg_tv_eok:
            continue

        # 유동성 핵심 + 등락률 상위(주도 모멘텀) 가점
        score = avg_tv_eok * (1.25 if item.get("in_fluctuation") else 1.0)
        verified.append({
            **item,
            "price": round(price, 2),
            "avg_trading_value_eok": round(avg_tv_eok, 2),
            "today_trading_value_eok": round(today_tv_eok, 2),
            "daily_bars_checked": daily_bars,
            "score": round(score, 2),
        })

    return verified


def _select_top_universe_with_held_protection(
    verified_clean: List[Dict[str, Any]],
    held_positions: Dict[str, Dict[str, str]],
    master_map: Dict[str, Dict[str, Any]],
    existing_map: Dict[str, Dict[str, str]],
    now_iso: str,
    target_count: int = DEFAULT_TARGET_COUNT,
) -> List[Dict[str, Any]]:
    """
    보유 종목(Bucket A/B)을 최우선 강제 편입한 뒤 KOSPI/KOSDAQ 균형 유동성 상위로 최종 100종목을 구성합니다.
    """
    verified_by_code = {item["code"]: item for item in verified_clean}
    selected: Dict[str, Dict[str, Any]] = {}

    # 1) 보유 종목 무조건 강제 포함 (순위 밖·필터 저촉 여부와 무관하게 청산 감시 유지)
    for cc, pos in held_positions.items():
        base = verified_by_code.get(cc, {})
        m_info = master_map.get(cc, {})
        ex_info = existing_map.get(cc, {})
        name = base.get("name") or m_info.get("name") or ex_info.get("name") or pos.get("name") or cc
        market = base.get("market") or m_info.get("market") or ex_info.get("market") or pos.get("market") or "KOSPI"
        selected[cc] = {
            "code": cc,
            "name": name,
            "market": market,
            "price": float(base.get("price") or m_info.get("lastPrice") or 0.0),
            "avg_trading_value_eok": float(base.get("avg_trading_value_eok", 0.0)),
            "today_trading_value_eok": float(base.get("today_trading_value_eok", 0.0)),
            "in_fluctuation": bool(base.get("in_fluctuation", False)),
            "held_protected": True,
            "score": float(base.get("score", 0.0)),
            "updated_at": now_iso,
        }

    # 2) 잔여 슬롯에 KOSPI / KOSDAQ 유동성·주도주 균형 편입 (목표 각 50종목, 부족분 상호 보충)
    remaining_slots = max(0, target_count - len(selected))
    non_held_sorted = sorted(
        (item for item in verified_clean if item["code"] not in selected),
        key=lambda x: (float(x.get("score", 0.0)), float(x.get("avg_trading_value_eok", 0.0))),
        reverse=True,
    )

    if remaining_slots > 0 and non_held_sorted:
        kospi_held = sum(1 for v in selected.values() if v.get("market") == "KOSPI")
        kosdaq_held = sum(1 for v in selected.values() if v.get("market") == "KOSDAQ")
        half_target = target_count // 2
        kospi_quota = max(0, half_target - kospi_held)
        kosdaq_quota = max(0, (target_count - half_target) - kosdaq_held)

        kospi_cands = [x for x in non_held_sorted if x.get("market") == "KOSPI"]
        kosdaq_cands = [x for x in non_held_sorted if x.get("market") == "KOSDAQ"]
        other_cands = [x for x in non_held_sorted if x.get("market") not in ("KOSPI", "KOSDAQ")]

        picked_non_held: List[Dict[str, Any]] = []
        picked_codes: Set[str] = set()

        for cand in kospi_cands[:kospi_quota]:
            picked_non_held.append(cand)
            picked_codes.add(cand["code"])
        for cand in kosdaq_cands[:kosdaq_quota]:
            if cand["code"] not in picked_codes:
                picked_non_held.append(cand)
                picked_codes.add(cand["code"])

        # 어느 한 시장이 정원 미만이면 전체 점수 상위순으로 100개까지 채움
        if len(picked_non_held) < remaining_slots:
            for cand in non_held_sorted + other_cands:
                if cand["code"] in picked_codes or cand["code"] in selected:
                    continue
                picked_non_held.append(cand)
                picked_codes.add(cand["code"])
                if len(picked_non_held) >= remaining_slots:
                    break

        for cand in picked_non_held[:remaining_slots]:
            cc = cand["code"]
            selected[cc] = {
                "code": cc,
                "name": cand["name"],
                "market": cand.get("market") or "KOSPI",
                "price": float(cand.get("price", 0.0)),
                "avg_trading_value_eok": float(cand.get("avg_trading_value_eok", 0.0)),
                "today_trading_value_eok": float(cand.get("today_trading_value_eok", 0.0)),
                "in_fluctuation": bool(cand.get("in_fluctuation", False)),
                "held_protected": False,
                "score": float(cand.get("score", 0.0)),
                "updated_at": now_iso,
            }

    # 3) 최종 목록 정렬 및 rank 부여 (유동성·점수 내림차순, 동점 시 보유보호 우선)
    ordered = sorted(
        selected.values(),
        key=lambda x: (
            float(x.get("score", 0.0)),
            float(x.get("avg_trading_value_eok", 0.0)),
            1 if x.get("held_protected") else 0,
        ),
        reverse=True,
    )
    for idx, row in enumerate(ordered, start=1):
        row["rank"] = idx
    return ordered


def refresh_daily_universe(
    api: Optional[Any] = None,
    universe_path: str = DEFAULT_UNIVERSE_PATH,
    state_path: str = DEFAULT_STATE_PATH,
    backup_dir: str = DEFAULT_BACKUP_DIR,
    target_count: int = DEFAULT_TARGET_COUNT,
    min_valid_count: int = DEFAULT_MIN_VALID_COUNT,
    min_price: float = DEFAULT_MIN_PRICE,
    min_avg_tv_eok: float = DEFAULT_MIN_AVG_TV_EOK,
    verify_daily: bool = True,
    max_daily_checks: int = 180,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    일봉 5대선 100종목 유니버스 갱신 실행기.
    키움 서버 장애 또는 유효 종목 50개 미만 시 기존 파일을 덮어쓰지 않고 안전 종료합니다.
    """
    now = now_dt or datetime.now()
    now_iso = now.isoformat(timespec="seconds")

    if api is None:
        if not HAS_REAL_API or RealAPIAdapter is None:
            raise KiwoomServerUnavailableError(f"RealAPIAdapter 로드 실패: {_API_ERR}")
        try:
            api = RealAPIAdapter()
        except Exception as exc:
            raise KiwoomServerUnavailableError(f"Kiwoom RealAPIAdapter 초기화 실패: {exc}") from exc

    rc = getattr(api, "real_client", None)
    if rc is None:
        raise KiwoomServerUnavailableError("real_client 인스턴스가 없습니다.")

    # 1) 키움 서버 인증 / 점검 상태 우선 확인
    if hasattr(rc, "test_connection"):
        try:
            if not bool(rc.test_connection()):
                raise KiwoomServerUnavailableError("키움 API 인증 실패 또는 서버 점검 상태")
        except KiwoomServerUnavailableError:
            raise
        except Exception as exc:
            raise KiwoomServerUnavailableError(f"키움 연결 확인 예외: {exc}") from exc

    # 2) 종목 마스터(ka10099) & 유동성·주도주 후보(ka10032/ka10027/ka10030) 수집
    master_map, etf_codes, master_ok = _fetch_master_metadata(rc)
    raw_candidates, ok_calls, err_calls = _collect_ranking_candidates(rc)

    if ok_calls <= 0 or not raw_candidates:
        raise KiwoomServerUnavailableError(
            f"키움 랭킹 API 수신 실패(ok_calls={ok_calls}, err_calls={err_calls}) -> 기존 목록 유지"
        )
    if not master_ok and not raw_candidates:
        raise KiwoomServerUnavailableError("종목 마스터·랭킹 모두 미수신 -> 기존 목록 유지")

    # 3) 기본 제외 필터 적용 (ETF, ETN, SPAC, 우선주, 관리·정리매매, 1차 동전주 배제)
    pre_filtered: List[Dict[str, Any]] = []
    excluded_stats: Dict[str, int] = {}

    for cc, item in raw_candidates.items():
        m_info = master_map.get(cc, {})
        name = item.get("name") or m_info.get("name") or cc
        market = item.get("market") or m_info.get("market") or "KOSPI"
        price = float(item.get("price") or m_info.get("lastPrice") or 0.0)

        excluded, reason = is_excluded_instrument(
            code=cc,
            name=name,
            master_info=m_info,
            etf_codes=etf_codes,
            extra_status=item.get("extra_status", ""),
        )
        if excluded:
            excluded_stats[reason] = excluded_stats.get(reason, 0) + 1
            continue

        if price > 0 and price < min_price:
            excluded_stats["penny_stock_pre"] = excluded_stats.get("penny_stock_pre", 0) + 1
            continue

        pre_filtered.append({
            **item,
            "code": cc,
            "name": name,
            "market": market,
            "price": price,
        })

    # 4) 일봉(ka10081) 기반 최근 20일 일평균 거래대금(50억+) & 최신 종가(1,000원+) 정밀 검증
    verified_clean = _verify_daily_avg_tv_and_price(
        api=api,
        pool=pre_filtered,
        min_price=min_price,
        min_avg_tv_eok=min_avg_tv_eok,
        verify_daily=verify_daily,
        max_daily_checks=max_daily_checks,
    )

    valid_count = len(verified_clean)
    logger.info(
        f"🔍 유니버스 수집/필터 요약: 원시={len(raw_candidates)} | 1차통과={len(pre_filtered)} | "
        f"일평균50억+·1000원+={valid_count} (제외상세={excluded_stats})"
    )

    # 5) 안전장치: 유효 종목 50개 미만 시 덮어쓰기 중단 및 기존 파일 보존
    if valid_count < int(min_valid_count):
        logger.error(
            f"⛔ 유효 수집 종목 수 부족({valid_count} < {min_valid_count})! "
            f"기존 파일({universe_path})을 덮어쓰지 않고 안전 종료합니다."
        )
        return {
            "status": "ABORTED_INSUFFICIENT_CANDIDATES",
            "saved": False,
            "valid_count": valid_count,
            "min_valid_count": int(min_valid_count),
            "universe_path": universe_path,
            "excluded_stats": excluded_stats,
        }

    # 6) 보유 종목 보호 & 최종 100종목 선별
    existing_map = _load_existing_universe_map(universe_path)
    held_positions = _load_held_positions_from_state(state_path)
    final_stocks = _select_top_universe_with_held_protection(
        verified_clean=verified_clean,
        held_positions=held_positions,
        master_map=master_map,
        existing_map=existing_map,
        now_iso=now_iso,
        target_count=target_count,
    )

    # 6.5) 업종코드(inds_cd / inds_nm) 매핑 보강 (ka20003/ka20002 -> 기존값 폴백)
    sector_map: Dict[str, Dict[str, str]] = {}
    if rc is not None and hasattr(rc, "get_all_sector_indices_ka20003"):
        try:
            from execution.sector_rs import build_sector_code_map
            sector_map = build_sector_code_map(
                rc, target_codes={str(x.get("code") or "").zfill(6) for x in final_stocks}
            )
        except Exception as exc:
            logger.debug(f"업종코드 매핑 생략: {exc}")
    for row in final_stocks:
        cc = str(row.get("code") or "").zfill(6)
        s_info = sector_map.get(cc) or {}
        prev_u = existing_map.get(cc) or {}
        row["inds_cd"] = str(s_info.get("inds_cd") or prev_u.get("inds_cd") or "").strip()
        row["inds_nm"] = str(s_info.get("inds_nm") or prev_u.get("inds_nm") or "").strip()

    # 7) 직전 파일 .tmp/ 백업 및 원자적 교체
    backup_path = _backup_existing_file(universe_path, backup_dir=backup_dir, now=now)
    payload = {
        "updated_at": now_iso,
        "source": "kiwoom_ka10099_ka10032_ka10027_ka10030_ka10081",
        "total_count": len(final_stocks),
        "kospi_count": sum(1 for x in final_stocks if x.get("market") == "KOSPI"),
        "kosdaq_count": sum(1 for x in final_stocks if x.get("market") == "KOSDAQ"),
        "held_protected_codes": sorted(held_positions.keys()),
        "valid_candidate_count": valid_count,
        "min_avg_trading_value_eok": float(min_avg_tv_eok),
        "min_price": float(min_price),
        "stocks": final_stocks,
    }
    _atomic_write_json(universe_path, payload)

    logger.info(
        f"✅ 일봉 5대선 100종목 유니버스 갱신 완료: {len(final_stocks)}종목 "
        f"(KOSPI {payload['kospi_count']} / KOSDAQ {payload['kosdaq_count']} | "
        f"보유보호 {len(held_positions)}종목) -> {universe_path}"
    )
    if backup_path:
        logger.info(f"📦 직전 유니버스 백업 완료 -> {backup_path}")

    return {
        "status": "OK",
        "saved": True,
        "valid_count": valid_count,
        "total_count": len(final_stocks),
        "kospi_count": payload["kospi_count"],
        "kosdaq_count": payload["kosdaq_count"],
        "held_protected_codes": payload["held_protected_codes"],
        "universe_path": universe_path,
        "backup_path": backup_path,
        "updated_at": now_iso,
    }


def main() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    try:
        os.chdir(PROJECT_ROOT)
    except OSError:
        pass
    configure_refresh_logger()

    parser = argparse.ArgumentParser(description="daily_5lines_bot 주도주 100종목 유니버스 주간 갱신")
    parser.add_argument("--universe-path", type=str, default=DEFAULT_UNIVERSE_PATH, help="저장할 유니버스 JSON 경로")
    parser.add_argument("--state-path", type=str, default=DEFAULT_STATE_PATH, help="보유 종목 보호용 state JSON 경로")
    parser.add_argument("--backup-dir", type=str, default=DEFAULT_BACKUP_DIR, help="직전 파일 백업 폴더(.tmp)")
    parser.add_argument("--target-count", type=int, default=DEFAULT_TARGET_COUNT, help="최종 목표 종목 수(기본 100)")
    parser.add_argument("--min-valid-count", type=int, default=DEFAULT_MIN_VALID_COUNT, help="최소 유효 종목 안전장치(기본 50)")
    parser.add_argument("--min-avg-tv-eok", type=float, default=DEFAULT_MIN_AVG_TV_EOK, help="최소 일평균 거래대금(억원, 기본 50)")
    parser.add_argument("--min-price", type=float, default=DEFAULT_MIN_PRICE, help="최소 주가(원, 기본 1000)")
    parser.add_argument("--skip-daily-check", action="store_true", help="ka10081 일봉 조회 없이 랭킹 거래대금만 사용(테스트/긴급용)")
    args = parser.parse_args()

    try:
        result = refresh_daily_universe(
            universe_path=args.universe_path,
            state_path=args.state_path,
            backup_dir=args.backup_dir,
            target_count=args.target_count,
            min_valid_count=args.min_valid_count,
            min_price=args.min_price,
            min_avg_tv_eok=args.min_avg_tv_eok,
            verify_daily=not args.skip_daily_check,
        )
    except KiwoomServerUnavailableError as exc:
        logger.error(f"⛔ [안전 중단] {exc}")
        sys.exit(1)
    except Exception as exc:
        logger.error(f"⛔ [예외 중단] 유니버스 갱신 중 오류 발생(기존 목록 보존): {exc}", exc_info=True)
        sys.exit(1)

    if not result.get("saved"):
        sys.exit(2)


if __name__ == "__main__":
    main()
