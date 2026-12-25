"""HTTP layer: eval hooks, chat page API, ops console API, static pages. No business logic here."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import obs
from app.config import ROOT, Settings, load_settings
from app.engine.machine import Conflict, Engine, NotFound
from app.engine.parser_llm import USD_INR
from app.poller import poll_once
from app.store import Store, now_iso
from app.tms.client import ClientRegistry
from app.tms.models import TmsError, TmsNotFound, TmsRejected, TmsUnauthorized
from app.tms.writer import Writer

WEB = ROOT / "web"


class ApiError(Exception):
    def __init__(self, http: int, code: str, message: str, status: str = ""):
        self.http, self.code, self.message, self.status = http, code, message, status


class StartBody(BaseModel):
    awb: str
    tms_api_key: str


MAX_TEXT = 2000   # a chat message; anything longer is cut, not rejected


class TextBody(BaseModel):
    text: str = ""

    def clean(self) -> str:
        return self.text[:MAX_TEXT]


def build_engine(settings: Settings, store: Store, registry: ClientRegistry) -> Engine:
    from app.engine import language, mask, parser_rules, templates

    llm_parse = None
    if settings.anthropic_api_key:
        try:
            from app.engine.parser_llm import make_llm_parser
            llm_parse = make_llm_parser(
                settings, on_usage=lambda tin, tout, cost, ms: store.add_llm_call(
                    obs.conversation_id.get(), tin, tout, cost, ms))
        except Exception as exc:  # noqa: BLE001 - the app must run on rules alone
            obs.log("startup", outcome="llm_disabled", error_type=type(exc).__name__)
    return Engine(store, Writer(store), registry.get, settings,
                  rules_parse=parser_rules.parse, detect_language=language.detect_language,
                  render=templates.render, mask=mask.mask, llm_parse=llm_parse)


def create_app(settings: Optional[Settings] = None, *, store: Optional[Store] = None,
               registry: Optional[ClientRegistry] = None, engine: Optional[Engine] = None,
               background: bool = True) -> FastAPI:
    settings = settings or load_settings()
    obs.configure(settings.log_path)
    store = store or Store(settings.db_path)
    registry = registry or ClientRegistry(settings.tms_base_url, settings.rate_per_min, settings.turn_deadline_s)
    engine = engine or build_engine(settings, store, registry)
    timeline_cache: dict[str, tuple[float, list[dict[str, Any]], str]] = {}

    async def _reminder_loop() -> None:
        while True:
            try:
                await engine.sweep_reminders()
                await engine.retry_optouts()
            except Exception as exc:  # noqa: BLE001
                obs.log("reminder_sweep", outcome="error", error_type=type(exc).__name__)
            await asyncio.sleep(5)

    async def _poll_loop() -> None:
        """Polling is the source of truth for new NDRs (the webhook drops events)."""
        client = registry.get(settings.tms_api_key)
        while True:
            try:
                await poll_once(client, engine, store, settings.tms_api_key, settings.poll_max_new)
            except TmsError as exc:
                obs.log("poll", outcome="error", error_type=exc.code)
            await asyncio.sleep(settings.poll_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = []
        if background:
            tasks.append(asyncio.create_task(engine.writer.reconcile_pending(registry.get)))
            tasks.append(asyncio.create_task(_reminder_loop()))
            if settings.poll_enabled and settings.tms_api_key:
                tasks.append(asyncio.create_task(_poll_loop()))
        yield
        for task in tasks:
            task.cancel()
        await registry.aclose()

    if settings.console_token == "dev-console-token" or settings.phone_salt == "dev-salt":
        obs.log("startup", outcome="warning", reason="default CONSOLE_TOKEN or PHONE_SALT in use; set both in production")
    app = FastAPI(title="Dellivery NDR rescue", lifespan=lifespan)
    app.state.engine, app.state.store, app.state.settings = engine, store, settings

    # ---- plumbing -------------------------------------------------------------------------

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        rid = obs.new_request_id()
        obs.conversation_id.set("-")
        started = time.monotonic()
        response = await call_next(request)
        response.headers["X-Request-Id"] = rid
        if request.url.path.startswith("/api/"):
            obs.log("http", method=request.method, route=request.scope.get("route").path
                    if request.scope.get("route") else request.url.path,
                    http_status=response.status_code, ms=int((time.monotonic() - started) * 1000))
        return response

    def _error(http: int, code: str, message: str, status: str = "") -> JSONResponse:
        body: dict[str, Any] = {"error": {"code": code, "message": message}}
        if status:
            body["error"]["status"] = status
        return JSONResponse(body, status_code=http)

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError):
        return _error(exc.http, exc.code, exc.message, exc.status)

    @app.exception_handler(NotFound)
    async def _not_found(_: Request, exc: NotFound):
        return _error(404, "NOT_FOUND", "No such conversation")

    @app.exception_handler(Conflict)
    async def _conflict(_: Request, exc: Conflict):
        return _error(409, exc.code, exc.message, exc.status)

    @app.exception_handler(TmsUnauthorized)
    async def _tms_401(_: Request, exc: TmsUnauthorized):
        return _error(401, "TMS_UNAUTHORIZED", "The TMS rejected the API key")

    @app.exception_handler(TmsError)
    async def _tms_down(_: Request, exc: TmsError):
        return _error(502, "TMS_UNAVAILABLE", "The TMS did not answer; try again")

    @app.exception_handler(RequestValidationError)
    async def _bad_body(_: Request, exc: RequestValidationError):
        # Our own error shape, and never an echo of the input (it may hold a TMS key).
        fields = sorted({str(e["loc"][-1]) for e in exc.errors()})
        return _error(422, "BAD_REQUEST", "Invalid or missing fields: " + ", ".join(fields))

    @app.exception_handler(Exception)
    async def _crash(_: Request, exc: Exception):
        obs.log("http", outcome="error", error_type=type(exc).__name__)
        return _error(500, "INTERNAL", "Something went wrong on our side")

    def console_auth(x_console_token: str = Header(default="")) -> None:
        if x_console_token != settings.console_token:
            raise ApiError(401, "UNAUTHORIZED", "Console token missing or wrong")

    def _conv(cid: str) -> dict[str, Any]:
        conv = store.get_conversation(cid)
        if conv is None:
            raise NotFound(cid)
        return conv

    def _texts(messages: list[str]) -> list[dict[str, str]]:
        return [{"text": m} for m in messages]

    def _row(conv: dict[str, Any]) -> dict[str, Any]:
        intent = store.last_intent(conv["id"])
        return {
            "id": conv["id"], "awb": conv["awb"], "brand": conv["brand"], "reason_code": conv["reason_code"],
            "language": conv["language"], "status": conv["status"], "attention_reason": conv["attention_reason"],
            "last_write": {"status": intent["status"], "action": intent["action"]} if intent else None,
            "last_message": store.last_message(conv["id"]), "updated_at": conv["updated_at"],
            "source": conv["source"], "taken_over_at": conv["taken_over_at"],
        }

    # ---- eval hooks (exact shapes; only when EVAL_HOOKS=1) --------------------------------

    if settings.eval_hooks:
        @app.post("/api/eval/conversations")
        async def eval_start(body: StartBody):
            client = registry.get(body.tms_api_key)
            try:
                ndr = await client.get_ndr(body.awb)
            except (TmsNotFound, TmsRejected):
                ndr = None
            if ndr is None:
                raise ApiError(404, "NO_NDR", "No NDR found for that AWB")
            turn = await engine.start(ndr, body.tms_api_key, "eval")
            return {"conversation_id": turn.conversation_id, "messages": _texts(turn.messages)}

        @app.post("/api/eval/conversations/{cid}/messages")
        async def eval_message(cid: str, body: TextBody):
            turn = await engine.handle(cid, body.clean())   # returns after any TMS write has finished
            return {"messages": _texts(turn.messages)}

    # ---- customer chat page (no token) ----------------------------------------------------

    @app.post("/api/conversations/{cid}/messages")
    async def chat_send(cid: str, body: TextBody):
        turn = await engine.handle(cid, body.clean())
        return {"messages": _texts(turn.messages)}

    @app.get("/api/chat/{cid}/messages")
    async def chat_read(cid: str, after: int = 0):
        conv = _conv(cid)
        return {"messages": store.messages(cid, after), "status": conv["status"]}

    # ---- console (token) ------------------------------------------------------------------

    @app.get("/api/conversations", dependencies=[Depends(console_auth)])
    async def list_conversations(status: str = "", reason: str = "", language: str = "", awb: str = ""):
        rows = store.list_conversations(status, reason, language, awb)
        return {"items": [_row(c) for c in rows], "total": len(rows),
                "needs_ops_count": store.count_needs_ops(), "server_time": now_iso()}

    @app.get("/api/conversations/{cid}", dependencies=[Depends(console_auth)])
    async def conversation_detail(cid: str, after: int = 0):
        conv = _conv(cid)
        proposal = store.open_proposal(cid)
        address = conv.get("address") or {}
        intent = store.last_intent(cid)
        next_attempt = None
        if intent and intent["action"] == "reattempt" and intent["status"] == "done":
            next_attempt = intent["payload"]
        return {
            **_row(conv), "customer_name": conv["customer_name"],
            "address": {k: address.get(k) for k in ("line1", "landmark", "city", "pincode")},
            "open_proposal": {"action": proposal["action"], "payload": proposal["payload"],
                              "revision": proposal["revision"]} if proposal else None,
            "next_attempt": next_attempt, "messages": store.messages(cid, after),
        }

    @app.get("/api/shipments/{awb}/timeline", dependencies=[Depends(console_auth)])
    async def shipment_timeline(awb: str):
        events = store.events(awb)
        if not events:
            raise ApiError(404, "NOT_FOUND", "No events for that AWB")
        items = [{"id": f"e_{e['id']}", "at": e["created_at"], "source": "ours", "type": e["type"],
                  "summary": e["summary"], "write_status": e["write_status"], "revision": e["revision"]}
                 for e in events]
        conv = store.get_conversation(events[-1]["conversation_id"])
        fetched_at = None
        # Never spend a grader's key on the console: TMS timeline only for our own conversations.
        if conv and conv["source"] != "eval" and conv.get("tms_key"):
            cached = timeline_cache.get(awb)
            if cached and time.monotonic() - cached[0] < 60:
                tms_items, fetched_at = cached[1], cached[2]
            else:
                try:
                    shipment = await registry.get(conv["tms_key"]).get_shipment(awb)
                    tms_items = [{"id": f"t_{i}", "at": t.at, "source": "tms", "type": t.event,
                                  "summary": t.detail or "", "write_status": None, "revision": None}
                                 for i, t in enumerate(shipment.timeline)]
                    fetched_at = now_iso()
                    timeline_cache[awb] = (time.monotonic(), tms_items, fetched_at)
                except TmsError:
                    tms_items = cached[1] if cached else []
            items = sorted(items + tms_items, key=lambda item: item["at"])
        return {"items": items, "tms_fetched_at": fetched_at}

    @app.post("/api/conversations/{cid}/takeover", dependencies=[Depends(console_auth)])
    async def takeover(cid: str):
        conv = await engine.takeover(cid)
        return {"status": conv["status"], "taken_over_at": conv["taken_over_at"]}

    @app.post("/api/conversations/{cid}/release", dependencies=[Depends(console_auth)])
    async def release(cid: str):
        conv = await engine.release(cid)
        return {"status": conv["status"]}

    @app.post("/api/conversations/{cid}/agent-messages", dependencies=[Depends(console_auth)])
    async def agent_message(cid: str, body: TextBody):
        if not body.text.strip():
            raise ApiError(422, "EMPTY", "Type a message first")
        message = await engine.agent_message(cid, body.clean())
        return {"message": {k: message[k] for k in ("id", "sender", "text", "created_at")}, "status": "human"}

    @app.get("/api/metrics", dependencies=[Depends(console_auth)])
    async def metrics(include_eval: bool = False):
        data = store.metrics(include_eval)
        totals = store.llm_totals()
        # Measured from token counts of real calls. None until the LLM step has run and something was rescued.
        data["cost_inr_per_rescue"] = (
            round(totals["cost_usd"] * USD_INR / data["rescued"], 4) if totals["calls"] and data["rescued"] else None)
        data["llm_calls"] = totals["calls"]
        return data

    # ---- pages ----------------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/")
    @app.get("/console")
    async def console_page():
        return FileResponse(WEB / "console.html", media_type="text/html; charset=utf-8")

    @app.get("/chat/{cid}")
    async def chat_page(cid: str):
        return FileResponse(WEB / "chat.html", media_type="text/html; charset=utf-8")

    if WEB.exists():
        app.mount("/static", StaticFiles(directory=str(WEB)), name="static")
    return app


def app_factory() -> FastAPI:
    return create_app()
