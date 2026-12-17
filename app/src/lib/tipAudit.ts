/**
 * The gate behind "no control is left without a bubble".
 *
 * A bubble is not a decoration here: it is where the *why* of a control lives — what the setting is
 * for, what happens when it is switched, what it does not do. Prose of that kind is exactly what a
 * refactor drops, because dropping it breaks nothing that a type check can see. So the check is made
 * on the rendered page rather than on the source: every control in the markup must name, in its
 * `aria-describedby`, an id that a `role="tooltip"` element in the same render actually carries.
 *
 * That single rule covers both ways a bubble goes missing — the control was never wrapped, and the
 * control was wrapped but the wrapper failed to attach the description (a `Tipped` around something
 * that is not a single element). It also refuses a bubble that was rendered but orphaned, which is the
 * state a duplicated or mistyped id produces.
 *
 * Known limits, stated because a gate that quietly misses cases is worse than none:
 *
 * * It reads the markup React emitted, so it is only as wide as the state the test rendered. A
 *   control that appears only in a state no test builds is not covered — the same limit every
 *   render test has, and the reason the audit sits inside the panel tests rather than beside them.
 * * It matches tags, so an attribute value containing a literal `>` would confuse it. No control in
 *   this app writes one, and a `>` in a `placeholder` would be a strange thing to do on purpose.
 * * A control may point at other text as well — a hint paragraph, a validation message — and that is
 *   fine. The rule is "one of the ids is a tooltip", not "the only description is the bubble".
 */

/** How many times this render emits each id for a real tooltip. */
function tooltipCounts(html: string): Map<string, number> {
  const counts = new Map<string, number>();
  for (const match of html.matchAll(/<span\b([^>]*)>/g)) {
    const attributes = match[1];
    if (!attributes.includes('role="tooltip"')) continue;
    const id = /\bid="([^"]+)"/.exec(attributes);
    if (id !== null) counts.set(id[1], (counts.get(id[1]) ?? 0) + 1);
  }
  return counts;
}

/** Every tag React emitted for a real tooltip in this render, by id. */
function tooltipIds(html: string): Set<string> {
  return new Set(tooltipCounts(html).keys());
}

/** How a control is named in a failure: the tag, and enough of its attributes to find it in the file. */
function describeControl(tag: string, attributes: string): string {
  const flat = attributes.replace(/\s+/g, " ").trim();
  return `<${tag} ${flat}>`.slice(0, 160);
}

/**
 * The controls in `html` that no tooltip describes.
 *
 * Empty means every button, box, picker and area in the render answers the question of what it does.
 * Non-empty is a list of the offenders, so a failing test says which control to go and wrap rather
 * than only that something is wrong.
 */
export function untippedControls(html: string): string[] {
  const tooltips = tooltipIds(html);
  const missing: string[] = [];
  for (const match of html.matchAll(/<(button|input|select|textarea)\b([^>]*)>/g)) {
    const [, tag, attributes] = match;
    const described = /\baria-describedby="([^"]*)"/.exec(attributes);
    if (described === null) {
      missing.push(describeControl(tag, attributes));
      continue;
    }
    if (!described[1].split(/\s+/).some((id) => tooltips.has(id))) {
      missing.push(`${describeControl(tag, attributes)} — aria-describedby="${described[1]}" names no tooltip`);
    }
  }
  return missing;
}

/**
 * Tooltip ids this render emits more than once.
 *
 * `untippedControls` cannot see this failure at all: it collects the ids into a set, so a control
 * pointing at a duplicated id still "resolves" and the audit stays green. What a duplicate does is
 * quieter and worse than a missing bubble — the second control's `aria-describedby` reads the *first*
 * control's sentence, so the description is not absent, it is about somebody else's row.
 *
 * The ids at risk are the ones interpolated from the backend rather than spelled out in the component:
 * `job_${job.id}_run`, `mcp_${name}_bring_back`, `grant_${grant.tool}_revoke`. Two rows whose
 * interpolated value matches — a store that handed the same id back twice, two servers a person named
 * alike — share one bubble. Empty means every bubble in this render belongs to exactly one control.
 */
export function duplicateTooltipIds(html: string): string[] {
  return [...tooltipCounts(html)]
    .filter(([, count]) => count > 1)
    .map(([id, count]) => `${id} emitted ${count} times`);
}

/**
 * The controls a `<label>` is naming with the WHOLE bubble (E2 law, 2026-11-12 audit).
 *
 * A `<label>` that wraps a control names it from the label's whole subtree — and when the bubble
 * sits inside that label, the bubble's full "why" sentence becomes the control's accessible name.
 * A screen reader then reads one hundred and fifty characters of law every time the box takes
 * focus: the exact failure `InfoTip` exists to prevent, reintroduced by layout. (The audit found
 * this shape on four controls; the check found it on twenty-four across four panels — the shape,
 * not the count, is what the law owns.) A control inside such a label must carry its own
 * `aria-label` (or `aria-labelledby`): in name computation those win over label text, so the
 * visible short name is the name, and the bubble stays where it belongs — the description, via
 * `aria-describedby`, which `Tipped` already attaches.
 *
 * Limits, same family as the file's own: it matches the markup React emitted, so it covers only the
 * states a test renders; labels never nest in this app, and the non-greedy match relies on that;
 * a label whose subtree holds NO tooltip is not flagged — plain label text naming its control is
 * the correct HTML, and nothing here asks for a second name-giving attribute where none is needed.
 */
export function labelStainedControls(html: string): string[] {
  const offenders: string[] = [];
  for (const block of html.matchAll(/<label\b[^>]*>([\s\S]*?)<\/label>/g)) {
    const subtree = block[1];
    if (!subtree.includes('role="tooltip"')) continue;
    for (const control of subtree.matchAll(/<(input|select|textarea)\b([^>]*)>/g)) {
      if (/\baria-(label|labelledby)=/.test(control[2])) continue;
      offenders.push(`${describeControl(control[1], control[2])} — inside a <label> that also holds its bubble, with no aria-label of its own`);
    }
  }
  return offenders;
}

/**
 * The weaker check, for a component a static render cannot reach.
 *
 * `App.tsx` owns its own reducer and opens the socket in an effect, so the states that draw its
 * banners — a turn that failed, a conversation that was closed, help that was opened in a browser —
 * are not states a test can seed. The markup check therefore cannot see those controls at all. What
 * can be checked without mounting the component is the one half of the pairing that is visible in the
 * source: that the control sits inside a `<Tipped>` block.
 *
 * What this cannot see, and what the markup check exists because of: that the wrapper attached the
 * description to the thing it wrapped. A `Tipped` around two children, or around a component that
 * ignores the extra props, produces a bubble in the source and no description on the page. So this is
 * used where nothing better is possible, and never instead of `untippedControls` where that is.
 */
export function untippedControlsInSource(source: string): string[] {
  const missing: string[] = [];
  let depth = 0;
  for (const match of source.matchAll(/<Tipped\b|<\/Tipped>|<(button|input|select|textarea)\b/g)) {
    if (match[0] === "<Tipped") {
      depth += 1;
      continue;
    }
    if (match[0] === "</Tipped>") {
      depth = Math.max(0, depth - 1);
      continue;
    }
    if (depth === 0) {
      const line = source.slice(0, match.index).split("\n").length;
      missing.push(`line ${line}: <${match[1]}> is not inside a <Tipped>`);
    }
  }
  return missing;
}
