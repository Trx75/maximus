import { describe, expect, it } from "vitest";
import {
  describeSettingValue,
  formatSettingValue,
  isListRow,
  restorePatch,
  settingValue,
} from "./settings-values";
import type { SettingDescription } from "./protocol";

/**
 * The marshalling between a settings row and the box that edits it, tested on its own.
 *
 * This half used to belong to the backend's wire tests, and that division is exactly where
 * `voice.wake_words` fell through: those tests sent a list of words and were right, the page sent
 * one string, and both suites were green. Measured 2026-10-19 in the dev window's own log —
 * `settings patch refused: invalid value — voice.wake_words: Input should be a valid tuple`, three
 * times in ninety seconds, from a person doing nothing wrong but typing in the box.
 */
function row(
  over: Partial<SettingDescription> & { path: string; value: unknown },
): SettingDescription {
  return { source: "default", live: true, ...over };
}

describe("a settings row whose value is a list of words", () => {
  const wake = row({ path: "voice.wake_words", value: ["maximus"] });

  it("recognises which rows are lists, from the value and not from a list of paths", () => {
    expect(isListRow(wake)).toBe(true);
    // `permissions.allow` ships empty, and an empty list is still a list — the row that ships one
    // is the row whose box would otherwise be indistinguishable from a text field left blank.
    expect(isListRow(row({ path: "permissions.allow", value: [] }))).toBe(true);
    expect(isListRow(row({ path: "voice.language", value: "fr" }))).toBe(false);
    expect(isListRow(row({ path: "llm.max_tokens", value: 4096 }))).toBe(false);
    // A `Literal` picker is a picker first, whatever its value looks like. The control and the
    // value have to come from one reading of the row, or the panel can render a select and send
    // the text of a box it never drew.
    expect(
      isListRow(row({ path: "voice.asr_engine", value: "auto", options: ["auto", "none"] })),
    ).toBe(false);
  });

  it("sends a list, whatever the box holds", () => {
    expect(settingValue(wake, "maximus, maximum")).toEqual(["maximus", "maximum"]);
    expect(settingValue(wake, "maximus")).toEqual(["maximus"]);
    // A trailing comma is how a list is typed by hand, not an empty phrase — and an empty phrase in
    // the wake-word list would match every utterance the room produces, which is the same rule
    // `voice.wake._phrases` applies on the backend's side.
    expect(settingValue(wake, " maximus , maximum ,")).toEqual(["maximus", "maximum"]);
    // Clearing the box is a real value, not a refusal. The row's own warning line — written by the
    // backend, which knows whether the wake-word switch is on — says what it does to the microphone.
    expect(settingValue(wake, "")).toEqual([]);
  });

  it("shows the words with the commas between them", () => {
    expect(formatSettingValue(["maximus"])).toBe("maximus");
    expect(formatSettingValue(["merci maximus", "thank you maximus"])).toBe(
      "merci maximus, thank you maximus",
    );
    expect(formatSettingValue([])).toBe("");
  });

  it("leaves an array it has no words for in the form it arrived in", () => {
    // Nothing in the schema holds this today. What is being kept is the fallback: the JSON the
    // value really is, rather than a comma-join that would quietly turn a number into a word.
    expect(formatSettingValue([1, 2])).toBe("[1,2]");
  });
});

