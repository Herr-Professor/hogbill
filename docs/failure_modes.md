# Failure Modes

## Duplicate Usage

HogBill checks both `idempotency_key` and `(event_id, organization_id)`. Same payload duplicates return idempotent success. Differing payloads return HTTP 409 and do not create ledger entries.

## Late-Arriving Events

Pricing is resolved against `occurred_at`, not `received_at`. A late event crossing a month or pricing boundary still locks the pricing version active at the original usage time.

## Month-Boundary Cutoff Policy

The schema includes a `pending_events` table, and reconciliation detects ledger entries billed after the period cutoff as `post_cutoff_usage`. The API does not yet route late month-boundary events into `pending_events`; a production system would define that cutoff policy explicitly.

## Invoice Drift

The reconciliation engine detects quantity mismatches, amount mismatches, missing invoice lines, duplicate invoice lines, stale pricing versions, exhausted credit pools, post-cutoff usage, and unpriced usage.

## Worker Retries

Celery tasks retry with exponential backoff. The ledger writer is idempotent through the `usage_event_id` unique constraint, so a retry after a partial success cannot double-charge usage.

## Deliberate Non-Goals

Real Stripe integration is out of scope. All invoices are mock CSV/JSON because live Stripe authentication does not change the reconciliation logic.

ClickHouse is out of scope. PostgreSQL is correct for the billing ledger, but it would not scale to raw PostHog event ingestion volume. The intended boundary is PostgreSQL for billing correctness and ClickHouse for raw event aggregation feeding billing.

Multi-currency is out of scope. All amounts are USD.

Subscription add-ons and seat-based pricing are out of scope. HogBill models only usage-based pricing, although `pricing_versions` can be extended later.
