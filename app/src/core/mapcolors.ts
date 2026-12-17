/**
 * The map's colour law, in one place so the scene and the legend cannot drift (ADR-180).
 * ADR-177 taught this shape by measurement — the legend swatch's computed CSS carried the
 * very HSL stops `mapscene.ts` painted its balls with — and this row moves the law from a
 * continuous distance grade to DISCRETE community steps, so the module moves with it.
 *
 * The person's ruling, verbatim: "ok let's go for cluster color and not the cosine distance
 * we'll stay in the rainbows color but steps will be define from the number of cluster
 * identied." So the ladder is exactly 177's — hue walked DOWNWARD from 275° (violet) to 0°
 * (red), saturation 0.72, lightness 0.50 → 0.40, the endpoints and the arithmetic the ADR-177
 * row measured — indexed by the COMMUNITY the backend's clustering found instead of by the
 * distance: with K communities, `t = community / (K - 1)`, so the number of steps is the
 * clustering's own count and nobody invented a palette size. The backend numbers communities
 * BY SIZE (id 0 is the largest), which puts the biggest galaxy at violet and reddens toward
 * the smallest — the direction 176/177's legend words already carried, kept.
 *
 * `K = 1` has no span to walk, so its one galaxy wears the ladder's first stop (violet, t=0).
 * Community `-1` — the noise, the files the clustering found semantic-free — is GREY:
 * saturation 0, lightness 0.55, the one honest colour for "no galaxy", visible on the dark
 * sky without pretending to a hue. When the partition never ran at all the backend sends
 * every node as `-1`, and this law draws the honest result: a grey field, no palette.
 *
 * The `distance` the wire still carries (ADR-176) paints NOTHING since this row — the tooltip
 * prints it as a frame fact and the scene reads it no more. The `mapscene.ts` header and the
 * backend's `rag/map.py` docstring carry why the number stays on the wire anyway.
 */

/** An HSL triple in THREE's units — h, s, l all 0..1. Both consumers format from here: the
 *  scene hands the triple to `THREE.Color.setHSL`, the legend renders it as CSS `hsl()`, and
 *  neither holds a colour of its own. */
export interface StarColour {
  h: number;
  s: number;
  l: number;
}

/** 275° in turns — ADR-177's violet end, measured in that row and kept as this row's first
 *  step. (275/360 ≈ 0.764; the old scene spelled the constant 0.764 and the ladder measured
 *  identical stops either way — the exact quotient keeps the legend's CSS exact.) */
const VIOLET = 275 / 360;

/** Colour for one star's community id, over a partition of `communityCount` communities.
 *  Negative ids (the noise, and every node when no partition ran) answer grey. */
export function communityColour(community: number, communityCount: number): StarColour {
  if (community < 0) return { h: VIOLET, s: 0, l: 0.55 };
  const t = communityCount > 1 ? community / (communityCount - 1) : 0;
  return { h: VIOLET * (1 - t), s: 0.72, l: 0.5 - 0.1 * t };
}

/** The same triple as a CSS colour string, for the legend's swatches — so the dot beside the
 *  words is literally the formula the stars were painted with, and a probe that reads the
 *  dot's computed `background-color` is reading the law itself (177's witness, moved). */
export function colourCss(colour: StarColour): string {
  return `hsl(${(colour.h * 360).toFixed(1)} ${(colour.s * 100).toFixed(0)}% ${(colour.l * 100).toFixed(0)}%)`;
}
