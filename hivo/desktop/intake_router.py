"""Compile desktop prompts into scoped plans; classify actions without executing them."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import stat
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from threading import RLock
from typing import Literal
from uuid import uuid4

from .protocol import (
    APPROVAL_POLICIES,
    ROUTING_MODES,
    ApprovalPolicy,
    ApprovalRequestRecord,
    ApprovalTargetType,
    PlanSnapshot,
    PlanTaskItem,
    RoutingMode,
    VerificationStatus,
    canonical_json,
    sha256_hex,
)


@dataclass(frozen=True, kw_only=True)
class _GateDecision:
    approval_requests: tuple[ApprovalRequestRecord, ...] = ()
    blocked_reason: str | None = None

    @property
    def requires_approval(self) -> bool:
        return bool(self.approval_requests)

    @property
    def approval_request(self) -> ApprovalRequestRecord | None:
        return self.approval_requests[0] if self.approval_requests else None

    @property
    def approval_target_type(self) -> ApprovalTargetType | None:
        return self.approval_request.target_type if self.approval_request else None


@dataclass(frozen=True)
class RouteDecision(_GateDecision):
    requested_mode: RoutingMode
    effective_mode: RoutingMode
    approval_policy: ApprovalPolicy
    allowed_mutation_files: tuple[str, ...] = ()
    plan: PlanSnapshot | None = None
    already_verified: bool = False

    @property
    def verification_status(self) -> VerificationStatus:
        return "already_verified" if self.already_verified else "not_run"


@dataclass(frozen=True)
class ActionApprovalDecision(_GateDecision):
    @property
    def allowed(self) -> bool:
        return self.blocked_reason is None and not self.requires_approval


class _Blocked(ValueError):
    pass


def _workspace_root(path: Path) -> Path:
    try:
        root = path.resolve(strict=True)
        if root.is_dir():
            return root
    except (OSError, ValueError, RuntimeError):
        pass
    raise _Blocked("WORKSPACE_UNAVAILABLE")


def _path_key(path: str) -> str:
    return os.path.normcase(path).replace("\\", "/")


def _unique_files(files: Iterable[str]) -> tuple[str, ...]:
    return tuple({_path_key(name): name for name in files}.values())


_WINDOWS_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\..*)?", re.I)
_PROTECTED_NAMES = frozenset({".env", ".git", ".ssh", ".aws"})


def _assert_unprotected(path: Path) -> None:
    if any(part.casefold() in _PROTECTED_NAMES or part.casefold().startswith(".env.") for part in path.parts):
        raise _Blocked("PROTECTED_PATH")


def _relative_path(root: Path, raw: str) -> str:
    text = raw.replace("\\", "/")
    windows = PureWindowsPath(raw)
    path = Path(text)
    if (not raw or "\0" in raw or text.startswith(("//?/", "//./", "~/"))
            or text.casefold().startswith("file:") or raw.startswith("\\") and not windows.drive
            or windows.drive and not path.is_absolute()
            or any(part not in {".", ".."} and (
                any(ord(char) < 32 or char in '<>:"|?*' for char in part)
                or part.endswith((".", " ")) or _WINDOWS_DEVICE.fullmatch(part)
            ) for part in windows.parts if part != windows.anchor)):
        raise _Blocked("PATH_OUTSIDE_WORKSPACE")
    candidate = root / path
    try:
        lexical = Path(os.path.abspath(candidate)).relative_to(root)
    except ValueError as exc:
        raise _Blocked("PATH_OUTSIDE_WORKSPACE") from exc
    _assert_unprotected(lexical)
    try:
        resolved = candidate.resolve().relative_to(root)
    except (OSError, ValueError, RuntimeError) as exc:
        raise _Blocked("PATH_OUTSIDE_WORKSPACE") from exc
    _assert_unprotected(resolved)
    if lexical != resolved:
        raise _Blocked("UNSAFE_TARGET")
    return resolved.as_posix()


def _file_state(root: Path, name: str) -> str | None:
    path = root / _relative_path(root, name)
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise _Blocked("TARGET_NOT_FILE")
        if info.st_nlink > 1:
            raise _Blocked("UNSAFE_TARGET")
        with path.open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Blocked("TARGET_UNAVAILABLE") from exc


def _scope(tasks: Iterable[PlanTaskItem]) -> tuple[str, ...]:
    return _unique_files(name for task in tasks for name in task.target_files)


def _fingerprints(root: Path, names: Iterable[str]) -> dict[str, str | None]:
    return {_path_key(name): _file_state(root, name) for name in names}


def _workspace_hash(root: Path, contents: dict[str, str | None]) -> str:
    # Approvals bind the selected workspace and the bytes/existence of scoped files.
    return sha256_hex(canonical_json({"root": _path_key(root.as_posix()), "files": contents}))


def _plan_hash(goal: str, tasks: tuple[PlanTaskItem, ...], revision: int) -> str:
    return sha256_hex(canonical_json({
        "goal": goal,
        "revision": revision,
        "tasks": [{
            "task_id": task.task_id,
            "title": task.title,
            "description": task.description,
            "target_files": task.target_files,
            "depends_on": task.depends_on,
            "acceptance_criteria": task.acceptance_criteria,
        } for task in tasks],
    }))


_Operation = Literal["Create", "Update", "Delete"]


@dataclass(frozen=True)
class _IntakeScope:
    policy: ApprovalPolicy
    operation: _Operation
    original_contents: dict[str, str | None]


@dataclass(frozen=True)
class _PlanState:
    snapshot: PlanSnapshot
    root: Path
    files: tuple[str, ...]
    contents: dict[str, str | None]
    intake: _IntakeScope | None = None
    already_verified: bool = False


class PlanApprovalAuthority:
    """Keep current plan revisions and explicit sign-offs for the run."""

    def __init__(self) -> None:
        self._plans: dict[str, _PlanState] = {}
        self._lock = RLock()

    def _save(self, plan_id: str, goal: str, tasks: Iterable[PlanTaskItem], root: Path,
              revision: int, intake: _IntakeScope | None = None) -> _PlanState:
        items = tuple(replace(task, target_files=_unique_files(
            _relative_path(root, name) for name in task.target_files)) for task in tasks)
        dependencies = {task.task_id: set(task.depends_on) for task in items}
        if not items or len(dependencies) != len(items) or "" in dependencies:
            raise ValueError("Plan must have uniquely identified tasks")
        resolved: set[str] = set()
        while dependencies:
            ready = {task for task, prerequisites in dependencies.items() if prerequisites <= resolved}
            if not ready:
                raise ValueError("Plan task dependencies must be known and acyclic")
            resolved.update(ready)
            for task in ready:
                del dependencies[task]
        files = _scope(items)
        if not files:
            raise ValueError("Plan must contain at least one scoped file")
        contents = _fingerprints(root, files)
        snapshot = PlanSnapshot(plan_id, goal, items, _plan_hash(goal, items, revision),
                                _workspace_hash(root, contents), revision, False)
        state = self._plans[plan_id] = _PlanState(snapshot, root, files, contents, intake)
        return state

    def create_plan(self, goal: str, tasks: Iterable[PlanTaskItem], workspace_root: Path) -> PlanSnapshot:
        with self._lock:
            return self._save(uuid4().hex, goal, tasks, _workspace_root(workspace_root), 1).snapshot

    def _compile(self, goal: str, tasks: tuple[PlanTaskItem, ...], root: Path, policy: ApprovalPolicy,
                 operation: _Operation) -> _PlanState:
        with self._lock:
            state = self._save(uuid4().hex, goal, tasks, root, 1)
            state = replace(state, intake=_IntakeScope(policy, operation, state.contents))
            self._plans[state.snapshot.plan_id] = state
            return state

    def _current(self, plan: PlanSnapshot, root: Path) -> _PlanState:
        state = self._plans.get(plan.plan_id)
        if (state is None or state.root != root or state.snapshot.revision != plan.revision
                or state.snapshot.plan_hash != plan.plan_hash
                or state.snapshot.workspace_state_hash != plan.workspace_state_hash
                or _plan_hash(plan.goal, plan.tasks, plan.revision) != plan.plan_hash):
            raise _Blocked("STALE_PLAN")
        if state.already_verified:
            raise _Blocked("ALREADY_VERIFIED")
        return state

    def approve_plan(self, plan: PlanSnapshot, workspace_root: Path, *, expected_plan_hash: str,
                     expected_workspace_state_hash: str) -> PlanSnapshot:
        """Record an explicit decision for exactly the plan and disk state presented for review."""
        root = _workspace_root(workspace_root)
        with self._lock:
            state = self._current(plan, root)
            if (plan.plan_hash, plan.workspace_state_hash) != (expected_plan_hash, expected_workspace_state_hash):
                raise ValueError("Approval does not match the reviewed plan and workspace hashes")
            if _fingerprints(root, state.files) != state.contents:
                raise ValueError("Workspace state changed since the plan was compiled")
            approved = replace(state.snapshot, approved=True)
            self._plans[plan.plan_id] = replace(state, snapshot=approved)
            return approved

    def revise_plan(self, plan: PlanSnapshot, workspace_root: Path, *, tasks: Iterable[PlanTaskItem],
                    goal: str | None = None) -> PlanSnapshot:
        """Replace the current version; older snapshots and sign-offs no longer authorize actions."""
        root = _workspace_root(workspace_root)
        with self._lock:
            current = self._current(plan, root)
            return self._save(plan.plan_id, plan.goal if goal is None else goal,
                              tasks, root, plan.revision + 1, current.intake).snapshot

    def is_approved(self, plan: PlanSnapshot, workspace_root: Path) -> bool:
        """Return current version sign-off, not whether scoped files remain unmodified."""
        with self._lock:
            try:
                return self._current(plan, _workspace_root(workspace_root)).snapshot.approved
            except _Blocked:
                return False


# Teh marbuta is folded into heh because it is routinely typed either way. Every pattern below
# matches this normalized text, so spell such words with the heh form.
_ARABIC = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ـ": None})


def _language(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", text)
                   if not unicodedata.combining(char)).translate(_ARABIC).casefold()


_POLITE = (
    r"please|kindly|(?:can|could|would|will) you|i (?:want|need) you to|i['’]d like you to|"
    r"من فضلك|لو سمحت|هل (?:يمكنك|ممكن)|ممكن|عايزك|عاوزك|عايز|عاوز|ابغاك|بدي|اريد(?: منك)? ان|اريد"
)
_CREATE_VERBS = (
    r"create|write|generate|make|build|scaffold|implement|design|save|"
    r"اعمل(?:ي|لنا)?|تعمل(?:ي)?|عمل|انش(?:اء|ي|ئ|ا)|تنشئ|اكتب(?:ي)?|تكتب(?:ي)?|"
    r"سوي|جهز|ابن(?:ي)?|اصنع|صمم|نفذ"
)
_UPDATE_VERBS = (
    r"add|update|edit|modify|fix|change|refactor|improve|replace|extend|"
    r"اضف|اضافه|ضيف|تضيف|زود|عدل|تعدل|تعديل(?:ات)?|اكمل|كمل|حدث|تحدث|اصلح|تصلح|غير|تغير|حسن|استبدل"
)
_DELETE_VERBS = r"delete|remove|احذف|تحذف|امسح|شيل|تشيل"
_PREFIX = re.compile(rf"^(?:{_POLITE})\b[\s,،:]*")
_CREATE = re.compile(rf"^(?:{_CREATE_VERBS})\b")
_UPDATE = re.compile(rf"^(?:{_UPDATE_VERBS})\b")
# "make an edit" must be tested before the generic make/create verbs claim it.
_EDIT_COMPOUND = re.compile(
    r"^(?:اعمل(?:ي|لنا)?|تعمل(?:ي)?|عمل|نفذ)\s+(?:تعديل|تحديث|تغيير|تحسين|اصلاح)(?:ات)?\b"
)
_ADD_FILE = re.compile(
    r"^(?:add (?:(?!(?:to|in|into|inside|within)\b)[\w-]+ ){0,7}(?:file|page)|"
    r"(?:اضف|اضافه|ضيف|تضيف) (?:ملف(?:ا)?|صفحه))\b"
)
_DELETE = re.compile(rf"^(?:{_DELETE_VERBS})\b")
# A scoping clause such as "In app.py," or "في app.js" may precede the action verb. It is
# removed only when an action verb follows, so descriptive or interrogative text is left alone.
_FILE_REFERENCE = r"[`\"'“«]?[\w.@~+$/\\-]*\.[^\W\d_][\w-]{0,15}[`\"'”»]?"
_CLAUSE_START = r"^(?:in|inside|within|on|at|for|في|داخل|علي)\s+"
_ACTION_AHEAD = rf"(?=(?:(?:{_POLITE})\b[\s,،:]*)*(?:{_CREATE_VERBS}|{_UPDATE_VERBS}|{_DELETE_VERBS})\b)"
_CONTEXT_CLAUSE = re.compile(
    rf"{_CLAUSE_START}(?:(?:the|this|file|folder|directory|ملف|الملف|المجلد)\s+)*{_FILE_REFERENCE}"
    rf"(?:\s+(?:file|ملف))?[\s,،:;]*{_ACTION_AHEAD}"
    rf"|{_CLAUSE_START}[^,،:;\r\n]{{1,60}}[,،:;]\s*{_ACTION_AHEAD}"
)
_INSPECT = re.compile(r"\b(?:files|directory|folder|repository|repo|project|workspace|code|codebase|"
                      r"ملفات|مجلد|مشروع|المشروع|الكود|كود|هيكل|المستودع)\b")
_HTML = re.compile(r"\b(?:html5?|web\s*page|web\s*site|landing page|صفحه|موقع)\b")
_HELLO_WORLD = re.compile(r"\b(?:hello[\s,–-]+world|(?:اهلا|مرحبا|هلا|سلام)\s+(?:ب?العالم))\b")
_TODO = re.compile(r"\b(?:todo|to-do|task list|(?:ل|ال)?قائمه (?:ال)?مهام|تودو(?:ويب)?)\b")
_WEB_APP = re.compile(r"\b(?:web\s+(?:app|application|project)|(?:تطبيق|مشروع)\s+(?:ويب|الويب)|تطبيق\s+تودو)\b")
_ONE_FILE = re.compile(r"\b(?:(?:one|single)[ -](?:html )?file|self-contained|ملف(?:ا)?(?: html)? واحد)\b")
_PYTHON = re.compile(r"\b(?:python|بايثون|بيثون)\b")
_PACKAGE = re.compile(r"\b(?:package|حزمه)\b")
_CLI = re.compile(r"\b(?:cli|command[- ]line|سطر الاوامر|واجهه اوامر)\b")
_FILTER = re.compile(r"\b(?:filter(?:ing)?|فلتر(?:ه)?|تصفيه|تصفى|ترشيح)\b")
_RELOAD = re.compile(r"\b(?:reload(?:ing)?|refresh(?:ing)?|localstorage|اعاده (?:تحميل|التحميل)|"
                     r"تحديث الصفحه|رفرش|ريلود)\b")
_TOKEN = re.compile(r'''`([^`\r\n]+)`|"([^"\r\n]+)"|“([^”\r\n]+)”|«([^»\r\n]+)»|'''
                    r'''(?<!\w)'([^'\r\n]+)'(?!\w)|([^\s`"'(),;!?<>{}\[\]=،؛؟“”«»]+)''')
_FILE_NAME = re.compile(r"[\w.@~+$-][\w.@~+$ -]*\.[^\W\d_][\w-]{0,15}", re.UNICODE)
_DRIVE_ONLY = re.compile(r"[A-Za-z]:")
# An Arabic conjunction or preposition (و، ف، ب) is written attached to the following word.
_ATTACHED_ASCII_FILE = re.compile(r"[وفب]([A-Za-z0-9_][A-Za-z0-9_./\\@~+$-]*\.[A-Za-z][A-Za-z0-9_-]{0,15})")
_SPECIAL_NAMES = frozenset({".env", ".gitignore", ".editorconfig", "dockerfile", "makefile", "readme", "license"})
_TECH_NAMES = frozenset({"node.js", "next.js", "vue.js", "nuxt.js", "react.js"})
_REFERENCE = re.compile(
    r"(?:\b(?:don't|don’t|do not|without) (?:touching|changing|editing|writing|modifying|touch|change|edit|"
    r"write|modify|overwrite)|\b(?:read|from|using|based on|preserving|preserve|leave|refer to)|"
    r"(?:من غير|بدون|لا) (?:ما )?(?:تعديل|تعدل|لمس)|"
    r"\b(?:من|اقرا))\s+(?:(?:the file|file|ملف)\s+)?$"
)
_NAMED_FILE = re.compile(r"(?:\bfile (?:named|called)|\bملف(?:ا)? (?:باسم|اسمه))\s+$")
_CONTENT = re.compile(r"\b(?:containing|contains|saying|says|with (?:the )?text|بيعرض|بيقول|بتقول|يعرض)\s+$")
_EXPLANATION = re.compile(
    r"^(?:write|create|generate) (?:me )?(?:(?:an?|the) )?"
    r"(?:explanation|summary|walkthrough|answer|(?:\w+ ){0,2}snippet)\b"
    r"|^(?:اكتب|اعمل) (?:شرح(?:ا)?|ملخص(?:ا)?|اجابه)\b"
)


def _looks_absolute_or_up(path: str) -> bool:
    text = path.replace("\\", "/")
    return (len(text) > 1 and text.startswith(("/", "~/")) or ".." in text.split("/")
            or bool(re.match(r"^[A-Za-z]:\S|^file:", text, re.I)))


def _bare_token(token: str, root: Path | None = None) -> str:
    """Drop sentence punctuation and an attached Arabic conjunction before an ASCII filename."""
    token = token.rstrip(".:")
    attached = _ATTACHED_ASCII_FILE.fullmatch(token)
    if attached:
        if root is not None:
            try:
                if (root / _relative_path(root, token)).exists():
                    return token
            except _Blocked:
                pass
        return attached[1]
    return token


def _prompt_files(prompt: str, root: Path) -> tuple[str, ...]:
    targets: list[str] = []
    for match in _TOKEN.finditer(prompt):
        bare = match[6]
        token = _bare_token(bare, root) if bare and bare != ".." else next(part for part in match.groups() if part)
        prefix = _language(prompt[max(0, match.start() - 70):match.start()])
        closing_tag = bare and prefix.endswith("<") and token.startswith("/") and prompt[match.end():match.end() + 1] == ">"
        if _CONTENT.search(prefix) or closing_tag or re.match(r"^(?!file:)[a-z][a-z0-9+.-]+://", token, re.I):
            continue
        leaf = token.replace("\\", "/").rsplit("/", 1)[-1]
        named = _NAMED_FILE.search(prefix) is not None
        file_like = (leaf.casefold() in _SPECIAL_NAMES or bool(_FILE_NAME.fullmatch(leaf))
                     or named and bool(re.fullmatch(r"[\w. +@~-]+", leaf)))
        if (not file_like and not _looks_absolute_or_up(token)
                or bare and token.casefold() in _TECH_NAMES and not named):
            continue
        path = _relative_path(root, token)
        if file_like and not _REFERENCE.search(prefix):
            targets.append(path)
    return _unique_files(targets)


def _existing_or_first(root: Path, names: tuple[str, ...]) -> str:
    for name in names:
        try:
            relative = _relative_path(root, name)
            if (root / relative).is_file():
                return relative
        except _Blocked:
            continue
    return names[0]


def _infer_files(text: str, root: Path, *, create: bool, single_file: bool) -> tuple[str, ...]:
    if create and _PYTHON.search(text) and _PACKAGE.search(text) and not single_file:
        named = re.search(r"\b(?:named|called|باسم)\s+[`\"'“«]?([a-z_]\w*)", text)
        name = named[1] if named else "app"
        module = f"src/{name}"
        return ("pyproject.toml", f"{module}/__init__.py", f"{module}/cli.py") if _CLI.search(text) else (
            "pyproject.toml", f"{module}/__init__.py")
    if create and (_WEB_APP.search(text) or _TODO.search(text)) and not single_file:
        return "index.html", "styles.css", "app.js"
    if not create and _TODO.search(text):
        return (_existing_or_first(root, ("app.js", "script.js", "main.js", "todo.js", "src/App.tsx", "index.html")),)
    if _HTML.search(text) or _WEB_APP.search(text) or _TODO.search(text):
        return ("hello.html" if _HELLO_WORLD.search(text) else "index.html",)
    if _CLI.search(text) or "--json" in text:
        return ("cli.py" if create else _existing_or_first(root, ("cli.py", "app.py", "main.py")),)
    if _PYTHON.search(text):
        return ("app.py",)
    for pattern, filename in (
        (r"\b(?:javascript|جافاسكريبت)\b", "app.js"),
        (r"\bcss\b", "styles.css"),
        (r"\bjson\b", "data.json"),
        (r"\b(?:markdown|readme)\b", "README.md"),
        (r"\b(?:text file|ملف نصي)\b", "notes.txt"),
    ):
        if re.search(pattern, text):
            return (filename,)
    if create and re.search(r"\b(?:file|ملف(?:ا)?)\b", text) and re.search(
            r"\b(?:say|says|contains|containing|displays?|بيقول|بتقول|بيكتب|يعرض|فيه)\b", text):
        return ("notes.txt",)
    return ()


def _compile_tasks(prompt: str, text: str, names: tuple[str, ...], verb: _Operation) -> tuple[PlanTaskItem, ...]:
    task_ids = {name: f"task-{index}" for index, name in enumerate(names, 1)}
    html = next((name for name in names if name.casefold().endswith((".html", ".htm"))), None)
    criteria: list[str] = []
    if _RELOAD.search(text):
        criteria.append("Saved task state persists after a page reload or refresh." if _TODO.search(text)
                        else "Requested state persists after a reload or refresh.")
    if _FILTER.search(text):
        criteria.append("The filter shows only matching items without discarding the underlying list.")
    if _HELLO_WORLD.search(text):
        criteria.append("Display a Hello World greeting in the requested language.")
    for flag in dict.fromkeys(re.findall(r"(?<![\w-])--[A-Za-z][\w-]*", prompt)):
        criteria.append("The --json flag emits valid JSON." if flag == "--json"
                        else f"The {flag} flag behaves as requested.")
    if not criteria:
        criteria.append(prompt)

    tasks = []
    for name in names:
        path = Path(name)
        suffix = path.suffix.casefold()
        parent_init = (path.parent / "__init__.py").as_posix()
        dependencies = []
        if html and suffix in {".js", ".ts", ".css"}:
            dependencies.append(task_ids[html])
        if path.name == "__init__.py":
            if "pyproject.toml" in task_ids:
                dependencies.append(task_ids["pyproject.toml"])
        elif suffix == ".py" and parent_init in task_ids:
            dependencies.append(task_ids[parent_init])
        scoped_check = (f"{name} no longer exists within the workspace." if verb == "Delete"
                        else f"{name} implements its part of the request within the selected workspace.")
        behavior = () if suffix in {".css", ".toml"} and len(names) > 1 else tuple(criteria)
        tasks.append(PlanTaskItem(task_ids[name], f"{verb} {name}", prompt, (name,), tuple(dependencies),
                                  (scoped_check, *behavior), "pending", "not_run", None))
    return tuple(tasks)


_INSTALL_COMMAND = re.compile(
    r"^(?:(?:(?:python|py)(?:\d+(?:\.\d+)?)?(?:\.exe)?\s+-m\s+)?pip(?:\d+(?:\.\d+)?)?"
    r"(?:\.exe)?\s+install|(?:npm|pnpm|yarn)(?:\.cmd)?\s+(?:install|add|ci|i)|uv\s+pip\s+install)(?=\s|$)",
    re.I,
)
_REPLACE_ACTIONS = frozenset({"create_file", "overwrite", "overwrite_file"})
_WRITE_ACTIONS = _REPLACE_ACTIONS | {"write", "write_file", "edit_file", "patch", "apply_patch"}
_DELETE_ACTIONS = frozenset({"delete", "delete_file", "remove_file"})
_INSTALL_ACTIONS = frozenset({"install", "install_package", "run_command", "shell"})
_INSTALL_PATH_OPTIONS = frozenset({
    "-c", "-e", "-r", "-t", "--build-constraint", "--cache", "--cache-dir", "--constraint", "--cwd",
    "--editable", "--globalconfig", "--log", "--prefix", "--report", "--requirement", "--root", "--src",
    "--target", "--userconfig",
})


def _validate_install(root: Path, command: str) -> None:
    if not _INSTALL_COMMAND.match(command) or re.search(r"[&|;<>\r\n`$%!^\x00]", command):
        raise _Blocked("UNSCOPED_COMMAND")
    lexer = shlex.shlex(command, posix=True)
    lexer.escape = lexer.commenters = ""
    lexer.whitespace_split = True
    try:
        args = list(lexer)
    except ValueError as exc:
        raise _Blocked("UNSCOPED_COMMAND") from exc
    path_required = False
    for index, arg in enumerate(args):
        option, joined, value = arg.partition("=")
        next_arg = args[index + 1] if index + 1 < len(args) else ""
        if (option in {"--global", "-g", "--user", "--system"}
                or option == "--location" and (value if joined else next_arg) == "global"):
            raise _Blocked("PATH_OUTSIDE_WORKSPACE")
        if path_required:
            if arg.startswith("-"):
                raise _Blocked("UNSCOPED_COMMAND")
            _relative_path(root, arg)
            path_required = False
            continue
        if option in _INSTALL_PATH_OPTIONS:
            if joined:
                _relative_path(root, value)
            else:
                path_required = True
            continue
        operand = value if joined else arg
        if not joined and re.match(r"^-[cert].+", arg):
            operand = arg[2:]
        if (_looks_absolute_or_up(operand) or ("/" in operand or "\\" in operand)
                and not re.match(r"^(?:(?:git\+)?https?://|git\+ssh://|@[\w.-]+/[\w.-]+(?:@.*)?$)", operand)):
            _relative_path(root, operand)
    if path_required:
        raise _Blocked("UNSCOPED_COMMAND")


def _strip_polite(text: str) -> str:
    command = _PREFIX.sub("", text)
    while command != (unprefixed := _PREFIX.sub("", command)):
        command = unprefixed
    return command


def _action_command(text: str) -> str:
    """Return the request without polite openers or a scoping clause ahead of its action verb."""
    command = _strip_polite(text)
    clause = _CONTEXT_CLAUSE.match(command)
    return _strip_polite(command[clause.end():]) if clause else command


class IntakeRouter:
    """Desktop turn intake and a read-only preflight for scoped worker actions.

    Keep an instance for the run, sharing its authority when editing or approving
    a plan. The executor supplies trusted run-owned files and rechecks at mutation time.
    """

    def __init__(self, *, workspace_id: str | None = None, session_id: str = "", run_id: str = "",
                 approval_authority: PlanApprovalAuthority | None = None) -> None:
        self.approval_authority = approval_authority if approval_authority is not None else PlanApprovalAuthority()
        self._workspace_id = workspace_id
        self._session_id = session_id
        self._run_id = run_id

    def _request(self, root: Path, target_type: ApprovalTargetType, files: tuple[str, ...], summary: str,
                 plan: PlanSnapshot | None, state_hash: str, command: str | None = None) -> ApprovalRequestRecord:
        return ApprovalRequestRecord(
            uuid4().hex, self._workspace_id or sha256_hex(_path_key(root.as_posix())), self._session_id, self._run_id,
            target_type, summary, files, command, plan.plan_hash if plan else None, state_hash,
            "pending", None, datetime.now(timezone.utc).isoformat(), None,
        )

    def classify_and_compile_request(self, prompt: str, workspace_root: Path, requested_mode: RoutingMode = "auto",
                                     approval_policy: ApprovalPolicy = "auto_safe") -> RouteDecision:
        if requested_mode not in ROUTING_MODES or approval_policy not in APPROVAL_POLICIES:
            raise ValueError("Unsupported desktop routing mode or approval policy")
        prompt = prompt.strip()
        text = _language(prompt)
        command = _action_command(text)
        edit = bool(_EDIT_COMPOUND.match(command))
        create = not edit and bool(_CREATE.match(command) or _ADD_FILE.match(command))
        update = edit or (not create and bool(_UPDATE.match(command)))
        delete = bool(_DELETE.match(command))
        read_mode: RoutingMode = "inspect" if _INSPECT.search(text) else "chat"
        effective = requested_mode if requested_mode != "auto" else (
            "plan_first" if create or update or delete else read_mode
        )
        try:
            root = _workspace_root(workspace_root)
            names = _prompt_files(prompt, root)
            if effective in ("chat", "inspect"):
                return RouteDecision(requested_mode, effective, approval_policy)
            if requested_mode == "auto" and not names and _EXPLANATION.match(command):
                return RouteDecision(requested_mode, read_mode, approval_policy)
            if not names and (create or update):
                names = _infer_files(text, root, create=bool(create),
                                     single_file=effective == "single_file" or bool(_ONE_FILE.search(text)))
            if not names or not (create or update or delete):
                raise _Blocked("CONTEXT_INSUFFICIENT")
            if requested_mode == "auto" and create and len(names) == 1:
                effective = "single_file"
            if effective == "single_file" and len(names) != 1:
                raise _Blocked("SINGLE_FILE_SCOPE_CONFLICT")
            operation: _Operation = "Delete" if delete else "Update" if update else "Create"
            tasks = _compile_tasks(prompt, text, names, operation)
            state = self.approval_authority._compile(prompt, tasks, root, approval_policy, operation)
            plan = state.snapshot
            approvals = []
            existing = tuple(name for name in state.files if state.contents[_path_key(name)] is not None)
            if create and existing:
                approvals.append(self._request(root, "overwrite", existing, "Creation would replace existing files.",
                                               plan, plan.workspace_state_hash))
            if delete:  # an explicit deletion request is never waived, whatever the approval policy
                approvals.append(self._request(root, "delete", state.files, "Confirm deletion of the requested files.",
                                               plan, plan.workspace_state_hash))
            if approval_policy == "plan_approval":
                approvals.append(self._request(root, "plan", state.files, "Approve the initial plan scope.",
                                               plan, plan.workspace_state_hash))
            return RouteDecision(requested_mode, effective, approval_policy, () if approvals else state.files, plan,
                                 approval_requests=tuple(approvals))
        except _Blocked as exc:
            return RouteDecision(requested_mode, effective, approval_policy, blocked_reason=str(exc))

    def check_action_approval(self, action: str, workspace_root: Path, target_files: Iterable[str] = (), *,
                              route: RouteDecision | None = None, plan: PlanSnapshot | None = None,
                              approval_policy: ApprovalPolicy | None = None, command: str | None = None,
                              owned_files: Iterable[str] = ()) -> ActionApprovalDecision:
        """Return all applicable approvals for a trusted action descriptor.

        This does not execute or sandbox commands. The installer must apply its
        own environment fence and must not interpret a command as shell code.
        """
        try:
            root = _workspace_root(workspace_root)
            files = _unique_files(_relative_path(root, name) for name in target_files)
            if route is not None:
                if route.blocked_reason or route.already_verified or route.effective_mode in ("chat", "inspect"):
                    raise _Blocked(route.blocked_reason or ("ALREADY_VERIFIED" if route.already_verified else "READ_ONLY"))
                if approval_policy is not None and approval_policy != route.approval_policy:
                    raise _Blocked("APPROVAL_POLICY_MISMATCH")
                approval_policy = route.approval_policy
                if plan is not None and (route.plan is None or plan.plan_id != route.plan.plan_id):
                    raise _Blocked("STALE_PLAN")
                plan = plan if plan is not None else route.plan
                if plan is None:
                    raise _Blocked("STALE_PLAN")
            if approval_policy is not None and approval_policy not in APPROVAL_POLICIES:
                raise _Blocked("INVALID_APPROVAL_POLICY")

            kind = action.strip().casefold().replace("-", "_")
            if command is None and _INSTALL_COMMAND.match(action.strip()):
                kind, command = "install", action.strip()
            writing, deleting, installing = kind in _WRITE_ACTIONS, kind in _DELETE_ACTIONS, kind in _INSTALL_ACTIONS
            expanding = kind == "scope_expansion"
            if not (writing or deleting or installing or expanding) or command is not None and not installing:
                raise _Blocked("UNSUPPORTED_ACTION")
            if installing and command is not None:
                _validate_install(root, command.strip())
            elif kind in {"run_command", "shell"}:
                raise _Blocked("UNSCOPED_COMMAND")
            if (writing or deleting or expanding) and not files:
                raise _Blocked("TARGET_REQUIRED")

            authority = self.approval_authority
            with authority._lock:
                state = authority._current(plan, root) if plan is not None else None
                intake = state.intake if state else None
                if intake is not None:
                    if approval_policy is not None and approval_policy != intake.policy:
                        raise _Blocked("APPROVAL_POLICY_MISMATCH")
                    if intake.operation == "Delete" and not deleting:
                        raise _Blocked("UNSUPPORTED_ACTION")
                    approval_policy = intake.policy
                policy = approval_policy or "auto_safe"
                actual = _fingerprints(root, files)
                pending: list[ApprovalRequestRecord] = []
                if policy == "plan_approval":
                    if state is None:
                        raise _Blocked("PLAN_REQUIRED")
                    if not state.snapshot.approved:
                        pending.append(self._request(root, "plan", state.files, "Approve the current plan revision.",
                                                     state.snapshot, state.snapshot.workspace_state_hash))

                risks: list[tuple[ApprovalTargetType, tuple[str, ...], str]] = []
                if writing:
                    owned = {_path_key(_relative_path(root, name)) for name in owned_files}
                    collisions = []
                    for name in files:
                        key = _path_key(name)
                        current = actual[key]
                        if current is None or key in owned:
                            continue
                        original = intake.original_contents.get(key) if intake else None
                        creation_collision = intake is not None and intake.operation == "Create" and original is not None
                        scoped_update = (intake is not None and intake.operation == "Update"
                                         and kind not in _REPLACE_ACTIONS and original == current)
                        if creation_collision or (policy != "autopilot" and not scoped_update):
                            collisions.append(name)
                    if collisions:
                        risks.append(("overwrite", tuple(collisions), "The action would replace an unowned file."))
                if policy != "autopilot":
                    if installing:
                        risks.append(("install", files, "Confirm package installation."))
                    if deleting:
                        risks.append(("delete", files, "Confirm file deletion."))
                    scope = {_path_key(name) for name in state.files} if state else set()
                    extra = tuple(name for name in files if _path_key(name) not in scope)
                    if extra:
                        risks.append(("scope_expansion", extra, "The action needs files outside the current plan."))
                elif deleting and intake is not None and intake.operation == "Delete":
                    # Autopilot delegates other work, but an explicit deletion request keeps its confirmation.
                    risks.append(("delete", files, "Confirm file deletion."))
                if risks:
                    scoped_state = dict(actual)
                    for name in state.files if state else ():
                        key = _path_key(name)
                        if key not in scoped_state:
                            scoped_state[key] = _file_state(root, name)
                    plan_keys = {_path_key(name) for name in state.files} if state else set()
                    for target, paths, summary in risks:
                        relevant_state = {key: scoped_state[key] for key in plan_keys.union(map(_path_key, paths))}
                        pending.append(self._request(root, target, paths, summary, plan,
                                                     _workspace_hash(root, relevant_state),
                                                     command if target == "install" else None))
                return ActionApprovalDecision(approval_requests=tuple(pending))
        except _Blocked as exc:
            return ActionApprovalDecision(blocked_reason=str(exc))

    def mark_already_verified(self, route: RouteDecision, workspace_root: Path,
                              independent_check: Callable[[Path], float]) -> RouteDecision:
        """Before execution, close the plan if an independent read-only check returns 100 percent."""
        if route.plan is None or route.blocked_reason or route.already_verified:
            return route
        authority = self.approval_authority
        try:
            root = _workspace_root(workspace_root)
            with authority._lock:
                state = authority._current(route.plan, root)
                before = _fingerprints(root, state.files)
            if independent_check(root) != 100:
                return route
            with authority._lock:
                state = authority._current(route.plan, root)
                if before != _fingerprints(root, state.files):
                    return route
                authority._plans[route.plan.plan_id] = replace(state, already_verified=True)
            return replace(route, allowed_mutation_files=(), already_verified=True, approval_requests=())
        except _Blocked:
            return route
