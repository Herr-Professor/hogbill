from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DDL,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Session, relationship, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.types import JSON


PRODUCT_KEYS = (
    "product_analytics",
    "session_replay",
    "feature_flags",
    "ai_observability",
)

BILLING_STATUSES = (
    "ok",
    "approaching_limit",
    "over_limit",
    "billing_blocked",
)

USAGE_EVENT_STATUSES = ("pending", "priced", "failed", "duplicate")
INVOICE_SOURCES = ("internal", "stripe_mock")
RECONCILIATION_STATUSES = ("running", "completed", "failed")

DEFAULT_USAGE_LIMIT = int(os.getenv("USAGE_LIMIT_DEFAULT", "2000000"))

JSONB_COMPAT = JSON().with_variant(JSONB, "postgresql")

naming_convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=naming_convention)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


def normalize_database_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url.removeprefix("postgresql://")
    return url


class Base(DeclarativeBase):
    metadata = metadata


class TimestampMixin:
    created_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class Organization(TimestampMixin, Base):
    __tablename__ = "organizations"

    id = Column(String(36), primary_key=True, default=new_uuid)
    name = Column(Text, nullable=False)
    slug = Column(Text, nullable=False, unique=True)
    billing_status = Column(String(32), nullable=False, default="ok")
    usage_limit_threshold = Column(BigInteger, nullable=False, default=DEFAULT_USAGE_LIMIT)

    usage_events = relationship("UsageEvent", back_populates="organization")
    ledger_entries = relationship("UsageLedgerEntry", back_populates="organization")

    __table_args__ = (
        CheckConstraint(
            "billing_status IN ('ok','approaching_limit','over_limit','billing_blocked')",
            name="billing_status_allowed",
        ),
        CheckConstraint("usage_limit_threshold > 0", name="usage_limit_positive"),
    )


class Product(TimestampMixin, Base):
    __tablename__ = "products"

    id = Column(String(36), primary_key=True, default=new_uuid)
    key = Column(String(64), nullable=False, unique=True)
    display_name = Column(Text, nullable=False)
    unit_label = Column(String(32), nullable=False)

    pricing_versions = relationship("PricingVersion", back_populates="product")

    __table_args__ = (
        CheckConstraint(
            "key IN ('product_analytics','session_replay','feature_flags','ai_observability')",
            name="product_key_allowed",
        ),
        CheckConstraint("unit_label IN ('event','recording','request','token')", name="unit_label_allowed"),
    )


class PricingVersion(TimestampMixin, Base):
    __tablename__ = "pricing_versions"

    id = Column(String(36), primary_key=True, default=new_uuid)
    product_id = Column(String(36), ForeignKey("products.id"), nullable=False)
    effective_from = Column(DateTime(timezone=True), nullable=False)
    effective_until = Column(DateTime(timezone=True), nullable=True)
    free_tier_units = Column(BigInteger, nullable=False, default=0)
    price_per_unit = Column(Numeric(20, 10), nullable=False)

    product = relationship("Product", back_populates="pricing_versions")

    __table_args__ = (
        CheckConstraint("free_tier_units >= 0", name="free_tier_nonnegative"),
        CheckConstraint("price_per_unit >= 0", name="price_nonnegative"),
        CheckConstraint(
            "effective_until IS NULL OR effective_until > effective_from",
            name="effective_range_valid",
        ),
        Index("ix_pricing_versions_lookup", "product_id", "effective_from", "effective_until"),
    )


