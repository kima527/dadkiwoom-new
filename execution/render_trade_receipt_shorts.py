# -*- coding: utf-8 -*-
"""
1080x1920 세로형 쇼츠(9:16) 자동 영상 · TTS 음성 · SFX · 자막 렌더러.

AI 쇼츠 전문가 패널 설계(safe-zone, Beat 1~5 모션그래픽, Edge-TTS WordBoundary,
3-Tier 문구 정렬 + 에너지 밸리 스내핑, 2-Pass -14 LUFS 마스터링, FFmpeg rawvideo 파이프)를
단일 결정론적 파이프라인으로 구현합니다.

사용 예:
    python execution/render_trade_receipt_shorts.py --receipt .tmp/trade_receipt_20261208.json
    python execution/render_trade_receipt_shorts.py --receipt .tmp/trade_receipt_20261208.json --out-copy D:\\DailyQuant\\Cafe24_DryRun_Receipt_Shorts_20261208.mp4
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30
SAMPLE_RATE = 48000

DEFAULT_VOICE = "ko-KR-InJoonNeural"
DEFAULT_RATE = "+10%"
DEFAULT_PITCH = "+2Hz"

_WIN_NO_WINDOW: Dict[str, Any] = (
    {"creationflags": subprocess.CREATE_NO_WINDOW}
    if sys.platform.startswith("win") and hasattr(subprocess, "CREATE_NO_WINDOW")
    else {}
)

# ──────────────────────────────────────────────────────────────────────
# 폰트 로드 및 캐시
# ──────────────────────────────────────────────────────────────────────

_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\NotoSansKR-VF.ttf",
    r"C:\Windows\Fonts\malgunbd.ttf",
    r"C:\Windows\Fonts\malgun.ttf",
    r"C:\Windows\Fonts\gulim.ttc",
]


class FontBank:
    """NotoSansKR-VF 가변 웨이트 + 맑은고딕 fallback 폰트 캐시."""

    def __init__(self) -> None:
        self._cache: Dict[Tuple[int, int], ImageFont.FreeTypeFont] = {}
        self._font_path: Optional[str] = next((p for p in _FONT_CANDIDATES if os.path.exists(p)), None)
        self._is_vf = bool(self._font_path and self._font_path.lower().endswith("-vf.ttf"))

    def get(self, size: int, weight: int = 700) -> ImageFont.FreeTypeFont:
        key = (int(size), int(weight))
        if key in self._cache:
            return self._cache[key]
        if self._font_path is None:
            font = ImageFont.load_default()
            self._cache[key] = font  # type: ignore[assignment]
            return font  # type: ignore[return-value]

        path = self._font_path
        if not self._is_vf and weight < 600 and os.path.exists(r"C:\Windows\Fonts\malgun.ttf"):
            path = r"C:\Windows\Fonts\malgun.ttf"
        font = ImageFont.truetype(path, int(size))
        if self._is_vf and hasattr(font, "set_variation_by_axes"):
            try:
                font.set_variation_by_axes([int(weight)])
            except Exception:
                pass
        self._cache[key] = font
        return font


FONTS = FontBank()


# ──────────────────────────────────────────────────────────────────────
# FFmpeg / 수학 유틸리티
# ──────────────────────────────────────────────────────────────────────

def _which_ffmpeg(bin_name: str = "ffmpeg") -> str:
    found = shutil.which(bin_name)
    if found:
        return found
    return bin_name


def _ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def _ease_out_back(t: float, s: float = 1.70158) -> float:
    t = max(0.0, min(1.0, t))
    t1 = t - 1.0
    return 1.0 + (s + 1.0) * (t1 ** 3) + s * (t1 ** 2)


def _clamp01(t: float) -> float:
    return max(0.0, min(1.0, t))


# ──────────────────────────────────────────────────────────────────────
# 오디오 · Edge-TTS · WSOLA · SFX · 2-Pass Loudnorm
# ──────────────────────────────────────────────────────────────────────

def _decode_audio_to_mono_f32(audio_path: str, sr: int = SAMPLE_RATE) -> np.ndarray:
    cmd = [
        _which_ffmpeg("ffmpeg"), "-y", "-v", "error",
        "-i", audio_path, "-ac", "1", "-ar", str(sr),
        "-f", "s16le", "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, check=True, **_WIN_NO_WINDOW)
    pcm = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    return pcm


def _write_wav_f32(path: str, audio: np.ndarray, sr: int = SAMPLE_RATE) -> None:
    arr = np.clip(audio, -1.0, 1.0)
    if arr.ndim == 1:
        channels = 1
        interleaved = (arr * 32767.0).astype(np.int16)
    else:
        # shape (N, C)
        channels = arr.shape[1]
        interleaved = (arr * 32767.0).astype(np.int16).reshape(-1)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(interleaved.tobytes())


def _trim_silence_pcm(
    pcm: np.ndarray,
    sr: int = SAMPLE_RATE,
    thresh_db: float = -45.0,
    head_pad_ms: float = 60.0,
    tail_pad_ms: float = 80.0,
) -> Tuple[np.ndarray, float]:
    """앞뒤 무음(-45dBFS 이하)을 트리밍하고 (trimmed_pcm, head_trim_sec) 반환."""
    if pcm.size == 0:
        return pcm, 0.0
    thresh = 10.0 ** (thresh_db / 20.0)
    win = max(1, int(sr * 0.01))
    n_frames = max(1, len(pcm) // win)
    reshaped = np.abs(pcm[: n_frames * win]).reshape(n_frames, win)
    env = reshaped.max(axis=1)
    active = np.where(env >= thresh)[0]
    if active.size == 0:
        return pcm, 0.0
    s_idx = max(0, int(active[0] * win) - int(sr * head_pad_ms / 1000.0))
    e_idx = min(len(pcm), int((active[-1] + 1) * win) + int(sr * tail_pad_ms / 1000.0))
    return pcm[s_idx:e_idx].copy(), s_idx / float(sr)


def _apply_atempo_wav(src_wav: str, dst_wav: str, factor: float) -> None:
    cmd = [
        _which_ffmpeg("ffmpeg"), "-y", "-v", "error",
        "-i", src_wav,
        "-af", f"atempo={factor:.5f}",
        "-ar", str(SAMPLE_RATE), "-ac", "1",
        dst_wav,
    ]
    subprocess.run(cmd, check=True, capture_output=True, **_WIN_NO_WINDOW)


async def _synthesize_edge_tts_beat(
    text: str,
    mp3_path: str,
    voice: str,
    rate: str,
    pitch: str,
) -> List[Dict[str, Any]]:
    import edge_tts

    boundaries: List[Dict[str, Any]] = []
    comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, boundary="WordBoundary")
    with open(mp3_path, "wb") as fp:
        async for chunk in comm.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                fp.write(chunk["data"])
            elif ctype == "WordBoundary":
                boundaries.append({
                    "offset_s": float(chunk.get("offset", 0)) / 10_000_000.0,
                    "duration_s": float(chunk.get("duration", 0)) / 10_000_000.0,
                    "text": str(chunk.get("text", "")),
                })
    return boundaries


def _synth_offline_beat_pcm(text: str, duration_s: float, sr: int = SAMPLE_RATE) -> Tuple[np.ndarray, List[Dict[str, Any]]]:
    """--no-tts / 테스트용 결정론적 합성 오디오 및 균등 단어 경계."""
    n_samples = max(sr // 4, int(round(duration_s * sr)))
    t = np.arange(n_samples, dtype=np.float32) / float(sr)
    # 말 리듬과 유사한 부드러운 엔벨로프 + 2중 음조 톤 (loudnorm 테스트에도 유효)
    words = [w for w in re.split(r"\s+", text.strip()) if w] or ["음성"]
    env = np.full(n_samples, 0.05, dtype=np.float32)
    bounds: List[Dict[str, Any]] = []
    word_dur = duration_s / float(len(words))
    for i, w in enumerate(words):
        ws = i * word_dur
        we = min(duration_s, (i + 1) * word_dur)
        bounds.append({"offset_s": ws, "duration_s": max(0.05, we - ws), "text": w})
        s0 = int(ws * sr)
        s1 = min(n_samples, int((ws + word_dur * 0.78) * sr))
        if s1 > s0:
            local = np.sin(np.linspace(0, np.pi, s1 - s0, dtype=np.float32))
            env[s0:s1] += 0.25 * local
    pcm = (0.65 * np.sin(2.0 * np.pi * 195.0 * t) + 0.35 * np.sin(2.0 * np.pi * 390.0 * t)) * env
    return pcm.astype(np.float32), bounds


def _snap_to_energy_valley(
    pcm: np.ndarray,
    candidate_s: float,
    min_s: float,
    max_s: float,
    window_ms: float = 60.0,
    sr: int = SAMPLE_RATE,
) -> float:
    if pcm.size == 0 or max_s <= min_s:
        return max(min_s, min(max_s, candidate_s))
    win_half = window_ms / 1000.0
    lo_s = max(min_s, candidate_s - win_half)
    hi_s = min(max_s, candidate_s + win_half)
    if hi_s <= lo_s:
        return candidate_s
    step_samples = max(1, int(sr * 0.01))
    s_lo = max(0, int(lo_s * sr))
    s_hi = min(len(pcm), int(hi_s * sr))
    if s_hi - s_lo <= step_samples:
        return candidate_s
    best_t = candidate_s
    best_rms = float("inf")
    for idx in range(s_lo, s_hi - step_samples + 1, step_samples):
        seg = pcm[idx : idx + step_samples]
        rms = float(np.sqrt(np.mean(seg * seg)))
        if rms < best_rms:
            best_rms = rms
            best_t = (idx + step_samples * 0.5) / float(sr)
    return max(min_s, min(max_s, best_t))


def _align_clauses_to_beat(
    clauses: List[Dict[str, Any]],
    word_bounds: List[Dict[str, Any]],
    beat_pcm: np.ndarray,
    beat_start_s: float,
    beat_dur_s: float,
) -> List[Dict[str, Any]]:
    """3-Tier 정렬 (WordBoundary 단어 수 매핑 -> 글자 수 비율 fallback) + ±60ms 에너지 밸리 스냅."""
    if not clauses:
        return []
    n_c = len(clauses)
    total_word_budget = sum(max(1, int(c.get("tts_words", 0) or len(c["display"].split()))) for c in clauses)

    # 내부 컷 위치 (0 .. n_c) [beat-relative seconds]
    cuts = [0.0] * (n_c + 1)
    cuts[0] = 0.0
    cuts[n_c] = beat_dur_s

    use_wb = len(word_bounds) >= max(n_c, int(round(total_word_budget * 0.65)))
    if use_wb and len(word_bounds) > 1:
        cum_words = 0
        for i in range(1, n_c):
            cum_words += max(1, int(clauses[i - 1].get("tts_words", 0) or len(clauses[i - 1]["display"].split())))
            # proportional mapping onto actual word_bounds length
            mapped_idx = int(round((cum_words / float(max(1, total_word_budget))) * len(word_bounds)))
            mapped_idx = max(1, min(len(word_bounds) - 1, mapped_idx))
            raw_t = float(word_bounds[mapped_idx]["offset_s"])
            min_t = cuts[i - 1] + 0.45
            max_t = beat_dur_s - 0.45 * (n_c - i)
            snapped = _snap_to_energy_valley(beat_pcm, raw_t, min_t, max(min_t, max_t))
            cuts[i] = max(min_t, min(max(min_t, max_t), snapped))
    else:
        weights = [max(4, len(c["display"].replace("\n", ""))) for c in clauses]
        w_sum = float(sum(weights))
        acc = 0.0
        for i in range(1, n_c):
            acc += weights[i - 1]
            raw_t = beat_dur_s * (acc / w_sum)
            min_t = cuts[i - 1] + 0.45
            max_t = beat_dur_s - 0.45 * (n_c - i)
            snapped = _snap_to_energy_valley(beat_pcm, raw_t, min_t, max(min_t, max_t))
            cuts[i] = max(min_t, min(max(min_t, max_t), snapped))

    out: List[Dict[str, Any]] = []
    for i, cl in enumerate(clauses):
        s_abs = round(beat_start_s + cuts[i], 3)
        e_abs = round(beat_start_s + cuts[i + 1], 3)
        item = {
            "display": cl["display"],
            "highlight": cl.get("highlight", ""),
            "start": s_abs,
            "end": max(s_abs + 0.35, e_abs),
        }
        if cl.get("event"):
            item["event"] = cl["event"]
        out.append(item)
    return out


# ──────────────────────────────────────────────────────────────────────
# 순수 NumPy SFX 합성
# ──────────────────────────────────────────────────────────────────────

def _tone(freqs: List[float], step_s: float, sr: int = SAMPLE_RATE, amp: float = 0.12, wave_type: str = "sine") -> np.ndarray:
    chunks: List[np.ndarray] = []
    n = max(1, int(step_s * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    env = np.exp(-5.0 * t / max(0.05, step_s)).astype(np.float32)
    attack = min(n, int(0.008 * sr))
    if attack > 0:
        env[:attack] *= np.linspace(0.0, 1.0, attack, dtype=np.float32)
    for f in freqs:
        if wave_type == "tri":
            sig = 2.0 * np.abs(2.0 * (t * f - np.floor(t * f + 0.5))) - 1.0
        else:
            sig = np.sin(2.0 * np.pi * f * t)
        chunks.append((sig * env * amp).astype(np.float32))
    return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)


def _synth_sfx_event(event_name: str, sr: int = SAMPLE_RATE) -> np.ndarray:
    ev = str(event_name or "").upper()
    if ev == "TICKER_REVEAL":
        return _tone([523.25, 783.99], 0.11, sr, 0.14)
    if ev == "VOLUME_SPIKE":
        return _tone([659.25, 880.0, 1046.5], 0.065, sr, 0.12)
    if ev == "ORDERFLOW_SURGE":
        return _tone([783.99, 1046.5], 0.08, sr, 0.13)
    if ev == "BUY_FILL":
        return _tone([523.25, 659.25, 783.99], 0.075, sr, 0.15)
    if ev == "SELL_FILL":
        return _tone([783.99, 987.77, 1174.66], 0.085, sr, 0.15)
    if ev == "RECEIPT_STAMP":
        n = int(0.14 * sr)
        t = np.arange(n, dtype=np.float32) / float(sr)
        thump = np.sin(2.0 * np.pi * (140.0 * np.exp(-22.0 * t)) * t) * np.exp(-24.0 * t)
        rng = np.random.default_rng(42)
        click = rng.normal(0.0, 0.08, n).astype(np.float32) * np.exp(-60.0 * t)
        return (thump * 0.22 + click).astype(np.float32)
    if ev == "MISSED_SHAKE":
        return _tone([220.0, 185.0], 0.11, sr, 0.13, wave_type="tri")
    if ev == "PATCH_LOCK":
        return _tone([587.33, 880.0, 1174.66], 0.08, sr, 0.14)
    if ev == "CTA_DROP":
        return _tone([659.25, 987.77], 0.12, sr, 0.14)
    return _tone([440.0], 0.06, sr, 0.08)


def _apply_2pass_loudnorm(src_wav: str, dst_wav: str) -> None:
    ff = _which_ffmpeg("ffmpeg")
    cmd1 = [
        ff, "-y", "-i", src_wav,
        "-af", "loudnorm=I=-14:TP=-1.5:LRA=7:print_format=json",
        "-f", "null", "NUL" if os.name == "nt" else "/dev/null",
    ]
    res1 = subprocess.run(cmd1, capture_output=True, text=True, encoding="utf-8", errors="replace", **_WIN_NO_WINDOW)
    stderr_txt = res1.stderr or ""
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr_txt, re.DOTALL)
    stats = None
    if m:
        try:
            stats = json.loads(m.group(0))
        except Exception:
            stats = None
    valid_linear = (
        stats is not None
        and all(k in stats for k in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset"))
        and "-inf" not in str(stats.get("input_i", "")).lower()
    )
    if valid_linear and stats is not None:
        af = (
            f"loudnorm=I=-14:TP=-1.5:LRA=7:linear=true:"
            f"measured_I={stats['input_i']}:measured_TP={stats['input_tp']}:"
            f"measured_LRA={stats['input_lra']}:measured_thresh={stats['input_thresh']}:"
            f"offset={stats['target_offset']}"
        )
    else:
        af = "loudnorm=I=-14:TP=-1.5:LRA=7"
    cmd2 = [
        ff, "-y", "-v", "error", "-i", src_wav,
        "-af", af, "-ar", str(SAMPLE_RATE), "-ac", "2", dst_wav,
    ]
    subprocess.run(cmd2, check=True, capture_output=True, **_WIN_NO_WINDOW)


def build_audio_and_timeline(
    receipt_payload: Dict[str, Any],
    work_dir: str,
    voice: str = DEFAULT_VOICE,
    rate: str = DEFAULT_RATE,
    pitch: str = DEFAULT_PITCH,
    no_tts: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """5개 Beat 음성을 합성·정렬·SFX 믹싱하고 마스터링 WAV 및 timeline.json 생성."""
    os.makedirs(work_dir, exist_ok=True)
    beats = receipt_payload["beats"]
    beat_entries: List[Dict[str, Any]] = []
    beat_pcms: List[np.ndarray] = []

    cursor_s = 0.0
    for beat in beats:
        bid = beat["id"]
        budget = float(beat.get("target_budget", 6.0))
        gap_after = float(beat.get("gap_after", 0.22))
        text = str(beat.get("tts_text", "")).strip() or beat.get("name", bid)

        if not no_tts:
            try:
                mp3_path = os.path.join(work_dir, f"{bid}.mp3")
                wbounds = asyncio.run(_synthesize_edge_tts_beat(text, mp3_path, voice, rate, pitch))
                raw_pcm = _decode_audio_to_mono_f32(mp3_path)
            except Exception as exc:
                print(f"[경고] Edge-TTS 실패({bid}: {exc}) -> 오프라인 합성 fallback")
                raw_pcm, wbounds = _synth_offline_beat_pcm(text, budget)
        else:
            raw_pcm, wbounds = _synth_offline_beat_pcm(text, budget)

        trimmed, head_trim_s = _trim_silence_pcm(raw_pcm)
        for wb in wbounds:
            wb["offset_s"] = max(0.0, float(wb["offset_s"]) - head_trim_s)

        dur = len(trimmed) / float(SAMPLE_RATE)
        factor = dur / max(0.5, budget)
        if factor > 1.03 or factor < 0.97:
            clamped_factor = max(0.92, min(1.20, factor))
            if abs(clamped_factor - 1.0) >= 0.025 and not no_tts:
                w_in = os.path.join(work_dir, f"{bid}_trim.wav")
                w_out = os.path.join(work_dir, f"{bid}_adj.wav")
                _write_wav_f32(w_in, trimmed)
                try:
                    _apply_atempo_wav(w_in, w_out, clamped_factor)
                    trimmed = _decode_audio_to_mono_f32(w_out)
                    for wb in wbounds:
                        wb["offset_s"] /= clamped_factor
                        wb["duration_s"] /= clamped_factor
                except Exception:
                    pass

        beat_dur = len(trimmed) / float(SAMPLE_RATE)
        beat_start = round(cursor_s, 3)
        beat_end = round(beat_start + beat_dur, 3)
        aligned_clauses = _align_clauses_to_beat(
            beat.get("clauses", []),
            wbounds,
            trimmed,
            beat_start,
            beat_dur,
        )
        events = {}
        for cl in aligned_clauses:
            if cl.get("event"):
                events[str(cl["event"])] = float(cl["start"])

        beat_entries.append({
            "id": bid,
            "name": beat.get("name", bid),
            "start": beat_start,
            "end": beat_end,
            "duration": round(beat_dur, 3),
            "gap_after": gap_after,
            "clauses": aligned_clauses,
            "events": events,
            "screen_labels": beat.get("screen_labels", {}),
        })
        beat_pcms.append(trimmed)
        cursor_s = beat_end + gap_after

    total_duration = round(max(1.0, cursor_s), 3)
    n_total = int(math.ceil(total_duration * SAMPLE_RATE))

    voice_track = np.zeros(n_total, dtype=np.float32)
    sfx_track = np.zeros(n_total, dtype=np.float32)
    for b_info, b_pcm in zip(beat_entries, beat_pcms):
        s_idx = int(round(b_info["start"] * SAMPLE_RATE))
        e_idx = min(n_total, s_idx + len(b_pcm))
        if e_idx > s_idx:
            voice_track[s_idx:e_idx] += b_pcm[: e_idx - s_idx]

        # Beat 전환 틱 SFX
        trans_sfx = _tone([540.0], 0.045, SAMPLE_RATE, 0.08)
        t_idx = max(0, s_idx)
        te_idx = min(n_total, t_idx + len(trans_sfx))
        if te_idx > t_idx:
            sfx_track[t_idx:te_idx] += trans_sfx[: te_idx - t_idx]

        # 이벤트별 SFX 삽입
        for ev_name, ev_time in b_info["events"].items():
            ev_wav = _synth_sfx_event(ev_name)
            ev_s = int(round(ev_time * SAMPLE_RATE))
            ev_e = min(n_total, ev_s + len(ev_wav))
            if ev_e > ev_s:
                sfx_track[ev_s:ev_e] += ev_wav[: ev_e - ev_s]

    # 은은한 퀀트 펄스 배경 (매우 약함 -36dB)
    t_arr = np.arange(n_total, dtype=np.float32) / float(SAMPLE_RATE)
    ambient = (0.012 * np.sin(2.0 * np.pi * 65.41 * t_arr) + 0.008 * np.sin(2.0 * np.pi * 98.0 * t_arr)).astype(np.float32)

    mix_mono = np.tanh((voice_track + sfx_track + ambient) * 0.92).astype(np.float32)
    stereo_mix = np.stack([mix_mono, mix_mono], axis=1)

    raw_mix_wav = os.path.join(work_dir, "raw_mix.wav")
    master_wav = os.path.join(work_dir, "master_audio.wav")
    _write_wav_f32(raw_mix_wav, stereo_mix, SAMPLE_RATE)
    _apply_2pass_loudnorm(raw_mix_wav, master_wav)

    timeline = {
        "total_duration": total_duration,
        "beats": beat_entries,
        "voice": voice,
        "no_tts": no_tts,
    }
    timeline_path = os.path.join(work_dir, "timeline.json")
    with open(timeline_path, "w", encoding="utf-8") as fp:
        json.dump(timeline, fp, ensure_ascii=False, indent=2)

    # SRT 자막 저장
    srt_path = os.path.join(work_dir, "subtitles.srt")
    _write_srt(beat_entries, srt_path)

    return master_wav, timeline


def _fmt_srt_time(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000.0)))
    hh, rem = divmod(ms_total, 3_600_000)
    mm, rem = divmod(rem, 60_000)
    ss, ms = divmod(rem, 1000)
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def _write_srt(beat_entries: List[Dict[str, Any]], path: str) -> None:
    lines: List[str] = []
    idx = 1
    for b in beat_entries:
        for cl in b.get("clauses", []):
            lines.append(f"{idx}")
            lines.append(f"{_fmt_srt_time(cl['start'])} --> {_fmt_srt_time(cl['end'])}")
            lines.append(str(cl["display"]).replace("\n", " "))
            lines.append("")
            idx += 1
    with open(path, "w", encoding="utf-8") as fp:
        fp.write("\n".join(lines))


# ──────────────────────────────────────────────────────────────────────
# RGBA 프리멀티플라이 Blit & 벡터 모션 그래픽 컴포넌트
# ──────────────────────────────────────────────────────────────────────

class DarkQuantVisualEngine:
    """1080x1920 프레임 고속 합성 엔진."""

    # Safe zones (Right rail below y=750 cleared at x<=912; bottom 32.6% cleared above y=1295 for Shorts UI)
    SAFE_RIGHT_LO = 912
    SUB_Y0 = 1140
    SUB_Y1 = 1295

    # Palette
    BG_HEX = (8, 12, 22)
    CARD_BG = (15, 23, 42, 238)
    CARD_BORDER = (45, 68, 110, 220)
    CYAN = (0, 240, 255)
    EMERALD = (0, 230, 118)
    GOLD = (255, 209, 102)
    CORAL = (255, 77, 109)
    BLUE = (56, 189, 248)
    TEXT_WHITE = (248, 250, 252)
    TEXT_MUTED = (148, 163, 184)
    PAPER_BG = (248, 250, 252, 248)
    INK_DARK = (15, 23, 42)

    def __init__(self, receipt: Dict[str, Any], timeline: Dict[str, Any]) -> None:
        self.receipt = receipt
        self.timeline = timeline
        self.beats = timeline["beats"]
        self.tr = receipt["trade_receipt"]
        self.fn = receipt["funnel"]
        self.pt = receipt["patch"]
        self.cs = receipt["chart_series"]
        self.scenario = receipt.get("scenario", "REPLAY_PATCH_SHOWCASE")
        self.sm = receipt.get("surge_meta") or {}
        self.is_surge = (self.scenario == "TOMORROW_SURGE_PICKS")
        self.base_bg_pil = self._build_static_background()
        self.chart_static_grid, self.chart_geom = self._build_chart_static_layer()
        self._chart_cache: Dict[Tuple[int, bool, bool], Image.Image] = {}

    def _build_static_background(self) -> Image.Image:
        img = Image.new("RGBA", (DEFAULT_WIDTH, DEFAULT_HEIGHT), self.BG_HEX + (255,))

        # 은은한 방사형 상단·중단 그라데이션 (빠른 동심 타원)
        glow_layer = Image.new("RGBA", (DEFAULT_WIDTH, DEFAULT_HEIGHT), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glow_layer)
        for r in range(520, 40, -28):
            alpha = int(10 * (1.0 - r / 520.0))
            gdraw.ellipse([540 - r, 460 - r, 540 + r, 460 + r], fill=(0, 180, 220, alpha))
            gdraw.ellipse([480 - r, 1050 - r, 480 + r, 1050 + r], fill=(0, 200, 120, max(1, alpha - 2)))
        img = Image.alpha_composite(img, glow_layer)

        # 미세한 공학적 60px 그리드
        grid = Image.new("RGBA", (DEFAULT_WIDTH, DEFAULT_HEIGHT), (0, 0, 0, 0))
        grdraw = ImageDraw.Draw(grid)
        for gx in range(0, DEFAULT_WIDTH, 60):
            grdraw.line([(gx, 0), (gx, DEFAULT_HEIGHT)], fill=(30, 45, 78, 42), width=1)
        for gy in range(0, DEFAULT_HEIGHT, 60):
            grdraw.line([(0, gy), (DEFAULT_WIDTH, gy)], fill=(30, 45, 78, 42), width=1)
        img = Image.alpha_composite(img, grid)

        # 상단 HUD 프레임 기본 배경
        top_hud = Image.new("RGBA", (DEFAULT_WIDTH, DEFAULT_HEIGHT), (0, 0, 0, 0))
        tdraw = ImageDraw.Draw(top_hud)
        tdraw.rounded_rectangle([56, 120, 1024, 210], radius=22, fill=(13, 20, 38, 225), outline=(45, 72, 118, 200), width=2)
        img = Image.alpha_composite(img, top_hud)

        return img.convert("RGB")

    def _build_chart_static_layer(self) -> Tuple[Image.Image, Dict[str, Any]]:
        """Beat 3 차트 정적 배경(그리드, y축 눈금, SMA 레전드) 1회 캐시."""
        cw, ch = 856, 530  # 카드 영역 x:56..912, y:228..758
        img = self.base_bg_pil.crop((56, 228, 56 + cw, 228 + ch)).copy()
        draw = ImageDraw.Draw(img, "RGBA")
        draw.rounded_rectangle([0, 0, cw - 1, ch - 1], radius=24, fill=(13, 19, 35, 244), outline=(48, 76, 120, 230), width=2)

        bars = self.cs.get("bars") or []
        nm = str(self.tr.get("ticker_name", ""))
        cc = str(self.tr.get("ticker_code", ""))
        chart_title = f"{nm} ({cc}) · 60일 일봉" if self.is_surge else f"{nm} ({cc}) · 120틱 리플레이"
        draw.text((28, 17), chart_title, font=FONTS.get(26 if self.is_surge else 28, 800), fill=self.TEXT_WHITE)

        # SMA / 기준선 레전드
        leg1 = "5일선" if self.is_surge else "SMA10"
        leg2 = "기준선" if self.is_surge else "SMA60"
        if self.is_surge:
            draw.line([(cw - 248, 32), (cw - 218, 32)], fill=self.CYAN, width=4)
            draw.text((cw - 210, 19), leg1, font=FONTS.get(20, 700), fill=self.CYAN)
            draw.line([(cw - 134, 32), (cw - 104, 32)], fill=self.GOLD, width=4)
            draw.text((cw - 96, 19), leg2, font=FONTS.get(20, 700), fill=self.GOLD)
        else:
            draw.line([(cw - 310, 32), (cw - 275, 32)], fill=self.CYAN, width=4)
            draw.text((cw - 267, 18), leg1, font=FONTS.get(20, 700), fill=self.CYAN)
            draw.line([(cw - 170, 32), (cw - 135, 32)], fill=self.GOLD, width=4)
            draw.text((cw - 127, 18), leg2, font=FONTS.get(20, 700), fill=self.GOLD)

        px0, py0, px1, py1 = 28, 68, cw - 108, ch - 46
        draw.rectangle([px0, py0, px1, py1], fill=(9, 14, 26, 255), outline=(30, 48, 78, 180), width=1)

        if bars:
            lows = [float(b.get("low", b.get("close", 0))) for b in bars]
            highs = [float(b.get("high", b.get("close", 0))) for b in bars]
            for b in bars:
                if b.get("sma10"):
                    lows.append(float(b["sma10"]))
                    highs.append(float(b["sma10"]))
                if b.get("sma60"):
                    lows.append(float(b["sma60"]))
                    highs.append(float(b["sma60"]))
            y_min = min(lows)
            y_max = max(highs)
        else:
            buy_px = float(self.tr.get("buy_price", 19290) or 19290)
            sell_px = float(self.tr.get("sell_price", 21050) or 21050)
            y_min, y_max = min(buy_px, sell_px) * 0.97, max(buy_px, sell_px) * 1.03

        pad = max(100.0, (y_max - y_min) * 0.14)
        y_lo = y_min - pad
        y_hi = y_max + pad

        for i in range(5):
            frac = i / 4.0
            yy = int(py0 + frac * (py1 - py0))
            draw.line([(px0, yy), (px1, yy)], fill=(28, 42, 68, 140), width=1)
            val = int(round(y_hi - frac * (y_hi - y_lo)))
            draw.text((px1 + 8, yy - 12), f"{val:,}", font=FONTS.get(19, 600), fill=self.TEXT_MUTED)

        # 시간 축 레이블 (시작/중간/종료)
        if bars:
            for frac, b_i in [(0.0, 0), (0.5, len(bars) // 2), (0.94, len(bars) - 1)]:
                tx = int(px0 + frac * (px1 - px0))
                draw.text((max(px0, tx - 48), py1 + 10), str(bars[b_i].get("time", ""))[:5], font=FONTS.get(19, 600), fill=self.TEXT_MUTED)

        geom = {
            "cw": cw, "ch": ch,
            "px0": px0, "py0": py0, "px1": px1, "py1": py1,
            "y_lo": y_lo, "y_hi": y_hi,
        }
        return img, geom

    def _active_beat(self, t_s: float) -> Tuple[int, Dict[str, Any], float]:
        for idx, b in enumerate(self.beats):
            if t_s < float(b["end"]) + float(b.get("gap_after", 0.0)) - 1e-4 or idx == len(self.beats) - 1:
                b_dur = max(0.2, float(b["end"]) + float(b.get("gap_after", 0.0)) - float(b["start"]))
                prog = _clamp01((t_s - float(b["start"])) / b_dur)
                return idx, b, prog
        b = self.beats[-1]
        return len(self.beats) - 1, b, 1.0

    def _active_clause(self, t_s: float, beat: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        for cl in beat.get("clauses", []):
            if float(cl["start"]) - 0.02 <= t_s <= float(cl["end"]) + 0.05:
                return cl
        if beat.get("clauses"):
            return beat["clauses"][-1]
        return None

    def _draw_top_hud(self, draw: ImageDraw.ImageDraw, t_s: float, beat_idx: int, total_dur: float) -> None:
        # Mode badge
        mode = str(self.tr.get("mode", "DRY_RUN"))
        is_replay = self.scenario == "REPLAY_PATCH_SHOWCASE"
        if self.is_surge:
            badge_txt = "AI 유망주"
            badge_col = self.GOLD
        else:
            badge_txt = "1초 리플레이" if is_replay else ("실전 체결" if mode == "LIVE" else "DRY-RUN")
            badge_col = self.GOLD if is_replay else (self.EMERALD if mode == "LIVE" else self.CYAN)
        draw.rounded_rectangle([72, 136, 266, 190], radius=14, fill=(badge_col[0], badge_col[1], badge_col[2], 38), outline=badge_col + (220,), width=2)
        draw.text((88, 148), badge_txt, font=FONTS.get(24, 800), fill=badge_col)

        # Ticker / Date
        nm = str(self.tr.get("ticker_name", ""))
        cc = str(self.tr.get("ticker_code", ""))
        if self.is_surge:
            next_lbl = str(self.sm.get("next_date_label") or "익일")
            hdr_txt = f"{next_lbl} 급등유망주 · 1위 {nm}"
        else:
            hdr_txt = f"{nm} ({cc})"
        draw.text((286, 144), hdr_txt, font=FONTS.get(30, 800), fill=self.TEXT_WHITE)

        # Beat step dots + progress bar
        for i in range(len(self.beats)):
            cx = 790 + i * 42
            cy = 164
            col = self.EMERALD if i < beat_idx else (self.CYAN if i == beat_idx else (55, 72, 105))
            r = 10 if i == beat_idx else 7
            draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)

        # Thin progress bar at bottom of HUD
        p_frac = _clamp01(t_s / max(1.0, total_dur))
        draw.rounded_rectangle([72, 198, 1008, 204], radius=3, fill=(30, 44, 72, 200))
        if p_frac > 0.01:
            draw.rounded_rectangle([72, 198, int(72 + 936 * p_frac), 204], radius=3, fill=self.CYAN)

    def _draw_checkmark(self, draw: ImageDraw.ImageDraw, cx: int, cy: int, size: int, fill_col: Tuple[int, int, int]) -> None:
        r = size // 2
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill_col)
        p1 = (cx - int(r * 0.42), cy + int(r * 0.02))
        p2 = (cx - int(r * 0.10), cy + int(r * 0.36))
        p3 = (cx + int(r * 0.46), cy - int(r * 0.34))
        draw.line([p1, p2, p3], fill=(8, 12, 22), width=max(4, size // 8), joint="curve")

    def _render_beat_1(self, draw: ImageDraw.ImageDraw, t_s: float, beat: Dict[str, Any], prog: float) -> None:
        labels = beat.get("screen_labels", {})
        u_cnt = int(self.fn.get("universe_count", 2000))
        c_cnt = int(self.fn.get("candidate_count", 17))
        nm = str(self.tr.get("ticker_name", "카페24"))
        cc = str(self.tr.get("ticker_code", "042000"))

        # Main hero card inside safe zone (y: 230..1115, above SUB_Y0=1140)
        draw.rounded_rectangle([56, 230, self.SAFE_RIGHT_LO, 1115], radius=28, fill=self.CARD_BG, outline=self.CARD_BORDER, width=2)

        # Animated counter u_cnt -> c_cnt -> 1
        target_end = 5 if self.is_surge else 1
        if prog < 0.34:
            val = u_cnt
            lbl = "Stage 1 · 조건검색 · 일봉 5대선 통합 풀" if self.is_surge else "코스피 · 코스닥 전체 종목"
            col = self.TEXT_WHITE
        elif prog < 0.56:
            sub = _ease_out_cubic((prog - 0.34) / 0.22)
            val = max(target_end, int(round(u_cnt - (u_cnt - target_end) * sub)))
            lbl = "실증 수식 · 수급 정밀 스코어링 중" if self.is_surge else "조건검색 1차 압축 진행 중"
            col = self.BLUE
        elif prog < 0.70:
            sub = _ease_out_cubic((prog - 0.56) / 0.14)
            val = max(1, int(round(target_end - (target_end - 1) * sub)))
            lbl = "내일 급등 확률 1순위 확정" if self.is_surge else "단타 1순위 시스템 선정 완료"
            col = self.CYAN
        else:
            val = 1
            lbl = "TOMORROW TOP 1 PICK" if self.is_surge else "TODAY TOP 1 PICK"
            col = self.EMERALD

        num_txt = f"{val:,}"
        nf = FONTS.get(144, 900)
        nb = draw.textbbox((0, 0), num_txt, font=nf)
        nw = nb[2] - nb[0]
        cx_mid = (56 + self.SAFE_RIGHT_LO) // 2
        draw.text((cx_mid - nw // 2, 268), num_txt, font=nf, fill=col)

        lf = FONTS.get(30, 700)
        lb = draw.textbbox((0, 0), lbl, font=lf)
        draw.text((cx_mid - (lb[2] - lb[0]) // 2, 438), lbl, font=lf, fill=self.TEXT_MUTED)

        # Funnel badge line
        headline = str(labels.get("headline", f"{u_cnt:,}개 중 단 1개"))
        draw.rounded_rectangle([140, 496, 828, 574], radius=20, fill=(22, 34, 62, 235), outline=self.CYAN + (190,), width=2)
        hf = FONTS.get(38, 800)
        hb = draw.textbbox((0, 0), headline, font=hf)
        draw.text((cx_mid - (hb[2] - hb[0]) // 2, 513), headline, font=hf, fill=self.CYAN)

        # Ticker reveal spotlight card (or pre-reveal active scanner card)
        ev_t = float(beat.get("events", {}).get("TICKER_REVEAL", float(beat["start"]) + 2.4))
        rev = _ease_out_back(_clamp01((t_s - ev_t + 0.12) / 0.42))
        if rev > 0.02:
            y_off = min(28, int((1.0 - rev) * 32))
            draw.rounded_rectangle([96, 624 + y_off, 872, 1054 + y_off], radius=26, fill=(10, 38, 34, 240), outline=self.EMERALD + (235,), width=3)
            tag_txt = f"{self.sm.get('next_date_label', '익일')} 급등유망주 1순위" if self.is_surge else "오늘의 1픽 종목 확정"
            tf = FONTS.get(30, 800)
            tb = draw.textbbox((0, 0), tag_txt, font=tf)
            draw.text((cx_mid - (tb[2] - tb[0]) // 2, 666 + y_off), tag_txt, font=tf, fill=self.EMERALD)

            tk_f = FONTS.get(92, 900)
            tkb = draw.textbbox((0, 0), nm, font=tk_f)
            draw.text((cx_mid - (tkb[2] - tkb[0]) // 2, 738 + y_off), nm, font=tk_f, fill=self.TEXT_WHITE)

            if self.is_surge:
                hero_sc = float(self.sm.get("hero_score") or 0.0)
                hero_ret = float(self.tr.get("return_pct") or 0.0)
                hero_px = int(round(float(self.tr.get("sell_price") or 0)))
                hero_tv = float(self.sm.get("hero_tv_eok") or 0.0)
                code_txt = f"KRX {cc} · 종합 {hero_sc:.1f}점 PRIME"
                sub_pill = f"종가 {hero_px:,}원 ({hero_ret:+.2f}%) · 거래대금 {hero_tv:.0f}억"
            else:
                code_txt = f"KRX {cc} · 파이썬 봇 1순위"
                sub_pill = str(self.tr.get("mode", "DRY_RUN")) + " 모의 검증 · 120틱 알고리즘"
            cf = FONTS.get(32, 700)
            cb = draw.textbbox((0, 0), code_txt, font=cf)
            draw.text((cx_mid - (cb[2] - cb[0]) // 2, 880 + y_off), code_txt, font=cf, fill=self.GOLD)

            pf = FONTS.get(26, 600)
            pb = draw.textbbox((0, 0), sub_pill, font=pf)
            draw.text((cx_mid - (pb[2] - pb[0]) // 2, 956 + y_off), sub_pill, font=pf, fill=self.TEXT_MUTED)
        else:
            draw.rounded_rectangle([96, 624, 872, 1054], radius=26, fill=(14, 24, 46, 235), outline=self.CYAN + (155,), width=2)
            st_f = FONTS.get(28, 800)
            st_txt = "QUANT SCREENER · 실시간 스캔 중"
            stb = draw.textbbox((0, 0), st_txt, font=st_f)
            draw.text((cx_mid - (stb[2] - stb[0]) // 2, 682), st_txt, font=st_f, fill=self.CYAN)

            sc_f = FONTS.get(42, 900)
            sc_txt = "조건검색 · 거래대금 · 체결강도"
            scb = draw.textbbox((0, 0), sc_txt, font=sc_f)
            draw.text((cx_mid - (scb[2] - scb[0]) // 2, 756), sc_txt, font=sc_f, fill=self.TEXT_WHITE)

            # Animated horizontal scanner bar
            draw.rounded_rectangle([160, 864, 808, 894], radius=15, fill=(24, 38, 68, 255))
            sweep = _clamp01(prog / 0.85)
            draw.rounded_rectangle([160, 864, max(195, int(160 + 648 * sweep)), 894], radius=15, fill=self.CYAN)

            sb_f = FONTS.get(28, 700)
            sb_txt = "오늘의 단타 대장주 1순위 추론 중..."
            sbb = draw.textbbox((0, 0), sb_txt, font=sb_f)
            draw.text((cx_mid - (sbb[2] - sbb[0]) // 2, 946), sb_txt, font=sb_f, fill=self.GOLD)

    def _render_beat_2(self, draw: ImageDraw.ImageDraw, t_s: float, beat: Dict[str, Any], prog: float) -> None:
        cx_mid = (56 + self.SAFE_RIGHT_LO) // 2
        c_cnt = int(self.fn.get("candidate_count", 17))
        rvp_pct = int(round(float(self.fn.get("rvp_pct", 158))))
        acc3_cnt = int(self.fn.get("acc3_count", 35))
        sig_time = str(self.fn.get("signal_time", "오전 9시 50분"))
        nm = str(self.tr.get("ticker_name", "카페24"))
        cc = str(self.tr.get("ticker_code", "042000"))

        # Header
        evs = beat.get("events", {})
        vol_t = float(evs.get("VOLUME_SPIKE", float(beat["start"]) + 3.4))
        ord_t = float(evs.get("ORDERFLOW_SURGE", float(beat["start"]) + 6.4))

        if self.is_surge:
            bt_days = int(self.sm.get("backtest_days") or 56237)
            bt_stocks = int(self.sm.get("backtest_stocks") or 126)
            sup_hit = float(self.sm.get("supply_hit7_pct") or 29.6)
            top1_hit = float(self.sm.get("top1_hit7_pct") or 50.0)
            hero_sc = float(self.sm.get("hero_score") or 70.0)
            draw.text((76, 224), "실증 데이터 3중 검증 스코어", font=FONTS.get(38, 800), fill=self.TEXT_WHITE)
            draw.text((76, 274), f"{bt_stocks}종목 {bt_days:,}거래일 백테스트 기반", font=FONTS.get(24, 600), fill=self.CYAN)

            s1_p = _ease_out_cubic(_clamp01(prog / 0.25))
            draw.rounded_rectangle([56, 324, self.SAFE_RIGHT_LO, 512], radius=22, fill=self.CARD_BG, outline=self.BLUE + (210,), width=2)
            draw.text((88, 342), "STEP 1 · 일봉 수급폭발 & 기준/세력 돌파", font=FONTS.get(26, 700), fill=self.BLUE)
            draw.text((88, 384), f"익일 +7% {sup_hit * s1_p:.1f}%", font=FONTS.get(48, 900), fill=self.TEXT_WHITE)
            draw.text((490, 400), "기준선(13.4%) 대비 2.2배", font=FONTS.get(24, 600), fill=self.TEXT_MUTED)
            draw.rounded_rectangle([88, 464, 876, 488], radius=12, fill=(24, 36, 64, 255))
            draw.rounded_rectangle([88, 464, int(88 + 788 * min(1.0, (sup_hit / 55.0) * s1_p)), 488], radius=12, fill=self.BLUE)

            draw.polygon([(cx_mid - 14, 520), (cx_mid + 14, 520), (cx_mid, 544)], fill=self.CYAN)

            s2_active = t_s >= vol_t - 0.15
            s2_p = _ease_out_cubic(_clamp01((t_s - (vol_t - 0.15)) / 0.85)) if s2_active else 0.0
            draw.rounded_rectangle([56, 552, self.SAFE_RIGHT_LO, 740], radius=22, fill=self.CARD_BG, outline=(self.GOLD + (235,) if s2_active else self.CARD_BORDER), width=3 if s2_active else 2)
            draw.text((88, 570), "STEP 2 · 장중 조건검색 Top-1 대장주", font=FONTS.get(26, 700), fill=self.GOLD)
            draw.text((88, 612), f"적중률 {top1_hit * (s2_p if s2_active else 1.0):.1f}%", font=FONTS.get(48, 900), fill=self.TEXT_WHITE if s2_active else self.TEXT_MUTED)
            draw.text((490, 628), "강수급 포착 이력 반영", font=FONTS.get(24, 600), fill=self.GOLD)
            draw.rounded_rectangle([88, 692, 876, 716], radius=12, fill=(24, 36, 64, 255))
            if s2_p > 0:
                draw.rounded_rectangle([88, 692, int(88 + 788 * (top1_hit / 60.0) * s2_p), 716], radius=12, fill=self.GOLD)

            draw.polygon([(cx_mid - 14, 748), (cx_mid + 14, 748), (cx_mid, 772)], fill=self.EMERALD if t_s >= ord_t else (70, 90, 125))

            s3_active = t_s >= ord_t - 0.15
            s3_p = _ease_out_cubic(_clamp01((t_s - (ord_t - 0.15)) / 0.85)) if s3_active else 0.0
            draw.rounded_rectangle([56, 780, self.SAFE_RIGHT_LO, 968], radius=22, fill=self.CARD_BG, outline=(self.EMERALD + (235,) if s3_active else self.CARD_BORDER), width=3 if s3_active else 2)
            draw.text((88, 798), "STEP 3 · Stage1 테마 · 업종RS 결합", font=FONTS.get(26, 700), fill=self.EMERALD)
            draw.text((88, 840), f"PRIME {hero_sc * (s3_p if s3_active else 1.0):.1f}점", font=FONTS.get(48, 900), fill=self.TEXT_WHITE if s3_active else self.TEXT_MUTED)
            draw.text((490, 856), "익일 +10% 확률 2.1배 검증", font=FONTS.get(24, 600), fill=self.EMERALD)
            draw.rounded_rectangle([88, 920, 876, 944], radius=12, fill=(24, 36, 64, 255))
            if s3_p > 0:
                draw.rounded_rectangle([88, 920, int(88 + 788 * min(1.0, hero_sc / 100.0) * s3_p), 944], radius=12, fill=self.EMERALD)

            sel_p = _ease_out_back(_clamp01((prog - 0.72) / 0.18))
            if sel_p > 0.02:
                draw.rounded_rectangle([96, 994, 872, 1086], radius=22, fill=(10, 44, 36, 244), outline=self.EMERALD + (240,), width=3)
                self._draw_checkmark(draw, 148, 1040, 44, self.EMERALD)
                draw.text((190, 1018), f"1위 확정: {nm} ({hero_sc:.1f}점)", font=FONTS.get(34, 900), fill=self.TEXT_WHITE)
            return

        draw.text((76, 224), "3단계 정밀 수급 필터링", font=FONTS.get(38, 800), fill=self.TEXT_WHITE)
        draw.text((76, 274), f"기준 시각: {sig_time} · 실시간 틱 스캐너", font=FONTS.get(24, 600), fill=self.CYAN)

        # Stage 1 Funnel Card (y: 324..512)
        s1_p = _ease_out_cubic(_clamp01(prog / 0.22))
        draw.rounded_rectangle([56, 324, self.SAFE_RIGHT_LO, 512], radius=22, fill=self.CARD_BG, outline=self.BLUE + (210,), width=2)
        draw.text((88, 342), "STEP 1 · 조건검색식 실시간 포착", font=FONTS.get(26, 700), fill=self.BLUE)
        draw.text((88, 384), f"{int(round(c_cnt * s1_p))}종목 압축", font=FONTS.get(50, 900), fill=self.TEXT_WHITE)
        draw.text((540, 400), "전체 2,000개 → 0.85%", font=FONTS.get(24, 600), fill=self.TEXT_MUTED)
        draw.rounded_rectangle([88, 464, 876, 488], radius=12, fill=(24, 36, 64, 255))
        draw.rounded_rectangle([88, 464, int(88 + 788 * s1_p), 488], radius=12, fill=self.BLUE)

        # Connector Arrow 1->2
        draw.polygon([(cx_mid - 14, 520), (cx_mid + 14, 520), (cx_mid, 544)], fill=self.CYAN)

        # Stage 2 Volume Card (y: 552..740)
        s2_active = t_s >= vol_t - 0.15
        s2_p = _ease_out_cubic(_clamp01((t_s - (vol_t - 0.15)) / 0.85)) if s2_active else 0.0
        border2 = self.GOLD + (235,) if s2_active else self.CARD_BORDER
        draw.rounded_rectangle([56, 552, self.SAFE_RIGHT_LO, 740], radius=22, fill=self.CARD_BG, outline=border2, width=3 if s2_active else 2)
        draw.text((88, 570), "STEP 2 · 1분 거래대금 폭발 (RVP)", font=FONTS.get(26, 700), fill=self.GOLD)
        shown_rvp = int(round(rvp_pct * max(0.35, s2_p))) if s2_active else rvp_pct
        draw.text((88, 612), f"거래대금 {shown_rvp}%", font=FONTS.get(50, 900), fill=self.TEXT_WHITE if s2_active else self.TEXT_MUTED)
        draw.text((545, 628), f"직전 평균 대비 {rvp_pct/100:.2f}배", font=FONTS.get(24, 600), fill=self.GOLD)
        draw.rounded_rectangle([88, 692, 876, 716], radius=12, fill=(24, 36, 64, 255))
        if s2_p > 0:
            draw.rounded_rectangle([88, 692, int(88 + 788 * s2_p), 716], radius=12, fill=self.GOLD)

        # Connector Arrow 2->3
        draw.polygon([(cx_mid - 14, 748), (cx_mid + 14, 748), (cx_mid, 772)], fill=self.EMERALD if t_s >= ord_t else (70, 90, 125))

        # Stage 3 Orderflow Card (y: 780..968)
        s3_active = t_s >= ord_t - 0.15
        s3_p = _ease_out_cubic(_clamp01((t_s - (ord_t - 0.15)) / 0.85)) if s3_active else 0.0
        border3 = self.EMERALD + (235,) if s3_active else self.CARD_BORDER
        draw.rounded_rectangle([56, 780, self.SAFE_RIGHT_LO, 968], radius=22, fill=self.CARD_BG, outline=border3, width=3 if s3_active else 2)
        draw.text((88, 798), "STEP 3 · 초단기 매수 체결 가속도", font=FONTS.get(26, 700), fill=self.EMERALD)
        shown_acc = int(round(acc3_cnt * s3_p)) if s3_active else acc3_cnt
        draw.text((88, 840), f"3초 매수 {shown_acc}건", font=FONTS.get(50, 900), fill=self.TEXT_WHITE if s3_active else self.TEXT_MUTED)
        draw.text((545, 856), "체결강도 급등 구간", font=FONTS.get(24, 600), fill=self.EMERALD)
        draw.rounded_rectangle([88, 920, 876, 944], radius=12, fill=(24, 36, 64, 255))
        if s3_p > 0:
            draw.rounded_rectangle([88, 920, int(88 + 788 * s3_p), 944], radius=12, fill=self.EMERALD)

        # Bottom Funnel Result Pill (y: 994..1088 -> completely above SUB_Y0=1140)
        sel_p = _ease_out_back(_clamp01((prog - 0.72) / 0.18))
        if sel_p > 0.02:
            draw.rounded_rectangle([96, 994, 872, 1086], radius=22, fill=(10, 44, 36, 244), outline=self.EMERALD + (240,), width=3)
            self._draw_checkmark(draw, 148, 1040, 44, self.EMERALD)
            draw.text((190, 1016), f"최종 1픽 확정: {nm} ({cc})", font=FONTS.get(36, 900), fill=self.TEXT_WHITE)

    def _render_beat_3(self, canvas_pil: Image.Image, draw: ImageDraw.ImageDraw, t_s: float, beat: Dict[str, Any], prog: float) -> None:
        # 1) Upper Chart (56, 252) with progressive frame cache
        g = self.chart_geom
        bars = self.cs.get("bars") or []
        entry_idx = int(self.cs.get("entry_bar_idx", 10))
        exit_idx = int(self.cs.get("exit_bar_idx", max(0, len(bars) - 5)))

        evs = beat.get("events", {})
        buy_t = float(evs.get("BUY_FILL", float(beat["start"]) + 2.8))
        sell_t = float(evs.get("SELL_FILL", float(beat["start"]) + 6.4))
        stamp_t = float(evs.get("RECEIPT_STAMP", float(beat["start"]) + 9.4))

        if not bars:
            buy_px = float(self.tr.get("buy_price", 19290) or 19290)
            sell_px = float(self.tr.get("sell_price", 21050) or 21050)
            bars = [
                {"time": str(self.tr.get("buy_time", "09:50:00")), "open": buy_px, "high": buy_px * 1.005, "low": buy_px * 0.995, "close": buy_px},
                {"time": str(self.tr.get("sell_time", "10:08:00")), "open": sell_px, "high": sell_px * 1.005, "low": sell_px * 0.995, "close": sell_px},
            ]
            entry_idx = 0
            exit_idx = 1

        # 캔들 진행 인덱스 계산 (BUY -> SELL 타이밍과 시각적 싱크)
        n_bars = len(bars)
        if t_s < buy_t:
            vis_idx = int(_clamp01((t_s - float(beat["start"])) / max(0.5, buy_t - float(beat["start"]))) * max(1, entry_idx))
        elif t_s < sell_t:
            vis_idx = entry_idx + int(_clamp01((t_s - buy_t) / max(0.5, sell_t - buy_t)) * max(1, exit_idx - entry_idx))
        else:
            vis_idx = exit_idx + int(_clamp01((t_s - sell_t) / max(0.5, stamp_t - sell_t)) * max(1, n_bars - 1 - exit_idx))
        vis_idx = max(1, min(n_bars, vis_idx + 1))

        show_buy = t_s >= buy_t - 0.15 and 0 <= entry_idx < n_bars
        show_sell = t_s >= sell_t - 0.15 and 0 <= exit_idx < n_bars

        buy_px = float(self.tr.get("buy_price", 19290))
        sell_px = float(self.tr.get("sell_price", 21050))
        buy_time = str(self.tr.get("buy_time", "09:50:44"))
        sell_time = str(self.tr.get("sell_time", "10:08:18"))
        ret_pct = float(self.tr.get("return_pct", 9.12))
        hold_dur = str(self.tr.get("hold_duration", "17분 34초"))
        sell_reason = str(self.tr.get("sell_reason", "SMA10_60_DC"))

        cache_key = (vis_idx, show_buy, show_sell)
        chart_img = self._chart_cache.get(cache_key)
        if chart_img is None:
            chart_img = self.chart_static_grid.copy()
            cdraw = ImageDraw.Draw(chart_img, "RGBA")
            px0, py0, px1, py1 = g["px0"], g["py0"], g["px1"], g["py1"]
            y_lo, y_hi = g["y_lo"], g["y_hi"]
            span_y = max(1.0, y_hi - y_lo)

            def _y_px(price: float) -> int:
                return int(py1 - ((price - y_lo) / span_y) * (py1 - py0))

            def _x_px(idx: int) -> int:
                if n_bars <= 1:
                    return (px0 + px1) // 2
                return int(px0 + 8 + (idx / float(n_bars - 1)) * (px1 - px0 - 16))

            bar_w = max(3, int((px1 - px0) / float(max(12, n_bars)) * 0.62))
            s10_pts: List[Tuple[int, int]] = []
            s60_pts: List[Tuple[int, int]] = []

            for idx in range(vis_idx):
                b = bars[idx]
                cx = _x_px(idx)
                op = float(b.get("open", b["close"]))
                cl = float(b["close"])
                hi = float(b.get("high", max(op, cl)))
                lo = float(b.get("low", min(op, cl)))
                is_up = cl >= op
                col = self.CORAL if is_up else self.BLUE
                cdraw.line([(cx, _y_px(hi)), (cx, _y_px(lo))], fill=col, width=max(1, bar_w // 3))
                top_y = _y_px(max(op, cl))
                bot_y = _y_px(min(op, cl))
                if bot_y - top_y < 2:
                    bot_y = top_y + 2
                cdraw.rectangle([cx - bar_w // 2, top_y, cx + bar_w // 2, bot_y], fill=col)

                if b.get("sma10"):
                    s10_pts.append((cx, _y_px(float(b["sma10"]))))
                if b.get("sma60"):
                    s60_pts.append((cx, _y_px(float(b["sma60"]))))

            if len(s10_pts) >= 2:
                cdraw.line(s10_pts, fill=self.CYAN, width=3)
            if len(s60_pts) >= 2:
                cdraw.line(s60_pts, fill=self.GOLD, width=3)

            if show_buy:
                bx = _x_px(entry_idx)
                by = min(py1 - 24, _y_px(buy_px) + 14)
                cdraw.line([(px0, _y_px(buy_px)), (px1, _y_px(buy_px))], fill=(0, 230, 118, 120), width=1)
                cdraw.polygon([(bx, by), (bx - 12, by + 20), (bx + 12, by + 20)], fill=self.EMERALD)
                tag_x = max(px0 + 6, min(px1 - 190, bx - 30))
                tag_y = min(py1 - 38, by + 22)
                b_lbl = f"돌파 {int(buy_px):,}" if self.is_surge else f"매수 {int(buy_px):,}"
                cdraw.rounded_rectangle([tag_x, tag_y, tag_x + 178, tag_y + 34], radius=8, fill=(8, 42, 32, 235), outline=self.EMERALD + (220,), width=2)
                cdraw.text((tag_x + 10, tag_y + 5), b_lbl, font=FONTS.get(20, 800), fill=self.EMERALD)

            if show_sell:
                sx = _x_px(exit_idx)
                sy = max(py0 + 62, _y_px(sell_px) - 14)
                cdraw.line([(px0, _y_px(sell_px)), (px1, _y_px(sell_px))], fill=(255, 209, 102, 130), width=1)
                cdraw.polygon([(sx, sy), (sx - 12, sy - 20), (sx + 12, sy - 20)], fill=self.GOLD)
                tag_x = max(px0 + 6, min(px1 - 190, sx - 90))
                tag_y = py0 + 8
                if sy - 20 > tag_y + 36:
                    cdraw.line([(sx, tag_y + 34), (sx, sy - 20)], fill=(255, 209, 102, 190), width=2)
                s_lbl = f"종가 {int(sell_px):,}" if self.is_surge else f"매도 {int(sell_px):,}"
                cdraw.rounded_rectangle([tag_x, tag_y, tag_x + 178, tag_y + 34], radius=8, fill=(48, 34, 8, 240), outline=self.GOLD + (230,), width=2)
                cdraw.text((tag_x + 10, tag_y + 5), s_lbl, font=FONTS.get(20, 800), fill=self.GOLD)

            if len(self._chart_cache) > 160:
                self._chart_cache.clear()
            self._chart_cache[cache_key] = chart_img

        canvas_pil.paste(chart_img, (56, 228))

        # 2) Lower Thermal Receipt Popup (x: 56..912, y: 776..1118 -> above SUB_Y0=1140)
        r_pop = _ease_out_back(_clamp01(prog / 0.18))
        ry0 = 776 + min(26, int((1.0 - r_pop) * 30))
        ry1 = min(1118, ry0 + 340)
        rx0, rx1 = 56, self.SAFE_RIGHT_LO
        # Crisp thermal paper receipt card
        draw.rounded_rectangle([rx0, ry0, rx1, ry1], radius=22, fill=self.PAPER_BG, outline=(203, 213, 225, 255), width=2)
        # Sawtooth thermal header accent bar
        draw.rounded_rectangle([rx0 + 2, ry0 + 2, rx1 - 2, ry0 + 50], radius=20, fill=(15, 23, 42, 255))
        if self.is_surge:
            sup_mult = float(self.sm.get("hero_supply_mult") or 1.0)
            draw.text((rx0 + 28, ry0 + 10), f"AI 유망주 카드 · {self.tr.get('ticker_name', '')} ({sell_reason})", font=FONTS.get(25, 800), fill=self.CYAN)
            sr_txt = f"수급 {sup_mult:.1f}배"
            sr_f = FONTS.get(20, 700)
            sr_w = int(draw.textlength(sr_txt, font=sr_f))
            draw.text((rx1 - sr_w - 28, ry0 + 13), sr_txt, font=sr_f, fill=self.GOLD)

            if t_s >= buy_t - 0.18:
                b_alpha = int(255 * _clamp01((t_s - (buy_t - 0.18)) / 0.28))
                gj_px = int(self.sm.get("hero_gijun") or buy_px)
                sy_px = int(self.sm.get("hero_seryek") or gj_px)
                draw.text((rx0 + 32, ry0 + 68), "돌파 기준선", font=FONTS.get(27, 800), fill=(5, 150, 105, b_alpha))
                draw.text((rx0 + 220, ry0 + 68), f"세력선 {sy_px:,}원", font=FONTS.get(24, 700), fill=(51, 65, 85, b_alpha))
                gj_str = f"{gj_px:,}원"
                gj_f = FONTS.get(30, 900)
                gj_w = int(draw.textlength(gj_str, font=gj_f))
                draw.text((rx1 - 28 - gj_w, ry0 + 66), gj_str, font=gj_f, fill=(15, 23, 42, b_alpha))

            if t_s >= sell_t - 0.18:
                s_alpha = int(255 * _clamp01((t_s - (sell_t - 0.18)) / 0.28))
                tv_eok = float(self.sm.get("hero_tv_eok") or 0.0)
                tv_r = float(self.sm.get("hero_tv_ratio") or 1.0)
                draw.text((rx0 + 32, ry0 + 124), "오늘 마감", font=FONTS.get(27, 800), fill=(217, 119, 6, s_alpha))
                draw.text((rx0 + 220, ry0 + 124), f"{tv_eok:.0f}억 ({tv_r:.1f}x)", font=FONTS.get(24, 700), fill=(51, 65, 85, s_alpha))
                cl_str = f"{int(sell_px):,}원 ({'+' if ret_pct >= 0 else ''}{ret_pct:.2f}%)"
                cl_f = FONTS.get(28, 900)
                cl_w = int(draw.textlength(cl_str, font=cl_f))
                draw.text((rx1 - 28 - cl_w, ry0 + 122), cl_str, font=cl_f, fill=(185, 28, 28, s_alpha))

            for dx in range(rx0 + 28, rx1 - 28, 18):
                draw.line([(dx, ry0 + 180), (min(dx + 10, rx1 - 28), ry0 + 180)], fill=(148, 163, 184, 210), width=2)

            if t_s >= stamp_t - 0.2:
                sp = _ease_out_back(_clamp01((t_s - (stamp_t - 0.2)) / 0.35))
                stop_px = int(self.sm.get("hero_stop_2_5") or round(sell_px * 0.975))
                hero_sc = float(self.sm.get("hero_score") or 70.0)
                draw.text((rx0 + 32, ry0 + 208), "손절(-2.5%)", font=FONTS.get(28, 800), fill=self.INK_DARK)
                draw.text((rx0 + 32, ry0 + 254), f"{stop_px:,}원", font=FONTS.get(32, 900), fill=(185, 28, 28))
                draw.rounded_rectangle([rx0 + 300, ry0 + 200, rx1 - 28, ry0 + 308], radius=18, fill=(5, 150, 105, int(245 * sp)))
                s_str = f"{hero_sc:.1f}점 PRIME"
                rf = FONTS.get(46, 900)
                rb = draw.textbbox((0, 0), s_str, font=rf)
                px_mid = (rx0 + 300 + rx1 - 28) // 2
                draw.text((px_mid - (rb[2] - rb[0]) // 2, ry0 + 224), s_str, font=rf, fill=self.TEXT_WHITE)
            return

        draw.text((rx0 + 28, ry0 + 10), f"매매 영수증 · {self.tr.get('ticker_name', '카페24')} ({self.tr.get('mode', 'DRY_RUN')})", font=FONTS.get(25, 800), fill=self.CYAN)
        sr_txt = f"청산: {sell_reason}"
        sr_f = FONTS.get(20, 700)
        sr_w = int(draw.textlength(sr_txt, font=sr_f))
        draw.text((rx1 - sr_w - 28, ry0 + 13), sr_txt, font=sr_f, fill=self.TEXT_MUTED)

        # Buy Line
        if t_s >= buy_t - 0.18:
            b_alpha = int(255 * _clamp01((t_s - (buy_t - 0.18)) / 0.28))
            draw.text((rx0 + 32, ry0 + 68), "매수 체결", font=FONTS.get(28, 800), fill=(5, 150, 105, b_alpha))
            draw.text((rx0 + 210, ry0 + 68), f"{buy_time}", font=FONTS.get(28, 700), fill=(51, 65, 85, b_alpha))
            draw.text((rx0 + 490, ry0 + 66), f"{int(buy_px):,}원", font=FONTS.get(32, 900), fill=(15, 23, 42, b_alpha))

        # Sell Line
        if t_s >= sell_t - 0.18:
            s_alpha = int(255 * _clamp01((t_s - (sell_t - 0.18)) / 0.28))
            draw.text((rx0 + 32, ry0 + 124), "매도 체결", font=FONTS.get(28, 800), fill=(217, 119, 6, s_alpha))
            draw.text((rx0 + 210, ry0 + 124), f"{sell_time}", font=FONTS.get(28, 700), fill=(51, 65, 85, s_alpha))
            draw.text((rx0 + 490, ry0 + 122), f"{int(sell_px):,}원", font=FONTS.get(32, 900), fill=(15, 23, 42, s_alpha))

        # Dotted divider
        for dx in range(rx0 + 28, rx1 - 28, 18):
            draw.line([(dx, ry0 + 180), (min(dx + 10, rx1 - 28), ry0 + 180)], fill=(148, 163, 184, 210), width=2)

        # Final Return Stamp
        if t_s >= stamp_t - 0.2:
            sp = _ease_out_back(_clamp01((t_s - (stamp_t - 0.2)) / 0.35))
            r_str = f"{'+' if ret_pct >= 0 else ''}{ret_pct:.2f}%"
            draw.text((rx0 + 32, ry0 + 210), "확정 수익", font=FONTS.get(30, 800), fill=self.INK_DARK)
            draw.text((rx0 + 32, ry0 + 256), f"보유 {hold_dur}", font=FONTS.get(24, 700), fill=(71, 85, 105))
            # Profit Big Pill
            draw.rounded_rectangle([rx0 + 300, ry0 + 200, rx1 - 28, ry0 + 308], radius=18, fill=(5, 150, 105, int(245 * sp)))
            rf = FONTS.get(60, 900)
            rb = draw.textbbox((0, 0), r_str, font=rf)
            px_mid = (rx0 + 300 + rx1 - 28) // 2
            draw.text((px_mid - (rb[2] - rb[0]) // 2, ry0 + 218), r_str, font=rf, fill=self.TEXT_WHITE)

    def _render_beat_4(self, draw: ImageDraw.ImageDraw, t_s: float, beat: Dict[str, Any], prog: float) -> None:
        if self.is_surge:
            next_lbl = str(self.sm.get("next_date_label") or "익일")
            top5 = list(self.sm.get("core_top5") or [])[:5]
            caution_txt = str(beat.get("screen_labels", {}).get("caution_line") or self.sm.get("caution_line") or "손절 -2.5% 원칙 준수")
            draw.text((66, 224), f"내일({next_lbl}) 급등유망주 TOP 5", font=FONTS.get(38, 800), fill=self.TEXT_WHITE)
            draw.rounded_rectangle([690, 222, self.SAFE_RIGHT_LO, 270], radius=14, fill=(10, 48, 36, 230), outline=self.EMERALD + (210,), width=2)
            bg_lbl = "비과열 우선"
            bg_f = FONTS.get(23, 800)
            bg_bb = draw.textbbox((0, 0), bg_lbl, font=bg_f)
            draw.text(((690 + self.SAFE_RIGHT_LO) // 2 - (bg_bb[2] - bg_bb[0]) // 2, 233), bg_lbl, font=bg_f, fill=self.EMERALD)

            for i, p in enumerate(top5):
                reveal = _clamp01((prog - i * 0.10) / 0.16)
                if reveal <= 0.02:
                    continue
                y0 = 288 + i * 130 + int((1.0 - reveal) * 18)
                y1 = y0 + 114
                rank_n = int(p.get("rank", i + 1))
                r_col = self.GOLD if rank_n == 1 else (self.EMERALD if rank_n <= 3 else self.CYAN)
                draw.rounded_rectangle([56, y0, self.SAFE_RIGHT_LO, y1], radius=20, fill=self.CARD_BG, outline=(r_col + (210,) if rank_n <= 3 else self.CARD_BORDER), width=2 if rank_n > 1 else 3)

                # Rank pill
                draw.rounded_rectangle([72, y0 + 22, 134, y0 + 92], radius=14, fill=r_col)
                rk_s = f"{rank_n}"
                rkf = FONTS.get(34, 900)
                rkb = draw.textbbox((0, 0), rk_s, font=rkf)
                draw.text((103 - (rkb[2] - rkb[0]) // 2, y0 + 36), rk_s, font=rkf, fill=self.INK_DARK)

                # Ticker + daily pct + tag
                nm_s = str(p.get("name", ""))
                close_v = int(p.get("close", 0))
                ret_v = float(p.get("day_ret_pct", 0.0))
                stop_v = int(p.get("ref_stop_2_5pct", 0))
                tag_s = str(p.get("tag_short", ""))
                draw.text((152, y0 + 18), f"{nm_s}", font=FONTS.get(30, 900), fill=self.TEXT_WHITE)
                ret_col = self.CORAL if ret_v >= 0 else self.BLUE
                meta_f = FONTS.get(20, 600)
                meta_s = f"{close_v:,}원 ({'+' if ret_v >= 0 else ''}{ret_v:.2f}%) · {tag_s}"
                while len(meta_s) > 12 and draw.textlength(meta_s, font=meta_f) > 560:
                    meta_s = meta_s[:-2] + "…"
                draw.text((152, y0 + 62), meta_s, font=meta_f, fill=ret_col if rank_n == 1 else self.TEXT_MUTED)

                # Score badge + stop price
                draw.rounded_rectangle([736, y0 + 14, 894, y0 + 66], radius=14, fill=(10, 48, 36, 240), outline=r_col + (220,), width=2)
                sc_s = f"{float(p.get('surge_score', 0.0)):.1f}점"
                scf = FONTS.get(26, 900)
                scb = draw.textbbox((0, 0), sc_s, font=scf)
                draw.text((815 - (scb[2] - scb[0]) // 2, y0 + 24), sc_s, font=scf, fill=r_col)
                draw.text((742, y0 + 74), f"손절 {stop_v:,}", font=FONTS.get(19, 700), fill=self.TEXT_MUTED)

            # Bottom caution bar (y: 952..1096)
            draw.rounded_rectangle([56, 952, self.SAFE_RIGHT_LO, 1096], radius=22, fill=(44, 28, 12, 238), outline=self.GOLD + (225,), width=2)
            draw.text((88, 972), "RISK GUARD · 상한가(+15%+) 추격 자제 원칙", font=FONTS.get(25, 800), fill=self.GOLD)
            caut_f = FONTS.get(23, 700)
            for cf_sz in (23, 21, 19):
                tf = FONTS.get(cf_sz, 700)
                if draw.textlength(caution_txt, font=tf) <= 796:
                    caut_f = tf
                    break
            draw.text((88, 1024), caution_txt, font=caut_f, fill=self.TEXT_WHITE)
            return

        evs = beat.get("events", {})
        shake_t = float(evs.get("MISSED_SHAKE", float(beat["start"]) + 0.3))
        lock_t = float(evs.get("PATCH_LOCK", float(beat["start"]) + 3.8))
        labels = beat.get("screen_labels", {})

        is_replay = self.scenario == "REPLAY_PATCH_SHOWCASE"
        ret_pct = float(self.tr.get("return_pct", 9.12))
        tick_lim = str(self.pt.get("tick_pct_limit", "0.255%"))
        loop_lbl = str(self.pt.get("loop_label", "1초 루프"))

        draw.text((70, 226), "AS-IS vs 패치 완료 비교" if is_replay else "봇 검증 및 가드레일", font=FONTS.get(38, 800), fill=self.TEXT_WHITE)

        # Shake offset on AS-IS card
        dt_shake = t_s - shake_t
        shake_x = int(math.sin(dt_shake * 42.0) * 8.0 * math.exp(-3.0 * dt_shake)) if 0.0 <= dt_shake <= 0.9 else 0

        # Top/Left AS-IS Card (y: 282..524)
        draw.rounded_rectangle([56 + shake_x, 282, self.SAFE_RIGHT_LO + shake_x, 524], radius=24, fill=(38, 18, 28, 238), outline=self.CORAL + (210,), width=2)
        as_is_title = "AS-IS · 실제 장 결과 (패치 전)" if is_replay else "청산 조건"
        draw.text((92 + shake_x, 306), as_is_title, font=FONTS.get(26, 800), fill=self.CORAL)
        before_val = str(labels.get("before_value", "0원" if is_replay else str(self.tr.get("sell_reason", "SMA10_60_DC"))))
        draw.text((92 + shake_x, 354), before_val, font=FONTS.get(70, 900), fill=self.TEXT_WHITE)
        sub_asis = "원인: 호가 제한 + 10초 루프 지연으로 매수 놓침" if is_replay else "기계적 손익절 원칙 준수"
        draw.text((92 + shake_x, 456), sub_asis, font=FONTS.get(24, 600), fill=self.TEXT_MUTED)

        # Connector Arrow Down
        cx_mid = (56 + self.SAFE_RIGHT_LO) // 2
        draw.polygon([(cx_mid - 22, 536), (cx_mid + 22, 536), (cx_mid, 568)], fill=self.EMERALD)

        # Bottom/Right TO-BE Card (y: 578..820)
        draw.rounded_rectangle([56, 578, self.SAFE_RIGHT_LO, 820], radius=24, fill=(10, 40, 32, 240), outline=self.EMERALD + (235,), width=3)
        to_be_title = "TO-BE · 패치 후 리플레이 검증" if is_replay else "실현 수익률"
        draw.text((92, 602), to_be_title, font=FONTS.get(26, 800), fill=self.EMERALD)
        after_val = str(labels.get("after_value", f"+{ret_pct:.2f}%"))
        draw.text((92, 648), after_val, font=FONTS.get(74, 900), fill=self.EMERALD)
        draw.text((92, 752), f"패치 항목: {tick_lim} · {loop_lbl}", font=FONTS.get(26, 700), fill=self.TEXT_WHITE)

        # Patch Checklist Badges (y: 846..1094 -> above SUB_Y0=1140)
        if t_s >= lock_t - 0.35:
            lp = _ease_out_back(_clamp01((t_s - (lock_t - 0.35)) / 0.4))
            draw.rounded_rectangle([56, 846, self.SAFE_RIGHT_LO, 1094], radius=24, fill=self.CARD_BG, outline=self.CYAN + (230,), width=3)
            self._draw_checkmark(draw, 114, 912, 46, self.EMERALD)
            draw.text((160, 892), f"호가 제한 {tick_lim} 상향 패치 완료", font=FONTS.get(32, 800), fill=self.TEXT_WHITE)
            if lp > 0.35:
                self._draw_checkmark(draw, 114, 1020, 46, self.EMERALD)
                draw.text((160, 1000), f"10초 지연 제거 → {loop_lbl} 전환 완료", font=FONTS.get(32, 800), fill=self.CYAN)

    def _render_beat_5(self, draw: ImageDraw.ImageDraw, t_s: float, beat: Dict[str, Any], prog: float) -> None:
        cx_mid = (56 + self.SAFE_RIGHT_LO) // 2
        evs = beat.get("events", {})
        cta_t = float(evs.get("CTA_DROP", float(beat["start"]) + 2.8))

        # Hero Cliffhanger Card (y: 238..732)
        draw.rounded_rectangle([56, 238, self.SAFE_RIGHT_LO, 732], radius=28, fill=(13, 22, 44, 244), outline=self.GOLD + (235,), width=3)
        t_top = "NEXT LIVE SESSION"
        f_top = FONTS.get(26, 800)
        b_top = draw.textbbox((0, 0), t_top, font=f_top)
        draw.text((cx_mid - (b_top[2] - b_top[0]) // 2, 276), t_top, font=f_top, fill=self.GOLD)

        l1 = "내일 아침 09:00"
        f_l1 = FONTS.get(60, 900)
        b_l1 = draw.textbbox((0, 0), l1, font=f_l1)
        draw.text((cx_mid - (b_l1[2] - b_l1[0]) // 2, 332), l1, font=f_l1, fill=self.TEXT_WHITE)

        l2 = "TOP 5 시초 수급 · 눌림 실시간 추적" if self.is_surge else "패치된 시스템 첫 실전 가동"
        f_l2 = FONTS.get(36, 700)
        b_l2 = draw.textbbox((0, 0), l2, font=f_l2)
        draw.text((cx_mid - (b_l2[2] - b_l2[0]) // 2, 422), l2, font=f_l2, fill=self.CYAN)

        # Reveal banner inside card
        draw.rounded_rectangle([106, 510, 862, 682], radius=22, fill=(12, 46, 36, 245), outline=self.EMERALD + (240,), width=3)
        l3 = "내일 장 마감 후" if self.is_surge else "내일 오후 4시"
        f_l3 = FONTS.get(54, 900)
        b_l3 = draw.textbbox((0, 0), l3, font=f_l3)
        draw.text((cx_mid - (b_l3[2] - b_l3[0]) // 2, 534), l3, font=f_l3, fill=self.EMERALD)

        l4 = "TOP 5 검증 결과 바로 공개!" if self.is_surge else "진짜 첫 매매 영수증 공개!"
        f_l4 = FONTS.get(34, 800)
        b_l4 = draw.textbbox((0, 0), l4, font=f_l4)
        draw.text((cx_mid - (b_l4[2] - b_l4[0]) // 2, 612), l4, font=f_l4, fill=self.TEXT_WHITE)

        # Interactive Bouncing Subscribe Pill (y: 772..912 -> completely above SUB_Y0=1140!)
        cta_p = _ease_out_back(_clamp01((t_s - (cta_t - 0.6)) / 0.45)) if t_s >= cta_t - 0.6 else 0.75
        bounce = int(math.sin(max(0.0, t_s - float(beat["start"])) * 7.0) * 12.0)
        pill_y0 = 772 + min(20, int((1.0 - cta_p) * 24))
        pill_y1 = pill_y0 + 138
        draw.rounded_rectangle([106, pill_y0, 862, pill_y1], radius=69, fill=(225, 29, 72, 248), outline=(255, 228, 230, 230), width=3)

        # Vector Play Triangle inside CTA pill
        draw.ellipse([142, pill_y0 + 27, 226, pill_y0 + 111], fill=(255, 255, 255, 245))
        draw.polygon([(174, pill_y0 + 47), (174, pill_y0 + 91), (206, pill_y0 + 69)], fill=(225, 29, 72))

        cta_txt = str(beat.get("screen_labels", {}).get("cta", "구독하고 확인하기"))
        cf = FONTS.get(46, 900)
        draw.text((254, pill_y0 + 38), cta_txt, font=cf, fill=self.TEXT_WHITE)

        # Vector Bouncing Downward Pointer Arrow (y: 944..1044 -> ~100px above SUB_Y0=1140)
        ay = 944 + bounce
        draw.polygon([
            (cx_mid - 20, ay),
            (cx_mid + 20, ay),
            (cx_mid + 20, ay + 40),
            (cx_mid + 44, ay + 40),
            (cx_mid, ay + 84),
            (cx_mid - 44, ay + 40),
            (cx_mid - 20, ay + 40),
        ], fill=self.GOLD, outline=self.TEXT_WHITE)

    def _draw_subtitle_band(self, draw: ImageDraw.ImageDraw, clause: Optional[Dict[str, Any]]) -> None:
        if not clause:
            return
        text = str(clause.get("display", "")).strip()
        if not text:
            return
        hl = str(clause.get("highlight", "")).strip()
        lines = [ln.strip() for ln in text.split("\n") if ln.strip()] or [text]
        lines = lines[:2]

        # 폰트 크기 자동 맞춤 (Safe width <= 780px)
        fsize = 46
        font = FONTS.get(fsize, 800)
        for cand in (48, 44, 40, 36):
            f_test = FONTS.get(cand, 800)
            if max(f_test.getlength(ln) for ln in lines) <= 770:
                font = f_test
                fsize = cand
                break

        line_h = int(fsize * 1.24)
        total_h = len(lines) * line_h + 28
        box_w = int(min(840, max(font.getlength(ln) for ln in lines) + 64))
        cx_mid = (56 + self.SAFE_RIGHT_LO) // 2
        y_mid = (self.SUB_Y0 + self.SUB_Y1) // 2
        bx0 = cx_mid - box_w // 2
        by0 = max(self.SUB_Y0, y_mid - total_h // 2)
        bx1 = cx_mid + box_w // 2
        by1 = min(self.SUB_Y1, by0 + total_h)

        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=20, fill=(9, 13, 24, 232), outline=(0, 240, 255, 190), width=2)

        cur_y = by0 + 14
        for ln in lines:
            lw = font.getlength(ln)
            cur_x = cx_mid - lw * 0.5
            if hl and hl in ln:
                pre, post = ln.split(hl, 1)
                if pre:
                    draw.text((cur_x, cur_y), pre, font=font, fill=self.TEXT_WHITE)
                    cur_x += font.getlength(pre)
                draw.text((cur_x, cur_y), hl, font=font, fill=self.GOLD)
                cur_x += font.getlength(hl)
                if post:
                    draw.text((cur_x, cur_y), post, font=font, fill=self.TEXT_WHITE)
            else:
                draw.text((cur_x, cur_y), ln, font=font, fill=self.TEXT_WHITE)
            cur_y += line_h

    def render_frame_pil(self, t_s: float) -> Image.Image:
        canvas_pil = self.base_bg_pil.copy()
        draw = ImageDraw.Draw(canvas_pil, "RGBA")

        beat_idx, beat, prog = self._active_beat(t_s)
        total_dur = float(self.timeline["total_duration"])
        self._draw_top_hud(draw, t_s, beat_idx, total_dur)

        bid = beat["id"]
        if bid == "B1":
            self._render_beat_1(draw, t_s, beat, prog)
        elif bid == "B2":
            self._render_beat_2(draw, t_s, beat, prog)
        elif bid == "B3":
            self._render_beat_3(canvas_pil, draw, t_s, beat, prog)
        elif bid == "B4":
            self._render_beat_4(draw, t_s, beat, prog)
        else:
            self._render_beat_5(draw, t_s, beat, prog)

        clause = self._active_clause(t_s, beat)
        self._draw_subtitle_band(draw, clause)
        return canvas_pil

    def render_frame(self, t_s: float) -> np.ndarray:
        return np.asarray(self.render_frame_pil(t_s), dtype=np.uint8)


# ──────────────────────────────────────────────────────────────────────
# FFmpeg rawvideo 파이프 인코딩 & 키프레임 추출
# ──────────────────────────────────────────────────────────────────────

def encode_shorts_mp4(
    receipt_payload: Dict[str, Any],
    timeline: Dict[str, Any],
    master_wav: str,
    out_mp4: str,
    fps: int = DEFAULT_FPS,
    keyframes_dir: Optional[str] = None,
) -> Dict[str, Any]:
    os.makedirs(os.path.dirname(os.path.abspath(out_mp4)), exist_ok=True)
    engine = DarkQuantVisualEngine(receipt_payload, timeline)
    total_dur = float(timeline["total_duration"])
    total_frames = max(1, int(math.ceil(total_dur * fps)))

    cmd = [
        _which_ffmpeg("ffmpeg"), "-y", "-v", "error",
        "-f", "rawvideo", "-vcodec", "rawvideo",
        "-pix_fmt", "rgb24",
        "-s", f"{DEFAULT_WIDTH}x{DEFAULT_HEIGHT}",
        "-r", str(fps),
        "-i", "pipe:0",
        "-i", master_wav,
        "-c:v", "libx264", "-preset", "fast", "-crf", "18",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-c:a", "aac", "-b:a", "192k", "-shortest",
        out_mp4,
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, **_WIN_NO_WINDOW)
    assert proc.stdin is not None
    stderr_out = ""
    try:
        for f_idx in range(total_frames):
            t_s = f_idx / float(fps)
            frame_pil = engine.render_frame_pil(t_s)
            proc.stdin.write(frame_pil.tobytes())
        proc.stdin.close()
        if proc.stderr is not None:
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace")
            proc.stderr.close()
        rc = proc.wait()
    except Exception:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        try:
            if proc.stderr and not proc.stderr.closed:
                proc.stderr.close()
        except Exception:
            pass
        proc.kill()
        proc.wait()
        raise
    if rc != 0:
        raise RuntimeError(f"FFmpeg 인코딩 실패 (rc={rc}): {stderr_out}")

    # 각 Beat 대표 키프레임 저장 (시각 검증용)
    saved_keyframes: List[str] = []
    if keyframes_dir:
        os.makedirs(keyframes_dir, exist_ok=True)
        for b in timeline["beats"]:
            mid_t = float(b["start"]) + float(b["duration"]) * 0.88
            kf = engine.render_frame(mid_t)
            kf_path = os.path.join(keyframes_dir, f"keyframe_{b['id']}.png")
            Image.fromarray(kf).save(kf_path)
            saved_keyframes.append(kf_path)

    return {"out_mp4": out_mp4, "frames": total_frames, "fps": fps, "keyframes": saved_keyframes}


def render_trade_receipt_shorts(
    receipt_path: str,
    out_mp4: Optional[str] = None,
    out_copy: Optional[str] = None,
    work_dir: Optional[str] = None,
    fps: int = DEFAULT_FPS,
    voice: str = DEFAULT_VOICE,
    rate: str = DEFAULT_RATE,
    pitch: str = DEFAULT_PITCH,
    no_tts: bool = False,
    keyframes_dir: Optional[str] = None,
    write_metadata: bool = True,
    meta_out_path: Optional[str] = None,
) -> Dict[str, Any]:
    """전체 쇼츠 렌더 엔드투엔드 진입점."""
    with open(receipt_path, "r", encoding="utf-8") as fp:
        receipt = json.load(fp)

    date_str = str(receipt.get("date") or "latest")
    tmp_root = os.path.join(PROJECT_ROOT, ".tmp")
    w_dir = work_dir or os.path.join(tmp_root, f"shorts_work_{date_str}")
    mp4_path = out_mp4 or os.path.join(tmp_root, f"trade_receipt_shorts_{date_str}.mp4")
    kf_dir = keyframes_dir if keyframes_dir is not None else os.path.join(w_dir, "keyframes")

    master_wav, timeline = build_audio_and_timeline(
        receipt, w_dir, voice=voice, rate=rate, pitch=pitch, no_tts=no_tts,
    )
    enc = encode_shorts_mp4(receipt, timeline, master_wav, mp4_path, fps=fps, keyframes_dir=kf_dir)

    if out_copy:
        os.makedirs(os.path.dirname(os.path.abspath(out_copy)), exist_ok=True)
        shutil.copy2(mp4_path, out_copy)

    if write_metadata:
        meta_path = meta_out_path or os.path.join(tmp_root, "sns_metadata_today.json")
        yt = receipt.get("youtube", {})
        meta_payload = {
            "date": date_str,
            "scenario": receipt.get("scenario"),
            "video_path": os.path.abspath(mp4_path),
            "copy_path": os.path.abspath(out_copy) if out_copy else None,
            "duration": timeline["total_duration"],
            "title": yt.get("title", ""),
            "description": yt.get("description", ""),
            "tags": yt.get("tags", []),
            "categoryId": yt.get("categoryId", "28"),
            "defaultLanguage": yt.get("defaultLanguage", "ko"),
            "pinned_comment": yt.get("pinned_comment", ""),
            "srt_path": os.path.abspath(os.path.join(w_dir, "subtitles.srt")),
        }
        os.makedirs(os.path.dirname(meta_path), exist_ok=True)
        with open(meta_path, "w", encoding="utf-8") as fp:
            json.dump(meta_payload, fp, ensure_ascii=False, indent=2)

    return {
        "out_mp4": mp4_path,
        "out_copy": out_copy,
        "master_wav": master_wav,
        "timeline": timeline,
        "frames": enc["frames"],
        "keyframes": enc["keyframes"],
    }


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="1080x1920 세로형 매매 영수증 쇼츠 렌더러")
    p.add_argument("--receipt", default=os.path.join(PROJECT_ROOT, ".tmp", "trade_receipt_latest.json"))
    p.add_argument("--out", default=None)
    p.add_argument("--out-copy", default=None)
    p.add_argument("--work-dir", default=None)
    p.add_argument("--fps", type=int, default=DEFAULT_FPS)
    p.add_argument("--voice", default=DEFAULT_VOICE)
    p.add_argument("--rate", default=DEFAULT_RATE)
    p.add_argument("--pitch", default=DEFAULT_PITCH)
    p.add_argument("--no-tts", action="store_true")
    p.add_argument("--keyframes-dir", default=None)
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    res = render_trade_receipt_shorts(
        receipt_path=args.receipt,
        out_mp4=args.out,
        out_copy=args.out_copy,
        work_dir=args.work_dir,
        fps=args.fps,
        voice=args.voice,
        rate=args.rate,
        pitch=args.pitch,
        no_tts=args.no_tts,
        keyframes_dir=args.keyframes_dir,
    )
    print(
        f"✅ [Shorts 렌더 완료] {res['out_mp4']} | "
        f"duration={res['timeline']['total_duration']:.2f}s | frames={res['frames']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