describe("a settings row that is not a list", () => {
  it("marshals exactly as it did before", () => {
    expect(settingValue(row({ path: "voice.language", value: "fr" }), "en")).toBe("en");
    expect(settingValue(row({ path: "llm.max_tokens", value: 4096 }), "8192")).toBe(8192);
    expect(settingValue(row({ path: "dream.enabled", value: true }), "true")).toBe(true);
    // Not a number is not a number. Sending nothing and being refused by name beats sending 0 and
    // being told it applied.
    expect(settingValue(row({ path: "llm.max_tokens", value: 4096 }), "lots")).toBeUndefined();
  });

  it("sends nothing for a cleared number box, rather than the zero that `Number` answers", () => {
    // `Number("")`, `Number("   ")` and `Number("\n")` are all 0, so a number row whose box had been
    // emptied used to send the smallest value the field can be asked for. `llm.max_tokens` answers 0
    // with a sentence about its floor — a refusal the person never asked for, because what they did
    // was clear the box, not set it to zero.
    const tokens = row({ path: "llm.max_tokens", value: 4096 });
    for (const blank of ["", "   ", "\n"]) {
      expect(settingValue(tokens, blank)).toBeUndefined();
    }
    // Space around a pasted number is not a different value.
    expect(settingValue(tokens, " 8192 ")).toBe(8192);
    // A thousands separator is not a number in this language. Reading one would be this page deciding
    // what a European keyboard means; the row says the box was not sent, in its own words.
    expect(settingValue(tokens, "8,192")).toBeUndefined();
    // A value that *is* a number but is not one the field takes does get sent: this module marshals
    // and the schema decides, so the answer comes back as `settings.rejected` with the backend's own
    // sentence about the fractional part.
    expect(settingValue(tokens, "4096.5")).toBe(4096.5);
  });

  it("keeps an absent value absent in the box", () => {
    expect(formatSettingValue("")).toBe("");
    expect(formatSettingValue(null)).toBe("");
    expect(formatSettingValue(undefined)).toBe("");
  });
});

describe("a value that is a mapping is read by a person, not handed the box's spelling", () => {
  // ADR-157 made `mcp.classify` the first settings field whose value is a mapping, and the ask that
  // names a staged plan printed it as 4 152 characters of JSON. The person's words: "i can see a
  // kind of log or a json file that appears on top of the window".
  const classify = (count: number): Record<string, string> =>
    Object.fromEntries(
      Array.from({ length: count }, (_, i) => [`corresync:tool_${i}`, "read-only"]),
    );

  it("counts a mapping too big to read rather than dumping it", () => {
    expect(describeSettingValue(classify(92))).toBe("92 entries");
    expect(describeSettingValue(classify(4))).toBe("4 entries");
  });

  it("spells out a small mapping of plain scalars, because three lines fit and 92 do not", () => {
    // One line is spelled out too: one real line of a table tells the person *which* line, and
    // that beats the count for anything this short.
    expect(describeSettingValue({ "corresync:mail_send": "destructive" })).toBe(
      "corresync:mail_send: destructive",
    );
    expect(
      describeSettingValue({
        "corresync:mail_send": "destructive",
        "corresync:mail_search": "read-only",
      }),
    ).toBe("corresync:mail_send: destructive, corresync:mail_search: read-only");
  });

  it("falls back to the count when a value inside is not a plain scalar", () => {
    // An invented spelling for a nested value is a format the backend never asked for, and the same
    // trap that sent `["maximus"]` back to a tuple field as a string.
    expect(describeSettingValue({ a: { b: 1 }, c: 2, d: 3 })).toBe("3 entries");
    // The singular of the count exists only here: a one-entry mapping whose value is not a plain
    // scalar has no safe words but "1 entry".
    expect(describeSettingValue({ a: null })).toBe("1 entry");
  });

  it("has no sentence for the empty mapping and lets the row's caller supply one", () => {
    expect(describeSettingValue({})).toBe("");
    // Which is what makes the banner's and ask's fallbacks reachable: "not set" for a running
    // value, "an empty value" for a staged one.
    expect(describeSettingValue(null)).toBe("");
    expect(describeSettingValue(undefined)).toBe("");
  });

  it("reads a list and a scalar exactly as the box shows them", () => {
    // One vocabulary where there is only one vocabulary worth having. If this drifts, the banner
    // and the row's box disagree about the same value.
    expect(describeSettingValue(["merci maximus", "thank you maximus"])).toBe(
      "merci maximus, thank you maximus",
    );
    expect(describeSettingValue(4096)).toBe("4096");
    expect(describeSettingValue(false)).toBe("false");
    expect(describeSettingValue([1, 2])).toBe("[1,2]");
  });
});

