# Evaluation harness

Supporting code for the paper's Evaluation section. Independent of the
shipped app (`app.py`/`ui/`): not imported by it, not bundled by the
PyInstaller spec.

## What's implemented

- **`synthetic_cases.py`** — the 4 synthetic cases from the experimental
  design (removed region, partially-removed connected detail, small
  detail on a continuous surface, multiple regions of different
  importance). All built on closed surfaces (spheres) rather than open
  planes: `decimate_with_mask` unconditionally runs a boundary-gap
  repair step whenever a mask is set, which can't tell a legitimate open
  mesh boundary from a seam-repair gap and would try to cap it — verified
  empirically that all 4 cases have zero boundary edges before and after
  a masked decimation, so this doesn't come up.
- **`experiment_a_bidirectional.py`** — Experiment A (bidirectional error
  detection). Cases 1-2 use a hand-built "already decimated" result
  (clean ground truth, no decimation engine involved); cases 3-4 run the
  real *unprotected* decimation pipeline at 90% reduction, to see whether
  the engine itself loses the detail. Run: `python -m
  evaluation.experiment_a_bidirectional`.
- **`experiment_c_masked.py`** — Experiment C (masked simplification).
  For each case, compares an unmasked (whole-mesh) decimation against a
  masked one (`important_mask` protected), at the same 90% target, and
  reports source→result error split into the important region vs. the
  rest, plus both the whole-mesh and unprotected-zone-only reduction
  percentages. Run: `python -m evaluation.experiment_c_masked`.
- **`dataset_catalog.py`** — single source of truth for the real-model
  dataset: 18 models across all 6 categories (Characters, Objects,
  Mechanical, Organic, Scanned, Generated), each with its category,
  filename, display name, source URL, and verified license. The actual
  model files live locally under `MODELS_ROOT`
  (`<repo>/models` by default, or the folder named by the
  `ADAPTIVE_REMESHER_MODELS` environment variable, organized as
  `<category>/<file>`), not in the repo (third-party/
  licensed, some multi-hundred-MB) — `gather_dataset_stats.py` and
  `experiment_b_refinement.py` both import this module so the model list
  can't drift between them.
- **`gather_dataset_stats.py`** — reads every model in the catalog with
  the app's own loading pattern (`load_and_prepare_mesh`) and computes
  triangles/vertices/connected components/UV/normals/bbox diagonal.
  Connected components are counted with `vtkPolyDataConnectivityFilter`
  directly rather than pyvista's `split_bodies()`: several of these
  models (duplicated-vertex OBJ exports - every face has 3 unique,
  non-shared vertices) have as many "components" as triangles, and
  `split_bodies()` never finished on those (20+ minutes, still running)
  because it extracts every region into its own PolyData; the direct
  filter (region count only) takes under a second. Run:
  `python -m evaluation.gather_dataset_stats`.
- **`experiment_b_refinement.py`** — Experiment B (refinement ablation),
  run on the real-model dataset. For each of the 18 models, both configs
  start from the exact same initial `decimate_with_mask` pass (empty
  mask, no manual/UV protection - isolates just the refinement
  mechanism): "No refinement" stops there
  (`auto_error_protection=False`); "Bidirectional refinement" then runs
  `refine_by_error` with the app's own defaults (`error_threshold_pct=1.0`,
  `max_iterations=3`). Reports bidirectional error (fwd/rev, max/mean/p95),
  iterations used, vertices auto-protected, and runtime per config. Run:
  `python -u -m evaluation.experiment_b_refinement`.

