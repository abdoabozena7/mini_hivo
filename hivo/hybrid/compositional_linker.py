"""Deterministic zero-LLM Layer 1 (syntax/structural) and Layer 2 (cross-file linker) gates."""

from __future__ import annotations

import ast
import builtins
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
import html
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
import posixpath
import re
import symtable
from types import MappingProxyType
import warnings

from hivo.tools.syntax import check_syntax

from .swarm_types import ArtifactCertificate, LayerVerdict, ModuleSpec

__all__ = [
    "extract_artifact_certificate",
    "format_certificate_summary",
    "verify_compositional_links",
    "verify_declared_module_dependencies",
    "verify_spec_certificate_alignment",
]

_MAX_SUMMARY_CHARS = 800
_PURE_NOTE = "returns new value; caller must capture return value"

_PYTHON_IMPLICIT_NAMES = frozenset(dir(builtins)) | {
    "__name__",
    "__file__",
    "__doc__",
    "__package__",
    "__spec__",
    "__annotations__",
    "__builtins__",
    "__loader__",
    "__cached__",
    "__debug__",
    "__class__",
    "__module__",
    "__qualname__",
}

_PY_MUTATING_METHODS = frozenset({
    "append",
    "extend",
    "pop",
    "clear",
    "update",
    "sort",
    "insert",
    "remove",
    "reverse",
    "popitem",
})
_IMPURE_FUNC_NAME_PREFIXES = (
    "write",
    "save",
    "log",
    "print",
    "render",
    "emit",
    "delete_file",
    "deleteFile",
)
_PY_IMPURE_MODULE_ROOTS = frozenset({
    "fs",
    "document",
    "console",
    "process",
    "localStorage",
    "sessionStorage",
})
_PY_IMPURE_CALL_NAMES = frozenset({
    "open",
    "print",
    "Path",
    "fetch",
    "writeFileSync",
    "renameSync",
    "unlinkSync",
})
_PY_IMPURE_METHOD_NAMES = frozenset({
    "write",
    "writelines",
    "unlink",
    "replace",
    "open",
    "print",
    "Path",
    "fetch",
    "writeFileSync",
    "renameSync",
    "unlinkSync",
})
_JS_IMPURE_EFFECT_RE = re.compile(
    r"\b(?:fs|document|console|process)\s*\."
    r"|\b(?:writeFileSync|renameSync|unlinkSync|localStorage|sessionStorage)\b"
    r"|\b(?:fetch|open|print|Path)\s*\("
    r"|\.\s*(?:write_|write\s*\(|unlink\s*\(|replace\s*\()"
)

_JS_SUFFIXES = frozenset({".js", ".cjs", ".mjs"})
_HTML_SUFFIXES = frozenset({".html", ".htm"})
_VOID_HTML_TAGS = frozenset({
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
})
_P_IMPLIED_CLOSE_TAGS = frozenset({
    "address",
    "article",
    "aside",
    "blockquote",
    "details",
    "div",
    "dl",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hgroup",
    "hr",
    "main",
    "menu",
    "nav",
    "ol",
    "p",
    "pre",
    "search",
    "section",
    "table",
    "ul",
})
_P_SCOPE_BOUNDARIES = frozenset({
    "applet",
    "caption",
    "html",
    "marquee",
    "object",
    "table",
    "td",
    "template",
    "th",
})
_EXCLUDED_INPUT_TYPES = frozenset({"hidden", "submit", "button"})
_INTERACTIVE_HTML_TAGS = frozenset({"input", "select", "textarea", "button"})
_JS_SCRIPT_MIME_TYPES = frozenset({
    "",
    "module",
    "text/javascript",
    "application/javascript",
    "application/ecmascript",
    "text/ecmascript",
})

_JS_REGEX_PRECEDING_KEYWORDS = frozenset({
    "return",
    "case",
    "throw",
    "in",
    "of",
    "typeof",
    "void",
    "delete",
    "new",
    "yield",
    "await",
    "else",
    "do",
})
_JS_CONTROL_KEYWORDS = frozenset({
    "if",
    "for",
    "while",
    "switch",
    "catch",
    "function",
    "return",
    "typeof",
    "delete",
    "void",
    "throw",
    "new",
    "class",
    "extends",
    "super",
    "import",
    "export",
    "default",
    "else",
    "do",
    "try",
    "finally",
})
_JS_CONTINUATION_KEYWORDS = frozenset({
    "return",
    "throw",
    "yield",
    "await",
    "typeof",
    "void",
    "delete",
    "new",
    "in",
    "of",
    "instanceof",
    "case",
})
_JS_BUILTIN_OBJECT_METHODS = frozenset({
    "toString",
    "valueOf",
    "hasOwnProperty",
    "isPrototypeOf",
    "propertyIsEnumerable",
    "toLocaleString",
})
_PY_PURE_COMPARISON_BUILTINS = frozenset({
    "sum",
    "len",
    "min",
    "max",
    "set",
    "list",
    "tuple",
    "dict",
    "abs",
    "round",
    "sorted",
    "int",
    "str",
    "float",
    "bool",
    "any",
    "all",
})
_PY_TAUTOLOGY_COMPARE_OPS = (
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.Gt,
    ast.LtE,
    ast.GtE,
    ast.Is,
    ast.IsNot,
)

_JS_REQUIRE_SHADOWED_GLOBALS = frozenset({
    "Map",
    "Set",
    "WeakMap",
    "WeakSet",
    "Array",
    "Object",
    "Number",
    "String",
    "Boolean",
    "Promise",
    "Symbol",
    "BigInt",
    "Date",
    "RegExp",
    "Error",
    "TypeError",
    "RangeError",
    "SyntaxError",
    "JSON",
    "Math",
})
_JS_NON_CALL_KEYWORDS = frozenset({
    "if",
    "for",
    "while",
    "switch",
    "catch",
    "with",
    "function",
    "return",
    "throw",
    "typeof",
    "instanceof",
    "delete",
    "void",
    "new",
    "await",
    "yield",
    "import",
    "export",
    "default",
    "from",
    "as",
    "class",
    "extends",
    "super",
    "constructor",
    "get",
    "set",
    "async",
    "static",
    "in",
    "of",
    "case",
    "else",
    "do",
    "try",
    "finally",
})
_JS_STANDARD_GLOBALS = frozenset({
    "Object",
    "Array",
    "String",
    "Number",
    "Boolean",
    "Symbol",
    "BigInt",
    "Function",
    "Math",
    "Date",
    "RegExp",
    "Error",
    "TypeError",
    "RangeError",
    "SyntaxError",
    "ReferenceError",
    "URIError",
    "EvalError",
    "AggregateError",
    "SuppressedError",
    "Map",
    "Set",
    "WeakMap",
    "WeakSet",
    "WeakRef",
    "FinalizationRegistry",
    "Promise",
    "Proxy",
    "Reflect",
    "JSON",
    "Intl",
    "Iterator",
    "ArrayBuffer",
    "SharedArrayBuffer",
    "DataView",
    "Int8Array",
    "Uint8Array",
    "Uint8ClampedArray",
    "Int16Array",
    "Uint16Array",
    "Int32Array",
    "Uint32Array",
    "Float32Array",
    "Float64Array",
    "BigInt64Array",
    "BigUint64Array",
    "Buffer",
    "URL",
    "URLSearchParams",
    "TextEncoder",
    "TextDecoder",
    "AbortController",
    "AbortSignal",
    "Event",
    "CustomEvent",
    "EventTarget",
    "UIEvent",
    "MouseEvent",
    "KeyboardEvent",
    "PointerEvent",
    "FocusEvent",
    "InputEvent",
    "SubmitEvent",
    "WheelEvent",
    "DragEvent",
    "ClipboardEvent",
    "TouchEvent",
    "AnimationEvent",
    "TransitionEvent",
    "HashChangeEvent",
    "PopStateEvent",
    "StorageEvent",
    "MessageEvent",
    "ErrorEvent",
    "PromiseRejectionEvent",
    "ProgressEvent",
    "DOMException",
    "DOMMatrix",
    "DOMPoint",
    "DOMRect",
    "DOMQuad",
    "Headers",
    "Request",
    "Response",
    "FormData",
    "Blob",
    "File",
    "FileReader",
    "ReadableStream",
    "WritableStream",
    "TransformStream",
    "CompressionStream",
    "DecompressionStream",
    "ByteLengthQueuingStrategy",
    "CountQueuingStrategy",
    "Worker",
    "MessageChannel",
    "BroadcastChannel",
    "WebSocket",
    "EventSource",
    "XMLHttpRequest",
    "Notification",
    "MutationObserver",
    "ResizeObserver",
    "IntersectionObserver",
    "PerformanceObserver",
    "DOMParser",
    "XMLSerializer",
    "Document",
    "DocumentFragment",
    "Range",
    "Comment",
    "Text",
    "CSSStyleSheet",
    "FontFace",
    "OffscreenCanvas",
    "Path2D",
    "AudioContext",
    "OfflineAudioContext",
    "SpeechSynthesisUtterance",
    "Option",
    "Image",
    "Audio",
    "parseInt",
    "parseFloat",
    "isNaN",
    "isFinite",
    "encodeURI",
    "decodeURI",
    "encodeURIComponent",
    "decodeURIComponent",
    "escape",
    "unescape",
    "eval",
    "atob",
    "btoa",
    "structuredClone",
    "setTimeout",
    "clearTimeout",
    "setInterval",
    "clearInterval",
    "setImmediate",
    "clearImmediate",
    "queueMicrotask",
    "requestAnimationFrame",
    "cancelAnimationFrame",
    "requestIdleCallback",
    "cancelIdleCallback",
    "reportError",
    "createImageBitmap",
    "postMessage",
    "getSelection",
    "fetch",
    "require",
    "alert",
    "confirm",
    "prompt",
    "print",
    "open",
    "close",
    "focus",
    "blur",
    "scroll",
    "scrollTo",
    "scrollBy",
    "getComputedStyle",
    "matchMedia",
})
_JS_KEYWORDS_AND_LITERALS = _JS_NON_CALL_KEYWORDS | frozenset({
    "this",
    "true",
    "false",
    "null",
    "undefined",
    "NaN",
    "Infinity",
    "arguments",
    "let",
    "const",
    "var",
    "break",
    "continue",
    "debugger",
})
_JS_AMBIENT_GLOBALS = _JS_STANDARD_GLOBALS | _JS_KEYWORDS_AND_LITERALS | frozenset({
    "globalThis",
    "window",
    "self",
    "global",
    "top",
    "parent",
    "frames",
    "document",
    "localStorage",
    "sessionStorage",
    "indexedDB",
    "caches",
    "cookieStore",
    "navigator",
    "location",
    "history",
    "performance",
    "screen",
    "visualViewport",
    "crypto",
    "process",
    "module",
    "exports",
    "__dirname",
    "__filename",
    "console",
    "CSS",
    "WebAssembly",
    "Atomics",
    "customElements",
    "speechSynthesis",
    "Node",
    "Element",
    "HTMLElement",
    "SVGElement",
    "MathMLElement",
    "HTMLInputElement",
    "HTMLSelectElement",
    "HTMLTextAreaElement",
    "HTMLButtonElement",
    "HTMLFormElement",
    "HTMLCanvasElement",
    "HTMLTemplateElement",
    "HTMLDialogElement",
    "NodeList",
    "HTMLCollection",
    "DOMTokenList",
    "NamedNodeMap",
    "NodeFilter",
    "TreeWalker",
    "ShadowRoot",
    "StyleSheet",
    "CSSRule",
    "MediaQueryList",
    "Selection",
    "CanvasRenderingContext2D",
    "WebGLRenderingContext",
    "WebGL2RenderingContext",
    "Clipboard",
    "ClipboardItem",
    "Navigator",
    "History",
    "Location",
    "Screen",
    "Performance",
    "Storage",
    "Crypto",
    "SubtleCrypto",
})

_JS_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*")
_CSS_NESTED_RULE_AT_KEYWORDS = frozenset({
    "@media",
    "@supports",
    "@layer",
    "@container",
    "@scope",
    "@document",
})


def _norm_path(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return ""
    return PurePosixPath(cleaned).as_posix()


def _dedupe(items: list[str] | Iterator[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))


def _looks_like_unified_diff(text: str) -> bool:
    stripped = text.lstrip()
    if stripped.startswith(("diff --git ", "--- a/")):
        return True
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("diff --git "):
            return True
        if line.startswith("--- a/") and idx + 1 < len(lines) and lines[idx + 1].startswith("+++ b/"):
            return True
    return False


# ---------------------------------------------------------------------------
# Python Analysis (AST + symtable)
# ---------------------------------------------------------------------------


def _format_py_arguments(args: ast.arguments, *, drop_self: bool = False) -> str:
    posonly = list(args.posonlyargs)
    regular = list(args.args)
    pos_all = posonly + regular
    num_defaults = len(args.defaults)
    default_start = len(pos_all) - num_defaults

    parts: list[str] = []
    for idx, arg in enumerate(pos_all):
        if drop_self and idx == 0 and arg.arg in {"self", "cls"}:
            continue
        if idx >= default_start:
            parts.append(f"{arg.arg}=...")
        else:
            parts.append(arg.arg)

    if args.vararg is not None:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")

    for kw_arg, kw_default in zip(args.kwonlyargs, args.kw_defaults):
        if kw_default is not None:
            parts.append(f"{kw_arg.arg}=...")
        else:
            parts.append(kw_arg.arg)

    if args.kwarg is not None:
        parts.append(f"**{args.kwarg.arg}")

    return f"({', '.join(parts)})"


def _iter_own_function_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Yield AST nodes in a function body without descending into nested functions/classes."""
    stack: list[ast.AST] = list(reversed(body))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        children = list(ast.iter_child_nodes(node))
        stack.extend(reversed(children))


def _root_param_name(expr: ast.AST, param_names: set[str]) -> str | None:
    curr = expr
    while isinstance(curr, (ast.Attribute, ast.Subscript)):
        curr = curr.value
    if isinstance(curr, ast.Name) and curr.id in param_names:
        return curr.id
    return None


def _target_mutates_param(target: ast.AST, param_names: set[str]) -> bool:
    if isinstance(target, (ast.Subscript, ast.Attribute)):
        return _root_param_name(target.value, param_names) is not None
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(_target_mutates_param(elt, param_names) for elt in target.elts)
    if isinstance(target, ast.Starred):
        return _target_mutates_param(target.value, param_names)
    return False


def _is_pure_py_function(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if fn.name.startswith(_IMPURE_FUNC_NAME_PREFIXES):
        return False

    param_names: set[str] = set()
    for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
        param_names.add(arg.arg)
    if fn.args.vararg is not None:
        param_names.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        param_names.add(fn.args.kwarg.arg)

    has_non_none_return = False
    for node in _iter_own_function_nodes(fn.body):
        if isinstance(node, ast.Return):
            if node.value is not None and not (
                isinstance(node.value, ast.Constant) and node.value.value is None
            ):
                has_non_none_return = True

    if not has_non_none_return:
        return False

    # Inspect entire function subtree (including helper closures) for parameter mutations and I/O effects.
    for node in ast.walk(fn):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            return False
        if isinstance(node, ast.Name) and node.id in {"localStorage", "sessionStorage"}:
            return False
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in _PY_IMPURE_MODULE_ROOTS:
                return False
            if node.attr.startswith("write_") or node.attr in {"writeFileSync", "renameSync", "unlinkSync"}:
                return False
        if isinstance(node, ast.Assign):
            if any(_target_mutates_param(t, param_names) for t in node.targets):
                return False
        elif isinstance(node, ast.AugAssign):
            if _target_mutates_param(node.target, param_names):
                return False
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if _target_mutates_param(node.target, param_names):
                return False
        elif isinstance(node, ast.Delete):
            if any(_target_mutates_param(t, param_names) for t in node.targets):
                return False
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _PY_IMPURE_CALL_NAMES:
                return False
            if isinstance(node.func, ast.Attribute):
                if node.func.attr.startswith("write_") or node.func.attr in _PY_IMPURE_METHOD_NAMES:
                    return False
                if node.func.attr in _PY_MUTATING_METHODS:
                    if _root_param_name(node.func.value, param_names) is not None:
                        return False

    return True


def _extract_dunder_all(tree: ast.Module) -> tuple[bool, list[str]]:
    has_dunder_all = False
    names: list[str] = []
    for stmt in tree.body:
        value: ast.AST | None = None
        if isinstance(stmt, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets):
                has_dunder_all = True
                value = stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "__all__":
                has_dunder_all = True
                value = stmt.value
        if isinstance(value, (ast.List, ast.Tuple)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.append(elt.value)
    return has_dunder_all, names


def _extract_python_certificate(rel_path: str, text: str) -> ArtifactCertificate:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text, filename=rel_path)
    except (SyntaxError, ValueError, RecursionError):
        return ArtifactCertificate(path=rel_path, language="python")

    has_dunder_all, dunder_all = _extract_dunder_all(tree)
    dunder_all_set = set(dunder_all)

    exports_list: list[str] = []
    signatures: dict[str, str] = {}
    pure_list: list[str] = []

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_public = not stmt.name.startswith("_") or stmt.name in dunder_all_set
            if is_public:
                exports_list.append(stmt.name)
                signatures[stmt.name] = _format_py_arguments(stmt.args)
                if _is_pure_py_function(stmt):
                    pure_list.append(stmt.name)
        elif isinstance(stmt, ast.ClassDef):
            is_public = not stmt.name.startswith("_") or stmt.name in dunder_all_set
            if is_public:
                exports_list.append(stmt.name)
                for item in stmt.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                        signatures[stmt.name] = _format_py_arguments(item.args, drop_self=True)
                        break
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and (not tgt.id.startswith("_") or tgt.id in dunder_all_set):
                    exports_list.append(tgt.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if not stmt.target.id.startswith("_") or stmt.target.id in dunder_all_set:
                exports_list.append(stmt.target.id)
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.module == "__future__":
                continue
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound_name = alias.asname or alias.name
                if not bound_name.startswith("_"):
                    if not has_dunder_all or bound_name in dunder_all_set:
                        exports_list.append(bound_name)

    exports_list.extend(dunder_all)

    return ArtifactCertificate(
        path=rel_path,
        language="python",
        exports=_dedupe(exports_list),
        signatures=MappingProxyType(signatures),
        pure_functions=_dedupe(pure_list),
    )


def _iter_symtables(table: symtable.SymbolTable) -> Iterator[symtable.SymbolTable]:
    yield table
    for child in table.get_children():
        yield from _iter_symtables(child)


def _collect_target_names(target: ast.AST) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for elt in target.elts:
            names.update(_collect_target_names(elt))
        return names
    if isinstance(target, ast.Starred):
        return _collect_target_names(target.value)
    return set()


def _collect_match_pattern_names(pattern: ast.AST) -> set[str]:
    if isinstance(pattern, ast.MatchAs):
        names = {pattern.name} if pattern.name is not None else set()
        if pattern.pattern is not None:
            names.update(_collect_match_pattern_names(pattern.pattern))
        return names
    if isinstance(pattern, ast.MatchStar):
        return {pattern.name} if pattern.name is not None else set()
    if isinstance(pattern, ast.MatchMapping):
        names = {pattern.rest} if pattern.rest is not None else set()
        for sub in pattern.patterns:
            names.update(_collect_match_pattern_names(sub))
        return names
    if isinstance(pattern, ast.MatchSequence):
        names = set()
        for sub in pattern.patterns:
            names.update(_collect_match_pattern_names(sub))
        return names
    if isinstance(pattern, ast.MatchClass):
        names = set()
        for sub in (*pattern.patterns, *pattern.kwd_patterns):
            names.update(_collect_match_pattern_names(sub))
        return names
    if isinstance(pattern, ast.MatchOr):
        names = set()
        for sub in pattern.patterns:
            names.update(_collect_match_pattern_names(sub))
        return names
    return set()


_PY_COMP_NODES = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
_PY_TYPE_ALIAS_CLS = getattr(ast, "TypeAlias", ())
_PY_TRY_STAR_CLS = getattr(ast, "TryStar", ())


def _collect_named_expr_targets_in_expr(expr: ast.AST) -> set[str]:
    """Collect PEP 572 `:=` targets that bind in the enclosing non-comprehension scope."""
    targets: set[str] = set()
    stack: list[ast.AST] = [expr]
    while stack:
        curr = stack.pop()
        if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(curr, ast.NamedExpr) and isinstance(curr.target, ast.Name):
            targets.add(curr.target.id)
        stack.extend(ast.iter_child_nodes(curr))
    return targets


def _collect_scope_local_bindings(
    stmts: list[ast.stmt],
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Return `(assigned_locals, annotated_only_locals, declared_globals, declared_nonlocals)`."""
    assigned: set[str] = set()
    annotated_only: set[str] = set()
    declared_globals: set[str] = set()
    declared_nonlocals: set[str] = set()

    stack: list[ast.AST] = list(reversed(stmts))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assigned.add(node.name)
            for dec in node.decorator_list:
                assigned.update(_collect_named_expr_targets_in_expr(dec))
            for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                assigned.update(_collect_named_expr_targets_in_expr(dflt))
            continue
        if isinstance(node, ast.ClassDef):
            assigned.add(node.name)
            for dec in node.decorator_list:
                assigned.update(_collect_named_expr_targets_in_expr(dec))
            for base in node.bases:
                assigned.update(_collect_named_expr_targets_in_expr(base))
            for kw in node.keywords:
                assigned.update(_collect_named_expr_targets_in_expr(kw.value))
            continue
        if isinstance(node, ast.Lambda):
            for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                assigned.update(_collect_named_expr_targets_in_expr(dflt))
            continue
        if isinstance(node, _PY_COMP_NODES):
            # Comprehension generator targets do NOT leak; only PEP 572 `:=` binds in enclosing scope.
            assigned.update(_collect_named_expr_targets_in_expr(node))
            continue

        if isinstance(node, ast.Global):
            declared_globals.update(node.names)
            continue
        if isinstance(node, ast.Nonlocal):
            declared_nonlocals.update(node.names)
            continue
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                assigned.update(_collect_target_names(tgt))
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                assigned.update(_collect_target_names(node.target))
            elif isinstance(node.target, ast.Name):
                annotated_only.add(node.target.id)
        elif isinstance(node, ast.AugAssign):
            assigned.update(_collect_target_names(node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            assigned.update(_collect_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    assigned.update(_collect_target_names(item.optional_vars))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    bound_name = alias.asname or alias.name.split(".", 1)[0]
                    assigned.add(bound_name)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                assigned.add(node.name)
        elif isinstance(node, ast.match_case):
            assigned.update(_collect_match_pattern_names(node.pattern))
        elif _PY_TYPE_ALIAS_CLS and isinstance(node, _PY_TYPE_ALIAS_CLS):
            if isinstance(node.name, ast.Name):
                assigned.add(node.name.id)
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            assigned.add(node.target.id)

        stack.extend(reversed(list(ast.iter_child_nodes(node))))

    non_local_decls = declared_globals | declared_nonlocals
    assigned -= non_local_decls
    annotated_only = (annotated_only - non_local_decls) - assigned
    return assigned, annotated_only, declared_globals, declared_nonlocals


def _check_python_unbound_symbols(rel_path: str, text: str, tree: ast.Module) -> list[str]:
    has_star_import = any(
        isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
        for node in ast.walk(tree)
    )
    has_future_annotations = any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.module == "__future__"
        and any(alias.name == "annotations" for alias in stmt.names)
        for stmt in tree.body
    )

    mod_assigned, _, _, _ = _collect_scope_local_bindings(tree.body)
    module_bound: set[str] = set(_PYTHON_IMPLICIT_NAMES) | mod_assigned

    # Include symbols declared `global` and assigned/imported inside functions.
    try:
        root_table = symtable.symtable(text, rel_path, "exec")
        for tbl in _iter_symtables(root_table):
            for sym in tbl.get_symbols():
                if sym.is_declared_global() and (sym.is_assigned() or sym.is_imported()):
                    module_bound.add(sym.get_name())
    except (SyntaxError, ValueError):
        pass

    recorded: list[tuple[int, int, str]] = []
    seen_keys: set[tuple[int, str, bool]] = set()

    def report_unbound(
        scope_id: int,
        node: ast.AST,
        name: str,
        *,
        in_comprehension: bool,
        scope_future_locals: frozenset[str],
    ) -> None:
        is_future_local = name in scope_future_locals
        if has_star_import and not is_future_local:
            return
        key = (scope_id, name, in_comprehension)
        if key in seen_keys:
            return
        seen_keys.add(key)
        lineno = getattr(node, "lineno", 0)
        col = getattr(node, "col_offset", 0)
        loc = f" at line {lineno}" if lineno else ""
        if in_comprehension:
            if is_future_local:
                msg = (
                    f"Undefined symbol '{name}' inside comprehension{loc}: '{name}' is unbound "
                    "when this comprehension executes (only bound later in the enclosing scope)."
                )
            else:
                msg = (
                    f"Undefined symbol '{name}' inside comprehension{loc} is referenced without "
                    "being defined or imported."
                )
        elif is_future_local:
            msg = f"Unbound local symbol '{name}'{loc} is referenced before assignment."
        else:
            msg = f"Undefined symbol '{name}'{loc} is referenced without being defined or imported."
        recorded.append((lineno, col, msg))

    def check_scope_stmts(
        stmts: list[ast.stmt],
        *,
        scope_id: int,
        bound: set[str],
        enclosing_func_closure: frozenset[str],
        scope_future_locals: frozenset[str],
        is_class_scope: bool,
        nonclass_bound: frozenset[str],
        loop_backedge_locals: frozenset[str],
        guarded_extra: frozenset[str],
    ) -> None:
        def visit_store_loads(
            target: ast.AST,
            curr_bound: set[str],
            noncomp_bound: set[str],
            active_comps: list[set[str]],
            in_comp: bool,
            curr_guarded: frozenset[str],
        ) -> None:
            if isinstance(target, ast.Attribute):
                visit_expr(target.value, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
            elif isinstance(target, ast.Subscript):
                visit_expr(target.value, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                visit_expr(target.slice, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for elt in target.elts:
                    visit_store_loads(elt, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
            elif isinstance(target, ast.Starred):
                visit_store_loads(
                    target.value, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded
                )

        def visit_match_pattern_loads(
            pat: ast.AST,
            curr_bound: set[str],
            curr_guarded: frozenset[str],
        ) -> None:
            if isinstance(pat, ast.MatchValue):
                visit_expr(pat.value, curr_bound, curr_bound, [], False, curr_guarded)
            elif isinstance(pat, ast.MatchClass):
                visit_expr(pat.cls, curr_bound, curr_bound, [], False, curr_guarded)
                for sub in (*pat.patterns, *pat.kwd_patterns):
                    visit_match_pattern_loads(sub, curr_bound, curr_guarded)
            elif isinstance(pat, ast.MatchMapping):
                for k_expr in pat.keys:
                    if k_expr is not None:
                        visit_expr(k_expr, curr_bound, curr_bound, [], False, curr_guarded)
                for sub in pat.patterns:
                    visit_match_pattern_loads(sub, curr_bound, curr_guarded)
            elif isinstance(pat, (ast.MatchSequence, ast.MatchOr)):
                for sub in pat.patterns:
                    visit_match_pattern_loads(sub, curr_bound, curr_guarded)
            elif isinstance(pat, ast.MatchAs) and pat.pattern is not None:
                visit_match_pattern_loads(pat.pattern, curr_bound, curr_guarded)

        def visit_expr(
            expr: ast.AST | None,
            curr_bound: set[str],
            noncomp_bound: set[str],
            active_comps: list[set[str]],
            in_comp: bool,
            curr_guarded: frozenset[str],
        ) -> None:
            if expr is None:
                return
            if isinstance(expr, ast.Name):
                if isinstance(expr.ctx, ast.Load):
                    if expr.id not in curr_bound and expr.id not in curr_guarded:
                        report_unbound(
                            scope_id,
                            expr,
                            expr.id,
                            in_comprehension=in_comp,
                            scope_future_locals=scope_future_locals,
                        )
                return

            if isinstance(expr, ast.NamedExpr):
                visit_expr(expr.value, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                if isinstance(expr.target, ast.Name):
                    tname = expr.target.id
                    curr_bound.add(tname)
                    noncomp_bound.add(tname)
                    for comp_s in active_comps:
                        comp_s.add(tname)
                return

            if isinstance(expr, _PY_COMP_NODES):
                if expr.generators:
                    # `generators[0].iter` is evaluated in the enclosing scope.
                    visit_expr(
                        expr.generators[0].iter,
                        curr_bound,
                        noncomp_bound,
                        active_comps,
                        in_comp,
                        curr_guarded,
                    )
                base_for_comp = set(nonclass_bound) if (is_class_scope and not in_comp) else set(curr_bound)
                comp_bound = base_for_comp
                next_active = [*active_comps, comp_bound]
                for gen_idx, gen in enumerate(expr.generators):
                    if gen_idx > 0:
                        visit_expr(
                            gen.iter,
                            comp_bound,
                            noncomp_bound,
                            next_active,
                            True,
                            curr_guarded,
                        )
                    visit_store_loads(
                        gen.target,
                        comp_bound,
                        noncomp_bound,
                        next_active,
                        True,
                        curr_guarded,
                    )
                    comp_bound.update(_collect_target_names(gen.target))
                    for if_clause in gen.ifs:
                        visit_expr(
                            if_clause,
                            comp_bound,
                            noncomp_bound,
                            next_active,
                            True,
                            curr_guarded,
                        )
                if isinstance(expr, ast.DictComp):
                    visit_expr(expr.key, comp_bound, noncomp_bound, next_active, True, curr_guarded)
                    visit_expr(expr.value, comp_bound, noncomp_bound, next_active, True, curr_guarded)
                else:
                    visit_expr(expr.elt, comp_bound, noncomp_bound, next_active, True, curr_guarded)
                return

            if isinstance(expr, ast.Lambda):
                for dflt in (*expr.args.defaults, *(d for d in expr.args.kw_defaults if d is not None)):
                    visit_expr(dflt, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                lam_params = {
                    a.arg for a in (*expr.args.posonlyargs, *expr.args.args, *expr.args.kwonlyargs)
                }
                if expr.args.vararg is not None:
                    lam_params.add(expr.args.vararg.arg)
                if expr.args.kwarg is not None:
                    lam_params.add(expr.args.kwarg.arg)
                lam_base = set(nonclass_bound) if (is_class_scope and not in_comp) else set(curr_bound)
                lam_bound = lam_base | set(curr_guarded) | set(enclosing_func_closure) | set(scope_future_locals) | lam_params
                visit_expr(expr.body, lam_bound, lam_bound, [], False, frozenset())
                return

            if isinstance(expr, ast.IfExp):
                visit_expr(expr.test, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                visit_expr(expr.body, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                visit_expr(expr.orelse, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                return

            if isinstance(expr, ast.Dict):
                for k_item, v_item in zip(expr.keys, expr.values):
                    if k_item is not None:
                        visit_expr(k_item, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                    visit_expr(v_item, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                return

            for child in ast.iter_child_nodes(expr):
                visit_expr(child, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)

        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    visit_expr(dec, bound, bound, [], False, guarded_extra)
                tp_names = {
                    tp.name for tp in getattr(stmt, "type_params", ()) if hasattr(tp, "name")
                }
                sig_bound = bound | tp_names
                for dflt in (*stmt.args.defaults, *(d for d in stmt.args.kw_defaults if d is not None)):
                    visit_expr(dflt, bound, bound, [], False, guarded_extra)
                if not has_future_annotations:
                    for arg in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs):
                        visit_expr(arg.annotation, sig_bound, bound, [], False, guarded_extra)
                    if stmt.args.vararg is not None:
                        visit_expr(stmt.args.vararg.annotation, sig_bound, bound, [], False, guarded_extra)
                    if stmt.args.kwarg is not None:
                        visit_expr(stmt.args.kwarg.annotation, sig_bound, bound, [], False, guarded_extra)
                    visit_expr(stmt.returns, sig_bound, bound, [], False, guarded_extra)
                bound.add(stmt.name)

                fn_params = {
                    a.arg for a in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs)
                } | tp_names
                if stmt.args.vararg is not None:
                    fn_params.add(stmt.args.vararg.arg)
                if stmt.args.kwarg is not None:
                    fn_params.add(stmt.args.kwarg.arg)

                fn_assigned, fn_ann_only, _, _ = _collect_scope_local_bindings(stmt.body)
                fn_all_locals = fn_assigned | fn_ann_only
                outer_for_fn = enclosing_func_closure
                fn_init_bound = ((module_bound | outer_for_fn | {stmt.name}) - fn_all_locals) | fn_params
                next_closure = frozenset(outer_for_fn | fn_params | fn_assigned | {stmt.name})
                check_scope_stmts(
                    stmt.body,
                    scope_id=id(stmt),
                    bound=fn_init_bound,
                    enclosing_func_closure=next_closure,
                    scope_future_locals=frozenset(fn_all_locals | fn_params),
                    is_class_scope=False,
                    nonclass_bound=frozenset(),
                    loop_backedge_locals=frozenset(),
                    guarded_extra=frozenset(),
                )

            elif isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    visit_expr(dec, bound, bound, [], False, guarded_extra)
                tp_names = {
                    tp.name for tp in getattr(stmt, "type_params", ()) if hasattr(tp, "name")
                }
                cls_hdr_bound = bound | tp_names
                for base in stmt.bases:
                    visit_expr(base, cls_hdr_bound, bound, [], False, guarded_extra)
                for kw in stmt.keywords:
                    visit_expr(kw.value, cls_hdr_bound, bound, [], False, guarded_extra)
                bound.add(stmt.name)

                cls_assigned, cls_ann_only, _, _ = _collect_scope_local_bindings(stmt.body)
                cls_nonclass = (
                    nonclass_bound
                    if is_class_scope
                    else frozenset(bound | guarded_extra)
                )
                cls_body_bound = set(cls_hdr_bound) | {stmt.name}
                next_closure = (
                    enclosing_func_closure | {stmt.name}
                    if enclosing_func_closure
                    else frozenset({stmt.name})
                )
                check_scope_stmts(
                    stmt.body,
                    scope_id=id(stmt),
                    bound=cls_body_bound,
                    enclosing_func_closure=next_closure,
                    scope_future_locals=frozenset(cls_assigned | cls_ann_only),
                    is_class_scope=True,
                    nonclass_bound=cls_nonclass,
                    loop_backedge_locals=frozenset(),
                    guarded_extra=frozenset(),
                )

            elif isinstance(stmt, ast.Assign):
                visit_expr(stmt.value, bound, bound, [], False, guarded_extra)
                for tgt in stmt.targets:
                    visit_store_loads(tgt, bound, bound, [], False, guarded_extra)
                    bound.update(_collect_target_names(tgt))

            elif isinstance(stmt, ast.AnnAssign):
                if not has_future_annotations:
                    visit_expr(stmt.annotation, bound, bound, [], False, guarded_extra)
                if stmt.value is not None:
                    visit_expr(stmt.value, bound, bound, [], False, guarded_extra)
                    visit_store_loads(stmt.target, bound, bound, [], False, guarded_extra)
                    bound.update(_collect_target_names(stmt.target))

            elif isinstance(stmt, ast.AugAssign):
                visit_expr(stmt.value, bound, bound, [], False, guarded_extra)
                if isinstance(stmt.target, ast.Name):
                    if stmt.target.id not in bound and stmt.target.id not in guarded_extra:
                        report_unbound(
                            scope_id,
                            stmt.target,
                            stmt.target.id,
                            in_comprehension=False,
                            scope_future_locals=scope_future_locals,
                        )
                    bound.add(stmt.target.id)
                else:
                    visit_store_loads(stmt.target, bound, bound, [], False, guarded_extra)

            elif _PY_TYPE_ALIAS_CLS and isinstance(stmt, _PY_TYPE_ALIAS_CLS):
                tp_names = {
                    tp.name for tp in getattr(stmt, "type_params", ()) if hasattr(tp, "name")
                }
                if isinstance(stmt.name, ast.Name):
                    bound.add(stmt.name.id)
                ta_bound = set(bound) | module_bound | tp_names
                visit_expr(stmt.value, ta_bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, ast.Delete):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        if tgt.id not in bound and tgt.id not in guarded_extra:
                            report_unbound(
                                scope_id,
                                tgt,
                                tgt.id,
                                in_comprehension=False,
                                scope_future_locals=scope_future_locals,
                            )
                    else:
                        visit_store_loads(tgt, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                visit_expr(stmt.iter, bound, bound, [], False, guarded_extra)
                visit_store_loads(stmt.target, bound, bound, [], False, guarded_extra)
                target_names = _collect_target_names(stmt.target)
                loop_bound = set(bound) | target_names
                body_assigned, _, _, _ = _collect_scope_local_bindings(stmt.body)
                next_backedge = loop_backedge_locals | frozenset(body_assigned)
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=loop_bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=next_backedge,
                    guarded_extra=guarded_extra,
                )
                orelse_bound = set(loop_bound)
                check_scope_stmts(
                    stmt.orelse,
                    scope_id=scope_id,
                    bound=orelse_bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )
                bound.update(loop_bound | orelse_bound)

            elif isinstance(stmt, ast.While):
                visit_expr(stmt.test, bound, bound, [], False, guarded_extra)
                loop_bound = set(bound)
                body_assigned, _, _, _ = _collect_scope_local_bindings(stmt.body)
                next_backedge = loop_backedge_locals | frozenset(body_assigned)
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=loop_bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=next_backedge,
                    guarded_extra=guarded_extra,
                )
                orelse_bound = set(loop_bound)
                check_scope_stmts(
                    stmt.orelse,
                    scope_id=scope_id,
                    bound=orelse_bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )
                bound.update(loop_bound | orelse_bound)

            elif isinstance(stmt, ast.If):
                visit_expr(stmt.test, bound, bound, [], False, guarded_extra)
                branch_guarded = guarded_extra | loop_backedge_locals
                b_then = set(bound)
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=b_then,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=branch_guarded,
                )
                b_else = set(bound)
                check_scope_stmts(
                    stmt.orelse,
                    scope_id=scope_id,
                    bound=b_else,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=branch_guarded,
                )
                bound.update(b_then | b_else)

            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    visit_expr(item.context_expr, bound, bound, [], False, guarded_extra)
                    if item.optional_vars is not None:
                        visit_store_loads(item.optional_vars, bound, bound, [], False, guarded_extra)
                        bound.update(_collect_target_names(item.optional_vars))
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )

            elif isinstance(stmt, ast.Try) or (_PY_TRY_STAR_CLS and isinstance(stmt, _PY_TRY_STAR_CLS)):
                try_assigned, _, _, _ = _collect_scope_local_bindings(stmt.body)
                b_try = set(bound)
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=b_try,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )
                branch_guarded = guarded_extra | loop_backedge_locals
                after_handlers: set[str] = set()
                for handler in stmt.handlers:
                    hdr_bound = set(bound) | b_try
                    if handler.type is not None:
                        visit_expr(handler.type, hdr_bound, hdr_bound, [], False, branch_guarded)
                    b_h = set(bound) | b_try | try_assigned
                    had_exc_name = handler.name in b_h if handler.name else False
                    if handler.name:
                        b_h.add(handler.name)
                    check_scope_stmts(
                        handler.body,
                        scope_id=scope_id,
                        bound=b_h,
                        enclosing_func_closure=enclosing_func_closure,
                        scope_future_locals=scope_future_locals,
                        is_class_scope=is_class_scope,
                        nonclass_bound=nonclass_bound,
                        loop_backedge_locals=loop_backedge_locals,
                        guarded_extra=branch_guarded,
                    )
                    if handler.name and not had_exc_name:
                        b_h.discard(handler.name)
                    after_handlers.update(b_h)
                b_orelse = set(b_try)
                check_scope_stmts(
                    stmt.orelse,
                    scope_id=scope_id,
                    bound=b_orelse,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )
                bound.update(b_try | after_handlers | b_orelse)
                check_scope_stmts(
                    stmt.finalbody,
                    scope_id=scope_id,
                    bound=bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )

            elif isinstance(stmt, ast.Match):
                visit_expr(stmt.subject, bound, bound, [], False, guarded_extra)
                branch_guarded = guarded_extra | loop_backedge_locals
                after_cases = set(bound)
                for case in stmt.cases:
                    visit_match_pattern_loads(case.pattern, bound, guarded_extra)
                    b_case = set(bound) | _collect_match_pattern_names(case.pattern)
                    if case.guard is not None:
                        visit_expr(case.guard, b_case, b_case, [], False, branch_guarded)
                    check_scope_stmts(
                        case.body,
                        scope_id=scope_id,
                        bound=b_case,
                        enclosing_func_closure=enclosing_func_closure,
                        scope_future_locals=scope_future_locals,
                        is_class_scope=is_class_scope,
                        nonclass_bound=nonclass_bound,
                        loop_backedge_locals=loop_backedge_locals,
                        guarded_extra=branch_guarded,
                    )
                    after_cases.update(b_case)
                bound.update(after_cases)

            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for alias in stmt.names:
                    if alias.name != "*":
                        bound.add(alias.asname or alias.name.split(".", 1)[0])

            elif isinstance(stmt, ast.Return):
                visit_expr(stmt.value, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, ast.Raise):
                visit_expr(stmt.exc, bound, bound, [], False, guarded_extra)
                visit_expr(stmt.cause, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, ast.Assert):
                visit_expr(stmt.test, bound, bound, [], False, guarded_extra)
                visit_expr(stmt.msg, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, ast.Expr):
                visit_expr(stmt.value, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
                continue

            else:
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.expr):
                        visit_expr(child, bound, bound, [], False, guarded_extra)

    top_init_bound = set(_PYTHON_IMPLICIT_NAMES) | (module_bound - mod_assigned)
    check_scope_stmts(
        tree.body,
        scope_id=id(tree),
        bound=top_init_bound,
        enclosing_func_closure=frozenset(),
        scope_future_locals=frozenset(mod_assigned),
        is_class_scope=False,
        nonclass_bound=frozenset(),
        loop_backedge_locals=frozenset(),
        guarded_extra=frozenset(),
    )

    recorded.sort(key=lambda item: (item[0], item[1]))
    return [msg for _, _, msg in recorded]


_check_python_unbound_names = _check_python_unbound_symbols


def _is_pure_py_comparison_side(expr: ast.AST) -> bool:
    for sub in ast.walk(expr):
        if isinstance(sub, (ast.NamedExpr, ast.Yield, ast.YieldFrom, ast.Await)):
            return False
        if isinstance(sub, ast.Call):
            if not (isinstance(sub.func, ast.Name) and sub.func.id in _PY_PURE_COMPARISON_BUILTINS):
                return False
    return True


def _check_python_tautological_comparisons(tree: ast.Module) -> list[str]:
    hits: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and len(node.comparators) == 1
            and isinstance(node.ops[0], _PY_TAUTOLOGY_COMPARE_OPS)
            and ast.dump(node.left) == ast.dump(node.comparators[0])
            and _is_pure_py_comparison_side(node.left)
        ):
            lineno = getattr(node, "lineno", 0)
            col = getattr(node, "col_offset", 0)
            hits.append(
                (
                    lineno,
                    col,
                    f"Tautological/contradictory comparison at line {lineno}: left and right sides are identical expressions.",
                )
            )
    hits.sort(key=lambda item: (item[0], item[1]))
    return [msg for _, _, msg in hits]


def _for_loop_has_own_break(loop_stmt: ast.For | ast.AsyncFor) -> bool:
    """Return True if `loop_stmt.body` contains a `break` targeting `loop_stmt`."""
    stack: list[ast.AST] = list(reversed(loop_stmt.body))
    while stack:
        curr = stack.pop()
        if isinstance(curr, ast.Break):
            return True
        if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(curr, (ast.For, ast.AsyncFor, ast.While)):
            # `break` in an inner loop's `body` exits the inner loop, whereas `break` in `orelse` exits `loop_stmt`.
            stack.extend(reversed(curr.orelse))
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(curr))))
    return False


def _collect_block_non_for_bindings(stmts: list[ast.stmt]) -> set[str]:
    """Collect names bound in `stmts` outside `For`/`AsyncFor` targets, comprehension targets, and `except as`."""
    non_for: set[str] = set()
    stack: list[ast.AST] = list(reversed(stmts))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            non_for.add(node.name)
            for dec in node.decorator_list:
                non_for.update(_collect_named_expr_targets_in_expr(dec))
            for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                non_for.update(_collect_named_expr_targets_in_expr(dflt))
            continue
        if isinstance(node, ast.ClassDef):
            non_for.add(node.name)
            for dec in node.decorator_list:
                non_for.update(_collect_named_expr_targets_in_expr(dec))
            for base in node.bases:
                non_for.update(_collect_named_expr_targets_in_expr(base))
            for kw in node.keywords:
                non_for.update(_collect_named_expr_targets_in_expr(kw.value))
            continue
        if isinstance(node, ast.Lambda):
            for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                non_for.update(_collect_named_expr_targets_in_expr(dflt))
            continue
        if isinstance(node, _PY_COMP_NODES):
            non_for.update(_collect_named_expr_targets_in_expr(node))
            continue
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            non_for.update(node.names)
            continue

        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                non_for.update(_collect_target_names(tgt))
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                non_for.update(_collect_target_names(node.target))
        elif isinstance(node, ast.AugAssign):
            non_for.update(_collect_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    non_for.update(_collect_target_names(item.optional_vars))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    non_for.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.match_case):
            non_for.update(_collect_match_pattern_names(node.pattern))
        elif _PY_TYPE_ALIAS_CLS and isinstance(node, _PY_TYPE_ALIAS_CLS):
            if isinstance(node.name, ast.Name):
                non_for.add(node.name.id)
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            non_for.add(node.target.id)

        stack.extend(reversed(list(ast.iter_child_nodes(node))))

    return non_for


def _collect_function_declared_nonlocals_and_globals(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> set[str]:
    names: set[str] = set()
    stack: list[ast.AST] = list(reversed(fn.body))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return names


def _check_python_stale_for_vars_in_comprehensions(tree: ast.Module) -> list[str]:
    hits: list[tuple[int, int, str]] = []

    def check_function(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        init_non_for: set[str] = {fn.name, "_"} | _collect_function_declared_nonlocals_and_globals(fn)
        for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
            init_non_for.add(arg.arg)
        if fn.args.vararg is not None:
            init_non_for.add(fn.args.vararg.arg)
        if fn.args.kwarg is not None:
            init_non_for.add(fn.args.kwarg.arg)
        for tp in getattr(fn, "type_params", ()):
            if hasattr(tp, "name"):
                init_non_for.add(tp.name)

        seen_in_fn: set[tuple[int, str]] = set()

        def visit_store_loads(
            target: ast.AST,
            stale: set[str],
            non_for: set[str],
            active_for: frozenset[str],
            comp_bound: set[str],
            enclosing_comp: ast.AST | None,
            in_comp: bool,
        ) -> None:
            if isinstance(target, ast.Attribute):
                visit_expr(target.value, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
            elif isinstance(target, ast.Subscript):
                visit_expr(target.value, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
                visit_expr(target.slice, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for elt in target.elts:
                    visit_store_loads(
                        elt, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp
                    )
            elif isinstance(target, ast.Starred):
                visit_store_loads(
                    target.value, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp
                )

        def visit_match_pattern_loads(
            pat: ast.AST,
            stale: set[str],
            non_for: set[str],
            active_for: frozenset[str],
        ) -> None:
            if isinstance(pat, ast.MatchValue):
                visit_expr(pat.value, stale, non_for, active_for, set(), None, False)
            elif isinstance(pat, ast.MatchClass):
                visit_expr(pat.cls, stale, non_for, active_for, set(), None, False)
                for sub in (*pat.patterns, *pat.kwd_patterns):
                    visit_match_pattern_loads(sub, stale, non_for, active_for)
            elif isinstance(pat, ast.MatchMapping):
                for k_expr in pat.keys:
                    if k_expr is not None:
                        visit_expr(k_expr, stale, non_for, active_for, set(), None, False)
                for sub in pat.patterns:
                    visit_match_pattern_loads(sub, stale, non_for, active_for)
            elif isinstance(pat, (ast.MatchSequence, ast.MatchOr)):
                for sub in pat.patterns:
                    visit_match_pattern_loads(sub, stale, non_for, active_for)
            elif isinstance(pat, ast.MatchAs) and pat.pattern is not None:
                visit_match_pattern_loads(pat.pattern, stale, non_for, active_for)

        def visit_expr(
            expr: ast.AST | None,
            stale: set[str],
            non_for: set[str],
            active_for: frozenset[str],
            comp_bound: set[str],
            enclosing_comp: ast.AST | None,
            in_comp: bool,
        ) -> None:
            if expr is None:
                return
            if isinstance(expr, ast.Name):
                if isinstance(expr.ctx, ast.Load) and in_comp and enclosing_comp is not None:
                    name = expr.id
                    if (
                        name in stale
                        and name not in comp_bound
                        and name not in active_for
                        and name not in non_for
                    ):
                        key = (id(enclosing_comp), name)
                        if key not in seen_in_fn:
                            seen_in_fn.add(key)
                            lineno = getattr(expr, "lineno", 0) or getattr(enclosing_comp, "lineno", 0)
                            col = getattr(expr, "col_offset", 0)
                            hits.append(
                                (
                                    lineno,
                                    col,
                                    f"Stale loop variable '{name}' read inside comprehension at line {lineno}: "
                                    f"'{name}' retains only the final value from an earlier 'for' loop "
                                    f"(bind '{name}' in the comprehension target instead of '_').",
                                )
                            )
                return

            if isinstance(expr, ast.NamedExpr):
                visit_expr(expr.value, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
                if isinstance(expr.target, ast.Name):
                    non_for.add(expr.target.id)
                    stale.discard(expr.target.id)
                    comp_bound.add(expr.target.id)
                return

            if isinstance(expr, _PY_COMP_NODES):
                inner_comp_bound = set(comp_bound)
                for gen in expr.generators:
                    visit_expr(gen.iter, stale, non_for, active_for, inner_comp_bound, expr, True)
                    visit_store_loads(
                        gen.target, stale, non_for, active_for, inner_comp_bound, expr, True
                    )
                    inner_comp_bound.update(_collect_target_names(gen.target))
                    for if_clause in gen.ifs:
                        visit_expr(
                            if_clause, stale, non_for, active_for, inner_comp_bound, expr, True
                        )
                if isinstance(expr, ast.DictComp):
                    visit_expr(expr.key, stale, non_for, active_for, inner_comp_bound, expr, True)
                    visit_expr(expr.value, stale, non_for, active_for, inner_comp_bound, expr, True)
                else:
                    visit_expr(expr.elt, stale, non_for, active_for, inner_comp_bound, expr, True)
                return

            if isinstance(expr, ast.Lambda):
                for dflt in (*expr.args.defaults, *(d for d in expr.args.kw_defaults if d is not None)):
                    visit_expr(dflt, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
                lam_params = {
                    a.arg for a in (*expr.args.posonlyargs, *expr.args.args, *expr.args.kwonlyargs)
                }
                if expr.args.vararg is not None:
                    lam_params.add(expr.args.vararg.arg)
                if expr.args.kwarg is not None:
                    lam_params.add(expr.args.kwarg.arg)
                visit_expr(
                    expr.body,
                    stale,
                    non_for,
                    active_for,
                    comp_bound | lam_params,
                    enclosing_comp,
                    in_comp,
                )
                return

            for child in ast.iter_child_nodes(expr):
                visit_expr(child, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)

        def walk_stmts(
            stmts: list[ast.stmt],
            stale_in: set[str],
            non_for_in: set[str],
            active_for: frozenset[str],
        ) -> tuple[set[str], set[str], bool]:
            curr_stale = set(stale_in)
            curr_non_for = set(non_for_in)
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for dec in stmt.decorator_list:
                        visit_expr(dec, curr_stale, curr_non_for, active_for, set(), None, False)
                    for dflt in (*stmt.args.defaults, *(d for d in stmt.args.kw_defaults if d is not None)):
                        visit_expr(dflt, curr_stale, curr_non_for, active_for, set(), None, False)
                    curr_non_for.add(stmt.name)
                    curr_stale.discard(stmt.name)
                elif isinstance(stmt, ast.ClassDef):
                    for dec in stmt.decorator_list:
                        visit_expr(dec, curr_stale, curr_non_for, active_for, set(), None, False)
                    for base in stmt.bases:
                        visit_expr(base, curr_stale, curr_non_for, active_for, set(), None, False)
                    for kw in stmt.keywords:
                        visit_expr(kw.value, curr_stale, curr_non_for, active_for, set(), None, False)
                    curr_non_for.add(stmt.name)
                    curr_stale.discard(stmt.name)
                elif isinstance(stmt, ast.Assign):
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                    for tgt in stmt.targets:
                        visit_store_loads(
                            tgt, curr_stale, curr_non_for, active_for, set(), None, False
                        )
                        bound_names = _collect_target_names(tgt)
                        curr_non_for.update(bound_names)
                        curr_stale -= bound_names
                elif isinstance(stmt, ast.AnnAssign):
                    if stmt.value is not None:
                        visit_expr(
                            stmt.value, curr_stale, curr_non_for, active_for, set(), None, False
                        )
                        visit_store_loads(
                            stmt.target, curr_stale, curr_non_for, active_for, set(), None, False
                        )
                        bound_names = _collect_target_names(stmt.target)
                        curr_non_for.update(bound_names)
                        curr_stale -= bound_names
                elif isinstance(stmt, ast.AugAssign):
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                    visit_store_loads(
                        stmt.target, curr_stale, curr_non_for, active_for, set(), None, False
                    )
                    bound_names = _collect_target_names(stmt.target)
                    curr_non_for.update(bound_names)
                    curr_stale -= bound_names
                elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                    visit_expr(stmt.iter, curr_stale, curr_non_for, active_for, set(), None, False)
                    visit_store_loads(
                        stmt.target, curr_stale, curr_non_for, active_for, set(), None, False
                    )
                    target_names = _collect_target_names(stmt.target) - {"_"}
                    body_backedge_non_for = _collect_block_non_for_bindings(stmt.body)
                    body_active = active_for | frozenset(target_names)
                    body_in_non_for = curr_non_for | body_backedge_non_for
                    body_in_stale = (curr_stale - target_names) - body_in_non_for
                    body_out_stale, body_out_non_for, _ = walk_stmts(
                        stmt.body, body_in_stale, body_in_non_for, body_active
                    )
                    post_iter_non_for = curr_non_for | body_out_non_for
                    post_iter_stale = ((curr_stale | body_out_stale) - post_iter_non_for) - active_for
                    has_break = _for_loop_has_own_break(stmt)
                    new_for_only = (target_names - post_iter_non_for) - active_for
                    orelse_in_stale = (post_iter_stale | new_for_only) - active_for
                    orelse_out_stale, orelse_out_non_for, _ = walk_stmts(
                        stmt.orelse, orelse_in_stale, post_iter_non_for, active_for
                    )
                    if has_break:
                        curr_non_for = post_iter_non_for | orelse_out_non_for | target_names
                        curr_stale = (
                            (post_iter_stale | orelse_out_stale) - curr_non_for - target_names
                        ) - active_for
                    else:
                        curr_non_for = post_iter_non_for | orelse_out_non_for
                        curr_stale = (
                            (post_iter_stale | orelse_out_stale | new_for_only) - curr_non_for
                        ) - active_for
                elif isinstance(stmt, ast.While):
                    body_backedge_non_for = _collect_block_non_for_bindings(stmt.body)
                    loop_non_for = curr_non_for | body_backedge_non_for
                    loop_stale = curr_stale - loop_non_for
                    visit_expr(stmt.test, loop_stale, loop_non_for, active_for, set(), None, False)
                    body_out_stale, body_out_non_for, _ = walk_stmts(
                        stmt.body, loop_stale, loop_non_for, active_for
                    )
                    post_body_non_for = loop_non_for | body_out_non_for
                    post_body_stale = ((curr_stale | body_out_stale) - post_body_non_for) - active_for
                    orelse_out_stale, orelse_out_non_for, _ = walk_stmts(
                        stmt.orelse, post_body_stale, post_body_non_for, active_for
                    )
                    curr_non_for = post_body_non_for | orelse_out_non_for
                    curr_stale = ((post_body_stale | orelse_out_stale) - curr_non_for) - active_for
                elif isinstance(stmt, ast.If):
                    visit_expr(stmt.test, curr_stale, curr_non_for, active_for, set(), None, False)
                    then_stale, then_non_for, then_term = walk_stmts(
                        stmt.body, curr_stale, curr_non_for, active_for
                    )
                    else_stale, else_non_for, else_term = walk_stmts(
                        stmt.orelse, curr_stale, curr_non_for, active_for
                    )
                    if then_term and else_term:
                        return set(), curr_non_for, True
                    if then_term:
                        curr_non_for = else_non_for
                        curr_stale = else_stale - curr_non_for
                    elif else_term:
                        curr_non_for = then_non_for
                        curr_stale = then_stale - curr_non_for
                    else:
                        curr_non_for = then_non_for | else_non_for
                        curr_stale = (then_stale | else_stale) - curr_non_for
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    for item in stmt.items:
                        visit_expr(
                            item.context_expr,
                            curr_stale,
                            curr_non_for,
                            active_for,
                            set(),
                            None,
                            False,
                        )
                        if item.optional_vars is not None:
                            visit_store_loads(
                                item.optional_vars,
                                curr_stale,
                                curr_non_for,
                                active_for,
                                set(),
                                None,
                                False,
                            )
                            bound_names = _collect_target_names(item.optional_vars)
                            curr_non_for.update(bound_names)
                            curr_stale -= bound_names
                    curr_stale, curr_non_for, body_term = walk_stmts(
                        stmt.body, curr_stale, curr_non_for, active_for
                    )
                    if body_term:
                        return curr_stale, curr_non_for, True
                elif isinstance(stmt, ast.Try) or (
                    _PY_TRY_STAR_CLS and isinstance(stmt, _PY_TRY_STAR_CLS)
                ):
                    try_stale, try_non_for, try_term = walk_stmts(
                        stmt.body, curr_stale, curr_non_for, active_for
                    )
                    live_stale: list[set[str]] = []
                    live_non_for: list[set[str]] = []
                    if not try_term:
                        orelse_stale, orelse_non_for, orelse_term = walk_stmts(
                            stmt.orelse, try_stale, try_non_for, active_for
                        )
                        if not orelse_term:
                            live_stale.append(orelse_stale)
                            live_non_for.append(orelse_non_for)
                    for handler in stmt.handlers:
                        hdr_non_for = curr_non_for | try_non_for
                        hdr_stale = (curr_stale | try_stale) - hdr_non_for
                        if handler.type is not None:
                            visit_expr(
                                handler.type, hdr_stale, hdr_non_for, active_for, set(), None, False
                            )
                        had_exc_non_for = handler.name in hdr_non_for if handler.name else False
                        h_in_non_for = set(hdr_non_for)
                        h_in_stale = set(hdr_stale)
                        if handler.name:
                            h_in_non_for.add(handler.name)
                            h_in_stale.discard(handler.name)
                        h_stale, h_non_for, h_term = walk_stmts(
                            handler.body, h_in_stale, h_in_non_for, active_for
                        )
                        if handler.name and not had_exc_non_for:
                            if handler.name not in _collect_block_non_for_bindings(handler.body):
                                h_non_for.discard(handler.name)
                        if not h_term:
                            live_stale.append(h_stale)
                            live_non_for.append(h_non_for)
                    fin_in_non_for = (
                        set().union(*live_non_for) if live_non_for else (curr_non_for | try_non_for)
                    )
                    fin_in_stale = (
                        set().union(*live_stale) if live_stale else (curr_stale | try_stale)
                    ) - fin_in_non_for
                    fin_stale, fin_non_for, fin_term = walk_stmts(
                        stmt.finalbody, fin_in_stale, fin_in_non_for, active_for
                    )
                    if fin_term or not live_stale:
                        return fin_stale, fin_non_for, True
                    curr_non_for = fin_non_for
                    curr_stale = fin_stale - curr_non_for
                elif isinstance(stmt, ast.Match):
                    visit_expr(
                        stmt.subject, curr_stale, curr_non_for, active_for, set(), None, False
                    )
                    live_stale = []
                    live_non_for = []
                    has_irrefutable = False
                    for case in stmt.cases:
                        visit_match_pattern_loads(case.pattern, curr_stale, curr_non_for, active_for)
                        pat_names = _collect_match_pattern_names(case.pattern)
                        c_in_non_for = curr_non_for | pat_names
                        c_in_stale = curr_stale - c_in_non_for
                        if case.guard is not None:
                            visit_expr(
                                case.guard, c_in_stale, c_in_non_for, active_for, set(), None, False
                            )
                        elif isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None:
                            has_irrefutable = True
                        c_stale, c_non_for, c_term = walk_stmts(
                            case.body, c_in_stale, c_in_non_for, active_for
                        )
                        if not c_term:
                            live_stale.append(c_stale)
                            live_non_for.append(c_non_for)
                    if not has_irrefutable:
                        live_stale.append(set(curr_stale))
                        live_non_for.append(set(curr_non_for))
                    if not live_stale:
                        return set(), curr_non_for, True
                    curr_non_for = set().union(*live_non_for)
                    curr_stale = set().union(*live_stale) - curr_non_for
                elif isinstance(stmt, ast.Return):
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                    return curr_stale, curr_non_for, True
                elif isinstance(stmt, ast.Raise):
                    visit_expr(stmt.exc, curr_stale, curr_non_for, active_for, set(), None, False)
                    visit_expr(stmt.cause, curr_stale, curr_non_for, active_for, set(), None, False)
                    return curr_stale, curr_non_for, True
                elif isinstance(stmt, (ast.Break, ast.Continue)):
                    return curr_stale, curr_non_for, True
                elif isinstance(stmt, ast.Assert):
                    visit_expr(stmt.test, curr_stale, curr_non_for, active_for, set(), None, False)
                    visit_expr(stmt.msg, curr_stale, curr_non_for, active_for, set(), None, False)
                elif isinstance(stmt, ast.Delete):
                    for tgt in stmt.targets:
                        visit_store_loads(
                            tgt, curr_stale, curr_non_for, active_for, set(), None, False
                        )
                elif isinstance(stmt, ast.Expr):
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                elif _PY_TYPE_ALIAS_CLS and isinstance(stmt, _PY_TYPE_ALIAS_CLS):
                    if isinstance(stmt.name, ast.Name):
                        curr_non_for.add(stmt.name.id)
                        curr_stale.discard(stmt.name.id)
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    for alias in stmt.names:
                        if alias.name != "*":
                            bound_name = alias.asname or alias.name.split(".", 1)[0]
                            curr_non_for.add(bound_name)
                            curr_stale.discard(bound_name)
                elif isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass)):
                    continue
                else:
                    for child in ast.iter_child_nodes(stmt):
                        if isinstance(child, ast.expr):
                            visit_expr(
                                child, curr_stale, curr_non_for, active_for, set(), None, False
                            )
            return curr_stale, curr_non_for, False

        walk_stmts(fn.body, set(), init_non_for, frozenset())

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            check_function(node)

    hits.sort(key=lambda item: (item[0], item[1]))
    return [msg for _, _, msg in hits]


def _is_py_module_exports_target(target: ast.AST) -> bool:
    if not isinstance(target, ast.Attribute):
        return False
    if isinstance(target.value, ast.Name) and target.value.id == "module" and target.attr == "exports":
        return True
    if (
        isinstance(target.value, ast.Attribute)
        and isinstance(target.value.value, ast.Name)
        and target.value.value.id == "module"
        and target.value.attr == "exports"
    ):
        return True
    return False


def _is_py_identifier_keyed_exports_dict(targets: list[ast.AST], value: ast.AST | None) -> bool:
    if not any(isinstance(t, ast.Name) and t.id == "exports" for t in targets):
        return False
    if not isinstance(value, ast.Dict):
        return False
    dict_keys = [k for k in value.keys if k is not None]
    return bool(dict_keys) and all(isinstance(k, ast.Name) for k in dict_keys)


def _check_python_js_exports(tree: ast.Module, target_file_display: str) -> list[str]:
    issues: list[str] = []
    for stmt in tree.body:
        targets: list[ast.AST] = []
        value: ast.AST | None = None
        if isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
            value = stmt.value
        else:
            continue

        if any(_is_py_module_exports_target(t) for t in targets) or _is_py_identifier_keyed_exports_dict(
            targets, value
        ):
            lineno = getattr(stmt, "lineno", 0)
            issues.append(
                f"JavaScript-style 'exports' assignment at line {lineno} in Python module "
                f"'{target_file_display}'; Python modules export top-level functions/classes "
                "directly without 'exports = {...}'."
            )
    return issues


def _is_sys_argv_expr(node: ast.AST, argv_aliases: set[str]) -> bool:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "sys" and node.attr == "argv":
        return True
    if isinstance(node, ast.Name) and node.id in argv_aliases:
        return True
    return False


def _check_python_sys_argv_bounds(tree: ast.Module, target_file_display: str) -> list[str]:
    """Detect CLI off-by-one `len(sys.argv) != N` checks where N exceeds `max_read_index + 1`."""
    argv_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "sys":
            for alias in node.names:
                if alias.name == "argv":
                    argv_aliases.add(alias.asname or "argv")

    parent_map: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_map[id(child)] = parent

    subscript_indices: list[int] = []
    len_checks: list[tuple[int, int]] = []

    for node in ast.walk(tree):
        if not _is_sys_argv_expr(node, argv_aliases):
            continue
        parent = parent_map.get(id(node))
        if isinstance(parent, ast.Subscript) and parent.value is node:
            slc = parent.slice
            if isinstance(slc, ast.Constant) and isinstance(slc.value, int) and not isinstance(slc.value, bool) and slc.value >= 0:
                subscript_indices.append(slc.value)
            else:
                return []
        elif (
            isinstance(parent, ast.Call)
            and len(parent.args) == 1
            and parent.args[0] is node
            and isinstance(parent.func, ast.Name)
            and parent.func.id == "len"
        ):
            cmp_parent = parent_map.get(id(parent))
            if (
                isinstance(cmp_parent, ast.Compare)
                and cmp_parent.left is parent
                and len(cmp_parent.ops) == 1
                and len(cmp_parent.comparators) == 1
                and isinstance(cmp_parent.ops[0], (ast.NotEq, ast.Lt))
                and isinstance(cmp_parent.comparators[0], ast.Constant)
                and isinstance(cmp_parent.comparators[0].value, int)
                and not isinstance(cmp_parent.comparators[0].value, bool)
            ):
                len_checks.append((getattr(cmp_parent, "lineno", 0), cmp_parent.comparators[0].value))
        else:
            # Passed to argparse, sliced, iterated, or assigned to another variable -> do not guess.
            return []

    if not subscript_indices or not len_checks:
        return []
    max_idx = max(subscript_indices)
    if max_idx < 1:
        return []
    expected_len = max_idx + 1
    issues: list[str] = []
    for lineno, checked_n in len_checks:
        if checked_n > expected_len:
            issues.append(
                f"CLI sys.argv off-by-one bug at line {lineno} in '{target_file_display}': "
                f"'len(sys.argv)' is checked against {checked_n}, but the module only reads up to "
                f"'sys.argv[{max_idx}]' (sys.argv[0] is the script path, so {max_idx} CLI positional "
                f"argument(s) require len(sys.argv) == {expected_len}, NOT {checked_n}!)."
            )
    return issues


@dataclass(frozen=True)
class _PyFunctionArity:
    posonly: tuple[str, ...]
    pos_or_kw: tuple[str, ...]
    min_positional: int
    max_positional: int | None
    has_vararg: bool
    required_kwonly: frozenset[str]


def _extract_py_function_arities(text: str, rel_path: str) -> dict[str, _PyFunctionArity]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text, filename=rel_path)
    except (SyntaxError, ValueError, RecursionError):
        return {}

    arities: dict[str, _PyFunctionArity] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            posonly = tuple(a.arg for a in stmt.args.posonlyargs)
            pos_or_kw = tuple(a.arg for a in stmt.args.args)
            total_pos = len(posonly) + len(pos_or_kw)
            min_pos = total_pos - len(stmt.args.defaults)
            has_vararg = stmt.args.vararg is not None
            max_pos = None if has_vararg else total_pos
            req_kw = frozenset(
                kw.arg
                for kw, default in zip(stmt.args.kwonlyargs, stmt.args.kw_defaults)
                if default is None
            )
            arities[stmt.name] = _PyFunctionArity(
                posonly=posonly,
                pos_or_kw=pos_or_kw,
                min_positional=min_pos,
                max_positional=max_pos,
                has_vararg=has_vararg,
                required_kwonly=req_kw,
            )
    return arities


def _resolve_py_module(
    norm_files: Mapping[str, bytes],
    target_norm: str,
    module_name: str | None,
    level: int,
) -> str | None:
    target_parent = PurePosixPath(target_norm).parent
    mod_rel = module_name.replace(".", "/") if module_name else ""

    candidates: list[str] = []
    if level > 0:
        base = target_parent
        for _ in range(level - 1):
            base = base.parent
        prefix = base.as_posix()
        if prefix == ".":
            prefix = ""
        joined = f"{prefix}/{mod_rel}".strip("/") if mod_rel else prefix
        if joined:
            candidates.append(f"{joined}.py")
            candidates.append(f"{joined}/__init__.py")
    elif mod_rel:
        candidates.append(f"{mod_rel}.py")
        candidates.append(f"{mod_rel}/__init__.py")
        if target_parent.as_posix() != ".":
            sib = f"{target_parent.as_posix()}/{mod_rel}"
            candidates.append(f"{sib}.py")
            candidates.append(f"{sib}/__init__.py")

    for cand in candidates:
        norm_cand = _norm_path(cand)
        if norm_cand in norm_files and norm_cand != target_norm:
            return norm_cand
    return None


def _check_py_call_arity(
    call: ast.Call,
    call_label: str,
    arity: _PyFunctionArity,
) -> str | None:
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        return None
    if any(kw.arg is None for kw in call.keywords):
        return None

    n_pos = len(call.args)
    kw_names = {kw.arg for kw in call.keywords if kw.arg is not None}

    too_many = arity.max_positional is not None and n_pos > arity.max_positional

    all_pos = arity.posonly + arity.pos_or_kw
    missing_pos = False
    if n_pos < arity.min_positional:
        for idx in range(n_pos, arity.min_positional):
            param_name = all_pos[idx]
            if idx < len(arity.posonly) or param_name not in kw_names:
                missing_pos = True
                break

    if too_many or missing_pos:
        if arity.max_positional is None:
            expected = f"{arity.min_positional}+"
        elif arity.min_positional == arity.max_positional:
            expected = f"{arity.min_positional}..{arity.max_positional}"
        else:
            expected = f"{arity.min_positional}..{arity.max_positional}"
        return f"Arity mismatch calling '{call_label}': expected {expected} args, got {n_pos}."

    missing_kwonly = sorted(arity.required_kwonly - kw_names)
    if missing_kwonly:
        return (
            f"Arity mismatch calling '{call_label}': missing required keyword-only argument "
            f"'{missing_kwonly[0]}'."
        )
    return None


def _check_python_cross_file_links(
    norm_files: Mapping[str, bytes],
    target_norm: str,
    tree: ast.Module,
) -> list[str]:
    issues: list[str] = []
    cert_cache: dict[str, ArtifactCertificate] = {}
    arity_cache: dict[str, dict[str, _PyFunctionArity]] = {}

    def get_cert_and_arity(mod_path: str) -> tuple[ArtifactCertificate, dict[str, _PyFunctionArity]]:
        if mod_path not in cert_cache:
            raw = norm_files[mod_path]
            cert_cache[mod_path] = extract_artifact_certificate(mod_path, raw)
            mod_text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
            arity_cache[mod_path] = _extract_py_function_arities(mod_text, mod_path)
        return cert_cache[mod_path], arity_cache[mod_path]

    # Map local symbol -> (upstream_mod_path, orig_export_name)
    imported_symbols: dict[str, tuple[str, str]] = {}
    imported_modules: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod_path = _resolve_py_module(norm_files, target_norm, node.module, node.level)
            if mod_path is None:
                continue
            cert, _ = get_cert_and_arity(mod_path)
            export_set = set(cert.exports)
            mod_pkg_dir = PurePosixPath(mod_path).parent.as_posix()
            for alias in node.names:
                if alias.name == "*":
                    continue
                # If importing a submodule from a package __init__.py, allow submodule resolution.
                if mod_path.endswith("/__init__.py") or mod_path == "__init__.py":
                    sub_prefix = "" if mod_pkg_dir == "." else f"{mod_pkg_dir}/"
                    sub_cand = f"{sub_prefix}{alias.name}.py"
                    if sub_cand in norm_files:
                        imported_modules[alias.asname or alias.name] = sub_cand
                        continue
                if alias.name not in export_set:
                    avail = ", ".join(cert.exports) if cert.exports else "(none)"
                    issues.append(
                        f"ImportError: '{mod_path}' does not export '{alias.name}'; "
                        f"available exports: {avail}"
                    )
                else:
                    local_name = alias.asname or alias.name
                    imported_symbols[local_name] = (mod_path, alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                mod_path = _resolve_py_module(norm_files, target_norm, alias.name, 0)
                if mod_path is not None:
                    local_mod = alias.asname or alias.name.split(".", 1)[0]
                    if "." not in alias.name or alias.asname is not None:
                        imported_modules[local_mod] = mod_path

    if not imported_symbols and not imported_modules:
        return issues

    def walk_scope(stmts: list[ast.stmt], shadowed: frozenset[str]) -> None:
        local_defs: set[str] = set()
        nested_scopes: list[ast.AST] = []
        stack: list[ast.AST] = list(reversed(stmts))
        own_nodes: list[ast.AST] = []
        while stack:
            curr = stack.pop()
            if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    local_defs.add(curr.name)
                nested_scopes.append(curr)
                continue
            own_nodes.append(curr)
            if isinstance(curr, ast.Assign):
                for t in curr.targets:
                    if isinstance(t, ast.Name):
                        local_defs.add(t.id)
            elif isinstance(curr, ast.AnnAssign) and isinstance(curr.target, ast.Name):
                local_defs.add(curr.target.id)
            stack.extend(reversed(list(ast.iter_child_nodes(curr))))

        active_shadowed = shadowed | local_defs
        for node in own_nodes:
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id not in active_shadowed:
                    target_info = imported_symbols.get(node.func.id)
                    if target_info is not None:
                        mod_path, orig_name = target_info
                        _, arities = get_cert_and_arity(mod_path)
                        if orig_name in arities:
                            err = _check_py_call_arity(node, orig_name, arities[orig_name])
                            if err is not None:
                                issues.append(err)
                elif (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id not in active_shadowed
                    and node.func.value.id in imported_modules
                ):
                    mod_path = imported_modules[node.func.value.id]
                    cert, arities = get_cert_and_arity(mod_path)
                    attr = node.func.attr
                    if attr not in cert.exports:
                        avail = ", ".join(cert.exports) if cert.exports else "(none)"
                        issues.append(
                            f"ImportError: '{mod_path}' does not export '{attr}'; "
                            f"available exports: {avail}"
                        )
                    elif attr in arities:
                        err = _check_py_call_arity(node, attr, arities[attr])
                        if err is not None:
                            issues.append(err)

        for nested in nested_scopes:
            if isinstance(nested, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Walk default/decorator expressions in enclosing scope too.
                for expr in (*nested.decorator_list, *nested.args.defaults, *(d for d in nested.args.kw_defaults if d)):
                    walk_scope([ast.Expr(value=expr)], active_shadowed)
                fn_params = {
                    a.arg for a in (*nested.args.posonlyargs, *nested.args.args, *nested.args.kwonlyargs)
                }
                if nested.args.vararg is not None:
                    fn_params.add(nested.args.vararg.arg)
                if nested.args.kwarg is not None:
                    fn_params.add(nested.args.kwarg.arg)
                walk_scope(nested.body, active_shadowed | fn_params)
            elif isinstance(nested, ast.Lambda):
                lam_params = {
                    a.arg for a in (*nested.args.posonlyargs, *nested.args.args, *nested.args.kwonlyargs)
                }
                if nested.args.vararg is not None:
                    lam_params.add(nested.args.vararg.arg)
                if nested.args.kwarg is not None:
                    lam_params.add(nested.args.kwarg.arg)
                walk_scope([ast.Expr(value=nested.body)], active_shadowed | lam_params)
            elif isinstance(nested, ast.ClassDef):
                walk_scope(nested.body, active_shadowed)

    # At module top-level, imported symbols themselves are not shadowed unless reassigned later.
    walk_scope(tree.body, frozenset())

    # Detect `new_list = fn(my_list, ...); my_list.extend(new_list)` / `my_list.extend(fn(my_list, ...))` container duplication.
    def _resolve_called_import(call_node: ast.Call) -> tuple[str, str] | None:
        if isinstance(call_node.func, ast.Name) and call_node.func.id in imported_symbols:
            return imported_symbols[call_node.func.id]
        if (
            isinstance(call_node.func, ast.Attribute)
            and isinstance(call_node.func.value, ast.Name)
            and call_node.func.value.id in imported_modules
        ):
            return (imported_modules[call_node.func.value.id], call_node.func.attr)
        return None

    alias_from_container: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            val = node.value
            tgt = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else (node.target if isinstance(node, ast.AnnAssign) else None)
            if isinstance(tgt, ast.Name) and isinstance(val, ast.Call) and val.args and isinstance(val.args[0], ast.Name):
                imp = _resolve_called_import(val)
                if imp is not None and tgt.id != val.args[0].id:
                    alias_from_container[tgt.id] = (val.args[0].id, imp[1])

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"extend", "append"}
            and isinstance(node.func.value, ast.Name)
            and len(node.args) == 1
        ):
            container_id = node.func.value.id
            arg0 = node.args[0]
            dup_fn_name: str | None = None
            if isinstance(arg0, ast.Call) and arg0.args and isinstance(arg0.args[0], ast.Name) and arg0.args[0].id == container_id:
                imp = _resolve_called_import(arg0)
                if imp is not None:
                    dup_fn_name = imp[1]
            elif isinstance(arg0, ast.Name) and arg0.id in alias_from_container:
                orig_container, fn_nm = alias_from_container[arg0.id]
                if orig_container == container_id:
                    dup_fn_name = fn_nm
            if dup_fn_name is not None:
                issues.append(
                    f"Container duplication bug in '{target_norm}': '{dup_fn_name}({container_id}, ...)' "
                    f"returns the full updated '{container_id}' list (or mutates '{container_id}' in-place), "
                    f"so calling '{container_id}.{node.func.attr}(...)' duplicates existing entries! "
                    f"Assign '{container_id} = {dup_fn_name}({container_id}, ...)' without '.{node.func.attr}(...)'."
                )

    return list(_dedupe(issues))


# ---------------------------------------------------------------------------
# JavaScript Lexical Scrubber & Structural Analyzer
# ---------------------------------------------------------------------------


def _scrub_javascript(source: str) -> tuple[str, str]:
    """Return `(no_comments, code_skeleton)` with 1:1 character offsets into `source`.

    - `no_comments`: comments replaced with spaces (newlines preserved), string literals kept intact.
    - `code_skeleton`: comments AND string/regex literal interiors replaced with spaces (quotes/newlines kept).
    """
    n = len(source)
    nc: list[str] = []
    sk: list[str] = []
    i = 0
    brace_depth = 0
    template_brace_stack: list[int] = []
    can_start_regex = True

    def consume_template_segment() -> None:
        nonlocal i, brace_depth, can_start_regex
        while i < n:
            ch = source[i]
            if ch == "\\":
                nc.append(ch)
                sk.append(" ")
                i += 1
                if i < n:
                    c2 = source[i]
                    nc.append(c2)
                    sk.append(c2 if c2 in "\r\n" else " ")
                    i += 1
                continue
            if ch == "`":
                nc.append("`")
                sk.append("`")
                i += 1
                can_start_regex = False
                return
            if ch == "$" and i + 1 < n and source[i + 1] == "{":
                nc.append("${")
                sk.append("${")
                template_brace_stack.append(brace_depth)
                brace_depth += 1
                i += 2
                can_start_regex = True
                return
            nc.append(ch)
            sk.append(ch if ch in "\r\n" else " ")
            i += 1

    while i < n:
        ch = source[i]
        if ch in " \t\r\n":
            nc.append(ch)
            sk.append(ch)
            i += 1
            continue

        if ch.isalpha() or ch in "_$":
            start = i
            i += 1
            while i < n and (source[i].isalnum() or source[i] in "_$"):
                i += 1
            word = source[start:i]
            nc.append(word)
            sk.append(word)
            can_start_regex = word in _JS_REGEX_PRECEDING_KEYWORDS
            continue

        if ch == "/":
            if i + 1 < n and source[i + 1] == "/":
                while i < n and source[i] not in "\r\n":
                    nc.append(" ")
                    sk.append(" ")
                    i += 1
                continue
            if i + 1 < n and source[i + 1] == "*":
                nc.append("  ")
                sk.append("  ")
                i += 2
                while i < n:
                    if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                        nc.append("  ")
                        sk.append("  ")
                        i += 2
                        break
                    c = source[i]
                    nc.append(c if c in "\r\n" else " ")
                    sk.append(c if c in "\r\n" else " ")
                    i += 1
                continue
            if can_start_regex:
                nc.append("/")
                sk.append("/")
                i += 1
                in_class = False
                while i < n:
                    c = source[i]
                    if c in "\r\n":
                        break
                    if c == "\\":
                        nc.append(c)
                        sk.append(" ")
                        i += 1
                        if i < n and source[i] not in "\r\n":
                            nc.append(source[i])
                            sk.append(" ")
                            i += 1
                        continue
                    if c == "[":
                        in_class = True
                        nc.append(c)
                        sk.append(" ")
                        i += 1
                        continue
                    if c == "]":
                        in_class = False
                        nc.append(c)
                        sk.append(" ")
                        i += 1
                        continue
                    if c == "/" and not in_class:
                        nc.append("/")
                        sk.append("/")
                        i += 1
                        while i < n and source[i].isalpha():
                            nc.append(source[i])
                            sk.append(" ")
                            i += 1
                        break
                    nc.append(c)
                    sk.append(" ")
                    i += 1
                can_start_regex = False
                continue
            nc.append("/")
            sk.append("/")
            i += 1
            can_start_regex = True
            continue

        if ch in ("'", '"'):
            quote = ch
            nc.append(quote)
            sk.append(quote)
            i += 1
            while i < n:
                c = source[i]
                if c == "\\":
                    nc.append(c)
                    sk.append(" ")
                    i += 1
                    if i < n:
                        c2 = source[i]
                        nc.append(c2)
                        sk.append(c2 if c2 in "\r\n" else " ")
                        i += 1
                    continue
                if c == quote:
                    nc.append(quote)
                    sk.append(quote)
                    i += 1
                    break
                if c in "\r\n":
                    nc.append(c)
                    sk.append(c)
                    i += 1
                    break
                nc.append(c)
                sk.append(" ")
                i += 1
            can_start_regex = False
            continue

        if ch == "`":
            nc.append("`")
            sk.append("`")
            i += 1
            consume_template_segment()
            continue

        if ch == "{":
            brace_depth += 1
            nc.append("{")
            sk.append("{")
            i += 1
            can_start_regex = True
            continue

        if ch == "}":
            if template_brace_stack and brace_depth == template_brace_stack[-1] + 1:
                brace_depth -= 1
                template_brace_stack.pop()
                nc.append("}")
                sk.append("}")
                i += 1
                consume_template_segment()
                continue
            brace_depth = max(0, brace_depth - 1)
            nc.append("}")
            sk.append("}")
            i += 1
            can_start_regex = True
            continue

        if source.startswith(("++", "--"), i):
            op2 = source[i : i + 2]
            nc.append(op2)
            sk.append(op2)
            i += 2
            # Postfix `x++` keeps `can_start_regex = False`; prefix `++x` keeps `True`.
            continue

        nc.append(ch)
        sk.append(ch)
        i += 1
        can_start_regex = ch in "([=:;,!&|?~^+-*%<>"

    return "".join(nc), "".join(sk)


def _find_matching_delim(skeleton: str, open_pos: int, open_ch: str, close_ch: str) -> int:
    """Return index of matching `close_ch` in `skeleton`, or `-1` if unbalanced."""
    depth = 0
    for idx in range(open_pos, len(skeleton)):
        ch = skeleton[idx]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _split_top_level(segment: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    depth_paren = 0
    depth_brace = 0
    depth_bracket = 0
    start = 0
    for idx, ch in enumerate(segment):
        if ch == "(":
            depth_paren += 1
        elif ch == ")":
            depth_paren = max(0, depth_paren - 1)
        elif ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        elif ch == "[":
            depth_bracket += 1
        elif ch == "]":
            depth_bracket = max(0, depth_bracket - 1)
        elif ch == sep and depth_paren == 0 and depth_brace == 0 and depth_bracket == 0:
            parts.append(segment[start:idx])
            start = idx + 1
    parts.append(segment[start:])
    return parts


def _format_js_params_and_names(raw_params: str) -> tuple[str, tuple[str, ...]]:
    stripped = raw_params.strip()
    if not stripped:
        return "()", ()

    formatted: list[str] = []
    param_names: list[str] = []
    for raw_item in _split_top_level(stripped, ","):
        item = raw_item.strip()
        if not item:
            continue
        eq_parts = _split_top_level(item, "=")
        lhs = eq_parts[0].strip()
        has_default = len(eq_parts) > 1
        if lhs.startswith("..."):
            rest_name = lhs[3:].strip()
            formatted.append(f"...{rest_name}")
            if _JS_IDENT_RE.fullmatch(rest_name):
                param_names.append(rest_name)
        elif _JS_IDENT_RE.fullmatch(lhs):
            formatted.append(f"{lhs}=..." if has_default else lhs)
            param_names.append(lhs)
        else:
            compact_lhs = re.sub(r"\s+", " ", lhs)
            formatted.append(f"{compact_lhs}=..." if has_default else compact_lhs)
            for ident in _JS_IDENT_RE.findall(lhs):
                param_names.append(ident)

    return f"({', '.join(formatted)})", _dedupe(param_names)


def _is_pure_js_function(
    param_names: tuple[str, ...],
    body_skeleton: str,
    *,
    is_concise_arrow: bool,
    func_name: str = "",
) -> bool:
    if func_name and func_name.startswith(_IMPURE_FUNC_NAME_PREFIXES):
        return False

    if is_concise_arrow:
        trimmed = body_skeleton.strip()
        if not trimmed or trimmed.startswith("void "):
            return False
    else:
        if not re.search(r"\breturn(?:[ \t]+[^;\s}]|[ \t]*[\(\[\{'\"`])", body_skeleton):
            return False

    if _JS_IMPURE_EFFECT_RE.search(body_skeleton):
        return False

    for param in param_names:
        esc = re.escape(param)
        chain = rf"(?<![.\w$]){esc}(?:\s*\.\s*[A-Za-z_$][\w$]*|\s*\[[^\]]*\])*"
        # Mutating collection methods called directly on param or nested property/element of param.
        if re.search(
            rf"{chain}\s*\.\s*(?:push|splice|pop|shift|unshift|sort|reverse|fill|copyWithin)\s*\(",
            body_skeleton,
        ):
            return False
        # Subscript assignment / increment / delete on param (e.g. arr[i] = x, arr[i] += 1, arr[i]++).
        if re.search(
            rf"{chain}\s*\[[^\]]*\]\s*(?:=(?!=)|[+\-*/%&|^]=|\?\?=|\|\|=|&&=|\+\+|--)",
            body_skeleton,
        ):
            return False
        if re.search(rf"(?:\bdelete\s+|\+\+|--)\s*{chain}\s*\[[^\]]*\]", body_skeleton):
            return False
        # Property assignment / increment / delete on param (e.g. obj.x = 1, obj.x += 1, obj.x++).
        if re.search(
            rf"{chain}\s*\.\s*[A-Za-z_$][\w$]*\s*(?:=(?!=)|[+\-*/%&|^]=|\?\?=|\|\|=|&&=|\+\+|--)",
            body_skeleton,
        ):
            return False
        if re.search(rf"(?:\bdelete\s+|\+\+|--)\s*{chain}\s*\.\s*[A-Za-z_$][\w$]*", body_skeleton):
            return False
        if re.search(rf"\bObject\.assign\s*\(\s*{esc}\b", body_skeleton):
            return False

    return True


@dataclass(frozen=True)
class _JSFuncInfo:
    signature: str
    is_pure: bool


def _parse_js_rhs_function(
    skeleton: str,
    rhs_start: int,
    *,
    func_name: str = "",
) -> tuple[_JSFuncInfo, int] | None:
    """Try parsing a function expression or arrow function starting at `rhs_start` in `skeleton`."""
    n = len(skeleton)
    pos = rhs_start
    while pos < n and skeleton[pos].isspace():
        pos += 1

    # Case 1: `[async] function [*] [name] (params) { body }`
    fn_match = re.match(r"(?:async\s+)?function(?:\s*\*)?(?:\s+([A-Za-z_$][\w$]*))?\s*\(", skeleton[pos:])
    if fn_match:
        expr_name = fn_match.group(1) or func_name
        open_paren = pos + fn_match.end() - 1
        close_paren = _find_matching_delim(skeleton, open_paren, "(", ")")
        if close_paren == -1:
            return None
        brace_pos = close_paren + 1
        while brace_pos < n and skeleton[brace_pos].isspace():
            brace_pos += 1
        if brace_pos >= n or skeleton[brace_pos] != "{":
            return None
        close_brace = _find_matching_delim(skeleton, brace_pos, "{", "}")
        if close_brace == -1:
            return None
        sig, pnames = _format_js_params_and_names(skeleton[open_paren + 1 : close_paren])
        body = skeleton[brace_pos + 1 : close_brace]
        is_pure = _is_pure_js_function(
            pnames,
            body,
            is_concise_arrow=False,
            func_name=expr_name,
        )
        if func_name and func_name.startswith(_IMPURE_FUNC_NAME_PREFIXES):
            is_pure = False
        return _JSFuncInfo(sig, is_pure), close_brace + 1

    # Case 2: `[async] (params) => { body } | expr`
    arrow_paren = re.match(r"(?:async\s+)?\(", skeleton[pos:])
    if arrow_paren:
        open_paren = pos + arrow_paren.end() - 1
        close_paren = _find_matching_delim(skeleton, open_paren, "(", ")")
        if close_paren != -1:
            after = close_paren + 1
            while after < n and skeleton[after].isspace():
                after += 1
            if skeleton.startswith("=>", after):
                sig, pnames = _format_js_params_and_names(skeleton[open_paren + 1 : close_paren])
                return _finish_js_arrow_body(skeleton, after + 2, sig, pnames, func_name=func_name)

    # Case 3: `[async] singleIdent => { body } | expr`
    single_arrow = re.match(r"(?:async\s+)?([A-Za-z_$][\w$]*)\s*=>", skeleton[pos:])
    if single_arrow:
        ident = single_arrow.group(1)
        sig, pnames = f"({ident})", (ident,)
        return _finish_js_arrow_body(skeleton, pos + single_arrow.end(), sig, pnames, func_name=func_name)

    return None


def _finish_js_arrow_body(
    skeleton: str,
    body_start: int,
    sig: str,
    pnames: tuple[str, ...],
    *,
    func_name: str = "",
) -> tuple[_JSFuncInfo, int] | None:
    n = len(skeleton)
    pos = body_start
    while pos < n and skeleton[pos].isspace():
        pos += 1
    if pos >= n:
        return None
    if skeleton[pos] == "{":
        close_brace = _find_matching_delim(skeleton, pos, "{", "}")
        if close_brace == -1:
            return None
        body = skeleton[pos + 1 : close_brace]
        return (
            _JSFuncInfo(
                sig,
                _is_pure_js_function(pnames, body, is_concise_arrow=False, func_name=func_name),
            ),
            close_brace + 1,
        )

    # Concise expression body: scan until top-level `,`, `;`, `\n` (outside parens/braces/brackets), or `}`.
    depth_p = 0
    depth_b = 0
    depth_k = 0
    end = pos
    while end < n:
        ch = skeleton[end]
        if ch == "(":
            depth_p += 1
        elif ch == ")":
            if depth_p == 0:
                break
            depth_p -= 1
        elif ch == "{":
            depth_b += 1
        elif ch == "}":
            if depth_b == 0:
                break
            depth_b -= 1
        elif ch == "[":
            depth_k += 1
        elif ch == "]":
            if depth_k == 0:
                break
            depth_k -= 1
        elif ch in ",;" and depth_p == 0 and depth_b == 0 and depth_k == 0:
            break
        end += 1
    expr = skeleton[pos:end]
    return (
        _JSFuncInfo(
            sig,
            _is_pure_js_function(pnames, expr, is_concise_arrow=True, func_name=func_name),
        ),
        end,
    )


def _parse_js_object_members(
    obj_body: str,
    local_funcs: Mapping[str, _JSFuncInfo],
) -> tuple[list[str], dict[str, _JSFuncInfo]]:
    members: list[str] = []
    func_map: dict[str, _JSFuncInfo] = {}
    for raw_entry in _split_top_level(obj_body, ","):
        entry = raw_entry.strip()
        if not entry or entry.startswith("..."):
            continue

        # 1. Method shorthand: `[async] name(params) { body }`
        m_short = re.match(r"^(?:async\s+)?([A-Za-z_$][\w$]*)\s*\(", entry)
        if m_short and m_short.group(1) not in {"get", "set", "function"}:
            prop = m_short.group(1)
            open_p = m_short.end() - 1
            close_p = _find_matching_delim(entry, open_p, "(", ")")
            if close_p != -1:
                rest = entry[close_p + 1 :].lstrip()
                if rest.startswith("{"):
                    close_b = _find_matching_delim(rest, 0, "{", "}")
                    if close_b != -1:
                        sig, pnames = _format_js_params_and_names(entry[open_p + 1 : close_p])
                        body = rest[1:close_b]
                        members.append(prop)
                        func_map[prop] = _JSFuncInfo(
                            sig,
                            _is_pure_js_function(
                                pnames,
                                body,
                                is_concise_arrow=False,
                                func_name=prop,
                            ),
                        )
                        continue

        # 2. Key-value property: `prop: rhs`
        colon_parts = _split_top_level(entry, ":")
        if len(colon_parts) >= 2:
            prop_raw = colon_parts[0].strip()
            if _JS_IDENT_RE.fullmatch(prop_raw):
                prop = prop_raw
                rhs = ":".join(colon_parts[1:]).strip()
                members.append(prop)
                parsed_fn = _parse_js_rhs_function(rhs, 0, func_name=prop)
                if parsed_fn is not None:
                    func_map[prop] = parsed_fn[0]
                elif _JS_IDENT_RE.fullmatch(rhs) and rhs in local_funcs:
                    base_info = local_funcs[rhs]
                    func_map[prop] = _JSFuncInfo(
                        base_info.signature,
                        base_info.is_pure and not prop.startswith(_IMPURE_FUNC_NAME_PREFIXES),
                    )
            continue

        # 3. Shorthand identifier: `prop`
        if _JS_IDENT_RE.fullmatch(entry):
            members.append(entry)
            if entry in local_funcs:
                func_map[entry] = local_funcs[entry]

    return members, func_map


def _extract_js_certificate(rel_path: str, text: str) -> ArtifactCertificate:
    _, skeleton = _scrub_javascript(text)

    # Pass 1: discover local functions and local object literals for shorthand / alias resolution.
    local_funcs: dict[str, _JSFuncInfo] = {}
    for m in re.finditer(r"\b(?:async\s+)?function(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(", skeleton):
        fname = m.group(1)
        open_p = m.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        bpos = close_p + 1
        while bpos < len(skeleton) and skeleton[bpos].isspace():
            bpos += 1
        if bpos < len(skeleton) and skeleton[bpos] == "{":
            close_b = _find_matching_delim(skeleton, bpos, "{", "}")
            if close_b != -1:
                sig, pnames = _format_js_params_and_names(skeleton[open_p + 1 : close_p])
                body = skeleton[bpos + 1 : close_b]
                local_funcs[fname] = _JSFuncInfo(
                    sig,
                    _is_pure_js_function(
                        pnames,
                        body,
                        is_concise_arrow=False,
                        func_name=fname,
                    ),
                )

    def _unwrap_object_freeze_pos(skel: str, pos: int) -> int:
        while pos < len(skel) and skel[pos].isspace():
            pos += 1
        fm = re.match(r"Object\s*\.\s*(?:freeze|seal)\s*\(", skel[pos:])
        if fm is not None:
            pos += fm.end()
            while pos < len(skel) and skel[pos].isspace():
                pos += 1
        return pos

    def _extract_iife_returned_object(skel: str, open_paren_pos: int) -> tuple[list[str], dict[str, _JSFuncInfo]] | None:
        close_p = _find_matching_delim(skel, open_paren_pos, "(", ")")
        iife_seg = skel[open_paren_pos : (close_p + 1 if close_p != -1 else len(skel))]
        for ret_m in re.finditer(r"\breturn\b", iife_seg):
            rpos = _unwrap_object_freeze_pos(iife_seg, ret_m.end())
            if rpos < len(iife_seg) and iife_seg[rpos] == "{":
                ret_close = _find_matching_delim(iife_seg, rpos, "{", "}")
                if ret_close != -1:
                    return _parse_js_object_members(iife_seg[rpos + 1 : ret_close], local_funcs)
        return None

    local_objects: dict[str, tuple[list[str], dict[str, _JSFuncInfo]]] = {}
    for m in re.finditer(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=(?!=)", skeleton):
        vname = m.group(1)
        rhs_pos = _unwrap_object_freeze_pos(skeleton, m.end())
        if rhs_pos < len(skeleton) and skeleton[rhs_pos] == "{":
            close_b = _find_matching_delim(skeleton, rhs_pos, "{", "}")
            if close_b != -1:
                local_objects[vname] = _parse_js_object_members(
                    skeleton[rhs_pos + 1 : close_b],
                    local_funcs,
                )
        elif rhs_pos < len(skeleton) and skeleton[rhs_pos] == "(":
            parsed_fn = _parse_js_rhs_function(skeleton, rhs_pos, func_name=vname)
            if parsed_fn is not None:
                # Check if immediately invoked `(...)(...)` IIFE returning an object literal!
                fn_end = parsed_fn[1]
                after_fn = fn_end
                while after_fn < len(skeleton) and skeleton[after_fn].isspace():
                    after_fn += 1
                if after_fn < len(skeleton) and skeleton[after_fn] == "(":
                    iife_obj = _extract_iife_returned_object(skeleton, rhs_pos)
                    if iife_obj is not None:
                        local_objects[vname] = iife_obj
                    else:
                        local_funcs[vname] = parsed_fn[0]
                else:
                    local_funcs[vname] = parsed_fn[0]
            else:
                iife_obj = _extract_iife_returned_object(skeleton, rhs_pos)
                if iife_obj is not None:
                    local_objects[vname] = iife_obj
        else:
            parsed_fn = _parse_js_rhs_function(skeleton, rhs_pos, func_name=vname)
            if parsed_fn is not None:
                local_funcs[vname] = parsed_fn[0]

    # Also detect IIFE global parameter aliases: `(function(root) { ... })(globalThis | window)` or `((root) => { ... })(globalThis)`
    global_aliases: set[str] = {"globalThis", "window"}
    for m in re.finditer(r"\(\s*(?:function\s*)?\(\s*([A-Za-z_$][\w$]*)\s*\)\s*(?:=>\s*)?\{", skeleton):
        param_alias = m.group(1)
        open_b = m.end() - 1
        close_b = _find_matching_delim(skeleton, open_b, "{", "}")
        if close_b != -1:
            tail = skeleton[close_b + 1 : close_b + 120]
            if re.match(r"^\s*\)\s*\(\s*(?:globalThis|window|typeof\s+(?:globalThis|window))\b", tail):
                global_aliases.add(param_alias)

    global_prefix = "|".join(re.escape(g) for g in sorted(global_aliases))

    namespaces: list[str] = []
    exports: list[str] = []
    signatures: dict[str, str] = {}
    pure_functions: list[str] = []
    ns_local_aliases: dict[str, str] = {}

    def register_export(export_name: str, info: _JSFuncInfo | None) -> None:
        exports.append(export_name)
        if info is not None:
            signatures[export_name] = info.signature
            short_name = export_name.rsplit(".", 1)[-1]
            if info.is_pure and not short_name.startswith(_IMPURE_FUNC_NAME_PREFIXES):
                pure_functions.append(export_name)

    # Pass 2: namespaces `globalThis.<Name> = ...` or `window.<Name> = ...`
    ns_assign_re = re.compile(rf"\b(?:{global_prefix})\.([A-Za-z_$][\w$]*)\s*=(?!=)")
    for m in ns_assign_re.finditer(skeleton):
        ns_name = m.group(1)
        if ns_name in {"onload", "onerror"}:
            continue
        namespaces.append(ns_name)
        rhs_pos = m.end()
        # Unwrap chained assignments such as `window.Board = globalThis.Board = { ... }`
        while True:
            while rhs_pos < len(skeleton) and skeleton[rhs_pos].isspace():
                rhs_pos += 1
            chained = re.match(rf"(?:{global_prefix})\.([A-Za-z_$][\w$]*)\s*=(?!=)", skeleton[rhs_pos:])
            if chained:
                namespaces.append(chained.group(1))
                rhs_pos += chained.end()
                continue
            break

        rhs_pos = _unwrap_object_freeze_pos(skeleton, rhs_pos)
        if rhs_pos < len(skeleton) and skeleton[rhs_pos] == "{":
            close_b = _find_matching_delim(skeleton, rhs_pos, "{", "}")
            if close_b != -1:
                members, fmap = _parse_js_object_members(skeleton[rhs_pos + 1 : close_b], local_funcs)
                for member in members:
                    register_export(f"{ns_name}.{member}", fmap.get(member))
        else:
            ident_m = re.match(r"([A-Za-z_$][\w$]*)", skeleton[rhs_pos:])
            if ident_m:
                rhs_ident = ident_m.group(1)
                ns_local_aliases[rhs_ident] = ns_name
                if rhs_ident in local_objects:
                    members, fmap = local_objects[rhs_ident]
                    for member in members:
                        register_export(f"{ns_name}.{member}", fmap.get(member))
            elif skeleton[rhs_pos:].startswith("("):
                iife_obj = _extract_iife_returned_object(skeleton, rhs_pos)
                if iife_obj is not None:
                    members, fmap = iife_obj
                    for member in members:
                        register_export(f"{ns_name}.{member}", fmap.get(member))

    # Direct method attachments: `globalThis.Name.fn = ...` or `Name.fn = ...`
    known_ns = set(namespaces) | set(ns_local_aliases.keys())
    if known_ns:
        ns_alt = "|".join(re.escape(x) for x in sorted(known_ns))
        prop_re = re.compile(
            rf"(?:\b(?:{global_prefix})\.)?\b(?P<holder>{ns_alt})\.(?P<prop>[A-Za-z_$][\w$]*)\s*=(?!=)"
        )
        for m in prop_re.finditer(skeleton):
            holder = m.group("holder")
            canonical_ns = ns_local_aliases.get(holder, holder)
            if canonical_ns not in namespaces:
                continue
            prop = m.group("prop")
            rhs_pos = m.end()
            parsed_fn = _parse_js_rhs_function(skeleton, rhs_pos, func_name=prop)
            if parsed_fn is not None:
                register_export(f"{canonical_ns}.{prop}", parsed_fn[0])
            else:
                ident_m = re.match(r"\s*([A-Za-z_$][\w$]*)", skeleton[rhs_pos:])
                info = local_funcs.get(ident_m.group(1)) if ident_m else None
                register_export(f"{canonical_ns}.{prop}", info)

    # Pass 3: CommonJS `module.exports = ...`, `module.exports.fn = ...`, `exports.fn = ...`
    for m in re.finditer(r"\bmodule\.exports\s*=(?!=)", skeleton):
        rhs_pos = m.end()
        while rhs_pos < len(skeleton) and skeleton[rhs_pos].isspace():
            rhs_pos += 1
        if rhs_pos < len(skeleton) and skeleton[rhs_pos] == "{":
            close_b = _find_matching_delim(skeleton, rhs_pos, "{", "}")
            if close_b != -1:
                members, fmap = _parse_js_object_members(skeleton[rhs_pos + 1 : close_b], local_funcs)
                for member in members:
                    register_export(member, fmap.get(member))
        else:
            ident_m = re.match(r"([A-Za-z_$][\w$]*)", skeleton[rhs_pos:])
            if ident_m:
                rhs_ident = ident_m.group(1)
                if rhs_ident in local_objects:
                    members, fmap = local_objects[rhs_ident]
                    for member in members:
                        register_export(member, fmap.get(member))
                elif rhs_ident in local_funcs:
                    register_export(rhs_ident, local_funcs[rhs_ident])

    for m in re.finditer(r"\b(?:module\.)?exports\.([A-Za-z_$][\w$]*)\s*=(?!=)", skeleton):
        prop = m.group(1)
        rhs_pos = m.end()
        parsed_fn = _parse_js_rhs_function(skeleton, rhs_pos, func_name=prop)
        if parsed_fn is not None:
            register_export(prop, parsed_fn[0])
        else:
            ident_m = re.match(r"\s*([A-Za-z_$][\w$]*)", skeleton[rhs_pos:])
            info = local_funcs.get(ident_m.group(1)) if ident_m else None
            register_export(prop, info)

    # Pass 4: ES module named exports (`export function fn`, `export const fn =`, `export { a, b }`)
    for m in re.finditer(r"\bexport\s+(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", skeleton):
        fname = m.group(1)
        register_export(fname, local_funcs.get(fname))
    for m in re.finditer(r"\bexport\s+(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=(?!=)", skeleton):
        vname = m.group(1)
        register_export(vname, local_funcs.get(vname))
    for m in re.finditer(r"\bexport\s*\{([^}]*)\}", skeleton):
        for part in _split_top_level(m.group(1), ","):
            tokens = [t.strip() for t in re.split(r"\bas\b", part.strip()) if t.strip()]
            if tokens and _JS_IDENT_RE.fullmatch(tokens[0]):
                orig = tokens[0]
                exported = tokens[-1] if _JS_IDENT_RE.fullmatch(tokens[-1]) else orig
                register_export(exported, local_funcs.get(orig))

    return ArtifactCertificate(
        path=rel_path,
        language="javascript",
        exports=_dedupe(exports),
        signatures=MappingProxyType(signatures),
        pure_functions=_dedupe(pure_functions),
        namespaces=_dedupe(namespaces),
    )


def _clean_node_syntax_error(err: str) -> str:
    lines: list[str] = []
    for line in err.splitlines():
        if line.lstrip().startswith("at ") or line.strip().startswith("Node.js v"):
            continue
        lines.append(line)
    return "\n".join(lines).strip() or err


def _check_js_switch_redeclarations(skeleton: str) -> list[str]:
    issues: list[str] = []
    for m in re.finditer(r"\bswitch\s*\(", skeleton):
        open_p = m.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        bpos = close_p + 1
        while bpos < len(skeleton) and skeleton[bpos].isspace():
            bpos += 1
        if bpos >= len(skeleton) or skeleton[bpos] != "{":
            continue
        close_b = _find_matching_delim(skeleton, bpos, "{", "}")
        if close_b == -1:
            continue

        # Collect top-level segments inside the switch block at relative brace depth 0.
        top_level_chars: list[str] = []
        depth = 0
        for idx in range(bpos + 1, close_b):
            ch = skeleton[idx]
            if ch == "{":
                depth += 1
                top_level_chars.append(" ")
            elif ch == "}":
                depth = max(0, depth - 1)
                top_level_chars.append(" ")
            elif depth == 0:
                top_level_chars.append(ch)
            else:
                top_level_chars.append(" ")
        unbraced = "".join(top_level_chars)
        seen: set[str] = set()
        dupes: list[str] = []
        for decl in re.finditer(r"\b(?:const|let)\s+([A-Za-z_$][\w$]*)", unbraced):
            ident = decl.group(1)
            if ident in seen:
                dupes.append(ident)
            else:
                seen.add(ident)
        for ident in _dedupe(dupes):
            issues.append(
                f"Switch statement redeclares '{ident}' across unbraced cases; "
                "wrap case bodies in '{ ... }' blocks."
            )
    return issues


@dataclass
class _JSScope:
    start: int
    end: int
    parent: _JSScope | None = None
    consts: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    mutables: set[str] = field(default_factory=set)
    children: list[_JSScope] = field(default_factory=list)


def _split_js_declarator_clause(clause: str) -> tuple[str, str | None]:
    depth_p = 0
    depth_b = 0
    depth_k = 0
    n = len(clause)
    for idx, ch in enumerate(clause):
        if ch == "(":
            depth_p += 1
        elif ch == ")":
            depth_p = max(0, depth_p - 1)
        elif ch == "{":
            depth_b += 1
        elif ch == "}":
            depth_b = max(0, depth_b - 1)
        elif ch == "[":
            depth_k += 1
        elif ch == "]":
            depth_k = max(0, depth_k - 1)
        elif ch == "=" and depth_p == 0 and depth_b == 0 and depth_k == 0:
            prev_ch = clause[idx - 1] if idx > 0 else ""
            next_ch = clause[idx + 1] if idx + 1 < n else ""
            if prev_ch not in "=!<>?" and next_ch not in "=>":
                return clause[:idx], clause[idx + 1 :]
    return clause, None


def _extract_binding_idents(pattern: str) -> list[str]:
    """Extract bound identifier names from a JS declaration LHS (identifier or destructuring)."""
    trimmed = pattern.strip()
    if _JS_IDENT_RE.fullmatch(trimmed):
        return [trimmed]
    idents: list[str] = []
    if trimmed.startswith("{") and trimmed.endswith("}"):
        for part in _split_top_level(trimmed[1:-1], ","):
            item = part.strip()
            if not item:
                continue
            if item.startswith("..."):
                idents.extend(_extract_binding_idents(item[3:]))
                continue
            eq_lhs, _ = _split_js_declarator_clause(item)
            colon_parts = _split_top_level(eq_lhs.strip(), ":")
            target = colon_parts[-1].strip()
            idents.extend(_extract_binding_idents(target))
    elif trimmed.startswith("[") and trimmed.endswith("]"):
        for part in _split_top_level(trimmed[1:-1], ","):
            item = part.strip()
            if not item:
                continue
            if item.startswith("..."):
                idents.extend(_extract_binding_idents(item[3:]))
                continue
            eq_lhs, _ = _split_js_declarator_clause(item)
            idents.extend(_extract_binding_idents(eq_lhs.strip()))
    return idents


def _extract_js_param_bindings(raw_params: str) -> list[str]:
    stripped = raw_params.strip()
    if not stripped:
        return []
    names: list[str] = []
    for raw_item in _split_top_level(stripped, ","):
        item = raw_item.strip()
        if not item:
            continue
        if item.startswith("..."):
            names.extend(_extract_binding_idents(item[3:]))
            continue
        lhs, _ = _split_js_declarator_clause(item)
        names.extend(_extract_binding_idents(lhs))
    return names


def _check_js_const_reassignments(skeleton: str) -> list[str]:
    n = len(skeleton)
    root = _JSScope(start=0, end=n)
    all_scopes: list[_JSScope] = [root]

    # Build brace/for/function scope tree.
    scope_stack: list[_JSScope] = [root]
    pending_params: dict[int, set[str]] = {}
    param_default_spans: list[tuple[int, int, set[str]]] = []

    for m in re.finditer(
        r"\bfunction(?:\s*\*)?(?:\s+([A-Za-z_$][\w$]*))?\s*\("
        r"|\bcatch\s*\("
        r"|\b([A-Za-z_$][\w$]*)\s*\(",
        skeleton,
    ):
        open_p = m.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        lead_word = m.group(2)
        if lead_word in {"if", "for", "while", "switch"}:
            continue
        bpos = close_p + 1
        while bpos < n and skeleton[bpos].isspace():
            bpos += 1
        if skeleton.startswith("=>", bpos):
            bpos += 2
            while bpos < n and skeleton[bpos].isspace():
                bpos += 1
        if bpos < n and skeleton[bpos] == "{":
            _, pnames = _format_js_params_and_names(skeleton[open_p + 1 : close_p])
            pset = set(pnames)
            pending_params.setdefault(bpos, set()).update(pset)
            param_default_spans.append((open_p, close_p, pset))

    # Also capture `(a, b) => { ... }` and `x => { ... }` parameter lists.
    for m in re.finditer(r"\(([^()]*)\)\s*=>\s*\{|(?<![.\w$])([A-Za-z_$][\w$]*)\s*=>\s*\{", skeleton):
        brace_idx = m.end() - 1
        raw_p = m.group(1) if m.group(1) is not None else m.group(2)
        _, pnames = _format_js_params_and_names(raw_p)
        pset = set(pnames)
        pending_params.setdefault(brace_idx, set()).update(pset)
        param_default_spans.append((m.start(), brace_idx, pset))

    # Also capture `for (const/let ...; ...; ...) { ... }` header scopes.
    for_header_scopes: dict[int, tuple[int, set[str], dict[str, list[tuple[int, int]]]]] = {}
    for m in re.finditer(r"\bfor\s*(?:await\s*)?\(", skeleton):
        open_p = m.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        header = skeleton[open_p + 1 : close_p]
        hdr_mut: set[str] = set()
        hdr_const: dict[str, list[tuple[int, int]]] = {}
        decl_m = re.match(r"^\s*(const|let|var)\s+", header)
        if decl_m:
            kind = decl_m.group(1)
            rest_start = open_p + 1 + decl_m.end()
            semi_idx = header.find(";")
            in_of_m = re.search(r"\b(?:in|of)\b", header)
            if semi_idx != -1:
                decl_seg = skeleton[rest_start : open_p + 1 + semi_idx]
            elif in_of_m is not None:
                decl_seg = skeleton[rest_start : open_p + 1 + in_of_m.start()]
            else:
                decl_seg = ""
            for clause in _split_top_level(decl_seg, ","):
                lhs = _split_top_level(clause, "=")[0]
                for ident in _extract_binding_idents(lhs):
                    if kind == "const":
                        hdr_const.setdefault(ident, []).append((open_p, close_p))
                    else:
                        hdr_mut.add(ident)
        bpos = close_p + 1
        while bpos < n and skeleton[bpos].isspace():
            bpos += 1
        if bpos < n and skeleton[bpos] == "{":
            for_header_scopes[bpos] = (open_p, hdr_mut, hdr_const)

    # Reject object-literal braces from creating fake lexical scopes unless part of blocks;
    # in fact even if an object literal pushes an empty scope, it has no const/let declarations so lookup walks parent cleanly!
    for idx, ch in enumerate(skeleton):
        if ch == "{":
            parent = scope_stack[-1]
            start_pos = idx
            child = _JSScope(start=start_pos, end=n, parent=parent)
            if idx in pending_params:
                child.mutables.update(pending_params[idx])
            if idx in for_header_scopes:
                for_open, h_mut, h_const = for_header_scopes[idx]
                child.start = for_open
                child.mutables.update(h_mut)
                for k, spans in h_const.items():
                    child.consts.setdefault(k, []).extend(spans)
            parent.children.append(child)
            all_scopes.append(child)
            scope_stack.append(child)
        elif ch == "}" and len(scope_stack) > 1:
            closed = scope_stack.pop()
            closed.end = idx + 1

    def scope_at(offset: int) -> _JSScope:
        curr = root
        while True:
            advanced = False
            for ch_scope in curr.children:
                if ch_scope.start <= offset < ch_scope.end:
                    curr = ch_scope
                    advanced = True
                    break
            if not advanced:
                return curr

    # Record all `const`, `let`, `var`, `function`, and concise arrow params in their owning scope.
    concise_param_spans: list[tuple[int, int, set[str]]] = []
    for m in re.finditer(r"\(([^()]*)\)\s*=>\s*(?!\{)|(?<![.\w$])([A-Za-z_$][\w$]*)\s*=>\s*(?!\{)", skeleton):
        raw_p = m.group(1) if m.group(1) is not None else m.group(2)
        _, pnames = _format_js_params_and_names(raw_p)
        if pnames:
            info = _finish_js_arrow_body(skeleton, m.end(), "()", pnames)
            if info is not None:
                concise_param_spans.append((m.start(), info[1], set(pnames)))

    decl_lhs_eq_spans: list[tuple[int, int]] = []
    for m in re.finditer(r"\b(const|let|var)\s+", skeleton):
        # Skip if inside a `for (...)` header already recorded.
        sc = scope_at(m.start())
        kind = m.group(1)
        pos = m.end()
        # Scan declarator list until top-level `;` or newline/brace ending statement.
        depth_p = 0
        depth_b = 0
        depth_k = 0
        end = pos
        while end < n:
            c = skeleton[end]
            if c == "(":
                depth_p += 1
            elif c == ")":
                if depth_p == 0:
                    break
                depth_p -= 1
            elif c == "{":
                depth_b += 1
            elif c == "}":
                if depth_b == 0:
                    break
                depth_b -= 1
            elif c == "[":
                depth_k += 1
            elif c == "]":
                if depth_k == 0:
                    break
                depth_k -= 1
            elif c == ";" and depth_p == 0 and depth_b == 0 and depth_k == 0:
                break
            elif c in "\r\n" and depth_p == 0 and depth_b == 0 and depth_k == 0:
                # End declaration on newline unless continuing with `,` or `=`
                prev_non_ws = skeleton[pos:end].rstrip()
                next_non_ws = skeleton[end + 1 :].lstrip()
                if prev_non_ws and not prev_non_ws.endswith((",", "=")) and not next_non_ws.startswith(("=", ",")):
                    break
            end += 1

        decl_slice = skeleton[pos:end]
        cursor = pos
        for clause in _split_top_level(decl_slice, ","):
            eq_parts = _split_top_level(clause, "=")
            lhs = eq_parts[0]
            if len(eq_parts) > 1:
                # Covers the entire LHS pattern (including destructuring defaults) and the declarator `=`.
                decl_lhs_eq_spans.append((cursor, cursor + len(lhs) + 1))
            for ident in _extract_binding_idents(lhs):
                if kind == "const":
                    sc.consts.setdefault(ident, []).append((pos, end))
                else:
                    sc.mutables.add(ident)
            cursor += len(clause) + 1

    for m in re.finditer(r"\bfunction(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(", skeleton):
        sc = scope_at(m.start())
        sc.mutables.add(m.group(1))

    # Scan all variable reassignments (`x = ...`, `x += ...`, `++x`, `x++`).
    reassigned_consts: list[str] = []
    assign_pattern = re.compile(
        r"(?P<pre_inc>\+\+|--)\s*(?<![.\w$])(?P<inc_id>[A-Za-z_$][\w$]*)\b"
        r"|(?<![.\w$])(?P<id>[A-Za-z_$][\w$]*)\s*(?P<op>\+\+|--|\+=|-=|\*=|/=|%=|\*\*=|\?\?=|\|\|=|&&=|=(?!=|>))"
    )
    for m in assign_pattern.finditer(skeleton):
        ident = m.group("inc_id") or m.group("id")
        if ident is None:
            continue
        id_start = m.start("inc_id") if m.group("inc_id") else m.start("id")
        prefix = skeleton[:id_start].rstrip()
        if prefix.endswith("."):
            continue

        op = m.group("op")
        if op == "=":
            op_start = m.start("op")
            if any(s <= op_start <= e for s, e in decl_lhs_eq_spans):
                continue

        if any(s <= id_start < e and ident in pset for s, e, pset in concise_param_spans):
            continue
        if op == "=" and any(s <= id_start < e and ident in pset for s, e, pset in param_default_spans):
            continue

        curr_scope: _JSScope | None = scope_at(id_start)
        if (
            op == "="
            and curr_scope is not None
            and curr_scope.start > 0
            and _is_class_body_brace(skeleton, curr_scope.start)
            and _is_class_body_member_lhs(skeleton, curr_scope.start, id_start)
        ):
            continue
        while curr_scope is not None:
            if ident in curr_scope.mutables:
                break
            if ident in curr_scope.consts:
                reassigned_consts.append(ident)
                break
            curr_scope = curr_scope.parent

    return [
        f"Constant variable '{name}' is reassigned; declare mutable state with 'let'."
        for name in _dedupe(reassigned_consts)
    ]


def _resolve_js_require(norm_files: Mapping[str, bytes], target_norm: str, spec: str) -> str | None:
    if not spec.startswith("."):
        return None
    base_dir = PurePosixPath(target_norm).parent
    joined = (base_dir / spec).as_posix()
    # Normalize `..` and `.` segments manually for PurePosixPath.
    parts: list[str] = []
    for part in joined.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
        else:
            parts.append(part)
    clean_base = "/".join(parts)
    candidates = [
        clean_base,
        f"{clean_base}.js",
        f"{clean_base}.cjs",
        f"{clean_base}.mjs",
        f"{clean_base}/index.js",
    ]
    for cand in candidates:
        if cand in norm_files and cand != target_norm:
            return cand
    return None


def _is_standalone_js_statement_call(skeleton: str, call_start: int, close_paren: int) -> bool:
    """Return True if `Namespace.method(...)` at `[call_start, close_paren + 1)` discards its return value."""
    # Inspect token preceding `call_start`.
    i = call_start - 1
    saw_newline = False
    while i >= 0 and skeleton[i] in " \t\r\n":
        if skeleton[i] in "\r\n":
            saw_newline = True
        i -= 1

    if i >= 0:
        prev_ch = skeleton[i]
        # Preceded by `=>`?
        if prev_ch == ">" and i >= 1 and skeleton[i - 1] == "=":
            return False
        # Preceded by assignment, call/grouping/array open, comma, ternary, binary/unary op, member dot:
        if prev_ch in "=(,[?!&|+-*/%<>^~.":
            return False
        if prev_ch == ":":
            # Distinguish `case X:` / `default:` statement labels from object/ternary `key: expr`.
            line_start = skeleton.rfind("\n", 0, i) + 1
            label_prefix = skeleton[line_start:i].strip()
            if not (label_prefix.startswith("case ") or label_prefix == "default"):
                return False
        elif prev_ch == ")":
            if not saw_newline:
                open_p = _backward_matching_paren(skeleton, i)
                if open_p == -1:
                    return False
                kw_m = re.search(r"([A-Za-z_$][\w$]*)\s*$", skeleton[:open_p])
                if kw_m is None or kw_m.group(1) not in {"if", "for", "while", "with"}:
                    return False
        elif prev_ch.isalnum() or prev_ch in "_$":
            word_m = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[: i + 1])
            word = word_m.group(1) if word_m else ""
            if word in {"else", "do"}:
                pass
            elif not saw_newline and word in _JS_CONTINUATION_KEYWORDS:
                return False
            elif saw_newline and word in {"in", "of", "instanceof"}:
                return False
            elif not saw_newline:
                return False
        elif saw_newline and prev_ch in "]\"'`":
            pass
        elif prev_ch not in ";{}":
            return False

    # Inspect token following `close_paren`.
    j = close_paren + 1
    n = len(skeleton)
    while j < n and skeleton[j] in " \t":
        j += 1
    if j >= n:
        return True
    return skeleton[j] in ";}\r\n"


def _backward_matching_paren(skeleton: str, close_pos: int) -> int:
    depth = 0
    for idx in range(close_pos, -1, -1):
        ch = skeleton[idx]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _extract_js_dynamic_dom_ids(no_comments: str) -> set[str]:
    dynamic_ids: set[str] = set()
    for m in re.finditer(r"\.id\s*=\s*(['\"`])([\w-]+)\1", no_comments):
        dynamic_ids.add(m.group(2))
    for m in re.finditer(
        r"\.setAttribute\s*\(\s*(['\"`])id\1\s*,\s*(['\"`])([\w-]+)\2\s*\)",
        no_comments,
    ):
        dynamic_ids.add(m.group(3))
    for m in re.finditer(r"\bid\s*=\s*\\?(['\"])([\w-]+)\\?\1", no_comments):
        dynamic_ids.add(m.group(2))
    return dynamic_ids


def _is_valid_js_namespace_alias_rhs(rhs: str, ns: str) -> bool:
    esc = re.escape(ns)
    if not re.search(rf"\b(?:globalThis|window)\.{esc}\b", rhs):
        return False
    # Reject member property/method access or invocation (`globalThis.Ns.fn(...)` is a call, NOT a namespace alias!).
    if re.search(rf"\b(?:globalThis|window)\.{esc}\s*(?:\.|\[|\()", rhs):
        return False
    # Reject any embedded assignment/update operators inside the RHS expression.
    if re.search(r"(?<![=!<>])=(?![=>])|\+\+|--", rhs):
        return False
    # Reject construction of functions, classes, or new instances.
    if re.search(r"=>|\b(?:function|class|new)\b", rhs):
        return False
    # Allow at most an empty `{}` fallback (`globalThis.Ns || {}`), never `{ method() ... }`.
    rhs_without_empty_obj = re.sub(r"\{\s*\}", "", rhs)
    if "{" in rhs_without_empty_obj:
        return False
    return True


def _is_valid_js_namespace_declarator(lhs: str, rhs: str | None, ns: str) -> bool:
    if rhs is None:
        return False
    lhs_trimmed = lhs.strip()
    if lhs_trimmed == ns:
        return _is_valid_js_namespace_alias_rhs(rhs, ns)
    if lhs_trimmed.startswith("{") and lhs_trimmed.endswith("}"):
        if not re.fullmatch(
            r"[\s()]*?(?:globalThis|window)(?:\s*(?:\|\||\?\?)\s*(?:globalThis|window))*[\s()]*",
            rhs,
        ):
            return False
        for part in _split_top_level(lhs_trimmed[1:-1], ","):
            item = part.strip()
            if not item or item.startswith("..."):
                continue
            prop_part, default_rhs = _split_js_declarator_clause(item)
            if ns not in _extract_binding_idents(prop_part):
                continue
            if default_rhs is not None and re.sub(r"\{\s*\}", "", default_rhs).strip():
                return False
            colon_parts = [p.strip() for p in _split_top_level(prop_part, ":")]
            if len(colon_parts) == 1 and colon_parts[0] == ns:
                return True
            if len(colon_parts) == 2 and colon_parts[0] == ns and colon_parts[1] == ns:
                return True
            return False
    return False


_JS_EXPR_CONT_SUFFIXES = (
    ",",
    "=",
    "||",
    "&&",
    "??",
    "?",
    ":",
    ".",
    "+",
    "-",
    "*",
    "/",
    "%",
    "|",
    "&",
    "^",
    "=>",
)
_JS_EXPR_CONT_PREFIXES = ("=", ",", "||", "&&", "??", "?.", "?", ":", ".")


def _iter_js_declarators(
    skeleton: str,
) -> Iterator[tuple[str, int, int, str, str | None]]:
    """Yield `(kind, decl_start, eq_pos_or_neg1, lhs, rhs)` for every const/let/var declarator."""
    for m in re.finditer(r"\b(const|let|var)\s+", skeleton):
        kind = m.group(1)
        pos = m.end()
        end = _scan_js_expr_end(skeleton, pos, stop_at_comma=False)
        decl_slice = skeleton[pos:end]
        cursor = pos
        for clause in _split_top_level(decl_slice, ","):
            lhs, rhs = _split_js_declarator_clause(clause)
            eq_pos = (cursor + len(lhs)) if rhs is not None else -1
            yield kind, cursor, eq_pos, lhs, rhs
            cursor += len(clause) + 1


def _check_js_builtin_require_shadowing(skeleton: str) -> list[str]:
    issues: list[str] = []
    for _, _, _, lhs, rhs in _iter_js_declarators(skeleton):
        lhs_s = lhs.strip()
        rhs_s = rhs.strip() if rhs is not None else ""
        if lhs_s.startswith("{") and lhs_s.endswith("}") and re.match(r"^require\s*\(", rhs_s):
            for name in _extract_binding_idents(lhs_s):
                if name in _JS_REQUIRE_SHADOWED_GLOBALS:
                    issues.append(
                        f"Destructuring '{name}' from require(...) shadows standard JS global "
                        f"'{name}' with an incompatible/undefined binding; use global '{name}' directly."
                    )
    return list(_dedupe(issues))


def _split_js_for_in_of_lhs(lhs: str) -> str:
    depth_p = 0
    depth_b = 0
    depth_k = 0
    n = len(lhs)
    for idx, ch in enumerate(lhs):
        if ch == "(":
            depth_p += 1
        elif ch == ")":
            depth_p = max(0, depth_p - 1)
        elif ch == "{":
            depth_b += 1
        elif ch == "}":
            depth_b = max(0, depth_b - 1)
        elif ch == "[":
            depth_k += 1
        elif ch == "]":
            depth_k = max(0, depth_k - 1)
        elif depth_p == 0 and depth_b == 0 and depth_k == 0 and ch in "io":
            prev_ok = idx == 0 or not (lhs[idx - 1].isalnum() or lhs[idx - 1] in "_$")
            after_ok = idx + 2 >= n or not (lhs[idx + 2].isalnum() or lhs[idx + 2] in "_$")
            if prev_ok and after_ok and lhs[idx : idx + 2] in {"in", "of"}:
                return lhs[:idx]
    return lhs


def _collect_js_local_declarations(skeleton: str) -> set[str]:
    declared: set[str] = set()
    n = len(skeleton)

    # 1. Named functions & classes (`function foo`, `async function* foo`, `class Bar`).
    for m in re.finditer(r"\bfunction(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(", skeleton):
        declared.add(m.group(1))
    for m in re.finditer(r"\bclass\s+([A-Za-z_$][\w$]*)\b", skeleton):
        declared.add(m.group(1))

    # 2. Variable & destructuring bindings (`const`, `let`, `var`, including `for (const ... of ...)`).
    for _, _, _, lhs, rhs in _iter_js_declarators(skeleton):
        lhs_for_idents = _split_js_for_in_of_lhs(lhs) if rhs is None else lhs
        declared.update(_extract_binding_idents(lhs_for_idents))

    # 3. Parameter bindings from functions, methods, catch clauses, and parenthesized arrow functions.
    for open_p, ch in enumerate(skeleton):
        if ch != "(":
            continue
        k = open_p - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        prev_word = ""
        if k >= 0 and (skeleton[k].isalnum() or skeleton[k] in "_$"):
            wm = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[: k + 1])
            prev_word = wm.group(1) if wm else ""
        if prev_word in {"if", "for", "while", "switch", "with"}:
            continue

        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        after = close_p + 1
        while after < n and skeleton[after] in " \t\r\n":
            after += 1

        if skeleton.startswith("=>", after):
            declared.update(_extract_js_param_bindings(skeleton[open_p + 1 : close_p]))
        elif after < n and skeleton[after] == "{":
            if k >= 0 and (skeleton[k].isalnum() or skeleton[k] in "_$*]"):
                declared.update(_extract_js_param_bindings(skeleton[open_p + 1 : close_p]))

    # 4. Single-identifier arrow parameters (`x => ...` / `async x => ...`).
    for m in re.finditer(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*=>", skeleton):
        if m.group(1) != "async":
            declared.add(m.group(1))

    # 5. ES module `import` bindings (`import def, { a, b as c } from '...'`, `import * as ns from '...'`).
    for m in re.finditer(r"\bimport\s+([\w$*{},\s]+?)\s+from\s+['\"`]", skeleton):
        clause = m.group(1).strip()
        brace_open = clause.find("{")
        if brace_open != -1:
            brace_close = _find_matching_delim(clause, brace_open, "{", "}")
            if brace_close != -1:
                for spec in _split_top_level(clause[brace_open + 1 : brace_close], ","):
                    parts = [p.strip() for p in re.split(r"\bas\b", spec.strip()) if p.strip()]
                    if parts and _JS_IDENT_RE.fullmatch(parts[-1]):
                        declared.add(parts[-1])
                clause = (clause[:brace_open] + " " + clause[brace_close + 1 :]).strip().strip(",")
        ns_m = re.search(r"\*\s+as\s+([A-Za-z_$][\w$]*)", clause)
        if ns_m:
            declared.add(ns_m.group(1))
            clause = (clause[: ns_m.start()] + " " + clause[ns_m.end() :]).strip().strip(",")
        for tok in _split_top_level(clause, ","):
            t = tok.strip()
            if _JS_IDENT_RE.fullmatch(t):
                declared.add(t)

    return declared


def _collect_js_declared_identifiers(
    skeleton: str,
    norm_files: Mapping[str, bytes],
) -> set[str]:
    declared = _collect_js_local_declarations(skeleton)

    # 6. Attached/upstream `globalThis` / `window` namespaces across workspace JS modules.
    for path, raw in norm_files.items():
        if PurePosixPath(path).suffix.casefold() in _JS_SUFFIXES:
            cert = extract_artifact_certificate(path, raw)
            declared.update(cert.namespaces)

    return declared


def _mark_destructuring_pattern_braces(
    skeleton: str,
    start: int,
    end: int,
    out_braces: set[int],
) -> None:
    seg = skeleton[start:end]
    lpad = len(seg) - len(seg.lstrip())
    rtrim = len(seg.rstrip())
    if lpad >= rtrim:
        return
    s_idx = start + lpad
    e_idx = start + rtrim
    trimmed = skeleton[s_idx:e_idx]
    if trimmed.startswith("{") and trimmed.endswith("}"):
        out_braces.add(s_idx)
        inner = skeleton[s_idx + 1 : e_idx - 1]
        cursor = s_idx + 1
        for part in _split_top_level(inner, ","):
            p_lpad = len(part) - len(part.lstrip())
            item = part.strip()
            item_start = cursor + p_lpad
            if item.startswith("..."):
                _mark_destructuring_pattern_braces(
                    skeleton,
                    item_start + 3,
                    item_start + len(item),
                    out_braces,
                )
            elif item:
                eq_lhs, _ = _split_js_declarator_clause(item)
                colon_parts = _split_top_level(eq_lhs, ":")
                if len(colon_parts) == 1:
                    _mark_destructuring_pattern_braces(
                        skeleton,
                        item_start,
                        item_start + len(eq_lhs),
                        out_braces,
                    )
                else:
                    target_part = colon_parts[-1]
                    target_start = item_start + len(eq_lhs) - len(target_part)
                    _mark_destructuring_pattern_braces(
                        skeleton,
                        target_start,
                        item_start + len(eq_lhs),
                        out_braces,
                    )
            cursor += len(part) + 1
    elif trimmed.startswith("[") and trimmed.endswith("]"):
        inner = skeleton[s_idx + 1 : e_idx - 1]
        cursor = s_idx + 1
        for part in _split_top_level(inner, ","):
            p_lpad = len(part) - len(part.lstrip())
            item = part.strip()
            item_start = cursor + p_lpad
            if item.startswith("..."):
                _mark_destructuring_pattern_braces(
                    skeleton,
                    item_start + 3,
                    item_start + len(item),
                    out_braces,
                )
            elif item:
                eq_lhs, _ = _split_js_declarator_clause(item)
                _mark_destructuring_pattern_braces(
                    skeleton,
                    item_start,
                    item_start + len(eq_lhs),
                    out_braces,
                )
            cursor += len(part) + 1


def _is_ternary_else_colon(skeleton: str, colon_pos: int) -> bool:
    n = len(skeleton)
    depth_p = 0
    depth_b = 0
    depth_k = 0
    colon_balance = 0
    idx = colon_pos - 1
    while idx >= 0:
        ch = skeleton[idx]
        if ch == ")":
            depth_p += 1
        elif ch == "(":
            if depth_p == 0:
                break
            depth_p -= 1
        elif ch == "}":
            depth_b += 1
        elif ch == "{":
            if depth_b == 0:
                break
            depth_b -= 1
        elif ch == "]":
            depth_k += 1
        elif ch == "[":
            if depth_k == 0:
                break
            depth_k -= 1
        elif depth_p == 0 and depth_b == 0 and depth_k == 0:
            if ch in ";,":
                break
            if ch == ":":
                colon_balance += 1
            elif ch == "?":
                is_opt_chain = idx + 1 < n and skeleton[idx + 1] == "."
                is_nullish = (idx > 0 and skeleton[idx - 1] == "?") or (
                    idx + 1 < n and skeleton[idx + 1] == "?"
                )
                if not is_opt_chain and not is_nullish:
                    if colon_balance == 0:
                        return True
                    colon_balance -= 1
        idx -= 1
    return False


def _check_js_undeclared_identifiers(
    skeleton: str,
    target_file_display: str,
    norm_files: Mapping[str, bytes],
) -> list[str]:
    declared = _collect_js_declared_identifiers(skeleton, norm_files)
    typeof_guarded = set(re.findall(r"\btypeof\s+([A-Za-z_$][\w$]*)\b", skeleton))
    allowed = declared | _JS_AMBIENT_GLOBALS | typeof_guarded
    n = len(skeleton)
    issues: list[str] = []

    non_expr_spans: list[tuple[int, int]] = []
    for im in re.finditer(r"\bimport\s+[\w$*{},\s]+?\s+from\s+['\"`]", skeleton):
        non_expr_spans.append((im.start(), im.end()))
    for em in re.finditer(r"\bexport\s*\{[^}]*\}(?:\s+from\s+['\"`])?", skeleton):
        non_expr_spans.append((em.start(), em.end()))

    destructuring_braces: set[int] = set()
    for _, decl_start, _, lhs, rhs in _iter_js_declarators(skeleton):
        lhs_len = len(_split_js_for_in_of_lhs(lhs)) if rhs is None else len(lhs)
        _mark_destructuring_pattern_braces(
            skeleton,
            decl_start,
            decl_start + lhs_len,
            destructuring_braces,
        )

    for open_p, ch in enumerate(skeleton):
        if ch != "(":
            continue
        k = open_p - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        prev_word = ""
        if k >= 0 and (skeleton[k].isalnum() or skeleton[k] in "_$"):
            wm = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[: k + 1])
            prev_word = wm.group(1) if wm else ""
        if prev_word in {"if", "for", "while", "switch", "with"}:
            continue
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        after = close_p + 1
        while after < n and skeleton[after] in " \t\r\n":
            after += 1
        is_param_list = skeleton.startswith("=>", after) or (
            after < n
            and skeleton[after] == "{"
            and k >= 0
            and (skeleton[k].isalnum() or skeleton[k] in "_$*]")
        )
        if is_param_list:
            param_slice = skeleton[open_p + 1 : close_p]
            p_cursor = open_p + 1
            for raw_param in _split_top_level(param_slice, ","):
                p_lpad = len(raw_param) - len(raw_param.lstrip())
                p_trim = raw_param.strip()
                p_start = p_cursor + p_lpad
                if p_trim.startswith("..."):
                    _mark_destructuring_pattern_braces(
                        skeleton,
                        p_start + 3,
                        p_start + len(p_trim),
                        destructuring_braces,
                    )
                elif p_trim:
                    eq_lhs, _ = _split_js_declarator_clause(p_trim)
                    _mark_destructuring_pattern_braces(
                        skeleton,
                        p_start,
                        p_start + len(eq_lhs),
                        destructuring_braces,
                    )
                p_cursor += len(raw_param) + 1

    for idx_ch, ch in enumerate(skeleton):
        if ch not in "{[":
            continue
        close_ch = "}" if ch == "{" else "]"
        close_pos = _find_matching_delim(skeleton, idx_ch, ch, close_ch)
        if close_pos == -1:
            continue
        after_pos = close_pos + 1
        while after_pos < n and skeleton[after_pos] in " \t\r\n":
            after_pos += 1
        if after_pos < n and skeleton[after_pos] == "=" and not skeleton.startswith(
            ("==", "=>"),
            after_pos,
        ):
            _mark_destructuring_pattern_braces(
                skeleton,
                idx_ch,
                close_pos + 1,
                destructuring_braces,
            )

    def _in_non_expr_span(pos: int) -> bool:
        return any(s <= pos < e for s, e in non_expr_spans)

    # 1. Undeclared receiver `ident.prop` in expression position.
    for m in re.finditer(
        r"(?<![.\w$#])([A-Za-z_$][\w$]*)\s*(?:\?\.|\.)\s*([A-Za-z_$][\w$]*)",
        skeleton,
    ):
        if _in_non_expr_span(m.start()):
            continue
        ident = m.group(1)
        prop = m.group(2)
        if ident in allowed:
            continue

        id_start = m.start(1)
        k = id_start - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and skeleton[k] == "#":
            continue
        if k >= 0 and skeleton[k] == "." and not (
            k >= 2 and skeleton[k - 2 : k + 1] == "..."
        ):
            continue
        if k >= 0 and (skeleton[k].isalnum() or skeleton[k] in "_$*"):
            prefix = skeleton[: k + 1]
            if re.search(r"\b(?:function(?:\s*\*)?|class|import|export)$", prefix):
                continue

        issues.append(
            f"Undeclared identifier '{ident}' in '{ident}.{prop}' in '{target_file_display}' "
            f"(import/declare '{ident}' before use)."
        )

    # 2. Undeclared object literal shorthand `{ ident }` following `(`, `=`, `return`, `:`, `,`, `[`, or `=> (`.
    confirmed_obj_value_braces: set[int] = set()
    for open_b, ch in enumerate(skeleton):
        if ch != "{":
            continue
        if open_b in destructuring_braces or _in_non_expr_span(open_b):
            continue
        close_b = _find_matching_delim(skeleton, open_b, "{", "}")
        if close_b == -1:
            continue

        after_b = close_b + 1
        while after_b < n and skeleton[after_b] in " \t\r\n":
            after_b += 1
        if after_b < n and skeleton[after_b] == "=" and not skeleton.startswith(
            ("==", "=>"),
            after_b,
        ):
            continue
        if re.match(r"from\b", skeleton[after_b:]):
            continue

        is_obj_lit = False
        if open_b in confirmed_obj_value_braces:
            is_obj_lit = True
        else:
            k = open_b - 1
            while k >= 0 and skeleton[k] in " \t\r\n":
                k -= 1
            if k >= 0:
                ch_k = skeleton[k]
                if ch_k == "(":
                    pk = k - 1
                    while pk >= 0 and skeleton[pk] in " \t\r\n":
                        pk -= 1
                    p_word = ""
                    if pk >= 0 and (skeleton[pk].isalnum() or skeleton[pk] in "_$"):
                        wm = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[: pk + 1])
                        p_word = wm.group(1) if wm else ""
                    if p_word not in {"for", "catch", "switch", "while", "if", "with"}:
                        is_obj_lit = True
                elif ch_k == "=":
                    if k == 0 or skeleton[k - 1] not in "<>":
                        is_obj_lit = True
                elif ch_k in "[,":
                    is_obj_lit = True
                elif ch_k == ":":
                    if _is_ternary_else_colon(skeleton, k):
                        is_obj_lit = True
                elif (
                    re.search(r"(?<![.\w$])return$", skeleton[: k + 1])
                    and "\n" not in skeleton[k + 1 : open_b]
                    and "\r" not in skeleton[k + 1 : open_b]
                ):
                    is_obj_lit = True

        if not is_obj_lit:
            continue

        inner = skeleton[open_b + 1 : close_b]
        cursor = open_b + 1
        for clause_str in _split_top_level(inner, ","):
            entry = clause_str.strip()
            if _JS_IDENT_RE.fullmatch(entry):
                if entry not in allowed:
                    issues.append(
                        f"Undeclared identifier '{entry}' in object literal shorthand "
                        f"'{{ {entry} }}' in '{target_file_display}'."
                    )
            else:
                colon_parts = _split_top_level(clause_str, ":")
                if len(colon_parts) >= 2:
                    val_offset = cursor + len(colon_parts[0]) + 1
                    val_str = clause_str[len(colon_parts[0]) + 1 :]
                    val_lpad = len(val_str) - len(val_str.lstrip())
                    if val_lpad < len(val_str) and val_str[val_lpad] == "{":
                        confirmed_obj_value_braces.add(val_offset + val_lpad)
            cursor += len(clause_str) + 1

    return list(_dedupe(issues))


def _check_js_undeclared_bare_calls(
    skeleton: str,
    target_file_display: str,
    norm_files: Mapping[str, bytes],
) -> list[str]:
    declared = _collect_js_declared_identifiers(skeleton, norm_files)
    n = len(skeleton)
    issues: list[str] = []

    for m in re.finditer(r"(?<![.\w$#])([A-Za-z_$][\w$]*)\s*\(", skeleton):
        ident = m.group(1)
        if ident in _JS_NON_CALL_KEYWORDS:
            continue

        id_start = m.start(1)
        k = id_start - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and skeleton[k] == ".":
            continue
        if k >= 0:
            prefix = skeleton[: k + 1]
            if re.search(r"\bfunction(?:\s*\*)?$", prefix) or re.search(r"\bclass$", prefix):
                continue

        open_p = m.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p != -1:
            after = close_p + 1
            while after < n and skeleton[after] in " \t\r\n":
                after += 1
            if after < n and skeleton[after] == "{":
                continue

        if ident in _JS_STANDARD_GLOBALS or ident in declared:
            continue

        issues.append(
            f"Undeclared function call '{ident}(...)' in '{target_file_display}': "
            f"'{ident}' is never defined or imported in this module."
        )

    return list(_dedupe(issues))


_JS_ARROW_CONT_SUFFIXES = (
    ",",
    "=",
    "||",
    "&&",
    "??",
    "?",
    ":",
    ".",
    "?.",
    "+",
    "-",
    "*",
    "/",
    "%",
    "**",
    "|",
    "&",
    "^",
    "=>",
    "!",
    "~",
    "===",
    "!==",
    "==",
    "!=",
    "<=",
    ">=",
    "<<",
    ">>",
    "<",
    ">",
)
_JS_ARROW_CONT_WORD_SUFFIXES = frozenset({
    "typeof",
    "void",
    "delete",
    "new",
    "await",
    "yield",
    "in",
    "instanceof",
})
_JS_ARROW_CONT_PREFIXES = (
    "||",
    "&&",
    "??",
    "?.",
    "?",
    ":",
    ".",
    "+",
    "-",
    "*",
    "/",
    "%",
    "**",
    "|",
    "&",
    "^",
    "===",
    "!==",
    "==",
    "!=",
    "<=",
    ">=",
    "<<",
    ">>",
    "<",
    ">",
)


def _scan_concise_arrow_end(skeleton: str, start: int) -> int:
    """Return end index in `skeleton` for a braceless concise arrow body starting at `start`."""
    n = len(skeleton)
    depth_p = 0
    depth_b = 0
    depth_k = 0
    ternary_depth = 0
    quote: str | None = None
    tpl_stack: list[int | None] = []
    idx = start

    while idx < n:
        ch = skeleton[idx]
        if quote is not None:
            if ch == quote or ch in "\r\n":
                quote = None
            idx += 1
            continue

        if tpl_stack and tpl_stack[-1] is None:
            if ch == "`":
                tpl_stack.pop()
                idx += 1
                continue
            if ch == "$" and idx + 1 < n and skeleton[idx + 1] == "{":
                depth_b += 1
                tpl_stack[-1] = depth_b
                idx += 2
                continue
            idx += 1
            continue

        if ch in ("'", '"'):
            quote = ch
        elif ch == "`":
            tpl_stack.append(None)
        elif ch == "(":
            depth_p += 1
        elif ch == ")":
            if depth_p == 0:
                break
            depth_p -= 1
        elif ch == "{":
            depth_b += 1
        elif ch == "}":
            if tpl_stack and tpl_stack[-1] is not None and depth_b == tpl_stack[-1]:
                depth_b -= 1
                tpl_stack[-1] = None
            elif depth_b == 0:
                break
            else:
                depth_b -= 1
        elif ch == "[":
            depth_k += 1
        elif ch == "]":
            if depth_k == 0:
                break
            depth_k -= 1
        elif depth_p == 0 and depth_b == 0 and depth_k == 0 and not tpl_stack:
            if ch in ",;":
                break
            if ch == "?":
                is_opt_chain = idx + 1 < n and skeleton[idx + 1] == "."
                is_nullish = (idx > 0 and skeleton[idx - 1] == "?") or (
                    idx + 1 < n and skeleton[idx + 1] == "?"
                )
                if not is_opt_chain and not is_nullish:
                    ternary_depth += 1
            elif ch == ":":
                if ternary_depth > 0:
                    ternary_depth -= 1
                else:
                    break
            elif ch in "\r\n":
                prev_non_ws = skeleton[start:idx].rstrip()
                if prev_non_ws:
                    next_non_ws = skeleton[idx + 1 :].lstrip()
                    prev_continues = (
                        prev_non_ws.endswith(_JS_ARROW_CONT_SUFFIXES)
                        and not prev_non_ws.endswith(("++", "--"))
                    )
                    if not prev_continues:
                        wm = re.search(r"([A-Za-z_$][\w$]*)$", prev_non_ws)
                        if wm and wm.group(1) in _JS_ARROW_CONT_WORD_SUFFIXES:
                            prev_continues = True
                    next_continues = (
                        next_non_ws.startswith(_JS_ARROW_CONT_PREFIXES)
                        and not next_non_ws.startswith(("++", "--"))
                    ) or bool(re.match(r"^(?:in|instanceof)\b", next_non_ws))
                    if not prev_continues and not next_continues:
                        break
        idx += 1

    return idx


def _collect_js_deferred_expr_spans(expr: str) -> list[tuple[int, int]]:
    """Return deferred execution spans (nested functions, methods, and arrows) inside `expr`."""
    m = len(expr)
    spans: list[tuple[int, int]] = []

    for fm in re.finditer(
        r"(?<![.\w$#])(?:async\s+)?function(?:\s*\*)?(?:\s+[A-Za-z_$][\w$]*)?\s*\(",
        expr,
    ):
        open_p = fm.end() - 1
        close_p = _find_matching_delim(expr, open_p, "(", ")")
        if close_p == -1:
            continue
        bpos = close_p + 1
        while bpos < m and expr[bpos] in " \t\r\n":
            bpos += 1
        if bpos < m and expr[bpos] == "{":
            close_b = _find_matching_delim(expr, bpos, "{", "}")
            spans.append((fm.start(), close_b + 1 if close_b != -1 else m))

    for open_p, ch in enumerate(expr):
        if ch != "(":
            continue
        k = open_p - 1
        while k >= 0 and expr[k] in " \t\r\n":
            k -= 1
        prev_word = ""
        if k >= 0 and (expr[k].isalnum() or expr[k] in "_$"):
            wm = re.search(r"([A-Za-z_$][\w$]*)$", expr[: k + 1])
            prev_word = wm.group(1) if wm else ""
        if prev_word in {"if", "for", "while", "switch", "with", "catch"}:
            continue

        close_p = _find_matching_delim(expr, open_p, "(", ")")
        if close_p == -1:
            continue
        after = close_p + 1
        while after < m and expr[after] in " \t\r\n":
            after += 1

        if expr.startswith("=>", after):
            body_pos = after + 2
            while body_pos < m and expr[body_pos] in " \t\r\n":
                body_pos += 1
            if body_pos < m and expr[body_pos] == "{":
                close_b = _find_matching_delim(expr, body_pos, "{", "}")
                spans.append((open_p, close_b + 1 if close_b != -1 else m))
            else:
                spans.append((open_p, _scan_concise_arrow_end(expr, body_pos)))
        elif (
            after < m
            and expr[after] == "{"
            and k >= 0
            and (expr[k].isalnum() or expr[k] in "_$*]")
        ):
            close_b = _find_matching_delim(expr, after, "{", "}")
            spans.append((open_p, close_b + 1 if close_b != -1 else m))

    for am in re.finditer(r"(?<![.\w$#])([A-Za-z_$][\w$]*)\s*=>", expr):
        ident = am.group(1)
        if ident == "async":
            continue
        body_pos = am.end()
        while body_pos < m and expr[body_pos] in " \t\r\n":
            body_pos += 1
        if body_pos < m and expr[body_pos] == "{":
            close_b = _find_matching_delim(expr, body_pos, "{", "}")
            spans.append((am.start(1), close_b + 1 if close_b != -1 else m))
        else:
            spans.append((am.start(1), _scan_concise_arrow_end(expr, body_pos)))

    return spans


def _check_js_tdz_self_references(
    skeleton: str,
    target_file_display: str,
) -> list[str]:
    """Detect synchronous self-references inside `const` / `let` initializers (TDZ ReferenceError)."""
    issues: list[str] = []

    for kind, _, _, lhs, rhs in _iter_js_declarators(skeleton):
        if kind not in {"const", "let"}:
            continue

        check_lhs = lhs
        check_rhs = rhs
        if check_rhs is None:
            for_lhs = _split_js_for_in_of_lhs(lhs)
            if for_lhs != lhs:
                tail = lhs[len(for_lhs) :].lstrip()
                kw_m = re.match(r"^(?:in|of)\b", tail)
                if kw_m is not None:
                    check_lhs = for_lhs
                    check_rhs = tail[kw_m.end() :]
        else:
            for_lhs = _split_js_for_in_of_lhs(lhs)
            if for_lhs != lhs:
                tail = (lhs[len(for_lhs) :] + "=" + check_rhs).lstrip()
                kw_m = re.match(r"^(?:in|of)\b", tail)
                if kw_m is not None:
                    check_lhs = for_lhs
                    check_rhs = tail[kw_m.end() :]

        if check_rhs is None or not check_rhs.strip():
            continue

        lhs_names = _dedupe(_extract_binding_idents(check_lhs))
        if not lhs_names:
            continue
        lhs_name_set = set(lhs_names)

        deferred_spans = _collect_js_deferred_expr_spans(check_rhs)
        rhs_len = len(check_rhs)
        seen_in_decl: set[str] = set()

        for id_m in re.finditer(r"(?<![\w$#])([A-Za-z_$][\w$]*)", check_rhs):
            name = id_m.group(1)
            if name not in lhs_name_set or name in seen_in_decl or name in _JS_KEYWORDS_AND_LITERALS:
                continue

            id_start = id_m.start(1)
            id_end = id_m.end(1)
            if any(d_s <= id_start < d_e for d_s, d_e in deferred_spans):
                continue

            k = id_start - 1
            while k >= 0 and check_rhs[k] in " \t\r\n":
                k -= 1
            if k >= 0 and check_rhs[k] == "#":
                continue
            if k >= 0 and check_rhs[k] == "." and not (
                k >= 2 and check_rhs[k - 2 : k + 1] == "..."
            ):
                continue
            if k >= 0 and (check_rhs[k].isalnum() or check_rhs[k] in "_$*"):
                if re.search(r"\b(?:function(?:\s*\*)?|class)$", check_rhs[: k + 1]):
                    continue

            j = id_end
            while j < rhs_len and check_rhs[j] in " \t\r\n":
                j += 1
            if j < rhs_len and check_rhs[j] == ":":
                if not _is_ternary_else_colon(check_rhs, j):
                    continue
            if j < rhs_len and check_rhs[j] == "(":
                close_p = _find_matching_delim(check_rhs, j, "(", ")")
                if close_p != -1:
                    after_p = close_p + 1
                    while after_p < rhs_len and check_rhs[after_p] in " \t\r\n":
                        after_p += 1
                    if after_p < rhs_len and check_rhs[after_p] == "{":
                        continue

            seen_in_decl.add(name)
            issues.append(
                f"Temporal Dead Zone ReferenceError in '{target_file_display}': "
                f"'{kind}' declaration of '{name}' references '{name}' in its own initializer "
                "before initialization (use a distinct variable name such as 'result' or "
                f"'next{name.capitalize()}')."
            )

    return list(_dedupe(issues))


def _find_enclosing_js_brace_span(skeleton: str, pos: int) -> tuple[int, int]:
    stack: list[int] = []
    for idx, ch in enumerate(skeleton[:pos]):
        if ch == "{":
            stack.append(idx)
        elif ch == "}" and stack:
            stack.pop()
    if not stack:
        return 0, len(skeleton)
    open_b = stack[-1]
    close_b = _find_matching_delim(skeleton, open_b, "{", "}")
    return open_b + 1, (close_b if close_b != -1 else len(skeleton))


def _is_in_same_js_rhs_statement(seg: str) -> bool:
    depth = 0
    for ch in seg:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                return False
        elif ch == ";" and depth == 0:
            return False
    return True


def _check_js_uninitialized_let_deref(
    skeleton: str,
    target_file_display: str,
) -> list[str]:
    """Detect uninitialized `let x;` / `var x;` dereferenced as `x.prop` / `x(...)` while undefined (especially when shadowing outer imports)."""
    issues: list[str] = []

    top_bindings: set[str] = set()
    depth = 0
    top_brace_depths: list[int] = []
    for ch in skeleton:
        top_brace_depths.append(depth)
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)

    for fm in re.finditer(r"\b(?:async\s+)?function(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(", skeleton):
        if fm.start() < len(top_brace_depths) and top_brace_depths[fm.start()] == 0:
            top_bindings.add(fm.group(1))
    for _, decl_pos, _, t_lhs, _ in _iter_js_declarators(skeleton):
        if decl_pos < len(top_brace_depths) and top_brace_depths[decl_pos] == 0:
            for bname in _extract_binding_idents(t_lhs):
                top_bindings.add(bname)

    for kind, decl_pos, _, lhs, rhs in _iter_js_declarators(skeleton):
        if kind not in {"let", "var"} or rhs is not None:
            continue
        if _split_js_for_in_of_lhs(lhs) != lhs:
            continue
        ident = lhs.strip()
        if not _JS_IDENT_RE.fullmatch(ident) or ident in _JS_KEYWORDS_AND_LITERALS:
            continue
        before_decl = skeleton[max(0, decl_pos - 48) : decl_pos]
        if re.search(r"\bfor\s*(?:await\s*)?\(\s*$", before_decl):
            continue

        stmt_end = decl_pos + len(lhs)
        scope_start, scope_end = _find_enclosing_js_brace_span(skeleton, decl_pos)
        if stmt_end >= scope_end:
            continue
        raw_region = skeleton[stmt_end:scope_end]
        deferred_spans = _collect_js_deferred_expr_spans(raw_region)
        if deferred_spans:
            chars = list(raw_region)
            for d_s, d_e in deferred_spans:
                for k in range(max(0, d_s), min(len(chars), d_e)):
                    if chars[k] != "\n":
                        chars[k] = " "
            sync_region = "".join(chars)
        else:
            sync_region = raw_region

        esc = re.escape(ident)
        deref_m = re.search(
            rf"(?<![.\w$]){esc}\s*(?:\.(?!\.)\s*[A-Za-z_$][\w$]*|\[|\()",
            sync_region,
        )
        if deref_m is None:
            continue

        prefix = sync_region[: deref_m.start()]
        if re.search(rf"(?:\btypeof\s+$|\b{esc}\s*(?:&&|\?)\s*$)", prefix):
            continue
        if re.search(rf"\bif\s*\([^)]*\b{esc}\b", prefix):
            continue
        if re.search(rf"(?:\+\+|--)\s*{esc}\b|\b{esc}\s*(?:\+\+|--)", prefix):
            continue
        if re.search(rf"[\[{{\s,]{esc}\s*[,}}\]]\s*=(?!=)", prefix):
            continue

        assign_m = re.search(rf"(?<![.\w$]){esc}\s*=(?!=|>)", sync_region)
        is_undef_deref = False
        if assign_m is None:
            is_undef_deref = True
        elif deref_m.start() < assign_m.start():
            if not re.search(r"\b(?:while|for|do)\b", prefix):
                is_undef_deref = True
        elif _is_in_same_js_rhs_statement(sync_region[assign_m.end() : deref_m.start()]):
            between_rhs = sync_region[assign_m.end() : deref_m.start()]
            if not re.search(rf"\b{esc}\s*(?:&&|\?)", between_rhs):
                is_undef_deref = True

        if is_undef_deref:
            line_no = skeleton[:decl_pos].count("\n") + 1
            shadow_hint = (
                f" (which shadows outer module binding '{ident}'!)"
                if (scope_start > 0 and ident in top_bindings)
                else ""
            )
            issues.append(
                f"TypeError bug at line {line_no} in '{target_file_display}': '{kind} {ident};' "
                f"initializes '{ident}' to undefined{shadow_hint} and dereferences '{ident}' before "
                f"any value is assigned; rename the local variable (e.g. 'built{ident.capitalize()}') "
                f"so '{ident}' is not shadowed or uninitialized."
            )

    return list(_dedupe(issues))


def _check_js_dead_empty_sets(skeleton: str, target_file_display: str) -> list[str]:
    """Detect `const seen = new Set()` queried via `seen.has(...)` when `seen.add(...)` is never called."""
    issues: list[str] = []
    for _, decl_pos, _, lhs, rhs in _iter_js_declarators(skeleton):
        ident = lhs.strip()
        if rhs is None or not _JS_IDENT_RE.fullmatch(ident):
            continue
        if not re.fullmatch(r"\s*new\s+Set\s*\(\s*\)\s*", rhs):
            continue
        esc = re.escape(ident)
        if re.search(rf"(?<![.\w$]){esc}\s*\.\s*has\s*\(", skeleton) and not re.search(
            rf"(?<![.\w$]){esc}\s*\.\s*add\s*\(", skeleton
        ):
            line_no = skeleton[:decl_pos].count("\n") + 1
            issues.append(
                f"Logic bug at line {line_no} in '{target_file_display}': Set '{ident}' is initialized "
                f"empty ('new Set()') and checked with '{ident}.has(...)', but '{ident}.add(...)' is "
                f"NEVER called so duplicate detection is dead code!"
            )
    return list(_dedupe(issues))


def _check_js_process_argv_bounds(skeleton: str, target_file_display: str) -> list[str]:
    """Detect Node CLI off-by-one `process.argv.length !== N` checks when `process.argv[k]` is read with `k >= N`."""
    if "process.argv" not in skeleton:
        return []
    if re.search(r"\bprocess\s*\.\s*argv\s*\.\s*slice\s*\(", skeleton):
        return []
    # Skip if `process.argv` is assigned as a whole array or destructured.
    for m_use in re.finditer(r"\bprocess\s*\.\s*argv\b", skeleton):
        tail = skeleton[m_use.end() : m_use.end() + 24]
        if not re.match(r"^\s*(?:\[\s*\d+\s*\]|\.\s*length\b)", tail):
            return []

    indices = [
        int(im.group(1))
        for im in re.finditer(r"\bprocess\s*\.\s*argv\s*\[\s*(\d+)\s*\]", skeleton)
    ]
    if not indices:
        return []
    max_idx = max(indices)
    if max_idx < 2:
        return []
    expected_len = max_idx + 1
    issues: list[str] = []
    for lm in re.finditer(
        r"\bprocess\s*\.\s*argv\s*\.\s*length\s*(!==|!=|<)\s*(\d+)\b",
        skeleton,
    ):
        op = lm.group(1)
        checked_n = int(lm.group(2))
        bad = (checked_n != expected_len) if op in {"!==", "!="} else (checked_n > expected_len)
        if bad:
            line_no = skeleton[: lm.start()].count("\n") + 1
            issues.append(
                f"CLI process.argv off-by-one bug at line {line_no} in '{target_file_display}': "
                f"'process.argv.length {op} {checked_n}' conflicts with reading 'process.argv[{max_idx}]' "
                f"(process.argv[0] is node and process.argv[1] is the script path, so reading up to "
                f"process.argv[{max_idx}] requires process.argv.length === {expected_len}, NOT {checked_n}!)."
            )
    return list(_dedupe(issues))


@dataclass
class _JSLexicalScope:
    start: int
    end: int
    parent: _JSLexicalScope | None = None
    is_var_host: bool = False
    is_class_body: bool = False
    bindings: set[str] = field(default_factory=set)
    children: list[_JSLexicalScope] = field(default_factory=list)


def _collect_pattern_ident_roles(
    skeleton: str,
    start: int,
    end: int,
    *,
    is_declaration: bool,
    out_bindings: list[str],
    non_var_positions: set[int],
    excluded_braces: set[int],
) -> None:
    """Classify binding targets vs property keys vs default-value expressions in a JS pattern."""
    seg = skeleton[start:end]
    lpad = len(seg) - len(seg.lstrip())
    rtrim = len(seg.rstrip())
    if lpad >= rtrim:
        return
    s_idx = start + lpad
    e_idx = start + rtrim
    trimmed = skeleton[s_idx:e_idx]

    if _JS_IDENT_RE.fullmatch(trimmed):
        if is_declaration:
            out_bindings.append(trimmed)
            non_var_positions.add(s_idx)
        return

    lhs_part, rhs_part = _split_js_declarator_clause(trimmed)
    if rhs_part is not None:
        _collect_pattern_ident_roles(
            skeleton,
            s_idx,
            s_idx + len(lhs_part),
            is_declaration=is_declaration,
            out_bindings=out_bindings,
            non_var_positions=non_var_positions,
            excluded_braces=excluded_braces,
        )
        return

    if trimmed.startswith("..."):
        _collect_pattern_ident_roles(
            skeleton,
            s_idx + 3,
            e_idx,
            is_declaration=is_declaration,
            out_bindings=out_bindings,
            non_var_positions=non_var_positions,
            excluded_braces=excluded_braces,
        )
        return

    if trimmed.startswith("{") and trimmed.endswith("}"):
        excluded_braces.add(s_idx)
        inner = skeleton[s_idx + 1 : e_idx - 1]
        cursor = s_idx + 1
        for part in _split_top_level(inner, ","):
            p_lpad = len(part) - len(part.lstrip())
            p_rtrim = len(part.rstrip())
            if p_lpad < p_rtrim:
                item_s = cursor + p_lpad
                item_e = cursor + p_rtrim
                item_str = skeleton[item_s:item_e]
                if item_str.startswith("..."):
                    _collect_pattern_ident_roles(
                        skeleton,
                        item_s + 3,
                        item_e,
                        is_declaration=is_declaration,
                        out_bindings=out_bindings,
                        non_var_positions=non_var_positions,
                        excluded_braces=excluded_braces,
                    )
                else:
                    eq_lhs, _ = _split_js_declarator_clause(item_str)
                    colon_parts = _split_top_level(eq_lhs, ":")
                    if len(colon_parts) == 1:
                        _collect_pattern_ident_roles(
                            skeleton,
                            item_s,
                            item_s + len(eq_lhs),
                            is_declaration=is_declaration,
                            out_bindings=out_bindings,
                            non_var_positions=non_var_positions,
                            excluded_braces=excluded_braces,
                        )
                    else:
                        key_raw = colon_parts[0]
                        key_lpad = len(key_raw) - len(key_raw.lstrip())
                        key_rtrim = len(key_raw.rstrip())
                        if key_lpad < key_rtrim:
                            key_s = item_s + key_lpad
                            key_str = skeleton[key_s : item_s + key_rtrim]
                            if _JS_IDENT_RE.fullmatch(key_str):
                                non_var_positions.add(key_s)
                        target_part = colon_parts[-1]
                        target_s = item_s + len(eq_lhs) - len(target_part)
                        _collect_pattern_ident_roles(
                            skeleton,
                            target_s,
                            item_s + len(eq_lhs),
                            is_declaration=is_declaration,
                            out_bindings=out_bindings,
                            non_var_positions=non_var_positions,
                            excluded_braces=excluded_braces,
                        )
            cursor += len(part) + 1
    elif trimmed.startswith("[") and trimmed.endswith("]"):
        inner = skeleton[s_idx + 1 : e_idx - 1]
        cursor = s_idx + 1
        for part in _split_top_level(inner, ","):
            _collect_pattern_ident_roles(
                skeleton,
                cursor,
                cursor + len(part),
                is_declaration=is_declaration,
                out_bindings=out_bindings,
                non_var_positions=non_var_positions,
                excluded_braces=excluded_braces,
            )
            cursor += len(part) + 1


def _collect_param_list_ident_roles(
    skeleton: str,
    inner_start: int,
    inner_end: int,
    *,
    out_bindings: list[str],
    non_var_positions: set[int],
    excluded_braces: set[int],
) -> None:
    param_slice = skeleton[inner_start:inner_end]
    cursor = inner_start
    for raw_param in _split_top_level(param_slice, ","):
        _collect_pattern_ident_roles(
            skeleton,
            cursor,
            cursor + len(raw_param),
            is_declaration=True,
            out_bindings=out_bindings,
            non_var_positions=non_var_positions,
            excluded_braces=excluded_braces,
        )
        cursor += len(raw_param) + 1


def _scan_js_single_stmt_end(skeleton: str, start: int) -> int:
    """Return end index in `skeleton` for a single statement starting at `start`."""
    n = len(skeleton)
    pos = start
    while pos < n and skeleton[pos] in " \t\r\n":
        pos += 1
    if pos >= n:
        return n
    if skeleton[pos] == ";":
        return pos + 1
    if skeleton[pos] == "{":
        close_b = _find_matching_delim(skeleton, pos, "{", "}")
        return close_b + 1 if close_b != -1 else n

    kw_m = re.match(r"(?:if|while|with)\s*\(|for\s*(?:await\s*)?\(", skeleton[pos:])
    if kw_m:
        is_if = skeleton[pos:].startswith("if")
        open_p = pos + kw_m.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            return n
        end = _scan_js_single_stmt_end(skeleton, close_p + 1)
        if is_if:
            after_then = end
            while after_then < n and skeleton[after_then] in " \t\r\n":
                after_then += 1
            else_m = re.match(r"else\b", skeleton[after_then:])
            if else_m:
                end = _scan_js_single_stmt_end(skeleton, after_then + else_m.end())
        return end

    end = _scan_js_expr_end(skeleton, pos, stop_at_comma=False)
    if end < n and skeleton[end] == ";":
        end += 1
    return end


def _is_js_decl_keyword_context(skeleton: str, kw_pos: int) -> bool:
    """Return True if `function`/`class` at `kw_pos` is a statement declaration rather than an expression."""
    k = kw_pos - 1
    saw_newline = False
    while k >= 0 and skeleton[k] in " \t\r\n":
        if skeleton[k] in "\r\n":
            saw_newline = True
        k -= 1
    if k < 0:
        return True

    ch_k = skeleton[k]
    if ch_k == "{":
        return not (k > 0 and skeleton[k - 1] == "$")
    if ch_k in ";}":
        return True
    if ch_k == ")":
        open_p = _backward_matching_paren(skeleton, k)
        if open_p != -1:
            wm = re.search(r"([A-Za-z_$][\w$]*)\s*$", skeleton[:open_p])
            if wm and wm.group(1) in {"if", "for", "while", "with"}:
                return True
        return saw_newline
    if ch_k == ":":
        if _is_ternary_else_colon(skeleton, k):
            return False
        line_start = skeleton.rfind("\n", 0, k) + 1
        label_prefix = skeleton[line_start:k].strip()
        return label_prefix.startswith("case ") or label_prefix == "default"
    if ch_k.isalnum() or ch_k in "_$":
        wm = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[: k + 1])
        word = wm.group(1) if wm else ""
        if word in {"export", "default", "else", "do"}:
            return True
        if word in {"return", "throw", "yield"}:
            return saw_newline
        if word in _JS_CONTINUATION_KEYWORDS:
            return False
        return saw_newline
    if ch_k in "([,=?~^!&|+-*/%<>." or ch_k == "#":
        return False
    return saw_newline


def _is_class_body_brace(skeleton: str, brace_pos: int) -> bool:
    """Return True if `{` at `brace_pos` is the opening brace of a `class` body."""
    depth_p = 0
    depth_k = 0
    idx = brace_pos - 1
    while idx >= 0:
        ch = skeleton[idx]
        if ch == ")":
            depth_p += 1
        elif ch == "(":
            if depth_p == 0:
                return False
            depth_p -= 1
        elif ch == "]":
            depth_k += 1
        elif ch == "[":
            if depth_k == 0:
                return False
            depth_k -= 1
        elif depth_p == 0 and depth_k == 0:
            if ch in ";{}":
                return False
            if ch.isalnum() or ch in "_$":
                wm = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[: idx + 1])
                if wm:
                    word = wm.group(1)
                    if word == "class":
                        k = wm.start(1) - 1
                        while k >= 0 and skeleton[k] in " \t\r\n":
                            k -= 1
                        return not (k >= 0 and skeleton[k] in ".#")
                    idx = wm.start(1) - 1
                    continue
        idx -= 1
    return False


def _is_class_body_member_lhs(skeleton: str, class_open_b: int, id_start: int) -> bool:
    """Return True if `id_start` directly inside `class { ... }` is a field/method name rather than an expression."""
    depth_p = 0
    depth_k = 0
    idx = id_start - 1
    while idx > class_open_b:
        ch = skeleton[idx]
        if ch == ")":
            depth_p += 1
        elif ch == "(":
            if depth_p > 0:
                depth_p -= 1
            else:
                return False
        elif ch == "]":
            depth_k += 1
        elif ch == "[":
            if depth_k > 0:
                depth_k -= 1
            else:
                return False
        elif depth_p == 0 and depth_k == 0:
            if ch in ";{}":
                return True
            if ch == "=" and not (idx > class_open_b and skeleton[idx - 1] in "=!<>"):
                return False
        idx -= 1
    return depth_p == 0 and depth_k == 0


def _check_js_out_of_scope_references(
    skeleton: str,
    target_file_display: str,
    norm_files: Mapping[str, bytes],
) -> list[str]:
    """Check lexical block-tree scoping for `const`/`let` and function-scope for `var`/parameters."""
    n = len(skeleton)
    if n == 0:
        return []

    upstream_namespaces: set[str] = set()
    for path, raw in norm_files.items():
        if PurePosixPath(path).suffix.casefold() in _JS_SUFFIXES:
            cert = extract_artifact_certificate(path, raw)
            upstream_namespaces.update(cert.namespaces)

    non_expr_spans: list[tuple[int, int]] = []
    import_bindings: set[str] = set()
    for im in re.finditer(r"\bimport\s+([\w$*{},\s]+?)\s+from\s+['\"`]", skeleton):
        non_expr_spans.append((im.start(), im.end()))
        clause = im.group(1).strip()
        brace_open = clause.find("{")
        if brace_open != -1:
            brace_close = _find_matching_delim(clause, brace_open, "{", "}")
            if brace_close != -1:
                for spec in _split_top_level(clause[brace_open + 1 : brace_close], ","):
                    parts = [p.strip() for p in re.split(r"\bas\b", spec.strip()) if p.strip()]
                    if parts and _JS_IDENT_RE.fullmatch(parts[-1]):
                        import_bindings.add(parts[-1])
                clause = (clause[:brace_open] + " " + clause[brace_close + 1 :]).strip().strip(",")
        ns_m = re.search(r"\*\s+as\s+([A-Za-z_$][\w$]*)", clause)
        if ns_m:
            import_bindings.add(ns_m.group(1))
            clause = (clause[: ns_m.start()] + " " + clause[ns_m.end() :]).strip().strip(",")
        for tok in _split_top_level(clause, ","):
            t = tok.strip()
            if _JS_IDENT_RE.fullmatch(t):
                import_bindings.add(t)

    non_var_positions: set[int] = set()
    excluded_braces: set[int] = set()

    for em in re.finditer(
        r"\bexport\s*(?:\*\s*(?:as\s+[A-Za-z_$][\w$]*\s*)?from\s+['\"`]"
        r"|\{([^}]*)\}(?:\s+from\s+(['\"`]))?)",
        skeleton,
    ):
        if em.group(1) is None or em.group(2) is not None:
            non_expr_spans.append((em.start(), em.end()))
        else:
            b_idx = skeleton.find("{", em.start(), em.end())
            if b_idx != -1:
                excluded_braces.add(b_idx)
                inner = em.group(1)
                c_pos = em.start(1)
                for spec in _split_top_level(inner, ","):
                    as_m = re.search(r"\bas\s+([A-Za-z_$][\w$]*)", spec)
                    if as_m:
                        non_var_positions.add(c_pos + as_m.start(1))
                    c_pos += len(spec) + 1

    def _in_non_expr_span(pos: int) -> bool:
        return any(s <= pos < e for s, e in non_expr_spans)

    claimed_braces: set[int] = set()
    claimed_open_parens: set[int] = set()
    static_block_braces: set[int] = set()
    candidate_scopes: list[_JSLexicalScope] = []
    hoisted_enclosing_decls: list[tuple[int, str]] = []

    # 1. Functions (`[async] function [*] [name] (params) { body }`).
    for fm in re.finditer(
        r"(?<![.\w$#])(?:async\s+)?function(?:\s*\*)?(?:\s+([A-Za-z_$][\w$]*))?\s*\(",
        skeleton,
    ):
        if _in_non_expr_span(fm.start()):
            continue
        k = fm.start() - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and skeleton[k] in ".#":
            continue
        open_p = fm.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        bpos = close_p + 1
        while bpos < n and skeleton[bpos] in " \t\r\n":
            bpos += 1
        if bpos >= n or skeleton[bpos] != "{":
            continue
        close_b = _find_matching_delim(skeleton, bpos, "{", "}")
        if close_b == -1:
            continue

        claimed_open_parens.add(open_p)
        claimed_braces.add(bpos)
        p_bindings: list[str] = []
        _collect_param_list_ident_roles(
            skeleton,
            open_p + 1,
            close_p,
            out_bindings=p_bindings,
            non_var_positions=non_var_positions,
            excluded_braces=excluded_braces,
        )
        fn_scope = _JSLexicalScope(
            start=open_p,
            end=close_b + 1,
            is_var_host=True,
            bindings=set(p_bindings),
        )
        fn_name = fm.group(1)
        if fn_name:
            non_var_positions.add(fm.start(1))
            fn_scope.bindings.add(fn_name)
            if _is_js_decl_keyword_context(skeleton, fm.start()):
                hoisted_enclosing_decls.append((fm.start(), fn_name))
        candidate_scopes.append(fn_scope)

    # 2. Classes (`class [Name] [extends ...] { body }`).
    for cm in re.finditer(r"(?<![.\w$#])class(?:\s+([A-Za-z_$][\w$]*))?\b", skeleton):
        if _in_non_expr_span(cm.start()):
            continue
        k = cm.start() - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and skeleton[k] in ".#":
            continue
        cls_name = cm.group(1)
        scan_pos = cm.end()
        if cls_name == "extends":
            cls_name = None
            scan_pos = cm.start(1)
        depth_p = 0
        depth_k = 0
        class_bpos = -1
        while scan_pos < n:
            ch = skeleton[scan_pos]
            if ch == "(":
                depth_p += 1
            elif ch == ")":
                depth_p = max(0, depth_p - 1)
            elif ch == "[":
                depth_k += 1
            elif ch == "]":
                depth_k = max(0, depth_k - 1)
            elif ch == "{" and depth_p == 0 and depth_k == 0:
                class_bpos = scan_pos
                break
            elif ch == ";" and depth_p == 0 and depth_k == 0:
                break
            scan_pos += 1
        if class_bpos == -1:
            continue
        close_b = _find_matching_delim(skeleton, class_bpos, "{", "}")
        if close_b == -1:
            continue

        claimed_braces.add(class_bpos)
        cls_scope = _JSLexicalScope(
            start=class_bpos,
            end=close_b + 1,
            is_var_host=False,
            is_class_body=True,
        )
        if cls_name:
            non_var_positions.add(cm.start(1))
            cls_scope.bindings.add(cls_name)
            if _is_js_decl_keyword_context(skeleton, cm.start()):
                hoisted_enclosing_decls.append((cm.start(), cls_name))
        candidate_scopes.append(cls_scope)

        rel_depth = 0
        for s_m in re.finditer(r"\bstatic\s*\{", skeleton[class_bpos + 1 : close_b]):
            abs_b = class_bpos + 1 + s_m.end() - 1
            rel_depth = 0
            for scan_i in range(class_bpos + 1, abs_b):
                if skeleton[scan_i] == "{":
                    rel_depth += 1
                elif skeleton[scan_i] == "}":
                    rel_depth = max(0, rel_depth - 1)
            if rel_depth == 0:
                static_block_braces.add(abs_b)

    # 3. `catch (err) { body }`.
    for cat_m in re.finditer(r"(?<![.\w$#])catch\s*\(", skeleton):
        if _in_non_expr_span(cat_m.start()):
            continue
        k = cat_m.start() - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and skeleton[k] in ".#":
            continue
        open_p = cat_m.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        bpos = close_p + 1
        while bpos < n and skeleton[bpos] in " \t\r\n":
            bpos += 1
        if bpos >= n or skeleton[bpos] != "{":
            continue
        close_b = _find_matching_delim(skeleton, bpos, "{", "}")
        if close_b == -1:
            continue
        claimed_open_parens.add(open_p)
        claimed_braces.add(bpos)
        c_bindings: list[str] = []
        _collect_pattern_ident_roles(
            skeleton,
            open_p + 1,
            close_p,
            is_declaration=True,
            out_bindings=c_bindings,
            non_var_positions=non_var_positions,
            excluded_braces=excluded_braces,
        )
        candidate_scopes.append(
            _JSLexicalScope(
                start=open_p,
                end=close_b + 1,
                is_var_host=False,
                bindings=set(c_bindings),
            )
        )

    # 4. `for (...) { body } | single_stmt`.
    for for_m in re.finditer(r"(?<![.\w$#])for\s*(?:await\s*)?\(", skeleton):
        if _in_non_expr_span(for_m.start()):
            continue
        k = for_m.start() - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and skeleton[k] in ".#":
            continue
        open_p = for_m.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        claimed_open_parens.add(open_p)
        after = close_p + 1
        while after < n and skeleton[after] in " \t\r\n":
            after += 1
        if after < n and skeleton[after] == "{":
            close_b = _find_matching_delim(skeleton, after, "{", "}")
            if close_b != -1:
                candidate_scopes.append(
                    _JSLexicalScope(start=open_p, end=close_b + 1, is_var_host=False)
                )
        else:
            stmt_end = _scan_js_single_stmt_end(skeleton, after)
            candidate_scopes.append(
                _JSLexicalScope(
                    start=open_p,
                    end=max(close_p + 1, stmt_end),
                    is_var_host=False,
                )
            )

    # 5. Parenthesized arrows `(params) => { body } | expr` and object/class methods `name(params) { body }`.
    for open_p, ch in enumerate(skeleton):
        if ch != "(" or open_p in claimed_open_parens or _in_non_expr_span(open_p):
            continue
        k = open_p - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        prev_word = ""
        if k >= 0 and (skeleton[k].isalnum() or skeleton[k] in "_$"):
            wm = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[: k + 1])
            prev_word = wm.group(1) if wm else ""
        if prev_word in {"if", "for", "while", "switch", "with", "catch"}:
            continue

        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        after = close_p + 1
        while after < n and skeleton[after] in " \t\r\n":
            after += 1

        if skeleton.startswith("=>", after):
            p_bindings = []
            _collect_param_list_ident_roles(
                skeleton,
                open_p + 1,
                close_p,
                out_bindings=p_bindings,
                non_var_positions=non_var_positions,
                excluded_braces=excluded_braces,
            )
            body_pos = after + 2
            while body_pos < n and skeleton[body_pos] in " \t\r\n":
                body_pos += 1
            if body_pos < n and skeleton[body_pos] == "{":
                close_b = _find_matching_delim(skeleton, body_pos, "{", "}")
                if close_b != -1:
                    claimed_braces.add(body_pos)
                    candidate_scopes.append(
                        _JSLexicalScope(
                            start=open_p,
                            end=close_b + 1,
                            is_var_host=True,
                            bindings=set(p_bindings),
                        )
                    )
            else:
                body_end = _scan_concise_arrow_end(skeleton, body_pos)
                candidate_scopes.append(
                    _JSLexicalScope(
                        start=open_p,
                        end=max(body_pos, body_end),
                        is_var_host=True,
                        bindings=set(p_bindings),
                    )
                )
        elif (
            after < n
            and skeleton[after] == "{"
            and k >= 0
            and (skeleton[k].isalnum() or skeleton[k] in "_$*]")
        ):
            close_b = _find_matching_delim(skeleton, after, "{", "}")
            if close_b != -1:
                claimed_braces.add(after)
                if prev_word and prev_word not in _JS_KEYWORDS_AND_LITERALS:
                    non_var_positions.add(k + 1 - len(prev_word))
                p_bindings = []
                _collect_param_list_ident_roles(
                    skeleton,
                    open_p + 1,
                    close_p,
                    out_bindings=p_bindings,
                    non_var_positions=non_var_positions,
                    excluded_braces=excluded_braces,
                )
                candidate_scopes.append(
                    _JSLexicalScope(
                        start=open_p,
                        end=close_b + 1,
                        is_var_host=True,
                        bindings=set(p_bindings),
                    )
                )

    # 6. Single-identifier arrows `[async] ident => { body } | expr`.
    for am in re.finditer(r"(?<![.\w$#])([A-Za-z_$][\w$]*)\s*=>", skeleton):
        ident = am.group(1)
        if ident == "async" or _in_non_expr_span(am.start()):
            continue
        id_start = am.start(1)
        non_var_positions.add(id_start)
        body_pos = am.end()
        while body_pos < n and skeleton[body_pos] in " \t\r\n":
            body_pos += 1
        if body_pos < n and skeleton[body_pos] == "{":
            close_b = _find_matching_delim(skeleton, body_pos, "{", "}")
            if close_b != -1:
                claimed_braces.add(body_pos)
                candidate_scopes.append(
                    _JSLexicalScope(
                        start=id_start,
                        end=close_b + 1,
                        is_var_host=True,
                        bindings={ident},
                    )
                )
        else:
            body_end = _scan_concise_arrow_end(skeleton, body_pos)
            candidate_scopes.append(
                _JSLexicalScope(
                    start=id_start,
                    end=max(body_pos, body_end),
                    is_var_host=True,
                    bindings={ident},
                )
            )

    # 7. `const` / `let` / `var` declarators and assignment destructuring patterns.
    decl_eq_positions: set[int] = set()
    recorded_var_decls: list[tuple[int, str, list[str]]] = []
    for kind, decl_start, eq_pos, lhs, rhs in _iter_js_declarators(skeleton):
        if eq_pos != -1:
            decl_eq_positions.add(eq_pos)
        for_lhs = _split_js_for_in_of_lhs(lhs)
        lhs_pat_len = len(for_lhs) if (rhs is None or for_lhs != lhs) else len(lhs)
        d_bindings: list[str] = []
        _collect_pattern_ident_roles(
            skeleton,
            decl_start,
            decl_start + lhs_pat_len,
            is_declaration=True,
            out_bindings=d_bindings,
            non_var_positions=non_var_positions,
            excluded_braces=excluded_braces,
        )
        recorded_var_decls.append((decl_start, kind, d_bindings))

    for idx_ch, ch in enumerate(skeleton):
        if ch not in "{[" or _in_non_expr_span(idx_ch):
            continue
        close_ch = "}" if ch == "{" else "]"
        close_pos = _find_matching_delim(skeleton, idx_ch, ch, close_ch)
        if close_pos == -1:
            continue
        after_pos = close_pos + 1
        while after_pos < n and skeleton[after_pos] in " \t\r\n":
            after_pos += 1
        if (
            after_pos < n
            and after_pos not in decl_eq_positions
            and skeleton[after_pos] == "="
            and not skeleton.startswith(("==", "=>"), after_pos)
        ):
            _collect_pattern_ident_roles(
                skeleton,
                idx_ch,
                close_pos + 1,
                is_declaration=False,
                out_bindings=[],
                non_var_positions=non_var_positions,
                excluded_braces=excluded_braces,
            )

    # 8. Remaining `{ ... }` blocks.
    for idx, ch in enumerate(skeleton):
        if ch != "{" or idx in claimed_braces or idx in excluded_braces or _in_non_expr_span(idx):
            continue
        if idx > 0 and skeleton[idx - 1] == "$":
            continue
        close_b = _find_matching_delim(skeleton, idx, "{", "}")
        if close_b != -1:
            candidate_scopes.append(
                _JSLexicalScope(
                    start=idx,
                    end=close_b + 1,
                    is_var_host=(idx in static_block_braces),
                )
            )

    # 9. Assemble nested scope tree and populate lexical / hoisted bindings.
    root = _JSLexicalScope(start=0, end=n, is_var_host=True, bindings=set(import_bindings))
    candidate_scopes.sort(key=lambda sc: (sc.start, -(sc.end - sc.start)))
    all_scopes: list[_JSLexicalScope] = [root]
    scope_stack: list[_JSLexicalScope] = [root]
    for sc in candidate_scopes:
        while len(scope_stack) > 1 and scope_stack[-1].end <= sc.start:
            scope_stack.pop()
        parent = scope_stack[-1]
        if sc.end > parent.end:
            sc.end = parent.end
        sc.parent = parent
        parent.children.append(sc)
        all_scopes.append(sc)
        scope_stack.append(sc)

    def scope_at(offset: int) -> _JSLexicalScope:
        curr = root
        while True:
            advanced = False
            for child in curr.children:
                if child.start <= offset < child.end:
                    curr = child
                    advanced = True
                    break
            if not advanced:
                return curr

    for decl_pos, kind, d_bindings in recorded_var_decls:
        tgt = scope_at(decl_pos)
        if kind == "var":
            while not tgt.is_var_host and tgt.parent is not None:
                tgt = tgt.parent
        tgt.bindings.update(d_bindings)

    for kw_pos, decl_name in hoisted_enclosing_decls:
        scope_at(kw_pos).bindings.add(decl_name)

    file_local_bindings: set[str] = set()
    for sc in all_scopes:
        file_local_bindings.update(sc.bindings)

    if not file_local_bindings:
        return []

    always_valid = _JS_AMBIENT_GLOBALS | upstream_namespaces

    def is_bound_in_enclosing_scope(name: str, sc: _JSLexicalScope) -> bool:
        curr: _JSLexicalScope | None = sc
        while curr is not None:
            if name in curr.bindings:
                return True
            curr = curr.parent
        return False

    issues: list[str] = []
    for id_m in re.finditer(r"(?<![\w$#])([A-Za-z_$][\w$]*)", skeleton):
        ident = id_m.group(1)
        if ident not in file_local_bindings or ident in always_valid:
            continue

        id_start = id_m.start(1)
        id_end = id_m.end(1)
        if id_start in non_var_positions or _in_non_expr_span(id_start):
            continue

        k = id_start - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and skeleton[k] == "#":
            continue
        if k >= 0 and skeleton[k] == "." and not (
            k >= 2 and skeleton[k - 2 : k + 1] == "..."
        ):
            continue
        if k >= 0 and (skeleton[k].isalnum() or skeleton[k] in "_$*"):
            if re.search(
                r"\b(?:function(?:\s*\*)?|class|typeof|break|continue)$",
                skeleton[: k + 1],
            ):
                continue

        j = id_end
        while j < n and skeleton[j] in " \t\r\n":
            j += 1
        if j < n and skeleton[j] == ":":
            line_start = skeleton.rfind("\n", 0, j) + 1
            clause_prefix = skeleton[line_start:j].lstrip()
            is_switch_case = (
                k >= 3 and bool(re.search(r"\bcase$", skeleton[: k + 1]))
            ) or bool(re.match(r"^case\b", clause_prefix))
            if not is_switch_case and not _is_ternary_else_colon(skeleton, j):
                continue

        sc = scope_at(id_start)
        if sc.is_class_body and _is_class_body_member_lhs(skeleton, sc.start, id_start):
            continue

        if is_bound_in_enclosing_scope(ident, sc):
            continue

        line_no = skeleton.count("\n", 0, id_start) + 1
        issues.append(
            f"Out-of-scope identifier '{ident}' in '{target_file_display}' at line {line_no}: "
            f"'{ident}' is declared with const/let inside a separate block/function and is "
            "undefined in this scope."
        )

    return list(_dedupe(issues))


def _is_js_namespace_shadowed(skeleton: str, ns: str) -> bool:
    esc = re.escape(ns)
    if re.search(
        rf"\bfunction(?:\s*\*)?\s+{esc}\s*\("
        rf"|\bclass\s+{esc}\b"
        rf"|\b(?:globalThis|window)\.{esc}\s*(?:=(?!=)|\|\|=|\?\?=|&&=)",
        skeleton,
    ):
        return True

    n = len(skeleton)
    decl_eq_positions: set[int] = set()
    saw_mutable_alias = False

    for m in re.finditer(r"\b(const|let|var)\s+", skeleton):
        kind = m.group(1)
        pos = m.end()
        depth_p = 0
        depth_b = 0
        depth_k = 0
        end = pos
        while end < n:
            c = skeleton[end]
            if c == "(":
                depth_p += 1
            elif c == ")":
                if depth_p == 0:
                    break
                depth_p -= 1
            elif c == "{":
                depth_b += 1
            elif c == "}":
                if depth_b == 0:
                    break
                depth_b -= 1
            elif c == "[":
                depth_k += 1
            elif c == "]":
                if depth_k == 0:
                    break
                depth_k -= 1
            elif c == ";" and depth_p == 0 and depth_b == 0 and depth_k == 0:
                break
            elif c in "\r\n" and depth_p == 0 and depth_b == 0 and depth_k == 0:
                prev_non_ws = skeleton[pos:end].rstrip()
                next_non_ws = skeleton[end + 1 :].lstrip()
                if (
                    prev_non_ws
                    and not prev_non_ws.endswith(_JS_EXPR_CONT_SUFFIXES)
                    and not next_non_ws.startswith(_JS_EXPR_CONT_PREFIXES)
                ):
                    break
            end += 1

        decl_slice = skeleton[pos:end]
        cursor = pos
        for clause in _split_top_level(decl_slice, ","):
            lhs, rhs = _split_js_declarator_clause(clause)
            lhs_for_idents = re.split(r"\b(?:in|of)\b", lhs, maxsplit=1)[0] if rhs is None else lhs
            if rhs is not None:
                decl_eq_positions.add(cursor + len(lhs))
            if ns in _extract_binding_idents(lhs_for_idents):
                if not _is_valid_js_namespace_declarator(lhs, rhs, ns):
                    return True
                if kind in {"let", "var"}:
                    saw_mutable_alias = True
            cursor += len(clause) + 1

    if saw_mutable_alias:
        for am in re.finditer(
            rf"(?<![.\w$]){esc}\s*(?P<op>\|\|=|\?\?=|&&=|[+\-*/%&|^]=|=(?!=|>))",
            skeleton,
        ):
            op = am.group("op")
            op_pos = am.start("op")
            if op == "=" and op_pos in decl_eq_positions:
                continue
            if op != "=":
                return True
            rhs_tail = skeleton[am.end() :]
            stmt_end = re.search(r"[;\r\n}]", rhs_tail)
            rhs_seg = rhs_tail[: stmt_end.start()] if stmt_end else rhs_tail
            if not _is_valid_js_namespace_alias_rhs(rhs_seg, ns):
                return True

    return False


def _extract_js_array_returning_methods(raw_js_bytes: bytes) -> set[str]:
    """Identify exported JS functions whose return statements return arrays (`[...]`, `.filter(...)`, `.concat(...)`, `.slice(...)`, or their first parameter) and NEVER an object literal `{...}`."""
    try:
        text = raw_js_bytes.decode("utf-8").lstrip("\ufeff")
    except UnicodeDecodeError:
        return set()
    _, skel = _scrub_javascript(text)
    arr_methods: set[str] = set()

    def _inspect_fn(fname: str, params_raw: str, body: str) -> None:
        _, pnames = _format_js_params_and_names(params_raw)
        first_param = pnames[0] if pnames else ""
        returns = list(re.finditer(r"\breturn\b\s*([^;\r\n]*)", body))
        if not returns:
            return
        saw_array_return = False
        for rm in returns:
            expr = rm.group(1).strip()
            if not expr or expr.startswith("{") or expr.startswith("Object."):
                return
            if (
                expr.startswith("[")
                or re.search(r"\.\s*(?:filter|map|slice|concat|toSorted)\s*\(", expr)
                or (first_param and expr == first_param)
            ):
                saw_array_return = True
        if saw_array_return:
            arr_methods.add(fname)

    for m in re.finditer(r"\b(?:async\s+)?function(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(", skel):
        open_p = m.end() - 1
        close_p = _find_matching_delim(skel, open_p, "(", ")")
        if close_p == -1:
            continue
        bpos = close_p + 1
        while bpos < len(skel) and skel[bpos].isspace():
            bpos += 1
        if bpos < len(skel) and skel[bpos] == "{":
            close_b = _find_matching_delim(skel, bpos, "{", "}")
            if close_b != -1:
                _inspect_fn(m.group(1), skel[open_p + 1 : close_p], skel[bpos + 1 : close_b])

    for m in re.finditer(
        r"\b([A-Za-z_$][\w$]*)\s*(?::\s*(?:async\s+)?(?:function\s*)?)?\(([^()]*)\)\s*(?:=>\s*)?\{",
        skel,
    ):
        fname = m.group(1)
        if fname in {"if", "for", "while", "switch", "catch", "function", "get", "set"}:
            continue
        open_b = m.end() - 1
        close_b = _find_matching_delim(skel, open_b, "{", "}")
        if close_b != -1:
            _inspect_fn(fname, m.group(2), skel[open_b + 1 : close_b])

    return arr_methods


def _extract_js_object_return_keys(raw_js_bytes: bytes) -> dict[str, set[str]]:
    """Extract exact returned plain-object property names for JS functions whose returns are all `{ ... }` literals without `...` spread."""
    try:
        text = raw_js_bytes.decode("utf-8").lstrip("\ufeff")
    except UnicodeDecodeError:
        return {}
    _, skel = _scrub_javascript(text)
    obj_keys_by_fn: dict[str, set[str]] = {}

    def _inspect_fn_obj(fname: str, body: str) -> None:
        ret_matches = list(re.finditer(r"\breturn\b", body))
        if not ret_matches:
            return
        collected: set[str] = set()
        for rm in ret_matches:
            pos = rm.end()
            while pos < len(body) and body[pos].isspace():
                pos += 1
            if pos >= len(body) or body[pos] != "{":
                return
            close_b = _find_matching_delim(body, pos, "{", "}")
            if close_b == -1:
                return
            inner = body[pos + 1 : close_b]
            for clause in _split_top_level(inner, ","):
                item = clause.strip()
                if not item:
                    continue
                if item.startswith("...") or item.startswith("["):
                    return
                kv = _split_top_level(item, ":")
                k_raw = kv[0].strip()
                m_sh = re.match(r"^(?:async\s+)?([A-Za-z_$][\w$]*)\s*\(", k_raw)
                prop = m_sh.group(1) if m_sh else k_raw
                if not _JS_IDENT_RE.fullmatch(prop):
                    return
                collected.add(prop)
        if collected:
            obj_keys_by_fn[fname] = collected

    for m in re.finditer(r"\b(?:async\s+)?function(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(", skel):
        open_p = m.end() - 1
        close_p = _find_matching_delim(skel, open_p, "(", ")")
        if close_p == -1:
            continue
        bpos = close_p + 1
        while bpos < len(skel) and skel[bpos].isspace():
            bpos += 1
        if bpos < len(skel) and skel[bpos] == "{":
            close_b = _find_matching_delim(skel, bpos, "{", "}")
            if close_b != -1:
                _inspect_fn_obj(m.group(1), skel[bpos + 1 : close_b])

    for m in re.finditer(r"\b([A-Za-z_$][\w$]*)\s*\([^()]*\)\s*\{", skel):
        fname = m.group(1)
        if fname in {"if", "for", "while", "switch", "catch", "function", "get", "set"}:
            continue
        open_b = m.end() - 1
        close_b = _find_matching_delim(skel, open_b, "{", "}")
        if close_b != -1:
            _inspect_fn_obj(fname, skel[open_b + 1 : close_b])

    return obj_keys_by_fn


def _check_js_cross_file_links(
    norm_files: Mapping[str, bytes],
    target_norm: str,
    target_file_display: str,
    no_comments: str,
    skeleton: str,
    html_info: tuple[str, tuple[str, ...]] | None,
) -> list[str]:
    issues: list[str] = []
    js_certs: dict[str, ArtifactCertificate] = {}
    for path, raw in norm_files.items():
        if path != target_norm and PurePosixPath(path).suffix.casefold() in _JS_SUFFIXES:
            js_certs[path] = extract_artifact_certificate(path, raw)

    # 1. Destructured CommonJS `const { a, b } = require('./mod')`
    req_destruct_re = re.compile(
        r"\b(?:const|let|var)\s*\{([^}]*)\}\s*=\s*require\s*\(\s*(['\"`])([^'\"`\r\n]+)\2\s*\)"
    )
    for m in req_destruct_re.finditer(no_comments):
        destruct_body = m.group(1)
        spec = m.group(3)
        mod_path = _resolve_js_require(norm_files, target_norm, spec)
        if mod_path is None:
            continue
        cert = js_certs.get(mod_path) or extract_artifact_certificate(mod_path, norm_files[mod_path])
        export_set = set(cert.exports)
        for clause in _split_top_level(destruct_body, ","):
            item = clause.strip()
            if not item or item.startswith("..."):
                continue
            eq_lhs = _split_top_level(item, "=")[0].strip()
            prop = _split_top_level(eq_lhs, ":")[0].strip()
            if export_set and _JS_IDENT_RE.fullmatch(prop) and prop not in export_set:
                avail = ", ".join(cert.exports)
                issues.append(
                    f"ImportError: '{mod_path}' does not export '{prop}'; available exports: {avail}"
                )

    # 2. Upstream global namespace shadowing & method/pure-return verification
    upstream_namespaces: dict[str, tuple[str, ArtifactCertificate]] = {}
    for up_path, cert in js_certs.items():
        for ns in cert.namespaces:
            upstream_namespaces.setdefault(ns, (up_path, cert))

    for ns, (up_path, cert) in upstream_namespaces.items():
        esc = re.escape(ns)
        if _is_js_namespace_shadowed(skeleton, ns):
            issues.append(
                f"Global namespace '{ns}' from '{up_path}' is redefined/shadowed in "
                f"'{target_file_display}'; use globalThis.{ns} directly!"
            )

        export_set = set(cert.exports)
        ns_exports = [e for e in cert.exports if e.startswith(f"{ns}.")]
        pure_set = set(cert.pure_functions)
        arr_returning_set = _extract_js_array_returning_methods(norm_files.get(up_path, b""))
        obj_return_keys_map = _extract_js_object_return_keys(norm_files.get(up_path, b""))

        alias_holders: set[str] = {ns}
        destructured_calls: dict[str, str] = {}
        for _, _, _, d_lhs, d_rhs in _iter_js_declarators(skeleton):
            if d_rhs is None:
                continue
            d_lhs_s = d_lhs.strip()
            d_rhs_s = d_rhs.strip()
            if not (
                _is_valid_js_namespace_alias_rhs(d_rhs_s, ns)
                or bool(
                    re.fullmatch(
                        rf"[\s()]*(?:(?:globalThis|window)\s*\.\s*)?{esc}(?:\s*\|\|\s*\{{\s*\}})?[\s()]*",
                        d_rhs_s,
                    )
                )
            ):
                continue
            if _JS_IDENT_RE.fullmatch(d_lhs_s):
                alias_holders.add(d_lhs_s)
            elif d_lhs_s.startswith("{") and d_lhs_s.endswith("}"):
                for clause in _split_top_level(d_lhs_s[1:-1], ","):
                    c_item = clause.strip()
                    if not c_item or c_item.startswith("..."):
                        continue
                    eq_part = _split_top_level(c_item, "=")[0].strip()
                    kv = _split_top_level(eq_part, ":")
                    orig_prop = kv[0].strip()
                    local_bind = kv[1].strip() if len(kv) >= 2 else orig_prop
                    if _JS_IDENT_RE.fullmatch(orig_prop) and _JS_IDENT_RE.fullmatch(local_bind):
                        destructured_calls[local_bind] = orig_prop

        holders_union = "|".join(re.escape(h) for h in sorted(alias_holders))
        call_re = re.compile(
            rf"(?<![.\w$])(?:(?:globalThis|window)\.)?(?:{holders_union})\.(?P<method>[A-Za-z_$][\w$]*)\s*\("
        )
        matched_call_sites: list[tuple[str, int, int]] = [
            (cm.group("method"), cm.start(), cm.end() - 1) for cm in call_re.finditer(skeleton)
        ]
        for local_fn_name, orig_method in destructured_calls.items():
            for dm in re.finditer(rf"(?<![.\w$]){re.escape(local_fn_name)}\s*\(", skeleton):
                before_dm = skeleton[max(0, dm.start() - 24) : dm.start()]
                if re.search(r"\bfunction\s*$", before_dm):
                    continue
                matched_call_sites.append((orig_method, dm.start(), dm.end() - 1))

        for method, call_start, open_p_pos in matched_call_sites:
            if method in _JS_BUILTIN_OBJECT_METHODS:
                continue
            qualified = f"{ns}.{method}"
            call_line_no = skeleton[:call_start].count("\n") + 1
            if ns_exports and qualified not in export_set:
                avail = ", ".join(ns_exports)
                issues.append(
                    f"Undefined method '{qualified}' called at line {call_line_no} in '{target_file_display}'; "
                    f"'{up_path}' exports ONLY: {avail}."
                )
                continue

            if qualified in cert.signatures:
                open_p_arity = open_p_pos
                close_p_arity = _find_matching_delim(skeleton, open_p_arity, "(", ")")
                if close_p_arity != -1:
                    arg_slice = skeleton[open_p_arity + 1 : close_p_arity].strip()
                    call_args = [] if not arg_slice else [a.strip() for a in _split_top_level(arg_slice, ",") if a.strip()]
                    if not any(a.startswith("...") for a in call_args):
                        sig_inner = cert.signatures[qualified].strip("()")
                        sig_params = [] if not sig_inner.strip() else [p.strip() for p in _split_top_level(sig_inner, ",") if p.strip()]
                        has_rest = any(p.startswith("...") for p in sig_params)
                        min_req = sum(1 for p in sig_params if not p.startswith("...") and "=" not in p)
                        max_req = None if has_rest else len(sig_params)
                        if len(call_args) < min_req or (max_req is not None and len(call_args) > max_req):
                            issues.append(
                                f"Arity mismatch calling '{qualified}{cert.signatures[qualified]}' at line {call_line_no} in "
                                f"'{target_file_display}': passed {len(call_args)} arg(s), expected {min_req}"
                                + (f"..{max_req}." if max_req is not None and max_req != min_req else ("." if max_req == min_req else "+."))
                            )

            if qualified in pure_set:
                open_p = open_p_pos
                close_p = _find_matching_delim(skeleton, open_p, "(", ")")
                if close_p != -1 and _is_standalone_js_statement_call(skeleton, call_start, close_p):
                    issues.append(
                        f"Pure function '{qualified}(...)' returns a new state without mutating "
                        "arguments, but its return value is ignored!"
                    )

            if method in arr_returning_set:
                before_call = skeleton[max(0, call_start - 96) : call_start]
                if re.search(r"\{[^{};=]+\}\s*=\s*$", before_call):
                    issues.append(
                        f"Return-shape mismatch in '{target_file_display}': '{qualified}(...)' returns "
                        f"an Array directly (NOT an object), so object destructuring 'const {{ ... }} = "
                        f"{qualified}(...)' yields undefined! Assign 'items = {qualified}(...)' directly."
                    )
                assign_var_m = re.search(
                    r"(?:(?:const|let|var)\s+)?([A-Za-z_$][\w$]*)\s*=\s*$",
                    before_call,
                )
                if assign_var_m is not None:
                    assigned_var = assign_var_m.group(1)
                    bad_prop_m = re.search(
                        rf"(?<![.\w$]){re.escape(assigned_var)}\s*\.\s*(cards|items|list|data|records|blocked|success|result)\b",
                        skeleton[call_start:],
                    )
                    if bad_prop_m is not None:
                        bad_prop = bad_prop_m.group(1)
                        issues.append(
                            f"Return-shape mismatch in '{target_file_display}': '{qualified}(...)' returns "
                            f"the updated Array directly (NOT an object), so '{assigned_var}.{bad_prop}' is "
                            f"undefined! Use '{assigned_var}' directly as the array."
                        )
            elif method in obj_return_keys_map:
                valid_ret_keys = obj_return_keys_map[method]
                before_call = skeleton[max(0, call_start - 120) : call_start]
                destruct_m = re.search(r"\{([^{};=]+)\}\s*=\s*$", before_call)
                if destruct_m is not None:
                    for clause in _split_top_level(destruct_m.group(1), ","):
                        c_item = clause.strip()
                        if not c_item or c_item.startswith("..."):
                            continue
                        eq_lhs = _split_top_level(c_item, "=")[0].strip()
                        orig_k = _split_top_level(eq_lhs, ":")[0].strip()
                        if _JS_IDENT_RE.fullmatch(orig_k) and orig_k not in valid_ret_keys:
                            issues.append(
                                f"Return-key mismatch in '{target_file_display}': '{qualified}(...)' "
                                f"returns object keys {sorted(valid_ret_keys)}, which does NOT include "
                                f"'{orig_k}'! Destructure only {sorted(valid_ret_keys)}."
                            )

    # 2b. Duplicate downstream re-implementation of upstream `globalThis.<NS>` methods
    if upstream_namespaces:
        target_cert = extract_artifact_certificate(target_norm, norm_files[target_norm])
        own_exported_methods = {
            exp.split(".", 1)[1]
            for exp in target_cert.exports
            if "." in exp and exp.split(".", 1)[0] not in upstream_namespaces
        }
        local_fn_positions: list[tuple[int, str]] = []
        for fm in re.finditer(
            r"\b(?:async\s+)?function(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(",
            skeleton,
        ):
            if skeleton[: fm.start()].rstrip().endswith(":"):
                continue
            local_fn_positions.append((fm.start(), fm.group(1)))
        for _, decl_pos, _, lhs, rhs in _iter_js_declarators(skeleton):
            lhs_s = lhs.strip()
            if rhs is not None and _JS_IDENT_RE.fullmatch(lhs_s):
                if _parse_js_rhs_function(rhs, 0, func_name=lhs_s) is not None:
                    local_fn_positions.append((decl_pos, lhs_s))
        local_fn_positions.sort(key=lambda item: item[0])
        ordered_local_fns = _dedupe(name for _, name in local_fn_positions)

        if ordered_local_fns:
            for ns, (_, cert) in upstream_namespaces.items():
                ns_method_set = {
                    exp.split(".", 1)[1]
                    for exp in cert.exports
                    if exp.startswith(f"{ns}.") and "." in exp
                }
                if len(ns_method_set) < 2:
                    continue
                holders: set[str] = {ns}
                for _, _, _, lhs, rhs in _iter_js_declarators(skeleton):
                    lhs_s = lhs.strip()
                    if rhs is not None and _JS_IDENT_RE.fullmatch(lhs_s):
                        if _is_valid_js_namespace_alias_rhs(rhs, ns) or re.fullmatch(
                            rf"[\s()]*{re.escape(ns)}(?:\s*\|\|\s*\{{\s*\}})?[\s()]*",
                            rhs,
                        ):
                            holders.add(lhs_s)
                holders_alt = "|".join(re.escape(h) for h in sorted(holders))
                dups: list[str] = []
                for fname in ordered_local_fns:
                    if fname not in ns_method_set or fname in own_exported_methods:
                        continue
                    called_on_ns = re.search(
                        rf"(?<![.\w$])(?:(?:globalThis|window)\s*\.\s*)?(?:{holders_alt})\s*\.\s*{re.escape(fname)}\s*\(",
                        skeleton,
                    )
                    if called_on_ns is None:
                        dups.append(fname)
                if len(dups) >= 2:
                    dup_list = ", ".join(f"'{d}'" for d in dups)
                    example = dups[0]
                    issues.append(
                        f"Duplicate re-implementation in '{target_file_display}': local function(s) "
                        f"{dup_list} duplicate upstream '{ns}' exports without calling '{ns}'. "
                        f"Remove the duplicate function definitions and call '{ns}.{example}(...)' instead."
                    )

    # 3. Static DOM ID lookups against HTML `dom_ids`
    if html_info is None and js_certs:
        for up_path, cert in js_certs.items():
            if cert.namespaces or not cert.exports:
                continue
            up_stem = PurePosixPath(up_path).stem
            for _, decl_pos, _, lhs, rhs in _iter_js_declarators(skeleton):
                if lhs.strip() == up_stem and rhs is not None and rhs.lstrip().startswith("{"):
                    line_no = skeleton[:decl_pos].count("\n") + 1
                    issues.append(
                        f"Inline mock object '{up_stem}' at line {line_no} in '{target_file_display}' "
                        f"shadows upstream module '{up_path}'; import real exports via "
                        f"require('./{up_path}') instead of defining mock placeholders."
                    )

    if html_info is not None:
        modal_m = re.search(r"\b(?:window\s*\.\s*)?(confirm|prompt|alert)\s*\(", skeleton)
        if modal_m is not None:
            modal_line = skeleton[: modal_m.start()].count("\n") + 1
            modal_fn = modal_m.group(1)
            issues.append(
                f"Blocking modal dialog call '{modal_fn}(...)' at line {modal_line} in '{target_file_display}'; "
                "remove all alert()/confirm()/prompt() calls, execute clear/reset/delete actions directly, and render status messages inline in DOM."
            )
        if upstream_namespaces and re.search(r"\bdocument\s*\.", no_comments):
            t_cert = extract_artifact_certificate(target_norm, norm_files[target_norm])
            if not t_cert.namespaces:
                for ns, (up_path, cert) in upstream_namespaces.items():
                    fn_members = [
                        exp.split(".", 1)[1]
                        for exp in cert.exports
                        if exp.startswith(f"{ns}.") and exp in cert.signatures
                    ]
                    if len(fn_members) >= 2:
                        ns_holders: set[str] = {ns}
                        destructured_fn_aliases: dict[str, str] = {}
                        for _, _, _, d_lhs, d_rhs in _iter_js_declarators(skeleton):
                            if d_rhs is None:
                                continue
                            d_lhs_s = d_lhs.strip()
                            d_rhs_s = d_rhs.strip()
                            is_ns_rhs = _is_valid_js_namespace_alias_rhs(d_rhs_s, ns) or bool(
                                re.fullmatch(
                                    rf"[\s()]*(?:(?:globalThis|window)\s*\.\s*)?{re.escape(ns)}(?:\s*\|\|\s*\{{\s*\}})?[\s()]*",
                                    d_rhs_s,
                                )
                            )
                            if not is_ns_rhs:
                                continue
                            if _JS_IDENT_RE.fullmatch(d_lhs_s):
                                ns_holders.add(d_lhs_s)
                            elif d_lhs_s.startswith("{") and d_lhs_s.endswith("}"):
                                for clause in _split_top_level(d_lhs_s[1:-1], ","):
                                    c_item = clause.strip()
                                    if not c_item or c_item.startswith("..."):
                                        continue
                                    eq_part = _split_top_level(c_item, "=")[0].strip()
                                    kv = _split_top_level(eq_part, ":")
                                    orig_prop = kv[0].strip()
                                    local_bind = kv[1].strip() if len(kv) >= 2 else orig_prop
                                    if orig_prop in fn_members and _JS_IDENT_RE.fullmatch(local_bind):
                                        destructured_fn_aliases[orig_prop] = local_bind

                        holders_pat = "|".join(re.escape(h) for h in sorted(ns_holders))
                        called_members: list[str] = []
                        for fn_m in fn_members:
                            if re.search(
                                rf"(?<![.\w$])(?:(?:globalThis|window)\s*\.\s*)?(?:{holders_pat})\s*\.\s*{re.escape(fn_m)}\s*\(",
                                skeleton,
                            ):
                                called_members.append(fn_m)
                            elif fn_m in destructured_fn_aliases and re.search(
                                rf"(?<![.\w$]){re.escape(destructured_fn_aliases[fn_m])}\s*\(",
                                skeleton,
                            ):
                                called_members.append(fn_m)

                        min_required_calls = 2 if len(fn_members) >= 3 else 1
                        if len(called_members) < min_required_calls:
                            missing_calls = [fn_m for fn_m in fn_members if fn_m not in called_members]
                            issues.append(
                                f"Browser controller '{target_file_display}' bypasses upstream '{ns}' "
                                f"functions {missing_calls} from '{up_path}'; delegate state CRUD/filtering/parsing "
                                f"to 'globalThis.{ns}.<fn>(...)' instead of re-implementing inline."
                            )

        html_path, html_dom_ids = html_info
        raw_html_bytes = norm_files.get(html_path, b"")
        if (
            raw_html_bytes
            and re.search(r"\bdocument\s*\.", no_comments)
            and not extract_artifact_certificate(target_norm, norm_files[target_norm]).namespaces
        ):
            if (
                re.search(r"\bDate\s*\.\s*now\s*\(\s*\)", no_comments)
                and not re.search(
                    r"(?:Math\s*\.\s*random|randomUUID|performance\s*\.\s*now|\+\+|\+=\s*1)",
                    no_comments,
                )
            ):
                issues.append(
                    f"Millisecond ID collision bug in '{target_file_display}': bare 'Date.now()' "
                    "generates duplicate IDs when multiple items are added within 1ms! Combine "
                    "'Date.now()' with a monotonic counter (e.g. 'let seq = 0; ... `${Date.now()}-${++seq}`') "
                    "or 'crypto.randomUUID()'."
                )
            if re.search(
                r"\badd(?:Card|Expense|Item|Task)\s*\([^,()]+,\s*(?:null|undefined|''|\"\"|``)\s*,",
                no_comments,
            ):
                issues.append(
                    f"Invalid null/empty ID passed to addCard/addExpense in '{target_file_display}': "
                    "generate a unique non-empty string ID (e.g. 'let seq = 0; ... `${Date.now()}-${++seq}`') "
                    "and pass it as the second argument instead of null/undefined/''!"
                )
            if re.search(r"<button\b[^>]*\bmove-(?:doing|done)\b[^>]*\bdisabled\b", no_comments):
                issues.append(
                    f"Disabled card move button in '{target_file_display}': do NOT render 'disabled' "
                    "on '.move-doing' or '.move-done' buttons; keep card action buttons enabled."
                )
            raw_html_text = raw_html_bytes.decode("utf-8", errors="replace")
            has_any_html_form = re.search(r"<form\b", raw_html_text, re.IGNORECASE) is not None
            has_form_submit = re.search(r"addEventListener\s*\(\s*['\"]submit['\"]|\.onsubmit\s*=", no_comments) is not None
            if not has_any_html_form and has_form_submit:
                issues.append(
                    f"HTML '{html_path}' contains NO <form> element, yet '{target_file_display}' listens "
                    f"for a 'submit' event that will NEVER fire! Attach 'click' listeners directly to the "
                    f"<button id=\"...\"> elements in '{html_path}'."
                )
            elif (
                has_any_html_form
                and has_form_submit
                and not re.search(r"<form\b[^>]*\bnovalidate\b", raw_html_text, re.IGNORECASE)
                and "noValidate" not in no_comments
                and re.search(r"<input\b[^>]*\btype\s*=\s*['\"]?number\b", raw_html_text, re.IGNORECASE)
            ):
                issues.append(
                    f"HTML <form> in '{html_path}' contains <input type=\"number\"> without novalidate, "
                    f"so native browser step/max validation silently blocks 'submit' events in '{target_file_display}'! "
                    "Set 'form.noValidate = true' in JS and attach a 'click' listener directly to the submit <button id=\"...\"> "
                    "(calling event.preventDefault())."
                )
            for form_m in re.finditer(r"<form\b[^>]*>(.*?)</form\s*>", raw_html_text, re.IGNORECASE | re.DOTALL):
                form_body = form_m.group(1)
                for btn_m in re.finditer(r"<button\b([^>]*)>", form_body, re.IGNORECASE):
                    btn_attrs = btn_m.group(1) or ""
                    id_m = re.search(r"\bid\s*=\s*['\"]([A-Za-z_][\w-]*)['\"]", btn_attrs, re.IGNORECASE)
                    if id_m is None:
                        continue
                    btn_id = id_m.group(1)
                    type_m = re.search(r"\btype\s*=\s*['\"]([A-Za-z_-]+)['\"]", btn_attrs, re.IGNORECASE)
                    btn_type = (type_m.group(1).lower() if type_m else "submit")
                    refs_btn_id = re.search(rf"['\"`]#?{re.escape(btn_id)}['\"`]", no_comments) is not None
                    has_click_listener = re.search(r"addEventListener\s*\(\s*['\"]click['\"]|\.onclick\s*=", no_comments) is not None
                    if btn_type == "button" and has_form_submit and (not refs_btn_id or not has_click_listener):
                        issues.append(
                            f"HTML button '#{btn_id}' in '{html_path}' has type='button', which never fires form 'submit'; "
                            f"attach a 'click' listener directly to '#{btn_id}' in '{target_file_display}'."
                        )
                    elif btn_type == "submit" and refs_btn_id and not has_form_submit and "preventDefault" not in no_comments:
                        issues.append(
                            f"HTML button '#{btn_id}' in '{html_path}' is inside a <form> with default type='submit'; "
                            f"call event.preventDefault() inside the '#{btn_id}' click handler in '{target_file_display}' so clicking it does not trigger a full-page reload."
                        )
        valid_dom_set = set(html_dom_ids)
        dynamic_ids = _extract_js_dynamic_dom_ids(no_comments)

        queried_ids: list[str] = []
        for m in re.finditer(
            r"\b(?:document|window\.document)\.getElementById\s*\(\s*(['\"`])([\w-]+)\1\s*\)",
            no_comments,
        ):
            queried_ids.append(m.group(2))
        for m in re.finditer(
            r"\.querySelector(?:All)?\s*\(\s*(['\"`])#([\w-]+)\1\s*\)",
            no_comments,
        ):
            queried_ids.append(m.group(2))

        valid_str = ", ".join(html_dom_ids) if html_dom_ids else "(none)"
        for dom_id in _dedupe(queried_ids):
            if dom_id not in valid_dom_set and dom_id not in dynamic_ids:
                issues.append(
                    f"DOM ID '{dom_id}' queried in '{target_file_display}' was not found in "
                    f"'{html_path}'; valid IDs in '{html_path}': {valid_str}."
                )

        container_children = _collect_workspace_html_container_children(norm_files)
        if container_children:
            issues.extend(
                _check_js_dom_container_overwrites(
                    target_file_display=target_file_display,
                    no_comments=no_comments,
                    skeleton=skeleton,
                    container_children=container_children,
                )
            )

    return list(_dedupe(issues))


_JS_RHS_CONT_SUFFIXES = (
    ",",
    "=",
    "||",
    "&&",
    "??",
    "?",
    ":",
    ".",
    "+",
    "-",
    "*",
    "/",
    "%",
    "|",
    "&",
    "^",
    "=>",
)
_JS_RHS_CONT_PREFIXES = (
    "||",
    "&&",
    "??",
    "?.",
    "?",
    ":",
    ".",
    "+",
    "-",
    "*",
    "/",
    "%",
    "|",
    "&",
    "^",
)


@dataclass
class _JSDOMScope:
    start: int
    end: int
    parent: _JSDOMScope | None = None
    is_func_or_root: bool = False
    local_names: set[str] = field(default_factory=set)
    children: list[_JSDOMScope] = field(default_factory=list)


def _scan_js_expr_end(skeleton: str, start: int, *, stop_at_comma: bool = True) -> int:
    """Return end index in `skeleton` for an expression/declarator starting at `start`."""
    n = len(skeleton)
    depth_p = 0
    depth_b = 0
    depth_k = 0
    quote: str | None = None
    tpl_stack: list[int | None] = []
    idx = start

    while idx < n:
        ch = skeleton[idx]
        if quote is not None:
            if ch == quote or ch in "\r\n":
                quote = None
            idx += 1
            continue

        if tpl_stack and tpl_stack[-1] is None:
            if ch == "`":
                tpl_stack.pop()
                idx += 1
                continue
            if ch == "$" and idx + 1 < n and skeleton[idx + 1] == "{":
                depth_b += 1
                tpl_stack[-1] = depth_b
                idx += 2
                continue
            idx += 1
            continue

        if ch in ("'", '"'):
            quote = ch
        elif ch == "`":
            tpl_stack.append(None)
        elif ch == "(":
            depth_p += 1
        elif ch == ")":
            if depth_p == 0:
                break
            depth_p -= 1
        elif ch == "{":
            depth_b += 1
        elif ch == "}":
            if tpl_stack and tpl_stack[-1] is not None and depth_b == tpl_stack[-1]:
                depth_b -= 1
                tpl_stack[-1] = None
            elif depth_b == 0:
                break
            else:
                depth_b -= 1
        elif ch == "[":
            depth_k += 1
        elif ch == "]":
            if depth_k == 0:
                break
            depth_k -= 1
        elif ch == ";" and depth_p == 0 and depth_b == 0 and depth_k == 0 and not tpl_stack:
            break
        elif (
            stop_at_comma
            and ch == ","
            and depth_p == 0
            and depth_b == 0
            and depth_k == 0
            and not tpl_stack
        ):
            break
        elif ch in "\r\n" and depth_p == 0 and depth_b == 0 and depth_k == 0 and not tpl_stack:
            prev_non_ws = skeleton[start:idx].rstrip()
            if prev_non_ws:
                next_non_ws = skeleton[idx + 1 :].lstrip()
                if not prev_non_ws.endswith(_JS_RHS_CONT_SUFFIXES) and not next_non_ws.startswith(
                    _JS_RHS_CONT_PREFIXES
                ):
                    break
        idx += 1

    return idx


def _strip_outer_js_parens(expr_nc: str, expr_sk: str) -> tuple[str, str]:
    nc_s = expr_nc.strip()
    sk_s = expr_sk.strip()
    while sk_s.startswith("(") and sk_s.endswith(")"):
        close_idx = _find_matching_delim(sk_s, 0, "(", ")")
        if close_idx != len(sk_s) - 1:
            break
        nc_s = nc_s[1:-1].strip()
        sk_s = sk_s[1:-1].strip()
    return nc_s, sk_s


_DIRECT_GET_BY_ID_RE = re.compile(
    r"^(?:(?:globalThis|window)\s*\.\s*)?document\s*\.\s*getElementById"
    r"\s*\(\s*(['\"`])([\w-]+)\1\s*\)$"
)
_DIRECT_QUERY_SEL_ID_RE = re.compile(
    r"^(?:(?:globalThis|window)\s*\.\s*)?document\s*\.\s*querySelector"
    r"\s*\(\s*(['\"`])\s*#([\w-]+)\s*\1\s*\)$"
)


def _extract_direct_dom_lookup_id(
    expr_nc: str,
    expr_sk: str,
    id_wrappers: Mapping[str, str],
) -> str | None:
    nc_s, _ = _strip_outer_js_parens(expr_nc, expr_sk)
    if not nc_s:
        return None
    m_id = _DIRECT_GET_BY_ID_RE.match(nc_s)
    if m_id is not None:
        return m_id.group(2)
    m_qs = _DIRECT_QUERY_SEL_ID_RE.match(nc_s)
    if m_qs is not None:
        return m_qs.group(2)
    if id_wrappers:
        call_m = re.match(r"^([A-Za-z_$][\w$]*)\s*\(\s*(['\"`])\s*(#?[\w-]+)\s*\2\s*\)$", nc_s)
        if call_m is not None:
            fn_name, _, raw_arg = call_m.group(1), call_m.group(2), call_m.group(3)
            kind = id_wrappers.get(fn_name)
            if kind == "by_id" and not raw_arg.startswith("#"):
                return raw_arg
            if kind == "qs" and raw_arg.startswith("#") and len(raw_arg) > 1:
                return raw_arg[1:]
    return None


def _detect_js_dom_id_wrappers(skeleton: str) -> dict[str, str]:
    """Detect simple 1-arg wrapper functions around `document.getElementById` / `querySelector`."""
    wrappers: dict[str, str] = {}

    def classify_wrapper_body(param: str, body_sk: str) -> str | None:
        cleaned = body_sk.strip().rstrip(";").strip()
        if cleaned.startswith("return") and (
            len(cleaned) == 6 or not (cleaned[6].isalnum() or cleaned[6] in "_$")
        ):
            cleaned = cleaned[6:].strip()
        _, cleaned = _strip_outer_js_parens(cleaned, cleaned)
        esc_p = re.escape(param)
        if re.fullmatch(
            rf"(?:(?:globalThis|window)\s*\.\s*)?document\s*\.\s*getElementById\s*\(\s*{esc_p}\s*\)",
            cleaned,
        ):
            return "by_id"
        if re.fullmatch(
            rf"(?:(?:globalThis|window)\s*\.\s*)?document\s*\.\s*querySelector\s*\(\s*{esc_p}\s*\)",
            cleaned,
        ):
            return "qs"
        return None

    for fm in re.finditer(r"\bfunction\s+([A-Za-z_$][\w$]*)\s*\(\s*([A-Za-z_$][\w$]*)\s*\)", skeleton):
        fn_name, param_name = fm.group(1), fm.group(2)
        after = fm.end()
        while after < len(skeleton) and skeleton[after].isspace():
            after += 1
        if after < len(skeleton) and skeleton[after] == "{":
            close_b = _find_matching_delim(skeleton, after, "{", "}")
            if close_b != -1:
                kind = classify_wrapper_body(param_name, skeleton[after + 1 : close_b])
                if kind is not None:
                    wrappers[fn_name] = kind

    for kind_kw, _, _, lhs, rhs in _iter_js_declarators(skeleton):
        if kind_kw != "const" or rhs is None:
            continue
        fn_name = lhs.strip()
        if not _JS_IDENT_RE.fullmatch(fn_name):
            continue
        rhs_s = rhs.strip()
        arrow_m = re.match(
            r"^(?:\(\s*([A-Za-z_$][\w$]*)\s*\)|([A-Za-z_$][\w$]*))\s*=>\s*(.+)$",
            rhs_s,
            re.DOTALL,
        )
        if arrow_m is not None:
            param_name = arrow_m.group(1) or arrow_m.group(2)
            body_s = arrow_m.group(3).strip()
            if body_s.startswith("{") and body_s.endswith("}"):
                body_s = body_s[1:-1]
            w_kind = classify_wrapper_body(param_name, body_s)
            if w_kind is not None:
                wrappers[fn_name] = w_kind

    return wrappers


def _rhs_recreates_dom_id(rhs_nc: str, child_id: str, full_no_comments: str) -> bool:
    esc = re.escape(child_id)
    if re.search(
        rf"""\bid\s*=\s*(?:\\?['"`]{esc}\\?['"`]|{esc}(?=[\s>/]))""",
        rhs_nc,
    ):
        return True
    for tm in re.finditer(r"""\bid\s*=\s*\\?(['"`])([\w-]*)\$\{[^}]*\}([\w-]*)\\?\1""", rhs_nc):
        prefix, suffix = tm.group(2), tm.group(3)
        if prefix or suffix:
            if child_id.startswith(prefix) and child_id.endswith(suffix):
                return True
        elif re.search(rf"""(['"`]){esc}\1""", full_no_comments):
            return True
    return False


def _check_js_dom_container_overwrites(
    target_file_display: str,
    no_comments: str,
    skeleton: str,
    container_children: Mapping[str, tuple[str, ...]],
) -> list[str]:
    if not container_children:
        return []

    n = len(skeleton)
    id_wrappers = _detect_js_dom_id_wrappers(skeleton)

    root = _JSDOMScope(start=0, end=n, is_func_or_root=True)
    scope_stack: list[_JSDOMScope] = [root]
    func_brace_positions: set[int] = set()
    pending_params: dict[int, set[str]] = {}
    concise_arrow_spans: list[tuple[int, int, set[str], int]] = []
    next_synth_id = 1

    for open_p, ch in enumerate(skeleton):
        if ch != "(":
            continue
        k = open_p - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        prev_word = ""
        if k >= 0 and (skeleton[k].isalnum() or skeleton[k] in "_$"):
            wm = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[: k + 1])
            prev_word = wm.group(1) if wm else ""
        if prev_word in {"if", "for", "while", "switch", "with"}:
            continue

        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        after = close_p + 1
        while after < n and skeleton[after] in " \t\r\n":
            after += 1

        if skeleton.startswith("=>", after):
            pset = set(_extract_js_param_bindings(skeleton[open_p + 1 : close_p]))
            bpos = after + 2
            while bpos < n and skeleton[bpos] in " \t\r\n":
                bpos += 1
            if bpos < n and skeleton[bpos] == "{":
                func_brace_positions.add(bpos)
                pending_params.setdefault(bpos, set()).update(pset)
            elif pset:
                end_expr = _scan_js_expr_end(skeleton, bpos, stop_at_comma=True)
                concise_arrow_spans.append((open_p, end_expr, pset, -next_synth_id))
                next_synth_id += 1
        elif after < n and skeleton[after] == "{":
            if k >= 0 and (skeleton[k].isalnum() or skeleton[k] in "_$*]"):
                pset = set(_extract_js_param_bindings(skeleton[open_p + 1 : close_p]))
                func_brace_positions.add(after)
                pending_params.setdefault(after, set()).update(pset)

    for am in re.finditer(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*=>", skeleton):
        ident = am.group(1)
        if ident == "async":
            continue
        bpos = am.end()
        while bpos < n and skeleton[bpos] in " \t\r\n":
            bpos += 1
        if bpos < n and skeleton[bpos] == "{":
            func_brace_positions.add(bpos)
            pending_params.setdefault(bpos, set()).add(ident)
        else:
            end_expr = _scan_js_expr_end(skeleton, bpos, stop_at_comma=True)
            concise_arrow_spans.append((am.start(1), end_expr, {ident}, -next_synth_id))
            next_synth_id += 1

    for_open_by_brace: dict[int, int] = {}
    for fm in re.finditer(r"\bfor\s*(?:await\s*)?\(", skeleton):
        open_p = fm.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        bpos = close_p + 1
        while bpos < n and skeleton[bpos] in " \t\r\n":
            bpos += 1
        if bpos < n and skeleton[bpos] == "{":
            for_open_by_brace[bpos] = open_p

    for idx, ch in enumerate(skeleton):
        if ch == "{":
            parent = scope_stack[-1]
            start_pos = for_open_by_brace.get(idx, idx)
            child = _JSDOMScope(
                start=start_pos,
                end=n,
                parent=parent,
                is_func_or_root=(idx in func_brace_positions),
            )
            if idx in pending_params:
                child.local_names.update(pending_params[idx])
            parent.children.append(child)
            scope_stack.append(child)
        elif ch == "}" and len(scope_stack) > 1:
            closed = scope_stack.pop()
            closed.end = idx + 1

    def scope_at(offset: int) -> _JSDOMScope:
        curr = root
        while True:
            advanced = False
            for ch_scope in curr.children:
                if ch_scope.start <= offset < ch_scope.end:
                    curr = ch_scope
                    advanced = True
                    break
            if not advanced:
                return curr

    def var_target_scope(sc: _JSDOMScope, kind: str) -> _JSDOMScope:
        if kind == "var":
            curr = sc
            while not curr.is_func_or_root and curr.parent is not None:
                curr = curr.parent
            return curr
        return sc

    def resolve_var_key(sc: _JSDOMScope, name: str, offset: int) -> tuple[int, str]:
        for sp_start, sp_end, pset, synth_id in reversed(concise_arrow_spans):
            if sp_start <= offset < sp_end and name in pset:
                return (synth_id, name)
        curr: _JSDOMScope | None = sc
        while curr is not None:
            if name in curr.local_names:
                return (id(curr), name)
            curr = curr.parent
        return (id(root), name)

    for fm in re.finditer(r"\bfunction(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(", skeleton):
        scope_at(fm.start()).local_names.add(fm.group(1))
    for cm in re.finditer(r"\bclass\s+([A-Za-z_$][\w$]*)\b", skeleton):
        scope_at(cm.start()).local_names.add(cm.group(1))

    var_writes: dict[tuple[int, str], list[tuple[int, str | None, bool]]] = {}
    obj_prop_writes: dict[tuple[int, str, str], list[tuple[int, str | None, bool]]] = {}
    var_text_pieces: dict[tuple[int, str], list[str]] = {}
    pending_aliases: list[tuple[tuple[int, str], int, _JSDOMScope, str]] = []
    decl_eq_positions: set[int] = set()

    for dm in re.finditer(r"\b(const|let|var)\s+", skeleton):
        kind = dm.group(1)
        pos = dm.end()
        sc = scope_at(dm.start())
        tgt_scope = var_target_scope(sc, kind)
        end = _scan_js_expr_end(skeleton, pos, stop_at_comma=False)
        decl_slice = skeleton[pos:end]
        cursor = pos
        for clause in _split_top_level(decl_slice, ","):
            lhs, rhs = _split_js_declarator_clause(clause)
            lhs_for_idents = re.split(r"\b(?:in|of)\b", lhs, maxsplit=1)[0] if rhs is None else lhs
            for ident in _extract_binding_idents(lhs_for_idents):
                tgt_scope.local_names.add(ident)
            if rhs is not None:
                eq_pos = cursor + len(lhs)
                decl_eq_positions.add(eq_pos)
                rhs_start = eq_pos + 1
                rhs_end = cursor + len(clause)
                lhs_s = lhs.strip()
                if _JS_IDENT_RE.fullmatch(lhs_s):
                    vkey = (id(tgt_scope), lhs_s)
                    rhs_nc = no_comments[rhs_start:rhs_end]
                    rhs_sk = skeleton[rhs_start:rhs_end]
                    rhs_sk_s = rhs_sk.strip()
                    var_text_pieces.setdefault(vkey, []).append(rhs_nc)
                    dom_id = _extract_direct_dom_lookup_id(rhs_nc, rhs_sk, id_wrappers)
                    is_nullish = rhs_sk_s in {"null", "undefined"}
                    if dom_id is None and _JS_IDENT_RE.fullmatch(rhs_sk_s) and not is_nullish:
                        pending_aliases.append((vkey, eq_pos, sc, rhs_sk_s))
                    else:
                        var_writes.setdefault(vkey, []).append((eq_pos, dom_id, is_nullish))

                    if rhs_sk_s.startswith("{") and rhs_sk_s.endswith("}"):
                        brace_off = rhs_start + rhs_sk.find("{")
                        close_b = _find_matching_delim(skeleton, brace_off, "{", "}")
                        if close_b == rhs_start + len(rhs_sk.rstrip()) - 1:
                            inner_sk = skeleton[brace_off + 1 : close_b]
                            p_cursor = brace_off + 1
                            for entry in _split_top_level(inner_sk, ","):
                                colon_parts = _split_top_level(entry, ":")
                                if len(colon_parts) == 2:
                                    prop_k = colon_parts[0].strip()
                                    if _JS_IDENT_RE.fullmatch(prop_k):
                                        val_start = p_cursor + len(colon_parts[0]) + 1
                                        val_end = p_cursor + len(entry)
                                        val_nc = no_comments[val_start:val_end]
                                        val_sk = skeleton[val_start:val_end]
                                        p_dom_id = _extract_direct_dom_lookup_id(
                                            val_nc, val_sk, id_wrappers
                                        )
                                        p_nullish = val_sk.strip() in {"null", "undefined"}
                                        obj_prop_writes.setdefault(
                                            (id(tgt_scope), lhs_s, prop_k), []
                                        ).append((val_start, p_dom_id, p_nullish))
                                p_cursor += len(entry) + 1
            cursor += len(clause) + 1

    for am in re.finditer(r"(?<![.\w$#])([A-Za-z_$][\w$]*)\s*(\+=|=(?![=>]))", skeleton):
        ident = am.group(1)
        op = am.group(2)
        op_pos = am.start(2)
        if op == "=" and op_pos in decl_eq_positions:
            continue
        k = am.start(1) - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and skeleton[k] == ".":
            continue
        sc = scope_at(am.start(1))
        vkey = resolve_var_key(sc, ident, am.start(1))
        rhs_start = am.end()
        rhs_end = _scan_js_expr_end(skeleton, rhs_start, stop_at_comma=True)
        rhs_nc = no_comments[rhs_start:rhs_end]
        rhs_sk = skeleton[rhs_start:rhs_end]
        var_text_pieces.setdefault(vkey, []).append(rhs_nc)
        if op == "=":
            rhs_sk_s = rhs_sk.strip()
            dom_id = _extract_direct_dom_lookup_id(rhs_nc, rhs_sk, id_wrappers)
            is_nullish = rhs_sk_s in {"null", "undefined"}
            if dom_id is None and _JS_IDENT_RE.fullmatch(rhs_sk_s) and not is_nullish:
                pending_aliases.append((vkey, op_pos, sc, rhs_sk_s))
            else:
                var_writes.setdefault(vkey, []).append((op_pos, dom_id, is_nullish))
        else:
            var_writes.setdefault(vkey, []).append((op_pos, None, False))

    for pm in re.finditer(
        r"(?<![.\w$#])([A-Za-z_$][\w$]*)\s*\.\s*([A-Za-z_$][\w$]*)\s*(?<![=!<>+\-*/%&|^])=(?![=>])",
        skeleton,
    ):
        obj_name, prop_name = pm.group(1), pm.group(2)
        if prop_name in {"textContent", "innerText", "innerHTML"}:
            continue
        k = pm.start(1) - 1
        while k >= 0 and skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and skeleton[k] == ".":
            continue
        sc = scope_at(pm.start(1))
        okey = resolve_var_key(sc, obj_name, pm.start(1))
        rhs_start = pm.end()
        rhs_end = _scan_js_expr_end(skeleton, rhs_start, stop_at_comma=True)
        rhs_nc = no_comments[rhs_start:rhs_end]
        rhs_sk = skeleton[rhs_start:rhs_end]
        p_dom_id = _extract_direct_dom_lookup_id(rhs_nc, rhs_sk, id_wrappers)
        p_nullish = rhs_sk.strip() in {"null", "undefined"}
        pkey = (okey[0], okey[1], prop_name)
        if p_dom_id is not None or pkey in obj_prop_writes:
            obj_prop_writes.setdefault(pkey, []).append((pm.start(2), p_dom_id, p_nullish))

    def resolve_writes_at(
        writes: list[tuple[int, str | None, bool]] | None,
        read_pos: int,
    ) -> str | None:
        if not writes:
            return None
        non_null = [(off, did) for off, did, is_null in writes if not is_null]
        if not non_null or not any(did is not None for _, did in non_null):
            return None
        prior = [(off, did) for off, did in non_null if off < read_pos]
        if prior:
            prior.sort(key=lambda item: item[0])
            return prior[-1][1]
        distinct = {did for _, did in non_null}
        if len(distinct) == 1:
            return next(iter(distinct))
        return None

    for dst_key, eq_pos, alias_sc, src_name in pending_aliases:
        src_key = resolve_var_key(alias_sc, src_name, eq_pos)
        resolved_dom = resolve_writes_at(var_writes.get(src_key), eq_pos)
        var_writes.setdefault(dst_key, []).append((eq_pos, resolved_dom, False))

    local_func_bodies_nc: dict[str, str] = {}
    for fm in re.finditer(r"\bfunction(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(", skeleton):
        open_p = fm.end() - 1
        close_p = _find_matching_delim(skeleton, open_p, "(", ")")
        if close_p == -1:
            continue
        bpos = close_p + 1
        while bpos < n and skeleton[bpos] in " \t\r\n":
            bpos += 1
        if bpos < n and skeleton[bpos] == "{":
            close_b = _find_matching_delim(skeleton, bpos, "{", "}")
            if close_b != -1:
                local_func_bodies_nc[fm.group(1)] = no_comments[bpos : close_b + 1]

    def resolve_receiver_dom_id(recv_start_bound: int, recv_end: int) -> str | None:
        r_start = recv_start_bound
        r_end = recv_end
        while r_start < r_end and skeleton[r_start] in " \t\r\n":
            r_start += 1
        while r_end > r_start and skeleton[r_end - 1] in " \t\r\n":
            r_end -= 1
        if r_end <= r_start:
            return None

        if skeleton[r_end - 1] == ")":
            open_p = _backward_matching_paren(skeleton, r_end - 1)
            if open_p < r_start:
                return None
            k = open_p - 1
            while k >= r_start and skeleton[k] in " \t\r\n":
                k -= 1
            prev_word = ""
            if k >= r_start and (skeleton[k].isalnum() or skeleton[k] in "_$"):
                wm = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[r_start : k + 1])
                prev_word = wm.group(1) if wm else ""
            is_grouping = (
                k < r_start
                or not (skeleton[k].isalnum() or skeleton[k] in "_$")
                or prev_word in _JS_CONTROL_KEYWORDS
            )
            if is_grouping:
                return resolve_receiver_dom_id(open_p + 1, r_end - 1)

            callee_start = k
            while callee_start >= r_start:
                if skeleton[callee_start].isalnum() or skeleton[callee_start] in "_$.":
                    callee_start -= 1
                    continue
                if skeleton[callee_start] in " \t\r\n":
                    p = callee_start
                    while p >= r_start and skeleton[p] in " \t\r\n":
                        p -= 1
                    if p >= r_start and (
                        skeleton[p] == "."
                        or skeleton[callee_start + 1 : r_end].lstrip().startswith(".")
                    ):
                        callee_start = p
                        continue
                break
            callee_start += 1
            return _extract_direct_dom_lookup_id(
                no_comments[callee_start:r_end],
                skeleton[callee_start:r_end],
                id_wrappers,
            )

        id_m = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[r_start:r_end])
        if id_m is None:
            return None
        ident = id_m.group(1)
        id_start = r_start + id_m.start(1)
        prev = id_start - 1
        while prev >= r_start and skeleton[prev] in " \t\r\n":
            prev -= 1
        if prev < r_start or skeleton[prev] not in ".#":
            sc = scope_at(id_start)
            vkey = resolve_var_key(sc, ident, id_start)
            return resolve_writes_at(var_writes.get(vkey), id_start)

        if skeleton[prev] == ".":
            obj_end = prev
            if obj_end > r_start and skeleton[obj_end - 1] == "?":
                obj_end -= 1
            while obj_end > r_start and skeleton[obj_end - 1] in " \t\r\n":
                obj_end -= 1
            obj_m = re.search(r"([A-Za-z_$][\w$]*)$", skeleton[r_start:obj_end])
            if obj_m is not None:
                obj_start = r_start + obj_m.start(1)
                before_obj = obj_start - 1
                while before_obj >= r_start and skeleton[before_obj] in " \t\r\n":
                    before_obj -= 1
                if before_obj < r_start or skeleton[before_obj] not in ".#":
                    sc = scope_at(obj_start)
                    okey = resolve_var_key(sc, obj_m.group(1), obj_start)
                    return resolve_writes_at(
                        obj_prop_writes.get((okey[0], okey[1], ident)),
                        id_start,
                    )
        return None

    issues: list[str] = []
    prop_re = re.compile(r"(?P<dot>\?\.|\.)\s*(?P<prop>textContent|innerText|innerHTML|replaceChildren)\b")

    for m in prop_re.finditer(skeleton):
        dot = m.group("dot")
        prop = m.group("prop")
        after_ws = m.end()
        while after_ws < n and skeleton[after_ws] in " \t\r\n":
            after_ws += 1
        if after_ws >= n:
            continue

        rhs_start = -1
        rhs_end = -1
        if prop == "replaceChildren":
            if skeleton[after_ws] != "(":
                continue
        elif prop in {"textContent", "innerText"}:
            if dot != ".":
                continue
            is_plain_eq = skeleton[after_ws] == "=" and (
                after_ws + 1 >= n or skeleton[after_ws + 1] not in "=>"
            )
            is_plus_eq = skeleton.startswith("+=", after_ws)
            if not (is_plain_eq or is_plus_eq):
                continue
        else:
            if dot != ".":
                continue
            if not (
                skeleton[after_ws] == "="
                and (after_ws + 1 >= n or skeleton[after_ws + 1] not in "=>")
            ):
                continue
            rhs_start = after_ws + 1
            rhs_end = _scan_js_expr_end(skeleton, rhs_start, stop_at_comma=True)

        parent_id = resolve_receiver_dom_id(0, m.start("dot"))
        if parent_id is None or parent_id not in container_children:
            continue

        static_children = container_children[parent_id]
        if not static_children:
            continue

        if prop == "innerHTML":
            rhs_nc = no_comments[rhs_start:rhs_end]
            rhs_sk_s = skeleton[rhs_start:rhs_end].strip()
            candidate_markup = rhs_nc
            if _JS_IDENT_RE.fullmatch(rhs_sk_s):
                sc = scope_at(rhs_start)
                rkey = resolve_var_key(sc, rhs_sk_s, rhs_start)
                if rkey in var_text_pieces:
                    candidate_markup = rhs_nc + "\n" + "\n".join(var_text_pieces[rkey])
            else:
                call_m = re.match(r"^([A-Za-z_$][\w$]*)\s*\(", rhs_sk_s)
                if call_m is not None:
                    fn_name = call_m.group(1)
                    if fn_name in local_func_bodies_nc:
                        candidate_markup = rhs_nc + "\n" + local_func_bodies_nc[fn_name]
                    else:
                        sc = scope_at(rhs_start)
                        fn_key = resolve_var_key(sc, fn_name, rhs_start)
                        if fn_key in var_text_pieces:
                            candidate_markup = rhs_nc + "\n" + "\n".join(var_text_pieces[fn_key])

            destroyed = tuple(
                cid
                for cid in static_children
                if not _rhs_recreates_dom_id(candidate_markup, cid, no_comments)
            )
            if not destroyed:
                continue
        else:
            destroyed = static_children

        line_no = skeleton.count("\n", 0, m.start("dot")) + 1
        children_fmt = ", ".join(f"'#{cid}'" for cid in destroyed)
        issues.append(
            f"Destructive DOM container overwrite in '{target_file_display}' at line {line_no}: "
            f"assigning '.{prop}' on '#{parent_id}' destroys its static child element(s) "
            f"({children_fmt}); update those child elements directly instead."
        )

    return issues


# ---------------------------------------------------------------------------
# HTML Parser, Certificate & Structural Gate
# ---------------------------------------------------------------------------


@dataclass
class _ScriptTagRecord:
    src: str
    has_defer_or_module: bool
    in_body: bool
    followed_by_element: bool = False


class _HTMLDocumentAnalyzer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.has_doctype: bool = False
        self.dom_ids: list[str] = []
        self.label_for_ids: set[str] = set()
        self.form_controls: list[tuple[str, bool]] = []
        self.script_records: list[_ScriptTagRecord] = []
        self.style_refs: list[str] = []
        self.has_viewport: bool = False

        self.tag_stack: list[str] = []
        self.element_stack: list[tuple[str, str | None]] = []
        self.container_children: dict[str, list[str]] = {}
        self.live_region_ids: list[str] = []
        self.main_open_count: int = 0
        self.main_close_count: int = 0
        self.nested_main: bool = False
        self.h1_in_main: int = 0
        self.h1_outside_main: int = 0
        self.controls_outside_main: int = 0

        self._in_inline_js_script: bool = False
        self._inline_script_buf: list[str] = []
        self.has_nonempty_inline_script: bool = False

    def _apply_implied_end_tags(self, next_tag: str) -> None:
        if next_tag in _P_IMPLIED_CLOSE_TAGS:
            for idx in range(len(self.element_stack) - 1, -1, -1):
                st_tag = self.element_stack[idx][0]
                if st_tag == "p":
                    del self.element_stack[idx:]
                    break
                if st_tag in _P_SCOPE_BOUNDARIES:
                    break
        if next_tag == "li":
            for idx in range(len(self.element_stack) - 1, -1, -1):
                st_tag = self.element_stack[idx][0]
                if st_tag == "li":
                    del self.element_stack[idx:]
                    break
                if st_tag in {"ul", "ol", "menu", "template"}:
                    break
        elif next_tag in {"dt", "dd"}:
            for idx in range(len(self.element_stack) - 1, -1, -1):
                st_tag = self.element_stack[idx][0]
                if st_tag in {"dt", "dd"}:
                    del self.element_stack[idx:]
                    break
                if st_tag in {"dl", "template"}:
                    break
        elif next_tag == "option":
            if self.element_stack and self.element_stack[-1][0] == "option":
                self.element_stack.pop()
        elif next_tag == "optgroup":
            if self.element_stack and self.element_stack[-1][0] == "option":
                self.element_stack.pop()
            if self.element_stack and self.element_stack[-1][0] == "optgroup":
                self.element_stack.pop()
        elif next_tag == "tr":
            for idx in range(len(self.element_stack) - 1, -1, -1):
                st_tag = self.element_stack[idx][0]
                if st_tag == "tr":
                    del self.element_stack[idx:]
                    break
                if st_tag in {"table", "thead", "tbody", "tfoot", "template"}:
                    break
        elif next_tag in {"td", "th"}:
            for idx in range(len(self.element_stack) - 1, -1, -1):
                st_tag = self.element_stack[idx][0]
                if st_tag in {"td", "th"}:
                    del self.element_stack[idx:]
                    break
                if st_tag in {"tr", "table", "thead", "tbody", "tfoot", "template"}:
                    break

    def handle_decl(self, decl: str) -> None:
        if decl.strip().casefold().startswith("doctype html"):
            self.has_doctype = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.casefold()
        self._apply_implied_end_tags(t)
        attr_map: dict[str, str | None] = {}
        for k, v in attrs:
            attr_map.setdefault(k.casefold(), v)

        if t != "script":
            for rec in self.script_records:
                rec.followed_by_element = True

        elem_id = (attr_map.get("id") or "").strip()
        if elem_id:
            self.dom_ids.append(elem_id)
            aria_live = (attr_map.get("aria-live") or "").strip().casefold()
            role_val = (attr_map.get("role") or "").strip().casefold()
            if (aria_live in {"polite", "assertive"} or role_val in {"status", "alert"}) and elem_id not in self.live_region_ids:
                self.live_region_ids.append(elem_id)
            for _, anc_id in self.element_stack:
                if anc_id and anc_id != elem_id:
                    children = self.container_children.setdefault(anc_id, [])
                    if elem_id not in children:
                        children.append(elem_id)

        in_main = "main" in self.tag_stack
        in_label = "label" in self.tag_stack
        in_body = "body" in self.tag_stack

        if t == "main":
            self.main_open_count += 1
            if in_main:
                self.nested_main = True

        if t == "h1":
            if in_main:
                self.h1_in_main += 1
            else:
                self.h1_outside_main += 1

        if t == "meta":
            name_val = (attr_map.get("name") or "").strip().casefold()
            content_val = re.sub(r"\s+", "", (attr_map.get("content") or "").casefold())
            if name_val == "viewport" and "width=device-width" in content_val:
                self.has_viewport = True

        if t == "label":
            for_val = (attr_map.get("for") or "").strip()
            if for_val:
                self.label_for_ids.add(for_val)

        if t in _INTERACTIVE_HTML_TAGS:
            input_type = (attr_map.get("type") or "text").strip().casefold() if t == "input" else ""
            if not (t == "input" and input_type == "hidden"):
                if not in_main:
                    self.controls_outside_main += 1
            if t in {"select", "textarea"} or (t == "input" and input_type not in _EXCLUDED_INPUT_TYPES):
                if elem_id:
                    self.form_controls.append((elem_id, in_label))

        if t == "link":
            rel_tokens = (attr_map.get("rel") or "").casefold().split()
            href = (attr_map.get("href") or "").strip()
            if "stylesheet" in rel_tokens and href:
                self.style_refs.append(href)

        if t == "script":
            src = (attr_map.get("src") or "").strip()
            script_type = (attr_map.get("type") or "").strip().casefold()
            has_defer_or_mod = ("defer" in attr_map) or (script_type == "module")
            if src:
                self.script_records.append(
                    _ScriptTagRecord(
                        src=src,
                        has_defer_or_module=has_defer_or_mod,
                        in_body=in_body,
                    )
                )
            elif script_type in _JS_SCRIPT_MIME_TYPES:
                self._in_inline_js_script = True
                self._inline_script_buf.clear()

        if t not in _VOID_HTML_TAGS:
            self.tag_stack.append(t)
            self.element_stack.append((t, elem_id or None))

    def handle_endtag(self, tag: str) -> None:
        t = tag.casefold()
        if t == "main":
            self.main_close_count += 1
        if t == "script" and self._in_inline_js_script:
            if "".join(self._inline_script_buf).strip():
                self.has_nonempty_inline_script = True
            self._in_inline_js_script = False
            self._inline_script_buf.clear()

        if t not in _VOID_HTML_TAGS:
            for idx in range(len(self.tag_stack) - 1, -1, -1):
                if self.tag_stack[idx] == t:
                    del self.tag_stack[idx:]
                    break
            for idx in range(len(self.element_stack) - 1, -1, -1):
                if self.element_stack[idx][0] == t:
                    del self.element_stack[idx:]
                    break

    def handle_data(self, data: str) -> None:
        if self._in_inline_js_script:
            self._inline_script_buf.append(data)


def _analyze_html(rel_path: str, text: str) -> tuple[ArtifactCertificate, _HTMLDocumentAnalyzer]:
    analyzer = _HTMLDocumentAnalyzer()
    analyzer.feed(text)
    analyzer.close()

    unlabeled = [
        ctrl_id
        for ctrl_id, in_label in analyzer.form_controls
        if not in_label and ctrl_id not in analyzer.label_for_ids
    ]
    balanced_single_main = (
        analyzer.main_open_count == 1
        and analyzer.main_close_count == 1
        and not analyzer.nested_main
    )
    has_main = (
        balanced_single_main
        and analyzer.h1_in_main >= 1
        and analyzer.h1_outside_main == 0
        and analyzer.controls_outside_main == 0
    )
    script_refs = tuple((r.src, r.has_defer_or_module) for r in analyzer.script_records)

    cert = ArtifactCertificate(
        path=rel_path,
        language="html",
        dom_ids=_dedupe(analyzer.dom_ids),
        unlabeled_inputs=_dedupe(unlabeled),
        script_refs=script_refs,
        style_refs=_dedupe(analyzer.style_refs),
        has_main=has_main,
        has_viewport=analyzer.has_viewport,
    )
    return cert, analyzer


def _check_html_layer1(text: str, analyzer: _HTMLDocumentAnalyzer) -> list[str]:
    issues: list[str] = []
    if analyzer.has_nonempty_inline_script:
        issues.append(
            "Inline <script> blocks are not permitted; move JavaScript into an external .js file."
        )

    for form_m in re.finditer(r"<form\b([^>]*)>(.*?)</form\s*>", text, re.IGNORECASE | re.DOTALL):
        f_attrs = form_m.group(1) or ""
        if re.search(r"\bnovalidate\b", f_attrs, re.IGNORECASE):
            continue
        f_body = form_m.group(2) or ""
        for inp_m in re.finditer(r"<input\b([^>]*)>", f_body, re.IGNORECASE):
            i_attrs = inp_m.group(1) or ""
            if re.search(r"\btype\s*=\s*['\"]?number\b", i_attrs, re.IGNORECASE) and not re.search(
                r"\bstep\s*=", i_attrs, re.IGNORECASE
            ):
                issues.append(
                    "HTML <input type=\"number\"> inside <form> without 'step' attribute defaults to step=1 "
                    "and silently blocks decimal values on form submit; add step=\"0.01\" or step=\"any\" "
                    "(or add 'novalidate' on <form>)."
                )
                break

    if analyzer.main_open_count != analyzer.main_close_count or analyzer.nested_main:
        issues.append(
            "Unbalanced or nested <main> element in HTML; ensure exactly one balanced <main>...</main>."
        )
    elif analyzer.main_open_count > 1:
        issues.append("Multiple <main> elements found; a document must have at most one <main> landmark.")

    has_h1 = (analyzer.h1_in_main + analyzer.h1_outside_main) > 0
    if has_h1:
        if not analyzer.has_doctype and not re.match(r"^\s*<!doctype\s+html\b", text, re.IGNORECASE):
            issues.append("Missing '<!DOCTYPE html>' declaration in HTML document.")
        if not analyzer.has_viewport:
            issues.append(
                "Missing responsive '<meta name=\"viewport\" content=\"width=device-width, ...\">' tag."
            )

    for rec in analyzer.script_records:
        at_end_of_body = rec.in_body and not rec.followed_by_element
        if not rec.has_defer_or_module and not at_end_of_body:
            issues.append(
                f"External script '<script src=\"{rec.src}\">' lacks 'defer' (and is neither "
                "type='module' nor placed at the end of <body>)."
            )

    seen_ids: set[str] = set()
    dup_ids: list[str] = []
    for elem_id in analyzer.dom_ids:
        if elem_id in seen_ids:
            if elem_id not in dup_ids:
                dup_ids.append(elem_id)
        else:
            seen_ids.add(elem_id)
    if dup_ids:
        dup_list = ", ".join(f"'{d}'" for d in dup_ids)
        issues.append(
            f"Duplicate HTML id attribute(s) {dup_list}: every element id in an HTML document "
            "must be unique so document.getElementById(...) targets the intended element."
        )

    for live_id in analyzer.live_region_ids:
        wrapped = analyzer.container_children.get(live_id)
        if wrapped:
            children_fmt = ", ".join(f"'#{cid}'" for cid in wrapped)
            issues.append(
                f"HTML live-region '#{live_id}' (aria-live/status) wraps static child #id element(s) "
                f"({children_fmt}); make '#{live_id}' a standalone message element and place child #id "
                f"elements in a separate sibling container so updating '#{live_id}.textContent' does not destroy them."
            )

    return issues


def _resolve_html_asset_path(html_norm: str, raw_ref: str) -> str | None:
    cleaned = raw_ref.split("#", 1)[0].split("?", 1)[0].strip().replace("\\", "/")
    if not cleaned or cleaned.startswith(
        ("http://", "https://", "//", "data:", "javascript:", "mailto:")
    ):
        return None
    if cleaned.startswith("/"):
        normalized = posixpath.normpath(cleaned.lstrip("/"))
    else:
        html_dir = posixpath.dirname(html_norm)
        joined = f"{html_dir}/{cleaned}" if html_dir else cleaned
        normalized = posixpath.normpath(joined)
    if normalized in {"", "."} or normalized.startswith("../"):
        return None
    return normalized


def _html_relative_display_path(html_norm: str, asset_norm: str) -> str:
    html_dir = posixpath.dirname(html_norm)
    if not html_dir:
        return asset_norm
    return posixpath.relpath(asset_norm, html_dir)


def _extract_destructured_object_keys(obj_pattern: str) -> set[str]:
    trimmed = obj_pattern.strip()
    if not (trimmed.startswith("{") and trimmed.endswith("}")):
        return set()
    keys: set[str] = set()
    for raw_part in _split_top_level(trimmed[1:-1], ","):
        item = raw_part.strip()
        if not item or item.startswith("..."):
            continue
        eq_lhs, _ = _split_js_declarator_clause(item)
        prop_key = _split_top_level(eq_lhs.strip(), ":")[0].strip()
        if _JS_IDENT_RE.fullmatch(prop_key):
            keys.add(prop_key)
    return keys


def _js_skeleton_references_namespace(down_skeleton: str, ns: str) -> bool:
    esc = re.escape(ns)
    if re.search(rf"\b(?:globalThis|window)\s*(?:\?\.|\.)\s*{esc}\b", down_skeleton):
        return True
    for _, _, _, lhs, rhs in _iter_js_declarators(down_skeleton):
        lhs_s = lhs.strip()
        rhs_s = rhs.strip() if rhs is not None else ""
        if (
            lhs_s.startswith("{")
            and lhs_s.endswith("}")
            and re.search(r"\b(?:globalThis|window)\b(?!\s*(?:\?\.|\.))", rhs_s)
            and ns in _extract_destructured_object_keys(lhs_s)
        ):
            return True
    if ns in _collect_js_local_declarations(down_skeleton):
        return False
    for m in re.finditer(rf"(?<![.\w$#]){esc}\s*(?:\?\.|\.)\s*[A-Za-z_$]", down_skeleton):
        k = m.start() - 1
        while k >= 0 and down_skeleton[k] in " \t\r\n":
            k -= 1
        if k >= 0 and down_skeleton[k] == "." and not (
            k >= 2 and down_skeleton[k - 2 : k + 1] == "..."
        ):
            continue
        return True
    return False


def _check_html_cross_file_links(
    norm_files: Mapping[str, bytes],
    target_norm: str,
    target_file_display: str,
    analyzer: _HTMLDocumentAnalyzer,
) -> list[str]:
    css_files = [
        p for p in norm_files if p != target_norm and PurePosixPath(p).suffix.casefold() == ".css"
    ]
    js_files = [
        p
        for p in norm_files
        if p != target_norm and PurePosixPath(p).suffix.casefold() in _JS_SUFFIXES
    ]
    if not css_files and not js_files:
        return []

    issues: list[str] = []

    linked_css: set[str] = set()
    for raw_href in analyzer.style_refs:
        resolved = _resolve_html_asset_path(target_norm, raw_href)
        if resolved is not None:
            linked_css.add(resolved)

    for css_path in css_files:
        if css_path not in linked_css:
            rel_css = _html_relative_display_path(target_norm, css_path)
            issues.append(
                f"HTML entry '{target_file_display}' is missing "
                f"<link rel=\"stylesheet\" href=\"{rel_css}\">."
            )

    loaded_js_order: dict[str, int] = {}
    loaded_js_list: list[str] = []
    for idx, rec in enumerate(analyzer.script_records):
        resolved = _resolve_html_asset_path(target_norm, rec.src)
        if resolved is not None and resolved not in loaded_js_order:
            loaded_js_order[resolved] = idx
            if resolved in norm_files and PurePosixPath(resolved).suffix.casefold() in _JS_SUFFIXES:
                loaded_js_list.append(resolved)

    for js_path in js_files:
        if js_path not in loaded_js_order:
            rel_js = _html_relative_display_path(target_norm, js_path)
            issues.append(
                f"HTML entry '{target_file_display}' is missing "
                f"<script defer src=\"{rel_js}\"></script>."
            )

    if len(loaded_js_list) >= 2:
        js_certs: dict[str, ArtifactCertificate] = {}
        js_skeletons: dict[str, str] = {}
        for jp in loaded_js_list:
            raw_js = norm_files[jp]
            js_certs[jp] = extract_artifact_certificate(jp, raw_js)
            js_text = raw_js.decode("utf-8", errors="replace").lstrip("\ufeff")
            _, js_skeletons[jp] = _scrub_javascript(js_text)

        for down_path in loaded_js_list:
            for up_path in loaded_js_list:
                if up_path == down_path:
                    continue
                if loaded_js_order[down_path] >= loaded_js_order[up_path]:
                    continue
                for ns in js_certs[up_path].namespaces:
                    if ns in js_certs[down_path].namespaces:
                        continue
                    has_ns_exports = any(
                        exp.startswith(f"{ns}.") for exp in js_certs[up_path].exports
                    )
                    refs_ns = _js_skeleton_references_namespace(js_skeletons[down_path], ns)
                    if not refs_ns and has_ns_exports:
                        if ns not in _collect_js_local_declarations(js_skeletons[down_path]):
                            for _, _, _, lhs, rhs in _iter_js_declarators(
                                js_skeletons[down_path]
                            ):
                                lhs_s = lhs.strip()
                                rhs_s = rhs.strip() if rhs is not None else ""
                                if (
                                    lhs_s.startswith("{")
                                    and lhs_s.endswith("}")
                                    and re.fullmatch(
                                        rf"[\s()]*{re.escape(ns)}(?:\s*(?:\|\||\?\?)\s*\{{\s*\}})?[\s()]*",
                                        rhs_s,
                                    )
                                ):
                                    refs_ns = True
                                    break
                    if not has_ns_exports and not refs_ns:
                        continue
                    if refs_ns:
                        up_disp = _html_relative_display_path(target_norm, up_path)
                        down_disp = _html_relative_display_path(target_norm, down_path)
                        issues.append(
                            f"Script load order error in '{target_file_display}': "
                            f"'{down_disp}' references '{ns}' from '{up_disp}', so "
                            f"<script defer src=\"{up_disp}\"> must appear before "
                            f"<script defer src=\"{down_disp}\">."
                        )

    return list(_dedupe(issues))


# ---------------------------------------------------------------------------
# CSS Rule / Selector Parser & Linker
# ---------------------------------------------------------------------------


def _scrub_css_preserve_structure(css: str) -> str:
    """Strip CSS comments and blank string/url() interiors while keeping `{`, `}`, `;`, `:`, etc."""
    out: list[str] = []
    n = len(css)
    i = 0
    while i < n:
        ch = css[i]
        if ch == "/" and i + 1 < n and css[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n:
                if css[i] == "*" and i + 1 < n and css[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if css[i] == "\n" else " ")
                i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(quote)
            i += 1
            while i < n:
                c = css[i]
                if c == "\\":
                    out.append("  " if i + 1 < n else " ")
                    i += 2
                    continue
                if c == quote:
                    out.append(quote)
                    i += 1
                    break
                out.append("\n" if c == "\n" else " ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _iter_css_rules(scrubbed_css: str) -> Iterator[tuple[str, str]]:
    """Yield `(selector_prelude, declaration_block)` pairs outside `@keyframes`/`@font-face`."""
    n = len(scrubbed_css)
    pos = 0
    while pos < n:
        brace_idx = scrubbed_css.find("{", pos)
        if brace_idx == -1:
            break
        # Skip stray top-level `@import ...;` statements before `{`.
        semi_idx = scrubbed_css.find(";", pos, brace_idx)
        while semi_idx != -1:
            pos = semi_idx + 1
            semi_idx = scrubbed_css.find(";", pos, brace_idx)

        prelude = scrubbed_css[pos:brace_idx].strip()
        close_idx = _find_matching_delim(scrubbed_css, brace_idx, "{", "}")
        if close_idx == -1:
            break
        body = scrubbed_css[brace_idx + 1 : close_idx]
        pos = close_idx + 1

        if not prelude:
            continue
        if prelude.startswith("@"):
            at_kw = prelude.split(None, 1)[0].split("(", 1)[0].casefold()
            if at_kw in _CSS_NESTED_RULE_AT_KEYWORDS:
                yield from _iter_css_rules(body)
            continue

        yield prelude, body


def _selector_targets_main(selector_prelude: str) -> bool:
    for raw_sel in _split_top_level(selector_prelude, ","):
        sel = raw_sel.strip()
        if not sel:
            continue
        # Take the final subject compound selector after descendant/child/sibling combinators.
        parts = re.split(r"[\s>+~]+", sel)
        subject = parts[-1].strip() if parts else ""
        if re.match(r"^main(?=$|[.#:\[])", subject, re.IGNORECASE):
            return True
    return False


def _extract_css_selector_ids(selector_prelude: str) -> list[str]:
    # Blank attribute selectors `[href="#foo"]` so attribute values are not mistaken for `#id`.
    without_attrs = re.sub(r"\[[^\]]*\]", " ", selector_prelude)
    return [
        m.group(1)
        for m in re.finditer(r"#([\w-]+)(?=$|[\s,{:>+\~.\[\)])", without_attrs)
    ]


def _selector_targets_universal(selector_prelude: str) -> bool:
    for raw_sel in _split_top_level(selector_prelude, ","):
        if raw_sel.strip() == "*":
            return True
    return False


def _selector_targets_root_element(selector_prelude: str) -> bool:
    for raw_sel in _split_top_level(selector_prelude, ","):
        sel = raw_sel.strip().casefold()
        if sel in {"html", ":root"}:
            return True
    return False


_CSS_BORDER_PROP_RE = re.compile(
    r"^border(?:-(?:top|right|bottom|left|inline|block|inline-start|inline-end|block-start|block-end))?(?:-(?:color|width|style))?$"
)
_CSS_OUTLINE_NONE_RE = re.compile(
    r"(?:^|;)\s*outline\s*:\s*(?:none|0(?:px|rem|em|%)?)\b",
    re.IGNORECASE,
)
_CSS_PADDING_ZERO_RE = re.compile(
    r"(?:^|;)\s*padding\s*:\s*(?:0(?:px|rem|em|%)?\s*){1,4}(?:!important\s*)?(?:;|\Z)",
    re.IGNORECASE,
)
_CSS_BORDER_NONE_RE = re.compile(
    r"(?:^|;)\s*border\s*:\s*(?:none|0(?:px|rem|em|%)?)\b",
    re.IGNORECASE,
)


def _selector_strips_interactive_outline(selector_prelude: str) -> bool:
    for raw_sel in _split_top_level(selector_prelude, ","):
        sel_no_attrs = re.sub(r"\[[^\]]*\]", "", raw_sel).strip()
        if not sel_no_attrs:
            continue
        if re.search(r":focus(?:-visible|-within)?\b", sel_no_attrs, re.IGNORECASE):
            continue
        parts = re.split(r"[\s>+~]+", sel_no_attrs)
        subject = parts[-1].strip() if parts else ""
        if "::" in subject or ":disabled" in subject.casefold():
            continue
        if re.match(r"^(?:button|input|select|\*)(?=$|[.#:])", subject, re.IGNORECASE):
            return True
    return False


def _selector_has_focus_pseudo(selector_prelude: str) -> bool:
    for raw_sel in _split_top_level(selector_prelude, ","):
        sel_no_attrs = re.sub(r"\[[^\]]*\]", "", raw_sel).strip()
        if not sel_no_attrs:
            continue
        stripped_not = re.sub(r":not\([^)]*\)", "", sel_no_attrs, flags=re.IGNORECASE)
        if re.search(r":focus(?:-visible)?\b", stripped_not, re.IGNORECASE):
            return True
    return False


def _css_decls_have_focus_indicator(decls: str) -> bool:
    for raw_decl in decls.split(";"):
        prop, sep, val = raw_decl.partition(":")
        if not sep:
            continue
        prop_l = prop.strip().casefold()
        val_clean = re.sub(r"!important\b", "", val, flags=re.IGNORECASE).strip().casefold()
        if not val_clean:
            continue
        if prop_l in {"outline", "outline-width", "outline-style", "outline-color"}:
            if not re.match(r"^(?:none|0(?:px|rem|em|%)?\b)", val_clean):
                return True
        elif prop_l == "box-shadow":
            if val_clean != "none" and not re.fullmatch(
                r"(?:0(?:px|rem|em|%)?\s*)+",
                val_clean,
            ):
                return True
        elif _CSS_BORDER_PROP_RE.fullmatch(prop_l):
            if not re.match(r"^(?:none|0(?:px|rem|em|%)?\b|transparent$)", val_clean):
                return True
    return False


def _selector_targets_button(selector_prelude: str) -> bool:
    for raw_sel in _split_top_level(selector_prelude, ","):
        sel_no_attrs = re.sub(r"\[[^\]]*\]", "", raw_sel).strip()
        if not sel_no_attrs:
            continue
        parts = re.split(r"[\s>+~]+", sel_no_attrs)
        subject = parts[-1].strip() if parts else ""
        if "::" in subject or ":disabled" in subject.casefold():
            continue
        if subject.casefold() == "button":
            return True
    return False


def _css_decls_set_visible_padding(decls: str) -> bool:
    for raw_decl in decls.split(";"):
        prop, sep, val = raw_decl.partition(":")
        if not sep:
            continue
        prop_l = prop.strip().casefold()
        val_clean = re.sub(r"!important\b", "", val, flags=re.IGNORECASE).strip().casefold()
        if prop_l == "padding" and val_clean:
            if not re.fullmatch(r"(?:0(?:px|rem|em|%)?\s*){1,4}", val_clean):
                return True
    return False


def _css_decls_set_visible_border(decls: str) -> bool:
    for raw_decl in decls.split(";"):
        prop, sep, val = raw_decl.partition(":")
        if not sep:
            continue
        prop_l = prop.strip().casefold()
        val_clean = re.sub(r"!important\b", "", val, flags=re.IGNORECASE).strip().casefold()
        if prop_l == "border" and val_clean:
            if not re.match(r"^(?:none|0(?:px|rem|em|%)?\b|transparent$)", val_clean):
                return True
    return False


def _check_css_layer1(css_text: str, target_file_display: str) -> list[str]:
    issues: list[str] = []
    scrubbed = _scrub_css_preserve_structure(css_text)
    rules = list(_iter_css_rules(scrubbed))

    strips_outline = any(
        _selector_strips_interactive_outline(prelude) and bool(_CSS_OUTLINE_NONE_RE.search(decls))
        for prelude, decls in rules
    )
    if strips_outline:
        has_focus_indicator = any(
            _selector_has_focus_pseudo(prelude) and _css_decls_have_focus_indicator(decls)
            for prelude, decls in rules
        )
        if not has_focus_indicator:
            issues.append(
                f"Accessibility/layout defect in '{target_file_display}': removing 'outline: none' "
                "on interactive controls without a ':focus-visible' indicator breaks keyboard focus visibility."
            )

    button_collapsed = False
    for prelude, decls in rules:
        if not _selector_targets_button(prelude):
            continue
        has_zero_padding = bool(_CSS_PADDING_ZERO_RE.search(decls))
        has_none_border = bool(_CSS_BORDER_NONE_RE.search(decls))
        if has_zero_padding and has_none_border:
            button_collapsed = True
        elif button_collapsed and any(
            s.strip().casefold() == "button" for s in _split_top_level(prelude, ",")
        ):
            if _css_decls_set_visible_padding(decls) or _css_decls_set_visible_border(decls):
                button_collapsed = False

    if button_collapsed:
        issues.append(
            f"Collapsed control styling in '{target_file_display}': setting both 'padding: 0' "
            "and 'border: none' on 'button' collapses interactive click targets; give buttons "
            "visible padding and border."
        )

    return issues


def _check_css_cross_file_links(
    css_text: str,
    target_file_display: str,
    html_info: tuple[str, tuple[str, ...]] | None = None,
    dynamic_js_ids: set[str] | None = None,
) -> list[str]:
    del html_info, dynamic_js_ids  # Unknown CSS `#id` selectors are deferred to Layer 5 geometry checks.
    issues: list[str] = []
    scrubbed = _scrub_css_preserve_structure(css_text)
    rules = list(_iter_css_rules(scrubbed))

    border_box_re = re.compile(
        r"(?:^|;)\s*(?:-webkit-|-moz-)?box-sizing\s*:\s*border-box\b",
        re.IGNORECASE,
    )
    inherit_box_re = re.compile(
        r"(?:^|;)\s*(?:-webkit-|-moz-)?box-sizing\s*:\s*inherit\b",
        re.IGNORECASE,
    )

    universal_border_box = False
    universal_inherit_box = False
    root_border_box = False
    main_border_box = False
    main_has_max_width = False
    main_has_padding = False

    for prelude, decls in rules:
        is_border_box = bool(border_box_re.search(decls))
        if _selector_targets_universal(prelude):
            if is_border_box:
                universal_border_box = True
            elif inherit_box_re.search(decls):
                universal_inherit_box = True
        if is_border_box and _selector_targets_root_element(prelude):
            root_border_box = True
        if _selector_targets_main(prelude):
            if is_border_box:
                main_border_box = True
            mw = bool(re.search(r"(?:^|;)\s*max-width\s*:", decls, re.IGNORECASE))
            pad = bool(
                re.search(
                    r"(?:^|;)\s*padding(?:-(?:left|right|inline|inline-start|inline-end))?\s*:",
                    decls,
                    re.IGNORECASE,
                )
            )
            if mw:
                main_has_max_width = True
            if pad:
                main_has_padding = True

    has_border_box = (
        universal_border_box
        or main_border_box
        or (root_border_box and universal_inherit_box)
    )

    if main_has_max_width and main_has_padding and not has_border_box:
        issues.append(
            f"CSS 'main' rule in '{target_file_display}' sets both 'max-width' and 'padding' "
            "without 'box-sizing: border-box' on '*' or 'main'."
        )

    return issues


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def extract_artifact_certificate(rel_path: str, content: bytes) -> ArtifactCertificate:
    """Extract a deterministic static interface, purity, and DOM certificate from `content`."""
    suffix = Path(rel_path).suffix.casefold()
    if suffix == ".css":
        return ArtifactCertificate(path=rel_path, language="css")

    text = content.decode("utf-8", errors="replace").lstrip("\ufeff")
    if suffix == ".py":
        return _extract_python_certificate(rel_path, text)
    if suffix in _JS_SUFFIXES:
        return _extract_js_certificate(rel_path, text)
    if suffix in _HTML_SUFFIXES:
        cert, _ = _analyze_html(rel_path, text)
        return cert

    lang = suffix.lstrip(".") or "unknown"
    return ArtifactCertificate(path=rel_path, language=lang)


def format_certificate_summary(cert: ArtifactCertificate) -> str:
    """Format a compact (`<= 800` chars) human/LLM-readable certificate summary."""
    header = f"[{cert.path}] ({cert.language})"
    priority_lines: list[str] = []
    detail_lines: list[str] = []

    if cert.namespaces:
        ns_text = ", ".join(cert.namespaces)
        priority_lines.append(
            f"  namespaces: {ns_text} (use globalThis.<Name> directly; do NOT shadow/redefine)"
        )

    if cert.pure_functions:
        pf_text = ", ".join(cert.pure_functions)
        pf_line = f"  pure_functions: {pf_text} ({_PURE_NOTE})"
        if len(pf_line) > 260:
            budget = max(20, 260 - len(f"  pure_functions: ... ({_PURE_NOTE})"))
            pf_line = f"  pure_functions: {pf_text[:budget].rstrip(', ')}... ({_PURE_NOTE})"
        priority_lines.append(pf_line)

    if cert.exports:
        formatted_exports = [
            f"{name}{cert.signatures[name]}" if name in cert.signatures else name
            for name in cert.exports
        ]
        detail_lines.append(f"  exports: {', '.join(formatted_exports)}")

    if cert.language == "html":
        detail_lines.append(
            f"  layout: has_main={cert.has_main}, has_viewport={cert.has_viewport}"
        )
    if cert.dom_ids:
        detail_lines.append(f"  dom_ids: {', '.join(cert.dom_ids)}")
    if cert.unlabeled_inputs:
        detail_lines.append(f"  unlabeled_inputs: {', '.join(cert.unlabeled_inputs)}")
    if cert.script_refs:
        scripts = ", ".join(
            f"{src} ({'defer/module' if deferred else 'sync'})"
            for src, deferred in cert.script_refs
        )
        detail_lines.append(f"  script_load_order: {scripts}")
    if cert.style_refs:
        detail_lines.append(f"  stylesheets: {', '.join(cert.style_refs)}")

    ordered_lines = [header, *priority_lines, *detail_lines]
    full = "\n".join(ordered_lines)
    if len(full) <= _MAX_SUMMARY_CHARS:
        return full

    kept: list[str] = [header]
    used = len(header)
    for line in (*priority_lines, *detail_lines):
        remaining = _MAX_SUMMARY_CHARS - used - 1
        if remaining <= 4:
            break
        if len(line) <= remaining:
            kept.append(line)
            used += 1 + len(line)
        else:
            kept.append(f"{line[: remaining - 3].rstrip()}...")
            break
    return "\n".join(kept)[:_MAX_SUMMARY_CHARS]


def _collect_workspace_html_info(
    norm_files: Mapping[str, bytes],
) -> tuple[str, tuple[str, ...]] | None:
    html_paths = [
        p for p in norm_files if PurePosixPath(p).suffix.casefold() in _HTML_SUFFIXES
    ]
    if not html_paths:
        return None
    # Prefer `index.html` as primary label when present; union DOM IDs across HTML files.
    html_paths.sort(key=lambda p: (0 if PurePosixPath(p).name.casefold() == "index.html" else 1, p))
    all_ids: list[str] = []
    for hp in html_paths:
        cert = extract_artifact_certificate(hp, norm_files[hp])
        all_ids.extend(cert.dom_ids)
    return html_paths[0], _dedupe(all_ids)


def _collect_workspace_html_container_children(
    norm_files: Mapping[str, bytes],
) -> dict[str, tuple[str, ...]]:
    html_paths = [
        p for p in norm_files if PurePosixPath(p).suffix.casefold() in _HTML_SUFFIXES
    ]
    if not html_paths:
        return {}
    html_paths.sort(key=lambda p: (0 if PurePosixPath(p).name.casefold() == "index.html" else 1, p))
    merged: dict[str, list[str]] = {}
    for hp in html_paths:
        html_text = norm_files[hp].decode("utf-8", errors="replace").lstrip("\ufeff")
        _, analyzer = _analyze_html(hp, html_text)
        for parent_id, child_ids in analyzer.container_children.items():
            if not child_ids:
                continue
            dest = merged.setdefault(parent_id, [])
            for cid in child_ids:
                if cid not in dest:
                    dest.append(cid)
    return {pid: tuple(cids) for pid, cids in merged.items() if cids}


def _collect_workspace_dynamic_js_ids(norm_files: Mapping[str, bytes]) -> set[str]:
    dyn: set[str] = set()
    for path, raw in norm_files.items():
        if PurePosixPath(path).suffix.casefold() in _JS_SUFFIXES:
            text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
            nc, _ = _scrub_javascript(text)
            dyn.update(_extract_js_dynamic_dom_ids(nc))
    return dyn


_NODE_BUILTIN_MODULES_SET = frozenset({
    "assert", "assert/strict", "async_hooks", "buffer", "child_process", "cluster",
    "console", "constants", "crypto", "dgram", "diagnostics_channel", "dns",
    "dns/promises", "domain", "events", "fs", "fs/promises", "http", "http2",
    "https", "inspector", "inspector/promises", "module", "net", "os", "path",
    "path/posix", "path/win32", "perf_hooks", "process", "punycode", "querystring",
    "readline", "readline/promises", "repl", "stream", "stream/consumers",
    "stream/promises", "stream/web", "string_decoder", "sys", "timers",
    "timers/promises", "tls", "trace_events", "tty", "url", "util", "util/types",
    "v8", "vm", "wasi", "worker_threads", "zlib",
})


def _check_js_external_requires(no_comments: str, norm_files: Mapping[str, bytes]) -> list[str]:
    if "package.json" in norm_files:
        return []
    issues: list[str] = []
    for m in re.finditer(r"(?<![.\w$])\brequire\s*\(\s*(['\"`])([^'\"`\r\n]+)\1\s*\)", no_comments):
        spec = m.group(2)
        if m.group(1) == "`" and "${" in spec:
            continue
        if spec.startswith((".", "/", "node:")) or spec in _NODE_BUILTIN_MODULES_SET:
            continue
        issues.append(
            f"External npm package '{spec}' is unavailable (do NOT call require('{spec}'); standard JS globals like Map, Set, JSON, Math, Promise are already built-in without require, and built-in Node modules use 'node:fs', 'node:path', etc.)."
        )
    return list(_dedupe(issues))


def verify_compositional_links(
    files: Mapping[str, bytes],
    target_file: str,
) -> tuple[LayerVerdict, LayerVerdict]:
    """Run deterministic Layer 1 (syntax/structural) and Layer 2 (compositional linker) checks."""
    norm_files: dict[str, bytes] = {_norm_path(k): v for k, v in files.items()}
    target_norm = _norm_path(target_file)

    if target_norm not in norm_files:
        l1 = LayerVerdict(
            layer="layer1_syntax",
            passed=False,
            issues=(f"Target file '{target_file}' is missing from files.",),
            target_file=target_file,
        )
        l2 = LayerVerdict(layer="layer2_linker", passed=True, issues=(), target_file=target_file)
        return l1, l2

    raw_bytes = norm_files[target_norm]
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        l1 = LayerVerdict(
            layer="layer1_syntax",
            passed=False,
            issues=(f"File '{target_file}' is not valid UTF-8: {exc}",),
            target_file=target_file,
        )
        l2 = LayerVerdict(layer="layer2_linker", passed=True, issues=(), target_file=target_file)
        return l1, l2

    text = decoded.lstrip("\ufeff")
    if not text.strip():
        l1 = LayerVerdict(
            layer="layer1_syntax",
            passed=False,
            issues=(f"File '{target_file}' is empty.",),
            target_file=target_file,
        )
        l2 = LayerVerdict(layer="layer2_linker", passed=True, issues=(), target_file=target_file)
        return l1, l2

    if _looks_like_unified_diff(text):
        l1 = LayerVerdict(
            layer="layer1_syntax",
            passed=False,
            issues=(
                f"File '{target_file}' contains a unified diff patch instead of complete source.",
            ),
            target_file=target_file,
        )
        l2 = LayerVerdict(layer="layer2_linker", passed=True, issues=(), target_file=target_file)
        return l1, l2

    suffix = PurePosixPath(target_norm).suffix.casefold()
    l1_issues: list[str] = []
    l2_issues: list[str] = []

    syntax_err = check_syntax(target_norm, text, workspace_root=None)
    if syntax_err is not None:
        if suffix in _JS_SUFFIXES:
            l1_issues.append(_clean_node_syntax_error(syntax_err))
        else:
            l1_issues.append(syntax_err)

    if suffix == ".py":
        py_tree: ast.Module | None = None
        if syntax_err is None:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    compile(text, target_file, "exec", dont_inherit=True)
                    py_tree = ast.parse(text, filename=target_file)
            except SyntaxError as exc:
                line_info = f"line {exc.lineno}" if exc.lineno else "unknown line"
                l1_issues.append(f"Python SyntaxError at {line_info}: {exc.msg}")
            except (ValueError, RecursionError) as exc:
                l1_issues.append(f"Python compilation failed: {exc}")

        if py_tree is not None:
            l1_issues.extend(_check_python_unbound_symbols(target_file, text, py_tree))
            l1_issues.extend(_check_python_tautological_comparisons(py_tree))
            l1_issues.extend(_check_python_stale_for_vars_in_comprehensions(py_tree))
            l1_issues.extend(_check_python_js_exports(py_tree, target_file))
            l1_issues.extend(_check_python_sys_argv_bounds(py_tree, target_file))
            l2_issues.extend(_check_python_cross_file_links(norm_files, target_norm, py_tree))

    elif suffix in _JS_SUFFIXES:
        no_comments, skeleton = _scrub_javascript(text)
        l1_issues.extend(_check_js_external_requires(no_comments, norm_files))
        l1_issues.extend(_check_js_builtin_require_shadowing(skeleton))
        l1_issues.extend(_check_js_switch_redeclarations(skeleton))
        l1_issues.extend(_check_js_const_reassignments(skeleton))
        l1_issues.extend(_check_js_tdz_self_references(skeleton, target_file))
        l1_issues.extend(_check_js_uninitialized_let_deref(skeleton, target_file))
        l1_issues.extend(_check_js_dead_empty_sets(skeleton, target_file))
        l1_issues.extend(_check_js_process_argv_bounds(skeleton, target_file))
        l1_issues.extend(_check_js_undeclared_bare_calls(skeleton, target_file, norm_files))
        l1_issues.extend(_check_js_undeclared_identifiers(skeleton, target_file, norm_files))
        l1_issues.extend(_check_js_out_of_scope_references(skeleton, target_file, norm_files))
        html_info = _collect_workspace_html_info(norm_files)
        l2_issues.extend(
            _check_js_cross_file_links(
                norm_files=norm_files,
                target_norm=target_norm,
                target_file_display=target_file,
                no_comments=no_comments,
                skeleton=skeleton,
                html_info=html_info,
            )
        )

    elif suffix in _HTML_SUFFIXES:
        _, html_analyzer = _analyze_html(target_file, text)
        l1_issues.extend(_check_html_layer1(text, html_analyzer))
        l2_issues.extend(
            _check_html_cross_file_links(
                norm_files=norm_files,
                target_norm=target_norm,
                target_file_display=target_file,
                analyzer=html_analyzer,
            )
        )

    elif suffix == ".css":
        if syntax_err is None:
            l1_issues.extend(_check_css_layer1(text, target_file))
            html_info = _collect_workspace_html_info(norm_files)
            dynamic_js_ids = _collect_workspace_dynamic_js_ids(norm_files)
            l2_issues.extend(
                _check_css_cross_file_links(
                    css_text=text,
                    target_file_display=target_file,
                    html_info=html_info,
                    dynamic_js_ids=dynamic_js_ids,
                )
            )

    dedup_l1 = _dedupe(l1_issues)
    dedup_l2 = _dedupe(l2_issues)
    return (
        LayerVerdict(
            layer="layer1_syntax",
            passed=len(dedup_l1) == 0,
            issues=dedup_l1,
            target_file=target_file,
        ),
        LayerVerdict(
            layer="layer2_linker",
            passed=len(dedup_l2) == 0,
            issues=dedup_l2,
            target_file=target_file,
        ),
    )


# ---------------------------------------------------------------------------
# Spec-to-Certificate Alignment Gate
# ---------------------------------------------------------------------------

_HTML_IGNORED_SPEC_IDS = frozenset({"id", "selector"})
_HEX_COLOR_ID_RE = re.compile(
    r"^(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$"
)
_SPEC_HTML_HASH_ID_RE = re.compile(r"(?<![A-Za-z0-9_/.&-])#([A-Za-z][A-Za-z0-9_-]*)")
_SPEC_HTML_ATTR_TAG_ID_RE = re.compile(
    r"<\s*(?P<tag>[A-Za-z][A-Za-z0-9]*)\b[^>]*?\bid\s*=\s*(?:\\)?['\"](?P<id>[A-Za-z][A-Za-z0-9_-]*)(?:\\)?['\"][^>]*>",
    re.IGNORECASE,
)
_SPEC_HTML_POST_TAG_RE = re.compile(
    r"`?#(?P<id>[A-Za-z][A-Za-z0-9_-]*)`?\s+"
    r"(?:(?:labeled|text|number|search|email|url|tel|date|time|password|checkbox|radio|range|file|submit|reset|native)\s+){0,2}"
    r"(?:`?<\s*(?P<tag1>input|select|button)\b[^>]*>`?|`?(?P<tag2>input|select|button)`?(?![A-Za-z0-9_-]))",
    re.IGNORECASE,
)
_SPEC_HTML_PRE_TAG_RE = re.compile(
    r"(?:`?<\s*(?P<tag1>input|select|button)\b[^>]*>`?|\b(?P<tag2>inputs?|selects?|buttons?)\b)"
    r"\s+(?P<tail>`?#[A-Za-z][A-Za-z0-9_-]*`?(?:\s*(?:,\s*(?:and\s+)?|\band\s+)`?#[A-Za-z][A-Za-z0-9_-]*`?)*)",
    re.IGNORECASE,
)
_SPEC_HTML_OTHER_POST_NOUN_RE = re.compile(
    r"^\s*(?:`?<\s*(?:div|span|p|ul|ol|li|section|article|header|footer|main|nav|aside|output|table|form|textarea|h[1-6])\b"
    r"|(?:container|span|spans|div|section|list|heading|paragraph|output|region|banner|status|table|form|textarea)\b)",
    re.IGNORECASE,
)
_SPEC_HTML_H1_LITERAL_RE = re.compile(
    r"`<\s*h1(?:\s[^>`]*)?>(?P<text>[^`<]+)</\s*h1\s*>`",
    re.IGNORECASE,
)
_SPEC_HTML_LABELED_RE = re.compile(
    r"\blabeled\b"
    r"(?:\s+(?:`?<?[A-Za-z-]+>?`?\s+){0,3})?"
    r"(?P<targets>`?#[A-Za-z][A-Za-z0-9_-]*`?(?:\s+and\s+`?#[A-Za-z][A-Za-z0-9_-]*`?)*)",
    re.IGNORECASE,
)
_SPEC_HTML_POST_LABELED_RE = re.compile(
    r"`?#(?P<id>[A-Za-z][A-Za-z0-9_-]*)`?\s+labeled\s+(?:[A-Za-z-]+\s+)?`?<?(?:input|select|textarea)\b",
    re.IGNORECASE,
)
_SPEC_HTML_LABELED_TAG_ATTR_RE = re.compile(
    r"\blabeled\b[^,.;:()]*?<\s*(?:input|select|textarea)\b[^>]*?\bid\s*=\s*(?:\\)?['\"](?P<id>[A-Za-z][A-Za-z0-9_-]*)(?:\\)?['\"]",
    re.IGNORECASE,
)
_HTML_ENFORCED_CONTROL_TAGS: dict[str, str] = {
    "input": "an <input>",
    "select": "a <select>",
    "button": "a <button>",
}

_EXCLUDED_SPEC_FN_NAMES = frozenset({
    "list",
    "tuple",
    "dict",
    "set",
    "int",
    "str",
    "float",
    "bool",
    "sum",
    "len",
    "min",
    "max",
    "Math",
    "Object",
    "Array",
    "Number",
    "String",
    "JSON",
    "Error",
    "ValueError",
    "TypeError",
    "Map",
    "Set",
    "Date",
    "Promise",
    "require",
    "isinstance",
    "print",
    "KeyError",
    "IndexError",
    "AttributeError",
    "RuntimeError",
    "OSError",
    "FileNotFoundError",
    "ZeroDivisionError",
    "AssertionError",
    "RangeError",
    "ReferenceError",
    "SyntaxError",
    "URIError",
    "Boolean",
    "Symbol",
    "BigInt",
    "RegExp",
    "frozenset",
    "bytes",
    "bytearray",
    "complex",
    "object",
    "slice",
    "super",
    "open",
    "range",
    "enumerate",
    "zip",
    "sorted",
    "reversed",
    "abs",
    "round",
    "any",
    "all",
    "if",
    "for",
    "while",
    "switch",
    "catch",
    "return",
    "yield",
    "await",
    "typeof",
    "instanceof",
    "new",
    "throw",
    "raise",
    "assert",
    "parseInt",
    "parseFloat",
    "isNaN",
    "isFinite",
})
_EXCLUDED_GLOBAL_THIS_PROPS = frozenset({
    "Object",
    "Array",
    "Math",
    "JSON",
    "Number",
    "String",
    "Boolean",
    "Promise",
    "Map",
    "Set",
    "Date",
    "RegExp",
    "Error",
    "TypeError",
    "RangeError",
    "ReferenceError",
    "SyntaxError",
    "URIError",
    "Symbol",
    "BigInt",
    "Reflect",
    "Intl",
    "CSS",
    "console",
    "document",
    "window",
    "globalThis",
    "localStorage",
    "sessionStorage",
    "navigator",
    "location",
    "history",
    "performance",
    "screen",
    "crypto",
    "fetch",
    "setTimeout",
    "clearTimeout",
    "setInterval",
    "clearInterval",
    "structuredClone",
    "process",
    "Buffer",
})
_SPEC_GLOBAL_THIS_NS_RE = re.compile(
    r"`globalThis\.([A-Za-z_$][A-Za-z0-9_$]*)\b[^`]*`"
)
_SPEC_DECL_VERB_RE = re.compile(
    r"\b(?:define|defines|defining|export|exports|exporting|implement|implements|implementing|attach|attaches|attaching|expose|exposes|exposing)\b",
    re.IGNORECASE,
)
_SPEC_CLI_ENTRYPOINT_RE = re.compile(
    r"^\s*(?:(?:Implement|Build|Create|Provide|Write)\s+(?:the\s+|a\s+)?(?:CommonJS\s+|Node(?:\.js)?\s+|Python\s+)?(?:CLI|command-line\s+interface)\b"
    r"|CLI\s+entrypoint\b|Command-line\s+interface\s+entrypoint\b)",
    re.IGNORECASE,
)
_SPEC_DOM_WIRING_ONLY_RE = re.compile(
    r"^\s*(?:Wire|Connect|Bind|DOM\s+(?:event\s+)?(?:controller|handlers?))\b",
    re.IGNORECASE,
)
_SPEC_FN_CONSUMPTION_PREFIX_RE = re.compile(
    r"\b(?:call|calls|calling|use|uses|using|invoke|invokes|invoking|consume|consumes|consuming"
    r"|delegate\s+to|delegates\s+to|delegating\s+to|unlike|when|whenever|if|unless|after|before)\s+"
    r"(?:upstream\s+|helper\s+|existing\s+)?$",
    re.IGNORECASE,
)
_SPEC_FN_SIG_START_RE = re.compile(
    r"^(?:(?:export\s+)?(?:async\s+)?(?:def|function)\s+"
    r"|(?:module\.)?exports\."
    r"|globalThis\.[A-Za-z_$][A-Za-z0-9_$]*\.)?"
    r"(?P<fn>[A-Za-z_$][A-Za-z0-9_$]*)\s*\("
)


def _is_ignored_spec_html_id(ident: str, *, from_attr: bool = False) -> bool:
    if ident.casefold() in _HTML_IGNORED_SPEC_IDS:
        return True
    if not from_attr and _HEX_COLOR_ID_RE.fullmatch(ident):
        return True
    return False


class _HTMLSpecAlignmentParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.id_to_tag: dict[str, str] = {}
        self.id_aria_live: dict[str, str] = {}
        self.select_options: dict[str, list[str]] = {}
        self.h1_texts: list[str] = []
        self.label_for_ids: set[str] = set()
        self.ids_inside_label: set[str] = set()
        self._form_controls: list[tuple[str, bool]] = []
        self._label_depth: int = 0
        self._h1_depth: int = 0
        self._h1_buf: list[str] = []
        self._active_select_id: str | None = None
        self._in_option: bool = False
        self._option_explicit_val: str | None = None
        self._option_text_buf: list[str] = []

    def _flush_h1(self) -> None:
        if self._h1_depth > 0:
            self.h1_texts.append(" ".join("".join(self._h1_buf).split()))
            self._h1_buf.clear()
            self._h1_depth = 0

    def _flush_option(self) -> None:
        if self._in_option and self._active_select_id is not None:
            eff_val = (
                self._option_explicit_val
                if self._option_explicit_val is not None
                else " ".join("".join(self._option_text_buf).split())
            )
            self.select_options.setdefault(self._active_select_id, []).append(eff_val)
        self._in_option = False
        self._option_explicit_val = None
        self._option_text_buf.clear()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.casefold()
        if self._h1_depth > 0 and t in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._flush_h1()
        if self._in_option and t in {"option", "optgroup", "select"}:
            self._flush_option()

        attr_map: dict[str, str | None] = {}
        for k, v in attrs:
            attr_map.setdefault(k.casefold(), v)

        elem_id = (attr_map.get("id") or "").strip()
        in_label = self._label_depth > 0
        if elem_id:
            self.id_to_tag.setdefault(elem_id, t)
            aria_live_val = (attr_map.get("aria-live") or "").strip()
            if aria_live_val:
                self.id_aria_live.setdefault(elem_id, aria_live_val)
            if in_label:
                self.ids_inside_label.add(elem_id)

        if t == "select":
            self._active_select_id = elem_id or None
            if elem_id:
                self.select_options.setdefault(elem_id, [])
        elif t == "option" and self._active_select_id is not None:
            self._in_option = True
            self._option_explicit_val = attr_map["value"] if "value" in attr_map and attr_map["value"] is not None else None
            self._option_text_buf.clear()

        if t == "label":
            for_val = (attr_map.get("for") or "").strip()
            if for_val:
                self.label_for_ids.add(for_val)
            self._label_depth += 1
        elif t == "h1":
            self._h1_depth = 1
            self._h1_buf.clear()

        if elem_id and t in _INTERACTIVE_HTML_TAGS:
            input_type = (
                (attr_map.get("type") or "text").strip().casefold() if t == "input" else ""
            )
            if t in {"select", "textarea"} or (
                t == "input" and input_type not in _EXCLUDED_INPUT_TYPES
            ):
                self._form_controls.append((elem_id, in_label))

    def handle_endtag(self, tag: str) -> None:
        t = tag.casefold()
        if t == "option" and self._in_option:
            self._flush_option()
        elif t == "select":
            if self._in_option:
                self._flush_option()
            self._active_select_id = None
        if t == "h1" and self._h1_depth > 0:
            self._flush_h1()
        elif t in {"main", "header", "body", "html"} and self._h1_depth > 0:
            self._flush_h1()
        elif t == "label" and self._label_depth > 0:
            self._label_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._h1_depth > 0:
            self._h1_buf.append(data)
        if self._in_option:
            self._option_text_buf.append(data)

    def close(self) -> None:
        super().close()
        if self._in_option:
            self._flush_option()
        if self._h1_depth > 0:
            self._flush_h1()

    @property
    def unlabeled_controls(self) -> set[str]:
        return {
            ctrl_id
            for ctrl_id, in_label in self._form_controls
            if not in_label and ctrl_id not in self.label_for_ids
        }


def _check_html_spec_alignment(
    target_file: str,
    responsibility: str,
    source_bytes: bytes,
    cert: ArtifactCertificate,
) -> list[str]:
    text = source_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")
    parser = _HTMLSpecAlignmentParser()
    parser.feed(text)
    parser.close()

    issues: list[str] = []

    # 1. Collect required element IDs and explicit control tag-kind pairings.
    positioned_ids: list[tuple[int, str]] = []
    expected_tag_by_id: dict[str, str] = {}

    for m in _SPEC_HTML_HASH_ID_RE.finditer(responsibility):
        ident = m.group(1)
        if not _is_ignored_spec_html_id(ident, from_attr=False):
            positioned_ids.append((m.start(), ident))

    for m in _SPEC_HTML_ATTR_TAG_ID_RE.finditer(responsibility):
        ident = m.group("id")
        tag_kind = m.group("tag").casefold()
        if _is_ignored_spec_html_id(ident, from_attr=True):
            continue
        positioned_ids.append((m.start(), ident))
        if tag_kind in _HTML_ENFORCED_CONTROL_TAGS:
            expected_tag_by_id.setdefault(ident, tag_kind)

    positioned_ids.sort(key=lambda item: item[0])
    required_ids = _dedupe(ident for _, ident in positioned_ids)

    missing_ids = [ident for ident in required_ids if ident not in parser.id_to_tag]
    if missing_ids:
        missing_list = ", ".join(f"'#{ident}'" for ident in missing_ids)
        issues.append(
            f"HTML '{target_file}' is missing required element id(s) specified in Module Responsibility: "
            f"{missing_list} (use the exact specified id attributes)."
        )

    # 2. Tag-kind pairings (`#ident` with <input> / <select> / <button>).
    consumed_tag_spans: list[tuple[int, int]] = []
    for m in _SPEC_HTML_POST_TAG_RE.finditer(responsibility):
        ident = m.group("id")
        if _is_ignored_spec_html_id(ident, from_attr=False):
            continue
        raw_tag = (m.group("tag1") or m.group("tag2") or "").casefold()
        if raw_tag in _HTML_ENFORCED_CONTROL_TAGS:
            expected_tag_by_id.setdefault(ident, raw_tag)
            span_group = "tag1" if m.group("tag1") else "tag2"
            consumed_tag_spans.append(m.span(span_group))

    for m in _SPEC_HTML_PRE_TAG_RE.finditer(responsibility):
        span_group = "tag1" if m.group("tag1") else "tag2"
        t_start, t_end = m.span(span_group)
        if any(not (t_end <= c_start or t_start >= c_end) for c_start, c_end in consumed_tag_spans):
            continue
        raw_word = m.group(span_group) or ""
        is_angle_tag = m.group("tag1") is not None
        lower_word = raw_word.casefold()
        is_plural = lower_word.endswith("s") and lower_word in {"inputs", "selects", "buttons"}
        norm_tag = lower_word[:-1] if is_plural else lower_word
        if norm_tag not in _HTML_ENFORCED_CONTROL_TAGS:
            continue

        # Avoid treating imperative "Select #tab" or "to select #tab" as a <select> tag requirement.
        if norm_tag == "select" and not is_angle_tag and not is_plural:
            prefix = responsibility[: m.start()]
            if raw_word[0].isupper() and (not prefix.strip() or prefix.rstrip().endswith((".", "!", "?", ":"))):
                continue
            if re.search(r"\bto\s+$", prefix, re.IGNORECASE):
                continue

        tail = m.group("tail")
        tail_offset = m.start("tail")
        for idx, id_m in enumerate(re.finditer(r"`?#([A-Za-z][A-Za-z0-9_-]*)`?", tail)):
            if idx > 0 and not is_plural:
                between = tail[: id_m.start()]
                if "," in between:
                    break
            ident = id_m.group(1)
            if _is_ignored_spec_html_id(ident, from_attr=False):
                continue
            after_id = responsibility[tail_offset + id_m.end() :]
            if _SPEC_HTML_OTHER_POST_NOUN_RE.match(after_id):
                continue
            expected_tag_by_id.setdefault(ident, norm_tag)

    for ident in required_ids:
        expected_tag = expected_tag_by_id.get(ident)
        actual_tag = parser.id_to_tag.get(ident)
        if expected_tag is not None and actual_tag is not None and actual_tag != expected_tag:
            article_tag = _HTML_ENFORCED_CONTROL_TAGS[expected_tag]
            issues.append(
                f"HTML '#{ident}' in '{target_file}' must be {article_tag} element, but found <{actual_tag}>."
            )

    # 2b. Exact `<select>` option values when specified as `#id <select> (`opt1`, `opt2`, ...)`.
    select_opts_re = re.compile(
        r"`?#(?P<id>[A-Za-z][A-Za-z0-9_-]*)`?\s+"
        r"(?:[A-Za-z-]+\s+){0,2}"
        r"(?:`?<\s*select\b[^>]*>`?|`?select`?)\s*\((?P<opts>[^()]{1,140})\)",
        re.IGNORECASE,
    )
    for sm in select_opts_re.finditer(responsibility):
        sel_id = sm.group("id")
        if sel_id not in parser.select_options:
            continue
        req_opts = [
            tok.strip().strip("'\"")
            for tok in re.findall(r"`([^`]+)`", sm.group("opts"))
            if tok.strip().strip("'\"")
        ]
        if req_opts:
            actual_opts = parser.select_options[sel_id]
            actual_set = set(actual_opts)
            req_by_lower = {opt.casefold(): opt for opt in req_opts}
            case_mismatches = [
                f"'{val}' (expected '{req_by_lower[val.casefold()]}')"
                for val in actual_opts
                if val not in actual_set & set(req_opts)
                and val.casefold() in req_by_lower
                and val != req_by_lower[val.casefold()]
            ]
            if case_mismatches:
                issues.append(
                    f"HTML '<select id=\"{sel_id}\">' in '{target_file}' has wrong-case "
                    f"<option value=\"...\"> attribute(s): {', '.join(case_mismatches)}; "
                    "option value attributes must match the exact case specified in Module Responsibility!"
                )
            elif len(actual_opts) >= len(req_opts):
                missing_opts = [opt for opt in req_opts if opt not in actual_set]
                if missing_opts:
                    issues.append(
                        f"HTML '<select id=\"{sel_id}\">' in '{target_file}' is missing exact case-sensitive "
                        f"<option value=\"...\"> value(s) {missing_opts} specified in Module Responsibility "
                        f"(found option values: {actual_opts}; set exact <option value=\"...\"> matching the spec!)."
                    )

    # 2c. Explicit `#id with aria-live="polite"` attribute directly on `#id`.
    for am in re.finditer(
        r"`?#(?P<id>[A-Za-z][A-Za-z0-9_-]*)`?\s+with\s+`?aria-live\s*=\s*['\"](?P<val>[A-Za-z-]+)['\"]`?",
        responsibility,
        re.IGNORECASE,
    ):
        live_id = am.group("id")
        expected_live = am.group("val").casefold()
        if live_id in parser.id_to_tag:
            actual_live = parser.id_aria_live.get(live_id, "").casefold()
            if actual_live != expected_live:
                issues.append(
                    f"HTML '#{live_id}' in '{target_file}' must have 'aria-live=\"{expected_live}\"' "
                    f"directly on the '#{live_id}' element itself (not on an outer wrapper div!)."
                )

    # 3. Explicit backticked `<h1>Exact Text</h1>` heading literal.
    for m in _SPEC_HTML_H1_LITERAL_RE.finditer(responsibility):
        expected_h1 = " ".join(html.unescape(m.group("text")).split())
        if not expected_h1 or expected_h1 == "...":
            continue
        if not any(actual.casefold() == expected_h1.casefold() for actual in parser.h1_texts):
            issues.append(
                f"HTML '{target_file}' <h1> text does not match required '<h1>{expected_h1}</h1>'."
            )

    if "`<main>`" in responsibility or "<main>" in responsibility:
        if not cert.has_main:
            issues.append(
                f"HTML '{target_file}' must place <h1> and all interactive controls inside a single balanced <main>...</main> element."
            )

    # 4. Explicit `labeled` form controls.
    if re.search(r"\blabeled\b", responsibility, re.IGNORECASE):
        labeled_candidates: list[str] = []
        for m in _SPEC_HTML_LABELED_RE.finditer(responsibility):
            for id_m in re.finditer(r"#([A-Za-z][A-Za-z0-9_-]*)", m.group("targets")):
                ident = id_m.group(1)
                if not _is_ignored_spec_html_id(ident, from_attr=False):
                    labeled_candidates.append(ident)
        for m in _SPEC_HTML_POST_LABELED_RE.finditer(responsibility):
            ident = m.group("id")
            if not _is_ignored_spec_html_id(ident, from_attr=False):
                labeled_candidates.append(ident)
        for m in _SPEC_HTML_LABELED_TAG_ATTR_RE.finditer(responsibility):
            ident = m.group("id")
            if not _is_ignored_spec_html_id(ident, from_attr=True):
                labeled_candidates.append(ident)

        unlabeled_pool = set(cert.unlabeled_inputs) | parser.unlabeled_controls
        missing_labeled: list[str] = list(cert.unlabeled_inputs)
        for ident in _dedupe(labeled_candidates):
            if ident in unlabeled_pool and ident not in missing_labeled:
                missing_labeled.append(ident)
            elif (
                ident in parser.id_to_tag
                and parser.id_to_tag[ident] not in _INTERACTIVE_HTML_TAGS
                and ident not in parser.label_for_ids
                and ident not in parser.ids_inside_label
                and ident not in missing_labeled
            ):
                missing_labeled.append(ident)

        if missing_labeled:
            unlabeled_list = ", ".join(f"'#{ident}'" for ident in missing_labeled)
            issues.append(
                f"HTML '{target_file}' is missing a <label for=\"...\"> (or wrapping <label>) "
                f"for required labeled control(s): {unlabeled_list}."
            )

    return issues


def _find_matching_spec_paren(text: str, open_pos: int) -> int:
    depth_paren = 0
    depth_brack = 0
    depth_brace = 0
    quote: str | None = None
    idx = open_pos
    while idx < len(text):
        ch = text[idx]
        if quote is not None:
            if ch == "\\":
                idx += 2
                continue
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
        elif ch == "(":
            depth_paren += 1
        elif ch == ")":
            depth_paren -= 1
            if depth_paren == 0 and depth_brack == 0 and depth_brace == 0:
                return idx
            if depth_paren < 0:
                return -1
        elif ch == "[":
            depth_brack += 1
        elif ch == "]":
            depth_brack = max(0, depth_brack - 1)
        elif ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        idx += 1
    return -1


def _split_spec_semicolons(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    idx = 0
    while idx < len(text):
        ch = text[idx]
        if quote is not None:
            if ch == "\\":
                idx += 2
                continue
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == ";" and depth == 0:
            parts.append(text[start:idx])
            start = idx + 1
        idx += 1
    parts.append(text[start:])
    return parts


def _check_code_spec_alignment(
    target_file: str,
    responsibility: str,
    cert: ArtifactCertificate,
) -> list[str]:
    issues: list[str] = []
    has_decl_verb = _SPEC_DECL_VERB_RE.search(responsibility) is not None
    is_dom_wiring_only = _SPEC_DOM_WIRING_ONLY_RE.search(responsibility) is not None and not has_decl_verb

    # 1. Explicit `globalThis.<Namespace>` requirements.
    if not is_dom_wiring_only:
        required_namespaces = _dedupe(
            m.group(1)
            for m in _SPEC_GLOBAL_THIS_NS_RE.finditer(responsibility)
            if m.group(1) not in _EXCLUDED_GLOBAL_THIS_PROPS
        )
        cert_ns_set = set(cert.namespaces)
        for ns in required_namespaces:
            if ns not in cert_ns_set:
                issues.append(
                    f"Module '{target_file}' must attach namespace 'globalThis.{ns}' as specified in Module Responsibility."
                )

    # 2. Explicit backticked function definitions `fn_name(param1, ...)`.
    is_cli_only = _SPEC_CLI_ENTRYPOINT_RE.search(responsibility) is not None and not re.search(
        r"\b(?:export|exports|exporting|attach|attaches|attaching)\b",
        responsibility,
        re.IGNORECASE,
    )
    if not has_decl_verb or is_cli_only:
        return issues

    required_fns: list[str] = []
    for m in re.finditer(r"`([^`]+)`", responsibility):
        before = responsibility[: m.start()]
        after = responsibility[m.end() :]
        if _SPEC_FN_CONSUMPTION_PREFIX_RE.search(before):
            continue
        if re.match(r"^\s+from\s+[`'\"]?[A-Za-z0-9_./-]+", after) and re.search(
            r"\bimport(?:s|ing)?\b[^.;]*$",
            before,
            re.IGNORECASE,
        ):
            continue

        for raw_part in _split_spec_semicolons(m.group(1)):
            part = raw_part.strip()
            if not part:
                continue
            sig_m = _SPEC_FN_SIG_START_RE.match(part)
            if sig_m is None:
                continue
            open_p = sig_m.end() - 1
            close_p = _find_matching_spec_paren(part, open_p)
            if close_p == -1:
                continue
            tail = part[close_p + 1 :].strip()
            if tail and not re.fullmatch(r"(?:->\s*[^=]+|:\s*[^=]+)?:?", tail):
                continue
            fn_name = sig_m.group("fn")
            if fn_name in _EXCLUDED_SPEC_FN_NAMES:
                continue
            required_fns.append(fn_name)

    export_set = set(cert.exports)
    req_ns_list = (
        _dedupe(
            m.group(1)
            for m in _SPEC_GLOBAL_THIS_NS_RE.finditer(responsibility)
            if m.group(1) not in _EXCLUDED_GLOBAL_THIS_PROPS
        )
        if not is_dom_wiring_only
        else ()
    )
    active_req_ns = (
        req_ns_list
        if (req_ns_list and all(ns in cert.namespaces for ns in req_ns_list))
        else ()
    )
    append_match = (
        re.search(
            r"\bappend\s+(?:the\s+|a\s+|each\s+)?[\w\s-]{0,40}?\band\s+return\s+`?([A-Za-z_]\w*)`?",
            responsibility,
            re.IGNORECASE,
        )
        if target_file.casefold().endswith(".py")
        else None
    )
    pure_fn_set = set(cert.pure_functions)
    for fn_name in _dedupe(required_fns):
        candidates = (
            {f"{ns}.{fn_name}" for ns in active_req_ns}
            if active_req_ns
            else ({fn_name} | {f"{ns}.{fn_name}" for ns in cert.namespaces})
        )
        if not (export_set & candidates):
            ns_hint = (
                f" (attach it inside 'globalThis.{active_req_ns[0]}' as "
                f"'globalThis.{active_req_ns[0]}.{fn_name}', NOT top-level 'globalThis.{fn_name}')"
                if active_req_ns and fn_name in cert.namespaces
                else ""
            )
            issues.append(
                f"Module '{target_file}' is missing required exported function '{fn_name}' specified in Module Responsibility{ns_hint}."
            )
        elif append_match is not None and len(_dedupe(required_fns)) == 1 and fn_name in pure_fn_set:
            target_param = append_match.group(1)
            issues.append(
                f"In-place append required in '{target_file}': '{fn_name}' must append to "
                f"'{target_param}' in-place via '{target_param}.append(...)' after validation "
                f"and return '{target_param}' (do not return a detached copy '{target_param} + [...]')."
            )

    return issues


def verify_spec_certificate_alignment(
    target_file: str,
    responsibility: str,
    source_bytes: bytes,
    cert: ArtifactCertificate,
) -> LayerVerdict:
    """Verify deterministic alignment between explicit tokens in `responsibility` and `cert` / `source_bytes`."""
    if not responsibility or not responsibility.strip():
        return LayerVerdict(
            layer="layer2_linker",
            passed=True,
            issues=(),
            target_file=target_file,
        )

    suffix = PurePosixPath(_norm_path(target_file)).suffix.casefold()
    issues: list[str] = []
    if suffix in _HTML_SUFFIXES:
        issues.extend(_check_html_spec_alignment(target_file, responsibility, source_bytes, cert))
    elif suffix == ".py" or suffix in _JS_SUFFIXES:
        issues.extend(_check_code_spec_alignment(target_file, responsibility, cert))

    dedup_issues = _dedupe(issues)
    return LayerVerdict(
        layer="layer2_linker",
        passed=len(dedup_issues) == 0,
        issues=dedup_issues,
        target_file=target_file,
    )


def verify_declared_module_dependencies(
    module: ModuleSpec,
    files: Mapping[str, bytes],
    certs: Mapping[str, ArtifactCertificate] | None = None,
) -> LayerVerdict:
    """Verify that a module genuinely imports/references its declared ModuleSpec.deps rather than mocking or shadowing them."""
    if not module.deps:
        return LayerVerdict(
            layer="layer2_linker",
            passed=True,
            issues=(),
            target_file=module.path,
        )

    norm_files: dict[str, bytes] = {_norm_path(k): v for k, v in files.items()}
    target_norm = _norm_path(module.path)
    raw_bytes = norm_files.get(target_norm)
    if raw_bytes is None:
        return LayerVerdict(
            layer="layer2_linker",
            passed=True,
            issues=(),
            target_file=module.path,
        )

    try:
        text = raw_bytes.decode("utf-8").lstrip("\ufeff")
    except UnicodeDecodeError:
        return LayerVerdict(
            layer="layer2_linker",
            passed=True,
            issues=(),
            target_file=module.path,
        )

    def _get_dep_cert(raw_dep: str, dep_norm: str) -> ArtifactCertificate:
        if certs is not None:
            if raw_dep in certs:
                return certs[raw_dep]
            if dep_norm in certs:
                return certs[dep_norm]
        return extract_artifact_certificate(dep_norm, norm_files[dep_norm])

    suffix = PurePosixPath(target_norm).suffix.casefold()
    issues: list[str] = []

    if suffix == ".py":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                py_tree = ast.parse(text, filename=module.path)
        except (SyntaxError, ValueError, RecursionError):
            return LayerVerdict(
                layer="layer2_linker",
                passed=True,
                issues=(),
                target_file=module.path,
            )

        own_top_defs = {
            stmt.name
            for stmt in py_tree.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        imported_py_paths: set[str] = set()
        for node in ast.walk(py_tree):
            if isinstance(node, ast.ImportFrom):
                mod_path = _resolve_py_module(norm_files, target_norm, node.module, node.level)
                if mod_path is not None:
                    imported_py_paths.add(mod_path)
                    if mod_path.endswith("/__init__.py") or mod_path == "__init__.py":
                        pkg_dir = PurePosixPath(mod_path).parent.as_posix()
                        sub_prefix = "" if pkg_dir == "." else f"{pkg_dir}/"
                        for alias in node.names:
                            sub_cand = f"{sub_prefix}{alias.name}.py"
                            if sub_cand in norm_files:
                                imported_py_paths.add(sub_cand)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    mod_path = _resolve_py_module(norm_files, target_norm, alias.name, 0)
                    if mod_path is not None:
                        imported_py_paths.add(mod_path)

        for raw_dep in module.deps:
            dep_norm = _norm_path(raw_dep)
            if not dep_norm.endswith(".py") or dep_norm not in norm_files or dep_norm == target_norm:
                continue
            dep_cert = _get_dep_cert(raw_dep, dep_norm)
            dep_stem = PurePosixPath(dep_norm).stem
            shadowed = [
                sym
                for sym in dep_cert.exports
                if sym in own_top_defs and sym in dep_cert.signatures and sym != "main"
            ]
            if shadowed:
                issues.append(
                    f"Module '{module.path}' redefines/mocks upstream function(s) {shadowed} already exported by "
                    f"declared dependency '{raw_dep}'; remove inline mocks/duplicates and import from '{dep_stem}'."
                )
            explicitly_named_upstream_fn = any(
                re.search(rf"\b{re.escape(sym)}\b", module.responsibility)
                for sym in dep_cert.signatures
                if sym != "main"
            )
            if dep_cert.exports and dep_norm not in imported_py_paths and (
                module.is_cli or bool(shadowed) or explicitly_named_upstream_fn
            ):
                avail = ", ".join(dep_cert.exports[:8])
                issues.append(
                    f"Module '{module.path}' declares upstream dependency '{raw_dep}' (exports: {avail}) "
                    f"but never imports it; add 'from {dep_stem} import ...' and delegate to '{raw_dep}' "
                    "instead of mocking or duplicating upstream logic."
                )

    elif suffix in _JS_SUFFIXES:
        no_comments, skeleton = _scrub_javascript(text)
        imported_js_paths: set[str] = set()
        for req_m in re.finditer(r"\brequire\s*\(\s*(['\"`])([^'\"`\r\n]+)\1\s*\)", no_comments):
            resolved_js = _resolve_js_require(norm_files, target_norm, req_m.group(2))
            if resolved_js is not None:
                imported_js_paths.add(resolved_js)

        own_js_fns: set[str] = set()
        for fm in re.finditer(r"\b(?:async\s+)?function(?:\s*\*)?\s+([A-Za-z_$][\w$]*)\s*\(", skeleton):
            if not skeleton[: fm.start()].rstrip().endswith(":"):
                own_js_fns.add(fm.group(1))
        for _, _, _, d_lhs, d_rhs in _iter_js_declarators(skeleton):
            lhs_s = d_lhs.strip()
            if d_rhs is not None and _JS_IDENT_RE.fullmatch(lhs_s):
                if _parse_js_rhs_function(d_rhs, 0, func_name=lhs_s) is not None:
                    own_js_fns.add(lhs_s)

        target_js_cert = _get_dep_cert(module.path, target_norm)
        for raw_dep in module.deps:
            dep_norm = _norm_path(raw_dep)
            if (
                PurePosixPath(dep_norm).suffix.casefold() not in _JS_SUFFIXES
                or dep_norm not in norm_files
                or dep_norm == target_norm
            ):
                continue
            dep_cert = _get_dep_cert(raw_dep, dep_norm)
            if dep_cert.namespaces:
                if not target_js_cert.namespaces and not any(
                    re.search(rf"\b{re.escape(ns)}\b", skeleton) for ns in dep_cert.namespaces
                ):
                    ns0 = dep_cert.namespaces[0]
                    issues.append(
                        f"Module '{module.path}' declares upstream dependency '{raw_dep}' (globalThis.{ns0}) "
                        f"but never references '{ns0}'; delegate to 'globalThis.{ns0}' instead of duplicating its logic."
                    )
            elif dep_cert.exports:
                shadowed_js = [
                    sym
                    for sym in dep_cert.exports
                    if sym in own_js_fns and sym in dep_cert.signatures and sym != "main"
                ]
                if shadowed_js:
                    issues.append(
                        f"Module '{module.path}' redefines/mocks upstream function(s) {shadowed_js} from "
                        f"declared dependency '{raw_dep}'; remove mocks and call require('./{dep_norm}')."
                    )
                explicitly_named_js_fn = any(
                    re.search(rf"\b{re.escape(sym)}\b", module.responsibility)
                    for sym in dep_cert.signatures
                    if sym != "main"
                )
                if dep_norm not in imported_js_paths and (
                    module.is_cli or bool(shadowed_js) or explicitly_named_js_fn
                ):
                    avail = ", ".join(dep_cert.exports[:8])
                    issues.append(
                        f"Module '{module.path}' declares upstream dependency '{raw_dep}' (exports: {avail}) "
                        f"but never imports it; import via require('./{dep_norm}') and delegate to its exports."
                    )

    dedup_issues = _dedupe(issues)
    return LayerVerdict(
        layer="layer2_linker",
        passed=len(dedup_issues) == 0,
        issues=dedup_issues,
        target_file=module.path,
    )

