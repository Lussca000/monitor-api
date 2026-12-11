from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db.models import Monitor, MonitorCheck, User
from app.schemas.monitor import MonitorCheckResult
from app.services import scheduler as scheduler_service


def test_is_check_due() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0)

    assert scheduler_service.is_check_due(None, 60, now) is True
    assert scheduler_service.is_check_due(now - timedelta(seconds=60), 60, now) is True
    assert scheduler_service.is_check_due(now - timedelta(seconds=59), 60, now) is False


def test_is_check_due_treats_naive_db_value_as_utc() -> None:
    # SQLite stores checked_at as naive UTC (CURRENT_TIMESTAMP).
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    last_checked_naive_utc = datetime(2026, 1, 1, 11, 58, 0)

    assert scheduler_service.is_check_due(last_checked_naive_utc, 60, now) is True
    assert scheduler_service.is_check_due(last_checked_naive_utc, 180, now) is False

    # The same instant expressed in UTC-3 must give the same answer.
    now_brasilia = now.astimezone(timezone(timedelta(hours=-3)))
    assert scheduler_service.is_check_due(last_checked_naive_utc, 60, now_brasilia) is True


def test_scheduler_checks_active_monitor_once_per_interval(monkeypatch, tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'scheduler.db'}")
    testing_session = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)

    db = testing_session()
    user = User(username="scheduler-user", hashed_password="x")
    db.add(user)
    db.commit()

    active_monitor = Monitor(
        user_id=user.id,
        name="Active API",
        url="https://example.com/active",
        interval_seconds=60,
    )
    inactive_monitor = Monitor(
        user_id=user.id,
        name="Inactive API",
        url="https://example.com/inactive",
        interval_seconds=60,
        is_active=False,
    )
    db.add_all([active_monitor, inactive_monitor])
    db.commit()

    checked_monitor_ids: list[int] = []

    def fake_check(monitor: Monitor) -> MonitorCheckResult:
        checked_monitor_ids.append(monitor.id)
        return MonitorCheckResult(
            status_code=200,
            response_time_ms=10.0,
            success=True,
        )

    monkeypatch.setattr(scheduler_service, "SessionLocal", testing_session)
    monkeypatch.setattr(scheduler_service, "check_monitor", fake_check)

    scheduler_service.run_scheduled_checks()
    scheduler_service.run_scheduled_checks()

    assert checked_monitor_ids == [active_monitor.id]
    assert db.query(MonitorCheck).count() == 1
    assert db.query(MonitorCheck).first().monitor_id == active_monitor.id

    db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_scheduler_runs_monitor_again_after_interval(monkeypatch, tmp_path) -> None:
    """A check stored by SQLite (naive UTC) 2 minutes ago must be due for a 60s monitor,
    regardless of the machine's local timezone."""
    engine = create_engine(f"sqlite:///{tmp_path / 'scheduler_due.db'}")
    testing_session = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)

    db = testing_session()
    user = User(username="scheduler-user", hashed_password="x")
    db.add(user)
    db.commit()
    monitor = Monitor(
        user_id=user.id,
        name="API",
        url="https://example.com",
        interval_seconds=60,
    )
    db.add(monitor)
    db.commit()

    two_minutes_ago_utc = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)
    db.add(
        MonitorCheck(
            monitor_id=monitor.id,
            status_code=200,
            response_time_ms=10.0,
            success=True,
            checked_at=two_minutes_ago_utc,
        )
    )
    db.commit()

    checked_monitor_ids: list[int] = []

    def fake_check(checked_monitor: Monitor) -> MonitorCheckResult:
        checked_monitor_ids.append(checked_monitor.id)
        return MonitorCheckResult(status_code=200, response_time_ms=10.0, success=True)

    monkeypatch.setattr(scheduler_service, "SessionLocal", testing_session)
    monkeypatch.setattr(scheduler_service, "check_monitor", fake_check)

    scheduler_service.run_scheduled_checks()

    assert checked_monitor_ids == [monitor.id]
    assert db.query(MonitorCheck).count() == 2

    db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_scheduler_keeps_running_when_monitor_has_many_checks(monkeypatch, tmp_path) -> None:
    """Regression: the latest-check queries used .scalar() without LIMIT 1, which raised
    MultipleResultsFound as soon as a monitor had two checks and aborted every cycle."""
    engine = create_engine(f"sqlite:///{tmp_path / 'scheduler_many.db'}")
    testing_session = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)

    db = testing_session()
    user = User(username="scheduler-user", hashed_password="x")
    db.add(user)
    db.commit()
    monitor = Monitor(user_id=user.id, name="API", url="https://example.com", interval_seconds=1)
    db.add(monitor)
    db.commit()

    monkeypatch.setattr(scheduler_service, "SessionLocal", testing_session)
    monkeypatch.setattr(
        scheduler_service,
        "check_monitor",
        lambda _monitor: MonitorCheckResult(status_code=200, response_time_ms=10.0, success=True),
    )
    monkeypatch.setattr(scheduler_service, "is_check_due", lambda *_args: True)

    for _ in range(4):
        scheduler_service.run_scheduled_checks()

    assert db.query(MonitorCheck).count() == 4

    db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_scheduler_uses_latest_check_and_one_query(monkeypatch, tmp_path) -> None:
    """Task building must use a single query for all monitors and pick the most
    recent check (highest id when checked_at ties, since SQLite has 1s resolution)."""
    from sqlalchemy import event

    engine = create_engine(f"sqlite:///{tmp_path / 'scheduler_latest.db'}")
    testing_session = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)

    db = testing_session()
    user = User(username="scheduler-user", hashed_password="x")
    db.add(user)
    db.commit()
    monitors = [
        Monitor(user_id=user.id, name=f"API {i}", url="https://example.com", interval_seconds=60)
        for i in range(3)
    ]
    db.add_all(monitors)
    db.commit()

    same_second = datetime(2026, 1, 1, 12, 0, 0)
    older = same_second - timedelta(minutes=5)
    # Monitor 0: last state is DOWN (tie on checked_at, higher id wins).
    # Monitor 1: last state is UP (newest checked_at wins over higher id).
    # Monitor 2: never checked.
    db.add_all(
        [
            MonitorCheck(monitor_id=monitors[0].id, response_time_ms=1, success=True, checked_at=same_second),
            MonitorCheck(monitor_id=monitors[0].id, response_time_ms=1, success=False, checked_at=same_second),
            MonitorCheck(monitor_id=monitors[1].id, response_time_ms=1, success=True, checked_at=same_second),
            MonitorCheck(monitor_id=monitors[1].id, response_time_ms=1, success=False, checked_at=older),
        ]
    )
    db.commit()

    queries: list[str] = []

    def count_selects(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", count_selects)
    rows = scheduler_service._load_active_monitors_with_last_check(db)
    event.remove(engine, "before_cursor_execute", count_selects)

    latest_by_monitor = {monitor.id: checked_at for monitor, checked_at in rows}
    assert latest_by_monitor == {
        monitors[0].id: same_second,
        monitors[1].id: same_second,
        monitors[2].id: None,
    }
    assert len(queries) == 1

    db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()
