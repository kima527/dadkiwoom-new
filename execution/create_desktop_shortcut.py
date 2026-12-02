"""
execution/create_desktop_shortcut.py - 바탕화면 AI Top 5 자동매매 봇 바로가기(.lnk) 및 아이콘(.ico) 생성기
"""

import os
import sys
import zlib
import struct
import subprocess

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CURRENT_DIR)
TARGET_BAT = os.path.join(PROJECT_ROOT, "holdings_bot_top5.bat")
ICON_PATH = os.path.join(CURRENT_DIR, "top5_bot.ico")
SHORTCUT_NAME = "AI Top5 자동매매봇.lnk"


def _encode_png_rgba(size: int, pixels: list[tuple[int, int, int, int]]) -> bytes:
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        row_start = y * size
        for x in range(size):
            raw.extend(pixels[row_start + x])

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), 9)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def build_candlestick_icon(icon_path: str) -> str:
    """64x64 / 32x32 / 16x16 고해상도 캔들차트+돌파선 RGBA Windows 아이콘(.ico) 생성"""
    def _render(sz: int) -> bytes:
        cx = cy = (sz - 1) / 2.0
        half_box = sz * 0.46
        corner = sz * 0.14
        pixels: list[tuple[int, int, int, int]] = []
        for y in range(sz):
            v = y / max(1, sz - 1)
            for x in range(sz):
                u = x / max(1, sz - 1)
                dx = max(abs(x - cx) - (half_box - corner), 0.0)
                dy = max(abs(y - cy) - (half_box - corner), 0.0)
                dist = (dx * dx + dy * dy) ** 0.5 - corner
                if dist > 0.7:
                    pixels.append((0, 0, 0, 0))
                elif dist > -1.3:
                    pixels.append((56, 189, 248, 255))
                else:
                    col = (
                        int(15 + 12 * (1.0 - v)),
                        int(23 + 22 * (1.0 - v)),
                        int(42 + 40 * (1.0 - v)),
                        255,
                    )
                    # Candle bars (red -> emerald -> green -> gold)
                    if (abs(u - 0.23) <= 0.055 and 0.56 <= v <= 0.74) or (abs(u - 0.23) <= 0.015 and 0.46 <= v <= 0.80):
                        col = (239, 68, 68, 255)
                    if (abs(u - 0.41) <= 0.055 and 0.44 <= v <= 0.66) or (abs(u - 0.41) <= 0.015 and 0.34 <= v <= 0.74):
                        col = (34, 197, 94, 255)
                    if (abs(u - 0.59) <= 0.055 and 0.30 <= v <= 0.55) or (abs(u - 0.59) <= 0.015 and 0.22 <= v <= 0.62):
                        col = (34, 197, 94, 255)
                    if (abs(u - 0.77) <= 0.055 and 0.18 <= v <= 0.42) or (abs(u - 0.77) <= 0.015 and 0.12 <= v <= 0.48):
                        col = (250, 204, 21, 255)
                    # Rising golden breakout trendline
                    curve_v = 0.78 - 0.55 * (max(0.0, min(1.0, (u - 0.15) / 0.70)) ** 1.15)
                    if 0.15 <= u <= 0.85 and abs(v - curve_v) <= 0.032:
                        col = (253, 224, 71, 255)
                    pixels.append(col)
        return _encode_png_rgba(sz, pixels)

    images = [(sz, _render(sz)) for sz in (64, 32, 16)]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = []
    for sz, png_bytes in images:
        entries.append(struct.pack("<BBBBHHII", sz, sz, 0, 0, 1, 32, len(png_bytes), offset))
        offset += len(png_bytes)

    os.makedirs(os.path.dirname(icon_path), exist_ok=True)
    with open(icon_path, "wb") as f:
        f.write(header + b"".join(entries) + b"".join(png for _, png in images))
    return icon_path


def create_shortcut() -> str:
    if not os.path.exists(TARGET_BAT):
        raise FileNotFoundError(f"대상 실행 파일을 찾을 수 없습니다: {TARGET_BAT}")

    build_candlestick_icon(ICON_PATH)

    ps_script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$wsh = New-Object -ComObject WScript.Shell
$desktop = $wsh.SpecialFolders('Desktop')
$lnkPath = Join-Path $desktop '{SHORTCUT_NAME}'
$sc = $wsh.CreateShortcut($lnkPath)
$sc.TargetPath = '{TARGET_BAT}'
$sc.WorkingDirectory = '{PROJECT_ROOT}'
$sc.Description = 'AI Top 5 상하이격도 1분봉 자동매매 봇 (15:32+ 자동 갱신 · 통합 애프터마켓)'
$sc.IconLocation = '{ICON_PATH},0'
$sc.Save()
Write-Output $lnkPath
""".strip()

    res = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    lnk_path = res.stdout.strip().splitlines()[-1].strip()
    if not lnk_path or not os.path.exists(lnk_path):
        raise RuntimeError(f"바로가기 생성 확인 실패: stdout={res.stdout!r}, stderr={res.stderr!r}")

    for bat_name in ("holdings_bot_top5.bat", "holdings_bot.bat", "register_daily_top5_task.bat"):
        _ensure_bat_crlf(os.path.join(PROJECT_ROOT, bat_name))

    print(f"SHORTCUT_CREATED: {lnk_path}")
    print(f"TARGET: {TARGET_BAT}")
    print(f"ICON: {ICON_PATH} ({os.path.getsize(ICON_PATH)} bytes)")
    return lnk_path


def _ensure_bat_crlf(bat_path: str) -> None:
    """Normalize .bat line endings to Windows CRLF without UTF-8 BOM for cmd.exe."""
    if not os.path.exists(bat_path):
        return
    raw = open(bat_path, "rb").read()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    normalized = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    if normalized != raw or not raw.startswith(b"@echo"):
        with open(bat_path, "wb") as fp:
            fp.write(normalized)


if __name__ == "__main__":
    if sys.platform.startswith("win"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    create_shortcut()
