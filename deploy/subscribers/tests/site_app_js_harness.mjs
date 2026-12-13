// Test harness for ../site/app.js -- NOT shipped to the site bucket (only site/ is).
//
// Loads the real, unmodified app.js against a minimal DOM + fetch stub, submits the
// form once, and prints the resulting status message as JSON. Driven by
// tests/test_site_app_js.py, which asserts the paused/success/error branches
// (docs/adr/0019 D3). Usage:
//
//   node site_app_js_harness.mjs <httpStatus|network-error>
//
// Deliberately tiny: it stubs exactly the handful of DOM APIs app.js touches, so a
// future app.js that reaches for something else fails loudly here rather than
// silently passing a grep-style assertion.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const arg = process.argv[2];
const appJsPath = join(dirname(fileURLToPath(import.meta.url)), "..", "site", "app.js");
const source = readFileSync(appJsPath, "utf8");

const statusEl = { textContent: "", state: "", setAttribute(name, value) { if (name === "data-state") this.state = value; } };
const submitButton = { type: "submit", disabled: false };
let formResetCalls = 0;
let submitHandler = null;

const field = (value) => ({ value });
const form = {
  email: field("reader@example.com"),
  firstName: field("Ada"),
  lastName: field("Lovelace"),
  website: field(""),
  addEventListener(type, handler) { if (type === "submit") submitHandler = handler; },
  querySelector() { return submitButton; },
  reset() { formResetCalls += 1; },
};

let fetchCalls = 0;
globalThis.document = {
  getElementById(id) {
    if (id === "subscribe-form") return form;
    if (id === "form-status") return statusEl;
    return null;
  },
};
globalThis.window = { BRIEF_SUBSCRIBERS_API_BASE_URL: "https://api.example.test" };
globalThis.fetch = () => {
  fetchCalls += 1;
  if (arg === "network-error") return Promise.reject(new Error("offline"));
  const status = Number(arg);
  return Promise.resolve({ status, ok: status >= 200 && status < 300 });
};

// app.js is an IIFE that runs on load.
new Function(source)();

if (!submitHandler) {
  console.log(JSON.stringify({ error: "app.js registered no submit handler" }));
  process.exit(1);
}

submitHandler({ preventDefault() {} });

// Let the fetch promise chain (.then/.catch/.finally) settle.
await new Promise((resolve) => setTimeout(resolve, 0));
await new Promise((resolve) => setTimeout(resolve, 0));

console.log(
  JSON.stringify({
    text: statusEl.textContent,
    state: statusEl.state,
    fetchCalls,
    formResetCalls,
    submitDisabled: submitButton.disabled,
  })
);
