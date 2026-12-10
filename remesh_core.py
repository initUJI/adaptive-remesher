"""Domain logic for the adaptive remesher, independent of Qt.

Brings together cleanup (PyMeshLab), the two decimation engines
(vtkDecimatePro and Quadric Error Metric), automatic UV seam protection,
and error-based geometric validation/refinement. Kept separate from
`app.py` so it can be tested with pytest without needing a QApplication
or mocking Qt, and so the interactive flow (the "Apply decimation"
button) and batch processing share a single pipeline instead of two
nearly identical copies.
"""

from dataclasses import dataclass, replace as dataclass_replace
from typing import Optional

import numpy as np
import pymeshlab
import pyvista as pv
import vtk
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree  # type: ignore[attr-defined]

ENGINE_DECIMATE_PRO = 0
ENGINE_QEM = 1


def _meshlab_mesh(mesh: pv.PolyData) -> "pymeshlab.Mesh":
    """PyMeshLab mesh from a triangle PolyData, always as float64 / int32 arrays (a float32 point
    array reached PyMeshLab as is and corrupted its memory in a later call)."""
    return pymeshlab.Mesh(
        vertex_matrix=np.ascontiguousarray(mesh.points, dtype=np.float64),
        face_matrix=np.ascontiguousarray(mesh.regular_faces, dtype=np.int32),
    )


def mesh_has_texture_coords(mesh: pv.PolyData) -> bool:
    """Whether the mesh has active texture coordinates (UV)."""
    return mesh.active_texture_coordinates is not None


def ensure_active_texture_coords(mesh: pv.PolyData) -> None:
    """If the mesh has no active UV but carries a texture array that
    isn't flagged as such, activate it. Some readers (depending on
    format) leave texture coordinates as just another point array
    without activating them, in which case `active_texture_coordinates`
    returns None even though the mesh does have texture: UV seam
    protection and the UV distortion weight in QEM would silently be
    skipped without this fix."""
    if mesh.active_texture_coordinates is not None:
        return
    keywords = ("uv", "tex", "tcoord")
    for name, array in mesh.point_data.items():
        if array.ndim == 2 and array.shape[1] == 2 and any(k in name.lower() for k in keywords):
            mesh.active_texture_coordinates = array
            return


def save_texture_with_mesh(
    mesh_path: str,
    texture: Optional[pv.Texture],
    normal_map: Optional[np.ndarray] = None,
) -> Optional[str]:
    """After a mesh with UV was saved to `mesh_path`, writes its colour
    texture next to it as `<name>_texture.png` and links it so the model
    opens textured: an OBJ gets a `<name>.mtl` (`map_Kd`) plus the `mtllib`
    and `usemtl` lines; a PLY gets a `comment TextureFile` header line. A
    `normal_map` (top row first) is written as `<name>_normal.png` and, for an
    OBJ, linked with `map_Bump`. STL has no UV and is left alone. Returns the
    image path, or None if there was nothing to write."""
    import os

    stem, ext = os.path.splitext(mesh_path)
    ext = ext.lower()
    if texture is None or ext not in (".obj", ".ply"):
        return None
    from PIL import Image

    image_path = f"{stem}_texture.png"
    Image.fromarray(np.ascontiguousarray(texture.to_array())).save(image_path)
    image_name = os.path.basename(image_path)
    normal_name = None
    if normal_map is not None:
        normal_name = os.path.basename(stem) + "_normal.png"
        Image.fromarray(np.ascontiguousarray(normal_map)).save(os.path.join(os.path.dirname(mesh_path), normal_name))
    with open(mesh_path, "rb") as f:
        data = f.read()
    if ext == ".obj":
        mtl_name = os.path.basename(stem) + ".mtl"
        with open(f"{stem}.mtl", "w", encoding="utf-8") as f:
            f.write(f"newmtl material0\nKd 1 1 1\nmap_Kd {image_name}\n")
            if normal_name is not None:
                f.write(f"map_Bump {normal_name}\n")
        lines = data.split(b"\n")
        first_v = next((i for i, ln in enumerate(lines) if ln.startswith(b"v ")), 0)
        lines.insert(first_v, f"mtllib {mtl_name}".encode())
        first_f = next((i for i, ln in enumerate(lines) if ln.startswith(b"f ")), len(lines))
        lines.insert(first_f, b"usemtl material0")
        data = b"\n".join(lines)
    else:
        marker = b"end_header"
        at = data.find(marker)
        if at < 0:
            return image_path
        data = data[:at] + f"comment TextureFile {image_name}\n".encode() + data[at:]
    with open(mesh_path, "wb") as f:
        f.write(data)
    return image_path


# Share of the vertices on UV seams from which freezing them does more harm than
# good: measured on eight textured meshes, decimating with the seams free gave a
# lower geometric error and more reduction than freezing them, at the same
# reduction, and a colour error that was equal or better except on two
# sculptures whose seams cover about 13% of the vertices.
SEAM_FREEZE_LIMIT = 0.15


@dataclass
class AutoFlow:
    """The options the automatic flow chooses for a model (see `auto_flow_options`)."""

    engine: int
    auto_error_protection: bool
    error_max_iterations: int
    lower_reduction_if_needed: bool
    protect_uv_seams: bool
    cut_seams: bool
    bake_normal_map: bool
    new_atlas: bool


def auto_flow_options(mesh: pv.PolyData, has_normal_map: bool, has_material: bool, xatlas_ok: bool) -> AutoFlow:
    """What the automatic flow does with `mesh`, from what the evaluation found best: the
    QEM engine (it reaches the requested reduction), error validation with the reduction
    lowered when the limit cannot be met, UV seams cut along when they cover few vertices
    (`should_cut_uv_seams`) and never frozen, the normal map baked after decimating when the
    model has one, and a new texture atlas on export when xatlas is installed and the model
    is textured (it has UV and a material). The requested reduction and the error limit are
    not part of it: they are the user's."""
    has_uv = mesh_has_texture_coords(mesh)
    return AutoFlow(
        engine=ENGINE_QEM,
        auto_error_protection=True,
        error_max_iterations=3,
        lower_reduction_if_needed=True,
        protect_uv_seams=False,
        cut_seams=bool(has_uv and should_cut_uv_seams(mesh)),
        bake_normal_map=bool(has_uv and has_normal_map),
        new_atlas=bool(xatlas_ok and has_uv and has_material),
    )


def seam_vertex_fraction(mesh: pv.PolyData) -> float:
    """Share of `mesh`'s vertices that sit on UV seams (0 without UV)."""
    if not mesh_has_texture_coords(mesh) or mesh.n_points == 0:
        return 0.0
    return float(uv_seam_point_mask(mesh).sum()) / mesh.n_points


def should_cut_uv_seams(mesh: pv.PolyData) -> bool:
    """Whether the faces of a result should be cut along the UV seams of `mesh`
    (`transfer_texture_coords(..., cut_seams=True)`) instead of freezing the
    seams: yes while they are a small share of its vertices
    (`SEAM_FREEZE_LIMIT`), where the cut gives the colour error of protected
    seams at a higher reduction; no on a fragmented texture atlas, where it
    only adds triangles."""
    return seam_vertex_fraction(mesh) < SEAM_FREEZE_LIMIT


def seam_protection_limits_reduction(
    requested_pct: float,
    achieved_pct: float,
    seam_points: int,
    total_points: int,
    min_seam_fraction: float = SEAM_FREEZE_LIMIT,
    min_shortfall_pct: float = 15.0,
) -> bool:
    """Whether UV-seam protection is probably what kept the result well
    below the requested reduction: a large share of the vertices was frozen
    (heavily fragmented texture atlases freeze almost half of them) and the
    whole-mesh reduction fell short by more than `min_shortfall_pct` points.
    It is a heuristic for a hint, not a measurement of the cause."""
    if total_points <= 0 or seam_points <= 0:
        return False
    return (
        seam_points / total_points >= min_seam_fraction
        and requested_pct - achieved_pct > min_shortfall_pct
    )


def _texture_from_bytes(data: bytes) -> Optional[pv.Texture]:
    """Decodes an image (PNG/JPEG/...) into a pyvista texture; None if it
    can't be decoded."""
    try:
        from io import BytesIO

        from PIL import Image

        image = Image.open(BytesIO(data)).convert("RGB")
        # pv.Texture expects the top row first, like the image itself.
        return pv.Texture(np.ascontiguousarray(np.asarray(image)))
    except Exception:
        return None


def _gltf_base_color_texture(path: str) -> Optional[pv.Texture]:
    """The base-color texture of the first material that has one, from a
    .gltf (external or embedded image) or .glb (embedded image)."""
    import base64
    import json
    import os
    import struct
    from urllib.parse import unquote

    with open(path, "rb") as f:
        raw = f.read()
    binary = None
    if raw[:4] == b"glTF":
        offset, doc = 12, None
        while offset + 8 <= len(raw):
            length, kind = struct.unpack_from("<II", raw, offset)
            chunk = raw[offset + 8 : offset + 8 + length]
            if kind == 0x4E4F534A:  # JSON
                doc = json.loads(chunk.decode("utf-8"))
            elif kind == 0x004E4942:  # BIN
                binary = chunk
            offset += 8 + length
        if doc is None:
            return None
    else:
        doc = json.loads(raw.decode("utf-8"))

    source = None
    for material in doc.get("materials", []):
        texture = material.get("pbrMetallicRoughness", {}).get("baseColorTexture")
        if texture is not None:
            source = doc["textures"][texture["index"]].get("source")
            break
    if source is None:
        return None
    image = doc["images"][source]
    if "bufferView" in image and binary is not None:
        view = doc["bufferViews"][image["bufferView"]]
        start = view.get("byteOffset", 0)
        return _texture_from_bytes(binary[start : start + view["byteLength"]])
    uri = image.get("uri", "")
    if uri.startswith("data:"):
        return _texture_from_bytes(base64.b64decode(uri.split(",", 1)[1]))
    image_path = os.path.join(os.path.dirname(path), unquote(uri))
    if not os.path.isfile(image_path):
        return None
    with open(image_path, "rb") as f:
        return _texture_from_bytes(f.read())


