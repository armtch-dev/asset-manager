"""Read-only JumpCloud v2 Assets wire contract. The caller owns the HTTP client."""

import json
from datetime import date, datetime
from typing import Annotated, Literal, NotRequired, TypedDict

import httpx
from pydantic import AfterValidator, Field, FiniteFloat, TypeAdapter, ValidationError

from app.integrations.base import get_with_retry
from app.integrations.jumpcloud import PAGE_SIZE, JumpCloudConnector, _core_page

_ROOT = "/api/v2/assets"
_Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]
_Label = Annotated[str, Field(pattern=r"\S")]
_ID = TypeAdapter(_Id)


class _Config(TypedDict):
    id: _Id
    label: _Label
    scope: Literal["Common", "Device", "Accessory", "Location"]
    default: bool
    mandatory: bool


class _Option(TypedDict):
    id: _Id
    value: str
    editable: bool


class _FieldValue(TypedDict):
    editable: bool
    value: object  # Configuration-dependent, including explicit null.


class _Asset(TypedDict):
    id: _Id
    jcSystemId: NotRequired[_Id]
    fields: dict[_Label, _FieldValue]


class _Reference(TypedDict):
    id: _Id
    name: str
    type: NotRequired[Literal["user", "user_group", "location", "select", "device_group"]]


class _Price(TypedDict):
    amount: FiniteFloat
    currency: _Label


def _timestamp(value: str) -> str:
    if datetime.fromisoformat(value).tzinfo is None:
        raise ValueError("Expected timestamp with offset")
    return value


def _calendar_date(value: str) -> str:
    # The summary schema says date, but JumpCloud's examples also use timestamps.
    if len(value) == 10:
        date.fromisoformat(value)
    else:
        _timestamp(value)
    return value


class _Summary(TypedDict):
    id: _Id
    connectedAccessoryCount: Annotated[int, Field(ge=0)]
    assetStatus: NotRequired[_Reference]
    ownershipType: NotRequired[_Reference]
    purchaseCost: NotRequired[_Price]
    warrantyExpiredDate: NotRequired[Annotated[str, AfterValidator(_calendar_date)]]
    deployedDate: NotRequired[Annotated[str, AfterValidator(_calendar_date)]]


class _Actor(TypedDict):
    id: NotRequired[_Id]
    name: str
    type: Literal[
        "ACTOR_TYPE_USER", "ACTOR_TYPE_SYSTEM", "ACTOR_TYPE_SERVICE_ACCOUNT", "ACTOR_TYPE_SYSTEM_USER"
    ]


class _Change(TypedDict):
    label: _Label
    oldValue: NotRequired[dict]
    newValue: NotRequired[dict]


class _Event(TypedDict):
    eventType: Literal[
        "ASSET_HISTORY_EVENT_TYPE_CREATE", "ASSET_HISTORY_EVENT_TYPE_DELETE",
        "ASSET_HISTORY_EVENT_TYPE_UPDATE_FIELDS", "ASSET_HISTORY_EVENT_TYPE_UPDATE_STATUS",
        "ASSET_HISTORY_EVENT_TYPE_UPDATE_LOCATION", "ASSET_HISTORY_EVENT_TYPE_UPDATE_OWNER",
        "ASSET_HISTORY_EVENT_TYPE_UPDATE_AGENT_STATUS", "ASSET_HISTORY_EVENT_TYPE_UPDATE_MFA_STATUS",
        "ASSET_HISTORY_EVENT_TYPE_UPDATE_MDM_STATUS", "ASSET_HISTORY_EVENT_TYPE_NOTE",
    ]
    occurredAt: Annotated[str, AfterValidator(_timestamp)]
    actor: _Actor
    actionSource: Literal[
        "ACTION_SOURCE_MANUAL", "ACTION_SOURCE_SYSTEM", "ACTION_SOURCE_IMPORT", "ACTION_SOURCE_API"
    ]
    changedFields: NotRequired[list[_Change]]
    note: NotRequired[str]


