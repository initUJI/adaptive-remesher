import numpy as np
import pytest
import pyvista as pv
import vtk
from scipy.spatial import cKDTree  # type: ignore[attr-defined]

from remesh_core import (
    ENGINE_DECIMATE_PRO,
    ENGINE_QEM,
    CleanSettings,
    DecimationSettings,
    ProtectionSettings,
    bidirectional_error_summary,
    clean_mesh,
    decimate_pro,
    decimate_qem,
    _weld_coincident,
    decimate_with_mask,
    ensure_active_texture_coords,
    error_summary,
    load_and_prepare_mesh,
    load_base_color_texture,
    measure_bidirectional_error,
    measure_error,
    mesh_has_texture_coords,
    refine_by_error,
    run_decimation_pipeline,
    save_texture_with_mesh,
    seam_protection_limits_reduction,
    seam_vertex_fraction,
    auto_flow_options,
    should_cut_uv_seams,
    transfer_texture_coords,
    uv_seam_point_mask,
)


# --- textures / UV ---


def test_mesh_has_texture_coords_false_by_default(sphere_mesh):
    assert not mesh_has_texture_coords(sphere_mesh)


def test_ensure_active_texture_coords_activates_named_uv_array():
    # A hand-built PolyData (unlike pv.Plane(), which already comes with
    # active UVs by default) so we start from a mesh with no texture.
    points = np.array(
        [
            [0.0, 0.0, 0.0],
            [1.0, 0.0, 0.0],
            [1.0, 1.0, 0.0],
            [0.0, 1.0, 0.0],
        ]
    )
    faces = np.array([3, 0, 1, 2, 3, 0, 2, 3], dtype=np.int64)
    mesh = pv.PolyData(points, faces)
    assert mesh.active_texture_coordinates is None

    uv = np.random.default_rng(0).random((mesh.n_points, 2))
    mesh.point_data["UVMap"] = uv
    assert not mesh_has_texture_coords(mesh)

    ensure_active_texture_coords(mesh)

    assert mesh_has_texture_coords(mesh)
    np.testing.assert_allclose(mesh.active_texture_coordinates, uv)


def test_ensure_active_texture_coords_is_noop_if_already_active(sphere_mesh):
    ensure_active_texture_coords(sphere_mesh)  # must not raise or change anything
    assert not mesh_has_texture_coords(sphere_mesh)


def test_uv_seam_point_mask_detects_seam(uv_seam_mesh):
    mask = uv_seam_point_mask(uv_seam_mesh)
    assert mask.tolist() == [True, False, False, True, False]


def test_uv_seam_point_mask_without_uv_returns_all_false(sphere_mesh):
    mask = uv_seam_point_mask(sphere_mesh)
    assert mask.shape == (sphere_mesh.n_points,)
    assert not mask.any()


# --- cleanup ---


def test_clean_mesh_removes_small_distant_fragment():
    big = pv.Sphere(theta_resolution=20, phi_resolution=20).triangulate()
    tiny = pv.Sphere(radius=0.01, center=(10, 10, 10), theta_resolution=6, phi_resolution=6).triangulate()
    combined = big.merge(tiny)
    assert combined.length > 10  # the diagonal is dominated by the distant fragment

    cleaned = clean_mesh(combined, min_component_pct=5.0)

    # Without the distant fragment, the result's diagonal goes back to the
    # big sphere's (~1), well below the combined set's.
    assert cleaned.length < 2.0
    assert cleaned.n_cells < combined.n_cells


def test_clean_mesh_keeps_single_component_mesh(sphere_mesh):
    cleaned = clean_mesh(sphere_mesh, min_component_pct=5.0)
    assert cleaned.n_cells > 0
    assert cleaned.length == pytest.approx(sphere_mesh.length, rel=1e-3)


# --- decimation (individual engines) ---


def test_decimate_pro_reduces_cell_count(sphere_mesh):
    result = decimate_pro(
        sphere_mesh,
        reduction=0.5,
        feature_angle=15.0,
        preserve_topology=True,
        boundary_vertex_deletion=False,
        splitting=True,
    )
    assert 0 < result.n_cells < sphere_mesh.n_cells


def test_decimate_qem_reduces_cell_count(sphere_mesh):
    result = decimate_qem(
        sphere_mesh,
        reduction=0.5,
        volume_preservation=True,
        use_uv_weight=False,
        tcoords_weight=1.0,
        boundary_locked=False,
    )
    assert 0 < result.n_cells < sphere_mesh.n_cells


def test_decimate_pro_no_cells_is_passthrough():
    empty = pv.PolyData()
    result = decimate_pro(empty, 0.5, feature_angle=15.0, preserve_topology=True,
                           boundary_vertex_deletion=False, splitting=True)
    assert result is empty


# --- protection mask ---


def test_decimate_with_mask_preserves_protected_points(sphere_mesh):
    mask = sphere_mesh.points[:, 2] > 0  # protected hemisphere
    settings = DecimationSettings(engine=ENGINE_DECIMATE_PRO, reduction_pct=90, preserve_topology=False)

    result = decimate_with_mask(sphere_mesh, mask, settings)

    protected_points = sphere_mesh.points[mask]
    tree = cKDTree(result.points)
    dist, _ = tree.query(protected_points)
    assert np.all(dist < 1e-6)


