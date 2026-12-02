@echo off
chcp 65001 > nul
title AI Top 5 상하이격도 관심종목 1분봉 매매봇 (조건검색 미사용)
cd /d "%~dp0"
set "PY_BIN=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY_BIN=%~dp0.venv\Scripts\python.exe"

echo ============================================================================
echo  [AI 매니저 합의 Top 5 관심종목 1분봉 매매봇]
echo  - 조건검색 미사용 / 실시간 시세전용 웹소켓(0B/0D) 가동
echo  - 대상: execution\top5_volatile_watchlist.json (평일 15:32+ 자동 업그레이드)
echo  - 세션: 08:00~08:50(NXT) / 09:00~15:30(KRX) / 15:40~20:00(통합 애프터마켓)
echo  - 매수: 1분봉 TEMA 5-20 GC 관심 -^> 급등관문고가선 50%% + RSI 70 50%%
echo  - 매도: 세력선 돌파 후 기준선 50%% 익절(미돌파 전량) / 절대손절 TEMA 60-120 DC
echo ============================================================================

"%PY_BIN%" -X utf8 "execution\trading_bot_holdings_only.py" --condition "" --watchlist-file "execution\top5_volatile_watchlist.json" --interval 3 --fixed-qty 2
pause
