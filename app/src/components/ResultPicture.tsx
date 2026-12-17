import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import type { ToolImage } from "../lib/protocol";

/**
 * The pictures a tool produced, drawn wherever the surface holding them decided they belong: inside
 * the answer of the turn that took them (ADR-074), or under the row for the call when that turn has
 * no answer box on screen (ADR-070).
 *
 * Since ADR-099 this also paints the pictures an *answer's own text* points at. They arrive as the
 * same `ToolImage` bytes — no path, same ceilings, same checks — and the only thing that differs is
 * `origin`, which decides who the caption says produced them.
 *
 * Three things this file has to get right, in order of how badly they would go wrong:
 *
 * * **The bytes are untrusted.** They came from a third-party subprocess. The only thing done to
 *   them is putting them in an `<img src>`, and the mime type is checked against a list of image
 *   types first — a server that answers `text/html` gets a sentence, not a frame. An `<img>` is
 *   also the one element that cannot run what it loads: a browser does not execute script inside an
 *   SVG reached through `<img>`, which is why `image/svg+xml` is on the list and raw markup never
 *   is.
 * * **A picture is not a layout.** The row is one line in a list whose height is capped on purpose
 *   (see the measurement in `.tool-activity`), so the thumbnail is small and the full-size view is
 *   portalled to `document.body` rather than grown inside the list. Growing it in place would have
 *   to escape a scroll container, and whether `position: fixed` escapes one depends on properties
 *   no ancestor happens to have *today*.
 * * **Nothing here reaches the model.** These bytes are the person's copy. The engine was given a
 *   sentence about the picture, and this is where that sentence stops being the whole story.
 */

/**
 * Image types this page will paint.
 *
 * `svg+xml` is here because a chart the model drew arrives that way, and because the sandbox a
 * browser puts around an SVG loaded through `<img>` is what makes that safe. Everything else — a
 * `text/*` or an application type wearing an image's slot — is reported instead of loaded.
 */
const PAINTABLE = new Set([
  "image/png",
  "image/jpeg",
  "image/jpg",
  "image/gif",
  "image/webp",
  "image/avif",
  "image/svg+xml",
]);

/**
 * The longest edge kept when a picture is resampled before display.
 *
 * A 4K screenshot is 3840×2160, which is ~33 MB of pixels sitting in the compositor for a box at
 * most ~1200 CSS pixels wide. 2400 is that box on a 2× display, so the enlarged view is still
 * matched to the screen and the memory is a quarter of what it was.
 */
const MAX_EDGE = 2400;

/** Only the types a canvas can re-encode. An SVG is scaled by the browser, not by us. */
const RESAMPLABLE = new Set(["image/png", "image/jpeg", "image/jpg", "image/webp"]);

/**
 * The `src`, or `null` when this type is not one this page paints.
 *
 * The prefix is added here rather than stored in the row, so a value that arrived already carrying
 * a scheme can never be the one the browser reads: `data:` is prepended to the base64 and nothing
 * else, and the mime is one from the checked list.
 */
function paintSrc(image: ToolImage): string | null {
  const mime = (image.mime ?? "").toLowerCase();
  if (!PAINTABLE.has(mime)) return null;
  return `data:${mime};base64,${image.data}`;
}

function humanSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/**
 * Where a picture came from, which is the difference between two sentences that would otherwise be
 * lies.
 *
 * A tool's picture is one the assistant was *told* about and never shown. A picture the answer points
 * at (ADR-099) is one the assistant *wrote a path for* — it produced the file with a shell command and
 * named it in its reply, and it was never shown those bytes either. Saying "the tool returned this"
 * about a chart the reply itself pointed at would attribute the picture to a call that never happened.
 */
export type PictureOrigin = { kind: "tool"; tool: string } | { kind: "answer" };

