"""Automatic flow - what does the application produce when it chooses the options itself?

For every dataset mesh, `remesh_core.auto_flow_options` (the same function the application's
"Automatic flow" uses) decides the engine, the error validation, the handling of UV seams, the
normal-map bake and the new atlas from the model alone; only the requested reduction (90%) and
the error limit (1%) are fixed. The result goes through the whole chain the application runs:
the pipeline, the transfer of the texture coordinates (faces cut at the seams when the flow says
so), the normal map baked after decimating (best of three methods, or the carried map), and, as
the export does, a new xatlas atlas with every map baked onto it. Reported per mesh: the
reduction of the final mesh, the geometric error, the appearance error of the base colour and
of the other maps against the source's own, the shading-normal angle, and the time.

An optional extra model (a textured AI-generated OBJ outside the dataset) can be given in the
environment variable ADAPTIVE_REMESHER_EXTRA_OBJ.

Run: python -u -m evaluation.experiment_auto_flow
Writes evaluation/results/auto_flow.{csv,json}
"""

import csv
import json
import os
import time

import numpy as np

import remesh_core as rc
from materials import (
    MaterialMaps, best_normal_map, default_bake_size, load_material_maps, load_material_set, map_errors, new_atlas,
    shading_normal_error, xatlas_available,
)
from evaluation.dataset_catalog import CATALOG, MODELS_ROOT

RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")


def run(display, category, path, in_dataset=True):
    source = rc.load_and_prepare_mesh(path, clean=None)
    maps = load_material_maps(path)
    if (maps is None or maps.base is None) and path.lower().endswith(".obj"):
        texture = rc.load_base_color_texture(path)
        if texture is not None:
            maps = MaterialMaps(base=np.ascontiguousarray(texture.to_array()))
    several = load_material_set(path)  # a model with several textured materials: all of them are baked
    several = several if several is not None and len(several.textured()) > 1 else None
    if several is not None:
        maps = several
    has_material = bool(maps is not None and maps.available())
    flow = rc.auto_flow_options(
        source, maps is not None and "normal" in maps.available() and several is None, has_material, xatlas_available()
    )
    if several is not None:
        flow.new_atlas = bool(xatlas_available())  # only the new atlas can carry several materials
    t0 = time.perf_counter()
    res = rc.run_decimation_pipeline(
        source,
        rc.DecimationSettings(engine=flow.engine, reduction_pct=90.0),
        rc.ProtectionSettings(
            protect_uv_seams=flow.protect_uv_seams, auto_error_protection=flow.auto_error_protection,
            error_threshold_pct=1.0, error_max_iterations=flow.error_max_iterations,
            lower_reduction_if_needed=flow.lower_reduction_if_needed,
        ),
    )
    final, final_maps = res.mesh, None
    textured = bool(rc.mesh_has_texture_coords(source) and has_material)
    if textured and flow.new_atlas:
        final, final_maps = new_atlas(source, res.mesh, maps)
    elif textured and several is None:
        final = rc.transfer_texture_coords(source, res.mesh, cut_seams=flow.cut_seams)
        final_maps = MaterialMaps(**{k: getattr(maps, k) for k in ("base", "normal", "metal_rough", "occlusion", "emissive")}, factors=dict(maps.factors))
        if flow.bake_normal_map:
            baked, _ = best_normal_map(source, final, maps, default_bake_size(maps))
            if baked is not None:
                final_maps.normal = baked
    elif rc.mesh_has_texture_coords(source):
        final = rc.transfer_texture_coords(source, res.mesh, cut_seams=flow.cut_seams)
    elapsed = time.perf_counter() - t0
    row = {
        "model": display, "category": category, "in_dataset": in_dataset, "input_tris": source.n_cells,
        "output_tris": final.n_cells, "reduction_pct": round(100 * (1 - final.n_cells / source.n_cells), 2),
        "reduction_lowered_to_pct": res.reduction_lowered_to_pct,
        "geometry_error_pct": round(100 * res.error_max / source.length, 4), "runtime_s": round(elapsed, 2),
        "flow_cut_seams": flow.cut_seams, "flow_new_atlas": flow.new_atlas, "flow_bake_normal": flow.bake_normal_map,
        "textured": textured,
    }
    if textured:
        for name, e in map_errors(source, final, final_maps, source_maps=maps).items():
            unit = "deg" if name == "normal" else "pct"
            row[f"{name}_error_mean_{unit}"] = round(e["mean"], 4)
            row[f"{name}_error_p95_{unit}"] = round(e["p95"], 4)
        if "normal" in maps.available() and final_maps.normal is not None:
            s = shading_normal_error(source, final, maps, {"flow": final_maps.normal})["flow"]
            row["shading_normal_mean_deg"], row["shading_normal_p95_deg"] = round(s["mean"], 4), round(s["p95"], 4)
    return row


def main():
    rows = []
    jobs = [(d, c, os.path.join(MODELS_ROOT, c, f), True) for c, f, d, *_ in CATALOG]
    extra = os.environ.get("ADAPTIVE_REMESHER_EXTRA_OBJ")
    if extra and os.path.isfile(extra):
        jobs.append(("Meshy AI doctor (T-pose, extra)", "Generated", extra, False))
    for display, category, path, in_dataset in jobs:
        try:
            row = run(display, category, path, in_dataset)
        except Exception as exc:  # keep going and record it
            print(f"FAIL {display}: {exc}", flush=True)
            continue
        rows.append(row)
        print(
            f"{display[:34]:34} red {row['reduction_pct']:5.1f}% geom {row['geometry_error_pct']:.3f}% "
            f"colour {row.get('base_error_mean_pct', float('nan')):.2f}% normal {row.get('shading_normal_mean_deg', float('nan')):.1f}deg "
            f"cut {row['flow_cut_seams']} atlas {row['flow_new_atlas']} ({row['runtime_s']:.0f}s)", flush=True,
        )
    keys = sorted({k for r in rows for k in r}, key=lambda k: list(rows[0]).index(k) if k in rows[0] else 99)
    with open(os.path.join(RESULTS_DIR, "auto_flow.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    with open(os.path.join(RESULTS_DIR, "auto_flow.json"), "w", encoding="utf-8") as fh:
        json.dump(rows, fh, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