class UsageEvent(TimestampMixin, Base):
    __tablename__ = "usage_events"

    id = Column(String(36), primary_key=True, default=new_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    product_id = Column(String(36), ForeignKey("products.id"), nullable=False)
    event_id = Column(Text, nullable=False)
    idempotency_key = Column(Text, nullable=False, unique=True)
    units = Column(BigInteger, nullable=False)
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    received_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    properties = Column(JSONB_COMPAT, nullable=False, default=dict)
    pricing_version_id = Column(String(36), ForeignKey("pricing_versions.id"), nullable=True)
    status = Column(String(32), nullable=False, default="pending")

    organization = relationship("Organization", back_populates="usage_events")
    product = relationship("Product")
    pricing_version = relationship("PricingVersion")
    ledger_entry = relationship("UsageLedgerEntry", back_populates="usage_event", uselist=False)

    __table_args__ = (
        UniqueConstraint("event_id", "organization_id", name="uq_usage_events_event_org"),
        CheckConstraint("units > 0", name="units_positive"),
        CheckConstraint("status IN ('pending','priced','failed','duplicate')", name="usage_event_status_allowed"),
        Index("ix_usage_events_org_product_occurred", "organization_id", "product_id", "occurred_at"),
    )


class UsageLedgerEntry(TimestampMixin, Base):
    __tablename__ = "usage_ledger_entries"

    id = Column(String(36), primary_key=True, default=new_uuid)
    usage_event_id = Column(String(36), ForeignKey("usage_events.id"), nullable=False, unique=True)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    product_id = Column(String(36), ForeignKey("products.id"), nullable=False)
    pricing_version_id = Column(String(36), ForeignKey("pricing_versions.id"), nullable=True)
    units = Column(BigInteger, nullable=False)
    unit_price = Column(Numeric(20, 10), nullable=True)
    amount_usd = Column(Numeric(20, 10), nullable=False, default=Decimal("0"))
    billing_period = Column(String(7), nullable=False)

    usage_event = relationship("UsageEvent", back_populates="ledger_entry")
    organization = relationship("Organization", back_populates="ledger_entries")
    product = relationship("Product")
    pricing_version = relationship("PricingVersion")

    __table_args__ = (
        CheckConstraint("units > 0", name="ledger_units_positive"),
        CheckConstraint("amount_usd >= 0", name="ledger_amount_nonnegative"),
        CheckConstraint("billing_period LIKE '____-__'", name="billing_period_format"),
        Index("ix_usage_ledger_period", "organization_id", "product_id", "billing_period"),
    )


class InvoiceLineItem(TimestampMixin, Base):
    __tablename__ = "invoice_line_items"

    id = Column(String(36), primary_key=True, default=new_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    product_id = Column(String(36), ForeignKey("products.id"), nullable=False)
    source = Column(String(32), nullable=False)
    billing_period = Column(String(7), nullable=False)
    quantity = Column(BigInteger, nullable=False)
    amount_usd = Column(Numeric(20, 10), nullable=False)
    invoice_ref = Column(Text, nullable=True)

    organization = relationship("Organization")
    product = relationship("Product")

    __table_args__ = (
        CheckConstraint("source IN ('internal','stripe_mock')", name="invoice_source_allowed"),
        CheckConstraint("quantity >= 0", name="invoice_quantity_nonnegative"),
        CheckConstraint("amount_usd >= 0", name="invoice_amount_nonnegative"),
        CheckConstraint("billing_period LIKE '____-__'", name="invoice_period_format"),
        Index("ix_invoice_line_lookup", "organization_id", "product_id", "billing_period"),
    )


class CreditGrant(TimestampMixin, Base):
    __tablename__ = "credit_grants"

    id = Column(String(36), primary_key=True, default=new_uuid)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    amount_usd = Column(Numeric(20, 10), nullable=False)
    reason = Column(Text, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)

    organization = relationship("Organization")

    __table_args__ = (CheckConstraint("amount_usd > 0", name="credit_grant_positive"),)


class CreditConsumption(TimestampMixin, Base):
    __tablename__ = "credit_consumptions"

    id = Column(String(36), primary_key=True, default=new_uuid)
    credit_grant_id = Column(String(36), ForeignKey("credit_grants.id"), nullable=False)
    ledger_entry_id = Column(String(36), ForeignKey("usage_ledger_entries.id"), nullable=False)
    amount_consumed = Column(Numeric(20, 10), nullable=False)

    credit_grant = relationship("CreditGrant")
    ledger_entry = relationship("UsageLedgerEntry")

    __table_args__ = (CheckConstraint("amount_consumed >= 0", name="credit_consumption_nonnegative"),)


class ReconciliationRun(TimestampMixin, Base):
    __tablename__ = "reconciliation_runs"

    id = Column(String(36), primary_key=True, default=new_uuid)
    billing_period = Column(String(7), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False, default=utcnow)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    orgs_checked = Column(Integer, nullable=False, default=0)
    orgs_clean = Column(Integer, nullable=False, default=0)
    orgs_with_errors = Column(Integer, nullable=False, default=0)
    status = Column(String(32), nullable=False, default="running")

    errors = relationship("ReconciliationError", back_populates="run")

    __table_args__ = (
        CheckConstraint("billing_period LIKE '____-__'", name="reconciliation_period_format"),
        CheckConstraint("status IN ('running','completed','failed')", name="reconciliation_status_allowed"),
    )


class ReconciliationError(TimestampMixin, Base):
    __tablename__ = "reconciliation_errors"

    id = Column(String(36), primary_key=True, default=new_uuid)
    run_id = Column(String(36), ForeignKey("reconciliation_runs.id"), nullable=False)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    error_type = Column(String(64), nullable=False)
    detail = Column(JSONB_COMPAT, nullable=False, default=dict)
    human_summary = Column(Text, nullable=False)

    run = relationship("ReconciliationRun", back_populates="errors")
    organization = relationship("Organization")

    __table_args__ = (
        CheckConstraint(
            "error_type IN ("
            "'quantity_mismatch','amount_mismatch','missing_invoice_line','duplicate_invoice_line',"
            "'stale_pricing_version','credit_pool_mismatch','post_cutoff_usage','unpriced_usage'"
            ")",
            name="reconciliation_error_type_allowed",
        ),
    )


class FailedEvent(TimestampMixin, Base):
    __tablename__ = "failed_events"

    id = Column(String(36), primary_key=True, default=new_uuid)
    usage_event_id = Column(String(36), ForeignKey("usage_events.id"), nullable=True)
    task_name = Column(Text, nullable=False)
    exception_detail = Column(Text, nullable=False)
    attempts = Column(Integer, nullable=False, default=3)

    usage_event = relationship("UsageEvent")


class PendingEvent(TimestampMixin, Base):
    __tablename__ = "pending_events"

    id = Column(String(36), primary_key=True, default=new_uuid)
    usage_event_id = Column(String(36), ForeignKey("usage_events.id"), nullable=False, unique=True)
    reason = Column(Text, nullable=False)

    usage_event = relationship("UsageEvent")


@event.listens_for(UsageLedgerEntry, "before_update", propagate=True)
def prevent_ledger_update(mapper: Any, connection: Any, target: UsageLedgerEntry) -> None:
    raise ValueError("usage_ledger_entries are immutable; corrections must use credits or adjustments")


@event.listens_for(UsageLedgerEntry, "before_delete", propagate=True)
def prevent_ledger_delete(mapper: Any, connection: Any, target: UsageLedgerEntry) -> None:
    raise ValueError("usage_ledger_entries are immutable; corrections must use credits or adjustments")


event.listen(
    UsageLedgerEntry.__table__,
    "after_create",
    DDL(
        """
        CREATE TRIGGER prevent_usage_ledger_entries_update
        BEFORE UPDATE ON usage_ledger_entries
        BEGIN
            SELECT RAISE(ABORT, 'usage_ledger_entries are immutable');
        END
        """
    ).execute_if(dialect="sqlite"),
)

event.listen(
    UsageLedgerEntry.__table__,
    "after_create",
    DDL(
        """
        CREATE TRIGGER prevent_usage_ledger_entries_delete
        BEFORE DELETE ON usage_ledger_entries
        BEGIN
            SELECT RAISE(ABORT, 'usage_ledger_entries are immutable');
        END
        """
    ).execute_if(dialect="sqlite"),
)

event.listen(
    UsageLedgerEntry.__table__,
    "after_create",
    DDL(
        """
        CREATE OR REPLACE FUNCTION prevent_usage_ledger_entries_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'usage_ledger_entries are immutable';
        END;
        $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS prevent_usage_ledger_entries_mutation ON usage_ledger_entries;
        CREATE TRIGGER prevent_usage_ledger_entries_mutation
        BEFORE UPDATE OR DELETE ON usage_ledger_entries
        FOR EACH ROW EXECUTE FUNCTION prevent_usage_ledger_entries_mutation();
        """
    ).execute_if(dialect="postgresql"),
)


def make_engine(database_url: str | None = None) -> Engine:
    url = normalize_database_url(database_url or os.getenv("DATABASE_URL", "sqlite:///./hogbill.db"))
    kwargs: dict[str, Any] = {"future": True, "pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in url:
            kwargs["poolclass"] = StaticPool
    return create_engine(url, **kwargs)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)


def configure_database(database_url: str | None = None) -> Engine:
    global engine
    engine = make_engine(database_url)
    SessionLocal.configure(bind=engine)
    return engine


def init_db(drop: bool = False, bind: Engine | None = None) -> None:
    active_engine = bind or engine
    if drop:
        Base.metadata.drop_all(active_engine)
    Base.metadata.create_all(active_engine)


def get_db_session() -> Session:
    return SessionLocal()


def safe_commit(session: Session) -> None:
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise


def decimal_to_str(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, "f")
