(() => {
  const SENSITIVE_PARAMS = new Set([
    "token", "access_token", "id_token", "refresh_token", "auth", "auth_token",
    "key", "api_key", "apikey", "secret", "password", "pass", "pwd", "code",
    "session", "session_id", "sessionid", "sid", "sig", "signature", "jwt",
    "gclid", "fbclid", "msclkid", "trk", "gh_src",
  ]);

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

  function stripSensitiveParams(rawQuery) {
    const kept = new URLSearchParams();
    for (const [k, v] of new URLSearchParams(rawQuery).entries()) {
      const lower = k.toLowerCase();
      if (lower.startsWith("utm_") || SENSITIVE_PARAMS.has(lower)) continue;
      kept.append(k, v);
    }
    return kept.toString();
  }

  function sanitizeTabUrl(raw, radiusOrigin = "") {
    if (!raw || typeof raw !== "string") return "";
    let parsed;
    try {
      parsed = new URL(raw);
    } catch {
      return "";
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
    if (radiusOrigin && parsed.origin === radiusOrigin) return "";
    const query = stripSensitiveParams(parsed.search);
    let hash = "";
    if (parsed.hash && (parsed.hash.startsWith("#/") || parsed.hash.startsWith("#!"))) {
      const qIdx = parsed.hash.indexOf("?");
      if (qIdx >= 0) {
        const hashPath = parsed.hash.slice(0, qIdx);
        const cleanHashQuery = stripSensitiveParams(parsed.hash.slice(qIdx + 1));
        hash = cleanHashQuery ? `${hashPath}?${cleanHashQuery}` : hashPath;
      } else {
        hash = parsed.hash;
      }
    }
    return `${parsed.origin}${parsed.pathname}${query ? `?${query}` : ""}${hash}`.slice(0, 2000);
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
    const contentType = (response.headers?.get?.("content-type") || "").toLowerCase();
    if (contentType && !contentType.includes("application/pdf")) {
      throw new Error("Radius returned a non-PDF response; check your Radius sign-in.");
    }
    const bytes = new Uint8Array(await response.arrayBuffer());
    const header = String.fromCharCode(...bytes.subarray(0, 5));
    if (bytes.length < 5 || header !== "%PDF-") {
      throw new Error("Downloaded file is not a valid PDF document.");
    }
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
        const cleanUrl = sanitizeTabUrl(url, origin);
        return requestJson(origin, `/api/v1/profiles/${profileId}/companion/context`, {
          method: "POST",
          body: JSON.stringify({
            ...(cleanUrl ? { url: cleanUrl } : {}),
            ...(jobId ? { job_id: jobId } : {}),
          }),
        });
      },
      saveApplyUrl: (profileId, jobId, url) => {
        const cleanUrl = sanitizeTabUrl(url, origin);
        return requestJson(origin, `/api/v1/profiles/${profileId}/jobs/${jobId}/apply-url`, {
          method: "POST",
          body: JSON.stringify({ url: cleanUrl }),
        });
      },
      draftFormAnswers: (profileId, jobId, payload) =>
        requestJson(origin, `/api/v1/profiles/${profileId}/jobs/${jobId}/form-answers`, {
          method: "POST",
          body: JSON.stringify({
            ...payload,
            page_url: sanitizeTabUrl(payload.page_url || "", origin) || undefined,
          }),
        }),
      markApplied: (profileId, jobId) =>
        requestJson(origin, `/api/v1/profiles/${profileId}/applications/${jobId}`, {
          method: "PUT",
          body: JSON.stringify({ status: "waiting_for_reply" }),
        }),
      fetchPdfBase64: (downloadPath) => fetchPdfBase64(origin, downloadPath),
    };
  }

  const api = { normalizeRadiusOrigin, sanitizeTabUrl, createClient };
  globalThis.radiusClient = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})();
