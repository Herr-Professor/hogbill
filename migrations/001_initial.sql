CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE IF NOT EXISTS organizations (
    id UUID PRIMARY KEY,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    billing_status TEXT NOT NULL CHECK (billing_status IN ('ok','approaching_limit','over_limit','billing_blocked')),
    usage_limit_threshold BIGINT NOT NULL CHECK (usage_limit_threshold > 0),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    id UUID PRIMARY KEY,
    key TEXT NOT NULL UNIQUE CHECK (key IN ('product_analytics','session_replay','feature_flags','ai_observability')),
    display_name TEXT NOT NULL,
    unit_label TEXT NOT NULL CHECK (unit_label IN ('event','recording','request','token')),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS pricing_versions (
    id UUID PRIMARY KEY,
    product_id UUID NOT NULL REFERENCES products(id),
    effective_from TIMESTAMPTZ NOT NULL,
    effective_until TIMESTAMPTZ NULL,
    free_tier_units BIGINT NOT NULL CHECK (free_tier_units >= 0),
    price_per_unit NUMERIC(20,10) NOT NULL CHECK (price_per_unit >= 0),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    CHECK (effective_until IS NULL OR effective_until > effective_from),
    EXCLUDE USING gist (
        product_id WITH =,
        tstzrange(effective_from, COALESCE(effective_until, 'infinity'::timestamptz), '[)') WITH &&
    )
);

CREATE TABLE IF NOT EXISTS usage_events (
    id UUID PRIMARY KEY,
    organization_id UUID NOT NULL REFERENCES organizations(id),
    product_id UUID NOT NULL REFERENCES products(id),
    event_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    units BIGINT NOT NULL CHECK (units > 0),
    occurred_at TIMESTAMPTZ NOT NULL,
    received_at TIMESTAMPTZ NOT NULL,
    properties JSONB NOT NULL DEFAULT '{}'::jsonb,
    pricing_version_id UUID NULL REFERENCES pricing_versions(id),
    status TEXT NOT NULL CHECK (status IN ('pending','priced','failed','duplicate')),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    UNIQUE (event_id, organization_id)
);

CREATE TABLE IF NOT EXISTS usage_ledger_entries (
    id UUID PRIMARY KEY,
    usage_event_id UUID NOT NULL UNIQUE REFERENCES usage_events(id),
    organization_id UUID NOT NULL REFERENCES organizations(id),
    product_id UUID NOT NULL REFERENCES products(id),
    pricing_version_id UUID NULL REFERENCES pricing_versions(id),
    units BIGINT NOT NULL CHECK (units > 0),
    unit_price NUMERIC(20,10),
    amount_usd NUMERIC(20,10) NOT NULL CHECK (amount_usd >= 0),
    billing_period TEXT NOT NULL CHECK (billing_period ~ '^[0-9]{4}-[0-9]{2}$'),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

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

CREATE TABLE IF NOT EXISTS invoice_line_items (
    id UUID PRIMARY KEY,
    organization_id UUID NOT NULL REFERENCES organizations(id),
    product_id UUID NOT NULL REFERENCES products(id),
    source TEXT NOT NULL CHECK (source IN ('internal','stripe_mock')),
    billing_period TEXT NOT NULL CHECK (billing_period ~ '^[0-9]{4}-[0-9]{2}$'),
    quantity BIGINT NOT NULL CHECK (quantity >= 0),
    amount_usd NUMERIC(20,10) NOT NULL CHECK (amount_usd >= 0),
    invoice_ref TEXT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS credit_grants (
    id UUID PRIMARY KEY,
    organization_id UUID NOT NULL REFERENCES organizations(id),
    amount_usd NUMERIC(20,10) NOT NULL CHECK (amount_usd > 0),
    reason TEXT NOT NULL,
    expires_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS credit_consumptions (
    id UUID PRIMARY KEY,
    credit_grant_id UUID NOT NULL REFERENCES credit_grants(id),
    ledger_entry_id UUID NOT NULL REFERENCES usage_ledger_entries(id),
    amount_consumed NUMERIC(20,10) NOT NULL CHECK (amount_consumed >= 0),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS reconciliation_runs (
    id UUID PRIMARY KEY,
    billing_period TEXT NOT NULL CHECK (billing_period ~ '^[0-9]{4}-[0-9]{2}$'),
    started_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ NULL,
    orgs_checked INT NOT NULL DEFAULT 0,
    orgs_clean INT NOT NULL DEFAULT 0,
    orgs_with_errors INT NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN ('running','completed','failed')),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS reconciliation_errors (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES reconciliation_runs(id),
    organization_id UUID NOT NULL REFERENCES organizations(id),
    error_type TEXT NOT NULL CHECK (error_type IN ('quantity_mismatch','amount_mismatch','missing_invoice_line','duplicate_invoice_line','stale_pricing_version','credit_pool_mismatch','post_cutoff_usage','unpriced_usage')),
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    human_summary TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS failed_events (
    id UUID PRIMARY KEY,
    usage_event_id UUID NULL REFERENCES usage_events(id),
    task_name TEXT NOT NULL,
    exception_detail TEXT NOT NULL,
    attempts INT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_events (
    id UUID PRIMARY KEY,
    usage_event_id UUID NOT NULL UNIQUE REFERENCES usage_events(id),
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
