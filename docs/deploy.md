# Deploy Account Service

[简体中文](deploy.zh-CN.md) · [Development](development.md)

## Choose the entry point

Install Docker Engine with the Compose v2 plugin or a later Compose release on the
deployment host. Install Git, Python 3, OpenSSL, and curl. Enable Docker on boot and
give the deployment operator access to its local socket. Check available memory
with `free -m` on Ubuntu. Bring the reviewed source revision to the host and run
the commands from its repository root.

Each application has its own Compose project, data volumes and networks. It can
run on the same host as the others or on its own host. Account Service sends change
notifications over the apps' public HTTPS addresses. Deploy Account Service first.
The other apps can still be offline when it starts.

### Caddy on a dedicated host

1. Point the DNS address record for `accounts.example.com` at the host. Add an
   IPv6 record only if the host accepts IPv6 traffic. Allow inbound TCP 80 and 443
   and allow outbound traffic for certificate issuance and application requests.
2. Run `scripts/init_env.sh --profile caddy --domain accounts.example.com`.
3. Configure at least one app below, then start the project. Caddy obtains and
   renews the public certificate and exposes only `/health`, `/v1/*` and
   `/internal/v1/*`. The Caddy request limit is 128 KB. Account Service also
   enforces its existing 64 KiB limit for POST requests.

### Cloudflare Tunnel on a shared host

1. Set up the zone in Cloudflare and create a dedicated remotely managed tunnel
   for Account Service. Add a public hostname route for `accounts.example.com`
   with the HTTP origin `http://api:8002`. The route should allow Account
   Service clients and the apps' authenticated server requests.
2. Run `scripts/init_env.sh --profile tunnel --domain accounts.example.com`.
   Save the tunnel token in the `TUNNEL_TOKEN` field of the private `.env` using
   your password manager. Pass the token as an environment value only. This
   profile publishes zero host ports and needs outbound connectivity to Cloudflare.
3. Configure at least one app below, then start the project. The tunnel forwards
   paths without the Caddy filter. Account Service enforces its existing
   authentication rules and Compose disables the API documentation endpoints.

Set `COMPOSE_PROFILES=` for a deployment with no public entry point. When
switching, stop and remove the old entry container first using its profile with
`docker compose -f docker-compose.prod.yml --profile caddy rm -sf caddy` or the
corresponding `--profile tunnel rm -sf tunnel` command. Edit `.env` to set
`COMPOSE_PROFILES` and `TRUSTED_PROXY_IP_HEADER` together. Use `X-Real-IP` for
Caddy, `CF-Connecting-IP` for Tunnel, and a blank header setting without an
entry point. Caddy overwrites the incoming `X-Real-IP` with the peer address.
Reapply Compose to recreate the affected containers.

## Pair the services

The following values must match. Use a distinct caller key and notification key
for each app. An account-side `*_SERVICE_KEYS` value can contain two keys
during rotation. Each caller selects one active key. App-side
`ACCOUNT_NOTIFY_KEYS` values can contain two keys during notification rotation.

| Source setting | Destination setting | Value |
| --- | --- | --- |
| Account Service public HTTPS address | Pet Manager and Stock Manager `ACCOUNT_SERVICE_URL` | `https://accounts.example.com` |
| Account Service `SERVICE_ID` | Both apps' `ACCOUNT_SERVICE_ID` | The installed account service UUID |
| Account Service `PET_MANAGER_SERVICE_KEYS` | Pet Manager `ACCOUNT_SERVICE_KEY` | Pet Manager's caller key |
| Account Service `PET_MANAGER_NOTIFY_KEY` | Pet Manager `ACCOUNT_NOTIFY_KEYS` | Pet Manager's incoming notification key |
| Pet Manager public HTTPS address | Account Service `PET_MANAGER_NOTIFY_URL` | `https://pets.example.com` |
| Account Service `STOCK_MANAGER_SERVICE_KEYS` | Stock Manager `ACCOUNT_SERVICE_KEY` | Stock Manager's caller key |
| Account Service `STOCK_MANAGER_NOTIFY_KEY` | Stock Manager `ACCOUNT_NOTIFY_KEYS` | Stock Manager's incoming notification key |
| Stock Manager public HTTPS address | Account Service `STOCK_MANAGER_NOTIFY_URL` | `https://stock.example.com` |
| Stock Manager `PET_MANAGER_SERVICE_KEYS` | Pet Manager `STOCK_MANAGER_SERVICE_KEY` | Dedicated household import caller key |
| Stock Manager public HTTPS address | Pet Manager `STOCK_MANAGER_URL` | `https://stock.example.com` |

For an installation with only Pet Manager, configure its Account Service rows
and leave the three `STOCK_MANAGER_*` settings in the Account Service `.env`
blank. Leave `STOCK_MANAGER_URL` and `STOCK_MANAGER_SERVICE_KEY` blank on Pet
Manager. Pet Manager supports its own households with this setup. Import from
Stock Manager becomes available after both household import settings are filled.

