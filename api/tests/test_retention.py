"""Scheduled retention (PRD v2 7.18): the worker's daily run and the CSV preview of what it deletes."""

import csv
import io
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

import email_worker
import main as api_main
from conftest import merchant, product, store, verify_email
from models import (
    AuditLog,
    Conversation,
    Customer,
    CustomerToken,
    EmailOutbox,
    EmailVerificationToken,
    LoginSession,
    Message,
    Order,
    OrderHistoryToken,
    PasswordResetToken,
    Store,
    StorefrontEvent,
    User,
)


def shop_with_history(client, email, slug, retention_days=0):
    """A store holding one message, one audit row and two storefront steps on each side of a 30-day cutoff."""
    owner = merchant(client, email)
    shop = store(client, owner, slug=slug)
    item = product(client, owner, slug)
    placed = client.post(
        f"/stores/{slug}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "buyer@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": item["id"], "quantity": 1}],
        },
    )
    assert placed.status_code == 201, placed.text
    if retention_days:
        changed = client.patch(f"/stores/{slug}/settings", headers=owner, json={"currency": "USD", "retention_days": retention_days})
        assert changed.status_code == 200, changed.text
    now = datetime.now(timezone.utc)
    old, recent = now - timedelta(days=31), now - timedelta(days=28)
    with client.test_session_factory() as db:
        order = db.scalar(select(Order).where(Order.order_number == placed.json()["order_number"]))
        chat = Conversation(
            store_id=order.store_id, order_id=order.id, customer_name="Buyer Name", customer_email="buyer@example.com", customer_token_hash=(slug * 64)[:64]
        )
        db.add(chat)
        db.flush()
        for when, label in ((old, "old"), (recent, "recent")):
            db.add(Message(conversation_id=chat.id, sender="customer", body=f"{label} question at {slug}", created_at=when))
            db.add(AuditLog(store_id=order.store_id, action=f"test.{label}", resource_type="store", resource_id=slug, created_at=when))
            db.add_all(StorefrontEvent(store_id=order.store_id, session_id=f"{label}-tab", event_type="store_view", created_at=when) for _ in range(2))
        db.commit()
    return owner, shop


def kept(client, slug):
    """(message bodies, hand-made audit actions, event sessions) still stored for one store."""
    with client.test_session_factory() as db:
        store_id = db.scalar(select(Store.id).where(Store.slug == slug))
        return (
            sorted(db.scalars(select(Message.body).join(Conversation).where(Conversation.store_id == store_id))),
            sorted(db.scalars(select(AuditLog.action).where(AuditLog.store_id == store_id, AuditLog.action.like("test.%")))),
            sorted(set(db.scalars(select(StorefrontEvent.session_id).where(StorefrontEvent.store_id == store_id)))),
        )


