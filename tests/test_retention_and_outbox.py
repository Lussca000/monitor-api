from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.database import Base
from app.db.models import Monitor, MonitorCheck, RefreshToken, User, WebhookEvent
from app.schemas.monitor import MonitorCheckResult
from app.services import outbox, retention
from app.services.check_persistence import record_check_result


def _database(tmp_path, name: str):
    engine = create_engine(f"sqlite:///{tmp_path / name}")
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine)


def test_retention_deletes_only_expired_records(monkeypatch, tmp_path) -> None:
    engine, SessionLocal = _database(tmp_path, "retention.db")
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    old = now - timedelta(days=120)
    recent = now - timedelta(days=10)

    db = SessionLocal()
    user = User(username="retention-user", hashed_password="x")
    db.add(user)
    db.commit()
    monitor = Monitor(user_id=user.id, name="API", url="https://example.com", last_success=True)
    db.add(monitor)
    db.commit()
    db.add_all(
        [
            MonitorCheck(monitor_id=monitor.id, response_time_ms=1, success=False, checked_at=old),
            MonitorCheck(monitor_id=monitor.id, response_time_ms=1, success=True, checked_at=recent),
            RefreshToken(jti="old-expired", user_id=user.id, expires_at=old),
            RefreshToken(jti="recent-active", user_id=user.id, expires_at=now + timedelta(days=1)),
            RefreshToken(jti="old-revoked", user_id=user.id, expires_at=now, revoked_at=old),
            WebhookEvent(
                monitor_id=monitor.id,
                event="monitor.down",
                webhook_url="https://hooks.example.com",
                payload_json="{}",
                status="delivered",
                attempts=1,
                finished_at=old,
            ),
            WebhookEvent(
                monitor_id=monitor.id,
                event="monitor.recovered",
                webhook_url="https://hooks.example.com",
                payload_json="{}",
                status="pending",
                attempts=0,
                created_at=old,
            ),
        ]
    )
    db.commit()

    monkeypatch.setattr(retention, "SessionLocal", SessionLocal)
    monkeypatch.setattr(settings, "check_retention_days", 90)
    monkeypatch.setattr(settings, "security_record_retention_days", 30)
    monkeypatch.setattr(settings, "webhook_event_retention_days", 30)
    monkeypatch.setattr(settings, "cleanup_batch_size", 1)
    monkeypatch.setattr(settings, "cleanup_max_batches", 10)

    counts = retention.run_retention_cleanup(now=now)

    db.expire_all()
    assert counts == {"monitor_checks": 1, "refresh_tokens": 2, "webhook_events": 1}
    assert [row.success for row in db.query(MonitorCheck).all()] == [True]
    assert [row.jti for row in db.query(RefreshToken).all()] == ["recent-active"]
    assert [row.status for row in db.query(WebhookEvent).all()] == ["pending"]
    assert db.get(Monitor, monitor.id).last_success is True

    db.close()
    engine.dispose()


def test_pending_outbox_event_is_recovered_and_delivered(monkeypatch, tmp_path) -> None:
    engine, SessionLocal = _database(tmp_path, "outbox.db")
    db = SessionLocal()
    user = User(username="outbox-user", hashed_password="x")
    db.add(user)
    db.commit()
    monitor = Monitor(
        user_id=user.id,
        name="API",
        url="https://example.com",
        webhook_url="https://hooks.example.com/token?secret=yes",
    )
    db.add(monitor)
    db.commit()

    result = MonitorCheckResult(
        status_code=503,
        response_time_ms=1,
        success=False,
    )
    _, event = record_check_result(db, monitor, result, datetime.now(timezone.utc))
    assert event is not None
    event_id = event.id
    db.close()

    deliveries: list[tuple[str, dict, int, int | None]] = []

    def fake_delivery(url, payload, monitor_id, event_id=None):
        deliveries.append((url, payload, monitor_id, event_id))
        return True

    monkeypatch.setattr(outbox, "deliver_webhook", fake_delivery)

    assert outbox.deliver_pending_webhooks(session_factory=SessionLocal) == 1

    db = SessionLocal()
    stored = db.get(WebhookEvent, event_id)
    assert stored.status == "delivered"
    assert stored.attempts == 1
    assert stored.finished_at is not None
    assert deliveries[0][1]["event"] == "monitor.down"
    assert deliveries[0][3] == event_id
    db.close()
    engine.dispose()


def test_foreign_key_cascades_apply_to_direct_sql(tmp_path) -> None:
    engine, SessionLocal = _database(tmp_path, "cascade.db")
    db = SessionLocal()
    user = User(username="cascade-user", hashed_password="x")
    db.add(user)
    db.commit()
    monitor = Monitor(user_id=user.id, name="API", url="https://example.com")
    db.add(monitor)
    db.commit()
    db.add(MonitorCheck(monitor_id=monitor.id, response_time_ms=1, success=True))
    db.add(RefreshToken(jti="token", user_id=user.id, expires_at=datetime.now(timezone.utc)))
    db.commit()
    user_id = user.id
    db.close()

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    db = SessionLocal()
    assert db.query(Monitor).count() == 0
    assert db.query(MonitorCheck).count() == 0
    assert db.query(RefreshToken).count() == 0
    db.close()
    engine.dispose()
