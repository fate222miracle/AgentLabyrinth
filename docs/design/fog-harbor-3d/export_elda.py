"""Export Elda V6 with web-compatible eyes, an Idle clip and separate walking boots."""
from math import radians
from pathlib import Path
import sys

import bpy

out = Path(sys.argv[sys.argv.index("--") + 1])


def clip_at_lid(corners, axis):
    # At rest the V6 driver admits the inner 76% of both eyelid distances.
    edge = 0.76
    result = []
    previous = corners[-1]
    for current in corners:
        start, end = previous[2][axis], current[2][axis]
        if (start < edge) != (end < edge):
            weight = (edge - start) / (end - start)
            result.append(tuple(a.lerp(b, weight) for a, b in zip(previous, current, strict=True)))
        if end < edge:
            result.append(current)
        previous = current
    return result


def bake_open_eye(obj):
    """Convert the procedural aperture into a clipped mesh with the original painted UVs."""
    mesh = obj.data
    artwork = mesh.uv_layers[0].data
    opening = mesh.uv_layers["Opening"].data
    vertices, faces, face_uvs = [], [], []
    indices = {}
    for polygon in mesh.polygons:
        corners = [
            (mesh.vertices[mesh.loops[i].vertex_index].co.copy(), artwork[i].uv.copy(),
             opening[i].uv.copy())
            for i in polygon.loop_indices
        ]
        for axis in (0, 1):
            if corners:
                corners = clip_at_lid(corners, axis)
        face, uvs = [], []
        for point, uv, _ in corners:
            key = tuple(round(v, 7) for v in point)
            if key not in indices:
                indices[key] = len(vertices)
                vertices.append(point)
            vertex = indices[key]
            if vertex not in face:
                face.append(vertex)
                uvs.append(uv)
        if len(face) >= 3:
            faces.append(face)
            face_uvs.append(uvs)
    assert faces, obj.name
    baked = bpy.data.meshes.new(mesh.name + " | web aperture")
    baked.from_pydata(vertices, [], faces)
    baked.materials.append(mesh.materials[0])
    uvmap = baked.uv_layers.new(name=mesh.uv_layers[0].name)
    for polygon, uvs in zip(baked.polygons, face_uvs, strict=True):
        polygon.use_smooth = True
        for i, uv in zip(polygon.loop_indices, uvs, strict=True):
            uvmap.data[i].uv = uv
    obj.data = baked


def pivot(name, height, parent=None):
    joint = bpy.data.objects.new(name, None)
    bpy.context.scene.collection.objects.link(joint)
    joint.parent = parent
    joint.location.z = height
    joint.select_set(True)
    return joint


def add_idle(torso_parts, head_parts):
    # Ground contact is fixed: footwear sits outside both animated pivots.
    torso = pivot("Elda_IdleTorso", 0.48)
    head = pivot("Elda_IdleHead", 1.35, torso)
    bpy.context.view_layer.update()
    for joint, parts in ((torso, torso_parts), (head, head_parts)):
        for part in parts:
            world = part.matrix_world.copy()
            part.parent = joint
            part.matrix_world = world

    # A breath, a small glance across the quay, then settle back to the opening pose.
    for frame, shift, breath, lean, turn, tilt in (
        (1, 0, 0, 0, 0, 0),
        (24, -0.028, 0.018, -1.2, -3.0, -1.5),
        (47, -0.052, 0.004, -1.8, -7.0, 1.5),
        (69, 0.032, -0.014, 1.3, 2.5, 2.3),
        (97, 0, 0, 0, 0, 0),
    ):
        torso.location.x = shift
        torso.scale.z = 1 + breath
        torso.rotation_euler.y = radians(lean)
        head.rotation_euler = (radians(tilt), 0, radians(turn))
        for joint, channels in (
            (torso, ("location", "scale", "rotation_euler")),
            (head, ("rotation_euler",)),
        ):
            for channel in channels:
                joint.keyframe_insert(data_path=channel, frame=frame)
    scene = bpy.context.scene
    scene.render.fps = 24
    scene.render.fps_base = 1
    scene.frame_start, scene.frame_end = 1, 97
    scene.frame_set(1)


figure = [o for c in bpy.data.collections if c.name.startswith(("01 |","02 |","03 |","04 |"))
          for o in c.objects if o.type in {"MESH","CURVE"} and not o.hide_render]
assert any(o.name.startswith("Boot ") for o in figure)
bpy.ops.object.select_all(action='DESELECT')
for ob in figure:
    if ob.type == "MESH" and "Opening" in ob.data.uv_layers:
        bake_open_eye(ob)
    for mod in ob.modifiers:
        if mod.type=='SUBSURF':
            mod.levels=min(1,mod.levels);mod.render_levels=mod.levels
    ob.select_set(True)
materials = {mat for ob in figure for mat in ob.data.materials if mat and mat.use_nodes}
for mat in materials:
    nodes = mat.node_tree
    bs = nodes.nodes.get("Principled BSDF")
    if bs is None:
        continue
    if nodes.nodes.get("Lid opening"):
        nodes.links.remove(bs.inputs["Alpha"].links[0])
        bs.inputs["Alpha"].default_value = 1
    for key in ("Base Color", "Emission Strength"):
        socket = bs.inputs[key]
        if socket.is_linked and socket.links[0].from_node.type != "TEX_IMAGE":
            nodes.links.remove(socket.links[0])
            socket.default_value = mat.diffuse_color if key == "Base Color" else 0
head_parts = [ob for ob in figure if any(
    c.name.startswith(("02 |", "03 |", "04 |")) for c in ob.users_collection
)]
torso_parts = [ob for ob in figure if ob not in head_parts and not ob.name.startswith("Boot ")]
add_idle(torso_parts, head_parts)
bpy.ops.export_scene.gltf(
    filepath=str(out),
    use_selection=True,
    export_animations=True,
    export_animation_mode="ACTIVE_ACTIONS",
    export_nla_strips_merged_animation_name="Idle",
    export_morph_animation=False,
    export_apply=True,
)
