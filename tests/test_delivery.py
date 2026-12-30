"""The background transports use bounded queues and redact provider diagnostics."""

import asyncio
import json
import logging
from email.headerregistry import Address
from threading import Event, Thread

import httpx
import pytest

from account_service.api import delivery, email_delivery
from account_service.api.config import Settings
from account_service.api.delivery import Delivery
from account_service.api.email_delivery import AccountEmail, EmailDelivery

ACCOUNT_ID = "4c1772e3-0cfc-4106-baa6-4967515a47a7"
RECIPIENT = "related-person@example.test"
CODE = "513079"
STOCK_KEY = "stock-notify" * 4
PET_KEY = "pet-notify" * 4


def settings(email_mode="disabled", base_url=None):
    env = {
        "DATABASE_URL": "sqlite:///",
        "SERVICE_ID": ACCOUNT_ID,
        "AUTH_SECRET": "auth" * 9,
        "STOCK_MANAGER_SERVICE_KEYS": "stock-service" * 3,
        "EMAIL_DELIVERY": email_mode,
    }
    if base_url:
        env.update({
            "STOCK_MANAGER_NOTIFY_URL": f"{base_url}/stock",
            "STOCK_MANAGER_NOTIFY_KEY": STOCK_KEY,
            "PET_MANAGER_NOTIFY_URL": f"{base_url}/pet",
            "PET_MANAGER_NOTIFY_KEY": PET_KEY,
        })
    return Settings.from_env(env)


@pytest.mark.parametrize(
    ("locale", "client_id", "subject", "app_name"),
    [
        ("en", "stock_manager", "New sign-in", "Stock Manager"),
        ("zh-CN", "pet_manager", "新登录", "Pet Manager"),
    ],
)
def test_sign_in_email_names_the_app(locale, client_id, subject, app_name):
    sender = Address(addr_spec="sender@example.test")
    email = AccountEmail("new_device", RECIPIENT, locale, client_id=client_id)
    message = email.build_message(sender)
    assert str(message["To"]) == RECIPIENT
    assert str(message["Subject"]) == subject
    for preference in ("plain", "html"):
        body = message.get_body(preferencelist=(preference,)).get_content()
        assert "Stock Manager / Pet Manager" in body
        assert body.count(app_name) == 2
    assert RECIPIENT not in repr(email)


