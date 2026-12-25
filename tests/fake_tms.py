"""An in-memory TMS that behaves like the sandbox we measured, with failure injection.

Measured behaviours reproduced here:
- same Idempotency-Key replays the stored response and does not book again
- a different key with the same body books a second time (two timeline rows)
- a replayed old key returns its OLD stored response even if a newer write changed the booking
- no order guard: a re-attempt is accepted after an RTO
- 422 BAD_DATE / SUNDAY / BAD_SLOT / BAD_PINCODE / NOT_SERVICEABLE, 409 OPTED_OUT
- per_page capped at 50
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any, Callable, Optional

import httpx

from app.tms.client import RateLimiter, TmsClient

BASE = "http://tms.test"
SERVICEABLE = {"560038", "400013", "400021", "411021", "641012", "800012", "110016", "226010", "600020"}


class FakeClock:
    """Time moves only when something sleeps, so tests are instant and deterministic."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class FakeTms:
    def __init__(self, today: Optional[date] = None):
        self.today = today or date(2026, 12, 28)  # a Monday
        self.shipments: dict[str, dict[str, Any]] = {}
        self.ndrs: list[dict[str, Any]] = []
        self.idem: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []          # (method, path)
        self.write_posts: list[tuple[str, str]] = []    # (path, idempotency key) for every POST received
        self.lose_response_after_write = 0   # next N writes are APPLIED, then answered with 500
        self.fail_before_write = 0           # next N writes are NOT applied and answered with 500
        self.fail_reads = 0                  # next N GETs answer 500
        self.fail_all_writes = False
        self.rate_limit_next = 0             # next N calls answer 429 with Retry-After
        self.hook: Optional[Callable[[httpx.Request], None]] = None

    # ---- setup ----------------------------------------------------------------------------

    def add_shipment(self, awb: str = "AWB1", reason: str = "CUSTOMER_NOT_REACHABLE",
                     language: Optional[str] = "en", city: str = "Mumbai", pincode: str = "400013",
                     phone: str = "9000000001") -> dict[str, Any]:
        self.shipments[awb] = {
            "awb": awb, "brand": "Wakefit", "status": "NDR", "payment_mode": "COD", "cod_amount": 399,
            "address": {"line1": "12, Test Street", "city": city, "pincode": pincode},
            "next_attempt": None, "opted_out": False, "payment_link": None,
            "timeline": [{"at": "t0", "event": "DELIVERY_FAILED", "detail": reason}],
        }
        ndr = {
            "ndr_id": "NDR" + awb, "awb": awb, "brand": "Wakefit", "reason_code": reason,
            "courier_remark": "", "attempt_no": 1, "attempted_at": "2026-12-28T04:00:00.000Z",
            "payment_mode": "COD", "cod_amount": 399,
            "customer": {"name": "Asha Rao", "phone": phone, "preferred_language": language},
            "address": {"line1": "12, Test Street", "city": city, "pincode": pincode},
            "items": [{"sku": "SKU1", "name": "Kurta", "qty": 1}], "status": "open",
        }
        self.ndrs.append(ndr)
        return ndr

    def events(self, awb: str, name: str) -> list[dict[str, Any]]:
        return [e for e in self.shipments[awb]["timeline"] if e["event"] == name]

    def client(self, clock: Optional[FakeClock] = None, per_min: float = 60000.0, max_tries: int = 5) -> TmsClient:
        clock = clock or FakeClock()
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        return TmsClient(BASE, "test-key", http=http, max_tries=max_tries, clock=clock, sleep=clock.sleep,
                         limiter=RateLimiter(per_min=per_min, clock=clock, sleep=clock.sleep),
                         default_deadline_s=45.0)

    # ---- http -----------------------------------------------------------------------------

    def _err(self, status: int, code: str, message: str = "") -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": code, "message": message or code}})

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.hook:
            self.hook(request)
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            return httpx.Response(429, headers={"Retry-After": "21"},
                                  json={"error": {"code": "RATE_LIMITED", "message": "Too many requests"}})
        if request.headers.get("Authorization") != "Bearer test-key":
            return self._err(401, "UNAUTHORIZED")
        if method == "GET":
            if self.fail_reads > 0:
                self.fail_reads -= 1
                return self._err(500, "INTERNAL", "Upstream timeout")
            return self._get(request)
        return self._post(request)

    def _get(self, request: httpx.Request) -> httpx.Response:
        path, q = request.url.path, request.url.params
        if path == "/v1/ndr":
            rows = self.ndrs
            if q.get("awb"):
                rows = [n for n in rows if n["awb"] == q["awb"]]
            elif q.get("status"):
                rows = [n for n in rows if n["status"] == q["status"]]
            per = min(int(q.get("per_page", 50)), 50)
            page = int(q.get("page", 1))
            chunk = rows[(page - 1) * per: page * per]
            nxt = page + 1 if page * per < len(rows) else None
            return httpx.Response(200, json={"data": chunk, "page": page, "per_page": per,
                                             "total": len(rows), "next_page": nxt})
        if path.startswith("/v1/shipments/"):
            awb = path.split("/")[3]
            if awb not in self.shipments:
                return self._err(404, "NOT_FOUND", "No such shipment")
            return httpx.Response(200, json=self.shipments[awb])
        if path.startswith("/v1/pincodes/"):
            pin = path.split("/")[3]
            valid = pin.isdigit() and len(pin) == 6
            return httpx.Response(200, json={"pincode": pin, "valid": valid,
                                             "serviceable": valid and pin in SERVICEABLE})
        return self._err(404, "NOT_FOUND")

    def _post(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        parts = path.split("/")
        awb, action = parts[3], parts[4]
        key = request.headers.get("Idempotency-Key", "")
        self.write_posts.append((path, key))
        if awb not in self.shipments:
            return self._err(404, "NOT_FOUND", "No such shipment")
        if self.fail_all_writes:
            return self._err(500, "INTERNAL")
        if self.fail_before_write > 0:
            self.fail_before_write -= 1
            return self._err(500, "INTERNAL")
        if key and key in self.idem:
            return httpx.Response(200, json=self.idem[key])   # replay: stored response, nothing applied
        body = json.loads(request.content or b"{}")
        s = self.shipments[awb]
        if action == "reattempt":
            if s["opted_out"]:
                return self._err(409, "OPTED_OUT", "Customer opted out of messages")
            if body.get("slot") not in ("morning", "afternoon", "evening"):
                return self._err(422, "BAD_SLOT")
            try:
                d = date.fromisoformat(body.get("date", ""))
            except ValueError:
                return self._err(422, "BAD_DATE")
            if not (self.today <= d <= self.today + timedelta(days=3)):
                return self._err(422, "BAD_DATE", "date out of window")
            if d.weekday() == 6:
                return self._err(422, "SUNDAY")
            s["status"] = "REATTEMPT_SCHEDULED"
            s["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
            s["timeline"].append({"at": "t", "event": "REATTEMPT_SCHEDULED", "detail": f"{body['date']} {body['slot']}"})
        elif action == "address":
            pin = str(body.get("pincode", ""))
            if not (pin.isdigit() and len(pin) == 6):
                return self._err(422, "BAD_PINCODE", "pincode must be 6 digits")
            if pin not in SERVICEABLE:
                return self._err(422, "NOT_SERVICEABLE")
            s["address"] = {"line1": body.get("line1"), "landmark": body.get("landmark"),
                            "city": body.get("city") or s["address"].get("city"), "pincode": pin}
            s["timeline"].append({"at": "t", "event": "ADDRESS_UPDATED", "detail": ""})
        elif action == "payment-mode":
            if body.get("mode") != "prepaid":
                return self._err(422, "BAD_MODE")
            s["payment_mode"] = "PREPAID_PENDING"
            s["payment_link"] = f"https://pay.dellivery.example/{awb}"
            s["timeline"].append({"at": "t", "event": "PAYMENT_LINK_SENT", "detail": ""})
        elif action == "rto":
            s["status"] = "RTO_CONFIRMED"
            s["timeline"].append({"at": "t", "event": "RTO_CONFIRMED", "detail": body.get("reason", "")})
        elif action == "opt-out":
            s["opted_out"] = True
            s["timeline"].append({"at": "t", "event": "CUSTOMER_OPTED_OUT", "detail": ""})
        else:
            return self._err(404, "NOT_FOUND")
        response = {k: v for k, v in s.items() if k != "timeline"}
        response = json.loads(json.dumps(response))
        if key:
            self.idem[key] = response
        if self.lose_response_after_write > 0:
            self.lose_response_after_write -= 1
            return self._err(500, "INTERNAL", "Upstream timeout")   # applied, but the caller never hears
        return httpx.Response(200, json=response)
