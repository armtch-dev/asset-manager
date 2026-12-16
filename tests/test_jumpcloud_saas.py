"""Synthetic JumpCloud SaaS wire responses. No tenant or credentials required."""

import httpx
import pytest

from app.integrations.jumpcloud_saas import SaaS

ROOT = "/api/v2/saas-management/"


@pytest.fixture
def feed():
    replies, calls = [], []

    def respond(request):
        assert request.method == "GET"
        assert request.url.path.startswith(ROOT)
        calls.append((request.url.path.removeprefix(ROOT), dict(request.url.params)))
        reply = replies.pop(0)
        if isinstance(reply, int):
            return httpx.Response(reply)
        if isinstance(reply, bytes):
            return httpx.Response(200, content=reply)
        return httpx.Response(200, json=reply)

    with httpx.Client(base_url="https://jc.test", transport=httpx.MockTransport(respond)) as client:
        yield SaaS(client.get), replies, calls


def page(*rows, total=None):
    return {"results": rows, "totalCount": len(rows) if total is None else total}


def test_discovery_joins_by_id_and_falls_back_only_for_missing_names(feed):
    saas, replies, calls = feed
    app = {
        "id": "app1",
        "catalog_app_id": "cat1",
        "owner_user_id": "user",
        "status": "UNAPPROVED",
        "discovered_at": "2026-01-01T00:00:00Z",
        "discovery_source_types": ["LICENSE", "CONNECTOR"],
    }
    replies.extend(
        [
            page({**app, "email": "private"}, {"id": "app2", "catalog_app_id": "cat2"}, total=4),
            page(
                {"id": "app3", "catalog_app_id": "cat1"}, {"id": "app4", "name": "Listed"}, total=4
            ),
            page({"id": "cat1", "name": "Mail", "logo_url": "private"}),
            {"id": "app2", "catalog_app_id": "cat2", "name": "Chat", "sso_apps": ["private"]},
        ]
    )
    apps = saas.applications()
    assert apps[0] == {**app, "name": "Mail"}
    assert [row["name"] for row in apps] == ["Mail", "Chat", "Mail", "Listed"]
    assert apps[1]["discovery_source_types"] == []
    assert "private" not in str(apps)
    assert calls == [
        ("applications", {"expand": "discovery_source_types", "limit": "1000", "offset": "0"}),
        ("applications", {"expand": "discovery_source_types", "limit": "1000", "offset": "2"}),
        ("application-catalog", {"ids": "cat1,cat2"}),
        ("applications/app2", {}),
    ]


def test_catalog_batches_are_bounded_and_blank_names_use_detail(feed):
    saas, replies, calls = feed
    rows = [{"id": str(i), "catalog_app_id": f"cat{i}"} for i in range(101)]
    replies.extend(
        [
            page(*rows),
            page(*({"id": f"cat{i}", "name": "Mail"} for i in range(100))),
            page({"id": "cat100", "name": "  "}),
            {"id": "100", "name": "Chat", "owner_user_id": "user"},
        ]
    )
    apps = saas.applications()
    assert apps[-1]["name"] == "Chat"
    assert apps[-1]["owner_user_id"] == "user"
    assert len(calls[1][1]["ids"].split(",")) == 100
    assert calls[2:] == [("application-catalog", {"ids": "cat100"}), ("applications/100", {})]


def test_targeted_application_is_one_get_and_no_personal_data(feed):
    saas, replies, calls = feed
    replies.append({"id": "app-1", "name": "Chat", "notes": "private", "owner": {"email": "e"}})
    assert saas.application("app-1") == {
        "id": "app-1",
        "name": "Chat",
        "catalog_app_id": None,
        "owner_user_id": None,
        "status": None,
        "discovered_at": None,
        "discovery_source_types": [],
    }
    assert calls == [("applications/app-1", {})]


def test_contract_ids_not_application_ids_and_separate_yearly_costs(feed):
    saas, replies, calls = feed
    summary = {
        "id": "contract",
        "currency": "EUR",
        "contract_term": "YEARLY_TERM",
        "renewal_date": "2027-01-01",
        "licenses": {"total": 5, "assigned": 5, "unassigned": 0},
    }
    replies.extend(
        [
            page(
                {
                    **summary,
                    "notes": "private",
                    "costs": {
                        "estimated_cost": 12.34,
                        "contract_cost": 10,
                        "saving_opportunity_cost": 0,
                        "notes": "private",
                    },
                },
                total=2,
            ),
            page({"id": "free", "contract_term": "FREE_TERM", "licenses": {"total": 0}}, total=2),
        ]
    )
    assert saas.contracts() == [
        {
            **summary,
            "costs": {
                "estimated_cost": "12.34",
                "contract_cost": "10",
                "saving_opportunity_cost": "0",
            },
        },
        {"id": "free", "contract_term": "FREE_TERM", "licenses": {"total": 0}},
    ]
    assert calls == [
        ("application-licenses", {"limit": "1000", "offset": str(i)}) for i in range(2)
    ]


