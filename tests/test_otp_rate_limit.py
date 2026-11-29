from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.services import auth_service, whatsapp_service

RATE_LIMIT_MESSAGE = "Too many OTP requests. Please wait a few minutes and try again."


def test_fourth_otp_request_within_ten_minutes_is_rejected(
    client: TestClient, advance_otp_clock: Callable[[int], None]
) -> None:
    phone = "+919111110001"

    for _ in range(3):
        response = client.post(
            "/api/v1/auth/otp/request", json={"phone": phone, "role": "user"}
        )
        assert response.status_code == 200
        advance_otp_clock(31)

    response = client.post(
        "/api/v1/auth/otp/request", json={"phone": phone, "role": "user"}
    )
    assert response.status_code == 429
    assert response.json()["detail"] == RATE_LIMIT_MESSAGE

    # The compatibility alias must enforce the same limit.
    alias_response = client.post(
        "/api/v1/auth/request-otp", json={"phone": phone, "role": "user"}
    )
    assert alias_response.status_code == 429
    assert alias_response.json()["detail"] == RATE_LIMIT_MESSAGE


def test_otp_cooldown_blocks_immediate_retry(
    client: TestClient, advance_otp_clock: Callable[[int], None]
) -> None:
    phone = "+919111110002"
    payload = {"phone": phone, "role": "user"}

    assert client.post("/auth/otp/request", json=payload).status_code == 200

    retry = client.post("/auth/otp/request", json=payload)
    assert retry.status_code == 429
    assert retry.json()["detail"] == RATE_LIMIT_MESSAGE

    advance_otp_clock(31)
    assert client.post("/auth/otp/request", json=payload).status_code == 200


def test_phone_variants_share_the_otp_rate_limit(client: TestClient) -> None:
    first = client.post(
        "/auth/otp/request", json={"phone": "9876543290", "role": "user"}
    )
    assert first.status_code == 200

    variant = client.post(
        "/auth/otp/request", json={"phone": "+919876543290", "role": "user"}
    )
    assert variant.status_code == 429
    assert variant.json()["detail"] == RATE_LIMIT_MESSAGE


def test_eleventh_otp_request_from_one_ip_is_rejected(client: TestClient) -> None:
    for index in range(10):
        response = client.post(
            "/auth/otp/request",
            json={"phone": f"+9192000{index:05d}", "role": "user"},
        )
        assert response.status_code == 200

    response = client.post(
        "/auth/otp/request",
        json={"phone": f"+9192000{10:05d}", "role": "user"},
    )
    assert response.status_code == 429
    assert response.json()["detail"] == RATE_LIMIT_MESSAGE


def test_test_mode_never_calls_meta_graph_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "WHATSAPP_ACCESS_TOKEN", "test-access-token")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "1234567890")

    def fail_on_outbound_call(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Meta Graph API must not be called during automated tests")

    monkeypatch.setattr(whatsapp_service.httpx, "post", fail_on_outbound_call)

    assert whatsapp_service.send_whatsapp_otp("+919000000000", "123456")["status"] == "offline"
    assert whatsapp_service.send_whatsapp_text("+919000000000", "hello")["status"] == "offline"
    cta = whatsapp_service.send_whatsapp_booking_cta(
        phone="+919000000000",
        body_text="Welcome to EzziBook",
        url="https://example.test/book/VN1",
    )
    assert cta["status"] == "offline"


def test_test_mode_is_detected_from_app_env_and_testing_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "APP_ENV", "test")
    assert auth_service.whatsapp_service._is_test_mode() is True

    monkeypatch.setattr(settings, "APP_ENV", "prod")
    monkeypatch.setenv("TESTING", "1")
    assert whatsapp_service._is_test_mode() is True
