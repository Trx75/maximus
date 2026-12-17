/**
 * The core, in three looks.
 *
 * Deliberately decoupled from everything else: this module owns a render loop that is
 * driven by the clock, never by network or model events. Events only ever *set a target*
 * (state, energy, style); the loop eases toward it. A stalled WebSocket therefore cannot
 * stall or stutter the animation, and a 60 Hz stream of tokens cannot make it tear.
 *
 * No post-processing pass: the glow is layered additive geometry, which keeps the GPU
 * budget small on a machine whose VRAM is already spoken for (ADR-003).
 *
 * A style is a *rig* — a group of geometry plus the per-frame work that moves it — built
 * on demand and disposed on swap. The loop, the camera fit and the state easing are shared,
 * so switching looks cannot restart the animation or lose the current phase: the new rig
 * fades in over the shared `uFade` ramp while carrying the energy the last one had.
 */

import * as THREE from "three";
import type { CoreState } from "../state/reducer";

// ---------------------------------------------------------------------- styles

export type CoreStyle = "hologram" | "hal" | "futurist";

export interface CoreStyleChoice {
  id: CoreStyle;
  /** What the picker shows. */
  label: string;
  /** One line, shown as the option's title: what you are about to get. */
  blurb: string;
}

/** The order here is the order the picker shows them, first one being the default. */
export const CORE_STYLES: readonly CoreStyleChoice[] = [
  { id: "hologram", label: "hologram", blurb: "the projected cyan core this app shipped with" },
  { id: "hal", label: "HAL 9000", blurb: "one red lens facing you, no rings, no dust" },
  { id: "futurist", label: "futurist", blurb: "wireframe shell, reticle ticks, white and violet" },
];

export function isCoreStyle(value: unknown): value is CoreStyle {
  return CORE_STYLES.some((choice) => choice.id === value);
}

interface Palette {
  core: THREE.Color;
  ring: THREE.Color;
  dust: THREE.Color;
}

interface Motion {
  spin: number;
  pulse: number;
  breathe: number;
  jitter: number;
  sweep: number;
  palette: Palette;
}

const paint = (hex: string) => new THREE.Color(hex);

// Hologram — the palette and the motion this app shipped with, measured against the real
// window on 2026-10-15 (the dust size and the camera fit were both fixed from screenshots).
const CYAN = paint("#5fd4ff");
const AMBER = paint("#ffb45e");
const WHITE = paint("#e8f4ff");
const RED = paint("#ff5f6d");
const GREY = paint("#3a4a58");

// HAL 9000. One hue, and it is not the app's red: the eye is a vermillion lens, and the
// app's `--danger` is a pink-red that would read as a fault rather than as a face.
const HAL_BRIGHT = paint("#ff4a3d");
const HAL_MID = paint("#c2281d");
const HAL_DIM = paint("#5c130d");
const HAL_HOUSING = paint("#2a0a07");

// Futurist. White-hot core, cyan mechanism, violet edge — three values, no gradient soup.
const FUT_CORE = paint("#eaf7ff");
const FUT_RING = paint("#63e6ff");
const FUT_EDGE = paint("#a98bff");
const FUT_WARM = paint("#ffd08a");

const HOLOGRAM_MOTION: Record<CoreState, Motion> = {
  booting: { spin: 0.10, pulse: 0.20, breathe: 0.10, jitter: 0.00, sweep: 0.25, palette: { core: GREY, ring: GREY, dust: GREY } },
  idle: { spin: 0.14, pulse: 0.35, breathe: 0.16, jitter: 0.00, sweep: 0.35, palette: { core: CYAN, ring: CYAN, dust: CYAN } },
  queued: { spin: 0.08, pulse: 0.18, breathe: 0.08, jitter: 0.00, sweep: 0.15, palette: { core: GREY, ring: CYAN, dust: GREY } },
  thinking: { spin: 0.85, pulse: 0.55, breathe: 0.30, jitter: 0.02, sweep: 0.70, palette: { core: AMBER, ring: AMBER, dust: AMBER } },
  writing: { spin: 0.45, pulse: 0.80, breathe: 0.42, jitter: 0.00, sweep: 1.00, palette: { core: CYAN, ring: WHITE, dust: CYAN } },
  executing: { spin: 1.15, pulse: 0.65, breathe: 0.24, jitter: 0.03, sweep: 0.85, palette: { core: WHITE, ring: CYAN, dust: AMBER } },
  error: { spin: 0.30, pulse: 0.45, breathe: 0.10, jitter: 0.10, sweep: 0.20, palette: { core: RED, ring: RED, dust: RED } },
  offline: { spin: 0.02, pulse: 0.06, breathe: 0.03, jitter: 0.00, sweep: 0.05, palette: { core: GREY, ring: GREY, dust: GREY } },
};

