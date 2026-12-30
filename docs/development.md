# Local development

English · [简体中文](development.zh-CN.md) · [Production deployment](deploy.md)

## Start from an empty database

From the repository root, create a Python 3.11 virtual environment. Install the locked runtime and test dependencies.

```sh
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -r tests/requirements.lock -c requirements.lock
python -m pip check
```

Set up disposable SQLite credentials for your current shell. Keep `SERVICE_ID` and `AUTH_SECRET` stable when you reuse the database. An app backend must use the corresponding service key.

```sh
export DATABASE_URL=sqlite:///account_service.db
export SERVICE_ID="$(python -c 'from uuid import uuid4; print(uuid4())')"
export AUTH_SECRET="$(python -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
export STOCK_MANAGER_SERVICE_KEYS="$(python -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
export EMAIL_DELIVERY=disabled
python -m alembic upgrade head
python -m uvicorn account_service.api.main:create_app --factory --host 127.0.0.1 --port 8002 --workers 1
```

From a second terminal, check the API and database.

```sh
curl --fail --silent --show-error http://localhost:8002/health
```

## Configuration

The API reads settings from the environment and falls back to the repository root's `.env`. Use [.env.example](../.env.example) for the complete list.

- Set `DATABASE_URL` explicitly. For a local MySQL 8.4 development instance, use a `mysql+pymysql` URL and port 3309. Connections use UTC and `READ COMMITTED`. SQLite enforces foreign keys.
- Set a UUID for `SERVICE_ID` and at least 32 UTF-8 bytes for `AUTH_SECRET`. `AUTH_CLIENT_ITERATIONS` defaults to 600000. Set it before registering the first account. If you raise it later, existing accounts keep their original iteration count, and the count returned by the prelogin endpoint can reveal which email addresses are registered.
- Enable at least one app with its `*_SERVICE_KEYS`. For each app that receives account change notifications, set both its `*_NOTIFY_URL` base address and its `*_NOTIFY_KEY`. All authentication, service and notification keys must be distinct.
- Set `EMAIL_DELIVERY` to `smtp`, `log`, or `disabled`. Supply the sender and SMTP settings for `smtp`. Keep STARTTLS enabled for authenticated SMTP unless you are using implicit TLS on port 465. Use `log` only for local development because it writes verification codes. With `disabled`, accounts register without email verification and password recovery uses the admin command.
- Set `TRUSTED_PROXY_IP_HEADER` only if the trusted proxy overwrites that header. Set `API_DOCS_ENABLED=true` to enable the documentation page.
- Keep one API worker because rate limits are in memory. Apply Alembic migrations before starting the API. The Docker image also serves on port 8002.

## Run tests

```sh
python -m ruff check .
python -m pytest -q --cov --cov-report=term-missing
python -m openapi_spec_validator docs/api/account-service.yaml docs/api/app-integration.yaml
```

Tests default to SQLite. For MySQL, start a disposable MySQL 8.4 instance on a random local port outside 3307–3309. Set `TEST_DATABASE_URL` to its connection URL, using a database name ending in `_test`. The suite creates and drops its tables, and refuses a database containing account service data.

```sh
python -m pytest -q
```

## Add a migration

Change the models, apply the current head to a disposable database, generate a revision, and review the generated operations. Test the upgrade, downgrade, and upgrade again from the repository root.

```sh
python -m alembic upgrade head
python -m alembic revision --autogenerate -m "Describe schema change"
python -m alembic upgrade head
python -m alembic check
python -m alembic downgrade -1
python -m alembic upgrade head
```

## Update the lock files

After editing `pyproject.toml`, regenerate both locks with `uv` and reinstall as shown above.

```sh
uv pip compile pyproject.toml --universal --python-version 3.11 --no-annotate --no-header -o requirements.lock
uv pip compile pyproject.toml --extra dev --universal --python-version 3.11 --no-annotate --no-header -c requirements.lock -o tests/requirements.lock
```

## Admin commands

Use the same `DATABASE_URL` as the account service. Run administration against a current schema. The password prompt requires a terminal and hides both entries. App backends pick up an administrator's password reset on their next status poll.

```sh
python -m account_service.admin reset-password --email user@example.test
```

After restoring a backup and before starting the API, run the dry run first, then apply the update. If applicable, add `--deleted-ids deleted-ids.txt` to both commands. The file takes one UUID per line for accounts known to have been deleted.

```sh
python -m account_service.admin after-restore
python -m account_service.admin after-restore --apply
```

## Rotate service keys

1. Set the app's `*_SERVICE_KEYS` to the current and replacement keys separated by a comma. Restart the account service.
2. Switch the app backend to the replacement key and confirm authenticated calls succeed.
3. Remove the old key from the account service and restart it.
