import os
from collections.abc import Callable, Generator
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("APP_ENV", "dev")

# Load .env so TEST_DATABASE_URL is available, then force DATABASE_URL to test DB.
from dotenv import load_dotenv

load_dotenv()
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/venue_booking_test",
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["SECRET_KEY"] = os.environ.get("SECRET_KEY", "test-secret-key-for-tests-32chars")

from app.core.config import settings  # noqa: E402

settings.DATABASE_URL = TEST_DATABASE_URL
settings.TEST_DATABASE_URL = TEST_DATABASE_URL

import app.core.database as database  # noqa: E402
from app.core.database import Base, get_db  # noqa: E402
import app.models.user  # noqa: F401, E402
from app.main import app as fastapi_app  # noqa: E402
from app.services import auth_service  # noqa: E402

test_engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)

database.engine = test_engine
database.SessionLocal = TestingSessionLocal


def override_get_db() -> Generator[Session, None, None]:
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture(scope="session", autouse=True)
def setup_database() -> Generator[None, None, None]:
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    yield
    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture()
def advance_otp_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Move the OTP service clock forward without sleeping through the cooldown."""
    real_now = auth_service._utc_now
    state = {"offset_seconds": 0}

    def shifted_now() -> datetime:
        return real_now() + timedelta(seconds=state["offset_seconds"])

    def advance(seconds: int) -> None:
        state["offset_seconds"] += seconds

    monkeypatch.setattr(auth_service, "_utc_now", shifted_now)
    return advance


@pytest.fixture()
def client() -> Generator[TestClient, None, None]:
    # Isolate each test here; the app lifespan must never drop tables on restart.
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    fastapi_app.dependency_overrides[get_db] = override_get_db
    with TestClient(fastapi_app) as test_client:
        yield test_client
    fastapi_app.dependency_overrides.clear()

