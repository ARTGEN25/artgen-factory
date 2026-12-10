---
name: frontend-3d-design
description: Realistic 3D and modern web craft for Three.js / React Three Fiber / Tailwind / GSAP — PBR materials, hemisphere + directional/rim lighting, OrbitControls, responsive desktop+mobile layout, anti-generic-slop typography, and a clean fallback when WebGL is slow.
---

# Frontend 3D & Modern Web Craft

Use this skill when the deliverable is a visual web app: 3D scenes, product
showcases, dashboards with motion, anything where "it works" is not enough and
it has to look deliberate.

## 1. Structure that does not fight you

- Vite + `npm` is the default. `npm create vite@latest . -- --template vanilla`
  or `react` — never a CDN `<script>` for three.js, React, Tailwind or fonts.
  Offline installs must work, so every dependency comes from `package.json`.
- One scene module, one UI module, one data module:
  ```
  index.html
  src/main.js            # bootstraps renderer + UI, no business logic
  src/scene.js           # camera, lights, materials, controls, animation loop
  src/objects/           # one factory per object group (planet.js, grid.js)
  src/ui.js              # HUD, drawer, buttons, keyboard a11y
  src/styles.css         # design tokens + layout
  ```
- `index.html` contains a real `<main>` layout, not an empty `<div id="app">`
  that gets filled with innerHTML soup. Text content in the DOM is what QA and
  screen readers can actually see.
- Cap the device pixel ratio: `renderer.setPixelRatio(Math.min(devicePixelRatio, 2))`.

## 2. Three.js scene: realism checklist

- **Renderer**: `antialias: true`, `powerPreference: 'high-performance'`,
  `outputColorSpace = THREE.SRGBColorSpace`, `toneMapping = ACESFilmicToneMapping`,
  `toneMappingExposure ≈ 1.0`. Shadows: `PCFSoftShadowMap` (and only if you
  actually cast/receive).
- **Color management**: set `THREE.ColorManagement.enabled = true`; textures get
  `colorSpace = THREE.SRGBColorSpace` for albedo/emissive maps only.
- **PBR materials**: `MeshStandardMaterial` or `MeshPhysicalMaterial` with
  `roughness` 0.35–0.9 and `metalness` 0–0.2 for natural surfaces. Never leave
  a default `MeshBasicMaterial` on a hero object.
- **Lighting (three sources, always)**:
  1. `HemisphereLight(skyColor, groundColor, 0.35–0.6)` for ambient fill.
  2. One `DirectionalLight` as the key, `intensity 1.5–3`, shadows configured
     with a tight `shadow.camera` box (not the default 5-unit box stretched).
  3. A rim/back light (`DirectionalLight` or `PointLight`, cool tint, 0.6–1.2)
     behind the subject to separate it from the background.
  4. Optional `Environment` from a procedurally generated room (`RoomEnvironment`
     + `PMREMGenerator`) when you need real reflections without loading an HDR.
- **Textures**: procedural `CanvasTexture` is preferred (works offline, zero
  CORS). Draw noise/fBm/Marble into a 512–1024 canvas, then:
  `texture.wrapS = wrapT = RepeatWrapping`, `anisotropy = renderer.capabilities.getMaxAnisotropy()`.
  For a normal map, derive from the same canvas via a Sobel pass — or skip
  normals and lean on roughness variation; fake normal maps look worse than none.
- **Camera & controls**: `PerspectiveCamera(45–60, aspect, 0.1, 1000)`.
  `OrbitControls` with `enableDamping = true`, `dampingFactor ≈ 0.06`,
  `minDistance` / `maxDistance` and a `minPolarAngle`/`maxPolarAngle` clamp so
  the user cannot go under the floor. `controls.update()` inside the loop.
- **Animation**: one `requestAnimationFrame` loop with `clock.getDelta()`;
  drive motion with elapsed time, never frame counts. Pause the loop when
  `document.hidden`.

## 3. Layout and typography (anti-slop)

- Design tokens in `:root`: 6–8 colors, 3 radii, 2 shadows, a spacing scale.
  No raw hex values sprinkled through the CSS.
- Type: one display face + one text face, max 3 sizes for body copy, line
  height 1.5–1.7, measure 60–75 characters. System stack is fine:
  `ui-sans-serif, -apple-system, "Segoe UI", Inter, system-ui, sans-serif`.
