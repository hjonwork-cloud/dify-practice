"""AI 영업지원 챗봇/세일즈 액션 플랫폼 공통 접근제어."""
from __future__ import annotations

import json
import os
import time
from datetime import date, datetime
from pathlib import Path


AUTH_DEPT = "외식식재사업부"
ADMIN_EMP_CODE = "20210054"
ADMIN_EMP_NAME = "최희조"
ADMIN_TEAM = AUTH_DEPT

# 이 팀/파트 소속 사원은 전체 사업부 조회 가능 (readonly_all 롤)
# 신규개발파트: 개발/기획 담당자, 외식식재사업부(팀명 그대로): 사업부 관리직
FULL_SCOPE_TEAMS: set[str] = {"신규개발파트", "외식식재사업부"}

# 포털 로그인 허용 소속: 외식식재사업부(신규개발파트, 외식1·2·3팀, 영남지점, 외식식재사업부).
# 사용자 관리(/admin/users)에서 '등록' 상태이면서 소속이 이 집합에 속해야만 로그인할 수 있다.
PORTAL_LOGIN_TEAMS: frozenset[str] = frozenset(
    {"외식1팀", "외식2팀", "외식3팀", "신규개발파트", "영남지점", "외식식재사업부"}
)
# 관리자가 소속으로 지정할 수 있는 '로그인 불가' 소속
EXCLUDED_TEAMS: tuple[str, ...] = ("영업외부서", "퇴사")

