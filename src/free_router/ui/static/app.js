"use strict";

(function () {
  const TOKEN_STORAGE_KEY = "free_router_admin_token";
  let currentRevision = null;
  let currentPageLoader = null;

  const OPERATIONAL_CONTAINERS = [
    "overview-cards",
    "overview-providers",
    "analytics-summary",
    "analytics-outcomes",
    "analytics-models",
    "overview-quotas",
    "overview-cooldowns",
    "keyring-status",
    "keys-table",
    "providers-table",
    "templates-table",
    "models-table",
    "active-cooldowns-table",
    "model-quotas-table",
    "active-breakers-table",
    "preview-result",
    "decisions-table",
    "decision-detail-body",
    "audit-table",
    "health-check-result",
  ];

  function getToken() {
    return window.sessionStorage.getItem(TOKEN_STORAGE_KEY) || "";
  }

  function setToken(token) {
    if (token) {
      window.sessionStorage.setItem(TOKEN_STORAGE_KEY, token);
    } else {
      window.sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  }

  function clearNode(node) {
    if (!node) return;
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        const val = attrs[k];
        if (val === null || val === undefined || val === false) return;
        if (k === "className") {
          node.className = String(val);
        } else if (k === "text") {
          node.textContent = String(val);
        } else if (k.startsWith("on") && typeof val === "function") {
          node.addEventListener(k.slice(2).toLowerCase(), val);
        } else {
          node.setAttribute(k, val === true ? "" : String(val));
        }
      });
    }
    if (children) {
      const list = Array.isArray(children) ? children : [children];
      list.forEach(function (child) {
        if (child === null || child === undefined) return;
        if (typeof child === "string" || typeof child === "number") {
          node.appendChild(document.createTextNode(String(child)));
        } else {
          node.appendChild(child);
        }
      });
    }
    return node;
  }

  function showBanner(message, kind, withRefresh, linkHref, linkText) {
    const banner = document.getElementById("global-banner");
    const textNode = document.getElementById("global-banner-text");
    const refreshBtn = document.getElementById("global-banner-refresh");
    const linkNode = document.getElementById("global-banner-link");
    if (!banner || !textNode || !refreshBtn) return;
    banner.className = "banner " + (kind || "info");
    textNode.textContent = message;
    if (withRefresh) {
      refreshBtn.classList.remove("hidden");
    } else {
      refreshBtn.classList.add("hidden");
    }
    if (linkNode) {
      if (linkHref && linkText) {
        linkNode.setAttribute("href", linkHref);
        linkNode.textContent = linkText;
        linkNode.classList.remove("hidden");
      } else {
        linkNode.textContent = "";
        linkNode.classList.add("hidden");
      }
    }
  }

  function hideBanner() {
    const banner = document.getElementById("global-banner");
    if (banner) banner.classList.add("hidden");
  }

  function setRevision(rev) {
    if (typeof rev === "number") {
      currentRevision = rev;
      const badge = document.getElementById("nav-revision");
      if (badge) badge.textContent = "rev " + String(rev);
    }
  }

  function clearOperationalData() {
    OPERATIONAL_CONTAINERS.forEach(function (id) {
      clearNode(document.getElementById(id));
    });
    const card = document.getElementById("decision-detail-card");
    if (card) card.classList.add("hidden");
    const status = document.getElementById("templates-status");
    if (status) status.textContent = "";
    const meta = document.getElementById("decisions-meta");
    if (meta) meta.textContent = "";
    const auditMeta = document.getElementById("audit-meta");
    if (auditMeta) auditMeta.textContent = "";
  }

  function resetToAuthGate(message) {
    setToken("");
    currentRevision = null;
    const badge = document.getElementById("nav-revision");
    if (badge) badge.textContent = "";
    clearOperationalData();
    const gate = document.getElementById("auth-gate");
    const content = document.getElementById("app-content");
    const signOut = document.getElementById("sign-out-btn");
    const authErr = document.getElementById("auth-error");
    if (gate) gate.classList.remove("hidden");
    if (content) content.classList.add("hidden");
    if (signOut) signOut.classList.add("hidden");
    if (authErr) {
      if (message) {
        authErr.textContent = message;
        authErr.classList.remove("hidden");
      } else {
        authErr.textContent = "";
        authErr.classList.add("hidden");
      }
    }
    closeModal();
  }

  function showAppContent() {
    const gate = document.getElementById("auth-gate");
    const content = document.getElementById("app-content");
    const signOut = document.getElementById("sign-out-btn");
    if (gate) gate.classList.add("hidden");
    if (content) content.classList.remove("hidden");
    if (signOut) signOut.classList.remove("hidden");
  }

  function openModal(title, bodyNode) {
    const root = document.getElementById("modal-root");
    const titleNode = document.getElementById("modal-title");
    const bodyContainer = document.getElementById("modal-body");
    if (!root || !titleNode || !bodyContainer) return;
    titleNode.textContent = title;
    clearNode(bodyContainer);
    bodyContainer.appendChild(bodyNode);
    root.classList.remove("hidden");
  }

  function closeModal() {
    const root = document.getElementById("modal-root");
    const bodyContainer = document.getElementById("modal-body");
    if (bodyContainer) {
      bodyContainer.querySelectorAll('input[type="password"]').forEach(function (inp) {
        inp.value = "";
      });
      clearNode(bodyContainer);
    }
    if (root) root.classList.add("hidden");
  }

  async function apiFetch(path, options) {
    const opts = options ? Object.assign({}, options) : {};
    const headers = new Headers(opts.headers || {});
    const token = getToken();
    if (token) {
      headers.set("Authorization", "Bearer " + token);
    }
    if (opts.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    if (opts.ifMatch !== undefined && opts.ifMatch !== null) {
      headers.set("If-Match", String(opts.ifMatch));
      delete opts.ifMatch;
    }
    const quiet = Boolean(opts.quiet);
    delete opts.quiet;
    opts.headers = headers;

    const resp = await window.fetch(path, opts);
    let data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = null;
    }

    if (resp.status === 401) {
      resetToAuthGate("Session token missing or rejected (401). Please sign in again.");
      throw new Error("unauthorized");
    }

    if (resp.status === 503 && data && data.error && data.error.code === "admin_unconfigured") {
      showBanner("Admin API is disabled / unconfigured (503 admin_unconfigured).", "warn", false);
      throw new Error("admin_unconfigured");
    }

    if (!resp.ok) {
      const errCode = (data && data.error && data.error.code) || "http_" + String(resp.status);
      const errMsg = (data && data.error && data.error.message) || "Request failed.";
      if (resp.status === 409 && errCode === "health_check_required") {
        showBanner(
          "Provider cannot be enabled until a passing health check exists in this process (409 health_check_required).",
          "warn",
          false,
          "/admin/providers#health-check-panel",
          "Open health check panel"
        );
      } else if (resp.status === 409) {
        showBanner(
          "Configuration conflict (" + errCode + "): " + errMsg + " Refresh to load the latest revision.",
          "warn",
          true
        );
      } else if (!quiet) {
        showBanner(errCode + ": " + errMsg, "error", false);
      }
      const err = new Error(errMsg);
      err.status = resp.status;
      err.code = errCode;
      throw err;
    }

    if (data && typeof data.revision === "number") {
      setRevision(data.revision);
    } else if (data && typeof data.new_revision === "number") {
      setRevision(data.new_revision);
    }
    return data;
  }

  function makeTable(headers, rows) {
    const thead = el("thead", null, el("tr", null, headers.map(function (h) {
      return el("th", { text: h });
    })));
    const tbody = el("tbody");
    if (!rows.length) {
      tbody.appendChild(
        el("tr", null, el("td", { colspan: String(headers.length), className: "muted", text: "No items." }))
      );
    } else {
      rows.forEach(function (cells) {
        tbody.appendChild(el("tr", null, cells.map(function (cell) {
          const td = el("td");
          if (cell instanceof Node) {
            td.appendChild(cell);
          } else {
            td.textContent = cell === null || cell === undefined ? "—" : String(cell);
          }
          return td;
        })));
      });
    }
    return el("table", null, [thead, tbody]);
  }

  function statCard(label, value, sub) {
    const children = [
      el("div", { className: "stat-label", text: label }),
      el("div", { className: "stat-value", text: value === null || value === undefined ? "—" : String(value) }),
    ];
    if (sub) children.push(el("div", { className: "muted", text: sub }));
    return el("div", { className: "card" }, children);
  }

  function badge(text, kind) {
    return el("span", { className: "badge " + (kind || "info"), text: text });
  }

  function keyCapLabel(cap) {
    if (cap === null || cap === undefined) return "pooling permitted";
    return String(cap);
  }

  function healthStatusText(provider) {
    const hc = provider.health_check || provider.health || null;
    if (hc && typeof hc === "object") {
      if (hc.overall_status) return String(hc.overall_status);
      if (hc.gating_eligible === true) return "pass";
      if (hc.gating_eligible === false) return "fail";
    }
    return "not recorded";
  }

  function splitCsv(value) {
    return value.split(",").map(function (part) { return part.trim(); }).filter(function (part) {
      return part.length > 0;
    });
  }

  function matchUsage(usage, dim, idx) {
    if (!Array.isArray(usage)) return null;
    for (let i = 0; i < usage.length; i += 1) {
      const u = usage[i];
      if (u && u.resource === dim.resource && u.window_seconds === dim.window_seconds) {
        if (u.reset === undefined || dim.reset === undefined || u.reset === dim.reset) return u;
      }
    }
    return usage.length > idx ? usage[idx] : null;
  }

  function dimensionResetText(d) {
    let text = String(d.reset || "rolling");
    if (d.reset_timezone) text += " tz=" + String(d.reset_timezone);
    if (d.reset_time_of_day) text += " at " + String(d.reset_time_of_day);
    return text;
  }

  function appendQuotaDimensionView(container, d, usage) {
    const used = usage && typeof usage.used === "number" ? usage.used : 0;
    const limit = usage && typeof usage.limit === "number" ? usage.limit : d.limit;
    const remaining = usage && typeof usage.remaining === "number"
      ? usage.remaining
      : Math.max(0, Number(limit) - Number(used));
    const box = el("div", { className: "quota-dim" }, [
      el("div", { className: "inline-actions" }, [
        el("span", {
          className: "mono",
          text: d.resource + " " + String(used) + " / " + String(limit) + " used (remaining " + String(remaining) + ") per " + String(d.window_seconds) + "s " + dimensionResetText(d),
        }),
        badge(d.provenance || "placeholder", d.provenance === "placeholder" ? "warn" : "ok"),
      ]),
      el("progress", {
        className: "gauge",
        max: String(Number(limit) > 0 ? limit : 1),
        value: String(Math.min(Number(limit) > 0 ? limit : 1, Number(used))),
        "aria-label": d.resource + " quota headroom",
      }),
    ]);
    container.appendChild(box);
  }

  // -------------------------------------------------------------------------
  // Overview & Analytics
  // -------------------------------------------------------------------------
  async function loadOverview() {
    hideBanner();
    const winSelect = document.getElementById("stats-window");
    const win = winSelect ? winSelect.value : "24h";
    const [status, providers, quotas, cooldowns, stats] = await Promise.all([
      apiFetch("/admin/v1/status"),
      apiFetch("/admin/v1/providers"),
      apiFetch("/admin/v1/quotas"),
      apiFetch("/admin/v1/cooldowns"),
      apiFetch("/admin/v1/stats?window=" + encodeURIComponent(win)),
    ]);

    const cards = document.getElementById("overview-cards");
    clearNode(cards);
    const activeProviders = (providers.providers || []).filter(function (p) { return p.enabled; }).length;
    const totalProviders = (providers.providers || []).length;
    cards.appendChild(statCard("Active Providers", activeProviders + " / " + totalProviders));
    cards.appendChild(statCard("Models", status.model_count));
    cards.appendChild(statCard("Managed Keys", status.managed_key_count));
    cards.appendChild(statCard("Key Ring Version", status.key_ring_active_version || "none"));
    cards.appendChild(statCard("Deployment Revision", status.revision));

    const providersEl = document.getElementById("overview-providers");
    if (providersEl) {
      clearNode(providersEl);
      const pRows = (providers.providers || []).map(function (p) {
        return [
          p.provider,
          badge(p.enabled ? "enabled" : "disabled", p.enabled ? "ok" : "warn"),
          keyCapLabel(p.key_cap),
          (p.models || []).join(", ") || "—",
          healthStatusText(p),
        ];
      });
      providersEl.appendChild(makeTable(["Provider", "Status", "Key Cap", "Models", "Health Check"], pRows));
    }

    const sum = stats.summary || {};
    const lat = sum.latency || {};
    const tok = sum.token_estimation || {};
    const summaryEl = document.getElementById("analytics-summary");
    clearNode(summaryEl);
    summaryEl.appendChild(statCard("Requests (" + win + ")", sum.total_requests || 0));
    summaryEl.appendChild(statCard("Rate / min", sum.requests_per_minute !== null && sum.requests_per_minute !== undefined ? sum.requests_per_minute : "—"));
    summaryEl.appendChild(statCard("Latency p50 / p95", (lat.p50_ms !== null && lat.p50_ms !== undefined ? lat.p50_ms.toFixed(1) : "—") + " / " + (lat.p95_ms !== null && lat.p95_ms !== undefined ? lat.p95_ms.toFixed(1) + " ms" : "—"), lat.avg_ms !== null && lat.avg_ms !== undefined ? "avg " + lat.avg_ms.toFixed(1) + " ms" : "no samples"));
    summaryEl.appendChild(statCard("Token Est. Error", tok.avg_error_ratio !== null && tok.avg_error_ratio !== undefined ? (tok.avg_error_ratio * 100).toFixed(1) + "%" : "—", tok.samples + " samples"));

    const outcomesEl = document.getElementById("analytics-outcomes");
    clearNode(outcomesEl);
    const outcomes = sum.by_outcome || {};
    const maxCount = Math.max(1, ...Object.values(outcomes));
    const outcomeKeys = Object.keys(outcomes);
    if (!outcomeKeys.length) {
      outcomesEl.appendChild(el("p", { className: "muted", text: "No requests recorded in this window." }));
    } else {
      outcomeKeys.forEach(function (k) {
        const count = outcomes[k];
        outcomesEl.appendChild(el("div", { className: "chart-row" }, [
          el("span", { className: "chart-label mono", text: k }),
          el("div", { className: "chart-bar-wrap" }, el("progress", {
            className: "chart-progress",
            max: String(maxCount),
            value: String(count),
            "aria-label": k + " outcome count",
          })),
          el("span", { className: "mono", text: String(count) }),
        ]));
      });
    }

    const modelsEl = document.getElementById("analytics-models");
    clearNode(modelsEl);
    const mRows = (stats.models || []).map(function (m) {
      return [
        m.provider,
        m.model_id,
        m.success_rate !== null ? (m.success_rate * 100).toFixed(1) + "%" : "—",
        m.latency_ms !== null ? m.latency_ms.toFixed(1) + " ms" : "—",
        m.outcome_samples,
      ];
    });
    modelsEl.appendChild(makeTable(["Provider", "Model", "Success Rate", "EWMA Latency", "Samples"], mRows));

    const quotasEl = document.getElementById("overview-quotas");
    clearNode(quotasEl);
    (quotas.models || []).forEach(function (m) {
      const dimBox = el("div", { className: "card" }, [el("h3", { text: m.id + " (" + m.provider + ")" })]);
      if (!m.dimensions || !m.dimensions.length) {
        dimBox.appendChild(el("p", { className: "muted", text: "No quota dimensions declared." }));
      } else {
        m.dimensions.forEach(function (d, idx) {
          appendQuotaDimensionView(dimBox, d, matchUsage(m.usage, d, idx));
        });
      }
      quotasEl.appendChild(dimBox);
    });

    const cdEl = document.getElementById("overview-cooldowns");
    clearNode(cdEl);
    const cdRows = (cooldowns.active_cooldowns || []).map(function (c) {
      return [c.provider, c.model_id, c.remaining_seconds + "s", c.reason || "—"];
    });
    cdEl.appendChild(makeTable(["Provider", "Model", "Remaining", "Reason"], cdRows));
    cdEl.appendChild(el("h3", { text: "Context Breakers" }));
    const brRows = (cooldowns.active_breakers || []).map(function (b) {
      return [
        b.provider,
        b.model_id,
        String(b.threshold_tokens),
        String(b.remaining_seconds) + "s",
        b.provider_reported_max !== null && b.provider_reported_max !== undefined ? String(b.provider_reported_max) : "—",
      ];
    });
    cdEl.appendChild(makeTable(["Provider", "Model", "Threshold Tokens", "Remaining", "Provider Max"], brRows));
  }

  // -------------------------------------------------------------------------
  // Key Management
  // -------------------------------------------------------------------------
  async function loadKeys() {
    hideBanner();
    const [providersResp, ring] = await Promise.all([
      apiFetch("/admin/v1/providers"),
      apiFetch("/admin/v1/key-ring"),
    ]);

    const ringEl = document.getElementById("keyring-status");
    clearNode(ringEl);
    ringEl.appendChild(el("p", null, [
      el("span", { className: "muted", text: "Active version: " }),
      el("code", { text: ring.active_version || "none" }),
      el("span", { className: "muted", text: "  Configured: " }),
      el("code", { text: (ring.configured_versions || []).join(", ") || "none" }),
    ]));

    const select = document.getElementById("keys-provider-select");
    const prev = select.value;
    clearNode(select);
    const providerList = providersResp.providers || [];
    providerList.forEach(function (p) {
      select.appendChild(el("option", { value: p.provider, text: p.provider }));
    });
    if (prev && providerList.some(function (p) { return p.provider === prev; })) {
      select.value = prev;
    }

    if (select.value) {
      await loadProviderKeys(select.value);
    }
  }

  async function loadProviderKeys(provider) {
    const data = await apiFetch("/admin/v1/providers/" + encodeURIComponent(provider) + "/keys");
    const container = document.getElementById("keys-table");
    clearNode(container);
    const rows = (data.keys || []).map(function (k) {
      const actions = el("div", { className: "inline-actions" });
      if (k.source !== "environment") {
        actions.appendChild(el("button", {
          type: "button",
          text: k.enabled ? "Disable" : "Enable",
          onClick: async function () {
            await apiFetch(
              "/admin/v1/providers/" + encodeURIComponent(provider) + "/keys/" + encodeURIComponent(k.alias),
              { method: "PATCH", ifMatch: currentRevision, body: JSON.stringify({ enabled: !k.enabled }) }
            );
            await loadProviderKeys(provider);
          },
        }));
      }
      actions.appendChild(el("button", {
        type: "button",
        text: "Rotate Secret",
        onClick: function () { openKeyModal(provider, k.alias, true); },
      }));
      if (k.source !== "environment") {
        actions.appendChild(el("button", {
          type: "button",
          className: "danger",
          text: "Delete",
          onClick: async function () {
            const warning = k.source === "managed_overriding_env"
              ? "Deleting this managed override will restore the environment key for " + k.alias + ". Continue?"
              : "Delete managed key " + k.alias + "?";
            if (!window.confirm(warning)) return;
            await apiFetch(
              "/admin/v1/providers/" + encodeURIComponent(provider) + "/keys/" + encodeURIComponent(k.alias),
              { method: "DELETE", ifMatch: currentRevision }
            );
            await loadProviderKeys(provider);
          },
        }));
      }
      return [
        k.alias,
        badge(k.source, k.source === "managed" ? "ok" : "info"),
        badge(k.enabled ? "enabled" : "disabled", k.enabled ? "ok" : "warn"),
        k.key_version_id || "—",
        k.revision !== null && k.revision !== undefined ? String(k.revision) : "—",
        actions,
      ];
    });
    container.appendChild(makeTable(["Alias", "Source", "Status", "Key Version", "Rev", "Actions"], rows));
  }

  function openKeyModal(provider, aliasValue, isRotate) {
    const aliasInput = el("input", { type: "text", value: aliasValue || "", required: true, disabled: Boolean(isRotate) });
    const secretInput = el("input", { type: "password", autocomplete: "off", required: true });
    const form = el("form", { autocomplete: "off" }, [
      el("div", { className: "form-row" }, [el("div", null, [el("label", { text: "Alias" }), aliasInput])]),
      el("div", { className: "form-row" }, [el("div", null, [el("label", { text: "API Key (write-only)" }), secretInput])]),
      el("div", { className: "inline-actions" }, [
        el("button", { type: "submit", className: "primary", text: isRotate ? "Rotate Key" : "Save Key" }),
        el("button", { type: "button", text: "Cancel", onClick: closeModal }),
      ]),
    ]);
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const alias = aliasInput.value.trim();
      const apiKey = secretInput.value;
      secretInput.value = "";
      try {
        if (isRotate) {
          await apiFetch(
            "/admin/v1/providers/" + encodeURIComponent(provider) + "/keys/" + encodeURIComponent(alias),
            { method: "PUT", ifMatch: currentRevision, body: JSON.stringify({ api_key: apiKey }) }
          );
        } else {
          await apiFetch(
            "/admin/v1/providers/" + encodeURIComponent(provider) + "/keys",
            { method: "POST", ifMatch: currentRevision, body: JSON.stringify({ alias: alias, api_key: apiKey, enabled: true }) }
          );
        }
        closeModal();
        await loadProviderKeys(provider);
      } catch (_err) {
        secretInput.value = "";
      }
    });
    openModal((isRotate ? "Rotate Key — " : "Add Key — ") + provider, form);
  }

  // -------------------------------------------------------------------------
  // Providers & Models
  // -------------------------------------------------------------------------
  const CAPABILITY_FIELDS = [
    { key: "context_window", label: "Context Window", type: "number" },
    { key: "supports_streaming", label: "Streaming", type: "checkbox" },
    { key: "supports_tools", label: "Tools", type: "checkbox" },
    { key: "supports_vision", label: "Vision", type: "checkbox" },
    { key: "supports_json_schema", label: "JSON Schema", type: "checkbox" },
  ];

  function defaultCapabilityValue(key) {
    if (key === "context_window") return 8192;
    if (key === "supports_streaming") return true;
    return false;
  }

  function buildCapabilityEditor(existingCaps) {
    const rows = [];
    const container = el("div");
    CAPABILITY_FIELDS.forEach(function (field) {
      const current = existingCaps && existingCaps[field.key] ? existingCaps[field.key] : null;
      const value = current && current.value !== undefined ? current.value : defaultCapabilityValue(field.key);
      const provenance = current && current.provenance ? current.provenance : "assumed";
      const source = current && current.source ? current.source : "";
      const valueInput = el("input", {
        type: field.type,
        value: field.type === "checkbox" ? null : String(value),
        checked: field.type === "checkbox" ? Boolean(value) : false,
        min: field.type === "number" ? "1" : null,
        step: field.type === "number" ? "1" : null,
        required: field.type === "number" ? true : null,
      });
      const provSelect = el("select", null, [
        el("option", { value: "published", text: "published" }),
        el("option", { value: "measured", text: "measured" }),
        el("option", { value: "assumed", text: "assumed" }),
      ]);
      provSelect.value = provenance;
      const sourceInput = el("input", { type: "text", value: source, placeholder: "source (required unless assumed)" });
      const syncSource = function () {
        if (provSelect.value === "assumed") {
          sourceInput.disabled = true;
          sourceInput.value = "";
        } else {
          sourceInput.disabled = false;
        }
      };
      provSelect.addEventListener("change", syncSource);
      syncSource();
      rows.push({
        field: field,
        valueInput: valueInput,
        provSelect: provSelect,
        sourceInput: sourceInput,
      });
      container.appendChild(el("div", { className: "capability-row" }, [
        el("label", { text: field.label }),
        el("div", { className: "form-row" }, [
          el("div", null, [el("span", { className: "muted", text: "Value" }), valueInput]),
          el("div", null, [el("span", { className: "muted", text: "Provenance" }), provSelect]),
          el("div", null, [el("span", { className: "muted", text: "Source" }), sourceInput]),
        ]),
      ]));
    });

    function collect() {
      const result = {};
      rows.forEach(function (row) {
        const provenance = row.provSelect.value;
        let value;
        if (row.field.type === "checkbox") {
          value = row.valueInput.checked;
        } else {
          value = Number(row.valueInput.value);
          if (!Number.isFinite(value) || value <= 0) {
            throw new Error(row.field.label + " must be a positive number.");
          }
        }
        const entry = { value: value, provenance: provenance };
        if (provenance !== "assumed") {
          const src = row.sourceInput.value.trim();
          if (!src) {
            throw new Error(row.field.label + " requires a source when provenance is " + provenance + ".");
          }
          entry.source = src;
        }
        result[row.field.key] = entry;
      });
      return result;
    }

    return { node: container, collect: collect };
  }

  function formatCapabilities(caps) {
    if (!caps) return "—";
    return CAPABILITY_FIELDS.map(function (field) {
      const entry = caps[field.key];
      if (!entry) return field.key + "=—";
      const val = field.type === "checkbox" ? (entry.value ? "yes" : "no") : String(entry.value);
      return field.key + "=" + val + " [" + (entry.provenance || "?") + (entry.source ? ": " + entry.source : "") + "]";
    }).join("; ");
  }

  function openModelModal(existing, providers) {
    const isEdit = Boolean(existing);
    const idInput = el("input", {
      type: "text",
      value: existing ? existing.id : "",
      required: true,
      disabled: isEdit,
    });
    const providerInput = el("input", {
      type: "text",
      value: existing ? existing.provider : (providers.length ? providers[0] : ""),
      required: true,
      list: "model-provider-list",
    });
    const datalist = el("datalist", { id: "model-provider-list" });
    providers.forEach(function (p) {
      datalist.appendChild(el("option", { value: p }));
    });
    const providerIdInput = el("input", {
      type: "text",
      value: existing ? existing.provider_id : "",
      required: true,
    });
    const qualityInput = el("input", {
      type: "number",
      min: "0",
      max: "100",
      step: "1",
      value: existing && existing.routing ? String(existing.routing.quality) : "",
      placeholder: "optional 0-100",
    });
    const latencyPriorInput = el("input", {
      type: "number",
      min: "1",
      step: "1",
      value: existing && existing.routing ? String(existing.routing.latency_ms) : "",
      placeholder: "optional ms",
    });
    const fallbackInput = el("input", {
      type: "text",
      value: existing && existing.fallback_models ? existing.fallback_models.join(", ") : "",
      placeholder: "comma-separated model IDs",
    });
    const cooldownInput = el("input", {
      type: "number",
      min: "0.1",
      step: "0.1",
      value: existing && existing.cooldown_seconds !== undefined ? String(existing.cooldown_seconds) : "60",
      required: true,
    });
    const keyAliasesInput = el("input", {
      type: "text",
      value: existing && existing.key_aliases && existing.key_aliases.length ? existing.key_aliases.join(", ") : "primary",
    });
    const caps = buildCapabilityEditor(existing ? existing.capabilities : null);
    const form = el("form", { autocomplete: "off" }, [
      el("div", { className: "form-row" }, [
        el("div", null, [el("label", { text: "Model ID" }), idInput]),
        el("div", null, [el("label", { text: "Provider" }), providerInput, datalist]),
        el("div", null, [el("label", { text: "Provider Model ID" }), providerIdInput]),
      ]),
      el("h3", { text: "Capabilities & Provenance" }),
      caps.node,
      el("div", { className: "form-row" }, [
        el("div", null, [el("label", { text: "Routing Quality Prior" }), qualityInput]),
        el("div", null, [el("label", { text: "Routing Latency Prior (ms)" }), latencyPriorInput]),
      ]),
      el("div", { className: "form-row" }, [
        el("div", null, [el("label", { text: "Cooldown Seconds" }), cooldownInput]),
        el("div", null, [el("label", { text: "Key Aliases" }), keyAliasesInput]),
      ]),
      el("div", { className: "form-row" }, [
        el("div", null, [el("label", { text: "Fallback Models" }), fallbackInput]),
      ]),
      el("div", { className: "inline-actions" }, [
        el("button", { type: "submit", className: "primary", text: isEdit ? "Save Model" : "Create Model" }),
        el("button", { type: "button", text: "Cancel", onClick: closeModal }),
      ]),
    ]);
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      try {
        const id = idInput.value.trim();
        const provider = providerInput.value.trim();
        const providerId = providerIdInput.value.trim();
        if (!id || !provider || !providerId) {
          showBanner("Model ID, provider, and provider model ID are required.", "error", false);
          return;
        }
        const qRaw = qualityInput.value.trim();
        const lRaw = latencyPriorInput.value.trim();
        let routing = null;
        if (qRaw || lRaw) {
          if (!qRaw || !lRaw) {
            showBanner("Routing prior requires both quality and latency_ms.", "error", false);
            return;
          }
          routing = { quality: Number(qRaw), latency_ms: Number(lRaw) };
        }
        const aliases = splitCsv(keyAliasesInput.value);
        const payload = {
          id: id,
          provider: provider,
          provider_id: providerId,
          capabilities: caps.collect(),
          routing: routing,
          fallback_models: splitCsv(fallbackInput.value),
          cooldown_seconds: Number(cooldownInput.value),
          quota: existing && existing.quota ? existing.quota : [],
          key_aliases: aliases.length ? aliases : ["primary"],
        };
        await apiFetch("/admin/v1/models/" + encodeURIComponent(id), {
          method: "PUT",
          ifMatch: currentRevision,
          body: JSON.stringify(payload),
        });
        closeModal();
        showBanner((isEdit ? "Model updated: " : "Model created: ") + id, "info", false);
        await loadProviders();
      } catch (err) {
        if (err && err.message && !err.status) {
          showBanner(err.message, "error", false);
        }
      }
    });
    openModal(isEdit ? "Edit Model — " + existing.id : "Add / Override Model", form);
  }

  function openCapabilitiesModal(model) {
    const caps = buildCapabilityEditor(model.capabilities);
    const form = el("form", { autocomplete: "off" }, [
      el("p", { className: "muted", text: "Model: " + model.id }),
      caps.node,
      el("div", { className: "inline-actions" }, [
        el("button", { type: "submit", className: "primary", text: "Save Capabilities" }),
        el("button", { type: "button", text: "Cancel", onClick: closeModal }),
      ]),
    ]);
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      try {
        await apiFetch("/admin/v1/models/" + encodeURIComponent(model.id) + "/capabilities", {
          method: "PUT",
          ifMatch: currentRevision,
          body: JSON.stringify({ capabilities: caps.collect() }),
        });
        closeModal();
        showBanner("Capabilities updated for " + model.id, "info", false);
        await loadProviders();
      } catch (err) {
        if (err && err.message && !err.status) {
          showBanner(err.message, "error", false);
        }
      }
    });
    openModal("Edit Capabilities — " + model.id, form);
  }

  async function inspectTemplate(name, statusEl) {
    try {
      const detail = await apiFetch("/admin/v1/provider-templates/" + encodeURIComponent(name), { quiet: true });
      const box = el("div", { className: "pre-box", text: JSON.stringify(detail, null, 2) });
      openModal("Template — " + name, box);
    } catch (err) {
      if (err && err.status === 404) {
        if (statusEl) statusEl.textContent = "Template catalog endpoints are not active yet (delivered in Issue #33).";
      } else if (err && !(err instanceof Error && err.message === "unauthorized")) {
        showBanner("Template inspection unavailable.", "error", false);
      }
    }
  }

  async function registerTemplate(name, statusEl) {
    if (!window.confirm("Register template provider '" + name + "' as a disabled provider snapshot? No keys or models are created.")) return;
    try {
      await apiFetch("/admin/v1/providers", {
        method: "POST",
        ifMatch: currentRevision,
        quiet: true,
        body: JSON.stringify({ template: name }),
      });
      showBanner("Registered template provider: " + name + " (disabled).", "info", false);
      await loadProviders();
    } catch (err) {
      if (err && err.status === 404) {
        if (statusEl) statusEl.textContent = "Provider template registration is not active yet (delivered in Issue #33).";
      } else if (err && err.status === 409) {
        showBanner("Template provider collision or enabled re-registration blocked (409). Refresh and disable the provider first.", "warn", true);
      } else if (err && !(err instanceof Error && err.message === "unauthorized")) {
        showBanner("Template registration failed.", "error", false);
      }
    }
  }

  async function loadProviders() {
    hideBanner();
    const [providersResp, modelsResp] = await Promise.all([
      apiFetch("/admin/v1/providers"),
      apiFetch("/admin/v1/models"),
    ]);

    const providerNames = (providersResp.providers || []).map(function (p) { return p.provider; });

    const pTable = document.getElementById("providers-table");
    clearNode(pTable);
    const pRows = (providersResp.providers || []).map(function (p) {
      const btn = el("button", {
        type: "button",
        text: p.enabled ? "Disable" : "Enable",
        onClick: async function () {
          try {
            await apiFetch("/admin/v1/providers/" + encodeURIComponent(p.provider), {
              method: "PUT",
              ifMatch: currentRevision,
              body: JSON.stringify({ enabled: !p.enabled }),
            });
            await loadProviders();
          } catch (_err) {
            // Banner already displayed; health gate links to the panel.
          }
        },
      });
      const actions = el("div", { className: "inline-actions" }, [btn]);
      if (!p.enabled) {
        actions.appendChild(el("button", {
          type: "button",
          text: "Health Check",
          onClick: function () {
            const panel = document.getElementById("health-check-panel");
            const providerInput = document.getElementById("health-provider");
            if (providerInput) providerInput.value = p.provider;
            if (panel && typeof panel.scrollIntoView === "function") {
              panel.scrollIntoView({ behavior: "smooth" });
            }
          },
        }));
      }
      return [
        p.provider,
        badge(p.enabled ? "enabled" : "disabled", p.enabled ? "ok" : "warn"),
        keyCapLabel(p.key_cap),
        healthStatusText(p),
        (p.models || []).join(", ") || "—",
        String(p.managed_key_count || 0),
        actions,
      ];
    });
    pTable.appendChild(makeTable(["Provider", "Status", "Key Cap", "Health Check", "Models", "Managed Keys", "Actions"], pRows));

    const tplStatus = document.getElementById("templates-status");
    const tplTable = document.getElementById("templates-table");
    clearNode(tplTable);
    try {
      const tplResp = await apiFetch("/admin/v1/provider-templates", { quiet: true });
      tplStatus.textContent = "Template catalog available.";
      const templates = tplResp.templates || [];
      const tRows = templates.map(function (raw) {
        const t = typeof raw === "string" ? { name: raw } : raw;
        const registerBtn = el("button", {
          type: "button",
          className: t.registrable === false ? "" : "primary",
          text: t.registrable === false ? "Reference only" : "Register / Re-register",
          onClick: function () {
            if (t.registrable === false) return;
            registerTemplate(t.name, tplStatus);
          },
        });
        if (t.registrable === false) registerBtn.disabled = true;
        const actions = el("div", { className: "inline-actions" }, [
          el("button", {
            type: "button",
            text: "Inspect",
            onClick: function () { inspectTemplate(t.name, tplStatus); },
          }),
          registerBtn,
        ]);
        return [
          t.name,
          t.protocol || "—",
          badge(t.status || "draft", t.status === "validated" || t.status === "active" ? "ok" : "warn"),
          actions,
        ];
      });
      tplTable.appendChild(makeTable(["Template", "Protocol", "Status", "Actions"], tRows));
    } catch (err) {
      if (err && err.status === 404) {
        tplStatus.textContent = "Template catalog and health-check runner endpoints are not active yet (delivered in Issue #33).";
      } else if (!(err instanceof Error && err.message === "unauthorized")) {
        tplStatus.textContent = "Template catalog unavailable.";
      }
    }

    const mTable = document.getElementById("models-table");
    clearNode(mTable);
    const mRows = (modelsResp.models || []).map(function (m) {
      const actions = el("div", { className: "inline-actions" }, [
        el("button", {
          type: "button",
          text: "Edit",
          onClick: function () { openModelModal(m, providerNames); },
        }),
        el("button", {
          type: "button",
          text: "Edit Capabilities",
          onClick: function () { openCapabilitiesModal(m); },
        }),
      ]);
      if (m.managed) {
        actions.appendChild(el("button", {
          type: "button",
          className: "danger",
          text: "Delete Override",
          onClick: async function () {
            if (!window.confirm("Delete managed override for " + m.id + "?")) return;
            await apiFetch("/admin/v1/models/" + encodeURIComponent(m.id), {
              method: "DELETE",
              ifMatch: currentRevision,
            });
            await loadProviders();
          },
        }));
      }
      return [
        m.id,
        m.provider,
        m.provider_id,
        badge(m.managed ? "managed" : "base", m.managed ? "info" : "ok"),
        formatCapabilities(m.capabilities),
        String(m.cooldown_seconds) + "s",
        actions,
      ];
    });
    mTable.appendChild(makeTable(["Model ID", "Provider", "Provider Model ID", "Source", "Capabilities", "Cooldown", "Actions"], mRows));
  }

  async function runHealthCheck() {
    const provider = document.getElementById("health-provider").value.trim();
    const resultEl = document.getElementById("health-check-result");
    if (!provider) {
      showBanner("Provider is required for a health check.", "error", false);
      return;
    }
    const modelId = document.getElementById("health-model-id").value.trim();
    const keyAlias = document.getElementById("health-key-alias").value.trim();
    const payload = {
      model_id: modelId || null,
      key_alias: keyAlias || null,
      check_models_list: document.getElementById("health-models-list").checked,
      check_completion: document.getElementById("health-completion").checked,
      check_streaming: document.getElementById("health-streaming").checked,
      check_tools: document.getElementById("health-tools").checked,
      bypass_cooldown: document.getElementById("health-bypass-cooldown").checked,
    };
    clearNode(resultEl);
    try {
      const report = await apiFetch(
        "/admin/v1/providers/" + encodeURIComponent(provider) + "/health-check",
        { method: "POST", quiet: true, body: JSON.stringify(payload) }
      );
      resultEl.appendChild(el("h3", { text: "Health Check Report" }));
      resultEl.appendChild(el("p", null, [
        el("strong", { text: "Provider: " }),
        el("code", { text: report.provider || provider }),
        el("span", { text: "  |  " }),
        el("strong", { text: "Overall: " }),
        badge(String(report.overall_status || "unknown"), report.overall_status === "pass" ? "ok" : "warn"),
        el("span", { text: "  |  " }),
        el("strong", { text: "Gating Eligible: " }),
        el("code", { text: String(Boolean(report.gating_eligible)) }),
        el("span", { text: "  |  " }),
        el("strong", { text: "Checked At: " }),
        el("code", { text: report.checked_at || "—" }),
      ]));
      if (report.quota_spent_free_tier !== undefined) {
        resultEl.appendChild(el("p", { className: "muted", text: "Free-tier quota spent: " + String(Boolean(report.quota_spent_free_tier)) }));
      }
      const stages = report.stages || report.checks || {};
      const stageRows = [];
      if (Array.isArray(stages)) {
        stages.forEach(function (stage, idx) {
          stageRows.push([
            stage.name || stage.stage || "stage " + String(idx + 1),
            badge(String(stage.status || "unknown"), stage.status === "pass" ? "ok" : "warn"),
            stage.latency_ms !== undefined && stage.latency_ms !== null ? String(stage.latency_ms) + " ms" : "—",
            stage.error_category || "—",
            stage.retry_after_seconds !== undefined && stage.retry_after_seconds !== null ? String(stage.retry_after_seconds) + "s" : "—",
          ]);
        });
      } else {
        Object.keys(stages).forEach(function (name) {
          const stage = stages[name] || {};
          stageRows.push([
            name,
            badge(String(stage.status || "unknown"), stage.status === "pass" ? "ok" : "warn"),
            stage.latency_ms !== undefined && stage.latency_ms !== null ? String(stage.latency_ms) + " ms" : "—",
            stage.error_category || "—",
            stage.retry_after_seconds !== undefined && stage.retry_after_seconds !== null ? String(stage.retry_after_seconds) + "s" : "—",
          ]);
        });
      }
      resultEl.appendChild(makeTable(["Stage", "Status", "Latency", "Error Category", "Retry After"], stageRows));
    } catch (err) {
      if (err && err.status === 404) {
        resultEl.appendChild(el("p", {
          className: "muted",
          text: "Health check runner endpoints are not active yet (delivered in Issue #33).",
        }));
      } else if (!(err instanceof Error && err.message === "unauthorized")) {
        resultEl.appendChild(el("p", { className: "muted", text: "Health check request failed; see banner for details." }));
      }
    }
  }

  // -------------------------------------------------------------------------
  // Quotas & Cooldowns
  // -------------------------------------------------------------------------
  function openModelQuotaModal(model) {
    const rows = [];
    const dimsContainer = el("div");
    const addRow = function (d) {
      const resourceSelect = el("select", null, [
        el("option", { value: "requests", text: "requests" }),
        el("option", { value: "tokens", text: "tokens" }),
      ]);
      const limitInput = el("input", { type: "number", step: "any", min: "0.0001", required: true });
      const windowInput = el("input", { type: "number", step: "any", min: "0.0001", required: true });
      const resetSelect = el("select", null, [
        el("option", { value: "rolling", text: "rolling" }),
        el("option", { value: "fixed", text: "fixed" }),
      ]);
      const provenanceSelect = el("select", null, [
        el("option", { value: "published", text: "published" }),
        el("option", { value: "measured", text: "measured" }),
        el("option", { value: "placeholder", text: "placeholder" }),
      ]);
      const tzInput = el("input", { type: "text", placeholder: "IANA timezone (optional)" });
      const todInput = el("input", { type: "text", placeholder: "HH:MM (optional)" });
      if (d) {
        resourceSelect.value = d.resource || "requests";
        limitInput.value = d.limit !== undefined ? String(d.limit) : "";
        windowInput.value = d.window_seconds !== undefined ? String(d.window_seconds) : "";
        resetSelect.value = d.reset || "rolling";
        provenanceSelect.value = d.provenance || "placeholder";
        tzInput.value = d.reset_timezone || "";
        todInput.value = d.reset_time_of_day || "";
      } else {
        resourceSelect.value = "requests";
        windowInput.value = "60";
        provenanceSelect.value = "placeholder";
      }
      const row = {
        resourceSelect: resourceSelect,
        limitInput: limitInput,
        windowInput: windowInput,
        resetSelect: resetSelect,
        provenanceSelect: provenanceSelect,
        tzInput: tzInput,
        todInput: todInput,
        node: el("div", { className: "quota-dim-editor" }, [
          el("div", { className: "form-row" }, [
            el("div", null, [el("label", { text: "Resource" }), resourceSelect]),
            el("div", null, [el("label", { text: "Limit" }), limitInput]),
            el("div", null, [el("label", { text: "Window Seconds" }), windowInput]),
            el("div", null, [el("label", { text: "Reset" }), resetSelect]),
            el("div", null, [el("label", { text: "Provenance" }), provenanceSelect]),
          ]),
          el("div", { className: "form-row" }, [
            el("div", null, [el("label", { text: "Reset Timezone" }), tzInput]),
            el("div", null, [el("label", { text: "Reset Time Of Day" }), todInput]),
            el("div", null, [el("button", {
              type: "button",
              className: "danger",
              text: "Remove Dimension",
              onClick: function () {
                const idx = rows.indexOf(row);
                if (idx >= 0) rows.splice(idx, 1);
                clearNode(dimsContainer);
                rows.forEach(function (r) { dimsContainer.appendChild(r.node); });
              },
            })]),
          ]),
        ]),
      };
      rows.push(row);
      dimsContainer.appendChild(row.node);
    };
    (model.dimensions || []).forEach(addRow);
    const form = el("form", { autocomplete: "off" }, [
      el("p", { className: "muted", text: "Model: " + model.id + " (" + model.provider + ")" }),
      dimsContainer,
      el("div", { className: "inline-actions" }, [
        el("button", {
          type: "button",
          text: "Add Dimension",
          onClick: function () { addRow(null); },
        }),
        el("button", { type: "submit", className: "primary", text: "Save Quota Dimensions" }),
        el("button", { type: "button", text: "Cancel", onClick: closeModal }),
      ]),
    ]);
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      try {
        const quota = rows.map(function (row) {
          const limit = Number(row.limitInput.value);
          const windowSeconds = Number(row.windowInput.value);
          if (!Number.isFinite(limit) || limit <= 0 || !Number.isFinite(windowSeconds) || windowSeconds <= 0) {
            throw new Error("Quota limit and window must be positive numbers.");
          }
          const entry = {
            resource: row.resourceSelect.value,
            limit: limit,
            window_seconds: windowSeconds,
            reset: row.resetSelect.value,
            provenance: row.provenanceSelect.value,
          };
          const tz = row.tzInput.value.trim();
          const tod = row.todInput.value.trim();
          if (tz) entry.reset_timezone = tz;
          if (tod) entry.reset_time_of_day = tod;
          return entry;
        });
        await apiFetch("/admin/v1/quotas/models/" + encodeURIComponent(model.id), {
          method: "PUT",
          ifMatch: currentRevision,
          body: JSON.stringify({ quota: quota }),
        });
        closeModal();
        showBanner("Quota dimensions saved for " + model.id, "info", false);
        await loadQuotas();
      } catch (err) {
        if (err && err.message && !err.status) {
          showBanner(err.message, "error", false);
        }
      }
    });
    openModal("Edit Quota — " + model.id, form);
  }

  function openModelCooldownModal(model, cooldownSeconds) {
    const secondsInput = el("input", {
      type: "number",
      min: "0.1",
      step: "0.1",
      value: cooldownSeconds !== undefined && cooldownSeconds !== null ? String(cooldownSeconds) : "60",
      required: true,
    });
    const form = el("form", { autocomplete: "off" }, [
      el("p", { className: "muted", text: "Model: " + model.id + " (" + model.provider + ")" }),
      el("div", { className: "form-row" }, [
        el("div", null, [el("label", { text: "Cooldown Seconds" }), secondsInput]),
      ]),
      el("div", { className: "inline-actions" }, [
        el("button", { type: "submit", className: "primary", text: "Save Cooldown" }),
        el("button", { type: "button", text: "Cancel", onClick: closeModal }),
      ]),
    ]);
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const value = Number(secondsInput.value);
      if (!Number.isFinite(value) || value <= 0) {
        showBanner("Cooldown seconds must be positive.", "error", false);
        return;
      }
      try {
        await apiFetch("/admin/v1/cooldowns/models/" + encodeURIComponent(model.id), {
          method: "PUT",
          ifMatch: currentRevision,
          body: JSON.stringify({ cooldown_seconds: value }),
        });
        closeModal();
        showBanner("Cooldown saved for " + model.id, "info", false);
        await loadQuotas();
      } catch (_err) {
        // Banner already displayed.
      }
    });
    openModal("Edit Cooldown — " + model.id, form);
  }

  async function loadQuotas() {
    hideBanner();
    const [quotas, cooldowns] = await Promise.all([
      apiFetch("/admin/v1/quotas"),
      apiFetch("/admin/v1/cooldowns"),
    ]);

    const margin = document.getElementById("quota-safety-margin");
    const output = document.getElementById("quota-output-assumption");
    const maxCd = document.getElementById("max-cooldown-seconds");
    if (margin && quotas.policy) margin.value = String(quotas.policy.estimation_safety_margin);
    if (output && quotas.policy) output.value = String(quotas.policy.output_token_assumption);
    if (maxCd) maxCd.value = String(cooldowns.max_cooldown_seconds);

    const activeTable = document.getElementById("active-cooldowns-table");
    clearNode(activeTable);
    const cdRows = (cooldowns.active_cooldowns || []).map(function (c) {
      const clearBtn = el("button", {
        type: "button",
        className: "danger",
        text: "Clear",
        onClick: async function () {
          await apiFetch(
            "/admin/v1/cooldowns/active/" + encodeURIComponent(c.provider) + "/" + encodeURIComponent(c.model_id),
            { method: "DELETE", ifMatch: currentRevision }
          );
          await loadQuotas();
        },
      });
      return [c.provider, c.model_id, String(c.remaining_seconds) + "s", c.reason || "—", clearBtn];
    });
    activeTable.appendChild(makeTable(["Provider", "Model", "Remaining", "Reason", "Action"], cdRows));

    const breakersTable = document.getElementById("active-breakers-table");
    if (breakersTable) {
      clearNode(breakersTable);
      const brRows = (cooldowns.active_breakers || []).map(function (b) {
        return [
          b.provider,
          b.model_id,
          String(b.threshold_tokens),
          String(b.remaining_seconds) + "s",
          b.provider_reported_max !== null && b.provider_reported_max !== undefined ? String(b.provider_reported_max) : "—",
        ];
      });
      breakersTable.appendChild(makeTable(["Provider", "Model", "Threshold Tokens", "Remaining", "Provider Max"], brRows));
    }

    const cooldownByModel = {};
    (cooldowns.models || []).forEach(function (m) {
      cooldownByModel[m.id] = m.cooldown_seconds;
    });

    const mTable = document.getElementById("model-quotas-table");
    clearNode(mTable);
    const mRows = (quotas.models || []).map(function (m) {
      const dimText = (m.dimensions || []).map(function (d) {
        const suffix = d.reset_timezone ? " tz=" + d.reset_timezone : "";
        const tod = d.reset_time_of_day ? " at " + d.reset_time_of_day : "";
        return d.resource + ":" + d.limit + "/" + d.window_seconds + "s(" + d.reset + suffix + tod + ")";
      }).join(", ") || "none";
      const usageText = (m.usage || []).map(function (u) {
        return u.resource + " used " + String(u.used) + "/" + String(u.limit) + " (remaining " + String(u.remaining) + ")";
      }).join(", ") || "no live usage";
      const cdValue = cooldownByModel[m.id];
      const actions = el("div", { className: "inline-actions" }, [
        el("button", {
          type: "button",
          text: "Edit Quota",
          onClick: function () { openModelQuotaModal(m); },
        }),
        el("button", {
          type: "button",
          text: "Edit Cooldown",
          onClick: function () { openModelCooldownModal(m, cdValue); },
        }),
      ]);
      return [
        m.id,
        m.provider,
        dimText,
        usageText,
        cdValue !== undefined && cdValue !== null ? String(cdValue) + "s" : "—",
        actions,
      ];
    });
    mTable.appendChild(makeTable(["Model", "Provider", "Dimensions", "Live Usage", "Cooldown", "Actions"], mRows));
  }

  // -------------------------------------------------------------------------
  // Routing Policy Editor (Server-side Preview ONLY — zero JS scoring math)
  // -------------------------------------------------------------------------
  function openFallbackModal(modelId, currentFallbacks) {
    const modelInput = el("input", { type: "text", value: modelId, disabled: true });
    const fbInput = el("input", {
      type: "text",
      value: (currentFallbacks || []).join(", "),
      placeholder: "comma-separated fallback model IDs",
    });
    const form = el("form", { autocomplete: "off" }, [
      el("div", { className: "form-row" }, [
        el("div", null, [el("label", { text: "Model" }), modelInput]),
        el("div", null, [el("label", { text: "Fallback Models" }), fbInput]),
      ]),
      el("div", { className: "inline-actions" }, [
        el("button", { type: "submit", className: "primary", text: "Save Fallbacks" }),
        el("button", { type: "button", text: "Cancel", onClick: closeModal }),
      ]),
    ]);
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      const mapping = {};
      mapping[modelId] = splitCsv(fbInput.value);
      try {
        await apiFetch("/admin/v1/routing/fallbacks", {
          method: "PUT",
          ifMatch: currentRevision,
          body: JSON.stringify({ fallbacks: mapping }),
        });
        closeModal();
        showBanner("Fallbacks updated for " + modelId, "info", false);
        await loadRouting();
      } catch (_err) {
        // Banner already displayed.
      }
    });
    openModal("Edit Fallbacks — " + modelId, form);
  }

  async function loadRouting() {
    hideBanner();
    const [weightsResp, fbResp] = await Promise.all([
      apiFetch("/admin/v1/routing/weights"),
      apiFetch("/admin/v1/routing/fallbacks"),
    ]);

    const disabledNotice = document.getElementById("routing-disabled-notice");
    const weightsCard = document.getElementById("routing-weights-card");
    if (!weightsResp.enabled) {
      if (disabledNotice) disabledNotice.classList.remove("hidden");
      if (weightsCard) weightsCard.classList.add("hidden");
    } else {
      if (disabledNotice) disabledNotice.classList.add("hidden");
      if (weightsCard) weightsCard.classList.remove("hidden");
      const w = weightsResp.weights || { quality: 0, tool_support: 0, latency: 0 };
      setWeightPair("weight-quality", "weight-quality-num", w.quality);
      setWeightPair("weight-tool", "weight-tool-num", w.tool_support);
      setWeightPair("weight-latency", "weight-latency-num", w.latency);
      const ceil = document.getElementById("latency-ceiling");
      if (ceil) ceil.value = String(weightsResp.latency_ceiling_ms || 5000);
    }

    const fbTable = document.getElementById("fallbacks-table");
    clearNode(fbTable);
    const fbMap = fbResp.fallbacks || {};
    const fbRows = Object.keys(fbMap).map(function (modelId) {
      const editBtn = el("button", {
        type: "button",
        text: "Edit Fallbacks",
        onClick: function () { openFallbackModal(modelId, fbMap[modelId] || []); },
      });
      return [modelId, (fbMap[modelId] || []).join(", ") || "—", editBtn];
    });
    fbTable.appendChild(makeTable(["Model", "Fallbacks", "Actions"], fbRows));
  }

  function setWeightPair(rangeId, numId, value) {
    const r = document.getElementById(rangeId);
    const n = document.getElementById(numId);
    if (r) r.value = String(value);
    if (n) n.value = String(value);
  }

  async function runServerPreview() {
    const q = Number(document.getElementById("weight-quality-num").value);
    const t = Number(document.getElementById("weight-tool-num").value);
    const l = Number(document.getElementById("weight-latency-num").value);
    const ceiling = Number(document.getElementById("latency-ceiling").value);
    const inputTokens = Number(document.getElementById("prev-input-tokens").value || 0);
    const resOutRaw = document.getElementById("prev-reserved-output").value.trim();

    const payload = {
      weights: { quality: q, tool_support: t, latency: l },
      latency_ceiling_ms: ceiling,
      requirements: {
        input_tokens: inputTokens,
        reserved_output: resOutRaw ? Number(resOutRaw) : null,
        requires_streaming: document.getElementById("prev-streaming").checked,
        requires_tools: document.getElementById("prev-tools").checked,
        requires_vision: document.getElementById("prev-vision").checked,
        requires_json_schema: document.getElementById("prev-json").checked,
      },
    };

    const data = await apiFetch("/admin/v1/routing/preview", {
      method: "POST",
      body: JSON.stringify(payload),
    });

    const out = document.getElementById("preview-result");
    clearNode(out);
    const nw = data.normalized_weights || {};
    const cw = data.weights || {};
    out.appendChild(el("p", null, [
      el("strong", { text: "Selected: " }),
      el("code", { text: data.selected || "none (all excluded)" }),
      el("span", { className: "muted", text: "  Configured weights: quality=" + Number(cw.quality || 0).toFixed(3) + ", tool_support=" + Number(cw.tool_support || 0).toFixed(3) + ", latency=" + Number(cw.latency || 0).toFixed(3) }),
    ]));
    out.appendChild(el("p", { className: "muted", text: "Normalized weights: quality=" + Number(nw.quality || 0).toFixed(3) + ", tool_support=" + Number(nw.tool_support || 0).toFixed(3) + ", latency=" + Number(nw.latency || 0).toFixed(3) }));

    const candRows = (data.candidates || []).map(function (c) {
      const obs = c.observed || {};
      return [
        c.model,
        String(c.score),
        JSON.stringify(c.components || {}),
        JSON.stringify(c.contributions || {}),
        (obs.latency_source || "prior") + " (" + String(obs.latency_ms) + "ms, rel=" + String(obs.reliability) + ")",
      ];
    });
    out.appendChild(el("h3", { text: "Ranked Candidates" }));
    out.appendChild(makeTable(["Model", "Score", "Components", "Contributions", "Observed"], candRows));

    const excRows = (data.excluded || []).map(function (e) {
      return [e.model, e.reason, e.detail || "—"];
    });
    out.appendChild(el("h3", { text: "Excluded Models" }));
    out.appendChild(makeTable(["Model", "Reason", "Detail"], excRows));
  }

  // -------------------------------------------------------------------------
  // Decision Explorer
  // -------------------------------------------------------------------------
  let decisionsOffset = 0;
  const DECISIONS_LIMIT = 25;

  async function loadDecisions(resetOffset) {
    hideBanner();
    if (resetOffset) decisionsOffset = 0;
    const params = new URLSearchParams();
    params.set("limit", String(DECISIONS_LIMIT));
    params.set("offset", String(decisionsOffset));
    const fields = [
      ["request_id", "dec-request-id"],
      ["model", "dec-model"],
      ["provider", "dec-provider"],
      ["outcome", "dec-outcome"],
      ["since", "dec-since"],
      ["until", "dec-until"],
    ];
    fields.forEach(function (pair) {
      const node = document.getElementById(pair[1]);
      if (node && node.value.trim()) {
        params.set(pair[0], node.value.trim());
      }
    });

    const data = await apiFetch("/admin/v1/decisions?" + params.toString());
    const meta = document.getElementById("decisions-meta");
    if (meta) {
      meta.textContent = "Showing " + (data.items || []).length + " of " + String(data.total || 0);
    }
    const prevBtn = document.getElementById("decisions-prev");
    const nextBtn = document.getElementById("decisions-next");
    if (prevBtn) prevBtn.disabled = decisionsOffset <= 0;
    if (nextBtn) nextBtn.disabled = data.next_offset === null || data.next_offset === undefined;

    const table = document.getElementById("decisions-table");
    clearNode(table);
    const rows = (data.items || []).map(function (d) {
      const reqCell = d.request_id ? el("code", { text: d.request_id }) : el("span", { className: "muted", text: "— (legacy)" });
      const viewBtn = el("button", {
        type: "button",
        text: "Inspect",
        onClick: function () { loadDecisionDetail(d.id); },
      });
      return [
        d.created_at,
        reqCell,
        d.selected || "—",
        d.provider,
        badge(d.outcome, d.outcome === "success" ? "ok" : "warn"),
        d.score !== null && d.score !== undefined ? String(d.score) : "—",
        d.excluded_count !== null && d.excluded_count !== undefined ? String(d.excluded_count) : "N/A",
        d.legacy ? badge("legacy", "warn") : badge("v2", "ok"),
        viewBtn,
      ];
    });
    table.appendChild(makeTable(["Created", "Request ID", "Selected", "Provider", "Outcome", "Score", "Excluded", "Schema", "Action"], rows));
  }

  async function loadDecisionDetail(id) {
    const d = await apiFetch("/admin/v1/decisions/" + encodeURIComponent(String(id)));
    const card = document.getElementById("decision-detail-card");
    const body = document.getElementById("decision-detail-body");
    if (!card || !body) return;
    card.classList.remove("hidden");
    clearNode(body);

    const missingNote = "Not recorded in earlier schema";
    const dec = d.decision;
    body.appendChild(el("p", null, [
      el("strong", { text: "Request ID: " }),
      el("code", { text: d.request_id || missingNote }),
      el("span", { text: "  |  " }),
      el("strong", { text: "Selected: " }),
      el("code", { text: d.selected || missingNote }),
      el("span", { text: "  |  " }),
      el("strong", { text: "Score: " }),
      el("code", { text: d.score !== null && d.score !== undefined ? String(d.score) : missingNote }),
    ]));

    if (!dec) {
      body.appendChild(el("p", { className: "muted", text: "Decision snapshot payload could not be parsed (" + missingNote + ")." }));
      return;
    }

    body.appendChild(el("h3", { text: "Weights & Contributions" }));
    body.appendChild(el("div", { className: "pre-box", text: JSON.stringify({
      requested: dec.requested !== null && dec.requested !== undefined ? dec.requested : missingNote,
      weights: dec.weights || missingNote,
      contributions: dec.contributions !== null && dec.contributions !== undefined ? dec.contributions : missingNote,
      estimates: dec.estimates !== null && dec.estimates !== undefined ? dec.estimates : missingNote,
    }, null, 2) }));

    body.appendChild(el("h3", { text: "Ranked Candidates" }));
    if (Array.isArray(dec.candidates)) {
      const cRows = dec.candidates.map(function (c) {
        return [
          c.model,
          c.score !== undefined ? String(c.score) : "—",
          c.components ? JSON.stringify(c.components) : missingNote,
          c.contributions ? JSON.stringify(c.contributions) : missingNote,
          c.observed ? JSON.stringify(c.observed) : missingNote,
        ];
      });
      body.appendChild(makeTable(["Model", "Score", "Components", "Contributions", "Observed"], cRows));
    } else {
      body.appendChild(el("p", { className: "muted", text: missingNote }));
    }

    body.appendChild(el("h3", { text: "Excluded Models" }));
    if (Array.isArray(dec.excluded)) {
      const eRows = dec.excluded.map(function (e) {
        return [e.model, e.reason, e.detail || "—"];
      });
      body.appendChild(makeTable(["Model", "Reason", "Detail"], eRows));
    } else {
      body.appendChild(el("p", { className: "muted", text: missingNote }));
    }
  }

  // -------------------------------------------------------------------------
  // Audit Log
  // -------------------------------------------------------------------------
  async function loadAudit() {
    hideBanner();
    const params = new URLSearchParams();
    [
      ["resource_type", "aud-resource-type"],
      ["resource_id", "aud-resource-id"],
      ["actor", "aud-actor"],
      ["action", "aud-action"],
      ["outcome", "aud-outcome"],
      ["since", "aud-since"],
      ["until", "aud-until"],
    ].forEach(function (pair) {
      const node = document.getElementById(pair[1]);
      if (node && node.value.trim()) params.set(pair[0], node.value.trim());
    });
    const data = await apiFetch("/admin/v1/audit?" + params.toString());
    const meta = document.getElementById("audit-meta");
    if (meta) {
      meta.textContent = "Total: " + String(data.total || 0) + " (retention: " + String(data.retention_days || "?") + " days)";
    }
    const table = document.getElementById("audit-table");
    clearNode(table);
    const rows = (data.items || []).map(function (item) {
      return [
        item.occurred_at,
        item.actor,
        item.action,
        item.resource_type + ":" + item.resource_id,
        badge(item.outcome, item.outcome === "success" ? "ok" : "warn"),
        item.reason_code || "—",
        el("code", { text: item.correlation_id }),
      ];
    });
    table.appendChild(makeTable(["Occurred At", "Actor", "Action", "Resource", "Outcome", "Reason", "Correlation ID"], rows));
  }

  // -------------------------------------------------------------------------
  // Wiring & bootstrap
  // -------------------------------------------------------------------------
  function wirePageEvents(page) {
    if (page === "overview") {
      currentPageLoader = loadOverview;
      const win = document.getElementById("stats-window");
      const ref = document.getElementById("overview-refresh");
      if (win) win.addEventListener("change", loadOverview);
      if (ref) ref.addEventListener("click", loadOverview);
    } else if (page === "keys") {
      currentPageLoader = loadKeys;
      const sel = document.getElementById("keys-provider-select");
      const addBtn = document.getElementById("add-key-btn");
      const ref = document.getElementById("keys-refresh");
      const rot = document.getElementById("keyring-rotate-btn");
      if (sel) sel.addEventListener("change", function () { if (sel.value) loadProviderKeys(sel.value); });
      if (addBtn) addBtn.addEventListener("click", function () { if (sel && sel.value) openKeyModal(sel.value, "", false); });
      if (ref) ref.addEventListener("click", loadKeys);
      if (rot) rot.addEventListener("click", async function () {
        if (!window.confirm("Re-encrypt all managed keys under the active key-ring version?")) return;
        const res = await apiFetch("/admin/v1/key-ring/rotate", { method: "POST", ifMatch: currentRevision, body: JSON.stringify({}) });
        showBanner("Rotated " + String(res.rotated_count) + " key(s) to " + String(res.active_version_id) + ".", "info", false);
        await loadKeys();
      });
    } else if (page === "providers") {
      currentPageLoader = loadProviders;
      const ref = document.getElementById("providers-refresh");
      const addModelBtn = document.getElementById("add-model-btn");
      const healthForm = document.getElementById("health-check-form");
      if (ref) ref.addEventListener("click", loadProviders);
      if (addModelBtn) addModelBtn.addEventListener("click", async function () {
        try {
          const providersResp = await apiFetch("/admin/v1/providers", { quiet: true });
          const names = (providersResp.providers || []).map(function (p) { return p.provider; });
          openModelModal(null, names);
        } catch (_err) {
          openModelModal(null, []);
        }
      });
      if (healthForm) healthForm.addEventListener("submit", function (ev) {
        ev.preventDefault();
        runHealthCheck();
      });
    } else if (page === "quotas") {
      currentPageLoader = loadQuotas;
      const ref = document.getElementById("quotas-refresh");
      const qForm = document.getElementById("global-quota-form");
      const cForm = document.getElementById("global-cooldown-form");
      if (ref) ref.addEventListener("click", loadQuotas);
      if (qForm) qForm.addEventListener("submit", async function (ev) {
        ev.preventDefault();
        await apiFetch("/admin/v1/quotas", {
          method: "PUT",
          ifMatch: currentRevision,
          body: JSON.stringify({
            estimation_safety_margin: Number(document.getElementById("quota-safety-margin").value),
            output_token_assumption: Number(document.getElementById("quota-output-assumption").value),
          }),
        });
        await loadQuotas();
      });
      if (cForm) cForm.addEventListener("submit", async function (ev) {
        ev.preventDefault();
        await apiFetch("/admin/v1/cooldowns", {
          method: "PUT",
          ifMatch: currentRevision,
          body: JSON.stringify({ max_cooldown_seconds: Number(document.getElementById("max-cooldown-seconds").value) }),
        });
        await loadQuotas();
      });
    } else if (page === "routing") {
      currentPageLoader = loadRouting;
      const ref = document.getElementById("routing-refresh");
      const wForm = document.getElementById("routing-weights-form");
      const pBtn = document.getElementById("preview-btn");
      if (ref) ref.addEventListener("click", loadRouting);
      [["weight-quality", "weight-quality-num"], ["weight-tool", "weight-tool-num"], ["weight-latency", "weight-latency-num"]].forEach(function (pair) {
        const r = document.getElementById(pair[0]);
        const n = document.getElementById(pair[1]);
        if (r && n) {
          r.addEventListener("input", function () { n.value = r.value; });
          n.addEventListener("input", function () { r.value = n.value; });
        }
      });
      if (wForm) wForm.addEventListener("submit", async function (ev) {
        ev.preventDefault();
        await apiFetch("/admin/v1/routing/weights", {
          method: "PUT",
          ifMatch: currentRevision,
          body: JSON.stringify({
            weights: {
              quality: Number(document.getElementById("weight-quality-num").value),
              tool_support: Number(document.getElementById("weight-tool-num").value),
              latency: Number(document.getElementById("weight-latency-num").value),
            },
            latency_ceiling_ms: Number(document.getElementById("latency-ceiling").value),
          }),
        });
        showBanner("Routing weights saved.", "info", false);
        await loadRouting();
      });
      if (pBtn) pBtn.addEventListener("click", function () {
        runServerPreview().catch(function () {});
      });
    } else if (page === "decisions") {
      currentPageLoader = function () { return loadDecisions(true); };
      const ref = document.getElementById("decisions-refresh");
      const form = document.getElementById("decisions-filter-form");
      const prev = document.getElementById("decisions-prev");
      const next = document.getElementById("decisions-next");
      if (ref) ref.addEventListener("click", function () { loadDecisions(false); });
      if (form) form.addEventListener("submit", function (ev) { ev.preventDefault(); loadDecisions(true); });
      if (prev) prev.addEventListener("click", function () { decisionsOffset = Math.max(0, decisionsOffset - DECISIONS_LIMIT); loadDecisions(false); });
      if (next) next.addEventListener("click", function () { decisionsOffset += DECISIONS_LIMIT; loadDecisions(false); });
    } else if (page === "audit") {
      currentPageLoader = loadAudit;
      const ref = document.getElementById("audit-refresh");
      const form = document.getElementById("audit-filter-form");
      const prune = document.getElementById("audit-prune-btn");
      if (ref) ref.addEventListener("click", loadAudit);
      if (form) form.addEventListener("submit", function (ev) { ev.preventDefault(); loadAudit(); });
      if (prune) prune.addEventListener("click", async function () {
        if (!window.confirm("Prune audit events older than the configured retention period?")) return;
        const res = await apiFetch("/admin/v1/audit/prune", { method: "POST", body: JSON.stringify({}) });
        showBanner("Pruned " + String(res.pruned_count) + " event(s) (retention: " + String(res.retention_days) + " days).", "info", false);
        await loadAudit();
      });
    }
  }

  document.addEventListener("htmx:configRequest", function (evt) {
    const path = evt.detail && evt.detail.path;
    const token = getToken();
    if (token && typeof path === "string" && path.startsWith("/admin/v1/")) {
      evt.detail.headers["Authorization"] = "Bearer " + token;
    }
  });

  document.addEventListener("DOMContentLoaded", function () {
    const page = document.body.getAttribute("data-page") || "overview";
    wirePageEvents(page);

    const modalClose = document.getElementById("modal-close");
    if (modalClose) modalClose.addEventListener("click", closeModal);

    const bannerRefresh = document.getElementById("global-banner-refresh");
    if (bannerRefresh) {
      bannerRefresh.addEventListener("click", function () {
        if (currentPageLoader) currentPageLoader().catch(function () {});
      });
    }

    const signOut = document.getElementById("sign-out-btn");
    if (signOut) {
      signOut.addEventListener("click", function () {
        hideBanner();
        resetToAuthGate("");
      });
    }

    const authForm = document.getElementById("auth-form");
    if (authForm) {
      authForm.addEventListener("submit", async function (ev) {
        ev.preventDefault();
        const input = document.getElementById("admin-token-input");
        const token = input ? input.value.trim() : "";
        if (input) input.value = "";
        if (!token) return;
        setToken(token);
        try {
          await apiFetch("/admin/v1/status");
          hideBanner();
          showAppContent();
          if (currentPageLoader) await currentPageLoader();
        } catch (_err) {
          // Handled by apiFetch.
        }
      });
    }

    if (getToken()) {
      showAppContent();
      if (currentPageLoader) {
        currentPageLoader().catch(function () {});
      }
    } else {
      resetToAuthGate("");
    }
  });
})();
