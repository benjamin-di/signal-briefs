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

  // Live dry-run preview trigger + polling.
  document.addEventListener("click", async (event) => {
    const btn = event.target.closest("button[data-preview-brief]");
    if (!btn) return;
    const briefId = btn.dataset.previewBrief;
    const out = document.getElementById("preview-output");
    btn.disabled = true;
    setStatus("Queuing live preview...", "ok");
    try {
      const resp = await fetch(`/connections/briefs/${encodeURIComponent(briefId)}/preview`, {
        method: "POST",
        headers: { Accept: "application/json" },
        credentials: "same-origin",
        cache: "no-store",
      });
      const data = await resp.json();
      if (!resp.ok) {
        setStatus(data.error || "Preview failed", "error");
        return;
      }
      const runId = data.run_id;
      for (let i = 0; i < 45; i += 1) {
        await new Promise((r) => setTimeout(r, 2000));
        const poll = await fetch(`/connections/runs/${encodeURIComponent(runId)}`, {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
          cache: "no-store",
        });
        const state = await poll.json();
        if (state.state === "completed" || state.state === "quiet") {
          setStatus(`Preview ready: ${state.subject || state.state}`, "ok");
          if (out && typeof state.url === "string" && state.url.startsWith("/connections/runs/")) {
            out.hidden = false;
            const head = document.createElement("div");
            head.className = "card-head";
            const heading = document.createElement("h3");
            heading.textContent = "Preview ready";
            const link = document.createElement("a");
            link.className = "button btn-sm";
            link.setAttribute("href", state.url);
            link.textContent = "Open preview";
            head.append(heading, link);
            out.replaceChildren(head);
          }
          return;
        }
        if (state.state === "failed") {
          setStatus(`Preview failed: ${state.error || "unknown error"}`, "error");
          return;
        }
      }
      setStatus("Preview is still running — check History shortly.", "ok");
    } finally {
      btn.disabled = false;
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
          setVal("b-focus", d.editorial?.focus || "");
          setVal("b-signal", d.editorial?.signal_bar || "");
          setVal("b-noise", d.editorial?.noise_filter || "");
          setVal("b-days", d.suggested_day_pattern || "daily");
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
})();