def _obj_diffuse_texture(path: str) -> Optional[pv.Texture]:
    """The `map_Kd` image of the first material library an .obj references."""
    import os

    folder = os.path.dirname(path)
    with open(path, encoding="utf-8", errors="ignore") as f:
        libraries = [line.split(None, 1)[1].strip() for line in f if line.startswith("mtllib ")]
    for library in libraries:
        mtl = os.path.join(folder, library)
        if not os.path.isfile(mtl):
            continue
        with open(mtl, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.strip().lower().startswith("map_kd"):
                    image_path = os.path.join(folder, line.strip().split(None, 1)[1].strip())
                    if os.path.isfile(image_path):
                        with open(image_path, "rb") as img:
                            return _texture_from_bytes(img.read())
    return None


def load_base_color_texture(path: str) -> Optional[pv.Texture]:
    """The colour texture a mesh file refers to, if it has one the viewer can
    show: the base-colour image of a .gltf/.glb, or the `map_Kd` image of an
    .obj's material. None for other formats, a missing image, or any error
    (the mesh itself still loads and is shown untextured)."""
    ext = path.lower().rsplit(".", 1)[-1]
    try:
        if ext in ("gltf", "glb"):
            return _gltf_base_color_texture(path)
        if ext == "obj":
            return _obj_diffuse_texture(path)
    except Exception:
        return None
    return None


def _closest_point_barycentric(p: np.ndarray, a: np.ndarray, b: np.ndarray, c: np.ndarray):
    """Barycentric weights (n, 3) of the point of triangle (a, b, c) closest
    to each p, and the squared distance to it (Ericson, Real-Time Collision
    Detection 5.1.5, vectorized over n triangles)."""
    ab, ac, ap = b - a, c - a, p - a
    d1, d2 = np.einsum("ij,ij->i", ab, ap), np.einsum("ij,ij->i", ac, ap)
    bp = p - b
    d3, d4 = np.einsum("ij,ij->i", ab, bp), np.einsum("ij,ij->i", ac, bp)
    cp = p - c
    d5, d6 = np.einsum("ij,ij->i", ab, cp), np.einsum("ij,ij->i", ac, cp)
    vc, vb, va = d1 * d4 - d3 * d2, d5 * d2 - d1 * d6, d3 * d6 - d5 * d4
    with np.errstate(divide="ignore", invalid="ignore"):
        w = np.zeros((len(p), 3))
        inside = (va >= 0) & (vb >= 0) & (vc >= 0)
        den = va + vb + vc
        w[:, 1] = np.where(inside, vb / den, 0.0)
        w[:, 2] = np.where(inside, vc / den, 0.0)
        w[:, 0] = np.where(inside, 1.0 - w[:, 1] - w[:, 2], 0.0)
        # Outside the face: the closest point is on an edge or a vertex.
        # Project onto each edge (clamped) and keep the nearest one.
        best = np.full(len(p), np.inf)
        for i, j, e_start, e_dir in ((0, 1, a, ab), (0, 2, a, ac), (1, 2, b, c - b)):
            t = np.clip(np.einsum("ij,ij->i", p - e_start, e_dir) / np.einsum("ij,ij->i", e_dir, e_dir), 0.0, 1.0)
            t = np.nan_to_num(t)
            q = e_start + t[:, None] * e_dir
            d = np.einsum("ij,ij->i", p - q, p - q)
            take = ~inside & (d < best)
            best = np.where(take, d, best)
            w_edge = np.zeros((len(p), 3))
            w_edge[:, i] = 1.0 - t
            w_edge[:, j] = t
            w[take] = w_edge[take]
    pt = w[:, 0:1] * a + w[:, 1:2] * b + w[:, 2:3] * c
    return w, np.einsum("ij,ij->i", p - pt, p - pt)


def _source_charts(source: pv.PolyData):
    """UV charts of `source` (triangles connected through vertices that share
    position and UV) as (a, b, c corner arrays, centroid tree, chart per face)."""
    s_pts = np.asarray(source.points, dtype=float)
    s_tri = np.asarray(source.regular_faces)
    s_uv = np.asarray(source.active_texture_coordinates, dtype=float)
    scale = float(source.length) or 1.0
    keys = np.column_stack([np.round(s_pts / (1e-6 * scale)), np.round(s_uv / 1e-6)])
    _, weld = np.unique(keys, axis=0, return_inverse=True)
    weld = weld.reshape(-1)
    n = int(weld.max()) + 1
    edges = np.concatenate([weld[s_tri[:, [0, 1]]], weld[s_tri[:, [1, 2]]]])
    graph = coo_matrix((np.ones(len(edges)), (edges[:, 0], edges[:, 1])), shape=(n, n))
    _, chart_of_vertex = connected_components(graph, directed=False)
    chart = chart_of_vertex[weld[s_tri[:, 0]]]
    a, b, c = s_pts[s_tri[:, 0]], s_pts[s_tri[:, 1]], s_pts[s_tri[:, 2]]
    return a, b, c, cKDTree((a + b + c) / 3.0), chart


def split_faces_at_seams(source: pv.PolyData, target: pv.PolyData, k: int = 8, min_t: float = 0.08) -> pv.PolyData:
    """Cuts the faces of `target` along the UV seams of `source`. Every vertex
    takes the chart of its nearest source triangle; each edge whose ends are in
    different charts gets a vertex where the chart changes (found by bisection),
    unless that point is within `min_t` of an end, and the faces that own cut
    edges are re-triangulated conformingly. A face then lies in one chart, so
    the transfer of the texture coordinates does not stretch it across the seam.
    Only faces that cross a seam gain triangles."""
    if not mesh_has_texture_coords(source) or target.n_cells == 0:
        return target
    a, b, c, tree, chart = _source_charts(source)
    pts = np.asarray(target.points, dtype=float)
    tri = np.asarray(target.regular_faces)

    def chart_at(p: np.ndarray) -> np.ndarray:
        _, cand = tree.query(p, k=min(k, len(chart)))
        cand = np.asarray(cand).reshape(len(p), -1)
        best, best_d = cand[:, 0].copy(), np.full(len(p), np.inf)
        for j in range(cand.shape[1]):
            f = cand[:, j]
            _, d = _closest_point_barycentric(p, a[f], b[f], c[f])
            better = d < best_d
            best[better], best_d[better] = f[better], d[better]
        return chart[best]

    label = chart_at(pts)
    edge_all = np.sort(np.concatenate([tri[:, [0, 1]], tri[:, [1, 2]], tri[:, [2, 0]]]), axis=1)
    edges, inverse = np.unique(edge_all, axis=0, return_inverse=True)
    inverse = inverse.reshape(-1)
    differ = label[edges[:, 0]] != label[edges[:, 1]]
    if not differ.any():
        return target
    e_idx = np.flatnonzero(differ)
    p0, p1 = pts[edges[e_idx, 0]], pts[edges[e_idx, 1]]
    l0 = label[edges[e_idx, 0]]
    lo, hi = np.zeros(len(e_idx)), np.ones(len(e_idx))
    for _ in range(10):
        mid = 0.5 * (lo + hi)
        same = chart_at(p0 + mid[:, None] * (p1 - p0)) == l0
        lo = np.where(same, mid, lo)
        hi = np.where(same, hi, mid)
    tcut = 0.5 * (lo + hi)
    keep = (tcut > min_t) & (tcut < 1 - min_t)
    cut_edge = e_idx[keep]
    if cut_edge.size == 0:
        return target
    new_pts = p0[keep] + tcut[keep, None] * (p1[keep] - p0[keep])
    mid_of_edge = np.full(len(edges), -1, dtype=np.int64)
    mid_of_edge[cut_edge] = len(pts) + np.arange(cut_edge.size)
    n_faces = len(tri)
    # inverse lists the edges as [(01) of all faces, (12) of all faces, (20) of all faces]
    face_edge = inverse.reshape(3, n_faces).T
    m = mid_of_edge[face_edge]
    n_cuts = (m >= 0).sum(axis=1)
    out_faces = [tri[n_cuts == 0]]
    for count in (1, 2, 3):
        sel = np.flatnonzero(n_cuts == count)
        if sel.size == 0:
            continue
        v, mm = tri[sel], m[sel]
        idx = np.arange(len(sel))
        if count == 1:
            rot = np.argmax(mm >= 0, axis=1)  # the cut edge (rot) joins corners rot and rot+1
            va, vb, vc = v[idx, rot], v[idx, (rot + 1) % 3], v[idx, (rot + 2) % 3]
            mid = mm[idx, rot]
            out_faces += [np.column_stack([va, mid, vc]), np.column_stack([mid, vb, vc])]
        elif count == 2:
            rot = np.argmax(mm < 0, axis=1)  # the uncut edge joins corners rot and rot+1
            va, vc, vb = v[idx, rot], v[idx, (rot + 1) % 3], v[idx, (rot + 2) % 3]
            m_ab = mm[idx, (rot + 2) % 3]  # edge between corners rot+2 (b) and rot (a)
            m_bc = mm[idx, (rot + 1) % 3]  # edge between corners rot+1 (c) and rot+2 (b)
            out_faces += [
                np.column_stack([m_ab, vb, m_bc]),
                np.column_stack([va, m_ab, m_bc]),
                np.column_stack([va, m_bc, vc]),
            ]
        else:
            va, vb, vc = v[:, 0], v[:, 1], v[:, 2]
            m01, m12, m20 = mm[:, 0], mm[:, 1], mm[:, 2]
            out_faces += [
                np.column_stack([va, m01, m20]), np.column_stack([vb, m12, m01]),
                np.column_stack([vc, m20, m12]), np.column_stack([m01, m12, m20]),
            ]
    faces = np.vstack(out_faces)
    return pv.PolyData(
        np.vstack([pts, new_pts]),
        np.hstack([np.full((len(faces), 1), 3), faces]).astype(np.int64),
    )


def transfer_texture_coords(source: pv.PolyData, target: pv.PolyData, k: int = 8, cut_seams: bool = False) -> pv.PolyData:
    """Returns a copy of `target` carrying the texture coordinates of
    `source`, so a result that lost its UV (cleaning, welding and repair
    rebuild the mesh from geometry alone) can be textured again.

    Each target face takes its UV from the source triangle nearest to its
    centroid (among the `k` nearest by centroid), interpolating at its
    three corners. Source triangles are grouped into UV charts (connected
    through vertices that share both position and UV); a target vertex is
    duplicated once per chart that touches it, which recreates the texture
    seams, and keeps a single copy elsewhere. A face that straddles a seam
    gets the UV of one chart only, so it can look stretched, which is why
    seam vertices are protected during decimation. Returns `target`
    unchanged if `source` has no UV."""
    if not mesh_has_texture_coords(source) or target.n_cells == 0:
        return target
    if cut_seams:
        target = split_faces_at_seams(source, target, k)
    s_pts = np.asarray(source.points, dtype=float)
    s_tri = np.asarray(source.regular_faces)
    s_uv = np.asarray(source.active_texture_coordinates, dtype=float)
    t_pts = np.asarray(target.points, dtype=float)
    t_tri = np.asarray(target.regular_faces)

    # UV charts of the source: weld points that coincide in position AND uv.
    scale = float(source.length) or 1.0
    keys = np.column_stack([np.round(s_pts / (1e-6 * scale)), np.round(s_uv / 1e-6)])
    _, weld = np.unique(keys, axis=0, return_inverse=True)
    weld = weld.reshape(-1)
    n = int(weld.max()) + 1
    edges = np.concatenate([weld[s_tri[:, [0, 1]]], weld[s_tri[:, [1, 2]]]])
    graph = coo_matrix((np.ones(len(edges)), (edges[:, 0], edges[:, 1])), shape=(n, n))
    _, chart_of_vertex = connected_components(graph, directed=False)
    chart = chart_of_vertex[weld[s_tri[:, 0]]]

    a, b, c = s_pts[s_tri[:, 0]], s_pts[s_tri[:, 1]], s_pts[s_tri[:, 2]]
    tree = cKDTree((a + b + c) / 3.0)
    centroids = t_pts[t_tri].mean(axis=1)
    _, cand = tree.query(centroids, k=min(k, len(s_tri)))
    cand = np.asarray(cand).reshape(len(centroids), -1)
    best = cand[:, 0].copy()
    best_d = np.full(len(centroids), np.inf)
    for j in range(cand.shape[1]):
        tri = cand[:, j]
        _, d = _closest_point_barycentric(centroids, a[tri], b[tri], c[tri])
        better = d < best_d
        best[better], best_d[better] = tri[better], d[better]

    # The chart of each face comes from its centroid; each corner then looks
    # for its own nearest source triangle within that chart (a large decimated
    # face can span many source triangles, so one triangle per face would
    # clamp its far corners).
    face_chart = chart[best]
    corner_uv = np.empty((len(t_tri), 3, 2))
    for i in range(3):
        p = t_pts[t_tri[:, i]]
        _, near = tree.query(p, k=min(2 * k, len(s_tri)))
        near = np.asarray(near).reshape(len(p), -1)
        pick = near[:, 0].copy()
        pick_d = np.full(len(p), np.inf)
        for j in range(near.shape[1]):
            tri = near[:, j]
            _, d = _closest_point_barycentric(p, a[tri], b[tri], c[tri])
            d = np.where(chart[tri] == face_chart, d, np.inf)
            better = d < pick_d
            pick[better], pick_d[better] = tri[better], d[better]
        none = ~np.isfinite(pick_d)  # no triangle of the chart nearby: use the face's own
        pick[none] = best[none]
        w, _ = _closest_point_barycentric(p, a[pick], b[pick], c[pick])
        corner_uv[:, i] = (
            w[:, 0:1] * s_uv[s_tri[pick, 0]]
            + w[:, 1:2] * s_uv[s_tri[pick, 1]]
            + w[:, 2:3] * s_uv[s_tri[pick, 2]]
        )

    # One output vertex per (target vertex, chart); UV averaged over its corners.
    pair = np.column_stack([t_tri.reshape(-1), np.repeat(face_chart, 3)])
    uniq, inverse = np.unique(pair, axis=0, return_inverse=True)
    inverse = inverse.reshape(-1)
    uv_sum = np.zeros((len(uniq), 2))
    np.add.at(uv_sum, inverse, corner_uv.reshape(-1, 2))
    uv_out = uv_sum / np.bincount(inverse, minlength=len(uniq))[:, None]
    faces = inverse.reshape(-1, 3)
    out = pv.PolyData(
        t_pts[uniq[:, 0]],
        np.hstack([np.full((len(faces), 1), 3), faces]).astype(np.int64),
    )
    out.active_texture_coordinates = uv_out
    return out


def clean_mesh(
    mesh: pv.PolyData,
    min_component_pct: float,
    close_holes: bool = False,
    max_hole_size: int = 30,
    fix_orientation: bool = False,
) -> pv.PolyData:
    """Repairs defects typical of AI-generated meshes: duplicated or
    unreferenced vertices, non-manifold edges and vertices, and floating
    fragments smaller than min_component_pct% of the bounding-box
    diagonal. If `close_holes`, it also fills holes of up to
    `max_hole_size` edges (useful after removing fragments, but can
    close intentional gaps such as eyes/mouth if the threshold is too
    high). If `fix_orientation`, it reorients faces coherently with each
    other: fixes inverted shading or apparent "holes" that show up when
    an AI generator leaves mixed face normals (some pointing inward,
    some outward) within the same surface."""
    ms = pymeshlab.MeshSet()
    ms.add_mesh(_meshlab_mesh(mesh))
    ms.meshing_remove_duplicate_vertices()
    ms.meshing_remove_unreferenced_vertices()
    ms.meshing_repair_non_manifold_edges()
    ms.meshing_repair_non_manifold_vertices()
    if fix_orientation:
        ms.meshing_re_orient_faces_coherently()
    if min_component_pct > 0:
        ms.meshing_remove_connected_component_by_diameter(
            mincomponentdiag=pymeshlab.PercentageValue(min_component_pct)
        )
    if close_holes:
        ms.meshing_close_holes(maxholesize=max_hole_size)
    cleaned = ms.current_mesh()
    verts = np.array(cleaned.vertex_matrix())
    faces = cleaned.face_matrix()
    poly_faces = np.hstack([np.full((faces.shape[0], 1), 3), faces]).astype(np.int64)
    result = pv.PolyData(verts, poly_faces)
    # PyMeshLab was fed bare geometry, so the cleaned mesh has lost its UV.
    return transfer_texture_coords(mesh, result)


def uv_seam_point_mask(mesh: pv.PolyData) -> np.ndarray:
    """Detects vertices duplicated at the same 3D position but with
    different UV: the usual way OBJ/GLTF represent a texture seam.
    Protecting them keeps decimation from collapsing them and breaking
    the texture at the seam. Returns a boolean per-point mask.
    Vectorized with numpy over all pairs at once (instead of a Python
    loop with an np.allclose per pair): on AI meshes with many seams
    (thousands of duplicated vertices) the loop was by far the
    bottleneck of the whole automatic protection detection."""
    mask = np.zeros(mesh.n_points, dtype=bool)
    tcoords = mesh.active_texture_coordinates
    if tcoords is None:
        return mask
    tol = 1e-5 * mesh.length
    tree = cKDTree(mesh.points)
    pairs = tree.query_pairs(r=tol, output_type="ndarray")
    if pairs.size == 0:
        return mask
    i, j = pairs[:, 0], pairs[:, 1]
    a, b = tcoords[i], tcoords[j]
    # Same tolerance as np.allclose(a, b, atol=1e-4) (rtol=1e-05 by
    # default), but evaluated all at once over every pair.
    close = np.all(np.abs(a - b) <= (1e-4 + 1e-5 * np.abs(b)), axis=1)
    differing = ~close
    mask[i[differing]] = True
    mask[j[differing]] = True
    return mask


def _weld_if_fully_disconnected(mesh: pv.PolyData) -> pv.PolyData:
    """vtkDecimatePro collapses edges via triangle adjacency; a mesh
    where no two triangles share a vertex (every face exported with its
    own private 3 vertices - seen on 4 of 18 models in the evaluation
    dataset, all OBJ/GLTF exports) has no shared edges anywhere, so it
    silently achieves exactly 0% reduction (confirmed empirically:
    `vtkQuadricDecimation` isn't affected, since it clusters by spatial
    proximity instead of walking triangle adjacency). Detected cheaply
    (every edge is a boundary edge - `boundary.n_cells == 3 * n_cells`
    for a pure triangle mesh - happens only in this fully-disconnected
    case) and, only then, welds coincident points before decimating so
    DecimatePro has edges to collapse at all. Left as a no-op on any
    mesh that already has at least one shared edge, so this doesn't
    touch the vast majority of meshes, and doesn't fire on legitimate
    per-vertex duplication such as a real UV seam or hard-edge normal
    break (those still leave most OTHER edges shared)."""
    if mesh.n_cells == 0:
        return mesh
    boundary = mesh.extract_feature_edges(
        boundary_edges=True, non_manifold_edges=False, feature_edges=False, manifold_edges=False
    )
    if boundary.n_cells < 3 * mesh.n_cells:
        return mesh
    return mesh.clean(lines_to_points=False, polys_to_lines=False, strips_to_polys=False)


def decimate_pro(
    mesh: pv.PolyData,
    reduction: float,
    feature_angle: float,
    preserve_topology: bool,
    boundary_vertex_deletion: bool,
    splitting: bool,
) -> pv.PolyData:
    """Applies vtkDecimatePro to `mesh`: collapses vertices in flat areas
    according to `feature_angle` and leaves hard edges/corners above that
    angle untouched. Returns the mesh unchanged if it has no cells."""
    if mesh.n_cells == 0:
        return mesh

    mesh = _weld_if_fully_disconnected(mesh)
    decimate = vtk.vtkDecimatePro()
    decimate.SetInputData(mesh)
    decimate.SetTargetReduction(reduction)
    decimate.SetFeatureAngle(feature_angle)
    decimate.SetPreserveTopology(preserve_topology)
    decimate.SetBoundaryVertexDeletion(boundary_vertex_deletion)
    decimate.SetSplitting(splitting)
    decimate.Update()
    return pv.wrap(decimate.GetOutput())


# Penalty that keeps a locked boundary in place during QEM. 1e10 left one long bridge triangle across
# a hole of CommercialRefrigerator (2% of the diagonal at any reduction from 10% to 90%, since the
# quadric is ill-conditioned); 1e8 does not, and still locks the boundary.
BOUNDARY_LOCK_WEIGHT = 1e8


def decimate_qem(
    mesh: pv.PolyData,
    reduction: float,
    volume_preservation: bool,
    use_uv_weight: bool,
    tcoords_weight: float,
    boundary_locked: bool,
    use_normals_weight: bool = False,
    normals_weight: float = 1.0,
) -> pv.PolyData:
    """Applies vtkQuadricDecimation (Garland-Heckbert): the cost of each
    collapse is a quadric error that already weighs local curvature
    continuously (flat areas -> low error -> collapsed first; curved
    areas -> high error -> preserved), instead of vtkDecimatePro's fixed
    binary angle. If `use_uv_weight` and the mesh has texture, it adds UV
    coordinate distortion to the cost, to discourage collapses that
    stretch the texture even outside the seams already protected
    separately. If `use_normals_weight`, it additionally adds vertex
    normal variation to the cost: without this, QEM can flatten smoothly
    curved areas into visible facets because it only measures positional
    error; penalizing normal change keeps shading closer to the original
    on heavily decimated organic meshes (computes vertex normals if the
    mesh doesn't already carry them). `boundary_locked` heavily penalizes
    moving edges (real ones, or the join with a protected zone): unlike
    vtkDecimatePro (which can fully lock them with
    SetBoundaryVertexDeletion), vtkQuadricDecimation can only penalize
    the cost, never forbid the collapse, so if the weight is
    insufficient the edge can still lose vertices, leaving non-manifold
    edges where it meets the protected zone (the subsequent merge no
    longer finds an identical vertex to weld to). Verified empirically by
    sweeping aggressiveness/resolution/mask: with the previous weight
    (1000) the seam already opened up starting at ~70% reduction; with
    1e10 it stays perfectly welded up to ~90%, and only degrades beyond
    that (not to zero, but far less than before). A higher weight
    doesn't help: in the limit (~99%) VTK prioritizes meeting the
    reduction target over respecting the edge weight, something
    vtkQuadricDecimation doesn't let you avoid entirely (unlike
    vtkDecimatePro, it doesn't expose an absolute topological lock)."""
    if mesh.n_cells == 0:
        return mesh

    use_uv = use_uv_weight and mesh_has_texture_coords(mesh)
    working = mesh
    if use_normals_weight and "Normals" not in working.point_data:
        working = working.compute_normals(
            cell_normals=False,
            point_normals=True,
            split_vertices=False,
            consistent_normals=False,
            auto_orient_normals=False,
        )

    decimate = vtk.vtkQuadricDecimation()
    decimate.SetInputData(working)
    decimate.SetTargetReduction(reduction)
    decimate.SetVolumePreservation(volume_preservation)
    if use_uv or use_normals_weight:
        decimate.SetAttributeErrorMetric(True)
        if use_uv:
            decimate.SetTCoordsAttribute(True)
            decimate.SetTCoordsWeight(tcoords_weight)
        if use_normals_weight:
            decimate.SetNormalsAttribute(True)
            decimate.SetNormalsWeight(normals_weight)
    decimate.SetBoundaryWeightFactor(BOUNDARY_LOCK_WEIGHT if boundary_locked else 1.0)
    # With the attribute error metric, VTK prints "Unable to factor linear
    # system" once per collapse whose attribute quadric is singular (flat or
    # duplicated-UV regions) and falls back to an endpoint placement, so the
    # result is valid and measurably better than without the UV term; the
    # warnings only flood the console. Mute them just for this call.
    mute = use_uv or use_normals_weight
    previous = vtk.vtkObject.GetGlobalWarningDisplay()
    if mute:
        vtk.vtkObject.GlobalWarningDisplayOff()
    try:
        decimate.Update()
    finally:
        vtk.vtkObject.SetGlobalWarningDisplay(previous)
    output = pv.wrap(decimate.GetOutput())
    if working is not mesh and "Normals" in output.point_data:
        # The normals were only computed to guide the collapse cost,
        # they weren't original data of `mesh`: if left in the result, a
        # neighboring piece that didn't go through here (e.g. the
        # protected zone, not decimated) wouldn't have them, and the
        # subsequent merge would carry an array that's half full of
        # gaps.
        del output.point_data["Normals"]
    return output


@dataclass
class CleanSettings:
    """Pre-processing cleanup parameters (PyMeshLab). See `clean_mesh`."""

    min_component_pct: float = 2.0
    close_holes: bool = False
    max_hole_size: int = 30
    fix_orientation: bool = False


@dataclass
class DecimationSettings:
    """Decimation parameters, common to both engines plus each engine's
    own (the ones that don't apply to the chosen engine are ignored)."""

    engine: int = ENGINE_DECIMATE_PRO
    reduction_pct: float = 50.0
    feature_angle: float = 15.0
    preserve_topology: bool = True
    boundary_vertex_deletion: bool = False
    splitting: bool = True
    volume_preservation: bool = True
    use_uv_weight: bool = True
    tcoords_weight: float = 1.0
    use_normals_weight: bool = False
    normals_weight: float = 1.0

    @property
    def reduction(self) -> float:
        return self.reduction_pct / 100.0


@dataclass
class ProtectionSettings:
    """Automatic protection parameters: UV seams and error-based
    geometric validation."""

    protect_uv_seams: bool = True
    auto_error_protection: bool = True
    error_threshold_pct: float = 1.0
    error_max_iterations: int = 3
    # If protecting violating zones cannot bring the error under the
    # threshold, decimate less (in steps of `reduction_step_pct`) until it is.
    lower_reduction_if_needed: bool = True
    reduction_step_pct: float = 2.5


@dataclass
class ErrorStats:
    """Bidirectional geometric error summary (see
    `measure_bidirectional_error`): the plain fields pool both directions
    together (result<->source concatenated), matching the single number
    this app always showed before; `_fwd` (result->source) and `_rev`
    (source->result) break it down per direction, because each one
    signals a different failure mode that the pooled number alone can't
    tell apart — a high `_fwd` error means the decimation deviated from
    the original surface (e.g. a collapsed edge bulging out), while a
    high `_rev` error means a whole feature of the original disappeared
    in the result (nothing left nearby to measure against). The true
    one-sided Hausdorff-style maximum is `max(max_fwd, max_rev)`."""

    max: float
    mean: float
    p95: float
    max_fwd: float
    mean_fwd: float
    p95_fwd: float
    max_rev: float
    mean_rev: float
    p95_rev: float


@dataclass
class PipelineResult:
    """Result of `run_decimation_pipeline`, with the decimated mesh and
    the statistics needed both to update the UI and for the exportable
    .json report."""

    mesh: pv.PolyData
    mask: np.ndarray
    original_tris: int
    result_tris: int
    reduction_real_pct: float
    # Triangle count of the unprotected zone alone, before/after
    # decimation, and the reduction that represents: `reduction_real_pct`
    # above is a whole-mesh ratio, but the target reduction the user sets
    # only ever applies to this zone (the protected part is never fed to
    # the decimator, see decimate_with_mask) — with a large protected
    # region, the whole-mesh ratio can look much lower than the target
    # even though the unprotected zone hit it exactly.
    unprotected_zone_tris_before: int
    unprotected_zone_tris_after: int
    unprotected_zone_reduction_pct: float
    manual_protected_points: int
    uv_seam_protected_points: int
    # Always populated by run_decimation_pipeline (with or without
    # iterative refinement, the error is measured at least once), never
    # None.
    error_max: float
    error_mean: float
    error_p95: float
    error_max_fwd: float
    error_mean_fwd: float
    error_p95_fwd: float
    error_max_rev: float
    error_mean_rev: float
    error_p95_rev: float
    error_refine_iterations: int
    error_refine_added_points: int
    # Requested reduction actually used when `lower_reduction_if_needed` had to lower it.
    reduction_lowered_to_pct: Optional[float] = None


def _gltf_material_count(path: str) -> int:
    """Number of materials a .gltf/.glb declares (0 when it cannot be read)."""
    try:
        from materials import _read_gltf

        doc, _ = _read_gltf(path)
        return len((doc or {}).get("materials", []))
    except Exception:
        return 0


def _gltf_has_skins(path: str) -> bool:
    """Whether a .gltf/.glb declares skins: VTK's reader can hang on those (RecursiveSkeletons, 84 skins,
    never returned), and the own reader does not need the skeleton for the surface."""
    try:
        from materials import _read_gltf

        doc, _ = _read_gltf(path)
        return bool((doc or {}).get("skins"))
    except Exception:
        return False


def _read_surface(path: str) -> pv.PolyData:
    """The triangle surface of a file. For a .gltf/.glb the own reader (`gltf_mesh`) takes over when
    VTK's cannot read the file (it refuses files that require an extension it does not implement,
    although those only change the shading) or when VTK's merged mesh has lost the texture
    coordinates that the file declares (meshes with different attributes)."""
    is_gltf = path.lower().endswith((".gltf", ".glb"))
    if is_gltf and (_gltf_material_count(path) > 1 or _gltf_has_skins(path)):
        # Only the own reader keeps which material each face has (cell data `material_id`), and VTK's can hang on skins.
        from gltf_mesh import read_gltf_mesh

        try:
            return read_gltf_mesh(path)
        except Exception:
            pass
    try:
        mesh = pv.read(path).extract_surface(algorithm="dataset_surface").triangulate()
        ensure_active_texture_coords(mesh)
        if is_gltf and not mesh_has_texture_coords(mesh):
            from gltf_mesh import read_gltf_mesh

            try:
                own = read_gltf_mesh(path)
            except Exception:
                return mesh
            if mesh_has_texture_coords(own):
                return own
        return mesh
    except Exception:
        if not is_gltf:
            raise
        from gltf_mesh import read_gltf_mesh

        try:
            return read_gltf_mesh(path)
        except Exception as exc:
            raise ValueError(f"The file could not be read as a glTF mesh: {exc}") from exc


def load_and_prepare_mesh(path: str, clean: Optional[CleanSettings]) -> pv.PolyData:
    """Loads a surface mesh from `path`, activates its UV if present but
    unflagged, and optionally cleans it with `clean`. Raises ValueError
    if the file doesn't contain a valid surface mesh or if cleanup
    leaves it empty."""
    mesh = _read_surface(path)
    if mesh.n_points == 0 or mesh.n_cells == 0:
        raise ValueError("The file does not contain a valid surface mesh.")
    ensure_active_texture_coords(mesh)
    if clean is not None:
        before = mesh
        mesh = clean_mesh(
            mesh,
            clean.min_component_pct,
            clean.close_holes,
            clean.max_hole_size,
            clean.fix_orientation,
        )
        if "material_id" in before.cell_data and mesh.n_cells:
            # Cleaning rebuilds the faces: give each the material of the nearest face of the original.
            centres = lambda m: np.asarray(m.points)[np.asarray(m.regular_faces)].mean(axis=1)
            _, near = cKDTree(centres(before)).query(centres(mesh))
            mesh.cell_data["material_id"] = np.asarray(before.cell_data["material_id"])[near]
        if mesh.n_points == 0 or mesh.n_cells == 0:
            raise ValueError(
                "Cleanup left the mesh empty (fragment threshold too "
                "high for this model)."
            )
    return mesh


def decimate(mesh: pv.PolyData, settings: DecimationSettings, lock_boundary: bool) -> pv.PolyData:
    """Decimates `mesh` with the engine chosen in `settings`.
    `lock_boundary=True` forces the edges of `mesh` to remain untouched
    (used for the internal seam created when splitting off a protected
    zone); if False, `settings.boundary_vertex_deletion` is respected for
    the mesh's real boundary edges."""
    resolved_lock = lock_boundary or not settings.boundary_vertex_deletion
    if settings.engine == ENGINE_DECIMATE_PRO:
        return decimate_pro(
            mesh,
            settings.reduction,
            feature_angle=settings.feature_angle,
            preserve_topology=settings.preserve_topology,
            boundary_vertex_deletion=not resolved_lock,
            splitting=settings.splitting,
        )
    return decimate_qem(
        mesh,
        settings.reduction,
        volume_preservation=settings.volume_preservation,
        use_uv_weight=settings.use_uv_weight,
        tcoords_weight=settings.tcoords_weight,
        boundary_locked=resolved_lock,
        use_normals_weight=settings.use_normals_weight,
        normals_weight=settings.normals_weight,
    )


def _weld_coincident(source: pv.PolyData, mask: np.ndarray, keep_uv: bool = True):
    """Merges points that sit at the same position, and returns the welded
    mesh with `mask` carried over (a merged point is protected if any of its
    copies was). Exports often store every face, or every texture seam, with
    private copies of its vertices; a decimator then sees each copy as part of
    an open boundary and collapses across what is really one surface, which
    on the evaluation meshes left errors of 5% to 600% of the bounding-box
    diagonal at a 90% reduction (0.6% to 3.6% once welded). Only exact
    coincidences are merged; attributes (UV) are not kept, the caller restores
    them afterwards. Returns the inputs untouched if nothing coincides."""
    pts = np.asarray(source.points, dtype=float)
    scale = float(source.length) or 1.0
    keys = np.round(pts / (1e-9 * scale)).astype(np.int64)
    _, first, inverse = np.unique(keys, axis=0, return_index=True, return_inverse=True)
    inverse = inverse.reshape(-1)
    if len(first) == len(pts):
        return source, mask
    tri = inverse[np.asarray(source.regular_faces)]
    keep = (tri[:, 0] != tri[:, 1]) & (tri[:, 1] != tri[:, 2]) & (tri[:, 0] != tri[:, 2])
    tri = tri[keep]
    welded = pv.PolyData(pts[first], np.hstack([np.full((len(tri), 1), 3), tri]).astype(np.int64))
    if keep_uv and mesh_has_texture_coords(source):
        # A merged point keeps the UV of its first copy: exact for ordinary
        # vertices, arbitrary at a seam (whose copies differ).
        welded.active_texture_coordinates = np.asarray(source.active_texture_coordinates)[first]
    welded_mask = np.zeros(len(first), dtype=bool)
    welded_mask[inverse[np.asarray(mask, dtype=bool)]] = True
    return welded, welded_mask


def decimate_with_mask(
    source: pv.PolyData,
    mask: np.ndarray,
    settings: DecimationSettings,
    zone_stats: Optional[dict] = None,
    src_boundary=None,
) -> pv.PolyData:
    """Decimates `source` leaving the points marked in `mask` untouched
    (protected): splits them off, decimates only the rest, and
    recomposes the result, with two passes closing residual gaps in the
    seam (`_weld_seam_gaps`, and `_stitch_residual_boundary_gaps` as a
    last resort on whatever is still left) before returning it, plus a
    non-manifold-edge repair (`_repair_non_manifold_edges_if_any`) that
    runs regardless of masking - see there for why. If `mask` is empty,
    decimates the whole mesh (there's no seam to repair, but the
    non-manifold check still runs). If `zone_stats` is passed, it's
    filled in-place with `unprotected_tris_before`/`unprotected_tris_after`:
    the actual reduction target (`settings.reduction_pct`) only ever
    applies to this zone, never to `source` as a whole, so a caller that
    wants to report the reduction actually achieved there (as opposed to
    the diluted whole-mesh ratio) needs these counts from before the
    merge/weld/stitch/repair steps, which can themselves add or remove a
    handful of faces at the seam. The weld and stitch steps only close
    gaps at the protected/decimated interface: openings that already
    exist in `source` are left open (see `_source_open_boundary`).
    `src_boundary` can be passed already built to reuse it across calls
    that share the same `source`. Points at the same position are welded
    first (see `_weld_coincident`); the result is built from geometry alone
    and carries no UV. With a mask the welded points keep their UV for the
    quadric cost: on the fragmented unprotected zone that term is what keeps
    QEM from flinging vertices (errors of 60% to 330% of the diagonal on
    several meshes without it), while on a whole mesh it only gets in the way
    (0.6% to 3.6% without it against 2.5% to 16% with it)."""
    source, mask = _weld_coincident(source, mask, keep_uv=bool(np.asarray(mask).any()))
    if not mask.any():
        decimated = decimate(source, settings, lock_boundary=False)
        if zone_stats is not None:
            zone_stats["unprotected_tris_before"] = source.n_cells
            zone_stats["unprotected_tris_after"] = decimated.n_cells
        return _drop_degenerate_faces(_repair_non_manifold_edges_if_any(decimated))

    if src_boundary is None:
        src_boundary = _source_open_boundary(source)
    protected_ids = np.where(mask)[0]
    unprotected_ids = np.where(~mask)[0]
    protected_group = source.extract_points(
        protected_ids, adjacent_cells=True
    ).extract_surface(algorithm="dataset_surface")
    if unprotected_ids.size == 0:
        if zone_stats is not None:
            zone_stats["unprotected_tris_before"] = 0
            zone_stats["unprotected_tris_after"] = 0
        return protected_group

    unprotected_group = source.extract_points(
        unprotected_ids, adjacent_cells=False
    ).extract_surface(algorithm="dataset_surface")
    decimated_part = decimate(unprotected_group, settings, lock_boundary=True)
    if zone_stats is not None:
        zone_stats["unprotected_tris_before"] = unprotected_group.n_cells
        zone_stats["unprotected_tris_after"] = decimated_part.n_cells
    merged = protected_group.merge(decimated_part, merge_points=True)
    stitched = _stitch_residual_boundary_gaps(
        _repair_non_manifold_edges_if_any(_weld_seam_gaps(merged, src_boundary=src_boundary), protected_group),
        src_boundary=src_boundary,
    )
    # `_stitch_residual_boundary_gaps`'s own fan triangulation at a bowtie
    # vertex can itself produce a genuinely non-manifold edge in rare,
    # extreme cases (found sweeping resolution x mask shape x reduction
    # >=99%: ~14% of that sweep, never seen on the real-model dataset even
    # at 99% - see TECHNICAL_DOCUMENTATION.md 5.6) - the earlier repair
    # can't have caught this since it runs before the stitch step exists
    # to introduce it. One more repair pass, guarded by the same cheap
    # check so it's a no-op everywhere else: this necessarily reopens a
    # handful of boundary edges where it fires (splitting an edge shared
    # by 3+ faces can only ever add boundary, never remove it), a
    # deliberate trade - a manifold mesh with a few open edges is more
    # useful downstream than a non-manifold one, and boundary edges are
    # already a common, well-tolerated mesh state elsewhere in this
    # pipeline, unlike non-manifold topology.
    return _drop_degenerate_faces(_repair_non_manifold_edges_if_any(stitched, protected_group), protected_group)


def _drop_degenerate_faces(mesh: pv.PolyData, protected: pv.PolyData = None) -> pv.PolyData:
    """Removes the zero-area faces the decimator or the repairs can leave, except those whose three
    vertices all lie on `protected` (the source can have collinear faces of its own, and a protected
    face is never removed)."""
    if mesh.n_cells == 0:
        return mesh
    area = mesh.compute_cell_sizes(length=False, area=True, volume=False).cell_data["Area"]
    bad = area <= 1e-12 * max(mesh.length, 1e-9) ** 2
    if bad.any() and protected is not None and protected.n_points:
        near = cKDTree(np.asarray(protected.points)).query(np.asarray(mesh.points), distance_upper_bound=1e-9 * max(mesh.length, 1e-9))[0]
        bad &= ~(near[np.asarray(mesh.regular_faces)] < np.inf).all(axis=1)
    if not bad.any():
        return mesh
    return mesh.extract_cells(np.flatnonzero(~bad)).extract_surface(algorithm="dataset_surface")


def _source_open_boundary(source: pv.PolyData):
    """Locator for the boundary vertices of `source` (after welding
    coincident points, which is what the merge in `decimate_with_mask`
    does as well), as `(cKDTree, tolerance)`, or None if `source` has no
    open boundary. The repair stages use it to tell a gap created at the
    protected/decimated interface apart from an opening that already
    belongs to the source mesh: the former must be closed, the latter
    must not (capping it with a fan bridges a real opening with triangles
    that lie away from the surface, which showed up as a large
    source->result error on scanned meshes with many open boundaries)."""
    if source.n_cells == 0:
        return None
    welded = source.clean(lines_to_points=False, polys_to_lines=False, strips_to_polys=False)
    boundary = welded.extract_feature_edges(
        boundary_edges=True, non_manifold_edges=False, feature_edges=False, manifold_edges=False
    )
    if boundary.n_points == 0:
        return None
    return cKDTree(boundary.points), 1e-6 * source.length


def _on_source_boundary(points: np.ndarray, src_boundary) -> np.ndarray:
    """Boolean per point: whether it coincides (within tolerance) with a
    boundary vertex of the source mesh. All False if `src_boundary` is
    None."""
    if src_boundary is None or len(points) == 0:
        return np.zeros(len(points), dtype=bool)
    tree, tol = src_boundary
    dist, _ = tree.query(points, distance_upper_bound=tol)
    return np.isfinite(dist)


def _weld_seam_gaps(mesh: pv.PolyData, max_hole_size: int = 100, src_boundary=None) -> pv.PolyData:
    """Closes the residual gaps that the seam between the protected zone
    and the decimated one can leave in `decimate_with_mask`. These
    aren't non-manifold edges (shared by more than 2 faces, which
    `meshing_repair_non_manifold_edges` would fix), but genuine boundary
    edges on each side of the seam that don't quite line up: a real
    T-junction (a different number of edge segments on each side after
    decimating), not a positional problem, so neither a `merge_points`
    with a larger tolerance nor a standard non-manifold repair fixes it
    (checked empirically: neither changes anything here, same as
    `meshing_snap_mismatched_borders` and `meshing_remove_t_vertices`
    with different parameters). Since the gap is small and closed on
    both sides, PyMeshLab can fill it just as it would fill a genuine
    hole; `max_hole_size` (in boundary edges) is deliberately kept low
    so as not to touch large openings that are a real part of the mesh
    (eyes, mouth...) rather than a seam artifact. Closes the gap
    completely up to ~97% reduction; above that (~98-99%) it reduces the
    remaining problematic edges by 80-90% but not always to zero, hence
    `_stitch_residual_boundary_gaps` as a last resort afterward. In the
    handful of cases where the mesh resulting from the merge already has
    genuinely non-manifold edges (shared by 3+ faces, not just the usual
    T-junction - see `_repair_non_manifold_edges`, run right after this
    on every masked decimation, not only when this filter happens to
    reject), PyMeshLab can reject the filter entirely
    (`PyMeshLabException`); this is caught and `mesh` is returned as-is,
    unrepaired, rather than breaking the whole decimation pipeline over
    a failed repair attempt."""
    if mesh.n_cells == 0:
        return mesh
    if _non_manifold_edge_count(mesh):
        # The filter rejects such a mesh, and the exception it raises leaves PyMeshLab's native state
        # corrupted (a later, unrelated load crashed the process): do not call it at all.
        return mesh
    try:
        ms = pymeshlab.MeshSet()
        ms.add_mesh(_meshlab_mesh(mesh))
        ms.meshing_close_holes(maxholesize=max_hole_size)
        repaired = ms.current_mesh()
        verts = np.array(repaired.vertex_matrix())
        faces = repaired.face_matrix()
        n_original = mesh.n_cells
        if src_boundary is not None and faces.shape[0] > n_original:
            # PyMeshLab appends the faces it creates after the original
            # ones. A filled face whose three vertices all lie on the
            # source's own open boundary belongs to an opening of the
            # source mesh, not to an interface gap: drop it.
            new_faces = faces[n_original:]
            on_boundary = _on_source_boundary(verts, src_boundary)
            keep = ~on_boundary[new_faces].all(axis=1)
            faces = np.vstack([faces[:n_original], new_faces[keep]])
        poly_faces = np.hstack([np.full((faces.shape[0], 1), 3), faces]).astype(np.int64)
        return pv.PolyData(verts, poly_faces)
    except pymeshlab.PyMeshLabException:
        return mesh


def _split_non_manifold_edges(mesh: pv.PolyData, max_passes: int = 5) -> pv.PolyData:
    """Resolve edges shared by more than two faces without deleting a face: the faces on such an
    edge are paired in the order they appear, the first pair keeps the edge's two vertices and
    every further pair gets its own copy of them (same coordinates). Only those vertices are
    duplicated. A face with two bad edges changes one per pass; what is left (e.g. duplicated
    faces) is for the caller to remove."""
    base = np.asarray(mesh.points)
    faces = mesh.regular_faces.copy()
    extra = []

    def coords(v):
        return base[v] if v < len(base) else extra[v - len(base)]

    for _ in range(max_passes):
        edges = np.sort(np.stack([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]], axis=1), axis=2)
        unique, inverse, counts = np.unique(edges.reshape(-1, 2), axis=0, return_inverse=True, return_counts=True)
        bad = np.flatnonzero(counts > 2)
        if bad.size == 0:
            break
        order = np.argsort(inverse.ravel(), kind="stable")
        sorted_ids = inverse.ravel()[order]
        starts = np.searchsorted(sorted_ids, bad)
        ends = np.searchsorted(sorted_ids, bad, side="right")
        touched = set()
        for edge, lo, hi in zip(bad, starts, ends):
            on_edge = order[lo:hi] // 3
            a, b = (int(v) for v in unique[edge])
            for first in range(2, len(on_edge), 2):
                pair = [int(f) for f in on_edge[first:first + 2]]
                if touched.intersection(pair):
                    continue
                new_a, new_b = len(base) + len(extra), len(base) + len(extra) + 1
                extra.extend([coords(a).copy(), coords(b).copy()])
                for f in pair:
                    faces[f][faces[f] == a] = new_a
                    faces[f][faces[f] == b] = new_b
                touched.update(pair)
    if not extra:
        return mesh
    return pv.PolyData(
        np.vstack([base] + [np.atleast_2d(e) for e in extra]),
        np.hstack([np.full((faces.shape[0], 1), 3), faces]).astype(np.int64),
    )