// HAL. The eye does not spin — it watches. Everything here is a change in *brightness* and
// in how fast the iris breathes, because a rotating HAL is a different object.
const HAL_MOTION: Record<CoreState, Motion> = {
  booting: { spin: 0.05, pulse: 0.10, breathe: 0.05, jitter: 0.00, sweep: 0.10, palette: { core: HAL_DIM, ring: HAL_HOUSING, dust: HAL_DIM } },
  idle: { spin: 0.10, pulse: 0.22, breathe: 0.10, jitter: 0.00, sweep: 0.22, palette: { core: HAL_MID, ring: HAL_DIM, dust: HAL_MID } },
  queued: { spin: 0.06, pulse: 0.14, breathe: 0.06, jitter: 0.00, sweep: 0.12, palette: { core: HAL_DIM, ring: HAL_HOUSING, dust: HAL_DIM } },
  thinking: { spin: 0.34, pulse: 0.46, breathe: 0.22, jitter: 0.01, sweep: 0.55, palette: { core: HAL_BRIGHT, ring: HAL_MID, dust: HAL_BRIGHT } },
  writing: { spin: 0.20, pulse: 0.62, breathe: 0.30, jitter: 0.00, sweep: 0.80, palette: { core: HAL_BRIGHT, ring: HAL_BRIGHT, dust: HAL_BRIGHT } },
  executing: { spin: 0.46, pulse: 0.52, breathe: 0.18, jitter: 0.02, sweep: 0.65, palette: { core: WHITE, ring: HAL_BRIGHT, dust: HAL_BRIGHT } },
  error: { spin: 0.12, pulse: 0.55, breathe: 0.12, jitter: 0.14, sweep: 0.30, palette: { core: HAL_BRIGHT, ring: HAL_BRIGHT, dust: HAL_BRIGHT } },
  offline: { spin: 0.01, pulse: 0.04, breathe: 0.02, jitter: 0.00, sweep: 0.03, palette: { core: HAL_HOUSING, ring: HAL_HOUSING, dust: HAL_HOUSING } },
};

// Futurist. Faster mechanism than the hologram and a harder edge: the spin is the readout.
const FUTURIST_MOTION: Record<CoreState, Motion> = {
  booting: { spin: 0.12, pulse: 0.18, breathe: 0.08, jitter: 0.00, sweep: 0.20, palette: { core: GREY, ring: GREY, dust: GREY } },
  idle: { spin: 0.22, pulse: 0.30, breathe: 0.14, jitter: 0.00, sweep: 0.40, palette: { core: FUT_CORE, ring: FUT_RING, dust: FUT_EDGE } },
  queued: { spin: 0.10, pulse: 0.16, breathe: 0.07, jitter: 0.00, sweep: 0.18, palette: { core: GREY, ring: FUT_RING, dust: GREY } },
  thinking: { spin: 1.05, pulse: 0.50, breathe: 0.26, jitter: 0.01, sweep: 0.80, palette: { core: FUT_EDGE, ring: FUT_EDGE, dust: FUT_CORE } },
  writing: { spin: 0.55, pulse: 0.75, breathe: 0.38, jitter: 0.00, sweep: 1.10, palette: { core: FUT_CORE, ring: FUT_RING, dust: FUT_RING } },
  executing: { spin: 1.40, pulse: 0.60, breathe: 0.22, jitter: 0.02, sweep: 0.95, palette: { core: WHITE, ring: FUT_RING, dust: FUT_WARM } },
  error: { spin: 0.35, pulse: 0.42, breathe: 0.10, jitter: 0.12, sweep: 0.25, palette: { core: RED, ring: RED, dust: RED } },
  offline: { spin: 0.03, pulse: 0.05, breathe: 0.02, jitter: 0.00, sweep: 0.06, palette: { core: GREY, ring: GREY, dust: GREY } },
};

const MOTION: Record<CoreStyle, Record<CoreState, Motion>> = {
  hologram: HOLOGRAM_MOTION,
  hal: HAL_MOTION,
  futurist: FUTURIST_MOTION,
};

