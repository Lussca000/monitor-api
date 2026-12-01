import json
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.db.database import Base
from app.db.models import Monitor, MonitorCheck, User, WebhookEvent
from app.schemas.monitor import MonitorCheckResult
from app.services import alerting
from app.services import outbox as outbox_service
from app.services import scheduler as scheduler_service
from app.services.auth import hash_password


WEBHOOK_URL = "https://hooks.example.com/notify"
CHECKED_AT = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
FAILED_RESULT = MonitorCheckResult(
    status_code=None,
    response_time_ms=5000.0,
    success=False,
    error_type="TIMEOUT",
    error_message="timed out",
)
OK_RESULT = MonitorCheckResult(status_code=200, response_time_ms=10.0, success=True)


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    """Retries keep their count, but tests don't sleep between attempts."""
    monkeypatch.setattr(alerting, "WEBHOOK_RETRY_BACKOFF_SECONDS", (0, 0))
    monkeypatch.setattr(alerting, "ensure_public_http_url", lambda url: url)


def make_monitor(webhook_url: str | None = WEBHOOK_URL) -> Monitor:
    return Monitor(
        id=7,
        user_id=1,
        name="API principal",
        url="https://example.com/health",
        webhook_url=webhook_url,
    )


def fake_post_sequence(monkeypatch, outcomes: list) -> list[dict]:
    """Patch httpx.post to return/raise each outcome in order.

    An int becomes an httpx.Response with that status code; an exception is raised.
    Returns the list of recorded calls.
    """
    pending = iter(outcomes)
    calls: list[dict] = []

    def fake_post(url, json, timeout, **_kwargs):
        calls.append({"url": url, "json": json, "timeout": timeout})
        outcome = next(pending)
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome)

    monkeypatch.setattr(alerting, "_post_webhook", fake_post)
    return calls


# --- resolve_alert_event -------------------------------------------------


@pytest.mark.parametrize(
    ("previous_success", "current_success", "expected"),
    [
        (None, False, "monitor.down"),  # first check ever fails -> alert immediately
        (None, True, None),  # first check ever succeeds -> nothing to report
        (True, False, "monitor.down"),
        (False, True, "monitor.recovered"),
        (True, True, None),  # still healthy -> no repeated alert
        (False, False, None),  # still down -> no repeated alert
    ],
)
def test_resolve_alert_event(previous_success, current_success, expected) -> None:
    assert alerting.resolve_alert_event(previous_success, current_success) == expected


# --- send_webhook / deliver_webhook --------------------------------------


def test_send_webhook_posts_expected_payload(monkeypatch) -> None:
    calls = fake_post_sequence(monkeypatch, [200])

    delivered = alerting.send_webhook("monitor.down", make_monitor(), FAILED_RESULT, CHECKED_AT)

    assert delivered is True
    assert calls == [
        {
            "url": WEBHOOK_URL,
            "json": {
                "event": "monitor.down",
                "monitor_id": 7,
                "monitor_name": "API principal",
                "url": "https://example.com/health",
                "checked_at": "2026-01-01T12:00:00+00:00",
                "status_code": None,
                "error_type": "TIMEOUT",
            },
            "timeout": alerting.WEBHOOK_TIMEOUT_SECONDS,
        }
    ]


def test_send_webhook_without_url_does_nothing(monkeypatch) -> None:
    calls = fake_post_sequence(monkeypatch, [])

    delivered = alerting.send_webhook(
        "monitor.down", make_monitor(webhook_url=None), FAILED_RESULT, CHECKED_AT
    )

    assert delivered is False
    assert calls == []


@pytest.mark.parametrize(
    ("outcomes", "expected_delivered", "expected_attempts"),
    [
        ([204], True, 1),
        ([500, 200], True, 2),  # transient 5xx, then success
        ([429, 429, 200], True, 3),  # rate limited, then success
        ([httpx.ReadTimeout("timed out"), 200], True, 2),
        ([httpx.ConnectError("refused"), httpx.ConnectError("refused"), 201], True, 3),
        ([503, 503, 503], False, 3),  # gives up after max attempts
        ([httpx.ReadTimeout("t")] * 3, False, 3),
        ([404], False, 1),  # client error: not retried
        ([400], False, 1),
    ],
)
def test_deliver_webhook_retry_policy(
    monkeypatch, outcomes, expected_delivered, expected_attempts
) -> None:
    calls = fake_post_sequence(monkeypatch, outcomes)

    delivered = alerting.deliver_webhook(WEBHOOK_URL, {"event": "monitor.down"}, monitor_id=7)

    assert delivered is expected_delivered
    assert len(calls) == expected_attempts


def test_deliver_webhook_waits_between_attempts(monkeypatch) -> None:
    monkeypatch.setattr(alerting, "WEBHOOK_RETRY_BACKOFF_SECONDS", (1, 2))
    waits: list[float] = []
    monkeypatch.setattr(alerting.time, "sleep", waits.append)
    fake_post_sequence(monkeypatch, [500, 500, 500])

    alerting.deliver_webhook(WEBHOOK_URL, {"event": "monitor.down"}, monitor_id=7)

    assert waits == [1, 2]


