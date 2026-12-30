// The 3D model viewer.
//
// One ES module for both surfaces: mountViewer() drives the full-window page,
// openModal() a model row's pop-up. (The pack page's in-place swap under its
// picture, loadInto(), was retired with its View in 3D button, owner.) Both
// fetch the model as binary STL from the mesh route, parse it here - the
// browser knows only this one format - and draw it with the thumbnail
// renderer's material, lights and Z-up camera direction, so the 3D view and the
// model's picture agree.
//
// three.js, OrbitControls and BufferGeometryUtils arrive by bare specifier
// through the importmap in partials/viewer_importmap.html. The binary-STL parse
// runs in webui/static/viewer-worker.js, off this thread, so a large model no
// longer freezes the page.
//
// An admin can turn a model 90 degrees about each world axis and save the
// correction: the turn is applied here to the same final geometry the thumbnail
// renderer turns, from the same maths (omnichest3d/orientation.py), so the 3D
// view and the picture stay in agreement about which way is up.
//
// A slicer project's model is drawn in its colors: the mesh says which filament
// each triangle is printed in and the plate it is on, and the page says each
// filament's color. Above the view, the Colors box changes between the file's
// colors, those of its color templates, and gray, and the Plate box shows one
// plate of a file with several. A press on a color's square opens a box to pick
// another one in (viewer-picker.js), and the colors picked can be saved as a
// color template, by any account.

import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { toCreasedNormals } from 'three/addons/utils/BufferGeometryUtils.js';
import { ColourPicker, paintSquare } from './viewer-picker.js';

// Match rendering/mesh_render.py so the 3D view and the thumbnail agree.
const MATERIAL_COLOR = 0xb8bac7;         // _MATERIAL color (0.72, 0.73, 0.78)
const MATERIAL_SPECULAR = 0x2e2e2e;      // _MATERIAL specular 0.18
const MATERIAL_SHININESS = 24;           // _MATERIAL specular_power
const CAMERA_DIRECTION = [1.0, -1.35, 0.72];  // _CAMERA_POSITION, a direction not a distance
const FRAME_MARGIN = 0.04;               // _FRAME_MARGIN
const GRID_WIDTH = 4;                    // of the grid under the model, in radii of the model
const GRID_GAP = 1 / 500;                // between the model and the grid, so their depths do not clash
// Nothing closer to the camera than this is drawn, in radii of the model. A
// smaller part would leave the depth buffer too few steps for the far parts.
const NEAREST = 1 / 200;
const FEATURE_ANGLE_DEG = 40.0;          // _FEATURE_ANGLE (for creased normals)
// _LIGHTS: three camera-relative directions and their VTK intensities,
// plus _MATERIAL.ambient. LIGHT_GAIN scales VTK's intensities to
// three.js's Phong response; it is tuned once against a model's 1024 px
// preview and must not be tuned per model.
const LIGHT_GAIN = 2.1;

// A model still downloading when its preview is closed. Over this many
// bytes the download is cancelled: the browser keeps what has come and
// fetches only the rest at the next open. At or under it, it is left to
// finish - keeping none of it here - so the browser's cache holds the
// model and the next open needs no network. Measured in Chromium: a 60 MB
// model was kept and a 150 MB one was not, so letting a large one run on
// would fetch it twice; Firefox keeps nothing over 50 MB by default.
const FINISH_AFTER_CLOSE_MAX_BYTES = 50 * 1000 * 1000;
const LIGHTS = [
  { direction: [0.45, -0.85, 0.75], intensity: 0.95 },
  { direction: [-0.85, -0.25, 0.15], intensity: 0.30 },
  { direction: [0.0, 0.75, 0.45], intensity: 0.22 },
];
const AMBIENT_INTENSITY = 0.16;

// Above this many triangles, keep the worker's flat normals. Creasing is a
// main-thread pass (toCreasedNormals), and while the worker keeps the parse from
// freezing the page, the crease would put a freeze back for a large model.
// Measured on real meshes: ~1 microsecond a triangle, so this cap holds that
// one-time "Preparing" freeze near a second on a slow CPU and well under it on a
// fast one. Above it, flat shading — whose facets a multi-million-triangle model
// is too fine to show much anyway.
const SMOOTH_SHADING_MAX_TRIANGLES = 1_000_000;

// How far a part's layer brings it toward the eye, so that of two parts that
// end in one plane the later is drawn, as it is printed: so many pixels'
// worth of the surface's slope, and so many steps of the depth buffer. The
// steps alone were not enough on a slanted surface: a triangle's corners are
// rounded to a part of a pixel, and its depth with them. Many layers share
// LAYERS_MOST, or an inner part would show through the outer.
const LAYER_SLOPE = 0.1;
const LAYER_STEPS = 2;
const LAYERS_MOST = 2;

// The orientation mirror (omnichest3d/orientation.py). Kept as integer
// 3x3 maths, exactly as Python does it, so a turn is exact no matter how
// many times it is made and the code posted back is bit-for-bit the one
// Python would store. M maps a column vector, v' = M v; a Matrix4 built
// from the nine ints row-major applies that same map to the geometry, so
// the browser and the renderer turn a vertex identically.
const ORIENT_IDENTITY_CODE = '1,0,0,0,1,0,0,0,1';
const ORIENT_TURNS = {
  x: [[1, 0, 0], [0, 0, -1], [0, 1, 0]],
  y: [[0, 0, 1], [0, 1, 0], [-1, 0, 0]],
  z: [[0, -1, 0], [1, 0, 0], [0, 0, 1]],
};

