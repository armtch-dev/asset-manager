# syntax=docker/dockerfile:1

# NOTE: a node stage compiling Tailwind CSS is added in the UI phase

# --- Stage: deps — build the runtime virtualenv -------------------------------
FROM python:3.12-slim AS deps

RUN python -m venv /venv
ENV PATH="/venv/bin:$PATH"

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

# --- Final stage ---------------------------------------------------------------
FROM python:3.12-slim

ENV ENVIRONMENT=production \
    DATA_DIR=/data \
    PYTHONUNBUFFERED=1 \
    PATH="/venv/bin:$PATH"

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data \
    && chown app:app /data

COPY --from=deps /venv /venv

WORKDIR /srv/asset-manager

COPY --chown=app:app app/ ./app/
COPY --chown=app:app alembic/ ./alembic/
COPY --chown=app:app alembic.ini VERSION ./
# templates/ and static/ are placeholders until the UI phase (see .gitkeep files)
COPY --chown=app:app templates/ ./templates/
COPY --chown=app:app static/ ./static/
COPY --chown=app:app docker/entrypoint.sh /entrypoint.sh

USER app

VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/v1/healthz', timeout=4)"]

ENTRYPOINT ["/entrypoint.sh"]
