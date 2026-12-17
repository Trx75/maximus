/**
 * What time the page prints, given the two settings that tell the process what time it is (ADR-136).
 *
 * `[clock]` decides what a wall clock in this product means — the `03:30` in `[dream].schedule`, a job
 * anchored at `09:00`, and the timestamp beside every message in the transcript. The backend holds that
 * answer and its zone database (`tzdata`, declared in `backend/pyproject.toml`). The page holds a second,
 * independent copy of the same database: `Intl`, which is ICU. Two implementations of one database can
 * disagree, so this module's first job is the spelling they disagree about and its second is to fall back
 * rather than to guess.
 *
 * Measured 2026-11-01 in Node 24.14 / ICU 78.2, formatting `2026-11-02T00:00:00Z`: `Asia/Tokyo` → 09:00,
 * `Europe/Paris` → 01:00, `UTC`, `GMT`, `Etc/UTC`, `Etc/GMT-2` and a bare `+05:30` all resolve, and
 * `UTC+05:30` throws `RangeError` — which matters because `UTC+05:30` is exactly what the backend writes
 * into the row (`clock.normalise_zone` rewrites every offset a person types into that spelling, so the box
 * and the row show one thing). Hence `icuZone` below: a two-line translation, not a validator.
 *
 * What this module never does is decide anything about time. The settings rows are its only input, the
 * backend's validators are the only authority on what a zone may be, and an empty `clock.timezone` means
 * this machine — the state every install starts in, asserted to print exactly what the page printed before
 * the section existed.
 */
import type { SettingDescription } from "./protocol";

/** The pair of settings that resolves the clock, as the rows sent them. */
export interface AppClock {
  /**
   * As the row shows it: an IANA name kept exactly as typed, or a normalised `UTC±HH:MM`, or empty for
   * this machine's own zone.
   */
  timezone: string;
  /**
   * The app's clock reads one hour ahead of whatever the zone answers. Not a rule about when a zone
   * switches by itself — the backend's help sentence for this row says so, and the hour is applied here
   * the same way it is there.
   */
  daylightSaving: boolean;
}

/** The clock of a page with no settings rows yet: it does not guess a zone, it reads the machine.
 * Since ADR-198 this is NOT what an untouched install runs on — the shipped default names a zone
 * and the daylight switch — and the real clock arrives with the first settings snapshot. This
 * fallback speaks only before those rows land, and for an older backend it is still exactly what
 * that process runs on. */
export const MACHINE_CLOCK: AppClock = { timezone: "", daylightSaving: false };

const HOUR = 60 * 60 * 1000;

/**
 * The two clock rows out of the settings snapshot.
 *
 * Read by path rather than passed down from wherever the panel happens to hold them, because the panel is
 * a drawer that opens and closes and the transcript is on screen the whole time. A snapshot with neither
 * row — an older backend, or a frame before the first one — is `MACHINE_CLOCK`: the page reads the
 * machine rather than inventing a zone. For a current backend the rows arrive with the snapshot.
 */
export function readAppClock(rows: readonly SettingDescription[]): AppClock {
  let timezone = "";
  let daylightSaving = false;
  for (const row of rows) {
    if (row.path === "clock.timezone") {
      timezone = typeof row.value === "string" ? row.value.trim() : "";
    } else if (row.path === "clock.daylight_saving") {
      // A boolean on the wire; the string only appears if a row arrived from a hand-edited config.
      daylightSaving = row.value === true || row.value === "true";
    }
  }
  return { timezone, daylightSaving };
}

/**
 * The wall clock of `at` as this app's clock would show it.
 *
 * The hour is moved first and the zone second, which is the same order the backend uses in
 * `AppClock.to_utc` — the person wrote their job on a clock that already reads an hour ahead, so the shift
 * belongs to the app's clock and not to the zone. That is also why the shift survives the fallback below:
 * a zone this page cannot name does not undo an hour the person asked for.
 *
 * The fallback is the machine's own clock, and it is taken rather than argued: `Intl` throws on a name its
 * ICU does not have, and a transcript whose timestamps vanished — or a page that crashed over a zone the
 * process resolved happily — would be a worse answer than a time that is off by a zone and says nothing.
 * The off-by-a-zone case is bounded by the backend refusing every name it cannot resolve itself, so the
 * two implementations part company only when the page's ICU is older than the database the process ships.
 */
export function formatClock(at: number, clock: AppClock = MACHINE_CLOCK): string {
  const moment = new Date(clock.daylightSaving ? at + HOUR : at);
  const zone = icuZone(clock.timezone);
  if (zone === null) return wall(moment);
  try {
    return moment.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", timeZone: zone });
  } catch {
    return wall(moment);
  }
}

/** The machine's own wall clock, spelled the way the transcript has always spelled it. */
function wall(moment: Date): string {
  return moment.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

/**
 * The row's spelling as `Intl` will take it, or null for "no zone, use this machine".
 *
 * Only the offset form is rewritten, and only because the backend's canonical spelling is the one ICU
 * refuses (measured above). Everything else is passed through and let fail: this page does not keep a list
 * of valid zones, because that list is a database the process ships and a copy here would be a second
 * answer to what a zone name means — the same reason the panel does not hold a copy of the prompt.
 */
function icuZone(timezone: string): string | null {
  if (timezone === "") return null;
  const offset = /^UTC([+-]\d{2}:\d{2})$/.exec(timezone);
  return offset ? offset[1] : timezone;
}