interface StyleSpec {
  /** Outermost geometry radius; the camera fits this, not a fixed distance. */
  fitRadius: number;
  /** Where the camera sits. HAL looks straight at you; the others are seen slightly from above. */
  view: THREE.Vector3;
  /** Scan-line strength in the core shader: a projected hologram bands, a lens does not. */
  bands: number;
  /** How much brighter than the hologram the core burns. */
  boost: number;
  /** Particle count. HAL has none: a lens has no dust field around it. */
  dust: number;
  /** Particle diameter at unit distance, in device pixels (see the 26 → 3.2 note below). */
  dustSize: number;
}

const SPEC: Record<CoreStyle, StyleSpec> = {
  hologram: { fitRadius: 1.42, view: new THREE.Vector3(0, 0.35, 3.1), bands: 0.35, boost: 1.0, dust: 900, dustSize: 3.2 },
  hal: { fitRadius: 1.34, view: new THREE.Vector3(0, 0, 3.0), bands: 0.55, boost: 1.25, dust: 0, dustSize: 0 },
  futurist: { fitRadius: 1.44, view: new THREE.Vector3(0, 0.18, 3.0), bands: 0.12, boost: 1.15, dust: 700, dustSize: 2.4 },
};

// ---------------------------------------------------------------------- shaders

const CORE_VERT = /* glsl */ `
  uniform float uTime;
  uniform float uPulse;
  uniform float uJitter;
  varying vec3 vNormal;
  varying vec3 vView;
  varying vec3 vLocal;

  float hash(vec3 p) {
    return fract(sin(dot(p, vec3(12.9898, 78.233, 45.164))) * 43758.5453);
  }

  void main() {
    vLocal = position;
    vNormal = normalize(normalMatrix * normal);

    // Low-frequency surface breathing plus a little high-frequency agitation for errors.
    float n = hash(floor(position * 6.0 + uTime * 0.6));
    float wave = sin(position.y * 3.0 + uTime * 1.7) * 0.5 + 0.5;
    float offset = uPulse * (0.035 * wave + 0.012 * n) + uJitter * (n - 0.5) * 0.12;

    vec3 displaced = position + normal * offset;
    vec4 mv = modelViewMatrix * vec4(displaced, 1.0);
    vView = normalize(-mv.xyz);
    gl_Position = projectionMatrix * mv;
  }
`;

const CORE_FRAG = /* glsl */ `
  uniform float uTime;
  uniform float uEnergy;
  uniform float uBoost;
  uniform vec3 uColor;
  uniform float uScan;
  uniform float uBands;
  uniform float uFade;
  varying vec3 vNormal;
  varying vec3 vView;
  varying vec3 vLocal;

  void main() {
    float fresnel = pow(1.0 - clamp(dot(normalize(vNormal), normalize(vView)), 0.0, 1.0), 2.4);

    // Horizontal scan lines, the signature of a projected hologram.
    float bands = sin(vLocal.y * 46.0 - uTime * 2.2) * 0.5 + 0.5;
    bands = mix(1.0, bands, uBands);

    // A single bright sweep travelling up the sphere.
    float band = fract(vLocal.y * 0.5 + 0.5 - uTime * uScan * 0.25);
    float sweep = smoothstep(0.0, 0.035, band) * (1.0 - smoothstep(0.035, 0.12, band));

    // Clamped: every layer here is additive, so an unbounded rim term turns the sphere into
    // a white disc once the rings and dust are summed in. The shape has to survive the sum.
    float intensity = min((0.16 + fresnel * (0.85 + uEnergy * 0.9) + sweep * 0.55) * uBoost, 1.25);
    vec3 color = uColor * intensity * bands * uFade;

    // Additive output: alpha is irrelevant, brightness carries the shape.
    gl_FragColor = vec4(color, 1.0);
  }
`;

const RING_FRAG = /* glsl */ `
  uniform float uTime;
  uniform float uEnergy;
  uniform vec3 uColor;
  uniform float uDash;
  uniform float uFade;
  varying vec2 vUv;

  void main() {
    // A travelling gap makes each ring read as a rotating mechanism, not a static circle.
    float phase = fract(vUv.x + uTime * uDash);
    float dash = smoothstep(0.0, 0.06, phase) * (1.0 - smoothstep(0.30, 0.42, phase));
    float glow = 0.18 + dash * (0.45 + uEnergy * 0.55);
    gl_FragColor = vec4(uColor * glow * uFade, 1.0);
  }
`;

