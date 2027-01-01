# Model formats

The tool recognizes 78 kinds of model file. It opens 26 of them in the 3D view, and
shows a thumbnail of 19 more.

- **3D**: the tool reads the model itself, draws the thumbnail, and opens the model in
  the 3D view. A slicer project saved as `.3mf` is shown in its filament colors, and a
  STEP file in the colors of its parts. Every other model is shown in one color,
  without textures.
- **Thumbnail** without 3D: the tool cannot read the model, and shows the picture that
  the program saved with it. A file saved without a picture has no thumbnail.

Everything else works the same for every format. The tool counts the file as a model,
finds it by name, finds identical copies, and lets you download it, mark it as a
favorite and record its prints. **Open…** opens a model in your slicer if the slicer
can read the format: see [Opening models in your slicer](slicer.md).

## All formats

| Format                     | Extensions                        | 3D | Thumbnail | Comments |
|----------------------------|-----------------------------------|:---:|:---:|---|
| STL                        | `.stl`                            | ✅ | ✅ | Binary and text files |
| 3MF                        | `.3mf`                            | ✅ | ✅ | The thumbnail is the picture saved in the file, if there is one. The 3D view leaves out cut-outs, modifiers and support blockers, and does not show a filament change at a layer |
| OBJ                        | `.obj`                            | ✅ | ✅ | |
| FBX                        | `.fbx`                            | ✅ | ✅ | Old and new versions of FBX |
| Blender                    | `.blend`                          | ✅ | ✅ | Files from some versions of Blender cannot be read. A shape made by a modifier may be missing |
| STEP                       | `.step`, `.stp`                   | ✅ | ✅ | Single parts and assemblies |
| IGES                       | `.igs`, `.iges`                   | ✅ | ✅ | Single parts and assemblies, in one color |
| CHITUBOX project           | `.chitubox`                       | ✅ | ✅ | Every model on the plate, with its supports |
| Simplify3D project         | `.factory`                        | ✅ | ✅ | Every model on the plate, without its supports |
| MakerBot Desktop project   | `.thing`                          | ✅ | ✅ | Every model on the plate |
| Support layout             | `.ags`                            | ✅ | ✅ | The model, without its supports |
| AMF                        | `.amf`                            | ✅ | ✅ | Every model on the plate |
| 3DXML                      | `.3dxml`                          | ✅ | ✅ | Single parts. An assembly of several parts is not shown |
| glTF, binary               | `.glb`                            | ✅ | ✅ | |
| 3D Studio                  | `.3ds`                            | ✅ | ✅ | |
| Collada                    | `.dae`                            | ✅ | ✅ | |
| PLY                        | `.ply`                            | ✅ | ✅ | |
| X3D                        | `.x3d`                            | ✅ | ✅ | |
| DirectX                    | `.x`                              | ✅ | ✅ | |
| LightWave                  | `.lwo`                            | ✅ | ✅ | |
| trueSpace                  | `.cob`                            | ✅ | ✅ | |
| Source engine              | `.smd`                            | ✅ | ✅ | |
| MikuMikuDance              | `.pmx`                            | ✅ | ✅ | |
| VRM avatar                 | `.vrm`                            | ✅ | ✅ | |
| Lychee Slicer              | `.lys`, `.lyt`                    | ❌ | ✅ | Saved picture of the model with its supports |
| PreForm                    | `.form`                           | ❌ | ✅ | Saved picture of the build plate |
| ZBrush                     | `.ztl`, `.zpr`, `.zbp`            | ❌ | ✅ | Saved picture of the model |
| SolidWorks                 | `.sldprt`, `.sldasm`              | ❌ | ✅ | Saved picture of the part or the assembly |
| Autodesk Inventor part     | `.ipt`                            | ❌ | ✅ | Saved picture of the part |
| Autodesk Fusion design     | `.f3d`                            | ❌ | ✅ | Saved picture of the design |
| Autodesk 123D Design       | `.123dx`                          | ❌ | ✅ | Saved picture of the design |
| CATIA part                 | `.catpart`                        | ❌ | ✅ | Saved picture of the part |
| FreeCAD                    | `.fcstd`                          | ❌ | ✅ | Saved picture of the part, if FreeCAD is set to save one |
| Rhino                      | `.3dm`                            | ❌ | ✅ | Saved picture of the last view |
| SketchUp                   | `.skp`                            | ❌ | ✅ | Saved picture of the model |
| Cinema 4D                  | `.c4d`                            | ❌ | ✅ | Saved picture of the last view |
| 3ds Max                    | `.max`                            | ❌ | ✅ | Saved picture of the last view |
| Marmoset                   | `.mview`                          | ❌ | ✅ | Saved picture of the scene |
| DAZ Studio                 | `.duf`                            | ❌ | ✅ | The picture beside the file, with the same name |
| Parasolid                  | `.x_t`, `.x_b`                    | ❌ | ❌ | |
| ACIS                       | `.sat`                            | ❌ | ❌ | |
| JT                         | `.jt`                             | ❌ | ❌ | |
| Autodesk Inventor assembly | `.iam`                            | ❌ | ❌ | |
| Autodesk Fusion archive    | `.f3z`                            | ❌ | ❌ | |
| CATIA assembly             | `.catproduct`                     | ❌ | ❌ | |
| OpenSCAD                   | `.scad`                           | ❌ | ❌ | |
| Maya                       | `.mb`, `.ma`                      | ❌ | ❌ | |
| Modo                       | `.lxo`                            | ❌ | ❌ | |
| Meshmixer                  | `.mix`                            | ❌ | ❌ | |
| Pepakura                   | `.pdo`                            | ❌ | ❌ | |
| glTF, text                 | `.gltf`                           | ❌ | ❌ | |
| VRML                       | `.wrl`, `.vrml`                   | ❌ | ❌ | |
| USD                        | `.usd`, `.usda`, `.usdc`, `.usdz` | ❌ | ❌ | |
| Alembic                    | `.abc`                            | ❌ | ❌ | |
| Imagine                    | `.iob`                            | ❌ | ❌ | |
| Source engine, compiled    | `.mdl`                            | ❌ | ❌ | |
| XNALara                    | `.mesh`                           | ❌ | ❌ | |
| NinjaRipper                | `.rip`                            | ❌ | ❌ | |
| MikuMikuDance, older       | `.pmd`                            | ❌ | ❌ | |
| Metasequoia                | `.mqo`, `.mqoz`                   | ❌ | ❌ | |
| Sketchfab                  | `.osgjs`                          | ❌ | ❌ | |
| Formware 3D                | `.fw3d`                           | ❌ | ❌ | |
| FlashPrint                 | `.fpp`                            | ❌ | ❌ | |
| Netfabb                    | `.fabbproject`                    | ❌ | ❌ | |
| Materialise Magics         | `.mgx`                            | ❌ | ❌ | |

