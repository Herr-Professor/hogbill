from __future__ import annotations

import os
from decimal import Decimal
from typing import Any


_client_ready = False


def _configure_client() -> Any | None:
    global _client_ready
    api_key = os.getenv("POSTHOG_API_KEY")
    if not api_key:
        return None
    try:
        import posthog
    except Exception:
        return None
    if not _client_ready:
        posthog.api_key = api_key
        posthog.host = os.getenv("POSTHOG_HOST", "https://app.posthog.com")
        _client_ready = True
    return posthog


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def capture_event(distinct_id: str, event_name: str, properties: dict[str, Any]) -> None:
    client = _configure_client()
    if client is None:
        return
    client.capture(distinct_id=distinct_id, event=event_name, properties=_json_safe(properties))


def usage_event_ingested(
    org_id: str,
    product: str,
    units: int,
    pricing_version_id: str | None,
    idempotency_status: str,
) -> None:
    capture_event(
        org_id,
        "usage_event_ingested",
        {
            "org_id": org_id,
            "product": product,
            "units": units,
            "pricing_version_id": pricing_version_id,
            "idempotency_status": idempotency_status,
        },
    )


def ledger_entry_created(org_id: str, product: str, amount_usd: Decimal, billing_period: str) -> None:
    capture_event(
        org_id,
        "ledger_entry_created",
        {
            "org_id": org_id,
            "product": product,
            "amount_usd": amount_usd,
            "billing_period": billing_period,
        },
    )


def invoice_reconciled(run_id: str, billing_period: str, orgs_clean: int, orgs_with_errors: int) -> None:
    capture_event(
        run_id,
        "invoice_reconciled",
        {
            "run_id": run_id,
            "billing_period": billing_period,
            "orgs_clean": orgs_clean,
            "orgs_with_errors": orgs_with_errors,
        },
    )


def reconciliation_error_detected(run_id: str, org_id: str, error_type: str, detail_summary: str) -> None:
    capture_event(
        org_id,
        "reconciliation_error_detected",
        {
            "run_id": run_id,
            "org_id": org_id,
            "error_type": error_type,
            "detail_summary": detail_summary,
        },
    )


def usage_limit_exceeded(org_id: str, billing_status: str, units_consumed: int, limit_threshold: int) -> None:
    capture_event(
        org_id,
        "usage_limit_exceeded",
        {
            "org_id": org_id,
            "billing_status": billing_status,
            "units_consumed": units_consumed,
            "limit_threshold": limit_threshold,
        },
    )


def billing_flag_evaluated(org_id: str, flag_key: str, result: str, reason: str | None) -> None:
    capture_event(
        org_id,
        "billing_flag_evaluated",
        {"org_id": org_id, "flag_key": flag_key, "result": result, "reason": reason},
    )


def chaos_scenario_run(scenario_name: str, orgs_affected: int) -> None:
    capture_event(
        "hogbill-chaos",
        "chaos_scenario_run",
        {"scenario_name": scenario_name, "orgs_affected": orgs_affected},
    )


def worker_retry(task_name: str, attempt_number: int, event_id: str | None) -> None:
    capture_event(
        event_id or task_name,
        "worker_retry",
        {"task_name": task_name, "attempt_number": attempt_number, "event_id": event_id},
    )


def dashboard_definition() -> dict[str, Any]:
    return {
        "name": "HogBill Demo",
        "panels": [
            "Usage events ingested per product",
            "Reconciliation error rate",
            "Duplicate event rate",
            "Billing limit violations by org",
            "Invoice mismatch total USD",
            "Worker retry rate by task name",
        ],
    }