def test_decimate_with_mask_qem_seam_is_watertight(sphere_mesh):
    """Regression: with the QEM engine, the seam between the protected
    region and the decimated one used to open up (non-manifold edges after
    the merge) starting at ~70% reduction with the old boundary weight
    (1000), because vtkQuadricDecimation only penalizes the cost of
    touching the boundary, it doesn't lock it like vtkDecimatePro. With the
    current weight (1e10) it stays perfectly welded up to ~90% reduction
    (manually verified with a sweep of resolutions/masks; see
    decimate_qem). At 80% -used here- it's reliable in every case tested."""
    mask = sphere_mesh.points[:, 2] > 0.3
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=80, volume_preservation=False)

    result = decimate_with_mask(sphere_mesh, mask, settings)

    problem_edges = result.extract_feature_edges(
        boundary_edges=True, non_manifold_edges=True, feature_edges=False, manifold_edges=False
    )
    assert problem_edges.n_cells == 0


def test_decimate_with_mask_qem_seam_is_watertight_at_extreme_reduction(sphere_mesh):
    """Regression for `_weld_seam_gaps`: before adding the residual-gap
    closing step in `decimate_with_mask`, 98% reduction left boundary edges
    unwelded on the seam (a genuine T-junction, not solvable by raising
    `merge_points`'s tolerance nor with a standard non-manifold repair,
    verified empirically). With the gap-closing step added, this
    resolution/mask stays perfectly welded up to 98% (above ~99% the
    remaining gap is no longer a simple polygon and PyMeshLab can't always
    close it fully, see `_weld_seam_gaps`)."""
    mask = sphere_mesh.points[:, 2] > 0.3
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=98, volume_preservation=False)

    result = decimate_with_mask(sphere_mesh, mask, settings)

    problem_edges = result.extract_feature_edges(
        boundary_edges=True, non_manifold_edges=True, feature_edges=False, manifold_edges=False
    )
    assert problem_edges.n_cells == 0


def _fully_disconnected_grid(rows: int = 4, cols: int = 4) -> pv.PolyData:
    """A flat grid where every triangle has its own private 3 vertices -
    no two triangles share a vertex index at all, even though many of
    them are at the same 3D position. Reproduces the real-world export
    pattern (found on 4 of 18 models in the evaluation dataset) that used
    to make `vtkDecimatePro` a silent no-op: it collapses edges via
    triangle adjacency, and this mesh has none."""
    points = []
    faces = []
    for r in range(rows - 1):
        for c in range(cols - 1):
            p00 = (c, r, 0.0)
            p01 = (c + 1, r, 0.0)
            p10 = (c, r + 1, 0.0)
            p11 = (c + 1, r + 1, 0.0)
            base = len(points)
            points.extend([p00, p10, p11, p00, p11, p01])
            faces.append([3, base, base + 1, base + 2])
            faces.append([3, base + 3, base + 4, base + 5])
    return pv.PolyData(np.array(points), np.array(faces, dtype=np.int64).ravel())


def test_decimate_pro_welds_fully_disconnected_mesh():
    """Regression: `vtkDecimatePro` used to achieve exactly 0% reduction
    on a mesh with no shared edges between triangles (see
    `_weld_if_fully_disconnected`) - it has nothing to collapse. It now
    detects this case and welds coincident points first."""
    mesh = _fully_disconnected_grid()
    settings = DecimationSettings(engine=ENGINE_DECIMATE_PRO, reduction_pct=50, preserve_topology=False)

    result = decimate_pro(
        mesh, settings.reduction, settings.feature_angle,
        settings.preserve_topology, settings.boundary_vertex_deletion, settings.splitting,
    )

    assert result.n_cells < mesh.n_cells


def test_decimate_with_mask_repairs_non_manifold_edge():
    """Regression: `decimate_with_mask`'s unmasked path could return a
    non-manifold edge introduced by `vtkDecimatePro` itself, with no
    masking/merging involved at all (found on real scans - Stanford
    Armadillo, Stanford Bunny; `vtkQuadricDecimation` didn't reproduce
    it). `_repair_non_manifold_edges_if_any` now runs on every
    `decimate_with_mask` call, including this unmasked path. Uses a
    hand-built textbook non-manifold edge (3 faces fanned around one
    shared edge) directly, decimated at 0% reduction so the input passes
    through materially unchanged and only the repair step can be
    responsible for the result being clean."""
    points = np.array([
        [0.0, 0.0, 0.0],  # A
        [1.0, 0.0, 0.0],  # B - edge AB shared by all 3 faces below
        [0.0, 1.0, 0.0],  # C
        [0.0, -1.0, 0.0],  # D
        [0.0, 0.0, 1.0],  # E
    ])
    faces = np.array([
        [3, 0, 1, 2],
        [3, 0, 1, 3],
        [3, 0, 1, 4],
    ], dtype=np.int64)
    mesh = pv.PolyData(points, faces.ravel())
    problem_edges_before = mesh.extract_feature_edges(
        boundary_edges=False, non_manifold_edges=True, feature_edges=False, manifold_edges=False
    )
    assert problem_edges_before.n_cells == 1  # sanity check on the hand-built input itself

    mask = np.zeros(mesh.n_points, dtype=bool)
    settings = DecimationSettings(engine=ENGINE_DECIMATE_PRO, reduction_pct=0)

    result = decimate_with_mask(mesh, mask, settings)

    problem_edges_after = result.extract_feature_edges(
        boundary_edges=False, non_manifold_edges=True, feature_edges=False, manifold_edges=False
    )
    assert problem_edges_after.n_cells == 0


