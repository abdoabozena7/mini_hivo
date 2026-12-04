"""Immutable per-invocation settings and workspace/state path boundaries."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
from typing import Literal, get_args

from hivo.hybrid.local import _validate_local_model_tag, _validate_local_url
from hivo.providers import (
    DEFAULT_OLLAMA_BASE_URL,
    EndpointConfig,
    cerebras_orchestrator,
    gemini_orchestrator,
    groq_orchestrator,
    nvidia_nim_orchestrator,
    openrouter_orchestrator,
)
from hivo.tools.base import is_secret_path

TuiMode = Literal["chat", "single_file", "hybrid", "swarm"]
MODES = get_args(TuiMode)
DEFAULT_MODEL = "qwen2.5-coder:3b"
_CLOUD_PRESETS = {
    "groq": groq_orchestrator,
    "nvidia": nvidia_nim_orchestrator,
    "gemini": gemini_orchestrator,
    "openrouter": openrouter_orchestrator,
    "cerebras": cerebras_orchestrator,
}
CLOUD_PROVIDERS = tuple(_CLOUD_PRESETS)
_WINDOWS_DEVICE = re.compile(r"^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])(?:\.|$)", re.I)
_UNSAFE_FILENAME = re.compile(r'[\x00-\x1f\x7f-\x9f<>:"|?*]')
_PRIVATE_DIRS = {".git", ".env", ".ssh", ".aws"}


def resolve_state_dir(explicit: str | Path | None, workspace_root: Path) -> Path:
    workspace = Path(workspace_root).expanduser().resolve()
    location = explicit or os.environ.get("HIVO_TUI_STATE_DIR")
    if not location:
        if os.name == "nt":
            local_data = os.environ.get("LOCALAPPDATA")
            parent = Path(local_data) if local_data else Path.home() / "AppData" / "Local"
            location = parent / "MiniHivoTUI"
        else:
            location = Path.home() / ".local" / "share" / "mini-hivo-tui"
    state_dir = Path(location).expanduser().resolve()
    if state_dir.is_relative_to(workspace) or workspace.is_relative_to(state_dir):
        raise ValueError("TUI state directory and workspace must be disjoint; choose an external --state-dir.")
    return state_dir


def state_path(state_dir: Path, *parts: str) -> Path:
    root = Path(state_dir).absolute()
    if root.resolve() != root:
        raise ValueError("TUI state directory no longer resolves to its configured path.")
    candidate = root.joinpath(*parts)
    if candidate == root or candidate.resolve() != candidate or not candidate.is_relative_to(root):
        raise ValueError("TUI state paths must stay inside the state directory without symlinks.")
    return candidate


def _safe_relative_path(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError("Target must be a non-empty workspace-relative file path.")
    pure = PurePosixPath(value.replace("\\", "/"))
    if pure.anchor or PureWindowsPath(value).anchor or not pure.parts or ".." in pure.parts:
        raise ValueError("Target must be workspace-relative and must not contain '..'.")
    if any(
        part.casefold() in _PRIVATE_DIRS or part.endswith((".", " "))
        or _WINDOWS_DEVICE.match(part) or _UNSAFE_FILENAME.search(part)
        for part in pure.parts
    ) or pure.name.casefold().endswith((".pem", ".key")) or is_secret_path(pure.as_posix()):
        raise ValueError("Target must not address Git internals, secret files, or unsafe file names.")
    return pure


def resolve_target_path(workspace_root: Path, target_file: str) -> Path:
    root = workspace_root.resolve()
    relative = _safe_relative_path(target_file)
    path = root.joinpath(*relative.parts).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError("Target resolves outside the workspace.")
    _safe_relative_path(path.relative_to(root).as_posix())
    if path.exists() and not path.is_file():
        raise ValueError("Target must be a regular file or a path for a new file.")
    return path


def cloud_endpoint(provider: str) -> EndpointConfig:
    key = provider.strip().casefold().replace("_", "-")
    if key == "nvidia-nim":
        key = "nvidia"
    if key not in _CLOUD_PRESETS:
        raise ValueError(f"Unknown cloud provider. Choose from {', '.join(CLOUD_PROVIDERS)}.")
    return _CLOUD_PRESETS[key]()


def cloud_key_present(endpoint: EndpointConfig) -> bool:
    return bool(endpoint.api_key_env and os.environ.get(endpoint.api_key_env, "").strip())


@dataclass(frozen=True)
class TuiConfig:
    workspace_root: Path
    state_dir: Path
    mode: TuiMode = "chat"
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_OLLAMA_BASE_URL
    target_file: str | None = None
    cloud_provider: str | None = None
    local_orchestrator: bool = False
    verbose: bool = False

    def __post_init__(self) -> None:
        workspace = Path(self.workspace_root).expanduser().resolve()
        state_dir = resolve_state_dir(self.state_dir, workspace)
        if self.mode not in MODES:
            raise ValueError(f"Unknown mode. Choose from {', '.join(MODES)}.")
        _validate_local_model_tag(self.model)
        if not self.model.strip("'\"") or any(ord(char) < 32 or ord(char) == 127 for char in self.model):
            raise ValueError("Model tag must not be quote-only or contain control characters.")
        base_url = _validate_local_url(self.base_url)
        if self.target_file is not None:
            relative = _safe_relative_path(self.target_file).as_posix()
            resolve_target_path(workspace, relative)
            object.__setattr__(self, "target_file", relative)
        if self.cloud_provider is not None:
            cloud_endpoint(self.cloud_provider)
        object.__setattr__(self, "workspace_root", workspace)
        object.__setattr__(self, "state_dir", state_dir)
        object.__setattr__(self, "base_url", base_url)
