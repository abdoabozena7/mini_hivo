"""Shared immutable contracts for the multi-subagent local verification swarm."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal


@dataclass(frozen=True)
class ModuleSpec:
    """High-level module slot in a project topology (no code or micro-hints)."""

    path: str
    responsibility: str
    deps: tuple[str, ...] = ()
    is_cli: bool = False


@dataclass(frozen=True)
class SwarmProjectSpec:
    """Natural user specification and module graph for local swarm synthesis."""

    project_id: str
    prompt: str
    modules: tuple[ModuleSpec, ...]
    browser_entry: str | None = None


@dataclass(frozen=True)
class ArtifactCertificate:
    """Deterministic static interface & DOM certificate extracted from a file."""

    path: str
    language: str
    exports: tuple[str, ...] = ()
    signatures: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    pure_functions: tuple[str, ...] = ()
    namespaces: tuple[str, ...] = ()
    dom_ids: tuple[str, ...] = ()
    unlabeled_inputs: tuple[str, ...] = ()
    script_refs: tuple[tuple[str, bool], ...] = ()
    style_refs: tuple[str, ...] = ()
    has_main: bool = False
    has_viewport: bool = False


@dataclass(frozen=True)
class LayerVerdict:
    """Outcome of a single autonomous verification layer."""

    layer: str
    passed: bool
    issues: tuple[str, ...] = ()
    target_file: str | None = None


@dataclass(frozen=True)
class FalsificationOutcome:
    """Result of adversarial sub-agent probing + failure arbitration."""

    ran: bool
    bug_confirmed: bool
    diagnosis: str | None = None
    probe_code: str = ""


@dataclass(frozen=True)
class UISmokeAction:
    """Declarative browser action for Layer 5 interactive smoke verification."""

    action: Literal["fill", "click", "select", "check", "reload"]
    selector: str = ""
    value: str = ""


@dataclass(frozen=True)
class SubAgentCallMetric:
    """Per-call telemetry for local sub-agent roles."""

    role: str
    target_file: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float
