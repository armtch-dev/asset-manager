#!/bin/sh
set -e

echo "Running database migrations..."
alembic upgrade head

# Rotate the boot id on every start/update so cookies signed under a previous
# boot fail signature validation (app/services/auth.py mixes this value into
# the session/preauth salts) and every user is forced back to login. All
# uvicorn workers below read this same file, so they agree without any IPC.
DATA_DIR="${DATA_DIR:-/data}"
mkdir -p "$DATA_DIR"
python -c "import secrets; print(secrets.token_hex(16))" > "$DATA_DIR/.boot_id"

# --proxy-headers honors X-Forwarded-Proto/Host from a trusted reverse proxy so
# the app sees the real (https) scheme and host — needed for the Secure cookie
# flag and correct url_for links behind TLS termination. FORWARDED_ALLOW_IPS
# lists the proxy IP(s) permitted to set those headers (uvicorn default 127.0.0.1).
exec uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers "${WEB_WORKERS:-1}" \
    --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"
