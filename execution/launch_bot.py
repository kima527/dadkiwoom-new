"""
Windows-safe launcher for trading_bot_holdings_only.py.

Called from single-line pure-ASCII .bat launchers so Windows cmd.exe never fails
on LF-only line endings, UTF-8 Korean echo lines, or chcp 65001 byte-offset quirks.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import traceback
from datetime import datetime

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
BOT_SCRIPT = os.path.join(PROJECT_ROOT, "execution", "trading_bot_holdings_only.py")
WATCHLIST_PATH = os.path.join(PROJECT_ROOT, "execution", "top5_volatile_watchlist.json")
DEFAULT_CONDITIONS = "Traiding,traiding,Traiding1,traiding1"


def _setup_windows_console(mode: str) -> None:
    """Configure UTF-8 console IO, window title, and disable QuickEdit hang on Windows."""
    if not sys.platform.startswith("win"):
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    try:
        k32 = ctypes.windll.kernel32
        k32.SetConsoleCP(65001)
        k32.SetConsoleOutputCP(65001)
        title = (
            "지정 5종목 1분봉 SMA(120<60,40 -> 1>120/5>120 · 40-120 DC) 매매봇"
            if mode == "top5"
            else "AI 보유·조건중복 Top10 1분봉 SMA(120<60,40 -> 1>120/5>120 · 40-120 DC) 매매봇"
        )
        k32.SetConsoleTitleW(title)

        # Prevent accidental mouse clicks in CMD from freezing live bot stdout (QuickEdit hang)
        h_in = k32.GetStdHandle(-10)
        old_mode = ctypes.c_uint32(0)
        if h_in and k32.GetConsoleMode(h_in, ctypes.byref(old_mode)):
            new_mode = (old_mode.value & ~0x0040) | 0x0080
            k32.SetConsoleMode(h_in, new_mode)
    except Exception:
        pass


def _ensure_bat_crlf(bat_path: str) -> None:
    """Normalize .bat files to Windows CRLF without UTF-8 BOM."""
    if not os.path.exists(bat_path):
        return
    try:
        with open(bat_path, "rb") as fp:
            raw = fp.read()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        normalized = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        if normalized != raw:
            with open(bat_path, "wb") as fp:
                fp.write(normalized)
    except Exception:
        pass


def build_bot_command(mode: str, extra_args: list[str] | None = None) -> list[str]:
    """Build subprocess command targeting trading_bot_holdings_only.py."""
    tail = list(extra_args or [])
    if mode == "top5":
        base_args = [
            "--no-condition",
            "--watchlist-file",
            WATCHLIST_PATH,
            "--interval",
            "3",
            "--fixed-qty",
            "2",
        ]
    elif mode == "condition":
        base_args = [
            "--condition",
            DEFAULT_CONDITIONS,
            "--min-overlap",
            "2",
            "--min-stay-sec",
            "30",
            "--interval",
            "5",
            "--fixed-qty",
            "2",
        ]
    else:
        raise ValueError(f"Unsupported launcher mode: {mode!r}")
    return [sys.executable, "-X", "utf8", BOT_SCRIPT, *base_args, *tail]


def _log_launcher_error(message: str) -> None:
    """Persist launcher errors to logs/bot_launcher.log so failures are never silent."""
    try:
        log_dir = os.path.join(PROJECT_ROOT, "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "bot_launcher.log")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as fp:
            fp.write(f"[{ts}] {message}\n")
    except Exception:
        pass


def _print_banner(mode: str) -> None:
    print("=" * 76)
    if mode == "top5":
        print(" [관심종목 Top5(지정 5종목/방어풀) 1분봉 SMA120 돌파 매매봇 - 조건검색 미사용]")
        print(" - 실시간 시세 전용 웹소켓(0B/0D) / 대상: execution\\top5_volatile_watchlist.json")
        print(" - 세션: 08:00~08:50(NXT) / 09:00~15:30(KRX) / 15:40~20:00(통합 애프터마켓)")
    else:
        print(" [실전 매매] 조건중복 4·3·2순 Top10 · 1분봉 SMA120 돌파/SMA40-120 매도 봇")
        print(" - 세션: 08:00~20:00 전세션 가동 (NXT 프리 / KRX 정규 / 통합 애프터마켓)")
    print(" - 조건: 1분봉 SMA 120<60 & 120<40 -> 1>120(+TEMA60>관문·고가 바닥확인 1차 50%) · 5>120(2차 50%)")
    print(" - 매도: 기준·세력선 변곡 전(-2% 여유) / 상승 후 TEMA60<기준·세력하단(50% 분할익절) + SMA 40-120 DC(잔량 전량매도)")
    print(f" - Python: {sys.executable}")
    print("=" * 76)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    mode = args[0] if args and args[0] in ("top5", "condition") else "top5"
    extra_args = args[1:] if args and args[0] in ("top5", "condition") else args
    is_help = any(flag in extra_args for flag in ("-h", "--help"))

    os.chdir(PROJECT_ROOT)
    _setup_windows_console(mode)

    if not is_help:
        for bat_name in ("holdings_bot_top5.bat", "holdings_bot.bat", "register_daily_top5_task.bat"):
            _ensure_bat_crlf(os.path.join(PROJECT_ROOT, bat_name))
        _print_banner(mode)

    cmd = build_bot_command(mode, extra_args)
    rc = 1
    try:
        res = subprocess.run(cmd, cwd=PROJECT_ROOT)
        rc = int(res.returncode)
    except KeyboardInterrupt:
        print("\n[중단] 사용자 요청(Ctrl+C)으로 봇을 종료합니다.")
        rc = 0
    except Exception:
        err_trace = traceback.format_exc()
        print(f"\n[ERROR] 봇 런처 실행 중 예외가 발생했습니다:\n{err_trace}")
        _log_launcher_error(err_trace)
        rc = 1

    if rc != 0 and not is_help:
        msg = f"봇이 비정상 종료되었습니다 (exit code: {rc}). logs/trading_bot_*.log 확인 필요."
        print(f"\n[ERROR] {msg}")
        _log_launcher_error(msg)

    is_interactive = bool(sys.stdin and sys.stdin.isatty())
    if not is_help and is_interactive:
        try:
            input("\n종료되었습니다. 창을 닫으려면 Enter 키를 누르세요...")
        except Exception:
            pass

    return rc


if __name__ == "__main__":
    raise SystemExit(main())
