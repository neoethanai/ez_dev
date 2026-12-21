from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.core.security import normalize_phone
from app.models.user import User
from app.models.venue import Venue
from app.services import auth_service
from tests.conftest import TestingSessionLocal


def _complete_registration(client: TestClient, phone: str, role: str, password: str) -> None:
    otp_response = client.post("/auth/otp/request", json={"phone": phone, "role": role})
    assert otp_response.status_code == 200
    verify_response = client.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": otp_response.json()["otp"]},
    )
    assert verify_response.status_code == 200
    set_response = client.post(
        "/auth/set-password",
        json={"password": password, "full_name": "Test User"},
        headers={"Authorization": f"Bearer {verify_response.json()['access_token']}"},
    )
    assert set_response.status_code == 200


def test_owner_registration_flow(client: TestClient) -> None:
    phone = "+919876543210"

    # Request OTP
    response = client.post("/auth/otp/request", json={"phone": phone, "role": "owner"})
    assert response.status_code == 200
    request_data = response.json()
    assert request_data["message"] == "OTP sent successfully"
    assert "otp" in request_data
    otp_code = request_data["otp"]
    assert len(otp_code) == 6

    # Verify OTP
    response = client.post("/auth/otp/verify", json={"phone": phone, "code": otp_code})
    assert response.status_code == 200
    verify_data = response.json()
    assert verify_data["token_type"] == "bearer"
    assert verify_data["role"] == "owner"
    assert verify_data["requires_password_setup"] is True
    assert verify_data["access_token"]

    access_token = verify_data["access_token"]

    # Set password
    response = client.post(
        "/auth/set-password",
        json={"password": "strongpass123", "full_name": "Owner One"},
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert response.status_code == 200
    assert response.json() == {"message": "Password set successfully"}

    # Login with password
    response = client.post("/auth/login", json={"phone": phone, "password": "strongpass123"})
    assert response.status_code == 200
    login_data = response.json()
    assert login_data["token_type"] == "bearer"
    assert login_data["role"] == "owner"
    assert login_data["requires_password_setup"] is False
    assert login_data["access_token"]

    # Fail login with wrong password
    response = client.post("/auth/login", json={"phone": phone, "password": "wrongpass"})
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid phone or password"


def test_me_returns_current_user_identity(client: TestClient) -> None:
    phone = "+919876543215"
    _complete_registration(client, phone, "owner", "strongpass123")

    anonymous = client.get("/auth/me")
    assert anonymous.status_code == 401

    login = client.post("/auth/login", json={"phone": phone, "password": "strongpass123"})
    assert login.status_code == 200
    token = login.json()["access_token"]

    response = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data["id"], int)
    assert data["phone"] == phone
    assert data["full_name"] == "Test User"
    assert data["role"] == "owner"


def test_phone_status_tracks_password_setup(client: TestClient) -> None:
    phone = "+919876543204"

    unknown = client.post("/auth/phone-status", json={"phone": phone})
    assert unknown.status_code == 200
    assert unknown.json() == {"exists": False, "has_password": False}

    otp_response = client.post("/auth/otp/request", json={"phone": phone, "role": "user"})
    assert otp_response.status_code == 200
    verify_response = client.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": otp_response.json()["otp"]},
    )
    assert verify_response.status_code == 200

    incomplete = client.post("/auth/phone-status", json={"phone": phone})
    assert incomplete.status_code == 200
    assert incomplete.json() == {"exists": True, "has_password": False}

    set_response = client.post(
        "/auth/set-password",
        json={"password": "strongpass123"},
        headers={"Authorization": f"Bearer {verify_response.json()['access_token']}"},
    )
    assert set_response.status_code == 200

    complete = client.post("/auth/phone-status", json={"phone": phone})
    assert complete.status_code == 200
    assert complete.json() == {"exists": True, "has_password": True}


