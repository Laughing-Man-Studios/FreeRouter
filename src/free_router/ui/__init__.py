"""Content-free Web UI shell package served at ``/admin`` (ADR-0018)."""

from free_router.ui.routes import UI_STATIC_DIR, UI_TEMPLATES_DIR, ui_router

__all__ = ["UI_STATIC_DIR", "UI_TEMPLATES_DIR", "ui_router"]
