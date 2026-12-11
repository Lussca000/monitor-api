import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Event, Thread
from time import perf_counter

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select

from app.core.config import settings
from app.core.network_security import safe_url_for_log
from app.db.database import SessionLocal
from app.db.models import Monitor, MonitorCheck
from app.schemas.monitor import MonitorCheckResult
from app.services.check_persistence import record_check_result
from app.services.checker import check_monitor
from app.services.leases import acquire_lease, release_lease
from app.services.outbox import deliver_pending_webhooks
from app.services.retention import run_retention_cleanup


logger = logging.getLogger(__name__)
scheduler = BackgroundScheduler()
SCHEDULER_LEASE_NAME = "scheduled_monitor_checks"


@dataclass
class CheckTask:
    monitor: Monitor


@dataclass
class CheckOutcome:
    task: CheckTask
    result: MonitorCheckResult
    check_time: datetime
    duration_ms: float


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def is_check_due(
    last_checked_at: datetime | None,
    interval_seconds: int,
    now: datetime | None = None,
) -> bool:
    if last_checked_at is None:
        return True
    current_time = _as_utc(now or datetime.now(timezone.utc))
    return (current_time - _as_utc(last_checked_at)).total_seconds() >= interval_seconds


def _execute_check(task: CheckTask) -> CheckOutcome:
    start = perf_counter()
    result = check_monitor(task.monitor)
    return CheckOutcome(
        task=task,
        result=result,
        check_time=datetime.now(timezone.utc),
        duration_ms=round((perf_counter() - start) * 1000, 2),
    )


def _load_active_monitors_with_last_check(db) -> list[tuple[Monitor, datetime | None]]:
    latest_check_id = (
        select(MonitorCheck.id)
        .where(MonitorCheck.monitor_id == Monitor.id)
        .order_by(MonitorCheck.checked_at.desc(), MonitorCheck.id.desc())
        .limit(1)
        .correlate(Monitor)
        .scalar_subquery()
    )
    return (
        db.query(Monitor, MonitorCheck.checked_at)
        .outerjoin(MonitorCheck, MonitorCheck.id == latest_check_id)
        .filter(Monitor.is_active.is_(True))
        .order_by(Monitor.id)
        .all()
    )


def _renew_scheduler_lease(stop_event: Event, lost_event: Event) -> None:
    interval_seconds = max(5, settings.scheduler_lease_seconds // 3)
    while not stop_event.wait(interval_seconds):
        heartbeat_db = SessionLocal()
        try:
            if not acquire_lease(
                heartbeat_db,
                SCHEDULER_LEASE_NAME,
                settings.scheduler_lease_seconds,
            ):
                lost_event.set()
                return
        except Exception:
            heartbeat_db.rollback()
            logger.exception(
                "Scheduler lease heartbeat failed",
                extra={"event": "scheduler_lease_heartbeat_error"},
            )
            lost_event.set()
            return
        finally:
            heartbeat_db.close()


def run_scheduled_checks() -> None:
    """Run due checks once, elected by a database lease across API workers."""
    db = SessionLocal()
    start_time = perf_counter()
    heartbeat_stop: Event | None = None
    heartbeat_lost: Event | None = None
    heartbeat_thread: Thread | None = None
    try:
        if not acquire_lease(db, SCHEDULER_LEASE_NAME, settings.scheduler_lease_seconds):
            return

        heartbeat_stop = Event()
        heartbeat_lost = Event()
        heartbeat_thread = Thread(
            target=_renew_scheduler_lease,
            args=(heartbeat_stop, heartbeat_lost),
            daemon=True,
            name="hushmonitor-lease-heartbeat",
        )
        heartbeat_thread.start()

        monitors_with_last_check = _load_active_monitors_with_last_check(db)
        monitors = [monitor for monitor, _ in monitors_with_last_check]
        now = datetime.now(timezone.utc)
        tasks = [
            CheckTask(monitor=monitor)
            for monitor, last_checked_at in monitors_with_last_check
            if is_check_due(last_checked_at, monitor.interval_seconds, now)
        ]

        checks_executed = 0
        checks_succeeded = 0
        checks_failed = 0

        with ThreadPoolExecutor(max_workers=settings.scheduler_max_workers) as executor:
            futures = {executor.submit(_execute_check, task): task for task in tasks}
            for future in as_completed(futures):
                monitor = futures[future].monitor
                try:
                    outcome = future.result()
                    if heartbeat_lost is not None and heartbeat_lost.is_set():
                        raise RuntimeError("Scheduler lease was lost during the cycle")
                    record_check_result(db, monitor, outcome.result, outcome.check_time)
                    checks_executed += 1
                    if outcome.result.success:
                        checks_succeeded += 1
                    else:
                        checks_failed += 1
                    logger.info(
                        "Monitor check completed",
                        extra={
                            "event": "monitor_check_completed",
                            "monitor_id": monitor.id,
                            "user_id": monitor.user_id,
                            "url": safe_url_for_log(monitor.url),
                            "status": "success" if outcome.result.success else "failed",
                            "status_code": outcome.result.status_code,
                            "response_time_ms": outcome.result.response_time_ms,
                            "check_duration_ms": outcome.duration_ms,
                            "error_type": outcome.result.error_type,
                        },
                    )
                except Exception as exc:
                    db.rollback()
                    checks_executed += 1
                    checks_failed += 1
                    logger.exception(
                        "Scheduled check could not be persisted",
                        extra={
                            "event": "monitor_check_error",
                            "monitor_id": monitor.id,
                            "user_id": monitor.user_id,
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                        },
                    )

        if heartbeat_lost is not None and heartbeat_lost.is_set():
            raise RuntimeError("Scheduler lease was lost before outbox delivery")
        delivered_events = deliver_pending_webhooks(
            limit=settings.scheduler_max_workers * 5,
            session_factory=SessionLocal,
        )
        logger.info(
            "Scheduler cycle completed",
            extra={
                "event": "scheduler_completed",
                "total_monitors": len(monitors),
                "checks_executed": checks_executed,
                "checks_succeeded": checks_succeeded,
                "checks_failed": checks_failed,
                "webhook_events_processed": delivered_events,
                "duration_ms": round((perf_counter() - start_time) * 1000, 2),
            },
        )
    except Exception as exc:
        db.rollback()
        logger.exception(
            "Scheduled monitor checks could not be completed",
            extra={
                "event": "scheduler_error",
                "error": str(exc),
                "error_type": type(exc).__name__,
            },
        )
    finally:
        if heartbeat_stop is not None:
            heartbeat_stop.set()
        if heartbeat_thread is not None:
            heartbeat_thread.join(timeout=5)
        db.close()


def start_scheduler() -> None:
    if scheduler.running:
        logger.warning("Scheduler already running")
        return
    scheduler.add_job(
        run_scheduled_checks,
        trigger="interval",
        seconds=1,
        id="scheduled-monitor-checks",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        run_retention_cleanup,
        trigger="interval",
        hours=24,
        id="retention-cleanup",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.start()
    logger.info("Scheduler started successfully", extra={"event": "scheduler_service_started"})


def stop_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
        db = SessionLocal()
        try:
            release_lease(db, SCHEDULER_LEASE_NAME)
        finally:
            db.close()
        logger.info("Scheduler stopped", extra={"event": "scheduler_service_stopped"})
