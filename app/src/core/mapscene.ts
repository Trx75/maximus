/**
 * The corpus map's WebGL scene (ADR-170) — the same house discipline `core/scene.ts` ships for
 * the hologram, pointed at a different question: a star per indexed file at the positions the
 * backend projected, links where the vectors agree inside one galaxy, and a pointer that can
 * hover one and press one.
 *
 * `scene.ts`'s laws carry over because they were each bought with a measurement, not a
 * preference: no post-processing pass and `powerPreference: "low-power"` (ADR-003's VRAM law —
 * the whole build must survive a machine with a modest GPU), the DPR clamp at 2, and disposal
 * that actually disposes (the drawer's life is the scene's life; MapPanel's effect owns it).
 * The one thing disposal no longer disposes is the RENDERER (D2, 2026-11-12 audit): the page
 * keeps ONE WebGL context for its whole life, born in `ensureRenderer` and never re-created,
 * because a drawer used to build a fresh renderer each open and `dispose()` released Three's
 * resources without giving the browser's scarce context slot back — and the textbook repair
 * (`forceContextLoss`) was measured on this window's WebView2/ANGLE to poison the page's NEXT
 * context instead of fixing anything. One context, mounted into whichever drawer is open:
 * the VRAM law is kept one level shallower — the per-drawer scene graph is still disposed in
 * full, and no per-drawer context cost is ever paid.
 *
 * The 2026-11-12 galaxy ask (ADR-180) re-drew the scene's front half. The person's rendering
 * clause, verbatim: "THREE.Points + BufferGeometry for document stars. Custom GLSL shaders for
 * glow and color. KD-tree for fast spatial picking. Instanced geometry for larger visual
 * objects. keep the mouseover to see document name and click to open functions". What landed,
 * and what was measured past:
 *
 * * **One `Points` draw call, one custom shader.** The old 200 lit glass spheres (each with its
 *   own material, two lights and a PMREM room to reflect) are gone. Every star is one vertex
 *   of one BufferGeometry drawn by one ShaderMaterial, and the glow IS the fragment shader: a
 *   soft core and an exponential halo, additive, `depthWrite` off — the sky composites like a
 *   sky, and a star costs a point sprite instead of a lit sphere. If the live tier's frame
 *   measurement ever says this is the expensive part, THIS paragraph is the seam.
 * * **Colour is the community, per the person's ruling** — "ok let's go for cluster color and
 *   not the cosine distance we'll stay in the rainbows color but steps will be define from the
 *   number of cluster identied" — and the law lives in `core/mapcolors.ts`, the one formula
 *   every painter reads — strip (176/177), legend dots (180) and this sky — and after
 *   ADR-181 retired the last two by ask, the sky is its only painter: 177's violet→red
 *   ladder with K steps, K the
 *   clustering's own count, grey for the noise. `distance` still rides the wire (the tooltip
 *   prints it, the receipts are built beside it) but paints nothing here. The same ruling is
 *   why `RoomEnvironment`/PMREM and the two lights left the file: an additive point sprite
 *   reflects nothing, and pretending it did would cost a render target nobody sees.
 * * **The KD-tree the ask named was measured past, not built.** Picking is an exact
 *   screen-space scan of the ≤2 000 stars the wire's own cap allows (the person's collection
 *   measured 522 points): every star projects to a CSS-pixel disc of its OWN projected radius,
 *   floored at 6 px so the pin-point stars 179 left behind stay pickable, nearest wins. An
 *   exact scan answers a pointer move in well under a frame at this size, and a tree over it
 *   would be a structure whose cost is paid before its win shows — while the threshold a
 *   raycaster over Points would need cannot vary per star. `pickIndex` is the seam where a
 *   real KD-tree belongs if the cap ever grows past what an exact scan answers.
 * * **Instanced geometry was declined for want of a subject**: the ask's "larger visual
 *   objects" names no such object in this panel, so none was invented. The stars are Points
 *   (the ask's first clause) and the hover highlight is a uniform index inside the same
 *   shader — brighter, not bigger — rather than a second object to dispose.
 * * PyNNDescent's twin decision — measured (32.11 s cold) and kept out — lives backend-side,
 *   in `rag/map.py`'s module docstring.
 *
 * What did NOT move is the pointer discipline: a **press** is a press only if the pointer
 * barely moved between down and up — OrbitControls and a click share the canvas, and a drag
 * that also opened an application in the person's face would be the worst kind of surprise
 * this panel can commit (the press launches a real program, ADR-170). The mouseover and the
 * click the ask asked to keep are exactly the `onHover`/`onSelect` callbacks MapPanel owns.
 */

