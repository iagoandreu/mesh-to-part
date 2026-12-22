# MeshToPart status

Updated 2026-12-22. Installed add-in = main (a362e8f, PR #4).

## Where it stands
- Organic Form (quad remesh) gives a solid in Fusion on the hemipelvis
  (59k tris, p99 0.25 mm at 2.06 mm, 124 s) and the femur (p99 0.05 mm, 34 s).
  Issue #3 is closed.
- Five reference meshes are all fold-free and all import as solids.

## Pending
- [ ] Walls thinner than about 1 mm are not followed: the surface stays off one
      face. On the hemipelvis that is up to 3.3 mm, at a few spots near
      (46,-127,1403) and (60,-157,1397). On the Dlab_182 fin it is 3.0 mm (2.3
      before PR #4). Options:
      - local refinement of the cage at thin walls;
      - more time (`time_max_s`);
      - accepting it, since the report already names the spot.
- [ ] The hemipelvis p99 (0.25) is over the 0.1 mm default budget. A third, finer
      try (about 1.5 mm, ~4 min) would get it under; the 180 s limit stops first.
- [ ] PR #1 (macOS) is open and untouched.

## Open decisions
- Fidelity vs time on thin-walled anatomy: raise `time_max_s`, or leave the
  user to pick a smaller element.

## Next step
Decide the thin-wall option. If refinement: make the cage finer only where the
`FoldCheck` held the fit back. The fit already logs that per try.
