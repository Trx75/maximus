import { describe, expect, it } from "vitest";
import { MACHINE_CLOCK, formatClock, readAppClock } from "./time";
import type { AppClock } from "./time";
import type { SettingDescription } from "./protocol";

/**
 * The page's half of `[clock]` (ADR-136): the two settings the backend sends, and the wall clock the
 * transcript prints from them.
 *
 * The instants are fixed and the expected values are written out, because the whole point of the section
 * is that one instant has more than one correct wall time. Every expected hour sits between 01 and 11 so
 * the assertion does not depend on whether this runtime's locale prints a 24-hour clock: the digits are
 * the same either way, and the decoration (`AM`/`PM`) is not what is under test.
 *
 * The machine's own time is asserted by calling the same expression the page called before this section
 * existed, which is the only comparison that means "nothing changed for an install that set nothing".
 */

/** `2026-11-02T00:00:00Z` — Tokyo's 09:00, Paris's 01:00, eight hours apart. */
const MIDNIGHT_UTC = Date.UTC(2026, 10, 2, 0, 0);
/** `2026-11-02T09:00:00Z`, used where a test needs `UTC` itself to land in the printable hours. */
const MORNING_UTC = Date.UTC(2026, 10, 2, 9, 0);

/** The wall time the page prints, with the locale's decoration taken off. */
function hhmm(at: number, clock: AppClock): string {
  const match = /(\d{1,2}):(\d{2})/.exec(formatClock(at, clock));
  if (!match) throw new Error(`no clock in "${formatClock(at, clock)}"`);
  return `${match[1].padStart(2, "0")}:${match[2]}`;
}

