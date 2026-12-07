"""영업사원 액션 제안 포털 라우터."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel

import access_control
import portal_consent
import portal_db

import logging
logger = logging.getLogger(__name__)
router = APIRouter(prefix="/portal", tags=["sales-portal"])
_TEMPLATES_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"
_jinja_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=select_autoescape(("html", "xml")),
)

_SESSION_COOKIE = "dongwon_portal_session"
_SESSION_MAX_AGE = 60 * 60 * 10
_SESSION_SECRET = os.getenv("PORTAL_SESSION_SECRET", "dongwon-portal-dev-secret-change-me")
_DEFAULT_EMP_CODE = "20230720"

# DM 발송 컴플라이언스 (정보통신망법: [광고] 표시, 수신거부 안내, 발송가능시간)
_PUBLIC_BASE_URL = os.getenv(
    "PORTAL_PUBLIC_BASE_URL",
    "https://dw-fsi-platform-cgg6apc4ffaxb4d5.koreacentral-01.azurewebsites.net",
)
_DM_SEND_HOUR_START = 8   # 발송가능 시작시각(포함) — 오전 08:00
_DM_SEND_HOUR_END = 20    # 발송가능 종료시각(미포함) — 오후 08:00 (20:00 이후 불가)
_KST = ZoneInfo("Asia/Seoul")  # Azure App Service(Linux)는 컨테이너 OS가 UTC라 naive now()로는 시간대가 어긋난다.

# ── DM 발송 기능 긴급 중단 스위치 ──────────────────────────────────────
# 법적 요소(정보통신망법 등) 검토를 위해 내부 리스크관리팀과 논의 중인 동안
# DM 발송 기능 전체를 서버 단에서 차단한다. 별도 공지 후 이 값을 False로 되돌리면
# 즉시 재개된다. (화면 버튼 비활성화는 UX일 뿐이며, 여기서 서버 단에서도 함께
# 차단해야 직접 API 호출로 우회 발송되는 것을 막을 수 있다.)
# 2026-12-03: 발송 재개. 단, 마케팅·광고 수신동의가 모두 확인된 고객에게만 발송 가능
#            (portal_consent / _dm_block_reason 에서 서버 단 강제, 동의 데이터 미확인 시 차단).
DM_SEND_DISABLED = False
DM_SEND_DISABLED_MESSAGE = "법적 요소 검토로 인해 DM 발송 기능이 일시 중단되었습니다. 별도 공지 시까지 발송이 제한됩니다."

# ── 팀 리더: 자신의 팀 전체 데이터 조회 가능 ──────────────────────────
_TEAM_LEADERS_BASE: dict[str, str] = {
    "20115003": "외식1팀",   # 손상웅
    "20065782": "외식3팀",   # 권봉주
    "20145012": "외식2팀",   # 현승철
    "20135653": "영남지점",  # 김동영
}
# 실제 적용 중인 팀장 목록 = 기본 팀장 + 관리자가 '팀 전체 조회'로 지정한 사용자 − '본인/본사'로 바꾼 사용자.
# (다른 코드가 이 dict 를 직접 참조하므로 객체는 유지한 채 _sync_team_leaders() 가 내용만 갱신)
_TEAM_LEADERS: dict[str, str] = dict(_TEAM_LEADERS_BASE)


def _sync_team_leaders() -> None:
    eff = dict(_TEAM_LEADERS_BASE)
    try:
        for code, ov in access_control.load_scope_overrides().items():
            scope = ov.get("scope")
            if scope == "team" and ov.get("team"):
                eff[code] = ov["team"]
            elif scope in ("all", "self"):
                eff.pop(code, None)
    except Exception:
        logger.exception("[scope] 팀장 목록 동기화 실패")
        return
    if eff != _TEAM_LEADERS:
        _TEAM_LEADERS.clear()
        _TEAM_LEADERS.update(eff)

def _is_team_leader(emp_code: str) -> bool:
    return emp_code in _TEAM_LEADERS

def _leader_team(emp_code: str) -> str:
    return _TEAM_LEADERS.get(emp_code, "")

def _is_readonly_all(emp_code: str) -> bool:
    """FULL_SCOPE_TEAMS 소속 여부 확인 — override > beta > whitelist 순서로 확인."""
    code = str(emp_code or "").strip()
    # 0순위: 관리자가 개별 지정한 조회범위 (all=본사 전체, team/self=전체 조회 아님)
    _ov = access_control.get_scope_override(code)
    if _ov:
        return _ov.get("scope") == "all"
    # 1순위: 관리자 override (가장 신뢰할 수 있는 출처)
    try:
        import main as _m
        ov_team = _m._load_team_overrides().get(code)
        if ov_team:
            return ov_team in access_control.FULL_SCOPE_TEAMS
    except Exception:
        pass
    # 2순위: 베타테스터 파일
    beta = access_control.load_beta_testers()
    if code in beta:
        return beta[code].get("team", "") in access_control.FULL_SCOPE_TEAMS
    # 3순위: whitelist (T_MAIN 부서명 + override 이미 적용됨)
    wl = _employee_whitelist()
    if code in wl:
        return (wl[code].get("team") or "") in access_control.FULL_SCOPE_TEAMS
    return False


def _scope_cond(emp_code: str) -> str:
    """팀 리더: 지점명 기준 팀 전체, 관리자/readonly_all: 전체 사업부, 일반: 영업사원 개인"""
    if access_control.is_admin_emp(emp_code):
        return f"`사업부명` = {_sql(access_control.AUTH_DEPT)}"
    # readonly_all: 전체 사업부 조회 가능 (신규개발파트 등)
    if _is_readonly_all(emp_code):
        return f"`사업부명` = {_sql(access_control.AUTH_DEPT)}"
    if emp_code in _TEAM_LEADERS:
        team = _TEAM_LEADERS[emp_code]
        return f"`지점명` LIKE {_sql('%' + team + '%')}"
    return f"`영업사원` = {_sql(emp_code)}"

_cache: dict[str, tuple[float, object]] = {}
_CACHE_TTL = 21600  # 6시간 캐시 (로그인 속도 개선)

# ── 액션결과 재집계 Debounce + Mutex ──────────────────────────────────
# 삭제마다 즉시 heavy 쿼리 대신: 60초 대기 후 1회만 실행
# 동시 실행 중이면 pending 플래그로 1회 추가 실행 보장
_action_refresh_lock   = threading.Lock()
_action_refresh_pending = threading.Event()
_action_refresh_timer: list = [None]  # list로 감싸서 클로저에서 수정 가능


def _schedule_action_refresh(delay: int = 60):
    """delay초 후 T_ACTION_RESULTS 재집계 예약. 중복 예약 시 타이머 리셋."""
    if _action_refresh_timer[0] is not None:
        try:
            _action_refresh_timer[0].cancel()
        except Exception:
            pass

    def _guarded_refresh():
        if not _action_refresh_lock.acquire(blocking=False):
            # 이미 실행 중 → pending 세팅 후 종료 (실행 완료 후 1회 더 돌림)
            _action_refresh_pending.set()
            return
        try:
            from portal_refresh import run_action_results_refresh
            run_action_results_refresh()
            logger.info("[action-refresh] debounce 재집계 완료")
            # 실행 도중 pending이 세팅됐으면 즉시 1회 더 실행
            if _action_refresh_pending.is_set():
                _action_refresh_pending.clear()
                run_action_results_refresh()
                logger.info("[action-refresh] pending 재집계 완료")
        except Exception as _e:
            logger.warning(f"[action-refresh] 재집계 실패: {_e}")
        finally:
            _action_refresh_lock.release()

    t = threading.Timer(delay, _guarded_refresh)
    t.daemon = True
    t.start()
    _action_refresh_timer[0] = t


def _asset_version() -> str:
    try:
        mtimes = [(_STATIC_DIR / "admin.css").stat().st_mtime, (_STATIC_DIR / "dongwon-homefood-logo.png").stat().st_mtime]
        return str(int(max(mtimes)))
    except OSError:
        return "1"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _sign(payload: str) -> str:
    return hmac.new(_SESSION_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _optout_token(customer_code: str) -> str:
    """수신거부 공개 링크용 위변조 방지 토큰 (고객코드 서명). 로그인 없이도 검증 가능."""
    return _sign(f"optout:{customer_code}")


def _optout_verify(customer_code: str, token: str) -> bool:
    try:
        return secrets.compare_digest(token or "", _optout_token(customer_code))
    except Exception:
        return False


def _optout_link(customer_code: str) -> str:
    """DM 메시지에 삽입할 수신거부 안내 링크 (절대경로 URL).
    URL 길이를 줄이기 위해 DB에 매핑된 단축 슬러그를 사용하고, 실패 시에만 기존 방식(?c=&t=)으로 폴백한다."""
    try:
        slug = portal_db.get_or_create_optout_link(str(customer_code))
    except Exception:
        slug = ""
    if slug:
        return f"{_PUBLIC_BASE_URL}/portal/o/{slug}"
    token = _optout_token(customer_code)
    return f"{_PUBLIC_BASE_URL}/portal/optout?c={quote(str(customer_code))}&t={token}"


def _is_within_send_window(dt) -> bool:
    """발송가능시간(08:00~20:00, KST) 여부. dt: datetime 객체(naive면 KST 벽시계 시각으로 간주)."""
    return _DM_SEND_HOUR_START <= dt.hour < _DM_SEND_HOUR_END


def _make_session(emp_code: str) -> str:
    exp = int(time.time()) + _SESSION_MAX_AGE
    nonce = secrets.token_urlsafe(12)
    payload = f"{emp_code}|{exp}|{nonce}"
    return f"{_b64(payload.encode('utf-8'))}.{_sign(payload)}"


def _read_session(token: str | None) -> str | None:
    if not token or "." not in token:
        return None
    payload_b64, sig = token.rsplit(".", 1)
    try:
        payload = base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)).decode("utf-8")
        emp_code, exp_raw, _nonce = payload.split("|", 2)
        if int(exp_raw) < int(time.time()):
            return None
        if not secrets.compare_digest(sig, _sign(payload)):
            return None
        return emp_code
    except Exception:
        return None


async def _read_form(request: Request) -> dict[str, str]:
    raw = (await request.body()).decode("utf-8", errors="replace")
    parsed = parse_qs(raw, keep_blank_values=True)
    return {key: values[-1] if values else "" for key, values in parsed.items()}


def _current_user(request: Request) -> dict | None:
    emp_code = _read_session(request.cookies.get(_SESSION_COOKIE))
    if not emp_code:
        return None
    user = _portal_user(emp_code)
    if user is not None:
        try:
            user["phone"] = portal_db.get_phone(emp_code)
        except Exception:
            user["phone"] = ""
    return user


def _require_user(request: Request) -> dict:
    user = _current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="포털 로그인이 필요합니다.")
    return user


# 화이트리스트 조회 실패(Databricks 콜드스타트/토큰만료 등) 시 6시간 캐시 오염 방지용
_WL_LAST_GOOD: dict[str, dict] | None = None
_WL_RETRY_AFTER: float = 0.0   # 이 시각 이전에는 재조회하지 않고 직전 값을 반환
_WL_RETRY_SEC = 60


def _employee_whitelist() -> dict[str, dict]:
    global _WL_LAST_GOOD, _WL_RETRY_AFTER
    cached = _cache_get("employee_whitelist")
    if cached is not None:
        return cached
    if _WL_LAST_GOOD is not None and time.time() < _WL_RETRY_AFTER:
        return _WL_LAST_GOOD
    import main
    import datetime as _dt
    _today = _dt.date.today()
    _months = []
    _y, _m = _today.year, _today.month
    for _ in range(3):
        _months.append(f"{_y:04d}{_m:02d}")
        _m -= 1
        if _m == 0:
            _m = 12
            _y -= 1
    _month_in = ", ".join(f"'{ym}'" for ym in _months)
    rows: list[dict] = []
    _query_ok = False
    try:
        # _q()/_safe_query 는 예외를 삼키고 [] 를 반환하므로 실패와 구분할 수 없다 → run_query 직접 사용
        rows = main.run_query(f"""
            SELECT `영업사원` AS emp_code,
                   MAX(`영업사원명`) AS emp_name,
                   MAX(`부서명`) AS dept_name,
                   MAX(`지점명`) AS branch_name,
                   COUNT(DISTINCT `거래처`) AS customer_count
            FROM {main.T_MAIN}
            WHERE `사업부명` = {_sql(access_control.AUTH_DEPT)}
              AND `영업사원` IS NOT NULL
              AND TRIM(CAST(`영업사원` AS STRING)) <> ''
              AND `년월` IN ({_month_in})
            GROUP BY `영업사원`
            ORDER BY dept_name, emp_name
        """)
        _query_ok = bool(rows)
    except Exception as _e:
        logging.getLogger("portal_whitelist").warning(f"[whitelist] Databricks 조회 실패: {_e}")
        rows = []
    try:
        _team_overrides = main._load_team_overrides()
    except Exception:
        _team_overrides = {}
    out: dict[str, dict] = {}
    for r in rows:
        code = str(r.get("emp_code") or "").strip()
        if not code:
            continue
        _base_team = str(r.get("dept_name") or r.get("branch_name") or "").strip()
        out[code] = {
            "emp_code": code,
            "name": str(r.get("emp_name") or code).strip(),
            "team": _team_overrides.get(code) or _base_team,
            "customer_count": int(r.get("customer_count") or 0),
            "role": "user",
        }
    blacklist: set[str] = set()
    try:
        blacklist = {str(x).strip() for x in main._load_blacklist()}
    except Exception:
        blacklist = set()
    try:
        for code, info in main._load_whitelist().items():
            if str(code).strip() in blacklist:
                continue
            out.setdefault(str(code), {
                "emp_code": str(code),
                "name": info.get("name", str(code)),
                "team": info.get("team", ""),
                "customer_count": 0,
                "role": "user",
            })
    except Exception:
        pass
    for code in blacklist:
        out.pop(code, None)
    out[access_control.ADMIN_EMP_CODE] = {
        "emp_code": access_control.ADMIN_EMP_CODE,
        "name": access_control.ADMIN_EMP_NAME,
        "team": access_control.ADMIN_TEAM,
        "customer_count": 0,
        "role": "admin",
    }
    if _query_ok:
        _WL_LAST_GOOD = out
        _WL_RETRY_AFTER = 0.0
        return _cache_set("employee_whitelist", out)
    # 조회 실패/빈 결과: 6시간 캐시하지 않는다. 직전 정상 값이 있으면 그것을 사용하고 60초 후 재시도.
    logging.getLogger("portal_whitelist").warning(
        "[whitelist] 조회 실패/빈 결과 → 캐시하지 않음 (last_good=%s)", _WL_LAST_GOOD is not None)
    _WL_RETRY_AFTER = time.time() + _WL_RETRY_SEC
    if _WL_LAST_GOOD is not None:
        return _WL_LAST_GOOD
    return out


def _team_emp_codes(team_kw: str) -> list[str]:
    """팀명(team_kw, 예: '외식2팀')에 해당하는 사원의 emp_code 목록을 반환.

    주의: T_MAIN `지점명`은 사원 단위가 아니라 거래(고객/채널) 단위로 기록되어,
    한 사원이 같은 달에도 여러 `지점명`(예: 외식1팀/외식2팀/(FC)1지점)을 동시에
    가질 수 있다. 따라서 `지점명 LIKE '%팀명%'`을 전체 이력(기간 제한 없이)에
    대해 서브쿼리로 돌리면, 과거 또는 타 채널 거래에서 우연히 해당 팀명이 찍힌
    적 있는 '다른 팀' 사원까지 전부 끌려 들어온다 — 이것이 팀장 권한에 타팀
    실행내역이 노출되던 근본 원인이다.
    대신 이미 최근 3개월로 범위가 제한되고 사원당 1팀으로 정규화된
    `_employee_whitelist()`의 team 필드를 단일 소스로 사용한다(관리자 KPI
    담당자 로스터 구성 시 사용하는 것과 동일한 substring 포함 매칭 관례).
    """
    if not team_kw:
        return []
    try:
        wl = _employee_whitelist()
    except Exception:
        wl = {}
    return [k for k, v in wl.items()
            if k != access_control.ADMIN_EMP_CODE and team_kw in (v.get("team") or "")]


def _team_scope_where(team_kw: str) -> str:
    """_team_emp_codes() 결과를 `emp_code IN (...)` SQL 조건으로 변환.
    대상 사원이 없으면(이상 상황) 안전하게 아무 것도 매치되지 않도록 1=0을 반환한다."""
    codes = _team_emp_codes(team_kw)
    if not codes:
        return "1=0"
    return "emp_code IN (" + ", ".join(_sql(c) for c in codes) + ")"


def _portal_user(emp_code: str) -> dict | None:
    code = str(emp_code or "").strip()
    if not code:
        return None
    # 권한 회수(퇴사 등) 대상은 베타·팀장 빠른 경로를 포함해 어떤 경로로도 로그인/세션 유지를 허용하지 않는다.
    if not access_control.is_admin_emp(code) and _is_access_revoked(code):
        return None
    _sync_team_leaders()
    user = _portal_user_base(code)
    if user is not None and not user.get("is_admin") and _portal_login_block_reason(code, user.get("team", "")):
        return None
    if user is not None and not user.get("is_admin"):
        _ov = access_control.get_scope_override(code)
        if _ov:
            user["role"] = "readonly_all" if _ov.get("scope") == "all" else "user"
    return user


def _is_access_revoked(emp_code: str) -> bool:
    try:
        import main as _m
        return str(emp_code).strip() in {str(x).strip() for x in _m._load_blacklist()}
    except Exception:
        return False


# ── 포털 로그인 게이트: '등록'(카카오봇 등록 사용자) + 허용 소속 ────────────────────────────────────
# /admin/users 의 '등록' 상태이면서 소속이 access_control.PORTAL_LOGIN_TEAMS 에 속해야만 로그인/세션 유지를 허용한다.
# (관리자 계정은 적용 제외)
_REG_CACHE: dict = {"mtime": None, "codes": frozenset()}


def _registered_emp_codes() -> frozenset | None:
    """카카오봇 등록 사용자 사번 집합(파일 mtime 기준 캐시). 파일이 없거나 비어 있으면 None(=판단 불가).
    등록 파일 읽기 실패로 전원이 로그인 불가가 되는 것을 막기 위해, 판단 불가 시에는 등록 여부 검사를 건너뛴다."""
    try:
        import main as _m
        mt = os.path.getmtime(_m._USERS_FILE)
        if _REG_CACHE["mtime"] != mt:
            codes = frozenset(
                c for c in (str(i.get("emp_code", "")).strip() for i in _m._load_users().values()) if c
            )
            _REG_CACHE["codes"] = codes
            _REG_CACHE["mtime"] = mt
        return _REG_CACHE["codes"] or None
    except Exception:
        return None


def _portal_login_block_reason(emp_code: str, team: str = "") -> str:
    """'' 이면 포털 로그인 허용. 'team_not_allowed' / 'not_registered' 이면 차단.
    소속은 관리자 소속 지정(override)이 있으면 그 값이 최우선."""
    code = str(emp_code or "").strip()
    try:
        import main as _m
        eff = str(_m._load_team_overrides().get(code) or team or "").strip()
    except Exception:
        eff = str(team or "").strip()
    if eff not in access_control.PORTAL_LOGIN_TEAMS:
        return "team_not_allowed"
    codes = _registered_emp_codes()
    if codes is not None and code not in codes:
        return "not_registered"
    return ""


_PORTAL_LOGIN_BLOCK_MSG = {
    "team_not_allowed": "소속이 외식식재사업부(외식1·2·3팀, 신규개발파트, 영남지점)가 아니어서 이용할 수 없습니다. 문의: 관리자",
    "not_registered": "카카오톡 챗봇에 등록된 사번만 이용할 수 있습니다. 챗봇에서 '이름 사번'을 입력해 등록해 주세요.",
}


def _portal_user_base(emp_code: str) -> dict | None:
    code = str(emp_code or "").strip()
    if not code:
        return None
    if not access_control.beta_access_allowed(code):
        return None
    # 베타테스터/팀리더는 Databricks 화이트리스트 쿼리 완전 스킵 (로그인 속도 개선)
    beta_testers = access_control.load_beta_testers()
    in_beta = code in beta_testers
    is_admin = access_control.is_admin_emp(code)
    is_leader = _is_team_leader(code)
    if in_beta or is_admin or is_leader:
        # 빠른 경로: Databricks 쿼리 없이 즉시 반환
        if in_beta:
            binfo = beta_testers[code]
            name = binfo.get("name", code)
            team = binfo.get("team", "") or _leader_team(code)
            # 관리자가 변경한 소속이 있으면 override 적용
            try:
                import main as _main_portal
                _ov = _main_portal._load_team_overrides().get(code)
                if _ov:
                    team = _ov
            except Exception:
                pass
            role_raw = binfo.get("role", "user")
        else:
            name = access_control.ADMIN_EMP_NAME if is_admin else code
            team = access_control.ADMIN_TEAM if is_admin else _leader_team(code)
            role_raw = "admin" if is_admin else "user"
        return {
            "emp_code": code,
            "name": name,
            "team": team,
            "role": "admin" if is_admin else ("readonly_all" if team in access_control.FULL_SCOPE_TEAMS else "user"),
            "is_admin": is_admin,
        }
    # 일반 영업사원: Databricks 화이트리스트 확인 (캐시 6시간)
    allowed = _employee_whitelist()
    if code not in allowed:
        return None
    info = allowed.get(code) or {}
    team = info.get("team") or ""
    # 신규개발파트 등 FULL_SCOPE_TEAMS → readonly_all role
    role = "readonly_all" if team in access_control.FULL_SCOPE_TEAMS else "user"
    return {
        "emp_code": code,
        "name": info.get("name") or code,
        "team": team,
        "role": role,
        "is_admin": False,
    }


def _render(request: Request, name: str, **context) -> HTMLResponse:
    html = _jinja_env.get_template(name).render({
        "request": request,
        "user": _current_user(request),
        "asset_v": _asset_version(),
        "sms_ext_version": _sms_ext_version(),
        "sms_ext": _sms_ext_config(),
        "dm_send_disabled": DM_SEND_DISABLED,
        "dm_send_disabled_message": DM_SEND_DISABLED_MESSAGE,
        **context,
    })
    return HTMLResponse(html)


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def _redirect_msg(path: str, **params: str) -> RedirectResponse:
    if params:
        query = "&".join(f"{key}={quote(str(value))}" for key, value in params.items())
        path = f"{path}?{query}"
    return _redirect(path)


def _cache_get(key: str):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    return None


def _cache_set(key: str, value):
    _cache[key] = (time.time(), value)
    return value


def _cache_clear_all():
    """인메모리 캐시 전체 초기화 (대시보드 테이블 refresh 후 호출)"""
    _cache.clear()


def _cache_clear_pattern(*prefixes: str):
    """주어진 접두어(prefix)들 중 하나로 시작하는 캐시 키만 선택적으로 무효화.
    employee_whitelist·brands 등 무관한 캐시는 유지한 채 대시보드/집계 캐시만 갱신할 때 사용."""
    if not prefixes:
        return
    for key in list(_cache.keys()):
        if any(key.startswith(p) for p in prefixes):
            _cache.pop(key, None)


def _sql(value: str) -> str:
    import main
    return "'" + main._sql_literal(str(value or "")) + "'"


def _q(sql: str) -> list[dict]:
    import main
    return main._safe_query(sql)


def _money_m(value) -> int:
    """compat 매출금액을 챗봇 기준 백만원 단위로 변환.

    compat 뷰의 `매출액`은 기존 챗봇 매출 카드에서
    SUM(`매출액`) / 1,000,000 값을 '억원성 값'으로 보고 다시 100을 곱해
    백만원으로 표시해 왔다. 즉 백만원 표시는 SUM(`매출액`) / 10,000 기준이다.
    """
    try:
        return int(round(float(value or 0) / 10_000))
    except Exception:
        return 0


def _money_m2(value) -> float:
    """_money_m 과 동일 단위(백만원)이나 소수점 2자리까지 보존.

    타겟매출액/기회매출액처럼 소액 차이를 세밀하게 보여줘야 하는 값에 사용.
    """
    try:
        return round(float(value or 0) / 10_000, 2)
    except Exception:
        return 0.0


def _won_m(value) -> int:
    """원 단위 금액을 백만원 단위로 변환."""
    try:
        return int(round(float(value or 0) / 1_000_000))
    except Exception:
        return 0


def _pct(value) -> float:
    try:
        return round(float(value or 0) * 100, 1)
    except Exception:
        return 0.0


def _month_shift(ym: str, delta: int) -> str:
    y, m = int(ym[:4]), int(ym[4:6]) + delta
    while m <= 0:
        y -= 1
        m += 12
    while m > 12:
        y += 1
        m -= 12
    return f"{y}{m:02d}"


def _period_months(latest_ym: str, months: int = 3) -> list[str]:
    return [_month_shift(latest_ym, -i) for i in range(months - 1, -1, -1)]


def _in_months(months: list[str]) -> str:
    return ", ".join(f"'{m}'" for m in months)


def _latest_ym(emp_code: str = _DEFAULT_EMP_CODE) -> str:
    cached = _cache_get(f"latest:{emp_code}")
    if cached:
        return str(cached)
    import main
    rows = _q(f"""
        SELECT MAX(`년월`) AS ym
        FROM {main.T_MAIN}
        WHERE {_scope_cond(emp_code)}
          AND `매출액` IS NOT NULL
    """)
    ym = str((rows[0] or {}).get("ym") or "") if rows else ""
    return _cache_set(f"latest:{emp_code}", ym)


def _latest_bill_date(emp_code: str = _DEFAULT_EMP_CODE, ym: str = "") -> str:
    cached = _cache_get(f"billdate:{emp_code}:{ym}")
    if cached:
        return str(cached)
    import main
    where_ym = f"AND `년월` = {_sql(ym)}" if ym else ""
    rows = _q(f"""
        SELECT MAX(`대금청구일`) AS bill_date
        FROM {main.T_MAIN}
        WHERE {_scope_cond(emp_code)}
          {where_ym}
    """)
    bill_date = str((rows[0] or {}).get("bill_date") or "") if rows else ""
    return _cache_set(f"billdate:{emp_code}:{ym}", bill_date)


def _profit_latest_ym(emp_code: str = _DEFAULT_EMP_CODE) -> str:
    cached = _cache_get(f"profit_latest:{emp_code}")
    if cached:
        return str(cached)
    import main
    rows = _q(f"""
        WITH my_customers AS (
            SELECT DISTINCT `거래처`
            FROM {main.T_MAIN}
            WHERE {_scope_cond(emp_code)}
        )
        SELECT MAX(DATE_FORMAT(p.`날짜`, 'yyyyMM')) AS ym
        FROM {main.T_PROFIT} p
        INNER JOIN my_customers c ON TRIM(LEADING '0' FROM CAST(p.`고객` AS STRING)) = TRIM(LEADING '0' FROM CAST(c.`거래처` AS STRING))
    """)
    ym = str((rows[0] or {}).get("ym") or "") if rows else ""
    return _cache_set(f"profit_latest:{emp_code}", ym)


def _brand_cm_map(emp_code: str, profit_ym: str) -> dict[str, float]:
    """ZC본부코드 → CM% 맵. 대시보드 브랜드 섹션 CM% 표기용."""
    if not profit_ym:
        return {}
    cached = _cache_get(f"brand_cm:{emp_code}:{profit_ym}")
    if cached is not None:
        return cached
    import main
    try:
        rows = _q(f"""
            WITH scope_custs AS (
                SELECT DISTINCT `ZC본부`, `거래처`
                FROM {main.T_MAIN}
                WHERE {_scope_cond(emp_code)}
            )
            SELECT
                sc.`ZC본부` AS brand_code,
                CASE WHEN SUM(p.`FI매출액`) = 0 THEN 0
                     ELSE SUM(p.`공헌이익`) / SUM(p.`FI매출액`) END AS cm_rate
            FROM {main.T_PROFIT} p
            INNER JOIN scope_custs sc ON TRIM(LEADING '0' FROM CAST(p.`고객` AS STRING)) = TRIM(LEADING '0' FROM CAST(sc.`거래처` AS STRING))
            WHERE DATE_FORMAT(p.`날짜`, 'yyyyMM') = {_sql(profit_ym)}
            GROUP BY sc.`ZC본부`
        """)
        result = {str(r.get("brand_code") or ""): _pct(r.get("cm_rate")) for r in rows}
    except Exception:
        result = {}
    return _cache_set(f"brand_cm:{emp_code}:{profit_ym}", result)


def _convert_brand_row(b: dict) -> dict:
    """T_BRANDS 원시 row → `_brand_rows` / warmup 공통 변환."""
    code = str(b.get("brand_code") or "")
    sales = float(b.get("sales_m") or 0) * 10000  # sales_m → raw
    return {
        "brand_code":        code,
        "brand_name":        str(b.get("brand_name") or ""),
        "customer_count":    int(b.get("customer_count") or 0),
        "sales":             sales,
        "sales_m":           int(b.get("sales_m") or 0),
        "my_customer_count": int(b.get("my_customer_count") or 0),
        "my_sales":          float(b.get("my_sales_m") or 0) * 10000,
        "my_sales_m":        int(b.get("my_sales_m") or 0),
        "generic_ratio":     float(b.get("generic_ratio") or 0),
        "cm_rate":           (round(float(b["cm_rate"]), 1) if b.get("cm_rate") is not None else None),
        "dedicated_sales":   0,
        "generic_sales":     0,
        "classified_sales":  0,
    }


def _bulk_warm_brand_rows() -> int:
    """T_BRANDS 를 **한 번의 SELECT** 로 전체 읽어서 사용자별 캐시에 채워 넣는다.

    이 함수를 부팅 warmup 과 주기적 refresh 에서 호출한다.
    한 번 실행하면 모든 영업사원의 다음 첫 클릭이 즉시(캐시 히트) 반환된다.

    Returns:
        캐시에 채운 사용자 수.
    """
    import main as _main  # portal_refresh.main 은 module attribute 가 아니므로 직접 import
    import portal_refresh as _pr
    rows = _main._safe_query(
        f"SELECT * FROM {_pr.T_BRANDS} ORDER BY emp_code, sales_m DESC",
        raw=True,
    ) or []
    # emp_code 별 그룹핑
    by_emp: dict[str, list[dict]] = {}
    for r in rows:
        emp = str(r.get("emp_code") or "").strip()
        if not emp:
            continue
        by_emp.setdefault(emp, []).append(_convert_brand_row(r))
    # 캐시 채우기 (전체 브랜드 유지, 200개 제한 없음)
    for emp, out in by_emp.items():
        _cache_set(f"brands:{emp}", out)
    return len(by_emp)


def _brand_rows(emp_code: str = _DEFAULT_EMP_CODE) -> list[dict]:
    cached = _cache_get(f"brands:{emp_code}")
    if cached:  # 빈 리스트는 캐시 무효 처리
        return cached
    # ── 1순위: T_BRANDS 사전계산 테이블 ──────────────────────────────
    try:
        import main as _main
        import portal_refresh as _pr
        # readonly_all 사용자는 T_BRANDS에 개인 행 없음 → 관리자 코드로 조회
        _lookup = emp_code
        if _is_readonly_all(emp_code) and not access_control.is_admin_emp(emp_code):
            _lookup = access_control.ADMIN_EMP_CODE
        rows_pre = _main._safe_query(
            f"SELECT * FROM {_pr.T_BRANDS} WHERE emp_code = '{_lookup}' ORDER BY sales_m DESC LIMIT 2000",
            raw=True,
        ) or []
        if rows_pre:
            out_pre = [_convert_brand_row(b) for b in rows_pre]
            _cache_set(f"brands:{emp_code}", out_pre)
            return out_pre
    except Exception:
        pass  # fallback to live query
    # ── 2순위: T_MAIN 실시간 쿼리 ────────────────────────────────────
    import main
    latest = _latest_ym(emp_code)
    if not latest:
        return []
    scope = _scope_cond(emp_code)
    rows = _q(f"""
        WITH my_brands AS (
            SELECT DISTINCT COALESCE(`ZC본부`, '') AS brand_code,
                            COALESCE(`ZC본부명`, '미분류') AS brand_name
            FROM {main.T_MAIN}
            WHERE {scope}
              AND `년월` = {_sql(latest)}
              AND COALESCE(`ZC본부명`, '') <> ''
        ),
        brand_all AS (
            SELECT
                COALESCE(`ZC본부`, '') AS brand_code,
                COALESCE(`ZC본부명`, '미분류') AS brand_name,
                SUM(`매출액`) AS sales,
                COUNT(DISTINCT `ZC본부`) AS customer_count,
                SUM(CASE WHEN COALESCE(`자재그룹명`, '') = 'FC전용상품' THEN `매출액` ELSE 0 END) AS dedicated_sales,
                SUM(CASE WHEN `자재그룹명` IS NOT NULL AND COALESCE(`자재그룹명`, '') <> 'FC전용상품' THEN `매출액` ELSE 0 END) AS generic_sales,
                SUM(CASE WHEN `자재그룹명` IS NOT NULL THEN `매출액` ELSE 0 END) AS classified_sales
            FROM {main.T_MAIN}
            WHERE `사업부명` = {_sql(access_control.AUTH_DEPT)}
              AND `년월` = {_sql(latest)}
              AND COALESCE(`ZC본부명`, '') <> ''
            GROUP BY COALESCE(`ZC본부`, ''), COALESCE(`ZC본부명`, '미분류')
        ),
        my_sales AS (
            SELECT
                COALESCE(`ZC본부`, '') AS brand_code,
                COALESCE(`ZC본부명`, '미분류') AS brand_name,
                SUM(`매출액`) AS my_sales,
                COUNT(DISTINCT `ZC본부`) AS my_customer_count
            FROM {main.T_MAIN}
            WHERE {scope}
              AND `년월` = {_sql(latest)}
              AND COALESCE(`ZC본부명`, '') <> ''
            GROUP BY COALESCE(`ZC본부`, ''), COALESCE(`ZC본부명`, '미분류')
        )
        SELECT
            a.brand_code,
            a.brand_name,
            a.sales,
            a.customer_count,
            a.dedicated_sales,
            a.generic_sales,
            a.classified_sales,
            COALESCE(ms.my_sales, 0) AS my_sales,
            COALESCE(ms.my_customer_count, 0) AS my_customer_count
        FROM brand_all a
        INNER JOIN my_brands b ON a.brand_code = b.brand_code AND a.brand_name = b.brand_name
        LEFT JOIN my_sales ms ON a.brand_code = ms.brand_code AND a.brand_name = ms.brand_name
        WHERE a.sales <> 0
        ORDER BY a.sales DESC
        LIMIT 2000
    """)
    zc8_rows: list[dict] = []
    gen_sales = gen_my_sales = 0.0
    gen_count = gen_my_count = 0
    for r in rows:
        code = str(r.get("brand_code") or "")
        is_zc8 = code.lstrip("0")[:1] == "8"
        sales = float(r.get("sales") or 0)
        classified = float(r.get("classified_sales") or 0)
        row_out = {
            **r,
            "sales_m": _money_m(sales),
            "my_sales_m": _money_m(r.get("my_sales")),
            "generic_ratio": _pct((float(r.get("generic_sales") or 0) / classified) if classified else 0),
            "cm_rate": None,
        }
        if is_zc8:
            zc8_rows.append(row_out)
        else:
            gen_sales += sales
            gen_my_sales += float(r.get("my_sales") or 0)
            gen_count += int(r.get("customer_count") or 0)
            gen_my_count += int(r.get("my_customer_count") or 0)
    out = zc8_rows
    if gen_sales > 0 or gen_my_count > 0:
        out.append({
            "brand_code": "일반외식",
            "brand_name": "🧑\u200d🍳일반외식업장",
            "sales": gen_sales,
            "sales_m": _money_m(gen_sales),
            "my_sales": gen_my_sales,
            "my_sales_m": _money_m(gen_my_sales),
            "customer_count": gen_count,
            "my_customer_count": gen_my_count,
            "dedicated_sales": 0, "generic_sales": 0, "classified_sales": 0,
            "generic_ratio": 0.0, "cm_rate": None,
        })
    # 팀리더는 캐시 저장 안함, 일반도 빈 결과는 저장 안함
    if out:
        _cache_set(f"brands:{emp_code}", out)
    return out



def portal_dashboard(emp_code: str = _DEFAULT_EMP_CODE) -> dict:
    cached = _cache_get(f"dashboard:{emp_code}")
    if cached is not None:
        return cached
    import main
    is_leader = _is_team_leader(emp_code)
    team_name = _leader_team(emp_code)
    scope = _scope_cond(emp_code)

    # ── Phase 1: 독립 쿼리 4개 병렬 실행 ──────────────────────────
    with ThreadPoolExecutor(max_workers=4) as ex:
        f_latest  = ex.submit(_latest_ym, emp_code)
        f_brands  = ex.submit(_brand_rows, emp_code)
        f_profit  = ex.submit(_profit_latest_ym, emp_code)
    latest     = f_latest.result()
    brands     = f_brands.result()
    profit_ym  = f_profit.result()

    # ── Phase 2: latest/profit_ym 확정 후 나머지 4개 + CM맵 병렬 실행 ──
    def _q_summary():
        if not latest:
            return {}
        rows = _q(f"""
            WITH base AS (
                SELECT `ZC본부`, `거래처`, `매출액`
                FROM {main.T_MAIN}
                WHERE {scope}
                  AND `년월` = {_sql(latest)}
            )
            SELECT
                SUM(`매출액`) AS sales,
                COUNT(DISTINCT CASE
                    WHEN `ZC본부` IS NOT NULL
                     AND LEFT(TRIM(LEADING '0' FROM TRIM(CAST(`ZC본부` AS STRING))), 1) = '8'
                    THEN `ZC본부` ELSE NULL END) AS brand_count,
                COUNT(DISTINCT CASE
                    WHEN `ZC본부` IS NOT NULL
                     AND LEFT(TRIM(LEADING '0' FROM TRIM(CAST(`ZC본부` AS STRING))), 1) = '8'
                    THEN `거래처` ELSE NULL END) AS franchise_count,
                COUNT(DISTINCT CASE
                    WHEN `ZC본부` IS NULL
                      OR LEFT(TRIM(LEADING '0' FROM TRIM(CAST(`ZC본부` AS STRING))), 1) <> '8'
                    THEN `거래처` ELSE NULL END) AS general_count,
                COUNT(DISTINCT `거래처`) AS total_count
            FROM base
        """)
        return rows[0] if rows else {}

    def _q_bill_date():
        return _latest_bill_date(emp_code, latest) if latest else ""

    def _q_cm():
        if not profit_ym:
            return 0.0
        try:
            rows = _q(f"""
                WITH my_customers AS (
                    SELECT DISTINCT `거래처`
                    FROM {main.T_MAIN}
                    WHERE {scope}
                )
                SELECT CASE WHEN SUM(p.`FI매출액`) = 0 THEN 0
                            ELSE SUM(p.`공헌이익`) / SUM(p.`FI매출액`) END AS cm_rate
                FROM {main.T_PROFIT} p
                INNER JOIN my_customers c ON TRIM(LEADING '0' FROM CAST(p.`고객` AS STRING)) = TRIM(LEADING '0' FROM CAST(c.`거래처` AS STRING))
                WHERE DATE_FORMAT(p.`날짜`, 'yyyyMM') = {_sql(profit_ym)}
            """)
            return _pct((rows[0] or {}).get("cm_rate")) if rows else 0.0
        except Exception:
            return 0.0

    def _q_ar():
        if not latest:
            return 0
        try:
            if is_leader:
                rows = _q(f"""
                    WITH team_emps AS (
                        SELECT DISTINCT `영업사원`
                        FROM {main.T_MAIN}
                        WHERE {scope} AND `년월` = {_sql(latest)}
                    )
                    SELECT SUM(a.`현재잔액`) AS balance
                    FROM {main.T_AR} a
                    INNER JOIN team_emps t ON a.`영업사원` = t.`영업사원`
                    WHERE a.`년월` = {_sql(latest)}
                """)
            else:
                rows = _q(f"""
                    SELECT SUM(`현재잔액`) AS balance
                    FROM {main.T_AR}
                    WHERE `영업사원` = {_sql(emp_code)}
                      AND `년월` = {_sql(latest)}
                """)
            return _won_m((rows[0] or {}).get("balance")) if rows else 0
        except Exception:
            return 0

    with ThreadPoolExecutor(max_workers=5) as ex:
        f_summary   = ex.submit(_q_summary)
        f_bill_date = ex.submit(_q_bill_date)
        f_cm        = ex.submit(_q_cm)
        f_ar        = ex.submit(_q_ar)
        f_cm_map    = ex.submit(_brand_cm_map, emp_code, profit_ym)
    summary          = f_summary.result()
    latest_bill_date = f_bill_date.result()
    cm_rate          = f_cm.result()
    ar_balance       = f_ar.result()
    cm_map           = f_cm_map.result()

    # 브랜드 목록에 CM% 머지
    brands_with_cm = []
    for b in brands:
        brands_with_cm.append({**b, "cm_rate": cm_map.get(str(b.get("brand_code") or ""), None)})

    data = {
        "latest_ym": latest,
        "latest_bill_date": latest_bill_date,
        "profit_ym": profit_ym,
        "period_months": [latest] if latest else [],
        "sales_m": _money_m(summary.get("sales")),
        "brand_count": int(summary.get("brand_count") or 0),
        "franchise_count": int(summary.get("franchise_count") or 0),
        "general_count": int(summary.get("general_count") or 0),
        "customer_count": int(summary.get("total_count") or 0),
        "cm_rate": cm_rate,
        "ar_balance_m": ar_balance,
        "brands": brands_with_cm,
        "is_leader": is_leader,
        "team_name": team_name,
    }
    return _cache_set(f"dashboard:{emp_code}", data)


def _pick_brand(brand_name: str | None, emp_code: str = _DEFAULT_EMP_CODE) -> dict | None:
    brands = _brand_rows(emp_code)
    if not brands:
        return None
    if brand_name:
        for b in brands:
            if b.get("brand_name") == brand_name or b.get("brand_code") == brand_name:
                return b
    # 기본 pick: 가상 브랜드(일반외식) 는 사전계산 테이블에 없어서 30초 fallback 유발 →
    #           실제 ZC본부 브랜드 중 첫 번째를 선택
    def _is_virtual(b: dict) -> bool:
        return str(b.get("brand_code") or "") in ("", "일반외식")

    for b in brands:
        if _is_virtual(b):
            continue
        if "생활맥주" in str(b.get("brand_name") or ""):
            return b
    for b in brands:
        if not _is_virtual(b):
            return b
    # 진짜 브랜드가 없으면 (관리자/전체 아닌 경우) 마지막 fallback 으로 첫 항목
    return brands[0]


# 추천상품에 포함되기 위한 최소 "타매장 사용률"(%) 기준치. 이 값 미만은 추천/기회매출액 계산에서 제외된다.
ADOPTION_RATE_MIN = 30.0
# 사용자가 "채택률 기준 낮추기" 버튼으로 선택할 수 있는 단계값(%). 특정 브랜드는 가맹점
# 구성이 매우 다양(SKU가 세분화)해 기본 30% 기준으로는 추천 후보 상품이 아예 0개가 되는
# 경우가 있어, 화면에서 사용자가 직접 기준을 단계적으로 낮춰볼 수 있게 한다.
ADOPTION_RATE_MIN_STEPS = (30.0, 20.0, 10.0, 0.0)


def _clamp_adoption_rate_min(value) -> float:
    """요청으로 들어온 채택률 기준값을 허용된 단계값 중 가장 가까운 값으로 스냅한다.
    값이 없거나 해석 불가하면 기본값(ADOPTION_RATE_MIN)을 반환한다."""
    if value is None:
        return ADOPTION_RATE_MIN
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ADOPTION_RATE_MIN
    return min(ADOPTION_RATE_MIN_STEPS, key=lambda s: abs(s - v))


def _recommend_products(
    brand_name: str, customer_code: str, months: list[str], emp_code: str = _DEFAULT_EMP_CODE,
    target_total_sales_m: float = 0.0, adoption_rate_min: float = ADOPTION_RATE_MIN,
) -> list[dict]:
    """가맹점(customer_code)이 아직 쓰지 않는 범용상품 추천 목록.

    정렬 기준: 이 가맹점의 매출 규모를 가정했을 때 "얼마나 써야 하는 상품인지"
    (예상 기회매출액) 내림차순. 단순히 다른 가맹점 채택 수/GP율이 아니라,
    실제 채택 가맹점들의 (사용수량 ÷ 그 가맹점 전체매출) 평균 원단위 사용강도를
    이 가맹점의 전체매출 규모에 대입해 예상사용수량·예상기회매출을 추정한다.
    타매장 사용률(adoption_rate)이 adoption_rate_min(%, 기본 ADOPTION_RATE_MIN) 미만인
    상품은 제외한다. (가맹점 구성이 다양한 일부 브랜드는 화면의 "채택률 기준 낮추기"
    버튼을 통해 이 값을 낮춰 호출할 수 있다.)
    """
    import main
    target_total_sales_raw = float(target_total_sales_m or 0) * 10_000.0  # 백만원 → raw(100원 단위)

    total_fr_rows = _q(f"""
        SELECT COUNT(DISTINCT `거래처`) AS total
        FROM {main.T_MAIN}
        WHERE `ZC본부명` = {_sql(brand_name)}
          AND `년월` IN ({_in_months(months)})
    """)
    total_franchises = int((total_fr_rows[0] or {}).get("total") or 0) if total_fr_rows else 0

    rows = _q(f"""
        WITH target_products AS (
            SELECT DISTINCT `자재`
            FROM {main.T_MAIN}
            WHERE `ZC본부명` = {_sql(brand_name)}
              AND `거래처` = {_sql(customer_code)}
              AND `년월` IN ({_in_months(months)})
              AND `자재그룹명` IS NOT NULL
              AND COALESCE(`자재그룹명`, '') <> 'FC전용상품'
        ),
        customer_totals AS (
            SELECT `거래처` AS customer_code, SUM(`매출액`) AS cust_total_sales
            FROM {main.T_MAIN}
            WHERE `ZC본부명` = {_sql(brand_name)}
              AND `년월` IN ({_in_months(months)})
            GROUP BY `거래처`
        ),
        product_customer AS (
            SELECT `자재` AS product_code,
                   MAX(`자재명`) AS product_name,
                   `거래처` AS customer_code,
                   SUM(`매출액`) AS cust_sales,
                   SUM(COALESCE(`매출수량`, 0)) AS cust_qty,
                   SUM(COALESCE(`매출원가`, 0)) AS cust_cost
            FROM {main.T_MAIN}
            WHERE `ZC본부명` = {_sql(brand_name)}
              AND `년월` IN ({_in_months(months)})
              AND `자재그룹명` IS NOT NULL
              AND COALESCE(`자재그룹명`, '') <> 'FC전용상품'
              AND `거래처` <> {_sql(customer_code)}
              AND `자재` NOT IN (SELECT `자재` FROM target_products)
            GROUP BY `자재`, `거래처`
        )
        SELECT pc.product_code,
               MAX(pc.product_name) AS product_name,
               COUNT(DISTINCT pc.customer_code) AS adopter_count,
               SUM(pc.cust_sales) AS sales,
               SUM(pc.cust_qty) AS total_qty,
               SUM(pc.cust_cost) AS total_cost,
               CASE WHEN SUM(pc.cust_sales) = 0 THEN 0
                    ELSE (SUM(pc.cust_sales) - SUM(pc.cust_cost)) / SUM(pc.cust_sales) END AS gp_rate,
               AVG(CASE WHEN ct.cust_total_sales > 0 THEN pc.cust_qty / ct.cust_total_sales ELSE NULL END) AS qty_intensity
        FROM product_customer pc
        JOIN customer_totals ct ON pc.customer_code = ct.customer_code
        GROUP BY pc.product_code
        HAVING SUM(pc.cust_sales) > 0
        ORDER BY sales DESC
        LIMIT 200
    """)
    result = []
    for r in rows:
        sales         = float(r.get("sales") or 0)
        total_qty     = float(r.get("total_qty") or 0)
        total_cost    = float(r.get("total_cost") or 0)
        adopter_count = int(r.get("adopter_count") or 0)
        qty_intensity = float(r.get("qty_intensity") or 0)
        # 단가/원가 단위 계산: raw 매출액 1단위 = 100원 (SUM/10,000 = 백만원 기준)
        # → 원(₩) 단위로 변환하려면 ×100 필요
        unit_price = round(sales / total_qty * 100)       if total_qty > 0 else 0
        unit_cost  = round(total_cost / total_qty * 100)  if total_qty > 0 else 0
        # 예상사용수량 = (채택 가맹점 평균 사용강도: 수량÷전체매출) × 이 가맹점 전체매출
        expected_qty = max(0, round(qty_intensity * target_total_sales_raw)) if target_total_sales_raw > 0 else 0
        avg_unit_sales_raw = (sales / total_qty) if total_qty > 0 else 0
        expected_sales_m = _money_m2(expected_qty * avg_unit_sales_raw)
        adoption_rate = round(adopter_count / total_franchises * 100, 1) if total_franchises > 0 else 0.0
        if total_franchises > 0 and adoption_rate < adoption_rate_min:
            continue  # 타매장 사용률 기준치 미만 상품은 추천에서 제외
        result.append({
            **r,
            "sales_m":          _money_m(sales),
            "gp_pct":           _pct(r.get("gp_rate")),
            "unit_price":       unit_price,   # 평균 단가 (₩)
            "unit_cost":        unit_cost,    # 평균 단가 원가 (₩)
            "adoption_rate":    adoption_rate,     # 가맹점 사용률(%) = 채택 가맹점 수 / 전체 가맹점 수
            "expected_qty":     int(expected_qty),  # 이 가맹점 예상사용수량
            "expected_sales_m": expected_sales_m,   # 이 가맹점 기회매출액(백만원, 소수점 2자리)
        })
    # 이 가맹점 매출 규모 기준 "많이 써야 하는 상품" 순 → 예상기회매출 내림차순
    result.sort(key=lambda x: (-(x.get("expected_sales_m") or 0), -(x.get("adopter_count") or 0), -(x.get("gp_pct") or 0)))
    return result


def _dm_message(brand_name: str, customer: dict, brand_avg: float, products: list[dict]) -> str:
    product_lines = "\n".join(
        f"- [{p.get('product_code','')}] {p.get('product_name') or p.get('product_code')}"
        for p in products[:5]
    ) or "- 추천 후보 상품 확인 필요"
    body = (
        f"안녕하세요, {customer.get('customer_name')} 사장님.\n\n"
        f"동원홈푸드를 이용해 주셔서 감사합니다. "
        f"동원홈푸드 영업담당자입니다.\n\n"
        "동일 브랜드 내 다른 가맹점에서 사용 빈도가 높은 상품 중 아직 주문이 없는 품목이 있어 추천드립니다.\n\n"
        f"추천 품목\n{product_lines}\n\n"
        "해당 상품은 다른 가맹점에서 꾸준히 사용 중인 품목으로, 메뉴 운영 안정화와 원가 개선 관점에서 검토해보시면 좋겠습니다."
    )
    return _apply_ad_compliance(body, customer.get("customer_code") or "")


import re as _re_ad

_AD_PREFIX = "[광고]"
_AD_PREFIX_RE = _re_ad.compile(r"^\s*(?:[\[\(（【]\s*광\s*고\s*[\]\)）】]\s*)+")
_OPTOUT_LINE_RE = _re_ad.compile(r"수\s*신\s*거\s*부|수\s*신\s*동\s*의\s*해\s*제|/portal/optout|/portal/o/")
# 수신거부 방식 변경: 링크 방식 → 푸드가이드 앱 내 설정 안내 (고정 문구)
_OPTOUT_GUIDE = "수신거부 방법 : 푸드가이드 - 환경설정 - 수신동의 해제"


def _strip_ad_compliance(message: str) -> str:
    """메시지에서 [광고] 접두어와 수신거부 안내 줄을 모두 제거해 '본문'만 남긴다.
    (사용자가 임의로 수정·일부 삭제한 [광고]/수신거부 문구도 전부 걷어내고 서버가 정규 문구로 다시 붙이기 위함)"""
    msg = str(message or "").replace("\r\n", "\n").replace("\r", "\n")
    msg = _AD_PREFIX_RE.sub("", msg, count=1)
    lines = [ln for ln in msg.split("\n") if not _OPTOUT_LINE_RE.search(ln)]
    return "\n".join(lines).strip()


def _apply_ad_compliance(message: str, customer_code: str) -> str:
    """정보통신망법 준수: 메시지 앞 [광고] 표시 + 맨 끝 수신거부 방법(푸드가이드 - 환경설정 - 수신동의 해제)을
    '항상' 정규 형식으로 부여한다.

    사용자 입력에 들어있는 [광고]/수신거부 문구는 모두 제거한 뒤 정규 문구로 다시 조립한다.
    멱등(idempotent)이라 여러 번 적용해도 결과가 같다. (customer_code는 호환을 위해 유지)
    ※ 과거 발송분의 /portal/o/ 링크 페이지는 계속 유효하다."""
    body = _strip_ad_compliance(message)
    return f"{_AD_PREFIX} {body}\n\n{_OPTOUT_GUIDE}"


def _dm_block_reason(customer_code: str, phone: str, scheduled_at: str) -> str:
    """DM 발송 차단 사유 (긴급 중단 스위치 / 수신거부 고객 / 발송가능시간 외). 없으면 빈 문자열."""
    if DM_SEND_DISABLED:
        return DM_SEND_DISABLED_MESSAGE
    try:
        if portal_db.is_customer_optout(customer_code, phone):
            return "수신거부 등록 고객입니다. DM을 발송할 수 없습니다."
    except Exception:
        logger.exception("[DM] 수신거부 확인 실패: customer_code=%s", customer_code)
    # 마케팅·광고 수신동의 둘 다 Y 인 고객만 발송 가능 (fail closed: 확인 불가 시 차단)
    try:
        _ok, _why = portal_consent.check_send(customer_code, phone)
    except Exception:
        logger.exception("[DM] 수신동의 확인 실패: customer_code=%s", customer_code)
        _ok, _why = False, "고객 수신동의 현황을 확인할 수 없어 DM을 발송할 수 없습니다."
    if not _ok:
        return _why
    import datetime as _dt_win
    try:
        if scheduled_at:
            # 예약시각은 사용자가 화면에서 직접 입력한 KST 벽시계 시각(naive)이므로 그대로 사용
            _check_dt = _dt_win.datetime.strptime(scheduled_at[:16], "%Y-%m-%d %H:%M")
        else:
            # Azure App Service(Linux) 컨테이너는 OS 시간대가 UTC이므로 KST 기준으로 판정
            _check_dt = _dt_win.datetime.now(_KST)
        if not _is_within_send_window(_check_dt):
            return (
                f"발송가능시간(오전 {_DM_SEND_HOUR_START}시~오후 {_DM_SEND_HOUR_END - 12}시)이 아닙니다. "
                + ("예약 시각을 해당 시간대로 지정해주세요." if scheduled_at else "발송가능시간 내에 다시 시도해주세요.")
            )
    except Exception:
        logger.exception("[DM] 발송시간 검증 실패: scheduled_at=%s", scheduled_at)
    return ""


def _json_safe(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


def _page_items(items: list[dict], page: int, per_page: int = 10) -> tuple[list[dict], dict]:
    total = len(items)
    total_pages = max(1, (total + per_page - 1) // per_page)
    current = min(max(1, int(page or 1)), total_pages)
    start = (current - 1) * per_page
    return items[start:start + per_page], {
        "page": current,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "has_prev": current > 1,
        "has_next": current < total_pages,
        "prev_page": max(1, current - 1),
        "next_page": min(total_pages, current + 1),
        "start": start + 1 if total else 0,
        "end": min(total, start + per_page),
    }


def brand_report(
    brand_name: str | None = None,
    emp_code: str = _DEFAULT_EMP_CODE,
    threshold_pct: float | None = None,
    customer_page: int = 1,
    target_page: int = 1,
    ym_mode: str = "prev",  # "prev"=전월 / "current"=당월
) -> dict:
    # ── 사전계산 테이블 우선 조회 (팀리더는 실시간 쿼리 강제 — 캐시 테이블이 개인 범위로 잘못 캐싱될 수 있음) ──────────
    picked = _pick_brand(brand_name, emp_code)
    if picked:
        try:
            from portal_refresh import read_brand_report_from_table
            cached = read_brand_report_from_table(
                emp_code,
                str(picked.get("brand_name") or ""),
                threshold_pct=threshold_pct,
                customer_page=customer_page,
                target_page=target_page,
                ym_mode=ym_mode,
            )
            if cached is not None:
                return cached
        except Exception as _pre_err:
            logger.warning(f"[brand_report] precomputed fallback ({emp_code}): {_pre_err}")
    # ── fallback: 실시간 쿼리 ─────────────────────────────────────────
    if not picked:
        return {
            "brand": None,
            "brands": [],
            "customers": [],
            "targets": [],
            "latest_ym": "",
            "period_months": [],
            "brand_avg": 0,
            "threshold": 0,
            "threshold_max": 0,
            "customer_page": [],
            "target_page": [],
            "customer_pagination": {},
            "target_pagination": {},
            "target_count": 0,
            "proposal_possible_sales_m": 0,
            "generic_gp_rate": 0,
            "expected_profit_increase_m": 0,
        }
    import main
    latest = _latest_ym(emp_code)
    months = _period_months(latest, 3)
    prev_ym = _month_shift(latest, -1) if latest else ""
    # ym_mode 에 따라 라이브 쿼리도 대상 월 스위칭
    _ym_mode = (ym_mode or "prev").lower()
    selected_ym = latest if _ym_mode == "current" else (prev_ym or latest)
    bname = str(picked.get("brand_name") or "")
    bcode = str(picked.get("brand_code") or "")
    # ── 가상 브랜드 '일반외식업장' 대응 ────────────────────────────────
    # T_MAIN 의 ZC본부명 에는 '🧑‍🍳일반외식업장' 값이 존재하지 않음 (가상 브랜드).
    # 따라서 실 브랜드는 `ZC본부명 = <bname>` 로, 일반외식은 ZC본부 8*이 아닌 조건으로 필터해야 함.
    _is_generic = (bcode == "일반외식")
    _brand_where = (
        "(`ZC본부` IS NULL OR LEFT(TRIM(LEADING '0' FROM TRIM(CAST(`ZC본부` AS STRING))), 1) <> '8')"
        if _is_generic
        else f"`ZC본부명` = {_sql(bname)}"
    )
    # 일반외식업장은 외식식재사업부 로 스코프 한정 필요 (다른 사업부 매출 유입 방지)
    _div_where = " AND `사업부명` = '외식식재사업부'" if _is_generic else ""

    monthly_rows = _q(f"""
        SELECT `년월` AS ym,
               SUM(`매출액`) AS sales
        FROM {main.T_MAIN}
        WHERE {_brand_where}
          AND `년월` IN ({_in_months(months)}){_div_where}
        GROUP BY `년월`
        ORDER BY `년월`
    """) if months else []
    monthly_sales = [{**r, "sales_m": _money_m(r.get("sales"))} for r in monthly_rows]
    current_month_sales_m = next((int(r.get("sales_m") or 0) for r in monthly_sales if str(r.get("ym")) == selected_ym), 0)
    avg_rows = _q(f"""
           SELECT CASE WHEN SUM(CASE WHEN `자재그룹명` IS NOT NULL THEN `매출액` ELSE 0 END) = 0 THEN 0
                    ELSE SUM(CASE WHEN `자재그룹명` IS NOT NULL AND COALESCE(`자재그룹명`, '') <> 'FC전용상품' THEN `매출액` ELSE 0 END)
                        / SUM(CASE WHEN `자재그룹명` IS NOT NULL THEN `매출액` ELSE 0 END) END AS brand_avg,
               SUM(`매출액`) AS sales,
               COUNT(DISTINCT `ZC본부`) AS customer_count
        FROM {main.T_MAIN}
        WHERE {_brand_where}
                    AND `년월` = {_sql(selected_ym)}{_div_where}
    """)
    avg = _pct((avg_rows[0] or {}).get("brand_avg")) if avg_rows else 0
    brand_total_sales_m = _money_m((avg_rows[0] or {}).get("sales")) if avg_rows else 0
    threshold_max = 100.0
    threshold = round(min(threshold_max, max(0.0, avg if threshold_pct is None else float(threshold_pct))), 1)
    gp_rows = _q(f"""
        SELECT CASE WHEN SUM(`매출액`) = 0 THEN 0
                    ELSE (SUM(`매출액`) - SUM(COALESCE(`매출원가`, 0))) / SUM(`매출액`) END AS generic_gp_rate
        FROM {main.T_MAIN}
        WHERE {_brand_where}
          AND `년월` = {_sql(selected_ym)}
          AND `자재그룹명` IS NOT NULL
          AND COALESCE(`자재그룹명`, '') <> 'FC전용상품'{_div_where}
    """)
    generic_gp_rate = _pct((gp_rows[0] or {}).get("generic_gp_rate")) if gp_rows else 0
    # 거래처(고객코드) 기준 집계: 개별 가맹점 단위로 집계
    scope = _scope_cond(emp_code)
    rows = _q(f"""
        SELECT COALESCE(`거래처`, '') AS customer_code,
               MAX(COALESCE(`거래처명`, '')) AS customer_name,
               SUM(`매출액`) AS sales,
               SUM(CASE WHEN COALESCE(`자재그룹명`, '') = 'FC전용상품' THEN `매출액` ELSE 0 END) AS dedicated_sales,
               SUM(CASE WHEN `자재그룹명` IS NOT NULL AND COALESCE(`자재그룹명`, '') <> 'FC전용상품' THEN `매출액` ELSE 0 END) AS generic_sales,
               CASE WHEN SUM(CASE WHEN `자재그룹명` IS NOT NULL THEN `매출액` ELSE 0 END) = 0 THEN 0
                    ELSE SUM(CASE WHEN `자재그룹명` IS NOT NULL AND COALESCE(`자재그룹명`, '') <> 'FC전용상품' THEN `매출액` ELSE 0 END)
                         / SUM(CASE WHEN `자재그룹명` IS NOT NULL THEN `매출액` ELSE 0 END) END AS generic_ratio
        FROM {main.T_MAIN}
        WHERE {scope}
          AND {_brand_where}
          AND `년월` = {_sql(selected_ym)}{_div_where}
        GROUP BY `거래처`, `거래처명`
        HAVING SUM(`매출액`) > 0
        ORDER BY sales DESC
    """)
    customers = []
    proposal_possible_sales_raw = 0.0
    target_ratio = min(0.999, max(0.0, avg / 100.0))
    for r in rows:
        sales = float(r.get("sales") or 0)
        dedicated_sales = float(r.get("dedicated_sales") or 0)
        generic_sales = float(r.get("generic_sales") or 0)
        classified_sales = max(0.0, dedicated_sales + generic_sales)
        ratio = _pct(r.get("generic_ratio"))
        is_target = ratio < threshold
        needed_generic_sales = 0.0
        if is_target and target_ratio > 0 and classified_sales > 0:
            needed_generic_sales = max(0.0, (target_ratio * classified_sales - generic_sales) / (1.0 - target_ratio))
            proposal_possible_sales_raw += needed_generic_sales
        c = {
            "customer_code": str(r.get("customer_code") or ""),
            "customer_name": str(r.get("customer_name") or ""),
            "sales_m": _money_m(sales),
            "dedicated_sales_m": _money_m(dedicated_sales),
            "generic_sales_m": _money_m(generic_sales),
            "generic_ratio": ratio,
            "dedicated_ratio": round(max(0.0, 100.0 - ratio), 1),
            "gap": round(ratio - avg, 1),
            "is_target": is_target,
            "proposal_possible_sales_m": _money_m2(needed_generic_sales),
        }
        customers.append(c)
    targets = [c for c in customers if c["is_target"]]
    is_fallback_targets = False
    customer_page_items, customer_pagination = _page_items(customers, customer_page, 10)
    target_page_items, target_pagination = _page_items(targets, target_page, 10)
    proposal_possible_sales_m = _money_m(proposal_possible_sales_raw)
    expected_profit_increase_m = int(round(proposal_possible_sales_m * (generic_gp_rate / 100.0)))
    return {
        "brand": picked,
        "brands": _brand_rows(emp_code),
        "latest_ym": latest,
        "prev_ym": prev_ym,
        "selected_ym": selected_ym,
        "ym_mode": _ym_mode,
        "period_months": months,
        "monthly_sales": monthly_sales,
        "brand_avg": avg,
        "brand_total_sales_m": _money_m(sum(float(r.get("sales") or 0) for r in rows)),  # selected_ym 기준 내 담당 합산
        "customers": customers,
        "customer_page": customer_page_items,
        "customer_pagination": customer_pagination,
        "targets": targets,
        "target_page": target_page_items,
        "target_pagination": target_pagination,
        "target_count": len(targets),
        "is_fallback_targets": is_fallback_targets,
        "threshold": threshold,
        "threshold_max": threshold_max,
        "proposal_possible_sales_m": proposal_possible_sales_m,
        "generic_gp_rate": generic_gp_rate,
        "expected_profit_increase_m": expected_profit_increase_m,
        "is_leader": _is_team_leader(emp_code),
        "team_name": _leader_team(emp_code),
    }


# ── 분포분석: 나이대별 / 지역별 / 매출액별 범용상품 비중 분포 (막대그래프) ──
# 사전계산 캐시(portal_refresh.read_brand_report_from_table)와 분리된 별도
# 실시간 집계 — brand_report() 의 customers 쿼리를 재사용하되, 여기에
# 고객마스터(사업자번호/주민_법인번호)를 조인해 개인사업자(가맹점주)의
# 생년월일을 추출, 나이대를 산출한다. 법인/조인실패 건은 나이대 분포에서 제외.
_AGE_BUCKET_ORDER = ["20대 미만", "20대", "30대", "40대", "50대", "60대", "70대 이상"]
_REVENUE_BUCKET_ORDER = ["1분위 (상위 20%)", "2분위 (21~40%)", "3분위 (41~60%)", "4분위 (61~80%)", "5분위 (하위 20%)"]


def _derive_age_bucket(biz_no, rrn) -> str | None:
    """사업자번호 4번째 자리 == '8' 이면 법인 → 제외.
    개인사업자는 주민_법인번호 앞 6자리(YYMMDD) + 7번째 자리(성별/세기코드)로 생년 산출.
    7번째 자리가 1/2 → 1900년대, 3/4 → 2000년대, 그 외(5~9,0, 외국인/특수)는 나이 산출 불가로 제외."""
    biz_no = str(biz_no or "").strip()
    rrn = str(rrn or "").strip()
    if len(biz_no) < 4 or biz_no[3] == "8":
        return None
    if len(rrn) < 7 or not rrn[:6].isdigit():
        return None
    yy, mm, dd = int(rrn[0:2]), int(rrn[2:4]), int(rrn[4:6])
    if not (1 <= mm <= 12 and 1 <= dd <= 31):
        return None
    century_digit = rrn[6]
    if century_digit in ("1", "2"):
        birth_year = 1900 + yy
    elif century_digit in ("3", "4"):
        birth_year = 2000 + yy
    else:
        return None  # 외국인(5~8)/특수(9,0) 코드 → 나이 산출 제외
    import datetime as _dt
    age = _dt.date.today().year - birth_year
    if age < 20:
        return "20대 미만"
    if age >= 70:
        return "70대 이상"
    return f"{(age // 10) * 10}대"


def _derive_region_bucket(region_name) -> str:
    r = str(region_name or "").strip()
    if not r:
        return "미상"
    return r.split()[0]


def brand_demographics(
    brand_name: str | None = None,
    emp_code: str = _DEFAULT_EMP_CODE,
    ym_mode: str = "prev",
) -> dict:
    """분포분석 화면 하단 3분할 막대그래프 데이터: 나이대별/지역별/매출액별
    범용상품 비중(가중평균, %) 분포. 항상 실시간 쿼리 (사전계산 캐시 미사용)."""
    empty = {"selected_ym": "", "age": [], "age_excluded_count": 0, "region": [], "revenue": []}
    picked = _pick_brand(brand_name, emp_code)
    if not picked:
        return empty
    import main
    latest = _latest_ym(emp_code)
    prev_ym = _month_shift(latest, -1) if latest else ""
    _ym_mode = (ym_mode or "prev").lower()
    selected_ym = latest if _ym_mode == "current" else (prev_ym or latest)
    if not selected_ym:
        return empty
    bname = str(picked.get("brand_name") or "")
    bcode = str(picked.get("brand_code") or "")
    _is_generic = (bcode == "일반외식")
    _brand_where = (
        "(`ZC본부` IS NULL OR LEFT(TRIM(LEADING '0' FROM TRIM(CAST(`ZC본부` AS STRING))), 1) <> '8')"
        if _is_generic
        else f"`ZC본부명` = {_sql(bname)}"
    )
    _div_where = " AND `사업부명` = '외식식재사업부'" if _is_generic else ""
    scope = _scope_cond(emp_code)

    base_rows = _q(f"""
        SELECT COALESCE(`거래처`, '') AS customer_code,
               MAX(`판매구역명`) AS region_name,
               SUM(`매출액`) AS sales,
               SUM(CASE WHEN COALESCE(`자재그룹명`, '') = 'FC전용상품' THEN `매출액` ELSE 0 END) AS dedicated_sales,
               SUM(CASE WHEN `자재그룹명` IS NOT NULL AND COALESCE(`자재그룹명`, '') <> 'FC전용상품' THEN `매출액` ELSE 0 END) AS generic_sales
        FROM {main.T_MAIN}
        WHERE {scope}
          AND {_brand_where}
          AND `년월` = {_sql(selected_ym)}{_div_where}
        GROUP BY `거래처`
        HAVING SUM(`매출액`) > 0
    """)
    if not base_rows:
        return {**empty, "selected_ym": selected_ym}

    # 고객마스터 조인 (나이대 산출용) — 실패해도 지역/매출액 분포는 그대로 반환
    age_map: dict[str, tuple] = {}
    try:
        codes_in = ", ".join(
            _sql(str(r.get("customer_code") or "").lstrip("0") or "0") for r in base_rows
        )
        cm_rows = _q(f"""
            SELECT TRIM(LEADING '0' FROM `고객코드`) AS ccode, `사업자번호` AS biz_no, `주민_법인번호` AS rrn
            FROM {main.T_CUSTOMER_MASTER}
            WHERE TRIM(LEADING '0' FROM `고객코드`) IN ({codes_in})
        """) if base_rows else []
        for r in cm_rows:
            age_map[str(r.get("ccode") or "")] = (r.get("biz_no"), r.get("rrn"))
    except Exception as e:
        logger.warning(f"[brand_demographics] 고객마스터 조인 실패 (나이대 분포 생략): {e}")

    def _new_group():
        return {"generic": 0.0, "dedicated": 0.0, "sales": 0.0, "count": 0}

    age_groups: dict[str, dict] = {}
    region_groups: dict[str, dict] = {}
    age_excluded = 0
    ranked = sorted(base_rows, key=lambda r: float(r.get("sales") or 0), reverse=True)
    n_total = len(ranked)

    def _accumulate(groups: dict, key: str, r: dict):
        g = groups.setdefault(key, _new_group())
        g["generic"] += float(r.get("generic_sales") or 0)
        g["dedicated"] += float(r.get("dedicated_sales") or 0)
        g["sales"] += float(r.get("sales") or 0)
        g["count"] += 1

    revenue_groups: dict[str, dict] = {}
    for idx, r in enumerate(ranked):
        code_stripped = str(r.get("customer_code") or "").lstrip("0") or "0"
        biz_no, rrn = age_map.get(code_stripped, (None, None))
        age_bucket = _derive_age_bucket(biz_no, rrn)
        if age_bucket:
            _accumulate(age_groups, age_bucket, r)
        else:
            age_excluded += 1

        region_bucket = _derive_region_bucket(r.get("region_name"))
        _accumulate(region_groups, region_bucket, r)

        rank_pct = (idx / n_total) * 100 if n_total else 0
        rev_idx = min(4, int(rank_pct // 20))
        _accumulate(revenue_groups, _REVENUE_BUCKET_ORDER[rev_idx], r)

    def _finalize(groups: dict, order: list[str] | None) -> list[dict]:
        keys = [k for k in order if k in groups] if order else \
               sorted(groups.keys(), key=lambda k: groups[k]["count"], reverse=True)
        result = []
        for k in keys:
            g = groups[k]
            denom = g["generic"] + g["dedicated"]
            ratio = round(g["generic"] / denom * 100, 1) if denom > 0 else 0.0
            result.append({
                "label": k,
                "generic_ratio": ratio,
                "customer_count": g["count"],
                "sales_m": _money_m(g["sales"]),
            })
        return result

    return {
        "selected_ym": selected_ym,
        "age": _finalize(age_groups, _AGE_BUCKET_ORDER),
        "age_excluded_count": age_excluded,
        "region": _finalize(region_groups, None),
        "revenue": _finalize(revenue_groups, _REVENUE_BUCKET_ORDER),
    }


def _division_latest_ym() -> str:
    cached = _cache_get("division_latest")
    if cached:
        return str(cached)
    import main
    rows = _q(f"""
        SELECT MAX(`년월`) AS ym
        FROM {main.T_MAIN}
        WHERE `사업부명` = {_sql(access_control.AUTH_DEPT)}
          AND `매출액` IS NOT NULL
    """)
    ym = str((rows[0] or {}).get("ym") or "") if rows else ""
    return _cache_set("division_latest", ym)


def _division_bill_date(ym: str) -> str:
    cached = _cache_get(f"division_bill:{ym}")
    if cached:
        return str(cached)
    import main
    rows = _q(f"""
        SELECT MAX(`대금청구일`) AS bill_date
        FROM {main.T_MAIN}
        WHERE `사업부명` = {_sql(access_control.AUTH_DEPT)}
          AND `년월` = {_sql(ym)}
    """) if ym else []
    bill_date = str((rows[0] or {}).get("bill_date") or "") if rows else ""
    return _cache_set(f"division_bill:{ym}", bill_date)


def portal_admin_overview(thresholds: dict[str, float] | None = None) -> dict:
    # thresholds가 없는 기본 조회는 캐시 적용 (10분)
    _th = thresholds or {}
    _cache_key = f"admin_overview:{hashlib.md5(json.dumps(_th, sort_keys=True).encode()).hexdigest()[:8]}"
    cached = _cache_get(_cache_key)
    if cached is not None:
        return cached
    import main
    latest = _division_latest_ym()
    prev_ym = _month_shift(latest, -1) if latest else ""

    # ── Phase 1: latest 확정 후 독립 쿼리 3개 병렬 실행 ──────────────
    def _q_summary():
        if not latest:
            return {}
        rows = _q(f"""
            SELECT SUM(`매출액`) AS sales,
                   COUNT(DISTINCT `거래처`) AS customers,
                   COUNT(DISTINCT CASE WHEN LEFT(TRIM(LEADING '0' FROM TRIM(CAST(`ZC본부` AS STRING))), 1) = '8' THEN `ZC본부` ELSE NULL END) AS brands,
                   COUNT(DISTINCT `영업사원`) AS employees
            FROM {main.T_MAIN}
            WHERE `사업부명` = {_sql(access_control.AUTH_DEPT)}
              AND `년월` = {_sql(latest)}
        """)
        return rows[0] if rows else {}

    def _q_profit_ym():
        try:
            rows = _q(f"""
                WITH div_customers AS (
                    SELECT DISTINCT `거래처`
                    FROM {main.T_MAIN}
                    WHERE `사업부명` = {_sql(access_control.AUTH_DEPT)}
                )
                SELECT MAX(DATE_FORMAT(p.`날짜`, 'yyyyMM')) AS ym
                FROM {main.T_PROFIT} p
                INNER JOIN div_customers c ON TRIM(LEADING '0' FROM CAST(p.`고객` AS STRING)) = TRIM(LEADING '0' FROM CAST(c.`거래처` AS STRING))
            """)
            return str((rows[0] or {}).get("ym") or "") if rows else ""
        except Exception:
            return ""

    def _q_ar():
        if not latest:
            return 0
        try:
            rows = _q(f"""
                WITH div_sales AS (
                    SELECT DISTINCT `영업사원`
                    FROM {main.T_MAIN}
                    WHERE `사업부명` = {_sql(access_control.AUTH_DEPT)}
                      AND `년월` = {_sql(latest)}
                )
                SELECT SUM(a.`현재잔액`) AS balance
                FROM {main.T_AR} a
                INNER JOIN div_sales s ON a.`영업사원` = s.`영업사원`
                WHERE a.`년월` = {_sql(latest)}
            """)
            return _won_m((rows[0] or {}).get("balance")) if rows else 0
        except Exception:
            return 0

    with ThreadPoolExecutor(max_workers=4) as ex:
        f_summary   = ex.submit(_q_summary)
        f_profit_ym = ex.submit(_q_profit_ym)
        f_ar        = ex.submit(_q_ar)
        f_bill_date = ex.submit(_division_bill_date, latest)
    summary    = f_summary.result()
    profit_ym  = f_profit_ym.result()
    ar_balance = f_ar.result()
    bill_date  = f_bill_date.result()

    # ── Phase 2: profit_ym 확정 후 CM율 + solution 병렬 ──────────────
    def _q_cm():
        if not profit_ym:
            return 0.0
        try:
            rows = _q(f"""
                WITH div_customers AS (
                    SELECT DISTINCT `거래처`
                    FROM {main.T_MAIN}
                    WHERE `사업부명` = {_sql(access_control.AUTH_DEPT)}
                )
                SELECT CASE WHEN SUM(p.`FI매출액`) = 0 THEN 0
                            ELSE SUM(p.`공헌이익`) / SUM(p.`FI매출액`) END AS cm_rate
                FROM {main.T_PROFIT} p
                INNER JOIN div_customers c ON TRIM(LEADING '0' FROM CAST(p.`고객` AS STRING)) = TRIM(LEADING '0' FROM CAST(c.`거래처` AS STRING))
                WHERE DATE_FORMAT(p.`날짜`, 'yyyyMM') = {_sql(profit_ym)}
            """)
            return _pct((rows[0] or {}).get("cm_rate")) if rows else 0.0
        except Exception:
            return 0.0

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_cm       = ex.submit(_q_cm)
        f_solution = ex.submit(admin_proposal_solution, prev_ym, thresholds or {})
    cm_rate  = f_cm.result()
    solution = f_solution.result()

    result = {
        "latest_ym": latest,
        "prev_ym": prev_ym,
        "latest_bill_date": bill_date,
        "profit_ym": profit_ym,
        "sales_m": _money_m(summary.get("sales")),
        "customer_count": int(summary.get("customers") or 0),
        "brand_count": int(summary.get("brands") or 0),
        "employee_count": int(summary.get("employees") or 0),
        "cm_rate": cm_rate,
        "ar_balance_m": ar_balance,
        "solution": solution,
    }
    return _cache_set(_cache_key, result)


def admin_proposal_solution(prev_ym: str, thresholds: dict[str, float]) -> dict:
    if not prev_ym:
        return {"brands": [], "proposal_possible_sales_m": 0, "generic_gp_rate": 0, "expected_profit_increase_m": 0}
    # thresholds가 기본값(빈 dict)이면 캐시 사용
    _th_key = hashlib.md5(json.dumps(thresholds, sort_keys=True).encode()).hexdigest()[:8]
    _cache_key = f"admin_solution:{prev_ym}:{_th_key}"
    cached = _cache_get(_cache_key)
    if cached is not None:
        return cached
    import main
    rows = _q(f"""
        SELECT COALESCE(`ZC본부`, '') AS brand_code,
               COALESCE(`ZC본부명`, '미분류') AS brand_name,
               `거래처` AS customer_code,
               MAX(`거래처명`) AS customer_name,
               SUM(`매출액`) AS sales,
               SUM(CASE WHEN COALESCE(`자재그룹명`, '') = 'FC전용상품' THEN `매출액` ELSE 0 END) AS dedicated_sales,
               SUM(CASE WHEN `자재그룹명` IS NOT NULL AND COALESCE(`자재그룹명`, '') <> 'FC전용상품' THEN `매출액` ELSE 0 END) AS generic_sales,
               SUM(CASE WHEN `자재그룹명` IS NOT NULL THEN `매출액` ELSE 0 END) AS classified_sales,
               SUM(CASE WHEN `자재그룹명` IS NOT NULL AND COALESCE(`자재그룹명`, '') <> 'FC전용상품' THEN COALESCE(`매출원가`, 0) ELSE 0 END) AS generic_cost
        FROM {main.T_MAIN}
        WHERE `사업부명` = {_sql(access_control.AUTH_DEPT)}
          AND `년월` = {_sql(prev_ym)}
          AND COALESCE(`ZC본부명`, '') <> ''
          AND LEFT(TRIM(LEADING '0' FROM TRIM(CAST(`ZC본부` AS STRING))), 1) = '8'
        GROUP BY COALESCE(`ZC본부`, ''), COALESCE(`ZC본부명`, '미분류'), `거래처`
        HAVING SUM(`매출액`) > 0
    """)
    grouped: dict[str, dict] = {}
    for r in rows:
        code = str(r.get("brand_code") or "")
        name = str(r.get("brand_name") or "미분류")
        key = hashlib.md5(f"{code}|{name}".encode("utf-8")).hexdigest()[:12]
        g = grouped.setdefault(key, {
            "key": key,
            "brand_code": code,
            "brand_name": name,
            "sales": 0.0,
            "classified_sales": 0.0,
            "generic_sales": 0.0,
            "generic_cost": 0.0,
            "customer_count": 0,
            "targets": 0,
            "proposal_possible_sales": 0.0,
        })
        sales = float(r.get("sales") or 0)
        generic = float(r.get("generic_sales") or 0)
        classified = float(r.get("classified_sales") or 0)
        cost = float(r.get("generic_cost") or 0)
        g["sales"] += sales
        g["classified_sales"] += classified
        g["generic_sales"] += generic
        g["generic_cost"] += cost
        g["customer_count"] += 1
    # 2-pass: threshold default = each brand current generic ratio.
    for g in grouped.values():
        avg_pct = _pct((g["generic_sales"] / g["classified_sales"]) if g["classified_sales"] else 0)
        g["brand_avg"] = avg_pct
        g["threshold"] = round(max(0.0, min(50.0, float(thresholds.get(g["key"], avg_pct)))), 1)
    for r in rows:
        code = str(r.get("brand_code") or "")
        name = str(r.get("brand_name") or "미분류")
        key = hashlib.md5(f"{code}|{name}".encode("utf-8")).hexdigest()[:12]
        g = grouped[key]
        classified = float(r.get("classified_sales") or 0)
        generic = float(r.get("generic_sales") or 0)
        ratio_pct = _pct((generic / classified) if classified else 0)
        threshold = float(g["threshold"] or 0)
        target_ratio = min(0.999, max(0.0, threshold / 100.0))
        if classified > 0 and target_ratio > 0 and ratio_pct < threshold:
            needed = max(0.0, (target_ratio * classified - generic) / (1.0 - target_ratio))
            g["proposal_possible_sales"] += needed
            g["targets"] += 1
    brands = []
    total_proposal = 0.0
    total_expected_profit = 0.0
    for g in grouped.values():
        gp_rate = ((g["generic_sales"] - g["generic_cost"]) / g["generic_sales"]) if g["generic_sales"] else 0.0
        expected = g["proposal_possible_sales"] * gp_rate
        total_proposal += g["proposal_possible_sales"]
        total_expected_profit += expected
        brands.append({
            **g,
            "sales_m": _money_m(g["sales"]),
            "generic_sales_m": _money_m(g["generic_sales"]),
            "proposal_possible_sales_m": _money_m(g["proposal_possible_sales"]),
            "generic_gp_rate": _pct(gp_rate),
            "expected_profit_increase_m": _money_m(expected),
        })
    brands.sort(key=lambda x: x.get("proposal_possible_sales", 0), reverse=True)
    total_gp = (total_expected_profit / total_proposal) if total_proposal else 0.0
    result = {
        "brands": brands,
        "proposal_possible_sales_m": _money_m(total_proposal),
        "generic_gp_rate": _pct(total_gp),
        "expected_profit_increase_m": _money_m(total_expected_profit),
        "target_count": sum(int(b.get("targets") or 0) for b in brands),
    }
    return _cache_set(_cache_key, result)


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def portal_home(request: Request):
    _require_user(request)          # 인증 확인만 (데이터 로드 없음 → 즉시 반환)
    return _render(request, "portal_dashboard.html")


@router.get("/dashboard-data")
async def dashboard_data_api(request: Request):
    """대시보드 데이터를 JSON으로 반환 (AJAX 전용).

    1순위: portal_refresh.py 가 사전 계산한 요약 테이블 (< 1초)
    2순위: 실시간 Databricks 쿼리 fallback (30~60초)
    """
    user = _require_user(request)
    emp_code = user["emp_code"]

    # ── 1순위: 사전 계산 테이블 (T_DASH) — 팀리더 포함 모두 활용 ────────────
    # readonly_all(신규개발파트 등)은 T_DASH에 개인 행 없음 → 전사뷰인 관리자 emp_code로 대체 조회
    _dash_lookup = emp_code
    if _is_readonly_all(emp_code) and not access_control.is_admin_emp(emp_code):
        _dash_lookup = access_control.ADMIN_EMP_CODE
    try:
        import portal_refresh
        precomputed = portal_refresh.read_dashboard_from_table(_dash_lookup)
        if precomputed:
            return JSONResponse(content=precomputed)
    except Exception as _e:
        pass  # 테이블 미존재 / 행 없음 → fallback

    # ── 2순위: 실시간 쿼리 (T_DASH refresh 전 or 업데이트 전) ────────────
    data = portal_dashboard(emp_code)
    return JSONResponse(content=data)


@router.post("/admin/refresh-dashboard")
async def admin_refresh_dashboard(request: Request):
    """대시보드 요약 테이블 강제 재계산 (관리자 전용).
    Databricks Job 대신 수동으로 refresh 할 때 사용.
    """
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="관리자 권한이 필요합니다.")

    import asyncio
    import portal_refresh

    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, lambda: portal_refresh.run_refresh(force=True))
        # 대시보드/집계 관련 캐시만 선택적 무효화 (employee_whitelist·brands 는 유지)
        _cache_clear_pattern("dashboard:", "latest:", "billdate:", "profit_latest:",
                             "division_latest", "division_bill:", "brand_cm:")
        return JSONResponse(content=result)
    except Exception as e:
        import traceback
        return JSONResponse(
            status_code=500,
            content={"status": "error", "reason": str(e), "trace": traceback.format_exc()[-800:]}
        )


@router.get("/admin/diag-brand")
async def admin_diag_brand(request: Request, name: str = "", emp: str = ""):
    """[진단] 특정 브랜드가 사전계산 테이블에 실제로 존재하는지 확인.

    사용:
      /portal/admin/diag-brand?name=크레이지빙수＆오늘도김볶만 본사
      /portal/admin/diag-brand?name=크레이지빙수&emp=20230720

    확인 항목:
      1) T_BRAND_SUMMARY 에 exact 매칭되는가 → 매칭되면 fallback 원인은 다른 것
      2) 전각 ＆(U+FF06) vs 반각 &(U+0026) 정규화 후 매칭되는가
      3) 유사 브랜드명이 존재하는가 (LIKE 검색)
      4) 다른 테이블(T_BRAND_MONTHLY, T_BRAND_CUST, T_BRANDS)에도 존재하는가
      5) 입력 문자열과 저장된 문자열의 유니코드 코드포인트(HEX) 비교
    """
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="관리자 권한이 필요합니다.")

    if not name:
        return JSONResponse(
            {"error": "name 파라미터 필요. 예: /portal/admin/diag-brand?name=브랜드명"},
            status_code=400,
        )

    import main
    from portal_refresh import T_BRAND_SUMMARY, T_BRAND_MONTHLY, T_BRAND_CUST, T_BRANDS

    def _hex(s: str) -> str:
        return " ".join(f"U+{ord(c):04X}" for c in (s or ""))

    def _norm(s: str) -> str:
        # 전각 ＆(U+FF06) → 반각 &, ZWJ 제거, 공백 정리
        return (s or "").replace('＆', '&').replace('\u200d', '').strip()

    def _sample(rows: list, limit: int = 3) -> list:
        out = []
        for r in (rows or [])[:limit]:
            bn = str(r.get('brand_name') or '')
            out.append({
                "brand_code":       str(r.get('brand_code') or ''),
                "brand_name":       bn,
                "brand_name_hex":   _hex(bn),
                "exact_eq_input":   bn == name,
                "norm_eq_input":    _norm(bn) == _norm(name),
            })
        return out

    def _count_safe(sql: str) -> int:
        try:
            r = main._safe_query(sql, raw=True) or []
            return int((r[0] or {}).get('n', 0)) if r else 0
        except Exception:
            return -1

    input_norm = _norm(name)

    # 1) 전체 행수 (테이블 존재 확인)
    total_n = _count_safe(f"SELECT COUNT(*) AS n FROM {T_BRAND_SUMMARY}")

    # 2) 정확 매칭
    try:
        exact = main._safe_query(
            f"SELECT * FROM {T_BRAND_SUMMARY} WHERE brand_name = {_sql(name)}",
            raw=True,
        ) or []
    except Exception as e:
        exact = []
        exact_err = str(e)
    else:
        exact_err = None

    # 3) 정규화(전각→반각) 매칭
    try:
        normalized = main._safe_query(
            f"SELECT * FROM {T_BRAND_SUMMARY} "
            f"WHERE REPLACE(brand_name, '＆', '&') = {_sql(input_norm)}",
            raw=True,
        ) or []
    except Exception as e:
        normalized = []
        norm_err = str(e)
    else:
        norm_err = None

    # 4) LIKE 유사 검색 (앞 3~5글자)
    like_key = input_norm[:4] if len(input_norm) >= 4 else input_norm
    try:
        like_rows = main._safe_query(
            f"SELECT brand_code, brand_name FROM {T_BRAND_SUMMARY} "
            f"WHERE brand_name LIKE {_sql('%' + like_key + '%')} LIMIT 20",
            raw=True,
        ) or []
    except Exception as e:
        like_rows = []
        like_err = str(e)
    else:
        like_err = None

    # 5) 다른 테이블에도 존재하는지
    monthly_n = _count_safe(
        f"SELECT COUNT(*) AS n FROM {T_BRAND_MONTHLY} WHERE brand_name = {_sql(name)}")
    cust_n = _count_safe(
        f"SELECT COUNT(*) AS n FROM {T_BRAND_CUST} WHERE brand_name = {_sql(name)}")
    brands_n_exact = _count_safe(
        f"SELECT COUNT(*) AS n FROM {T_BRANDS} WHERE brand_name = {_sql(name)}")
    brands_n_emp = -1
    if emp:
        brands_n_emp = _count_safe(
            f"SELECT COUNT(*) AS n FROM {T_BRANDS} "
            f"WHERE brand_name = {_sql(name)} AND emp_code = {_sql(emp)}")

    # 6) 진단 결론
    if exact_err:
        diagnosis = f"❌ T_BRAND_SUMMARY 쿼리 자체가 예외 발생: {exact_err} → fallback 확정 원인"
    elif exact:
        diagnosis = ("✅ T_BRAND_SUMMARY 에 exact 매칭 존재. "
                     "그럼에도 fallback 이 걸린다면 원인은 (a) T_BRAND_CUST cust_rows empty (지금 코드는 fallback 안 시킴) "
                     "(b) 병렬 쿼리 중 예외 발생 → read_brand_report_from_table 이 None 반환.")
    elif normalized:
        diagnosis = ("⚠️ 정규화(전각＆→반각&) 후 매칭됨. "
                     "저장된 brand_name 이 입력과 문자 다름. refresh 스크립트에서 정규화하거나 "
                     "조회 시 REPLACE 적용 필요.")
    elif like_rows:
        diagnosis = (f"⚠️ 유사 브랜드 {len(like_rows)}건 발견. 저장된 실제 brand_name 을 확인해 "
                     "정확한 문자열로 조회하도록 매칭 로직 수정 필요.")
    elif total_n == 0:
        diagnosis = "❌ T_BRAND_SUMMARY 가 비어있음. refresh 실행 필요."
    elif total_n < 0:
        diagnosis = "❌ T_BRAND_SUMMARY 테이블 조회 실패. 테이블 미존재 또는 권한 문제."
    else:
        diagnosis = (f"❌ T_BRAND_SUMMARY({total_n}행) 에 이 브랜드가 아예 없음. "
                     "refresh 스크립트의 GROUP BY 조건에서 누락됨 (예: ZC본부명 필터/집계 기준).")

    return JSONResponse({
        "input": {
            "raw":                        name,
            "hex":                        _hex(name),
            "length":                     len(name),
            "normalized":                 input_norm,
            "normalized_hex":             _hex(input_norm),
            "contains_fullwidth_amp":     '＆' in name,
            "contains_halfwidth_amp":     '&' in name,
            "contains_zwj":               '\u200d' in name,
            "contains_trailing_space":    name != name.strip(),
        },
        "T_BRAND_SUMMARY": {
            "total_rows_in_table":        total_n,
            "exact_match_count":          len(exact),
            "exact_samples":              _sample(exact),
            "exact_query_error":          exact_err,
            "normalized_match_count":     len(normalized),
            "normalized_samples":         _sample(normalized),
            "normalized_query_error":     norm_err,
            "like_search_key":            like_key,
            "like_match_count":           len(like_rows),
            "like_samples":               _sample(like_rows, limit=20),
            "like_query_error":           like_err,
        },
        "other_tables_exact_match_count": {
            "T_BRAND_MONTHLY":            monthly_n,
            "T_BRAND_CUST":               cust_n,
            "T_BRANDS_all_emp":           brands_n_exact,
            "T_BRANDS_this_emp":          brands_n_emp,
        },
        "diagnosis": diagnosis,
    })


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str = "", fresh: str = ""):
    if fresh:
        response = _render(request, "portal_login.html", error=error)
        response.delete_cookie(_SESSION_COOKIE)
        return response
    if _current_user(request):
        return _redirect("/portal")
    return _render(request, "portal_login.html", error=error)


@router.post("/login")
async def login(request: Request):
    form = await _read_form(request)
    emp_code = form.get("emp_code", "").strip()
    password = form.get("password", "").strip()
    ip = request.client.host if request.client else ""
    ua = request.headers.get("user-agent", "")[:300]
    user = _portal_user(emp_code)
    if not user:
        # 실패 이유 판단 - 포털 로그인 게이트(등록·소속) > 베타게이트 > 화이트리스트 순
        gate_reason = ""
        try:
            if not _is_access_revoked(emp_code):
                _base = _portal_user_base(emp_code)
                if _base is not None and not _base.get("is_admin"):
                    gate_reason = _portal_login_block_reason(emp_code, _base.get("team", ""))
        except Exception:
            gate_reason = ""
        in_beta = emp_code in access_control.load_beta_testers()
        if gate_reason:
            reason = gate_reason
        elif in_beta and access_control.beta_gate_active():
            reason = "beta_not_allowed"
        else:
            reason = "not_in_sales_whitelist"
        portal_db.record_login(emp_code, "", "", ip, ua, False, reason)
        if gate_reason:
            return _redirect_msg("/portal/login", error=_PORTAL_LOGIN_BLOCK_MSG[gate_reason])
        if reason == "beta_not_allowed":
            return _redirect_msg("/portal/login", error=access_control.beta_denied_message("세일즈 액션 플랫폼"))
        return _redirect_msg("/portal/login", error="외식식재사업부 화이트리스트에 등록된 사번만 이용 가능합니다.")

    # ── 비밀번호 미설정 계정: 비밀번호 설정 페이지로 ──────────────────────
    if not portal_db.has_password(emp_code):
        portal_db.record_login(emp_code, user["name"], user["team"], ip, ua, True, "no_password_redirect")
        response = _redirect("/portal/set-password")
        response.set_cookie(_SESSION_COOKIE, _make_session(emp_code), max_age=600,
                            httponly=True, samesite="lax")
        return response

    # ── 비밀번호 검증 ──────────────────────────────────────────────────
    pw_result = portal_db.check_password(emp_code, password)
    if not pw_result["ok"]:
        portal_db.record_login(emp_code, user["name"], user["team"], ip, ua, False, "wrong_password")
        return _redirect_msg("/portal/login", error=pw_result["reason"])

    # ── 비밀번호 변경 요구 (관리자 초기화 후 첫 로그인) ───────────────────
    if pw_result.get("must_change"):
        portal_db.record_login(emp_code, user["name"], user["team"], ip, ua, True, "must_change_pw")
        response = _redirect("/portal/set-password?must_change=1")
        response.set_cookie(_SESSION_COOKIE, _make_session(emp_code), max_age=600,
                            httponly=True, samesite="lax")
        return response

    portal_db.record_login(user["emp_code"], user["name"], user["team"], ip, ua, True, "")
    response = _redirect("/portal")
    response.set_cookie(
        _SESSION_COOKIE,
        _make_session(user["emp_code"]),
        max_age=_SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=os.getenv("PORTAL_SESSION_HTTPS_ONLY", "false").lower() == "true",
    )
    # 첫 로그인 시 사이드바 펼침 강제 (JS에서 sb_fresh 감지 후 localStorage 초기화)
    response.set_cookie("sb_fresh", "1", max_age=10, samesite="lax")

    # ── 백그라운드 prefetch: 사용자가 대시보드 보는 동안 분포분석용 캐시를 미리 채움 ─────
    # 목적: 로그인 → 분포분석 클릭 시 `pick_s` 를 캐시 히트로 만들어 첫 접속 지연 제거
    def _prefetch_user_data(_emp: str):
        _lg = logging.getLogger("portal_prefetch")
        try:
            _t0 = time.time()
            # 1) 브랜드 목록 캐시 (분포분석의 pick_s 를 즉시 응답으로 만듦)
            brands = _brand_rows(_emp)
            _t1 = time.time()
            _lg.info(f"[prefetch] {_emp} brands={len(brands)} in {_t1-_t0:.2f}s")

            # 2) 대표 브랜드 1개의 사전계산 데이터도 미리 채워두면 첫 클릭이 즉시 반환
            first_brand = None
            for _b in brands:
                bn = str(_b.get("brand_name") or "")
                if bn and bn != "🧑\u200d🍳일반외식업장":  # 가상 브랜드 제외
                    first_brand = bn
                    break
            if first_brand:
                try:
                    from portal_refresh import read_brand_report_from_table
                    read_brand_report_from_table(_emp, first_brand, ym_mode="prev")
                    _t2 = time.time()
                    _lg.info(f"[prefetch] {_emp} brand={first_brand} in {_t2-_t1:.2f}s")
                except Exception as _pe:
                    _lg.warning(f"[prefetch] {_emp} brand prefetch 실패: {_pe}")
        except Exception as _e:
            _lg.warning(f"[prefetch] {_emp} 실패: {_e}")

    threading.Thread(
        target=_prefetch_user_data, args=(user["emp_code"],),
        daemon=True, name=f"prefetch-{user['emp_code']}",
    ).start()

    return response


@router.post("/logout")
async def logout(request: Request):
    response = _redirect("/portal/login")
    response.delete_cookie(_SESSION_COOKIE)
    return response


# ── 비밀번호 설정 (최초 로그인 / 관리자 초기화 후) ──────────────────────────

@router.get("/set-password", response_class=HTMLResponse)
async def set_password_page(request: Request, must_change: str = ""):
    user = _require_user(request)
    return _render(request, "portal_set_password.html", user=user, must_change=bool(must_change),
                   error=request.query_params.get("error", ""))

@router.post("/set-password", response_class=HTMLResponse)
async def set_password_post(request: Request):
    user = _require_user(request)
    form = await _read_form(request)
    pw1 = form.get("password", "").strip()
    pw2 = form.get("password2", "").strip()
    if len(pw1) < 6:
        return _render(request, "portal_set_password.html", user=user, must_change=False,
                       error="비밀번호는 6자 이상이어야 합니다.")
    if pw1 != pw2:
        return _render(request, "portal_set_password.html", user=user, must_change=False,
                       error="비밀번호가 일치하지 않습니다.")
    portal_db.set_password(user["emp_code"], pw1, must_change=False)
    return _redirect("/portal")


# ── 관리자 기능 ──────────────────────────────────────────────────────────────

def _require_admin(request: Request) -> dict:
    user = _require_user(request)
    if user["emp_code"] != access_control.ADMIN_EMP_CODE:
        raise HTTPException(status_code=403, detail="관리자 전용입니다.")
    return user

@router.get("/admin/users", response_class=HTMLResponse)
async def admin_users_page(request: Request):
    _require_admin(request)
    users = portal_db.list_login_users()
    # 현재 whitelist/beta_testers 기준으로 team·name 최신화 (로그인 로그의 구버전 값 보정)
    try:
        _wl = _employee_whitelist()
    except Exception:
        _wl = {}
    try:
        _bt = access_control.load_beta_testers()
    except Exception:
        _bt = {}
    # override JSON 직접 로드 (캐시 우회 — 관리자 설정값 즉시 반영)
    try:
        import main as _main_au
        _overrides: dict = _main_au._load_team_overrides()
    except Exception:
        _overrides = {}
    for u in users:
        code = u.get("emp_code", "")
        _wl_entry = _wl.get(code, {})
        _bt_entry = _bt.get(code, {})
        # 우선순위: 관리자 override JSON > whitelist(T_MAIN기반) > beta_testers > 로그 저장값
        current_team = (
            _overrides.get(code)
            or _wl_entry.get("team")
            or _bt_entry.get("team")
            or u.get("team")
            or ""
        )
        u["team"] = current_team
        # name 최신화: emp_name이 사번과 같거나 비어있으면 whitelist/beta에서 보정
        stored_name = u.get("emp_name") or ""
        if not stored_name or stored_name == code:
            u["emp_name"] = _wl_entry.get("name") or _bt_entry.get("name") or stored_name or code
    pw_status = portal_db.list_password_status([u["emp_code"] for u in users])
    login_logs = portal_db.list_login_logs(limit=100)
    # ── 조회범위(권한) 설정 현황 ────────────────────────────────────────
    _names: dict[str, str] = {}
    for _c, _v in _bt.items():
        _names[_c] = _v.get("name") or ""
    for _c, _v in _wl.items():
        _names[_c] = _v.get("name") or _names.get(_c, "")
    for u in users:
        _names[u.get("emp_code", "")] = u.get("emp_name") or _names.get(u.get("emp_code", ""), "")
        u["scope_label"] = _scope_label(u.get("emp_code", ""))
    scope_rows = [
        {"emp_code": c, "name": _names.get(c, ""), "scope": ov.get("scope"), "team": ov.get("team") or "",
         "note": ov.get("note") or "", "updated_by": ov.get("updated_by") or "", "updated_at": ov.get("updated_at") or ""}
        for c, ov in access_control.load_scope_overrides().items() if ov.get("scope") != "default"
    ]
    try:
        import main as _main_bl
        _blocked = [str(x).strip() for x in _main_bl._load_blacklist()]
        _team_options = list(_main_bl.TEAM_OPTIONS)
    except Exception:
        _blocked, _team_options = [], []
    blocked_rows = [{"emp_code": c, "name": _names.get(c, "")} for c in _blocked]
    _sms_meta = portal_db.get_setting_meta("sms_cookie")
    sms_cookie_info = {
        "has_cookie": bool(_get_sms_cookie()),
        "source": "db" if (_sms_meta and _sms_meta.get("value")) else ("env" if SMS_COOKIE else "none"),
        "masked_cookie": _mask_cookie(_get_sms_cookie()),
        "updated_by": (_sms_meta or {}).get("updated_by") or "",
        "updated_at": (_sms_meta or {}).get("updated_at") or "",
        "failures_24h": portal_db.count_dm_failures_since(24),
        "health": _get_sms_cookie_health(),
    }
    return _render(request, "portal_admin_users.html",
                   users=users, pw_status=pw_status, login_logs=login_logs,
                   sms_cookie_info=sms_cookie_info,
                   scope_rows=scope_rows, blocked_rows=blocked_rows, team_options=_team_options)

@router.post("/admin/reset-password")
async def admin_reset_password(request: Request):
    _require_admin(request)
    form = await _read_form(request)
    emp_code = form.get("emp_code", "").strip()
    if not emp_code:
        raise HTTPException(status_code=400, detail="emp_code 필요")
    temp_pw = portal_db.reset_password(emp_code)
    return JSONResponse({"ok": True, "temp_pw": temp_pw, "emp_code": emp_code})

@router.post("/admin/unlock-account")
async def admin_unlock_account(request: Request):
    _require_admin(request)
    form = await _read_form(request)
    emp_code = form.get("emp_code", "").strip()
    if not emp_code:
        raise HTTPException(status_code=400, detail="emp_code 필요")
    portal_db.unlock_account(emp_code)
    return JSONResponse({"ok": True, "emp_code": emp_code})


_SCOPE_LABELS = {"all": "본사 전체(조회 전용)", "team": "팀 전체", "self": "본인 담당만"}


def _scope_label(emp_code: str) -> str:
    """사용자의 현재 유효 조회범위를 사람이 읽을 수 있는 문구로 반환."""
    code = str(emp_code or "").strip()
    if code == access_control.ADMIN_EMP_CODE:
        return "관리자(전체)"
    if _is_access_revoked(code):
        return "접근 차단"
    ov = access_control.get_scope_override(code)
    if ov:
        label = _SCOPE_LABELS.get(ov.get("scope"), "")
        if ov.get("scope") == "team" and ov.get("team"):
            label += f" · {ov['team']}"
        return label + " (개별설정)"
    if _is_readonly_all(code):
        return "본사 전체(조회 전용)"
    if _is_team_leader(code):
        return f"팀 전체 · {_leader_team(code)}"
    return "본인 담당만"


def _revoke_all_access(emp: str) -> None:
    """퇴사 등: 블랙리스트 등록 + 화이트리스트/등록사용자/베타/소속 오버라이드/조회범위 설정 제거."""
    import main as _m
    with _m._users_lock:
        users_all = _m._load_users()
        drop = [uid for uid, info in users_all.items() if str(info.get("emp_code", "")).strip() == emp]
        if drop:
            for uid in drop:
                users_all.pop(uid, None)
            _m._save_users(users_all)
        wl = _m._load_whitelist()
        if emp in wl:
            wl.pop(emp, None)
            _m._save_whitelist(wl)
        bl = _m._load_blacklist()
        if emp not in bl:
            bl.append(emp)
            _m._save_blacklist(bl)
        bt = access_control.load_beta_testers()
        if emp in bt:
            bt.pop(emp)
            access_control._write_json(access_control.BETA_TESTERS_FILE, bt)
        raw_ov: dict = {}
        try:
            with open(_m._TEAM_OVERRIDE_FILE, "r", encoding="utf-8") as f:
                raw_ov = json.load(f)
        except Exception:
            raw_ov = {}
        if isinstance(raw_ov, dict) and emp in raw_ov:
            raw_ov.pop(emp, None)
            _m._save_team_overrides(raw_ov)
    access_control.set_scope_override(emp, "default", updated_by="revoke")


@router.post("/admin/scope")
async def admin_set_scope(request: Request):
    """조회범위 권한 설정 (관리자 전용).
    scope: all(본사 전체·조회 전용) | team(팀 전체) | self(본인 담당만) | default(개별설정 해제)
           | block(접근 권한 전부 회수) | unblock(차단 해제)"""
    import re as _re
    admin = _require_admin(request)
    form = await _read_form(request)
    emp = form.get("emp_code", "").strip()
    scope = form.get("scope", "").strip()
    team = form.get("team", "").strip()
    note = form.get("note", "").strip()[:100]
    if not _re.fullmatch(r"\d{6,10}", emp):
        return JSONResponse({"ok": False, "error": "올바른 사번(6~10자리 숫자)을 입력하세요."}, status_code=400)
    if emp == access_control.ADMIN_EMP_CODE:
        return JSONResponse({"ok": False, "error": "관리자 계정은 변경할 수 없습니다."}, status_code=400)
    import main as _m
    if scope in ("all", "team", "self", "default"):
        if scope == "team" and team not in _m.TEAM_OPTIONS:
            return JSONResponse({"ok": False, "error": "팀을 선택하세요."}, status_code=400)
        if not access_control.set_scope_override(emp, scope, team, admin["emp_code"], note):
            return JSONResponse({"ok": False, "error": "저장 확인에 실패했습니다. 다시 시도하세요."}, status_code=500)
    elif scope == "block":
        _revoke_all_access(emp)
    elif scope == "unblock":
        with _m._users_lock:
            bl = _m._load_blacklist()
            if emp in bl:
                bl.remove(emp)
                _m._save_blacklist(bl)
        if emp in set(_m._SEED_BLACKLIST):
            logger.warning("[scope] 코드 고정 차단 대상(%s) 해제 — 재시작 시 다시 차단됩니다.", emp)
    else:
        return JSONResponse({"ok": False, "error": "알 수 없는 조회범위입니다."}, status_code=400)
    _sync_team_leaders()
    try:
        _cache_clear_pattern("employee_whitelist")
    except Exception:
        pass
    logger.info("[scope] %s → %s (team=%s) by %s", emp, scope, team, admin["emp_code"])
    return JSONResponse({"ok": True, "emp_code": emp, "scope": scope, "label": _scope_label(emp)})


def _mask_cookie(cookie: str) -> str:
    """관리자 화면에 쿠키 전체를 노출하지 않도록 앞/뒤 일부만 보여준다."""
    if not cookie:
        return ""
    if len(cookie) <= 24:
        return cookie[:4] + "…" + cookie[-4:] if len(cookie) > 8 else "****"
    return f"{cookie[:16]}…({len(cookie)}자)…{cookie[-8:]}"


def _get_sms_cookie_health() -> dict:
    """sms_keepalive.py가 주기적으로 기록하는 최근 자동 점검 결과를 조회.
    아직 한 번도 점검되지 않았으면(서버 방금 재시작 등) 빈 dict를 반환."""
    try:
        raw = portal_db.get_setting("sms_cookie_health", "")
        if not raw:
            return {}
        return json.loads(raw)
    except Exception:
        return {}


@router.get("/admin/sms-cookie-status")
async def admin_sms_cookie_status(request: Request):
    """(관리자용) 현재 SMS 세션쿠키 상태 + 최근 24시간 DM 발송 실패 통계 조회."""
    _require_admin(request)
    meta = portal_db.get_setting_meta("sms_cookie")
    current = _get_sms_cookie()
    fail_stats = portal_db.count_dm_failures_since(24)
    return JSONResponse({
        "ok": True,
        "has_cookie": bool(current),
        "source": "db" if (meta and meta.get("value")) else ("env" if SMS_COOKIE else "none"),
        "masked_cookie": _mask_cookie(current),
        "updated_by": (meta or {}).get("updated_by") or "",
        "updated_at": (meta or {}).get("updated_at") or "",
        "failures_24h": fail_stats,
        "health": _get_sms_cookie_health(),
    })


@router.post("/admin/sms-cookie")
async def admin_update_sms_cookie(request: Request):
    """(관리자용) SMS 세션쿠키를 DB에 저장 — 배포/재시작 없이 즉시 반영된다."""
    user = _require_admin(request)
    form = await _read_form(request)
    cookie = (form.get("cookie") or "").strip()
    if not cookie:
        raise HTTPException(status_code=400, detail="쿠키 값이 비어있습니다.")
    portal_db.set_setting("sms_cookie", cookie, updated_by=user.get("emp_code", ""))
    test_result = _test_sms_cookie_validity(cookie)
    return JSONResponse({"ok": True, "test": test_result, "masked_cookie": _mask_cookie(cookie)})


@router.post("/admin/sms-cookie-test")
async def admin_test_sms_cookie(request: Request):
    """(관리자용) 현재 저장된(또는 폼으로 전달된) SMS 쿠키의 유효성만 테스트 — 실제 발송 없음."""
    _require_admin(request)
    form = await _read_form(request)
    cookie = (form.get("cookie") or "").strip() or _get_sms_cookie()
    result = _test_sms_cookie_validity(cookie)
    return JSONResponse({"ok": True, "test": result})


# ── 수신거부 고객 관리 (관리자) ────────────────────────────────────────────

@router.get("/admin/dm-optout", response_class=HTMLResponse)
async def admin_dm_optout_page(request: Request, q: str = ""):
    """(관리자용) 수신거부 고객 목록 조회/검색 화면."""
    _require_admin(request)
    rows = portal_db.list_dm_optout(active_only=True, q=q)
    return _render(request, "portal_admin_dm_optout.html", rows=rows, q=q)


@router.post("/admin/dm-optout/add")
async def admin_dm_optout_add(request: Request):
    """(관리자용) 수신거부 고객 수동 등록."""
    user = _require_admin(request)
    form = await _read_form(request)
    customer_code = (form.get("customer_code") or "").strip()
    phone = (form.get("phone") or "").strip()
    customer_name = (form.get("customer_name") or "").strip()
    if not customer_code and not phone:
        raise HTTPException(status_code=400, detail="고객코드 또는 전화번호 중 하나는 입력해야 합니다.")
    if not customer_name and customer_code:
        customer_name = _get_customer_name(customer_code)
    portal_db.add_dm_optout(customer_code=customer_code, customer_name=customer_name, phone=phone,
                             reason="admin", source="admin_manual", created_by=user.get("emp_code", ""))
    return JSONResponse({"ok": True})


@router.post("/admin/dm-optout/{optout_id}/remove")
async def admin_dm_optout_remove(request: Request, optout_id: int):
    """(관리자용) 수신거부 등록 해제 (soft delete)."""
    user = _require_admin(request)
    affected = portal_db.remove_dm_optout(optout_id, deactivated_by=user.get("emp_code", ""))
    if not affected:
        raise HTTPException(status_code=404, detail="대상을 찾을 수 없습니다.")
    return JSONResponse({"ok": True})


@router.get("/brand-report", response_class=HTMLResponse)
async def brand_report_page(
    request: Request,
    brand: str = "",
    threshold: float | None = None,
    sent: str = "",
):
    """DB 쿼리 없이 스켈레톤 HTML 즉시 반환. 브랜드 목록+데이터는 /brand-report-data AJAX로 로딩."""
    _require_user(request)
    response = _render(request, "portal_brand_report.html",
                   selected_brand=brand,
                   threshold=threshold or "", sent=sent)
    # 브라우저 캐시 방지 (배포 후 즉시 반영)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@router.get("/brand-report-data")
async def brand_report_data_api(
    request: Request,
    brand: str = "",
    threshold: float | None = None,
    customer_page: int = 1,
    target_page: int = 1,
    ym: str = "prev",  # "prev"=전월 / "current"=당월
):
    """brand-report 데이터 JSON 반환 (AJAX 전용)."""
    user = _require_user(request)
    emp_code = user["emp_code"]
    # readonly_all(신규개발파트 등)은 T_BRANDS/T_BRAND_SUMMARY에 개인 행 없음 → 관리자 코드로 대체
    _brand_emp = emp_code
    if _is_readonly_all(emp_code) and not access_control.is_admin_emp(emp_code):
        _brand_emp = access_control.ADMIN_EMP_CODE
    ym_mode = (ym or "prev").lower()
    if ym_mode not in ("prev", "current"):
        ym_mode = "prev"
    t0 = time.time()
    try:
        # ── 1단계: _pick_brand (브랜드 목록 조회) ───────────────────
        t1 = time.time()
        picked = _pick_brand(brand or None, _brand_emp)
        t2 = time.time()
        logger.info(f"[brand-data] {emp_code} _pick_brand={t2-t1:.2f}s picked={picked.get('brand_name') if picked else None} ym_mode={ym_mode}")

        if not picked:
            # T_BRANDS 없음 → live query fallback으로 브랜드 목록 시도
            logger.warning(f"[brand-data] {emp_code} no brand in T_BRANDS, trying live fallback")
            try:
                data = brand_report(brand or None, emp_code=emp_code,
                                    threshold_pct=threshold,
                                    customer_page=customer_page, target_page=target_page,
                                    ym_mode=ym_mode)
                t_fb = time.time()
                data["_timing"] = {"pick_s": round(t2-t1,2), "query_s": round(t_fb-t2,2),
                                   "total_s": round(t_fb-t0,2), "source": "live_no_cache"}
                return JSONResponse(content=_json_safe(data))
            except Exception as _fe:
                logger.error(f"[brand-data] {emp_code} live fallback failed: {_fe}")
                return JSONResponse(content={"error": f"브랜드 데이터 없음 (refresh 필요). {_fe}"}, status_code=404)

        # ── 2단계: 사전계산 테이블 조회 ──────────────────────────────
        t3 = time.time()
        from portal_refresh import read_brand_report_from_table
        cached = read_brand_report_from_table(
            emp_code,
            str(picked.get("brand_name") or ""),
            threshold_pct=threshold,
            customer_page=customer_page, target_page=target_page,
            ym_mode=ym_mode,
        )
        t4 = time.time()
        logger.info(f"[brand-data] {emp_code} precomputed={t4-t3:.2f}s hit={'YES' if cached else 'NO(fallback)'}")

        if cached is not None:
            cached["_timing"] = {"pick_s": round(t2-t1,2), "query_s": round(t4-t3,2), "total_s": round(t4-t0,2)}
            return JSONResponse(content=_json_safe(cached))

        # ── 3단계: fallback 실시간 쿼리 ──────────────────────────────
        logger.warning(f"[brand-data] {emp_code} fallback to live query brand={picked.get('brand_name')} ym_mode={ym_mode}")
        data = brand_report(
            str(picked.get("brand_name") or ""), emp_code=_brand_emp,
            threshold_pct=threshold,
            customer_page=customer_page, target_page=target_page,
            ym_mode=ym_mode,
        )
        t5 = time.time()
        logger.info(f"[brand-data] {emp_code} fallback_live={t5-t4:.2f}s total={t5-t0:.2f}s")
        data["_timing"] = {"pick_s": round(t2-t1,2), "query_s": round(t5-t3,2), "total_s": round(t5-t0,2), "source": "fallback"}
        return JSONResponse(content=_json_safe(data))
    except Exception as _e:
        logger.error(f"[brand-report-data] {emp_code} error={_e} elapsed={time.time()-t0:.2f}s", exc_info=True)
        return JSONResponse(content={"error": str(_e)}, status_code=500)


@router.get("/brand-report/demographics-data")
async def brand_report_demographics_api(
    request: Request,
    brand: str = "",
    ym: str = "prev",
):
    """분포분석 화면 하단 3분할 막대그래프(나이대별/지역별/매출액별 범용상품 비중) 데이터.
    사전계산 캐시를 쓰지 않는 경량 실시간 집계 (AJAX 전용)."""
    user = _require_user(request)
    emp_code = user["emp_code"]
    _brand_emp = emp_code
    if _is_readonly_all(emp_code) and not access_control.is_admin_emp(emp_code):
        _brand_emp = access_control.ADMIN_EMP_CODE
    ym_mode = (ym or "prev").lower()
    if ym_mode not in ("prev", "current"):
        ym_mode = "prev"
    try:
        data = brand_demographics(brand or None, emp_code=_brand_emp, ym_mode=ym_mode)
        return JSONResponse(content=_json_safe(data))
    except Exception as _e:
        logger.error(f"[brand-demographics] {emp_code} error={_e}", exc_info=True)
        return JSONResponse(content={"error": str(_e)}, status_code=500)


@router.get("/admin", response_class=HTMLResponse)
async def portal_admin_page(request: Request):
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="관리자 권한이 필요합니다.")
    thresholds: dict[str, float] = {}
    for key, value in request.query_params.multi_items():
        if key.startswith("threshold__"):
            try:
                thresholds[key.replace("threshold__", "", 1)] = float(value)
            except (TypeError, ValueError):
                continue
    data = portal_admin_overview(thresholds)
    return _render(request, "portal_admin.html", data=data)


@router.get("/target-detail")
async def target_detail(request: Request, brand: str = "", customer_code: str = "", adoption_min: float | None = None):
    user = _require_user(request)
    report = brand_report(brand or None, emp_code=user["emp_code"])
    if not report.get("brand"):
        raise HTTPException(status_code=404, detail="brand_not_found")
    code = str(customer_code or "").strip()
    customer = next((c for c in report.get("customers", []) if str(c.get("customer_code") or "") == code), None)
    if not customer:
        raise HTTPException(status_code=404, detail="customer_not_found")
    bname = str((report.get("brand") or {}).get("brand_name") or brand)
    _adoption_min = _clamp_adoption_rate_min(adoption_min)
    products = _recommend_products(bname, code, report.get("period_months") or [], user["emp_code"],
                                    target_total_sales_m=float(customer.get("sales_m") or 0),
                                    adoption_rate_min=_adoption_min)

    # plant_code: 사전계산 테이블 우선, fallback 실시간
    plant_code = str(customer.get("plant_code") or "")
    if not plant_code:
        import main
        prev_ym = report.get("prev_ym") or ""
        _prows = _q(f"""
            SELECT MAX(`플랜트`) AS plant_code
            FROM {main.T_MAIN}
            WHERE `거래처` = {_sql(code)} AND `년월` = {_sql(prev_ym)} LIMIT 1
        """) if prev_ym else []
        plant_code = str((_prows[0] or {}).get("plant_code") or "") if _prows else ""

    return JSONResponse(_json_safe({
        "customer_code": code,
        "customer_name": customer.get("customer_name") or "",
        "plant_code": plant_code,
        "brand_avg": float(report.get("brand_avg") or 0),
        "products": products,
        "product_names": ", ".join(str(p.get("product_name") or p.get("product_code") or "") for p in products),
        "dm_message": _dm_message(bname, customer, float(report.get("brand_avg") or 0), products),
        "optout_link": _optout_link(code),
        "adoption_rate_min": _adoption_min,
    }))


def _enrich_action_targets(report: dict, brand_name: str, adoption_rate_min: float = ADOPTION_RATE_MIN) -> None:
    """ACTION TARGETS 통합 화면 전용 보강: report['customers'] 각 항목(딕셔너리, 리스트 슬라이싱으로
    customer_page 등과 참조 공유됨)에 in-place 로 필드를 추가한다.
    - generic_gp_pct       : 가맹점별 범용상품 GP%(선택월 기준)
    - reco_count           : 추천대상품목 개수(타매장 사용률 adoption_rate_min% 이상인 상품만 집계,
                             _recommend_products() 와 동일한 후보군 기준)
    - opportunity_sales_m  : 가맹점별 기회매출액 합계(백만원, 소수점 2자리) — 추천 후보 상품별
                             (사용강도 × 이 가맹점 매출규모 × 평균단가) 를 모두 합산한 값.
      (가맹점 수만큼 무거운 정렬 쿼리를 반복하지 않기 위해, 상품별 집계를 1회만 계산한 뒤
       가맹점별로는 이미 계산된 owned_map 차집합에 대해서만 가볍게 합산한다)
    - phone                 : 고객마스터(T_CUSTOMER_MASTER) 이동전화번호/전화번호 — DM 발송 확인
                             팝업의 수신번호 기본값. 가맹점별로 매번 조회하지 않고 화면에 표시되는
                             전체 가맹점코드에 대해 1회 배치 조회한다(팝업 오픈 시 실시간 조회가
                             느리거나 응답이 없는 문제를 피하기 위함).
    - report['opportunity_effect_m'] : 브랜드 내 **전체 가맹점**(제안 대상 여부 무관) opportunity_sales_m 합계
                             (백만원, 정수) — 기회매출액은 범용 구성비가 평균 이상인 가맹점에도 존재하므로
                             전체 가맹점 기준으로 집계(영업사원 목표 산정 기준과 동일).
    - report['opportunity_effect_target_m'] : 그중 제안 대상(is_target=True) 가맹점 합계(참고용).

    adoption_rate_min: 타매장 사용률(%) 하한선. 가맹점 구성이 다양해 SKU 단위로는 기본값(30%)을
    넘는 상품이 전혀 없는 브랜드가 있어, 화면의 "채택률 기준 낮추기" 버튼으로 호출 시마다
    낮춰서 재계산할 수 있도록 매개변수화했다."""
    customers = report.get("customers") or []
    if not customers:
        report["opportunity_effect_m"] = 0
        report["opportunity_effect_target_m"] = 0
        return
    # 수신동의 현황(마케팅·광고 둘 다 Y) — DM 버튼 활성화 기준. 조회 실패/미적재 시 모두 비동의 처리(fail closed).
    try:
        _consent_map, _consent_meta = portal_consent.get_consent()
    except Exception:
        _consent_map, _consent_meta = {}, {"available": False}
    report["consent_available"] = bool(_consent_meta.get("available"))

    def _apply_consent(c: dict) -> None:
        ent = _consent_map.get(portal_consent.norm_code(c.get("customer_code")))
        c["dm_consent"] = bool(ent and ent.get("consented"))
        # 동의를 받은 수신번호가 있으면 DM 기본 수신번호로 우선 사용
        if c["dm_consent"] and ent.get("phone"):
            c["phone"] = ent["phone"]

    selected_ym = report.get("selected_ym") or ""
    months = report.get("period_months") or []
    if not selected_ym or not months:
        for c in customers:
            c["generic_gp_pct"] = 0
            c["reco_count"] = 0
            c["opportunity_sales_m"] = 0.0
            c["phone"] = ""
            c["is_optout"] = False
            _apply_consent(c)
        report["opportunity_effect_m"] = 0
        report["opportunity_effect_target_m"] = 0
        return
    import main
    bcode = str((report.get("brand") or {}).get("brand_code") or "")
    _is_generic = (bcode == "일반외식")
    _brand_where = (
        "(`ZC본부` IS NULL OR LEFT(TRIM(LEADING '0' FROM TRIM(CAST(`ZC본부` AS STRING))), 1) <> '8')"
        if _is_generic else f"`ZC본부명` = {_sql(brand_name)}"
    )
    _div_where = " AND `사업부명` = '외식식재사업부'" if _is_generic else ""

    # ① 가맹점별 범용상품 GP% (선택월 기준)
    try:
        gp_rows = _q(f"""
            SELECT `거래처` AS customer_code,
                   SUM(CASE WHEN `자재그룹명` IS NOT NULL AND COALESCE(`자재그룹명`, '') <> 'FC전용상품' THEN `매출액` ELSE 0 END) AS generic_sales,
                   SUM(CASE WHEN `자재그룹명` IS NOT NULL AND COALESCE(`자재그룹명`, '') <> 'FC전용상품' THEN COALESCE(`매출원가`, 0) ELSE 0 END) AS generic_cost
            FROM {main.T_MAIN}
            WHERE {_brand_where}
              AND `년월` = {_sql(selected_ym)}{_div_where}
            GROUP BY `거래처`
        """) or []
    except Exception:
        gp_rows = []
    gp_map: dict = {}
    for r in gp_rows:
        gs = float(r.get("generic_sales") or 0)
        gc = float(r.get("generic_cost") or 0)
        gp_map[str(r.get("customer_code") or "")] = round((gs - gc) / gs * 100, 1) if gs > 0 else 0

    # ② 가맹점별 보유 상품 (추천 후보 제외 기준)
    try:
        owned_rows = _q(f"""
            SELECT DISTINCT `거래처` AS customer_code, `자재` AS product_code
            FROM {main.T_MAIN}
            WHERE {_brand_where}
              AND `년월` IN ({_in_months(months)})
              AND `자재그룹명` IS NOT NULL
              AND COALESCE(`자재그룹명`, '') <> 'FC전용상품'{_div_where}
        """) or []
    except Exception:
        owned_rows = []
    owned_map: dict = {}
    for r in owned_rows:
        owned_map.setdefault(str(r.get("customer_code") or ""), set()).add(str(r.get("product_code") or ""))

    # ③ 브랜드 전체 가맹점 수 (사용률 분모)
    try:
        total_fr_rows = _q(f"""
            SELECT COUNT(DISTINCT `거래처`) AS total
            FROM {main.T_MAIN}
            WHERE {_brand_where}
              AND `년월` IN ({_in_months(months)}){_div_where}
        """) or []
        total_franchises = int((total_fr_rows[0] or {}).get("total") or 0) if total_fr_rows else 0
    except Exception:
        total_franchises = 0

    # ④ 상품별 집계 (채택 가맹점 수 / 사용강도 / 평균단가) — 가맹점 전체에 대해 1회만 계산
    try:
        product_agg_rows = _q(f"""
            WITH customer_totals AS (
                SELECT `거래처` AS customer_code, SUM(`매출액`) AS cust_total_sales
                FROM {main.T_MAIN}
                WHERE {_brand_where}
                  AND `년월` IN ({_in_months(months)}){_div_where}
                GROUP BY `거래처`
            ),
            product_customer AS (
                SELECT `자재` AS product_code, `거래처` AS customer_code,
                       SUM(`매출액`) AS cust_sales,
                       SUM(COALESCE(`매출수량`, 0)) AS cust_qty
                FROM {main.T_MAIN}
                WHERE {_brand_where}
                  AND `년월` IN ({_in_months(months)})
                  AND `자재그룹명` IS NOT NULL
                  AND COALESCE(`자재그룹명`, '') <> 'FC전용상품'{_div_where}
                GROUP BY `자재`, `거래처`
            )
            SELECT pc.product_code,
                   COUNT(DISTINCT pc.customer_code) AS adopter_count,
                   SUM(pc.cust_sales) AS sales,
                   SUM(pc.cust_qty) AS total_qty,
                   AVG(CASE WHEN ct.cust_total_sales > 0 THEN pc.cust_qty / ct.cust_total_sales ELSE NULL END) AS qty_intensity
            FROM product_customer pc
            JOIN customer_totals ct ON pc.customer_code = ct.customer_code
            GROUP BY pc.product_code
            HAVING SUM(pc.cust_sales) > 0
        """) or []
    except Exception:
        product_agg_rows = []

    # 타매장 사용률(%) >= adoption_rate_min 인 상품만 추천 후보 유니버스에 포함
    per_product_factor: dict = {}   # product_code -> qty_intensity * avg_unit_sales_raw
    universe_set: set = set()
    for r in product_agg_rows:
        pcode = str(r.get("product_code") or "")
        adopter_count = int(r.get("adopter_count") or 0)
        adoption_rate = round(adopter_count / total_franchises * 100, 1) if total_franchises > 0 else 0.0
        if total_franchises > 0 and adoption_rate < adoption_rate_min:
            continue
        sales = float(r.get("sales") or 0)
        total_qty = float(r.get("total_qty") or 0)
        qty_intensity = float(r.get("qty_intensity") or 0)
        avg_unit_sales_raw = (sales / total_qty) if total_qty > 0 else 0.0
        universe_set.add(pcode)
        per_product_factor[pcode] = qty_intensity * avg_unit_sales_raw
    total_all_factor = sum(per_product_factor.values())

    # ⑤ 고객마스터 수신번호(이동전화번호>전화번호) 배치 조회 — 팝업 열 때마다 조회하지 않고
    #    화면에 표시되는 가맹점코드 전체에 대해 1회만 조회해 둔다 (개별 실시간 조회가 느리거나
    #    응답 없는 문제를 피하기 위함).
    #    주의: T_MAIN.거래처는 10자리 0-패딩(예: '0000273645')이지만
    #    T_CUSTOMER_MASTER.고객코드는 앞자리 0이 없는 6~10자리(예: '273645')로 저장되어 있어
    #    양쪽 모두 앞자리 0을 제거한 키로 매칭해야 한다(그대로 대조하면 상시 결과 없음).
    phone_map: dict = {}   # stripped_code(앞자리 0 제거) -> phone
    stripped_codes = sorted({
        str(c.get("customer_code") or "").lstrip("0")
        for c in customers if str(c.get("customer_code") or "").lstrip("0")
    })
    if stripped_codes:
        try:
            codes_in = ", ".join(_sql(code) for code in stripped_codes)
            phone_rows = _q(f"""
                WITH ranked AS (
                    SELECT TRIM(LEADING '0' FROM `고객코드`) AS stripped_code,
                           `이동전화번호` AS mobile,
                           `전화번호` AS phone,
                           ROW_NUMBER() OVER (
                               PARTITION BY TRIM(LEADING '0' FROM `고객코드`)
                               ORDER BY CASE WHEN COALESCE(`LOEVM`, '') = '' THEN 0 ELSE 1 END,
                                        `집계수행일자` DESC,
                                        `update_date` DESC
                           ) AS rn
                    FROM {main.T_CUSTOMER_MASTER}
                    WHERE TRIM(LEADING '0' FROM `고객코드`) IN ({codes_in})
                )
                SELECT stripped_code, mobile, phone FROM ranked WHERE rn = 1
            """) or []
        except Exception:
            phone_rows = []
        for r in phone_rows:
            mobile = main._clean_customer_master_value(r.get("mobile"))
            phone = main._clean_customer_master_value(r.get("phone"))
            phone_map[str(r.get("stripped_code") or "")] = mobile or phone or ""

    opportunity_effect_raw = 0.0
    opportunity_effect_target_raw = 0.0
    for c in customers:
        code = str(c.get("customer_code") or "")
        c["generic_gp_pct"] = gp_map.get(code, 0)
        owned = owned_map.get(code, set())
        # 추천대상품목 개수: (타매장 사용률 기준치 이상 상품 유니버스) - (가맹점 보유 상품)
        c["reco_count"] = len(universe_set - owned)
        # 기회매출액 합계: target_total_sales_raw × Σ(qty_intensity × avg_unit_sales_raw) (보유 상품 제외)
        owned_factor = sum(per_product_factor.get(pc, 0.0) for pc in owned if pc in per_product_factor)
        target_total_sales_raw = float(c.get("sales_m") or 0) * 10_000.0
        total_expected_raw = target_total_sales_raw * max(0.0, total_all_factor - owned_factor)
        c["opportunity_sales_m"] = _money_m2(total_expected_raw)
        c["phone"] = phone_map.get(code.lstrip("0"), "")
        _apply_consent(c)
        try:
            c["is_optout"] = portal_db.is_customer_optout(code, c["phone"])
        except Exception:
            c["is_optout"] = False
        # 기회매출액은 제안 대상이 아닌(범용 구성비 평균 이상) 가맹점에도 존재하므로 브랜드 합계는
        # 전체 가맹점 기준으로 집계한다. 제안 대상 합계는 참고값으로 별도 보관.
        opportunity_effect_raw += total_expected_raw
        if c.get("is_target"):
            opportunity_effect_target_raw += total_expected_raw
    report["opportunity_effect_m"] = _money_m(opportunity_effect_raw)
    report["opportunity_effect_target_m"] = _money_m(opportunity_effect_target_raw)


def _liquor_only_customer_codes(ym: str) -> set[str]:
    """해당 월 T_MAIN 에서 `지점명`에 '주류'가 들어간 지점(예: 외식1팀_주류(시화), (FC)영남지점_주류(일죽))
    으로만 거래한 거래처 코드 집합. 주류 거래처는 일반 지점 거래와 겹치지 않고 전부 FC전용상품으로만
    집계되어 범용비중 0% → 항상 '제안 대상'으로 잡히는 문제가 있어 액션 실행 목록에서 제외한다.
    (조회 실패 시 빈 집합 → 기존 동작 유지). 30분 캐시."""
    if not ym:
        return set()
    key = f"liquor_only_codes:{ym}"
    cached = _cache_get(key)
    if cached is not None:
        return cached
    import main
    try:
        rows = _q(f"""
            SELECT `거래처` AS customer_code
            FROM {main.T_MAIN}
            WHERE `년월` = {_sql(ym)}
              AND `거래처` IN (
                  SELECT DISTINCT `거래처` FROM {main.T_MAIN}
                  WHERE `년월` = {_sql(ym)} AND COALESCE(`지점명`, '') LIKE '%주류%'
              )
            GROUP BY `거래처`
            HAVING SUM(CASE WHEN COALESCE(`지점명`, '') LIKE '%주류%' THEN 0 ELSE 1 END) = 0
        """) or []
    except Exception:
        logger.exception("[brand-report/action] 주류 거래처 조회 실패 — 제외 없이 진행 (ym=%s)", ym)
        return set()
    return _cache_set(key, {str(r.get("customer_code") or "") for r in rows if r.get("customer_code")})


def _drop_liquor_customers(report: dict) -> int:
    """액션 실행(ACTION TARGETS) 가맹점 목록에서 주류 지점 거래처를 제거하고, 이에 의존하는 합계를
    다시 계산한다. 제거한 거래처 수를 반환. (VOC #12 '주류코드 제외 요청')"""
    customers = report.get("customers") or []
    ym = str(report.get("selected_ym") or report.get("prev_ym") or "")
    if not customers or not ym:
        return 0
    liquor = _liquor_only_customer_codes(ym)
    if not liquor:
        return 0
    kept = [c for c in customers if str(c.get("customer_code") or "") not in liquor]
    dropped = [c for c in customers if str(c.get("customer_code") or "") in liquor]
    if not dropped:
        return 0
    report["customers"] = kept
    report["targets"] = [c for c in kept if c.get("is_target")]
    report["target_count"] = len(report["targets"])
    # 제안 가능 매출/기대 이익은 제안 대상 가맹점 합계에서 파생 → 제외 후 값으로 재계산
    prop = sum(float(c.get("proposal_possible_sales_m") or 0) for c in report["targets"])
    report["proposal_possible_sales_m"] = int(round(prop))
    gp = float(report.get("generic_gp_rate") or 0)
    report["expected_profit_increase_m"] = int(round(report["proposal_possible_sales_m"] * gp / 100.0))
    if report.get("brand_total_sales_m") is not None:
        report["brand_total_sales_m"] = max(
            0, int(round(float(report["brand_total_sales_m"] or 0) - sum(float(c.get("sales_m") or 0) for c in dropped))))
    return len(dropped)

@router.get("/brand-report/action", response_class=HTMLResponse)
async def brand_report_action_page(
    request: Request,
    brand: str = "",
    threshold: float | None = None,
    customer_page: int = 1,
    target_page: int = 1,
    adoption_min: float | None = None,
):
    user = _require_user(request)
    emp_code = user["emp_code"]
    # readonly_all(신규개발파트, 외식식재사업부 관리직 등)은 T_BRANDS에 개인 행 없음 → 관리자 코드로 대체
    _action_emp = emp_code
    if _is_readonly_all(emp_code) and not access_control.is_admin_emp(emp_code):
        _action_emp = access_control.ADMIN_EMP_CODE
    report = brand_report(brand or None, emp_code=_action_emp,
                          threshold_pct=threshold, customer_page=customer_page, target_page=target_page)
    # 주류 지점 거래처는 액션 실행 대상에서 제외 (enrich 이전에 제거해 불필요한 조회도 줄인다)
    try:
        _drop_liquor_customers(report)
    except Exception:
        logger.exception("[brand-report/action] 주류 거래처 제외 처리 실패 — 원본 목록으로 진행")
    # 타매장 사용률(채택률) 기준: 가맹점 구성이 다양한 브랜드는 SKU 단위로 기본값(30%)을 넘는
    # 상품이 전혀 없어 추천/기회매출액이 항상 0이 될 수 있다. 화면의 "채택률 기준 낮추기" 버튼으로
    # 30→20→10→0% 단계적으로 낮춰 재계산할 수 있게 한다.
    _adoption_min = _clamp_adoption_rate_min(adoption_min)
    report["adoption_rate_min"] = _adoption_min
    report["adoption_rate_min_default"] = ADOPTION_RATE_MIN
    _steps_idx = ADOPTION_RATE_MIN_STEPS.index(_adoption_min)
    report["adoption_rate_min_next"] = ADOPTION_RATE_MIN_STEPS[min(_steps_idx + 1, len(ADOPTION_RATE_MIN_STEPS) - 1)]
    if report.get("brand"):
        try:
            _enrich_action_targets(report, str((report.get("brand") or {}).get("brand_name") or brand),
                                    adoption_rate_min=_adoption_min)
        except Exception as _enrich_err:
            logger.warning(f"[brand-report/action] 가맹점 GP/추천품목 보강 실패: {_enrich_err}")
    return _render(request, "portal_brand_report_action.html", report=report)


# ═══════════════════════════════════════════════════════════════════════
# KPI 운영 (범용상품 제안 솔루션, 2026-10~12월 3개월 한시 운영)
# ═══════════════════════════════════════════════════════════════════════
# 공식 시행일(2026-10-12, 월요일)을 KPI 1주차 시작으로 삼는다. 사전활동 기간
# (10/7~10/11, 공식 시행 전 예비 활동)은 불이익 없이 1주차 실적에 합산한다.
_KPI_PRELAUNCH_START = date(2026, 10, 7)
_KPI_LAUNCH_DATE      = date(2026, 10, 12)   # 1주차 시작 (월요일)
_KPI_OP_END           = date(2026, 12, 31)   # 운영 종료일
_KPI_WEEKLY_TARGET    = 3                    # 활동(DM발송+판가설정) 주당 목표 건수
_KPI_MONTHLY_GENERIC_TARGET_M = 1            # 범용상품 추가매출 월 목표(백만원)
_KPI_MONTHS = ("10", "11", "12")             # 운영 대상 월 (2026년)


def _kpi_week_index(d: date) -> int:
    """주어진 날짜가 속한 KPI 주차(1부터). 운영 시작 전이면 0."""
    if d < _KPI_PRELAUNCH_START:
        return 0
    if d < _KPI_LAUNCH_DATE:
        return 1  # 사전활동 기간 → 1주차에 합산
    return ((d - _KPI_LAUNCH_DATE).days // 7) + 1


def _kpi_week_label(wi: int) -> str:
    if wi == 1:
        start, end = _KPI_PRELAUNCH_START, _KPI_LAUNCH_DATE + timedelta(days=6)
    else:
        start = _KPI_LAUNCH_DATE + timedelta(days=(wi - 1) * 7)
        end = start + timedelta(days=6)
    end = min(end, _KPI_OP_END)
    return f"{wi}주차 ({start.strftime('%m/%d')}~{end.strftime('%m/%d')})"


def _kpi_activity_summary(logs: list[dict], as_of: date) -> dict:
    """logs: portal_db.list_dm_logs_in_range() 결과(활동 1건=1row). 주차별 달성률 평균으로 전체 활동 달성률 산출."""
    as_of = min(max(as_of, _KPI_PRELAUNCH_START), _KPI_OP_END)
    cur_week = max(_kpi_week_index(as_of), 1)
    weekly_counts: dict[int, int] = {}
    for r in logs:
        try:
            d = datetime.strptime(str(r.get("created_at") or "")[:10], "%Y-%m-%d").date()
        except Exception:
            continue
        wi = _kpi_week_index(d)
        if wi <= 0:
            continue
        weekly_counts[wi] = weekly_counts.get(wi, 0) + 1
    weeks, rates = [], []
    for wi in range(1, cur_week + 1):
        cnt = weekly_counts.get(wi, 0)
        rate = min(100, round(cnt / _KPI_WEEKLY_TARGET * 100))
        weeks.append({"week": wi, "count": cnt, "target": _KPI_WEEKLY_TARGET, "rate": rate, "label": _kpi_week_label(wi)})
        rates.append(rate)
    overall = round(sum(rates) / len(rates)) if rates else 0
    return {"weeks": weeks, "rate": overall, "current_week": cur_week, "total_count": sum(weekly_counts.values())}


def _kpi_generic_by_month(rows: list[dict]) -> dict[str, float]:
    """월별 범용상품 추가매출(백만원) 합산.
    generic_sales_m10/11/12는 0.19처럼 1백만 미만 소숫점 값이 흔하므로
    int()로 자르면 전부 0이 되어 성과달성률이 항상 0%로 나온다 — float로 보존.
    """
    out = {"10": 0.0, "11": 0.0, "12": 0.0}
    for r in rows:
        out["10"] += float(r.get("generic_sales_m10") or 0)
        out["11"] += float(r.get("generic_sales_m11") or 0)
        out["12"] += float(r.get("generic_sales_m12") or 0)
    return out


def _kpi_performance_summary(generic_by_month: dict[str, float]) -> dict:
    target = _KPI_MONTHLY_GENERIC_TARGET_M
    months, best, achieved_any = [], 0.0, False
    for mm in _KPI_MONTHS:
        amt = round(generic_by_month.get(mm, 0.0), 2)
        ok = amt >= target
        achieved_any = achieved_any or ok
        best = max(best, amt)
        months.append({"month": mm, "amount_m": amt, "target_m": target, "achieved": ok})
    rate = 100 if achieved_any else (round(best / target * 100) if target else 0)
    return {"months": months, "rate": rate, "best_m": best, "target_m": target}


def _kpi_scope(user: dict) -> tuple[str | None, str | None]:
    """(emp_code 필터, team_like 필터) 반환 — 둘 다 None이면 사업부 전체."""
    emp_code = user["emp_code"]
    if user.get("is_admin") or _is_readonly_all(emp_code):
        return None, None
    if emp_code in _TEAM_LEADERS:
        return None, _TEAM_LEADERS[emp_code]
    return emp_code, None


@router.get("/brand-report/results", response_class=HTMLResponse)
async def brand_report_results_page(
    request: Request,
    brand_code: str = "",
    action_ym: str = "",
):
    """액션 실적 상세 페이지."""
    import traceback as _tb
    user = _require_user(request)
    try:
        from portal_refresh import read_action_results
        emp_code = user["emp_code"]
        is_admin_u = user.get("is_admin", False)
        # 스코프 단계: 관리자/readonly_all → 전체, 팀장 → 팀 전체, 일반 → 세시 본인만
        if is_admin_u or _is_readonly_all(emp_code):
            scope_where = "1=1"
        elif emp_code in _TEAM_LEADERS:
            scope_where = _team_scope_where(_TEAM_LEADERS[emp_code])
        else:
            scope_where = f"emp_code = '{emp_code}'"
        rows = read_action_results(emp_code, brand_code=brand_code, action_ym=action_ym,
                                   scope_where=scope_where)
    except Exception:
        rows = []
    try:
        brands = _brand_rows(user["emp_code"])
    except Exception:
        brands = []
    total_sales_raw = sum(r.get("sales_after_raw") or 0 for r in rows)
    total_gp_raw    = sum(r.get("gp_after_raw") or 0 for r in rows)
    total_sales     = round(total_sales_raw / 10000.0, 2)
    total_gp        = round(total_gp_raw / 10000.0, 2)
    summary = {
        "count":                 len(rows),
        "total_sales_after_m":   total_sales,
        "total_gp_after_m":      total_gp,
        "avg_gp_rate":           round(total_gp_raw / total_sales_raw * 100, 1) if total_sales_raw else 0,
        "dm_count":              sum(int(r.get("dm_count") or 0) for r in rows),
        "price_count":           sum(int(r.get("price_count") or 0) for r in rows),
        "sample_count":          sum(int(r.get("sample_count") or 0) for r in rows),
        "dm_product_qty":        sum(int(r.get("dm_product_qty") or 0) for r in rows),
    }
    try:
        dm_logs = portal_db.list_dm_logs(emp_code=user["emp_code"], brand_code=brand_code or None, action_ym=action_ym or None)
    except Exception:
        dm_logs = []

    # ── KPI 운영(2026-10~12월) 컨텍스트: 담당자 KPI(전원) + 관리자 KPI(팀장/관리자만) ──
    is_kpi_manager = user.get("is_admin", False) or _is_readonly_all(emp_code) or emp_code in _TEAM_LEADERS
    today_kst = datetime.now(_KST).date()
    try:
        self_logs = portal_db.list_dm_logs_in_range(
            _KPI_PRELAUNCH_START.isoformat(), today_kst.isoformat(), emp_code=emp_code)
        self_rows = [r for r in rows if str(r.get("emp_code") or "") == emp_code]
        self_kpi = {
            "activity": _kpi_activity_summary(self_logs, today_kst),
            "performance": _kpi_performance_summary(_kpi_generic_by_month(self_rows)),
            "total_count": sum(1 for r in self_rows),
            "total_sales_m": sum(r.get("sales_after_m") or 0 for r in self_rows),
            "total_gp_m": sum(r.get("gp_after_m") or 0 for r in self_rows),
        }
    except Exception as _kpi_err:
        logger.warning(f"[results page] self KPI 계산 실패: {_kpi_err}")
        self_kpi = None
    kpi_departments: list[str] = []
    kpi_employees: list[dict] = []
    if is_kpi_manager:
        try:
            wl = _employee_whitelist()
            _my_team = _TEAM_LEADERS.get(emp_code, "")  # 팀장이면 자신의 팀으로만 드롭다운 제한
            if _my_team:
                wl = {k: v for k, v in wl.items() if _my_team in (v.get("team") or "")}
            kpi_employees = sorted(
                ({"emp_code": k, "name": v.get("name") or k, "team": v.get("team") or ""} for k, v in wl.items()),
                key=lambda x: (x["team"], x["name"]),
            )
            kpi_departments = sorted({e["team"] for e in kpi_employees if e["team"]})
        except Exception:
            kpi_departments, kpi_employees = [], []
    try:
        return _render(request, "portal_brand_report_results.html",
                       rows=rows, brands=brands, summary=summary,
                       sel_brand_code=brand_code, sel_action_ym=action_ym,
                       dm_logs=dm_logs,
                       is_kpi_manager=is_kpi_manager, self_kpi=self_kpi,
                       kpi_departments=kpi_departments, kpi_employees=kpi_employees,
                       kpi_launch_date=_KPI_LAUNCH_DATE.isoformat(),
                       kpi_prelaunch_start=_KPI_PRELAUNCH_START.isoformat(),
                       kpi_op_end=_KPI_OP_END.isoformat())
    except Exception as e:
        logger.error(f"[results page] render error: {e}", exc_info=True)
        return HTMLResponse(f"<pre style='color:red'>렌더링 오류:\n{_tb.format_exc()}</pre>", status_code=500)


# ── 고객 수신동의 여부 (마케팅·광고 동의 현황) ─────────────────────────────
# 원천: h_hmfo_fsi.gd_rst_ing.fdg_mktg_ad_consent_status_d (매일 08:00 overwrite) — portal_consent.py 참고.
# 고객 → 담당 영업사원/팀 매핑은 매출이 아니라 고객마스터(사원번호·영업사원명·부서명) 기준 — portal_consent.get_owners().
_CONSENT_PER_PAGE = 50


def _consent_owner_map() -> tuple[dict[str, dict], bool]:
    """{정규화 고객코드: {customer_name, emp_code, emp_name, team}} 와 조회 성공 여부."""
    try:
        return portal_consent.get_owners()
    except Exception:
        logger.exception("[consent] 담당자 매핑 조회 오류")
        return {}, False


def _consent_scope(user: dict, dept: str, emp: str, owners: dict[str, dict]) -> dict:
    """본사/팀/영업사원 필터 범위 계산 (권한 밖 값은 무시). 고객의 팀·담당자는 고객마스터 기준.
    - all  : 관리자·조회전용(전체) → 본사 전체 / 팀 / 영업사원 선택 가능
    - team : 팀장 → 자기 팀 고정, 영업사원 선택 가능
    - self : 일반 영업사원 → 본인 담당 고객만
    pred(owner) 는 해당 고객을 볼 수 있는지 판정한다(담당자 미매핑 고객은 필터 없는 전체 조회에서만 노출)."""
    code = user["emp_code"]
    emp_teams: dict[str, set[str]] = {}
    emp_names: dict[str, str] = {}
    for o in owners.values():
        ec = o.get("emp_code") or ""
        if not ec:
            continue
        emp_teams.setdefault(ec, set()).add(o.get("team") or "")
        emp_names.setdefault(ec, o.get("emp_name") or ec)
    all_teams = sorted({t for ts in emp_teams.values() for t in ts if t})

    kw = ""
    if user.get("is_admin") or _is_readonly_all(code):
        level = "all"
        teams = all_teams
        pool = dict(emp_teams)
    elif code in _TEAM_LEADERS:
        level = "team"
        kw = _TEAM_LEADERS[code]
        teams = [t for t in all_teams if kw in t] or [kw]
        pool = {ec: ts for ec, ts in emp_teams.items() if any(kw in t for t in ts)}
    else:
        level = "self"
        own = sorted(emp_teams.get(code, set()) - {""})
        teams = own or ([user.get("team")] if user.get("team") else [])
        pool = {code: emp_teams.get(code, set())}
        emp_names.setdefault(code, user.get("name") or code)

    if level == "all":
        sel_team = dept if dept in teams else ""
    else:
        sel_team = teams[0] if len(teams) == 1 else ""
    sel_emp = code if level == "self" else (emp if emp in pool else "")

    def pred(o: dict) -> bool:
        ec = o.get("emp_code") or ""
        team = o.get("team") or ""
        if level == "self":
            return ec == code
        if level == "team":
            return bool(kw) and kw in team and (not sel_emp or ec == sel_emp)
        return (not sel_team or team == sel_team) and (not sel_emp or ec == sel_emp)

    return {
        "level": level, "teams": teams, "sel_team": sel_team, "sel_emp": sel_emp, "pred": pred,
        "emps": sorted(
            ({"code": ec, "name": emp_names.get(ec) or ec, "teams": "|".join(sorted(t for t in ts if t))}
             for ec, ts in pool.items()),
            key=lambda x: (x["teams"], x["name"]),
        ),
    }


@router.get("/consent", response_class=HTMLResponse)
def consent_page(request: Request, dept: str = "", emp: str = "", status: str = "", q: str = "", page: int = 1):
    """고객 수신동의 여부 조회 화면 (모든 로그인 사용자, 권한별 조회범위 적용)."""
    from urllib.parse import urlencode
    user = _require_user(request)
    cmap, meta = portal_consent.get_consent()
    owners, owners_ok = _consent_owner_map()
    scope = _consent_scope(user, dept.strip(), emp.strip(), owners)
    pred = scope["pred"]

    base_rows: list[dict] = []
    for key, ent in cmap.items():
        o = owners.get(key) or {}
        if not pred(o):
            continue
        base_rows.append({
            "customer_code": ent["customer_code"],
            "customer_name": o.get("customer_name") or "",
            "emp_code": o.get("emp_code") or "",
            "emp_name": o.get("emp_name") or "",
            "team": o.get("team") or "",
            "marketing": ent["marketing"], "ad": ent["ad"], "consented": ent["consented"],
            "phone_masked": portal_consent.mask_phone(ent["phone"]),
            "reg_at": ent["reg_at"][:16], "updated_at": ent["updated_at"][:16],
        })
    summary = {
        "total": len(base_rows),
        "both": sum(1 for r in base_rows if r["consented"]),
        "marketing_only": sum(1 for r in base_rows if r["marketing"] and not r["ad"]),
        "ad_only": sum(1 for r in base_rows if r["ad"] and not r["marketing"]),
        "none": sum(1 for r in base_rows if not r["marketing"] and not r["ad"]),
    }
    status = status if status in ("both", "partial", "none") else ""
    rows = base_rows
    if status == "both":
        rows = [r for r in rows if r["consented"]]
    elif status == "partial":
        rows = [r for r in rows if (r["marketing"] != r["ad"])]
    elif status == "none":
        rows = [r for r in rows if not r["marketing"] and not r["ad"]]
    q = q.strip()
    if q:
        ql = q.lower()
        rows = [r for r in rows if ql in (r["customer_code"] + " " + r["customer_name"] + " " + r["emp_name"]).lower()]
    rows.sort(key=lambda r: (r["team"] or "~", r["emp_name"] or "~", r["customer_name"] or "~", r["customer_code"]))
    page_rows, pg = _page_items(rows, page, _CONSENT_PER_PAGE)
    qs = urlencode({"dept": scope["sel_team"] if scope["level"] == "all" else "", "emp": scope["sel_emp"] if scope["level"] != "self" else "",
                    "status": status, "q": q})
    base_updated = max((e["updated_at"] for e in cmap.values()), default="")
    return _render(
        request, "portal_consent.html",
        rows=page_rows, pg=pg, summary=summary, scope=scope, status=status, q=q, qs=qs,
        meta=meta, owners_ok=owners_ok, base_updated=base_updated[:16],
    )


def _kpi_resolve_scope(user: dict, dept: str = "", emp: str = "") -> tuple[str | None, str | None]:
    """관리자/팀장이 dept·emp 드롭다운으로 좁힌 (emp_code, team_like) 조회 범위를 계산.
    - emp 지정 시: 해당 1인 (단, 자신의 권한 범위 밖이면 무시)
    - dept 지정 시: 해당 팀 전체 (단, 팀장은 자신의 팀 밖을 볼 수 없음)
    - 둘 다 없으면: 사용자의 기본 스코프(_kpi_scope) 적용
    """
    emp_code = user["emp_code"]
    is_mgr = user.get("is_admin", False) or _is_readonly_all(emp_code) or emp_code in _TEAM_LEADERS
    if not is_mgr:
        return emp_code, None  # 일반 사용자는 본인 스코프 고정
    base_team = _TEAM_LEADERS.get(emp_code, "")  # 팀장이면 자신의 팀, 아니면 빈값(전체 허용)
    if emp:
        return emp, None
    if dept:
        if base_team and base_team != dept:
            return None, base_team  # 팀장이 다른 팀을 요청하면 자기 팀으로 제한
        return None, dept
    return (None, base_team) if base_team else (None, None)


@router.get("/kpi-data")
async def kpi_data(
    request: Request,
    mode: str = "admin_table",   # admin_table | calendar | day_detail
    dept: str = "",
    emp: str = "",
    period: str = "all",         # all | 10 | 11 | 12
    ym: str = "",                # calendar: YYYYMM (기본: 이번달)
    day: str = "",               # day_detail: YYYYMMDD
):
    """KPI 대시보드용 JSON 데이터 (관리자 테이블 / 캘린더 / 특정일 활동 상세)."""
    user = _require_user(request)
    emp_code = user["emp_code"]
    today_kst = datetime.now(_KST).date()
    scope_emp, scope_team = _kpi_resolve_scope(user, dept=dept, emp=emp)

    if mode == "day_detail":
        try:
            d = datetime.strptime(day, "%Y%m%d").date()
        except Exception:
            return JSONResponse({"error": "day 파라미터 형식 오류 (YYYYMMDD)"}, status_code=400)
        logs = portal_db.list_dm_logs_in_range(d.isoformat(), d.isoformat(), emp_code=scope_emp, team_like=scope_team)
        items = [{
            "emp_code": r.get("emp_code"), "emp_name": r.get("emp_name"),
            "customer_name": r.get("customer_name"), "brand_name": r.get("brand_name"),
            "action_type": r.get("action_type"), "created_at": r.get("created_at"),
        } for r in logs]
        return JSONResponse({"date": day, "count": len(items), "items": items})

    if mode == "calendar":
        if ym and len(ym) == 6 and ym.isdigit():
            y, m = int(ym[:4]), int(ym[4:])
        else:
            y, m = today_kst.year, today_kst.month
        month_start = date(y, m, 1)
        next_month = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
        month_end = min(next_month - timedelta(days=1), today_kst)
        if month_start > today_kst:
            return JSONResponse({"ym": f"{y:04d}{m:02d}", "days": {}, "can_go_next": False})
        logs = portal_db.list_dm_logs_in_range(month_start.isoformat(), month_end.isoformat(),
                                               emp_code=scope_emp, team_like=scope_team)
        days: dict[str, int] = {}
        for r in logs:
            dkey = str(r.get("created_at") or "")[:10]
            if dkey:
                days[dkey] = days.get(dkey, 0) + 1
        can_go_next = next_month <= today_kst.replace(day=1) or (y, m) < (today_kst.year, today_kst.month)
        return JSONResponse({"ym": f"{y:04d}{m:02d}", "days": days, "can_go_next": can_go_next})

    # mode == "admin_table" (관리자/팀장 전용)
    is_mgr = user.get("is_admin", False) or _is_readonly_all(emp_code) or emp_code in _TEAM_LEADERS
    if not is_mgr:
        raise HTTPException(status_code=403, detail="관리자/팀장 권한이 필요합니다.")
    from portal_refresh import read_action_results
    if scope_emp:
        scope_where = f"emp_code = '{scope_emp}'"
    elif scope_team:
        scope_where = _team_scope_where(scope_team)
    else:
        scope_where = "1=1"
    try:
        rows = read_action_results(emp_code, scope_where=scope_where)
    except Exception:
        rows = []
    date_from = _KPI_PRELAUNCH_START
    date_to = today_kst
    if period in ("10", "11", "12"):
        y0 = 2026
        m0 = int(period)
        date_from = max(date(y0, m0, 1), _KPI_PRELAUNCH_START)
        date_to = min((date(y0, m0 + 1, 1) - timedelta(days=1)) if m0 < 12 else date(y0, 12, 31), today_kst)
    try:
        wl = _employee_whitelist()
    except Exception:
        wl = {}
    by_emp: dict[str, list[dict]] = {}
    for r in rows:
        by_emp.setdefault(str(r.get("emp_code") or ""), []).append(r)
    # ── 조회 대상 담당자 로스터 ──
    # by_emp(실적이 있는 사원)만으로는 실적 0인 하위 사원이 누락된다.
    # scope_emp: 해당 1인, scope_team: 본인(팀장) 팀 소속 전원, 둘 다 없으면(전체관리자) 전체 사원.
    # 실적 0이어도 모두 노출하여 활동 독려에 활용할 수 있도록 한다.
    if scope_emp:
        roster = {scope_emp: wl.get(scope_emp, {"name": scope_emp, "team": ""})}
    elif scope_team:
        # substring 포함 매칭 — kpi_departments 드롭다운 구성(_my_team in team) 및
        # _is_readonly_all()의 FULL_SCOPE_TEAMS 매칭과 동일한 관례를 따른다.
        roster = {k: v for k, v in wl.items()
                  if k != access_control.ADMIN_EMP_CODE and scope_team in (v.get("team") or "")}
    else:
        roster = {k: v for k, v in wl.items() if k != access_control.ADMIN_EMP_CODE}
    out_rows = []
    for ecode, info in roster.items():
        if not ecode:
            continue
        erows = by_emp.get(ecode, [])
        try:
            logs = portal_db.list_dm_logs_in_range(date_from.isoformat(), date_to.isoformat(), emp_code=ecode)
        except Exception:
            logs = []
        act = _kpi_activity_summary(logs, date_to)
        perf = _kpi_performance_summary(_kpi_generic_by_month(erows))
        _e_sales_raw = sum(r.get("sales_after_raw") or 0 for r in erows)
        _e_gp_raw    = sum(r.get("gp_after_raw") or 0 for r in erows)
        out_rows.append({
            "emp_code": ecode,
            "emp_name": info.get("name") or ecode,
            "team": info.get("team") or "",
            "total_count": len(erows),
            "total_sales_m": round(_e_sales_raw / 10000.0, 2),
            "total_gp_m": round(_e_gp_raw / 10000.0, 2),
            "activity_rate": act["rate"],
            "activity_count": act["total_count"],
            "performance_rate": perf["rate"],
            "performance_best_m": perf["best_m"],
        })
    out_rows.sort(key=lambda x: (x["team"], -x["performance_rate"]))

    # ── 전체 합계(원단위 합산) ── 행별 반올림된 total_sales_m을 다시 합산하면
    # 오차가 누적되므로, scope 내 전체 rows(원단위)를 직접 합산한다.
    _tot_sales_raw = sum(r.get("sales_after_raw") or 0 for r in rows)
    _tot_gp_raw    = sum(r.get("gp_after_raw") or 0 for r in rows)
    summary = {
        "emp_count":      len(out_rows),
        "total_count":    len(rows),
        "dm_count":       sum(int(r.get("dm_count") or 0) for r in rows),
        "price_count":    sum(int(r.get("price_count") or 0) for r in rows),
        "total_sales_m":  round(_tot_sales_raw / 10000.0, 2),
        "total_gp_m":     round(_tot_gp_raw / 10000.0, 2),
        "avg_gp_rate":    round(_tot_gp_raw / _tot_sales_raw * 100, 1) if _tot_sales_raw else 0,
        "sample_count":   sum(int(r.get("sample_count") or 0) for r in rows),
        "dm_product_qty": sum(int(r.get("dm_product_qty") or 0) for r in rows),
    }
    return JSONResponse({"period": period, "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
                         "rows": out_rows, "summary": summary})


@router.get("/action-results")
async def action_results(
    request: Request,
    brand_code: str = "",
    action_ym: str = "",
):
    """판가설정 액션 이후 실적 조회 (T_ACTION_RESULTS)."""
    user = _require_user(request)
    emp_code = user["emp_code"]
    is_admin_u = user.get("is_admin", False)
    if is_admin_u or _is_readonly_all(emp_code):
        scope_where = "1=1"
    elif emp_code in _TEAM_LEADERS:
        scope_where = _team_scope_where(_TEAM_LEADERS[emp_code])
    else:
        scope_where = f"emp_code = '{emp_code}'"
    try:
        from portal_refresh import read_action_results
        rows = read_action_results(emp_code, brand_code=brand_code, action_ym=action_ym,
                                   scope_where=scope_where)
    except Exception as e:
        rows = []
    total_sales_raw = sum(r.get("sales_after_raw") or 0 for r in rows)
    total_gp_raw    = sum(r.get("gp_after_raw") or 0 for r in rows)
    total_sales = round(total_sales_raw / 10000.0, 2)
    total_gp    = round(total_gp_raw / 10000.0, 2)
    return JSONResponse(_json_safe({
        "rows": rows,
        "summary": {
            "count":             len(rows),
            "total_sales_after_m":   total_sales,
            "total_gp_after_m":      total_gp,
            "avg_gp_rate":       round(total_gp_raw / total_sales_raw * 100, 1) if total_sales_raw else 0,
            "dm_count":          sum(int(r.get("dm_count") or 0) for r in rows),
            "price_count":       sum(int(r.get("price_count") or 0) for r in rows),
            "sample_count":      sum(int(r.get("sample_count") or 0) for r in rows),
            "dm_product_qty":    sum(int(r.get("dm_product_qty") or 0) for r in rows),
        },
    }))


@router.get("/action-matnr-sales")
async def action_matnr_sales(
    request: Request,
    customer_code: str = "",
    brand_code: str = "",
    action_date: str = "",
    matnr_csv: str = "",
):
    """자재별 상세 실적 조회: dm_send_logs 판가 + T_MAIN 집계."""
    user = _require_user(request)
    if not customer_code:
        return JSONResponse({"rows": [], "error": "customer_code 필수"})
    # action_date 빈값이면 전체 이력 조회 (fallback)
    if not action_date:
        action_date = "20000101"
    # 1) dm_send_logs 에서 price_items 좌회 → 자재별 설정판가 맵
    logs = portal_db.list_dm_logs(emp_code=user["emp_code"], brand_code=brand_code or None)
    price_map: dict[str, int | None] = {}  # matnr → 판가(없으면 None)
    for log in logs:
        if str(log.get("customer_code") or "") != customer_code:
            continue
        # brand_code 필터: 빈값이면 모든 로그 허용
        if brand_code and str(log.get("brand_code") or "") not in ("", brand_code):
            continue
        pj = log.get("price_items_json") or ""
        if pj and pj not in ("[]", "null"):
            try:
                items = json.loads(pj)
                for it in items:
                    m = str(it.get("matnr") or "").strip()
                    p = it.get("price")
                    if m and m not in price_map:
                        price_map[m] = int(p) if p is not None else None
            except Exception:
                pass
        # product_names fallback
        if not price_map:
            for m in (log.get("product_names") or "").split(","):
                m = m.strip()
                if m:
                    price_map.setdefault(m, None)
    # price_map 이 비어있으면 matnr_csv(HTML data 속성) 로 fallback
    if not price_map and matnr_csv:
        for m in matnr_csv.split(","):
            m = m.strip()
            if m:
                price_map.setdefault(m, None)
    if not price_map:
        return JSONResponse({"rows": [], "no_price_map": True})
    # 2) T_MAIN 에서 자재별 집계
    import main
    matnrs = list(price_map.keys())
    matnr_in = ", ".join(f"'{m}'" for m in matnrs)
    brand_cond = f"AND `ZC본부` = '{brand_code}'" if brand_code else ""
    try:
        db_rows = main._safe_query(f"""
            SELECT TRIM(`자재`) AS matnr,
                   MAX(`자재명`) AS matnr_name,
                   ROUND(SUM(CASE WHEN `매출액` > 0 THEN `매출액` ELSE 0 END) / 10000.0, 2) AS sales_m,
                   ROUND((SUM(CASE WHEN `매출액` > 0 THEN `매출액` ELSE 0 END)
                         - SUM(CASE WHEN `매출액` > 0 THEN COALESCE(`매출원가`,0) ELSE 0 END)) / 10000.0, 2) AS gp_m,
                   -- GP율 계산용 원단위(반올림 전) 금액 — 소액 품목이 0.00백만으로 반올림돼도
                   -- GP%는 실제 금액 기준으로 정확히 산출되도록 별도 보존
                   SUM(CASE WHEN `매출액` > 0 THEN `매출액` ELSE 0 END) AS sales_raw,
                   (SUM(CASE WHEN `매출액` > 0 THEN `매출액` ELSE 0 END)
                    - SUM(CASE WHEN `매출액` > 0 THEN COALESCE(`매출원가`,0) ELSE 0 END)) AS gp_raw,
                   COALESCE(SUM(CASE WHEN `매출액` > 0 THEN CAST(`매출수량` AS BIGINT) ELSE 0 END), 0) AS sales_qty,
                   COALESCE(SUM(CASE WHEN `매출액` = 0 AND `매출수량` > 0 THEN CAST(`매출수량` AS BIGINT) ELSE 0 END), 0) AS sample_qty
            FROM {main.T_MAIN}
            WHERE `거래처` = '{customer_code}'
              {brand_cond}
              AND `대금청구일` >= '{action_date}'
              AND TRIM(`자재`) IN ({matnr_in})
            GROUP BY TRIM(`자재`)
        """, raw=True) or []
        # 자재명·평균단가 fallback: 거래처/기간 무관하게 브랜드 전체에서 조회
        name_rows = main._safe_query(f"""
            SELECT TRIM(`자재`) AS matnr,
                   MAX(`자재명`) AS matnr_name,
                   ROUND(
                     CASE WHEN SUM(CASE WHEN `매출액`>0 THEN CAST(`매출수량` AS DOUBLE) ELSE 0 END) > 0
                          THEN SUM(CASE WHEN `매출액`>0 THEN `매출액` ELSE 0 END)
                               / SUM(CASE WHEN `매출액`>0 THEN CAST(`매출수량` AS DOUBLE) ELSE 0 END) * 100
                          ELSE 0 END, 0) AS avg_unit_price
            FROM {main.T_MAIN}
            WHERE TRIM(`자재`) IN ({matnr_in})
            GROUP BY TRIM(`자재`)
        """, raw=True) or []
    except Exception as e:
        return JSONResponse({"rows": [], "error": str(e)})
    result_map = {str(r.get("matnr") or ""): r for r in db_rows}
    name_map   = {str(r.get("matnr") or ""): r for r in name_rows}
    out = []
    for matnr in matnrs:
        r = result_map.get(matnr, {})
        nr = name_map.get(matnr, {})
        sales_m   = float(r.get("sales_m") or 0)
        gp_m      = float(r.get("gp_m") or 0)
        sales_qty = int(r.get("sales_qty") or 0)
        sample_qty= int(r.get("sample_qty") or 0)
        net_qty   = sales_qty
        # GP%는 0.00백만으로 반올림된 표시값이 아니라, 반올림 전 원단위 실제 금액으로 계산
        # (예: 매출 20,000원/GP 4,000원 → 표시는 0.02백만/0.00백만 이지만 GP율은 정확히 20%)
        sales_raw = float(r.get("sales_raw") or 0)
        gp_raw    = float(r.get("gp_raw") or 0)
        gp_rate   = round(gp_raw / sales_raw * 100, 1) if sales_raw > 0 else 0.0
        # 자재명: 실적 쿼리 우선, 없으면 전체 name_map fallback
        matnr_name = str(r.get("matnr_name") or nr.get("matnr_name") or "-")
        # 설정판가: SQLite 판가 우선, 없으면 T_MAIN 평균단가 fallback
        _set_price = price_map.get(matnr)
        _price_is_avg = False
        if _set_price is None:
            avg_p = int(nr.get("avg_unit_price") or 0)
            if avg_p > 0:
                _set_price = avg_p
                _price_is_avg = True
        out.append({
            "matnr":        matnr,
            "matnr_name":   matnr_name,
            "set_price":    _set_price,
            "set_price_is_avg": _price_is_avg,  # True면 SAP판가 아닌 평균단가
            "sales_after_m": sales_m,
            "gp_after_m":   gp_m,
            "gp_rate":      gp_rate,
            "sales_qty":    sales_qty,
            "sample_qty":   sample_qty,
            "net_qty":      net_qty,
            "converted":    net_qty > 0,
        })
    return JSONResponse({"rows": out})


@router.delete("/admin/dm-log")
async def admin_delete_dm_log(request: Request):
    """관리자 전용: DM 발송이력 삭제 + T_ACTION_RESULTS 재생성.
    - id 있으면 단건 삭제
    - id 없으면 customer_code+brand_code+action_ym 기준 전체 삭제 (emp_code 선택)
    """
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="관리자 권한이 필요합니다.")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON body 필요")
    log_id        = body.get("id")  # 단건 삭제용
    emp_code      = str(body.get("emp_code", "")).strip()
    customer_code = str(body.get("customer_code", "")).strip()
    brand_code    = str(body.get("brand_code", "")).strip()
    action_ym     = str(body.get("action_ym", "")).strip()

    if log_id is not None:
        # 단건 삭제
        deleted = portal_db.delete_dm_log_by_id(int(log_id))
    else:
        # 전체 액션 삭제 — customer+brand+ym 필수, emp_code 선택
        if not all([customer_code, brand_code, action_ym]):
            raise HTTPException(status_code=400, detail="필수 파라미터 누락 (customer_code, brand_code, action_ym)")
        deleted = portal_db.delete_dm_logs_by_action(emp_code, customer_code, brand_code, action_ym)

    # 자동 즉시 refresh 제거 → 60초 debounce 예약
    # 연속 삭제 시 타이머 리셋되어 마지막 삭제 후 60초 뒤 1회만 실행
    _schedule_action_refresh(delay=60)
    return JSONResponse({"status": "ok", "deleted": deleted, "refresh": "scheduled"})


@router.post("/refresh-action-results")
async def portal_refresh_action_results(request: Request):
    """포털 사용자용 T_ACTION_RESULTS 수동 리프레시 (로그인 필요)."""
    _require_user(request)
    result_holder: dict = {}

    def _do():
        try:
            from portal_refresh import run_action_results_refresh
            result_holder.update(run_action_results_refresh())
        except Exception as e:
            result_holder.update({"status": "error", "reason": str(e)})

    t = threading.Thread(target=_do, daemon=False)
    t.start()
    t.join(timeout=120)
    if not result_holder:
        return JSONResponse({"status": "timeout", "action_rows": 0})
    return JSONResponse(result_holder)


@router.post("/dm-log")
async def dm_log(request: Request):
    user = _require_user(request)
    form = await _read_form(request)
    # DM 발송 기능 준비 중 - 로그 저장 제거
    return _redirect_msg("/portal/brand-report", brand=form.get("brand_name", ""))


def _call_sap_upload(items: list[dict]) -> dict:
    """SAP Bridge Agent (localhost:7788) 판가 등록 호출."""
    import httpx, os
    sap_url = os.getenv("SAP_BRIDGE_URL", "http://localhost:7788")
    try:
        r = httpx.post(
            f"{sap_url}/sap/upload-price",
            json={"items": items, "mode": "N"},
            timeout=120,
        )
        return r.json()
    except Exception as e:
        return {"success": False, "error": str(e), "saved_count": 0}


# ──────────────────────────────────────────────────────────────
# 📱 사내 SMS 발송 (direct.dongwon.com 연동)
# ──────────────────────────────────────────────────────────────
# ✅ /portal/dm-send-with-price 엔드포인트(dm_only, price_and_dm)에서 실제 발송에 사용됩니다.
# ⚠️ 사내망(VPN 또는 사내 PC)에서만 접속 가능한 사이트입니다. 외부망(Azure App Service 등)에서는
#    로그인 페이지만 반환되거나 접속 자체가 실패할 수 있습니다(서버 에러 아님) — 이 경우
#    DM 로그는 정상 저장되고 상태만 '발송 실패'로 남습니다.
#
# 필요 환경변수 (.env):
#   SMS_API_URL      - 기본값: Send_SMS 엔드포인트 (거의 변경 불필요)
#   SMS_SENDER_PHONE  - 회신번호 기본값 (예: "02-589-6436")
#   SMS_COOKIE        - "ASP.NET_SessionId=...; Smart2Application=..."
#                       ⚠️ 로그인 세션 쿠키라 주기적으로 만료됩니다.
#                       사내 PC에서 https://direct.dongwon.com 로그인 후
#                       F12 개발자도구 > Network 탭 > 아무 요청의
#                       Request Headers > Cookie 값 전체를 복사해서 넣으세요.
SMS_SERVER_URL = os.getenv(
    "SMS_SERVER_URL",
    "https://direct.dongwon.com/website/Common/SMS/SMS_Service.aspx"
    "?CFN_OpenLayerName=SMS_Service&popupType=popup",
)
SMS_API_URL = os.getenv(
    "SMS_API_URL",
    "https://direct.dongwon.com/website/Common/SMS/SMS_Service.aspx/Send_SMS",
)
SMS_SENDER_PHONE = os.getenv("SMS_SENDER_PHONE", "")
SMS_COOKIE = os.getenv("SMS_COOKIE", "")


def _get_sms_cookie() -> str:
    """SMS 세션 쿠키 조회 — DB 설정값(관리자가 포털에서 직접 갱신)을 우선 사용하고,
    없으면 .env의 SMS_COOKIE로 fallback한다. DB 값은 배포/재시작 없이 즉시 반영되므로,
    세션 만료 시 관리자가 포털 '관리자 기능 > 사용자 관리' 페이지에서 바로 갱신할 수 있다.
    """
    try:
        db_val = portal_db.get_setting("sms_cookie", "")
        if db_val:
            return db_val
    except Exception:
        pass
    return SMS_COOKIE


def _test_sms_cookie_validity(cookie: str) -> dict:
    """(관리자용) 실제 SMS를 발송하지 않고 쿠키 유효성만 안전하게 확인.

    SMS_API_URL(Send_SMS 엔드포인트)에 수신번호/내용이 빈 no-op 페이로드로 POST한다.
    이 엔드포인트는 요청 진입 시점에 세션 인증을 검사하므로, 실제로 문자가 발송되지 않으면서도
    "Error Notice" 응답 여부로 쿠키 만료를 정확히 판별할 수 있다.
    (※ SMS_Service.aspx 팝업 페이지 자체는 쿠키 없이도 200을 반환해 신뢰할 수 없음을 확인함 —
      반드시 실제 발송 엔드포인트로 테스트해야 한다.)
    """
    import httpx
    if not cookie:
        return {"valid": False, "message": "쿠키가 비어있습니다."}
    headers = {
        "Content-Type": "application/json; charset=UTF-8",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://direct.dongwon.com",
        "Referer": SMS_SERVER_URL,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Cookie": cookie,
    }
    noop_payload = {"pNumsCount": "0", "pDstaddr": "", "pMsg": "", "pMsgType": "1",
                     "pRequestTime": "", "pCallBack": "", "pPath": ""}
    try:
        _warm_up_sms_session(cookie)
        resp = httpx.post(SMS_API_URL, headers=headers, json=noop_payload, timeout=15)
        body = resp.text
        if "Error Notice" in body or "찾으시려는 웹페이지" in body or "Login.aspx" in body:
            return {"valid": False, "status_code": resp.status_code,
                     "message": "로그인이 만료되었거나 쿠키가 무효합니다. (인증 오류 응답)"}
        if resp.status_code != 200:
            return {"valid": False, "status_code": resp.status_code, "message": f"응답 상태코드 {resp.status_code}"}
        return {"valid": True, "status_code": resp.status_code, "message": "정상 응답 (유효한 것으로 보임)"}
    except Exception as e:
        return {"valid": False, "message": f"접속 실패: {e} (사내망/VPN 미접속 일 수 있음)"}


def _warm_up_sms_session(cookie: str) -> None:
    """Send_SMS 호출 전 SMS_Service.aspx 팝업 페이지를 먼저 GET으로 한 번 열어둔다.

    관찰된 현상: 로그인 세션 자체는 유효한데도 팝업 페이지를 한 번도 로드하지 않은 상태에서
    곧바로 Send_SMS를 호출하면 "인증 만료"처럼 보이는 오류 응답이 온다 (그룹웨어에서 SMS
    발송 팝업을 먼저 띄운 뒤 포털에서 발송하면 성공하는 것과 일치). Page_Load 시점에
    서버 세션에 어떤 상태값(토큰 등)이 설정되어야 Send_SMS가 정상 동작하는 것으로 추정됨.
    실패해도 예외를 삼키고 넘어간다(예열 실패는 치명적이지 않음 — 그다음 POST에서 어차피
    실패하면 정상적으로 에러 메시지가 나간다).
    """
    import httpx
    try:
        httpx.get(
            SMS_SERVER_URL,
            headers={
                "Cookie": cookie,
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
            },
            timeout=10,
        )
    except Exception:
        pass


def test_sms_server_connection() -> dict:
    """(진단용) 파이썬 서버 프로세스에서 사내 SMS 서버 접속 가능 여부 테스트.

    이 서버가 사내망(VPN 포함) 밖에 있으면 실패하거나 로그인 페이지만 받습니다.
    """
    import httpx
    try:
        resp = httpx.get(
            SMS_SERVER_URL,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )
            },
            follow_redirects=True,
            timeout=15,
        )
        return {"success": True, "status_code": resp.status_code, "body_len": len(resp.text)}
    except Exception as e:
        return {"success": False, "status_code": None, "error": str(e)}


