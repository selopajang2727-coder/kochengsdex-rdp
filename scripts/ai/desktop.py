"""Runs under the limited desktop account, never under the Actions agent."""
import importlib.metadata as packages
import json
import os
from pathlib import Path
import platform
import re
import shutil
import site
import socket
import sysconfig
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import checks
import koch_blender as graphics

CLIENT = Path(r'C:\blender-mcp-client')
SERVER = CLIENT / 'blender_mcp_server.py'
LAB = graphics.ROOT / 'lab'
PYTHON = str(Path(sys.executable).resolve())
BASE = graphics.ROOT.parent / 'AI'
BIN = BASE / 'bin'
REPORT = Path(sys.argv[1])
state = {'versions': {}, 'stage': 'runtime', 'attempt': int(sys.argv[2])}
reason = 'runtime'


def step(code):
    global reason
    reason = code
    print(time.strftime('%FT%T'), state['stage'], code, flush=True)


def publish(**fields):
    state.update(fields)
    tmp = REPORT.with_suffix('.tmp')
    tmp.write_text(json.dumps(state), encoding='utf-8')
    tmp.replace(REPORT)


def run(*args, timeout=120, check=True):
    proc = subprocess.run([str(a) for a in args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding='utf-8', errors='replace', timeout=timeout)
    if check and proc.returncode:
        print('Exit code:', proc.returncode)
        for category, pattern in [('disk', 'no space left|disk full|not enough space'),
                                  ('network', 'could not resolve|name resolution|connection timed out|ENOTFOUND')]:
            if re.search(pattern, proc.stderr, re.I):
                step(category)
                break
        raise RuntimeError(Path(args[0]).name)
    return proc.stdout.strip() if proc.returncode == 0 else ''


def version(text):
    match = re.search(r'\d+\.\d+\.\d+(?:\.\d+)?\b', text.lstrip('v'))
    if not match:
        raise ValueError('No version')
    return match.group()


def pip_install(*requirements):
    step('install')
    run(PYTHON, '-m', 'pip', 'install', '--disable-pip-version-check', '--no-cache-dir', '--user',
        '--index-url', 'https://pypi.org/simple', *requirements, timeout=720)
    site.addsitedir(site.getusersitepackages())


def installed(name):
    try:
        return packages.version(name)
    except packages.PackageNotFoundError:
        return ''


def repository(path, url, revision):
    step('source')
    def git(*args):
        return run('git', '-c', 'safe.directory=' + path.as_posix(), '-c', 'core.autocrlf=false', '-C', path, *args)
    if not (path / '.git').exists():
        path.mkdir(parents=True, exist_ok=True)
        if any(path.iterdir()):
            raise RuntimeError('Unmanaged checkout')
        with tempfile.TemporaryDirectory(dir=path) as work:
            checkout = Path(work) / 'source'
            run('git', '-c', 'core.autocrlf=false', 'clone', '--no-checkout', url, checkout, timeout=240)
            run('git', '-c', 'core.autocrlf=false', '-C', checkout, 'checkout', '--detach', revision)
            for item in checkout.iterdir():
                item.rename(path / item.name)
    if git('remote', 'get-url', 'origin') != url or git('status', '--porcelain'):
        raise RuntimeError('Not a clean managed checkout')
    if git('rev-parse', 'HEAD') != revision:
        git('fetch', '--no-tags', 'origin', revision)
        git('merge', '--ff-only', revision)
    if git('rev-parse', 'HEAD') != revision:
        raise RuntimeError('Revision mismatch')


def install_addon():
    repository(CLIENT, 'https://github.com/vinhelysia/blender-mcp.git', 'a23c7fc4ca0a62ee09f3ee1f0edc0cb11191ceb2')
    graphics.check_file(SERVER, '9da83732d91514bdb61a1ad0583f50ec6a3d1eaec58b74451f880d767daeb57d')
    repository(LAB, 'https://projects.blender.org/lab/blender_mcp.git', 'dbbf836ad4b1025f14a2b3b504c43903f39e0b04')
    src = LAB / 'addon/blender_mcp_addon'
    dest = Path(os.environ['APPDATA']) / 'Blender Foundation/Blender/5.3/extensions/user_default/mcp'
    step('addon')
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as work:
            shutil.copytree(src, Path(work) / 'mcp').rename(dest)
    step('conflict')
    for item in src.iterdir():
        if item.is_file():
            graphics.check_file(dest / item.name, graphics.digest(item))
    return tomllib.loads((dest / 'blender_manifest.toml').read_text())['version']


def user_environment():
    import winreg
    scripts = Path(sysconfig.get_path('scripts', 'nt_user'))
    BIN.mkdir(parents=True, exist_ok=True)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
        try:
            path = winreg.QueryValueEx(key, 'Path')[0]
        except FileNotFoundError:
            path = ''
        for folder in (scripts, BIN):
            if str(folder).lower() not in path.lower().split(';'):
                path = str(folder) + ';' + path
        winreg.SetValueEx(key, 'Path', 0, winreg.REG_EXPAND_SZ, path)
        os.environ['PATH'] = str(BIN) + ';' + str(scripts) + ';' + os.environ['PATH']
        try:
            existing = winreg.QueryValueEx(key, 'BLENDER_BINARY')[0]
        except FileNotFoundError:
            existing = None
        if not existing:
            winreg.SetValueEx(key, 'BLENDER_BINARY', 0, winreg.REG_SZ, str(graphics.PORTABLE / 'blender.exe'))


def cli(*args, check=True):
    return run('cmd.exe', '/d', '/c', *args, check=check)


def configure():
    step('codex')
    command = [PYTHON, str(SERVER)]
    raw = cli('codex', 'mcp', 'get', 'blender', '--json', check=False)
    if not raw:
        config = Path(os.getenv('CODEX_HOME', Path.home() / '.codex')) / 'config.toml'
        if config.exists() and 'blender' in tomllib.loads(config.read_text(encoding='utf-8-sig')).get('mcp_servers', {}):
            step('conflict')
            raise ValueError('Codex entry')
        cli('codex', 'mcp', 'add', 'blender', '--', *command)
        raw = cli('codex', 'mcp', 'get', 'blender', '--json')
    entry = json.loads(raw)
    transport = entry['transport']
    if not entry['enabled'] or [transport['command'], *transport['args']] != command:
        step('conflict')
        raise ValueError('Codex command')
    step('opencode')
    def listing():
        return re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', cli('opencode', 'mcp', 'list'))
    import json5
    config_dir = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'opencode'

    def configured():
        for filename in ('opencode.jsonc', 'opencode.json', 'config.json'):
            path = config_dir / filename
            if not path.exists():
                continue
            mcp = json5.loads(path.read_text(encoding='utf-8-sig')).get('mcp', {})
            item = mcp.get('servers', {}).get('blender', mcp.get('blender'))
            if item is not None:
                if item.get('type') != 'local' or item.get('command') != command or item.get('disabled'):
                    step('conflict')
                    raise ValueError('Existing OpenCode entry')
                return True
        return False

    if not configured():
        cli('opencode', 'mcp', 'add', 'blender', '--global', '--', *command)
    if not configured():
        raise RuntimeError('OpenCode did not persist server')
    for _ in range(15):
        if re.search(r'\bblender\s+connected\b', listing(), re.I):
            break
        time.sleep(2)
    else:
        raise ValueError('OpenCode connection')
    cli('opencode', 'service', 'stop', check=False)
    return installed('mcp')


def main():
    os.environ['PATH'] = (HERE / 'machine-path.txt').read_text(encoding='utf-8') + ';' + os.environ['PATH']
    user_environment()
    step('network')
    if not (BASE / 'all.ok').exists():
        for host in ('github.com', 'pypi.org', 'projects.blender.org', 'registry.npmjs.org'):
            with socket.create_connection((host, 443), 12):
                pass
    step('disk')
    minimum = 4 if graphics.PORTABLE.exists() else 7
    if graphics.PORTABLE.exists() and (BASE / 'all.ok').exists() and shutil.which('opencode'):
        minimum = 1
    if shutil.disk_usage(BASE).free < minimum * 1024**3:
        raise OSError('Disk')
    step('runtime')
    if Path(cli('python', '-c', 'import sys;print(sys.executable)')).resolve() != Path(PYTHON):
        raise RuntimeError('Python PATH mismatch')
    versions = state['versions']
    for name in ('node', 'npm'):
        versions[name] = version(cli(name, '--version'))
        print(name, versions[name])
    versions['runtime'] = platform.python_version()
    publish(stage='blender')
    step('install')
    graphics.ROOT.mkdir(parents=True, exist_ok=True)
    exe, mesa = graphics.provision(True)
    step('mesa')
    if not mesa:
        raise RuntimeError('Missing verified graphics libraries')
    step('version')
    versions['blender'] = version(graphics.check_blender(exe))
    publish(stage='codex')
    versions['codex'] = version(cli('codex', '--version'))
    publish(stage='bridge')
    addon_version = install_addon()
    if not installed('mcp').startswith('1.') or not installed('json5'):
        pip_install('mcp>=1.30.0,<2', 'json5>=0.17.3,<1')
    publish(stage='markitdown')
    step('install')
    required = ('markitdown', 'reportlab', 'python-docx', 'python-pptx', 'openpyxl')
    if not ((BASE / 'all.ok').exists() and all(map(installed, required)) and shutil.which('markitdown')):
        pip_install('markitdown[all]>=0.1.10,<0.2', 'python-docx>=1.2.0,<2', 'reportlab>=5.2.0,<6')
    run(PYTHON, '-m', 'pip', 'check')
    try:
        checks.documents(step)
    except Exception:
        (BASE / 'all.ok').unlink(missing_ok=True)
        raise
    (BASE / 'all.ok').touch()
    versions['markitdown'] = installed('markitdown')
    publish(stage='opencode')
    step('install')
    managed = (BIN / 'opencode.cmd').is_file()
    if not shutil.which('opencode') or (managed and not cli('opencode', '--version', check=False)):
        with tempfile.TemporaryDirectory() as cache:
            run('npm.cmd', 'install', '-g', '--prefix', BIN, '--cache', cache, '--no-audit', '--no-fund',
                '--registry=https://registry.npmjs.org/', '--allow-scripts=@opencode/cli', '@opencode/cli@2.6.7', timeout=600)
    step('version')
    versions['opencode'] = version(cli('opencode', '--version'))
    if not versions['opencode'].startswith('2.'):
        raise RuntimeError('OpenCode V2 required')
    publish(stage='bridge')
    checks.blender(exe, SERVER, step)
    versions['bridge'] = addon_version
    publish(stage='config')
    versions['config'] = configure()
    publish(done=True)


if __name__ == '__main__':
    BASE.mkdir(parents=True, exist_ok=True)
    os.chdir(BASE)
    os.environ['PYTHONUTF8'] = '1'
    with (BASE / 'installation.log').open('a', encoding='utf-8') as log:
        sys.stdout = sys.stderr = log
        try:
            main()
        except Exception as exc:
            traceback.print_tb(exc.__traceback__, file=log)
            print(type(exc).__name__)
            publish(error='timeout' if isinstance(exc, subprocess.TimeoutExpired) else reason)
            sys.exit(1)
