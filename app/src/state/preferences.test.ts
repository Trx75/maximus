import { describe, expect, it } from "vitest";
import {
  CORE_STYLE_KEY,
  DEFAULT_CORE_STYLE,
  DEFAULT_THINKING,
  DEFAULT_TOOL_ACTIVITY,
  LEGACY_PREFERENCE_KEYS,
  migrateLegacyPreferences,
  readCoreStyle,
  readThinking,
  readToolActivity,
  THINKING_KEY,
  TOOL_ACTIVITY_KEY,
  writeCoreStyle,
  writeThinking,
  writeToolActivity,
  type StorageLike,
} from "./preferences";

/** A stand-in for `localStorage`, which does not exist under `vitest` (no DOM). */
function memoryStore(initial: Record<string, string> = {}): StorageLike & { dump(): Record<string, string> } {
  const data = { ...initial };
  return {
    getItem: (key) => data[key] ?? null,
    setItem: (key, value) => {
      data[key] = value;
    },
    removeItem: (key) => {
      delete data[key];
    },
    dump: () => ({ ...data }),
  };
}

const blocked: StorageLike = {
  getItem() {
    throw new Error("storage access is blocked");
  },
  setItem() {
    throw new Error("storage access is blocked");
  },
  removeItem() {
    throw new Error("storage access is blocked");
  },
};

describe("the core style preference", () => {
  it("ships the look the app has always drawn", () => {
    expect(DEFAULT_CORE_STYLE).toBe("hologram");
    expect(readCoreStyle(null)).toBe("hologram");
  });

  it("round-trips a choice through storage", () => {
    const store = memoryStore();
    writeCoreStyle(store, "hal");
    expect(store.dump()[CORE_STYLE_KEY]).toBe("hal");
    expect(readCoreStyle(store)).toBe("hal");
  });

  it("falls back to the shipped look on a value that is not a style this build can draw", () => {
    // A name from an older build, a hand-edited key, or a look that was dropped: storage is
    // data, and a renderer cannot be handed a key it has no builder for.
    for (const junk of ["", "HAL9000", "prototype", "__proto__", "constructor", "  hal  "]) {
      expect(readCoreStyle(memoryStore({ [CORE_STYLE_KEY]: junk }))).toBe(DEFAULT_CORE_STYLE);
    }
  });

  it("survives a window that refuses storage, in both directions", () => {
    expect(readCoreStyle(blocked)).toBe(DEFAULT_CORE_STYLE);
    expect(() => writeCoreStyle(blocked, "futurist")).not.toThrow();
  });

  it("writes nothing when there is nowhere to write, and still reports no failure", () => {
    expect(() => writeCoreStyle(null, "futurist")).not.toThrow();
  });
});

describe("the tool-activity preference (ADR-077)", () => {
  it("ships the rows shown, because a row nobody sees is a refusal nobody saw", () => {
    expect(DEFAULT_TOOL_ACTIVITY).toBe(true);
    expect(readToolActivity(null)).toBe(true);
    expect(readToolActivity(memoryStore())).toBe(true);
  });

  it("round-trips both directions through storage", () => {
    const store = memoryStore();
    writeToolActivity(store, false);
    expect(store.dump()[TOOL_ACTIVITY_KEY]).toBe("false");
    expect(readToolActivity(store)).toBe(false);
    writeToolActivity(store, true);
    expect(readToolActivity(store)).toBe(true);
  });

  it("reads only the two words it writes, and lands on shown for anything else", () => {
    // Storage is data. A value written by another build, or by a hand at a devtools console, must not
    // decide whether a refusal is on the screen — the fallback is the state that shows the account.
    for (const junk of ["", "0", "1", "no", "yes", "TRUE", "FALSE", "  false  ", "__proto__"]) {
      expect(readToolActivity(memoryStore({ [TOOL_ACTIVITY_KEY]: junk }))).toBe(true);
    }
  });

  it("survives a window that refuses storage, in both directions", () => {
    expect(readToolActivity(blocked)).toBe(true);
    expect(() => writeToolActivity(blocked, false)).not.toThrow();
  });
});

