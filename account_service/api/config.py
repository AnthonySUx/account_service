"""Validate deployment configuration without including values in errors."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from account_service.api.email_delivery import EmailDelivery

CLIENT_IDS = ("stock_manager", "pet_manager")
MIN_CLIENT_ITERATIONS = 600_000
MAX_CLIENT_ITERATIONS = 2**31 - 1
_HEADER_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+")


def _database_url(env: Mapping[str, str]) -> str:
    value = env.get("DATABASE_URL", "").strip()
    if not value:
        raise RuntimeError("DATABASE_URL is required")
    try:
        url = make_url(value)
        if url.drivername in ("sqlite", "sqlite+pysqlite"):
            return value
        if url.drivername == "mysql+pymysql" and url.database:
            return value
    except (ArgumentError, ValueError):
        pass
    raise RuntimeError("DATABASE_URL must select a SQLite or MySQL (PyMySQL) database")


def _required_secret(value: str, name: str, *, header: bool = False) -> bytes:
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise RuntimeError(f"{name} must be valid UTF-8") from None
    if len(encoded) < 32:
        raise RuntimeError(f"{name} must contain at least 32 bytes per key")
    if header and any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise RuntimeError(f"{name} must be valid in a Bearer header")
    return encoded


def _notify_base(value: str, name: str) -> str:
    try:
        url = urlsplit(value)
        if (
            url.scheme in ("http", "https")
            and url.hostname
            and url.username is None
            and "?" not in value
            and "#" not in value
            and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
            and (url.port is None or url.port > 0)
        ):
            return str(httpx.URL(value)).rstrip("/")
    except (ValueError, httpx.InvalidURL):
        pass
    raise RuntimeError(f"{name} must be an absolute HTTP(S) URL without credentials, a query or a fragment")


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str = field(repr=False)
    service_id: str
    auth_secret: bytes = field(repr=False)
    client_iterations: int
    service_keys: Mapping[str, tuple[bytes, ...]] = field(repr=False)
    notifications: Mapping[str, tuple[str, str]] = field(repr=False)
    email_delivery: EmailDelivery
    trusted_proxy_ip_header: str | None
    docs_enabled: bool

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        database_url = _database_url(env)
        try:
            service_id = str(UUID(env.get("SERVICE_ID", "").strip()))
        except ValueError:
            raise RuntimeError("SERVICE_ID must be a UUID") from None

        auth_secret = _required_secret(env.get("AUTH_SECRET", "").strip(), "AUTH_SECRET")
        try:
            iterations = int(env.get("AUTH_CLIENT_ITERATIONS", str(MIN_CLIENT_ITERATIONS)))
            if not MIN_CLIENT_ITERATIONS <= iterations <= MAX_CLIENT_ITERATIONS:
                raise ValueError
        except ValueError:
            raise RuntimeError("AUTH_CLIENT_ITERATIONS must be an integer from 600000 to 2147483647") from None

        service_keys = {}
        notifications = {}
        all_keys = [auth_secret]
        for client_id in CLIENT_IDS:
            prefix = client_id.upper()
            key_name = f"{prefix}_SERVICE_KEYS"
            keys = env.get(key_name, "").strip()
            if keys:
                parts = keys.split(",")
                if len(parts) > 2:
                    raise RuntimeError(f"{key_name} must contain one or two keys")
                encoded = tuple(_required_secret(part.strip(), key_name, header=True) for part in parts)
                service_keys[client_id] = encoded
                all_keys.extend(encoded)

            url_name, key_name = f"{prefix}_NOTIFY_URL", f"{prefix}_NOTIFY_KEY"
            url = env.get(url_name, "").strip()
            key = env.get(key_name, "").strip()
            if bool(url) != bool(key):
                raise RuntimeError(f"{url_name} and {key_name} must be set together")
            if url:
                notifications[client_id] = (_notify_base(url, url_name), key)
                all_keys.append(_required_secret(key, key_name, header=True))

        if not service_keys:
            raise RuntimeError("Configure at least one app's service keys")
        if len(set(all_keys)) != len(all_keys):
            raise RuntimeError("Authentication secrets, service keys and notification keys must be distinct")

        proxy_header = env.get("TRUSTED_PROXY_IP_HEADER", "").strip()
        if proxy_header and not _HEADER_TOKEN.fullmatch(proxy_header):
            raise RuntimeError("TRUSTED_PROXY_IP_HEADER must be a valid HTTP header name")
        docs_enabled = env.get("API_DOCS_ENABLED", "false").strip().lower()
        if docs_enabled not in ("true", "false"):
            raise RuntimeError("API_DOCS_ENABLED must be true or false")
        return cls(
            database_url, service_id, auth_secret, iterations, MappingProxyType(service_keys),
            MappingProxyType(notifications), EmailDelivery.from_env(env), proxy_header or None,
            docs_enabled == "true",
        )
