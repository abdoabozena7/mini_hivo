"""Autonomous multi-subagent local synthesis engine with 5-layer verification."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
import math
from pathlib import Path, PurePosixPath, PureWindowsPath
import posixpath
import re
import time
from types import MappingProxyType
from typing import Any, Literal

from hivo.providers import (
    DEFAULT_OLLAMA_BASE_URL,
    MAX_LOCAL_WORKER_CTX,
    ModelClient,
    ProviderError,
    create_client,
    ollama_worker,
)
from hivo.tools import ToolContext
from hivo.tools.base import atomic_write_bytes, resolve_workspace_path

from . import compositional_linker as _compositional_linker
from .browser_verifier import DEFAULT_BROWSER_IMAGE, verify_browser_app
from .compositional_linker import (
    extract_artifact_certificate,
    format_certificate_summary,
    verify_compositional_links,
)
from .local import _validate_local_model_tag, _validate_local_url
from .sandbox_verifier import (
    MAX_PATH_SEGMENTS,
    SandboxExecutor,
    detect_candidate_runtime_crash,
    is_probe_self_error,
    run_sandbox_probe,
    summarize_probe_failure,
    verify_module_runtime,
)

verify_spec_certificate_alignment = getattr(
    _compositional_linker, "verify_spec_certificate_alignment", None
)
verify_declared_module_dependencies = getattr(
    _compositional_linker, "verify_declared_module_dependencies", None
)


def _run_spec_certificate_alignment(
    target_file: str,
    responsibility: str,
    source_bytes: bytes,
    cert: ArtifactCertificate,
) -> LayerVerdict | None:
    fn = verify_spec_certificate_alignment or getattr(
        _compositional_linker, "verify_spec_certificate_alignment", None
    )
    if fn is None:
        return None
    return fn(target_file, responsibility, source_bytes, cert)


def _run_declared_module_dependencies(
    module: ModuleSpec,
    files: Mapping[str, bytes],
    certs: Mapping[str, ArtifactCertificate] | None = None,
) -> LayerVerdict | None:
    fn = verify_declared_module_dependencies or getattr(
        _compositional_linker, "verify_declared_module_dependencies", None
    )
    if fn is None:
        return None
    return fn(module, files, certs)
from .subagents import (
    _is_dom_browser_script,
    arbitrate_probe_failure,
    audit_module_semantics,
    compile_leaf_checklist,
    compile_project_interface_contract,
    diagnose_verification_failure,
    draft_module_source,
    generate_falsification_probe,
    generate_function_falsifier_probe,
    generate_integration_probe,
    generate_ui_smoke_actions,
    plan_project_topology,
    repair_module_source,
)
from .swarm_types import (
    ArtifactCertificate,
    LayerVerdict,
    ModuleSpec,
    SubAgentCallMetric,
    SwarmProjectSpec,
)

__all__ = [
    "LocalSwarmResult",
    "_format_failing_probe_context",
    "_resolve_browser_repair_target",
    "_resolve_integration_culprit",
    "run_local_swarm",
]

_LAYER_KEYS: tuple[str, ...] = (
    "layer1_syntax",
    "layer2_linker",
    "layer3_sandbox",
    "layer4_falsifier",
    "layer4_5_integration",
    "layer5_browser",
)

_ROLE_KEYS: tuple[str, ...] = (
    "topology_planner",
    "interface_architect",
    "spec_checklist",
    "leaf_builder",
    "adversarial_falsifier",
    "function_falsifier",
    "integration_verifier",
    "failure_arbitrator",
    "browser_interaction_author",
    "root_cause_diagnostician",
    "diagnostic_repair",
)

_WEB_ASSET_SUFFIXES = frozenset({".html", ".css", ".js"})
_JS_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_PY_TRACEBACK_FILE_RE = re.compile(r'File\s+"(?P<path>[^"]+)",\s*line\s+\d+')
_NODE_STACK_FILE_RE = re.compile(
    r"(?:^|(?<=\s))at\s+(?:async\s+)?(?:(?:(?!\bat\s)[^\n()])+?\((?P<p1>[^()\n]+)\)|(?P<p2>[^\s()\n]+))",
    re.MULTILINE,
)
_BROWSER_AT_BRACKET_RE = re.compile(r"\[at\s+([^\]]+)\]")
_BROWSER_FRAME_ITEM_RE = re.compile(
    r"^(?P<path>[A-Za-z0-9_./-]+\.(?:js|cjs|mjs|html|htm|css))\s+line\s+\d+\b",
    re.IGNORECASE,
)
_JS_ENGINE_ERROR_RE = re.compile(
    r"\b(?:TypeError|ReferenceError|SyntaxError|RangeError|URIError)\b"
)
_PROBE_PY_LINE_RE = re.compile(
    r'File\s+"(?:<stdin>|<probe>|<string>)",\s*line\s+(\d+)\b'
)
_PROBE_JS_LINE_RE = re.compile(
    r"(?:<stdin>|<probe>|<string>|\[stdin\]|\[eval\]):(\d+)\b"
)
_BROWSER_INLINE_LOC_RE = re.compile(
    r"(?:https?://[^\s/:]+(?::\d+)?/|(?<![A-Za-z0-9_./-]))"
    r"(?P<path>[A-Za-z0-9_./-]+\.(?:js|cjs|mjs|html|htm|css))"
    r"(?::\d+(?::\d+)?|\s+line\s+\d+)\b",
    re.IGNORECASE,
)
_BROWSER_LOAD_ERR_PREFIXES = (
    "missing_asset:",
    "blocked_external_url:",
    "blocked_invalid_url:",
    "invalid_local_path:",
    "document_load_failed:",
    "asset_load_failed:",
    "Failed to load resource:",
)


@dataclass(frozen=True)
class LocalSwarmResult:
    """Immutable outcome and telemetry of an autonomous local swarm synthesis run."""

    status: Literal["verified", "failed"]
    stop_reason: str
    failed_module: str | None
    artifact_sha256: Mapping[str, str]
    role_calls: Mapping[str, int]
    layer_catches: Mapping[str, int]
    metrics: tuple[SubAgentCallMetric, ...]
    total_prompt_tokens: int
    total_completion_tokens: int
    elapsed_ms: float
    error: str | None = None


class _InstallConflictError(Exception):
    def __init__(self, module_path: str, message: str) -> None:
        super().__init__(message)
        self.module_path = module_path


@dataclass(frozen=True)
class _CandidateEval:
    cand_str: str | None
    cand_bytes: bytes
    cand_cert: ArtifactCertificate | None
    issues: tuple[str, ...]
    passed_l1_l2_l3: bool
    is_crash: bool
    passed_prev_probes_count: int


class _SwarmAbortError(Exception):
    def __init__(self, result: LocalSwarmResult) -> None:
        super().__init__(result.error or result.stop_reason)
        self.result = result


def _candidate_rank(ev: _CandidateEval) -> tuple[int, int, int, int, int]:
    return (
        int(ev.passed_l1_l2_l3 and not ev.is_crash),
        ev.passed_prev_probes_count,
        -len(ev.issues),
        int(ev.passed_l1_l2_l3),
        int(ev.cand_str is not None),
    )


def _format_failing_probe_context(probe_code: str, failure_output: str) -> str:
    """Extract the failing probe line window (or initial probe lines) for DiagnosticRepairAgent."""
    if not isinstance(probe_code, str) or not probe_code.strip():
        return ""
    probe_lines = probe_code.splitlines()
    if not probe_lines:
        return ""

    out_text = failure_output if isinstance(failure_output, str) else ""
    total_lines = len(probe_lines)

    py_hits = [
        int(m.group(1))
        for m in _PROBE_PY_LINE_RE.finditer(out_text)
        if 1 <= int(m.group(1)) <= total_lines
    ]
    js_hits = [
        int(m.group(1))
        for m in _PROBE_JS_LINE_RE.finditer(out_text)
        if 1 <= int(m.group(1)) <= total_lines
    ]
    target_ln: int | None = (
        py_hits[-1] if py_hits else (js_hits[0] if js_hits else None)
    )

    prefix = "Failing test snippet: "
    if target_ln is not None:
        for back, fwd in ((4, 1), (2, 1), (1, 0), (0, 0)):
            lo = max(1, target_ln - back)
            hi = min(total_lines, target_ln + fwd)
            rendered_lines = [
                f"{'> ' if idx == target_ln else ''}{idx}| {probe_lines[idx - 1].strip()}"
                for idx in range(lo, hi + 1)
                if probe_lines[idx - 1].strip() or idx == target_ln
            ]
            candidate = prefix + "\n".join(rendered_lines)
            if len(" ".join(candidate.split())) <= 380 or (back == 0 and fwd == 0):
                if len(candidate) > 380:
                    return candidate[:377].rstrip() + "..."
                return candidate

    head_lines = [
        f"{idx}| {raw.strip()}"
        for idx, raw in enumerate(probe_lines[:18], start=1)
        if raw.strip()
    ]
    if not head_lines:
        return ""
    fallback = prefix + "\n".join(head_lines)
    if len(fallback) <= 700:
        return fallback
    return fallback[:697].rstrip() + "..."


def _is_StrictInt(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_safe_relative_syntax(raw_path: object) -> str | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return "Module path must be a non-empty relative string."
    stripped = raw_path.strip()
    if "\x00" in stripped or ":" in stripped:
        return f"Unsafe characters in module path: {raw_path!r}"
    if (
        stripped.startswith(("/", "\\"))
        or Path(stripped).anchor
        or PureWindowsPath(stripped).anchor
    ):
        return f"Module path must be workspace-relative: {raw_path!r}"
    posix_str = stripped.replace("\\", "/")
    while posix_str.startswith("./"):
        posix_str = posix_str[2:]
    if not posix_str or posix_str.endswith("/"):
        return f"Invalid relative module path: {raw_path!r}"
    parts = posix_str.split("/")
    if not (1 <= len(parts) <= MAX_PATH_SEGMENTS):
        return f"Module path exceeds max depth ({MAX_PATH_SEGMENTS}): {raw_path!r}"
    for part in parts:
        if not part or part in {".", ".."}:
            return f"Traversal or empty path segment rejected in {raw_path!r}"
    return None


def _check_workspace_absence(root: Path, resolved_target: Path, rel_posix: str) -> str | None:
    """Return an error reason if `resolved_target` or an ancestor collides in `root`."""
    cur = root
    for part in PurePosixPath(rel_posix).parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            return f"Parent path '{cur.relative_to(root).as_posix()}' is a symlink."
        if cur.exists() and not cur.is_dir():
            return f"Parent path '{cur.relative_to(root).as_posix()}' exists and is not a directory."
    if resolved_target.exists() or resolved_target.is_symlink():
        return f"Target file '{rel_posix}' already exists in workspace."
    return None


def _resolve_html_local_ref(entry_html: str, raw_ref: str) -> str | None:
    cleaned = raw_ref.split("#", 1)[0].split("?", 1)[0].strip()
    if not cleaned or cleaned.startswith(("http://", "https://", "//", "data:", "javascript:")):
        return None
    if cleaned.startswith("/"):
        normalized = posixpath.normpath(cleaned.lstrip("/"))
    else:
        entry_dir = posixpath.dirname(entry_html)
        joined = f"{entry_dir}/{cleaned}" if entry_dir else cleaned
        normalized = posixpath.normpath(joined)
    if normalized in {"", "."} or normalized.startswith("../"):
        return None
    return normalized


def _check_html_local_asset_refs(
    staged_files: Mapping[str, bytes],
    html_path: str,
    cert: ArtifactCertificate,
) -> tuple[str, ...]:
    issues: list[str] = []
    avail = ", ".join(sorted(staged_files))
    for src, has_defer in cert.script_refs:
        resolved = _resolve_html_local_ref(html_path, src)
        if resolved is not None and resolved not in staged_files:
            issues.append(
                f"HTML '{html_path}' references missing script '{src}' "
                f"(resolved '{resolved}'); available files: {avail}."
            )
        if not has_defer:
            issues.append(
                f"HTML '{html_path}' loads external script '{src}' without 'defer' "
                f"(use '<script defer src=\"{src}\"></script>')."
            )
    for href in cert.style_refs:
        resolved = _resolve_html_local_ref(html_path, href)
        if resolved is not None and resolved not in staged_files:
            issues.append(
                f"HTML '{html_path}' references missing stylesheet '{href}' "
                f"(resolved '{resolved}'); available files: {avail}."
            )
    return tuple(dict.fromkeys(issues))


def _collect_transitive_upstream(
    module_path: str,
    ordered_modules: Sequence[ModuleSpec],
    modules_by_path: Mapping[str, ModuleSpec],
    certs: Mapping[str, ArtifactCertificate],
    browser_entry: str | None,
) -> tuple[str, ...]:
    ancestors: set[str] = set()
    stack = list(modules_by_path[module_path].deps)
    while stack:
        dep = stack.pop()
        if dep not in ancestors and dep in modules_by_path:
            ancestors.add(dep)
            stack.extend(modules_by_path[dep].deps)

    ordered = [m.path for m in ordered_modules if m.path in ancestors and m.path in certs]
    if (
        browser_entry is not None
        and browser_entry != module_path
        and browser_entry in certs
        and browser_entry not in ancestors
    ):
        ordered.insert(0, browser_entry)
    return tuple(ordered)


def _match_module_from_frame_path(
    raw_path: str,
    candidates: Sequence[str],
) -> str | None:
    norm = raw_path.strip().replace("\\", "/")
    if norm.startswith("file:///"):
        norm = norm[len("file:///") :]
    elif norm.startswith("file://"):
        norm = norm[len("file://") :]
    if norm.startswith(("http://", "https://")):
        _, _, after_scheme = norm.partition("://")
        _, _, norm = after_scheme.partition("/")
    if norm.startswith("<sandbox>/"):
        norm = norm[len("<sandbox>/") :]
    norm = norm.split("?", 1)[0].split("#", 1)[0].strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    for cand in sorted(candidates, key=len, reverse=True):
        if norm == cand or norm.endswith("/" + cand):
            return cand
    return None


def _resolve_integration_culprit(
    failure_summary: str,
    raw_failure_output: str,
    spec: SwarmProjectSpec,
    lang: Literal["python", "javascript"],
    certs: Mapping[str, ArtifactCertificate],
    crash_culprit: str | None,
    already_blamed: set[str] | None = None,
) -> str:
    blamed = already_blamed or set()
    all_paths = {m.path for m in spec.modules}

    code_modules = [
        m.path
        for m in spec.modules
        if PurePosixPath(m.path).suffix.casefold() not in {".html", ".htm", ".css"}
    ]
    if not code_modules:
        if crash_culprit is not None and crash_culprit in all_paths:
            return crash_culprit
        return spec.modules[-1].path

    pure_js_modules = (
        [
            m.path
            for m in spec.modules
            if PurePosixPath(m.path).suffix.casefold() in {".js", ".cjs", ".mjs"}
            and not any(
                PurePosixPath(dep).suffix.casefold() in {".html", ".htm", ".css"}
                for dep in m.deps
            )
        ]
        if spec.browser_entry is not None and lang == "javascript"
        else []
    )
    scoped_code_modules = pure_js_modules or code_modules

    if (
        crash_culprit is not None
        and crash_culprit in all_paths
        and crash_culprit not in blamed
    ):
        return crash_culprit

    combined = raw_failure_output if raw_failure_output else failure_summary
    if lang == "python":
        is_validation_error = bool(re.search(r"\bValueError\s*:", combined))
        raw_hits: list[str] = []
        for pm in _PY_TRACEBACK_FILE_RE.finditer(combined):
            matched = _match_module_from_frame_path(pm.group("path"), code_modules)
            if matched is not None:
                raw_hits.append(matched)
        unique_py_hits = list(dict.fromkeys(raw_hits))
        if unique_py_hits:
            ordered_hits = (
                unique_py_hits
                if (is_validation_error and len(unique_py_hits) >= 2)
                else list(dict.fromkeys(reversed(raw_hits)))
            )
            unblamed_hits = [m for m in ordered_hits if m not in blamed]
            return unblamed_hits[0] if unblamed_hits else ordered_hits[0]
    else:
        is_validation_error = bool(re.search(r"\bError\s*:", combined)) and not bool(
            _JS_ENGINE_ERROR_RE.search(combined)
        )
        raw_hits = []
        for nm in _NODE_STACK_FILE_RE.finditer(combined):
            loc = (nm.group("p1") or nm.group("p2") or "").strip()
            loc_path = re.sub(r":\d+(?::\d+)?$", "", loc)
            matched = _match_module_from_frame_path(loc_path, code_modules)
            if matched is not None:
                raw_hits.append(matched)
        unique_js_hits = list(dict.fromkeys(raw_hits))
        if unique_js_hits:
            ordered_hits = (
                list(dict.fromkeys(reversed(raw_hits)))
                if (is_validation_error and len(unique_js_hits) >= 2)
                else unique_js_hits
            )
            unblamed_hits = [m for m in ordered_hits if m not in blamed]
            return unblamed_hits[0] if unblamed_hits else ordered_hits[0]

    if crash_culprit is not None and crash_culprit in all_paths:
        return crash_culprit

    best_pos = -1
    best_mod: str | None = None
    for cand in sorted(code_modules, key=len, reverse=True):
        pat = re.compile(rf"(?<![A-Za-z0-9_./-]){re.escape(cand)}(?![A-Za-z0-9_.-])")
        for m in pat.finditer(failure_summary):
            if m.start() >= best_pos:
                best_pos = m.start()
                best_mod = cand
    if best_mod is not None:
        return best_mod

    # Check qualified `<module_stem>.` or `<Namespace>.` mentions in failure_summary first.
    for cand in reversed(code_modules):
        cert = certs.get(cand)
        qualifiers: list[str] = list(cert.namespaces) if cert is not None else []
        stem = PurePosixPath(cand).stem
        if stem:
            qualifiers.append(stem)
        for qual in qualifiers:
            if qual and re.search(rf"\b{re.escape(qual)}\.", failure_summary):
                return cand

    # Next check functions/classes actually defined in each module (cert.signatures excludes ImportFrom re-exports).
    for cand in reversed(code_modules):
        cert = certs.get(cand)
        if cert is None:
            continue
        defined_symbols: list[str] = []
        for sig_name in cert.signatures:
            defined_symbols.append(sig_name)
            if "." in sig_name:
                defined_symbols.append(sig_name.split(".", 1)[1])
        for sym in defined_symbols:
            if sym and re.search(rf"(?<![A-Za-z0-9_]){re.escape(sym)}(?![A-Za-z0-9_])", failure_summary):
                return cand

    unblamed_scoped = [m for m in reversed(scoped_code_modules) if m not in blamed]
    return unblamed_scoped[0] if unblamed_scoped else scoped_code_modules[-1]


def _build_expected_browser_globals(
    staged_files: Mapping[str, bytes],
    certs: Mapping[str, ArtifactCertificate],
) -> dict[str, list[str]]:
    expected_globals: dict[str, list[str]] = {}
    for path in staged_files:
        if PurePosixPath(path).suffix.casefold() != ".js":
            continue
        cert = certs.get(path)
        if cert is None:
            continue
        for exp in cert.exports:
            if "." not in exp:
                continue
            ns, _, member = exp.partition(".")
            if (
                ns
                and member
                and "." not in member
                and _JS_IDENT_RE.fullmatch(ns)
                and _JS_IDENT_RE.fullmatch(member)
            ):
                bucket = expected_globals.setdefault(ns, [])
                if member not in bucket:
                    bucket.append(member)
    return expected_globals


def _resolve_browser_repair_target(
    b_verdict: LayerVerdict,
    spec: SwarmProjectSpec,
    modules_by_path: Mapping[str, ModuleSpec],
) -> str:
    assert spec.browser_entry is not None
    all_mod_paths = [m.path for m in spec.modules]

    for issue in b_verdict.issues:
        for bm in _BROWSER_AT_BRACKET_RE.finditer(issue):
            frames: list[str] = []
            for raw_frame in bm.group(1).split("<-"):
                fm = _BROWSER_FRAME_ITEM_RE.match(raw_frame.strip())
                if fm is not None:
                    matched = _match_module_from_frame_path(fm.group("path"), all_mod_paths)
                    if matched is not None and matched in modules_by_path:
                        frames.append(matched)
            if frames:
                if len(frames) >= 2 and not _JS_ENGINE_ERROR_RE.search(issue):
                    for cand in reversed(frames):
                        if any(
                            dep.casefold().endswith((".html", ".htm"))
                            for dep in modules_by_path[cand].deps
                        ):
                            return cand
                    for cand in reversed(frames):
                        if cand.casefold().endswith((".js", ".cjs", ".mjs")):
                            return cand
                return frames[0]

    for issue in b_verdict.issues:
        for lm in _BROWSER_INLINE_LOC_RE.finditer(issue):
            matched = _match_module_from_frame_path(lm.group("path"), all_mod_paths)
            if matched is not None and matched in modules_by_path:
                return matched

    if any(
        issue.startswith(("Missing global namespace ", "Missing export "))
        for issue in b_verdict.issues
    ):
        if b_verdict.target_file in modules_by_path:
            return b_verdict.target_file

    if any(issue.startswith(_BROWSER_LOAD_ERR_PREFIXES) for issue in b_verdict.issues):
        if spec.browser_entry in modules_by_path:
            return spec.browser_entry

    ordered_mention_candidates = [
        *[m.path for m in spec.modules if m.path.casefold().endswith(".css")],
        *[m.path for m in spec.modules if m.path.casefold().endswith((".html", ".htm"))],
        *[m.path for m in spec.modules if m.path.casefold().endswith(".js")],
    ]
    for issue in b_verdict.issues:
        is_dom_destruction = issue.startswith("Runtime DOM destruction:")
        for cand in sorted(ordered_mention_candidates, key=len, reverse=True):
            if is_dom_destruction and cand.casefold().endswith((".html", ".htm")):
                continue
            if re.search(
                rf"(?<![A-Za-z0-9_./-]){re.escape(cand)}(?![A-Za-z0-9_.-])",
                issue,
            ):
                return cand

    if b_verdict.target_file in modules_by_path:
        return b_verdict.target_file
    return next(
        (m.path for m in reversed(spec.modules) if m.path.casefold().endswith(".js")),
        spec.browser_entry,
    )


class _SwarmTelemetry:
    _STAGES = {
        "planner": ("specialist", "Layer 1 \u00b7 Decomposer", "Planning the project topology"),
        "worker": ("worker", "Layer 2 \u00b7 Worker", "Drafting and checking the module"),
        "falsifier": ("specialist", "Layer 3 \u00b7 Falsifier", "Probing candidate edge cases"),
        "integration": ("gate", "Layer 4.5 \u00b7 Integration", "Checking cross-module behavior"),
        "verifier": ("gate", "Layer 5 \u00b7 Verifier", "Checking the project in the sandbox"),
    }
    _CATCHES = {
        "layer1_syntax": ("worker", "The candidate did not pass syntax checks."),
        "layer2_linker": ("worker", "The candidate did not pass composition checks."),
        "layer3_sandbox": ("verifier", "The candidate did not pass sandbox checks."),
        "layer4_falsifier": ("falsifier", "Adversarial review found a candidate defect."),
        "layer4_5_integration": ("integration", "The integration probe found a candidate defect."),
        "layer5_browser": ("verifier", "The candidate did not pass browser verification."),
    }

    def __init__(self, callback: Callable[[str, dict[str, Any]], None] | None) -> None:
        self.callback = callback
        self.active: dict[str, dict[str, Any]] = {}

    def _emit(self, event: str, node: dict[str, Any], **update: Any) -> None:
        if self.callback is None:
            return
        payload = {**node, **update}
        if "target_files" in payload:
            payload["target_files"] = list(payload["target_files"])
        try:
            self.callback(event, payload)
        except Exception:
            pass

    def start(self, stage: str, *, module: str | None = None) -> None:
        if self.callback is None or stage in self.active:
            return
        role, label, action = self._STAGES[stage]
        node: dict[str, Any] = {
            "node_id": f"swarm:{stage}", "parent_id": "orchestrator", "role": role, "label": label,
            "depth": 1, "current_action": action, "status": "active",
        }
        if module is not None:
            node.update(node_id=f"swarm:worker:{module}", parent_id="swarm:planner", depth=2,
                        label=f"{label} ({module})", target_files=(module,))
        self.active[stage] = node
        self._emit("stage_started", node)

    def complete(self, stage: str, *, status: str = "completed", summary: str | None = None) -> None:
        node = self.active.pop(stage, None)
        if node is not None:
            self._emit("stage_completed", node, status=status, current_action="", summary=summary or "Stage finished.")

    def catch(self, layer: str, count: int) -> None:
        if self.callback is None:
            return
        stage, summary = self._CATCHES[layer]
        node = self.active.get(stage) or self.active.get("integration") or self.active.get("verifier")
        if node is not None:
            self._emit("layer_catch", node, layer=layer, count=count, summary=summary)

    def finish(self, result: LocalSwarmResult | None) -> None:
        completed = result is not None and result.status == "verified"
        summary = None if completed else (
            result.stop_reason.replace("_", " ").capitalize() + "." if result else "Stage interrupted."
        )
        for stage in reversed(tuple(self.active)):
            self.complete(stage, status="completed" if completed else "failed", summary=summary)


def run_local_swarm(
    workspace_root: str | Path,
    project: SwarmProjectSpec | str,
    *,
    model: str,
    peer_model: str | None = None,
    target_files: Sequence[str] | None = None,
    base_url: str = DEFAULT_OLLAMA_BASE_URL,
    num_ctx: int = 8192,
    max_tokens: int = 2048,
    max_repairs_per_module: int = 4,
    max_browser_repair_rounds: int = 3,
    max_integration_repair_rounds: int = 2,
    candidate_samples: int = 1,
    max_elapsed_sec: float = 240.0,
    enable_falsifier: bool = True,
    enable_function_falsifiers: bool = False,
    enable_root_cause_diagnostician: bool = False,
    enable_semantic_auditor: bool = False,
    enable_interface_architect: bool = False,
    enable_integration_layer: bool = False,
    enable_browser_layer: bool = True,
    browser_image: str = DEFAULT_BROWSER_IMAGE,
    sandbox_executor: SandboxExecutor | None = None,
    browser_runner: Callable[[Sequence[str], bytes, float], tuple[int, bytes, bytes]] | None = None,
    client: ModelClient | None = None,
    peer_client: ModelClient | None = None,
    event_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> LocalSwarmResult:
    """Synthesize and verify a multi-file project locally across 5 verification layers.

    An optional observer receives stage lifecycle and layer catch events as they occur.
    """
    start = time.monotonic()

    # Enforce strict local-only model tag and loopback URL before touching any client or workspace.
    _validate_local_model_tag(model)
    if peer_model is not None:
        _validate_local_model_tag(peer_model)
    endpoint = _validate_local_url(base_url)

    role_calls: dict[str, int] = {role: 0 for role in _ROLE_KEYS}
    layer_catches: dict[str, int] = {layer: 0 for layer in _LAYER_KEYS}
    metrics_list: list[SubAgentCallMetric] = []

    def record_metric(metric: SubAgentCallMetric) -> None:
        metrics_list.append(metric)
        role_calls[metric.role] = role_calls.get(metric.role, 0) + 1

    def build_result(
        status: Literal["verified", "failed"],
        stop_reason: str,
        *,
        failed_module: str | None = None,
        artifact_sha256: Mapping[str, str] | None = None,
        error: str | None = None,
    ) -> LocalSwarmResult:
        prompt_sum = sum(m.prompt_tokens for m in metrics_list)
        comp_sum = sum(m.completion_tokens for m in metrics_list)
        return LocalSwarmResult(
            status=status,
            stop_reason=stop_reason,
            failed_module=failed_module,
            artifact_sha256=MappingProxyType(dict(artifact_sha256 or {})),
            role_calls=MappingProxyType(dict(role_calls)),
            layer_catches=MappingProxyType(dict(layer_catches)),
            metrics=tuple(metrics_list),
            total_prompt_tokens=prompt_sum,
            total_completion_tokens=comp_sum,
            elapsed_ms=max(0.0, (time.monotonic() - start) * 1000.0),
            error=error,
        )

    if (
        not _is_StrictInt(num_ctx)
        or not (512 <= num_ctx <= MAX_LOCAL_WORKER_CTX)
        or not _is_StrictInt(max_tokens)
        or not (1 <= max_tokens < num_ctx)
    ):
        return build_result(
            "failed",
            "invalid_configuration",
            error="Use a supported context size (512..8192) and max_tokens strictly below num_ctx.",
        )

    if (
        not _is_StrictInt(max_repairs_per_module)
        or max_repairs_per_module < 0
        or not _is_StrictInt(max_browser_repair_rounds)
        or max_browser_repair_rounds < 0
        or not _is_StrictInt(max_integration_repair_rounds)
        or max_integration_repair_rounds < 0
        or not _is_StrictInt(candidate_samples)
        or not (1 <= candidate_samples <= 4)
    ):
        return build_result(
            "failed",
            "invalid_configuration",
            error="Repair budgets must be non-negative integers and candidate_samples must be 1..4.",
        )

    if (
        isinstance(max_elapsed_sec, bool)
        or not isinstance(max_elapsed_sec, (int, float))
        or not math.isfinite(max_elapsed_sec)
        or max_elapsed_sec <= 0
        or not math.isfinite(start + float(max_elapsed_sec))
    ):
        return build_result(
            "failed",
            "invalid_configuration",
            error="max_elapsed_sec must be positive and finite.",
        )

    if (
        not isinstance(enable_falsifier, bool)
        or not isinstance(enable_function_falsifiers, bool)
        or not isinstance(enable_root_cause_diagnostician, bool)
        or not isinstance(enable_semantic_auditor, bool)
        or not isinstance(enable_interface_architect, bool)
        or not isinstance(enable_integration_layer, bool)
        or not isinstance(enable_browser_layer, bool)
    ):
        return build_result(
            "failed",
            "invalid_configuration",
            error="Layer toggle flags must be booleans.",
        )

    if not isinstance(workspace_root, (str, Path)):
        return build_result(
            "failed",
            "invalid_configuration",
            error="workspace_root must be an existing directory path.",
        )
    try:
        root = Path(workspace_root).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        return build_result(
            "failed",
            "invalid_configuration",
            error=f"Workspace must be an existing directory: {exc}",
        )
    if not root.is_dir():
        return build_result(
            "failed",
            "invalid_configuration",
            error="Workspace must be an existing directory.",
        )

    if isinstance(project, str):
        if not project.strip():
            return build_result(
                "failed",
                "invalid_configuration",
                error="Project prompt must be a non-empty string.",
            )
    elif isinstance(project, SwarmProjectSpec):
        if (
            not isinstance(project.project_id, str)
            or not project.project_id.strip()
            or not isinstance(project.prompt, str)
            or not project.prompt.strip()
        ):
            return build_result(
                "failed",
                "invalid_configuration",
                error="SwarmProjectSpec must have non-empty project_id and prompt.",
            )
    else:
        return build_result(
            "failed",
            "invalid_configuration",
            error="project must be a SwarmProjectSpec or non-empty specification string.",
        )

    tool_ctx = ToolContext(workspace_root=root, allowed_commands=())

    canonical_target_files: tuple[str, ...] | None = None
    if target_files is not None:
        if isinstance(target_files, (str, bytes)) or not isinstance(target_files, Sequence) or not target_files:
            return build_result(
                "failed",
                "invalid_configuration",
                error="target_files must be a non-empty sequence of relative file paths.",
            )
        norm_targets: list[str] = []
        seen_target_lower: set[str] = set()
        for raw_tf in target_files:
            syn_err = _check_safe_relative_syntax(raw_tf)
            if syn_err is not None:
                return build_result("failed", "invalid_configuration", error=syn_err)
            resolved_tf, rel_tf, path_err = resolve_workspace_path(
                raw_tf, tool_ctx, for_mutation=True
            )
            if resolved_tf is None or rel_tf is None or path_err is not None:
                return build_result(
                    "failed",
                    "invalid_configuration",
                    error=str(path_err["error"]) if path_err else f"Invalid target path: {raw_tf!r}",
                )
            if rel_tf.casefold() in seen_target_lower:
                return build_result(
                    "failed",
                    "invalid_configuration",
                    error=f"Duplicate path in target_files: {rel_tf!r}",
                )
            conflict_err = _check_workspace_absence(root, resolved_tf, rel_tf)
            if conflict_err is not None:
                return build_result(
                    "failed",
                    "output_conflict",
                    failed_module=rel_tf,
                    error=conflict_err,
                )
            seen_target_lower.add(rel_tf.casefold())
            norm_targets.append(rel_tf)
        canonical_target_files = tuple(norm_targets)

    deadline = start + float(max_elapsed_sec)
    if time.monotonic() >= deadline:
        return build_result("failed", "deadline_exceeded", error="Swarm deadline expired before start.")

    owns_primary_client = client is None
    if client is None:
        endpoint_config = ollama_worker(
            model=model,
            base_url=endpoint,
            num_ctx=num_ctx,
            max_tokens=max_tokens,
            think=False,
        )
        active_client: ModelClient = create_client(endpoint_config)
    else:
        active_client = client

    owns_peer_client = False
    active_peer_client: ModelClient | None = None
    if peer_client is not None:
        active_peer_client = peer_client
    elif peer_model is not None:
        peer_endpoint_config = ollama_worker(
            model=peer_model,
            base_url=endpoint,
            num_ctx=num_ctx,
            max_tokens=max_tokens,
            think=False,
        )
        active_peer_client = create_client(peer_endpoint_config)
        owns_peer_client = True

    telemetry = _SwarmTelemetry(event_callback)
    result = None
    try:
        result = _execute_local_swarm(
            root=root,
            tool_ctx=tool_ctx,
            project=project,
            canonical_target_files=canonical_target_files,
            deadline=deadline,
            max_repairs_per_module=max_repairs_per_module,
            max_browser_repair_rounds=max_browser_repair_rounds,
            max_integration_repair_rounds=max_integration_repair_rounds,
            candidate_samples=candidate_samples,
            enable_falsifier=enable_falsifier,
            enable_function_falsifiers=enable_function_falsifiers,
            enable_root_cause_diagnostician=enable_root_cause_diagnostician,
            enable_semantic_auditor=enable_semantic_auditor,
            enable_interface_architect=enable_interface_architect,
            enable_integration_layer=enable_integration_layer,
            enable_browser_layer=enable_browser_layer,
            browser_image=browser_image,
            sandbox_executor=sandbox_executor,
            browser_runner=browser_runner,
            active_client=active_client,
            active_peer_client=active_peer_client,
            layer_catches=layer_catches,
            record_metric=record_metric,
            build_result=build_result,
            telemetry=telemetry,
        )
        return result
    finally:
        telemetry.finish(result)
        if owns_peer_client and active_peer_client is not None:
            close_peer = getattr(active_peer_client, "close", None)
            if callable(close_peer):
                close_peer()
        if owns_primary_client:
            close_primary = getattr(active_client, "close", None)
            if callable(close_primary):
                close_primary()


def _execute_local_swarm(
    *,
    root: Path,
    tool_ctx: ToolContext,
    project: SwarmProjectSpec | str,
    canonical_target_files: tuple[str, ...] | None,
    deadline: float,
    max_repairs_per_module: int,
    max_browser_repair_rounds: int,
    max_integration_repair_rounds: int,
    candidate_samples: int,
    enable_falsifier: bool,
    enable_function_falsifiers: bool,
    enable_root_cause_diagnostician: bool,
    enable_semantic_auditor: bool,
    enable_interface_architect: bool,
    enable_integration_layer: bool,
    enable_browser_layer: bool,
    browser_image: str,
    sandbox_executor: SandboxExecutor | None,
    browser_runner: Callable[[Sequence[str], bytes, float], tuple[int, bytes, bytes]] | None,
    active_client: ModelClient,
    active_peer_client: ModelClient | None,
    layer_catches: dict[str, int],
    record_metric: Callable[[SubAgentCallMetric], None],
    build_result: Callable[..., LocalSwarmResult],
    telemetry: _SwarmTelemetry,
) -> LocalSwarmResult:
    has_peer = active_peer_client is not None

    def record_catch(layer: str) -> None:
        layer_catches[layer] += 1
        telemetry.catch(layer, layer_catches[layer])

    def verify_runtime(*args: Any, **kwargs: Any) -> LayerVerdict:
        telemetry.start("verifier")
        return verify_module_runtime(*args, **kwargs)

    telemetry.start("planner")

    project_from_planner = isinstance(project, str)
    if isinstance(project, str):
        try:
            raw_spec, topo_metric = plan_project_topology(
                active_client,
                "local_swarm",
                project,
                target_files=canonical_target_files,
                deadline=deadline,
            )
            record_metric(topo_metric)
        except TimeoutError as exc:
            return build_result("failed", "deadline_exceeded", error=str(exc))
        except ProviderError as exc:
            if exc.deadline_exceeded or time.monotonic() >= deadline:
                return build_result("failed", "deadline_exceeded", error=str(exc))
            return build_result("failed", "topology_failed", error=str(exc))
        except ValueError as exc:
            return build_result("failed", "topology_failed", error=str(exc))
    else:
        raw_spec = project

    # Validate SwarmProjectSpec paths, workspace absence, dependency subset, DAG acyclicity, and browser_entry.
    if not isinstance(raw_spec.modules, Sequence) or len(raw_spec.modules) == 0:
        return build_result(
            "failed",
            "topology_failed",
            error="SwarmProjectSpec must declare at least one module.",
        )

    invalid_path_reason = "topology_failed" if project_from_planner else "invalid_configuration"
    raw_to_canonical: dict[str, str] = {}
    validated_raw_modules: list[tuple[str, ModuleSpec, Path]] = []
    seen_lower_paths: set[str] = set()
    seen_parent_dirs: set[str] = set()

    for mod in raw_spec.modules:
        if not isinstance(mod, ModuleSpec):
            return build_result(
                "failed",
                "topology_failed",
                error="Every item in SwarmProjectSpec.modules must be a ModuleSpec.",
            )
        if not isinstance(mod.responsibility, str) or not mod.responsibility.strip():
            return build_result(
                "failed",
                "topology_failed",
                failed_module=mod.path if isinstance(mod.path, str) else None,
                error=f"Module {mod.path!r} must have a non-empty responsibility.",
            )
        syn_err = _check_safe_relative_syntax(mod.path)
        if syn_err is not None:
            return build_result(
                "failed",
                invalid_path_reason,
                failed_module=mod.path if isinstance(mod.path, str) else None,
                error=syn_err,
            )
        resolved_mod, rel_mod, path_err = resolve_workspace_path(
            mod.path, tool_ctx, for_mutation=True
        )
        if resolved_mod is None or rel_mod is None or path_err is not None:
            return build_result(
                "failed",
                invalid_path_reason,
                failed_module=mod.path,
                error=str(path_err["error"]) if path_err else f"Invalid module path: {mod.path!r}",
            )

        lowered = rel_mod.casefold()
        parts = rel_mod.split("/")
        parents = {"/".join(parts[:idx]).casefold() for idx in range(1, len(parts))}
        if lowered in seen_lower_paths or lowered in seen_parent_dirs or (parents & seen_lower_paths):
            return build_result(
                "failed",
                "topology_failed",
                failed_module=rel_mod,
                error=f"Duplicate or colliding module path in topology: {rel_mod!r}",
            )
        seen_lower_paths.add(lowered)
        seen_parent_dirs.update(parents)

        conflict_err = _check_workspace_absence(root, resolved_mod, rel_mod)
        if conflict_err is not None:
            return build_result(
                "failed",
                "output_conflict",
                failed_module=rel_mod,
                error=conflict_err,
            )

        raw_to_canonical[mod.path] = rel_mod
        raw_to_canonical[rel_mod] = rel_mod
        validated_raw_modules.append((rel_mod, mod, resolved_mod))

    if canonical_target_files is not None and not project_from_planner:
        if set(canonical_target_files) != {rel_m for rel_m, _, _ in validated_raw_modules}:
            return build_result(
                "failed",
                "invalid_configuration",
                error="target_files does not match SwarmProjectSpec.modules paths.",
            )

    modules_by_path: dict[str, ModuleSpec] = {}
    for rel_mod, mod, _ in validated_raw_modules:
        if isinstance(mod.deps, (str, bytes)) or not isinstance(mod.deps, Sequence):
            return build_result(
                "failed",
                "topology_failed",
                failed_module=rel_mod,
                error=f"Module '{rel_mod}' deps must be a sequence of module paths.",
            )
        norm_deps: list[str] = []
        for raw_dep in mod.deps:
            if not isinstance(raw_dep, str):
                return build_result(
                    "failed",
                    "topology_failed",
                    failed_module=rel_mod,
                    error=f"Module '{rel_mod}' has non-string dependency {raw_dep!r}.",
                )
            dep_norm = raw_to_canonical.get(raw_dep)
            if dep_norm is None:
                cleaned_dep = raw_dep.strip().replace("\\", "/")
                while cleaned_dep.startswith("./"):
                    cleaned_dep = cleaned_dep[2:]
                dep_norm = raw_to_canonical.get(cleaned_dep)
            if dep_norm is None:
                return build_result(
                    "failed",
                    "topology_failed",
                    failed_module=rel_mod,
                    error=f"Module '{rel_mod}' depends on unknown module {raw_dep!r}.",
                )
            if dep_norm == rel_mod:
                return build_result(
                    "failed",
                    "topology_failed",
                    failed_module=rel_mod,
                    error=f"Module '{rel_mod}' cannot depend on itself.",
                )
            if dep_norm not in norm_deps:
                norm_deps.append(dep_norm)

        modules_by_path[rel_mod] = ModuleSpec(
            path=rel_mod,
            responsibility=mod.responsibility.strip(),
            deps=tuple(norm_deps),
            is_cli=bool(mod.is_cli),
        )

    dag: dict[str, tuple[str, ...]] = {}
    if raw_spec.browser_entry is not None and isinstance(raw_spec.browser_entry, str):
        cand_entry = raw_to_canonical.get(raw_spec.browser_entry) or raw_to_canonical.get(
            raw_spec.browser_entry.strip().replace("\\", "/").lstrip("./")
        )
        if cand_entry is not None and cand_entry in modules_by_path:
            dag[cand_entry] = modules_by_path[cand_entry].deps
    for path, m in modules_by_path.items():
        dag.setdefault(path, m.deps)
    try:
        ordered_paths = tuple(TopologicalSorter(dag).static_order())
    except CycleError as exc:
        return build_result(
            "failed",
            "topology_failed",
            error=f"Module dependency graph contains a cycle: {exc}",
        )

    browser_entry: str | None = None
    if raw_spec.browser_entry is not None:
        if not isinstance(raw_spec.browser_entry, str) or not raw_spec.browser_entry.strip():
            return build_result(
                "failed",
                "topology_failed",
                error="browser_entry must be None or a valid .html module path.",
            )
        cleaned_entry = raw_spec.browser_entry.strip().replace("\\", "/")
        while cleaned_entry.startswith("./"):
            cleaned_entry = cleaned_entry[2:]
        resolved_entry = raw_to_canonical.get(raw_spec.browser_entry) or raw_to_canonical.get(cleaned_entry)
        if (
            resolved_entry is None
            or resolved_entry not in modules_by_path
            or not resolved_entry.casefold().endswith(".html")
        ):
            return build_result(
                "failed",
                "topology_failed",
                error=f"browser_entry {raw_spec.browser_entry!r} must match an .html module in spec.modules.",
            )
        browser_entry = resolved_entry

    ordered_modules = tuple(modules_by_path[p] for p in ordered_paths)
    spec = SwarmProjectSpec(
        project_id=raw_spec.project_id,
        prompt=raw_spec.prompt,
        modules=ordered_modules,
        browser_entry=browser_entry,
    )
    is_browser_proj = spec.browser_entry is not None

    interface_contract = ""
    if enable_interface_architect:
        if time.monotonic() >= deadline:
            return build_result(
                "failed",
                "deadline_exceeded",
                error="Deadline exceeded before compiling project interface contract.",
            )
        try:
            interface_contract, ic_metric = compile_project_interface_contract(
                active_client,
                spec,
                deadline=deadline,
            )
            record_metric(ic_metric)
        except TimeoutError as exc:
            return build_result("failed", "deadline_exceeded", error=str(exc))
        except ProviderError as exc:
            if exc.deadline_exceeded or time.monotonic() >= deadline:
                return build_result("failed", "deadline_exceeded", error=str(exc))
            return build_result("failed", "topology_failed", error=str(exc))

    telemetry.complete("planner", summary="Project topology resolved.")

    # Strict in-memory staging: NO unverified bytes ever touch workspace_root.
    staged_files: dict[str, bytes] = {}
    certs: dict[str, ArtifactCertificate] = {}
    checklists: dict[str, str] = {}

    # Phase 1: Per-module synthesis and Layers 1–4 verification + targeted repair.
    for module in spec.modules:
        if time.monotonic() >= deadline:
            return build_result(
                "failed",
                "deadline_exceeded",
                failed_module=module.path,
                error=f"Deadline exceeded before synthesizing '{module.path}'.",
            )

        telemetry.start("worker", module=module.path)
        upstream_paths = _collect_transitive_upstream(
            module.path,
            spec.modules,
            modules_by_path,
            certs,
            spec.browser_entry,
        )
        upstream_cert_summaries = tuple(
            (
                f"{format_certificate_summary(certs[p])}\n  spec: {modules_by_path[p].responsibility}"
                if p in modules_by_path and modules_by_path[p].responsibility
                else format_certificate_summary(certs[p])
            )
            for p in upstream_paths
        )
        has_code_dep = any(
            PurePosixPath(d).suffix.casefold() in {".py", ".js", ".cjs", ".mjs"}
            for d in module.deps
        )
        if (
            not has_code_dep
            and PurePosixPath(module.path).suffix.casefold() in {".py", ".js", ".cjs", ".mjs"}
            and len(spec.modules) >= 2
        ):
            code_siblings = [
                m
                for m in spec.modules
                if m.path != module.path
                and PurePosixPath(m.path).suffix.casefold() in {".py", ".js", ".cjs", ".mjs"}
            ]
            code_siblings.sort(key=lambda m: int(m.is_cli))
            verified_sibs = [m for m in code_siblings if m.path in certs][:2]
            sib_summaries: list[str] = list(upstream_cert_summaries) + [
                (
                    f"{format_certificate_summary(certs[m.path])} (DO NOT import — target has deps=[])\n  spec: {m.responsibility}"
                    if m.responsibility
                    else f"{format_certificate_summary(certs[m.path])} (DO NOT import — target has deps=[])"
                )
                for m in verified_sibs
            ]
            verified_sib_paths = {m.path for m in verified_sibs}
            pending_sibs = [
                m
                for m in code_siblings
                if m.path not in verified_sib_paths and not m.is_cli
            ]
            if not pending_sibs and len(sib_summaries) == len(upstream_cert_summaries):
                pending_sibs = [
                    m for m in code_siblings if m.path not in verified_sib_paths
                ]
            if pending_sibs and len(verified_sibs) < 2:
                peer_lines = [
                    "Peer Module Specs: (schema reference ONLY — DO NOT import or require these modules because target has deps=[])"
                ]
                for m in pending_sibs[:3]:
                    one_line = " ".join(m.responsibility.split())
                    if len(one_line) > 220:
                        one_line = one_line[:217].rstrip() + "..."
                    peer_lines.append(f"  [{m.path}] {one_line}")
                peer_block = "\n".join(peer_lines)
                if len(peer_block) > 850:
                    peer_block = peer_block[:847].rstrip() + "..."
                sib_summaries.append(peer_block)
            upstream_cert_summaries = tuple(sib_summaries)
        elif (
            has_code_dep
            and not module.is_cli
            and PurePosixPath(module.path).suffix.casefold() in {".py", ".js", ".cjs", ".mjs"}
            and len(spec.modules) >= 3
        ):
            upstream_set = set(upstream_paths)
            downstream_and_peers = [
                m
                for m in spec.modules
                if m.path != module.path
                and m.path not in upstream_set
                and PurePosixPath(m.path).suffix.casefold() in {".py", ".js", ".cjs", ".mjs"}
            ]
            downstream_and_peers.sort(
                key=lambda m: (0 if module.path in m.deps else 1, int(m.is_cli))
            )
            if downstream_and_peers:
                ds_lines = [
                    "Downstream & Sibling Schema Reference (align record/return types ONLY — DO NOT import these modules!):"
                ]
                for m in downstream_and_peers[:3]:
                    one_line = " ".join(m.responsibility.split())
                    if len(one_line) > 220:
                        one_line = one_line[:217].rstrip() + "..."
                    ds_lines.append(f"  [{m.path}] {one_line}")
                ds_block = "\n".join(ds_lines)
                if len(ds_block) > 800:
                    ds_block = ds_block[:797].rstrip() + "..."
                upstream_cert_summaries = (*upstream_cert_summaries, ds_block)
        upstream_files = {
            p: staged_files[p].decode("utf-8") for p in upstream_paths
        }

        use_upfront_matrix = (
            (has_peer or enable_function_falsifiers)
            and not module.path.casefold().endswith(".css")
        )
        upfront_drafts: list[str | None] = []
        try:
            checklist, cl_metric = compile_leaf_checklist(
                active_client,
                spec.prompt,
                module,
                upstream_cert_summaries,
                interface_contract=interface_contract,
                is_browser_project=is_browser_proj,
                deadline=deadline,
            )
            record_metric(cl_metric)
            checklists[module.path] = checklist

            cand_str, draft_metric = draft_module_source(
                active_client,
                spec.prompt,
                module,
                checklist,
                upstream_files,
                upstream_cert_summaries,
                interface_contract=interface_contract,
                is_browser_project=is_browser_proj,
                temperature=0.0,
                deadline=deadline,
            )
            record_metric(draft_metric)

            if use_upfront_matrix:
                upfront_drafts.append(cand_str)
                if active_peer_client is not None:
                    peer_cand, peer_draft_metric = draft_module_source(
                        active_peer_client,
                        spec.prompt,
                        module,
                        checklist,
                        upstream_files,
                        upstream_cert_summaries,
                        interface_contract=interface_contract,
                        is_browser_project=is_browser_proj,
                        temperature=0.0,
                        deadline=deadline,
                    )
                    record_metric(peer_draft_metric)
                    upfront_drafts.append(peer_cand)

                extra_needed = max(0, candidate_samples - len(upfront_drafts))
                for idx in range(extra_needed):
                    sample_client = (
                        active_peer_client
                        if (active_peer_client is not None and idx % 2 == 1)
                        else active_client
                    )
                    sample_temp = round(0.35 + 0.15 * idx, 2)
                    extra_cand, extra_metric = draft_module_source(
                        sample_client,
                        spec.prompt,
                        module,
                        checklist,
                        upstream_files,
                        upstream_cert_summaries,
                        interface_contract=interface_contract,
                        is_browser_project=is_browser_proj,
                        temperature=sample_temp,
                        deadline=deadline,
                    )
                    record_metric(extra_metric)
                    upfront_drafts.append(extra_cand)
        except TimeoutError as exc:
            return build_result(
                "failed",
                "deadline_exceeded",
                failed_module=module.path,
                error=str(exc),
            )
        except ProviderError as exc:
            if exc.deadline_exceeded or time.monotonic() >= deadline:
                return build_result(
                    "failed",
                    "deadline_exceeded",
                    failed_module=module.path,
                    error=str(exc),
                )
            return build_result(
                "failed",
                "leaf_verification_failed",
                failed_module=module.path,
                error=str(exc),
            )

        seen_candidates: set[str] = (
            {d for d in upfront_drafts if d}
            if use_upfront_matrix
            else ({cand_str} if cand_str else set())
        )
        stagnated_repair = False
        consecutive_l1_l2_fails = 0
        falsifier_runs_for_module = 0
        auditor_runs_for_module = 0
        validated_probes: list[str] = []
        best_l3_candidate: tuple[tuple[int, int], bytes, ArtifactCertificate] | None = None
        max_critic_runs = max(2, max_repairs_per_module + candidate_samples)
        upfront_matrix_probed = False

        def _screen_l1_l2_l3(cand_text: str | None) -> _CandidateEval:
            if time.monotonic() >= deadline:
                raise _SwarmAbortError(
                    build_result(
                        "failed",
                        "deadline_exceeded",
                        failed_module=module.path,
                        error=f"Deadline exceeded while verifying '{module.path}'.",
                    )
                )

            if cand_text is None:
                record_catch("layer1_syntax")
                return _CandidateEval(
                    cand_str=None,
                    cand_bytes=b"",
                    cand_cert=None,
                    issues=(
                        "Reply did not contain one complete source code block (never return prose-only or diff patches).",
                    ),
                    passed_l1_l2_l3=False,
                    is_crash=False,
                    passed_prev_probes_count=0,
                )

            eval_bytes = cand_text.encode("utf-8")
            trial_files = {**staged_files, module.path: eval_bytes}

            # Layer 1 (syntax/structural) & Layer 2 (cross-file linker)
            l1, l2 = verify_compositional_links(trial_files, module.path)
            extra_browser_l2: list[str] = []
            if is_browser_proj and module.path.casefold().endswith((".js", ".cjs", ".mjs")):
                if re.search(r"\bmodule\s*\.\s*exports\b", cand_text) and not re.search(
                    r"\btypeof\s+module\b", cand_text
                ):
                    extra_browser_l2.append(
                        f"Unguarded 'module.exports' in browser script '{module.path}' throws "
                        "'ReferenceError: module is not defined' in Chromium; attach exports to "
                        "'globalThis.<Namespace>' only (or guard with 'if (typeof module !== \"undefined\")')."
                    )
            if not l1.passed or not l2.passed or extra_browser_l2:
                if not l1.passed:
                    record_catch("layer1_syntax")
                if not l2.passed or extra_browser_l2:
                    record_catch("layer2_linker")
                eval_issues = (*l1.issues, *l2.issues, *extra_browser_l2) or (
                    f"Compositional verification failed for '{module.path}'.",
                )
                return _CandidateEval(
                    cand_str=cand_text,
                    cand_bytes=eval_bytes,
                    cand_cert=None,
                    issues=eval_issues,
                    passed_l1_l2_l3=False,
                    is_crash=False,
                    passed_prev_probes_count=0,
                )

            # Layer 2b (spec-to-certificate export alignment & declared dependency composition) & Layer 3
            eval_cert = extract_artifact_certificate(module.path, eval_bytes)
            spec_align = _run_spec_certificate_alignment(
                module.path, module.responsibility, eval_bytes, eval_cert
            )
            if spec_align is not None and not spec_align.passed:
                record_catch("layer2_linker")
                eval_issues = spec_align.issues or (
                    f"Specification certificate alignment failed for '{module.path}'.",
                )
                return _CandidateEval(
                    cand_str=cand_text,
                    cand_bytes=eval_bytes,
                    cand_cert=eval_cert,
                    issues=eval_issues,
                    passed_l1_l2_l3=False,
                    is_crash=False,
                    passed_prev_probes_count=0,
                )
            dep_comp = _run_declared_module_dependencies(
                module, trial_files, {**certs, module.path: eval_cert}
            )
            if dep_comp is not None and not dep_comp.passed:
                record_catch("layer2_linker")
                return _CandidateEval(
                    cand_str=cand_text,
                    cand_bytes=eval_bytes,
                    cand_cert=eval_cert,
                    issues=dep_comp.issues,
                    passed_l1_l2_l3=False,
                    is_crash=False,
                    passed_prev_probes_count=0,
                )
            mod_uses_dom = any(
                dep.casefold().endswith((".html", ".htm", ".css"))
                for dep in module.deps
            )
            l3 = verify_runtime(
                trial_files,
                module.path,
                eval_cert,
                is_cli=module.is_cli,
                has_browser_dom=mod_uses_dom,
                require_commonjs_exports=(
                    not is_browser_proj
                    and not module.is_cli
                    and module.path.casefold().endswith((".js", ".cjs"))
                ),
                executor=sandbox_executor,
            )
            if not l3.passed:
                record_catch("layer3_sandbox")
                eval_issues = l3.issues or (
                    f"Runtime sandbox verification failed for '{module.path}'.",
                )
                return _CandidateEval(
                    cand_str=cand_text,
                    cand_bytes=eval_bytes,
                    cand_cert=eval_cert,
                    issues=eval_issues,
                    passed_l1_l2_l3=False,
                    is_crash=False,
                    passed_prev_probes_count=0,
                )

            return _CandidateEval(
                cand_str=cand_text,
                cand_bytes=eval_bytes,
                cand_cert=eval_cert,
                issues=(),
                passed_l1_l2_l3=True,
                is_crash=False,
                passed_prev_probes_count=0,
            )

        def _audit_semantics_if_enabled(
            cand_text: str,
            current_issues: tuple[str, ...],
        ) -> tuple[str, ...]:
            nonlocal auditor_runs_for_module
            if (
                current_issues
                or not enable_semantic_auditor
                or auditor_runs_for_module >= 1
                or module.path.casefold().endswith(".css")
            ):
                return current_issues
            auditor_runs_for_module += 1
            telemetry.start("falsifier")
            try:
                (audit_ok, audit_defects), audit_metric = audit_module_semantics(
                    active_client,
                    spec.prompt,
                    module,
                    checklist,
                    cand_text,
                    upstream_cert_summaries,
                    interface_contract=interface_contract,
                    deadline=deadline,
                )
                record_metric(audit_metric)
                if not audit_ok and audit_defects:
                    record_catch("layer4_falsifier")
                    return tuple(f"Specification audit defect: {d}" for d in audit_defects)
            except TimeoutError as exc:
                raise _SwarmAbortError(
                    build_result(
                        "failed",
                        "deadline_exceeded",
                        failed_module=module.path,
                        error=str(exc),
                    )
                ) from exc
            except ProviderError as exc:
                if exc.deadline_exceeded or time.monotonic() >= deadline:
                    raise _SwarmAbortError(
                        build_result(
                            "failed",
                            "deadline_exceeded",
                            failed_module=module.path,
                            error=str(exc),
                        )
                    ) from exc
                raise _SwarmAbortError(
                    build_result(
                        "failed",
                        "leaf_verification_failed",
                        failed_module=module.path,
                        error=str(exc),
                    )
                ) from exc
            return current_issues

        def _update_best_l3(
            passed_probes_count: int,
            issues_seq: Sequence[str],
            cand_b: bytes,
            cand_c: ArtifactCertificate,
        ) -> None:
            nonlocal best_l3_candidate
            score_tuple = (passed_probes_count, 1 if not issues_seq else 0)
            if best_l3_candidate is None or score_tuple > best_l3_candidate[0]:
                best_l3_candidate = (score_tuple, cand_b, cand_c)

        def _run_codet_matrix(valid_drafts: Sequence[_CandidateEval]) -> _CandidateEval:
            nonlocal falsifier_runs_for_module, upfront_matrix_probed
            upfront_matrix_probed = True
            first_valid = valid_drafts[0]
            assert first_valid.cand_str is not None and first_valid.cand_cert is not None

            mod_suffix = PurePosixPath(module.path).suffix.casefold()
            probing_eligible = (
                enable_falsifier
                and mod_suffix in {".py", ".js", ".cjs", ".mjs"}
                and not _is_dom_browser_script(module, first_valid.cand_str)
            )
            if not probing_eligible:
                audited_fallbacks: list[_CandidateEval] = []
                for d in valid_drafts:
                    assert d.cand_str is not None and d.cand_cert is not None
                    post_issues = _audit_semantics_if_enabled(d.cand_str, ())
                    _update_best_l3(0, post_issues, d.cand_bytes, d.cand_cert)
                    d_eval = _CandidateEval(
                        cand_str=d.cand_str,
                        cand_bytes=d.cand_bytes,
                        cand_cert=d.cand_cert,
                        issues=post_issues,
                        passed_l1_l2_l3=True,
                        is_crash=False,
                        passed_prev_probes_count=0,
                    )
                    if not post_issues:
                        return d_eval
                    audited_fallbacks.append(d_eval)
                return audited_fallbacks[0]

            lang: Literal["python", "javascript"] = (
                "python" if mod_suffix == ".py" else "javascript"
            )
            generated_probes: list[str] = []
            telemetry.start("falsifier")
            try:
                if enable_function_falsifiers and not module.is_cli:
                    callable_exports = [
                        exp
                        for exp in first_valid.cand_cert.exports
                        if exp in first_valid.cand_cert.signatures
                    ][:3]
                    if callable_exports:
                        for exp_name in callable_exports:
                            p_code, p_metric = generate_function_falsifier_probe(
                                active_client,
                                spec.prompt,
                                module,
                                exp_name,
                                first_valid.cand_cert.signatures[exp_name],
                                checklist,
                                upstream_cert_summaries,
                                interface_contract=interface_contract,
                                deadline=deadline,
                            )
                            if p_code is not None or p_metric.prompt_tokens > 0:
                                falsifier_runs_for_module += 1
                                record_metric(p_metric)
                            if p_code and p_code not in generated_probes:
                                generated_probes.append(p_code)
                    else:
                        p_code, p_metric = generate_falsification_probe(
                            active_client,
                            spec.prompt,
                            module,
                            checklist,
                            first_valid.cand_str,
                            upstream_cert_summaries,
                            interface_contract=interface_contract,
                            deadline=deadline,
                        )
                        if p_code is not None or p_metric.prompt_tokens > 0:
                            falsifier_runs_for_module += 1
                            record_metric(p_metric)
                        if p_code:
                            generated_probes.append(p_code)
                else:
                    if module.is_cli and enable_function_falsifiers:
                        alt_cli_src = valid_drafts[min(1, len(valid_drafts) - 1)].cand_str or first_valid.cand_str
                        probe_specs: list[tuple[str, str]] = [
                            (
                                f"{checklist}\n- Focus 1: Write valid temporary JSON input file(s) and run EVERY CLI "
                                "subcommand end-to-end via subprocess, asserting exit code 0, empty stderr, and exact JSON stdout keys/values.",
                                first_valid.cand_str,
                            ),
                            (
                                f"{checklist}\n- Focus 2: Invoke CLI with 0 arguments, wrong argument count, "
                                "unknown subcommand, missing file, and invalid domain JSON, asserting exact exit code 2 and non-empty stderr.",
                                alt_cli_src,
                            ),
                        ]
                    else:
                        probe_specs = [(checklist, first_valid.cand_str)]
                    for foc_checklist, foc_src in probe_specs:
                        p_code, p_metric = generate_falsification_probe(
                            active_client,
                            spec.prompt,
                            module,
                            foc_checklist,
                            foc_src,
                            upstream_cert_summaries,
                            interface_contract=interface_contract,
                            deadline=deadline,
                        )
                        if p_code is not None or p_metric.prompt_tokens > 0:
                            falsifier_runs_for_module += 1
                            record_metric(p_metric)
                        if p_code and p_code not in generated_probes:
                            generated_probes.append(p_code)
            except TimeoutError as exc:
                raise _SwarmAbortError(
                    build_result(
                        "failed",
                        "deadline_exceeded",
                        failed_module=module.path,
                        error=str(exc),
                    )
                ) from exc
            except ProviderError as exc:
                if exc.deadline_exceeded or time.monotonic() >= deadline:
                    raise _SwarmAbortError(
                        build_result(
                            "failed",
                            "deadline_exceeded",
                            failed_module=module.path,
                            error=str(exc),
                        )
                    ) from exc
                raise _SwarmAbortError(
                    build_result(
                        "failed",
                        "leaf_verification_failed",
                        failed_module=module.path,
                        error=str(exc),
                    )
                ) from exc

            passed_so_far = [0] * len(valid_drafts)
            crashed_so_far = [False] * len(valid_drafts)
            timed_out_drafts: set[int] = set()
            probe_matrix: dict[str, list] = {}
            probe_diagnoses: dict[str, str] = {}
            candidate_scope = tuple(dict.fromkeys([module.path, *staged_files.keys()]))

            for probe_code in generated_probes:
                res_list = []
                for d in valid_drafts:
                    if time.monotonic() >= deadline:
                        raise _SwarmAbortError(
                            build_result(
                                "failed",
                                "deadline_exceeded",
                                failed_module=module.path,
                                error=f"Deadline exceeded before probing '{module.path}'.",
                            )
                        )
                    d_trial = {**staged_files, module.path: d.cand_bytes}
                    res_list.append(
                        run_sandbox_probe(
                            d_trial,
                            lang,
                            probe_code,
                            executor=sandbox_executor,
                        )
                    )

                for idx_d, r_d in enumerate(res_list):
                    if r_d.timed_out:
                        crashed_so_far[idx_d] = True
                        timed_out_drafts.add(idx_d)

                if any(r.passed for r in res_list):
                    if probe_code not in validated_probes:
                        validated_probes.append(probe_code)
                    probe_matrix[probe_code] = res_list
                    probe_diagnoses[probe_code] = (
                        "Satisfiable specification probe passed by peer candidate."
                    )
                    if not all(r.passed for r in res_list):
                        record_catch("layer4_falsifier")
                    for idx_d, r_d in enumerate(res_list):
                        if r_d.passed:
                            passed_so_far[idx_d] += 1
                        elif r_d.timed_out:
                            crashed_so_far[idx_d] = True
                        else:
                            raw_d = (
                                "\n".join(p for p in (r_d.stderr, r_d.stdout) if p)
                                or summarize_probe_failure(r_d)
                            )
                            if detect_candidate_runtime_crash(raw_d, [module.path])[0]:
                                crashed_so_far[idx_d] = True
                else:
                    ref_idx = max(
                        range(len(valid_drafts)),
                        key=lambda i: (passed_so_far[i], -int(crashed_so_far[i]), -i),
                    )
                    ref_res = res_list[ref_idx]
                    if ref_res.timed_out:
                        timeout_diag = (
                            f"Execution timed out (infinite loop) while testing '{module.path}'"
                        )
                        if probe_code not in validated_probes:
                            validated_probes.append(probe_code)
                        probe_matrix[probe_code] = res_list
                        probe_diagnoses[probe_code] = timeout_diag
                        record_catch("layer4_falsifier")
                        continue

                    all_self_bug = all(
                        (not r.passed)
                        and not r.timed_out
                        and (
                            is_probe_self_error(r, candidate_scope)
                            or (
                                "subprocess.py" in r.stderr
                                and "has no attribute 'encode'" in r.stderr
                            )
                        )
                        for r in res_list
                        if not r.timed_out
                    )
                    if all_self_bug or is_probe_self_error(ref_res, candidate_scope):
                        if any(r.timed_out for r in res_list):
                            record_catch("layer4_falsifier")
                        continue

                    ref_summary = summarize_probe_failure(ref_res)
                    ref_raw = (
                        "\n".join(p for p in (ref_res.stderr, ref_res.stdout) if p)
                        or ref_summary
                    )
                    is_ref_crash, _, ref_crash_diag = detect_candidate_runtime_crash(
                        ref_raw, [module.path]
                    )
                    if is_ref_crash:
                        if probe_code not in validated_probes:
                            validated_probes.append(probe_code)
                        probe_matrix[probe_code] = res_list
                        probe_diagnoses[probe_code] = ref_crash_diag
                        record_catch("layer4_falsifier")
                        for idx_d, r_d in enumerate(res_list):
                            raw_d = (
                                "\n".join(p for p in (r_d.stderr, r_d.stdout) if p)
                                or summarize_probe_failure(r_d)
                            )
                            if detect_candidate_runtime_crash(raw_d, [module.path])[0]:
                                crashed_so_far[idx_d] = True
                    else:
                        all_pure_assertion = len(valid_drafts) >= 2 and all(
                            (not r.passed)
                            and (not r.timed_out)
                            and r.returncode != 0
                            and not detect_candidate_runtime_crash(
                                "\n".join(p for p in (r.stderr, r.stdout) if p)
                                or summarize_probe_failure(r),
                                [module.path],
                            )[0]
                            and (
                                "AssertionError" in r.stderr
                                or "ERR_ASSERTION" in r.stderr
                                or "AssertionError" in r.stdout
                                or "ERR_ASSERTION" in r.stdout
                            )
                            for r in res_list
                        )
                        arb_failure_output = (
                            f"[Consensus Note: All {len(valid_drafts)} independent candidate drafts failed this probe on an AssertionError; verify carefully whether probe_code itself made an arithmetic mistake or wrongly asserted an immutable input was mutated in-place.]\n{ref_summary}"
                            if all_pure_assertion
                            else ref_summary
                        )
                        arb_client = (
                            active_peer_client
                            if active_peer_client is not None
                            else active_client
                        )
                        try:
                            (is_bug, diagnosis), arb_metric = arbitrate_probe_failure(
                                arb_client,
                                spec.prompt,
                                module,
                                valid_drafts[ref_idx].cand_str or "",
                                probe_code,
                                arb_failure_output,
                                deadline=deadline,
                            )
                            record_metric(arb_metric)
                        except TimeoutError as exc:
                            raise _SwarmAbortError(
                                build_result(
                                    "failed",
                                    "deadline_exceeded",
                                    failed_module=module.path,
                                    error=str(exc),
                                )
                            ) from exc
                        except ProviderError as exc:
                            if exc.deadline_exceeded or time.monotonic() >= deadline:
                                raise _SwarmAbortError(
                                    build_result(
                                        "failed",
                                        "deadline_exceeded",
                                        failed_module=module.path,
                                        error=str(exc),
                                    )
                                ) from exc
                            raise _SwarmAbortError(
                                build_result(
                                    "failed",
                                    "leaf_verification_failed",
                                    failed_module=module.path,
                                    error=str(exc),
                                )
                            ) from exc

                        if is_bug:
                            if probe_code not in validated_probes:
                                validated_probes.append(probe_code)
                            probe_matrix[probe_code] = res_list
                            probe_diagnoses[probe_code] = diagnosis
                            record_catch("layer4_falsifier")
                            for idx_d, r_d in enumerate(res_list):
                                raw_d = (
                                    "\n".join(p for p in (r_d.stderr, r_d.stdout) if p)
                                    or summarize_probe_failure(r_d)
                                )
                                if r_d.timed_out or detect_candidate_runtime_crash(raw_d, [module.path])[0]:
                                    crashed_so_far[idx_d] = True
                        elif any(r.timed_out for r in res_list):
                            record_catch("layer4_falsifier")

            scored_evals: list[tuple[tuple[int, int, int], _CandidateEval]] = []
            for idx_d, d in enumerate(valid_drafts):
                assert d.cand_str is not None and d.cand_cert is not None
                d_passed_cnt = 0
                d_is_crash = idx_d in timed_out_drafts
                d_issues_list: list[str] = []
                for v_probe in validated_probes:
                    if v_probe in probe_matrix:
                        r_d = probe_matrix[v_probe][idx_d]
                    else:
                        r_d = run_sandbox_probe(
                            {**staged_files, module.path: d.cand_bytes},
                            lang,
                            v_probe,
                            executor=sandbox_executor,
                        )
                    if r_d.passed:
                        d_passed_cnt += 1
                    elif r_d.timed_out:
                        d_is_crash = True
                        f_sum = summarize_probe_failure(r_d)
                        timeout_msg = (
                            f"Execution timed out (infinite loop) while testing '{module.path}'"
                        )
                        d_issues_list.extend(
                            (
                                f"Uncaught runtime crash in '{module.path}': {timeout_msg}",
                                f_sum,
                            )
                        )
                    else:
                        f_sum = summarize_probe_failure(r_d)
                        f_raw = (
                            "\n".join(p for p in (r_d.stderr, r_d.stdout) if p)
                            or f_sum
                        )
                        c_hit, _, c_diag = detect_candidate_runtime_crash(
                            f_raw, [module.path]
                        )
                        snippet = _format_failing_probe_context(v_probe, f_raw)
                        if c_hit:
                            d_is_crash = True
                            d_issues_list.extend(
                                (
                                    f"Uncaught runtime crash in '{module.path}': {c_diag}",
                                    f_sum,
                                    *([snippet] if snippet else []),
                                )
                            )
                        else:
                            diag_msg = probe_diagnoses.get(
                                v_probe, "Candidate failed validated probe."
                            )
                            d_issues_list.extend(
                                (
                                    f"Adversarial edge-case check failed: {diag_msg}",
                                    f_sum,
                                    *([snippet] if snippet else []),
                                )
                            )

                if d_is_crash and not d_issues_list:
                    d_issues_list.append(
                        f"Uncaught runtime crash in '{module.path}': Execution timed out (infinite loop) while testing '{module.path}'"
                    )

                d_issues = tuple(d_issues_list)
                if not d_is_crash:
                    _update_best_l3(d_passed_cnt, d_issues, d.cand_bytes, d.cand_cert)
                d_eval = _CandidateEval(
                    cand_str=d.cand_str,
                    cand_bytes=d.cand_bytes,
                    cand_cert=d.cand_cert,
                    issues=d_issues,
                    passed_l1_l2_l3=True,
                    is_crash=d_is_crash,
                    passed_prev_probes_count=d_passed_cnt,
                )
                scored_evals.append(((d_passed_cnt, -int(d_is_crash), -idx_d), d_eval))

            _, winner_eval = max(scored_evals, key=lambda item: item[0])
            if not winner_eval.issues and winner_eval.cand_str is not None and winner_eval.cand_cert is not None:
                audited_issues = _audit_semantics_if_enabled(winner_eval.cand_str, ())
                if audited_issues:
                    winner_eval = _CandidateEval(
                        cand_str=winner_eval.cand_str,
                        cand_bytes=winner_eval.cand_bytes,
                        cand_cert=winner_eval.cand_cert,
                        issues=audited_issues,
                        passed_l1_l2_l3=True,
                        is_crash=winner_eval.is_crash,
                        passed_prev_probes_count=winner_eval.passed_prev_probes_count,
                    )
            return winner_eval

        def _evaluate_module_candidate(cand_text: str | None) -> _CandidateEval:
            nonlocal falsifier_runs_for_module

            screened = _screen_l1_l2_l3(cand_text)
            if not screened.passed_l1_l2_l3:
                return screened

            if use_upfront_matrix and enable_function_falsifiers and not upfront_matrix_probed:
                return _run_codet_matrix([screened])

            assert cand_text is not None and screened.cand_cert is not None
            eval_bytes = screened.cand_bytes
            eval_cert = screened.cand_cert
            trial_files = {**staged_files, module.path: eval_bytes}

            eval_issues: tuple[str, ...] = ()
            eval_is_crash = False
            passed_prev_probes_count = 0
            fresh_probe_passed = False
            lang: Literal["python", "javascript"] = (
                "python" if module.path.casefold().endswith(".py") else "javascript"
            )

            candidate_scope = tuple(trial_files.keys())

            # Step (a): Re-run previously validated edge-case probes first (0 LLM calls).
            for prev_probe in validated_probes:
                if time.monotonic() >= deadline:
                    raise _SwarmAbortError(
                        build_result(
                            "failed",
                            "deadline_exceeded",
                            failed_module=module.path,
                            error=f"Deadline exceeded before regression probing '{module.path}'.",
                        )
                    )
                prev_res = run_sandbox_probe(
                    trial_files,
                    lang,
                    prev_probe,
                    executor=sandbox_executor,
                )
                if prev_res.passed:
                    passed_prev_probes_count += 1
                elif prev_res.timed_out:
                    eval_is_crash = True
                    prev_summary = summarize_probe_failure(prev_res)
                    timeout_diag = (
                        f"Execution timed out (infinite loop) while testing '{module.path}'"
                    )
                    record_catch("layer4_falsifier")
                    eval_issues = (
                        f"Uncaught runtime crash in '{module.path}': {timeout_diag}",
                        prev_summary,
                    )
                    break
                elif is_probe_self_error(prev_res, candidate_scope):
                    continue
                else:
                    prev_summary = summarize_probe_failure(prev_res)
                    prev_raw = (
                        "\n".join(p for p in (prev_res.stderr, prev_res.stdout) if p)
                        or prev_summary
                    )
                    prev_crash, _, _ = detect_candidate_runtime_crash(
                        prev_raw, [module.path]
                    )
                    if prev_crash:
                        eval_is_crash = True
                    record_catch("layer4_falsifier")
                    prev_snippet = _format_failing_probe_context(prev_probe, prev_raw)
                    eval_issues = (
                        "Regression on previously validated edge-case probe:",
                        prev_summary,
                        *([prev_snippet] if prev_snippet else []),
                    )
                    break

            # Step (b): Fresh AdversarialFalsifierAgent probe (when not already covered by function-falsifier suite).
            if (
                not eval_issues
                and enable_falsifier
                and not (use_upfront_matrix and enable_function_falsifiers)
                and falsifier_runs_for_module < max_critic_runs
            ):
                telemetry.start("falsifier")
                try:
                    probe_code, probe_metric = generate_falsification_probe(
                        active_client,
                        spec.prompt,
                        module,
                        checklist,
                        cand_text,
                        upstream_cert_summaries,
                        interface_contract=interface_contract,
                        deadline=deadline,
                    )
                except TimeoutError as exc:
                    raise _SwarmAbortError(
                        build_result(
                            "failed",
                            "deadline_exceeded",
                            failed_module=module.path,
                            error=str(exc),
                        )
                    ) from exc
                except ProviderError as exc:
                    if exc.deadline_exceeded or time.monotonic() >= deadline:
                        raise _SwarmAbortError(
                            build_result(
                                "failed",
                                "deadline_exceeded",
                                failed_module=module.path,
                                error=str(exc),
                            )
                        ) from exc
                    raise _SwarmAbortError(
                        build_result(
                            "failed",
                            "leaf_verification_failed",
                            failed_module=module.path,
                            error=str(exc),
                        )
                    ) from exc

                if probe_code is not None or probe_metric.prompt_tokens > 0:
                    falsifier_runs_for_module += 1
                    record_metric(probe_metric)

                if probe_code:
                    if time.monotonic() >= deadline:
                        raise _SwarmAbortError(
                            build_result(
                                "failed",
                                "deadline_exceeded",
                                failed_module=module.path,
                                error=f"Deadline exceeded before probing '{module.path}'.",
                            )
                        )
                    probe_res = run_sandbox_probe(
                        trial_files,
                        lang,
                        probe_code,
                        executor=sandbox_executor,
                    )
                    if probe_res.passed:
                        fresh_probe_passed = True
                        if len(validated_probes) < 3 and probe_code not in validated_probes:
                            validated_probes.append(probe_code)
                    elif probe_res.timed_out:
                        eval_is_crash = True
                        crash_diag = (
                            f"Execution timed out (infinite loop) while testing '{module.path}'"
                        )
                        failure_summary = summarize_probe_failure(probe_res)
                        record_catch("layer4_falsifier")
                        if len(validated_probes) < 3 and probe_code not in validated_probes:
                            validated_probes.append(probe_code)
                        eval_issues = (
                            f"Uncaught runtime crash in '{module.path}': {crash_diag}",
                            failure_summary,
                        )
                    elif not (
                        is_probe_self_error(probe_res, candidate_scope)
                        or (
                            "subprocess.py" in probe_res.stderr
                            and "has no attribute 'encode'" in probe_res.stderr
                        )
                    ):
                        failure_summary = summarize_probe_failure(probe_res)
                        raw_failure = (
                            "\n".join(p for p in (probe_res.stderr, probe_res.stdout) if p)
                            or failure_summary
                        )
                        is_crash, _, crash_diag = detect_candidate_runtime_crash(
                            raw_failure, [module.path]
                        )
                        probe_snippet = _format_failing_probe_context(probe_code, raw_failure)
                        if is_crash:
                            eval_is_crash = True
                            record_catch("layer4_falsifier")
                            if len(validated_probes) < 3 and probe_code not in validated_probes:
                                validated_probes.append(probe_code)
                            eval_issues = (
                                f"Uncaught runtime crash in '{module.path}': {crash_diag}",
                                failure_summary,
                                *([probe_snippet] if probe_snippet else []),
                            )
                        else:
                            arb_client = (
                                active_peer_client
                                if active_peer_client is not None
                                else active_client
                            )
                            try:
                                (is_bug, diagnosis), arb_metric = arbitrate_probe_failure(
                                    arb_client,
                                    spec.prompt,
                                    module,
                                    cand_text,
                                    probe_code,
                                    failure_summary,
                                    deadline=deadline,
                                )
                                record_metric(arb_metric)
                            except TimeoutError as exc:
                                raise _SwarmAbortError(
                                    build_result(
                                        "failed",
                                        "deadline_exceeded",
                                        failed_module=module.path,
                                        error=str(exc),
                                    )
                                ) from exc
                            except ProviderError as exc:
                                if exc.deadline_exceeded or time.monotonic() >= deadline:
                                    raise _SwarmAbortError(
                                        build_result(
                                            "failed",
                                            "deadline_exceeded",
                                            failed_module=module.path,
                                            error=str(exc),
                                        )
                                    ) from exc
                                raise _SwarmAbortError(
                                    build_result(
                                        "failed",
                                        "leaf_verification_failed",
                                        failed_module=module.path,
                                        error=str(exc),
                                    )
                                ) from exc

                            if is_bug:
                                record_catch("layer4_falsifier")
                                if len(validated_probes) < 3 and probe_code not in validated_probes:
                                    validated_probes.append(probe_code)
                                eval_issues = (
                                    f"Adversarial edge-case check failed: {diagnosis}",
                                    failure_summary,
                                    *([probe_snippet] if probe_snippet else []),
                                )

            passed_probes_count = passed_prev_probes_count + (1 if fresh_probe_passed else 0)

            # Step (c): Record best_l3_candidate monotonically before/without soft audit overwrites.
            if not eval_is_crash:
                _update_best_l3(passed_probes_count, eval_issues, eval_bytes, eval_cert)

            # Step (d): SemanticSpecAuditorAgent on every candidate passing Layer 4.
            eval_issues = _audit_semantics_if_enabled(cand_text, eval_issues)

            return _CandidateEval(
                cand_str=cand_text,
                cand_bytes=eval_bytes,
                cand_cert=eval_cert,
                issues=eval_issues,
                passed_l1_l2_l3=True,
                is_crash=eval_is_crash,
                passed_prev_probes_count=passed_probes_count,
            )

        try:
            for attempt in range(max_repairs_per_module + 1):
                if attempt == 0 and use_upfront_matrix:
                    screened_pool = [_screen_l1_l2_l3(d) for d in upfront_drafts]
                    l3_valid_pool = [ev for ev in screened_pool if ev.passed_l1_l2_l3]
                    if l3_valid_pool:
                        consecutive_l1_l2_fails = 0
                        cur_eval = _run_codet_matrix(l3_valid_pool)
                    else:
                        cur_eval = max(screened_pool, key=_candidate_rank)
                        if cur_eval.cand_str is not None:
                            consecutive_l1_l2_fails = 1
                else:
                    cur_eval = _evaluate_module_candidate(cand_str)
                    if cur_eval.cand_str is not None and not cur_eval.passed_l1_l2_l3:
                        consecutive_l1_l2_fails += 1
                    elif cur_eval.passed_l1_l2_l3:
                        consecutive_l1_l2_fails = 0

                if not cur_eval.issues:
                    assert cur_eval.cand_cert is not None
                    staged_files[module.path] = cur_eval.cand_bytes
                    certs[module.path] = cur_eval.cand_cert
                    break

                if (
                    not use_upfront_matrix
                    and attempt == 0
                    and attempt < max_repairs_per_module
                    and candidate_samples >= 2
                    and not module.path.casefold().endswith(".css")
                ):
                    tournament_verified = False
                    for s in range(candidate_samples - 1):
                        if time.monotonic() >= deadline:
                            return build_result(
                                "failed",
                                "deadline_exceeded",
                                failed_module=module.path,
                                error=f"Deadline exceeded while sampling '{module.path}'.",
                            )
                        alt_temp = round(0.35 + 0.15 * s, 2)
                        try:
                            alt_str, alt_metric = draft_module_source(
                                active_client,
                                spec.prompt,
                                module,
                                checklist,
                                upstream_files,
                                upstream_cert_summaries,
                                interface_contract=interface_contract,
                                is_browser_project=is_browser_proj,
                                temperature=alt_temp,
                                deadline=deadline,
                            )
                            record_metric(alt_metric)
                        except TimeoutError as exc:
                            return build_result(
                                "failed",
                                "deadline_exceeded",
                                failed_module=module.path,
                                error=str(exc),
                            )
                        except ProviderError as exc:
                            if exc.deadline_exceeded or time.monotonic() >= deadline:
                                return build_result(
                                    "failed",
                                    "deadline_exceeded",
                                    failed_module=module.path,
                                    error=str(exc),
                                )
                            return build_result(
                                "failed",
                                "leaf_verification_failed",
                                failed_module=module.path,
                                error=str(exc),
                            )

                        if alt_str:
                            seen_candidates.add(alt_str)
                        alt_eval = _evaluate_module_candidate(alt_str)
                        if not alt_eval.issues:
                            assert alt_eval.cand_cert is not None
                            staged_files[module.path] = alt_eval.cand_bytes
                            certs[module.path] = alt_eval.cand_cert
                            tournament_verified = True
                            break
                        if _candidate_rank(alt_eval) > _candidate_rank(cur_eval):
                            cur_eval = alt_eval

                    if tournament_verified:
                        break
                    consecutive_l1_l2_fails = (
                        1 if (cur_eval.cand_str is not None and not cur_eval.passed_l1_l2_l3) else 0
                    )

                cand_str = cur_eval.cand_str
                issues = cur_eval.issues

                if attempt == max_repairs_per_module:
                    # Step (e): Graceful Soft-Dispute Fallback on Final Attempt.
                    if not cur_eval.passed_l1_l2_l3 or cur_eval.is_crash:
                        if best_l3_candidate is not None:
                            staged_files[module.path] = best_l3_candidate[1]
                            certs[module.path] = best_l3_candidate[2]
                            break
                        return build_result(
                            "failed",
                            "leaf_verification_failed",
                            failed_module=module.path,
                            error="; ".join(issues),
                        )
                    assert best_l3_candidate is not None
                    staged_files[module.path] = best_l3_candidate[1]
                    certs[module.path] = best_l3_candidate[2]
                    break

                repair_temp = min(0.65, round(0.25 + 0.15 * attempt, 2))
                force_redraft = stagnated_repair
                repair_client = (
                    active_peer_client
                    if (active_peer_client is not None and attempt % 2 == 1)
                    else active_client
                )
                try:
                    diag_plan = ""
                    if (
                        enable_root_cause_diagnostician
                        and not force_redraft
                        and cand_str is not None
                        and cand_str.strip()
                    ):
                        diag_plan, diag_metric = diagnose_verification_failure(
                            active_client,
                            spec.prompt,
                            module,
                            cand_str,
                            issues,
                            upstream_cert_summaries,
                            deadline=deadline,
                        )
                        record_metric(diag_metric)

                    needs_full_upstream = bool(
                        force_redraft
                        or any(
                            kw in " ".join(issues)
                            for kw in (
                                "ImportError",
                                "Undefined method",
                                "Return-",
                                "Arity",
                                "export",
                                "namespace",
                                "Duplicate",
                                "DOM",
                            )
                        )
                    )
                    scoped_repair_upstream = (
                        upstream_files
                        if needs_full_upstream
                        else {
                            k: v
                            for k, v in upstream_files.items()
                            if k.casefold().endswith((".html", ".htm"))
                        }
                    )
                    next_cand, rep_metric = repair_module_source(
                        repair_client,
                        spec.prompt,
                        module,
                        checklist,
                        prior_source=cand_str or "",
                        layer_issues=issues,
                        upstream_files=scoped_repair_upstream,
                        upstream_cert_summaries=upstream_cert_summaries,
                        interface_contract=interface_contract,
                        diagnosis_plan=diag_plan,
                        is_browser_project=is_browser_proj,
                        force_fresh_redraft=force_redraft,
                        temperature=repair_temp,
                        deadline=deadline,
                    )
                    record_metric(rep_metric)
                    stagnated_repair = bool(next_cand is None or next_cand in seen_candidates)
                    cand_str = next_cand
                    if cand_str:
                        seen_candidates.add(cand_str)
                except TimeoutError as exc:
                    return build_result(
                        "failed",
                        "deadline_exceeded",
                        failed_module=module.path,
                        error=str(exc),
                    )
                except ProviderError as exc:
                    if exc.deadline_exceeded or time.monotonic() >= deadline:
                        return build_result(
                            "failed",
                            "deadline_exceeded",
                            failed_module=module.path,
                            error=str(exc),
                        )
                    return build_result(
                        "failed",
                        "leaf_verification_failed",
                        failed_module=module.path,
                        error=str(exc),
                    )
        except _SwarmAbortError as abort_exc:
            return abort_exc.result
        telemetry.complete("falsifier", summary="Candidate review finished.")
        telemetry.complete("worker", summary="Module staged for project verification.")

    # Phase 2: 2-round whole-project compositional cross-check across all staged modules.
    repaired_in_phase2 = False
    for module in spec.modules:
        if time.monotonic() >= deadline:
            return build_result(
                "failed",
                "deadline_exceeded",
                failed_module=module.path,
                error="Deadline exceeded during whole-project compositional cross-check.",
            )

        l1, l2 = verify_compositional_links(staged_files, module.path)
        spec_align = _run_spec_certificate_alignment(
            module.path,
            module.responsibility,
            staged_files[module.path],
            certs[module.path],
        )
        spec_align_issues: tuple[str, ...] = (
            spec_align.issues
            if (spec_align is not None and not spec_align.passed)
            else ()
        )
        html_asset_issues: tuple[str, ...] = ()
        if module.path.casefold().endswith((".html", ".htm")):
            html_asset_issues = _check_html_local_asset_refs(
                staged_files, module.path, certs[module.path]
            )

        if l1.passed and l2.passed and not spec_align_issues and not html_asset_issues:
            continue

        if not l1.passed:
            record_catch("layer1_syntax")
        if not l2.passed or spec_align_issues or html_asset_issues:
            record_catch("layer2_linker")

        xc_issues: tuple[str, ...] = (
            *l1.issues,
            *l2.issues,
            *spec_align_issues,
            *html_asset_issues,
        )
        prior_xc_source = staged_files[module.path].decode("utf-8")

        for xc_attempt in range(2):
            if time.monotonic() >= deadline:
                return build_result(
                    "failed",
                    "deadline_exceeded",
                    failed_module=module.path,
                    error=f"Deadline exceeded repairing whole-project links for '{module.path}'.",
                )
            peer_files = {
                p: staged_files[p].decode("utf-8")
                for p in staged_files
                if p != module.path
            }
            peer_cert_summaries = [
                format_certificate_summary(certs[p])
                for p in staged_files
                if p != module.path and p in certs
            ]
            xc_repair_client = (
                active_peer_client
                if (active_peer_client is not None and xc_attempt % 2 == 1)
                else active_client
            )
            try:
                xc_diag_plan = ""
                if enable_root_cause_diagnostician and prior_xc_source.strip():
                    xc_diag_plan, xc_diag_metric = diagnose_verification_failure(
                        active_client,
                        spec.prompt,
                        module,
                        prior_xc_source,
                        xc_issues,
                        peer_cert_summaries,
                        deadline=deadline,
                    )
                    record_metric(xc_diag_metric)

                xc_cand, xc_metric = repair_module_source(
                    xc_repair_client,
                    spec.prompt,
                    module,
                    checklists[module.path],
                    prior_source=prior_xc_source,
                    layer_issues=xc_issues,
                    upstream_files=peer_files,
                    upstream_cert_summaries=peer_cert_summaries,
                    interface_contract=interface_contract,
                    diagnosis_plan=xc_diag_plan,
                    is_browser_project=is_browser_proj,
                    temperature=min(0.6, round(0.2 + 0.15 * xc_attempt, 2)),
                    deadline=deadline,
                )
                record_metric(xc_metric)
            except TimeoutError as exc:
                return build_result(
                    "failed",
                    "deadline_exceeded",
                    failed_module=module.path,
                    error=str(exc),
                )
            except ProviderError as exc:
                if exc.deadline_exceeded or time.monotonic() >= deadline:
                    return build_result(
                        "failed",
                        "deadline_exceeded",
                        failed_module=module.path,
                        error=str(exc),
                    )
                return build_result(
                    "failed",
                    "compositional_link_failed",
                    failed_module=module.path,
                    error=str(exc),
                )

            if xc_cand is None:
                record_catch("layer1_syntax")
                xc_issues = (
                    "Reply did not contain one complete source code block (never return prose-only or diff patches).",
                )
                continue

            prior_xc_source = xc_cand
            xc_bytes = xc_cand.encode("utf-8")
            xc_trial = {**staged_files, module.path: xc_bytes}
            xc_l1, xc_l2 = verify_compositional_links(xc_trial, module.path)
            xc_cert = extract_artifact_certificate(module.path, xc_bytes)
            xc_spec_align = _run_spec_certificate_alignment(
                module.path,
                module.responsibility,
                xc_bytes,
                xc_cert,
            )
            xc_spec_issues: tuple[str, ...] = (
                xc_spec_align.issues
                if (xc_spec_align is not None and not xc_spec_align.passed)
                else ()
            )
            xc_html_issues: tuple[str, ...] = ()
            if module.path.casefold().endswith((".html", ".htm")):
                xc_html_issues = _check_html_local_asset_refs(
                    xc_trial, module.path, xc_cert
                )

            if not xc_l1.passed or not xc_l2.passed or xc_spec_issues or xc_html_issues:
                if not xc_l1.passed:
                    record_catch("layer1_syntax")
                if not xc_l2.passed or xc_spec_issues or xc_html_issues:
                    record_catch("layer2_linker")
                xc_issues = (*xc_l1.issues, *xc_l2.issues, *xc_spec_issues, *xc_html_issues)
                continue

            xc_l3 = verify_runtime(
                xc_trial,
                module.path,
                xc_cert,
                is_cli=module.is_cli,
                has_browser_dom=is_browser_proj,
                require_commonjs_exports=(
                    not is_browser_proj
                    and not module.is_cli
                    and module.path.casefold().endswith((".js", ".cjs"))
                ),
                executor=sandbox_executor,
            )
            if not xc_l3.passed:
                record_catch("layer3_sandbox")
                xc_issues = xc_l3.issues
                continue

            staged_files[module.path] = xc_bytes
            certs[module.path] = xc_cert
            repaired_in_phase2 = True
            xc_issues = ()
            break

        if xc_issues:
            return build_result(
                "failed",
                "compositional_link_failed",
                failed_module=module.path,
                error="; ".join(xc_issues),
            )

    if repaired_in_phase2:
        for module in spec.modules:
            post_l1, post_l2 = verify_compositional_links(staged_files, module.path)
            post_spec_align = _run_spec_certificate_alignment(
                module.path,
                module.responsibility,
                staged_files[module.path],
                certs[module.path],
            )
            post_spec_issues: tuple[str, ...] = (
                post_spec_align.issues
                if (post_spec_align is not None and not post_spec_align.passed)
                else ()
            )
            post_html_issues: tuple[str, ...] = ()
            if module.path.casefold().endswith((".html", ".htm")):
                post_html_issues = _check_html_local_asset_refs(
                    staged_files, module.path, certs[module.path]
                )
            if not post_l1.passed or not post_l2.passed or post_spec_issues or post_html_issues:
                if not post_l1.passed:
                    record_catch("layer1_syntax")
                if not post_l2.passed or post_spec_issues or post_html_issues:
                    record_catch("layer2_linker")
                return build_result(
                    "failed",
                    "compositional_link_failed",
                    failed_module=module.path,
                    error="; ".join(
                        (*post_l1.issues, *post_l2.issues, *post_spec_issues, *post_html_issues)
                    ),
                )

    # Phase 2.5: Layer 4.5 Cross-Module End-to-End Integration Verification.
    if enable_integration_layer and max_integration_repair_rounds > 0:
        telemetry.start("integration")
        int_lang: Literal["python", "javascript"] = (
            "python"
            if any(m.path.casefold().endswith(".py") for m in spec.modules)
            else "javascript"
        )
        preload_js = (
            [
                m.path
                for m in spec.modules
                if PurePosixPath(m.path).suffix.casefold() in {".js", ".cjs"}
                and not any(
                    PurePosixPath(dep).suffix.casefold() in {".html", ".htm", ".css"}
                    for dep in m.deps
                )
            ]
            if spec.browser_entry is not None and int_lang == "javascript"
            else []
        )

        already_blamed_integration: set[str] = set()
        integration_repair_counts: dict[str, int] = {}
        for int_round in range(max_integration_repair_rounds):
            if time.monotonic() >= deadline:
                return build_result(
                    "failed",
                    "deadline_exceeded",
                    error="Deadline exceeded before Layer 4.5 integration verification.",
                )

            all_cert_summaries = [
                format_certificate_summary(certs[m.path]) for m in spec.modules
            ]
            try:
                int_probe, int_metric = generate_integration_probe(
                    active_client,
                    spec,
                    all_cert_summaries,
                    interface_contract=interface_contract,
                    deadline=deadline,
                )
            except TimeoutError as exc:
                return build_result("failed", "deadline_exceeded", error=str(exc))
            except ProviderError as exc:
                if exc.deadline_exceeded or time.monotonic() >= deadline:
                    return build_result("failed", "deadline_exceeded", error=str(exc))
                return build_result("failed", "leaf_verification_failed", error=str(exc))

            if int_probe is not None or int_metric.prompt_tokens > 0:
                record_metric(int_metric)

            if not int_probe:
                break

            if time.monotonic() >= deadline:
                return build_result(
                    "failed",
                    "deadline_exceeded",
                    error="Deadline exceeded before executing Layer 4.5 integration probe.",
                )

            effective_int_probe = (
                " ".join(f"require({json.dumps('./' + p)});" for p in preload_js)
                + "\n"
                + int_probe
                if preload_js
                else int_probe
            )
            int_res = run_sandbox_probe(
                staged_files,
                int_lang,
                effective_int_probe,
                executor=sandbox_executor,
            )
            if int_res.passed:
                break

            all_mod_paths = [m.path for m in spec.modules]
            if not int_res.timed_out and (
                is_probe_self_error(int_res, all_mod_paths)
                or (
                    "subprocess.py" in int_res.stderr
                    and "has no attribute 'encode'" in int_res.stderr
                )
            ):
                if int_round + 1 < max_integration_repair_rounds:
                    continue
                break

            int_failure_summary = summarize_probe_failure(int_res)
            int_raw_failure = (
                "\n".join(p for p in (int_res.stderr, int_res.stdout) if p)
                or int_failure_summary
            )
            if int_res.timed_out:
                is_int_crash = True
                culprit_path = _resolve_integration_culprit(
                    int_failure_summary,
                    int_raw_failure,
                    spec,
                    int_lang,
                    certs,
                    None,
                    already_blamed=already_blamed_integration,
                )
                crash_diag = (
                    f"Execution timed out (infinite loop) while testing '{culprit_path}'"
                )
            else:
                is_int_crash, crash_culprit, crash_diag = detect_candidate_runtime_crash(
                    int_raw_failure,
                    all_mod_paths,
                )
                culprit_path = _resolve_integration_culprit(
                    int_failure_summary,
                    int_raw_failure,
                    spec,
                    int_lang,
                    certs,
                    crash_culprit,
                    already_blamed=already_blamed_integration,
                )
            culprit_mod_spec = modules_by_path[culprit_path]

            int_probe_snippet = _format_failing_probe_context(
                effective_int_probe,
                int_raw_failure,
            )
            if is_int_crash:
                int_issues: tuple[str, ...] = (
                    f"Uncaught runtime crash in '{culprit_path}': {crash_diag}",
                    int_failure_summary,
                    *([int_probe_snippet] if int_probe_snippet else []),
                )
            else:
                int_arb_client = (
                    active_peer_client
                    if active_peer_client is not None
                    else active_client
                )
                try:
                    (is_bug, int_diag), int_arb_metric = arbitrate_probe_failure(
                        int_arb_client,
                        spec.prompt,
                        culprit_mod_spec,
                        staged_files[culprit_path].decode("utf-8"),
                        int_probe,
                        int_failure_summary,
                        deadline=deadline,
                    )
                    record_metric(int_arb_metric)
                except TimeoutError as exc:
                    return build_result(
                        "failed",
                        "deadline_exceeded",
                        failed_module=culprit_path,
                        error=str(exc),
                    )
                except ProviderError as exc:
                    if exc.deadline_exceeded or time.monotonic() >= deadline:
                        return build_result(
                            "failed",
                            "deadline_exceeded",
                            failed_module=culprit_path,
                            error=str(exc),
                        )
                    return build_result(
                        "failed",
                        "leaf_verification_failed",
                        failed_module=culprit_path,
                        error=str(exc),
                    )
                if not is_bug:
                    break
                int_issues = (
                    f"Cross-module integration check failed: {int_diag}",
                    int_failure_summary,
                    *([int_probe_snippet] if int_probe_snippet else []),
                )

            record_catch("layer4_5_integration")
            already_blamed_integration.add(culprit_path)
            prior_culprit_repairs = integration_repair_counts.get(culprit_path, 0)
            integration_repair_counts[culprit_path] = prior_culprit_repairs + 1
            int_force_redraft = prior_culprit_repairs >= 2

            int_peer_files = {
                p: staged_files[p].decode("utf-8")
                for p in staged_files
                if p != culprit_path
            }
            int_peer_certs = [
                format_certificate_summary(certs[m.path])
                for m in spec.modules
                if m.path != culprit_path and m.path in certs
            ]
            prior_int_source = staged_files[culprit_path].decode("utf-8")
            int_repair_client = (
                active_peer_client
                if (active_peer_client is not None and int_round % 2 == 1)
                else active_client
            )
            try:
                int_diag_plan = ""
                if (
                    enable_root_cause_diagnostician
                    and not int_force_redraft
                    and prior_int_source.strip()
                ):
                    int_diag_plan, int_diag_metric = diagnose_verification_failure(
                        active_client,
                        spec.prompt,
                        culprit_mod_spec,
                        prior_int_source,
                        int_issues,
                        int_peer_certs,
                        deadline=deadline,
                    )
                    record_metric(int_diag_metric)

                int_cand, int_rep_metric = repair_module_source(
                    int_repair_client,
                    spec.prompt,
                    culprit_mod_spec,
                    checklists[culprit_path],
                    prior_source=prior_int_source,
                    layer_issues=int_issues,
                    upstream_files=int_peer_files,
                    upstream_cert_summaries=int_peer_certs,
                    interface_contract=interface_contract,
                    diagnosis_plan=int_diag_plan,
                    is_browser_project=is_browser_proj,
                    force_fresh_redraft=int_force_redraft,
                    temperature=min(0.6, round(0.25 + 0.15 * int_round, 2)),
                    deadline=deadline,
                )
                record_metric(int_rep_metric)
            except TimeoutError as exc:
                return build_result(
                    "failed",
                    "deadline_exceeded",
                    failed_module=culprit_path,
                    error=str(exc),
                )
            except ProviderError as exc:
                if exc.deadline_exceeded or time.monotonic() >= deadline:
                    return build_result(
                        "failed",
                        "deadline_exceeded",
                        failed_module=culprit_path,
                        error=str(exc),
                    )
                return build_result(
                    "failed",
                    "leaf_verification_failed",
                    failed_module=culprit_path,
                    error=str(exc),
                )

            if int_cand is None:
                record_catch("layer1_syntax")
                continue

            int_bytes = int_cand.encode("utf-8")
            int_trial = {**staged_files, culprit_path: int_bytes}
            int_cert = extract_artifact_certificate(culprit_path, int_bytes)
            int_trial_certs = {**certs, culprit_path: int_cert}

            int_l1_failed = False
            int_l2_failed = False
            for m_path in staged_files:
                m_l1, m_l2 = verify_compositional_links(int_trial, m_path)
                m_cert = int_cert if m_path == culprit_path else certs[m_path]
                m_html_issues: tuple[str, ...] = ()
                if m_path.casefold().endswith((".html", ".htm")):
                    m_html_issues = _check_html_local_asset_refs(
                        int_trial, m_path, m_cert
                    )
                m_spec_issues: tuple[str, ...] = ()
                if m_path in modules_by_path:
                    m_align = _run_spec_certificate_alignment(
                        m_path, modules_by_path[m_path].responsibility, int_trial[m_path], m_cert
                    )
                    if m_align is not None and not m_align.passed:
                        m_spec_issues = m_align.issues
                    m_dep = _run_declared_module_dependencies(
                        modules_by_path[m_path], int_trial, int_trial_certs
                    )
                    if m_dep is not None and not m_dep.passed:
                        m_spec_issues = (*m_spec_issues, *m_dep.issues)
                if not m_l1.passed:
                    int_l1_failed = True
                if not m_l2.passed or m_html_issues or m_spec_issues:
                    int_l2_failed = True

            if int_l1_failed:
                record_catch("layer1_syntax")
            if int_l2_failed:
                record_catch("layer2_linker")
            if int_l1_failed or int_l2_failed:
                continue

            int_l3 = verify_runtime(
                int_trial,
                culprit_path,
                int_cert,
                is_cli=culprit_mod_spec.is_cli,
                has_browser_dom=is_browser_proj,
                require_commonjs_exports=(
                    not is_browser_proj
                    and not culprit_mod_spec.is_cli
                    and culprit_path.casefold().endswith((".js", ".cjs"))
                ),
                executor=sandbox_executor,
            )
            if not int_l3.passed:
                record_catch("layer3_sandbox")
                continue

            staged_files[culprit_path] = int_bytes
            certs[culprit_path] = int_cert

        telemetry.complete("integration", summary="Cross-module verification stage finished.")

    # Phase 3: Layer 5 autonomous headless Chromium verification & targeted repair.
    if enable_browser_layer and spec.browser_entry is not None:
        telemetry.start("verifier")
        if time.monotonic() >= deadline:
            return build_result(
                "failed",
                "deadline_exceeded",
                failed_module=spec.browser_entry,
                error="Deadline exceeded before Layer 5 browser verification.",
            )

        try:
            smoke_actions, smoke_metric = generate_ui_smoke_actions(
                active_client,
                spec.prompt,
                format_certificate_summary(certs[spec.browser_entry]),
                deadline=deadline,
            )
            record_metric(smoke_metric)
        except TimeoutError as exc:
            return build_result(
                "failed",
                "deadline_exceeded",
                failed_module=spec.browser_entry,
                error=str(exc),
            )
        except ProviderError as exc:
            if exc.deadline_exceeded or time.monotonic() >= deadline:
                return build_result(
                    "failed",
                    "deadline_exceeded",
                    failed_module=spec.browser_entry,
                    error=str(exc),
                )
            return build_result(
                "failed",
                "browser_verification_failed",
                failed_module=spec.browser_entry,
                error=str(exc),
            )

        rejected_repair_issues: dict[str, tuple[str, ...]] = {}
        browser_stagnated_suspects: set[str] = set()
        browser_l1_l2_streaks: dict[str, int] = {}
        browser_suspect_rounds: dict[str, int] = {}
        max_total_browser_rounds = (
            max_browser_repair_rounds + 3 if max_browser_repair_rounds > 0 else 0
        )
        for b_round in range(max_total_browser_rounds + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return build_result(
                    "failed",
                    "deadline_exceeded",
                    failed_module=spec.browser_entry,
                    error="Deadline exceeded during Layer 5 browser verification.",
                )

            browser_files = {
                p: raw
                for p, raw in staged_files.items()
                if PurePosixPath(p).suffix.casefold() in _WEB_ASSET_SUFFIXES
            }
            expected_globals = _build_expected_browser_globals(staged_files, certs)
            b_verdict = verify_browser_app(
                browser_files,
                entry_html=spec.browser_entry,
                smoke_actions=smoke_actions,
                expected_globals=expected_globals or None,
                browser_image=browser_image,
                timeout_sec=min(30.0, remaining),
                runner=browser_runner,
            )
            if b_verdict.passed:
                break

            record_catch("layer5_browser")
            suspect = _resolve_browser_repair_target(b_verdict, spec, modules_by_path)
            suspect_used = browser_suspect_rounds.get(suspect, 0)

            if suspect_used >= max_browser_repair_rounds or b_round == max_total_browser_rounds:
                return build_result(
                    "failed",
                    "browser_verification_failed",
                    failed_module=suspect,
                    error="; ".join(b_verdict.issues)
                    or f"Browser verification failed for '{suspect}'.",
                )
            browser_suspect_rounds[suspect] = suspect_used + 1

            suspect_mod = modules_by_path[suspect]
            is_js_suspect = suspect.casefold().endswith((".js", ".cjs", ".mjs"))
            if is_js_suspect and spec.browser_entry not in suspect_mod.deps:
                suspect_mod = ModuleSpec(
                    path=suspect_mod.path,
                    responsibility=suspect_mod.responsibility,
                    deps=(spec.browser_entry, *suspect_mod.deps),
                    is_cli=suspect_mod.is_cli,
                )
            peer_files: dict[str, str] = {}
            if (
                is_js_suspect
                and spec.browser_entry != suspect
                and spec.browser_entry in staged_files
            ):
                peer_files[spec.browser_entry] = staged_files[spec.browser_entry].decode("utf-8")
            for p in staged_files:
                if p != suspect and p not in peer_files:
                    peer_files[p] = staged_files[p].decode("utf-8")
            combined_b_issues = tuple(
                dict.fromkeys((*b_verdict.issues, *rejected_repair_issues.get(suspect, ())))
            )
            suspect_cert_summaries = [
                format_certificate_summary(certs[p])
                for p in peer_files
                if p in certs
            ]
            prev_suspect_src = staged_files[suspect].decode("utf-8")
            b_force_redraft = (
                suspect in browser_stagnated_suspects
                or browser_l1_l2_streaks.get(suspect, 0) >= 2
            )
            b_repair_client = (
                active_peer_client
                if (active_peer_client is not None and b_round % 2 == 1)
                else active_client
            )
            try:
                b_diag_plan = ""
                if (
                    enable_root_cause_diagnostician
                    and not b_force_redraft
                    and prev_suspect_src.strip()
                ):
                    b_diag_plan, b_diag_metric = diagnose_verification_failure(
                        active_client,
                        spec.prompt,
                        suspect_mod,
                        prev_suspect_src,
                        combined_b_issues,
                        suspect_cert_summaries,
                        deadline=deadline,
                    )
                    record_metric(b_diag_metric)

                b_cand, b_rep_metric = repair_module_source(
                    b_repair_client,
                    spec.prompt,
                    suspect_mod,
                    checklists[suspect],
                    prior_source=prev_suspect_src,
                    layer_issues=combined_b_issues,
                    upstream_files=peer_files,
                    upstream_cert_summaries=suspect_cert_summaries,
                    interface_contract=interface_contract,
                    diagnosis_plan=b_diag_plan,
                    is_browser_project=is_browser_proj,
                    force_fresh_redraft=b_force_redraft,
                    temperature=min(0.65, round(0.25 + 0.15 * b_round, 2)),
                    deadline=deadline,
                )
                record_metric(b_rep_metric)
            except TimeoutError as exc:
                return build_result(
                    "failed",
                    "deadline_exceeded",
                    failed_module=suspect,
                    error=str(exc),
                )
            except ProviderError as exc:
                if exc.deadline_exceeded or time.monotonic() >= deadline:
                    return build_result(
                        "failed",
                        "deadline_exceeded",
                        failed_module=suspect,
                        error=str(exc),
                    )
                return build_result(
                    "failed",
                    "browser_verification_failed",
                    failed_module=suspect,
                    error=str(exc),
                )

            if b_cand is None:
                record_catch("layer1_syntax")
                browser_l1_l2_streaks[suspect] = browser_l1_l2_streaks.get(suspect, 0) + 1
                rejected_repair_issues[suspect] = (
                    "Previous repair did not contain one complete source code block (never return prose-only or diff patches).",
                )
                continue

            if b_cand.strip() == prev_suspect_src.strip():
                browser_stagnated_suspects.add(suspect)
            else:
                browser_stagnated_suspects.discard(suspect)

            b_bytes = b_cand.encode("utf-8")
            b_trial = {**staged_files, suspect: b_bytes}
            b_cert = extract_artifact_certificate(suspect, b_bytes)
            b_trial_certs = {**certs, suspect: b_cert}

            trial_l1_failed = False
            trial_l2_failed = False
            trial_issues: list[str] = []
            for m_path in staged_files:
                m_l1, m_l2 = verify_compositional_links(b_trial, m_path)
                m_cert = b_cert if m_path == suspect else certs[m_path]
                m_html_issues: tuple[str, ...] = ()
                if m_path.casefold().endswith((".html", ".htm")):
                    m_html_issues = _check_html_local_asset_refs(
                        b_trial, m_path, m_cert
                    )
                m_spec_issues: tuple[str, ...] = ()
                if m_path == suspect and m_path in modules_by_path:
                    m_align = _run_spec_certificate_alignment(
                        m_path, modules_by_path[m_path].responsibility, b_trial[m_path], m_cert
                    )
                    if m_align is not None and not m_align.passed:
                        m_spec_issues = m_align.issues
                    m_dep = _run_declared_module_dependencies(
                        modules_by_path[m_path], b_trial, b_trial_certs
                    )
                    if m_dep is not None and not m_dep.passed:
                        m_spec_issues = (*m_spec_issues, *m_dep.issues)
                if not m_l1.passed:
                    trial_l1_failed = True
                    trial_issues.extend(m_l1.issues)
                if not m_l2.passed or m_html_issues or m_spec_issues:
                    trial_l2_failed = True
                    trial_issues.extend(m_l2.issues)
                    trial_issues.extend(m_html_issues)
                    trial_issues.extend(m_spec_issues)

            if trial_l1_failed:
                record_catch("layer1_syntax")
            if trial_l2_failed:
                record_catch("layer2_linker")
            if trial_l1_failed or trial_l2_failed:
                browser_l1_l2_streaks[suspect] = browser_l1_l2_streaks.get(suspect, 0) + 1
                rejected_repair_issues[suspect] = tuple(dict.fromkeys(trial_issues))
                continue

            if PurePosixPath(suspect).suffix.casefold() in {".py", ".js", ".cjs", ".mjs"}:
                b_l3 = verify_runtime(
                    b_trial,
                    suspect,
                    b_cert,
                    is_cli=suspect_mod.is_cli,
                    has_browser_dom=True,
                    require_commonjs_exports=False,
                    executor=sandbox_executor,
                )
                if not b_l3.passed:
                    record_catch("layer3_sandbox")
                    browser_l1_l2_streaks[suspect] = browser_l1_l2_streaks.get(suspect, 0) + 1
                    rejected_repair_issues[suspect] = b_l3.issues
                    continue

            browser_l1_l2_streaks[suspect] = 0
            rejected_repair_issues.pop(suspect, None)
            staged_files[suspect] = b_bytes
            certs[suspect] = b_cert

    # Phase 4: Atomic installation into workspace_root with SHA-256 read-back verification.
    if time.monotonic() >= deadline:
        return build_result(
            "failed",
            "deadline_exceeded",
            error="Deadline exceeded prior to atomic installation.",
        )

    install_targets: list[tuple[str, Path, bytes]] = []
    for rel_path, raw_bytes in staged_files.items():
        resolved_target, norm_rel, path_err = resolve_workspace_path(
            rel_path, tool_ctx, for_mutation=True
        )
        if resolved_target is None or norm_rel != rel_path or path_err is not None:
            return build_result(
                "failed",
                "output_conflict",
                failed_module=rel_path,
                error=str(path_err["error"]) if path_err else f"Target '{rel_path}' failed workspace re-validation.",
            )
        conflict_err = _check_workspace_absence(root, resolved_target, rel_path)
        if conflict_err is not None:
            return build_result(
                "failed",
                "output_conflict",
                failed_module=rel_path,
                error=conflict_err,
            )
        install_targets.append((rel_path, resolved_target, raw_bytes))

    written_paths: list[Path] = []
    created_dirs: list[Path] = []
    artifact_sha256: dict[str, str] = {}

    try:
        for rel_path, resolved_target, raw_bytes in install_targets:
            cur_dir = root
            for part in PurePosixPath(rel_path).parts[:-1]:
                cur_dir = cur_dir / part
                if cur_dir.is_symlink():
                    raise _InstallConflictError(
                        rel_path,
                        f"Refusing to traverse symlink parent directory '{cur_dir.relative_to(root).as_posix()}'.",
                    )
                if not cur_dir.exists():
                    cur_dir.mkdir()
                    created_dirs.append(cur_dir)
                elif not cur_dir.is_dir():
                    raise _InstallConflictError(
                        rel_path,
                        f"Parent path '{cur_dir.relative_to(root).as_posix()}' is not a directory.",
                    )

            if resolved_target.exists() or resolved_target.is_symlink():
                raise _InstallConflictError(
                    rel_path,
                    f"Target file '{rel_path}' appeared concurrently before installation.",
                )

            atomic_write_bytes(resolved_target, raw_bytes)
            written_paths.append(resolved_target)

        for rel_path, resolved_target, expected_bytes in install_targets:
            if resolved_target.is_symlink() or not resolved_target.is_file():
                raise _InstallConflictError(
                    rel_path,
                    f"Installed artifact '{rel_path}' is missing or not a regular file.",
                )
            actual_bytes = resolved_target.read_bytes()
            expected_digest = hashlib.sha256(expected_bytes).hexdigest()
            actual_digest = hashlib.sha256(actual_bytes).hexdigest()
            if actual_digest != expected_digest or actual_bytes != expected_bytes:
                raise _InstallConflictError(
                    rel_path,
                    f"SHA-256 read-back mismatch for '{rel_path}'.",
                )
            artifact_sha256[rel_path] = actual_digest
    except (_InstallConflictError, OSError) as exc:
        for written in reversed(written_paths):
            try:
                if not written.is_symlink():
                    written.unlink(missing_ok=True)
            except OSError:
                pass
        for created in reversed(created_dirs):
            try:
                created.rmdir()
            except OSError:
                pass
        conflict_mod = exc.module_path if isinstance(exc, _InstallConflictError) else None
        return build_result(
            "failed",
            "output_conflict",
            failed_module=conflict_mod,
            error=str(exc),
        )

    return build_result(
        "verified",
        "completed",
        failed_module=None,
        artifact_sha256=artifact_sha256,
        error=None,
    )
