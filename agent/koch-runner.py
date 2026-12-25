#!/usr/bin/env python3
"""Kocheng Runner — agen bot di dalam RDP Windows (stdlib saja).

Berkomunikasi keluar ke panel Kochengsdex (HTTPS polling + event
batch), menjalankan SATU project bot Node.js/Python dari direktori
project, dan hanya menerima perintah allowlist deploy/start/stop/
restart. Tidak ada endpoint shell arbitrer dan tidak ada file manager.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

AGENT_VERSION = "1.23.0"
# FFmpeg global sesi RDP (build Windows Gyan Doshi essentials, terpin
# versi + SHA256). Instalasi utama dilakukan setup.ps1 ke direktori
# mesin ini sebelum runner distart; konstanta di sini adalah jalur
# self-heal bila langkah setup.ps1 gagal (unduhan terputus): runner
# memasang build yang sama persis, sekali per proses runner, hanya
# bila ffmpeg/ffprobe tidak ditemukan sama sekali dari PATH anak.
# Nilai pin WAJIB sama dengan $Ffmpeg* di scripts/setup.ps1 (dijaga
# test test_ffmpeg_pin_matches_runner_constants).
FFMPEG_VERSION = "9.1"
FFMPEG_ZIP_URL = "https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip"
FFMPEG_ZIP_SHA256 = "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"
FFMPEG_BIN_DIR = Path(r"C:\Program Files\Kochengsdex\ffmpeg\bin")
# Arsip dependency di atas ambang ini diunggah bertahap (chunk) agar tidak
# bergantung pada satu request HTTP panjang yang mudah diputus proxy/server.
DEPS_UPLOAD_CHUNK_THRESHOLD_BYTES = 16 * 1024 * 1024
DEPS_UPLOAD_CHUNK_SIZE_BYTES = 8 * 1024 * 1024
# Default Runner bila config project tidak membawa versi (auto): Python
# 3.11 dari toolcache (wheel cp311 paling luas; aiohttp 3.8.x tidak punya
# wheel 3.12+). Panel mematerialisasi default yang sama untuk project
# baru — konstanta ini hanya fallback untuk project lama berversi NULL.
RUNNER_DEFAULT_PYTHON_VERSION = "3.11"
PYTHON_VERSION_CHOICES = {"3.11", "3.12", "3.13", "3.14"}
NODE_ENTRY_CANDIDATES = ("index.js", "server.js", "app.js", "main.js", "bot.js")
PYTHON_ENTRY_CANDIDATES = ("main.py", "app.py", "bot.py", "run.py")


_DETECT_SKIP_DIRS = {"node_modules", ".venv", ".git", "__pycache__"}


def _walk_candidate_dirs(project_dir: Path, max_depth: int = 3):
    """Yield (dir, depth) dalam project sampai kedalaman terbatas."""
    if not project_dir.is_dir():
        return
    queue: list[tuple[Path, int]] = [(project_dir, 0)]
    seen: set[Path] = set()
    while queue:
        current, depth = queue.pop(0)
        try:
            resolved = current.resolve()
        except OSError:
            resolved = current
        if resolved in seen:
            continue
        seen.add(resolved)
        yield current, depth
        if depth >= max_depth:
            continue
        try:
            children = sorted(current.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            # Folder tersembunyi biasa ikut dicari (entry bisa di dalamnya),
            # kecuali daftar skip dan folder staging restore dependency.
            if (
                child.is_dir()
                and child.name not in _DETECT_SKIP_DIRS
                and not _is_staging_dir_name(child.name)
            ):
                queue.append((child, depth + 1))


def _find_python_files(project_dir: Path, max_depth: int = 3, limit: int = 10) -> list[str]:
    found: list[str] = []
    for directory, _depth in _walk_candidate_dirs(project_dir, max_depth):
        try:
            for path in sorted(directory.glob("*.py"), key=lambda p: p.name.lower()):
                found.append(str(path.relative_to(project_dir)))
                if len(found) >= limit:
                    return found
        except OSError:
            continue
    return found


def detect_entry(project_dir: Path, runtime_cfg: str, entry_cfg: str | None) -> tuple[str, Path] | tuple[None, None]:
    """Tentukan (runtime, entry_abs) dari isi project; (None, None) bila tak ada.

    Urutan: entry eksplisit yang masih ada → deteksi root → pencarian
    bertingkat (kedalaman ≤3, melewati folder saudara apa pun) dengan
    prioritas deterministik (kedalaman, lalu urutan kandidat). Bila dua
    kandidat setara persis (kedalaman + prioritas sama di folder
    berbeda), deteksi dianggap ambigu dan mengembalikan None alih-alih
    menebak — pemanggil menampilkan kandidatnya kepada pengguna.
    Entry_point konfigurasi yang sudah tidak ada (project lama yang
    diganti) diabaikan demi deteksi otomatis baru.
    """
    result = _detect_entry_in(project_dir, runtime_cfg, entry_cfg)
    if result[1] is not None:
        return result
    if entry_cfg and project_dir.is_dir():
        # Entry terkonfigurasi basi (project lama): deteksi otomatis root.
        retry = _detect_entry_in(project_dir, runtime_cfg, None)
        if retry[1] is not None:
            return retry
        result = retry
    if not project_dir.is_dir():
        return result
    candidates: list[tuple[int, int, str, str, Path]] = []  # depth, priority, runtime, path-str, path
    seen_paths: set[Path] = set()
    for directory, depth in _walk_candidate_dirs(project_dir):
        if depth == 0:
            continue
        nested_runtime, nested_entry = _detect_entry_in(directory, runtime_cfg, None)
        if nested_entry is None or nested_entry in seen_paths:
            continue
        seen_paths.add(nested_entry)
        if nested_runtime == "node":
            priority = NODE_ENTRY_CANDIDATES.index(nested_entry.name) if nested_entry.name in NODE_ENTRY_CANDIDATES else 0
        elif nested_runtime == "python":
            priority = (
                PYTHON_ENTRY_CANDIDATES.index(nested_entry.name)
                if nested_entry.name in PYTHON_ENTRY_CANDIDATES
                else len(PYTHON_ENTRY_CANDIDATES)
            )
        else:
            continue
        candidates.append((depth, priority, str(nested_entry), nested_runtime, nested_entry))
    if not candidates:
        return result
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    top = candidates[0]
    if len(candidates) > 1 and candidates[1][0] == top[0] and candidates[1][1] == top[1]:
        return top[3], None  # ambigu: dua kandidat setara, jangan menebak
    return top[3], top[4]


def effective_project_dir(project_dir: Path, runtime_cfg: str, entry_cfg: str | None) -> Path:
    """Direktori aplikasi efektif: manifest terdekat di atas entry."""
    _runtime, entry = detect_entry(project_dir, runtime_cfg, entry_cfg)
    if entry is None:
        return project_dir
    current = entry.parent
    while True:
        if (
            (current / "package.json").is_file()
            or (current / "requirements.txt").is_file()
            or (current / "requirements-dev.txt").is_file()
            or (current / "pyproject.toml").is_file()
        ):
            return current
        if current == project_dir or project_dir not in current.parents:
            return entry.parent
        current = current.parent


def _detect_entry_in(
    project_dir: Path, runtime_cfg: str, entry_cfg: str | None
) -> tuple[str, Path] | tuple[None, None]:
    if not project_dir.is_dir():
        return None, None
    runtime = (runtime_cfg or "auto").strip().lower()
    has_package = (project_dir / "package.json").is_file()
    has_python = (project_dir / "requirements.txt").is_file() or any(project_dir.glob("*.py"))
    if runtime == "auto":
        runtime = "node" if has_package else "python" if has_python else None
    entry_rel = str(entry_cfg).replace("\\", "/").strip("/") if entry_cfg else None
    if runtime == "node":
        if entry_rel:
            entry = project_dir / entry_rel
            return runtime, entry if entry.is_file() else None
        main_entry = None
        pkg = project_dir / "package.json"
        if pkg.is_file():
            try:
                data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data.get("main"), str) and data["main"].strip():
                    main_entry = data["main"]
            except (ValueError, OSError):
                main_entry = None
        if main_entry:
            entry = project_dir / main_entry
            if entry.is_file():
                return runtime, entry
        for candidate in NODE_ENTRY_CANDIDATES:
            if (project_dir / candidate).is_file():
                return runtime, project_dir / candidate
        return runtime, None
    if runtime == "python":
        if entry_rel:
            entry = project_dir / entry_rel
            return runtime, entry if entry.is_file() else None
        for candidate in PYTHON_ENTRY_CANDIDATES:
            if (project_dir / candidate).is_file():
                return runtime, project_dir / candidate
        scripts = sorted(project_dir.glob("*.py"))
        # Fallback hanya bila tepat satu file .py: memilih file pertama
        # secara alfabetis di antara banyak modul adalah tebakan liar.
        return runtime, scripts[0] if len(scripts) == 1 else None
    return None, None


class PanelHttpError(RuntimeError):
    def __init__(self, status: int, message: str, payload: dict | None = None):
        super().__init__(message)
        self.status = status
        self.payload = payload if isinstance(payload, dict) else None


def _panel_http_error_message(prefix: str, exc: urllib.error.HTTPError) -> tuple[str, dict | None]:
    raw = ""
    try:
        raw = exc.read(8192).decode("utf-8", "replace").strip()
    except Exception:
        pass
    parsed = None
    if raw:
        try:
            candidate = json.loads(raw)
            if isinstance(candidate, dict):
                parsed = candidate
        except ValueError:
            parsed = None
    if parsed is not None:
        parts = []
        err = str(parsed.get("error") or "").strip()
        if err:
            parts.append(err[:500])
        for key in ("stage", "revision", "current"):
            value = parsed.get(key)
            if value not in (None, ""):
                parts.append(f"{key}={str(value)[:128]}")
        path = parsed.get("path")
        if path:
            parts.append(f"path={str(path)[:240]}")
        missing = parsed.get("missing")
        if isinstance(missing, list) and missing:
            shown = ", ".join(str(item)[:240] for item in missing[:5])
            count = parsed.get("missing_count")
            extra = ""
            if isinstance(count, int) and count > 5:
                extra = f" (+{count - 5} lainnya)"
            elif len(missing) > 5:
                extra = f" (+{len(missing) - 5} lainnya)"
            parts.append(f"missing={shown}{extra}")
        elif parsed.get("missing_count"):
            parts.append(f"missing_count={parsed['missing_count']}")
        detail = "; ".join(parts) if parts else " ".join(raw.split())[:500]
    else:
        detail = " ".join(raw.split())[:500]
    message = f"{prefix}: {detail}" if detail else prefix
    return message, parsed


def detect_package_manager(project_dir: Path) -> tuple[str, str | None]:
    """Pilih package manager dari lockfile yang tersedia."""
    for pm, lockfile in (
        ("pnpm", "pnpm-lock.yaml"),
        ("yarn", "yarn.lock"),
        ("npm", "npm-shrinkwrap.json"),
        ("npm", "package-lock.json"),
    ):
        if (project_dir / lockfile).is_file():
            return pm, lockfile
    return "npm", None


def package_start_script(project_dir: Path) -> str | None:
    pkg = project_dir / "package.json"
    if not pkg.is_file():
        return None
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
        script = (data.get("scripts") or {}).get("start")
        return script if isinstance(script, str) and script.strip() else None
    except (ValueError, OSError):
        return None


def package_named_script(project_dir: Path, name: str) -> str | None:
    pkg = project_dir / "package.json"
    if not pkg.is_file():
        return None
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
        script = (data.get("scripts") or {}).get(name)
        return script if isinstance(script, str) and script.strip() else None
    except (ValueError, OSError):
        return None


def parse_env_prefixed_command(script: str) -> tuple[dict[str, str], list[str]] | None:
    """Uraikan perintah start berprefiks env POSIX / cross-env.

    Contoh: "NODE_ENV=development node index.js" atau
    "cross-env NODE_ENV=production node server.js" →
    ({"NODE_ENV": "development"}, ["node", "index.js"]).
    Mengembalikan None bila script tidak berbentuk itu (perintah biasa
    lewat npm start tetap dipakai apa adanya).
    """
    try:
        tokens = shlex.split(script, posix=True)
    except ValueError:
        return None
    if not tokens:
        return None
    idx = 0
    used_cross_env = tokens[0] == "cross-env"
    if used_cross_env:
        idx = 1
    env: dict[str, str] = {}
    while idx < len(tokens):
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", tokens[idx])
        if not match:
            break
        env[match.group(1)] = match.group(2)
        idx += 1
    rest = tokens[idx:]
    if not rest or rest[0] != "node":
        return None
    if not env and not used_cross_env:
        return None
    return env, rest


def _forced_aiogram2(specs: list[tuple[str, str]]) -> bool:
    """True bila requirement mematok aiogram cabang 2.x (==2.* / ~=2.* / <3).

    aiogram 2.x membutuhkan aiohttp 3.8.x yang tidak memiliki wheel
    CPython 3.12+ untuk Windows — instalasi di Python ≥3.12 selalu jatuh
    ke kompilasi source (cl.exe) dan gagal di runner tanpa toolchain.
    Mendeteksinya di awal menghindari kompilasi sia-sia berdurasi menit.
    """
    for name, raw in specs:
        if str(name).lower() != "aiogram":
            continue
        spec = str(raw)
        if re.search(r"(==|~=)\s*2\.", spec):
            return True
        if re.search(r"<\s*3(\.\d+)?\s*(,|$)", spec) and not re.search(r">=\s*3", spec):
            return True
    return False


def _building_wheel_target(lines: list[str]) -> str | None:
    """Nama package yang sedang dibangun pip dari source (baris terakhir).

    Pada kegagalan build, pip mencetak "Building wheel for <nama> ..."
    sebelum error compiler; nama itulah penyebab sebenarnya — sering
    package turunan dari package yang diminta langsung.
    """
    target: str | None = None
    for raw in lines:
        match = re.match(r"Building wheel for (\S+)", str(raw).strip())
        if match:
            target = match.group(1)
    return target


def parse_requirement_line(line: str) -> tuple[str, str] | None:
    """Uraikan satu baris requirements.txt → (nama distribusi, spec mentah).

    Baris kosong/komentar/opsi pip (-r, --index-url, ...) dikembalikan
    None; pemanggil menangani -r secara rekursif. Komentar inline
    (didahului spasi) dibuang; extras [..], specifier versi, marker
    environment (; ...) dibuang dari nama distribusi.
    """
    raw = str(line or "").strip()
    if not raw or raw.startswith("#") or raw.startswith("-"):
        return None
    if " #" in raw:
        raw = raw.split(" #", 1)[0].strip()
    if "://" in raw or raw.startswith(("git+", "hg+", "svn+", "bzr+")):
        # URL/VCS requirement: nama dari fragmen egg= bila ada, selainnya
        # baris mentah dipakai pip apa adanya dengan nama kosong.
        match = re.search(r"[#&]egg=([A-Za-z0-9_.-]+)", raw)
        return ((match.group(1) if match else ""), raw)
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]|[A-Za-z0-9])(\s*\[[^\]]*\])?", raw)
    if not match:
        return None
    return (match.group(1), raw)


def pyproject_dependency_names(project_dir: Path) -> list[str]:
    """Nama distribusi dari deklarasi dependencies pyproject/poetry.

    Kosong berarti project tidak mendeklarasikan dependency di sana —
    pemanggil tidak boleh mengarang daftar package.
    """
    path = project_dir / "pyproject.toml"
    try:
        import tomllib

        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError, ModuleNotFoundError):
        return []
    specs: list[str] = []
    project = data.get("project") or {}
    if isinstance(project, dict):
        specs += [str(s) for s in (project.get("dependencies") or [])]
    poetry = ((data.get("tool") or {}).get("poetry") or {})
    poetry_deps = poetry.get("dependencies") if isinstance(poetry, dict) else None
    if isinstance(poetry_deps, dict):
        specs += [f"{name}" for name in poetry_deps.keys() if str(name).lower() != "python"]
    names: list[str] = []
    for spec in specs:
        parsed = parse_requirement_line(spec)
        if parsed is not None and parsed[0]:
            names.append(parsed[0])
    return names


def parse_requirements_file(path: Path, _seen: set[Path] | None = None, _depth: int = 0) -> list[tuple[str, str]]:
    """Semua requirement (nama, spec) dari file + include -r rekursif."""
    if _depth > 5:
        return []
    seen = _seen if _seen is not None else set()
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if resolved in seen:
        return []
    seen.add(resolved)
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    out: list[tuple[str, str]] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("-r ", "--requirement ")):
            target = stripped.split(None, 1)[1].strip().strip('"').strip("'")
            included = Path(target)
            if not included.is_absolute():
                included = path.parent / included
            out += parse_requirements_file(included, seen, _depth + 1)
            continue
        parsed = parse_requirement_line(line)
        if parsed is not None:
            out.append(parsed)
    return out


_MSVC_CHECKED = False
_MSVC_AVAILABLE = False


def _has_windows_compiler() -> bool:
    """True bila C++ compiler tersedia untuk node-gyp di host ini.

    Di luar Windows selalu True (gcc/clang umumnya ada; jangan lewati
    rebuild native di Linux berdasarkan tebakan).
    """
    global _MSVC_CHECKED, _MSVC_AVAILABLE
    if not sys.platform.startswith("win"):
        return True
    if _MSVC_CHECKED:
        return _MSVC_AVAILABLE
    _MSVC_CHECKED = True
    if shutil.which("cl"):
        _MSVC_AVAILABLE = True
        return True
    vs_root = Path(r"C:\Program Files\Microsoft Visual Studio")
    try:
        _MSVC_AVAILABLE = vs_root.is_dir() and any(vs_root.iterdir())
    except OSError:
        _MSVC_AVAILABLE = False
    return _MSVC_AVAILABLE


def _npm_links(base: Path) -> dict[str, Path]:
    """Rebuild links from local lock metadata only, never from ZIP symlinks."""
    base = base.resolve()
    pm, lock = detect_package_manager(base)
    if pm != 'npm' or not lock:
        return {}
    packages = json.loads((base / lock).read_text(encoding='utf-8-sig')).get('packages', {})
    links = {}
    for name, item in packages.items():
        if not item.get('link'):
            continue
        if not re.fullmatch(r'(?:node_modules/(?:@[\w.-]+/)?[\w.-]+/)*node_modules/(?:@[\w.-]+/)?[\w.-]+', name):
            raise ValueError('Path link npm tidak aman.')
        resolved = str(item.get('resolved') or '').removeprefix('file:')
        source = (base / resolved).resolve()
        if (any(part in ('.', '..') for part in name.split('/')) or base not in source.parents
                or 'node_modules' in source.relative_to(base).parts or Path(resolved).is_absolute()):
            raise ValueError('Link npm harus menuju library di dalam project.')
        meta = source / 'package.json'
        if not meta.is_file() or meta.is_symlink():
            raise ValueError(f'Metadata library lokal tidak ditemukan untuk {name}.')
        actual = json.loads(meta.read_text(encoding='utf-8-sig'))
        expected = packages.get(resolved, {})
        if any(expected.get(k) and expected[k] != actual.get(k) for k in ('name','version')):
            raise ValueError(f'Metadata library lokal berbeda dari lockfile: {name}.')
        links[name] = source
    return links


def _restore_npm_links(base: Path, node_exe: str) -> None:
    base = base.resolve()
    for name, source in _npm_links(base).items():
        link = base / name
        if link.parent.resolve() != link.parent or link.exists() or link.is_symlink():
            raise RuntimeError(f'Tujuan link dependency bentrok: {name}')
        link.parent.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            # npm uses junctions on Windows; creating them needs no Developer Mode.
            subprocess.run([node_exe, '-e', "require('fs').symlinkSync(process.argv[1],process.argv[2],'junction')",
                            str(source), str(link)], cwd=base, check=True, timeout=15, capture_output=True)
        else:
            link.symlink_to(source, target_is_directory=True)
        if not link.samefile(source):
            raise RuntimeError(f'Link dependency tidak cocok: {name}')


def deps_manifest_hash(project_dir: Path, runtime: str) -> str:
    """Hash isi manifest dependency (package/lock atau requirements/pyproject)."""
    import hashlib

    digest = hashlib.sha256()
    if runtime == "node":
        names = ["package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", '.npmrc']
    else:
        names = ["requirements.txt", "pyproject.toml", "Pipfile"]
    for name in names:
        path = project_dir / name
        digest.update(name.encode())
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def normalized_platform_arch() -> tuple[str, str]:
    """Identitas platform/arsitektur yang tidak mencampur cache antar mesin."""
    machine = (platform.machine() or os.environ.get("PROCESSOR_ARCHITECTURE") or "unknown").strip().lower()
    machine = machine.replace(" ", "").replace("-", "_")
    if machine in {"amd64", "x86_64"}:
        machine = "x86_64"
    elif machine in {"arm64", "aarch64"}:
        machine = "aarch64"
    return (sys.platform or "unknown").strip().lower(), machine or "unknown"


def extract_dependency_zip(zip_path: Path, destination: Path, runtime: str) -> int:
    """Ekstrak arsip cache dependency dengan validasi path ketat.

    Hanya menerima satu root direktori (node_modules/ atau .venv/) dan
    menolak absolute path, traversal, serta symlink. Mengembalikan jumlah
    file yang diekstrak.
    """
    import zipfile

    expected = "node_modules/" if runtime == "node" else ".venv/"
    count = 0
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise RuntimeError(f"Arsip dependency berisi path tidak aman: {info.filename}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise RuntimeError("Arsip dependency berisi symbolic link yang ditolak.")
            if not name.startswith(expected):
                raise RuntimeError(f"Arsip dependency tidak memiliki root {expected}.")
            target = destination.joinpath(*name.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
            count += 1
    return count


# ---------------------------------------------------------------------------
# Progres instalasi dependency yang NYATA (bukan animasi/persentase palsu).
#
# npm/pip yang berjalan di pipe tidak men-stream daftar paket per paket,
# jadi progres diukur dari filesystem: jumlah paket top-level yang sudah
# terpasang dibandingkan total paket dari lockfile/manifest. Persentase
# hanya dihitung bila total diketahui; selain itu UI menampilkan jumlah
# paket terpasang tanpa persen dan ETA null ("Estimasi belum tersedia").
# ---------------------------------------------------------------------------

def _lockfile_total_packages(project_dir: Path, runtime: str) -> tuple[int | None, str | None]:
    """Total paket dari lockfile/manifest; (None, None) bila tak diketahui."""
    if runtime == "node":
        lock = project_dir / "package-lock.json"
        if not lock.is_file():
            lock = project_dir / "npm-shrinkwrap.json"
        if lock.is_file():
            try:
                data = json.loads(lock.read_text(encoding="utf-8", errors="ignore"))
                packages = data.get("packages") or {}
                # Total harus memakai basis yang SAMA dengan penghitung
                # terpasang (_installed_package_names: paket top-level di
                # node_modules). Menghitung semua kunci unik termasuk
                # nested membuat 'done == total' tercapai jauh sebelum
                # npm selesai (linking/bin/audit masih berjalan) — pola
                # persis screenshot "1475/1475 tetapi masih memasang".
                names: set[str] = set()
                for key in packages:
                    if not key or not key.startswith("node_modules/"):
                        continue
                    tail = key[len("node_modules/"):].strip("/")
                    if tail and "/node_modules/" not in tail:
                        names.add(tail)
                if names:
                    return len(names), "package-lock.json"
            except (ValueError, OSError):
                pass
        yarn = project_dir / "yarn.lock"
        if yarn.is_file():
            try:
                names = set()
                for line in yarn.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line or line[0].isspace() or not line.rstrip().endswith(":"):
                        continue
                    header = line.rstrip().rstrip(":").strip().strip('"')
                    at = header.find("@", 1)
                    name = header[:at].strip() if at > 0 else ""
                    if name:
                        names.add(name)
                if names:
                    return len(names), "yarn.lock"
            except OSError:
                pass
        # pnpm-lock.yaml dan package.json langsung tidak mempunyai basis
        # hitung top-level yang dapat dibandingkan secara jujur dengan
        # isi node_modules (package.json hanya dependency langsung);
        # total tidak diketahui lebih baik daripada angka yang menyesatkan.
        return None, None
    # Python
    req = project_dir / "requirements.txt"
    if req.is_file():
        try:
            count = 0
            for raw in req.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if line and not line.startswith("#") and not line.startswith("-"):
                    count += 1
            if count:
                return count, "requirements.txt"
        except OSError:
            pass
        return None, None
    pyproject = project_dir / "pyproject.toml"
    if pyproject.is_file():
        try:
            import tomllib

            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="ignore"))
            deps = ((data.get("project") or {}).get("dependencies")) or []
            extra = 0
            for group in ((data.get("project") or {}).get("optional-dependencies") or {}).values():
                extra += len(group or [])
            total = len(deps) + extra
            if total:
                return total, "pyproject.toml"
        except Exception:
            pass
    return None, None


# Hanya artefak dependency yang dikecualikan dari delta/backup project —
# ditangani jalur cache dependency (aturan batas 500 MB). Semua file lain
# (termasuk __pycache__/.cache) diperlakukan sebagai data project biasa.
_REGENERABLE_DIRS = {"node_modules", ".venv"}

# Direktori/file state runtime bot yang dihasilkan aplikasi saat berjalan
# (bukan bagian dari project di File Manager) dan harus dipertahankan
# melewati deploy: sesi WhatsApp/Baileys, auth state, database lokal.
_RUNTIME_STATE_DIRS = {
    ".wwebjs_auth",
    ".wwebjs_store",
    "auth_info",
    "auth_info_baileys",
    "session",
    "sessions",
    ".session",
    ".sessions",
    # Nama generik lain yang dipakai library auth/state secara umum —
    # klasifikasi tidak boleh bergantung pada satu library/nama bot.
    "auth",
    ".auth",
    "auth_state",
    "auth-state",
    "credentials",
    ".credentials",
    "creds",
    "state",
    ".state",
}
_RUNTIME_STATE_SUFFIXES = (".db", ".sqlite", ".sqlite3")


# Delta RDP->panel mengecualikan hanya: artefak dependency (jalur cache
# COS terpisah, aturan 500 MB) dan internal VCS .git (manifest panel tetap
# me-backup .git dari working copy panel; perubahan git di RDP tidak
# di-delta-kan). Semua file lain — termasuk __pycache__/.cache/hidden —
# ikut terdeteksi dan tersinkron.
_DELTA_EXCLUDE_DIRS = _REGENERABLE_DIRS | {".git", ".koch-conflict-tmp"}
_DELTA_TMP_SUFFIXES = (".tmp-upload", ".tmp-extract", ".tmp-stage", ".tmp-delta", ".tmp-editor")
# Folder staging restore dependency (venv baru sebelum swap atomik, salinan
# lama sebelum dihapus): TIDAK pernah workspace aktif. Scanner delta,
# baseline, preserve, dan verifikasi DB tidak boleh membacanya — isinya
# berubah di bawah kaki scanner dan file di dalamnya hilang saat swap,
# yang sebelumnya memicu FileNotFoundError pada pengiriman delta.
_STAGING_DIR_PREFIXES = (
    ".venv.restore-",
    ".venv.tmp-",
    ".venv.old-",
    ".node_modules.failed-",
    ".node_modules.restore-",
    ".node_modules.tmp-",
    ".node_modules.old-",
    ".fm-",
    ".koch-conflict-tmp",
    ".koch-conflict-",
)
_RUNTIME_TRANSIENT_PARTS = _REGENERABLE_DIRS | {
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache",
}
_RUNTIME_ASSET_DIRS = {
    "assets", "asset", "static", "public", "game", "games", "locale", "locales",
    "i18n", "icons", "fonts", "rich", "plugins", "themes", "lib", "libs", "library",
    "src", "source", "vendor", "modules",
}
_RUNTIME_STATE_JSON_DIRS = {
    "database", "databases", "db", "state", "states", "storage", "store",
    "creds", "credentials",
}
_RUNTIME_STATE_JSON_MARKERS = {
    "db", "database", "state", "store", "storage", "ledger", "balance", "balances",
    "account", "accounts", "user", "users", "session", "sessions", "auth", "cred",
    "creds", "credentials", "ticket", "tickets", "limit", "limits", "subscriber",
    "subscribers", "pairing", "premium", "owner", "blacklist", "whitelist", "afk",
    "settings", "language", "languages", "translation", "translations",
}
_RUNTIME_SESSION_DIRS = {
    ".wwebjs_auth", ".wwebjs_store", "auth_info", "auth_info_baileys",
    "auth_state", "auth-state", ".auth", "auth", "session", "sessions",
    ".session", ".sessions", "credentials", ".credentials", "creds",
    "state", "states", ".state", ".states",
}
_RUNTIME_DB_EXT = (".db", ".db3", ".sqlite", ".sqlite3")
_RUNTIME_SCRIPT_SUFFIXES = (".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".sh", ".ps1", ".bat")
_PROTECTED_RUNTIME_ROLES = frozenset({"sqlite", "session", "state"})
_RUNTIME_PREFIX = "persistent-data/kochengsdex-data/bot-project/"
_RUNTIME_SIDECAR = "persistent-data/__koch_runtime.json"
_RUNTIME_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_SQLITE_MAGIC = b"SQLite format 3\x00"


def _runtime_rel_parts(rel):
    text = str(rel or "").replace("\\", "/")
    if not text or text.startswith("/") or ":" in text or "\\" in text:
        raise RuntimeError("Entri database tidak aman.")
    parts = text.split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise RuntimeError("Entri database tidak aman.")
    return parts


def _is_staging_dir_name(name: str) -> bool:
    low = str(name).lower()
    return low.startswith(_STAGING_DIR_PREFIXES)


def _runner_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _creds_dirs_from_relpaths(relpaths) -> set[str]:
    """Direktori (posix, huruf kecil) yang berisi ``creds.json``.

    Direktori auth Baileys dapat bernama BEBAS sesuai script pengguna
    (``session``, ``auth_info_baileys``, nama kustom, ...). Folder yang
    berisi creds.json adalah direktori sesi apa pun namanya — seluruh
    isinya state runtime yang harus dipertahankan melewati deploy dan
    tidak boleh ikut delta project. creds.json di root project
    diabaikan untuk klasifikasi subtree (kalau tidak, seluruh project
    menjadi "direktori sesi").
    """
    dirs: set[str] = set()
    for rel in relpaths or []:
        parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p and p != "."]
        if parts and parts[-1].lower() == "creds.json" and len(parts) > 1:
            dirs.add("/".join(parts[:-1]).lower())
    return dirs


def _creds_identity_sha256(creds_path: Path) -> str | None:
    """Sidik jari identitas sesi dari creds.json disk: sha256 ``me.id``.

    File creds.json berotasi terus selama bot hidup (pre-key habis
    dipakai/dibuat) sehingga hash file dari snapshot panel hampir
    selalu berbeda dengan file live — BUKAN tanda sesi berubah.
    Nomor/device yang sama mempertahankan me.id yang sama; pairing
    nomor baru menghasilkan me.id berbeda. Isi kredensial tidak
    pernah dicatat/dikirim — hanya sidik jarinya.
    """
    try:
        parsed = json.loads(creds_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    me = parsed.get("me")
    if not isinstance(me, dict):
        return None
    me_id = str(me.get("id") or "").strip()
    if not me_id:
        return None
    return hashlib.sha256(me_id.encode("utf-8")).hexdigest()


def _find_creds_dirs(base: Path) -> set[str]:
    """Temukan direktori sesi aktual di disk: folder berisi creds.json."""
    dirs: set[str] = set()
    if not base.is_dir():
        return dirs
    for root, dirnames, filenames in os.walk(base):
        dirnames[:] = [
            d for d in dirnames
            if d.lower() not in _REGENERABLE_DIRS and not _is_staging_dir_name(d)
        ]
        if any(name.lower() == "creds.json" for name in filenames):
            rel = Path(root).relative_to(base).as_posix()
            if rel and rel != ".":
                dirs.add(rel.lower())
    return dirs


def _is_under_creds_dir(rel_posix: str, creds_dirs: set[str] | None) -> bool:
    if not creds_dirs:
        return False
    parts = [p.lower() for p in rel_posix.replace("\\", "/").split("/") if p and p != "."]
    return any("/".join(parts[:end]) in creds_dirs for end in range(1, len(parts)))


def _is_creds_related(rel_posix: str, creds_dirs: set[str] | None) -> bool:
    leaf = str(rel_posix or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return leaf == "creds.json" or _is_under_creds_dir(rel_posix, creds_dirs)


def _is_runtime_transient_path(rel_posix: str) -> bool:
    parts = [p.lower() for p in str(rel_posix or '').replace('\\', '/').split('/') if p and p != '.']
    return any(p in _RUNTIME_TRANSIENT_PARTS or p.startswith(_STAGING_DIR_PREFIXES) for p in parts)


def _runtime_path_role(rel_posix: str, creds_dirs: set[str] | None = None, *,
                       sqlite: bool = False) -> str:
    """Peran path runtime, selaras dengan panel backup_inventory.runtime_role.

    Hanya sqlite/session/state yang wajib dilindungi. JSON aset statis
    project (game/, lib/, library/, src/, assets/, ...) adalah file project
    biasa yang disinkronkan lewat manifest/delta, bukan database runtime.
    """
    text = str(rel_posix or '').replace('\\', '/')
    parts = [p for p in text.split('/') if p and p != '.']
    if not parts or _is_runtime_transient_path(text):
        return 'transient'
    leaf = parts[-1].lower()
    lowered = [p.lower() for p in parts[:-1]]
    suffix = Path(leaf).suffix
    if leaf == 'creds.json' or leaf.endswith(('.session', '.session-journal')):
        return 'session'
    if _is_under_creds_dir(text, creds_dirs):
        return 'session'
    if suffix in _RUNTIME_SCRIPT_SUFFIXES:
        return 'asset'
    if sqlite or suffix in _RUNTIME_DB_EXT:
        return 'sqlite'
    if any(p in _RUNTIME_ASSET_DIRS for p in lowered):
        return 'asset'
    if any(p in _RUNTIME_SESSION_DIRS for p in lowered):
        return 'session'
    if suffix in ('.jsonl', '.ndjson', '.ldb', '.rdb', '.dbm', '.mdb'):
        return 'state'
    if suffix == '.json':
        if any(p in _RUNTIME_STATE_JSON_DIRS for p in lowered):
            return 'state'
        stem = Path(leaf).stem
        tokens = set(stem.replace('.', '-').replace('_', '-').split('-'))
        if tokens & _RUNTIME_STATE_JSON_MARKERS:
            return 'state'
        return 'asset'
    return 'asset'


def _is_runtime_state_path(rel_posix: str, creds_dirs: set[str] | None = None) -> bool:
    """True untuk state runtime yang dipertahankan melewati deploy/delta.

    Nama folder sesi tetap universal (folder berisi creds.json, auth/,
    credentials/, ...) dan file DB/script state; JSON aset statis bukan
    state runtime.
    """
    return _runtime_path_role(rel_posix, creds_dirs) in _PROTECTED_RUNTIME_ROLES


def _runtime_database_name(name):
    # Kompatibilitas helper lama: nama file database/state JSON yang dikenal.
    role = _runtime_path_role(str(name or ''))
    return role in _PROTECTED_RUNTIME_ROLES


def _sqlite_header(path: Path) -> bool:
    if path.is_symlink() or path.stat().st_size < 16:
        return False
    with path.open('rb') as stream:
        return stream.read(16) == b'SQLite format 3\x00'


def _database_references(root: Path) -> set[str]:
    """Literal paths only. Never evaluate code, follow URLs or read outside this project."""
    found = set()
    pattern = re.compile(
        r'''(?ix)(?:sqlite3?\.connect\(|(?:new\s+)?(?:sqlite3\.)?database\(|'''
        r'''(?:database_url|db_path|database_path|db_file|storage|filename)["']?\s*[:=])'''
        r'''\s*["']?(?:sqlite:///)?([\w./\\-]{1,240})(?:["'\s,)]|$)'''
    )
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d.lower() not in _DELTA_EXCLUDE_DIRS | {'__pycache__'} and not _is_staging_dir_name(d)]
        for leaf in files:
            path = Path(base) / leaf
            if path.suffix.lower() not in ('.py', '.js', '.ts', '.mjs', '.cjs', '.cfg', '.ini', '.toml', '.json', '.yml', '.yaml') and leaf != '.env':
                continue
            if path.is_symlink() or root.resolve() not in path.resolve().parents:
                continue
            with path.open('rb') as handle:
                text = handle.read(256 * 1024).decode('utf-8', 'ignore')
            for match in pattern.finditer(text):
                rel = Path(match[1].replace('\\', '/'))
                if rel.is_absolute() or '..' in rel.parts or not rel.parts:
                    continue
                for parent in (root, path.parent):
                    candidate = parent / rel
                    if (candidate.is_file() and not candidate.is_symlink() and root.resolve() in candidate.resolve().parents
                            and _sqlite_header(candidate)):
                        found.add(candidate.relative_to(root).as_posix())
    return found


def _stage_databases(spec_path: str, staging: str, report_path: str) -> None:
    """Batch PowerShell -> Python. Output contains indices only, never DB contents."""
    items = json.loads(Path(spec_path).read_text(encoding='utf-8-sig'))
    root = Path(staging).resolve()
    saved = []
    for i, item in enumerate(items):
        source = Path(item['FullName'])
        rel = item['Relative'].replace('\\', '/')
        dest = root / item['Source'] / rel
        if root not in dest.resolve().parents or source.is_symlink():
            raise ValueError('Lokasi snapshot ditolak.')
        if source.name.lower().endswith(('-wal', '-shm', '-journal')):
            main = source.with_name(source.name.rsplit('-', 1)[0])
            if main.is_file() and _sqlite_header(main):
                saved.append(i)
                continue
        if _sqlite_header(source):
            _snapshot_database(source, dest)
            saved.append(i)
        elif rel.lower().endswith(('.db', '.db3', '.sqlite', '.sqlite3', '.session', '/creds.json')) and not source.stat().st_size:
            raise ValueError('Database atau sesi kosong; snapshot dibatalkan.')
    Path(report_path).write_text(json.dumps(saved), encoding='ascii')


def _sqlite_logical_digest(path: Path) -> str:
    from contextlib import closing
    import sqlite3
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        if conn.execute('PRAGMA integrity_check').fetchmany(2) != [('ok',)]:
            raise RuntimeError('Database gagal integrity_check.')
        for line in conn.iterdump():
            if '__koch_runtime' in line:
                continue
            digest.update(line.encode('utf-8', 'surrogatepass'))
            digest.update(b'\n')
    return digest.hexdigest()


def _runtime_entry_digest(path: Path, sqlite: bool) -> str:
    return _sqlite_logical_digest(path) if sqlite else _runner_sha256(path)


def _snapshot_database(source: Path, destination: Path) -> None:
    """Gunakan transaksi SQLite, termasuk WAL; jangan memodifikasi sumber."""
    from contextlib import closing
    import sqlite3

    deadline = time.monotonic() + 90
    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError('Snapshot SQLite belum stabil.')

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as td:
        temp = Path(td) / 'snapshot'
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            with closing(sqlite3.connect(temp)) as output:
                db.backup(output, pages=256, progress=progress, sleep=0.1)
                output.execute('PRAGMA trusted_schema=OFF')
                output.execute('PRAGMA journal_mode=DELETE')
                if output.execute('PRAGMA integrity_check').fetchmany(2) != [('ok',)]:
                    raise RuntimeError('Snapshot SQLite gagal integrity_check.')
        if not _sqlite_header(temp):
            raise RuntimeError('Snapshot SQLite kosong.')
        for suffix in ('-wal', '-shm', '-journal'):
            Path(str(destination) + suffix).unlink(missing_ok=True)  # hanya staging
        os.replace(temp, destination)


def _installed_package_names(project_dir: Path, runtime: str) -> set[str]:
    """Nama paket top-level yang sudah terpasang di disk (snapshot nyata)."""
    names: set[str] = set()
    if runtime == "node":
        root = project_dir / "node_modules"
        if not root.is_dir():
            return names
        try:
            entries = list(root.iterdir())
        except OSError:
            return names
        for entry in entries:
            if entry.name in {".bin", ".package-lock.json"}:
                continue
            if entry.is_dir() and entry.name.startswith("@"):
                try:
                    for sub in entry.iterdir():
                        if sub.is_dir():
                            names.add(f"{entry.name}/{sub.name}")
                except OSError:
                    continue
            elif entry.is_dir():
                names.add(entry.name)
        return names
    # Python: venv site-packages (Windows: Lib, POSIX: lib/pythonX.Y)
    candidates = [
        project_dir / ".venv" / "Lib" / "site-packages",
        project_dir / ".venv" / "lib",
    ]
    site_packages: Path | None = None
    for candidate in candidates[:1]:
        if candidate.is_dir():
            site_packages = candidate
            break
    if site_packages is None and candidates[1].is_dir():
        for child in candidates[1].iterdir():
            if child.is_dir() and (child / "site-packages").is_dir():
                site_packages = child / "site-packages"
                break
    if site_packages is None:
        return names
    try:
        entries = list(site_packages.iterdir())
    except OSError:
        return names
    for entry in entries:
        if entry.name in {"__pycache__", "_distutils_hack"}:
            continue
        if entry.name.endswith(".dist-info"):
            names.add(entry.name[: -len(".dist-info")].rsplit("-", 1)[0])
        elif entry.is_dir():
            names.add(entry.name)
        elif entry.suffix == ".pth":
            continue
    return names


def _normalize_dist_name(name: str) -> str:
    return name.strip().lower().replace("_", "-").replace(".", "-")


def _expected_package_names(project_dir: Path, runtime: str) -> set[str] | None:
    """Nama paket yang diharapkan (basis hitung Python yang sebanding)."""
    names: set[str] = set()
    if runtime != "python":
        return None
    req = project_dir / "requirements.txt"
    if req.is_file():
        try:
            for raw in req.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or line.startswith("-"):
                    continue
                head = re.split(r"[\[<>=!~; \t]", line, maxsplit=1)[0]
                if head:
                    names.add(_normalize_dist_name(head))
        except OSError:
            pass
        return names or None
    pyproject = project_dir / "pyproject.toml"
    if pyproject.is_file():
        try:
            import tomllib

            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="ignore"))
            deps = list(((data.get("project") or {}).get("dependencies")) or [])
            for group in ((data.get("project") or {}).get("optional-dependencies") or {}).values():
                deps += list(group or [])
            for dep in deps:
                head = re.split(r"[\[<>=!~; \t]", str(dep), maxsplit=1)[0]
                if head:
                    names.add(_normalize_dist_name(head))
        except Exception:
            pass
        return names or None
    return None


def _done_package_count(base: Path, runtime: str, expected: set[str] | None) -> int:
    installed = _installed_package_names(base, runtime)
    if expected:
        normalized = {_normalize_dist_name(n) for n in installed}
        return len(expected & normalized)
    return len(installed)


def _host_platform_arch() -> tuple[str, str]:
    """(os, arch) gaya npm untuk host ini: win32/linux/darwin + x64/arm64/ia32."""
    plat = sys.platform  # 'win32' | 'linux' | 'darwin'
    mach = platform.machine().lower()
    arch = {
        "amd64": "x64",
        "x86_64": "x64",
        "x64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
        "i386": "ia32",
        "i686": "ia32",
        "ia32": "ia32",
    }.get(mach, mach)
    return plat, arch


def _meta_matches_platform(meta: dict) -> bool:
    """True bila entri lockfile/package.json berlaku untuk platform aktif.

    Paket binary lintas-platform (mis. @ffmpeg-installer/linux-arm64 di
    lockfile project Windows) mencantumkan os/cpu khusus; parent package
    memilih binary yang benar saat runtime. Paket seperti itu tidak boleh
    di-rebuild manual di platform lain — npm ci sendiri melewatkannya.
    """
    plat, arch = _host_platform_arch()
    for field, host in (("os", plat), ("cpu", arch)):
        vals = meta.get(field) if isinstance(meta, dict) else None
        if not vals:
            continue
        if isinstance(vals, str):
            vals = [vals]
        if f"!{host}" in vals:
            return False
        positives = [v for v in vals if not str(v).startswith("!")]
        if positives and host not in positives:
            return False
    return True


def engines_min_node_major(project_dir: Path) -> int | None:
    """Major Node minimum dari engines.node package.json (None bila tak ada)."""
    pkg = project_dir / "package.json"
    if not pkg.is_file():
        return None
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
    except (ValueError, OSError):
        return None
    spec = str(((data.get("engines") or {}).get("node")) or "")
    if not spec:
        return None
    minimums = [int(n) for n in re.findall(r">=\s*(\d+)", spec)]
    if not minimums:
        match = re.match(r"\s*[\^~v=]*\s*(\d+)", spec)
        if match:
            minimums = [int(match.group(1))]
    return max(minimums) if minimums else None


def parse_node_version(text: str) -> tuple[int, int, int] | None:
    match = re.search(r"v?(\d+)\.(\d+)\.(\d+)", text or "")
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def parse_ffmpeg_version(text: str) -> tuple[int, ...] | None:
    """Versi dari baris pertama `ffmpeg -version` (mis. 9.1 dari
    'ffmpeg version 9.1-essentials_build-...'). Build git/master
    ('N-117707-g...') tidak cocok pola ini dan dianggap tidak
    memenuhi pin — disengaja agar instalasi terpin yang dipakai."""
    match = re.search(r"(?:ffmpeg|ffprobe) version n?(\d+(?:\.\d+)+)", text or "")
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _ffmpeg_version_tuple(exe: str | Path) -> tuple[int, ...] | None:
    try:
        out = subprocess.run(
            [str(exe), "-version"], capture_output=True, text=True, timeout=15
        )
    except Exception:
        return None
    if out.returncode:
        return None
    text = (out.stdout or "") + (out.stderr or "")
    expected = "ffprobe" if Path(exe).stem.lower() == "ffprobe" else "ffmpeg"
    return parse_ffmpeg_version(text) if text.startswith(expected + " version ") else None


def _ffmpeg_version_satisfies(version: tuple[int, ...] | None) -> bool:
    if not version:
        return False
    pinned = tuple(int(part) for part in FFMPEG_VERSION.split("."))
    padded = version + (0,) * max(0, len(pinned) - len(version))
    return padded >= pinned


def ffmpeg_ready_in(bin_dir: Path) -> bool:
    """Kedua program harus bisa dijalankan, bukan sekadar ada di disk."""
    ffmpeg_exe = bin_dir / "ffmpeg.exe"
    ffprobe_exe = bin_dir / "ffprobe.exe"
    if not ffmpeg_exe.is_file() or not ffprobe_exe.is_file():
        return False
    return all(_ffmpeg_version_satisfies(_ffmpeg_version_tuple(p)) for p in (ffmpeg_exe, ffprobe_exe))


def _download_ffmpeg(path: Path, shutdown, emit) -> None:
    # Rilis vendor yang sama melalui dua host; kedua arsip wajib cocok dengan pin.
    mirror = (f"https://github.com/GyanD/codexffmpeg/releases/download/{FFMPEG_VERSION}/"
              f"ffmpeg-{FFMPEG_VERSION}-essentials_build.zip")
    urls = (FFMPEG_ZIP_URL, mirror, mirror)
    for attempt, url in enumerate(urls, 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "KochengRunner"})
            with urllib.request.urlopen(req, timeout=45) as response, path.open("wb") as out:
                while block := response.read(1024 * 1024):
                    if out.tell() + len(block) > 256 * 1024 * 1024:
                        raise RuntimeError("Arsip FFmpeg melebihi batas ukuran")
                    out.write(block)
            if _sha256_of(path) != FFMPEG_ZIP_SHA256:
                raise RuntimeError("Checksum FFmpeg tidak sesuai pin")
            return
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt == len(urls) or (isinstance(exc, urllib.error.HTTPError)
                                        and exc.code not in (408, 429, 500, 502, 503, 504)):
                raise
            delay = 2 ** attempt
            emit(f"Unduhan FFmpeg gagal ({exc}); coba lagi {attempt + 1}/3 dalam {delay} detik.", "stderr")
            if shutdown.wait(delay):
                raise RuntimeError("Runner dihentikan") from exc


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def install_ffmpeg_zip(zip_path: Path, bin_dir: Path) -> bool:
    """Pasang ffmpeg.exe + ffprobe.exe dari arsip terpin ke bin_dir.

    SHA256 arsip wajib cocok dengan pin sebelum satu byte pun dipakai
    (pola yang sama dengan frpc di setup.ps1); hanya dua executable
    itu yang disalin dari folder bin/ arsip — ffplay dan berkas lain
    tidak ikut (hemat disk sesi). False bila checksum tidak cocok
    atau isi arsip tidak seperti yang diharapkan.
    """
    try:
        if _sha256_of(zip_path) != FFMPEG_ZIP_SHA256:
            return False
        wanted = {"ffmpeg.exe", "ffprobe.exe"}
        found = {}
        with zipfile.ZipFile(zip_path) as archive:
            for info in archive.infolist():
                normalized = info.filename.replace("\\", "/").lower()
                leaf = normalized.rsplit("/", 1)[-1]
                if leaf in wanted and "/bin/" in normalized:
                    found[leaf] = info
            if set(found) != wanted:
                return False
            bin_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=bin_dir) as tmp:
                for leaf, info in found.items():
                    with archive.open(info) as src, (Path(tmp) / leaf).open("xb") as out:
                        shutil.copyfileobj(src, out, 1024 * 1024)
                for leaf in found:
                    (Path(tmp) / leaf).replace(bin_dir / leaf)
        return True
    except Exception:
        return False


def _machine_path_entries() -> list[str]:
    """PATH mesin (HKLM) sesi — dibaca langsung dari registry agar
    direktori yang ditambahkan setup.ps1 SETELAH runner ini hidup
    (atau oleh image) tetap terlihat proses bot, bukan hanya PATH
    warisan saat runner distart."""
    if not sys.platform.startswith("win"):
        return []
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "Path")
    except Exception:
        return []
    return [os.path.expandvars(entry) for entry in str(value or "").split(os.pathsep) if entry]


def lockfile_in_sync(project_dir: Path) -> bool | None:
    """Periksa package.json vs lockfile npm; None bila tak dapat dinilai.

    npm ci menolak jalan bila lockfile dan manifest tidak sinkron
    (EUSAGE). Deteksi dini di Runner memungkinkan pemulihan terkontrol
    (regen lockfile saja) dengan pesan yang jelas, bukan kegagalan
    generik 'exit code 1' di tengah instalasi.
    """
    pkg = project_dir / "package.json"
    lock = project_dir / "npm-shrinkwrap.json"
    if not lock.is_file():
        lock = project_dir / "package-lock.json"
    if not pkg.is_file() or not lock.is_file():
        return None
    try:
        manifest = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
        data = json.loads(lock.read_text(encoding="utf-8", errors="ignore"))
    except (ValueError, OSError):
        return None
    wanted: dict[str, str] = {}
    for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        for name, spec in (manifest.get(field) or {}).items():
            wanted[str(name)] = str(spec)
    packages = data.get("packages") or {}
    root = packages.get("") if isinstance(packages, dict) else None
    if isinstance(root, dict):
        locked: dict[str, str] = {}
        for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            for name, spec in (root.get(field) or {}).items():
                locked[str(name)] = str(spec)
        return wanted == locked
    legacy = data.get("dependencies") or {}
    if isinstance(legacy, dict) and legacy:
        return set(wanted).issubset(set(legacy.keys()))
    return None


def summarize_install_failure(lines: list[str]) -> str:
    """Ringkasan error fatal pertama dari output package manager.

    Panel/console tetap menyimpan output lengkap (streaming), tetapi
    pesan kegagalan untuk pengguna harus menunjuk baris penyebabnya —
    bukan sekadar 'gagal dengan exit code 1'.
    """
    germane: list[str] = []
    for raw in lines:
        line = str(raw).strip()
        if line.startswith("npm error"):
            germane.append(line)
    if not germane:
        # pip (Python): kegagalan fatal diawali "ERROR:" / berisi traceback akhir.
        # Baris "Building wheel for X" ikut diambil agar kegagalan build
        # package TURUNAN (mis. aiohttp dari aiogram 2.x) teratribusi ke
        # package yang benar-benar dikompilasi, bukan package langsungnya.
        for raw in lines:
            line = str(raw).strip()
            if line.startswith("ERROR:") or "error:" in line.lower() or line.startswith("Building wheel for"):
                germane.append(line)
    picked: list[str] = []
    for prefix in ("npm error code", "npm error path", "npm error command"):
        for line in germane:
            if (
                line.startswith(prefix)
                and not line.startswith("npm error command failed")
                and line not in picked
                and len(line) > len(prefix)
            ):
                picked.append(line)
                break
    markers = ("ERR!", "404", "Visual Studio", "Pre-built", "not installable", "EACCES", "ENOTFOUND", "ETIMEDOUT", "CERT_", "ENOENT", "cl.exe", "Failed building wheel", "subprocess-exited-with-error", "Could not find a version", "No matching distribution")
    for line in germane:
        if len(picked) >= 4:
            break
        if line in picked or line.startswith(("npm error command failed", "npm error A complete log")):
            continue
        if any(marker in line for marker in markers):
            picked.append(line)
    for line in germane:
        if len(picked) >= 4:
            break
        if line in picked or line.startswith(("npm error command failed", "npm error A complete log")):
            continue
        picked.append(line)
    text = " | ".join(picked)[:450]
    joined = "\n".join(lines)
    if "Pre-built binaries not installable" in joined:
        text += " | Prebuilt binary tidak tersedia untuk versi Node ini; periksa kompatibilitas versi Node."
    elif "404 Not Found on " in joined:
        text += " | Salah satu URL unduhan paket mengembalikan 404."
    elif "node-gyp" in joined and "Could not find any Python" in joined:
        text += " | Build native gagal: Python/Build Tools tidak tersedia untuk kompilasi dari source."
    return text or "output package manager tidak memuat baris error yang dikenal; lihat Console untuk output lengkap"


def deps_progress_payload(
    runtime: str,
    done: int,
    total: int | None,
    current_package: str | None,
    elapsed_s: float,
    status: str,
    exit_code: int | None = None,
    error: str | None = None,
) -> dict:
    """Payload progres jujur: persen hanya dari total nyata; cap 99 saat
    masih memasang (100% hanya dari status akhir sukses). ETA hanya dari
    laju aktual (elapsed/done × sisa), None bila belum bisa dihitung.
    Status 'interrupted' berarti proses berhenti sebelum package manager
    selesai (shutdown/sesi berakhir) — tidak pernah dilaporkan sukses."""
    eta_s: float | None = None
    if total is not None and done > total:
        done = total
    if status in {"preparing", "validating"}:
        # Fase di antara instalasi: persen nyata terakhir (cap 99), tanpa ETA karangan.
        percent = None if total is None else min(99, int(done * 100 / total)) if total else None
    elif status == "installing":
        if total is not None and done > 0 and total > done and elapsed_s > 0:
            eta_s = round(elapsed_s / done * (total - done))
        percent = None if total is None else min(99, int(done * 100 / total)) if total else None
    elif status == "success":
        percent = 100
        eta_s = 0
    else:  # failed/interrupted: persen nyata dari paket di disk, tidak pernah 100
        percent = None if total is None else min(99, int(done * 100 / total)) if total else None
    return {
        "runtime": runtime,
        "status": status,
        "done_packages": int(done),
        "total_packages": total,
        "percent": percent,
        "current_package": current_package,
        "elapsed_s": int(elapsed_s),
        "eta_s": eta_s,
        "exit_code": exit_code,
        "error": (str(error)[:500] if error else None),
    }


def poll_backoff_delay(consecutive_failures: int) -> float:
    """Jeda retry polling/registrasi: eksponensial terbatas (maks 30 dtk)
    dengan jitter ±25% agar banyak agent tidak menyerbu panel serentak
    setelah gangguan sesaat (mis. restart backend yang memicu 502 di
    nginx). Kegagalan permanen (401) tidak melewati jalur ini."""
    failures = max(1, int(consecutive_failures or 1))
    base = min(30.0, 3.0 * (2 ** min(failures - 1, 20)))
    return base * random.uniform(0.75, 1.25)


class PanelClient:
    def __init__(self, base_url: str, token: str, instance_id: str = ""):
        self.base = base_url.rstrip("/")
        self.token = token
        self.instance_id = instance_id or ""

    def call(self, method: str, path: str, payload: dict | None = None, timeout: float = 20):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(f"{self.base}{path}", data=data, method=method)
        request.add_header("X-Agent-Token", self.token)
        if self.instance_id:
            request.add_header("X-Agent-Instance-Id", self.instance_id)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            message, payload = _panel_http_error_message(f"Panel HTTP {exc.code} pada {path}", exc)
            raise PanelHttpError(exc.code, message, payload) from exc
        except urllib.error.URLError as exc:
            raise PanelHttpError(0, f"Koneksi panel gagal pada {path}: {exc.reason}") from exc

    def call401_as_none(self, method: str, path: str, payload: dict | None = None):
        try:
            return self.call(method, path, payload)
        except PanelHttpError as exc:
            if exc.status == 401:
                return None
            raise

    def download(self, path: str, dest: Path) -> str:
        """Unduh satu file project; kembalikan SHA-256 isi terunduh."""
        import hashlib
        from urllib.parse import quote

        request = urllib.request.Request(f"{self.base}/api/agent3/project/file?path={quote(path)}")
        request.add_header("X-Agent-Token", self.token)
        if self.instance_id:
            request.add_header("X-Agent-Instance-Id", self.instance_id)
        digest = hashlib.sha256()
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            response_ctx = urllib.request.urlopen(request, timeout=300)
        except urllib.error.HTTPError as exc:
            message, payload = _panel_http_error_message(f"Panel HTTP {exc.code} saat mengunduh {path}", exc)
            raise PanelHttpError(exc.code, message, payload) from exc
        except urllib.error.URLError as exc:
            raise PanelHttpError(0, f"Koneksi panel gagal saat mengunduh {path}: {exc.reason}") from exc
        with response_ctx as response, dest.open("wb") as out:
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                out.write(chunk)
        return digest.hexdigest()

    def upload_bytes(self, url_path: str, data: bytes, *, headers: dict | None = None, timeout: float = 300):
        """Kirim satu chunk kecil (beberapa MB) sebagai body request."""
        request = urllib.request.Request(f"{self.base}{url_path}", data=data, method="POST")
        request.add_header("X-Agent-Token", self.token)
        if self.instance_id:
            request.add_header("X-Agent-Instance-Id", self.instance_id)
        request.add_header("Content-Type", "application/octet-stream")
        request.add_header("Content-Length", str(len(data)))
        for key, value in (headers or {}).items():
            request.add_header(key, str(value))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            message, payload = _panel_http_error_message(f"Panel HTTP {exc.code} pada {url_path}", exc)
            raise PanelHttpError(exc.code, message, payload) from exc
        except urllib.error.URLError as exc:
            raise PanelHttpError(0, f"Koneksi panel gagal pada {url_path}: {exc.reason}") from exc

    def upload_file(self, url_path: str, source: Path, *, content_type: str = "application/zip", timeout: float = 600):
        """Unggah satu file besar secara streaming (tanpa memuat ke RAM)."""
        size = source.stat().st_size
        with source.open("rb") as handle:
            request = urllib.request.Request(f"{self.base}{url_path}", data=handle, method="POST")
            request.add_header("X-Agent-Token", self.token)
            if self.instance_id:
                request.add_header("X-Agent-Instance-Id", self.instance_id)
            request.add_header("Content-Type", content_type)
            request.add_header("Content-Length", str(size))
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    raw = response.read().decode("utf-8", "replace")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                message, payload = _panel_http_error_message(f"Panel HTTP {exc.code} saat mengunggah {url_path}", exc)
                raise PanelHttpError(exc.code, message, payload) from exc
            except urllib.error.URLError as exc:
                raise PanelHttpError(0, f"Koneksi panel gagal saat mengunggah {url_path}: {exc.reason}") from exc

    def upload_delta(self, source: Path, payload: dict, *, timeout: float = 300):
        """Kirim paket delta project (ZIP berisi file + deklarasi
        `.koch-delta.json` di body). Parameter ``payload`` dipertahankan
        untuk kompatibilitas pemanggil/mock; ia TIDAK dikirim lewat header
        (penyebab HTTP 400 header-too-large pada delta besar)."""
        size = source.stat().st_size
        with source.open("rb") as handle:
            request = urllib.request.Request(
                f"{self.base}/api/agent3/project/delta", data=handle, method="POST"
            )
            request.add_header("X-Agent-Token", self.token)
            if self.instance_id:
                request.add_header("X-Agent-Instance-Id", self.instance_id)
            request.add_header("Content-Type", "application/zip")
            request.add_header("Content-Length", str(size))
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    raw = response.read().decode("utf-8", "replace")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                message, payload = _panel_http_error_message(f"Panel HTTP {exc.code} saat mengirim delta project", exc)
                raise PanelHttpError(exc.code, message, payload) from exc
            except urllib.error.URLError as exc:
                raise PanelHttpError(0, f"Koneksi panel gagal saat mengirim delta project: {exc.reason}") from exc

    def download_to(self, url_path: str, dest: Path, on_progress=None, should_abort=None) -> None:
        """Unduh satu arsip besar secara streaming dengan progres."""
        request = urllib.request.Request(f"{self.base}{url_path}")
        request.add_header("X-Agent-Token", self.token)
        if self.instance_id:
            request.add_header("X-Agent-Instance-Id", self.instance_id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            response_ctx = urllib.request.urlopen(request, timeout=600)
        except urllib.error.HTTPError as exc:
            message, payload = _panel_http_error_message(f"Panel HTTP {exc.code} saat mengunduh {url_path}", exc)
            raise PanelHttpError(exc.code, message, payload) from exc
        except urllib.error.URLError as exc:
            raise PanelHttpError(0, f"Koneksi panel gagal saat mengunduh {url_path}: {exc.reason}") from exc
        done = 0
        with response_ctx as response, dest.open("wb") as out:
            total = int(response.headers.get("Content-Length") or 0) or None
            while True:
                if should_abort and should_abort():
                    raise RuntimeError("Transfer project dibatalkan (Stop/shutdown).")
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(done, total)


def _load_or_create_instance_id(config_dir: Path) -> str:
    """Instance id stabil per instalasi Runner di VM ini.

    Dibuat sekali lalu disimpan di config_dir; restart proses memakai id
    yang sama, jadi panel dapat membedakan "instance lama reconnect"
    dari "instance baru". Diatur sebelum PanelClient agar semua request
    (register/poll/events/download) membawa identitas yang sama.
    """
    path = config_dir / "instance-id"
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if 8 <= len(existing) <= 64:
            return existing
    except OSError:
        pass
    new_id = uuid.uuid4().hex
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(new_id, encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
    return new_id


def coerce_node_major(value) -> int | None:
    """Major Node.js dari config panel (20..25); None bila otomatis/tidak valid."""
    try:
        major = int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return major if major in {20, 21, 22, 23, 24, 25} else None


def cpu_percent_from_samples(prev_ticks: int, cur_ticks: int, elapsed_s: float, cpu_count: int) -> float | None:
    """Persentase CPU (kapasitas total mesin) dari dua sampel waktu proses.

    Ticks adalah satuan 100ns (FILETIME Windows). Hasil dibulatkan 1
    desimal. Sampel mundur/0 → None.
    """
    if elapsed_s <= 0 or cpu_count <= 0:
        return None
    delta_s = (cur_ticks - prev_ticks) / 10_000_000.0
    if delta_s < 0:
        return None
    return round(min(100.0, delta_s / elapsed_s / cpu_count * 100.0), 1)


def _process_time_ticks(pid: int) -> int | None:
    """Kernel+user time proses (satuan 100ns) via GetProcessTimes, Windows."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            creation, exit_t, kernel_t, user_t = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            ok = kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel_t), ctypes.byref(user_t)
            )
            if not ok:
                return None
            total = 0
            for ft in (kernel_t, user_t):
                total += (ft.dwHighDateTime << 32) | ft.dwLowDateTime
            return total
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


