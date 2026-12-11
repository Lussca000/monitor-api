from dataclasses import dataclass
from time import perf_counter
from urllib.parse import urljoin

import httpx

from app.core.network_security import (
    UnsafeTargetError,
    create_pinned_transport,
    ensure_public_http_url,
)
from app.db.models import Monitor
from app.schemas.monitor import MonitorCheckResult


MAX_REDIRECTS = 5
REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}


@dataclass
class ResponseMetadata:
    status_code: int
    headers: dict[str, str]


def _request_status(method: str, url: str, timeout: int) -> ResponseMetadata:
    """Return status and headers, closing the response without reading its body."""
    transport = create_pinned_transport(url)
    with httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        transport=transport,
        trust_env=False,
    ) as client:
        request = client.build_request(method, url)
        response = client.send(request, stream=True)
        try:
            return ResponseMetadata(response.status_code, dict(response.headers))
        finally:
            response.close()


def _failure(started_at: float, error_type: str, error: Exception | str) -> MonitorCheckResult:
    return MonitorCheckResult(
        status_code=None,
        response_time_ms=round((perf_counter() - started_at) * 1000, 2),
        success=False,
        error_type=error_type,
        error_message=str(error),
    )


def check_monitor(monitor: Monitor) -> MonitorCheckResult:
    """Check a monitor without downloading its response body."""
    started_at = perf_counter()
    current_url = monitor.url
    method = monitor.method

    try:
        for redirect_count in range(MAX_REDIRECTS + 1):
            ensure_public_http_url(current_url)
            response = _request_status(
                method=method,
                url=current_url,
                timeout=monitor.timeout_seconds,
            )
            location = getattr(response, "headers", {}).get("location")

            if response.status_code not in REDIRECT_STATUS_CODES or not location:
                return MonitorCheckResult(
                    status_code=response.status_code,
                    response_time_ms=round((perf_counter() - started_at) * 1000, 2),
                    success=response.status_code == monitor.expected_status_code,
                )
            if redirect_count == MAX_REDIRECTS:
                return _failure(started_at, "TOO_MANY_REDIRECTS", "Too many redirects")

            current_url = urljoin(current_url, location)
            if response.status_code in {301, 302, 303} and method not in {"GET", "HEAD"}:
                method = "GET"
    except UnsafeTargetError as error:
        return _failure(started_at, "BLOCKED_TARGET", error)
    except httpx.TimeoutException as error:
        return _failure(started_at, "TIMEOUT", error)
    except httpx.RequestError as error:
        return _failure(started_at, "REQUEST_ERROR", error)