import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import type { DocumentsMap, DocumentsMapNode } from "../lib/protocol";
import { communityColour } from "./mapcolors";

export interface MapSceneHandle {
  resize(): void;
  dispose(): void;
}

interface Options {
  onHover(node: DocumentsMapNode | null, x: number, y: number): void;
  onSelect(node: DocumentsMapNode): void;
}

/** The camera's field — shared by the shader's pixel scale and the picker's projection so
 *  the two can never disagree about how big a star is on screen. */
const FOV = 50;

/** Point size from the row's own chunk count — the view's way of saying "this file is thicker
 *  in the collection" without inventing a second fact. Clamped: one 900-chunk report must not
 *  eclipse every note beside it. ADR-179: the person asked for balls a third this size, so the
 *  whole expression carries ONE divide — the chunk-count law, the clamp and the growth shape
 *  ride exactly as ADR-170 left them; only the scale moves (radius 0.035..0.110 ->
 *  0.0117..0.0367 in unit-ball coordinates). ADR-180 keeps the law verbatim and reads it as a
 *  star's WORLD radius now: the shader turns it into pixels at the star's own depth, which is
 *  the same perspective the spheres' geometry used. ADR-184: the person asked to divide the
 *  glow radius by 2 in the galaxies view, so that one divide became `/ 6` — the drawn sprite
 *  and the picking scan's reach both read THIS number, so the halving keeps 180's
 *  draw/pick agreement whole. */
function starSize(node: DocumentsMapNode): number {
  return (0.035 + 0.075 * Math.min(1, Math.sqrt(Math.max(0, node.chunks) / 48))) / 6;
}

/** Framebuffer pixels per world unit at depth -1, for `gl_PointSize`: the drawing buffer's
 *  height (CSS height × the DPR clamp) over the frustum's own opening angle. */
function pointScale(cssHeight: number, pixelRatio: number): number {
  return (cssHeight * pixelRatio) / (2 * Math.tan(((FOV * Math.PI) / 180) / 2));
}

/* The page's ONE renderer and canvas (D2 fix, 2026-11-12 audit). The audit's finding was real:
 * every drawer used to `new WebGLRenderer` and `dispose()` gave Three's resources back but not
 * the browser's context slot (roughly a dozen live contexts per page; the drawer's life is the
 * scene's life), and the same page's hours of drawer churn ended with a scene that could not
 * start at all. The textbook repair - `renderer.forceContextLoss()` at dispose - was measured
 * HERE on this window's WebView2/ANGLE build and is worse than the leak: with it enabled, EVERY
 * second drawer-open threw inside THREE's `getMaxPrecision` (a null shader-precision format on
 * the freshly created context), after 3-second gaps included; with it removed, 8 straight
 * open/close cycles drew clean. Both takes are on record in the ADR-179 ROADMAP entry. So the
 * leak is closed the other way: no second context is ever created. The canvas is created once,
 * appended into whichever `.map-canvas-slot` the open drawer renders, and survives the drawer;
 * the scene graph built per mount is still disposed in full on close. */
let shared: { renderer: THREE.WebGLRenderer; canvas: HTMLCanvasElement } | null = null;

function ensureRenderer(): { renderer: THREE.WebGLRenderer; canvas: HTMLCanvasElement } {
  if (shared !== null) return shared;
  const canvas = document.createElement("canvas");
  canvas.className = "map-canvas"; // the live tier's selector, unchanged from the JSX era
  canvas.setAttribute("aria-hidden", "true");
  try {
    const renderer = new THREE.WebGLRenderer({
      canvas,
      antialias: true,
      alpha: true,
      powerPreference: "low-power",
    });
    shared = { renderer, canvas };
    return shared;
  } catch (err) {
    shared = null; // no half-built singleton: the next attempt builds fresh, and the panel's failure note answers the person
    throw err;
  }
}

/* The glow, in the person's own named part of the ask ("Custom GLSL shaders for glow and
 * color"). One vertex per file: position, colour, size and index arrive as attributes; the
 * colour was computed by `mapcolors.ts` from the frame's community id; the hover highlight is
 * one uniform compare (a float index exact to 2 000, so the compare is honest arithmetic). */