All four write raw metrics to `results/{experiment_a,experiment_b,
experiment_c,dataset}.{csv,json}` where applicable (already run once;
current numbers are checked in, and also copied into
`evaluation_tracker.xlsx`'s `Dataset`/`Exp_B_Refinement_Ablation` sheets).
Re-run any module to regenerate after a code change.

Real-dataset findings worth flagging (current code: the error of a result is
sampled at 7 points per face, and coincident vertices are welded before
decimation): without refinement 8/18 meshes exceed tau=1% (median max error
0.81% of the diagonal, worst 3.55%), with refinement 6/18 (median 0.71%, worst
3.55%). Refinement lowers the error on 4 meshes (barrel, elephant,
T. rex tooth, netsuke), leaves it unchanged on 14, raises it on none; on the
barrel and elephant it protects 482 and 1,047 vertices and the achieved
reduction falls to 1.6% and -0.4%. The weld ablation
(`experiment_weld_ablation.py`) shows that most of the error without the weld
comes from decimating meshes whose seams are stored as duplicated vertices.
On the real meshes the result-to-source direction is the larger on 12/18; on 4
meshes source-to-result alone would stay below tau while result-to-source
exceeds it, and on 1 (vegetable garden) the reverse.

- **`experiment_d_threshold_sensitivity.py`** — Experiment D (error-
  threshold sensitivity). Sweeps `error_threshold_pct` (0.25/0.5/1.0/2.0/
  5.0%) at a fixed 90% requested reduction, on the 5 meshes where refinement
  acted in Experiment B (`dataset_catalog.REPRESENTATIVE_MODELS`: elephant,
  bolt cutters, drill, T. rex tooth, rat netsuke; chosen after Experiment B,
  not a random sample). Run:
  `python -u -m evaluation.experiment_d_threshold_sensitivity`.
- **`experiment_e_reduction_sensitivity.py`** — Experiment E (requested-
  reduction sensitivity). Same 5 models, sweeps the requested reduction
  (50/70/80/90/95%) at a fixed 1% threshold, reporting whole-mesh vs.
  unprotected-zone-only reduction achieved. Run: `python -u -m
  evaluation.experiment_e_reduction_sensitivity`.
- **`experiment_weld_ablation.py`** — Experiment B (QEM, 90%, empty mask,
  tau 1%, 3 iterations) with the weld of coincident vertices switched off
  (`remesh_core._weld_coincident` replaced by the identity); the weld-on rows
  are Experiment B. Without the weld: 12/18 meshes above tau (8 with it),
  median max error 2.08% (0.81%), barrel 1,469% (worst with weld 3.55%), the
  loop runs >1 iteration on 12 meshes (8), median reduction of those 66%
  (90.0%). The mask is empty here, so the interface repair uses plain face
  removal (see `remesh_core._repair_non_manifold_edges`). Run: `python -u -m evaluation.experiment_weld_ablation`.
- **`experiment_error_bounded.py`** — Experiment B's configuration through
  `run_decimation_pipeline` with `lower_reduction_if_needed` on. All 18 meshes
  end within the 1% threshold (max 0.98%): 12 keep 90%; barrel 65.7%, carrot
  cake 78.8%, elephant 78.1%, drill 77.2%, bolt cutters 87.3%, vegetable garden
  85.6% (refinement alone: 6 meshes above the threshold, and 1.6% and -0.4%
  reduction on two). MeshLab/fast-simplification on welded input at the same
  reduction deviate more than the result on all six (0.87-1.71% / 0.79-2.21%). Run:
  `python -u -m evaluation.experiment_error_bounded`. With arguments (`pro`/`qem` and a
  request) it writes `error_bounded_<engine>_<request>.json`: all 18 meshes stay within 1%
  with QEM at 95% (max 0.99%; 8 lowered, the rat netsuke to 94.1%: each lowering step is
  followed by refinement) and with DecimatePro at 90% and 95% (max 1.00%; 1-2 lowered, median
  reduction 67%: the engine stops before the threshold does).
- **`experiment_texture_fidelity.py`** — appearance error of textured results
  (12 dataset meshes with UV and a base-colour image; 20,000 area-weighted
  points; colour difference as % of the RGB range, with the source image on the
  result's transferred UV). Median mean error: 1.14% with seams free (90%
  reduction), 0.32% with seams protected (78% reduction), 0.75% under the
  automatic policy (cut at seams when <15% seam vertices, 87%), 1.11% for MeshLab on the welded input with the same
  transfer (90%). The geometry-only floor is 0.09%, so almost all of it comes
  from the UV transfer. With the faces cut at the seams (`cut_seams=True`): 0.75% at 86.8% (0.35% at 88.7% on the 7 meshes with <15% seam vertices, vs 0.33% at 83.0% protected; on the 5 fragmented atlases no gain, 66.7% reduction vs 78.1%). Other maps (policy config, medians over the meshes that have them): normal 5.0 deg mean (95th pct 24 deg, floor 1.0) on 7 meshes, roughness 2.1%, metallic 0.8%, occlusion 0.8% (1 mesh), emissive 0.3% (2 meshes). A new atlas (`reparametrize` + bake, 2048 px) gives
  0.46% (95th pct 1.48%, 0.1% of the points above 10%) at 89.9%: the lowest error at that
  reduction, better than the carried UV on 10 of 12 meshes and worse on the blastoid
  (0.13% vs 0.04%) and the rat netsuke (0.17% vs 0.14%). On an AI-generated Meshy model (460,224 tris, 2048 px texture, 622
  charts) the carried UV give 0.34% (0.22% cut at the seams, 85.1%) and the new atlas
  0.34% at 90.0%; freezing its seams reduces only 57.7% with 1.73% geometry error.
  (An earlier 10.1% for the new atlas came from baking colour with rays along a 3%
  cage, which hit other parts of the body; colour maps now use the nearest point,
  and `map_errors` takes the source maps separately.) Splitting the faces
  at their centroid (tried, not kept) recovered little (e.g. elephant 1.73 ->
  1.23% at 8x the triangles). Run: `python -u -m evaluation.experiment_texture_fidelity`.
- **`experiment_normal_shading.py`** — angle between the world-space shading
  normal of the source and of the result (7 meshes with a normal map, default
  pipeline, 20,000 points). Median mean: 21.1 deg with no normal map, 13.6 with
  the source map carried over, 6.9 with a map baked at the source map's size (up
  to 2048 px) with rays from a 3% cage, 6.7 with the application's choice
  (`best_normal_map`: best of rays 3%, nearest point and nearest facing point, or the
  carried map; nearest point on 4 meshes, facing point on 1, rays on 2; 95th pct 32.0 deg,
  worst mesh the bolt cutters at 9.7) and 2.8 deg (95th pct 10.7, worst 6.1) with the
  new-atlas export option (`new_atlas`, every map baked onto an xatlas layout). Run: `python -u -m evaluation.experiment_normal_shading`.
