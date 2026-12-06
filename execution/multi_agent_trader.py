"""
5대 변곡선(기준선·세력선·급등관문선·급등관문고가선·테마급등관문선) 기반
4-에이전트(차트·테마·수급·매매결정) 비동기 JSON 파이프라인 및
swing_60m_bot 비차단 Shadow 사이드카 연동 모듈.

실행 방법:
1) 모의(Mock) 모드로 파이프라인 동작 즉시 테스트:
   python execution/multi_agent_trader.py

2) 실제 Gemini API 연동 실행 (.env의 GEMINI_API_KEY 자동 로드):
   python execution/multi_agent_trader.py --live
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

try:
    from dotenv import load_dotenv

    load_dotenv(os.path.join(PROJECT_ROOT, ".env"), override=False)
except Exception:
    pass

from execution.indicators import (
    calculate_all_60m_indicators,
    calculate_daily_seryek_gijun_lines,
    calculate_theme_gate_high,
    calculate_theme_gate_line,
    calculate_theme_gijun_line,
    calculate_theme_seryek_line,
)

try:
    from MovingAveragelineTraid.execution.news_agent import RealtimeNewsAgent as _RealtimeNewsAgent
except Exception:
    try:
        from news_agent import RealtimeNewsAgent as _RealtimeNewsAgent
    except Exception:
        _RealtimeNewsAgent = None

HOLY_GRAIL_WATCHLIST_PATH = os.path.join(CURRENT_DIR, "holy_grail_watchlist.json")
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
DEFAULT_LOG_PATH = os.path.join(LOG_DIR, "trade_decisions_log.jsonl")

logger = logging.getLogger("MultiAgentTrader")

_SHARED_NLP_NEWS_AGENT: Optional[Any] = None


def _score_news_with_realtime_nlp(headlines: list[str]) -> dict[str, Any]:
    """news_agent.py의 확장 금융 키워드 사전(RealtimeNewsAgent._evaluate_with_nlp)으로 뉴스 목록을 채점합니다."""
    global _SHARED_NLP_NEWS_AGENT
    joined = " | ".join(str(h).strip() for h in (headlines or []) if str(h).strip())
    first_hl = str(headlines[0]).strip() if headlines else ""
    if not joined:
        return {
            "score": 50,
            "catalyst": "⚪ 최근 뉴스 없음 (중립)",
            "headline": "",
            "is_emergency_block": False,
        }

    if _RealtimeNewsAgent is not None:
        if _SHARED_NLP_NEWS_AGENT is None:
            _SHARED_NLP_NEWS_AGENT = _RealtimeNewsAgent(init_ai=False)
        res = _SHARED_NLP_NEWS_AGENT._evaluate_with_nlp(joined, first_hl)
        return res

    # Fallback minimal keyword check if news_agent cannot be imported
    bad_hits = [k for k in ("유상증자", "전환사채", "불성실공시", "횡령", "배임", "거래정지") if k in joined]
    if bad_hits and not (bad_hits == ["유상증자"] and "제3자배정" in joined):
        return {
            "score": 20,
            "catalyst": f"🚨{bad_hits[0]}",
            "headline": first_hl,
            "is_emergency_block": True,
        }
    good_hits = [k for k in ("대규모 수주", "단독 공급", "공급 계약", "어닝 서프라이즈", "수주", "흑자 전환", "FDA 승인") if k in joined]
    return {
        "score": 80 if good_hits else 55,
        "catalyst": f"🔥{good_hits[0]}" if good_hits else "일반 시황/중립",
        "headline": first_hl,
        "is_emergency_block": False,
    }


def _load_dotenv_fallback(env_path: str) -> None:
    """python-dotenv 미사용/미로딩 환경에서도 .env의 GEMINI_API_KEY를 안전하게 보완 로드합니다."""
    if os.getenv("GEMINI_API_KEY") or not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as fp:
            for raw_line in fp:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                key = k.strip()
                if key and key not in os.environ:
                    os.environ[key] = v.strip().strip('"').strip("'")
    except Exception:
        pass


_load_dotenv_fallback(os.path.join(PROJECT_ROOT, ".env"))


def _clean_code(code: Any) -> str:
    """종목코드를 6자리 표준 형태로 정규화합니다."""
    s = str(code or "").replace("_AL", "").replace("_NX", "").strip().upper()
    if s.startswith("A") and len(s) == 7:
        s = s[1:]
    if s.isdigit() and len(s) < 6:
        s = s.zfill(6)
    return s


def _strip_json_fences(raw_text: str) -> str:
    """Gemini 응답 앞뒤의 마크다운 JSON 코드 펜스를 제거합니다."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _last_valid_pos(series: Optional[pd.Series]) -> float:
    """시리즈의 마지막 유효 양수 값을 반환하며, 없거나 비유효이면 0.0을 반환합니다."""
    if series is None or len(series) == 0:
        return 0.0
    vals = pd.to_numeric(series, errors="coerce").dropna()
    if vals.empty:
        return 0.0
    v = float(vals.iloc[-1])
    return v if np.isfinite(v) and v > 0 else 0.0


def _calc_seryek_slope_pct(series: Optional[pd.Series], lookback_bars: int = 5) -> float:
    """세력선(계단형 ValueWhen)의 최근 lookback_bars 대비 변화율(%)을 계산합니다."""
    if series is None or len(series) < 2:
        return 0.0
    vals = pd.to_numeric(series, errors="coerce").dropna()
    if len(vals) < 2:
        return 0.0
    idx_back = max(0, len(vals) - 1 - max(1, int(lookback_bars)))
    prev_val = float(vals.iloc[idx_back])
    curr_val = float(vals.iloc[-1])
    if not (np.isfinite(prev_val) and np.isfinite(curr_val) and prev_val > 0):
        return 0.0
    return round(((curr_val - prev_val) / prev_val) * 100.0, 2)


def _normalize_ohlcv_df(df: Optional[pd.DataFrame], sort_col: Optional[str] = None) -> pd.DataFrame:
    """지표 함수 호출 전 컬럼 소문자 정규화 및 시간순 정렬을 수행합니다."""
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.rename(columns={c: str(c).lower() for c in df.columns}).copy()
    if sort_col and sort_col in out.columns:
        out = out.sort_values(sort_col).drop_duplicates(sort_col).reset_index(drop=True)
    return out


# ---------------------------------------------------------------------------
# 1. 에이전트별 시스템 프롬프트
# ---------------------------------------------------------------------------

