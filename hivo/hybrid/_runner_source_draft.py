"""Direct single-file source drafting for the hybrid runner: reply decoding and static pre-screening."""

from __future__ import annotations

import ast
import builtins
from pathlib import Path
import re
import warnings

from hivo.providers import ModelResponse
from hivo.tools import ParsedToolCall

_SOURCE_DRAFT_BLOCK = re.compile(
    r"\A```(?P<lang>[A-Za-z0-9_.+-]*)[ \t]*\r?\n(?P<source>.*?)^```[ \t]*(?:\r?\n)?\Z",
    re.DOTALL | re.MULTILINE,
)
_SINGLE_FENCED_BLOCK = re.compile(
    r"(?:^|\r?\n)```(?P<lang>[A-Za-z0-9_.+-]*)[ \t]*\r?\n(?P<source>.*?)^```[ \t]*(?=\r?\n|\Z)",
    re.DOTALL | re.MULTILINE,
)

_SOURCE_DRAFT_PROMPT = (
    "Write the complete source for the one requested file. Return only one Markdown code block "
    "containing the actual source, not a JSON string or a patch, with no prose outside the block. "
    "Use physical newlines to separate source lines; do not JSON-escape the source. "
    "Implement every input, output, and edge condition in the request. If a draft is rejected, "
    "return a fresh complete draft in the same format, not a patch."
)


