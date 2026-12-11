import socket
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core import network_security
from app.core.config import Settings, settings
from app.db.database import Base
from app.db.models import Monitor, User
from app.schemas.monitor import MonitorCreate
from app.services import leases
from app.services.auth import hash_password
from app.services.checker import check_monitor


def _address_info(*addresses: str):
    return [
        (socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))
        for address in addresses
    ]


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "::1", "fc00::1"],
)
def test_outbound_policy_blocks_non_public_addresses(monkeypatch, address: str) -> None:
    monkeypatch.setattr(network_security.socket, "getaddrinfo", lambda *_args, **_kwargs: _address_info(address))

    with pytest.raises(network_security.UnsafeTargetError):
        network_security.ensure_public_http_url("https://target.example/path")


def test_outbound_policy_rejects_mixed_public_private_dns(monkeypatch) -> None:
    monkeypatch.setattr(
        network_security.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: _address_info("93.184.216.34", "10.0.0.1"),
    )

    with pytest.raises(network_security.UnsafeTargetError):
        network_security.ensure_public_http_url("https://target.example")


def test_outbound_policy_accepts_only_public_dns(monkeypatch) -> None:
    monkeypatch.setattr(
        network_security.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: _address_info("93.184.216.34", "2606:4700::1111"),
    )

    assert network_security.ensure_public_http_url("https://target.example") == "https://target.example"


def test_pinned_backend_connects_to_validated_ip(monkeypatch) -> None:
    connected_hosts: list[str] = []
    sentinel = object()

    def fake_connect(_self, host, port, **_kwargs):
        connected_hosts.append(host)
        return sentinel

    monkeypatch.setattr(network_security.httpcore.SyncBackend, "connect_tcp", fake_connect)
    backend = network_security.PinnedNetworkBackend(
        "target.example", {"93.184.216.34"}
    )

    assert backend.connect_tcp("target.example", 443) is sentinel
    assert connected_hosts == ["93.184.216.34"]
    with pytest.raises(network_security.httpcore.ConnectError):
        backend.connect_tcp("changed.example", 443)


def test_monitor_url_rejects_embedded_credentials() -> None:
    with pytest.raises(ValueError):
        MonitorCreate(name="API", url="https://user:secret@example.com")


def test_monitor_limits_timeout_and_frequency() -> None:
    with pytest.raises(ValueError):
        MonitorCreate(name="API", url="https://example.com", timeout_seconds=31)
    with pytest.raises(ValueError):
        MonitorCreate(name="API", url="https://example.com", interval_seconds=9)


def test_checker_blocks_private_redirect(monkeypatch) -> None:
    monitor = Monitor(
        id=1,
        user_id=1,
        name="API",
        url="https://public.example/start",
        timeout_seconds=5,
        expected_status_code=200,
    )
    resolutions = {
        "public.example": _address_info("93.184.216.34"),
        "127.0.0.1": _address_info("127.0.0.1"),
    }
    monkeypatch.setattr(
        network_security.socket,
        "getaddrinfo",
        lambda host, *_args, **_kwargs: resolutions[host],
    )

    class Redirect:
        status_code = 302
        headers = {"location": "http://127.0.0.1/internal"}

    calls: list[str] = []

    def fake_request(**kwargs):
        calls.append(kwargs["url"])
        return Redirect()

    monkeypatch.setattr("app.services.checker._request_status", fake_request)

    result = check_monitor(monitor)

    assert result.success is False
    assert result.error_type == "BLOCKED_TARGET"
    assert calls == ["https://public.example/start"]


def test_log_url_removes_path_query_and_credentials() -> None:
    safe = network_security.safe_url_for_log(
        "https://user:secret@hooks.example.com:8443/token-value?key=secret"
    )
    assert safe == "https://hooks.example.com:8443"
    assert "secret" not in safe
    assert "token-value" not in safe


def test_sqlite_foreign_keys_are_enabled(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'foreign_keys.db'}")
    with engine.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
    engine.dispose()


def test_example_secret_is_rejected() -> None:
    with pytest.raises(ValueError, match="placeholder"):
        config = Settings(
            database_url="sqlite:///./x.db",
            secret_key="your-secret-key-change-this-in-production-min-32-chars-long",
        )
        config.validate_on_init()


def test_monitor_quota_returns_409(
    client: TestClient, db: Session, monkeypatch
) -> None:
    user = User(username="quota-user", hashed_password=hash_password("password123"))
    db.add(user)
    db.commit()
    login = client.post(
        "/auth/login", json={"username": "quota-user", "password": "password123"}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    monkeypatch.setattr(settings, "max_monitors_per_user", 1)

    first = client.post(
        "/monitors", json={"name": "one", "url": "https://example.com"}, headers=headers
    )
    second = client.post(
        "/monitors", json={"name": "two", "url": "https://example.com"}, headers=headers
    )

    assert first.status_code == 201
    assert second.status_code == 409


def test_manual_check_returns_409_when_user_has_one_in_progress(
    client: TestClient, db: Session
) -> None:
    user = User(username="busy-user", hashed_password=hash_password("password123"))
    db.add(user)
    db.commit()
    monitor = Monitor(user_id=user.id, name="API", url="https://example.com")
    db.add(monitor)
    db.commit()
    login = client.post(
        "/auth/login", json={"username": "busy-user", "password": "password123"}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    lease_name = f"manual_check_user_{user.id}"
    assert leases.acquire_lease(db, lease_name, 60, owner_id="other-request") is True

    response = client.post(f"/monitors/{monitor.id}/check", headers=headers)

    assert response.status_code == 409
    assert response.json()["detail"] == "A manual check is already running for this user"


def test_database_lease_allows_only_one_owner(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'leases.db'}")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    first = SessionLocal()
    second = SessionLocal()
    assert leases.acquire_lease(first, "scheduler", 60, owner_id="owner-a") is True
    assert leases.acquire_lease(second, "scheduler", 60, owner_id="owner-b") is False

    first.query(leases.ServiceLease).filter_by(name="scheduler").update(
        {leases.ServiceLease.expires_at: datetime.now(timezone.utc) - timedelta(seconds=1)}
    )
    first.commit()
    assert leases.acquire_lease(second, "scheduler", 60, owner_id="owner-b") is True

    first.close()
    second.close()
    engine.dispose()
