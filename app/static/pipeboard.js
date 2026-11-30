/* PipeBoard lightweight UI helpers for native <dialog>, dynamic trigger vars, toasts, and logs */

(() => {
  function openActiveDialog() {
    const root = document.getElementById("modal-root");
    if (!root) return;
    const dialog = root.querySelector("dialog.pb-dialog");
    if (!dialog) return;

    if (!dialog.open) {
      dialog.showModal();
    }

    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) {
        closeActiveDialog();
      }
    });

    dialog.addEventListener("close", () => {
      root.innerHTML = "";
    });
  }

  function closeActiveDialog() {
    const root = document.getElementById("modal-root");
    if (!root) return;
    const dialog = root.querySelector("dialog.pb-dialog");
    if (dialog && dialog.open) {
      dialog.close();
    } else {
      root.innerHTML = "";
    }
  }

  function showToast(message, type = "info") {
    const container = document.getElementById("toast-root");
    if (!container || !message) return;

    const palette =
      type === "success"
        ? "border-emerald-500/40 bg-emerald-950/90 text-emerald-100"
        : type === "error"
          ? "border-rose-500/40 bg-rose-950/90 text-rose-100"
          : "border-slate-700 bg-slate-900/95 text-slate-100";

    const toast = document.createElement("div");
    toast.className = `pointer-events-auto flex items-center gap-3 rounded-lg border px-4 py-3 text-sm shadow-xl transition-all duration-200 ${palette}`;
    toast.setAttribute("role", "status");
    toast.textContent = message;

    container.appendChild(toast);
    window.setTimeout(() => {
      toast.style.opacity = "0";
      toast.style.transform = "translateY(6px)";
      window.setTimeout(() => toast.remove(), 220);
    }, 4200);
  }

  function buildVariableRow({
    key = "",
    value = "",
    allowedValues = [],
    lockedKey = false,
    index = 0,
    supportsSecured = true,
  }) {
    const row = document.createElement("div");
    row.className = "pb-var-row grid grid-cols-12 items-center gap-2 rounded-lg border border-slate-800 bg-slate-900/60 p-2";

    const keyInput = document.createElement("input");
    keyInput.type = "text";
    keyInput.name = "var_key";
    keyInput.value = key;
    keyInput.placeholder = "KEY";
    keyInput.required = true;
    keyInput.readOnly = lockedKey;
    keyInput.className =
      "col-span-4 rounded-md border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-slate-100 placeholder-slate-500 focus:border-sky-500 focus:outline-none" +
      (lockedKey ? " opacity-85" : "");

    let valueControl;
    if (Array.isArray(allowedValues) && allowedValues.length > 0) {
      valueControl = document.createElement("select");
      valueControl.name = "var_value";
      valueControl.className =
        "col-span-5 rounded-md border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-100 focus:border-sky-500 focus:outline-none";
      for (const optVal of allowedValues) {
        const opt = document.createElement("option");
        opt.value = optVal;
        opt.textContent = optVal;
        if (optVal === value) opt.selected = true;
        valueControl.appendChild(opt);
      }
    } else {
      valueControl = document.createElement("input");
      valueControl.type = "text";
      valueControl.name = "var_value";
      valueControl.value = value ?? "";
      valueControl.placeholder = "Value";
      valueControl.className =
        "col-span-5 rounded-md border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-100 placeholder-slate-500 focus:border-sky-500 focus:outline-none";
    }

    const securedWrap = document.createElement("label");
    securedWrap.className =
      "col-span-2 flex cursor-pointer items-center justify-center gap-1.5 text-xs text-slate-400 select-none";
    const securedInput = document.createElement("input");
    securedInput.type = "checkbox";
    securedInput.name = "var_secured";
    securedInput.value = String(index);
    securedInput.className = "h-3.5 w-3.5 rounded border-slate-600 bg-slate-950 text-sky-500 focus:ring-sky-500";
    securedInput.addEventListener("change", () => {
      if (valueControl.tagName === "INPUT") {
        valueControl.type = securedInput.checked ? "password" : "text";
      }
    });
    const securedText = document.createElement("span");
    securedText.textContent = "Secret";
    securedWrap.append(securedInput, securedText);

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.title = "Remove variable";
    removeBtn.className =
      "col-span-1 flex h-7 w-7 items-center justify-center rounded-md text-slate-400 hover:bg-slate-800 hover:text-rose-400";
    removeBtn.textContent = "×";
    removeBtn.addEventListener("click", () => {
      row.remove();
      reindexVariableCheckboxes();
    });

    if (supportsSecured) {
      row.append(keyInput, valueControl, securedWrap, removeBtn);
    } else {
      valueControl.classList.replace("col-span-5", "col-span-7");
      row.append(keyInput, valueControl, removeBtn);
    }
    return row;
  }

  /**
   * Build a fixed, typed input row for providers whose triggers only accept declared
   * inputs (GitHub Actions workflow_dispatch). Keys are not editable, there is no
   * Secret toggle, and choice/boolean inputs render as selects.
   */
  function buildInputRow(def, index) {
    const name = String(def.name || "");
    const inputType = def.input_type || "string";
    const required = Boolean(def.required);
    const allowedValues = Array.isArray(def.allowed_values) ? def.allowed_values.map(String) : [];
    const defaultValue = def.default == null ? "" : String(def.default);
    const controlId = `trigger-input-${index}`;

    const row = document.createElement("div");
    row.className = "pb-var-row pb-input-row rounded-lg border border-slate-800 bg-slate-900/60 p-2.5";
    row.dataset.inputType = inputType;

    const header = document.createElement("div");
    header.className = "flex items-center justify-between gap-2";

    const label = document.createElement("label");
    label.htmlFor = controlId;
    label.className = "font-mono text-xs text-slate-200";
    label.textContent = name;
    if (required) {
      const star = document.createElement("span");
      star.className = "ml-0.5 text-rose-400";
      star.setAttribute("aria-hidden", "true");
      star.textContent = "*";
      label.appendChild(star);
    }

    const typeTag = document.createElement("span");
    typeTag.className = "rounded bg-slate-800 px-1.5 py-px text-[10px] uppercase tracking-wider text-slate-400";
    typeTag.textContent = required ? `${inputType} · required` : inputType;
    header.append(label, typeTag);

    const keyInput = document.createElement("input");
    keyInput.type = "hidden";
    keyInput.name = "var_key";
    keyInput.value = name;

    let control;
    if (allowedValues.length > 0) {
      // Like GitHub's own "Run workflow" form, fall back to the first option when no default.
      control = document.createElement("select");
      for (const optVal of allowedValues) {
        const opt = document.createElement("option");
        opt.value = optVal;
        opt.textContent = optVal;
        if (optVal === defaultValue) opt.selected = true;
        control.appendChild(opt);
      }
    } else {
      control = document.createElement("input");
      if (inputType === "number") {
        control.type = "number";
        control.step = "any";
        control.placeholder = "Number";
      } else {
        control.type = "text";
        control.placeholder = inputType === "environment" ? "Environment name" : "Value";
      }
      control.value = defaultValue;
    }
    control.id = controlId;
    control.name = "var_value";
    control.required = required;
    control.className =
      "mt-1.5 w-full rounded-md border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-100 placeholder-slate-500 focus:border-sky-500 focus:outline-none";

    row.append(header, keyInput, control);

    if (def.description) {
      const help = document.createElement("p");
      help.id = `${controlId}-help`;
      help.className = "mt-1 text-[11px] text-slate-500";
      help.textContent = String(def.description);
      control.setAttribute("aria-describedby", help.id);
      row.appendChild(help);
    }
    return row;
  }

  function reindexVariableCheckboxes() {
    const list = document.getElementById("trigger-variables-list");
    if (!list) return;
    const rows = list.querySelectorAll(".pb-var-row");
    rows.forEach((row, idx) => {
      const cb = row.querySelector('input[name="var_secured"]');
      if (cb) cb.value = String(idx);
    });
  }

  function renderSelectedPipelineVariables() {
    const section = document.getElementById("trigger-vars-section");
    if (!section) return;
    const select = section.querySelector("#custom-pipeline-select");
    const dataEl = section.querySelector("#custom-vars-data");
    const list = section.querySelector("#trigger-variables-list");
    if (!select || !dataEl || !list) return;

    let map = {};
    try {
      map = JSON.parse(dataEl.textContent || "{}");
    } catch {
      map = {};
    }

    const supportsAdhoc = section.dataset.supportsAdhoc !== "false";
    const supportsSecured = section.dataset.supportsSecured !== "false";
    const selectedName = select.value;
    const defs = selectedName && Array.isArray(map[selectedName]) ? map[selectedName] : [];

    list.innerHTML = "";
    defs.forEach((def, idx) => {
      if (!supportsAdhoc) {
        list.appendChild(buildInputRow(def, idx));
        return;
      }
      list.appendChild(
        buildVariableRow({
          key: def.name || "",
          value: def.default ?? "",
          allowedValues: def.allowed_values || [],
          lockedKey: false,
          index: idx,
          supportsSecured,
        }),
      );
    });

    const emptyNote = section.querySelector("#trigger-variables-empty");
    if (emptyNote) {
      emptyNote.classList.toggle("hidden", supportsAdhoc || !selectedName || defs.length > 0);
    }
  }

  function addCustomVariableRow() {
    const list = document.getElementById("trigger-variables-list");
    if (!list) return;
    const section = document.getElementById("trigger-vars-section");
    if (section && section.dataset.supportsAdhoc === "false") return;
    const supportsSecured = !section || section.dataset.supportsSecured !== "false";
    const idx = list.querySelectorAll(".pb-var-row").length;
    list.appendChild(buildVariableRow({ index: idx, supportsSecured }));
  }

  function autoScrollLogViewer() {
    const viewer = document.getElementById("step-log-pre");
    if (!viewer) return;
    if (viewer.dataset.active === "true") {
      viewer.scrollTop = viewer.scrollHeight;
    }
  }

  async function copyStepLog(button) {
    const viewer = document.getElementById("step-log-pre");
    if (!viewer) return;
    try {
      await navigator.clipboard.writeText(viewer.textContent || "");
      const original = button.textContent;
      button.textContent = "Copied!";
      window.setTimeout(() => {
        button.textContent = original;
      }, 1500);
    } catch {
      showToast("Could not copy log to clipboard.", "error");
    }
  }

  const SELECTED_RUN_CLASSES = ["border-sky-500/40", "bg-sky-500/10"];
  const UNSELECTED_RUN_CLASSES = [
    "border-slate-800",
    "bg-slate-950/60",
    "hover:border-slate-700",
    "hover:bg-slate-800/60",
  ];

  function markSelectedRun(button) {
    document.querySelectorAll("[data-run-button]").forEach((btn) => {
      const selected = btn === button;
      SELECTED_RUN_CLASSES.forEach((cls) => btn.classList.toggle(cls, selected));
      UNSELECTED_RUN_CLASSES.forEach((cls) => btn.classList.toggle(cls, !selected));
      btn.setAttribute("aria-current", selected ? "true" : "false");
    });
  }

  function setPillFilter(inputId, pillAttr, value) {
    const input = document.getElementById(inputId);
    if (!input) return;
    input.value = value;
    document.querySelectorAll(`[${pillAttr}]`).forEach((btn) => {
      const active = btn.getAttribute(pillAttr) === value;
      btn.classList.toggle("bg-sky-500/20", active);
      btn.classList.toggle("text-sky-200", active);
      btn.classList.toggle("ring-1", active);
      btn.classList.toggle("ring-sky-500/40", active);
      btn.classList.toggle("text-slate-400", !active);
      btn.classList.toggle("hover:text-slate-200", !active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
    if (window.htmx) {
      window.htmx.trigger(document.body, "refresh-pipelines");
    }
  }

  /** Enable or disable a Setup/Settings provider card when its "Enable" box changes. */
  function toggleProviderSection(checkbox) {
    const section = document.getElementById(checkbox.getAttribute("aria-controls") || "");
    if (!section) return;
    section.disabled = !checkbox.checked;
    if (!checkbox.checked) {
      // A stale "Connected" result must not suggest the disabled provider is configured.
      section.querySelectorAll("[data-test-result-slot]").forEach((slot) => {
        slot.innerHTML = "";
      });
    }
  }

  /**
   * Match every provider card to its "Enable" box. Browsers restore checkbox state on
   * reload or Back navigation without firing `change`, which would leave a checked
   * provider's fields disabled (or the reverse).
   */
  function syncProviderSections() {
    document.querySelectorAll("input[data-provider-toggle]").forEach(toggleProviderSection);
  }

  /** Show the Atlassian email field only for Basic auth (an Atlassian API token). */
  function syncBitbucketAuthFields() {
    const select = document.getElementById("cfg-bitbucket_auth_type");
    if (!select) return;
    document.querySelectorAll("[data-bitbucket-basic-only]").forEach((el) => {
      el.hidden = select.value === "bearer";
    });
  }

  /** Show or hide the secret input named by the button's aria-controls. */
  function toggleSecretVisibility(button) {
    const input = document.getElementById(button.getAttribute("aria-controls") || "");
    if (!input) return;
    const reveal = input.type === "password";
    input.type = reveal ? "text" : "password";
    const action = reveal ? "Hide" : "Show";
    button.textContent = action;
    // Keep the accessible name in step with the visible text (voice control users say it).
    const label = button.dataset.secretLabel;
    if (label) button.setAttribute("aria-label", `${action} ${label}`);
  }

  function setStatusFilter(value) {
    setPillFilter("filter-status-input", "data-status-pill", value);
  }

  function setProviderFilter(value) {
    setPillFilter("filter-provider-input", "data-provider-pill", value);
  }

  window.PipeBoard = {
    closeActiveDialog,
    renderSelectedPipelineVariables,
    addCustomVariableRow,
    copyStepLog,
    markSelectedRun,
    setStatusFilter,
    setProviderFilter,
    showToast,
    toggleProviderSection,
    syncBitbucketAuthFields,
    toggleSecretVisibility,
  };

  document.body.addEventListener("htmx:afterSwap", (event) => {
    const targetId = event.detail?.target?.id;
    if (targetId === "modal-root") {
      openActiveDialog();
      renderSelectedPipelineVariables();
    } else if (targetId === "trigger-vars-section") {
      renderSelectedPipelineVariables();
    } else if (targetId === "step-log-container") {
      autoScrollLogViewer();
    }
  });

  // htmx 2 does not swap 4xx/5xx responses by default. Trigger failures and Setup/Settings
  // errors return an escaped HTML fragment meant for these slots, so let those swap in
  // (JSON errors, e.g. CSRF or auth failures, still become a toast).
  const ERROR_FRAGMENT_TARGETS = new Set([
    "trigger-form-error",
    "config-form-error",
    "bitbucket-test-result",
    "github-test-result",
  ]);

  document.body.addEventListener("htmx:beforeSwap", (event) => {
    const detail = event.detail || {};
    const xhr = detail.xhr;
    if (!xhr || xhr.status < 400) return;
    const contentType = xhr.getResponseHeader("Content-Type") || "";
    if (ERROR_FRAGMENT_TARGETS.has(detail.target?.id) && contentType.includes("text/html")) {
      detail.shouldSwap = true;
      detail.isError = false;
    }
  });

  function errorMessageFromResponse(xhr) {
    const fallback = `Request failed (HTTP ${xhr.status}).`;
    const contentType = xhr.getResponseHeader("Content-Type") || "";
    if (!contentType.includes("application/json")) return fallback;
    try {
      const body = JSON.parse(xhr.responseText || "{}");
      if (typeof body.detail === "string" && body.detail) return body.detail;
      if (Array.isArray(body.detail) && body.detail[0]?.msg) return String(body.detail[0].msg);
    } catch {
      /* fall through */
    }
    return fallback;
  }

  // Surface errors from user-initiated requests (sync, re-run, trigger, opening modals)
  // instead of failing silently. Background polling is skipped to avoid toast spam.
  document.body.addEventListener("htmx:responseError", (event) => {
    const detail = event.detail || {};
    const xhr = detail.xhr;
    if (!xhr) return;
    const trigger = detail.elt?.getAttribute?.("hx-trigger") || "";
    if (trigger.includes("every")) return;
    showToast(errorMessageFromResponse(xhr), "error");
  });

  /**
   * Clear the Setup/Settings form-level alert once the user acts on it (PB-048): editing a
   * field, toggling a provider, or running Test Connection. Otherwise an error such as "At
   * least one CI provider" stays on screen after it has been fixed. The form's own submit
   * is left alone: its response replaces the slot anyway.
   */
  function clearConfigFormError(event) {
    const source = event.target;
    if (!source || source.id === "config-form" || !source.closest?.("#config-form")) return;
    const slot = document.getElementById("config-form-error");
    if (slot && slot.hasChildNodes()) slot.replaceChildren();
  }

  document.body.addEventListener("input", clearConfigFormError);
  document.body.addEventListener("change", clearConfigFormError);
  document.body.addEventListener("htmx:beforeRequest", clearConfigFormError);

  window.addEventListener("pageshow", () => {
    syncProviderSections();
    syncBitbucketAuthFields(); // browsers restore a changed <select> without `change`
  });

  document.body.addEventListener("close-modal", () => {
    closeActiveDialog();
  });

  document.body.addEventListener("show-toast", (event) => {
    const detail = event.detail || {};
    showToast(detail.message || "Done", detail.type || "info");
  });
})();
