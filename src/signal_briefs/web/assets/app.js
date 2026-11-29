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

  // Auto-submit filter dropdowns (History brief filter).
  document.querySelectorAll('select[data-auto-submit="true"]').forEach((sel) => {
    sel.addEventListener("change", () => {
      if (sel.form) sel.form.submit();
    });
  });

  // Master-Detail split reader on History (>=960px); falls back to full-page navigation on mobile.
  const readerPane = document.getElementById("history-reader");
  if (readerPane) {
    const splitMQ = window.matchMedia("(min-width: 960px)");
    const frameEl = document.getElementById("reader-frame");
    const emptyEl = document.getElementById("reader-empty");
    const titleEl = document.getElementById("reader-title");
    const timeEl = document.getElementById("reader-time");
    const receiptEl = document.getElementById("reader-receipt");
    const retryEl = document.getElementById("reader-retry");
    const errSlot = document.getElementById("reader-error-slot");
    const caveatSlot = document.getElementById("reader-caveat-slot");
    const attSlot = document.getElementById("reader-attachments");
    const footerSlot = document.getElementById("reader-footer-slot");
    const fullLink = document.getElementById("reader-full");
    const prevBtn = document.getElementById("reader-prev");
    const nextBtn = document.getElementById("reader-next");

    const orderedRunIds = () =>
      Array.from(document.querySelectorAll(".history-item[data-run-id]")).map(
        (el) => el.dataset.runId || "",
      );

    const syncPrevNext = (activeId) => {
      const ids = orderedRunIds();
      const idx = ids.indexOf(activeId);
      if (prevBtn) prevBtn.disabled = idx <= 0;
      if (nextBtn) nextBtn.disabled = idx === -1 || idx >= ids.length - 1;
    };

    const selectRunInPane = async (runId) => {
      if (!runId) return;
      readerPane.dataset.activeRun = runId;
      document.querySelectorAll(".history-item[data-run-id]").forEach((item) => {
        const match = item.dataset.runId === runId;
        item.classList.toggle("is-selected", match);
        const link = item.querySelector(".history-item-link");
        if (link) {
          if (match) link.setAttribute("aria-current", "true");
          else link.removeAttribute("aria-current");
        }
        if (match) {
          const parentGroup = item.closest("details.immediate-group");
          if (parentGroup) parentGroup.open = true;
          item.scrollIntoView({ block: "nearest" });
        }
      });
      syncPrevNext(runId);

      // Update URL without full-page reload.
      try {
        const url = new URL(window.location.href);
        url.searchParams.set("view", "history");
        url.searchParams.set("run", runId);
        window.history.replaceState(null, "", url.pathname + url.search);
      } catch (_) {}

      if (fullLink) fullLink.setAttribute("href", `/connections/runs/${encodeURIComponent(runId)}`);
      if (frameEl) {
        frameEl.hidden = false;
        frameEl.setAttribute("src", `/connections/runs/${encodeURIComponent(runId)}/content`);
      }
      if (emptyEl) emptyEl.hidden = true;

      try {
        const resp = await fetch(`/connections/runs/${encodeURIComponent(runId)}`, {
          headers: { Accept: "application/json" },
          credentials: "same-origin",
          cache: "no-store",
        });
        if (!resp.ok) return;
        const data = await resp.json();
        if (readerPane.dataset.activeRun !== runId) return;
        if (titleEl) titleEl.textContent = data.brief_title || "";
        if (timeEl) timeEl.textContent = data.local_time || "";
        if (receiptEl) {
          const pill = document.createElement("span");
          pill.className = `badge ${data.receipt_tone || "neutral"}`;
          pill.textContent = data.receipt_label || "";
          receiptEl.replaceChildren(pill);
        }
        if (retryEl) {
          if (data.can_retry) {
            const f = document.createElement("form");
            f.className = "inline-form";
            f.method = "post";
            f.action = `/connections/runs/${encodeURIComponent(runId)}/retry`;
            f.dataset.async = "reload";
            const b = document.createElement("button");
            b.type = "submit";
            b.className = "button secondary btn-xs";
            b.textContent = "Retry send";
            f.append(b);
            retryEl.replaceChildren(f);
          } else {
            retryEl.replaceChildren();
          }
        }
        if (errSlot) {
          if (data.error && data.receipt_tone === "bad") {
            const box = document.createElement("div");
            box.className = "reader-error callout bad";
            const p = document.createElement("p");
            p.textContent = data.error;
            box.append(p);
            errSlot.replaceChildren(box);
          } else {
            errSlot.replaceChildren();
          }
        }
        if (attSlot) {
          const atts = Array.isArray(data.attachments) ? data.attachments : [];
          if (atts.length > 0) {
            attSlot.replaceChildren(
              ...atts.map((a) => {
                const link = document.createElement("a");
                link.className = "att-chip";
                link.setAttribute("href", a.url);
                link.textContent = `📎 ${a.filename} (${a.size_label})`;
                return link;
              }),
            );
            attSlot.hidden = false;
          } else {
            attSlot.replaceChildren();
            attSlot.hidden = true;
          }
        }
        const prov = data.provenance || null;
        if (caveatSlot) {
          if (prov?.coverage_note) {
            const box = document.createElement("div");
            box.className = "callout warn reader-caveat";
            const p = document.createElement("p");
            const strong = document.createElement("strong");
            strong.textContent = "Coverage note: ";
            p.append(strong, document.createTextNode(prov.coverage_note));
            box.append(p);
            caveatSlot.replaceChildren(box);
          } else {
            caveatSlot.replaceChildren();
          }
        }
        if (footerSlot && prov) {
          const wrap = document.createElement("div");
          wrap.className = "reader-footer";
          const left = document.createElement("div");
          left.className = "reader-footer-left";
          const bits = [];
          const comps = Array.isArray(prov.components) ? prov.components : [];
          for (const c of comps) {
            if (!c?.service || !c?.version) continue;
            const crev = c.short_revision;
            const crevPart = crev && crev !== "unknown" ? ` (${crev})` : "";
            bits.push(`${c.service} ${c.version}${crevPart}`);
          }
          if (prov.producer) {
            const rev = prov.producer.short_revision;
            const revPart = rev && rev !== "unknown" ? ` (${rev})` : "";
            bits.push(`${prov.producer.service} ${prov.producer.version}${revPart}`);
          }
          if (prov.model) bits.push(prov.model);
          if (prov.run_id) bits.push(`run ${prov.run_id}`);
          const summaryText = bits.length ? bits.join(" · ") : "Run metadata";
          const detailRows = [];
          if (prov.producer?.source_revision) {
            detailRows.push(["Source revision", prov.producer.source_revision, true]);
          }
          if (comps.length) {
            detailRows.push([
              "Components",
              comps
                .map((c) => {
                  const s = c.source_revision && c.source_revision !== "unknown" ? ` (${c.source_revision})` : "";
                  return `${c.service} ${c.version}${s}`;
                })
                .join(" · "),
              true,
            ]);
          }
          if (
            prov.delivered_by?.service &&
            (!prov.producer || prov.producer.service !== prov.delivered_by.service)
          ) {
            const drev = prov.delivered_by.short_revision;
            const dsuf = drev && drev !== "unknown" ? ` (${drev})` : "";
            detailRows.push([
              "Delivered by",
              `${prov.delivered_by.service} ${prov.delivered_by.version}${dsuf}`,
              false,
            ]);
          }
          if (prov.scope_summary) {
            detailRows.push(["Scope", prov.scope_summary, false]);
          }
          if (prov.diagnostics && typeof prov.diagnostics === "object") {
            const entries = Object.entries(prov.diagnostics);
            if (entries.length) {
              detailRows.push([
                "Diagnostics",
                entries.map(([k, v]) => `${k}=${v}`).join(" · "),
                true,
              ]);
            }
          }
          if (detailRows.length) {
            const det = document.createElement("details");
            det.className = "run-provenance";
            const sum = document.createElement("summary");
            sum.textContent = summaryText;
            const body = document.createElement("div");
            body.className = "run-provenance-body";
            for (const [label, val, isCode] of detailRows) {
              const row = document.createElement("div");
              row.className = "prov-row";
              const lbl = document.createElement("span");
              lbl.textContent = label;
              const valEl = document.createElement(isCode ? "code" : "span");
              valEl.textContent = String(val);
              row.append(lbl, valEl);
              body.append(row);
            }
            det.append(sum, body);
            left.append(det);
          } else {
            const span = document.createElement("span");
            span.className = "muted small";
            span.textContent = summaryText;
            left.append(span);
          }

          const right = document.createElement("div");
          right.className = "reader-footer-links";
          const settingsLink = document.createElement("a");
          settingsLink.setAttribute("href", "/?view=briefs");
          settingsLink.textContent = "Brief settings";
          right.append(settingsLink);
          const extraLinks = Array.isArray(prov.extra_links) ? prov.extra_links : [];
          for (const item of extraLinks) {
            if (!item?.url || !item?.label) continue;
            right.append(document.createTextNode(" · "));
            const a = document.createElement("a");
            a.setAttribute("href", item.url);
            a.setAttribute("target", "_blank");
            a.setAttribute("rel", "noopener noreferrer");
            a.textContent = `${item.label} ↗`;
            right.append(a);
          }
          wrap.append(left, right);
          footerSlot.replaceChildren(wrap);
        }
        if (!data.has_html && frameEl && emptyEl) {
          frameEl.hidden = true;
          frameEl.setAttribute("src", "about:blank");
          const box = document.createElement("div");
          box.className = "callout info";
          const p = document.createElement("p");
          p.textContent = `Run ${runId} is ${data.state || "pending"} and has no rendered HTML report.`;
          box.append(p);
          emptyEl.replaceChildren(box);
          emptyEl.hidden = false;
        }
      } catch (_) {}
    };

    document.addEventListener("click", (event) => {
      if (!splitMQ.matches) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
        return;
      }
      const trigger = event.target.closest("a[data-run-select]");
      if (!trigger) return;
      event.preventDefault();
      selectRunInPane(trigger.dataset.runSelect || "");
    });

    const stepRun = (delta) => {
      const ids = orderedRunIds();
      if (!ids.length) return;
      const cur = readerPane.dataset.activeRun || "";
      const idx = ids.indexOf(cur);
      const nextIdx = idx === -1 ? 0 : idx + delta;
      if (nextIdx >= 0 && nextIdx < ids.length) {
        selectRunInPane(ids[nextIdx]);
      }
    };

    prevBtn?.addEventListener("click", () => stepRun(-1));
    nextBtn?.addEventListener("click", () => stepRun(1));

    document.addEventListener("keydown", (event) => {
      if (!splitMQ.matches) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const tag = (event.target?.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select") return;
      if (event.key === "j") {
        event.preventDefault();
        stepRun(1);
      } else if (event.key === "k") {
        event.preventDefault();
        stepRun(-1);
      }
    });

    syncPrevNext(readerPane.dataset.activeRun || "");
  }
})();
