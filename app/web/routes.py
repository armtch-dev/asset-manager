"""Assembles the server-rendered web UI router."""

from fastapi import APIRouter

from app.web import (
    account,
    admin,
    assets,
    auth,
    dashboard,
    imports,
    integrations,
    licenses,
    people,
    public,
)

web_router = APIRouter(include_in_schema=False)
web_router.include_router(auth.router)
web_router.include_router(public.router)
web_router.include_router(account.router)
web_router.include_router(dashboard.router)
web_router.include_router(assets.router)
web_router.include_router(people.router)
web_router.include_router(licenses.router)
web_router.include_router(imports.router)
web_router.include_router(integrations.router)
web_router.include_router(admin.router)
web_router.include_router(admin.redirect_router)
