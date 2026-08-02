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
    max_category = max((row["count"] for row in stats["assets_by_category"]), default=0)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "active_nav": "dashboard",
            "stats": stats,
            "max_category": max_category,
            # stats["assets_by_category"] carries names only; the category rows
            # link to /assets?category_id=N, so map name -> id here. Category
            # names are unique (lookups enforces it), so the mapping is exact.
            "category_ids": {c.name: c.id for c in lookups.list_items(db, Category)},
            # Names/links for the activity feed, resolved in one query per entity type.
            "entity_labels": entity_labels(db, stats["recent_activity"]),
        },
    )
