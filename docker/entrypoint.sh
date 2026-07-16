#!/bin/sh
set -e

echo "Running database migrations..."
alembic upgrade head

# --proxy-headers honors X-Forwarded-Proto/Host from a trusted reverse proxy so
# the app sees the real (https) scheme and host — needed for the Secure cookie
# flag and correct url_for links behind TLS termination. FORWARDED_ALLOW_IPS
# lists the proxy IP(s) permitted to set those headers (uvicorn default 127.0.0.1).
exec uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers "${WEB_WORKERS:-1}" \
    --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"