def test_decimate_with_mask_qem_seam_closed_by_residual_gap_stitcher():
    """Regression for `_stitch_residual_boundary_gaps`: at this resolution,
    mask and reduction level (deliberately different from the `sphere_mesh`
    fixture's: at that specific resolution the residual, although
    reproducible, is no longer a simple polygon and even the final stitch
    doesn't close it completely -see known limitations in the CHANGELOG),
    `_weld_seam_gaps` (PyMeshLab's hole closing) alone left 5 boundary
    edges unwelded -a 'bowtie' vertex that no PyMeshLab/VTK repair filter
    tried knows how to resolve (several attempts documented in
    `_weld_seam_gaps`). The fan triangulation of
    `_stitch_residual_boundary_gaps` as a last resort closes them
    completely here."""
    sphere = pv.Sphere(theta_resolution=30, phi_resolution=30).triangulate()
    mask = sphere.points[:, 2] > 0.3
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=99, volume_preservation=False)

    result = decimate_with_mask(sphere, mask, settings)

    problem_edges = result.extract_feature_edges(
        boundary_edges=True, non_manifold_edges=True, feature_edges=False, manifold_edges=False
    )
    assert problem_edges.n_cells == 0


def test_decimate_with_mask_never_raises_when_pymeshlab_repair_rejects_mesh():
    """Regression: in a handful of resolution/mask combinations, the mesh
    resulting from the merge has genuinely non-manifold edges (shared by 3+
    faces), not just the usual T-junction, and PyMeshLab rejects
    `meshing_close_holes` with an exception instead of repairing it.
    `_weld_seam_gaps` must catch it and return the unrepaired mesh instead
    of letting it blow up all of `decimate_with_mask` (and with it, the
    whole `run_decimation_pipeline`)."""
    sphere = pv.Sphere(theta_resolution=25, phi_resolution=25).triangulate()
    mask = sphere.points[:, 2] > 0.3
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=99, volume_preservation=False)

    result = decimate_with_mask(sphere, mask, settings)  # must not raise

    assert result.n_cells > 0


def test_decimate_with_mask_stitch_bowtie_does_not_leave_non_manifold_edge():
    """Regression: found by a 117-combo sweep (13 resolutions x 3 mask
    shapes x reduction in {99, 99.5, 99.9}) checking the known limitation
    from TECHNICAL_DOCUMENTATION.md section 6 - 16 combos (13.7%) still
    had a non-manifold edge even after `_repair_non_manifold_edges_if_any`
    (section 5.6). Root cause, confirmed by instrumenting each stage:
    `_stitch_residual_boundary_gaps`'s own fan triangulation at a bowtie
    vertex can itself introduce a genuinely non-manifold edge (not just a
    non-manifold vertex, which its docstring already anticipated as
    acceptable) - the earlier repair pass can't have caught this since it
    runs before the stitch step exists to introduce it. A second repair
    pass at the very end of `decimate_with_mask` (guarded by the same
    cheap check, so a no-op everywhere else - confirmed 0/18 real models
    needed it) fixes every one of the 16 failing combos, at the cost of a
    handful of new boundary edges where it fires (4-12, vs. dozens+
    before `_weld_seam_gaps`/`_stitch_residual_boundary_gaps` existed at
    all) - a deliberate trade, not a full close of this limitation."""
    sphere = pv.Sphere(theta_resolution=55, phi_resolution=55).triangulate()
    mask = sphere.points[:, 0] > 0  # "hemisphere" mask from the sweep
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=99.5, volume_preservation=False)

    result = decimate_with_mask(sphere, mask, settings)

    non_manifold = result.extract_feature_edges(
        boundary_edges=False, non_manifold_edges=True, feature_edges=False, manifold_edges=False
    )
    assert non_manifold.n_cells == 0


def test_decimate_with_mask_no_mask_decimates_everything(sphere_mesh):
    mask = np.zeros(sphere_mesh.n_points, dtype=bool)
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=50)

    result = decimate_with_mask(sphere_mesh, mask, settings)

    assert 0 < result.n_cells < sphere_mesh.n_cells


# --- geometric error ---


def test_error_summary_empty_array():
    assert error_summary(np.array([])) == (0.0, 0.0, 0.0)


def test_error_summary_values():
    errors = np.array([0.0, 1.0, 2.0, 3.0, 100.0])
    max_e, mean_e, p95_e = error_summary(errors)
    assert max_e == 100.0
    assert mean_e == pytest.approx(21.2)
    assert p95_e == pytest.approx(np.percentile(errors, 95))


def test_measure_bidirectional_error_detects_fully_removed_feature():
    """The original direction (result->source) fails to detect that an
    entire chunk of the original has disappeared from the result: every
    face that survives in `result` was already in `source`, so its
    distance to the original surface is ~0 regardless of what's missing.
    The reverse direction (source->result) does detect it, because the
    `source` faces that made up the removed part no longer have any
    surface nearby in `result`."""
    base = pv.Plane(i_resolution=10, j_resolution=10).triangulate()
    # Bump far from the base, so its absence is unambiguous.
    bump = pv.Plane(i_resolution=2, j_resolution=2, center=(10, 10, 5)).triangulate()
    source = base.merge(bump, merge_points=False)
    result = base  # "forgets" the bump entirely, like a decimation that flattened it out completely

    fwd_errors, _, rev_errors, _ = measure_bidirectional_error(source, result)

    fwd_max, _, _ = error_summary(fwd_errors)
    rev_max, _, _ = error_summary(rev_errors)
    assert fwd_max < 1e-6
    assert rev_max > 1.0


