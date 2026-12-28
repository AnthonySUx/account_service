"""Bounded, asynchronous dispatch for committed account changes."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from http.cookiejar import CookieJar, DefaultCookiePolicy
from queue import Queue
from threading import BoundedSemaphore, Event, Lock, Thread

import httpx

from account_service.api.config import Settings
from account_service.api.email_delivery import AccountEmail, deliver

logger = logging.getLogger(__name__)
_QUEUE_SIZE = 128
_REQUEST_TIMEOUT = 5
_CONNECT_TIMEOUT = 2
_RETRY_DELAY = 1
_SHUTDOWN_TIMEOUT = 5


class Delivery:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        wait_before_retry: Callable[[float], Awaitable] = asyncio.sleep,
    ):
        self._settings = settings
        self._transport = transport
        self._wait_before_retry = wait_before_retry
        self._lock = Lock()
        self._accepting = False
        self._notices: dict[str, asyncio.Queue[str | None]] = {}
        self._notice_slots: dict[str, BoundedSemaphore] = {}
        self._workers: set[asyncio.Task] = set()
        self._mail_inbox: Queue[AccountEmail | None] = Queue()
        self._mail_slots = BoundedSemaphore(_QUEUE_SIZE)
        self._discard_mail = Event()
        self._mail_done: asyncio.Future | None = None

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        # Transport diagnostics can include upstream addresses or other contextual data.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        for app in self._settings.notifications:
            self._notices[app] = asyncio.Queue()
            self._notice_slots[app] = BoundedSemaphore(_QUEUE_SIZE)
            self._workers.add(self._loop.create_task(self._notify_worker(app)))
        if self._settings.email_delivery.mode != "disabled":
            self._mail_done = self._loop.create_future()
            if self._settings.email_delivery.mode == "log":
                logger.warning("EMAIL_DELIVERY=log exposes verification codes. Use only for local development.")
            # A blocked SMTP call cannot outlive the shutdown deadline and hold the process open.
            Thread(target=self._mail_worker, name="account-email-delivery", daemon=True).start()
        with self._lock:
            self._accepting = True

    def enqueue_email(self, email: AccountEmail) -> None:
        with self._lock:
            if self._accepting and self._mail_done is not None:
                if self._mail_slots.acquire(blocking=False):
                    self._mail_inbox.put_nowait(email)
                else:
                    logger.warning("Account email delivery queue is full")

    def enqueue_notification(self, account_id: str) -> None:
        with self._lock:
            if not self._accepting:
                return
            for app, inbox in self._notices.items():
                # Reserve space before submitting a callback so the handoff is bounded too.
                if self._notice_slots[app].acquire(blocking=False):
                    self._loop.call_soon_threadsafe(inbox.put_nowait, account_id)
                else:
                    logger.warning("Account notification failed for %s: QueueFull", app)

    async def close(self) -> None:
        with self._lock:
            if not self._accepting:
                return
            self._accepting = False
            for inbox in self._notices.values():
                self._loop.call_soon(inbox.put_nowait, None)
            if self._mail_done is not None:
                self._mail_inbox.put_nowait(None)

        jobs: set[asyncio.Future] = set(self._workers)
        if self._mail_done is not None:
            jobs.add(self._mail_done)
        if jobs:
            _, pending = await asyncio.wait(jobs, timeout=_SHUTDOWN_TIMEOUT)
            if pending:
                self._discard_mail.set()
                for job in pending:
                    job.cancel()
                logger.warning("Account delivery shutdown deadline reached")

    def _mark_mail_done(self) -> None:
        if not self._mail_done.done():
            self._mail_done.set_result(None)

    def _mail_worker(self) -> None:
        try:
            while not self._discard_mail.is_set():
                email = self._mail_inbox.get()
                if email is None:
                    return
                try:
                    if not self._discard_mail.is_set():
                        deliver(self._settings.email_delivery, email)
                finally:
                    self._mail_slots.release()
        finally:
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._mark_mail_done)

    async def _notify_worker(self, app: str) -> None:
        base_url, key = self._settings.notifications[app]
        endpoint = base_url + "/api/internal/account-changed"
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(_REQUEST_TIMEOUT, connect=_CONNECT_TIMEOUT),
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
            headers={"Authorization": b"Bearer " + key.encode("utf-8")},
        ) as client:
            while (account_id := await self._notices[app].get()) is not None:
                try:
                    await self._notify(client, endpoint, app, account_id)
                finally:
                    self._notice_slots[app].release()

    async def _notify(self, client: httpx.AsyncClient, endpoint: str, app: str, account_id: str) -> None:
        for attempt in range(2):
            if attempt:
                await self._wait_before_retry(_RETRY_DELAY)
            try:
                async with asyncio.timeout(_REQUEST_TIMEOUT):
                    async with client.stream("POST", endpoint, json={"account_id": account_id}) as response:
                        if response.status_code == 202:
                            return
                        reason = f"HTTP{response.status_code}"
            except Exception as exc:
                reason = type(exc).__name__
            logger.warning("Account notification failed for %s: %s", app, reason)