- **`experiment_error_sampling.py`** — the unrefined 90% result measured again
  with a lattice of 105 points per result face and 28 per source face (meshes of up
  to 40,000 faces) as an independent reference for the sampled maximum. Result
  side: the application's 7 points capture a median 98.2% of the reference
  (78.7-107.6%; drill worst), the centroid alone 69.0% (min 56.5%). Source side
  (centroids): 85.4-96.9%. Both sides, 9 meshes: 89-101% (median 95.7%); no mesh is
  below the 1% threshold in the application and above it in the reference. Run:
  `python -u -m evaluation.experiment_error_sampling`.
- **`experiment_auto_flow.py`** — the whole chain with the options of `auto_flow_options` (the
  application's "Automatic flow") on the 18 meshes: pipeline (QEM, 90%, 1%, lowering of the
  reduction), UV transfer (cut at seams when the flow says so), `best_normal_map`, and a new
  2048 px xatlas atlas with every map baked. All 18 within 1% (max 0.98%); reduction median 90.0%
  (min 65.7%, 6 lowered); cut at seams on 8, normal bake on 7, new atlas on the 13 textured
  (the heart has a texture); colour 0.40% median (95th pct 1.39, worst 1.1 on the bolt cutters),
  shading normals 2.8 deg (95th pct 9.5, worst 6.1), roughness 1.0%, metallic 0.3%; time
  median 24.1 s, max 100 s (carrot cake). An optional extra OBJ (`ADAPTIVE_REMESHER_EXTRA_OBJ`, e.g. an
  AI-generated Meshy model of 460,224 tris): 90.0%, 0.24% geometric, 0.34% colour, 53 s.
  Run: `python -u -m evaluation.experiment_auto_flow`.
