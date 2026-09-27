import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base, get_db
from main import app
from models import EmailOutbox

# CI sets this to a PostgreSQL URL so tests also run against the production database engine.
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def advance_payments_on(monkeypatch):
    # Advance payments ship off by default; the existing advance tests exercise the feature, and the
    # default-off case deletes this in its own test.
    monkeypatch.setenv("ADVANCE_PAYMENTS_ENABLED", "1")


@pytest.fixture
def client():
    if TEST_DATABASE_URL:
        engine = create_engine(TEST_DATABASE_URL)
    else:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    TestingSession = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    Base.metadata.create_all(engine)

    def override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as test_client:
        test_client.test_session_factory = TestingSession
        yield test_client
    app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


def merchant(client, email="owner@example.com"):
    response = client.post("/auth/register", json={"email": email, "password": "correct-horse-30"})
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def store(client, headers, name="Sunday Goods", slug="sunday-goods"):
    response = client.post("/stores", headers=headers, json={"name": name, "slug": slug, "description": "Handmade goods for everyday."})
    assert response.status_code == 201, response.text
    return response.json()


def product(client, headers, slug, name="Linen tote", price="25.00", inventory=4):
    response = client.post(f"/stores/{slug}/products", headers=headers, json={"name": name, "price": price, "inventory": inventory, "category": "Accessories"})
    assert response.status_code == 201, response.text
    return response.json()


def verification_token(client, headers):
    """Requests a verification email for the given user's headers and returns the raw token from the outbox."""
    user_id = client.get("/auth/me", headers=headers).json()["id"]
    assert client.post("/auth/email-verification/request", headers=headers).status_code == 200
    with client.test_session_factory() as db:
        message = db.scalar(select(EmailOutbox).where(EmailOutbox.event_key.like(f"email-verification:{user_id}:%")).order_by(EmailOutbox.id.desc()))
        return message.body.split("verify_email=", 1)[1].split()[0]


def verify_email(client, headers):
    """Drives the real email-verification token flow (request -> outbox -> confirm) for the given user's headers."""
    confirmed = client.post("/auth/email-verification/confirm", headers=headers, json={"token": verification_token(client, headers)})
    assert confirmed.status_code == 200, confirmed.text
    return confirmed.json()
