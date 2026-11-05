"""Admin settings per project: shipped defaults plus versioned overrides (PLAN.md §3.2)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from ..db.base import utcnow
from ..db.models import Setting, SettingVersion
from ..db.scoped import new_scoped, scoped_query
from ..defaults import default_settings, is_known_key

MAX_SETTING_BYTES = 64 * 1024


class UnknownSetting(KeyError):
    pass


class SettingTooLarge(ValueError):
    pass


class SettingTypeMismatch(ValueError):
    pass


def _same_kind(value: Any, default: Any) -> bool:
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, type(default))


def effective_settings(session: Session, project_id: int) -> list[dict[str, Any]]:
    overrides = {row.key: row for row in scoped_query(session, Setting, project_id).all()}
    out = []
    for key, default in default_settings().items():
        row = overrides.get(key)
        out.append({
            "key": key,
            "value": row.value if row is not None else default,
            "default": default,
            "is_default": row is None,
            "version": row.version if row is not None else 0,
            "updated_by": row.updated_by if row is not None else None,
            "updated_at": row.updated_at.isoformat() if row is not None else None,
        })
    return out


def set_setting(session: Session, project_id: int, key: str, value: Any, user_id: int) -> dict[str, Any]:
    """Write an override and its history row. Caller commits."""
    import json
    if not is_known_key(key):
        raise UnknownSetting(key)
    if len(json.dumps(value)) > MAX_SETTING_BYTES:
        raise SettingTooLarge(key)
    if not _same_kind(value, default_settings()[key]):
        raise SettingTypeMismatch(key)
    now = utcnow()
    row = scoped_query(session, Setting, project_id, Setting.key == key).one_or_none()
    if row is None:
        row = new_scoped(Setting, project_id, key=key, value=value, version=1, updated_by=user_id, updated_at=now)
        session.add(row)
    else:
        row.value = value
        row.version += 1
        row.updated_by = user_id
        row.updated_at = now
    session.flush()
    session.add(new_scoped(SettingVersion, project_id, key=key, version=row.version, value=value,
                           updated_by=user_id, updated_at=now))
    return {"key": key, "value": value, "version": row.version, "is_default": False}


def reset_setting(session: Session, project_id: int, key: str, user_id: int) -> None:
    if not is_known_key(key):
        raise UnknownSetting(key)
    row = scoped_query(session, Setting, project_id, Setting.key == key).one_or_none()
    if row is not None:
        session.add(new_scoped(SettingVersion, project_id, key=key, version=row.version + 1,
                               value=default_settings()[key], updated_by=user_id, updated_at=utcnow()))
        session.delete(row)
