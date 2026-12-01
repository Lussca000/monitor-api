from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db.models import Monitor, MonitorCheck, User, WebhookEvent
from app.schemas.monitor import MonitorCheckResult
from app.services.auth import create_refresh_token, rotate_refresh_token
from app.services.check_persistence import record_check_result


def test_concurrent_failures_create_only_one_down_event(tmp_path) -> None:
    """Two checks that observe the same healthy monitor must not emit duplicate alerts."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'concurrent.db'}",
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    SessionLocal = sessionmaker(bind=engine)
    Base.metadata.create_all(engine)

    db = SessionLocal()
    user = User(username="concurrent-user", hashed_password="x")
    db.add(user)
    db.commit()
    monitor = Monitor(
        user_id=user.id,
        name="API",
        url="https://example.com",
        webhook_url="https://hooks.example.com",
        last_success=True,
    )
    db.add(monitor)
    db.commit()
    monitor_id = monitor.id
    db.close()

    barrier = Barrier(2)
    failed_result = MonitorCheckResult(
        status_code=503,
        response_time_ms=1,
        success=False,
    )

    def persist_failure() -> bool:
        worker_db = SessionLocal()
        try:
            worker_monitor = worker_db.get(Monitor, monitor_id)
            barrier.wait()
            _, event = record_check_result(
                worker_db,
                worker_monitor,
                failed_result,
                datetime.now(timezone.utc),
            )
            return event is not None
        finally:
            worker_db.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        event_created = list(executor.map(lambda _: persist_failure(), range(2)))

    db = SessionLocal()
    assert sorted(event_created) == [False, True]
    assert db.query(MonitorCheck).count() == 2
    assert db.query(WebhookEvent).count() == 1
    assert db.get(Monitor, monitor_id).state_version == 2
    db.close()
    engine.dispose()


def test_concurrent_refresh_replay_revokes_the_winning_token(tmp_path) -> None:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'refresh-race.db'}",
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    SessionLocal = sessionmaker(bind=engine)
    Base.metadata.create_all(engine)

    db = SessionLocal()
    user = User(username="refresh-race", hashed_password="x")
    db.add(user)
    db.commit()
    token = create_refresh_token(db, user.id)
    db.commit()
    db.close()

    barrier = Barrier(2)

    def rotate():
        worker_db = SessionLocal()
        try:
            barrier.wait()
            return rotate_refresh_token(worker_db, token)
        finally:
            worker_db.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: rotate(), range(2)))

    successful = [result for result in results if result is not None]
    assert len(successful) == 1
    winning_token = successful[0][1]

    db = SessionLocal()
    assert rotate_refresh_token(db, winning_token) is None
    db.close()
    engine.dispose()