### Generate and copy values without printing them

The following example prepares the Pet Manager handoff from the Account Service
root. Substitute `STOCK_MANAGER` and `https://stock.example.com` for the Stock
Manager handoff. The procedure is for first setup and refuses to replace existing
pairing values. Keep the handoff file private.

```sh
handoff_dir=$(mktemp -d)
python3 - "$handoff_dir/account-pairing.env" PET_MANAGER https://pets.example.com <<'PY'
from pathlib import Path
import os
import subprocess
import sys

handoff, app, notify_url = sys.argv[1:]
root_env = Path(".env")
os.umask(0o077)
values = dict(line.split("=", 1) for line in root_env.read_text().splitlines() if "=" in line)
caller_name = app + "_SERVICE_KEYS"
notify_name = app + "_NOTIFY_KEY"
notify_url_name = app + "_NOTIFY_URL"
if any(values[name] for name in (caller_name, notify_name, notify_url_name)):
    raise SystemExit("Pairing is already configured for this app.")
caller, notify = [
    subprocess.check_output(["openssl", "rand", "-hex", "32"], text=True).strip()
    for _ in range(2)
]
values.update({caller_name: caller, notify_name: notify, notify_url_name: notify_url})
handoff_values = {
    "ACCOUNT_SERVICE_URL": "https://" + values["PUBLIC_HOSTNAME"],
    "ACCOUNT_SERVICE_ID": values["SERVICE_ID"],
    "ACCOUNT_SERVICE_KEY": caller,
    "ACCOUNT_NOTIFY_KEYS": notify,
}
with Path(handoff).open("x") as file:
    file.writelines(f"{name}={value}\n" for name, value in handoff_values.items())
root_env.write_text("".join(f"{name}={value}\n" for name, value in values.items()))
PY
```

On the same server, set `handoff="$handoff_dir/account-pairing.env"` and pass
that path to the import command below.
On different servers, copy it over administrative SSH with
`scp -p "$handoff_dir/account-pairing.env" deploy@pets.example.com:./account-pairing.env`
or to the app server's actual administrative hostname. Run the import from the
app's repository root after Account Service is running and after initializing
the app's environment. Set `handoff` to the received file path.

```sh
python3 - "$handoff" <<'PY'
from pathlib import Path
import sys

target = Path(".env")
source = Path(sys.argv[1])
updates = dict(line.split("=", 1) for line in source.read_text().splitlines())
names = {"ACCOUNT_SERVICE_URL", "ACCOUNT_SERVICE_ID", "ACCOUNT_SERVICE_KEY", "ACCOUNT_NOTIFY_KEYS"}
if updates.keys() != names:
    raise SystemExit("Incomplete or unexpected pairing fields.")
lines = target.read_text().splitlines()
existing_names = {line.partition("=")[0] for line in lines}
if not names <= existing_names:
    raise SystemExit("Initialize the app environment first.")
if any(value for name, _, value in map(lambda line: line.partition("="), lines) if name in names):
    raise SystemExit("Pairing is already present on the app.")
for index, line in enumerate(lines):
    name = line.partition("=")[0]
    if name in names:
        lines[index] = f"{name}={updates[name]}"
target.chmod(0o600)
target.write_text("\n".join(lines) + "\n")
PY
rm -f -- "$handoff"
```

Remove any source copy once the handoff is confirmed. For household import, pass
only the dedicated Stock Manager import key to Pet Manager using a shared password
manager entry or the same private file transfer procedure. Use the variable
mapping above. Keep database passwords, application secrets and tunnel tokens on
their own hosts and in the password manager.

## Start and verify

```sh
docker compose -f docker-compose.prod.yml config --quiet
docker compose -f docker-compose.prod.yml build api
docker compose -f docker-compose.prod.yml up -d --wait mysql
docker compose -f docker-compose.prod.yml run --rm --no-deps api alembic upgrade head
docker compose -f docker-compose.prod.yml up -d --wait
curl --fail --silent --show-error https://accounts.example.com/health
curl --fail --silent --show-error https://accounts.example.com/v1/config
```

`config --quiet` validates the model without printing the resolved environment.
A failed entry point can be diagnosed with
`docker compose -f docker-compose.prod.yml ps` and the selected service's
`docker compose -f docker-compose.prod.yml logs caddy` or `logs tunnel`.
Missing Caddy hostnames and missing Tunnel tokens cause the relevant entry
container to fail startup. The API Docker health check uses its own `/health`.

### Email delivery

