"""Layer 2 checks for references, assets, and dependencies across workspace files."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
import re
import warnings

from ._linker_common import (
    _CertificateLookup,
    _HTML_SUFFIXES,
    _JS_IDENT_RE,
    _JS_SUFFIXES,
    _backward_matching_paren,
    _certificate_from_source,
    _dedupe,
    _find_matching_delim,
    _html_relative_display_path,
    _line_start_offset,
    _norm_path,
    _resolve_html_asset_path,
    _source_line_at,
    _split_top_level,
)
from ._linker_python import _extract_python_certificate
from ._linker_web import (
    _HTMLDocumentAnalyzer,
    _JS_CONTINUATION_KEYWORDS,
    _analyze_html,
    _collect_js_local_declarations,
    _extract_binding_idents,
    _extract_css_selector_ids,
    _extract_js_certificate,
    _extract_js_param_bindings,
    _format_js_params_and_names,
    _iter_css_rules,
    _iter_js_declarators,
    _parse_js_rhs_function,
    _scan_js_expr_end,
    _scrub_css_preserve_structure,
    _scrub_javascript,
    _selector_targets_main,
    _selector_targets_root_element,
    _selector_targets_universal,
    _split_js_declarator_clause,
)
from .swarm_types import ArtifactCertificate, LayerVerdict, ModuleSpec


# Workspace collectors

def _collect_workspace_html_info(
    norm_files: Mapping[str, bytes],
    *,
    certificate_lookup: _CertificateLookup,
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
        cert = certificate_lookup(hp, norm_files[hp])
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


# Python imports, arity, and return-value contracts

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
    *,
    certificate_lookup: _CertificateLookup,
) -> list[str]:
    issues: list[str] = []
    cert_cache: dict[str, ArtifactCertificate] = {}
    arity_cache: dict[str, dict[str, _PyFunctionArity]] = {}

    def get_cert_and_arity(mod_path: str) -> tuple[ArtifactCertificate, dict[str, _PyFunctionArity]]:
        if mod_path not in cert_cache:
            raw = norm_files[mod_path]
            cert_cache[mod_path] = certificate_lookup(mod_path, raw)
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


# JavaScript imports, namespaces, and DOM contracts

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

_JS_BUILTIN_OBJECT_METHODS = frozenset({
    "toString",
    "valueOf",
    "hasOwnProperty",
    "isPrototypeOf",
    "propertyIsEnumerable",
    "toLocaleString",
})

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
            line_start = _line_start_offset(skeleton, i)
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
    *,
    certificate_lookup: _CertificateLookup,
) -> list[str]:
    issues: list[str] = []
    js_certs: dict[str, ArtifactCertificate] = {}
    for path, raw in norm_files.items():
        if path != target_norm and PurePosixPath(path).suffix.casefold() in _JS_SUFFIXES:
            js_certs[path] = certificate_lookup(path, raw)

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
        cert = js_certs.get(mod_path) or certificate_lookup(mod_path, norm_files[mod_path])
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
            call_line_no = _source_line_at(skeleton, call_start)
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
        target_cert = certificate_lookup(target_norm, norm_files[target_norm])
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
                    line_no = _source_line_at(skeleton, decl_pos)
                    issues.append(
                        f"Inline mock object '{up_stem}' at line {line_no} in '{target_file_display}' "
                        f"shadows upstream module '{up_path}'; import real exports via "
                        f"require('./{up_path}') instead of defining mock placeholders."
                    )

    if html_info is not None:
        modal_m = re.search(r"\b(?:window\s*\.\s*)?(confirm|prompt|alert)\s*\(", skeleton)
        if modal_m is not None:
            modal_line = _source_line_at(skeleton, modal_m.start())
            modal_fn = modal_m.group(1)
            issues.append(
                f"Blocking modal dialog call '{modal_fn}(...)' at line {modal_line} in '{target_file_display}'; "
                "remove all alert()/confirm()/prompt() calls, execute clear/reset/delete actions directly, and render status messages inline in DOM."
            )
        if upstream_namespaces and re.search(r"\bdocument\s*\.", no_comments):
            t_cert = certificate_lookup(target_norm, norm_files[target_norm])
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
            and not certificate_lookup(target_norm, norm_files[target_norm]).namespaces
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


@dataclass
class _JSDOMScope:
    start: int
    end: int
    parent: _JSDOMScope | None = None
    is_func_or_root: bool = False
    local_names: set[str] = field(default_factory=set)
    children: list[_JSDOMScope] = field(default_factory=list)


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

        line_no = _source_line_at(skeleton, m.start("dot"))
        children_fmt = ", ".join(f"'#{cid}'" for cid in destroyed)
        issues.append(
            f"Destructive DOM container overwrite in '{target_file_display}' at line {line_no}: "
            f"assigning '.{prop}' on '#{parent_id}' destroys its static child element(s) "
            f"({children_fmt}); update those child elements directly instead."
        )

    return issues


# HTML and CSS asset links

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
    *,
    certificate_lookup: _CertificateLookup,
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
            js_certs[jp] = certificate_lookup(jp, raw_js)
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


# Declared module dependencies

_DEPENDENCY_CERTIFICATE_EXTRACTORS = {
    ".py": _extract_python_certificate,
    **dict.fromkeys(_JS_SUFFIXES, _extract_js_certificate),
}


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
        return _certificate_from_source(dep_norm, norm_files[dep_norm], _DEPENDENCY_CERTIFICATE_EXTRACTORS)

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