/** The three places the origin shows up in words. One table, so they cannot drift apart. */
function originWords(origin: PictureOrigin): {
  who: string;
  label: string;
  alt: string;
  note: string;
} {
  return origin.kind === "tool"
    ? {
        who: origin.tool,
        label: `the picture ${origin.tool} returned`,
        alt: `${origin.tool} returned a picture`,
        note: "the assistant was not shown this picture, only told one was returned",
      }
    : {
        who: "in the answer",
        label: "the picture this answer points at",
        alt: "the answer points at this picture",
        note: "the assistant wrote this path; it was never shown the picture",
      };
}

/**
 * What the full-size view says under the picture.
 *
 * A hover bubble is the wrong place for this sentence: the activity list is a bounded scroll box, and
 * a `.tip` absolutely positioned inside one is clipped by that box. So the fact that matters is
 * printed where the person is already looking, and it is a function rather than JSX so the sentence
 * has a test — the enlarged view itself is React state a static render cannot reach.
 */
export function viewCaption(
  origin: PictureOrigin,
  sizeBytes: number,
  natural: { w: number; h: number } | null,
): string {
  const words = originWords(origin);
  const parts = [
    words.who,
    sizeBytes ? humanSize(sizeBytes) : "",
    natural && natural.w > 0 ? `${natural.w}×${natural.h}` : "",
  ].filter(Boolean);
  return `${parts.join(" · ")} — ${words.note} · click or press Escape to close`;
}

const SAVE_EXTENSIONS: Record<string, string> = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/jpg": "jpg",
  "image/gif": "gif",
  "image/webp": "webp",
  "image/avif": "avif",
  "image/svg+xml": "svg",
};

/**
 * The name the save dialog's box starts with (ADR-191): who made the picture, its place in
 * the strip, and the extension of its own type — `chart-2.png`, `answer-1.svg`.
 *
 * A suggestion, and the word carries its whole weight: the person types over it, the dialog
 * decides the place, and the sidecar strips any directory out of even this name before the
 * dialog opens (`ospick._safe_filename`, pinned at its own door). The tool's own name is
 * folded to name-safe characters HERE so the prefill reads like a file, not like a server
 * id — the backend strips anyway; this is the courtesy, that is the guard.
 *
 * A function rather than inline for `viewCaption`'s reason exactly: the enlarged view is
 * React state a static render cannot reach, so the one part of the save row that carries a
 * claim — this name, for these bytes — has to be testable on its own.
 */
export function suggestedName(
  image: ToolImage,
  origin: PictureOrigin,
  index: number,
): string {
  const ext = SAVE_EXTENSIONS[(image.mime ?? "").toLowerCase()] ?? "png";
  const who =
    origin.kind === "tool"
      ? origin.tool.replace(/[^A-Za-z0-9_-]+/g, "-").toLowerCase()
      : "answer";
  return `${who || "picture"}-${index + 1}.${ext}`;
}

interface PictureProps {
  image: ToolImage;
  src: string;
  /** Where it came from, so a screenshot of nothing says whose it was. */
  origin: PictureOrigin;
  /** The name the save dialog will start with (ADR-191). */
  suggested: string;
  /**
   * Asks the sidecar to raise the "save as" dialog for THIS picture (ADR-191). Absent means
   * no button: a surface that has not wired the save shows the picture and nothing more,
   * rather than a button whose press could only fail.
   */
  onSave?: (data: string, suggested: string) => void;
}

