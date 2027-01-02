(() => {
  const MAX_QUESTIONS = 20;
  const MAX_SCAN_CONTROLS = 400;
  const MAX_OPTIONS = 40;
  const MAX_SAFETY_SCAN_OPTIONS = 500;
  const MAX_OPTION_CHARS = 160;
  const MAX_ANSWER_CHARS = 4000;
  const CONSENT_RE = /(datenschutz|privacy|consent|einwillig|zustimm|einverstanden|erm[aä]chtig\w*|stimme .* zu|agree|terms|agb|nutzungsbedingungen|talent ?pool|bewerberpool|newsletter|marketing|job ?alert|kontaktier|data\s+retention|datenaufbewahrung|datenspeicherung|dsgvo|gdpr|(?:speicherung|verarbeitung|aufbewahrung)\s+(?:meiner|ihrer)\s+daten|(?:store|keep|retain|process|save)\s+(?:your|my)\s+(?:personal\s+)?(?:data|information|cv|resume|application)|\b(?:certif(?:y|ies|ied|ication)|attest\w*|hereby|affirm\w*|swear|warrant|acknowledge\w*|opt[\s-]?in|permission|background\s+check|criminal|convict\w*|felony|disabilit\w*|disabled|accommodat\w*|handicap\w*|medical|health|veteran|ethnicity|gender\s+identity|sexual\s+orientation|religion|marital\s+status|behindert\w*|schwerbehinder\w*|gesundheit\w*|strafregister|f[uü]hrungszeugnis|security\s+clearance|sicherheits[uü]berpr[uü]fung|versichere|best[aä]tige\w*|referenzen\s+einholen|declare\s+that|d[uü]rfen\s+wir|[uü]berpr[uü]fung\s+(?:meiner|ihrer)|ich\s+erkl[aä]re\s+mich|hiermit\s+(?:best[aä]tige|versichere|erkl[aä]re|willige))\b|\b(?:authori[sz](?:e|ing)\s+(?!to\s+work\b)[a-z0-9]|(?:check|verify|verifying|validate|validating|investigate|screen|screening)\s+(?:your|my|the\s+applicant'?s?)\b|to\s+(?:check|verify|validate|confirm|investigate|screen)\s+(?:your|my|the\s+applicant'?s?)\b|confirm\s+(?:that\s+)?(?:i|you|my|your)\b|please\s+confirm\b|kindly\s+confirm\b|by\s+(?:submitting|checking|selecting|applying)\b)|(?:^|[\s:;,.("'])(?:i|ich)\s+(?:hereby\s+)?(?:confirm|certify|attest|declare|affirm|agree|consent|acknowledge|verify|validate|understand|represent|warrant|state|swear|accept|grant|permit|allow|best[aä]tige|versichere|erkl[aä]re|stimme|willige|akzeptiere|erkenne)\b|\bpersonal\s+data\b|\bpersonenbezogene\w*\s+daten\b|\bfuture\s+(?:vacancies|roles|opportunities|positions)\b|\bzuk[uü]nftige\w*\s+(?:stellen|vakanzen|positionen)\b)/i;
  const RESTRICTED_RE = /\b(password|passwort|kennwort|passphrase|pin|otp|tan|token|secret|captcha|iban|bic|bank\w*|kontonummer|credit.?card|kreditkarte\w*|steuernummer|sozialversicherung\w*|social\s+security)\b/i;
  const THIRD_PARTY_CONTACT_RE = /\b(reference|referenz\w*|referee|emergency|notfall\w*|recruiter|hiring\s+manager|manager|supervisor|vorgesetzt\w*|company|unternehmen\w*|employer|arbeitgeber\w*|contact\s+person|ansprechpartner\w*|spouse|partner|parent|guardian|next\s+of\s+kin|billing|rechnungs?\w*)\b/i;
  const EXCLUDED_FORM_RE = /\b(newsletter|subscribe|abonnieren|job\s*alert|suche|search|cookie|consent|login|log\s*in|sign\s*in|anmelden|registrier\w*|sign\s*up|create\s+account|passwort\s+vergessen|forgot\s+password|feedback|support|helpdesk|ticket|bug\s*report|contact\s+us|kontaktformular|kommentar|comment)\b/i;
  const IGNORED_TYPES = new Set(["hidden", "submit", "button", "reset", "image", "password", "search", "file"]);
  const DU_RE = /\b(erz[aä]hl\s+uns|dein(?:e[mnrs]?)?|dir|dich|du|euch|euer|eure[mnrs]?|bewirb\s+dich|schreib\s+uns)\b/i;
  const SIE_RE = /\b(erz[aä]hlen\s+sie|m[oö]chten\s+sie|wollen\s+sie|w[uü]rden\s+sie|ihr(?:e[mnrs]?)?\s+(?:nachricht|anschreiben|bewerbung|lebenslauf|gehaltsvorstellung|eintrittstermin|k[uü]ndigungsfrist|vorname|nachname)|bewerben\s+sie\s+sich|teilen\s+sie\s+uns|haben\s+sie|sind\s+sie|ihnen)\b/i;
  const COVER_LETTER_FILE_RE = /(anschreiben|motivationsschreiben|cover[\s_-]*letter|motivation)/i;
  const CV_FILE_RE = /(?:^|[^a-z0-9])(?:lebenslauf|cv|resume|r[eé]sum[eé]|curriculum)(?:$|[^a-z0-9])/i;
  const GENERIC_APP_FILE_RE = /(bewerbungsunterlagen|unterlagen|dokumente|documents?|attachments?|anh[aä]nge)/i;
  const IMAGE_ONLY_FILE_RE = /(?:(?:^|[^a-z0-9])(?:bewerbungs|profil|pass|licht)?(?:foto|bild)(?:$|[^a-z0-9])|photo|avatar|portrait|headshot|picture|(?:^|[^a-z0-9])image(?:$|[^a-z0-9]))/i;
  const APP_FORM_CUE_RE = /\b(bewerb\w*|apply|application|lebenslauf|cv|resume|anschreiben|cover\s*letter|gehaltsvorstellung|eintrittstermin)\b/i;
  const SALARY_CONTEXT_RE = /(?:\b(?:salary|compensation|stundenlohn|stundensatz)\b|gehalt)/i;
  const NOTICE_CONTEXT_RE = /\b(k[uü]ndigungsfrist|notice\s+period)\b/i;
  const PERIOD_YEAR_RE = /(?:jahres|bruttojahres|\bjahr\b|\bannual\b|\byearly\b|\bper\s+year\b|\bp\.?\s*a\.?|\/\s*(?:year|yr|jahr)\b)/i;
  const PERIOD_MONTH_RE = /(?:monats|monatlich|\bmonat\b|\bmonthly\b|\bper\s+month\b|\bpro\s+monat\b|\/\s*(?:month|mo|monat)\b)/i;
  const PERIOD_WEEK_RE = /(?:wochengehalt|wochenlohn|w[oö]chentlich|\bweekly\b|\bper\s+week\b|\bpro\s+woche\b|(?<!\d[hH])(?<!hrs)(?<!hour)(?<!hours)(?<!std)(?<!stunde)(?<!stunden)\s*\/\s*(?:week|wk|woche)\b)/i;
  const PERIOD_DAY_RE = /(?:tagessatz|tagesgehalt|tageslohn|t[aä]glich|\bdaily\b|\bper\s+day\b|\bpro\s+tag\b|(?<!\d[hH])(?<!hrs)(?<!hour)(?<!hours)(?<!std)\s*\/\s*(?:day|tag)\b)/i;
  const PERIOD_HOUR_RE = /(?:stundenlohn|stundensatz|\bstunden?\b|\bhourly\b|\bper\s+hour\b|\bpro\s+stunde\b|\/\s*(?:hour|hr|stunde|std)\b)/i;
  const CURRENT_SALARY_RE = /\b(current|present|previous|prior|last|existing|aktuell\w*|bisherig\w*|derzeitig\w*|letzt\w*)\b/i;
  const QUANTITATIVE_RE = /\b(how\s+many|wie\s+viele|number\s+of|anzahl|days\s+per\s+week|tage\s+pro\s+woche|in\s+weeks|in\s+wochen|in\s+days|in\s+tagen|in\s+months|in\s+monaten)\b/i;
  const NON_CURRENCY_ACRONYMS = new Set([
    "FTE", "OTE", "CTC", "GPA", "MBA", "PHD", "PDF", "MIN", "MAX", "NET", "AVG", "EST",
    "PER", "FOR", "AND", "THE", "YOU", "ARE", "NOT", "YES", "DER", "DIE", "DAS", "UND",
    "MIT", "VON", "PRO", "BIS", "STD", "MON", "JAH", "HRS", "DAY", "JOB", "PAY", "TAX",
    "RAW", "ANN", "GRO", "SAL", "CUR", "EXP", "REQ",
  ]);
  const NON_CURRENCY_LOWER_3 = new Set([
    "the", "and", "for", "per", "all", "any", "one", "two", "six", "ten", "net", "max",
    "min", "ote", "ctc", "fte", "der", "die", "das", "dem", "den", "ein", "pro", "bis",
    "von", "mit", "und", "our", "his", "her", "its", "you", "now", "day", "hrs", "job",
    "pay", "tax", "raw",
  ]);
  const CURRENCY_PATTERNS = [
    ["EUR", /(?:\bEUR\b|\beuros?\b|€)/i],
    ["AUD", /(?:\bAUD\b|\bA\$)/i],
    ["CAD", /(?:\bCAD\b|\bC\$)/i],
    ["NZD", /(?:\bNZD\b|\bNZ\$)/i],
    ["HKD", /(?:\bHKD\b|\bHK\$)/i],
    ["SGD", /(?:\bSGD\b|\bS\$)/i],
    ["BRL", /(?:\bBRL\b|\bR\$)/i],
    ["USD", /(?:\bUSD\b|\bUS\$|\bdollars?\b|(?<![ACSRHZK])\$)/i],
    ["CHF", /(?:\bCHF\b|\bfranken\b|\bswiss\s+francs?\b)/i],
    ["GBP", /(?:\bGBP\b|\bpounds?\b|£)/i],
    ["INR", /(?:\bINR\b|\brupees?\b|\bRs\.?(?!\w)|₹)/i],
    ["JPY", /(?:\bJPY\b|\byen\b|¥)/i],
    ["CNY", /(?:\bCNY\b|\bRMB\b|\byuan\b)/i],
    ["KRW", /(?:\bKRW\b|\bwon\b|₩)/i],
    ["PLN", /(?:\bPLN\b|\bz[łl]ot(?:y|ych|e)\b|zł)/i],
    ["NGN", /(?:\bNGN\b|\bnaira\b|₦)/i],
    ["BDT", /(?:\bBDT\b|\btakas?\b|৳)/i],
    ["CZK", /(?:\bCZK\b|Kč)/i],
    ["HUF", /(?:\bHUF\b|\bforint\b|\bFt\b)/i],
    ["TRY", /(?:\bTRY\b|₺)/i],
    ["ILS", /(?:\bILS\b|₪)/i],
    ["PHP", /(?:\bPHP\b|₱)/i],
    ["THB", /(?:\bTHB\b|\bbaht\b|฿)/i],
    ["VND", /(?:\bVND\b|₫)/i],
    ["UAH", /(?:\bUAH\b|₴)/i],
    ["RUB", /(?:\bRUB\b|₽)/i],
    ["__OTHER__", /\b(?:shillings?|dinars?|dirhams?|riyals?|pesos?|kronor|kroner|rand|ringgit|cedis?|tenge|lari|manat|dram|ksh|ush|tsh|rm|rp|kr)\b/i],
  ];
  const KNOWN_CURRENCY_SYMBOLS = new Set(["€", "$", "£", "₹", "¥", "₩", "₦", "৳", "₺", "₪", "₱", "฿", "₫", "₴", "₽"]);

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

  function splitIdentifierText(text) {
    return String(text || "")
      .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
      .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
      .replace(/[_\-\[\].]+/g, " ");
  }

  function isOversizedSelect(el) {
    return Boolean(el && (el.tagName || "").toLowerCase() === "select" && (el.options || []).length > MAX_OPTIONS);
  }

  function collectControlOptions(el, limit = MAX_OPTIONS) {
    if (!el || (el.tagName || "").toLowerCase() !== "select") return [];
    const values = [];
    const rawOpts = [...(el.options || [])].slice(0, limit);
    for (const opt of rawOpts) {
      const text = (opt.textContent || "").replace(/\s+/g, " ").trim().slice(0, MAX_OPTION_CHARS);
      const val = String(opt.value || "").trim().slice(0, MAX_OPTION_CHARS);
      if (text) values.push(text);
      if (val && val !== text) values.push(val);
    }
    return values;
  }

  function fieldSemanticSignature(el, doc) {
    const tag = (el?.tagName || "").toLowerCase();
    const type = tag === "input" ? (el?.type || "text").toLowerCase() : tag;
    const label = getLabelText(el, doc);
    const legend = getFieldsetLegend(el);
    const help = getHelpText(el, label, doc);
    const placeholder = el?.placeholder || "";
    const optCount = tag === "select" ? (el?.options || []).length : 0;
    const options = tag === "select" ? collectControlOptions(el, MAX_SAFETY_SCAN_OPTIONS).join("|") : "";
    return `${tag}|${type}|${normalizeText(legend)}|${normalizeText(label)}|${normalizeText(placeholder)}|${normalizeText(help)}|${optCount}|${normalizeText(options)}`;
  }

  function radioGroupSignature(radios, doc) {
    return radios
      .map((el) => {
        const label = getLabelText(el, doc);
        const help = getHelpText(el, label, doc);
        return `${normalizeText(getFieldsetLegend(el))}|${normalizeText(label)}|${normalizeText(help)}|${normalizeText(el.value || "")}`;
      })
      .join("||");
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
    const tag = (el?.tagName || "").toLowerCase();
    if (tag === "select" && (el?.options || []).length > MAX_SAFETY_SCAN_OPTIONS) {
      return true;
    }
    const label = extraMeta.label !== undefined ? extraMeta.label : getLabelText(el, doc);
    const legend = extraMeta.legend !== undefined ? extraMeta.legend : getFieldsetLegend(el);
    const helpText = extraMeta.helpText !== undefined ? extraMeta.helpText : getHelpText(el, label, doc);
    const options = tag === "select"
      ? collectControlOptions(el, MAX_SAFETY_SCAN_OPTIONS)
      : (extraMeta.options !== undefined ? extraMeta.options : []);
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
    if (meta.el && isExcludedForm(meta.el)) return null;
    if (isConsentField(meta) || isRestrictedField(meta)) return null;
    const ownerCheckText = splitIdentifierText(
      `${meta.legend || ""} ${meta.label || ""} ${meta.placeholder || ""} ${meta.helpText || ""} ${meta.name || ""} ${meta.id || ""}`
    );
    if (THIRD_PARTY_CONTACT_RE.test(ownerCheckText)) return null;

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

  function combinedFieldContext(meta) {
    return splitIdentifierText(
      `${meta.legend || ""} ${meta.label || ""} ${meta.placeholder || ""} ${meta.helpText || ""} ${meta.name || ""} ${meta.id || ""}`
    );
  }

  function detectAskedSalaryPeriod(meta) {
    const text = combinedFieldContext(meta);
    if (PERIOD_HOUR_RE.test(text)) return "hour";
    if (PERIOD_DAY_RE.test(text)) return "day";
    if (PERIOD_WEEK_RE.test(text)) return "week";
    if (PERIOD_MONTH_RE.test(text)) return "month";
    if (PERIOD_YEAR_RE.test(text)) return "year";
    return null;
  }

  function detectAskedCurrencies(meta) {
    const text = combinedFieldContext(meta);
    const found = new Set();
    for (const [code, regex] of CURRENCY_PATTERNS) {
      if (regex.test(text)) found.add(code);
    }
    for (const match of text.matchAll(/\p{Sc}/gu)) {
      if (!KNOWN_CURRENCY_SYMBOLS.has(match[0])) found.add("__OTHER__");
    }
    for (const match of text.matchAll(/\b([A-Z]{3})\b/g)) {
      if (!NON_CURRENCY_ACRONYMS.has(match[1])) found.add(match[1]);
    }
    for (const match of text.matchAll(/\bin\s+([a-z]{3})\b/gi)) {
      const lower = match[1].toLowerCase();
      if (!NON_CURRENCY_LOWER_3.has(lower)) found.add(lower.toUpperCase());
    }
    return [...found];
  }

  function isFieldSafetyRefused(key, meta, profileFacts) {
    const prefs = profileFacts?.preferences || {};
    const fieldContext = combinedFieldContext(meta);
    const isSalaryField = key === "salary" || SALARY_CONTEXT_RE.test(fieldContext);
    const isNoticeField = key === "notice_period" || NOTICE_CONTEXT_RE.test(fieldContext);
    if (isSalaryField) {
      if (CURRENT_SALARY_RE.test(fieldContext)) return true;
      const currency = String(prefs.salary_currency || "").trim().toUpperCase();
      const savedPeriod = normalizeSalaryPeriod(prefs.salary_period);
      const askedCurrencies = detectAskedCurrencies(meta);
      if (askedCurrencies.length && (!currency || askedCurrencies.length > 1 || askedCurrencies[0] !== currency)) return true;
      const askedPeriod = detectAskedSalaryPeriod(meta);
      if (askedPeriod && (!savedPeriod || askedPeriod !== savedPeriod)) return true;
    }
    if (isNoticeField && (meta.inputType === "number" || QUANTITATIVE_RE.test(fieldContext))) {
      return true;
    }
    return false;
  }

  function resolveProfileValue(key, profileFacts, meta = {}) {
    const contact = profileFacts?.contact || {};
    const prefs = profileFacts?.preferences || {};
    const fieldContext = combinedFieldContext(meta);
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

  function matchSelectOption(selectEl, value, { strictVisibleOption = false } = {}) {
    const target = normalizeText(value);
    if (!target) return null;
    if (strictVisibleOption) {
      if (isOversizedSelect(selectEl)) return null;
      const matches = [];
      for (const option of [...(selectEl.options || [])]) {
        if (option.disabled) continue;
        const rawText = String(option.textContent || "");
        const rawVal = String(option.value || "");
        if (isConsentText(rawText) || isConsentText(rawVal)) return null;
        if (normalizeText(rawText) === target) matches.push(option.value);
      }
      return matches.length === 1 ? matches[0] : null;
    }
    const aliases = {
      frau: ["frau", "ms", "mrs", "miss", "female", "weiblich", "f", "w"],
      herr: ["herr", "mr", "male", "mannlich", "m"],
      deutschland: ["deutschland", "germany", "de"],
      germany: ["germany", "deutschland", "de"],
    };
    const candidates = new Set([target, ...(aliases[target] || [])]);
    for (const option of [...(selectEl.options || [])]) {
      if (option.disabled) continue;
      const optText = normalizeText(option.textContent || "");
      const optVal = normalizeText(option.value || "");
      if (candidates.has(optText) || candidates.has(optVal)) return option.value;
    }
    return null;
  }

  function setControlValue(el, value, { strictVisibleOption = false } = {}) {
    if (!el || el.disabled || el.readOnly) return { ok: false, reason: "disabled" };
    const tag = (el.tagName || "").toLowerCase();
    const existing = String(el.value || "").trim();
    if (existing && normalizeText(existing) !== normalizeText(value)) {
      return { ok: false, reason: "preserved" };
    }
    let nextValue = String(value || "");
    if (tag === "select") {
      if (strictVisibleOption && isOversizedSelect(el)) {
        return { ok: false, reason: "too_many_options" };
      }
      const matched = matchSelectOption(el, nextValue, { strictVisibleOption });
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

  function normalizeFileTokenText(text) {
    return String(text || "")
      .replace(/([a-z])([A-Z])/g, "$1 $2")
      .replace(/[_\-]+/g, " ");
  }

  function getOwnFileInputText(el, doc) {
    return `${getLabelText(el, doc)} ${el.name || ""} ${el.id || ""} ${el.getAttribute?.("aria-label") || ""}`.trim();
  }

  function isExcludedForm(el) {
    const form = el?.form;
    if (!form) return false;
    const formControls = typeof form.querySelectorAll === "function"
      ? [...form.querySelectorAll('input[type="password"]')]
      : [];
    if (formControls.length > 0) return true;
    const formMeta = splitIdentifierText(`${form.id || ""} ${form.className || ""} ${form.action || ""} ${form.name || ""}`);
    if (EXCLUDED_FORM_RE.test(formMeta)) return true;
    const formText = String(form.textContent || "").slice(0, 600);
    if (EXCLUDED_FORM_RE.test(formText) && !APP_FORM_CUE_RE.test(`${formMeta} ${formText}`)) return true;
    return false;
  }

  function hasApplicationFormEvidence(el, doc) {
    if (isExcludedForm(el)) return false;
    if (el?.form) {
      const formMeta = splitIdentifierText(`${el.form.id || ""} ${el.form.className || ""} ${el.form.action || ""} ${el.form.name || ""}`);
      const formText = `${formMeta} ${String(el.form.textContent || "").slice(0, 1500)}`;
      return APP_FORM_CUE_RE.test(formText);
    }
    const ownAndHelp = splitIdentifierText(`${getOwnFileInputText(el, doc)} ${getHelpText(el, "", doc)}`);
    if (EXCLUDED_FORM_RE.test(ownAndHelp)) return false;
    const bodyText = String(doc?.body?.textContent || "").slice(0, 2000);
    return APP_FORM_CUE_RE.test(bodyText);
  }

  function isPdfCompatibleFileInput(el, doc) {
    if (!el || el.disabled) return false;
    const accept = String(el.accept || el.getAttribute?.("accept") || "").toLowerCase().trim();
    if (accept) {
      const tokens = accept.split(",").map((s) => s.trim()).filter(Boolean);
      const allowsPdf = tokens.some((tok) => tok === "application/pdf" || tok === ".pdf" || tok === "*/*" || tok === "application/*");
      if (!allowsPdf) return false;
    }
    const ownNorm = normalizeFileTokenText(getOwnFileInputText(el, doc));
    if (IMAGE_ONLY_FILE_RE.test(ownNorm) && !CV_FILE_RE.test(ownNorm) && !COVER_LETTER_FILE_RE.test(ownNorm)) {
      return false;
    }
    const fullNorm = normalizeFileTokenText(`${ownNorm} ${getHelpText(el, "", doc)}`);
    if (IMAGE_ONLY_FILE_RE.test(fullNorm) && !CV_FILE_RE.test(fullNorm) && !COVER_LETTER_FILE_RE.test(fullNorm)) {
      return false;
    }
    return true;
  }

  function classifyFileInput(el, doc) {
    if (!isPdfCompatibleFileInput(el, doc)) return "incompatible";
    const ownNorm = normalizeFileTokenText(getOwnFileInputText(el, doc));
    const fullNorm = normalizeFileTokenText(`${ownNorm} ${getHelpText(el, "", doc)}`);
    const isCvOwn = CV_FILE_RE.test(ownNorm);
    const isCoverOwn = COVER_LETTER_FILE_RE.test(ownNorm);
    if (isExcludedForm(el) && !isCvOwn && !isCoverOwn) {
      return "incompatible";
    }
    if (isCvOwn && !isCoverOwn) return "cv";
    if (isCoverOwn && !isCvOwn) return "cover_letter";
    const isCv = isCvOwn || CV_FILE_RE.test(fullNorm);
    const isCover = isCoverOwn || COVER_LETTER_FILE_RE.test(fullNorm);
    if (isCv && !isCover) return "cv";
    if (isCover && !isCv) return "cover_letter";
    if (isCv && isCover) return "multi";
    if (!hasApplicationFormEvidence(el, doc)) {
      return isExcludedForm(el) ? "incompatible" : "unclassified";
    }
    if (el.multiple && GENERIC_APP_FILE_RE.test(fullNorm)) return "multi";
    if (GENERIC_APP_FILE_RE.test(fullNorm)) return "application_doc";
    if (el.multiple) return "multi";
    return "unclassified";
  }

  function findPregeneratedMatch(meta, pregeneratedAnswers) {
    if (!Array.isArray(pregeneratedAnswers) || !pregeneratedAnswers.length) return null;
    if (meta.tag === "select" && isOversizedSelect(meta.el)) return null;
    const metaType = meta.tag === "textarea" ? "textarea" : meta.tag === "select" ? "select" : meta.inputType;
    const normLabel = normalizeText(stripRequiredMarkers(meta.label || ""));
    const normId = normalizeText(meta.id || "");
    const normName = normalizeText(meta.name || "");
    const normHelp = normalizeText(meta.helpText || "");
    const normPlaceholder = normalizeText(meta.placeholder || "");
    const normLegend = normalizeText(meta.legend || "");
    for (const answer of pregeneratedAnswers) {
      if (!answer || answer.status !== "answered" || !String(answer.value || "").trim()) continue;
      if (answer.field_type && answer.field_type !== metaType) continue;
      const ansId = normalizeText(answer.id || "");
      const ansLabel = normalizeText(stripRequiredMarkers(answer.label || ""));
      let keyMatched = false;
      if (normLabel && ansLabel) {
        keyMatched = ansLabel === normLabel;
      } else {
        keyMatched = Boolean((ansId && (ansId === normId || ansId === normName)) || (ansLabel && ansLabel === normLabel));
      }
      if (!keyMatched) continue;
      const ansHelp = normalizeText(answer.help_text || "");
      const ansPlaceholder = normalizeText(answer.placeholder || "");
      if (normHelp !== ansHelp) continue;
      if (normPlaceholder !== ansPlaceholder) continue;
      if (normLegend && !ansHelp.includes(normLegend) && !ansLabel.includes(normLegend)) continue;
      return answer;
    }
    return null;
  }

  function radioGroupKey(el, formList) {
    const formIndex = el.form ? formList.indexOf(el.form) : -1;
    return `${formIndex}:${el.name || ""}`;
  }

  function scanAndFill(doc, profileFacts, pregeneratedAnswers = [], { fill = true } = {}) {
    const allControls = [...doc.querySelectorAll("input,textarea,select")].slice(0, MAX_SCAN_CONTROLS);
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
      if (el.dataset) {
        el.dataset.radiusFieldId = qid;
        el.dataset.radiusFieldSig = fieldSemanticSignature(el, doc);
      }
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
      if (isExcludedForm(meta.el)) continue;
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
            helpParts: [],
            helpText: "",
            options: [],
            elements: [],
            checked: false,
            required: meta.required,
            restricted: false,
          };
          radioGroups.set(gKey, group);
        }
        if (meta.helpText && !group.helpParts.includes(meta.helpText)) {
          group.helpParts.push(meta.helpText);
          group.helpText = group.helpParts.join(" ").slice(0, 400);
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
      const safetyRefused = isFieldSafetyRefused(key, meta, profileFacts);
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
        const res = setControlValue(meta.el, pre.value, { strictVisibleOption: true });
        if (res.ok) {
          prefilled.push({ id: meta.qid, label: meta.label || pre.label });
          continue;
        }
      }

      if (meta.tag === "select" && isOversizedSelect(meta.el)) {
        skipped.push({ id: meta.qid, label: meta.label || meta.name, reason: "too_many_options" });
        continue;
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
      const sig = radioGroupSignature(group.elements, doc);
      for (const radioEl of group.elements) {
        if (radioEl.dataset) radioEl.dataset.radiusRadioSig = sig;
      }
      if (group.checked || group.options.length < 2) continue;
      if (group.options.length > MAX_OPTIONS) {
        skipped.push({ id: group.gid, label: group.label, reason: "too_many_options" });
        continue;
      }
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
          help_text: group.helpText.slice(0, 400),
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
    const controls = [...doc.querySelectorAll("input,textarea,select")].slice(0, MAX_SCAN_CONTROLS);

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
        const expectedRadioSig = radios[0].dataset?.radiusRadioSig;
        if (expectedRadioSig && radioGroupSignature(radios, doc) !== expectedRadioSig) {
          skipped.push({ id: answer.id, label: answer.label, reason: "field_changed" });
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
        const matchingRadios = radios.filter((el) => {
          const visibleLabel = getLabelText(el, doc);
          return normalizeText(visibleLabel || el.value) === targetNorm;
        });
        const chosen = matchingRadios.length === 1 ? matchingRadios[0] : null;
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
      if (target.dataset?.radiusFieldSig && fieldSemanticSignature(target, doc) !== target.dataset.radiusFieldSig) {
        skipped.push({ id: answer.id, label: answer.label, reason: "field_changed" });
        continue;
      }
      if (isExcludedForm(target)) {
        skipped.push({ id: answer.id, label: answer.label, reason: "excluded_form" });
        continue;
      }
      if (isControlRestricted(target, doc) || isConsentText(answer.label) || isConsentText(answer.value)) {
        needsUser.push({ id: answer.id, label: answer.label, reason: "Requires your direct confirmation." });
        continue;
      }
      if (isOversizedSelect(target)) {
        skipped.push({ id: answer.id, label: answer.label, reason: "too_many_options" });
        continue;
      }
      const res = setControlValue(target, answer.value, { strictVisibleOption: true });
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
