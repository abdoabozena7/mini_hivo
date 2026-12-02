"""Contract-completeness (kappa) scoring and decomposition guardrails for hybrid plans.

Implements the five-dimension contract-completeness law from
``dev_rules/orchestration_rules.md`` section 3 as pure, deterministic, stdlib-only
checks over host contracts. Nothing here calls a model, reads files, or mutates input.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, is_dataclass
import json
import math
import posixpath
import re
from typing import Any

from hivo.hybrid.dispatch_policy import LeafContract
from hivo.hybrid.swarm_types import ModuleSpec

KAPPA_TARGET_FLOOR = 0.90
_DIMENSIONS = 5
_MAX_WALK_DEPTH = 32

_CONCRETE_FILE_RE = re.compile(r"^[\w.\-]+(?:/[\w.\-]+)*\.[A-Za-z][A-Za-z0-9]{0,7}$")
_CALLABLE_RE = re.compile(r"\b[A-Za-z_$][\w$.]*\(([^\n]{0,240})\)")
_CLI_FLAG_RE = re.compile(r"(?:^|[\s`'\"(\[,])--[A-Za-z0-9][A-Za-z0-9_-]*")
_CLASS_OR_BRIDGE_RE = re.compile(r"\bclass\s+[A-Z]\w*\b|\bwindow\.[A-Za-z_$][\w$]*\b")
_DOM_ID_RE = re.compile(r"(?:^|[\s`'\"(\[,])#([A-Za-z][A-Za-z0-9_-]{2,})\b")
_HEX_COLOR_RE = re.compile(r"^[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{5})?$")
_IO_TYPE_RE = re.compile(
    r"->|=>|\b(?:dict|list|tuple|set|frozenset|float|int|str|bool|bytes|None|Optional"
    r"|Sequence|Mapping|Iterable|Callable|number|string|boolean|Array|Object|Promise"
    r"|Record|JSON)\b"
)
_BRACE_SCHEMA_RE = re.compile(r"\{\s*['\"A-Za-z_][^}]*\}")
_EDGE_RE = re.compile(
    r"\b[A-Za-z_]*(?:Error|Exception)\b|<=|>=|!=|\b0\b"
    r"|\b(?:empty|invalid|exit|exits|raises|raise|negative|paused|overlap|overlapping"
    r"|zero|nonzero|non-zero|boundary|clamp|clamped|missing|malformed|duplicate|cycle"
    r"|timeout|fallback|reject|rejects)\b",
    re.IGNORECASE,
)
_ORACLE_RE = re.compile(
    r"\b(?:unittest|pytest|run_file|run_command|verify_web_app"
    r"|returns|prints|exits|renders|raises|outputs|asserts)\b",
    re.IGNORECASE,
)

_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_BULLET_RE = re.compile(r"^(?:[-*+]\s|\d+[.)]\s|>\s)")
_PY_HEADER_RE = re.compile(
    r"^(?:async\s+def|def|class|if|elif|else|for|while|try|except|finally|with)\b.*:\s*$"
)
_JS_HEADER_RE = re.compile(
    r"^(?:(?:async\s+)?function\b.*|(?:if|for|while|switch)\s*\(.*\)|else|try|catch\b.*|finally)\s*\{\s*$"
)
_IMPORT_RE = re.compile(
    r"^(?:import\s+[\w.]+(?:\s+as\s+\w+)?$|from\s+[\w.]+\s+import\s+\S"
    r"|import\s+.+\s+from\s+['\"]|import\s+['\"]|export\s+(?:default|const|let|var|function|class)\b)"
)
_DECLARATION_RE = re.compile(r"^(?:const|let|var)\s+[\w${\[]")
_ASSIGNMENT_RE = re.compile(
    r"^[A-Za-z_$][\w$.\[\]'\"]*\s*(?:[-+*/%|&^]|//|\*\*|<<|>>)?=\s*[^=>\s]"
)
_CONTROL_RE = re.compile(
    r"^(?:return\b\s*\S|raise\s+[A-Z]\w*|throw\s+new\s|assert\s+\S|pass$|break;?$|continue;?$)"
)
_CALL_STATEMENT_RE = re.compile(
    r"^(?:print|console\.\w+|document\.\w+|window\.\w+|self\.\w+|[A-Za-z_$][\w$.]*)\s*\(.*\)\s*;?$"
)
_CLOSER_RE = re.compile(r"^[}\])]+[;,]?$")
_JS_STATEMENT_RE = re.compile(r"^[A-Za-z_$][\w$.\[\]()'\" ,+\-*/=<>!&|?:]*;\s*(?://.*)?$")

_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.DOTALL | re.IGNORECASE)
_SCRIPT_TYPE_RE = re.compile(r"""\btype\s*=\s*["']?([^"'\s>]+)""", re.IGNORECASE)
_DATA_SCRIPT_TYPES = ("application/json", "application/ld+json", "importmap", "speculationrules")


class ContractCompletenessError(ValueError):
    """A plan or leaf violates a contract-completeness guardrail."""

    def __init__(self, message: str, violations: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.violations = tuple(violations)


@dataclass(frozen=True)
class ContractIndicators:
    """The five binary contract-sealing dimensions of one leaf."""

    has_explicit_file_owner: bool = False
    has_callable_or_cli_signature: bool = False
    has_io_type_or_schema: bool = False
    has_edge_or_error_invariant: bool = False
    has_executable_oracle: bool = False

    @property
    def kappa(self) -> float:
        matched = sum(1 for item in fields(self) if getattr(self, item.name))
        return round(matched / _DIMENSIONS, 4)


def _is_concrete_file(path: object) -> bool:
    if not isinstance(path, str):
        return False
    text = path.strip().replace("\\", "/")
    if not text or text.startswith("/") or "://" in text or re.match(r"^[A-Za-z]:", text):
        return False
    normalized = posixpath.normpath(text)
    if normalized == ".." or normalized.startswith("../") or normalized != text.rstrip("/"):
        return False
    return bool(_CONCRETE_FILE_RE.match(normalized)) and not posixpath.basename(normalized).startswith(".")


def _has_signature(text: str) -> bool:
    if _CLI_FLAG_RE.search(text) or _CLASS_OR_BRIDGE_RE.search(text):
        return True
    if any(m.group(1).strip().lower() not in {"s", "es"} for m in _CALLABLE_RE.finditer(text)):
        return True
    return any(not _HEX_COLOR_RE.match(m.group(1)) for m in _DOM_ID_RE.finditer(text))


def _has_io_text(text: str) -> bool:
    return bool(_IO_TYPE_RE.search(text) or _BRACE_SCHEMA_RE.search(text))


def _text_of(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return "\n".join(f"{k}: {_text_of(v)}" for k, v in value.items())
    if isinstance(value, Iterable) and not isinstance(value, bytes):
        return "\n".join(_text_of(item) for item in value)
    return str(value)


def _nonblank(value: object) -> bool:
    return bool(_text_of(value).strip())


def _indicators_from_text(
    owners: Iterable[object], text: str, oracle_text: str | None = None
) -> ContractIndicators:
    return ContractIndicators(
        has_explicit_file_owner=any(_is_concrete_file(p) for p in owners),
        has_callable_or_cli_signature=_has_signature(text),
        has_io_type_or_schema=_has_io_text(text),
        has_edge_or_error_invariant=bool(_EDGE_RE.search(text)),
        has_executable_oracle=bool(_ORACLE_RE.search(text if oracle_text is None else oracle_text)),
    )


def _indicators_from_leaf(leaf: LeafContract) -> ContractIndicators:
    interfaces = tuple(leaf.interfaces)
    return ContractIndicators(
        has_explicit_file_owner=any(_is_concrete_file(p) for p in leaf.target_files),
        has_callable_or_cli_signature=any(_has_signature(i.signature) for i in interfaces),
        has_io_type_or_schema=any(
            _nonblank(i.input_schema) and _nonblank(i.output_schema) for i in interfaces
        ),
        has_edge_or_error_invariant=any(_nonblank(item) for item in leaf.invariants),
        has_executable_oracle=any(_nonblank(item) for item in leaf.check_ids),
    )


def _indicators_from_module(module: ModuleSpec) -> ContractIndicators:
    text = module.responsibility if isinstance(module.responsibility, str) else ""
    return _indicators_from_text((module.path,), text)


def _as_sequence(value: object) -> tuple[object, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or isinstance(value, Mapping):
        return (value,)
    if isinstance(value, Iterable):
        return tuple(value)
    return (value,)


def _first(mapping: Mapping[str, Any], *keys: str) -> object:
    for key in keys:
        if mapping.get(key) is not None:
            return mapping[key]
    return None


def _indicators_from_mapping(leaf: Mapping[str, Any]) -> ContractIndicators:
    owners = _as_sequence(
        _first(leaf, "target_files", "owned_mutation_paths", "scope_hint")
    ) or _as_sequence(leaf.get("path"))
    interfaces = _as_sequence(_first(leaf, "interfaces"))
    contract_value = _first(leaf, "interface_contract")
    goal = _text_of(_first(leaf, "responsibility", "goal"))
    done_when = _text_of(leaf.get("done_when"))
    invariants = _as_sequence(leaf.get("invariants"))
    checks = _as_sequence(_first(leaf, "check_ids", "verification_oracles"))

    iface_text = _text_of(interfaces) + "\n" + _text_of(contract_value)
    text = "\n".join(part for part in (goal, done_when, iface_text) if part.strip())

    signature = _has_signature(text)
    io_schema = _has_io_text(text) or (isinstance(contract_value, Mapping) and bool(contract_value))
    for item in interfaces:
        if isinstance(item, Mapping):
            signature = signature or _has_signature(_text_of(item.get("signature")))
            io_schema = io_schema or (
                _nonblank(item.get("input_schema")) and _nonblank(item.get("output_schema"))
            )
    edge = any(_nonblank(item) for item in invariants) or bool(
        _EDGE_RE.search("\n".join(part for part in (goal, done_when, _text_of(contract_value)) if part))
    )
    oracle = any(_nonblank(item) for item in checks) or bool(_ORACLE_RE.search(done_when))
    return ContractIndicators(
        has_explicit_file_owner=any(_is_concrete_file(p) for p in owners),
        has_callable_or_cli_signature=signature,
        has_io_type_or_schema=bool(io_schema),
        has_edge_or_error_invariant=edge,
        has_executable_oracle=oracle,
    )


def indicators_for_leaf(leaf: LeafContract | ModuleSpec | Mapping[str, Any]) -> ContractIndicators:
    """Return the five indicators for a ``LeafContract``, ``ModuleSpec`` or mapping."""
    if isinstance(leaf, LeafContract):
        return _indicators_from_leaf(leaf)
    if isinstance(leaf, ModuleSpec):
        return _indicators_from_module(leaf)
    if isinstance(leaf, Mapping):
        return _indicators_from_mapping(leaf)
    raise TypeError(
        f"leaf must be a LeafContract, ModuleSpec or Mapping, got {type(leaf).__name__}."
    )


def score_leaf_contract(leaf: LeafContract | ModuleSpec | Mapping[str, Any]) -> float:
    """Return contract completeness kappa in ``[0.0, 1.0]`` for one leaf."""
    return indicators_for_leaf(leaf).kappa


def summarize_plan_completeness(
    leaves: Iterable[LeafContract | ModuleSpec | Mapping[str, Any]],
) -> dict[str, Any]:
    """Summarize kappa across a plan; the floor applies to the weakest leaf."""
    if isinstance(leaves, (str, bytes, Mapping)):
        raise TypeError("leaves must be an iterable of leaf contracts.")
    items = getattr(leaves, "leaves", leaves)
    kappas = [score_leaf_contract(leaf) for leaf in items]
    if not kappas:
        return {
            "mean_kappa": 0.0,
            "min_kappa": 0.0,
            "leaf_kappas": [],
            "boundary_count": 0,
            "meets_target_floor": False,
        }
    return {
        "mean_kappa": round(sum(kappas) / len(kappas), 4),
        "min_kappa": min(kappas),
        "leaf_kappas": kappas,
        "boundary_count": len(kappas) - 1,
        "meets_target_floor": min(kappas) >= KAPPA_TARGET_FLOOR,
    }


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _is_code_line(lines: list[str], index: int, in_run: bool) -> bool:
    line = lines[index]
    stripped = line.strip()
    if not stripped or _BULLET_RE.match(stripped):
        return False
    if _PY_HEADER_RE.match(stripped) or _JS_HEADER_RE.match(stripped):
        # A bare signature line is a contract; only a header that opens a body is code.
        following = next((ln for ln in lines[index + 1 :] if ln.strip()), None)
        return in_run or (following is not None and _indent(following) > _indent(line))
    if _IMPORT_RE.match(stripped) or _DECLARATION_RE.match(stripped):
        return True
    if _CONTROL_RE.match(stripped) or _ASSIGNMENT_RE.match(stripped):
        return True
    if _JS_STATEMENT_RE.match(stripped):
        return True
    if in_run:
        return bool(
            _CLOSER_RE.match(stripped)
            or _CALL_STATEMENT_RE.match(stripped)
            or stripped.startswith(("#", "//"))
            or (_indent(line) >= 2 and stripped.endswith(","))
        )
    return False


def _is_pure_json(text: str) -> bool:
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        return isinstance(json.loads(stripped), (dict, list))
    except ValueError:
        return False


def _leakage_in_text(text: str) -> list[str]:
    if not text.strip() or _is_pure_json(text):
        return []
    found: list[str] = []
    for match in _FENCED_BLOCK_RE.finditer(text):
        body = match.group(1)
        if sum(1 for ln in body.splitlines() if ln.strip()) >= 4 and not _is_pure_json(body):
            found.append("fenced code block with 4 or more lines")

    lines = text.splitlines()
    streak = 0
    first = ""
    bridged = False
    for index, line in enumerate(lines):
        if not line.strip():
            if (
                streak
                and not bridged
                and index + 1 < len(lines)
                and _is_code_line(lines, index + 1, True)
            ):
                bridged = True
                continue
            streak, first, bridged = 0, "", False
            continue
        if _is_code_line(lines, index, streak > 0):
            if streak == 0:
                first = line.strip()[:60]
            streak += 1
            bridged = False
            if streak == 4:
                found.append(f"4 or more consecutive implementation lines starting at {first!r}")
        else:
            streak, first, bridged = 0, "", False
        if line.count(";") >= 4 and re.search(r"\b(?:const|let|var|return|function)\b", line):
            found.append(f"semicolon-packed implementation line {line.strip()[:60]!r}")
    return found


def _walk(value: object, label: str, depth: int, out: list[str]) -> None:
    if depth > _MAX_WALK_DEPTH or value is None:
        return
    if isinstance(value, str):
        out.extend(f"{label}: {item}" for item in _leakage_in_text(value))
    elif isinstance(value, bytes):
        return
    elif is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            _walk(getattr(value, item.name), f"{label}.{item.name}", depth + 1, out)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _walk(item, f"{label}.{key}", depth + 1, out)
    elif isinstance(value, Iterable):
        items = list(value)
        for position, item in enumerate(items):
            _walk(item, f"{label}[{position}]", depth + 1, out)
        if len(items) >= 4 and all(isinstance(item, str) for item in items):
            out.extend(f"{label}: {item}" for item in _leakage_in_text("\n".join(items)))


def find_code_leakage(plan_or_packet: object) -> list[str]:
    """Return every leaked-implementation violation found anywhere in a plan or packet."""
    violations: list[str] = []
    _walk(plan_or_packet, "plan", 0, violations)
    return violations


def validate_no_code_leakage(plan_or_packet: object) -> None:
    """Reject multi-line implementation bodies in plans or task packets (rules section 3.4).

    Single-line signatures, flags and short snippets remain valid contract language.
    """
    violations = find_code_leakage(plan_or_packet)
    if violations:
        raise ContractCompletenessError(
            "Anti-code-leakage violation: " + "; ".join(violations), violations
        )


def validate_single_syntax_leaf(
    path: str, content: str | bytes, *, enforce: bool = True
) -> None:
    """Reject inline multi-line ``<script>`` JavaScript inside HTML (rules section 3.3)."""
    if not enforce or not isinstance(path, str) or not path.lower().endswith((".html", ".htm")):
        return
    text = content.decode("utf-8") if isinstance(content, bytes) else content
    if not isinstance(text, str):
        raise TypeError("content must be str or bytes.")
    violations: list[str] = []
    for match in _SCRIPT_RE.finditer(text):
        attrs, body = match.group(1), match.group(2)
        type_match = _SCRIPT_TYPE_RE.search(attrs)
        if type_match and type_match.group(1).lower() in _DATA_SCRIPT_TYPES:
            continue
        if re.search(r"\bsrc\s*=", attrs, re.IGNORECASE) and not body.strip():
            continue
        body_lines = [ln for ln in body.splitlines() if ln.strip()]
        if len(body_lines) >= 2 or body.count(";") >= 3:
            violations.append(
                f"inline <script> with {max(len(body_lines), 1)} non-empty lines in {path}"
            )
    if violations:
        raise ContractCompletenessError(
            "Single-syntax leaf violation: move JavaScript into its own .js leaf "
            "and reference it with <script src>. " + "; ".join(violations),
            violations,
        )


def _probability(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number in [0.0, 1.0].")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError(f"{name} must be within [0.0, 1.0], got {value!r}.")
    return number


def predict_compositional_pass_probability(
    leaf_pass_rate: float,
    num_leaves: int,
    boundary_defect_rate: float,
    retry_recovery_rate: float = 0.0,
) -> float:
    """Estimate whole-plan pass probability.

    ``P = (1 - (1 - p) * (1 - r)) ** n * (1 - d) ** (n - 1)`` where retries recover
    leaf failures but never boundary defects.
    """
    if isinstance(num_leaves, bool) or not isinstance(num_leaves, int) or num_leaves < 1:
        raise ValueError(f"num_leaves must be an integer >= 1, got {num_leaves!r}.")
    pass_rate = _probability(leaf_pass_rate, "leaf_pass_rate")
    defect = _probability(boundary_defect_rate, "boundary_defect_rate")
    recovery = _probability(retry_recovery_rate, "retry_recovery_rate")
    effective_pass = 1.0 - (1.0 - pass_rate) * (1.0 - recovery)
    probability = effective_pass**num_leaves * (1.0 - defect) ** (num_leaves - 1)
    return round(max(0.0, min(1.0, probability)), 6)