CHART_ANALYST_PROMPT = """당신은 한국 주식시장의 5대 변곡선(기준선, 세력선, 급등관문선, 급등관문고가선, 테마급등관문선)을 정량 판독하는 차트 분석 AI입니다.
뉴스나 수급을 추측하지 말고, 입력된 가격 및 5대 선 수치 데이터만을 근거로 변곡 상태와 리스크를 판독하십시오.

[판독 기준]
1. 추세 기반(기준선·세력선): 현재가가 기준선 위인지, 세력선 기울기가 양(+)으로 전환되었는지 확인.
2. 돌파 동력(급등관문선·테마급등관문선): 관문선 돌파 여부와 돌파 시 거래량 배수(20일 평균 대비) 평가.
3. 저항대 경계(급등관문고가선): 현재가가 급등관문고가선(surge_gateway_high)의 ±1.5% 저항 근접 대역(0.985~1.015배) 안에 있을 때만 chart_score를 15점 감점하십시오. 단, 급등관문고가선 부근이거나 이미 상향 돌파했더라도 지지 훼손(BROKEN)이 아닌 한 무조건 veto(true)를 발동하지 말고 "veto": false를 유지하십시오.
4. 손절 기준: 진입 시 손절가(기준선 또는 세력선 중 현재가와 더 가까운 지지선)와의 이격률(%) 계산.

반드시 아래 JSON 스키마만 출력하십시오:
{
  "agent": "chart_analyst",
  "ticker": "종목코드",
  "phase": "BASE_ACCUMULATION | GATEWAY_BREAKOUT | OVERHEATED | BROKEN",
  "chart_score": 0,
  "entry_trigger": "돌파/눌림 사유 한 줄 요약",
  "stop_loss_price": 0,
  "stop_loss_gap_pct": 0.0,
  "target_gateway_high": 0,
  "veto": false,
  "veto_reason": null
}"""

THEME_ANALYST_PROMPT = """당신은 주식 시장의 뉴스, 전자공시(DART), 정책 일정, 섹터 순환매를 분석하는 테마 검증 AI입니다.
입력된 종목의 최신 뉴스·공시 목록과 동일 섹터 종목들의 등락률을 분석해 재료의 지속성과 대장주 지위를 판별하십시오.

[판독 기준]
1. 재료 등급: 실적 서프라이즈/대규모 수주/정부 정책(A급), 단순 기대감/언론 보도(B급), 유상증자·전환사채·불성실공시 등 악재(F급 -> 즉시 veto).
2. 지위 판별: 섹터 내 상승률, 거래대금, 테마급등관문선 선도 돌파 여부를 기준으로 대장주(LEADER), 2등주(FOLLOWER), 소외주(LAGGARD) 구분.
3. 소멸 리스크: 재료가 이미 뉴스에 충분히 반영된 '재료 소멸' 구간인지 점검.

반드시 아래 JSON 스키마만 출력하십시오:
{
  "agent": "theme_analyst",
  "ticker": "종목코드",
  "theme_name": "핵심 테마명",
  "catalyst_grade": "A | B | C | F",
  "sector_role": "LEADER | FOLLOWER | LAGGARD",
  "theme_score": 0,
  "key_catalyst": "핵심 재료 요약 한 줄",
  "veto": false,
  "veto_reason": null
}"""

FLOW_ANALYST_PROMPT = """당신은 외국인·기관·프로그램 순매수, 거래대금, 체결강도, 호가창 잔량을 분석하는 수급 검증 AI입니다.
차트 변곡점에서 실제 스마트 머니가 유입되고 있는지, 혹은 고점에서 개인에게 물량을 떠넘기는 패턴인지 판별하십시오.

[판독 기준]
1. 주체별 수급: 최근 3일 및 당일 장중 외국인·기관·프로그램 순매수 추이 확인.
2. 체결 품질: 체결강도 110% 이상 유지 여부와 돌파 캔들에서의 대량 순매수 유입 확인.
3. 설거지 경보: 주가는 급등관문고가선 부근인데 외인·기관이 대량 순매도하고 개인만 순매수하면 즉시 veto 발동.

반드시 아래 JSON 스키마만 출력하십시오:
{
  "agent": "flow_analyst",
  "ticker": "종목코드",
  "smart_money_trend": "STRONG_INFLOW | MILD_INFLOW | NEUTRAL | DISTRIBUTION",
  "flow_score": 0,
  "execution_strength": 0.0,
  "dominant_buyer": "외국인 | 기관 | 프로그램 | 개인",
  "veto": false,
  "veto_reason": null
}"""

ORCHESTRATOR_PROMPT = """당신은 차트(chart_analyst), 테마(theme_analyst), 수급(flow_analyst) 3개 에이전트의 JSON 보고서를 종합해 최종 매매 결정을 내리는 포트폴리오 매니저입니다.

[의사결정 규칙]
1. 거부권(Veto) 우선 원칙: 3개 에이전트 중 단 하나라도 "veto": true를 반환하면 무조건 action은 "SKIP"으로 결정하십시오.
2. 가중 합산 점수: total_score = (chart_score * 0.40) + (flow_score * 0.35) + (theme_score * 0.25).
   - 80점 이상: 적극 진입 (FULL_SIZE)
   - 65~79점: 탐색 분할 진입 (HALF_SIZE)
   - 65점 미만: 관망 (SKIP)
3. 손절 기반 비중 조절: 계좌 총자산의 최대 허용 손실(account_risk_pct)을 차트 AI의 stop_loss_gap_pct로 나누어 최대 투자 비중(%)을 산출하십시오.
4. 목표가·청산 규칙: 1차 익절은 차트 AI의 target_gateway_high(급등관문고가선) 도달 시 물량의 50%, 잔여 물량은 세력선 이탈 시 트레일링 스톱 청산으로 지정하십시오.

반드시 아래 JSON 스키마만 출력하십시오:
{
  "ticker": "종목코드",
  "action": "BUY | SKIP",
  "total_score": 0.0,
  "position_size_pct": 0.0,
  "entry_plan": "시장가/지정가 분할 매수 전략",
  "stop_loss_price": 0,
  "take_profit_1_price": 0,
  "rationale": "3개 에이전트 데이터를 종합한 최종 판단 근거"
}"""


# ---------------------------------------------------------------------------
# 2. 입력 데이터 모델 & 지표/워치리스트 매퍼
# ---------------------------------------------------------------------------