- Avoid the generic AI look: no purple→pink gradient hero, no glassmorphism on
  everything, no three identical feature cards with emoji icons, no centered
  100vh hero with a single button. Use a real grid, real alignment, and one
  accent color used sparingly.
- Desktop: `display: grid` with a sidebar or a control rail + viewport.
  Mobile: single column, HUD collapses to a bottom sheet or a compact bar.
  Never let controls overlap the scene's focal point.
- Use `clamp()` for type and padding; `100dvh` for full-height layouts on mobile.
- Respect `prefers-reduced-motion`: skip idle animation, keep interaction.

## 4. Interaction

- Every clickable 3D object: `raycaster` + pointer events, a pointer cursor on
  hover, and a visible selected state (outline, emissive lift, or HUD label).
- Do not rely on hover on mobile: taps select, taps outside deselect.
- Keyboard: buttons are `<button>`, the drawer closes on `Escape`, focus is
  visible (`:focus-visible`).
- Show a loading state while assets build, and never block input for > 200ms.

## 5. Performance and graceful fallback

- Budget: < 150k triangles, < 12 draw calls for a hero scene, no post-processing
  stack unless it earns its frame time.
- Detect WebGL before constructing the renderer:
  ```js
  const gl = document.createElement('canvas').getContext('webgl2') ||
             document.createElement('canvas').getContext('webgl');
  ```
  If null, or if `renderer.getContext().isContextLost()`, render a styled
  fallback panel with the same content in 2D (CSS illustration + text) and a
  short explanation. The page must still pass QA: non-empty text, no errors.
- Clamp `renderer.setAnimationLoop` work per frame; throttle HUD updates to
  ~10 Hz instead of every frame.
- Keep the canvas at `width >= 100` and `height >= 100` at every breakpoint —
  QA asserts this.

## 6. Preview contract (`artgen.run.json`)

Every project must be bootable by `_shared/preview_boot.sh` without a human
guessing commands, so write this file in the project root:

```json
{
  "install": "npm install --no-audit --no-fund",
  "build": "npm run build",
  "start": "npm run dev -- --host 0.0.0.0 --port 3000",
  "port": 3000,
  "serve": "static"
}
```

- `build` may be `""` when there is nothing to compile; `serve` is `"static"`
  when the preview should serve the build output (`dist/`), `"dev"` when the
  dev server is the only correct surface.
- Vite: add `server: { allowedHosts: true }` and `preview: { allowedHosts: true }`.
  A tunnel host (`*.trycloudflare.com`) is rejected by Vite's default host
  check, so either allow it or let Auto-Preview serve `dist/` statically.
- The app must work when served from a plain static server at `/`: no absolute
  filesystem paths, no `file://`, and assets referenced with relative or
  root-absolute URLs only.
- Keep a real `index.html` with visible text in the DOM: the preview checks the
  page, not just the canvas.

## Latest API docs (Context7 MCP)

The Architect and Builder stages run with a `context7` docs MCP available
(`@upstash/context7-mcp` through npx). Use it when a change depends on a
library version whose API you are not 100% sure of — Three.js loaders, Vite
config keys, Express middleware, AndroidX/Material releases.

- Ask for the exact package + version and read the signature before writing the
  call; never guess an option name.
- Do not paste docs into the app — write the code.
- If Context7 is rate-limited, slow or fails to start, continue with your own
  knowledge and the version pinned in the project. A docs server must never
  fail a build.
- QA and repair stages run without MCP on purpose, so verification never
  depends on an external service.

## Project memory (`CONTEXT.md`) and incremental upgrades

Every verified build writes `CONTEXT.md` into the project root (stack, key
files, entrypoints, `artgen.run.json`, last QA gate, changelog) and the source
archive keeps it. When the same project name is built again, the pipeline
restores the previous archive before Stage 1 and the Architect writes
`UPDATE_PLAN.md`.

- Read `CONTEXT.md` and `UPDATE_PLAN.md` first; they outrank your assumptions.
- Preserve the app name, title, design and working features.
- Touch only the files the plan lists; add new files for new features.
- Append to the changelog through the build; never rewrite its history.

## 7. Definition of done

- `npm install && npm run build` succeeds from a clean clone.
- Dev server serves HTTP 200 on `127.0.0.1:3000` within ~20s.
- Desktop 1280x800 and mobile 390x844: no console errors, readable text,
  canvas present with a live WebGL context.
