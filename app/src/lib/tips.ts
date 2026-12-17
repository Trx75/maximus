/**
 * A bubble answers a question, and neither a click nor a caret is one.
 *
 * Every bubble in this window is revealed by CSS — the pointer over the control, or the control
 * holding the focus ring — because the sentence has to be in the markup for a test and a screen
 * reader to find it at all (see `components/InfoTip.tsx`). That mechanism has two holes, and a
 * person falls into the first one before they have touched anything:
 *
 * - **A text field matches `:focus-visible` however it gained focus**, including focus the
 *   application gave itself. Measured in the real window on 2026-10-21: on a fresh load the
 *   composer's own bubble was painted over the transcript, because `Composer.tsx` focuses the field
 *   when the socket comes up and Chromium answers `:focus-visible` with *true* for a text field that
 *   has never seen a keyboard. The same rule then held that bubble open after a click into the field
 *   — `:focus-visible` stays true while the field has focus, so it stayed open while typing, and
 *   stayed open after the pointer left. That is the report this file exists for.
 * - **A click leaves the control hovered.** `:hover` is still true with the pointer resting on a
 *   button, so the bubble the person just pressed stays painted over whatever the press opened.
 *
 * So the two reveal halves get two conditions, and both are facts CSS cannot see:
 *
 * 1. The focus half applies only while the last input was **navigation** — a Tab or an arrow, not a
 *    character. `data-nav` on `<html>` carries that, and typing into a field leaves it on `pointer`.
 * 2. A control that was just **pressed** reveals nothing until the pointer leaves it and comes back,
 *    which is the moment the question could honestly be asked again. `data-tip-off` on the control's
 *    own bubble host carries that.
 *
 * A keyboard user loses neither half: tabbing to a control still paints its bubble, and the text is
 * in the accessibility tree the whole time either way, because the bubble is hidden by opacity and
 * never by `visibility`.
 */

/**
 * The elements whose stylesheet rules reveal a bubble: the wrapper, a settings row, the core picker.
 *
 * Exported because the other half of this fix lives in `styles/theme.css`, which reads the mark this
 * file writes. The two lists have to agree — a host marked here and not gated there keeps the bug, and
 * a host gated there and never marked here is a rule that can never fire — so `lib/tips.test.ts`
 * compares them.
 */
export const TIP_HOSTS = [".tipwrap", ".setting", ".core-style"];

const HOSTS = TIP_HOSTS.join(", ");

/** The mark the stylesheet reads. Its presence is the whole state, so the value is empty. */
const OFF = "data-tip-off";

/**
 * The keys that mean "this person is moving between controls".
 *
 * Deliberately not every key. A character typed into the composer is a keydown, and treating it as
 * navigation would repaint the field's own bubble over the transcript the moment the person starts
 * writing the thing the bubble describes.
 */
const NAVIGATION_KEYS = new Set([
  "Tab",
  "ArrowUp",
  "ArrowDown",
  "ArrowLeft",
  "ArrowRight",
  "Home",
  "End",
  "PageUp",
  "PageDown",
]);

export function isNavigationKey(key: string): boolean {
  return NAVIGATION_KEYS.has(key);
}

/**
 * Turn off the bubbles this press landed inside, until the pointer comes back.
 *
 * Every host up the tree, not just the innermost one: a settings row carries a sentence about the
 * setting and the `save` button inside it carries one about the button, and one press is one answer
 * to "what did I just do" — leaving the row's bubble painted beside the panel the press opened is
 * the same defect the row rules below already refuse for the pointer.
 */
function pressBubblesUnder(target: EventTarget | null): void {
  let host = target instanceof Element ? target.closest(HOSTS) : null;
  while (host !== null) {
    // `marked`, not `host`: the loop reassigns `host`, and a listener that closes over the variable
    // rather than the element reads `null` by the time the pointer comes back. Measured in the real
    // window on 2026-10-21 with the closure version: the mark was set correctly on every press and
    // lifted by nothing, so a bubble dismissed once stayed dismissed for the rest of the session.
    const marked = host;
    if (!marked.hasAttribute(OFF)) {
      marked.setAttribute(OFF, "");
      // Not `pointerleave`: the mark has to survive the pointer *leaving*, because that is the state
      // a person sits in while typing in a field they clicked. It is lifted when the pointer comes
      // back in, which is a fresh question.
      marked.addEventListener("pointerenter", () => marked.removeAttribute(OFF), { once: true });
    }
    host = host.parentElement?.closest(HOSTS) ?? null;
  }
}

/**
 * Install the two listeners. Returns the teardown, for a caller that mounts this in a lifecycle.
 *
 * Document-level and capturing, because the controls are React-owned and re-rendered: a listener per
 * control would have to be attached by every call site, which is the same "don't forget any" problem
 * the bubble itself was solved by refusing to hand out.
 */
export function installBubbleDismissal(): () => void {
  const onPress = (event: PointerEvent) => {
    document.documentElement.dataset.nav = "pointer";
    pressBubblesUnder(event.target);
  };
  const onKey = (event: KeyboardEvent) => {
    if (isNavigationKey(event.key)) document.documentElement.dataset.nav = "key";
  };
  document.addEventListener("pointerdown", onPress, true);
  document.addEventListener("keydown", onKey, true);
  return () => {
    document.removeEventListener("pointerdown", onPress, true);
    document.removeEventListener("keydown", onKey, true);
  };
}