function orientCodeToMatrix3(code) {
  if (!code) return [[1, 0, 0], [0, 1, 0], [0, 0, 1]];
  const n = code.split(',').map(Number);
  if (n.length !== 9 || n.some(Number.isNaN)) return [[1, 0, 0], [0, 1, 0], [0, 0, 1]];
  return [[n[0], n[1], n[2]], [n[3], n[4], n[5]], [n[6], n[7], n[8]]];
}

function orientMatrix3ToCode(m) {
  const flat = [];
  for (let i = 0; i < 3; i++) for (let j = 0; j < 3; j++) flat.push(Math.round(m[i][j]));
  const code = flat.join(',');
  return code === ORIENT_IDENTITY_CODE ? '' : code;  // identity is stored/sent as empty
}

function orientMatMul(a, b) {
  const r = [[0, 0, 0], [0, 0, 0], [0, 0, 0]];
  for (let i = 0; i < 3; i++) {
    for (let j = 0; j < 3; j++) {
      let s = 0;
      for (let k = 0; k < 3; k++) s += a[i][k] * b[k][j];
      r[i][j] = s;
    }
  }
  return r;
}

// One +90 degree turn about a world axis: pre-multiply, M <- R_axis . M.
function orientTurn(code, axis) {
  return orientMatrix3ToCode(orientMatMul(ORIENT_TURNS[axis], orientCodeToMatrix3(code)));
}

// The nine ints as a Matrix4 (rotation only). set() takes row-major
// arguments, which is how the code is written.
function orientMatrix4(code) {
  const matrix = new THREE.Matrix4();
  if (!code) return matrix;
  const n = code.split(',').map(Number);
  if (n.length !== 9 || n.some(Number.isNaN)) return matrix;
  matrix.set(
    n[0], n[1], n[2], 0,
    n[3], n[4], n[5], 0,
    n[6], n[7], n[8], 0,
    0, 0, 0, 1,
  );
  return matrix;
}

