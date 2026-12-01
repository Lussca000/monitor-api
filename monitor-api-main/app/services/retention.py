import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_

from app.core.config import settings
from app.db.database import SessionLocal
from app.db.models import MonitorCheck, RefreshToken, WebhookEvent
from app.services.leases import acquire_lease


logger = logging.getLogger(__name__)
RETENTION_LEASE_NAME = "retention_cleanup"
RETENTION_LEASE_SECONDS = 3600


def _delete_in_batches(db, model, condition) -> int:
    deleted_total = 0
    for _ in range(settings.cleanup_max_batches):
        ids = [
            row[0]
            for row in db.query(model.id)
            .filter(condition)
            .order_by(model.id)
            .limit(settings.cleanup_batch_size)
            .all()
        ]
        if not ids:
            break
        deleted = (
            db.query(model)
            .filter(model.id.in_(ids))
            .delete(synchronize_session=False)
        )
        db.commit()
        deleted_total += deleted
        if len(ids) < settings.cleanup_batch_size:
            break
    return deleted_total


def run_retention_cleanup(now: datetime | None = None) -> dict[str, int]:
    """Delete old checks, stale auth records and completed outbox events in batches."""
    db = SessionLocal()
    try:
        if not acquire_lease(db, RETENTION_LEASE_NAME, RETENTION_LEASE_SECONDS):
            return {"monitor_checks": 0, "refresh_tokens": 0, "webhook_events": 0}

        current_time = now or datetime.now(timezone.utc)
        check_cutoff = current_time - timedelta(days=settings.check_retention_days)
        security_cutoff = current_time - timedelta(days=settings.security_record_retention_days)
        webhook_cutoff = current_time - timedelta(days=settings.webhook_event_retention_days)

        counts = {
            "monitor_checks": _delete_in_batches(
                db, MonitorCheck, MonitorCheck.checked_at < check_cutoff
            ),
            "refresh_tokens": _delete_in_batches(
                db,
                RefreshToken,
                or_(
                    RefreshToken.expires_at < security_cutoff,
                    and_(
                        RefreshToken.revoked_at.is_not(None),
                        RefreshToken.revoked_at < security_cutoff,
                    ),
                ),
            ),
            "webhook_events": _delete_in_batches(
                db,
                WebhookEvent,
                and_(
                    WebhookEvent.status.in_(("delivered", "failed")),
                    WebhookEvent.finished_at < webhook_cutoff,
                ),
            ),
        }
        logger.info(
            "Retention cleanup completed",
            extra={"event": "retention_cleanup_completed", **counts},
        )
        return counts
    except Exception:
        db.rollback()
        logger.exception(
            "Retention cleanup failed",
            extra={"event": "retention_cleanup_error"},
        )
        raise
    finally:
        db.close()
