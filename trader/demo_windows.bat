@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/2] 필요한 패키지를 설치합니다...
python -m pip install -q -r requirements.txt 2>nul || py -m pip install -q -r requirements.txt
echo.
echo [2/2] DEMO 모드로 엽니다 (가상 시세 · 실제 주문 없음)
echo      브라우저에서 http://localhost:8080
echo.
python server.py --demo 2>nul || py server.py --demo
pause
