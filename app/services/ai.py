"""OpenAI-compatible LLM client (plain httpx — no SDK dependency).

The app only ever needs structured extraction ("read this text, return JSON
matching this shape"), so the client is deliberately small: one POST to
``{AI_BASE_URL}/chat/completions`` with ``response_format=json_object``,
bounded retries on 429/5xx, and strict validation of the parsed payload.
Works against OpenAI, OpenRouter, Ollama, vLLM and any other
OpenAI-compatible endpoint.

Everything is opt-in: with ``AI_ENABLED`` off (the default) every entry point
raises a 404 problem and no network call can ever happen. The API key is never
logged and never leaves this module.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import date
from decimal import Decimal, InvalidOperation

import httpx
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import ASSET_CONDITIONS
from app.errors import problem
from app.models import Category, Vendor
from app.services import lookups
from app.services.audit import build_diff, write_audit
from app.services.auth import Actor

logger = logging.getLogger(__name__)

RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 1.0
RETRYABLE_STATUSES = (429, 500, 502, 503, 504)

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

ASSET_PROPOSAL_SYSTEM = (
    "You extract IT asset records from free text (purchase confirmations, invoices, "
    "emails, notes). Reply ONLY with a JSON object that may contain these keys: "
    '"name" (a short device name), "brand", "model", "serial_number", "category" '
    '(exactly one of: Laptop, Desktop, Monitor, Dock, Mobile Phone, Accessories, '
    'IT Infrastructure), "vendor" (the seller or provider company name), "cost" '
    '(a decimal number without currency symbols), "currency" (an ISO 4217 code, '
    'e.g. USD, EUR), "purchase_date" (YYYY-MM-DD), "condition" (exactly one of: '
    "new, good, fair, poor), \"notes\". Omit any key you are not reasonably "
    "confident about. Never invent serial numbers."
)

WARRANTY_SYSTEM = (
    "You extract warranty dates from free text (vendor warranty pages, coverage "
    "emails, invoices). Reply ONLY with a JSON object that may contain these keys: "
    '"purchase_date" (YYYY-MM-DD), "warranty_expires" (YYYY-MM-DD), '
    '"coverage_status" (a short string, e.g. "Apple Limited Warranty" or '
    '"Expired"), "release_year" (a four-digit year, only if the text states a '
    'model or release year). Omit any key the text does not support. Never '
    "invent dates."
)


def is_configured() -> bool:
    settings = get_settings()
    return bool(settings.ai_enabled and settings.ai_base_url and settings.ai_model)


def _require_configured() -> None:
    if not is_configured():
        problem(
            404,
            "AI is not enabled on this instance. Set AI_ENABLED=true together with "
            "AI_BASE_URL and AI_MODEL to enable AI features.",
        )


def _client() -> httpx.Client:
    settings = get_settings()
    headers = {"Content-Type": "application/json"}
    if settings.ai_api_key:
        headers["Authorization"] = f"Bearer {settings.ai_api_key}"
    return httpx.Client(base_url=settings.ai_base_url, headers=headers,
                        timeout=settings.ai_timeout_seconds)


def _post_with_retry(client: httpx.Client, payload: dict) -> httpx.Response:
    response = client.post("/chat/completions", json=payload)
    for attempt in range(1, RETRY_ATTEMPTS):
        if response.status_code not in RETRYABLE_STATUSES:
            break
        time.sleep(RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1)))
        response = client.post("/chat/completions", json=payload)
    return response


def _strip_fences(text: str) -> str:
    """Tolerate providers that wrap the JSON in ```json fences."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    return stripped


def chat_json(system: str, user_text: str, *, max_tokens: int | None = None) -> dict:
    """One structured-output completion; returns the parsed JSON object.

    Raises problem() responses: 404 when AI is unconfigured, 422 when the input
    is oversized or the provider's reply is unparseable, 502/504 for upstream
    failures.
    """
    _require_configured()
    settings = get_settings()
    if len(user_text) > settings.ai_max_input_chars:
        problem(
            422,
            f"Input exceeds the {settings.ai_max_input_chars}-character limit for AI requests.",
        )
    payload = {
        "model": settings.ai_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_text},
        ],
        "max_tokens": max_tokens or settings.ai_max_tokens,
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    try:
        with _client() as client:
            response = _post_with_retry(client, payload)
    except httpx.TimeoutException:
        problem(504, "The AI provider did not respond in time.")
    except httpx.HTTPError as exc:
        problem(502, f"AI provider request failed: {exc}")
    if response.status_code != 200:
        problem(
            502,
            f"AI provider returned HTTP {response.status_code} for model "
            f"{settings.ai_model!r}.",
        )
    try:
        body = response.json()
        content = body["choices"][0]["message"]["content"]
        data = json.loads(_strip_fences(content))
    except (ValueError, KeyError, IndexError, TypeError):
        problem(422, "AI provider returned an unparseable response.")
    if not isinstance(data, dict):
        problem(422, "AI provider response was not a JSON object.")
    return data


def test_provider() -> tuple[bool, str]:
    """Prove the configured provider, model and key work.

    Raises a 404 problem when AI is unconfigured (consistent with every other
    AI entry point); upstream failures return ``(False, message)`` so the
    admin tab can show the reason inline instead of an error page.
    """
    _require_configured()
    start = time.monotonic()
    try:
        chat_json(
            'You are a connectivity probe. Reply with exactly {"ok": true}.',
            "ping",
            max_tokens=16,
        )
    except HTTPException as exc:
        return False, str(exc.detail)
    elapsed_ms = int((time.monotonic() - start) * 1000)
    return True, f"Model {get_settings().ai_model} responded in {elapsed_ms} ms."


def asset_import_proposal(db: Session, text: str, actor: Actor) -> tuple[dict, list[str]]:
    """Turn free text into a validated asset-field proposal (never writes).

    Returns ``(proposal, warnings)`` where the proposal uses the API/UI field
    names (``category_id``/``vendor_id`` resolved from the lookup tables by
    name; unmatched names become warnings and are never auto-created) and only
    carries values that passed validation. An ``ai_request`` audit entry records
    the generation.
    """
    settings = get_settings()
    raw = chat_json(ASSET_PROPOSAL_SYSTEM, text)
    proposal: dict = {}
    warnings: list[str] = []

    for key in ("name", "brand", "model", "serial_number", "notes"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            proposal[key] = value.strip()

    category_name = raw.get("category")
    if isinstance(category_name, str) and category_name.strip():
        category = next(
            (item for item in lookups.list_items(db, Category)
             if item.name.lower() == category_name.strip().lower()),
            None,
        )
        if category is not None:
            proposal["category_id"] = category.id
        else:
            warnings.append(f"Unknown category {category_name!r} was ignored.")

    vendor_name = raw.get("vendor")
    if isinstance(vendor_name, str) and vendor_name.strip():
        vendor = next(
            (item for item in lookups.list_items(db, Vendor)
             if item.name.lower() == vendor_name.strip().lower()),
            None,
        )
        if vendor is not None:
            proposal["vendor_id"] = vendor.id
        else:
            warnings.append(f"Unknown vendor {vendor_name!r} was ignored.")

    cost = raw.get("cost")
    if cost is not None and str(cost).strip():
        try:
            proposal["cost"] = str(Decimal(str(cost)).quantize(Decimal("0.01")))
        except (InvalidOperation, ValueError):
            warnings.append(f"Cost {cost!r} could not be parsed and was ignored.")

    currency = raw.get("currency")
    if isinstance(currency, str) and currency.strip():
        upper = currency.strip().upper()
        if _CURRENCY_RE.match(upper):
            proposal["currency"] = upper
        else:
            warnings.append(f"Currency {currency!r} was ignored (expected an ISO code).")

    purchase_date = raw.get("purchase_date")
    if isinstance(purchase_date, str) and purchase_date.strip():
        try:
            proposal["purchase_date"] = date.fromisoformat(purchase_date.strip()).isoformat()
        except ValueError:
            warnings.append(
                f"Purchase date {purchase_date!r} was ignored (expected YYYY-MM-DD)."
            )

    condition = raw.get("condition")
    if isinstance(condition, str) and condition.strip():
        if condition.strip().lower() in ASSET_CONDITIONS:
            proposal["condition"] = condition.strip().lower()
        else:
            warnings.append(f"Condition {condition!r} was ignored.")

    write_audit(
        db,
        actor,
        "ai_request",
        "ai",
        None,
        build_diff({}, {
            "kind": "asset_import_assistant",
            "model": settings.ai_model,
            "input_chars": len(text),
            "fields": sorted(proposal),
        }),
    )
    db.commit()
    return proposal, warnings


def warranty_extract(text: str) -> dict:
    """Extract purchase/warranty dates from pasted vendor text (B5.4).

    Returns a warranty-proposal-shaped dict (see
    ``app.services.warranty.warranty_proposal_from_dates``). The LLM is an
    extractor only — it never performs the serial lookup itself.
    """
    raw = chat_json(WARRANTY_SYSTEM, text)
    purchase_date = _parse_date(raw.get("purchase_date"))
    warranty_expires = _parse_date(raw.get("warranty_expires"))
    coverage_status = raw.get("coverage_status")
    if not isinstance(coverage_status, str) or not coverage_status.strip():
        coverage_status = None
    release_year = raw.get("release_year")
    if isinstance(release_year, str) and release_year.isdigit():
        release_year = int(release_year)
    elif not isinstance(release_year, int):
        release_year = None
    from app.services.warranty import warranty_proposal_from_dates

    return warranty_proposal_from_dates(
        purchase_date=purchase_date,
        warranty_expires=warranty_expires,
        coverage_status=coverage_status.strip() if coverage_status else None,
        release_year=release_year,
    )


def _parse_date(value: object) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None
