# -*- coding: utf-8 -*-
"""
매일 장 마감 후(16:00) 자동 매매 영수증 쇼츠 생성 · 검증 · 업로드 통합 오케스트레이터.

실행 순서:
  1. 싱글 인스턴스 락 확보 (logs/shorts_pipeline.lock)
  2. (옵션) --trading-days-only 휴장일 체크
  3. shorts_receipt_builder -> 영수증 JSON & 120틱 차트 추출
  4. render_trade_receipt_shorts -> 1080x1920 MP4 + Edge-TTS + SFX + -14 LUFS 마스터링
  5. ffprobe 무결성 검사 (해상도 1080x1920, H.264/yuv420p, AAC, 재생시간)
  6. upload_youtube_shorts -> YouTube Shorts Resumable Upload & 고정 댓글 게시
     (토큰 미인증 시 EXIT_AUTH_REQUIRED=2 반환 및 텔레그램 1-Click 안내)

사용 예:
    python execution/run_shorts_pipeline.py --receipt-json .tmp/cafe24_20261208_receipt.json --out-copy D:\\DailyQuant\\Cafe24_DryRun_Receipt_Shorts_20261208.mp4 --dry-run-upload
    python execution/run_shorts_pipeline.py --trading-days-only --non-interactive --notify-telegram
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from execution.render_trade_receipt_shorts import DEFAULT_FPS, render_trade_receipt_shorts
from execution.shorts_receipt_builder import build_shorts_receipt
from execution.upload_youtube_shorts import (
    EXIT_AUTH_REQUIRED,
    EXIT_ERROR,
    EXIT_OK,
    AuthRequiredError,
    upload_youtube_shorts,
)

DEFAULT_LOCK_PATH = os.path.join(PROJECT_ROOT, "logs", "shorts_pipeline.lock")

_KRX_HOLIDAYS = {
    "20260101", "20260216", "20260217", "20260218", "20260302",
    "20260501", "20260505", "20260525", "20260603", "20260606",
    "20260815", "20260817", "20260924", "20260925", "20260926",
    "20261003", "20261005", "20261009", "20261225", "20261231",
}


def _setup_logger(target_date: str) -> logging.Logger:
    log_dir = os.path.join(PROJECT_ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"shorts_pipeline_{target_date}.log")
    logger = logging.getLogger("shorts_pipeline")
    logger.setLevel(logging.INFO)
    for h in list(logger.handlers):
        try:
            h.close()
        except Exception:
            pass
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    if (
        sys.stdout is not None
        and not getattr(sys.stdout, "closed", False)
        and getattr(sys.stdout, "name", "") != os.devnull
    ):
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    return logger


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


@contextmanager
def _single_instance_lock(lock_path: str, stale_sec: float = 7200.0) -> Iterator[None]:
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
            break
        except FileExistsError:
            stale = False
            try:
                mtime = os.path.getmtime(lock_path)
                with open(lock_path, "r", encoding="ascii", errors="ignore") as fp:
                    raw = fp.read().strip()
                prev_pid = int(raw) if raw.isdigit() else -1
                if (time.time() - mtime) > stale_sec or (prev_pid > 0 and not _pid_alive(prev_pid)):
                    stale = True
            except Exception:
                stale = True
            if stale:
                try:
                    os.remove(lock_path)
                except OSError:
                    pass
                continue
            raise RuntimeError(f"다른 쇼츠 파이프라인 인스턴스가 이미 실행 중입니다: {lock_path}")
    try:
        yield
    finally:
        try:
            if os.path.exists(lock_path):
                os.remove(lock_path)
        except OSError:
            pass


def is_krx_trading_day(target_date: str, log_dir: Optional[str] = None) -> bool:
    td = target_date.replace("-", "")[:8]
    dt = datetime.strptime(td, "%Y%m%d")
    if dt.weekday() >= 5 or td in _KRX_HOLIDAYS:
        return False
    if log_dir:
        j_p = os.path.join(log_dir, f"scalp_120t_{td}.jsonl")
        t_p = os.path.join(log_dir, f"scalp_120t_{td}.log")
        if not os.path.exists(j_p) and not os.path.exists(t_p):
            # 봇 로그가 전혀 생성되지 않은 날(휴장일 또는 비가동일)은 거래 없음 간주
            return False
    return True


def verify_mp4_with_ffprobe(mp4_path: str) -> Dict[str, Any]:
    """ffprobe로 MP4 해상도·코덱·오디오·길이를 엄격히 검증."""
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    cmd = [
        ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", mp4_path,
    ]
    kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "check": True}
    if sys.platform.startswith("win") and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    res = subprocess.run(cmd, **kwargs)
    info = json.loads(res.stdout)
    streams = info.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v_stream is None:
        raise RuntimeError("MP4에 비디오 스트림이 없습니다.")
    if a_stream is None:
        raise RuntimeError("MP4에 오디오 스트림이 없습니다.")
    w = int(v_stream.get("width", 0))
    h = int(v_stream.get("height", 0))
    pix = str(v_stream.get("pix_fmt", ""))
    v_codec = str(v_stream.get("codec_name", ""))
    a_codec = str(a_stream.get("codec_name", ""))
    dur = float((info.get("format") or {}).get("duration") or v_stream.get("duration") or 0.0)
    if (w, h) != (1080, 1920):
        raise RuntimeError(f"비정상 해상도 {w}x{h} (기대 1080x1920)")
    if pix != "yuv420p":
        raise RuntimeError(f"비정상 픽셀 포맷 {pix} (기대 yuv420p)")
    if dur < 3.0:
        raise RuntimeError(f"비정상 짧은 길이 {dur:.2f}s")
    return {
        "width": w,
        "height": h,
        "pix_fmt": pix,
        "video_codec": v_codec,
        "audio_codec": a_codec,
        "duration": round(dur, 3),
        "size_bytes": os.path.getsize(mp4_path),
    }


def _redact_secrets(msg: str) -> str:
    msg = re.sub(r"bot\d+:[A-Za-z0-9_-]{20,}", "bot<REDACTED>", str(msg))
    return msg


def _send_telegram_text(text: str) -> bool:
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
    except Exception:
        pass
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    import urllib.parse
    import urllib.request

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text[:3900]}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception as exc:
        print(f"⚠️ Telegram 알림 전송 실패: {_redact_secrets(str(exc))}", file=sys.stderr)
        return False


def run_shorts_pipeline(
    target_date: Optional[str] = None,
    receipt_json: Optional[str] = None,
    out_mp4: Optional[str] = None,
    out_copy: Optional[str] = None,
    fps: int = DEFAULT_FPS,
    no_tts: bool = False,
    trading_days_only: bool = False,
    dry_run_upload: bool = False,
    skip_upload: bool = False,
    non_interactive: bool = False,
    privacy: str = "public",
    publish_at: Optional[str] = None,
    post_comment: bool = True,
    notify_telegram: bool = False,
    lock_path: str = DEFAULT_LOCK_PATH,
    token_path: Optional[str] = None,
    youtube_service: Any = None,
    tmp_dir: Optional[str] = None,
    work_dir: Optional[str] = None,
    last_upload_path: Optional[str] = None,
    source: str = "trade",
    picks_json: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    td = (target_date or datetime.now().strftime("%Y%m%d")).replace("-", "")[:8]
    logger = _setup_logger(td)
    src_mode = str(source or "trade").strip().lower()
    is_surge_src = (src_mode == "tomorrow-surge")

    if trading_days_only and not receipt_json and not picks_json:
        if is_surge_src:
            t_check = os.path.join(tmp_dir or os.path.join(PROJECT_ROOT, ".tmp"), f"tomorrow_surge_picks_{td}.json")
            if not os.path.exists(t_check):
                logger.info("당일 유망주 파일(%s) 없음(휴장일 등)으로 쇼츠 파이프라인을 건너뜁니다.", td)
                return EXIT_OK, {"status": "SKIPPED_NON_TRADING_DAY", "date": td}
        else:
            log_dir = os.path.join(PROJECT_ROOT, "logs")
            if not is_krx_trading_day(td, log_dir=log_dir):
                logger.info("비거래일/휴장일(%s)이므로 쇼츠 파이프라인을 건너뜁니다.", td)
                return EXIT_OK, {"status": "SKIPPED_NON_TRADING_DAY", "date": td}

    t_dir = tmp_dir or os.path.join(PROJECT_ROOT, ".tmp")
    meta_out = os.path.join(t_dir, "sns_metadata_tomorrow_surge.json" if is_surge_src else "sns_metadata_today.json")
    eff_mp4 = out_mp4 or (os.path.join(t_dir, f"tomorrow_surge_shorts_{td}.mp4") if is_surge_src else None)
    eff_work_dir = work_dir or (os.path.join(t_dir, f"surge_shorts_work_{td}") if is_surge_src else None)
    eff_last_upload = last_upload_path or (os.path.join(t_dir, "last_uploaded_youtube_surge.json") if is_surge_src else None)

    with _single_instance_lock(lock_path):
        logger.info("=== Shorts 파이프라인 시작 (date=%s, source=%s) ===", td, src_mode)

        # 1. 영수증 데이터 빌드
        receipt_out = os.path.join(
            t_dir,
            f"tomorrow_surge_receipt_{td}.json" if is_surge_src else f"trade_receipt_{td}.json",
        )
        receipt = build_shorts_receipt(
            target_date=td,
            receipt_json=receipt_json,
            out_path=receipt_out,
            also_latest=(tmp_dir is None),
            source=src_mode,
            picks_json=picks_json,
        )
        tr = receipt["trade_receipt"]
        logger.info(
            "1/4 영수증 빌드 완료: %s(%s) %s | %+.2f%% | scenario=%s",
            tr["ticker_name"], tr["ticker_code"], tr["mode"], float(tr["return_pct"]), receipt["scenario"],
        )

        # 2. 영상 렌더링
        render_res = render_trade_receipt_shorts(
            receipt_path=receipt_out,
            out_mp4=eff_mp4,
            out_copy=out_copy,
            work_dir=eff_work_dir,
            fps=fps,
            no_tts=no_tts,
            write_metadata=True,
            meta_out_path=meta_out,
        )
        mp4_path = render_res["out_mp4"]
        logger.info(
            "2/4 영상 렌더 완료: %s | duration=%.2fs | frames=%d",
            mp4_path, render_res["timeline"]["total_duration"], render_res["frames"],
        )

        # 3. ffprobe 검증
        probe = verify_mp4_with_ffprobe(mp4_path)
        logger.info(
            "3/4 ffprobe 무결성 통과: %dx%d %s/%s | %.2fs | %.2f MB",
            probe["width"], probe["height"], probe["video_codec"], probe["audio_codec"],
            probe["duration"], probe["size_bytes"] / (1024.0 * 1024.0),
        )

        # 4. YouTube 업로드
        upload_res: Dict[str, Any] = {"status": "SKIPPED_UPLOAD"}
        exit_code = EXIT_OK
        if not skip_upload:
            try:
                kw: Dict[str, Any] = {
                    "meta_path": meta_out,
                    "video_path": mp4_path,
                    "privacy": privacy,
                    "publish_at": publish_at,
                    "post_comment": post_comment,
                    "dry_run": dry_run_upload,
                    "non_interactive": non_interactive,
                    "youtube_service": youtube_service,
                }
                if token_path:
                    kw["token_path"] = token_path
                if eff_last_upload:
                    kw["last_upload_path"] = eff_last_upload
                upload_res = upload_youtube_shorts(**kw)
                logger.info("4/4 YouTube 처리 결과: %s", json.dumps(upload_res, ensure_ascii=False))
            except AuthRequiredError as exc:
                exit_code = EXIT_AUTH_REQUIRED
                upload_res = {"status": "AUTH_REQUIRED", "message": str(exc)}
                logger.warning("4/4 YouTube 인증 필요 (exit=2): %s", exc)
                if notify_telegram:
                    _send_telegram_text(
                        f"⚠️ [Shorts 업로드 인증 대기]\n"
                        f"영상 생성 완료: {os.path.basename(mp4_path)} ({probe['duration']:.1f}s)\n"
                        f"PC에서 아래 명령으로 구글 로그인 1회 인증을 완료해주세요:\n"
                        f"python execution\\upload_youtube_shorts.py --authenticate"
                    )
                return exit_code, {
                    "status": "AUTH_REQUIRED",
                    "receipt": receipt,
                    "render": render_res,
                    "ffprobe": probe,
                    "upload": upload_res,
                }

        if notify_telegram and exit_code == EXIT_OK:
            url_txt = upload_res.get("url") or upload_res.get("status", "")
            tg_tag = "[내일의 급등유망주 쇼츠 완료]" if src_mode == "tomorrow-surge" else "[일일 매매 쇼츠 완료]"
            _send_telegram_text(
                f"🎬 {tg_tag} {tr['ticker_name']}({tr['ticker_code']}) "
                f"{float(tr['return_pct']):+.2f}%\n"
                f"영상: {os.path.basename(mp4_path)} ({probe['duration']:.1f}s)\n"
                f"YouTube: {url_txt}"
            )

        return exit_code, {
            "status": "OK",
            "receipt": receipt,
            "render": render_res,
            "ffprobe": probe,
            "upload": upload_res,
        }


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="매매 영수증 쇼츠 자동 생성·검증·업로드 오케스트레이터")
    p.add_argument("--date", default=None, help="대상 거래일 YYYYMMDD (기본: 오늘)")
    p.add_argument("--source", choices=("trade", "tomorrow-surge"), default="trade", help="영상 소스 모드 (trade | tomorrow-surge)")
    p.add_argument("--picks-json", default=None, help="tomorrow-surge 모드용 명시적 유망주 JSON 경로")
    p.add_argument("--receipt-json", default=None, help="특정 영수증 JSON 수동 override")
    p.add_argument("--out", default=None)
    p.add_argument("--out-copy", default=None)
    p.add_argument("--fps", type=int, default=DEFAULT_FPS)
    p.add_argument("--no-tts", action="store_true")
    p.add_argument("--trading-days-only", action="store_true")
    p.add_argument("--dry-run-upload", action="store_true")
    p.add_argument("--skip-upload", action="store_true")
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--privacy", choices=("public", "unlisted", "private"), default="public")
    p.add_argument("--publish-at", default=None)
    p.add_argument("--no-post-comment", action="store_true")
    p.add_argument("--notify-telegram", action="store_true")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="replace")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8", errors="replace")
    args = _parse_args(argv)
    try:
        rc, _ = run_shorts_pipeline(
            target_date=args.date,
            receipt_json=args.receipt_json,
            out_mp4=args.out,
            out_copy=args.out_copy,
            fps=args.fps,
            no_tts=args.no_tts,
            trading_days_only=args.trading_days_only,
            dry_run_upload=args.dry_run_upload,
            skip_upload=args.skip_upload,
            non_interactive=args.non_interactive,
            privacy=args.privacy,
            publish_at=args.publish_at,
            post_comment=not args.no_post_comment,
            notify_telegram=args.notify_telegram,
            source=args.source,
            picks_json=args.picks_json,
        )
        return rc
    except Exception as exc:
        print(f"❌ [Shorts 파이프라인 실패] {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
