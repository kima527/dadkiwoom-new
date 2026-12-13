"""
overnight_market_radar.py - 글로벌 선행 지수 & 야간선물 2612 (코스피200·코스닥150) 연동 시장 기상도 레이더

[기능 및 역할]
1. 밤사이 마감·실시간 글로벌 선행 지표 및 국내 선물(코스피200 선물 2612) 자동 수집:
   - 네이버 모바일 증권 `FUT` (코스피200 선물 최근월물 26.12.) & `KPI200` / `KOSDAQ`
   - 야후 파이낸스 실시간 야간 프록시: `EWY` (MSCI 한국 ETF), `NQ=F` (나스닥100 선물), `ES=F` (S&P500 선물)
   - 미국 필라델피아 반도체 지수 (.SOX) & 미국 나스닥 종합 지수 (.IXIC)
2. 코스피 vs 코스닥 1:1 분리 시가(Open) 시장 레짐(Regime) 판정:
   - 코스피 종목 ➔ 코스피200 선물 + EWY + 필반(.SOX) + ES=F 매칭
   - 코스닥 종목 ➔ 코스닥150/코스닥 지수 + 나스닥100 선물(NQ=F) + 나스닥(.IXIC) + EWY 매칭
3. 4단계 시가 대응 레짐 판정:
   - STRONG_BULL (+0.5% 이상 강세): 시가 3분 이내 주도주 적극 선취매
   - NORMAL_BULL (-0.7% ~ +0.5% 보합): 시가 지지 기반 정석 2분봉 진입
   - CAUTION_DEFENSE (-0.7% ~ -1.5% 약세): 시가 불트랩 경계, 지수 초과강도(+1.5%p↑) 양봉 대장주만 선별
   - CRASH_LOCK (-1.5% 이하 급락): 시초 추격 매수 전면 잠금 (투매 소화 대기)
4. 5분 인메모리 캐싱 및 무중단 fallback (더미 0.0% 왜곡 방지)
"""

import time
import logging
from datetime import datetime
from typing import Dict, Any, Optional, List
import requests

logger = logging.getLogger(__name__)

# 인메모리 캐시 (5분 TTL: 장전 야간선물 변화 반영)
_CACHE_DATA: Optional[Dict[str, Any]] = None
_CACHE_TS: float = 0.0
_CACHE_TTL: float = 300.0  # 5분

_HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

# 반도체 및 테크 관련 대표 종목 코드 집합 (필반지수 강세 시 우선순위 가산점 부여용)
SEMICONDUCTOR_CODES = {
    '005930',  # 삼성전자
    '000660',  # SK하이닉스
    '042700',  # 한미반도체
    '281820',  # 케이씨텍
    '425040',  # 티이엠씨
    '058470',  # 리노공업
    '039030',  # 이오테크닉스
    '036540',  # 에스에프에이
    '138360',  # 앤로보틱스 (로봇/반도체자동화)
}

TECH_SOFTWARE_CODES = {
    '263860',  # 지니언스 (네트워크/보안)
    '411080',  # 샌즈랩 (AI/보안)
    '393210',  # 토마토시스템 (클라우드/SW)
    '263750',  # 펄어비스 (게임/엔터)
    '035900',  # JYP Ent. (엔터/미디어)
}

def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        s = str(val or "").replace("%", "").replace(",", "").strip()
        return float(s) if s else default
    except Exception:
        return default

def fetch_naver_index(index_symbol: str) -> Optional[Dict[str, Any]]:
    """
    네이버 증권 API를 통해 글로벌/국내 지수·선물 조회
    (예: .SOX, .IXIC, FUT, KPI200, KOSDAQ)
    """
    urls = [
        f"https://m.stock.naver.com/api/index/{index_symbol}/basic",
        f"https://api.stock.naver.com/index/{index_symbol}/basic",
    ]
    for url in urls:
        try:
            resp = requests.get(url, headers=_HTTP_HEADERS, timeout=2.2)
            if resp.status_code == 200:
                data = resp.json()
                close_price = _safe_float(data.get("closePrice", 0.0))
                flu_ratio = _safe_float(data.get("fluctuationsRatio", 0.0))
                if close_price > 0:
                    return {
                        "price": close_price,
                        "flu_pct": flu_ratio,
                        "status": str(data.get("marketStatus", "") or ""),
                        "traded_at": str(data.get("localTradedAt", "") or ""),
                        "month": str(data.get("month", "") or ""),
                    }
        except Exception as e:
            logger.debug(f"네이버 지수/선물 조회 실패 ({url}): {e}")
    return None