def _repair_non_manifold_edges(mesh: pv.PolyData, protected: pv.PolyData = None) -> pv.PolyData:
    """Splits any edge shared by 3+ faces (genuinely non-manifold, not
    the T-junction gaps `_weld_seam_gaps` handles) by duplicating the
    offending vertices, detaching the extra fan(s). Two distinct,
    empirically-verified sources in `decimate_with_mask`, both fixed by
    the same repair: (1) `.merge(protected_group, decimated_part,
    merge_points=True)` on the masked path (plausible cause: two boundary
    vertices from either side of the seam coincide close enough to weld,
    but one of them already has 2 faces on that edge from its own side,
    and welding adds a 3rd) - here it must run between `_weld_seam_gaps`
    and `_stitch_residual_boundary_gaps`, not before `_weld_seam_gaps`
    (that ordering was tested and the freshly-repaired edges go
    non-manifold again after `meshing_close_holes` runs) and not after
    `_stitch_residual_boundary_gaps` (the boundary edges this repair
    opens up, by construction - you can't have 3 faces on one edge, only
    cutting it apart into separate 2-face edges resolves it - would then
    never get closed); (2) `vtkDecimatePro` on its own, even on the plain
    unmasked path with no merge involved at all (Stanford Armadillo:
    0 -> 7, Stanford Bunny: 0 -> 1 on an otherwise clean, watertight
    source; `vtkQuadricDecimation` didn't reproduce this on the same
    inputs) - see `_repair_non_manifold_edges_if_any`, called on both
    paths. Verified on the real-model dataset: non-manifold edges -> 0 on
    every model that had any, with only a handful of triangles lost and
    (on the masked path, in the ordering above) no new open boundary left
    behind either.

    `protected` (the protected faces, any vertex numbering): the removal that
    backs up the splitting never deletes one of them."""
    if mesh.n_cells == 0:
        return mesh
    if protected is None:
        # Nothing to protect: PyMeshLab's removal of the faces on the bad edges, which leaves no
        # duplicated vertex and no new opening.
        ms = pymeshlab.MeshSet()
        ms.add_mesh(_meshlab_mesh(mesh))
        ms.meshing_repair_non_manifold_edges(method="Remove Faces")
        repaired = ms.current_mesh()
        faces = repaired.face_matrix()
        return pv.PolyData(
            np.array(repaired.vertex_matrix()), np.hstack([np.full((faces.shape[0], 1), 3), faces]).astype(np.int64)
        )
    # With protected faces, no face is deleted by the splitting: the bad edges are split locally, and
    # only what is left (e.g. duplicated faces) is removed, never a protected face. (PyMeshLab's own
    # 'Split Vertices' duplicated every vertex of the mesh, 24,389 -> 195,084 points for 7 bad edges,
    # and ran out of memory or hung on large meshes.)
    out = _split_non_manifold_edges(mesh)
    if out.n_cells == 0 or _non_manifold_edge_count(out) == 0:
        return out
    return _drop_unprotected_faces_on_non_manifold_edges(out, protected)


