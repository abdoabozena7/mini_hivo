"""Deterministic Layer 1 and Layer 2 linker facade and spec alignment gate."""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
import html
from html.parser import HTMLParser
from pathlib import PurePosixPath
import re
from typing import Any

from hivo.tools.syntax import check_syntax

from . import _linker_common, _linker_cross_module, _linker_python, _linker_web
from ._linker_common import (
    _EXCLUDED_INPUT_TYPES,
    _HTML_SUFFIXES,
    _INTERACTIVE_HTML_TAGS,
    _JS_SUFFIXES,
    _certificate_from_source,
    _dedupe,
    _looks_like_unified_diff,
    _norm_path,
)
from ._linker_cross_module import verify_declared_module_dependencies
from .swarm_types import ArtifactCertificate, LayerVerdict
from .swarm_types import ModuleSpec as ModuleSpec

__all__ = [
    "extract_artifact_certificate",
    "format_certificate_summary",
    "verify_compositional_links",
    "verify_declared_module_dependencies",
    "verify_spec_certificate_alignment",
]

_MAX_SUMMARY_CHARS = 800
_PURE_NOTE = "returns new value; caller must capture return value"
_CERTIFICATE_EXTRACTORS = {
    ".py": _linker_python._extract_python_certificate,
    **dict.fromkeys(_JS_SUFFIXES, _linker_web._extract_js_certificate),
    **dict.fromkeys(_HTML_SUFFIXES, _linker_web._extract_html_certificate),
}
_LINKER_MODULES = (_linker_common, _linker_python, _linker_web, _linker_cross_module)
_CERTIFICATE_LOOKUP_HELPERS = frozenset({
    "_check_html_cross_file_links",
    "_check_js_cross_file_links",
    "_check_js_out_of_scope_references",
    "_check_js_undeclared_bare_calls",
    "_check_js_undeclared_identifiers",
    "_check_python_cross_file_links",
    "_collect_js_declared_identifiers",
    "_collect_workspace_html_info",
})


def __getattr__(name: str) -> Any:
    """Keep moved private helpers importable without introducing a reverse linker dependency."""
    if name.startswith("_") and not name.startswith("__"):
        for module in _LINKER_MODULES:
            if name in vars(module):
                helper = getattr(module, name)
                if name in _CERTIFICATE_LOOKUP_HELPERS:
                    return partial(helper, certificate_lookup=extract_artifact_certificate)
                return helper
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Include moved private helpers in facade introspection."""
    return sorted(set(globals()).union(
        name for module in _LINKER_MODULES for name in vars(module)
        if name.startswith("_") and not name.startswith("__")
    ))


def extract_artifact_certificate(rel_path: str, content: bytes) -> ArtifactCertificate:
    """Extract a deterministic static interface, purity, and DOM certificate from `content`."""
    return _certificate_from_source(rel_path, content, _CERTIFICATE_EXTRACTORS)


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


def _reject_source(target_file: str, issue: str) -> tuple[LayerVerdict, LayerVerdict]:
    return (
        LayerVerdict(layer="layer1_syntax", passed=False, issues=(issue,), target_file=target_file),
        LayerVerdict(layer="layer2_linker", passed=True, issues=(), target_file=target_file),
    )


def verify_compositional_links(
    files: Mapping[str, bytes],
    target_file: str,
) -> tuple[LayerVerdict, LayerVerdict]:
    """Run deterministic Layer 1 (syntax/structural) and Layer 2 (compositional linker) checks."""
    norm_files: dict[str, bytes] = {_norm_path(k): v for k, v in files.items()}
    target_norm = _norm_path(target_file)
    if target_norm not in norm_files:
        return _reject_source(target_file, f"Target file '{target_file}' is missing from files.")

    try:
        decoded = norm_files[target_norm].decode("utf-8")
    except UnicodeDecodeError as exc:
        return _reject_source(target_file, f"File '{target_file}' is not valid UTF-8: {exc}")

    text = decoded.lstrip("\ufeff")
    if not text.strip():
        return _reject_source(target_file, f"File '{target_file}' is empty.")
    if _looks_like_unified_diff(text):
        return _reject_source(target_file, f"File '{target_file}' contains a unified diff patch instead of complete source.")

    suffix = PurePosixPath(target_norm).suffix.casefold()
    l1_issues: list[str] = []
    l2_issues: list[str] = []
    syntax_err = check_syntax(target_norm, text, workspace_root=None)
    if syntax_err is not None:
        l1_issues.append(_linker_web._clean_node_syntax_error(syntax_err) if suffix in _JS_SUFFIXES else syntax_err)

    if suffix == ".py" and syntax_err is None:
        py_tree, py_issues = _linker_python._check_python_layer1(target_file, text)
        l1_issues.extend(py_issues)
        if py_tree is not None:
            l2_issues.extend(_linker_cross_module._check_python_cross_file_links(
                norm_files, target_norm, py_tree, certificate_lookup=extract_artifact_certificate,
            ))
    elif suffix in _JS_SUFFIXES:
        no_comments, skeleton = _linker_web._scrub_javascript(text)
        l1_issues.extend(_linker_web._check_js_layer1(
            no_comments, skeleton, target_file, norm_files, certificate_lookup=extract_artifact_certificate,
        ))
        html_info = _linker_cross_module._collect_workspace_html_info(
            norm_files, certificate_lookup=extract_artifact_certificate,
        )
        l2_issues.extend(_linker_cross_module._check_js_cross_file_links(
            norm_files=norm_files,
            target_norm=target_norm,
            target_file_display=target_file,
            no_comments=no_comments,
            skeleton=skeleton,
            html_info=html_info,
            certificate_lookup=extract_artifact_certificate,
        ))
    elif suffix in _HTML_SUFFIXES:
        _, html_analyzer = _linker_web._analyze_html(target_file, text)
        l1_issues.extend(_linker_web._check_html_layer1(text, html_analyzer))
        l2_issues.extend(_linker_cross_module._check_html_cross_file_links(
            norm_files=norm_files,
            target_norm=target_norm,
            target_file_display=target_file,
            analyzer=html_analyzer,
            certificate_lookup=extract_artifact_certificate,
        ))
    elif suffix == ".css" and syntax_err is None:
        l1_issues.extend(_linker_web._check_css_layer1(text, target_file))
        html_info = _linker_cross_module._collect_workspace_html_info(
            norm_files, certificate_lookup=extract_artifact_certificate,
        )
        dynamic_js_ids = _linker_cross_module._collect_workspace_dynamic_js_ids(norm_files)
        l2_issues.extend(_linker_cross_module._check_css_cross_file_links(
            css_text=text,
            target_file_display=target_file,
            html_info=html_info,
            dynamic_js_ids=dynamic_js_ids,
        ))

    dedup_l1 = _dedupe(l1_issues)
    dedup_l2 = _dedupe(l2_issues)
    return (
        LayerVerdict("layer1_syntax", not dedup_l1, dedup_l1, target_file),
        LayerVerdict("layer2_linker", not dedup_l2, dedup_l2, target_file),
    )


# Spec-to-certificate alignment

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
