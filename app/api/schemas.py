from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.billing.models import PRODUCT_KEYS


class UsageEventIn(BaseModel):
    organization_id: str
    product: str
    event_id: str
    idempotency_key: str
    units: int = Field(gt=0)
    occurred_at: datetime
    properties: dict[str, Any] = Field(default_factory=dict)

    @field_validator("product")
    @classmethod
    def known_product(cls, value: str) -> str:
        if value not in PRODUCT_KEYS:
            raise ValueError(f"unknown product: {value}")
        return value


class UsageEventOut(BaseModel):
    usage_event_id: str
    event_id: str
    idempotency_status: str
    pricing_version_id: str | None = None
    ledger_entry_id: str | None = None


class BatchUsageEventsIn(BaseModel):
    events: list[UsageEventIn] = Field(min_length=1, max_length=1000)


class BatchUsageEventsOut(BaseModel):
    accepted: int
    duplicates: int
    conflicts: int
    failed: int


class ProductUsageOut(BaseModel):
    product: str
    units_consumed: int
    free_tier_remaining: int
    billable_units: int
    estimated_charge: Decimal


class OrganizationUsageOut(BaseModel):
    organization_id: str
    billing_period: str
    billing_status: str
    products: list[ProductUsageOut]


class FlagDecisionOut(BaseModel):
    enabled: bool
    reason: str | None = None


class ReconciliationRunIn(BaseModel):
    billing_period: str
    dry_run: bool = False

    @field_validator("billing_period")
    @classmethod
    def period_format(cls, value: str) -> str:
        parts = value.split("-")
        if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
            raise ValueError("billing_period must use YYYY-MM format")
        int(parts[0])
        month = int(parts[1])
        if month < 1 or month > 12:
            raise ValueError("billing_period month must be 01 through 12")
        return value


class ReconciliationErrorOut(BaseModel):
    organization_id: str
    error_type: str
    detail: dict[str, Any]
    human_summary: str


class ReconciliationRunOut(BaseModel):
    run_id: str
    billing_period: str
    status: str
    report: str
    errors: list[ReconciliationErrorOut]


class DashboardSummaryOut(BaseModel):
    total_events_ingested: int
    total_orgs: int
    duplicate_event_rate: float
    reconciliation_error_rate: float
    total_revenue_by_product: dict[str, Decimal]
    orgs_at_or_over_limit: int
