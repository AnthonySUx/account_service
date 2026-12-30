"""ASGI application and service lifecycle."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from operator import le, lt

import yaml
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from account_service import __version__
from account_service.api import db, internal, routes
from account_service.api.config import Settings
from account_service.api.delivery import Delivery
from account_service.api.errors import (
    APIError,
    api_error_handler,
    error_response,
    http_error_handler,
    request_validation_error_handler,
)
from account_service.api.limits import AccountLimits, client_ip
from account_service.api.models import AccountEvent, EmailCode, Grant
from account_service.api.schema_version import check_schema_current

logger = logging.getLogger(__name__)
MAX_BODY_BYTES = 64 * 1024
CLEANUP_BATCH_SIZE = 500


def configure_logging():
    app_logger = logging.getLogger("account_service")
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)
    app_logger.propagate = False


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RequestBoundary:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_no_store(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = [(k, v) for k, v in message["headers"] if k.lower() != b"cache-control"]
                message = {**message, "headers": [*headers, (b"cache-control", b"no-store")]}
            await send(message)

        try:
            if scope["method"] == "POST":
                receive = await self._read_body(scope, receive)
                root = scope.get("root_path", "").rstrip("/")
                path = scope["path"]
                if root and path.startswith(root + "/"):
                    path = path[len(root):]
                if path == "/v1/register":
                    request = Request(scope)
                    request.app.state.limits.charge(
                        ("register_ip", client_ip(request), 3600, 20), code="register_locked",
                    )
            await self.app(scope, receive, send_no_store)
        except ClientDisconnect:
            return
        except APIError as error:
            if not started:
                await error_response(error)(scope, receive, send_no_store)
        except Exception:
            # Exception messages and tracebacks from drivers can contain user data.
            logger.error("Unexpected API request failure")
            if not started:
                error = APIError(500, "internal_error", "Internal server error")
                await error_response(error)(scope, receive, send_no_store)

    @staticmethod
    async def _read_body(scope, receive):
        length = next((value for key, value in scope["headers"] if key == b"content-length"), b"0")
        clean_length = length.lstrip(b"0")
        oversized = clean_length.isdigit() and (
            len(clean_length) > 5 or int(clean_length) > MAX_BODY_BYTES
        )
        if oversized:
            raise APIError(413, "request_too_large", "Request body exceeds 64 KB")
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise ClientDisconnect()
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                raise APIError(413, "request_too_large", "Request body exceeds 64 KB")
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        pending = True

        async def replay():
            nonlocal pending
            if pending:
                pending = False
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        return replay


def prune_expired(engine, now):
    current = now()
    for model, timestamp, deadline, expired in (
        (EmailCode, EmailCode.expires_at, current, le),
        (Grant, Grant.expires_at, current, le),
        (AccountEvent, AccountEvent.created_at, current - timedelta(days=90), lt),
    ):
        cutoff = expired(timestamp, deadline)
        criteria = (cutoff,)
        while True:
            ids = []
            try:
                with db.transaction(engine, write=True) as session:
                    ids = db.matching_ids(session, model, *criteria, limit=CLEANUP_BATCH_SIZE)
                    for row in db.lock_rows(session, model, ids):
                        if expired(getattr(row, timestamp.key), deadline):
                            session.delete(row)
            except Exception:
                logger.warning("Account data cleanup failed")
            if len(ids) < CLEANUP_BATCH_SIZE:
                break
            # Advance past failed batches too so a bad row cannot block later batches.
            criteria = (cutoff, model.id > ids[-1])


async def _periodic_cleanup(engine, now, stop, limits):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=3600)
        except TimeoutError:
            await run_in_threadpool(prune_expired, engine, now)
            limits.sweep()


def create_app(*, engine=None, settings=None, now=utcnow, limits=None):
    if settings is None:
        configure_logging()
        db.load_local_env()
        settings = Settings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        active_engine = engine if engine is not None else db.database_engine(settings.database_url)
        try:
            try:
                await run_in_threadpool(check_schema_current, active_engine)
            except (SQLAlchemyError, TypeError, ValueError):
                raise RuntimeError("Could not check the database schema. Check DATABASE_URL and database access.") from None
            await run_in_threadpool(prune_expired, active_engine, now)
            app.state.engine = active_engine
            # Uvicorn's access records include the raw request target and query string.
            access_logger = logging.getLogger("uvicorn.access")
            access_was_disabled = access_logger.disabled
            access_logger.disabled = True
            try:
                await app.state.delivery.start()
                stop = asyncio.Event()
                cleanup = asyncio.create_task(_periodic_cleanup(active_engine, now, stop, app.state.limits))
                try:
                    yield
                finally:
                    stop.set()
                    cleanup.cancel()
                    await asyncio.gather(cleanup, return_exceptions=True)
                    await app.state.delivery.close()
            finally:
                access_logger.disabled = access_was_disabled
        finally:
            if engine is None:
                active_engine.dispose()

    app = FastAPI(
        title="Account Service",
        version=__version__,
        lifespan=lifespan,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url=None,
    )
    if settings.docs_enabled:
        contract = db.PROJECT_ROOT / "docs/api/account-service.yaml"
        schema = yaml.safe_load(contract.read_text(encoding="utf-8"))
        app.openapi = lambda: schema
    app.router.redirect_slashes = False
    app.state.settings = settings
    app.state.now = now
    app.state.limits = limits if limits is not None else AccountLimits()
    app.state.delivery = Delivery(settings)
    app.add_middleware(RequestBoundary)
    app.add_exception_handler(APIError, api_error_handler)
    app.add_exception_handler(HTTPException, http_error_handler)
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    app.include_router(routes.router)
    app.include_router(internal.router)
    return app
