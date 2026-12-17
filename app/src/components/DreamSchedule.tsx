import { useEffect, useRef, useState } from "react";
import type { DreamView } from "../state/reducer";
import { Tipped, tipId } from "./InfoTip";

interface Props {
  /** Null when this build has no consolidation pass at all; there is then no time to set. */
  dream: DreamView | null;
  online: boolean;
  /** A nested patch, e.g. `{ dream: { schedule: "22:30" } }` — the shape `settings.update` takes. */
  onPatch: (patch: Record<string, unknown>) => void;
}

/** The time the backend falls back to when the box is ticked and no time has been typed yet. */
const DEFAULT_CLOCK = "03:30";

/**
 * When the consolidation pass runs, and what happens to an hour this machine was not awake for.
 *
 * Shared by the journal and the memory explorer because it is one rule with two entrances: the
 * time is a live setting the running process adopts within its own poll interval, and both
 * panels have to show the value the process holds rather than one they kept locally. Nothing is
 * applied optimistically — the patch goes out, `dream.state` comes back with what was adopted,
 * and that same frame is how a change made in the other panel or in `config.toml` arrives here.
 *
 * `catch_up` is drawn where the schedule is because it is the same question seen from the other
 * side: "when does this run" has an answer that depends on whether the machine was on.
 */
export function DreamSchedule({ dream, online, onPatch }: Props) {
  const schedule = dream?.schedule ?? "";
  const [time, setTime] = useState(schedule);
  /*
   * The box follows the schedule the backend reports, unless this panel has sent a time the
   * backend has not answered yet — the same discipline the memory search box keeps. A field
   * showing a time the process never adopted would be a claim about a setting that the refusal
   * or the round trip has not confirmed.
   *
   * The corollary, which the callers of `setSchedule` have to keep: the ref is armed with a
   * value the box is being shown at the same moment. A value the ref holds and the box does not
   * is a value this panel has stopped waiting for — the guard below treats the frame that answers
   * it as already applied, and the box keeps whatever it happened to hold before.
   */
  const sent = useRef(schedule);
  useEffect(() => {
    if (sent.current === schedule) return;
    sent.current = schedule;
    setTime(schedule);
  }, [schedule]);

  if (dream === null) return null;

  const automatic = schedule !== "";
  const pending = time !== schedule;

  /**
   * Sends a schedule and marks it as sent, and deliberately does not touch the hour box.
   *
   * The box is the caller's business, because the two directions want different things: ticking
   * with an empty box arms a default hour that has to appear in the box as well as on the wire,
   * and unticking leaves the hour a person typed where it is, since the tip over that checkbox
   * promises it "stays set and simply never arrives".
   */
  function setSchedule(next: string) {
    sent.current = next;
    onPatch({ dream: { schedule: next } });
  }

  return (
    <div className="dream-schedule">
      <div className="dream-schedule-row">
        <label className="dream-schedule-toggle">
          <Tipped
            id={tipId("dream_schedule_automatic")}
            text={
              "Whether the consolidation pass runs on a clock at all. Switched off, the hour beside " +
              "this box stays set and simply never arrives, and the pass runs only when you press " +
              "a run button. Unticking changes nothing about what a run would do — only who " +
              "decides when one happens."
            }
          >
            {/* E2 (2026-11-12 audit): the label wraps for layout and holds the bubble too — the
                box must carry its own name (see the pinned audit test and `labelStainedControls`). */}
            <input
              type="checkbox"
              aria-label="run automatically"
              checked={automatic}
              disabled={!online}
              onChange={(event) => {
                if (!event.target.checked) {
                  // Unticking sends an empty schedule and leaves the box where it is. Clearing it
                  // would take back an hour the person typed and only paused, and they would have
                  // to type it again to get their own clock back.
                  setSchedule("");
                  return;
                }
                // Ticking arms a clock, and with an empty box the hour it arms is this panel's
                // default rather than one that was typed. The box has to be put there in the same
                // breath as `sent.current`: the effect above only copies a reported schedule into
                // the box when it differs from what was sent, so arming the ref alone left the row
                // reading "At 03:30" next to an empty field, with "set time" greyed out because
                // the field it reads was empty. A refusal still puts the box back — the frame that
                // comes then carries a schedule this panel never sent, so the guard does not fire.
                const next = time || DEFAULT_CLOCK;
                setTime(next);
                setSchedule(next);
              }}
            />
          </Tipped>
          <span>run automatically</span>
        </label>
        <Tipped
          id={tipId("dream_schedule_time")}
          text={
            "When the pass starts, on the app's clock — the zone named under clock in Settings, " +
            "not necessarily this machine's. Typing arms nothing on its own; the button beside it " +
            "sends it, so a half-typed hour cannot decide when the model gets called unattended. " +
            "The value shown is the one the running process reported, not the one last typed."
          }
        >
          <input
            type="time"
            value={time}
            step={300}
            aria-label="what time to consolidate"
            disabled={!online || !automatic}
            onChange={(event) => setTime(event.target.value)}
          />
        </Tipped>
        {/*
          A separate apply rather than on-change: a time typed a digit at a time would otherwise
          re-arm the clock on every keystroke, and the clock is the thing that decides when the
          model gets called unattended.
        */}
        <Tipped
          id={tipId("dream_schedule_apply")}
          place="below-left"
          text={
            "Sends the typed time and waits for the process to report what it adopted. Greyed " +
            "until the box actually differs from the reported value, so this panel cannot claim a " +
            "time the process never agreed to. The line underneath states the next run from the " +
            "adopted value, not from the box."
          }
        >
          <button
            type="button"
            disabled={!online || !automatic || !pending || time === ""}
            onClick={() => setSchedule(time)}
          >
            set time
          </button>
        </Tipped>
      </div>

      <label className="dream-schedule-catchup">
        <Tipped
          id={tipId("dream_schedule_catchup")}
          text={
            "What happens to an hour this machine was asleep or switched off for. Ticked, the next " +
            "launch makes that run up once, through the same idle-only gate as a scheduled one — " +
            "it waits for idle rather than starting the moment the window opens. Left alone, a " +
            "missed run stays missed. This is read at startup, so changing it changes the next " +
            "launch, not tonight."
          }
        >
          <input
            type="checkbox"
            aria-label="make up a missed run at startup"
            checked={dream.catchUp}
            disabled={!online}
            onChange={(event) => onPatch({ dream: { catch_up: event.target.checked } })}
          />
        </Tipped>
        <span>make up a missed run at startup</span>
      </label>

      {/*
        Three sentences, each stating one fact and nothing else. They cannot be merged into
        "armed for 03:30" because the hour and the switch are different settings with different
        consequences: a pass that is switched off with an hour set has an hour that will never
        arrive, and a panel that said "next run 03:30" about it would be describing a model call
        that is not going to happen.
      */}
      <p className="dream-note">
        {automatic
          ? `At ${schedule}${dream.nextRunAt ? `, next run ${dream.nextRunAt}` : ""}. `
          : "No automatic run — it consolidates when you ask. "}
        {dream.state === "off"
          ? "Dream mode is switched off, so that hour will not arrive; the switch is in the settings panel and needs a restart. "
          : ""}
        {dream.catchUp
          ? "If this machine was off or asleep at that hour, the next launch makes that run up once, through the same idle-only gate."
          : "A run this machine missed stays missed. This one takes effect at the next launch — by the time you can change it, tonight has already been decided."}
      </p>
    </div>
  );
}
