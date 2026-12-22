import os
import sys
from pathlib import Path

import httpx
import pytest
import redis
from fastapi.testclient import TestClient

REDIS_URL = os.environ.setdefault("REDIS_URL", "redis://localhost:6379")
sys.path.insert(0, str(Path(__file__).parents[1] / "gateway"))

import main

store = redis.from_url(REDIS_URL, decode_responses=True)


@pytest.fixture
def gateway():
    """Run the gateway against a real Redis and a fake billing service."""
    store.flushdb()
    with TestClient(main.app, client=("10.0.0.1", 1234)) as client:

        def set_upstream(handler):
            main.async_client = httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            )

        client.set_upstream = set_upstream
        set_upstream(lambda request: httpx.Response(201, json={"success": True}))
        yield client


def pay(client, key="order-1"):
    return client.post(
        "/billing/invoice/create",
        json={"amount": 10},
        headers={"X-Idempotency-Key": key},
    )


def test_forwards_request_to_service(gateway):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(201, json={"success": True})

    gateway.set_upstream(handler)
    response = gateway.post("/billing/invoice/create?draft=1", json={"amount": 10})

    assert response.status_code == 201
    assert response.json() == {"success": True}
    assert seen[0].url.path == "/invoice/create"
    assert seen[0].url.query == b"draft=1"


def test_unknown_service_returns_404(gateway):
    assert gateway.get("/unknown/path").status_code == 404


def test_sixth_request_in_a_minute_is_blocked(gateway):
    codes = [gateway.get("/billing/").status_code for _ in range(6)]
    assert codes == [201] * 5 + [429]


def test_rate_limit_counter_always_expires(gateway):
    gateway.get("/billing/")
    assert 0 < store.ttl("rate_limit:10.0.0.1") <= 60


def test_duplicate_payment_is_blocked(gateway):
    assert pay(gateway).status_code == 201
    assert pay(gateway).status_code == 409
    assert pay(gateway, key="order-2").status_code == 201


def test_retry_is_allowed_when_service_was_never_reached(gateway):
    def down(request):
        raise httpx.ConnectError("service is down")

    gateway.set_upstream(down)
    assert pay(gateway).status_code == 502

    gateway.set_upstream(lambda request: httpx.Response(201))
    assert pay(gateway).status_code == 201


def test_retry_is_blocked_when_payment_may_have_gone_through(gateway):
    def times_out(request):
        raise httpx.ReadTimeout("no answer")

    gateway.set_upstream(times_out)
    assert pay(gateway).status_code == 502
    assert pay(gateway).status_code == 409


def test_health_check(gateway):
    assert gateway.get("/healthz").json() == {"status": "ok"}
