// The binary-STL parser, off the main thread. A classic worker with NO
// imports — importmaps do not apply inside workers, so `three` is not
// reachable here and every vector is plain arithmetic. viewer.js transfers
// the fetched ArrayBuffer in and receives `positions` and `normals`
// transferred back, so a 200 MB model no longer freezes the page while it is
// read.

const HEADER_BYTES = 80;
const COUNT_BYTES = 4;
const RECORD_BYTES = 50;

// Binary STL: an 80-byte header, a uint32 triangle count, then 50 bytes
// per triangle — a 12-byte normal (ignored; many exporters write zeros),
// 36 bytes of three vertices, 2 attribute bytes. The records do not align
// to four bytes, so a Float32Array view is impossible; read floats one at
// a time through a DataView. Non-finite triangles are dropped, as
// mesh_render does, so the 3D view and the thumbnail draw the same ones.
//
// `marked` is a mesh the server made of a 3MF: only then do the attribute bytes
// mean anything, the triangle's filament in the low one and its plate in the high
// one. Some programs write colors of their own there. The triangles come back
// plate by plate, and in a plate filament by filament, and `runs` names them: {
// plate, filament, layer, first, count }, counted in triangles. So a plate is one
// stretch of the arrays, and the viewer draws a run with one material: changing a
// color touches no triangle. Such a mesh holds each triangle's layer too, as the
// first number of its normal: which of two parts in one place is printed there
// (rendering/threemf_view.py). A run is of one layer.
//
// A mesh made of a STEP or IGES file is marked too, a filament for each color in the
// file, and the two numbers after the layer are that color (rendering/cad_mesh.py):
// 0xRRGGBB and 1 more, 0 for none, and how opaque it is. Its run then says `code` and
// `opacity`. `coarse`: such a mesh's header says that the file was read at a lower
// precision.
function parseBinaryStl(buffer, marked) {
  const view = new DataView(buffer);
  if (buffer.byteLength < HEADER_BYTES + COUNT_BYTES) throw new Error('not a binary STL: too short');
  const count = view.getUint32(HEADER_BYTES, true);
  if (buffer.byteLength !== HEADER_BYTES + COUNT_BYTES + count * RECORD_BYTES) {
    throw new Error('not a binary STL: size does not match its triangle count');
  }
  const positions = new Float32Array(count * 9);
  const normals = new Float32Array(count * 9);
  const v = new Float64Array(9);
  const place = marked ? markPlaces(view, count) : null;
  let kept = 0;
  let dropped = 0;
  for (let t = 0; t < count; t++) {
    let offset = HEADER_BYTES + COUNT_BYTES + t * RECORD_BYTES + 12;  // skip the file's normal
    let finite = true;
    for (let i = 0; i < 9; i++) {
      const value = view.getFloat32(offset, true);
      offset += 4;
      if (!Number.isFinite(value)) finite = false;
      v[i] = value;
    }
    if (!finite) { dropped++; continue; }  // drop non-finite triangles
    const base = (place ? place.next[layerAt(view, offset - 48)][view.getUint16(offset, true)]++ : kept) * 9;
    positions[base] = v[0]; positions[base + 1] = v[1]; positions[base + 2] = v[2];
    positions[base + 3] = v[3]; positions[base + 4] = v[4]; positions[base + 5] = v[5];
    positions[base + 6] = v[6]; positions[base + 7] = v[7]; positions[base + 8] = v[8];
    // A flat face normal for all three corners. Smooth shading, when it
    // applies, is re-creased on the main thread from the positions
    // (viewer.js), so these are used only when a mesh is too large to
    // crease.
    const abx = v[3] - v[0], aby = v[4] - v[1], abz = v[5] - v[2];
    const acx = v[6] - v[0], acy = v[7] - v[1], acz = v[8] - v[2];
    let nx = aby * acz - abz * acy;
    let ny = abz * acx - abx * acz;
    let nz = abx * acy - aby * acx;
    const length = Math.hypot(nx, ny, nz);
    if (length > 0) { nx /= length; ny /= length; nz /= length; }
    for (let corner = 0; corner < 3; corner++) {
      normals[base + corner * 3] = nx;
      normals[base + corner * 3 + 1] = ny;
      normals[base + corner * 3 + 2] = nz;
    }
    kept++;
  }
  // subarray shares the over-allocated buffer; its `.buffer` is the whole
  // count*9 allocation, which is what gets transferred. The unused tail
  // (when triangles were dropped) is spare capacity, never read.
  return {
    positions: positions.subarray(0, kept * 9),
    normals: normals.subarray(0, kept * 9),
    triangles: kept,
    dropped,
    runs: place ? place.runs : null,
    coarse: marked && headerSays(buffer, 'lower precision'),
  };
}

function headerSays(buffer, words) {
  return String.fromCharCode(...new Uint8Array(buffer, 0, HEADER_BYTES)).includes(words);
}

// Where the triangles of each mark, a filament on a plate, and each layer
// go: counted first, so they are written straight to their place and the mesh
// is never held twice. A triangle that will be dropped is not counted.
const MARKS = 65536;

// The layer in the normal that starts at `offset`: a whole number to 255.
function layerAt(view, offset) {
  return view.getFloat32(offset, true) & 0xff;
}

// The color in the normal that starts at `offset`, or null.
function colourAt(view, offset) {
  const rgb = view.getFloat32(offset + 4, true) - 1;
  if (!(rgb >= 0 && rgb <= 0xffffff)) return null;
  return { code: `#${rgb.toString(16).padStart(6, '0').toUpperCase()}`, opacity: view.getFloat32(offset + 8, true) };
}

function markPlaces(view, count) {
  const held = [];
  const colours = new Map();  // each mark's, from its first triangle
  for (let t = 0; t < count; t++) {
    const offset = HEADER_BYTES + COUNT_BYTES + t * RECORD_BYTES + 12;
    let finite = true;
    for (let i = 0; i < 9 && finite; i++) finite = Number.isFinite(view.getFloat32(offset + i * 4, true));
    if (!finite) continue;
    const layer = layerAt(view, offset - 12);
    if (!held[layer]) held[layer] = new Uint32Array(MARKS);
    const mark = view.getUint16(offset + 36, true);
    if (!held[layer][mark]++ && !colours.has(mark)) colours.set(mark, colourAt(view, offset - 12));
  }
  const next = held.map(() => new Uint32Array(MARKS));
  const runs = [];
  let first = 0;
  for (let mark = 0; mark < MARKS; mark++) {
    held.forEach((counts, layer) => {
      next[layer][mark] = first;
      if (counts[mark]) {
        runs.push({ plate: mark >> 8, filament: mark & 0xff, layer, first, count: counts[mark], ...colours.get(mark) });
      }
      first += counts[mark];
    });
  }
  return { next, runs };
}

self.onmessage = (event) => {
  const { buffer, marked } = event.data;
  try {
    const mesh = parseBinaryStl(buffer, marked);
    self.postMessage(
      {
        ok: true, positions: mesh.positions, normals: mesh.normals,
        triangles: mesh.triangles, dropped: mesh.dropped, runs: mesh.runs, coarse: mesh.coarse,
      },
      [mesh.positions.buffer, mesh.normals.buffer],
    );
  } catch (error) {
    self.postMessage({ ok: false, error: error.message });
  }
};
