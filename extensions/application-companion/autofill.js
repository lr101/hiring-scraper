(() => {
  const MAX_QUESTIONS = 20;
  const MAX_OPTIONS = 40;
  const MAX_OPTION_CHARS = 160;
  const MAX_ANSWER_CHARS = 4000;
  const CONSENT_RE = /(datenschutz|privacy|consent|einwillig|zustimm|einverstanden|erm[aä]chtig\w*|stimme .* zu|agree|terms|agb|nutzungsbedingungen|talent ?pool|bewerberpool|newsletter|marketing|job ?alert|kontaktier|data\s+retention|datenaufbewahrung|datenspeicherung|dsgvo|gdpr|(?:speicherung|verarbeitung|aufbewahrung)\s+(?:meiner|ihrer)\s+daten|(?:store|keep|retain|process|save)\s+(?:your|my)\s+(?:personal\s+)?(?:data|information|cv|resume|application)|\b(?:authori[sz]e\s+us|permission\s+to\s+(?:verify|check|contact|share)|background\s+check|verify\s+(?:your|my)\s+(?:work|employment|background|identity|references?)|certify\s+that|declare\s+that|attest\s+that|ich\s+best[aä]tige|ich\s+versichere|d[uü]rfen\s+wir|[uü]berpr[uü]fung\s+(?:meiner|ihrer)|referenzen\s+einholen)\b|\bpersonal\s+data\b|\bpersonenbezogene\w*\s+daten\b|\bfuture\s+(?:vacancies|roles|opportunities|positions)\b|\bzuk[uü]nftige\w*\s+(?:stellen|vakanzen|positionen)\b)/i;
  const RESTRICTED_RE = /\b(password|passwort|kennwort|passphrase|pin|otp|tan|token|secret|captcha|iban|bic|bank\w*|kontonummer|credit.?card|kreditkarte\w*|steuernummer|sozialversicherung\w*|social\s+security)\b/i;
  const IGNORED_TYPES = new Set(["hidden", "submit", "button", "reset", "image", "password", "search", "file"]);
  const DU_RE = /\b(erz[aä]hl\s+uns|dein(?:e[mnrs]?)?|dir|dich|du|euch|euer|eure[mnrs]?|bewirb\s+dich|schreib\s+uns)\b/i;
  const SIE_RE = /\b(erz[aä]hlen\s+sie|m[oö]chten\s+sie|wollen\s+sie|w[uü]rden\s+sie|ihr(?:e[mnrs]?)?\s+(?:nachricht|anschreiben|bewerbung|lebenslauf|gehaltsvorstellung|eintrittstermin|k[uü]ndigungsfrist|vorname|nachname)|bewerben\s+sie\s+sich|teilen\s+sie\s+uns|haben\s+sie|sind\s+sie|ihnen)\b/i;
  const COVER_LETTER_FILE_RE = /(anschreiben|motivationsschreiben|cover[\s_-]*letter|motivation)/i;
  const CV_FILE_RE = /(?:^|[^a-z0-9])(?:lebenslauf|cv|resume|r[eé]sum[eé]|curriculum)(?:$|[^a-z0-9])/i;
  const GENERIC_APP_FILE_RE = /(bewerbungsunterlagen|unterlagen|dokumente|documents?|attachments?|anh[aä]nge)/i;
  const IMAGE_ONLY_FILE_RE = /(?:(?:bewerbungs|profil|pass|licht)?(?:foto|bild)\b|photo|avatar|portrait|headshot|picture|\bimage\b|_image|image_)/i;
  const APP_FORM_CUE_RE = /\b(bewerb\w*|apply|application|lebenslauf|cv|resume|anschreiben|cover\s*letter|gehaltsvorstellung|eintrittstermin)\b/i;
  const PERIOD_YEAR_RE = /(?:jahres|bruttojahres|\bjahr\b|\bannual\b|\byearly\b|\bper\s+year\b|\bp\.?\s*a\.?)/i;
  const PERIOD_MONTH_RE = /(?:monats|monatlich|\bmonat\b|\bmonthly\b|\bper\s+month\b)/i;
  const PERIOD_HOUR_RE = /(?:stundenlohn|stundensatz|\bstunden?\b|\bhourly\b|\bper\s+hour\b)/i;
  const CURRENT_SALARY_RE = /\b(current|present|previous|prior|last|existing|aktuell\w*|bisherig\w*|derzeitig\w*|letzt\w*)\b/i;
  const QUANTITATIVE_RE = /\b(how\s+many|wie\s+viele|number\s+of|anzahl|days\s+per\s+week|tage\s+pro\s+woche|in\s+weeks|in\s+wochen|in\s+days|in\s+tagen|in\s+months|in\s+monaten)\b/i;
  const ISO_CURRENCY_CODES = new Set([
    "AED", "ARS", "AUD", "BGN", "BRL", "CAD", "CHF", "CLP", "CNY", "COP", "CZK", "DKK", "EGP",
    "EUR", "GBP", "HKD", "HUF", "IDR", "ILS", "INR", "ISK", "JPY", "KRW", "MAD", "MXN", "MYR",
    "NGN", "NOK", "NZD", "PEN", "PHP", "PKR", "PLN", "QAR", "RON", "RSD", "RUB", "SAR", "SEK",
    "SGD", "THB", "TRY", "TWD", "UAH", "USD", "VND", "ZAR",
  ]);
  const CURRENCY_PATTERNS = [
    ["EUR", /(?:\bEUR\b|\beuros?\b|€)/i],
    ["USD", /(?:\bUSD\b|\bUS\$|\bdollars?\b|\$)/i],
    ["CHF", /(?:\bCHF\b|\bfranken\b|\bswiss\s+francs?\b)/i],
    ["GBP", /(?:\bGBP\b|\bpounds?\b|£)/i],
    ["INR", /(?:\bINR\b|\brupees?\b|₹)/i],
    ["JPY", /(?:\bJPY\b|\byen\b|¥)/i],
    ["CNY", /(?:\bCNY\b|\bRMB\b|\byuan\b)/i],
    ["KRW", /(?:\bKRW\b|₩)/i],
    ["BRL", /(?:\bBRL\b|\bR\$)/i],
    ["PLN", /(?:\bPLN\b|\bz[łl]oty\b)/i],
    ["TRY", /(?:\bTRY\b|₺)/i],
    ["ILS", /(?:\bILS\b|₪)/i],
    ["PHP", /(?:\bPHP\b|₱)/i],
    ["THB", /(?:\bTHB\b|฿)/i],
  ];

  const AUTOCOMPLETE_MAP = {
    "given-name": "first_name",
    "family-name": "last_name",
    "honorific-prefix": "salutation",
    name: "full_name",
    email: "email",
    tel: "phone",
    "tel-national": "phone",
    "street-address": "street_with_number",
    "address-line1": "street_with_number",
    "postal-code": "postal_code",
    "address-level2": "city",
    country: "country",
    "country-name": "country",
    bday: "birth_date",
  };

  function normalizeText(value) {
    return String(value || "")
      .replace(/([a-z])([A-Z])/g, "$1 $2")
      .replace(/ß/g, "ss")
      .normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, " ")
      .trim();
  }

  function stripRequiredMarkers(text) {
    return String(text || "")
      .replace(/^\s*\*+\s*|\s*\*+\s*$/g, "")
      .replace(/\s*\((?:pflichtfeld|erforderlich|required|optional|freiwillig)\)\s*/gi, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function isVisible(el) {
    if (!el || el.disabled) return false;
    if (el.closest && el.closest('[hidden],[aria-hidden="true"]')) return false;
    if (typeof el.getClientRects === "function" && el.getClientRects().length === 0) return false;
    if (typeof getComputedStyle === "function") {
      const style = getComputedStyle(el);
      if (style.visibility === "hidden" || style.display === "none") return false;
    }
    return true;
  }

  function getFieldsetLegend(el) {
    return el?.closest?.("fieldset")?.querySelector?.("legend")?.textContent?.replace(/\s+/g, " ").trim() || "";
  }

  function getLabelText(el, doc) {
    if (!el) return "";
    const parts = [];
    if (el.labels && el.labels.length) {
      for (const lbl of el.labels) {
        const text = (lbl.textContent || "").replace(/\s+/g, " ").trim();
        if (text) parts.push(text);
      }
    }
    if (!parts.length && el.id && doc && typeof doc.querySelector === "function") {
      const escaped = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(el.id) : el.id.replace(/["\\]/g, "\\$&");
      const explicit = doc.querySelector(`label[for="${escaped}"]`);
      if (explicit) {
        const text = (explicit.textContent || "").replace(/\s+/g, " ").trim();
        if (text) parts.push(text);
      }
    }
    if (!parts.length && el.closest) {
      const enclosing = el.closest("label");
      if (enclosing) {
        const text = (enclosing.textContent || "").replace(/\s+/g, " ").trim();
        if (text) parts.push(text);
      }
    }
    const ariaLabel = (el.getAttribute && el.getAttribute("aria-label")) || "";
    if (!parts.length && ariaLabel.trim()) parts.push(ariaLabel.trim());
    const labelledBy = (el.getAttribute && el.getAttribute("aria-labelledby")) || "";
    if (!parts.length && labelledBy.trim() && doc && typeof doc.getElementById === "function") {
      for (const ref of labelledBy.trim().split(/\s+/)) {
        const node = doc.getElementById(ref);
        const text = (node?.textContent || "").replace(/\s+/g, " ").trim();
        if (text) parts.push(text);
      }
    }
    if (!parts.length && el.previousElementSibling) {
      const prev = el.previousElementSibling;
      if (prev.matches && prev.matches("label,span,p,div,legend")) {
        const text = (prev.textContent || "").replace(/\s+/g, " ").trim();
        if (text && text.length <= 220) parts.push(text);
      }
    }
    return parts.join(" ").replace(/\s+/g, " ").trim();
  }

  function getHelpText(el, labelText, doc = null) {
    if (!el) return "";
    const candidates = [];
    const owner = el.ownerDocument || doc;
    const describedBy = (el.getAttribute && el.getAttribute("aria-describedby")) || "";
    if (describedBy && owner && typeof owner.getElementById === "function") {
      for (const ref of describedBy.trim().split(/\s+/)) {
        const node = owner.getElementById(ref);
        const text = (node?.textContent || "").replace(/\s+/g, " ").trim();
        if (text) candidates.push(text);
      }
    }
    const legend = getFieldsetLegend(el);
    if (legend) candidates.push(legend);
    const prev = el.previousElementSibling;
    if (prev && prev.matches && prev.matches("p,small,span,div")) {
      const text = (prev.textContent || "").replace(/\s+/g, " ").trim();
      if (text && text.length <= 300) candidates.push(text);
    }
    const normLabel = normalizeText(labelText);
    const filtered = candidates.filter((text) => {
      const norm = normalizeText(text);
      return norm && norm !== normLabel && !normLabel.includes(norm);
    });
    return filtered.join(" ").slice(0, 400);
  }

  function collectControlOptions(el) {
    if (!el || (el.tagName || "").toLowerCase() !== "select") return [];
    const values = [];
    for (const opt of [...(el.options || [])]) {
      const text = (opt.textContent || "").replace(/\s+/g, " ").trim();
      const val = String(opt.value || "").trim();
      if (text) values.push(text);
      if (val && val !== text) values.push(val);
    }
    return values;
  }

  function isConsentText(text) {
    return CONSENT_RE.test(String(text || ""));
  }

  function isConsentField(meta) {
    const combined = `${meta.legend || ""} ${meta.label || ""} ${meta.helpText || ""} ${meta.placeholder || ""} ${meta.name || ""} ${meta.id || ""} ${(meta.options || []).join(" ")}`;
    return isConsentText(combined);
  }

  function isRestrictedField(meta) {
    if (meta.inputType === "password") return true;
    const combined = `${meta.legend || ""} ${meta.label || ""} ${meta.placeholder || ""} ${meta.helpText || ""} ${meta.name || ""} ${meta.id || ""} ${(meta.options || []).join(" ")}`;
    return RESTRICTED_RE.test(combined);
  }

  function isControlRestricted(el, doc, extraMeta = {}) {
    const label = extraMeta.label !== undefined ? extraMeta.label : getLabelText(el, doc);
    const legend = extraMeta.legend !== undefined ? extraMeta.legend : getFieldsetLegend(el);
    const helpText = extraMeta.helpText !== undefined ? extraMeta.helpText : getHelpText(el, label, doc);
    const options = extraMeta.options !== undefined ? extraMeta.options : collectControlOptions(el);
    const meta = {
      label,
      legend,
      helpText,
      placeholder: el?.placeholder || extraMeta.placeholder || "",
      name: el?.name || extraMeta.name || "",
      id: el?.id || extraMeta.id || "",
      inputType: ((el?.type || extraMeta.inputType || "")).toLowerCase(),
      options,
    };
    return isConsentField(meta) || isRestrictedField(meta);
  }

  function parseAutocompleteKey(rawAutocomplete, { hasHouseNumberSibling = false } = {}) {
    const tokens = String(rawAutocomplete || "")
      .trim()
      .toLowerCase()
      .split(/\s+/)
      .filter(Boolean);
    for (let i = tokens.length - 1; i >= 0; i--) {
      const mapped = AUTOCOMPLETE_MAP[tokens[i]];
      if (mapped) {
        if (mapped === "street_with_number" && hasHouseNumberSibling) return "street";
        return mapped;
      }
    }
    return null;
  }

  function matchProfileKey(meta, { hasFirstNameSibling = false, hasHouseNumberSibling = false } = {}) {
    if (meta.tag === "textarea") return null;
    if (isConsentField(meta) || isRestrictedField(meta)) return null;

    const acKey = parseAutocompleteKey(meta.autocomplete, { hasHouseNumberSibling });
    if (acKey) return acKey;

    const labelNorm = normalizeText(stripRequiredMarkers(meta.label || ""));
    const attrNorm = normalizeText(`${meta.name || ""} ${meta.id || ""} ${meta.placeholder || ""}`);
    const full = `${labelNorm} ${attrNorm}`.trim();
    if (!full) return null;

    if (/\b(vorname|first name|given name|forename)\b/.test(full)) return "first_name";
    if (/\b(nachname|familienname|last name|family name|surname)\b/.test(full)) return "last_name";
    if (labelNorm === "name" && hasFirstNameSibling) return "last_name";
    if (/^(vollstandiger name|full name|your name|ihr name|dein name|name)$/.test(labelNorm)) return "full_name";
    if (/\b(anrede|salutation|geschlecht|gender)\b/.test(full) && meta.tag !== "textarea") return "salutation";
    if (meta.inputType === "email" || /\b(e mail|email|mailadresse)\b/.test(full)) return "email";
    if (meta.inputType === "tel" || /\b(telefon|telefonnummer|phone|mobile|mobil|handy|rufnummer)\b/.test(full)) return "phone";
    if (/\b(hausnummer|house number|haus nr|street number|building number)\b/.test(full)) return "house_number";
    if (/\b(strasse und hausnummer|strasse hausnummer|street and house|street address|anschrift|adresse|address)\b/.test(full)) {
      return hasHouseNumberSibling ? "street" : "street_with_number";
    }
    if (/\b(strasse|street)\b/.test(full)) return hasHouseNumberSibling ? "street" : "street_with_number";
    if (/\b(plz und ort|plz ort|postal code and city|zip and city)\b/.test(full)) return "postal_city";
    if (/\b(postleitzahl|plz|postal code|zip code|zip)\b/.test(full)) return "postal_code";
    if (/\b(wohnort|stadt|ort|city|town)\b/.test(full)) return "city";
    if (/\b(land|country|staat)\b/.test(full) && !/\b(deutschland|ausland|bundesland)\b/.test(full)) return "country";
    if (/\b(geburtsdatum|date of birth|birth date|birthday)\b/.test(full)) return "birth_date";
    if (/\b(staatsangehorigkeit|nationality|citizenship)\b/.test(full)) return "nationality";
    if (/\blinkedin\b/.test(full)) return "linkedin";
    if (/\bgithub\b/.test(full)) return "github";
    if (/\bportfolio\b/.test(full)) return "portfolio";
    if (/\b(website|webseite|homepage|personal site)\b/.test(full)) return "website";
    if (/\b(eintrittstermin|eintrittsdatum|starttermin|startdatum|verfugbar ab|available from|start date|earliest start)\b/.test(full)) return "available_from";
    if (/\b(kundigungsfrist|notice period)\b/.test(full)) return "notice_period";
    if (/(?:\b(?:salary|compensation|stundenlohn|stundensatz)\b|gehalt)/.test(full)) return "salary";
    return null;
  }

  function normalizeSalaryPeriod(raw) {
    const text = String(raw || "").toLowerCase();
    if (!text) return null;
    if (text.includes("hour") || text.includes("stund")) return "hour";
    if (text.includes("month") || text.includes("monat")) return "month";
    if (text.includes("year") || text.includes("annual") || text.includes("jahr")) return "year";
    return null;
  }

  function detectAskedSalaryPeriod(meta) {
    const text = `${meta.label || ""} ${meta.placeholder || ""} ${meta.helpText || ""}`;
    if (PERIOD_HOUR_RE.test(text)) return "hour";
    if (PERIOD_MONTH_RE.test(text)) return "month";
    if (PERIOD_YEAR_RE.test(text)) return "year";
    return null;
  }

  function detectAskedCurrencies(meta) {
    const text = `${meta.label || ""} ${meta.placeholder || ""} ${meta.helpText || ""}`;
    const found = new Set();
    for (const [code, regex] of CURRENCY_PATTERNS) {
      if (regex.test(text)) found.add(code);
    }
    for (const match of text.matchAll(/\b([A-Z]{3})\b/g)) {
      if (ISO_CURRENCY_CODES.has(match[1])) found.add(match[1]);
    }
    for (const match of text.matchAll(/\bin\s+([a-z]{3})\b/gi)) {
      const upper = match[1].toUpperCase();
      if (ISO_CURRENCY_CODES.has(upper)) found.add(upper);
    }
    return [...found];
  }

  function isFieldSafetyRefused(key, meta, profileFacts) {
    const prefs = profileFacts?.preferences || {};
    const fieldContext = `${meta.label || ""} ${meta.placeholder || ""} ${meta.helpText || ""}`;
    if (key === "salary") {
      if (CURRENT_SALARY_RE.test(fieldContext)) return true;
      const currency = String(prefs.salary_currency || "").trim().toUpperCase();
      const savedPeriod = normalizeSalaryPeriod(prefs.salary_period);
      const askedCurrencies = detectAskedCurrencies(meta);
      if (askedCurrencies.length && (!currency || askedCurrencies.length > 1 || askedCurrencies[0] !== currency)) return true;
      const askedPeriod = detectAskedSalaryPeriod(meta);
      if (askedPeriod && (!savedPeriod || askedPeriod !== savedPeriod)) return true;
    }
    if (key === "notice_period" && (meta.inputType === "number" || QUANTITATIVE_RE.test(fieldContext))) {
      return true;
    }
    return false;
  }

  function resolveProfileValue(key, profileFacts, meta = {}) {
    const contact = profileFacts?.contact || {};
    const prefs = profileFacts?.preferences || {};
    const fieldContext = `${meta.label || ""} ${meta.placeholder || ""} ${meta.helpText || ""}`;
    switch (key) {
      case "full_name":
        return [contact.first_name, contact.last_name].filter(Boolean).join(" ").trim();
      case "street_with_number":
        return [contact.street, contact.house_number].filter(Boolean).join(" ").trim();
      case "postal_city":
        return contact.postal_code && contact.city ? `${contact.postal_code} ${contact.city}`.trim() : "";
      case "available_from":
        return String(prefs.available_from || "").trim();
      case "notice_period": {
        const notice = String(prefs.notice_period || "").trim();
        if (!notice) return "";
        if (meta.inputType === "number" || QUANTITATIVE_RE.test(fieldContext)) return "";
        return notice;
      }
      case "salary": {
        if (CURRENT_SALARY_RE.test(fieldContext)) return "";
        const amount = prefs.salary_amount == null ? "" : String(prefs.salary_amount).trim();
        const currency = String(prefs.salary_currency || "").trim().toUpperCase();
        const savedPeriod = normalizeSalaryPeriod(prefs.salary_period);
        if (!amount || !currency || !savedPeriod) return "";
        const askedCurrencies = detectAskedCurrencies(meta);
        if (askedCurrencies.length && (askedCurrencies.length > 1 || askedCurrencies[0] !== currency)) return "";
        const askedPeriod = detectAskedSalaryPeriod(meta);
        if (askedPeriod && askedPeriod !== savedPeriod) return "";
        if (meta.inputType === "number") {
          return /^\d+(?:[.,]\d+)?$/.test(amount) ? amount.replace(",", ".") : "";
        }
        const periodLabel = savedPeriod === "year" ? "p.a." : savedPeriod === "month" ? "/ month" : "/ hour";
        return `${amount} ${currency} ${periodLabel}`;
      }
      default:
        return String(contact[key] || "").trim();
    }
  }

  function formatDateForInput(el, value) {
    if (!value) return "";
    if (el.type === "date") {
      let y, m, d;
      const iso = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
      const de = /^(\d{2})\.(\d{2})\.(\d{4})$/.exec(value);
      if (iso) {
        [y, m, d] = [Number(iso[1]), Number(iso[2]), Number(iso[3])];
      } else if (de) {
        [d, m, y] = [Number(de[1]), Number(de[2]), Number(de[3])];
      } else {
        return "";
      }
      const check = new Date(Date.UTC(y, m - 1, d));
      if (check.getUTCFullYear() !== y || check.getUTCMonth() + 1 !== m || check.getUTCDate() !== d) {
        return "";
      }
      return `${String(y).padStart(4, "0")}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
    }
    return value;
  }

  function matchSelectOption(selectEl, value) {
    const target = normalizeText(value);
    if (!target) return null;
    const aliases = {
      frau: ["frau", "ms", "mrs", "miss", "female", "weiblich", "f", "w"],
      herr: ["herr", "mr", "male", "mannlich", "m"],
      deutschland: ["deutschland", "germany", "de"],
      germany: ["germany", "deutschland", "de"],
    };
    const candidates = new Set([target, ...(aliases[target] || [])]);
    for (const option of [...selectEl.options]) {
      if (option.disabled) continue;
      const optText = normalizeText(option.textContent || "");
      const optVal = normalizeText(option.value || "");
      if (candidates.has(optText) || candidates.has(optVal)) return option.value;
    }
    return null;
  }

  function setControlValue(el, value) {
    if (!el || el.disabled || el.readOnly) return { ok: false, reason: "disabled" };
    const tag = (el.tagName || "").toLowerCase();
    const existing = String(el.value || "").trim();
    if (existing && normalizeText(existing) !== normalizeText(value)) {
      return { ok: false, reason: "preserved" };
    }
    let nextValue = String(value || "");
    if (tag === "select") {
      const matched = matchSelectOption(el, nextValue);
      if (matched === null) return { ok: false, reason: "no_matching_option" };
      nextValue = matched;
      const proto = typeof HTMLSelectElement !== "undefined" ? HTMLSelectElement.prototype : null;
      const setter = proto && Object.getOwnPropertyDescriptor(proto, "value")?.set;
      if (setter) setter.call(el, nextValue);
      else el.value = nextValue;
    } else {
      nextValue = formatDateForInput(el, nextValue);
      if (!nextValue) return { ok: false, reason: "invalid_format" };
      if (el.type === "number" && !Number.isFinite(Number(nextValue.replace(",", ".")))) {
        return { ok: false, reason: "invalid_number" };
      }
      if (typeof el.maxLength === "number" && el.maxLength > 0 && nextValue.length > el.maxLength) {
        return { ok: false, reason: "too_long" };
      }
      const proto = tag === "textarea"
        ? (typeof HTMLTextAreaElement !== "undefined" ? HTMLTextAreaElement.prototype : null)
        : (typeof HTMLInputElement !== "undefined" ? HTMLInputElement.prototype : null);
      const setter = proto && Object.getOwnPropertyDescriptor(proto, "value")?.set;
      if (setter) setter.call(el, nextValue);
      else el.value = nextValue;
    }
    if (typeof Event === "function" && typeof el.dispatchEvent === "function") {
      el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
      el.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
    }
    return { ok: String(el.value || "") === nextValue, reason: String(el.value || "") === nextValue ? "filled" : "rejected" };
  }

  function detectPageTone(doc) {
    const bodyText = (doc?.body?.textContent || "").slice(0, 4000);
    const du = (bodyText.match(new RegExp(DU_RE.source, "gi")) || []).length;
    const sie = (bodyText.match(new RegExp(SIE_RE.source, "gi")) || []).length;
    if (sie > du && sie >= 1) return "sie";
    if (du > sie && du >= 1) return "du";
    return "auto";
  }

  function getOwnFileInputText(el, doc) {
    return `${getLabelText(el, doc)} ${el.name || ""} ${el.id || ""} ${el.getAttribute?.("aria-label") || ""}`.trim();
  }

  function isPdfCompatibleFileInput(el, doc) {
    if (!el || el.disabled) return false;
    const accept = String(el.accept || el.getAttribute?.("accept") || "").toLowerCase().trim();
    if (accept) {
      const tokens = accept.split(",").map((s) => s.trim()).filter(Boolean);
      const allowsPdf = tokens.some((tok) => tok === "application/pdf" || tok === ".pdf" || tok === "*/*" || tok === "application/*");
      if (!allowsPdf) return false;
    }
    const ownText = getOwnFileInputText(el, doc);
    if (IMAGE_ONLY_FILE_RE.test(ownText) && !CV_FILE_RE.test(ownText) && !COVER_LETTER_FILE_RE.test(ownText)) {
      return false;
    }
    const fullText = `${ownText} ${getHelpText(el, "", doc)}`;
    if (IMAGE_ONLY_FILE_RE.test(fullText) && !CV_FILE_RE.test(fullText) && !COVER_LETTER_FILE_RE.test(fullText)) {
      return false;
    }
    return true;
  }

  function classifyFileInput(el, doc) {
    if (!isPdfCompatibleFileInput(el, doc)) return "incompatible";
    const ownText = getOwnFileInputText(el, doc);
    const fullText = `${ownText} ${getHelpText(el, "", doc)}`;
    const isCvOwn = CV_FILE_RE.test(ownText);
    const isCoverOwn = COVER_LETTER_FILE_RE.test(ownText);
    if (isCvOwn && !isCoverOwn) return "cv";
    if (isCoverOwn && !isCvOwn) return "cover_letter";
    const isCv = isCvOwn || CV_FILE_RE.test(fullText);
    const isCover = isCoverOwn || COVER_LETTER_FILE_RE.test(fullText);
    if (isCv && !isCover) return "cv";
    if (isCover && !isCv) return "cover_letter";
    if ((el.multiple && (isCv || isCover || GENERIC_APP_FILE_RE.test(fullText))) || (isCv && isCover)) return "multi";
    if (GENERIC_APP_FILE_RE.test(fullText)) return "application_doc";
    const formText = el.form ? String(el.form.textContent || "").slice(0, 1200) : "";
    if (formText && APP_FORM_CUE_RE.test(formText) && el.multiple) return "multi";
    return "unclassified";
  }

  function findPregeneratedMatch(meta, pregeneratedAnswers) {
    if (!Array.isArray(pregeneratedAnswers) || !pregeneratedAnswers.length) return null;
    const normLabel = normalizeText(stripRequiredMarkers(meta.label || ""));
    const normId = normalizeText(meta.id || "");
    const normName = normalizeText(meta.name || "");
    for (const answer of pregeneratedAnswers) {
      if (!answer || answer.status !== "answered" || !String(answer.value || "").trim()) continue;
      const ansId = normalizeText(answer.id || "");
      const ansLabel = normalizeText(stripRequiredMarkers(answer.label || ""));
      if (normLabel && ansLabel) {
        if (ansLabel === normLabel) return answer;
        continue;
      }
      if ((ansId && (ansId === normId || ansId === normName)) || (ansLabel && ansLabel === normLabel)) {
        return answer;
      }
    }
    return null;
  }

  function radioGroupKey(el, formList) {
    const formIndex = el.form ? formList.indexOf(el.form) : -1;
    return `${formIndex}:${el.name || ""}`;
  }

  function scanAndFill(doc, profileFacts, pregeneratedAnswers = [], { fill = true } = {}) {
    const allControls = [...doc.querySelectorAll("input,textarea,select")];
    const forms = [...new Set(allControls.map((el) => el.form).filter(Boolean))];
    const fileInputs = allControls.filter((el) => (el.type || "").toLowerCase() === "file" && !el.disabled);
    const classifiedFiles = fileInputs.map((el) => ({ el, kind: classifyFileInput(el, doc) }));
    const eligibleFileSlots = classifiedFiles.filter((item) => item.kind !== "incompatible" && item.kind !== "unclassified");
    const hasCoverLetterUpload = eligibleFileSlots.some((item) =>
      item.kind === "cover_letter" || item.kind === "multi" || item.kind === "application_doc"
    );

    const editable = allControls.filter((el) => {
      const tag = (el.tagName || "").toLowerCase();
      const inputType = tag === "input" ? (el.type || "text").toLowerCase() : tag;
      if (IGNORED_TYPES.has(inputType) || inputType === "checkbox") return false;
      return isVisible(el);
    });

    const metas = editable.map((el, index) => {
      const tag = (el.tagName || "").toLowerCase();
      const inputType = tag === "input" ? (el.type || "text").toLowerCase() : tag;
      const label = getLabelText(el, doc);
      const legend = getFieldsetLegend(el);
      const helpText = getHelpText(el, label, doc);
      const options = collectControlOptions(el);
      const qid = `q_${index + 1}`;
      if (el.dataset) el.dataset.radiusFieldId = qid;
      return {
        el,
        index,
        qid,
        tag,
        inputType,
        id: el.id || "",
        name: el.name || "",
        label,
        legend,
        helpText,
        options,
        placeholder: el.placeholder || "",
        autocomplete: (el.getAttribute && el.getAttribute("autocomplete")) || "",
        required: Boolean(el.required || /\*/.test(label)),
        maxLength: typeof el.maxLength === "number" && el.maxLength > 0 ? Math.min(el.maxLength, MAX_ANSWER_CHARS) : null,
      };
    });

    const hasFirstNameSibling = metas.some((m) => /\b(vorname|first name|given name)\b/.test(normalizeText(`${m.label} ${m.name} ${m.id}`)));
    const hasHouseNumberSibling = metas.some((m) => /\b(hausnummer|house number|haus nr)\b/.test(normalizeText(`${m.label} ${m.name} ${m.id}`)));

    const filled = [];
    const prefilled = [];
    const skipped = [];
    const remainingQuestions = [];
    const radioGroups = new Map();

    for (const meta of metas) {
      if (meta.inputType === "radio") {
        if (!meta.name) continue;
        const gKey = radioGroupKey(meta.el, forms);
        let group = radioGroups.get(gKey);
        if (!group) {
          group = {
            gid: `rg_${radioGroups.size + 1}`,
            name: meta.name,
            form: meta.el.form || null,
            label: meta.legend || meta.helpText || meta.name,
            helpText: meta.helpText || "",
            options: [],
            elements: [],
            checked: false,
            required: meta.required,
            restricted: false,
          };
          radioGroups.set(gKey, group);
        }
        if (meta.el.dataset) meta.el.dataset.radiusRadioGroup = group.gid;
        if (meta.el.checked) group.checked = true;
        const optLabel = (meta.label || meta.el.value || "").replace(/\s+/g, " ").trim();
        if (
          isControlRestricted(meta.el, doc, meta)
          || isConsentText(optLabel)
          || isConsentText(meta.el.value || "")
          || RESTRICTED_RE.test(optLabel)
        ) {
          group.restricted = true;
        }
        group.elements.push(meta.el);
        const boundedOpt = optLabel.slice(0, MAX_OPTION_CHARS);
        if (boundedOpt && !group.options.includes(boundedOpt)) group.options.push(boundedOpt);
        continue;
      }

      if (isControlRestricted(meta.el, doc, meta)) {
        skipped.push({ id: meta.qid, label: meta.label || meta.name, reason: "restricted" });
        continue;
      }

      const key = matchProfileKey(meta, { hasFirstNameSibling, hasHouseNumberSibling });
      const safetyRefused = key ? isFieldSafetyRefused(key, meta, profileFacts) : false;
      if (key) {
        const value = resolveProfileValue(key, profileFacts, meta);
        if (value) {
          if (fill) {
            const res = setControlValue(meta.el, value);
            if (res.ok) {
              filled.push({ id: meta.qid, label: meta.label || key, key });
              continue;
            }
            skipped.push({ id: meta.qid, label: meta.label || key, reason: res.reason });
          }
          continue;
        }
        if (String(meta.el.value || "").trim()) continue;
        if (key !== "salary" && key !== "available_from" && key !== "notice_period") {
          if (fill) skipped.push({ id: meta.qid, label: meta.label || key, reason: "missing_profile_fact" });
          continue;
        }
      }

      if (String(meta.el.value || "").trim()) continue;

      const pre = safetyRefused ? null : findPregeneratedMatch(meta, pregeneratedAnswers);
      if (pre && fill) {
        if (isConsentText(pre.label) || isConsentText(pre.value)) {
          skipped.push({ id: meta.qid, label: meta.label || pre.label, reason: "restricted" });
          continue;
        }
        const res = setControlValue(meta.el, pre.value);
        if (res.ok) {
          prefilled.push({ id: meta.qid, label: meta.label || pre.label });
          continue;
        }
      }

      const questionLabel = meta.label || meta.placeholder || meta.helpText;
      if (!questionLabel) continue;
      let options = [];
      if (meta.tag === "select") {
        options = [...meta.el.options]
          .filter((opt) => !opt.disabled && (opt.textContent || "").trim())
          .filter((opt) => opt.value || !/^(bitte w[aä]hlen|ausw[aä]hlen|select|please select|--)/i.test((opt.textContent || "").trim()))
          .map((opt) => (opt.textContent || "").replace(/\s+/g, " ").trim().slice(0, MAX_OPTION_CHARS))
          .slice(0, MAX_OPTIONS);
        if (options.length < 2) continue;
      }
      if (remainingQuestions.length < MAX_QUESTIONS) {
        remainingQuestions.push({
          id: meta.qid,
          label: questionLabel.slice(0, 300),
          field_type: meta.tag === "textarea" ? "textarea" : meta.tag === "select" ? "select" : meta.inputType,
          placeholder: meta.placeholder.slice(0, 240),
          help_text: meta.helpText.slice(0, 400),
          options,
          max_length: meta.maxLength,
          required: meta.required,
        });
      }
    }

    for (const group of radioGroups.values()) {
      if (group.checked || group.options.length < 2) continue;
      if (
        group.restricted
        || isConsentText(group.label)
        || isConsentText(group.helpText)
        || RESTRICTED_RE.test(group.label)
        || group.options.some((opt) => isConsentText(opt) || RESTRICTED_RE.test(opt))
      ) {
        skipped.push({ id: group.gid, label: group.label, reason: "restricted" });
        continue;
      }
      if (remainingQuestions.length < MAX_QUESTIONS) {
        remainingQuestions.push({
          id: group.gid,
          label: group.label.slice(0, 300),
          field_type: "radio",
          options: group.options.slice(0, MAX_OPTIONS),
          required: group.required,
        });
      }
    }

    return {
      filled,
      prefilled,
      skipped,
      remainingQuestions,
      fileSlotCount: eligibleFileSlots.length,
      hasCoverLetterUpload,
      tone: detectPageTone(doc),
    };
  }

  function applyFormAnswers(doc, answers) {
    const applied = [];
    const needsUser = [];
    const skipped = [];
    const controls = [...doc.querySelectorAll("input,textarea,select")];

    for (const answer of answers || []) {
      if (!answer) continue;
      if (answer.status !== "answered" || !String(answer.value || "").trim()) {
        needsUser.push({ id: answer.id, label: answer.label, reason: answer.reason || "Needs your direct input." });
        continue;
      }
      if (String(answer.id || "").startsWith("rg_")) {
        const radios = controls.filter(
          (el) => (el.type || "").toLowerCase() === "radio" && el.dataset?.radiusRadioGroup === answer.id && !el.disabled
        );
        if (!radios.length) {
          skipped.push({ id: answer.id, label: answer.label, reason: "control_not_found" });
          continue;
        }
        if (radios.some((el) => el.checked)) {
          skipped.push({ id: answer.id, label: answer.label, reason: "preserved" });
          continue;
        }
        const anyConsent = isConsentText(answer.label) || isConsentText(answer.value) || radios.some((el) =>
          isControlRestricted(el, doc, { options: [el.value || "", getLabelText(el, doc)] })
        );
        if (anyConsent) {
          needsUser.push({ id: answer.id, label: answer.label, reason: "Requires your direct confirmation." });
          continue;
        }
        const targetNorm = normalizeText(answer.value);
        const chosen = radios.find((el) => normalizeText(getLabelText(el, doc) || el.value) === targetNorm);
        if (!chosen) {
          skipped.push({ id: answer.id, label: answer.label, reason: "no_matching_radio" });
          continue;
        }
        if (typeof chosen.click === "function") {
          chosen.click();
        }
        if (!chosen.checked) {
          const setter = typeof HTMLInputElement !== "undefined"
            ? Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "checked")?.set
            : null;
          if (setter) setter.call(chosen, true);
          else chosen.checked = true;
          if (typeof Event === "function" && typeof chosen.dispatchEvent === "function") {
            chosen.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
            chosen.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
          }
        }
        if (chosen.checked) applied.push({ id: answer.id, label: answer.label });
        else skipped.push({ id: answer.id, label: answer.label, reason: "rejected" });
        continue;
      }

      const target = controls.find((el) => el.dataset?.radiusFieldId === answer.id);
      if (!target) {
        skipped.push({ id: answer.id, label: answer.label, reason: "control_not_found" });
        continue;
      }
      if (isControlRestricted(target, doc) || isConsentText(answer.label) || isConsentText(answer.value)) {
        needsUser.push({ id: answer.id, label: answer.label, reason: "Requires your direct confirmation." });
        continue;
      }
      const res = setControlValue(target, answer.value);
      if (res.ok) applied.push({ id: answer.id, label: answer.label });
      else skipped.push({ id: answer.id, label: answer.label, reason: res.reason });
    }
    return { applied, needsUser, skipped };
  }

  function attachPdfs(doc, files) {
    if (!Array.isArray(files) || !files.length) return { attached: [], skipped: [] };
    const inputs = [...doc.querySelectorAll('input[type="file"]')].filter((el) => !el.disabled);
    const classified = inputs
      .map((el) => ({ el, kind: classifyFileInput(el, doc) }))
      .filter((item) => item.kind !== "incompatible" && item.kind !== "unclassified");

    if (!classified.length) {
      return { attached: [], skipped: files.map((f) => ({ key: f.key, filename: f.filename, reason: "no_eligible_pdf_slot" })) };
    }

    const byKey = new Map(files.map((item) => [item.key, item]));
    const assignedKeys = new Set();
    const dispatchedInputs = new Set();
    const attached = [];
    const skipped = [];

    const toFileObj = (item) => {
      const binary = atob(item.base64);
      const bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
      return new File([bytes], item.filename, { type: "application/pdf" });
    };

    const assignToInput = (input, items) => {
      if (!items.length || dispatchedInputs.has(input) || (input.files && input.files.length > 0)) return [];
      const dt = new DataTransfer();
      const accepted = input.multiple ? items : items.slice(0, 1);
      for (const item of accepted) dt.items.add(toFileObj(item));
      dispatchedInputs.add(input);
      input.files = dt.files;
      input.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
      input.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
      for (const item of accepted) assignedKeys.add(item.key);
      return accepted.map((item) => ({ key: item.key, filename: item.filename }));
    };

    for (const { el, kind } of classified) {
      if (kind === "cv" && byKey.has("cv") && !assignedKeys.has("cv")) {
        attached.push(...assignToInput(el, [byKey.get("cv")]));
      } else if (kind === "cover_letter" && byKey.has("cover_letter") && !assignedKeys.has("cover_letter")) {
        attached.push(...assignToInput(el, [byKey.get("cover_letter")]));
      }
    }

    const remaining = files.filter((item) => !assignedKeys.has(item.key));
    if (remaining.length) {
      const freeMulti = classified.find(
        ({ el, kind }) => (kind === "multi" || kind === "application_doc") && el.multiple && !dispatchedInputs.has(el) && (!el.files || el.files.length === 0)
      );
      if (freeMulti) {
        attached.push(...assignToInput(freeMulti.el, remaining));
      } else {
        const freeDocSlots = classified.filter(
          ({ el, kind }) => (kind === "multi" || kind === "application_doc") && !dispatchedInputs.has(el) && (!el.files || el.files.length === 0)
        );
        if (freeDocSlots.length === 1 && remaining.length === 1) {
          attached.push(...assignToInput(freeDocSlots[0].el, [remaining[0]]));
        }
      }
    }

    for (const item of files) {
      if (!assignedKeys.has(item.key)) skipped.push({ key: item.key, filename: item.filename, reason: "ambiguous_or_no_slot" });
    }
    return { attached, skipped };
  }

  const api = {
    normalizeText,
    parseAutocompleteKey,
    matchProfileKey,
    resolveProfileValue,
    isConsentField,
    isRestrictedField,
    isControlRestricted,
    isPdfCompatibleFileInput,
    scanAndFill,
    applyFormAnswers,
    attachPdfs,
    classifyFileInput,
  };

  globalThis.radiusAutofill = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})();
