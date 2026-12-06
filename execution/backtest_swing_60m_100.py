"""
backtest_swing_60m_100.py - 100선정 종목(Traiding.csv) 대상 swing_60m_bot.py 60분봉 매매로직 백테스트
====================================================================================================
- 대상: 바탕화면 Traiding.csv (또는 .tmp/traiding_100_hts.csv) 에 저장된 100종목
- 데이터: Naver Stock API로 KOSPI(.KS)/KOSDAQ(.KQ) 시장 구분 후 Yahoo Finance(yfinance)에서
  일봉(3y) 및 60분봉(730d) OHLCV 수집·로컬 캐시(.tmp/backtest_100_cache/)
- 로직: execution/swing_60m_bot.py 및 execution/indicators.py 의 실제 함수 직접 호출
  * 방식 A (기본): 60m 세력선 돌파 (is_seryek_entry_ready & is_gc_bull & not dc_sell_signal)
  * 방식 B (단독 GC): 60m TEMA 5-20 GC (0~2봉 이내 & P_cross 대비 과추격 <= +2.5%)
  * 조건 게이트 비교: 일봉 폴백 게이트(SMA3>5 & 당일상승) 미적용 vs 적용
  * 청산: evaluate_60m_exit() 2단계 손절/익절(수익 +0.5% 전 5-60 DC / 후 5-20 DC & 기준선 상향변곡)
  * 시뮬레이션: (1) 실전 동일 1종목 슬롯 99.2% 풀매수 로테이션 + (2) 100종목 개별 독립 전수 평가
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import os
import shutil
import sys
import time
import warnings
from dataclasses import asdict, dataclass

warnings.filterwarnings("ignore")
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import certifi
import numpy as np
import pandas as pd
import requests

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
for p in (PROJECT_ROOT, CURRENT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

# curl_cffi(yfinance)가 비ASCII 경로(바탕 화면 등)의 cacert.pem을 읽지 못하는 문제 방지
def _ensure_ascii_ca_bundle() -> None:
    src = certifi.where()
    base_dir = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or "C:/Windows/Temp"
    dst = os.path.join(base_dir, "cacert_yf_ascii.pem")
    if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src):
        shutil.copy2(src, dst)
    os.environ["CURL_CA_BUNDLE"] = dst
    os.environ["SSL_CERT_FILE"] = dst


_ensure_ascii_ca_bundle()
import yfinance as yf  # noqa: E402

from execution.indicators import (  # noqa: E402
    calculate_all_60m_indicators,
    calculate_daily_seryek_gijun_lines,
    calculate_tema,
)
from execution.swing_60m_bot import (  # noqa: E402
    _estimate_tema_gc_cross_price,
    evaluate_60m_exit,
    evaluate_60m_signals,
    score_60m_entry_candidate,
)

DEFAULT_DESKTOP_CSV = os.path.join(os.path.expanduser("~"), "OneDrive", "바탕 화면", "Traiding.csv")
DEFAULT_TMP_CSV = os.path.join(PROJECT_ROOT, ".tmp", "traiding_100_hts.csv")
CACHE_DIR = os.path.join(PROJECT_ROOT, ".tmp", "backtest_100_cache")
REPORT_JSON_PATH = os.path.join(PROJECT_ROOT, ".tmp", "swing_60m_backtest_100_report.json")


def load_selected_100_universe() -> List[Dict[str, str]]:
    """어제 저장한 Traiding.csv(100종목) 파싱."""
    csv_path = DEFAULT_DESKTOP_CSV if os.path.exists(DEFAULT_DESKTOP_CSV) else DEFAULT_TMP_CSV
    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"100종목 파일을 찾을 수 없습니다: {csv_path}")

    raw_bytes = open(csv_path, "rb").read()
    text = None
    for enc in ("utf-8-sig", "cp949", "euc-kr"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw_bytes.decode("cp949", errors="replace")

    items: List[Dict[str, str]] = []
    seen = set()
    reader = csv.reader(text.splitlines())
    next(reader, None)
    for row in reader:
        if len(row) < 3:
            continue
        code = str(row[1]).lstrip("'").strip().upper().zfill(6)
        name = str(row[2]).strip()
        if not code or code in seen:
            continue
        seen.add(code)
        items.append({"rank": str(row[0]).strip(), "code": code, "name": name})
    return items


def resolve_krx_markets(universe: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Naver 모바일 API로 각 종목의 시장(KS/KQ) 구분 확인."""
    sess = requests.Session()
    sess.headers.update({"User-Agent": "Mozilla/5.0"})

    def _probe(item: Dict[str, str]) -> Dict[str, str]:
        code = item["code"]
        mkt = ""
        try:
            resp = sess.get(f"https://m.stock.naver.com/api/stock/{code}/basic", timeout=5)
            if resp.status_code == 200:
                j = resp.json()
                mkt = str((j.get("stockExchangeType") or {}).get("code", "")).upper()
        except Exception:
            pass
        suffix = f".{mkt}" if mkt in ("KS", "KQ") else ".KS"
        return {**item, "market": mkt or "KS", "yf_ticker": f"{code}{suffix}"}

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        return list(pool.map(_probe, universe))


def _normalize_yf_df(df: pd.DataFrame, is_60m: bool) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = out.columns.get_level_values(0)
    rename_map = {c: str(c).lower() for c in out.columns}
    out = out.rename(columns=rename_map)
    need = ["open", "high", "low", "close", "volume"]
    for col in need:
        if col not in out.columns:
            return pd.DataFrame()
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=["close"]).copy()
    out["volume"] = out["volume"].fillna(0.0).clip(lower=0.0)
    idx = pd.to_datetime(out.index)
    if idx.tz is not None:
        idx = idx.tz_convert("Asia/Seoul").tz_localize(None)
    out.index = idx
    out = out[~out.index.duplicated(keep="last")].sort_index()
    if not is_60m:
        out["date"] = out.index.strftime("%Y%m%d")
        out["trde_prica"] = (out["close"] * out["volume"]) / 1_000_000.0
    return out[["open", "high", "low", "close", "volume"] + ([] if is_60m else ["date", "trde_prica"])]


def fetch_and_cache_universe(
    universe: List[Dict[str, str]],
    cache_dir: str = CACHE_DIR,
    refresh: bool = False,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, str]]]:
    """100종목의 3년 일봉 + 730일 60분봉 다운로드 및 로컬 캐시."""
    os.makedirs(cache_dir, exist_ok=True)
    meta_path = os.path.join(cache_dir, "universe_meta.json")
    name_by_code = {u["code"]: u["name"] for u in universe}
    if (not refresh) and os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                resolved = json.load(f)
            changed = False
            for r in resolved:
                clean_nm = name_by_code.get(r.get("code", ""))
                if clean_nm and r.get("name") != clean_nm:
                    r["name"] = clean_nm
                    changed = True
            if changed:
                with open(meta_path, "w", encoding="utf-8") as f:
                    json.dump(resolved, f, ensure_ascii=False, indent=2)
        except Exception:
            resolved = resolve_krx_markets(universe)
    else:
        resolved = resolve_krx_markets(universe)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(resolved, f, ensure_ascii=False, indent=2)

    data_map: Dict[str, Dict[str, Any]] = {}
    missing: List[Dict[str, str]] = []

    def _fetch_one(item: Dict[str, str]) -> Tuple[str, Dict[str, str], Optional[pd.DataFrame], Optional[pd.DataFrame], str]:
        code = item["code"]
        f_60 = os.path.join(cache_dir, f"{code}_60m.csv")
        f_d = os.path.join(cache_dir, f"{code}_daily.csv")

        if (not refresh) and os.path.exists(f_60) and os.path.exists(f_d):
            try:
                df_60 = pd.read_csv(f_60, index_col=0, parse_dates=True)
                df_d = pd.read_csv(f_d)
                df_d["date"] = df_d["date"].astype(str)
                return code, item, df_60, df_d, ""
            except Exception:
                pass

        tickers_to_try = [item["yf_ticker"]]
        alt = f"{code}.KQ" if item["yf_ticker"].endswith(".KS") else f"{code}.KS"
        if alt not in tickers_to_try:
            tickers_to_try.append(alt)

        for tk_str in tickers_to_try:
            for period_60 in ("730d", "365d", "180d"):
                try:
                    tk = yf.Ticker(tk_str)
                    raw_60 = tk.history(period=period_60, interval="60m", auto_adjust=True)
                    raw_d = tk.history(period="3y", interval="1d", auto_adjust=True)
                    df_60 = _normalize_yf_df(raw_60, is_60m=True)
                    df_d = _normalize_yf_df(raw_d, is_60m=False)
                    if len(df_60) >= 80 and len(df_d) >= 70:
                        df_60.to_csv(f_60, encoding="utf-8")
                        df_d.to_csv(f_d, index=False, encoding="utf-8")
                        item_upd = {**item, "yf_ticker": tk_str, "market": tk_str.split(".")[-1]}
                        return code, item_upd, df_60, df_d, ""
                except Exception:
                    continue
        return code, item, None, None, "download_failed_or_insufficient_bars"

    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_fetch_one, resolved))

    for code, item, df_60, df_d, err in results:
        if df_60 is not None and df_d is not None and len(df_60) >= 80 and len(df_d) >= 70:
            data_map[code] = {"meta": item, "df_60m": df_60, "df_daily": df_d}
        else:
            missing.append({**item, "error": err})

    print(
        f"[데이터 적재 완료] 유효: {len(data_map)}/{len(universe)}종목 "
        f"(누락/부족: {len(missing)}종목) | 소요: {time.time() - t0:.1f}s"
    )
    return data_map, missing


