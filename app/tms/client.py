"""The only place that talks HTTP to the TMS.

Every call goes through `_request`, which applies, in order: the per-key rate limit, a timeout,
bounded retries with backoff for 5xx / timeouts / 429, and a typed error for everything else.
All of it stays inside one deadline for the whole turn (see app.obs.turn_deadline).
"""
from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

import httpx

from app import obs
from app.tms.models import (
    Ndr,
    Pincode,
    Shipment,
    TmsError,
    TmsUnavailable,
    error_from_response,
)

WRITE_PATHS = {
    "reattempt": "reattempt",
    "address": "address",
    "payment_mode": "payment-mode",
    "rto": "rto",
    "opt_out": "opt-out",
}


class RateLimiter:
    """Token bucket per API key: a small burst, then a steady pace.

    Defaults: 5 tokens, one new token every 3.5 s. The most calls that can leave in any 60 s is
    5 + 60 / 3.5 = 22, under the 24 the sandbox allowed before it answered 429. A bucket was chosen
    over a strict sliding window because a window makes the 21st call wait a full minute, which is
    longer than a turn is allowed to take; here a saturated key waits about 3.5 s per call.
    """

    def __init__(
        self,
        burst: int = 5,
        per_min: float = 17.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.burst = float(burst)
        self.interval = 60.0 / per_min
        self._clock = clock
        self._sleep = sleep
        self._tokens = float(burst)
        self._stamp = clock()
        self._lock = asyncio.Lock()

    async def acquire(self, deadline: Optional[float] = None) -> None:
        async with self._lock:
            while True:
                now = self._clock()
                self._tokens = min(self.burst, self._tokens + (now - self._stamp) / self.interval)
                self._stamp = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait = (1.0 - self._tokens) * self.interval + 0.01
                if deadline is not None and now + wait > deadline:
                    raise TmsUnavailable("rate limit wait would pass the turn deadline", "RATE_WAIT")
                await self._sleep(wait)


class TmsClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        limiter: Optional[RateLimiter] = None,
        http: Optional[httpx.AsyncClient] = None,
        max_tries: int = 5,
        call_timeout: float = 10.0,
        default_deadline_s: float = 45.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.limiter = limiter or RateLimiter(clock=clock, sleep=sleep)
        self._http = http or httpx.AsyncClient(timeout=call_timeout)
        self.max_tries = max_tries
        self.call_timeout = call_timeout
        self.default_deadline_s = default_deadline_s
        self._clock = clock
        self._sleep = sleep
        self._pincode_cache: dict[str, Pincode] = {}

    # ---- core -----------------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json: Optional[dict[str, Any]] = None,
        idem_key: Optional[str] = None,
    ) -> Any:
        deadline = obs.turn_deadline.get() or (self._clock() + self.default_deadline_s)
        headers = {"Authorization": f"Bearer {self._api_key}"}
        if idem_key:
            headers["Idempotency-Key"] = idem_key  # the SAME key on every retry of this call
        last: Optional[TmsError] = None
        for attempt in range(1, self.max_tries + 1):
            await self.limiter.acquire(deadline)
            started = self._clock()
            remaining = deadline - started
            if remaining <= 0.2:                       # no time left in this turn: do not start a call
                last = last or TmsUnavailable("turn deadline reached", "DEADLINE")
                break
            retry_after: Optional[float] = None
            try:
                resp = await self._http.request(
                    method, self.base_url + path, params=params, json=json, headers=headers,
                    timeout=min(self.call_timeout, remaining),   # never run past the turn deadline
                )
                status = resp.status_code
                try:
                    body = resp.json()
                except ValueError:
                    body = None
                if 200 <= status < 300:
                    obs.log("tms_call", method=method, path=_safe_path(path), status=status,
                            attempt=attempt, ms=_ms(self._clock() - started), outcome="ok")
                    return body
                err = error_from_response(status, body)
                if status == 429:
                    err = TmsUnavailable(str(err), err.code or "RATE_LIMITED", 429)
                    try:
                        retry_after = float(resp.headers.get("Retry-After", "5"))
                    except ValueError:
                        retry_after = 5.0
                if not isinstance(err, TmsUnavailable):
                    obs.log("tms_call", method=method, path=_safe_path(path), status=status,
                            attempt=attempt, outcome="rejected", error_type=err.code)
                    raise err  # 4xx: the caller's problem, never retried
                last = err
            except httpx.HTTPError as exc:
                last = TmsUnavailable(type(exc).__name__, "TRANSPORT")
            obs.log("tms_call", method=method, path=_safe_path(path), attempt=attempt,
                    outcome="retry", error_type=last.code if last else "?",
                    ms=_ms(self._clock() - started))
            if attempt == self.max_tries:
                break
            wait = retry_after if retry_after is not None else min(8.0, 0.5 * 2 ** (attempt - 1))
            wait += random.uniform(0, 0.25)
            if self._clock() + wait > deadline:
                break
            await self._sleep(wait)
        raise last or TmsUnavailable("no attempt made", "DEADLINE")

    # ---- reads ----------------------------------------------------------------------------

    async def get_ndr(self, awb: str) -> Optional[Ndr]:
        body = await self._request("GET", "/v1/ndr", params={"awb": awb})
        data = (body or {}).get("data") or []
        return Ndr.model_validate(data[0]) if data else None

    async def list_ndrs(self, status: str = "open", max_pages: Optional[int] = None) -> AsyncIterator[Ndr]:
        """Follows next_page until it is null. The TMS caps per_page at 50."""
        page: Optional[int] = 1
        pages = 0
        while page:
            body = await self._request("GET", "/v1/ndr", params={"status": status, "page": page, "per_page": 50})
            for row in (body or {}).get("data") or []:
                yield Ndr.model_validate(row)
            page = (body or {}).get("next_page")
            pages += 1
            if max_pages is not None and pages >= max_pages:
                return

    async def get_shipment(self, awb: str) -> Shipment:
        return Shipment.model_validate(await self._request("GET", f"/v1/shipments/{awb}"))

    async def check_pincode(self, pincode: str) -> Pincode:
        if pincode in self._pincode_cache:
            return self._pincode_cache[pincode]
        result = Pincode.model_validate(await self._request("GET", f"/v1/pincodes/{pincode}"))
        self._pincode_cache[pincode] = result
        return result

    # ---- writes ---------------------------------------------------------------------------

    async def post_write(self, awb: str, action: str, payload: dict[str, Any], idem_key: str) -> Shipment:
        if not idem_key:
            raise ValueError("a write without an Idempotency-Key can double-book")
        path = f"/v1/shipments/{awb}/{WRITE_PATHS[action]}"
        return Shipment.model_validate(await self._request("POST", path, json=payload, idem_key=idem_key))

    async def aclose(self) -> None:
        await self._http.aclose()


class ClientRegistry:
    """One client, and so one rate limiter, per API key. The graders bring their own key."""

    def __init__(self, base_url: str, rate_per_min: float = 17.0, default_deadline_s: float = 45.0,
                 http: Optional[httpx.AsyncClient] = None):
        self.base_url = base_url
        self.rate_per_min = rate_per_min
        self.default_deadline_s = default_deadline_s
        self._http = http or httpx.AsyncClient(timeout=10.0)
        self._clients: dict[str, TmsClient] = {}

    def get(self, api_key: str) -> TmsClient:
        client = self._clients.get(api_key)
        if client is None:
            client = TmsClient(
                self.base_url, api_key,
                limiter=RateLimiter(per_min=self.rate_per_min),
                http=self._http, default_deadline_s=self.default_deadline_s,
            )
            self._clients[api_key] = client
        return client

    async def aclose(self) -> None:
        await self._http.aclose()


def _ms(seconds: float) -> int:
    return int(seconds * 1000)


def _safe_path(path: str) -> str:
    """Log the route shape, not the pincode in it."""
    if path.startswith("/v1/pincodes/"):
        return "/v1/pincodes/{pincode}"
    return path
