"""Offline behavior and dependency boundaries for the shared application core."""

from __future__ import annotations

import ast
from contextlib import contextmanager, redirect_stdout
from dataclasses import FrozenInstanceError
from hashlib import sha256
from importlib import import_module
from importlib.util import resolve_name
import inspect
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from hivo.app_core import telemetry as core_telemetry
from hivo.app_core.endpoints import (
    CLOUD_PRESETS,
    build_models_endpoint_url,
    normalize_ollama_loopback_url,
    resolve_preset_api_key,
    validate_local_model_tag,
)
from hivo.app_core.paths import ensure_disjoint_state_dir, validate_safe_relative_path
from hivo.app_core.redaction import StreamVisibleFilter, redact_data, redact_sensitive_text
from hivo.app_core.sessions import (
    ChatTurnPair,
    build_readonly_chat_messages,
    derive_session_title,
    is_auto_title_eligible,
)
from hivo.app_core.telemetry import normalize_swarm_stage_event, normalize_worker_lifecycle_event
from hivo.providers import ModelResponse, ProviderError
from hivo.tui import safety as tui_safety
from hivo.tui.config import (
    CLOUD_PROVIDERS,
    TuiConfig,
    cloud_endpoint,
    cloud_key_present,
    resolve_state_dir,
    resolve_target_path,
)
from hivo.tui.routes import ChatRoute
from hivo.tui.session_store import SqliteSessionStore
from scripts.check import discover_v2_test_modules

_ROOT = Path(__file__).resolve().parents[1]
_MASK = "[REDACTED]"
_DESKTOP = _ROOT / "hivo" / "desktop"
# The desktop surface only exists on some bases; its gates run exactly when the package is present (ignoring __pycache__).
_HAS_DESKTOP = (_DESKTOP / "__init__.py").is_file()
_STUDIO_SPEC = _ROOT / "apps" / "studio" / "e2e" / "live_ollama.spec.ts"


class DependencyBoundaryTests(unittest.TestCase):
    def test_imports_are_only_stdlib_or_within_app_core(self) -> None:
        files = sorted((_ROOT / "hivo" / "app_core").glob("*.py"))
        local = {file.stem for file in files}
        self.assertTrue({"redaction", "endpoints", "paths", "sessions", "telemetry"} <= local)
        forbidden = {"SingleModelPolicy", "mini", "rich", "prompt_toolkit"}
        for file in files:
            for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"), filename=str(file))):
                if not isinstance(node, (ast.Import, ast.ImportFrom)):
                    continue
                with self.subTest(file=file.name, line=node.lineno):
                    for alias in node.names:
                        self.assertNotIn(alias.name, forbidden)
                    if isinstance(node, ast.Import):
                        modules = [alias.name for alias in node.names]
                    elif node.level:
                        self.assertEqual(node.level, 1)
                        self.assertTrue(all(name in local for name in (
                            [node.module] if node.module else [alias.name for alias in node.names]
                        )))
                        continue
                    else:
                        modules = [node.module]
                    for module in modules:
                        self.assertIn(module.split(".", 1)[0], sys.stdlib_module_names)

    def test_offline_runner_discovers_core_only_in_intended_scopes(self) -> None:
        name = "tests.test_app_core_parity"
        self.assertIn(name, discover_v2_test_modules(_ROOT))
        self.assertIn(name, discover_v2_test_modules(_ROOT, orchestration=True))
        # A base without the desktop surface has no `desktop` scope to exclude the core from.
        scopes = set(inspect.signature(discover_v2_test_modules).parameters)
        self.assertLessEqual({"tools", "tui", "benchmarks", "worklogs"}, scopes)
        for scope in ("tools", "tui", "desktop", "benchmarks", "worklogs"):
            if scope not in scopes:
                continue
            with self.subTest(scope=scope):
                self.assertNotIn(name, discover_v2_test_modules(_ROOT, **{scope: True}))


class RedactionTests(unittest.TestCase):
    @staticmethod
    def _visible(chunks, *, extra_secrets=()):
        emits = []
        filter_ = StreamVisibleFilter(emits.append, extra_secrets=extra_secrets)
        for chunk in chunks:
            filter_.feed(chunk)
        filter_.flush()
        return "".join(emits)

    def test_batch_and_split_credentials_at_every_cut(self) -> None:
        samples = (
            ("key=" + "sk-" + "synthetic", "key=" + _MASK),
            ("token_" + "gsk_" + "synthetic", "token_" + _MASK),
            ("token:" + "nvapi-" + "synthetic", "token:" + _MASK),
            ("token=" + "AIza" + "Synthetic", "token=" + _MASK),
            ("Bearer\tfixture.jwt+v/1=, keep this", f"Bearer\t{_MASK}, keep this"),
            ("Authorization: Basic opaque-value", f"Authorization: {_MASK}"),
            (r'{"authorization":"Basic fixture\"escape", "other":"visible"}',
             f'{{"authorization":"{_MASK}", "other":"visible"}}'),
            ("{'api_key' : 'opaque-value', 'keep': true}", f"{{'api_key' : '{_MASK}', 'keep': true}}"),
            ('{"x-api-key": "opaque-value"}', f'{{"x-api-key": "{_MASK}"}}'),
            ("Authorization: \t", "Authorization: \t"),
        )
        for original, masked in samples:
            source, expected = f"ordinary\r\n{original}\r\nnext\n", f"ordinary\r\n{masked}\r\nnext\n"
            self.assertEqual(redact_sensitive_text(source), expected)
            self.assertEqual(redact_sensitive_text(expected), expected)
            for cut in range(len(source) + 1):
                with self.subTest(sample=original, cut=cut):
                    self.assertEqual(self._visible([source[:cut], source[cut:]]), expected)
            self.assertEqual(self._visible(list(source)), expected)

    def test_extra_literals_across_lines_and_overlapping_builtin_masks(self) -> None:
        long_secret = "opaque-" + "x" * 84 + "-tail"
        extras = ("", "secret phrase\r\nmore", "prefix sk-synthetic after", long_secret)
        source = f"safe secret phrase\r\nmore, prefix sk-synthetic after, {long_secret}!"
        expected = f"safe {_MASK}\r\n, {_MASK}, {_MASK}!"
        self.assertEqual(redact_sensitive_text(source, extras), expected)
        self.assertEqual(self._visible(list(source), extra_secrets=extras), expected)
        for cut in range(len(source) + 1):
            with self.subTest(cut=cut):
                self.assertEqual(self._visible([source[:cut], source[cut:]], extra_secrets=extras), expected)
        self.assertEqual(redact_sensitive_text("No matching literal", extras), "No matching literal")

    def test_stream_hides_nested_think_tags_across_character_and_byte_cuts(self) -> None:
        source = 'مرحبًا <think attr="1>س">private<think >inner</think>still hidden</think >world < 3'
        expected = "مرحبًا world < 3"
        for wire in (source, source.encode("utf-8")):
            for cut in range(len(wire) + 1):
                with self.subTest(wire=type(wire).__name__, cut=cut):
                    self.assertEqual(self._visible([wire[:cut], wire[cut:]]), expected)
            self.assertEqual(self._visible([wire[i:i + 1] for i in range(len(wire))]), expected)
        self.assertEqual(self._visible(["a <", " b <thinking>public</thinking>"]), "a < b <thinking>public</thinking>")
        self.assertEqual(self._visible(["visible <thi", "nk attr='unfinished"]), "visible ")
        self.assertEqual(self._visible(["visible <think>never closed"]), "visible ")
        self.assertEqual(self._visible(["visible <think\u00a0", "attr=1>hidden</think\u00a0> end"]), "visible  end")
        self.assertEqual(self._visible(["secret=sk", "<think>private</think>", "-synthetic"]), f"secret={_MASK}")

    def test_stream_delivers_safe_words_now_and_never_releases_long_key_fragments(self) -> None:
        emits = []
        filter_ = StreamVisibleFilter(emits.append)
        filter_.feed("ordinary words ")
        self.assertEqual(emits, ["ordinary words "])
        filter_.feed("s")
        self.assertEqual(emits, ["ordinary words "])
        filter_.feed("k-" + "x" * 150)
        filter_.feed("y" * 40 + ", followed by safe words ")
        self.assertEqual("".join(emits), f"ordinary words {_MASK}, followed by safe words ")
        filter_.feed("sk-")
        self.assertNotIn("sk-", "".join(emits))
        filter_.flush()
        self.assertTrue("".join(emits).endswith("sk-"))  # A prefix alone is not a key.
        filter_.flush()
        self.assertEqual("".join(emits), f"ordinary words {_MASK}, followed by safe words sk-")

    def test_structured_data_masks_keys_and_opaque_credential_fields(self) -> None:
        value = {"nvapi-fixture": ({"Authorization": "opaque-value", "plain": b"gsk_fixture"}, None, 2)}
        result = json.loads(json.dumps(redact_data(value), allow_nan=False))
        self.assertEqual(result, {_MASK: [{"Authorization": _MASK, "plain": _MASK}, None, 2]})
        self.assertIn("nvapi-fixture", value)
        self.assertEqual(redact_data({"api_key": "", "x-api-key": None, "safe": "nothing"}),
                         {"api_key": "", "x-api-key": None, "safe": "nothing"})