def send_sms_api_call(
    receiver_phone: str,
    message_text: str,
    callback_phone: str = "",
    session_cookie: str = "",
    msg_type: str = "1",
    scheduled_at: str = "",
) -> dict:
    """사내 SMS 서버(direct.dongwon.com)로 SMS/LMS 1건 발송 (즉시 또는 예약).

    Args:
        receiver_phone: 수신자 전화번호 (숫자 이외 문자는 자동 제거)
        message_text: 발송할 메시지 본문
        callback_phone: 회신번호 (미지정 시 SMS_SENDER_PHONE, 그마저 없으면 기본값 사용)
        session_cookie: 세션 쿠키 (미지정 시 SMS_COOKIE 환경변수 사용)
        msg_type: "1" 단문 SMS, "2" 장문 LMS (사이트 원본은 "3"=MMS도 있으나 미지원)
        scheduled_at: 예약발송 시각. 비워두면 즉시발송.
            형식: "YYYY-MM-DD H:MM" (사내 SMS 페이지 JS, SendMessageButtonClick()
            에서 실제 사용하는 것과 동일한 포맷 — 예: "2026-09-20 14:30").
            5분 단위 분(0,5,10,...,55)만 사이트 UI에서는 허용하지만, API 자체가
            강제하는지는 미검증이므로 우선 사이트 UI와 동일하게 맞추는 것을 권장.

    Returns:
        {"success": bool, "status_code": int|None, "message": str}
    """
    import httpx
    import re as _re

    if not SMS_API_URL:
        return {"success": False, "status_code": None, "message": "SMS_API_URL 설정이 없습니다."}

    sender_number = callback_phone or SMS_SENDER_PHONE or "02-589-6436"
    target_phone = _re.sub(r"[^0-9]", "", str(receiver_phone or ""))
    if not target_phone:
        return {"success": False, "status_code": None, "message": "수신자 전화번호가 비어있어 발송을 건너뜁니다."}

    payload = {
        "pNumsCount": "1",
        "pDstaddr": target_phone,
        "pMsg": message_text,
        "pMsgType": msg_type,
        "pRequestTime": scheduled_at or "",
        "pCallBack": sender_number,
        "pPath": "",
    }

    cookie_header = session_cookie or _get_sms_cookie()
    headers = {
        "Content-Type": "application/json; charset=UTF-8",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://direct.dongwon.com",
        "Referer": SMS_SERVER_URL,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    else:
        logger.warning("[SMS] 세션 쿠키(SMS_COOKIE)가 없습니다. 인증 오류가 발생할 수 있습니다.")

    try:
        logger.info("[SMS] 발송 요청 → 수신처=%s, 회신번호=%s", target_phone, sender_number)
        if cookie_header:
            _warm_up_sms_session(cookie_header)
        resp = httpx.post(SMS_API_URL, headers=headers, json=payload, timeout=30)
        res_text = resp.text
        if "Error Notice" in res_text or "찾으시려는 웹페이지" in res_text:
            logger.warning("[SMS] 세션 쿠키 만료/무효로 판단됨 (Error Notice 응답) — 관리자: 포털 > 관리자 기능 > 사용자 관리에서 SMS 연동 쿠키를 갱신해주세요.")
            return {
                "success": False,
                "status_code": resp.status_code,
                "message": "사내 SMS 인증이 만료되어 발송하지 못했습니다. 관리자에게 인증 갱신을 요청해 주세요.",
                "detail": "SMS_COOKIE(또는 DB sms_cookie 설정)가 유효하지 않거나 만료되었습니다.",
            }
        logger.info("[SMS] 응답 상태=%s", resp.status_code)
        return {
            "success": resp.status_code == 200,
            "status_code": resp.status_code,
            "message": res_text,
        }
    except Exception as e:
        logger.exception("[SMS] 전송 실패")
        return {"success": False, "status_code": None, "message": f"SMS 발송 중 오류가 발생했습니다. 관리자에게 문의해 주세요.", "detail": str(e)}


def build_sms_scheduled_time(dt) -> str:
    """datetime 객체를 send_sms_api_call(scheduled_at=...)에 넣을 문자열로 변환.

    사내 SMS 페이지(SendMessageButtonClick, SMS_20210528.js) 로직과 동일한
    포맷("YYYY-MM-DD H:MM")으로 맞춰줌. 분(minute)은 사이트 UI가 5분 단위
    드롭다운(0,5,10,...,55)만 제공하므로, 여기서도 5분 단위로 내림 처리한다.
    """
    import datetime as _dt
    if not isinstance(dt, _dt.datetime):
        raise TypeError("dt는 datetime 객체여야 합니다.")
    rounded_minute = (dt.minute // 5) * 5
    return f"{dt:%Y-%m-%d} {dt.hour}:{rounded_minute:02d}"


def _get_customer_mobile_phone(customer_code: str) -> str:
    """고객마스터(T_CUSTOMER_MASTER)에서 SMS 수신용 번호 조회.

    우선순위: 이동전화번호 > 전화번호. customer_code가 없거나 조회 실패 시 빈 문자열 반환.
    /portal/customer-phone 엔드포인트(DM 발송 확인 팝업 수신번호 기본값)에서 호출됨.

    주의: 호출 측(T_MAIN.거래처)은 10자리 0-패딩 코드(예: '0000273645')이지만
    T_CUSTOMER_MASTER.고객코드는 앞자리 0이 없는 형식(예: '273645')으로 저장되어 있어
    그대로 비교하면 항상 매칭 실패한다. 앞자리 0을 제거한 뒤 조회한다.
    """
    if not customer_code:
        return ""
    try:
        import main as _m
        stripped = str(customer_code).lstrip("0") or str(customer_code)
        row = _m._fetch_customer_master_by_code(stripped)
        if not row:
            return ""
        mobile = _m._clean_customer_master_value(row.get("이동전화번호"))
        phone = _m._clean_customer_master_value(row.get("전화번호"))
        return mobile or phone or ""
    except Exception:
        logger.exception("[SMS] 고객마스터 전화번호 조회 실패: customer_code=%s", customer_code)
        return ""


@router.get("/customer-phone")
async def customer_phone(request: Request, customer_code: str = ""):
    """DM 발송 확인 팝업의 수신번호 기본값 조회용 (고객마스터 이동전화번호/전화번호)."""
    _require_user(request)
    return JSONResponse({"phone": _get_customer_mobile_phone(customer_code) if customer_code else ""})


def _get_customer_name(customer_code: str) -> str:
    """고객마스터에서 고객명(상호) 조회. 수신거부 공개 페이지 안내 문구용."""
    if not customer_code:
        return ""
    try:
        import main as _m
        stripped = str(customer_code).lstrip("0") or str(customer_code)
        row = _m._fetch_customer_master_by_code(stripped)
        if not row:
            return ""
        return _m._clean_customer_master_value(row.get("고객명")) or ""
    except Exception:
        logger.exception("[OPTOUT] 고객명 조회 실패: customer_code=%s", customer_code)
        return ""


def _mask_name(name: str) -> str:
    """고객명 마스킹 (비로그인 공개 페이지 노출용). 예: 홍길동 → 홍*동."""
    if not name:
        return ""
    if len(name) <= 2:
        return name[0] + "*" * (len(name) - 1)
    return name[0] + "*" * (len(name) - 2) + name[-1]


def _mask_phone(phone: str) -> str:
    """전화번호 마스킹 (비로그인 공개 페이지 노출용, 본인확인용 뒷자리만 표시). 예: 010-1234-5678 → 010-****-5678."""
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) < 7:
        return phone or ""
    if len(digits) == 11:
        return f"{digits[:3]}-****-{digits[7:]}"
    if len(digits) == 10:
        return f"{digits[:3]}-***-{digits[6:]}"
    return digits[:3] + "-****-" + digits[-4:]


@router.get("/optout", response_class=HTMLResponse)
async def optout_page(request: Request, c: str = "", t: str = ""):
    """DM 수신거부 안내 링크로 접근하는 비로그인 공개 확인 페이지."""
    code = (c or "").strip()
    valid = bool(code) and _optout_verify(code, t)
    name = _get_customer_name(code) if valid else ""
    phone = ""
    already = False
    if valid:
        try:
            phone = _get_customer_mobile_phone(code)
            already = portal_db.is_customer_optout(code, phone)
        except Exception:
            already = False
    confirm_url = "/portal/optout/confirm"
    optin_url = "/portal/optout/optin"
    post_body = f"c={quote(code)}&t={quote(t)}"
    html = _jinja_env.get_template("portal_optout_confirm.html").render({
        "request": request,
        "valid": valid,
        "customer_code": code,
        "customer_name": name,
        "phone_masked": _mask_phone(phone),
        "token": t,
        "already": already,
        "asset_v": _asset_version(),
        "confirm_url": confirm_url,
        "optin_url": optin_url,
        "post_body": post_body,
    })
    return HTMLResponse(html)


@router.post("/optout/confirm")
async def optout_confirm(request: Request):
    """수신거부 신청 처리 (비로그인 — 서명토큰으로 위변조 방지)."""
    form = await _read_form(request)
    code = (form.get("c") or "").strip()
    token = form.get("t") or ""
    if not code or not _optout_verify(code, token):
        raise HTTPException(status_code=400, detail="유효하지 않은 요청입니다.")
    name = _get_customer_name(code)
    phone = _get_customer_mobile_phone(code)
    portal_db.add_dm_optout(customer_code=code, customer_name=name, phone=phone,
                             reason="link", source="web_link", created_by="customer")
    return JSONResponse({"ok": True})


@router.post("/optout/optin")
async def optout_optin(request: Request):
    """수신동의(수신거부 해제) 처리 (비로그인 — 서명토큰으로 위변조 방지).
    기존에 수신거부 이력이 없어도(=이미 수신동의 상태) 정상 처리로 간주한다."""
    form = await _read_form(request)
    code = (form.get("c") or "").strip()
    token = form.get("t") or ""
    if not code or not _optout_verify(code, token):
        raise HTTPException(status_code=400, detail="유효하지 않은 요청입니다.")
    phone = _get_customer_mobile_phone(code)
    portal_db.remove_dm_optout_by_customer(customer_code=code, phone=phone, deactivated_by="customer")
    return JSONResponse({"ok": True})


@router.get("/o/{slug}", response_class=HTMLResponse)
async def optout_short_page(request: Request, slug: str):
    """DM 수신거부 단축 링크(슬러그) 진입점 — 비로그인 공개 확인 페이지.
    슬러그 자체가 DB에 매핑된 접근 권한 역할을 하므로 별도 서명토큰이 필요 없다."""
    code = portal_db.resolve_optout_link(slug)
    valid = bool(code)
    name = _get_customer_name(code) if valid else ""
    phone = ""
    already = False
    if valid:
        try:
            phone = _get_customer_mobile_phone(code)
            already = portal_db.is_customer_optout(code, phone)
        except Exception:
            already = False
    confirm_url = f"/portal/o/{quote(slug)}/confirm"
    optin_url = f"/portal/o/{quote(slug)}/optin"
    html = _jinja_env.get_template("portal_optout_confirm.html").render({
        "request": request,
        "valid": valid,
        "customer_code": code,
        "customer_name": name,
        "phone_masked": _mask_phone(phone),
        "token": "",
        "already": already,
        "asset_v": _asset_version(),
        "confirm_url": confirm_url,
        "optin_url": optin_url,
        "post_body": "",
    })
    return HTMLResponse(html)


@router.post("/o/{slug}/confirm")
async def optout_short_confirm(slug: str):
    """단축 링크 기반 수신거부 신청 처리."""
    code = portal_db.resolve_optout_link(slug)
    if not code:
        raise HTTPException(status_code=400, detail="유효하지 않은 요청입니다.")
    name = _get_customer_name(code)
    phone = _get_customer_mobile_phone(code)
    portal_db.add_dm_optout(customer_code=code, customer_name=name, phone=phone,
                             reason="link", source="web_link_short", created_by="customer")
    return JSONResponse({"ok": True})


@router.post("/o/{slug}/optin")
async def optout_short_optin(slug: str):
    """단축 링크 기반 수신동의(수신거부 해제) 처리."""
    code = portal_db.resolve_optout_link(slug)
    if not code:
        raise HTTPException(status_code=400, detail="유효하지 않은 요청입니다.")
    phone = _get_customer_mobile_phone(code)
    portal_db.remove_dm_optout_by_customer(customer_code=code, phone=phone, deactivated_by="customer")
    return JSONResponse({"ok": True})


class _MyPhonePayload(BaseModel):
    phone: str = ""


@router.post("/me/phone")
async def update_my_phone(request: Request, body: _MyPhonePayload):
    """로그인 사용자 본인의 연락처 등록/수정 (DM 발신(회신)번호 '내 연락처' 옵션에 사용)."""
    user = _require_user(request)
    import re as _re_phone
    digits = _re_phone.sub(r"[^0-9]", "", body.phone or "")
    if not digits or len(digits) < 9 or len(digits) > 11:
        raise HTTPException(status_code=400, detail="올바른 연락처를 입력하세요. (예: 010-1234-5678)")
    if len(digits) == 11:
        formatted = f"{digits[:3]}-{digits[3:7]}-{digits[7:]}"
    elif len(digits) == 10:
        formatted = f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    else:
        formatted = digits
    portal_db.set_phone(user["emp_code"], formatted)
    return JSONResponse({"ok": True, "phone": formatted})


class _DmPreparePayload(BaseModel):
    customer_code: str
    dm_message: str = ""
    dm_phone: str = ""
    dm_scheduled_at: str = ""


@router.post("/dm-prepare")
async def dm_prepare(request: Request, body: _DmPreparePayload):
    """DM 실제 발송 '직전'에 호출 — 차단 사유(수신거부/발송시간)를 먼저 검증하고,
    [광고] 표시와 해당 고객의 수신거부 링크가 붙은 '최종 발송 문구'를 서버가 확정해 돌려준다.
    브라우저 확장(SMS 발송 브릿지)은 반드시 이 응답의 message 를 그대로 발송해야 한다."""
    user = _require_user(request)
    if user.get("role") == "readonly_all":
        return JSONResponse({"ok": False, "error": "조회 전용 계정은 DM 발송이 불가합니다."}, status_code=403)
    if not body.customer_code:
        return JSONResponse({"ok": False, "error": "고객코드가 없습니다."}, status_code=400)
    reason = _dm_block_reason(body.customer_code, body.dm_phone, body.dm_scheduled_at)
    if reason:
        return JSONResponse({"ok": False, "error": reason})
    if not _strip_ad_compliance(body.dm_message):
        return JSONResponse({"ok": False, "error": "발송할 메시지 내용이 없습니다."})
    message = _apply_ad_compliance(body.dm_message, body.customer_code)
    _ent = portal_consent.get_entry(body.customer_code) or {}
    return JSONResponse({
        "ok": True,
        "message": message,
        "optout_link": _optout_link(body.customer_code),
        "receiver": _ent.get("phone") or "",   # 수신번호는 동의 테이블 번호만 사용(변경 불가)
        "msg_type": "2" if len(message) > 80 else "1",
    })


# ── SMS 발송 브릿지(브라우저 확장) 배포 ─────────────────────────────────────
# 배포(Azure)에는 api/ 폴더만 올라가므로 GitHub Actions에서 browser-extension-sms-bridge 를
# api/sms_bridge_ext 로 복사해 둔다. 로컬 개발 환경은 저장소 루트의 원본 폴더를 그대로 사용.
_SMS_EXT_DIR_CANDIDATES = (
    Path(__file__).parent / "sms_bridge_ext",
    Path(__file__).parent.parent / "browser-extension-sms-bridge",
)
_SMS_EXT_FILES = ("manifest.json", "background.js", "README.md")


def _sms_ext_dir() -> Path | None:
    for d in _SMS_EXT_DIR_CANDIDATES:
        if (d / "manifest.json").is_file():
            return d
    return None


def _sms_ext_version() -> str:
    d = _sms_ext_dir()
    if not d:
        return ""
    try:
        return str(json.loads((d / "manifest.json").read_text(encoding="utf-8")).get("version") or "")
    except Exception:
        return ""


# 확장 ID — 설치 경로마다 ID가 다르다.
#  · 개발자 모드(ZIP) 설치: manifest.json 의 key 로 고정된 ID
#  · Chrome 웹 스토어 / Edge 추가 기능 스토어: 스토어가 최초 업로드 시 발급하는 ID (key 필드 업로드 불가)
# 스토어 등록 후 App Service 환경변수에 ID만 넣으면 포털이 자동으로 '원클릭 설치' 버튼을 띄운다.
_SMS_EXT_DEV_ID = "bndgknhcmfakobpppgndlpdloalmkbne"


def _sms_ext_config() -> dict:
    cws_id = os.getenv("SMS_EXT_CWS_ID", "").strip()     # Chrome 웹 스토어 ID (Chrome + Edge 공용)
    edge_id = os.getenv("SMS_EXT_EDGE_ID", "").strip()   # Edge 추가 기능 스토어 ID (선택)
    # 스토어 심사 중에는 ID를 미리 넣어둬도 원클릭 버튼이 뜨지 않도록 하는 별도 마스터 스위치.
    # 심사 완료(실제 공개)가 확정된 뒤에만 SMS_EXT_STORE_ENABLED=1 로 켠다 — ID 등록과 노출 시점을 분리.
    store_enabled = os.getenv("SMS_EXT_STORE_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")
    ids: list[str] = []
    for i in (cws_id, edge_id, _SMS_EXT_DEV_ID):
        if i and i not in ids:
            ids.append(i)
    version = _sms_ext_version()
    return {
        "ids": ids,
        "version": version,
        # 스토어 심사·자동업데이트 반영 전에는 저장소 버전보다 낮을 수 있으므로 최소 요구버전을 별도로 지정 가능
        "min_version": os.getenv("SMS_EXT_MIN_VERSION", "").strip() or version,
        "cws_url": f"https://chromewebstore.google.com/detail/{cws_id}" if (cws_id and store_enabled) else "",
        "edge_url": f"https://microsoftedge.microsoft.com/addons/detail/{edge_id}" if (edge_id and store_enabled) else "",
    }


@router.get("/sms-extension/privacy", response_class=HTMLResponse)
async def sms_extension_privacy():
    """스토어 등록용 개인정보처리방침 (로그인 불필요 — 스토어 심사자가 접근)."""
    return HTMLResponse("""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>SMS 발송 브릿지 개인정보처리방침</title>
<style>body{font-family:system-ui,'Malgun Gothic',sans-serif;max-width:760px;margin:40px auto;padding:0 20px;line-height:1.75;color:#1f2937}
h1{font-size:1.4rem}h2{font-size:1.05rem;margin-top:1.6rem}</style></head><body>
<h1>동원홈푸드 SMS 발송 브릿지 — 개인정보처리방침</h1>
<p>본 확장 프로그램은 동원홈푸드 임직원 전용 업무 도구로, 사내 세일즈 액션 플랫폼에서 사용자가 직접 요청한 문자(SMS/LMS)를
사용자 본인의 사내 Direct(direct.dongwon.com) 로그인 세션으로 발송하는 기능만 수행합니다.</p>
<h2>1. 처리하는 정보</h2>
<p>사용자가 발송 버튼을 누를 때 포털이 전달하는 수신번호, 회신번호, 문자 내용, 예약시각.</p>
<h2>2. 이용 목적 및 전송 대상</h2>
<p>위 정보는 오직 사내 문자 발송 시스템(direct.dongwon.com)으로 발송 요청을 전달하는 데에만 사용됩니다.
제3자에게 판매·제공하지 않으며, 광고·분석 목적으로 사용하지 않습니다.</p>
<h2>3. 저장</h2>
<p>확장 프로그램은 위 정보와 브라우저 쿠키를 별도로 저장하거나 외부로 전송하지 않습니다.
발송 이력은 사내 포털 서버에 업무 기록으로만 보관됩니다.</p>
<h2>4. 문의</h2>
<p>동원홈푸드 외식사업부 세일즈 액션 플랫폼 담당</p>
</body></html>""")


def _sms_ext_setup_bat(browser: str) -> bytes:
    """압축 해제 후 더블클릭하는 설치 도우미.
    - 확장 파일을 사용자 전용 고정 경로(%LOCALAPPDATA%\\DWHF\\SmsBridge)로 복사 (다운로드 폴더 정리로 지워지는 것 방지)
    - 그 경로를 클립보드에 복사 (폴더 선택 창에서 Ctrl+V 한 번으로 지정)
    - 브라우저의 확장 관리 페이지를 바로 열어준다
    PowerShell/인코딩 명령 없이 xcopy·clip·start 만 사용(보안 솔루션 오탐 방지). 한국어 Windows 콘솔(cp949) 기준."""
    if browser == "edge":
        open_cmd = 'start "" msedge "edge://extensions/"'
        dev_pos = "왼쪽 메뉴 아래"
        load_btn = "'압축 풀기된 항목 로드'"
    else:
        open_cmd = 'start "" chrome "chrome://extensions/"'
        dev_pos = "오른쪽 위"
        load_btn = "'압축해제된 확장 프로그램을 로드합니다'"
    lines = [
        "@echo off",
        "setlocal",
        "title 동원홈푸드 SMS 발송 브릿지 설치",
        'set "SRC=%~dp0sms-bridge"',
        'set "DEST=%LOCALAPPDATA%\\DWHF\\SmsBridge"',
        'if not exist "%SRC%\\manifest.json" (',
        "  echo.",
        "  echo [안내] 압축을 먼저 풀어주세요.",
        "  echo   다운로드한 ZIP 파일에서 마우스 오른쪽 클릭 - '모두 압축 풀기' 후,",
        "  echo   풀린 폴더 안의 SETUP.bat 을 다시 실행해 주세요.",
        "  echo.",
        "  pause",
        "  exit /b 1",
        ")",
        'if not exist "%DEST%" mkdir "%DEST%"',
        'xcopy "%SRC%\\*" "%DEST%\\" /E /I /Y /Q >nul',
        "if errorlevel 1 (",
        "  echo [오류] 파일 복사에 실패했습니다. 관리자에게 문의해 주세요.",
        "  pause",
        "  exit /b 1",
        ")",
        '<nul set /p "=%DEST%" | clip',
        open_cmd,
        "echo.",
        "echo ==============================================================",
        "echo   SMS 발송 브릿지 파일 준비 완료",
        "echo   설치 경로: %DEST%",
        "echo   (이 경로가 클립보드에 복사되었습니다)",
        "echo ==============================================================",
        "echo.",
        "echo   방금 열린 브라우저 '확장 프로그램' 화면에서",
        f"echo   1) {dev_pos} '개발자 모드' 스위치를 켭니다.",
        f"echo   2) {load_btn} 버튼을 누릅니다.",
        "echo   3) 폴더 선택 창 위쪽 주소창에 Ctrl+V 후 Enter, [폴더 선택] 클릭",
        "echo   4) 포털 화면으로 돌아가 [설치 확인] 버튼을 누르면 끝!",
        "echo.",
        "echo   * 이미 설치된 경우(업데이트): 확장 카드의 새로고침(동그란 화살표) 버튼만 누르면 됩니다.",
        "echo.",
        "pause",
        "",
    ]
    return "\r\n".join(lines).encode("cp949", errors="replace")


@router.get("/sms-extension/download")
async def sms_extension_download(request: Request, browser: str = "chrome"):
    """SMS 발송 브릿지 설치 패키지(ZIP) — sms-bridge/ 확장 폴더 + SETUP.bat(설치 도우미) + 설치방법.txt"""
    import io
    import zipfile
    from fastapi.responses import Response

    _require_user(request)
    ext_dir = _sms_ext_dir()
    if not ext_dir:
        raise HTTPException(status_code=404, detail="확장 프로그램 파일을 찾을 수 없습니다. 관리자에게 문의하세요.")
    browser = "edge" if str(browser).lower() == "edge" else "chrome"
    version = _sms_ext_version() or "0"
    page = "edge://extensions" if browser == "edge" else "chrome://extensions"
    howto = (
        "동원홈푸드 SMS 발송 브릿지 설치 방법\r\n"
        "========================================\r\n\r\n"
        "[빠른 설치]\r\n"
        "1. 이 폴더의 SETUP.bat 을 더블클릭합니다.\r\n"
        "   (Windows 보호 창이 뜨면 '추가 정보' > '실행')\r\n"
        "2. 자동으로 열린 확장 프로그램 화면에서 '개발자 모드'를 켭니다.\r\n"
        "3. '압축해제된 확장 프로그램 로드'(Edge: '압축 풀기된 항목 로드') 클릭\r\n"
        "4. 폴더 선택 창 주소창에 Ctrl+V > Enter > [폴더 선택]\r\n"
        "5. 포털로 돌아가 [설치 확인] 클릭\r\n\r\n"
        "[SETUP.bat 실행이 막힌 경우]\r\n"
        f"1. 브라우저 주소창에 {page} 입력\r\n"
        "2. '개발자 모드' 켜기 > '압축해제된 확장 프로그램 로드'\r\n"
        "3. 이 폴더 안의 sms-bridge 폴더를 선택\r\n"
        "   ※ 선택한 폴더를 삭제하면 확장이 동작하지 않으니 지우지 마세요.\r\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in _SMS_EXT_FILES:
            f = ext_dir / name
            if f.is_file():
                zf.write(f, f"sms-bridge/{name}")
        zf.writestr("SETUP.bat", _sms_ext_setup_bat(browser))
        zf.writestr("README.txt", "\ufeff" + howto)  # BOM: 메모장에서 한글 깨짐 방지
    fname = f"DWHF_SMS_Bridge_v{version}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"},
    )


