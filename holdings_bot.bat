@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY_BIN=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PY_BIN=%~dp0.venv\Scripts\python.exe"
echo ===============================================================================
echo   👑 [실전 매매] 조건중복 4·3·2순 Top10 · 1분봉 TEMA 5-20 GC · 관문고가선 봇
echo   [매수: TEMA 5-20 GC 관심 -^> 급등관문고가선 50%% + RSI 70 50%%]
echo   [매도: 세력선 돌파 후 기준선 50%% 익절(미돌파 전량) / 절대손절 TEMA 60-120 DC]
echo ===============================================================================
echo.
echo [1. 세션] ⏰ 평일 08:00~20:00 전세션 가동 (NXT 프리/KRX 정규/16:00~20:00 통합 애프터마켓)
echo [2. 엄선] 🔥 조건검색 4개식 체류인증 중복 4·3·2순 Top10 엄선 (1종목 순환매매)
echo [3. 자동업] 🔄 매일 15:32+ 장마감 후 AI 상하이격도 Top5 관심종목 자동 업그레이드
echo [4. 수량] 🎯 고정 2주 실전 매매 (계좌 예수금 조회 TR 생략 · 기존 계좌 보유분 절대 보호)
echo ===============================================================================
echo.
"%PY_BIN%" -X utf8 "execution\trading_bot_holdings_only.py" --condition "Traiding,traiding,Traiding1,traiding1" --min-overlap 2 --min-stay-sec 30 --interval 5 --fixed-qty 2
pause