def precompute_60m_signal_table(df_60m: pd.DataFrame) -> pd.DataFrame:
    """
    swing_60m_bot.evaluate_60m_signals() 와 수학적으로 100% 동일한 인과적 60분봉 시그널 테이블 산출.
    (성능 최적화를 위해 EWM/SMA를 전체 시리즈에 1회 계산한 뒤 i번째 시점 신호를 복원)
    """
    df_ind = calculate_all_60m_indicators(df_60m, p1=5, p2=20, p_slow=60)
    if "tema60" not in df_ind.columns:
        df_ind["tema60"] = calculate_tema(df_ind["close"], 60)

    t5 = df_ind["tema_fast"]
    t20 = df_ind["tema_slow"]
    t60 = df_ind["tema60"]
    closes = df_ind["close"]

    is_gc_bull = t5 > t20
    cross_up = (t5.shift(1) <= t20.shift(1)) & (t5 > t20)
    cross_dn = (t5.shift(1) >= t20.shift(1)) & (t5 < t20)
    cross_dn_5_60 = (t5.shift(1) >= t60.shift(1)) & (t5 < t60)

    n = len(df_ind)
    last_gc_idx = -1
    last_seryek_idx = -1
    seryek_series = (
        df_ind["seryek_breakout_signal"].fillna(False).to_numpy()
        if "seryek_breakout_signal" in df_ind.columns
        else np.zeros(n, dtype=bool)
    )

    records: List[Dict[str, Any]] = []
    t5_arr = t5.to_numpy(dtype=float)
    t20_arr = t20.to_numpy(dtype=float)
    t60_arr = t60.to_numpy(dtype=float)
    o_arr = pd.to_numeric(df_ind["open"], errors="coerce").to_numpy(dtype=float)
    h_arr = pd.to_numeric(df_ind["high"], errors="coerce").to_numpy(dtype=float)
    l_arr = pd.to_numeric(df_ind["low"], errors="coerce").to_numpy(dtype=float)
    c_arr = closes.to_numpy(dtype=float)
    gate_arr = df_ind["theme_gate"].to_numpy(dtype=float) if "theme_gate" in df_ind.columns else np.full(n, np.nan)
    gate_high_arr = df_ind["theme_gate_high"].to_numpy(dtype=float) if "theme_gate_high" in df_ind.columns else np.full(n, np.nan)
    gijun_arr = df_ind["theme_gijun"].to_numpy(dtype=float) if "theme_gijun" in df_ind.columns else np.full(n, np.nan)
    seryek_arr = df_ind["theme_seryek"].to_numpy(dtype=float) if "theme_seryek" in df_ind.columns else np.full(n, np.nan)
    gc_bull_arr = is_gc_bull.fillna(False).to_numpy()
    cu_arr = cross_up.fillna(False).to_numpy()
    cd_arr = cross_dn.fillna(False).to_numpy()
    cd560_arr = cross_dn_5_60.fillna(False).to_numpy()
    ts_arr = df_ind.index.to_pydatetime()

    for i in range(n):
        if i > 0 and cu_arr[i]:
            last_gc_idx = i
        if i > 0 and seryek_series[i]:
            last_seryek_idx = i

        price_cur = float(c_arr[i])
        t5_c = float(t5_arr[i])
        t20_c = float(t20_arr[i])
        t60_c = float(t60_arr[i]) if np.isfinite(t60_arr[i]) else 0.0
        t5_p = float(t5_arr[i - 1]) if i > 0 and np.isfinite(t5_arr[i - 1]) else np.nan
        t20_p = float(t20_arr[i - 1]) if i > 0 and np.isfinite(t20_arr[i - 1]) else np.nan

        valid = bool(
            i >= 24
            and np.isfinite(price_cur)
            and np.isfinite(t5_c)
            and np.isfinite(t20_c)
            and np.isfinite(t5_p)
            and np.isfinite(t20_p)
            and t20_c > 0
        )
        if not valid:
            records.append({"timestamp": ts_arr[i], "valid": False, "price": price_cur})
            continue

        gate_val = float(gate_arr[i]) if np.isfinite(gate_arr[i]) else 0.0
        gate_high_val = float(gate_high_arr[i]) if np.isfinite(gate_high_arr[i]) else 0.0
        gijun_val = float(gijun_arr[i]) if np.isfinite(gijun_arr[i]) else 0.0
        seryek_val = float(seryek_arr[i]) if np.isfinite(seryek_arr[i]) else 0.0
        dist_seryek_60m = ((price_cur - seryek_val) / seryek_val * 100.0) if seryek_val > 0 else 999.0
        above_gg = bool(gate_val > 0 and gijun_val > 0 and price_cur > gate_val and price_cur > gijun_val)
        seryek_ago = (i - last_seryek_idx) if last_seryek_idx >= 1 else None
        is_seryek_ready = bool(
            above_gg
            and seryek_val > 0
            and price_cur > seryek_val
            and seryek_ago is not None
            and seryek_ago <= 1
        )

        gap_pct = (t5_c - t20_c) / t20_c * 100.0
        t5_slope = t5_c - t5_p
        bull = bool(gc_bull_arr[i])

        gap_5_60 = ((t5_c - t60_c) / t60_c * 100.0) if t60_c > 0 else 0.0
        bull_5_60 = bool(t60_c > 0 and t5_c > t60_c)
        cd560_rec = bool(t60_c > 0 and (bool(cd560_arr[i]) or (i >= 2 and bool(cd560_arr[i - 1]))))

        gc_ago = (i - last_gc_idx) if (bull and last_gc_idx >= 1) else None
        gc_close = float(c_arr[last_gc_idx]) if (bull and last_gc_idx >= 1) else 0.0
        if gc_ago is None:
            gc_ref = 0.0
        elif gc_ago == 0:
            gc_ref = _estimate_tema_gc_cross_price(price_cur, t5_c, t20_c, p1=5, p2=20)
        else:
            gc_ref = gc_close
        p_vs_gc = ((price_cur - gc_ref) / gc_ref * 100.0) if gc_ref > 0 else 0.0
        is_gc_ready = bool(bull and gc_ago is not None and gc_ago <= 2 and p_vs_gc <= 2.5)

        dc_sig = False
        dc_reason = ""
        if not bull:
            if bool(cd_arr[i]) and gap_pct <= -0.10:
                dc_sig = True
                dc_reason = f"60m 5-20 실시간DC({gap_pct:+.2f}%)"
            elif i >= 2 and bool(cd_arr[i - 1]):
                dc_sig = True
                dc_reason = f"60m 5-20 확정DC({gap_pct:+.2f}%)"
            elif gap_pct <= -0.15:
                dc_sig = True
                dc_reason = f"60m 5-20 이탈({gap_pct:+.2f}%)"

        dc560_sig = False
        dc560_reason = ""
        if t60_c > 0 and not bull_5_60:
            if bool(cd560_arr[i]) and gap_5_60 <= -0.10:
                dc560_sig = True
                dc560_reason = f"60m 5-60 실시간DC({gap_5_60:+.2f}%)"
            elif i >= 2 and bool(cd560_arr[i - 1]):
                dc560_sig = True
                dc560_reason = f"60m 5-60 확정DC({gap_5_60:+.2f}%)"
            elif gap_5_60 <= -0.15:
                dc560_sig = True
                dc560_reason = f"60m 5-60 이탈({gap_5_60:+.2f}%)"

        records.append({
            "timestamp": ts_arr[i],
            "valid": True,
            "price": price_cur,
            "open": float(o_arr[i]) if np.isfinite(o_arr[i]) else price_cur,
            "high": float(h_arr[i]) if np.isfinite(h_arr[i]) else price_cur,
            "low": float(l_arr[i]) if np.isfinite(l_arr[i]) else price_cur,
            "tema5": t5_c,
            "tema20": t20_c,
            "tema60": t60_c,
            "t5_slope": t5_slope,
            "gap_pct": gap_pct,
            "gap_5_60_pct": gap_5_60,
            "gate_60m": gate_val,
            "gate_high_60m": gate_high_val,
            "gijun_60m": gijun_val,
            "seryek_60m": seryek_val,
            "dist_seryek_60m_pct": dist_seryek_60m,
            "is_above_gate_gijun_60m": above_gg,
            "seryek_breakout_bars_ago": seryek_ago,
            "is_seryek_entry_ready": is_seryek_ready,
            "is_gc_bull": bull,
            "is_5_60_bull": bull_5_60,
            "cross_dn_5_60_recent": cd560_rec,
            "gc_bars_ago": gc_ago,
            "gc_close": gc_close,
            "price_vs_gc_pct": p_vs_gc,
            "is_entry_gc_ready": is_gc_ready,
            "dc_sell_signal": dc_sig,
            "dc_reason": dc_reason,
            "dc_5_60_sell_signal": dc560_sig,
            "dc_5_60_reason": dc560_reason,
        })

    out_df = pd.DataFrame(records).set_index("timestamp")
    return out_df


