"""The application's pooled maximum error against MeshLab's symmetric Hausdorff distance (the
sampled two-sided measure of Metro/MESH) on the same results.

For each public glTF model of the folder ADAPTIVE_REMESHER_HOLDOUT (up to MAX_MODELS, between
MIN_TRIANGLES and MAX_TRIANGLES triangles) the pipeline runs as in the automatic flow (QEM, 90%
request, 1% limit, lowering of the reduction), then the symmetric Hausdorff distance is measured
with PyMeshLab (`get_hausdorff_distance`, both directions, SAMPLES surface samples each) and
compared with the application's error (centroids of the source faces, seven points per result face).
Run: python -u -m evaluation.experiment_metric_comparison
Writes evaluation/results/metric_comparison.json
"""

import glob
import json
import os
import sys
import tempfile

import numpy as np
import pymeshlab
import pyvista

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import remesh_core as rc  # noqa: E402

MIN_TRIANGLES, MAX_TRIANGLES, MAX_MODELS, SAMPLES = 1000, 150_000, 12, 200_000
OUT = os.path.join(os.path.dirname(__file__), "results", "metric_comparison.json")


def _meshlab_hausdorff(a, b, tmp):
    """Larger of the two one-sided maxima (MeshLab filter), as a fraction of a's bounding diagonal."""
    pa, pb = os.path.join(tmp, "a.ply"), os.path.join(tmp, "b.ply")
    for m, path in ((a, pa), (b, pb)):  # geometry only: the PLY writer rejects the texture coordinates
        g = m.extract_surface(algorithm="dataset_surface")
        pyvista.PolyData(np.asarray(g.points, dtype=np.float32), g.faces).save(path)
    ms = pymeshlab.MeshSet()
    ms.load_new_mesh(pa)
    ms.load_new_mesh(pb)
    out = []
    for s, t in ((0, 1), (1, 0)):
        r = ms.get_hausdorff_distance(sampledmesh=s, targetmesh=t, samplevert=True, sampleface=True, samplenum=SAMPLES)
        out.append(r["max"])
    return max(out), out


def main():
    folder = os.environ["ADAPTIVE_REMESHER_HOLDOUT"]
    rows = []
    for path in sorted(glob.glob(os.path.join(folder, "*.glb"))):
        if len(rows) >= MAX_MODELS:
            break
        try:
            src = rc.load_and_prepare_mesh(path, clean=None)
        except Exception:
            continue
        if not MIN_TRIANGLES <= src.n_cells <= MAX_TRIANGLES:
            continue
        res = rc.run_decimation_pipeline(
            src,
            rc.DecimationSettings(engine="qem", reduction_pct=90.0),
            rc.ProtectionSettings(protect_uv_seams=False, auto_error_protection=True, error_threshold_pct=1.0, error_max_iterations=3,
                                  lower_reduction_if_needed=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            hd, parts = _meshlab_hausdorff(src, res.mesh, tmp)
        diag = src.length
        rows.append({
            "model": os.path.splitext(os.path.basename(path))[0], "input_tris": src.n_cells,
            "output_tris": res.mesh.n_cells,
            "app_max_pct": round(100 * res.error_max / diag, 4),
            "meshlab_hausdorff_pct": round(100 * hd / diag, 4),
            "meshlab_result_to_source_pct": round(100 * parts[0] / diag, 4),
            "meshlab_source_to_result_pct": round(100 * parts[1] / diag, 4),
        })
        print(rows[-1], flush=True)
    print("done", flush=True)
    ratio = [r["app_max_pct"] / r["meshlab_hausdorff_pct"] for r in rows if r["meshlab_hausdorff_pct"] > 0]
    summary = {"n": len(rows), "ratio_median": float(np.median(ratio)), "ratio_min": float(min(ratio)),
               "ratio_max": float(max(ratio))}
    print(summary)
    json.dump({"summary": summary, "results": rows}, open(OUT, "w"), indent=1)


if __name__ == "__main__":
    main()
