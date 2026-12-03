"""Pure source, path, and token helpers shared by the linker layers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from pathlib import Path, PurePosixPath
import posixpath
import re

from .swarm_types import ArtifactCertificate

_CertificateLookup = Callable[[str, bytes], ArtifactCertificate]
_TextCertificateExtractor = Callable[[str, str], ArtifactCertificate]

_JS_SUFFIXES = frozenset({".js", ".cjs", ".mjs"})

_HTML_SUFFIXES = frozenset({".html", ".htm"})

_JS_IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*")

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

_EXCLUDED_INPUT_TYPES = frozenset({"hidden", "submit", "button"})

_INTERACTIVE_HTML_TAGS = frozenset({"input", "select", "textarea", "button"})


def _norm_path(path: str) -> str:
    """Normalize a workspace path to POSIX separators and drop leading relative markers."""
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return ""
    return PurePosixPath(cleaned).as_posix()


def _dedupe(items: list[str] | Iterator[str]) -> tuple[str, ...]:
    """Return unique issues or names in their first-seen order."""
    return tuple(dict.fromkeys(items))


def _looks_like_unified_diff(text: str) -> bool:
    """Detect unified patches in place of complete source text."""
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


def _certificate_from_source(
    rel_path: str,
    content: bytes,
    extractors: Mapping[str, _TextCertificateExtractor],
) -> ArtifactCertificate:
    """Use a suffix-specific extractor, or return an empty certificate for unsupported languages."""
    suffix = Path(rel_path).suffix.casefold()
    if suffix == ".css":
        return ArtifactCertificate(path=rel_path, language="css")

    text = content.decode("utf-8", errors="replace").lstrip("\ufeff")
    extractor = extractors.get(suffix)
    if extractor is not None:
        return extractor(rel_path, text)
    return ArtifactCertificate(path=rel_path, language=suffix.lstrip(".") or "unknown")


def _source_line_at(text: str, offset: int) -> int:
    """Return the one-based line number at a zero-based source offset."""
    return text.count("\n", 0, offset) + 1


def _line_start_offset(text: str, offset: int) -> int:
    """Return the zero-based start offset of the line containing `offset`."""
    return text.rfind("\n", 0, offset) + 1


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
    """Split a scrubbed segment at separators outside parentheses, brackets, and braces."""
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


def _backward_matching_paren(skeleton: str, close_pos: int) -> int:
    """Find the opening parenthesis for `close_pos`, or return -1."""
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


def _resolve_html_asset_path(html_norm: str, raw_ref: str) -> str | None:
    """Resolve a local HTML asset reference, ignoring external and invalid references."""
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
    """Express a normalized asset path relative to the HTML entry for diagnostics."""
    html_dir = posixpath.dirname(html_norm)
    if not html_dir:
        return asset_norm
    return posixpath.relpath(asset_norm, html_dir)