def _non_manifold_edge_count(mesh: pv.PolyData) -> int:
    return mesh.extract_feature_edges(
        boundary_edges=False, non_manifold_edges=True, feature_edges=False, manifold_edges=False
    ).n_cells


def _drop_unprotected_faces_on_non_manifold_edges(mesh: pv.PolyData, protected: pv.PolyData) -> pv.PolyData:
    """Brings every edge down to two faces by dropping only faces that are not in `protected`
    (matched by vertex coordinates); an edge with three or more protected faces stays as it is."""
    pts = np.vstack([mesh.points, protected.points])
    _, ids = np.unique(pts, axis=0, return_inverse=True)
    ids = ids.ravel()
    faces = np.asarray(mesh.regular_faces)
    keep_set = {tuple(r) for r in np.sort(ids[mesh.n_points:][protected.regular_faces], axis=1)}
    is_protected = np.array([tuple(r) in keep_set for r in np.sort(ids[: mesh.n_points][faces], axis=1)])
    alive = np.ones(len(faces), dtype=bool)
    for _ in range(10):
        idx = np.flatnonzero(alive)
        f = faces[idx]
        e = np.sort(np.concatenate([f[:, [0, 1]], f[:, [1, 2]], f[:, [2, 0]]]), axis=1)
        owner = np.tile(idx, 3)
        _, inv, cnt = np.unique(e, axis=0, return_inverse=True, return_counts=True)
        inv = inv.ravel()
        dropped = False
        for k in np.flatnonzero(cnt > 2):
            on = owner[inv == k]
            on = on[alive[on]]
            free = on[~is_protected[on]]
            surplus = len(on) - 2
            if surplus > 0 and len(free):
                alive[free[: min(surplus, len(free))]] = False
                dropped = True
        if not dropped:
            break
    kept = faces[alive]
    return pv.PolyData(mesh.points, np.hstack([np.full((len(kept), 1), 3), kept]).astype(np.int64))