class _DependencyZipStream:
    """ZIP non-seekable: header tidak ditulis ulang, SHA dihitung sambil menulis."""

    def __init__(self, output, limit):
        import hashlib

        self.output = output
        self.digest = hashlib.sha256()
        self.size = 0
        self.limit = limit

    def write(self, data):
        if self.size + len(data) > self.limit:
            raise RuntimeError("Cache dependency melebihi batas ukuran ZIP.")
        written = self.output.write(data)
        self.digest.update(data)
        self.size += written
        return written

    def tell(self):
        return self.size

    def flush(self):
        self.output.flush()


class KochRunner:
    def __init__(self, config: dict):
        self.config = config
        self.instance_id = _load_or_create_instance_id(Path(config.get("config_dir") or "."))
        self.panel = PanelClient(config["panel_url"], config["token"], instance_id=self.instance_id)
        self._auth_fatal = False
        self._command_thread: threading.Thread | None = None
        self.project_dir = Path(config.get("project_dir") or r"C:\KochengsdexData\bot-project")
        self.repo_root = Path(config.get("repo_root") or "")
        self.run_id = str(config.get("run_id") or os.environ.get("GITHUB_RUN_ID") or "")
        self.stop_file = Path(config.get("config_dir") or ".") / "stop"
        self._log_lock = threading.Lock()
        self._logs_ready = threading.Event()
        self._flush_lock = threading.Lock()
        self._log_queue: list[dict] = []
        self._shutdown = threading.Event()
        # Diminta pengguna lewat tombol Stop saat start/install masih
        # berjalan: proses anak yang sedang berjalan dihentikan dan
        # perintah aktif dibatalkan (bukan ditunggu sampai selesai).
        self._stop_requested = threading.Event()
        self._install_lock = threading.Lock()
        self._output_tail: list[str] = []
        self._node_version_cache: dict[str, str | None] = {}
        self._python_version_cache: dict[str, str | None] = {}
        self._node_selection_cache: dict[str, str | None] = {}
        self._bot_lock = threading.Lock()
        self._bot_proc: subprocess.Popen | None = None
        self._bot_status = "offline"
        self._bot_error: str | None = None
        self._bot_exit_code: int | None = None
        self._bot_started_at: str | None = None
        self._bot_runtime: str | None = None
        self._active_session: dict | None = None
        self._bot_output_tail: list[str] = []
        self._bot_reader_threads: list[threading.Thread] = []
        self._start_env_overrides: dict[str, str] = {}
        self._prestart_pending: bool = False
        self._preferred_node_major: int | None = None
        self._preferred_python_version: str | None = None
        self._deps_cache_enabled = bool(config.get("deps_cache_enabled", True))
        self._deps_watchers = threading.BoundedSemaphore(2)
        self._deps_cache_max_mb = int(config.get("deps_cache_max_mb") or 512)
        self._cpu_sample: tuple[int, float, int] | None = None  # (pid, monotonic, ticks 100ns)
        self._stdin_lock = threading.Lock()
        self._session_id = None
        self._project_baseline: dict[str, dict] | None = None
        self._baseline_version_id = ""
        self._delta_thread: threading.Thread | None = None
        self._delta_lock = threading.Lock()
        self._runtime_lock = threading.RLock()
        self._runtime_project = None
        self._runtime_revision = None
        self._runtime_fingerprint = None
        self._runtime_files = {}
        self._runtime_protected_rels = None
        self._exit_reason = "shutdown"
        self._auto_start_done = False
        self._auto_start_attempts = 0
        self._auto_start_next_at = 0.0
        self._auto_start_was_enabled = False
        self._auto_start_thread: threading.Thread | None = None
        self._ffmpeg_ensure_attempted = False
        self._session_delete_in_progress = False
        self._last_command_result: dict | None = None
        self._status_file = Path(config.get("config_dir") or ".") / "status.json"

    # -- logging/events ----------------------------------------------------
    def emit(self, line: str, stream: str = "system") -> None:
        stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        with self._log_lock:
            self._log_queue.append({"ts": stamp, "stream": stream, "line": str(line)[:2000]})
            if len(self._log_queue) == 1:
                self._logs_ready.set()
            if len(self._log_queue) > 500:
                del self._log_queue[: len(self._log_queue) - 500]

    def _drain_logs(self) -> list[dict]:
        with self._log_lock:
            drained = self._log_queue[:200]
            # Sisanya tetap di antrean untuk flush berikutnya — membuang
            # baris di atas batas batch menghilangkan output bot persis
            # saat proses mati cepat dan menghasilkan banyak baris.
            self._log_queue = self._log_queue[200:]
            if not self._log_queue:
                self._logs_ready.clear()
            return drained

    def _mem_mb(self, pid: int | None) -> float | None:
        if not pid:
            return None
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
            # Format CSV: "node.exe","1234","Console","1","12,340 K"
            # Field terakhir berisi angka ribuan dengan koma — tangkap
            # dengan regex dari akhir string, bukan split koma mentah.
            import re

            match = re.search(r'"?([\d,]+)\s*K"?\s*$', out.strip())
            if match:
                return round(int(match.group(1).replace(",", "")) / 1024, 1)
        except Exception:
            return None
        return None

    def _status_block(self) -> dict:
        pid = self._bot_proc.pid if self._bot_proc and self._bot_proc.poll() is None else None
        return {
            "bot_status": self._bot_status,
            "pid": pid,
            "started_at": self._bot_started_at,
            "exit_code": self._bot_exit_code,
            "error": self._bot_error,
            "cpu_percent": self._cpu_percent(pid),
            "mem_mb": self._mem_mb(pid),
            "mem_percent": self._mem_percent(),
            # Identitas sesi yang benar-benar dipakai script aktif
            # (ditentukan saat verifikasi Start): panel menandai entri
            # arsip pada path ini sebagai sesi aktif per project.
            "active_session": self._active_session,
        }

    def _cpu_percent(self, pid: int | None) -> float | None:
        """CPU proses bot (%) dari delta waktu proses antar-sampel.

        Sampling mengikuti nhịp flush status (~3 dtk): baca kernel+user
        time proses lewat GetProcessTimes (Windows), hitung delta.
        Nilai pertama / proses baru / platform non-Windows → None
        (panel menampilkan "—", bukan angka palsu).
        """
        if not pid:
            self._cpu_sample = None
            return None
        ticks = _process_time_ticks(pid)
        now = time.monotonic()
        prev = self._cpu_sample
        self._cpu_sample = (pid, now, ticks) if ticks is not None else None
        if ticks is None or prev is None or prev[0] != pid:
            return None
        elapsed = now - prev[1]
        if elapsed <= 0:
            return None
        return cpu_percent_from_samples(prev[2], ticks, elapsed, os.cpu_count() or 1)

    def _mem_percent(self) -> float | None:
        """Persentase RAM mesin yang dipakai (untuk konteks metrik bot)."""
        if not sys.platform.startswith("win"):
            return None
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return None
            if not stat.ullTotalPhys:
                return None
            used = stat.ullTotalPhys - stat.ullAvailPhys
            return round(used * 100.0 / stat.ullTotalPhys, 1)
        except Exception:
            return None

    def _write_status_file(self) -> None:
        """Status lokal untuk GUI Kocheng Runner (tanpa token)."""
        try:
            payload = {
                "version": AGENT_VERSION,
                "instance_id": self.instance_id,
                "connected": True,
                "bot_status": self._bot_status,
                "bot_pid": self._bot_proc.pid if self._bot_proc and self._bot_proc.poll() is None else None,
                "bot_runtime": self._bot_runtime,
                "session_id": self._session_id,
                "run_id": self.run_id,
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            tmp = self._status_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self._status_file)
        except Exception:
            pass

    def _flush_events(self, *, logs_only: bool = False) -> bool:
        """Serialisasi pengiriman agar urutan log tetap sesuai dengan stdout."""
        if not self._flush_lock.acquire(blocking=False):
            return True
        try:
            data = {"instance_id": self.instance_id, "logs": self._drain_logs()}
            if not logs_only:
                data["status"] = self._status_block()
            elif not data["logs"]:
                return True
            result = self.panel.call401_as_none("POST", "/api/agent3/events", data)
            if result is not None and not logs_only:
                self._write_status_file()
            return result is not None
        except Exception:
            return True
        finally:
            self._flush_lock.release()

    def flusher_loop(self) -> None:
        next_status = 0.0
        while not self._shutdown.is_set():
            remaining = next_status - time.monotonic()
            if remaining > 0 and self._logs_ready.wait(min(remaining, 0.5)):
                # Gabungkan keluaran singkat dan batasi laju saat stdout padat.
                if self._shutdown.wait(0.35):
                    break
            full = time.monotonic() >= next_status
            if not full and not self._logs_ready.is_set():
                continue
            if not self._flush_events(logs_only=not full):
                self.emit("Panel menolak token agent (401); menghentikan agent.")
                self._auth_fatal = True
                self._shutdown.set()
                return
            if full:
                next_status = time.monotonic() + 3

    def _ffmpeg_bin_dirs(self) -> list[Path]:
        """Direktori bin FFmpeg global: instalasi mesin setup.ps1 lebih
        dulu, lalu cadangan per-pengguna (dipakai self-heal bila folder
        mesin tidak bisa ditulis)."""
        dirs = [FFMPEG_BIN_DIR]
        local = os.environ.get("LOCALAPPDATA") or ""
        if local:
            dirs.append(Path(local) / "Kochengsdex" / "ffmpeg" / "bin")
        return dirs

    def _ensure_ffmpeg(self) -> None:
        """Pastikan ffmpeg + ffprobe bisa ditemukan proses bot.

        Urutan: instalasi terpin sesi (setup.ps1) -> ffmpeg/ffprobe
        yang sudah ada di PATH anak -> unduh build terpin yang sama
        dan pasang (hanya sekali per proses runner, dieksekusi di luar
        _bot_lock dari start_bot). Kegagalan hanya dicatat ke log
        console: bot tetap distart, fitur ffmpeg-nya yang gagal —
        sesi tidak boleh mati karena unduhan opsional ini.
        """
        try:
            for bin_dir in self._ffmpeg_bin_dirs():
                if ffmpeg_ready_in(bin_dir):
                    self._ffmpeg_ensure_attempted = True
                    self._media_bin = bin_dir
                    self.emit(f"FFmpeg {FFMPEG_VERSION} siap di {bin_dir}.")
                    return
            windows = sys.platform.startswith("win")
            for entry in self._child_env().get("PATH", "").split(os.pathsep):
                if not os.path.isabs(entry):
                    continue
                tools = [Path(entry) / (name + (".exe" if windows else "")) for name in ("ffmpeg", "ffprobe")]
                if not all(p.is_file() for p in tools):
                    continue
                versions = [_ffmpeg_version_tuple(p) for p in tools]
                if all(versions) and (not windows or all(map(_ffmpeg_version_satisfies, versions))):
                    self._media_bin = Path(entry)
                    self.emit(f"FFmpeg dan FFprobe dari PATH sesi dipakai ({entry}).")
                    return
            if not windows:
                self.emit("WARNING: FFmpeg/FFprobe sistem tidak tersedia di PATH.", "stderr")
                return
            if self._ffmpeg_ensure_attempted:
                return
            self._ffmpeg_ensure_attempted = True
            self.emit("FFmpeg belum tersedia; mengunduh build terpin Kochengsdex ...")
            targets = self._ffmpeg_bin_dirs()
            last_error: Exception | None = None
            with tempfile.TemporaryDirectory(prefix="koch-ffmpeg-") as tmp:
                zip_path = Path(tmp) / "ffmpeg.zip"
                _download_ffmpeg(zip_path, self._shutdown, self.emit)
                for target in targets:
                    if install_ffmpeg_zip(zip_path, target) and ffmpeg_ready_in(target):
                        self._media_bin = target
                        self.emit(f"FFmpeg {FFMPEG_VERSION} terpasang di {target} (checksum terverifikasi).")
                        return
                    last_error = RuntimeError(f"Pemasangan atau verifikasi FFmpeg/FFprobe gagal di {target}")
            self.emit(
                f"WARNING: FFmpeg tidak dapat dipasang otomatis sesi ini ({last_error}); "
                "bot tetap dijalankan, fitur yang membutuhkan ffmpeg mungkin gagal sampai sesi berikutnya.",
                "stderr",
            )
        except Exception as exc:
            self.emit(f"WARNING: pemeriksaan FFmpeg gagal ({exc}); bot tetap dijalankan.", "stderr")

    def _child_env(self) -> dict[str, str]:
        """Env proses anak: cache browser persisten di akar data sesi,
        ditambah PATH yang menjamin ffmpeg/ffprobe global ditemukan
        bot Node (`child_process`) maupun Python (`subprocess`) tanpa
        mengubah script bot: direktori bin FFmpeg sesi lebih dulu,
        lalu PATH warisan proses ini, lalu entri PATH mesin dari
        registry yang belum tercakup (dedup, urutan dipertahankan)."""
        env = dict(os.environ)
        try:
            browser_root = self.project_dir.parent / "browser-cache"
            env["PUPPETEER_CACHE_DIR"] = str(browser_root / "puppeteer")
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_root / "playwright")
            env["PIP_CACHE_DIR"] = str(self.project_dir.parent / "pip-cache")
        except Exception:
            pass
        entries: list[str] = []
        seen: set[str] = set()

        def _add(raw: str) -> None:
            entry = (raw or "").strip().strip('"')
            if not entry:
                return
            key = entry.rstrip("\\/").lower()
            if key in seen:
                return
            seen.add(key)
            entries.append(entry)

        if getattr(self, "_media_bin", None):
            _add(str(self._media_bin))
        for bin_dir in self._ffmpeg_bin_dirs():
            if bin_dir.is_dir():
                _add(str(bin_dir))
        for entry in env.get("PATH", "").split(os.pathsep):
            _add(entry)
        for entry in _machine_path_entries():
            _add(entry)
        if entries:
            env["PATH"] = os.pathsep.join(entries)
        return env

    def _run_stream(self, cmd: list[str], cwd: Path, timeout: float = 900, on_proc=None, env=None) -> int:
        """Jalankan perintah dengan output streaming DAN deadline nyata.

        Deadline tidak boleh hanya diperiksa saat ada baris output: proses
        yang diam (mis. transfer menggantung tanpa output) harus tetap
        di-kill saat timeout tercapai. Reader dipindah ke thread dengan
        queue; loop utama menunggu dengan timeout singkat.
        """
        import queue as _queue

        self.emit("$ " + " ".join(cmd))
        self._output_tail = []
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        if on_proc is not None:
            try:
                on_proc(proc)
            except Exception:
                pass
        lines: _queue.Queue[str | None] = _queue.Queue()

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    lines.put(line)
            except Exception:
                pass
            finally:
                lines.put(None)

        threading.Thread(target=_reader, daemon=True).start()
        deadline = time.monotonic() + timeout
        while True:
            if self._stop_requested.is_set():
                self._terminate_proc_tree(proc)
                raise InterruptedError(f"Proses dihentikan oleh pengguna (Stop): {' '.join(map(str, cmd[:2]))}")
            if self._shutdown.is_set():
                # Sesi berakhir/shutdown di tengah proses anak: jangan
                # biarkan anak yatim dan jangan laporkan seolah selesai.
                # Matikan pohon proses, lalu laporkan interrupted; status
                # akhir ditulis pemanggil dari exception ini.
                self._terminate_proc_tree(proc)
                raise InterruptedError(f"Proses dihentikan karena sesi berakhir/shutdown: {' '.join(map(str, cmd[:2]))}")
            if time.monotonic() > deadline:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=10)
                except Exception:
                    pass
                raise TimeoutError(f"Perintah timeout setelah {int(timeout)} detik: {' '.join(cmd[:2])}")
            try:
                item = lines.get(timeout=1)
            except _queue.Empty:
                if proc.poll() is not None:
                    # Proses selesai; reader akan mengirim None sebentar.
                    try:
                        item = lines.get(timeout=2)
                    except _queue.Empty:
                        break
                else:
                    continue
            if item is None:
                break
            clean = item.rstrip("\n")
            self._output_tail.append(clean)
            if len(self._output_tail) > 120:
                del self._output_tail[: len(self._output_tail) - 120]
            self.emit(clean, "stdout")
        return proc.wait(timeout=30)

    @staticmethod
    def _terminate_proc_tree(proc: subprocess.Popen) -> None:
        """Matikan proses anak beserta pohonnya (npm/pip di Windows)."""
        try:
            if proc.poll() is not None:
                return
        except Exception:
            return
        if sys.platform.startswith("win"):
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=15,
                )
            except Exception:
                pass
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            pass

    def _which(self, name: str) -> str | None:
        found = shutil.which(name)
        if found:
            return found
        if name == "npm":
            return shutil.which("npm.cmd")
        return None

    def _venv_python(self, base: Path | None = None) -> Path:
        return (base or self.project_dir) / ".venv" / "Scripts" / "python.exe"

    def _pip_cache_dir(self) -> Path:
        """Cache pip persisten sesi (ikut snapshot panel)."""
        cache = self.project_dir.parent / "pip-cache"
        try:
            cache.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return cache

    def _python_version_of(self, exe: str | Path) -> str | None:
        key = str(exe)
        if key in self._python_version_cache:
            return self._python_version_cache[key]
        version: str | None = None
        try:
            out = subprocess.run([key, "--version"], capture_output=True, text=True, timeout=20)
            parsed = parse_node_version((out.stdout or "") + (out.stderr or ""))
            if parsed is not None:
                version = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
        except Exception:
            version = None
        self._python_version_cache[key] = version
        return version

    def _validate_python_deps(
        self, venv_python: Path, dist_names: list[str], degraded: set[str]
    ) -> tuple[str | None, list[str]]:
        """Distribusi wajib harus benar-benar terpasang DAN bisa di-import.

        Nama modul import dicari dari metadata distribusi
        (packages_distributions: modul→distribusi), bukan diasumsikan
        sama dengan nama PyPI (Pillow→PIL, PyYAML→yaml, dst). Distribusi
        yang hilang/gagal import SELALU kegagalan — termasuk yang masuk
        daftar `degraded` (alasan degradasi dari fase instalasi dicantumkan
        pada pesan); degradasi tidak pernah mengubah package wajib
        menjadi opsional. Hasil `pip check` dilaporkan sebagai peringatan.
        """
        names = [n for n in dict.fromkeys(dist_names) if n]
        if not names:
            return None, []
        script = (
            "import json,subprocess,sys\n"
            "from importlib import metadata\n"
            "missing=[]; import_errors=[]\n"
            "try:\n"
            " dist_map=metadata.packages_distributions()\n"
            "except Exception:\n"
            " dist_map={}\n"
            "mods_by_dist={}\n"
            "for _mod,_dists in dist_map.items():\n"
            " for _d in _dists:\n"
            "  mods_by_dist.setdefault(str(_d).lower(),[]).append(_mod)\n"
            "for name in json.loads(sys.argv[1]):\n"
            " try:\n"
            "  metadata.version(name)\n"
            " except Exception:\n"
            "  missing.append(name); continue\n"
            " candidates=mods_by_dist.get(name.lower()) or [name.replace('-','_').replace('.','_')]\n"
            " ok=False; last=''\n"
            " for cand in candidates:\n"
            "  try:\n"
            "   __import__(cand); ok=True; break\n"
            "  except Exception as exc:\n"
            "   last=f'{cand}: {type(exc).__name__}: {exc}'\n"
            " if not ok:\n"
            "  import_errors.append(f'{name} ({last})')\n"
            "pip_lines=[]\n"
            "try:\n"
            " _r=subprocess.run([sys.executable,'-m','pip','check'],capture_output=True,text=True,timeout=60)\n"
            " pip_lines=[ln for ln in ((_r.stdout or '')+(_r.stderr or '')).splitlines() if ln.strip()]\n"
            " pip_ok=(_r.returncode==0)\n"
            "except Exception as _e:\n"
            " pip_lines=[f'pip check gagal dijalankan: {_e}']; pip_ok=False\n"
            "print('VALIDATION_JSON '+json.dumps({'missing':missing,'importErrors':import_errors,'pipCheckOk':pip_ok,'pipCheck':pip_lines[:8]}))\n"
        )
        script_path = Path(self.config.get("config_dir") or ".") / "validate-python-deps.py"
        try:
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text(script, encoding="utf-8")
            out = subprocess.run(
                [str(venv_python), str(script_path), json.dumps(names)],
                capture_output=True,
                text=True,
                timeout=120,
            )
        except Exception as exc:
            return f"Validasi dependency Python gagal dijalankan: {exc}", []
        result_line = None
        for line in (out.stdout or "").splitlines():
            if line.startswith("VALIDATION_JSON "):
                result_line = line[len("VALIDATION_JSON "):]
        if result_line is None:
            snippet = ((out.stderr or "") + (out.stdout or "")).strip().splitlines()
            return "Validasi dependency Python tidak menghasilkan laporan: " + (
                snippet[-1][:300] if snippet else f"exit {out.returncode}"
            ), []
        try:
            report = json.loads(result_line)
        except ValueError:
            return "Laporan validasi dependency Python rusak.", []
        missing = [str(m) for m in (report.get("missing") or [])]
        import_errors = [str(m) for m in (report.get("importErrors") or [])]
        warnings: list[str] = []
        if not report.get("pipCheckOk", True):
            warnings += [f"pip check venv: {ln}" for ln in (report.get("pipCheck") or [])]
        hard_names = list(dict.fromkeys([*missing, *[e.split(" (", 1)[0] for e in import_errors]]))
        if hard_names:
            pyver = self._python_version_of(venv_python) or "?"
            reasons = []
            degraded_lower = {str(d).lower(): str(d) for d in degraded}
            for entry in import_errors:
                if entry.split(" (", 1)[0].lower() in degraded_lower:
                    reasons.append(entry)
            parts = [
                f"Dependency Python wajib gagal divalidasi di venv (Python {pyver}): "
                + ", ".join(sorted(hard_names)[:12])
            ]
            if reasons:
                parts.append("Penyebab import: " + "; ".join(reasons[:4])[:300])
            if any(h.lower() == "aiogram" for h in hard_names):
                parts.append(
                    "aiogram tidak terpasang: bila requirements mematok aiogram 2.x, "
                    "aiohttp 3.8.x tidak punya wheel CPython 3.12+ — pilih Python 3.11 "
                    "untuk bot ini (wheel cp311 tersedia, API 2.x tetap sama)"
                )
            degraded_hits = [str(degraded[k]) for k in degraded if str(k).lower() in {h.lower() for h in hard_names}]
            if degraded_hits:
                parts.append("Penyebab instalasi: " + "; ".join(degraded_hits[:4])[:300])
            return " | ".join(parts), warnings
        return None, warnings

    def _fetch_manifest(self) -> dict:
        """Minta manifest dengan retry terbatas (timeout per percobaan)."""
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                return self.panel.call("GET", "/api/agent3/project/manifest", timeout=30)
            except PanelHttpError as exc:
                if exc.status in (401,403,409):
                    raise
                last_exc = exc
                self.emit(f"Permintaan manifest gagal (percobaan {attempt + 1}/3): {exc}", "stderr")
                if attempt < 2:
                    self._shutdown.wait(2 * (attempt + 1))
        raise RuntimeError(f"Manifest project tidak dapat diterima setelah 3 percobaan: {last_exc}")

    def _copy_reusable_files(self, staging: Path, files: list[dict]) -> set[str]:
        """Salin file lokal yang checksum-nya masih sama dengan manifest.

        RDP runner adalah working copy: saat deploy ulang setelah sesi
        berganti, sebagian besar file tidak berubah. Menyalin file yang
        sudah terverifikasi menghindari unduhan ulang penuh; hanya file
        baru/berubah yang diunduh. File rusak/berbeda tidak pernah dipakai.
        """
        import hashlib

        reused: set[str] = set()
        if not self.project_dir.is_dir():
            return reused
        for entry in files:
            rel = str(entry.get("path") or "").replace("\\", "/")
            parts = [p for p in rel.split("/") if p not in ("", ".")]
            if not parts or ".." in parts or rel.startswith("/"):
                continue
            source = self.project_dir.joinpath(*parts)
            try:
                if not source.is_file() or source.is_symlink():
                    continue
                if entry.get("size") is not None and int(entry["size"]) != source.stat().st_size:
                    continue
                digest = hashlib.sha256()
                with source.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                if entry.get("sha256") and digest.hexdigest() != entry["sha256"]:
                    continue
                target = staging.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                reused.add(rel)
            except OSError:
                continue
        return reused

    def _download_project_files(self, entries: list[dict], staging: Path, total_files: int) -> int:
        """Unduh file tertentu (delta) ke staging dengan verifikasi SHA-256."""
        downloaded = 0
        for index, entry in enumerate(entries, start=1):
            rel = str(entry.get("path") or "").replace("\\", "/")
            parts = [p for p in rel.split("/") if p not in ("", ".")]
            if not parts or ".." in parts or rel.startswith("/"):
                raise RuntimeError(f"Path tidak aman dalam manifest: {rel}")
            if total_files <= 50 or index % 25 == 0 or index == len(entries):
                pct = int(index * 100 / max(1, len(entries)))
                self.emit(f"Mengunduh file project {index}/{len(entries)} ({pct}%)")
            dest = staging.joinpath(*parts)
            digest = self.panel.download("/".join(parts), dest)
            if entry.get("sha256") and digest != entry["sha256"]:
                raise RuntimeError(f"Verifikasi SHA-256 gagal untuk {rel}; deployment dibatalkan.")
            downloaded += 1
        return downloaded

    def _state_url(self, project, revision):
        return f'/api/agent3/project/runtime?project={int(project)}&revision={revision}'

    def _runtime_marker_path(self):
        return self.project_dir.parent / '.koch-runtime-owner.json'

    def _write_runtime_marker(self):
        try:
            self._runtime_marker_path().write_text(json.dumps(
                {'project': self._runtime_project, 'revision': self._runtime_revision}), encoding='utf-8')
        except OSError:
            pass

    def _load_runtime_marker(self):
        try:
            data = json.loads(self._runtime_marker_path().read_text(encoding='utf-8'))
            if isinstance(data.get('project'), int):
                self._runtime_project = data['project']
            if isinstance(data.get('revision'), str):
                self._runtime_revision = data['revision']
        except (OSError, ValueError, TypeError):
            pass

    def _runtime_files_from_archive(self, archive):
        prefix = _RUNTIME_PREFIX
        sidecar = _RUNTIME_SIDECAR
        with zipfile.ZipFile(archive) as z:
            if sidecar in z.namelist():
                data = json.loads(z.read(sidecar))
                files = data.get('files') if isinstance(data, dict) else None
                if not isinstance(files, dict):
                    raise ValueError('Manifest revisi runtime tidak valid.')
                result = {}
                for key, value in files.items():
                    if not isinstance(value, dict):
                        raise ValueError('Manifest revisi runtime tidak valid.')
                    meta = {
                        'seq': int(value.get('seq') or 0),
                        'digest': str(value.get('digest') or ''),
                    }
                    role = str(value.get('role') or '').lower()
                    if role in {'sqlite', 'session', 'state', 'asset', 'transient'}:
                        meta['role'] = role
                    result[str(key)] = meta
                return result
            result = {}
            with tempfile.TemporaryDirectory(prefix='koch-runtime-legacy-') as tmp:
                for info in z.infolist():
                    if info.is_dir() or info.filename == sidecar:
                        continue
                    if not info.filename.startswith(prefix):
                        continue
                    rel = info.filename[len(prefix):]
                    tmp_path = Path(tmp) / 'entry'
                    with z.open(info) as src, tmp_path.open('wb') as out:
                        shutil.copyfileobj(src, out)
                    sqlite = _sqlite_header(tmp_path)
                    result[rel] = {
                        'seq': 1,
                        'digest': _runtime_entry_digest(tmp_path, sqlite),
                    }
            return result

    def _manifest_protected_rels(self) -> set[str]:
        manifest = self._runtime_files or {}
        rels = []
        for rel in manifest:
            try:
                _runtime_rel_parts(rel)
            except RuntimeError:
                continue
            rels.append(rel)
        creds_dirs = _creds_dirs_from_relpaths(rels)
        protected: set[str] = set()
        known_roles = {'sqlite', 'session', 'state', 'asset', 'transient'}
        for rel in rels:
            meta = manifest.get(rel) or {}
            role = str(meta.get('role') or '').lower()
            if role not in known_roles:
                role = _runtime_path_role(rel, creds_dirs)
            if role in _PROTECTED_RUNTIME_ROLES:
                protected.add(rel)
        return protected

    @staticmethod
    def _runtime_zip_entry_sqlite(z, info) -> bool:
        if int(info.file_size or 0) < len(_SQLITE_MAGIC):
            return False
        try:
            with z.open(info) as stream:
                return stream.read(len(_SQLITE_MAGIC)) == _SQLITE_MAGIC
        except Exception:
            return False

    def _runtime_archive_protected(self, z, files_map):
        raw_entries = []
        sidecars = {}
        for info in z.infolist():
            if info.is_dir():
                continue
            name = info.filename
            if name == _RUNTIME_SIDECAR:
                continue
            if not name.startswith(_RUNTIME_PREFIX):
                raise RuntimeError('Entri database tidak aman.')
            rel = name[len(_RUNTIME_PREFIX):]
            parts = _runtime_rel_parts(rel)
            leaf = parts[-1].lower()
            if leaf.endswith(_RUNTIME_SIDECAR_SUFFIXES):
                sidecars[rel] = info
                continue
            raw_entries.append((rel, info, parts))
        creds_dirs = _creds_dirs_from_relpaths([rel for rel, _, _ in raw_entries])
        protected = {}
        for rel, info, parts in raw_entries:
            sqlite = parts[-1].lower().endswith(_RUNTIME_DB_EXT) or self._runtime_zip_entry_sqlite(z, info)
            role = _runtime_path_role(rel, creds_dirs, sqlite=sqlite)
            if role in _PROTECTED_RUNTIME_ROLES:
                protected[rel] = (info, sqlite, role)
        return protected, sidecars

    def _runtime_restore_entry(self, z, info, rel, sqlite, sidecars, files_map,
                               target_root, workdir):
        meta = files_map.get(rel)
        if not isinstance(meta, dict):
            raise RuntimeError(f'Manifest database tidak memuat {rel}.')
        raw_path = workdir / ('entry-' + uuid.uuid4().hex)
        with z.open(info) as src, raw_path.open('wb') as out:
            shutil.copyfileobj(src, out, 1024 * 1024)
        if not raw_path.stat().st_size:
            raise RuntimeError('Database hasil restore kosong.')
        if _runtime_entry_digest(raw_path, sqlite) != meta.get('digest'):
            raise RuntimeError(f'Digest database tidak cocok: {rel}')
        dest = target_root.joinpath(*rel.split('/'))
        if target_root.resolve() not in dest.resolve().parents:
            raise RuntimeError('Entri database tidak aman.')
        dest.parent.mkdir(parents=True, exist_ok=True)
        if sqlite:
            side_root = workdir / ('side-' + uuid.uuid4().hex)
            side_root.mkdir()
            main = side_root / Path(rel).name
            os.replace(raw_path, main)
            for suffix in _RUNTIME_SIDECAR_SUFFIXES:
                side_info = sidecars.get(rel + suffix)
                if side_info is None:
                    continue
                side_path = workdir / ('sidecar-' + uuid.uuid4().hex)
                with z.open(side_info) as src, side_path.open('wb') as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                side_meta = files_map.get(rel + suffix)
                if isinstance(side_meta, dict):
                    if _runtime_entry_digest(side_path, False) != side_meta.get('digest'):
                        raise RuntimeError(f'Digest database tidak cocok: {rel}{suffix}')
                shutil.move(str(side_path), str(main) + suffix)
            _snapshot_database(main, dest)
            return
        temp_dest = dest.parent / ('.restore-' + uuid.uuid4().hex + '.tmp')
        try:
            shutil.copyfile(raw_path, temp_dest)
            if _runner_sha256(temp_dest) != meta.get('digest'):
                raise RuntimeError(f'Digest database tidak cocok: {rel}')
            os.replace(temp_dest, dest)
        finally:
            try:
                temp_dest.unlink(missing_ok=True)
            except OSError:
                pass

    def _load_runtime_manifest(self, project, revision):
        if not revision or revision == 'new':
            self._runtime_files = {}
            return
        with tempfile.TemporaryDirectory(dir=self.project_dir.parent, prefix='.runtime-load-') as tmp:
            archive = Path(tmp) / 'runtime.zip'
            self.panel.download_to(self._state_url(project, revision), archive)
            self._runtime_files = self._runtime_files_from_archive(archive)

    def _prepare_runtime_for_deploy(self, project, revision):
        self._load_runtime_marker()
        # Runner baru belum punya workspace lokal untuk disimpan.
        # Pulihkan revisi panel di staging sebelum menetapkan pemilik.
        if self._runtime_project is None and not self.project_dir.exists():
            return False
        if self._runtime_project not in (None, project):
            return False
        self._runtime_project = project
        if revision and revision != 'new':
            if self._runtime_revision and revision != self._runtime_revision:
                raise RuntimeError('Revisi database berbeda. Workspace lama dipertahankan.')
            self._runtime_revision = revision
            if not self._runtime_files:
                self._load_runtime_manifest(project, revision)
        elif not self._runtime_revision:
            self._runtime_revision = 'new'
        self._save_runtime(skip_if_empty=True)
        return True

    def _collect_runtime_sources(self):
        root = self.project_dir.resolve()
        if not root.is_dir():
            raise RuntimeError('Workspace database tidak tersedia.')
        protected_manifest = self._manifest_protected_rels() if self._runtime_revision != 'new' else set()
        creds_dirs = _find_creds_dirs(root)
        sources = {}
        fingerprint = {}
        def incomplete(exc):
            raise RuntimeError('Pemindaian database tidak lengkap.') from exc
        for directory, dirs, files in os.walk(root, onerror=incomplete):
            dirs[:] = [
                d for d in dirs
                if d.lower() not in _REGENERABLE_DIRS and not _is_staging_dir_name(d)
                and not (Path(directory) / d).is_symlink() and not d.startswith('.fm-')
            ]
            for name in files:
                path = Path(directory) / name
                if path.is_symlink():
                    continue
                rel = path.relative_to(root).as_posix()
                if _is_runtime_transient_path(rel):
                    continue
                if name.lower().endswith(_RUNTIME_SIDECAR_SUFFIXES):
                    continue
                if root not in path.resolve().parents:
                    continue
                sqlite = _sqlite_header(path)
                role = _runtime_path_role(rel, creds_dirs, sqlite=sqlite)
                if role not in _PROTECTED_RUNTIME_ROLES:
                    continue
                if _is_creds_related(rel, creds_dirs) and rel not in protected_manifest:
                    continue
                stat = path.stat()
                wal = Path(str(path) + '-wal')
                extra = wal.stat() if sqlite and wal.is_file() else None
                fingerprint[rel] = (
                    stat.st_mtime_ns, stat.st_size,
                    extra and extra.st_mtime_ns, extra and extra.st_size,
                )
                sources[rel] = (path, sqlite, role)
        return sources, fingerprint

    def _recover_runtime_entries(self, root: Path, missing) -> None:
        project = self._runtime_project
        revision = self._runtime_revision
        if not project or not revision or revision == 'new':
            raise RuntimeError('Database lokal hilang. Versi VPS dipertahankan.')
        with tempfile.TemporaryDirectory(dir=root.parent, prefix='.runtime-recover-') as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / 'runtime.zip'
            self.panel.download_to(self._state_url(project, revision), archive)
            with zipfile.ZipFile(archive) as z:
                actual = (
                    hashlib.sha256(z.read(_RUNTIME_SIDECAR)).hexdigest()
                    if _RUNTIME_SIDECAR in z.namelist() else _runner_sha256(archive)
                )
                if actual != revision:
                    raise RuntimeError('Checksum database VPS tidak cocok.')
                files_map = self._runtime_files_from_archive(archive)
                protected, sidecars = self._runtime_archive_protected(z, files_map)
                restored = []
                for rel in sorted(set(missing)):
                    entry = protected.get(rel)
                    if entry is None:
                        continue
                    info, sqlite, _role = entry
                    self._runtime_restore_entry(
                        z, info, rel, sqlite, sidecars, files_map, root, tmp_path
                    )
                    restored.append(rel)
                for rel, (info, sqlite, role) in protected.items():
                    meta = files_map.get(rel) or {}
                    self._runtime_files[rel] = {
                        'seq': int(meta.get('seq') or 0),
                        'digest': str(meta.get('digest') or ''),
                        'role': role,
                    }
                if restored:
                    shown = ', '.join(restored[:5])
                    if len(restored) > 5:
                        shown += f' (+{len(restored) - 5} lainnya)'
                    self.emit(f"State database dipulihkan dari arsip VPS: {shown}.")

    def _save_runtime(self, force=False, skip_if_empty=False):
        with self._runtime_lock:
            if not self._runtime_project or not self._runtime_revision:
                return
            root = self.project_dir.resolve()
            sources, fingerprint = self._collect_runtime_sources()
            if not sources and skip_if_empty:
                return
            expected = self._manifest_protected_rels() if self._runtime_revision != 'new' else set()
            missing = sorted(expected - set(sources))
            if missing and self._runtime_revision != 'new':
                self._recover_runtime_entries(root, missing)
                sources, fingerprint = self._collect_runtime_sources()
                missing = sorted(expected - set(sources))
            if not sources:
                if self._runtime_revision != 'new' and expected:
                    raise RuntimeError('Database lokal hilang. Versi VPS dipertahankan.')
                return
            if missing and self._runtime_revision != 'new':
                shown = ', '.join(missing[:5])
                if len(missing) > 5:
                    shown += f' (+{len(missing) - 5} lainnya)'
                raise RuntimeError(
                    f'Database lokal hilang dari workspace dan arsip VPS: {shown}. Versi VPS dipertahankan.'
                )
            if not force and fingerprint == self._runtime_fingerprint:
                return
            with tempfile.TemporaryDirectory(dir=root.parent, prefix='.runtime-save-') as tmp:
                archive = Path(tmp) / 'runtime.zip'
                snapdir = Path(tmp) / 'snapshots'
                snapdir.mkdir()
                entries = {}
                staged = []
                for index, (rel, (path, sqlite, role)) in enumerate(sorted(sources.items())):
                    snapshot = snapdir / str(index)
                    if sqlite:
                        if not path.stat().st_size or not _sqlite_header(path):
                            raise RuntimeError(f'Database SQLite tidak valid: {rel}')
                        _snapshot_database(path, snapshot)
                        digest = _sqlite_logical_digest(snapshot)
                    else:
                        before = _runner_sha256(path)
                        shutil.copyfile(path, snapshot)
                        if _runner_sha256(snapshot) != before or _runner_sha256(path) != before:
                            raise RuntimeError(f'Data berubah saat disalin: {rel}')
                        digest = before
                    prior = self._runtime_files.get(rel) or {}
                    seq = int(prior.get('seq') or 0)
                    if prior.get('digest') != digest:
                        seq += 1
                    entries[rel] = {'seq': seq, 'digest': digest, 'role': role}
                    staged.append((rel, snapshot))
                manifest_bytes = json.dumps(
                    {'format': 'koch-runtime-v1', 'files': entries},
                    sort_keys=True, separators=(',', ':'),
                ).encode()
                with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED, compresslevel=2) as z:
                    z.writestr(_RUNTIME_SIDECAR, manifest_bytes)
                    for rel, snapshot in staged:
                        z.write(snapshot, _RUNTIME_PREFIX + rel)
                digest = hashlib.sha256(manifest_bytes).hexdigest()
                response = self.panel.upload_file(
                    self._state_url(self._runtime_project, self._runtime_revision),
                    archive, timeout=90,
                )
                if not response.get('ok') or response.get('revision') != digest:
                    raise RuntimeError('VPS belum mengonfirmasi database.')
                self._runtime_revision = digest
                self._runtime_files = entries
                self._runtime_fingerprint = fingerprint
                self._write_runtime_marker()

    def _restore_runtime(self, staging, project, revision):
        if not revision or revision == 'new':
            return
        if not re.fullmatch('[a-f0-9]{64}', revision):
            raise RuntimeError('Revisi database tidak valid.')
        with tempfile.TemporaryDirectory(dir=staging.parent, prefix='.runtime-fetch-') as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / 'runtime.zip'
            self.panel.download_to(self._state_url(project, revision), archive)
            with zipfile.ZipFile(archive) as z:
                actual = (
                    hashlib.sha256(z.read(_RUNTIME_SIDECAR)).hexdigest()
                    if _RUNTIME_SIDECAR in z.namelist() else _runner_sha256(archive)
                )
                if actual != revision:
                    raise RuntimeError('Checksum database VPS tidak cocok.')
                files_map = self._runtime_files_from_archive(archive)
                protected, sidecars = self._runtime_archive_protected(z, files_map)
                restored = {}
                for rel in sorted(protected):
                    info, sqlite, role = protected[rel]
                    self._runtime_restore_entry(
                        z, info, rel, sqlite, sidecars, files_map, staging, tmp_path
                    )
                    meta = files_map.get(rel) or {}
                    restored[rel] = {
                        'seq': int(meta.get('seq') or 0),
                        'digest': str(meta.get('digest') or ''),
                        'role': role,
                    }
                self._runtime_files = restored
                self._runtime_project, self._runtime_revision = project, revision
                self._write_runtime_marker()

    def ensure_project_files(self) -> None:
        with self._runtime_lock:
            self._save_runtime()
            self._deploy_project_files()

    def _deploy_project_files(self) -> None:
        """Deploy dari storage panel: manifest -> arsip -> verifikasi -> swap.

        File Manager website adalah satu-satunya sumber project
        (storage lokal panel, bukan GitHub — tidak ada git pull di jalur
        ini). Transfer utama memakai SATU arsip ZIP dari panel (bukan
        satu request HTTPS per file); bila endpoint arsip tidak ada
        (panel lama), fallback ke unduhan per file. Setiap file
        diverifikasi SHA-256 terhadap manifest; hasil disusun di
        staging lalu ditukar atomik, sehingga transfer terputus tidak
        pernah mengganti project lama yang masih utuh.
        """
        import hashlib
        import zipfile as _zipfile

        self.emit("Meminta manifest project...")
        started = time.monotonic()
        manifest = self._fetch_manifest()
        files = manifest.get("files") or []
        total = int(manifest.get("total_bytes") or 0)
        if not files:
            raise RuntimeError('Manifest kosong; workspace sebelumnya dipertahankan. Periksa file project aktif.')
        if total > 1024 * 1024 * 1024:
            raise RuntimeError(f"Ukuran project ({total} byte) melebihi batas unduh agent (1 GB).")
        version_id = str(manifest.get("version_id") or "")
        self.emit(
            f"Manifest diterima dalam {time.monotonic() - started:.1f} detik: {len(files)} file "
            f"({total / 1048576:.2f} MB)" + (f", versi project {version_id[:12]}" if version_id else "") + "."
        )
        same_owner = self._prepare_runtime_for_deploy(manifest.get('project_id'), manifest.get('runtime_revision'))
        self.emit("Menyiapkan direktori project...")
        staging = self.project_dir.parent / f"{self.project_dir.name}.staging-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            transferred = False
            reused = self._copy_reusable_files(staging, files)
            pending = [
                entry
                for entry in files
                if str(entry.get("path") or "").replace("\\", "/") not in reused
            ]
            if reused:
                self.emit(
                    f"{len(reused)} file tidak berubah dipakai ulang dari workspace sesi sebelumnya."
                )
            if not pending:
                self.emit("Semua file project sudah sesuai; tidak ada unduhan yang diperlukan.")
                transferred = True
            elif len(pending) <= 20 and len(files) > 20:
                self.emit(
                    f"Mengunduh {len(pending)} file yang baru/berubah (tanpa arsip penuh)..."
                )
                self._download_project_files(pending, staging, len(files))
                transferred = True
            if not transferred:
                self.emit("Mengunduh arsip project dari panel...")
                zip_path = self.project_dir.parent / f"{self.project_dir.name}.zip-{os.getpid()}"
                last_pct = [-1]

                def _progress(done: int, total_bytes: int | None) -> None:
                    if total_bytes:
                        pct = int(done * 100 / total_bytes)
                        if pct // 10 != last_pct[0] // 10:
                            last_pct[0] = pct
                            self.emit(f"Transfer project: {pct}% ({done / 1048576:.1f}/{total_bytes / 1048576:.1f} MB)")

                for attempt in range(2):
                    try:
                        self.panel.download_to(
                            '/api/agent3/project/archive' + (f'?version_id={version_id}' if re.fullmatch('[a-f0-9]{64}', version_id) else ''),
                            zip_path,
                            on_progress=_progress,
                            should_abort=lambda: (
                                self.stop_file.is_file()
                                or self._shutdown.is_set()
                                or self._stop_requested.is_set()
                            ),
                        )
                        break
                    except PanelHttpError as exc:
                        if exc.status == 404 or attempt == 1 or not (exc.status == 0 or exc.status >= 500):
                            raise
                        self.emit(f"Unduhan arsip gagal (percobaan {attempt + 1}/2): {exc}; mencoba lagi...", "stderr")
                        self._shutdown.wait(3)
                self.emit("File project berhasil diterima.")
                self.emit("Mengekstrak arsip project...")
                with _zipfile.ZipFile(zip_path) as archive:
                    for info in archive.infolist():
                        arc = info.filename.replace("\\", "/")
                        parts = [p for p in arc.split("/") if p not in ("", ".")]
                        if ".." in parts or arc.startswith("/"):
                            raise RuntimeError(f"Arsip berisi path tidak aman: {info.filename}")
                    archive.extractall(staging)
                zip_path.unlink(missing_ok=True)
                self.emit("Memverifikasi file project...")
                for entry in files:
                    rel = str(entry.get("path") or "").replace("\\", "/")
                    parts = [p for p in rel.split("/") if p not in ("", ".")]
                    extracted = staging.joinpath(*parts)
                    if not extracted.is_file():
                        raise RuntimeError(f"File hilang setelah ekstraksi: {rel}")
                    digest = hashlib.sha256()
                    with extracted.open("rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            digest.update(chunk)
                    if entry.get("sha256") and digest.hexdigest() != entry["sha256"]:
                        raise RuntimeError(f"Verifikasi SHA-256 gagal untuk {rel}; deployment dibatalkan.")
                self.emit(f"Transfer file selesai: {len(files)} file terverifikasi.")
                transferred = True
        except PanelHttpError as exc:
            if exc.status != 404:
                raise
            self.emit("Endpoint arsip panel belum tersedia; beralih ke unduhan per file.")
            self._download_project_files(pending, staging, len(files))
            self.emit("File project berhasil diterima.")
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        # Pertahankan dependency terpasang (root dan subfolder aplikasi)
        # agar Start berikutnya tidak menginstal ulang tanpa kebutuhan;
        # kecocokan manifest diperiksa ensure_deps via state-hash.
        project = manifest.get('project_id')
        if same_owner:
            self._preserve_runtime_state(staging, {str(e.get('path') or '').replace('\\', '/') for e in files})
        self._restore_runtime(staging, project, self._runtime_revision if same_owner else manifest.get('runtime_revision'))
        self._verify_restored_databases(staging)
        self._verify_restored_sessions(staging)
        preserved: list[str] = []
        roots = [self.project_dir]
        if self.project_dir.is_dir():
            roots += [d for d in self.project_dir.iterdir() if d.is_dir() and d.name not in {"node_modules", ".venv"}]
        previous = self.project_dir.with_name(self.project_dir.name + '.staging-old-' + uuid.uuid4().hex)
        if self.project_dir.exists():
            os.replace(self.project_dir, previous)
        moved = []
        try:
            for old_base in roots:
                rel_base = old_base.relative_to(self.project_dir)
                for dirname in ('node_modules', '.venv'):
                    carried = previous / rel_base / dirname
                    target = staging / rel_base / dirname
                    if carried.is_dir() and not carried.is_symlink() and not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(carried, target)
                        moved.append((target, carried))
                        preserved.append((rel_base / dirname).as_posix())
            os.replace(staging, self.project_dir)
        except BaseException:
            try:
                for target, carried in reversed(moved):
                    os.replace(target, carried)
            finally:
                if previous.exists() and not self.project_dir.exists():
                    os.replace(previous, self.project_dir)
            raise
        # Konfirmasi ke panel: workspace runner benar-benar sudah memakai
        # versi project ini, bukan sekadar manifest yang pernah diminta.
        confirmed = self._confirm_project_version(version_id, manifest.get("generation"))
        if not confirmed and manifest.get('project_id'):
            raise RuntimeError('Versi workspace belum dikonfirmasi panel. Start dibatalkan; salinan sebelumnya dipertahankan.')
        if not same_owner:
            self._runtime_project = project
            self._runtime_revision = manifest.get('runtime_revision') or 'new'
            self._runtime_files = {}
            self._write_runtime_marker()
        elif not self._runtime_project:
            self._runtime_project = project
            self._runtime_revision = self._runtime_revision or 'new'
            self._write_runtime_marker()
        self._runtime_fingerprint = None
        self._set_project_baseline(files, version_id)
        if previous.exists() and confirmed:
            shutil.rmtree(previous, ignore_errors=True)
        elif previous.exists():
            self.emit('Versi belum terkonfirmasi panel. Workspace sebelumnya dipertahankan.', 'stderr')
        if preserved:
            self.emit(f"Dependency sesi ini dipertahankan: {', '.join(preserved)}.")
        self.emit(
            f"Project tersinkron dari panel ({len(files)} file terverifikasi) dalam {time.monotonic() - started:.1f} detik."
        )

    def _confirm_project_version(self, version_id: str, generation) -> bool:
        """Konfirmasi versi workspace ke panel dengan retry terbatas.

        Hanya kegagalan sementara (jaringan/PanelHttpError status 0/429/5xx)
        yang di-retry dengan backoff; penolakan autentikasi (401/403) dan
        konflik versi (409 — panel sudah memiliki versi lebih baru dari
        perubahan lain) tidak di-retry dan dilaporkan dengan status HTTP +
        respons panel sebenarnya, bukan sekadar nama exception.
        """
        attempts = 0
        while True:
            attempts += 1
            try:
                self.panel.call(
                    "POST",
                    "/api/agent3/project/ack",
                    {"version_id": version_id, "generation": generation},
                    timeout=15,
                )
                return True
            except PanelHttpError as exc:
                transient = exc.status == 0 or exc.status == 429 or exc.status >= 500
                if transient and attempts < 3 and not self._shutdown.is_set():
                    self.emit(
                        f"Konfirmasi versi project ke panel gagal sementara (HTTP {exc.status}); "
                        f"mencoba lagi ({attempts}/3): {exc}",
                        "stderr",
                    )
                    if self._shutdown.wait(2 * attempts):
                        return False
                    continue
                if exc.status == 409:
                    self.emit(
                        f"Konfirmasi versi project ditolak panel (HTTP 409 konflik versi): {exc}. "
                        "Workspace runner memakai versi yang baru saja diverifikasi; versi panel "
                        "yang lebih baru akan diterapkan pada sinkronisasi berikutnya.",
                        "stderr",
                    )
                elif exc.status in (400, 401, 403):
                    self.emit(
                        f"Konfirmasi versi project ditolak panel (HTTP {exc.status} autentikasi): {exc}",
                        "stderr",
                    )
                else:
                    self.emit(f"Konfirmasi versi project ke panel tertunda: {exc}", "stderr")
                return False
            except Exception as exc:
                self.emit(f"Konfirmasi versi project ke panel tertunda: {type(exc).__name__}: {exc}", "stderr")
                return False

    def _preserve_runtime_state(self, staging: Path, manifest_paths: set[str]) -> list[str]:
        """Pertahankan state runtime bot dari project lama ke staging baru.

        Untuk file BIASA, versi manifest panel menang (versi File Manager
        yang dipakai). Untuk state runtime (sesi WhatsApp/auth/database),
        versi DISK hasil restore arsip sesi selalu menang atas salinan
        manifest yang bisa basi — menimpa session hasil restore dengan
        salinan panel lama adalah penyebab bot meminta pairing ulang
        setelah RDP diganti. File project biasa yang sudah dihapus dari
        File Manager TIDAK ikut dibawa. Mengembalikan daftar path relatif
        yang dipertahankan.
        """
        preserved: list[str] = []
        if not self.project_dir.is_dir():
            return preserved
        # Direktori sesi aktual (folder berisi creds.json, nama bebas)
        # dipertahankan utuh — bukan hanya file creds.json-nya.
        creds_dirs = _find_creds_dirs(self.project_dir)
        referenced = _database_references(self.project_dir)
        def walk_error(exc):
            raise RuntimeError('Pemindaian state gagal; workspace belum diganti.') from exc

        for root, dirs, filenames in os.walk(self.project_dir, onerror=walk_error):
            dirs[:] = [
                d for d in dirs
                if d.lower() not in _REGENERABLE_DIRS and not _is_staging_dir_name(d)
            ]
            for name in filenames:
                source = Path(root) / name
                rel = source.relative_to(self.project_dir).as_posix()
                if source.is_symlink() or self.project_dir.resolve() not in source.resolve().parents:
                    continue
                if _is_runtime_transient_path(rel):
                    continue
                if name.lower().endswith(('-wal', '-shm', '-journal')):
                    main = source.with_name(name.rsplit('-', 1)[0])
                    if main.is_file() and _sqlite_header(main):
                        continue
                sqlite = rel in referenced or _sqlite_header(source)
                if not sqlite and not _is_runtime_state_path(rel, creds_dirs):
                    continue
                # State runtime dari disk (restore arsip sesi) MENANG atas
                # salinan manifest panel — termasuk bila path-nya ada di
                # manifest (salinan itu bisa basi dan menimpa session baru
                # dengan session lama → pairing ulang).
                target = staging.joinpath(*rel.split("/"))
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if not source.stat().st_size and target.exists() and target.stat().st_size:
                        raise RuntimeError('State kosong tidak boleh menggantikan data project.')
                    if sqlite:
                        _snapshot_database(source, target)
                    else:
                        shutil.copy2(source, target)
                        if _runner_sha256(source) != _runner_sha256(target):
                            raise RuntimeError('State berubah saat disalin; deploy dibatalkan.')
                    preserved.append(rel)
                except OSError as exc:
                    raise RuntimeError('State gagal dipertahankan; project lama tetap utuh.') from exc
        if preserved:
            self.emit(f"State runtime bot dipertahankan melewati deploy ({len(preserved)} file).")
        return preserved

    # -- delta perubahan langsung di RDP (satu watcher ringan per runner) --
    def _set_project_baseline(self, manifest_files: list[dict], version_id: str) -> None:
        """Baseline deteksi perubahan: manifest deploy + waktu/ukuran disk.

        State runtime sesi (auth/db) TIDAK masuk baseline delta: ia tetap
        disinkronkan lewat arsip persistent-data terpisah. File regenerable
        (node_modules/.venv/cache) dikecualikan agar watcher ringan.
        """
        baseline: dict[str, dict] = {}
        creds_dirs = _creds_dirs_from_relpaths(
            [str(entry.get("path") or "") for entry in manifest_files or []]
        )
        for entry in manifest_files or []:
            rel = str(entry.get("path") or "").replace("\\", "/")
            parts = [p for p in rel.split("/") if p not in ("", ".")]
            if not parts or ".." in parts:
                continue
            if any(p.lower() in _DELTA_EXCLUDE_DIRS or _is_staging_dir_name(p) for p in parts):
                continue
            if _is_runtime_transient_path(rel):
                continue
            if entry.get('sqlite') or _is_runtime_state_path(rel, creds_dirs):
                continue
            target = self.project_dir.joinpath(*parts)
            try:
                stat = target.stat()
            except OSError:
                continue
            if _sqlite_header(target):
                continue
            baseline[rel] = {
                "size": int(stat.st_size),
                "mtime_ns": int(stat.st_mtime_ns),
                "sha256": str(entry.get("sha256") or "") or None,
            }
        with self._delta_lock:
            self._project_baseline = baseline
            self._baseline_version_id = str(version_id or "")

    def _quick_project_map(self) -> dict[str, tuple[int, int]]:
        """Peta cepat path -> (ukuran, mtime_ns) tanpa membaca isi file."""
        result: dict[str, tuple[int, int]] = {}
        if not self.project_dir.is_dir():
            return result
        # Direktori sesi nama bebas (berisi creds.json) dikeluarkan dari
        # delta: perubahan kuncinya yang konstan tidak boleh membanjiri
        # paket delta — sesi/db disinkronkan lewat arsip persistent.
        creds_dirs = _find_creds_dirs(self.project_dir)
        def incomplete(exc):
            raise RuntimeError('Scan delta tidak lengkap; penghapusan tidak dikirim.') from exc

        for root, dirs, filenames in os.walk(self.project_dir, onerror=incomplete):
            dirs[:] = [
                d for d in dirs
                if d.lower() not in _DELTA_EXCLUDE_DIRS | {'__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache'}
                and not _is_staging_dir_name(d) and not d.startswith(".fm-")
            ]
            for name in filenames:
                if name.endswith(_DELTA_TMP_SUFFIXES) or ".koch-conflict-" in name:
                    continue
                source = Path(root) / name
                if source.is_symlink():
                    continue
                rel = source.relative_to(self.project_dir).as_posix()
                if _is_runtime_state_path(rel, creds_dirs):
                    continue
                stat = source.stat()
                if _sqlite_header(source):
                    continue
                result[rel] = (int(stat.st_size), int(stat.st_mtime_ns))
        return result

    def _sync_project_delta(self, *, force: bool = False) -> bool:
        """Deteksi perubahan sejak baseline dan kirim SATU paket delta.

        Hanya file yang (ukuran, mtime) berubah yang di-hash; file yang
        masih ditulis proses (<2 detik) dilewati sampai stabil. Konflik
        dari panel tidak pernah menimpa versi panel — baseline runner
        memperbarui checksum-nya sendiri agar tidak terkirim ulang.
        """
        if self._session_delete_in_progress:
            return False
        with self._delta_lock:
            baseline = dict(self._project_baseline or {})
            base_version = self._baseline_version_id
        if self._project_baseline is None:
            return False
        current = self._quick_project_map()
        now_ns = time.time_ns()
        changes: list[dict] = []
        upload_paths: list[str] = []
        total_bytes = 0
        max_total = 64 * 1024 * 1024
        max_file = 32 * 1024 * 1024
        for rel in sorted(set(baseline) - set(current)):
            changes.append(
                {
                    "path": rel,
                    "action": "delete",
                    "prev_sha256": baseline[rel].get("sha256"),
                }
            )
        for rel in sorted(current):
            size, mtime_ns = current[rel]
            known = baseline.get(rel)
            if known and int(known.get("size") or -1) == size and int(known.get("mtime_ns") or -1) == mtime_ns:
                continue
            if not force and now_ns - mtime_ns < 2_000_000_000:
                continue  # masih ditulis bot; tunggu scan berikutnya
            if size > max_file:
                self.emit(f"Delta project: {rel} dilewati (>{max_file // (1024 * 1024)} MB).", "stderr")
                continue
            total_bytes += size
            if total_bytes > max_total:
                self.emit("Delta project: paket melebihi batas; sebagian perubahan dikirim pada scan berikutnya.", "stderr")
                break
            source = self.project_dir.joinpath(*rel.split("/"))
            try:
                digest = _runner_sha256(source)
                stat_after = source.stat()
            except OSError:
                continue
            if int(stat_after.st_mtime_ns) != mtime_ns:
                continue  # berubah saat dibaca; coba lagi scan berikutnya
            if known and known.get("sha256") == digest and int(known.get("size") or -1) == size:
                with self._delta_lock:
                    if self._project_baseline is not None:
                        self._project_baseline[rel] = {
                            "size": size,
                            "mtime_ns": int(stat_after.st_mtime_ns),
                            "sha256": digest,
                        }
                continue
            changes.append(
                {
                    "path": rel,
                    "action": "upsert",
                    "sha256": digest,
                    "size": size,
                    "prev_sha256": (known or {}).get("sha256"),
                }
            )
            upload_paths.append(rel)
        if not changes:
            return False
        import zipfile as _zipfile

        # Bagi perubahan menjadi paket-paket kecil: panel menolak satu
        # paket dengan terlalu banyak perubahan (validasi jumlah), dan
        # penolakan itu tidak boleh mengunci seluruh antrean selamanya
        # karena payload yang sama dikirim ulang. Maks 500 perubahan dan
        # 48 MB isi per paket (batas body panel 64 MB); baseline hanya
        # maju untuk paket yang berhasil dikonfirmasi panel.
        max_per_package = 500
        max_package_bytes = 48 * 1024 * 1024
        packages: list[list[dict]] = []
        current_package: list[dict] = []
        current_bytes = 0
        for change in changes:
            change_bytes = int(change.get("size") or 0) if change["action"] == "upsert" else 0
            if current_package and (
                len(current_package) >= max_per_package
                or current_bytes + change_bytes > max_package_bytes
            ):
                packages.append(current_package)
                current_package = []
                current_bytes = 0
            current_package.append(change)
            current_bytes += change_bytes
        if current_package:
            packages.append(current_package)

        zip_path = self.project_dir.parent / f"{self.project_dir.name}.delta-{os.getpid()}.zip"
        total_applied = 0
        total_conflicts: set[str] = set()
        sent_any = False
        for package_index, package_changes in enumerate(packages):
            package_uploads = [c["path"] for c in package_changes if c["action"] == "upsert"]
            try:
                written: set[str] = set()
                with _zipfile.ZipFile(zip_path, "w", compression=_zipfile.ZIP_DEFLATED) as archive:
                    for rel in package_uploads:
                        try:
                            archive.write(self.project_dir.joinpath(*rel.split("/")), rel)
                            written.add(rel)
                        except OSError as exc:
                            # File berubah/menghilang di antara hash dan tulis
                            # paket (mis. folder staging yang sedang di-swap):
                            # lewati HANYA file ini dengan log spesifik — ia
                            # tidak masuk deklarasi, dan scan berikutnya akan
                            # menangkap keadaan akhirnya. Satu file hilang
                            # tidak boleh menggagalkan seluruh delta.
                            self.emit(
                                f"Delta project: {rel} dilewati saat pembuatan paket "
                                f"({type(exc).__name__}: {exc}); akan dideteksi ulang pada scan berikutnya.",
                                "stderr",
                            )
                    # Deklarasi hanya memuat perubahan yang benar-benar ikut
                    # tertulis ke paket (file hilang di atas dikeluarkan).
                    package_changes = [
                        c for c in package_changes
                        if c["action"] == "delete" or c["path"] in written
                    ]
                    if not package_changes:
                        continue
                    # Deklarasi perubahan ikut di BODY sebagai entri ZIP — bukan
                    # HTTP header (header ratusan KB ditolak nginx dengan 400
                    # "Request Header Or Cookie Too Large" dan membuat retry
                    # gagal tanpa akhir). Header request kini selalu kecil:
                    # token + instance id + content type/length saja.
                    archive.writestr(
                        ".koch-delta.json",
                        json.dumps({"base_version_id": base_version, "changes": package_changes}),
                    )
                result = self.panel.upload_delta(
                    zip_path,
                    {"base_version_id": base_version, "changes": package_changes},
                    timeout=300,
                )
            except Exception as exc:
                self.emit(f"Delta project gagal dikirim (akan dicoba lagi): {type(exc).__name__}: {exc}", "stderr")
                try:
                    zip_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return False
            try:
                zip_path.unlink(missing_ok=True)
            except OSError:
                pass
            sent_any = True
            conflicts = set(result.get("conflicts") or [])
            total_conflicts.update(conflicts)
            total_applied += len(package_changes) - len(conflicts)
            for change in package_changes:
                rel = change["path"]
                with self._delta_lock:
                    if self._project_baseline is None:
                        continue
                    if change["action"] == "delete":
                        if rel not in conflicts:
                            self._project_baseline.pop(rel, None)
                        continue
                    source = self.project_dir.joinpath(*rel.split("/"))
                    try:
                        stat = source.stat()
                        digest = _runner_sha256(source)
                    except OSError:
                        continue
                    self._project_baseline[rel] = {
                        "size": int(stat.st_size),
                        "mtime_ns": int(stat.st_mtime_ns),
                        "sha256": digest,
                    }
                    if rel in conflicts:
                        self._baseline_version_id = str(result.get("version_id") or self._baseline_version_id)
            if result.get("version_id"):
                base_version = str(result.get("version_id") or "")
                with self._delta_lock:
                    self._baseline_version_id = base_version
            if len(packages) > 1:
                self.emit(
                    f"Delta project: paket {package_index + 1}/{len(packages)} tersinkron "
                    f"({len(package_changes)} perubahan)."
                )
        if not sent_any:
            return False
        self.emit(
            f"Delta project tersinkron: {total_applied} perubahan"
            + (f", {len(total_conflicts)} konflik disimpan sebagai salinan aman di panel." if total_conflicts else ".")
        )
        return True

    def _project_delta_loop(self) -> None:
        """Satu thread watcher per runner (bukan per file)."""
        last_error_emit = 0.0
        while not self._shutdown.is_set():
            if self._shutdown.wait(10):
                break
            if self._project_baseline is None or self._command_busy():
                continue
            try:
                self._save_runtime()
                self._sync_project_delta()
            except Exception as exc:  # watcher tidak boleh mematikan runner
                now = time.monotonic()
                if now - last_error_emit > 300:
                    last_error_emit = now
                    self.emit(f"Watcher delta project gagal: {type(exc).__name__}: {exc}", "stderr")

    def _start_project_delta_thread(self) -> None:
        if self._delta_thread is not None and self._delta_thread.is_alive():
            return
        self._delta_thread = threading.Thread(
            target=self._project_delta_loop, name="project-delta-watcher", daemon=True
        )
        self._delta_thread.start()

    def _deps_state_file(self, runtime: str, base: Path | None = None) -> Path:
        base = base or self.project_dir
        if runtime == "node":
            return base / "node_modules" / ".koch-state.json"
        return base / ".venv" / ".koch-state.json"

    def _node_version_of(self, node_exe: str | None) -> str | None:
        if not node_exe:
            return None
        if node_exe in self._node_version_cache:
            return self._node_version_cache[node_exe]
        version: str | None = None
        try:
            out = subprocess.run([node_exe, "--version"], capture_output=True, text=True, timeout=20)
            parsed = parse_node_version(out.stdout or "")
            if parsed is not None:
                version = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
        except Exception:
            version = None
        self._node_version_cache[node_exe] = version
        return version

    def _toolcache_node_candidates(self) -> list[tuple[tuple[int, int, int], Path]]:
        """Node dari toolcache GitHub ((versi), node.exe), terurut naik."""
        candidates: list[tuple[tuple[int, int, int], Path]] = []
        roots: list[Path] = []
        tool_cache = (os.environ.get("RUNNER_TOOL_CACHE") or "").strip()
        if tool_cache:
            roots.append(Path(tool_cache) / "node")
        roots.append(Path(r"C:\hostedtoolcache\windows\node"))
        for root in roots:
            try:
                if not root.is_dir():
                    continue
                for version_dir in root.iterdir():
                    parsed = parse_node_version(version_dir.name)
                    if parsed is None:
                        continue
                    for exe in (version_dir / "x64" / ("node.exe" if sys.platform.startswith("win") else "node"),):
                        if exe.is_file():
                            candidates.append((parsed, exe))
            except OSError:
                continue
        candidates.sort(key=lambda item: item[0])
        return candidates

    def _select_node_executable(self, base: Path) -> str | None:
        """Node yang dipakai project ini, memenuhi engines bila tersedia.

        Runner GitHub menyediakan beberapa Node di toolcache tetapi PATH
        default bisa lebih lama dari yang diminta project (mis. engines
        >=22 sementara PATH masih Node 20) — prebuilt binary native
        (tfjs-node/sharp/canvas) lalu 404/fallback-compile dan seluruh
        npm ci gagal. Bila versi PATH tidak memenuhi minimum engines,
        pilih Node toolcache tertinggi yang memenuhi.
        """
        cache_key = f"{base}|{self._preferred_node_major or 'auto'}"
        if cache_key in self._node_selection_cache:
            return self._node_selection_cache[cache_key]
        selected = self._which("node")
        preferred = self._preferred_node_major
        if preferred is not None:
            # Pilihan eksplisit pengguna per bot menang atas engines/PATH.
            # Urutan: toolcache major yang sama → runtime tersimpan di
            # cache persisten → unduh sekali sesuai kebutuhan.
            exact = [
                (version, exe)
                for version, exe in self._toolcache_node_candidates()
                if version[0] == preferred
            ]
            if exact:
                selected = str(exact[-1][1])
                self._node_selection_cache[cache_key] = selected
                return selected
            downloaded = self._ensure_node_runtime(preferred)
            if downloaded:
                self._node_selection_cache[cache_key] = downloaded
                return downloaded
            self.emit(
                f"Node.js {preferred}.x yang dipilih belum tersedia di runner dan tidak dapat diunduh; "
                "menggunakan Node.js yang tersedia sebagai fallback.",
                "stderr",
            )
        minimum = engines_min_node_major(base)
        if minimum is not None:
            current = parse_node_version(self._node_version_of(selected) or "")
            if current is None or current[0] < minimum:
                satisfying = [
                    (version, exe)
                    for version, exe in self._toolcache_node_candidates()
                    if version[0] >= minimum
                ]
                if satisfying:
                    selected = str(satisfying[-1][1])
        self._node_selection_cache[cache_key] = selected
        return selected

    def _ensure_node_runtime(self, major: int) -> str | None:
        """Unduh Node.js major tertentu ke cache persisten sesi (Windows).

        Hanya dipanggil bila toolcache tidak punya major itu. Cache di
        KochengsdexData\\node-runtimes ikut snapshot panel, jadi versi yang
        sama tidak diunduh ulang antar-sesi. Mengembalikan path node.exe
        atau None bila unduhan/ekstraksi gagal.
        """
        if not sys.platform.startswith("win"):
            return None
        import urllib.request
        import zipfile

        cache_root = self.project_dir.parent / "node-runtimes"
        exe_name = "node.exe"
        try:
            if cache_root.is_dir():
                for candidate in sorted(cache_root.glob(f"node-v{major}.*-win-x64/{exe_name}")):
                    return str(candidate)
        except OSError:
            pass
        try:
            self.emit(f"Mengunduh Node.js {major}.x untuk bot (sekali per sesi runtime)...")
            with urllib.request.urlopen("https://nodejs.org/dist/index.json", timeout=30) as resp:
                index = json.loads(resp.read().decode("utf-8", errors="ignore"))
            version = None
            for entry in index:
                ver = str(entry.get("version") or "")
                parsed = parse_node_version(ver)
                if parsed is not None and parsed[0] == major and "win-x64" in (entry.get("files") or []):
                    version = ver.lstrip("v")
                    break
            if not version:
                return None
            zip_name = f"node-v{version}-win-x64.zip"
            url = f"https://nodejs.org/dist/v{version}/{zip_name}"
            cache_root.mkdir(parents=True, exist_ok=True)
            zip_path = cache_root / zip_name
            if not zip_path.is_file():
                tmp_zip = zip_path.with_suffix(".zip.tmp")
                with urllib.request.urlopen(url, timeout=300) as resp, open(tmp_zip, "wb") as fh:
                    shutil.copyfileobj(resp, fh, length=1024 * 256)
                tmp_zip.replace(zip_path)
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(cache_root)
            exe = cache_root / f"node-v{version}-win-x64" / exe_name
            return str(exe) if exe.is_file() else None
        except Exception as exc:
            self.emit(f"Unduhan Node.js {major}.x gagal: {type(exc).__name__}: {exc}", "stderr")
            return None

    def _select_python_executable(self, base: Path) -> str:
        """Interpreter Python pilihan bot (toolcache), fallback bawaan.

        Versi pilihan hanya dicari di toolcache runner
        (Python/<major.minor>/x64) — tidak ada unduhan Python diam-diam.
        Bila tidak tersedia, istirahat ke interpreter runner dengan
        peringatan terbuka, bukan gagal diam-diam.
        """
        preferred = self._preferred_python_version
        # Auto (tanpa pilihan tersimpan): coba default Runner 3.11 dari
        # toolcache sebelum jatuh ke interpreter bawaan runner.
        wanted = preferred or RUNNER_DEFAULT_PYTHON_VERSION
        if wanted:
            roots: list[Path] = []
            tool_cache = (os.environ.get("RUNNER_TOOL_CACHE") or "").strip()
            if tool_cache:
                roots.append(Path(tool_cache) / "Python")
            roots.append(Path(r"C:\hostedtoolcache\windows\Python"))
            exe_name = "python.exe" if sys.platform.startswith("win") else "python"
            arch_dir = "x64" if sys.platform.startswith("win") else "x64"
            for root in roots:
                try:
                    if not root.is_dir():
                        continue
                    for version_dir in sorted(root.iterdir()):
                        parsed = parse_node_version(version_dir.name)
                        if parsed is None:
                            continue
                        if f"{parsed[0]}.{parsed[1]}" != wanted:
                            continue
                        exe = version_dir / arch_dir / exe_name
                        if exe.is_file():
                            return str(exe)
                except OSError:
                    continue
            self.emit(
                f"Python {wanted} yang {'dipilih' if preferred else 'menjadi default runner'} "
                "tidak tersedia di toolcache runner ini; "
                "menggunakan interpreter bawaan runner.",
                "stderr",
            )
        return sys.executable

    def _pm_for_node(self, node_exe: str | None, pm: str) -> str | None:
        """Executable package manager yang sebungkus dengan Node terpilih."""
        if node_exe:
            sibling = Path(node_exe).parent / (pm + ".cmd" if sys.platform.startswith("win") else pm)
            if sibling.is_file():
                return str(sibling)
            plain = Path(node_exe).parent / pm
            if plain.is_file():
                return str(plain)
        return self._pm_executable(pm)

    def _deps_state_matches(self, runtime: str, base: Path | None = None) -> bool:
        base = base or self.project_dir
        state_file = self._deps_state_file(runtime, base)
        if not state_file.is_file():
            return False
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("hash") != deps_manifest_hash(base, runtime):
                return False
            if runtime == "node":
                if data.get('degraded'):
                    return False
                identity = self._deps_cache_params('node', base)
                if not identity['runtime_version'] or data.get('identity') != identity:
                    return False
                for name, source in _npm_links(base).items():
                    if not (base / name).samefile(source):
                        return False
            elif runtime == "python":
                # venv dari versi Python lain tidak boleh dipakai ulang
                # secara diam-diam (wheel/ABI native bisa tidak cocok).
                recorded_ver = data.get("python_version")
                venv_py = self._venv_python(base)
                current_ver = self._python_version_of(venv_py) if venv_py.is_file() else None
                if not recorded_ver or recorded_ver != current_ver:
                    return False
            return True
        except (ValueError, OSError):
            return False

    def _write_deps_state(self, runtime: str, base: Path | None = None, degraded=None) -> None:
        base = base or self.project_dir
        state_file = self._deps_state_file(runtime, base)
        try:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            payload: dict = {"hash": deps_manifest_hash(base, runtime), "runtime": runtime}
            if degraded:
                payload["degraded"] = sorted(str(d) for d in degraded)
            if runtime == "node":
                payload["node_version"] = self._node_version_of(self._select_node_executable(base))
                payload["platform"] = sys.platform
                payload['identity'] = self._deps_cache_params('node', base)
            elif runtime == "python":
                venv_py = self._venv_python(base)
                payload["python_version"] = self._python_version_of(venv_py) if venv_py.is_file() else None
                payload["platform"] = sys.platform
            state_file.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def _pm_executable(self, pm: str) -> str | None:
        return self._which(pm) or self._which(pm + ".cmd")

    def _emit_deps_progress(self, payload: dict) -> None:
        self.emit("[DEPS-PROGRESS] " + json.dumps(payload), "system")
        # Status lokal untuk setup.ps1: dipakai memutuskan grace period
        # sesi saat masa aktif habis di tengah instalasi. Best-effort.
        try:
            config_dir = Path(self.config.get("config_dir") or ".")
            status_path = config_dir / "deps-status.json"
            local = dict(payload)
            local["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            tmp = status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(local), encoding="utf-8")
            tmp.replace(status_path)
        except Exception:
            pass

    def _newest_package_name(self, base: Path, runtime: str, new_names: list[str]) -> str | None:
        """Paket yang paling baru muncul di disk (mtime direktori terbesar).

        Menggantikan tebakan alfabetis lama yang menampilkan nama tak
        relevan (mis. 'nakano') sebagai paket yang sedang dipasang.
        """
        best: str | None = None
        best_mtime = -1.0
        for name in new_names:
            try:
                if runtime == "node":
                    candidate = base / "node_modules" / Path(*name.split("/"))
                else:
                    candidate = base / ".venv" / "Lib" / "site-packages" / name
                mtime = candidate.stat().st_mtime if candidate.exists() else 0.0
            except OSError:
                mtime = 0.0
            if mtime > best_mtime:
                best_mtime = mtime
                best = name
        return best

    def _npm_cache_dir(self) -> Path:
        """Cache npm persisten di akar data sesi (ikut snapshot panel).

        project_dir = C:\\KochengsdexData\\bot-project, jadi cache berada
        di C:\\KochengsdexData\\npm-cache — termasuk sumber persistent
        snapshot (bukan folder regenerable yang dibuang), sehingga
        pergantian runner tidak mengunduh ulang semua tarball.
        """
        cache = self.project_dir.parent / "npm-cache"
        try:
            cache.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return cache

    def _validate_node_deps(
        self,
        base: Path,
        node_exe: str | None,
        degraded: set[str] | None = None,
    ) -> tuple[str | None, list[str]]:
        """Validasi dependency Node benar-benar dapat dipakai setelah instalasi.

        Memeriksa setiap dependency langsung: direktori + package.json ada
        di node_modules, dapat di-resolve, dan dapat dimuat sesuai
        formatnya — CommonJS lewat require(), ESM (termasuk top-level
        await, mis. mupdf) lewat dynamic import(). Kegagalan require()
        pada paket ESM bukan kegagalan instalasi.
        Paket yang script instalasinya gagal di fase rebuild masuk daftar
        `degraded`: kegagalan muatnya dilaporkan sebagai peringatan,
        bukan kegagalan total (instalasi paket lain tetap sah).
        Mengembalikan (error, warnings).
        """
        degraded = set(degraded or [])
        if not node_exe:
            return "Node.js tidak ditemukan untuk validasi dependency.", []
        try:
            manifest = json.loads((base / "package.json").read_text(encoding="utf-8", errors="ignore"))
        except (ValueError, OSError) as exc:
            return f"package.json tidak dapat dibaca untuk validasi: {exc}", []
        required = {**(manifest.get('devDependencies') or {}), **(manifest.get('dependencies') or {})}
        deps = [k for k in required if k not in (manifest.get('optionalDependencies') or {})]
        # optionalDependencies dipisahkan: tidak terpasangnya paket
        # opsional (mis. binary platform lain) adalah peringatan, bukan
        # kegagalan — dan tidak boleh membuat validasi selalu gagal
        # sehingga instalasi terulang setiap Start.
        optional_deps: list[str] = [
            str(k)
            for k in (manifest.get("optionalDependencies") or {}).keys()
            if str(k) not in deps
        ]
        if not deps and not optional_deps:
            return None, []
        # Validasi mengikuti format paket: paket CommonJS di-require, paket
        # ESM (termasuk yang memakai top-level await, mis. mupdf) divalidasi
        # lewat dynamic import() — require() pada ESM graph ber-TLA
        # melempar ERR_REQUIRE_ASYNC_MODULE dan BUKAN kegagalan instalasi.
        script = (
            "const fs=require('fs'),path=require('path');\n"
            "const {pathToFileURL}=require('url');\n"
            "const base=process.argv[2]; const spec=JSON.parse(process.argv[3]);\n"
            "const {createRequire}=require('module'); const req=createRequire(path.join(base,'package.json'));\n"
            "const missing=[]; const loadErrors=[]; const softMissing=[]; const softLoadErrors=[];\n"
            "const all=[];\n"
            "for(const d of (spec.required||[])){all.push({dep:d,optional:false});}\n"
            "for(const d of (spec.optional||[])){all.push({dep:d,optional:true});}\n"
            "(async()=>{\n"
            " const data=JSON.parse(fs.readFileSync(path.join(base,'package.json'),'utf8'));\n"
            " const specs={...data.devDependencies,...data.dependencies,...data.optionalDependencies};\n"
            " const lock=['npm-shrinkwrap.json','package-lock.json'].map(n=>path.join(base,n)).find(p=>fs.existsSync(p));\n"
            " const packages=lock && spec.npm ? JSON.parse(fs.readFileSync(lock,'utf8')).packages||{} : {};\n"
            " const read=p=>JSON.parse(fs.readFileSync(p,'utf8'));\n"
            " for(const [rel,pkg] of Object.entries(packages)){\n"
            "  if(!rel.startsWith('node_modules/') || pkg.link || pkg.optional || pkg.peer || pkg.devOptional) continue;\n"
            "  const dir=path.resolve(base,rel); if(!dir.startsWith(base+path.sep))throw Error('Path lockfile tidak valid');\n"
            "  try{ const actual=read(path.join(dir,'package.json'));\n"
            "   if((pkg.version && pkg.version!==actual.version)||(pkg.name && pkg.name!==actual.name))missing.push(rel+' (metadata berbeda)');\n"
            "  }catch{missing.push(rel);}\n"
            " }\n"
            " for(const item of all){const dep=item.dep;\n"
            "  const miss=()=>{(item.optional?softMissing:missing).push(dep);};\n"
            "  const meta=(req.resolve.paths(dep)||[]).filter(p=>p.startsWith(base+path.sep)).map(p=>path.join(p,dep,'package.json')).find(p=>fs.existsSync(p));\n"
            "  if(!meta){miss();continue;}\n"
            "  const alias=/^npm:((?:@[^/]+\\/)?[^@]+)(?:@|$)/.exec(specs[dep]);\n"
            "  if(alias && read(meta).name!==alias[1]){miss();continue;}\n"
            "  let entry=null;\n"
            "  try{entry=req.resolve(dep);}catch(e){\n"
            "   if(e.code==='ERR_PACKAGE_PATH_NOT_EXPORTED'){try{await import(dep);continue;}catch(err){(item.optional?softLoadErrors:loadErrors).push(dep+': '+err.code);continue;}}\n"
            "   miss();continue;}\n"
            "  const failLoad=(msg)=>{(item.optional?softLoadErrors:loadErrors).push(msg);};\n"
            "  try{req(dep);}catch(e){\n"
            "   if(e.code==='ERR_REQUIRE_ESM'||e.code==='ERR_REQUIRE_ASYNC_MODULE'){\n"
            "    try{await import(pathToFileURL(entry).href);}catch(e2){failLoad(dep+': '+(e2.code||'')+' '+String(e2.message||e2).split('\\n')[0]);}\n"
            "   }else{failLoad(dep+': '+(e.code||'')+' '+String(e.message||e).split('\\n')[0]);}\n"
            "  }\n"
            " }\n"
            " console.log('VALIDATION_JSON '+JSON.stringify({missing,loadErrors,softMissing,softLoadErrors}));\n"
            "})().catch(e=>{console.log('VALIDATION_JSON '+JSON.stringify({missing:[],loadErrors:['validator: '+String((e&&e.message)||e).split('\\n')[0]],softMissing:[],softLoadErrors:[]}));});\n"
        )
        base = base.resolve()
        try:
            out = subprocess.run(
                [
                    node_exe,
                    '--input-type=commonjs', '-e', script, 'validate-deps',
                    str(base),
                    json.dumps({'required':deps, 'optional':optional_deps, 'npm':detect_package_manager(base)[0]=='npm'}),
                ],
                cwd=str(base), capture_output=True, text=True, timeout=300,
            )
        except Exception as exc:
            return f"Validasi dependency gagal dijalankan: {exc}", []
        result_line = None
        for line in (out.stdout or "").splitlines():
            if line.startswith("VALIDATION_JSON "):
                result_line = line[len("VALIDATION_JSON "):]
        if result_line is None or out.returncode != 0:
            snippet = ((out.stderr or "") + (out.stdout or "")).strip().splitlines()
            return "Validasi dependency tidak menghasilkan laporan: " + (snippet[-1][:300] if snippet else f"exit {out.returncode}"), []
        try:
            report = json.loads(result_line)
        except ValueError:
            return "Laporan validasi dependency rusak.", []
        missing = report.get("missing") or []
        load_errors = report.get("loadErrors") or []
        hard_load_errors = [e for e in load_errors if e.split(":", 1)[0] not in degraded]
        warnings = [e for e in load_errors if e.split(":", 1)[0] in degraded]
        # Dependency opsional yang tidak ada/gagal muat: peringatan saja.
        for name in report.get("softMissing") or []:
            warnings.append(f"opsional tidak terpasang di platform ini: {name}")
        warnings += list(report.get("softLoadErrors") or [])
        if missing:
            return "Dependency tidak ditemukan di node_modules setelah instalasi: " + ", ".join(missing[:12]), warnings
        if hard_load_errors:
            message = "Dependency gagal dimuat setelah instalasi: " + "; ".join(hard_load_errors[:6])
            native_hints = self._native_load_hints(base, node_exe, hard_load_errors)
            if native_hints:
                message += " | " + native_hints
            return message, warnings
        self.emit(f"Validasi dependency lolos ({len(deps)} dependency langsung dapat dimuat).")
        return None, warnings

    def _native_load_hints(self, base: Path, node_exe: str | None, load_errors: list[str]) -> str:
        """Petunjuk diagnostik untuk kegagalan modul native (ERR_DLOPEN_FAILED).

        Hanya untuk error yang berbau native (.node/ABI/DLL): sertakan
        versi Node aktif + ABI-nya, versi package terpasang, dan arah
        perbaikan yang benar — tanpa mengganti versi runtime pengguna
        secara diam-diam dan tanpa mengklaim DLL tertentu hilang.
        """
        native_markers = ("ERR_DLOPEN_FAILED", "NODE_MODULE_VERSION", ".node", "different Node.js version")
        hints: list[str] = []
        node_version = self._node_version_of(node_exe) if node_exe else None
        major = None
        if node_version:
            parsed = parse_node_version(node_version)
            major = parsed[0] if parsed else None
        abi_by_major = {16: 93, 18: 108, 20: 115, 21: 120, 22: 127, 23: 131, 24: 137, 25: 141}
        for entry in load_errors[:3]:
            if not any(marker in entry for marker in native_markers):
                continue
            dep = entry.split(":", 1)[0].strip()
            pkg_meta: dict = {}
            if dep:
                pkg_file = base.joinpath("node_modules", *dep.split("/"), "package.json")
                try:
                    pkg_meta = json.loads(pkg_file.read_text(encoding="utf-8", errors="ignore"))
                except (ValueError, OSError):
                    pkg_meta = {}
            version = str(pkg_meta.get("version") or "?")
            parts = [
                f"{dep}@{version}",
                f"Node aktif {node_version or '?'} (ABI {abi_by_major.get(major, '?') if major else '?'})",
            ]
            if dep.startswith("@tensorflow/tfjs-node"):
                parts.append(
                    "prebuild tfjs-node 4.x umumnya tersedia untuk Node 18/20/22; "
                    "pada Node 24/25 binary biasanya tidak tersedia (fallback kompilasi membutuhkan "
                    "C++ toolchain) — pilih Node.js 22 untuk bot ini atau perbarui package tfjs-node"
                )
            parts.append(
                "periksa binary .node sesuai platform/ABI dan Visual C++ Redistributable Windows"
            )
            hints.append("; ".join(parts))
        return " | ".join(hints)[:450]

    def _packages_with_install_scripts(self, base: Path) -> list[str]:
        """Nama paket top-level yang memiliki lifecycle install script."""
        lock = base / "package-lock.json"
        if not lock.is_file():
            lock = base / "npm-shrinkwrap.json"
        names: list[str] = []
        if lock.is_file():
            try:
                data = json.loads(lock.read_text(encoding="utf-8", errors="ignore"))
                seen_names: set[str] = set()
                for key, meta in (data.get("packages") or {}).items():
                    if not key.startswith("node_modules/") or not isinstance(meta, dict) or not meta.get("hasInstallScript"):
                        continue
                    # Hanya paket platform ini yang benar-benar terinstal.
                    # Lockfile memuat SEMUA varian binary lintas-platform
                    # (mis. @ffmpeg-installer/linux-arm64 pada project
                    # Windows); me-rebuild paket yang dilewati npm ci di
                    # platform ini hanya mencetak "rebuilt successfully"
                    # tanpa kerja nyata — dan tampak seperti instalasi
                    # mengulang tanpa selesai.
                    if not _meta_matches_platform(meta):
                        continue
                    pkg_dir = base.joinpath(*key.split("/"))
                    if not (pkg_dir / "package.json").is_file():
                        continue
                    # Semua tingkat tree: paket nested (node_modules/a/node_modules/b)
                    # yang script-nya dilewati fase 1 tetap harus di-rebuild walau
                    # namanya sudah muncul sebagai top-level — npm rebuild <nama>
                    # menangani instance bernama sama di seluruh tree.
                    tail = key.rsplit("node_modules/", 1)[-1].strip("/")
                    # Nama tidak valid tidak pernah masuk command builder:
                    # `npm rebuild <nama>` hanya menerima nama package
                    # bersih — tidak ada argumen "-" atau kosong liar.
                    if not tail or tail == "-" or any(ch.isspace() for ch in tail):
                        continue
                    # Paket yang berstatus optional di lockfile tidak
                    # di-rebuild: ketiadaannya adalah degradasi fitur
                    # opsional, bukan alasan instalasi diulang.
                    if meta.get("optional"):
                        continue
                    # Script node-gyp tanpa compiler C++ hanya menghasilkan
                    # kompilasi gagal berulang (kelas cpu-features). Lewati
                    # secara terbuka; validator tetap menilai paket sesuai
                    # sifat wajib/opsionalnya setelah instalasi.
                    try:
                        installed_meta = json.loads(
                            (pkg_dir / "package.json").read_text(encoding="utf-8", errors="ignore")
                        )
                    except (ValueError, OSError):
                        installed_meta = {}
                    scripts_map = installed_meta.get("scripts") or {}
                    if any("node-gyp" in str(v) for v in scripts_map.values()) and not _has_windows_compiler():
                        self.emit(
                            f"Melewati rebuild {tail}: script node-gyp membutuhkan C++ compiler "
                            "yang tidak tersedia di runner ini."
                        )
                        continue
                    if tail not in seen_names:
                        seen_names.add(tail)
                        names.append(tail)
                return names
            except (ValueError, OSError):
                pass
        # Fallback tanpa lockfile: pindai package.json top-level terpasang.
        root = base / "node_modules"
        try:
            entries = list(root.iterdir()) if root.is_dir() else []
        except OSError:
            return names
        for entry in entries:
            candidates = [entry] if not entry.name.startswith("@") else []
            if entry.name.startswith("@"):
                try:
                    candidates = [s for s in entry.iterdir() if s.is_dir()]
                except OSError:
                    candidates = []
            for cand in candidates:
                pkg_file = cand / "package.json"
                if not pkg_file.is_file():
                    continue
                try:
                    meta = json.loads(pkg_file.read_text(encoding="utf-8", errors="ignore"))
                except (ValueError, OSError):
                    continue
                if not _meta_matches_platform(meta):
                    continue
                scripts = meta.get("scripts") or {}
                if any("node-gyp" in str(v) for v in scripts.values()) and not _has_windows_compiler():
                    continue
                if any(k in scripts for k in ("preinstall", "install", "postinstall")):
                    names.append(cand.name if cand.parent == root else f"{cand.parent.name}/{cand.name}")
        return names

    def _emit_deps_final(
        self,
        runtime: str,
        base: Path,
        status: str,
        *,
        started: float,
        exit_code: int | None = None,
        error: str | None = None,
        current: str | None = None,
    ) -> None:
        total, _kind = _lockfile_total_packages(base, runtime)
        self._emit_deps_progress(
            deps_progress_payload(
                runtime,
                _done_package_count(base, runtime, _expected_package_names(base, runtime)),
                total,
                current,
                max(0.0, time.monotonic() - started),
                status,
                exit_code=exit_code,
                error=error,
            )
        )

    def _run_install_with_progress(
        self, cmd: list[str], base: Path, runtime: str, timeout: float = 1800, validator=None,
        defer_final_success: bool = False, env=None,
    ) -> int:
        """Jalankan installer sambil men-stream progres nyata ke panel.

        Total paket berasal dari lockfile pada basis hitung top-level;
        jumlah terpasang dihitung dari filesystem (node_modules /
        site-packages) oleh watcher thread selama installer berjalan.
        Payload dikirim sebagai baris sistem `[DEPS-PROGRESS] {...}`
        (maks 1×/1.5 dtk, hanya saat berubah atau tiap ≥3 dtk) sehingga
        console web bisa merender progress bar tanpa mengarang angka.
        Status akhir HANYA 'success' bila package manager keluar dengan
        exit code 0 tanpa exception; timeout/interupsi menghasilkan
        'failed'/'interrupted' dengan exit_code dan error yang jelas.
        Timeout default 1800 detik: instalasi besar (ribuan paket) pada
        runner dingin dapat melewati batas lama 900 detik.
        """
        total, total_kind = _lockfile_total_packages(base, runtime)
        expected = _expected_package_names(base, runtime)
        if total is not None:
            self.emit(f"Total paket terdeteksi dari {total_kind}: {total} paket.")
        else:
            self.emit("Total paket tidak diketahui dari lockfile/manifest; progres ditampilkan dari jumlah paket terpasang tanpa persentase.")
        initial = _installed_package_names(base, runtime)
        started = time.monotonic()
        self._emit_deps_progress(
            deps_progress_payload(runtime, _done_package_count(base, runtime, expected), total, None, 0, "installing")
        )
        holder: dict[str, subprocess.Popen] = {}

        def _on_proc(proc: subprocess.Popen) -> None:
            holder["proc"] = proc

        def _watch() -> None:
            seen = set(initial)
            last_current: str | None = None
            last_done = _done_package_count(base, runtime, expected)
            last_emit = time.monotonic()
            while not self._shutdown.is_set():
                proc = holder.get("proc")
                if proc is not None and proc.poll() is not None:
                    break
                names = _installed_package_names(base, runtime)
                new_names = sorted(names - seen)
                if new_names:
                    last_current = self._newest_package_name(base, runtime, new_names)
                    seen |= names
                done = _done_package_count(base, runtime, expected)
                now = time.monotonic()
                if done != last_done or now - last_emit >= 3:
                    current = None if (total is not None and done >= total) else last_current
                    self._emit_deps_progress(
                        deps_progress_payload(
                            runtime, done, total, current, now - started, "installing"
                        )
                    )
                    last_done = done
                    last_emit = now
                if self._shutdown.wait(1.5):
                    break

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
        code: int | None = None
        failure: BaseException | None = None
        try:
            code = self._run_stream(cmd, base, timeout=timeout, on_proc=_on_proc, env=env)
        except BaseException as exc:  # timeout/interrupted dll: tetap laporkan akhir yang jujur
            failure = exc
        watcher.join(timeout=6)
        elapsed = time.monotonic() - started
        final_done = _done_package_count(base, runtime, expected)
        if failure is None and code == 0 and validator is not None:
            # Fase validating terpisah: sukses TIDAK dinyatakan sebelum
            # dependency terbukti dapat dimuat (bukan sekadar folder ada).
            self._emit_deps_progress(
                deps_progress_payload(runtime, final_done, total, None, elapsed, "validating")
            )
            try:
                validation_error = validator()
            except Exception as exc:  # validator tidak boleh meledak tanpa status
                validation_error = f"Validasi dependency gagal: {exc}"
            if validation_error:
                failure = RuntimeError(validation_error)
        if isinstance(failure, InterruptedError):
            status = "interrupted"
        elif failure is None and code == 0:
            status = "success"
        else:
            status = "failed"
        # Status terminal tidak pernah membawa "paket saat ini": nama paket
        # terakhir yang basi tidak boleh tampil seolah instalasi berjalan.
        final_current = None
        # defer_final_success: pemanggil menjalankan fase lanjutan
        # (rebuild script/validasi) dan menulis status akhir sendiri;
        # payload sukses di sini akan berbohong bila fase lanjutan belum
        # berjalan. Kegagalan tetap dilaporkan di sini.
        if not (defer_final_success and status == "success"):
            self._emit_deps_progress(
                deps_progress_payload(
                    runtime,
                    final_done,
                    total,
                    final_current,
                    elapsed,
                    status,
                    exit_code=int(code) if code is not None else None,
                    error=(
                        str(failure)
                        if failure is not None
                        else (summarize_install_failure(self._output_tail) if code not in (0, None) else None)
                    ),
                )
            )
        if failure is not None:
            raise failure
        assert code is not None
        return int(code)

    # -- cache dependency lintas sesi (COS) -------------------------------
    def _node_abi_of(self, node_exe: str | None) -> str:
        """NODE_MODULE_VERSION (ABI native) Node terpilih; '' bila tak terbaca."""
        if not node_exe:
            return ""
        cache = getattr(self, "_node_abi_cache", None)
        if cache is None:
            cache = self._node_abi_cache = {}
        if node_exe in cache:
            return cache[node_exe]
        abi = ""
        try:
            out = subprocess.run(
                [node_exe, "-p", "process.versions.modules"],
                capture_output=True, text=True, timeout=20,
            )
            abi = (out.stdout or "").strip()
        except Exception:
            abi = ""
        cache[node_exe] = abi
        return abi

    def _deps_cache_params(self, runtime: str, base: Path) -> dict:
        manifest = deps_manifest_hash(base, runtime)
        plat, arch = normalized_platform_arch()
        if runtime == "node":
            node_exe = self._select_node_executable(base)
            full_version = self._node_version_of(node_exe) or ""
            import hashlib
            abi = self._node_abi_of(node_exe)
            version = full_version.lstrip('v')
            pm, lock = detect_package_manager(base)
            try:
                executable = self._pm_for_node(node_exe, pm)
                if not (node_exe and executable and abi):
                    raise ValueError('Toolchain tidak lengkap')
                env = self._child_env()
                env['PATH'] = str(Path(node_exe).parent) + os.pathsep + env.get('PATH','')
                pm_version = subprocess.run([executable, '--version'], cwd=base, env=env, timeout=15,
                                            capture_output=True, text=True, check=True).stdout.strip()
                if not re.fullmatch(r'\d+\.\d+\.\d+[\w.+-]*', pm_version):
                    raise ValueError('Versi package manager tidak terbaca')
                digest = hashlib.sha256(json.dumps(['node-links-v1', manifest, pm, pm_version,
                    env.get('NODE_ENV'),env.get('NPM_CONFIG_OMIT'),env.get('NPM_CONFIG_INSTALL_LINKS')]).encode())
                for name, target in sorted(_npm_links(base).items()):
                    digest.update(name.encode())
                    digest.update((target/'package.json').read_bytes())
                manifest = digest.hexdigest()
                if pm == 'npm' and lock and lockfile_in_sync(base) is False:
                    version = ''
            except (OSError, ValueError, subprocess.SubprocessError):
                version = ''  # no cache hit without a verified toolchain
        else:
            venv_py = self._venv_python(base)
            exe = venv_py if venv_py.is_file() else self._select_python_executable(base)
            full_version = self._python_version_of(exe) or ""
            parsed = parse_node_version(full_version)
            # Kunci memakai major.minor (3.11), bukan patch (3.11.9): patch
            # toolcache berganti antar sesi RDP dan tidak mengubah ABI wheel.
            version = f"{parsed[0]}.{parsed[1]}" if parsed else ""
            abi = f"cp{parsed[0]}{parsed[1]}" if parsed else ""
        return {
            "runtime": runtime,
            "manifest_hash": manifest,
            "platform": plat,
            "arch": arch,
            "runtime_version": version,
            "abi": abi,
        }

    def _deps_cache_lookup(self, runtime: str, base: Path) -> dict | None:
        if not self._deps_cache_enabled:
            return None
        try:
            params = self._deps_cache_params(runtime, base)
            if not params.get("runtime_version"):
                self.emit("Versi runtime tidak terbaca; cache dependency cloud tidak dipakai (mencegah ketidakcocokan).", "stderr")
                return None
            result = self.panel.call("POST", "/api/agent3/deps/lookup", params, timeout=20)
        except PanelHttpError as exc:
            if exc.status in (400, 401, 403):
                # Bukan cache miss: panel menolak autentikasi/permintaan
                # agent. Ditampilkan apa adanya (tidak di-retry) dan cache
                # TIDAK dianggap tersedia — instalasi lokal menjadi fallback.
                self.emit(
                    f"Autentikasi agent ditolak panel saat lookup cache dependency "
                    f"({runtime}, HTTP {exc.status}): {exc}. Periksa token agent sesi RDP ini.",
                    "stderr",
                )
            else:
                self.emit(f"Pemeriksaan cache dependency cloud dilewati: {exc}", "stderr")
            return None
        except Exception as exc:
            self.emit(f"Pemeriksaan cache dependency cloud dilewati: {type(exc).__name__}", "stderr")
            return None
        return result if result.get("hit") else None

    def _find_site_packages(self, venv_root: Path) -> Path | None:
        win = venv_root / "Lib" / "site-packages"
        if win.is_dir():
            return win
        for candidate in sorted(venv_root.glob("lib/*/site-packages")):
            if candidate.is_dir():
                return candidate
        return None

    def _build_restored_venv(self, base: Path, extracted_venv: Path) -> Path:
        """Bangun venv BARU di folder sementara lalu transplant site-packages
        dari cache. Venv hasil arsip tidak dipindah utuh: pyvenv.cfg-nya
        menunjuk path interpreter sesi lama yang belum tentu ada di sesi baru.
        Melempar exception bila venv baru tidak lolos validasi import.
        """
        fresh = base / f".venv.restore-{uuid.uuid4().hex}"
        try:
            code = self._run_stream(
                [self._select_python_executable(base), "-m", "venv", str(fresh)], base
            )
            if code != 0:
                raise RuntimeError(f"Pembuatan venv pemulihan gagal dengan exit code {code}.")
            src_sp = self._find_site_packages(extracted_venv)
            dst_sp = self._find_site_packages(fresh)
            if src_sp is None or dst_sp is None:
                raise RuntimeError("Struktur site-packages cache/venv baru tidak ditemukan.")
            shutil.rmtree(dst_sp, ignore_errors=True)
            shutil.copytree(src_sp, dst_sp)
            # Console-script launcher dari venv lama dapat dipakai ulang
            # (mereka menemukan venv dari lokasinya sendiri); lewati
            # interpreter/pip/activate yang sudah benar di venv baru.
            src_scripts = extracted_venv / "Scripts"
            dst_scripts = fresh / "Scripts"
            if src_scripts.is_dir() and dst_scripts.is_dir():
                for item in src_scripts.iterdir():
                    if not item.is_file() or item.is_symlink():
                        continue
                    low = item.name.lower()
                    if low.startswith(("python", "pip")) or low.startswith("activate"):
                        continue
                    try:
                        shutil.copy2(item, dst_scripts / item.name)
                    except OSError:
                        pass
            fresh_py = fresh / "Scripts" / ("python.exe" if sys.platform.startswith("win") else "python")
            if not sys.platform.startswith("win"):
                fresh_py = fresh / "bin" / "python"
            req_names: list[str] = []
            if (base / "requirements.txt").is_file():
                req_names = [name for name, _raw in parse_requirements_file(base / "requirements.txt")]
            elif (base / "pyproject.toml").is_file():
                req_names = pyproject_dependency_names(base)
            error, _warnings = self._validate_python_deps(fresh_py, req_names, {})
            if error:
                raise RuntimeError(error)
            return fresh
        except Exception:
            shutil.rmtree(fresh, ignore_errors=True)
            raise

    def _restore_deps_cache(self, runtime: str, base: Path) -> bool:
        """Pulihkan node_modules/.venv dari cache cloud bila identitas cocok."""
        if not self._deps_cache_enabled:
            return False
        hit = self._deps_cache_lookup(runtime, base)
        if not hit:
            return False
        target_name = "node_modules" if runtime == "node" else ".venv"
        target = base / target_name
        temp_zip = self.project_dir.parent / f".deps-cache-{uuid.uuid4().hex}.zip"
        temp_root = self.project_dir.parent / f".deps-cache-{uuid.uuid4().hex}"
        old = base / f".{target_name}.old-{uuid.uuid4().hex}"
        try:
            self.emit(f"Cache dependency {runtime} ditemukan; mengunduh dan memvalidasi...")
            self.panel.download_to(str(hit.get("download_url") or ""), temp_zip)
            import hashlib

            digest = hashlib.sha256()
            with temp_zip.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            if hit.get("sha256") and digest.hexdigest() != hit["sha256"]:
                raise RuntimeError("Checksum cache dependency tidak cocok.")
            count = extract_dependency_zip(temp_zip, temp_root, runtime)
            extracted = temp_root / target_name
            if not extracted.is_dir():
                raise RuntimeError("Cache dependency tidak memiliki direktori yang diharapkan.")
            if runtime == "python":
                # Python: JANGAN pindahkan .venv utuh (pyvenv.cfg menunjuk
                # interpreter sesi lama). Bangun venv baru dengan interpreter
                # sesi ini lalu transplant site-packages yang sudah tervalidasi.
                fresh = self._build_restored_venv(base, extracted)
                if target.exists():
                    target.rename(old)
                try:
                    shutil.move(str(fresh), str(target))
                    self._write_deps_state("python", base)
                except Exception:
                    shutil.rmtree(target, ignore_errors=True)
                    if old.exists():
                        old.rename(target)
                    raise
            else:
                if target.exists():
                    target.rename(old)
                try:
                    shutil.move(str(extracted), str(target))
                    node_exe = self._select_node_executable(base)
                    state = json.loads(self._deps_state_file(runtime,base).read_text(encoding='utf-8'))
                    identity = self._deps_cache_params(runtime,base)
                    if (not identity['runtime_version'] or state.get('identity') != identity
                            or state.get('hash') != deps_manifest_hash(base,runtime)):
                        raise RuntimeError('Fingerprint cache berbeda dari project atau toolchain aktif.')
                    _restore_npm_links(base, node_exe)
                    error, _warnings = self._validate_node_deps(base, node_exe)
                    if error:
                        raise RuntimeError(error)
                except Exception:
                    shutil.rmtree(target, ignore_errors=True)
                    if old.exists():
                        old.rename(target)
                    raise
            shutil.rmtree(old, ignore_errors=True)
            self.emit(f"Dependency {runtime} dipulihkan dari cache cloud ({count} file) tanpa instalasi ulang.")
            return True
        except Exception as exc:
            if runtime == 'node' and not isinstance(exc, PanelHttpError):
                self._invalid_node_cache_key = hit.get('key')
            self.emit(f"Restore cache dependency {runtime} gagal: {type(exc).__name__}: {exc}", "stderr")
            return False
        finally:
            try:
                temp_zip.unlink()
            except OSError:
                pass
            shutil.rmtree(temp_root, ignore_errors=True)
            # If rollback itself failed, old is the only recoverable copy.

    def _watch_deps_upload(self, upload_id, state_path, archive_sha, chunk_count):
        # Pemantauan tidak menahan lock instalasi ataupun startup bot.
        if not self._deps_watchers.acquire(blocking=False):
            self.emit("Cache diterima panel; pemantauan finalisasi lain sedang aktif.")
            return
        try:
            self._poll_deps_upload(upload_id, state_path, archive_sha, chunk_count)
        except Exception as exc:
            self.emit(f"Status finalisasi cache belum terkonfirmasi ({type(exc).__name__}).", "stderr")
        finally:
            self._deps_watchers.release()

    def _poll_deps_upload(self, upload_id, state_path, archive_sha, chunk_count):
        for attempt in range(90):
            if self._shutdown.wait(min(20, 3 + attempt * 2)):
                return
            try:
                status = self.panel.call("GET", f"/api/agent3/deps/upload/status?upload_id={upload_id}", timeout=15)
            except PanelHttpError as exc:
                if exc.status in (401, 403, 404):
                    break
                continue
            if status.get("state") == "complete" and status.get("cache_key"):
                if status.get("sha256") and status["sha256"] != archive_sha:
                    self.emit("Checksum cache dependency berbeda setelah finalisasi.", "stderr")
                    return
                self.emit(f"Cache dependency terverifikasi dan metadata tersimpan: chunk {chunk_count}/{chunk_count} (100%).")
                try:
                    if json.loads(state_path.read_text(encoding="utf-8")).get("upload_id") == upload_id:
                        state_path.unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
                return
            if status.get("state") == "failed":
                self.emit("Finalisasi cache dependency gagal; status upload disimpan untuk resume.", "stderr")
                return
        self.emit("Finalisasi cache dependency belum terkonfirmasi oleh panel.", "stderr")

    def _upload_deps_chunked(self, temp_zip: Path, params: dict, archive_sha: str | None = None) -> dict:
        """Upload arsip besar secara bertahap/resumable ke panel.

        Arsip dipecah menjadi chunk 8 MB; setiap chunk diverifikasi
        checksum-nya oleh panel. Bila koneksi putus di tengah, percobaan
        berikutnya (di sesi runner yang sama) membaca status server dan
        hanya mengirim chunk yang belum diterima — upload_id disimpan di
        config_dir per checksum arsip agar resume lintas proses runner
        dalam sesi RDP yang sama tetap bekerja.
        """
        import hashlib as _hashlib

        total_size = temp_zip.stat().st_size
        if archive_sha is None:
            digest = _hashlib.sha256()
            with temp_zip.open("rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(block)
            archive_sha = digest.hexdigest()
        chunk_size = DEPS_UPLOAD_CHUNK_SIZE_BYTES
        chunk_count = -(-total_size // chunk_size)
        state_path = Path(self.config.get("config_dir") or ".") / f"deps-upload-{archive_sha[:16]}.json"
        upload_id = None
        received: set[int] = set()
        if state_path.is_file():
            try:
                saved_state = json.loads(state_path.read_text(encoding="utf-8"))
                if (saved_state.get("sha256") == archive_sha and saved_state.get("upload_id")
                        and saved_state.get("params", params) == params):
                    upload_id = str(saved_state["upload_id"])
                    status = self.panel.call(
                        "GET", f"/api/agent3/deps/upload/status?upload_id={upload_id}", timeout=30
                    )
                    if status.get("state") == "complete" or status.get("chunk_count", chunk_count) != chunk_count:
                        # Lookup sudah miss: sesi lama yang selesai bukan bukti bahwa objek masih ada.
                        raise ValueError("Sesi upload lama tidak dapat dipakai kembali")
                    received = {int(i) for i in (status.get("received_chunks") or [])}
                    self.emit(
                        f"Upload cache dependency dilanjutkan: {len(received)}/{chunk_count} chunk sudah di panel."
                    )
            except Exception as exc:
                self.emit(f"Status upload cache lama tidak dapat dibaca ({exc}); upload baru dimulai.", "stderr")
                upload_id = None
                received = set()
        if not upload_id:
            init_params = {
                **params,
                "total_size": total_size,
                "chunk_size": chunk_size,
                "chunk_count": chunk_count,
                "sha256": archive_sha,
            }
            init = self.panel.call("POST", "/api/agent3/deps/upload/init", init_params, timeout=30)
            if not init.get("ok") or not init.get("upload_id"):
                raise RuntimeError(f"Panel menolak memulai upload cache: {init.get('error') or 'respons tidak valid'}")
            upload_id = str(init["upload_id"])
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({"upload_id": upload_id, "sha256": archive_sha, "params": params}), encoding="utf-8")
        with temp_zip.open("rb") as handle:
            for index in range(chunk_count):
                if index in received:
                    handle.seek(chunk_size, 1)
                    continue
                data = handle.read(chunk_size)
                chunk_sha = _hashlib.sha256(data).hexdigest()
                headers = {"X-Upload-Id": upload_id, "X-Chunk-Index": str(index), "X-Chunk-Sha256": chunk_sha}
                attempts = 0
                while True:
                    attempts += 1
                    try:
                        ack = self.panel.upload_bytes("/api/agent3/deps/upload/chunk", data, headers=headers, timeout=300)
                        if not ack.get("ok"):
                            raise RuntimeError("Panel tidak mengonfirmasi chunk dependency.")
                        received.add(index)
                        if len(received) % 4 == 0 or len(received) == chunk_count:
                            self.emit(f"Mengunggah cache dependency: {len(received)}/{chunk_count} chunk diterima panel.")
                        del data
                        break
                    except PanelHttpError as exc:
                        transient = exc.status == 0 or exc.status == 429 or exc.status >= 500
                        if transient and attempts < 4 and not self._shutdown.is_set():
                            self.emit(
                                f"Chunk dependency {index + 1}/{chunk_count} gagal sementara (HTTP {exc.status}); "
                                f"mencoba lagi ({attempts}/4)...",
                                "stderr",
                            )
                            if self._shutdown.wait(min(30, 2 * attempts)):
                                raise
                            continue
                        raise
        # Complete panel sekarang hanya merakit+memverifikasi arsip lalu
        # memfinalisasi ke cloud di latar belakang panel, jadi responsnya
        # cepat. Timeout tetap longgar untuk arsip terbesar (perakitan
        # lokal), tetapi tidak lagi menunggu unggahan cloud bermenit-menit
        # di dalam satu request yang tampak menggantung di 100%.
        self.emit("Memverifikasi ukuran dan checksum arsip dependency di panel...")
        result = self.panel.call(
            "POST", "/api/agent3/deps/upload/complete", {"upload_id": upload_id}, timeout=300
        )
        if not result.get("ok"):
            return result
        if result.get("queued"):
            threading.Thread(target=self._watch_deps_upload, args=(upload_id, state_path, archive_sha, chunk_count),
                             name="deps-upload-status", daemon=True).start()
            return result
        self.emit(f"Cache dependency selesai: chunk {chunk_count}/{chunk_count} (100%).")
        try:
            state_path.unlink(missing_ok=True)
        except OSError:
            pass
        return result

    def _upload_deps_cache(self, runtime: str, base: Path) -> None:
        """Unggah snapshot dependency yang sudah tervalidasi (best-effort)."""
        if not self._deps_cache_enabled:
            return
        target = base / ("node_modules" if runtime == "node" else ".venv")
        if not target.is_dir() or not self._deps_state_file(runtime, base).is_file():
            return
        if runtime == 'node' and not self._deps_state_matches(runtime,base):
            return
        hit = self._deps_cache_lookup(runtime, base)
        if hit and not (runtime == 'node' and hit.get('key') and hit['key'] == getattr(self,'_invalid_node_cache_key',None)):
            return  # sudah ada cache identik
        import zipfile
        from urllib.parse import urlencode

        temp_zip = self.project_dir.parent / f".deps-upload-{uuid.uuid4().hex}.zip"
        limit = max(1, self._deps_cache_max_mb) * 1024 * 1024
        # Prioritas backup: data penting (source/session/database) adalah
        # jalur terpisah dan TIDAK bergantung pada arsip ini. Bila folder
        # dependency melebihi batas arsip, lewati pembuatan+upload arsip
        # sama sekali (hemat waktu/disk RDP) — package.json/lockfile tetap
        # tersimpan sebagai source dan dipakai untuk instalasi efisien.
        total_bytes = 0
        # Gunakan hasil scan yang sama untuk batas ukuran dan isi ZIP.
        # DirEntry memakai metadata enumerasi Windows tanpa stat tambahan.
        self.emit(f"Memindai dependency {runtime} dan menghitung ukuran...")
        files = []
        pending = [(target, target.name)]
        try:
            while pending and total_bytes <= limit:
                directory, prefix = pending.pop()
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if entry.is_symlink():
                            continue
                        rel = f"{prefix}/{entry.name}"
                        if entry.is_dir(follow_symlinks=False):
                            if runtime == "python" and entry.name == "__pycache__":
                                continue
                            if os.name == "nt" and entry.stat(follow_symlinks=False).st_file_attributes & 0x400:
                                continue
                            pending.append((entry.path, rel))
                        elif entry.is_file(follow_symlinks=False):
                            if runtime == "python" and entry.name.endswith(".pyc") and os.path.isfile(entry.path[:-1]):
                                continue  # pertahankan paket bytecode-only
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                            if total_bytes > limit:
                                break
                            files.append((entry.path, rel))
                            if len(files) > 200000:
                                self.emit("Jumlah file cache dependency melebihi batas panel.", "stderr")
                                return
        except OSError as exc:
            self.emit(f"Cache dependency {runtime} gagal dipindai: {exc}", "stderr")
            return
        if total_bytes > limit:
            self.emit(
                f"Backup cache dependency {runtime} dilewati: ukuran folder "
                f"melebihi batas {self._deps_cache_max_mb} MB. Source, lockfile, dan data penting tetap "
                "tersimpan; dependency akan dipasang dari lockfile bila diperlukan.",
                "stderr",
            )
            return
        self.emit(
            f"Menyiapkan arsip cache dependency {runtime} ({len(files)} file, {total_bytes / 1048576:.1f} MiB)..."
        )
        try:
            params = self._deps_cache_params(runtime, base)
            if not params.get("runtime_version"):
                return
            level = 1 if runtime == "python" else 6
            compressed = (".zip", ".gz", ".xz", ".bz2", ".whl", ".png", ".jpg", ".jpeg", ".webp", ".woff2", ".zst")
            last_report = time.monotonic()
            with temp_zip.open("xb", buffering=256 * 1024) as output, zipfile.ZipFile(
                stream := _DependencyZipStream(output, limit), "w", compression=zipfile.ZIP_DEFLATED, compresslevel=level
            ) as archive:
                for archived_files, (path, rel) in enumerate(files, 1):
                    if os.path.islink(path):
                        raise RuntimeError("Dependency berubah saat menyiapkan arsip.")
                    stored = runtime == "python" and rel.lower().endswith(compressed)
                    archive.write(path, rel, compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
                    if archived_files % 250 == 0 and time.monotonic() - last_report >= 2:
                        last_report = time.monotonic()
                        self.emit(
                            f"Menyiapkan arsip cache dependency... ({archived_files}/{len(files)} file, "
                            f"{stream.size / 1048576:.1f} MiB)"
                        )
            del files, archive
            archive_size = temp_zip.stat().st_size
            if archive_size != stream.size:
                raise RuntimeError("Ukuran ZIP tidak sesuai.")
            sha = stream.digest.hexdigest()
            self.emit(f"Mengunggah cache dependency {runtime} ke panel ({archive_size / 1048576:.1f} MiB)...")
            if archive_size > DEPS_UPLOAD_CHUNK_THRESHOLD_BYTES:
                result = self._upload_deps_chunked(temp_zip, params, sha)
            else:
                result = self.panel.upload_file(
                    f"/api/agent3/deps/upload?{urlencode({**params, 'sha256': sha})}",
                    temp_zip,
                    timeout=900,
                )
            if result.get("ok") and (result.get("sha256", sha) != sha or result.get("size_bytes", archive_size) != archive_size):
                raise RuntimeError("Checksum atau ukuran arsip berbeda setelah upload.")
            if result.get("ok") and result.get("queued"):
                self.emit(f"Cache dependency {runtime} diterima panel; finalisasi ke cloud berjalan di latar belakang.")
            elif result.get("ok") and archive_size <= DEPS_UPLOAD_CHUNK_THRESHOLD_BYTES:
                self.emit(f"Cache dependency {runtime} terverifikasi, metadata tersimpan (100%).")
            elif not result.get("ok"):
                self.emit(f"Cache dependency tidak tersimpan: {result.get('error') or 'ditolak panel'}", "stderr")
        except PanelHttpError as exc:
            if exc.status in (400, 401, 403):
                self.emit(
                    f"Autentikasi agent ditolak panel saat upload cache dependency "
                    f"{runtime} (HTTP {exc.status}): {exc}. Dependency TIDAK tersimpan ke cloud; "
                    f"periksa token agent sesi RDP ini.",
                    "stderr",
                )
            else:
                self.emit(f"Cache dependency {runtime} tidak diunggah: {exc}", "stderr")
        except Exception as exc:
            self.emit(f"Cache dependency {runtime} tidak diunggah: {type(exc).__name__}: {exc}", "stderr")
        finally:
            try:
                temp_zip.unlink()
            except OSError:
                pass

    def ensure_deps(self, runtime: str, base_dir: Path | None = None) -> None:
        """Instal dependency hanya bila belum tersedia / manifest berubah.

        Satu instalasi pada satu waktu per proses Runner: command worker
        dan jalur auto-start tidak boleh menulis node_modules bersamaan.
        """
        if not self._install_lock.acquire(blocking=False):
            raise RuntimeError("Instalasi dependency sudah berjalan untuk project ini; tunggu selesai lalu coba lagi.")
        self._deps_fresh_installed = False
        self._npm_rollback = None
        try:
            try:
                self._ensure_deps_inner(runtime, base_dir)
            except BaseException:
                if self._npm_rollback:
                    target, old = self._npm_rollback
                    if target.exists():
                        target.rename(old.with_name('.node_modules.failed-' + uuid.uuid4().hex))
                    old.rename(target)
                raise
            if self._npm_rollback:
                shutil.rmtree(self._npm_rollback[1], ignore_errors=True)
            if getattr(self, "_deps_fresh_installed", False):
                self.emit("Persiapan dependency selesai.")
            self.emit("Dependency siap digunakan.")
            self.emit("Data project sedang dipersiapkan...")
            self._upload_deps_cache(runtime, base_dir or self.project_dir)
        finally:
            self._install_lock.release()

    def _ensure_deps_inner(self, runtime: str, base_dir: Path | None = None) -> None:
        base = base_dir or self.project_dir
        self.emit("Memeriksa dependency...")
        if runtime == "node":
            if not (base / "package.json").is_file():
                self.emit("package.json tidak ditemukan; melewati instalasi dependency Node.js.")
                return
            pm, lockfile = detect_package_manager(base)
            self.emit(f"package.json ditemukan. Package manager: {pm} ({lockfile or 'tanpa lockfile'}).")
            if (base / 'node_modules').is_dir() and self._deps_state_matches('node', base):
                error, _ = self._validate_node_deps(base, self._select_node_executable(base))
                if not error:
                    self.emit('Dependency sudah tersedia. Melewati instalasi module.')
                    return
                self.emit(f'Instalasi lokal tidak valid: {error}', 'stderr')
            if self._restore_deps_cache("node", base):
                return
            self.emit("Dependency belum lengkap atau berubah. Memeriksa instalasi...")
            node_exe = self._select_node_executable(base)
            node_version = self._node_version_of(node_exe)
            min_major = engines_min_node_major(base)
            if node_exe:
                self.emit(
                    f"Node {node_version or '(versi tak terbaca)'} digunakan"
                    + (f" (package.json mensyaratkan >= {min_major})" if min_major else "")
                    + "."
                )
            pm_exe = self._pm_for_node(node_exe, pm)
            if pm == "pnpm" and not pm_exe:
                pm, pm_exe = "npm", self._pm_for_node(node_exe, "npm")
            if pm == "yarn" and not pm_exe:
                pm, pm_exe = "npm", self._pm_for_node(node_exe, "npm")
            if not pm_exe:
                raise RuntimeError(f"Package manager {pm} tidak ditemukan di PATH runner.")
            npm_flags: list[str] = []
            if pm == "npm":
                # Cache persisten sesi + reuse offline: tarball yang sudah
                # ada di cache tidak diunduh ulang; audit/fund dimatikan
                # agar tidak membuang waktu jaringan yang tidak relevan
                # dengan keberhasilan instalasi.
                npm_flags = [
                    '--include=dev',
                    "--prefer-offline",
                    "--no-audit",
                    "--no-fund",
                    "--cache",
                    str(self._npm_cache_dir()),
                    "--fetch-retries=3",
                    "--fetch-retry-mintimeout=5000",
                    "--fetch-retry-maxtimeout=60000",
                ]
            if pm == "npm" and lockfile and lockfile_in_sync(base) is False:
                # Pemulihan TERKONTROL untuk lockfile tidak selaras:
                # hanya package-lock.json yang diselaraskan dari
                # package.json (npm mempertahankan versi terkunci sebisa
                # mungkin), lalu npm ci berjalan seperti biasa. Lockfile
                # tidak pernah dihapus dan tidak ada fallback instalasi
                # buta.
                self.emit(
                    "package-lock.json tidak selaras dengan package.json. Menyelaraskan lockfile terlebih dahulu "
                    "(npm install --package-lock-only) sebelum npm ci..."
                )
                total_pre, _kind_pre = _lockfile_total_packages(base, "node")
                self._emit_deps_progress(
                    deps_progress_payload(
                        "node",
                        _done_package_count(base, "node", None),
                        total_pre,
                        "menyelaraskan package-lock.json",
                        0,
                        "preparing",
                    )
                )
                regen_cmd = [pm_exe, "install", "--package-lock-only", "--ignore-scripts"] + npm_flags
                try:
                    regen_code = self._run_stream(regen_cmd, base, timeout=900)
                except InterruptedError as exc:
                    self._emit_deps_final("node", base, "interrupted", started=time.monotonic(), error=str(exc))
                    raise
                except TimeoutError as exc:
                    msg = f"Penyelarasan package-lock.json timeout: {exc}"
                    self._emit_deps_final("node", base, "failed", started=time.monotonic(), error=msg)
                    raise RuntimeError(msg) from exc
                if regen_code != 0:
                    raise RuntimeError(
                        "Penyelarasan package-lock.json gagal dengan exit code "
                        f"{regen_code}: {summarize_install_failure(self._output_tail)}"
                    )
                self.emit("package-lock.json selaras kembali dengan package.json.")
            if pm == "npm" and lockfile:
                base_cmd = [pm_exe, "ci"]
                label = "npm ci"
            elif pm == "pnpm":
                base_cmd = [pm_exe, "install", "--prefer-offline"] + (["--frozen-lockfile"] if lockfile else [])
                label = "pnpm install"
            elif pm == "yarn":
                base_cmd = [pm_exe, "install"] + (["--frozen-lockfile"] if lockfile else [])
                label = "yarn install"
            else:
                base_cmd = [pm_exe, "install"]
                label = "npm install"
            # Instalasi dua fase:
            #  1) unduh & ekstrak semua paket TANPA menjalankan lifecycle
            #     script (--ignore-scripts). Satu script yang gagal total
            #     (mis. node-pre-gyp tfjs-node: prebuilt Windows tidak
            #     diterbitkan + butuh Visual Studio) tidak lagi membunuh
            #     seluruh npm ci.
            #  2) jalankan script instalasi per paket yang benar-benar
            #     membutuhkannya (lockfile hasInstallScript) melalui
            #     `rebuild <nama>`; kegagalan satu paket dicatat sebagai
            #     degradasi terbuka, bukan kegagalan total.
            # Toolcache registry menolak dua proses npm pada direktori
            # yang sama (lock _install_lock di ensure_deps).
            child_env = self._child_env()
            install_started = time.monotonic()
            self.emit(f"Menginstal dependency menggunakan {label} (fase 1/2: unduh paket)...")
            cmd = base_cmd + ["--ignore-scripts"] + (npm_flags if pm == "npm" else [])
            # npm ci replaces node_modules. Preserve it until the new install passes validation.
            modules = base / 'node_modules'
            if pm == 'npm' and lockfile and modules.is_dir() and not modules.is_symlink():
                old = base / ('.node_modules.old-' + uuid.uuid4().hex)
                modules.rename(old)
                self._npm_rollback = (modules, old)
            try:
                code = self._run_install_with_progress(
                    cmd, base, "node", defer_final_success=True, env=child_env
                )
            except InterruptedError as exc:
                self._emit_deps_final("node", base, "interrupted", started=install_started, error=str(exc))
                raise
            if code != 0:
                raise RuntimeError(
                    f"{label} gagal dengan exit code {code}: {summarize_install_failure(self._output_tail)}"
                )
            degraded: dict[str, str] = {}
            if pm in {"npm", "pnpm"}:
                script_packages = self._packages_with_install_scripts(base)
                self.emit(
                    f"Fase 2/2: menjalankan script instalasi untuk {len(script_packages)} paket..."
                    if script_packages
                    else "Fase 2/2: tidak ada paket yang membutuhkan script instalasi."
                )
                for name in script_packages:
                    self._emit_deps_progress(
                        deps_progress_payload(
                            "node",
                            _done_package_count(base, "node", None),
                            _lockfile_total_packages(base, "node")[0],
                            name,
                            time.monotonic() - install_started,
                            "installing",
                        )
                    )
                    rebuild_cmd = [pm_exe, "rebuild", name] + (npm_flags if pm == "npm" else [])
                    try:
                        rcode = self._run_stream(rebuild_cmd, base, timeout=900, env=child_env)
                    except InterruptedError as exc:
                        self._emit_deps_final(
                            "node", base, "interrupted", started=install_started, error=str(exc), current=name
                        )
                        raise
                    except TimeoutError as exc:
                        degraded[name] = f"{name}: timeout script instalasi ({exc})"
                        self.emit(f"Script instalasi {name} timeout; paket ditandai terdegradasi.", "stderr")
                        continue
                    except Exception as exc:  # proses gagal spawn dsb: degradasi, bukan status menggantung
                        degraded[name] = f"{name}: {type(exc).__name__}: {exc}"
                        self.emit(f"Script instalasi {name} gagal dijalankan; paket ditandai terdegradasi.", "stderr")
                        continue
                    if rcode != 0:
                        summary = summarize_install_failure(self._output_tail)
                        hint = ""
                        joined_tail = "\n".join(self._output_tail)
                        if "Visual Studio" in joined_tail or "Pre-built binaries not installable" in joined_tail:
                            hint = " (butuh Visual Studio Build Tools yang tidak tersedia di runner, atau prebuilt Windows tidak diterbitkan)"
                        degraded[name] = f"{name}: {summary}{hint}"
                        self.emit(f"Script instalasi {name} gagal (exit {rcode}); paket ditandai terdegradasi.", "stderr")
                # Script lifecycle project itu sendiri (install/prepare).
                try:
                    root_scripts = json.loads((base / "package.json").read_text(encoding="utf-8", errors="ignore")).get("scripts") or {}
                except (ValueError, OSError):
                    root_scripts = {}
                for script_name in ("preinstall", "install", "prepare"):
                    if script_name not in root_scripts:
                        continue
                    try:
                        rcode = self._run_stream([pm_exe, "run", script_name], base, timeout=900, env=child_env)
                    except InterruptedError as exc:
                        self._emit_deps_final(
                            "node", base, "interrupted", started=install_started, error=str(exc)
                        )
                        raise
                    except TimeoutError as exc:
                        degraded[f"<root> {script_name}"] = str(exc)
                        continue
                    except Exception as exc:
                        degraded[f"<root> {script_name}"] = f"{type(exc).__name__}: {exc}"
                        continue
                    if rcode != 0:
                        degraded[f"<root> {script_name}"] = summarize_install_failure(self._output_tail)
            elif pm == "yarn":
                self.emit("Package manager yarn: fase script per-paket dilewati (dukungan rebuild per-paket tidak tersedia).", "stderr")
            # Fase validasi: dependency harus benar-benar dapat dimuat.
            total_now, _kind_now = _lockfile_total_packages(base, "node")
            self._emit_deps_progress(
                deps_progress_payload(
                    "node",
                    _done_package_count(base, "node", None),
                    total_now,
                    None,
                    time.monotonic() - install_started,
                    "validating",
                )
            )
            validation_error, load_warnings = self._validate_node_deps(base, node_exe, set(degraded))
            warnings = list(degraded.values()) + load_warnings
            if validation_error:
                self._emit_deps_final(
                    "node", base, "failed", started=install_started, exit_code=0, error=validation_error
                )
                raise RuntimeError(validation_error)
            self._write_deps_state("node", base, degraded=set(degraded))
            warning_text = None
            if warnings:
                warning_text = "Dependency terdegradasi: " + "; ".join(warnings)[:420]
                self.emit(f"Instalasi selesai dengan {len(warnings)} peringatan degradasi: {warning_text}", "stderr")
            self._emit_deps_final(
                "node", base, "success", started=install_started, exit_code=0, error=warning_text
            )
            self._deps_fresh_installed = True
            self.emit("Dependency berhasil diinstal dan tervalidasi.")
            return

        # Python
        selected_py = self._select_python_executable(base)
        self.emit(
            f"Memeriksa project Python... Python {self._python_version_of(selected_py) or sys.version.split()[0]} "
            f"({selected_py}) tersedia."
        )
        # Urutan deklarasi yang jelas: requirements.txt → requirements-dev.txt
        # (hanya bila requirements utama tidak ada) → pyproject.toml.
        requirements = base / "requirements.txt"
        if not requirements.is_file() and (base / "requirements-dev.txt").is_file():
            requirements = base / "requirements-dev.txt"
        pyproject = base / "pyproject.toml"
        if requirements.is_file():
            self.emit(f"{requirements.name} ditemukan.")
        elif pyproject.is_file():
            self.emit("pyproject.toml ditemukan.")
        self.emit("Memeriksa virtual environment...")
        venv_python = self._venv_python(base)
        created = False
        if venv_python.is_file() and self._preferred_python_version:
            # venv dari versi Python lain tidak dipakai ulang diam-diam:
            # wheel/native bisa tidak cocok. Buat ulang venv (regenerable,
            # di luar snapshot persisten) sebelum instalasi.
            existing_ver = self._python_version_of(venv_python) or ""
            existing_mm = ".".join(existing_ver.split(".")[:2])
            if existing_mm and existing_mm != self._preferred_python_version:
                self.emit(
                    f"Virtual environment memakai Python {existing_ver}; pilihan bot Python "
                    f"{self._preferred_python_version} — membuat ulang venv."
                )
                shutil.rmtree(base / ".venv", ignore_errors=True)
        if not self._deps_state_matches("python", base) and self._restore_deps_cache("python", base):
            return
        if not venv_python.is_file():
            self.emit("Membuat virtual environment Python project...")
            code = self._run_stream(
                [self._select_python_executable(base), "-m", "venv", str(base / ".venv")], base
            )
            if code != 0:
                raise RuntimeError(f"Pembuatan venv gagal dengan exit code {code}.")
            created = True
        else:
            self.emit("Virtual environment sudah tersedia.")
        if not requirements.is_file() and not pyproject.is_file():
            if (base / "Pipfile").is_file():
                raise RuntimeError(
                    "Project menggunakan Pipfile tetapi tidak ada requirements.txt/pyproject.toml. "
                    "Tambahkan requirements.txt atau atur dependency di pyproject.toml."
                )
            self.emit("Tidak ada requirements.txt/pyproject.toml; melewati instalasi dependency.")
            return
        if not created and self._deps_state_matches("python", base):
            # State cocok bukan alasan melewatkan validasi import: jalankan
            # pemeriksaan venv yang sama agar modul hilang terdeteksi di
            # sini (dengan penyebab jelas), bukan sebagai crash bot nanti.
            if requirements.is_file():
                skip_names = [name for name, _raw in parse_requirements_file(requirements)]
            else:
                skip_names = pyproject_dependency_names(base)
            if skip_names:
                skip_error, _skip_warnings = self._validate_python_deps(venv_python, skip_names, {})
                if skip_error:
                    self._emit_deps_final("python", base, "failed", started=time.monotonic(),
                                          error=skip_error)
                    raise RuntimeError(skip_error)
            self.emit("Dependency sudah sesuai. Melewati instalasi ulang.")
            return
        self.emit("Dependency belum tersedia atau berubah. Menginstal dependency yang belum tersedia...")
        pip_cache = str(self._pip_cache_dir())
        base_pip = [str(venv_python), "-m", "pip", "--cache-dir", pip_cache]
        install_started = time.monotonic()
        if requirements.is_file() and _forced_aiogram2(parse_requirements_file(requirements)):
            _pyver = self._python_version_of(venv_python) or self._python_version_of(selected_py) or ""
            _parsed = parse_node_version(_pyver)
            if _parsed is not None and (_parsed[0], _parsed[1]) >= (3, 12):
                guidance = (
                    f"Requirements mematok aiogram 2.x tetapi venv memakai Python {_pyver}. "
                    "aiogram 2.x membutuhkan aiohttp 3.8.x yang tidak memiliki wheel untuk CPython 3.12+ "
                    "di Windows, sehingga pip selalu jatuh ke kompilasi source (MSVC) dan gagal di runner ini. "
                    "Pilih Python 3.11 untuk bot ini di Konfigurasi (wheel aiohttp 3.8 tersedia untuk cp311; "
                    "API aiogram 2.x seperti executor/callback_data tetap sama). "
                    "Migrasi ke aiogram 3.x bukan pengganti drop-in."
                )
                self.emit(guidance, "stderr")
                self._emit_deps_final("python", base, "failed", started=install_started, error=guidance)
                raise RuntimeError(guidance)
        if requirements.is_file():
            # Fase 1: wheel-only. Package dengan wheel kompatibel Python/OS/
            # arsitektur ini terpasang tanpa kompilasi apa pun (tidak ada
            # cl.exe yang disentuh bila tidak perlu).
            self.emit("Fase 1/2: menginstal wheel yang tersedia (--only-binary)...")
            total_now, _kind_now = _lockfile_total_packages(base, "python")
            self._emit_deps_progress(
                deps_progress_payload("python", _done_package_count(base, "python", None), total_now,
                                      "mengunduh wheel", 0, "installing")
            )
            binary_cmd = base_pip + ["install", "--only-binary=:all:", "-r", str(requirements)]
            try:
                binary_code = self._run_stream(binary_cmd, base, timeout=1200)
            except InterruptedError as exc:
                self._emit_deps_final("python", base, "interrupted", started=install_started, error=str(exc))
                raise
            except TimeoutError as exc:
                self._emit_deps_final("python", base, "failed", started=install_started,
                                      error=f"Instalasi wheel timeout: {exc}")
                raise RuntimeError(f"Instalasi wheel timeout: {exc}") from exc
            if binary_code == 0:
                # Exit code pip bukan bukti import berhasil: validasi dulu.
                req_names = [name for name, _raw in parse_requirements_file(requirements)]
                if not req_names:
                    self.emit(
                        "requirements tidak mendeklarasikan package apa pun; tidak ada validasi import yang dilakukan.",
                        "stderr",
                    )
                validation_error, load_warnings = self._validate_python_deps(venv_python, req_names, {})
                if validation_error:
                    self._emit_deps_final("python", base, "failed", started=install_started, exit_code=0,
                                          error=validation_error)
                    raise RuntimeError(validation_error)
                self._write_deps_state("python", base)
                warning_text = ("; ".join(load_warnings)[:420] if load_warnings else None)
                self._emit_deps_final("python", base, "success", started=install_started, exit_code=0,
                                      error=warning_text)
                self._deps_fresh_installed = True
                self.emit("Dependency berhasil diinstal dan tervalidasi.")
                return
            # Fase 2: sebagian package tidak punya wheel. Instal satu per
            # satu dengan --prefer-binary: yang punya wheel tetap cepat;
            # yang hanya ada sdist diberi degradasi terbuka per package,
            # bukan menggagalkan seluruh instalasi dalam satu resolusi pip.
            self.emit(
                "Fase 2/2: sebagian package tidak memiliki wheel; menginstal per package (--prefer-binary)...",
                "stderr",
            )
            req_specs = parse_requirements_file(requirements)
            degraded: dict[str, str] = {}
            for dist_name, raw_spec in req_specs:
                label_pkg = dist_name or raw_spec[:60]
                self._emit_deps_progress(
                    deps_progress_payload("python", _done_package_count(base, "python", None), total_now,
                                          label_pkg, time.monotonic() - install_started, "installing")
                )
                # Wheel dulu per package (tanpa kompilasi); hanya bila tidak
                # ada wheel yang cocok, izinkan sdist dengan --prefer-binary.
                pkg_cmd = base_pip + ["install", "--only-binary=:all:", raw_spec]
                try:
                    pkg_code = self._run_stream(pkg_cmd, base, timeout=900)
                    if pkg_code != 0:
                        pkg_cmd = base_pip + ["install", "--prefer-binary", raw_spec]
                        pkg_code = self._run_stream(pkg_cmd, base, timeout=1200)
                except InterruptedError as exc:
                    self._emit_deps_final("python", base, "interrupted", started=install_started,
                                          error=str(exc), current=label_pkg)
                    raise
                except TimeoutError as exc:
                    degraded[dist_name or raw_spec] = f"{label_pkg}: timeout instalasi ({exc})"
                    continue
                if pkg_code != 0:
                    summary = summarize_install_failure(self._output_tail)
                    building = _building_wheel_target(self._output_tail)
                    if building and building.lower() not in label_pkg.lower():
                        pyver = self._python_version_of(venv_python) or "?"
                        degraded[dist_name or raw_spec] = (
                            f"{label_pkg}: gagal membangun {building} dari source: {summary} "
                            f"(wheel untuk Python {pyver}/Windows x64 tidak tersedia pada constraint saat ini; "
                            f"contoh: aiohttp 3.8.x dari aiogram 2.x tidak punya wheel cp312, "
                            f"sedangkan aiogram 3.x memakai aiohttp>=3.9 yang punya wheel)"
                        )
                    else:
                        degraded[dist_name or raw_spec] = f"{label_pkg}: {summary}"
                    self.emit(f"Package {label_pkg} gagal dipasang (exit {pkg_code}); ditandai terdegradasi.", "stderr")
            validation_error, load_warnings = self._validate_python_deps(
                venv_python, [name for name, _raw in req_specs], degraded
            )
            if validation_error:
                # Package wajib yang gagal TIDAK menjadi peringatan sukses:
                # instalasi gagal dan bot tidak dijalankan (handle_start
                # berhenti di sini).
                if degraded:
                    validation_error += " | Kegagalan instalasi: " + "; ".join(
                        degraded[k] for k in degraded if k.lower() in validation_error.lower()
                    )[:300]
                self._emit_deps_final("python", base, "failed", started=install_started, exit_code=0,
                                      error=validation_error)
                raise RuntimeError(validation_error)
            warnings = load_warnings
            self._write_deps_state("python", base)
            warning_text = None
            if warnings:
                warning_text = "Peringatan validasi: " + "; ".join(warnings)[:420]
                self.emit(f"Instalasi selesai dengan peringatan: {warning_text}", "stderr")
            self._emit_deps_final("python", base, "success", started=install_started, exit_code=0, error=warning_text)
            self._deps_fresh_installed = True
            self.emit("Dependency berhasil diinstal dan tervalidasi.")
            return
        # pyproject.toml: satu instalasi project dengan preferensi binary.
        label = "pip install . (pyproject.toml)"
        cmd = base_pip + ["install", "--prefer-binary", "."]
        self.emit(f"Menginstal dependency menggunakan {label}...")
        code = self._run_install_with_progress(cmd, base, "python")
        if code != 0:
            pyver = self._python_version_of(venv_python) or "?"
            raise RuntimeError(
                f"{label} gagal dengan exit code {code} (Python {pyver}): "
                f"{summarize_install_failure(self._output_tail)}"
            )
        declared = pyproject_dependency_names(base)
        if not declared:
            self.emit(
                "pyproject.toml tidak mendeklarasikan dependencies; tidak ada daftar package yang dikarang runner.",
                "stderr",
            )
        validation_error, load_warnings = self._validate_python_deps(venv_python, declared, {})
        if validation_error:
            raise RuntimeError(validation_error)
        if load_warnings:
            self.emit("Peringatan validasi: " + "; ".join(load_warnings)[:300], "stderr")
        self._write_deps_state("python", base)
        self._deps_fresh_installed = True
        self.emit("Dependency berhasil diinstal.")

    # -- bot lifecycle ---------------------------------------------------------
    def _reader(self, stream, name: str) -> None:
        # readline() eksplisit: iterasi `for line in stream` pada pipe
        # dapat menahan data di buffer internal reader saat proses mati
        # cepat, sehingga baris error terakhir hilang. Setiap baris yang
        # terbaca juga disimpan ke tail bot untuk ringkasan exit-code.
        try:
            while True:
                line = stream.readline(8192)
                if not line:
                    break
                text = line.rstrip("\r\n")[:2000]
                self._bot_output_tail.append(text)
                if len(self._bot_output_tail) > 120:
                    del self._bot_output_tail[: len(self._bot_output_tail) - 120]
                self.emit(text, name)
        except Exception:
            pass

    def _join_bot_readers(self, timeout: float = 5.0) -> None:
        """Tunggu thread reader menguras pipe sampai EOF (output terakhir
        tidak hilang hanya karena proses mati lebih dulu dari reader)."""
        deadline = time.monotonic() + timeout
        for thread in list(self._bot_reader_threads):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

    def _bot_tail_summary(self, max_lines: int = 6) -> str:
        """Baris output bot terakhir yang bermakna, untuk pesan exit code."""
        picked: list[str] = []
        for line in reversed(self._bot_output_tail):
            text = line.strip()
            if not text:
                continue
            picked.append(text)
            if len(picked) >= max_lines:
                break
        picked.reverse()
        return " | ".join(picked)[:450]

    def bot_running(self) -> bool:
        return self._bot_proc is not None and self._bot_proc.poll() is None

    def build_start_command(self, runtime_cfg: str, entry_cfg: str | None) -> tuple[str, list[str]]:
        """Tentukan perintah start. Node memakai scripts.start bila ada
        (dan entry point eksplisit dari konfigurasi selalu didahulukan);
        tanpa keduanya dan tanpa file entry standar, error yang jelas."""
        explicit_valid = bool(entry_cfg) and (self.project_dir / entry_cfg).is_file()
        if entry_cfg and not explicit_valid:
            self.emit(
                f"Entry point hasil konfigurasi lama '{entry_cfg}' tidak ditemukan di project ini; "
                "deteksi otomatis digunakan sebagai gantinya.",
                "stderr",
            )
        runtime, entry = detect_entry(self.project_dir, runtime_cfg, entry_cfg)
        if runtime is None:
            raise RuntimeError(
                "Project tidak dikenali sebagai Node.js/Python. Tambahkan package.json (Node.js) "
                "atau requirements.txt/main.py (Python) di File Manager, atau atur runtime di Konfigurasi."
            )
        if runtime == "node":
            base = effective_project_dir(self.project_dir, runtime_cfg, entry_cfg)
            node = self._select_node_executable(base)
            if not node:
                raise RuntimeError("Node.js tidak ditemukan di PATH runner.")
            self._start_env_overrides = {}
            self._prestart_pending = False
            start_script = package_start_script(base) if not explicit_valid else None
            if start_script:
                # Windows CMD tidak mengenal prefiks env POSIX
                # ("NODE_ENV=development node index.js" → 'NODE_ENV' is not
                # recognized ...). Bila script start berbentuk itu (atau
                # cross-env ... node ...) dan perintah intinya `node ...`,
                # jalankan node langsung dengan env yang sama sebagai
                # environment proses — perilaku NODE_ENV tidak berubah,
                # dan prestart tetap dijalankan handle_start sebelumnya.
                parsed = parse_env_prefixed_command(start_script)
                if parsed is not None and sys.platform.startswith("win"):
                    env_overrides, rest = parsed
                    self._start_env_overrides = env_overrides
                    if package_named_script(base, "prestart"):
                        self._prestart_pending = True
                    self.emit(
                        "Script start memakai prefiks environment POSIX yang tidak dikenali Windows CMD; "
                        f"menjalankan node langsung dengan environment {env_overrides} "
                        + ("setelah menjalankan prestart." if self._prestart_pending else ".")
                    )
                    return runtime, [node, *rest[1:]], base
                pm, _lock = detect_package_manager(base)
                pm_exe = self._pm_for_node(node, pm)
                if not pm_exe and pm != "npm":
                    pm, pm_exe = "npm", self._pm_for_node(node, "npm")
                if pm_exe:
                    self.emit(f"Script start ditemukan pada package.json; menggunakan '{pm} start'.")
                    return runtime, [pm_exe, "start"], base
                self.emit("Package manager untuk script start tidak ditemukan; menjalankan entry point langsung.")
            if entry is None:
                raise RuntimeError(
                    "Entry point Node.js tidak ditemukan (tidak ada scripts.start dan tidak ada index.js/server.js/app.js/main.js). "
                    "Tambahkan script start di package.json atau atur Entry point di halaman Konfigurasi."
                )
            return runtime, [node, str(entry)], base
        base = effective_project_dir(self.project_dir, runtime_cfg, entry_cfg)
        if entry is None:
            found_py = _find_python_files(self.project_dir)
            detail = (
                "File Python yang ditemukan di project (kedalaman ≤3 folder): " + ", ".join(found_py)
                if found_py
                else "Tidak ada file .py sama sekali dalam kedalaman 3 folder project."
            )
            raise RuntimeError(
                "Entry point Python tidak ditemukan (tidak ada main.py/app.py/bot.py/run.py yang unik di root maupun subfolder). "
                + detail
                + " Atur Entry point secara eksplisit di halaman Konfigurasi Bot Manager."
            )
        python_exe = str(self._venv_python(base)) if self._venv_python(base).is_file() else self._select_python_executable(base)
        return runtime, [python_exe, str(entry)], base

    def start_bot(self, cmd: list[str], runtime: str, label: str, cwd: Path | None = None) -> None:
        # FFmpeg global dipastikan SEBELUM _bot_lock diambil (unduhan
        # self-heal tidak boleh menahan Stop) dan sebelum _child_env
        # dipakai proses bot di bawah.
        self._ensure_ffmpeg()
        with self._bot_lock:
            if self.bot_running():
                self.emit("Bot sudah berjalan; instance kedua tidak dibuat.")
                self._bot_status = "running"
                return
            work_dir = cwd or self.project_dir
            self.emit(f"Menjalankan bot: {label} (cwd={work_dir}) perintah: {' '.join(str(c) for c in cmd)}")
            child_env = self._child_env()
            if runtime == "python":
                child_env.setdefault("PYTHONUNBUFFERED", "1")
            child_env.update(self._start_env_overrides or {})
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(work_dir),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=child_env,
                )
            except OSError as exc:
                raise RuntimeError(
                    f"Gagal menjalankan bot (cwd={work_dir}, perintah={' '.join(str(c) for c in cmd)}): "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            self._bot_proc = proc
            self._bot_runtime = runtime
            self._bot_status = "running"
            self._bot_error = None
            self._bot_exit_code = None
            self._bot_output_tail = []
            self._bot_reader_threads = []
            self._bot_started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if proc.stdout:
                reader = threading.Thread(target=self._reader, args=(proc.stdout, "stdout"), daemon=True)
                reader.start()
                self._bot_reader_threads.append(reader)
            if proc.stderr:
                reader = threading.Thread(target=self._reader, args=(proc.stderr, "stderr"), daemon=True)
                reader.start()
                self._bot_reader_threads.append(reader)
            threading.Thread(target=self._watcher, args=(proc,), daemon=True).start()
            self.emit(f"Memeriksa proses bot (pid {proc.pid})…")

    def write_stdin(self, text: str) -> bool:
        """Tulis teks pengguna langsung ke stdin proses bot yang berjalan.

        Tanpa shell apa pun (tidak ada command injection): teks ditulis
        apa adanya ke pipe stdin child, diakhiri newline bila belum ada.
        Menampilkan input di Console lewat stream "user" agar pengguna
        melihat apa yang dikirimnya. False bila bot tidak berjalan.
        """
        text = str(text or "")
        if len(text) > 1000:
            text = text[:1000]
        with self._stdin_lock:
            with self._bot_lock:
                proc = self._bot_proc
            if proc is None or proc.poll() is not None or proc.stdin is None:
                self.emit("Input console tidak dikirim: bot tidak sedang berjalan.", "stderr")
                return False
            payload = text if text.endswith("\n") else text + "\n"
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                self.emit(f"Input console gagal ditulis ke bot: {exc}", "stderr")
                return False
        for line in text.rstrip("\r\n").splitlines() or [text]:
            self.emit(f"> {line}", "user")
        return True

    def _watcher(self, proc: subprocess.Popen) -> None:
        code = proc.wait()
        # Kuras stdout/stderr dulu: baris error terakhir (stack trace)
        # harus masuk antrean log sebelum status exit dilaporkan.
        self._join_bot_readers(timeout=5.0)
        with self._bot_lock:
            if self._bot_proc is proc:
                self._bot_exit_code = code
                if self._bot_status == "running":
                    self._bot_status = "crashed" if code != 0 else "offline"
                    if code != 0:
                        tail = self._bot_tail_summary()
                        self._bot_error = (
                            f"Bot berhenti dengan exit code {code}: {tail}"
                            if tail
                            else f"Bot berhenti dengan exit code {code} tanpa output."
                        )
                self._bot_proc = None
        signal_note = f" (signal {-code})" if code < 0 else ""
        self.emit(f"Bot process exited with code {code}{signal_note}.")

    def stop_bot(self) -> None:
        self._stop_process()
        self._save_runtime(force=True)

    def _stop_process(self) -> None:
        # Stop eksplisit (perintah user / stop-check) adalah keputusan akhir
        # untuk sesi ini: auto-start TIDAK boleh menyalakan bot kembali
        # setelahnya. Tanpa ini, loop utama meluncurkan auto-start lagi
        # begitu start yang terinterupsi selesai — status yang semula
        # STOPPED berubah kembali menjadi preparing/starting sendiri.
        self._auto_start_done = True
        self._active_session = None
        with self._bot_lock:
            proc = self._bot_proc
            if proc is None or proc.poll() is not None:
                self._bot_status = "offline"
                return
            self._bot_status = "stopping"
            pid = proc.pid
        self.emit(f"Stopping bot process tree (pid {pid})...")
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=20)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError('Proses bot masih menulis data; Stop dibatalkan.') from exc
        with self._bot_lock:
            if self._bot_proc is proc:
                self._bot_proc = None
            self._bot_status = "offline"
            self._bot_started_at = None
        self.emit("Bot stopped.")
        try:
            self._sync_project_delta(force=True)
        except Exception:
            pass

    # -- commands ---------------------------------------------------------------
    def handle_deploy(self) -> tuple[bool, str | None]:
        self.emit("Preparing project...")
        self.ensure_project_files()
        return True, None

    def _verify_restored_databases(self, base: Path) -> None:
        """Verifikasi integritas database hasil restore SEBELUM bot jalan.

        Setiap file .db/.sqlite/.sqlite3 di project (di luar artefak
        dependency) diperiksa dengan PRAGMA integrity_check memakai
        interpreter host runner (stdlib sqlite3, read-only). Database
        korup/tidak terbaca menggagalkan start dengan penyebab jelas —
        bot TIDAK PERNAH dijalankan di atas database kosong hasil restore
        yang rusak seolah semuanya normal. Nama tabel saja yang dicatat
        sebagai hitungan diagnostik; isi tidak pernah diekspos.
        """
        db_files: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [
                d for d in dirnames
                if d.lower() not in _REGENERABLE_DIRS and not _is_staging_dir_name(d)
            ]
            for name in filenames:
                candidate = Path(dirpath) / name
                if candidate.is_symlink() or name.lower().endswith(('-wal', '-shm', '-journal')):
                    continue
                if name.lower().endswith(_RUNTIME_STATE_SUFFIXES + ('.db3',)) or _sqlite_header(candidate):
                    db_files.append(candidate)
        if not db_files:
            return
        script = (
            "import json,sqlite3,sys,pathlib\n"
            "out=[]\n"
            "for raw in json.load(sys.stdin):\n"
            " p=raw.replace(chr(92),'/')\n"
            " try:\n"
            "  if not pathlib.Path(p).stat().st_size: raise ValueError('empty')\n"
            "  c=sqlite3.connect(pathlib.Path(p).resolve().as_uri()+'?mode=ro',uri=True)\n"
            "  c.execute('PRAGMA trusted_schema=OFF')\n"
            "  integrity=c.execute('PRAGMA integrity_check').fetchone()\n"
            "  tables=c.execute(\"SELECT COUNT(*) FROM sqlite_master WHERE type='table'\").fetchone()[0]\n"
            "  c.close()\n"
            "  out.append({'path':raw,'integrity':str(integrity[0] if integrity else ''),'tables':int(tables)})\n"
            " except Exception as exc:\n"
            "  out.append({'path':raw,'error':type(exc).__name__})\n"
            "print('DBVERIFY_JSON '+json.dumps(out))\n"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", script], input=json.dumps([str(p) for p in db_files]),
                capture_output=True, text=True, timeout=120,
            )
        except Exception as exc:
            raise RuntimeError(f"Verifikasi database hasil restore gagal dijalankan: {type(exc).__name__}: {exc}") from exc
        report = None
        for line in (proc.stdout or "").splitlines():
            if line.startswith("DBVERIFY_JSON "):
                try:
                    report = json.loads(line[len("DBVERIFY_JSON "):])
                except ValueError:
                    report = None
        if report is None:
            snippet = ((proc.stderr or "") + (proc.stdout or "")).strip().splitlines()
            raise RuntimeError(
                "Verifikasi database hasil restore tidak menghasilkan laporan: "
                + (snippet[-1][:300] if snippet else f"exit {proc.returncode}")
            )
        failures = []
        for entry in report:
            rel = entry.get("path") or "?"
            try:
                rel = str(Path(rel).relative_to(base))
            except Exception:
                pass
            if entry.get("error"):
                failures.append(f"{rel} ({entry['error']})")
            elif str(entry.get("integrity") or "").lower() != "ok":
                failures.append(f"{rel} (integrity_check={entry.get('integrity') or '?'})")
        if failures:
            raise RuntimeError(
                "Database hasil restore tidak valid, bot tidak dijalankan: " + "; ".join(failures[:4])
            )
        self.emit(
            f"Verifikasi database hasil restore lolos ({len(report)} database, "
            + ", ".join(f"{Path(str(e.get('path') or '')).name}:{e.get('tables', 0)} tabel" for e in report[:4])
            + ")."
        )

    def _verify_restored_sessions(self, base: Path, entry_dir: Path | None = None) -> None:
        """Periksa session WhatsApp/auth hasil restore sebelum bot jalan.

        - creds.json korup (tidak valid JSON) pada direktori sesi aktif
          (punya kunci pendamping / path state runtime / root) → startup
          gagal dengan jelas. creds.json stray di folder lain hanya
          diperingatkan (bukan sesi aktif, tidak boleh menghentikan bot).
        - creds.json ada tetapi TANPA file kunci pendamping Baileys
          (app-state-sync-key-*.json) → session tidak lengkap: bot akan
          meminta pairing lagi. Ini dicatat keras sebagai peringatan
          diagnostik (bukan startup gagal) karena sebabnya ada di backup
          lama; snapshot berikutnya dengan salinan parsial kini akan
          melengkapi kunci-kuncinya.
        Sesi aktif ditentukan di akhir: creds valid di bawah direktori
        entry point yang dijalankan (cwd bot) diutamakan, lalu yang
        paling banyak kunci pendampingnya. Hasilnya disimpan dan
        dilaporkan ke panel lewat heartbeat (_status_block) agar
        status Cloud menunjuk sesi aktual script ini — bukan agregat
        seluruh arsip sesi lama.
        Isi kredensial tidak pernah dicatat — hanya path, status, dan
        jumlah file pendamping.
        """
        creds_files: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [
                d for d in dirnames
                if d.lower() not in _REGENERABLE_DIRS and not _is_staging_dir_name(d)
            ]
            for name in filenames:
                if name.lower() == "creds.json":
                    creds_files.append(Path(dirpath) / name)
        session_candidates: list[dict] = []
        for creds in creds_files:
            rel = creds.relative_to(base).as_posix()
            siblings = [p for p in creds.parent.iterdir() if p.is_file()]
            key_files = [
                p for p in siblings
                if p.name.lower().startswith("app-state-sync-key") or p.name.lower().startswith("pre-key")
            ]
            try:
                data = json.loads(creds.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or not data:
                    raise ValueError("objek kosong")
            except Exception as exc:
                # Kegagalan keras hanya untuk direktori sesi yang dikenali
                # sebagai sesi aktif (punya file kunci pendamping, berada
                # di path state runtime, atau di root project). creds.json
                # stray di folder lain (salinan bot lama/template di dalam
                # project) tidak boleh menghentikan startup bot aktif —
                # cukup diperingatkan dengan jelas.
                try:
                    parent_parts = [p.lower() for p in creds.parent.relative_to(base).parts]
                except ValueError:
                    parent_parts = []
                is_active_session_dir = (
                    bool(key_files)
                    or creds.parent == base
                    or any(part in _RUNTIME_STATE_DIRS for part in parent_parts)
                )
                if is_active_session_dir:
                    raise RuntimeError(
                        f"File kredensial session hasil restore rusak ({rel}: {type(exc).__name__}); "
                        "bot tidak dijalankan di atas kredensial korup. Hapus/perbaiki file tersebut lewat File Manager."
                    ) from exc
                self.emit(
                    f"PERINGATAN session: {rel} tidak terbaca ({type(exc).__name__}) tetapi bukan "
                    "direktori sesi aktif yang dikenali; startup dilanjutkan. File ini bukan "
                    "yang dipakai sesi aktif — periksa lewat File Manager bila ragu.",
                    "stderr",
                )
                continue
            session_candidates.append({"rel": rel, "companions": len(key_files)})
            if not key_files:
                self.emit(
                    f"PERINGATAN session: {rel} ada tetapi tanpa file kunci Baileys pendamping "
                    f"(app-state-sync-key/pre-key) — session tidak lengkap, bot kemungkinan meminta pairing ulang. "
                    "Snapshot sesi berikutnya akan melengkapi kunci dari disk sesi ini.",
                    "stderr",
                )
            else:
                self.emit(
                    f"Verifikasi session lolos: {rel} valid dengan {len(key_files)} file kunci pendamping."
                )
        # Tentukan sesi aktif script yang dijalankan: di bawah direktori
        # entry (cwd bot) diutamakan; tanpa entry dir tertentu semua
        # direktori setara. Kunci pendamping terbanyak menang.
        entry_rel = ""
        if entry_dir is not None:
            try:
                entry_rel = Path(entry_dir).relative_to(base).as_posix()
            except ValueError:
                entry_rel = ""
            if entry_rel == ".":
                entry_rel = ""

        def _session_score(candidate: dict) -> tuple[int, int]:
            rel_dir = candidate["rel"].rsplit("/", 1)[0] if "/" in candidate["rel"] else ""
            under_entry = (
                not entry_rel
                or rel_dir == entry_rel
                or rel_dir.startswith(entry_rel + "/")
            )
            return (1 if under_entry else 0, int(candidate["companions"] or 0))

        self._active_session = None
        if session_candidates:
            best = max(session_candidates, key=_session_score)
            self._active_session = {
                "path": best["rel"],
                "companions": int(best["companions"] or 0),
                "valid": True,
                "entry_dir": entry_rel,
            }
            self.emit(
                f"Sesi aktif script ini: {best['rel']} "
                f"({best['companions']} file kunci pendamping)."
            )

    def handle_start(self, runtime_cfg: str, entry_cfg: str | None) -> tuple[bool, str | None]:
        # Status heartbeat selama persiapan (deploy+dependency) adalah
        # "starting", bukan "offline" bawaan: panel tidak boleh membaca
        # fase persiapan bot sebagai bot berhenti/RDP berhenti.
        self._bot_status = "starting"
        # Percobaan baru: error aktif lama (termasuk entry point dari
        # percobaan sebelumnya) tidak boleh ikut terlaporkan heartbeat
        # selama persiapan; kegagalan baru akan menulis error barunya.
        self._bot_error = None
        self._active_session = None
        self.emit("Memulai proses Start...")
        self.emit("Memeriksa koneksi Kocheng Runner... Kocheng Runner online.")
        # Deploy selalu menjadi bagian Start: project terbaru dari
        # storage panel, lalu dependency diperiksa/diinstal seperlunya.
        # Kegagalan di sini dilempar sebagai exception agar run_command
        # mencatat penyebab aslinya (termasuk status HTTP panel).
        ok, error = self.handle_deploy()
        if not ok:
            return ok, error
        self.emit("Mendeteksi runtime...")
        runtime, cmd, base = self.build_start_command(runtime_cfg, entry_cfg)
        self.emit(f"Project {'Node.js' if runtime == 'node' else 'Python'} terdeteksi.")
        self.ensure_deps(runtime, base)
        # Database hasil restore wajib terverifikasi sebelum bot menyentuhnya.
        # Verifikasi dari ROOT project (bukan hanya app-dir): database di luar
        # folder entry (mis. database/store/*.db) sama wajibnya — bot bisa
        # membukanya lewat path relatif dari app-dir maupun absolut.
        self._verify_restored_databases(self.project_dir)
        # Session WhatsApp/auth hasil restore juga diperiksa sebelum bot
        # menyentuhnya (kredensial korup menghentikan startup). Direktori
        # entry diteruskan agar sesi aktif yang dilaporkan ke panel adalah
        # sesi milik script yang benar-benar dijalankan runner.
        self._verify_restored_sessions(self.project_dir, entry_dir=base)
        if getattr(self, "_prestart_pending", False):
            # Start script di-transform dari bentuk POSIX-env (Windows):
            # jalankan prestart yang sama seperti yang npm lakukan,
            # sebelum bot dimulai. Kegagalannya dilaporkan dengan tail
            # output asli, bukan disembunyikan.
            self._prestart_pending = False
            pm_name, _lock = detect_package_manager(base)
            node_exe = self._select_node_executable(base)
            pm_exe = self._pm_for_node(node_exe, pm_name)
            if not pm_exe and pm_name != "npm":
                pm_exe = self._pm_for_node(node_exe, "npm")
            if not pm_exe:
                raise RuntimeError("Package manager tidak ditemukan untuk menjalankan script prestart.")
            self.emit("Menjalankan script prestart project...")
            pre_code = self._run_stream(
                [pm_exe, "run", "prestart"], base, timeout=900, env=self._child_env()
            )
            if pre_code != 0:
                raise RuntimeError(
                    f"Script prestart gagal dengan exit code {pre_code}: "
                    f"{summarize_install_failure(self._output_tail)}"
                )
        # Bangun ULANG perintah start setelah dependency dipastikan siap.
        # Khusus Python: build pertama mungkin menunjuk interpreter global
        # karena .venv belum ada; ensure_deps baru saja membuatnya dan
        # memasang package ke sana. Tanpa rebuild ini bot dijalankan
        # interpreter yang salah dan gagal "No module named ..." padahal
        # instalasi ke venv sebenarnya berhasil.
        runtime, cmd, base = self.build_start_command(runtime_cfg, entry_cfg)
        self._prestart_pending = False
        self._save_runtime(force=True)
        self.emit("Menyiapkan proses bot...")
        self.emit("Bot akan segera dijalankan...")
        self.emit("Menjalankan bot...")
        self.start_bot(cmd, runtime, " ".join(cmd[:2]), cwd=base)
        # Verifikasi nyata: beri proses sesaat untuk crash awal (import
        # error, entry salah) sebelum menyatakan sukses ke panel. Tanpa
        # jeda ini result 'completed' dikirim lalu watcher menandai
        # crashed beberapa saat kemudian — UI sempat berbohong "berhasil".
        self._shutdown.wait(2)
        if not self.bot_running():
            # Proses mati cepat: pastikan reader sudah menguras pipe dan
            # output terakhir terkirim, lalu sertakan penyebab aslinya
            # pada pesan error (bukan sekadar "lihat Console").
            self._join_bot_readers(timeout=5.0)
            try:
                self._flush_events()
            except Exception:
                pass
            tail = self._bot_tail_summary()
            raise RuntimeError(
                f"Bot berhenti segera setelah dijalankan (exit code {self._bot_exit_code}"
                + (f"): {tail}" if tail else ") tanpa output dari bot (cwd dan perintah ada di baris Console sebelumnya).")
            )
        self.emit("Bot berhasil berjalan.")
        return True, None

    def handle_delete_session(self, command: dict) -> tuple[bool, str | None]:
        """Hapus session autentikasi aktif project ini (perintah panel).

        Keamanan berlapis, semuanya diverifikasi ulang dari disk:
        bot dihentikan lebih dulu dan dipastikan tidak berjalan (tidak
        ada penulis ulang), direktori target adalah folder berisi
        creds.json di dalam project_dir (bukan root, bukan symlink),
        dan bila panel mengirim sha256 creds yang diharapkan, isinya
        harus sama — sha berbeda berarti sesi BARU sudah ter-pairing
        dan penghapusan dibatalkan agar sesi baru tidak terhapus.
        Hasil (path relatif + sha + jumlah file, TANPA isi kredensial)
        dilaporkan ke panel lewat result perintah.
        """
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        expected_dir_raw = payload.get("session_dir")
        expected_path = payload.get("session_path")
        expected_sha = str(payload.get("creds_sha256") or "") or None
        expected_identity = str(payload.get("identity_sha256") or "") or None
        bot_was_running = self.bot_running()
        self._session_delete_in_progress = True
        try:
            if bot_was_running or self._bot_proc is not None:
                self.emit("Menghentikan bot sebelum menghapus session ...")
                self.stop_bot()
                if self.bot_running():
                    raise RuntimeError(
                        "Bot masih berjalan; penghapusan session dibatalkan agar sesi tidak ditulis ulang bot."
                    )
            # Peta direktori sesi aktual (relatif, huruf asli) -> companions.
            actual_dirs: dict[str, int] = {}
            for root, dirnames, filenames in os.walk(self.project_dir):
                dirnames[:] = [
                    d for d in dirnames
                    if d.lower() not in _REGENERABLE_DIRS and not _is_staging_dir_name(d)
                ]
                if any(name.lower() == "creds.json" for name in filenames):
                    rel = Path(root).relative_to(self.project_dir).as_posix()
                    if rel == ".":
                        continue
                    siblings = [p for p in Path(root).iterdir() if p.is_file()]
                    companions = sum(
                        1 for p in siblings
                        if p.name.lower().startswith(("app-state-sync-key", "pre-key"))
                    )
                    actual_dirs[rel] = companions
            root_creds = (self.project_dir / "creds.json").is_file()

            def _identity_gate(creds_file: Path) -> tuple[bool, str | None, str | None]:
                """(abort, identity_sha_disk, file_sha_disk).

                Pengaman utama adalah sidik jari nomor (me.id): cocok =
                sesi yang sama meskipun file creds berotasi (normal);
                berbeda = pairing nomor baru, batalkan. Tanpa sidik
                jari dari panel, sha file dipakai sebagai fallback
                protokol lama. Beda sha file dengan identitas cocok
                hanya dicatat — file creds sesi hidup berubah terus.
                """
                file_sha = _runner_sha256(creds_file) if creds_file.is_file() else None
                identity = _creds_identity_sha256(creds_file) if creds_file.is_file() else None
                if expected_identity and identity and identity != expected_identity:
                    self.emit("Penghapusan session dibatalkan: nomor sesi sudah berubah (pairing baru).", "stderr")
                    return True, identity, file_sha
                if not expected_identity and expected_sha and file_sha and file_sha != expected_sha:
                    self.emit("Penghapusan session dibatalkan: kredensial sesi sudah berubah (pairing baru).", "stderr")
                    return True, identity, file_sha
                if expected_sha and file_sha and file_sha != expected_sha:
                    self.emit("Kredensial sesi berotasi sejak snapshot panel; identitas nomor sama, penghapusan dilanjutkan.")
                return False, identity, file_sha

            def _already_gone(session_dir, session_path) -> tuple[bool, str | None]:
                self._last_command_result = {
                    "session_dir": session_dir,
                    "session_path": session_path,
                    "creds_sha256": expected_sha,
                    "identity_sha256": expected_identity,
                    "deleted_files": 0,
                    "already_gone": True,
                    "bot_was_running": bot_was_running,
                }
                self._active_session = None
                self.emit("Session aktif sudah tidak ada di RDP; tidak ada yang dihapus.")
                return True, None

            target_rel: str | None = None
            target_is_root = False
            if expected_dir_raw is not None:
                expected_dir = str(expected_dir_raw).replace("\\", "/").strip("/")
                if not expected_dir:
                    if not root_creds:
                        return _already_gone("", "creds.json")
                    target_is_root = True
                else:
                    by_lower = {rel.lower(): rel for rel in actual_dirs}
                    if expected_dir.lower() in by_lower:
                        target_rel = by_lower[expected_dir.lower()]
                    elif (self.project_dir.joinpath(*expected_dir.split("/"))).is_dir():
                        target_rel = expected_dir
                    else:
                        return _already_gone(expected_dir, expected_path)
            else:
                # Discovery: sesi yang terakhir diverifikasi runner
                # didahulukan, lalu kunci pendamping terbanyak.
                active_rel = None
                if isinstance(self._active_session, dict) and self._active_session.get("path"):
                    active_dir = str(self._active_session["path"]).rsplit("/", 1)[0] if "/" in str(self._active_session["path"]) else ""
                    by_lower = {rel.lower(): rel for rel in actual_dirs}
                    active_rel = by_lower.get(active_dir.lower())
                if active_rel:
                    target_rel = active_rel
                elif actual_dirs:
                    target_rel = sorted(actual_dirs.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
                elif root_creds:
                    target_is_root = True
                else:
                    return _already_gone(None, None)

            if target_is_root:
                creds_file = self.project_dir / "creds.json"
                abort, disk_identity, creds_sha = _identity_gate(creds_file)
                if abort:
                    return False, (
                        "Session berubah sejak penghapusan diminta (kredensial baru terdeteksi); "
                        "penghapusan dibatalkan demi melindungi sesi baru."
                    )
                removed = 0
                for candidate in sorted(self.project_dir.iterdir()):
                    low = candidate.name.lower()
                    if candidate.is_file() and (
                        low == "creds.json" or low.startswith(("app-state-sync-key", "pre-key"))
                    ):
                        candidate.unlink()
                        removed += 1
                if (self.project_dir / "creds.json").exists():
                    raise RuntimeError("creds.json di root project masih ada setelah penghapusan.")
                self._last_command_result = {
                    "session_dir": "",
                    "session_path": "creds.json",
                    "creds_sha256": creds_sha or expected_sha,
                    "identity_sha256": disk_identity or expected_identity,
                    "deleted_files": removed,
                    "already_gone": False,
                    "bot_was_running": bot_was_running,
                }
                self._active_session = None
                self._bot_status = "offline"
                self._bot_error = None
                self.emit(f"Session di root project dihapus ({removed} file); bot perlu pairing ulang.")
                return True, None

            target = self.project_dir.joinpath(*str(target_rel).split("/"))
            resolved_root = self.project_dir.resolve()
            resolved_target = target.resolve()
            if resolved_target == resolved_root or resolved_root not in resolved_target.parents:
                raise RuntimeError("Folder session berada di luar project; penghapusan dibatalkan.")
            if target.is_symlink():
                raise RuntimeError("Folder session adalah symlink; penghapusan dibatalkan.")
            creds_file = target / "creds.json"
            abort, disk_identity, creds_sha = _identity_gate(creds_file)
            if abort:
                return False, (
                    "Session berubah sejak penghapusan diminta (kredensial baru terdeteksi); "
                    "penghapusan dibatalkan demi melindungi sesi baru."
                )
            file_count = 0
            for _root, _dirs, filenames in os.walk(target):
                file_count += len(filenames)
            shutil.rmtree(target)
            if target.exists() or str(target_rel).lower() in _find_creds_dirs(self.project_dir):
                raise RuntimeError("Folder session masih ada setelah penghapusan di RDP.")
            self._last_command_result = {
                "session_dir": target_rel,
                "session_path": f"{target_rel}/creds.json",
                "creds_sha256": creds_sha or expected_sha,
                "identity_sha256": disk_identity or expected_identity,
                "deleted_files": file_count,
                "already_gone": False,
                "bot_was_running": bot_was_running,
            }
            if expected_path:
                self._last_command_result["session_path"] = str(expected_path).replace("\\", "/").strip("/")
            self._active_session = None
            self._bot_status = "offline"
            self._bot_error = None
            with self._delta_lock:
                if self._project_baseline is not None:
                    prefix = str(target_rel).lower() + "/"
                    for rel in [r for r in self._project_baseline if r.lower() == str(target_rel).lower() or r.lower().startswith(prefix)]:
                        self._project_baseline.pop(rel, None)
            self.emit(f"Session aktif dihapus: {target_rel} ({file_count} file); bot perlu pairing ulang.")
            return True, None
        finally:
            self._session_delete_in_progress = False

    def run_command(self, command: dict, config: dict) -> None:
        if str(command.get("type") or "") == "start":
            # Start eksplisit pengguna adalah niat baru: siklus auto-start
            # di-reset agar kegagalan start ini boleh dicoba ulang oleh
            # auto-start sesuai konfigurasi (tetapi Stop setelahnya tetap
            # menekan auto-start lewat stop_bot).
            self._auto_start_done = False
            self._auto_start_attempts = 0
            self._auto_start_next_at = 0.0
        self._preferred_node_major = coerce_node_major(config.get("node_version"))
        _py = str(config.get("python_version") or "")
        self._preferred_python_version = _py if _py in PYTHON_VERSION_CHOICES else None
        ctype = command.get("type")
        ok, error = True, None
        self._last_command_result = None
        try:
            self.emit(f"Perintah diterima: {ctype}")
            if ctype == "deploy":
                ok, error = self.handle_deploy()
                if ok:
                    runtime, entry = detect_entry(
                        self.project_dir, config.get("runtime", "auto"), config.get("entry_point")
                    )
                    if runtime and entry:
                        self.ensure_deps(
                            runtime,
                            effective_project_dir(
                                self.project_dir, config.get("runtime", "auto"), config.get("entry_point")
                            ),
                        )
            elif ctype == "start":
                ok, error = self.handle_start(config.get("runtime", "auto"), config.get("entry_point"))
            elif ctype == "restart":
                self.stop_bot()
                ok, error = self.handle_start(config.get("runtime", "auto"), config.get("entry_point"))
            elif ctype == "stop":
                self.stop_bot()
            elif ctype == "delete_session":
                ok, error = self.handle_delete_session(command)
            else:
                ok, error = False, f"Perintah tidak dikenal: {ctype}"
        except Exception as exc:  # kegagalan perintah tidak boleh mematikan agent
            ok, error = False, f"{type(exc).__name__}: {exc}"
            self.emit(f"Perintah {ctype} gagal: {error}", "stderr")
        if not ok and ctype in {"start", "restart"}:
            # Kegagalan Start (termasuk entry point tidak ditemukan) TIDAK
            # boleh meninggalkan status "starting" abadi: bot tidak hidup,
            # status yang jujur adalah error (atau offline bila pengguna
            # sendiri yang menekan Stop di tengah jalan).
            if self._bot_proc is not None and self._bot_proc.poll() is not None:
                self._bot_proc = None
            if self._stop_requested.is_set():
                self._bot_status = "offline"
                self._bot_error = None
            else:
                self._bot_status = "error"
                self._bot_error = error
        try:
            result_body: dict = {
                "command_id": command.get("id"), "ok": ok, "error": error, "status": self._status_block()
            }
            if self._last_command_result is not None:
                result_body["result"] = self._last_command_result
            self.panel.call401_as_none("POST", "/api/agent3/result", result_body)
        except Exception:
            pass
        self._flush_events()

    def _command_worker(self, commands: list[dict], config: dict) -> None:
        """Eksekusi command yang sudah di-deliver panel secara sekuensial.

        Berjalan di thread tersendiri agar loop utama berhenti mem-poll
        command baru selama deploy/install berjalan: panel tidak menandai
        command berikutnya 'delivered' selagi Runner sibuk, dan heartbeat
        (flusher thread) tetap mengalir selama transfer panjang.
        """
        for command in commands:
            if self._shutdown.is_set():
                break
            # Permintaan stop sebelumnya sudah ditangani thread utama
            # (stop_bot + ack); perintah berikutnya mulai dari keadaan bersih.
            self._stop_requested.clear()
            self.run_command(command, config)

    def _poll_stop_commands(self) -> None:
        """Ambil HANYA command stop yang tertunda selagi worker sibuk.

        Endpoint stop-check panel menandai delivered HANYA command stop,
        jadi command kerja lain tidak pernah terklaim prematur. Stop yang
        ditemukan: set event pembatalan (proses anak yang sedang berjalan
        dihentikan _run_stream), hentikan pohon proses bot, lalu ack
        hasil stop ke panel. Idempotent: tidak ada proses = tetap sukses.
        """
        try:
            result = self.panel.call401_as_none("GET", "/api/agent3/stop-check")
        except Exception:
            return
        if not result:
            return
        for command in result.get("commands") or []:
            if command.get("type") != "stop":
                continue
            self.emit(f"Perintah diterima: stop (via stop-check saat sibuk, id={command.get('id')})")
            self._stop_requested.set()
            error = None
            try:
                self.stop_bot()
            except Exception as exc:
                error = str(exc)[:400]
                self.emit(f"stop_bot gagal: {type(exc).__name__}: {exc}", "stderr")
            try:
                self.panel.call401_as_none(
                    "POST",
                    "/api/agent3/result",
                    {"command_id": command.get("id"), "ok": error is None, "error": error, "status": self._status_block()},
                )
            except Exception:
                pass

    def _command_busy(self) -> bool:
        # Auto-start berjalan di thread TERPISAH dari command thread;
        # restore dependency di dalamnya (folder staging .venv.restore-*
        # / .node_modules.old-* sedang dibuat/dipindah/dihapus) tidak boleh
        # dibaca watcher delta. Tanpa ini scanner delta memicu
        # FileNotFoundError pada file staging yang menghilang (race yang
        # terbukti di produksi).
        for thread in (self._command_thread, self._auto_start_thread):
            if thread is not None and thread.is_alive():
                return True
        return False

    # -- auto start -----------------------------------------------------------
    AUTO_START_MAX_ATTEMPTS = 5

    def _auto_start_worker(self, config: dict) -> None:
        self.emit("Auto Start aktif: menjalankan bot...")
        self._stop_requested.clear()
        ok, error = True, None
        try:
            ok, error = self.handle_start(config.get("runtime", "auto"), config.get("entry_point"))
        except Exception as exc:
            ok, error = False, f"{type(exc).__name__}: {exc}"
        if not ok and self._stop_requested.is_set():
            # Pengguna menekan Stop di tengah auto-start: bot dinyatakan
            # berhenti dan auto-start TIDAK mencoba lagi dalam sesi ini.
            self._bot_status = "offline"
            self._bot_error = None
            self._auto_start_done = True
            self._auto_start_attempts = 0
            self._auto_start_next_at = 0.0
            self.emit("Auto Start dibatalkan oleh Stop pengguna; bot tetap berhenti.")
            return
        if ok:
            self._auto_start_done = True
            self._auto_start_attempts = 0
            self._auto_start_next_at = 0.0
        else:
            self._bot_status = "error"
            self._bot_error = error
            self._auto_start_attempts += 1
            backoff = min(300.0, 30.0 * self._auto_start_attempts)
            self._auto_start_next_at = time.monotonic() + backoff
            self.emit(f"Auto Start gagal (percobaan {self._auto_start_attempts}): {error}", "stderr")

    def _maybe_auto_start(self, config: dict) -> bool:
        """Mulai bot otomatis bila config meminta dan kondisi aman.

        Berbeda dari perilaku lama: kegagalan TIDAK menandai selesai —
        dicoba ulang dengan backoff terbatas (maks AUTO_START_MAX_ATTEMPTS
        per proses runner). Berhasil/bot sudah jalan → selesai. Mematikan
        lalu menyalakan lagi Auto Start mereset siklus percobaan. Pekerjaan
        berjalan di thread sendiri agar loop utama tetap mem-poll panel.
        Mengembalikan True bila percobaan baru diluncurkan.
        """
        enabled = bool(config.get("auto_start"))
        if not enabled:
            if self._auto_start_was_enabled:
                self._auto_start_done = False
                self._auto_start_attempts = 0
                self._auto_start_next_at = 0.0
            self._auto_start_was_enabled = False
            return False
        self._auto_start_was_enabled = True
        if self._auto_start_done:
            return False
        if self.bot_running():
            self._auto_start_done = True
            return False
        if self._command_busy():
            return False
        thread = self._auto_start_thread
        if thread is not None and thread.is_alive():
            return False
        if self._auto_start_attempts >= self.AUTO_START_MAX_ATTEMPTS:
            return False
        if time.monotonic() < self._auto_start_next_at:
            return False
        self._auto_start_thread = threading.Thread(
            target=self._auto_start_worker, args=(dict(config),), name="bot-auto-start", daemon=True
        )
        self._auto_start_thread.start()
        return True

    # -- main loop ----------------------------------------------------------------
    def request_shutdown(self, *_args) -> None:
        self._shutdown.set()

    def run(self) -> int:
        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, self.request_shutdown)
                except Exception:
                    pass
        short_instance = self.instance_id[:8] if self.instance_id else "-"
        self.emit(f"Kocheng Runner starting... (instance {short_instance}, pid {os.getpid()})")
        registered = None
        for attempt in range(12):
            try:
                registered = self.panel.call(
                    "POST",
                    "/api/agent3/register",
                    {
                        "hostname": socket.gethostname(),
                        "run_id": self.run_id,
                        "agent_version": AGENT_VERSION,
                        "instance_id": self.instance_id,
                    },
                )
                break
            except PanelHttpError as exc:
                if exc.status == 401:
                    # Token ditolak (sesi berakhir/dicabut): retry tidak
                    # akan pernah berhasil — keluar cepat dengan kode
                    # khusus agar supervisor me-backoff, bukan loop
                    # registrasi percobaan demi percobaan tanpa henti.
                    self.emit(
                        "Registrasi agent ditolak panel (401): token sesi tidak valid/berakhir; agent berhenti.",
                        "stderr",
                    )
                    self._auth_fatal = True
                    return 3
                self.emit(f"Registrasi agent gagal (percobaan {attempt + 1}): {exc}", "stderr")
                if self._shutdown.wait(poll_backoff_delay(attempt + 1)):
                    return 0
            except Exception as exc:
                self.emit(f"Registrasi agent gagal (percobaan {attempt + 1}): {exc}", "stderr")
                if self._shutdown.wait(poll_backoff_delay(attempt + 1)):
                    return 0
        if registered is None:
            self.emit("Registrasi agent gagal; agent berhenti.", "stderr")
            return 1
        config = (registered or {}).get("config") or {}
        self._session_id = (registered or {}).get("session_id")
        self.emit(f"Kocheng Runner connected. (instance {short_instance}, pid {os.getpid()})")
        flusher = threading.Thread(target=self.flusher_loop, daemon=True)
        flusher.start()
        self._start_project_delta_thread()
        poll_failures = 0
        while not self._shutdown.is_set():
            if self.stop_file.is_file():
                self._exit_reason = "stop file dari setup sesi"
                self.emit("Stop file detected; shutting down.")
                self._shutdown.set()
                break
            if self._command_busy():
                # Jangan ambil command kerja baru selagi worker sibuk,
                # tetapi Stop harus tetap responsif: periksa antrean stop
                # secara ringan dan batalkan pekerjaan yang sedang berjalan
                # (proses anak dihentikan lewat _stop_requested).
                self._poll_stop_commands()
                self._shutdown.wait(2)
                continue
            try:
                result = self.panel.call401_as_none("GET", "/api/agent3/poll")
                poll_failures = 0
            except Exception as exc:
                # Error sementara (502 restart backend, timeout jaringan,
                # 429/5xx) di-retry dengan backoff eksponensial berjitter;
                # kegagalan polling tidak menghapus command/delta yang
                # masih terantre — pekerjaan dilanjutkan saat panel pulih.
                poll_failures += 1
                delay = poll_backoff_delay(poll_failures)
                self.emit(f"Poll ke panel gagal: {exc} (retry dalam {delay:.1f} dtk)", "stderr")
                result = False
                if self._shutdown.wait(delay):
                    break
                continue
            if result is None:
                self._exit_reason = "token agent ditolak panel (401)"
                self._auth_fatal = True
                self.emit("Token agent ditolak panel (401); agent berhenti.")
                self._shutdown.set()
                break
            config = result.get("config") or config
            self._preferred_node_major = coerce_node_major(config.get("node_version"))
            py_ver = str(config.get("python_version") or "")
            self._preferred_python_version = py_ver if py_ver in PYTHON_VERSION_CHOICES else None
            inputs_now = result.get("inputs") or []
            for console_input in inputs_now:
                self.write_stdin(str(console_input.get("text") or ""))
            if inputs_now:
                # Echo input harus sampai ke Console segera, tidak
                # menunggu siklus flush berikutnya.
                try:
                    self._flush_events()
                except Exception:
                    pass
            commands = result.get("commands") or []
            if commands and not self._command_busy():
                # Worker thread mengeksekusi berurutan; loop utama tidak
                # mem-poll command baru selagi sibuk (panel menandai
                # delivered hanya saat benar-benar diambil di sini).
                self._command_thread = threading.Thread(
                    target=self._command_worker, args=(list(commands), dict(config)), daemon=True
                )
                self._command_thread.start()
            elif commands:
                self.emit("Runner masih sibuk dengan perintah sebelumnya; command baru ditunda sampai worker selesai.", "stderr")
            self._maybe_auto_start(config)
            # Saat bot berjalan, poll lebih rapat agar input console
            # sampai ke stdin bot dalam ~1 detik, bukan tertunda siklus
            # panjang. Saat idle tetap 3 detik hemat resource.
            self._shutdown.wait(1 if self.bot_running() else 3)
        self.emit(f"Kocheng Runner berhenti: {self._exit_reason}.")
        self.stop_bot()
        # Beri worker perintah berjalan kesempatan menutup diri secara
        # teratur: _run_stream yang melihat _shutdown akan mematikan
        # proses anak dan _run_install_with_progress mengirim payload
        # 'interrupted' terakhir sebelum proses ini keluar. Tanpa join
        # ini, thread daemon terpotong di tengah tulis node_modules dan
        # panel tidak pernah menerima status akhir.
        thread = self._command_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=25)
        auto_thread = self._auto_start_thread
        if auto_thread is not None and auto_thread.is_alive():
            auto_thread.join(timeout=10)
        self._flush_events()
        # Kode 3 = auth fatal (token ditolak): supervisor menahan restart
        # jauh lebih lama daripada crash biasa agar tidak berputar cepat.
        return 3 if self._auth_fatal else 0


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        return str(pid) in out
    except Exception:
        return False


def main(argv: list[str]) -> int:
    config_path = Path(argv[1]) if len(argv) > 1 else Path(r"C:\ProgramData\Kochengsdex\bot-agent\config.json")
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    config.setdefault("config_dir", str(config_path.parent))
    # Satu instance per sesi: instance lain yang masih hidup menolak start ini.
    pid_file = Path(config["config_dir"]) / "koch-runner.pid"
    try:
        existing = int(pid_file.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        existing = 0
    if existing and existing != os.getpid() and _pid_alive(existing):
        print(f"Kocheng Runner lain sudah berjalan (pid {existing}); instance ini berhenti.")
        return 2
    runner = KochRunner(config)
    # PID file untuk deteksi instance ganda di sisi setup.ps1.
    pid_file = Path(config["config_dir"]) / "koch-runner.pid"
    try:
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