class EndpointTests(unittest.TestCase):
    def test_ollama_normalizes_only_loopback_http_and_explicit_valid_ports(self) -> None:
        self.assertEqual(normalize_ollama_loopback_url("http://localhost:11434/"), "http://127.0.0.1:11434")
        self.assertEqual(normalize_ollama_loopback_url("http://[::1]:65535/"), "http://[::1]:65535")
        for invalid in (
            "http://127.0.0.2:11434", "http://remote.invalid:11434", "http://localhost.evil.invalid:11434",
            "https://localhost:11434", "http://localhost", "http://localhost:0", "http://localhost:65536",
            "http://user@localhost:11434", "http://localhost:11434/api", "http://localhost:11434//",
            "http://localhost:11434?x=1", "http://localhost:11434?", "http://localhost:11434#",
            "http://local\nhost:11434", "http://::1:11434", "http://2130706433:11434",
        ):
            with self.subTest(url=invalid), self.assertRaises(ValueError):
                normalize_ollama_loopback_url(invalid)

    def test_env_keys_require_canonical_origin_and_path(self) -> None:
        self.assertEqual(set(CLOUD_PRESETS), {"openai", "groq", "nvidia", "openrouter", "cerebras", "gemini", "deepseek"})
        with self.assertRaises(TypeError):
            CLOUD_PRESETS["invalid"] = CLOUD_PRESETS["openai"]
        for name, spec in CLOUD_PRESETS.items():
            with self.subTest(preset=name):
                self.assertEqual(spec.name, name)
                fixture = {spec.env_keys[-1]: "env-fixture"}
                self.assertEqual(resolve_preset_api_key(name, base_url=spec.default_base_url + "/", environ=fixture), "env-fixture")
                self.assertIsNone(resolve_preset_api_key(name, base_url="http://127.0.0.1:8080/v1", environ=fixture))
        env = {"HIVO_CLOUD_API_KEY": "preferred-env", "OPENAI_API_KEY": "other-env"}
        self.assertEqual(resolve_preset_api_key("openai", environ=env), "preferred-env")
        self.assertEqual(resolve_preset_api_key("openai", base_url="https://API.OPENAI.COM:443/v1/", environ=env), "preferred-env")
        for url in (
            "https://api.openai.com.evil.invalid/v1", "https://api.openai.com@evil.invalid/v1",
            "https://api.openai.com:444/v1", "https://api.openai.com/v2", "https://api.openai.com/v1?",
            "http://api.openai.com/v1", "https://api.openai.com/v1#", "https://api.openai.com/V1",
            "https://api.openai.com/v1//", "https://api.openai.com/v1\n", "", "https://api.openai.com:/v1",
        ):
            with self.subTest(url=url):
                self.assertIsNone(resolve_preset_api_key("openai", base_url=url, environ=env))
        self.assertEqual(resolve_preset_api_key("openai", base_url="https://proxy.invalid/v1",
                                               in_memory_secrets={"openai": "memory-fixture"}, environ=env), "memory-fixture")
        self.assertIsNone(resolve_preset_api_key("openai", environ={}))

    def test_model_tags_and_model_list_paths(self) -> None:
        self.assertEqual(validate_local_model_tag('  "fixture/model:latest"  '), "fixture/model:latest")
        for tag in ("", "''", "two tags", "tag:CLOUD", "tag-cloud", "tag\x00", "tag\x7f", "tag\u202e"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                validate_local_model_tag(tag)
        base = "https://fixture.invalid"
        for path, tail in {"": "/v1/models", "/": "/v1/models", "/api/": "/api/v1/models",
                           "/v1": "/v1/models", "/v1beta/openai/": "/v1beta/openai/models",
                           "/api/v3": "/api/v3/models"}.items():
            with self.subTest(path=path):
                self.assertEqual(build_models_endpoint_url(base + path), base + tail)
        self.assertNotEqual(build_models_endpoint_url(base + "/api/v3"), base + "/api/v3/v1/models")


class SessionTests(unittest.TestCase):
    def test_titles_strip_markup_and_secrets_without_changing_script(self) -> None:
        self.assertEqual(derive_session_title("Explain these seven important things in detail"), "Explain these seven important things in")
        self.assertEqual(derive_session_title(" \n# اشرح هذه الفكرة المهمة من فضلك\nتفاصيل"), "اشرح هذه الفكرة المهمة من فضلك")
        self.assertEqual(derive_session_title("```text\n# /ask /chat Describe this\n```"), "Describe this")
        self.assertEqual(derive_session_title("/ask # Describe this ###"), "Describe this")
        self.assertEqual(derive_session_title("Show\x00 Authorization: opaque-value\r\nmore"), f"Show Authorization: {_MASK}")
        self.assertEqual(derive_session_title("alpha beta gamma", max_chars=9), "alpha…")
        self.assertEqual(derive_session_title("abcdefghijk", max_chars=6), "abcde…")
        self.assertEqual(derive_session_title("```\n/chat\n```\n<THINK>private</THINK>"), "New chat")

    def test_title_eligibility_does_not_replace_custom_names(self) -> None:
        for title in (None, "", "  ", "New chat", "NEW CHAT", "محادثة جديدة", "Session a2b3c4", "Session 123456abcdef"):
            with self.subTest(title=title):
                self.assertTrue(is_auto_title_eligible(title))
        for title in ("Session abcd", "Session deadbeefoobar", "Session ABCDEF", "Named chat", "محادثة مخصصة"):
            with self.subTest(title=title):
                self.assertFalse(is_auto_title_eligible(title))

    def test_readonly_history_keeps_complete_recent_pairs_and_pins_current_prompt(self) -> None:
        history = (
            ChatTurnPair("old user", "old assistant"),
            ChatTurnPair("next", "<think attr='1'>hidden<think>nested</think>still hidden</think>public"),
            ChatTurnPair("ignored", "<think>reasoning only</think>"),
            ChatTurnPair("secret=sk-synthetic", "abcdefghijklmnopqrstuvwxyz"),
            ChatTurnPair("", "unpaired"),
        )
        current = "Current direct request"
        self.assertEqual(build_readonly_chat_messages(history, current, max_pairs=2, max_chars_per_msg=18, max_total_chars=46), [
            {"role": "user", "content": "next"}, {"role": "assistant", "content": "public"},
            {"role": "user", "content": f"secret={_MASK}"}, {"role": "assistant", "content": "abcdefghijklmnopqr"},
            {"role": "user", "content": current},
        ])
        self.assertEqual(build_readonly_chat_messages(history, current, max_total_chars=7),
                         [{"role": "user", "content": current}])


class PathTests(unittest.TestCase):
    def test_state_and_workspace_must_be_disjoint_in_both_directions(self) -> None:
        root, state = _ROOT / "fixture-workspace", _ROOT / "fixture-state"
        self.assertEqual(ensure_disjoint_state_dir(state, root), (state.resolve(), root.resolve()))
        for a, b in ((root, root), (root / "state", root), (root, root / "workspace"), (root / ".." / root.name, root)):
            with self.subTest(state=a.name, workspace=b.name), self.assertRaisesRegex(ValueError, "Test state.*disjoint"):
                ensure_disjoint_state_dir(a, b, label="Test state")

    def test_relative_paths_reject_escapes_devices_and_secrets_on_any_os(self) -> None:
        self.assertEqual(validate_safe_relative_path(_ROOT, r"safe\file.py"), _ROOT / "safe" / "file.py")
        for name in (".env.example", ".env.sample", ".ENV.TEMPLATE", "com10.txt"):
            self.assertEqual(validate_safe_relative_path(_ROOT, f"safe/{name}"), _ROOT / "safe" / name)
        for unsafe in (
            "", " ", ".", "../escape.txt", r"a\..\b", "/absolute", r"\absolute", r"C:drive.txt", r"C:\absolute",
            r"\\server\share\file", "file\x00.txt", "unsafe\x1f.txt", "unsafe\x7f.txt", "file.txt:stream", ".git/config",
            "nested/.Git/HEAD", ".env", "nested/.env.local", "nested/.envrc", "nested/.env.example.local", ".env/x",
            "nested/key.pem", "nested/private.key", "id_rsa", ".aws/config", "application_credentials.json", "nested/KEY.PFX",
            "console/CON", "NUL .txt", "AUX.txt", "COM1.log", "LPT²", "name. ", "wild*card",
        ):
            with self.subTest(path=unsafe), self.assertRaises(ValueError):
                validate_safe_relative_path(_ROOT, unsafe)

    def test_resolved_paths_are_checked_again_after_alias_resolution(self) -> None:
        original_resolve = type(_ROOT).resolve
        for destination in (_ROOT.parent / "outside", _ROOT / "private" / ".env.local"):
            def resolve(path):
                return destination if path == _ROOT / "alias" else original_resolve(path)

            with self.subTest(destination=destination.name), patch.object(type(_ROOT), "resolve", resolve):
                with self.assertRaises(ValueError):
                    validate_safe_relative_path(_ROOT, "alias")


class TelemetryTests(unittest.TestCase):
    def test_worker_lifecycle_retains_changes_even_on_non_success_status(self) -> None:
        started = normalize_worker_lifecycle_event("worker_started", {"dispatch_index": 3, "target_files": ["src/a.py", "src/b.py"]})
        self.assertEqual((started.node_id, started.parent_id, started.depth, started.status), ("worker:3", "orchestrator", 1, "active"))
        self.assertEqual(started.target_files, ("src/a.py", "src/b.py"))
        self.assertEqual(started.changed_files, ())
        for status, expected in (("done", "completed"), ("failed", "failed"), ("cancelled", "cancelled")):
            with self.subTest(status=status):
                node = normalize_worker_lifecycle_event("worker_finished", {"dispatch_index": 3, "status": status,
                                                                           "modified_files": ["src/a.py"]})
                self.assertEqual((node.node_id, node.status, node.changed_files), ("worker:3", expected, ("src/a.py",)))
        with self.assertRaises(FrozenInstanceError):
            started.status = "failed"
        self.assertIsNone(normalize_worker_lifecycle_event("worker_tool", {"dispatch_index": 3}))
        self.assertIsNone(normalize_worker_lifecycle_event("worker_started", {"dispatch_index": -1}))

    def test_swarm_worker_targets_survive_completion_without_claiming_unverified_changes(self) -> None:
        payload = {
            "node_id": "swarm:worker:src/a.py", "parent_id": "swarm:planner", "role": "worker", "depth": 2,
            "label": "Module worker", "status": "completed", "current_action": "", "target_files": ["src/a.py"],
            "summary": "Module staged",
        }
        node = normalize_swarm_stage_event("stage_completed", payload)
        self.assertEqual((node.node_id, node.parent_id, node.role, node.kind, node.depth),
                         ("swarm:worker:src/a.py", "swarm:planner", "worker", "worker", 2))
        self.assertEqual((node.target_files, node.changed_files, node.current_action), (("src/a.py",), (), ""))
        verified = normalize_swarm_stage_event("stage_completed", {**payload, "verified": True})
        self.assertEqual((verified.target_files, verified.changed_files), (("src/a.py",), ("src/a.py",)))
        unchanged = normalize_swarm_stage_event(
            "stage_completed", {**payload, "verified": True, "changed_files": []},
        )
        self.assertEqual(unchanged.changed_files, ())
        node = normalize_swarm_stage_event("stage_completed", {**payload, "status": "failed"}, cancelled=True)
        self.assertEqual((node.status, node.changed_files, node.target_files), ("cancelled", (), ("src/a.py",)))
        self.assertIsNone(normalize_swarm_stage_event("unrelated", payload))
        self.assertIsNone(normalize_swarm_stage_event("stage_started", {"label": "missing id"}))


_TUI = _ROOT / "hivo" / "tui"
# What each terminal module must import from the shared core.
_TUI_CORE_IMPORTS = {
    "safety.py": {"hivo.app_core.redaction": {"StreamVisibleFilter", "redact_data", "redact_sensitive_text"}},
    "config.py": {
        "hivo.app_core.endpoints": {
            "CLOUD_PRESETS", "normalize_ollama_loopback_url", "resolve_preset_api_key", "validate_local_model_tag",
        },
        "hivo.app_core.paths": {"ensure_disjoint_state_dir", "validate_safe_relative_path"},
    },
    "session_store.py": {"hivo.app_core.sessions": {"derive_session_title", "is_auto_title_eligible"}},
    "routes.py": {"hivo.app_core.sessions": {"ChatTurnPair", "build_readonly_chat_messages"}},
}
# Private copies of core policies that the terminal surface carried before the core was shared.
_RETIRED_TUI_NAMES = frozenset({
    "_SECRET", "_BEARER_START", "_PREFIXES", "_PREFIX_STARTS", "_TOKEN_RE", "_safe_relative_path",
    "_CLOUD_PRESETS", "_PRIVATE_DIRS", "_WINDOWS_DEVICE", "_UNSAFE_FILENAME",
})


def _tui_tree(name: str) -> ast.AST:
    return ast.parse((_TUI / name).read_text(encoding="utf-8"), filename=name)


class TuiDelegationTests(unittest.TestCase):
    def setUp(self) -> None:
        fixture = TemporaryDirectory(prefix="parity-fixture-", dir=Path(__file__).resolve().parent)
        self.addCleanup(fixture.cleanup)
        self.workspace = Path(fixture.name) / "workspace"
        self.workspace.mkdir()
        self.state = Path(fixture.name) / "state"

    def config(self, **args) -> TuiConfig:
        return TuiConfig(self.workspace, self.state, **args)

    def test_terminal_modules_import_the_core_and_keep_no_private_copies(self) -> None:
        for name, modules in _TUI_CORE_IMPORTS.items():
            imported: dict[str, set[str]] = {}
            for node in ast.walk(_tui_tree(name)):
                if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imported.setdefault(node.module, set()).update(alias.name for alias in node.names)
            for module, names in modules.items():
                with self.subTest(file=name, module=module):
                    self.assertLessEqual(names, imported.get(module, set()))
        for file in sorted(_TUI.glob("*.py")):
            defined = set()
            for node in ast.walk(_tui_tree(file.name)):
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    defined.add(node.name)
                elif isinstance(node, ast.Assign):
                    defined.update(target.id for target in node.targets if isinstance(target, ast.Name))
            self.assertEqual(defined & _RETIRED_TUI_NAMES, set(), f"{file.name} redefines a shared core policy")

    def test_terminal_surface_does_not_depend_on_the_desktop_surface(self) -> None:
        for file in sorted(_TUI.glob("*.py")):
            for node in ast.walk(_tui_tree(file.name)):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                else:
                    modules = [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else []
                for module in modules:
                    self.assertFalse(
                        module == "hivo.desktop" or module.startswith("hivo.desktop."), f"{file.name} imports {module}",
                    )

    def test_redaction_matches_the_core_for_text_structures_and_streams(self) -> None:
        self.assertIs(tui_safety.redact_data, redact_data)
        for sample in (
            "Authorization: Basic opaque-value", "Bearer fixture.jwt+v/1=, keep this", '{"api_key": "opaque-value"}',
            "ordinary\r\nkey=sk-synthetic\r\nnext", "plain text", "",
        ):
            with self.subTest(sample=sample):
                self.assertEqual(tui_safety.redact_secrets(sample), redact_sensitive_text(sample))
        self.assertEqual(tui_safety.redact_secrets(ValueError("token=sk-synthetic")), f"token={_MASK}")
        self.assertEqual(tui_safety.redact_secrets(None), "None")

        source = "see <think>private sk-hidden</think>public key=sk-synthetic done"
        emitted: list[str] = []
        StreamVisibleFilter(emitted.append).feed(source, final=True)
        expected = "".join(emitted)
        self.assertEqual(expected, f"see public key={_MASK} done")
        for cut in range(len(source) + 1):
            with self.subTest(cut=cut):
                redactor = tui_safety.StreamRedactor()
                self.assertEqual(redactor.feed(source[:cut]) + redactor.feed(source[cut:]) + redactor.finish(), expected)
        redactor = tui_safety.StreamRedactor()  # A view serves many turns, so finish() must leave the adapter reusable.
        for _ in range(2):
            self.assertEqual(redactor.feed("Open <think>x") + redactor.feed("</think>ok") + redactor.finish(), "Open ok")
        self.assertEqual(redactor.feed("tail <think>never closed") + redactor.finish(), "tail ")

    def test_config_validation_is_the_core_validation(self) -> None:
        for url in ("http://localhost:11434/", "http://[::1]:8080", "http://127.0.0.1:1"):
            self.assertEqual(self.config(base_url=url).base_url, normalize_ollama_loopback_url(url))
        for url in ("http://localhost", "http://example.test:11434", "http://localhost:11434/api"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    normalize_ollama_loopback_url(url)
                with self.assertRaises(ValueError):
                    self.config(base_url=url)
        tag = '  "fixture/model:latest"  '
        self.assertEqual(self.config(model=tag).model, validate_local_model_tag(tag))
        for tag in ("", "two tags", "tag-cloud", "tag\u202e"):
            with self.subTest(tag=tag):
                with self.assertRaises(ValueError):
                    validate_local_model_tag(tag)
                with self.assertRaises(ValueError):
                    self.config(model=tag)
        for raw in (r"safe\file.py", "nested/.env.example"):
            self.assertEqual(resolve_target_path(self.workspace, raw), validate_safe_relative_path(self.workspace, raw))
            self.assertEqual(self.config(target_file=raw).target_file, raw.replace("\\", "/"))
        for raw in (".env.local", "../escape.py", "nested/.git/config", "COM1.log", "/absolute.py"):
            with self.subTest(target=raw):
                for check in (
                    lambda: validate_safe_relative_path(self.workspace, raw),
                    lambda: resolve_target_path(self.workspace, raw),
                    lambda: self.config(target_file=raw),
                ):
                    with self.assertRaises(ValueError):
                        check()
        for state in (self.workspace / "state", self.workspace):
            with self.subTest(state=state.name):
                with self.assertRaisesRegex(ValueError, "disjoint"):
                    ensure_disjoint_state_dir(state, self.workspace)
                with self.assertRaisesRegex(ValueError, "disjoint"):
                    resolve_state_dir(state, self.workspace)

    def test_cloud_presets_and_keys_are_the_core_presets(self) -> None:
        blank = {name: "" for spec in CLOUD_PRESETS.values() for name in spec.env_keys}
        self.assertEqual(CLOUD_PROVIDERS, tuple(CLOUD_PRESETS))
        for name, spec in CLOUD_PRESETS.items():
            with self.subTest(preset=name):
                with patch.dict(os.environ, blank):
                    endpoint = cloud_endpoint(name)
                    self.assertEqual((endpoint.base_url, endpoint.model), (spec.default_base_url, spec.default_model))
                    self.assertFalse(cloud_key_present(endpoint))
                    self.assertIsNone(resolve_preset_api_key(name, base_url=endpoint.base_url))
                for env_name in spec.env_keys:
                    with patch.dict(os.environ, {**blank, env_name: "fixture-key"}):
                        endpoint = cloud_endpoint(name)
                        self.assertEqual(endpoint.api_key_env, env_name)
                        self.assertTrue(cloud_key_present(endpoint))
                        self.assertEqual(resolve_preset_api_key(name, base_url=endpoint.base_url), "fixture-key")
                other = next(item for item in CLOUD_PRESETS.values() if not set(item.env_keys) & set(spec.env_keys))
                with patch.dict(os.environ, {**blank, other.env_keys[0]: "fixture-key"}):
                    self.assertFalse(cloud_key_present(cloud_endpoint(name)))  # Another provider's key never counts.

    def test_session_titles_and_chat_history_follow_the_core_policies(self) -> None:
        prompts = (
            "Explain these seven important things in detail", " \n# اشرح هذه الفكرة المهمة من فضلك\nتفاصيل",
            "```text\n# /ask /chat Describe this\n```", "Show\x00 Authorization: opaque-value\r\nmore", "```\n```",
        )
        with SqliteSessionStore(self.state) as store:
            for prompt in prompts:
                with self.subTest(prompt=prompt[:20]):
                    session = store.create_session(self.workspace)
                    store.start_turn(session.session_id, prompt)
                    title = derive_session_title(prompt)
                    expected = session.name if is_auto_title_eligible(title) else title  # Nothing to name it after.
                    self.assertEqual(store.get_session(session.session_id).name, expected)
            for chosen in ("Named chat", "محادثة مخصصة", "Session abcd"):
                with self.subTest(chosen=chosen):
                    session = store.create_session(self.workspace, name=chosen)
                    store.start_turn(session.session_id, "Explain something else entirely")
                    self.assertEqual(store.get_session(session.session_id).name, chosen)
            for placeholder in ("New chat", "NEW CHAT", "Session a2b3c4"):
                with self.subTest(placeholder=placeholder):
                    session = store.create_session(self.workspace, name=placeholder)
                    store.start_turn(session.session_id, "Explain something else entirely")
                    self.assertEqual(store.get_session(session.session_id).name, "Explain something else entirely")
            # A manual rename committed via another SQLite connection before start_turn enters its write transaction wins.
            concurrent = store.create_session(self.workspace, name="New chat")
            with SqliteSessionStore(self.state) as second_conn:
                second_conn.rename_session(concurrent.session_id, "Manual Concurrent Name")
            store.start_turn(concurrent.session_id, "Auto title should not clobber manual rename")
            self.assertEqual(store.get_session(concurrent.session_id).name, "Manual Concurrent Name")

        sent = []

        def stream(messages, *, on_text_delta, cancel_event):
            sent.append(messages)
            return SimpleNamespace(content="ok")

        route = ChatRoute(self.config(), client_factory=lambda _: SimpleNamespace(chat_stream=stream))
        pairs = (
            ChatTurnPair("first <think>plan</think>question", "<think>hidden</think>public key=sk-synthetic"),
            ChatTurnPair("x" * 2_000, "y" * 2_000),
        )
        route.run("current sk-synthetic", prior_messages=[
            {"role": "user", "content": pairs[0].prompt}, {"role": "assistant", "content": pairs[0].response},
            {"role": "user", "content": pairs[1].prompt}, {"role": "assistant", "content": pairs[1].response},
            {"role": "system", "content": "ignored"}, {"role": "user", "content": "unanswered"},
        ])
        self.assertEqual(sent[0], build_readonly_chat_messages(pairs, "current sk-synthetic"))
        self.assertEqual([len(message["content"]) for message in sent[0]][2:4], [1_500, 1_500])


# --- Cross-surface parity gate ------------------------------------------------------------------------------------
# A shared policy lives once, in hivo.app_core. The helpers below read the core's public API from its own source and
# check by AST that each surface reaches it, instead of carrying a private copy that one surface could change alone.
_CORE = "hivo.app_core"
_SURFACES = {"tui": _ROOT / "hivo" / "tui", "desktop": _DESKTOP}


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _core_policies() -> tuple[dict[str, str], dict[str, tuple[str, ast.ClassDef]]]:
    """Public functions and classes of the core, so a newly shared policy is protected without editing this test."""
    functions: dict[str, str] = {}
    classes: dict[str, tuple[str, ast.ClassDef]] = {}
    for file in sorted((_ROOT / "hivo" / "app_core").glob("*.py")):
        for node in _parse(file).body:
            canonical = f"{_CORE}.{file.stem}.{getattr(node, 'name', '')}"
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                functions[node.name] = canonical
            elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                classes[node.name] = (canonical, node)
    return functions, classes


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None


def _core_aliases(tree: ast.AST) -> dict[str, str]:
    """Local names bound to the core, or to one of its modules or members, by any import style."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                canonical = f"{node.module}.{alias.name}"
                if canonical == _CORE or canonical.startswith(f"{_CORE}."):
                    aliases[alias.asname or alias.name] = canonical
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == _CORE or alias.name.startswith(f"{_CORE}."):
                    aliases[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
    return aliases


def _resolve(node: ast.AST, aliases: dict[str, str]) -> str | None:
    root, _, rest = (_dotted(node) or "").partition(".")
    return aliases[root] + (f".{rest}" if rest else "") if root in aliases else None


def _core_references(tree: ast.AST) -> set[str]:
    """Canonical core names a module actually uses; an unused import is not delegation."""
    aliases = _core_aliases(tree)
    return {
        resolved for node in ast.walk(tree)
        if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load)
        and (resolved := _resolve(node, aliases)) is not None
    }


def _forwards_parameters(call: ast.Call, function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A delegate passes its own parameters through untouched; any rewrite of the input is behavior of its own."""
    arguments = function.args
    names = {arg.arg for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)}
    names.update(arg.arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None)
    values = [*call.args, *(keyword.value for keyword in call.keywords)]
    values = [value.value if isinstance(value, ast.Starred) else value for value in values]
    return all(isinstance(value, ast.Name) and value.id in names for value in values)


def _surface_violations(tree: ast.AST, label: str) -> list[str]:
    """Forks of a shared policy: a same-named function that is not a thin delegate, or a class that rewrites one."""
    functions, classes = _core_policies()
    core_classes = {canonical: node for canonical, node in classes.values()}
    aliases = _core_aliases(tree)
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in functions:
            body = [item for item in node.body if not (isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant))]
            delegates = (
                len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Call)
                and _resolve(body[0].value.func, aliases) == functions[node.name]
                and _forwards_parameters(body[0].value, node)
            )
            if not delegates:
                problems.append(f"{label}: {node.name}() must only return {functions[node.name]}(...) of its own arguments")
        elif isinstance(node, ast.ClassDef):
            if node.name in classes:
                problems.append(f"{label}: redefines the core class {node.name}")
            for base in node.bases:
                parent = core_classes.get(_resolve(base, aliases) or "")
                if parent is None:
                    continue
                public = {item.name for item in parent.body if isinstance(item, ast.FunctionDef) and not item.name.startswith("_")}
                changed = sorted(public & {item.name for item in node.body if isinstance(item, ast.FunctionDef)})
                if changed:
                    problems.append(f"{label}: {node.name} overrides {', '.join(changed)} of {parent.name}")
    return problems


