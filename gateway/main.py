import logging
import os
from contextlib import asynccontextmanager

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Request, Response, status

logger = logging.getLogger("uvicorn.error")

REDIS_URL = os.getenv("REDIS_URL", "redis://redis-server:6379")
RATE_LIMIT = int(os.getenv("RATE_LIMIT_PER_MINUTE", "5"))
IDEMPOTENCY_TTL = int(os.getenv("IDEMPOTENCY_TTL_SECONDS", "86400"))

ROUTING_TABLE = {
    "billing": os.getenv("BILLING_URL", "http://mock_billing_service:8000"),
}

# These headers describe one connection, or a body httpx has already decoded,
# so they must not be copied to the other side.
SKIPPED_HEADERS = {
    "host",
    "connection",
    "content-length",
    "content-encoding",
    "transfer-encoding",
}

async_client = None
redis_client = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global async_client, redis_client
    async_client = httpx.AsyncClient(timeout=10.0)
    redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
    yield
    await async_client.aclose()
    await redis_client.aclose()


app = FastAPI(title="Billing & Subscription API Gateway", lifespan=lifespan)


def copy_headers(headers) -> dict:
    return {k: v for k, v in headers.items() if k.lower() not in SKIPPED_HEADERS}


# ---- LAYER 1: RATE LIMITER ----
async def is_rate_limited(client_ip: str) -> bool:
    """Allow RATE_LIMIT requests per IP in a 60 second window."""
    key = f"rate_limit:{client_ip}"
    # Both commands run as one transaction. If they ran separately and the
    # gateway crashed in between, the counter would never expire and the
    # client would stay blocked forever.
    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.set(key, 0, ex=60, nx=True)
        pipe.incr(key)
        _, count = await pipe.execute()
    return count > RATE_LIMIT


# ---- LAYER 2: IDEMPOTENCY ----
async def acquire_idempotency_lock(request: Request) -> str | None:
    """Reserve the idempotency key. Return its Redis key, or None if unused."""
    if request.method not in ("POST", "PUT", "PATCH"):
        return None
    idempotency_key = request.headers.get("X-Idempotency-Key")
    if not idempotency_key:
        return None

    redis_key = f"idempotency:{idempotency_key}"
    if not await redis_client.set(redis_key, "1", ex=IDEMPOTENCY_TTL, nx=True):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate request detected for this idempotency key.",
        )
    return redis_key


@app.get("/healthz")
async def healthz():
    await redis_client.ping()
    return {"status": "ok"}


# ---- CORE ROUTER ----
@app.api_route(
    "/{service_name}/{rest_of_path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
)
async def route_request(service_name: str, rest_of_path: str, request: Request):
    if service_name not in ROUTING_TABLE:
        raise HTTPException(status_code=404, detail="Service not found on API Gateway")

    if await is_rate_limited(request.client.host):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many requests. The limit is {RATE_LIMIT} per minute.",
        )

    lock_key = await acquire_idempotency_lock(request)

    try:
        response = await async_client.request(
            method=request.method,
            url=f"{ROUTING_TABLE[service_name]}/{rest_of_path}",
            headers=copy_headers(request.headers),
            params=request.query_params,
            content=await request.body(),
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        # The request never reached the service, so a retry is safe.
        if lock_key:
            await redis_client.delete(lock_key)
        logger.error("Cannot connect to %s: %s", service_name, exc)
        raise HTTPException(status_code=502, detail="Target service unreachable")
    except httpx.RequestError as exc:
        # The service may have processed the payment before the failure.
        # The lock stays, because a retry could charge the customer twice.
        logger.error("Request to %s failed: %s", service_name, exc)
        raise HTTPException(status_code=502, detail="Target service failed")

    # A 4xx means the service rejected the request, so the client can fix it
    # and send it again with the same key.
    if lock_key and 400 <= response.status_code < 500:
        await redis_client.delete(lock_key)

    return Response(
        content=response.content,
        status_code=response.status_code,
        headers=copy_headers(response.headers),
    )
