import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const require = createRequire(import.meta.url);
const autofill = require("../extensions/application-companion/autofill.js");
const radiusClient = require("../extensions/application-companion/radius-client.js");

function makeElement({
  tag = "input",
  type = "text",
  id = "",
  name = "",
  label = "",
  helpText = "",
  placeholder = "",
  autocomplete = "",
  accept = "",
  value = "",
  checked = false,
  required = false,
  maxLength = -1,
  disabled = false,
  multiple = false,
  form = null,
  fieldsetLegend = "",
  options = [],
}) {
  const events = [];
  const el = {
    tagName: tag.toUpperCase(),
    type,
    id,
    name,
    placeholder,
    accept,
    value,
    checked,
    required,
    maxLength,
    disabled,
    readOnly: false,
    multiple,
    form,
    files: [],
    dataset: {},
    labels: label ? [{ textContent: label }] : [],
    options: options.map((opt) =>
      typeof opt === "string" ? { value: opt, textContent: opt, disabled: false } : { disabled: false, ...opt }
    ),
    previousElementSibling: helpText ? { matches: () => true, textContent: helpText } : null,
    parentElement: {},
    getClientRects: () => [{ width: 100, height: 24 }],
    closest: (selector) => {
      if (selector === "fieldset" && fieldsetLegend) {
        return { querySelector: (q) => (q === "legend" ? { textContent: fieldsetLegend } : null) };
      }
      return null;
    },
    getAttribute: (attr) => {
      if (attr === "autocomplete") return autocomplete;
      if (attr === "accept") return accept;
      return "";
    },
    click() {
      if (this.type === "radio") this.checked = true;
    },
    dispatchEvent: (ev) => {
      events.push(ev.type);
      return true;
    },
    _events: events,
  };
  return el;
}

function makeDoc(controls, bodyText = "Erzähl uns bitte etwas von dir. Deine Bewerbung bei Nordlicht.") {
  return {
    body: { textContent: bodyText },
    querySelectorAll: (selector) => {
      if (selector === 'input[type="file"]') {
        return controls.filter((c) => c.tagName === "INPUT" && c.type === "file");
      }
      return controls;
    },
    querySelector: () => null,
    getElementById: () => null,
  };
}

test("radiusClient normalizes origins and sanitizes tab URLs", () => {
  assert.equal(radiusClient.normalizeRadiusOrigin("radius.example.com/settings"), "https://radius.example.com");
  assert.equal(radiusClient.normalizeRadiusOrigin("http://localhost:8000/"), "http://localhost:8000");
  assert.throws(() => radiusClient.normalizeRadiusOrigin("http://radius.example.com"), /https/i);
  assert.throws(() => radiusClient.normalizeRadiusOrigin(""), /Enter your Radius/i);

  assert.equal(
    radiusClient.sanitizeTabUrl("https://nordlicht-werk.de/apply?jobID=42&token=secret&utm_source=ba#top", "https://radius.example.com"),
    "https://nordlicht-werk.de/apply?jobID=42"
  );
  assert.equal(
    radiusClient.sanitizeTabUrl("https://nordlicht-werk.de/portal/#/apply/42?code=abc", "https://radius.example.com"),
    "https://nordlicht-werk.de/portal/#/apply/42"
  );
  assert.equal(
    radiusClient.sanitizeTabUrl("https://radius.example.com/jobs/1/apply", "https://radius.example.com"),
    ""
  );
  assert.equal(radiusClient.sanitizeTabUrl("chrome://extensions", "https://radius.example.com"), "");
});