DATA_DIR = Path(os.getenv("CHATBOT_DATA_DIR", os.getenv("DATA_DIR", r"E:\data\chatbot")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
BETA_TESTERS_FILE = DATA_DIR / "_beta_testers.json"

# 2026-08-03 00:00부터 외식식재사업부 전체 오픈.
OPEN_DATE = date.fromisoformat(os.getenv("SALES_AI_OPEN_DATE", "2026-08-03"))

# 베타테스터 10명 확정 전 기본 운영 안전장치: 관리자와 기존 대표 테스트 계정만 허용.
_SEED_BETA_TESTERS: dict[str, dict] = {
    ADMIN_EMP_CODE: {"name": ADMIN_EMP_NAME, "team": ADMIN_TEAM, "role": "admin"},
    "20230720": {"name": "이충규", "team": "외식3팀", "role": "beta"},
    "20250629": {"name": "서용산", "team": "신규개발파트", "role": "beta"},
    "20151017": {"name": "서경일", "team": "신규개발파트", "role": "beta"},
}


def _today() -> date:
    raw = os.getenv("SALES_AI_TODAY", "").strip()
    if raw:
        return date.fromisoformat(raw)
    return datetime.now().date()


def beta_gate_active() -> bool:
    """True면 베타테스터/관리자만 접근 가능."""
    return _today() < OPEN_DATE


def _read_json(path: Path, default):
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            return data if data else default
    except (OSError, ValueError):
        return default
    return default


def _write_json(path: Path, data) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass  # 쓰기 실패 시 무시 (읽기 전용 환경 대응)


def load_beta_testers() -> dict[str, dict]:
    """베타테스터 목록. {emp_code: {name, team, role}}"""
    data = _read_json(BETA_TESTERS_FILE, None)
    if data is None:
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        data = {emp: {**info, "added_at": now} for emp, info in _SEED_BETA_TESTERS.items()}
        _write_json(BETA_TESTERS_FILE, data)
    env_codes = [x.strip() for x in os.getenv("SALES_AI_BETA_EMP_CODES", "").split(",") if x.strip()]
    for code in env_codes:
        data.setdefault(code, {"name": "", "team": "", "role": "beta", "added_at": "env"})
    data.setdefault(ADMIN_EMP_CODE, {"name": ADMIN_EMP_NAME, "team": ADMIN_TEAM, "role": "admin", "added_at": "seed"})
    # 항상 seed 항목이 누락 없이 유지되도록 보장
    # team이 비어있는 경우에만 seed team 적용 (관리자가 변경한 팀은 유지)
    for _emp, _info in _SEED_BETA_TESTERS.items():
        if _emp in data:
            if not data[_emp].get("team"):  # team이 비어있을 때만 seed 값으로 채움
                data[_emp]["team"] = _info["team"]
        else:
            data[_emp] = {**_info, "added_at": "seed"}
    return data


def is_admin_emp(emp_code: str) -> bool:
    return str(emp_code or "").strip() == ADMIN_EMP_CODE


# ── 조회범위(권한) 개별 설정 ───────────────────────────────────────────────
# 사용자별로 소속(팀)과 무관하게 조회 범위를 지정한다.
#   all  : 본사(사업부) 전체 조회 — 조회 전용(readonly_all)
#   team : 지정한 팀 전체 조회(팀장 권한)
#   self : 본인 담당 고객만
#   default : 개별 설정 없음(소속 기준 기본 규칙)  ← 아래 기본값을 덮어쓸 때도 사용
# 접근 차단(퇴사 등)은 기존 블랙리스트(main._load_blacklist)로 처리한다.
SCOPE_OVERRIDES_FILE = DATA_DIR / "_scope_overrides.json"
SCOPE_CHOICES = ("all", "team", "self", "default")

# 코드에 고정된 기본 설정 (파일 설정이 있으면 파일이 우선)
_DEFAULT_SCOPE_OVERRIDES: dict[str, dict] = {
    "20210727": {"scope": "all", "team": "", "note": "신해민 대리 — 사업부 소속(2026-12-03)",
                 "updated_by": "seed", "updated_at": "2026-12-03"},
}
_scope_cache: dict = {"mtime": None, "data": None}


def load_scope_overrides() -> dict[str, dict]:
    """{emp_code: {scope, team, note, updated_by, updated_at}} — 파일 변경 시에만 다시 읽는다."""
    try:
        mtime = SCOPE_OVERRIDES_FILE.stat().st_mtime if SCOPE_OVERRIDES_FILE.exists() else None
    except OSError:
        mtime = None
    if _scope_cache["data"] is not None and _scope_cache["mtime"] == mtime:
        return _scope_cache["data"]
    stored = _read_json(SCOPE_OVERRIDES_FILE, {})
    data: dict[str, dict] = {k: dict(v) for k, v in _DEFAULT_SCOPE_OVERRIDES.items()}
    if isinstance(stored, dict):
        for k, v in stored.items():
            if isinstance(v, dict) and v.get("scope") in SCOPE_CHOICES:
                data[str(k).strip()] = v
    _scope_cache["mtime"] = mtime
    _scope_cache["data"] = data
    return data


def get_scope_override(emp_code: str) -> dict | None:
    """유효한 개별 설정(all/team/self)만 반환. 없거나 default 면 None."""
    ov = load_scope_overrides().get(str(emp_code or "").strip())
    if ov and ov.get("scope") in ("all", "team", "self"):
        return ov
    return None


def set_scope_override(emp_code: str, scope: str, team: str = "", updated_by: str = "", note: str = "") -> bool:
    emp = str(emp_code or "").strip()
    if scope not in SCOPE_CHOICES:
        raise ValueError("invalid scope")
    stored = _read_json(SCOPE_OVERRIDES_FILE, {})
    if not isinstance(stored, dict):
        stored = {}
    stored[emp] = {
        "scope": scope, "team": team if scope == "team" else "", "note": note,
        "updated_by": updated_by, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _write_json(SCOPE_OVERRIDES_FILE, stored)
    _scope_cache["data"] = None  # 즉시 반영
    return load_scope_overrides().get(emp, {}).get("scope") == scope  # 저장 확인


def beta_access_allowed(emp_code: str) -> bool:
    """8/3 전에는 베타테스터와 관리자만, 8/3부터는 상위 화이트리스트 정책에 위임."""
    code = str(emp_code or "").strip()
    if not code:
        return False
    if not beta_gate_active():
        return True
    return is_admin_emp(code) or code in load_beta_testers()


def beta_denied_message(service_name: str = "AI 영업지원 서비스") -> str:
    return (
        f"현재 {service_name}는 베타테스트 기간으로,\n"
        "선정된 베타테스터만 이용 가능합니다.\n\n"
        "전체 오픈은 2026년 8월 3일부터 예정되어 있습니다."
    )
