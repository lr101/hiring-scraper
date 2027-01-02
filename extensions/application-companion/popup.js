(() => {
  const { normalizeRadiusOrigin, createClient } = globalThis.radiusClient;

  const els = {
    toggleConnect: document.getElementById("toggle-connect"),
    connectCard: document.getElementById("connect-card"),
    radiusUrl: document.getElementById("radius-url"),
    connectBtn: document.getElementById("connect-btn"),
    disconnectBtn: document.getElementById("disconnect-btn"),
    statusBanner: document.getElementById("status-banner"),
    errorBanner: document.getElementById("error-banner"),
    workspace: document.getElementById("workspace"),
    jobSelect: document.getElementById("job-select"),
    jobMeta: document.getElementById("job-meta"),
    jobTitle: document.getElementById("job-title"),
    jobCompany: document.getElementById("job-company"),
    urlActions: document.getElementById("url-actions"),
    openEmployerBtn: document.getElementById("open-employer-btn"),
    linkUrlBtn: document.getElementById("link-url-btn"),
    fillBtn: document.getElementById("fill-btn"),
    answerHint: document.getElementById("answer-hint"),
    answerBtn: document.getElementById("answer-btn"),
    appliedBtn: document.getElementById("applied-btn"),
    openRadiusBtn: document.getElementById("open-radius-btn"),
    reportCard: document.getElementById("report-card"),
    reportTitle: document.getElementById("report-title"),
    reportList: document.getElementById("report-list"),
  };

  let state = {
    origin: "",
    profileId: null,
    tabId: null,
    tabUrl: "",
    context: null,
    lastScan: null,
  };

  function setStatus(text = "") {
    els.statusBanner.textContent = text;
    els.statusBanner.hidden = !text;
  }

  function setError(text = "") {
    els.errorBanner.textContent = text;
    els.errorBanner.hidden = !text;
  }

  function setReport(title, items) {
    els.reportTitle.textContent = title;
    els.reportList.textContent = "";
    for (const item of items) {
      const li = document.createElement("li");
      li.textContent = item.text;
      if (item.warn) li.className = "is-warn";
      els.reportList.appendChild(li);
    }
    els.reportCard.hidden = items.length === 0;
  }

  function isArbeitsagenturUrl(url) {
    try {
      const host = new URL(url).hostname.toLowerCase();
      return host === "arbeitsagentur.de" || host.endsWith(".arbeitsagentur.de");
    } catch {
      return false;
    }
  }

  function isHttpUrl(url) {
    try {
      const parsed = new URL(url);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch {
      return false;
    }
  }

  async function activeTab() {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    return tab || null;
  }

  async function ensureAutofillInjected(tabId) {
    await chrome.scripting.executeScript({
      target: { tabId },
      files: ["autofill.js"],
    });
  }

  async function runInTab(tabId, func, args = []) {
    await ensureAutofillInjected(tabId);
    const results = await chrome.scripting.executeScript({
      target: { tabId },
      func,
      args,
    });
    return results?.[0]?.result ?? null;
  }

  function renderJobUI() {
    const ctx = state.context;
    if (!ctx) {
      els.workspace.hidden = true;
      return;
    }
    els.workspace.hidden = false;
    els.jobSelect.textContent = "";

    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = ctx.recent_jobs?.length ? "Choose an active job…" : "No active Journey jobs";
    els.jobSelect.appendChild(placeholder);

    const seen = new Set();
    const list = [];
    if (ctx.selected_job) {
      list.push(ctx.selected_job);
      seen.add(ctx.selected_job.job_id);
    }
    for (const item of ctx.recent_jobs || []) {
      if (!seen.has(item.job_id)) {
        list.push(item);
        seen.add(item.job_id);
      }
    }
    for (const job of list) {
      const option = document.createElement("option");
      option.value = String(job.job_id);
      option.textContent = `${job.title} — ${job.company_name || "Employer"}`;
      if (ctx.selected_job && ctx.selected_job.job_id === job.job_id) option.selected = true;
      els.jobSelect.appendChild(option);
    }

    const selected = ctx.selected_job;
    els.jobMeta.hidden = !selected;
    if (selected) {
      els.jobTitle.textContent = selected.title;
      const docCount = selected.documents?.length || 0;
      const preCount = (selected.pregenerated_answers || []).filter((a) => a.status === "answered").length;
      const parts = [selected.company_name || "Employer", `${docCount} PDF${docCount === 1 ? "" : "s"}`];
      if (preCount > 0) parts.push(`${preCount} pre-drafted`);
      els.jobCompany.textContent = parts.join(" · ");
    }

    const canOpenEmployer = Boolean(
      selected?.apply_url &&
      !isArbeitsagenturUrl(selected.apply_url) &&
      isArbeitsagenturUrl(state.tabUrl)
    );
    const sameOriginAsRadius = (() => {
      try {
        return new URL(state.tabUrl).origin === state.origin;
      } catch {
        return false;
      }
    })();
    const canLinkPage = Boolean(
      selected &&
      isHttpUrl(state.tabUrl) &&
      !isArbeitsagenturUrl(state.tabUrl) &&
      !sameOriginAsRadius &&
      selected.apply_url !== state.tabUrl
    );
    els.openEmployerBtn.hidden = !canOpenEmployer;
    els.linkUrlBtn.hidden = !canLinkPage;
    els.urlActions.hidden = !canOpenEmployer && !canLinkPage;

    const alreadyApplied = selected && ["waiting_for_reply", "automated_application", "interview", "accepted"].includes(selected.stage);
    els.appliedBtn.disabled = !selected || alreadyApplied;
    els.appliedBtn.textContent = alreadyApplied ? "Applied ✓" : "Mark as applied";
    els.openRadiusBtn.disabled = !selected;
    els.fillBtn.disabled = !isHttpUrl(state.tabUrl) || sameOriginAsRadius;
    els.answerBtn.disabled = !selected || !ctx.ai_connected || !isHttpUrl(state.tabUrl) || sameOriginAsRadius;
    if (state.lastScan) {
      const n = state.lastScan.remainingQuestions.length;
      els.answerBtn.textContent = n > 0 ? `Answer extra questions (${n})` : "Scan & answer extra questions";
    } else {
      els.answerBtn.textContent = "Answer extra questions";
    }
  }

  async function refreshContext(explicitJobId = null) {
    setError("");
    if (!state.origin || !state.profileId) {
      els.connectCard.hidden = false;
      els.workspace.hidden = true;
      return;
    }
    const tab = await activeTab();
    state.tabId = tab?.id ?? null;
    state.tabUrl = tab?.url || "";
    try {
      const client = createClient(state.origin);
      state.context = await client.getContext(state.profileId, {
        url: state.tabUrl,
        jobId: explicitJobId,
      });
      els.connectCard.hidden = true;
      els.disconnectBtn.hidden = false;
      renderJobUI();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not reach Radius.");
      els.connectCard.hidden = false;
    }
  }

  async function connect() {
    setError("");
    setStatus("");
    let origin;
    try {
      origin = normalizeRadiusOrigin(els.radiusUrl.value);
    } catch (reason) {
      setError(reason.message);
      return;
    }
    const granted = await chrome.permissions.request({ origins: [`${origin}/*`] });
    if (!granted) {
      setError("Permission to reach your Radius server was declined.");
      return;
    }
    els.connectBtn.disabled = true;
    try {
      const client = createClient(origin);
      const data = await client.listProfiles();
      const first = data?.items?.[0];
      if (!first?.id) throw new Error("No Radius profile found. Create your profile in Radius first.");
      state.origin = origin;
      state.profileId = first.id;
      await chrome.storage.local.set({ radiusOrigin: origin, radiusProfileId: first.id });
      setStatus(`Connected to ${new URL(origin).host} as ${first.name}.`);
      await refreshContext();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not connect to Radius.");
    } finally {
      els.connectBtn.disabled = false;
    }
  }

  async function disconnect() {
    await chrome.storage.local.remove(["radiusOrigin", "radiusProfileId"]);
    state = { origin: "", profileId: null, tabId: state.tabId, tabUrl: state.tabUrl, context: null, lastScan: null };
    els.disconnectBtn.hidden = true;
    els.connectCard.hidden = false;
    els.workspace.hidden = true;
    els.reportCard.hidden = true;
    setStatus("Disconnected from Radius.");
    setError("");
  }

  async function fillAndAttach() {
    if (!state.tabId || !state.context) return;
    setError("");
    setStatus("Filling known fields…");
    els.fillBtn.disabled = true;
    try {
      const profileFacts = state.context.profile_facts || {};
      const pregenerated = state.context.selected_job?.pregenerated_answers || [];
      const scan = await runInTab(
        state.tabId,
        (facts, pre) => globalThis.radiusAutofill.scanAndFill(document, facts, pre, { fill: true }),
        [profileFacts, pregenerated],
      );
      state.lastScan = scan;
      const reportItems = [];
      if (scan?.filled?.length) {
        reportItems.push({ text: `Filled ${scan.filled.length} profile field${scan.filled.length === 1 ? "" : "s"}.` });
      }
      if (scan?.prefilled?.length) {
        reportItems.push({ text: `Filled ${scan.prefilled.length} pre-drafted answer${scan.prefilled.length === 1 ? "" : "s"}.` });
      }

      const docs = state.context.selected_job?.documents || [];
      if (docs.length && scan?.fileSlotCount > 0) {
        setStatus("Attaching tailored PDFs…");
        const client = createClient(state.origin);
        const downloaded = [];
        for (const doc of docs) {
          const base64 = await client.fetchPdfBase64(doc.download_path);
          downloaded.push({ key: doc.key, filename: doc.filename, base64 });
        }
        const uploadRes = await runInTab(
          state.tabId,
          (items) => globalThis.radiusAutofill.attachPdfs(document, items),
          [downloaded],
        );
        if (uploadRes?.attached?.length) {
          reportItems.push({ text: `Attached: ${uploadRes.attached.map((f) => f.filename).join(", ")}.` });
        }
        if (uploadRes?.skipped?.length) {
          reportItems.push({
            text: `Not attached automatically: ${uploadRes.skipped.map((f) => f.filename).join(", ")} (upload manually).`,
            warn: true,
          });
        }
      }

      if (scan?.remainingQuestions?.length) {
        reportItems.push({
          text: `${scan.remainingQuestions.length} custom question${scan.remainingQuestions.length === 1 ? "" : "s"} left — click "Answer extra questions".`,
        });
      }
      if (!reportItems.length) {
        reportItems.push({ text: "No empty fillable fields were detected on this page." });
      }
      setReport("Filled for your review", reportItems);
      setStatus("Done. Review every field before submitting.");
      renderJobUI();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not fill this page.");
      setStatus("");
    } finally {
      els.fillBtn.disabled = false;
    }
  }

  async function answerExtraQuestions() {
    const selected = state.context?.selected_job;
    if (!state.tabId || !selected) return;
    setError("");
    setStatus("Reading remaining form questions…");
    els.answerBtn.disabled = true;
    try {
      const scan = await runInTab(
        state.tabId,
        (facts, pre) => globalThis.radiusAutofill.scanAndFill(document, facts, pre, { fill: false }),
        [state.context.profile_facts || {}, []],
      );
      state.lastScan = scan;
      const questions = scan?.remainingQuestions || [];
      if (!questions.length) {
        setStatus("No unanswered custom questions found on this page.");
        renderJobUI();
        return;
      }
      const hint = els.answerHint.value.trim();
      const payloadQuestions = hint ? questions.map((q) => ({ ...q, hint })) : questions;
      setStatus(`Drafting grounded answers for ${questions.length} field${questions.length === 1 ? "" : "s"}…`);
      const client = createClient(state.origin);
      const response = await client.draftFormAnswers(state.profileId, selected.job_id, {
        questions: payloadQuestions,
        page_url: state.tabUrl,
        page_tone: scan.tone || "auto",
        has_cover_letter_upload: Boolean(scan.hasCoverLetterUpload),
      });
      const applyRes = await runInTab(
        state.tabId,
        (answers) => globalThis.radiusAutofill.applyFormAnswers(document, answers),
        [response.answers || []],
      );
      const items = [];
      for (const ok of applyRes?.applied || []) {
        items.push({ text: `Filled: ${ok.label}` });
      }
      for (const missing of applyRes?.needsUser || []) {
        items.push({ text: `Needs you — ${missing.label}: ${missing.reason}`, warn: true });
      }
      for (const skip of applyRes?.skipped || []) {
        items.push({ text: `Skipped — ${skip.label} (${skip.reason})`, warn: true });
      }
      setReport("Extra questions", items);
      setStatus("Review drafted answers carefully before submitting.");
      renderJobUI();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not draft answers.");
      setStatus("");
    } finally {
      els.answerBtn.disabled = false;
    }
  }

  async function linkCurrentUrl() {
    const selected = state.context?.selected_job;
    if (!selected || !state.tabUrl) return;
    setError("");
    els.linkUrlBtn.disabled = true;
    try {
      const client = createClient(state.origin);
      await client.saveApplyUrl(state.profileId, selected.job_id, state.tabUrl);
      setStatus("Saved this employer URL to Radius.");
      await refreshContext(selected.job_id);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not save this URL.");
    } finally {
      els.linkUrlBtn.disabled = false;
    }
  }

  async function markApplied() {
    const selected = state.context?.selected_job;
    if (!selected) return;
    setError("");
    els.appliedBtn.disabled = true;
    try {
      const client = createClient(state.origin);
      await client.markApplied(state.profileId, selected.job_id);
      setStatus("Marked as Applied in Journey.");
      await refreshContext(selected.job_id);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not update Journey.");
      els.appliedBtn.disabled = false;
    }
  }

  els.toggleConnect.addEventListener("click", () => {
    els.connectCard.hidden = !els.connectCard.hidden;
  });
  els.connectBtn.addEventListener("click", () => void connect());
  els.disconnectBtn.addEventListener("click", () => void disconnect());
  els.jobSelect.addEventListener("change", () => {
    const id = Number(els.jobSelect.value);
    state.lastScan = null;
    if (id > 0) void refreshContext(id);
  });
  els.openEmployerBtn.addEventListener("click", () => {
    const url = state.context?.selected_job?.apply_url;
    if (url) void chrome.tabs.create({ url });
  });
  els.linkUrlBtn.addEventListener("click", () => void linkCurrentUrl());
  els.fillBtn.addEventListener("click", () => void fillAndAttach());
  els.answerBtn.addEventListener("click", () => void answerExtraQuestions());
  els.appliedBtn.addEventListener("click", () => void markApplied());
  els.openRadiusBtn.addEventListener("click", () => {
    const selected = state.context?.selected_job;
    if (selected && state.origin) {
      const href = `${state.origin}/jobs/${selected.job_id}/apply?profile_id=${state.profileId}`;
      void chrome.tabs.create({ url: href });
    }
  });

  async function init() {
    const stored = await chrome.storage.local.get(["radiusOrigin", "radiusProfileId"]);
    state.origin = stored.radiusOrigin || "";
    state.profileId = stored.radiusProfileId || null;
    els.radiusUrl.value = state.origin || "";
    if (state.origin && state.profileId) {
      els.disconnectBtn.hidden = false;
      await refreshContext();
    } else {
      els.connectCard.hidden = false;
    }
  }

  void init();
})();
