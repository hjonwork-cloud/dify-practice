# -*- coding: utf-8 -*-
"""고객 마케팅/광고 수신동의 현황 (Databricks) 조회 모듈.

원천 테이블: h_hmfo_fsi.gd_rst_ing.fdg_mktg_ad_consent_status_d
  컬럼: 고객코드 | 마케팅동의_yn | 광고동의_yn | 수신번호 | 등록일시 | update_date
  적재: 매일 08:00 1회 전체 덮어쓰기(overwrite)

원칙
  * DM 은 마케팅동의_yn, 광고동의_yn 이 '둘 다' Y 인 고객에게만 발송할 수 있다.
  * 안전 우선(fail closed): 테이블이 없거나 비어 있거나 조회에 실패하면 '동의 확인 불가' 로 보고 발송을 막는다.
  * 실패/빈 결과는 정상 결과로 캐시하지 않는다(60초 후 재시도). 직전 정상 값이 26시간 이내면 그것을 사용한다.
  * 고객코드는 소스마다 0-패딩 여부가 달라(T_MAIN 은 10자리 0패딩) 앞자리 0 을 제거한 키로 매칭한다.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

CONSENT_TABLE = "h_hmfo_fsi.gd_rst_ing.fdg_mktg_ad_consent_status_d"

_TTL_OK_SEC = 600            # 정상 조회 결과 캐시(10분) — 08:00 적재 직후/지연 적재도 곧 반영되도록 짧게
_RETRY_SEC = 60              # 실패/빈 결과 후 재시도 간격
_STALE_MAX_SEC = 26 * 3600   # 조회 실패 시 직전 정상 값을 허용하는 최대 경과시간(일 1회 적재 + 여유)

_YES = {"Y", "YES", "1", "TRUE", "T", "동의", "O"}

_lock = threading.Lock()
_state: dict[str, Any] = {
    "data": None,        # dict[str, dict] | None  (정상 조회 성공분)
    "loaded_at": 0.0,
    "next_try": 0.0,
    "error": "",
}


def norm_code(value: Any) -> str:
    """고객코드 정규화: 공백 제거 + 앞자리 0 제거."""
    return str(value or "").strip().lstrip("0")


def is_yes(value: Any) -> bool:
    return str(value or "").strip().upper() in _YES


def mask_phone(value: Any) -> str:
    """전화번호 마스킹 (가운데 자리). 예: 010-1234-5678 -> 010-****-5678"""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) < 8:
        return "*" * len(digits)
    head, tail = digits[:3], digits[-4:]
    return f"{head}-****-{tail}"


def _s(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _fetch() -> dict[str, dict]:
    """Databricks 에서 수신동의 현황을 읽어 {정규화 고객코드: entry} 로 반환. 실패 시 예외."""
    import main

    rows = main.run_query(
        f"""
        SELECT `고객코드`   AS customer_code,
               `마케팅동의_yn` AS marketing_yn,
               `광고동의_yn`   AS ad_yn,
               `수신번호`     AS phone,
               `등록일시`     AS reg_at,
               `update_date` AS updated_at
        FROM {CONSENT_TABLE}
        """,
        raw=True,
    )
    if not rows:
        raise RuntimeError("수신동의 테이블이 비어 있습니다(미적재 또는 적재 중).")

    out: dict[str, dict] = {}
    for r in rows:
        key = norm_code(r.get("customer_code"))
        if not key:
            continue
        entry = {
            "customer_code": _s(r.get("customer_code")),
            "marketing": is_yes(r.get("marketing_yn")),
            "ad": is_yes(r.get("ad_yn")),
            "phone": _s(r.get("phone")),
            "reg_at": _s(r.get("reg_at")),
            "updated_at": _s(r.get("updated_at")),
        }
        entry["consented"] = bool(entry["marketing"] and entry["ad"])
        prev = out.get(key)
        if prev is None:
            out[key] = entry
            continue
        # 같은 고객이 중복이면 최신(update_date, 등록일시) 행을 사용. 동률이면 보수적으로 AND.
        new_rank = (entry["updated_at"], entry["reg_at"])
        old_rank = (prev["updated_at"], prev["reg_at"])
        if new_rank > old_rank:
            out[key] = entry
        elif new_rank == old_rank:
            prev["marketing"] = prev["marketing"] and entry["marketing"]
            prev["ad"] = prev["ad"] and entry["ad"]
            prev["consented"] = bool(prev["marketing"] and prev["ad"])
    if not out:
        raise RuntimeError("수신동의 테이블에 유효한 고객코드가 없습니다.")
    return out


def get_consent(force_refresh: bool = False) -> tuple[dict[str, dict], dict]:
    """(consent_map, meta) 반환.

    meta = {available: bool, stale: bool, error: str, loaded_at: float}
    available=False 이면 consent_map 은 비어 있으며 DM 발송은 차단되어야 한다.
    """
    now = time.time()
    with _lock:
        data = _state["data"]
        age = now - _state["loaded_at"]
        if not force_refresh and data is not None and age < _TTL_OK_SEC:
            return data, _meta(True, False)
        if not force_refresh and now < _state["next_try"]:
            return _fallback(now)
        try:
            data = _fetch()
        except Exception as e:  # 테이블 없음/권한/네트워크/빈 결과 등
            _state["error"] = f"{type(e).__name__}: {e}"[:300]
            _state["next_try"] = now + _RETRY_SEC
            logger.warning("[consent] 수신동의 조회 실패 → 캐시하지 않음: %s", _state["error"])
            return _fallback(now)
        _state["data"] = data
        _state["loaded_at"] = now
        _state["next_try"] = 0.0
        _state["error"] = ""
        return data, _meta(True, False)


def _fallback(now: float) -> tuple[dict[str, dict], dict]:
    data = _state["data"]
    if data is not None and now - _state["loaded_at"] <= _STALE_MAX_SEC:
        return data, _meta(True, True)
    return {}, _meta(False, False)


def _meta(available: bool, stale: bool) -> dict:
    return {
        "available": available,
        "stale": stale,
        "error": _state["error"],
        "loaded_at": _state["loaded_at"],
    }


def phone_digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def get_entry(customer_code: str) -> dict | None:
    """동의 테이블의 고객 1건 (없거나 조회 불가면 None)."""
    cmap, meta = get_consent()
    if not meta["available"]:
        return None
    return cmap.get(norm_code(customer_code))


def check_send(customer_code: str, phone: str = "") -> tuple[bool, str]:
    """DM 발송 가능 여부. (가능, '') 또는 (불가, 사유).

    phone 이 주어지면(화면에서 넘어온 수신번호) 동의 테이블에 등록된 수신번호와 일치해야 한다.
    수신번호는 변경할 수 없으며, 비어 있으면 서버가 동의 테이블의 번호를 사용한다."""
    cmap, meta = get_consent()
    if not meta["available"]:
        return False, "고객 수신동의 현황을 확인할 수 없어 DM을 발송할 수 없습니다. 잠시 후 다시 시도해주세요."
    entry = cmap.get(norm_code(customer_code))
    if entry is None:
        return False, "수신동의 정보가 없는 고객입니다. DM을 발송할 수 없습니다."
    if not entry["consented"]:
        return False, "마케팅·광고 수신동의가 모두 완료되지 않은 고객입니다. DM을 발송할 수 없습니다."
    reg = phone_digits(entry["phone"])
    if len(reg) < 9:
        return False, "동의 테이블에 유효한 수신번호가 없어 DM을 발송할 수 없습니다."
    given = phone_digits(phone)
    if given and given != reg:
        return False, "수신번호는 동의 고객에 등록된 번호로만 발송할 수 있으며 변경할 수 없습니다."
    return True, ""


# ───────────────────────── 고객 → 담당 영업사원/팀 (고객마스터 기준) ─────────────────────────
_OWNER_TTL_SEC = 1800
_owner_lock = threading.Lock()
_owner_state: dict[str, Any] = {"data": None, "loaded_at": 0.0, "next_try": 0.0}


def _fetch_owners() -> dict[str, dict]:
    """동의 테이블 고객들의 담당 영업사원/팀을 고객마스터(사원번호·영업사원명·부서명)에서 가져온다.
    고객마스터는 고객당 여러 행(이력)일 수 있어 삭제표시 없는 최신 행 1건만 사용한다."""
    import main

    rows = main.run_query(
        f"""
        WITH c AS (SELECT DISTINCT TRIM(LEADING '0' FROM `고객코드`) AS k FROM {CONSENT_TABLE}),
        ranked AS (
            SELECT TRIM(LEADING '0' FROM m.`고객코드`) AS k,
                   m.`고객명`     AS cust_name,
                   m.`사원번호`   AS emp_code,
                   m.`영업사원명` AS emp_name,
                   m.`부서명`     AS team,
                   ROW_NUMBER() OVER (
                       PARTITION BY TRIM(LEADING '0' FROM m.`고객코드`)
                       ORDER BY CASE WHEN COALESCE(m.`LOEVM`, '') = '' THEN 0 ELSE 1 END,
                                m.`집계수행일자` DESC, m.`update_date` DESC
                   ) AS rn
            FROM {main.T_CUSTOMER_MASTER} m
            JOIN c ON TRIM(LEADING '0' FROM m.`고객코드`) = c.k
        )
        SELECT k, cust_name, emp_code, emp_name, team FROM ranked WHERE rn = 1
        """,
        raw=True,
    )
    out: dict[str, dict] = {}
    for r in rows or []:
        key = norm_code(r.get("k"))
        if not key:
            continue
        out[key] = {
            "customer_name": _s(r.get("cust_name")),
            "emp_code": _s(r.get("emp_code")),
            "emp_name": _s(r.get("emp_name")).replace(" ", ""),
            "team": _s(r.get("team")),
        }
    if not out:
        raise RuntimeError("고객마스터에서 담당자 정보를 찾지 못했습니다.")
    return out


def get_owners() -> tuple[dict[str, dict], bool]:
    """({정규화 고객코드: {customer_name, emp_code, emp_name, team}}, 조회 성공 여부).
    실패/빈 결과는 캐시하지 않고 60초 후 재시도, 직전 정상 값이 있으면 그것을 사용한다."""
    now = time.time()
    with _owner_lock:
        data = _owner_state["data"]
        if data is not None and now - _owner_state["loaded_at"] < _OWNER_TTL_SEC:
            return data, True
        if now < _owner_state["next_try"]:
            return (data or {}), data is not None
        try:
            data = _fetch_owners()
        except Exception as e:
            _owner_state["next_try"] = now + _RETRY_SEC
            logger.warning("[consent] 고객마스터 담당자 조회 실패 → 캐시하지 않음: %s", e)
            old = _owner_state["data"]
            return (old or {}), old is not None
        _owner_state.update({"data": data, "loaded_at": now, "next_try": 0.0})
        return data, True


def reset_for_test() -> None:
    with _lock:
        _state.update({"data": None, "loaded_at": 0.0, "next_try": 0.0, "error": ""})
    with _owner_lock:
        _owner_state.update({"data": None, "loaded_at": 0.0, "next_try": 0.0})