/** What the transcript printed before `[clock]` existed, spelled by this runtime. */
function machine(at: number): string {
  return new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function row(over: Partial<SettingDescription> & { path: string }): SettingDescription {
  return { value: "", source: "default", live: true, ...over };
}

describe("a page that has not been told what time it is", () => {
  it("prints exactly what it printed before the section existed", () => {
    // Not "a time in the machine's zone" — the same string, from the same call. This is the assertion
    // that keeps a feature nobody enabled from moving a timestamp.
    expect(formatClock(MIDNIGHT_UTC)).toBe(machine(MIDNIGHT_UTC));
    expect(formatClock(MIDNIGHT_UTC, MACHINE_CLOCK)).toBe(machine(MIDNIGHT_UTC));
    expect(formatClock(MIDNIGHT_UTC, { timezone: "", daylightSaving: false })).toBe(
      machine(MIDNIGHT_UTC),
    );
  });

  it("is what a snapshot with no clock rows reads as", () => {
    // An older backend, and the first frames of a new one: no rows means no zone, and the page has to
    // have an answer for that rather than one it invented.
    expect(readAppClock([])).toEqual(MACHINE_CLOCK);
    expect(readAppClock([row({ path: "llm.engine", value: "strata" })])).toEqual(MACHINE_CLOCK);
  });
});

describe("the two rows, read off the settings snapshot", () => {
  it("takes the zone the row shows and the switch as the backend sent them", () => {
    expect(
      readAppClock([
        row({ path: "clock.timezone", value: "Asia/Tokyo", source: "settings" }),
        row({ path: "clock.daylight_saving", value: true, source: "settings" }),
      ]),
    ).toEqual({ timezone: "Asia/Tokyo", daylightSaving: true });
  });

  it("treats a row that is not there, or not a string, as no zone", () => {
    expect(readAppClock([row({ path: "clock.timezone", value: null })]).timezone).toBe("");
    expect(readAppClock([row({ path: "clock.daylight_saving", value: "yes" })]).daylightSaving).toBe(
      false,
    );
    // The backend trims on its side too; a row that somehow carries padding still resolves.
    expect(readAppClock([row({ path: "clock.timezone", value: "  UTC  " })]).timezone).toBe("UTC");
  });
});

describe("a zone the person named", () => {
  it("prints the wall clock of the zone it names", () => {
    expect(hhmm(MIDNIGHT_UTC, { timezone: "Asia/Tokyo", daylightSaving: false })).toBe("09:00");
    expect(hhmm(MIDNIGHT_UTC, { timezone: "Europe/Paris", daylightSaving: false })).toBe("01:00");
    expect(hhmm(MORNING_UTC, { timezone: "UTC", daylightSaving: false })).toBe("09:00");
  });

  it("is eight hours between Tokyo and Paris on this date, in the page's own rendering", () => {
    // The same fact `backend/tests/test_clock.py` pins on the other side of the wire, because the two
    // implementations of the zone database are supposed to agree on it and this is where a disagreement
    // would first be visible to a person.
    const tokyo = hhmm(MIDNIGHT_UTC, { timezone: "Asia/Tokyo", daylightSaving: false });
    const paris = hhmm(MIDNIGHT_UTC, { timezone: "Europe/Paris", daylightSaving: false });
    expect(tokyo).toBe("09:00");
    expect(paris).toBe("01:00");
  });

  it("takes the offset spelling the backend writes into the row", () => {
    // The landmine this module exists for: `normalise_zone` rewrites every offset to `UTC±HH:MM`, which
    // is what the box shows, and ICU refuses that spelling. Measured 2026-11-01 in Node 24.14 / ICU
    // 78.2: `+05:30` formats and `UTC+05:30` throws. Asserted from both sides so the translation cannot
    // be deleted as "redundant" by someone who has not run it.
    expect(() =>
      new Date(MIDNIGHT_UTC).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        timeZone: "UTC+05:30",
      }),
    ).toThrow(RangeError);
    expect(hhmm(MIDNIGHT_UTC, { timezone: "UTC+05:30", daylightSaving: false })).toBe("05:30");
    expect(hhmm(MIDNIGHT_UTC, { timezone: "UTC+09:00", daylightSaving: false })).toBe(
      hhmm(MIDNIGHT_UTC, { timezone: "Asia/Tokyo", daylightSaving: false }),
    );
  });

  it("prints the machine's time for a name this ICU cannot resolve", () => {
    // The fallback, and the reason it is a fallback rather than a validation list: the process refuses
    // every name it cannot resolve itself, so the only way to reach this line is a page whose ICU is
    // older than the database the backend ships. Printing the machine's clock is the lesser wrong; a
    // blank timestamp is the worse one.
    expect(formatClock(MIDNIGHT_UTC, { timezone: "Europe/Parisii", daylightSaving: false })).toBe(
      machine(MIDNIGHT_UTC),
    );
    expect(formatClock(MIDNIGHT_UTC, { timezone: "Mars/Olympus", daylightSaving: false })).toBe(
      machine(MIDNIGHT_UTC),
    );
  });
});

describe("the daylight-saving hour", () => {
  it("moves a named zone's wall clock by one hour", () => {
    expect(hhmm(MIDNIGHT_UTC, { timezone: "Asia/Tokyo", daylightSaving: true })).toBe("10:00");
    expect(hhmm(MIDNIGHT_UTC, { timezone: "Europe/Paris", daylightSaving: true })).toBe("02:00");
  });

  it("moves the machine's clock by one hour when no zone was named", () => {
    // The half that needs no zone database at all, and the one that makes the switch worth having on a
    // fixed offset. The backend does the same thing in `AppClock.now()`: the shift belongs to the app's
    // clock, not to the zone.
    expect(formatClock(MIDNIGHT_UTC, { timezone: "", daylightSaving: true })).toBe(
      machine(MIDNIGHT_UTC + 60 * 60 * 1000),
    );
  });

  it("survives a zone this ICU cannot name", () => {
    // Deliberate: the hour is a second setting with its own meaning, and dropping it because the zone
    // failed would make the two rows interact invisibly. What falls back is the zone, not the hour.
    expect(formatClock(MIDNIGHT_UTC, { timezone: "Europe/Parisii", daylightSaving: true })).toBe(
      machine(MIDNIGHT_UTC + 60 * 60 * 1000),
    );
  });
});
