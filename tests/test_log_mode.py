"""Verify development email logs with Uvicorn's actual logging configuration."""

import logging
import re
import socket
import subprocess
import sys
from threading import Event, Thread

import httpx

from account_service.api.main import configure_logging
from conftest import ENV


def test_uvicorn_logs_verification_code_once_without_recipient(migrated_database):
    env = ENV | {
        "DATABASE_URL": migrated_database.url.render_as_string(hide_password=False),
        "EMAIL_DELIVERY": "log",
        "PYTHON_DOTENV_DISABLED": "1",
    }
    address = "log-mode-recipient@example.test"
    ready = Event()
    lines = []

    def read_output(stream):
        for line in stream:
            lines.append(line)
            if "Uvicorn running" in line:
                ready.set()
        ready.set()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "account_service.api.main:create_app",
                "--factory", "--fd", str(listener.fileno()),
            ],
            env=env,
            pass_fds=(listener.fileno(),),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as process:
            reader = Thread(target=read_output, args=(process.stdout,), daemon=True)
            reader.start()
            try:
                assert ready.wait(10), "".join(lines)
                assert any("Uvicorn running" in line for line in lines), "".join(lines)
                response = httpx.post(
                    f"http://127.0.0.1:{port}/v1/email-codes",
                    json={"email": address, "purpose": "register", "locale": "en"},
                    timeout=5,
                    trust_env=False,
                )
                assert response.status_code == 202
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                reader.join(timeout=5)

    output = "".join(lines)
    assert len(re.findall(r"Development email verification code: [0-9]{6}\b", output)) == 1, output
    assert address not in output



def test_configure_logging_is_scoped_and_idempotent(capsys):
    app_logger = logging.getLogger("account_service")
    root = logging.getLogger()
    third_party = logging.getLogger("httpx")
    root_config = (root.level, list(root.handlers))
    httpx_config = (third_party.level, list(third_party.handlers))
    original = (app_logger.level, app_logger.handlers, app_logger.propagate)
    try:
        app_logger.handlers = []
        configure_logging()
        configure_logging()
        assert len(app_logger.handlers) == 1
        assert (root.level, root.handlers) == root_config
        assert (third_party.level, third_party.handlers) == httpx_config
        logging.getLogger("account_service.api.email_delivery").info("Application INFO test")
        assert capsys.readouterr().err.count("Application INFO test") == 1
    finally:
        level, app_logger.handlers, app_logger.propagate = original
        app_logger.setLevel(level)
