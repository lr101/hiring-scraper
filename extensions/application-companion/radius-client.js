(() => {
  const TRACKING_PARAMS = new Set([
    "gclid", "fbclid", "msclkid", "trk", "gh_src", "mc_cid", "mc_eid",
  ]);
  const SENSITIVE_NORMALIZED = new Set([
    "token", "auth", "key", "secret", "password", "pass", "pwd", "code",
    "session", "sid", "sig", "signature", "jwt", "csrf", "xsrf",
    "nonce", "state", "authorization", "credential", "credentials",
    "email", "mail", "phone", "tel",
  ]);
  const SENSITIVE_PREFIXES = ["xamz", "xgoog", "oauth"];
  const SENSITIVE_SUBSTRINGS = [
    "token", "secret", "password", "passwd", "signature", "apikey", "authkey", "sessionid", "email",
  ];
  const GENERIC_URL_SEGMENTS = new Set([
    "", "apply", "bewerben", "bewerbung", "application", "form",
    "jobs", "job", "careers", "career", "stellenangebote", "stellen",
    "vacancies", "openings", "positions", "index.html", "index.php",
  ]);
  const LOCALE_PARAMS = new Set(["lang", "locale", "language", "hl"]);

  function isGenericWithoutIdentity(rawUrl) {
    if (!rawUrl || typeof rawUrl !== "string") return true;
    let parsed;
    try {
      parsed = new URL(rawUrl);
    } catch {
      return true;
    }
    const lastSeg = parsed.pathname.replace(/\/+$/, "").split("/").pop().toLowerCase();
    if (!GENERIC_URL_SEGMENTS.has(lastSeg)) return false;
    if (parsed.hash && (parsed.hash.startsWith("#/") || parsed.hash.startsWith("#!"))) return false;
    for (const [k, v] of parsed.searchParams.entries()) {
      if (!LOCALE_PARAMS.has(k.toLowerCase()) && String(v || "").trim()) return false;
    }
    return true;
  }

  function isTrackingKey(key) {
    const lower = String(key || "").toLowerCase();
    return lower.startsWith("utm_") || TRACKING_PARAMS.has(lower);
  }

  function isSensitiveKey(key) {
    const norm = String(key || "").toLowerCase().replace(/[^a-z0-9]/g, "");
    if (!norm) return false;
    if (SENSITIVE_NORMALIZED.has(norm)) return true;
    if (SENSITIVE_PREFIXES.some((prefix) => norm.startsWith(prefix))) return true;
    return SENSITIVE_SUBSTRINGS.some((part) => norm.includes(part));
  }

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
    let strippedSensitive = false;
    for (const [k, v] of new URLSearchParams(rawQuery).entries()) {
      if (isTrackingKey(k)) continue;
      if (isSensitiveKey(k)) {
        strippedSensitive = true;
        continue;
      }
      kept.append(k, v);
    }
    return { query: kept.toString(), strippedSensitive };
  }

  function sanitizeTabUrlInfo(raw, radiusOrigin = "") {
    if (!raw || typeof raw !== "string") return { url: "", strippedSensitive: false };
    let parsed;
    try {
      parsed = new URL(raw);
    } catch {
      return { url: "", strippedSensitive: false };
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return { url: "", strippedSensitive: false };
    if (radiusOrigin && parsed.origin === radiusOrigin) return { url: "", strippedSensitive: false };
    const main = stripSensitiveParams(parsed.search);
    let hash = "";
    let strippedFrag = false;
    if (parsed.hash && (parsed.hash.startsWith("#/") || parsed.hash.startsWith("#!"))) {
      const qIdx = parsed.hash.indexOf("?");
      if (qIdx >= 0) {
        const hashPath = parsed.hash.slice(0, qIdx);
        const fragRes = stripSensitiveParams(parsed.hash.slice(qIdx + 1));
        strippedFrag = fragRes.strippedSensitive;
        hash = fragRes.query ? `${hashPath}?${fragRes.query}` : hashPath;
      } else {
        hash = parsed.hash;
      }
    }
    return {
      url: `${parsed.origin}${parsed.pathname}${main.query ? `?${main.query}` : ""}${hash}`.slice(0, 2000),
      strippedSensitive: main.strippedSensitive || strippedFrag,
    };
  }

  function sanitizeTabUrl(raw, radiusOrigin = "") {
    return sanitizeTabUrlInfo(raw, radiusOrigin).url;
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
        const info = sanitizeTabUrlInfo(url, origin);
        return requestJson(origin, `/api/v1/profiles/${profileId}/companion/context`, {
          method: "POST",
          body: JSON.stringify({
            ...(info.url ? { url: info.url } : {}),
            ...(jobId ? { job_id: jobId } : {}),
            auto_match: !info.strippedSensitive,
          }),
        });
      },
      saveApplyUrl: (profileId, jobId, url) => {
        const info = sanitizeTabUrlInfo(url, origin);
        if (!info.url || isGenericWithoutIdentity(info.url)) {
          return Promise.reject(new Error("This page URL cannot be linked reliably because it lacks a stable vacancy identifier."));
        }
        return requestJson(origin, `/api/v1/profiles/${profileId}/jobs/${jobId}/apply-url`, {
          method: "POST",
          body: JSON.stringify({ url: info.url }),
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

  const api = { normalizeRadiusOrigin, sanitizeTabUrl, sanitizeTabUrlInfo, isGenericWithoutIdentity, createClient };
  globalThis.radiusClient = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})();
