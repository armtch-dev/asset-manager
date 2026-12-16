"""Read-only JumpCloud SaaS discovery and billing. The caller owns auth, retries and quota."""

from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from itertools import batched
from typing import Annotated, Literal, NotRequired, TypedDict

import httpx
from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

_ROOT = "/api/v2/saas-management"
_LIMIT = 1000
_Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=256)]
_Count = Annotated[int, Field(ge=0, le=2**63 - 1)]
_Name = Annotated[str, StringConstraints(strip_whitespace=True)]
_Currency = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[a-zA-Z]{3}$")]
_Term = Literal["MONTHLY_TERM", "YEARLY_TERM", "FREE_TERM"]
_ID = TypeAdapter(_Id)


def _money(value) -> str:
    # JSON fractions arrive as Decimal, never via a binary float. Bound fixed-point expansion.
    if type(value) not in (int, Decimal):
        raise ValueError("Expected a number")
    amount = Decimal(value)
    if not amount.is_finite() or amount < 0 or abs(amount.as_tuple().exponent) > 308:
        raise ValueError("Invalid amount")
    return format(amount, "f")


_Money = Annotated[str, BeforeValidator(_money)]


class _Application(BaseModel):
    id: _Id
    name: _Name | None = None
    catalog_app_id: _Id | None = None
    owner_user_id: _Id | None = None
    status: Literal["NEWLY_DISCOVERED", "APPROVED", "UNAPPROVED", "IGNORED"] | None = None
    discovered_at: str | None = None
    discovery_source_types: list[str] = Field(default_factory=list)


class _CatalogItem(TypedDict):
    id: _Id
    name: NotRequired[_Name]


class _Seats(TypedDict, total=False):
    total: _Count
    assigned: _Count
    unassigned: _Count


class _Costs(TypedDict, total=False):
    estimated_cost: _Money
    contract_cost: _Money
    saving_opportunity_cost: _Money


class _Summary(TypedDict):
    id: _Id
    currency: NotRequired[_Currency]
    licenses: NotRequired[_Seats]
    costs: NotRequired[_Costs]
    renewal_date: NotRequired[str]
    contract_term: NotRequired[_Term]


class _Plan(TypedDict):
    id: _Id
    name: NotRequired[str]
    count: NotRequired[_Count]
    assigned: NotRequired[_Count]
    unassigned: NotRequired[_Count]
    is_unlimited: NotRequired[bool]
    cost_per_license: NotRequired[_Money]


class _Contract(TypedDict, total=False):
    cost: _Money
    currency: _Currency
    term: _Term
    renewal_date: str


class _Page[T](TypedDict):
    results: list[T]
    totalCount: _Count


class _Plans(TypedDict):
    results: list[_Plan]
    totalCount: _Count
    contract: NotRequired[_Contract | None]


_APP = TypeAdapter(_Application)
_APPS = TypeAdapter(_Page[_Application])
_CATALOG = TypeAdapter(_Page[_CatalogItem])
_SUMMARIES = TypeAdapter(_Page[_Summary])
_PLANS = TypeAdapter(_Plans)


def _validate(schema: TypeAdapter, value):
    try:
        return schema.validate_python(value, strict=True)
    except ValidationError:
        # ValidationError includes the original input, which can contain user notes.
        raise ValueError("Invalid JumpCloud SaaS response or identifier") from None


class SaaS:
    def __init__(self, get: Callable[..., httpx.Response]):
        self._get = get

    def _read(self, path, schema, params=None):
        response = self._get(f"{_ROOT}/{path}", params=params)
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected JumpCloud SaaS status")
        try:
            data = response.json(parse_float=Decimal)
        except InvalidOperation:
            raise ValueError("Invalid JumpCloud SaaS number") from None
        return schema.dump_python(_validate(schema, data))

    def _list(self, path, schema, **params):
        rows = []
        seen = set()
        expected = None
        while True:
            page = self._read(path, schema, dict(params, limit=_LIMIT, offset=len(rows)))
            batch, total = page["results"], page["totalCount"]
            if expected is not None and total != expected:
                raise ValueError("Changing JumpCloud SaaS totalCount")
            expected = total
            if len(batch) > _LIMIT or len(rows) + len(batch) > total or (not batch and total > 0):
                raise ValueError("Invalid JumpCloud SaaS page size or totalCount")
            for row in batch:
                if row["id"] in seen:
                    raise ValueError("Duplicate JumpCloud SaaS ID")
                seen.add(row["id"])
            rows.extend(batch)
            if len(rows) == total:
                return rows

    def _single_page(self, path, schema, params=None):
        page = self._read(path, schema, params)
        rows = page["results"]
        if len(rows) != page["totalCount"] or len({r["id"] for r in rows}) != len(rows):
            raise ValueError("Incomplete or duplicate JumpCloud SaaS results")
        return page

    def application(self, application_id: str, *, resolve_name: bool = True) -> dict:
        app = self._read(f"applications/{_validate(_ID, application_id)}", _APP)
        if app["id"] != application_id:
            raise ValueError("Unexpected JumpCloud SaaS application ID")
        if resolve_name and not app["name"] and app["catalog_app_id"]:
            names = self._catalog_names([app["catalog_app_id"]])
            app["name"] = names.get(app["catalog_app_id"])
        app["name"] = app["name"] or None
        return app

    def applications(self) -> list[dict]:
        apps = self._list("applications", _APPS, expand="discovery_source_types")
        ids = dict.fromkeys(
            app["catalog_app_id"] for app in apps if app["catalog_app_id"] and not app["name"]
        )
        names = self._catalog_names(ids)
        for app in apps:
            catalog_id = app["catalog_app_id"]
            app["name"] = app["name"] or names.get(catalog_id) or None
            if not app["name"]:
                detail = self.application(app["id"], resolve_name=False)
                if catalog_id and detail["catalog_app_id"] not in (None, catalog_id):
                    raise ValueError("JumpCloud SaaS catalog changed during discovery")
                for key in ("name", "catalog_app_id", "owner_user_id", "status", "discovered_at"):
                    if app[key] is None:
                        app[key] = detail[key]
        return apps

    def _catalog_names(self, ids):
        names = {}
        for batch in batched(ids, 100):
            page = self._single_page("application-catalog", _CATALOG, {"ids": ",".join(batch)})
            for item in page["results"]:
                if item["id"] not in batch:
                    raise ValueError("Unexpected JumpCloud SaaS catalog ID")
                names[item["id"]] = item.get("name")
        return names

    def contracts(self) -> list[dict]:
        """Summary IDs identify contracts, not applications. All costs here are yearly."""
        return self._list("application-licenses", _SUMMARIES)

    def plans(self, application_id: str) -> dict:
        """Unit costs are monthly; contract cost is yearly. Detail has no paging parameters."""
        page = self._single_page(f"application-licenses/{_validate(_ID, application_id)}", _PLANS)
        page.setdefault("contract", None)
        return page
