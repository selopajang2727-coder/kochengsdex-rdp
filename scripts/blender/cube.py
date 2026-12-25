"""Run inside Blender 5.3. Write a new CPU-rendered project to an empty output directory."""
import json
import struct
import sys
from pathlib import Path

import bpy
from mathutils import Vector

if bpy.app.version[:2] != (5, 3):
    raise RuntimeError(f"Expected Blender 5.3, got {bpy.app.version_string}")
output = Path(sys.argv[sys.argv.index("--") + 1]).resolve()
output.mkdir(parents=True, exist_ok=True)
blend = output / "cube.blend"
png = output / "cube.png"
if any(p.exists() for p in (blend, png, output / "result.json")):
    raise FileExistsError("Choose a fresh output directory")

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 4
scene.cycles.use_denoising = False
scene.render.threads_mode = "FIXED"
scene.render.threads = 1
scene.render.resolution_x = 160
scene.render.resolution_y = 128
scene.render.resolution_percentage = 100
scene.render.image_settings.file_format = "PNG"
scene.render.filepath = "//cube.png"
scene.frame_end = 48
scene.world = bpy.data.worlds.new("Studio")
scene.world.color = (0.06, 0.07, 0.10)
bpy.ops.mesh.primitive_cube_add()
cube = bpy.context.object
material = bpy.data.materials.new("Kocheng Blue")
material.diffuse_color = (0.02, 0.36, 0.85, 1.0)
cube.data.materials.append(material)
bevel = cube.modifiers.new("Edges", "BEVEL")
bevel.width, bevel.segments = 0.08, 3
for frame, angle in ((1, 0.0), (48, 3.141593)):
    cube.rotation_euler.z = angle
    cube.keyframe_insert(data_path="rotation_euler", frame=frame)
scene.frame_set(1)
bpy.ops.mesh.primitive_plane_add(size=40, location=(0, 0, -1.01))


def aim(obj):
    obj.rotation_euler = (Vector((0, 0, 0)) - obj.location).to_track_quat('-Z', 'Y').to_euler()


bpy.ops.object.camera_add(location=(4.6, -5.6, 3.7))
scene.camera = bpy.context.object
aim(scene.camera)
bpy.ops.object.light_add(type="AREA", location=(-2, -4, 6))
lamp = bpy.context.object
lamp.data.energy = 850
lamp.data.size = 4
aim(lamp)
if "FINISHED" not in bpy.ops.wm.save_as_mainfile(filepath=str(blend)):
    raise RuntimeError("Saving the project failed")
# Re-open the saved file: render the serialized scene, not the in-memory original.
bpy.ops.wm.open_mainfile(filepath=str(blend), load_ui=False)
scene = bpy.context.scene
if not scene.objects["Cube"].animation_data or scene.cycles.device != "CPU" or scene.render.engine != "CYCLES":
    raise RuntimeError("Incomplete saved project")
if "FINISHED" not in bpy.ops.render.render(write_still=True):
    raise RuntimeError("Cycles failed")
header = png.read_bytes()[:24]
if header[:8] != b"\x89PNG\r\n\x1a\n" or struct.unpack(">II", header[16:24]) != (160, 128):
    raise RuntimeError("Invalid PNG")
image = bpy.data.images.load(str(png), check_existing=False)
values = image.pixels[:][::4]
if not values or max(values) - min(values) < 0.01:
    raise RuntimeError("Uniform or empty render")
result = dict(version=bpy.app.version_string, engine=scene.render.engine, device=scene.cycles.device,
              blend=str(blend), png=str(png), blend_bytes=blend.stat().st_size, png_bytes=png.stat().st_size,
              frames=scene.frame_end, resolution=list(image.size))
(output / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
print("KOCHENG_RENDER", json.dumps(result), flush=True)
