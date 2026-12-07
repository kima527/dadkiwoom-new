"""
intraday_catalyst_worker.py - Stage 4 (09:30 ~ 14:20) 장중 돌발 재료 포착 및 조건부 BREAKING_CATALYST 승격 워커.

역할:
  1) kiwoom_client (ka10023 3분 급증 + ka10054 상승VI) 및 실시간 뉴스(30분 신선도)·DART 공시(옵션 B/A) 비차단 폴링
  2) 일봉 5대선(급등관문고가선 돌파 + 기준선/세력선 돌파·준비) 우선순위 점수 동기화
  3) 악재(CB/유증/횡령/DART VETO) 차단 + [신선 재료 + 실수급 폭발] 교집합 종목만 BREAKING_CATALYST 등급 승격
  4) Stage 1 veto_codes 및 Stage 3 tier1_leaders JSON 주기 연동
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, time as dtime
from typing import Any, Dict, List, Optional, Set

from execution.dart_disclosure_scanner import DartDisclosureScanner
from execution.premarket_stage2_3_scanner import inject_stage3_leaders_into_bot, load_stage1_payload
from execution.refresh_daily_universe import is_excluded_instrument, normalize_code
from MovingAveragelineTraid.execution.news_agent import RealtimeNewsAgent

try:
    from kiwoom_client import is_global_rest_quiet_window
except Exception:
    is_global_rest_quiet_window = lambda dt=None: False

logger = logging.getLogger("IntradayCatalystWorker")


class IntradayDiscoveryWorker:
    """
    Scalp120tBot과 독립 스레드로 동작하며 장중 돌발 재료·VI·급증 종목을 탐지해 BREAKING_CATALYST로 승격합니다.
    """

    def __init__(
        self,
        bot: Any,
        news_agent: Optional[RealtimeNewsAgent] = None,
        dart_scanner: Optional[DartDisclosureScanner] = None,
        ka10023_interval_sec: float = 20.0,
        ka10054_interval_sec: float = 15.0,
        dart_interval_sec: float = 60.0,
    ):
        self.bot = bot
        self.news_agent = news_agent or RealtimeNewsAgent(cache_ttl_sec=45, init_ai=False)
        self.dart_scanner = dart_scanner or DartDisclosureScanner()
        self.ka10023_interval_sec = float(ka10023_interval_sec)
        self.ka10054_interval_sec = float(ka10054_interval_sec)
        self.dart_interval_sec = float(dart_interval_sec)

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_10023_ts = 0.0
        self._last_10054_ts = 0.0
        self._last_dart_ts = 0.0
        self._last_stage1_veto_sync = 0.0
        self._last_stage3_inject_ts = 0.0
        self._dart_by_code: Dict[str, Dict[str, Any]] = {}
        self._veto_codes: Set[str] = set()
        self._vi_map: Dict[str, Dict[str, Any]] = {}
        self._surge_map: Dict[str, Dict[str, Any]] = {}

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="IntradayDiscoveryWorker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set() and not getattr(self.bot, "should_stop", False):
            try:
                now = datetime.now()
                if now.time() >= dtime(14, 25, 0):
                    break
                self.poll_once(now_dt=now, now_ts=time.time())
            except Exception as exc:
                logger.debug(f"장중 돌발재료 워커 루프 예외: {exc}")
            self._stop_event.wait(3.0)

    def _sync_stage1_and_stage3(self, now: datetime, ts: float) -> None:
        td = now.strftime("%Y%m%d")
        if (ts - self._last_stage1_veto_sync) >= 60.0:
            self._last_stage1_veto_sync = ts
            s1 = load_stage1_payload(target_date=td)
            vetoes = {normalize_code(k) for k in (s1.get("veto_codes") or {}).keys() if k}
            if vetoes:
                self._veto_codes.update(vetoes)
                with self.bot._cond_lock:
                    for vc in vetoes:
                        for src in (self.bot.condition_picks, self.bot.priority_picks):
                            if vc in src:
                                src[vc]["active"] = False
                                src[vc]["catalyst_tier"] = "BLOCKED"
                                src[vc]["is_emergency_block"] = True

        if dtime(9, 2, 30) <= now.time() <= dtime(9, 30, 0) and (ts - self._last_stage3_inject_ts) >= 20.0:
            self._last_stage3_inject_ts = ts
            inject_stage3_leaders_into_bot(self.bot, target_date=td)

    def _apply_vi_updates(self, vi_rows: List[Dict[str, Any]], ts: float) -> None:
        active_vi: Dict[str, Dict[str, Any]] = {}
        for v in vi_rows or []:
            cc = normalize_code(v.get("code", ""))
            if cc:
                active_vi[cc] = v
        self._vi_map = active_vi
        with self.bot._cond_lock:
            for pool in (self.bot.condition_picks, self.bot.priority_picks):
                for cc, ent in pool.items():
                    vi = active_vi.get(cc)
                    if vi:
                        cnt = int(vi.get("vimotn_cnt", 0) or 0)
                        ent["vi_count"] = cnt
                        # release_time == "" or future HHMMSS 체크 대신 직전 상태 전환 감지
                        rel_hhmm = str(vi.get("release_time") or "").strip()
                        ent["vi_status"] = "RELEASED" if rel_hhmm else "HALTED"
                        if rel_hhmm:
                            ent.setdefault("vi_release_ts", ts)

    def evaluate_candidate_catalyst(
        self,
        code: str,
        name: str = "",
        surge_info: Optional[Dict[str, Any]] = None,
        vi_info: Optional[Dict[str, Any]] = None,
        now_dt: Optional[datetime] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """단일 종목의 신선 뉴스/DART 공시 + 장중 수급 교차 판정으로 BREAKING_CATALYST 여부를 결정합니다."""
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())
        cc = normalize_code(code)
        nm = str(name or self.bot._name_cache.get(cc) or cc).strip()

        if cc in self._veto_codes:
            return {"code": cc, "tier": "BLOCKED", "is_emergency_block": True, "reason": "Stage1 DART VETO"}

        dart_rec = self._dart_by_code.get(cc) or {}
        if dart_rec.get("hard_veto"):
            self._veto_codes.add(cc)
            return {"code": cc, "tier": "BLOCKED", "is_emergency_block": True, "reason": str(dart_rec.get("veto_reason") or "DART VETO")}

        news_res = self.news_agent.fetch_news_score(cc, nm, max_age_minutes=30.0, now_dt=now)
        if news_res.get("is_emergency_block"):
            return {
                "code": cc,
                "tier": "BLOCKED",
                "news_score": int(news_res.get("score", 0)),
                "is_emergency_block": True,
                "reason": str(news_res.get("catalyst") or "긴급 악재 차단"),
            }

        news_score = int(news_res.get("score", 50) or 50)
        fresh_cnt = int(news_res.get("fresh_count", 0) or 0)
        dart_score = float(dart_rec.get("dart_score", 0.0) or 0.0)

        sdnin_rt = float((surge_info or self._surge_map.get(cc) or {}).get("sdnin_rt", 0.0) or 0.0)
        vi = vi_info or self._vi_map.get(cc)
        vi_cnt = int(vi.get("vimotn_cnt", 0) or 0) if vi else 0
        vi_ok = bool(vi is not None and vi_cnt <= 3)

        with self.bot._cond_lock:
            in_cnsr = bool((self.bot.condition_picks.get(cc) or {}).get("active"))

        has_fresh_catalyst = (news_score >= 70 and fresh_cnt > 0) or (dart_score >= 15.0)
        has_strong_flow = (sdnin_rt >= 200.0) or vi_ok or in_cnsr

        if has_fresh_catalyst and has_strong_flow:
            tier = "BREAKING_CATALYST"
        elif has_strong_flow:
            tier = "HOT_FLOW"
        else:
            tier = "BASE"

        return {
            "code": cc,
            "name": nm,
            "tier": tier,
            "news_score": news_score,
            "fresh_count": fresh_cnt,
            "dart_score": dart_score,
            "sdnin_rt": sdnin_rt,
            "vi_ok": vi_ok,
            "catalyst": str(news_res.get("catalyst") or ""),
            "is_emergency_block": False,
            "verified_at": ts,
        }

    def poll_once(self, now_dt: Optional[datetime] = None, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """단일 폴링 사이클 실행 (REST 휴지기 회피 + 비차단 큐 처리)."""
        now = now_dt or datetime.now()
        ts = float(now_ts if now_ts is not None else now.timestamp())
        self._sync_stage1_and_stage3(now, ts)

        if is_global_rest_quiet_window(now):
            return {"skipped": True, "reason": "REST_QUIET_WINDOW"}

        rc = getattr(getattr(self.bot, "api", None), "real_client", None)
        excluded_daily5 = self.bot.load_daily5_excluded_codes(now_dt=now)

        # 1) DART 장중 공시 스캔 (60초 주기)
        if (ts - self._last_dart_ts) >= self.dart_interval_sec:
            self._last_dart_ts = ts
            if getattr(self.bot, "_name_cache", None):
                self.dart_scanner.update_name_map({nm: cc for cc, nm in self.bot._name_cache.items() if nm})
            dart_res = self.dart_scanner.scan(target_date=now.strftime("%Y%m%d"))
            self._dart_by_code = dict(dart_res.get("by_code") or {})
            for vc in (dart_res.get("veto_codes") or {}).keys():
                self._veto_codes.add(normalize_code(vc))

        # 2) 상승 VI(ka10054) 및 3분 거래량 급증(ka10023) 폴링
        candidate_seeds: Dict[str, Dict[str, Any]] = {}
        if rc is not None:
            if hasattr(rc, "get_vi_triggered_stocks_ka10054") and (ts - self._last_10054_ts) >= self.ka10054_interval_sec:
                self._last_10054_ts = ts
                with self.bot._api_lock:
                    vi_rows = rc.get_vi_triggered_stocks_ka10054(
                        market_type="000", before_market_type="1", motion_direction="1", stock_exchange_type="3"
                    )
                self._apply_vi_updates(vi_rows, ts=ts)
                for v in vi_rows:
                    cc = normalize_code(v.get("code", ""))
                    if cc and int(v.get("vimotn_cnt", 0) or 0) <= 3:
                        candidate_seeds[cc] = {"name": v.get("name", cc), "price": v.get("motn_pric", 0.0), "src": "KA10054_VI"}

            if hasattr(rc, "get_sudden_volume_surge_ka10023") and (ts - self._last_10023_ts) >= self.ka10023_interval_sec:
                self._last_10023_ts = ts
                with self.bot._api_lock:
                    s_rows = rc.get_sudden_volume_surge_ka10023(
                        mrkt_tp="000", sort_tp="2", tm_tp="1", tm="3", trde_qty_tp="10", stk_cnd="20", pric_tp="8", stex_tp="3", limit=40
                    )
                self._surge_map = {r["code"]: r for r in s_rows}
                for r in s_rows:
                    cc = r["code"]
                    if 1.5 <= float(r.get("flu_rt", 0.0) or 0.0) <= 22.0 and float(r.get("sdnin_rt", 0.0) or 0.0) >= 150.0:
                        candidate_seeds.setdefault(cc, {"name": r.get("name", cc), "price": r.get("cur_prc", 0.0), "src": "KA10023_SURGE"})

        # 기존 활성 조건검색/priority_picks 후보도 신선 뉴스·악재 검사 대상에 포함
        with self.bot._cond_lock:
            for src in (self.bot.condition_picks, self.bot.priority_picks):
                for cc, ent in src.items():
                    if ent.get("active"):
                        candidate_seeds.setdefault(cc, {"name": ent.get("name", cc), "price": ent.get("price", 0.0), "src": ent.get("source_stage", "MORNING_CNSR")})

        promoted: List[str] = []
        blocked: List[str] = []
        for cc, meta in candidate_seeds.items():
            if cc in excluded_daily5 or cc in ("122630", "233740"):
                continue
            nm = str(meta.get("name") or cc)
            is_bad, _ = is_excluded_instrument(cc, nm)
            if is_bad:
                continue
            # 10시 이후 신규 편입 시 쿨다운 확인 (BREAKING_CATALYST 가능 여부 평가 후 반영)
            res = self.evaluate_candidate_catalyst(cc, name=nm, now_dt=now, now_ts=ts)
            if res.get("is_emergency_block") or res["tier"] == "BLOCKED":
                with self.bot._cond_lock:
                    for pool in (self.bot.condition_picks, self.bot.priority_picks):
                        if cc in pool:
                            pool[cc]["active"] = False
                            pool[cc]["catalyst_tier"] = "BLOCKED"
                            pool[cc]["is_emergency_block"] = True
                blocked.append(cc)
                continue

            if res["tier"] == "BREAKING_CATALYST":
                if self.bot._is_code_in_exit_or_evict_cooldown(cc, ts=ts, allow_breaking=True):
                    continue
                d5_score = 0.0
                d5_tier = "NONE"
                if hasattr(self.bot, "_get_daily_5line_eval") and hasattr(self.bot.api, "get_daily_candles"):
                    d5 = self.bot._get_daily_5line_eval(cc, current_price=float(meta.get("price") or 0.0) or None, now_dt=now)
                    d5_score = float(d5.get("score", 0.0) or 0.0)
                    d5_tier = str(d5.get("tier", "NONE") or "NONE")
                self.bot.seed_priority_picks([{
                    "code": cc,
                    "name": nm,
                    "price": float(meta.get("price") or 0.0),
                    "source_stage": str(meta.get("src") or "BREAKING_DISCOVERY"),
                    "catalyst_tier": "BREAKING_CATALYST",
                    "leader_score": float(res["news_score"]) + d5_score * 0.2,
                    "daily_5line_score": d5_score,
                    "daily_5line_tier": d5_tier,
                    "news_score": res["news_score"],
                    "evict_after": ts + 900.0,
                }], now_ts=ts)
                promoted.append(cc)

        return {"promoted": promoted, "blocked": blocked, "scanned": len(candidate_seeds)}
