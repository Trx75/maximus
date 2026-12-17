// Run the shipped consent clicker against a hand-built DOM and print what it clicked.
//
//     node clicker-dom.mjs <path to consent.js> <path to cases.json>
//
// `backend/tests/test_browser.py` owns the cases; this file owns only the pretend browser. The
// clicker is a real script that runs inside a real page, and the only way to test what it decides
// without opening a window is to give it a page. So this builds the smallest page that exercises
// every predicate the clicker has — label, cost words, consent-shaped ancestor, geometry, and the
// navigation rule — and reports the click it made and the lines it logged.
//
// A case is one page: a chain of boxes (`boxes`, outermost first) and the controls inside them. A
// box is a string, or `{"text": …, "style": …}` when the page's stylesheet does something to it —
// the clicker asks whether an ancestor has been taken out of the layout, and a harness that could
// only ever report `display: block` could not ask that question. A control sits in the innermost box
// unless it names another one with `"in": <index from the outermost>`, which is how a page holds a
// visible banner and a hidden modal at the same time — or it sits *inside an earlier control* with
// `"under": <index into the controls list>`, which is how an anchor wraps a role=button label
// (ADR-179 audit: the click activates the anchor even though only the span carries the accept).
// `under` names an earlier control, because `querySelectorAll` answers in list order and a real
// document yields the wrapper before the wrapped.
//
// `innerText` is what a real one is — the element's own text plus its descendants, never its
// ancestors' — because the clicker reads an ancestor's text to decide whether the control lives
// inside a consent notice, and reads the control's own text to decide what it says.
//
// A click also re-runs the clicker's own `MutationObserver` callback, because that is what a real
// click does to a real DOM. Without it this harness can only ever see one click per page, which is
// how a page that clicked four labels every 1.24 seconds stayed invisible offline. The re-entry
// count is reported so a test can tell "the clicker stopped clicking" from "the harness stopped
// asking".

import { readFileSync } from "node:fs";
import vm from "node:vm";

const [scriptPath, casesPath] = process.argv.slice(2);
const source = readFileSync(scriptPath, "utf8");
const cases = JSON.parse(readFileSync(casesPath, "utf8"));

function matches(el, selector) {
  const tag = el.tag.toLowerCase();
  if (selector === "button") return tag === "button";
  if (selector === "a") return tag === "a";
  if (selector === "[role=button]") return el.attrs.role === "button";
  const input = /^input\[type=(submit|button)\]$/.exec(selector);
  if (input) return tag === "input" && (el.attrs.type || "").toLowerCase() === input[1];
  throw new Error(`the harness does not know the selector ${selector}`);
}

function build(spec) {
  const boxes = (spec.boxes || []).map((box) => {
    const shape = typeof box === "string" ? { text: box } : box;
    return {
      tag: "div",
      attrs: {},
      text: shape.text || "",
      style: shape.style || {},
      children: [],
      parent: null,
    };
  });
  const controls = (spec.controls || []).map((c) => ({
    tag: c.tag,
    attrs: c.attrs || {},
    text: c.text || "",
    box: c.box === undefined ? [120, 24] : c.box,
    style: c.style || {},
    in: c.in,
    under: c.under,
    children: [],
    parent: null,
  }));
  for (let i = 0; i < boxes.length; i += 1) {
    boxes[i].parent = i + 1 < boxes.length ? boxes[i + 1] : null;
    if (i + 1 < boxes.length) boxes[i].children.push(boxes[i + 1]);
  }
  const innermost = boxes.length ? boxes[boxes.length - 1] : null;
  const root = innermost || { tag: "html", attrs: {}, text: "", style: {}, children: [], parent: null };
  for (const control of controls) {
    if (control.under !== undefined) {
      // An earlier control wraps this one — an anchor around a role=button label, and the
      // walk must be able to reach the anchor's href/target from the label.
      const wrapper = controls[control.under];
      if (!wrapper || control.under >= controls.indexOf(control)) {
        throw new Error(
          `case "${spec.name}": a control nests under control ${control.under}, which is not an earlier one`
        );
      }
      control.parent = wrapper;
      wrapper.children.push(control);
      continue;
    }
    const host = control.in === undefined ? innermost || root : boxes[control.in];
    if (!host) {
      throw new Error(`case "${spec.name}": a control names box ${control.in}, which the case lacks`);
    }
    control.parent = host;
    host.children.push(control);
  }
  return { root, controls };
}

const MAX_REENTRIES = 25;

function runOne(spec) {
  const { root, controls } = build(spec);
  const clicked = [];
  const logged = [];
  const api = new Map();
  const styleOf = new Map();
  const observers = [];
  let reentries = 0;

  const wrap = (el) => {
    if (api.has(el)) return api.get(el);
    const view = {
      get innerText() {
        return [el.text, ...el.children.map((c) => wrap(c).innerText)].filter(Boolean).join(" ").replace(/\s+/g, " ").trim();
      },
      get textContent() {
        return el.text;
      },
      get value() {
        return el.attrs.value || "";
      },
      get parentElement() {
        return el.parent ? wrap(el.parent) : null;
      },
      getAttribute: (name) => (name in el.attrs ? String(el.attrs[name]) : null),
      getBoundingClientRect: () => ({ width: el.box[0], height: el.box[1] }),
      click: () => {
        clicked.push((el.text || el.attrs["aria-label"] || "").trim());
        if (reentries < MAX_REENTRIES) {
          reentries += 1;
          for (const observer of observers) observer.callback();
        }
      },
    };
    api.set(el, view);
    styleOf.set(view, el.style);
    return view;
  };

  const root2 = wrap(root);
  root2.querySelectorAll = (list) => {
    const selectors = String(list).split(",").map((s) => s.trim());
    return controls.filter((c) => selectors.some((s) => matches(c, s))).map(wrap);
  };

  const document = {
    readyState: "complete",
    addEventListener: () => {},
    documentElement: root2,
  };
  const sandbox = {
    document,
    console: { info: (...a) => logged.push(a.join(" ")) },
    getComputedStyle: (view) => ({ display: "block", visibility: "visible", opacity: "1", ...(styleOf.get(view) || {}) }),
    MutationObserver: class {
      constructor(callback) {
        this.callback = callback;
      }
      observe() {
        observers.push(this);
      }
    },
    setTimeout: () => 0,
  };
  vm.runInNewContext(source, sandbox, { timeout: 5000 });
  return { clicked, logged, reentries, capped: reentries >= MAX_REENTRIES };
}

process.stdout.write(JSON.stringify(cases.map((spec) => ({ name: spec.name, ...runOne(spec) }))));
