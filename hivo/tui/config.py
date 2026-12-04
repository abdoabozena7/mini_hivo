"""Immutable per-invocation settings and workspace/state path boundaries."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
from typing import Literal, get_args

from hivo.app_core.endpoints import (
    CLOUD_PRESETS,
    normalize_ollama_loopback_url,
    resolve_preset_api_key,
    validate_local_model_tag,
)
from hivo.app_core.paths import ensure_disjoint_state_dir, validate_safe_relative_path
from hivo.providers import (
    DEFAULT_OLLAMA_BASE_URL,
    EndpointConfig,
    cerebras_orchestrator,
    gemini_orchestrator,
    groq_orchestrator,
    nvidia_nim_orchestrator,
    openrouter_orchestrator,
)

TuiMode = Literal["chat", "single_file", "hybrid", "swarm"]
MODES = get_args(TuiMode)
DEFAULT_MODEL = "qwen2.5-coder:3b"
CLOUD_PROVIDERS = tuple(CLOUD_PRESETS)
# Presets with tuned engine defaults; every other shared preset uses plain OpenAI-compatible defaults.
_TUNED_PRESETS = {
    "groq": groq_orchestrator,
    "nvidia": nvidia_nim_orchestrator,
    "gemini": gemini_orchestrator,
    "openrouter": openrouter_orchestrator,
    "cerebras": cerebras_orchestrator,
}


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
    try:
        state_dir, _ = ensure_disjoint_state_dir(Path(location), workspace, label="TUI state directory")
    except ValueError as exc:
        raise ValueError(f"{exc} Choose an external --state-dir.") from exc
    return state_dir


def state_path(state_dir: Path, *parts: str) -> Path:
    root = Path(state_dir).absolute()
    if root.resolve() != root:
        raise ValueError("TUI state directory no longer resolves to its configured path.")
    candidate = root.joinpath(*parts)
    if candidate == root or candidate.resolve() != candidate or not candidate.is_relative_to(root):
        raise ValueError("TUI state paths must stay inside the state directory without symlinks.")
    return candidate


def resolve_target_path(workspace_root: Path, target_file: str) -> Path:
    path = validate_safe_relative_path(workspace_root, target_file)
    if path.exists() and not path.is_file():
        raise ValueError("Target must be a regular file or a path for a new file.")
    return path


def normalize_target_file(workspace_root: Path, target_file: str) -> str:
    """Validate a target and return its POSIX workspace-relative spelling."""
    resolve_target_path(workspace_root, target_file)
    return PurePosixPath(target_file.replace("\\", "/")).as_posix()


def cloud_endpoint(provider: str) -> EndpointConfig:
    key = provider.strip().casefold().replace("_", "-")
    if key == "nvidia-nim":
        key = "nvidia"
    spec = CLOUD_PRESETS.get(key)
    if spec is None:
        raise ValueError(f"Unknown cloud provider. Choose from {', '.join(CLOUD_PROVIDERS)}.")
    # Name the variable that actually holds the key, so the client reads what the readiness check found.
    api_key_env = next((name for name in spec.env_keys if os.environ.get(name, "").strip()), spec.env_keys[-1])
    tuned = _TUNED_PRESETS.get(key)
    if tuned is not None:
        return tuned(api_key_env=api_key_env)
    return EndpointConfig("openai_compat", spec.default_base_url, spec.default_model, api_key_env=api_key_env)


def cloud_key_present(endpoint: EndpointConfig) -> bool:
    spec = next((item for item in CLOUD_PRESETS.values() if item.default_base_url == endpoint.base_url), None)
    if spec is not None:
        return resolve_preset_api_key(spec.name, base_url=endpoint.base_url) is not None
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
        model = validate_local_model_tag(self.model)
        base_url = normalize_ollama_loopback_url(self.base_url)
        if self.target_file is not None:
            object.__setattr__(self, "target_file", normalize_target_file(workspace, self.target_file))
        if self.cloud_provider is not None:
            cloud_endpoint(self.cloud_provider)
        object.__setattr__(self, "workspace_root", workspace)
        object.__setattr__(self, "state_dir", state_dir)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "base_url", base_url)
