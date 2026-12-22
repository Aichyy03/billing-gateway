import hashlib
import hmac
import json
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


def parse_api_keys(raw: str) -> dict[str, bytes]:
    """Read "client:key,client:key" and keep only a hash of each key."""
    keys = {}
    for pair in filter(None, (part.strip() for part in raw.split(","))):
        client, _, key = pair.partition(":")
        if not client or not key:
            raise RuntimeError("API_KEYS must look like client:key,client:key")
        keys[client] = hashlib.sha256(key.encode()).digest()
    if not keys:
        raise RuntimeError("API_KEYS is empty. The gateway needs at least one key.")
    return keys


API_KEYS = parse_api_keys(os.getenv("API_KEYS", ""))

ROUTING_TABLE = {
    "billing": os.getenv("BILLING_URL", "http://mock_billing_service:8000"),
}

# These headers describe one connection, or a body httpx has already decoded,
# so they must not be copied to the other side. The API key is a secret between
# the client and the gateway, so the service never sees it.
SKIPPED_HEADERS = {
    "host",
    "connection",
    "content-length",
    "content-encoding",
    "transfer-encoding",
    "x-api-key",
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


app = FastAPI(
    title="Billing & Subscription API Gateway",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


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


# ---- LAYER 2: AUTHENTICATION ----
def authenticate(request: Request) -> str:
    """Return the client name that owns the X-API-Key header."""
    given = hashlib.sha256(request.headers.get("X-API-Key", "").encode()).digest()
    for client, expected in API_KEYS.items():
        if hmac.compare_digest(given, expected):
            return client
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or missing API key"
    )


# ---- LAYER 3: IDEMPOTENCY ----
async def acquire_idempotency_lock(request: Request, client: str) -> str | None:
    """Reserve the idempotency key. Return its Redis key, or None if unused."""
    if request.method not in ("POST", "PUT", "PATCH"):
        return None
    idempotency_key = request.headers.get("X-Idempotency-Key")
    if not idempotency_key:
        return None

    # The client name is part of the key, so clients cannot block each other.
    redis_key = f"idempotency:{client}:{idempotency_key}"
    if not await redis_client.set(redis_key, "1", ex=IDEMPOTENCY_TTL, nx=True):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate request detected for this idempotency key.",
        )
    return redis_key


# ---- AUDIT LOG ----
@app.middleware("http")
async def audit_log(request: Request, call_next):
    """Write one JSON line per request: who did what, and the result."""
    response = await call_next(request)
    if request.url.path != "/healthz":
        entry = {
            "client": getattr(request.state, "client", None),
            "ip": request.client.host,
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
        }
        logger.info("audit %s", json.dumps(entry))
    return response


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

    client = authenticate(request)
    request.state.client = client

    lock_key = await acquire_idempotency_lock(request, client)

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