def test_bidirectional_error_summary_pools_and_splits_by_direction():
    fwd_errors = np.array([0.0, 1.0, 2.0])
    rev_errors = np.array([0.0, 10.0])

    stats = bidirectional_error_summary(fwd_errors, rev_errors)

    assert stats.max_fwd == 2.0
    assert stats.max_rev == 10.0
    assert stats.max == 10.0 == max(stats.max_fwd, stats.max_rev)
    pooled_max, pooled_mean, pooled_p95 = error_summary(np.concatenate([fwd_errors, rev_errors]))
    assert (stats.max, stats.mean, stats.p95) == (pooled_max, pooled_mean, pooled_p95)


def test_refine_by_error_respects_max_iterations(sphere_mesh):
    """`max_iterations` caps how many times `refine_by_error` can decimate
    again; with a threshold so strict it's never fully satisfied, it must
    not exceed the requested limit even if the error is still above the
    threshold after that pass."""
    mask = np.zeros(sphere_mesh.n_points, dtype=bool)
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=90)
    result = decimate_with_mask(sphere_mesh, mask, settings)

    _, _, _, iterations, _ = refine_by_error(
        sphere_mesh, result, mask, settings, error_threshold_pct=0.001, max_iterations=1
    )

    assert iterations <= 1


def _boundary_edge_count(mesh: pv.PolyData) -> int:
    return mesh.extract_feature_edges(
        boundary_edges=True, non_manifold_edges=False, feature_edges=False, manifold_edges=False
    ).n_cells


def _sphere_with_opening() -> pv.PolyData:
    """Sphere with a large cap removed: a real opening that belongs to the
    source mesh (as on scans), not a seam gap created by decimation."""
    sphere = pv.Sphere(theta_resolution=128, phi_resolution=128).triangulate()
    keep = np.where(sphere.cell_centers().points[:, 2] < 0.25)[0]
    return sphere.extract_cells(keep).extract_surface(algorithm="dataset_surface").triangulate()


def test_decimate_with_mask_leaves_source_opening_open():
    """Regression: the weld/stitch repair used to cap every boundary loop,
    including openings that already exist in the source mesh, bridging
    them with triangles that lie away from the surface. Only gaps at the
    protected/decimated interface may be closed."""
    source = _sphere_with_opening()
    assert _boundary_edge_count(source) > 100  # larger than the weld stage's hole limit
    mask = source.points[:, 0] > 0.2
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=80)

    result = decimate_with_mask(source, mask, settings)

    assert _boundary_edge_count(result) > 0
    # No cap triangle bridges the opening: the result stays on the source.
    distance = vtk.vtkImplicitPolyDataDistance()
    distance.SetInput(source)
    forward, _ = measure_error(result, distance)
    assert forward.max() < 0.02 * source.length


def test_refine_by_error_never_returns_worse_than_initial_result(sphere_mesh):
    """More protection does not always lower the error once the interface
    repair is measured, so `refine_by_error` keeps the best pass, the
    initial result included."""
    mask = np.zeros(sphere_mesh.n_points, dtype=bool)
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=95)
    initial = decimate_with_mask(sphere_mesh, mask, settings)
    forward, _, reverse, _ = measure_bidirectional_error(sphere_mesh, initial)
    initial_max = max(forward.max(), reverse.max())

    _, _, stats, _, _ = refine_by_error(
        sphere_mesh, initial, mask, settings, error_threshold_pct=0.001, max_iterations=3
    )

    assert stats.max <= initial_max + 1e-12


# --- full pipeline ---


def test_run_decimation_pipeline_reduces_triangle_count(sphere_mesh):
    decimation = DecimationSettings(engine=ENGINE_DECIMATE_PRO, reduction_pct=50, preserve_topology=True)
    protection = ProtectionSettings(protect_uv_seams=False, auto_error_protection=True, error_threshold_pct=1.0)

    result = run_decimation_pipeline(sphere_mesh, decimation, protection)

    assert result.original_tris == sphere_mesh.n_cells
    assert 0 < result.result_tris < sphere_mesh.n_cells
    assert result.reduction_real_pct > 0
    assert result.error_max is not None
    assert result.manual_protected_points == 0
    assert result.uv_seam_protected_points == 0
    # With no protected region, the unprotected zone IS the whole mesh, so
    # the zone-relative and whole-mesh reduction ratios should match.
    assert result.unprotected_zone_tris_before == sphere_mesh.n_cells
    assert result.unprotected_zone_reduction_pct == pytest.approx(result.reduction_real_pct, abs=0.5)
    assert result.error_max == pytest.approx(max(result.error_max_fwd, result.error_max_rev))


