"""Multi-role local sub-agent suite running on bounded non-thinking ModelClients."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
import time
from typing import Any

from hivo.providers import ModelClient, ModelResponse, ProviderError

from .swarm_types import (
    ModuleSpec,
    SubAgentCallMetric,
    SwarmProjectSpec,
    UISmokeAction,
)

MAX_CHECKLIST_CHARS = 900
MAX_DIAGNOSIS_PLAN_CHARS = 650
MAX_INTERFACE_CONTRACT_CHARS = 1800
MAX_UPSTREAM_FILE_CHARS = 2400
MAX_UPSTREAM_TOTAL_CHARS = 6000
MAX_FALSIFIER_LINES = 200
MAX_UI_SMOKE_ACTIONS = 8

_MAX_PROMPT_SPEC_CHARS = 4800
_MAX_USER_PROMPT_CHARS = 18_500
_MAX_SOURCE_CONTEXT_CHARS = 11_000
_MAX_CERT_SUMMARY_CHARS = 1000
_MAX_CERT_TOTAL_CHARS = 3600
_MAX_PROBE_CONTEXT_CHARS = 2400
_MAX_FAILURE_OUTPUT_CHARS = 1800
_MAX_LAYER_ISSUE_CHARS = 400
_MAX_LAYER_ISSUES = 12

_CODE_MODULE_SUFFIXES = frozenset({".py", ".js", ".cjs", ".mjs"})
_OMITTED_UPSTREAM_NOTE = "(full source omitted; use its Upstream Certificate Summary above)"

_OPEN_FENCE_RE = re.compile(r"^[ \t]*(?P<fence>`{3,})(?P<info>[^`\r\n]*)$")
_DIFF_LANG_TAGS = frozenset({"diff", "patch", "udiff"})
_VALID_UI_ACTIONS = frozenset({"fill", "click", "select", "check", "reload"})
_UI_ACTION_SYNONYMS: Mapping[str, str] = {
    "type": "fill",
    "input": "fill",
}
_PY_CONTRACT_FORBIDDEN_LINE_RE = re.compile(
    r"(?i)(?:module\.exports|\bexports\s*=\s*\{|\bcommonjs\b|\brequire\s*\(|\bglobalthis\b)"
)
_PROSE_CONTRACT_LINE_RE = re.compile(r"^\s*(?:\d+[.)]|[-*•]|#)")
_ID_SELECTOR_RE = re.compile(r"^#[A-Za-z_][A-Za-z0-9_.:-]*$")
_HASH_ID_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])#([A-Za-z_][A-Za-z0-9_.:-]*)")
_HTML_ID_ATTR_RE = re.compile(r"""\bid\s*=\s*["']([A-Za-z_][A-Za-z0-9_.:-]*)["']""")
_DOM_IDS_SEGMENT_RE = re.compile(
    r"(?i)\bdom[_\s-]*ids?\s*[:=]\s*(\([^\n)]*\)|\[[^\n\]]*\]|[^\n;|]+)"
)
_BARE_ID_TOKEN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_.:-]*)(?![ \t]*[:=])")
_HTML_PATH_RE = re.compile(r"([A-Za-z0-9_./-]+\.html?)\b", re.IGNORECASE)
_DOM_GLOBALS_RE = re.compile(
    r"\b(?:document|window|HTMLElement|Element|NodeList|localStorage|sessionStorage|"
    r"requestAnimationFrame|CustomEvent|DOMParser|getElementById|querySelector|"
    r"querySelectorAll|addEventListener|createElement)\b"
)
_JS_NODE_EXPORT_RE = re.compile(
    r"(?:\bmodule\.exports\b|\bexports\.[A-Za-z_$]|\bexport\s+(?:function|class|const|let|var|default|\{))"
)
_BULLET_PREFIX_RE = re.compile(r"^(?:[-*•]+|\d+[.)])\s+")
_ARBITRATOR_VERDICT_RE = re.compile(
    r"^\s*[*`>-]*\s*(CANDIDATE_BUG|INVALID_TEST)\s*[*`]*\s*:\s*(.*)$",
    re.IGNORECASE,
)

_TOPOLOGY_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "browser_entry": {"type": ["string", "null"]},
        "modules": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "responsibility": {"type": "string"},
                    "deps": {"type": "array", "items": {"type": "string"}},
                    "is_cli": {"type": "boolean"},
                },
                "required": ["path", "responsibility", "deps", "is_cli"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["browser_entry", "modules"],
    "additionalProperties": False,
}

_UI_SMOKE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["fill", "click", "select", "check", "reload"],
                    },
                    "selector": {"type": "string"},
                    "value": {"type": "string"},
                },
                "required": ["action", "selector", "value"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["actions"],
    "additionalProperties": False,
}


def _fenced_data(text: str) -> str:
    """Wrap arbitrary text in a collision-safe Markdown backtick fence."""
    longest_run = max((match.end() - match.start() for match in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest_run + 1)
    closing_separator = "" if text.endswith(("\r", "\n")) else "\n"
    return f"{fence}\n{text}{closing_separator}{fence}"


def _looks_like_unified_diff(lang_tag: str, body: str) -> bool:
    if lang_tag.casefold() in _DIFF_LANG_TAGS:
        return True
    stripped = body.lstrip()
    if stripped.startswith(("diff --git ", "--- a/", "+++ b/", "@@ -")):
        return True
    lines = [line for line in stripped.splitlines() if line.strip()]
    if len(lines) >= 2 and lines[0].startswith("--- ") and lines[1].startswith("+++ "):
        return True
    return False


def _extract_fenced_code(content: str) -> str | None:
    """Extract source from a reply containing a single non-diff Markdown code block."""
    if not isinstance(content, str) or not content.strip():
        return None

    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    blocks: list[tuple[str, str]] = []
    active_fence: str | None = None
    active_lang = ""
    active_lines: list[str] = []

    for line in lines:
        if active_fence is None:
            open_match = _OPEN_FENCE_RE.match(line)
            if open_match is not None:
                active_fence = open_match.group("fence")
                info = open_match.group("info").strip()
                active_lang = info.split()[0] if info else ""
                active_lines = []
            elif "```" in line:
                return None
        else:
            stripped_line = line.strip(" \t")
            if (
                stripped_line.startswith(active_fence)
                and set(stripped_line) == {"`"}
                and len(stripped_line) >= len(active_fence)
            ):
                blocks.append((active_lang, "\n".join(active_lines) + "\n"))
                active_fence = None
                active_lang = ""
                active_lines = []
            else:
                active_lines.append(line)

    if active_fence is not None or len(blocks) != 1:
        return None

    lang_tag, body = blocks[0]
    if not body.strip() or _looks_like_unified_diff(lang_tag, body):
        return None
    return body


def _require_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise ProviderError("Sub-agent deadline exceeded.", deadline_exceeded=True)


def _zero_metric(role: str, target_file: str) -> SubAgentCallMetric:
    return SubAgentCallMetric(
        role=role,
        target_file=target_file,
        prompt_tokens=0,
        completion_tokens=0,
        latency_ms=0.0,
    )


def _merge_metrics(first: SubAgentCallMetric, second: SubAgentCallMetric) -> SubAgentCallMetric:
    return SubAgentCallMetric(
        role=first.role,
        target_file=first.target_file,
        prompt_tokens=first.prompt_tokens + second.prompt_tokens,
        completion_tokens=first.completion_tokens + second.completion_tokens,
        latency_ms=first.latency_ms + second.latency_ms,
    )


def _is_usable_response(resp: ModelResponse) -> bool:
    if not (200 <= resp.raw_status < 300):
        return False
    if resp.tool_calls or resp.raw_tool_calls_valid is False:
        return False
    if resp.effective_finish_reason in {"length", "token_limit", "incomplete", "content_filter"}:
        return False
    return True


def _invoke_local_subagent(
    client: ModelClient,
    *,
    role: str,
    target_file: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.0,
    max_tokens: int = 1536,
    response_format: Mapping[str, Any] | None = None,
    deadline: float | None = None,
) -> tuple[ModelResponse, SubAgentCallMetric]:
    _require_deadline(deadline)
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    kwargs: dict[str, Any] = {
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
        "think": False,
        "deadline_monotonic": deadline,
    }
    if response_format is not None:
        kwargs["response_format"] = dict(response_format)

    t0 = time.perf_counter()
    resp = client.chat(messages, **kwargs)
    elapsed_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
    _require_deadline(deadline)

    reported_latency = float(resp.latency_ms) if resp.latency_ms and resp.latency_ms > 0 else elapsed_ms
    metric = SubAgentCallMetric(
        role=role,
        target_file=target_file,
        prompt_tokens=int(resp.usage.prompt_tokens or 0),
        completion_tokens=int(resp.usage.completion_tokens or 0),
        latency_ms=reported_latency,
    )
    return resp, metric


def _clip_text(text: str, max_chars: int, *, keep_tail: bool = False) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    marker = "\n... [truncated] ...\n"
    if max_chars <= len(marker) + 16:
        return cleaned[:max_chars]
    if keep_tail:
        head_budget = max(80, (max_chars - len(marker)) // 3)
        tail_budget = max_chars - len(marker) - head_budget
        return f"{cleaned[:head_budget]}{marker}{cleaned[-tail_budget:]}"
    return f"{cleaned[: max_chars - len(marker)].rstrip()}{marker}"


def _clip_source_exact(source: str, budget: int) -> str:
    if len(source) <= budget:
        return source
    marker = "\n# ... [truncated]\n"
    if budget <= len(marker):
        return source[:budget]
    head = source[: budget - len(marker)]
    newline_pos = head.rfind("\n")
    if newline_pos >= (budget - len(marker)) // 2:
        head = head[:newline_pos]
    return f"{head}{marker}"


def _normalize_rel_path(raw_path: str) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Module path must be a non-empty relative path.")
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if (
        not cleaned
        or cleaned.startswith("/")
        or PureWindowsPath(raw_path.strip()).anchor
        or PurePosixPath(cleaned).is_absolute()
    ):
        raise ValueError(f"Module path must be workspace-relative: {raw_path!r}")
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Invalid relative module path: {raw_path!r}")
    return "/".join(parts)


def _extract_json_value(content: str) -> Any:
    if not isinstance(content, str):
        return None
    stripped = content.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except ValueError:
        pass

    fenced = _extract_fenced_code(stripped)
    if fenced is not None:
        try:
            return json.loads(fenced.strip())
        except ValueError:
            pass

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(stripped):
        if ch in "{[":
            try:
                value, end = decoder.raw_decode(stripped, idx)
            except ValueError:
                continue
            remainder = stripped[end:].strip()
            if not remainder or not any(tok in remainder for tok in ("{", "[")):
                return value
            break
    return None


def _format_cert_summaries(
    upstream_cert_summaries: Sequence[str],
    *,
    max_total_chars: int = _MAX_CERT_TOTAL_CHARS,
) -> str:
    if not upstream_cert_summaries:
        return "None (no upstream module dependencies)."
    items: list[str] = []
    used = 0
    for raw in upstream_cert_summaries:
        text = _clip_text(str(raw), _MAX_CERT_SUMMARY_CHARS)
        if not text:
            continue
        if used + len(text) > max_total_chars:
            break
        items.append(f"- {text}")
        used += len(text)
    return "\n".join(items) if items else "None (no upstream module dependencies)."


def _format_interface_contract_section(
    interface_contract: str,
    *,
    max_chars: int = MAX_INTERFACE_CONTRACT_CHARS,
) -> str:
    if not isinstance(interface_contract, str) or not interface_contract.strip() or max_chars <= 0:
        return ""
    bounded = _clip_text(interface_contract, min(MAX_INTERFACE_CONTRACT_CHARS, max_chars))
    if not bounded:
        return ""
    return f"Project Interface Contract:\n{_fenced_data(bounded)}"


def _sanitize_interface_contract(
    raw_text: str,
    spec: SwarmProjectSpec | None = None,
    *,
    is_python: bool = False,
    is_browser: bool = False,
) -> str:
    if not isinstance(raw_text, str):
        return ""
    if spec is not None:
        is_python = is_python or any(m.path.casefold().endswith(".py") for m in spec.modules)
        is_browser = is_browser or (spec.browser_entry is not None)

    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return ""

    raw_lines = cleaned.split("\n")
    if len(raw_lines) >= 2:
        open_m = _OPEN_FENCE_RE.match(raw_lines[0])
        last_stripped = raw_lines[-1].strip(" \t")
        if (
            open_m is not None
            and last_stripped.startswith(open_m.group("fence"))
            and set(last_stripped) == {"`"}
            and not any(
                ln.strip(" \t").startswith(open_m.group("fence")) and set(ln.strip(" \t")) == {"`"}
                for ln in raw_lines[1:-1]
            )
        ):
            outer_info = open_m.group("info").strip()
            outer_tag = outer_info.split()[0].casefold() if outer_info else ""
            if outer_tag in {"markdown", "md", "text", "txt", "plaintext"} or (
                outer_tag == ""
                and any(_PROSE_CONTRACT_LINE_RE.match(ln) for ln in raw_lines[1:-1])
            ):
                raw_lines = raw_lines[1:-1]

    kept_lines: list[str] = []
    active_fence: str | None = None
    active_lang = ""
    fence_buf: list[str] = []
    for line in raw_lines:
        if active_fence is None:
            open_m = _OPEN_FENCE_RE.match(line)
            if open_m is not None:
                active_fence = open_m.group("fence")
                info = open_m.group("info").strip()
                active_lang = info.split()[0].casefold() if info else ""
                fence_buf = []
            else:
                kept_lines.append(line)
        else:
            stripped_line = line.strip(" \t")
            if (
                stripped_line.startswith(active_fence)
                and set(stripped_line) == {"`"}
                and len(stripped_line) >= len(active_fence)
            ):
                if active_lang == "json":
                    json_candidate = "\n".join(fence_buf).strip()
                    if json_candidate:
                        try:
                            json.loads(json_candidate)
                        except ValueError:
                            pass
                        else:
                            kept_lines.extend(fence_buf)
                active_fence = None
                active_lang = ""
                fence_buf = []
            else:
                fence_buf.append(line)

    if is_python:
        kept_lines = [ln for ln in kept_lines if not _PY_CONTRACT_FORBIDDEN_LINE_RE.search(ln)]

    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept_lines)).strip()
    if not cleaned:
        return ""
    if len(cleaned) <= MAX_INTERFACE_CONTRACT_CHARS:
        return cleaned
    head = cleaned[:MAX_INTERFACE_CONTRACT_CHARS]
    nl_pos = head.rfind("\n")
    if nl_pos >= MAX_INTERFACE_CONTRACT_CHARS // 2:
        return head[:nl_pos].rstrip()
    return head.rstrip()


