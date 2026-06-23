from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing import posthog_events
from app.billing.ledger import billing_period_for
from app.billing.models import (
    CreditConsumption,
    CreditGrant,
    InvoiceLineItem,
    Organization,
    PricingVersion,
    ReconciliationError,
    ReconciliationRun,
    UsageEvent,
    UsageLedgerEntry,
    utcnow,
)
from app.billing.pricing import pricing_was_active, resolve_pricing_version


ERROR_TYPES = {
    "quantity_mismatch",
    "amount_mismatch",
    "missing_invoice_line",
    "duplicate_invoice_line",
    "stale_pricing_version",
    "credit_pool_mismatch",
    "post_cutoff_usage",
    "unpriced_usage",
}


@dataclass(frozen=True)
class ReconciliationFinding:
    organization_id: str
    error_type: str
    detail: dict[str, Any]
    human_summary: str


@dataclass
class ReconciliationResult:
    run_id: str
    billing_period: str
    status: str
    report: str
    errors: list[ReconciliationFinding]


def period_bounds(billing_period: str) -> tuple[datetime, datetime]:
    year, month = [int(part) for part in billing_period.split("-")]
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return start, end


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value or 0))


def _clean_detail(detail: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key, value in detail.items():
        if isinstance(value, Decimal):
            cleaned[key] = format(value, "f")
        else:
            cleaned[key] = value
    return cleaned


def detect_reconciliation_errors(session: Session, billing_period: str) -> list[ReconciliationFinding]:
    session.flush()
    _, period_end = period_bounds(billing_period)
    findings: list[ReconciliationFinding] = []

    ledger_totals = {
        (org_id, product_id): (int(units or 0), _decimal(amount))
        for org_id, product_id, units, amount in session.execute(
            select(
                UsageLedgerEntry.organization_id,
                UsageLedgerEntry.product_id,
                func.coalesce(func.sum(UsageLedgerEntry.units), 0),
                func.coalesce(func.sum(UsageLedgerEntry.amount_usd), 0),
            )
            .where(UsageLedgerEntry.billing_period == billing_period)
            .group_by(UsageLedgerEntry.organization_id, UsageLedgerEntry.product_id)
        ).all()
    }

    invoice_groups: dict[tuple[str, str], list[InvoiceLineItem]] = {}
    for item in session.execute(
        select(InvoiceLineItem).where(InvoiceLineItem.billing_period == billing_period)
    ).scalars():
        invoice_groups.setdefault((item.organization_id, item.product_id), []).append(item)

    for key, (ledger_units, ledger_amount) in ledger_totals.items():
        org_id, product_id = key
        invoice_lines = invoice_groups.get(key, [])
        if not invoice_lines:
            findings.append(
                ReconciliationFinding(
                    org_id,
                    "missing_invoice_line",
                    {"product_id": product_id, "ledger_units": ledger_units, "ledger_amount_usd": ledger_amount},
                    f"Missing invoice line for organization {org_id} and product {product_id}.",
                )
            )
            continue
        invoice_units = sum(int(line.quantity or 0) for line in invoice_lines)
        invoice_amount = sum((_decimal(line.amount_usd) for line in invoice_lines), Decimal("0"))
        quantity_tolerance = max(Decimal("1"), Decimal(ledger_units)) * Decimal("0.0001")
        if abs(Decimal(invoice_units - ledger_units)) > quantity_tolerance:
            findings.append(
                ReconciliationFinding(
                    org_id,
                    "quantity_mismatch",
                    {
                        "product_id": product_id,
                        "ledger_quantity": ledger_units,
                        "invoice_quantity": invoice_units,
                    },
                    f"Quantity mismatch for organization {org_id} and product {product_id}.",
                )
            )
        if abs(invoice_amount - ledger_amount) > Decimal("0.01"):
            findings.append(
                ReconciliationFinding(
                    org_id,
                    "amount_mismatch",
                    {
                        "product_id": product_id,
                        "ledger_amount_usd": ledger_amount,
                        "invoice_amount_usd": invoice_amount,
                    },
                    f"Amount mismatch for organization {org_id} and product {product_id}.",
                )
            )

    for (org_id, product_id), invoice_lines in invoice_groups.items():
        if len(invoice_lines) > 1:
            findings.append(
                ReconciliationFinding(
                    org_id,
                    "duplicate_invoice_line",
                    {"product_id": product_id, "invoice_refs": [line.invoice_ref for line in invoice_lines]},
                    f"Duplicate invoice lines for organization {org_id} and product {product_id}.",
                )
            )

    for entry, event, version in session.execute(
        select(UsageLedgerEntry, UsageEvent, PricingVersion)
        .join(UsageEvent, UsageEvent.id == UsageLedgerEntry.usage_event_id)
        .outerjoin(PricingVersion, PricingVersion.id == UsageLedgerEntry.pricing_version_id)
        .where(UsageLedgerEntry.billing_period == billing_period)
    ).all():
        if entry.pricing_version_id is None:
            findings.append(
                ReconciliationFinding(
                    entry.organization_id,
                    "unpriced_usage",
                    {"ledger_entry_id": entry.id, "usage_event_id": event.id},
                    f"Unpriced usage exists for organization {entry.organization_id}.",
                )
            )
            continue
        if version is None or not pricing_was_active(version, event.occurred_at):
            findings.append(
                ReconciliationFinding(
                    entry.organization_id,
                    "stale_pricing_version",
                    {
                        "ledger_entry_id": entry.id,
                        "usage_event_id": event.id,
                        "pricing_version_id": entry.pricing_version_id,
                    },
                    f"Stale pricing version used for organization {entry.organization_id}.",
                )
            )
            continue
        resolved = resolve_pricing_version(session, entry.product_id, event.occurred_at)
        if resolved.id != entry.pricing_version_id:
            findings.append(
                ReconciliationFinding(
                    entry.organization_id,
                    "stale_pricing_version",
                    {
                        "ledger_entry_id": entry.id,
                        "expected_pricing_version_id": resolved.id,
                        "actual_pricing_version_id": entry.pricing_version_id,
                    },
                    f"Stale pricing version used for organization {entry.organization_id}.",
                )
            )
        cutoff = period_end
        if event.occurred_at.tzinfo is None and cutoff.tzinfo is not None:
            cutoff = cutoff.replace(tzinfo=None)
        if event.occurred_at >= cutoff:
            findings.append(
                ReconciliationFinding(
                    entry.organization_id,
                    "post_cutoff_usage",
                    {
                        "ledger_entry_id": entry.id,
                        "usage_event_id": event.id,
                        "occurred_at": event.occurred_at.isoformat(),
                        "billing_period": billing_period,
                    },
                    f"Post-cutoff usage was billed for organization {entry.organization_id}.",
                )
            )

    org_ids = set(ledger_org_id for ledger_org_id, _ in ledger_totals)
    for org_id in org_ids:
        granted = session.execute(
            select(func.coalesce(func.sum(CreditGrant.amount_usd), 0)).where(
                CreditGrant.organization_id == org_id,
                (CreditGrant.expires_at.is_(None)) | (CreditGrant.expires_at >= period_end),
            )
        ).scalar_one()
        consumed = session.execute(
            select(func.coalesce(func.sum(CreditConsumption.amount_consumed), 0))
            .join(UsageLedgerEntry, UsageLedgerEntry.id == CreditConsumption.ledger_entry_id)
            .where(
                UsageLedgerEntry.organization_id == org_id,
                UsageLedgerEntry.billing_period == billing_period,
            )
        ).scalar_one()
        if _decimal(consumed) > _decimal(granted):
            findings.append(
                ReconciliationFinding(
                    org_id,
                    "credit_pool_mismatch",
                    {"granted_usd": _decimal(granted), "consumed_usd": _decimal(consumed)},
                    f"Applied credits exceed available credit balance for organization {org_id}.",
                )
            )

    return findings


def build_summary_report(billing_period: str, errors: list[ReconciliationFinding]) -> str:
    if not errors:
        return f"Reconciliation for {billing_period} completed cleanly with zero detected errors."
    counts: dict[str, int] = {}
    org_ids: set[str] = set()
    for error in errors:
        counts[error.error_type] = counts.get(error.error_type, 0) + 1
        org_ids.add(error.organization_id)
    parts = ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
    return f"Reconciliation for {billing_period} found {len(errors)} errors across {len(org_ids)} organizations: {parts}."


def run_reconciliation(
    session: Session,
    billing_period: str,
    dry_run: bool = False,
    run_id: str | None = None,
) -> ReconciliationResult:
    findings = detect_reconciliation_errors(session, billing_period)
    report = build_summary_report(billing_period, findings)
    orgs_checked = session.execute(select(func.count(Organization.id))).scalar_one()
    orgs_with_errors = len({finding.organization_id for finding in findings})
    orgs_clean = max(0, int(orgs_checked or 0) - orgs_with_errors)

    if dry_run:
        return ReconciliationResult(
            run_id=run_id or "dry-run",
            billing_period=billing_period,
            status="completed",
            report=report,
            errors=findings,
        )

    run = session.get(ReconciliationRun, run_id) if run_id else None
    if run is None:
        run = ReconciliationRun(billing_period=billing_period)
        session.add(run)
        session.flush()

    existing_errors = session.execute(
        select(ReconciliationError).where(ReconciliationError.run_id == run.id)
    ).scalars().all()
    if existing_errors:
        existing_findings = [
            ReconciliationFinding(error.organization_id, error.error_type, error.detail, error.human_summary)
            for error in existing_errors
        ]
        return ReconciliationResult(
            run_id=run.id,
            billing_period=billing_period,
            status=run.status,
            report=build_summary_report(billing_period, existing_findings),
            errors=existing_findings,
        )

    run.status = "completed"
    run.completed_at = utcnow()
    run.orgs_checked = int(orgs_checked or 0)
    run.orgs_clean = orgs_clean
    run.orgs_with_errors = orgs_with_errors

    for finding in findings:
        error = ReconciliationError(
            run_id=run.id,
            organization_id=finding.organization_id,
            error_type=finding.error_type,
            detail=_clean_detail(finding.detail),
            human_summary=finding.human_summary,
        )
        session.add(error)
        posthog_events.reconciliation_error_detected(
            run.id,
            finding.organization_id,
            finding.error_type,
            finding.human_summary,
        )

    posthog_events.invoice_reconciled(run.id, billing_period, orgs_clean, orgs_with_errors)
    session.flush()
    return ReconciliationResult(
        run_id=run.id,
        billing_period=billing_period,
        status=run.status,
        report=report,
        errors=findings,
    )