def _fenced_source_data(text: str) -> str:
    longest_run = max((match.end() - match.start() for match in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, longest_run + 1)
    closing_separator = "" if text.endswith("\n") else "\n"
    return f"{fence}\n{text}{closing_separator}{fence}"


def _extract_single_source_block(text: str) -> re.Match[str] | None:
    stripped = text.strip(" \t\r\n")
    exact = _SOURCE_DRAFT_BLOCK.fullmatch(stripped)
    if exact is not None:
        return None if any(line.startswith("```") for line in exact["source"].splitlines()) else exact
    matches = list(_SINGLE_FENCED_BLOCK.finditer(stripped))
    if len(matches) != 1:
        return None
    candidate = matches[0]
    if any(line.startswith("```") for line in candidate["source"].splitlines()):
        return None
    outside = stripped[: candidate.start()] + stripped[candidate.end() :]
    if "```" in outside:
        return None
    return candidate


def _decode_source_draft(
    resp: ModelResponse, target: str, *, overwrite: bool, retry_format_errors: bool = False,
) -> ParsedToolCall:
    # Imported lazily: ``runner`` imports this module and owns the shared failure type and reply validation.
    from .runner import _TerminalFailure, _validate_reply

    _validate_reply(resp)
    has_tool_calls = bool(resp.tool_calls) or resp.effective_finish_reason in {"tool_calls", "function_call"}
    if has_tool_calls and not retry_format_errors:
        raise _TerminalFailure("invalid_response", "A file draft must not contain native tool calls.")
    draft = None if has_tool_calls else _extract_single_source_block(resp.content)
    if draft is None:
        return ParsedToolCall("", {}, parse_error="Expected exactly one complete source code block and no prose.")
    content = draft["source"]
    if draft["lang"].casefold() in {"diff", "patch"} or content.lstrip().startswith(("diff --git ", "--- a/")):
        return ParsedToolCall("", {}, parse_error="Expected complete file source, not a diff or patch.")
    return ParsedToolCall("write_file", {"path": target, "content": content, "overwrite": overwrite})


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
_AST_TYPE_PARAM_NODES = tuple(
    cls for name in ("TypeVar", "ParamSpec", "TypeVarTuple") if (cls := getattr(ast, name, None)) is not None
)
_AST_TYPE_ALIAS_NODE = getattr(ast, "TypeAlias", None)
_NODE_BUILTIN_MODULES = frozenset({
    "assert",
    "assert/strict",
    "async_hooks",
    "buffer",
    "child_process",
    "cluster",
    "console",
    "constants",
    "crypto",
    "dgram",
    "diagnostics_channel",
    "dns",
    "dns/promises",
    "domain",
    "events",
    "fs",
    "fs/promises",
    "http",
    "http2",
    "https",
    "inspector",
    "inspector/promises",
    "module",
    "net",
    "os",
    "path",
    "path/posix",
    "path/win32",
    "perf_hooks",
    "process",
    "punycode",
    "querystring",
    "readline",
    "readline/promises",
    "repl",
    "stream",
    "stream/consumers",
    "stream/promises",
    "stream/web",
    "string_decoder",
    "sys",
    "timers",
    "timers/promises",
    "tls",
    "trace_events",
    "tty",
    "url",
    "util",
    "util/types",
    "v8",
    "vm",
    "wasi",
    "worker_threads",
    "zlib",
})
_JS_REQUIRE_SCAN = re.compile(
    r"""(?<![.\w$])\brequire\s*\(\s*(?P<quote>['"`])(?P<spec>[^'"`\r\n]+)(?P=quote)\s*\)"""
    r"""|'(?:\\.|[^'\\\r\n])*'|"(?:\\.|[^"\\\r\n])*"|`(?:\\.|[^`\\])*`|//[^\r\n]*|/\*[\s\S]*?\*/"""
)
_JS_STRIP_STRINGS_COMMENTS = re.compile(
    r"""'(?:\\.|[^'\\\r\n])*'|"(?:\\.|[^"\\\r\n])*"|`(?:\\.|[^`\\])*`|//[^\r\n]*|/\*[\s\S]*?\*/"""
)
_JS_CONST_DECL = re.compile(r"\bconst\s+([A-Za-z_$][\w$]*)\s*(?:=|\bof\b|\bin\b)")
_JS_MUTABLE_DECL = re.compile(r"\b(?:let|var)\s+([A-Za-z_$][\w$]*)")
_JS_DESTRUCTURE_DECL = re.compile(r"\b(?:const|let|var)\s*[\[{]([^\]}]*)[\]}]\s*=")
_JS_PARAM_LIST = re.compile(
    r"""\bfunction(?:\s*\*)?(?:\s+[A-Za-z_$][\w$]*)?\s*\(((?:[^()]|\([^()]*\))*)\)"""
    r"""|\(((?:[^()]|\([^()]*\))*)\)\s*=>"""
    r"""|(?<![.\w$])([A-Za-z_$][\w$]*)\s*=>"""
    r"""|\bcatch\s*\(\s*([A-Za-z_$][\w$]*)\s*\)"""
    r"""|\b(?!if\b|for\b|while\b|switch\b|catch\b)[A-Za-z_$][\w$]*\s*\(((?:[^()]|\([^()]*\))*)\)\s*\{"""
)
_JS_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
_JS_CONST_DECL_PREFIX = re.compile(r"\bconst\s+(?:[A-Za-z_$][\w$]*\s*=\s*[^;{}\r\n]+,\s*)*$")
_JS_MUTABLE_DECL_PREFIX = re.compile(r"\b(?:let|var)\s+(?:[A-Za-z_$][\w$]*(?:\s*=\s*[^;{}\r\n]+)?,\s*)*$")


def _has_js_const_reassignment(source: str) -> bool:
    cleaned = _JS_STRIP_STRINGS_COMMENTS.sub(
        lambda m: (
            "\n"
            if m.group(0).startswith("/") and "\n" in m.group(0)
            else (" " if m.group(0).startswith("/") else '""')
        ),
        source,
    )
    const_names = {m.group(1) for m in _JS_CONST_DECL.finditer(cleaned)}
    if not const_names:
        return False
    mutable_names = {m.group(1) for m in _JS_MUTABLE_DECL.finditer(cleaned)}
    for m in _JS_DESTRUCTURE_DECL.finditer(cleaned):
        mutable_names.update(_JS_IDENT.findall(m.group(1)))
    for m in _JS_PARAM_LIST.finditer(cleaned):
        for group in m.groups():
            if group:
                mutable_names.update(_JS_IDENT.findall(group))
    for ident in const_names - mutable_names:
        esc = re.escape(ident)
        if len(re.findall(rf"\bconst\s+{esc}\b", cleaned)) != 1:
            continue
        assign_re = re.compile(
            rf"(?<![.\w$]){esc}\s*(?P<op>=|\+=|-=|\*=|/=|%=|\*\*=|\?\?=|\|\|=|&&=)(?!=|>)"
            rf"|(?:\+\+|--)\s*(?<![.\w$]){esc}\b|\b{esc}(?![\w$])\s*(?:\+\+|--)"
        )
        reassigned = False
        for m in assign_re.finditer(cleaned):
            prefix = cleaned[: m.start()]
            if re.search(r"\.\s*$", prefix):
                continue
            if m.group("op") == "=":
                if _JS_MUTABLE_DECL_PREFIX.search(prefix):
                    reassigned = False
                    break
                if _JS_CONST_DECL_PREFIX.search(prefix):
                    continue
            reassigned = True
        if reassigned:
            return True
    return False


def _check_source_draft_static(rel_path: str, data: bytes, workspace_root: Path) -> str | None:
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "The last draft failed syntax validation."

    suffix = Path(rel_path).suffix.casefold()
    if suffix == ".py":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                compile(source, rel_path, "exec", dont_inherit=True)
                tree = ast.parse(source, filename=rel_path)
        except (SyntaxError, ValueError, RecursionError):
            return "The last draft failed syntax validation."

        bound: set[str] = set(_PYTHON_IMPLICIT_NAMES)
        loaded: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "*":
                        return None
                    bound.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(node.name)
            elif isinstance(node, ast.arg):
                bound.add(node.arg)
            elif isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Store):
                    bound.add(node.id)
                elif isinstance(node.ctx, ast.Load):
                    loaded.add(node.id)
            elif isinstance(node, ast.ExceptHandler):
                if node.name:
                    bound.add(node.name)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                bound.update(node.names)
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
                if node.name:
                    bound.add(node.name)
            elif isinstance(node, ast.MatchMapping):
                if node.rest:
                    bound.add(node.rest)
            elif _AST_TYPE_PARAM_NODES and isinstance(node, _AST_TYPE_PARAM_NODES):
                bound.add(node.name)
            elif _AST_TYPE_ALIAS_NODE is not None and isinstance(node, _AST_TYPE_ALIAS_NODE):
                if isinstance(node.name, ast.Name):
                    bound.add(node.name.id)
        if loaded - bound:
            return "The last draft failed static validation: undefined symbol referenced without importing or defining it."
        return None

    if suffix in {".js", ".cjs", ".mjs"}:
        has_package_json = False
        try:
            has_package_json = (workspace_root / "package.json").exists()
        except OSError:
            pass
        if not has_package_json:
            for match in _JS_REQUIRE_SCAN.finditer(source):
                spec = match.group("spec")
                if spec is None:
                    continue
                if match.group("quote") == "`" and "${" in spec:
                    continue
                if spec.startswith((".", "/", "node:")) or spec in _NODE_BUILTIN_MODULES:
                    continue
                return (
                    "The last draft failed static validation: external packages are unavailable; "
                    "use only built-in Node.js modules or plain JavaScript."
                )
        if _has_js_const_reassignment(source):
            return (
                "The last draft failed static validation: a constant variable is reassigned; "
                "declare mutable variables with let."
            )
    return None