def test_pipeline_zone_reduction_diverges_from_global_with_large_protection(sphere_mesh):
    """Regression: reduction_real_pct is a whole-mesh ratio, diluted by
    however much of the mesh is protected (never fed to the decimator),
    while unprotected_zone_reduction_pct tracks what SetTargetReduction
    actually applies to. A large protected region should make the two
    numbers diverge noticeably."""
    manual_mask = np.zeros(sphere_mesh.n_points, dtype=bool)
    manual_mask[: sphere_mesh.n_points * 3 // 4] = True  # protect ~75% of the mesh
    decimation = DecimationSettings(engine=ENGINE_QEM, reduction_pct=90)
    protection = ProtectionSettings(protect_uv_seams=False, auto_error_protection=False)

    result = run_decimation_pipeline(
        sphere_mesh, decimation, protection, manual_mask=manual_mask
    )

    assert result.unprotected_zone_reduction_pct > result.reduction_real_pct + 10


def test_run_decimation_pipeline_respects_manual_mask(sphere_mesh):
    manual_mask = np.zeros(sphere_mesh.n_points, dtype=bool)
    manual_mask[: sphere_mesh.n_points // 4] = True
    decimation = DecimationSettings(engine=ENGINE_QEM, reduction_pct=80)
    protection = ProtectionSettings(protect_uv_seams=False, auto_error_protection=False)

    result = run_decimation_pipeline(sphere_mesh, decimation, protection, manual_mask=manual_mask)

    assert result.manual_protected_points == int(manual_mask.sum())
    protected_points = sphere_mesh.points[manual_mask]
    tree = cKDTree(result.mesh.points)
    dist, _ = tree.query(protected_points)
    assert np.all(dist < 1e-6)


def test_run_decimation_pipeline_protects_uv_seams(uv_seam_mesh):
    decimation = DecimationSettings(engine=ENGINE_QEM, reduction_pct=10)
    protection = ProtectionSettings(protect_uv_seams=True, auto_error_protection=False)

    result = run_decimation_pipeline(uv_seam_mesh, decimation, protection)

    assert result.uv_seam_protected_points == 2


def test_run_decimation_pipeline_raises_when_result_is_empty():
    # target_reduction is a goal, not a guarantee (vtkDecimatePro doesn't
    # necessarily leave an actual mesh at 0 faces even if 100% is
    # requested), so the "no faces" case is forced with an already-empty
    # source mesh.
    empty = pv.PolyData()
    decimation = DecimationSettings(engine=ENGINE_DECIMATE_PRO, reduction_pct=50)
    protection = ProtectionSettings(protect_uv_seams=False, auto_error_protection=False)

    with pytest.raises(ValueError):
        run_decimation_pipeline(empty, decimation, protection)


# --- loading from disk ---


def test_load_and_prepare_mesh_reads_and_cleans(tmp_path, sphere_mesh):
    path = tmp_path / "sphere.obj"
    sphere_mesh.save(str(path))

    mesh = load_and_prepare_mesh(str(path), CleanSettings(min_component_pct=0))

    assert mesh.n_cells > 0


def test_load_and_prepare_mesh_without_clean_settings(tmp_path, sphere_mesh):
    path = tmp_path / "sphere.obj"
    sphere_mesh.save(str(path))

    mesh = load_and_prepare_mesh(str(path), None)

    assert mesh.n_cells == sphere_mesh.n_cells


def test_load_and_prepare_mesh_rejects_empty_file(tmp_path):
    path = tmp_path / "empty.vtp"
    pv.PolyData().save(str(path))

    with pytest.raises(ValueError):
        load_and_prepare_mesh(str(path), None)


# --- texture coordinate transfer ---


def _plane_with_uv(n=20):
    plane = pv.Plane(i_resolution=n, j_resolution=n).triangulate()
    plane.active_texture_coordinates = np.asarray(plane.points[:, :2])
    return plane


def test_transfer_texture_coords_is_exact_on_a_plane():
    source = _plane_with_uv()
    bare = pv.PolyData(source.points.copy(), source.faces.copy())
    decimated = decimate_qem(bare, 0.8, True, False, 1.0, False)

    result = transfer_texture_coords(source, decimated)

    np.testing.assert_allclose(result.active_texture_coordinates, result.points[:, :2], atol=1e-6)
    assert result.n_cells == decimated.n_cells


def test_transfer_texture_coords_recreates_the_seam():
    # Two halves of a strip sharing the line x == 1, but with different UV.
    left = pv.Plane(center=(0.5, 0, 0), i_size=1, j_size=1, i_resolution=4, j_resolution=4).triangulate()
    right = pv.Plane(center=(1.5, 0, 0), i_size=1, j_size=1, i_resolution=4, j_resolution=4).triangulate()
    uv = np.vstack([left.points[:, :2], right.points[:, :2] + [10.0, 0.0]])
    source = left.merge(right, merge_points=False)
    source.active_texture_coordinates = uv
    welded = pv.PolyData(source.points.copy(), source.faces.copy()).clean(tolerance=1e-9)

    result = transfer_texture_coords(source, welded)

    assert result.n_points > welded.n_points  # seam vertices were split again
    out_uv = result.active_texture_coordinates
    for tri in result.regular_faces:
        u = out_uv[tri, 0]
        assert (u.max() <= 1.0 + 1e-6) or (u.min() >= 11.0 - 1e-6)


def test_transfer_texture_coords_without_source_uv_returns_target(sphere_mesh):
    out = transfer_texture_coords(sphere_mesh, sphere_mesh.copy())
    assert not mesh_has_texture_coords(out)


def test_clean_mesh_keeps_texture_coordinates():
    source = _plane_with_uv()

    cleaned = clean_mesh(source, min_component_pct=0)

    assert mesh_has_texture_coords(cleaned)
    np.testing.assert_allclose(cleaned.active_texture_coordinates, cleaned.points[:, :2], atol=1e-6)


def test_load_base_color_texture_reads_gltf_image(tmp_path):
    import json

    from PIL import Image

    Image.new("RGB", (4, 2), (200, 30, 30)).save(tmp_path / "color.png")
    gltf = {
        "asset": {"version": "2.0"},
        "images": [{"uri": "color.png"}],
        "textures": [{"source": 0}],
        "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
    }
    (tmp_path / "model.gltf").write_text(json.dumps(gltf))

    texture = load_base_color_texture(str(tmp_path / "model.gltf"))

    assert texture is not None
    assert tuple(texture.dimensions[:2]) == (4, 2)


def test_load_base_color_texture_reads_obj_material(tmp_path):
    from PIL import Image

    Image.new("RGB", (3, 3), (10, 200, 10)).save(tmp_path / "diffuse.png")
    (tmp_path / "m.mtl").write_text("newmtl a\nmap_Kd diffuse.png\n")
    (tmp_path / "m.obj").write_text("mtllib m.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")

    assert load_base_color_texture(str(tmp_path / "m.obj")) is not None


def test_load_base_color_texture_is_none_without_image(tmp_path):
    (tmp_path / "m.obj").write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")

    assert load_base_color_texture(str(tmp_path / "m.obj")) is None
    assert load_base_color_texture(str(tmp_path / "missing.glb")) is None


def test_seam_protection_limits_reduction_heuristic():
    # Many frozen seam vertices and a big shortfall: hint.
    assert seam_protection_limits_reduction(90, 18, 4000, 9000)
    # Few seam vertices, or the reduction was reached: no hint.
    assert not seam_protection_limits_reduction(90, 18, 300, 9000)
    assert not seam_protection_limits_reduction(90, 85, 4000, 9000)
    assert not seam_protection_limits_reduction(90, 18, 0, 9000)
    assert not seam_protection_limits_reduction(90, 18, 10, 0)


def _two_row_texture():
    # Top row (index 0) red, bottom row blue: checks the vertical orientation.
    array = np.zeros((2, 2, 3), dtype=np.uint8)
    array[0] = (255, 0, 0)
    array[1] = (0, 0, 255)
    return pv.Texture(array)


def test_save_texture_with_mesh_links_texture_in_obj(tmp_path):
    from PIL import Image

    mesh = _plane_with_uv(4)
    path = str(tmp_path / "out.obj")
    mesh.save(path)

    image = save_texture_with_mesh(path, _two_row_texture())

    assert image is not None and image.endswith("out_texture.png")
    assert tuple(Image.open(image).convert("RGB").getpixel((0, 0))) == (255, 0, 0)  # top row stays on top
    assert "mtllib out.mtl" in (tmp_path / "out.obj").read_text()
    assert "usemtl material0" in (tmp_path / "out.obj").read_text()
    assert "map_Kd out_texture.png" in (tmp_path / "out.mtl").read_text()
    assert load_base_color_texture(path) is not None  # the viewer finds it again
    assert pv.read(path).n_cells == mesh.n_cells


def test_save_texture_with_mesh_marks_ply_and_ignores_stl(tmp_path):
    mesh = _plane_with_uv(4)
    ply = str(tmp_path / "out.ply")
    mesh.save(ply)

    assert save_texture_with_mesh(ply, _two_row_texture()) is not None
    assert b"comment TextureFile out_texture.png" in (tmp_path / "out.ply").read_bytes()
    assert pv.read(ply).n_cells == mesh.n_cells

    stl = str(tmp_path / "out.stl")
    mesh.save(stl)
    assert save_texture_with_mesh(stl, _two_row_texture()) is None
    assert save_texture_with_mesh(ply, None) is None


def _exploded(mesh):
    """The same surface with every face holding private copies of its vertices, as many exports store it."""
    tri = np.asarray(mesh.regular_faces)
    points = np.asarray(mesh.points)[tri].reshape(-1, 3)
    faces = np.hstack([np.full((len(tri), 1), 3), np.arange(len(points)).reshape(-1, 3)])
    return pv.PolyData(points, faces.astype(np.int64))


def test_weld_coincident_merges_private_copies_and_carries_the_mask():
    mesh = _exploded(pv.Sphere(theta_resolution=16, phi_resolution=16).triangulate())
    mask = np.zeros(mesh.n_points, dtype=bool)
    mask[0] = True  # one copy of a vertex is protected

    welded, welded_mask = _weld_coincident(mesh, mask)

    assert welded.n_points < mesh.n_points / 3
    assert welded_mask.sum() == 1  # protected if any copy was
    already, same_mask = _weld_coincident(welded, welded_mask)
    assert already is welded and same_mask is welded_mask  # nothing left to merge


def test_decimate_with_mask_welds_private_vertex_copies():
    sphere = pv.Sphere(theta_resolution=30, phi_resolution=30).triangulate()
    mesh = _exploded(sphere)
    settings = DecimationSettings(engine=ENGINE_QEM, reduction_pct=80.0)

    result = decimate_with_mask(mesh, np.zeros(mesh.n_points, dtype=bool), settings)

    assert result.n_cells < mesh.n_cells * 0.3
    fwd, _, rev, _ = measure_bidirectional_error(mesh, result)
    stats = bidirectional_error_summary(fwd, rev)
    assert max(stats.max_fwd, stats.max_rev) < 0.03 * mesh.length  # a coarse sphere, not a scrambled one


def test_seam_vertex_fraction_and_policy(uv_seam_mesh, sphere_mesh):
    assert seam_vertex_fraction(sphere_mesh) == 0.0  # no UV
    assert should_cut_uv_seams(sphere_mesh)

    few = seam_vertex_fraction(uv_seam_mesh)
    assert 0.0 < few < 1.0

    # Every face with its own UV island: every vertex is on a seam.
    tri = np.asarray(sphere_mesh.regular_faces)
    points = np.asarray(sphere_mesh.points)[tri].reshape(-1, 3)
    shattered = pv.PolyData(points, np.hstack([np.full((len(tri), 1), 3), np.arange(len(points)).reshape(-1, 3)]).astype(np.int64))
    shattered.active_texture_coordinates = np.random.default_rng(0).random((len(points), 2))
    assert seam_vertex_fraction(shattered) > 0.9
    assert not should_cut_uv_seams(shattered)


def test_pipeline_lowers_the_reduction_when_protection_cannot_meet_the_limit():
    mesh = pv.Sphere(theta_resolution=40, phi_resolution=40).triangulate()
    decimation = DecimationSettings(engine=ENGINE_QEM, reduction_pct=98.0)
    off = run_decimation_pipeline(
        mesh, decimation,
        ProtectionSettings(protect_uv_seams=False, auto_error_protection=True,
                           error_threshold_pct=0.1, lower_reduction_if_needed=False),
    )
    on = run_decimation_pipeline(
        mesh, decimation,
        ProtectionSettings(protect_uv_seams=False, auto_error_protection=True,
                           error_threshold_pct=0.1, lower_reduction_if_needed=True),
    )
    assert off.reduction_real_pct < 50.0  # protecting the violations kept most of the mesh
    assert on.reduction_lowered_to_pct is not None and on.reduction_lowered_to_pct < 98.0
    assert on.error_max <= 0.001 * mesh.length
    assert on.reduction_real_pct > off.reduction_real_pct


def test_cut_seams_splits_faces_that_straddle_a_seam():
    left = pv.Plane(center=(0.5, 0, 0), i_size=1, j_size=1, i_resolution=4, j_resolution=4).triangulate()
    right = pv.Plane(center=(1.5, 0, 0), i_size=1, j_size=1, i_resolution=4, j_resolution=4).triangulate()
    source = left.merge(right, merge_points=False)
    source.active_texture_coordinates = np.vstack([left.points[:, :2], right.points[:, :2] + [10.0, 0.0]])
    coarse = pv.Plane(center=(1.0, 0, 0), i_size=2, j_size=1, i_resolution=1, j_resolution=1).triangulate()

    plain = transfer_texture_coords(source, coarse)
    cut = transfer_texture_coords(source, coarse, cut_seams=True)

    def worst_centroid_error(mesh):
        pts, uv = mesh.points, mesh.active_texture_coordinates
        worst = 0.0
        for tri in mesh.regular_faces:
            x = pts[tri, 0].mean()
            expected = x if x < 1.0 else x + 10.0
            worst = max(worst, abs(uv[tri, 0].mean() - expected))
        return worst

    assert worst_centroid_error(plain) > 0.2  # the coarse faces stretch one chart over the seam
    assert worst_centroid_error(cut) < 0.05
    assert cut.n_cells > coarse.n_cells
    assert cut.area == pytest.approx(coarse.area, rel=1e-9)  # re-triangulated, not changed


def test_dense_error_sampling_never_reports_less_than_the_centroid():
    source = pv.Sphere(theta_resolution=40, phi_resolution=40).triangulate()
    coarse = decimate_qem(source, 0.97, True, False, 1.0, False)
    distance = vtk.vtkImplicitPolyDataDistance()
    distance.SetInput(source)

    centre, _ = measure_error(coarse, distance)
    dense, points = measure_error(coarse, distance, samples_per_face=7)

    assert dense.shape == centre.shape and points.shape == (coarse.n_cells, 3)
    assert np.all(dense >= centre - 1e-12)
    assert dense.max() > centre.max()  # big faces bulge between centre and corners


def test_auto_flow_options_follow_the_model(sphere_mesh, uv_seam_mesh):
    plain = auto_flow_options(sphere_mesh, has_normal_map=False, has_material=False, xatlas_ok=True)
    assert plain.engine == ENGINE_QEM and plain.auto_error_protection and plain.lower_reduction_if_needed
    assert not plain.protect_uv_seams and not plain.cut_seams and not plain.bake_normal_map and not plain.new_atlas

    textured = auto_flow_options(uv_seam_mesh, has_normal_map=True, has_material=True, xatlas_ok=True)
    assert textured.bake_normal_map and textured.new_atlas and not textured.protect_uv_seams
    assert not auto_flow_options(uv_seam_mesh, True, True, xatlas_ok=False).new_atlas  # needs xatlas
    assert not auto_flow_options(uv_seam_mesh, True, has_material=False, xatlas_ok=True).new_atlas


def test_decimate_with_mask_keeps_protected_faces_at_a_non_manifold_source_edge():
    """A source with an edge shared by three faces inside the protected region: the repair of
    non-manifold edges must split the vertices and not delete faces, so every protected face
    survives with its coordinates."""
    sphere = pv.Sphere(theta_resolution=30, phi_resolution=30).triangulate()
    pts = np.asarray(sphere.points)
    faces = sphere.regular_faces
    a, b = faces[0][0], faces[0][1]  # an edge of the sphere, to which a third face is added
    apex = pts[a] + (pts[b] - pts[a]) * 0.5 + np.array([0.0, 0.0, 0.3])
    pts = np.vstack([pts, apex])
    tri = np.vstack([faces, [a, b, len(pts) - 1]])
    mesh = pv.PolyData(pts, np.hstack([np.full((len(tri), 1), 3), tri]).astype(np.int64))
    mask = np.zeros(len(pts), dtype=bool)
    mask[np.unique(tri[[0, -1]])] = True
    mask |= np.linalg.norm(pts - pts[a], axis=1) < 0.5
    result = decimate_with_mask(mesh, mask, DecimationSettings(engine=ENGINE_QEM, reduction_pct=90.0))
    key = lambda p: p.astype(np.float64).tobytes()
    got = {frozenset(key(np.asarray(result.points)[i]) for i in f) for f in result.regular_faces}
    protected = tri[mask[tri].any(axis=1)]
    expected = {frozenset(key(pts[i]) for i in f) for f in protected}
    assert expected <= got


def test_split_non_manifold_edges_keeps_every_face_and_duplicates_only_the_edge_vertices():
    import remesh_core as rc

    # five triangles on the edge (0, 1): a "book" with five pages
    points = np.array([[0, 0, 0], [1, 0, 0]] + [[0.5, np.cos(a), np.sin(a)] for a in np.linspace(0, 3, 5)], float)
    faces = np.array([[0, 1, k] for k in range(2, 7)])
    mesh = pv.PolyData(points, np.hstack([np.full((5, 1), 3), faces]))
    assert rc._non_manifold_edge_count(mesh) == 1
    out = rc._split_non_manifold_edges(mesh)
    assert out.n_cells == 5 and rc._non_manifold_edge_count(out) == 0
    assert out.n_points == mesh.n_points + 4  # two further pairs of pages, two vertices each


def test_drop_degenerate_faces_removes_only_zero_area_faces():
    pts = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [2, 2, 0], [3, 3, 0], [4, 4, 0.0]])
    mesh = pv.PolyData(pts, np.hstack([[3, 0, 1, 2], [3, 3, 4, 5]]))
    from remesh_core import _drop_degenerate_faces
    out = _drop_degenerate_faces(mesh)
    assert out.n_cells == 1


