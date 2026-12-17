/**
 * How one settings row becomes the text of its box, and how that text becomes the value to send.
 *
 * Its own module for two reasons. The practical one: `SettingsPanel.tsx` is a component module, and
 * a module that exports a component *and* a plain function cannot be hot-replaced — Vite invalidates
 * it and reloads the whole dev window every time the panel is edited. The other one is that this is
 * the part worth testing on its own, because it is where the bug these tests exist to keep out
 * lived. Measured 2026-10-19: a row whose value is a list of words was displayed as JSON
 * (`["maximus"]`) and its contents were sent back as one string, so the settings panel answered the
 * wake word with "not changed — invalid value — voice.wake_words: Input should be a valid tuple".
 * The backend's wire tests sent a list and were right; nothing on this side noticed that the page
 * did not.
 *
 * The rule the whole file keeps is the one the settings layer keeps: the backend's schema decides
 * what a field is, and this only marshals what the row says. A value the row does not describe is
 * never invented here — `undefined` means "send nothing".
 *
 * One consequence of that, which the row has to answer for itself: a value that never becomes a
 * command never comes back as `settings.rejected` either. So "the process will explain it" is true
 * of a value that is *sent and refused*, and false of a box that holds text where a number should
 * be — the person pressed the button, and the only answer available is the one this page writes.
 * `SettingsPanel.SettingRow` keeps that sentence; this module's job stops at not inventing a value.
 */
import type { SettingDescription } from "./protocol";

/**
 * The value as the box shows it.
 *
 * A list of words is shown the way `config.toml` writes it and the way the box takes it back:
 * comma-separated, not JSON. The JSON spelling was not merely ugly, it was the bug — the box
 * displayed `["maximus"]`, and the text a person then edited went back to a `tuple[str, ...]` field
 * as a string. Anything else inside an array keeps the JSON form, because this function has no
 * format for it and inventing one would be the panel making up a spelling the backend never asked
 * for.
 */