def _repair_non_manifold_edges_if_any(mesh: pv.PolyData, protected: pv.PolyData = None) -> pv.PolyData:
    """Cheap non-manifold-edge check (`extract_feature_edges`, no
    PyMeshLab round-trip) before paying for `_repair_non_manifold_edges`
    itself: `vtkDecimatePro` alone (with no masking/merging involved at
    all) can introduce non-manifold edges into a perfectly clean,
    watertight source - verified empirically (Stanford Armadillo: 0 -> 7,
    Stanford Bunny: 0 -> 1, both otherwise unrelated to any seam/merge
    logic; `vtkQuadricDecimation` didn't do this on the same inputs) - so
    this same repair is needed even on the plain, unmasked decimation
    path in `decimate_with_mask`, not only after the masked merge."""
    if mesh.n_cells == 0:
        return mesh
    non_manifold = mesh.extract_feature_edges(
        boundary_edges=False, non_manifold_edges=True, feature_edges=False, manifold_edges=False
    )
    if non_manifold.n_cells == 0:
        return mesh
    return _repair_non_manifold_edges(mesh, protected)


def _pair_seam_branch_neighbors(vertex: int, neighbors: list, points: np.ndarray):
    """At a 'bowtie' vertex of the residual boundary-edge graph (more
    than 2 boundary edges meet at the same point: two distinct seam
    loops that happen to coincide there), pairs each neighbor with the
    most opposite one in direction, the pairing that best continues the
    curve in a straight line through the point - this way the loops are
    separated instead of being treated as a single figure-eight, which
    no simple hole triangulator knows how to fill."""
    direcciones = []
    for n in neighbors:
        d = points[n] - points[vertex]
        norm = np.linalg.norm(d)
        if norm > 1e-12:
            direcciones.append((n, d / norm))
    restantes = list(direcciones)
    pares = []
    while len(restantes) >= 2:
        n0, d0 = restantes.pop(0)
        mejor_j, mejor_cos = None, 2.0
        for j, (_, d1) in enumerate(restantes):
            cos = float(np.dot(d0, d1))
            if cos < mejor_cos:
                mejor_cos, mejor_j = cos, j
        if mejor_j is None:
            break
        n1, _ = restantes.pop(mejor_j)
        pares.append((n0, n1))
    return pares