class _DmSendPayload(BaseModel):
    customer_code: str
    customer_name: str = ""
    brand_code: str = ""
    brand_name: str = ""
    action_type: str = "dm_only"      # "dm_only" | "price_and_dm" | "price_only"
    dm_message: str = ""
    price_items: list[dict] = []      # [{plant,kunnr,matnr,price,date_from,date_to}]
    dm_matnr_list: list[str] = []     # dm_only 시 추천 상품코드 목록
    sap_result: dict = {}             # 브라우저에서 SAP Bridge 직접 호출 후 결과 전달
    dm_phone: str = ""                # DM 발송 확인 팝업에서 편집된 수신번호 (연동 전 단계, 로그 전달용)
    dm_callback: str = ""             # DM 발송 확인 팝업에서 편집된 회신(발신)번호
    dm_scheduled_at: str = ""         # 예약발송 시각 "YYYY-MM-DD H:MM" (즉시발송이면 빈 문자열)
    client_sms_result: dict | None = None  # 브라우저 확장(SMS 발송 브릿지)이 이미 발송한 경우의 결과.
                                            # 있으면 서버는 재발송하지 않고 이 결과를 그대로 로그에 사용한다
                                            # (개인 세션 기반 발송 — 확장 미설치 PC는 None이라 기존 서버 발송으로 폴백)


