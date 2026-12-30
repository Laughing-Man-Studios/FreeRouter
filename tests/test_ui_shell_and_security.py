"""Security, content-free shell, offline asset, and boundary tests for /admin UI."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from free_router.api.main import ADMIN_CSP, create_app
from free_router.ui.routes import UI_STATIC_DIR, UI_TEMPLATES_DIR

UI_PATHS = (
    "/admin",
    "/admin/",
    "/admin/overview",
    "/admin/keys",
    "/admin/providers",
    "/admin/quotas",
    "/admin/routing",
    "/admin/decisions",
    "/admin/audit",
)


def test_ui_routes_module_has_no_backend_imports() -> None:
    routes_file = Path("src/free_router/ui/routes.py")
    tree = ast.parse(routes_file.read_text(encoding="utf-8"))
    forbidden_fragments = (
        "core.admin",
        "storage",
        "sqlite",
        "free_router.db",
        "free_router.keys",
        "free_router.quota",
        "core.routing",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for frag in forbidden_fragments:
                assert frag not in node.module, f"forbidden import: {node.module}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                for frag in forbidden_fragments:
                    assert frag not in alias.name, f"forbidden import: {alias.name}"


def test_ui_shell_is_content_free_and_has_security_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ui.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
models:
  - id: google/secret-model-sentinel
    provider: google
    provider_id: secret-model-sentinel
    capabilities:
      context_window: {value: 32000, provenance: published, source: "https://example.com"}
      supports_streaming: {value: true, provenance: published, source: "https://example.com"}
      supports_tools: {value: false, provenance: published, source: "https://example.com"}
      supports_vision: {value: false, provenance: published, source: "https://example.com"}
      supports_json_schema: {value: false, provenance: published, source: "https://example.com"}
    key_aliases: [secret_alias_sentinel]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", "ui-test-bearer-token-1234")
    monkeypatch.setenv("GOOGLE_KEY_SECRET_ALIAS_SENTINEL", "super-secret-key-value")

    with TestClient(create_app()) as client:
        for path in UI_PATHS:
            resp = client.get(path)
            assert resp.status_code == 200, path
            assert "text/html" in resp.headers["content-type"]
            assert resp.headers["content-security-policy"] == ADMIN_CSP
            assert resp.headers["x-content-type-options"] == "nosniff"
            assert resp.headers["referrer-policy"] == "no-referrer"
            assert resp.headers["cache-control"] == "no-store"
            assert "secret-model-sentinel" not in resp.text
            assert "secret_alias_sentinel" not in resp.text
            assert "super-secret-key-value" not in resp.text

        # Static assets serve offline with security headers
        for asset in ("htmx.min.js", "app.js", "app.css"):
            resp = client.get(f"/admin/static/{asset}")
            assert resp.status_code == 200, asset
            assert resp.headers["content-security-policy"] == ADMIN_CSP
            assert resp.headers["x-content-type-options"] == "nosniff"
            assert resp.headers["referrer-policy"] == "no-referrer"


def test_vendored_htmx_checksum_matches_vendor_md() -> None:
    htmx = UI_STATIC_DIR / "htmx.min.js"
    vendor_md = (UI_STATIC_DIR / "VENDOR.md").read_text(encoding="utf-8")
    digest = hashlib.sha256(htmx.read_bytes()).hexdigest()
    assert digest in vendor_md


def test_templates_and_js_security_and_no_external_urls() -> None:
    for tpl in UI_TEMPLATES_DIR.glob("*.html"):
        text = tpl.read_text(encoding="utf-8")
        assert "|safe" not in text, tpl.name
        assert "http://" not in text and "https://" not in text, tpl.name
        assert "style=" not in text, tpl.name

    css = (UI_STATIC_DIR / "app.css").read_text(encoding="utf-8")
    assert "http://" not in css and "https://" not in css

    js = (UI_STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "sessionStorage" in js
    assert "localStorage" not in js
    assert "document.cookie" not in js
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert forbidden not in js, f"unsafe DOM call in app.js: {forbidden}"
    assert "/admin/v1/routing/preview" in js
    assert "health_check_required" in js
    assert "admin_unconfigured" in js
    assert "encodeURIComponent" in js
    assert "http://" not in js and "https://" not in js


def test_dockerfile_has_no_node_stage() -> None:
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8").lower()
    assert "from node" not in dockerfile
    assert "npm " not in dockerfile


def test_admin_catchall_shell_and_json_api_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/admin/* falls back to the content-free shell; /admin/v1/* stays JSON 404."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
models:
  - id: google/test-model
    provider: google
    provider_id: test-model
    capabilities:
      context_window: {value: 32000, provenance: published, source: "https://example.com"}
      supports_streaming: {value: true, provenance: published, source: "https://example.com"}
      supports_tools: {value: false, provenance: published, source: "https://example.com"}
      supports_vision: {value: false, provenance: published, source: "https://example.com"}
      supports_json_schema: {value: false, provenance: published, source: "https://example.com"}
    key_aliases: [primary]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ROUTER_DB_PATH", str(tmp_path / "ui-catchall.db"))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", "ui-test-bearer-token-1234")
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "fake-google-key")

    with TestClient(create_app()) as client:
        shell = client.get("/admin/unknown")
        assert shell.status_code == 200
        assert "text/html" in shell.headers["content-type"]
        assert shell.headers["content-security-policy"] == ADMIN_CSP
        assert "auth-gate" in shell.text

        auth = {"Authorization": "Bearer ui-test-bearer-token-1234"}
        for api_path in ("/admin/v1", "/admin/v1/unknown", "/admin/v1/nested/unknown"):
            api = client.get(api_path, headers=auth)
            assert api.status_code == 404, api_path
            assert "application/json" in api.headers["content-type"], api_path
            body = api.json()
            assert "error" in body, api_path


def test_ui_required_controls_and_auth_reset_clear_operational_state() -> None:
    """Shell templates expose the review-required controls and app.js clears them on 401."""
    providers_html = (UI_TEMPLATES_DIR / "providers.html").read_text(encoding="utf-8")
    for control_id in (
        "templates-table",
        "health-check-panel",
        "health-check-form",
        "health-check-result",
        "add-model-btn",
        "models-table",
    ):
        assert f'id="{control_id}"' in providers_html

    quotas_html = (UI_TEMPLATES_DIR / "quotas.html").read_text(encoding="utf-8")
    for control_id in (
        "model-quotas-table",
        "active-breakers-table",
        "active-cooldowns-table",
    ):
        assert f'id="{control_id}"' in quotas_html

    audit_html = (UI_TEMPLATES_DIR / "audit.html").read_text(encoding="utf-8")
    for control_id in ("aud-actor", "aud-since", "aud-until"):
        assert f'id="{control_id}"' in audit_html

    overview_html = (UI_TEMPLATES_DIR / "overview.html").read_text(encoding="utf-8")
    for control_id in ("overview-quotas", "overview-cooldowns", "analytics-outcomes"):
        assert f'id="{control_id}"' in overview_html

    js = (UI_STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "resetToAuthGate" in js
    assert "clearOperationalData" in js
    assert "pooling permitted" in js
    assert "decision-detail-card" in js
    assert "provider-templates" in js
    assert "health-check" in js
    # Both authentication failure paths must funnel through resetToAuthGate.
    assert 'resetToAuthGate("Session token missing or rejected (401)' in js
    assert js.count("resetToAuthGate(") >= 3


def test_ui_assets_are_importable_package_resources() -> None:
    """UI templates and static assets live inside the installed package."""
    from importlib import resources

    ui = resources.files("free_router.ui")
    for relative in (
        "static/app.js",
        "static/app.css",
        "static/htmx.min.js",
        "templates/base.html",
        "templates/overview.html",
        "templates/providers.html",
        "templates/quotas.html",
        "templates/routing.html",
        "templates/decisions.html",
        "templates/audit.html",
        "templates/keys.html",
    ):
        assert ui.joinpath(relative).is_file(), relative

    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    assert 'packages = ["src/free_router"]' in pyproject
