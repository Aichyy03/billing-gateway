import os
import sys
from pathlib import Path

import httpx
import pytest
import redis
from fastapi.testclient import TestClient

REDIS_URL = os.environ.setdefault("REDIS_URL", "redis://localhost:6379")
os.environ["API_KEYS"] = "shop:shop-key,other:other-key"
sys.path.insert(0, str(Path(__file__).parents[1] / "gateway"))

import main

store = redis.from_url(REDIS_URL, decode_responses=True)


@pytest.fixture
def gateway():
    """Run the gateway against a real Redis and a fake billing service."""
    store.flushdb()
    with TestClient(main.app, client=("10.0.0.1", 1234)) as client:
        client.headers["X-API-Key"] = "shop-key"

        def set_upstream(handler):
            main.async_client = httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            )

        client.set_upstream = set_upstream
        set_upstream(lambda request: httpx.Response(201, json={"success": True}))
        yield client


def pay(client, key="order-1", api_key="shop-key"):
    return client.post(
        "/billing/invoice/create",
        json={"amount": 10},
        headers={"X-Idempotency-Key": key, "X-API-Key": api_key},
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


@pytest.mark.parametrize("api_key", ["", "wrong-key"])
def test_request_without_valid_key_is_rejected(gateway, api_key):
    assert pay(gateway, api_key=api_key).status_code == 401


def test_clients_cannot_block_each_others_payments(gateway):
    assert pay(gateway, api_key="shop-key").status_code == 201
    assert pay(gateway, api_key="other-key").status_code == 201


def test_service_never_sees_the_api_key(gateway):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(201)

    gateway.set_upstream(handler)
    pay(gateway)
    assert "x-api-key" not in seen[0].headers


def test_guessing_keys_is_rate_limited(gateway):
    codes = [pay(gateway, api_key="guess").status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_gateway_refuses_to_start_without_keys():
    with pytest.raises(RuntimeError):
        main.parse_api_keys("")