@dataclass
class StockMarketSnapshot:
    ticker: str
    name: str
    current_price: int
    volume_ratio_20d: float
    # 5대 변곡선 수치
    baseline: int              # 기준선
    smart_money_line: int      # 세력선
    smart_money_slope: float   # 세력선 기울기 (%)
    surge_gateway: int         # 급등관문선 (60분봉 theme_gate)
    surge_gateway_high: int    # 급등관문고가선 (60분봉 theme_gate_high)
    theme_gateway: int         # 테마급등관문선 (일봉 theme_gate)
    # 테마/뉴스 입력
    recent_news: list[str]
    sector_peers_summary: str
    # 수급 입력
    foreign_net_buy_krw_m: int
    inst_net_buy_krw_m: int
    program_net_buy_krw_m: int
    retail_net_buy_krw_m: int
    execution_strength: float


def load_holy_grail_all_entries(
    watchlist_path: str = HOLY_GRAIL_WATCHLIST_PATH,
) -> list[dict[str, Any]]:
    """holy_grail_watchlist.json의 모든 유효 종목 엔트리를 정규화해 반환합니다."""
    if not watchlist_path or not os.path.exists(watchlist_path):
        return []
    try:
        with open(watchlist_path, "r", encoding="utf-8") as fp:
            raw = json.load(fp)
    except Exception as exc:
        logger.warning(f"holy_grail_watchlist 로드 실패({watchlist_path}): {exc}")
        return []

    rows = list(raw.values()) if isinstance(raw, dict) else (list(raw) if isinstance(raw, list) else [])
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        code = _clean_code(item.get("code", ""))
        if not code or code in seen:
            continue
        seen.add(code)
        entry = dict(item)
        entry["code"] = code
        entry["name"] = str(item.get("name", "") or code).strip()
        entries.append(entry)
    return entries


def load_holy_grail_immediate_candidates(
    watchlist_path: str = HOLY_GRAIL_WATCHLIST_PATH,
) -> list[dict[str, Any]]:
    """holy_grail_watchlist.json에서 is_immediate_buy_zone == True 후보만 추출합니다."""
    entries = load_holy_grail_all_entries(watchlist_path)
    candidates = [e for e in entries if e.get("is_immediate_buy_zone") is True]
    candidates.sort(key=lambda x: float(x.get("fit_score", 0.0) or 0.0), reverse=True)
    return candidates


def build_sector_peers_summary(
    current_code: str,
    entries: Optional[list[dict[str, Any]]] = None,
    watchlist_path: str = HOLY_GRAIL_WATCHLIST_PATH,
    top_n: int = 3,
) -> str:
    """TR 추가 호출 없이 이미 로드된 holy_grail_watchlist 내 타 종목 등락률(day_ret_pct) 상위 N개를 요약합니다."""
    cc = _clean_code(current_code)
    source = entries if entries is not None else load_holy_grail_all_entries(watchlist_path)
    peers: list[tuple[float, str]] = []
    for item in source:
        if not isinstance(item, dict):
            continue
        item_code = _clean_code(item.get("code", ""))
        if not item_code or item_code == cc:
            continue
        ret_raw = item.get("day_ret_pct")
        if ret_raw is None:
            continue
        try:
            ret_val = float(ret_raw)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(ret_val):
            continue
        name = str(item.get("name") or item_code).strip()
        peers.append((ret_val, f"{name} {ret_val:+.2f}%"))

    if not peers:
        return "미수집"
    peers.sort(key=lambda pair: pair[0], reverse=True)
    return ", ".join(label for _, label in peers[: max(1, int(top_n))])


