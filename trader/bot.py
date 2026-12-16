#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
토스증권 Open API 자동매매 봇 — 국내주식 분할매수 · 익절 · 손절

기본값은 DRY_RUN=true 입니다. 실제 주문은 .env 에서 DRY_RUN=false 로 바꿔야 나갑니다.

실행 예)
    python3 bot.py               # 무한 루프 (poll 간격마다 한 주기)
    python3 bot.py --once        # 한 주기만 실행하고 종료
    python3 bot.py --check       # 키·계좌·시세 연결 점검
    python3 bot.py --simulate    # 분할매수 표만 계산해서 출력
    python3 bot.py --demo        # 키 없이 가상 시세로 동작 확인 (주문 안 나감)
    python3 bot.py --status      # 현재 상태 요약
    touch STOP                   # 킬 스위치: 이 파일이 있으면 매매를 멈춥니다

전략 설정은 같은 폴더의 strategy.json 에서 읽습니다(대시보드에서 수정 가능).
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import signal
import sys
import threading
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

try:
    from qlib_style import score_symbol
except ImportError:
    score_symbol = None  # type: ignore[assignment]

try:
    from market_context import base_rate_pct, investor_flow_krw, market_score_adjustment
except ImportError:
    base_rate_pct = investor_flow_krw = market_score_adjustment = None  # type: ignore[assignment]
try:
    from sector_context import sector_of, sector_score_adjustment
except ImportError:
    sector_of = sector_score_adjustment = None  # type: ignore[assignment]
try:
    from relative_strength_context import relative_strength_adjustment, relative_strength_pct
except ImportError:
    relative_strength_adjustment = relative_strength_pct = None  # type: ignore[assignment]

# ──────────────────────────────────────────────────────────────
# 경로 / 기본값
# ──────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
STRATEGY_PATH = BASE_DIR / "strategy.json"
STATE_PATH = BASE_DIR / "state.json"
EVENT_LOG = BASE_DIR / "trades.jsonl"
LOG_DIR = BASE_DIR / "logs"
TOKEN_CACHE = BASE_DIR / ".token_cache.json"
KILL_SWITCH = BASE_DIR / "STOP"

BASE_URL = os.environ.get("TOSS_BASE_URL", "https://openapi.tossinvest.com")
KST = timezone(timedelta(hours=9))

# KRX 호가 단위
def tick_size(price: float) -> int:
    p = abs(price)
    if p < 2_000:
        return 1
    if p < 5_000:
        return 5
    if p < 20_000:
        return 10
    if p < 50_000:
        return 50
    if p < 200_000:
        return 100
    if p < 500_000:
        return 500
    return 1_000


def round_tick(price: float, mode: str = "near") -> int:
    """호가 단위로 맞춘다. mode: near | up | down"""
    if price <= 0:
        return 0
    t = tick_size(price)
    if mode == "up":
        v = math.ceil(price / t) * t
    elif mode == "down":
        v = math.floor(price / t) * t
    else:
        v = round(price / t) * t
    return int(max(t, v))


def now_kst() -> datetime:
    return datetime.now(KST)


def parse_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=KST)
    except ValueError:
        return None


def mask(value: str, keep: int = 4) -> str:
    if not value:
        return "(없음)"
    if len(value) <= keep * 2:
        return value[:2] + "***"
    return value[:keep] + "…" + value[-2:]


# ──────────────────────────────────────────────────────────────
# .env 읽기 (python-dotenv 가 있으면 그것을, 없으면 직접 파싱)
# ──────────────────────────────────────────────────────────────
def load_env(path: Path = ENV_PATH) -> None:
    try:
        from dotenv import load_dotenv  # type: ignore
        load_dotenv(path, override=False)
        return
    except ImportError:
        pass

    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "y", "on")


# ──────────────────────────────────────────────────────────────
# 고수 단타 기법 프리셋 (미니앱·대시보드·봇이 같은 값을 쓴다)
# ──────────────────────────────────────────────────────────────
PRESETS: Dict[str, Dict[str, Any]] = {
    "pullback": {
        "label": "마하세븐식 눌림목 단타",
        "emoji": "🔥",
        "short": "눌림목",
        "desc": "추세가 살아 있는 종목이 잠깐 밀릴 때 나눠 들어가 3%에서 짧게 먹고, 2%에서 바로 손절합니다.",
        "rules": [
            "진입: 단기선(5) > 장기선(20) 상승 추세 확인",
            "당일 고점 대비 −1.0% 눌림 1차, −1.0% 더 밀리면 2차",
            "익절 +3.0% · 손절 −2.0%",
            "보유 60분 넘으면 시간 청산",
        ],
        "fields": {
            "mode": "pullback", "drop_step_pct": 1.0, "tranches": 2,
            "take_profit_pct": 3.0, "stop_loss_pct": 2.0, "pullback_pct": 1.0,
            "max_hold_minutes": 60, "exit_at_close": False, "close_before_minutes": 10,
        },
    },
    "breakout": {
        "label": "변동성 돌파 추세 단타",
        "emoji": "⚡",
        "short": "돌파",
        "desc": "전일 변동폭의 절반만큼 오늘 시가 위를 뚫으면 추세에 올라타고, 장 마감 전에 정리합니다.",
        "rules": [
            "진입: 현재가 ≥ 당일 시가 + 전일 변동폭 × k(0.5)",
            "1회 진입 · 분할 없음",
            "익절 +4.0% · 손절 −2.5%",
            "장 마감 10분 전 자동 청산",
        ],
        "fields": {
            "mode": "breakout", "drop_step_pct": 2.0, "tranches": 1,
            "take_profit_pct": 4.0, "stop_loss_pct": 2.5, "breakout_k": 0.5,
            "max_hold_minutes": 0, "exit_at_close": True, "close_before_minutes": 10,
        },
    },
    "mean_reversion": {
        "label": "짐 사이먼스식 평균회귀 분할매수",
        "emoji": "🧮",
        "short": "평균회귀",
        "desc": "우량주가 기준가에서 2%씩 빠질 때마다 나눠 담고, 평균 단가 +3%에서 통계적 반등을 팔아먹습니다.",
        "rules": [
            "진입: 기준가 −2%마다 5차까지 분할매수",
            "평균 단가 +3.0% 자동 익절",
            "손절 −5.0% (끌 수 있음)",
            "보유 시간 제한 없음 · 장 마감 청산 없음",
        ],
        "fields": {
            "mode": "mean_reversion", "drop_step_pct": 2.0, "tranches": 5,
            "take_profit_pct": 3.0, "stop_loss_pct": 5.0, "pullback_pct": 1.0,
            "max_hold_minutes": 0, "exit_at_close": False, "close_before_minutes": 10,
        },
    },
}
PRESET_ORDER = ["pullback", "breakout", "mean_reversion"]


def apply_preset(strategy: "Strategy", preset: str) -> "Strategy":
    """프리셋의 매수/익절/손절/보유 규칙만 갈아끼운다.

    종목·기준가·1회 금액·일일 한도는 사용자가 정한 값을 그대로 둔다.
    """
    key = str(preset or "").strip().lower()
    if key not in PRESETS:
        raise ValueError(f"알 수 없는 프리셋: {preset} (가능: {', '.join(PRESET_ORDER)})")
    data = asdict(strategy)
    data.update(PRESETS[key]["fields"])
    return Strategy(**data).normalized()


def preset_info() -> List[Dict[str, Any]]:
    """화면에 그대로 그릴 수 있는 프리셋 목록."""
    return [{"key": k, **{n: v for n, v in PRESETS[k].items() if n != "fields"},
             "fields": dict(PRESETS[k]["fields"])} for k in PRESET_ORDER]


# ──────────────────────────────────────────────────────────────
# 전략
# ──────────────────────────────────────────────────────────────
@dataclass
class Strategy:
    symbol: str = "005930"
    name: str = "삼성전자"
    base_price: Optional[int] = None      # None 이면 시작할 때 조회한 현재가
    drop_step_pct: float = 2.0            # 2차부터 이 폭만큼 더 떨어질 때마다
    tranches: int = 5
    take_profit_pct: float = 3.0
    stop_loss_pct: Optional[float] = 5.0  # None 이면 손절 끔
    per_buy_krw: int = 100_000
    daily_limit_krw: int = 500_000
    poll_seconds: int = 30
    market_hours_only: bool = True
    reenter_same_day: bool = False
    # ── 고수 기법 모드 ──
    mode: str = "mean_reversion"          # pullback | breakout | mean_reversion
    pullback_pct: float = 1.0             # 눌림목: 당일 고점 대비 1차 진입 폭
    breakout_k: float = 0.5               # 변동성 돌파: 전일 변동폭 계수 k
    max_hold_minutes: int = 0             # 0 이면 시간 청산 없음
    exit_at_close: bool = False           # 장 마감 전 청산
    close_before_minutes: int = 10        # 마감 몇 분 전에 청산할지
