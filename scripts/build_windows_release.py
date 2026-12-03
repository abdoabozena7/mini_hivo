#!/usr/bin/env python3
"""Build a self-contained Mini Hivo Desktop Windows x64 release bundle.

Steps: generate icons, build the Studio frontend (``npm --prefix apps/studio run build``), stage
the Python ``hivo`` service + THIRD_PARTY_NOTICES.md as Tauri resources, compile the release
executable (``cargo build --release`` with the frontend embedded), then assemble
``<output-dir>/MiniHivoDesktop`` with a per-user installer/uninstaller and a SHA-256
``release-manifest.json``. Run from anywhere; default output is ``output/windows-release``.

    python scripts/build_windows_release.py --output-dir output\\windows-release
    python scripts/build_windows_release.py --output-dir output\\windows-release --python-runtime <embedded-python-dir>
    python scripts/build_windows_release.py --tauri-installers   # additionally NSIS/MSI via cargo tauri build
    python scripts/build_windows_release.py --icons-only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import zlib
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISREG

REPO_ROOT = Path(__file__).resolve().parent.parent
STUDIO_DIR = REPO_ROOT / "apps" / "studio"
TAURI_DIR = STUDIO_DIR / "src-tauri"
ICON_ICO = TAURI_DIR / "icon.ico"
ICONS_DIR = TAURI_DIR / "icons"
RES_SERVICE = TAURI_DIR / "resources" / "service"
RES_PYTHON = TAURI_DIR / "resources" / "python"
DIST_DIR = STUDIO_DIR / "dist"
NOTICES = REPO_ROOT / "THIRD_PARTY_NOTICES.md"
EXE_NAME = "mini-hivo-desktop.exe"
BUNDLE_NAME = "MiniHivoDesktop"
MANIFEST_NAME = "release-manifest.json"
INSTALL_SCRIPT = "Install-MiniHivoDesktop.ps1"
UNINSTALL_SCRIPT = "Uninstall-MiniHivoDesktop.ps1"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_SIZES = (32, 128)


class BuildError(RuntimeError):
    pass


# ---------------------------------------------------------------- pure-Python PNG/ICO


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def encode_png(width: int, height: int, rgba: bytes) -> bytes:
    """Encode 8-bit RGBA pixels (row-major, len == w*h*4) as a PNG."""
    if len(rgba) != width * height * 4:
        raise ValueError("pixel buffer size mismatch")
    stride = width * 4
    raw = b"".join(b"\x00" + rgba[y * stride:(y + 1) * stride] for y in range(height))
    return (
        PNG_SIGNATURE
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw, 9))
        + _chunk(b"IEND", b"")
    )


def decode_png_rgba(data: bytes) -> tuple[int, int, bytes]:
    """Decode a non-interlaced 8-bit RGBA PNG."""
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG")
    pos, idat, header = len(PNG_SIGNATURE), [], None
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if header is None:
        raise ValueError("missing IHDR")
    width, height, depth, color, _comp, _filt, interlace = header
    if (depth, color, interlace) != (8, 6, 0):
        raise ValueError("only non-interlaced 8-bit RGBA PNGs are supported")
    raw = zlib.decompress(b"".join(idat))
    stride = width * 4
    if len(raw) != height * (stride + 1):
        raise ValueError("unexpected PNG payload size")
    out = bytearray()
    prev = bytearray(stride)
    for y in range(height):
        base = y * (stride + 1)
        ftype, line = raw[base], bytearray(raw[base + 1:base + 1 + stride])
        for i in range(stride):
            a = line[i - 4] if i >= 4 else 0
            b = prev[i]
            c = prev[i - 4] if i >= 4 else 0
            if ftype == 1:
                line[i] = (line[i] + a) & 255
            elif ftype == 2:
                line[i] = (line[i] + b) & 255
            elif ftype == 3:
                line[i] = (line[i] + ((a + b) >> 1)) & 255
            elif ftype == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[i] = (line[i] + pred) & 255
            elif ftype != 0:
                raise ValueError("invalid PNG filter")
        out += line
        prev = line
    return width, height, bytes(out)


def downscale(width: int, height: int, rgba: bytes, target: int) -> bytes:
    """Alpha-weighted box downscale of a square image by an integer factor."""
    if width != height or width % target:
        raise ValueError("integer square downscale only")
    factor = width // target
    out = bytearray()
    for ty in range(target):
        for tx in range(target):
            r = g = b = a = 0
            for dy in range(factor):
                row = ((ty * factor + dy) * width + tx * factor) * 4
                for dx in range(factor):
                    i = row + dx * 4
                    alpha = rgba[i + 3]
                    r += rgba[i] * alpha
                    g += rgba[i + 1] * alpha
                    b += rgba[i + 2] * alpha
                    a += alpha
            n = factor * factor
            if a:
                out += bytes((round(r / a), round(g / a), round(b / a), round(a / n)))
            else:
                out += b"\x00\x00\x00\x00"
    return bytes(out)


def read_ico_pngs(ico: bytes) -> dict[int, bytes]:
    """Return {size: png_bytes} for PNG-encoded entries of an ICO file."""
    reserved, kind, count = struct.unpack("<HHH", ico[:6])
    if (reserved, kind) != (0, 1):
        raise ValueError("not an ICO file")
    found: dict[int, bytes] = {}
    for i in range(count):
        w, h, _c, _r, _p, _b, size, offset = struct.unpack("<BBBBHHII", ico[6 + 16 * i:22 + 16 * i])
        blob = ico[offset:offset + size]
        if blob.startswith(PNG_SIGNATURE):
            found[w or 256] = blob
    return found


def build_ico(images: dict[int, bytes]) -> bytes:
    """Pack {size: png_bytes} (sizes <= 256) into an ICO."""
    sizes = sorted(images)
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries, blobs = b"", b""
    for size in sizes:
        blob = images[size]
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(blob), offset)
        blobs += blob
        offset += len(blob)
    return header + entries + blobs


def placeholder_pixels(size: int) -> bytes:
    """Rounded indigo square with a lighter inner badge; used only if no source icon decodes."""
    out = bytearray()
    radius = size * 0.22
    for y in range(size):
        for x in range(size):
            cx = min(max(x + 0.5, radius), size - radius)
            cy = min(max(y + 0.5, radius), size - radius)
            if (x + 0.5 - cx) ** 2 + (y + 0.5 - cy) ** 2 > radius**2:
                out += b"\x00\x00\x00\x00"
                continue
            inner = size * 0.3 < x < size * 0.7 and size * 0.3 < y < size * 0.7
            out += bytes((200, 210, 255, 255) if inner else (60, 70, 180, 255))
    return bytes(out)


def ensure_icons(force: bool = False) -> list[Path]:
    """Create icons/32x32.png, icons/128x128.png and icons/icon.ico (valid RGBA PNG / ICO)."""
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    targets = [ICONS_DIR / f"{s}x{s}.png" for s in PNG_SIZES] + [ICONS_DIR / "icon.ico"]
    if not force and all(t.is_file() and t.stat().st_size > 0 for t in targets):
        return targets

    pngs: dict[int, bytes] = {}
    source_ico = ICON_ICO.read_bytes() if ICON_ICO.is_file() else None
    source = read_ico_pngs(source_ico) if source_ico else {}
    for size in (*PNG_SIZES, 256):
        if size in source:
            pngs[size] = source[size]
    try:
        big = max(source)
        if big >= max(PNG_SIZES):
            w, h, rgba = decode_png_rgba(source[big])
            for size in PNG_SIZES:
                if size not in pngs and w % size == 0:
                    pngs[size] = encode_png(size, size, downscale(w, h, rgba, size))
    except (ValueError, zlib.error):
        pass
    for size in PNG_SIZES:
        pngs.setdefault(size, encode_png(size, size, placeholder_pixels(size)))

    for size in PNG_SIZES:
        (ICONS_DIR / f"{size}x{size}.png").write_bytes(pngs[size])
    ico_images = {s: p for s, p in pngs.items()}
    (ICONS_DIR / "icon.ico").write_bytes(
        source_ico if source_ico and source else build_ico(ico_images)
    )
    return targets


# ---------------------------------------------------------------- staging and build


def _ignore(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n == "__pycache__" or n.endswith((".pyc", ".pyo"))}


def _reset_dir(path: Path) -> None:
    resolved = path.resolve()
    if TAURI_DIR.resolve() not in resolved.parents:
        raise BuildError(f"refusing to clear {resolved}")
    shutil.rmtree(resolved, ignore_errors=True)
    resolved.mkdir(parents=True)


def stage_service() -> None:
    package = REPO_ROOT / "hivo"
    if not (package / "desktop" / "http_server.py").is_file():
        raise BuildError("hivo/desktop/http_server.py is missing; the Python service cannot be bundled")
    if not NOTICES.is_file():
        raise BuildError("THIRD_PARTY_NOTICES.md is missing from the repository root")
    _reset_dir(RES_SERVICE)
    shutil.copytree(package, RES_SERVICE / "hivo", ignore=_ignore)
    shutil.copy2(NOTICES, RES_SERVICE / NOTICES.name)


def stage_python(runtime: Path | None) -> None:
    if runtime is None:
        _reset_dir(RES_PYTHON)
        (RES_PYTHON / "PLACEHOLDER.txt").write_text("System Python is required.\n", encoding="utf-8")
        print("warning: no --python-runtime given; the bundle will rely on a system Python", file=sys.stderr)
        return
    runtime = runtime.resolve()
    destination = RES_PYTHON.resolve()
    if runtime.is_relative_to(destination) or destination.is_relative_to(runtime):
        raise ValueError(f"--python-runtime source {runtime} and staging destination {destination} overlap")
    if not (runtime / "python.exe").is_file():
        raise BuildError(f"{runtime} does not contain python.exe")
    _reset_dir(destination)
    shutil.copytree(runtime, destination, dirs_exist_ok=True, ignore=_ignore)
    # Embeddable runtimes ignore PYTHONPATH/cwd; expose the bundled service through the ._pth file.
    for pth in destination.glob("python*._pth"):
        lines = pth.read_text(encoding="utf-8").splitlines()
        if "..\\service" not in lines:
            pth.write_text("\n".join([*lines, "..\\service"]) + "\n", encoding="utf-8")


def run(cmd: list[str], cwd: Path) -> None:
    print("+", " ".join(cmd), flush=True)
    if subprocess.run(cmd, cwd=cwd, check=False).returncode:
        raise BuildError(f"command failed: {' '.join(cmd)}")


def build_frontend() -> None:
    npm = shutil.which("npm")
    if npm is None:
        raise BuildError("npm was not found on PATH; install Node.js to build the Studio frontend")
    if not (STUDIO_DIR / "node_modules" / "vite").is_dir():
        run([npm, "--prefix", str(STUDIO_DIR), "ci"], REPO_ROOT)
    run([npm, "--prefix", str(STUDIO_DIR), "run", "build"], REPO_ROOT)
    index = DIST_DIR / "index.html"
    if not index.is_file() or "Frontend not built" in index.read_text(encoding="utf-8", errors="replace"):
        raise BuildError("apps/studio/dist does not contain the built Studio frontend")
    if not any((DIST_DIR / "assets").glob("*.js")):
        raise BuildError("apps/studio/dist/assets has no JavaScript bundle")


def target_dir() -> Path:
    override = os.environ.get("CARGO_TARGET_DIR")
    return Path(override).resolve() if override else TAURI_DIR / "target"


def build_executable() -> Path:
    manifest = str(TAURI_DIR / "Cargo.toml")
    # Force the crate to re-embed the freshly built dist/ and resources rather than reuse a stale compile.
    run(["cargo", "clean", "--release", "--manifest-path", manifest, "-p", "mini-hivo-desktop"], REPO_ROOT)
    # tauri/custom-protocol makes the release binary serve the embedded frontend instead of devUrl.
    run(["cargo", "build", "--release", "--manifest-path", manifest, "--features", "tauri/custom-protocol"], REPO_ROOT)
    exe = target_dir() / "release" / EXE_NAME
    if not exe.is_file():
        raise BuildError(f"{exe} was not produced")
    with exe.open("rb") as handle:
        head = handle.read(4096)
    offset = struct.unpack_from("<I", head, 0x3C)[0] if len(head) > 0x40 else 0
    if head[:2] != b"MZ" or head[offset:offset + 4] != b"PE\0\0" or struct.unpack_from("<H", head, offset + 4)[0] != 0x8664:
        raise BuildError(f"{exe} is not a Windows x64 executable")
    return exe


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def git_revision() -> dict[str, object]:
    def git(*args: str) -> str | None:
        try:
            done = subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
        except OSError:
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain"))}


INSTALL_PS1 = r"""<#
.SYNOPSIS
  Installs Mini Hivo Desktop for the current user (no administrator rights required).