@router.post("/dm-send-with-price")
async def dm_send_with_price(request: Request, body: _DmSendPayload):
    import json as _json
    user = _require_user(request)
    # readonly_all(신규개발파트 등) 조회 전용 계정은 DM/판가 불가
    if user.get("role") == "readonly_all":
        raise HTTPException(status_code=403, detail="조회 전용 계정은 DM 발송 및 판가 설정이 불가합니다.")
    emp = user["emp_code"]
    emp_name = user.get("emp_name") or ""
    team = user.get("team") or ""

    # SAP 호출은 브라우저가 직접 수행 (localhost:7788), 서버는 결과만 수신·저장
    sap_result: dict = dict(body.sap_result or {})
    saved_count = int(sap_result.get("saved_count") or (len(body.price_items) if body.price_items else 0))
    # DM 발송 확인 팝업에서 입력한 수신/회신번호·예약시각 (연동 전 단계 — 로그에만 기록)
    if body.dm_phone or body.dm_callback or body.dm_scheduled_at:
        sap_result["dm_phone"] = body.dm_phone
        sap_result["dm_callback"] = body.dm_callback
        sap_result["dm_scheduled_at"] = body.dm_scheduled_at

    # product_names: price_items 있으면 matnr, dm_only면 dm_matnr_list, 없으면 메시지에서 추출 시도
    if body.price_items:
        _product_names = ", ".join(str(p.get("matnr") or "") for p in body.price_items)
    elif body.dm_matnr_list:
        _product_names = ", ".join(str(m) for m in body.dm_matnr_list)
    else:
        # 메시지에서 상품코드 패턴 추출 ([숫자] 형태)
        import re as _re_dm
        _product_names = ", ".join(_re_dm.findall(r'\[(\d{5,10})\]', body.dm_message))

    # ── DM 로그 저장 ──────────────────────────────────
    # action_ym: price_items의 date_from 최솟값(YYYYMM), 없으면 오늘 달
    _pj = body.price_items
    _action_ym = ""
    if _pj:
        _dates = [str(it.get("date_from") or "")[:6] for it in _pj if it.get("date_from")]
        _valid = [d for d in _dates if len(d) == 6 and d.isdigit()]
        if _valid:
            _action_ym = min(_valid)
    if not _action_ym:
        import datetime as _dt
        _action_ym = _dt.datetime.now().strftime("%Y%m")

    # ── 실제 DM(SMS/LMS) 발송 — price_only는 DM 메시지가 없으므로 대상 아님 ──────────
    dm_attempted = body.action_type in ("dm_only", "price_and_dm")
    sms_result: dict = {}
    _block_reason = ""
    if dm_attempted:
        # (1) 수신거부 고객 여부 / (2) 발송가능시간(08:00~20:00, KST) 검증
        _block_reason = _dm_block_reason(body.customer_code, body.dm_phone, body.dm_scheduled_at)
        # (2-1) 수신번호는 동의 테이블 번호로 서버가 고정 (화면에서 변경 불가; 불일치는 위 검증에서 차단)
        if not _block_reason:
            _ent = portal_consent.get_entry(body.customer_code) or {}
            if _ent.get("phone"):
                body.dm_phone = _ent["phone"]
                sap_result["dm_phone"] = body.dm_phone
        # (3) [광고]/수신거부 안내를 서버가 항상 정규 형식으로 재조립 (클라이언트 수정·삭제 무력화)
        if not _block_reason and body.dm_message:
            _canonical = _apply_ad_compliance(body.dm_message, body.customer_code)
            if body.client_sms_result is not None and _canonical != body.dm_message:
                # 확장 프로그램은 클라이언트가 넘긴 문구를 그대로 발송하므로, 정규 문구와 다르면
                # (= /portal/dm-prepare 를 거치지 않았거나 변조된 경우) 감사 로그에 표시해 둔다.
                logger.warning("[DM] 확장 발송 메시지가 컴플라이언스 정규 문구와 다름: customer_code=%s emp=%s",
                               body.customer_code, emp)
                sap_result["compliance_mismatch"] = True
                sap_result["client_message"] = body.dm_message
            body.dm_message = _canonical

    if _block_reason:
        sms_result = {"success": False, "status_code": None, "message": _block_reason}
        sap_result["sms_result"] = sms_result
        logger.warning("[DM] 발송 차단: customer_code=%s reason=%s", body.customer_code, _block_reason)
    elif dm_attempted:
        if body.client_sms_result is not None:
            # 브라우저 확장(SMS 발송 브릿지)이 사용자 본인의 direct.dongwon.com 세션으로
            # 이미 발송을 마친 경우 — 서버는 재발송하지 않고 그 결과를 그대로 로그에 사용한다.
            # (개인별 세션 기반 발송이라 공유 쿠키보다 신뢰도가 높고, 발신 이력도 실제
            #  로그인한 영업사원 본인 기준으로 정확히 남는다.)
            sms_result = dict(body.client_sms_result)
            sms_result.setdefault("via", "extension")
            logger.info("[DM] 확장 프로그램 발송 결과 수신: success=%s", sms_result.get("success"))
        elif not body.dm_phone:
            sms_result = {"success": False, "status_code": None, "message": "수신번호가 없어 DM 발송을 건널뛰었습니다."}
        elif not body.dm_message:
            sms_result = {"success": False, "status_code": None, "message": "발송할 메시지 내용이 없습니다."}
        else:
            # 확장 프로그램이 없는 PC(폴백) — 기존처럼 서버가 공유 쿠키로 발송
            sms_result = send_sms_api_call(
                receiver_phone=body.dm_phone,
                message_text=body.dm_message,
                callback_phone=body.dm_callback,
                msg_type=("2" if len(body.dm_message) > 80 else "1"),
                scheduled_at=body.dm_scheduled_at,
            )
            sms_result.setdefault("via", "server")
        sap_result["sms_result"] = sms_result
        if not sms_result.get("success"):
            logger.warning("[DM] SMS 발송 실패: %s", sms_result.get("message"))
    _dm_status = ("n/a" if not dm_attempted
        else "sent" if sms_result.get("success")
        else "failed")

    from portal_db import record_dm_log_v2
    record_dm_log_v2(
        emp_code=emp,
        emp_name=emp_name,
        team=team,
        brand_code=body.brand_code,
        brand_name=body.brand_name,
        customer_code=body.customer_code,
        customer_name=body.customer_name,
        action_type=body.action_type,
        product_names=_product_names,
        message=body.dm_message,
        price_items_json=_json.dumps(body.price_items, ensure_ascii=False),
        sap_saved_count=saved_count,
        sap_result_json=_json.dumps(sap_result, ensure_ascii=False),
        action_ym=_action_ym,
        status=(
            "price_only" if body.action_type == "price_only"
            else ("price_applied_dm_sent" if _dm_status == "sent" else "price_applied_dm_failed") if body.action_type == "price_and_dm"
            else ("dm_only_sent" if _dm_status == "sent" else "dm_only_failed")
        ),
    )

    # ── 판가설정 또는 DM 발송 액션 시 실적 테이블 debounce 갱신 ──────────
    if body.action_type in ("price_and_dm", "price_only", "dm_only"):
        _schedule_action_refresh(delay=60)

    overall_success = (not dm_attempted) or bool(sms_result.get("success"))
    response_payload = {
        "success": overall_success,
        "action_type": body.action_type,
        "sap_saved_count": saved_count,
        "dm_status": _dm_status,
    }
    if dm_attempted and not overall_success:
        response_payload["error"] = sms_result.get("message") or "DM 발송에 실패했습니다."
    return JSONResponse(response_payload)