def _imported_modules(tree: ast.AST, package: str) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
            if base:
                modules.add(base)
                modules.update(f"{base}.{alias.name}" for alias in node.names)
    return modules


def _defined_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return names


# Which module of each surface consumes which shared policy. Only the desktop reports swarm telemetry.
_POLICY_CONSUMERS = {
    f"{_CORE}.redaction.redact_sensitive_text": {"tui": "safety.py", "desktop": "protocol.py"},
    f"{_CORE}.redaction.strip_think_blocks": {"desktop": "runtime_service.py"},
    f"{_CORE}.redaction.StreamVisibleFilter": {"tui": "safety.py", "desktop": "runtime_service.py"},
    f"{_CORE}.endpoints.normalize_ollama_loopback_url": {"tui": "config.py", "desktop": "model_discovery.py"},
    f"{_CORE}.endpoints.validate_local_model_tag": {"tui": "config.py", "desktop": "model_discovery.py"},
    f"{_CORE}.sessions.derive_session_title": {"tui": "session_store.py", "desktop": "runtime_service.py"},
    f"{_CORE}.sessions.is_auto_title_eligible": {"tui": "session_store.py", "desktop": "runtime_service.py"},
    f"{_CORE}.telemetry.normalize_swarm_stage_event": {"desktop": "runtime_service.py"},
}
# Everything else the desktop takes from the core, beyond the policies it shares with the terminal.
_DESKTOP_REFERENCES = {
    "protocol.py": {f"{_CORE}.redaction.redact_sensitive_text"},
    "project_memory.py": {f"{_CORE}.redaction.strip_think_blocks"},
    "model_discovery.py": {
        f"{_CORE}.endpoints.normalize_ollama_loopback_url", f"{_CORE}.endpoints.validate_local_model_tag",
        f"{_CORE}.endpoints.build_models_endpoint_url",
        f"{_CORE}.endpoints.resolve_preset_api_key", f"{_CORE}.endpoints.CLOUD_PRESETS",
    },
    "workspace_files.py": {f"{_CORE}.paths.validate_safe_relative_path"},
    "runtime_service.py": {
        f"{_CORE}.redaction.StreamVisibleFilter", f"{_CORE}.redaction.strip_think_blocks",
        f"{_CORE}.sessions.derive_session_title",
        f"{_CORE}.sessions.is_auto_title_eligible", f"{_CORE}.sessions.build_readonly_chat_messages",
        f"{_CORE}.telemetry.normalize_swarm_stage_event", f"{_CORE}.telemetry.normalize_worker_lifecycle_event",
        f"{_CORE}.paths.ensure_disjoint_state_dir",
    },
}
# Private copies of core policies that the desktop carried before the core was shared (other modules keep their own
# unrelated helpers of the same name, so the check is per file).
_RETIRED_DESKTOP_NAMES = {
    "protocol.py": {"_AUTHORIZATION_HEADER", "_QUOTED_AUTHORIZATION", "_BEARER_TOKEN", "_API_KEY"},
    "project_memory.py": {"_THINK_TAG"},
    "runtime_service.py": {
        "_THINK_BLOCK", "_THINK_TAG", "_THINK_PARTIAL", "_prefix_chain", "_OPEN_CREDENTIAL",
        "_QUOTED_AUTHORIZATION_KEY", "_QUOTED_AUTHORIZATION_START", "_COMPLETE_TOKENS", "_HOLD_LIMIT",
    },
    "model_discovery.py": {"_LOCALHOST_URL"},
}


