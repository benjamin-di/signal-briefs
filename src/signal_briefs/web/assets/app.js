/* Progressive enhancement for Signal Briefs Connections UI. */
"use strict";
(() => {
  // Close the Apps switcher on outside click or Escape.
  const switcher = document.querySelector("details.suite-switch");
  if (switcher) {
    document.addEventListener("click", (event) => {
      if (switcher.open && !switcher.contains(event.target)) {
        switcher.open = false;
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !switcher.open) return;
      switcher.open = false;
      switcher.querySelector("summary")?.focus();
    });
  }

  // Copy button for the collapsed assistant address row.
  document.addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-copy-code]");
    if (!button) return;
    const code = document.getElementById(button.dataset.copyCode);
    if (!code) return;
    try {
      await navigator.clipboard.writeText(code.textContent || "");
      button.textContent = button.dataset.copied || "Address copied";
    } catch (_) {
      const range = document.createRange();
      range.selectNodeContents(code);
      const sel = window.getSelection();
      if (sel) {
        sel.removeAllRanges();
        sel.addRange(range);
      }
      button.textContent = "Address selected — copy it manually";
    }
  });

  const statusBanner = document.getElementById("status-banner");

  function setStatus(text, kind = "ok") {
    if (!statusBanner) return;
    statusBanner.textContent = text || "";
    statusBanner.classList.remove("ok", "error");
    statusBanner.hidden = !text;
    if (text) statusBanner.classList.add(kind);
  }

  // Async form submission for subscriptions & settings.
  document.addEventListener("submit", async (event) => {
    const form = event.target.closest('form[data-async="reload"]');
    if (!form) return;
    event.preventDefault();
    const errBox = form.querySelector(".form-error");
    if (errBox) errBox.textContent = "";
    try {
      const resp = await fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        headers: { Accept: "application/json" },
        credentials: "same-origin",
        cache: "no-store",
      });
      const data = await resp.json();
      if (!resp.ok) {
        if (errBox) errBox.textContent = data.error || "Save failed";
        return;
      }
      setStatus(data.message || "Saved", "ok");
      window.location.reload();
    } catch (_) {
      if (errBox) errBox.textContent = "Network error while saving";
    }
  });

  // Live dry-run preview trigger + inline card progress & result link.
  document.addEventListener("click", async (event) => {
    const btn = event.target.closest("button[data-preview-brief]");
    if (!btn) return;
    const briefId = btn.dataset.previewBrief;
    const card = btn.closest("article.panel");
    const slot = card?.querySelector(".preview-slot") || document.getElementById("preview-output");
    const origText = btn.textContent || "Live preview";

    function showSlot(text, linkUrl, linkLabel, tone = "info") {
      if (!slot) return;
      slot.hidden = false;
      const box = document.createElement("div");
      box.className = `callout ${tone}`;
      const p = document.createElement("p");
      p.textContent = text;
      box.append(p);
      if (linkUrl && linkUrl.startsWith("/connections/runs/")) {
        const actions = document.createElement("div");
        actions.className = "actions";
        const a = document.createElement("a");
        a.className = "button btn-sm";
        a.setAttribute("href", linkUrl);
        a.textContent = linkLabel || "Open preview";
        actions.append(a);
        box.append(actions);
      }
      slot.replaceChildren(box);
    }

    btn.disabled = true;
    btn.textContent = "Queuing preview…";
    showSlot("Queuing live preview… this usually takes 30–120 seconds.", null, null, "info");
    setStatus("Queuing live preview...", "ok");
    const started = Date.now();
    try {
      const resp = await fetch(`/connections/briefs/${encodeURIComponent(briefId)}/preview`, {
        method: "POST",
        headers: { Accept: "application/json" },
        credentials: "same-origin",
        cache: "no-store",
      });
      const data = await resp.json();
      if (!resp.ok) {
        const msg = data.error || "Preview failed";
        showSlot(msg, null, null, "bad");
        setStatus(msg, "error");
        return;
      }
      const runId = data.run_id;
      for (let i = 0; i < 90; i += 1) {
        const elapsed = Math.max(1, Math.round((Date.now() - started) / 1000));
        btn.textContent = `Generating preview… ${elapsed}s`;
        showSlot(
          `Running live preview (${elapsed}s elapsed)… fetching sources and synthesizing.`,
          null,
          null,
          "info",
        );
        await new Promise((r) => setTimeout(r, 2000));
        const poll = await fetch(`/connections/runs/${encodeURIComponent(runId)}`, {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
          cache: "no-store",
        });
        if (poll.status === 401) {
          const msg = "Session expired — sign in to open your preview.";
          setStatus(msg, "error");
          showSlot(
            msg,
            `/connections/runs/${encodeURIComponent(runId)}`,
            "Sign in & open preview →",
            "warn",
          );
          return;
        }
        if (!poll.ok) {
          let errMsg = `Preview check failed (HTTP ${poll.status})`;
          try {
            const errData = await poll.json();
            if (errData?.error) errMsg = errData.error;
          } catch (_) {}
          setStatus(errMsg, "error");
          showSlot(errMsg, null, null, "bad");
          return;
        }
        const state = await poll.json();
        if (state.state === "completed" || state.state === "quiet") {
          const summary = state.subject || `${state.n_new || 0} new items`;
          setStatus(`Preview ready: ${summary}`, "ok");
          showSlot(`Preview ready — ${summary}`, state.url, "Open preview →", "ok");
          return;
        }
        if (state.state === "failed") {
          const msg = `Preview failed: ${state.error || "unknown error"}`;
          setStatus(msg, "error");
          showSlot(msg, null, null, "bad");
          return;
        }
      }
      const timeoutMsg = "Preview is still running — open it from the History tab shortly.";
      setStatus(timeoutMsg, "ok");
      showSlot(timeoutMsg, `/connections/runs/${encodeURIComponent(runId)}`, "Check status →", "info");
    } catch (_) {
      showSlot("Network error while running preview.", null, null, "bad");
      setStatus("Network error while running preview", "error");
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  });

  // AI Brief Builder job submission + polling into the editor form.
  const builderForm = document.getElementById("builder-form");
  builderForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const errBox = builderForm.querySelector(".form-error");
    const statusEl = document.getElementById("builder-status");
    if (errBox) errBox.textContent = "";
    if (statusEl) statusEl.textContent = "Drafting brief...";
    try {
      const resp = await fetch(builderForm.action, {
        method: "POST",
        body: new FormData(builderForm),
        headers: { Accept: "application/json" },
        credentials: "same-origin",
        cache: "no-store",
      });
      const data = await resp.json();
      if (!resp.ok) {
        if (errBox) errBox.textContent = data.error || "Builder failed";
        if (statusEl) statusEl.textContent = "";
        return;
      }
      for (let i = 0; i < 30; i += 1) {
        await new Promise((r) => setTimeout(r, 1500));
        const poll = await fetch(`/connections/builder/${encodeURIComponent(data.job_id)}`, {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
          cache: "no-store",
        });
        if (poll.status === 401) {
          if (errBox) errBox.textContent = "Session expired — reload to sign in again.";
          if (statusEl) statusEl.textContent = "";
          return;
        }
        if (!poll.ok) {
          if (errBox) errBox.textContent = `Draft check failed (HTTP ${poll.status})`;
          if (statusEl) statusEl.textContent = "";
          return;
        }
        const job = await poll.json();
        if (job.state === "completed" && job.draft) {
          const d = job.draft;
          const setVal = (id, val) => {
            const el = document.getElementById(id);
            if (el && val !== undefined && val !== null) el.value = val;
          };
          setVal("b-title", d.title);
          setVal("b-desc", d.description || "");
          setVal("b-arch", d.archetype);
          setVal("b-kind", d.sources?.kind || "x_topics");
          setVal("b-handles", (d.sources?.handles || []).join("\n"));
          setVal("b-qtmpl", d.sources?.query_template || "");
          setVal(
            "b-queries",
            (d.sources?.queries || [])
              .map((q) => `${q.key} | ${q.is_counter_evidence ? "counter" : "main"} | ${q.query}`)
              .join("\n"),
          );
          setVal("b-excl", (d.sources?.excluded_handles || ["grok"]).join(", "));
          setVal("b-providers", (d.sources?.providers || []).join(", "));
          setVal("b-shows", (d.sources?.shows || []).join("\n"));
          setVal("b-focus", d.editorial?.focus || "");
          setVal("b-signal", d.editorial?.signal_bar || "");
          setVal("b-noise", d.editorial?.noise_filter || "");
          setVal("b-days", d.suggested_day_pattern || "daily");
          document.getElementById("b-kind")?.dispatchEvent(new Event("change"));
          if (statusEl) statusEl.textContent = "Draft applied below — review and save.";
          return;
        }
        if (job.state === "failed") {
          if (errBox) errBox.textContent = job.error || "Draft failed";
          if (statusEl) statusEl.textContent = "";
          return;
        }
      }
      if (statusEl) statusEl.textContent = "Still drafting — please retry shortly.";
    } catch (_) {
      if (errBox) errBox.textContent = "Network error contacting builder";
      if (statusEl) statusEl.textContent = "";
    }
  });

  // Show only fields relevant to the selected source_kind in the brief editor.
  const kindSelect = document.getElementById("b-kind");
  if (kindSelect) {
    const SOURCE_FIELDS = {
      x_handles: new Set(["handles", "query_template"]),
      x_topics: new Set(["queries", "excluded_handles"]),
      xai_web: new Set(["queries"]),
      newsclip: new Set(["queries", "providers"]),
      podcast: new Set(["shows", "queries", "delivery_mode", "attach_transcript"]),
    };
    const syncSourceFields = () => {
      const active = SOURCE_FIELDS[kindSelect.value] || new Set();
      document.querySelectorAll("[data-source-field]").forEach((el) => {
        el.hidden = !active.has(el.dataset.sourceField || "");
      });
      const dmode = document.getElementById("b-dmode");
      if (dmode && !active.has("delivery_mode")) {
        dmode.value = "slots";
      }
    };
    kindSelect.addEventListener("change", syncSourceFields);
    syncSourceFields();
  }

  // Offer a one-click timezone switch in Settings when browser timezone differs from saved default.
  try {
    const tzHint = document.getElementById("tz-mismatch-hint");
    const tzSelect = document.getElementById("pref-tz");
    if (tzHint && tzSelect) {
      const savedTz = tzHint.dataset.savedTz || "";
      const browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
      const hasOption =
        browserTz !== "" &&
        Array.from(tzSelect.options).some((opt) => opt.value === browserTz);
      if (hasOption && browserTz !== savedTz) {
        const text = document.createTextNode(`Your browser is in ${browserTz} — `);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "button quiet btn-sm";
        btn.textContent = `Switch to ${browserTz}`;
        btn.addEventListener("click", () => {
          tzSelect.value = browserTz;
          if (tzSelect.form) tzSelect.form.requestSubmit();
        });
        tzHint.replaceChildren(text, btn);
        tzHint.hidden = false;
      }
    }
  } catch (_) {
    // Keep standard dropdown when Intl is unavailable.
  }
})();
