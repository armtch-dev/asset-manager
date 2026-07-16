from fastapi import APIRouter

from app.api import assets, attachments, auth, export, licenses, lookups, people, stats

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(auth.router, tags=["auth"])
api_router.include_router(assets.router, prefix="/assets", tags=["assets"])
api_router.include_router(people.router, prefix="/people", tags=["people"])
api_router.include_router(licenses.router, prefix="/licenses", tags=["licenses"])
api_router.include_router(lookups.router, tags=["lookups"])
api_router.include_router(stats.router, tags=["stats"])
api_router.include_router(export.router, tags=["export"])
api_router.include_router(attachments.router, tags=["attachments"])
# Integrations (phase 5) router is mounted here in a later phase.