class AstGateSelfTests(unittest.TestCase):
    """The gate has to be able to fail, so each rule is exercised against a synthetic fork."""

    def test_core_policies_include_the_five_shared_behaviors(self) -> None:
        functions, classes = _core_policies()
        self.assertEqual(functions["redact_sensitive_text"], f"{_CORE}.redaction.redact_sensitive_text")
        self.assertEqual(functions["normalize_ollama_loopback_url"], f"{_CORE}.endpoints.normalize_ollama_loopback_url")
        self.assertEqual(functions["derive_session_title"], f"{_CORE}.sessions.derive_session_title")
        self.assertEqual(functions["normalize_swarm_stage_event"], f"{_CORE}.telemetry.normalize_swarm_stage_event")
        self.assertEqual(classes["StreamVisibleFilter"][0], f"{_CORE}.redaction.StreamVisibleFilter")
        self.assertNotIn("_public_text", functions)  # Private helpers are not part of the public policy surface.

    def test_references_resolve_every_import_style_and_ignore_unused_imports(self) -> None:
        used = ast.parse(
            "from hivo.app_core import redaction, sessions as chats, telemetry\n"
            "from hivo.app_core.endpoints import normalize_ollama_loopback_url as loopback\n"
            "import hivo.app_core.paths\n"
            "import hivo.app_core.endpoints as endpoints\n"
            "from hivo import app_core\n"
            "def use(text):\n"
            "    return (redaction.redact_sensitive_text(text), chats.derive_session_title(text), loopback(text),\n"
            "            hivo.app_core.paths.validate_safe_relative_path, endpoints.CLOUD_PRESETS, app_core.sessions)\n"
        )
        references = _core_references(used)
        for expected in (
            "hivo.app_core.redaction.redact_sensitive_text", "hivo.app_core.sessions.derive_session_title",
            "hivo.app_core.endpoints.normalize_ollama_loopback_url", "hivo.app_core.paths.validate_safe_relative_path",
            "hivo.app_core.endpoints.CLOUD_PRESETS", "hivo.app_core.sessions",
        ):
            with self.subTest(reference=expected):
                self.assertIn(expected, references)
        self.assertNotIn("hivo.app_core.telemetry", references)  # Imported but never used.
        self.assertEqual(_core_references(ast.parse("from other.app_core import redaction\nredaction.x")), set())
        self.assertEqual(_core_references(ast.parse("from hivo.tools import ALL_TOOLS\nALL_TOOLS")), set())

    def test_thin_delegates_pass_and_forks_are_reported(self) -> None:
        delegate = (
            "from hivo.app_core import redaction\n"
            "def redact_sensitive_text(text):\n    '''Doc.'''\n    return redaction.redact_sensitive_text(text)\n"
        )
        self.assertEqual(_surface_violations(ast.parse(delegate), "delegate"), [])
        forwarding = (
            "from hivo.app_core.sessions import derive_session_title as core_title\n"
            "def derive_session_title(prompt, *, max_words=6, **options):\n"
            "    return core_title(prompt, max_words=max_words, **options)\n"
        )
        self.assertEqual(_surface_violations(ast.parse(forwarding), "forwarding"), [])
        forks = {
            "regex copy": "import re\ndef redact_sensitive_text(text):\n    return re.sub('sk-[a-z]+', '[REDACTED]', text)\n",
            "extra logic": "from hivo.app_core import redaction\ndef redact_sensitive_text(text):\n"
                           "    text = text.strip()\n    return redaction.redact_sensitive_text(text)\n",
            "wrong target": "from hivo.app_core import redaction\ndef redact_sensitive_text(text):\n"
                            "    return redaction.redact_data(text)\n",
            "rewritten argument": "from hivo.app_core import redaction\ndef redact_sensitive_text(text):\n"
                                  "    return redaction.redact_sensitive_text(text.strip())\n",
            "coerced argument": "from hivo.app_core import redaction\ndef redact_sensitive_text(text):\n"
                                "    return redaction.redact_sensitive_text(str(text))\n",
            "foreign argument": "from hivo.app_core import redaction\ndef redact_sensitive_text(text):\n"
                                "    return redaction.redact_sensitive_text(OTHER)\n",
            "unused import": "from hivo.app_core import redaction\ndef redact_sensitive_text(text):\n    return text\n",
            "title policy": "def derive_session_title(prompt):\n    return prompt[:20]\n",
            "swarm telemetry": "def normalize_swarm_stage_event(event, data):\n    return data\n",
        }
        for name, source in forks.items():
            with self.subTest(fork=name):
                self.assertTrue(_surface_violations(ast.parse(source), name))

    def test_stream_filter_subclasses_may_not_change_its_behavior(self) -> None:
        constructor_only = (
            "from hivo.app_core import redaction\n"
            "class Filter(redaction.StreamVisibleFilter):\n    def __init__(self, emit):\n        super().__init__(emit)\n"
        )
        self.assertEqual(_surface_violations(ast.parse(constructor_only), "constructor"), [])
        for name, source in {
            "feed": "from hivo.app_core import redaction\nclass Filter(redaction.StreamVisibleFilter):\n"
                    "    def feed(self, text, *, final=False):\n        pass\n",
            "flush": "from hivo.app_core.redaction import StreamVisibleFilter as Base\nclass Filter(Base):\n"
                     "    def flush(self):\n        pass\n",
            "copy": "class StreamVisibleFilter:\n    pass\n",
        }.items():
            with self.subTest(fork=name):
                self.assertTrue(_surface_violations(ast.parse(source), name))

    def test_import_collector_resolves_relative_imports_into_other_surfaces(self) -> None:
        tree = ast.parse("from ..tui import commands\nfrom .protocol import X\nimport hivo.tui.safety\nfrom . import runtime_common\n")
        modules = _imported_modules(tree, "hivo.desktop")
        self.assertIn("hivo.tui", modules)
        self.assertIn("hivo.tui.commands", modules)
        self.assertIn("hivo.tui.safety", modules)
        self.assertIn("hivo.desktop.protocol", modules)
        self.assertIn("hivo.desktop.runtime_common", modules)


