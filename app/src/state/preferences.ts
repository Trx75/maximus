import { isCoreStyle, type CoreStyle } from "../core/scene";

/**
 * Preferences that belong to *this window* rather than to the process.
 *
 * Everything else the app can change goes through the backend's settings surface, and that is
 * right for anything the sidecar acts on: a token budget, a schedule, a permission. The core's
 * look is not one of those — the sidecar has no idea what the canvas looks like, and routing a
 * cosmetic choice through a settings patch would make it fail in the one way that matters: a
 * picker that reverts when the round trip is refused is worse than no picker (the same rule the
 * voice language chip follows, which is a backend setting because the language *is* the
 * backend's). Two windows on one machine are allowed to look different.
 *
 * So it is stored here, in the WebView's own storage, and every access is wrapped: `localStorage`
 * is not a guarantee. It is absent in a private window, it throws when site data is blocked, and
 * it is undefined altogether under `vitest`, which has no DOM. A preference that cannot be read
 * falls back to the shipped default, and one that cannot be written still takes effect for as
 * long as the window is open — it just does not survive a restart, which is the honest outcome
 * and not a failure to hide.
 */

export const CORE_STYLE_KEY = "maximus.core.style";

/** The look a first run gets, and the one a stored value that is not a known style falls back to. */
export const DEFAULT_CORE_STYLE: CoreStyle = "hologram";

/** The part of `Storage` this module needs, so the callers that have no DOM can still be tested. */
export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

/** The window's own storage, or `null` where there is none. */
export function windowStorage(): StorageLike | null {
  try {
    const store = globalThis.localStorage;
    return store
      ? {
          getItem: (k) => store.getItem(k),
          setItem: (k, v) => store.setItem(k, v),
          removeItem: (k) => store.removeItem(k),
        }
      : null;
  } catch {
    // Reading the property itself throws when storage access is blocked, before any call is made.
    return null;
  }
}

/**
 * Copy the old key names onto the new ones (see `LEGACY_PREFERENCE_KEYS`, at the bottom of this
 * module, for the table and the reason). Returns the new keys that received a value, which is the
 * empty array on every start after the first — the caller prints that, because a preference that
 * silently changed its own name is a change a person is entitled to see in a log.
 */
export function migrateLegacyPreferences(store: StorageLike | null): string[] {
  if (!store) return [];
  const moved: string[] = [];
  for (const [legacy, current] of LEGACY_PREFERENCE_KEYS) {
    try {
      const value = store.getItem(legacy);
      if (value === null) continue;
      // The new key wins where both are present: it is the one this build has been writing. The old
      // one goes either way, because a key nothing reads is a key someone will later "restore".
      const fresh = store.getItem(current) === null;
      if (fresh) store.setItem(current, value);
      store.removeItem(legacy);
      if (fresh) moved.push(current);
    } catch {
      // A store that refuses the read, the write or the removal. The preference falls back to its
      // shipped default for this window, which is the same outcome as having no storage at all,
      // and the old key stays where it is for the next start to try again.
    }
  }
  return moved;
}

export function readCoreStyle(store: StorageLike | null): CoreStyle {
  if (!store) return DEFAULT_CORE_STYLE;
  let stored: string | null = null;
  try {
    stored = store.getItem(CORE_STYLE_KEY);
  } catch {
    return DEFAULT_CORE_STYLE;
  }
  // A value from storage is data, not a configuration: an older build's name, a hand-edited
  // key, or a style this build dropped all have to land on a look that exists.
  return isCoreStyle(stored) ? stored : DEFAULT_CORE_STYLE;
}

export function writeCoreStyle(store: StorageLike | null, style: CoreStyle): void {
  if (!store) return;
  try {
    store.setItem(CORE_STYLE_KEY, style);
  } catch {
    // Quota, or a session that refuses writes. The style is already applied in the renderer;
    // nothing here claims it was remembered.
  }
}

