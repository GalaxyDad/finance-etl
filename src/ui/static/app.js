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
      loadCacheEntries();
    } else if (targetName === "review-diff") {
      loadReviewWorkbench();
      loadRunDiff();
      loadRunHistory();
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
      sync_cache_from_register: getBool("opt-sync-cache"),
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
    if (opts.sync_cache_from_register) parts.push("--sync-cache-from-register");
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
    setCheck("opt-sync-cache", false);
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
      loadCacheEntries();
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
    if (data.is_zip && Array.isArray(data.extracted_files)) {
      actionLabel = data.overwritten ? "Extracted & Replaced" : "Extracted & Saved";
      detailText = data.extracted_files
        .map((item) => {
          const base = `${item.target_filename} (${formatBytes(item.size_bytes)})`;
          return item.backup_filename ? `${base} [backed up]` : base;
        })
        .join(" · ");
    } else if (data.renamed) {
      actionLabel = "Timestamped & Saved";
      detailText = `Filename already existed; saved as ${destPrefix}${data.target_filename} (${formatBytes(data.size_bytes)})`;
    } else if (data.overwritten) {
      actionLabel = "Replaced";
      if (data.backup_filename) {
        detailText += ` · Previous version backed up to data/reference/archive/${data.backup_filename}`;
      }
    }
    if (Number.isFinite(data.register_drift_count) && data.register_drift_count > 0) {
      detailText += ` · Detected ${data.register_drift_count} register-vs-cache difference(s) (click "Sync from Register" in Rules & Hints).`;
      showToast(`Register uploaded: ${data.register_drift_count} cache drift item(s) detected.`);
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
  const btnArchiveUnrecognized = document.getElementById("btn-archive-unrecognized");
  const coverageStrip = document.getElementById("coverage-strip");
  let lastRawFiles = [];

  function renderCoverageStrip(coverage) {
    if (!coverageStrip) return;
    coverageStrip.textContent = "";
    const accounts = coverage?.accounts || [];
    if (accounts.length === 0) {
      const span = document.createElement("span");
      span.className = "muted";
      span.textContent = "No account coverage data yet.";
      coverageStrip.appendChild(span);
      return;
    }
    accounts.forEach((acc) => {
      const pill = document.createElement("span");
      const cls = acc.status === "ok" ? "badge-ok" : acc.status === "stale" ? "badge-warn" : "badge-err";
      pill.className = `badge ${cls}`;
      pill.title = acc.note || "";
      const label = acc.status === "missing"
        ? `${acc.account}: missing`
        : acc.status === "stale"
          ? `${acc.account}: stale (${acc.lag_days}d)`
          : `${acc.account}: ${acc.count} rows (${acc.max_date || "—"})`;
      pill.textContent = label;
      coverageStrip.appendChild(pill);
    });
  }

  async function archiveRawFilenames(filenames) {
    if (!filenames || filenames.length === 0) return;
    try {
      const resp = await apiFetch("/api/files/raw/archive", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ filenames }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showToast(data.error || "Failed to archive raw file(s).", true);
        return;
      }
      showToast(`Archived ${data.archived.length} file(s) to data/raw/archive/${data.batch_name}/.`);
      await refreshInventory();
    } catch (err) {
      showToast(`Archive failed: ${err.message}`, true);
    }
  }

  if (btnArchiveUnrecognized) {
    btnArchiveUnrecognized.addEventListener("click", () => {
      const unrecognized = lastRawFiles.filter((f) => !f.recognized).map((f) => f.filename);
      if (unrecognized.length === 0) {
        showToast("No unrecognized CSV files to archive.");
        return;
      }
      archiveRawFilenames(unrecognized);
    });
  }

  function renderInventory(inv) {
    lastRawFiles = inv.raw_files || [];
    renderCoverageStrip(inv.account_coverage);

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
        td.colSpan = 6;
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

          const tdAct = document.createElement("td");
          const archBtn = document.createElement("button");
          archBtn.type = "button";
          archBtn.className = "btn btn-secondary btn-sm";
          archBtn.textContent = "Archive";
          archBtn.addEventListener("click", () => archiveRawFilenames([f.filename]));
          tdAct.appendChild(archBtn);

          tr.append(tdName, tdSrc, tdRows, tdSize, tdMod, tdAct);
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

  // --- Merchant Cache Inspector ---
  const cacheSearchInput = document.getElementById("cache-search-input");
  const cacheLockedOnly = document.getElementById("cache-locked-only");
  const cacheLockedPill = document.getElementById("cache-locked-pill");
  const cacheInspectorTbody = document.getElementById("cache-inspector-tbody");
  const btnRefreshCache = document.getElementById("btn-refresh-cache");
  const btnSyncCacheRegister = document.getElementById("btn-sync-cache-register");

  function renderCacheEntries(data) {
    if (cacheLockedPill) {
      cacheLockedPill.textContent = `${data.locked_count || 0} locked / ${data.total_count || 0} total`;
    }
    if (cachedMerchantsPill) {
      cachedMerchantsPill.textContent = `Merchant cache: ${data.total_count || 0} entries`;
    }
    if (!cacheInspectorTbody) return;
    cacheInspectorTbody.textContent = "";
    const entries = data.entries || [];
    const allowedCats = data.allowed_categories || [];

    if (entries.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "muted";
      td.textContent = "No matching cache entries.";
      tr.appendChild(td);
      cacheInspectorTbody.appendChild(tr);
      return;
    }

    entries.slice(0, 200).forEach((entry) => {
      const tr = document.createElement("tr");

      const tdMerch = document.createElement("td");
      tdMerch.textContent = entry.merchant;

      const tdDir = document.createElement("td");
      const dirBadge = document.createElement("span");
      dirBadge.className = "badge badge-neutral";
      dirBadge.textContent = entry.direction;
      tdDir.appendChild(dirBadge);

      const tdCat = document.createElement("td");
      const catSelect = document.createElement("select");
      catSelect.className = "cell-select";
      const opts = allowedCats.includes(entry.category) ? allowedCats : [entry.category, ...allowedCats];
      opts.forEach((cat) => {
        const opt = document.createElement("option");
        opt.value = cat;
        opt.textContent = cat;
        if (cat === entry.category) opt.selected = true;
        catSelect.appendChild(opt);
      });
      tdCat.appendChild(catSelect);

      const tdFilter = document.createElement("td");
      const filterSelect = document.createElement("select");
      filterSelect.className = "cell-select";
      ["No", "Yes"].forEach((val) => {
        const opt = document.createElement("option");
        opt.value = val;
        opt.textContent = val;
        if (val === entry.suggested_filter) opt.selected = true;
        filterSelect.appendChild(opt);
      });
      tdFilter.appendChild(filterSelect);

      const tdSrc = document.createElement("td");
      const srcBadge = document.createElement("span");
      srcBadge.className = `badge ${entry.locked ? "badge-info" : "badge-neutral"}`;
      srcBadge.textContent = entry.locked ? `${entry.source} · locked` : entry.source;
      tdSrc.appendChild(srcBadge);

      const tdAct = document.createElement("td");
      const actions = document.createElement("div");
      actions.className = "inline-actions";

      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "btn btn-secondary btn-sm";
      saveBtn.textContent = "Lock & Save";
      saveBtn.addEventListener("click", async () => {
        try {
          const resp = await apiFetch("/api/cache/entry", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              key: entry.key,
              category: catSelect.value,
              suggested_filter: filterSelect.value,
              filter_reason: filterSelect.value === "Yes" ? (entry.filter_reason || "Manual override") : "",
              locked: true,
            }),
          });
          const res = await resp.json();
          if (!resp.ok) {
            showToast(res.error || "Failed to update cache entry.", true);
            return;
          }
          showToast(`Locked cache override for ${entry.merchant}.`);
          loadCacheEntries();
        } catch (err) {
          showToast(`Cache update failed: ${err.message}`, true);
        }
      });

      const evictBtn = document.createElement("button");
      evictBtn.type = "button";
      evictBtn.className = "btn btn-danger-outline btn-sm";
      evictBtn.textContent = "Evict";
      evictBtn.addEventListener("click", async () => {
        try {
          const resp = await apiFetch("/api/cache/evict", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ key: entry.key }),
          });
          const res = await resp.json();
          if (!resp.ok) {
            showToast(res.error || "Failed to evict cache entry.", true);
            return;
          }
          showToast(`Evicted ${entry.merchant} from cache.`);
          loadCacheEntries();
        } catch (err) {
          showToast(`Evict failed: ${err.message}`, true);
        }
      });

      actions.append(saveBtn, evictBtn);
      tdAct.appendChild(actions);

      tr.append(tdMerch, tdDir, tdCat, tdFilter, tdSrc, tdAct);
      cacheInspectorTbody.appendChild(tr);
    });
  }

  async function loadCacheEntries() {
    try {
      const q = encodeURIComponent((cacheSearchInput?.value || "").trim());
      const locked = cacheLockedOnly?.checked ? "1" : "0";
      const resp = await apiFetch(`/api/cache?q=${q}&locked=${locked}`);
      if (!resp.ok) return;
      renderCacheEntries(await resp.json());
    } catch (_err) {
      // Non-fatal
    }
  }

  if (cacheSearchInput) cacheSearchInput.addEventListener("input", loadCacheEntries);
  if (cacheLockedOnly) cacheLockedOnly.addEventListener("change", loadCacheEntries);
  if (btnRefreshCache) btnRefreshCache.addEventListener("click", loadCacheEntries);
  if (btnSyncCacheRegister) {
    btnSyncCacheRegister.addEventListener("click", async () => {
      try {
        const resp = await apiFetch("/api/cache/sync-register", { method: "POST" });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.error || "Register sync failed.", true);
          return;
        }
        showToast(`Synced ${data.updated_count} cache entry(ies) from Mike Transaction Register.`);
        loadCacheEntries();
      } catch (err) {
        showToast(`Register sync failed: ${err.message}`, true);
      }
    });
  }

  // --- Pre-Paste Review Workbench & Run Diff ---
  const reviewSummaryStrip = document.getElementById("review-summary-strip");
  const reviewTbody = document.getElementById("review-tbody");
  const reviewSearchInput = document.getElementById("review-search-input");
  const optPinEditsCache = document.getElementById("opt-pin-edits-cache");
  const btnRefreshReview = document.getElementById("btn-refresh-review");
  const btnSaveReview = document.getElementById("btn-save-review");
  const btnCopyReviewedAll = document.getElementById("btn-copy-reviewed-all");
  const btnCopyReviewedUnfiltered = document.getElementById("btn-copy-reviewed-unfiltered");
  const btnRefreshDiff = document.getElementById("btn-refresh-diff");
  const runDiffSummary = document.getElementById("run-diff-summary");
  const runDiffTables = document.getElementById("run-diff-tables");
  const diffCategoryTbody = document.getElementById("diff-category-tbody");
  const diffFilterTbody = document.getElementById("diff-filter-tbody");
  const runHistoryTbody = document.getElementById("run-history-tbody");

  let reviewData = { rows: [], allowed_categories: [], summary: {} };
  let activeReviewFilter = "needs-review";
  let pendingReviewEdits = new Map();

  function renderReviewSummary() {
    if (!reviewSummaryStrip) return;
    reviewSummaryStrip.textContent = "";
    const s = reviewData.summary || {};
    const items = [
      [`Total: ${s.total || 0}`, "badge-neutral"],
      [`Flagged: ${s.flagged || 0}`, (s.flagged || 0) > 0 ? "badge-warn" : "badge-ok"],
      [`Uncategorized: ${s.uncategorized || 0}`, (s.uncategorized || 0) > 0 ? "badge-err" : "badge-ok"],
      [`Soft-Filtered: ${s.soft_filtered || 0}`, "badge-info"],
      [`Unexpanded Amazon: ${s.unexpanded_amazon || 0}`, (s.unexpanded_amazon || 0) > 0 ? "badge-warn" : "badge-ok"],
    ];
    if (pendingReviewEdits.size > 0) {
      items.push([`${pendingReviewEdits.size} unsaved edit(s)`, "badge-warn"]);
    }
    items.forEach(([text, cls]) => {
      const span = document.createElement("span");
      span.className = `badge ${cls}`;
      span.textContent = text;
      reviewSummaryStrip.appendChild(span);
    });
  }

  function renderReviewTable() {
    renderReviewSummary();
    if (!reviewTbody) return;
    reviewTbody.textContent = "";
    if (!reviewData.present) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "muted";
      td.textContent = "No consolidated_ledger_latest.csv generated yet. Run the pipeline first.";
      tr.appendChild(td);
      reviewTbody.appendChild(tr);
      return;
    }

    const q = (reviewSearchInput?.value || "").trim().toLowerCase();
    const rows = (reviewData.rows || []).filter((r) => {
      const f = r._flags || {};
      if (activeReviewFilter === "needs-review" && !(f.flagged || f.uncategorized || f.unexpanded_amazon)) return false;
      if (activeReviewFilter === "soft-filtered" && !f.soft_filtered) return false;
      if (activeReviewFilter === "unexpanded-amazon" && !f.unexpanded_amazon) return false;
      if (q) {
        const hay = `${r.Date} ${r["Transaction Details"]} ${r.Category} ${r.Account} ${r["Filter Reason"]} ${r["LLM Categorization Flag"]}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (rows.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 8;
      td.className = "muted";
      td.textContent = "No rows match this filter.";
      tr.appendChild(td);
      reviewTbody.appendChild(tr);
      return;
    }

    const allowedCats = reviewData.allowed_categories || [];
    rows.slice(0, 300).forEach((row) => {
      const idx = row._row_idx;
      const edit = pendingReviewEdits.get(idx) || {};
      const tr = document.createElement("tr");
      if (pendingReviewEdits.has(idx)) tr.classList.add("row-dirty");

      const tdDate = document.createElement("td");
      tdDate.textContent = row.Date;

      const tdDesc = document.createElement("td");
      tdDesc.textContent = row["Transaction Details"];

      const tdAmt = document.createElement("td");
      const amtNum = Number.parseFloat(row.Amount);
      tdAmt.className = Number.isFinite(amtNum) && amtNum < 0 ? "amount-neg" : "amount-pos";
      tdAmt.textContent = Number.isFinite(amtNum) ? `$${amtNum.toFixed(2)}` : row.Amount;

      const tdAcc = document.createElement("td");
      tdAcc.textContent = row.Account;

      const curCat = edit.Category !== undefined ? edit.Category : row.Category;
      const curFilter = edit["Suggested Filter"] !== undefined ? edit["Suggested Filter"] : row["Suggested Filter"];
      const curReason = edit["Filter Reason"] !== undefined ? edit["Filter Reason"] : row["Filter Reason"];

      const tdCat = document.createElement("td");
      const catSel = document.createElement("select");
      catSel.className = "cell-select";
      const catOpts = Array.from(new Set([curCat, "UNCATEGORIZED", ...allowedCats].filter(Boolean)));
      catOpts.forEach((c) => {
        const opt = document.createElement("option");
        opt.value = c;
        opt.textContent = c;
        if (c === curCat) opt.selected = true;
        catSel.appendChild(opt);
      });
      catSel.addEventListener("change", () => {
        const prev = pendingReviewEdits.get(idx) || { row_idx: idx };
        pendingReviewEdits.set(idx, { ...prev, Category: catSel.value });
        tr.classList.add("row-dirty");
        renderReviewSummary();
      });
      tdCat.appendChild(catSel);

      const tdFilt = document.createElement("td");
      const filtSel = document.createElement("select");
      filtSel.className = "cell-select";
      ["No", "Yes"].forEach((v) => {
        const opt = document.createElement("option");
        opt.value = v;
        opt.textContent = v;
        if (v === curFilter) opt.selected = true;
        filtSel.appendChild(opt);
      });
      filtSel.addEventListener("change", () => {
        const prev = pendingReviewEdits.get(idx) || { row_idx: idx };
        pendingReviewEdits.set(idx, { ...prev, "Suggested Filter": filtSel.value });
        tr.classList.add("row-dirty");
        renderReviewSummary();
      });
      tdFilt.appendChild(filtSel);

      const tdReason = document.createElement("td");
      const reasonInput = document.createElement("input");
      reasonInput.type = "text";
      reasonInput.className = "cell-input";
      reasonInput.value = curReason;
      reasonInput.addEventListener("input", () => {
        const prev = pendingReviewEdits.get(idx) || { row_idx: idx };
        pendingReviewEdits.set(idx, { ...prev, "Filter Reason": reasonInput.value });
        tr.classList.add("row-dirty");
        renderReviewSummary();
      });
      tdReason.appendChild(reasonInput);

      const tdFlag = document.createElement("td");
      tdFlag.textContent = row["LLM Categorization Flag"] || row.Note || "—";

      tr.append(tdDate, tdDesc, tdAmt, tdAcc, tdCat, tdFilt, tdReason, tdFlag);
      reviewTbody.appendChild(tr);
    });
  }

  async function loadReviewWorkbench() {
    try {
      const resp = await apiFetch("/api/output/latest");
      if (!resp.ok) return;
      reviewData = await resp.json();
      pendingReviewEdits.clear();
      renderReviewTable();
    } catch (_err) {
      // Non-fatal
    }
  }

  document.querySelectorAll("[data-review-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeReviewFilter = btn.dataset.reviewFilter;
      document.querySelectorAll("[data-review-filter]").forEach((b) => {
        b.classList.toggle("active", b === btn);
      });
      renderReviewTable();
    });
  });

  if (reviewSearchInput) reviewSearchInput.addEventListener("input", renderReviewTable);
  if (btnRefreshReview) btnRefreshReview.addEventListener("click", loadReviewWorkbench);

  if (btnSaveReview) {
    btnSaveReview.addEventListener("click", async () => {
      if (pendingReviewEdits.size === 0) {
        showToast("No unsaved review edits.");
        return;
      }
      const updates = Array.from(pendingReviewEdits.values());
      const pinToCache = Boolean(optPinEditsCache?.checked);
      try {
        const resp = await apiFetch("/api/output/latest", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ updates, pin_to_cache: pinToCache }),
        });
        const data = await resp.json();
        if (!resp.ok) {
          showToast(data.error || "Failed to save review edits.", true);
          return;
        }
        showToast(`Saved ${data.updated_count} row edit(s)${data.pinned_count ? ` (pinned ${data.pinned_count} to cache)` : ""}.`);
        await loadReviewWorkbench();
        loadCacheEntries();
      } catch (err) {
        showToast(`Save failed: ${err.message}`, true);
      }
    });
  }

  async function copyClipboardFiltered(excludeFiltered) {
    try {
      const resp = await apiFetch("/api/actions/clipboard", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ exclude_filtered: excludeFiltered }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showToast(data.error || "Clipboard copy failed.", true);
        return;
      }
      const suffix = excludeFiltered ? " (unfiltered only)" : "";
      showToast(`Copied ${data.copied_rows} rows${suffix} from ${data.filename}.`);
    } catch (err) {
      showToast(`Clipboard copy failed: ${err.message}`, true);
    }
  }

  if (btnCopyReviewedAll) btnCopyReviewedAll.addEventListener("click", () => copyClipboardFiltered(false));
  if (btnCopyReviewedUnfiltered) btnCopyReviewedUnfiltered.addEventListener("click", () => copyClipboardFiltered(true));

  async function loadRunDiff() {
    try {
      const resp = await apiFetch("/api/runs/diff");
      if (!resp.ok) return;
      const diff = await resp.json();
      if (!runDiffSummary || !runDiffTables) return;
      if (!diff.available) {
        runDiffSummary.textContent = diff.message || "Diff unavailable.";
        runDiffTables.classList.add("hidden");
        return;
      }
      runDiffSummary.textContent =
        `${diff.previous_file} -> ${diff.current_file}: +${diff.added_count} added, -${diff.removed_count} removed, ` +
        `${diff.category_changes_count} category change(s), ${diff.filter_changes_count} filter change(s).`;

      if (diffCategoryTbody) {
        diffCategoryTbody.textContent = "";
        (diff.category_changes || []).forEach((ch) => {
          const tr = document.createElement("tr");
          [ch.date, ch.merchant, ch.amount, ch.previous, ch.current].forEach((val) => {
            const td = document.createElement("td");
            td.textContent = val;
            tr.appendChild(td);
          });
          diffCategoryTbody.appendChild(tr);
        });
      }
      if (diffFilterTbody) {
        diffFilterTbody.textContent = "";
        (diff.filter_changes || []).forEach((ch) => {
          const tr = document.createElement("tr");
          [ch.date, ch.merchant, ch.amount, ch.previous, ch.current, ch.reason || ""].forEach((val) => {
            const td = document.createElement("td");
            td.textContent = val;
            tr.appendChild(td);
          });
          diffFilterTbody.appendChild(tr);
        });
      }
      runDiffTables.classList.toggle("hidden", (diff.category_changes_count + diff.filter_changes_count) === 0);
    } catch (_err) {
      // Non-fatal
    }
  }

  if (btnRefreshDiff) btnRefreshDiff.addEventListener("click", loadRunDiff);

  async function loadRunHistory() {
    try {
      const resp = await apiFetch("/api/runs/history?limit=15");
      if (!resp.ok) return;
      const data = await resp.json();
      if (!runHistoryTbody) return;
      runHistoryTbody.textContent = "";
      const runs = data.runs || [];
      if (runs.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 5;
        td.className = "muted";
        td.textContent = "No pipeline runs recorded yet.";
        tr.appendChild(td);
        runHistoryTbody.appendChild(tr);
        return;
      }
      runs.forEach((run) => {
        const tr = document.createElement("tr");
        const tdTs = document.createElement("td");
        tdTs.textContent = run.timestamp || "—";
        const tdRows = document.createElement("td");
        tdRows.textContent = String(run.total_output_rows ?? "—");
        const tdCache = document.createElement("td");
        tdCache.textContent = `${run.cache_hits ?? 0} / ${run.cache_misses ?? 0}`;
        const tdVal = document.createElement("td");
        const valBadge = document.createElement("span");
        valBadge.className = `badge ${run.validation_passed ? "badge-ok" : "badge-warn"}`;
        valBadge.textContent = run.validation_passed ? "Passed" : "Warnings";
        tdVal.appendChild(valBadge);
        const tdFile = document.createElement("td");
        tdFile.textContent = run.output_filename || "—";
        tr.append(tdTs, tdRows, tdCache, tdVal, tdFile);
        runHistoryTbody.appendChild(tr);
      });
    } catch (_err) {
      // Non-fatal
    }
  }

  // --- Periodic Heartbeat (30s) ---
  setInterval(() => {
    apiFetch("/api/heartbeat", { method: "POST" }).catch(() => {});
  }, 30000);

  // Initial state
  updateCliPreview();
  refreshInventory();
  loadRules();
  loadCacheEntries();
  connectJobStream();
})();
