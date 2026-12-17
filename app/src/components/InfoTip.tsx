/**
 * The info bubble every control in this window carries.
 *
 * One component, because "don't forget any" is only enforceable if there is one thing to point at.
 * Every button, switch, picker and text box in the main window and in every panel is wrapped in a
 * `Tipped`, and a test over the rendered markup of each panel asserts that every control names a
 * bubble that exists in the same document — so a control added tomorrow without a sentence fails a
 * test instead of shipping silent.
 *
 * **The bubble is always in the document, and CSS decides whether it is painted.** That is a
 * deliberate trade: a bubble built by positioning a floating layer in JavaScript would not exist in
 * the markup at all until a mouse moved, so nothing could assert it was there, and it would need a
 * WebView2 version on the tester's machine that nobody has measured. Here the text is in the tree on
 * every render, which is also what puts it in the accessibility tree — see the opacity note below.
 *
 * **Opacity, never `visibility: hidden` or `display: none`.** A hidden subtree is left out of the
 * accessible description computation, so a bubble that only appears by becoming visible would be a
 * description a screen reader never reads. `opacity: 0` is invisible to the eye and still text.
 *
 * **`aria-describedby`, and never text inside the control itself.** A sentence placed inside a
 * `<button>` becomes part of that button's accessible name, so the button would announce itself as
 * "save — because this writes to settings.json and the next launch reads it". The bubble is a
 * sibling, and the control points at it by id.
 *
 * **Which side it opens on is measured, not just asked for.** A call site names the side it wants,
 * and `Tipped` turns that into its left-growing twin when the bubble would otherwise end past the
 * right edge of the window — see `placeFor` below. That is not a nicety: an invisible bubble still
 * takes part in layout, and one that ends past the edge widens the whole window sideways with nobody
 * hovering (ADR-079).
 *
 * **The window is not the only box a bubble can fall out of.** Every drawer is a scroll container
 * (`overflow-y: auto`), and a scroll container clips what hangs past it. Measured 2026-10-22 in the
 * running window: the tools panel's `use this` bubble ran from x 1155 to x 1398 while the panel's own
 * box starts at x 1303, so 148 px of the sentence — more than half of it — was never painted, and the
 * transcript showed through the gap. The same measurement found the `jobs` and `skills` refresh
 * bubbles 162 px out of their drawer, the `skill form` submit bubble 144 px out, the memory panel's
 * `remember` bubble 57 px out, and settings rows near the bottom of that drawer losing 15 to 158 px of
 * their sentence below the fold. So the side is decided against the box that clips the control, not
 * only against the window: `sideFor` flips a bubble to the other side of its control when the side it
 * was asked for is cut off and the other one fits, and `shiftFor` slides it sideways when it hangs out
 * of a box it cannot leave. Both are arithmetic over a measured box, and both are tested as
 * arithmetic; the box itself is found by `clipBox`.
 */

import {
  cloneElement,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactElement,
  type RefObject,
} from "react";

/**
 * Where the bubble sits relative to the control it describes.
 *
 * The author of a call site picks this, and only because the answer is a fact about that control's
 * place in the window rather than something CSS can infer: a chip in the top bar has no room above
 * it, and a button in the composer has none below. "Left" means the bubble grows leftwards from the
 * control's right edge, which is what a control near the right edge of the window needs.
 *
 * The word is a **request**, and the two halves of it are treated differently.
 *
 * Which way the bubble grows is the half the call site knows for certain — it is a fact about which end
 * of the control sits near the edge — so `Tipped` only ever adds a left-growing flip and never removes
 * one: a `-left` request stands whatever the window has grown to since.
 *
 * Which side of the control it sits on is the half nobody at the call site can know, because inside a
 * drawer it depends on where that drawer happens to be scrolled. `sideFor` re-measures that half against
 * the box that clips the control, and a flip there keeps the growth direction: `below-left` becomes
 * `above-left`, never `above`.
 */
export type TipPlace = "below" | "below-left" | "above" | "above-left";

/**
 * The placement decision, with the measuring left to the caller.
 *
 * `hostLeft` is the control's left edge and `bubbleWidth` its bubble's width, both in viewport
 * coordinates, and `viewportWidth` is the window's client width. A `below`/`above` bubble is
 * anchored at the control's left edge, so its right edge is `hostLeft + bubbleWidth`; past the
 * window's edge that is a scrollbar across the whole application, because the bubble is hidden by
 * opacity and not by `visibility` and so takes part in layout even when nothing is painted.
 *
 * Exported for `InfoTip.test.tsx` because the window can only measure the outcome at whatever width
 * it happens to be at, and the table the outcome is derived from is worth testing on its own.
 */