def compute_five_lines_snapshot_metrics(
    df_daily: Optional[pd.DataFrame],
    df_60m: Optional[pd.DataFrame],
    current_price: float = 0.0,
    as_of_date: Optional[str] = None,
) -> dict[str, Any]:
    """
    indicators.py 함수를 사용해 StockMarketSnapshot용 5대 선 및 20일 거래량 비율을 계산합니다.
      - surge_gateway: 60분봉 theme_gate (미형성 시 일봉 theme_gate 폴백)
      - surge_gateway_high: 60분봉 theme_gate_high (미형성 시 일봉 theme_gate_high 폴백)
      - theme_gateway: 일봉 theme_gate (미형성 시 60분봉 theme_gate 폴백)
      - baseline: 60분봉 theme_gijun (미형성 시 일봉 gijun 폴백)
      - smart_money_line: 60분봉 theme_seryek (미형성 시 일봉 seryek 폴백)
    """
    df_d = _normalize_ohlcv_df(df_daily, sort_col="date")
    df_60 = _normalize_ohlcv_df(df_60m, sort_col="time" if df_60m is not None and "time" in [str(c).lower() for c in df_60m.columns] else None)

    px = float(current_price or 0.0)
    if px <= 0 and not df_60.empty and "close" in df_60.columns:
        px = _last_valid_pos(df_60["close"])
    if px <= 0 and not df_d.empty and "close" in df_d.columns:
        px = _last_valid_pos(df_d["close"])

    gate_60m = 0.0
    gate_high_60m = 0.0
    gijun_60m = 0.0
    seryek_60m = 0.0
    seryek_slope_60m = 0.0
    if not df_60.empty and "close" in df_60.columns and len(df_60) >= 20:
        if "high" not in df_60.columns:
            df_60["high"] = df_60["close"]
        if px > 0:
            df_60.loc[df_60.index[-1], "close"] = px
            df_60.loc[df_60.index[-1], "high"] = max(float(df_60["high"].iloc[-1]), px)
        df_60_ind = calculate_all_60m_indicators(df_60, p1=5, p2=20, p_slow=60)
        gate_60m = _last_valid_pos(df_60_ind.get("theme_gate"))
        gate_high_60m = _last_valid_pos(df_60_ind.get("theme_gate_high"))
        gijun_60m = _last_valid_pos(df_60_ind.get("theme_gijun"))
        seryek_60m = _last_valid_pos(df_60_ind.get("theme_seryek"))
        seryek_slope_60m = _calc_seryek_slope_pct(df_60_ind.get("theme_seryek"), lookback_bars=5)

    d_metrics = calculate_daily_seryek_gijun_lines(
        df_d,
        current_price=(px if px > 0 else None),
        as_of_date=as_of_date,
    )
    gate_daily = 0.0
    gate_high_daily = 0.0
    seryek_slope_daily = 0.0
    vol_ratio_20d = 0.0
    if not df_d.empty and "close" in df_d.columns and len(df_d) >= 10:
        df_d_work = df_d.copy()
        if "high" not in df_d_work.columns:
            df_d_work["high"] = df_d_work["close"]
        if px > 0:
            today_str = (as_of_date or datetime.now().strftime("%Y%m%d")).replace("-", "").replace("/", "").strip()[:8]
            last_dt = str(df_d_work["date"].iloc[-1]).replace("-", "").replace("/", "").strip()[:8] if "date" in df_d_work.columns else today_str
            if last_dt == today_str or "date" not in df_d_work.columns:
                df_d_work.loc[df_d_work.index[-1], "close"] = px
                df_d_work.loc[df_d_work.index[-1], "high"] = max(float(df_d_work["high"].iloc[-1]), px)
            else:
                new_row = {col: df_d_work[col].iloc[-1] for col in df_d_work.columns}
                new_row["date"] = today_str
                new_row["close"] = px
                new_row["high"] = px
                df_d_work = pd.concat([df_d_work, pd.DataFrame([new_row])], ignore_index=True)

        df_d_ind = calculate_theme_gate_line(df_d_work, p1=5, p2=20)
        df_d_ind = calculate_theme_gate_high(df_d_ind, p1=5, p2=20)
        df_d_ind = calculate_theme_gijun_line(df_d_ind, p_fast=5, p_mid=20, p_slow=60)
        df_d_ind = calculate_theme_seryek_line(df_d_ind, p_fast=5, p_mid=20, p_slow=60, gate_p1=5, gate_p2=20)
        gate_daily = _last_valid_pos(df_d_ind.get("theme_gate"))
        gate_high_daily = _last_valid_pos(df_d_ind.get("theme_gate_high"))
        seryek_slope_daily = _calc_seryek_slope_pct(df_d_ind.get("theme_seryek"), lookback_bars=5)

        if "volume" in df_d.columns:
            vols = pd.to_numeric(df_d["volume"], errors="coerce").fillna(0.0).abs()
            if len(vols) >= 2:
                curr_v = float(vols.iloc[-1])
                prev_win = vols.iloc[max(0, len(vols) - 21):-1]
                avg20 = float(prev_win.mean()) if len(prev_win) > 0 else 0.0
                if avg20 > 0:
                    vol_ratio_20d = round(curr_v / avg20, 2)

    if vol_ratio_20d <= 0:
        tv_ratio_pct = float(d_metrics.get("tv_ratio_pct", 0.0) or 0.0)
        vol_ratio_20d = round(tv_ratio_pct / 100.0, 2) if tv_ratio_pct > 0 else 1.0

    baseline = gijun_60m if gijun_60m > 0 else float(d_metrics.get("gijun", 0.0) or 0.0)
    smart_money_line = seryek_60m if seryek_60m > 0 else float(d_metrics.get("seryek", 0.0) or 0.0)
    smart_money_slope = seryek_slope_60m if seryek_60m > 0 else seryek_slope_daily
    surge_gateway = gate_60m if gate_60m > 0 else gate_daily
    surge_gateway_high = gate_high_60m if gate_high_60m > 0 else gate_high_daily
    theme_gateway = gate_daily if gate_daily > 0 else gate_60m

    return {
        "current_price": int(round(px)) if px > 0 else 0,
        "volume_ratio_20d": vol_ratio_20d,
        "baseline": int(round(baseline)) if baseline > 0 else 0,
        "smart_money_line": int(round(smart_money_line)) if smart_money_line > 0 else 0,
        "smart_money_slope": float(smart_money_slope),
        "surge_gateway": int(round(surge_gateway)) if surge_gateway > 0 else 0,
        "surge_gateway_high": int(round(surge_gateway_high)) if surge_gateway_high > 0 else 0,
        "theme_gateway": int(round(theme_gateway)) if theme_gateway > 0 else 0,
        "daily_metrics": d_metrics,
    }


def build_stock_market_snapshot(
    code: str,
    name: str,
    df_daily: Optional[pd.DataFrame],
    df_60m: Optional[pd.DataFrame],
    current_price: float = 0.0,
    execution_strength: float = 100.0,
    recent_news: Optional[list[str]] = None,
    fallback_candidate: Optional[dict[str, Any]] = None,
    as_of_date: Optional[str] = None,
    sector_peers_summary: Optional[str] = None,
    foreign_net_buy_krw_m: int = 0,
    inst_net_buy_krw_m: int = 0,
    program_net_buy_krw_m: int = 0,
    retail_net_buy_krw_m: int = 0,
    investor_flow: Optional[dict[str, Any]] = None,
    watchlist_entries: Optional[list[dict[str, Any]]] = None,
) -> StockMarketSnapshot:
    """indicators.py + order_flow.py + news_agent.py + ka10059 출력을 StockMarketSnapshot으로 변환합니다."""
    cc = _clean_code(code)
    fb = fallback_candidate or {}
    lines = compute_five_lines_snapshot_metrics(
        df_daily=df_daily,
        df_60m=df_60m,
        current_price=current_price,
        as_of_date=as_of_date,
    )
    px = lines["current_price"] or int(round(float(fb.get("price", 0.0) or 0.0)))
    baseline = lines["baseline"] or int(round(float(fb.get("gijun_line", 0.0) or 0.0)))
    smart_money = lines["smart_money_line"] or baseline
    surge_gateway = lines["surge_gateway"] or int(round(float(fb.get("gate_line", 0.0) or 0.0)))
    theme_gateway = lines["theme_gateway"] or surge_gateway
    surge_gateway_high = lines["surge_gateway_high"] or surge_gateway

    clean_news = [str(n).strip() for n in (recent_news or []) if str(n).strip()]
    if not clean_news:
        clean_news = ["최근 뉴스 없음"]

    inv = investor_flow if isinstance(investor_flow, dict) else {}
    foreign_val = int(inv.get("foreign_net_buy_krw_m", foreign_net_buy_krw_m) or 0)
    inst_val = int(inv.get("inst_net_buy_krw_m", inst_net_buy_krw_m) or 0)
    program_val = int(inv.get("program_net_buy_krw_m", program_net_buy_krw_m) or 0)
    retail_val = int(inv.get("retail_net_buy_krw_m", retail_net_buy_krw_m) or 0)

    peers_txt = str(sector_peers_summary or "").strip()
    if not peers_txt or peers_txt == "미수집":
        fb_peers = str(fb.get("sector_peers_summary") or "").strip()
        if fb_peers and fb_peers != "미수집":
            peers_txt = fb_peers
        elif watchlist_entries is not None:
            peers_txt = build_sector_peers_summary(cc, entries=watchlist_entries)
        else:
            peers_txt = "미수집"

    return StockMarketSnapshot(
        ticker=cc,
        name=str(name or fb.get("name") or code).strip(),
        current_price=int(px),
        volume_ratio_20d=float(lines["volume_ratio_20d"]),
        baseline=int(baseline),
        smart_money_line=int(smart_money),
        smart_money_slope=float(lines["smart_money_slope"]),
        surge_gateway=int(surge_gateway),
        surge_gateway_high=int(surge_gateway_high),
        theme_gateway=int(theme_gateway),
        recent_news=clean_news,
        sector_peers_summary=peers_txt,
        foreign_net_buy_krw_m=foreign_val,
        inst_net_buy_krw_m=inst_val,
        program_net_buy_krw_m=program_val,
        retail_net_buy_krw_m=retail_val,
        execution_strength=round(float(execution_strength or 100.0), 2),
    )


