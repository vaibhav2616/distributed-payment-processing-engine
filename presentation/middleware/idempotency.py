"""
presentation/middleware/idempotency.py
----------------------------------------
Idempotency middleware: prevents duplicate POST processing.

Flow:
  1. Check Redis for a cached response (cache hit → return immediately)
  2. Acquire a distributed lock (NX=True, 15s TTL)
  3. If lock fails → 409 Conflict (concurrent duplicate in-flight)
  4. Process the request normally
  5. Cache the response body (48 hr TTL) on success
  6. Always release the lock (Lua CAS script — atomic)
"""
import json
import hashlib
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from core.security import USER_SESSION_COOKIE, verify_user_token
from infrastructure.cache.redis import redis_client


def _resolve_user_scope(request: Request) -> str:
    raw_auth = (request.headers.get("authorization") or "").strip()
    cookie_tok = (request.cookies.get(USER_SESSION_COOKIE) or "").strip()
    token_candidate = raw_auth[7:].strip() if raw_auth.lower().startswith("bearer ") else cookie_tok
    if token_candidate:
        claims = verify_user_token(token_candidate)
        if claims and claims.get("sub"):
            return f"usr:{claims['sub']}"
        return hashlib.sha256(token_candidate.encode("utf-8")).hexdigest()[:16]
    if raw_auth or cookie_tok:
        return hashlib.sha256(f"{raw_auth}|{cookie_tok}".encode("utf-8")).hexdigest()[:16]
    return "anon"


class IdempotencyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        if request.method != "POST" or not request.url.path.startswith("/api/v1/payments"):
            return await call_next(request)

        idempotency_key = request.headers.get("Idempotency-Key") or request.headers.get("X-Idempotency-Key")
        if not idempotency_key:
            return await call_next(request)

        user_scope = _resolve_user_scope(request)
        endpoint_path = request.url.path.rstrip("/") or "/"
        scope_digest = hashlib.sha256(
            f"{user_scope}:{request.method}:{endpoint_path}:{idempotency_key}".encode("utf-8")
        ).hexdigest()

        cache_key = f"idempotency:resp:{scope_digest}"
        hash_key = f"idempotency:hash:{scope_digest}"
        lock_key = f"idempotency:lock:{scope_digest}"

        # 0. Hash the canonicalized request payload
        #    Parsing as JSON and re-serializing with sorted keys ensures that
        #    cosmetic differences (whitespace, key order) from upstream clients
        #    do not produce false-positive 409 Conflict responses.
        req_body = await request.body()
        try:
            parsed = json.loads(req_body)
            canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
            req_hash = hashlib.sha256(canonical.encode()).hexdigest()
        except (json.JSONDecodeError, ValueError):
            # Non-JSON body (e.g., empty body): fall back to raw bytes
            req_hash = hashlib.sha256(req_body).hexdigest()

        # 1. Return cached response immediately if already processed
        try:
            cached_hash = await redis_client.get(hash_key)
            if cached_hash:
                cached_hash_str = cached_hash.decode() if isinstance(cached_hash, bytes) else cached_hash
                if cached_hash_str != req_hash:
                    return Response(
                        content=json.dumps({"error": "Idempotency-Key already used with a different payload."}),
                        media_type="application/json",
                        status_code=409,
                    )

            cached_response = await redis_client.get(cache_key)
            if cached_response:
                try:
                    cached_data = json.loads(cached_response)
                    content = cached_data["body"]
                    status_code = cached_data["status"]
                except Exception:
                    content = cached_response
                    status_code = 200

                return Response(
                    content=content,
                    media_type="application/json",
                    status_code=status_code,
                    headers={"X-Cache": "HIT", "X-Idempotency-Status": "CACHED"},
                )
        except Exception:
            pass

        # 2. Acquire atomic distributed lock (prevents race conditions)
        try:
            lock_token = await redis_client.acquire_lock(lock_key, expire=15)
        except Exception:
            lock_token = "fallback-local-token"

        if not lock_token:
            return Response(
                content=json.dumps(
                    {"error": "Concurrent request with same idempotency key is already processing."}
                ),
                media_type="application/json",
                status_code=409,
                headers={"X-Cache": "BYPASS", "X-Idempotency-Status": "LOCKED"},
            )

        try:
            response = await call_next(request)
            response.headers["X-Cache"] = "MISS"
            response.headers["X-Idempotency-Status"] = "EXECUTED"

            # 3. Cache successful responses for idempotent replay
            if response.status_code in (200, 201, 202, 422):
                body = [section async for section in response.body_iterator]
                raw_body = b"".join(body).decode("utf-8", errors="replace")

                async def _body_iter(chunks: list) -> ...:
                    for chunk in chunks:
                        yield chunk

                response.body_iterator = _body_iter(body)

                
                # Do not cache Pydantic/FastAPI schema validation errors —
                # those are set by the exception handler via request.state.
                # Clients must be allowed to fix the payload and retry.
                if getattr(request.state, "skip_idempotency_cache", False):
                    pass
                else:
                    try:
                        cache_payload = json.dumps({
                            "status": response.status_code,
                            "body": raw_body
                        })
                        await redis_client.set(cache_key, cache_payload, expire=172800)
                        await redis_client.set(hash_key, req_hash, expire=172800)
                    except Exception:
                        pass

            return response
        finally:
            # 4. Always release — even if the handler raised
            if lock_token:
                try:
                    await redis_client.release_lock(lock_key, lock_token)
                except Exception:
                    pass
