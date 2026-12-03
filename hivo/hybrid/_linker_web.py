"""JavaScript, HTML, and CSS Layer 1 certificate and structural analysis."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import PurePosixPath
import re
from types import MappingProxyType

from ._linker_common import (
    _CertificateLookup,
    _EXCLUDED_INPUT_TYPES,
    _IMPURE_FUNC_NAME_PREFIXES,
    _INTERACTIVE_HTML_TAGS,
    _JS_IDENT_RE,
    _JS_SUFFIXES,
    _backward_matching_paren,
    _dedupe,
    _find_matching_delim,
    _line_start_offset,
    _source_line_at,
    _split_top_level,
)
from .swarm_types import ArtifactCertificate


# JavaScript lexical analysis, certificates, and structural checks

_JS_IMPURE_EFFECT_RE = re.compile(
    r"\b(?:fs|document|console|process)\s*\."
    r"|\b(?:writeFileSync|renameSync|unlinkSync|localStorage|sessionStorage)\b"
    r"|\b(?:fetch|open|print|Path)\s*\("
    r"|\.\s*(?:write_|write\s*\(|unlink\s*\(|replace\s*\()"
)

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
    *,
    certificate_lookup: _CertificateLookup,
) -> set[str]:
    declared = _collect_js_local_declarations(skeleton)

    # 6. Attached/upstream `globalThis` / `window` namespaces across workspace JS modules.
    for path, raw in norm_files.items():
        if PurePosixPath(path).suffix.casefold() in _JS_SUFFIXES:
            cert = certificate_lookup(path, raw)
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
    *,
    certificate_lookup: _CertificateLookup,
) -> list[str]:
    declared = _collect_js_declared_identifiers(skeleton, norm_files, certificate_lookup=certificate_lookup)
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
    *,
    certificate_lookup: _CertificateLookup,
) -> list[str]:
    declared = _collect_js_declared_identifiers(skeleton, norm_files, certificate_lookup=certificate_lookup)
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
            line_no = _source_line_at(skeleton, decl_pos)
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
            line_no = _source_line_at(skeleton, decl_pos)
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
            line_no = _source_line_at(skeleton, lm.start())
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
        line_start = _line_start_offset(skeleton, k)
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
    *,
    certificate_lookup: _CertificateLookup,
) -> list[str]:
    """Check lexical block-tree scoping for `const`/`let` and function-scope for `var`/parameters."""
    n = len(skeleton)
    if n == 0:
        return []

    upstream_namespaces: set[str] = set()
    for path, raw in norm_files.items():
        if PurePosixPath(path).suffix.casefold() in _JS_SUFFIXES:
            cert = certificate_lookup(path, raw)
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
            line_start = _line_start_offset(skeleton, j)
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

        line_no = _source_line_at(skeleton, id_start)
        issues.append(
            f"Out-of-scope identifier '{ident}' in '{target_file_display}' at line {line_no}: "
            f"'{ident}' is declared with const/let inside a separate block/function and is "
            "undefined in this scope."
        )

    return list(_dedupe(issues))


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


def _check_js_layer1(
    no_comments: str,
    skeleton: str,
    target_file_display: str,
    norm_files: Mapping[str, bytes],
    *,
    certificate_lookup: _CertificateLookup,
) -> list[str]:
    """Run the ordered JavaScript structural checks on the already scrubbed source."""
    issues = _check_js_external_requires(no_comments, norm_files)
    issues.extend(_check_js_builtin_require_shadowing(skeleton))
    issues.extend(_check_js_switch_redeclarations(skeleton))
    issues.extend(_check_js_const_reassignments(skeleton))
    issues.extend(_check_js_tdz_self_references(skeleton, target_file_display))
    issues.extend(_check_js_uninitialized_let_deref(skeleton, target_file_display))
    issues.extend(_check_js_dead_empty_sets(skeleton, target_file_display))
    issues.extend(_check_js_process_argv_bounds(skeleton, target_file_display))
    for check in (
        _check_js_undeclared_bare_calls,
        _check_js_undeclared_identifiers,
        _check_js_out_of_scope_references,
    ):
        issues.extend(check(skeleton, target_file_display, norm_files, certificate_lookup=certificate_lookup))
    return issues


# HTML document analysis, certificates, and structural checks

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

_JS_SCRIPT_MIME_TYPES = frozenset({
    "",
    "module",
    "text/javascript",
    "application/javascript",
    "application/ecmascript",
    "text/ecmascript",
})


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


def _extract_html_certificate(rel_path: str, text: str) -> ArtifactCertificate:
    """Extract the certificate without retaining the HTML parser state."""
    cert, _ = _analyze_html(rel_path, text)
    return cert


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


# CSS rules, selectors, and structural checks

_CSS_NESTED_RULE_AT_KEYWORDS = frozenset({
    "@media",
    "@supports",
    "@layer",
    "@container",
    "@scope",
    "@document",
})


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