# ---------------------------------------------------------------------------
# 3. 비동기 LLM 클라이언트 (Live Gemini REST API + Mock 모드)
# ---------------------------------------------------------------------------

class AsyncAgentClient:
    def __init__(
        self,
        live: bool = False,
        model: Optional[str] = None,
        auto_fallback_local: bool = False,
    ) -> None:
        self.live = bool(live)
        self.model = (model or os.getenv("GEMINI_MODEL", "gemini-2.5-flash")).strip() or "gemini-2.5-flash"
        self.auto_fallback_local = bool(auto_fallback_local)
        self.fallback_reason: str = ""
        _load_dotenv_fallback(os.path.join(PROJECT_ROOT, ".env"))
        self.api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if self.live and not self.api_key:
            if self.auto_fallback_local:
                self.fallback_reason = "GEMINI_API_KEY 미설정"
                self.live = False
                logger.warning("⚠️ [AI Shadow] GEMINI_API_KEY 없음 — 토큰 없는 로컬 규칙 모드로 자동 전환합니다.")
            else:
                raise RuntimeError("LIVE 모드에서는 GEMINI_API_KEY 환경변수(.env)가 필요합니다.")

    async def call_json_agent(
        self,
        agent_name: str,
        system_prompt: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if not self.live:
            return await self._mock_response(agent_name, payload)

        try:
            return await asyncio.to_thread(
                self._sync_gemini_call,
                system_prompt,
                json.dumps(payload, ensure_ascii=False, indent=2),
            )
        except Exception as exc:
            if self.auto_fallback_local:
                if not self.fallback_reason:
                    self.fallback_reason = str(exc)
                    logger.warning(f"⚠️ [AI Shadow] Gemini API 실패({exc}) — 로컬 규칙 모드로 자동 전환합니다.")
                self.live = False
                return await self._mock_response(agent_name, payload)
            raise

    def _sync_gemini_call(self, system_prompt: str, user_content: str) -> dict[str, Any]:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent?key={self.api_key}"
        )
        body = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_content}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Gemini API HTTP {exc.code}: {detail}") from exc

        text = raw["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(_strip_json_fences(text))

    async def _mock_response(self, agent_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        """API 키 없이도 파이프라인 흐름과 Veto/가중치 로직을 검증하는 모의 응답기"""
        await asyncio.sleep(0.05)

        if agent_name == "chart_analyst":
            price = payload["current_price"]
            base = payload["baseline"]
            sm = payload["smart_money_line"]
            gw = payload["surge_gateway"]
            gw_high = payload["surge_gateway_high"]
            tgw = payload.get("theme_gateway", 0)
            slope = float(payload.get("smart_money_slope", 0.0) or 0.0)
            support = max(base, sm) if price >= max(base, sm) else min(base, sm)
            gap_pct = round(max(1.0, ((price - support) / price) * 100), 2) if price > 0 and support > 0 else 1.0
            near_gate_high = bool(gw_high > 0 and (gw_high * 0.985) <= price <= (gw_high * 1.015))
            broken = bool(base > 0 and price < base * 0.985 and (sm <= 0 or price < sm * 0.985))
            breakout = bool(gw > 0 and price >= gw and payload["volume_ratio_20d"] >= 1.5 and not broken)
            theme_breakout = bool(tgw > 0 and price >= tgw)

            if broken:
                phase = "BROKEN"
                score = 35
                trigger = "기준선·세력선 지지선 하향 이탈"
                veto = True
                veto_reason = "기준선·세력선 동반 하회(추세 훼손)"
            elif breakout:
                phase = "GATEWAY_BREAKOUT"
                score = min(94, 88 + (3 if theme_breakout else 0) + (2 if slope > 0 else 0))
                trigger = "급등관문선 거래량 동반 돌파" + ("·테마관문선 돌파" if theme_breakout else "")
                veto = False
                veto_reason = None
            else:
                phase = "BASE_ACCUMULATION"
                score = 72 if theme_breakout else 70
                trigger = "기준선 상단 안착"
                veto = False
                veto_reason = None

            if (not broken) and near_gate_high:
                score = max(0, score - 15)
                trigger = f"{trigger} (급등관문고가선 ±1.5% 저항대 -15점)"
                veto = False
                veto_reason = None

            return {
                "agent": "chart_analyst",
                "ticker": payload["ticker"],
                "phase": phase,
                "chart_score": score,
                "entry_trigger": trigger,
                "stop_loss_price": support,
                "stop_loss_gap_pct": gap_pct,
                "target_gateway_high": gw_high,
                "veto": veto,
                "veto_reason": veto_reason,
            }

        if agent_name == "theme_analyst":
            headlines = list(payload.get("recent_news") or [])
            news_text = " ".join(headlines)
            nlp_eval = _score_news_with_realtime_nlp(headlines)
            bad_news = bool(nlp_eval.get("is_emergency_block", False))
            nlp_score = int(nlp_eval.get("score", 50) or 50)
            if bad_news:
                grade = "F"
                role = "LAGGARD"
                theme_score = min(nlp_score, 20)
                veto_reason = f"악재성 자금조달/공시 감지 ({nlp_eval.get('catalyst', '')})"
            elif nlp_score >= 70:
                grade = "A"
                role = "LEADER"
                theme_score = max(80, nlp_score)
                veto_reason = None
            elif nlp_score >= 55:
                grade = "B"
                role = "FOLLOWER"
                theme_score = max(65, nlp_score)
                veto_reason = None
            else:
                grade = "C"
                role = "FOLLOWER"
                theme_score = max(45, nlp_score)
                veto_reason = None

            return {
                "agent": "theme_analyst",
                "ticker": payload["ticker"],
                "theme_name": "AI 전력인프라" if "변압기" in news_text or "전력" in news_text else "일반/미분류",
                "catalyst_grade": grade,
                "sector_role": role,
                "theme_score": theme_score,
                "key_catalyst": nlp_eval.get("catalyst") or (headlines[0] if headlines else "특이 공시 없음"),
                "veto": bad_news,
                "veto_reason": veto_reason,
            }

        if agent_name == "flow_analyst":
            smart_net = payload["foreign_net_buy_krw_m"] + payload["inst_net_buy_krw_m"]
            strength = payload["execution_strength"]
            distributing = smart_net < -5000 and payload["retail_net_buy_krw_m"] > 5000
            return {
                "agent": "flow_analyst",
                "ticker": payload["ticker"],
                "smart_money_trend": "DISTRIBUTION" if distributing else ("STRONG_INFLOW" if (smart_net > 5000 or strength >= 115) else "MILD_INFLOW"),
                "flow_score": 20 if distributing else (85 if (smart_net > 5000 or strength >= 115) else 62),
                "execution_strength": strength,
                "dominant_buyer": "개인" if distributing else ("외국인" if payload["foreign_net_buy_krw_m"] >= payload["inst_net_buy_krw_m"] else "기관"),
                "veto": distributing,
                "veto_reason": "외인·기관 동반 순매도 및 개인 물량 떠넘기기 감지" if distributing else None,
            }

        chart = payload["chart_json"]
        theme = payload["theme_json"]
        flow = payload["flow_json"]
        risk_pct = payload["account_risk_pct"]

        vetoes = [
            r for r in (chart.get("veto_reason"), theme.get("veto_reason"), flow.get("veto_reason"))
            if r
        ]
        total_score = round(
            chart["chart_score"] * 0.40
            + flow["flow_score"] * 0.35
            + theme["theme_score"] * 0.25,
            2,
        )

        if vetoes or total_score < 65:
            action = "SKIP"
            pos_pct = 0.0
            entry_plan = "진입 보류 (거부권 발동 또는 점수 미달)"
        else:
            action = "BUY"
            raw_pos = round(risk_pct / max(chart["stop_loss_gap_pct"], 0.5) * 100, 1)
            max_cap = 20.0 if total_score >= 80 else 10.0
            pos_pct = min(raw_pos, max_cap)
            entry_plan = (
                f"1차 시장가 {round(pos_pct * 0.5, 1)}% 진입 후 "
                f"급등관문선 지지 확인 시 잔여 {round(pos_pct * 0.5, 1)}% 분할 매수"
            )

        return {
            "ticker": chart["ticker"],
            "action": action,
            "total_score": total_score,
            "position_size_pct": pos_pct,
            "entry_plan": entry_plan,
            "stop_loss_price": chart["stop_loss_price"],
            "take_profit_1_price": chart["target_gateway_high"],
            "rationale": (
                f"차트({chart['chart_score']})·수급({flow['flow_score']})·테마({theme['theme_score']}) "
                + (f"거부권 사유: {', '.join(vetoes)}" if vetoes else f"합산 {total_score}점으로 진입 조건 충족")
            ),
        }


# ---------------------------------------------------------------------------
# 4. 4-에이전트 비동기 파이프라인 오케스트레이터 & Shadow 사이드카
# ---------------------------------------------------------------------------

async def evaluate_single_stock(
    client: AsyncAgentClient,
    snapshot: StockMarketSnapshot,
    account_risk_pct: float = 1.5,
) -> dict[str, Any]:
    # 1단계: 3개 분석 에이전트 병렬 호출
    chart_task = client.call_json_agent(
        "chart_analyst",
        CHART_ANALYST_PROMPT,
        {
            "ticker": snapshot.ticker,
            "name": snapshot.name,
            "current_price": snapshot.current_price,
            "volume_ratio_20d": snapshot.volume_ratio_20d,
            "baseline": snapshot.baseline,
            "smart_money_line": snapshot.smart_money_line,
            "smart_money_slope": snapshot.smart_money_slope,
            "surge_gateway": snapshot.surge_gateway,
            "surge_gateway_high": snapshot.surge_gateway_high,
            "theme_gateway": snapshot.theme_gateway,
        },
    )
    theme_task = client.call_json_agent(
        "theme_analyst",
        THEME_ANALYST_PROMPT,
        {
            "ticker": snapshot.ticker,
            "name": snapshot.name,
            "recent_news": snapshot.recent_news,
            "sector_peers_summary": snapshot.sector_peers_summary,
            "theme_gateway": snapshot.theme_gateway,
            "current_price": snapshot.current_price,
        },
    )
    flow_task = client.call_json_agent(
        "flow_analyst",
        FLOW_ANALYST_PROMPT,
        {
            "ticker": snapshot.ticker,
            "name": snapshot.name,
            "foreign_net_buy_krw_m": snapshot.foreign_net_buy_krw_m,
            "inst_net_buy_krw_m": snapshot.inst_net_buy_krw_m,
            "program_net_buy_krw_m": snapshot.program_net_buy_krw_m,
            "retail_net_buy_krw_m": snapshot.retail_net_buy_krw_m,
            "execution_strength": snapshot.execution_strength,
        },
    )

    chart_json, theme_json, flow_json = await asyncio.gather(
        chart_task, theme_task, flow_task
    )

    # 2단계: 오케스트레이터에 3개 JSON 전달해 최종 매매 결정
    decision_json = await client.call_json_agent(
        "orchestrator",
        ORCHESTRATOR_PROMPT,
        {
            "chart_json": chart_json,
            "theme_json": theme_json,
            "flow_json": flow_json,
            "account_risk_pct": account_risk_pct,
        },
    )

    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "ticker": snapshot.ticker,
        "name": snapshot.name,
        "snapshot": asdict(snapshot),
        "agents": {
            "chart": chart_json,
            "theme": theme_json,
            "flow": flow_json,
        },
        "decision": decision_json,
    }


async def run_batch_pipeline(
    snapshots: list[StockMarketSnapshot],
    live: bool = False,
    max_concurrency: int = 5,
    log_path: str = DEFAULT_LOG_PATH,
) -> list[dict[str, Any]]:
    client = AsyncAgentClient(live=live)
    semaphore = asyncio.Semaphore(max_concurrency)

    async def _bounded_eval(snap: StockMarketSnapshot) -> dict[str, Any]:
        async with semaphore:
            return await evaluate_single_stock(client, snap)

    results = await asyncio.gather(*(_bounded_eval(s) for s in snapshots))

    parent = os.path.dirname(os.path.abspath(log_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        for item in results:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

    return results


class MultiAgentShadowSidecar:
    """
    swing_60m_bot 전용 비차단 백그라운드 AI Shadow 사이드카:
      - holy_grail_watchlist.json에서 is_immediate_buy_zone == True 후보만 큐에 등록
      - 전용 데몬 스레드(비동기 이벤트 루프)에서 평가 후 TTL 캐시에 저장 및 JSONL 기록
      - 실제 주문·손절에는 일절 개입하지 않음 (Shadow-Only)
    """

    def __init__(
        self,
        snapshot_fetcher: Callable[[str, dict[str, Any]], Optional[StockMarketSnapshot]],
        watchlist_path: str = HOLY_GRAIL_WATCHLIST_PATH,
        live: bool = False,
        ttl_sec: float = 300.0,
        max_concurrency: int = 2,
        log_path: Optional[str] = None,
        client: Optional[AsyncAgentClient] = None,
        account_risk_pct: float = 1.5,
        auto_fallback_local: bool = True,
    ) -> None:
        self.snapshot_fetcher = snapshot_fetcher
        self.watchlist_path = watchlist_path
        self.ttl_sec = max(10.0, float(ttl_sec))
        self.max_concurrency = max(1, int(max_concurrency))
        self.account_risk_pct = float(account_risk_pct)
        self.auto_fallback_local = bool(auto_fallback_local)
        self.log_path = log_path or os.path.join(
            LOG_DIR, f"multi_agent_shadow_{datetime.now().strftime('%Y%m%d')}.jsonl"
        )

        self.enabled = True
        if client is not None:
            self.client: Optional[AsyncAgentClient] = client
        else:
            try:
                self.client = AsyncAgentClient(
                    live=bool(live),
                    auto_fallback_local=self.auto_fallback_local,
                )
            except Exception as exc:
                logger.warning(f"⚠️ [AI Shadow] AsyncAgentClient 초기화 실패({exc}) — 사이드카 비활성화")
                self.client = None
                self.enabled = False

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._queued: set[str] = set()
        self._in_flight: set[str] = set()
        self._task_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._last_wl_mtime: float = -1.0
        self._cached_all_wl_entries: list[dict[str, Any]] = []
        self._cached_wl_candidates: list[dict[str, Any]] = []
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        """백그라운드 Shadow 평가 스레드를 시작합니다 (이미 실행 중이면 무시)."""
        if not self.enabled or self.client is None:
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._worker_thread_main,
                daemon=True,
                name="MultiAgentShadowSidecar",
            )
            self._thread.start()
        mode_lbl = (
            f"LIVE(Gemini:{self.client.model})"
            if self.client.live
            else "LOCAL_RULE(토큰미사용 · 5대선+NLP)"
        )
        logger.info(
            f"🤖 [AI Shadow 사이드카 시작] 모드:{mode_lbl} | TTL:{self.ttl_sec:.0f}s | "
            f"대상:{os.path.basename(self.watchlist_path)}(is_immediate_buy_zone==true)"
        )
        return True

    def stop(self, timeout: float = 2.0) -> None:
        """사이드카 스레드를 안전하게 중지합니다."""
        self._stop_event.set()
        self._task_queue.put(None)
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)

    def _get_immediate_candidates(self) -> list[dict[str, Any]]:
        if not os.path.exists(self.watchlist_path):
            return []
        try:
            mtime = os.path.getmtime(self.watchlist_path)
        except OSError:
            mtime = 0.0
        with self._lock:
            if mtime != self._last_wl_mtime:
                all_entries = load_holy_grail_all_entries(self.watchlist_path)
                self._cached_all_wl_entries = all_entries
                cands = []
                for e in all_entries:
                    if e.get("is_immediate_buy_zone") is True:
                        ce = dict(e)
                        ce["sector_peers_summary"] = build_sector_peers_summary(ce["code"], entries=all_entries)
                        cands.append(ce)
                cands.sort(key=lambda x: float(x.get("fit_score", 0.0) or 0.0), reverse=True)
                self._cached_wl_candidates = cands
                self._last_wl_mtime = mtime
            return [dict(c) for c in self._cached_wl_candidates]

    def enqueue_from_watchlist(self, force: bool = False, now_ts: Optional[float] = None) -> list[str]:
        """is_immediate_buy_zone == True 종목 중 TTL 만료/미평가 종목만 비차단 큐에 투입합니다."""
        if not self.enabled:
            return []
        candidates = self._get_immediate_candidates()
        now = float(time.time() if now_ts is None else now_ts)
        added: list[str] = []
        for cand in candidates:
            if self.enqueue_code(cand["code"], candidate=cand, force=force, now_ts=now):
                added.append(cand["code"])
        return added

    def enqueue_code(
        self,
        code: str,
        candidate: Optional[dict[str, Any]] = None,
        force: bool = False,
        now_ts: Optional[float] = None,
    ) -> bool:
        """단일 후보 코드를 중복/TTL 확인 후 백그라운드 평가 큐에 등록합니다."""
        if not self.enabled or self.client is None:
            return False
        cc = _clean_code(code)
        if not cc:
            return False
        now = float(time.time() if now_ts is None else now_ts)
        with self._lock:
            if cc in self._queued or cc in self._in_flight:
                return False
            if not force:
                cached = self._cache.get(cc)
                if cached and now < float(cached.get("expires_at", 0.0)):
                    return False
            self._queued.add(cc)
            self._task_queue.put((cc, dict(candidate or {"code": cc})))
            self._cond.notify_all()
            return True

    def get_cached_decision(self, code: str, allow_expired: bool = False, now_ts: Optional[float] = None) -> Optional[dict[str, Any]]:
        """TTL 캐시에서 최신 Shadow AI 평가 결과를 비차단으로 조회합니다."""
        cc = _clean_code(code)
        now = float(time.time() if now_ts is None else now_ts)
        with self._lock:
            entry = self._cache.get(cc)
            if not entry or entry.get("result") is None:
                return None
            if not allow_expired and now >= float(entry.get("expires_at", 0.0)):
                return None
            return dict(entry)

    def get_all_cached_decisions(self, include_expired: bool = False, now_ts: Optional[float] = None) -> dict[str, dict[str, Any]]:
        """캐시된 모든 Shadow AI 평가 결과를 반환합니다."""
        now = float(time.time() if now_ts is None else now_ts)
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for k, entry in self._cache.items():
                if entry.get("result") is None:
                    continue
                if include_expired or now < float(entry.get("expires_at", 0.0)):
                    out[k] = dict(entry)
            return out

    def flush(self, timeout: float = 20.0) -> bool:
        """대기 중이거나 실행 중인 Shadow 평가 작업이 완료될 때까지 최대 timeout초 대기합니다."""
        deadline = time.time() + max(0.0, float(timeout))
        with self._cond:
            while self._queued or self._in_flight:
                rem = deadline - time.time()
                if rem <= 0:
                    return False
                self._cond.wait(timeout=min(0.25, rem))
            return True

    def _append_jsonl_record(self, record: dict[str, Any]) -> None:
        parent = os.path.dirname(os.path.abspath(self.log_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _worker_thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._async_worker_loop())
        except Exception as exc:
            logger.error(f"❌ [AI Shadow] 워커 이벤트 루프 종료 예외: {exc}", exc_info=True)
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _async_worker_loop(self) -> None:
        semaphore = asyncio.Semaphore(self.max_concurrency)
        pending_tasks: set[asyncio.Task] = set()

        async def _process_one(cc: str, cand: dict[str, Any]) -> None:
            try:
                async with semaphore:
                    snap = await asyncio.to_thread(self.snapshot_fetcher, cc, cand)
                    if snap is None or self.client is None:
                        return
                    eval_res = await evaluate_single_stock(
                        self.client,
                        snap,
                        account_risk_pct=self.account_risk_pct,
                    )
                now = time.time()
                eval_mode = (
                    "LIVE_GEMINI"
                    if self.client.live
                    else ("LOCAL_RULE_FALLBACK" if getattr(self.client, "fallback_reason", "") else "LOCAL_RULE")
                )
                record = {
                    "mode": "SHADOW",
                    "eval_mode": eval_mode,
                    "fit_score": cand.get("fit_score"),
                    **eval_res,
                }
                self._append_jsonl_record(record)
                with self._cond:
                    self._cache[cc] = {
                        "updated_at": now,
                        "expires_at": now + self.ttl_sec,
                        "result": record,
                    }

                dec = record.get("decision") or {}
                agents = record.get("agents") or {}
                veto_reasons = [
                    str(a.get("veto_reason"))
                    for a in (agents.get("chart"), agents.get("theme"), agents.get("flow"))
                    if isinstance(a, dict) and a.get("veto") and a.get("veto_reason")
                ]
                logger.info(
                    f"🧠 [AI Shadow] [{record['name']}({cc})] {dec.get('action', 'SKIP')} | "
                    f"점수:{dec.get('total_score', 0)} | 비중권고:{dec.get('position_size_pct', 0)}% | "
                    f"체결강도:{snap.execution_strength:.1f}% | 거부권:{', '.join(veto_reasons) if veto_reasons else '없음'} | "
                    f"{dec.get('rationale', '')}"
                )
            except Exception as exc:
                err_msg = str(exc)
                now = time.time()
                is_billing_or_auth = any(
                    tok in err_msg for tok in ("HTTP 402", "HTTP 401", "HTTP 403", "RESOURCE_EXHAUSTED")
                )
                cooldown_sec = self.ttl_sec if is_billing_or_auth else min(self.ttl_sec, 60.0)
                with self._cond:
                    self._cache[cc] = {
                        "updated_at": now,
                        "expires_at": now + cooldown_sec,
                        "error": err_msg,
                        "result": None,
                    }
                logger.warning(
                    f"⚠️ [AI Shadow] [{cand.get('name', cc)}({cc})] 평가 실패"
                    f"({cooldown_sec:.0f}s 쿨다운): {err_msg}"
                )
            finally:
                with self._cond:
                    self._in_flight.discard(cc)
                    self._cond.notify_all()

        while not self._stop_event.is_set():
            try:
                item = self._task_queue.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.2)
                continue

            if item is None:
                break

            cc, cand = item
            with self._cond:
                self._queued.discard(cc)
                if self._stop_event.is_set():
                    self._cond.notify_all()
                    break
                self._in_flight.add(cc)

            task = asyncio.create_task(_process_one(cc, cand))
            pending_tasks.add(task)
            task.add_done_callback(pending_tasks.discard)

        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)


