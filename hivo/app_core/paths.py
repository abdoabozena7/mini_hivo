"""Filesystem boundaries for application state and workspace-relative paths."""

from __future__ import annotations

from pathlib import Path, PurePosixPath, PureWindowsPath
import re
from unicodedata import category

_PRIVATE_DIRS = {".git", ".ssh", ".aws"}
_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
_SECRET_NAMES = {"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".netrc", ".npmrc", ".pypirc"}
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])", re.IGNORECASE)
_UNSAFE_FILENAME = frozenset('<>:"|?*')


def ensure_disjoint_state_dir(
    state_dir: Path, workspace_root: Path, *, label: str = "State directory",
) -> tuple[Path, Path]:
    """Return the resolved state and workspace paths, rejecting any overlap."""
    try:
        state, root = state_dir.expanduser().resolve(), workspace_root.expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label} or workspace could not be resolved safely.") from exc
    if state.is_relative_to(root) or root.is_relative_to(state):
        raise ValueError(f"{label} and workspace must be disjoint.")
    return state, root


def _unsafe_component(component: str) -> bool:
    name = component.casefold()
    stem = name.partition(".")[0].rstrip(" ")
    return (
        name in _PRIVATE_DIRS or name in _SECRET_NAMES or name.endswith(_SECRET_SUFFIXES)
        or (name.startswith(".env") and name not in _ENV_TEMPLATES)
        or ("credentials" in name and name.endswith(".json"))
        or component.endswith((".", " ")) or _WINDOWS_DEVICE.fullmatch(stem) is not None
        or any(char in _UNSAFE_FILENAME or category(char) in {"Cc", "Cf", "Cs"} for char in component)
    )


def validate_safe_relative_path(workspace_root: Path, raw_path: str) -> Path:
    """Resolve a safe relative path without allowing escapes or private artifacts."""
    if not isinstance(raw_path, str) or not raw_path.strip() or raw_path != raw_path.strip():
        raise ValueError("Use a non-empty workspace-relative path.")
    relative = PurePosixPath(raw_path.replace("\\", "/"))
    if relative.anchor or PureWindowsPath(raw_path).anchor or not relative.parts or ".." in relative.parts:
        raise ValueError("Use a workspace-relative path without parent traversal.")
    if any(_unsafe_component(part) for part in relative.parts):
        raise ValueError("Workspace paths cannot address Git internals, secrets, or unsafe names.")
    try:
        root = workspace_root.expanduser().resolve()
        resolved = root.joinpath(*relative.parts).resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("Workspace path could not be resolved safely.") from exc
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError("Path resolves outside the workspace.")
    if any(_unsafe_component(part) for part in resolved.relative_to(root).parts):
        raise ValueError("Workspace paths cannot resolve to Git internals, secrets, or unsafe names.")
    return resolved
