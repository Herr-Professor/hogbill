PostHog's billing role describes usage-based billing across 14+ products, near-real-time usage limiting, a new ledger-based revenue model, and the challenge of reconciling messy invoice data with internal usage records. HogBill is a working model of that problem. It ingests usage events, applies versioned pricing, writes an immutable ledger, enforces usage limits that gate product features, and reconciles against mock Stripe invoices. It also instruments itself with PostHog.

## The Problem This Models

Usage-based billing fails when systems treat usage, pricing, invoicing, and product limits as separate concerns. HogBill makes the ledger the source of truth and records the pricing version used for every event so historical billing remains explainable.

The project focuses on the failure modes named in the PostHog billing role: idempotent ingestion, multiple products, mid-cycle pricing changes, near-real-time usage gates, asynchronous workers, and reconciliation against messy invoice data.

## Quick Start

Copy `.env.example` to `.env` if you want to override defaults or connect a PostHog project.

Run the full stack:

```bash
docker compose up --build
docker compose exec api python scripts/seed_demo_data.py
```

Run tests locally:

```bash
pytest
```

All API endpoints require `X-API-Key: dev-api-key` unless `API_KEY` is changed.

## Architecture Overview

See [docs/architecture.md](docs/architecture.md). The Mermaid source for the diagram is in [docs/architecture_diagram.mmd](docs/architecture_diagram.mmd).

## Key Design Decisions

Idempotency uses two keys: `idempotency_key` for client retries and `(event_id, organization_id)` for product-level duplicate detection.

Ledger immutability is enforced in application code and database triggers. No update/delete code path exists for ledger entries.

Pricing versioning locks the effective pricing version at ingestion time using `occurred_at`, not `received_at`.

Chaos scenarios are executable scripts and test fixtures because billing correctness is easiest to demonstrate by intentionally breaking invoice and event data.

Support files outside the spec tree are `.gitignore`, `Dockerfile`, `requirements.txt`, `pytest.ini`, and Python `__init__.py` files. They are required for generated-file hygiene, Docker, dependency installation, test discovery, and package imports.

## What Was Deliberately Left Out And Why

Month-boundary event handling is not automated. The schema includes `pending_events`, and reconciliation detects post-cutoff usage, but the API does not yet route late month-boundary events into that table because the cutoff window is a policy decision.

Real Stripe integration is omitted. Mock Stripe CSV/JSON exercises the reconciliation logic without adding live authentication complexity.

ClickHouse is omitted. PostgreSQL is appropriate for the billing ledger, while raw analytics-scale event aggregation would belong in ClickHouse.

Multi-currency is omitted. All amounts are USD.

Subscription add-ons and seat-based pricing are omitted. HogBill models usage-based products only.

## Test Suite

The pytest suite covers idempotency, pricing versions, ledger immutability, reconciliation, usage limits, and every chaos scenario. PostHog SDK calls are safe to mock because instrumentation is centralized in `app/billing/posthog_events.py`.

Run:

```bash
pytest
```
