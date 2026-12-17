import { useEffect, useRef, useState } from "react";

/**
 * One copy button's worth of state, shared by every control that puts text on
 * the clipboard (ADR-149 pulled it out of the code-block control in
 * `markdown.tsx`, where it was written in the first place).
 *
 * The label is the claim, and it is only allowed to say `copied` after the
 * clipboard said yes. A "copied" that did not copy is the kind of lie this
 * codebase has already been caught telling once, so a clipboard that refused
 * is reported — `not copied` — rather than swallowed, and the control stays
 * where it was to be tried again or used by hand. The word resets two seconds
 * later.
 *
 * One reset timer, owned by whoever calls this. Left unowned, a second click
 * inside the two seconds kept the first click's timer, so the word from the
 * second click disappeared on the first click's schedule; and a control that
 * scrolled away mid-count left a timer pointed at a component that was
 * already gone, whose state update is what a React warning about unmounted
 * components is made of.
 */
export function useCopy(): { copied: string; copy: (text: string) => Promise<void> } {
  const [copied, setCopied] = useState("");
  const reset = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(reset.current), []);

  async function copy(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopied("copied");
    } catch {
      // A clipboard the shell refused is reported, not swallowed.
      setCopied("not copied");
    }
    window.clearTimeout(reset.current);
    reset.current = window.setTimeout(() => setCopied(""), 2_000);
  }

  return { copied, copy };
}
