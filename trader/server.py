#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
토스 자동매매 봇 — 로컬 대시보드 (http://localhost:8080)

    python3 server.py          # 실 키 사용 (.env)
    python3 server.py --demo   # 키 없이 가상 시세로 화면만 확인
    python3 server.py --port 8080

대시보드는 127.0.0.1 에만 열립니다. 같은 네트워크의 다른 기기에서는 접속되지 않습니다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import Flask, jsonify, render_template, request

import bot as botmod
from bot import (BASE_DIR, EVENT_LOG, KILL_SWITCH, PRESET_ORDER, Engine, Runner,
                 Strategy, TossAPIError, apply_preset, build_engine, load_env,
                 load_strategy, preset_info, save_strategy, now_kst)

app = Flask(__name__, template_folder="templates", static_folder="static")
app.config["JSON_AS_ASCII"] = False
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024

STATE_LOCK = threading.RLock()
APP: Dict[str, Any] = {"engine": None, "runner": None, "error": None, "demo": False}


# ──────────────────────────────────────────────────────────────
# 엔진 준비
# ──────────────────────────────────────────────────────────────
def ensure_engine() -> Optional[Engine]:
    with STATE_LOCK:
        if APP["engine"] is not None:
            return APP["engine"]
        try:
            engine = build_engine(demo=APP["demo"], strategy=load_strategy())
            APP["engine"] = engine
            APP["runner"] = Runner(engine)
            APP["error"] = None
            return engine
        except TossAPIError as exc:
            APP["error"] = exc.friendly()
            return None
        except Exception as exc:  # noqa: BLE001
            APP["error"] = f"엔진 준비 실패: {exc}"
            return None


def read_events(limit: int = 60) -> List[dict]:
    if not EVENT_LOG.exists():
        return []
    try:
        with EVENT_LOG.open("rb") as fp:
            fp.seek(0, os.SEEK_END)
            size = fp.tell()
            block = min(size, 120_000)
            fp.seek(size - block)
            chunk = fp.read().decode("utf-8", errors="replace")
        lines = [ln for ln in chunk.splitlines() if ln.strip()]
        out = []
        for ln in lines[-limit:]:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out
    except OSError:
        return []


def connection_info(engine: Optional[Engine]) -> dict:
    cid = os.environ.get("TOSS_CLIENT_ID", "")
    return {
        "configured": bool(cid and os.environ.get("TOSS_CLIENT_SECRET")),
        "client_id_masked": (cid[:4] + "…" + cid[-2:]) if cid else "",
        "account_seq": os.environ.get("TOSS_ACCOUNT_SEQ", ""),
        "dry_run": engine.dry_run if engine else botmod.env_bool("DRY_RUN", True),
        "demo": APP["demo"],
        "error": APP["error"],
        "kill_switch": KILL_SWITCH.exists(),
        "base_url": botmod.BASE_URL,
        "paths": str(BASE_DIR),
        "server_time": now_kst().isoformat(timespec="seconds"),
    }


# ──────────────────────────────────────────────────────────────
# 라우트
# ──────────────────────────────────────────────────────────────
@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/state")
def api_state():
    engine = ensure_engine()
    payload: Dict[str, Any] = {
        "connection": connection_info(engine),
        "events": read_events(60),
        "strategy_file": str(botmod.STRATEGY_PATH),
        "presets": preset_info(),
        "ok": engine is not None,
    }
    if engine is not None:
        # 시작 전에도 사다리를 보여 줄 수 있도록 한 번 시세를 받아 둔다(30초 TTL).
        if not APP["runner"].running and not engine.state.get("last_price"):
            hit = APP.get("_quote_at", 0)
            if time.time() - hit > 30:
                APP["_quote_at"] = time.time()
                try:
                    p = engine.broker.last_price(engine.strategy.symbol)
                    if p:
                        with engine.lock:
                            engine.state["last_price"] = p
                            engine.state["last_price_at"] = now_kst().isoformat(timespec="seconds")
                except TossAPIError:
                    pass
                # 변동성 돌파의 돌파선을 시작 전에도 보여 주려고 당일 시가·전일 봉을 받아 둔다(캐시됨).
                try:
                    engine.refresh_day_context()
                except Exception:  # noqa: BLE001 - 화면이 죽지 않게
                    pass
        snap = engine.snapshot()
        snap["running"] = APP["runner"].running if APP["runner"] else snap["running"]
        payload.update(snap)
    else:
        payload.update({
            "running": False, "dry_run": botmod.env_bool("DRY_RUN", True), "broker": "none",
            "strategy": asdict(load_strategy()), "state": {}, "position": {"qty": 0, "avg": 0},
            "account": {"ok": False, "error": APP["error"] or "키 설정이 필요합니다."},
            "day_invested": 0, "day_limit": load_strategy().daily_limit_krw,
            "next_tranche": 1, "next_level": None, "ladder": [], "last_price": 0,
            "kill_switch": KILL_SWITCH.exists(), "cycles": 0,
        })
    return jsonify(payload)


@app.post("/api/start")
def api_start():
    engine = ensure_engine()
    if engine is None:
        return jsonify({"ok": False, "error": APP["error"] or "키 설정이 필요합니다."}), 400
    APP["runner"].start()
    return jsonify({"ok": True, "running": APP["runner"].running, "dry_run": engine.dry_run})


@app.post("/api/stop")
def api_stop():
    runner: Optional[Runner] = APP["runner"]
    if runner:
        runner.stop()
    return jsonify({"ok": True, "running": False})


@app.post("/api/strategy")
def api_strategy():
    body = request.get_json(silent=True) or {}
    current = load_strategy()
    allowed = set(Strategy().__dataclass_fields__)
    merged = {**asdict(current), **{k: v for k, v in body.items() if k in allowed}}
    new = Strategy(**merged).normalized()
    symbol_changed = new.symbol != current.symbol
    save_strategy(new)

    with STATE_LOCK:
        engine = APP["engine"]
        if engine is not None:
            engine.strategy = new
            if symbol_changed:
                engine.reset()
    return jsonify({"ok": True, "strategy": asdict(new), "reset": symbol_changed})


@app.post("/api/preset")
def api_preset():
    """고수 기법 프리셋 적용 — 매수/익절/손절/보유 규칙만 바꾸고 종목·금액은 그대로 둔다."""
    body = request.get_json(silent=True) or {}
    key = str(body.get("preset") or "").strip().lower()
    if APP["runner"] and APP["runner"].running:
        return jsonify({"ok": False, "error": "봇을 먼저 정지한 뒤 기법을 바꿔 주세요."}), 400
    current = load_strategy()
    try:
        new = apply_preset(current, key)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    save_strategy(new)
    mode_changed = new.mode != current.mode
    with STATE_LOCK:
        engine = APP["engine"]
        if engine is not None:
            engine.strategy = new
            if engine.state.get("position", {}).get("qty", 0) > 0:
                botmod.emit("info", f"기법을 {new.preset['label']}(으)로 바꿨습니다 — 보유 중이라 기존 상태는 그대로 두고 청산 규칙만 새로 적용합니다.")
    botmod.emit("info", f"기법 적용 — {new.preset['emoji']} {new.preset['label']}")
    return jsonify({"ok": True, "strategy": asdict(new), "mode_changed": mode_changed,
                    "preset": {"key": new.mode, "label": new.preset["label"],
                               "emoji": new.preset["emoji"], "rules": new.preset["rules"]}})


@app.post("/api/mode")
def api_mode():
    """가상 → 실거래 전환은 확인 문구가 있어야 통과한다."""
    body = request.get_json(silent=True) or {}
    dry = bool(body.get("dry_run", True))
    engine = ensure_engine()
    if not dry and str(body.get("ack", "")).strip() != "실거래":
        return jsonify({"ok": False, "error": "실거래 전환에는 확인 문구가 필요합니다."}), 400
    if engine is None:
        return jsonify({"ok": False, "error": APP["error"] or "키 설정이 필요합니다."}), 400
    if APP["runner"] and APP["runner"].running:
        return jsonify({"ok": False, "error": "봇을 먼저 정지한 뒤 모드를 바꿔 주세요."}), 400

    engine.dry_run = dry
    if hasattr(engine.broker, "dry_run"):
        engine.broker.dry_run = dry
    botmod.emit("info", f"모드 변경 — {'DRY_RUN(가상)' if dry else '실거래'}")
    return jsonify({"ok": True, "dry_run": dry})


@app.post("/api/reset")
def api_reset():
    engine = ensure_engine()
    if engine is None:
        return jsonify({"ok": False, "error": APP["error"] or "키 설정이 필요합니다."}), 400
    if APP["runner"] and APP["runner"].running:
        return jsonify({"ok": False, "error": "봇을 먼저 정지해 주세요."}), 400
    engine.reset()
    return jsonify({"ok": True})


@app.post("/api/base-price")
def api_base_price():
    body = request.get_json(silent=True) or {}
    try:
        price = int(float(body.get("base_price", 0)))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "숫자가 아닙니다."}), 400
    if price < 100:
        return jsonify({"ok": False, "error": "기준가가 너무 낮습니다."}), 400
    engine = ensure_engine()
    if engine is None:
        return jsonify({"ok": False, "error": APP["error"] or "키 설정이 필요합니다."}), 400
    engine.set_base_price(botmod.round_tick(price, "near"))
    return jsonify({"ok": True, "base_price": price})