Use an SMTP transport of your choice. Set `EMAIL_DELIVERY=smtp`, the sender
`EMAIL_FROM`, `SMTP_HOST` and the transport's `SMTP_PORT`. Supply both
`SMTP_USER` and `SMTP_PASSWORD` when authentication is required. Use
`SMTP_STARTTLS=true` for STARTTLS or use port 465 with
`SMTP_STARTTLS=false` for implicit TLS. Configure SPF, DKIM and DMARC for the
sender domain using your SMTP transport's setup instructions. After restarting
the API with the new configuration, request a registration code from an app
using a test inbox. Check delivery, spam filtering and the SPF, DKIM and DMARC
results in the received message headers. Verify that the code completes sign-up.

With `EMAIL_DELIVERY=disabled`, registration proceeds without mailbox
verification. Email codes, self-service password recovery, email address
changes and email alerts are unavailable. Use the local admin command for
password recovery. See [Development](development.md) for its arguments. Run it
in a one-off API container with `docker compose -f docker-compose.prod.yml run
--rm --no-deps api python -m account_service.admin reset-password --email
user@accounts.example.com`.

## Backup, restore and upgrade

- Run `scripts/backup_prod.sh` from a local scheduler as the deployment user.
  The script publishes a verified directory under `~/account-service-backups`
  and retains 14 completed backups. Set `PROD_BACKUP_DIR` to an absolute path
  to change the destination for backups during backup, restore and upgrade.
  Copy an entire completed directory to the
  other computer over an encrypted connection, such as
  `scp -pr "$backup_dir" deploy@backup.example.com:./account-backups/`. The
  manifest and SQL gzip file must stay together. Restrict access to database
  dumps and store the production `.env` separately in your password manager.
- Preserve the existing `SERVICE_ID` so app accounts still refer to the same
  identity provider after recovery. Keep `AUTH_SECRET` to preserve email code
  verification and the service's synthetic prelogin salts. Existing account
  password verification uses stored salts and password-derived hashes. It can
  still work with a replacement `AUTH_SECRET`. A restore's required
  `after-restore` step discards outstanding codes and grants and advances
  session versions.
- For a new host, restore the saved `.env` with mode 600, including the
  original `SERVICE_ID`, and bring up MySQL with
  `docker compose -f docker-compose.prod.yml up -d --wait mysql`. Load or build
  the API image from the source revision that matches the backup's Alembic
  revision and tag it `account-service-prod:current`. Keep the API stopped
  until restore and `after-restore` have completed. If the host's public
  address changes, update the apps' `ACCOUNT_SERVICE_URL` before resuming traffic.
- Run `scripts/restore_prod.sh "$backup_dir"` to check and stage a backup. The
  script shows its time and prompts for the database name before stopping the
  API and taking a protective backup. Review the `after-restore` preview and
  confirm its application. Supply `--deleted-ids "$deleted_ids_file"` if you
  need to preserve account deletions that happened after the snapshot. Use
  one account UUID per line and protect this file. Restore leaves the API
  stopped. Start it with `docker compose -f docker-compose.prod.yml up -d --wait
  --no-build api` only after `after-restore` has succeeded.
- If you decline or interrupt `after-restore`, keep the API stopped. Run
  `docker compose -f docker-compose.prod.yml run --rm --no-deps api python -m
  account_service.admin after-restore` for another preview and append `--apply`
  after review. For a deleted-ID list add
  `-v "$deleted_ids_file:/run/deleted-ids:ro"` before the service name and
  `--deleted-ids /run/deleted-ids` after `after-restore` in both commands.
- Bring the reviewed new source revision to the host and run
  `scripts/upgrade_prod.sh --dry-run` to review its sequence. Then run
  `scripts/upgrade_prod.sh`. It saves the old image as
  `account-service-prod:previous`, builds the new one, backs up the database,
  stops the API, runs migrations then starts it and waits for health.
- If upgrade fails after stopping the API, capture the pre-upgrade backup path
  shown by the script. Restore the prior image tag with
  `docker image tag account-service-prod:previous account-service-prod:current`.
  Restore the pre-upgrade database using that image's revision, complete
  `after-restore`, then start the API with `--no-build`. Run no new build until
  the desired source revision has been checked out again. The pre-upgrade backup
  represents its snapshot time, so later writes are absent after a rollback.
  Coordinate a write-free maintenance window if you need to retain every write.

## External monitoring and deployment checks

Monitor from outside the host. Check HTTPS `/health` for Account Service and
Pet Manager and `/api/health` for Stock Manager. Check each installed app's
`/api/health/account-sync` separately for connectivity to Account Service. Use
the Docker health check for local process readiness and keep the external sync
checks independent of Docker restarts.

Local Docker testing used Caddy with a test certificate. The Tunnel profile was
checked with Compose, and the missing-token guard was checked locally. Building
the pinned cloudflared image and connecting it to Cloudflare were unverified.
Public Caddy certificate issuance, public DNS and SMTP mailbox delivery require
deployment infrastructure and remain unverified. The hosted CI workflow was not
run during the local deployment checks.