export function placeFor(
  requested: TipPlace,
  bubbleWidth: number,
  hostLeft: number,
  viewportWidth: number,
): TipPlace {
  // A bubble that has never been laid out — inside a drawer that is closed, or in a test that renders
  // to a string — has no width to decide with, and the request is the only honest answer.
  if (bubbleWidth <= 0 || viewportWidth <= 0) return requested;
  // The one direction the measurement never travels: a call site that said "left" said it because it
  // knew something, and a window that has grown since is not entitled to un-know it.
  if (requested === "below-left" || requested === "above-left") return requested;
  if (hostLeft + bubbleWidth <= viewportWidth) return requested;
  return requested === "below" ? "below-left" : "above-left";
}

/** The gap between a control and its bubble, which `styles/theme.css` writes as `calc(100% + 8px)`. */
const TIP_GAP = 8;

/**
 * Which side of its control the bubble belongs on, once the box that clips it is taken into account.
 *
 * `hostTop` and `hostBottom` are the control's own edges and `boxTop`/`boxBottom` the visible region of
 * the box that clips it — a drawer with `overflow-y: auto`, or the window for a control nothing clips.
 * A call site picks `below` or `above` for a reason that holds in the window (a chip in the top bar has
 * nothing above it, a button in the composer has nothing below) and cannot hold inside a drawer, where
 * the same control has no room below today and room below after one wheel notch.
 *
 * The flip only happens when the side it asks for is cut off **and** the other side fits; a bubble that
 * fits on neither side stays where it was asked, because moving it to a side that is also cut off trades
 * an unreadable sentence for a different unreadable sentence. And it never changes which way the bubble
 * grows — that half belongs to the call site.
 *
 * Exported for `InfoTip.test.tsx` for the same reason as `placeFor`: the window can only be scrolled to
 * one place at a time, and the table the outcome is derived from is worth testing on its own.
 */
export function sideFor(
  requested: TipPlace,
  bubbleHeight: number,
  hostTop: number,
  hostBottom: number,
  boxTop: number,
  boxBottom: number,
): TipPlace {
  if (bubbleHeight <= 0 || boxBottom <= boxTop) return requested;
  const roomBelow = hostBottom + TIP_GAP + bubbleHeight <= boxBottom;
  const roomAbove = hostTop - TIP_GAP - bubbleHeight >= boxTop;
  if (requested === "below" || requested === "below-left") {
    if (roomBelow || !roomAbove) return requested;
    return requested === "below" ? "above" : "above-left";
  }
  if (roomAbove || !roomBelow) return requested;
  return requested === "above" ? "below" : "below-left";
}

/**
 * How far a bubble has to slide sideways to stay inside the box that clips it, in CSS pixels.
 *
 * `bubbleLeft` is where the side the bubble grows on puts its left edge — `hostRight - width` for a
 * left-growing bubble and `hostLeft` for the rest — and `boxLeft`/`boxRight` are the visible edges of
 * the clipping box. Zero means it already fits. A positive answer pushes the bubble in from the left
 * and a negative one pulls it back from the right.
 *
 * When the box is narrower than the bubble both edges cannot be satisfied at once, and the left one
 * wins: the first word of a sentence is the part a person is reading, and a bubble whose tail is cut
 * still says what it was sent to say.
 */
export function shiftFor(
  bubbleLeft: number,
  bubbleWidth: number,
  boxLeft: number,
  boxRight: number,
): number {
  if (bubbleWidth <= 0 || boxRight <= boxLeft) return 0;
  if (bubbleLeft < boxLeft) return boxLeft - bubbleLeft;
  const past = bubbleLeft + bubbleWidth - boxRight;
  return past > 0 ? -past : 0;
}

/** The visible region of the nearest ancestor that clips, or the window when nothing does. */
function clipBox(hostElement: HTMLElement): { left: number; right: number; top: number; bottom: number } {
  let box: HTMLElement | null = hostElement.parentElement;
  while (box !== null && box !== document.documentElement) {
    const style = getComputedStyle(box);
    // `overflow-y: auto` computes `overflow-x` to `auto` as well, which is why a drawer that only ever
    // scrolls vertically still clips a bubble sideways — the case this whole function exists for.
    if (style.overflowX !== "visible" || style.overflowY !== "visible") {
      const rect = box.getBoundingClientRect();
      // Clipping happens at the padding box, so the border widths are the only thing to take off.
      return {
        left: rect.left + (parseFloat(style.borderLeftWidth) || 0),
        right: rect.right - (parseFloat(style.borderRightWidth) || 0),
        top: rect.top + (parseFloat(style.borderTopWidth) || 0),
        bottom: rect.bottom - (parseFloat(style.borderBottomWidth) || 0),
      };
    }
    box = box.parentElement;
  }
  const doc = document.documentElement;
  return { left: 0, right: doc.clientWidth, top: 0, bottom: doc.clientHeight };
}

