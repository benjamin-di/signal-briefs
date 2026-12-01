/* Progressive enhancement for Signal Briefs Connections UI. */
"use strict";
(() => {
  // Close the Apps switcher and Vacation pause popover on outside click or Escape.
  document.querySelectorAll("details.suite-switch, details.pause-popover").forEach((pop) => {
    document.addEventListener("click", (event) => {
      if (pop.open && !pop.contains(event.target)) {
        pop.open = false;
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !pop.open) return;
      pop.open = false;
      pop.querySelector("summary")?.focus();
    });
  });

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

  // Multi-source brief composer + AI Brief Builder + Starter Recipes.
  const editorForm = document.getElementById("brief-editor-form");
  const sourceCardsEl = document.getElementById("source-cards");
  if (editorForm && sourceCardsEl) {
    const cfg = (() => {
      try {
        return JSON.parse(editorForm.dataset.composerConfig || "{}");
      } catch (_) {
        return {};
      }
    })();

    const archInput = document.getElementById("b-arch");
    const dmodeInput = document.getElementById("b-dmode");
    const attachInput = document.getElementById("b-attach");
    const sourcesJsonInput = document.getElementById("b-sources-json");
    const lookbackInput = document.getElementById("b-lookback");
    const gaugeFields = document.getElementById("gauge-fields");
    const peopleWarn = document.getElementById("people-warn");
    const immNote = document.getElementById("immediate-schedule-note");
    const slotFields = document.getElementById("slot-schedule-fields");
    const countBadge = document.getElementById("source-count-badge");
    const qUsedEl = document.getElementById("q-used");
    const hUsedEl = document.getElementById("h-used");
    const cUsedEl = document.getElementById("c-used");

    const PLACEHOLDERS = {
      newsclip: "e.g. TSMC Arizona capex",
      xai_web: "e.g. Primary-source announcements on CoWoS capacity and HBM4 supply",
      x_topics: "e.g. Firsthand GPU rental pricing and lead-time reports",
      podcast: "Optional 1–2 word keyword (e.g. Nvidia) — leave blank for all episodes",
      newsletter: "Optional FTS5 keyword filter (e.g. semiconductors) — leave blank for all recent issues",
    };

    const slugKey = (text, idx) => {
      const words = String(text || "")
        .toLowerCase()
        .replace(/[^a-z0-9\s]+/g, " ")
        .trim()
        .split(/\s+/)
        .filter(Boolean)
        .slice(0, 3)
        .join("_");
      return (words || `q${idx}`).slice(0, 28);
    };

    const makeQueryRow = (kind, q = {}) => {
      const row = document.createElement("div");
      row.className = "query-row";
      row.dataset.queryRow = "true";

      const keyIn = document.createElement("input");
      keyIn.type = "hidden";
      keyIn.dataset.qKey = "";
      keyIn.value = q.key || "";

      const textIn = document.createElement("input");
      textIn.type = "text";
      textIn.dataset.qText = "";
      textIn.value = q.query || "";
      textIn.placeholder = PLACEHOLDERS[kind] || "Search query";

      const lbl = document.createElement("label");
      lbl.className = "check counter-check";
      lbl.dataset.gaugeOnly = "";
      lbl.hidden = (archInput?.value || "topic") !== "gauge";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.dataset.qCounter = "";
      cb.checked = Boolean(q.is_counter_evidence);
      lbl.append(cb, document.createTextNode(" Counter"));

      const rm = document.createElement("button");
      rm.type = "button";
      rm.className = "button secondary btn-xs";
      rm.dataset.removeQuery = "";
      rm.setAttribute("aria-label", "Remove query");
      rm.textContent = "×";

      row.append(keyIn, textIn, lbl, rm);
      return row;
    };

    const buildSourceCard = (src) => {
      const kind = src.kind || "newsclip";
      const meta = (cfg.sourceMeta && cfg.sourceMeta[kind]) || { shortLabel: kind, queryHint: "" };
      const card = document.createElement("div");
      card.className = "source-card";
      card.dataset.sourceCard = kind;

      const head = document.createElement("div");
      head.className = "source-card-head";
      const titleWrap = document.createElement("div");
      titleWrap.className = "source-card-title";
      const h3 = document.createElement("h3");
      h3.textContent = meta.shortLabel || kind;
      const tag = document.createElement("span");
      tag.className = "meta-tag";
      tag.dataset.sourceCount = "";
      titleWrap.append(h3, tag);

      const rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.className = "button secondary btn-xs";
      rmBtn.dataset.removeSource = "";
      rmBtn.textContent = "Remove";
      head.append(titleWrap, rmBtn);
      card.append(head);

      const addQuerySection = (labelText, queries) => {
        const lbl = document.createElement("div");
        lbl.className = "group-lbl";
        lbl.textContent = `${labelText} `;
        if (meta.queryHint) {
          const hint = document.createElement("span");
          hint.className = "hint-inline";
          hint.textContent = `— ${meta.queryHint}`;
          lbl.append(hint);
        }
        const list = document.createElement("div");
        list.className = "query-list";
        list.dataset.queryList = "";
        const initialRows =
          Array.isArray(queries) && queries.length
            ? queries
            : kind === "podcast" || kind === "newsletter"
              ? []
              : [{ key: "q1", query: "", is_counter_evidence: false }];
        initialRows.forEach((q) => list.append(makeQueryRow(kind, q)));
        const addWrap = document.createElement("div");
        const addBtn = document.createElement("button");
        addBtn.type = "button";
        addBtn.className = "button secondary btn-xs";
        addBtn.dataset.addQuery = "";
        addBtn.textContent = "+ Add query";
        addWrap.append(addBtn);
        card.append(lbl, list, addWrap);
      };

      if (kind === "newsclip") {
        if (cfg.hasPersonId === false) {
          const warn = document.createElement("div");
          warn.className = "callout warn small";
          const p = document.createElement("p");
          const b = document.createElement("b");
          b.textContent = "Newsclip requires person_id on your profile. ";
          const a = document.createElement("a");
          a.href = "/connections/login";
          a.textContent = "Sign in again";
          p.append(b, a, document.createTextNode(" via Pocket ID if Newsclip searches fail."));
          warn.append(p);
          card.append(warn);
        }
        const selectedProvs = new Set((src.providers || []).map((p) => String(p).toLowerCase()));
        const groups = cfg.newsclipGroups || {};
        for (const [grpKey, heading] of [
          ["paywalled", "Paywalled (uses your Newsclip login)"],
          ["open", "Open wire & press"],
        ]) {
          const wrap = document.createElement("div");
          wrap.className = "nc-group";
          const gl = document.createElement("div");
          gl.className = "group-lbl";
          gl.textContent = heading;
          if (grpKey === "paywalled" && cfg.newsclipConnectUrl) {
            gl.append(document.createTextNode(" · "));
            const link = document.createElement("a");
            link.href = cfg.newsclipConnectUrl;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent = "Manage Newsclip logins ↗";
            gl.append(link);
          }
          const row = document.createElement("div");
          row.className = "pill-row";
          for (const item of groups[grpKey] || []) {
            const btn = document.createElement("button");
            btn.type = "button";
            const on = selectedProvs.has(item.key);
            btn.className = `pill-btn${on ? " active" : ""}`;
            btn.dataset.newsclipProvider = item.key;
            btn.setAttribute("aria-pressed", on ? "true" : "false");
            btn.textContent = item.label;
            row.append(btn);
          }
          wrap.append(gl, row);
          card.append(wrap);
        }
        const note = document.createElement("p");
        note.className = "muted small";
        note.textContent = "Leave all unchecked to search every connected Newsclip provider.";
        card.append(note);
        addQuerySection("Search queries", src.queries);
      } else if (kind === "xai_web" || kind === "x_topics") {
        addQuerySection("Research queries", src.queries);
        if (kind === "x_topics") {
          const det = document.createElement("details");
          det.className = "card-advanced";
          const sum = document.createElement("summary");
          sum.textContent = "Excluded handles";
          const fld = document.createElement("div");
          fld.className = "field";
          const inp = document.createElement("input");
          inp.type = "text";
          inp.dataset.srcExcluded = "";
          inp.placeholder = "grok";
          inp.value = (src.excluded_handles || ["grok"]).join(", ");
          fld.append(inp);
          det.append(sum, fld);
          card.append(det);
        }
      } else if (kind === "podcast") {
        const fld = document.createElement("div");
        fld.className = "field";
        const lbl = document.createElement("label");
        lbl.textContent = "Podcast shows (optional)";
        const ta = document.createElement("textarea");
        ta.rows = 2;
        ta.dataset.srcShows = "";
        ta.placeholder = "Leave blank for all shows — partial names match (e.g. Acquired, BG2)";
        ta.value = (src.shows || []).join("\n");
        fld.append(lbl, ta);
        card.append(fld);
        addQuerySection("Keyword filter (optional)", src.queries);

        const row2 = document.createElement("div");
        row2.className = "row-2";
        const dmField = document.createElement("div");
        dmField.className = "field";
        const dmLbl = document.createElement("label");
        dmLbl.textContent = "Podcast delivery mode";
        const sel = document.createElement("select");
        sel.dataset.srcDeliveryMode = "";
        const o1 = document.createElement("option");
        o1.value = "slots";
        o1.textContent = "Scheduled digest (AM/PM slots)";
        const o2 = document.createElement("option");
        o2.value = "immediate";
        o2.textContent = "Per-episode as ready (sole podcast source)";
        sel.append(o1, o2);
        sel.value = dmodeInput?.value || "slots";
        dmField.append(dmLbl, sel);

        const attLbl = document.createElement("label");
        attLbl.className = "check";
        const attCb = document.createElement("input");
        attCb.type = "checkbox";
        attCb.dataset.srcAttachTranscript = "";
        attCb.checked = (attachInput?.value || "on") !== "";
        attLbl.append(attCb, document.createTextNode(" Attach cleaned transcript (per-episode mode)"));
        row2.append(dmField, attLbl);
        card.append(row2);
      } else if (kind === "newsletter") {
        const fld = document.createElement("div");
        fld.className = "field";
        const lbl = document.createElement("label");
        lbl.textContent = "Publications / senders (optional)";
        const ta = document.createElement("textarea");
        ta.rows = 2;
        ta.dataset.srcPublications = "";
        ta.placeholder = "Leave blank for all newsletters — partial names/emails match (e.g. Example Digest, Research Note)";
        ta.value = (src.publications || []).join("\n");
        fld.append(lbl, ta);
        card.append(fld);
        addQuerySection("Keyword filter (optional)", src.queries);
      } else if (kind === "x_handles") {
        const fld = document.createElement("div");
        fld.className = "field";
        const lbl = document.createElement("label");
        lbl.textContent = "X Handles ";
        const hint = document.createElement("span");
        hint.className = "hint-inline";
        hint.textContent = `— ${meta.queryHint || ""}`;
        lbl.append(hint);
        const ta = document.createElement("textarea");
        ta.rows = 4;
        ta.dataset.srcHandles = "";
        ta.placeholder = "handle1\nhandle2";
        ta.value = (src.handles || []).join("\n");
        fld.append(lbl, ta);

        const det = document.createElement("details");
        det.className = "card-advanced";
        const sum = document.createElement("summary");
        sum.textContent = "Per-handle query template";
        const tf = document.createElement("div");
        tf.className = "field";
        const ti = document.createElement("input");
        ti.type = "text";
        ti.dataset.srcTemplate = "";
        ti.value = src.query_template || "latest substantive posts from @{handle}";
        tf.append(ti);
        det.append(sum, tf);
        card.append(fld, det);
      }

      return card;
    };

    const serializeSources = () => {
      const specs = [];
      sourceCardsEl.querySelectorAll("[data-source-card]").forEach((card) => {
        const kind = card.dataset.sourceCard || "";
        const spec = { kind };
        if (kind === "x_handles") {
          const raw = card.querySelector("[data-src-handles]")?.value || "";
          spec.handles = raw
            .split(/[\n,]+/)
            .map((h) => h.trim().replace(/^@+/, ""))
            .filter(Boolean);
          spec.query_template =
            card.querySelector("[data-src-template]")?.value?.trim() ||
            "latest substantive posts from @{handle}";
        } else {
          const queries = [];
          const seenKeys = new Set();
          card.querySelectorAll("[data-query-row]").forEach((row, idx) => {
            const text = (row.querySelector("[data-q-text]")?.value || "").trim();
            if (!text) return;
            let key = (row.querySelector("[data-q-key]")?.value || "").trim() || slugKey(text, idx + 1);
            if (seenKeys.has(key)) key = `${key}_${idx + 1}`;
            seenKeys.add(key);
            queries.push({
              key,
              query: text,
              is_counter_evidence: Boolean(row.querySelector("[data-q-counter]")?.checked),
            });
          });
          spec.queries = queries;
          if (kind === "newsclip") {
            spec.providers = Array.from(
              card.querySelectorAll("button[data-newsclip-provider].active"),
            ).map((b) => b.dataset.newsclipProvider);
          } else if (kind === "x_topics") {
            const raw = card.querySelector("[data-src-excluded]")?.value || "grok";
            spec.excluded_handles = raw
              .split(/[\n,]+/)
              .map((h) => h.trim().replace(/^@+/, ""))
              .filter(Boolean);
          } else if (kind === "podcast") {
            const raw = card.querySelector("[data-src-shows]")?.value || "";
            spec.shows = raw
              .split(/[\n,]+/)
              .map((s) => s.trim())
              .filter(Boolean);
          } else if (kind === "newsletter") {
            const raw = card.querySelector("[data-src-publications]")?.value || "";
            spec.publications = raw
              .split(/[\n,]+/)
              .map((s) => s.trim())
              .filter(Boolean);
          }
        }
        specs.push(spec);
      });
      return specs;
    };

    const syncComposerUI = () => {
      const cards = Array.from(sourceCardsEl.querySelectorAll("[data-source-card]"));
      const activeKinds = new Set(cards.map((c) => c.dataset.sourceCard));
      editorForm.querySelectorAll("[data-source-tile]").forEach((tile) => {
        const on = activeKinds.has(tile.dataset.sourceTile);
        tile.classList.toggle("selected", on);
        tile.setAttribute("aria-pressed", on ? "true" : "false");
      });
      if (countBadge) countBadge.textContent = `${cards.length} of 5 sources`;
      cards.forEach((card) => {
        const rmBtn = card.querySelector("[data-remove-source]");
        if (rmBtn) rmBtn.hidden = cards.length <= 1;
      });

      const specs = serializeSources();
      let totalQueries = 0;
      let totalHandles = 0;
      let estCalls = 0;
      cards.forEach((card, i) => {
        const sp = specs[i];
        const tag = card.querySelector("[data-source-count]");
        if (!sp) return;
        if (sp.kind === "x_handles") {
          const n = (sp.handles || []).length;
          totalHandles += n;
          estCalls += n;
          if (tag) tag.textContent = `${n} handle${n === 1 ? "" : "s"}`;
        } else if (sp.kind === "podcast") {
          const n = (sp.queries || []).length;
          estCalls += Math.max(1, n);
          if (tag) tag.textContent = n ? `${n} filter${n === 1 ? "" : "s"}` : "all episodes";
        } else if (sp.kind === "newsletter") {
          const n = (sp.queries || []).length;
          estCalls += Math.max(1, n);
          if (tag) tag.textContent = n ? `${n} filter${n === 1 ? "" : "s"}` : "all issues";
        } else {
          const n = (sp.queries || []).length;
          totalQueries += n;
          estCalls += n;
          if (tag) tag.textContent = `${n} quer${n === 1 ? "y" : "ies"}`;
        }
      });

      if (qUsedEl) {
        qUsedEl.textContent = String(totalQueries);
        qUsedEl.classList.toggle("over-quota", totalQueries > (cfg.maxQueries || 5));
      }
      if (hUsedEl) {
        hUsedEl.textContent = String(totalHandles);
        hUsedEl.classList.toggle("over-quota", totalHandles > (cfg.maxHandles || 20));
      }
      if (cUsedEl) cUsedEl.textContent = String(estCalls);

      // Podcast immediate delivery mode is only valid for a sole podcast source.
      const isSolePodcast = specs.length === 1 && specs[0].kind === "podcast";
      const podSelect = sourceCardsEl.querySelector("[data-src-delivery-mode]");
      const podAttach = sourceCardsEl.querySelector("[data-src-attach-transcript]");
      if (podSelect) {
        const immOpt = podSelect.querySelector('option[value="immediate"]');
        if (immOpt) immOpt.disabled = !isSolePodcast;
        if (!isSolePodcast && podSelect.value === "immediate") podSelect.value = "slots";
        if (dmodeInput) dmodeInput.value = podSelect.value;
      } else if (dmodeInput) {
        dmodeInput.value = "slots";
      }
      if (podAttach && attachInput) {
        attachInput.value = podAttach.checked ? "on" : "";
      }

      const isImmediate = (dmodeInput?.value || "slots") === "immediate" && isSolePodcast;
      if (immNote) immNote.hidden = !isImmediate;
      if (slotFields) slotFields.hidden = isImmediate;

      const arch = archInput?.value || "topic";
      if (gaugeFields) gaugeFields.hidden = arch !== "gauge";
      if (peopleWarn) peopleWarn.hidden = !(arch === "people_themes" && !activeKinds.has("x_handles"));
      sourceCardsEl.querySelectorAll("[data-gauge-only]").forEach((el) => {
        el.hidden = arch !== "gauge";
      });
    };

    const setArchetype = (val) => {
      if (archInput) archInput.value = val;
      editorForm.querySelectorAll("[data-arch-card]").forEach((card) => {
        const on = card.dataset.archCard === val;
        card.classList.toggle("active", on);
        card.setAttribute("aria-pressed", on ? "true" : "false");
      });
      syncComposerUI();
    };

    const loadSourcesIntoComposer = (sourcesList) => {
      sourceCardsEl.replaceChildren();
      (sourcesList || []).slice(0, 5).forEach((s) => sourceCardsEl.append(buildSourceCard(s)));
      syncComposerUI();
    };

    // Source tile toggle (add or remove card of that kind).
    editorForm.addEventListener("click", (event) => {
      const tile = event.target.closest("[data-source-tile]");
      if (tile) {
        const kind = tile.dataset.sourceTile;
        const existing = sourceCardsEl.querySelector(`[data-source-card="${kind}"]`);
        if (existing) {
          if (sourceCardsEl.querySelectorAll("[data-source-card]").length > 1) {
            existing.remove();
          }
        } else if (sourceCardsEl.querySelectorAll("[data-source-card]").length < 5) {
          sourceCardsEl.append(buildSourceCard({ kind }));
          if ((kind === "podcast" || kind === "newsletter") && lookbackInput && lookbackInput.value === "2") {
            lookbackInput.value = "7";
          }
        }
        syncComposerUI();
        return;
      }

      const rmSrc = event.target.closest("[data-remove-source]");
      if (rmSrc) {
        const card = rmSrc.closest("[data-source-card]");
        if (card && sourceCardsEl.querySelectorAll("[data-source-card]").length > 1) {
          card.remove();
          syncComposerUI();
        }
        return;
      }

      const provBtn = event.target.closest("button[data-newsclip-provider]");
      if (provBtn) {
        const on = !provBtn.classList.contains("active");
        provBtn.classList.toggle("active", on);
        provBtn.setAttribute("aria-pressed", on ? "true" : "false");
        syncComposerUI();
        return;
      }

      const addQ = event.target.closest("[data-add-query]");
      if (addQ) {
        const card = addQ.closest("[data-source-card]");
        const list = card?.querySelector("[data-query-list]");
        if (card && list) {
          list.append(makeQueryRow(card.dataset.sourceCard || "newsclip", {}));
          list.lastElementChild?.querySelector("[data-q-text]")?.focus();
          syncComposerUI();
        }
        return;
      }

      const rmQ = event.target.closest("[data-remove-query]");
      if (rmQ) {
        const row = rmQ.closest("[data-query-row]");
        if (row) {
          row.remove();
          syncComposerUI();
        }
        return;
      }

      const archCard = event.target.closest("[data-arch-card]");
      if (archCard) {
        setArchetype(archCard.dataset.archCard || "topic");
      }
    });

    editorForm.addEventListener("input", syncComposerUI);
    editorForm.addEventListener("change", syncComposerUI);

    editorForm.addEventListener("submit", () => {
      if (sourcesJsonInput) {
        sourcesJsonInput.value = JSON.stringify(serializeSources());
      }
    });

    syncComposerUI();

    // Starter recipes & AI Brief Builder integration.
    const RECIPES = {
      financial_press: {
        title: "Financial Press Watch",
        description: "Daily digest across financial and wire publications.",
        archetype: "topic",
        lookback_days: 2,
        focus: "Summarize substantive financial press reporting with concrete figures, named executives, and market implications.",
        sources: [
          {
            kind: "newsclip",
            providers: ["ft", "wsj", "reuters"],
            queries: [{ key: "topic1", query: "" }],
          },
        ],
      },
      podcast_digest: {
        title: "Podcast Digest",
        description: "Cross-show synthesis of newly summarized podcast episodes.",
        archetype: "topic",
        lookback_days: 7,
        focus: "Synthesize key debates, concrete figures, and Listen/Skim/Skip verdicts across recent episodes.",
        sources: [{ kind: "podcast", shows: [], queries: [] }],
      },
      signal_gauge: {
        title: "Market Signal Gauge",
        description: "Evidence-anchored 3-state dial with explicit counter-evidence.",
        archetype: "gauge",
        lookback_days: 2,
        focus: "Track whether conditions are tight, balanced, or loose using primary-source data and explicit counter-signals.",
        sources: [
          {
            kind: "newsclip",
            providers: ["ft", "wsj", "reuters"],
            queries: [{ key: "press", query: "" }],
          },
          {
            kind: "xai_web",
            queries: [
              { key: "evidence", query: "", is_counter_evidence: false },
              { key: "counter", query: "", is_counter_evidence: true },
            ],
          },
        ],
      },
      x_accounts: {
        title: "X Accounts Brief",
        description: "Twice-daily synthesis of substantive posts from followed X accounts.",
        archetype: "people_themes",
        lookback_days: 2,
        focus: "Extract concrete data points, primary-source announcements, and contrarian views from followed accounts.",
        sources: [{ kind: "x_handles", handles: [] }],
      },
    };

    const builderForm = document.getElementById("builder-form");
    const preferredWrap = document.getElementById("builder-preferred-inputs");
    const syncBuilderPreferred = () => {
      if (!builderForm || !preferredWrap) return;
      preferredWrap.replaceChildren();
      builderForm
        .querySelectorAll('button[data-builder-source].active:not([data-builder-source="auto"])')
        .forEach((btn) => {
          const inp = document.createElement("input");
          inp.type = "hidden";
          inp.name = "preferred_sources";
          inp.value = btn.dataset.builderSource || "";
          preferredWrap.append(inp);
        });
    };

    builderForm?.addEventListener("click", (event) => {
      const srcBtn = event.target.closest("button[data-builder-source]");
      if (srcBtn) {
        const val = srcBtn.dataset.builderSource;
        const autoBtn = builderForm.querySelector('button[data-builder-source="auto"]');
        if (val === "auto") {
          builderForm.querySelectorAll("button[data-builder-source]").forEach((b) => {
            const on = b.dataset.builderSource === "auto";
            b.classList.toggle("active", on);
            b.setAttribute("aria-pressed", on ? "true" : "false");
          });
        } else {
          const on = !srcBtn.classList.contains("active");
          srcBtn.classList.toggle("active", on);
          srcBtn.setAttribute("aria-pressed", on ? "true" : "false");
          const anySpecific =
            builderForm.querySelectorAll(
              'button[data-builder-source].active:not([data-builder-source="auto"])',
            ).length > 0;
          if (autoBtn) {
            autoBtn.classList.toggle("active", !anySpecific);
            autoBtn.setAttribute("aria-pressed", !anySpecific ? "true" : "false");
          }
        }
        syncBuilderPreferred();
        return;
      }

      const recipeBtn = event.target.closest("button[data-recipe]");
      if (recipeBtn) {
        const r = RECIPES[recipeBtn.dataset.recipe || ""];
        if (!r) return;
        const setVal = (id, val) => {
          const el = document.getElementById(id);
          if (el && val !== undefined && val !== null) el.value = val;
        };
        setVal("b-title", r.title);
        setVal("b-desc", r.description);
        setVal("b-focus", r.focus);
        setVal("b-lookback", String(r.lookback_days || 2));
        setArchetype(r.archetype || "topic");
        loadSourcesIntoComposer(r.sources);
        editorForm.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    builderForm?.addEventListener("submit", async (event) => {
      event.preventDefault();
      syncBuilderPreferred();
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
            setVal("b-focus", d.editorial?.focus || "");
            setVal("b-signal", d.editorial?.signal_bar || "");
            setVal("b-noise", d.editorial?.noise_filter || "");
            setVal("b-jargon", d.editorial?.jargon_audience || "");
            if (Array.isArray(d.editorial?.gauge_labels) && d.editorial.gauge_labels.length === 3) {
              setVal("b-gl-high", d.editorial.gauge_labels[0]);
              setVal("b-gl-mid", d.editorial.gauge_labels[1]);
              setVal("b-gl-low", d.editorial.gauge_labels[2]);
            }
            if (d.editorial?.gauge_rules) setVal("b-grules", d.editorial.gauge_rules);
            setVal("b-days", d.suggested_day_pattern || "daily");
            setVal("b-lookback", String(d.suggested_lookback_days || 2));
            setArchetype(d.archetype || "topic");
            const draftSources = Array.isArray(d.sources)
              ? d.sources
              : d.sources
                ? [d.sources]
                : [];
            loadSourcesIntoComposer(draftSources);
            if (statusEl) statusEl.textContent = "Draft applied below — review and save.";
            editorForm.scrollIntoView({ behavior: "smooth", block: "start" });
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
    const dismissEl = document.getElementById("reader-dismiss");
    const errSlot = document.getElementById("reader-error-slot");
    const caveatSlot = document.getElementById("reader-caveat-slot");
    const attSlot = document.getElementById("reader-attachments");
    const footerSlot = document.getElementById("reader-footer-slot");
    const fullLink = document.getElementById("reader-full");
    const freshBtn = document.getElementById("reader-fresh-preview");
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
      let fullHref = `/connections/runs/${encodeURIComponent(runId)}`;
      try {
        const url = new URL(window.location.href);
        url.searchParams.set("view", "history");
        url.searchParams.set("run", runId);
        window.history.replaceState(null, "", url.pathname + url.search);
        const keep = new URLSearchParams();
        for (const k of ["scope", "brief", "q", "days", "subscribed"]) {
          const v = url.searchParams.get(k);
          if (v) keep.set(k, v);
        }
        const qs = keep.toString();
        if (qs) fullHref = `${fullHref}?${qs}`;
      } catch (_) {}

      if (fullLink) fullLink.setAttribute("href", fullHref);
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
        if (freshBtn) {
          if (data.can_preview && data.brief_id) {
            freshBtn.dataset.previewBrief = data.brief_id;
            freshBtn.hidden = false;
          } else {
            delete freshBtn.dataset.previewBrief;
            freshBtn.hidden = true;
          }
        }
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
        if (dismissEl) {
          if (data.can_dismiss) {
            const f = document.createElement("form");
            f.className = "inline-form";
            f.method = "post";
            f.action = `/connections/runs/${encodeURIComponent(runId)}/dismiss`;
            f.dataset.async = "reload";
            const b = document.createElement("button");
            b.type = "submit";
            b.className = "button secondary btn-xs";
            b.textContent = "Dismiss";
            f.append(b);
            dismissEl.replaceChildren(f);
          } else {
            dismissEl.replaceChildren();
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
          const slug = data.brief_slug || "";
          settingsLink.setAttribute(
            "href",
            slug ? `/?view=briefs#brief-${encodeURIComponent(slug)}` : "/?view=briefs",
          );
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
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const tag = (event.target?.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select") return;
      if (event.key === "/") {
        const searchInput = document.querySelector('.history-search-form input[name="q"]');
        if (searchInput) {
          event.preventDefault();
          searchInput.focus();
          searchInput.select();
        }
        return;
      }
      if (!splitMQ.matches) return;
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