const STAR_VERTEX = /* glsl */ `
attribute vec3 aColor;
attribute float aSize;
attribute float aIndex;
uniform float uScale;
uniform float uHover;
varying vec3 vColor;
void main() {
  vec4 view = modelViewMatrix * vec4(position, 1.0);
  gl_Position = projectionMatrix * view;
  // aSize is a WORLD radius: times two, times the pixel scale, over the star's own depth —
  // the same perspective the lit spheres used, now paid inside one draw call.
  gl_PointSize = aSize * 2.0 * uScale / max(0.0001, -view.z);
  float hot = 1.0 - step(0.5, abs(aIndex - uHover));
  vColor = aColor * (1.0 + 0.85 * hot);
}
`;

/* The star is a core plus a halo, not a disc: additive, so overlapping neighbours brighten
 * into each other the way a sky does, and the outer smoothstep keeps the sprite's square
 * edge from ever showing. `discard` on near-zero alpha keeps empty sprite corners free. */
const STAR_FRAGMENT = /* glsl */ `
varying vec3 vColor;
void main() {
  vec2 offset = gl_PointCoord - vec2(0.5);
  float d = length(offset) * 2.0; // 0 at centre, 1 at the sprite's edge
  float core = 1.0 - smoothstep(0.30, 0.52, d);
  float halo = exp(-d * d * 3.5);
  float a = clamp(core * 0.9 + halo * 0.55, 0.0, 1.0) * (1.0 - smoothstep(0.92, 1.0, d));
  if (a <= 0.004) discard;
  gl_FragColor = vec4(vColor * a, a);
}
`;