// The file's filaments and their colors, from an element's
// data-viewer-colours, "1:#000000:1 2:#D6001C:0.25", each { code, opacity },
// or null for a model of one color, or of none, which is drawn in gray and
// has no Colors box.
function coloursFrom(element) {
  const colours = new Map();
  for (const item of (element.dataset.viewerColours || '').split(' ')) {
    const [filament, code, opacity] = item.split(':');
    if (/^#[0-9a-f]{6}$/i.test(code || '')) colours.set(Number(filament), { code, opacity: Number(opacity) || 1 });
  }
  return colours.size ? colours : null;
}

// The colors that a mesh brings itself, a STEP file's, as
// coloursFrom gives a page's: by the number the mesh has for each.
function coloursIn(mesh) {
  const colours = new Map();
  for (const { filament, code, opacity } of mesh.runs || []) if (code) colours.set(filament, { code, opacity });
  return colours.size ? colours : null;
}

// What an element says of its model for the two boxes: whether its mesh
// carries filaments and plates (a 3MF's does) or colors of its own (a STEP
// file's does), the file's colors, and where its color templates are asked
// for and saved.
function printedFrom(element) {
  return {
    marked: 'viewerMarks' in element.dataset,
    colours: coloursFrom(element),
    templatesUrl: element.dataset.viewerTemplates || '',
    csrf: element.dataset.viewerCsrf || '',
    onSaved: null,
  };
}

// A color is { code, name, opacity }: the file's has no name, and a missing
// pick no code. How opaque it is, 0 to 1, or solid.
function codeOf(colour) {
  return (colour && colour.code) || '';
}

function opacityOf(colour) {
  return (codeOf(colour) && colour.opacity) || 1;
}

class Viewer {
  constructor(container, { page = false, stateEl = null, orientation = '', save = null, printed = {} } = {}) {
    this.container = container;
    // Where data-viewer-state is written. On the pack page the canvas
    // mounts in an inner div but the state belongs on #detail-preview, so
    // the delegate and the tests can watch one element.
    this.stateEl = stateEl || container;
    this.page = page;
    this.disposed = false;
    this._frameQueued = false;
    // The saved orientation correction, empty for none. Held as a code
    // string and turned with integer maths (orientTurn), so repeated
    // turns never drift.
    this.orientation = orientation || '';
    // { url, csrf, onSaved } for an admin, or null. Its presence is what
    // draws the Turn/Reset/Save controls.
    this.save = save;
    // The file's own colors by filament, or null; the ones drawn now, or
    // null for gray; and each filament's material, made as it is drawn.
    this.marked = !!printed.marked;
    this.colours = (this.marked && printed.colours) || null;
    this.shown = this.colours;
    this.paints = new Map();
    // The file's color templates, each { id, label, colours }, once they
    // have come; the colors picked here, a Map as a template's, or null; and
    // the plate shown, 0 for all of them.
    this.templates = [];
    this.templatesUrl = (this.colours && printed.templatesUrl) || '';
    this.templatesCsrf = printed.csrf;
    this.onTemplateSaved = printed.onSaved;
    this.yours = null;
    this.plate = 0;
    if (this.marked) this._buildBoxes();

    this.canvas = document.createElement('canvas');
    container.appendChild(this.canvas);

    this.status = document.createElement('div');
    this.status.className = 'viewer-status';
    this.status.innerHTML =
      '<div class="progress-bar" hidden><div class="progress-bar-fill" style="width:0%"></div></div>' +
      '<span class="viewer-text"></span>' +
      '<div class="viewer-stats"></div>';
    container.appendChild(this.status);
    this.bar = this.status.querySelector('.progress-bar');
    this.fill = this.status.querySelector('.progress-bar-fill');
    this.text = this.status.querySelector('.viewer-text');
    this.stats = this.status.querySelector('.viewer-stats');

    // preserveDrawingBuffer so a test (and any snapshot) can read a pixel
    // back after the frame; the cost is negligible for one canvas.
    this.renderer = new THREE.WebGLRenderer({ canvas: this.canvas, antialias: true, alpha: true, preserveDrawingBuffer: true });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setClearColor(0x000000, 0);  // transparent, like the thumbnails

    THREE.Object3D.DEFAULT_UP.set(0, 0, 1);  // Z-up, BEFORE any camera/control/helper
    this.scene = new THREE.Scene();
    this.camera = new THREE.PerspectiveCamera(40, 1, 0.01, 100);
    this.scene.add(this.camera);

    // Camera-relative lights: children of the camera, aimed at the camera's
    // own origin, so they track the view exactly as VTK's camera lights do.
    this.scene.add(new THREE.AmbientLight(0xffffff, AMBIENT_INTENSITY * LIGHT_GAIN));
    for (const light of LIGHTS) {
      const directional = new THREE.DirectionalLight(0xffffff, light.intensity * LIGHT_GAIN);
      directional.position.set(...light.direction);
      directional.target = this.camera;
      this.camera.add(directional);
    }

    this.controls = new OrbitControls(this.camera, this.canvas);
    this.controls.enableDamping = true;
    this.controls.addEventListener('change', () => this._requestRender());

    this._onResize = () => this._resize();
    this.observer = new ResizeObserver(this._onResize);
    this.observer.observe(container);

    // The binary-STL parse runs here, off the main thread, so reading a
    // large model does not freeze the page. One classic worker per
    // viewer (importmaps do not reach a worker), torn down in dispose().
    this.worker = new Worker('/static/viewer-worker.js');

    if (this.save) this._buildControls();
  }

  _requestRender() {
    if (this._frameQueued || this.disposed || this.canvas.hidden) return;
    this._frameQueued = true;
    requestAnimationFrame(() => {
      this._frameQueued = false;
      if (this.disposed || this.canvas.hidden) return;
      const moving = this.controls.update();
      this._draw();
      if (moving) this._requestRender();  // keep going only while damping settles
    });
  }

  _resize() {
    const width = this.canvas.clientWidth;
    const height = this.canvas.clientHeight;
    if (!width || !height) return;  // a hidden canvas reports zero; nothing to draw
    this.renderer.setSize(width, height, false);
    this.camera.aspect = width / height;
    this.camera.updateProjectionMatrix();
    this._requestRender();
  }

  _setState(state) {
    this.stateEl.dataset.viewerState = state;
  }

  _showProgress(fraction) {
    this.bar.hidden = false;
    this.fill.style.width = fraction == null ? '100%' : `${Math.round(fraction * 100)}%`;
  }

  async load(url, sizeBytes, warning) {
    this._setState('loading');
    if (warning) this.text.textContent = warning;
    // The size the page gave, until the response says its own.
    this._downloadBytes = sizeBytes || 0;
    const started = performance.now();
    let buffer;
    try {
      buffer = await this._fetch(url);
    } catch (error) {
      if (this.disposed) return this;  // cancelled at the close, or failed with no one to tell
      return this._fail(error.message);
    }
    if (this.disposed) return this;  // finished behind a closed preview, for the browser's cache only
    const fetched = performance.now();

    this._setState('parsing');
    this.text.textContent = 'Preparing the model…';
    this.bar.hidden = true;

    let mesh;
    try {
      mesh = await this._parse(buffer);  // in the worker; the page stays responsive
    } catch (error) {
      if (this.disposed) return this;
      return this._fail(error.message);
    }
    if (this.disposed) return this;  // closed while it parsed: nothing to draw on
    const parsed = performance.now();

    this._build(mesh);
    const framed = performance.now();
    this._draw();
    const gl = this.renderer.getContext();
    gl.finish();
    const drawn = performance.now();

    this._setState('ready');
    this.text.textContent = '';
    if (this.controlBar) this.controlBar.hidden = false;
    this._told = {
      triangles: mesh.triangles,
      dropped: mesh.dropped,
      fetchMs: fetched - started,
      parseMs: parsed - fetched,
      firstFrameMs: drawn - framed,
    };
    this._writeStats(this._told);
    return this;
  }

  _parse(buffer) {
    // Transfer the fetched buffer INTO the worker (never copy - a copy
    // doubles the tab's peak memory for the length of the parse), and
    // receive positions and normals transferred back out.
    return new Promise((resolve, reject) => {
      this.worker.onmessage = (event) => {
        if (event.data.ok) resolve(event.data);
        else reject(new Error(event.data.error));
      };
      this.worker.onerror = (event) => reject(new Error(event.message || 'the parser worker failed'));
      this.worker.postMessage({ buffer, marked: this.marked }, [buffer]);
    });
  }

  async _fetch(url) {
    this._download = new AbortController();
    const response = await fetch(url, { signal: this._download.signal });
    if (!response.ok) throw new Error(await reasonFrom(response));
    const total = Number(response.headers.get('Content-Length')) || 0;
    if (total) {
      this._downloadBytes = total;
      // Closed before the response came, on the page's size: asked again
      // now the real one is known (a converted mesh is not its file's size).
      if (this.disposed) this._cancelLargeDownload();
    }
    const reader = response.body.getReader();
    const chunks = [];
    let received = 0;
    this._showProgress(total ? 0 : null);
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (this.disposed) {
        chunks.length = 0;  // read on only so the browser's cache gets it whole
        continue;
      }
      chunks.push(value);
      received += value.length;
      this._showProgress(total ? received / total : null);
    }
    this._download = null;
    if (this.disposed) return null;
    const bytes = new Uint8Array(received);
    let at = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, at);
      at += chunk.length;
    }
    return bytes.buffer;
  }

  _build(mesh) {
    // Keep the parsed positions and normals: every turn rebuilds the
    // oriented geometry from these, so repeated turns stay exact with no
    // float drift.
    this.mesh = mesh;
    if (this.marked && !this.colours) this.colours = this.shown = coloursIn(mesh);
    if (this.boxes) this._showBoxes();
    this._reorient();
  }

  // The part of the mesh that is shown: all of it, or one plate's stretch.
  _shownMesh() {
    if (!this.plate) return this.mesh;
    const runs = this.mesh.runs.filter((run) => run.plate === this.plate);
    const first = runs[0].first;
    const triangles = runs.reduce((sum, run) => sum + run.count, 0);
    return {
      positions: this.mesh.positions.subarray(first * 9, (first + triangles) * 9),
      normals: this.mesh.normals.subarray(first * 9, (first + triangles) * 9),
      triangles,
      runs: runs.map((run) => ({ ...run, first: run.first - first })),
    };
  }

  // Builds (or rebuilds) the drawn geometry from the parsed mesh under
  // the current orientation, then centres, frames and floors it. Called
  // once on load and again after every turn, reset or change of plate.
  _reorient() {
    if (!this.mesh) return;
    this._disposeObject();
    const mesh = this._shownMesh();

    let geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(mesh.positions.slice(), 3));
    geometry.setAttribute('normal', new THREE.BufferAttribute(mesh.normals.slice(), 3));

    // The correction, applied to the final geometry exactly where the
    // thumbnail renderer applies it (rendering/mesh_render, right after
    // the non-finite drop). applyMatrix4 rotates positions and normals.
    if (this.orientation) geometry.applyMatrix4(orientMatrix4(this.orientation));

    // Smooth shading: re-crease the normals at FEATURE_ANGLE, matching
    // the thumbnail (mesh_render._FEATURE_ANGLE), so the 3D view is not
    // faceted where the picture is smooth. toCreasedNormals is a
    // main-thread pass, so a very large mesh keeps the (rotated) flat
    // normals rather than freezing the page to smooth them.
    this.smoothShaded = mesh.triangles <= SMOOTH_SHADING_MAX_TRIANGLES;
    if (this.smoothShaded) {
      const creased = toCreasedNormals(geometry, THREE.MathUtils.degToRad(FEATURE_ANGLE_DEG));
      geometry.dispose();
      geometry = creased;
    }
    geometry.computeBoundingBox();
    geometry.computeBoundingSphere();

    // Centre on the bounding-box centre so a model exported far from the
    // origin does not jitter under float32 as it turns.
    const box = geometry.boundingBox;
    const centre = new THREE.Vector3();
    box.getCenter(centre);
    geometry.translate(-centre.x, -centre.y, -centre.z);

    if (!this.material) {
      this.material = new THREE.MeshPhongMaterial({
        color: MATERIAL_COLOR,
        specular: MATERIAL_SPECULAR,
        shininess: MATERIAL_SHININESS,
      });
    }
    this.object = new THREE.Mesh(geometry, this._isColoured() ? this._paint(geometry, mesh.runs) : this.material);
    this.scene.add(this.object);

    const radius = geometry.boundingSphere.radius || 1;
    // The page's line colour, read as the grid is drawn, so the grid is in
    // the theme the page is in. THREE.Color reads the stylesheet's hex as
    // it is written.
    const gridColor = new THREE.Color(getComputedStyle(document.documentElement).getPropertyValue('--line').trim());
    this.grid = new THREE.GridHelper(radius * GRID_WIDTH, 20, gridColor, gridColor);
    this.grid.rotation.x = Math.PI / 2;  // GridHelper lies in XZ; Z-up wants it in XY
    const below = (box.max.z - box.min.z) / 2 + radius * GRID_GAP;
    this.grid.position.z = -below;
    this.scene.add(this.grid);
    this.radius = radius;
    // Half the box that holds the model and the grid, around the origin.
    const side = (radius * GRID_WIDTH) / 2;
    this.halfBox = new THREE.Vector3(side, side, below);

    this._frame(radius);
  }

  // Whether the mesh holds a filament the page gave a color for.
  _isColoured() {
    return !!this.colours && !!this.mesh && !!this.mesh.runs
      && this.mesh.runs.some((run) => this.colours.has(run.filament));
  }

  // A material for each run of triangles, in the order the geometry's
  // groups name them. A filament has one for each layer, on every plate.
  _paint(geometry, runs) {
    const deepest = Math.max(1, ...this.mesh.runs.map((run) => run.layer));
    const slope = Math.min(LAYER_SLOPE, LAYERS_MOST / deepest);
    const materials = runs.map(({ filament, layer, first, count }, index) => {
      geometry.addGroup(first * 3, count * 3, index);
      const key = `${filament} ${layer}`;
      if (!this.paints.has(key)) {
        const material = this.material.clone();
        material.userData.filament = filament;
        material.polygonOffset = layer > 0;
        material.polygonOffsetFactor = -slope * layer;
        material.polygonOffsetUnits = -LAYER_STEPS * layer;
        this.paints.set(key, material);
      }
      return this.paints.get(key);
    });
    this._colour();
    return materials;
  }

  // Each filament's color as shown now: gray where there is none, and see
  // through where it is translucent. Then a solid shell shows its inside too:
  // it is seen from there through a translucent one.
  _colour() {
    const materials = [...this.paints.values()];
    for (const material of materials) {
      const colour = this.shown && this.shown.get(material.userData.filament);
      material.color.set(codeOf(colour) || MATERIAL_COLOR);
      material.opacity = opacityOf(colour);
      material.depthWrite = material.opacity === 1;
    }
    const any = materials.some((material) => material.opacity < 1);
    for (const material of materials) {
      const transparent = material.opacity < 1;
      const side = any && !transparent ? THREE.DoubleSide : THREE.FrontSide;
      if (material.transparent === transparent && material.side === side) continue;
      Object.assign(material, { transparent, side, needsUpdate: true });
    }
  }

  // Draws a frame. Of each translucent filament only the nearest surface is
  // drawn: with the far ones too, a detailed model is a tangle. One filament
  // comes after the other, each hidden by the solid ones alone, so a clear
  // sheet in front does not hide the colored panes behind it. Each needs a
  // depth buffer with the solid parts and itself in it.
  _draw() {
    if (this.halfBox) this._fitDepths();
    const { renderer, scene, camera } = this;
    const all = this.object && Array.isArray(this.object.material) ? [...new Set(this.object.material)] : [];
    const seen = all.filter((material) => material.transparent);
    if (!seen.length) {
      renderer.render(scene, camera);
      return;
    }
    const solid = all.filter((material) => !material.transparent).concat(this.grid.material);
    const set = (materials, values) => materials.forEach((material) => Object.assign(material, values));
    renderer.autoClear = false;
    renderer.clear();
    set(seen, { visible: false });
    renderer.render(scene, camera);
    const filaments = new Set(seen.map((material) => material.userData.filament));
    let first = true;
    for (const filament of filaments) {
      const own = seen.filter((material) => material.userData.filament === filament);
      if (!first) renderer.clearDepth();
      set(solid, { visible: !first, colorWrite: false });
      set(own, { visible: true, colorWrite: false, depthWrite: true });
      renderer.render(scene, camera);
      set(solid, { visible: false });
      set(own, { colorWrite: true, depthWrite: false });
      renderer.render(scene, camera);
      set(own, { visible: false });
      first = false;
    }
    set(solid, { visible: true, colorWrite: true });
    set(seen, { visible: true });
    renderer.autoClear = true;
  }

  // Draws the model in `colours`, a Map by filament, or in gray for null. A
  // filament with no code, which a template has no pick for, is gray too.
  showColours(colours) {
    this.shown = colours;
    this._colour();
    this._writeSwatches();
    this._requestRender();
  }

  // Above the view: the Colors box with a square for each color drawn, and
  // the Plate box. A model with colors keeps their room from the start, so
  // nothing moves as it is drawn; for the rest only its mesh tells whether
  // it has plates to choose from.
  _buildBoxes() {
    const make = (words) => {
      const label = document.createElement('label');
      const select = document.createElement('select');
      select.autocomplete = 'off';
      label.append(words, select);
      return select;
    };
    this.colourBox = make('Colors: ');
    this.colourBox.addEventListener('change', () => this._pickColours());
    this.swatches = document.createElement('span');
    this.swatches.className = 'viewer-swatches';
    this.plateBox = make('Plate: ');
    this.plateBox.addEventListener('change', () => this.showPlate(Number(this.plateBox.value)));
    this.boxes = document.createElement('div');
    this.boxes.className = 'viewer-colours is-waiting';
    this.boxes.hidden = !this.colours;
    this.boxes.append(this.colourBox.parentNode, this.swatches, this.plateBox.parentNode);
    this.container.appendChild(this.boxes);
    this._writeColourBox();
    if (this.templatesUrl) this.loadTemplates();
  }

  // The mesh has come: which of the two boxes it has something for.
  _showBoxes() {
    const plates = [...new Set((this.mesh.runs || []).map((run) => run.plate))].filter((plate) => plate > 0);
    const coloured = this._isColoured();
    this.plateBox.replaceChildren(
      new Option('All plates', '0'), ...plates.map((plate) => new Option(`Plate ${plate}`, String(plate))),
    );
    this.plateBox.parentNode.hidden = plates.length < 2;
    this.colourBox.parentNode.hidden = !coloured;
    this.swatches.hidden = !coloured;
    this.boxes.hidden = !coloured && plates.length < 2;
    this.boxes.classList.remove('is-waiting');
    this._writeSwatches();
  }

  // The file's color templates, asked for as the view opens and again once
  // one is saved or deleted on the model's page. The view does without them
  // when they do not come.
  async loadTemplates() {
    let templates;
    try {
      const response = await fetch(this.templatesUrl);
      if (!response.ok) return;
      ({ templates } = await response.json());
    } catch (error) {
      return;
    }
    if (!this.disposed) this._takeTemplates(templates);
  }

  _takeTemplates(templates) {
    this.templates = templates.map((template) => ({
      ...template, colours: new Map(template.colours.map((colour) => [colour.filament, colour])),
    }));
    this._writeColourBox();
  }

  _writeColourBox(picked = this.colourBox.value || 'file') {
    const choices = [new Option('As designed', 'file')];
    if (this.templates.length) {
      const group = document.createElement('optgroup');
      group.label = 'Color templates';
      group.append(...this.templates.map((template) => new Option(template.label, String(template.id))));
      choices.push(group);
    }
    if (this.yours) choices.push(new Option('Your colors', 'yours'));
    choices.push(new Option('Gray', 'gray'));
    this.colourBox.replaceChildren(...choices);
    this.colourBox.value = picked;
    if (this.colourBox.selectedIndex < 0) {  // the template shown was deleted
      this.colourBox.value = 'file';
      this._pickColours();
    }
  }

  _pickColours() {
    const picked = this.colourBox.value;
    const template = this.templates.find(({ id }) => String(id) === picked);
    this.showColours(
      picked === 'gray' ? null : picked === 'yours' ? this.yours : template ? template.colours : this.colours,
    );
    this._followPicker();
  }

  // The box to pick a color in, beside the view: opened by a color's
  // square, and closed by the same one, its own button or Escape.
  _pressSquare(filament) {
    if (this.picker && this.picking === filament) {
      this.picker.close();
      return;
    }
    this.picking = filament;
    if (!this.picker) {
      this.picker = new ColourPicker({
        onPick: (colour) => this.pickColour(this.picking, colour),
        onOpacity: (opacity) => this._setOpacity(this.picking, opacity),
        onFile: () => {
          const [own, now] = [this.colours.get(this.picking), this.shown.get(this.picking)];
          if (codeOf(now) !== own.code || opacityOf(now) !== own.opacity) this.pickColour(this.picking, { ...own });
          this._followPicker();
        },
        onSave: this.templatesUrl ? (name) => this._saveColours(name) : null,
        onClose: () => this._pickerClosed(),
      });
      this.container.classList.add('is-picking');
      this.container.appendChild(this.picker.element);
    }
    this._followPicker();
    this._writeSwatches();
    this.picker.hex.focus();
    this.picker.hex.select();
  }

  // The box shows the color its square has now, and goes with the square:
  // in gray there is none, nor on a plate the filament is not on.
  _followPicker() {
    if (!this.picker) return;
    if (!this._squareOf(this.picking)) {
      this.picker.close();
      return;
    }
    const now = this.shown.get(this.picking);
    const colour = codeOf(now) ? now : this.colours.get(this.picking);
    this.picker.show(colour.code, opacityOf(colour), this.colourBox.value === 'yours');
  }

  _pickerClosed() {
    this.picker = null;
    this.container.classList.remove('is-picking');
    if (this.disposed) return;
    this._writeSwatches();
    const square = this._squareOf(this.picking);
    if (square) square.focus();
  }

  // One filament in another color. The colors shown become "Your colors",
  // those of a template as the template has them (`kept`), so that they are
  // saved with their filaments.
  pickColour(filament, colour) {
    this._makeYours();
    this.yours.set(filament, colour);
    this._showYours();
  }

  // The color as it is, made as opaque as set: a filament stays that
  // filament. A missing pick becomes the file's color, which the box shows.
  _setOpacity(filament, opacity) {
    this._makeYours();
    const now = this.yours.get(filament);
    const colour = codeOf(now) ? now : this.colours.get(filament);
    this.yours.set(filament, { ...colour, opacity, set: true });
    this._showYours();
  }

  _showYours() {
    this.showColours(this.yours);
    if (this.picker) this.picker.setSaveable(true);
  }

  _makeYours() {
    if (this.colourBox.value !== 'yours') {
      const kept = this.shown === this.colours ? null : this.colourBox.value;
      this.yours = new Map([...this.colours].map(([slot, colour]) => [
        slot, kept ? { code: '', name: 'No pick', ...this.shown.get(slot), kept } : { ...colour },
      ]));
      this._writeColourBox('yours');
    }
  }

  async _saveColours(name) {
    const body = new FormData();
    body.set('csrf_token', this.templatesCsrf);
    body.set('name', name);
    for (const [slot, colour] of this.yours) {
      if (colour.kept) body.set(`kept_${slot}`, colour.kept);
      if (colour.filament && !colour.kept) body.set(`filament_${slot}`, colour.filament);
      if (colour.code) body.set(`colour_${slot}`, colour.code);
      // A filament has an opacity of its own, a color without one has not.
      if (colour.set || (colour.code && !colour.filament && !colour.kept)) body.set(`opacity_${slot}`, colour.opacity);
    }
    const response = await fetch(`${this.templatesUrl}/view`, { method: 'POST', body });
    if (!response.ok) throw new Error(await reasonFrom(response, 'The template could not be saved'));
    const { id, templates } = await response.json();
    if (this.disposed) return;
    // The template takes the place of the colors picked for it.
    this.yours = null;
    this.colourBox.value = 'file';
    this._takeTemplates(templates);
    this.colourBox.value = String(id);
    this._pickColours();
    if (this.onTemplateSaved) this.onTemplateSaved();
  }

  _squareOf(filament) {
    return this.swatches.querySelector(`[data-filament="${filament}"]`);
  }

  // A square for each of the file's colors on what is shown, in the color
  // it is drawn in; a dashed one where a template has none for it. A press
  // changes the color.
  _writeSwatches() {
    const drawn = new Set(this.mesh && this.mesh.runs ? this._shownMesh().runs.map((run) => run.filament) : []);
    const filaments = this.shown ? [...this.colours.keys()].filter((filament) => drawn.has(filament)) : [];
    this.swatches.replaceChildren(...filaments.map((filament) => {
      const colour = this.shown.get(filament);
      const code = codeOf(colour);
      const swatch = document.createElement('button');
      swatch.type = 'button';
      swatch.className = code ? 'colour-swatch' : 'colour-swatch is-none';
      const opacity = opacityOf(colour);
      if (code) paintSquare(swatch, code, opacity);
      const said = opacity < 1 ? `, ${Math.round(opacity * 100)}% opacity` : '';
      swatch.title = [(colour && colour.name) || (colour ? '' : 'No pick'), code + said].filter(Boolean).join(' ');
      swatch.setAttribute('aria-label', `Change this color: ${swatch.title}`);
      swatch.setAttribute('aria-expanded', String(!!this.picker && this.picking === filament));
      swatch.dataset.filament = filament;
      swatch.addEventListener('click', () => this._pressSquare(filament));
      return swatch;
    }));
  }

  // Shows one plate, or all of them for 0, framed anew. A plate can be
  // smooth where the whole file is too large to be (_reorient).
  showPlate(plate) {
    this.plate = plate;
    this._reorient();
    this._writeSwatches();
    if (this._told) this._writeStats({ ...this._told, triangles: this._shownMesh().triangles });
    if (this.picker && !this._squareOf(this.picking)) this.picker.close();
    this._requestRender();
  }

  // Removes and frees the current mesh and grid, so a re-orient does not
  // leak a geometry or a GPU buffer per turn.
  _disposeObject() {
    if (this.object) {
      this.scene.remove(this.object);
      this.object.geometry.dispose();
      this.object = null;
    }
    if (this.grid) {
      this.scene.remove(this.grid);
      this.grid.geometry.dispose();
      this.grid.material.dispose();
      this.grid = null;
    }
  }

  _frame(radius) {
    const fov = THREE.MathUtils.degToRad(this.camera.fov);
    const distance = (radius * (1 + FRAME_MARGIN)) / Math.sin(fov / 2);
    const direction = new THREE.Vector3(...CAMERA_DIRECTION).normalize();
    this.camera.position.copy(direction.multiplyScalar(distance));
    this.controls.target.set(0, 0, 0);
    this.controls.update();
    this._resize();
  }

  // The camera draws what lies between two distances. They follow it to the
  // near and the far side of the model and its grid: fixed ones cut the model
  // open as the camera came closer, and hid it as the camera went away. The
  // grid reaches closer than the model does, and may end a tenth of the way
  // to it: a nearer limit takes depth steps from the model's thin layers.
  _fitDepths() {
    const { camera, halfBox } = this;
    const ahead = camera.getWorldDirection(new THREE.Vector3());
    const middle = -camera.position.dot(ahead);
    const reach = Math.abs(ahead.x) * halfBox.x + Math.abs(ahead.y) * halfBox.y + Math.abs(ahead.z) * halfBox.z;
    const toModel = camera.position.length() - this.radius;
    camera.near = Math.max(middle - reach, toModel / 10, this.radius * NEAREST);
    camera.far = Math.max(middle + reach, camera.near * 2);
    camera.updateProjectionMatrix();
  }

  // The admin control bar: turn the model about each world axis, reset, and
  // save. Hidden until the model has loaded so a reader cannot turn nothing.
  _buildControls() {
    const bar = document.createElement('div');
    bar.className = 'viewer-controls';
    bar.hidden = true;
    const make = (label, title, handler) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = label;
      if (title) button.title = title;
      button.addEventListener('click', handler);
      bar.appendChild(button);
      return button;
    };
    make('Turn X', 'Turn 90° about the left-right axis', () => this._turn('x'));
    make('Turn Y', 'Turn 90° about the front-back axis', () => this._turn('y'));
    make('Turn Z', 'Turn 90° about the up axis', () => this._turn('z'));
    this.resetButton = make('Reset', 'Back to the file’s own orientation', () => this._reset());
    this.saveButton = make('Save', 'Save this orientation for everyone', () => this._saveOrientation());
    this.saveStatus = document.createElement('span');
    this.saveStatus.className = 'viewer-save-status';
    bar.appendChild(this.saveStatus);
    this.container.appendChild(bar);
    this.controlBar = bar;
    this._syncControls();
  }

  _syncControls() {
    if (this.resetButton) this.resetButton.disabled = !this.orientation;
  }

  _turn(axis) {
    this.orientation = orientTurn(this.orientation, axis);
    this._clearSaveStatus();
    this._syncControls();
    this._reorient();
    this._requestRender();
  }

  _reset() {
    if (!this.orientation) return;
    this.orientation = '';
    this._clearSaveStatus();
    this._syncControls();
    this._reorient();
    this._requestRender();
  }

  _clearSaveStatus() {
    if (this.saveStatus) {
      this.saveStatus.textContent = '';
      this.saveStatus.classList.remove('is-error', 'is-ok');
    }
  }

  async _saveOrientation() {
    if (!this.save) return;
    this.saveButton.disabled = true;
    this.saveStatus.classList.remove('is-error', 'is-ok');
    this.saveStatus.textContent = 'Saving…';
    const body = new FormData();
    body.set('orientation', this.orientation);  // empty = identity, stored as NULL
    body.set('csrf_token', this.save.csrf || '');
    try {
      const response = await fetch(this.save.url, { method: 'POST', body });
      if (!response.ok) throw new Error(await reasonFrom(response));
      const rowHtml = await response.text();
      this.saveStatus.classList.add('is-ok');
      this.saveStatus.textContent = 'Saved';
      // The modal case hands the fresh row back to its opener to swap
      // into the list and close; the page case has no row and just says
      // "Saved" (a reload draws it already upright).
      if (typeof this.save.onSaved === 'function') this.save.onSaved(rowHtml);
    } catch (error) {
      this.saveStatus.classList.add('is-error');
      this.saveStatus.textContent = error.message || 'Could not save';
    } finally {
      this.saveButton.disabled = false;
    }
  }

  _writeStats({ triangles, dropped, fetchMs, parseMs, firstFrameMs }) {
    const heapMb = performance.memory ? Math.round(performance.memory.usedJSHeapSize / 1e6) : null;
    const shading = this.smoothShaded ? 'smooth' : 'flat';
    Object.assign(this.stats.dataset, {
      triangles: String(triangles),
      dropped: String(dropped),
      fetchMs: String(Math.round(fetchMs)),
      parseMs: String(Math.round(parseMs)),
      firstFrameMs: String(Math.round(firstFrameMs)),
      shading,
    });
    if (heapMb != null) this.stats.dataset.heapMb = String(heapMb);
    // The times are the tests' and a developer's, so they stay in the
    // attributes; a person reads the size of the mesh.
    const left = dropped ? `, ${dropped.toLocaleString()} damaged and left out` : '';
    const coarse = this.mesh.coarse
      ? '. Shown at a lower precision: the full precision needs too much memory or time.' : '';
    this.stats.textContent = `${triangles.toLocaleString()} triangles${left}${coarse}`;
  }

  _fail(message) {
    this._setState('error');
    this.status.classList.add('is-error');
    this.bar.hidden = true;
    this.text.textContent = message || 'The 3D view could not be loaded';
    return this;
  }

  // Draws a frame and reads one pixel at (u, v) in [0, 1] from the
  // bottom-left. Used by the browser test to prove something was drawn.
  sample(u, v) {
    this._draw();
    const gl = this.renderer.getContext();
    const width = gl.drawingBufferWidth;
    const height = gl.drawingBufferHeight;
    const pixel = new Uint8Array(4);
    gl.readPixels(Math.floor(u * width), Math.floor(v * height), 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, pixel);
    return Array.from(pixel);
  }

  // A download that cannot be left to finish behind a closed preview is
  // cancelled: one over the cut-off, or one whose size is not known.
  _cancelLargeDownload() {
    const bytes = this._downloadBytes || 0;
    if (this._download && !(bytes > 0 && bytes <= FINISH_AFTER_CLOSE_MAX_BYTES)) this._download.abort();
  }

  dispose() {
    this.disposed = true;
    if (this.picker) this.picker.close();
    this._cancelLargeDownload();
    this.observer.disconnect();
    this.controls.dispose();
    if (this.worker) this.worker.terminate();
    this._disposeObject();
    if (this.material) this.material.dispose();
    for (const material of this.paints.values()) material.dispose();
    this.renderer.dispose();
    // The WebGL context goes now, not when the collector gets to it: a
    // browser keeps about 16, and every open makes one.
    this.renderer.forceContextLoss();
  }
}