prev_day_range_pct: float = 2.0       # 일봉을 못 받을 때 쓰는 전일 변동폭 추정치
    # ── qlib 스타일 ──
    max_position_pct: float = 60.0        # 한 종목 최대 비중 (일일 한도 대비 %)
    fee_bps: float = 1.5                  # 수수료 (bp, 1bp=0.01%)
    slippage_bps: float = 5.0             # 슬리피지 추정 (bp)
    sell_tax_bps: float = 15.0            # 매도 세금 추정 (bp)
    min_score: float = 50.0               # 종목 점수 최소 기준 (0~100)

    def normalized(self) -> "Strategy":
        s = Strategy(**asdict(self))
        s.symbol = str(s.symbol).strip().upper()
        s.drop_step_pct = min(20.0, max(0.5, float(s.drop_step_pct or 2.0)))
        s.tranches = min(10, max(1, int(s.tranches or 5)))
        s.take_profit_pct = min(50.0, max(0.3, float(s.take_profit_pct or 3.0)))
        if s.stop_loss_pct is not None:
            s.stop_loss_pct = min(50.0, max(0.5, float(s.stop_loss_pct)))
        s.per_buy_krw = max(1_000, int(s.per_buy_krw or 100_000))
        s.daily_limit_krw = max(1_000, int(s.daily_limit_krw or 500_000))
        s.poll_seconds = min(600, max(3, int(s.poll_seconds or 30)))
        if s.base_price:
            s.base_price = int(s.base_price)
        s.mode = str(s.mode or "mean_reversion").strip().lower()
        if s.mode not in PRESETS:
            s.mode = "mean_reversion"
        s.pullback_pct = min(10.0, max(0.2, float(s.pullback_pct or 1.0)))
        s.breakout_k = min(1.0, max(0.1, float(s.breakout_k or 0.5)))
        s.max_hold_minutes = min(390, max(0, int(s.max_hold_minutes or 0)))
        s.exit_at_close = bool(s.exit_at_close)
        s.close_before_minutes = min(60, max(0, int(s.close_before_minutes if s.close_before_minutes is not None else 10)))
        s.prev_day_range_pct = min(10.0, max(0.2, float(s.prev_day_range_pct or 2.0)))
        s.max_position_pct = min(100.0, max(1.0, float(s.max_position_pct or 60.0)))
        s.fee_bps = min(100.0, max(0.0, float(s.fee_bps or 0.0)))
        s.slippage_bps = min(100.0, max(0.0, float(s.slippage_bps or 0.0)))
        s.sell_tax_bps = min(100.0, max(0.0, float(s.sell_tax_bps or 0.0)))
        s.min_score = min(100.0, max(0.0, float(s.min_score or 0.0)))
        return s

    @property
    def preset(self) -> Dict[str, Any]:
        return PRESETS.get(self.mode, PRESETS["mean_reversion"])

    def pullback_level(self, reference: float, n: int) -> int:
        """눌림목 n차 매수 신호가 — 고점 대비 (기본 폭 + (n-1)×분할 간격) 아래."""
        need = self.pullback_pct + max(0, n - 1) * self.drop_step_pct
        return round_tick(reference * (1 - need / 100.0), "down")

    def breakout_target(self, day_open: float, prev_range: float) -> int:
        """변동성 돌파 목표가 = 당일 시가 + 전일 변동폭 × k."""
        return round_tick(day_open + max(0.0, float(prev_range)) * self.breakout_k, "up")

    def level_price(self, base: float, n: int) -> int:
        """n차 매수 목표 단가 (기준가 대비 (n-1)×하락폭 아래)."""
        raw = base * (1 - self.drop_step_pct * (n - 1) / 100.0)
        return round_tick(raw, "down")

    def ladder(self, base: Optional[float] = None) -> List[Dict[str, Any]]:
        b = float(base or self.base_price or 0)
        if b <= 0:
            return []
        rows, cum = [], 0
        cap_krw = int(self.daily_limit_krw * self.max_position_pct / 100.0)
        per_buy = min(self.per_buy_krw, cap_krw)
        for n in range(1, self.tranches + 1):
            price = self.level_price(b, n)
            qty = int(per_buy // price) if price > 0 else 0
            amount = qty * price
            cum += amount
            rows.append({
                "n": n,
                "price": price,
                "drop_pct": round((price / b - 1) * 100, 2),
                "qty": qty,
                "amount": amount,
                "cum": cum,
                "over_limit": cum > min(self.daily_limit_krw, cap_krw),
            })
        return rows


def load_strategy(path: Path = STRATEGY_PATH) -> Strategy:
    if not path.exists():
        s = Strategy()
        save_strategy(s, path)
        return s
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return Strategy()
    allowed = {f for f in Strategy().__dataclass_fields__}
    return Strategy(**{k: v for k, v in data.items() if k in allowed}).normalized()


def save_strategy(s: Strategy, path: Path = STRATEGY_PATH) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(s), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ──────────────────────────────────────────────────────────────
# 로그
# ──────────────────────────────────────────────────────────────
def build_logger(verbose: bool = False) -> logging.Logger:
    LOG_DIR.mkdir(exist_ok=True)
    logger = logging.getLogger("tossbot")
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%H:%M:%S")

    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(fmt)

    fh = RotatingFileHandler(LOG_DIR / "bot.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s"))
    logger.addHandler(sh)
    logger.addHandler(fh)
    return logger


LOG = build_logger()


def emit(kind: str, message: str, **fields: Any) -> None:
    """대시보드가 읽는 이벤트 로그(trades.jsonl)."""
    rec = {"ts": now_kst().isoformat(timespec="seconds"), "kind": kind, "message": message}
    rec.update({k: v for k, v in fields.items() if v is not None})
    try:
        with EVENT_LOG.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
    level = {"error": logging.ERROR, "block": logging.WARNING, "fill": logging.INFO}.get(kind, logging.INFO)
    LOG.log(level, message)