def _stitch_residual_boundary_gaps(mesh: pv.PolyData, src_boundary=None) -> pv.PolyData:
    """Last resort after `_weld_seam_gaps`: if there are still unwelded
    boundary edges left (not genuine non-manifold edges, those are left
    untouched: adding more faces on top of an edge already shared by 3+
    faces makes it worse, not better), caps them by hand,
    fan-triangulating each simple closed loop it can reconstruct from
    them. At a vertex where several loops meet at the same point (see
    `_pair_seam_branch_neighbors`), the point ends up part of more than
    one fan: two patches that only touch at that vertex, not a
    non-manifold edge (extract_feature_edges doesn't flag it, even
    though it's technically a non-manifold vertex) - acceptable to fully
    close a gap that, otherwise, no PyMeshLab/VTK repairer tested knows
    how to close (see `_weld_seam_gaps`). If the graph traversal doesn't
    find a valid closed loop (a topology this heuristic doesn't know how
    to handle), it leaves those edges as they were instead of forcing an
    incorrect patch."""
    if mesh.n_cells == 0:
        return mesh
    boundary = mesh.extract_feature_edges(
        boundary_edges=True, non_manifold_edges=False, feature_edges=False, manifold_edges=False
    )
    if boundary.n_cells == 0:
        return mesh

    tree = cKDTree(mesh.points)
    dist, mesh_idx = tree.query(boundary.points)
    if dist.max() > 1e-6:
        return mesh  # shouldn't happen; defensive safeguard

    lines = boundary.lines.reshape(-1, 3)[:, 1:]
    if src_boundary is not None:
        # Edges that run along the source's own open boundary are not
        # interface gaps: leave them open.
        on_boundary = _on_source_boundary(mesh.points[mesh_idx], src_boundary)
        lines = lines[~(on_boundary[lines[:, 0]] & on_boundary[lines[:, 1]])]
        if len(lines) == 0:
            return mesh
    adjacency: dict = {}
    for a, b in lines:
        ga, gb = int(mesh_idx[a]), int(mesh_idx[b])
        adjacency.setdefault(ga, []).append(gb)
        adjacency.setdefault(gb, []).append(ga)

    points = mesh.points
    allowed_next: dict = {}
    for v, neighbors in adjacency.items():
        if len(neighbors) == 2 and neighbors[0] != neighbors[1]:
            allowed_next[v] = {neighbors[0]: neighbors[1], neighbors[1]: neighbors[0]}
        else:
            paired = {}
            for a, b in _pair_seam_branch_neighbors(v, neighbors, points):
                paired[a] = b
                paired[b] = a
            allowed_next[v] = paired

    visited_edges = set()
    loops = []
    for v, neighbors in adjacency.items():
        for n in set(neighbors):
            edge = (min(v, n), max(v, n))
            if edge in visited_edges:
                continue
            loop = [v, n]
            visited_edges.add(edge)
            prev, current = v, n
            ok = True
            while current != v:
                nxt = allowed_next.get(current, {}).get(prev)
                if nxt is None:
                    ok = False
                    break
                e2 = (min(current, nxt), max(current, nxt))
                if e2 in visited_edges:
                    ok = nxt == v
                    if ok:
                        visited_edges.add(e2)
                        loop.append(nxt)
                    break
                visited_edges.add(e2)
                loop.append(nxt)
                prev, current = current, nxt
            if ok and loop[0] == loop[-1] and len(loop) >= 4:
                loops.append(loop[:-1])

    if not loops:
        return mesh

    new_points = list(points)
    new_faces = []
    for loop in loops:
        centroid = points[loop].mean(axis=0)
        centroid_idx = len(new_points)
        new_points.append(centroid)
        n = len(loop)
        for i in range(n):
            new_faces.append([3, loop[i], loop[(i + 1) % n], centroid_idx])

    all_points = np.array(new_points)
    all_faces = np.vstack([mesh.faces.reshape(-1, 4), np.array(new_faces, dtype=np.int64)])
    return pv.PolyData(all_points, all_faces)


