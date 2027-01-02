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
  value = "",
  required = false,
  maxLength = -1,
  disabled = false,
  multiple = false,
  options = [],
}) {
  const events = [];
  const el = {
    tagName: tag.toUpperCase(),
    type,
    id,
    name,
    placeholder,
    value,
    required,
    maxLength,
    disabled,
    readOnly: false,
    multiple,
    checked: false,
    files: [],
    dataset: {},
    labels: label ? [{ textContent: label }] : [],
    options: options.map((opt) =>
      typeof opt === "string" ? { value: opt, textContent: opt, disabled: false } : { disabled: false, ...opt }
    ),
    previousElementSibling: helpText ? { matches: () => true, textContent: helpText } : null,
    parentElement: {},
    getClientRects: () => [{ width: 100, height: 24 }],
    closest: () => null,
    getAttribute: (attr) => (attr === "autocomplete" ? autocomplete : ""),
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

test("radiusClient normalizes remote HTTPS and localhost HTTP origins and rejects insecure remote HTTP", () => {
  assert.equal(radiusClient.normalizeRadiusOrigin("radius.example.com/settings"), "https://radius.example.com");
  assert.equal(radiusClient.normalizeRadiusOrigin("http://localhost:8000/"), "http://localhost:8000");
  assert.throws(() => radiusClient.normalizeRadiusOrigin("http://radius.example.com"), /https/i);
  assert.throws(() => radiusClient.normalizeRadiusOrigin(""), /Enter your Radius/i);
});

test("scanAndFill maps split German fields, bare Name with Vorname, pregenerated answers, and extracts custom questions", () => {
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
  const sourceSelect = makeElement({
    tag: "select",
    id: "referral",
    name: "referral",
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
  assert.equal(result.remainingQuestions[0].id, "referral");
  assert.deepEqual(result.remainingQuestions[0].options, ["Arbeitsagentur", "Website"]);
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
  intro.dataset.radiusFieldId = "message";
  select.dataset.radiusFieldId = "referral";
  consent.dataset.radiusFieldId = "consent";

  const doc = makeDoc([intro, select, consent]);
  const res = autofill.applyFormAnswers(doc, [
    { id: "message", label: "Deine Nachricht", status: "answered", value: "Hallo Team!" },
    { id: "referral", label: "Quelle", status: "answered", value: "Arbeitsagentur" },
    { id: "salary", label: "Gehalt", status: "needs_user", value: "", reason: "Not saved in profile." },
    { id: "consent", label: "Datenschutz einwilligen", status: "answered", value: "Ja" },
  ]);

  assert.equal(intro.value, "Hallo Team!");
  assert.equal(select.value, "ba");
  assert.equal(consent.value, "");
  assert.equal(res.applied.length, 2);
  assert.equal(res.needsUser.length, 2);
});

test("attachPdfs routes CV and cover letter to matching file slots", () => {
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
    const cvInput = makeElement({ id: "cv_upload", type: "file", label: "Lebenslauf hochladen" });
    const letterInput = makeElement({ id: "letter_upload", type: "file", label: "Anschreiben (optional)" });
    const doc = makeDoc([cvInput, letterInput]);
    const pdfB64 = Buffer.from("%PDF-1.4 sample").toString("base64");
    const res = autofill.attachPdfs(doc, [
      { key: "cv", filename: "Lebenslauf_Nordlicht_Mara.pdf", base64: pdfB64 },
      { key: "cover_letter", filename: "Anschreiben_Nordlicht_Mara.pdf", base64: pdfB64 },
    ]);
    assert.equal(res.attached.length, 2);
    assert.equal(res.skipped.length, 0);
    assert.equal(cvInput.files[0].name, "Lebenslauf_Nordlicht_Mara.pdf");
    assert.equal(letterInput.files[0].name, "Anschreiben_Nordlicht_Mara.pdf");
  } finally {
    globalThis.DataTransfer = originalDataTransfer;
    globalThis.File = originalFile;
  }
});
