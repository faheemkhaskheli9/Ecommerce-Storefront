import pytest
from sqlalchemy import select

from conftest import merchant, product, store, verify_email
from models import AbuseReport, AuditLog

PASSWORD = "correct-horse-30"


@pytest.fixture
def admin(client, monkeypatch):
    """A verified operator named in PLATFORM_ADMIN_EMAILS; the role lives in the environment, not the database."""
    monkeypatch.setenv("PLATFORM_ADMIN_EMAILS", "ops@marketday.test, spare@marketday.test")
    headers = merchant(client, "ops@marketday.test")
    verify_email(client, headers)
    return headers


@pytest.fixture
def shop(client):
    headers = merchant(client)
    created = store(client, headers)
    product(client, headers, created["slug"])
    return headers, created


def suspend(client, admin, slug, reason="Counterfeit listings", password=PASSWORD, suspended=True):
    return client.post(f"/admin/stores/{slug}/suspension", headers=admin, json={"suspended": suspended, "reason": reason, "password": password})


def test_tenant_users_cannot_reach_the_admin_console(client, admin, shop):
    merchant_headers, created = shop
    for method, path in [
        ("get", "/admin/search?q=sunday"),
        ("get", "/admin/diagnostics"),
        ("get", "/admin/reports"),
        ("get", "/admin/audit-logs"),
        ("get", f"/admin/stores/{created['slug']}"),
    ]:
        assert getattr(client, method)(path, headers=merchant_headers).status_code == 404, path
    assert suspend(client, merchant_headers, created["slug"]).status_code == 404
    assert client.get("/admin/search?q=sunday").status_code == 401


def test_admin_role_needs_a_verified_email(client, monkeypatch):
    monkeypatch.setenv("PLATFORM_ADMIN_EMAILS", "unverified@marketday.test")
    headers = merchant(client, "unverified@marketday.test")
    assert client.get("/admin/diagnostics", headers=headers).status_code == 404


def test_search_finds_tenants_and_masks_buyer_contact(client, admin, shop):
    merchant_headers, created = shop
    order = client.post(
        f"/stores/{created['slug']}/orders",
        json={
            "buyer_name": "Ada Lovelace",
            "buyer_email": "ada@example.com",
            "buyer_phone": "+12025550101",
            "delivery_address": "12 Analytical Way",
            "items": [{"product_id": 1, "quantity": 1}],
        },
    )
    assert order.status_code == 201, order.text

    found = client.get("/admin/search?q=sunday", headers=admin)
    assert found.status_code == 200, found.text
    assert [row["slug"] for row in found.json()["stores"]] == ["sunday-goods"]
    assert found.json()["stores"][0]["owner_email"] == "owner@example.com"

    by_buyer = client.get("/admin/search?q=ada@example.com", headers=admin).json()
    assert by_buyer["orders"][0]["buyer_email"] == "a**@example.com"
    assert "ada@example.com" not in str(by_buyer["orders"])


def test_suspending_a_store_freezes_the_storefront_but_not_the_appeal(client, admin, shop):
    merchant_headers, created = shop
    slug = created["slug"]
    assert suspend(client, admin, slug).status_code == 200

    blocked = client.get(f"/stores/{slug}")
    assert blocked.status_code == 403
    assert "Counterfeit listings" in blocked.json()["detail"]
    assert client.get(f"/stores/{slug}/catalog").status_code == 403
    assert (
        client.post(
            f"/stores/{slug}/orders",
            json={
                "buyer_name": "Ada Lovelace",
                "buyer_email": "ada@example.com",
                "buyer_phone": "+12025550101",
                "delivery_address": "12 Analytical Way",
                "items": [{"product_id": 1, "quantity": 1}],
            },
        ).status_code
        == 403
    )

    # The merchant is frozen out of the store itself but still sees it listed, with the reason, so they can appeal.
    assert client.get(f"/stores/{slug}/orders", headers=merchant_headers).status_code == 403
    assert client.post(f"/stores/{slug}/products", headers=merchant_headers, json={"name": "New tote", "price": "10.00", "inventory": 1}).status_code == 403
    listed = client.get("/stores", headers=merchant_headers).json()[0]
    assert listed["suspended"] is True and listed["suspension_reason"] == "Counterfeit listings"

    assert suspend(client, admin, slug, suspended=False, reason="").status_code == 200
    assert client.get(f"/stores/{slug}").status_code == 200


def test_suspending_an_account_kills_its_sessions_and_logins(client, admin, shop):
    merchant_headers, _ = shop
    user_id = client.get("/auth/me", headers=merchant_headers).json()["id"]

    suspended = client.post(f"/admin/accounts/{user_id}/suspension", headers=admin, json={"suspended": True, "reason": "Payment fraud", "password": PASSWORD})
    assert suspended.status_code == 200, suspended.text
    assert client.get("/stores", headers=merchant_headers).status_code == 401  # session row was deleted

    login = client.post("/auth/login", json={"email": "owner@example.com", "password": PASSWORD})
    assert login.status_code == 403
    assert "Payment fraud" in login.json()["detail"]