const RING_VERT = /* glsl */ `
  varying vec2 vUv;
  void main() {
    vUv = uv;
    gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
  }
`;

const DUST_VERT = /* glsl */ `
  uniform float uTime;
  uniform float uEnergy;
  uniform float uSize;
  attribute float aSeed;
  varying float vFade;

  void main() {
    // Each particle orbits on its own radius and speed; energy pushes the shell outward.
    float angle = uTime * (0.12 + aSeed * 0.30) + aSeed * 6.2831853;
    float radius = 0.62 + aSeed * 0.55 + uEnergy * 0.16;
    vec3 p = vec3(cos(angle) * radius, sin(aSeed * 3.14159265 * 2.0) * 0.55, sin(angle) * radius);
    p = rotateY(p, aSeed * 3.14159265);

    vec4 mv = modelViewMatrix * vec4(p, 1.0);
    gl_PointSize = uSize * (0.6 + aSeed) * (1.0 + uEnergy * 0.7) * (10.0 / -mv.z);
    vFade = 0.25 + 0.55 * fract(aSeed * 7.31) + uEnergy * 0.3;
    gl_Position = projectionMatrix * mv;
  }
`;

const DUST_FRAG = /* glsl */ `
  uniform vec3 uColor;
  uniform float uFade;
  varying float vFade;

  void main() {
    float d = length(gl_PointCoord - vec2(0.5));
    float alpha = smoothstep(0.5, 0.05, d) * vFade * uFade;
    gl_FragColor = vec4(uColor * alpha, alpha);
  }
`;

// HAL's lens: concentric red bands, a white-hot pupil and a rim, all radial. RingGeometry's
// uv spans the bounding square, so `length(vUv - 0.5) * 2` is 0 at the centre of the eye and
// 1 at the outer edge — which is the only coordinate the eye needs.
const LENS_VERT = /* glsl */ `
  varying vec2 vUv;
  void main() {
    vUv = uv;
    gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
  }
`;

const LENS_FRAG = /* glsl */ `
  uniform float uTime;
  uniform float uEnergy;
  uniform vec3 uColor;
  uniform float uScan;
  uniform float uFade;
  varying vec2 vUv;

  void main() {
    float r = clamp(length(vUv - vec2(0.5)) * 2.0, 0.0, 1.0);

    // The concentric grooves of the lens. They breathe outward, which is what makes the eye
    // read as alive rather than as a decal.
    float grooves = 0.62 + 0.38 * sin(r * 30.0 - uTime * (0.8 + uScan * 1.6));

    // Pupil: a hot centre that swells with energy.
    float pupil = smoothstep(0.46 + uEnergy * 0.10, 0.0, r);

    // Housing: the dark ring at the edge, with a thin bright lip inside it.
    float edge = smoothstep(1.0, 0.80, r);
    float lip = smoothstep(0.03, 0.0, abs(r - 0.93));

    float intensity = (0.10 + grooves * 0.34 + pupil * (0.85 + uEnergy * 0.75) + lip * 0.55) * edge;
    gl_FragColor = vec4(uColor * intensity * uFade, 1.0);
  }
`;

// Shared helper injected into the dust shader: tilt each orbit plane.
const ROTATE_Y = /* glsl */ `
  vec3 rotateY(vec3 p, float a) {
    float c = cos(a);
    float s = sin(a);
    return vec3(c * p.x + s * p.z, p.y, -s * p.x + c * p.z);
  }
`;

// ------------------------------------------------------------------------ types

interface SharedUniforms {
  uTime: { value: number };
  uEnergy: { value: number };
  uPulse: { value: number };
  uJitter: { value: number };
  uScan: { value: number };
  uFade: { value: number };
}

interface Frame {
  dt: number;
  spin: number;
  energy: number;
  reduced: boolean;
  palette: Palette;
}

interface Rig {
  group: THREE.Group;
  /** Per-frame motion, in radians-per-second terms already scaled by the state's spin. */
  frame(frame: Frame): void;
  /** Called when the style is swapped away. Everything this rig allocated goes here. */
  dispose(): void;
}

export interface CoreHandle {
  setState(state: CoreState): void;
  /** Swaps the look. The loop keeps running and the new rig fades in. */
  setStyle(style: CoreStyle): void;
  /** 0..1. In M1 this follows token arrival; in M3 it will follow audio amplitude. */
  setEnergy(level: number): void;
  setReducedMotion(reduced: boolean): void;
  resize(): void;
  dispose(): void;
}

