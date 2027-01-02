import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";

const require = createRequire(import.meta.url);
const autofill = require("../extensions/application-companion/autofill.js");
const radiusClient = require("../extensions/application-companion/radius-client.js");
const POPUP_SRC = fs.readFileSync(
  path.resolve(path.dirname(new URL(import.meta.url).pathname), "../extensions/application-companion/popup.js"),
  "utf8"
);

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
  ariaDescribedBy = "",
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
      if (attr === "aria-describedby") return ariaDescribedBy;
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

function makeDoc(controls, bodyText = "Erzähl uns bitte etwas von dir. Deine Bewerbung bei Nordlicht.", nodesById = {}) {
  return {
    body: { textContent: bodyText },
    querySelectorAll: (selector) => {
      if (selector === 'input[type="file"]') {
        return controls.filter((c) => c.tagName === "INPUT" && c.type === "file");
      }
      return controls;
    },
    querySelector: () => null,
    getElementById: (id) => nodesById[id] || null,
  };
}

test("radiusClient normalizes origins, strips camelCase and AWS signed credentials, and disables auto_match when sensitive params drop", async () => {
  assert.equal(radiusClient.normalizeRadiusOrigin("radius.example.com/settings"), "https://radius.example.com");
  assert.equal(radiusClient.normalizeRadiusOrigin("http://localhost:8000/"), "http://localhost:8000");
  assert.throws(() => radiusClient.normalizeRadiusOrigin("http://radius.example.com"), /https/i);
  assert.throws(() => radiusClient.normalizeRadiusOrigin(""), /Enter your Radius/i);

  const awsInfo = radiusClient.sanitizeTabUrlInfo(
    "https://nordlicht-werk.de/apply?jobID=42&accessToken=sec&sessionToken=s1&email=a@b.de&X-Amz-Signature=deadbeef&utm_source=ba#top",
    "https://radius.example.com"
  );
  assert.equal(awsInfo.url, "https://nordlicht-werk.de/apply?jobID=42");
  assert.equal(awsInfo.strippedSensitive, true);

  const codeInfo = radiusClient.sanitizeTabUrlInfo("https://nordlicht-werk.de/apply?code=123", "https://radius.example.com");
  assert.equal(codeInfo.url, "https://nordlicht-werk.de/apply");
  assert.equal(codeInfo.strippedSensitive, true);

  const trackingInfo = radiusClient.sanitizeTabUrlInfo(
    "https://nordlicht-werk.de/apply?jobID=42&utm_source=ba",
    "https://radius.example.com"
  );
  assert.equal(trackingInfo.url, "https://nordlicht-werk.de/apply?jobID=42");
  assert.equal(trackingInfo.strippedSensitive, false);

  assert.equal(
    radiusClient.sanitizeTabUrl("https://nordlicht-werk.de/portal/#/apply/42?code=abc", "https://radius.example.com"),
    "https://nordlicht-werk.de/portal/#/apply/42"
  );
  assert.equal(
    radiusClient.sanitizeTabUrl("https://radius.example.com/jobs/1/apply", "https://radius.example.com"),
    ""
  );
  assert.equal(radiusClient.sanitizeTabUrl("chrome://extensions", "https://radius.example.com"), "");

  const originalFetch = globalThis.fetch;
  const sentBodies = [];
  try {
    globalThis.fetch = async (_url, opts) => {
      sentBodies.push(JSON.parse(opts.body));
      return { ok: true, status: 200, text: async () => "{}" };
    };
    const client = radiusClient.createClient("https://radius.example.com");
    await client.getContext(1, { url: "https://nordlicht-werk.de/apply?code=123" });
    await client.getContext(1, { url: "https://nordlicht-werk.de/apply?jobID=42&utm_source=ba" });
    assert.equal(sentBodies[0].auto_match, false);
    assert.equal(sentBodies[1].auto_match, true);
    await assert.rejects(() => client.saveApplyUrl(1, 9, "https://nordlicht-werk.de/apply?code=123"), /vacancy identifier/i);
    await assert.rejects(() => client.saveApplyUrl(1, 9, "https://nordlicht-werk.de/apply?code=123&lang=en"), /vacancy identifier/i);
    await assert.rejects(() => client.saveApplyUrl(1, 9, "https://nordlicht-werk.de/apply?code=123&source=organic"), /vacancy identifier/i);
    await client.saveApplyUrl(1, 9, "https://nordlicht-werk.de/jobs/42/apply");
    assert.equal(sentBodies[sentBodies.length - 1].url, "https://nordlicht-werk.de/jobs/42/apply");
  } finally {
    globalThis.fetch = originalFetch;
  }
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
    {
      id: "message",
      label: "Deine Nachricht *",
      help_text: "Erzähl uns bitte etwas von dir.",
      value: "Hallo liebes Nordlicht-Team!",
      status: "answered",
    },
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

test("scanAndFill parses WHATWG autocomplete tokens, enforces salary currency/current/period/notice-unit rules, and excludes profile fields when fill=false", () => {
  const first = makeElement({ autocomplete: "given-name" });
  const last = makeElement({ autocomplete: "family-name" });
  const country = makeElement({ autocomplete: "country-name" });
  const street = makeElement({ autocomplete: "shipping street-address" });
  const email = makeElement({ type: "email", label: "E-Mail" });
  const annualNum = makeElement({ type: "number", label: "Expected annual salary (EUR)" });
  const usdSalary = makeElement({ type: "number", label: "Expected annual salary in USD" });
  const usdNameSalary = makeElement({ name: "expected_salary_USD", id: "expected_salary_USD", type: "number", label: "Expected annual salary" });
  const camelCurrentSalary = makeElement({ name: "currentSalary", id: "currentSalary", type: "number", label: "Annual salary (EUR)" });
  const plnSymSalary = makeElement({ type: "number", label: "Expected annual salary (zł)" });
  const weeklyEurSalary = makeElement({ type: "number", label: "Expected salary (EUR/week)" });
  const inrSalary = makeElement({ type: "number", label: "Expected annual salary in INR" });
  const kesSalary = makeElement({ type: "number", label: "Expected annual salary in KES" });
  const bdtSalary = makeElement({ type: "number", label: "Expected annual salary in BDT" });
  const bhdSalary = makeElement({ type: "number", label: "Expected annual salary in BHD" });
  const currentSalary = makeElement({ id: "salary", name: "salary", type: "number", label: "Current annual salary in EUR" });
  const textareaUsd = makeElement({ tag: "textarea", id: "sal_note", label: "Expected annual salary", helpText: "Please state amount in USD" });
  const textareaCurrent = makeElement({ tag: "textarea", id: "sal_curr", label: "Expected annual salary", placeholder: "Your current salary" });
  const refEmail = makeElement({ type: "email", label: "Reference email" });
  const refEmailName = makeElement({ name: "reference_email", id: "reference_email", type: "email", label: "Email" });
  const emergEmailName = makeElement({ name: "emergencyContactEmail", id: "emergencyContactEmail", type: "email", label: "Email" });
  const newsletterForm = { id: "newsletter", action: "/newsletter", textContent: "Newsletter", querySelectorAll: () => [] };
  const newsletterEmail = makeElement({ type: "email", label: "Email", form: newsletterForm });
  const emergencyPhone = makeElement({ type: "tel", label: "Emergency contact phone" });
  const hourly = makeElement({ type: "text", label: "Stundenlohn" });
  const noticeWeeks = makeElement({ type: "number", label: "Notice period in weeks" });
  const custom = makeElement({ tag: "textarea", label: "Warum passt du ins Team?" });

  const facts = {
    contact: {
      first_name: "Mara",
      last_name: "Beispiel",
      country: "Deutschland",
      street: "Hauptstraße",
      house_number: "12",
      email: "mara@example.test",
      phone: "+49 170 111111",
    },
    preferences: {
      salary_amount: 60000,
      salary_currency: "EUR",
      salary_period: "year",
      notice_period: "3 months",
    },
  };

  const controls = [
    first, last, country, street, email, annualNum, usdSalary, usdNameSalary, camelCurrentSalary,
    plnSymSalary, weeklyEurSalary, inrSalary, kesSalary, bdtSalary, bhdSalary, currentSalary,
    textareaUsd, textareaCurrent, refEmail, refEmailName, emergEmailName, newsletterEmail,
    emergencyPhone, hourly, noticeWeeks, custom,
  ];
  const dryScan = autofill.scanAndFill(makeDoc(controls), facts, [], { fill: false });
  assert.equal(first.value, "");
  assert.equal(email.value, "");
  assert.ok(dryScan.remainingQuestions.some((q) => q.label === "Warum passt du ins Team?"));

  const pregeneratedExpected = [
    { id: "salary", label: "Expected annual salary", value: "60000 EUR", status: "answered" },
    { id: "sal_note", label: "Expected annual salary", value: "60000 EUR", status: "answered" },
    { id: "sal_curr", label: "Expected annual salary", value: "60000 EUR", status: "answered" },
  ];
  const filled = autofill.scanAndFill(makeDoc(controls), facts, pregeneratedExpected, { fill: true });
  assert.equal(first.value, "Mara");
  assert.equal(last.value, "Beispiel");
  assert.equal(country.value, "Deutschland");
  assert.equal(street.value, "Hauptstraße 12");
  assert.equal(annualNum.value, "60000");
  assert.equal(usdSalary.value, "");
  assert.equal(usdNameSalary.value, "");
  assert.equal(camelCurrentSalary.value, "");
  assert.equal(plnSymSalary.value, "");
  assert.equal(weeklyEurSalary.value, "");
  assert.equal(inrSalary.value, "");
  assert.equal(kesSalary.value, "");
  assert.equal(bdtSalary.value, "");
  assert.equal(bhdSalary.value, "");
  assert.equal(currentSalary.value, "");
  assert.equal(textareaUsd.value, "");
  assert.equal(textareaCurrent.value, "");
  assert.equal(refEmail.value, "");
  assert.equal(refEmailName.value, "");
  assert.equal(emergEmailName.value, "");
  assert.equal(newsletterEmail.value, "");
  assert.equal(emergencyPhone.value, "");
  assert.equal(hourly.value, "");
  assert.equal(noticeWeeks.value, "");
  assert.equal(filled.prefilled.length, 0);
  assert.ok(filled.filled.some((item) => item.key === "salary"));

  const preHelpMismatch = makeElement({ id: "wa_live", type: "text", label: "Work authorization", helpText: "Authorized in Canada?" });
  autofill.scanAndFill(
    makeDoc([preHelpMismatch]),
    { contact: {}, preferences: {} },
    [{ id: "wa_live", label: "Work authorization", value: "Yes", status: "answered" }],
    { fill: true }
  );
  assert.equal(preHelpMismatch.value, "");

  const driftInput = makeElement({ id: "sal_live", type: "text", label: "Expected annual salary in EUR" });
  const driftDoc = makeDoc([driftInput]);
  const driftScan = autofill.scanAndFill(driftDoc, { contact: {}, preferences: {} }, [], { fill: false });
  const driftId = driftScan.remainingQuestions[0].id;
  driftInput.labels = [{ textContent: "Current annual salary in USD" }];
  const driftRes = autofill.applyFormAnswers(driftDoc, [
    { id: driftId, label: "Expected annual salary in EUR", status: "answered", value: "60000 EUR" },
  ]);
  assert.equal(driftInput.value, "");
  assert.equal(driftRes.applied.length, 0);
  assert.equal(driftRes.skipped[0].reason, "field_changed");

  const descNode = { textContent: "Authorized to work in Germany?" };
  const radioYes = makeElement({ type: "radio", name: "wa_radio", value: "yes", label: "Yes", ariaDescribedBy: "wa_desc" });
  const radioNo = makeElement({ type: "radio", name: "wa_radio", value: "no", label: "No", ariaDescribedBy: "wa_desc" });
  const radioDoc = makeDoc([radioYes, radioNo], "Apply", { wa_desc: descNode });
  const radioScan = autofill.scanAndFill(radioDoc, { contact: {}, preferences: {} }, [], { fill: false });
  const rgId = radioScan.remainingQuestions[0].id;
  descNode.textContent = "Authorized to work in Canada?";
  const radioDriftRes = autofill.applyFormAnswers(radioDoc, [
    { id: rgId, label: "Authorized to work in Germany?", status: "answered", value: "Yes" },
  ]);
  assert.equal(radioYes.checked, false);
  assert.equal(radioDriftRes.applied.length, 0);
  assert.equal(radioDriftRes.skipped[0].reason, "field_changed");
});

test("consent selects, data-retention/future-vacancy radios, and oversized radio options are handled safely", () => {
  const form = { textContent: "Bewerbung" };
  const consentSelect = makeElement({
    tag: "select",
    id: "choice1",
    name: "choice1",
    label: "Option",
    form,
    options: [
      { value: "", textContent: "Select" },
      { value: "Yes", textContent: "I agree to the privacy policy" },
      { value: "No", textContent: "No" },
    ],
  });
  const futureYes = makeElement({
    type: "radio",
    name: "store_data",
    value: "yes",
    label: "Yes",
    form,
    fieldsetLegend: "May we store your personal data for future vacancies?",
  });
  const futureNo = makeElement({
    type: "radio",
    name: "store_data",
    value: "no",
    label: "No",
    form,
    fieldsetLegend: "May we store your personal data for future vacancies?",
  });
  const longOptA = "A".repeat(250);
  const longRadioA = makeElement({ type: "radio", name: "work_mode", value: "a", label: longOptA, form, fieldsetLegend: "Work mode" });
  const longRadioB = makeElement({ type: "radio", name: "work_mode", value: "b", label: "Hybrid", form, fieldsetLegend: "Work mode" });
  const preCheckedA = makeElement({ type: "radio", name: "relocate", value: "yes", label: "Ja", checked: true, form, fieldsetLegend: "Umzugsbereit?" });
  const preCheckedB = makeElement({ type: "radio", name: "relocate", value: "no", label: "Nein", form, fieldsetLegend: "Umzugsbereit?" });

  const verifySelect = makeElement({
    tag: "select",
    id: "verify_auth",
    name: "verify_auth",
    label: "Do you authorize the company to check your work authorization in Germany?",
    form,
    options: [
      { value: "", textContent: "Select" },
      { value: "Yes", textContent: "Yes" },
      { value: "No", textContent: "No" },
    ],
  });
  const certifySelect = makeElement({
    tag: "select",
    id: "certify_auth",
    name: "certify_auth",
    label: "I hereby certify I am authorized to work in Germany",
    form,
    options: [
      { value: "", textContent: "Select" },
      { value: "Yes", textContent: "Yes" },
      { value: "No", textContent: "No" },
    ],
  });
  const acmeValidateSelect = makeElement({
    tag: "select",
    id: "acme_validate",
    name: "acme_validate",
    label: "Do you authorize Acme to validate your work authorization in Germany?",
    form,
    options: [
      { value: "", textContent: "Select" },
      { value: "Yes", textContent: "Yes" },
      { value: "No", textContent: "No" },
    ],
  });
  const confirmDeclSelect = makeElement({
    tag: "select",
    id: "confirm_decl",
    name: "confirm_decl",
    label: "I confirm I am authorized to work in Germany",
    form,
    options: [
      { value: "", textContent: "Select" },
      { value: "Yes", textContent: "Yes" },
      { value: "No", textContent: "No" },
    ],
  });
  const citizenValueSelect = makeElement({
    tag: "select",
    id: "citizen_opt",
    name: "citizen_opt",
    label: "Authorized to work in Germany?",
    form,
    options: [
      { value: "", textContent: "Select" },
      { value: "yes", textContent: "Yes, I am a German citizen" },
      { value: "no", textContent: "No" },
    ],
  });
  const opt41ConsentSelect = makeElement({
    tag: "select",
    id: "opt41_consent",
    name: "opt41_consent",
    label: "Preference",
    form,
    options: [
      ...Array.from({ length: 40 }, (_, i) => ({ value: `opt_${i}`, textContent: `Option ${i}` })),
      { value: "agree_ret", textContent: "I agree to data retention" },
    ],
  });
  const doc = makeDoc([
    consentSelect, verifySelect, certifySelect, acmeValidateSelect, confirmDeclSelect,
    citizenValueSelect, opt41ConsentSelect, futureYes, futureNo, longRadioA, longRadioB,
    preCheckedA, preCheckedB,
  ]);
  const scan = autofill.scanAndFill(
    doc,
    { contact: {}, preferences: {} },
    [
      { id: "choice1", label: "Option", value: "Yes", status: "answered" },
      { id: "citizen_opt", label: "Authorized to work in Germany?", value: "Yes", status: "answered" },
      { id: "opt41_consent", label: "Preference", value: "I agree to data retention", status: "answered" },
    ],
    { fill: true }
  );

  assert.equal(consentSelect.value, "");
  assert.equal(verifySelect.value, "");
  assert.equal(certifySelect.value, "");
  assert.equal(acmeValidateSelect.value, "");
  assert.equal(confirmDeclSelect.value, "");
  assert.equal(citizenValueSelect.value, "");
  assert.equal(opt41ConsentSelect.value, "");
  assert.equal(scan.prefilled.length, 0);
  assert.equal(scan.remainingQuestions.length, 2);
  assert.ok(scan.remainingQuestions.some((q) => q.label === "Work mode"));
  const workModeQ = scan.remainingQuestions.find((q) => q.label === "Work mode");
  assert.ok(workModeQ.options[0].length <= 160);

  const applied = autofill.applyFormAnswers(doc, [
    { id: consentSelect.dataset.radiusFieldId, label: "Option", status: "answered", value: "Yes" },
    { id: verifySelect.dataset.radiusFieldId, label: "Do you authorize the company to check your work authorization in Germany?", status: "answered", value: "Yes" },
    { id: certifySelect.dataset.radiusFieldId, label: "I hereby certify I am authorized to work in Germany", status: "answered", value: "Yes" },
    { id: acmeValidateSelect.dataset.radiusFieldId, label: "Do you authorize Acme to validate your work authorization in Germany?", status: "answered", value: "Yes" },
    { id: confirmDeclSelect.dataset.radiusFieldId, label: "I confirm I am authorized to work in Germany", status: "answered", value: "Yes" },
    { id: citizenValueSelect.dataset.radiusFieldId, label: "Authorized to work in Germany?", status: "answered", value: "Yes" },
    { id: opt41ConsentSelect.dataset.radiusFieldId, label: "Preference", status: "answered", value: "I agree to data retention" },
    { id: futureYes.dataset.radiusRadioGroup, label: "Choice", status: "answered", value: "Yes" },
    { id: preCheckedA.dataset.radiusRadioGroup, label: "Umzugsbereit?", status: "answered", value: "Nein" },
    { id: workModeQ.id, label: "Work mode", status: "answered", value: "Hybrid" },
  ]);

  assert.equal(consentSelect.value, "");
  assert.equal(verifySelect.value, "");
  assert.equal(certifySelect.value, "");
  assert.equal(acmeValidateSelect.value, "");
  assert.equal(confirmDeclSelect.value, "");
  assert.equal(citizenValueSelect.value, "");
  assert.equal(opt41ConsentSelect.value, "");
  assert.equal(futureYes.checked, false);
  assert.equal(preCheckedA.checked, true);
  assert.equal(longRadioB.checked, true);
  assert.equal(applied.applied.length, 1);
  assert.equal(applied.needsUser.length, 7);
  assert.equal(applied.skipped.length, 2);
  assert.ok(applied.skipped.some((s) => s.reason === "preserved"));
  assert.ok(applied.skipped.some((s) => s.reason === "no_matching_option"));
});

test("attachPdfs blocks Bewerbungsfoto/profile_photo multiple inputs without accept and routes CV and cover letter safely", () => {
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
    const appForm = { textContent: "Bewerbung absenden Lebenslauf" };
    const photoMulti = makeElement({
      id: "bewerbungsfoto_upload",
      name: "bewerbungsfoto_upload",
      type: "file",
      multiple: true,
      form: appForm,
      fieldsetLegend: "CV and attachments",
    });
    const newsletterForm = { className: "newsletter-form", textContent: "Newsletter abonnieren", querySelectorAll: () => [] };
    const newsletterAttach = makeElement({
      name: "attachments",
      type: "file",
      multiple: true,
      form: newsletterForm,
    });
    const feedbackForm = { id: "feedback", action: "/feedback", textContent: "Send feedback", querySelectorAll: () => [] };
    const feedbackAttach = makeElement({
      name: "attachments",
      type: "file",
      multiple: true,
      form: feedbackForm,
    });
    const unrelatedForm = { id: "misc", action: "/misc", textContent: "Upload document", querySelectorAll: () => [] };
    const unrelatedAttach = makeElement({
      name: "attachments",
      type: "file",
      multiple: true,
      form: unrelatedForm,
    });
    const photoAccept = makeElement({ id: "avatar", type: "file", label: "Profilfoto", accept: "image/*" });
    const genericInput = makeElement({ id: "other", type: "file", label: "Datei auswählen" });
    const photoDoc = makeDoc([photoMulti, newsletterAttach, feedbackAttach, unrelatedAttach, photoAccept, genericInput]);
    assert.equal(autofill.classifyFileInput(photoMulti, photoDoc), "incompatible");
    assert.equal(autofill.classifyFileInput(newsletterAttach, photoDoc), "incompatible");
    assert.equal(autofill.classifyFileInput(feedbackAttach, photoDoc), "incompatible");
    assert.equal(autofill.classifyFileInput(unrelatedAttach, photoDoc), "unclassified");
    const photoScan = autofill.scanAndFill(photoDoc, { contact: {}, preferences: {} }, [], { fill: false });
    assert.equal(photoScan.hasCoverLetterUpload, false);
    assert.equal(photoScan.fileSlotCount, 0);

    const refused = autofill.attachPdfs(photoDoc, [
      { key: "cv", filename: "Lebenslauf_Nordlicht_Mara.pdf", base64: pdfB64 },
      { key: "cover_letter", filename: "Anschreiben_Nordlicht_Mara.pdf", base64: pdfB64 },
    ]);
    assert.equal(refused.attached.length, 0);
    assert.equal(refused.skipped.length, 2);
    assert.equal(photoMulti.files.length, 0);
    assert.equal(newsletterAttach.files.length, 0);
    assert.equal(feedbackAttach.files.length, 0);
    assert.equal(unrelatedAttach.files.length, 0);

    const cvMultiNoLabel = makeElement({ name: "cv_upload", type: "file", multiple: true, form: appForm });
    assert.equal(autofill.classifyFileInput(cvMultiNoLabel, makeDoc([cvMultiNoLabel])), "cv");
    assert.equal(autofill.scanAndFill(makeDoc([cvMultiNoLabel]), { contact: {}, preferences: {} }, [], { fill: false }).hasCoverLetterUpload, false);

    const cvInput = makeElement({ id: "cv_upload", type: "file", label: "Lebenslauf hochladen", accept: ".pdf", multiple: true });
    assert.equal(autofill.scanAndFill(makeDoc([cvInput]), { contact: {}, preferences: {} }, [], { fill: false }).hasCoverLetterUpload, false);

    const letterInput = makeElement({ id: "letter_upload", type: "file", label: "Anschreiben (optional)", accept: "application/pdf" });
    const fullDoc = makeDoc([photoMulti, cvInput, letterInput]);
    assert.equal(autofill.scanAndFill(fullDoc, { contact: {}, preferences: {} }, [], { fill: false }).hasCoverLetterUpload, true);
    const res = autofill.attachPdfs(fullDoc, [
      { key: "cv", filename: "Lebenslauf_Nordlicht_Mara.pdf", base64: pdfB64 },
      { key: "cover_letter", filename: "Anschreiben_Nordlicht_Mara.pdf", base64: pdfB64 },
    ]);
    assert.equal(res.attached.length, 2);
    assert.equal(res.skipped.length, 0);
    assert.equal(photoMulti.files.length, 0);
    assert.equal(cvInput.files[0].name, "Lebenslauf_Nordlicht_Mara.pdf");
    assert.equal(letterInput.files[0].name, "Anschreiben_Nordlicht_Mara.pdf");
  } finally {
    globalThis.DataTransfer = originalDataTransfer;
    globalThis.File = originalFile;
  }
});

test("popup.js cancels stale in-flight answer application and PDF upload when user switches jobs", async () => {
  function makeDomEl(tag = "div") {
    const listeners = {};
    return {
      tagName: tag.toUpperCase(),
      hidden: false,
      disabled: false,
      value: "",
      textContent: "",
      className: "",
      checked: false,
      selected: false,
      children: [],
      appendChild(child) {
        this.children.push(child);
        if (tag === "select" && child.selected) this.value = child.value;
        return child;
      },
      addEventListener(type, fn) {
        (listeners[type] ||= []).push(fn);
      },
      trigger(type) {
        for (const fn of listeners[type] || []) fn();
      },
    };
  }

  const ids = [
    "toggle-connect", "connect-card", "radius-url", "profile-picker-wrap", "profile-select",
    "connect-btn", "disconnect-btn", "status-banner", "error-banner", "workspace", "job-select",
    "job-meta", "job-title", "job-company", "url-actions", "open-employer-btn", "link-url-btn",
    "extra-attachments-wrap", "extra-attachments-list", "fill-btn", "answer-hint", "answer-btn",
    "applied-btn", "open-radius-btn", "report-card", "report-title", "report-list",
  ];
  const elements = Object.fromEntries(ids.map((id) => [id, makeDomEl(id.endsWith("select") ? "select" : "div")]));

  let releaseJob1Answer;
  const job1AnswerPromise = new Promise((resolve) => {
    releaseJob1Answer = resolve;
  });
  let releaseJob1Pdf;
  const job1PdfPromise = new Promise((resolve) => {
    releaseJob1Pdf = resolve;
  });

  const job1Context = {
    profile_id: 1,
    profile_name: "Mara",
    ai_connected: true,
    profile_facts: { contact: { first_name: "Mara" }, preferences: {} },
    matched_job_id: 1,
    selected_job: {
      job_id: 1,
      title: "Job One",
      company_name: "Nordlicht",
      stage: "open",
      apply_url: "https://nordlicht-werk.de/jobs/1",
      documents: [{ key: "cv", filename: "CV_1.pdf", default_attach: true, download_path: "/api/v1/profiles/1/apply-documents/cv?job_id=1" }],
      pregenerated_answers: [],
    },
    recent_jobs: [
      { job_id: 1, title: "Job One", company_name: "Nordlicht", stage: "open" },
      { job_id: 2, title: "Job Two", company_name: "Kuestenwerk", stage: "open" },
    ],
  };
  const job2Context = {
    ...job1Context,
    matched_job_id: 2,
    selected_job: {
      job_id: 2,
      title: "Job Two",
      company_name: "Kuestenwerk",
      stage: "open",
      apply_url: "https://nordlicht-werk.de/jobs/2",
      documents: [{ key: "cv", filename: "CV_2.pdf", default_attach: true, download_path: "/api/v1/profiles/1/apply-documents/cv?job_id=2" }],
      pregenerated_answers: [],
    },
  };

  let injectCount = 0;
  let holdSecondInject = false;
  let releaseSecondInject = null;
  const tabMutations = [];
  const revokedOrigins = [];
  const fakeChrome = {
    storage: {
      local: {
        get: async () => ({ radiusOrigin: "https://radius.example.com", radiusProfileId: 1 }),
        set: async () => {},
        remove: async () => {},
      },
    },
    tabs: {
      query: async () => [{ id: 10, url: "https://nordlicht-werk.de/jobs/1" }],
      create: async () => {},
    },
    permissions: {
      request: async () => true,
      remove: async (req) => {
        revokedOrigins.push(...(req.origins || []));
      },
    },
    scripting: {
      executeScript: async ({ files, func, args }) => {
        if (files) {
          injectCount++;
          if (holdSecondInject && injectCount === 2) {
            await new Promise((resolve) => {
              releaseSecondInject = resolve;
            });
          }
          return [];
        }
        const src = String(func);
        if (src.includes("scanAndFill")) {
          return [{
            result: {
              filled: [],
              prefilled: [],
              skipped: [],
              remainingQuestions: [{ id: "q_1", label: "Why us?" }],
              fileSlotCount: 1,
              hasCoverLetterUpload: false,
              tone: "en",
            },
          }];
        }
        if (src.includes("applyFormAnswers")) {
          tabMutations.push({ kind: "apply", args });
          return [{ result: { applied: [{ id: "q_1", label: "Why us?" }], needsUser: [], skipped: [] } }];
        }
        if (src.includes("attachPdfs")) {
          tabMutations.push({ kind: "attach", args });
          return [{ result: { attached: [{ key: "cv", filename: "CV_1.pdf" }], skipped: [] } }];
        }
        return [{ result: null }];
      },
    },
  };

  let failNewOriginContext = false;
  const sandbox = {
    URL,
    structuredClone,
    chrome: fakeChrome,
    document: {
      getElementById: (id) => elements[id],
      createElement: (tag) => makeDomEl(tag),
    },
    radiusClient: {
      normalizeRadiusOrigin: radiusClient.normalizeRadiusOrigin,
      sanitizeTabUrl: radiusClient.sanitizeTabUrl,
      createClient: (origin) => ({
        listProfiles: async () => {
          if (origin === "https://broken-context.example.com") {
            return { items: [{ id: 9, name: "Other Profile" }] };
          }
          throw new Error("Server unreachable");
        },
        getContext: async (_pid, { jobId }) => {
          if (origin === "https://broken-context.example.com" && failNewOriginContext) {
            throw new Error("Unauthorized");
          }
          return jobId === 2 ? job2Context : job1Context;
        },
        draftFormAnswers: async (_pid, jobId) => {
          if (jobId === 1) return job1AnswerPromise;
          return { answers: [{ id: "q_1", label: "Why us?", status: "answered", value: "Job 2 answer" }] };
        },
        fetchPdfBase64: async () => job1PdfPromise,
      }),
    },
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(POPUP_SRC, sandbox);

  await new Promise((r) => setTimeout(r, 15));
  assert.equal(elements["job-title"].textContent, "Job One");

  holdSecondInject = true;
  elements["answer-btn"].trigger("click");
  await new Promise((r) => setTimeout(r, 10));
  releaseJob1Answer({ answers: [{ id: "q_1", label: "Why us?", status: "answered", value: "STALE JOB 1 ANSWER" }] });
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(typeof releaseSecondInject, "function");

  elements["job-select"].value = "2";
  elements["job-select"].trigger("change");
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(elements["job-title"].textContent, "Job Two");

  releaseSecondInject();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(tabMutations.length, 0);

  holdSecondInject = false;
  elements["job-select"].value = "1";
  elements["job-select"].trigger("change");
  await new Promise((r) => setTimeout(r, 15));
  elements["fill-btn"].trigger("click");
  await new Promise((r) => setTimeout(r, 10));
  elements["job-select"].value = "2";
  elements["job-select"].trigger("change");
  await new Promise((r) => setTimeout(r, 15));
  releaseJob1Pdf(Buffer.from("%PDF-1.4 job1").toString("base64"));
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(tabMutations.filter((m) => m.kind === "attach").length, 0);

  failNewOriginContext = true;
  elements["radius-url"].value = "https://broken-context.example.com";
  elements["connect-btn"].trigger("click");
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(elements["workspace"].hidden, true);
  assert.ok(revokedOrigins.includes("https://broken-context.example.com/*"));
  const mutationsBeforeFill = tabMutations.length;
  elements["fill-btn"].trigger("click");
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(tabMutations.length, mutationsBeforeFill);

  elements["radius-url"].value = "https://other-radius.example.com";
  elements["connect-btn"].trigger("click");
  await new Promise((r) => setTimeout(r, 15));
  assert.ok(revokedOrigins.includes("https://other-radius.example.com/*"));

  elements["disconnect-btn"].trigger("click");
  await new Promise((r) => setTimeout(r, 15));
  assert.ok(revokedOrigins.includes("https://radius.example.com/*"));
});
