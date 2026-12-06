"""읽기 전용 Export API (토큰 인증) — 가격모니터 매핑 내역.

목적
  신규 PC·외부 스크립트가 로그인 세션 쿠키 없이 매핑 내역을 안전하게 읽어가도록 한다.
  (포털 세션은 만료·관리자 사번 종속이라 자동화에 부적합)

보안 원칙
  - GET 전용. 쓰기 엔드포인트 없음. DB 도 mode=ro + PRAGMA query_only 로 연다.
  - 토큰은 환경변수 PM_EXPORT_TOKENS 에만 둔다(코드·git 저장 금지). 미설정이면 API 전체 비활성(503).
  - 응답에서 작성자(created_by, 사번) 컬럼은 제외한다.
  - 인증 실패가 반복되면 IP 단위로 일시 차단(429).

설정 (Azure App Service → 구성 → 애플리케이션 설정)
  PM_EXPORT_TOKENS = "chai-pc1=<토큰>,backup=<토큰>"
    · "이름=토큰" 쉼표 구분. 이름은 감사 로그용(토큰 값은 로그에 남기지 않음).
    · 토큰 교체: 새 토큰을 추가 → 클라이언트 교체 → 옛 토큰 삭제.
    · 토큰 생성: python -c "import secrets; print(secrets.token_urlsafe(32))"

호출 예
  curl -H "Authorization: Bearer <토큰>" \
       "https://<호스트>/api/export/v1/mappings?limit=1000&offset=0"
  (헤더 X-Export-Token: <토큰> 도 허용)

엔드포인트 (모두 GET)
  /api/export/v1/ping                      인증·가용성 확인
  /api/export/v1/mappings/summary          플랫폼·태그별 건수
  /api/export/v1/mappings                  목록(페이지네이션·필터)
  /api/export/v1/mappings/{our_product_code}  상품별 목록
"""
from __future__ import annotations

import functools
import hmac
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

import portal_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/export/v1", tags=["export-readonly"])

_KST = ZoneInfo("Asia/Seoul")
_MIN_TOKEN_LEN = 24
_MAX_LIMIT = 5000
_DEFAULT_LIMIT = 1000

# 응답에 노출하는 컬럼(작성자 사번 created_by 제외)
_MAPPING_COLS = (
    "mapping_id, our_product_code, plant, product_key, platform, "
    "platform_seller_id, platform_product_id, product_name, seller_name, "
    "tag, multiplier, created_at, is_active"
)

# ── 토큰 ────────────────────────────────────────────────────────────────────

def _load_tokens() -> list[tuple[str, str]]:
    """PM_EXPORT_TOKENS → [(이름, 토큰)]. 환경변수 값이 바뀔 때만 다시 파싱한다."""
    return _parse_tokens(os.getenv("PM_EXPORT_TOKENS", ""))


@functools.lru_cache(maxsize=4)
def _parse_tokens(raw: str) -> list[tuple[str, str]]:
    """'이름=토큰,...' 파싱. 짧은 토큰은 무시한다."""
    out: list[tuple[str, str]] = []
    for i, part in enumerate(p.strip() for p in raw.split(",")):
        if not part:
            continue
        name, sep, tok = part.partition("=")
        if not sep:
            name, tok = f"client{i + 1}", part
        name, tok = name.strip(), tok.strip()
        if len(tok) < _MIN_TOKEN_LEN:
            logger.error(f"[export] 토큰 '{name}' 이(가) {_MIN_TOKEN_LEN}자 미만이라 무시됨")
            continue
        out.append((name, tok))
    return out


# ── 인증 실패 제한 (IP 단위, 인메모리) ──────────────────────────────────────

_FAIL_WINDOW_SEC = 600
_FAIL_MAX = 20
_fail_log: dict[str, list[float]] = {}
_fail_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip().split(":")[0]
    return request.client.host if request.client else "-"


def _is_blocked(ip: str) -> bool:
    now = time.time()
    with _fail_lock:
        hits = [t for t in _fail_log.get(ip, []) if now - t < _FAIL_WINDOW_SEC]
        _fail_log[ip] = hits
        return len(hits) >= _FAIL_MAX


def _record_fail(ip: str) -> None:
    with _fail_lock:
        _fail_log.setdefault(ip, []).append(time.time())


def _extract_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-export-token", "").strip()


def _require_token(request: Request) -> str:
    """토큰 검증. 성공 시 클라이언트 이름 반환."""
    tokens = _load_tokens()
    if not tokens:
        raise HTTPException(status_code=503, detail="Export API 가 설정되지 않았습니다.")
    ip = _client_ip(request)
    if _is_blocked(ip):
        raise HTTPException(status_code=429, detail="인증 실패가 반복되어 잠시 차단되었습니다.")
    given = _extract_token(request)
    matched = ""
    # 상수 시간 비교 — 일치해도 끝까지 순회(타이밍 정보 누출 방지)
    for name, tok in tokens:
        if hmac.compare_digest(given.encode("utf-8"), tok.encode("utf-8")) and given:
            matched = name
    if not matched:
        _record_fail(ip)
        logger.warning(f"[export] 인증 실패 ip={ip} path={request.url.path}")
        raise HTTPException(status_code=401, detail="유효하지 않은 토큰입니다.",
                            headers={"WWW-Authenticate": "Bearer"})
    return matched


