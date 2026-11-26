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