export function formatSettingValue(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (Array.isArray(value)) {
    if (value.every((item) => typeof item === "string")) return value.join(", ");
    return JSON.stringify(value);
  }
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

/**
 * The value as it should be *read*, for every surface that shows a value without offering a box:
 * the settings banner, the close-time ask, and each row's running-value line.
 *
 * This is not `formatSettingValue` with a coat of paint, and the split is the point. That function
 * answers a different question — the spelling the person edits and sends back through the box — and
 * for a mapping that spelling is JSON, which a box can round-trip and an eye cannot. Measured
 * 2026-11-09 in the person's own window: the close-time ask over a staged `[mcp].classify` table
 * (ADR-157 made the first settings field whose value is a mapping) printed the table twice as raw
 * `JSON.stringify` walls — 4 115 characters running, 4 152 staged, 9 195 in the box — and the
 * person's report was that "a kind of log or a json file" covered the window. The ask was right to
 * appear; only its words were wrong.
 *
 * The words this picks stay measurements, not inventions: a big mapping is counted, never dumped,
 * because a count is exactly as true as the entries and cannot become a wall; a handful of plain
 * scalars is spelled out, because three lines of a table read better than the number three. A
 * mapping with anything nested inside has no readable spelling this function is allowed to invent,
 * so it gets the count as well.
 */
export function describeSettingValue(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (Array.isArray(value) || typeof value !== "object") return formatSettingValue(value);
  const entries = Object.entries(value);
  if (entries.length === 0) return "";
  if (
    entries.length <= 3 &&
    entries.every(([, held]) => ["string", "number", "boolean"].includes(typeof held))
  ) {
    return entries.map(([key, held]) => `${key}: ${formatSettingValue(held)}`).join(", ");
  }
  return `${entries.length} ${entries.length === 1 ? "entry" : "entries"}`;
}

/**
 * Whether this row is a list of words, and therefore a comma-separated box in both directions.
 *
 * Decided from the value the backend sent, not from a list of paths kept here: the schema in
 * `config.py` is what knows that `voice.wake_words` is a `tuple[str, ...]` and `voice.language` is
 * a string, and a second copy of that fact in a `.ts` file is a copy that goes stale the day a
 * field changes type. A row with `options` is a picker first — no list field has a `Literal` today,
 * and if one ever does, the picker wins and sends one of its own values.
 */
export function isListRow(row: SettingDescription): boolean {
  return (row.options ?? []).length === 0 && stringList(row.value) !== null;
}

/**
 * Whether a row's stored value is a mapping: the box shows it as JSON, so JSON is the only
 * spelling that goes back. One reading, kept here because both the send (`settingValue`) and
 * the refusal sentence (`SettingsPanel`) need the same answer — a second copy in the panel
 * would be free to disagree about which rows are mappings.
 */
export function isMappingValue(value: unknown): boolean {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * The text of the box as the value to send, for any kind of row.
 *
 * Returning undefined sends nothing: the backend's validators are the authority on what is
 * acceptable, and a refusal comes back as `settings.rejected` with the reason, which is a better
 * answer than a local guess.
 */
export function settingValue(row: SettingDescription, text: string): unknown {
  // `llm.reasoning_effort` used to have a clause here that rewrote anything outside this file's own
  // three-word list to "auto" — so typing "high" on an Anthropic engine reported "applied and
  // saved" while the backend was told something else, and the two words it does support ("medium",
  // "high") were unreachable from the page. The field is a Literal in the schema now, so the row
  // renders a select of what the backend accepts and this function sends what it is handed, which is
  // what its own docstring has always promised.
  if (isListRow(row)) return asList(text);
  if (typeof row.value === "number") {
    const trimmed = text.trim();
    // An empty box is not zero. `Number("")` is 0, so clearing a number row would have sent the
    // smallest value the field can be asked for: `llm.max_tokens` answers 0 with a sentence about
    // its floor, and a person who cleared the box to go and look up the right number was told they
    // had asked for a wrong one. Blank means nothing was typed, and nothing typed sends nothing.
    if (trimmed === "") return undefined;
    const parsed = Number(trimmed);
    return Number.isFinite(parsed) ? parsed : undefined;
  }
  if (typeof row.value === "boolean") return asBoolean(text);
  // A row whose value is a mapping shows its box as JSON — `formatSettingValue` spells it that way,
  // the only spelling it has — so the honest return trip parses that same spelling rather than
  // sending the text back whole. Sending the text is what kept `mcp.pins` dead from this side even
  // after the backend learned to take a mapping (A6, 2026-11-12 audit): a string arrives at a
  // `dict[str, str]` field, pydantic refuses it, and the row that exists to pin versions still
  // cannot pin one. Unparseable text sends nothing, like a number box holding a word; the row's
  // own sentence says so, because nothing here is a better answer than a refusal the person can
  // read. An empty box sends nothing too — clearing a mapping means typing `{}` on purpose, which
  // is the same "nothing typed sends nothing" law the number rows keep.
  if (isMappingValue(row.value)) {
    return asMapping(text);
  }
  return text;
}

/** The box's JSON text as the mapping it spells, or undefined when it spells none. */
function asMapping(text: string): unknown {
  const trimmed = text.trim();
  if (trimmed === "") return undefined;
  try {
    const parsed: unknown = JSON.parse(trimmed);
    if (typeof parsed === "object" && parsed !== null && !Array.isArray(parsed)) return parsed;
  } catch {
    // Not JSON at all: the box holds words where the row shows braces.
  }
  return undefined;
}

/**
 * The patch that puts a row back on the value this build ships with, or null when there is none.
 *
 * Both halves of that decision are the backend's, and this function only marshals them. Whether a row
 * has a way back is `restore` being present at all — the settings service sends it *only while the row
 * is off the built-in value*, so a control that would do nothing cannot be drawn here — and what the
 * patch must carry is `restore` itself. For the system prompt that is an empty string, because the way
 * back to the built-in wording is to clear the override, not to paste a copy of it: the built-in lives
 * in the runtime, and a second copy in this file would be free to disagree with the text that actually
 * opens a conversation.
 *
 * The nesting matches what every other control sends: a sectioned path becomes a sectioned patch.
 */
export function restorePatch(
  row: SettingDescription,
  section: string | undefined,
  field: string,
): Record<string, unknown> | null {
  if (row.restore === undefined || row.restore === null) return null;
  return section ? { [section]: { [field]: row.restore } } : { [field]: row.restore };
}

/** The draft box holds text even for a switch, so both halves read it the same way. */
export function asBoolean(text: string): boolean {
  return text === "true";
}

/**
 * The box's text as the list the field expects.
 *
 * Blank entries are dropped, so a trailing comma is what it looks like — the way a list is typed by
 * hand — and not an empty phrase in the wake-word list, which would match every utterance the room
 * produces. That is the same rule `voice.wake._phrases` applies on the backend's side. An empty box
 * sends an empty list, which is a real value; the row's own warning line, written by the backend
 * because it knows whether the wake-word switch is on, says what clearing it does to the microphone.
 */
function asList(text: string): string[] {
  return text
    .split(",")
    .map((item) => item.trim())
    .filter((item) => item !== "");
}

/** The entries of a list setting, or null when this row is not one. */
function stringList(value: unknown): string[] | null {
  return Array.isArray(value) && value.every((item) => typeof item === "string")
    ? (value as string[])
    : null;
}
