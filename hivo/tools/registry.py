"""Declarative allowlist registry, role profiles, schema export, and tool dispatcher."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
import json
import ntpath
from pathlib import Path, PureWindowsPath
import stat
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Mapping, Sequence

from .base import (
    ERR_HOOK_BLOCKED,
    ERR_INVALID_TARGET,
    ERR_PATH_SECURITY,
    ERR_TOOL_SCHEMA,
    ToolContext,
    ToolSpec,
    err_result,
    format_tool_observation,
    resolve_workspace_path,
    validate_and_prepare_args,
)
from .checkpoint_tool import CHECKPOINT_SPEC
from .code_intel import CODE_INTEL_SPEC
from .edit_strategies import (
    EDIT_LINE_RANGE_SPEC,
    EDIT_SEARCH_REPLACE_SPEC,
    EDIT_STRATEGY_SPECS,
    EDIT_UNIFIED_DIFF_SPEC,
)
from .exec_tool import RUN_COMMAND_SPEC
from .fs_read import LIST_FILES_SPEC, READ_FILE_SPEC, SEARCH_CODE_SPEC
from .fs_write import DELETE_FILE_SPEC, EDIT_FILE_SPEC, WRITE_FILE_SPEC
from .orchestration import ASK_USER_SPEC, DISPATCH_WORKER_SPEC, UPDATE_PLAN_SPEC
from .profile import ToolProfile, compute_tool_schema_hash

if TYPE_CHECKING:
    from .protocol import ParsedToolCall, ToolProtocolAdapter

_ALL_SPECS: tuple[ToolSpec, ...] = (
    READ_FILE_SPEC,
    LIST_FILES_SPEC,
    SEARCH_CODE_SPEC,
    CODE_INTEL_SPEC,
    EDIT_FILE_SPEC,
    EDIT_SEARCH_REPLACE_SPEC,
    EDIT_UNIFIED_DIFF_SPEC,
    EDIT_LINE_RANGE_SPEC,
    WRITE_FILE_SPEC,
    DELETE_FILE_SPEC,
    RUN_COMMAND_SPEC,
    CHECKPOINT_SPEC,
    DISPATCH_WORKER_SPEC,
    UPDATE_PLAN_SPEC,
    ASK_USER_SPEC,
)

ALL_TOOLS: Mapping[str, ToolSpec] = MappingProxyType({spec.name: spec for spec in _ALL_SPECS})
CORE_TOOLS: Mapping[str, ToolSpec] = ALL_TOOLS

ROLE_PROFILES: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "orchestrator": (
        "read_file",
        "list_files",
        "search_code",
        "code_intel",
        "checkpoint",
        "update_plan",
        "dispatch_worker",
        "ask_user",
    ),
    "coder_worker": (
        "read_file",
        "edit_file",
        "write_file",
        "code_intel",
    ),
    "research_worker": (
        "read_file",
        "list_files",
        "search_code",
        "code_intel",
    ),
    "verifier": (
        "read_file",
        "code_intel",
        "run_command",
    ),
})


def build_profile_tools(
    profile: str,
    *,
    allow_delete: bool = False,
    include_run_command: bool = False,
    model_profile: Any | None = None,
    omit_names: Sequence[str] = (),
    extra_specs: Sequence[ToolSpec] = (),
) -> tuple[ToolSpec, ...]:
    """Build the role catalog, apply spawn-time omissions/extensions, then cap it."""
    if profile not in ROLE_PROFILES:
        raise ValueError(f"Unknown tool profile {profile!r}; expected one of {sorted(ROLE_PROFILES)}.")

    if profile == "coder_worker" and model_profile is not None:
        primary_key = getattr(model_profile, "primary_edit_tool", "hashline")
        if primary_key not in EDIT_STRATEGY_SPECS:
            raise ValueError(f"Unknown primary_edit_tool {primary_key!r}")
        primary_spec = EDIT_STRATEGY_SPECS[primary_key]
        ordered: list[ToolSpec] = [primary_spec, ALL_TOOLS["read_file"]]
        if primary_spec.name != "write_file":
            ordered.append(ALL_TOOLS["write_file"])
        ordered.append(ALL_TOOLS["code_intel"])

        fallback_key = getattr(model_profile, "fallback_edit_tool", None)
        if fallback_key is not None:
            if fallback_key not in EDIT_STRATEGY_SPECS:
                raise ValueError(f"Unknown fallback_edit_tool {fallback_key!r}")
            fb_spec = EDIT_STRATEGY_SPECS[fallback_key]
            if fb_spec not in ordered:
                ordered.append(fb_spec)
        if allow_delete:
            ordered.append(ALL_TOOLS["delete_file"])
    else:
        names = list(ROLE_PROFILES[profile])
        if profile == "coder_worker" and allow_delete:
            names.append("delete_file")
        if profile == "orchestrator" and include_run_command:
            names.append("run_command")
        ordered = [ALL_TOOLS[name] for name in names]

    omitted = frozenset(omit_names)
    required = set()
    if profile == "orchestrator":
        required.add("dispatch_worker")
    if profile == "verifier" or (profile == "orchestrator" and include_run_command):
        required.add("run_command")
    if profile == "coder_worker" and allow_delete:
        required.add("delete_file")

    catalog = {spec.name: spec for spec in ordered}
    for spec in extra_specs:
        if profile != "orchestrator" or spec.effect not in {"read", "exec", "control"}:
            raise ValueError(f"Tool extension {spec.name!r} is not permitted for profile {profile!r}.")
        if spec.name in catalog:
            continue
        if spec.name in ALL_TOOLS:
            raise ValueError(f"Tool extension {spec.name!r} cannot enable a disabled core tool.")
        if spec.name not in omitted:
            catalog[spec.name] = replace(spec, parameters=deepcopy(spec.parameters))
            required.add(spec.name)

    missing = required & omitted
    if missing:
        raise ValueError(f"Cannot omit required tools for profile {profile!r}: {sorted(missing)}.")
    specs = tuple(spec for spec in catalog.values() if spec.name not in omitted)
    if model_profile is not None:
        cap = max(1, int(getattr(model_profile, "max_active_tools", len(specs))))
        if len(required) > cap:
            raise ValueError(
                f"max_active_tools={cap} cannot fit required tools for profile {profile!r}: {sorted(required)}."
            )
        optional_names = [spec.name for spec in specs if spec.name not in required]
        selected = required.union(optional_names[:cap - len(required)])
        specs = tuple(spec for spec in specs if spec.name in selected)

    if profile == "coder_worker":
        for spec in specs:
            if spec.model_tier != "slm_safe":
                raise AssertionError(f"Profile 'coder_worker' may only contain slm_safe tools, found {spec.name!r}.")
    elif profile == "research_worker":
        for spec in specs:
            if spec.effect != "read":
                raise AssertionError(f"Profile 'research_worker' may only contain read tools, found {spec.name!r}.")
    elif profile == "verifier":
        for spec in specs:
            if spec.effect == "write":
                raise AssertionError(f"Profile 'verifier' may not contain write tools, found {spec.name!r}.")

    return specs


def export_native_tools(specs: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    """Export ``ToolSpec`` entries as OpenAI-compatible function-calling schemas."""
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": deepcopy(spec.parameters),
            },
        }
        for spec in specs
    ]


def serialize_native_tools(specs: Sequence[ToolSpec]) -> str:
    """Deterministically serialize exported native tool schemas (KV-cache friendly)."""
    return json.dumps(export_native_tools(specs), ensure_ascii=False, sort_keys=True)


# Backwards-compatible aliases from v0.3
export_openai_tools = export_native_tools
serialize_openai_tools = serialize_native_tools


def execute_tool(
    name: str,
    raw_args: Any,
    ctx: ToolContext,
    *,
    allowed_specs: Sequence[ToolSpec] | None = None,
) -> dict[str, Any]:
    """Validate permissions, arguments, and pre-tool hooks, then invoke a tool unit safely."""
    if allowed_specs is not None:
        allowed_map = {spec.name: spec for spec in allowed_specs}
        if name not in allowed_map:
            return err_result(
                f"Tool '{name}' is not enabled for this agent profile.",
                error_code=ERR_TOOL_SCHEMA,
                hint=f"Available tools for this profile: {sorted(allowed_map)}.",
            )
        spec = allowed_map[name]
    else:
        spec = ALL_TOOLS.get(name)
        if spec is None:
            return err_result(
                f"Unknown tool '{name}'.",
                error_code=ERR_TOOL_SCHEMA,
                hint=f"Available tools: {sorted(ALL_TOOLS)}.",
            )

    prepared, arg_err = validate_and_prepare_args(spec, raw_args)
    if arg_err is not None or prepared is None:
        return arg_err  # type: ignore[return-value]

    try:
        run_pre_tool = getattr(ctx.hooks, "run_pre_tool", None)
        if run_pre_tool is not None:
            blocked = run_pre_tool(name, prepared, ctx)
            if blocked is not None:
                return blocked
    except Exception:
        return err_result(
            "Pre-tool hook failed; the tool did not run.",
            error_code=ERR_HOOK_BLOCKED,
            hint="Check the configured pre-tool hook before retrying.",
        )

    try:
        return spec.handler(prepared, ctx)
    except Exception as exc:  # pragma: no cover - defensive boundary
        return err_result(
            f"Tool '{name}' failed unexpectedly ({type(exc).__name__}: {exc}).",
            hint="Verify your arguments and retry.",
        )


def _validate_worker_file(path: Path, relative: str, *, check_readable: bool = False) -> None:
    """Require a regular file or a missing file path, not a subtree."""
    bad_parent = f"Worker target {relative!r} has a parent that is not a directory."
    try:
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            # Missing parent directories are allowed, but an existing parent must be a directory.
            for parent in path.parents:
                try:
                    parent_mode = parent.stat().st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(parent_mode):
                    raise ValueError(bad_parent) from None
                return
            raise ValueError(f"Worker target {relative!r} has no existing parent directory.")

        if stat.S_ISDIR(mode):
            raise ValueError(f"Worker target {relative!r} is an existing directory; specify a file.")
        if not stat.S_ISREG(mode):
            raise ValueError(f"Worker target {relative!r} is not a regular file.")
        if check_readable:
            with path.open("rb") as stream:
                stream.read(1)
    except NotADirectoryError:
        raise ValueError(bad_parent) from None
    except OSError:
        raise ValueError(f"Worker target {relative!r} cannot be snapshotted as a file.") from None


def _is_reserved_windows_path(relative: str) -> bool:
    is_reserved = getattr(ntpath, "isreserved", None)
    if is_reserved is not None:
        return is_reserved(relative)
    return any(
        part.endswith((".", " "))
        or PureWindowsPath(part).is_reserved()
        or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
        for part in PureWindowsPath(relative).parts
    )


def _resolve_worker_targets(raw_targets: Any, ctx: ToolContext) -> dict[Path, str]:
    if not isinstance(raw_targets, (list, tuple)) or not raw_targets:
        raise ValueError("packet['target_files'] must be a non-empty sequence of relative file paths.")
    try:
        workspace_exists = ctx.workspace_root.is_dir()
    except OSError:
        workspace_exists = False
    if not workspace_exists:
        raise ValueError("Worker workspace root must be an existing directory.")

    targets: dict[Path, str] = {}
    for index, raw in enumerate(raw_targets):
        if not isinstance(raw, str) or not raw.strip() or PureWindowsPath(raw.strip()).anchor:
            raise ValueError(f"target_files[{index}] must be a non-empty workspace-relative file path.")
        try:
            resolved, relative, error = resolve_workspace_path(raw, ctx)
        except (OSError, RuntimeError):
            raise ValueError(f"Worker target {raw!r} could not be resolved.") from None
        if error is not None or resolved is None or relative is None:
            reason = error["error"] if error is not None else "No workspace file path could be resolved."
            raise ValueError(f"Invalid worker target {raw!r}: {reason}")
        if resolved.drive and _is_reserved_windows_path(relative):
            raise ValueError(f"Worker target {relative!r} is not a valid Windows file path.")
        if resolved not in targets:
            _validate_worker_file(resolved, relative, check_readable=True)
            targets[resolved] = relative

    for path, relative in targets.items():
        if any(parent in targets for parent in path.parents):
            raise ValueError(f"Worker target {relative!r} is nested under another target file.")
    return targets


def _fence_worker_spec(spec: ToolSpec, targets: Mapping[Path, str]) -> ToolSpec:
    def handle(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        scans_files = spec.name == "code_intel" and args["action"] != "outline"
        resolved, _, error = resolve_workspace_path(
            args["path"],
            ctx,
            check_allowed=False,
            allow_root=scans_files,
            for_mutation=spec.effect == "write",
            allow_scratch_read=spec.name == "read_file",
        )
        if error is not None:
            return error
        assert resolved is not None
        if spec.name == "read_file" and not resolved.is_relative_to(ctx.workspace_root):
            # External scratch logs have their own bounded, read-only path resolution.
            return spec.handler(args, ctx)
        if resolved not in targets and not (scans_files and any(path.is_relative_to(resolved) for path in targets)):
            return err_result(
                f"Path {resolved.relative_to(ctx.workspace_root).as_posix()!r} is outside your allowed_paths file fence.",
                error_code=ERR_PATH_SECURITY,
                hint=f"Use one of the dispatched file targets: {list(targets.values())}.",
            )

        try:
            # code_intel's ancestor scans must not see a target expand into a subtree.
            for path in (targets if scans_files else (resolved,)):
                if path.resolve() != path:
                    raise ValueError(f"Worker target {targets[path]!r} no longer resolves to the bound file.")
                _validate_worker_file(path, targets[path])
        except (OSError, RuntimeError, ValueError) as exc:
            return err_result(
                str(exc) if isinstance(exc, ValueError) else "A worker file target could not be resolved.",
                error_code=ERR_INVALID_TARGET,
                hint="Dispatch again with valid file targets.",
            )
        return spec.handler({**args, "path": str(resolved)}, ctx)

    return replace(spec, handler=handle)


@dataclass(frozen=True)
class ToolBinding:
    """Spawn-time static tool binding tying role allowlist, ToolContext, ToolProtocolAdapter, and ToolProfile."""

    role: str
    specs: tuple[ToolSpec, ...]
    context: ToolContext
    adapter: ToolProtocolAdapter
    profile: ToolProfile | None = None

    def render_tools(self) -> dict[str, Any]:
        return self.adapter.render_tools(self.specs)

    def schema_hash(self) -> str:
        return compute_tool_schema_hash(self.specs)

    def execute_call(
        self,
        name: str,
        raw_args: Any,
        *,
        wrap_untrusted: bool = True,
    ) -> tuple[dict[str, Any], str]:
        envelope = execute_tool(name, raw_args, self.context, allowed_specs=self.specs)
        verbosity = self.profile.error_verbosity if self.profile is not None else "detailed"
        observation = format_tool_observation(
            name or "<unknown>",
            envelope,
            error_verbosity=verbosity,
            wrap_untrusted=wrap_untrusted,
        )
        return envelope, observation

    def execute_response(
        self,
        raw_output: Any,
        *,
        wrap_untrusted: bool = True,
    ) -> list[tuple[ParsedToolCall, dict[str, Any], str]]:
        calls = self.adapter.parse_response(raw_output)
        verbosity = self.profile.error_verbosity if self.profile is not None else "detailed"
        results: list[tuple[ParsedToolCall, dict[str, Any], str]] = []
        for call in calls:
            envelope, observation = self.adapter.execute_and_format(
                call,
                self.context,
                allowed_specs=self.specs,
                wrap_untrusted=wrap_untrusted,
                error_verbosity=verbosity,
            )
            results.append((call, envelope, observation))
        return results

    def spawn_worker_binding(
        self,
        packet: Mapping[str, Any],
        *,
        worker_profile: ToolProfile | None = None,
        max_read_lines: int = 180,
    ) -> ToolBinding:
        """Bind exact canonical target files; raise ValueError for invalid targets before spawn."""
        if self.role != "orchestrator":
            raise ValueError("Only orchestrator bindings may spawn workers.")
        allow_delete = packet.get("allow_delete", False)
        if not isinstance(allow_delete, bool):
            raise ValueError("packet['allow_delete'] must be a boolean.")
        targets = _resolve_worker_targets(packet.get("target_files"), self.context)
        worker_ctx = replace(
            self.context,
            allowed_paths=tuple(targets.values()),
            max_read_lines=min(self.context.max_read_lines, max(1, int(max_read_lines))),
            error_verbosity=(
                worker_profile.error_verbosity
                if worker_profile is not None
                else self.context.error_verbosity
            ),
            allowed_commands=(),
            plan_store=None,
            worker_dispatcher=None,
            user_prompter=None,
        )
        binding = create_tool_binding(
            "coder_worker",
            context=worker_ctx,
            profile=worker_profile,
            allow_delete=allow_delete,
        )
        return replace(binding, specs=tuple(_fence_worker_spec(spec, targets) for spec in binding.specs))


def create_tool_binding(
    role: str,
    *,
    context: ToolContext,
    profile: ToolProfile | None = None,
    protocol: Literal["native", "grammar_json", "xml_tags"] | None = None,
    allow_delete: bool = False,
    include_run_command: bool = False,
    omit_names: Sequence[str] = (),
    extra_specs: Sequence[ToolSpec] = (),
) -> ToolBinding:
    """Assemble a static spawn-time binding.

    ``omit_names`` hides tools by exact name (for example ``ask_user`` in headless mode).
    ``extra_specs`` registers orchestrator-only extensions without overriding core tools.
    Dispatch, enabled command verification, explicit worker deletion, and remaining
    extensions take priority over optional tools within the final profile cap.
    An incompatible configuration raises ``ValueError`` before the binding is used.
    """
    from .protocol import ToolProtocolAdapter

    specs = build_profile_tools(
        role,
        allow_delete=allow_delete,
        include_run_command=include_run_command,
        model_profile=profile,
        omit_names=omit_names,
        extra_specs=extra_specs,
    )
    effective_protocol = protocol or (profile.tool_protocol if profile is not None else "native")
    adapter = ToolProtocolAdapter(effective_protocol)
    return ToolBinding(
        role=role,
        specs=specs,
        context=context,
        adapter=adapter,
        profile=profile,
    )