@router.get("/dm-log-list")
async def dm_log_list(request: Request, brand_code: str = "", cust_code: str = "", limit: int = 100):
    """판가설정/DM 발송 이력 조회 (브랜드 + 고객 필터)."""
    import json as _json
    _require_user(request)
    from portal_db import list_dm_logs
    all_rows = list_dm_logs(limit=500)
    rows = [
        r for r in all_rows
        if (not brand_code or r.get("brand_code") == brand_code)
        and (not cust_code or r.get("customer_code") == cust_code)
    ][:limit]
    # price_items_json → 품목명 목록 파싱
    for r in rows:
        try:
            items = _json.loads(r.get("price_items_json") or "[]")
            r["product_list"] = [str(i.get("matnr") or "") for i in items if i.get("matnr")]
            r["price_item_count"] = len(items)
        except Exception:
            r["product_list"] = []
            r["price_item_count"] = 0
    return JSONResponse({"rows": rows})


# ── 백그라운드 스레드 싱글턴 가드 ────────────────────────────────
# 배경(2026-07-30):
#   Azure App Service 에서 gunicorn -w 4 로 뜨면 각 워커가 이 모듈을 import 하면서
#   warmup / keepalive / refresh 스케쥴러가 4번 중복 실행되어
#   - Databricks 커넥션/워크로드 4배 부담
#   - CREATE OR REPLACE TABLE 이 4개 워커에서 동시에 → Delta MetadataChangedException
#   문제가 발생했다.
#
# 해결:
#   1) gunicorn.conf.py 로 workers=1 을 기본값으로 고정 (1차 방어)
#   2) 그럼에도 누군가 워커를 늘렸을 때를 대비, POSIX 파일락으로 프로세스간
#      싱글턴을 보장 (2차 방어). 락을 얻지 못한 워커는 해당 스레드를 스킵.
#   3) Windows 로컬 개발환경에는 fcntl 이 없으므로 락 없이 그대로 실행
#      (로컬은 단일 프로세스라 문제 없음).
_SINGLETON_FDS: dict[str, int] = {}