def test_plans_only_by_application_id_preserve_precision_unlimited_and_omissions(feed):
    saas, replies, calls = feed
    replies.append(b"""{"results":[
        {"id":"p1","name":"Pro","count":2,"assigned":2,"unassigned":0,"is_unlimited":false,
         "cost_per_license":0.12345678901234567890,"email":"private"},
        {"id":"p2","is_unlimited":true,"assigned":23,"notes":"private"}],
        "totalCount":2,"contract":{"cost":100.00,"term":"MONTHLY_TERM","currency":"USD",
        "renewal_date":"2027-01-01","notes":"private"},"owner":"private"}""")
    assert saas.plans("app_1") == {
        "results": [
            {
                "id": "p1",
                "name": "Pro",
                "count": 2,
                "assigned": 2,
                "unassigned": 0,
                "is_unlimited": False,
                "cost_per_license": "0.12345678901234567890",
            },
            {"id": "p2", "is_unlimited": True, "assigned": 23},
        ],
        "totalCount": 2,
        "contract": {
            "cost": "100.00",
            "term": "MONTHLY_TERM",
            "currency": "USD",
            "renewal_date": "2027-01-01",
        },
    }
    replies.append(page())
    assert saas.plans("app_2") == {"results": [], "totalCount": 0, "contract": None}
    assert calls == [("application-licenses/app_1", {}), ("application-licenses/app_2", {})]


@pytest.mark.parametrize("bad", ["../a", "x/y", "a?b", "a,b", "%2F", "", "a\n", None, 7])
def test_safe_ids_before_request(feed, bad):
    saas, _, calls = feed
    for read in (saas.plans, saas.application):
        with pytest.raises(ValueError):
            read(bad)
    assert not calls


@pytest.mark.parametrize(
    "pages",
    [
        [page({"id": "a"}, total=2), page({"id": "a"}, total=2)],
        [page({"id": "a"}, total=2), page({"id": "b"}, total=3)],
        [page({"id": "a"}, total=2), page(total=2)],
        [page({"id": "a"}, total=0)],
        [page(total=False)],
        [{"results": []}],
        [page({"id": "a", "licenses": {"assigned": -1}})],
        [page({"id": "a", "costs": {"estimated_cost": True}})],
        [page(*({"id": str(i)} for i in range(1001)))],
    ],
)
def test_reject_partial_or_malformed_contracts(feed, pages):
    saas, replies, _ = feed
    replies.extend(pages)
    with pytest.raises(ValueError):
        saas.contracts()


@pytest.mark.parametrize(
    "detail",
    [
        page({"id": "a"}, total=2),
        page({"id": "a"}, {"id": "a"}),
        page({"name": "No ID"}),
        page({"id": "a", "count": 1.1}),
        page({"id": "a", "assigned": True}),
        page({"id": "a", "is_unlimited": 1}),
        page({"id": "a", "cost_per_license": -0.01}),
        {**page(), "contract": {"cost": "bad", "notes": "private"}},
        b'{"results":[],"totalCount":0,"contract":{"cost":NaN}}',
        b'{"results":[],"totalCount":0,"contract":{"cost":1e9999999}}',
    ],
)
def test_reject_invalid_or_incomplete_plans_without_guessing_pagination(feed, detail):
    saas, replies, calls = feed
    replies.append(detail)
    with pytest.raises(ValueError) as error:
        saas.plans("app")
    assert "private" not in str(error.value)
    assert calls == [("application-licenses/app", {})]


@pytest.mark.parametrize(
    "lookups",
    [
        [page({"id": "another"})],
        [page({"id": "c"}, {"id": "c"})],
        [page(total=1)],
        [page(), {"id": "other", "name": "Not this app"}],
        [page(), {"id": "a", "catalog_app_id": "other", "name": "Stale"}],
    ],
)
def test_reject_unverified_discovery_joins(feed, lookups):
    saas, replies, _ = feed
    replies.extend([page({"id": "a", "catalog_app_id": "c"}), *lookups])
    with pytest.raises(ValueError):
        saas.applications()


def test_caller_owns_quota_and_http_failures_propagate(feed):
    saas, replies, calls = feed
    replies.extend([page({"id": "a"}), 429])
    with pytest.raises(httpx.HTTPStatusError):
        saas.applications()
    assert len(calls) == 2

    def exhausted(path, params=None):
        raise ValueError("quota exhausted")

    with pytest.raises(ValueError, match="quota exhausted"):
        SaaS(exhausted).contracts()