## Large models

How large a model can be depends on the hardware, mostly on its memory:

- **Thumbnail**: the server draws the thumbnail, and needs enough free memory for
  the model. For example, an STL file of 1 GB needs about 6 GB. With enough
  memory, the tool can draw a model of any size. By default, a model may use 75%
  of the free memory. To change this limit, see **Maximum rendering RAM usage** in
  [Settings](settings.md). The tool skips a model that needs more memory, and tries
  the model again the next time the tool draws thumbnails. A Blender file is an
  exception: if the file needs too much memory, its thumbnail is the picture that
  Blender saved in the file. That thumbnail stays, even if more memory is free
  later. A Blender file without a picture is skipped like any other model.
- **3D**: your browser loads the whole model into the memory of your computer. To
  keep the browser from running out of memory, the tool does not open a model
  larger than 1 GB. An admin can raise or remove this limit with
  `OMNICHEST_VIEWER_MAX_MODEL_BYTES`: see [the container's
  settings](settings.md#in-the-containers-settings). The limit applies to the model
  as the browser receives it, which is often larger than the file. The server first
  converts every model that is not a binary STL file, and needs enough free memory
  for the conversion. **Maximum rendering RAM usage** limits that memory too.

STEP and IGES files hold exact curves and no triangles, so the server converts the
curves into triangles, both for the thumbnail and for the 3D view. Some small files
become very large models. If the conversion needs too much memory or time, the server
converts the file at a lower precision, which shows slightly coarser curves. A note
below the 3D view tells you when a model is shown at the lower precision. The file does
not change. **Download upright** always uses the full precision, because you may print
that copy.

A model that is too large can still be downloaded.

## Damaged models

The tool checks STL, 3MF, OBJ and Blender files for damage: see [Cleaning up a
library](cleaning-up.md#damaged-files).

## Files that are not models

A sliced file, such as `.gcode`, is made from a model for one printer, so the tool
does not count the file as a model. A `.gcode.3mf` file from Bambu Studio is a sliced
file too: the file holds G-code and no model. The page [Prints](prints.md) says which
sliced files the tool reads.

---

Next page: [Organizing packs](organizing.md)