/**
 * The placement of one bubble, measured against the box that clips it.
 *
 * `host` is the element the bubble hangs off — the `tipwrap` span for every wrapped control, and the
 * settings row itself for a row's own sentence, which CSS reveals off the row rather than off a control
 * 16 px wide. Both carry their bubble as a direct child, which is what `:scope > .tip` means here: a
 * control wrapped inside a wrapped control must not have its position decided by its ancestor's box.
 *
 * The answer is `{ place, shift }`: which side and which way it grows, and how far it has to slide to
 * stay inside. Re-decided after every render and on every resize, pointer arrival and focus, for the
 * reasons `Tipped` used to spell out and still does.
 */
export function useTipPlacement(
  host: RefObject<HTMLElement | null>,
  requested: TipPlace,
): { place: TipPlace; shift: number } {
  const [answer, setAnswer] = useState<{ place: TipPlace; shift: number }>({ place: requested, shift: 0 });

  const decide = () => {
    const hostElement = host.current;
    const bubble = hostElement === null ? null : hostElement.querySelector(":scope > .tip");
    if (hostElement === null || bubble === null) return;
    const hostRect = hostElement.getBoundingClientRect();
    const bubbleRect = bubble.getBoundingClientRect();
    const box = clipBox(hostElement);
    const place = sideFor(
      placeFor(requested, bubbleRect.width, hostRect.left, document.documentElement.clientWidth),
      bubbleRect.height,
      hostRect.top,
      hostRect.bottom,
      box.top,
      box.bottom,
    );
    const bubbleLeft = place.endsWith("-left") ? hostRect.right - bubbleRect.width : hostRect.left;
    setAnswer((previous) => {
      const shift = shiftFor(bubbleLeft, bubbleRect.width, box.left, box.right);
      return previous.place === place && previous.shift === shift ? previous : { place, shift };
    });
  };

  // `useLayoutEffect` where a document exists, so the flip is settled before the first paint and the
  // window never shows the scrollbar this fix exists to prevent for one frame. The test setup renders
  // to a string, where React warns that a layout effect cannot run at all — the same `typeof window`
  // question `lib/connection.ts` asks for the same reason.
  const usePlacementEffect = typeof window === "undefined" ? useEffect : useLayoutEffect;

  // Re-decide after every render. Most of the ways this window moves a control without anyone
  // touching it go through a render — the rate and latency chips arrive with the first health poll and
  // push everything after them rightwards, a chip's label grows a count, a drawer fills with rows — and
  // each is a moment when a bubble that fitted stops fitting. The state bails out when the answer has
  // not changed, so a render that moves nothing costs two rectangles.
  usePlacementEffect(decide);

  // ...and the ways it moves without a render: the window itself resizing, and a hand arriving at a
  // control no re-render was done for. The second is what keeps the answer honest at the moment the
  // bubble is painted, whatever shifted underneath it since the last one — including a drawer scrolled
  // between one hover and the next, which is the case `sideFor` exists for.
  //
  // And the case that only a scroll listener reaches: a sentence painted under a pointer that never
  // moved while the drawer scrolled underneath it. That listener is installed while the pointer or the
  // caret is on the control and removed when they leave, which is what keeps the cost bounded — a
  // drawer can hold two hundred rows, and a scroll listener per row for the life of the page is a cost
  // this window has not measured. Scroll events do not bubble, so this is a capture-phase listener on
  // the window: it sees a drawer's scroll without this hook ever naming the drawer. One re-decision per
  // frame, however many events the frame carries.
  usePlacementEffect(() => {
    const hostElement = host.current;
    if (hostElement === null) return;
    let frame = 0;
    const decideSoon = () => {
      if (frame !== 0) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        decide();
      });
    };
    let watching = false;
    const watchScroll = () => {
      if (watching) return;
      watching = true;
      window.addEventListener("scroll", decideSoon, { capture: true, passive: true });
    };
    const stopWatching = () => {
      if (!watching) return;
      watching = false;
      window.removeEventListener("scroll", decideSoon, { capture: true });
      if (frame !== 0) {
        cancelAnimationFrame(frame);
        frame = 0;
      }
    };
    const onArrive = () => {
      decide();
      watchScroll();
    };
    window.addEventListener("resize", decide);
    hostElement.addEventListener("pointerenter", onArrive);
    hostElement.addEventListener("focusin", onArrive);
    hostElement.addEventListener("pointerleave", stopWatching);
    hostElement.addEventListener("focusout", stopWatching);
    return () => {
      window.removeEventListener("resize", decide);
      hostElement.removeEventListener("pointerenter", onArrive);
      hostElement.removeEventListener("focusin", onArrive);
      hostElement.removeEventListener("pointerleave", stopWatching);
      hostElement.removeEventListener("focusout", stopWatching);
      stopWatching();
    };
    // Installed once per control, not per render: `decide` closes over `requested`, which is a literal
    // at every call site, and over refs, whose identity never changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return answer;
}