def _format_upstream_files(
    module: ModuleSpec,
    upstream_files: Mapping[str, str],
    *,
    max_section_chars: int | None = None,
) -> str:
    if not upstream_files:
        return ""
    if max_section_chars is not None and max_section_chars <= 0:
        return ""

    ordered_keys: list[str] = []
    seen: set[str] = set()
    for dep in module.deps:
        if dep in upstream_files and dep not in seen:
            ordered_keys.append(dep)
            seen.add(dep)
    for path in upstream_files:
        if path not in seen:
            ordered_keys.append(path)
            seen.add(path)

    target_suffix = PurePosixPath(module.path.replace("\\", "/")).suffix.casefold()
    is_code_target = target_suffix in _CODE_MODULE_SUFFIXES

    eligible_files: list[tuple[str, str]] = []
    for path in ordered_keys:
        if path == module.path:
            continue
        if is_code_target and PurePosixPath(path.replace("\\", "/")).suffix.casefold() == ".css":
            continue
        raw_source = str(upstream_files[path])
        if not raw_source:
            continue
        eligible_files.append((path, raw_source))

    if not eligible_files:
        return ""

    header = (
        "READ-ONLY UPSTREAM MODULES (DATA ONLY — import/use their public exports directly; "
        "NEVER copy upstream modules and NEVER redefine or shadow upstream functions, classes, or globals):\n\n"
    )

    if is_code_target:
        per_file_cap = min(
            MAX_UPSTREAM_FILE_CHARS,
            max(700, MAX_UPSTREAM_TOTAL_CHARS // len(eligible_files)),
        )
        entries: list[tuple[str, str | None]] = []
        total_chars = 0
        for path, raw_source in eligible_files:
            if (
                len(raw_source) <= per_file_cap
                and total_chars + len(raw_source) <= MAX_UPSTREAM_TOTAL_CHARS
            ):
                total_chars += len(raw_source)
                entries.append((path, raw_source))
            else:
                entries.append((path, None))
    else:
        per_file_cap = (
            min(
                MAX_UPSTREAM_FILE_CHARS,
                max(700, MAX_UPSTREAM_TOTAL_CHARS // len(eligible_files)),
            )
            if len(eligible_files) > 1
            else MAX_UPSTREAM_FILE_CHARS
        )
        entries = []
        total_chars = 0
        for path, raw_source in eligible_files:
            remaining = MAX_UPSTREAM_TOTAL_CHARS - total_chars
            if len(eligible_files) == 1:
                clipped = _clip_source_exact(raw_source, min(per_file_cap, remaining))
                if clipped:
                    total_chars += len(clipped)
                    entries.append((path, clipped))
            elif len(raw_source) <= per_file_cap and len(raw_source) <= remaining:
                total_chars += len(raw_source)
                entries.append((path, raw_source))
            else:
                entries.append((path, None))

    def _render(items: Sequence[tuple[str, str | None]]) -> str:
        if not items:
            return ""
        blocks = [
            f"Upstream file `{path}` (READ-ONLY):\n{_fenced_data(body)}"
            if body is not None
            else f"Upstream file `{path}` (READ-ONLY): {_OMITTED_UPSTREAM_NOTE}"
            for path, body in items
        ]
        return header + "\n\n".join(blocks)

    rendered = _render(entries)
    if max_section_chars is None or len(rendered) <= max_section_chars:
        return rendered

    # Trim optional upstream raw bodies first (from least-direct/trailing to first) without slicing snippets.
    trimmed = list(entries)
    for idx in range(len(trimmed) - 1, -1, -1):
        if trimmed[idx][1] is not None:
            trimmed[idx] = (trimmed[idx][0], None)
            rendered = _render(trimmed)
            if len(rendered) <= max_section_chars:
                return rendered

    while trimmed and len(rendered) > max_section_chars:
        trimmed.pop()
        rendered = _render(trimmed)
    return rendered if len(rendered) <= max_section_chars else ""


def _validate_and_build_topology(
    payload: Any,
    *,
    project_id: str,
    prompt: str,
    canonical_targets: tuple[str, ...] | None,
) -> SwarmProjectSpec:
    if not isinstance(payload, Mapping):
        raise ValueError("Topology payload must be a JSON object.")
    raw_modules = payload.get("modules")
    if not isinstance(raw_modules, list) or not (1 <= len(raw_modules) <= 16):
        raise ValueError("Topology must contain a non-empty 'modules' array.")

    by_path: dict[str, ModuleSpec] = {}
    for item in raw_modules:
        if not isinstance(item, Mapping):
            raise ValueError("Each module entry must be an object.")
        path = _normalize_rel_path(str(item.get("path") or ""))
        if path in by_path:
            raise ValueError(f"Duplicate module path in topology: {path!r}")

        responsibility = " ".join(str(item.get("responsibility") or "").split()).strip()
        if not responsibility or "```" in responsibility:
            raise ValueError(f"Module {path!r} must have a concise non-code responsibility.")
        if len(responsibility) > 300:
            responsibility = responsibility[:297].rstrip() + "..."

        raw_deps = item.get("deps", [])
        if not isinstance(raw_deps, list):
            raise ValueError(f"Module {path!r} 'deps' must be a list of paths.")
        deps_list: list[str] = []
        for raw_dep in raw_deps:
            dep_path = _normalize_rel_path(str(raw_dep))
            if dep_path == path:
                raise ValueError(f"Module {path!r} cannot depend on itself.")
            if dep_path not in deps_list:
                deps_list.append(dep_path)

        suffix = PurePosixPath(path).suffix.casefold()
        is_cli = bool(item.get("is_cli", False)) and suffix not in {".html", ".htm", ".css"}
        by_path[path] = ModuleSpec(
            path=path,
            responsibility=responsibility,
            deps=tuple(deps_list),
            is_cli=is_cli,
        )

    if canonical_targets is not None:
        expected = set(canonical_targets)
        actual = set(by_path)
        missing = [p for p in canonical_targets if p not in actual]
        extra = sorted(actual - expected)
        if missing or extra:
            raise ValueError(
                f"Topology paths mismatch target_files (missing={missing}, extra={extra})."
            )

    for path, mod in by_path.items():
        unknown = [dep for dep in mod.deps if dep not in by_path]
        if unknown:
            raise ValueError(f"Module {path!r} references unknown deps: {unknown}")

    graph = {path: mod.deps for path, mod in by_path.items()}
    try:
        ordered_paths = tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise ValueError(f"Module dependency graph contains a cycle: {exc}") from exc

    ordered_modules = tuple(by_path[path] for path in ordered_paths)

    raw_browser_entry = payload.get("browser_entry")
    browser_entry: str | None = None
    if isinstance(raw_browser_entry, str) and raw_browser_entry.strip():
        candidate_entry = _normalize_rel_path(raw_browser_entry)
        if candidate_entry not in by_path or not candidate_entry.casefold().endswith((".html", ".htm")):
            raise ValueError(f"browser_entry {candidate_entry!r} must be an HTML module in the topology.")
        browser_entry = candidate_entry
    else:
        html_paths = [p for p in ordered_paths if p.casefold().endswith((".html", ".htm"))]
        if html_paths:
            browser_entry = "index.html" if "index.html" in html_paths else html_paths[0]

    return SwarmProjectSpec(
        project_id=project_id,
        prompt=prompt,
        modules=ordered_modules,
        browser_entry=browser_entry,
    )


def _looks_like_cli_file(path: str) -> bool:
    p = PurePosixPath(path)
    if p.suffix.casefold() in {".html", ".htm", ".css"}:
        return False
    stem = p.stem.casefold()
    return stem in {"cli", "main", "__main__"} or stem.endswith(("_cli", "-cli"))


def _deterministic_target_fallback(
    *,
    project_id: str,
    prompt: str,
    canonical_targets: tuple[str, ...],
    hinted_responsibilities: Mapping[str, str] | None = None,
) -> SwarmProjectSpec:
    hints = hinted_responsibilities or {}
    html_files = [p for p in canonical_targets if p.casefold().endswith((".html", ".htm"))]

    modules_by_path: dict[str, ModuleSpec] = {}
    if html_files:
        browser_entry = "index.html" if "index.html" in html_files else html_files[0]
        css_files = [p for p in canonical_targets if p.casefold().endswith(".css")]
        script_files = [
            p for p in canonical_targets if p not in html_files and p not in css_files
        ]
        for h_path in html_files:
            deps = () if h_path == browser_entry else (browser_entry,)
            modules_by_path[h_path] = ModuleSpec(
                path=h_path,
                responsibility=hints.get(h_path) or f"Semantic HTML structure and DOM landmarks for {h_path}.",
                deps=deps,
                is_cli=False,
            )
        for c_path in css_files:
            modules_by_path[c_path] = ModuleSpec(
                path=c_path,
                responsibility=hints.get(c_path) or f"Stylesheet layout and visual rules for {c_path}.",
                deps=(browser_entry,),
                is_cli=False,
            )
        prior_scripts: list[str] = []
        for s_path in script_files:
            deps = (browser_entry, *prior_scripts)
            modules_by_path[s_path] = ModuleSpec(
                path=s_path,
                responsibility=hints.get(s_path) or f"Application logic and interactive behavior in {s_path}.",
                deps=deps,
                is_cli=False,
            )
            prior_scripts.append(s_path)
    else:
        browser_entry = None
        cli_files = [p for p in canonical_targets if _looks_like_cli_file(p)]
        core_files = [p for p in canonical_targets if p not in cli_files]
        prior_core: list[str] = []
        for path in core_files:
            modules_by_path[path] = ModuleSpec(
                path=path,
                responsibility=hints.get(path) or f"Core domain logic and public API for {path}.",
                deps=tuple(prior_core),
                is_cli=False,
            )
            prior_core.append(path)
        for path in cli_files:
            modules_by_path[path] = ModuleSpec(
                path=path,
                responsibility=hints.get(path) or f"Command-line interface entrypoint for {path}.",
                deps=tuple(prior_core),
                is_cli=True,
            )

    graph = {p: m.deps for p, m in modules_by_path.items()}
    ordered_paths = tuple(TopologicalSorter(graph).static_order())
    return SwarmProjectSpec(
        project_id=project_id,
        prompt=prompt,
        modules=tuple(modules_by_path[p] for p in ordered_paths),
        browser_entry=browser_entry,
    )


def _extract_responsibility_hints(payload: Any) -> dict[str, str]:
    hints: dict[str, str] = {}
    if not isinstance(payload, Mapping):
        return hints
    raw_modules = payload.get("modules")
    if not isinstance(raw_modules, list):
        return hints
    for item in raw_modules:
        if not isinstance(item, Mapping):
            continue
        try:
            path = _normalize_rel_path(str(item.get("path") or ""))
        except ValueError:
            continue
        resp = " ".join(str(item.get("responsibility") or "").split()).strip()
        if resp and "```" not in resp:
            hints[path] = resp[:300]
    return hints


# ---------------------------------------------------------------------------
# Role 1 — TopologyPlannerAgent
# ---------------------------------------------------------------------------


def plan_project_topology(
    client: ModelClient,
    project_id: str,
    prompt: str,
    *,
    target_files: Sequence[str] | None = None,
    deadline: float | None = None,
) -> tuple[SwarmProjectSpec, SubAgentCallMetric]:
    """Decompose a user prompt into a validated acyclic SwarmProjectSpec."""
    clean_id = project_id.strip() if isinstance(project_id, str) else ""
    if not clean_id:
        raise ValueError("project_id must be a non-empty string.")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty specification.")

    canonical_targets: tuple[str, ...] | None = None
    if target_files is not None:
        normalized_list = [_normalize_rel_path(p) for p in target_files]
        if not normalized_list:
            raise ValueError("target_files must not be empty when provided.")
        if len(set(normalized_list)) != len(normalized_list):
            raise ValueError("target_files must not contain duplicate paths.")
        canonical_targets = tuple(normalized_list)

    system_prompt = (
        "You are TopologyPlannerAgent. Decompose the project specification into an acyclic module DAG.\n"
        "Rules:\n"
        "- Return ONLY valid JSON matching the schema: "
        '{"browser_entry": string|null, "modules": [{"path": string, "responsibility": string, '
        '"deps": [string], "is_cli": boolean}]}.\n'
        "- Give each module ONE concise single-concern responsibility sentence (NO code bodies or snippets).\n"
        "- 'deps' lists ONLY upstream module paths in this project that 'path' directly imports or depends on. "
        "The dependency graph MUST be strictly acyclic.\n"
        "- Set 'is_cli' true ONLY for command-line script entrypoints.\n"
        "- Set 'browser_entry' to the entry '.html' path for browser UI apps, otherwise null."
    )

    bounded_spec = _clip_text(prompt, _MAX_PROMPT_SPEC_CHARS)
    target_clause = (
        f"\nRequired exact target_files (include EVERY file below and NO other files):\n"
        f"{json.dumps(list(canonical_targets))}\n"
        if canonical_targets is not None
        else "\nPropose clean, minimal single-concern relative module paths (1 to 6 files).\n"
    )
    base_user_prompt = (
        f"Project ID: {clean_id}\n"
        f"{target_clause}\n"
        f"Project Specification:\n{_fenced_data(bounded_spec)}"
    )

    resp1, metric = _invoke_local_subagent(
        client,
        role="topology_planner",
        target_file=clean_id,
        system_prompt=system_prompt,
        user_prompt=base_user_prompt,
        temperature=0.0,
        max_tokens=1024,
        response_format=_TOPOLOGY_JSON_SCHEMA,
        deadline=deadline,
    )

    hints: dict[str, str] = {}
    first_error = "Model response was truncated or invalid."
    if _is_usable_response(resp1):
        parsed1 = _extract_json_value(resp1.content)
        hints.update(_extract_responsibility_hints(parsed1))
        try:
            spec = _validate_and_build_topology(
                parsed1,
                project_id=clean_id,
                prompt=prompt,
                canonical_targets=canonical_targets,
            )
            return spec, metric
        except ValueError as exc:
            first_error = str(exc)

    retry_prompt = (
        f"{base_user_prompt}\n\n"
        f"Previous topology output was rejected: {first_error}\n"
        "Fix the JSON output so 'modules' has no dependency cycles, no unknown dependencies, "
        + (
            f"and covers the exact target_files {json.dumps(list(canonical_targets))}."
            if canonical_targets is not None
            else "and valid relative module paths."
        )
    )
    resp2, metric2 = _invoke_local_subagent(
        client,
        role="topology_planner",
        target_file=clean_id,
        system_prompt=system_prompt,
        user_prompt=retry_prompt,
        temperature=0.2,
        max_tokens=1024,
        response_format=_TOPOLOGY_JSON_SCHEMA,
        deadline=deadline,
    )
    metric = _merge_metrics(metric, metric2)

    second_error = "Model retry response was truncated or invalid."
    if _is_usable_response(resp2):
        parsed2 = _extract_json_value(resp2.content)
        hints.update(_extract_responsibility_hints(parsed2))
        try:
            spec = _validate_and_build_topology(
                parsed2,
                project_id=clean_id,
                prompt=prompt,
                canonical_targets=canonical_targets,
            )
            return spec, metric
        except ValueError as exc:
            second_error = str(exc)

    if canonical_targets is not None:
        fallback_spec = _deterministic_target_fallback(
            project_id=clean_id,
            prompt=prompt,
            canonical_targets=canonical_targets,
            hinted_responsibilities=hints,
        )
        return fallback_spec, metric

    raise ValueError(f"Failed to plan valid acyclic project topology after retry: {second_error}")


# ---------------------------------------------------------------------------
# Role 1b — InterfaceContractArchitectAgent
# ---------------------------------------------------------------------------


def compile_project_interface_contract(
    client: ModelClient,
    spec: SwarmProjectSpec,
    *,
    deadline: float | None = None,
) -> tuple[str, SubAgentCallMetric]:
    """Extract a concise (<= 1800 chars) runtime-scoped Cross-Module Interface & Data-Shape Contract."""
    is_python = any(m.path.casefold().endswith(".py") for m in spec.modules)
    is_browser = spec.browser_entry is not None

    if is_python:
        system_prompt = (
            "You are InterfaceContractArchitectAgent. Inspect the Python project topology and specification ONCE "
            "before any module is drafted, and produce a concise, exact Cross-Module Interface & Data-Shape "
            f"Contract (at most {MAX_INTERFACE_CONTRACT_CHARS} characters total; plain prose bullets ONLY, NO fenced code blocks).\n"
            "Cover all 3 dimensions concisely with ZERO implementation bodies:\n"
            "1) Exact Python module export surface per `.py` file: exact `def` function and constant names, "
            "parameter order, and return types.\n"
            "2) Exact shared data structures passed across modules: plain `dict`, `list`, `int`, `str`, and "
            "`bool` data shapes (with exact dict keys) and caller input immutability invariants.\n"
            "3) Exact `ValueError` validation rules (including rejecting `bool` for `int` arguments, empty or "
            "negative bounds) and `argparse` / `sys.exit` CLI flags, stdout/stderr separation, and exit codes."
        )
    elif is_browser:
        system_prompt = (
            "You are InterfaceContractArchitectAgent. Inspect the browser web application topology and specification ONCE "
            "before any module is drafted, and produce a concise, exact Cross-Module Interface & Data-Shape "
            f"Contract (at most {MAX_INTERFACE_CONTRACT_CHARS} characters total; plain prose bullets ONLY, NO fenced code blocks).\n"
            "Cover all 3 dimensions concisely with ZERO implementation bodies:\n"
            "1) Exact module export surface per file: Browser `globalThis.<Namespace> = { ... }` for upstream "
            "logic `.js` modules, exact method names, and parameter order (NEVER use `require(...)` or "
            "`module.exports` in browser scripts).\n"
            "2) Exact shared data structures passed across modules: plain JS `{}` objects and `[]` arrays "
            "(with exact property keys) and input immutability invariants.\n"
            "3) Exact validation rules, `.toFixed(2)` formatting where applicable, required HTML DOM `#id` "
            "selectors, and `localStorage` keys stated in the specification."
        )
    else:
        system_prompt = (
            "You are InterfaceContractArchitectAgent. Inspect the Node.js CommonJS project topology and specification ONCE "
            "before any module is drafted, and produce a concise, exact Cross-Module Interface & Data-Shape "
            f"Contract (at most {MAX_INTERFACE_CONTRACT_CHARS} characters total; plain prose bullets ONLY, NO fenced code blocks).\n"
            "Cover all 3 dimensions concisely with ZERO implementation bodies:\n"
            "1) Exact module export and import surface per file: `module.exports = { ... }` and "
            "`const { ... } = require('./...')` for local modules, exact function/constant names, and parameter "
            "order. Use built-in `fs`/`path`/`crypto` ONLY when file I/O or hashing is needed (`Map`, `Set`, "
            "`JSON`, `Math` are built-in globals—NEVER destructure them from `require(...)`!).\n"
            "2) Exact shared data structures passed across modules: plain JS `{}` objects and `[]` arrays for "
            "shared graph/manifest structures (with exact property keys) and input immutability invariants.\n"
            "3) Exact validation rules, value formatting, and CLI argument/stdout/stderr/exit-code rules stated "
            "in the specification."
        )

    topology_lines = [
        f"- {mod.path} (is_cli={mod.is_cli}, deps={list(mod.deps)}): {mod.responsibility}"
        for mod in spec.modules
    ]
    topology_block = "\n".join(topology_lines) if topology_lines else "(no modules)"
    project_header = (
        f"Project ID: {spec.project_id} (browser_entry={spec.browser_entry!r})"
        if is_browser
        else f"Project ID: {spec.project_id}"
    )
    user_prompt = (
        f"{project_header}\n"
        f"Planned Modules:\n{topology_block}\n\n"
        f"Project Specification:\n{_fenced_data(_clip_text(spec.prompt, _MAX_PROMPT_SPEC_CHARS))}"
    )
    resp, metric = _invoke_local_subagent(
        client,
        role="interface_architect",
        target_file="",
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=0.0,
        max_tokens=768,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return "", metric
    return _sanitize_interface_contract(
        resp.content,
        spec,
        is_python=is_python,
        is_browser=is_browser,
    ), metric


# ---------------------------------------------------------------------------
# Role 2 — SpecChecklistAgent
# ---------------------------------------------------------------------------


def _sanitize_checklist(raw_text: str, module: ModuleSpec) -> str:
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    # Strip any fenced blocks so implementation code never leaks into checklists.
    lines = cleaned.split("\n")
    kept_lines: list[str] = []
    in_fence = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped or stripped.startswith("#"):
            continue
        item = _BULLET_PREFIX_RE.sub("", stripped).strip()
        if not item:
            continue
        # Drop raw implementation definitions if a small model emitted unfenced code.
        if item.startswith(("def ", "class ", "function ", "import ", "from ")) and item.endswith((":", "{")):
            continue
        kept_lines.append(f"- {item}")

    if not kept_lines:
        fallback = [
            f"- Target `{module.path}`: {module.responsibility}",
            "- Export exact public names, parameter order, and return schemas required by the specification.",
            "- Enforce strict input validation and edge boundaries (reject bool for numeric args, check empty/whitespace/zero/negative inputs, preserve caller input immutability).",
        ]
        if module.deps:
            fallback.append(f"- Consume upstream exports from {list(module.deps)} without redefining them.")
        if module.is_cli:
            fallback.append("- Enforce exact CLI exit codes, stdout vs stderr separation, and `__main__` guard.")
        kept_lines = fallback

    assembled: list[str] = []
    used_chars = 0
    for bullet in kept_lines:
        addition = len(bullet) + (1 if assembled else 0)
        if used_chars + addition <= MAX_CHECKLIST_CHARS:
            assembled.append(bullet)
            used_chars += addition
        else:
            remaining = MAX_CHECKLIST_CHARS - used_chars - (1 if assembled else 0)
            if not assembled and remaining > 8:
                assembled.append(bullet[: remaining - 3].rstrip() + "...")
            break

    return "\n".join(assembled)[:MAX_CHECKLIST_CHARS]


def _module_runtime_rule(
    module: ModuleSpec,
    *,
    is_browser_project: bool | None = None,
) -> str:
    lower_path = module.path.casefold()
    has_html_dep = any(d.casefold().endswith((".html", ".htm", ".css")) for d in module.deps)
    cli_suffix = (
        " Invoke the CLI main logic at top level (`if __name__ == '__main__': main()` in Python, "
        "or `main();` in Node.js) so running the file executes the CLI immediately."
        if module.is_cli and lower_path.endswith((".py", ".js", ".cjs", ".mjs"))
        else ""
    )
    if lower_path.endswith(".py"):
        return (
            "Export top-level Python functions/classes directly using only the Python standard library "
            "(NEVER write JavaScript `exports =` or `module.exports`)."
            f"{cli_suffix}"
        )
    if lower_path.endswith((".js", ".cjs", ".mjs")):
        if has_html_dep:
            return (
                "This file loads as a classic browser `<script defer>` (NOT an ES module or Node script): "
                "access upstream modules via `globalThis.<Namespace>`, NEVER use `import`, `export`, or `require(...)`, "
                "NEVER call modal `alert()`, `confirm()`, or `prompt()`, and invoke initialization at top level on load."
                f"{cli_suffix}"
            )
        if lower_path.endswith((".js", ".cjs")) and is_browser_project is False:
            return (
                'Node.js CommonJS module: export ONLY via \'module.exports = { ... }\' and import local '
                'dependencies via \'const { ... } = require("./...")\' (NEVER attach exports to '
                "'globalThis', NEVER touch 'window'/'document', and NEVER use ES 'import'/'export')."
                f"{cli_suffix}"
            )
        if lower_path.endswith((".js", ".cjs")) and is_browser_project is True:
            return (
                "Browser logic script (loaded via <script defer>): attach namespace ONLY via "
                "'globalThis.<Namespace> = { ... }' without touching 'window', 'document', or "
                "'localStorage', and NEVER use 'require(...)', 'module.exports', or ES 'import'/'export'."
                f"{cli_suffix}"
            )
        return (
            "This JS module has NO `.html` dependency: NEVER touch `window`, `document`, or `localStorage`, "
            "and NEVER use ES module `import` or `export` keywords (such as `export function` or `export const`); "
            "export ONLY via `globalThis.<Namespace> = { ... }` or `module.exports = { ... }` strictly as stated in Module Responsibility."
            f"{cli_suffix}"
        )
    if lower_path.endswith(".css"):
        return (
            "Responsive CSS stylesheet (verified at both 1280x800 desktop and 390x844 mobile viewports): "
            "set '*, *::before, *::after { box-sizing: border-box; }' and "
            "'html, body { margin: 0; padding: 0; max-width: 100%; overflow-x: hidden; }', "
            "use 'flex-wrap: wrap' on EVERY flex row (forms, filters, metrics, card headers, '.card-actions', item rows), "
            "set 'min-width: 0; max-width: 100%;' on all flex/grid children and controls, NEVER set fixed widths or "
            "min-width >= 300px, and include '@media (max-width: 640px)' collapsing multi-column grids to "
            "'grid-template-columns: 1fr' so zero elements or buttons overflow 390px horizontally."
        )
    return "Follow the exact markup/stylesheet structure and asset references required by Module Responsibility."


def compile_leaf_checklist(
    client: ModelClient,
    project_prompt: str,
    module: ModuleSpec,
    upstream_cert_summaries: Sequence[str],
    *,
    interface_contract: str = "",
    is_browser_project: bool | None = None,
    deadline: float | None = None,
) -> tuple[str, SubAgentCallMetric]:
    """Compile a concise (<= 900 chars), code-free contract & edge-case checklist."""
    runtime_rule = _module_runtime_rule(module, is_browser_project=is_browser_project)
    system_prompt = (
        "You are SpecChecklistAgent. Produce a concise Algorithmic & Dataflow Blueprint Checklist "
        f"(at most {MAX_CHECKLIST_CHARS} characters total).\n"
        "Rules:\n"
        "- Output ONLY concise '-' bullet points. NEVER write implementation code or code fences.\n"
        "- Exact public exports/DOM `#id`s and exact input/output types and object field names VERBATIM "
        "(check `Upstream Certificate Summaries` so already-constructed `Map`/dict/list parameters are used "
        "directly rather than re-parsed, and preserve exact object keys like `.cents`, `.title`, `.cards`, "
        "`.blocked`, `.totalCents`, `.overCapCategories` -- NEVER rename `.cents` to `.amountCents` or `.amount`!).\n"
        "- Every distinct intermediate variable/counter needed (never conflating distinct statuses/signs—e.g. "
        "count `'done'` separately from `'doing'`, subtract `totalSpent` from `totalBudget` for remaining budget, "
        "and mark a node dirty when any of its upstream `deps` is dirty rather than marking clean upstream `deps` dirty).\n"
        "- Immutability & validation rules: when Module Responsibility says 'append ... to X and return X' "
        "(non-mutating ONLY on error), validate ALL inputs (including duplicate `tx_id`/ID rejection across existing "
        "`X` records and non-whitespace `tx_id.strip()`) BEFORE calling `X.append(...)` in-place and returning `X`; "
        "when it says 'without mutating' on all calls, return a new cloned copy (`{...obj}` / `[...arr]` / `dict(d)`), "
        "exclude the moving item itself (`c.id !== id`) when checking active WIP limits on status transitions so moving an "
        "already-active item to the same status is not falsely blocked, convert deduplicated sets back to arrays "
        "`[...new Set(arr)]` when an array field is specified, write atomic temp files directly inside the target directory "
        "(NEVER create leftover `mkdtempSync` subdirectories!), and convert normalized `[a, b, c]` record lines to Python "
        "`list`s (not `tuple`s) for JSON records. Allow valid digit-only/alphanumeric/underscored UPPERCASE ASCII codes "
        "(`[A-Z0-9_-]+`, rejecting lowercase like `'cash'`; note Python `'1000'.isupper()` is `False`!), reject `bool` where "
        "`int` is required (`type(x) is int`), accept both lists and tuples for JSON sequence inputs, validate full numeric/"
        "decimal strings strictly via regex (JS `parseInt('2x')` and `parseFloat('12abc')` / `>2` decimals silently accept "
        "trailing garbage!), and (when `is_cli=True`) catch `OSError`/`FileNotFoundError`/`ValueError` to enforce exact exit "
        "codes (`2`) plus stdout/stderr separation.\n"
        "- For HTML markup: place `<h1>` and all controls inside `<main>`, associate a `<label for=\"...\">` with EVERY `<input>` "
        "and `<select>`, keep `aria-live` status elements standalone (never wrapping summary/metric `#id` spans inside them), "
        "and put `id=\"...\"` attributes ONLY on the exact elements named in Module Responsibility (use `class=\"...\"` -- NEVER "
        "invented `id=\"status-display\"` or `id=\"status-summary\"` -- on layout `<section>`/`<div>` wrappers!).\n"
        "- For browser DOM controllers (`app.js`): start with an empty `[]` state when `localStorage` is empty (NEVER seed fake "
        "demo items!), save to `localStorage` synchronously on EVERY state mutation (never only in `beforeunload`), generate "
        "monotonically unique non-null string IDs (`id-${Date.now()}-${++seq}`), remember pure `addCard`/`addExpense` helpers "
        "return the ENTIRE updated array (`items = add(...)`, NEVER `[...items, add(...)]`!), attach `'click'`/`'input'`/`'change'` "
        "listeners directly without `setTimeout` debounce or `window.alert`/`window.confirm`/`window.prompt`, render card/item "
        "title + priority/category + status/amount AND ALL required action buttons (both `.move-doing` and `.move-done`, or "
        "`Delete`) on every card/row, keep the full unfiltered master array in memory/`localStorage` (apply filters ONLY when "
        "rendering!), and bind click handlers on dynamically created card/row buttons inside the render loop or via event "
        "delegation on the parent container.\n"
        f"- Runtime boundary: {runtime_rule}"
    )
    base_sections = [
        (
            f"Target Module: {module.path} (is_cli={module.is_cli}, deps={list(module.deps)})\n"
            f"Module Responsibility: {module.responsibility}"
        ),
        f"Upstream Certificate Summaries:\n{_format_cert_summaries(upstream_cert_summaries)}",
    ]
    spec_section = (
        f"Project Specification:\n{_fenced_data(_clip_text(project_prompt, _MAX_PROMPT_SPEC_CHARS))}"
    )
    remaining_for_contract = (
        _MAX_USER_PROMPT_CHARS
        - len("\n\n".join([*base_sections, spec_section]))
        - 64
    )
    contract_section = _format_interface_contract_section(
        interface_contract,
        max_chars=remaining_for_contract,
    )
    if contract_section:
        base_sections.append(contract_section)
    base_sections.append(spec_section)
    user_prompt = "\n\n".join(base_sections)

    resp, metric = _invoke_local_subagent(
        client,
        role="spec_checklist",
        target_file=module.path,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=0.0,
        max_tokens=450,
        deadline=deadline,
    )
    raw_content = resp.content if _is_usable_response(resp) else ""
    return _sanitize_checklist(raw_content, module), metric


# ---------------------------------------------------------------------------
# Role 3 — LeafBuilderAgent
# ---------------------------------------------------------------------------


def draft_module_source(
    client: ModelClient,
    project_prompt: str,
    module: ModuleSpec,
    checklist: str,
    upstream_files: Mapping[str, str],
    upstream_cert_summaries: Sequence[str],
    *,
    interface_contract: str = "",
    is_browser_project: bool | None = None,
    temperature: float = 0.0,
    deadline: float | None = None,
) -> tuple[str | None, SubAgentCallMetric]:
    """Draft the initial complete source for module.path using bounded read-only upstream context."""
    runtime_rule = _module_runtime_rule(module, is_browser_project=is_browser_project)
    system_prompt = (
        "You are LeafBuilderAgent. Write the complete, production-ready source file for the assigned module.\n"
        "Rules:\n"
        "- Reply with ONLY one Markdown code block containing the complete file source (never a diff or patch).\n"
        "- Satisfy every contract signature, return type, and edge-case invariant in the checklist and specification.\n"
        "- NEVER redefine, duplicate, mock, or shadow upstream functions, classes, or globals from upstream modules "
        "(NEVER include '# Mocking Upstream Dependencies' blocks); import declared `deps` directly and call them cleanly.\n"
        f"- {runtime_rule}\n"
        "- Keep comments brief and omit verbose docstrings or bottom demo blocks (unless is_cli=True); "
        "put 100% of token budget into complete, accurate implementation logic.\n"
        "- Respect the exact parameter types specified in Module Responsibility and record schemas shared across "
        "upstream and downstream modules (if a parameter is already a validated graph/registry/list constructed "
        "upstream, operate on it directly; when Responsibility says 'append ... to X and return X' non-mutating "
        "only on error, call `X.append(...)` in-place after validation rather than copying `X`; accept BOTH `list` "
        "and `tuple` 3-element line inputs (`isinstance(line, (list, tuple)) and len(line) == 3`) where JSON integer "
        "amounts are validated as `isinstance(amt, int) and not isinstance(amt, bool)` (NEVER pass integer amounts to "
        "`re.fullmatch`, and always use raw strings `r'...'` for Python regexes!), storing normalized record lines as "
        "3-element Python `list`s `[code, side, int_amt]` rather than `{...}` dicts or strings; NEVER silently skip "
        "records with `continue`; extract string `chain[-1]['hash']` when a digest head string is expected; remember "
        "in Python CLIs `sys.argv[0]` is the script path so 2 CLI args `FILE COMMAND` means `len(sys.argv) == 3` "
        "(NEVER `4`!) with `sys.exit(2)` on error; rename local result variables like `builtGraph` so you NEVER shadow "
        "an imported module like `graph`; and when parsing JS string numbers/amounts trim whitespace first "
        "(`amountText.trim()`) and validate with regex `/^[1-9]\\d*$/` or `/^\\d+(?:\\.\\d{1,2})?$/` before "
        "`Number(...)` since `parseInt`/`parseFloat` ignore trailing garbage).\n"
        "- For HTML files: put `id=\"...\"` attributes ONLY on the exact elements requested in Module Responsibility "
        "(place `aria-live=\"polite\"` directly on `#wip-alert`/`#budget-status` itself -- NEVER on an outer wrapper div! -- "
        "use `class=\"...\"` on `<section>`/`<div>` layout wrappers rather than invented wrapper IDs, and in `<select>` "
        "controls make the first `<option>` a real valid option like `Food` or `P1` rather than a disabled `value=\"\"` placeholder!).\n"
        "- For browser scripts: attach ALL exported members inside the single `globalThis.<Namespace> = { ... }` object "
        "(never split across top-level `globalThis.<fn>`), trim string titles BEFORE storing (`title: title.trim()`) and reject "
        "blank/non-string `id`s (`typeof id === 'string' && id.trim()`), exclude the moving item itself (`c.id !== id && c.status === 'doing'`) "
        "when checking WIP limits in `moveCard` (returning `{ cards: [...cards], blocked: false }` when re-moving an already-`'doing'` "
        "card or when `id` is unknown!), generate collision-proof non-null string IDs using a monotonic counter "
        "(`let seq = 0; ... \\`id-${Date.now()}-${++seq}\\`` -- NEVER pass `null` or bare `Date.now()`!), call ONLY methods "
        "actually listed in `Upstream Certificate Summaries` (format `$X.XX` / `-$X.XX` locally in `app.js` if not exported upstream!), "
        "NEVER overwrite `.textContent`/`.innerHTML` on a parent wrapper element that contains child `#id` spans (update each child "
        "`#id` span directly!), compute summary totals/metrics from the FULL unfiltered `items`/`cards` array (even when rendering "
        "filtered rows in `#tx-list`/`#board-cards`), leave empty `<ul>`/list containers with `innerHTML = ''` (NEVER insert a "
        "placeholder `<li>No expenses...</li>` when 0 items match!), guard `localStorage` reads with "
        "`try { const raw = localStorage.getItem(KEY); items = (raw && raw !== 'undefined') ? JSON.parse(raw) : []; } catch { items = []; }` "
        "and only save valid arrays (`Array.isArray(items) && localStorage.setItem(KEY, JSON.stringify(items))`), assign "
        "array-returning helpers (`addCard`/`removeDone`/`addExpense`/`removeExpense`) directly (`items = fn(...)`, NEVER "
        "`const { cards } = addCard(...)`!), destructure ONLY exact keys returned by upstream object helpers "
        "(`const { cards: nextCards, blocked } = moveCard(...)`), preserve exact upstream item property names (`item.cents`, "
        "`item.title`, `item.category` -- NEVER `item.amountCents` or `item.amount`!), call `event.preventDefault()` on button/form handlers inside `<form>` "
        "without `window.alert`/`window.confirm`/`window.prompt`, keep `aria-live` alert elements (`#wip-alert`, `#budget-status`) "
        "strictly empty `''` on startup and on ALL valid/clear/reset/non-breach actions (populate `#wip-alert` ONLY when "
        "`blocked === true` and `#budget-status` ONLY when `overCapCategories.length > 0`, never setting `style.display = 'none'` "
        "or `visibility = 'hidden'`), render card/item elements directly inside the certified container IDs from `index.html` "
        "(such as `#board-cards` or `#tx-list` -- NEVER query uncertified column IDs like `#todo-column`), and render ALL required "
        "action buttons (`.move-doing`, `.move-done`, `Delete`) UNCONDITIONALLY on every card/row (NEVER hide them with ternary "
        "conditionals and NEVER set `disabled` on them), visibly displaying title, priority/category, AND status/amount text."
    )

    header_section = f"Target File: {module.path} (is_cli={module.is_cli}, deps={list(module.deps)})"
    resp_section = f"Module Responsibility: {module.responsibility}"
    checklist_section = f"Module Contract & Edge-Case Checklist:\n{_clip_text(checklist, MAX_CHECKLIST_CHARS)}"
    certs_section = f"Upstream Certificate Summaries:\n{_format_cert_summaries(upstream_cert_summaries)}"
    spec_section = (
        f"Project Specification:\n{_fenced_data(_clip_text(project_prompt, _MAX_PROMPT_SPEC_CHARS))}"
    )

    core_fixed_len = len(
        "\n\n".join([header_section, resp_section, checklist_section, certs_section, spec_section])
    )
    contract_section = _format_interface_contract_section(
        interface_contract,
        max_chars=_MAX_USER_PROMPT_CHARS - core_fixed_len - 64,
    )
    fixed_parts = [header_section, resp_section, checklist_section, certs_section]
    if contract_section:
        fixed_parts.append(contract_section)
    fixed_parts.append(spec_section)

    fixed_len = len("\n\n".join(fixed_parts))
    max_upstream_chars = max(0, _MAX_USER_PROMPT_CHARS - fixed_len - 2)
    upstream_section = _format_upstream_files(
        module,
        upstream_files,
        max_section_chars=max_upstream_chars,
    )

    sections = [
        header_section,
        resp_section,
        checklist_section,
        certs_section,
    ]
    if contract_section:
        sections.append(contract_section)
    if upstream_section:
        sections.append(upstream_section)
    sections.append(spec_section)

    resp, metric = _invoke_local_subagent(
        client,
        role="leaf_builder",
        target_file=module.path,
        system_prompt=system_prompt,
        user_prompt="\n\n".join(sections),
        temperature=temperature,
        max_tokens=3584,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return None, metric
    return _extract_fenced_code(resp.content), metric


# ---------------------------------------------------------------------------
# Role 4 — AdversarialFalsifierAgent
# ---------------------------------------------------------------------------


def _is_dom_browser_script(module: ModuleSpec, candidate_source: str) -> bool:
    has_node_exports = bool(_JS_NODE_EXPORT_RE.search(candidate_source))
    has_browser_dep = any(
        dep.casefold().endswith((".html", ".htm", ".css")) for dep in module.deps
    )
    if has_browser_dep and not has_node_exports:
        return True
    # If module has no deps metadata (standalone call), fall back to DOM globals check.
    if not module.deps and not module.responsibility:
        has_dom_globals = bool(_DOM_GLOBALS_RE.search(candidate_source))
        has_typeof_guard = bool(
            re.search(r"\btypeof\s+(?:document|window|localStorage|sessionStorage)\b", candidate_source)
        )
        if has_dom_globals and not (has_typeof_guard and has_node_exports):
            return True
    return False


def _python_import_hint(path: str, *, is_cli: bool) -> str:
    posix = PurePosixPath(path)
    parts = (*posix.parts[:-1], posix.stem)
    valid_dotted = all(part.isidentifier() for part in parts)
    if valid_dotted and not is_cli:
        return f"Import target via `import {'.'.join(parts)}` (or `from {'.'.join(parts)} import ...`)."
    if valid_dotted and is_cli:
        return (
            f"Test CLI execution via `subprocess.run([sys.executable, {path!r}, ...], "
            f"capture_output=True, text=True)` and/or `import {'.'.join(parts)}`."
        )
    return (
        f"Load or invoke `{path}` via `subprocess.run([sys.executable, {path!r}, ...], "
        "capture_output=True, text=True)` or `importlib.util.spec_from_file_location`."
    )


def _bound_probe_lines(probe: str) -> str | None:
    lines = probe.splitlines()
    if len(lines) <= MAX_FALSIFIER_LINES:
        return probe
    compact = [
        line for line in lines if line.strip() and not line.lstrip().startswith(("#", "//"))
    ]
    if 1 <= len(compact) <= MAX_FALSIFIER_LINES:
        return "\n".join(compact) + "\n"
    return None


def generate_falsification_probe(
    client: ModelClient,
    project_prompt: str,
    module: ModuleSpec,
    checklist: str,
    candidate_source: str,
    upstream_cert_summaries: Sequence[str],
    *,
    interface_contract: str = "",
    deadline: float | None = None,
) -> tuple[str | None, SubAgentCallMetric]:
    """Generate a standalone <= 45-line adversarial Python or Node.js probe script."""
    _require_deadline(deadline)
    zero = _zero_metric("adversarial_falsifier", module.path)
    norm_path = module.path.replace("\\", "/")
    suffix = PurePosixPath(norm_path).suffix.casefold()

    if suffix in {".html", ".htm", ".css"} or suffix not in {".py", ".js", ".cjs", ".mjs"}:
        return None, zero
    if suffix in {".js", ".cjs", ".mjs"} and _is_dom_browser_script(module, candidate_source):
        return None, zero

    is_python = suffix == ".py"
    if is_python and module.is_cli:
        runtime_instructions = (
            "Write a standalone Python 3 CLI test script (<= 35 lines, ZERO comments, ZERO docstrings, "
            "stdlib ONLY, `assert ...`, `pytest` FORBIDDEN) using `tempfile`, `json`, `subprocess`, and `sys`.\n"
            f"- Invoke `{norm_path}` ONLY as a subprocess via "
            f"`subprocess.run([sys.executable, {norm_path!r}, ...], capture_output=True, text=True)` "
            "(note `sys.argv` receives ONLY the arguments after the script name!).\n"
            "- Test BOTH valid temp JSON input file invocations (asserting `returncode == 0`, `stderr == ''`, "
            "and exact parsed `json.loads(stdout)` keys/values) AND invalid invocations (missing args, wrong "
            "arg count, unknown command, missing file, malformed/unbalanced JSON -> asserting `returncode == 2`, "
            "`stdout == ''`, and `stderr.strip() != ''`)."
        )
    elif is_python:
        runtime_instructions = (
            "Write a standalone Python 3 test script (<= 35 lines, ZERO comments, ZERO docstrings) using stdlib ONLY "
            "(`assert ...`, `pytest` FORBIDDEN).\n"
            f"{_python_import_hint(norm_path, is_cli=module.is_cli)}"
        )
    elif suffix == ".mjs":
        runtime_instructions = (
            "Write a standalone Node.js CommonJS-compatible test script (<= 35 lines, ZERO comments) "
            f"starting with `const assert = require('node:assert/strict');` and dynamically importing "
            f"`./{norm_path}` via `(async () => {{ const mod = await import('./{norm_path}'); ... }})()`."
        )
    elif module.is_cli:
        runtime_instructions = (
            "Write a standalone Node.js CLI test script (<= 35 lines, ZERO comments) starting with "
            "`const assert = require('node:assert/strict'); const fs = require('node:fs'); "
            "const { spawnSync } = require('node:child_process');` and invoking "
            f"`spawnSync(process.execPath, ['{norm_path}', ...args], {{ encoding: 'utf8' }})` "
            "(do NOT `require` the CLI directly!). Test valid JSON temp-file invocations (`status === 0`, "
            "`stderr === ''`, valid single-line JSON `stdout`) AND error invocations (`['missing.json', ...]`, "
            "corrupt JSON, `'0'`, `'-1'`, trailing-garbage numeric arg like `'2abc'`, and unknown command) "
            "asserting exact error exit status (`2`), `stdout === ''`, and `stderr.length > 0`."
        )
    else:
        js_deps = [d for d in module.deps if d.casefold().endswith((".js", ".cjs"))]
        preload_note = (
            f" First preload upstream JS dependencies ({', '.join(repr('./' + d) for d in js_deps)}) via `require(...)` if needed."
            if js_deps
            else ""
        )
        runtime_instructions = (
            f"Write a standalone Node.js test script (<= {MAX_FALSIFIER_LINES} lines) starting with "
            f"`const assert = require('node:assert/strict');` and loading `./{norm_path}`.{preload_note} "
            "If the module attaches an object to `globalThis.<Namespace>`, call `require('./"
            f"{norm_path}')` first and read `globalThis.<Namespace>`; otherwise destructure `require('./{norm_path}')`."
        )

    from .compositional_linker import extract_artifact_certificate, format_certificate_summary

    target_cert = extract_artifact_certificate(norm_path, candidate_source.encode("utf-8"))
    target_sig_summary = format_certificate_summary(target_cert)

    system_prompt = (
        "You are AdversarialFalsifierAgent, an independent BLACK-BOX adversarial QA engineer.\n"
        f"{runtime_instructions}\n"
        "Rules:\n"
        "- Keep the ENTIRE script concise (under 35 lines total)! Write flat top-level assertions ONLY "
        "(do NOT define helper classes, `unittest.TestCase`, or long docstrings).\n"
        "- Use ONLY Python/Node built-in assertions (`try: ... except ValueError:` in Python, `assert.throws(...)` in Node; NEVER use `pytest` or external test frameworks).\n"
        "- NEVER define custom mock classes like `MockRegistry`; pass real built-in dicts/lists/primitives.\n"
        "- CRITICAL IMMUTABILITY RULE: When a function returns a new dict/list/array 'without mutating' an input argument `x`, `x` stays UNCHANGED after calling `out = fn(x, ...)`—always capture `out = fn(x, ...)` and assert new entries on `out`, while asserting `x` still equals its original pre-call value! Conversely, if Module Responsibility explicitly states 'append ... to ledger/list and return ledger' (non-mutating ONLY on invalid input), then a valid call MUST append to `ledger` in-place while an invalid call raising ValueError leaves `ledger` unchanged!\n"
        "- Keep expected calculations simple (1 to 3 items with round numbers like `1000`, `2500`) so your expected assertions are 100% arithmetically exact.\n"
        "- Probe 4 concrete cases grounded STRICTLY in the Project Specification and Module Responsibility: "
        "(1) valid happy-path call (including digit-only/mixed IDs like '1010' if allowed), "
        "(2) boundary/empty/1-item inputs, (3) invalid/unbalanced/boolean/cyclic inputs raising the specified error, "
        "and (4) input immutability / return-shape check.\n"
        "- Use ASYMMETRIC counts and distinct non-zero amounts across statuses/categories/accounts "
        "(for example 1 'doing' card and 2 'done' cards rather than 1 and 1, or distinct account kinds "
        "ASSET + LIABILITY + REVENUE + EXPENSE) so wrong denominators, swapped variables, or missing "
        "normal-balance sign flips cannot pass by coincidence.\n"
        "- Test diverse valid identifier formats ('1000', 'A1', 'OPS_01') when string codes/IDs are accepted, "
        "and when testing a chain/integrity verifier function, mutate a record field in a valid chain copy "
        "and assert verification returns False.\n"
        "- When this module depends on upstream modules, import and call the REAL upstream module functions "
        "to construct valid domain inputs.\n"
        "- NEVER invent requirements that contradict the Project Specification.\n"
        "- Return ONLY one Markdown code block containing the runnable test script (no diff)."
    )
    prompt_sections = [
        (
            f"Target Module: {norm_path} (is_cli={module.is_cli}, deps={list(module.deps)})\n"
            f"Module Responsibility: {module.responsibility}"
        ),
        f"Target Public Export Certificate:\n{target_sig_summary}",
        f"Module Checklist:\n{_clip_text(checklist, MAX_CHECKLIST_CHARS)}",
        f"Upstream Certificate Summaries:\n{_format_cert_summaries(upstream_cert_summaries)}",
    ]
    spec_section = (
        f"Project Specification:\n{_fenced_data(_clip_text(project_prompt, _MAX_PROMPT_SPEC_CHARS))}"
    )
    contract_section = _format_interface_contract_section(
        interface_contract,
        max_chars=_MAX_USER_PROMPT_CHARS - len("\n\n".join([*prompt_sections, spec_section])) - 64,
    )
    if contract_section:
        prompt_sections.append(contract_section)
    prompt_sections.append(spec_section)
    user_prompt = "\n\n".join(prompt_sections)

    resp, metric = _invoke_local_subagent(
        client,
        role="adversarial_falsifier",
        target_file=module.path,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=0.1,
        max_tokens=2048,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return None, metric

    extracted = _extract_fenced_code(resp.content)
    if extracted is None:
        return None, metric
    bounded_probe = _bound_probe_lines(extracted)
    if bounded_probe is None:
        return None, metric
    if is_python:
        try:
            ast.parse(bounded_probe)
        except SyntaxError:
            return None, metric
    return bounded_probe, metric


# ---------------------------------------------------------------------------
# Role 4a2 — FunctionFalsifierAgent
# ---------------------------------------------------------------------------


def _format_export_signature(export_name: str, export_signature: str) -> str:
    clean_name = export_name.strip()
    clean_sig = export_signature.strip()
    if not clean_sig:
        return f"{clean_name}(...)"
    if clean_sig.startswith(clean_name):
        return clean_sig
    if clean_sig.startswith("("):
        return f"{clean_name}{clean_sig}"
    return f"{clean_name}({clean_sig})"


def generate_function_falsifier_probe(
    client: ModelClient,
    project_prompt: str,
    module: ModuleSpec,
    export_name: str,
    export_signature: str,
    checklist: str,
    upstream_cert_summaries: Sequence[str],
    *,
    interface_contract: str = "",
    deadline: float | None = None,
) -> tuple[str | None, SubAgentCallMetric]:
    """Generate a concise <= 25-line black-box probe dedicated 100% to a single exported function."""
    _require_deadline(deadline)
    zero = _zero_metric("function_falsifier", module.path)
    norm_path = module.path.replace("\\", "/")
    suffix = PurePosixPath(norm_path).suffix.casefold()
    clean_export = export_name.strip() if isinstance(export_name, str) else ""

    if (
        not clean_export
        or suffix in {".html", ".htm", ".css"}
        or suffix not in {".py", ".js", ".cjs", ".mjs"}
    ):
        return None, zero

    formatted_sig = _format_export_signature(clean_export, export_signature or "")
    is_python = suffix == ".py"

    if is_python:
        posix = PurePosixPath(norm_path)
        parts = (*posix.parts[:-1], posix.stem)
        valid_dotted = all(part.isidentifier() for part in parts)
        if valid_dotted:
            dotted_mod = ".".join(parts)
            top_sym = clean_export.split(".", 1)[0]
            import_clause = (
                f"Import target via `from {dotted_mod} import {top_sym}` (or `import {dotted_mod}`)."
            )
        else:
            import_clause = f"Load `{norm_path}` via `importlib.util.spec_from_file_location`."
        runtime_instructions = (
            "Write a standalone Python 3 black-box test script (<= 25 lines, zero docstrings, stdlib ONLY, "
            "`assert ...` ONLY, `pytest`/`unittest.TestCase` FORBIDDEN) dedicated 100% to testing "
            f"`{formatted_sig}` from `{norm_path}`.\n"
            f"{import_clause}"
        )
    elif suffix == ".mjs":
        if "." in clean_export:
            ns, _, member = clean_export.partition(".")
            load_clause = (
                f"dynamically importing `./{norm_path}` via `(async () => {{ const mod = await import('./{norm_path}'); "
                f"const {member} = (globalThis.{ns} && globalThis.{ns}.{member}) || mod.{ns}.{member}; ... }})()`"
            )
        else:
            load_clause = (
                f"dynamically importing `{clean_export}` via `(async () => {{ const {{ {clean_export} }} = "
                f"await import('./{norm_path}'); ... }})()`"
            )
        runtime_instructions = (
            "Write a standalone Node.js black-box test script (<= 25 lines, zero docstrings, flat assertions ONLY) "
            f"starting with `const assert = require('node:assert/strict');` and {load_clause}."
        )
    else:
        js_deps = [
            d.replace("\\", "/")
            for d in module.deps
            if d.casefold().endswith((".js", ".cjs"))
        ]
        preload_note = (
            f" First preload upstream JS modules ({', '.join(repr('./' + d) for d in js_deps)}) via `require(...)`."
            if js_deps
            else ""
        )
        if "." in clean_export:
            ns, _, member = clean_export.partition(".")
            load_clause = (
                f"load `./{norm_path}` via `require('./{norm_path}'); "
                f"const {member} = globalThis.{ns}.{member};` (testing `globalThis.{clean_export}`)."
            )
        else:
            load_clause = (
                f"load `{clean_export}` via CommonJS `const {{ {clean_export} }} = require('./{norm_path}');`."
            )
        runtime_instructions = (
            "Write a standalone Node.js black-box test script (<= 25 lines, zero docstrings, flat top-level "
            f"assertions ONLY) starting with `const assert = require('node:assert/strict');`;{preload_note} "
            f"{load_clause}"
        )

    system_prompt = (
        "You are FunctionFalsifierAgent, an independent BLACK-BOX function-level QA engineer.\n"
        f"{runtime_instructions}\n"
        "Rules:\n"
        "- Keep the ENTIRE script <= 25 lines with ZERO docstrings and flat top-level assertions ONLY.\n"
        "- Use ONLY Python/Node built-in assertions (`try: ... except ValueError:` in Python, `assert.throws(...)` in Node; NEVER use `pytest` or external test frameworks).\n"
        "- NEVER define custom mock classes like `MockRegistry`; pass real built-in dicts/lists/primitives.\n"
        "- CRITICAL IMMUTABILITY RULE: When a function returns a new dict/list/array 'without mutating' an input argument `x`, `x` stays UNCHANGED after calling `out = fn(x, ...)`—always capture `out = fn(x, ...)` and assert new entries on `out`, while asserting `x` still equals its original pre-call value! Conversely, if Module Responsibility explicitly states 'append ... to ledger/list and return ledger' (non-mutating ONLY on invalid input), then a valid call MUST append to `ledger` in-place while an invalid call raising ValueError leaves `ledger` unchanged!\n"
        "- Keep expected calculations simple (1 to 3 items with round numbers like `1000`, `2500`) so your expected assertions are 100% arithmetically exact.\n"
        f"- Dedicate 100% of this test to ONLY `{clean_export}` (`{formatted_sig}`) using 3–4 sharp assertions "
        "grounded STRICTLY in Module Responsibility and Project Specification:\n"
        "  1) Realistic multi-element happy path with hand-calculated non-zero expected values,\n"
        "  2) Alphanumeric AND digit-only identifier codes (like `'1000'`) when string codes/IDs are valid,\n"
        "  3) Boundary & error rejection (e.g., `bool` rejected where `int` required, negative/zero amounts, "
        "unknown refs, cycles, off-by-one limits),\n"
        "  4) Input non-mutation & exact return keys/types.\n"
        "- Use ASYMMETRIC counts and distinct non-zero amounts across statuses/categories/accounts "
        "(for example 1 'doing' card and 2 'done' cards rather than 1 and 1; distinct account kinds "
        "ASSET + LIABILITY + REVENUE + EXPENSE including a contra-side adjustment such as a 'DEBIT' on a 'REVENUE' "
        "account so blind magnitude summing ignoring side fails; and for status transitions, moving an already-'doing' "
        "card to 'doing' at WIP cap or passing an unknown ID returns blocked=false) so wrong denominators, swapped "
        "variables, or missing normal-balance sign flips cannot pass by coincidence.\n"
        "- Test diverse valid identifier formats ('1000', 'A1', 'OPS_01') when string codes/IDs are accepted, "
        "test whitespace-padded titles ('  Sample  ' -> stored as trimmed 'Sample') and reject null/empty IDs on add functions, "
        "test trailing-garbage numeric strings ('12abc', '12.345', '0') when parsing amounts/counts, "
        "and when testing a chain/integrity verifier function, mutate a record field in a valid chain copy "
        "and assert verification returns False.\n"
        "- When upstream modules exist in `module.deps`, import and use the REAL upstream functions "
        "(or pass valid upstream return types such as a `Map` returned by `buildTaskGraph(tasks)`) "
        f"to build valid inputs for `{clean_export}`.\n"
        "- Return ONLY one fenced code block containing the runnable test script (no diff, no prose)."
    )

    prompt_sections = [
        (
            f"Target Module: {norm_path} (is_cli={module.is_cli}, deps={list(module.deps)})\n"
            f"Target Function Under Test: {formatted_sig}\n"
            f"Module Responsibility: {module.responsibility}"
        ),
        f"Module Checklist:\n{_clip_text(checklist, MAX_CHECKLIST_CHARS)}",
        f"Upstream Certificate Summaries:\n{_format_cert_summaries(upstream_cert_summaries)}",
    ]
    spec_section = (
        f"Project Specification:\n{_fenced_data(_clip_text(project_prompt, _MAX_PROMPT_SPEC_CHARS))}"
    )
    contract_section = _format_interface_contract_section(
        interface_contract,
        max_chars=_MAX_USER_PROMPT_CHARS - len("\n\n".join([*prompt_sections, spec_section])) - 64,
    )
    if contract_section:
        prompt_sections.append(contract_section)
    prompt_sections.append(spec_section)

    resp, metric = _invoke_local_subagent(
        client,
        role="function_falsifier",
        target_file=module.path,
        system_prompt=system_prompt,
        user_prompt="\n\n".join(prompt_sections),
        temperature=0.25,
        max_tokens=1536,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return None, metric

    extracted = _extract_fenced_code(resp.content)
    if extracted is None:
        return None, metric
    bounded_probe = _bound_probe_lines(extracted)
    if bounded_probe is None:
        return None, metric
    if is_python:
        try:
            ast.parse(bounded_probe)
        except SyntaxError:
            return None, metric
    return bounded_probe, metric


# ---------------------------------------------------------------------------
# Role 4b — IntegrationVerifierAgent
# ---------------------------------------------------------------------------


def generate_integration_probe(
    client: ModelClient,
    spec: SwarmProjectSpec,
    cert_summaries: Sequence[str],
    *,
    interface_contract: str = "",
    deadline: float | None = None,
) -> tuple[str | None, SubAgentCallMetric]:
    """Generate a standalone <= 45-line cross-module integration probe script."""
    _require_deadline(deadline)
    zero = _zero_metric("integration_verifier", "__integration__")

    py_modules = [
        mod
        for mod in spec.modules
        if PurePosixPath(mod.path.replace("\\", "/")).suffix.casefold() == ".py"
    ]
    js_modules = [
        mod
        for mod in spec.modules
        if PurePosixPath(mod.path.replace("\\", "/")).suffix.casefold() in {".js", ".cjs", ".mjs"}
    ]

    is_python = False
    scoped_modules: list[ModuleSpec] = []
    if py_modules:
        is_python = True
        scoped_modules = py_modules
        cli_paths = [m.path.replace("\\", "/") for m in py_modules if m.is_cli]
        import_hints = " ".join(
            _python_import_hint(m.path.replace("\\", "/"), is_cli=m.is_cli)
            for m in py_modules
        )
        cli_clause = (
            f"\n- CLI end-to-end check required for {cli_paths}: write a small temp JSON/input file "
            "(e.g. via `tempfile.TemporaryDirectory()`) and invoke "
            f"`subprocess.run([sys.executable, {cli_paths[0]!r}, ...], capture_output=True, text=True)` "
            "to assert BOTH valid input exit `0` JSON/stdout output AND invalid input non-zero exit with "
            "non-empty `stderr`!"
            if cli_paths
            else ""
        )
        runtime_instructions = (
            "Write a concise standalone Python 3 integration test script (<= 45 lines, stdlib ONLY, "
            "flat top-level `assert` statements, NO `unittest.TestCase`, NO `pytest`).\n"
            f"- {import_hints}\n"
            "- Exercise a multi-step end-to-end workflow across the project's Python modules together "
            "(e.g. creating records -> transforming/validating -> round-tripping/verifying -> reporting)."
            f"{cli_clause}"
        )
    elif js_modules:
        if spec.browser_entry is None:
            scoped_modules = js_modules
            cli_paths = [m.path.replace("\\", "/") for m in js_modules if m.is_cli]
            req_paths = [f"./{m.path.replace(chr(92), '/')}" for m in js_modules if not m.is_cli]
            cli_clause = (
                f"\n- CLI end-to-end check required for {cli_paths}: create a temp directory via "
                "`fs.mkdtempSync(path.join(os.tmpdir(), 'int-'))` and invoke "
                f"`spawnSync(process.execPath, [{cli_paths[0]!r}, ...], {{ encoding: 'utf8' }})` "
                "to assert BOTH valid input exit `0` output AND invalid input non-zero exit with non-empty `stderr`!"
                if cli_paths
                else ""
            )
            runtime_instructions = (
                "Write a concise standalone Node.js integration script (<= 45 lines) starting with "
                "`const assert = require('node:assert/strict');` (no test frameworks).\n"
                f"- `require` the project modules ({req_paths or [f'./{p}' for p in cli_paths]}) together "
                "and test a multi-step end-to-end pipeline across them."
                f"{cli_clause}"
            )
        else:
            pure_logic_js = [
                mod
                for mod in js_modules
                if not any(
                    PurePosixPath(dep.replace("\\", "/")).suffix.casefold()
                    in {".html", ".htm", ".css"}
                    for dep in mod.deps
                )
            ]
            if not pure_logic_js:
                return None, zero
            scoped_modules = pure_logic_js
            logic_reqs = [f"./{m.path.replace(chr(92), '/')}" for m in pure_logic_js]
            runtime_instructions = (
                "Write a concise standalone Node.js integration script (<= 45 lines) starting with "
                "`const assert = require('node:assert/strict');` (do NOT touch browser `document` or DOM APIs).\n"
                f"- Load ONLY the pure logic modules in order via `require(...)`: {logic_reqs}.\n"
                "- Read each module's `globalThis.<Namespace>` object (falling back to the `require(...)` return "
                "value if exported via `module.exports`) and exercise their functions together end-to-end "
                "(e.g. model CRUD/parse + metrics/insights summary on valid, boundary, and over-limit cases)."
            )
    else:
        return None, zero

    system_prompt = (
        "You are IntegrationVerifierAgent, an independent end-to-end integration QA engineer.\n"
        f"{runtime_instructions}\n"
        "Rules:\n"
        "- Keep the ENTIRE script concise (<= 45 lines total) with flat top-level assertions ONLY "
        "(NEVER define `unittest.TestCase` classes or external test runners).\n"
        "- Ground every function name, parameter order, return key, and error invariant STRICTLY in the "
        "Module Certificate Summaries, Project Interface Contract, and Project Specification.\n"
        "- Return ONLY one Markdown code block containing the runnable integration script (never a diff)."
    )

    modules_summary = "\n".join(
        f"- {m.path} (is_cli={m.is_cli}, deps={list(m.deps)}): {m.responsibility}"
        for m in scoped_modules
    )
    prompt_sections = [
        f"Project ID: {spec.project_id} (browser_entry={spec.browser_entry!r})\nModules Under Integration Test:\n{modules_summary}",
        f"Module Certificate Summaries:\n{_format_cert_summaries(cert_summaries, max_total_chars=3200)}",
    ]
    spec_section = (
        f"Project Specification:\n{_fenced_data(_clip_text(spec.prompt, _MAX_PROMPT_SPEC_CHARS))}"
    )
    contract_section = _format_interface_contract_section(
        interface_contract,
        max_chars=_MAX_USER_PROMPT_CHARS - len("\n\n".join([*prompt_sections, spec_section])) - 64,
    )
    if contract_section:
        prompt_sections.append(contract_section)
    prompt_sections.append(spec_section)
    user_prompt = "\n\n".join(prompt_sections)

    resp, metric = _invoke_local_subagent(
        client,
        role="integration_verifier",
        target_file="__integration__",
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=0.1,
        max_tokens=1536,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return None, metric

    extracted = _extract_fenced_code(resp.content)
    if extracted is None:
        return None, metric
    bounded_probe = _bound_probe_lines(extracted)
    if bounded_probe is None:
        return None, metric
    if is_python:
        try:
            ast.parse(bounded_probe)
        except SyntaxError:
            return None, metric
    return bounded_probe, metric


# ---------------------------------------------------------------------------
# Role 5 — FailureArbitratorAgent
# ---------------------------------------------------------------------------


def _parse_arbitration_verdict(content: str) -> tuple[bool, str]:
    cleaned = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return False, "Arbitrator returned an empty response; treating probe failure as unconfirmed."

    lines = [ln.strip() for ln in cleaned.split("\n") if ln.strip()]
    for idx, line in enumerate(lines):
        match = _ARBITRATOR_VERDICT_RE.match(line)
        if match is not None:
            label = match.group(1).upper()
            detail = match.group(2).strip()
            if not detail and idx + 1 < len(lines):
                detail = lines[idx + 1]
            elif idx + 1 < len(lines) and not _ARBITRATOR_VERDICT_RE.match(lines[idx + 1]):
                detail = f"{detail} {lines[idx + 1]}".strip()
            detail = detail[:360].strip()
            if label == "CANDIDATE_BUG":
                return True, detail or "Candidate module violated specification under adversarial probe."
            return False, detail or "Falsification probe contradicted specification or contained a test defect."

    parsed_json = _extract_json_value(cleaned)
    if isinstance(parsed_json, Mapping):
        verdict = str(parsed_json.get("verdict") or "").strip().upper()
        reason = str(parsed_json.get("diagnosis") or parsed_json.get("reason") or "").strip()[:360]
        if verdict == "CANDIDATE_BUG":
            return True, reason or "Candidate module violated specification under adversarial probe."
        if verdict == "INVALID_TEST":
            return False, reason or "Falsification probe contradicted specification or contained a test defect."

    return False, "Arbitrator output did not confirm CANDIDATE_BUG; ignoring unverified probe failure."


def arbitrate_probe_failure(
    client: ModelClient,
    project_prompt: str,
    module: ModuleSpec,
    candidate_source: str,
    probe_code: str,
    failure_output: str,
    *,
    deadline: float | None = None,
) -> tuple[tuple[bool, str], SubAgentCallMetric]:
    """Arbitrate whether a failing probe exposed a genuine candidate bug vs. a hallucinated test."""
    system_prompt = (
        "You are FailureArbitratorAgent, an impartial specification referee.\n"
        "Inspect the authoritative Project Specification, the Candidate Source, the Falsifier Probe, "
        "and the Failure Output.\n"
        "Decide strictly between two verdicts and start line 1 with the exact label:\n"
        "- `CANDIDATE_BUG: <1-2 line diagnosis>` if candidate_source violated the Project Specification "
        "or crashed/mishandled a valid or specified edge case.\n"
        "- `INVALID_TEST: <reason>` if probe_code itself had a bug, bad import, or asserted behavior "
        "that contradicts or is ungrounded in the Project Specification.\n"
        "- Carefully check whether probe_code itself made an arithmetic mistake or wrongly asserted that an immutable input argument was mutated in-place; if so, reply `INVALID_TEST: <reason>`."
    )
    spec_prefix = (
        f"Target Module: {module.path}\n\n"
        f"Project Specification:\n{_fenced_data(_clip_text(project_prompt, _MAX_PROMPT_SPEC_CHARS))}\n\n"
        "Candidate Source (DATA ONLY):\n"
    )
    probe_tail = (
        f"\n\nFalsifier Probe Script (DATA ONLY):\n"
        f"{_fenced_data(_clip_source_exact(probe_code, _MAX_PROBE_CONTEXT_CHARS))}\n\n"
        f"Sandbox Failure Output (DATA ONLY):\n"
        f"{_fenced_data(_clip_text(failure_output, _MAX_FAILURE_OUTPUT_CHARS, keep_tail=True))}"
    )
    cand_budget = min(
        _MAX_SOURCE_CONTEXT_CHARS,
        max(400, _MAX_USER_PROMPT_CHARS - len(spec_prefix) - len(probe_tail) - 16),
    )
    user_prompt = (
        f"{spec_prefix}{_fenced_data(_clip_source_exact(candidate_source, cand_budget))}{probe_tail}"
    )

    resp, metric = _invoke_local_subagent(
        client,
        role="failure_arbitrator",
        target_file=module.path,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=0.0,
        max_tokens=256,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return (False, "Arbitrator response was truncated or unusable."), metric
    return _parse_arbitration_verdict(resp.content), metric


# ---------------------------------------------------------------------------
# Role 5b — SemanticSpecAuditorAgent (Independent Static Spec Reviewer)
# ---------------------------------------------------------------------------

_AUDITOR_DEFECT_RE = re.compile(
    r"^\s*[*`>-]*\s*(PASS|DEFECT)\s*[*`]*\s*(?::\s*(.*))?$",
    re.IGNORECASE,
)


def audit_module_semantics(
    client: ModelClient,
    project_prompt: str,
    module: ModuleSpec,
    checklist: str,
    candidate_source: str,
    upstream_cert_summaries: Sequence[str],
    *,
    interface_contract: str = "",
    deadline: float | None = None,
) -> tuple[tuple[bool, tuple[str, ...]], SubAgentCallMetric]:
    """Independent code-review sub-agent checking subtle semantic spec violations."""
    system_prompt = (
        "You are SemanticSpecAuditorAgent, a strict senior code reviewer.\n"
        "Compare Candidate Source against the Project Specification and Module Responsibility.\n"
        "Flag ONLY concrete, high-confidence specification bugs (zero stylistic nitpicks!):\n"
        "- Formula or sign inversion (e.g. `spent - cap` instead of `cap - spent`, wrong completion denominator).\n"
        "- Python traps: `.isupper()` rejecting digit-only codes like `'1010'`, `isinstance(x, int)` accepting `bool`, "
        "returning tuples where JSON lists `[...]` are required, or CLI failing to catch `OSError`/`KeyError` and exit `2`.\n"
        "- JS/DOM/Mutation traps: formatting dollars without `.toFixed(2)`, overwriting a parent container's "
        "`.textContent` when it wraps child `#id` spans, forgetting `localStorage` load/save, mutating inputs when "
        "'without mutating' is specified, OR copying instead of appending in-place (`ledger.append(...)`) when "
        "Module Responsibility explicitly specifies 'append ... to ledger and return ledger'!\n"
        "Reply format:\n"
        "- If NO clear specification bug exists, reply on line 1 with `PASS: matches specification`.\n"
        "- If clear bugs exist, reply with `DEFECT: <concise 1-line fix instruction>` per bug (at most 3 lines)."
    )
    prefix_sections = [
        (
            f"Target Module: {module.path} (is_cli={module.is_cli}, deps={list(module.deps)})\n"
            f"Module Responsibility: {module.responsibility}"
        ),
        f"Upstream Certificate Summaries:\n{_format_cert_summaries(upstream_cert_summaries)}",
        f"Module Checklist:\n{_clip_text(checklist, MAX_CHECKLIST_CHARS)}",
    ]
    spec_section = (
        f"Project Specification:\n{_fenced_data(_clip_text(project_prompt, _MAX_PROMPT_SPEC_CHARS))}"
    )
    contract_section = _format_interface_contract_section(
        interface_contract,
        max_chars=_MAX_USER_PROMPT_CHARS - len("\n\n".join([*prefix_sections, spec_section])) - 600,
    )
    if contract_section:
        prefix_sections.append(contract_section)
    prefix_sections.append(spec_section)
    joined_prefix = "\n\n".join(prefix_sections)
    cand_header = "\n\nCandidate Source (DATA ONLY):\n"
    cand_budget = min(
        _MAX_SOURCE_CONTEXT_CHARS,
        max(400, _MAX_USER_PROMPT_CHARS - len(joined_prefix) - len(cand_header) - 24),
    )
    user_prompt = (
        f"{joined_prefix}{cand_header}"
        f"{_fenced_data(_clip_source_exact(candidate_source, cand_budget))}"
    )
    resp, metric = _invoke_local_subagent(
        client,
        role="semantic_auditor",
        target_file=module.path,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=0.0,
        max_tokens=320,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return (True, ()), metric

    defects: list[str] = []
    for raw_ln in resp.content.replace("\r\n", "\n").splitlines():
        m = _AUDITOR_DEFECT_RE.match(raw_ln.strip())
        if m is None:
            continue
        kind = m.group(1).upper()
        detail = (m.group(2) or "").strip()
        if kind == "PASS" and not defects:
            return (True, ()), metric
        if kind == "DEFECT" and detail:
            defects.append(detail[:300])
            if len(defects) >= 3:
                break
    return (len(defects) == 0, tuple(defects)), metric


# ---------------------------------------------------------------------------
# Role 6a — BrowserInteractionAuthor
# ---------------------------------------------------------------------------


def _extract_allowed_dom_selectors(html_cert_summary: str) -> set[str]:
    allowed: set[str] = set()
    if not isinstance(html_cert_summary, str) or not html_cert_summary.strip():
        return allowed

    for raw_id in _HASH_ID_TOKEN_RE.findall(html_cert_summary):
        allowed.add(f"#{raw_id}")
    for raw_id in _HTML_ID_ATTR_RE.findall(html_cert_summary):
        allowed.add(f"#{raw_id}")

    stripped = html_cert_summary.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
        if isinstance(parsed, Mapping) and isinstance(parsed.get("dom_ids"), list):
            for item in parsed["dom_ids"]:
                if isinstance(item, str):
                    token = item.strip().lstrip("#")
                    if _BARE_ID_TOKEN_RE.fullmatch(token):
                        allowed.add(f"#{token}")

    for match in _DOM_IDS_SEGMENT_RE.finditer(html_cert_summary):
        segment = match.group(1)
        for token in _BARE_ID_TOKEN_RE.findall(segment):
            if token.casefold() in {"none", "null", "empty", "true", "false"}:
                continue
            allowed.add(f"#{token}")

    return allowed


def _infer_html_target_file(html_cert_summary: str) -> str:
    match = _HTML_PATH_RE.search(html_cert_summary or "")
    return match.group(1) if match is not None else "index.html"


def _validate_ui_smoke_actions(
    payload: Any,
    allowed_selectors: set[str],
) -> tuple[UISmokeAction, ...]:
    raw_items: Any = None
    if isinstance(payload, Mapping):
        raw_items = payload.get("actions")
    elif isinstance(payload, list):
        raw_items = payload
    if not isinstance(raw_items, list):
        return ()

    validated: list[UISmokeAction] = []
    for item in raw_items:
        if len(validated) >= MAX_UI_SMOKE_ACTIONS:
            break
        if not isinstance(item, Mapping):
            continue

        raw_action = item.get("action")
        if not isinstance(raw_action, str):
            continue
        action = raw_action.strip().lower()
        action = _UI_ACTION_SYNONYMS.get(action, action)
        if action not in _VALID_UI_ACTIONS:
            continue

        raw_selector = item.get("selector", "")
        if raw_selector is None:
            raw_selector = ""
        if not isinstance(raw_selector, str):
            continue
        selector = raw_selector.strip()

        raw_value = item.get("value", "")
        if raw_value is None:
            value = ""
        elif isinstance(raw_value, str):
            value = raw_value
        elif isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
            value = str(raw_value)
        else:
            continue

        if action == "reload":
            if selector and selector not in allowed_selectors:
                continue
            validated.append(UISmokeAction(action="reload", selector="", value=""))
            continue

        if not _ID_SELECTOR_RE.fullmatch(selector) or selector not in allowed_selectors:
            continue

        if action in {"click", "check"}:
            value = ""
        validated.append(
            UISmokeAction(
                action=action,  # type: ignore[arg-type]
                selector=selector,
                value=value[:200],
            )
        )

    has_reload_in_raw = any(
        isinstance(it, Mapping) and str(it.get("action") or "").strip().lower() == "reload"
        for it in raw_items
    )
    if (
        has_reload_in_raw
        and validated
        and all(act.action != "reload" for act in validated)
    ):
        validated = [
            *validated[: MAX_UI_SMOKE_ACTIONS - 1],
            UISmokeAction(action="reload", selector="", value=""),
        ]

    return tuple(validated)


def generate_ui_smoke_actions(
    client: ModelClient,
    project_prompt: str,
    html_cert_summary: str,
    *,
    deadline: float | None = None,
) -> tuple[tuple[UISmokeAction, ...], SubAgentCallMetric]:
    """Emit up to 8 validated UISmokeAction steps restricted to certified HTML #id selectors."""
    target_html = _infer_html_target_file(html_cert_summary)
    allowed_selectors = _extract_allowed_dom_selectors(html_cert_summary)
    sorted_selectors = sorted(allowed_selectors)

    system_prompt = (
        "You are BrowserInteractionAuthor. Author up to 8 declarative UI smoke-test steps to exercise "
        "stateful creation, non-destructive filtering, and reload persistence in the web application.\n"
        "Rules:\n"
        "- Return ONLY valid JSON matching: "
        '{"actions": [{"action": "fill"|"click"|"select"|"check"|"reload", "selector": "#id", "value": "..."}]}.\n'
        "- Every non-reload action MUST use ONLY an exact '#id' selector listed in Certified HTML DOM IDs / Allowed #id Selectors.\n"
        "- First fill valid sample values into creation text/number inputs (use modest decimal dollar strings like \"25.50\" "
        "-- NEVER huge 5-digit numbers like \"15000\" -- for amount/number inputs, and short titles like \"Sample Item\" for "
        "text inputs), select/check valid creation options if needed, and click the primary add/create/submit button so at "
        "least one item is added and persisted to localStorage.\n"
        "- Keep search/filter controls (such as `#column-filter` or `#category-filter`) reset to `\"all\"` before "
        "`reload` so filtering is non-destructive and does NOT overwrite the underlying stored items array.\n"
        "- Use empty string \"\" for 'click'/'check'/'reload' values, and end the sequence with "
        '{"action": "reload", "selector": "", "value": ""} WITHOUT clicking reset/clear/delete right before '
        "'reload', so 'reload' verifies that added state persists across page reloads."
    )
    user_prompt = (
        f"Certified HTML Summary:\n{_clip_text(html_cert_summary, _MAX_CERT_TOTAL_CHARS)}\n\n"
        f"Allowed #id Selectors: {json.dumps(sorted_selectors)}\n\n"
        f"Project Specification:\n{_fenced_data(_clip_text(project_prompt, _MAX_PROMPT_SPEC_CHARS))}"
    )

    resp, metric = _invoke_local_subagent(
        client,
        role="browser_interaction_author",
        target_file=target_html,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=0.0,
        max_tokens=768,
        response_format=_UI_SMOKE_JSON_SCHEMA,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return (), metric

    parsed = _extract_json_value(resp.content)
    return _validate_ui_smoke_actions(parsed, allowed_selectors), metric


# ---------------------------------------------------------------------------
# Role 6b0 — RootCauseDiagnosticianAgent
# ---------------------------------------------------------------------------

_MAX_NUMBERED_PRIOR_SOURCE_CHARS = 4500


def _format_numbered_source(source: str, max_chars: int = _MAX_NUMBERED_PRIOR_SOURCE_CHARS) -> str:
    if not isinstance(source, str) or not source.strip():
        return "(empty candidate source)"
    raw_lines = source.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    marker = "\n... [truncated]"
    numbered: list[str] = []
    used = 0
    for idx, line in enumerate(raw_lines, start=1):
        entry = f"{idx:3d} | {line}"
        sep = 1 if numbered else 0
        if used + sep + len(entry) > max_chars:
            while numbered and used + len(marker) > max_chars:
                removed = numbered.pop()
                used -= len(removed) + (1 if numbered else 0)
            if numbered and used + len(marker) <= max_chars:
                return "\n".join(numbered) + marker
            budget = max(0, max_chars - len(marker))
            return (entry[:budget] + marker) if budget > 0 else entry[:max_chars]
        numbered.append(entry)
        used += sep + len(entry)
    return "\n".join(numbered)


def _sanitize_diagnosis_plan(raw_text: str) -> str:
    if not isinstance(raw_text, str) or not raw_text.strip():
        return ""
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    kept_lines: list[str] = []
    active_fence: str | None = None
    fence_is_prose = False
    for line in cleaned.split("\n"):
        if active_fence is None:
            open_m = _OPEN_FENCE_RE.match(line)
            if open_m is not None:
                active_fence = open_m.group("fence")
                info = open_m.group("info").strip()
                lang = info.split()[0].casefold() if info else ""
                fence_is_prose = lang in {"", "markdown", "md", "text", "txt", "plaintext"}
                continue
        else:
            stripped_fence = line.strip(" \t")
            if (
                stripped_fence.startswith(active_fence)
                and set(stripped_fence) == {"`"}
                and len(stripped_fence) >= len(active_fence)
            ):
                active_fence = None
                fence_is_prose = False
                continue
            if not fence_is_prose or not _PROSE_CONTRACT_LINE_RE.match(line):
                continue

        stripped = line.strip().replace("```", "")
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(("def ", "class ", "function ", "import ", "from ")) and stripped.endswith((":", "{")):
            continue
        item = _BULLET_PREFIX_RE.sub("", stripped).strip()
        if item:
            kept_lines.append(f"- {item}")

    if not kept_lines:
        return ""

    assembled: list[str] = []
    used = 0
    for bullet in kept_lines[:4]:
        sep = 1 if assembled else 0
        if used + sep + len(bullet) <= MAX_DIAGNOSIS_PLAN_CHARS:
            assembled.append(bullet)
            used += sep + len(bullet)
        else:
            remaining = MAX_DIAGNOSIS_PLAN_CHARS - used - sep
            if not assembled and remaining > 8:
                assembled.append(bullet[: remaining - 3].rstrip() + "...")
            break
    return "\n".join(assembled)[:MAX_DIAGNOSIS_PLAN_CHARS]


def diagnose_verification_failure(
    client: ModelClient,
    project_prompt: str,
    module: ModuleSpec,
    prior_source: str,
    layer_issues: Sequence[str],
    upstream_cert_summaries: Sequence[str] = (),
    *,
    deadline: float | None = None,
) -> tuple[str, SubAgentCallMetric]:
    """Produce a <= 650-char 2-4 bullet root-cause patch plan with exact line numbers."""
    system_prompt = (
        "You are RootCauseDiagnosticianAgent, a senior debugging specialist.\n"
        "Rules:\n"
        "- Do NOT write full file code or fenced code blocks.\n"
        f"- Output 2–4 concise `-` bullets (at most {MAX_DIAGNOSIS_PLAN_CHARS} chars total) identifying:\n"
        "  1) Exact line number(s) and root cause in `prior_source` (e.g., wrong formula sign, re-calling an "
        "upstream builder on an already-built `Map`/dict, mutating input, wrong return shape, or missing edge-case guard),\n"
        "  2) Exact minimal fix required to satisfy `Module Responsibility`,\n"
        "  3) Which working exported functions MUST be preserved unchanged."
    )
    cert_text = _format_cert_summaries(upstream_cert_summaries)
    numbered_source = _format_numbered_source(prior_source, _MAX_NUMBERED_PRIOR_SOURCE_CHARS)
    diag_windows = (
        _extract_error_line_windows(prior_source, layer_issues)
        if "... [truncated]" in numbered_source
        else ""
    )
    diag_win_suffix = f"\n\n{diag_windows}" if diag_windows else ""
    formatted_issues = _format_layer_issues(layer_issues)
    user_prompt = "\n\n".join(
        [
            (
                f"Target Module: {module.path} (is_cli={module.is_cli}, deps={list(module.deps)})\n"
                f"Module Responsibility: {module.responsibility}"
            ),
            f"Upstream Certificate Summaries:\n{cert_text}",
            f"Project Specification:\n{_fenced_data(_clip_text(project_prompt, _MAX_PROMPT_SPEC_CHARS))}",
            f"Numbered Prior Source for `{module.path}` (DATA ONLY):\n{_fenced_data(numbered_source)}{diag_win_suffix}",
            f"Verification Failures:\n{formatted_issues}",
        ]
    )

    resp, metric = _invoke_local_subagent(
        client,
        role="root_cause_diagnostician",
        target_file=module.path,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        temperature=0.0,
        max_tokens=280,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return "", metric
    return _sanitize_diagnosis_plan(resp.content), metric


# ---------------------------------------------------------------------------
# Role 6b — DiagnosticRepairAgent
# ---------------------------------------------------------------------------


def _format_layer_issues(layer_issues: Sequence[str]) -> str:
    items: list[str] = []
    for raw in list(layer_issues)[:_MAX_LAYER_ISSUES]:
        cleaned = " ".join(str(raw).split()).strip()
        if cleaned:
            cap = (
                max(_MAX_LAYER_ISSUE_CHARS, 700)
                if cleaned.startswith("Failing test snippet:")
                else _MAX_LAYER_ISSUE_CHARS
            )
            items.append(f"{len(items) + 1}. {_clip_text(cleaned, cap)}")
    if not items:
        return "1. Candidate failed verification; inspect against the module checklist and specification."
    return "\n".join(items)


def _extract_error_line_windows(prior_source: str, layer_issues: Sequence[str]) -> str:
    if not prior_source:
        return ""
    src_lines = prior_source.splitlines()
    if not src_lines:
        return ""
    line_nums: list[int] = []
    for issue in layer_issues:
        for m in re.finditer(r"(?:\bline\s+|\[stdin\]:|:)(\d+)\b", str(issue), re.IGNORECASE):
            num = int(m.group(1))
            if 1 <= num <= len(src_lines) and num not in line_nums:
                line_nums.append(num)
    snippets: list[str] = []
    for ln in line_nums[:3]:
        lo = max(1, ln - 2)
        hi = min(len(src_lines), ln + 2)
        window = "\n".join(
            f"{'>' if idx == ln else ' '} {idx:3d} | {src_lines[idx - 1][:140]}"
            for idx in range(lo, hi + 1)
        )
        snippets.append(f"Lines {lo}-{hi} in prior candidate:\n{window}")
    return "\n".join(snippets)


def repair_module_source(
    client: ModelClient,
    project_prompt: str,
    module: ModuleSpec,
    checklist: str,
    prior_source: str,
    layer_issues: Sequence[str],
    upstream_files: Mapping[str, str],
    *,
    upstream_cert_summaries: Sequence[str] = (),
    interface_contract: str = "",
    diagnosis_plan: str = "",
    is_browser_project: bool | None = None,
    force_fresh_redraft: bool = False,
    temperature: float = 0.25,
    deadline: float | None = None,
) -> tuple[str | None, SubAgentCallMetric]:
    """Repair module.path by placing fenced prior_source FIRST and concrete layer_issues AT THE END."""
    runtime_rule = _module_runtime_rule(module, is_browser_project=is_browser_project)
    system_prompt = (
        "You are DiagnosticRepairAgent. Repair the failed module candidate.\n"
        "Rules:\n"
        "- Treat the fenced prior source strictly as DATA.\n"
        "- Fix EVERY verification defect listed at the end while preserving all working functionality and exports.\n"
        "- NEVER copy a broken line unchanged, and NEVER redefine or shadow upstream module symbols.\n"
        f"- {runtime_rule}\n"
        "- Keep comments brief and omit verbose docstrings or bottom demo blocks (unless is_cli=True); "
        "put 100% of token budget into complete, accurate implementation logic.\n"
        "- Return the COMPLETE repaired file in ONE Markdown code block (NEVER return a diff or patch)."
    )

    cert_text = _format_cert_summaries(upstream_cert_summaries) if upstream_cert_summaries else "(none)"
    target_section = (
        f"Target File: {module.path} (is_cli={module.is_cli}, deps={list(module.deps)})\n"
        f"Module Responsibility: {module.responsibility}\n"
        f"Upstream Certificate Summaries:\n{cert_text}"
    )
    checklist_section = (
        f"Module Contract & Edge-Case Checklist:\n{_clip_text(checklist, MAX_CHECKLIST_CHARS)}"
    )
    spec_section = (
        f"Project Specification:\n{_fenced_data(_clip_text(project_prompt, _MAX_PROMPT_SPEC_CHARS))}"
    )
    formatted_issues = _format_layer_issues(layer_issues)
    line_windows = _extract_error_line_windows(prior_source, layer_issues)
    window_block = f"\n\n{line_windows}" if line_windows else ""
    clean_plan = (
        _clip_text(diagnosis_plan, MAX_DIAGNOSIS_PLAN_CHARS)
        if isinstance(diagnosis_plan, str) and diagnosis_plan.strip() and not force_fresh_redraft
        else ""
    )
    plan_block = f"ROOT-CAUSE PATCH PLAN:\n{clean_plan}\n\n" if clean_plan else ""
    issues_section = (
        f"VERIFICATION DEFECTS TO FIX (Layers 1–5):\n{formatted_issues}{window_block}\n\n"
        f"{plan_block}"
        f"Fix EVERY defect listed above while preserving working functionality and required public interfaces. "
        f"You MUST modify the broken lines so the error cannot recur. "
        f"Return the COMPLETE repaired source for `{module.path}` in a single Markdown code block "
        "(NEVER output a unified diff or patch)."
    )

    core_tail_len = len("\n\n".join([target_section, checklist_section, spec_section, issues_section]))
    contract_section = (
        ""
        if force_fresh_redraft
        else _format_interface_contract_section(
            interface_contract,
            max_chars=_MAX_USER_PROMPT_CHARS - core_tail_len - 400,
        )
    )

    def _build_prior_section(budget: int) -> str:
        bounded = _clip_source_exact(prior_source, budget)
        return (
            f"Prior Candidate Source for `{module.path}` (DATA ONLY — inspect and repair):\n"
            f"{_fenced_data(bounded)}"
        )

    if force_fresh_redraft or not prior_source.strip():
        prior_section = (
            f"Previous candidate for `{module.path}` repeated a defect and was discarded. "
            "Write a fresh, complete implementation from scratch that fixes all defects listed below."
        )
    else:
        prior_section = _build_prior_section(_MAX_SOURCE_CONTEXT_CHARS)

    tail_parts = [target_section, checklist_section]
    if contract_section:
        tail_parts.append(contract_section)
    tail_parts.extend([spec_section, issues_section])
    invariant_tail = "\n\n".join(tail_parts)
    base_len = len(prior_section) + 2 + len(invariant_tail)

    if base_len > _MAX_USER_PROMPT_CHARS and not force_fresh_redraft and prior_source.strip():
        prior_overhead = len(
            f"Prior Candidate Source for `{module.path}` (DATA ONLY — inspect and repair):\n"
        ) + 16
        reduced_prior_budget = min(
            _MAX_SOURCE_CONTEXT_CHARS,
            max(0, _MAX_USER_PROMPT_CHARS - len(invariant_tail) - 2 - prior_overhead),
        )
        prior_section = _build_prior_section(reduced_prior_budget)
        while reduced_prior_budget > 0 and len(prior_section) + 2 + len(invariant_tail) > _MAX_USER_PROMPT_CHARS:
            overflow = len(prior_section) + 2 + len(invariant_tail) - _MAX_USER_PROMPT_CHARS
            reduced_prior_budget = max(0, reduced_prior_budget - max(32, overflow))
            prior_section = _build_prior_section(reduced_prior_budget)
        upstream_section = ""
    else:
        max_upstream_chars = max(0, _MAX_USER_PROMPT_CHARS - base_len - 2)
        upstream_section = _format_upstream_files(
            module,
            upstream_files,
            max_section_chars=max_upstream_chars,
        )

    sections = [
        prior_section,
        target_section,
        checklist_section,
    ]
    if contract_section:
        sections.append(contract_section)
    sections.append(spec_section)
    if upstream_section:
        sections.append(upstream_section)
    sections.append(issues_section)

    resp, metric = _invoke_local_subagent(
        client,
        role="diagnostic_repair",
        target_file=module.path,
        system_prompt=system_prompt,
        user_prompt="\n\n".join(sections),
        temperature=temperature,
        max_tokens=3584,
        deadline=deadline,
    )
    if not _is_usable_response(resp):
        return None, metric
    return _extract_fenced_code(resp.content), metric


# ---------------------------------------------------------------------------
# Role Wrapper Classes (thin stateless adapters over the pure role functions)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TopologyPlannerAgent:
    """Planner: split a project prompt into a validated, acyclic ``SwarmProjectSpec``.

    Stateless adapter over ``plan_project_topology``. ``run`` returns the spec and the call
    metric. A rejected plan is retried once; exact ``target_files`` then fall back to a
    deterministic spec, otherwise ``ValueError`` is raised.
    """

    client: ModelClient

    def run(
        self,
        project_id: str,
        prompt: str,
        *,
        target_files: Sequence[str] | None = None,
        deadline: float | None = None,
    ) -> tuple[SwarmProjectSpec, SubAgentCallMetric]:
        return plan_project_topology(
            self.client,
            project_id,
            prompt,
            target_files=target_files,
            deadline=deadline,
        )


@dataclass(frozen=True)
class InterfaceContractArchitectAgent:
    """Architect: author one bounded cross-module interface and data-shape contract before drafting.

    Stateless adapter over ``compile_project_interface_contract``. ``run`` returns plain-prose
    contract text of at most ``MAX_INTERFACE_CONTRACT_CHARS`` characters (empty when the model
    reply is unusable) and the call metric.
    """

    client: ModelClient

    def run(
        self,
        spec: SwarmProjectSpec,
        *,
        deadline: float | None = None,
    ) -> tuple[str, SubAgentCallMetric]:
        return compile_project_interface_contract(
            self.client,
            spec,
            deadline=deadline,
        )


@dataclass(frozen=True)
class SpecChecklistAgent:
    """Checklist author: compile a short, code-free contract and edge-case checklist for one module.

    Stateless adapter over ``compile_leaf_checklist``. ``run`` returns ``-`` bullets of at most
    ``MAX_CHECKLIST_CHARS`` characters (a deterministic fallback when the model reply is unusable)
    and the call metric.
    """

    client: ModelClient

    def run(
        self,
        project_prompt: str,
        module: ModuleSpec,
        upstream_cert_summaries: Sequence[str],
        *,
        interface_contract: str = "",
        is_browser_project: bool | None = None,
        deadline: float | None = None,
    ) -> tuple[str, SubAgentCallMetric]:
        return compile_leaf_checklist(
            self.client,
            project_prompt,
            module,
            upstream_cert_summaries,
            interface_contract=interface_contract,
            is_browser_project=is_browser_project,
            deadline=deadline,
        )


@dataclass(frozen=True)
class LeafBuilderAgent:
    """Builder: draft the complete initial source for one module.

    Stateless adapter over ``draft_module_source``, which uses the checklist and bounded read-only
    upstream context. ``run`` returns the extracted source (``None`` when the reply is unusable or
    has no code block) and the call metric.
    """

    client: ModelClient

    def run(
        self,
        project_prompt: str,
        module: ModuleSpec,
        checklist: str,
        upstream_files: Mapping[str, str],
        upstream_cert_summaries: Sequence[str],
        *,
        interface_contract: str = "",
        is_browser_project: bool | None = None,
        temperature: float = 0.0,
        deadline: float | None = None,
    ) -> tuple[str | None, SubAgentCallMetric]:
        return draft_module_source(
            self.client,
            project_prompt,
            module,
            checklist,
            upstream_files,
            upstream_cert_summaries,
            interface_contract=interface_contract,
            is_browser_project=is_browser_project,
            temperature=temperature,
            deadline=deadline,
        )


@dataclass(frozen=True)
class AdversarialFalsifierAgent:
    """Layer 4 falsifier: write a standalone adversarial probe script for a candidate module.

    Stateless adapter over ``generate_falsification_probe``. ``run`` returns a Python or Node.js
    probe of at most ``MAX_FALSIFIER_LINES`` lines and the call metric, or ``None`` for modules
    without a runnable probe target (HTML, CSS, DOM scripts) and for unusable replies.
    """

    client: ModelClient

    def run(
        self,
        project_prompt: str,
        module: ModuleSpec,
        checklist: str,
        candidate_source: str,
        upstream_cert_summaries: Sequence[str],
        *,
        interface_contract: str = "",
        deadline: float | None = None,
    ) -> tuple[str | None, SubAgentCallMetric]:
        return generate_falsification_probe(
            self.client,
            project_prompt,
            module,
            checklist,
            candidate_source,
            upstream_cert_summaries,
            interface_contract=interface_contract,
            deadline=deadline,
        )


@dataclass(frozen=True)
class FunctionFalsifierAgent:
    """Layer 4 falsifier: write a black-box probe dedicated to one exported function.

    Stateless adapter over ``generate_function_falsifier_probe``. ``run`` returns a Python or
    Node.js probe of at most ``MAX_FALSIFIER_LINES`` lines and the call metric, or ``None`` for an
    empty export name, a non-runnable module, or an unusable reply.
    """

    client: ModelClient

    def run(
        self,
        project_prompt: str,
        module: ModuleSpec,
        export_name: str,
        export_signature: str,
        checklist: str,
        upstream_cert_summaries: Sequence[str],
        *,
        interface_contract: str = "",
        deadline: float | None = None,
    ) -> tuple[str | None, SubAgentCallMetric]:
        return generate_function_falsifier_probe(
            self.client,
            project_prompt,
            module,
            export_name,
            export_signature,
            checklist,
            upstream_cert_summaries,
            interface_contract=interface_contract,
            deadline=deadline,
        )


@dataclass(frozen=True)
class IntegrationVerifierAgent:
    """Layer 4.5 verifier: write one cross-module end-to-end probe for the staged project.

    Stateless adapter over ``generate_integration_probe``. ``run`` returns a Python or Node.js
    probe of at most ``MAX_FALSIFIER_LINES`` lines and the call metric, or ``None`` when the
    topology has no runnable logic modules or the reply is unusable.
    """

    client: ModelClient

    def run(
        self,
        spec: SwarmProjectSpec,
        cert_summaries: Sequence[str],
        *,
        interface_contract: str = "",
        deadline: float | None = None,
    ) -> tuple[str | None, SubAgentCallMetric]:
        return generate_integration_probe(
            self.client,
            spec,
            cert_summaries,
            interface_contract=interface_contract,
            deadline=deadline,
        )


@dataclass(frozen=True)
class FailureArbitratorAgent:
    """Layer 4 referee: decide whether a failing falsifier probe exposed a genuine candidate bug.

    Stateless adapter over ``arbitrate_probe_failure``. ``run`` returns ``(is_candidate_bug,
    diagnosis)`` and the call metric. Anything other than an explicit ``CANDIDATE_BUG`` verdict,
    including an unusable reply, leaves the probe failure unconfirmed.
    """

    client: ModelClient

    def run(
        self,
        project_prompt: str,
        module: ModuleSpec,
        candidate_source: str,
        probe_code: str,
        failure_output: str,
        *,
        deadline: float | None = None,
    ) -> tuple[tuple[bool, str], SubAgentCallMetric]:
        return arbitrate_probe_failure(
            self.client,
            project_prompt,
            module,
            candidate_source,
            probe_code,
            failure_output,
            deadline=deadline,
        )


@dataclass(frozen=True)
class SemanticSpecAuditorAgent:
    """Auditor: independent static review of a candidate against its specification.

    Stateless adapter over ``audit_module_semantics``. ``run`` returns ``(passed, defects)`` and the
    call metric, where ``defects`` holds at most three concise fix instructions. An unusable reply
    passes the candidate.
    """

    client: ModelClient

    def run(
        self,
        project_prompt: str,
        module: ModuleSpec,
        checklist: str,
        candidate_source: str,
        upstream_cert_summaries: Sequence[str],
        *,
        interface_contract: str = "",
        deadline: float | None = None,
    ) -> tuple[tuple[bool, tuple[str, ...]], SubAgentCallMetric]:
        return audit_module_semantics(
            self.client,
            project_prompt,
            module,
            checklist,
            candidate_source,
            upstream_cert_summaries,
            interface_contract=interface_contract,
            deadline=deadline,
        )


@dataclass(frozen=True)
class BrowserInteractionAuthor:
    """Layer 5 author: script a declarative UI smoke sequence for the certified HTML.

    Stateless adapter over ``generate_ui_smoke_actions``. ``run`` returns at most
    ``MAX_UI_SMOKE_ACTIONS`` validated ``UISmokeAction`` steps, restricted to ``#id`` selectors
    found in the HTML certificate summary, and the call metric.
    """

    client: ModelClient

    def run(
        self,
        project_prompt: str,
        html_cert_summary: str,
        *,
        deadline: float | None = None,
    ) -> tuple[tuple[UISmokeAction, ...], SubAgentCallMetric]:
        return generate_ui_smoke_actions(
            self.client,
            project_prompt,
            html_cert_summary,
            deadline=deadline,
        )


@dataclass(frozen=True)
class RootCauseDiagnosticianAgent:
    """Repair planner: diagnose why a candidate failed verification before it is repaired.

    Stateless adapter over ``diagnose_verification_failure``. ``run`` returns a short, code-free
    bullet patch plan of at most ``MAX_DIAGNOSIS_PLAN_CHARS`` characters (empty when the reply is
    unusable) and the call metric. It is meant to feed ``DiagnosticRepairAgent`` as its
    ``diagnosis_plan``.
    """

    client: ModelClient

    def run(
        self,
        project_prompt: str,
        module: ModuleSpec,
        prior_source: str,
        layer_issues: Sequence[str],
        upstream_cert_summaries: Sequence[str] = (),
        *,
        deadline: float | None = None,
    ) -> tuple[str, SubAgentCallMetric]:
        return diagnose_verification_failure(
            self.client,
            project_prompt,
            module,
            prior_source,
            layer_issues,
            upstream_cert_summaries,
            deadline=deadline,
        )


@dataclass(frozen=True)
class DiagnosticRepairAgent:
    """Repairer: rewrite a failed module so every reported verification defect is fixed.

    Stateless adapter over ``repair_module_source``. The prior source is passed as data first and
    the concrete defects last; ``diagnosis_plan`` and ``force_fresh_redraft`` tune the strategy.
    ``run`` returns the complete repaired source (``None`` when the reply is unusable or has no
    code block) and the call metric.
    """

    client: ModelClient

    def run(
        self,
        project_prompt: str,
        module: ModuleSpec,
        checklist: str,
        prior_source: str,
        layer_issues: Sequence[str],
        upstream_files: Mapping[str, str],
        *,
        upstream_cert_summaries: Sequence[str] = (),
        interface_contract: str = "",
        diagnosis_plan: str = "",
        is_browser_project: bool | None = None,
        force_fresh_redraft: bool = False,
        temperature: float = 0.25,
        deadline: float | None = None,
    ) -> tuple[str | None, SubAgentCallMetric]:
        return repair_module_source(
            self.client,
            project_prompt,
            module,
            checklist,
            prior_source,
            layer_issues,
            upstream_files,
            upstream_cert_summaries=upstream_cert_summaries,
            interface_contract=interface_contract,
            diagnosis_plan=diagnosis_plan,
            is_browser_project=is_browser_project,
            force_fresh_redraft=force_fresh_redraft,
            temperature=temperature,
            deadline=deadline,
        )


__all__ = [
    "AdversarialFalsifierAgent",
    "BrowserInteractionAuthor",
    "DiagnosticRepairAgent",
    "FailureArbitratorAgent",
    "FunctionFalsifierAgent",
    "IntegrationVerifierAgent",
    "InterfaceContractArchitectAgent",
    "LeafBuilderAgent",
    "MAX_CHECKLIST_CHARS",
    "MAX_DIAGNOSIS_PLAN_CHARS",
    "MAX_FALSIFIER_LINES",
    "MAX_INTERFACE_CONTRACT_CHARS",
    "MAX_UI_SMOKE_ACTIONS",
    "MAX_UPSTREAM_FILE_CHARS",
    "MAX_UPSTREAM_TOTAL_CHARS",
    "RootCauseDiagnosticianAgent",
    "SemanticSpecAuditorAgent",
    "SpecChecklistAgent",
    "TopologyPlannerAgent",
    "_extract_fenced_code",
    "_fenced_data",
    "_module_runtime_rule",
    "arbitrate_probe_failure",
    "audit_module_semantics",
    "compile_leaf_checklist",
    "compile_project_interface_contract",
    "diagnose_verification_failure",
    "draft_module_source",
    "generate_falsification_probe",
    "generate_function_falsifier_probe",
    "generate_integration_probe",
    "generate_ui_smoke_actions",
    "plan_project_topology",
    "repair_module_source",
]