def test_lowering_with_refinement_keeps_most_of_the_requested_reduction():
    mesh = pv.Sphere(theta_resolution=40, phi_resolution=40).triangulate()
    result = run_decimation_pipeline(
        mesh, DecimationSettings(engine=ENGINE_QEM, reduction_pct=99.0),
        ProtectionSettings(protect_uv_seams=False, auto_error_protection=True,
                           error_threshold_pct=0.5, lower_reduction_if_needed=True),
    )
    assert result.error_max <= 0.005 * mesh.length
    assert result.reduction_lowered_to_pct is not None and result.reduction_lowered_to_pct < 99.0
    assert result.reduction_real_pct > 85.0  # refinement at each step, not a collapse to a few percent


def test_weld_seam_gaps_leaves_a_non_manifold_mesh_alone_and_pymeshlab_keeps_working():
    from remesh_core import _weld_seam_gaps

    # three triangles sharing one edge: close_holes would reject it and corrupt PyMeshLab's state
    points = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1]], dtype=float)
    faces = np.hstack([np.full((3, 1), 3), np.array([[0, 1, 2], [0, 1, 3], [0, 1, 4]])]).astype(np.int64)
    mesh = pv.PolyData(points, faces)
    out = _weld_seam_gaps(mesh)
    assert out.n_cells == 3
    sphere = pv.Sphere(theta_resolution=10, phi_resolution=10).triangulate()
    assert _weld_seam_gaps(sphere).n_cells == sphere.n_cells  # a later PyMeshLab call still works


