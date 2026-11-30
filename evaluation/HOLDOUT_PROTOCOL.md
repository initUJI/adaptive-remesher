# Hold-out evaluation of the automatic flow - protocol

Written before downloading or running anything on the hold-out meshes, so that the selection and the
success criteria cannot depend on the results. Nothing in the automatic flow is changed after seeing
them; if something has to change, the set stops being a hold-out and the paper says so.

## Selection rule (fixed)

From the KhronosGroup/glTF-Sample-Assets repository (https://github.com/KhronosGroup/glTF-Sample-Assets),
take every model that

1. carries the tag `showcase` in `Models/model-index.json` (the curated real-looking assets, as opposed to
   the many synthetic test scenes),
2. has the standard `glTF-Binary` variant with a file size between 0.5 MB and 25 MB,
3. is licensed CC0-1.0 or CC-BY-4.0 (read from the model's `LICENSE.md`).

That gives 21 models. After downloading, a model is excluded only for one of these reasons, decided
by the loader and not by the results: the file cannot be loaded as a triangle mesh; the mesh has fewer
than 1,000 triangles; it has no texture coordinates or no base-colour image; it uses more than one
textured material (the evaluation measures one set of maps per mesh, so UV of several materials
would not be comparable). Every exclusion is reported with its reason.

None of these models is in the 19-mesh dataset used to design the flow.

## What is run

`experiment_auto_flow` (the flow exactly as in the application: `auto_flow_options`, 90% request,
1% limit) on every model kept; no option is tuned.

## Success criteria (fixed now)

- every mesh ends within the 1% geometric limit;
- median base-colour error at most 1.0%, and at least 80% of the meshes below 2.0%;
- median shading-normal angle at most 6 degrees on the meshes with a normal map;
- median reduction at least 80%;
- no failure other than the exclusions above.

The result is reported as passed or failed against these thresholds, whichever it is.

## Round 1 result and amendment (written after round 1, before round 2 was run)

Round 1 (the 21 `showcase` models) left **1 mesh** after the exclusions fixed above: 5 files could not be
loaded by the application's reader (`vtkGLTFReader`), 4 have no texture coordinates after loading, 2 have no
base-colour image, and 9 use more than one textured material. (A first version of this paragraph said 6 and 3
for the first two counts; the counts above are the right ones.) One mesh cannot show that the flow
generalizes, so the criteria are not evaluated on round 1 alone; its result is reported as it is.

Round 2 widens the pool with a rule fixed now, before downloading: **every other model** of the same
repository with the standard `glTF-Binary` variant between 0.5 MB and 25 MB whose `LICENSE.md` lists only
`CC0-1.0` and/or `CC-BY-4.0` (41 models; `PlaysetLightTest` is left out because it also lists
`CC-BY-NC-SA-4.0`), without the `showcase` restriction. The same exclusions, the same flow, the same
success criteria. Round 2 is a deviation from the first plan and is reported as such; the criteria are
evaluated on rounds 1 and 2 together and the rounds are also reported separately.

## Loader fix after round 1 (written before the runs that follow)

Two of the exclusions were limitations of the application's loader and not of the models. All 5 files that could
not be loaded list, in `extensionsRequired`, an appearance extension that `vtkGLTFReader` does not implement
(transmission, specular, sheen, volume, texture transform, WebP), and the reader refuses such files although the
extension only changes the shading; and 4 files lose their texture coordinates when VTK merges meshes that do not
all have the same attributes. The application now falls back to its own glTF geometry reader (`gltf_mesh.py`),
which reads the triangles, node transforms and texture coordinates directly and ignores appearance extensions
(it refuses Draco, meshopt and GPU instancing). On three files that VTK reads, it gives the same triangles and
the same (position, texture coordinate) pairs. The automatic flow is **not** changed. Rounds 1 and 2 are run again
with the fixed loader; the earlier round-1 run (1 mesh kept) is superseded and is mentioned in the paper only as
the reason for the fix. Models with more than one textured material stay excluded.

## Several materials and WebP textures (written before the runs that follow)

The run with the fixed loader kept 2 meshes of round 1; 9 files were still excluded for using more than one
textured material, which was a limitation of the application and not of the models. The application now bakes a
model with several textured materials into one atlas (`MaterialSet`: each face of the source brings its own
material, a material without a map brings its factor), and reads WebP-only textures (`EXT_texture_webp`). The
exclusion "more than one textured material" is therefore **dropped**. The other exclusions stay (cannot be loaded,
fewer than 1,000 triangles, no texture coordinates, no base-colour image in any material). A model with several
materials is evaluated with the maps of every material on the source side and the baked maps of the new atlas on
the result side. The automatic flow itself is not changed (it already chose the new atlas for textured models; for
a model with several materials it is the only way to keep them). Rounds 1 and 2 are run again; the previous
runs are superseded.

## Defect found in the baking after the runs above (written before the re-run)

The runs with the multi-material application failed the colour criteria (median 2.46 %, 42 % of the meshes below
2 %; median shading normal 7.2°). Inspecting the worst meshes showed that the error did not come from the
decimation: re-baking the source onto a new atlas **without decimating** gave the same error (Lantern 8.25 %,
AntiqueCamera 11.6 %, MorphStressTest 35.3 %). The cause was a defect in the bake: the nearest source triangle of
each texel was searched among the 8 triangles whose centroids are nearest, which misses the true nearest triangle
where one big triangle lies beside many small ones. The nearest triangle is now exact
(`find_closest_cell`); with it the same no-decimation re-bake gives 0.88 %, 1.32 % and 2.65 %. A regression test
covers it. **This changes the application after seeing hold-out results**, so these 62 models are from now on
**development data, not independent validation**: the re-run on them is reported as such (and as the result of a
fix motivated by them), and the criteria above are no longer a test on unseen data. The pre-fix results of both
rounds are kept in `evaluation/results/holdout_before_nearest_fix/` and are reported in the paper next to the
post-fix ones. Independent validation needs a new set of models not used so far.

## Two more changes before the final re-run (written before it)

With the exact nearest triangle the hold-out passed the geometry, median-colour, shading-normal and reduction
criteria but not the colour share (75 % of the meshes below 2 %, 80 % required) and had one failure
(`RecursiveSkeletons`). Two causes were found and fixed; these runs are development data as stated above.
(1) VTK's glTF reader never returns on `RecursiveSkeletons` (84 skins); files with skins are now read with the
own reader, which loads it in 1 s (6,384 triangles, no texture coordinates: it is excluded by the existing rule,
not a failure). (2) The new atlas was always 2048 px; a model whose texture repeats many times (a damask chair, 46
UV areas) loses detail in it (re-baking it without decimating gave 3.7 % colour error at 2048 and 1.9 % at 4096).
The atlas size now follows the texels the model uses (`atlas_size`: UV area of each face times its map's pixels,
at 80 % occupancy, nearest power of two between 2048 and 4096). The post-nearest-fix, pre-atlas-size results are
kept in `evaluation/results/holdout_after_nearest_fix/`. Both rounds are run once more with everything fixed.