- **`experiment_holdout.py`** — the automatic flow on public Khronos glTF sample models
  (round 1: 21, round 2: 41; protocol and amendments in `HOLDOUT_PROTOCOL.md`), each run in a
  child process with a 900 s limit. Results: `results/holdout_auto_flow.json`,
  `results/holdout_auto_flow_round2.json` (pre-fix runs in `results/holdout_before_nearest_fix/`,
  `results/holdout_after_nearest_fix/`). Final run after the protection-aware non-manifold repair and the
  QEM boundary-lock weight 1e8: `results/holdout_local_final.json` (round 1) and
  `results/holdout_round2_final.json` (round 2), repeated after the bad edges began to be split locally
  (`holdout_local_weight1e8.json` and `holdout_round2_weight1e8.json` are the run before that change, with
  the same conclusions). 53 models measured, 9 excluded (no UV or
  base-colour image, <1,000 triangles), 0 failures: all within 1% (max 0.99%); colour median
  0.72% (round 1 0.86%, round 2 0.67%; bootstrap 95% interval 0.50-1.12%), 81% of the meshes below 2%
  (43 of 53, the minimum for the 80% criterion: met; with the 5-point lowering step it was 43, with 2.5 points
  42 because AnisotropyRotationTest moved from 1.95% to 2.37%, and with the atlas size rule below 43 again:
  the DamagedHelmet atlas went from 2048 to 4096 px and its colour from 2.71% to 2.07%); shading normals median 4.1 deg (35 meshes); reduction median 90.0% (min 36.9%,
  AnisotropyBarnLamp). The run before these two changes (`holdout_auto_flow*.json`) gave 0.73%, 79%
  (criterion not met), 3.5 deg and a minimum of 5.0% (CommercialRefrigerator: a QEM boundary-lock weight of
  1e10 left a bridge triangle; with 1e8 it reaches 90.0% at 0.14%). Worst colour:
  ChronographWatch 4.5% (heavily tiled texture). The bake defect (nearest triangle among 8
  centroids) was found with these models, so they are development data after the fix, not
  independent validation.
  Run: `python -u -m evaluation.experiment_holdout`.
- **`experiment_metric_comparison.py`** — the application's pooled maximum error against MeshLab's
  symmetric Hausdorff distance (PyMeshLab `get_hausdorff_distance`, both directions, 200,000 samples)
  on the same results: 12 Khronos models (1,000-150,000 triangles), QEM, 90%, 1% limit, seams free.
  Application / MeshLab: median 0.94 (0.61-1.07); higher on 4 models, lower on 8; MeshLab above 1% where
  the application is below it on 3 (ChronographWatch 1.33 vs 0.81, GlassHurricaneCandleHolder 1.09 vs
  0.95, AnisotropyBarnLamp 1.00 vs 0.94).
  Run: `python -u -m evaluation.experiment_metric_comparison`.
- **`experiment_exact_preservation.py`** — exact preservation of manually protected regions on real
  meshes. Definition (in the script and the paper): (1) every protected vertex kept at its coordinates,
  (2) every face with a protected vertex intact (same coordinates and orientation), (3) no face added
  with all three vertices protected. 15 Khronos models x 3 manual masks (balls of 5%, 12%, two of 5%)
  x 2 configurations (mask only, full pipeline) = 90 runs: (1), (2) and (3) hold in 90/90 (exact
  preservation). Before the repair of non-manifold edges was made protection-aware (it removed faces,
  protected ones too) (2) held in 74/90; that run is kept in `exact_preservation_before_split_fix.json`.
  The 90 runs were repeated in one pass with the final QEM boundary-lock weight (1e8; the pass with 1e10 is
  `exact_preservation_weight1e10.json`, also 90/90). Faces added at the border of the zone (one or two
  protected vertices): 514 in 17 runs (ChronographWatch, DiffuseTransmission, MosquitoInAmber,
  PotOfCoals) in the final run, which splits the bad edges locally (PyMeshLab's own 'Split Vertices'
  duplicated every vertex of the mesh, 24,389 -> 195,084 points for 7 bad edges, and hung or ran out of
  memory on large meshes); the run with it had 176 in 6 runs. Both 90/90.
  Run: `python -u -m evaluation.experiment_exact_preservation`.
