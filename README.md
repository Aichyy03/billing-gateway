# Billing & Subscription API Gateway with Redis

This project is a high-performance, asynchronous API Gateway simulation designed to handle high-throughput routing to billing microservices. It focuses on resolving critical enterprise backend challenges such as **Idempotency (preventing duplicate transactions)** and **Rate Limiting (DoS/Traffic protection)** using Redis.

## Key Features

- **Asynchronous Routing:** Leverages FastAPI and HTTPX to achieve non-blocking, asynchronous request forwarding to upstream microservices.
- **Idempotency Lock:** Reserves each `X-Idempotency-Key` with Redis `SET NX` for 24 hours. The lock is released if the billing service was never reached or rejected the request, and kept if the payment may have gone through.
- **Rate Limiting:** Allows 5 requests per minute per IP, counted atomically in Redis.
- **CI:** GitHub Actions runs linting, tests against a real Redis, a dependency audit, and a smoke test of the full Docker Compose stack on every push.

## Tech Stack

- **Backend Framework:** Python, FastAPI, HTTPX
- **Caching & Distributed Locks:** Redis (Asyncio)
- **DevOps:** Docker, Docker Compose

## System Architecture

The gateway acts as a secure reverse proxy and single entry point. Incoming HTTP traffic passes through a layered protection wall (Rate Limiter ➡️ Idempotency Check) before being safely routed to the upstream billing service.

## Run

```bash
docker compose up --build
curl -X POST http://localhost:8000/billing/invoice/create \
  -H "Content-Type: application/json" -H "X-Idempotency-Key: order-1" \
  -d '{"subscription_id": 1, "amount": 10, "billing_period": "2026-12"}'
```

Send the same request again to see it blocked with `409`.

## Test

```bash
docker run -d -p 6379:6379 redis:7-alpine
pip install -r requirements-dev.txt
pytest
```