class SurfaceDelegationMatrixTests(unittest.TestCase):
    """Every surface that exists on this base reaches the shared policies through the core."""

    @staticmethod
    def _surfaces() -> dict[str, Path]:
        return {name: path for name, path in _SURFACES.items() if (path / "__init__.py").is_file()}

    def test_each_surface_uses_the_shared_policies_it_consumes(self) -> None:
        functions, classes = _core_policies()
        published = {*functions.values(), *(canonical for canonical, _ in classes.values())}
        for policy, consumers in _POLICY_CONSUMERS.items():
            self.assertIn(policy, published, "the matrix drifted from the core's public API")
            for surface, name in consumers.items():
                if surface not in self._surfaces():
                    continue
                with self.subTest(policy=policy, surface=surface, file=name):
                    self.assertIn(policy, _core_references(_parse(_SURFACES[surface] / name)))

    def test_no_surface_forks_a_shared_policy(self) -> None:
        for surface, directory in self._surfaces().items():
            for file in sorted(directory.glob("*.py")):
                with self.subTest(surface=surface, file=file.name):
                    self.assertEqual(_surface_violations(_parse(file), f"{surface}/{file.name}"), [])

    def test_surfaces_do_not_import_each_other(self) -> None:
        for surface, directory in self._surfaces().items():
            others = [f"hivo.{other}" for other in _SURFACES if other != surface]
            for file in sorted(directory.glob("*.py")):
                with self.subTest(surface=surface, file=file.name):
                    for module in _imported_modules(_parse(file), f"hivo.{surface}"):
                        for other in others:
                            self.assertFalse(module == other or module.startswith(f"{other}."), f"{file.name} imports {module}")