- **`experiment_engine_comparison.py`** — vtkDecimatePro vs. QEM, same
  settings, all 18 models, no protection (isolates the engine choice).
  **Finding, now fixed** (`remesh_core.py`'s `_weld_if_fully_disconnected`,
  see `TECHNICAL_DOCUMENTATION.md` section 5.6): on the 4 models whose
  export duplicates vertices per face (no two triangles share a vertex —
  see `gather_dataset_stats.py`'s `NON_WELDED_NOTE`: shark, vegetable
  garden, electrocardiograph, heart), **DecimatePro used to achieve
  exactly 0% reduction** while QEM reached the full 90% target on the
  same mesh - DecimatePro collapses edges via triangle adjacency, so a
  mesh with no shared edges gave it nothing to collapse; QEM clusters by
  spatial proximity instead and wasn't affected. Since
  `DecimationSettings`'s own default engine is DecimatePro, this used to
  be a silent **no-op decimation** for anyone who fed the app one of
  these malformed exports without running cleanup first; the current
  checked-in results (re-run after the fix) show all 4 reducing normally
  (31-90%, engine/mesh-dependent). Still true and unrelated to that bug:
  DecimatePro sometimes falls short of the requested reduction even on
  normal meshes (`preserve_topology` blocking further collapses; e.g.
  76.5% instead of 90% on one Characters model), which QEM doesn't do.
  Run: `python -u -m evaluation.experiment_engine_comparison`.
- **`experiment_validity_checks.py`** — post-simplification mesh
  integrity (duplicate vertices, boundary/non-manifold edges, degenerate
  faces, connected components, watertightness), Before (raw load) vs.
  After (default pipeline) for all 18 models. **Finding, now fixed**
  (`remesh_core.py`'s `_repair_non_manifold_edges`/
  `_repair_non_manifold_edges_if_any`, see `TECHNICAL_DOCUMENTATION.md`
  section 5.6): several models that start with 0 non-manifold edges used
  to end up with a handful after the default pipeline (e.g. Stanford
  Armadillo: 0 → 7; Bolt Cutters: 0 → 12), from two distinct causes -
  `vtkDecimatePro` on its own (no masking involved at all) and
  `merge_points=True` on the masked path - both now repaired
  automatically; the current checked-in results (re-run after the fix)
  show 0 non-manifold edges on all 18 models (the default pipeline protects the UV seams, so bad edges are split locally: 138 duplicated vertices on 7 meshes, no degenerate face (zero-area faces are removed at the end), median 2 boundary edges, 4 to 362 on nine meshes). This also used to confirm
  the DecimatePro/non-welded-mesh bug above from a different angle
  (electrocardiograph's "After" used to be byte-identical to "Before"
  under the default engine - now genuinely reduced) and surfaced a
  related interaction worth keeping in mind even though it's no longer
  the headline finding: on the "Realistic Heart" model, UV-seam
  auto-protection flags ~16% of points as seams (near-universal on a
  non-welded export) and triggers `decimate_with_mask`'s split/merge path
  - before the DecimatePro fix, the unprotected zone still failed to
  reduce there while the merge's point-welding alone dropped vertex count
  94200 → 15662 with zero actual triangle reduction, which could have
  looked like progress in a UI but wasn't; now that DecimatePro itself
  reduces that zone too, this no longer happens. Run: `python -u -m
  evaluation.experiment_validity_checks`.
- **`uv_seam_test_meshes.py`** / **`experiment_uv_seam_detection.py`** —
  UV seam detection and geometric protection. Two parts: (1) a point-level
  confusion matrix for `uv_seam_point_mask` against hand-built ground
  truth that also probes its numeric tolerance boundary (100%
  precision/recall, including right at the threshold); (2) 6 synthetic
  "texture atlas" models (independently-UV-unwrapped islands placed side
  by side, sharing 3D position at the seam but not welded — the standard
  real-world seam pattern, with a known seam-vertex count by
  construction) x 2 configs (protection off/on). Detected seam count
  matched the known count exactly in every model. With protection off,
  seams sometimes survived a 70% decimation and sometimes didn't
  (model-dependent); with protection on, **zero seam vertices were ever
  geometrically lost** (verified by checking their exact coordinates
  survive in the result, not just assumed) — and after `transfer_texture_coords` (as the app does) the result has exactly
  the expected number of seam vertices on every model (12, 20, 32, 32, 40). Run: `python -u -m evaluation.experiment_uv_seam_detection`.
