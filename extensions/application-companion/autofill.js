(() => {
  const MAX_QUESTIONS = 20;
  const MAX_OPTIONS = 40;
  const CONSENT_RE = /(datenschutz|privacy|consent|einwillig|zustimm|stimme .* zu|agree|terms|agb|nutzungsbedingungen|talent ?pool|newsletter|marketing|job ?alert|kontaktier)/i;
  const RESTRICTED_RE = /\b(password|passwort|kennwort|passphrase|pin|otp|tan|token|secret|captcha|iban|bic|bank\w*|kontonummer|credit.?card|kreditkarte\w*|steuernummer|sozialversicherung\w*|social\s+security)\b/i;
  const IGNORED_TYPES = new Set(["hidden", "submit", "button", "reset", "image", "password", "search", "file"]);
  const DU_RE = /\b(erz[aä]hl\s+uns|dein(?:e[mnrs]?)?|dir|dich|du|euch|euer|eure[mnrs]?|bewirb\s+dich|schreib\s+uns)\b/i;
  const SIE_RE = /\b(erz[aä]hlen\s+sie|ihr(?:e[mnrs]?)?\s+(?:nachricht|anschreiben|bewerbung|lebenslauf|gehaltsvorstellung|eintrittstermin|k[uü]ndigungsfrist|vorname|nachname)|bewerben\s+sie\s+sich|teilen\s+sie\s+uns|haben\s+sie|sind\s+sie)\b/i;
  const COVER_LETTER_FILE_RE = /(anschreiben|motivationsschreiben|cover\s*letter|motivation)/i;
  const CV_FILE_RE = /(lebenslauf|\bcv\b|resume|r[eé]sum[eé]|curriculum)/i;
  const GENERIC_FILE_RE = /(unterlagen|dokumente|bewerbungsunterlagen|documents?|attachments?|anh[aä]nge|files?|datei|upload|hochladen)/i;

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

  function getHelpText(el, labelText) {
    if (!el || !el.parentElement) return "";
    const candidates = [];
    const describedBy = (el.getAttribute && el.getAttribute("aria-describedby")) || "";
    if (describedBy && el.ownerDocument) {
      for (const ref of describedBy.trim().split(/\s+/)) {
        const node = el.ownerDocument.getElementById(ref);
        const text = (node?.textContent || "").replace(/\s+/g, " ").trim();
        if (text) candidates.push(text);
      }
    }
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

  function isConsentField(meta) {
    const combined = `${meta.label || ""} ${meta.helpText || ""} ${meta.name || ""} ${meta.id || ""}`;
    return CONSENT_RE.test(combined);
  }

  function isRestrictedField(meta) {
    if (meta.inputType === "password") return true;
    const combined = `${meta.label || ""} ${meta.placeholder || ""} ${meta.helpText || ""} ${meta.name || ""} ${meta.id || ""}`;
    return RESTRICTED_RE.test(combined);
  }

  function matchProfileKey(meta, { hasFirstNameSibling = false, hasHouseNumberSibling = false } = {}) {
    if (meta.tag === "textarea") return null;
    if (isConsentField(meta) || isRestrictedField(meta)) return null;

    const ac = normalizeText(meta.autocomplete || "").split(" ").pop() || "";
    const acMap = {
      "given name": "first_name",
      "family name": "last_name",
      "honorific prefix": "salutation",
      name: "full_name",
      email: "email",
      tel: "phone",
      "tel national": "phone",
      "street address": "street_with_number",
      "address line1": "street_with_number",
      "postal code": "postal_code",
      "address level2": "city",
      country: "country",
      "country name": "country",
      bday: "birth_date",
    };
    if (acMap[ac]) {
      if (acMap[ac] === "street_with_number" && hasHouseNumberSibling) return "street";
      return acMap[ac];
    }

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
    if (/\b(gehaltsvorstellung|gehalt|wunschgehalt|salary|compensation)\b/.test(full)) return "salary";
    return null;
  }

  function resolveProfileValue(key, profileFacts) {
    const contact = profileFacts?.contact || {};
    const prefs = profileFacts?.preferences || {};
    switch (key) {
      case "full_name":
        return [contact.first_name, contact.last_name].filter(Boolean).join(" ").trim();
      case "street_with_number":
        return [contact.street, contact.house_number].filter(Boolean).join(" ").trim();
      case "postal_city":
        return contact.postal_code && contact.city ? `${contact.postal_code} ${contact.city}`.trim() : "";
      case "available_from":
        return String(prefs.available_from || "").trim();
      case "notice_period":
        return String(prefs.notice_period || "").trim();
      case "salary": {
        if (prefs.salary_amount == null || prefs.salary_amount === "") return "";
        const amount = String(prefs.salary_amount).trim();
        const currency = String(prefs.salary_currency || "EUR").trim();
        return currency ? `${amount} ${currency}` : amount;
      }
      default:
        return String(contact[key] || "").trim();
    }
  }

  function formatDateForInput(el, value) {
    if (!value) return "";
    if (el.type === "date") {
      if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
      const de = /^(\d{2})\.(\d{2})\.(\d{4})$/.exec(value);
      if (de) return `${de[3]}-${de[2]}-${de[1]}`;
      return "";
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
    const bodyText = ((doc?.body?.textContent || "").slice(0, 4000));
    const du = (bodyText.match(new RegExp(DU_RE.source, "gi")) || []).length;
    const sie = (bodyText.match(new RegExp(SIE_RE.source, "gi")) || []).length;
    if (du > sie && du >= 1) return "du";
    if (sie > du && sie >= 1) return "sie";
    return "auto";
  }

  function controlId(el, index) {
    return el.dataset?.radiusFieldId || el.id || el.name || `radius_f_${index}`;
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
      if ((ansId && (ansId === normId || ansId === normName)) || (ansLabel && ansLabel === normLabel)) {
        return answer;
      }
    }
    return null;
  }

  function scanAndFill(doc, profileFacts, pregeneratedAnswers = [], { fill = true } = {}) {
    const allControls = [...doc.querySelectorAll("input,textarea,select")];
    const fileInputs = allControls.filter((el) => (el.type || "").toLowerCase() === "file" && !el.disabled);
    const hasCoverLetterUpload = fileInputs.some((el) => {
      const text = `${getLabelText(el, doc)} ${el.name || ""} ${el.id || ""} ${el.accept || ""}`;
      return COVER_LETTER_FILE_RE.test(text) || GENERIC_FILE_RE.test(text);
    }) || fileInputs.length > 0;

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
      const helpText = getHelpText(el, label);
      const rid = controlId(el, index);
      if (el.dataset) el.dataset.radiusFieldId = rid;
      return {
        el,
        index,
        rid,
        tag,
        inputType,
        id: el.id || "",
        name: el.name || "",
        label,
        helpText,
        placeholder: el.placeholder || "",
        autocomplete: (el.getAttribute && el.getAttribute("autocomplete")) || "",
        required: Boolean(el.required || /\*/.test(label)),
        maxLength: typeof el.maxLength === "number" && el.maxLength > 0 ? el.maxLength : null,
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
        let group = radioGroups.get(meta.name);
        if (!group) {
          const fieldset = meta.el.closest && meta.el.closest("fieldset");
          const legend = fieldset?.querySelector?.("legend")?.textContent?.replace(/\s+/g, " ").trim() || "";
          group = { name: meta.name, label: legend || meta.helpText || meta.name, options: [], checked: false, required: meta.required };
          radioGroups.set(meta.name, group);
        }
        if (meta.el.checked) group.checked = true;
        const optLabel = meta.label || meta.el.value || "";
        if (optLabel && !group.options.includes(optLabel)) group.options.push(optLabel);
        continue;
      }

      if (isConsentField(meta) || isRestrictedField(meta)) {
        skipped.push({ id: meta.rid, label: meta.label || meta.name, reason: "restricted" });
        continue;
      }

      const key = matchProfileKey(meta, { hasFirstNameSibling, hasHouseNumberSibling });
      if (key) {
        const value = resolveProfileValue(key, profileFacts);
        if (value && fill) {
          const res = setControlValue(meta.el, value);
          if (res.ok) {
            filled.push({ id: meta.rid, label: meta.label || key, key });
            continue;
          }
          skipped.push({ id: meta.rid, label: meta.label || key, reason: res.reason });
          continue;
        }
        if (String(meta.el.value || "").trim()) continue;
        if (!value && key !== "salary" && key !== "available_from" && key !== "notice_period") {
          skipped.push({ id: meta.rid, label: meta.label || key, reason: "missing_profile_fact" });
          continue;
        }
      }

      if (String(meta.el.value || "").trim()) continue;

      const pre = findPregeneratedMatch(meta, pregeneratedAnswers);
      if (pre && fill) {
        const res = setControlValue(meta.el, pre.value);
        if (res.ok) {
          prefilled.push({ id: meta.rid, label: meta.label || pre.label });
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
          .map((opt) => (opt.textContent || "").replace(/\s+/g, " ").trim())
          .slice(0, MAX_OPTIONS);
        if (options.length < 2) continue;
      }
      if (remainingQuestions.length < MAX_QUESTIONS) {
        remainingQuestions.push({
          id: meta.rid,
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
      if (CONSENT_RE.test(group.label) || RESTRICTED_RE.test(group.label)) continue;
      if (remainingQuestions.length < MAX_QUESTIONS) {
        remainingQuestions.push({
          id: `radio:${group.name}`,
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
      fileSlotCount: fileInputs.length,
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
      if (String(answer.id || "").startsWith("radio:")) {
        const radioName = String(answer.id).slice(6);
        const radios = controls.filter((el) => (el.type || "").toLowerCase() === "radio" && el.name === radioName && !el.disabled);
        const targetNorm = normalizeText(answer.value);
        const chosen = radios.find((el) => normalizeText(getLabelText(el, doc) || el.value) === targetNorm);
        if (chosen) {
          chosen.checked = true;
          if (typeof Event === "function" && typeof chosen.dispatchEvent === "function") {
            chosen.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
          }
          applied.push({ id: answer.id, label: answer.label });
        } else {
          skipped.push({ id: answer.id, label: answer.label, reason: "no_matching_radio" });
        }
        continue;
      }
      const target = controls.find((el) =>
        el.dataset?.radiusFieldId === answer.id || el.id === answer.id || el.name === answer.id
      );
      if (!target) {
        skipped.push({ id: answer.id, label: answer.label, reason: "control_not_found" });
        continue;
      }
      const meta = {
        label: getLabelText(target, doc),
        helpText: "",
        placeholder: target.placeholder || "",
        name: target.name || "",
        id: target.id || "",
        inputType: (target.type || "").toLowerCase(),
      };
      if (isConsentField(meta) || isRestrictedField(meta)) {
        needsUser.push({ id: answer.id, label: answer.label, reason: "Requires your direct confirmation." });
        continue;
      }
      const res = setControlValue(target, answer.value);
      if (res.ok) applied.push({ id: answer.id, label: answer.label });
      else skipped.push({ id: answer.id, label: answer.label, reason: res.reason });
    }
    return { applied, needsUser, skipped };
  }

  function classifyFileInput(el, doc) {
    const text = `${getLabelText(el, doc)} ${getHelpText(el, "")} ${el.name || ""} ${el.id || ""} ${el.getAttribute?.("aria-label") || ""}`;
    const isCv = CV_FILE_RE.test(text);
    const isCover = COVER_LETTER_FILE_RE.test(text);
    if (isCv && !isCover) return "cv";
    if (isCover && !isCv) return "cover_letter";
    if (el.multiple || (isCv && isCover) || GENERIC_FILE_RE.test(text)) return "multi";
    return "generic";
  }

  function attachPdfs(doc, files) {
    if (!Array.isArray(files) || !files.length) return { attached: [], skipped: [] };
    const inputs = [...doc.querySelectorAll('input[type="file"]')].filter((el) => !el.disabled);
    if (!inputs.length) return { attached: [], skipped: files.map((f) => ({ key: f.key, reason: "no_file_input" })) };

    const byKey = new Map(files.map((item) => [item.key, item]));
    const assignedKeys = new Set();
    const attached = [];
    const skipped = [];

    const toFileObj = (item) => {
      const binary = atob(item.base64);
      const bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
      return new File([bytes], item.filename, { type: "application/pdf" });
    };

    const assignToInput = (input, items) => {
      if (!items.length || (input.files && input.files.length > 0)) return [];
      const dt = new DataTransfer();
      const accepted = input.multiple ? items : items.slice(0, 1);
      for (const item of accepted) dt.items.add(toFileObj(item));
      input.files = dt.files;
      input.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
      input.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
      const retained = input.files ? input.files.length : 0;
      if (retained < accepted.length) return [];
      for (const item of accepted) assignedKeys.add(item.key);
      return accepted.map((item) => ({ key: item.key, filename: item.filename }));
    };

    for (const input of inputs) {
      const kind = classifyFileInput(input, doc);
      if (kind === "cv" && byKey.has("cv") && !assignedKeys.has("cv")) {
        attached.push(...assignToInput(input, [byKey.get("cv")]));
      } else if (kind === "cover_letter" && byKey.has("cover_letter") && !assignedKeys.has("cover_letter")) {
        attached.push(...assignToInput(input, [byKey.get("cover_letter")]));
      }
    }

    const remaining = files.filter((item) => !assignedKeys.has(item.key));
    if (remaining.length) {
      const emptyInputs = inputs.filter((el) => !el.files || el.files.length === 0);
      const multiInput = emptyInputs.find((el) => el.multiple);
      if (multiInput) {
        attached.push(...assignToInput(multiInput, remaining));
      } else if (emptyInputs.length === 1 && remaining.length) {
        attached.push(...assignToInput(emptyInputs[0], [remaining[0]]));
      } else {
        for (const item of remaining) {
          const slot = inputs.find((el) => !el.files || el.files.length === 0);
          if (!slot) break;
          attached.push(...assignToInput(slot, [item]));
        }
      }
    }

    for (const item of files) {
      if (!assignedKeys.has(item.key)) skipped.push({ key: item.key, filename: item.filename, reason: "no_free_slot" });
    }
    return { attached, skipped };
  }

  const api = {
    normalizeText,
    matchProfileKey,
    resolveProfileValue,
    isConsentField,
    isRestrictedField,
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
