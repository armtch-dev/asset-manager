from fastapi import APIRouter, Request
from fastapi.responses import Response

from app.models import Category
from app.services import lookups
from app.services.audit import entity_labels
from app.services.stats import dashboard_stats
from app.web import templates
from app.web.deps import DbSession, WebUser

router = APIRouter()


@router.get("/")
def dashboard(request: Request, db: DbSession, user: WebUser) -> Response:
    stats = dashboard_stats(db)
    # Donut slices: at most 4 (dataviz rule — a single-hue ramp holds 4
    # distinguishable steps). More categories fold into an unlinked "Other".
    by_category = stats["assets_by_category"]
    if len(by_category) > 4:
        shown = by_category[:3]
        folded = by_category[3:]
        slices = [dict(row) for row in shown] + [
            {"name": f"Other ({len(folded)} categories)",
             "count": sum(row["count"] for row in folded), "other": True}
        ]
    else:
        slices = [dict(row) for row in by_category]
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "active_nav": "dashboard",
            "stats": stats,
            "category_slices": slices,
            # stats["assets_by_category"] carries names only; the category rows
            # link to /assets?category_id=N, so map name -> id here. Category
            # names are unique (lookups enforces it), so the mapping is exact.
            "category_ids": {c.name: c.id for c in lookups.list_items(db, Category)},
            # Names/links for the activity feed, resolved in one query per entity type.
            "entity_labels": entity_labels(db, stats["recent_activity"]),
        },
    )