_CONFIG = TypeAdapter(_Config)
_OPTION = TypeAdapter(_Option)
_ASSET = TypeAdapter(_Asset)
_SUMMARY = TypeAdapter(_Summary)
_EVENT = TypeAdapter(_Event)


def _validate(schema: TypeAdapter, value):
    # Validate without coercing values, stripping extra fields or exposing them in errors.
    try:
        schema.validate_python(value, strict=True)
    except ValidationError:
        raise ValueError("Invalid JumpCloud Assets response or identifier") from None
    return value


def _kind(kind: str) -> str:
    if kind not in ("devices", "accessories", "locations"):
        raise ValueError("Invalid JumpCloud asset kind")
    return kind


class AssetRegister:
    def __init__(self, client: httpx.Client, settings: dict):
        self.client = client
        self.headers = JumpCloudConnector._headers(settings)

    def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        return get_with_retry(self.client, f"{_ROOT}/{path}", headers=self.headers, params=params)

    def _list(self, path: str, schema: TypeAdapter, params: dict | None = None) -> list[dict]:
        rows = []
        seen = set()
        expected = None
        while True:
            # Discovery endpoints declare no paging parameters; require one complete response.
            if params is not None:
                params.update(limit=PAGE_SIZE, skip=len(rows))
            page, total = _core_page(self._get(path, params), len(rows))
            if expected is not None and total != expected:
                raise ValueError("Changing JumpCloud Assets totalCount")
            if params is None and len(page) != total:
                raise ValueError("Incomplete JumpCloud Assets discovery response")
            if params is not None and len(page) > PAGE_SIZE:
                raise ValueError("Oversized JumpCloud Assets page")
            expected = total
            for row in page:
                _validate(schema, row)
                if schema is not _EVENT:
                    if row["id"] in seen:
                        raise ValueError("Duplicate JumpCloud Assets ID")
                    seen.add(row["id"])
            if schema is _EVENT:  # History has no event IDs.
                fingerprint = hash(json.dumps(page, sort_keys=True))
                if fingerprint in seen:
                    raise ValueError("Repeated JumpCloud Assets history page")
                seen.add(fingerprint)
            rows.extend(page)
            if len(rows) == total:
                return rows

    def configurations(self) -> list[dict]:
        return self._list("field-configurations", _CONFIG)

    def options(self, config_id: str) -> list[dict]:
        path = f"field-configurations/{_validate(_ID, config_id)}/select-options"
        return self._list(path, _OPTION)

    def probe(self, kind: str, label: str | None) -> bool:
        params = {"limit": 1, "skip": 0}
        if label:
            params["fields"] = label
        rows, total = _core_page(self._get(_kind(kind), params), 0)
        if len(rows) > 1:
            raise ValueError("Oversized JumpCloud probe page")
        if rows:
            _validate(_ASSET, rows[0])
        return total > 0

    def inventory(self, kind: str, labels: list[str]) -> list[dict]:
        if not isinstance(labels, list) or any(
            not isinstance(label, str) or not label.strip() or "," in label for label in labels
        ):
            raise ValueError("Invalid JumpCloud Assets field projection")
        return self._list(_kind(kind), _ASSET, {"fields": ",".join(labels)} if labels else {})

    def detail(self, kind: str, asset_id: str) -> dict:
        response = self._get(f"{_kind(kind)}/{_validate(_ID, asset_id)}")
        response.raise_for_status()
        asset = _validate(_ASSET, response.json())
        if response.status_code != 200 or asset["id"] != asset_id:
            raise ValueError("Unexpected JumpCloud asset detail")
        return asset

    def summary(self, system_id: str) -> dict | None:
        response = self._get(f"devices/jc-system/{_validate(_ID, system_id)}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected JumpCloud asset summary")
        return _validate(_SUMMARY, response.json())

    def history(self, kind: str, asset_id: str) -> list[dict]:
        return self._list(f"{_kind(kind)}/{_validate(_ID, asset_id)}/history", _EVENT, {})
