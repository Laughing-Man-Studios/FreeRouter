"use strict";

(function () {
  const TOKEN_STORAGE_KEY = "free_router_admin_token";
  let currentRevision = null;
  let currentPageLoader = null;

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

  function showBanner(message, kind, withRefresh) {
    const banner = document.getElementById("global-banner");
    const textNode = document.getElementById("global-banner-text");
    const refreshBtn = document.getElementById("global-banner-refresh");
    if (!banner || !textNode || !refreshBtn) return;
    banner.className = "banner " + (kind || "info");
    textNode.textContent = message;
    if (withRefresh) {
      refreshBtn.classList.remove("hidden");
    } else {
      refreshBtn.classList.add("hidden");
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

  function resetToAuthGate(message) {
    setToken("");
    currentRevision = null;
    const badge = document.getElementById("nav-revision");
    if (badge) badge.textContent = "";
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
          true
        );
      } else if (resp.status === 409) {
        showBanner(
          "Configuration conflict (" + errCode + "): " + errMsg + " Refresh to load the latest revision.",
          "warn",
          true
        );
      } else if (!opts.quiet) {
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
        const fill = el("div", { className: "chart-bar-fill" });
        fill.setAttribute("data-pct", String(Math.round((count / maxCount) * 100)));
        outcomesEl.appendChild(el("div", { className: "chart-row" }, [
          el("span", { className: "chart-label mono", text: k }),
          el("div", { className: "chart-bar-wrap" }, fill),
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
        m.dimensions.forEach(function (d) {
          dimBox.appendChild(el("div", { className: "inline-actions" }, [
            el("span", { className: "mono", text: d.resource + " limit " + d.limit + " / " + d.window_seconds + "s (" + d.reset + ")" }),
            badge(d.provenance || "placeholder", d.provenance === "placeholder" ? "warn" : "ok"),
          ]));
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
  async function loadProviders() {
    hideBanner();
    const [providersResp, modelsResp] = await Promise.all([
      apiFetch("/admin/v1/providers"),
      apiFetch("/admin/v1/models"),
    ]);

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
            // Banner already displayed.
          }
        },
      });
      return [
        p.provider,
        badge(p.enabled ? "enabled" : "disabled", p.enabled ? "ok" : "warn"),
        p.key_cap !== null && p.key_cap !== undefined ? String(p.key_cap) : "default (2)",
        (p.models || []).join(", ") || "—",
        String(p.managed_key_count || 0),
        btn,
      ];
    });
    pTable.appendChild(makeTable(["Provider", "Status", "Key Cap", "Models", "Managed Keys", "Actions"], pRows));

    const tplStatus = document.getElementById("templates-status");
    const tplTable = document.getElementById("templates-table");
    clearNode(tplTable);
    try {
      const tplResp = await apiFetch("/admin/v1/provider-templates", { quiet: true });
      tplStatus.textContent = "Template catalog available.";
      const tRows = (tplResp.templates || []).map(function (t) {
        return [t.name, t.protocol, badge(t.status || "draft", t.status === "validated" ? "ok" : "warn")];
      });
      tplTable.appendChild(makeTable(["Template", "Protocol", "Status"], tRows));
    } catch (err) {
      if (err && err.status === 404) {
        tplStatus.textContent = "Template catalog and health-check runner endpoints are not active yet (delivered in Issue #33).";
      } else {
        tplStatus.textContent = "Template catalog unavailable.";
      }
    }

    const mTable = document.getElementById("models-table");
    clearNode(mTable);
    const mRows = (modelsResp.models || []).map(function (m) {
      const actions = el("div", { className: "inline-actions" });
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
        String(m.cooldown_seconds) + "s",
        actions,
      ];
    });
    mTable.appendChild(makeTable(["Model ID", "Provider", "Provider Model ID", "Source", "Cooldown", "Actions"], mRows));
  }

  // -------------------------------------------------------------------------
  // Quotas & Cooldowns
  // -------------------------------------------------------------------------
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

    const mTable = document.getElementById("model-quotas-table");
    clearNode(mTable);
    const mRows = (quotas.models || []).map(function (m) {
      const dimText = (m.dimensions || []).map(function (d) {
        return d.resource + ":" + d.limit + "/" + d.window_seconds + "s(" + d.reset + ")";
      }).join(", ") || "none";
      return [m.id, m.provider, dimText];
    });
    mTable.appendChild(makeTable(["Model", "Provider", "Dimensions"], mRows));
  }

  // -------------------------------------------------------------------------
  // Routing Policy Editor (Server-side Preview ONLY — zero JS scoring math)
  // -------------------------------------------------------------------------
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
      return [modelId, (fbMap[modelId] || []).join(", ") || "—"];
    });
    fbTable.appendChild(makeTable(["Model", "Fallbacks"], fbRows));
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
    out.appendChild(el("p", null, [
      el("strong", { text: "Selected: " }),
      el("code", { text: data.selected || "none (all excluded)" }),
      el("span", { className: "muted", text: "  Normalized weights: quality=" + Number(nw.quality || 0).toFixed(3) + ", tool_support=" + Number(nw.tool_support || 0).toFixed(3) + ", latency=" + Number(nw.latency || 0).toFixed(3) }),
    ]));

    const candRows = (data.candidates || []).map(function (c) {
      const obs = c.observed || {};
      return [
        c.model,
        String(c.score),
        JSON.stringify(c.contributions || {}),
        (obs.latency_source || "prior") + " (" + String(obs.latency_ms) + "ms, rel=" + String(obs.reliability) + ")",
      ];
    });
    out.appendChild(el("h3", { text: "Ranked Candidates" }));
    out.appendChild(makeTable(["Model", "Score", "Contributions", "Observed"], candRows));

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
          c.contributions ? JSON.stringify(c.contributions) : missingNote,
          c.observed ? JSON.stringify(c.observed) : missingNote,
        ];
      });
      body.appendChild(makeTable(["Model", "Score", "Contributions", "Observed"], cRows));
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
      ["action", "aud-action"],
      ["outcome", "aud-outcome"],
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
        item.action,
        item.resource_type + ":" + item.resource_id,
        badge(item.outcome, item.outcome === "success" ? "ok" : "warn"),
        item.reason_code || "—",
        el("code", { text: item.correlation_id }),
      ];
    });
    table.appendChild(makeTable(["Occurred At", "Action", "Resource", "Outcome", "Reason", "Correlation ID"], rows));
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
      if (ref) ref.addEventListener("click", loadProviders);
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