// ------------------------------------------------------------------ rig builders

function makeCore(uniforms: SharedUniforms, spec: StyleSpec, radius: number, color: THREE.Color) {
  const material = new THREE.ShaderMaterial({
    vertexShader: CORE_VERT,
    fragmentShader: CORE_FRAG,
    uniforms: {
      uTime: uniforms.uTime,
      uEnergy: uniforms.uEnergy,
      uPulse: uniforms.uPulse,
      uJitter: uniforms.uJitter,
      uScan: uniforms.uScan,
      uBands: { value: spec.bands },
      uBoost: { value: spec.boost },
      uFade: uniforms.uFade,
      uColor: { value: color.clone() },
    },
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
    side: THREE.FrontSide,
  });
  const mesh = new THREE.Mesh(new THREE.IcosahedronGeometry(radius, 24), material);
  return { mesh, material };
}

function makeRings(
  uniforms: SharedUniforms,
  specs: [radius: number, tilt: [number, number, number], speed: number, dash: number, tube: number][],
) {
  const rings: { mesh: THREE.Mesh; material: THREE.ShaderMaterial; speed: number }[] = [];
  for (const [radius, [tx, ty, tz], speed, dash, tube] of specs) {
    const material = new THREE.ShaderMaterial({
      vertexShader: RING_VERT,
      fragmentShader: RING_FRAG,
      // uTime/uEnergy are shared on purpose; uColor is per-material so the rings can be a
      // different hue from the core without mutating a shared Color instance.
      uniforms: {
        uTime: uniforms.uTime,
        uEnergy: uniforms.uEnergy,
        uFade: uniforms.uFade,
        uColor: { value: new THREE.Color() },
        uDash: { value: dash },
      },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
    });
    const mesh = new THREE.Mesh(new THREE.TorusGeometry(radius, tube, 6, 260), material);
    mesh.rotation.set(tx, ty, tz);
    rings.push({ mesh, material, speed });
  }
  return rings;
}

function makeDust(uniforms: SharedUniforms, spec: StyleSpec) {
  if (spec.dust === 0) return null;
  const seeds = new Float32Array(spec.dust);
  const positions = new Float32Array(spec.dust * 3);
  for (let i = 0; i < spec.dust; i += 1) seeds[i] = Math.random();
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute("aSeed", new THREE.BufferAttribute(seeds, 1));

  const material = new THREE.ShaderMaterial({
    vertexShader: ROTATE_Y + DUST_VERT,
    fragmentShader: DUST_FRAG,
    uniforms: {
      uTime: uniforms.uTime,
      uEnergy: uniforms.uEnergy,
      uFade: uniforms.uFade,
      uColor: { value: new THREE.Color() },
      // gl_PointSize is in device pixels and the vertex shader multiplies by 10/-z, so this
      // number is a diameter at unit distance, not a world size. The first value (26) put
      // every particle near 90 px wide: 900 additive discs of that size are a fog bank, not
      // dust. Seen in the first WebView2 screenshot.
      uSize: { value: spec.dustSize },
    },
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  });
  const points = new THREE.Points(geometry, material);
  return { points, material, geometry };
}

/** Disposes every geometry and material under a group, including line segments. */
function disposeGroup(group: THREE.Group): void {
  group.traverse((object) => {
    if (object instanceof THREE.Mesh || object instanceof THREE.Points || object instanceof THREE.LineSegments) {
      object.geometry.dispose();
      const material = object.material;
      if (Array.isArray(material)) material.forEach((m) => m.dispose());
      else material.dispose();
    }
  });
}

