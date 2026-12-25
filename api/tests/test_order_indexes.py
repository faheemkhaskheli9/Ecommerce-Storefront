import importlib.util
from pathlib import Path

from sqlalchemy import inspect, text

from database import get_db
from main import app
from models import Order


def get_engine():
    session = next(app.dependency_overrides[get_db]())
    try:
        return session.get_bind()
    finally:
        session.close()


def order_indexes():
    return {index["name"]: index["column_names"] for index in inspect(get_engine()).get_indexes("orders")}


def test_orders_have_composite_indexes_for_buyer_lookup_and_cod_risk(client):
    indexes = order_indexes()
    assert indexes["ix_orders_store_buyer_email"] == ["store_id", "buyer_email"]
    assert indexes["ix_orders_store_buyer_phone_status"] == ["store_id", "buyer_phone", "status"]


def test_migration_creates_the_same_indexes_as_the_model():
    path = Path(__file__).parent.parent / "migrations" / "versions" / "20261024_order_buyer_indexes.py"
    spec = importlib.util.spec_from_file_location("order_indexes_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    from_model = {index.name: [column.name for column in index.columns] for index in Order.__table__.indexes if index.name.startswith("ix_orders_store_buyer")}
    assert dict(migration.INDEXES) == from_model


def test_buyer_lookups_use_the_new_indexes_on_sqlite(client):
    if get_engine().dialect.name != "sqlite":
        return
    with get_engine().connect() as connection:
        by_email = connection.execute(text("EXPLAIN QUERY PLAN SELECT id FROM orders WHERE store_id = 1 AND buyer_email = 'a@example.com'")).all()
        by_phone = connection.execute(
            text(
                "EXPLAIN QUERY PLAN SELECT buyer_phone, status, count(id) FROM orders WHERE store_id = 1 AND buyer_phone IN ('1') "
                "AND status IN ('cancelled') GROUP BY buyer_phone, status"
            )
        ).all()
    assert "ix_orders_store_buyer_email" in str(by_email)
    assert "ix_orders_store_buyer_phone_status" in str(by_phone)
