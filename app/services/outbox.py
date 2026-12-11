import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, update

from app.core.config import settings
from app.db.database import SessionLocal
from app.db.models import WebhookEvent
from app.services.alerting import deliver_webhook


logger = logging.getLogger(__name__)
CLAIM_SECONDS = 300


def _claim_events(
    limit: int,
    event_id: int | None = None,
    session_factory=SessionLocal,
) -> list[tuple[int, str]]:
    db = session_factory()
    now = datetime.now(timezone.utc)
    claim_expires_at = now + timedelta(seconds=CLAIM_SECONDS)
    claimed: list[tuple[int, str]] = []
    try:
        available = or_(
            WebhookEvent.status == "pending",
            and_(
                WebhookEvent.status == "processing",
                WebhookEvent.claim_expires_at < now,
            ),
        )
        query = db.query(WebhookEvent.id).filter(available)
        if event_id is not None:
            query = query.filter(WebhookEvent.id == event_id)
        candidate_ids = [
            row[0] for row in query.order_by(WebhookEvent.id).limit(limit).all()
        ]
        for candidate_id in candidate_ids:
            claim_token = uuid.uuid4().hex
            claimed_rows = db.execute(
                update(WebhookEvent)
                .where(WebhookEvent.id == candidate_id, available)
                .values(
                    status="processing",
                    claim_token=claim_token,
                    claim_expires_at=claim_expires_at,
                )
            ).rowcount
            if claimed_rows == 1:
                claimed.append((candidate_id, claim_token))
        db.commit()
        return claimed
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _deliver_claimed_event(
    event_id: int,
    claim_token: str,
    session_factory=SessionLocal,
) -> bool:
    db = session_factory()
    try:
        event = (
            db.query(WebhookEvent)
            .filter(
                WebhookEvent.id == event_id,
                WebhookEvent.status == "processing",
                WebhookEvent.claim_token == claim_token,
            )
            .one_or_none()
        )
        if event is None:
            return False
        delivered = deliver_webhook(
            event.webhook_url,
            json.loads(event.payload_json),
            event.monitor_id,
            event_id=event.id,
        )
        event.status = "delivered" if delivered else "failed"
        event.attempts += 1
        event.finished_at = datetime.now(timezone.utc)
        event.claim_token = None
        event.claim_expires_at = None
        db.commit()
        return delivered
    except Exception:
        db.rollback()
        logger.exception(
            "Outbox event delivery crashed",
            extra={"event": "outbox_delivery_error", "webhook_event_id": event_id},
        )
        return False
    finally:
        db.close()


def deliver_webhook_event(event_id: int) -> bool:
    """Claim and deliver one event, typically from a manual-check background task."""
    claimed = _claim_events(limit=1, event_id=event_id)
    if not claimed:
        return False
    return _deliver_claimed_event(*claimed[0])


def deliver_pending_webhooks(limit: int | None = None, session_factory=SessionLocal) -> int:
    """Deliver persisted events, including events left pending after a crash."""
    claimed = _claim_events(
        limit=limit or settings.cleanup_batch_size,
        session_factory=session_factory,
    )
    if not claimed:
        return 0
    with ThreadPoolExecutor(max_workers=settings.scheduler_max_workers) as executor:
        list(
            executor.map(
                lambda item: _deliver_claimed_event(*item, session_factory=session_factory),
                claimed,
            )
        )
    return len(claimed)