/**
 * Whether this window draws the tool-activity rows (ADR-077).
 *
 * A window preference for the same reason the core's look is one: the sidecar has no idea what this
 * page is drawing, and a cosmetic choice routed through a settings patch fails in the one way that
 * matters — a control that reverts when the round trip is refused. It also lets two windows on one
 * machine disagree, which is the right shape here: the rows cost the transcript height, and how much
 * of that cost is worth paying is a judgement about the window that is open.
 *
 * **Shown by default.** The rows are where a refusal is visible, and a build that shipped them hidden
 * would be a build whose permission accounting is off the screen until someone finds a control.
 */
export const TOOL_ACTIVITY_KEY = "maximus.activity.shown";
export const DEFAULT_TOOL_ACTIVITY = true;

export function readToolActivity(store: StorageLike | null): boolean {
  if (!store) return DEFAULT_TOOL_ACTIVITY;
  let stored: string | null = null;
  try {
    stored = store.getItem(TOOL_ACTIVITY_KEY);
  } catch {
    return DEFAULT_TOOL_ACTIVITY;
  }
  // Only the two words this module writes are read. Anything else — an older build's value, a
  // hand-edited key — lands on the state that shows the accounting, not the one that hides it.
  if (stored === "true") return true;
  if (stored === "false") return false;
  return DEFAULT_TOOL_ACTIVITY;
}

export function writeToolActivity(store: StorageLike | null, shown: boolean): void {
  if (!store) return;
  try {
    store.setItem(TOOL_ACTIVITY_KEY, shown ? "true" : "false");
  } catch {
    // Quota, or a session that refuses writes. The rows are already showing or already hidden in
    // this window; nothing here claims the choice survived a restart.
  }
}

/**
 * Whether this window shows the model's own reasoning (ADR-087).
 *
 * **Hidden by default**, the opposite of the activity rows just above, and for a reason worth
 * writing down: those rows are this application's own accounting of what it let through, and a
 * build that hid them would be hiding its permission decisions. This is the model's working
 * notes — not something this application decided — and the backend keeps that channel shut
 * until a window asks. So the default here is not a cosmetic preference the sidecar ignores;
 * it is the state of the wire, and `App.tsx` sends it as a `thinking.show` command on connect.
 */
export const THINKING_KEY = "maximus.thinking.shown";
export const DEFAULT_THINKING = false;

export function readThinking(store: StorageLike | null): boolean {
  if (!store) return DEFAULT_THINKING;
  let stored: string | null = null;
  try {
    stored = store.getItem(THINKING_KEY);
  } catch {
    return DEFAULT_THINKING;
  }
  if (stored === "true") return true;
  if (stored === "false") return false;
  return DEFAULT_THINKING;
}

export function writeThinking(store: StorageLike | null, shown: boolean): void {
  if (!store) return;
  try {
    store.setItem(THINKING_KEY, shown ? "true" : "false");
  } catch {
    // Quota, or a session that refuses writes. The block is already showing or already hidden in
    // this window; the command to the backend has already gone either way.
  }
}

/**
 * The keys these preferences were stored under before the application was renamed (ADR-090), as
 * `old -> new` pairs.
 *
 * The WebView profile moved to the new identifier with its `localStorage` intact, so the *values*
 * arrived here under the old spelling. Reading only the new names would have been the one visible
 * failure of the rename: a window that had its notes shown and its activity rows hidden would come
 * back with both at their shipped defaults, with nothing on screen to say the person had ever
 * changed either.
 *
 * Last in the file on purpose: it names the three keys above, and a module-level array literal is
 * evaluated at import time, so a table placed before them would read bindings that do not exist yet.
 */
export const LEGACY_PREFERENCE_KEYS: readonly (readonly [string, string])[] = [
  ["jarvis.core.style", CORE_STYLE_KEY],
  ["jarvis.activity.shown", TOOL_ACTIVITY_KEY],
  ["jarvis.thinking.shown", THINKING_KEY],
];