describe("a settings row whose value is a mapping sends the mapping back, not the box's text", () => {
  // (A6, 2026-11-12 audit) `mcp.pins` was dead end to end. The backend refused every patch for it
  // as an unknown path (fixed there), and this side, once patched, still sent the box's JSON as
  // one plain string into a mapping field — pydantic would have answered "Input should be a valid
  // dictionary" and the row would have gone on refusing, just one door later. The box already
  // *shows* JSON (`formatSettingValue`'s only spelling for a mapping), so the return trip parses
  // that same spelling; this is a round-trip of the page's own form, not an invented one.
  const pins = row({ path: "mcp.pins", value: { "windows-mcp": "0.4.0" } });

  it("round-trips the spelling the box shows", () => {
    expect(settingValue(pins, '{"windows-mcp": "0.59.0"}')).toEqual({ "windows-mcp": "0.59.0" });
    // What the box was rendered with goes back as the very value it was rendered from.
    expect(
      settingValue(pins, formatSettingValue({ playwright: "@playwright/mcp@0.0.59" })),
    ).toEqual({ playwright: "@playwright/mcp@0.0.59" });
    // The way to CLEAR a mapping is to type the empty one — a real value the backend takes.
    expect(settingValue(pins, "{}")).toEqual({});
  });

  it("sends nothing when the box spells no mapping", () => {
    // Same law as the cleared number box: nothing typed, or nothing parseable, sends nothing, and
    // the row's own sentence answers — a string shipped to a mapping field is a refusal the
    // person would have to decode, when the page already knows the box holds words.
    for (const notMapping of ["", "   ", "playwright 0.0.59", '["windows-mcp"]', "null", "4"]) {
      expect(settingValue(pins, notMapping)).toBeUndefined();
    }
  });
});

describe("the patch that puts a row back on what this build ships with", () => {
  // The panel draws its `default` button from whatever this returns, so the two things it has to get
  // right are the two a wrong answer would turn into a broken control: no patch at all when the
  // backend named no way back — which it does only while the row is already on the shipped value, so
  // a button drawn anyway would be a press that changes nothing and reports nothing — and the same
  // sectioned nesting every other control sends, so a sectioned row is not sent as a top-level key
  // the patch validator would refuse.

  it("sends nothing when the row carries no way back", () => {
    // An older backend sends the field not at all; the current one sends null for a row that is
    // already there. Both mean the same thing: no button.
    expect(
      restorePatch(row({ path: "system_prompt", value: "" }), undefined, "system_prompt"),
    ).toBeNull();
    expect(
      restorePatch(
        row({ path: "system_prompt", value: "", restore: null }),
        undefined,
        "system_prompt",
      ),
    ).toBeNull();
  });

  it("sends the value the backend named, at the level the path lives at", () => {
    expect(
      restorePatch(
        row({ path: "system_prompt", value: "Answer in French.", restore: "" }),
        undefined,
        "system_prompt",
      ),
    ).toEqual({ system_prompt: "" });
    expect(
      restorePatch(
        row({ path: "voice.whisper_model", value: "large-v3", restore: "base" }),
        "voice",
        "whisper_model",
      ),
    ).toEqual({ voice: { whisper_model: "base" } });
  });

  it("sends an empty string as a value, not as an absence", () => {
    // The way back to the built-in prompt *is* the empty string, so this is the one payload in the
    // panel whose value is falsy on purpose. Dropping falsy values on the way out — which is what a
    // `patch[row.restore ? key : ...]`-shaped shortcut would do — would make the button send `{}` and
    // leave the override exactly where it was, while the row went back to saying "applied".
    const patch = restorePatch(
      row({ path: "system_prompt", value: "Answer in French.", restore: "" }),
      undefined,
      "system_prompt",
    );
    expect(patch).toEqual({ system_prompt: "" });
    expect(Object.keys(patch ?? {})).toEqual(["system_prompt"]);
  });

  it("sends the two clock rows back to empty and to false (ADR-136)", () => {
    // Both built-ins are falsy, and both are real values rather than absences: an empty zone *is* "this
    // machine's clock", and the hour being off *is* the answer. So this is the pair where a builder that
    // dropped falsy values would send `{clock: {}}` — a patch the backend would apply to nothing while
    // the row went back to saying "applied".
    expect(
      restorePatch(
        row({ path: "clock.timezone", value: "Asia/Tokyo", restore: "" }),
        "clock",
        "timezone",
      ),
    ).toEqual({ clock: { timezone: "" } });
    expect(
      restorePatch(
        row({ path: "clock.daylight_saving", value: true, restore: false }),
        "clock",
        "daylight_saving",
      ),
    ).toEqual({ clock: { daylight_saving: false } });
  });
});