def verify_signal_table_parity(
    data_map: Dict[str, Dict[str, Any]],
    precomp: Dict[str, pd.DataFrame],
    daily_lookups: Dict[str, Dict[str, Dict[str, Any]]],
) -> None:
    """선계산 60m·O(1) 일봉 지표와 실제 evaluate_60m_signals / calculate_daily_seryek_gijun_lines 일치 검증."""
    checked_60 = 0
    checked_d = 0
    for code in list(data_map.keys())[:5]:
        df_60 = data_map[code]["df_60m"]
        df_d = data_map[code]["df_daily"].sort_values("date").drop_duplicates("date").reset_index(drop=True)
        sig_df = precomp[code]
        dlookup = daily_lookups[code]
        if len(df_60) < 250:
            continue
        for idx in (220, len(df_60) - 5, len(df_60) - 1):
            live_sig = evaluate_60m_signals(df_60.iloc[: idx + 1])
            pre_row = sig_df.iloc[idx]
            assert bool(live_sig["valid"]) == bool(pre_row["valid"])
            assert bool(live_sig["is_seryek_entry_ready"]) == bool(pre_row["is_seryek_entry_ready"])
            assert bool(live_sig["is_entry_gc_ready"]) == bool(pre_row["is_entry_gc_ready"])
            assert bool(live_sig["dc_sell_signal"]) == bool(pre_row["dc_sell_signal"])
            assert bool(live_sig["dc_5_60_sell_signal"]) == bool(pre_row["dc_5_60_sell_signal"])
            assert abs(float(live_sig["tema5"]) - float(pre_row["tema5"])) < 1e-3
            assert abs(float(live_sig["gijun_60m"]) - float(pre_row["gijun_60m"])) < 1e-3
            assert abs(float(live_sig["seryek_60m"]) - float(pre_row["seryek_60m"])) < 1e-3
            checked_60 += 1

            ts = df_60.index[idx]
            d_str = ts.strftime("%Y%m%d")
            dinfo = dlookup.get(d_str)
            if dinfo and dinfo["df_idx_end"] >= 65:
                cp = float(df_60["close"].iloc[idx])
                dm_fast, _ = build_point_in_time_daily_metrics(dinfo, cp, 0.0, ts)
                dm_exact = calculate_daily_seryek_gijun_lines(
                    df_d.iloc[: dinfo["df_idx_end"]].copy(), current_price=cp, as_of_date=d_str
                )
                assert dm_fast["sma3_gt_5"] == dm_exact["sma3_gt_5"]
                assert abs(dm_fast["gijun"] - dm_exact["gijun"]) < 1e-3
                assert abs(dm_fast["seryek"] - dm_exact["seryek"]) < 1e-3
                checked_d += 1
    print(f"[시그널 정합성 검증 통과] 60m {checked_60}건 & 일봉 {checked_d}건 실함수 대비 100% 일치", flush=True)


def precompute_daily_lookup(df_daily: pd.DataFrame) -> Dict[str, Dict[str, Any]]:
    """
    일자별 '전일 종가 기준(D-1)' 일봉 상태값 사전 매핑 (미래 참조 제로 & O(1) 장중 재계산 지원).
    """
    df_d = df_daily.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    closes = pd.to_numeric(df_d["close"], errors="coerce").ffill()
    sma5 = closes.rolling(5).mean()
    sma20 = closes.rolling(20).mean()
    sma60 = closes.rolling(60).mean()

    jeongbae = (sma5 > sma20) & (sma20 > sma60) & (sma5 > sma60)
    k_s = pd.Series(np.where(jeongbae, closes, np.nan), index=closes.index).ffill()
    k1 = k_s.shift(1)
    k2 = k_s.shift(2)
    is_peak = (k2 < k1) & (k1 > k_s)
    gijun_s = pd.Series(np.where(is_peak, k1, np.nan), index=closes.index).ffill()
    cross_up_s = (sma5.shift(1) <= gijun_s.shift(1)) & (sma5 > gijun_s)
    seryek_s = pd.Series(np.where(cross_up_s, sma5, np.nan), index=closes.index).ffill()
    tv_m_s = pd.to_numeric(df_d["trde_prica"], errors="coerce").fillna(0.0)

    dates = df_d["date"].astype(str).tolist()
    c_arr = closes.to_numpy(dtype=float)
    lookup: Dict[str, Dict[str, Any]] = {}
    for i in range(1, len(dates)):
        p = i - 1
        prev5_tv_m = float(tv_m_s.iloc[max(0, p - 4): p + 1].mean())
        lookup[dates[i]] = {
            "prev_close": float(c_arr[p]),
            "sum_c2": float(c_arr[max(0, p - 1): p + 1].sum()) if p >= 1 else np.nan,
            "sum_c4": float(c_arr[max(0, p - 3): p + 1].sum()) if p >= 3 else np.nan,
            "sum_c19": float(c_arr[max(0, p - 18): p + 1].sum()) if p >= 18 else np.nan,
            "sum_c59": float(c_arr[max(0, p - 58): p + 1].sum()) if p >= 58 else np.nan,
            "prev_sma5": float(sma5.iloc[p]) if pd.notna(sma5.iloc[p]) else np.nan,
            "prev_k": float(k_s.iloc[p]) if pd.notna(k_s.iloc[p]) else np.nan,
            "prev_k1": float(k1.iloc[p]) if pd.notna(k1.iloc[p]) else np.nan,
            "prev_gijun": float(gijun_s.iloc[p]) if pd.notna(gijun_s.iloc[p]) else np.nan,
            "prev_seryek": float(seryek_s.iloc[p]) if pd.notna(seryek_s.iloc[p]) else np.nan,
            "prev5_tv_eok": prev5_tv_m / 100.0,
            "df_idx_end": i,
        }
    return lookup


