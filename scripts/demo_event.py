from __future__ import annotations

import argparse
import json
import sys
from http import HTTPStatus
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


DEFAULT_EVENT_ID = "scene-06-live-event"


def _status_text(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return "Unknown"


def _print_response(status_code: int, body: bytes) -> None:
    print(f"HTTP {status_code} {_status_text(status_code)}")
    if not body:
        return
    try:
        payload = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError:
        print(body.decode("utf-8", errors="replace"))
        return
    print(json.dumps(payload, indent=2, sort_keys=True))


def main() -> int:
    parser = argparse.ArgumentParser(description="Send the Scene 06 demo usage event to HogBill.")
    parser.add_argument("--org", default="org-001")
    parser.add_argument("--product", default="ai_observability")
    parser.add_argument("--units", type=int, required=True)
    parser.add_argument("--event-id", default=DEFAULT_EVENT_ID)
    parser.add_argument("--idempotency-key", default=None)
    parser.add_argument("--occurred-at", default="2026-06-18T14:30:00Z")
    parser.add_argument("--api-url", default="http://127.0.0.1:8000/api/v1/usage/events")
    parser.add_argument("--api-key", default="dev-api-key")
    args = parser.parse_args()

    payload = {
        "organization_id": args.org,
        "product": args.product,
        "event_id": args.event_id,
        "idempotency_key": args.idempotency_key or args.event_id,
        "units": args.units,
        "occurred_at": args.occurred_at,
        "properties": {"source": "scene_06_demo"},
    }
    body = json.dumps(payload).encode("utf-8")
    request = Request(
        args.api_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-API-Key": args.api_key,
        },
        method="POST",
    )

    print(f"POST {args.api_url}")
    print(f"event_id={payload['event_id']} idempotency_key={payload['idempotency_key']} units={payload['units']}")
    try:
        with urlopen(request, timeout=10) as response:
            _print_response(response.status, response.read())
            return 0
    except HTTPError as exc:
        _print_response(exc.code, exc.read())
        return 0
    except URLError as exc:
        print(f"Request failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