describe("the thinking-shown preference (ADR-087)", () => {
  it("ships hidden, which is the state of the wire rather than a cosmetic choice", () => {
    // The activity rows above default to shown because they are this app's own accounting. This one
    // defaults to hidden because the backend keeps the reasoning channel shut until a window asks,
    // and a stored value that read as "shown" would open a channel nobody opened.
    expect(DEFAULT_THINKING).toBe(false);
    expect(readThinking(null)).toBe(false);
    expect(readThinking(memoryStore())).toBe(false);
  });

  it("round-trips both directions through storage", () => {
    const store = memoryStore();
    writeThinking(store, true);
    expect(store.dump()[THINKING_KEY]).toBe("true");
    expect(readThinking(store)).toBe(true);
    writeThinking(store, false);
    expect(readThinking(store)).toBe(false);
  });

  it("reads only the two words it writes, and lands on hidden for anything else", () => {
    // The opposite fallback from the activity rows, deliberately: junk in this key must not be what
    // decides that reasoning crosses the socket.
    for (const junk of ["", "0", "1", "no", "yes", "TRUE", "show", "  true  ", "__proto__"]) {
      expect(readThinking(memoryStore({ [THINKING_KEY]: junk }))).toBe(false);
    }
  });

  it("survives a window that refuses storage, in both directions", () => {
    expect(readThinking(blocked)).toBe(false);
    expect(() => writeThinking(blocked, true)).not.toThrow();
  });
});

describe("the renamed preference keys (ADR-090)", () => {
  it("carries every value across and drops the key it came from", () => {
    // The WebView profile moved to the new identifier with its storage intact, so the values arrive
    // under the old spelling. Reading only the new names would silently reset a window that had
    // chosen otherwise — the one part of the rename a person would actually see.
    const store = memoryStore({
      "jarvis.core.style": "hal",
      "jarvis.activity.shown": "false",
      "jarvis.thinking.shown": "true",
    });
    const moved = migrateLegacyPreferences(store);
    expect(moved).toEqual([CORE_STYLE_KEY, TOOL_ACTIVITY_KEY, THINKING_KEY]);
    expect(store.dump()).toEqual({
      [CORE_STYLE_KEY]: "hal",
      [TOOL_ACTIVITY_KEY]: "false",
      [THINKING_KEY]: "true",
    });
    // And the values are the ones the readers act on, not merely strings that were copied.
    expect(readCoreStyle(store)).toBe("hal");
    expect(readToolActivity(store)).toBe(false);
    expect(readThinking(store)).toBe(true);
  });

  it("moves nothing on the second start, because the old keys are gone", () => {
    // Idempotence is what lets this run on every launch instead of needing a flag that records
    // whether the move has happened.
    const store = memoryStore({ "jarvis.thinking.shown": "true" });
    expect(migrateLegacyPreferences(store)).toEqual([THINKING_KEY]);
    expect(migrateLegacyPreferences(store)).toEqual([]);
    expect(store.dump()).toEqual({ [THINKING_KEY]: "true" });
  });

  it("keeps the value this build wrote when both spellings are present", () => {
    const store = memoryStore({ "jarvis.core.style": "hal", [CORE_STYLE_KEY]: "hologram" });
    expect(migrateLegacyPreferences(store)).toEqual([]);
    expect(store.dump()).toEqual({ [CORE_STYLE_KEY]: "hologram" });
  });

  it("claims nothing and loses nothing when the window refuses storage", () => {
    expect(migrateLegacyPreferences(blocked)).toEqual([]);
    expect(migrateLegacyPreferences(null)).toEqual([]);
  });

  it("names the old spelling of every key this module writes", () => {
    // Two languages' worth of the same fact: the table is the only place the old names exist, and a
    // key added without an entry here is a preference that silently resets on the rename.
    expect(LEGACY_PREFERENCE_KEYS.map(([, to]) => to)).toEqual([
      CORE_STYLE_KEY,
      TOOL_ACTIVITY_KEY,
      THINKING_KEY,
    ]);
    for (const [from, to] of LEGACY_PREFERENCE_KEYS) {
      expect(from).toBe(to.replace(/^maximus\./, "jarvis."));
    }
  });
});