# ---------------------------------------------------------------------------
# 5. 실행 예시 (정상 돌파 종목 vs 과열/설거지 거부권 종목)
# ---------------------------------------------------------------------------

SAMPLE_SNAPSHOTS = [
    StockMarketSnapshot(
        ticker="010120",
        name="LS ELECTRIC",
        current_price=198500,
        volume_ratio_20d=2.4,
        baseline=182000,
        smart_money_line=189000,
        smart_money_slope=1.8,
        surge_gateway=195000,
        surge_gateway_high=225000,
        theme_gateway=193000,
        recent_news=[
            "북미 빅테크 데이터센터향 초고압 변압기 4,200억 규모 장기 수주 공시",
            "전력기기 섹터 동반 강세, 테마급등관문선 선도 돌파",
        ],
        sector_peers_summary="HD현대일렉트릭 +4.2%, 효성중공업 +3.8%",
        foreign_net_buy_krw_m=18500,
        inst_net_buy_krw_m=9200,
        program_net_buy_krw_m=11400,
        retail_net_buy_krw_m=-26500,
        execution_strength=134.5,
    ),
    StockMarketSnapshot(
        ticker="999990",
        name="예시과열주",
        current_price=49600,
        volume_ratio_20d=3.1,
        baseline=41000,
        smart_money_line=44500,
        smart_money_slope=-0.4,
        surge_gateway=46000,
        surge_gateway_high=50000,
        theme_gateway=45500,
        recent_news=[
            "신규 사업 진출 기대감 부각",
            "운영자금 조달 목적 300억 규모 전환사채 발행 결정",
        ],
        sector_peers_summary="동일 테마 평균 -0.8% 약보합",
        foreign_net_buy_krw_m=-7200,
        inst_net_buy_krw_m=-3800,
        program_net_buy_krw_m=-4100,
        retail_net_buy_krw_m=11500,
        execution_strength=88.2,
    ),
]


async def main() -> None:
    parser = argparse.ArgumentParser(description="5대 변곡선 기반 4-AI 비동기 매매 파이프라인")
    parser.add_argument("--live", action="store_true", help="실제 Gemini API 호출 모드 사용")
    args = parser.parse_args()

    results = await run_batch_pipeline(SAMPLE_SNAPSHOTS, live=args.live)
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
