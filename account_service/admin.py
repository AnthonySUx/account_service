"""Commands for local account administration."""

import argparse
import getpass
import secrets
import sys
import warnings
from pathlib import Path
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import func, select, update

from account_service.api import account_services as service
from account_service.api.auth_kdf import SALT_BYTES, derive_client_keys, encode_base64url
from account_service.api.db import (
    database_engine, load_local_env, lock_rows, matching_ids, require_database_url, transaction,
)
from account_service.api.main import utcnow
from account_service.api.models import Account, EmailCode, Grant
from account_service.api.schema_version import check_schema_current
from account_service.api.schemas import Email


def reset_password(engine, email):
    email = TypeAdapter(Email).validate_python(email)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("New password: ")
        repeat = getpass.getpass("Repeat new password: ")
    if password != repeat or len(password) < 8:
        raise ValueError("The two passwords must match and contain at least 8 characters.")
    with transaction(engine, write=True) as db:
        account = service.lock_email_account(db, email)
        if account is None:
            raise ValueError("No active account was found.")
        salt = secrets.token_bytes(SALT_BYTES)
        key, _ = derive_client_keys(password, salt, account.client_iterations)
        account.client_salt = encode_base64url(salt)
        account.auth_hash = service.hash_key(key)
        now = utcnow()
        service.bump_session(db, account, now)
        service.record_event(db, account, "admin_password_reset", now)
    print("Password reset.")


def _read_deleted_ids(path):
    if path is None:
        return []
    with path.open(encoding="utf-8") as file:
        return sorted({str(UUID(line.strip())) for line in file})


def after_restore(engine, ids, apply):
    with transaction(engine, write=apply) as db:
        accounts = db.scalar(select(func.count()).select_from(Account))
        email_codes = db.scalar(select(func.count()).select_from(EmailCode).where(EmailCode.used_at.is_(None)))
        grants = db.scalar(select(func.count()).select_from(Grant).where(Grant.redeemed_at.is_(None)))
        selected = []
        for account_id in ids:
            account = service.lock_account(db, Account.id == account_id) if apply else db.get(Account, account_id)
            selected.append((account_id, account))
        missing = sum(account is None for _, account in selected)
        deleting = sum(account is not None and account.state == "active" for _, account in selected)
        if apply:
            db.execute(update(Account).values(session_version=Account.session_version + 1000))
            for model, consumed_at in ((EmailCode, EmailCode.used_at), (Grant, Grant.redeemed_at)):
                ids = matching_ids(db, model, consumed_at.is_(None))
                for row in lock_rows(db, model, ids):
                    if getattr(row, consumed_at.key) is None:
                        db.delete(row)
            db.flush()
            now = utcnow()
            for account_id, account in selected:
                if account is None:
                    db.add(Account(
                        id=account_id, state="deleted", session_version=1, created_at=now, deleted_at=now,
                    ))
                elif account.state == "active":
                    service.delete_account(db, account, now)
    mode = "Applied" if apply else "Dry run"
    print(f"{mode} | account versions {accounts} | unused email codes {email_codes} | "
          f"unused grants {grants} | accounts to erase {deleting} | new deleted records {missing}")


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "Invalid arguments. Run with --help for usage.\n")


def main(argv=None):
    parser = _ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    reset = commands.add_parser("reset-password")
    reset.add_argument("--email", required=True)
    restore = commands.add_parser("after-restore")
    restore.add_argument("--deleted-ids", type=Path)
    restore.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "after-restore":
        try:
            ids = _read_deleted_ids(args.deleted_ids)
        except (ValueError, OSError):
            print("The deleted IDs file must contain one UUID per line.", file=sys.stderr)
            return 1
    try:
        load_local_env()
        engine = database_engine(require_database_url())
        try:
            check_schema_current(engine)
            if args.command == "reset-password":
                reset_password(engine, args.email)
            else:
                after_restore(engine, ids, args.apply)
        finally:
            engine.dispose()
    except (Exception, KeyboardInterrupt):
        print("Account administration command failed. Check the database, arguments and password requirements.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
