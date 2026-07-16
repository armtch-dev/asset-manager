from fastapi import APIRouter

from app.api import assets, auth, export, licenses, lookups, people, stats

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(auth.router, tags=["auth"])
api_router.include_router(assets.router, prefix="/assets", tags=["assets"])
api_router.include_router(people.router, prefix="/people", tags=["people"])
api_router.include_router(licenses.router, prefix="/licenses", tags=["licenses"])
api_router.include_router(lookups.router, tags=["lookups"])
api_router.include_router(stats.router, tags=["stats"])
api_router.include_router(export.router, tags=["export"])
# Attachments (phase 3) and integrations (phase 5) routers are mounted here in later phases.
