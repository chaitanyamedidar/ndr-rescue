"""Typed shapes for what the TMS returns, and the errors a caller can route on."""
from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict


class _Loose(BaseModel):
    # The TMS may add fields; never reject unknown keys.
    model_config = ConfigDict(extra="ignore")


class Customer(_Loose):
    name: str = ""
    phone: str = ""
    preferred_language: Optional[str] = None


class Address(_Loose):
    line1: Optional[str] = None
    landmark: Optional[str] = None
    city: Optional[str] = None
    pincode: Optional[str] = None


class Item(_Loose):
    sku: Optional[str] = None
    name: str = ""
    qty: int = 1


class Ndr(_Loose):
    ndr_id: str
    awb: str
    brand: str = ""
    reason_code: str
    courier_remark: str = ""
    attempt_no: int = 1
    attempted_at: Optional[str] = None
    payment_mode: str = "COD"
    cod_amount: Optional[float] = None
    customer: Customer = Customer()
    address: Address = Address()
    items: list[Item] = []
    status: Optional[str] = None


class NextAttempt(_Loose):
    date: str
    slot: str


class TimelineEntry(_Loose):
    at: str
    event: str
    detail: Optional[str] = None


class Shipment(_Loose):
    awb: str
    status: str = ""
    payment_mode: Optional[str] = None
    payment_link: Optional[str] = None
    address: Address = Address()
    next_attempt: Optional[NextAttempt] = None
    opted_out: bool = False
    timeline: list[TimelineEntry] = []


class Pincode(_Loose):
    pincode: str
    valid: bool = False
    serviceable: bool = False


class TmsError(Exception):
    """Base class. `code` is the TMS error code when there is one."""

    def __init__(self, message: str = "", code: str = "", status: int = 0):
        super().__init__(message or code)
        self.code = code
        self.status = status


class TmsUnavailable(TmsError):
    """5xx, timeout, connection error or rate limit, still failing when the deadline was reached."""


class TmsRejected(TmsError):
    """The TMS refused the request as invalid (422, or 409 OPTED_OUT). Never retried."""


class TmsUnauthorized(TmsError):
    """401: the API key is wrong."""


class TmsNotFound(TmsError):
    """404: no such shipment."""


def error_from_response(status: int, body: Any) -> TmsError:
    code, message = "", ""
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        code = str(body["error"].get("code", ""))
        message = str(body["error"].get("message", ""))
    if status == 401:
        return TmsUnauthorized(message, code or "UNAUTHORIZED", status)
    if status == 404:
        return TmsNotFound(message, code or "NOT_FOUND", status)
    if status in (409, 422) or 400 <= status < 500:
        return TmsRejected(message, code or f"HTTP_{status}", status)
    return TmsUnavailable(message, code or f"HTTP_{status}", status)
