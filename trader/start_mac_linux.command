#!/bin/sh
cd "$(dirname "$0")" || exit 1
echo "[1/2] 필요한 패키지 설치..."
python3 -m pip install -q -r requirements.txt
echo
echo "[2/2] 대시보드: http://localhost:8080  (끄려면 Ctrl+C)"
echo "      처음이면 DRY_RUN=true 상태입니다. 주문은 나가지 않습니다."
echo
python3 server.py