function Picture({ image, src, origin, suggested, onSave }: PictureProps) {
  const words = originWords(origin);
  const [shown, setShown] = useState(src);
  const [enlarged, setEnlarged] = useState(false);
  const [natural, setNatural] = useState<{ w: number; h: number } | null>(null);

  useEffect(() => {
    if (!enlarged) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setEnlarged(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [enlarged]);

  function resample(loaded: HTMLImageElement): void {
    // Worth doing once, and only for a bitmap this browser will let us re-encode. `drawImage` on an
    // SVG works, but `toDataURL` on a canvas that has held one is not something to rely on across
    // browsers — and an SVG is scaled by the browser anyway, at whatever size the box asks for.
    const mime = (image.mime ?? "").toLowerCase();
    if (!RESAMPLABLE.has(mime)) return;
    const longEdge = Math.max(loaded.naturalWidth, loaded.naturalHeight);
    if (longEdge <= MAX_EDGE) return;
    const scale = MAX_EDGE / longEdge;
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(loaded.naturalWidth * scale);
    canvas.height = Math.round(loaded.naturalHeight * scale);
    const context = canvas.getContext("2d");
    if (context === null) return;
    context.drawImage(loaded, 0, 0, canvas.width, canvas.height);
    try {
      // `toDataURL` throws on a canvas this browser will not export, and jsdom has no canvas at
      // all. Either way the original `src` stays: a picture shown too large is a worse problem
      // than a picture that was never resampled.
      const resampled = canvas.toDataURL("image/png");
      if (resampled.startsWith("data:image/png;base64,")) setShown(resampled);
    } catch {
      /* keep the original */
    }
  }

  return (
    <>
      <button
        type="button"
        className="result-picture"
        onClick={() => setEnlarged(true)}
        aria-label={`enlarge ${words.label}`}
      >
        <img
          src={shown}
          alt={words.alt}
          loading="lazy"
          onLoad={(event) => {
            const loaded = event.currentTarget;
            setNatural({ w: loaded.naturalWidth, h: loaded.naturalHeight });
            resample(loaded);
          }}
        />
      </button>
      {enlarged
        ? createPortal(
            <div
              className="result-picture-view"
              role="dialog"
              aria-label={`${words.label}, at full size`}
              onClick={() => setEnlarged(false)}
            >
              <img src={shown} alt={words.alt} />
              {onSave ? (
                <button
                  type="button"
                  className="result-picture-save"
                  aria-label="save a copy of this picture — a dialog will ask for a name and a place"
                  onClick={(event) => {
                    // Every other click inside this view closes it; this one must NOT,
                    // because the native dialog it raises sits on top of the view and the
                    // person may want to save another picture after it without enlarging
                    // again (ADR-191).
                    event.stopPropagation();
                    onSave(image.data, suggested);
                  }}
                >
                  save…
                </button>
              ) : null}
              <span className="result-picture-caption">
                {viewCaption(origin, image.size_bytes, natural)}
              </span>
            </div>,
            document.body,
          )
        : null}
    </>
  );
}

/**
 * The pictures of one call — or of one answer (ADR-099) — and a sentence for any of them this page
 * will not paint.
 *
 * The refusal is said rather than left out: a server that returned something with an image's shape
 * and a type this page does not load is a fact about the server, and silence here reads as "there
 * was nothing to show".
 */
export function ResultPictureStrip({
  images,
  origin,
  onSavePicture,
}: {
  images: ToolImage[];
  origin: PictureOrigin;
  /**
   * Handed down to every picture in the strip (ADR-191): the enlarged view's `save…`
   * button asks for it. Absent means the strip paints no button — the host surface has
   * not wired the save route.
   */
  onSavePicture?: (data: string, suggested: string) => void;
}) {
  const who = origin.kind === "tool" ? origin.tool : "answer";
  const entries = images
    .map((image, index) => ({ image, index, src: paintSrc(image) }))
    .filter((entry) => entry.src !== null);
  const refused = images
    .map((image) => (image.mime ?? "").toLowerCase())
    .filter((mime) => !PAINTABLE.has(mime));
  if (entries.length === 0 && refused.length === 0) return null;
  return (
    <span className="result-pictures" data-count={images.length}>
      {entries.map((entry) => (
        <Picture
          key={`${who}_${entry.index}`}
          image={entry.image}
          src={entry.src as string}
          origin={origin}
          suggested={suggestedName(entry.image, origin, entry.index)}
          onSave={onSavePicture}
        />
      ))}
      {refused.length > 0 ? (
        <span className="result-picture-refused">
          {refused.length} returned {refused.join(", ")} — not a picture type this page loads
        </span>
      ) : null}
    </span>
  );
}
