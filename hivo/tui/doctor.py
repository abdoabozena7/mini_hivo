"""Readiness checks that do not execute tasks or generate model output."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from hivo.providers import EndpointConfig, ProviderError, ollama_worker, probe_endpoint_health

from .config import TuiConfig, cloud_endpoint, cloud_key_present, resolve_state_dir, state_path
from .safety import redact_secrets


@dataclass(frozen=True)
class DoctorReport:
    workspace_ok: bool
    state_dir_writable: bool
    ollama_reachable: bool
    model_present: bool
    cloud_key_present: bool | None
    messages: tuple[str, ...]
    mode_configured: bool = True

    @property
    def ok(self) -> bool:
        return (
            self.mode_configured and self.workspace_ok and self.state_dir_writable and self.ollama_reachable
            and self.model_present and self.cloud_key_present is not False
        )


def run_doctor(
    config: TuiConfig, *, probe_fn: Callable[[EndpointConfig], Mapping[str, Any]] = probe_endpoint_health,
) -> DoctorReport:
    messages = []
    state_dir_writable = workspace_ok = False
    try:
        state_dir = resolve_state_dir(config.state_dir, config.workspace_root)
        workspace_ok = config.workspace_root.is_dir()
        messages.append("Workspace: ready" if workspace_ok else "Workspace: not an existing directory.")
        probe_path = state_path(config.state_dir, f".doctor-{uuid4().hex}")
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = probe_path.open("xb")
        try:
            with handle:
                handle.write(b"ready\n")
        finally:
            probe_path.unlink()
        state_dir_writable = True
        messages.append("State directory: writable and outside the workspace")
    except (OSError, RuntimeError, ValueError) as exc:
        messages.append(f"Workspace/state check failed: {redact_secrets(exc)}")

    try:
        health = probe_fn(ollama_worker(model=config.model, base_url=config.base_url))
    except (OSError, ProviderError, ValueError) as exc:
        health = {"error": str(exc)}
    model_present = health.get("model_present") is True
    reachable = model_present or health.get("model_present") is False or health.get("status_code") == 200
    if reachable:
        messages.append("Ollama: reachable")
        if model_present:
            messages.append(f"Model: {config.model} is installed")
        else:
            messages.append(f"Model: {config.model} not found. Run `ollama pull {config.model}`.")
    else:
        detail = redact_secrets(health.get("error") or "Endpoint not reachable")
        messages.append(f"Ollama: {detail} Start Ollama and check --base-url.")

    has_key = None
    if config.cloud_provider is not None:
        endpoint = cloud_endpoint(config.cloud_provider)
        has_key = cloud_key_present(endpoint)
        messages.append(
            f"Cloud key: {endpoint.api_key_env} is set" if has_key
            else f"Cloud key: set {endpoint.api_key_env} for {config.cloud_provider}, or omit --cloud-provider."
        )
    mode_configured = True
    if config.mode == "hybrid" and not config.local_orchestrator and not config.cloud_provider:
        mode_configured = False
        messages.append("Hybrid mode requires --cloud-provider or --local-orchestrator.")
    elif config.mode == "single_file" and not config.target_file:
        mode_configured = False
        messages.append("Single-file mode requires --target-file.")
    return DoctorReport(
        workspace_ok, state_dir_writable, reachable, model_present, has_key, tuple(messages),
        mode_configured=mode_configured,
    )