@pytest.mark.parametrize(("port", "starttls", "implicit_tls"), [(587, "true", False), (465, "false", True)])
def test_smtp_uses_expected_transport(monkeypatch, port, starttls, implicit_tls):
    sent = []
    actions = []

    class FakeSMTP:
        def __init__(self, host, port, *, timeout, **kwargs):
            actions.append(("connect", host, port, timeout, "context" in kwargs))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def starttls(self, *, context):
            actions.append(("starttls", context is not None))

        def login(self, user, password):
            actions.append(("login", user, password))

        def send_message(self, message):
            sent.append(message)

    config = {
        "EMAIL_DELIVERY": "smtp",
        "EMAIL_FROM": "sender@example.test",
        "SMTP_HOST": "smtp.example.test",
        "SMTP_PORT": str(port),
        "SMTP_STARTTLS": starttls,
        "SMTP_USER": "user",
        "SMTP_PASSWORD": "pass",
    }
    monkeypatch.setattr(email_delivery.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", FakeSMTP)
    message = AccountEmail("register", RECIPIENT, "en", CODE)
    EmailDelivery.from_env(config).send(message)
    assert actions[0] == ("connect", "smtp.example.test", port, 10, implicit_tls)
    assert (("starttls", True) in actions) is not implicit_tls
    assert actions[-1] == ("login", "user", "pass")
    built, = sent
    assert str(built["From"]) == "sender@example.test"
    assert CODE in built.get_body(preferencelist=("plain",)).get_content()
    assert CODE not in repr(message)


def test_email_log_and_disabled_modes(caplog):
    with caplog.at_level(logging.INFO):
        message = AccountEmail("register", RECIPIENT, "en", CODE)
        EmailDelivery("disabled").send(message)
        assert not caplog.records
        EmailDelivery("log").send(message)
        EmailDelivery("log").send(AccountEmail("email_changed", RECIPIENT, "zh-CN"))
    assert CODE in caplog.text
    assert "email_changed" in caplog.text
    assert RECIPIENT not in caplog.text


def test_delivery_queue_and_shutdown_with_blocked_mail(monkeypatch, caplog):
    monkeypatch.setattr(delivery, "_QUEUE_SIZE", 1)
    monkeypatch.setattr(delivery, "_SHUTDOWN_TIMEOUT", 0)
    release = Event()
    finished = Event()

    async def exercise():
        loop = asyncio.get_running_loop()
        sending = asyncio.Event()

        def send(_self, _message):
            loop.call_soon_threadsafe(sending.set)
            release.wait(5)
            finished.set()
            raise RuntimeError(f"Private SMTP diagnostic {RECIPIENT} {CODE}")

        monkeypatch.setattr(EmailDelivery, "send", send)
        sender = Delivery(settings("log"))
        message = AccountEmail("register", RECIPIENT, "en", CODE)
        sender.enqueue_email(message)
        await sender.start()
        # FastAPI handlers submit from their own worker threads.
        producer = Thread(target=sender.enqueue_email, args=(message,))
        producer.start()
        async with asyncio.timeout(5):
            await sending.wait()
        producer.join()
        try:
            sender.enqueue_email(message)
            await sender.close()
            assert not finished.is_set()
            sender.enqueue_email(message)
            await sender.close()
        finally:
            release.set()

    asyncio.run(exercise())
    assert finished.wait(5)
    assert "exposes verification codes" in caplog.text
    assert "queue is full" in caplog.text
    assert "shutdown deadline reached" in caplog.text
    assert RECIPIENT not in caplog.text
    assert CODE not in caplog.text


def test_email_error_diagnostics_are_redacted(monkeypatch, caplog):
    def fail(_self, _message):
        raise RuntimeError(f"Mail server returned {RECIPIENT} with {CODE}")

    monkeypatch.setattr(EmailDelivery, "send", fail)

    async def exercise():
        sender = Delivery(settings("log"))
        await sender.start()
        sender.enqueue_email(AccountEmail("register", RECIPIENT, "en", CODE))
        await sender.close()

    asyncio.run(exercise())
    assert "Account email delivery failed" in caplog.text
    assert RECIPIENT not in caplog.text
    assert CODE not in caplog.text


@pytest.mark.parametrize(("first_result", "error_type"), [(500, "HTTP500"), (307, "HTTP307"), (None, "Timeout")])
def test_notification_against_loopback_server(monkeypatch, caplog, first_result, error_type):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    if first_result is None:
        monkeypatch.setattr(delivery, "_REQUEST_TIMEOUT", 0.3)
    requests = []
    delays = []

    async def exercise():
        pet_requested = asyncio.Event()
        handlers = set()

        async def serve(reader, writer):
            task = asyncio.current_task()
            handlers.add(task)
            try:
                start = (await reader.readline()).decode("ascii").strip().split()
                if not start:
                    return
                method, path, _ = start
                headers = {}
                while (line := await reader.readline()) not in (b"\r\n", b""):
                    key, value = line.decode("ascii").strip().split(":", 1)
                    headers[key.lower()] = value.strip()
                body = json.loads(await reader.readexactly(int(headers["content-length"])))
                requests.append((method, path, headers, body))
                if path.startswith("/pet"):
                    pet_requested.set()
                stock_attempts = sum(entry[1].startswith("/stock") for entry in requests)
                if path.startswith("/stock") and stock_attempts == 1:
                    if first_result is None:
                        await reader.read()
                        return
                    writer.write(f"HTTP/1.1 {first_result} Private Reason\r\n".encode())
                    writer.write(b"Location: /redirect-target\r\nSet-Cookie: private=private\r\n")
                else:
                    writer.write(b"HTTP/1.1 202 Accepted\r\n")
                writer.write(b"Content-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
                handlers.remove(task)

        async def wait_retry(seconds):
            delays.append(seconds)
            await pet_requested.wait()

        async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            sender = Delivery(settings(base_url=f"http://127.0.0.1:{port}"), wait_before_retry=wait_retry)
            await sender.start()
            sender.enqueue_notification(ACCOUNT_ID)
            await sender.close()
            if handlers:
                await asyncio.gather(*handlers)

    asyncio.run(exercise())
    assert delays == [1]
    assert [request[1] for request in requests].count("/stock/api/internal/account-changed") == 2
    assert [request[1] for request in requests].count("/pet/api/internal/account-changed") == 1
    assert len(requests) == 3
    for method, path, headers, body in requests:
        key = STOCK_KEY if path.startswith("/stock") else PET_KEY
        assert method == "POST"
        assert headers["authorization"] == f"Bearer {key}"
        assert "cookie" not in headers
        assert body == {"account_id": ACCOUNT_ID}
    assert error_type in caplog.text
    for value in (STOCK_KEY, PET_KEY, ACCOUNT_ID, "Private Reason", "redirect-target"):
        assert value not in caplog.text


def test_notification_failure_and_full_queue_are_isolated(monkeypatch, caplog):
    monkeypatch.setattr(delivery, "_QUEUE_SIZE", 1)
    attempted = []

    async def exercise():
        async def submit(request):
            attempted.append(request.url.path)
            assert request.extensions["timeout"]["connect"] == 2
            if request.url.path.startswith("/stock"):
                raise httpx.ConnectError(f"private diagnosis {STOCK_KEY}")
            return httpx.Response(202)

        async def wait_retry(seconds):
            assert seconds == 1

        sender = Delivery(
            settings(base_url="http://notify.example.test"),
            transport=httpx.MockTransport(submit),
            wait_before_retry=wait_retry,
        )
        sender.enqueue_notification(ACCOUNT_ID)
        await sender.start()
        sender.enqueue_notification(ACCOUNT_ID)
        sender.enqueue_notification(ACCOUNT_ID)
        await sender.close()
        sender.enqueue_notification(ACCOUNT_ID)

    asyncio.run(exercise())
    assert attempted.count("/stock/api/internal/account-changed") == 2
    assert attempted.count("/pet/api/internal/account-changed") == 1
    assert "QueueFull" in caplog.text
    assert "ConnectError" in caplog.text
    assert STOCK_KEY not in caplog.text


def test_shutdown_cancels_a_stuck_notification(monkeypatch, caplog):
    monkeypatch.setattr(delivery, "_SHUTDOWN_TIMEOUT", 0)

    async def exercise():
        sending = asyncio.Event()
        cancelled = asyncio.Event()

        async def blocked(_request):
            sending.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        sender = Delivery(settings(base_url="http://notify.example.test"), transport=httpx.MockTransport(blocked))
        await sender.start()
        sender.enqueue_notification(ACCOUNT_ID)
        async with asyncio.timeout(5):
            await sending.wait()
            await sender.close()
            await cancelled.wait()

    asyncio.run(exercise())
    assert "shutdown deadline reached" in caplog.text


def test_close_with_no_deliveries_enabled():
    async def exercise():
        sender = Delivery(settings())
        await sender.start()
        sender.enqueue_email(AccountEmail("register", RECIPIENT, "en", CODE))
        sender.enqueue_notification(ACCOUNT_ID)
        await sender.close()

    asyncio.run(exercise())