def test_deliver_webhook_never_raises(monkeypatch) -> None:
    fake_post_sequence(monkeypatch, [RuntimeError("boom")])

    assert alerting.deliver_webhook(WEBHOOK_URL, {"event": "monitor.down"}, monitor_id=7) is False


# --- integration with the scheduler --------------------------------------


@pytest.fixture
def scheduler_db(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'alerting.db'}")
    testing_session = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(scheduler_service, "SessionLocal", testing_session)

    db = testing_session()
    user = User(username="alert-user", hashed_password="x")
    db.add(user)
    db.commit()
    monitor = Monitor(
        user_id=user.id,
        name="API principal",
        url="https://example.com/health",
        interval_seconds=1,
        webhook_url=WEBHOOK_URL,
    )
    db.add(monitor)
    db.commit()

    yield monitor.id

    db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def run_cycles(monkeypatch, results: list[MonitorCheckResult]) -> list[str]:
    """Run one scheduler cycle per result and return the webhook events sent."""
    pending = iter(results)
    sent_events: list[str] = []

    monkeypatch.setattr(scheduler_service, "check_monitor", lambda _monitor: next(pending))
    monkeypatch.setattr(
        outbox_service,
        "deliver_webhook",
        lambda _url, payload, _monitor_id, **_kwargs: sent_events.append(payload["event"]) or True,
    )
    # interval_seconds=1 and checked_at has 1s resolution, so force every
    # cycle to be due instead of sleeping between cycles.
    monkeypatch.setattr(scheduler_service, "is_check_due", lambda *_args: True)

    for _ in results:
        scheduler_service.run_scheduled_checks()

    return sent_events


def test_scheduler_sends_down_and_recovered_only_on_transitions(monkeypatch, scheduler_db) -> None:
    sent_events = run_cycles(
        monkeypatch,
        [OK_RESULT, FAILED_RESULT, FAILED_RESULT, OK_RESULT, OK_RESULT],
    )

    assert sent_events == ["monitor.down", "monitor.recovered"]


def test_scheduler_alerts_when_first_check_fails(monkeypatch, scheduler_db) -> None:
    sent_events = run_cycles(monkeypatch, [FAILED_RESULT])

    assert sent_events == ["monitor.down"]


def test_scheduler_cycle_survives_webhook_failure(monkeypatch, scheduler_db) -> None:
    calls = fake_post_sequence(monkeypatch, [httpx.ConnectError("refused")] * 3)
    monkeypatch.setattr(scheduler_service, "check_monitor", lambda _monitor: FAILED_RESULT)

    scheduler_service.run_scheduled_checks()

    db = scheduler_service.SessionLocal()
    try:
        stored = db.query(MonitorCheck).filter_by(monitor_id=scheduler_db).count()
    finally:
        db.close()
    assert stored == 1
    assert len(calls) == alerting.WEBHOOK_MAX_ATTEMPTS  # retried inside the cycle


# --- integration with the manual check route ------------------------------


@pytest.fixture
def auth_headers(client: TestClient, db: Session) -> dict:
    db.add(User(username="alert-user", hashed_password=hash_password("password123")))
    db.commit()
    response = client.post(
        "/auth/login", json={"username": "alert-user", "password": "password123"}
    )
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_manual_check_sends_webhook_on_transitions(
    client: TestClient, auth_headers: dict, db: Session, monkeypatch
) -> None:
    monitor = client.post(
        "/monitors",
        json={"name": "API", "url": "https://example.com/health", "webhook_url": WEBHOOK_URL},
        headers=auth_headers,
    ).json()

    status_codes = iter([200, 503, 503, 200])
    monkeypatch.setattr(
        "app.services.checker._request_status",
        lambda **_: httpx.Response(next(status_codes)),
    )
    delivered_event_ids: list[int] = []
    monkeypatch.setattr(
        "app.routers.monitors.deliver_webhook_event",
        delivered_event_ids.append,
    )

    for _ in range(4):
        response = client.post(f"/monitors/{monitor['id']}/check", headers=auth_headers)
        assert response.status_code == 200

    events = db.query(WebhookEvent).order_by(WebhookEvent.id).all()
    assert delivered_event_ids == [event.id for event in events]
    payloads = [json.loads(event.payload_json) for event in events]
    assert [payload["event"] for payload in payloads] == [
        "monitor.down",
        "monitor.recovered",
    ]
    down_payload = payloads[0]
    assert events[0].webhook_url == WEBHOOK_URL
    assert events[0].monitor_id == monitor["id"]
    assert down_payload["status_code"] == 503
    assert down_payload["checked_at"].endswith("+00:00")


def test_manual_check_without_webhook_url_sends_nothing(
    client: TestClient, auth_headers: dict, monkeypatch
) -> None:
    monitor = client.post(
        "/monitors",
        json={"name": "API", "url": "https://example.com/health"},
        headers=auth_headers,
    ).json()
    monkeypatch.setattr(
        "app.services.checker._request_status", lambda **_: httpx.Response(503)
    )
    deliveries: list = []
    monkeypatch.setattr(
        "app.routers.monitors.deliver_webhook_event",
        lambda event_id: deliveries.append(event_id),
    )

    client.post(f"/monitors/{monitor['id']}/check", headers=auth_headers)

    assert deliveries == []
