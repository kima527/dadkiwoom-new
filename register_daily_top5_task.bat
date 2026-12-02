@echo off
setlocal EnableExtensions
chcp 65001 > nul
title Register Daily Top5 Upgrade Task
cd /d "%~dp0"

set "TASK_NAME=KiwoomAutoUpgradeTop5Watchlist"
set "PY_BIN=%~dp0.venv\Scripts\python.exe"
if not exist "%PY_BIN%" set "PY_BIN=python"

echo ============================================================================
echo  매일 평일(월~금) 15:35 정규장 마감 후 자동으로 Top 5 관심종목을
echo  재스캔/업그레이드하는 Windows 작업 스케줄러를 등록합니다.
echo  (이미 봇 내부에서 15:32에 자동 업그레이드된 경우 토큰 보호를 위해 자동 스킵됨)
echo ============================================================================

powershell -NoProfile -ExecutionPolicy Bypass -Command "$act = New-ScheduledTaskAction -Execute '%PY_BIN%' -Argument '-X utf8 \"%~dp0execution\find_top5_volatile_stocks.py\" --skip-if-updated-today' -WorkingDirectory '%~dp0'; $trg = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 15:35; Register-ScheduledTask -TaskName '%TASK_NAME%' -Action $act -Trigger $trg -Force | Out-Null"
if %ERRORLEVEL% EQU 0 (
    echo [OK] 작업 등록 완료: %TASK_NAME% ^(평일 15:35 자동 실행^)
) else (
    echo [WARN] 작업 등록 실패 ^(관리자 권한 또는 수동 실행 확인 필요^)
)
echo.
pause
