"""Enable the installed Lab extension in this user's preferences only."""
import addon_utils
import bpy

name = 'bl_ext.user_default.mcp'
module = addon_utils.enable(name, default_set=True, persistent=True)
if not module:
    raise RuntimeError('Cannot load Blender Lab MCP')
prefs = bpy.context.preferences.addons[name].preferences
if prefs.host not in ('localhost', '127.0.0.1') or prefs.port != 9876:
    raise RuntimeError('Unexpected endpoint')
prefs.host = '127.0.0.1'
prefs.use_autostart = True
if 'FINISHED' not in bpy.ops.wm.save_userpref():
    raise RuntimeError('Cannot persist add-on preferences')