def test_registered_user_cannot_request_register_otp(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone = "+919876543201"
    _complete_registration(client, phone, "user", "strongpass123")

    sent_phones: list[str] = []

    def record_send(phone: str, otp_code: str) -> dict[str, Any]:
        sent_phones.append(phone)
        return {"status": "stub"}

    monkeypatch.setattr(auth_service.whatsapp_service, "send_whatsapp_otp", record_send)

    response = client.post(
        "/auth/otp/request",
        json={"phone": phone, "role": "user", "purpose": "register"},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "This mobile number is already registered. Please log in with your password."
    )
    assert "otp" not in response.json()
    assert sent_phones == []


@pytest.mark.parametrize(
    "phone",
    [
        "987654321",       # 9-digit typo
        "+91987654321",    # +91 with only 9 subscriber digits
        "+911234567890",   # +91 with a non-mobile prefix
        "1234567890",      # 10 digits that do not start with 6-9
        "+1234567",        # shorter than the E.164 minimum
    ],
)
def test_invalid_phone_is_rejected(client: TestClient, phone: str) -> None:
    response = client.post("/auth/otp/request", json={"phone": phone, "role": "user"})
    assert response.status_code == 422
    assert response.json()["detail"] == (
        "Please enter a valid mobile number with country code."
    )


@pytest.mark.parametrize("variant", ["+919876543280", "9876543280"])
def test_verified_customer_can_request_owner_upgrade_otp(
    client: TestClient, variant: str, advance_otp_clock: Callable[[int], None]
) -> None:
    _complete_registration(client, "+919876543280", "user", "strongpass123")
    advance_otp_clock(31)

    response = client.post("/auth/otp/request", json={"phone": variant, "role": "owner"})
    assert response.status_code == 200
    assert "otp" in response.json()


@pytest.mark.parametrize(
    ("phone", "canonical"),
    [
        ("+919876543210", "+919876543210"),
        ("9876543210", "+919876543210"),
        ("+971501234567", "+971501234567"),
        ("+14155552671", "+14155552671"),
    ],
)
def test_valid_indian_and_international_numbers_register_and_login(
    client: TestClient, phone: str, canonical: str
) -> None:
    _complete_registration(client, phone, "user", "strongpass123")

    login = client.post(
        "/auth/login", json={"phone": canonical, "password": "strongpass123"}
    )
    assert login.status_code == 200
    me = client.get(
        "/auth/me",
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )
    assert me.status_code == 200
    assert me.json()["phone"] == canonical


def test_duplicate_international_registration_is_blocked(
    client: TestClient, advance_otp_clock: Callable[[int], None]
) -> None:
    phone = "+971501234567"
    _complete_registration(client, phone, "user", "strongpass123")

    same_role = client.post("/auth/otp/request", json={"phone": phone, "role": "user"})
    assert same_role.status_code == 409
    assert same_role.json()["detail"] == (
        "This mobile number is already registered. Please log in with your password."
    )

    advance_otp_clock(31)
    other_role = client.post("/auth/otp/request", json={"phone": phone, "role": "owner"})
    assert other_role.status_code == 200
    assert "otp" in other_role.json()


def test_forgot_password_flow_updates_password_and_logs_in(
    client: TestClient, advance_otp_clock: Callable[[int], None]
) -> None:
    phone = "+919876543202"
    _complete_registration(client, phone, "user", "oldpass123")
    advance_otp_clock(31)

    otp_response = client.post(
        "/auth/otp/request",
        json={"phone": phone, "purpose": "reset_password"},
    )
    assert otp_response.status_code == 200
    reset_code = otp_response.json()["otp"]

    response = client.post(
        "/auth/reset-password",
        json={"phone": phone, "code": reset_code, "new_password": "newpass123"},
    )
    assert response.status_code == 200
    reset_data = response.json()
    assert reset_data["token_type"] == "bearer"
    assert reset_data["role"] == "user"
    assert reset_data["requires_password_setup"] is False
    assert reset_data["access_token"]

    old_login = client.post("/auth/login", json={"phone": phone, "password": "oldpass123"})
    assert old_login.status_code == 401

    new_login = client.post("/auth/login", json={"phone": phone, "password": "newpass123"})
    assert new_login.status_code == 200
    assert new_login.json()["access_token"]

    reused_otp = client.post(
        "/auth/reset-password",
        json={"phone": phone, "code": reset_code, "new_password": "another123"},
    )
    assert reused_otp.status_code == 400
    assert reused_otp.json()["detail"] == "Invalid or expired OTP"


def test_fourth_otp_request_within_10_minutes_is_rejected(
    client: TestClient, advance_otp_clock: Callable[[int], None]
) -> None:
    phone = "+919876543203"

    for _ in range(3):
        response = client.post("/auth/otp/request", json={"phone": phone, "role": "user"})
        assert response.status_code == 200
        advance_otp_clock(31)

    response = client.post("/auth/otp/request", json={"phone": phone, "role": "user"})
    assert response.status_code == 429
    assert response.json()["detail"] == (
        "Too many OTP requests. Please wait a few minutes and try again."
    )


@pytest.mark.parametrize(
    ("raw_phone", "expected"),
    [
        ("9876543210", "+919876543210"),
        ("09876543210", "+919876543210"),
        ("919876543210", "+919876543210"),
        ("+919876543210", "+919876543210"),
        ("+91 (98765) 43210", "+919876543210"),
        ("+91.98765.43210", "+919876543210"),
        ("+971501234567", "+971501234567"),
        ("+14155552671", "+14155552671"),
    ],
)
def test_normalize_phone_returns_canonical_e164(raw_phone: str, expected: str) -> None:
    assert normalize_phone(raw_phone) == expected


def test_phone_variants_share_one_canonical_account(client: TestClient) -> None:
    canonical = "+919876543260"
    variants = ["9876543260", "09876543260", "919876543260", canonical]

    otp_response = client.post(
        "/auth/otp/request", json={"phone": variants[0], "role": "user"}
    )
    assert otp_response.status_code == 200
    verified = client.post(
        "/auth/otp/verify",
        json={"phone": variants[2], "code": otp_response.json()["otp"]},
    )
    assert verified.status_code == 200
    setup = client.post(
        "/auth/set-password",
        json={"password": "strongpass123"},
        headers={"Authorization": f"Bearer {verified.json()['access_token']}"},
    )
    assert setup.status_code == 200

    for variant in variants:
        login = client.post(
            "/auth/login", json={"phone": variant, "password": "strongpass123"}
        )
        assert login.status_code == 200
        me = client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        )
        assert me.json()["phone"] == canonical


