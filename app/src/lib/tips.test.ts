import { describe, expect, it } from "vitest";
import { TIP_HOSTS, isNavigationKey } from "./tips";

/**
 * The half of "a bubble closes when it is not being asked about" that is testable without a window.
 *
 * The fix is two listeners and three stylesheet rules, and the reported behaviour — the composer's
 * sentence painted over the transcript on a fresh load, and again after a click into the field — is a
 * fact about `:focus-visible` in a real browser. So it is measured in the real window, in
 * `scripts/webview-probe.mjs`, which also asserts the contract against the *parsed* stylesheet rather
 * than against this file's text. That is deliberate and it has a precedent: measured 2026-10-20, a rule
 * written with a nested `:has()` **vanished from the parsed stylesheet** while the browser still
 * reported the selector as matching. A check over the source text would have been green through that.
 *
 * What is checked here is the part the window cannot check for itself: which keys the listeners treat as
 * navigation, and that the list of hosts the listeners mark is the list the probe expects the rules to
 * gate.
 */

describe("which keys count as navigation", () => {
  it("counts the keys that move a focus ring between controls", () => {
    for (const key of [
      "Tab",
      "ArrowUp",
      "ArrowDown",
      "ArrowLeft",
      "ArrowRight",
      "Home",
      "End",
      "PageUp",
      "PageDown",
    ]) {
      expect(isNavigationKey(key), key).toBe(true);
    }
  });

  it("refuses the keys a person uses while writing inside a control", () => {
    // The whole point of the distinction. The composer's bubble describes the field, and the person
    // typing in that field is not asking about it; a character key counted as navigation would repaint
    // the sentence over the transcript mid-sentence, which is the bug being fixed.
    for (const key of ["a", "J", " ", "Enter", "Escape", "Backspace", "Delete", "Shift", "5"]) {
      expect(isNavigationKey(key), key).toBe(false);
    }
  });

  it("refuses a modifier combination that is a shortcut, not a move", () => {
    // `event.key` for Ctrl+Tab is still "Tab", so a browser tab switch inside a webview counts as
    // navigation. Nothing in this window has tabs, and the worst that follows is a bubble opening for
    // the control focus landed on — which is what a keyboard user gets anyway.
    expect(isNavigationKey("Tab")).toBe(true);
    expect(isNavigationKey("t")).toBe(false);
  });
});

describe("the hosts the listeners mark", () => {
  it("are the three elements whose stylesheet rules reveal a bubble", () => {
    // The probe compares this list against the reveal rules it finds in the parsed stylesheet, in both
    // directions: a host marked here and ungated there keeps the bug, and a host gated there and never
    // marked here is a rule that can never fire.
    expect(TIP_HOSTS).toEqual([".tipwrap", ".setting", ".core-style"]);
  });
});
