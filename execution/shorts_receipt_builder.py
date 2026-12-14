"""
shorts_receipt_builder.py - 120틱 단타 봇 실거래·리플레이 영수증 및 쇼츠 5-Beat 스크립트·차트 빌더.

- 명시적 --receipt-json 입력(예: 카페24 DRY_RUN 리플레이 설계도) 또는
- 당일 execution/scalp_120t_state.json + logs/scalp_120t_{YYYYMMDD}.jsonl/.log + .tmp/tick_cache/{YYYYMMDD} 자동 집계 지원
- 출력: .tmp/trade_receipt_{YYYYMMDD}.json (+ --also-latest 시 .tmp/trade_receipt_today.json)
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

if sys.stdout is not None and getattr(sys.stdout, "encoding", None) != "utf-8":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr is not None and getattr(sys.stderr, "encoding", None) != "utf-8":
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

from execution.refresh_daily_universe import normalize_code

DEFAULT_STATE_PATH = os.path.join(PROJECT_ROOT, "execution", "scalp_120t_state.json")
DEFAULT_LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
DEFAULT_TICK_CACHE_DIR = os.path.join(PROJECT_ROOT, ".tmp", "tick_cache")
DEFAULT_TMP_DIR = os.path.join(PROJECT_ROOT, ".tmp")

_DIGIT_MAP = str.maketrans("0123456789", "영일이삼사오육칠팔구")
_SINO_SMALL = ["", "일", "이", "삼", "사", "오", "육", "칠", "팔", "구"]
_NATIVE_ONES = ["", "한", "두", "세", "네", "다섯", "여섯", "일곱", "여덟", "아홉"]
_NATIVE_TENS = ["", "열", "스물", "서른", "마흔", "쉰", "예순", "일흔", "여든", "아흔"]


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    abs_path = os.path.abspath(path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    os.replace(tmp_path, abs_path)


def _int_to_sino_korean(n: int) -> str:
    n = abs(int(n))
    if n == 0:
        return "영"
    parts: List[str] = []
    man, rem = divmod(n, 10000)
    if man > 0:
        if man == 1:
            parts.append("만")
        else:
            parts.append(_sub10000_sino(man) + "만")
    if rem > 0:
        parts.append(_sub10000_sino(rem))
    return " ".join(parts).strip()


def _sub10000_sino(n: int) -> str:
    res: List[str] = []
    units = [(1000, "천"), (100, "백"), (10, "십"), (1, "")]
    for div, u_name in units:
        d, n = divmod(n, div)
        if d > 0:
            if d == 1 and div > 1:
                res.append(u_name)
            else:
                res.append(_SINO_SMALL[d] + u_name)
    return "".join(res)


def _int_to_native_korean(n: int) -> str:
    n = int(n)
    if n <= 0 or n >= 100:
        return _int_to_sino_korean(n)
    tens, ones = divmod(n, 10)
    if n == 20:
        return "스무"
    return f"{_NATIVE_TENS[tens]}{_NATIVE_ONES[ones]}"


def normalize_ticker_tts(name: str) -> str:
    """'카페24' -> '카페 이십사', 'LIG아큐버' -> '엘아이지 아큐버' 등 TTS 발음 자연화."""
    s = str(name or "").strip()
    if s == "카페24":
        return "카페 이십사"
    acronym_map = {
        "POSCO": "포스코 ",
        "LIG": "엘아이지 ",
        "SK": "에스케이 ",
        "LG": "엘지 ",
        "HD": "에이치디 ",
        "DB": "디비 ",
        "GS": "지에스 ",
        "CJ": "씨제이 ",
        "KT": "케이티 ",
        "LS": "엘에스 ",
    }
    for k, v in acronym_map.items():
        if s.upper().startswith(k):
            s = v + s[len(k):].lstrip()
            break
    m = re.match(r"^(.*?)(\d+)$", s)
    if m and int(m.group(2)) < 1000:
        return f"{m.group(1)} {_int_to_sino_korean(int(m.group(2)))}".strip()
    return s


def normalize_time_tts(hhmmss: str) -> str:
    """'09:50:44' -> '아홉 시 오십 분 사십사 초', '10:08:18' -> '열 시 공팔 분 십팔 초'."""
    parts = [p for p in str(hhmmss or "").strip().split(":") if p]
    if len(parts) < 2:
        return str(hhmmss or "")
    hh = int(parts[0])
    mm_raw = parts[1]
    mm = int(mm_raw)
    hh_spoken = _int_to_native_korean(hh if hh <= 12 else hh - 12)
    mm_spoken = ("공" + _int_to_sino_korean(mm)) if (len(mm_raw) == 2 and mm_raw.startswith("0") and mm > 0) else _int_to_sino_korean(mm)
    if len(parts) >= 3:
        ss = int(parts[2])
        ss_spoken = _int_to_sino_korean(ss)
        return f"{hh_spoken} 시 {mm_spoken} 분 {ss_spoken} 초"
    return f"{hh_spoken} 시 {mm_spoken} 분"


def normalize_float_tts(val: float, decimals: int = 2) -> str:
    """1.58 -> '일점오팔', 9.12 -> '구점일이'."""
    formatted = f"{abs(float(val)):.{decimals}f}"
    int_p, frac_p = formatted.split(".")
    frac_spoken = frac_p.translate(_DIGIT_MAP)
    return f"{_int_to_sino_korean(int(int_p))}점{frac_spoken}"


def normalize_signal_time_tts(sig_time: str) -> str:
    """'오전 9시 50분' -> '오전 아홉 시 오십 분'."""
    s = str(sig_time or "").strip()
    m = re.match(r"^(오전|오후)?\s*(\d+)\s*시\s*(\d+)\s*분$", s)
    if not m:
        return s
    ampm = (m.group(1) + " ") if m.group(1) else ""
    hh = int(m.group(2))
    mm = int(m.group(3))
    hh_spoken = _int_to_native_korean(hh if hh <= 12 else hh - 12)
    mm_spoken = _int_to_sino_korean(mm) if mm > 0 else ""
    return f"{ampm}{hh_spoken} 시 {mm_spoken} 분".strip()


def normalize_pct_label_tts(label: str) -> str:
    """'0.255%' -> '영점이오오 퍼센트', '1초 루프' -> '일 초 루프'."""
    s = str(label or "").strip()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*%$", s)
    if m:
        num_str = m.group(1)
        if "." in num_str:
            ip, fp = num_str.split(".", 1)
            return f"{_int_to_sino_korean(int(ip))}점{fp.translate(_DIGIT_MAP)} 퍼센트"
        return f"{_int_to_sino_korean(int(num_str))} 퍼센트"
    s = re.sub(r"(\d+)\s*초", lambda g: f"{_int_to_sino_korean(int(g.group(1)))} 초", s)
    return s


def _format_hold_duration(start_str: str, end_str: str) -> str:
    try:
        t0 = datetime.strptime(start_str[:19], "%Y-%m-%dT%H:%M:%S")
        t1 = datetime.strptime(end_str[:19], "%Y-%m-%dT%H:%M:%S")
        sec = max(0, int((t1 - t0).total_seconds()))
        m, s = divmod(sec, 60)
        return f"{m}분 {s:02d}초"
    except Exception:
        return "0분 00초"


def _parse_hhmmss_from_iso(raw: str) -> str:
    s = str(raw or "")
    if "T" in s:
        return s.split("T", 1)[1][:8]
    if " " in s:
        return s.split(" ", 1)[1][:8]
    return s[:8]


def _extract_funnel_from_log(log_path: str) -> Dict[str, Any]:
    funnel = {
        "universe_count": 2000,
        "candidate_count": 0,
        "condition_insert_events": 0,
        "liquidity_blocks": 0,
        "market_index_blocks": 0,
        "overheat_blocks": 0,
        "t120_overheat_blocks": 0,
        "filter_rejects": 0,
        "evictions": 0,
        "candidate_codes": [],
    }
    if not os.path.exists(log_path):
        return funnel
    seen_codes: List[str] = []
    seen_set = set()
    with open(log_path, "r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if "조건검색 편입" in line:
                funnel["condition_insert_events"] += 1
                m = re.search(r"\(([0-9A-Z]{6})\)", line)
                if m and m.group(1) not in seen_set:
                    seen_set.add(m.group(1))
                    seen_codes.append(m.group(1))
            elif "유동성·호가 가드 제외" in line:
                funnel["liquidity_blocks"] += 1
            elif "MARKET_INDEX_BLOCK" in line:
                funnel["market_index_blocks"] += 1
            elif "120T_OVERHEAT_BLOCK" in line:
                funnel["t120_overheat_blocks"] += 1
            elif "OVERHEAT_BLOCK" in line:
                funnel["overheat_blocks"] += 1
            elif "[필터" in line and "미달" in line:
                funnel["filter_rejects"] += 1
            elif "유동성 고갈 퇴출" in line:
                funnel["evictions"] += 1
    funnel["candidate_codes"] = seen_codes
    funnel["candidate_count"] = len(seen_codes)
    return funnel


def _load_tick_cache_chart(
    tick_cache_dir: str,
    target_date: str,
    code: str,
    buy_time: Optional[str] = None,
    sell_time: Optional[str] = None,
) -> Dict[str, Any]:
    """
    .tmp/tick_cache/{YYYYMMDD}/{code}_120t.jsonl에서 실제 120틱 봉 및 0B 통계를 스트리밍 로드.
    """
    cc = normalize_code(code)
    day_dir = os.path.join(tick_cache_dir, target_date)
    file_path = os.path.join(day_dir, f"{cc}_120t.jsonl")
    if not os.path.exists(file_path):
        return {"code": cc, "bars": [], "total_0b_ticks": 0, "max_gangdo": 0.0}

    all_bars: List[Dict[str, Any]] = []
    raw_0b_for_synth: List[Dict[str, Any]] = []
    total_0b = 0
    total_0d = 0
    max_gangdo = 0.0

    with open(file_path, "r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            rt = rec.get("record_type") or rec.get("type")
            ra = str(rec.get("recorded_at") or "")
            hhmmss = ra[11:19] if len(ra) >= 19 else str(rec.get("time") or "")[:8]
            if rt == "120t_bar":
                c = float(rec.get("close", 0.0) or 0.0)
                if c > 0:
                    all_bars.append({
                        "time": hhmmss,
                        "open": float(rec.get("open", c) or c),
                        "high": float(rec.get("high", c) or c),
                        "low": float(rec.get("low", c) or c),
                        "close": c,
                        "volume": float(rec.get("volume", 0) or 0),
                    })
            elif rt == "0B":
                total_0b += 1
                gd = abs(float(rec.get("gangdo", 0.0) or 0.0))
                if gd > max_gangdo:
                    max_gangdo = gd
                if len(all_bars) < 10:
                    px = abs(float(rec.get("price", 0.0) or 0.0))
                    qty = abs(float(rec.get("qty", 0.0) or 0.0))
                    if px > 0:
                        raw_0b_for_synth.append({"time": hhmmss, "price": px, "qty": qty})
            elif rt == "0D":
                total_0d += 1

    # 120t_bar 부족 시 0B 120개 단위 OHLCV 합성 폴백
    if len(all_bars) < 10 and raw_0b_for_synth:
        synth: List[Dict[str, Any]] = []
        for idx in range(0, len(raw_0b_for_synth), 120):
            chunk = raw_0b_for_synth[idx : idx + 120]
            if len(chunk) < 20 and idx > 0:
                break
            pxs = [x["price"] for x in chunk]
            synth.append({
                "time": chunk[-1]["time"],
                "open": pxs[0],
                "high": max(pxs),
                "low": min(pxs),
                "close": pxs[-1],
                "volume": sum(x["qty"] for x in chunk),
            })
        if synth:
            all_bars = synth

    if not all_bars:
        return {"code": cc, "bars": [], "total_0b_ticks": total_0b, "total_0d": total_0d, "max_gangdo": round(max_gangdo, 2)}

    df = pd.DataFrame(all_bars)
    df["sma10"] = df["close"].rolling(10).mean()
    df["sma60"] = df["close"].rolling(60).mean()

    # 매수/매도 타임스탬프 주변 창 슬라이싱 (매수 전 ~6봉부터 매도 후 ~6봉)
    if buy_time and sell_time:
        # 여유 문맥 포함하여 09:44~10:12 수준 또는 [buy - 8 bars : sell + 8 bars]
        b_idx = None
        s_idx = None
        for i, tm in enumerate(df["time"]):
            if b_idx is None and tm >= buy_time:
                b_idx = i
            if tm <= sell_time:
                s_idx = i
        if b_idx is not None and s_idx is not None and s_idx >= b_idx:
            start_i = max(0, b_idx - 10)
            end_i = min(len(df), s_idx + 12)
        else:
            start_i = max(0, len(df) - 96)
            end_i = len(df)
    else:
        start_i = max(0, len(df) - 80)
        end_i = len(df)

    sub = df.iloc[start_i:end_i].reset_index(drop=True)
    bars_out: List[Dict[str, Any]] = []
    for row in sub.to_dict(orient="records"):
        bars_out.append({
            "time": str(row["time"]),
            "open": round(float(row["open"]), 1),
            "high": round(float(row["high"]), 1),
            "low": round(float(row["low"]), 1),
            "close": round(float(row["close"]), 1),
            "volume": float(row.get("volume", 0.0) or 0.0),
            "sma10": round(float(row["sma10"]), 2) if pd.notna(row["sma10"]) else None,
            "sma60": round(float(row["sma60"]), 2) if pd.notna(row["sma60"]) else None,
        })

    entry_bar_idx = None
    exit_bar_idx = None
    if buy_time and bars_out:
        for i, b in enumerate(bars_out):
            if b["time"] >= buy_time:
                entry_bar_idx = i
                break
        if entry_bar_idx is None:
            entry_bar_idx = min(8, len(bars_out) - 1)
    if sell_time and bars_out:
        for i, b in enumerate(bars_out):
            if b["time"] <= sell_time:
                exit_bar_idx = i
        if exit_bar_idx is None:
            exit_bar_idx = len(bars_out) - 1

    peak_bar_idx = None
    peak_price = 0.0
    if bars_out:
        s_range = range(entry_bar_idx or 0, (exit_bar_idx + 1) if exit_bar_idx is not None else len(bars_out))
        best_i = max(s_range, key=lambda idx: bars_out[idx]["high"]) if s_range else 0
        peak_bar_idx = int(best_i)
        peak_price = float(bars_out[best_i]["high"])

    return {
        "code": cc,
        "bars": bars_out,
        "entry_bar_idx": entry_bar_idx,
        "exit_bar_idx": exit_bar_idx,
        "peak_bar_idx": peak_bar_idx,
        "peak_price": peak_price,
        "total_0b_ticks": total_0b,
        "total_0d": total_0d,
        "max_gangdo": round(max_gangdo, 2),
    }


def _build_replay_showcase_beats(payload: Dict[str, Any]) -> Dict[str, Any]:
    """사용자 설계도 기준 45초(5-Beat) 내레이션 · 자막 · 메타데이터 구성."""
    tr = payload["trade_receipt"]
    fn = payload["funnel"]
    pt = payload["patch"]

    nm = str(tr["ticker_name"])
    cc = str(tr["ticker_code"])
    nm_tts = normalize_ticker_tts(nm)

    u_cnt = int(fn.get("universe_count", 2000))
    c_cnt = int(fn.get("candidate_count", 17))
    rvp_pct = int(round(float(fn.get("rvp_pct", 158))))
    rvp_mult = round(rvp_pct / 100.0, 2)
    acc3_cnt = int(fn.get("acc3_count", 35))
    sig_time = str(fn.get("signal_time") or "오전 9시 50분")
    sig_time_tts = normalize_signal_time_tts(sig_time)
    sig_time_short = re.sub(r"^(오전|오후)\s*", "", sig_time)

    buy_time = str(tr["buy_time"])
    sell_time = str(tr["sell_time"])
    buy_px = int(round(float(tr["buy_price"])))
    sell_px = int(round(float(tr["sell_price"])))
    ret_pct = float(tr["return_pct"])
    hold_dur = str(tr["hold_duration"])
    hold_min = int(hold_dur.split("분")[0]) if "분" in hold_dur else 17
    sell_reason = str(tr.get("sell_reason") or "SMA10_60_DC")

    ret_sign = "+" if ret_pct >= 0 else ""
    ret_spoken = ("플러스 " if ret_pct >= 0 else "마이너스 ") + normalize_float_tts(ret_pct, 2) + " 퍼센트"
    u_spoken = _int_to_sino_korean(u_cnt)
    c_spoken = _int_to_native_korean(c_cnt)
    acc_spoken = _int_to_native_korean(acc3_cnt)

    beats = [
        {
            "id": "B1",
            "name": "후킹",
            "target_start": 0.0,
            "target_end": 4.0,
            "target_budget": 3.78,
            "gap_after": 0.22,
            "tts_text": (
                f"제 파이썬 봇은, 하루 {u_spoken} 개 종목 중, 딱 한 개만 고릅니다. "
                f"오늘 시스템이 일 순위로 찍은 종목은, {nm_tts}, 였습니다."
            ),
            "clauses": [
                {"display": f"제 파이썬 봇은 하루\n{u_cnt:,}개 종목 중", "highlight": f"{u_cnt:,}개", "tts_words": 7},
                {"display": "딱 1개만 고릅니다", "highlight": "딱 1개", "tts_words": 3},
                {"display": "오늘 시스템이 1순위로\n찍은 종목은", "highlight": "1순위", "tts_words": 6},
                {"display": f"{nm}였습니다", "highlight": nm, "tts_words": 2, "event": "TICKER_REVEAL"},
            ],
            "screen_labels": {
                "headline": f"{u_cnt:,}개 중 단 1개",
                "subline": f"오늘의 1픽: {nm}",
            },
        },
        {
            "id": "B2",
            "name": "선정·근거",
            "target_start": 4.0,
            "target_end": 15.0,
            "target_budget": 10.78,
            "gap_after": 0.22,
            "tts_text": (
                f"조건검색식으로 {c_spoken} 개 후보를 추린 뒤, {sig_time_tts}, "
                f"일 분 거래대금이 {normalize_float_tts(rvp_mult, 2)} 배 터지고, "
                f"삼 초 만에 매수 {acc_spoken} 건이 몰린 {nm_tts}, 를 선택했습니다."
            ),
            "clauses": [
                {"display": f"조건검색식으로\n{c_cnt}개 후보를 추린 뒤", "highlight": f"{c_cnt}개 후보", "tts_words": 5},
                {"display": sig_time, "highlight": sig_time_short, "tts_words": 4},
                {"display": f"1분 거래대금이\n{rvp_mult:.2f}배 터지고", "highlight": f"{rvp_mult:.2f}배", "tts_words": 5, "event": "VOLUME_SPIKE"},
                {"display": f"3초 만에 매수 {acc3_cnt}건이 몰린", "highlight": f"매수 {acc3_cnt}건", "tts_words": 6, "event": "ORDERFLOW_SURGE"},
                {"display": f"{nm}를 선택했습니다", "highlight": nm, "tts_words": 3},
            ],
            "screen_labels": {
                "headline": "3단계 깔때기 그래픽",
                "subline": f"{c_cnt}종목 → 거래대금 {rvp_pct}% · 3초 {acc3_cnt}건",
            },
        },
        {
            "id": "B3",
            "name": "초 단위 매매 영수증",
            "target_start": 15.0,
            "target_end": 28.0,
            "target_budget": 12.78,
            "gap_after": 0.22,
            "tts_text": (
                f"십 초 지연 버그를 고쳐 일 초 단위로 다시 돌려보니, "
                f"{normalize_time_tts(buy_time)}, {_int_to_sino_korean(buy_px)} 원에 매수해서, "
                f"{normalize_time_tts(sell_time)}, {_int_to_sino_korean(sell_px)} 원에 매도, "
                f"딱 {_int_to_sino_korean(hold_min)} 분 만에 {ret_spoken} 수익이 찍혔습니다."
            ),
            "clauses": [
                {"display": "10초 지연 버그를 고쳐\n1초 단위로 다시 돌려보니", "highlight": "1초 단위", "tts_words": 8},
                {"display": f"{buy_time}\n{buy_px:,}원에 매수해서", "highlight": f"{buy_px:,}원 매수", "tts_words": 8, "event": "BUY_FILL"},
                {"display": f"{sell_time}\n{sell_px:,}원에 매도", "highlight": f"{sell_px:,}원 매도", "tts_words": 8, "event": "SELL_FILL"},
                {"display": f"딱 {hold_min}분 만에\n{ret_sign}{ret_pct:.2f}% 수익이 찍혔습니다", "highlight": f"{ret_sign}{ret_pct:.2f}%", "tts_words": 8, "event": "RECEIPT_STAMP"},
            ],
            "screen_labels": {
                "headline": "차트 매수·매도 화살표 + 영수증 팝업",
                "buy_line": f"매수 {buy_time} ({buy_px:,}원)",
                "sell_line": f"매도 {sell_time} ({sell_px:,}원)",
                "result_line": f"{ret_sign}{ret_pct:.2f}% ({hold_dur})",
            },
        },
        {
            "id": "B4",
            "name": "오늘 패치",
            "target_start": 28.0,
            "target_end": 38.0,
            "target_budget": 9.78,
            "gap_after": 0.22,
            "tts_text": (
                "실제 장에서는 호가 제한과 십 초 지연으로 놓쳤지만, "
                "방금 두 가지 원인을 전부 패치했습니다."
            ),
            "clauses": [
                {"display": "실제 장에서는 호가 제한과\n10초 지연으로 놓쳤지만", "highlight": "호가 제한", "tts_words": 7, "event": "MISSED_SHAKE"},
                {"display": "방금 두 가지 원인을\n전부 패치했습니다", "highlight": "전부 패치", "tts_words": 5, "event": "PATCH_LOCK"},
            ],
            "screen_labels": {
                "headline": f"{int(pt.get('actual_krw', 0)):,}원 → {ret_sign}{pt.get('replay_pct', ret_pct):.2f}% 비교",
                "patch_line": f"호가 {pt.get('tick_pct_limit', '0.255%')} · {pt.get('loop_label', '1초 루프')} 패치 완료",
            },
        },
        {
            "id": "B5",
            "name": "구독 CTA",
            "target_start": 38.0,
            "target_end": 45.0,
            "target_budget": 6.65,
            "gap_after": 0.35,
            "tts_text": (
                "내일 아침 아홉 시, 패치된 자동매매 시스템이 남긴 진짜 첫 매매 영수증. "
                "내일 오후 네 시에 바로 공개합니다."
            ),
            "clauses": [
                {"display": "내일 아침 9시\n패치된 시스템이 남긴 첫 매매 영수증", "highlight": "첫 매매 영수증", "tts_words": 9},
                {"display": "내일 오후 4시에\n바로 공개합니다", "highlight": "내일 오후 4시", "tts_words": 5, "event": "CTA_DROP"},
            ],
            "screen_labels": {
                "headline": "내일 오후 4시 실전 영수증 공개",
                "cta": "구독하고 확인하기",
            },
        },
    ]

    title = f"{u_cnt:,}개 중 봇 1픽 {nm}, {pt.get('loop_label', '1초 루프')} 리플레이 {ret_sign}{ret_pct:.2f}% #Shorts"
    if len(title) > 95:
        title = title[:87].rstrip() + " #Shorts"

    description = (
        f"오늘 파이썬 자동매매 봇이 코스피·코스닥 {u_cnt:,}여 개 종목 중 조건검색({c_cnt}종목)과 "
        f"실시간 수급 필터(1분 거래대금 {rvp_mult:.2f}배·3초 매수 {acc3_cnt}건)를 거쳐 1순위로 포착한 "
        f"'{nm}({cc})' 복기 영상입니다.\n\n"
        f"[오늘의 매매 복기 요약]\n"
        f"• 포착 종목: {nm} ({cc})\n"
        f"• 실전 미체결 원인: 호가 제한({pt.get('tick_pct_limit', '0.255%')}) + 10초 루프 지연 버그\n"
        f"• 패치 내역: {pt.get('loop_label', '1초 루프')} 전환 및 호가 제한 조건 패치 완료\n"
        f"• 패치 후 {tr.get('mode', 'DRY_RUN')} 리플레이: {buy_time} 매수({buy_px:,}원) → "
        f"{sell_time} 매도({sell_px:,}원) | {ret_sign}{ret_pct:.2f}% ({hold_dur} / 청산사유: {sell_reason})\n\n"
        f"⚠️ 투명성 고지 ({tr.get('mode', 'DRY_RUN')} / 백테스트 안내)\n"
        f"영상 속 {ret_sign}{ret_pct:.2f}% 매매 영수증은 실제 계좌 체결 수익이 아니며, 당일 버그 패치 후 "
        f"1초 단위 시뮬레이션({tr.get('mode', 'DRY_RUN')}) 모드로 재검증한 결과입니다. 실제 장에서는 슬리피지·"
        f"수수료·호가 잔량에 따라 결과가 달라질 수 있습니다. 본 영상은 개발 기록 공유 목적이며 투자 권유가 아닙니다.\n\n"
        f"내일 오전 9시, 패치된 봇의 실전 첫 가동 결과는 내일 오후 4시에 바로 공개합니다.\n\n"
        f"#파이썬자동매매 #주식자동매매봇 #알고리즘트레이딩 #{nm} #퀀트투자 #파이썬주식 #백테스트 #Shorts"
    )
    tags = [
        "파이썬자동매매", "주식자동매매", "알고리즘트레이딩", "주식봇",
        "파이썬주식봇", nm, cc, "퀀트", "단타봇", "백테스트",
        str(tr.get("mode", "DRY_RUN")), "자동매매개발일지", "키움API", "Shorts",
    ]
    pinned_comment = (
        f"📌 [투명 공개] 오늘 {ret_sign}{ret_pct:.2f}% 영수증은 실거래가 아닌 "
        f"'패치 후 {tr.get('mode', 'DRY_RUN')}(1초 루프)' 재시뮬레이션 결과입니다.\n"
        f"• 실제 장에서는 10초 지연 + 호가 {pt.get('tick_pct_limit', '0.255%')} 제한 때문에 매수가 안 나가서 수익 0원이었습니다.\n"
        f"• 청산 조건: {sell_reason} ({buy_time} {buy_px:,}원 → {sell_time} {sell_px:,}원, {hold_dur})\n\n"
        f"내일 아침 9시 패치된 봇의 첫 매매 결과도 오후 4시에 그대로 공개하겠습니다!"
    )

    return {
        "beats": beats,
        "youtube": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": "28",
            "defaultLanguage": "ko",
            "pinned_comment": pinned_comment,
        },
    }


def _build_daily_auto_beats(payload: Dict[str, Any]) -> Dict[str, Any]:
    """실제 일일 매매 결과(실전/DRY-RUN 체결 또는 무거래 방어장)용 5-Beat 스크립트 생성."""
    tr = payload["trade_receipt"]
    fn = payload["funnel"]
    pt = payload["patch"]
    scenario = payload.get("scenario", "DAILY_TRADE")

    if scenario == "DEFENSIVE_NO_TRADE":
        nm = str(tr["ticker_name"])
        cc = str(tr["ticker_code"])
        nm_tts = normalize_ticker_tts(nm)
        c_cnt = int(fn.get("candidate_count", 0))
        idx_blk = int(fn.get("market_index_blocks", 0))
        liq_blk = int(fn.get("liquidity_blocks", 0))
        oh_blk = int(fn.get("overheat_blocks", 0))
        beats = [
            {
                "id": "B1", "name": "후킹", "target_budget": 3.78, "gap_after": 0.22,
                "tts_text": "오늘 파이썬 단타 봇은 단 한 주도 사지 않았습니다. 하락장에서 수익 0원이 최고 수익이었기 때문입니다.",
                "clauses": [
                    {"display": "오늘 파이썬 봇\n실전 매수 0건", "highlight": "매수 0건"},
                    {"display": "하락장에선 안 사는 게\n최고의 수익입니다", "highlight": "최고의 수익"},
                ],
                "screen_labels": {"headline": "오늘의 봇 결산: 0건 방어", "subline": f"모니터링 대표: {nm}"},
            },
            {
                "id": "B2", "name": "깔때기 방어", "target_budget": 10.78, "gap_after": 0.22,
                "tts_text": (
                    f"장중 조건검색 {_int_to_sino_korean(c_cnt)} 종목이 포착됐지만, "
                    f"지수 방어 {_int_to_sino_korean(idx_blk)} 회, 호가 제한 {_int_to_sino_korean(liq_blk)} 회, "
                    f"과열 차단 {_int_to_sino_korean(oh_blk)} 회가 작동해 무리한 추격을 전부 막아냈습니다."
                ),
                "clauses": [
                    {"display": f"조건검색 {c_cnt}종목 포착", "highlight": f"{c_cnt}종목"},
                    {"display": f"지수방어 {idx_blk}회 · 호가 {liq_blk}회", "highlight": f"지수방어 {idx_blk}회", "event": "VOLUME_SPIKE"},
                    {"display": f"과열 차단 {oh_blk}회 작동", "highlight": f"과열 차단 {oh_blk}회", "event": "ORDERFLOW_SURGE"},
                ],
                "screen_labels": {"headline": "3중 방어 필터 작동", "subline": f"{c_cnt}종목 → 추격 차단 완료"},
            },
            {
                "id": "B3", "name": "차트 복기", "target_budget": 12.78, "gap_after": 0.22,
                "tts_text": f"실제 거래량이 가장 많이 몰린 {nm_tts} 차트에서도, 시스템은 원칙 미충족으로 진입을 보류하며 손실 영 원을 지켜냈습니다.",
                "clauses": [
                    {"display": f"최대 수급 {nm} 차트\n원칙 미충족 보류", "highlight": nm, "event": "BUY_FILL"},
                    {"display": "손실 0원 완벽 방어", "highlight": "손실 0원", "event": "RECEIPT_STAMP"},
                ],
                "screen_labels": {"headline": f"{nm} 120틱 관망 복기", "buy_line": "진입 보류", "sell_line": "손실 0원", "result_line": "0.00% (방어 성공)"},
            },
            {
                "id": "B4", "name": "점검 완료", "target_budget": 9.78, "gap_after": 0.22,
                "tts_text": (
                    f"계좌 손실 영 원 방어 완료. 내일 시장 반등 시 즉시 반응할 수 있도록 "
                    f"{normalize_pct_label_tts(pt.get('tick_pct_limit', '0.255%'))} 호가와 "
                    f"{normalize_pct_label_tts(pt.get('loop_label', '1초 루프'))} 점검까지 마쳤습니다."
                ),
                "clauses": [
                    {"display": "계좌 손실 0원 방어 완료", "highlight": "손실 0원"},
                    {"display": f"호가 {pt.get('tick_pct_limit', '0.255%')} · {pt.get('loop_label', '1초 루프')} 대기", "highlight": "1초 루프", "event": "PATCH_LOCK"},
                ],
                "screen_labels": {"headline": "실계좌 방어 0원", "patch_line": f"호가 {pt.get('tick_pct_limit', '0.255%')} · {pt.get('loop_label', '1초 루프')} 가동 대기"},
            },
            {
                "id": "B5", "name": "CTA", "target_budget": 6.65, "gap_after": 0.35,
                "tts_text": "내일 아침 아홉 시, 진짜 수급이 붙을 때 터지는 첫 매매 영수증. 내일 오후 네 시에 바로 공개합니다.",
                "clauses": [
                    {"display": "내일 아침 9시\n첫 매매 영수증", "highlight": "첫 매매 영수증"},
                    {"display": "내일 오후 4시 공개", "highlight": "내일 오후 4시", "event": "CTA_DROP"},
                ],
                "screen_labels": {"headline": "내일 오후 4시 영수증 공개", "cta": "구독하고 확인하기"},
            },
        ]
        return {
            "beats": beats,
            "youtube": {
                "title": f"하락장에 매매 0번한 파이썬 봇, {nm} 관망 후 손실 0원 방어 #Shorts",
                "description": (
                    f"당일({payload['date']}) 조건검색 {c_cnt}종목 중 지수방어 {idx_blk}회·호가 {liq_blk}회·과열 {oh_blk}회 필터가 "
                    f"무리한 진입을 막고 0원 방어에 성공한 기록입니다. ({tr.get('mode', 'DRY_RUN')} 모드)\n\n"
                    f"※ 본 영상은 개발 기록 공유 목적이며 투자 권유가 아닙니다.\n"
                    f"#파이썬자동매매 #주식자동매매봇 #{nm} #리스크관리 #Shorts"
                ),
                "tags": ["파이썬자동매매", "주식봇", "리스크관리", nm, cc, "Shorts"],
                "categoryId": "28",
                "defaultLanguage": "ko",
                "pinned_comment": f"오늘({payload['date']})은 원칙 미충족으로 매매 0건(손실 0원) 방어했습니다.",
            },
        }

    # 실체결 / DRY_RUN 체결 일반 템플릿
    res = _build_replay_showcase_beats(payload)
    tr = payload["trade_receipt"]
    fn = payload["funnel"]
    pt = payload["patch"]
    nm = str(tr["ticker_name"])
    cc = str(tr["ticker_code"])
    mode = str(tr.get("mode", "DRY_RUN"))
    buy_time = str(tr["buy_time"])
    sell_time = str(tr["sell_time"])
    buy_px = int(round(float(tr["buy_price"])))
    sell_px = int(round(float(tr["sell_price"])))
    ret_pct = float(tr["return_pct"])
    ret_sign = "+" if ret_pct >= 0 else ""
    hold_dur = str(tr["hold_duration"])
    hold_min = int(hold_dur.split("분")[0]) if "분" in hold_dur else 0
    sell_reason = str(tr.get("sell_reason") or "SMA10_60_DC")
    ret_spoken = ("플러스 " if ret_pct >= 0 else "마이너스 ") + normalize_float_tts(ret_pct, 2) + " 퍼센트"

    for b in res["beats"]:
        if b["id"] == "B3":
            b["tts_text"] = (
                f"일 초 루프 기준 실전 타임라인입니다. {normalize_time_tts(buy_time)}, "
                f"{_int_to_sino_korean(buy_px)} 원에 매수해서, "
                f"{normalize_time_tts(sell_time)}, {_int_to_sino_korean(sell_px)} 원에 매도, "
                f"딱 {_int_to_sino_korean(max(1, hold_min))} 분 만에 {ret_spoken} 수익이 찍혔습니다."
            )
            b["clauses"][0] = {"display": "1초 루프 기준\n자동매매 타임라인", "highlight": "1초 루프"}
        elif b["id"] == "B4":
            b["name"] = "체결 결산"
            b["tts_text"] = (
                f"{normalize_pct_label_tts(pt.get('tick_pct_limit', '0.255%'))} 호가 제한과 "
                f"{normalize_pct_label_tts(pt.get('loop_label', '1초 루프'))} 검증까지 흔들림 없이 완료했습니다."
            )
            b["clauses"] = [
                {"display": f"{mode} 체결 결산\n{ret_sign}{ret_pct:.2f}% 확정", "highlight": f"{ret_sign}{ret_pct:.2f}%", "event": "MISSED_SHAKE"},
                {"display": f"호가 {pt.get('tick_pct_limit', '0.255%')} · {pt.get('loop_label', '1초 루프')} 정상 가동", "highlight": pt.get("loop_label", "1초 루프"), "event": "PATCH_LOCK"},
            ]
            b["screen_labels"] = {
                "headline": f"{mode} 실전 결산 {ret_sign}{ret_pct:.2f}%",
                "before_value": f"청산 {sell_reason}",
                "after_value": f"{ret_sign}{ret_pct:.2f}%",
                "patch_line": f"호가 {pt.get('tick_pct_limit', '0.255%')} · {pt.get('loop_label', '1초 루프')} 가동",
            }
    res["youtube"]["title"] = f"2,000개 중 봇 1픽 {nm}, {hold_dur} 만에 {ret_sign}{ret_pct:.2f}% 매매 영수증 #Shorts"
    if len(res["youtube"]["title"]) > 95:
        res["youtube"]["title"] = res["youtube"]["title"][:87].rstrip() + " #Shorts"
    return res


def _pair_trades_from_jsonl(jsonl_path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(jsonl_path):
        return []
    open_buys: Dict[str, Dict[str, Any]] = {}
    closed: List[Dict[str, Any]] = []
    with open(jsonl_path, "r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            etype = str(ev.get("event") or "").upper()
            cc = normalize_code(ev.get("code", ""))
            if not cc:
                continue
            if etype == "BUY":
                open_buys[cc] = ev
            elif etype in ("SELL", "SELL_PARTIAL"):
                b = open_buys.get(cc)
                buy_iso = str(b.get("time") or "") if b else ""
                sell_iso = str(ev.get("time") or "")
                buy_px = float(ev.get("entry_price") or (b.get("price") if b else 0.0) or 0.0)
                sell_px = float(ev.get("price") or 0.0)
                ret_pct = float(ev.get("ret_pct") or (((sell_px - buy_px) / buy_px * 100.0) if buy_px > 0 else 0.0))
                closed.append({
                    "mode": "DRY_RUN" if bool(ev.get("dry_run", True)) else "LIVE",
                    "ticker_name": str(ev.get("name") or (b.get("name") if b else cc) or cc),
                    "ticker_code": cc,
                    "buy_time": _parse_hhmmss_from_iso(buy_iso) or "09:05:00",
                    "sell_time": _parse_hhmmss_from_iso(sell_iso) or "09:30:00",
                    "buy_price": int(round(buy_px)),
                    "sell_price": int(round(sell_px)),
                    "hold_duration": _format_hold_duration(buy_iso, sell_iso),
                    "return_pct": round(ret_pct, 2),
                    "realized_won": float(ev.get("realized_won", 0.0) or 0.0),
                    "sell_reason": str(ev.get("exit_type") or ev.get("reason") or "SMA10_60_DC"),
                    "qty": int(ev.get("qty", 0) or 0),
                })
                if etype == "SELL":
                    open_buys.pop(cc, None)
    return closed


def _next_krx_date_label(as_of_date: str) -> str:
    from datetime import timedelta
    td = (as_of_date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
    try:
        dt = datetime.strptime(td, "%Y%m%d") + timedelta(days=1)
        while dt.weekday() >= 5:
            dt += timedelta(days=1)
        return f"{dt.month}/{dt.day}"
    except Exception:
        return "익일"


def _load_daily_chart_for_surge(
    code: str,
    as_of_date: str,
    fallback_close: float = 0.0,
    fallback_gijun: float = 0.0,
    api: Any = None,
) -> Dict[str, Any]:
    """일봉 60봉(종가·5일선·기준선·돌파/종가 마커)을 차트 렌더 포맷으로 변환합니다."""
    cc = normalize_code(code)
    df = pd.DataFrame()
    for p, reader in (
        (os.path.join(DEFAULT_TMP_DIR, "backtest_5m_100_cache", f"{cc}_1d.pkl"), pd.read_pickle),
        (os.path.join(DEFAULT_TMP_DIR, "backtest_100_cache", f"{cc}_daily.csv"), lambda path: pd.read_csv(path, dtype={"date": str})),
    ):
        if os.path.exists(p):
            try:
                cand = reader(p)
                if isinstance(cand, pd.DataFrame) and not cand.empty and "date" in cand.columns:
                    max_d = str(cand["date"].astype(str).str.replace("-", "", regex=False).str[:8].max())
                    if max_d >= as_of_date:
                        df = cand
                        break
            except Exception:
                pass

    if df.empty and api is not False:
        try:
            real_api = api
            if real_api is None:
                import importlib.util
                real_dir = os.path.join(PROJECT_ROOT, "real trading")
                mv_dir = os.path.join(PROJECT_ROOT, "MovingAveragelineTraid", "execution")
                for p in (PROJECT_ROOT, CURRENT_DIR, mv_dir, real_dir):
                    if os.path.exists(p) and p not in sys.path:
                        sys.path.insert(0, p)
                cfg_p = os.path.join(real_dir, "config.py")
                if os.path.exists(cfg_p) and "config" not in sys.modules:
                    sp = importlib.util.spec_from_file_location("config", cfg_p)
                    md = importlib.util.module_from_spec(sp)
                    sys.modules["config"] = md
                    sp.loader.exec_module(md)
                from real_api_adapter import RealAPIAdapter
                real_api = RealAPIAdapter()
            if real_api is not None and hasattr(real_api, "get_daily_candles"):
                df = real_api.get_daily_candles(cc)
        except Exception:
            df = pd.DataFrame()

    if df is not None and not df.empty and len(df) >= 25:
        from execution.indicators import calculate_theme_gijun_line
        d = df.copy()
        d.columns = [str(c).lower() for c in d.columns]
        if "date" in d.columns:
            d["date"] = d["date"].astype(str).str.replace("-", "", regex=False).str.replace("/", "", regex=False).str[:8]
            d = d[d["date"] <= as_of_date].sort_values("date").drop_duplicates("date").reset_index(drop=True)
        for col in ("open", "high", "low", "close", "volume"):
            if col in d.columns:
                d[col] = pd.to_numeric(d[col], errors="coerce")
        d = d.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
        if len(d) >= 25:
            d = calculate_theme_gijun_line(d, p_fast=5, p_mid=20, p_slow=60)
            win = d.tail(60).reset_index(drop=True)
            bars: List[Dict[str, Any]] = []
            entry_idx = max(0, len(win) - 2)
            for idx, r in win.iterrows():
                dt_s = str(r.get("date") or "")
                t_lbl = f"{dt_s[4:6]}/{dt_s[6:8]}" if len(dt_s) >= 8 else f"{idx + 1}"
                s5 = float(r["sma5"]) if pd.notna(r.get("sma5")) else None
                gj = float(r["theme_gijun"]) if pd.notna(r.get("theme_gijun")) else None
                bars.append({
                    "time": t_lbl,
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": float(r.get("volume") or 0.0),
                    "sma10": round(s5, 2) if s5 and s5 > 0 else None,
                    "sma60": round(gj, 2) if gj and gj > 0 else None,
                })
                if idx >= 1 and gj and gj > 0:
                    prev_gj = win.loc[idx - 1, "theme_gijun"]
                    if pd.notna(prev_gj) and float(prev_gj) > 0:
                        if float(win.loc[idx - 1, "close"]) <= float(prev_gj) and float(r["close"]) > gj:
                            entry_idx = idx
            return {
                "code": cc,
                "bars": bars,
                "entry_bar_idx": int(entry_idx),
                "exit_bar_idx": len(bars) - 1,
                "peak_bar_idx": len(bars) - 1,
                "peak_price": float(win["high"].max()),
                "total_0b_ticks": 0,
                "total_0d": 0,
                "max_gangdo": 0.0,
            }

    c_px = float(fallback_close or 10000.0)
    g_px = float(fallback_gijun or c_px * 0.92)
    bars = [
        {"time": "기준", "open": g_px * 0.99, "high": g_px * 1.01, "low": g_px * 0.98, "close": g_px, "volume": 1000.0, "sma10": g_px, "sma60": g_px},
        {"time": "오늘", "open": g_px, "high": c_px * 1.01, "low": g_px * 0.99, "close": c_px, "volume": 3000.0, "sma10": c_px * 0.97, "sma60": g_px},
    ]
    return {
        "code": cc,
        "bars": bars,
        "entry_bar_idx": 0,
        "exit_bar_idx": 1,
        "peak_bar_idx": 1,
        "peak_price": c_px,
        "total_0b_ticks": 0,
        "total_0d": 0,
        "max_gangdo": 0.0,
    }


def build_tomorrow_surge_receipt(
    target_date: Optional[str] = None,
    picks_json: Optional[str] = None,
    out_path: Optional[str] = None,
    also_latest: bool = False,
    top_n: int = 5,
    api: Any = None,
) -> Dict[str, Any]:
    """내일의 급등유망주(tomorrow_surge_picks JSON) 기반 45초 5-Beat 쇼츠 페이로드·대본·자막을 생성합니다."""
    td = (target_date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
    src_path = picks_json or os.path.join(DEFAULT_TMP_DIR, f"tomorrow_surge_picks_{td}.json")
    if not os.path.exists(src_path):
        latest_fallback = os.path.join(DEFAULT_TMP_DIR, "tomorrow_surge_picks_latest.json")
        if os.path.exists(latest_fallback):
            src_path = latest_fallback
        else:
            raise FileNotFoundError(f"내일의 급등유망주 JSON을 찾을 수 없습니다: {src_path}")

    with open(src_path, "r", encoding="utf-8") as fp:
        picks_data = json.load(fp)

    as_of = str(picks_data.get("as_of_date") or td).replace("-", "")[:8]
    next_lbl = _next_krx_date_label(as_of)
    all_ranked = list(picks_data.get("all_ranked") or picks_data.get("top_picks") or [])
    if not all_ranked:
        raise RuntimeError(f"후보 종목이 비어 있습니다: {src_path}")

    non_overheat = [r for r in all_ranked if not bool(r.get("overheat_warning", False))]
    overheat_list = [r for r in all_ranked if bool(r.get("overheat_warning", False))]

    core_top5: List[Dict[str, Any]] = list(non_overheat[:top_n])
    if len(core_top5) < top_n:
        used_c = {str(x.get("code")) for x in core_top5}
        for r in all_ranked:
            if str(r.get("code")) not in used_c:
                core_top5.append(r)
                used_c.add(str(r.get("code")))
            if len(core_top5) >= top_n:
                break

    hero = core_top5[0]
    hero_cc = normalize_code(hero.get("code", ""))
    hero_nm = str(hero.get("name") or hero_cc)
    hero_nm_tts = normalize_ticker_tts(hero_nm)
    hero_sc = float(hero.get("surge_score") or 0.0)
    hero_px = int(round(float(hero.get("close") or 0.0)))
    hero_ret = float(hero.get("day_ret_pct") or 0.0)
    hero_tv = float(hero.get("tv_eok") or 0.0)
    hero_tv_ratio = float(hero.get("tv_ratio") or 1.0)
    hero_gj = int(round(float(hero.get("gijun") or 0.0)))
    hero_sy = int(round(float(hero.get("seryek") or 0.0)))
    hero_gh = int(round(float(hero.get("gate_high") or 0.0)))
    hero_stop = int(round(float(hero.get("ref_stop_2_5pct") or round(hero_px * 0.975))))
    hero_d5 = str(hero.get("d5_tier") or "NONE")
    hero_supply_mult = float(hero.get("supply_mult") or 1.0)
    eval_cnt = int(picks_data.get("evaluated_count") or len(all_ranked))

    # TOP 2~5 이름/점수 정리
    formatted_top5 = []
    for idx, row in enumerate(core_top5, 1):
        rs = [str(x) for x in (row.get("reasons") or [])]
        tag_short = " · ".join(rs[:2]) if rs else str(row.get("d5_tier") or "")
        if len(tag_short) > 20:
            tag_short = tag_short[:19] + "…"
        formatted_top5.append({
            "rank": idx,
            "code": normalize_code(row.get("code", "")),
            "name": str(row.get("name") or row.get("code")),
            "surge_score": round(float(row.get("surge_score") or 0.0), 1),
            "close": int(round(float(row.get("close") or 0.0))),
            "day_ret_pct": round(float(row.get("day_ret_pct") or 0.0), 2),
            "tv_eok": round(float(row.get("tv_eok") or 0.0), 1),
            "tv_ratio": round(float(row.get("tv_ratio") or 0.0), 1),
            "gijun": int(round(float(row.get("gijun") or 0.0))),
            "seryek": int(round(float(row.get("seryek") or 0.0))),
            "gate_high": int(round(float(row.get("gate_high") or 0.0))),
            "ref_stop_2_5pct": int(round(float(row.get("ref_stop_2_5pct") or 0))),
            "d5_tier": str(row.get("d5_tier") or "NONE"),
            "max_rvp": float(row.get("max_rvp") or 0.0),
            "tag_short": tag_short,
        })

    p2 = formatted_top5[1] if len(formatted_top5) >= 2 else formatted_top5[0]
    p3 = formatted_top5[2] if len(formatted_top5) >= 3 else p2
    p4 = formatted_top5[3] if len(formatted_top5) >= 4 else p3
    p5 = formatted_top5[4] if len(formatted_top5) >= 5 else p4

    max_rvp_all = max([float(r.get("max_rvp") or 0.0) for r in core_top5] or [0.0])
    overheat_names = [str(r.get("name") or r.get("code")) for r in overheat_list[:3]]
    overheat_line = (
        f"과열주의(+15%+): {', '.join(overheat_names)} · -2.5% 손절"
        if overheat_names
        else "전 종목 -2.5% 손절라인 기계적 준수"
    )

    chart_data = _load_daily_chart_for_surge(
        hero_cc,
        as_of_date=as_of,
        fallback_close=float(hero_px),
        fallback_gijun=float(hero_gj),
        api=api,
    )

    ret_sign = "+" if hero_ret >= 0 else ""
    hero_sc_tts = normalize_float_tts(hero_sc, 1)
    hero_ret_tts = normalize_float_tts(hero_ret, 2)
    hero_tv_mult_tts = normalize_float_tts(max(1.0, hero_tv_ratio), 1)

    p2_tts = normalize_ticker_tts(p2["name"])
    p3_tts = normalize_ticker_tts(p3["name"])
    p4_tts = normalize_ticker_tts(p4["name"])
    p5_tts = normalize_ticker_tts(p5["name"])

    theme_tag = next((str(x) for x in (hero.get("reasons") or []) if "테마(" in str(x)), hero_d5)
    next_month, next_day = (next_lbl.split("/", 1) + [""])[:2] if "/" in next_lbl else ("내", "일")
    next_lbl_tts = (
        f"{_int_to_sino_korean(int(next_month))}월 {_int_to_sino_korean(int(next_day))}일"
        if next_month.isdigit() and next_day.isdigit()
        else "내일"
    )

    beats = [
        {
            "id": "B1",
            "name": "후킹",
            "target_budget": 4.8,
            "gap_after": 0.22,
            "tts_text": (
                f"오만 육천 개 데이터와 조건검색을 전부 돌려, "
                f"{next_lbl_tts} 급등 확률 일 위 종목 {hero_nm_tts}, 뽑았습니다."
            ),
            "clauses": [
                {"display": f"5.6만 일봉 · 조건검색 검증\n{next_lbl} 급등유망주 TOP 5", "highlight": "급등유망주", "tts_words": 7},
                {"display": f"1위 확정: {hero_nm}\n종합 {hero_sc:.1f}점 PRIME", "highlight": hero_nm, "tts_words": 6, "event": "TICKER_REVEAL"},
            ],
            "screen_labels": {
                "headline": f"{eval_cnt}개 중 TOP 5 압축",
                "subline": f"{next_lbl} 1순위: {hero_nm} ({hero_sc:.1f}점)",
            },
        },
        {
            "id": "B2",
            "name": "실증 검증 근거",
            "target_budget": 10.6,
            "gap_after": 0.22,
            "tts_text": (
                "백이십육 종목 백테스트에서 일봉 수급폭발과 기준선 돌파는 다음 날 칠 퍼센트 이상 급등 확률이 두 배 넘게 높았고, "
                "장중 조건검색 일 등 대장주는 오십 퍼센트를 기록했습니다."
            ),
            "clauses": [
                {"display": "126종목 56,237거래일 검증\n수급폭발 익일 +7% 29.6%", "highlight": "29.6%", "tts_words": 10},
                {"display": "기준/세력선 당일 첫 돌파\n익일 급등률 기준선 대비 2배+", "highlight": "2배+", "tts_words": 8, "event": "VOLUME_SPIKE"},
                {"display": "조건검색 Top-1 대장주\n익일 +7% 적중률 50% 확인", "highlight": "50% 확인", "tts_words": 7, "event": "ORDERFLOW_SURGE"},
            ],
            "screen_labels": {
                "headline": "실증 데이터 3중 검증 스코어",
                "subline": f"1위 {hero_nm} ({hero_sc:.1f}점) · {theme_tag}",
            },
        },
        {
            "id": "B3",
            "name": "1순위 차트·타점",
            "target_budget": 11.4,
            "gap_after": 0.22,
            "tts_text": (
                f"오늘 일 위 {hero_nm_tts}는 거래대금 {_int_to_sino_korean(int(round(hero_tv)))} 억 원, "
                f"평소 {hero_tv_mult_tts} 배 수급과 함께 기준선 {_int_to_sino_korean(hero_gj)} 원을 돌파하며 "
                f"{hero_ret_tts} 퍼센트 강세 마감했습니다."
            ),
            "clauses": [
                {"display": f"1위 {hero_nm} 일봉 분석\n기준선 {hero_gj:,}원 돌파", "highlight": f"{hero_gj:,}원", "tts_words": 11, "event": "BUY_FILL"},
                {"display": f"거래대금 {hero_tv:.0f}억 ({hero_tv_ratio:.1f}배)\n{ret_sign}{hero_ret:.2f}% 고가권 마감", "highlight": f"{ret_sign}{hero_ret:.2f}%", "tts_words": 6, "event": "SELL_FILL"},
                {"display": f"종합 {hero_sc:.1f}점 PRIME 확정\n손절라인 -2.5% {hero_stop:,}원", "highlight": f"{hero_stop:,}원", "tts_words": 4, "event": "RECEIPT_STAMP"},
            ],
            "screen_labels": {
                "headline": f"{hero_nm} ({hero_cc}) 기준선 돌파",
                "score_txt": f"{hero_sc:.1f}점",
            },
        },
        {
            "id": "B4",
            "name": "비과열 TOP 5 공개",
            "target_budget": 11.2,
            "gap_after": 0.22,
            "tts_text": (
                f"이어서 이 위 {p2_tts} {_int_to_sino_korean(int(round(p2['surge_score'])))} 점, "
                f"삼 위 {p3_tts}, 사 위 {p4_tts}, 오 위 {p5_tts}까지 비과열 다섯 종목을 추렸습니다. "
                "이미 급등한 상한가주는 추격을 피하고 마이너스 이점오 퍼센트 손절 원칙을 지킵니다."
            ),
            "clauses": [
                {"display": f"#2 {p2['name']}({p2['surge_score']:.1f}) · #3 {p3['name']}({p3['surge_score']:.1f})", "highlight": p2["name"], "tts_words": 9},
                {"display": f"#4 {p4['name']}({p4['surge_score']:.1f}) · #5 {p5['name']}({p5['surge_score']:.1f})", "highlight": p4["name"], "tts_words": 6, "event": "MISSED_SHAKE"},
                {"display": "상한가 과열주 추격 자제\n손절 -2.5% 원칙 엄수", "highlight": "-2.5% 원칙", "tts_words": 10, "event": "PATCH_LOCK"},
            ],
            "screen_labels": {
                "headline": f"내일({next_lbl}) 공략 비과열 TOP 5",
                "caution_line": overheat_line,
            },
        },
        {
            "id": "B5",
            "name": "내일 예고·CTA",
            "target_budget": 5.8,
            "gap_after": 0.35,
            "tts_text": (
                "내일 아침 아홉 시 장이 열리면 이 다섯 종목이 얼마나 오르는지, "
                "내일 장 마감 후 결과 영수증으로 바로 검증해 드립니다."
            ),
            "clauses": [
                {"display": "내일 아침 9시 정규장 개장\nTOP 5 실시간 수급 추적", "highlight": "TOP 5", "tts_words": 9},
                {"display": "내일 장 마감 후 결과 공개\n구독하고 확인하세요", "highlight": "구독", "tts_words": 7, "event": "CTA_DROP"},
            ],
            "screen_labels": {
                "headline": f"내일({next_lbl}) 결과 검증 공개",
                "cta": "구독하고 결과 보기",
            },
        },
    ]

    title = f"5.6만일 검증 끝! 내일({next_lbl}) 급등유망주 1위 {hero_nm}({hero_sc:.0f}점) · 비과열 TOP 5 #Shorts"
    if len(title) > 95:
        title = f"내일({next_lbl}) 급등유망주 TOP 5 | 1위 {hero_nm} {hero_sc:.1f}점 · 실증 수급폭발 #Shorts"
    if len(title) > 95:
        title = title[:87].rstrip() + " #Shorts"

    top5_lines = "\n".join(
        f"• {p['rank']}위 {p['name']}({p['code']}) | {p['surge_score']:.1f}점 | 종가 {p['close']:,}원({p['day_ret_pct']:+.2f}%) | 손절(-2.5%) {p['ref_stop_2_5pct']:,}원"
        for p in formatted_top5
    )
    overheat_desc = f"\n⚠️ 당일 +15%+ 급등 과열(추격주의): {', '.join(overheat_names)}" if overheat_names else ""
    description = (
        f"축적된 126종목 56,237거래일 백테스트 + Stage1(테마·업종RS) + 장중 조건검색(Traiding)·체결강도 Top5 이력을 통합 스코어링해 추린 내일({next_lbl}) 급등유망주 TOP 5입니다.\n\n"
        f"[내일({next_lbl}) 비과열 핵심 TOP 5]\n{top5_lines}{overheat_desc}\n\n"
        f"[실증 근거 요약]\n"
        f"• 일봉 수급폭발 양봉: 익일 고가 +7% 적중률 29.6% (기준선 13.4% 대비 2.2배)\n"
        f"• 기준/세력선 당일 첫 돌파(거래 1.8배+·고가마감 65%+): 익일 +7% 적중률 26.7%\n"
        f"• 장중 조건검색 Top-1 대장주: 최근 실전 로그 익일 +7% 적중률 50.0%\n\n"
        f"⚠️ 투자 유의사항: 본 영상은 파이썬 퀀트 시스템 개발 및 백테스트 기록 공유 목적이며 특정 종목의 매수·매도 추천이나 투자 권유가 아닙니다. 모든 매매 판단과 책임은 본인에게 있습니다.\n\n"
        f"#내일의급등주 #급등유망주 #{hero_nm} #{p2['name']} #{p3['name']} #파이썬자동매매 #퀀트투자 #주식단타 #Shorts"
    )
    tags = [
        "내일의급등주", "급등유망주", "주식유망주", hero_nm, hero_cc,
        p2["name"], p3["name"], "파이썬자동매매", "주식자동매매봇",
        "퀀트투자", "일봉5대선", "수급폭발", "키움API", "Shorts",
    ]
    pinned_comment = (
        f"📌 [{as_of} 장후 스캔 → {next_lbl} 급등유망주 비과열 TOP 5]\n"
        f"{top5_lines}\n"
        f"{'⚠️ 추격주의(+15%+): ' + ', '.join(overheat_names) if overheat_names else ''}\n\n"
        f"※ 개발·백테스트 기록 공유이며 투자 권유가 아닙니다. 손절라인(-2.5%) 기준으로 내일 장중 흐름을 추적해 보겠습니다!"
    ).strip()

    payload: Dict[str, Any] = {
        "schema_version": "1.1",
        "date": as_of,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "scenario": "TOMORROW_SURGE_PICKS",
        "trade_receipt": {
            "mode": "LIVE_SCAN",
            "ticker_name": hero_nm,
            "ticker_code": hero_cc,
            "buy_time": f"기준선 {hero_gj:,}",
            "sell_time": f"종가 {hero_px:,}",
            "buy_price": hero_gj if hero_gj > 0 else hero_px,
            "sell_price": hero_px,
            "hold_duration": f"{hero_sc:.1f}점",
            "return_pct": round(hero_ret, 2),
            "sell_reason": hero_d5,
        },
        "funnel": {
            "universe_count": eval_cnt,
            "candidate_count": len(core_top5),
            "rvp_pct": int(round(max_rvp_all if max_rvp_all > 0 else hero_tv_ratio * 100.0)),
            "acc3_count": int(hero.get("cond_hits") or 0),
            "signal_time": f"{as_of[4:6]}/{as_of[6:8]} 장마감",
        },
        "patch": {
            "actual_krw": 0,
            "replay_pct": round(hero_ret, 2),
            "tick_pct_limit": "-2.5% 손절",
            "loop_label": "매일 18:25 갱신",
        },
        "surge_meta": {
            "as_of_date": as_of,
            "next_date_label": next_lbl,
            "evaluated_count": eval_cnt,
            "stage1_codes": int(picks_data.get("stage1_codes") or 0),
            "cond_log_codes": int(picks_data.get("cond_log_codes") or 0),
            "backtest_stocks": 126,
            "backtest_days": 56237,
            "supply_hit7_pct": 29.6,
            "top1_hit7_pct": 50.0,
            "hero_score": round(hero_sc, 1),
            "hero_tv_eok": round(hero_tv, 1),
            "hero_tv_ratio": round(hero_tv_ratio, 1),
            "hero_supply_mult": round(hero_supply_mult, 1),
            "hero_gijun": hero_gj,
            "hero_seryek": hero_sy,
            "hero_gate_high": hero_gh,
            "hero_stop_2_5": hero_stop,
            "hero_theme_tag": theme_tag,
            "core_top5": formatted_top5,
            "overheat_names": overheat_names,
            "caution_line": overheat_line,
        },
        "chart_series": chart_data,
        "beats": beats,
        "youtube": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": "28",
            "defaultLanguage": "ko",
            "pinned_comment": pinned_comment,
        },
    }

    final_out = out_path or os.path.join(DEFAULT_TMP_DIR, f"tomorrow_surge_receipt_{as_of}.json")
    _atomic_write_json(final_out, payload)
    if also_latest:
        _atomic_write_json(os.path.join(DEFAULT_TMP_DIR, "tomorrow_surge_receipt_today.json"), payload)
    return payload


def build_shorts_receipt(
    target_date: Optional[str] = None,
    receipt_json: Optional[str] = None,
    state_path: str = DEFAULT_STATE_PATH,
    log_dir: str = DEFAULT_LOG_DIR,
    tick_cache_dir: str = DEFAULT_TICK_CACHE_DIR,
    out_path: Optional[str] = None,
    also_latest: bool = False,
    source: str = "trade",
    picks_json: Optional[str] = None,
) -> Dict[str, Any]:
    if str(source or "trade").strip().lower() == "tomorrow-surge":
        return build_tomorrow_surge_receipt(
            target_date=target_date,
            picks_json=picks_json,
            out_path=out_path,
            also_latest=also_latest,
        )
    td = (target_date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
    log_path = os.path.join(log_dir, f"scalp_120t_{td}.log")
    jsonl_path = os.path.join(log_dir, f"scalp_120t_{td}.jsonl")
    log_funnel = _extract_funnel_from_log(log_path)

    if receipt_json:
        with open(receipt_json, "r", encoding="utf-8") as fp:
            raw = json.load(fp)
        tr = dict(raw.get("trade_receipt") or raw)
        td = str(raw.get("date") or td).replace("-", "")[:8]
        fn = {
            "universe_count": 2000,
            "candidate_count": max(1, int(log_funnel.get("candidate_count") or 17)),
            "rvp_pct": 158,
            "acc3_count": 35,
            "signal_time": f"오전 {int(str(tr.get('buy_time', '09:50:44'))[:2])}시 {int(str(tr.get('buy_time', '09:50:44'))[3:5])}분",
            **log_funnel,
            **(raw.get("funnel") or {}),
        }
        pt = {
            "actual_krw": 0,
            "replay_pct": float(tr.get("return_pct", 0.0)),
            "tick_pct_limit": "0.255%",
            "loop_label": "1초 루프",
            **(raw.get("patch") or {}),
        }
        scenario = str(raw.get("scenario") or "REPLAY_PATCH_SHOWCASE")
    else:
        state_data: Dict[str, Any] = {}
        if os.path.exists(state_path):
            try:
                with open(state_path, "r", encoding="utf-8") as fp:
                    loaded = json.load(fp)
                if str((loaded or {}).get("date") or "") == td:
                    state_data = loaded
            except Exception:
                state_data = {}

        closed_trades = _pair_trades_from_jsonl(jsonl_path)
        if not closed_trades and state_data.get("trade_history"):
            # Fallback if jsonl absent but state has trade_history
            sells = [t for t in state_data["trade_history"] if str(t.get("side", "")).upper() == "SELL"]
            buys = {normalize_code(t.get("code", "")): t for t in state_data["trade_history"] if str(t.get("side", "")).upper() == "BUY"}
            for s in sells:
                cc = normalize_code(s.get("code", ""))
                b = buys.get(cc, {})
                bpx = float(b.get("price") or 0.0)
                spx = float(s.get("price") or 0.0)
                closed_trades.append({
                    "mode": "DRY_RUN" if bool(s.get("dry_run", True)) else "LIVE",
                    "ticker_name": str(s.get("name") or cc),
                    "ticker_code": cc,
                    "buy_time": str(b.get("time") or "09:10:00")[-8:],
                    "sell_time": str(s.get("time") or "09:30:00")[-8:],
                    "buy_price": int(round(bpx)),
                    "sell_price": int(round(spx)),
                    "hold_duration": "15분 00초",
                    "return_pct": round(((spx - bpx) / bpx * 100.0) if bpx > 0 else 0.0, 2),
                    "realized_won": float(s.get("realized_won", 0.0) or 0.0),
                    "sell_reason": str(s.get("reason") or "SMA10_60_DC"),
                    "qty": int(s.get("qty", 0) or 0),
                })

        if closed_trades:
            best = max(closed_trades, key=lambda x: abs(float(x.get("realized_won", 0.0) or x.get("return_pct", 0.0))))
            tr = best
            scenario = "DAILY_TRADE"
        else:
            # 0건 방어장: 가장 틱/120t봉이 많은 후보 선택
            best_cc = "042000"
            best_sz = -1
            for fp in glob.glob(os.path.join(tick_cache_dir, td, "*_120t.jsonl")):
                c_cd = os.path.basename(fp).split("_")[0]
                if c_cd in ("122630", "233740"):
                    continue
                sz = os.path.getsize(fp)
                if sz > best_sz:
                    best_sz = sz
                    best_cc = c_cd
            tr = {
                "mode": "DRY_RUN",
                "ticker_name": best_cc,
                "ticker_code": best_cc,
                "buy_time": "09:50:00",
                "sell_time": "10:15:00",
                "buy_price": 0,
                "sell_price": 0,
                "hold_duration": "0분 00초",
                "return_pct": 0.0,
                "realized_won": 0.0,
                "sell_reason": "NO_TRADE_DEFENSE",
            }
            scenario = "DEFENSIVE_NO_TRADE"

        fn = {
            "universe_count": 2000,
            "rvp_pct": 120,
            "acc3_count": 30,
            "signal_time": f"오전 {int(str(tr['buy_time'])[:2])}시 {int(str(tr['buy_time'])[3:5])}분",
            **log_funnel,
        }
        pt = {
            "actual_krw": int(round(float(tr.get("realized_won", 0.0) or 0.0))),
            "replay_pct": float(tr["return_pct"]),
            "tick_pct_limit": "0.255%",
            "loop_label": "1초 루프",
        }

    chart_data = _load_tick_cache_chart(
        tick_cache_dir=tick_cache_dir,
        target_date=td,
        code=str(tr["ticker_code"]),
        buy_time=str(tr["buy_time"]) if scenario != "DEFENSIVE_NO_TRADE" else None,
        sell_time=str(tr["sell_time"]) if scenario != "DEFENSIVE_NO_TRADE" else None,
    )

    payload: Dict[str, Any] = {
        "schema_version": "1.0",
        "date": td,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "scenario": scenario,
        "trade_receipt": {
            "mode": str(tr.get("mode", "DRY_RUN")),
            "ticker_name": str(tr["ticker_name"]),
            "ticker_code": normalize_code(tr["ticker_code"]),
            "buy_time": str(tr["buy_time"]),
            "buy_price": int(round(float(tr.get("buy_price", 0)))),
            "sell_time": str(tr["sell_time"]),
            "sell_price": int(round(float(tr.get("sell_price", 0)))),
            "hold_duration": str(tr["hold_duration"]),
            "return_pct": round(float(tr["return_pct"]), 2),
            "sell_reason": str(tr.get("sell_reason", "SMA10_60_DC")),
        },
        "funnel": fn,
        "patch": pt,
        "chart_series": chart_data,
    }

    if scenario == "REPLAY_PATCH_SHOWCASE":
        pack = _build_replay_showcase_beats(payload)
    else:
        pack = _build_daily_auto_beats(payload)

    payload["beats"] = pack["beats"]
    payload["youtube"] = pack["youtube"]

    final_out = out_path or os.path.join(DEFAULT_TMP_DIR, f"trade_receipt_{td}.json")
    _atomic_write_json(final_out, payload)
    if also_latest:
        _atomic_write_json(os.path.join(DEFAULT_TMP_DIR, "trade_receipt_today.json"), payload)

    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="120틱 봇 매매 영수증 / 내일의 급등유망주 쇼츠 5-Beat 빌더")
    parser.add_argument("--date", type=str, default=None, help="대상 일자 YYYYMMDD")
    parser.add_argument("--source", choices=("trade", "tomorrow-surge"), default="trade")
    parser.add_argument("--receipt-json", type=str, default=None, help="명시적 trade_receipt JSON 경로")
    parser.add_argument("--picks-json", type=str, default=None, help="명시적 tomorrow_surge_picks JSON 경로")
    parser.add_argument("--state-path", type=str, default=DEFAULT_STATE_PATH)
    parser.add_argument("--log-dir", type=str, default=DEFAULT_LOG_DIR)
    parser.add_argument("--tick-cache-dir", type=str, default=DEFAULT_TICK_CACHE_DIR)
    parser.add_argument("--out", type=str, default=None)
    parser.add_argument("--also-latest", action="store_true")
    args = parser.parse_args()

    res = build_shorts_receipt(
        target_date=args.date,
        receipt_json=args.receipt_json,
        state_path=args.state_path,
        log_dir=args.log_dir,
        tick_cache_dir=args.tick_cache_dir,
        out_path=args.out,
        also_latest=bool(args.also_latest),
        source=args.source,
        picks_json=args.picks_json,
    )
    print(
        f"✅ [Shorts Receipt 생성] date={res['date']} | scenario={res['scenario']} | "
        f"{res['trade_receipt']['ticker_name']}({res['trade_receipt']['ticker_code']}) "
        f"{res['trade_receipt']['return_pct']:+.2f}% | bars={len(res['chart_series'].get('bars') or [])}"
    )


if __name__ == "__main__":
    main()
