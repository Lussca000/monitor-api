import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import ServiceLease


PROCESS_OWNER_ID = uuid.uuid4().hex


def acquire_lease(
    db: Session,
    name: str,
    duration_seconds: int,
    owner_id: str = PROCESS_OWNER_ID,
) -> bool:
    """Atomically acquire or renew a database-backed service lease."""
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=duration_seconds)

    updated = db.execute(
        update(ServiceLease)
        .where(
            ServiceLease.name == name,
            or_(
                ServiceLease.owner_id == owner_id,
                ServiceLease.expires_at < now,
            ),
        )
        .values(owner_id=owner_id, expires_at=expires_at)
    ).rowcount
    if updated == 1:
        db.commit()
        return True

    if db.get(ServiceLease, name) is not None:
        db.rollback()
        return False

    try:
        db.add(ServiceLease(name=name, owner_id=owner_id, expires_at=expires_at))
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def release_lease(
    db: Session,
    name: str,
    owner_id: str = PROCESS_OWNER_ID,
) -> None:
    db.query(ServiceLease).filter(
        ServiceLease.name == name,
        ServiceLease.owner_id == owner_id,
    ).delete(synchronize_session=False)
    db.commit()