def _acquire_singleton_lock(name: str) -> bool:
    """서버 프로세스 간 배타 락. True 반환 시 이 프로세스가 리더."""
    # Windows(개발환경) → fcntl 없음 → 항상 True (단일 프로세스라 안전)
    try:
        import fcntl  # type: ignore
    except ImportError:
        return True

    lock_dir = os.getenv("DATA_DIR", "/tmp")
    try:
        os.makedirs(lock_dir, exist_ok=True)
    except OSError:
        lock_dir = "/tmp"
    lock_path = os.path.join(lock_dir, f".portal_singleton_{name}.lock")
    try:
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o644)
    except OSError as e:
        logger.warning(f"[singleton] {name} 락 파일 열기 실패({e}) → 허용")
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        os.close(fd)
        logger.info(f"[singleton] {name}: 다른 워커가 보유 중 → 스킵")
        return False
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except OSError:
        pass
    # fd 를 모듈 전역에 보관해서 프로세스 종료 시까지 락 유지
    _SINGLETON_FDS[name] = fd
    logger.info(f"[singleton] {name}: pid={os.getpid()} 리더 획득")
    return True


# ── 서버 시작 시 백그라운드 캐시 워밍업 ──────────────────────────────
def _warmup_cache():
    """서버 시작 직후 Databricks Warehouse 를 즉시 깨우고 주요 캐시를 채운다.

    순서가 매우 중요:
      (1) T_BRANDS / T_DASH ping = warehouse-wake  ← 사용자 첫 클릭 대응
      (2) 무거운 admin/whitelist 캐시              ← 로그인/관리 페이지 대응
    이전에는 sleep(30) + admin_overview 를 먼저 돌려 warehouse-wake 가
    부팅 후 60초 이상 지나서야 발생 → 첫 사용자가 콜드 스타트 세금을 그대로 냈다.
    """
    import logging
    _log = logging.getLogger("portal_warmup")
    # gunicorn 워커가 완전히 앱을 import 하고 라우터가 준비된 직후에 시작.
    # 굳이 30초를 기다릴 필요가 없다. (짧게 2초만 대기해서 다른 부팅 스레드와 순서만 정렬)
    time.sleep(2)

    # ── (1) 최우선: Databricks Warehouse 예열 + 사전계산 테이블 세션 오픈 ──
    #   이게 첫 사용자 pick_s 를 결정한다. 다른 warmup 보다 먼저 실행.
    try:
        _log.info("[warmup] 브랜드 리포트 사전계산 테이블 워밍업 시작 (warehouse-wake)")
        import portal_refresh as _pr
        import main as _main
        # T_BRANDS 를 첫 번째로 ping — 이 쿼리 하나가 warehouse 를 깨우고
        # 커넥션 풀 슬롯 하나를 warm 상태로 유지시킨다.
        for _t in (_pr.T_BRANDS, _pr.T_DASH, _pr.T_BRAND_SUMMARY, _pr.T_BRAND_CUST, _pr.T_BRAND_MONTHLY):
            try:
                _t_ping = time.time()
                _main._safe_query(f"SELECT 1 FROM {_t} LIMIT 1", raw=True)
                _log.info(f"[warmup] {_t} ping ok ({time.time()-_t_ping:.2f}s)")
            except Exception as _te:
                _log.warning(f"[warmup] {_t} ping 실패: {_te}")
        _log.info("[warmup] 브랜드 리포트 사전계산 테이블 워밍업 완료")
    except Exception as e:
        _log.warning(f"[warmup] 브랜드 리포트 워밍업 실패: {e}")

    # ── (1.2) 커넥션 풀 병렬 예열 ──────────────────────────────
    #   Databricks Serverless SQL Warehouse 는 세션마다 다른 컴퓨트 인스턴스에
    #   라우팅될 수 있다. 위 (1) 은 커넥션 1개만 warm 시키므로, 두 번째 사용자가
    #   다른 세션을 요청하면 다시 콜드 스핀업 (15~30s) 겪는다.
    #   → DB_POOL_SIZE 만큼 병렬로 SELECT 실행해서 풀의 모든 슬롯을 warm 유지.
    try:
        _log.info("[warmup] 커넥션 풀 병렬 예열 시작")
        import portal_refresh as _pr
        import main as _main
        _pool_size = int(os.getenv("DB_POOL_SIZE", "5"))

        def _warm_slot(_idx: int) -> float:
            _t = time.time()
            _main._safe_query(f"SELECT {_idx} AS x FROM {_pr.T_DASH} LIMIT 1", raw=True)
            return time.time() - _t

        _t_pool = time.time()
        with ThreadPoolExecutor(max_workers=_pool_size) as _ex:
            _futures = [_ex.submit(_warm_slot, i) for i in range(_pool_size)]
            _slot_times = []
            for _f in as_completed(_futures):
                try:
                    _slot_times.append(_f.result())
                except Exception as _pe:
                    _log.warning(f"[warmup] pool slot 예열 실패: {_pe}")
        _log.info(
            f"[warmup] 커넥션 풀 병렬 예열 완료 ({_pool_size} slots, "
            f"total={time.time()-_t_pool:.2f}s, max_slot={max(_slot_times or [0]):.2f}s)"
        )
    except Exception as e:
        _log.warning(f"[warmup] 커넥션 풀 예열 실패: {e}")

    # ── (1.5) 결정타: T_BRANDS 를 한 번에 읽어 전 사용자 캐시 populate ──
    #   이렇게 하면 부팅 후 처음 로그인하는 어떤 사용자든 분포분석 첫 클릭이
    #   메모리 캐시 히트 → pick_s ≈ 0.00s 로 즉시 응답.
    try:
        _t_bulk = time.time()
        _n = _bulk_warm_brand_rows()
        _log.info(f"[warmup] T_BRANDS bulk cache 채움: {_n}명 in {time.time()-_t_bulk:.2f}s")
    except Exception as e:
        _log.warning(f"[warmup] T_BRANDS bulk cache 실패: {e}")

    # ── (2) 화이트리스트: 로그인 속도 개선 ────────────────────────
    try:
        _log.info("[warmup] 영업사원 화이트리스트 캐시 워밍업 시작")
        _employee_whitelist()
        _log.info("[warmup] 영업사원 화이트리스트 캐시 완료")
    except Exception as e:
        _log.warning(f"[warmup] 화이트리스트 실패: {e}")

    # ── (3) 관리자 대시보드: 관리자 접속 시 즉시 응답 ──────────────
    try:
        _log.info("[warmup] 관리자 대시보드 캐시 워밍업 시작")
        portal_admin_overview({})
        _log.info("[warmup] 관리자 대시보드 캐시 완료")
    except Exception as e:
        _log.warning(f"[warmup] 관리자 대시보드 실패: {e}")

    # ── (4) 사업부 기준 데이터 ────────────────────────────────────
    try:
        _log.info("[warmup] 사업부 기준 데이터 워밍업 시작")
        _division_latest_ym()
        _employee_whitelist()
        _log.info("[warmup] 사업부 기준 데이터 완료")
    except Exception as e:
        _log.warning(f"[warmup] 사업부 데이터 실패: {e}")