def preview(client, headers, slug, **params):
    response = client.get(f"/stores/{slug}/retention/preview.csv", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return list(csv.reader(io.StringIO(response.text.lstrip("﻿"))))[1:]


def test_daily_retention_run_deletes_only_expired_rows_of_stores_that_opted_in(client):
    shop_with_history(client, "a@example.com", "opted-in", retention_days=30)
    shop_with_history(client, "b@example.com", "keeps-all")
    shop_with_history(client, "c@example.com", "frozen", retention_days=30)
    shop_with_history(client, "d@example.com", "owner-frozen", retention_days=30)
    everything = (["old question at frozen", "recent question at frozen"], ["test.old", "test.recent"], ["old-tab", "recent-tab"])
    with client.test_session_factory() as db:
        db.scalar(select(Store).where(Store.slug == "frozen")).suspended_at = datetime.now(timezone.utc)
        db.scalar(select(User).where(User.email == "d@example.com")).suspended_at = datetime.now(timezone.utc)
        db.commit()
        assert api_main.apply_retention_policies(db) == 1
        assert api_main.apply_retention_policies(db) == 0  # nothing left past the cutoff, so no second audit row either
        opted_in = db.scalar(select(Store.id).where(Store.slug == "opted-in"))
        runs = db.scalars(select(AuditLog).where(AuditLog.store_id == opted_in, AuditLog.action == "retention.applied")).all()
        assert len(runs) == 1 and runs[0].actor_user_id is None
    assert kept(client, "opted-in") == (["recent question at opted-in"], ["test.recent"], ["recent-tab"])
    assert kept(client, "keeps-all") == tuple([row.replace("frozen", "keeps-all") for row in group] for group in everything)
    assert kept(client, "frozen") == everything  # suspended: its trail is evidence until the review ends
    # The owner's account is suspended, so they cannot even sign in to download the file first.
    assert kept(client, "owner-frozen") == tuple([row.replace("frozen", "owner-frozen") for row in group] for group in everything)


def test_one_stores_failed_retention_run_does_not_stop_or_undo_the_others(client, monkeypatch):
    shop_with_history(client, "a@example.com", "breaks", retention_days=30)
    shop_with_history(client, "b@example.com", "works", retention_days=30)
    real = api_main.apply_retention

    def flaky(db, shop, now):
        deleted = real(db, shop, now)  # the delete is issued first, so the rollback has something to undo
        if shop.slug == "breaks":
            raise RuntimeError("connection dropped")
        return deleted

    monkeypatch.setattr(api_main, "apply_retention", flaky)
    with client.test_session_factory() as db:
        assert api_main.apply_retention_policies(db) == 1
    assert kept(client, "breaks")[0] == ["old question at breaks", "recent question at breaks"]
    assert kept(client, "works")[0] == ["recent question at works"]


def test_retention_deletes_an_expired_messages_attachment_but_not_one_still_in_use(client, monkeypatch, tmp_path):
    monkeypatch.setattr(api_main.media, "LOCAL_MEDIA_ROOT", tmp_path)
    shop_with_history(client, "a@example.com", "files", retention_days=30)
    now = datetime.now(timezone.utc)
    with client.test_session_factory() as db:
        store_id = db.scalar(select(Store.id).where(Store.slug == "files"))
        chat = db.scalar(select(Conversation).where(Conversation.store_id == store_id))
        keys = {name: f"messages/{store_id}/{name * 32}.png" for name in "abcd"}
        for key in keys.values():
            api_main.media.save_local(key, b"\x89PNG")
        old, recent = now - timedelta(days=31), now - timedelta(days=1)
        # a: expired, its own file. b: expired, but the buyer sent the same upload again recently. c: recent only.
        # d: expired, and its file is already gone from storage.
        for key, when in ((keys["a"], old), (keys["b"], old), (keys["b"], recent), (keys["c"], recent), (keys["d"], old)):
            db.add(
                Message(
                    conversation_id=chat.id,
                    sender="customer",
                    body="photo",
                    attachment_key=key,
                    attachment_name="p.png",
                    attachment_type="image/png",
                    created_at=when,
                )
            )
        db.commit()
    (tmp_path / keys["d"]).unlink()
    with client.test_session_factory() as db:
        assert api_main.apply_retention_policies(db) == 1
    assert sorted(path.stem[0] for path in tmp_path.rglob("*.png")) == ["b", "c"]


def test_retention_deletes_a_conversation_it_emptied_with_the_buyers_name_and_email(client):
    owner, shop = shop_with_history(client, "a@example.com", "threads", retention_days=30)
    shop_with_history(client, "b@example.com", "other-threads", retention_days=30)
    old = datetime.now(timezone.utc) - timedelta(days=40)
    with client.test_session_factory() as db:
        live = db.scalar(select(Conversation).join(Store).where(Store.slug == "threads"))
        live.created_at = old  # old thread, but its recent message keeps it
        stale = Conversation(
            store_id=live.store_id,
            order_id=live.order_id,
            customer_name="Gone Buyer",
            customer_email="gone@example.com",
            customer_token_hash="s" * 64,
            created_at=old,
        )
        db.add(stale)
        db.flush()
        db.add(Message(conversation_id=stale.id, sender="customer", body="only old", created_at=old))
        other = db.scalar(select(Conversation).join(Store).where(Store.slug == "other-threads"))
        other.created_at = old
        db.commit()
    rows = preview(client, owner, "threads")
    assert [row[3] for row in rows if row[0] == "conversation"] == ["Gone Buyer <gone@example.com>"]
    assert client.post("/stores/threads/retention/apply", headers=owner).json()["deleted_conversations"] == 1
    with client.test_session_factory() as db:
        names = db.scalars(select(Conversation.customer_name).join(Store).where(Store.slug.in_(["threads", "other-threads"]))).all()
    assert sorted(names) == ["Buyer Name", "Buyer Name"]
    assert kept(client, "threads")[0] == ["recent question at threads"]


def test_a_storage_failure_does_not_stop_the_retention_run(client, monkeypatch):
    shop_with_history(client, "a@example.com", "storage-down", retention_days=30)
    with client.test_session_factory() as db:
        chat = db.scalar(select(Conversation).join(Store).where(Store.slug == "storage-down"))
        db.add(
            Message(
                conversation_id=chat.id,
                sender="customer",
                body="photo",
                attachment_key=f"messages/{chat.store_id}/{'e' * 32}.png",
                created_at=datetime.now(timezone.utc) - timedelta(days=40),
            )
        )
        db.commit()

    def down(key):
        raise ConnectionError("R2 unreachable")

    monkeypatch.setattr(api_main.media, "delete_object", down)
    with client.test_session_factory() as db:
        assert api_main.apply_retention_policies(db) == 1
    assert kept(client, "storage-down")[0] == ["recent question at storage-down"]


def test_worker_runs_retention_on_its_first_pass_and_retries_a_failed_run_within_the_hour(monkeypatch):
    class Stop(Exception):
        pass

    clock, runs = [1000.0], []

    def sweep():
        runs.append(clock[0])
        if len(runs) == 1:
            raise RuntimeError("database restarting")

    def idle():  # stands in for the outbox check that ends every loop pass
        clock[0] += 600
        if clock[0] > 1000 + 26 * 3600:
            raise Stop
        return True

    monkeypatch.setattr(email_worker.time, "monotonic", lambda: clock[0])  # 1000 s: a host that has been up under a day
    monkeypatch.setattr(email_worker, "sweep_store_retention", sweep)
    monkeypatch.setattr(email_worker, "deliver_one", idle)
    for other in ("sweep_unconfirmed_orders", "sweep_abandoned_carts", "purge_stale_rows"):
        monkeypatch.setattr(email_worker, other, lambda *args: {})
    monkeypatch.setattr(api_main, "check_public_app_url", lambda: None)
    monkeypatch.setattr(api_main, "configure_logging", lambda: None)
    with pytest.raises(Stop):
        email_worker.main()
    # First pass, the retry an hour after the failure, then the normal daily run a day after that success.
    assert runs == [1000.0, 1000.0 + 3600, 1000.0 + 3600 + 24 * 3600]


def test_retention_preview_lists_what_the_next_run_deletes_and_nothing_else(client):
    owner, shop = shop_with_history(client, "a@example.com", "opted-in")
    shop_with_history(client, "b@example.com", "other-shop", retention_days=30)
    slug = shop["slug"]
    with client.test_session_factory() as db:
        chat = db.scalar(select(Conversation).join(Store).where(Store.slug == slug))
        # Inside the period now, outside it by the time tomorrow's run comes.
        db.add(Message(conversation_id=chat.id, sender="store", body="due tomorrow", created_at=datetime.now(timezone.utc) - timedelta(days=29, hours=12)))
        db.commit()
    assert preview(client, owner, slug) == []  # no period saved, so nothing is scheduled to go

    rows = preview(client, owner, slug, retention_days=30)  # the merchant checks a period before saving it
    assert [row[0] for row in rows] == ["message", "message", "audit_log", "storefront_events"]
    message, due_tomorrow, audit_row, events = rows
    assert message[3] == "customer: old question at opted-in" and "Buyer Name" in message[2]
    assert due_tomorrow[3] == "store: due tomorrow"
    assert audit_row[3] == "test.old"
    assert events[3:] == ["store_view", "2"]
    assert "other-shop" not in str(rows)
    assert len(kept(client, slug)[0]) == 3  # a preview deletes nothing

    client.patch(f"/stores/{slug}/settings", headers=owner, json={"currency": "USD", "retention_days": 30})
    assert preview(client, owner, slug) == rows
    applied = client.post(f"/stores/{slug}/retention/apply", headers=owner).json()
    assert applied == {"deleted_messages": 1, "deleted_conversations": 0, "deleted_audit_logs": 1, "deleted_events": 2, "retention_days": 30}
    assert preview(client, owner, slug) == [due_tomorrow]  # today's run left it; it was already in yesterday's file
    assert kept(client, "other-shop")[0] == ["old question at other-shop", "recent question at other-shop"]

    # The file holds buyer messages and the audit trail: owner and manager only, and never another shop's staff.
    assert client.get(f"/stores/{slug}/retention/preview.csv").status_code == 401
    stranger = merchant(client, "stranger@example.com")
    assert client.get(f"/stores/{slug}/retention/preview.csv", headers=stranger).status_code == 404
    assert client.post(f"/stores/{slug}/team", headers=owner, json={"email": "help@example.com", "role": "support"}).status_code == 201
    support = merchant(client, "help@example.com")
    verify_email(client, support)
    assert client.get(f"/stores/{slug}/orders", headers=support).status_code == 200  # the invite works...
    assert client.get(f"/stores/{slug}/retention/preview.csv", headers=support).status_code == 404  # ...but not for this
    assert client.get(f"/stores/{slug}/retention/preview.csv", headers=owner, params={"retention_days": 0}).status_code == 422


def test_hourly_purge_drops_expired_tokens_and_finished_old_email(client):
    owner = merchant(client, "tokens@example.com")
    store(client, owner, slug="token-shop")
    now = datetime.now(timezone.utc)
    expired, live = now - email_worker.TOKEN_GRACE - timedelta(hours=1), now + timedelta(hours=1)
    old, recent = now - email_worker.EMAIL_RETENTION - timedelta(days=1), now - timedelta(days=1)
    with client.test_session_factory() as db:
        user_id = db.scalar(select(User.id).where(User.email == "tokens@example.com"))
        store_id = db.scalar(select(Store.id).where(Store.slug == "token-shop"))
        customer = Customer(store_id=store_id, email="buyer@example.com", password_hash="x")
        db.add(customer)
        db.flush()
        for label, when in (("e", expired), ("f", live)):
            db.add_all(
                [
                    LoginSession(token_hash=label * 64, user_id=user_id, expires_at=when),
                    PasswordResetToken(token_hash=label * 64, user_id=user_id, expires_at=when, used_at=now),  # used or not, it goes
                    EmailVerificationToken(token_hash=label * 64, user_id=user_id, expires_at=when),
                    CustomerToken(token_hash=label * 64, customer_id=customer.id, purpose="session", expires_at=when),
                    OrderHistoryToken(token_hash=label * 64, store_id=store_id, email="buyer@example.com", expires_at=when),
                ]
            )
        for key, status, when in (("old-sent", "sent", old), ("old-failed", "failed", old), ("old-pending", "pending", old), ("new-sent", "sent", recent)):
            db.add(EmailOutbox(event_key=f"test:{key}", recipient="buyer@example.com", subject="s", body="b", status=status, created_at=when))
        db.commit()

        purged = {table: n for table, n in email_worker.purge_stale_rows(db, now).items() if n}
        assert purged == {
            "login_sessions": 1,
            "password_reset_tokens": 1,
            "email_verification_tokens": 1,
            "customer_tokens": 1,
            "order_history_tokens": 1,
            "email_outbox": 2,
        }
        for model in (LoginSession, PasswordResetToken, EmailVerificationToken, CustomerToken, OrderHistoryToken):
            hashes = set(db.scalars(select(model.token_hash)).all())
            assert "f" * 64 in hashes and "e" * 64 not in hashes, model.__tablename__
        # A pending row is still owed a delivery however old it is.
        assert sorted(db.scalars(select(EmailOutbox.event_key).where(EmailOutbox.event_key.like("test:%"))).all()) == ["test:new-sent", "test:old-pending"]
