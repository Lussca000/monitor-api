import json
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.db.models import Monitor, MonitorCheck, WebhookEvent
from app.schemas.monitor import MonitorCheckResult
from app.services.alerting import build_webhook_payload, resolve_alert_event


MAX_STATE_UPDATE_RETRIES = 5


def record_check_result(
    db: Session,
    monitor: Monitor,
    result: MonitorCheckResult,
    checked_at: datetime,
) -> tuple[MonitorCheck, WebhookEvent | None]:
    """Persist a check and its alert event atomically.

    The conditional monitor update serializes state transitions. Concurrent
    manual/scheduled checks cannot both claim the same transition.
    """
    event_name: str | None = None

    for _ in range(MAX_STATE_UPDATE_RETRIES):
        state = (
            db.query(Monitor.last_success, Monitor.state_version)
            .filter(Monitor.id == monitor.id)
            .one_or_none()
        )
        if state is None:
            raise ValueError("Monitor no longer exists")

        previous_success, state_version = state
        updated = db.execute(
            update(Monitor)
            .where(Monitor.id == monitor.id, Monitor.state_version == state_version)
            .values(last_success=result.success, state_version=state_version + 1)
        )
        if updated.rowcount == 1:
            event_name = resolve_alert_event(previous_success, result.success)
            break
        db.expire_all()
    else:
        raise RuntimeError("Could not serialize monitor state transition")

    monitor_check = MonitorCheck(
        monitor_id=monitor.id,
        checked_at=checked_at,
        **result.model_dump(),
    )
    db.add(monitor_check)

    webhook_event = None
    if event_name and monitor.webhook_url:
        payload = build_webhook_payload(event_name, monitor, result, checked_at)
        webhook_event = WebhookEvent(
            monitor_id=monitor.id,
            event=event_name,
            webhook_url=monitor.webhook_url,
            payload_json=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
        db.add(webhook_event)

    db.commit()
    db.refresh(monitor_check)
    if webhook_event is not None:
        db.refresh(webhook_event)
    return monitor_check, webhook_event
