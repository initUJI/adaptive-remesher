"""Exact preservation of manually protected regions on real meshes.

Definition. Let S be the welded source (the weld moves no point), P the protected vertices of the
final mask, and F_p the source faces with at least one vertex in P (the faces that the split puts in
the protected component). The result R preserves the protection exactly when
  (1) every protected vertex of S appears in R at the same coordinates (bitwise),
  (2) every face of F_p appears in R with the same three vertex coordinates and the same orientation, and
  (3) R has no other face with all three vertices at protected coordinates (no face added by the
      decimation or by the interface repair lies inside the protected zone).
Faces added with one or two protected vertices (they close a gap at the border of the zone, outside
the protected faces) are counted apart. Exact preservation means (1), (2) and (3) hold with no
violation; the source's non-manifold edges are counted too, because the repair of such edges can
remove faces anywhere, protected ones included.

For each public glTF model of ADAPTIVE_REMESHER_HOLDOUT (MIN..MAX triangles, up to MAX_MODELS) three
manual masks are built as a brush or a box would (a ball of 5% of the diagonal around a vertex, a ball of
12%, two balls of 5%; deterministic seeds) and the application's pipeline runs in two configurations:
masks only (QEM, 90%, no error protection) and the full pipeline (error-guided refinement and lowering of
the reduction; the final mask, which includes the vertices added by the refinement, is the one checked).
Run: python -u -m evaluation.experiment_exact_preservation
Writes evaluation/results/exact_preservation.json
"""

import glob
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import remesh_core as rc  # noqa: E402

MIN_TRIANGLES, MAX_TRIANGLES, MAX_MODELS = 1000, 150_000, 15
OUT = os.environ.get("EXACT_PRESERVATION_OUT") or os.path.join(os.path.dirname(__file__), "results", "exact_preservation.json")
ONLY = set(filter(None, os.environ.get("EXACT_PRESERVATION_ONLY", "").split(",")))  # restrict to named models


def _keys(points):
    """One hashable key per point: the bytes of its three float64 coordinates."""
    p = np.ascontiguousarray(np.asarray(points, dtype=np.float64))
    return [row.tobytes() for row in p]


def _face_keys(points, faces):
    k = _keys(points)
    out = []
    for f in faces:
        t = [k[i] for i in f]
        r = min(range(3), key=lambda i: t[i])  # rotation that keeps the orientation
        out.append((t[r], t[(r + 1) % 3], t[(r + 2) % 3]))
    return out


def check(source, mask, result):
    """(protected vertices, protected faces, missing vertices, missing faces, extra faces inside the
    zone (three protected vertices), extra faces at its border (one or two protected vertices))."""
    vk = _keys(source.points)
    prot = {vk[i] for i in np.flatnonzero(mask)}
    rk = _keys(result.points)
    result_vertices = set(rk)
    missing_vertices = sum(1 for k in prot if k not in result_vertices)
    sf = np.asarray(source.regular_faces)
    protected_faces = sf[mask[sf].any(axis=1)]
    expected = set(_face_keys(source.points, protected_faces))
    rf = np.asarray(result.regular_faces)
    count = np.array([sum(rk[i] in prot for i in f) for f in rf]) if len(rf) else np.zeros(0, dtype=int)
    got = set(_face_keys(result.points, rf[count > 0]))
    extra = got - expected
    inside = set(_face_keys(result.points, rf[count == 3])) - expected
    return len(prot), len(expected), missing_vertices, len(expected - got), len(inside), len(extra) - len(inside)


def masks(mesh):
    pts, diag = np.asarray(mesh.points), mesh.length
    out = {}
    for name, seed, radius, balls in (("ball 5%", 1, 0.05, 1), ("ball 12%", 2, 0.12, 1), ("two balls 5%", 3, 0.05, 2)):
        rng = np.random.default_rng(seed)
        m = np.zeros(len(pts), dtype=bool)
        for c in pts[rng.choice(len(pts), balls, replace=False)]:
            m |= np.linalg.norm(pts - c, axis=1) <= radius * diag
        out[name] = m
    return out


def main():
    folder = os.environ.get("ADAPTIVE_REMESHER_HOLDOUT", r"C:\Users\AnniDin00\Downloads\holdout_khronos")
    rows = []
    models = 0
    for path in sorted(glob.glob(os.path.join(folder, "*.glb"))):
        if models >= MAX_MODELS:
            break
        if ONLY and os.path.splitext(os.path.basename(path))[0] not in ONLY:
            continue
        try:
            src = rc.load_and_prepare_mesh(path, clean=None)
        except Exception:
            continue
        if not MIN_TRIANGLES <= src.n_cells <= MAX_TRIANGLES:
            continue
        models += 1
        for mname, mask in masks(src).items():
            if not mask.any():
                continue
            for config, auto in (("mask only", False), ("full pipeline", True)):
                res = rc.run_decimation_pipeline(
                    src, rc.DecimationSettings(engine="qem", reduction_pct=90.0),
                    rc.ProtectionSettings(protect_uv_seams=False, auto_error_protection=auto,
                                          lower_reduction_if_needed=auto),
                    manual_mask=mask,
                )
                welded, wmask = rc._weld_coincident(src, res.mask, keep_uv=True)
                e = np.sort(np.concatenate([np.asarray(welded.regular_faces)[:, c] for c in ([0, 1], [1, 2], [2, 0])]), axis=1)
                nm = int((np.unique(e, axis=0, return_counts=True)[1] > 2).sum())
                nv, nf, mv, mf, inside, border = check(welded, wmask, res.mesh)
                rows.append({
                    "model": os.path.splitext(os.path.basename(path))[0], "mask": mname, "config": config,
                    "input_tris": src.n_cells, "result_tris": res.mesh.n_cells,
                    "protected_vertices": nv, "protected_faces": nf, "missing_vertices": mv,
                    "missing_faces": mf, "extra_faces_inside": inside, "extra_faces_at_border": border,
                    "source_non_manifold_edges": nm,
                })
                print(rows[-1], flush=True)
    exact = sum(1 for r in rows if r["missing_vertices"] == r["missing_faces"] == r["extra_faces_inside"] == 0)
    summary = {"models": models, "runs": len(rows), "exact": exact}
    print(summary)
    json.dump({"summary": summary, "results": rows}, open(OUT, "w"), indent=1)


if __name__ == "__main__":
    main()