function hologramRig(uniforms: SharedUniforms): Rig {
  const spec = SPEC.hologram;
  const group = new THREE.Group();

  const core = makeCore(uniforms, spec, 0.52, CYAN);
  group.add(core.mesh);

  // A dim inner shell so the silhouette keeps some body instead of reading as a wireframe.
  const shellMaterial = new THREE.MeshBasicMaterial({
    color: CYAN.clone().multiplyScalar(0.12),
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  });
  const shell = new THREE.Mesh(new THREE.IcosahedronGeometry(0.44, 4), shellMaterial);
  group.add(shell);

  const rings = makeRings(uniforms, [
    [0.78, [Math.PI / 2, 0, 0], 0.55, 0.30, 0.0055],
    [0.95, [Math.PI / 2.35, 0.5, 0.2], -0.38, 0.18, 0.0055],
    [1.14, [Math.PI / 1.75, -0.35, 0.6], 0.24, 0.42, 0.0055],
    [1.32, [Math.PI / 2, 0.9, 0], -0.16, 0.10, 0.0055],
  ]);
  for (const ring of rings) group.add(ring.mesh);

  const dust = makeDust(uniforms, spec);
  if (dust) group.add(dust.points);

  const axis = new THREE.Vector3(0, 0, 1);
  return {
    group,
    frame({ dt, spin, palette }) {
      core.material.uniforms.uColor.value.copy(palette.core);
      shellMaterial.color.copy(palette.core).multiplyScalar(0.12);
      core.mesh.rotation.y += dt * spin * 0.6;
      core.mesh.rotation.x += dt * spin * 0.12;
      shell.rotation.y -= dt * spin * 0.35;
      for (const ring of rings) {
        ring.material.uniforms.uColor.value.copy(palette.ring);
        ring.mesh.rotateOnAxis(axis, dt * ring.speed * spin * 2.2);
      }
      if (dust) dust.material.uniforms.uColor.value.copy(palette.dust);
    },
    dispose: () => disposeGroup(group),
  };
}

function halRig(uniforms: SharedUniforms): Rig {
  const spec = SPEC.hal;
  const group = new THREE.Group();

  // The lens itself, facing the camera: one flat ring, not a sphere.
  const lensMaterial = new THREE.ShaderMaterial({
    vertexShader: LENS_VERT,
    fragmentShader: LENS_FRAG,
    uniforms: {
      uTime: uniforms.uTime,
      uEnergy: uniforms.uEnergy,
      uScan: uniforms.uScan,
      uFade: uniforms.uFade,
      uColor: { value: HAL_MID.clone() },
    },
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
    side: THREE.DoubleSide,
  });
  const lens = new THREE.Mesh(new THREE.RingGeometry(0.02, 1.06, 128, 1), lensMaterial);
  group.add(lens);

  // The pupil sits in front of the lens so it can breathe on its own without redrawing the
  // grooves, and so the fresnel rim gives the eye its hot centre.
  const pupil = makeCore(uniforms, spec, 0.17, HAL_BRIGHT);
  pupil.mesh.position.z = 0.12;
  group.add(pupil.mesh);

  // Housing: the dark square-ish bezel the eye is set into, drawn as one thick ring plus four
  // short bars, which is what makes it read as a fixture rather than a floating circle.
  const housingMaterial = new THREE.MeshBasicMaterial({
    color: HAL_HOUSING.clone(),
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  });
  const housing = new THREE.Mesh(new THREE.TorusGeometry(1.2, 0.035, 8, 160), housingMaterial);
  group.add(housing);

  const iris = makeRings(uniforms, [
    [0.42, [0, 0, 0], 0.12, 0.22, 0.004],
    [0.72, [0, 0, 0], -0.08, 0.34, 0.004],
  ]);
  for (const ring of iris) group.add(ring.mesh);

  const axis = new THREE.Vector3(0, 0, 1);
  return {
    group,
    frame({ dt, spin, energy, palette }) {
      lensMaterial.uniforms.uColor.value.copy(palette.core);
      pupil.material.uniforms.uColor.value.copy(palette.core);
      housingMaterial.color.copy(palette.ring);
      // The pupil's own pulse is what reads as breathing; the lens grooves already carry the
      // sweep, so the pupil only turns a little, and only when the machine is working.
      pupil.mesh.rotation.z += dt * spin * 0.25;
      pupil.mesh.scale.setScalar(1 + energy * 0.18);
      for (const ring of iris) {
        ring.material.uniforms.uColor.value.copy(palette.ring);
        ring.mesh.rotateOnAxis(axis, dt * ring.speed * spin * 2.2);
      }
    },
    dispose: () => disposeGroup(group),
  };
}

