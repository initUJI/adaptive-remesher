"""The own glTF geometry reader (gltf_mesh) and its use by the loader."""

import base64
import json

import numpy as np
import pytest

from gltf_mesh import read_gltf_mesh
from remesh_core import load_and_prepare_mesh, mesh_has_texture_coords


def _write_gltf(tmp_path, primitives, nodes=None, extensions_required=(), materials=None, name="model.gltf"):
    """A glTF with one buffer per call: `primitives` is a list of dicts (positions, indices, uv or None, material)."""
    blob = b""
    views, accessors, prims = [], [], []

    def add(array, ctype, kind, target=None):
        nonlocal blob
        data = np.ascontiguousarray(array).tobytes()
        views.append({"buffer": 0, "byteOffset": len(blob), "byteLength": len(data)})
        blob += data + b"\0" * (-len(data) % 4)
        accessors.append({
            "bufferView": len(views) - 1, "componentType": ctype, "count": len(array), "type": kind,
            **({"min": array.min(0).tolist(), "max": array.max(0).tolist()} if kind == "VEC3" else {}),
        })
        return len(accessors) - 1

    for prim in primitives:
        attrs = {"POSITION": add(np.asarray(prim["positions"], np.float32), 5126, "VEC3")}
        if prim.get("uv") is not None:
            attrs["TEXCOORD_0"] = add(np.asarray(prim["uv"], np.float32), 5126, "VEC2")
        entry = {"attributes": attrs, "indices": add(np.asarray(prim["indices"], np.uint16).reshape(-1), 5123, "SCALAR")}
        if "material" in prim:
            entry["material"] = prim["material"]
        prims.append(entry)
    doc = {
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": len(blob), "uri": "data:application/octet-stream;base64," + base64.b64encode(blob).decode()}],
        "bufferViews": views, "accessors": accessors,
        "meshes": [{"primitives": [p]} for p in prims],
        "nodes": nodes or [{"mesh": i} for i in range(len(prims))],
        "scenes": [{"nodes": list(range(len(nodes or prims)))}], "scene": 0,
    }
    if materials:
        doc["materials"] = materials
    if extensions_required:
        doc["extensionsRequired"] = list(extensions_required)
        doc["extensionsUsed"] = list(extensions_required)
    path = tmp_path / name
    path.write_text(json.dumps(doc))
    return str(path)


TRIANGLE = {"positions": [[0, 0, 0], [1, 0, 0], [0, 1, 0]], "indices": [0, 1, 2], "uv": [[0, 0], [1, 0], [0, 1]]}


def test_reads_triangles_uv_and_materials(tmp_path):
    path = _write_gltf(tmp_path, [{**TRIANGLE, "material": 3}])
    mesh = read_gltf_mesh(path)
    assert mesh.n_cells == 1 and mesh.n_points == 3
    assert np.allclose(np.asarray(mesh.active_texture_coordinates), TRIANGLE["uv"])  # as vtkGLTFReader gives them
    assert mesh.cell_data["material_id"].tolist() == [3]


def test_applies_node_transforms_and_ignores_appearance_extensions(tmp_path):
    nodes = [{"mesh": 0, "translation": [10, 0, 0], "scale": [2, 2, 2]}]
    path = _write_gltf(tmp_path, [TRIANGLE], nodes=nodes, extensions_required=["KHR_materials_transmission", "EXT_texture_webp"])
    mesh = read_gltf_mesh(path)
    assert np.allclose(np.asarray(mesh.bounds), [10, 12, 0, 2, 0, 0])


def test_refuses_extensions_that_change_the_geometry(tmp_path):
    path = _write_gltf(tmp_path, [TRIANGLE], extensions_required=["KHR_draco_mesh_compression"])
    with pytest.raises(ValueError, match="KHR_draco_mesh_compression"):
        read_gltf_mesh(path)


def test_keeps_the_uv_when_another_primitive_has_none(tmp_path):
    bare = {"positions": [[2, 0, 0], [3, 0, 0], [2, 1, 0]], "indices": [0, 1, 2], "uv": None}
    mesh = read_gltf_mesh(_write_gltf(tmp_path, [TRIANGLE, bare]))
    assert mesh.n_cells == 2 and mesh_has_texture_coords(mesh)


def test_texture_transform_moves_the_coordinates_of_the_base_colour(tmp_path):
    material = {"pbrMetallicRoughness": {"baseColorTexture": {"index": 0, "extensions": {"KHR_texture_transform": {"offset": [0.5, 0.25], "scale": [2, 2]}}}}}
    mesh = read_gltf_mesh(_write_gltf(tmp_path, [{**TRIANGLE, "material": 0}], materials=[material]))
    assert np.allclose(np.asarray(mesh.active_texture_coordinates), [[0.5, 0.25], [2.5, 0.25], [0.5, 2.25]])


def test_loader_falls_back_to_it_when_vtk_cannot_read_the_file(tmp_path):
    path = _write_gltf(tmp_path, [TRIANGLE], extensions_required=["KHR_materials_transmission"])
    mesh = load_and_prepare_mesh(path, clean=None)
    assert mesh.n_cells == 1 and mesh_has_texture_coords(mesh)


def test_loader_uses_the_own_reader_for_several_materials_and_keeps_them_through_cleaning(tmp_path):
    from remesh_core import CleanSettings

    second = {"positions": [[2, 0, 0], [3, 0, 0], [2, 1, 0]], "indices": [0, 1, 2], "uv": [[0, 0], [1, 0], [0, 1]], "material": 1}
    path = _write_gltf(tmp_path, [{**TRIANGLE, "material": 0}, second], materials=[{}, {}])
    mesh = load_and_prepare_mesh(path, clean=None)
    assert sorted(mesh.cell_data["material_id"].tolist()) == [0, 1]

    cleaned = load_and_prepare_mesh(path, clean=CleanSettings(min_component_pct=0.0, close_holes=False, max_hole_size=30, fix_orientation=False))
    ids = np.asarray(cleaned.cell_data["material_id"])
    centre_x = np.asarray(cleaned.points)[np.asarray(cleaned.regular_faces)][:, :, 0].mean(axis=1)
    assert (ids[centre_x < 1.5] == 0).all() and (ids[centre_x > 1.5] == 1).all()


def test_a_webp_only_texture_is_read(tmp_path):
    import io

    from PIL import Image

    from materials import load_material_set

    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 30, 30)).save(buffer, format="WEBP", lossless=True)
    uri = "data:image/webp;base64," + base64.b64encode(buffer.getvalue()).decode()
    doc = {
        "asset": {"version": "2.0"},
        "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
        "textures": [{"extensions": {"EXT_texture_webp": {"source": 0}}}],
        "images": [{"uri": uri, "mimeType": "image/webp"}],
    }
    path = tmp_path / "webp.gltf"
    path.write_text(json.dumps(doc))
    materials = load_material_set(str(path))
    assert materials is not None and tuple(materials.materials[0].base[0, 0]) == (200, 30, 30)