async function reasonFrom(response, otherwise = 'The model could not be loaded') {
  try {
    const body = await response.json();
    if (body && body.detail) return body.detail;
  } catch (error) {
    // not JSON
  }
  return `${otherwise} (${response.status})`;
}

// { url, csrf, onSaved } from an element's data-viewer-save/csrf, or null
// when the reader is not an admin (only admins carry those attributes).
function saveConfigFrom(element, onSaved) {
  if (!element.dataset.viewerSave) return null;
  return { url: element.dataset.viewerSave, csrf: element.dataset.viewerCsrf || '', onSaved: onSaved || null };
}

// Swap the model's row in the list for the freshly rendered one the save
// returned, then bust its thumbnail so the corrected picture loads even
// if the browser still holds the old one within its cache window.
function swapRow(button, rowHtml) {
  const row = button.closest('tr');
  if (!row || !row.parentNode) return;
  const id = row.id;
  row.outerHTML = rowHtml;
  const fresh = id ? document.getElementById(id) : null;
  const image = fresh ? fresh.querySelector('.thumb-cell img') : null;
  if (image) image.src = `${image.src.split('?')[0]}?t=${Date.now()}`;
}

// The full-window page. `root` carries the load URL and size and holds a
// [data-viewer-start] button; the click builds the viewer inside it. An
// admin's root also carries the orientation save URL and CSRF token.
export function mountViewer(root) {
  const start = root.querySelector('[data-viewer-start]');
  if (!start) return;
  start.addEventListener('click', () => {
    start.hidden = true;
    const viewer = new Viewer(root, {
      page: true,
      orientation: root.dataset.viewerOrientation || '',
      save: saveConfigFrom(root, null),  // no row to swap on this page; just "Saved"
      // One saved in the view is listed under it, whose boxes stay as they are.
      printed: { ...printedFrom(root), onSaved: () => window.htmx.trigger('#colour-matches-form', 'change') },
    });
    root.viewer = viewer;
    // The page has the model's color templates under the view: one saved or
    // deleted there is in the Colors box at once.
    if (viewer.templatesUrl) {
      document.addEventListener('htmx:afterRequest', (event) => {
        const { requestConfig, successful } = event.detail;
        if (successful && requestConfig.verb === 'post' && requestConfig.path.startsWith(viewer.templatesUrl)) {
          viewer.loadTemplates();
        }
      });
    }
    viewer.load(root.dataset.viewerLoad, Number(root.dataset.viewerSize), root.dataset.viewerWarning);
  });
}