# ── 읽기 전용 DB ────────────────────────────────────────────────────────────

def _ro_connect() -> sqlite3.Connection:
    uri = f"file:{portal_db.DB_PATH.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA query_only=ON")
    return conn


def _query(sql: str, args=()) -> list[dict]:
    with _ro_connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _json(payload: dict) -> JSONResponse:
    # 대용량 응답이 중간 캐시에 남지 않도록
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


def _now() -> str:
    return datetime.now(_KST).strftime("%Y-%m-%d %H:%M:%S")


def _build_where(*, our_product_code: str = "", platform: str = "", plant: str = "",
                 tag: str = "", include_inactive: bool = False,
                 updated_since: str = "") -> tuple[str, list]:
    conds: list[str] = []
    args: list = []
    if not include_inactive:
        conds.append("is_active=1")
    if our_product_code:
        conds.append("our_product_code=?")
        args.append(our_product_code)
    if platform:
        conds.append("platform=?")
        args.append(platform)
    if plant:
        conds.append("plant=?")
        args.append(plant)
    if tag:
        conds.append("tag=?")
        args.append(tag)
    if updated_since:
        conds.append("created_at>=?")
        args.append(updated_since)
    return (" WHERE " + " AND ".join(conds)) if conds else "", args


# ── 엔드포인트 ──────────────────────────────────────────────────────────────

@router.get("/ping")
def export_ping(request: Request):
    client = _require_token(request)
    return _json({"ok": True, "client": client, "server_time": _now()})


@router.get("/mappings/summary")
def export_mappings_summary(request: Request):
    client = _require_token(request)
    try:
        rows = _query(
            "SELECT platform, tag, is_active, COUNT(*) AS cnt, "
            "COUNT(DISTINCT our_product_code) AS skus "
            "FROM price_map_product_link GROUP BY platform, tag, is_active "
            "ORDER BY platform, tag, is_active"
        )
        total_active = _query(
            "SELECT COUNT(*) AS cnt, COUNT(DISTINCT our_product_code) AS skus "
            "FROM price_map_product_link WHERE is_active=1"
        )[0]
    except sqlite3.Error as e:
        logger.error(f"[export] summary 실패: {e}")
        raise HTTPException(status_code=503, detail="DB 조회에 실패했습니다.")
    logger.info(f"[export] client={client} summary")
    return _json({"generated_at": _now(), "active_total": total_active, "groups": rows})


@router.get("/mappings")
def export_mappings(
    request: Request,
    platform: str = Query("", description="baemin | foodspring | todaysales"),
    plant: str = Query("", description="ALL | 4120 | 4121 | 4123"),
    tag: str = Query("", description="normal | multiple | substitute"),
    include_inactive: bool = Query(False, description="비활성(해제된) 매핑 포함"),
    updated_since: str = Query("", description="created_at >= 'YYYY-MM-DD[ HH:MM:SS]'"),
    limit: int = Query(_DEFAULT_LIMIT, ge=1, le=_MAX_LIMIT),
    offset: int = Query(0, ge=0),
):
    client = _require_token(request)
    where, args = _build_where(platform=platform, plant=plant, tag=tag,
                               include_inactive=include_inactive,
                               updated_since=updated_since)
    try:
        total = _query(f"SELECT COUNT(*) AS c FROM price_map_product_link{where}", args)[0]["c"]
        items = _query(
            f"SELECT {_MAPPING_COLS} FROM price_map_product_link{where} "
            f"ORDER BY mapping_id LIMIT ? OFFSET ?",
            args + [limit, offset],
        )
    except sqlite3.Error as e:
        logger.error(f"[export] mappings 실패: {e}")
        raise HTTPException(status_code=503, detail="DB 조회에 실패했습니다.")
    nxt = offset + len(items)
    logger.info(f"[export] client={client} mappings rows={len(items)} offset={offset} total={total}")
    return _json({
        "generated_at": _now(),
        "total": total,
        "limit": limit,
        "offset": offset,
        "next_offset": nxt if nxt < total else None,
        "items": items,
    })


@router.get("/mappings/{our_product_code}")
def export_mappings_by_code(
    request: Request,
    our_product_code: str,
    include_inactive: bool = Query(False),
):
    client = _require_token(request)
    where, args = _build_where(our_product_code=our_product_code,
                               include_inactive=include_inactive)
    try:
        items = _query(
            f"SELECT {_MAPPING_COLS} FROM price_map_product_link{where} "
            f"ORDER BY platform, mapping_id",
            args,
        )
    except sqlite3.Error as e:
        logger.error(f"[export] mappings/{our_product_code} 실패: {e}")
        raise HTTPException(status_code=503, detail="DB 조회에 실패했습니다.")
    logger.info(f"[export] client={client} mappings/{our_product_code} rows={len(items)}")
    return _json({"generated_at": _now(), "our_product_code": our_product_code,
                  "total": len(items), "items": items})
