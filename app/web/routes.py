"""Assembles the server-rendered web UI router."""

from fastapi import APIRouter

from app.web import (
    assets,
    auth,
    dashboard,
    integrations,
    licenses,
    people,
    settings,
)

web_router = APIRouter(include_in_schema=False)
web_router.include_router(auth.router)
web_router.include_router(dashboard.router)
web_router.include_router(assets.router)
web_router.include_router(people.router)
web_router.include_router(licenses.router)
web_router.include_router(integrations.router)
web_router.include_router(settings.router)