def test_high_risk_actions_need_the_admin_password_and_a_reason(client, admin, shop):
    _, created = shop
    assert suspend(client, admin, created["slug"], password="wrong-password-99").status_code == 403
    assert suspend(client, admin, created["slug"], reason="").status_code == 422
    assert client.get(f"/stores/{created['slug']}").status_code == 200  # neither attempt took effect

    admin_id = client.get("/auth/me", headers=admin).json()["id"]
    self_suspend = client.post(f"/admin/accounts/{admin_id}/suspension", headers=admin, json={"suspended": True, "reason": "oops", "password": PASSWORD})
    assert self_suspend.status_code == 422


def test_abuse_reports_are_reviewed_and_resolved(client, admin, shop):
    merchant_headers, created = shop
    slug = created["slug"]
    filed = client.post(
        f"/stores/{slug}/reports", json={"reason": "counterfeit", "details": "Listing copies a brand", "reporter_email": "shopper@example.com", "product_id": 1}
    )
    assert filed.status_code == 202, filed.text

    # The report is platform-only: the merchant has no route to it, and the reporter is masked even for admins.
    open_reports = client.get("/admin/reports", headers=admin).json()
    assert len(open_reports) == 1
    assert open_reports[0]["store_slug"] == slug and open_reports[0]["product_id"] == 1
    assert open_reports[0]["reporter_email"] == "s******@example.com"

    report_id = open_reports[0]["id"]
    assert client.patch(f"/admin/reports/{report_id}", headers=admin, json={"status": "resolved"}).status_code == 422
    closed = client.patch(f"/admin/reports/{report_id}", headers=admin, json={"status": "resolved", "resolution": "Listing removed, merchant warned"})
    assert closed.status_code == 200, closed.text
    assert client.get("/admin/reports", headers=admin).json() == []
    assert client.get("/admin/reports?status=resolved", headers=admin).json()[0]["resolution"] == "Listing removed, merchant warned"

    with client.test_session_factory() as db:
        assert db.scalar(select(AbuseReport.resolved_by_user_id, AbuseReport.id)) is not None


def test_diagnostics_surface_delivery_and_domain_problems(client, admin, shop):
    merchant_headers, created = shop
    claimed = client.post(f"/stores/{created['slug']}/domain", headers=merchant_headers, json={"domain": "shop.example.com"})
    assert claimed.status_code == 200, claimed.text

    diagnostics = client.get("/admin/diagnostics", headers=admin)
    assert diagnostics.status_code == 200, diagnostics.text
    body = diagnostics.json()
    assert body["unverified_domains"] == [{"slug": created["slug"], "custom_domain": "shop.example.com"}]
    assert body["open_reports"] == 0 and body["suspended_stores"] == 0
    assert set(body) >= {"email_failed", "email_stuck_pending", "suspended_accounts", "recent_failures"}


def test_every_admin_access_and_change_is_logged_away_from_the_tenant(client, admin, shop):
    merchant_headers, created = shop
    assert client.get(f"/admin/stores/{created['slug']}", headers=admin).status_code == 200
    assert suspend(client, admin, created["slug"]).status_code == 200

    logs = client.get("/admin/audit-logs", headers=admin).json()
    actions = [row["action"] for row in logs]
    assert "admin.store.suspended" in actions
    assert any(row["action"] == "admin.access" and row["resource_id"] == f"/admin/stores/{created['slug']}" for row in logs)
    assert {row["actor_email"] for row in logs} == {"ops@marketday.test"}

    # The suspended tenant's own audit view must not reveal that the platform looked at them.
    with client.test_session_factory() as db:
        assert db.scalars(select(AuditLog.action).where(AuditLog.store_id.is_not(None), AuditLog.action.like("admin.%"))).all() == []


def test_the_access_log_does_not_store_what_the_admin_searched_for(client, admin, shop):
    """Search responses mask buyer emails, so the access log must not hand the same address back in full."""
    merchant_headers, created = shop
    placed = client.post(
        f"/stores/{created['slug']}/orders",
        json={
            "buyer_name": "Ada Lovelace",
            "buyer_email": "ada@example.com",
            "buyer_phone": "+12025550101",
            "delivery_address": "12 Analytical Way",
            "items": [{"product_id": 1, "quantity": 1}],
        },
    )
    assert placed.status_code == 201, placed.text
    assert client.get("/admin/search?q=ada@example.com", headers=admin).status_code == 200

    logs = client.get("/admin/audit-logs", headers=admin).json()
    searched = [row for row in logs if row["resource_id"].startswith("/admin/search")]
    assert searched, "the search itself must still be on the record"
    assert all("ada@example.com" not in row["resource_id"] for row in searched)
    with client.test_session_factory() as db:
        stored = db.scalars(select(AuditLog.resource_id).where(AuditLog.action == "admin.access")).all()
    assert all("ada@example.com" not in (value or "") for value in stored)