test("radiusClient.fetchPdfBase64 verifies content type and PDF header", async () => {
  const originalFetch = globalThis.fetch;
  try {
    const client = radiusClient.createClient("https://radius.example.com");

    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      headers: { get: (name) => (name.toLowerCase() === "content-type" ? "application/pdf" : "") },
      arrayBuffer: async () => new TextEncoder().encode("%PDF-1.4 valid").buffer,
    });
    const b64 = await client.fetchPdfBase64("/api/v1/profiles/1/apply-documents/cv?job_id=1");
    assert.equal(Buffer.from(b64, "base64").toString("utf8"), "%PDF-1.4 valid");

    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      headers: { get: (name) => (name.toLowerCase() === "content-type" ? "text/html; charset=utf-8" : "") },
      arrayBuffer: async () => new TextEncoder().encode("<html>Login</html>").buffer,
    });
    await assert.rejects(() => client.fetchPdfBase64("/api/v1/profiles/1/apply-documents/cv?job_id=1"), /non-PDF/i);

    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      headers: { get: (name) => (name.toLowerCase() === "content-type" ? "application/pdf" : "") },
      arrayBuffer: async () => new TextEncoder().encode("<!DOCTYPE html>login").buffer,
    });
    await assert.rejects(() => client.fetchPdfBase64("/api/v1/profiles/1/apply-documents/cv?job_id=1"), /valid PDF/i);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("scanAndFill maps split German fields, bare Name with Vorname, pregenerated answers, and emits short IDs", () => {
  const firstName = makeElement({ id: "first", label: "Vorname *" });
  const surname = makeElement({ id: "last", label: "Name *" });
  const email = makeElement({ id: "email", type: "email", label: "E-Mail *" });
  const street = makeElement({ id: "street", label: "Straße" });
  const houseNo = makeElement({ id: "hnr", label: "Hausnummer" });
  const existingPhone = makeElement({ id: "phone", type: "tel", label: "Telefon", value: "+49 170 999999" });
  const intro = makeElement({
    tag: "textarea",
    id: "message",
    name: "message",
    label: "Deine Nachricht *",
    helpText: "Erzähl uns bitte etwas von dir.",
    maxLength: 1500,
    required: true,
  });
  const longName = "custom_application_screening_question_".repeat(5);
  const sourceSelect = makeElement({
    tag: "select",
    id: longName,
    name: longName,
    label: "Wie bist du auf uns aufmerksam geworden?",
    options: [
      { value: "", textContent: "Bitte wählen" },
      { value: "ba", textContent: "Arbeitsagentur" },
      { value: "site", textContent: "Website" },
    ],
  });
  const privacy = makeElement({ id: "gdpr", type: "checkbox", label: "Ich stimme der Datenschutzerklärung zu" });
  const password = makeElement({ id: "pw", type: "password", label: "Passwort" });
  const upload = makeElement({ id: "docs", type: "file", label: "Lebenslauf & Anschreiben", multiple: true });

  const doc = makeDoc([
    firstName,
    surname,
    email,
    street,
    houseNo,
    existingPhone,
    intro,
    sourceSelect,
    privacy,
    password,
    upload,
  ]);

  const profileFacts = {
    contact: {
      first_name: "Mara",
      last_name: "Beispiel",
      email: "mara@example.test",
      phone: "+49 170 111111",
      street: "Hauptstraße",
      house_number: "12a",
    },
    preferences: {},
  };

  const pregenerated = [
    { id: "message", label: "Deine Nachricht *", value: "Hallo liebes Nordlicht-Team!", status: "answered" },
  ];

  const result = autofill.scanAndFill(doc, profileFacts, pregenerated, { fill: true });
  assert.equal(firstName.value, "Mara");
  assert.equal(surname.value, "Beispiel");
  assert.equal(email.value, "mara@example.test");
  assert.equal(street.value, "Hauptstraße");
  assert.equal(houseNo.value, "12a");
  assert.equal(existingPhone.value, "+49 170 999999");
  assert.equal(intro.value, "Hallo liebes Nordlicht-Team!");
  assert.equal(privacy.checked, false);
  assert.equal(password.value, "");
  assert.equal(result.tone, "du");
  assert.equal(result.hasCoverLetterUpload, true);
  assert.equal(result.prefilled.length, 1);
  assert.equal(result.remainingQuestions.length, 1);
  assert.match(result.remainingQuestions[0].id, /^q_\d+$/);
  assert.equal(result.remainingQuestions[0].id, sourceSelect.dataset.radiusFieldId);
  assert.deepEqual(result.remainingQuestions[0].options, ["Arbeitsagentur", "Website"]);
});

