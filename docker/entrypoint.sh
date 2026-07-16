#!/bin/sh
set -e

echo "Running database migrations..."
alembic upgrade head

exec uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers "${WEB_WORKERS:-1}"
