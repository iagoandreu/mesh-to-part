# CLAUDE.md - MeshToPart

Fusion add-in that converts a mesh body into a part under a measured max-error
budget. Read `STATUS.md` when the task continues earlier work.

## Layout and running
- `MeshToPart.py` is the add-in shell. `mtp_core.py` is UI, methods and the dev
  bridge; it hot-reloads on every command event. `mtp_remesh.py` is the Organic
  Form engine. `mtp_organic.py` holds subdivision and TSM helpers.
- The engine runs as an external `py -3.10` subprocess. Engine changes therefore
  need only `install.ps1`, no Fusion restart.
- Tests: `py -3.10 tests/test_engine.py` and `py -3.10 tests/test_geometry.py`.
- Dev bridge client: `tools/mtp.py` (`mtp.send(cmd, payload)`). Useful commands:
  ping, clone_to_new_doc, remesh, import_tsm, capture, visibility, close_doc.
  `close_doc` closes the ACTIVE document without saving. Ping first, and close
  only a document you created (a clone). Never close the user's document.
- The Fusion seat is PERSONAL: prismatic and organic Convert Mesh give
  "No rights". Only the add-in's own methods produce parts.

## Organic Form: what Fusion accepts
- Fusion makes no body from a T-spline whose limit surface crosses itself OR
  creases: adjacent triangles whose normals point almost opposite, so the
  surface turns back without crossing. Zero crossings is not enough.
- Judge crossings on the 2x subdivided limit surface and creases on the 3x one
  (dot < -0.3); see `FoldCheck`. At 2x a tight but smooth bend reads as a crease.
  Evidence: Fusion accepted 2x -0.66 / 3x -0.15 and refused 2x -0.50 / 3x -0.82.
- Creases come from the fit pulling over walls thinner than the element. When a
  fit step makes folds, taper it to zero around them. A hard freeze of control
  points makes a crease at the edge of the frozen zone.
- Instant Meshes output is chaotic: element 3.12 vs 3.1196 mm gave 0 vs 89
  crossings. A pass or fail on one machine proves nothing about another. Test
  several elements and meshes.
- To find which part of a cage Fusion refuses: mix the suspect cage into a known
  good one octant by octant, `import_tsm` each mix, and recurse into the octant
  that fails.

- Thin walls are handled by local refinement, not a smaller global element.
  Faces near spots more than max(0.3, 3 x budget) off are split 1->4
  (Catmull-Clark). Their unsplit neighbours become pentagons or hexagons; Fusion
  accepts n-gon cages, and `write_tsm` and `subdivision_matrix` support them.
  A threshold equal to the budget refines most of the cage and is too slow.
- Instant Meshes keeps only the largest connected piece of a multi-shell input
  (vessel trees, several bones), which reads as an open cage. `quad_cage`
  therefore cages each shell on its own and joins them; Fusion may then return
  one Form body per shell. A vessel narrower than the element (distal
  arteries, 0.3-0.5 mm) is cut at the neck at ANY density. Order in `run`:
  strict cage -> `thicken_necks` (min diameter 1.25..2.5 x element) -> cage of
  separate pieces. Finer input or finer element does NOT help.
- A failed engine run leaves its input in `devjobs/last_failed_{v,f}.bin`
  (patient data: move it to the scratchpad, never into the repo).
- The dev `capture` command needs the full `ViewOrientations` name, such as
  `IsoTopRightViewOrientation`.

## Data
Test meshes are patient anatomy. Keep them in the session scratchpad, never in
this repo.
