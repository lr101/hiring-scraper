(() => {
  function normalizeRadiusOrigin(raw) {
    const text = String(raw || "").trim();
    if (!text) throw new Error("Enter your Radius address (e.g. https://radius.example.com).");
    const withScheme = /^https?:\/\//i.test(text) ? text : `https://${text}`;
    let parsed;
    try {
      parsed = new URL(withScheme);
    } catch {
      throw new Error("Enter a valid Radius URL.");
    }
    const isLocal = parsed.hostname === "localhost" || parsed.hostname === "127.0.0.1";
    if (parsed.protocol !== "https:" && !(parsed.protocol === "http:" && isLocal)) {
      throw new Error("Use https:// for remote Radius servers (http:// is allowed only for localhost).");
    }
    return parsed.origin;
  }

  async function requestJson(origin, path, options = {}) {
    const response = await fetch(`${origin}${path}`, {
      credentials: "include",
      ...options,
      headers: {
        Accept: "application/json",
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.headers || {}),
      },
    });
    const text = await response.text();
    let payload = null;
    try {
      payload = text ? JSON.parse(text) : null;
    } catch {
      payload = null;
    }
    if (!response.ok) {
      const detail = payload?.detail || payload?.message || `Radius returned HTTP ${response.status}.`;
      throw new Error(typeof detail === "string" ? detail : `Radius returned HTTP ${response.status}.`);
    }
    return payload;
  }

  async function fetchPdfBase64(origin, path) {
    const response = await fetch(`${origin}${path}`, { credentials: "include" });
    if (!response.ok) throw new Error(`Could not download PDF (HTTP ${response.status}).`);
    const bytes = new Uint8Array(await response.arrayBuffer());
    let binary = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
    }
    return btoa(binary);
  }

  function createClient(rawOrigin) {
    const origin = normalizeRadiusOrigin(rawOrigin);
    return {
      origin,
      listProfiles: () => requestJson(origin, "/api/v1/profiles"),
      getContext: (profileId, { url = "", jobId = null } = {}) => {
        const params = new URLSearchParams();
        if (url) params.set("url", url);
        if (jobId) params.set("job_id", String(jobId));
        return requestJson(origin, `/api/v1/profiles/${profileId}/companion/context?${params.toString()}`);
      },
      saveApplyUrl: (profileId, jobId, url) =>
        requestJson(origin, `/api/v1/profiles/${profileId}/jobs/${jobId}/apply-url`, {
          method: "POST",
          body: JSON.stringify({ url }),
        }),
      draftFormAnswers: (profileId, jobId, payload) =>
        requestJson(origin, `/api/v1/profiles/${profileId}/jobs/${jobId}/form-answers`, {
          method: "POST",
          body: JSON.stringify(payload),
        }),
      markApplied: (profileId, jobId) =>
        requestJson(origin, `/api/v1/profiles/${profileId}/applications/${jobId}`, {
          method: "PUT",
          body: JSON.stringify({ status: "waiting_for_reply" }),
        }),
      fetchPdfBase64: (downloadPath) => fetchPdfBase64(origin, downloadPath),
    };
  }

  const api = { normalizeRadiusOrigin, createClient };
  globalThis.radiusClient = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})();