export function createMapScene(
  slot: HTMLElement,
  map: DocumentsMap,
  options: Options,
): MapSceneHandle {
  const stage = slot.parentElement;
  const width = Math.max(1, stage?.clientWidth ?? 640);
  const height = Math.max(1, stage?.clientHeight ?? 420);

  const { renderer, canvas } = ensureRenderer();
  slot.appendChild(canvas); // the shared canvas moves to the drawer that is open
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  renderer.setSize(width, height, false);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(FOV, width / height, 0.05, 60);
  camera.position.set(0, 0.15, 2.3);

  const controls = new OrbitControls(camera, canvas);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.minDistance = 0.01;
  controls.maxDistance = 6;
  // ADR-187: the person asked for pan on the right mouse button — the shipped OrbitControls
  // maps RIGHT: MOUSE.PAN by default and THIS flag is its gate, so false -> true is exactly
  // that gesture (its Shift/Ctrl+left and two-finger companions are the library's, inseparable
  // from the same flag). The orbit target can now wander, and the scene's life being the
  // drawer's — the `start`-listener comment above spells that law — is what recentres it.
  controls.enablePan = true;
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  controls.autoRotate = !reducedMotion;
  controls.autoRotateSpeed = 0.6;
  // The drift is the drawer's greeting, not a claim about the corpus (ADR-173: "when i
  // manualy move the view it must stop spinning alone"). OrbitControls' `start` event fires
  // at exactly the instant a manual move BEGINS — drag, wheel, touch, whatever the hand does
  // — and from that instant the camera belongs to the person: autoRotate goes off for the
  // scene's whole life. The scene's life is the drawer's (MapPanel disposes this handle when
  // the drawer closes), so closing and reopening brings the greeting back, the same freshness
  // the frame itself ships by. No new toggle is invented: the hand that moves the view IS the
  // switch, and the panel's hint line says that law in words. Unprobeable by standing law,
  // and said rather than hidden — 170's ball law keeps every script pointer off this canvas,
  // so no probe may manufacture the `start` event; the live witness is the person's own drag.
  controls.addEventListener("start", () => {
    controls.autoRotate = false;
  });

  // ADR-180: one colour per star, in the frame's own node order, from the community the
  // BACKEND found — the shared law in `core/mapcolors.ts`, painted here and (since ADR-181
  // retired the legend line by ask) nowhere else. A `failed` or `skipped` row is still a file
  // this index has a verdict on
  // — it says the verdict by going DIM rather than by going missing (170's law), and since the
  // additive shader has no opacity channel the dim rides the colour itself.
  const communityCount = map.community_count ?? 0;
  const starColors = map.nodes.map((node) => {
    const law = communityColour(node.community, communityCount);
    const color = new THREE.Color().setHSL(law.h, law.s, law.l);
    if (node.status !== "indexed") color.multiplyScalar(0.45);
    return color;
  });

  const count = map.nodes.length;
  const positions = new Float32Array(count * 3);
  const colors = new Float32Array(count * 3);
  const sizes = new Float32Array(count);
  const indices = new Float32Array(count);
  map.nodes.forEach((node, index) => {
    positions[index * 3] = node.x;
    positions[index * 3 + 1] = node.y;
    positions[index * 3 + 2] = node.z;
    const color = starColors[index];
    colors[index * 3] = color.r;
    colors[index * 3 + 1] = color.g;
    colors[index * 3 + 2] = color.b;
    sizes[index] = starSize(node);
    indices[index] = index;
  });
  const starGeometry = new THREE.BufferGeometry();
  starGeometry.setAttribute("position", new THREE.Float32BufferAttribute(positions, 3));
  starGeometry.setAttribute("aColor", new THREE.Float32BufferAttribute(colors, 3));
  starGeometry.setAttribute("aSize", new THREE.Float32BufferAttribute(sizes, 1));
  starGeometry.setAttribute("aIndex", new THREE.Float32BufferAttribute(indices, 1));
  const starMaterial = new THREE.ShaderMaterial({
    uniforms: {
      uScale: { value: pointScale(height, renderer.getPixelRatio()) },
      uHover: { value: -1 },
    },
    vertexShader: STAR_VERTEX,
    fragmentShader: STAR_FRAGMENT,
    transparent: true,
    depthWrite: false,
    blending: THREE.AdditiveBlending,
  });
  scene.add(new THREE.Points(starGeometry, starMaterial));

  // Links: one LineSegments for every pair the frame named (the frame's pairs, not a k-NN the
  // client invented), brightness carrying similarity — the house additive idiom, depthWrite
  // off so the glass stays glass. Since ADR-180 the galaxy posture draws NO cross-galaxy web
  // at all (the backend's law: a link is a community fact); the drawing follows the frame
  // rather than judging it, and a link's two ends wear their two stars' colours, so a line
  // always says which galaxy it stitches.
  const seen = new Set<string>();
  const linkPositions: number[] = [];
  const linkColors: number[] = [];
  for (const node of map.nodes) {
    for (const link of node.neighbours) {
      // The NUL separator is deliberate (E6's law, moved): paths contain spaces and
      // backslashes, never NUL, and the pair key must not let two path splits collide.
      const key =
        node.path < link.path
          ? `${node.path}\u0000${link.path}`
          : `${link.path}\u0000${node.path}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const from = map.nodes.find((n) => n.path === node.path);
      const to = map.nodes.find((n) => n.path === link.path);
      if (!from || !to) continue; // the frame is trusted, but a link to an unplotted path is skipped, not drawn to nowhere
      const strength = Math.min(1, Math.max(0.08, link.sim));
      const a = starColors[map.nodes.indexOf(from)];
      const b = starColors[map.nodes.indexOf(to)];
      linkPositions.push(from.x, from.y, from.z, to.x, to.y, to.z);
      linkColors.push(a.r * strength, a.g * strength, a.b * strength, b.r * strength, b.g * strength, b.b * strength);
    }
  }
  let linkGeometry: THREE.BufferGeometry | null = null;
  let linkMaterial: THREE.LineBasicMaterial | null = null;
  if (linkPositions.length > 0) {
    linkGeometry = new THREE.BufferGeometry();
    linkGeometry.setAttribute("position", new THREE.Float32BufferAttribute(linkPositions, 3));
    linkGeometry.setAttribute("color", new THREE.Float32BufferAttribute(linkColors, 3));
    linkMaterial = new THREE.LineBasicMaterial({
      vertexColors: true,
      transparent: true,
      opacity: 0.55,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
    });
    scene.add(new THREE.LineSegments(linkGeometry, linkMaterial));
  }

  // The picker (ADR-180): an exact screen-space scan, the measured stand-in for the ask's
  // named KD-tree — see the file header for why the tree was measured past. Each star claims
  // the pixel disc its OWN projected radius covers, floored at 6 px so the pin-point stars
  // ADR-179 left behind are still reachable by a steady hand; nearest wins, so overlapping
  // skies pick the star in front. The floor is 6 px because that is roughly the pointer's own
  // accuracy on this window — the same measure the press law below uses to tell a press from
  // a drag — not a gesture the canvas steals.
  const scratch = new THREE.Vector3();
  function pickIndex(event: PointerEvent): number {
    const box = canvas.getBoundingClientRect();
    const scaleCss = Math.max(1, box.height) / (2 * Math.tan(((FOV * Math.PI) / 180) / 2));
    let best = -1;
    let bestDistance2 = Number.POSITIVE_INFINITY;
    for (let index = 0; index < count; index += 1) {
      scratch.set(positions[index * 3], positions[index * 3 + 1], positions[index * 3 + 2]);
      const depth = camera.position.distanceTo(scratch);
      if (depth < camera.near || depth > camera.far) continue;
      scratch.project(camera);
      if (scratch.z > 1) continue; // behind the camera
      const sx = box.left + (scratch.x * 0.5 + 0.5) * box.width;
      const sy = box.top + (-scratch.y * 0.5 + 0.5) * box.height;
      const dx = event.clientX - sx;
      const dy = event.clientY - sy;
      const distance2 = dx * dx + dy * dy;
      const reach = Math.max(6, (sizes[index] / Math.max(0.0001, depth)) * scaleCss);
      if (distance2 <= reach * reach && distance2 < bestDistance2) {
        bestDistance2 = distance2;
        best = index;
      }
    }
    return best;
  }

  let hoveredIndex = -1;
  function setHover(index: number) {
    if (index === hoveredIndex) return;
    hoveredIndex = index;
    starMaterial.uniforms.uHover.value = index;
    canvas.style.cursor = index === -1 ? "grab" : "pointer";
  }

  function onPointerMove(event: PointerEvent) {
    const index = pickIndex(event);
    setHover(index);
    const box = canvas.getBoundingClientRect();
    options.onHover(
      index === -1 ? null : map.nodes[index],
      event.clientX - box.left + 12,
      event.clientY - box.top + 12,
    );
  }

  let downX = 0;
  let downY = 0;
  function onPointerDown(event: PointerEvent) {
    downX = event.clientX;
    downY = event.clientY;
  }
  function onPointerUp(event: PointerEvent) {
    // OrbitControls ate a drag if the pointer moved; a press means "barely moved", and only a
    // press opens a real application (ADR-170 — this is the one gesture in the app that does).
    if (Math.abs(event.clientX - downX) + Math.abs(event.clientY - downY) > 6) return;
    const index = pickIndex(event);
    if (index !== -1) options.onSelect(map.nodes[index]);
  }
  canvas.addEventListener("pointermove", onPointerMove);
  canvas.addEventListener("pointerdown", onPointerDown);
  canvas.addEventListener("pointerup", onPointerUp);

  let frame = 0;
  function tick() {
    frame = requestAnimationFrame(tick);
    controls.update();
    renderer.render(scene, camera);
  }
  tick();

  return {
    resize() {
      const w = Math.max(1, stage?.clientWidth ?? width);
      const h = Math.max(1, stage?.clientHeight ?? height);
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      renderer.setSize(w, h, false);
      // Stars are sized in framebuffer pixels, so the shader's pixel scale rides every resize
      // — expand, collapse or a widened window — exactly like the camera's aspect does.
      starMaterial.uniforms.uScale.value = pointScale(h, renderer.getPixelRatio());
    },
    dispose() {
      cancelAnimationFrame(frame);
      canvas.removeEventListener("pointermove", onPointerMove);
      canvas.removeEventListener("pointerdown", onPointerDown);
      canvas.removeEventListener("pointerup", onPointerUp);
      controls.dispose();
      starGeometry.dispose();
      starMaterial.dispose();
      linkGeometry?.dispose();
      linkMaterial?.dispose();
      // The renderer is deliberately NOT disposed (D2 fix, 2026-11-12): it is the page's one
      // context, and both the leak and its textbook cure were measured on this stack — see the
      // `ensureRenderer` comment for the two takes that chose "never re-create" over
      // "force-lose". Everything that costs VRAM per drawer is disposed above; the canvas
      // rides the unmounting slot out of the DOM and the next mount appends it back.
    },
  };
}
