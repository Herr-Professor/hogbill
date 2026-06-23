from __future__ import annotations

import os
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.billing import posthog_events
from app.billing.ledger import get_period_total, write_ledger_entry
from app.billing.limits import aggregate_usage_limits as aggregate_usage_limits_core
from app.billing.models import (
    FailedEvent,
    InvoiceLineItem,
    Product,
    ReconciliationRun,
    SessionLocal,
    UsageEvent,
)
from app.billing.pricing import resolve_pricing_version
from app.billing.reconciliation import run_reconciliation as run_reconciliation_core


try:
    from celery import Celery
except Exception:  # pragma: no cover - used only when dependencies are unavailable
    Celery = None  # type: ignore[assignment]


class _FakeTask:
    request = type("Request", (), {"retries": 0})()

    def retry(self, exc: Exception, countdown: int) -> None:
        raise exc


class _FakeCelery:
    conf: dict[str, Any] = {}

    def task(self, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            def delay(*delay_args: Any, **delay_kwargs: Any) -> Any:
                if kwargs.get("bind"):
                    return func(_FakeTask(), *delay_args, **delay_kwargs)
                return func(*delay_args, **delay_kwargs)

            setattr(func, "delay", delay)
            return func

        return decorator


if Celery is None:
    celery = _FakeCelery()
else:
    celery = Celery(
        "hogbill",
        broker=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        backend=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
    )
    celery.conf.update(
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        beat_schedule={
            "aggregate-usage-limits-every-30-seconds": {
                "task": "app.billing.workers.aggregate_usage_limits",
                "schedule": 30.0,
            }
        },
    )


def process_usage_event_core(session, usage_event_id: str, force_fail: bool = False) -> str:
    if force_fail:
        raise RuntimeError("forced worker failure")
    usage_event = session.get(UsageEvent, usage_event_id)
    if usage_event is None:
        raise LookupError(f"usage event {usage_event_id} does not exist")

    existing = usage_event.ledger_entry
    if existing is not None:
        usage_event.status = "priced"
        session.flush()
        return existing.id

    if usage_event.pricing_version_id is None:
        version = resolve_pricing_version(session, usage_event.product_id, usage_event.occurred_at)
        usage_event.pricing_version_id = version.id
        usage_event.pricing_version = version

    entry = write_ledger_entry(session, usage_event)
    usage_event.status = "priced"
    session.flush()
    return entry.id


def _record_failed_event(usage_event_id: str | None, task_name: str, exc: Exception, attempts: int) -> None:
    with SessionLocal() as session:
        session.add(
            FailedEvent(
                usage_event_id=usage_event_id,
                task_name=task_name,
                exception_detail=str(exc),
                attempts=attempts,
            )
        )
        if usage_event_id:
            event = session.get(UsageEvent, usage_event_id)
            if event is not None:
                event.status = "failed"
        session.commit()


@celery.task(bind=True, name="app.billing.workers.process_usage_event", max_retries=3)
def process_usage_event(self, usage_event_id: str) -> str:
    with SessionLocal() as session:
        try:
            ledger_entry_id = process_usage_event_core(session, usage_event_id)
            session.commit()
            return ledger_entry_id
        except IntegrityError:
            session.rollback()
            event = session.get(UsageEvent, usage_event_id)
            if event and event.ledger_entry:
                return event.ledger_entry.id
            raise
        except Exception as exc:
            session.rollback()
            attempt = int(getattr(getattr(self, "request", None), "retries", 0)) + 1
            posthog_events.worker_retry("process_usage_event", attempt, usage_event_id)
            if attempt >= 3:
                _record_failed_event(usage_event_id, "process_usage_event", exc, attempt)
                raise
            countdown = [2, 8, 32][min(attempt - 1, 2)]
            raise self.retry(exc=exc, countdown=countdown)


@celery.task(name="app.billing.workers.run_reconciliation")
def run_reconciliation(run_id: str) -> dict[str, Any]:
    with SessionLocal() as session:
        run = session.get(ReconciliationRun, run_id)
        if run is None:
            raise LookupError(f"reconciliation run {run_id} does not exist")
        result = run_reconciliation_core(session, run.billing_period, dry_run=False, run_id=run.id)
        session.commit()
        return {"run_id": result.run_id, "status": result.status, "errors": len(result.errors)}


@celery.task(name="app.billing.workers.aggregate_usage_limits")
def aggregate_usage_limits() -> dict[str, int]:
    with SessionLocal() as session:
        result = aggregate_usage_limits_core(session)
        session.commit()
        return result


@celery.task(name="app.billing.workers.generate_mock_invoices")
def generate_mock_invoices(billing_period: str) -> dict[str, int]:
    with SessionLocal() as session:
        created = 0
        products = session.execute(select(Product)).scalars().all()
        for product in products:
            org_ids = session.execute(
                select(UsageEvent.organization_id)
                .where(UsageEvent.product_id == product.id)
                .distinct()
            ).scalars().all()
            for org_id in org_ids:
                total = get_period_total(session, org_id, product.id, billing_period)
                if total["units"] == 0 and total["amount_usd"] == 0:
                    continue
                session.add(
                    InvoiceLineItem(
                        organization_id=org_id,
                        product_id=product.id,
                        source="stripe_mock",
                        billing_period=billing_period,
                        quantity=total["units"],
                        amount_usd=total["amount_usd"],
                        invoice_ref=f"stripe-mock-{billing_period}-{org_id[:8]}-{product.key}",
                    )
                )
                created += 1
        session.commit()
        return {"created": created}