# Barycentric sample points of a triangle for the dense error: the centroid,
# the three edge midpoints and three points near the corners.
DENSE_SAMPLES = np.array(
    [
        [1 / 3, 1 / 3, 1 / 3],
        [0.5, 0.5, 0.0], [0.0, 0.5, 0.5], [0.5, 0.0, 0.5],
        [0.8, 0.1, 0.1], [0.1, 0.8, 0.1], [0.1, 0.1, 0.8],
    ]
)
RESULT_SAMPLES = len(DENSE_SAMPLES)


def measure_error(
    result: pv.PolyData,
    distance_fn: "vtk.vtkImplicitPolyDataDistance",
    samples_per_face: int = 1,
):
    """Absolute distance from each face of `result` to the implicit surface
    `distance_fn` (approximates one-directional Hausdorff error). With
    `samples_per_face` 1 the face is sampled at its center; with more (up to
    `RESULT_SAMPLES`) at the points of `DENSE_SAMPLES`, and the face takes the
    largest distance among them: a large decimated face can lie far from the
    surface at its edges while its center is close. Measured on the faces and
    not on the vertices: vertices that survive vtkDecimatePro keep their exact
    original position, so their distance to the original surface would always
    be ~0 and would hide the real error, which occurs inside the large newly
    created triangles. `distance_fn` is received already built (with SetInput
    applied) so as not to rebuild the spatial locator on every refinement
    pass. Returns (errors, sample_points), one per face (the worst sample), so
    the bad zones can be located."""
    if samples_per_face <= 1 or result.n_cells == 0:
        points = result.cell_centers().points
    else:
        tri = np.asarray(result.regular_faces)
        corners = np.asarray(result.points, dtype=float)[tri]  # (n, 3, 3)
        weights = DENSE_SAMPLES[: min(samples_per_face, RESULT_SAMPLES)]
        points = np.einsum("sk,nkd->nsd", weights, corners).reshape(-1, 3)
    dists = vtk.vtkDoubleArray()
    distance_fn.FunctionValue(pv.convert_array(points), dists)
    errors = np.abs(pv.convert_array(dists))
    if samples_per_face <= 1 or result.n_cells == 0:
        return errors, points
    errors = errors.reshape(result.n_cells, -1)
    worst = errors.argmax(axis=1)
    rows = np.arange(result.n_cells)
    return errors[rows, worst], points.reshape(result.n_cells, -1, 3)[rows, worst]


def error_summary(errors: np.ndarray):
    """Reduces an array of per-face-center errors to three numbers
    summarizing result quality: the maximum (worst single-point case,
    the only one shown before), the mean (overall quality), and the
    95th percentile (how bad the band of worst points is without a
    single isolated spike distorting it, more informative than the
    maximum on large meshes)."""
    if errors.size == 0:
        return 0.0, 0.0, 0.0
    return float(errors.max()), float(errors.mean()), float(np.percentile(errors, 95))


def bidirectional_error_summary(fwd_errors: np.ndarray, rev_errors: np.ndarray) -> ErrorStats:
    """Summarizes a pair of directional error arrays (see
    `measure_bidirectional_error`) both pooled (both directions
    concatenated, the single number this app always showed before) and
    split per direction, as an `ErrorStats`."""
    max_e, mean_e, p95_e = error_summary(np.concatenate([fwd_errors, rev_errors]))
    max_fwd, mean_fwd, p95_fwd = error_summary(fwd_errors)
    max_rev, mean_rev, p95_rev = error_summary(rev_errors)
    return ErrorStats(
        max=max_e, mean=mean_e, p95=p95_e,
        max_fwd=max_fwd, mean_fwd=mean_fwd, p95_fwd=p95_fwd,
        max_rev=max_rev, mean_rev=mean_rev, p95_rev=p95_rev,
    )


def measure_bidirectional_error(
    source: pv.PolyData,
    result: pv.PolyData,
    distance_to_source: Optional["vtk.vtkImplicitPolyDataDistance"] = None,
    result_samples: int = RESULT_SAMPLES,
):
    """Measures the geometric error in both directions between `source`
    and `result`, not only `result` -> `source`: that single direction
    (the only one measured before) doesn't detect that a prominent
    detail from the original has completely disappeared in the result,
    because it only asks "how far is each face center of RESULT from the
    original surface?" and if the result no longer has any face near the
    removed area, that question never gets asked there. The reverse
    direction, `source` -> `result`, asks the opposite: "how far is each
    ORIGINAL face center from the result?", and if that area has been
    flattened/removed, the corresponding original center will still be
    far from the decimated surface, giving it away. The true Hausdorff
    maximum is the larger of the two directions; both are returned
    separately here (instead of already combined) because each one
    locates the problem on a different mesh -`result` or `source`- and
    `refine_by_error` needs to know which one in order to protect the
    correct vertices. `distance_to_source` can be passed already built
    (with SetInput applied) to reuse it across refinement passes, since
    `source` doesn't change between them; `result` does, so its locator
    (`distance_to_result`) is always rebuilt. The faces of `result` are
    sampled at `result_samples` points each (they are the large ones after
    decimating), those of `source` at their centers. Returns (result_errors,
    result_centroids, source_errors, source_centroids)."""
    if distance_to_source is None:
        distance_to_source = vtk.vtkImplicitPolyDataDistance()
        distance_to_source.SetInput(source)
    forward_errors, forward_centroids = measure_error(result, distance_to_source, result_samples)

    distance_to_result = vtk.vtkImplicitPolyDataDistance()
    distance_to_result.SetInput(result)
    reverse_errors, reverse_centroids = measure_error(source, distance_to_result)

    return forward_errors, forward_centroids, reverse_errors, reverse_centroids


