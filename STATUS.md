# MeshToPart status

Updated 2026-12-24. Installed add-in = main + multi-shell / thin-vessel fix
(branch fix/multi-shell-thin-vessels).

## Where it stands
- Organic Form refines the cage locally. Where the fit stays more than
  max(0.3, 3 x budget) off the mesh, the faces near the spot split 1->4
  (Catmull-Clark). Up to 3 rounds; a round is kept only if it is fold-free and
  the max drops. The engine time limit is 300 s (was 180).
- Live hemipelvis in Fusion: solid, 1817 faces, p99 0.077 mm (budget 0.1),
  max 1.22 mm, 242 s. Before: p99 0.25, max 3.3.
- Offline (budget 0.1, all fold-free, all import as solids):
  - hp2: p99 0.099, max 1.17
  - m182: p99 0.068, max 1.19 (was 3.0)
  - fem: p99 0.049
  - mhp1: p99 0.094, max 1.22
  - mhp: p99 0.107, max 3.84. Three uniform tries used the whole time, so no
    refinement round ran.

## Pending
- [x] Arteries (3 shells, 0.3-0.5 mm necks): necks thickened, continuous,
      works live in Fusion.
- [ ] Option (user idea): a "Vessel" method from centerlines + swept tubes,
      if vessels become frequent. Not started.
- [ ] Thin walls still leave a residual max of about 1.2 mm at two spots on the
      hemipelvis, near (69,-119,1393) and (62,-158,1398). That is a refined
      round that was not kept, or the 300 s limit.
- [ ] mhp: when the uniform tries use up the time, no refinement runs. Option:
      stop the uniform loop one try earlier and refine instead.
- [ ] PR #1 (macOS) is open and untouched.

## Next step
Look at the residual 1.2 mm spots if the user needs a max-error guarantee
rather than a p99 one.
