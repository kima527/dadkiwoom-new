@echo off
chcp 65001 > nul
title 매일 정규장 마감 후 Top 5 관심종목 자동 업그레이드 작업 등록
cd /d "%~dp0"

set "TASK_NAME=KiwoomAutoUpgradeTop5Watchlist"
set "PY_BIN=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY_BIN=%~dp0.venv\Scripts\python.exe"
set "SCRIPT_CMD=\"%PY_BIN%\" -X utf8 \"%~dp0execution\find_top5_volatile_stocks.py\" --skip-if-updated-today"

echo ============================================================================
echo  매일 평일(월~금) 15:35 정규장 마감 후 자동으로 Top 5 관심종목을
echo  재스캔/업그레이드하는 Windows 작업 스케줄러를 등록합니다.
echo  (이미 봇 내부에서 15:32에 자동 업그레이드된 경우 토큰 보호를 위해 자동 스킵됨)
echo ============================================================================

schtasks /create /tn "%TASK_NAME%" /tr "%SCRIPT_CMD%" /sc weekly /d MON,TUE,WED,THU,FRI /st 15:35 /f
if %ERRORLEVEL% EQU 0 (
    echo ✅ 작업 등록 완료: %TASK_NAME% ^(평일 15:35 자동 실행^)
) else (
    echo ⚠️ 작업 등록 실패 ^(관리자 권한 또는 수동 실행 확인 필요^)
)
pause