def refine_by_error(
    source: pv.PolyData,
    result: pv.PolyData,
    mask: np.ndarray,
    settings: DecimationSettings,
    error_threshold_pct: float,
    max_iterations: int = 3,
    zone_stats: Optional[dict] = None,
):
    """Measures the bidirectional geometric error between `source` and
    `result` (see `measure_bidirectional_error`) and, wherever either
    direction exceeds the configured threshold, protects those vertices
    in the original mesh and decimates again; repeats up to
    `max_iterations` passes or until the error is within the threshold.
    Bad zones detected in `result` (original direction) are translated
    to `source` vertices by nearest neighbor (approximate: `result`
    centers don't coincide with any `source` vertex); those detected
    directly in `source` (new direction) are translated exactly, using
    the marked face's own vertices. `zone_stats`, if passed, is forwarded
    to the unprotected-zone counts of the pass whose result is returned.
    The result of the pass with the lowest pooled maximum error is
    returned, the initial `result` included: more protection does not
    always lower the error (the error is measured after the interface
    repair), so a later pass is only kept if it is strictly better.
    Returns (result, updated mask, ErrorStats of the returned result,
    number of passes run, points added in the returned result's mask)."""
    threshold = (error_threshold_pct / 100.0) * source.length
    source_tree = cKDTree(source.points)
    source_faces = source.regular_faces
    # Built once and reused across up to max_iterations passes: `source`
    # doesn't change between iterations, only `result` does, so
    # rebuilding its spatial locator on every pass would be unnecessary
    # repeated work (the one for `result` does need rebuilding every
    # time, see measure_bidirectional_error).
    distance_to_source = vtk.vtkImplicitPolyDataDistance()
    distance_to_source.SetInput(source)
    src_boundary = _source_open_boundary(source)
    added_total = 0
    fwd_errors, fwd_centroids, rev_errors, _ = measure_bidirectional_error(
        source, result, distance_to_source
    )

    def pooled_max(fwd: np.ndarray, rev: np.ndarray) -> float:
        return max(float(fwd.max()) if fwd.size else 0.0, float(rev.max()) if rev.size else 0.0)

    best_err = pooled_max(fwd_errors, rev_errors)
    best = (result, mask.copy(), fwd_errors, rev_errors, 0, None)
    iterations = 0
    for iterations in range(1, max_iterations + 1):
        bad_fwd = fwd_errors > threshold
        bad_rev = rev_errors > threshold
        if not bad_fwd.any() and not bad_rev.any():
            break
        _, nearest_from_fwd = source_tree.query(fwd_centroids[bad_fwd])
        from_rev = np.unique(source_faces[bad_rev].ravel())
        nearest_idx = np.unique(np.concatenate([nearest_from_fwd, from_rev]).astype(np.int64))
        newly = nearest_idx[~mask[nearest_idx]]
        if newly.size == 0:
            break
        mask[newly] = True
        added_total += int(newly.size)
        pass_zone: dict = {}
        result = decimate_with_mask(
            source, mask, settings, zone_stats=pass_zone, src_boundary=src_boundary
        )
        fwd_errors, fwd_centroids, rev_errors, _ = measure_bidirectional_error(
            source, result, distance_to_source
        )
        current_err = pooled_max(fwd_errors, rev_errors)
        if current_err < best_err:
            best_err = current_err
            best = (result, mask.copy(), fwd_errors, rev_errors, added_total, pass_zone)
    result, best_mask, fwd_errors, rev_errors, added_total, best_zone = best
    mask[:] = best_mask
    if zone_stats is not None and best_zone is not None:
        zone_stats.update(best_zone)
    stats = bidirectional_error_summary(fwd_errors, rev_errors)
    return result, mask, stats, iterations, added_total


def lower_reduction_to_meet_error(
    source: pv.PolyData,
    mask: np.ndarray,
    settings: DecimationSettings,
    error_threshold_pct: float,
    step_pct: float = 5.0,
    fine_steps: int = 3,
    refine_iterations: int = 0,
):
    """Decimates less, in steps of `step_pct` below `settings.reduction_pct`,
    until the pooled maximum error is within the threshold (each step with up to
    `refine_iterations` passes of `refine_by_error`, as the first attempt had), then bisects
    `fine_steps` times between that step and the failing one above it to
    recover the reduction the coarse step gave up. Protecting violating zones
    cannot always reach the threshold (a small mesh simplified by 90%
    deviates everywhere), whereas a lower reduction can. The error is not
    monotonic in the reduction, so the coarse steps are scanned in order
    and the bisection keeps the best valid result found. Returns (result,
    ErrorStats, zone_stats, requested reduction) or None if no step meets
    the threshold. The tuple also carries the mask, the refinement passes and the points
    added of the returned result."""
    threshold = (error_threshold_pct / 100.0) * source.length
    distance_to_source = vtk.vtkImplicitPolyDataDistance()
    distance_to_source.SetInput(source)

    def attempt(pct: float):
        zone: dict = {}
        step_settings = dataclass_replace(settings, reduction_pct=pct)
        result = decimate_with_mask(source, mask, step_settings, zone_stats=zone)
        if not result.n_cells:
            return None
        if refine_iterations > 0:
            result, step_mask, stats, passes, added = refine_by_error(
                source, result, mask.copy(), step_settings, error_threshold_pct, refine_iterations, zone_stats=zone
            )
        else:
            fwd, _, rev, _ = measure_bidirectional_error(source, result, distance_to_source)
            stats, step_mask, passes, added = bidirectional_error_summary(fwd, rev), mask, 0, 0
        if not result.n_cells or stats.max > threshold:
            return None
        if 100.0 * (1 - result.n_cells / source.n_cells) < pct - step_pct:
            return None  # refinement met the limit by keeping most of the mesh: a lower step does better
        return (result, stats, zone, pct, step_mask, passes, added)

    def reduction_of(candidate) -> float:
        return 1 - candidate[0].n_cells / source.n_cells

    pct = settings.reduction_pct - step_pct
    while pct >= step_pct:
        best = attempt(pct)
        if best is not None:
            lo, hi = pct, pct + step_pct
            for _ in range(fine_steps):
                mid = 0.5 * (lo + hi)
                candidate = attempt(mid)
                if candidate is not None:
                    lo = mid
                    # the requested reduction is not the achieved one once refinement protects
                    # points: keep the candidate that really removes the most
                    if reduction_of(candidate) > reduction_of(best):
                        best = candidate
                else:
                    hi = mid
            return best
        pct -= step_pct
    return None


def run_decimation_pipeline(
    mesh: pv.PolyData,
    decimation: DecimationSettings,
    protection: ProtectionSettings,
    manual_mask: Optional[np.ndarray] = None,
) -> PipelineResult:
    """Full adaptive decimation pipeline over an already-loaded mesh (and
    already cleaned, if applicable): applies the protection mask (manual
    + automatic UV seams), decimates, and if
    `protection.auto_error_protection` is active, iteratively refines by
    protecting high-error zones. This is the single pipeline shared by
    the interactive flow (the "Apply decimation" button) and by batch
    processing, so as not to keep two copies of the same logic. Raises
    ValueError if the result ends up with no faces."""
    mask = (
        manual_mask.copy()
        if manual_mask is not None
        else np.zeros(mesh.n_points, dtype=bool)
    )
    manual_count = int(mask.sum())

    uv_locked = 0
    if protection.protect_uv_seams and mesh_has_texture_coords(mesh):
        seam_mask = uv_seam_point_mask(mesh)
        uv_locked = int((seam_mask & ~mask).sum())
        mask |= seam_mask

    # Filled in-place by decimate_with_mask/refine_by_error with the
    # unprotected zone's triangle count before/after decimation (from
    # whichever pass ends up being the last one run): the target
    # reduction only ever applies to that zone, never to the whole mesh
    # (see decimate_with_mask), so it's tracked separately from
    # original_tris/result_tris below.
    zone_stats: dict = {}
    result = decimate_with_mask(mesh, mask, decimation, zone_stats=zone_stats)
    if result.n_cells == 0:
        raise ValueError(
            "Decimation left the mesh with no faces. Try a lower "
            "aggressiveness or fewer protected zones."
        )

    iterations = added = 0
    lowered_to = None
    if protection.auto_error_protection:
        mask_before_refinement = mask.copy()
        result, mask, error_stats, iterations, added = refine_by_error(
            mesh, result, mask, decimation, protection.error_threshold_pct,
            protection.error_max_iterations, zone_stats=zone_stats,
        )
        threshold_abs = (protection.error_threshold_pct / 100.0) * mesh.length
        refined_reduction = 100.0 * (1 - result.n_cells / mesh.n_cells)
        within = error_stats.max <= threshold_abs
        # Protecting violating zones either failed to reach the threshold or
        # reached it by keeping most of the mesh: decimating less may do better.
        if protection.lower_reduction_if_needed and (
            not within or refined_reduction < decimation.reduction_pct - protection.reduction_step_pct
        ):
            lowered = lower_reduction_to_meet_error(
                mesh, mask_before_refinement, decimation,
                protection.error_threshold_pct, protection.reduction_step_pct,
                refine_iterations=protection.error_max_iterations,
            )
            if lowered is not None:
                candidate, candidate_stats, candidate_zone, candidate_pct, candidate_mask, candidate_passes, candidate_added = lowered
                if not within or 100.0 * (1 - candidate.n_cells / mesh.n_cells) > refined_reduction:
                    result, error_stats, zone_stats, lowered_to = (
                        candidate, candidate_stats, candidate_zone, candidate_pct,
                    )
                    mask, iterations, added = candidate_mask, candidate_passes, candidate_added
        if result.n_cells == 0:
            raise ValueError(
                "Decimation left the mesh with no faces. Try a lower "
                "aggressiveness or fewer protected zones."
            )
    else:
        # Even without auto error-protection, measuring it once (without
        # iterative refinement) is still useful as a quality diagnostic
        # of the result. Bidirectional for the same reason as in
        # refine_by_error: the original direction (result->mesh) wouldn't
        # detect a detail from the original that was completely removed.
        fwd_errors, _, rev_errors, _ = measure_bidirectional_error(mesh, result)
        error_stats = bidirectional_error_summary(fwd_errors, rev_errors)

    original_tris = mesh.n_cells
    result_tris = result.n_cells
    reduction_real_pct = round(
        100.0 * (1 - result_tris / original_tris) if original_tris else 0, 2
    )
    zone_before = zone_stats.get("unprotected_tris_before", 0)
    zone_after = zone_stats.get("unprotected_tris_after", 0)
    zone_reduction_pct = round(
        100.0 * (1 - zone_after / zone_before) if zone_before else 0, 2
    )

    return PipelineResult(
        mesh=result,
        mask=mask,
        original_tris=original_tris,
        result_tris=result_tris,
        reduction_real_pct=reduction_real_pct,
        unprotected_zone_tris_before=zone_before,
        unprotected_zone_tris_after=zone_after,
        unprotected_zone_reduction_pct=zone_reduction_pct,
        manual_protected_points=manual_count,
        uv_seam_protected_points=uv_locked,
        error_max=error_stats.max,
        error_mean=error_stats.mean,
        error_p95=error_stats.p95,
        error_max_fwd=error_stats.max_fwd,
        error_mean_fwd=error_stats.mean_fwd,
        error_p95_fwd=error_stats.p95_fwd,
        error_max_rev=error_stats.max_rev,
        error_mean_rev=error_stats.mean_rev,
        error_p95_rev=error_stats.p95_rev,
        error_refine_iterations=iterations,
        error_refine_added_points=added,
        reduction_lowered_to_pct=lowered_to,
    )
