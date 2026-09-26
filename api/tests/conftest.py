import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base, get_db
from main import app

# CI sets this to a PostgreSQL URL so tests also run against the production database engine.
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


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