# ── Databricks SQL Warehouse Keepalive ──────────────────────────────
# Warehouse idle timeout(기본 10분) 전에 가벼운 쿼리를 계속 날려서 항상 warm 유지.
# 이걸 안 하면 첫 접속자마다 15~30초 콜드 스타트를 겪게 된다.
def _databricks_keepalive():
    import logging
    _log = logging.getLogger("portal_keepalive")
    interval_sec = int(os.getenv("DBX_KEEPALIVE_SEC", "480"))  # 기본 8분 (Warehouse idle 10분 이전 유지)
    # T_BRANDS bulk cache 재갱신 주기 (기본 30분) — 6h TTL 만료 전에 계속 채워둠
    bulk_refresh_sec = int(os.getenv("BULK_WARM_SEC", "1800"))
    _last_bulk = time.time()  # warmup 에서 이미 채웠으므로 지금 시각으로 시작
    # 첫 사이클: 부팅 warmup(30초) 완료 후 약 60초 시점에 실행 → 이후 interval_sec 간격
    time.sleep(60)
    while True:
        try:
            import portal_refresh as _pr
            import main as _main
            # 초경량 SELECT — 인덱스/파티션 필요 없고 캐시된 metadata 로 즉시 응답
            _t0 = time.time()
            _main._safe_query(f"SELECT 1 AS x FROM {_pr.T_DASH} LIMIT 1", raw=True)
            _elapsed = round(time.time() - _t0, 2)
            _log.info(f"[keepalive] ok ({_elapsed}s)")
            # bulk_refresh_sec 간격으로 T_BRANDS 캐시 재populate
            if time.time() - _last_bulk >= bulk_refresh_sec:
                try:
                    _t_b = time.time()
                    _n = _bulk_warm_brand_rows()
                    _log.info(f"[keepalive] T_BRANDS bulk cache 재갱신: {_n}명 in {time.time()-_t_b:.2f}s")
                    _last_bulk = time.time()
                except Exception as _be:
                    _log.warning(f"[keepalive] bulk cache 재갱신 실패: {_be}")
        except Exception as e:
            _log.warning(f"[keepalive] 실패 (다음 주기 재시도): {e}")
        time.sleep(interval_sec)


