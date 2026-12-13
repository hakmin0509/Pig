@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/2] 필요한 패키지를 설치합니다...
python -m pip install -q -r requirements.txt 2>nul || py -m pip install -q -r requirements.txt
echo.
echo [2/2] 대시보드를 엽니다. 브라우저에서 http://localhost:8080 을 여세요.
echo      처음이면 DRY_RUN=true 상태입니다. 주문은 나가지 않습니다.
echo      끄려면 이 창에서 Ctrl+C 를 누르세요.
echo.
python server.py 2>nul || py server.py
pause