function futuristRig(uniforms: SharedUniforms): Rig {
  const spec = SPEC.futurist;
  const group = new THREE.Group();

  const core = makeCore(uniforms, spec, 0.34, FUT_CORE);
  group.add(core.mesh);

  // A wireframe shell around the core: the mechanism, drawn rather than lit.
  const shellGeometry = new THREE.EdgesGeometry(new THREE.IcosahedronGeometry(1.02, 1), 1);
  const shellMaterial = new THREE.LineBasicMaterial({
    color: FUT_EDGE.clone(),
    transparent: true,
    opacity: 0.5,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  });
  const shell = new THREE.LineSegments(shellGeometry, shellMaterial);
  group.add(shell);

  const rings = makeRings(uniforms, [
    [0.62, [Math.PI / 2, 0, 0], 0.85, 0.34, 0.0035],
    [0.86, [Math.PI / 2.6, 0.7, 0.15], -0.55, 0.20, 0.0035],
    [1.1, [Math.PI / 1.8, -0.4, 0.75], 0.32, 0.46, 0.0035],
  ]);
  for (const ring of rings) group.add(ring.mesh);

  // Reticle: 72 ticks around the outside, every sixth one longer. It is the part that reads
  // as an instrument rather than as decoration, because it is the part that carries a count.
  const ticks: number[] = [];
  const TICKS = 72;
  for (let i = 0; i < TICKS; i += 1) {
    const angle = (i / TICKS) * Math.PI * 2;
    const long = i % 6 === 0;
    const inner = 1.24;
    const outer = long ? 1.38 : 1.29;
    ticks.push(Math.cos(angle) * inner, Math.sin(angle) * inner, 0);
    ticks.push(Math.cos(angle) * outer, Math.sin(angle) * outer, 0);
  }
  const tickGeometry = new THREE.BufferGeometry();
  tickGeometry.setAttribute("position", new THREE.Float32BufferAttribute(ticks, 3));
  const tickMaterial = new THREE.LineBasicMaterial({
    color: FUT_RING.clone(),
    transparent: true,
    opacity: 0.65,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  });
  const reticle = new THREE.LineSegments(tickGeometry, tickMaterial);
  reticle.rotation.x = Math.PI / 2.2;
  group.add(reticle);

  const dust = makeDust(uniforms, spec);
  if (dust) group.add(dust.points);

  const axis = new THREE.Vector3(0, 0, 1);
  return {
    group,
    frame({ dt, spin, energy, palette }) {
      core.material.uniforms.uColor.value.copy(palette.core);
      core.mesh.rotation.y += dt * spin * 0.9;
      core.mesh.rotation.x -= dt * spin * 0.2;
      shellMaterial.color.copy(palette.ring);
      shellMaterial.opacity = (0.32 + energy * 0.35) * uniforms.uFade.value;
      shell.rotation.y -= dt * spin * 0.22;
      shell.rotation.z += dt * spin * 0.06;
      for (const ring of rings) {
        ring.material.uniforms.uColor.value.copy(palette.ring);
        ring.mesh.rotateOnAxis(axis, dt * ring.speed * spin * 2.2);
      }
      tickMaterial.color.copy(palette.ring);
      tickMaterial.opacity = (0.4 + energy * 0.4) * uniforms.uFade.value;
      reticle.rotation.z += dt * spin * 0.35;
      if (dust) dust.material.uniforms.uColor.value.copy(palette.dust);
    },
    dispose: () => disposeGroup(group),
  };
}

const BUILDERS: Record<CoreStyle, (uniforms: SharedUniforms) => Rig> = {
  hologram: hologramRig,
  hal: halRig,
  futurist: futuristRig,
};

// ----------------------------------------------------------------------- core

