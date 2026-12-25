"""Shared types between the state machine (backend track) and the parsers (ML track).

This file is the Python contract. Change it only through the lead.
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

Language = Literal["en", "hinglish", "hi", "ta"]
Slot = Literal["morning", "afternoon", "evening"]
Intent = Literal[
    "reattempt",       # wants delivery again; day/slot fields may be filled
    "address_update",  # gives or corrects address parts
    "prepaid",         # wants to pay online instead of cash
    "rto",             # does not want it / did not order / cancel
    "stop",            # asks us to stop messaging (opt-out)
    "abuse",           # insult or hostility with no request
    "off_topic",       # unrelated to the delivery
    "discount_ask",    # asks for a discount, refund or free delivery
    "confirm",         # yes to the last question
    "deny",            # no to the last question
    "unclear",
]
Expecting = Literal["slot", "address", "pincode", "landmark", "confirm", "choice"]


class ParseContext(BaseModel):
    """What the parser may know about the conversation. Never contains PII."""

    reason_code: str
    status: str
    open_action: Optional[str] = None      # action of the open proposal, if any
    last_question: Optional[str] = None    # template id of the last agent message
    expecting: Optional[Expecting] = None  # what the last agent message asked for


class ParsedTurn(BaseModel):
    """What one customer message means. Filled by the rule parser, or by the LLM when rules are unsure."""

    intent: Intent = "unclear"
    confident: bool = False  # rules: exactly one intent matched and its required fields are present

    # Day and time, as the customer said them. Resolved to a date in code, never by a parser.
    day_offset: Optional[int] = Field(default=None, ge=0, le=14)     # 0 today, 1 tomorrow, 2 day after
    weekday: Optional[int] = Field(default=None, ge=0, le=6)         # 0 Monday .. 6 Sunday
    day_of_month: Optional[int] = Field(default=None, ge=1, le=31)
    hour: Optional[int] = Field(default=None, ge=0, le=23)           # 24 h clock
    slot: Optional[Slot] = None

    # Address parts. Only the rule parser fills these; addresses never go to the LLM.
    line1: Optional[str] = None
    landmark: Optional[str] = None
    pincode: Optional[str] = None            # exactly 6 digits, spaces removed
    pincode_candidates: list[str] = Field(default_factory=list)  # digit runs offered as a pincode, any length 4-7

    has_stop_cue: bool = False   # a "stop messaging me" cue, e.g. STOP, "stop bhejna band karo"
    has_insult: bool = False     # an insult or hostile phrase, e.g. "useless idiots", "pagal ho kya"

    parser: Literal["rules", "llm"] = "rules"
    route_reason: Optional[str] = None
    prompt_version: Optional[str] = None


class KnownPii(BaseModel):
    """Values the mask must remove wherever they appear."""

    name: Optional[str] = None
    phone: Optional[str] = None
    address_line1: Optional[str] = None
    pincode: Optional[str] = None
