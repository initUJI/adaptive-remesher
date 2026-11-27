"""A small glTF/GLB geometry reader, used when VTK's reader cannot give a usable mesh.

`vtkGLTFReader` refuses a file whose `extensionsRequired` lists an extension it does not
implement (transmission, specular, sheen, volume, texture transform, WebP textures...), although
those extensions only change how the surface is shaded, and it drops the texture coordinates when
the meshes of a file do not all have the same attributes. Here the triangles of every mesh instance
are read straight from the accessors, placed with the node transforms and merged, with the texture
coordinates exactly as vtkGLTFReader gives them (the glTF values) and the material index of every face as cell data
(`material_id`). Appearance extensions are ignored; extensions that change the geometry (Draco,
meshopt, GPU instancing) are refused. KHR_texture_transform is applied to the coordinates of the
material's base-colour texture, which is the map the application uses.
"""

import base64
import os
from typing import List, Optional, Tuple
from urllib.parse import unquote

import numpy as np
import pyvista as pv

from materials import _read_gltf

GEOMETRY_EXTENSIONS = ("KHR_draco_mesh_compression", "EXT_meshopt_compression", "EXT_mesh_gpu_instancing")
_COMPONENT = {5120: np.int8, 5121: np.uint8, 5122: np.int16, 5123: np.uint16, 5125: np.uint32, 5126: np.float32}
_COUNT = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9, "MAT4": 16}


def _buffer(doc: dict, binary: Optional[bytes], path: str, index: int) -> bytes:
    spec = doc["buffers"][index]
    uri = spec.get("uri")
    if uri is None:
        if binary is None:
            raise ValueError("glTF buffer without data")
        return binary
    if uri.startswith("data:"):
        return base64.b64decode(uri.split(",", 1)[1])
    with open(os.path.join(os.path.dirname(path), unquote(uri)), "rb") as f:
        return f.read()


def _accessor(doc: dict, binary: Optional[bytes], path: str, index: int, cache: dict) -> np.ndarray:
    """The values of an accessor as an (n, components) array (normalized integers become floats)."""
    spec = doc["accessors"][index]
    if "sparse" in spec:
        raise ValueError("sparse accessors are not supported")
    dtype = np.dtype(_COMPONENT[spec["componentType"]])
    width = _COUNT[spec["type"]]
    n = spec["count"]
    if "bufferView" not in spec:
        values = np.zeros((n, width), dtype=np.float64)
    else:
        view = doc["bufferViews"][spec["bufferView"]]
        key = view["buffer"]
        if key not in cache:
            cache[key] = _buffer(doc, binary, path, key)
        data = cache[key]
        start = view.get("byteOffset", 0) + spec.get("byteOffset", 0)
        stride = view.get("byteStride") or dtype.itemsize * width
        if stride == dtype.itemsize * width:
            values = np.frombuffer(data, dtype=dtype, count=n * width, offset=start).reshape(n, width)
        else:
            raw = np.frombuffer(data, dtype=np.uint8, count=(n - 1) * stride + dtype.itemsize * width, offset=start)
            values = np.lib.stride_tricks.as_strided(raw, shape=(n, dtype.itemsize * width), strides=(stride, 1)).copy().view(dtype).reshape(n, width)
    values = values.astype(np.float64)
    if spec.get("normalized") and dtype.kind in "iu":
        values /= float(np.iinfo(dtype).max)
        if dtype.kind == "i":
            values = np.maximum(values, -1.0)
    return values


def _node_matrix(node: dict) -> np.ndarray:
    if "matrix" in node:
        return np.array(node["matrix"], dtype=np.float64).reshape(4, 4).T
    t = np.array(node.get("translation", [0.0, 0.0, 0.0]), dtype=np.float64)
    q = np.array(node.get("rotation", [0.0, 0.0, 0.0, 1.0]), dtype=np.float64)
    s = np.array(node.get("scale", [1.0, 1.0, 1.0]), dtype=np.float64)
    x, y, z, w = q / max(np.linalg.norm(q), 1e-12)
    rot = np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ])
    m = np.eye(4)
    m[:3, :3] = rot * s
    m[:3, 3] = t
    return m


