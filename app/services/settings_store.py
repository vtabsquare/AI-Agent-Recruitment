"""system_settings (runtime switches such as the outbound kill switch) and integration_state."""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.db.models import IntegrationState, SystemSetting, utcnow

OUTBOUND_PAUSED = "outbound_email_paused"


def get_setting(s: Session, key: str, default: Any = None) -> Any:
    row = s.get(SystemSetting, key)
    return row.value.get("v", default) if row else default


def set_setting(s: Session, key: str, value: Any, updated_by: str = "operator") -> None:
    row = s.get(SystemSetting, key)
    if row:
        row.value = {"v": value}
        row.updated_by = updated_by
        row.updated_at = utcnow()
    else:
        s.add(SystemSetting(key=key, value={"v": value}, updated_by=updated_by))
    s.flush()


def get_state(s: Session, key: str) -> dict:
    row = s.get(IntegrationState, key)
    return dict(row.value) if row else {}


def set_state(s: Session, key: str, value: dict) -> None:
    row = s.get(IntegrationState, key)
    if row:
        row.value = value
        row.updated_at = utcnow()
    else:
        s.add(IntegrationState(key=key, value=value))
    s.flush()