@app.get("/api/events")
def api_events():
    try:
        limit = max(1, min(300, int(request.args.get("limit", 60))))
    except ValueError:
        limit = 60
    return jsonify({"ok": True, "events": read_events(limit)})


@app.get("/api/quote")
def api_quote():
    engine = ensure_engine()
    if engine is None:
        return jsonify({"ok": False, "error": APP["error"] or "키 설정이 필요합니다."}), 400
    symbol = (request.args.get("symbol") or engine.strategy.symbol).strip().upper()
    try:
        price = engine.broker.last_price(symbol)
        return jsonify({"ok": True, "symbol": symbol, "price": price})
    except TossAPIError as exc:
        return jsonify({"ok": False, "error": exc.friendly()}), 400


@app.get("/api/check")
def api_check():
    engine = ensure_engine()
    if engine is None:
        return jsonify({"ok": False, "error": APP["error"] or "키 설정이 필요합니다."}), 400
    info: Dict[str, Any] = {"ok": True, "steps": []}
    try:
        if hasattr(engine.broker, "client"):
            client = engine.broker.client
            client.token()
            info["steps"].append({"name": "토큰 발급", "ok": True})
            accounts = client.accounts()
            info["steps"].append({"name": f"계좌 {len(accounts)}개", "ok": bool(accounts)})
            if not client.account_seq and accounts:
                client.account_seq = accounts[0].get("accountSeq")
            power = client.buying_power("KRW")
            info["steps"].append({"name": f"매수 가능 {power:,.0f}원", "ok": True})
        price = engine.broker.last_price(engine.strategy.symbol)
        info["steps"].append({"name": f"현재가 {price:,.0f}원", "ok": price > 0})
    except TossAPIError as exc:
        info["ok"] = False
        info["error"] = exc.friendly()
        info["steps"].append({"name": "연결 점검", "ok": False})
    return jsonify(info)