// A floating 3D preview over the current page, opened from a model row's
// "3D" button so the list is never left behind (the full-window page is
// still there for a deep link). It shares the modal chrome with the
// large-thumbnail preview through window.omnichestOpenModal (base.html): one at
// a time, dismissed by the close button, the backdrop or Escape, and
// dismissing disposes the viewer so its worker and WebGL context go too.
export function openModal(button) {
  if (typeof window.omnichestOpenModal !== 'function') return null;  // base.html defines it
  let handle = null;
  // An admin's Save hands the fresh row back here: swap it into the list
  // and close the modal, so the corrected thumbnail is on screen at once.
  const save = saveConfigFrom(button, (rowHtml) => {
    swapRow(button, rowHtml);
    if (handle) handle.close();
  });
  handle = window.omnichestOpenModal({
    title: button.dataset.viewerName || '3D preview',
    build(body) {
      body.classList.add('viewer');  // .modal-body.viewer sizes the square canvas
      const viewer = new Viewer(body, {
        stateEl: body,
        orientation: button.dataset.viewerOrientation || '',
        save,
        printed: printedFrom(button),
      });
      body.viewer = viewer;  // reachable for a snapshot or a test, like the other mounts
      viewer.load(button.dataset.viewerModal, Number(button.dataset.viewerSize), button.dataset.viewerWarning);
      return () => viewer.dispose();
    },
  });
  return handle;
}
