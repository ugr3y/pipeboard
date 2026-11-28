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

  function buildVariableRow({ key = "", value = "", allowedValues = [], lockedKey = false, index = 0 }) {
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

    row.append(keyInput, valueControl, securedWrap, removeBtn);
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

    const selectedName = select.value;
    const defs = selectedName && Array.isArray(map[selectedName]) ? map[selectedName] : [];

    list.innerHTML = "";
    defs.forEach((def, idx) => {
      list.appendChild(
        buildVariableRow({
          key: def.name || "",
          value: def.default ?? "",
          allowedValues: def.allowed_values || [],
          lockedKey: false,
          index: idx,
        }),
      );
    });
  }

  function addCustomVariableRow() {
    const list = document.getElementById("trigger-variables-list");
    if (!list) return;
    const idx = list.querySelectorAll(".pb-var-row").length;
    list.appendChild(buildVariableRow({ index: idx }));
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

  function setStatusFilter(value) {
    const input = document.getElementById("filter-status-input");
    if (!input) return;
    input.value = value;
    document.querySelectorAll("[data-status-pill]").forEach((btn) => {
      const active = btn.dataset.statusPill === value;
      btn.classList.toggle("bg-sky-500/20", active);
      btn.classList.toggle("text-sky-200", active);
      btn.classList.toggle("ring-1", active);
      btn.classList.toggle("ring-sky-500/40", active);
      btn.classList.toggle("text-slate-400", !active);
      btn.classList.toggle("hover:text-slate-200", !active);
    });
    if (window.htmx) {
      window.htmx.trigger(document.body, "refresh-pipelines");
    }
  }

  window.PipeBoard = {
    closeActiveDialog,
    renderSelectedPipelineVariables,
    addCustomVariableRow,
    copyStepLog,
    setStatusFilter,
    showToast,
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

  document.body.addEventListener("close-modal", () => {
    closeActiveDialog();
  });

  document.body.addEventListener("show-toast", (event) => {
    const detail = event.detail || {};
    showToast(detail.message || "Done", detail.type || "info");
  });
})();