- **`experiment_runtime.py`** — wall-clock cost of the default pipeline,
  all 18 models. Only `T_Decimation` (the single initial
  `decimate_with_mask` call) is cleanly separable from outside
  remesh_core.py without instrumenting it; `T_Error`/`T_Repair` are left
  blank rather than a fabricated split (see the script's docstring for
  why), so the sheet's `T_Other = T_Total - SUM(...)` formula reports the
  whole refinement-loop time (error measurement + any repeat decimations
  + repair), not pure overhead — don't read it as the latter in the
  paper. Total pipeline time ranged from 32 ms (Barrel, 1473 tris) to
  39.1 s (electrocardiograph, 1.87M tris, and even then only because of
  the sheer mesh size — 1 refinement iteration, no protection added),
  median 0.95 s.
  Run: `python -u -m evaluation.experiment_runtime`.
- **`experiment_hausdorff_bounded.py`** — comparison with tolerance-driven (Hausdorff-bounded)
  simplification. Each baseline (MeshLab QEM and fast-simplification, on welded input) has its
  reduction bisected (7 steps, ceiling 98.2%) to the highest value whose bidirectional maximum
  error stays within 1% of the diagonal; the application's flow is run with a 99% request
  (`error_bounded_qem_99.json`: refinement, then the reduction lowered in steps of 2.5 points until
  the 1% holds). Median reduction within the bound: application 95.8%, MeshLab 92.0%,
  fast-simplification 86.3%. All 18 meshes end within the bound (max 0.996%). The application reaches the best baseline (within 0.5 points) on
  16/18 meshes; it is more than 0.5 points below it on two: barrel (65.6% vs 70.5%) and carrot cake
  (86.8% vs 87.4%). MeshLab returns 0% on the
  T. rex tooth and 20.1% on the netsuke (bisection assumes the error grows with the reduction; it may not there). The
  baselines do not protect anything and have no refinement step, so this measures reduction at
  equal error, not the preservation the application also guarantees. Run:
  `python -u -m evaluation.experiment_error_bounded qem 99` then
  `python -u -m evaluation.experiment_hausdorff_bounded`. Writes `results/hausdorff_bounded.{csv,json}`.
- **`experiment_baselines.py`** — the same 18 models simplified by
  PyMeshLab quadric edge collapse (default and with `preserveboundary`) and
  by fast-simplification, scored with the same bidirectional error, at a
  fixed 90% request and at the reduction Experiment B's refined run
  reached (read from `results/experiment_b.json`, so run Experiment B
  first). Each baseline also runs on a welded copy of the
  input (the step Adaptive Remesher applies). At the same 90% request the
  median max error is 0.81% of the diagonal for Adaptive Remesher
  unrefined, 2.52% for MeshLab and 1.73% for fast-simplification as loaded,
  and 0.91% / 1.02% once welded; at the reduction refinement reached,
  MeshLab (welded) deviates far less than the refined result on the two
  meshes below 80% reduction (0.05% vs 1.04%, 0.04% vs 2.11%). MeshLab with `preserveboundary` reduced nothing on four meshes
  and produced a degenerate result on the bolt cutters, so treat it as a
  note, not a baseline. Needs `pip install pymeshlab fast-simplification`.
  Run: `python -u -m evaluation.experiment_baselines`.

All experiments write raw metrics to `results/*.{csv,json}` (already run
once; current numbers are checked in, and also copied into
`evaluation_tracker.xlsx`'s per-experiment sheets, recalculated via Excel
COM automation — LibreOffice's `recalc.py` doesn't work on this Windows
environment, see the session history). Re-run any module to regenerate
after a code change; sheets with more rows than their original template
(Engine_Comparison, Validity_Checks: 38 rows vs. 25) had their
formula/styling pattern extended by hand into the new rows rather than
truncating the real dataset to fit.

## What's NOT implemented yet

Nothing from the original plan remains unstarted. Both app-level bugs
found by the Engine_Comparison/Validity_Checks experiments (DecimatePro's
silent no-op on non-welded meshes, and non-manifold edges from two
distinct causes) are fixed in `remesh_core.py` - see
`TECHNICAL_DOCUMENTATION.md` section 5.6 and `CHANGELOG.md`. Possible
next step, not requested yet: expanding the real-model dataset beyond 18
(the categories with only 2-3 models - Objects, Mechanical - are the
thinnest).