test("scanAndFill parses WHATWG autocomplete tokens, enforces salary unit compatibility, and excludes profile fields when fill=false", () => {
  const first = makeElement({ autocomplete: "given-name" });
  const last = makeElement({ autocomplete: "family-name" });
  const country = makeElement({ autocomplete: "country-name" });
  const street = makeElement({ autocomplete: "shipping street-address" });
  const email = makeElement({ type: "email", label: "E-Mail" });
  const annualNum = makeElement({ type: "number", label: "Jahresgehalt (EUR)" });
  const hourly = makeElement({ type: "text", label: "Stundenlohn" });
  const custom = makeElement({ tag: "textarea", label: "Warum passt du ins Team?" });

  const facts = {
    contact: {
      first_name: "Mara",
      last_name: "Beispiel",
      country: "Deutschland",
      street: "Hauptstraße",
      house_number: "12",
      email: "mara@example.test",
    },
    preferences: {
      salary_amount: 65000,
      salary_currency: "EUR",
      salary_period: "year",
    },
  };

  const dryScan = autofill.scanAndFill(makeDoc([first, last, country, street, email, annualNum, hourly, custom]), facts, [], { fill: false });
  assert.equal(first.value, "");
  assert.equal(email.value, "");
  assert.deepEqual(
    dryScan.remainingQuestions.map((q) => q.label),
    ["Stundenlohn", "Warum passt du ins Team?"]
  );

  const filled = autofill.scanAndFill(makeDoc([first, last, country, street, email, annualNum, hourly, custom]), facts, [], { fill: true });
  assert.equal(first.value, "Mara");
  assert.equal(last.value, "Beispiel");
  assert.equal(country.value, "Deutschland");
  assert.equal(street.value, "Hauptstraße 12");
  assert.equal(annualNum.value, "65000");
  assert.equal(hourly.value, "");
  assert.ok(filled.filled.some((item) => item.key === "salary"));

  const incompleteSalary = makeElement({ label: "Gehaltsvorstellung" });
  autofill.scanAndFill(
    makeDoc([incompleteSalary]),
    { contact: {}, preferences: { salary_amount: 65000 } },
    [],
    { fill: true }
  );
  assert.equal(incompleteSalary.value, "");
});

test("radio groups reject consent at scan and apply time, preserve checked radios, and select valid non-consent options", () => {
  const form = { textContent: "Bewerbung" };
  const consentYes = makeElement({ type: "radio", name: "q1", value: "yes", label: "I agree to data retention", form });
  const consentNo = makeElement({ type: "radio", name: "q1", value: "no", label: "No thanks", form });
  const preCheckedA = makeElement({ type: "radio", name: "relocate", value: "yes", label: "Ja", checked: true, form, fieldsetLegend: "Umzugsbereit?" });
  const preCheckedB = makeElement({ type: "radio", name: "relocate", value: "no", label: "Nein", form, fieldsetLegend: "Umzugsbereit?" });
  const permitYes = makeElement({ type: "radio", name: "work_permit", value: "yes", label: "Ja", form, fieldsetLegend: "Arbeitserlaubnis vorhanden?" });
  const permitNo = makeElement({ type: "radio", name: "work_permit", value: "no", label: "Nein", form, fieldsetLegend: "Arbeitserlaubnis vorhanden?" });
  const legendConsentYes = makeElement({ type: "radio", name: "pool", value: "1", label: "Ja", form, fieldsetLegend: "Einwilligung zur Aufnahme in den Bewerberpool" });
  const legendConsentNo = makeElement({ type: "radio", name: "pool", value: "0", label: "Nein", form, fieldsetLegend: "Einwilligung zur Aufnahme in den Bewerberpool" });

  const doc = makeDoc([consentYes, consentNo, preCheckedA, preCheckedB, permitYes, permitNo, legendConsentYes, legendConsentNo]);
  const scan = autofill.scanAndFill(doc, { contact: {}, preferences: {} }, [], { fill: false });

  assert.equal(scan.remainingQuestions.length, 1);
  assert.equal(scan.remainingQuestions[0].label, "Arbeitserlaubnis vorhanden?");
  const permitGroupId = scan.remainingQuestions[0].id;
  const consentGroupId = consentYes.dataset.radiusRadioGroup;
  const preCheckedGroupId = preCheckedA.dataset.radiusRadioGroup;
  const legendConsentGroupId = legendConsentYes.dataset.radiusRadioGroup;

  const applied = autofill.applyFormAnswers(doc, [
    { id: consentGroupId, label: "q1", status: "answered", value: "I agree to data retention" },
    { id: legendConsentGroupId, label: "pool", status: "answered", value: "Ja" },
    { id: preCheckedGroupId, label: "Umzugsbereit?", status: "answered", value: "Nein" },
    { id: permitGroupId, label: "Arbeitserlaubnis vorhanden?", status: "answered", value: "Ja" },
  ]);

  assert.equal(consentYes.checked, false);
  assert.equal(legendConsentYes.checked, false);
  assert.equal(preCheckedA.checked, true);
  assert.equal(preCheckedB.checked, false);
  assert.equal(permitYes.checked, true);
  assert.equal(applied.applied.length, 1);
  assert.equal(applied.needsUser.length, 2);
  assert.equal(applied.skipped.length, 1);
  assert.equal(applied.skipped[0].reason, "preserved");
});