@unittest.skipUnless(_HAS_DESKTOP, "hivo/desktop is not part of this checkout")
class DesktopDelegationTests(unittest.TestCase):
    """The desktop surface shares the terminal's redaction, endpoint, title and path policies, byte for byte."""

    _CHUNKED = (
        "see <think>private sk-hidden</think>public key=sk-synthetic done",
        "Bearer fixture.jwt+v/1=, keep this and Authorization: Basic opaque-value\r\nnext",
        "visible <think attr='1>x'>hidden</think>after <thi",
        "token=gsk_synthetic and nvapi-synthetic then AIzaSynthetic",
    )

    def setUp(self) -> None:
        fixture = TemporaryDirectory(prefix="parity-desktop-", dir=Path(__file__).resolve().parent)
        self.addCleanup(fixture.cleanup)
        self.base = Path(fixture.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.base)))
        self.enterContext(patch.dict(os.environ, {  # A developer's provider settings must never reach an offline test.
            "HIVO_CLOUD_PRESET": "openai", "HIVO_CLOUD_BASE_URL": "", "HIVO_CLOUD_MODEL": "", "OPENAI_BASE_URL": "",
            "HIVO_CLOUD_API_KEY": "", "OPENAI_API_KEY": "", "OLLAMA_BASE_URL": "", "HIVO_WORKER_MODEL": "",
            "OLLAMA_MODEL": "", "HIVO_STUDIO_ALLOW_TEST_RUNS": "",
        }))
        self.protocol = import_module("hivo.desktop.protocol")
        self.discovery = import_module("hivo.desktop.model_discovery")
        self.runtime = import_module("hivo.desktop.runtime_service")
        self.files = import_module("hivo.desktop.workspace_files")
        self.service_error = import_module("hivo.desktop.runtime_common").ServiceError

    @contextmanager
    def _service(self, **factories):
        with self.runtime.MiniHivoDesktopService(self.base / "appdata", **factories) as service:
            yield service, service.open_workspace(str(self.workspace))["workspace_id"]

    @staticmethod
    def _finish(service, session_id: str) -> dict:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = service.get_session(session_id)
            if state["run"] and state["run"]["status"] in {"completed", "verified", "failed", "failed_provider", "cancelled"}:
                return state
            time.sleep(0.01)
        raise AssertionError(f"The run did not finish: {state['run']}")

    def _run_run(self, service, session_id: str, run_id: str = "run_parity"):
        request = self.protocol.SubmitTurnRequest("client-parity", "Build the module.", "swarm", "auto_safe")
        state = {"run": {"status": "running"}, "plan": None, "diffs": {}, "approvals": {}, "clarifications": {},
                 "verification": [], "active_agents": {}}
        workspace_id = service.require_session(session_id)["workspace_id"]
        return self.runtime._Run(run_id, session_id, workspace_id, self.workspace, request, "message_parity", state)

    def test_desktop_modules_import_the_core_and_keep_no_private_copies(self) -> None:
        for name, references in _DESKTOP_REFERENCES.items():
            with self.subTest(file=name):
                self.assertLessEqual(references, _core_references(_parse(_DESKTOP / name)))
        for name, retired in _RETIRED_DESKTOP_NAMES.items():
            with self.subTest(file=name):
                self.assertEqual(_defined_names(_parse(_DESKTOP / name)) & retired, set(), f"{name} redefines a shared policy")
        visible = next(node for node in ast.walk(_parse(_DESKTOP / "runtime_service.py"))
                       if isinstance(node, ast.ClassDef) and node.name == "_VisibleText")
        # The desktop's stream filter is the core's filter with a constructor, nothing else.
        self.assertEqual({item.name for item in visible.body if isinstance(item, ast.FunctionDef)}, {"__init__"})

    def test_redaction_is_identical_across_core_desktop_and_terminal(self) -> None:
        samples = (
            "Authorization: Basic opaque-value", "Bearer fixture.jwt+v/1=, keep this", '{"api_key": "opaque-value"}',
            '{"x-api-key": "opaque-value", "keep": true}', "{'authorization' : 'Bearer opaque'}",
            "ordinary\r\nkey=sk-synthetic\r\nnext", "token_gsk_synthetic token:nvapi-synthetic token=AIzaSynthetic",
            "Bearer\tfixture.jwt+v/1=, keep this", "  padded sk-synthetic  \r\n", "\tTab Bearer fixture.jwt+v/1=\n\n",
            "plain text", "",
        )
        for sample in samples:
            with self.subTest(sample=sample[:24]):
                expected = redact_sensitive_text(sample)
                self.assertEqual(self.protocol.redact_sensitive_text(sample), expected)
                self.assertEqual(tui_safety.redact_secrets(sample), expected)
                self.assertEqual(self.protocol.redact_sensitive_text(expected), expected)
        self.assertIn(_MASK, self.protocol.redact_sensitive_text('{"api_key": "opaque-value"}'))  # Not a passthrough.
        self.assertEqual(self.protocol.redact_sensitive_text("nothing secret"), "nothing secret")

    def test_stream_filter_is_the_core_filter_at_every_split(self) -> None:
        self.assertTrue(issubclass(self.runtime._VisibleText, StreamVisibleFilter))
        for method in ("feed", "flush"):
            self.assertIs(getattr(self.runtime._VisibleText, method), getattr(StreamVisibleFilter, method))
        secrets = ("opaque-fixture-secret",)
        for source in (*self._CHUNKED, "safe opaque-fixture-secret and opaque-fixture-secret"):
            reference: list[str] = []
            StreamVisibleFilter(reference.append, secrets).feed(source, final=True)
            plain: list[str] = []
            StreamVisibleFilter(plain.append).feed(source, final=True)
            for cut in range(len(source) + 1):
                with self.subTest(source=source[:18], cut=cut):
                    desktop: list[str] = []
                    filter_ = self.runtime._VisibleText(desktop.append, secrets)
                    filter_.feed(source[:cut])
                    filter_.feed(source[cut:])
                    filter_.flush()
                    self.assertEqual("".join(desktop), "".join(reference))
                    terminal = tui_safety.StreamRedactor()
                    self.assertEqual(terminal.feed(source[:cut]) + terminal.feed(source[cut:]) + terminal.finish(),
                                     "".join(plain))
            self.assertEqual(self.runtime._public_text(source, secrets), "".join(reference))
            self.assertEqual(self.runtime._public_text(source, ()), "".join(plain))
        self.assertNotIn("opaque-fixture-secret", self.runtime._public_text("opaque-fixture-secret", secrets))

    def test_streaming_adapter_never_publishes_what_the_core_filter_withholds(self) -> None:
        source = "Plan <think>private opaque-fixture-secret</think>then answer key=sk-synthetic ok"
        expected: list[str] = []
        StreamVisibleFilter(expected.append, ("opaque-fixture-secret",)).feed(source, final=True)

        class Streaming:
            def __init__(self, chunks):
                self.chunks = chunks

            def chat_stream(self, messages, *, on_text_delta):
                for chunk in self.chunks:
                    on_text_delta(chunk)
                return ModelResponse(content="".join(self.chunks), finish_reason="stop")

        for size in (1, 3, 7, len(source)):
            with self.subTest(chunk=size):
                emitted: list[str] = []
                client = self.runtime._StreamingClient(
                    Streaming([source[i:i + size] for i in range(0, len(source), size)]), emitted.append, lambda: None,
                    threading.Event(), lambda exc: ProviderError(str(exc)), secrets=("opaque-fixture-secret",),
                )
                result = client.chat([{"role": "user", "content": "hello"}])
                self.assertEqual("".join(emitted), "".join(expected))
                self.assertNotIn("private", "".join(emitted))
                self.assertNotIn("private", result.content)
        # Nested <think> blocks and quoted tags are stripped identically in final responses and project memory.
        nested = "Before <think note='a>b'>outer <think>inner</think> outer tail</think>After<think/>!"
        nested_client = self.runtime._StreamingClient(
            Streaming([nested]), lambda _: None, lambda: None, threading.Event(), lambda exc: ProviderError(str(exc)),
        )
        self.assertEqual(nested_client.chat([{"role": "user", "content": "hi"}]).content, "Before After!")
        self.assertEqual(import_module("hivo.desktop.project_memory").strip_think_blocks(nested), "Before After!")
        # Desktop model tag normalization delegates to endpoints.validate_local_model_tag (trimming outer quotes).
        presets = self.discovery._cloud_presets()
        normalized, _ = self.discovery.normalize_provider_settings(
            {"worker_model": ' "qwen2.5-coder:3b" '},
            self.discovery.initial_provider_settings(None, presets),
            presets=presets, stored_keys=(),
        )
        self.assertEqual(normalized["ollama"]["model"], "qwen2.5-coder:3b")

    def test_ollama_urls_are_validated_by_the_core_for_every_surface(self) -> None:
        for url in ("http://localhost:11434/", "http://[::1]:8080", "http://127.0.0.1:1", "HTTP://LOCALHOST:11434"):
            with self.subTest(url=url):
                expected = normalize_ollama_loopback_url(url)
                self.assertEqual(self.discovery._local_worker_url(url), expected)
                self.assertEqual(self.discovery._discovery_base_url(url, ollama=True), expected)
                self.assertEqual(TuiConfig(self.workspace, self.base / "state", base_url=url).base_url, expected)
        bad_origins = (
            "http://127.0.0.2:11434", "http://remote.invalid:11434", "http://localhost.evil.invalid:11434",
            "https://localhost:11434", "http://localhost", "http://localhost:0", "http://localhost:65536",
            "http://user@localhost:11434", "http://localhost:11434?x=1", "http://localhost:11434#", "http://::1:11434",
            "http://2130706433:11434",
        )
        for url in bad_origins:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    normalize_ollama_loopback_url(url)
                with self.assertRaises((ValueError, self.service_error)):
                    self.discovery._local_worker_url(url)
                with self.assertRaises(self.service_error):
                    self.discovery._discovery_base_url(url, ollama=True)
                with self.assertRaises(ValueError):
                    TuiConfig(self.workspace, self.base / "state", base_url=url)
        # Discovery may address a path prefix on a loopback origin; a worker URL may not, and neither may leave loopback.
        self.assertEqual(self.discovery._discovery_base_url("http://localhost:11434/api/", ollama=True),
                         "http://127.0.0.1:11434/api")
        for url in ("http://localhost:11434/api", "http://localhost:11434//"):
            with self.assertRaises((ValueError, self.service_error)):
                self.discovery._local_worker_url(url)
        with self.assertRaises(self.service_error):
            self.discovery._discovery_base_url("http://remote.invalid:11434/api", ollama=True)

    def test_cloud_presets_and_endpoint_keys_are_the_core_presets(self) -> None:
        presets = self.discovery._cloud_presets()
        self.assertEqual(set(presets), set(CLOUD_PRESETS))
        blank = {name: "" for spec in CLOUD_PRESETS.values() for name in spec.env_keys}
        for name, spec in CLOUD_PRESETS.items():
            with self.subTest(preset=name):
                config = presets[name]
                self.assertEqual((config.base_url, config.model, config.api_key_env),
                                 (spec.default_base_url, spec.default_model, spec.env_keys[-1]))
                proxy = "https://proxy.invalid/v1"
                with patch.dict(os.environ, {**blank, spec.env_keys[-1]: "environment-fixture"}):
                    for url, key in ((spec.default_base_url, "environment-fixture"), (proxy, None)):
                        self.assertEqual(self.discovery.endpoint_key(name, url, presets=presets, keys={}), key)
                        self.assertEqual(resolve_preset_api_key(name, base_url=url), key)
                    registered = {(name, proxy): "registered-fixture"}
                    self.assertEqual(self.discovery.endpoint_key(name, proxy, presets=presets, keys=registered),
                                     "registered-fixture")
                self.assertIsNone(self.discovery.endpoint_key(name, spec.default_base_url, presets=presets, keys={}))

    def test_workspace_paths_and_app_data_follow_the_core_policy(self) -> None:
        for raw in (r"safe\file.py", "nested/dir/app.js"):
            with self.subTest(path=raw):
                self.assertEqual(self.files._path(self.workspace, raw), validate_safe_relative_path(self.workspace, raw))
                self.assertEqual(resolve_target_path(self.workspace, raw), validate_safe_relative_path(self.workspace, raw))
        for raw in (".env.local", "../escape.py", "nested/.git/config", "COM1.log", "/absolute.py", "nested/key.pem",
                    "id_rsa", "wild*card.txt", "name. "):
            with self.subTest(path=raw):
                with self.assertRaises(ValueError):
                    validate_safe_relative_path(self.workspace, raw)
                with self.assertRaises(self.service_error):
                    self.files._path(self.workspace, raw)
        app_data = self.base / "appdata"
        nested = app_data / "workspace"
        nested.mkdir(parents=True)
        with self._service() as (service, _):
            self.assertTrue(service.open_workspace(str(self.workspace)))
            for overlapping in (app_data, nested, self.base):
                with self.subTest(workspace=overlapping.name):
                    with self.assertRaises(ValueError):
                        ensure_disjoint_state_dir(app_data, overlapping)
                    with self.assertRaises(ValueError):
                        resolve_state_dir(app_data, overlapping)
                    with self.assertRaises(self.service_error):
                        service.open_workspace(str(overlapping))

    def test_session_titles_follow_the_core_policy_like_the_terminal_store(self) -> None:
        prompts = (
            "Explain these seven important things in detail", " \n# اشرح هذه الفكرة المهمة من فضلك\nتفاصيل",
            "```text\n# /ask /chat Describe this\n```", "Show Authorization: opaque-value\r\nmore", "```\n```",
        )

        class Chat:
            def chat(self, messages, **kwargs):
                return ModelResponse(content="Answered.", finish_reason="stop")

        def turn(service, session_id, prompt):
            service.submit_turn(session_id, {"message": prompt, "mode": "chat", "client_message_id": uuid4().hex})
            return self._finish(service, session_id)["title"]

        with self._service(worker_client_factory=Chat) as (service, workspace_id):
            for prompt in prompts:
                with self.subTest(prompt=prompt[:20]):
                    session_id = service.create_session(workspace_id)["session_id"]
                    derived = derive_session_title(prompt)
                    # Nothing meaningful to name the chat after leaves the placeholder; otherwise the core's title wins.
                    expected = "New chat" if is_auto_title_eligible(derived) else derived
                    self.assertEqual(turn(service, session_id, prompt), expected)
            for chosen in ("Named chat", "محادثة مخصصة", "Session abcd"):
                with self.subTest(chosen=chosen):
                    session_id = service.create_session(workspace_id, chosen)["session_id"]
                    self.assertEqual(turn(service, session_id, "Explain something else entirely"), chosen)
            for placeholder in ("New chat", "NEW CHAT", "Session a2b3c4"):
                with self.subTest(placeholder=placeholder):
                    session_id = service.create_session(workspace_id, placeholder)["session_id"]
                    self.assertEqual(turn(service, session_id, "Explain something else entirely"),
                                     "Explain something else entirely")

    def test_swarm_and_worker_events_are_normalized_by_the_core(self) -> None:
        payload = {
            "node_id": "swarm:worker:src/a.py", "parent_id": "swarm:planner", "role": "worker", "depth": 2,
            "label": "Layer 2 · Worker (src/a.py)", "status": "completed", "current_action": "", "target_files": ["src/a.py"],
            "summary": "Module staged",
        }
        recorded = ("agent_id", "parent_id", "depth", "kind", "role", "label", "status", "target_files", "summary")
        with self._service() as (service, workspace_id):
            session_id = service.create_session(workspace_id)["session_id"]
            run = self._run_run(service, session_id)
            expected = normalize_swarm_stage_event("stage_completed", payload)
            with patch.object(core_telemetry, "normalize_swarm_stage_event", wraps=normalize_swarm_stage_event) as core:
                service._swarm_event(run, "stage_completed", dict(payload))
            core.assert_called_once_with("stage_completed", payload, cancelled=False)
            record = run.state["active_agents"][expected.node_id]
            self.assertEqual({key: record.get(key) for key in recorded}, {
                "agent_id": expected.node_id, "parent_id": expected.parent_id, "depth": expected.depth, "kind": expected.kind,
                "role": expected.role, "label": expected.label, "status": expected.status,
                "target_files": list(expected.target_files), "summary": expected.summary,
            })
            self.assertNotIn("changed_files", record)  # A staged module is not a change the desktop has verified.
            self.assertEqual(run.swarm_agents, [])  # The stage already finished, so it no longer owns streamed text.
            service._swarm_event(run, "stage_started", {**payload, "status": "active"})
            self.assertEqual(run.swarm_agents, [expected.node_id])
            # Events the core ignores leave the desktop's agents untouched.
            before = json.dumps(run.state["active_agents"], sort_keys=True)
            for event, data in (("unrelated", payload), ("stage_started", {"label": "missing id"}),
                                ("layer_catch", {**payload, "node_id": " "})):
                service._swarm_event(run, event, data)
            self.assertEqual(json.dumps(run.state["active_agents"], sort_keys=True), before)
            # A cancelled run reports its interrupted stage as cancelled, as the core defines.
            run.stop = "cancelled"
            service._swarm_event(run, "stage_completed", {**payload, "status": "failed"})
            self.assertEqual(run.state["active_agents"][expected.node_id]["status"], "cancelled")
            self.assertEqual(normalize_swarm_stage_event("stage_completed", {**payload, "status": "failed"},
                                                         cancelled=True).status, "cancelled")

            run.stop = None
            events = (
                ("worker_started", {"dispatch_index": 3, "target_files": ["src/a.py", "src/b.py"], "label": "Local worker"}),
                ("worker_finished", {"dispatch_index": 3, "status": "done", "modified_files": ["src/a.py"]}),
            )
            for event, data in events:
                node = normalize_worker_lifecycle_event(event, data)
                service._runner_event(run, event, data)
                record = run.state["active_agents"][node.node_id]
                self.assertEqual((record["parent_id"], record["depth"], record["role"], record["status"]),
                                 (node.parent_id, node.depth, node.role, node.status))
            self.assertEqual((record["target_files"], record["changed_files"]), (["src/a.py", "src/b.py"], ["src/a.py"]))
            self.assertIsNone(normalize_worker_lifecycle_event("worker_tool", {"dispatch_index": 3}))