def test_pymeshlab_still_works_after_masked_pipelines_with_lowering():
    import pymeshlab

    rng = np.random.default_rng(0)
    for seed_scale in (0.04, 0.08):
        mesh = pv.Sphere(theta_resolution=30, phi_resolution=30).triangulate()
        mesh.points = mesh.points * (1 + seed_scale * rng.standard_normal((mesh.n_points, 1)))
        mask = np.zeros(mesh.n_points, dtype=bool)
        mask[mesh.points[:, 2] > 0.4] = True
        result = run_decimation_pipeline(
            mesh, DecimationSettings(engine=ENGINE_QEM, reduction_pct=97.0),
            ProtectionSettings(protect_uv_seams=False, auto_error_protection=True, error_threshold_pct=0.5,
                               lower_reduction_if_needed=True),
            manual_mask=mask,
        )
        assert result.mesh.n_cells > 0
        # a corrupted native state (an exception left behind by a PyMeshLab filter) crashes a later load
        ms = pymeshlab.MeshSet()
        ms.add_mesh(pymeshlab.Mesh(vertex_matrix=np.asarray(mesh.points, dtype=float),
                                   face_matrix=np.asarray(mesh.regular_faces, dtype=np.int32)))
        assert ms.current_mesh().face_number() == mesh.n_cells


def test_atlas_size_rounds_up_only_when_the_need_clearly_exceeds_the_lower_size():
    import materials

    def size_for(side):
        mesh = pv.Plane(i_resolution=1, j_resolution=1).triangulate()
        mesh.active_texture_coordinates = np.asarray(mesh.points)[:, :2] * 0 + np.array([[0, 0], [1, 0], [0, 1], [1, 1]])
        px = int(round(side * np.sqrt(0.8)))
        maps = materials.MaterialMaps(base=np.zeros((px, px, 3), dtype=np.uint8))
        return materials.atlas_size(mesh, maps)

    assert size_for(2300) == 2048  # 12% above 2048
    assert size_for(2700) == 4096  # 32% above
    assert size_for(900) == 2048   # never below the minimum
    assert size_for(9000) == 4096  # never above the cap
