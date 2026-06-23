from __future__ import annotations

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

import pytest

from app.billing.ledger import get_period_total, write_ledger_entry
from app.billing.models import UsageLedgerEntry
from tests.conftest import create_usage_event


def test_attempting_to_update_ledger_entry_raises(db_session):
    session, orgs, products = db_session
    create_usage_event(session, orgs[0], products["feature_flags"], "immutable-update", 10)
    entry = session.execute(select(UsageLedgerEntry)).scalar_one()
    with pytest.raises(Exception):
        session.execute(update(UsageLedgerEntry).where(UsageLedgerEntry.id == entry.id).values(units=11))
        session.commit()
    session.rollback()


def test_attempting_to_delete_ledger_entry_raises(db_session):
    session, orgs, products = db_session
    create_usage_event(session, orgs[0], products["feature_flags"], "immutable-delete", 10)
    entry = session.execute(select(UsageLedgerEntry)).scalar_one()
    with pytest.raises(Exception):
        session.execute(delete(UsageLedgerEntry).where(UsageLedgerEntry.id == entry.id))
        session.commit()
    session.rollback()


def test_writing_same_usage_event_twice_raises_integrity_error(db_session):
    session, orgs, products = db_session
    event = create_usage_event(session, orgs[0], products["feature_flags"], "double-write", 10)
    with pytest.raises(IntegrityError):
        write_ledger_entry(session, event)


def test_ledger_totals_are_deterministic(db_session):
    session, orgs, products = db_session
    create_usage_event(session, orgs[0], products["ai_observability"], "deterministic-1", 100)
    create_usage_event(session, orgs[0], products["ai_observability"], "deterministic-2", 200)
    first = get_period_total(session, orgs[0].id, products["ai_observability"].id, "2026-06")
    second = get_period_total(session, orgs[0].id, products["ai_observability"].id, "2026-06")
    assert first == second
    assert first["units"] == 300