def _auto_refresh_scheduler():
    """6시간마다 사전계산 테이블 자동 재생성. 서버 시작 시 자동 실행."""
    import logging
    _log = logging.getLogger("portal_refresh_scheduler")
    # 첫 실행: 서버 기동 2분 후 (warmup 완료 대기)
    time.sleep(120)
    while True:
        try:
            _log.info("[scheduler] 사전계산 테이블 자동 refresh 시작")
            import portal_refresh
            result = portal_refresh.run_refresh(force=True)
            _log.info(f"[scheduler] refresh 완료: {result.get('status')} / {result.get('emp_count')}명 / {result.get('elapsed_sec')}s")
            # refresh 성공 시 T_BRANDS bulk cache 도 즉시 재갱신 (stale data 방지)
            if result.get("status") in ("ok", "success"):
                try:
                    _t_b = time.time()
                    _n = _bulk_warm_brand_rows()
                    _log.info(f"[scheduler] T_BRANDS bulk cache 재갱신: {_n}명 in {time.time()-_t_b:.2f}s")
                except Exception as _be:
                    _log.warning(f"[scheduler] bulk cache 재갱신 실패: {_be}")
        except Exception as e:
            _log.warning(f"[scheduler] refresh 실패 (6시간 후 재시도): {e}")
        time.sleep(6 * 3600)  # 6시간 대기


# ── 공지 API ──────────────────────────────────────────────────────────────

@router.get("/announcements-data")
async def announcements_data(request: Request):
    """활성 공지 JSON — 팝업 기간 포함 (대시보드 카드 + 팝업용)."""
    _require_user(request)
    # notice_posts 우선, 없으면 announcements fallback
    rows = portal_db.list_notice_posts(active_only=True)[0]
    popup_rows = portal_db.list_notice_active_for_popup()
    popup_ids = {r["id"] for r in popup_rows}
    return JSONResponse([
        {"id": r["id"], "badge": r["badge"], "title": r["title"],
         "content": r["content"] or "", "pinned": bool(r["pinned"]),
         "has_image": bool(r.get("image_data")),
         "image_data": (r.get("image_data") or "")[:65536],  # 최대 64KB thumb
         "image_mime": r.get("image_mime") or "",
         "popup_ok": r["id"] in popup_ids,
         "created_at": r["created_at"][:10],
         "url": f"/portal/board/notice/{r['id']}"}
        for r in rows
    ])


# ── 공지사항 게시판 (board/notice) ─────────────────────────────────────────

@router.get("/board/notice")
async def board_notice_list(request: Request, page: int = 1):
    user = _require_user(request)
    rows, total = portal_db.list_notice_posts(active_only=False, page=page, per_page=20)
    total_pages = max(1, (total + 19) // 20)
    return _render(request, "portal_board_notice.html",
                   posts=rows, total=total, total_pages=total_pages,
                   page=page, user=user)


@router.get("/board/notice/{post_id}")
async def board_notice_detail(request: Request, post_id: int):
    user = _require_user(request)
    post = portal_db.get_notice_post(post_id)
    if not post:
        return RedirectResponse("/portal/board/notice", status_code=303)
    comments = portal_db.list_notice_comments(post_id)
    return _render(request, "portal_board_notice_detail.html",
                   post=post, comments=comments, user=user)


@router.post("/board/notice/{post_id}/comment")
async def board_notice_comment(request: Request, post_id: int):
    user = _require_user(request)
    form = await _read_form(request)
    content = (form.get("content") or "").strip()
    if content:
        portal_db.create_notice_comment(
            post_id=post_id, emp_code=user["emp_code"],
            emp_name=user["name"], team=user["team"], content=content,
        )
    return RedirectResponse(f"/portal/board/notice/{post_id}", status_code=303)


@router.post("/board/notice/comment/{comment_id}/delete")
async def board_notice_comment_delete(request: Request, comment_id: int):
    user = _require_user(request)
    portal_db.delete_notice_comment(comment_id, user["emp_code"],
                                     is_admin=user.get("is_admin", False))
    referer = request.headers.get("referer", "/portal/board/notice")
    return RedirectResponse(referer, status_code=303)


# ── 공지사항 관리 (board/notice admin) ─────────────────────────────────────

@router.get("/board/notice/admin/write")
async def board_notice_write_page(request: Request):
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="관리자 전용")
    return _render(request, "portal_board_notice_write.html", post=None, user=user)


@router.get("/board/notice/{post_id}/edit")
async def board_notice_edit_page(request: Request, post_id: int):
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403)
    post = portal_db.get_notice_post(post_id)
    if not post:
        return RedirectResponse("/portal/board/notice", status_code=303)
    return _render(request, "portal_board_notice_write.html", post=post, user=user, edit_mode=True)


@router.post("/board/notice/admin/create")
async def board_notice_create(request: Request):
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403)
    form = await _read_form(request)
    badge       = (form.get("badge") or "공지").strip()
    title       = (form.get("title") or "").strip()
    content     = (form.get("content") or "").strip()
    popup_start = (form.get("popup_start") or "").strip()
    popup_end   = (form.get("popup_end") or "").strip()
    pinned      = form.get("pinned") == "1"
    image_data  = (form.get("image_data") or "").strip()   # base64 data URL
    image_mime  = (form.get("image_mime") or "").strip()
    if title and content:
        portal_db.create_notice_post(
            badge=badge, title=title, content=content,
            image_data=image_data, image_mime=image_mime,
            popup_start=popup_start, popup_end=popup_end,
            pinned=pinned, created_by=user["emp_code"],
        )
    return RedirectResponse("/portal/board/notice", status_code=303)


@router.post("/board/notice/{post_id}/update")
async def board_notice_update(request: Request, post_id: int):
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403)
    form = await _read_form(request)
    badge       = (form.get("badge") or "공지").strip()
    title       = (form.get("title") or "").strip()
    content     = (form.get("content") or "").strip()
    popup_start = (form.get("popup_start") or "").strip()
    popup_end   = (form.get("popup_end") or "").strip()
    pinned      = form.get("pinned") == "1"
    image_data  = (form.get("image_data") or "").strip()
    image_mime  = (form.get("image_mime") or "").strip()
    image_cleared = form.get("image_cleared", "0").strip()
    # 이미지 미변경 시 기존값 유지 (단, 명시적 삭제 시 빈값으로)
    if not image_data and image_cleared != "1":
        existing = portal_db.get_notice_post(post_id)
        if existing:
            image_data = existing.get("image_data") or ""
            image_mime = existing.get("image_mime") or ""
    if title and content:
        portal_db.update_notice_post(
            post_id, badge=badge, title=title, content=content,
            image_data=image_data, image_mime=image_mime,
            popup_start=popup_start, popup_end=popup_end, pinned=pinned,
        )
    return RedirectResponse(f"/portal/board/notice/{post_id}", status_code=303)


@router.post("/board/notice/{post_id}/toggle")
async def board_notice_toggle(request: Request, post_id: int):
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403)
    portal_db.toggle_notice_post(post_id)
    return RedirectResponse("/portal/board/notice", status_code=303)


@router.post("/board/notice/{post_id}/delete")
async def board_notice_delete(request: Request, post_id: int):
    user = _require_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403)
    portal_db.delete_notice_post(post_id)
    return RedirectResponse("/portal/board/notice", status_code=303)


# ── 기존 admin/announcements → board/notice 리다이렉트 ─────────────────────
@router.get("/admin/announcements")
async def admin_announcements_redirect(request: Request):
    _require_user(request)
    return RedirectResponse("/portal/board/notice", status_code=302)


# ── VOC 게시판 ──────────────────────────────────────────────────────────────

@router.get("/voc")
async def voc_list(request: Request, category: str = "", page: int = 1):
    user = _require_user(request)
    rows, total = portal_db.list_voc_posts(category=category, page=page, per_page=20)
    total_pages = max(1, (total + 19) // 20)
    return _render(request, "portal_voc.html",
                   posts=rows, total=total, total_pages=total_pages,
                   page=page, category=category, user=user)


@router.post("/voc/post")
async def voc_post_create(request: Request):
    user = _require_user(request)
    form = await _read_form(request)
    category = (form.get("category") or "플랫폼").strip()
    title    = (form.get("title") or "").strip()
    content  = (form.get("content") or "").strip()
    if not title or not content:
        return RedirectResponse("/portal/voc?error=empty", status_code=303)
    portal_db.create_voc_post(
        emp_code=user["emp_code"], emp_name=user["name"], team=user["team"],
        category=category, title=title, content=content,
    )
    return RedirectResponse("/portal/voc", status_code=303)


@router.get("/voc/{post_id}")
async def voc_detail(request: Request, post_id: int):
    user = _require_user(request)
    post = portal_db.get_voc_post(post_id)
    if not post:
        return RedirectResponse("/portal/voc", status_code=303)
    comments = portal_db.list_voc_comments(post_id)
    emp_code = user.get("emp_code", "")
    post_likes = portal_db.get_voc_likes("post", [post_id], emp_code)
    comment_likes = portal_db.get_voc_likes("comment", [c["id"] for c in comments], emp_code)
    return _render(request, "portal_voc_detail.html",
                   post=post, comments=comments, user=user,
                   post_likes=post_likes, comment_likes=comment_likes)


@router.post("/voc/{post_id}/like")
async def voc_post_like(request: Request, post_id: int):
    user = _require_user(request)
    liked, count = portal_db.toggle_voc_like("post", post_id, user["emp_code"])
    return JSONResponse({"liked": liked, "count": count})


@router.post("/voc/comment/{comment_id}/like")
async def voc_comment_like(request: Request, comment_id: int):
    user = _require_user(request)
    liked, count = portal_db.toggle_voc_like("comment", comment_id, user["emp_code"])
    return JSONResponse({"liked": liked, "count": count})


@router.post("/voc/{post_id}/comment")
async def voc_comment_create(request: Request, post_id: int):
    user = _require_user(request)
    form = await _read_form(request)
    content = (form.get("content") or "").strip()
    if content:
        portal_db.create_voc_comment(
            post_id=post_id, emp_code=user["emp_code"],
            emp_name=user["name"], team=user["team"], content=content,
        )
    return RedirectResponse(f"/portal/voc/{post_id}", status_code=303)


@router.post("/voc/{post_id}/like")
async def voc_post_like(request: Request, post_id: int):
    user = _require_user(request)
    liked, count = portal_db.toggle_voc_like("post", post_id, user["emp_code"])
    return JSONResponse({"liked": liked, "count": count})


@router.post("/voc/comment/{comment_id}/like")
async def voc_comment_like(request: Request, comment_id: int):
    user = _require_user(request)
    liked, count = portal_db.toggle_voc_like("comment", comment_id, user["emp_code"])
    return JSONResponse({"liked": liked, "count": count})


@router.post("/voc/{post_id}/delete")
async def voc_post_delete(request: Request, post_id: int):
    user = _require_user(request)
    portal_db.delete_voc_post(post_id, user["emp_code"], is_admin=user.get("is_admin", False))
    return RedirectResponse("/portal/voc", status_code=303)


@router.post("/voc/comment/{comment_id}/delete")
async def voc_comment_delete(request: Request, comment_id: int):
    user = _require_user(request)
    portal_db.delete_voc_comment(comment_id, user["emp_code"], is_admin=user.get("is_admin", False))
    # referer로 돌아가기
    referer = request.headers.get("referer", "/portal/voc")
    return RedirectResponse(referer, status_code=303)


# ── 백그라운드 스레드 기동 ────────────────
# workers=1 이 기본이지만 만약 -w N 으로 뜨더라도 아래 락이 리더 워커 하나만
# 아래 세 스레드를 돌리도록 보장한다. 리더가 아닌 워커는 요청 처리만 수행.
#
# 주의: warmup 은 **각 워커별 커넥션 풀 예열**을 위해 리더 여부와 무관하게
# 모두 실행하는 편이 콜드스타트 완화에 유리하다. 반면 keepalive/scheduler 는
# Databricks 자원과 Delta 커밋 충돌을 유발하므로 리더 하나만 실행한다.
threading.Thread(target=_warmup_cache, daemon=True, name="portal-warmup").start()

if _acquire_singleton_lock("keepalive"):
    threading.Thread(target=_databricks_keepalive, daemon=True, name="portal-dbx-keepalive").start()
else:
    logger.info("[boot] keepalive 스레드 스킵 (다른 워커가 리더)")

if _acquire_singleton_lock("refresh-scheduler"):
    threading.Thread(target=_auto_refresh_scheduler, daemon=True, name="portal-refresh-scheduler").start()
else:
    logger.info("[boot] refresh-scheduler 스레드 스킵 (다른 워커가 리더)")
