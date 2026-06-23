from __future__ import annotations

import argparse
import csv
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing.models import InvoiceLineItem, Product, SessionLocal, UsageLedgerEntry, init_db


def generate_mock_stripe_invoice(
    session: Session,
    billing_period: str,
    output_path: str | Path | None = None,
    partial_ratio: float = 1.0,
) -> list[InvoiceLineItem]:
    rows = session.execute(
        select(
            UsageLedgerEntry.organization_id,
            UsageLedgerEntry.product_id,
            func.coalesce(func.sum(UsageLedgerEntry.units), 0),
            func.coalesce(func.sum(UsageLedgerEntry.amount_usd), 0),
        )
        .where(UsageLedgerEntry.billing_period == billing_period)
        .group_by(UsageLedgerEntry.organization_id, UsageLedgerEntry.product_id)
        .order_by(UsageLedgerEntry.organization_id.asc(), UsageLedgerEntry.product_id.asc())
    ).all()
    keep = int(len(rows) * partial_ratio)
    if partial_ratio >= 1:
        keep = len(rows)

    created: list[InvoiceLineItem] = []
    products = {product.id: product for product in session.execute(select(Product)).scalars()}
    for index, (org_id, product_id, quantity, amount) in enumerate(rows[:keep]):
        product = products[product_id]
        item = InvoiceLineItem(
            organization_id=org_id,
            product_id=product_id,
            source="stripe_mock",
            billing_period=billing_period,
            quantity=int(quantity or 0),
            amount_usd=amount or 0,
            invoice_ref=f"stripe-mock-{billing_period}-{index + 1:05d}-{product.key}",
        )
        session.add(item)
        created.append(item)
    session.flush()

    if output_path is not None:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="") as file:
            writer = csv.DictWriter(
                file,
                fieldnames=[
                    "invoice_ref",
                    "organization_id",
                    "product_id",
                    "billing_period",
                    "quantity",
                    "amount_usd",
                ],
            )
            writer.writeheader()
            for item in created:
                writer.writerow(
                    {
                        "invoice_ref": item.invoice_ref,
                        "organization_id": item.organization_id,
                        "product_id": item.product_id,
                        "billing_period": item.billing_period,
                        "quantity": item.quantity,
                        "amount_usd": item.amount_usd,
                    }
                )
    return created


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--period", default="2026-05")
    parser.add_argument("--output", default="mock_stripe_invoice.csv")
    parser.add_argument("--partial-ratio", type=float, default=1.0)
    args = parser.parse_args()

    init_db(drop=False)
    with SessionLocal() as session:
        created = generate_mock_stripe_invoice(session, args.period, args.output, args.partial_ratio)
        session.commit()
        print(f"created {len(created)} invoice line items for {args.period}")


if __name__ == "__main__":
    main()
