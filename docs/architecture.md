# HogBill Architecture

HogBill is a FastAPI service backed by PostgreSQL, Redis, and Celery. The API accepts usage events, calls the same pricing-and-ledger core function used by the Celery worker, writes one immutable ledger entry per accepted event, and exposes usage, feature flag, reconciliation, and dashboard endpoints.

See [architecture_diagram.mmd](architecture_diagram.mmd) for the Mermaid diagram source.

## Data Flow

1. `POST /api/v1/usage/events` validates the payload and checks both `idempotency_key` and `(event_id, organization_id)`.
2. Accepted events are stored in `usage_events`.
3. `process_usage_event_core` resolves historical pricing and writes `usage_ledger_entries`.
4. The ledger is the source of truth for usage totals, revenue, usage limits, and reconciliation.
5. Mock Stripe invoices are stored in `invoice_line_items`.
6. Reconciliation compares grouped ledger totals with grouped invoice lines and writes `reconciliation_errors`.

## Correctness Boundaries

The ledger is append-only. SQLAlchemy prevents ORM update/delete attempts, and PostgreSQL/SQLite triggers prevent direct table mutation. Corrections are represented with `credit_grants` and `credit_consumptions`.

Pricing is versioned by effective ranges. Ingestion locks `pricing_version_id` on the usage event and the ledger entry, so late-arriving events are billed using the version active when usage occurred.

Usage limiting is deliberately near-real-time rather than inline. A Celery beat task aggregates current-month ledger units every 30 seconds and updates `organizations.billing_status`. The feature flag endpoint reads that state to gate product behavior.

## Runtime Services

`docker compose up` starts:

- `db`: PostgreSQL 15
- `redis`: Redis 7
- `api`: FastAPI on port 8000
- `worker`: Celery worker
- `beat`: Celery beat scheduler

## PostHog Instrumentation

All significant backend actions call helpers in `app/billing/posthog_events.py`. If `POSTHOG_API_KEY` is unset, the helper is a no-op so tests remain network-free. The dashboard definition is exposed by `dashboard_definition()` and mirrors the required `HogBill Demo` panels.