# ──────────────────────────────────────────────────────────────
# 토스증권 Open API 클라이언트
# ──────────────────────────────────────────────────────────────
class TossAPIError(Exception):
    def __init__(self, message: str, status: Optional[int] = None,
                 code: Optional[str] = None, request_id: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.request_id = request_id

    def friendly(self) -> str:
        """초보자가 바로 조치할 수 있는 문장으로 바꾼다."""
        code = (self.code or "").lower()
        msg = str(self)
        if self.status == 403 or "ip" in code or "access_denied" in code:
            return ("403 허용 IP 차단 — 토스증권 WTS → 설정 → Open API → 허용 IP 관리에 "
                    "지금 이 컴퓨터의 공인 IP를 등록하세요. (확인: curl ifconfig.me)")
        if self.status == 401 and ("invalid_client" in code or "invalid_client" in msg.lower()):
            return "401 인증 실패 — client_id / client_secret 오타(앞뒤 공백 포함)를 확인하세요."
        if "token-revoked" in code or "token_revoked" in code:
            return "401 토큰 무효 — 같은 키로 다른 프로그램이 토큰을 새로 발급했습니다. 한 곳에서만 발급하세요."
        if "account-header-required" in code:
            return "400 계좌 헤더 필요 — TOSS_ACCOUNT_SEQ 값을 채우세요."
        if self.status == 429:
            return "429 요청 한도 초과 — 잠시 후 다시 시도합니다. (그룹별 초당 한도)"
        if "order-hours" in code:
            return "422 장 운영 시간이 아닙니다 — 정규장에만 주문이 접수됩니다."
        if "confirm-high-value" in code:
            return "400 1억원 이상 주문은 confirmHighValueOrder=true 가 필요합니다."
        return f"{self.status or ''} {code or ''} {msg}".strip()


class TossClient:
    """OAuth2 Client Credentials + 계좌 헤더(X-Tossinvest-Account)."""

    def __init__(self, client_id: str, client_secret: str,
                 account_seq: Optional[int] = None, timeout: int = 15):
        if not client_id or not client_secret:
            raise TossAPIError("TOSS_CLIENT_ID / TOSS_CLIENT_SECRET 이 비어 있습니다. .env 를 확인하세요.")
        self.client_id = client_id
        self.client_secret = client_secret
        self.account_seq = account_seq
        self.timeout = timeout
        self.http = requests.Session()
        self.http.headers.update({
            "Accept": "application/json",
            "User-Agent": "houseon-toss-autotrader/1.0",
        })
        self._token: Optional[str] = None
        self._token_exp: float = 0.0
        self._lock = threading.Lock()
        self._last_call: Dict[str, float] = {}
        self._load_cached_token()

    # ── 토큰 ──────────────────────────────────────────────
    def _load_cached_token(self) -> None:
        """토큰은 클라이언트당 1개뿐이다. 새로 발급하면 이전 토큰이 즉시 죽으므로
        파일에 저장해 두고 만료 전까지 재사용한다."""
        try:
            data = json.loads(TOKEN_CACHE.read_text(encoding="utf-8"))
            if data.get("client_id") == self.client_id and data.get("expires_at", 0) > time.time() + 120:
                self._token = data["access_token"]
                self._token_exp = data["expires_at"]
        except (OSError, json.JSONDecodeError, KeyError):
            pass

    def _save_cached_token(self) -> None:
        try:
            TOKEN_CACHE.write_text(json.dumps({
                "client_id": self.client_id,
                "access_token": self._token,
                "expires_at": self._token_exp,
            }), encoding="utf-8")
            os.chmod(TOKEN_CACHE, 0o600)
        except OSError:
            pass

    def token(self, force: bool = False) -> str:
        with self._lock:
            if not force and self._token and time.time() < self._token_exp - 60:
                return self._token
            self._throttle("AUTH", 0.25)
            try:
                res = self.http.post(
                    f"{BASE_URL}/oauth2/token",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                raise TossAPIError(f"토큰 요청 실패(네트워크): {exc}") from exc
            self._raise_for_error(res)
            data = res.json()
            self._token = data["access_token"]
            self._token_exp = time.time() + int(data.get("expires_in", 86_400)) - 60
            self._save_cached_token()
            LOG.info("액세스 토큰 발급 완료 (만료까지 %s초)", data.get("expires_in"))
            return self._token

    # ── 요청 ──────────────────────────────────────────────
    def _throttle(self, group: str, min_interval: float) -> None:
        last = self._last_call.get(group, 0.0)
        wait = min_interval - (time.time() - last)
        if wait > 0:
            time.sleep(wait)
        self._last_call[group] = time.time()

    def _raise_for_error(self, res: requests.Response) -> None:
        if res.status_code < 400:
            return
        code, msg, rid = None, res.text[:300], res.headers.get("X-Request-Id") or res.headers.get("cf-ray")
        try:
            err = res.json().get("error") or {}
            code = err.get("code")
            msg = err.get("message") or msg
            rid = err.get("requestId") or rid
        except (ValueError, AttributeError):
            pass
        raise TossAPIError(msg, status=res.status_code, code=code, request_id=rid)

    def request(self, method: str, path: str, *, params: Optional[dict] = None,
                body: Optional[dict] = None, account: bool = False,
                group: str = "DEFAULT", min_interval: float = 0.0,
                retries: int = 3, _auth_retry: bool = True) -> dict:
        url = f"{BASE_URL}{path}"
        headers = {"Authorization": f"Bearer {self.token()}"}
        if account:
            if self.account_seq is None:
                raise TossAPIError("계좌 식별값(account_seq)이 없습니다. TOSS_ACCOUNT_SEQ 를 채우세요.",
                                   status=400, code="account-header-required")
            headers["X-Tossinvest-Account"] = str(self.account_seq)

        attempt = 0
        while True:
            self._throttle(group, min_interval)
            try:
                res = self.http.request(method, url, params=params, json=body,
                                        headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt >= retries:
                    raise TossAPIError(f"네트워크 오류: {exc}") from exc
                time.sleep(min(8, 2 ** attempt) + random.random())
                attempt += 1
                continue

            if res.status_code == 429:
                wait = float(res.headers.get("Retry-After", 1) or 1)
                if attempt >= retries:
                    raise TossAPIError("요청 한도 초과", status=429, code="rate-limit-exceeded")
                LOG.warning("요청 한도(429). %.1f초 대기 후 재시도", wait)
                time.sleep(min(30, wait) + random.random() * 0.3)
                attempt += 1
                continue

            if res.status_code == 401 and _auth_retry and "token" in (res.text or "").lower():
                LOG.warning("토큰이 만료/무효화되어 재발급합니다.")
                self.token(force=True)
                headers["Authorization"] = f"Bearer {self._token}"
                _auth_retry = False
                continue

            if res.status_code >= 500 and attempt < retries:
                time.sleep(min(8, 2 ** attempt) + random.random())
                attempt += 1
                continue

            self._raise_for_error(res)

            try:
                return res.json()
            except ValueError:
                return {}

    # ── 엔드포인트 ────────────────────────────────────────
    def accounts(self) -> List[dict]:
        return self.request("GET", "/api/v1/accounts", group="ACCOUNT", min_interval=1.05).get("result") or []

    def prices(self, symbols: List[str]) -> List[dict]:
        return self.request("GET", "/api/v1/prices", params={"symbols": ",".join(symbols)},
                            group="MARKET_DATA", min_interval=0.11).get("result") or []

    def last_price(self, symbol: str) -> Optional[float]:
        rows = self.prices([symbol])
        for row in rows:
            if row.get("symbol") == symbol and row.get("lastPrice") is not None:
                return float(row["lastPrice"])
        return None

    def holdings(self) -> dict:
        return self.request("GET", "/api/v1/holdings", account=True,
                            group="ASSET", min_interval=0.21).get("result") or {}

    def buying_power(self, currency: str = "KRW") -> float:
        res = self.request("GET", "/api/v1/buying-power", params={"currency": currency}, account=True,
                           group="ORDER_INFO", min_interval=0.18).get("result") or {}
        try:
            return float(res.get("cashBuyingPower") or 0)
        except (TypeError, ValueError):
            return 0.0

    def sellable_quantity(self, symbol: str) -> int:
        res = self.request("GET", "/api/v1/sellable-quantity", params={"symbol": symbol}, account=True,
                           group="ORDER_INFO", min_interval=0.18).get("result") or {}
        try:
            return int(float(res.get("sellableQuantity") or 0))
        except (TypeError, ValueError):
            return 0

    def market_calendar_kr(self) -> dict:
        return self.request("GET", "/api/v1/market-calendar/KR", group="MARKET_INFO",
                            min_interval=0.34).get("result") or {}

    def candles(self, symbol: str, interval: str = "1d", count: int = 5) -> List[dict]:
        """일봉/분봉 (최신순). 변동성 돌파의 전일 고저·당일 시가를 구할 때 쓴다."""
        res = self.request("GET", "/api/v1/candles",
                           params={"symbol": symbol, "interval": interval,
                                   "count": max(1, min(200, int(count)))},
                           group="MARKET_DATA_CHART", min_interval=0.34).get("result") or {}
        return res.get("candles") or []

    def create_order(self, *, symbol: str, side: str, order_type: str = "LIMIT",
                     quantity: Optional[int] = None, price: Optional[int] = None,
                     client_order_id: Optional[str] = None,
                     time_in_force: str = "DAY") -> dict:
        body: Dict[str, Any] = {"symbol": symbol, "side": side,
                                "orderType": order_type, "timeInForce": time_in_force}
        if quantity is not None:
            body["quantity"] = str(int(quantity))
        if price is not None and order_type == "LIMIT":
            body["price"] = str(int(price))
        if client_order_id:
            body["clientOrderId"] = client_order_id
        return self.request("POST", "/api/v1/orders", body=body, account=True,
                            group="ORDER", min_interval=0.2).get("result") or {}

    def order_detail(self, order_id: str) -> dict:
        return self.request("GET", f"/api/v1/orders/{order_id}", account=True,
                            group="ORDER_HISTORY", min_interval=0.2).get("result") or {}

    def orders(self, status: str = "OPEN") -> List[dict]:
        res = self.request("GET", "/api/v1/orders", params={"status": status}, account=True,
                           group="ORDER_HISTORY", min_interval=0.2).get("result") or {}
        return res.get("orders") or []

    def cancel_order(self, order_id: str) -> dict:
        return self.request("POST", f"/api/v1/orders/{order_id}/cancel", body={}, account=True,
                            group="ORDER", min_interval=0.2).get("result") or {}


# ──────────────────────────────────────────────────────────────
# 주문 요청 / 결과
# ──────────────────────────────────────────────────────────────
@dataclass
class OrderRequest:
    symbol: str
    side: str                  # BUY | SELL
    price: int
    quantity: int
    reason: str = ""           # 1차 / 2차 / TAKE_PROFIT / STOP_LOSS
    client_order_id: Optional[str] = None


@dataclass
class OrderResult:
    ok: bool
    order_id: Optional[str] = None
    status: str = "UNKNOWN"    # FILLED | PENDING | CANCELED | BLOCKED | DRY_RUN | ERROR
    filled_qty: int = 0
    avg_price: float = 0.0
    message: str = ""
    reasons: List[str] = field(default_factory=list)
    raw: Dict[str, Any] = field(default_factory=dict)


class Broker:
    """엔진이 쓰는 최소 인터페이스."""

    name = "broker"

    def last_price(self, symbol: str) -> float: ...
    def is_regular_session(self) -> bool: ...
    def buying_power(self) -> float: ...
    def sellable(self, symbol: str) -> int: ...
    def holdings(self) -> dict: return {}
    def candles(self, symbol: str, interval: str = "1d", count: int = 5) -> List[dict]: return []
    def place(self, req: OrderRequest) -> OrderResult: ...
    def poll(self, order_id: str, seconds: float = 45.0) -> OrderResult: ...
    def cancel(self, order_id: str) -> None: ...


class TossBroker(Broker):
    name = "toss"

    def __init__(self, client: TossClient, dry_run: bool = True, fill_timeout: float = 45.0):
        self.client = client
        self.dry_run = dry_run
        self.fill_timeout = fill_timeout
        self._calendar_cache: Optional[tuple] = None
        self._cache: Dict[str, tuple] = {}

    def _cached(self, key: str, ttl: float, fn):
        """대시보드가 3초마다 물어도 계좌·자산 API를 남용하지 않도록 TTL 캐시."""
        hit = self._cache.get(key)
        now = time.time()
        if hit and now - hit[0] < ttl:
            return hit[1]
        value = fn()
        self._cache[key] = (now, value)
        return value

    def last_price(self, symbol: str) -> float:
        price = self.client.last_price(symbol)
        return float(price or 0)

    def candles(self, symbol: str, interval: str = "1d", count: int = 5) -> List[dict]:
        key = f"candles:{symbol}:{interval}:{count}"
        return self._cached(key, 60.0, lambda: self.client.candles(symbol, interval, count))

    def is_regular_session(self) -> bool:
        now = now_kst()
        cached = self._calendar_cache
        if cached and cached[0] == now.date():
            return cached[1]
        try:
            cal = self.client.market_calendar_kr()
            today = (cal.get("today") or {}).get("integrated") or {}
            reg = today.get("regularMarket") or {}
            start = parse_time(reg.get("startTime"))
            end = parse_time(reg.get("endTime"))
            if not start or not end:
                return True
            ok = start <= now <= end
            self._calendar_cache = (now.date(), ok)
            return ok
        except TossAPIError as exc:
            LOG.warning("장 운영 정보를 못 받았습니다: %s", exc.friendly())
            return True

    def buying_power(self) -> float:
        return self._cached("bp", 10.0, lambda: self.client.buying_power("KRW"))

    def holdings(self) -> dict:
        return self._cached("holdings", 15.0, self.client.holdings)

    def sellable(self, symbol: str) -> int:
        return self.client.sellable_quantity(symbol)

    def place(self, req: OrderRequest) -> OrderResult:
        if self.dry_run:
            emit("order", f"[DRY_RUN] {req.side} {req.symbol} {req.quantity}주 @ {req.price:,}원 "
                          f"({req.reason}) — 실제 전송 안 함",
                 symbol=req.symbol, side=req.side, price=req.price, qty=req.quantity,
                 reason=req.reason, dry_run=True)
            return OrderResult(ok=True, status="DRY_RUN", filled_qty=req.quantity,
                               avg_price=float(req.price), message="가상 주문(전송 안 함)")

        res = self.client.create_order(symbol=req.symbol, side=req.side, order_type="LIMIT",
                                       quantity=req.quantity, price=req.price,
                                       client_order_id=req.client_order_id,
                                       time_in_force="DAY")
        order_id = res.get("orderId")
        emit("order", f"{req.side} {req.symbol} {req.quantity}주 @ {req.price:,}원 접수 "
                      f"({req.reason}) orderId={order_id}",
             symbol=req.symbol, side=req.side, price=req.price, qty=req.quantity,
             reason=req.reason, order_id=order_id, dry_run=False)
        # 주문 생성 200 은 '접수'일 뿐이다. 체결은 상세 조회로 확인한다.
        return OrderResult(ok=True, order_id=order_id, status="PENDING",
                           message="주문 접수 (체결 확인 필요)", raw=res)

    def poll(self, order_id: str, seconds: Optional[float] = None) -> OrderResult:
        deadline = time.time() + (seconds if seconds is not None else self.fill_timeout)
        last = OrderResult(ok=True, order_id=order_id, status="PENDING")
        while time.time() < deadline:
            try:
                detail = self.client.order_detail(order_id)
            except TossAPIError as exc:
                LOG.debug("주문 조회 실패: %s", exc)
                time.sleep(2)
                continue
            status = (detail.get("status") or "PENDING").upper()
            exe = detail.get("execution") or {}
            filled = int(float(exe.get("filledQuantity") or 0))
            avg = float(exe.get("averageFilledPrice") or 0)
            last = OrderResult(ok=True, order_id=order_id, status=status,
                               filled_qty=filled, avg_price=avg, raw=detail)
            if status in ("FILLED", "CANCELED", "REJECTED", "REPLACED",
                          "CANCEL_REJECTED", "REPLACE_REJECTED"):
                return last
            time.sleep(1.5)
        return last

    def cancel(self, order_id: str) -> None:
        try:
            self.client.cancel_order(order_id)
            emit("info", f"미체결 주문 취소 요청 orderId={order_id}", order_id=order_id)
        except TossAPIError as exc:
            LOG.warning("주문 취소 실패: %s", exc.friendly())


class DemoFeed:
    """키 없이 동작을 확인하는 가상 시세. 0% → -9% 하락 후 +4% 반등을 반복한다."""

    def __init__(self, base: float = 72_000, cycle: int = 240):
        self.base = float(base)
        self.cycle = cycle
        self.i = 0
        self._prev = self.base
        self._rng = random.Random(7)

    def next_price(self) -> float:
        t = self.i % self.cycle
        if t <= 120:
            pct = -0.09 * (t / 120.0)
        else:
            pct = -0.09 + 0.13 * ((t - 120) / (self.cycle - 120.0))
        noise = self._rng.uniform(-0.004, 0.004)
        price = round_tick(max(1, self.base * (1 + pct + noise)), "near")
        self.i += 1
        self._prev = price
        return float(price)


class DemoBroker(Broker):
    """실제 네트워크 없이 엔진 전체 흐름을 돌려보는 브로커."""

    name = "demo"

    def __init__(self, feed: DemoFeed, cash: float = 5_000_000):
        self.feed = feed
        self.cash = cash
        self.hold = 0
        self.avg_cost = 0.0
        self.orders: Dict[str, dict] = {}
        self._seq = 0

    def last_price(self, symbol: str) -> float:
        return self.feed.next_price()

    def candles(self, symbol: str, interval: str = "1d", count: int = 5) -> List[dict]:
        """데모용 일봉 — 전일 변동폭 약 1.5~2%짜리 결정론적 봉을 만든다."""
        today = now_kst().date()
        rng = random.Random(f"demo-candles-{symbol}-{today.isoformat()}")
        rows: List[dict] = []
        for i in range(count, 0, -1):
            day = today - timedelta(days=i)
            o = self.feed.base * (1 + rng.uniform(-0.012, 0.012))
            hi = o * (1 + abs(rng.uniform(0.006, 0.024)))
            lo = o * (1 - abs(rng.uniform(0.006, 0.024)))
            rows.append({"timestamp": f"{day.isoformat()}T00:00:00+09:00",
                         "openPrice": f"{o:.0f}", "highPrice": f"{hi:.0f}",
                         "lowPrice": f"{lo:.0f}", "closePrice": f"{o:.0f}", "volume": "1000000",
                         "currency": "KRW"})
        rows.append({"timestamp": f"{today.isoformat()}T00:00:00+09:00",
                     "openPrice": f"{self.feed.base:.0f}", "highPrice": f"{self.feed.base:.0f}",
                     "lowPrice": f"{self.feed.base:.0f}", "closePrice": f"{self.feed.base:.0f}",
                     "volume": "0", "currency": "KRW"})
        return list(reversed(rows))  # API처럼 최신순

    def is_regular_session(self) -> bool:
        return True

    def buying_power(self) -> float:
        return self.cash

    def sellable(self, symbol: str) -> int:
        return self.hold

    def holdings(self) -> dict:
        if self.hold <= 0:
            return {"items": [], "marketValue": {"amount": {"krw": "0"}},
                    "profitLoss": {"amount": {"krw": "0"}, "rate": "0"}}
        last = float(self.feed._prev or self.feed.base)
        value = self.hold * last
        cost = self.hold * self.avg_cost
        return {
            "items": [{
                "symbol": "DEMO", "name": "가상 종목", "currency": "KRW", "marketCountry": "KR",
                "quantity": str(self.hold), "lastPrice": f"{last:.0f}",
                "averagePurchasePrice": f"{self.avg_cost:.0f}",
                "marketValue": {"purchaseAmount": f"{cost:.0f}", "amount": f"{value:.0f}"},
                "profitLoss": {"amount": f"{value - cost:.0f}",
                               "rate": f"{(value / cost - 1) if cost else 0:.6f}"},
            }],
            "marketValue": {"amount": {"krw": f"{value:.0f}"}},
            "profitLoss": {"amount": {"krw": f"{value - cost:.0f}"},
                           "rate": f"{(value / cost - 1) if cost else 0:.6f}"},
        }

    def place(self, req: OrderRequest) -> OrderResult:
        self._seq += 1
        order_id = f"demo-{self._seq:05d}"
        fill = round(req.price * random.uniform(0.999, 1.001), 2)
        amount = int(req.quantity * fill)
        if req.side == "BUY":
            if amount > self.cash:
                return OrderResult(ok=False, status="REJECTED", message="현금 부족")
            self.cash -= amount
            cost_before = self.hold * self.avg_cost
            self.hold += req.quantity
            self.avg_cost = (cost_before + amount) / self.hold
        else:
            if req.quantity > self.hold:
                return OrderResult(ok=False, status="REJECTED", message="보유 수량 부족")
            self.hold -= req.quantity
            self.cash += amount
            if self.hold == 0:
                self.avg_cost = 0.0
        emit("fill", f"[DEMO] {req.side} 체결 {req.quantity}주 @ {fill:,.0f}원 ({req.reason})",
             symbol=req.symbol, side=req.side, price=fill, qty=req.quantity,
             reason=req.reason, order_id=order_id, dry_run=True)
        return OrderResult(ok=True, order_id=order_id, status="FILLED",
                           filled_qty=req.quantity, avg_price=fill, message="가상 체결")

    def poll(self, order_id: str, seconds: Optional[float] = None) -> OrderResult:
        return OrderResult(ok=True, order_id=order_id, status="FILLED")

    def cancel(self, order_id: str) -> None:
        pass


# ──────────────────────────────────────────────────────────────
# 상태 저장
# ──────────────────────────────────────────────────────────────
def empty_state(strategy: Strategy) -> dict:
    return {
        "symbol": strategy.symbol,
        "name": strategy.name,
        "base_price": strategy.base_price,
        "day": now_kst().strftime("%Y-%m-%d"),
        "day_invested": 0,
        "day_orders": 0,
        "position": {"qty": 0, "invested": 0, "avg": 0},
        "tranches": [],
        "closed_today": False,
        "last_price": None,
        "last_price_at": None,
        "last_cycle_at": None,
        "last_error": None,
        "started_at": now_kst().isoformat(timespec="seconds"),
        # ── 고수 기법용 상태 ──
        "price_history": [],
        "day_open": None,
        "prev_close": None,
        "prev_high": None,
        "prev_low": None,
        "day_high": None,
        "day_low": None,
        "day_ctx_day": None,
        "day_ctx_at": None,
        "position_opened_at": None,
        "trend": None,
        "breakout_target": None,
    }


def normalize_holdings(raw: dict) -> dict:
    """토스 holdings 응답을 대시보드가 쓰는 모양으로 바꾼다."""
    items = []
    for it in (raw.get("items") or []):
        try:
            qty = float(it.get("quantity") or 0)
            avg = float(it.get("averagePurchasePrice") or 0)
            last = float(it.get("lastPrice") or 0)
        except (TypeError, ValueError):
            continue
        pl = it.get("profitLoss") or {}
        mv = it.get("marketValue") or {}
        try:
            pnl = float(pl.get("amount") or 0)
            rate = float(pl.get("rate") or 0) * 100
        except (TypeError, ValueError):
            pnl, rate = 0.0, 0.0
        items.append({
            "symbol": it.get("symbol"),
            "name": it.get("name") or it.get("symbol"),
            "currency": it.get("currency"),
            "qty": qty, "avg": avg, "last": last,
            "value": float(mv.get("amount") or qty * last),
            "pnl": pnl, "pnl_rate": rate,
        })
    mv_total = ((raw.get("marketValue") or {}).get("amount") or {}).get("krw")
    pl_total = ((raw.get("profitLoss") or {}).get("amount") or {}).get("krw")
    try:
        rate_total = float((raw.get("profitLoss") or {}).get("rate") or 0) * 100
    except (TypeError, ValueError):
        rate_total = 0.0
    return {
        "items": items,
        "market_value": float(mv_total or 0),
        "pnl": float(pl_total or 0),
        "pnl_rate": rate_total,
    }


class StateStore:
    def __init__(self, path: Path = STATE_PATH):
        self.path = path
        self.lock = threading.RLock()

    def load(self, strategy: Strategy) -> dict:
        with self.lock:
            if not self.path.exists():
                return empty_state(strategy)
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return empty_state(strategy)
            base = empty_state(strategy)
            base.update({k: v for k, v in data.items() if k in base})
            if data.get("symbol") != strategy.symbol:
                # 종목이 바뀌면 새로 시작한다(이전 종목 상태는 남기지 않음).
                return empty_state(strategy)
            return base

    def save(self, state: dict) -> None:
        with self.lock:
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)

    def reset(self, strategy: Strategy) -> dict:
        st = empty_state(strategy)
        self.save(st)
        return st


# ──────────────────────────────────────────────────────────────
# 엔진
# ──────────────────────────────────────────────────────────────
class Engine:
    def __init__(self, broker: Broker, strategy: Strategy, store: Optional[StateStore] = None,
                 dry_run: bool = True):
        self.broker = broker
        self.strategy = strategy.normalized()
        self.store = store or StateStore()
        self.dry_run = dry_run
        self.state = self.store.load(self.strategy)
        self.lock = threading.RLock()
        self.started_at: Optional[datetime] = None
        self.cycles = 0
        self._attempts: Dict[str, int] = {}

    # ── 하루 경계 ─────────────────────────────────────────
    def _roll_day(self) -> None:
        today = now_kst().strftime("%Y-%m-%d")
        if self.state.get("day") != today:
            self.state["day"] = today
            self.state["day_invested"] = 0
            self.state["day_orders"] = 0
            self.state["closed_today"] = False
            self.state["tranches"] = [] if self.state["position"]["qty"] == 0 else self.state["tranches"]
            # 새 거래일 — 당일 시가·고저·전일 봉을 다시 받아온다.
            self.state["day_open"] = None
            self.state["day_high"] = None
            self.state["day_low"] = None
            self.state["day_ctx_day"] = None
            self.state["day_ctx_at"] = None
            self.state["breakout_target"] = None
            self.store.save(self.state)
            emit("info", f"새 거래일 {today} — 일일 투입 한도 초기화")

    def set_base_price(self, base: int) -> None:
        with self.lock:
            self.state["base_price"] = int(base)
            self.store.save(self.state)
            emit("info", f"기준가를 {base:,}원으로 설정했습니다.")

    # ── 고수 기법 도우미 ────────────────────────────────
    def refresh_day_context(self) -> None:
        """당일 시가 · 전일 고저를 하루 한 번 확보한다(변동성 돌파 계산용).

        일봉은 토스증권 `GET /api/v1/candles` 에서 받는다. 못 받으면
        `prev_day_range_pct` 설정값으로 변동폭을 추정해 계산을 계속한다.
        """
        today = now_kst().strftime("%Y-%m-%d")
        need_open = not self.state.get("day_open")
        tried = parse_time(self.state.get("day_ctx_at"))
        if self.state.get("day_ctx_day") == today and not (
                need_open and (tried is None or (now_kst() - tried).total_seconds() > 300)):
            return
        self.state["day_ctx_at"] = now_kst().isoformat(timespec="seconds")
        try:
            rows = self.broker.candles(self.strategy.symbol, "1d", 60)
        except TossAPIError as exc:
            self.state["day_ctx_error"] = exc.friendly()
            emit("info", f"일봉 조회 실패 — 전일 변동폭은 {self.strategy.prev_day_range_pct:g}% 추정치로 계산합니다")
            rows = []
        except NotImplementedError:
            rows = []

        candles: List[Dict[str, Any]] = []
        for row in rows or []:
            try:
                candles.append({
                    "date": str(row.get("timestamp") or "")[:10],
                    "open": float(row.get("openPrice") or 0),
                    "high": float(row.get("highPrice") or 0),
                    "low": float(row.get("lowPrice") or 0),
                    "close": float(row.get("closePrice") or 0),
                    "volume": float(row.get("volume") or 0),
                })
            except (TypeError, ValueError):
                continue
        if not candles:
            return
        candles.sort(key=lambda c: c["date"])
        today_row = next((c for c in candles if c["date"] == today), None)
        prev_rows = [c for c in candles if c["date"] < today]
        if prev_rows:
            prev = prev_rows[-1]
            self.state["prev_close"] = prev["close"]
            self.state["prev_high"] = prev["high"] or None
            self.state["prev_low"] = prev["low"] or None
        if today_row and today_row["open"]:
            self.state["day_open"] = round_tick(today_row["open"], "near")
        closes = [c["close"] for c in candles if c["close"] > 0]
        volumes = [c["volume"] for c in candles if c["close"] > 0]
        if score_symbol is not None and len(closes) >= 21:
            score = score_symbol(closes, volumes)
            # 수급·금리 조정 (키가 없으면 0점 조정)
            if market_score_adjustment is not None:
                flow = investor_flow_krw() if investor_flow_krw else None
                rate = base_rate_pct() if base_rate_pct else None
                self.state["market_flow"] = flow
                self.state["base_rate_pct"] = rate
                score = max(0.0, min(100.0, score + market_score_adjustment(flow, rate)))
            if sector_score_adjustment is not None:
                self.state["sector"] = sector_of(self.strategy.symbol) if sector_of else None
                score = max(0.0, min(100.0, score + sector_score_adjustment(self.strategy.symbol)))
            if relative_strength_adjustment is not None:
                self.state["relative_strength_pct"] = relative_strength_pct(closes) if relative_strength_pct else None
                score = max(0.0, min(100.0, score + relative_strength_adjustment(closes)))
            self.state["symbol_score"] = score
            self.state["symbol_score_closes"] = len(closes)
        else:
            self.state["symbol_score"] = None
            self.state["symbol_score_closes"] = len(closes)
        self.state["day_ctx_day"] = today
        self.state["day_ctx_error"] = None
        self.store.save(self.state)

    def trend(self) -> Optional[Dict[str, Any]]:
        """가격 이력으로 단기선(5) · 장기선(20) 추세를 판단한다.

        이력이 20개 미만이면 None(판단 불가). 5선이 20선보다 0.05% 위일 때만
        상승 추세로 본다 — 횡보에서 잦은 진입을 막기 위해서다.
        """
        hist = [float(x) for x in (self.state.get("price_history") or [])]
        fast_n, slow_n = 5, 20
        if len(hist) < slow_n:
            return None
        fast = sum(hist[-fast_n:]) / fast_n
        slow = sum(hist[-slow_n:]) / slow_n
        return {"up": fast > slow * 1.0005, "ma_fast": round(fast, 2), "ma_slow": round(slow, 2)}

    def breakout_target(self) -> Optional[int]:
        """변동성 돌파 목표가. 당일 시가나 전일 변동폭이 없으면 None."""
        st = self.strategy
        day_open = self.state.get("day_open")
        if not day_open:
            return None
        hi = self.state.get("prev_high")
        lo = self.state.get("prev_low")
        if hi and lo and float(hi) > float(lo):
            prev_range = float(hi) - float(lo)
        else:
            prev_range = float(day_open) * (st.prev_day_range_pct / 100.0)
        return st.breakout_target(float(day_open), prev_range)

    @staticmethod
    def minutes_to_close(now: Optional[datetime] = None) -> float:
        n = now or now_kst()
        close = n.replace(hour=15, minute=30, second=0, microsecond=0)
        return (close - n).total_seconds() / 60.0

    def plan_rows(self, base: float) -> List[Dict[str, Any]]:
        """모드별 계획 표(대시보드 사다리)."""
        st = self.strategy
        ref = float(base or 0)

        def rows_from(levels: List[tuple], ref_price: float) -> List[Dict[str, Any]]:
            out, cum = [], 0
            for n, price in levels:
                qty = int(st.per_buy_krw // price) if price > 0 else 0
                amount = qty * price
                cum += amount
                out.append({"n": n, "price": price,
                            "drop_pct": round((price / ref_price - 1) * 100, 2) if ref_price else 0,
                            "qty": qty, "amount": amount, "cum": cum,
                            "over_limit": cum > st.daily_limit_krw})
            return out

        if st.mode == "pullback":
            ref = float(self.state.get("day_high") or ref)
            if ref <= 0:
                return []
            return rows_from([(n, st.pullback_level(ref, n)) for n in range(1, st.tranches + 1)], ref)

        if st.mode == "breakout":
            target = self.breakout_target()
            if not target:
                return []
            day_open = float(self.state.get("day_open") or target)
            return rows_from([(1, target)], day_open)

        return st.ladder(ref) if ref > 0 else []

    # ── 투자 한도 / 안전 게이트 ───────────────────────────
    def guard(self, req: OrderRequest, last_price: float) -> List[str]:
        reasons: List[str] = []
        st = self.strategy

        if KILL_SWITCH.exists():
            reasons.append("STOP 파일이 있어 매매를 멈춥니다(킬 스위치).")

        amount = req.price * req.quantity

        if req.side == "BUY":
            if getattr(st, "min_score", 0) and float(st.min_score) > 0:
                score = self.state.get("symbol_score")
                if score is None:
                    reasons.append(
                        "종목 점수를 아직 계산하지 못해 매수를 멈춥니다"
                        f"(일봉 {self.state.get('symbol_score_closes', 0)}개, 21개 필요).")
                elif float(score) < float(st.min_score):
                    reasons.append(
                        f"종목 점수 {float(score):.1f}점이 최소 기준 "
                        f"{float(st.min_score):.1f}점 미만이라 매수하지 않습니다.")
            if amount > st.per_buy_krw * 1.02:
                reasons.append(f"1회 매수 상한 초과: {amount:,}원 > {st.per_buy_krw:,}원")
            if self.state["day_invested"] + amount > st.daily_limit_krw:
                reasons.append(
                    f"일일 한도 초과: 오늘 {self.state['day_invested']:,}원 + 이번 {amount:,}원 "
                    f"> {st.daily_limit_krw:,}원")
            if st.market_hours_only and not self.broker.is_regular_session():
                reasons.append("정규장 운영 시간이 아닙니다.")
        else:
            if st.market_hours_only and not self.broker.is_regular_session():
                reasons.append("정규장 운영 시간이 아닙니다.")

        # 지정가가 현재가보다 너무 높으면 거부 (눌림·급락 사이에 위쪽 가격으로 사는 것 방지)
        if req.side == "BUY" and last_price > 0 and req.price > last_price * 1.03:
            reasons.append(f"주문가가 현재가보다 3% 넘게 높습니다: {req.price:,}원 > {last_price:,.0f}원")

        # 호가 단위 · 가격 이상치 (±30% = 국내 가격제한폭)
        if req.price <= 0:
            reasons.append("주문 가격이 0입니다.")
        elif last_price > 0 and abs(req.price / last_price - 1) > 0.30:
            reasons.append(f"가격 이상치: 주문가 {req.price:,}원이 현재가 {last_price:,.0f}원에서 30% 넘게 벗어났습니다.")
        if req.price != round_tick(req.price, "near"):
            reasons.append(f"호가 단위 불일치: {req.price:,}원 (단위 {tick_size(req.price):,}원)")

        if req.quantity <= 0:
            reasons.append("주문 수량이 0입니다.")

        if not self.dry_run and req.side == "BUY":
            try:
                power = self.broker.buying_power()
                if power > 0 and amount > power:
                    reasons.append(f"매수 가능 금액 부족: 필요 {amount:,}원 > 가능 {power:,.0f}원")
            except TossAPIError:
                pass
        return reasons

    # ── 주문 ──────────────────────────────────────────────
    def _client_order_id(self, kind: str, n: int) -> str:
        """멱등키: 같은 시도는 같은 키, 새 시도는 새 키. (영숫자·-·_ / 36자 이내)"""
        attempt = self._attempts.get(f"{kind}{n}", 0)
        day = now_kst().strftime("%Y%m%d")
        oid = f"ho-{self.strategy.symbol}-{day}-{kind}{n}-{attempt}"
        return oid[:36]

    def _execute(self, req: OrderRequest) -> OrderResult:
        reasons = self.guard(req, float(self.state.get("last_price") or req.price))
        if reasons:
            emit("block", f"{req.side} {req.symbol} {req.quantity}주 @ {req.price:,}원 차단 — "
                          + " / ".join(reasons),
                 symbol=req.symbol, side=req.side, price=req.price, qty=req.quantity,
                 reason=req.reason, reasons=reasons)
            return OrderResult(ok=False, status="BLOCKED", message="안전 장치 차단", reasons=reasons)

        try:
            res = self.broker.place(req)
        except TossAPIError as exc:
            msg = exc.friendly()
            self.state["last_error"] = msg
            emit("error", f"주문 실패 — {msg}", error=msg, code=exc.code, status=exc.status)
            return OrderResult(ok=False, status="ERROR", message=msg)

        if not res.ok:
            emit("error", f"주문 거부 — {res.message}", error=res.message)
            return res

        if res.status in ("PENDING", "PARTIAL_FILLED") and res.order_id and not self.dry_run:
            res = self.broker.poll(res.order_id)
            if res.status not in ("FILLED",) and res.filled_qty <= 0:
                # 미체결 주문이 남아 있으면 취소하고 다음 주기에 다시 시도한다.
                self.broker.cancel(res.order_id)
                res.status = "UNFILLED"
        return res

    def _buy(self, n: int, price: int, qty: int) -> None:
        req = OrderRequest(symbol=self.strategy.symbol, side="BUY", price=price, quantity=qty,
                           reason=f"{n}차", client_order_id=self._client_order_id("t", n))
        res = self._execute(req)
        if res.ok and res.filled_qty > 0:
            filled_price = res.avg_price or price
            amount = int(res.filled_qty * filled_price)
            self.state["tranches"].append({
                "n": n, "price": int(filled_price), "qty": res.filled_qty, "amount": amount,
                "at": now_kst().isoformat(timespec="seconds"),
                "order_id": res.order_id, "client_order_id": req.client_order_id,
                "status": res.status,
            })
            pos = self.state["position"]
            pos["qty"] += res.filled_qty
            pos["invested"] += amount
            pos["avg"] = round(pos["invested"] / pos["qty"], 2) if pos["qty"] else 0
            if not self.state.get("position_opened_at"):
                self.state["position_opened_at"] = now_kst().isoformat(timespec="seconds")
            self.state["day_invested"] += amount
            self.state["day_orders"] += 1
            self.store.save(self.state)
            emit("fill", f"{n}차 매수 체결 — {res.filled_qty}주 @ {filled_price:,.0f}원 "
                         f"(오늘 투입 {self.state['day_invested']:,}원)",
                 symbol=self.strategy.symbol, side="BUY", n=n, price=round(filled_price),
                 qty=res.filled_qty, amount=amount, reason=f"{n}차", order_id=res.order_id,
                 dry_run=self.dry_run)
        elif res.status == "UNFILLED":
            self._attempts[f"t{n}"] = self._attempts.get(f"t{n}", 0) + 1

    def _sell(self, reason: str, price: int) -> None:
        pos = self.state["position"]
        qty = int(pos["qty"])
        if qty <= 0:
            return
        if not self.dry_run:
            try:
                sellable = self.broker.sellable(self.strategy.symbol)
                qty = min(qty, sellable)
            except TossAPIError:
                pass
        if qty <= 0:
            emit("block", "매도 가능 수량이 0입니다. 체결·결제 상태를 확인하세요.")
            return
        req = OrderRequest(symbol=self.strategy.symbol, side="SELL", price=price, quantity=qty,
                           reason=reason, client_order_id=self._client_order_id("x", 1))
        res = self._execute(req)
        if res.ok and res.filled_qty > 0:
            filled_price = res.avg_price or price
            proceeds = int(res.filled_qty * filled_price)
            pnl = proceeds - int(pos["invested"] * (res.filled_qty / max(1, pos["qty"])))
            self.state["position"] = {"qty": 0, "invested": 0, "avg": 0}
            self.state["position_opened_at"] = None
            self.state["closed_today"] = True
            self.store.save(self.state)
            emit("fill", f"{reason} 매도 체결 — {res.filled_qty}주 @ {filled_price:,.0f}원 "
                         f"(손익 {pnl:+,}원)",
                 symbol=self.strategy.symbol, side="SELL", price=round(filled_price),
                 qty=res.filled_qty, amount=proceeds, pnl=pnl, reason=reason,
                 order_id=res.order_id, dry_run=self.dry_run)
        elif not res.ok:
            self.state["closed_today"] = False

    # ── 한 주기 ───────────────────────────────────────────
    def cycle(self) -> dict:
        with self.lock:
            self.cycles += 1
            self._roll_day()
            self.state["last_cycle_at"] = now_kst().isoformat(timespec="seconds")

            if KILL_SWITCH.exists():
                emit("block", "STOP 파일이 있어 매매를 멈춥니다(킬 스위치).")
                return self.snapshot()

            try:
                last = float(self.broker.last_price(self.strategy.symbol))
            except TossAPIError as exc:
                msg = exc.friendly()
                self.state["last_error"] = msg
                emit("error", f"시세 조회 실패 — {msg}")
                return self.snapshot()

            if last <= 0:
                emit("error", "시세가 0으로 들어왔습니다. 종목 코드를 확인하세요.")
                return self.snapshot()

            self.state["last_price"] = last
            self.state["last_price_at"] = now_kst().isoformat(timespec="seconds")
            if not self.state.get("base_price"):
                self.state["base_price"] = round_tick(last, "near")
                emit("info", f"기준가를 시작 현재가 {self.state['base_price']:,}원으로 잡았습니다.")
            base = float(self.state["base_price"])

            # 가격 이력 · 당일 고저 · 일봉 맥락 (고수 기법 모드가 쓴다)
            hist = [float(x) for x in (self.state.get("price_history") or [])]
            hist.append(last)
            self.state["price_history"] = hist[-120:]
            if not self.state.get("day_open"):
                self.state["day_open"] = round_tick(last, "near")
            self.state["day_high"] = max(float(self.state.get("day_high") or last), last)
            self.state["day_low"] = min(float(self.state.get("day_low") or last), last)
            self.refresh_day_context()
            self.state["trend"] = self.trend()

            st = self.strategy
            pos = self.state["position"]
            if pos["qty"] > 0:
                avg = pos["invested"] / pos["qty"]
                tp_price = round_tick(avg * (1 + st.take_profit_pct / 100), "up")
                if last >= tp_price:
                    self._sell("TAKE_PROFIT", round_tick(last, "near"))
                    return self.snapshot()
                if st.stop_loss_pct:
                    sl_price = round_tick(avg * (1 - st.stop_loss_pct / 100), "down")
                    if last <= sl_price:
                        # 손절은 빨리 빠져나오는 게 목적이라 현재가보다 살짝 아래(0.5%)에 지정가를 낸다.
                        self._sell("STOP_LOSS", round_tick(last * 0.995, "down"))
                        return self.snapshot()
                opened = parse_time(self.state.get("position_opened_at"))
                if st.max_hold_minutes and opened:
                    held = (now_kst() - opened).total_seconds() / 60.0
                    if held >= st.max_hold_minutes:
                        self._sell("TIME_EXIT", round_tick(last * 0.995, "down"))
                        return self.snapshot()
                if st.exit_at_close:
                    left = self.minutes_to_close()
                    if 0 < left <= st.close_before_minutes:
                        self._sell("CLOSE_EXIT", round_tick(last * 0.995, "down"))
                        return self.snapshot()

            if self.state.get("closed_today") and not st.reenter_same_day:
                self._wait("오늘은 청산 완료 — 재진입하지 않습니다(reenter_same_day=false).")
                return self.snapshot()

            # 보유 중이어도 다음 차수의 신호가에 닿으면 계속 분할매수한다.
            filled = len([t for t in self.state["tranches"] if t.get("status") != "UNFILLED"])
            n = filled + 1
            if n > st.tranches:
                self._wait(f"모든 차수 소진 — 보유 {pos['qty']}주, 익절/손절만 감시합니다.")
                return self.snapshot()

            if st.mode == "pullback":
                self._cycle_pullback(n, last, pos)
                return self.snapshot()
            if st.mode == "breakout":
                self._cycle_breakout(n, last)
                return self.snapshot()

            level = st.level_price(base, n)
            if last > level:
                gap = (last / level - 1) * 100
                msg = (f"{n}차 대기 — 현재 {last:,.0f}원, 신호가 {level:,}원 (앞으로 {gap:.2f}% 하락 시)"
                       if pos["qty"] == 0 else
                       f"보유 {pos['qty']}주 · 평단 {pos['invested'] / pos['qty']:,.0f}원 · "
                       f"{n}차 대기 {level:,}원 (현재 {last:,.0f}원)")
                self._wait(msg, symbol=st.symbol, price=last, level=level, n=n)
                return self.snapshot()

            qty = int(st.per_buy_krw // level)
            if qty <= 0:
                emit("block", f"{n}차 매수 불가 — 1회 금액 {st.per_buy_krw:,}원으로 "
                              f"{level:,}원짜리를 1주도 못 삽니다.")
                return self.snapshot()

            emit("signal", f"{n}차 신호! 현재 {last:,.0f}원 ≤ {level:,}원 → {qty}주 매수 시도",
                 symbol=st.symbol, price=last, level=level, n=n, qty=qty)
            self._buy(n, level, qty)
            return self.snapshot()

    def _cycle_pullback(self, n: int, last: float, pos: dict) -> None:
        """마하세븐식 눌림목: 상승 추세 확인 → 고점 대비 눌림에서 분할 진입."""
        st = self.strategy
        trend = self.state.get("trend")
        hist_n = len(self.state.get("price_history") or [])
        if trend is None:
            self._wait(f"눌림목 대기 — 추세를 보려면 시세 {20}개가 필요합니다(현재 {hist_n}개)")
            return
        if not trend.get("up"):
            self._wait(f"눌림목 대기 — 5선 {trend['ma_fast']:,.0f} ≤ 20선 {trend['ma_slow']:,.0f} (하락·횡보)")
            return
        ref = float(self.state.get("day_high") or last)
        level = st.pullback_level(ref, n)
        if last > level:
            gap = (last / level - 1) * 100
            msg = (f"{n}차 눌림 대기 — 고점 {ref:,.0f}원, 눌림 {(last / ref - 1) * 100:+.2f}%, "
                   f"신호가 {level:,}원 ({gap:.2f}% 더 밀리면 매수)")
            self._wait(msg, symbol=st.symbol, price=last, level=level, n=n)
            return
        # 신호가는 고점 기준이지만, 주문은 지금 값(현재가)에 낸다.
        # 고점 기준 지정가를 그대로 내면 가격이 이미 더 빠진 뒤에 위쪽 가격으로 사게 된다.
        price = round_tick(last, "down")
        qty = int(st.per_buy_krw // price)
        if qty <= 0:
            emit("block", f"{n}차 매수 불가 — 1회 금액 {st.per_buy_krw:,}원으로 "
                          f"{price:,}원짜리를 1주도 못 삽니다.")
            return
        emit("signal", f"{n}차 눌림 신호! 고점 {ref:,.0f}원 대비 신호가 {level:,}원, 현재 {last:,.0f}원 → {qty}주 매수 시도",
             symbol=st.symbol, price=last, level=level, n=n, qty=qty,
             ma_fast=trend["ma_fast"], ma_slow=trend["ma_slow"])
        self._buy(n, price, qty)

    def _cycle_breakout(self, n: int, last: float) -> None:
        """변동성 돌파: 당일 시가 + 전일 변동폭×k 위로 뚫으면 1회 진입."""
        st = self.strategy
        target = self.breakout_target()
        self.state["breakout_target"] = target
        if not target:
            self._wait("변동성 돌파 대기 — 당일 시가·전일 변동폭을 아직 못 받았습니다")
            return
        if last < target:
            gap = (target / last - 1) * 100
            self._wait(f"돌파 대기 — 돌파선 {target:,}원 (현재 {last:,.0f}원, +{gap:.2f}% 위로 뚫리면 매수)",
                       symbol=st.symbol, price=last, level=target, n=1)
            return
        price = round_tick(last, "near")
        qty = int(st.per_buy_krw // price)
        if qty <= 0:
            emit("block", f"매수 불가 — 1회 금액 {st.per_buy_krw:,}원으로 "
                          f"{price:,}원짜리를 1주도 못 삽니다.")
            return
        emit("signal", f"변동성 돌파 신호! 현재 {last:,.0f}원 ≥ 돌파선 {target:,}원 → {qty}주 매수 시도",
             symbol=st.symbol, price=last, level=target, n=1, qty=qty,
             day_open=self.state.get("day_open"))
        self._buy(n, price, qty)

    def _wait(self, msg: str, **fields: Any) -> None:
        """매 주기 같은 대기 메시지로 로그를 채우지 않는다. 20주기마다 한 번만 남긴다."""
        LOG.debug(msg)
        if self.cycles % 20 == 0:
            emit("signal", msg, **fields)

    # ── 대시보드용 ────────────────────────────────────────
    def snapshot(self) -> dict:
        with self.lock:
            st = self.strategy
            base = float(self.state.get("base_price") or 0)
            pos = self.state["position"]
            avg = pos["invested"] / pos["qty"] if pos["qty"] else 0
            last = self.state.get("last_price") or 0
            provisional = False
            if not base and last:
                # 아직 시작 전이면 현재가를 임시 기준가로 보여 준다(실제 기준가는 시작할 때 확정).
                base = float(last)
                provisional = True
            ladder = self.plan_rows(base) if (base or st.mode != "mean_reversion") else []
            n_next = len([t for t in self.state["tranches"] if t.get("status") != "UNFILLED"]) + 1
            next_level: Optional[int] = None
            if n_next <= st.tranches:
                if st.mode == "breakout":
                    next_level = self.breakout_target()
                elif st.mode == "pullback":
                    ref = float(self.state.get("day_high") or base or 0)
                    next_level = st.pullback_level(ref, n_next) if ref else None
                elif base:
                    next_level = st.level_price(base, n_next)
            unrealized = (last - avg) * pos["qty"] if pos["qty"] and avg else 0
            account: Dict[str, Any] = {"ok": False}
            try:
                account = normalize_holdings(self.broker.holdings())
                account["cash"] = self.broker.buying_power()
                account["ok"] = True
            except TossAPIError as exc:
                account = {"ok": False, "error": exc.friendly()}
            except Exception as exc:  # noqa: BLE001 - 대시보드가 죽지 않게
                account = {"ok": False, "error": str(exc)}
            return {
                "running": bool(self.started_at),
                "started_at": self.started_at.isoformat(timespec="seconds") if self.started_at else None,
                "dry_run": self.dry_run,
                "broker": self.broker.name,
                "strategy": asdict(st),
                "state": self.state,
                "position": {**pos, "avg": round(avg, 2), "unrealized": round(unrealized, 0)},
                "account": account,
                "day_invested": self.state["day_invested"],
                "day_limit": st.daily_limit_krw,
                "next_tranche": n_next if n_next <= st.tranches else None,
                "next_level": next_level,
                "base_provisional": provisional,
                "ladder": ladder,
                "plan_mode": st.mode,
                "preset": {"key": st.mode, "label": st.preset["label"], "emoji": st.preset["emoji"],
                           "rules": st.preset["rules"]},
                "day_open": self.state.get("day_open"),
                "prev_high": self.state.get("prev_high"),
                "prev_low": self.state.get("prev_low"),
                "prev_close": self.state.get("prev_close"),
                "breakout_target": self.breakout_target(),
                "trend": self.state.get("trend"),
                "pullback_ref": self.state.get("day_high"),
                "position_opened_at": self.state.get("position_opened_at"),
                "minutes_to_close": round(self.minutes_to_close(), 1),
                "last_price": last,
                "kill_switch": KILL_SWITCH.exists(),
                "cycles": self.cycles,
                "now": now_kst().isoformat(timespec="seconds"),
            }

    def reset(self) -> None:
        with self.lock:
            self.state = self.store.reset(self.strategy)
            self._attempts.clear()
            emit("info", "상태를 초기화했습니다. 다음 주기부터 기준가를 다시 잡습니다.")


# ──────────────────────────────────────────────────────────────
# 러너 (서버에서도 쓴다)
# ──────────────────────────────────────────────────────────────
class Runner:
    def __init__(self, engine: Engine, stop_event: Optional[threading.Event] = None):
        self.engine = engine
        self._stop = stop_event or threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self.engine.started_at = now_kst()
        emit("info", f"봇 시작 — {'DRY_RUN(가상)' if self.engine.dry_run else '실거래'} / "
                     f"{self.engine.strategy.symbol} {self.engine.strategy.name}")
        self._thread = threading.Thread(target=self._loop, name="tossbot", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.engine.cycle()
            except Exception as exc:  # noqa: BLE001 - 루프는 절대 죽지 않게
                LOG.exception("주기 실행 중 예외")
                emit("error", f"예기치 않은 오류: {exc}")
            self._stop.wait(self.engine.strategy.poll_seconds)
        self.engine.started_at = None
        emit("info", "봇 정지")

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)


# ──────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────
def build_engine(dry_run: Optional[bool] = None, demo: bool = False,
                 strategy: Optional[Strategy] = None) -> Engine:
    load_env()
    st = (strategy or load_strategy()).normalized()
    if dry_run is None:
        dry_run = env_bool("DRY_RUN", True)

    if demo:
        feed = DemoFeed(base=float(st.base_price or 72_000))
        return Engine(DemoBroker(feed), st, dry_run=True)

    cid = os.environ.get("TOSS_CLIENT_ID", "")
    secret = os.environ.get("TOSS_CLIENT_SECRET", "")
    seq_raw = os.environ.get("TOSS_ACCOUNT_SEQ", "").strip()
    seq = int(seq_raw) if seq_raw.isdigit() else None
    client = TossClient(cid, secret, seq)
    return Engine(TossBroker(client, dry_run=dry_run), st, dry_run=dry_run)


def resolve_base(st: Strategy) -> Optional[float]:
    """기준가 후보: 전략 → 저장된 상태 → 실시간 시세."""
    if st.base_price:
        return float(st.base_price)
    try:
        if STATE_PATH.exists():
            saved = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if saved.get("base_price"):
                return float(saved["base_price"])
    except (OSError, json.JSONDecodeError):
        pass
    cid = os.environ.get("TOSS_CLIENT_ID", "")
    secret = os.environ.get("TOSS_CLIENT_SECRET", "")
    if cid and secret:
        try:
            seq = os.environ.get("TOSS_ACCOUNT_SEQ", "").strip()
            client = TossClient(cid, secret, int(seq) if seq.isdigit() else None)
            price = client.last_price(st.symbol)
            if price:
                return float(price)
        except (TossAPIError, ValueError):
            pass
    return None


def print_ladder(st: Strategy, base: Optional[float] = None) -> None:
    b = float(base or st.base_price or 0)
    if b <= 0:
        b = float(resolve_base(st) or 0)
    if b <= 0:
        print("\n  기준가를 알 수 없습니다. 다음 중 하나로 지정하세요:")
        print("    python bot.py --simulate --base 72000")
        print("    strategy.json 의 \"base_price\" 값을 채우기")
        print("    python bot.py --check  (실시간 현재가로 표를 보여 줍니다)\n")
        return
    rows = st.ladder(b)
    mode = st.mode
    if mode == "pullback":
        ref = b
        rows = []
        cum = 0
        for n in range(1, st.tranches + 1):
            price = st.pullback_level(ref, n)
            qty = int(st.per_buy_krw // price) if price else 0
            amount = qty * price
            cum += amount
            rows.append({"n": n, "price": price, "drop_pct": (price / ref - 1) * 100,
                         "qty": qty, "amount": amount, "cum": cum,
                         "over_limit": cum > st.daily_limit_krw})
        head = (f"\n  {st.name} ({st.symbol}) · {PRESETS['pullback']['emoji']} 눌림목 단타 — "
                f"고점 {ref:,.0f}원 기준\n  추세 확인(5선>20선) 후 매수 · 익절 +{st.take_profit_pct:g}% · "
                f"손절 −{st.stop_loss_pct or 0:g}% · 보유 {st.max_hold_minutes}분 · "
                f"1회 {st.per_buy_krw:,}원 · 한도 {st.daily_limit_krw:,}원")
        print(head)
    elif mode == "breakout":
        prev_range = b * (st.prev_day_range_pct / 100.0)
        target = st.breakout_target(b, prev_range)
        qty = int(st.per_buy_krw // target) if target else 0
        amount = qty * target
        rows = [{"n": 1, "price": target, "drop_pct": (target / b - 1) * 100,
                 "qty": qty, "amount": amount, "cum": amount,
                 "over_limit": amount > st.daily_limit_krw}]
        print(f"\n  {st.name} ({st.symbol}) · {PRESETS['breakout']['emoji']} 변동성 돌파 — "
              f"당일 시가 {b:,.0f}원 기준\n  전일 변동폭 {prev_range:,.0f}원 × k {st.breakout_k:g} = "
              f"돌파선 {target:,}원 · 익절 +{st.take_profit_pct:g}% · 손절 −{st.stop_loss_pct or 0:g}% · "
              f"마감 {st.close_before_minutes}분 전 청산")
    else:
        print(f"\n  {st.name} ({st.symbol}) 기준가 {b:,.0f}원 · {st.drop_step_pct:g}% 간격 · "
              f"{st.tranches}차 · 1회 {st.per_buy_krw:,}원 · 한도 {st.daily_limit_krw:,}원")
    print("  " + "-" * 64)
    print("   차수      매수 단가    기준 대비    수량        투입금         누적")
    for r in rows:
        flag = "  ← 한도 초과" if r["over_limit"] else ""
        print(f"   {r['n']:>2}차  {r['price']:>10,}원  {r['drop_pct']:>6.1f}%  {r['qty']:>4}주  "
              f"{r['amount']:>10,}원  {r['cum']:>10,}원{flag}")
    total_qty = sum(r["qty"] for r in rows)
    total = sum(r["amount"] for r in rows)
    if total_qty:
        avg = total / total_qty
        tp = round_tick(avg * (1 + st.take_profit_pct / 100), "up")
        print("  " + "-" * 64)
        print(f"   합계 {total_qty}주 · {total:,}원 · 평균 {avg:,.0f}원 · "
              f"익절 {tp:,}원 (+{(tp - avg) * total_qty:,.0f}원)")
        if st.stop_loss_pct:
            sl = round_tick(avg * (1 - st.stop_loss_pct / 100), "down")
            print(f"   손절 {sl:,}원 ({(sl - avg) * total_qty:+,.0f}원)")
    print()


def run_check() -> int:
    load_env()
    st = load_strategy()
    ok = True
    print("\n[1] .env 확인")
    cid = os.environ.get("TOSS_CLIENT_ID", "")
    secret = os.environ.get("TOSS_CLIENT_SECRET", "")
    seq = os.environ.get("TOSS_ACCOUNT_SEQ", "")
    dry = env_bool("DRY_RUN", True)
    print(f"   TOSS_CLIENT_ID      : {mask(cid)}")
    print(f"   TOSS_CLIENT_SECRET  : {'설정됨(***)' if secret else '(없음)'}")
    print(f"   TOSS_ACCOUNT_SEQ    : {seq or '(없음)'}")
    print(f"   DRY_RUN             : {str(dry).lower()}"
          + ("   ← 실제 주문이 나가지 않습니다" if dry else "   ← 실제 주문이 나갑니다!"))
    if not cid or not secret:
        print("   ✗ client_id / client_secret 이 비어 있습니다. .env 를 채우세요.")
        return 1

    try:
        client = TossClient(cid, secret, int(seq) if seq.isdigit() else None)
        print("\n[2] 토큰 발급")
        client.token()
        print("   ✓ 액세스 토큰 OK")

        print("\n[3] 계좌 조회")
        accounts = client.accounts()
        if not accounts:
            print("   ✗ 계좌가 없습니다. 토스증권 계좌를 먼저 만드세요.")
            ok = False
        for a in accounts:
            print(f"   ✓ accountSeq={a.get('accountSeq')} 유형={a.get('accountType')} "
                  f"번호={mask(str(a.get('accountNo', '')), 3)}")
            if not seq:
                print(f"     → .env 의 TOSS_ACCOUNT_SEQ 에 {a.get('accountSeq')} 를 넣으세요.")
                client.account_seq = a.get("accountSeq")

        print(f"\n[4] 시세 조회 — {st.name} ({st.symbol})")
        price = client.last_price(st.symbol)
        if price is None:
            print("   ✗ 시세가 없습니다. 종목 코드를 확인하세요.")
            ok = False
        else:
            print(f"   ✓ 현재가 {price:,.0f}원")

        if client.account_seq is not None:
            print("\n[5] 계좌 자산")
            power = client.buying_power("KRW")
            print(f"   ✓ 매수 가능 금액 {power:,.0f}원")
            holdings = client.holdings()
            items = holdings.get("items") or []
            print(f"   ✓ 보유 종목 {len(items)}개")
            cal = client.market_calendar_kr()
            reg = ((cal.get("today") or {}).get("integrated") or {}).get("regularMarket") or {}
            print(f"   ✓ 오늘 정규장 {reg.get('startTime', '?')} ~ {reg.get('endTime', '?')}")

        print("\n[6] 분할매수 표")
        print_ladder(st, price or st.base_price)
        print("점검 완료:", "정상" if ok else "확인 필요")
        return 0 if ok else 1

    except TossAPIError as exc:
        print(f"   ✗ {exc.friendly()}")
        if exc.request_id:
            print(f"   requestId: {exc.request_id}")
        return 1
    except requests.RequestException as exc:
        print(f"   ✗ 네트워크 오류: {exc}")
        return 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="토스증권 Open API 자동매매 봇")
    parser.add_argument("--once", action="store_true", help="한 주기만 실행")
    parser.add_argument("--check", action="store_true", help="연결 점검")
    parser.add_argument("--simulate", action="store_true", help="분할매수 표만 출력")
    parser.add_argument("--demo", action="store_true", help="키 없이 가상 시세로 동작 확인")
    parser.add_argument("--status", action="store_true", help="현재 상태 요약")
    parser.add_argument("--symbol", help="종목 코드 (예: 005930)")
    parser.add_argument("--base", type=int, help="기준가 (예: 72000)")
    parser.add_argument("--mode", choices=PRESET_ORDER,
                        help="고수 기법 모드: pullback(눌림목) / breakout(변동성 돌파) / mean_reversion(평균회귀)")
    parser.add_argument("--preset", choices=PRESET_ORDER, help="--mode 와 같음(별칭)")
    parser.add_argument("--pullback", type=float, help="눌림목 1차 진입 폭(%%) — 기본 1.0")
    parser.add_argument("--k", type=float, dest="breakout_k", help="변동성 돌파 계수 k — 기본 0.5")
    parser.add_argument("--hold", type=int, dest="max_hold_minutes", help="최대 보유 분 — 0이면 제한 없음")
    parser.add_argument("--reset", action="store_true", help="저장된 상태 초기화")
    parser.add_argument("--verbose", action="store_true", help="자세한 로그")
    args = parser.parse_args(argv)

    global LOG
    LOG = build_logger(args.verbose)

    if args.check:
        return run_check()

    strategy = load_strategy()
    if args.symbol:
        strategy.symbol = args.symbol.strip().upper()
        save_strategy(strategy)

    preset_key = args.mode or args.preset
    if preset_key:
        strategy = apply_preset(strategy, preset_key)
        save_strategy(strategy)
        print(f"  프리셋 적용 — {PRESETS[preset_key]['emoji']} {PRESETS[preset_key]['label']}")
    tweaked = False
    if args.pullback is not None:
        strategy.pullback_pct = args.pullback
        tweaked = True
    if args.breakout_k is not None:
        strategy.breakout_k = args.breakout_k
        tweaked = True
    if args.max_hold_minutes is not None:
        strategy.max_hold_minutes = args.max_hold_minutes
        tweaked = True
    if tweaked:
        strategy = strategy.normalized()
        save_strategy(strategy)

    if args.simulate:
        print_ladder(strategy, args.base)
        return 0

    try:
        engine = build_engine(demo=args.demo, strategy=strategy)
    except TossAPIError as exc:
        print(f"\n✗ {exc.friendly()}\n")
        return 1

    if args.reset:
        engine.reset()
        print("상태를 초기화했습니다.")
        return 0

    if args.status:
        snap = engine.snapshot()
        s = snap["state"]
        print("  모드 " + str(snap["strategy"]["mode"]) + " — " + str((snap.get("preset") or {}).get("label", "")))
        print(f"\n  {snap['strategy']['name']} ({snap['strategy']['symbol']}) · "
              f"{'DRY_RUN' if snap['dry_run'] else '실거래'} · broker={snap['broker']}")
        print(f"  현재가 {snap['last_price']:,.0f}원 / 기준가 {(s.get('base_price') or 0):,}원")
        print(f"  보유 {snap['position']['qty']}주 · 평단 {snap['position']['avg']:,.0f}원")
        print(f"  오늘 투입 {snap['day_invested']:,}원 / 한도 {snap['day_limit']:,}원")
        nt, nl = snap.get("next_tranche"), snap.get("next_level")
        if nt and nl:
            label = "돌파선" if snap["strategy"]["mode"] == "breakout" else f"{nt}차 신호가"
            print(f"  다음 {label} {nl:,}원")
        elif nt:
            print("  다음 신호가를 아직 계산하지 못했습니다" +
                  ("(당일 시가·전일 봉 대기)." if snap["strategy"]["mode"] == "breakout"
                   else "(기준가 미확정 — 봇을 시작하거나 --base 로 지정)."))
        else:
            print("  모든 차수 소진")
        print()
        return 0

    if args.demo:
        print("\n  DEMO 모드 — 가상 시세로 동작합니다. 실제 주문은 나가지 않습니다.\n")

    if args.once:
        snap = engine.cycle()
        nt, nl = snap.get("next_tranche"), snap.get("next_level")
        if nt and nl:
            print(f"  현재가 {snap['last_price']:,.0f}원 · 다음 " +
                  ("돌파선 " if snap["strategy"]["mode"] == "breakout" else f"{nt}차 ") + f"{nl:,}원")
        else:
            print(f"  현재가 {snap['last_price']:,.0f}원 · 다음 신호 없음")
        return 0

    # 무한 루프
    runner = Runner(engine)
    stopping = threading.Event()

    def _bye(signum, frame):  # noqa: ARG001
        LOG.info("종료 신호를 받았습니다. 정리합니다…")
        stopping.set()
        runner.stop()

    signal.signal(signal.SIGINT, _bye)
    try:
        signal.signal(signal.SIGTERM, _bye)
    except (AttributeError, ValueError):
        pass

    print("\n  ┌──────────────────────────────────────────────┐")
    print("  │  토스 자동매매 봇                            │")
    print(f"  │  {strategy.name} ({strategy.symbol})  "
          f"{'DRY_RUN 가상' if engine.dry_run else '실거래!!'}  "
          f"{strategy.poll_seconds}초 주기".ljust(37) + "│")
    print("  │  정지: Ctrl+C · 킬 스위치: STOP 파일         │")
    print("  └──────────────────────────────────────────────┘\n")

    runner.start()
    try:
        while not stopping.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        _bye(None, None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
