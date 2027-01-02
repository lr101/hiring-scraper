(() => {
  const { normalizeRadiusOrigin, sanitizeTabUrl, createClient } = globalThis.radiusClient;

  class OperationSupersededError extends Error {
    constructor() {
      super("Operation superseded by a newer selection or navigation.");
      this.superseded = true;
    }
  }

  const els = {
    toggleConnect: document.getElementById("toggle-connect"),
    connectCard: document.getElementById("connect-card"),
    radiusUrl: document.getElementById("radius-url"),
    profilePickerWrap: document.getElementById("profile-picker-wrap"),
    profileSelect: document.getElementById("profile-select"),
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
    extraAttachmentsWrap: document.getElementById("extra-attachments-wrap"),
    extraAttachmentsList: document.getElementById("extra-attachments-list"),
    fillBtn: document.getElementById("fill-btn"),
    answerHint: document.getElementById("answer-hint"),
    answerBtn: document.getElementById("answer-btn"),
    appliedBtn: document.getElementById("applied-btn"),
    openRadiusBtn: document.getElementById("open-radius-btn"),
    reportCard: document.getElementById("report-card"),
    reportTitle: document.getElementById("report-title"),
    reportList: document.getElementById("report-list"),
  };

  let requestSeq = 0;
  let operationEpoch = 0;
  let state = {
    origin: "",
    profileId: null,
    availableProfiles: [],
    tabId: null,
    tabUrl: "",
    context: null,
    lastScan: null,
    loadingContext: false,
    extraAttachmentSelection: {},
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

  async function revokeOriginPermission(origin) {
    if (!origin || !chrome.permissions?.remove) return;
    try {
      await chrome.permissions.remove({ origins: [`${origin}/*`] });
    } catch {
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

  async function assertTabUnchanged(expectedTabId, expectedUrl) {
    const tab = await activeTab();
    if (!tab || tab.id !== expectedTabId || (tab.url || "") !== expectedUrl) {
      throw new Error("The active page changed while working. Open the popup again to verify the target form.");
    }
  }

  function checkSyncOperation(opEpoch, snap) {
    const currentJobId = state.context?.selected_job?.job_id ?? null;
    if (
      opEpoch !== operationEpoch
      || state.origin !== snap.origin
      || state.profileId !== snap.profileId
      || currentJobId !== (snap.jobId ?? null)
    ) {
      throw new OperationSupersededError();
    }
  }

  async function assertOperationCurrent(opEpoch, snap) {
    checkSyncOperation(opEpoch, snap);
    await assertTabUnchanged(snap.tabId, snap.tabUrl);
    checkSyncOperation(opEpoch, snap);
  }

  async function runGuardedInTab(opEpoch, snap, func, args = []) {
    await assertOperationCurrent(opEpoch, snap);
    await ensureAutofillInjected(snap.tabId);
    await assertOperationCurrent(opEpoch, snap);
    const results = await chrome.scripting.executeScript({
      target: { tabId: snap.tabId },
      func,
      args,
    });
    return results?.[0]?.result ?? null;
  }

  function renderExtraAttachments(selected) {
    els.extraAttachmentsList.textContent = "";
    const extras = (selected?.documents || []).filter((doc) => !doc.default_attach);
    els.extraAttachmentsWrap.hidden = extras.length === 0;
    for (const doc of extras) {
      const label = document.createElement("label");
      label.className = "attachment-check";
      const box = document.createElement("input");
      box.type = "checkbox";
      box.checked = Boolean(state.extraAttachmentSelection[doc.key]);
      box.addEventListener("change", () => {
        state.extraAttachmentSelection[doc.key] = box.checked;
      });
      const text = document.createElement("span");
      text.textContent = doc.filename;
      label.appendChild(box);
      label.appendChild(text);
      els.extraAttachmentsList.appendChild(label);
    }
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
      const defaultDocs = (selected.documents || []).filter((doc) => doc.default_attach).length;
      const preCount = (selected.pregenerated_answers || []).filter((a) => a.status === "answered").length;
      const parts = [selected.company_name || "Employer", `${defaultDocs} PDF${defaultDocs === 1 ? "" : "s"}`];
      if (preCount > 0) parts.push(`${preCount} pre-drafted`);
      els.jobCompany.textContent = parts.join(" · ");
    }
    renderExtraAttachments(selected);

    const sanitizedTabUrl = sanitizeTabUrl(state.tabUrl, state.origin);
    const isGeneric = globalThis.radiusClient?.isGenericWithoutIdentity;
    const canOpenEmployer = Boolean(
      selected?.apply_url &&
      !isArbeitsagenturUrl(selected.apply_url) &&
      isArbeitsagenturUrl(state.tabUrl)
    );
    const canLinkPage = Boolean(
      selected &&
      sanitizedTabUrl &&
      !isArbeitsagenturUrl(sanitizedTabUrl) &&
      (!isGeneric || !isGeneric(sanitizedTabUrl)) &&
      selected.apply_url !== sanitizedTabUrl
    );
    els.openEmployerBtn.hidden = !canOpenEmployer;
    els.linkUrlBtn.hidden = !canLinkPage;
    els.urlActions.hidden = !canOpenEmployer && !canLinkPage;

    const busy = state.loadingContext;
    const usablePage = Boolean(sanitizedTabUrl);
    const alreadyApplied = selected && ["waiting_for_reply", "automated_application", "interview", "accepted"].includes(selected.stage);
    els.appliedBtn.disabled = busy || !selected || alreadyApplied;
    els.appliedBtn.textContent = alreadyApplied ? "Applied ✓" : "Mark as applied";
    els.openRadiusBtn.disabled = busy || !selected;
    els.fillBtn.disabled = busy || !usablePage;
    els.answerBtn.disabled = busy || !selected || !ctx.ai_connected || !usablePage;
    if (state.lastScan) {
      const n = state.lastScan.remainingQuestions.length;
      els.answerBtn.textContent = n > 0 ? `Answer extra questions (${n})` : "Scan & answer extra questions";
    } else {
      els.answerBtn.textContent = "Answer extra questions";
    }
  }

  async function refreshContext(explicitJobId = null) {
    const seq = ++requestSeq;
    operationEpoch++;
    setError("");
    if (!state.origin || !state.profileId) {
      state.context = null;
      els.connectCard.hidden = false;
      els.workspace.hidden = true;
      return false;
    }
    state.loadingContext = true;
    state.lastScan = null;
    if (state.context) {
      state.context = { ...state.context, selected_job: null };
      renderJobUI();
    }
    const tab = await activeTab();
    if (seq !== requestSeq) return false;
    state.tabId = tab?.id ?? null;
    state.tabUrl = tab?.url || "";
    let succeeded = false;
    try {
      const client = createClient(state.origin);
      const nextContext = await client.getContext(state.profileId, {
        url: state.tabUrl,
        jobId: explicitJobId,
      });
      if (seq !== requestSeq) return false;
      state.context = nextContext;
      state.extraAttachmentSelection = {};
      els.connectCard.hidden = true;
      els.disconnectBtn.hidden = false;
      succeeded = true;
    } catch (reason) {
      if (seq !== requestSeq) return false;
      state.context = null;
      state.lastScan = null;
      state.extraAttachmentSelection = {};
      els.reportCard.hidden = true;
      setError(reason instanceof Error ? reason.message : "Could not reach Radius.");
      els.connectCard.hidden = false;
    } finally {
      if (seq === requestSeq) {
        state.loadingContext = false;
        renderJobUI();
      }
    }
    return succeeded;
  }

  function showProfilePicker(items) {
    state.availableProfiles = items;
    els.profileSelect.textContent = "";
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Choose your profile…";
    els.profileSelect.appendChild(placeholder);
    for (const item of items) {
      const opt = document.createElement("option");
      opt.value = String(item.id);
      opt.textContent = item.name || `Profile ${item.id}`;
      els.profileSelect.appendChild(opt);
    }
    els.profilePickerWrap.hidden = false;
  }

  async function finalizeProfileConnection(origin, profile) {
    const previousOrigin = state.origin;
    operationEpoch++;
    state.context = null;
    state.lastScan = null;
    state.extraAttachmentSelection = {};
    els.reportCard.hidden = true;
    els.profilePickerWrap.hidden = true;
    state.origin = origin;
    state.profileId = profile.id;
    renderJobUI();
    const ok = await refreshContext();
    if (!ok) {
      state.origin = "";
      state.profileId = null;
      state.context = null;
      renderJobUI();
      if (origin !== previousOrigin) {
        await revokeOriginPermission(origin);
      }
      setStatus("");
      return;
    }
    await chrome.storage.local.set({ radiusOrigin: origin, radiusProfileId: profile.id });
    if (previousOrigin && previousOrigin !== origin) {
      await revokeOriginPermission(previousOrigin);
    }
    setStatus(`Connected to ${new URL(origin).host} as ${profile.name}.`);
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
    const previousOrigin = state.origin;
    let granted = false;
    try {
      granted = await chrome.permissions.request({ origins: [`${origin}/*`] });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not request host permission.");
      return;
    }
    if (!granted) {
      setError("Permission to reach your Radius server was declined.");
      return;
    }
    els.connectBtn.disabled = true;
    try {
      const client = createClient(origin);
      const data = await client.listProfiles();
      const items = data?.items || [];
      if (!items.length) throw new Error("No Radius profile found. Create your profile in Radius first.");
      if (items.length === 1) {
        await finalizeProfileConnection(origin, items[0]);
      } else {
        const chosenId = Number(els.profileSelect.value);
        const chosen = items.find((item) => item.id === chosenId);
        if (chosen) {
          await finalizeProfileConnection(origin, chosen);
        } else {
          showProfilePicker(items);
          setStatus("Select your profile, then click Connect again.");
        }
      }
    } catch (reason) {
      if (origin !== previousOrigin) {
        await revokeOriginPermission(origin);
      }
      setError(reason instanceof Error ? reason.message : "Could not connect to Radius.");
    } finally {
      els.connectBtn.disabled = false;
    }
  }

  async function disconnect() {
    const stored = await chrome.storage.local.get(["radiusOrigin"]);
    const originsToRevoke = [...new Set([state.origin, stored?.radiusOrigin].filter(Boolean))];
    requestSeq++;
    operationEpoch++;
    await chrome.storage.local.remove(["radiusOrigin", "radiusProfileId"]);
    for (const origin of originsToRevoke) {
      await revokeOriginPermission(origin);
    }
    state = {
      origin: "",
      profileId: null,
      availableProfiles: [],
      tabId: state.tabId,
      tabUrl: state.tabUrl,
      context: null,
      lastScan: null,
      loadingContext: false,
      extraAttachmentSelection: {},
    };
    els.profilePickerWrap.hidden = true;
    els.disconnectBtn.hidden = true;
    els.connectCard.hidden = false;
    els.workspace.hidden = true;
    els.reportCard.hidden = true;
    setStatus("Disconnected from Radius.");
    setError("");
  }

  async function fillAndAttach() {
    if (!state.tabId || !state.context || state.loadingContext) return;
    const opEpoch = operationEpoch;
    const snap = {
      origin: state.origin,
      profileId: state.profileId,
      jobId: state.context.selected_job?.job_id ?? null,
      tabId: state.tabId,
      tabUrl: state.tabUrl,
      profileFacts: structuredClone(state.context.profile_facts || {}),
      pregenerated: structuredClone(state.context.selected_job?.pregenerated_answers || []),
      docs: (state.context.selected_job?.documents || []).filter(
        (doc) => doc.default_attach || Boolean(state.extraAttachmentSelection[doc.key])
      ),
    };
    setError("");
    setStatus("Filling known fields…");
    els.fillBtn.disabled = true;
    els.answerBtn.disabled = true;
    try {
      const scan = await runGuardedInTab(
        opEpoch,
        snap,
        (facts, pre, expectedUrl) => {
          if (typeof location !== "undefined" && expectedUrl && location.href !== expectedUrl) return null;
          return globalThis.radiusAutofill.scanAndFill(document, facts, pre, { fill: true });
        },
        [snap.profileFacts, snap.pregenerated, snap.tabUrl],
      );
      await assertOperationCurrent(opEpoch, snap);
      if (!scan) throw new OperationSupersededError();
      state.lastScan = scan;
      const reportItems = [];
      if (scan?.filled?.length) {
        reportItems.push({ text: `Filled ${scan.filled.length} profile field${scan.filled.length === 1 ? "" : "s"}.` });
      }
      if (scan?.prefilled?.length) {
        reportItems.push({ text: `Filled ${scan.prefilled.length} pre-drafted answer${scan.prefilled.length === 1 ? "" : "s"}.` });
      }

      if (snap.docs.length && scan?.fileSlotCount > 0) {
        setStatus("Attaching tailored PDFs…");
        const client = createClient(snap.origin);
        const downloaded = [];
        const failedDownloads = [];
        for (const doc of snap.docs) {
          await assertOperationCurrent(opEpoch, snap);
          try {
            const base64 = await client.fetchPdfBase64(doc.download_path);
            downloaded.push({ key: doc.key, filename: doc.filename, base64 });
          } catch (downloadErr) {
            failedDownloads.push({
              filename: doc.filename,
              reason: downloadErr instanceof Error ? downloadErr.message : "download failed",
            });
          }
        }
        if (downloaded.length) {
          const uploadRes = await runGuardedInTab(
            opEpoch,
            snap,
            (items, expectedUrl) => {
              if (typeof location !== "undefined" && expectedUrl && location.href !== expectedUrl) return null;
              return globalThis.radiusAutofill.attachPdfs(document, items);
            },
            [downloaded, snap.tabUrl],
          );
          await assertOperationCurrent(opEpoch, snap);
          if (!uploadRes) throw new OperationSupersededError();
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
        for (const failed of failedDownloads) {
          reportItems.push({
            text: `Could not download ${failed.filename}: ${failed.reason}`,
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
      await assertOperationCurrent(opEpoch, snap);
      setReport("Filled for your review", reportItems);
      setStatus("Done. Review every field before submitting.");
    } catch (reason) {
      if (reason?.superseded) return;
      setError(reason instanceof Error ? reason.message : "Could not fill this page.");
      setStatus("");
    } finally {
      if (opEpoch === operationEpoch) renderJobUI();
    }
  }

  async function answerExtraQuestions() {
    const selected = state.context?.selected_job;
    if (!state.tabId || !selected || state.loadingContext) return;
    const opEpoch = operationEpoch;
    const snap = {
      origin: state.origin,
      profileId: state.profileId,
      jobId: selected.job_id,
      tabId: state.tabId,
      tabUrl: state.tabUrl,
      profileFacts: structuredClone(state.context.profile_facts || {}),
      hasVerifiedCoverLetter: (selected.documents || []).some((doc) => doc.key === "cover_letter"),
      hint: els.answerHint.value.trim(),
    };
    setError("");
    setStatus("Reading remaining form questions…");
    els.fillBtn.disabled = true;
    els.answerBtn.disabled = true;
    try {
      const scan = await runGuardedInTab(
        opEpoch,
        snap,
        (facts, pre, expectedUrl) => {
          if (typeof location !== "undefined" && expectedUrl && location.href !== expectedUrl) return null;
          return globalThis.radiusAutofill.scanAndFill(document, facts, pre, { fill: false });
        },
        [snap.profileFacts, [], snap.tabUrl],
      );
      await assertOperationCurrent(opEpoch, snap);
      if (!scan) throw new OperationSupersededError();
      state.lastScan = scan;
      const questions = scan?.remainingQuestions || [];
      if (!questions.length) {
        setStatus("No unanswered custom questions found on this page.");
        return;
      }
      const payloadQuestions = snap.hint ? questions.map((q) => ({ ...q, hint: snap.hint })) : questions;
      setStatus(`Drafting grounded answers for ${questions.length} field${questions.length === 1 ? "" : "s"}…`);
      const client = createClient(snap.origin);
      const response = await client.draftFormAnswers(snap.profileId, snap.jobId, {
        questions: payloadQuestions,
        page_url: snap.tabUrl,
        page_tone: scan.tone || "auto",
        has_cover_letter_upload: Boolean(scan.hasCoverLetterUpload && snap.hasVerifiedCoverLetter),
      });
      const applyRes = await runGuardedInTab(
        opEpoch,
        snap,
        (answers, expectedUrl) => {
          if (typeof location !== "undefined" && expectedUrl && location.href !== expectedUrl) return null;
          return globalThis.radiusAutofill.applyFormAnswers(document, answers);
        },
        [response.answers || [], snap.tabUrl],
      );
      await assertOperationCurrent(opEpoch, snap);
      if (!applyRes) throw new OperationSupersededError();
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
    } catch (reason) {
      if (reason?.superseded) return;
      setError(reason instanceof Error ? reason.message : "Could not draft answers.");
      setStatus("");
    } finally {
      if (opEpoch === operationEpoch) renderJobUI();
    }
  }

  async function linkCurrentUrl() {
    const selected = state.context?.selected_job;
    if (!selected || !state.tabUrl || state.loadingContext) return;
    const opEpoch = operationEpoch;
    const snap = {
      origin: state.origin,
      profileId: state.profileId,
      jobId: selected.job_id,
      tabId: state.tabId,
      tabUrl: state.tabUrl,
    };
    setError("");
    els.linkUrlBtn.disabled = true;
    try {
      const client = createClient(snap.origin);
      await client.saveApplyUrl(snap.profileId, snap.jobId, snap.tabUrl);
      await assertOperationCurrent(opEpoch, snap);
      setStatus("Saved this employer URL to Radius.");
      await refreshContext(snap.jobId);
    } catch (reason) {
      if (reason?.superseded) return;
      setError(reason instanceof Error ? reason.message : "Could not save this URL.");
      els.linkUrlBtn.disabled = false;
    }
  }

  async function markApplied() {
    const selected = state.context?.selected_job;
    if (!selected || state.loadingContext) return;
    const opEpoch = operationEpoch;
    const snap = {
      origin: state.origin,
      profileId: state.profileId,
      jobId: selected.job_id,
      tabId: state.tabId,
      tabUrl: state.tabUrl,
    };
    setError("");
    els.appliedBtn.disabled = true;
    try {
      const client = createClient(snap.origin);
      await client.markApplied(snap.profileId, snap.jobId);
      await assertOperationCurrent(opEpoch, snap);
      setStatus("Marked as Applied in Journey.");
      await refreshContext(snap.jobId);
    } catch (reason) {
      if (reason?.superseded) return;
      setError(reason instanceof Error ? reason.message : "Could not update Journey.");
      els.appliedBtn.disabled = false;
    }
  }

  els.toggleConnect.addEventListener("click", () => {
    els.connectCard.hidden = !els.connectCard.hidden;
  });
  els.radiusUrl.addEventListener("input", () => {
    els.profilePickerWrap.hidden = true;
    els.profileSelect.textContent = "";
  });
  els.connectBtn.addEventListener("click", () => void connect());
  els.disconnectBtn.addEventListener("click", () => void disconnect());
  els.jobSelect.addEventListener("change", () => {
    const id = Number(els.jobSelect.value);
    state.lastScan = null;
    operationEpoch++;
    if (id > 0) {
      void refreshContext(id);
    } else if (state.context) {
      requestSeq++;
      state.loadingContext = false;
      state.context = { ...state.context, selected_job: null };
      state.extraAttachmentSelection = {};
      renderJobUI();
    }
  });
  els.openEmployerBtn.addEventListener("click", () => {
    const url = state.context?.selected_job?.apply_url;
    if (url && isHttpUrl(url)) void chrome.tabs.create({ url });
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
