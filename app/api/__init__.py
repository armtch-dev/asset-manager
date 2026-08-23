from fastapi import APIRouter

from app.api import (
    ai,
    assets,
    attachments,
    auth,
    export,
    imports,
    integrations,
    licenses,
    lookups,
    people,
    reports,
    stats,
    webhooks,
)

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(auth.router, tags=["auth"])
api_router.include_router(assets.router, prefix="/assets", tags=["assets"])
api_router.include_router(people.router, prefix="/people", tags=["people"])
api_router.include_router(licenses.router, prefix="/licenses", tags=["licenses"])
api_router.include_router(lookups.router, tags=["lookups"])
api_router.include_router(stats.router, tags=["stats"])
api_router.include_router(export.router, tags=["export"])
api_router.include_router(imports.router, tags=["import"])
api_router.include_router(attachments.router, tags=["attachments"])
api_router.include_router(integrations.router, prefix="/integrations", tags=["integrations"])
api_router.include_router(webhooks.router, prefix="/webhooks", tags=["webhooks"])
api_router.include_router(reports.router, prefix="/reports", tags=["reports"])
api_router.include_router(ai.router, prefix="/ai", tags=["ai"])
