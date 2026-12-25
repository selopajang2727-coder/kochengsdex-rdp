"""Optional stdio adapter for a local MCP client. No shell or free-form script tool."""
import json
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any

from mcp.server.fastmcp import FastMCP

server = FastMCP('Kocheng Blender')
launcher = Path(__file__).with_name('koch_blender.py')
busy = threading.Lock()


def call(mode: str) -> dict[str, Any]:
    command = [sys.executable, '-I', str(launcher), mode]
    if len(sys.argv) == 3 and sys.argv[1] == '--blender' and mode == 'test':
        command += ['--blender', sys.argv[2]]
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=1200)
    return json.loads(result.stdout)


@server.tool()
def blender_status() -> dict[str, Any]:
    """Read the latest local test reports, not a live session guarantee."""
    return call('status')


@server.tool()
def render_test_cube() -> dict[str, Any]:
    """Create a new sample .blend and a small Cycles CPU PNG on this computer."""
    if not busy.acquire(blocking=False):
        raise RuntimeError('A render is already running')
    try:
        return call('test')
    finally:
        busy.release()


if __name__ == '__main__':
    server.run(transport='stdio')
