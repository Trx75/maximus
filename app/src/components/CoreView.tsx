import { useEffect, useRef } from "react";
import { CORE_STYLES, createCore, type CoreHandle, type CoreStyle } from "../core/scene";
import type { CoreState } from "../state/reducer";
import { InfoTip, tipId } from "./InfoTip";

const PHASE_LABEL: Record<CoreState, string> = {
  booting: "initialising",
  idle: "standing by",
  queued: "waiting for the model",
  thinking: "reasoning",
  writing: "responding",
  executing: "working",
  error: "fault",
  offline: "no link",
};

interface Props {
  coreState: CoreState;
  detail: string;
  coreStyle: CoreStyle;
  onCoreStyle: (style: CoreStyle) => void;
  registerHandle: (handle: CoreHandle | null) => void;
}

/**
 * Owns the canvas and the one control that changes how the canvas looks. State changes are
 * pushed *into* the render loop as targets; the loop never waits on React, and React never
 * waits on the loop.
 *
 * The picker is drawn whether or not the renderer came up. When WebGL is missing the canvas
 * paints nothing at all, and the control that changes the panel's colours is then the only
 * part of the HUD that still does something — hiding it would make the fault harder to notice,
 * not easier.
 */
export function CoreView({ coreState, detail, coreStyle, onCoreStyle, registerHandle }: Props) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const handleRef = useRef<CoreHandle | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;

    let handle: CoreHandle;
    try {
      handle = createCore(canvas, coreStyle);
    } catch (error) {
      // WebGL missing or blocked: the app must still be usable as a plain chat client.
      console.error("core renderer unavailable:", error);
      registerHandle(null);
      return;
    }
    handleRef.current = handle;
    registerHandle(handle);

    const query = window.matchMedia("(prefers-reduced-motion: reduce)");
    const applyMotion = () => handle.setReducedMotion(query.matches);
    applyMotion();
    query.addEventListener("change", applyMotion);

    const observer = new ResizeObserver(() => handle.resize());
    observer.observe(canvas);

    return () => {
      observer.disconnect();
      query.removeEventListener("change", applyMotion);
      handle.dispose();
      handleRef.current = null;
      registerHandle(null);
    };
    // `coreStyle` is deliberately not a dependency: the initial style is handed to the
    // constructor once, and every later change goes through `setStyle` below. Rebuilding the
    // renderer to change a colour would throw away the phase the core is in mid-turn.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [registerHandle]);

  useEffect(() => {
    handleRef.current?.setState(coreState);
  }, [coreState]);

  useEffect(() => {
    handleRef.current?.setStyle(coreStyle);
  }, [coreStyle]);

  const blurb = CORE_STYLES.find((choice) => choice.id === coreStyle)?.blurb ?? "";

  return (
    <section className="core-panel" data-style={coreStyle} aria-label="Maximus core">
      <canvas ref={canvasRef} aria-hidden="true" />
      <div className="core-readout">
        <div className="core-phase" data-phase={coreState}>
          {PHASE_LABEL[coreState]}
        </div>
        <div className="core-detail">{detail}</div>
      </div>
      {/*
        The one control in this window whose bubble is not wrapped around it (see `Tipped`). The
        picker is absolutely positioned in the corner of the core, so a wrapper span would have to
        carry that corner's offsets and the picker's whole look would split across two rules. Here
        the bubble is the picker's next sibling and is anchored to the panel instead; the reveal rule
        for it is in theme.css, keyed on the same `:hover`/`:focus` the wrapper rules use.
      */}
      <select
        className="core-style"
        aria-label="core style"
        aria-describedby={tipId("core_style")}
        value={coreStyle}
        onChange={(event) => onCoreStyle(event.target.value as CoreStyle)}
      >
        {CORE_STYLES.map((choice) => (
          <option key={choice.id} value={choice.id} title={choice.blurb}>
            {choice.label}
          </option>
        ))}
      </select>
      <InfoTip
        id={tipId("core_style")}
        place="below-left"
        text={
          (blurb ? `How the core is drawn: ${blurb}. ` : "How the core is drawn. ") +
          "A preference and nothing else: it changes no setting, sends no command, and is remembered " +
          "in this window alone, so another window on the same machine can look different. What the " +
          "core is doing is not decoration either — the same phase drives the colour of the bar " +
          "chips and the wording under it."
        }
      />
      {/* The phase is also announced politely for screen-reader users. */}
      <p className="sr-only" role="status" aria-live="polite">
        {PHASE_LABEL[coreState]}
        {detail ? ` — ${detail}` : ""}
      </p>
    </section>
  );
}
