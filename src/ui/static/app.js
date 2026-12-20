(() => {
  "use strict";

  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const csrfToken = csrfMeta ? csrfMeta.getAttribute("content") || "" : "";

  const toastBanner = document.getElementById("toast-banner");
  let toastTimer = null;

  function showToast(message, isError = false) {
    if (!toastBanner) return;
    toastBanner.textContent = message;
    toastBanner.className = `toast-banner ${isError ? "toast-err" : "toast-ok"}`;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastBanner.classList.add("hidden");
    }, 5000);
  }

  async function apiFetch(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    if (method !== "GET" && method !== "HEAD") {
      headers.set("X-CSRF-Token", csrfToken);
    }
    return fetch(url, {
      ...options,
      method,
      headers,
      credentials: "same-origin",
    });
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let val = bytes;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function formatTimestamp(isoString) {
    if (!isoString) return "—";
    const dt = new Date(isoString);
    if (Number.isNaN(dt.getTime())) return isoString;
    return dt.toLocaleString();
  }

  // --- Tabs ---
  const tabButtons = document.querySelectorAll(".tab-btn");
  const tabPanels = document.querySelectorAll(".tab-panel");

  function switchTab(targetName) {
    tabButtons.forEach((btn) => {
      const active = btn.dataset.tab === targetName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    tabPanels.forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${targetName}`);
    });
    if (targetName === "file-intake") {
      refreshInventory();
    } else if (targetName === "rules-hints") {
      loadRules();
    }
  }

  tabButtons.forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  document.querySelectorAll("[data-goto-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetTab = btn.dataset.gotoTab;
      const targetRule = btn.dataset.gotoRule;
      const targetPreset = btn.dataset.gotoPreset;
      if (targetRule) {
        activeRuleId = targetRule;
        if (ruleCacheBanner) ruleCacheBanner.classList.add("hidden");
      }
      if (targetTab) {
        switchTab(targetTab);
      }
      if (targetPreset) {
        applyPreset(targetPreset);
      }
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  });

  // --- Header Quick Actions ---
  const btnCopyClipboard = document.getElementById("btn-copy-clipboard");
  if (btnCopyClipboard) {
    btnCopyClipboard.addEventListener("click", async () => {
      try {
        const resp = await apiFetch("/api/actions/clipboard", { method: "POST" });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.error || "Failed to copy output to clipboard.", true);
          return;
        }
        showToast(`Copied ${data.copied_rows} rows (with header) from ${data.filename} to clipboard.`);
      } catch (err) {
        showToast(`Clipboard copy failed: ${err.message}`, true);
      }
    });
  }

  const btnQuitServer = document.getElementById("btn-quit-server");
  if (btnQuitServer) {
    btnQuitServer.addEventListener("click", async () => {
      try {
        const resp = await apiFetch("/api/shutdown", { method: "POST" });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.error || "Cannot shut down server right now.", true);
          return;
        }
        const pill = document.getElementById("server-status-pill");
        if (pill) {
          pill.textContent = "Server Stopped";
          pill.className = "status-pill status-idle";
        }
        showToast("Server is shutting down. You may close this tab.");
      } catch (err) {
        showToast(`Shutdown request failed: ${err.message}`, true);
      }
    });
  }

  // --- Control Panel CLI Preview & Presets ---
  const cliPreview = document.getElementById("cli-preview");
  const dateOverrideNote = document.getElementById("date-override-note");

  function getPipelineOptions() {
    const getBool = (id) => Boolean(document.getElementById(id)?.checked);
    const getVal = (id) => (document.getElementById(id)?.value || "").trim();
    return {
      dry_run: getBool("opt-dry-run"),
      since_last_register: getBool("opt-since-last-register"),
      lookback_days: Number.parseInt(getVal("opt-lookback-days") || "0", 10) || 0,
      date_from: getVal("opt-date-from") || null,
      date_to: getVal("opt-date-to") || null,
      no_cache: getBool("opt-no-cache"),
      no_clipboard: getBool("opt-no-clipboard"),
      archive_raw: getBool("opt-archive-raw"),
      abort_on_validation_failure: getBool("opt-abort-validation"),
      keep_last: Number.parseInt(getVal("opt-keep-last") || "3", 10) || 3,
    };
  }

  function updateCliPreview() {
    const opts = getPipelineOptions();
    const parts = ["./run.sh"];
    if (opts.dry_run) parts.push("--dry-run");
    if (opts.since_last_register) parts.push("--since-last-register");
    if (opts.lookback_days > 0) parts.push("--lookback-days", String(opts.lookback_days));
    if (opts.date_from) parts.push("--date-from", opts.date_from);
    if (opts.date_to) parts.push("--date-to", opts.date_to);
    if (opts.no_cache) parts.push("--no-cache");
    if (opts.no_clipboard) parts.push("--no-clipboard");
    if (opts.archive_raw) parts.push("--archive-raw");
    if (opts.abort_on_validation_failure) parts.push("--abort-on-validation-failure");
    if (opts.keep_last !== 3) parts.push("--keep-last", String(opts.keep_last));

    if (cliPreview) cliPreview.textContent = parts.join(" ");
    if (dateOverrideNote) {
      dateOverrideNote.classList.toggle("hidden", !(opts.date_from && opts.since_last_register));
    }
  }

  const pipelineForm = document.getElementById("pipeline-form");
  if (pipelineForm) {
    pipelineForm.addEventListener("input", updateCliPreview);
    pipelineForm.addEventListener("change", updateCliPreview);
  }

  function applyPreset(name) {
    const setCheck = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.checked = val;
    };
    const setVal = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.value = val;
    };

    setCheck("opt-dry-run", false);
    setCheck("opt-since-last-register", false);
    setCheck("opt-no-cache", false);
    setCheck("opt-no-clipboard", false);
    setCheck("opt-archive-raw", false);
    setCheck("opt-abort-validation", false);
    setVal("opt-lookback-days", "0");
    setVal("opt-keep-last", "3");
    setVal("opt-date-from", "");
    setVal("opt-date-to", "");

    if (name === "dry-run-incremental") {
      setCheck("opt-dry-run", true);
      setCheck("opt-since-last-register", true);
      setVal("opt-lookback-days", "3");
    } else if (name === "incremental-run") {
      setCheck("opt-since-last-register", true);
      setVal("opt-lookback-days", "3");
    } else if (name === "full-staged") {
      // All defaults (dry_run=false, since_last_register=false)
    } else if (name === "custom-date-range") {
      const dateFromEl = document.getElementById("opt-date-from");
      if (dateFromEl) dateFromEl.focus();
    }
    updateCliPreview();
  }

  document.querySelectorAll(".preset-card").forEach((card) => {
    card.addEventListener("click", () => applyPreset(card.dataset.preset));
  });

  // --- Live Pipeline / Test Execution & SSE Stream ---
  const btnRunPipeline = document.getElementById("btn-run-pipeline");
  const btnRunTests = document.getElementById("btn-run-tests");
  const jobStatusBadge = document.getElementById("job-status-badge");
  const jobConsole = document.getElementById("job-console");
  const logFilterInput = document.getElementById("log-filter-input");
  const autoscrollToggle = document.getElementById("opt-autoscroll");

  let allLogLines = [];
  let wasJobRunning = false;
  let sseSource = null;

  function classifyLogLine(text) {
    if (text.includes("ERROR") || text.includes("FAILED") || text.includes("Traceback")) {
      return "log-err";
    }
    if (text.includes("[FLAG]") || text.includes("WARNING") || text.includes("[!]")) {
      return "log-warn";
    }
    if (text.includes("[SUCCESS]") || text.includes("Success!") || text.includes("PASSED") || text.includes("[OK]")) {
      return "log-ok";
    }
    if (text.includes("[DRY-RUN]") || text.includes("[PRE-FLIGHT]")) {
      return "log-info-accent";
    }
    if (text.includes("===") && (text.includes("SUMMARY") || text.includes("DIGEST") || text.includes("COVERAGE"))) {
      return "log-heading";
    }
    return "";
  }

  function appendLogLineToDom(text) {
    if (!jobConsole) return;
    const filter = (logFilterInput?.value || "").trim().toLowerCase();
    if (filter && !text.toLowerCase().includes(filter)) return;
    const div = document.createElement("div");
    const cls = classifyLogLine(text);
    div.className = cls ? `log-line ${cls}` : "log-line";
    div.textContent = text;
    jobConsole.appendChild(div);
    if (autoscrollToggle?.checked) {
      jobConsole.scrollTop = jobConsole.scrollHeight;
    }
  }

  function renderFilteredLogs() {
    if (!jobConsole) return;
    jobConsole.textContent = "";
    allLogLines.forEach((line) => appendLogLineToDom(line));
  }

  if (logFilterInput) {
    logFilterInput.addEventListener("input", renderFilteredLogs);
  }

  function updateStageCard(stageName, stageInfo) {
    const el = document.querySelector(`#stage-stepper .step[data-stage="${stageName}"]`);
    if (!el || !stageInfo) return;
    const status = stageInfo.status || "pending";
    el.className = `step stage-${status}`;
    const detailEl = el.querySelector(".step-detail");
    if (detailEl) {
      detailEl.textContent = stageInfo.detail || status;
    }
  }

  function updateJobStatusUi(statusObj) {
    if (!statusObj) return;
    const running = Boolean(statusObj.running);

    if (btnRunPipeline) btnRunPipeline.disabled = running;
    if (btnRunTests) btnRunTests.disabled = running;

    if (jobStatusBadge) {
      if (running) {
        jobStatusBadge.textContent = `Running (${statusObj.job_type || "job"})`;
        jobStatusBadge.className = "status-pill badge-info";
      } else if (statusObj.exit_code === 0) {
        jobStatusBadge.textContent = "Completed (exit 0)";
        jobStatusBadge.className = "status-pill status-ok";
      } else if (statusObj.exit_code !== null && statusObj.exit_code !== undefined) {
        jobStatusBadge.textContent = `Failed (exit ${statusObj.exit_code})`;
        jobStatusBadge.className = "status-pill badge-err";
      } else {
        jobStatusBadge.textContent = "Idle";
        jobStatusBadge.className = "status-pill status-idle";
      }
    }

    if (statusObj.stages) {
      Object.entries(statusObj.stages).forEach(([name, info]) => updateStageCard(name, info));
    }

    if (wasJobRunning && !running) {
      refreshInventory();
      loadRules();
    }
    wasJobRunning = running;
  }

  function connectJobStream() {
    if (sseSource) sseSource.close();
    sseSource = new EventSource("/api/jobs/stream");

    sseSource.addEventListener("status", (evt) => {
      try {
        const data = JSON.parse(evt.data);
        if (data.running && !wasJobRunning) {
          allLogLines = [];
          if (jobConsole) jobConsole.textContent = "";
        }
        updateJobStatusUi(data);
      } catch (_err) {
        // Ignore malformed event
      }
    });

    sseSource.addEventListener("stage", (evt) => {
      try {
        const data = JSON.parse(evt.data);
        updateStageCard(data.stage, data);
      } catch (_err) {
        // Ignore malformed event
      }
    });

    sseSource.addEventListener("log", (evt) => {
      try {
        const data = JSON.parse(evt.data);
        const line = data.line || "";
        allLogLines.push(line);
        appendLogLineToDom(line);
      } catch (_err) {
        // Ignore malformed event
      }
    });
  }

  if (btnRunPipeline) {
    btnRunPipeline.addEventListener("click", async () => {
      try {
        allLogLines = [];
        if (jobConsole) jobConsole.textContent = "";
        const resp = await apiFetch("/api/jobs/pipeline", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(getPipelineOptions()),
        });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.error || "Failed to start pipeline.", true);
          return;
        }
        showToast(`Started pipeline: ${data.cli_preview}`);
      } catch (err) {
        showToast(`Pipeline launch failed: ${err.message}`, true);
      }
    });
  }

  if (btnRunTests) {
    btnRunTests.addEventListener("click", async () => {
      switchTab("control-panel");
      try {
        allLogLines = [];
        if (jobConsole) jobConsole.textContent = "";
        const resp = await apiFetch("/api/jobs/tests", { method: "POST" });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.error || "Failed to start test suite.", true);
          return;
        }
        showToast("Started pytest test suite.");
      } catch (err) {
        showToast(`Test launch failed: ${err.message}`, true);
      }
    });
  }

  // --- Rules & Hints Editor ---
  const ruleTabs = document.querySelectorAll(".rule-tab");
  const ruleTextarea = document.getElementById("rule-editor-textarea");
  const ruleDescription = document.getElementById("rule-description");
  const ruleSaveStatus = document.getElementById("rule-save-status");
  const ruleCacheBanner = document.getElementById("rule-cache-banner");
  const cachedMerchantsPill = document.getElementById("cached-merchants-pill");
  const btnSaveRule = document.getElementById("btn-save-rule");

  let rulesById = {};
  let activeRuleId = "category_hints";

  function renderActiveRule() {
    const rule = rulesById[activeRuleId];
    ruleTabs.forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.ruleId === activeRuleId);
    });
    if (!rule) return;
    if (ruleTextarea) ruleTextarea.value = rule.content || "";
    if (ruleDescription) ruleDescription.textContent = rule.description || "";
    if (ruleSaveStatus) {
      ruleSaveStatus.textContent = `Active rules: ${rule.active_count} · Updated ${formatTimestamp(rule.modified_at)}`;
    }
  }

  async function loadRules() {
    try {
      const resp = await apiFetch("/api/rules");
      if (!resp.ok) return;
      const data = await resp.json();
      rulesById = {};
      (data.rules || []).forEach((r) => {
        rulesById[r.rule_id] = r;
      });
      if (cachedMerchantsPill) {
        cachedMerchantsPill.textContent = `Merchant cache: ${data.cached_merchants_count || 0} entries`;
      }
      renderActiveRule();
    } catch (_err) {
      // Non-fatal
    }
  }

  ruleTabs.forEach((btn) => {
    btn.addEventListener("click", () => {
      activeRuleId = btn.dataset.ruleId;
      if (ruleCacheBanner) ruleCacheBanner.classList.add("hidden");
      renderActiveRule();
    });
  });

  if (btnSaveRule) {
    btnSaveRule.addEventListener("click", async () => {
      const content = ruleTextarea ? ruleTextarea.value : "";
      try {
        const resp = await apiFetch(`/api/rules/${encodeURIComponent(activeRuleId)}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content }),
        });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.error || "Failed to save rule file.", true);
          return;
        }
        if (rulesById[activeRuleId]) {
          rulesById[activeRuleId].content = content;
          rulesById[activeRuleId].active_count = data.active_count;
          rulesById[activeRuleId].modified_at = data.modified_at;
        }
        if (cachedMerchantsPill) {
          cachedMerchantsPill.textContent = `Merchant cache: ${data.cached_merchants_count || 0} entries`;
        }
        if (ruleSaveStatus) {
          ruleSaveStatus.textContent = `Active rules: ${data.active_count} · Saved ${formatTimestamp(data.modified_at)}`;
        }
        if (ruleCacheBanner) {
          ruleCacheBanner.textContent = data.cache_invalidated
            ? "Active rules changed: merchant_cache.json has been invalidated so the next run re-evaluates transactions."
            : "Saved with no active rule changes: merchant_cache.json was preserved.";
          ruleCacheBanner.className = `toast-banner ${data.cache_invalidated ? "toast-err" : "toast-ok"}`;
        }
        showToast(`Saved ${data.filename} (${data.active_count} active rules).`);
      } catch (err) {
        showToast(`Save failed: ${err.message}`, true);
      }
    });
  }

  // --- File Intake & Overwrite Confirmation ---
  const dropZone = document.getElementById("drop-zone");
  const fileInput = document.getElementById("file-input");
  const btnBrowseFiles = document.getElementById("btn-browse-files");
  const uploadResultsList = document.getElementById("upload-results");
  const overwriteDialog = document.getElementById("overwrite-dialog");
  const overwriteDialogTitle = document.getElementById("overwrite-dialog-title");
  const overwriteDialogMessage = document.getElementById("overwrite-dialog-message");

  function confirmOverwrite(conflict) {
    return new Promise((resolve) => {
      if (!overwriteDialog || typeof overwriteDialog.showModal !== "function") {
        resolve(false);
        return;
      }
      overwriteDialogTitle.textContent = `Replace existing ${conflict.target_filename}?`;
      overwriteDialogMessage.textContent =
        `${conflict.detected_source} (${conflict.category}) already exists ` +
        `(${formatBytes(conflict.existing_size_bytes)}, updated ${formatTimestamp(conflict.existing_modified_at)}).`;
      const onClose = () => {
        overwriteDialog.removeEventListener("close", onClose);
        resolve(overwriteDialog.returnValue === "replace");
      };
      overwriteDialog.addEventListener("close", onClose);
      overwriteDialog.showModal();
    });
  }

  function appendUploadResult(filename, statusBadgeText, badgeClass, detailText) {
    if (!uploadResultsList) return;
    const li = document.createElement("li");
    li.className = "upload-result-item";

    const left = document.createElement("div");
    const nameEl = document.createElement("strong");
    nameEl.textContent = filename;
    const detailEl = document.createElement("div");
    detailEl.className = "muted";
    detailEl.textContent = detailText;
    left.appendChild(nameEl);
    left.appendChild(detailEl);

    const badge = document.createElement("span");
    badge.className = `badge ${badgeClass}`;
    badge.textContent = statusBadgeText;

    li.appendChild(left);
    li.appendChild(badge);
    uploadResultsList.prepend(li);
  }

  async function uploadSingleFile(file, allowOverwrite = false) {
    const headers = {
      "Content-Type": "application/octet-stream",
      "X-Upload-Filename": encodeURIComponent(file.name),
    };
    if (allowOverwrite) {
      headers["X-Allow-Overwrite"] = "true";
    }
    const resp = await apiFetch("/api/files/upload", {
      method: "POST",
      headers,
      body: file,
    });
    const data = await resp.json();

    if (resp.status === 409 && !allowOverwrite) {
      const shouldReplace = await confirmOverwrite(data);
      if (shouldReplace) {
        return uploadSingleFile(file, true);
      }
      appendUploadResult(
        file.name,
        "Skipped",
        "badge-warn",
        `Kept existing ${data.category === "raw" ? "data/raw/" : "data/reference/"}${data.target_filename}`
      );
      return;
    }

    if (!resp.ok) {
      appendUploadResult(file.name, `Rejected (${resp.status})`, "badge-err", data.error || "Upload failed");
      return;
    }

    const destPrefix = data.category === "raw" ? "data/raw/" : "data/reference/";
    let actionLabel = "Saved";
    let detailText = `Routed to ${destPrefix}${data.target_filename} (${formatBytes(data.size_bytes)})`;
    if (data.renamed) {
      actionLabel = "Timestamped & Saved";
      detailText = `Filename already existed; saved as ${destPrefix}${data.target_filename} (${formatBytes(data.size_bytes)})`;
    } else if (data.overwritten) {
      actionLabel = "Replaced";
      if (data.backup_filename) {
        detailText += ` · Previous version backed up to data/reference/archive/${data.backup_filename}`;
      }
    }
    appendUploadResult(
      file.name,
      `${data.detected_source} · ${actionLabel}`,
      "badge-ok",
      detailText
    );
  }

  async function handleFileList(files) {
    if (!files || files.length === 0) return;
    for (const file of Array.from(files)) {
      try {
        await uploadSingleFile(file, false);
      } catch (err) {
        appendUploadResult(file.name, "Error", "badge-err", err.message);
      }
    }
    await refreshInventory();
  }

  if (btnBrowseFiles && fileInput) {
    btnBrowseFiles.addEventListener("click", (e) => {
      e.stopPropagation();
      fileInput.click();
    });
    fileInput.addEventListener("change", () => {
      handleFileList(fileInput.files);
      fileInput.value = "";
    });
  }

  if (dropZone && fileInput) {
    dropZone.addEventListener("click", () => fileInput.click());
    dropZone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });
    dropZone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropZone.classList.add("drag-over");
    });
    dropZone.addEventListener("dragleave", () => {
      dropZone.classList.remove("drag-over");
    });
    dropZone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropZone.classList.remove("drag-over");
      if (e.dataTransfer && e.dataTransfer.files) {
        handleFileList(e.dataTransfer.files);
      }
    });
  }

  // --- Live Inventory Rendering ---
  const rawFilesTbody = document.getElementById("raw-files-tbody");
  const refFilesTbody = document.getElementById("reference-files-tbody");
  const archivedPill = document.getElementById("archived-batches-pill");
  const latestSummary = document.getElementById("latest-output-summary");
  const btnRefreshInventory = document.getElementById("btn-refresh-inventory");

  function renderInventory(inv) {
    if (archivedPill) {
      const count = inv.archived_batches_count || 0;
      archivedPill.textContent = `${count} archived ${count === 1 ? "batch" : "batches"}`;
    }

    if (latestSummary) {
      latestSummary.textContent = "";
      const latest = inv.latest_output || {};
      const item = document.createElement("span");
      if (latest.present) {
        item.textContent =
          `${latest.filename}: ${latest.row_count} rows · ${formatBytes(latest.size_bytes)} · ` +
          `Updated ${formatTimestamp(latest.modified_at)}`;
      } else {
        item.className = "muted";
        item.textContent = "No consolidated_ledger_latest.csv generated yet.";
      }
      latestSummary.appendChild(item);
    }

    if (rawFilesTbody) {
      rawFilesTbody.textContent = "";
      const rawFiles = inv.raw_files || [];
      if (rawFiles.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 5;
        td.className = "muted";
        td.textContent = "No CSV files currently staged in data/raw/.";
        tr.appendChild(td);
        rawFilesTbody.appendChild(tr);
      } else {
        rawFiles.forEach((f) => {
          const tr = document.createElement("tr");

          const tdName = document.createElement("td");
          tdName.textContent = f.filename;

          const tdSrc = document.createElement("td");
          const badge = document.createElement("span");
          badge.className = `badge ${f.recognized ? "badge-ok" : "badge-warn"}`;
          badge.textContent = f.detected_source;
          tdSrc.appendChild(badge);

          const tdRows = document.createElement("td");
          tdRows.textContent = f.recognized ? String(f.row_count) : "—";

          const tdSize = document.createElement("td");
          tdSize.textContent = formatBytes(f.size_bytes);

          const tdMod = document.createElement("td");
          tdMod.textContent = formatTimestamp(f.modified_at);

          tr.append(tdName, tdSrc, tdRows, tdSize, tdMod);
          rawFilesTbody.appendChild(tr);
        });
      }
    }

    if (refFilesTbody) {
      refFilesTbody.textContent = "";
      (inv.reference_files || []).forEach((f) => {
        const tr = document.createElement("tr");

        const tdName = document.createElement("td");
        tdName.textContent = f.filename;

        const tdStatus = document.createElement("td");
        const badge = document.createElement("span");
        badge.className = `badge ${f.present ? "badge-ok" : "badge-err"}`;
        badge.textContent = f.present ? "Present" : "Missing";
        tdStatus.appendChild(badge);

        const tdRows = document.createElement("td");
        tdRows.textContent = f.present ? String(f.row_count) : "—";

        const tdCov = document.createElement("td");
        tdCov.textContent = f.coverage_note || "—";

        const tdMod = document.createElement("td");
        tdMod.textContent = formatTimestamp(f.modified_at);

        tr.append(tdName, tdStatus, tdRows, tdCov, tdMod);
        refFilesTbody.appendChild(tr);
      });
    }
  }

  async function refreshInventory() {
    try {
      const resp = await apiFetch("/api/files/inventory");
      if (!resp.ok) return;
      const data = await resp.json();
      renderInventory(data);
    } catch (_err) {
      // Non-fatal on background refresh
    }
  }

  if (btnRefreshInventory) {
    btnRefreshInventory.addEventListener("click", refreshInventory);
  }

  // --- Periodic Heartbeat (30s) ---
  setInterval(() => {
    apiFetch("/api/heartbeat", { method: "POST" }).catch(() => {});
  }, 30000);

  // Initial state
  updateCliPreview();
  refreshInventory();
  loadRules();
  connectJobStream();
})();
