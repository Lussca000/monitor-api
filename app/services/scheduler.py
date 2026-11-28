import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from time import perf_counter

from apscheduler.schedulers.background import BackgroundScheduler

from app.core.config import settings
from app.db.database import SessionLocal
from app.db.models import Monitor, MonitorCheck
from app.schemas.monitor import MonitorCheckResult
from app.services.alerting import resolve_alert_event, send_webhook
from app.services.checker import check_monitor


logger = logging.getLogger(__name__)
scheduler = BackgroundScheduler()


@dataclass
class CheckTask:
    monitor: Monitor
    previous_success: bool | None


@dataclass
class CheckOutcome:
    task: CheckTask
    result: MonitorCheckResult
    check_time: datetime
    duration_ms: float


def is_check_due(
    last_checked_at: datetime | None,
    interval_seconds: int,
    now: datetime | None = None,
) -> bool:
    if last_checked_at is None:
        return True

    current_time = now or datetime.now()
    return (current_time - last_checked_at).total_seconds() >= interval_seconds


def _execute_check(task: CheckTask) -> CheckOutcome:
    """Run a single HTTP check in a worker thread."""
    start = perf_counter()
    result = check_monitor(task.monitor)
    return CheckOutcome(
        task=task,
        result=result,
        check_time=datetime.now(),
        duration_ms=round((perf_counter() - start) * 1000, 2),
    )


def run_scheduled_checks() -> None:
    """Execute scheduled checks for all active monitors in parallel."""
    db = SessionLocal()
    start_time = perf_counter()

    try:
        monitors = db.query(Monitor).filter(Monitor.is_active.is_(True)).all()
        now = datetime.now()

        logger.info(
            "Scheduler cycle started",
            extra={
                "event": "scheduler_started",
                "total_active_monitors": len(monitors),
            },
        )

        # Build the list of tasks due in this cycle, capturing previous state
        # before any new check is written.
        tasks: list[CheckTask] = []
        for monitor in monitors:
            last_checked_at = (
                db.query(MonitorCheck.checked_at)
                .filter(MonitorCheck.monitor_id == monitor.id)
                .order_by(MonitorCheck.checked_at.desc())
                .scalar()
            )
            if not is_check_due(last_checked_at, monitor.interval_seconds, now):
                continue

            previous_success: bool | None = (
                db.query(MonitorCheck.success)
                .filter(MonitorCheck.monitor_id == monitor.id)
                .order_by(MonitorCheck.checked_at.desc())
                .scalar()
            )
            tasks.append(CheckTask(monitor=monitor, previous_success=previous_success))

        checks_executed = 0
        checks_succeeded = 0
        checks_failed = 0

        # Run HTTP checks in parallel; DB writes and webhook calls stay on the
        # main thread to avoid SQLite concurrency issues.
        with ThreadPoolExecutor(max_workers=settings.scheduler_max_workers) as executor:
            futures = {executor.submit(_execute_check, task): task for task in tasks}

            for future in as_completed(futures):
                task = futures[future]
                monitor = task.monitor

                try:
                    outcome = future.result()

                    db.add(
                        MonitorCheck(
                            monitor_id=monitor.id,
                            **outcome.result.model_dump(),
                        )
                    )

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
                            "monitor_name": monitor.name,
                            "user_id": monitor.user_id,
                            "url": monitor.url,
                            "status": "success" if outcome.result.success else "failed",
                            "status_code": outcome.result.status_code,
                            "response_time_ms": outcome.result.response_time_ms,
                            "check_duration_ms": outcome.duration_ms,
                            "error_type": outcome.result.error_type,
                        },
                    )

                    alert_event = resolve_alert_event(
                        task.previous_success, outcome.result.success
                    )
                    if alert_event:
                        send_webhook(alert_event, monitor, outcome.result, outcome.check_time)

                except Exception as e:
                    checks_executed += 1
                    checks_failed += 1

                    logger.exception(
                        f"Scheduled check failed for monitor {monitor.id}",
                        extra={
                            "event": "monitor_check_error",
                            "monitor_id": monitor.id,
                            "monitor_name": monitor.name,
                            "user_id": monitor.user_id,
                            "error": str(e),
                            "error_type": type(e).__name__,
                        },
                    )

        db.commit()

        total_duration = round((perf_counter() - start_time) * 1000, 2)

        logger.info(
            "Scheduler cycle completed",
            extra={
                "event": "scheduler_completed",
                "total_monitors": len(monitors),
                "checks_executed": checks_executed,
                "checks_succeeded": checks_succeeded,
                "checks_failed": checks_failed,
                "duration_ms": total_duration,
            },
        )

    except Exception as e:
        db.rollback()
        logger.exception(
            "Scheduled monitor checks could not be completed",
            extra={
                "event": "scheduler_error",
                "error": str(e),
                "error_type": type(e).__name__,
            },
        )
    finally:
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
    scheduler.start()

    logger.info(
        "Scheduler started successfully",
        extra={"event": "scheduler_service_started"},
    )


def stop_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info(
            "Scheduler stopped",
            extra={"event": "scheduler_service_stopped"},
        )
