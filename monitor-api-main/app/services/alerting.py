import logging
import time
from datetime import datetime

import httpx
from sqlalchemy.orm import Session

from app.core.network_security import (
    UnsafeTargetError,
    create_pinned_transport,
    ensure_public_http_url,
    safe_url_for_log,
)
from app.db.models import Monitor, MonitorCheck
from app.schemas.monitor import MonitorCheckResult


logger = logging.getLogger(__name__)

WEBHOOK_TIMEOUT_SECONDS = 5
WEBHOOK_MAX_ATTEMPTS = 3
# Wait before attempt 2 and attempt 3, in seconds.
WEBHOOK_RETRY_BACKOFF_SECONDS = (1, 2)


def get_last_check_success(db: Session, monitor_id: int) -> bool | None:
    """Return the success flag of the most recent check, or None if there is none.

    Ordered by checked_at and then id, because SQLite stores checked_at with
    1-second resolution and several checks can share the same value.
    """
    return (
        db.query(MonitorCheck.success)
        .filter(MonitorCheck.monitor_id == monitor_id)
        .order_by(MonitorCheck.checked_at.desc(), MonitorCheck.id.desc())
        .limit(1)
        .scalar()
    )


def build_webhook_payload(
    event: str,
    monitor: Monitor,
    result: MonitorCheckResult,
    checked_at: datetime,
) -> dict:
    return {
        "event": event,
        "monitor_id": monitor.id,
        "monitor_name": monitor.name,
        "url": monitor.url,
        "checked_at": checked_at.isoformat(),
        "status_code": result.status_code,
        "error_type": result.error_type,
    }


def _post_webhook(url: str, json: dict, timeout: int, headers: dict | None = None):
    """POST through a DNS-pinned transport and discard the response body."""
    transport = create_pinned_transport(url)
    with httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        transport=transport,
        trust_env=False,
    ) as client:
        request = client.build_request("POST", url, json=json, headers=headers)
        response = client.send(request, stream=True)
        try:
            return httpx.Response(response.status_code, headers=response.headers)
        finally:
            response.close()


def _is_retryable_status(status_code: int) -> bool:
    return status_code >= 500 or status_code == 429


def deliver_webhook(
    webhook_url: str,
    payload: dict,
    monitor_id: int,
    event_id: int | None = None,
) -> bool:
    """POST an already built payload, retrying transient failures.

    - 2xx: delivered.
    - 5xx, 429, timeout or network error: retried up to WEBHOOK_MAX_ATTEMPTS.
    - Other 4xx: rejected by the receiver, not retried.

    Never raises: a webhook failure must not interrupt a check. Takes plain
    values instead of ORM objects so it is safe to run in another thread or
    in a background task after the DB session is closed.
    """
    log_context = {
        "monitor_id": monitor_id,
        "webhook_event": payload.get("event"),
        "webhook_url": safe_url_for_log(webhook_url),
        "webhook_event_id": event_id,
    }

    for attempt in range(1, WEBHOOK_MAX_ATTEMPTS + 1):
        if attempt > 1:
            time.sleep(WEBHOOK_RETRY_BACKOFF_SECONDS[attempt - 2])

        try:
            ensure_public_http_url(webhook_url)
            headers = {"X-HushMonitor-Event-ID": str(event_id)} if event_id else None
            response = _post_webhook(
                webhook_url,
                json=payload,
                headers=headers,
                timeout=WEBHOOK_TIMEOUT_SECONDS,
            )
        except UnsafeTargetError as exc:
            logger.warning(
                "Webhook target blocked",
                extra={
                    "event": "webhook_blocked_target",
                    "attempt": attempt,
                    "error": str(exc),
                    **log_context,
                },
            )
            return False
        except httpx.TimeoutException:
            logger.warning(
                "Webhook timed out",
                extra={"event": "webhook_timeout", "attempt": attempt, **log_context},
            )
            continue
        except httpx.RequestError as exc:
            logger.warning(
                "Webhook request failed",
                extra={
                    "event": "webhook_error",
                    "attempt": attempt,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    **log_context,
                },
            )
            continue
        except Exception as exc:  # noqa: BLE001 - must never break the caller
            logger.exception(
                "Unexpected webhook error",
                extra={
                    "event": "webhook_error",
                    "attempt": attempt,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    **log_context,
                },
            )
            return False

        if response.is_success:
            logger.info(
                "Webhook delivered",
                extra={
                    "event": "webhook_delivered",
                    "attempt": attempt,
                    "status_code": response.status_code,
                    **log_context,
                },
            )
            return True

        logger.warning(
            "Webhook rejected by receiver",
            extra={
                "event": "webhook_rejected",
                "attempt": attempt,
                "status_code": response.status_code,
                **log_context,
            },
        )
        if not _is_retryable_status(response.status_code):
            return False

    logger.error(
        "Webhook delivery failed after all attempts",
        extra={"event": "webhook_failed", "attempts": WEBHOOK_MAX_ATTEMPTS, **log_context},
    )
    return False


def send_webhook(
    event: str,
    monitor: Monitor,
    result: MonitorCheckResult,
    checked_at: datetime,
) -> bool:
    """Build the alert payload and deliver it to the monitor's webhook_url.

    Returns True when the receiver answered 2xx. Without webhook_url it does
    nothing and returns False.
    """
    if not monitor.webhook_url:
        return False

    payload = build_webhook_payload(event, monitor, result, checked_at)
    return deliver_webhook(monitor.webhook_url, payload, monitor.id)


def resolve_alert_event(previous_success: bool | None, current_success: bool) -> str | None:
    """Return the alert event name for a state transition, or None if no alert is needed.

    previous_success=None means the monitor has never been checked before.
    A first-ever failing check fires monitor.down so the user is notified immediately.
    """
    if previous_success is None:
        return "monitor.down" if not current_success else None
    if previous_success and not current_success:
        return "monitor.down"
    if not previous_success and current_success:
        return "monitor.recovered"
    return None