def fetch_yahoo_overnight_quote(symbol: str) -> Optional[Dict[str, Any]]:
    """
    야후 차트 API로 미국 야간 선물(NQ=F, ES=F) 및 한국 야간 프록시 ETF(EWY) 실시간/최근 등락률 조회
    """
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=5m&range=5d&includePrePost=true"
    try:
        resp = requests.get(url, headers=_HTTP_HEADERS, timeout=2.5)
        if resp.status_code != 200:
            return None
        payload = resp.json()
        res_list = (payload.get("chart") or {}).get("result") or []
        if not res_list:
            return None
        res0 = res_list[0]
        meta = res0.get("meta") or {}
        ts_list = res0.get("timestamp") or []
        closes = ((res0.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []

        valid_pairs = [(int(t), float(c)) for t, c in zip(ts_list, closes) if t is not None and c is not None and float(c) > 0]
        if not valid_pairs:
            reg_p = _safe_float(meta.get("regularMarketPrice"))
            prev_p = _safe_float(meta.get("previousClose") or meta.get("chartPreviousClose"))
            if reg_p > 0 and prev_p > 0:
                return {"price": reg_p, "prev_close": prev_p, "flu_pct": round((reg_p / prev_p - 1.0) * 100.0, 2), "is_ext": False}
            return None

        last_ts, last_px = valid_pairs[-1]
        reg_px = _safe_float(meta.get("regularMarketPrice"))
        reg_ts = int(meta.get("regularMarketTime") or 0)
        prev_px = _safe_float(meta.get("previousClose") or meta.get("chartPreviousClose"))

        # 주식 ETF(EWY)는 프리/애프터 연장시간일 때 직전 정규장 종가(reg_px) 대비 변화를 계산
        is_ext = False
        if not symbol.endswith("=F") and reg_ts > 0 and reg_px > 0 and last_ts > (reg_ts + 300):
            base_px = reg_px
            is_ext = True
        else:
            base_px = prev_px if prev_px > 0 else reg_px

        if base_px <= 0:
            return None
        flu_pct = round(((last_px / base_px) - 1.0) * 100.0, 2)
        return {"price": round(last_px, 2), "prev_close": round(base_px, 2), "flu_pct": flu_pct, "is_ext": is_ext}
    except Exception as e:
        logger.debug(f"야후 야간 프록시 조회 실패 ({symbol}): {e}")
        return None

def _is_today_live(traded_at: str, market_status: str) -> bool:
    today_iso = datetime.now().strftime("%Y-%m-%d")
    status_u = str(market_status or "").upper()
    return bool(traded_at.startswith(today_iso) and status_u not in ("", "CLOSE", "CLOSED"))

def fetch_kospi200_futures_2612() -> Dict[str, Any]:
    """
    👑 [KRX / 네이버 기준] 코스피200 선물 최근월물(26.12.) 시세 조회
    """
    fut = fetch_naver_index("FUT")
    if fut and fut.get("price", 0) > 0:
        is_live = _is_today_live(fut.get("traded_at", ""), fut.get("status", ""))
        return {
            "name": f"코스피200 선물 {fut.get('month') or '2612'}",
            "price": fut["price"],
            "flu_pct": round(fut["flu_pct"], 2),
            "is_live": is_live,
            "traded_at": fut.get("traded_at", ""),
            "source": "NaverFUT"
        }

    k200 = fetch_naver_index("KPI200")
    if k200 and k200.get("price", 0) > 0:
        return {
            "name": "코스피200 지수",
            "price": k200["price"],
            "flu_pct": round(k200["flu_pct"], 2),
            "is_live": _is_today_live(k200.get("traded_at", ""), k200.get("status", "")),
            "traded_at": k200.get("traded_at", ""),
            "source": "NaverKPI200"
        }

    return {"name": "코스피200 선물 2612", "price": 0.0, "flu_pct": 0.0, "is_live": False, "traded_at": "", "source": "DEFAULT"}

def fetch_kosdaq150_futures_2612() -> Dict[str, Any]:
    """
    👑 [KRX / 네이버 기준] 코스닥150/코스닥 지수 연동 시세 조회
    """
    kq = fetch_naver_index("KOSDAQ")
    if kq and kq.get("price", 0) > 0:
        return {
            "name": "코스닥 지수(선물프록시)",
            "price": kq["price"],
            "flu_pct": round(kq["flu_pct"], 2),
            "is_live": _is_today_live(kq.get("traded_at", ""), kq.get("status", "")),
            "traded_at": kq.get("traded_at", ""),
            "source": "NaverKOSDAQ"
        }

    return {"name": "코스닥150선물 2612", "price": 0.0, "flu_pct": 0.0, "is_live": False, "traded_at": "", "source": "DEFAULT"}

def _weighted_overnight_pct(components: List[tuple[Optional[float], float]]) -> tuple[float, bool]:
    """실제 수신된 유효 야간·글로벌 컴포넌트만 가중 평균 (미수신 0.0 혼입 방지)"""
    num = 0.0
    den = 0.0
    for val, w in components:
        if val is not None and w > 0:
            num += float(val) * w
            den += w
    if den <= 0:
        return 0.0, False
    return round(num / den, 2), True

def _calc_regime_and_badge(
    label: str,
    domestic_pct: Optional[float],
    overnight_pct: float,
    has_overnight: bool,
    domestic_is_live: bool,
) -> tuple[str, str, str, float]:
    """실시간 국내 선물(장중) 및 야간선물/미국선물/EWY/필반/나스닥을 바탕으로 4단계 시가 레짐 판정"""
    if domestic_is_live and domestic_pct is not None:
        eff_pct = round((domestic_pct * 0.70) + (overnight_pct * 0.30), 2) if has_overnight else round(domestic_pct, 2)
    elif has_overnight:
        eff_pct = round(overnight_pct, 2)
    elif domestic_pct is not None:
        eff_pct = round(domestic_pct, 2)
    else:
        eff_pct = 0.0

    src_note = "국내선물+야간" if domestic_is_live else ("야간선물·EWY·미증시" if has_overnight else "보합기본")
    if eff_pct <= -1.50:
        regime = "CRASH_LOCK"
        badge = f"🔴폭락잠금({eff_pct:+.2f}%·{src_note})"
        reason = f"{label} 야간/지수 급락({eff_pct:+.2f}%) ➔ 시가 3분 추격매수 잠금 (투매 소화 대기)"
    elif eff_pct <= -0.70:
        regime = "CAUTION_DEFENSE"
        badge = f"🟡하락방어({eff_pct:+.2f}%·{src_note})"
        reason = f"{label} 약세({eff_pct:+.2f}%) ➔ 시가 불트랩 경계, 시가 돌파(+0.3%↑)·지수대비강세(+1.5%p↑) 대장주만 선별"
    elif eff_pct >= 0.50:
        regime = "STRONG_BULL"
        badge = f"🔥강세모멘텀({eff_pct:+.2f}%·{src_note})"
        reason = f"{label} 야간/시가 강세({eff_pct:+.2f}%) ➔ 시가 3분 이내 2분봉 주도주 적극 선취매"
    else:
        regime = "NORMAL_BULL"
        badge = f"🟢정상/보합({eff_pct:+.2f}%·{src_note})"
        reason = f"{label} 정상 보합({eff_pct:+.2f}%) ➔ 시가 지지 확인 후 2분봉 대응"
    return regime, badge, reason, eff_pct

def get_overnight_market_radar(force_refresh: bool = False) -> Dict[str, Any]:
    """
    👑 [야간선물 · 미국선물(NQ=F/ES=F) · EWY · 글로벌 지수 통합 시가 레이더]
    """
    global _CACHE_DATA, _CACHE_TS
    now_ts = time.time()

    if not force_refresh and _CACHE_DATA is not None and (now_ts - _CACHE_TS) < _CACHE_TTL:
        return _CACHE_DATA

    # 1. 미국 정규 마감/지수(.SOX, .IXIC) & 야간 실시간 선물/한국 프록시(EWY, NQ=F, ES=F)
    sox_info = fetch_naver_index(".SOX")
    ixic_info = fetch_naver_index(".IXIC")
    ewy_info = fetch_yahoo_overnight_quote("EWY")
    nq_info = fetch_yahoo_overnight_quote("NQ=F")
    es_info = fetch_yahoo_overnight_quote("ES=F")

    sox_pct = sox_info["flu_pct"] if sox_info else None
    ixic_pct = ixic_info["flu_pct"] if ixic_info else None
    ewy_pct = ewy_info["flu_pct"] if ewy_info else None
    nq_pct = nq_info["flu_pct"] if nq_info else None
    es_pct = es_info["flu_pct"] if es_info else None

    # 2. 국내 선물 26.12 (장중 실시간 / 장외 전일종가)
    kp_fut = fetch_kospi200_futures_2612()
    kq_fut = fetch_kosdaq150_futures_2612()

    # 야간 체감 등락률 합성: 한국 직접 프록시(EWY) + 실시간 미국 선물(NQ=F/ES=F) + 미국 마감(.SOX/.IXIC)
    kp_overnight_pct, has_kp_on = _weighted_overnight_pct([
        (ewy_pct, 0.40),
        (nq_pct, 0.20),
        (es_pct, 0.15),
        (sox_pct, 0.25),
    ])
    kq_overnight_pct, has_kq_on = _weighted_overnight_pct([
        (ewy_pct, 0.30),
        (nq_pct, 0.35),
        (ixic_pct, 0.25),
        (sox_pct, 0.10),
    ])

    kp_dom_pct = kp_fut["flu_pct"] if kp_fut.get("price", 0.0) > 0 else None
    kq_dom_pct = kq_fut["flu_pct"] if kq_fut.get("price", 0.0) > 0 else None

    kp_regime, kp_badge, kp_reason, kp_eff_pct = _calc_regime_and_badge(
        kp_fut["name"], kp_dom_pct, kp_overnight_pct, has_kp_on, bool(kp_fut.get("is_live"))
    )
    kq_regime, kq_badge, kq_reason, kq_eff_pct = _calc_regime_and_badge(
        kq_fut["name"], kq_dom_pct, kq_overnight_pct, has_kq_on, bool(kq_fut.get("is_live"))
    )

    lead_themes: List[str] = []
    if (sox_pct or 0.0) >= 1.0 or kp_eff_pct >= 0.8:
        lead_themes.append("SEMICONDUCTOR")
    if (ixic_pct or 0.0) >= 1.0 or (nq_pct or 0.0) >= 0.8 or kq_eff_pct >= 0.8:
        lead_themes.append("TECH")

    if "CRASH_LOCK" in (kp_regime, kq_regime):
        overall_regime = "CRASH_LOCK"
    elif "CAUTION_DEFENSE" in (kp_regime, kq_regime) and "STRONG_BULL" not in (kp_regime, kq_regime):
        overall_regime = "CAUTION_DEFENSE"
    elif "STRONG_BULL" in (kp_regime, kq_regime):
        overall_regime = "STRONG_BULL"
    else:
        overall_regime = "NORMAL_BULL"

    result = {
        "sox_pct": round(float(sox_pct or 0.0), 2),
        "ixic_pct": round(float(ixic_pct or 0.0), 2),
        "ewy_pct": round(float(ewy_pct or 0.0), 2),
        "nq_fut_pct": round(float(nq_pct or 0.0), 2),
        "es_fut_pct": round(float(es_pct or 0.0), 2),
        "kospi_fut": {
            "name": kp_fut["name"],
            "price": kp_fut.get("price", 0.0),
            "flu_pct": kp_eff_pct,
            "domestic_flu_pct": round(float(kp_dom_pct or 0.0), 2),
            "overnight_flu_pct": kp_overnight_pct,
            "is_domestic_live": bool(kp_fut.get("is_live")),
            "source": kp_fut.get("source", "DEFAULT"),
            "regime": kp_regime,
            "badge": kp_badge,
            "reason": kp_reason,
        },
        "kosdaq_fut": {
            "name": kq_fut["name"],
            "price": kq_fut.get("price", 0.0),
            "flu_pct": kq_eff_pct,
            "domestic_flu_pct": round(float(kq_dom_pct or 0.0), 2),
            "overnight_flu_pct": kq_overnight_pct,
            "is_domestic_live": bool(kq_fut.get("is_live")),
            "source": kq_fut.get("source", "DEFAULT"),
            "regime": kq_regime,
            "badge": kq_badge,
            "reason": kq_reason,
        },
        "regimes": {
            "KOSPI": {
                "label": kp_fut["name"],
                "flu_rt": kp_eff_pct,
                "regime": kp_regime,
                "badge": kp_badge,
                "reason": kp_reason,
            },
            "KOSDAQ": {
                "label": kq_fut["name"],
                "flu_rt": kq_eff_pct,
                "regime": kq_regime,
                "badge": kq_badge,
                "reason": kq_reason,
            },
        },
        "lead_themes": lead_themes,
        "overall_regime": overall_regime,
        "updated_at": now_ts,
    }

    _CACHE_DATA = result
    _CACHE_TS = now_ts
    return result


US_SECTOR_ETFS: Dict[str, Dict[str, Any]] = {
    "SEMICONDUCTOR": {"symbols": ["SOXX"], "naver": [".SOX"], "threshold_pct": 1.2, "policy": True, "trap": False},
    "POWER_GRID_INFRA": {"symbols": ["GRID", "PAVE", "XLI"], "naver": [], "threshold_pct": 1.0, "policy": True, "trap": False},
    "NUCLEAR_ENERGY": {"symbols": ["URA"], "naver": [], "threshold_pct": 1.2, "policy": True, "trap": False},
    "DEFENSE": {"symbols": ["ITA"], "naver": [], "threshold_pct": 1.0, "policy": True, "trap": False},
    "SHIPBUILDING_MRO": {"symbols": ["BOAT", "SEA"], "naver": [], "threshold_pct": 1.0, "policy": True, "trap": False},
    "ROBOTICS_PHYSICAL_AI": {"symbols": ["BOTZ", "ROBO"], "naver": [], "threshold_pct": 1.0, "policy": True, "trap": False},
    "FINANCE_VALUEUP": {"symbols": ["XLF"], "naver": [], "threshold_pct": 0.9, "policy": True, "trap": False},
    "AI_SW_CLOUD": {"symbols": ["IGV", "NQ=F"], "naver": [".IXIC"], "threshold_pct": 1.0, "policy": False, "trap": True},
    "BIO_HEALTH": {"symbols": ["XBI"], "naver": [], "threshold_pct": 1.2, "policy": False, "trap": True},
}

POLICY_TAILWIND_SECTORS = {
    "SEMICONDUCTOR",
    "POWER_GRID_INFRA",
    "NUCLEAR_ENERGY",
    "DEFENSE",
    "SHIPBUILDING_MRO",
    "ROBOTICS_PHYSICAL_AI",
    "FINANCE_VALUEUP",
}

TRAP_SECTORS = {"AI_SW_CLOUD", "BIO_HEALTH"}

KRX_THEME_KEYWORDS_BY_SECTOR: Dict[str, List[str]] = {
    "SEMICONDUCTOR": ["반도체", "HBM", "HBM4", "소부장", "온디바이스AI", "유리기판", "CXL", "시스템반도체", "패키징"],
    "POWER_GRID_INFRA": ["전력설비", "전력", "전선", "변압기", "ESS", "스마트그리드", "데이터센터"],
    "NUCLEAR_ENERGY": ["원자력", "SMR", "소형모듈원전", "원전"],
    "DEFENSE": ["방위산업", "방산", "우주항공", "드론"],
    "SHIPBUILDING_MRO": ["조선", "조선기자재", "LNG", "MRO", "함정", "해양"],
    "ROBOTICS_PHYSICAL_AI": ["로봇", "휴머노이드", "피지컬AI", "액추에이터", "협동로봇", "자동화"],
    "FINANCE_VALUEUP": ["밸류업", "금융", "지주", "증권", "은행", "보험"],
    "AI_SW_CLOUD": ["AI", "인공지능", "소프트웨어", "클라우드", "보안"],
    "BIO_HEALTH": ["바이오", "비만치료제", "알츠하이머", "항암", "제약", "의료AI", "유전자"],
}


def score_theme_100pt(
    *,
    matched_sectors: List[str],
    us_sectors: Optional[Dict[str, Any]] = None,
    krx_flu_rt: float = 0.0,
    rank_in_theme: int = 1,
    rising_ratio: Optional[float] = None,
) -> Dict[str, Any]:
    """
    100점 만점 테마 티어 스코어링:
      ThemeScore = US_Overnight(45%) + KRX_Momentum(40%) + Policy_Tailwind(+15) - Trap_Penalty(-25)
    """
    us_map = us_sectors or {}
    us_subscores: List[float] = []
    for sec in matched_sectors:
        info = us_map.get(sec) or {}
        if not info.get("available"):
            continue
        pct = float(info.get("pct", 0.0) or 0.0)
        thr = float(info.get("threshold_pct", 1.0) or 1.0)
        if pct >= thr:
            us_subscores.append(min(100.0, 50.0 + (pct - thr) * 20.0))
        else:
            us_subscores.append(max(0.0, 30.0 + pct * 10.0))
    us_score = max(us_subscores) if us_subscores else 30.0

    rank_bonus = 25.0 if rank_in_theme == 1 else (15.0 if rank_in_theme == 2 else 8.0)
    breadth_bonus = 10.0 if (rising_ratio is not None and rising_ratio >= 0.60) else 0.0
    krx_score = min(100.0, max(0.0, float(krx_flu_rt) * 15.0 + rank_bonus + breadth_bonus))

    has_policy = any(sec in POLICY_TAILWIND_SECTORS for sec in matched_sectors)
    is_trap_only = bool(matched_sectors) and all(sec in TRAP_SECTORS for sec in matched_sectors) and (not has_policy)
    policy_bonus = 15.0 if has_policy else 0.0
    trap_penalty = 25.0 if is_trap_only else 0.0

    raw = (us_score * 0.45) + (krx_score * 0.40) + policy_bonus - trap_penalty
    final_score = round(min(100.0, max(0.0, raw)), 2)
    tier = "TIER_S" if final_score >= 80.0 else ("TIER_A" if final_score >= 60.0 else ("TIER_B" if final_score >= 45.0 else "WATCH"))
    return {
        "theme_score": final_score,
        "tier": tier,
        "us_score": round(us_score, 2),
        "krx_score": round(krx_score, 2),
        "policy_bonus": policy_bonus,
        "trap_penalty": trap_penalty,
    }


def fetch_overnight_us_sectors() -> Dict[str, Dict[str, Any]]:
    """간밤 미국 주도 섹터(반도체/전력망/원전/방산/조선MRO/피지컬AI로봇/금융밸류업/AI_SW/바이오) ETF 등락률 조회."""
    sectors: Dict[str, Dict[str, Any]] = {}
    for sector, spec in US_SECTOR_ETFS.items():
        pct: Optional[float] = None
        src_sym = ""
        for sym in spec.get("symbols") or []:
            q = fetch_yahoo_overnight_quote(sym)
            if q and q.get("flu_pct") is not None:
                pct = float(q["flu_pct"])
                src_sym = sym
                break
        if pct is None:
            for nsym in spec.get("naver") or []:
                nq = fetch_naver_index(nsym)
                if nq and nq.get("flu_pct") is not None:
                    pct = float(nq["flu_pct"])
                    src_sym = nsym
                    break
        thr = float(spec.get("threshold_pct", 1.2))
        sectors[sector] = {
            "symbol": src_sym or (spec.get("symbols") or [""])[0],
            "pct": round(float(pct or 0.0), 2),
            "threshold_pct": thr,
            "policy_tailwind": bool(spec.get("policy", False)),
            "trap": bool(spec.get("trap", False)),
            "active": bool(pct is not None and pct >= thr),
            "available": pct is not None,
        }
    return sectors

def get_stock_theme_alignment_score(code: str, radar: Optional[Dict[str, Any]] = None) -> float:
    """
    글로벌 선행 지수 주도 섹터와 종목의 일치 여부에 따른 보너스 가산점 (+0.0 ~ +5.0점)
    - 필라델피아 반도체 지수 강세 시 반도체 관련주 +5.0점
    - 나스닥 지수 강세 시 테크/SW/게임 관련주 +3.0점
    """
    if radar is None:
        radar = get_overnight_market_radar()

    clean_code = str(code).replace("_AL", "").replace("_NX", "").lstrip("A").strip().zfill(6)
    bonus = 0.0
    lead_themes = radar.get("lead_themes", [])

    if "SEMICONDUCTOR" in lead_themes and clean_code in SEMICONDUCTOR_CODES:
        bonus += 5.0
    elif "TECH" in lead_themes and clean_code in TECH_SOFTWARE_CODES:
        bonus += 3.0

    return bonus
