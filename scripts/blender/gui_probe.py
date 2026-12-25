"""Record actual graphics context from inside a running interactive Blender window."""
import json
import os
import re
import sys
from pathlib import Path

import bpy
import gpu


def check():
    if not bpy.context.window_manager.windows:
        return 0.5
    version = gpu.platform.version_get()
    match = re.search(r"(\d+)\.(\d+)", version)
    backend = gpu.platform.backend_type_get()
    renderer = gpu.platform.renderer_get()
    supported = backend == "OPENGL" and match and tuple(map(int, match.groups())) >= (4, 3)
    result = dict(blender=bpy.app.version_string, backend=backend, renderer=renderer,
                  version=version, vendor=gpu.platform.vendor_get(), pid=os.getpid(),
                  opengl_43=bool(supported), llvmpipe="llvmpipe" in renderer.lower())
    path = Path(sys.argv[sys.argv.index("--") + 1])
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    temp.write_text(json.dumps(result, indent=2), encoding="utf-8")
    temp.replace(path)
    print("KOCHENG_GL", json.dumps(result), flush=True)
    if "--close-after-probe" in sys.argv[sys.argv.index("--") + 2:]:
        bpy.ops.wm.quit_blender()
    return None


if bpy.app.background:
    raise RuntimeError("This test requires a real GUI context")
if "--close-after-probe" in sys.argv:
    # A bounded compatibility check may exit before the first expensive viewport draw.
    if check() is not None:
        bpy.app.timers.register(check, first_interval=0.5)
else:
    bpy.app.timers.register(check, first_interval=2.0)