export function createCore(canvas: HTMLCanvasElement, initialStyle: CoreStyle = "hologram"): CoreHandle {
  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: true,
    alpha: true,
    powerPreference: "low-power",
  });
  renderer.setClearColor(0x000000, 0);
  renderer.outputColorSpace = THREE.SRGBColorSpace;

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(38, 1, 0.1, 50);
  camera.lookAt(0, 0, 0);

  // The outermost ring is 1.32 units from the centre. A fixed camera distance cannot work
  // here: the panel is tall and narrow, and at the distance that fits the height the rings
  // fall outside the frame horizontally, so the window shows nothing but arc segments —
  // which is what the first WebView2 screenshot looked like, a white smear. Fit by the
  // tighter axis instead, on every resize.
  let spec = SPEC[initialStyle];

  function fitCamera(): void {
    const tangent = Math.tan(THREE.MathUtils.degToRad(camera.fov / 2));
    const distance = Math.max(spec.fitRadius / tangent, spec.fitRadius / (tangent * camera.aspect));
    camera.position.copy(spec.view).normalize().multiplyScalar(distance);
    camera.lookAt(0, 0, 0);
  }

  const uniforms: SharedUniforms = {
    uTime: { value: 0 },
    uEnergy: { value: 0 },
    uPulse: { value: 0.35 },
    uJitter: { value: 0 },
    uScan: { value: 0.35 },
    // Style swaps ramp this from 0 to 1, so a new look fades up over the shared loop instead
    // of popping in at full brightness on the frame it was built.
    uFade: { value: 0 },
  };

  let style = initialStyle;
  let rig = BUILDERS[style](uniforms);
  scene.add(rig.group);

  // ---- state easing ------------------------------------------------------------
  // The phase is remembered separately from the motion it maps to, because a style swap has
  // to re-map the *current* phase rather than fall back to idle.
  let state: CoreState = "idle";
  let target = MOTION[style].idle;
  const current = {
    spin: MOTION[style].idle.spin,
    pulse: MOTION[style].idle.pulse,
    breathe: MOTION[style].idle.breathe,
    jitter: MOTION[style].idle.jitter,
    sweep: MOTION[style].idle.sweep,
    energy: 0,
    targetEnergy: 0,
  };
  const color: Palette = { core: CYAN.clone(), ring: CYAN.clone(), dust: CYAN.clone() };
  let reduced = false;

  const clock = new THREE.Clock();
  let frame = 0;
  let disposed = false;

  function resize(): void {
    const rect = canvas.getBoundingClientRect();
    const width = Math.max(1, Math.floor(rect.width));
    const height = Math.max(1, Math.floor(rect.height));
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    renderer.setPixelRatio(dpr);
    renderer.setSize(width, height, false);
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
    fitCamera();
  }

  function step(): void {
    if (disposed) return;
    frame = requestAnimationFrame(step);

    const delta = Math.min(clock.getDelta(), 1 / 20); // A tab that was hidden must not jump.
    uniforms.uTime.value += reduced ? delta * 0.15 : delta;

    // Ease every motion parameter toward the state's target. Exponential smoothing keeps
    // this frame-rate independent and free of visible snap when a turn starts.
    const k = 1 - Math.exp(-delta * 4.5);
    current.spin += (target.spin - current.spin) * k;
    current.pulse += (target.pulse - current.pulse) * k;
    current.breathe += (target.breathe - current.breathe) * k;
    current.jitter += (target.jitter - current.jitter) * k;
    current.sweep += (target.sweep - current.sweep) * k;
    current.energy += (current.targetEnergy - current.energy) * (1 - Math.exp(-delta * 7));

    // Energy decays on its own, so a burst of tokens reads as a pulse, not a step.
    current.targetEnergy *= Math.exp(-delta * 1.8);

    uniforms.uPulse.value = current.pulse + current.energy * 0.5;
    uniforms.uJitter.value = current.jitter;
    uniforms.uEnergy.value = Math.min(1, current.energy);
    uniforms.uScan.value = current.sweep;

    // The fade ramp belongs to the swap, not to the state: a style that has just been built
    // comes up in about half a second, and a style that has been up for a while sits at 1.
    uniforms.uFade.value += (1 - uniforms.uFade.value) * (1 - Math.exp(-delta * 6));

    color.core.lerp(target.palette.core, k);
    color.ring.lerp(target.palette.ring, k);
    color.dust.lerp(target.palette.dust, k);

    const spin = reduced ? current.spin * 0.12 : current.spin;
    rig.frame({
      dt: delta,
      spin,
      energy: Math.min(1, current.energy),
      reduced,
      palette: color,
    });

    rig.group.rotation.y = Math.sin(uniforms.uTime.value * 0.12) * 0.12;
    rig.group.position.y = Math.sin(uniforms.uTime.value * 0.5) * 0.02 * current.breathe * 4;

    renderer.render(scene, camera);
  }

  resize();
  frame = requestAnimationFrame(step);

  return {
    setState(next) {
      state = next;
      target = MOTION[style][next];
    },
    setStyle(next) {
      if (next === style) return;
      scene.remove(rig.group);
      rig.dispose();
      style = next;
      spec = SPEC[next];
      rig = BUILDERS[next](uniforms);
      scene.add(rig.group);
      uniforms.uFade.value = 0;
      // The phase the machine is in does not change because the look did: the new rig is
      // handed the same state and eases its motion from wherever the old one had got to.
      target = MOTION[next][state];
      resize();
    },
    setEnergy(level) {
      current.targetEnergy = Math.max(current.targetEnergy, Math.min(1, Math.max(0, level)));
    },
    setReducedMotion(value) {
      reduced = value;
    },
    resize,
    dispose() {
      disposed = true;
      cancelAnimationFrame(frame);
      rig.dispose();
      renderer.dispose();
    },
  };
}
