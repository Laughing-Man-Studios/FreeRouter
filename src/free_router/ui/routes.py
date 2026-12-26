"""Content-free HTML shell routes for the Web Management Dashboard (ADR-0018).

Hard architectural boundary:
- This module never imports ``AdminService``, ``StorageBackend``, SQLite,
  ``SecretStore``, ``KeyManager``, ``QuotaTracker``, or routing internals.
- Every route returns static chrome and screen skeletons only, with zero
  embedded operational data. All reads and mutations go from browser JavaScript
  directly to ``/admin/v1/*`` JSON endpoints with ``Authorization: Bearer``.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader

UI_DIR = Path(__file__).resolve().parent
UI_TEMPLATES_DIR = UI_DIR / "templates"
UI_STATIC_DIR = UI_DIR / "static"

_env = Environment(loader=FileSystemLoader(str(UI_TEMPLATES_DIR)), autoescape=True)
templates = Jinja2Templates(env=_env)

ui_router = APIRouter(prefix="/admin", tags=["ui"])

__all__ = ["UI_STATIC_DIR", "UI_TEMPLATES_DIR", "ui_router"]


def _render_shell(request: Request, template_name: str, active_page: str) -> HTMLResponse:
    response: HTMLResponse = templates.TemplateResponse(
        request=request,
        name=template_name,
        context={"active_page": active_page},
    )
    return response


@ui_router.get("", response_class=HTMLResponse, include_in_schema=False)
@ui_router.get("/", response_class=HTMLResponse, include_in_schema=False)
@ui_router.get("/overview", response_class=HTMLResponse, include_in_schema=False)
async def overview_page(request: Request) -> HTMLResponse:
    return _render_shell(request, "overview.html", "overview")


@ui_router.get("/keys", response_class=HTMLResponse, include_in_schema=False)
async def keys_page(request: Request) -> HTMLResponse:
    return _render_shell(request, "keys.html", "keys")


@ui_router.get("/providers", response_class=HTMLResponse, include_in_schema=False)
async def providers_page(request: Request) -> HTMLResponse:
    return _render_shell(request, "providers.html", "providers")


@ui_router.get("/quotas", response_class=HTMLResponse, include_in_schema=False)
async def quotas_page(request: Request) -> HTMLResponse:
    return _render_shell(request, "quotas.html", "quotas")


@ui_router.get("/routing", response_class=HTMLResponse, include_in_schema=False)
async def routing_page(request: Request) -> HTMLResponse:
    return _render_shell(request, "routing.html", "routing")


@ui_router.get("/decisions", response_class=HTMLResponse, include_in_schema=False)
async def decisions_page(request: Request) -> HTMLResponse:
    return _render_shell(request, "decisions.html", "decisions")


@ui_router.get("/audit", response_class=HTMLResponse, include_in_schema=False)
async def audit_page(request: Request) -> HTMLResponse:
    return _render_shell(request, "audit.html", "audit")


@ui_router.get("/{path:path}", response_class=HTMLResponse, include_in_schema=False)
async def admin_shell_catchall(request: Request, path: str) -> HTMLResponse:
    """Return the content-free shell for any non-asset HTML navigation path.

    ``/admin/v1/*`` is JSON-only: an unknown Admin API route must stay a JSON
    404 rather than falling through to the shell.
    """
    if path == "v1" or path.startswith("v1/"):
        raise HTTPException(status_code=404, detail="Not Found")
    return _render_shell(request, "overview.html", "overview")
