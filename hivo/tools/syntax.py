"""Syntax-only feedback for in-memory edit candidates."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess


_CSS_URL = re.compile(
    r"""(?<![\w\\@#-])url\([ \t\n]*(?:(?:\\[^\n]|[^ \t\n"'()\\])+[ \t\n]*)?\)""",
    re.IGNORECASE,
)


def _javascript_mode(path: Path, workspace_root: Path | None) -> str:
    if path.suffix.casefold() == ".mjs":
        return "module"
    if path.suffix.casefold() == ".cjs" or workspace_root is None or path.anchor:
        return "commonjs"

    try:
        root = workspace_root.resolve()
        directory = (root / path.parent).resolve()
        while directory.is_relative_to(root) and directory.name != "node_modules":
            manifest = (directory / "package.json").resolve()
            if not manifest.is_relative_to(root):
                break
            if manifest.is_file():
                package = json.loads(manifest.read_text(encoding="utf-8-sig"))
                if isinstance(package, dict) and package.get("type") == "module":
                    return "module"
                break
            if directory == root:
                break
            directory = directory.parent
    except (OSError, ValueError, RuntimeError):
        pass
    return "commonjs"


def _check_javascript(path: Path, content: str, workspace_root: Path | None) -> str | None:
    node = shutil.which("node")
    if node is None:
        return "JavaScript syntax check unavailable: Node.js executable not found on PATH."

    mode = _javascript_mode(path, workspace_root)
    # Do not let inherited Node options preload code or write coverage data.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("NODE_")}
    try:
        proc = subprocess.run(
            [node, f"--input-type={mode}", "--check", "-"],
            input=content.encode("utf-8"),
            capture_output=True,
            timeout=5,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return "JavaScript syntax check unavailable: Node.js timed out."
    except OSError:
        return "JavaScript syntax check unavailable: could not start Node.js."
    except UnicodeEncodeError:
        return "JavaScript syntax check failed: source is not valid UTF-8 text."
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        message = output[:500] or f"Node.js exited with code {proc.returncode}"
        return f"JavaScript syntax check failed: {message}"
    return None


def _check_css(content: str) -> str | None:
    content = content.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
    openings: list[int] = []
    quote = None
    quote_line = 0
    line = 1
    i = 0
    while i < len(content):
        ch = content[i]
        if ch == "\\":
            i += 1
            if i < len(content) and content[i] == "\n":
                line += 1
        elif quote is not None:
            if ch == quote:
                quote = None
            elif ch == "\n":
                return f"CSS syntax error at line {quote_line}: unterminated string"
        elif ch == "/" and content.startswith("/*", i):
            end = content.find("*/", i + 2)
            if end == -1:
                return f"CSS syntax error at line {line}: unterminated comment"
            line += content.count("\n", i, end)
            i = end + 1
        elif ch in "uU" and (url := _CSS_URL.match(content, i)):
            line += content.count("\n", i, url.end())
            i = url.end() - 1
        elif ch in "\"'":
            quote = ch
            quote_line = line
        elif ch == "{":
            openings.append(line)
        elif ch == "}":
            if not openings:
                return f"CSS syntax error at line {line}: unexpected '}}'"
            openings.pop()
        elif ch == "\n":
            line += 1
        i += 1
    if quote is not None:
        return f"CSS syntax error at line {quote_line}: unterminated string"
    if openings:
        return f"CSS syntax error at line {openings[-1]}: missing '}}' for '{{'"
    return None


def check_syntax(rel_posix: str, content: str, *, workspace_root: Path | None = None) -> str | None:
    """Report syntax failures or unavailable checkers; return None for valid or unsupported files."""
    path = Path(rel_posix)
    suffix = path.suffix.casefold()
    if suffix == ".py":
        try:
            ast.parse(content, filename=rel_posix)
        except SyntaxError as exc:
            line_info = f"line {exc.lineno}" if exc.lineno else "unknown line"
            return f"Python SyntaxError at {line_info}: {exc.msg}"
    elif suffix == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            return f"JSONDecodeError at line {exc.lineno}, col {exc.colno}: {exc.msg}"
    elif suffix in {".js", ".mjs", ".cjs"}:
        return _check_javascript(path, content, workspace_root)
    elif suffix == ".css":
        return _check_css(content)
    return None