@unittest.skipUnless(_HAS_DESKTOP and _STUDIO_SPEC.is_file(), "the Studio live GUI runner is not part of this checkout")
class LiveGuiRunnerContractTests(unittest.TestCase):
    """The live GUI runner and its Playwright spec must agree, and the runner's own checks must be able to fail."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = import_module("scripts.run_gui_live_playwright")
        cls.spec = _STUDIO_SPEC.read_text(encoding="utf-8")
        starts = [match.start() for match in re.finditer(r'^  test\("case (\d+):', cls.spec, re.M)]
        ends = [*starts[1:], len(cls.spec)]
        cls.cases = {number: cls.spec[start:end] for number, (start, end) in enumerate(zip(starts, ends), 1)}

    def setUp(self) -> None:
        fixture = TemporaryDirectory(prefix="parity-runner-", dir=Path(__file__).resolve().parent)
        self.addCleanup(fixture.cleanup)
        self.base = Path(fixture.name)

    def _spec_list(self, name: str) -> list[str]:
        match = re.search(rf"const {name} = \[(.*?)\]", self.spec, re.S)
        self.assertIsNotNone(match, f"the spec no longer defines {name}")
        return re.findall(r'"([^"]+)"', match.group(1))

    def _case4(self):
        runner = self.runner
        folder = self.base / "case-4-workspace"
        folder.mkdir()
        runner.seed_case4_workspace(folder)
        first = b"def triple(n: int) -> int:\n    return n * 3\n"
        files = {
            "triple_mod.py": first + b"\n\ndef quadruple(n: int) -> int:\n    return n * 4\n",
            "str_ops.py": b"def reverse_text(s: str) -> str:\n    return s[::-1]\n",
            "app_rev.py": b"import sys\nfrom str_ops import reverse_text\nprint(reverse_text(sys.argv[1]))\n",
        }
        for name, data in files.items():
            (folder / name).write_bytes(data)
        digest = lambda data: {"sha256": sha256(data).hexdigest()}  # noqa: E731
        case = {
            "seed_files": {name: digest(data) for name, data in runner.CASE4_SEED_FILES.items()},
            "session_title": {"before": "New chat", "after": "Create a tripling helper module that"},
            "triple_mod_py": digest(first),
            "brownfield": {"triple_mod_py_before": digest(first), "triple_mod_py": digest(files["triple_mod.py"])},
            "swarm_artifacts": {name: digest(files[name]) for name in ("str_ops.py", "app_rev.py")},
            "screenshots": [f"case4-{number}.png" for number in range(runner.CASE4_SCREENSHOT_COUNT)],
        }
        session = {
            "title": "Create a tripling helper module that", "run": {"status": "verified"},
            "diffs": [{"path": "triple_mod.py", "change_type": "modified", "state": "verified"}],
        }

        def execute(_folder, command):
            if command[:3] == ["python3", "-B", "app_rev.py"]:
                return 0, "ovih\n"
            return 0, "21\n" + ("RESULT 21 -6 28 -8\n" if "triple_mod" in command[3] else "RESULT ovih ba\n")

        return folder, case, session, execute

    def test_cases_workspaces_screenshots_and_seeds_agree_with_the_spec(self) -> None:
        runner = self.runner
        self.assertEqual(sorted(self.cases), list(range(1, len(runner.CASE_IDS) + 1)))
        for number, case_id in enumerate(runner.CASE_IDS, 1):
            with self.subTest(case=case_id):
                self.assertIn(f'record(env, "{case_id}"', self.cases[number])
        for name in runner.WORKSPACE_ENV:
            self.assertIn(name, self.spec)
        sites = {number: len(re.findall(r'\bshot\(page, "', text)) for number, text in self.cases.items()}
        self.assertEqual((sites[3], sites[4]), (runner.CASE3_SCREENSHOT_COUNT, runner.CASE4_SCREENSHOT_COUNT))
        self.assertEqual(self._spec_list("SEED_FILES"), sorted(runner.CASE4_SEED_FILES))
        self.assertEqual(self._spec_list("SWARM_NODE_IDS"), list(runner.CASE3_SWARM_NODE_IDS))
        self.assertEqual(sorted([*self._spec_list("SEED_FILES"), *self._spec_list("CASE4_FINAL_FILES")]),
                         list(runner.CASE4_FILES))
        self.assertIn(runner.CASE4_TITLE_PLACEHOLDER, self.spec)

    def test_runner_reads_only_metrics_the_spec_writes(self) -> None:
        for number, function in ((1, "check_hello"), (2, "check_hello"), (3, "check_case3"), (4, "check_case4")):
            source = inspect.getsource(getattr(self.runner, function))
            keys = set(re.findall(r'nested\(\s*case,\s*"(\w+)"', source)) | set(re.findall(r'case\.get\("(\w+)"', source))
            self.assertTrue(keys, f"{function} reads no metrics")
            for key in keys | {"console_error_count", "page_error_count"}:
                with self.subTest(case=number, metric=key):
                    self.assertRegex(self.cases[number], rf"\b{key}\b")

    def test_dry_run_checks_spec_agreement_without_side_effects(self) -> None:
        runner = self.runner
        before = sorted(path.name for path in self.base.iterdir())
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.main(["--dry-run"]), 0)
        self.assertIn("Dry run passed", output.getvalue())
        stub = self.base / "stub.spec.ts"
        gate, names = "HIVO_LIVE_OLLAMA_E2E", " ".join(runner.WORKSPACE_ENV)
        for text, problem in (
            (f"{gate} {names} {' '.join(runner.CASE_IDS[:-1])}", runner.CASE_IDS[-1]),
            (f"{gate} {' '.join(runner.CASE_IDS)} {' '.join(runner.WORKSPACE_ENV[:-1])}", runner.WORKSPACE_ENV[-1]),
            (f"{names} {' '.join(runner.CASE_IDS)}", "not gated"),
        ):
            with self.subTest(problem=problem):
                stub.write_text(text, encoding="utf-8")
                with patch.object(runner, "SPEC", stub), self.assertRaisesRegex(runner.GuiLiveError, problem):
                    runner.main(["--dry-run"])
        stub.unlink()
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), before)

    def test_case4_seed_workspace_is_exactly_the_files_the_agent_will_offer(self) -> None:
        folder = self.base / "seeded"
        folder.mkdir()
        self.runner.seed_case4_workspace(folder)
        self.assertEqual(sorted(path.name for path in folder.iterdir()), sorted(self.runner.CASE4_SEED_FILES))
        for name, data in self.runner.CASE4_SEED_FILES.items():
            self.assertEqual((folder / name).read_bytes(), data)
        self.assertTrue(all(name.endswith((".py", ".txt")) for name in self.runner.CASE4_SEED_FILES))

    def test_case4_check_accepts_the_real_shape_and_rejects_every_tampering(self) -> None:
        folder, case, session, execute = self._case4()
        passed = self.runner.check_case4(case, folder, session, execute)
        self.assertTrue(passed["matches_gui_metrics"], passed)
        self.assertEqual(passed["workspace_files"], list(self.runner.CASE4_FILES))

        def breach(folder, case, session):
            (folder / "helper.py").write_bytes(b"def shout(text):\n    return text\n")

        def stray(folder, case, session):
            (folder / "stray.txt").write_text("unexpected", encoding="utf-8")

        def missing(folder, case, session):
            (folder / "app_rev.py").unlink()

        def edited_after_the_gui_read(folder, case, session):
            (folder / "triple_mod.py").write_bytes(b"def triple(n):\n    return 0\n")

        def edit_never_happened(folder, case, session):
            case["brownfield"]["triple_mod_py"] = dict(case["triple_mod_py"])

        def metrics_gap(folder, case, session):
            del case["swarm_artifacts"]

        tampering = {
            "seed overwritten": breach, "stray file": stray, "artifact missing": missing,
            "bytes differ from metrics": edited_after_the_gui_read, "edit never happened": edit_never_happened,
            "metrics missing": metrics_gap,
            "placeholder title": lambda f, c, s: (s.update(title="New chat"), c["session_title"].update(after="New chat")),
            "run not verified": lambda f, c, s: s["run"].update(status="failed"),
            "extra diff": lambda f, c, s: s["diffs"].append({"path": "helper.py", "change_type": "modified", "state": "verified"}),
            "screenshot missing": lambda f, c, s: c["screenshots"].pop(),
            "title differs from metrics": lambda f, c, s: s.update(title="Another title"),
        }
        for name, tamper in tampering.items():
            with self.subTest(tampering=name):
                folder, case, session, execute = self._case4_again()
                tamper(folder, case, session)
                self.assertFalse(self.runner.check_case4(case, folder, session, execute)["matches_gui_metrics"])
        folder, case, session, execute = self._case4_again()
        self.assertFalse(self.runner.check_case4(case, folder, None, execute)["matches_gui_metrics"])
        for name, unusable in {"sandbox unavailable": lambda f, c: (None, ""), "wrong result": lambda f, c: (0, "RESULT 21 -6 28 0\n"),
                               "crash": lambda f, c: (1, "RESULT 21 -6 28 -8\n")}.items():
            with self.subTest(sandbox=name):
                self.assertFalse(self.runner.check_case4(case, folder, session, unusable)["matches_gui_metrics"])

    def _case4_again(self):
        shutil_target = self.base / "case-4-workspace"
        if shutil_target.exists():
            for path in shutil_target.iterdir():
                path.unlink()
            shutil_target.rmdir()
        return self._case4()

    def test_case4_behavior_probes_run_only_in_the_injected_sandbox(self) -> None:
        folder, _, _, execute = self._case4()
        commands: list[list[str]] = []

        def recording(root, command):
            commands.append(command)
            return execute(root, command)

        with patch.object(subprocess, "run", side_effect=AssertionError("model code must not run on the host")):
            result = self.runner.check_case4_behavior(folder, recording)
        self.assertTrue(result["passed"], result)
        self.assertEqual(len(commands), 3)
        self.assertTrue(all(command[0] == "python3" for command in commands))

    def test_docker_executor_never_reports_an_unavailable_or_timed_out_run_as_executed(self) -> None:
        docker = import_module("hivo.desktop.docker_sandbox")
        outcomes = iter((
            docker.ContainerExecResult(False, None, "", "", False, unavailable_reason="offline"),
            docker.ContainerExecResult(True, None, "partial", "", True),
            docker.ContainerExecResult(True, 0, "ovih\n", "", False),
        ))
        seen = []

        class Sandbox:
            def __init__(self, *, staging_root):
                seen.append(staging_root)

            def run_in_container(self, folder, command, *, image, timeout_sec):
                seen.append((image, timeout_sec))
                return next(outcomes)

        with patch.object(self.runner, "IsolatedDockerSandbox", Sandbox):
            execute = self.runner.docker_executor(self.base / "staging")
            self.assertEqual([execute(self.base, ["python3", "-V"]) for _ in range(3)],
                             [(None, ""), (None, "partial"), (0, "ovih\n")])
        self.assertEqual(seen[0], self.base / "staging")
        self.assertTrue((self.base / "staging").is_dir())

    def test_docker_preflight_requires_the_daemon_and_the_sandbox_image(self) -> None:
        docker = import_module("hivo.desktop.docker_sandbox")
        runner = self.runner
        down = docker.DockerHealthStatus(False, None, "daemon is not running")
        up = docker.DockerHealthStatus(True, "29.0.0", "ok")
        with patch.object(runner, "probe_docker_status", return_value=down), self.assertRaisesRegex(runner.GuiLiveError, "daemon"):
            runner.preflight_docker()
        with patch.object(runner, "probe_docker_status", return_value=up):
            with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=1)):
                with self.assertRaisesRegex(runner.GuiLiveError, "docker pull"):
                    runner.preflight_docker()
            with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=0)):
                self.assertEqual(runner.preflight_docker()["status"], "passed")

    def test_case3_check_requires_exactly_the_seven_real_agents(self) -> None:
        runner = self.runner
        folder = self.base / "case-3-workspace"
        folder.mkdir()
        artifacts = {"README.md": b"# seed\n", "calc_core.py": b"def double_sum(a, b):\n    return (a + b) * 2\n",
                     "cli.py": b"from calc_core import double_sum\n"}
        for name, data in artifacts.items():
            (folder / name).write_bytes(data)
        ids = list(runner.CASE3_SWARM_NODE_IDS)
        case = {
            "seed_readme": {"sha256": sha256(artifacts["README.md"]).hexdigest()},
            "swarm_artifacts": {name: {"sha256": sha256(artifacts[name]).hexdigest()} for name in ("calc_core.py", "cli.py")},
            "screenshots": [f"case3-{number}.png" for number in range(runner.CASE3_SCREENSHOT_COUNT)],
            "swarm_agent_ids": ids,
        }
        self.assertEqual(len(ids), 7)
        self.assertNotIn("worker:1", ids)
        self.assertTrue(runner.check_case3(case, folder, list(reversed(ids)))["matches_gui_metrics"])
        for name, agents in {
            "legacy wrapper node": [*ids, "worker:1"], "verifier missing": ids[:-1], "unknown agent": [*ids[:-1], "swarm:extra"],
            "service unreadable": None,
        }.items():
            with self.subTest(agents=name):
                self.assertFalse(runner.check_case3(case, folder, agents)["matches_gui_metrics"])
        self.assertFalse(runner.check_case3({**case, "swarm_agent_ids": [*ids, "worker:1"]}, folder, ids)["matches_gui_metrics"])
        self.assertFalse(runner.check_case3({**case, "screenshots": case["screenshots"][:-1]}, folder, ids)["matches_gui_metrics"])
        (folder / "README.md").write_bytes(b"# changed\n")
        self.assertFalse(runner.check_case3(case, folder, ids)["matches_gui_metrics"])

    def test_hello_check_never_equates_two_missing_values(self) -> None:
        folder = self.base / "case-1-workspace"
        folder.mkdir()
        self.assertFalse(self.runner.check_hello({}, folder)["matches_gui_metrics"])
        (folder / "hello.html").write_bytes(b"<h1>Hello</h1>")
        digest = sha256(b"<h1>Hello</h1>").hexdigest()
        self.assertFalse(self.runner.check_hello({"hello_html": {"sha256": "0" * 64}}, folder)["matches_gui_metrics"])
        self.assertTrue(self.runner.check_hello({"hello_html": {"sha256": digest}}, folder)["matches_gui_metrics"])


if __name__ == "__main__":
    unittest.main()
