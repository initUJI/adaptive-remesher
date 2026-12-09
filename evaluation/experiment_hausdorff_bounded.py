"""Hausdorff-bounded simplification baseline.

A tolerance-driven simplifier: for each baseline engine (welded input), the
reduction is bisected so that the bidirectional maximum error (the same
measure as everywhere else, % of the bounding-box diagonal) is as large as
possible without exceeding TOLERANCE_PCT. The result is the highest
reduction that engine reaches inside the same bound the application's
error-bounded flow enforces, compared with the reduction of that flow
(results/error_bounded_qem_99.json, QEM at a 99% request with refinement and lowering).

Run: python -u -m evaluation.experiment_hausdorff_bounded
Writes evaluation/results/hausdorff_bounded.{csv,json}
"""

import csv
import json
import os
import time

from evaluation.dataset_catalog import CATALOG, MODELS_ROOT
from evaluation.experiment_baselines import METHODS, score
from remesh_core import load_and_prepare_mesh

RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")
TOLERANCE_PCT = 1.0
ITERATIONS = 7
ENGINES = ("MeshLab QEM (welded input)", "fast-simplification (welded input)")


def bisect_reduction(source, fn):
    """Highest reduction (%) whose error stays within TOLERANCE_PCT (0 if none)."""
    lo, hi, best = 0.0, 99.0, None
    for _ in range(ITERATIONS):
        mid = (lo + hi) / 2
        s = score(source, fn(source, mid))
        if s["error_max_pct_of_diagonal"] <= TOLERANCE_PCT:
            lo, best = mid, s
        else:
            hi = mid
    return best


def main():
    ours = {r["model"]: r for r in json.load(open(os.path.join(RESULTS_DIR, "error_bounded_qem_99.json"), encoding="utf-8"))}
    methods = dict(METHODS)
    rows = []
    for cat, fname, display, *_ in CATALOG:
        source = load_and_prepare_mesh(os.path.join(MODELS_ROOT, cat, fname), clean=None)
        o = ours[display]
        row = {"model": display, "input_tris": source.n_cells,
               "ours_reduction_pct": round(100 * (1 - o["output_tris"] / o["input_tris"]), 2),
               "ours_error_pct": o["error_max_pct_of_diagonal"]}
        for name in ENGINES:
            t0 = time.perf_counter()
            b = bisect_reduction(source, methods[name])
            key = name.split()[0]
            row[f"{key}_reduction_pct"] = b["reduction_pct"] if b else 0.0
            row[f"{key}_error_pct"] = b["error_max_pct_of_diagonal"] if b else None
            row[f"{key}_runtime_s"] = round(time.perf_counter() - t0, 1)
        rows.append(row)
        print("OK", display[:30], row, flush=True)
    with open(os.path.join(RESULTS_DIR, "hausdorff_bounded.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    with open(os.path.join(RESULTS_DIR, "hausdorff_bounded.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
