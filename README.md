# Billing & Subscription API Gateway with Redis

**Live:** https://13.51.67.138.sslip.io/healthz

This project is a high-performance, asynchronous API Gateway simulation designed to handle high-throughput routing to billing microservices. It focuses on resolving critical enterprise backend challenges such as **Idempotency (preventing duplicate transactions)** and **Rate Limiting (DoS/Traffic protection)** using Redis.

## Key Features

- **Asynchronous Routing:** Leverages FastAPI and HTTPX to achieve non-blocking, asynchronous request forwarding to upstream microservices.
- **Authentication:** Each client sends its own `X-API-Key`. The gateway stores only key hashes in memory and never forwards the key.
- **Idempotency Lock:** Reserves each client's `X-Idempotency-Key` with Redis `SET NX` for 24 hours. The lock is released if the billing service was never reached or rejected the request, and kept if the payment may have gone through.
- **Rate Limiting:** Allows 5 requests per minute per IP, counted atomically in Redis.
- **CI:** GitHub Actions runs linting, tests against a real Redis, a dependency audit, and a smoke test of the full Docker Compose stack on every pull request.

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
  -H "X-API-Key: local-demo-key" \
  -d '{"subscription_id": 1, "amount": 10, "billing_period": "2026-12"}'
```

Send the same request again to see it blocked with `409`.

## Live demo output

The same invoice request sent six times to the AWS deployment, with one
idempotency key:

```text
{"success":true,"message":"Invoice generated successfully.","transaction_id":"TXN-868078",...}  -> 201
{"detail":"Duplicate request detected for this idempotency key."}  -> 409
{"detail":"Duplicate request detected for this idempotency key."}  -> 409
{"detail":"Duplicate request detected for this idempotency key."}  -> 409
{"detail":"Duplicate request detected for this idempotency key."}  -> 409
{"detail":"Too many requests. The limit is 5 per minute."}  -> 429
```

The first request creates the invoice, the repeats are blocked, and the sixth
hits the rate limit.

## Test

```bash
docker run -d -p 6379:6379 redis:7-alpine
pip install -r requirements-dev.txt
pytest
```

## Deploy to AWS

`deploy/aws.yml` is a CloudFormation template that creates one EC2 server, its firewall, a fixed address, and a role that GitHub Actions can use.

1. Create a CloudFormation stack from `deploy/aws.yml`.
2. Copy the stack outputs to the GitHub repository variables `AWS_ROLE_ARN`, `AWS_REGION`, `AWS_INSTANCE_ID` and `APP_URL`.
3. Push to `main`. GitHub Actions tests the commit, deploys it through AWS Systems Manager, and checks the public address. If the new version is unhealthy, the server goes back to the previous one.

GitHub signs in to AWS with short-lived OIDC tokens, so no AWS key is stored. The server has no SSH port. Caddy provides HTTPS.