def _uv_transform(doc: dict, material_index: Optional[int]) -> Optional[Tuple[np.ndarray, np.ndarray]]:
    """The affine map (matrix 2x2, offset) of the base-colour KHR_texture_transform of a material."""
    if material_index is None or material_index >= len(doc.get("materials", [])):
        return None
    ref = doc["materials"][material_index].get("pbrMetallicRoughness", {}).get("baseColorTexture") or {}
    ext = (ref.get("extensions") or {}).get("KHR_texture_transform")
    if not ext:
        return None
    offset = np.array(ext.get("offset", [0.0, 0.0]), dtype=np.float64)
    scale = np.array(ext.get("scale", [1.0, 1.0]), dtype=np.float64)
    rot = float(ext.get("rotation", 0.0))
    c, s = np.cos(rot), np.sin(rot)
    return np.array([[c * scale[0], s * scale[1]], [-s * scale[0], c * scale[1]]]), offset


def read_gltf_mesh(path: str) -> pv.PolyData:
    """Triangle mesh of a .gltf/.glb (every mesh instance of the default scene, merged), with the
    texture coordinates as active texture coordinates (as vtkGLTFReader gives them: the glTF values,
    unchanged) and `material_id` as cell data.
    Raises ValueError when the file needs a geometry extension or has no triangles."""
    doc, binary = _read_gltf(path)
    if doc is None:
        raise ValueError("not a glTF file")
    refused = [e for e in doc.get("extensionsRequired", []) if e in GEOMETRY_EXTENSIONS]
    if refused:
        raise ValueError("needs the glTF extension(s) " + ", ".join(refused))
    cache: dict = {}
    nodes = doc.get("nodes", [])
    scene = doc.get("scenes", [{}])[doc.get("scene", 0)] if doc.get("scenes") else {}
    roots = scene.get("nodes") or [i for i in range(len(nodes)) if all(i not in n.get("children", []) for n in nodes)]
    instances: List[Tuple[int, np.ndarray]] = []

    def walk(index: int, parent: np.ndarray):
        node = nodes[index]
        world = parent @ _node_matrix(node)
        if "mesh" in node:
            instances.append((node["mesh"], world))
        for child in node.get("children", []):
            walk(child, world)

    for root in roots:
        walk(root, np.eye(4))
    if not nodes:  # meshes without nodes: place them as they are
        instances = [(i, np.eye(4)) for i in range(len(doc.get("meshes", [])))]

    points, faces, uvs, materials = [], [], [], []
    any_uv = False
    offset = 0
    for mesh_index, world in instances:
        for prim in doc["meshes"][mesh_index].get("primitives", []):
            if prim.get("mode", 4) != 4 or "POSITION" not in prim.get("attributes", {}):
                continue
            pos = _accessor(doc, binary, path, prim["attributes"]["POSITION"], cache)
            pos = pos @ world[:3, :3].T + world[:3, 3]
            if "indices" in prim:
                idx = _accessor(doc, binary, path, prim["indices"], cache).astype(np.int64).reshape(-1)
            else:
                idx = np.arange(len(pos), dtype=np.int64)
            tri = idx[: len(idx) // 3 * 3].reshape(-1, 3)
            if np.linalg.det(world[:3, :3]) < 0:  # a mirroring node flips the winding
                tri = tri[:, [0, 2, 1]]
            if "TEXCOORD_0" in prim["attributes"]:
                uv = _accessor(doc, binary, path, prim["attributes"]["TEXCOORD_0"], cache)[:, :2]
                transform = _uv_transform(doc, prim.get("material"))
                if transform is not None:
                    uv = uv @ transform[0].T + transform[1]
                any_uv = True
            else:
                uv = np.zeros((len(pos), 2))  # a primitive without coordinates (untextured part)
            points.append(pos)
            uvs.append(uv)
            faces.append(tri + offset)
            materials.append(np.full(len(tri), prim.get("material", -1), dtype=np.int32))
            offset += len(pos)
    if not faces:
        raise ValueError("the file has no triangles")
    tri = np.vstack(faces)
    mesh = pv.PolyData(np.vstack(points), np.hstack([np.full((len(tri), 1), 3), tri]).astype(np.int64))
    if any_uv:
        mesh.active_texture_coordinates = np.vstack(uvs)
    mesh.cell_data["material_id"] = np.concatenate(materials)
    return mesh
