"""Per-user Blender 5.3 launcher. No changes to Windows graphics drivers or PATH."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile

TOOLS = Path(__file__).resolve().parent
ROOT = Path(os.getenv('LOCALAPPDATA') or Path.home() / '.local') / 'Kochengsdex' / 'Blender'
VERSION = '5.3.1'
MESA = '26.3.2'
DIST = f'blender-{VERSION}-windows-x64'
URL = f'https://download.blender.org/release/Blender5.3/{DIST}.zip'
BLENDER_HASH = '7545c1e6e505297e8ba63d2cd6939daeba6c90c91946a8f6b7ef741e334b8005'
EXE_HASH = 'ec3f3c8b219a91de7bd6afe48d2e5dd46ce2b4e39d057b9ce6a39ba6a2df6820'
MESA_URL = f'https://github.com/pal1000/mesa-dist-win/releases/download/{MESA}/mesa3d-{MESA}-release-msvc.7z'
MESA_HASH = 'c84f03ab5732298821e9d72c9d459f5301a1f1a98ce9a195f0e5fabfc8056d08'
DLL = {
    'opengl32.dll': '3dee2306041540295002b30bb483ef6f48e34560426ce4d0eb56775e7c81fb87',
    'libgallium_wgl.dll': '147042aa7180b59697a026632c6e69f0a041a74d041a68332d281f787435f4cf',
}
PORTABLE = ROOT / f'{VERSION}-mesa-{MESA}'


def report(name, obj):
    dest = ROOT / name
    tmp = dest.with_suffix(f'.{uuid.uuid4().hex}.tmp')
    tmp.write_text(json.dumps(obj, indent=2), encoding='utf-8')
    tmp.replace(dest)


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def check_file(path, expected):
    if digest(path) != expected:
        raise ValueError(f'SHA-256 mismatch: {path.name}')


def check_pe(path):
    with path.open('rb') as f:
        if f.read(2) != b'MZ':
            raise ValueError(f'Not a Windows executable: {path.name}')
        f.seek(60)
        f.seek(struct.unpack('<I', f.read(4))[0])
        if f.read(6) != b'PE\0\0\x64\x86':
            raise ValueError(f'Expected Windows AMD64: {path.name}')


def check_blender(exe):
    if os.name == 'nt':
        check_pe(exe)
    proc = subprocess.run([str(exe), '--version'], timeout=30, text=True, capture_output=True, check=True)
    line = proc.stdout.splitlines()[0]
    if not line.startswith('Blender 5.3.'):
        raise RuntimeError(f'Blender 5.3 required, found {line}')
    return line


def download(url, target, sha):
    curl = Path(os.environ['SystemRoot']) / 'System32/curl.exe'
    subprocess.run([str(curl), '-q', '-fLsS', '--proto', '=https', '--proto-redir', '=https',
                    '--connect-timeout', '15', '--retry', '1', '--max-time', '240',
                    '--output', str(target), url], timeout=320, check=True)
    check_file(target, sha)


@contextlib.contextmanager
def install_lock():
    import msvcrt
    with (ROOT / 'prepare.lock').open('a+b') as lock:
        lock.seek(0)
        deadline = time.monotonic() + 660
        while True:
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Blender installation is busy. Check prepare.log.')
                time.sleep(1)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def find_native():
    installed = Path(os.environ['ProgramFiles']) / 'Blender Foundation/Blender 5.3/blender.exe'
    if installed.is_file():
        try:
            check_blender(installed)
            return installed
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f'Native Blender unavailable: {exc}', file=sys.stderr)
    return None


def install_blender(work, native):
    if shutil.disk_usage(work).free < 2 * 1024**3:
        raise OSError('At least 2 GiB of free space is required for portable Blender')
    unpacked = work / DIST
    if native and digest(native) == EXE_HASH:
        # Keep any existing graphics override out of the private software installation.
        shutil.copytree(native.parent, unpacked, ignore=shutil.ignore_patterns(*DLL, 'portable'))
    else:
        archive = work / 'blender.zip'
        download(URL, archive, BLENDER_HASH)
        with zipfile.ZipFile(archive) as source:
            source.extractall(work)
    check_file(unpacked / 'blender.exe', EXE_HASH)
    check_blender(unpacked / 'blender.exe')
    unpacked.rename(PORTABLE)


def mesa_ready():
    return all((PORTABLE / name).is_file() and digest(PORTABLE / name) == sha for name, sha in DLL.items())


def install_mesa(work):
    seven = Path(os.environ['ProgramFiles']) / '7-Zip/7z.exe'
    if not seven.is_file():
        raise FileNotFoundError('7-Zip x64 required for Mesa; CPU mode remains available')
    archive = work / 'mesa.7z'
    download(MESA_URL, archive, MESA_HASH)
    subprocess.run([str(seven), 'e', '-y', '-mmt=2', f'-o{work}', str(archive),
                    *[f'x64\\{name}' for name in DLL]], check=True, timeout=100, stdout=subprocess.DEVNULL)
    for name, sha in DLL.items():
        check_pe(work / name)
        check_file(work / name, sha)
    # Publish the loader last, after its dependency has been verified.
    for name in reversed(DLL):
        (work / name).replace(PORTABLE / name)


def provision(want_gui):
    with install_lock():
        exe = PORTABLE / 'blender.exe'
        native = find_native()
        if native and not want_gui:
            return native, False
        with tempfile.TemporaryDirectory(dir=ROOT, prefix='stage-') as td:
            work = Path(td)
            if not exe.exists():
                try:
                    install_blender(work, native)
                except Exception:
                    if not native:
                        raise
                    print('Portable setup failed. Using installed Blender for CPU mode.', file=sys.stderr)
                    return native, False
            check_file(exe, EXE_HASH)
            # A partial download must never become an application DLL.
            for name, sha in DLL.items():
                if (PORTABLE / name).exists():
                    check_file(PORTABLE / name, sha)
            if want_gui and not mesa_ready():
                try:
                    install_mesa(work)
                except Exception as exc:
                    print(f'Mesa unavailable: {exc}', file=sys.stderr)
            return exe, mesa_ready()


def child_env():
    return dict(os.environ, GALLIUM_DRIVER='llvmpipe', LIBGL_ALWAYS_SOFTWARE='1', LP_NUM_THREADS='2')


def background(exe, script, args, timeout=180):
    cmd = [str(exe), '--background', '--factory-startup', '--disable-autoexec', '--threads', '1',
           '--python-exit-code', '4', '--python', str(script), '--', *args]
    subprocess.run(cmd, env=child_env(), timeout=timeout, check=True, stdout=sys.stderr)


def smoke(exe):
    folder = ROOT / 'tests' / uuid.uuid4().hex
    background(exe, TOOLS / 'cube.py', [str(folder)])
    result = json.loads((folder / 'result.json').read_text(encoding='utf-8'))
    if result['device'] != 'CPU' or not all((folder / name).stat().st_size > 0 for name in ('cube.blend', 'cube.png')):
        raise RuntimeError('CPU output validation failed')
    report('cpu.json', result)
    return result


def launch(exe):
    probe = ROOT / 'gui.json'
    probe.unlink(missing_ok=True)
    proc = subprocess.Popen([str(exe), '--online-mode', '--disable-autoexec', '--gpu-backend', 'opengl',
                             '--python', str(TOOLS / 'gui_probe.py'), '--', str(probe)], env=child_env())
    for _ in range(120):
        if proc.poll() is not None:
            raise RuntimeError(f'GUI exited before verification: {proc.returncode}')
        if probe.exists():
            result = json.loads(probe.read_text(encoding='utf-8'))
            if result['pid'] == proc.pid and result['opengl_43'] and result['llvmpipe']:
                return result
            raise RuntimeError(f'Unverified graphics backend: {result}')
        time.sleep(0.5)
    raise TimeoutError('No GUI confirmation within 60s. Check Blender dialogs and gui.json.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['prepare', 'gui', 'test', 'run', 'status'])
    parser.add_argument('--blender', type=Path, help='Use an existing binary for an explicit CPU test or script')
    parser.add_argument('--script', type=Path)
    parser.add_argument('--args', nargs=argparse.REMAINDER, default=[])
    opt = parser.parse_args()
    ROOT.mkdir(parents=True, exist_ok=True)
    if opt.mode == 'status':
        return {f.stem: json.loads(f.read_text(encoding='utf-8')) for f in ROOT.glob('*.json')}
    if opt.blender and opt.mode in ('test', 'run'):
        exe, mesa = opt.blender.resolve(strict=True), False
    elif os.name == 'nt':
        exe, mesa = provision(opt.mode in ('prepare', 'gui'))
    else:
        parser.error('Automatic setup requires Windows. For CPU testing specify --blender.')
    version = check_blender(exe)
    if opt.mode == 'prepare' and (ROOT / 'setup.json').is_file():
        try:
            last = json.loads((ROOT / 'setup.json').read_text(encoding='utf-8'))
            if (last['version'] == version and last['executable'] == str(exe) and
                    last['mesa_files_verified'] == mesa and
                    all(Path(last['cpu'][item]).stat().st_size == last['cpu'][item + '_bytes']
                        for item in ('blend', 'png'))):
                return last
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if opt.mode == 'run':
        if not opt.script or not opt.script.is_file():
            parser.error('Use --script with your own trusted Python file')
        background(exe, opt.script.resolve(), opt.args, timeout=1800)
        return {'completed': True, 'version': version}
    if opt.mode == 'gui' and mesa:
        try:
            return launch(exe)
        except (RuntimeError, OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
    result = {'version': version, 'executable': str(exe), 'mesa_files_verified': mesa, 'cpu': smoke(exe)}
    if opt.mode == 'gui':
        result['fallback'] = 'CPU test only; GUI not confirmed'
    if opt.mode == 'prepare':
        report('setup.json', result)
    return result


if __name__ == '__main__':
    if sys.argv[1:2] == ['prepare']:
        ROOT.mkdir(parents=True, exist_ok=True)
        with (ROOT / 'prepare.log').open('w', encoding='utf-8') as log:
            with contextlib.redirect_stderr(log):
                try:
                    print(json.dumps(main()), file=log)
                except Exception:
                    import traceback
                    traceback.print_exc()
                    sys.exit(1)
    else:
        try:
            result = main()
        except Exception as exc:
            report('last_error.json', {'error': str(exc), 'time': time.time()})
            raise
        if sys.argv[1:2] != ['status']:
            (ROOT / 'last_error.json').unlink(missing_ok=True)
            report('last_run.json', result)
        print(json.dumps(result))