@app.get("/favicon.ico")
def favicon():
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
           '<rect width="32" height="32" rx="8" fill="#3182F6"/>'
           '<path d="M6 22 13 14l5 4.5L26 8" stroke="#fff" stroke-width="3" fill="none" '
           'stroke-linecap="round" stroke-linejoin="round"/></svg>')
    return app.response_class(svg, mimetype="image/svg+xml")


def main() -> int:
    parser = argparse.ArgumentParser(description="토스 자동매매 대시보드")
    parser.add_argument("--demo", action="store_true", help="키 없이 가상 시세로 실행")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    parser.add_argument("--host", default="127.0.0.1", help="기본은 로컬 전용(127.0.0.1)")
    args = parser.parse_args()

    load_env()
    APP["demo"] = args.demo

    engine = ensure_engine()
    if args.demo:
        print("\n  DEMO 모드 — 실제 주문이 나가지 않습니다.\n")
    elif engine is None:
        print(f"\n  ! 엔진 준비 실패: {APP['error']}")
        print("    .env 를 채운 뒤 다시 실행하거나, 화면만 보려면 --demo 로 실행하세요.\n")
    elif engine.dry_run:
        print("\n  DRY_RUN=true — 주문은 로그로만 남습니다.\n")
    else:
        print("\n  ★ DRY_RUN=false — 실제 주문이 나갑니다. ★\n")

    print(f"  대시보드: http://{args.host}:{args.port}  (Ctrl+C 로 종료)\n")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False, threaded=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
