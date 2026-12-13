#!/bin/sh
cd "$(dirname "$0")" || exit 1
echo "[1/2] 필요한 패키지 설치..."
python3 -m pip install -q -r requirements.txt
echo
echo "[2/2] DEMO 모드: http://localhost:8080  (가상 시세 · 실제 주문 없음)"
echo
python3 server.py --demo