test("applyFormAnswers applies grounded select and textarea answers and flags needs_user without mutating consent", () => {
  const intro = makeElement({ tag: "textarea", id: "message", label: "Deine Nachricht" });
  const select = makeElement({
    tag: "select",
    id: "referral",
    label: "Quelle",
    options: [
      { value: "", textContent: "Bitte wählen" },
      { value: "ba", textContent: "Arbeitsagentur" },
    ],
  });
  const consent = makeElement({ id: "consent", label: "Datenschutz einwilligen" });
  intro.dataset.radiusFieldId = "q_1";
  select.dataset.radiusFieldId = "q_2";
  consent.dataset.radiusFieldId = "q_3";

  const doc = makeDoc([intro, select, consent]);
  const res = autofill.applyFormAnswers(doc, [
    { id: "q_1", label: "Deine Nachricht", status: "answered", value: "Hallo Team!" },
    { id: "q_2", label: "Quelle", status: "answered", value: "Arbeitsagentur" },
    { id: "q_9", label: "Gehalt", status: "needs_user", value: "", reason: "Not saved in profile." },
    { id: "q_3", label: "Datenschutz einwilligen", status: "answered", value: "Ja" },
  ]);

  assert.equal(intro.value, "Hallo Team!");
  assert.equal(select.value, "ba");
  assert.equal(consent.value, "");
  assert.equal(res.applied.length, 2);
  assert.equal(res.needsUser.length, 2);
});

test("attachPdfs skips photo or unclassified inputs, reports accurate hasCoverLetterUpload, and routes CV and cover letter safely", () => {
  const originalDataTransfer = globalThis.DataTransfer;
  const originalFile = globalThis.File;
  globalThis.File = class FakeFile {
    constructor(parts, name, opts) {
      this.parts = parts;
      this.name = name;
      this.type = opts?.type;
    }
  };
  globalThis.DataTransfer = class FakeDataTransfer {
    constructor() {
      this._list = [];
      this.items = { add: (f) => this._list.push(f) };
    }
    get files() {
      return this._list;
    }
  };

  try {
    const pdfB64 = Buffer.from("%PDF-1.4 sample").toString("base64");
    const photoInput = makeElement({ id: "avatar", type: "file", label: "Profilfoto", accept: "image/*" });
    const genericInput = makeElement({ id: "other", type: "file", label: "Datei auswählen" });
    const cvOnlyDoc = makeDoc([photoInput, genericInput]);
    const photoScan = autofill.scanAndFill(cvOnlyDoc, { contact: {}, preferences: {} }, [], { fill: false });
    assert.equal(photoScan.hasCoverLetterUpload, false);
    assert.equal(photoScan.fileSlotCount, 0);

    const refused = autofill.attachPdfs(cvOnlyDoc, [
      { key: "cv", filename: "Lebenslauf_Nordlicht_Mara.pdf", base64: pdfB64 },
    ]);
    assert.equal(refused.attached.length, 0);
    assert.equal(refused.skipped.length, 1);
    assert.equal(photoInput.files.length, 0);
    assert.equal(genericInput.files.length, 0);

    const cvInput = makeElement({ id: "cv_upload", type: "file", label: "Lebenslauf hochladen", accept: ".pdf" });
    const cvOnlyScan = autofill.scanAndFill(makeDoc([cvInput]), { contact: {}, preferences: {} }, [], { fill: false });
    assert.equal(cvOnlyScan.hasCoverLetterUpload, false);

    const letterInput = makeElement({ id: "letter_upload", type: "file", label: "Anschreiben (optional)", accept: "application/pdf" });
    const fullDoc = makeDoc([photoInput, cvInput, letterInput]);
    const fullScan = autofill.scanAndFill(fullDoc, { contact: {}, preferences: {} }, [], { fill: false });
    assert.equal(fullScan.hasCoverLetterUpload, true);
    const res = autofill.attachPdfs(fullDoc, [
      { key: "cv", filename: "Lebenslauf_Nordlicht_Mara.pdf", base64: pdfB64 },
      { key: "cover_letter", filename: "Anschreiben_Nordlicht_Mara.pdf", base64: pdfB64 },
    ]);
    assert.equal(res.attached.length, 2);
    assert.equal(res.skipped.length, 0);
    assert.equal(photoInput.files.length, 0);
    assert.equal(cvInput.files[0].name, "Lebenslauf_Nordlicht_Mara.pdf");
    assert.equal(letterInput.files[0].name, "Anschreiben_Nordlicht_Mara.pdf");
  } finally {
    globalThis.DataTransfer = originalDataTransfer;
    globalThis.File = originalFile;
  }
});
