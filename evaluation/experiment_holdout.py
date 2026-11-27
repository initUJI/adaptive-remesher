"""Hold-out evaluation of the automatic flow (see HOLDOUT_PROTOCOL.md, written before the data).

Runs `experiment_auto_flow.run` (the flow exactly as in the application, 90% request, 1% limit) on
every .glb of the folder given by ADAPTIVE_REMESHER_HOLDOUT, after the exclusions fixed in the
protocol: a file that cannot be loaded as a triangle mesh, fewer than 1,000 triangles, no texture
coordinates or no base-colour image (a model with several textured materials is no longer
excluded: the application bakes all of them, see HOLDOUT_PROTOCOL.md). Each exclusion is recorded
with its reason. Nothing is tuned.

Run: python -u evaluation/experiment_holdout.py   (or import `main`)
Writes evaluation/results/holdout_auto_flow.json (or ADAPTIVE_REMESHER_HOLDOUT_OUT)
"""

import json
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import remesh_core as rc  # noqa: E402
from materials import load_material_set  # noqa: E402
from evaluation.experiment_auto_flow import run  # noqa: E402

RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")
MIN_TRIANGLES = 1000


def textured_materials(path: str) -> int:
    """Number of materials of a .glb that have a base-colour texture."""
    with open(path, "rb") as f:
        data = f.read()
    length, kind = struct.unpack_from("<II", data, 12)
    doc = json.loads(data[20 : 20 + length].decode("utf-8"))
    return sum(1 for m in doc.get("materials", []) if "baseColorTexture" in m.get("pbrMetallicRoughness", {}))


def exclusion_reason(path: str):
    try:
        source = rc.load_and_prepare_mesh(path, clean=None)
    except Exception as exc:
        return f"cannot be loaded as a triangle mesh ({type(exc).__name__})"
    if source.n_cells < MIN_TRIANGLES:
        return f"fewer than {MIN_TRIANGLES} triangles ({source.n_cells})"
    if not rc.mesh_has_texture_coords(source):
        return "no texture coordinates"
    materials = load_material_set(path)
    if materials is None or "base" not in materials.available():
        return "no base-colour image"
    return None


def main():
    folder = os.environ.get("ADAPTIVE_REMESHER_HOLDOUT", r"C:\Users\AnniDin00\Downloads\holdout_khronos")
    rows, excluded = [], []
    for name in sorted(os.listdir(folder)):
        if not name.lower().endswith(".glb"):
            continue
        path = os.path.join(folder, name)
        reason = exclusion_reason(path)
        if reason:
            excluded.append({"model": name, "reason": reason})
            print(f"EXCLUDED {name}: {reason}", flush=True)
            continue
        row = run(os.path.splitext(name)[0], "Hold-out", path, in_dataset=False)
        rows.append(row)
        print(
            f"{name[:30]:30} tris {row['input_tris']:>8} red {row['reduction_pct']:5.1f}% geom {row['geometry_error_pct']:.3f}% "
            f"colour {row.get('base_error_mean_pct', float('nan')):.2f}% normal {row.get('shading_normal_mean_deg', float('nan')):.1f}deg "
            f"({row['runtime_s']:.0f}s)", flush=True,
        )
    out = os.environ.get("ADAPTIVE_REMESHER_HOLDOUT_OUT", "holdout_auto_flow.json")
    with open(os.path.join(RESULTS_DIR, out), "w", encoding="utf-8") as fh:
        json.dump({"results": rows, "excluded": excluded}, fh, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