def test_admin_detection_accepts_unprefixed_admin_phone(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ADMIN_PHONE", "9876543270")

    otp_response = client.post(
        "/auth/otp/request",
        json={"phone": "+919876543270", "role": "owner"},
    )
    assert otp_response.status_code == 200
    verified = client.post(
        "/auth/otp/verify",
        json={"phone": "+919876543270", "code": otp_response.json()["otp"]},
    )
    assert verified.status_code == 200
    assert verified.json()["role"] == "admin"


def test_normalize_existing_user_phones_is_idempotent_and_safe(client: TestClient) -> None:
    with TestingSessionLocal() as db:
        canonical = User(phone="+919000000001", role="owner", full_name="Canonical")
        empty_duplicate = User(phone="9000000001", role="owner", full_name="Empty Duplicate")
        owned_duplicate = User(phone="9000000002", role="owner", full_name="Owned Duplicate")
        erased = User(phone="deleted_9000000003", role="user")
        walkin = User(phone="walkin_abc123", role="user")
        db.add_all([canonical, empty_duplicate, owned_duplicate, erased, walkin])
        db.commit()
        db.add(
            Venue(
                owner_id=owned_duplicate.id,
                name="Legacy Venue",
                venue_code="LVLEGACY01",
                address="1 Legacy Road",
                city="Pune",
            )
        )
        db.commit()

        assert auth_service.normalize_existing_user_phones(db) == 2
        db.expire_all()
        phones = set(db.execute(select(User.phone)).scalars().all())
        assert {
            "+919000000001",
            "+919000000002",
            "deleted_9000000003",
            "walkin_abc123",
        }.issubset(phones)
        assert "9000000001" not in phones
        assert "9000000002" not in phones
        assert auth_service.normalize_existing_user_phones(db) == 0

def test_verified_customer_can_upgrade_to_owner_via_otp(
    client: TestClient, advance_otp_clock: Callable[[int], None]
) -> None:
    phone = "+919876543281"
    _complete_registration(client, phone, "user", "strongpass123")
    advance_otp_clock(31)

    otp_response = client.post("/auth/otp/request", json={"phone": phone, "role": "owner"})
    assert otp_response.status_code == 200
    verify = client.post(
        "/auth/otp/verify",
        json={"phone": phone, "code": otp_response.json()["otp"], "full_name": "Owner Upgraded"},
    )
    assert verify.status_code == 200
    assert verify.json()["role"] == "owner"

    login = client.post("/auth/login", json={"phone": phone, "password": "strongpass123"})
    assert login.status_code == 200
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"})
    assert me.status_code == 200
    assert me.json()["role"] == "owner"
    assert me.json()["full_name"] == "Owner Upgraded"


def test_unverified_shadow_booking_user_cannot_upgrade_to_owner_via_otp(client: TestClient) -> None:
    phone = "+919876543282"
    with TestingSessionLocal() as db:
        db.add(User(phone=phone, full_name="Walk-in Guest", role="user", is_verified=False))
        db.commit()

    request = client.post("/auth/otp/request", json={"phone": phone, "role": "owner"})
    assert request.status_code == 403
    assert request.json()["detail"] == (
        "This phone number is linked to an unverified booking record. "
        "Please verify your account as a customer first."
    )

    with TestingSessionLocal() as db:
        user = db.execute(select(User).where(User.phone == phone)).scalar_one()
        assert user.role == "user"
        assert user.is_verified is False
        assert user.hashed_password is None
