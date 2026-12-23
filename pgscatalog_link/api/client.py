"""Async client for the official PGS Catalog REST API.

Every request: passes the process-wide :class:`RateLimiter`, carries an honest
User-Agent (product/version + project URL, no user data), is restricted to the
configured origin over HTTPS with a hard response-byte cap, and backs off on
429/5xx/timeouts (honouring ``Retry-After``). Successful JSON is cached in-process for
``cache_ttl_s`` (no data snapshot is kept; scores carry author-set licences).

Upstream error bodies are used only to classify the failure; callers see fixed,
server-authored messages (Response-Envelope v1.1 error-message sanitation).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from contextvars import ContextVar
from typing import Any

import httpx

from pgscatalog_link import __version__
from pgscatalog_link.api.url_guard import (
    MAX_REDIRECTS,
    build_origin_allowlist,
    make_url_guard,
    read_capped_response,
)
from pgscatalog_link.config import PgsSettings
from pgscatalog_link.exceptions import (
    InvalidInputError,
    RateLimitedError,
    UpstreamSchemaError,
    UpstreamUnavailableError,
)
from pgscatalog_link.ratelimit import RateLimiter

USER_AGENT = f"pgscatalog-link/{__version__} (+https://github.com/berntpopp/pgscatalog-link)"
_RETRY_STATUS = {429, 500, 502, 503, 504}

#: Epoch times of the upstream fetches behind the current tool call; a cache hit reports the
#: fetch that filled its entry (Response-Envelope v1.2 ``retrieved_at``). The MCP plane resets it.
FETCH_TIMES: ContextVar[list[float] | None] = ContextVar("pgs_fetch_times", default=None)

#: A JSON object, the epoch time it was fetched from the upstream, and its raw body size.
_Fetched = tuple[dict[str, Any], float, int]


def _retry_after(response: httpx.Response | None) -> float | None:
    raw = response.headers.get("retry-after") if response is not None else None
    try:
        return max(0.0, float(raw)) if raw is not None else None
    except ValueError:
        return None


def _classify_400(response: httpx.Response) -> Exception:
    """Map a PGS Catalog 400 to a typed error using the body only as a classifier."""
    try:
        body = str(response.json().get("message", "")).lower()
    except ValueError, AttributeError:
        body = ""
    if "limit" in body:
        return InvalidInputError(
            "The PGS Catalog rejected the page size.",
            field="limit",
            recovery_action="reformulate_input",
        )
    return InvalidInputError(
        "The PGS Catalog rejected the request parameters.",
        recovery_action="reformulate_input",
    )


class PgsClient:
    """Rate-limited, cached, origin-guarded GET client for ``www.pgscatalog.org/rest``."""

    def __init__(self, settings: PgsSettings, *, limiter: RateLimiter | None = None) -> None:
        """Build the HTTP client, limiter and cache from settings."""
        self.settings = settings
        self.limiter = limiter or RateLimiter(
            min_interval_s=settings.min_interval_s,
            daily_cap=settings.daily_cap,
            max_wait_s=settings.max_wait_s,
        )
        guard = make_url_guard(build_origin_allowlist(settings.base_url))
        self._http = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.request_timeout_s,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
            max_redirects=MAX_REDIRECTS,
            event_hooks={"request": [guard]},
        )
        self._cache: OrderedDict[str, tuple[float, _Fetched, int]] = OrderedDict()
        self._cache_bytes = 0
        self._inflight: dict[str, asyncio.Future[_Fetched]] = {}
        self.upstream_requests = 0
        self.cache_hits = 0

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._http.aclose()

    def _cache_get(self, key: str) -> _Fetched | None:
        hit = self._cache.get(key)
        if hit is None or hit[0] < time.monotonic():
            self._cache_drop(key)
            return None
        self._cache.move_to_end(key)
        self.cache_hits += 1
        return hit[1]

    def _cache_drop(self, key: str) -> None:
        old = self._cache.pop(key, None)
        if old is not None:
            self._cache_bytes -= old[2]

    def _cache_put(self, key: str, value: _Fetched) -> None:
        self._cache_drop(key)
        self._cache[key] = (time.monotonic() + self.settings.cache_ttl_s, value, value[2])
        self._cache_bytes += value[2]
        while self._cache and (
            len(self._cache) > self.settings.cache_maxsize
            or self._cache_bytes > self.settings.cache_max_bytes
        ):
            self._cache_drop(next(iter(self._cache)))

    async def get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """GET ``path`` with ``params``; return the JSON object or raise a typed error."""
        key = path + "?" + json.dumps(params, sort_keys=True, default=str)
        hit = self._cache_get(key)
        if hit is None:
            # Single-flight: parallel identical calls share one upstream request (politeness).
            task = self._inflight.get(key)
            if task is None:
                task = self._inflight[key] = asyncio.ensure_future(self._fetch(path, params))
                task.add_done_callback(lambda done: self._settle(key, done))
            hit = await asyncio.shield(task)
        data, fetched_at, _ = hit
        times = FETCH_TIMES.get()
        if times is not None:
            times.append(fetched_at)
        return data

    def _settle(self, key: str, task: asyncio.Future[_Fetched]) -> None:
        self._inflight.pop(key, None)
        if not task.cancelled() and task.exception() is None:
            self._cache_put(key, task.result())

    async def _fetch(self, path: str, params: dict[str, Any]) -> _Fetched:
        attempts = self.settings.max_retries + 1
        response: httpx.Response | None = None
        for attempt in range(attempts):
            if attempt:
                delay = _retry_after(response) or self.settings.backoff_base_s * 2 ** (attempt - 1)
                await asyncio.sleep(min(delay, 30.0))
            await self.limiter.acquire()
            self.upstream_requests += 1
            try:
                response = await read_capped_response(
                    self._http,
                    "GET",
                    path,
                    params=params,
                    max_bytes=self.settings.max_response_bytes,
                )
            except httpx.RequestError:  # timeout, transport, redirect loop, bad encoding
                response = None
                continue
            if response.status_code not in _RETRY_STATUS:
                break
        if response is None or response.status_code in _RETRY_STATUS:
            if response is not None and response.status_code == 429:
                raise RateLimitedError(
                    "The PGS Catalog is rate limiting requests. Retry after retry_after_s seconds.",
                    retryable=True,
                    retry_after_s=_retry_after(response) or 60.0,
                )
            raise UpstreamUnavailableError(
                "The PGS Catalog REST API is temporarily unavailable.", retryable=True
            )
        if response.status_code == 400:
            raise _classify_400(response)
        if response.status_code not in (200, 206):
            raise UpstreamUnavailableError(
                "The PGS Catalog REST API returned an unexpected status.", retryable=False
            )
        try:
            data = response.json()
        except ValueError:
            raise UpstreamSchemaError(
                "The PGS Catalog returned a non-JSON body.", field="response"
            ) from None
        if not isinstance(data, dict):
            raise UpstreamSchemaError(
                "The PGS Catalog returned a non-object JSON body.", field="response"
            )
        return data, time.time(), len(response.content)
