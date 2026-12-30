#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
if [[ -e .env || -L .env ]]; then
    echo ".env already exists. Refusing to replace it." >&2
    exit 1
fi

usage() {
    echo "Usage: scripts/init_env.sh --profile {caddy|tunnel|none} [--domain HOSTNAME]" >&2
    exit 2
}

profile=
domain=
while [[ $# -gt 0 ]]; do
    [[ $# -ge 2 ]] || usage
    case "$1" in
        --profile) profile="$2" ;;
        --domain) domain="$2" ;;
        *) usage ;;
    esac
    shift 2
done

case "$profile" in
    caddy) proxy_header=X-Real-IP ;;
    tunnel) proxy_header=CF-Connecting-IP ;;
    none)
        profile=
        proxy_header=
        ;;
    *) usage ;;
esac
if [[ -n "$profile" && -z "$domain" ]]; then
    echo "--domain is required for caddy and tunnel." >&2
    exit 2
fi
if [[ -n "$domain" && ! "$domain" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$ ]]; then
    echo "--domain must be a hostname without a scheme, port or path." >&2
    exit 2
fi

temporary=$(mktemp .env.XXXXXXXX)
trap 'rm -f -- "$temporary"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

mysql_password=$(openssl rand -hex 32)
mysql_root_password=$(openssl rand -hex 32)
auth_secret=$(openssl rand -hex 32)
service_id=$(python3 -c 'from uuid import uuid4
print(uuid4())')
{
    printf '%s\n' \
        "COMPOSE_PROFILES=$profile" "PUBLIC_HOSTNAME=$domain" "TUNNEL_TOKEN=" \
        "MYSQL_PASSWORD=$mysql_password" "MYSQL_ROOT_PASSWORD=$mysql_root_password" \
        "SERVICE_ID=$service_id" "AUTH_SECRET=$auth_secret" "AUTH_CLIENT_ITERATIONS=600000" \
        "PET_MANAGER_SERVICE_KEYS=" "PET_MANAGER_NOTIFY_URL=" "PET_MANAGER_NOTIFY_KEY=" \
        "STOCK_MANAGER_SERVICE_KEYS=" "STOCK_MANAGER_NOTIFY_URL=" "STOCK_MANAGER_NOTIFY_KEY=" \
        "EMAIL_DELIVERY=disabled" "EMAIL_FROM=" "SMTP_HOST=" "SMTP_PORT=587" \
        "SMTP_USER=" "SMTP_PASSWORD=" "SMTP_STARTTLS=true" \
        "TRUSTED_PROXY_IP_HEADER=$proxy_header"
} > "$temporary"
# Linking publishes the complete file atomically and refuses a concurrent writer.
python3 - "$temporary" <<'PY'
import os
import sys

try:
    os.link(sys.argv[1], ".env")
except FileExistsError:
    print(".env already exists. Refusing to replace it.", file=sys.stderr)
    sys.exit(1)
PY

echo "Created .env with mode 600. Configure at least one app before starting."
echo "Pet Manager: PET_MANAGER_SERVICE_KEYS, PET_MANAGER_NOTIFY_URL, PET_MANAGER_NOTIFY_KEY"
echo "Stock Manager: STOCK_MANAGER_SERVICE_KEYS, STOCK_MANAGER_NOTIFY_URL, STOCK_MANAGER_NOTIFY_KEY"
if [[ "$profile" == tunnel ]]; then
    echo "Tunnel: TUNNEL_TOKEN"
fi
echo "Optional SMTP: EMAIL_DELIVERY, EMAIL_FROM, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_STARTTLS"
