import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import get_current_user
from app.db.database import get_db
from app.db.models import Monitor, MonitorCheck, User
from app.schemas.monitor import (
    MonitorCheckListResponse,
    MonitorCheckResponse,
    MonitorCreate,
    MonitorListResponse,
    MonitorResponse,
    MonitorStatsResponse,
    MonitorUpdate,
)
from app.services.check_persistence import record_check_result
from app.services.checker import MAX_REDIRECTS, check_monitor
from app.services.leases import acquire_lease, release_lease
from app.services.outbox import deliver_webhook_event


router = APIRouter(prefix="/monitors", tags=["monitors"])


@router.get("", response_model=MonitorListResponse)
def list_monitors(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MonitorListResponse:
    """List monitors for the current user (paginated)."""
    query = db.query(Monitor).filter(Monitor.user_id == current_user.id)
    total = query.count()
    monitors = (
        query
        .order_by(Monitor.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return MonitorListResponse(items=monitors, page=page, page_size=page_size, total=total)


@router.get("/{monitor_id}", response_model=MonitorResponse)
def get_monitor(
    monitor_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Monitor:
    """Get a monitor by ID (must belong to current user)."""
    monitor = db.get(Monitor, monitor_id)
    if monitor is None or monitor.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Monitor not found")
    return monitor


@router.post("/{monitor_id}/check", response_model=MonitorCheckResponse)
def run_monitor_check(
    monitor_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MonitorCheckResponse:
    """Execute a manual check for a monitor.

    Uses the same state-transition rule as the scheduler: if the result changes
    the monitor state, the webhook is delivered in the background after the
    response is sent.
    """
    monitor = db.get(Monitor, monitor_id)
    if monitor is None or monitor.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Monitor not found")

    lease_name = f"manual_check_user_{current_user.id}"
    lease_owner = uuid.uuid4().hex
    if not acquire_lease(
        db,
        lease_name,
        duration_seconds=(MAX_REDIRECTS + 1) * monitor.timeout_seconds + 10,
        owner_id=lease_owner,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A manual check is already running for this user",
        )

    try:
        result = check_monitor(monitor)
        check_time = datetime.now(timezone.utc)
        monitor_check, webhook_event = record_check_result(
            db, monitor, result, check_time
        )
    except Exception:
        db.rollback()
        raise
    finally:
        release_lease(db, lease_name, owner_id=lease_owner)

    if webhook_event is not None:
        background_tasks.add_task(deliver_webhook_event, webhook_event.id)
    return monitor_check


@router.get("/{monitor_id}/checks", response_model=MonitorCheckListResponse)
def list_monitor_checks(
    monitor_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MonitorCheckListResponse:
    """Get paginated check history for a monitor."""
    monitor = db.get(Monitor, monitor_id)
    if monitor is None or monitor.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Monitor not found")

    query = db.query(MonitorCheck).filter(MonitorCheck.monitor_id == monitor_id)
    total = query.count()
    checks = (
        query
        .order_by(MonitorCheck.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    return MonitorCheckListResponse(
        items=checks,
        page=page,
        page_size=page_size,
        total=total,
    )


@router.get("/{monitor_id}/stats", response_model=MonitorStatsResponse)
def get_monitor_stats(
    monitor_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MonitorStatsResponse:
    """Get statistics for a monitor."""
    monitor = db.get(Monitor, monitor_id)
    if monitor is None or monitor.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Monitor not found")

    total_checks, successful_checks, average_response_time = (
        db.query(
            func.count(MonitorCheck.id),
            func.coalesce(func.sum(case((MonitorCheck.success.is_(True), 1), else_=0)), 0),
            func.avg(MonitorCheck.response_time_ms),
        )
        .filter(MonitorCheck.monitor_id == monitor_id)
        .one()
    )
    failed_checks = total_checks - successful_checks
    average_response_time_ms = (
        round(average_response_time, 2) if average_response_time is not None else None
    )

    return MonitorStatsResponse(
        monitor_id=monitor_id,
        total_checks=total_checks,
        successful_checks=successful_checks,
        failed_checks=failed_checks,
        uptime_percentage=round(successful_checks / total_checks * 100, 2)
        if total_checks
        else 0.0,
        average_response_time_ms=average_response_time_ms,
    )


@router.patch("/{monitor_id}", response_model=MonitorResponse)
def update_monitor(
    monitor_id: int,
    monitor_data: MonitorUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Monitor:
    """Update a monitor (partial updates allowed)."""
    monitor = db.get(Monitor, monitor_id)
    if monitor is None or monitor.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Monitor not found")

    for field, value in monitor_data.model_dump(exclude_unset=True).items():
        setattr(monitor, field, value)

    db.commit()
    db.refresh(monitor)
    return monitor


@router.delete("/{monitor_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_monitor(
    monitor_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """Delete a monitor."""
    monitor = db.get(Monitor, monitor_id)
    if monitor is None or monitor.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Monitor not found")

    db.delete(monitor)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("", response_model=MonitorResponse, status_code=status.HTTP_201_CREATED)
def create_monitor(
    monitor_data: MonitorCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Monitor:
    """Create a new monitor for the current user."""
    lease_name = f"monitor_creation_user_{current_user.id}"
    lease_owner = uuid.uuid4().hex
    if not acquire_lease(db, lease_name, duration_seconds=30, owner_id=lease_owner):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another monitor creation is already in progress",
        )

    try:
        monitor_count = (
            db.query(Monitor.id).filter(Monitor.user_id == current_user.id).count()
        )
        if monitor_count >= settings.max_monitors_per_user:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Monitor limit reached ({settings.max_monitors_per_user})",
            )
        monitor = Monitor(user_id=current_user.id, **monitor_data.model_dump())
        db.add(monitor)
        db.commit()
        db.refresh(monitor)
        return monitor
    except Exception:
        db.rollback()
        raise
    finally:
        release_lease(db, lease_name, owner_id=lease_owner)