/**
 * An id the markup can point at, from a path or a control name.
 *
 * A name that needs no cleaning gets exactly the id it has always had, because the stylesheet and the
 * probes name those ids literally (`#tip_chip_settings`, `tip_composer_input`) and a scheme that
 * rewrites them would break rules that have nothing to do with this function.
 *
 * A name that does need cleaning gets the cleaned form *plus a digest of the original*. The cleaning
 * alone is not one-to-one: `web.search` and `web_search` both flatten to `web_search`, and the names
 * that reach here are not all literals in this file — `mcp_${name}_bring_back` and
 * `mcp_registry_${hit.registry_name}_use` interpolate a server name that a person typed or a registry
 * published. Two servers whose names differ only in punctuation would then emit two tooltips with the
 * same `id`, and the second control's `aria-describedby` would read the first control's sentence. The
 * render audit cannot see it: it collects tooltip ids into a set, so a duplicated id still "resolves".
 */
export function tipId(key: string): string {
  const flat = key.replace(/[^A-Za-z0-9_-]/g, "_");
  // The empty name is a call-site mistake, but it is one that would otherwise produce `tip_` for
  // every control that made it, which is the exact failure this function exists to prevent.
  if (flat === key && flat !== "") return `tip_${flat}`;
  // FNV-1a, 32 bits, written in base 36. Not a security hash: it only has to separate the handful of
  // names that are alive in one document at a time.
  let digest = 0x811c_9dc5;
  for (let i = 0; i < key.length; i += 1) {
    digest = Math.imul(digest ^ key.charCodeAt(i), 0x0100_0193) >>> 0;
  }
  return `tip_${flat}-${digest.toString(36)}`;
}

/**
 * The bubble itself. Rendered next to its control, never inside it.
 *
 * `text` is the sentence. It is plain text on purpose: a bubble that could carry markup is a bubble
 * that will eventually carry a link, and a link inside a hover-only element is unreachable — the
 * element disappears the moment the pointer leaves the control. Anything worth clicking belongs in
 * the panel, not in a tip.
 *
 * `shift` is how far the bubble has to slide sideways to stay inside the box that clips it, from
 * `shiftFor`. It is a transform and not a `left`, because the side it grows from is what the call site
 * and `placeFor` agreed on and a transform leaves that alone — and a transform does not add to the
 * document's scrollable width, which is the thing ADR-079 is about.
 */
export function InfoTip({
  id,
  text,
  place,
  shift = 0,
}: {
  id: string;
  text: string;
  place?: TipPlace;
  shift?: number;
}) {
  return (
    <span
      className="tip"
      role="tooltip"
      id={id}
      data-place={place ?? "below"}
      style={shift === 0 ? undefined : { transform: `translateX(${Math.round(shift)}px)` }}
      /* Not `aria-hidden`: the whole point is that this text is read, by a screen reader through
         `aria-describedby` as well as by an eye on hover. */
    >
      {text}
    </span>
  );
}

/**
 * Wrap one control in the thing a bubble hangs off, and point the control at the bubble.
 *
 * `cloneElement` is what keeps this un-forgettable: the caller writes the sentence and nothing else,
 * and cannot render a wrapped control that fails to reference its own bubble. An existing
 * `aria-describedby` is kept and extended rather than replaced — a control that already names a
 * problem (a settings row's warning, say) keeps saying it.
 */
export function Tipped({
  id,
  text,
  place,
  className,
  children,
}: {
  /** Must be unique in the document. `tipId()` derives it from the control's own name or path. */
  id: string;
  text: string;
  place?: TipPlace;
  /** For a control that is itself a flex child and needs the wrapper to inherit its class. */
  className?: string;
  children: ReactElement;
}) {
  // The cast is about the type, not about the value: `cloneElement` is generic over the child's own
  // props, and the one prop this component ever touches is `aria-describedby`, which every HTML
  // element accepts. Widening to a record is what lets the call stay one line at every call site.
  const element = children as ReactElement<Record<string, unknown>>;
  const existing = element.props["aria-describedby"];
  const described = cloneElement(element, {
    "aria-describedby":
      typeof existing === "string" && existing.length > 0 ? `${existing} ${id}` : id,
  });

  const requested = place ?? "below";
  const host = useRef<HTMLSpanElement | null>(null);
  const { place: effective, shift } = useTipPlacement(host, requested);

  return (
    <span ref={host} className={className ? `tipwrap ${className}` : "tipwrap"} data-place={effective}>
      {described}
      <InfoTip id={id} text={text} place={effective} shift={shift} />
    </span>
  );
}