.DESCRIPTION
  Verifies this bundle against release-manifest.json, copies it to
  %LOCALAPPDATA%\Programs\MiniHivoDesktop and creates the Start Menu shortcut
  %APPDATA%\Microsoft\Windows\Start Menu\Programs\Mini Hivo\Mini Hivo Desktop.lnk.
  If the bundle is already in the installation directory, only the shortcut is updated.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'Programs\MiniHivoDesktop'),
    [string]$StartMenuDir = (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Mini Hivo'),
    [switch]$SkipVerify
)
$ErrorActionPreference = 'Stop'
$source = $PSScriptRoot
$exeName = 'mini-hivo-desktop.exe'

if (-not $SkipVerify) {
    $manifest = Get-Content -LiteralPath (Join-Path $source 'release-manifest.json') -Raw | ConvertFrom-Json
    foreach ($artifact in $manifest.artifacts) {
        $file = Join-Path $source ($artifact.path -replace '/', '\')
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing bundle file: $($artifact.path)" }
        $actual = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $artifact.sha256) { throw "Digest mismatch for $($artifact.path)" }
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $source $exeName))) { throw "$exeName is missing from the bundle." }

function Resolve-DirectoryPath([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force
    $target = @($item.Target)[0]
    if ($target -and $target -ne $item.FullName) {
        if (-not [IO.Path]::IsPathRooted($target)) {
            $target = Join-Path $item.Parent.FullName $target
        }
        return (Resolve-DirectoryPath $target)
    }
    # A parent directory may be a junction even when the item itself is not a link.
    if ($item.Parent) {
        return (Join-Path (Resolve-DirectoryPath $item.Parent.FullName) $item.Name)
    }
    return $item.FullName
}

$existingInstall = $null
if (Test-Path -LiteralPath $InstallDir -PathType Container) {
    $existingInstall = Resolve-DirectoryPath $InstallDir
}
if ($existingInstall -and [string]::Equals((Resolve-DirectoryPath $source), $existingInstall, [StringComparison]::OrdinalIgnoreCase)) {
    $InstallDir = $existingInstall
    Write-Host "Bundle is already in $InstallDir; leaving files in place."
} else {
    $running = Get-Process -Name 'mini-hivo-desktop' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.StartsWith($InstallDir, [StringComparison]::OrdinalIgnoreCase) }
    if ($running) { throw 'Mini Hivo Desktop is running; close it and run the installer again.' }

    if (Test-Path -LiteralPath $InstallDir) {
        if (-not (Test-Path -LiteralPath (Join-Path $InstallDir $exeName))) {
            throw "$InstallDir exists but is not a Mini Hivo Desktop installation; refusing to overwrite it."
        }
        Remove-Item -LiteralPath $InstallDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    Copy-Item -Path (Join-Path $source '*') -Destination $InstallDir -Recurse -Force
}

New-Item -ItemType Directory -Path $StartMenuDir -Force | Out-Null
$shortcutPath = Join-Path $StartMenuDir 'Mini Hivo Desktop.lnk'
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = Join-Path $InstallDir $exeName
$shortcut.WorkingDirectory = $InstallDir
$shortcut.IconLocation = (Join-Path $InstallDir $exeName) + ',0'
$shortcut.Description = 'Mini Hivo Desktop'
$shortcut.Save()
[System.Runtime.InteropServices.Marshal]::ReleaseComObject($shell) | Out-Null

Write-Host "Installed Mini Hivo Desktop to $InstallDir"
Write-Host "Start Menu shortcut: $shortcutPath"
"""

UNINSTALL_PS1 = r"""<#
.SYNOPSIS
  Removes the per-user Mini Hivo Desktop installation and its Start Menu shortcut.
.DESCRIPTION
  Per-user data (%LOCALAPPDATA%\MiniHivoDesktop: projects, logs, credential vault) is kept
  unless -RemoveUserData is given.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = $PSScriptRoot,
    [string]$StartMenuDir = (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Mini Hivo'),
    [string]$UserDataDir = (Join-Path $env:LOCALAPPDATA 'MiniHivoDesktop'),
    [switch]$RemoveUserData
)
$ErrorActionPreference = 'Stop'
$exeName = 'mini-hivo-desktop.exe'
if (-not (Test-Path -LiteralPath (Join-Path $InstallDir $exeName))) {
    throw "$InstallDir is not a Mini Hivo Desktop installation."
}
$running = Get-Process -Name 'mini-hivo-desktop' -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and $_.Path.StartsWith($InstallDir, [StringComparison]::OrdinalIgnoreCase) }
if ($running) { throw 'Mini Hivo Desktop is running; close it and run the uninstaller again.' }