def build_point_in_time_daily_metrics(
    day_info: Dict[str, Any],
    cur_price: float,
    cum_tv_eok_today: float,
    bar_dt: datetime,
) -> Tuple[Dict[str, Any], float]:
    """
    당일 D 장중 시점 bar_dt 까지의 가격·거래대금으로 calculate_daily_seryek_gijun_lines 와 동일한 지표 산출 (O(1)).
    """
    prev_close = float(day_info["prev_close"])
    cp = float(cur_price)
    day_ret_pct = ((cp - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0

    s3 = (day_info["sum_c2"] + cp) / 3.0 if np.isfinite(day_info["sum_c2"]) else 0.0
    s5 = (day_info["sum_c4"] + cp) / 5.0 if np.isfinite(day_info["sum_c4"]) else 0.0
    s20 = (day_info["sum_c19"] + cp) / 20.0 if np.isfinite(day_info["sum_c19"]) else 0.0
    s60 = (day_info["sum_c59"] + cp) / 60.0 if np.isfinite(day_info["sum_c59"]) else 0.0

    jeongbae_now = bool(s5 > 0 and s20 > 0 and s60 > 0 and s5 > s20 and s20 > s60 and s5 > s60)
    prev_k = day_info["prev_k"]
    k_now = cp if jeongbae_now else prev_k

    # pandas shift(1) 기준: k_1은 직전 바의 k (= prev_k), k_2는 직전 바의 k_1 (= prev_k1)
    prev_k1 = day_info["prev_k1"]
    is_peak_now = bool(np.isfinite(prev_k1) and np.isfinite(prev_k) and np.isfinite(k_now) and (prev_k1 < prev_k) and (prev_k > k_now))
    prev_g = day_info["prev_gijun"]
    if is_peak_now:
        gijun_val = float(prev_k)
    elif np.isfinite(prev_g):
        gijun_val = float(prev_g)
    else:
        gijun_val = 0.0

    prev_s5 = day_info["prev_sma5"]
    prev_s = day_info["prev_seryek"]
    cross_up_seryek = bool(
        np.isfinite(prev_s5) and np.isfinite(prev_g) and gijun_val > 0 and (prev_s5 <= prev_g) and (s5 > gijun_val)
    )
    if cross_up_seryek:
        seryek_val = s5
    elif np.isfinite(prev_s):
        seryek_val = float(prev_s)
    else:
        seryek_val = 0.0

    dist_g = ((cp - gijun_val) / gijun_val * 100.0) if gijun_val > 0 else 999.0
    dist_s = ((cp - seryek_val) / seryek_val * 100.0) if seryek_val > 0 else 999.0

    mins_elapsed = max(60.0, min(390.0, (bar_dt.hour * 60 + bar_dt.minute + 60) - 540.0))
    prev5_eok = float(day_info.get("prev5_tv_eok", 0.0) or 0.0)
    if cum_tv_eok_today > 0 and prev5_eok > 0:
        expected_so_far = prev5_eok * (mins_elapsed / 390.0)
        today_tv_eok = cum_tv_eok_today
        tv_ratio_pct = (cum_tv_eok_today / expected_so_far * 100.0) if expected_so_far > 0 else 0.0
        today_tv_is_live = True
    else:
        today_tv_eok = 0.0
        tv_ratio_pct = 0.0
        today_tv_is_live = False

    d_metrics = {
        "close": cp,
        "sma3": s3,
        "sma5": s5,
        "sma3_gt_5": bool(s3 > s5 and s3 > 0 and s5 > 0),
        "gijun": gijun_val,
        "seryek": seryek_val,
        "dist_gijun_pct": dist_g,
        "dist_seryek_pct": dist_s,
        "today_tv_eok": today_tv_eok,
        "prev5_tv_eok": prev5_eok,
        "tv_ratio_pct": tv_ratio_pct,
        "today_tv_is_live": today_tv_is_live,
    }
    return d_metrics, day_ret_pct


@dataclass
class TradeRecord:
    code: str
    name: str
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    qty: int
    gross_ret_pct: float
    net_ret_pct: float
    net_pnl_krw: float
    score: float
    reason: str
    bars_held: int


def _summarize_trades(
    trades: List[TradeRecord],
    equity_points: List[float],
    initial_capital: float,
) -> Dict[str, Any]:
    if not trades:
        return {
            "trade_count": 0,
            "win_count": 0,
            "loss_count": 0,
            "win_rate_pct": 0.0,
            "avg_ret_pct": 0.0,
            "median_ret_pct": 0.0,
            "avg_win_pct": 0.0,
            "avg_loss_pct": 0.0,
            "profit_factor": 0.0,
            "total_return_pct": 0.0,
            "final_equity": initial_capital,
            "mdd_pct": 0.0,
            "avg_bars_held": 0.0,
        }

    rets = np.array([t.net_ret_pct for t in trades], dtype=float)
    wins = rets[rets > 0]
    losses = rets[rets <= 0]
    win_sum = float(wins.sum()) if len(wins) else 0.0
    loss_sum = float(abs(losses.sum())) if len(losses) else 0.0
    pf = (win_sum / loss_sum) if loss_sum > 1e-9 else (99.99 if win_sum > 0 else 0.0)

    eq = np.array(equity_points, dtype=float)
    peaks = np.maximum.accumulate(eq)
    dd = (eq - peaks) / peaks * 100.0
    mdd = float(dd.min()) if len(dd) else 0.0
    final_eq = float(eq[-1]) if len(eq) else initial_capital
    tot_ret = (final_eq - initial_capital) / initial_capital * 100.0

    return {
        "trade_count": len(trades),
        "win_count": int(len(wins)),
        "loss_count": int(len(losses)),
        "win_rate_pct": round(float(len(wins) / len(trades) * 100.0), 2),
        "avg_ret_pct": round(float(rets.mean()), 3),
        "median_ret_pct": round(float(np.median(rets)), 3),
        "avg_win_pct": round(float(wins.mean()), 3) if len(wins) else 0.0,
        "avg_loss_pct": round(float(losses.mean()), 3) if len(losses) else 0.0,
        "profit_factor": round(pf, 3),
        "total_return_pct": round(tot_ret, 2),
        "final_equity": round(final_eq, 0),
        "mdd_pct": round(mdd, 2),
        "avg_bars_held": round(float(np.mean([t.bars_held for t in trades])), 1),
    }


def score_60m_entry_candidate_anti_chase(
    day_ret_pct: float,
    daily_metrics: Dict[str, Any],
    sig_60m: Dict[str, Any],
) -> float:
    """
    추격 매수 억제 스코어링 (100점 만점):
      1) 당일 상승률 (10점: 기존 35점에서 하향해 고점 추격 편향 억제)
      2) 거래대금 비율·규모 (40점: 비율 28 + 규모 12)
      3) 5대 선 밀집도 (35점: 일봉 기준/세력선 0~+5% 밀집 18 + 60m세력선·이중밀집 12 + 일봉 SMA3>5 5)
      4) 60m TEMA5 상승 기울기 & 수급 (15점: 기울기 5점)
    """
    score_ret = min(10.0, max(0.0, (float(day_ret_pct) + 1.0) / 21.0 * 10.0))

    tv_ratio = float(daily_metrics.get("tv_ratio_pct", 0.0) or 0.0)
    today_tv_eok = float(daily_metrics.get("today_tv_eok", 0.0) or 0.0)
    today_tv_is_live = bool(daily_metrics.get("today_tv_is_live", False))

    ratio_score = min(28.0, max(0.0, (tv_ratio - 50.0) / 350.0 * 28.0)) if today_tv_is_live else 0.0
    if not today_tv_is_live:
        size_score = 1.5
    elif today_tv_eok >= 300.0:
        size_score = 12.0
    elif today_tv_eok >= 150.0:
        size_score = 9.0
    elif today_tv_eok >= 70.0:
        size_score = 6.0
    elif today_tv_eok >= 25.0:
        size_score = 3.0
    else:
        size_score = 1.5
    score_tv = ratio_score + size_score

    dist_g = float(daily_metrics.get("dist_gijun_pct", 999.0) or 999.0)
    dist_s = float(daily_metrics.get("dist_seryek_pct", 999.0) or 999.0)
    line_scores = []
    for d in (dist_g, dist_s):
        if abs(d) > 200.0:
            continue
        if 0.0 <= d <= 5.0:
            line_scores.append(18.0)
        elif 5.0 < d <= 8.0:
            line_scores.append(12.0)
        elif -3.5 <= d < 0.0:
            line_scores.append(11.0)
        elif (8.0 < d <= 15.0) or (-10.0 <= d < -3.5):
            line_scores.append(5.0)
        else:
            line_scores.append(1.0)
    score_daily_line = max(line_scores) if line_scores else 1.0

    dist_s60 = float(sig_60m.get("dist_seryek_60m_pct", 999.0) or 999.0)
    if 0.0 <= dist_s60 <= 5.0:
        score_s60 = 7.0
    elif 5.0 < dist_s60 <= 10.0:
        score_s60 = 3.5
    else:
        score_s60 = 1.0

    both_tight = (-2.0 <= dist_g <= 6.0) and (-2.0 <= dist_s <= 6.0)
    one_tight = (0.0 <= dist_g <= 5.0) or (0.0 <= dist_s <= 5.0)
    score_cluster = 5.0 if both_tight else (2.0 if one_tight else 0.0)
    score_sma35 = 5.0 if daily_metrics.get("sma3_gt_5") else 0.0
    score_lines_total = min(35.0, score_daily_line + score_s60 + score_cluster + score_sma35)

    score_slope = 5.0 if float(sig_60m.get("t5_slope", 0.0) or 0.0) > 0 else 0.0
    return round(score_ret + score_tv + score_lines_total + score_slope, 2)


def _passes_gate_high_filter(sig: Dict[str, Any], gate_high_mode: str) -> bool:
    """급등관문고가선(theme_gate_high) 1.5% 이내 근접 제외 필터."""
    if not gate_high_mode or gate_high_mode == "none":
        return True
    gh = float(sig.get("gate_high_60m", 0.0) or 0.0)
    px = float(sig.get("price", 0.0) or 0.0)
    if gh <= 0 or px <= 0:
        return True
    if gate_high_mode == "veto_ge985":
        return px < gh * 0.985
    if gate_high_mode == "band_pm15":
        return not (gh * 0.985 <= px <= gh * 1.015)
    return True


def simulate_portfolio(
    data_map: Dict[str, Dict[str, Any]],
    row_maps: Dict[str, Dict[Any, Dict[str, Any]]],
    cum_tv_by_code: Dict[str, Dict[Any, float]],
    sorted_timestamps: List[Any],
    daily_lookups: Dict[str, Dict[str, Dict[str, Any]]],
    start_date: Optional[str],
    end_date: Optional[str],
    require_seryek_breakout: bool = True,
    use_daily_cond_gate: bool = False,
    take_profit_pct: float = 0.0,
    min_profit_pct: float = 0.5,
    hard_stop_pct: Optional[float] = None,
    bep_trigger_pct: Optional[float] = None,
    bep_floor_pct: float = 0.4,
    anti_chase_scoring: bool = False,
    gate_high_mode: str = "none",
    max_slots: int = 1,
    slot_budget_pct: float = 99.2,
    one_way_cost_pct: float = 0.15,
    initial_capital: float = 10_000_000.0,
) -> Dict[str, Any]:
    """
    멀티/단일 슬롯 포트폴리오 백테스트 엔진 (Baseline 및 4대 개선안 A/B 검증 공통).
    """
    timeline = [
        ts for ts in sorted_timestamps
        if (not start_date or ts.strftime("%Y%m%d") >= start_date)
        and (not end_date or ts.strftime("%Y%m%d") <= end_date)
    ]
    if not timeline:
        return {"summary": _summarize_trades([], [initial_capital], initial_capital), "exit_reason_breakdown": {}, "trades": []}

    cash = float(initial_capital)
    active_list: List[Dict[str, Any]] = []
    sold_today_date = ""
    sold_today: set[str] = set()
    trades: List[TradeRecord] = []
    equity_curve: List[float] = [initial_capital]
    slip = one_way_cost_pct / 100.0

    for ts in timeline:
        d_str = ts.strftime("%Y%m%d")
        if d_str != sold_today_date:
            sold_today_date = d_str
            sold_today.clear()

        # 1) 보유 중인 포지션 청산 평가
        remaining_active: List[Dict[str, Any]] = []
        closed_count = 0
        for pos in active_list:
            ac = pos["code"]
            sig = row_maps[ac].get(ts)
            if not sig or not sig.get("valid"):
                remaining_active.append(pos)
                continue

            pos["bars_held"] += 1
            live_px = float(sig["price"])
            pos["last_price"] = live_px
            bar_open = float(sig.get("open", live_px) or live_px)
            bar_high = float(sig.get("high", live_px) or live_px)
            bar_low = float(sig.get("low", live_px) or live_px)

            entry_ref_px = pos["raw_entry_price"]
            sell_raw_px = live_px
            should_sell = False
            reason = ""

            # (A) 장중 저가 기반 보수적 스톱 우선 점검 (동일 봉 내 BEP/래치 신규 점화 이전 상태 기준)
            if pos["bep_armed"]:
                bep_px = entry_ref_px * (1.0 + bep_floor_pct / 100.0)
                if bar_low <= bep_px:
                    should_sell = True
                    sell_raw_px = min(bar_open, bep_px)
                    reason = f"본전보호(+{bep_floor_pct:.1f}%) 청산"

            if (not should_sell) and (hard_stop_pct is not None) and (not pos["was_in_profit"]):
                stop_px = entry_ref_px * (1.0 - abs(hard_stop_pct) / 100.0)
                if bar_low <= stop_px:
                    should_sell = True
                    sell_raw_px = min(bar_open, stop_px)
                    reason = f"하드손절(-{abs(hard_stop_pct):.1f}%)"

            # (B) 고가 도달 시 수익 래치(+1.5%/+2.0%) 및 BEP(+1.2%) 점화
            high_ret_pct = ((bar_high - entry_ref_px) / entry_ref_px * 100.0) if entry_ref_px > 0 else 0.0
            if (not should_sell) and (bep_trigger_pct is not None) and (high_ret_pct >= bep_trigger_pct):
                pos["bep_armed"] = True
            # 개선안(하드손절/BEP/래치상향) 활성 시에만 장중 고점 기준 래치 반영 (Baseline은 종가 기준 100% 동일 유지)
            use_intrabar_latch = (hard_stop_pct is not None) or (bep_trigger_pct is not None) or (float(min_profit_pct) != 0.5)
            if use_intrabar_latch and high_ret_pct >= float(min_profit_pct):
                pos["was_in_profit"] = True

            if not should_sell:
                cur_gijun_60m = float(sig.get("gijun_60m", 0.0) or 0.0)
                if pos["ref_gijun_60m"] is None:
                    pos["ref_gijun_60m"] = cur_gijun_60m
                ref_gijun = float(pos["ref_gijun_60m"] or 0.0)

                exit_meta: Dict[str, Any] = {}
                should_sell, reason, updated_above = evaluate_60m_exit(
                    sig,
                    live_price=live_px,
                    was_above_60m_gijun=pos["was_above_60m_gijun"],
                    take_profit_pct=take_profit_pct,
                    entry_price=pos["entry_exec_price"],
                    ref_gijun_60m=ref_gijun,
                    min_profit_pct=min_profit_pct,
                    bep_trigger_pct=0.0,
                    hard_stop_pct=0.0,
                    was_in_profit=pos["was_in_profit"],
                    was_t5_above_t60=pos["was_t5_above_t60"],
                    state_out=exit_meta,
                )
                pos["was_above_60m_gijun"] = updated_above
                pos["was_in_profit"] = bool(exit_meta.get("was_in_profit", False))
                if exit_meta.get("was_t5_above_t60") is not None:
                    pos["was_t5_above_t60"] = exit_meta["was_t5_above_t60"]
                if (not should_sell) and cur_gijun_60m > 0 and (ref_gijun <= 0 or cur_gijun_60m < ref_gijun):
                    pos["ref_gijun_60m"] = cur_gijun_60m

            if should_sell:
                exit_exec_px = sell_raw_px * (1.0 - slip)
                qty = pos["qty"]
                proceeds = qty * exit_exec_px
                cost_basis = qty * pos["entry_exec_price"]
                net_pnl = proceeds - cost_basis
                gross_ret = (sell_raw_px / pos["raw_entry_price"] - 1.0) * 100.0
                net_ret = (exit_exec_px / pos["entry_exec_price"] - 1.0) * 100.0
                cash += proceeds
                trades.append(
                    TradeRecord(
                        code=ac,
                        name=pos["name"],
                        entry_time=pos["entry_time"],
                        exit_time=sig["dt_str"],
                        entry_price=round(pos["raw_entry_price"], 2),
                        exit_price=round(sell_raw_px, 2),
                        qty=qty,
                        gross_ret_pct=round(gross_ret, 3),
                        net_ret_pct=round(net_ret, 3),
                        net_pnl_krw=round(net_pnl, 0),
                        score=pos["score"],
                        reason=reason,
                        bars_held=pos["bars_held"],
                    )
                )
                sold_today.add(ac)
                closed_count += 1
            else:
                remaining_active.append(pos)

        active_list = remaining_active

        # 2) 여유 슬롯 존재 시 신규 진입 탐색 (청산 직후 동일 봉 즉시 재진입 방지 = 실전 봇 run_cycle return 일치)
        open_slots = max(0, max_slots - len(active_list) - closed_count)
        if open_slots > 0:
            active_codes = {p["code"] for p in active_list}
            candidates = []
            for code, bundle in data_map.items():
                if code in sold_today or code in active_codes:
                    continue
                sig = row_maps[code].get(ts)
                if not sig or not sig.get("valid"):
                    continue

                if require_seryek_breakout:
                    ready = bool(sig["is_gc_bull"] and (not sig["dc_sell_signal"]) and sig["is_seryek_entry_ready"])
                else:
                    ready = bool(sig["is_entry_gc_ready"])
                if not ready:
                    continue

                if not _passes_gate_high_filter(sig, gate_high_mode):
                    continue

                day_info = daily_lookups[code].get(d_str)
                if not day_info:
                    continue

                live_px = float(sig["price"])
                cum_eok = float(cum_tv_by_code[code].get(ts, 0.0) or 0.0)
                d_metrics, day_ret_pct = build_point_in_time_daily_metrics(day_info, live_px, cum_eok, ts)

                if use_daily_cond_gate:
                    if (not d_metrics.get("sma3_gt_5", False)) or (day_ret_pct <= 0.0):
                        continue

                if anti_chase_scoring:
                    tot_score = score_60m_entry_candidate_anti_chase(day_ret_pct, d_metrics, sig)
                else:
                    tot_score = float(score_60m_entry_candidate(day_ret_pct, d_metrics, sig, rvp_info=None, now_dt=ts)["total"])

                candidates.append({
                    "code": code,
                    "name": bundle["meta"]["name"],
                    "price": live_px,
                    "sig": sig,
                    "score": tot_score,
                })

            if candidates:
                candidates.sort(key=lambda x: x["score"], reverse=True)
                total_eq_now = cash + sum(p["qty"] * p["last_price"] for p in active_list)
                for w in candidates[:open_slots]:
                    raw_px = w["price"]
                    exec_px = raw_px * (1.0 + slip)
                    if max_slots == 1:
                        budget = cash * (slot_budget_pct / 100.0)
                    else:
                        budget = min(cash * 0.992, total_eq_now * (slot_budget_pct / 100.0))
                    qty = int(budget // exec_px)
                    if qty <= 0:
                        continue
                    cash -= qty * exec_px
                    gijun_60m = float(w["sig"].get("gijun_60m", 0.0) or 0.0)
                    active_list.append({
                        "code": w["code"],
                        "name": w["name"],
                        "raw_entry_price": raw_px,
                        "entry_exec_price": exec_px,
                        "last_price": raw_px,
                        "qty": qty,
                        "entry_time": ts.strftime("%Y-%m-%d %H:%M"),
                        "score": w["score"],
                        "bars_held": 0,
                        "was_above_60m_gijun": bool(gijun_60m > 0 and raw_px >= gijun_60m),
                        "was_in_profit": False,
                        "bep_armed": False,
                        "was_t5_above_t60": bool(w["sig"].get("is_5_60_bull", False)),
                        "ref_gijun_60m": gijun_60m,
                    })

        cur_eq = cash + sum(p["qty"] * float(row_maps[p["code"]].get(ts, {}).get("price", p["last_price"])) for p in active_list)
        equity_curve.append(cur_eq)

    summary = _summarize_trades(trades, equity_curve, initial_capital)
    summary["start_time"] = timeline[0].strftime("%Y-%m-%d %H:%M")
    summary["end_time"] = timeline[-1].strftime("%Y-%m-%d %H:%M")

    by_reason: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        if "하드손절" in t.reason:
            key = "하드손절 캡"
        elif "본전보호" in t.reason:
            key = "본전보호(+0.4%) 청산"
        elif "5-60" in t.reason:
            key = "수익전 5-60 DC 손절"
        elif "60선미돌파" in t.reason:
            key = "60선 미돌파 5-20 DC 손절"
        elif "기준선 상향 변곡" in t.reason:
            key = "60m 기준선 상향 변곡 익절"
        elif "목표 수익률" in t.reason:
            key = "고정 목표 수익률 익절"
        else:
            key = "수익후 5-20 DC 추세청산"
        bucket = by_reason.setdefault(key, {"count": 0, "wins": 0, "rets": []})
        bucket["count"] += 1
        if t.net_ret_pct > 0:
            bucket["wins"] += 1
        bucket["rets"].append(t.net_ret_pct)

    reason_stats = {
        k: {
            "count": v["count"],
            "win_rate_pct": round(v["wins"] / v["count"] * 100.0, 1),
            "avg_ret_pct": round(float(np.mean(v["rets"])), 3),
        }
        for k, v in by_reason.items()
    }

    return {
        "summary": summary,
        "exit_reason_breakdown": reason_stats,
        "trades": [asdict(t) for t in trades],
    }


def simulate_portfolio_1slot(
    data_map: Dict[str, Dict[str, Any]],
    row_maps: Dict[str, Dict[Any, Dict[str, Any]]],
    cum_tv_by_code: Dict[str, Dict[Any, float]],
    sorted_timestamps: List[Any],
    daily_lookups: Dict[str, Dict[str, Dict[str, Any]]],
    start_date: Optional[str],
    end_date: Optional[str],
    require_seryek_breakout: bool,
    use_daily_cond_gate: bool,
    take_profit_pct: float = 0.0,
    min_profit_pct: float = 0.5,
    one_way_cost_pct: float = 0.15,
    max_budget_pct: float = 99.2,
    initial_capital: float = 10_000_000.0,
) -> Dict[str, Any]:
    """기존 1슬롯 시그니처 호환 래퍼."""
    return simulate_portfolio(
        data_map=data_map,
        row_maps=row_maps,
        cum_tv_by_code=cum_tv_by_code,
        sorted_timestamps=sorted_timestamps,
        daily_lookups=daily_lookups,
        start_date=start_date,
        end_date=end_date,
        require_seryek_breakout=require_seryek_breakout,
        use_daily_cond_gate=use_daily_cond_gate,
        take_profit_pct=take_profit_pct,
        min_profit_pct=min_profit_pct,
        max_slots=1,
        slot_budget_pct=max_budget_pct,
        one_way_cost_pct=one_way_cost_pct,
        initial_capital=initial_capital,
    )


def simulate_per_stock_independent(
    data_map: Dict[str, Dict[str, Any]],
    records_by_code: Dict[str, List[Tuple[Any, Dict[str, Any]]]],
    cum_tv_by_code: Dict[str, Dict[Any, float]],
    daily_lookups: Dict[str, Dict[str, Dict[str, Any]]],
    start_date: Optional[str],
    end_date: Optional[str],
    require_seryek_breakout: bool,
    use_daily_cond_gate: bool,
    take_profit_pct: float = 0.0,
    min_profit_pct: float = 0.5,
    one_way_cost_pct: float = 0.15,
) -> Dict[str, Any]:
    """100종목 각각에 대해 동일 60분 로직을 독립 실행해 전수 표본 통계 및 종목별 성과 산출."""
    slip = one_way_cost_pct / 100.0
    all_trades: List[TradeRecord] = []
    stock_rows: List[Dict[str, Any]] = []

    for code, bundle in data_map.items():
        name = bundle["meta"]["name"]
        dlookup = daily_lookups[code]
        cum_s = cum_tv_by_code[code]

        eq = 10_000_000.0
        eq_curve = [eq]
        s_trades: List[TradeRecord] = []
        active: Optional[Dict[str, Any]] = None
        sold_today_date = ""
        sold_today = False

        for ts, sig in records_by_code[code]:
            d_str = sig["date_str"]
            if start_date and d_str < start_date:
                continue
            if end_date and d_str > end_date:
                continue
            if not sig["valid"]:
                continue

            if d_str != sold_today_date:
                sold_today_date = d_str
                sold_today = False

            live_px = float(sig["price"])
            if active is not None:
                active["bars_held"] += 1
                cur_gijun = float(sig["gijun_60m"])
                if active["ref_gijun"] is None:
                    active["ref_gijun"] = cur_gijun
                ref_g = float(active["ref_gijun"] or 0.0)

                meta: Dict[str, Any] = {}
                should_sell, reason, upd_above = evaluate_60m_exit(
                    sig,
                    live_price=live_px,
                    was_above_60m_gijun=active["was_above"],
                    take_profit_pct=take_profit_pct,
                    entry_price=active["exec_entry"],
                    ref_gijun_60m=ref_g,
                    min_profit_pct=min_profit_pct,
                    bep_trigger_pct=0.0,
                    hard_stop_pct=0.0,
                    was_in_profit=active["was_in_profit"],
                    was_t5_above_t60=active["was_5_60"],
                    state_out=meta,
                )
                active["was_above"] = upd_above
                active["was_in_profit"] = bool(meta.get("was_in_profit", False))
                if meta.get("was_t5_above_t60") is not None:
                    active["was_5_60"] = meta["was_t5_above_t60"]
                if (not should_sell) and cur_gijun > 0 and (ref_g <= 0 or cur_gijun < ref_g):
                    active["ref_gijun"] = cur_gijun

                if should_sell:
                    exec_exit = live_px * (1.0 - slip)
                    gross_r = (live_px / active["raw_entry"] - 1.0) * 100.0
                    net_r = (exec_exit / active["exec_entry"] - 1.0) * 100.0
                    pnl = eq * (net_r / 100.0)
                    eq += pnl
                    eq_curve.append(eq)
                    tr = TradeRecord(
                        code=code,
                        name=name,
                        entry_time=active["entry_time"],
                        exit_time=sig["dt_str"],
                        entry_price=round(active["raw_entry"], 2),
                        exit_price=round(live_px, 2),
                        qty=1,
                        gross_ret_pct=round(gross_r, 3),
                        net_ret_pct=round(net_r, 3),
                        net_pnl_krw=round(pnl, 0),
                        score=0.0,
                        reason=reason,
                        bars_held=active["bars_held"],
                    )
                    s_trades.append(tr)
                    all_trades.append(tr)
                    active = None
                    sold_today = True
                continue

            if sold_today:
                continue
            if require_seryek_breakout:
                ready = bool(sig["is_gc_bull"] and (not sig["dc_sell_signal"]) and sig["is_seryek_entry_ready"])
            else:
                ready = bool(sig["is_entry_gc_ready"])
            if not ready:
                continue

            if use_daily_cond_gate:
                dinfo = dlookup.get(d_str)
                if not dinfo:
                    continue
                dm, ret_d = build_point_in_time_daily_metrics(dinfo, live_px, float(cum_s.get(ts, 0.0) or 0.0), ts)
                if (not dm.get("sma3_gt_5", False)) or (ret_d <= 0.0):
                    continue

            gijun_60m = float(sig["gijun_60m"])
            active = {
                "raw_entry": live_px,
                "exec_entry": live_px * (1.0 + slip),
                "entry_time": sig["dt_str"],
                "bars_held": 0,
                "was_above": bool(gijun_60m > 0 and live_px >= gijun_60m),
                "was_in_profit": False,
                "was_5_60": bool(sig["is_5_60_bull"]),
                "ref_gijun": gijun_60m,
            }

        s_sum = _summarize_trades(s_trades, eq_curve, 10_000_000.0)
        stock_rows.append({
            "code": code,
            "name": name,
            "market": bundle["meta"]["market"],
            **s_sum,
        })

    rets = np.array([t.net_ret_pct for t in all_trades], dtype=float) if all_trades else np.array([])
    wins = rets[rets > 0] if len(rets) else np.array([])
    losses = rets[rets <= 0] if len(rets) else np.array([])
    pf = (float(wins.sum()) / float(abs(losses.sum()))) if (len(losses) and abs(losses.sum()) > 1e-9) else (99.99 if len(wins) else 0.0)
    active_stocks = [r for r in stock_rows if r["trade_count"] > 0]
    profitable_stocks = [r for r in active_stocks if r["total_return_pct"] > 0]
    stock_rows_sorted = sorted(active_stocks, key=lambda x: x["total_return_pct"], reverse=True)

    return {
        "aggregate": {
            "stocks_with_trades": len(active_stocks),
            "profitable_stocks": len(profitable_stocks),
            "profitable_stock_ratio_pct": round(len(profitable_stocks) / len(active_stocks) * 100.0, 1) if active_stocks else 0.0,
            "total_trades": len(all_trades),
            "win_rate_pct": round(float(len(wins) / len(all_trades) * 100.0), 2) if all_trades else 0.0,
            "avg_ret_pct": round(float(rets.mean()), 3) if len(rets) else 0.0,
            "median_ret_pct": round(float(np.median(rets)), 3) if len(rets) else 0.0,
            "avg_win_pct": round(float(wins.mean()), 3) if len(wins) else 0.0,
            "avg_loss_pct": round(float(losses.mean()), 3) if len(losses) else 0.0,
            "profit_factor": round(pf, 3),
            "avg_stock_return_pct": round(float(np.mean([r["total_return_pct"] for r in active_stocks])), 2) if active_stocks else 0.0,
            "avg_bars_held": round(float(np.mean([t.bars_held for t in all_trades])), 1) if all_trades else 0.0,
        },
        "top5_stocks": stock_rows_sorted[:5],
        "bottom5_stocks": list(reversed(stock_rows_sorted[-5:])),
    }


AB_REPORT_JSON_PATH = os.path.join(PROJECT_ROOT, ".tmp", "swing_60m_ab_test_100_report.json")


def run_ab_experiments(
    data_map: Dict[str, Dict[str, Any]],
    row_maps: Dict[str, Dict[Any, Dict[str, Any]]],
    cum_tv_by_code: Dict[str, Dict[Any, float]],
    sorted_timestamps: List[Any],
    daily_lookups: Dict[str, Dict[str, Dict[str, Any]]],
    one_way_cost_pct: float = 0.15,
) -> Dict[str, Any]:
    """4가지 개선 조건(개별 + 조합 + 1슬롯 vs 3슬롯) A/B 비교 백테스트."""
    periods = [
        ("2Y", "20240101", None),
        ("6M", "20260605", None),
        ("1M", "20261102", None),
    ]
    configs = [
        # (name, use_gate, hard_stop, min_profit, bep_trig, anti_chase, gate_high_mode, slots, budget_pct)
        ("0_Baseline_1슬롯", False, None, 0.5, None, False, "none", 1, 99.2),
        ("1a_하드손절_-2.5%", False, 2.5, 0.5, None, False, "none", 1, 99.2),
        ("1b_하드손절_-3.0%", False, 3.0, 0.5, None, False, "none", 1, 99.2),
        ("2a_래치1.5%+BEP0.4%", False, None, 1.5, 1.2, False, "none", 1, 99.2),
        ("2b_래치2.0%+BEP0.4%", False, None, 2.0, 1.2, False, "none", 1, 99.2),
        ("3a_억제스코어만", False, None, 0.5, None, True, "none", 1, 99.2),
        ("3b_억제스코어+고가±1.5%", False, None, 0.5, None, True, "band_pm15", 1, 99.2),
        ("3c_억제스코어+고가VETO", False, None, 0.5, None, True, "veto_ge985", 1, 99.2),
        ("4_Baseline_3슬롯(33%)", False, None, 0.5, None, False, "none", 3, 33.0),
        ("C1(-2.5)+2(1.5)+3(±1.5)_1S", False, 2.5, 1.5, 1.2, True, "band_pm15", 1, 99.2),
        ("C1(-3.0)+2(1.5)+3(±1.5)_1S", False, 3.0, 1.5, 1.2, True, "band_pm15", 1, 99.2),
        ("C1(-3.0)+2(2.0)+3(±1.5)_1S", False, 3.0, 2.0, 1.2, True, "band_pm15", 1, 99.2),
        ("C1(-2.5)+2(1.5)+3(±1.5)_3S", False, 2.5, 1.5, 1.2, True, "band_pm15", 3, 33.0),
        ("C1(-3.0)+2(1.5)+3(±1.5)_3S", False, 3.0, 1.5, 1.2, True, "band_pm15", 3, 33.0),
        ("C1(-3.0)+2(2.0)+3(±1.5)_3S", False, 3.0, 2.0, 1.2, True, "band_pm15", 3, 33.0),
        ("C1(-3.0)+2(1.5)+3(VETO)_3S", False, 3.0, 1.5, 1.2, True, "veto_ge985", 3, 33.0),
        ("Live(-4.0/1.5/BEP/±1.5)_2S49", False, 4.0, 1.5, 1.2, False, "band_pm15", 2, 49.0),
        # 폴백게이트(일봉 SMA3>5 & 상승) 비교군
        ("FG_Baseline_1슬롯", True, None, 0.5, None, False, "none", 1, 99.2),
        ("FG_Baseline_3슬롯", True, None, 0.5, None, False, "none", 3, 33.0),
        ("FG_C(-3.0/1.5/±1.5)_1S", True, 3.0, 1.5, 1.2, True, "band_pm15", 1, 99.2),
        ("FG_C(-3.0/1.5/±1.5)_3S", True, 3.0, 1.5, 1.2, True, "band_pm15", 3, 33.0),
        ("FG_C(-3.0/2.0/VETO)_3S", True, 3.0, 2.0, 1.2, True, "veto_ge985", 3, 33.0),
        ("FG_Live(-4.0/1.5/BEP/±1.5)_2S49", True, 4.0, 1.5, 1.2, False, "band_pm15", 2, 49.0),
    ]

    results: Dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "valid_stocks": len(data_map),
        "one_way_cost_pct": one_way_cost_pct,
        "round_trip_cost_pct": round(one_way_cost_pct * 2.0, 3),
        "configs": {},
    }

    print("\n" + "=" * 116, flush=True)
    print(f" 4대 개선안 A/B 백테스트 ({len(data_map)}종목 캐시 | 방식A 60m세력선돌파 | 왕복비용 {one_way_cost_pct*2:.2f}%)", flush=True)
    print("=" * 116, flush=True)

    for cname, use_g, hstop, mprof, bep_t, anti_c, gh_mode, slots, b_pct in configs:
        row_out: Dict[str, Any] = {}
        parts = []
        for p_label, s_dt, e_dt in periods:
            res = simulate_portfolio(
                data_map=data_map,
                row_maps=row_maps,
                cum_tv_by_code=cum_tv_by_code,
                sorted_timestamps=sorted_timestamps,
                daily_lookups=daily_lookups,
                start_date=s_dt,
                end_date=e_dt,
                require_seryek_breakout=True,
                use_daily_cond_gate=use_g,
                take_profit_pct=0.0,
                min_profit_pct=mprof,
                hard_stop_pct=hstop,
                bep_trigger_pct=bep_t,
                bep_floor_pct=0.4,
                anti_chase_scoring=anti_c,
                gate_high_mode=gh_mode,
                max_slots=slots,
                slot_budget_pct=b_pct,
                one_way_cost_pct=one_way_cost_pct,
            )
            s = res["summary"]
            row_out[p_label] = {
                "summary": s,
                "exit_reason_breakdown": res["exit_reason_breakdown"],
            }
            parts.append(
                f"{p_label}:{s['total_return_pct']:+6.1f}%({s['trade_count']:3d}회/{s['win_rate_pct']:4.1f}%/PF{s['profit_factor']:4.2f}/MDD{s['mdd_pct']:5.1f}%)"
            )
        results["configs"][cname] = row_out
        print(f"[{cname:26s}] " + " | ".join(parts), flush=True)

    with open(AB_REPORT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"\n[A/B 리포트 저장 완료] {AB_REPORT_JSON_PATH}", flush=True)
    return results


def run_final_live_verification(
    data_map: Dict[str, Dict[str, Any]],
    row_maps: Dict[str, Dict[Any, Dict[str, Any]]],
    cum_tv_by_code: Dict[str, Dict[Any, float]],
    sorted_timestamps: List[Any],
    daily_lookups: Dict[str, Dict[str, Dict[str, Any]]],
    one_way_cost_pct: float = 0.15,
) -> Dict[str, Any]:
    """실전 반영 파라미터(-4.0% 하드손절, +1.5% 래치, +1.2%->+0.4% BEP, ±1.5% 고가선 회피, 2슬롯 49%) 100종목 최종 검증."""
    periods = [
        ("2Y", "20240101", None),
        ("6M", "20260605", None),
        ("1M", "20261102", None),
    ]
    configs = [
        ("Baseline_1S_99.2%", False, None, 0.5, None, False, "none", 1, 99.2),
        ("Baseline_2S_49.0%", False, None, 0.5, None, False, "none", 2, 49.0),
        ("Live(-4.0/1.5/BEP/±1.5)_1S", False, 4.0, 1.5, 1.2, False, "band_pm15", 1, 99.2),
        ("Live(-4.0/1.5/BEP/±1.5)_2S49", False, 4.0, 1.5, 1.2, False, "band_pm15", 2, 49.0),
        ("Live+억제스코어_2S49", False, 4.0, 1.5, 1.2, True, "band_pm15", 2, 49.0),
        ("FG_Baseline_1S_99.2%", True, None, 0.5, None, False, "none", 1, 99.2),
        ("FG_Baseline_2S_49.0%", True, None, 0.5, None, False, "none", 2, 49.0),
        ("FG_Live(-4.0/1.5/BEP/±1.5)_2S49", True, 4.0, 1.5, 1.2, False, "band_pm15", 2, 49.0),
        ("FG_Live+억제스코어_2S49", True, 4.0, 1.5, 1.2, True, "band_pm15", 2, 49.0),
    ]

    out_path = os.path.join(PROJECT_ROOT, ".tmp", "swing_60m_final_live_report.json")
    results: Dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "valid_stocks": len(data_map),
        "one_way_cost_pct": one_way_cost_pct,
        "round_trip_cost_pct": round(one_way_cost_pct * 2.0, 3),
        "configs": {},
    }

    print("\n" + "=" * 116, flush=True)
    print(
        f" 실전 반영 파라미터 최종 백테스트 ({len(data_map)}종목 캐시 | -4.0%캡 / +1.5%래치 / +1.2%→+0.4%BEP / ±1.5%밴드 / 2슬롯 49%)",
        flush=True,
    )
    print("=" * 116, flush=True)

    for cname, use_g, hstop, mprof, bep_t, anti_c, gh_mode, slots, b_pct in configs:
        row_out: Dict[str, Any] = {}
        parts = []
        for p_label, s_dt, e_dt in periods:
            res = simulate_portfolio(
                data_map=data_map,
                row_maps=row_maps,
                cum_tv_by_code=cum_tv_by_code,
                sorted_timestamps=sorted_timestamps,
                daily_lookups=daily_lookups,
                start_date=s_dt,
                end_date=e_dt,
                require_seryek_breakout=True,
                use_daily_cond_gate=use_g,
                take_profit_pct=0.0,
                min_profit_pct=mprof,
                hard_stop_pct=hstop,
                bep_trigger_pct=bep_t,
                bep_floor_pct=0.4,
                anti_chase_scoring=anti_c,
                gate_high_mode=gh_mode,
                max_slots=slots,
                slot_budget_pct=b_pct,
                one_way_cost_pct=one_way_cost_pct,
            )
            s = res["summary"]
            row_out[p_label] = {
                "summary": s,
                "exit_reason_breakdown": res["exit_reason_breakdown"],
            }
            parts.append(
                f"{p_label}:{s['total_return_pct']:+6.1f}%({s['trade_count']:3d}회/{s['win_rate_pct']:4.1f}%/PF{s['profit_factor']:4.2f}/MDD{s['mdd_pct']:5.1f}%)"
            )
        results["configs"][cname] = row_out
        print(f"[{cname:30s}] " + " | ".join(parts), flush=True)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"\n[최종 실전파라미터 리포트 저장 완료] {out_path}", flush=True)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="100종목(Traiding.csv) 60분 매매로직 백테스트")
    parser.add_argument("--refresh", action="store_true", help="Yahoo Finance 데이터 강제 재다운로드")
    parser.add_argument("--cost-pct", type=float, default=0.15, help="편도 거래비용+슬리피지(%%, 기본 0.15 -> 왕복 0.30%%)")
    parser.add_argument("--ab-test", action="store_true", help="4대 개선안 A/B 비교 백테스트 실행")
    parser.add_argument("--final-live", action="store_true", help="실전 반영 최종 파라미터(2슬롯 49%%, -4.0%%캡 등) 확인 백테스트")
    args = parser.parse_args()

    universe = load_selected_100_universe()
    print(f"[유니버스 로드] {len(universe)}종목 ({universe[0]['code']} {universe[0]['name']} 외)")

    data_map, missing = fetch_and_cache_universe(universe, refresh=args.refresh)
    if not data_map:
        raise RuntimeError("유효한 주가 데이터가 없습니다.")

    t0 = time.time()
    precomp_60m = {c: precompute_60m_signal_table(b["df_60m"]) for c, b in data_map.items()}
    daily_lookups = {c: precompute_daily_lookup(b["df_daily"]) for c, b in data_map.items()}
    print(f"[지표 사전계산 완료] {len(data_map)}종목 ({time.time() - t0:.1f}s)")

    verify_signal_table_parity(data_map, precomp_60m, daily_lookups)

    # 고속 순회를 위해 전 종목 시그널/누적거래대금 구조 사전 생성
    row_maps: Dict[str, Dict[Any, Dict[str, Any]]] = {}
    records_by_code: Dict[str, List[Tuple[Any, Dict[str, Any]]]] = {}
    cum_tv_by_code: Dict[str, Dict[Any, float]] = {}
    all_ts_set = set()

    for code, bundle in data_map.items():
        df60 = bundle["df_60m"]
        sig_df = precomp_60m[code]
        ts_list = list(sig_df.index)
        recs = sig_df.to_dict("records")
        pairs: List[Tuple[Any, Dict[str, Any]]] = []
        rmap: Dict[Any, Dict[str, Any]] = {}
        for ts, rec in zip(ts_list, recs):
            rec["date_str"] = ts.strftime("%Y%m%d")
            rec["dt_str"] = ts.strftime("%Y-%m-%d %H:%M")
            pairs.append((ts, rec))
            rmap[ts] = rec
            if rec["valid"]:
                all_ts_set.add(ts)
        row_maps[code] = rmap
        records_by_code[code] = pairs

        bar_tv_eok = (df60["close"] * df60["volume"]) / 1e8
        day_keys = df60.index.strftime("%Y%m%d")
        cum_tv_by_code[code] = dict(zip(df60.index, bar_tv_eok.groupby(day_keys).cumsum()))

    sorted_timestamps = sorted(all_ts_set)

    if args.ab_test:
        run_ab_experiments(
            data_map=data_map,
            row_maps=row_maps,
            cum_tv_by_code=cum_tv_by_code,
            sorted_timestamps=sorted_timestamps,
            daily_lookups=daily_lookups,
            one_way_cost_pct=args.cost_pct,
        )
        return

    if args.final_live:
        run_final_live_verification(
            data_map=data_map,
            row_maps=row_maps,
            cum_tv_by_code=cum_tv_by_code,
            sorted_timestamps=sorted_timestamps,
            daily_lookups=daily_lookups,
            one_way_cost_pct=args.cost_pct,
        )
        return

    scenarios = [
        ("A_노게이트_2년", "20240101", None, True, False, 0.0),
        ("A_폴백게이트_2년", "20240101", None, True, True, 0.0),
        ("B_단독GC_노게이트_2년", "20240101", None, False, False, 0.0),
        ("B_단독GC_폴백게이트_2년", "20240101", None, False, True, 0.0),
        ("A_폴백게이트_6개월", "20260605", None, True, True, 0.0),
        ("B_단독GC_폴백게이트_6개월", "20260605", None, False, True, 0.0),
        ("A_노게이트_최근1개월", "20261102", None, True, False, 0.0),
        ("A_폴백게이트_최근1개월", "20261102", None, True, True, 0.0),
        ("B_단독GC_폴백게이트_최근1개월", "20261102", None, False, True, 0.0),
    ]

    report: Dict[str, Any] = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "universe_total": len(universe),
        "valid_stocks": len(data_map),
        "missing_stocks": missing,
        "one_way_cost_pct": args.cost_pct,
        "round_trip_cost_pct": round(args.cost_pct * 2.0, 3),
        "scenarios": {},
    }

    print("\n" + "=" * 95, flush=True)
    print(f" 60분 매매로직 백테스트 결과 ({len(data_map)}종목 | 편도비용 {args.cost_pct:.2f}% / 왕복 {args.cost_pct*2:.2f}%)", flush=True)
    print("=" * 95, flush=True)

    for label, s_dt, e_dt, req_seryek, use_gate, tp in scenarios:
        p_res = simulate_portfolio_1slot(
            data_map, row_maps, cum_tv_by_code, sorted_timestamps, daily_lookups,
            start_date=s_dt, end_date=e_dt,
            require_seryek_breakout=req_seryek,
            use_daily_cond_gate=use_gate,
            take_profit_pct=tp,
            one_way_cost_pct=args.cost_pct,
        )
        i_res = simulate_per_stock_independent(
            data_map, records_by_code, cum_tv_by_code, daily_lookups,
            start_date=s_dt, end_date=e_dt,
            require_seryek_breakout=req_seryek,
            use_daily_cond_gate=use_gate,
            take_profit_pct=tp,
            one_way_cost_pct=args.cost_pct,
        )
        # 무비용(0%) 비교치
        p_res_gross = simulate_portfolio_1slot(
            data_map, row_maps, cum_tv_by_code, sorted_timestamps, daily_lookups,
            start_date=s_dt, end_date=e_dt,
            require_seryek_breakout=req_seryek,
            use_daily_cond_gate=use_gate,
            take_profit_pct=tp,
            one_way_cost_pct=0.0,
        )

        report["scenarios"][label] = {
            "portfolio_1slot_net": p_res["summary"],
            "portfolio_1slot_gross": p_res_gross["summary"],
            "exit_reason_breakdown": p_res["exit_reason_breakdown"],
            "recent_trades": p_res["trades"][-10:],
            "per_stock_independent": i_res,
        }

        ps = p_res["summary"]
        pg = p_res_gross["summary"]
        isum = i_res["aggregate"]
        print(
            f"[{label:22s}] "
            f"1슬롯(순): 수익 {ps['total_return_pct']:+7.2f}% (무비용 {pg['total_return_pct']:+7.2f}%) | "
            f"{ps['trade_count']:3d}회 승률 {ps['win_rate_pct']:5.1f}% PF {ps['profit_factor']:4.2f} MDD {ps['mdd_pct']:6.2f}% | "
            f"전수({isum['total_trades']:4d}건): 승률 {isum['win_rate_pct']:5.1f}% 평균 {isum['avg_ret_pct']:+.2f}% PF {isum['profit_factor']:4.2f}",
            flush=True,
        )

    os.makedirs(os.path.dirname(REPORT_JSON_PATH), exist_ok=True)
    with open(REPORT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"\n[리포트 저장 완료] {REPORT_JSON_PATH}")


if __name__ == "__main__":
    main()