Remove-Item -LiteralPath (Join-Path $StartMenuDir 'Mini Hivo Desktop.lnk') -Force -ErrorAction SilentlyContinue
if ((Test-Path -LiteralPath $StartMenuDir) -and -not (Get-ChildItem -LiteralPath $StartMenuDir -Force)) {
    Remove-Item -LiteralPath $StartMenuDir -Force
}
if ($RemoveUserData -and (Test-Path -LiteralPath $UserDataDir)) {
    Remove-Item -LiteralPath $UserDataDir -Recurse -Force
}

# This script lives inside the install directory, so delete the directory from a detached process.
$target = (Resolve-Path -LiteralPath $InstallDir).Path
Start-Process -FilePath 'cmd.exe' -WindowStyle Hidden -ArgumentList '/c', ('ping -n 3 127.0.0.1 >nul & rmdir /s /q "{0}"' -f $target)
Write-Host "Uninstalling Mini Hivo Desktop from $target"
"""


def assemble_bundle(output_dir: Path, exe: Path, runtime: Path | None) -> Path:
    resolved = output_dir.resolve()
    if resolved in (REPO_ROOT, REPO_ROOT.parent) or resolved == Path(resolved.anchor):
        raise BuildError(f"refusing to use {resolved} as the output directory")
    bundle = resolved / BUNDLE_NAME
    shutil.rmtree(bundle, ignore_errors=True)
    (bundle / "resources").mkdir(parents=True)
    shutil.copy2(exe, bundle / EXE_NAME)
    shutil.copytree(RES_SERVICE, bundle / "resources" / "service", ignore=_ignore)
    if runtime is not None:
        shutil.copytree(RES_PYTHON, bundle / "resources" / "python", ignore=_ignore)
    shutil.copy2(NOTICES, bundle / NOTICES.name)
    (bundle / INSTALL_SCRIPT).write_text(INSTALL_PS1, encoding="utf-8-sig", newline="\r\n")
    (bundle / UNINSTALL_SCRIPT).write_text(UNINSTALL_PS1, encoding="utf-8-sig", newline="\r\n")
    return bundle


def write_manifest(bundle: Path) -> Path:
    config = json.loads((TAURI_DIR / "tauri.conf.json").read_text(encoding="utf-8"))
    artifacts = [
        {"path": path.relative_to(bundle).as_posix(), "size": path.stat().st_size, "sha256": sha256_file(path)}
        for path in sorted(bundle.rglob("*"))
        if path.is_file() and path.name != MANIFEST_NAME
    ]
    manifest = {
        "schema": 1,
        "product": config["productName"],
        "version": config["version"],
        "platform": "windows-x64",
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": git_revision(),
        "entrypoint": EXE_NAME,
        "installer": INSTALL_SCRIPT,
        "uninstaller": UNINSTALL_SCRIPT,
        "artifacts": artifacts,
    }
    path = bundle / MANIFEST_NAME
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    shutil.copy2(path, bundle.parent / MANIFEST_NAME)
    return path


def _snapshot_installers(bundle: Path, kind: str) -> dict[Path, tuple[int, int, int]]:
    pattern = {"nsis": "*.exe", "msi": "*.msi"}[kind]
    snapshot = {}
    for path in (bundle / kind).glob(pattern):
        info = path.stat(follow_symlinks=False)
        if S_ISREG(info.st_mode) and info.st_size:
            snapshot[path] = (info.st_size, info.st_mtime_ns, info.st_ino)
    return snapshot


def build_tauri_installers(bundles: list[str]) -> None:
    if subprocess.run(["cargo", "tauri", "--version"], capture_output=True, check=False).returncode:
        raise BuildError("tauri-cli missing: run `cargo install tauri-cli --version ^2 --locked`")
    bundle = target_dir() / "release" / "bundle"
    # Snapshot before bundling so even an old file with a future timestamp cannot satisfy the check.
    previous = {kind: _snapshot_installers(bundle, kind) for kind in bundles}
    run(["cargo", "tauri", "build", "--bundles", *bundles], TAURI_DIR)
    artifacts = []
    missing = []
    for kind, before in previous.items():
        fresh = [path for path, state in _snapshot_installers(bundle, kind).items() if state != before.get(path)]
        if fresh:
            artifacts.extend(fresh)
        else:
            missing.append(kind.upper())
    if missing:
        raise BuildError(f"no fresh installers for {', '.join(missing)} found under {bundle}")
    for path in sorted(artifacts):
        print(f"{sha256_file(path)}  {path}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--output-dir", type=Path, default=REPO_ROOT / "output" / "windows-release",
                   help="Directory that receives MiniHivoDesktop/ and release-manifest.json")
    p.add_argument("--python-runtime", type=Path,
                   default=Path(os.environ["HIVO_PYTHON_RUNTIME_DIR"]) if os.environ.get("HIVO_PYTHON_RUNTIME_DIR") else None,
                   help="Optional embedded Python runtime (python.exe + site-packages) to ship in the bundle; "
                        "without it the app uses a system Python")
    p.add_argument("--tauri-installers", action="store_true",
                   help="Additionally build NSIS/MSI installers with cargo tauri build")
    p.add_argument("--bundles", nargs="+", default=["nsis", "msi"], choices=["nsis", "msi"])
    p.add_argument("--skip-frontend", action="store_true", help="Reuse the existing apps/studio/dist")
    p.add_argument("--icons-only", action="store_true", help="Only (re)generate icons")
    p.add_argument("--stage-only", action="store_true", help="Generate icons, build the frontend and stage resources, no compile")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        ensure_icons(force=args.icons_only)
        if args.icons_only:
            return 0
        if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}:
            raise BuildError("The Windows release can only be built on Windows x64")
        if not args.skip_frontend:
            build_frontend()
        stage_service()
        stage_python(args.python_runtime)
        if args.stage_only:
            return 0
        exe = build_executable()
        bundle = assemble_bundle(args.output_dir, exe, args.python_runtime)
        manifest = write_manifest(bundle)
        if args.tauri_installers:
            build_tauri_installers(args.bundles)
        print(f"bundle:   {bundle}")
        print(f"manifest: {manifest}")
    except (BuildError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
