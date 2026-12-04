"""Offline terminal tests: real persistence and provider framing, scripted inference."""

from __future__ import annotations

import ast
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
import hashlib
from importlib.util import resolve_name
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from hivo.app_core.endpoints import CLOUD_PRESETS
from hivo.providers import ModelResponse, ProviderError, create_client
from hivo.tui import cli
from hivo.tui.config import CLOUD_PROVIDERS, TuiConfig, cloud_endpoint, cloud_key_present, resolve_state_dir
from hivo.tui.controller import TuiController
from hivo.tui.doctor import run_doctor
from hivo.tui.routes import ChatRoute, HybridRoute, RouteResult, SingleFileRoute, SwarmRoute
from hivo.tui.safety import compact_line, escape_terminal_text
from hivo.tui.session_store import SqliteSessionStore
from hivo.tui.trace_sink import JsonlTraceSink
from hivo.tui.view import PlainTuiView, RichTuiView


def _tool_reply(name, arguments):
    return ModelResponse(finish_reason="tool_calls", tool_calls=(
        {"id": name, "function": {"name": name, "arguments": arguments}},
    ))


class TuiFixture(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix="tui-fixture-", dir=Path(__file__).resolve().parent)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "state"

    def config(self, **args):
        return TuiConfig(self.workspace, self.state, **args)

    def run_cli(self, *args, state=None):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = cli.main(["--workspace", str(self.workspace), "--state-dir", str(state or self.state), *args])
        return code, output.getvalue(), error.getvalue()


class SafetyAndStateTests(TuiFixture):
    def test_workspace_and_state_cannot_contain_each_other(self):
        nested = self.workspace / "forbidden"
        for path in (self.workspace, nested, self.root):
            with self.subTest(path=path.name), self.assertRaisesRegex(ValueError, "disjoint"):
                resolve_state_dir(path, self.workspace)
        with patch.dict(os.environ, {"HIVO_TUI_STATE_DIR": str(nested)}):
            with self.assertRaisesRegex(ValueError, "disjoint"):
                resolve_state_dir(None, self.workspace)
            self.assertEqual(resolve_state_dir(self.state, self.workspace), self.state)
        code, _, error = self.run_cli("--sessions", state=nested)
        self.assertEqual(code, 2)
        self.assertIn("disjoint", error)
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_state_artifacts_refuse_a_directory_redirected_after_configuration(self):
        config = self.config()
        original_resolve = Path.resolve

        def resolve_with_replacement(path, *args, **kwargs):
            if path == config.state_dir:
                return config.workspace_root
            return original_resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", resolve_with_replacement):
            with self.assertRaisesRegex(ValueError, "state directory"):
                with JsonlTraceSink(config.state_dir, "session-a", "turn-a"):
                    pass
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_target_paths_and_ollama_endpoint_are_validated(self):
        for target in (
            "/absolute.py", r"C:\absolute.py", "C:relative.py", r"..\escape.py", "a/../app.py", ".git/HEAD",
            "nested/.ENV", "private.PEM", ".key", "nested/server.key", "app.py:stream", "NUL",
        ):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.config(target_file=target)
        for url in ("http://example.test:11434", "http://127.0.0.1", "http://127.0.0.1:11434/api"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.config(base_url=url)
        config = self.config(target_file=r"src\app.py")
        self.assertEqual(config.target_file, "src/app.py")
        with self.assertRaises(FrozenInstanceError):
            config.mode = "swarm"

    def test_config_rejects_quote_only_and_control_character_model_tags(self):
        for model in ('"', "'", '""', "''", "coder:\x00local", "coder:local\x7f"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                self.config(model=model)

    def test_localhost_ollama_urls_and_model_tags_normalize_like_the_desktop_app(self):
        for given, expected in (
            ("http://localhost:11434/", "http://127.0.0.1:11434"),
            ("HTTP://LOCALHOST:8080", "http://127.0.0.1:8080"),
            ("http://[::1]:11434/", "http://[::1]:11434"),
        ):
            with self.subTest(url=given):
                self.assertEqual(self.config(base_url=given).base_url, expected)
        health = Mock(return_value={"model_present": True})
        with patch("hivo.tui.cli.run_doctor", side_effect=lambda config: run_doctor(config, probe_fn=health)):
            code, _, error = self.run_cli("--doctor", "--base-url", "http://localhost:11434/")
        self.assertEqual(code, 0, error)
        self.assertEqual(health.call_args.args[0].base_url, "http://127.0.0.1:11434")
        for url in (
            "http://localhost", "http://localhost:0", "http://localhost:65536", "http://localhost:11434/api",
            "https://localhost:11434", "http://localhost.evil.invalid:11434", "http://user@localhost:11434",
            "http://example.test:11434", "http://localhost:11434?",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.config(base_url=url)
        self.assertEqual(self.config(model='  "coder:local"  ').model, "coder:local")
        for tag in ("coder:cloud", "coder-cloud", "two tags", "coder\u202e"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                self.config(model=tag)

    def test_every_shared_cloud_preset_builds_an_endpoint_and_reads_its_own_key(self):
        blank = {name: "" for spec in CLOUD_PRESETS.values() for name in spec.env_keys}
        self.assertEqual(CLOUD_PROVIDERS, tuple(CLOUD_PRESETS))
        self.assertEqual(set(CLOUD_PROVIDERS), {"openai", "groq", "nvidia", "openrouter", "cerebras", "gemini", "deepseek"})
        for name, spec in CLOUD_PRESETS.items():
            with self.subTest(preset=name), patch.dict(os.environ, blank):
                self.assertEqual(self.config(cloud_provider=name).cloud_provider, name)
                endpoint = cloud_endpoint(name)
                self.assertEqual(
                    (endpoint.provider_type, endpoint.base_url, endpoint.model),
                    ("openai_compat", spec.default_base_url, spec.default_model),
                )
                self.assertFalse(cloud_key_present(endpoint))
                with patch.dict(os.environ, {spec.env_keys[-1]: "fixture-key"}):
                    endpoint = cloud_endpoint(name)
                    self.assertEqual(endpoint.api_key_env, spec.env_keys[-1])
                    self.assertTrue(cloud_key_present(endpoint))
        with patch.dict(os.environ, {**blank, "OPENAI_API_KEY": "fixture-a", "HIVO_CLOUD_API_KEY": "fixture-b"}):
            self.assertEqual(cloud_endpoint("openai").api_key_env, "HIVO_CLOUD_API_KEY")
        with patch.dict(os.environ, blank):
            self.assertEqual(cloud_endpoint("OpenAI").api_key_env, "OPENAI_API_KEY")
            self.assertEqual(cloud_endpoint("nvidia_nim").base_url, CLOUD_PRESETS["nvidia"].default_base_url)
            for unknown in ("mistral", "", "open ai"):
                with self.subTest(provider=unknown), self.assertRaisesRegex(ValueError, "Unknown cloud provider"):
                    cloud_endpoint(unknown)
            with self.assertRaises(ValueError):
                self.config(cloud_provider="mistral")

    def test_newly_shared_presets_work_in_doctor_and_hybrid_route(self):
        blank = {name: "" for spec in CLOUD_PRESETS.values() for name in spec.env_keys}
        with patch("hivo.tui.cli.run_doctor", side_effect=lambda config: run_doctor(
            config, probe_fn=lambda _: {"model_present": True},
        )):
            with patch.dict(os.environ, {**blank, "DEEPSEEK_API_KEY": "fixture-key"}):
                code, out, err = self.run_cli("--doctor", "--cloud-provider", "deepseek")
                self.assertEqual(code, 0, err)
                self.assertIn("DEEPSEEK_API_KEY is set", out)
                self.assertNotIn("fixture-key", out + err)
            with patch.dict(os.environ, blank):
                code, out, _ = self.run_cli("--doctor", "--cloud-provider", "deepseek")
                self.assertEqual(code, 2)
                self.assertIn("set DEEPSEEK_API_KEY for deepseek", out)
        finished = SimpleNamespace(
            status="completed", verification_status="not_checked", final_response="ok", modified_files=(),
            worker_runs=(), error=None,
        )
        route = HybridRoute(self.config(mode="hybrid", cloud_provider="deepseek"))
        with patch("hivo.tui.routes.HybridAgentRunner") as runner:
            runner.return_value.run.return_value = finished
            with patch.dict(os.environ, blank):
                missing = route.run("build")
                self.assertEqual(missing.status, "blocked")
                self.assertIn("DEEPSEEK_API_KEY", missing.summary)
                runner.assert_not_called()
            with patch.dict(os.environ, {**blank, "DEEPSEEK_API_KEY": "fixture-key"}):
                result = route.run("build")
        orchestrator = runner.call_args.args[1].orchestrator
        self.assertEqual(result.status, "completed")
        self.assertEqual((orchestrator.base_url, orchestrator.api_key_env), ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"))

    def test_terminal_escapes_control_sequences_and_limits_compact_lines(self):
        self.assertEqual(
            escape_terminal_text("\tgo\n\x1b[2J\r\x9b\u202e\u2069\ud800"),
            "\tgo\n\\x1b[2J\\x0d\\x9b\\u202e\\u2069\\ud800",
        )
        self.assertEqual(compact_line("  word\n\ttail extra", limit=12), "word tail...")
        self.assertEqual(compact_line("long", limit=2), "..")
        self.assertEqual(compact_line("long", limit=0), "")

    def test_swarm_progress_displays_the_v2_stage_label_and_action_literally(self):
        output = io.StringIO()
        view = PlainTuiView(output, verbose=True)
        view.progress("stage_started", {
            "node_id": "swarm:worker:app.py", "role": "worker", "label": "Layer 2 · Worker (app.py)",
            "current_action": "Drafting and checking the module\x1b[2J",
        })
        self.assertIn("Layer 2 · Worker (app.py)", output.getvalue())
        self.assertIn("Drafting and checking the module\\x1b[2J", output.getvalue())
        self.assertNotIn("\x1b", output.getvalue())

    def test_trace_redacts_nested_values_and_refuses_unsafe_or_reused_ids(self):
        fake = ("sk-secret-synthetic", "gsk_synthetic", "nvapi-synthetic", "AIzaSynthetic", "Bearer sample-token")
        with self.assertRaises(ValueError):
            JsonlTraceSink(self.state, "../escape", "turn-a")
        self.assertFalse(self.state.exists())
        with JsonlTraceSink(self.state, "session-a", "turn-a") as sink:
            sink.emit("progress", {"nested": [{fake[0]: list(fake)}], "count": 2})
            sink.emit("finished")
        self.assertEqual(sink.path, self.state / "logs" / "session-a" / "turn-a.jsonl")
        text = sink.path.read_text(encoding="utf-8")
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual([row["seq"] for row in rows], [1, 2])
        self.assertEqual(set(rows[0]), {"seq", "ts", "elapsed_ms", "event", "data"})
        self.assertGreaterEqual(rows[1]["elapsed_ms"], rows[0]["elapsed_ms"])
        for token in fake:
            self.assertNotIn(token, text)
        # The shared redactor keeps the "Bearer" scheme word and masks only the credential.
        self.assertEqual(rows[0]["data"]["nested"][0]["[REDACTED]"], ["[REDACTED]"] * 4 + ["Bearer [REDACTED]"])
        with self.assertRaises(FileExistsError):
            JsonlTraceSink(self.state, "session-a", "turn-a")
        self.assertEqual(sink.path.read_text(encoding="utf-8"), text)

    def test_store_resolves_exact_id_unique_prefix_and_casefolded_name(self):
        ids = ["abcd0" + "0" * 27, "abcd1" + "1" * 27, "efab2" + "2" * 27]
        with (
            patch("hivo.tui.session_store.sqlite3.connect", wraps=sqlite3.connect) as connect,
            SqliteSessionStore(self.state) as store,
        ):
            connect.assert_called_once_with(store.path, timeout=5.0)
            with patch("hivo.tui.session_store.uuid4", side_effect=[SimpleNamespace(hex=id_) for id_ in ids]):
                first = store.create_session(self.workspace, name="Straße")
                second = store.create_session(self.workspace, name="Other")
                store.create_session(self.workspace, name="another")
            self.assertTrue(store.path.is_file())
            for pragma, expected in (("journal_mode", "wal"), ("synchronous", 2), ("foreign_keys", 1), ("busy_timeout", 5000)):
                self.assertEqual(store._db.execute("PRAGMA " + pragma).fetchone()[0], expected)
            self.assertEqual(store.resolve_session(first.session_id), first)
            self.assertEqual(store.resolve_session(second.session_id[:5]), second)
            self.assertEqual(store.resolve_session("STRASSE"), first)
            with self.assertRaisesRegex(ValueError, "four characters"):
                store.resolve_session("abc")
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                store.resolve_session("abcd")
            store.rename_session(second.session_id, "STRASSE")
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                store.resolve_session("straße")

    def test_store_releases_failed_finish_lock_but_keeps_live_lock_for_invalid_status(self):
        with SqliteSessionStore(self.state) as store:
            session = store.create_session(self.workspace)
            turn = store.start_turn(session.session_id, "Do not save a partial outcome.")
            with self.assertRaisesRegex(ValueError, "terminal route status"):
                store.finish_turn(turn.turn_id, status="running", summary="Invalid")
            with SqliteSessionStore(self.state) as second:
                self.assertEqual(second.get_turn(turn.turn_id).status, "running")

            store._db.execute("""
                CREATE TRIGGER reject_finish BEFORE UPDATE ON turns
                WHEN NEW.status = 'completed' BEGIN SELECT RAISE(ABORT, 'outcome refused'); END
            """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "outcome refused"):
                store.finish_turn(turn.turn_id, status="completed", summary="Not saved", response_text="partial")
            self.assertFalse((self.state / "locks" / f"{turn.turn_id}.lock").exists())
            with SqliteSessionStore(self.state) as reopened:
                recovered = reopened.get_turn(turn.turn_id)
                self.assertEqual((recovered.status, recovered.response_text), ("interrupted", ""))

    def test_startup_marks_interrupted_turn_and_never_uses_saved_route_as_authority(self):
        with SqliteSessionStore(self.state) as store:
            session = store.create_session(self.workspace, name="Saved swarm", mode="swarm", model="old:tag")
            turn = store.start_turn(session.session_id, "This task must not be replayed")
            self.assertEqual(turn.status, "running")
            with JsonlTraceSink(self.state, session.session_id, turn.turn_id) as sink:
                sink.emit("started")
        route = Mock(side_effect=AssertionError("History must not execute a task"))
        output = io.StringIO()
        with SqliteSessionStore(self.state) as store:
            controller = TuiController(self.config(), store, PlainTuiView(output), route_factory=route)
            controller.initialize_session(ref=session.session_id)
            self.assertEqual((controller.config.mode, controller.config.model), ("chat", "qwen2.5-coder:3b"))
            controller.handle_input("/history")
            controller.handle_input("/logs")
            interrupted = store.history(session.session_id)
            self.assertEqual(len(interrupted), 1)
            self.assertEqual(interrupted[0].status, "interrupted")
            self.assertEqual(interrupted[0].summary, "Interrupted before completion — not replayed")
            self.assertIsNotNone(interrupted[0].finished_at)
            self.assertIn(str(sink.path), output.getvalue())
            with self.assertRaisesRegex(ValueError, "running turn"):
                store.finish_turn(turn.turn_id, status="completed", summary="Must not overwrite interruption")
        route.assert_not_called()
        self.assertEqual(list(self.workspace.iterdir()), [])


class RouteTests(TuiFixture):
    def test_chat_streams_real_ollama_framing_without_workspace_authority(self):
        received, requests = [], []
        cancel = Event()

        def transport(url, method, headers, body, timeout):
            requests.append((url, json.loads(body)))
            yield b'{"message":{"content":"Hello "},"done":false}\n'
            self.assertEqual(received, ["Hello "])
            yield b'{"message":{"content":"world"},"done":true}\n'

        config = self.config()
        factory = Mock(side_effect=lambda endpoint: create_client(endpoint, stream_transport=transport))
        route = ChatRoute(config, client_factory=factory)
        result = route.run(
            "fresh prompt", cancel_event=cancel, on_text_delta=received.append,
            prior_messages=(
                {"role": "user", "content": "earlier question"},
                {"role": "assistant", "content": "earlier answer", "tool_calls": "not conversation text"},
                {"role": "system", "content": "not conversation text"},
            ),
        )
        self.assertEqual((result.status, result.response_text, result.streamed_chunks), ("completed", "Hello world", 2))
        self.assertEqual(received, ["Hello ", "world"])
        self.assertEqual(requests[0][1]["messages"], [
            {"role": "user", "content": "earlier question"},
            {"role": "assistant", "content": "earlier answer"},
            {"role": "user", "content": "fresh prompt"},
        ])
        self.assertNotIn("tools", requests[0][1])
        self.assertFalse(factory.call_args.args[0].think)
        self.assertEqual(result.changed_files, [])
        self.assertEqual(list(self.workspace.iterdir()), [])
        cancel.set()
        self.assertEqual(route.run("must not dispatch", cancel_event=cancel).status, "cancelled")
        factory.assert_called_once()

    def test_chat_reports_incomplete_stream_as_failure_and_cooperative_cancel_as_cancelled(self):
        def partial(*_):
            yield b'{"message":{"content":"partial"},"done":false}\n'

        route = ChatRoute(self.config(), client_factory=lambda endpoint: create_client(endpoint, stream_transport=partial))
        result = route.run("incomplete")
        self.assertEqual((result.status, result.response_text), ("failed", "partial"))
        self.assertIn("did not complete", result.summary)
        token = Event()
        cancelled = route.run("cancel after delta", cancel_event=token, on_text_delta=lambda _: token.set())
        self.assertEqual((cancelled.status, cancelled.response_text, cancelled.streamed_chunks), ("cancelled", "partial", 1))

    def test_chat_request_applies_the_shared_public_history_policy(self):
        sent = []

        def stream(messages, *, on_text_delta, cancel_event):
            sent.append(messages)
            return SimpleNamespace(content="ok")

        route = ChatRoute(self.config(), client_factory=lambda _: SimpleNamespace(chat_stream=stream))
        current = "Current sk-synthetic-secret prompt"
        route.run(current, prior_messages=[
            {"role": "user", "content": "first <think>plan</think>question"},
            {"role": "assistant", "content": "<think>hidden</think>public answer sk-synthetic-secret"},
        ])
        self.assertEqual(sent[0], [
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "public answer [REDACTED]"},
            {"role": "user", "content": current},  # The current prompt is sent verbatim.
        ])
        pairs = [
            message for index in range(7)
            for message in ({"role": "user", "content": f"q{index}"}, {"role": "assistant", "content": f"a{index}"})
        ]
        route.run("next", prior_messages=[
            *pairs, {"role": "system", "content": "ignored"}, {"role": "user", "content": "unanswered question"},
        ])
        self.assertEqual(sent[1], [*pairs[2:], {"role": "user", "content": "next"}])  # Newest six complete pairs.
        route.run("overflow", prior_messages=[{"role": "user", "content": "q"}, {"role": "assistant", "content": "x" * 2_000}])
        self.assertEqual([len(message["content"]) for message in sent[2]], [1, 1_500, len("overflow")])

    def test_single_file_refuses_missing_target_and_diffs_bytes_without_fabricated_check(self):
        config = self.config(mode="single_file")
        with patch("hivo.tui.routes.run_local_task") as engine:
            blocked = SingleFileRoute(config).run("write app")
            engine.assert_not_called()
        self.assertEqual(blocked.status, "blocked")
        self.assertEqual(blocked.summary, "Set a target file first: /mode single_file <relative/path.py> or pass --target-file.")
        target = self.workspace / "app.py"
        target.write_bytes(b"old = 1\r\n")

        def old_engine(root, prompt, *, target_file, model, base_url, check):
            self.assertIsNone(check)
            self.assertEqual((root, target_file, prompt), (self.workspace, "app.py", "write app"))
            candidate = b"new = 2\r\n"
            (root / target_file).write_bytes(candidate)
            return SimpleNamespace(
                status="unverified", artifact_sha256=hashlib.sha256(candidate).hexdigest(),
                trace=({"event": "worker_turn", "turn": 1},), error=None,
            )

        events = []
        with patch("hivo.tui.routes.run_local_task", old_engine):
            result = SingleFileRoute(replace(config, target_file="app.py")).run(
                "write app", event_callback=lambda event, data: events.append((event, data)),
            )
        self.assertEqual((result.status, result.summary), ("completed", "Candidate written (syntax-checked; unverified)"))
        self.assertEqual(result.changed_files, ["app.py"])
        self.assertIn("-old = 1\r\n+new = 2\r\n", result.unified_diff)
        self.assertEqual(events, [("worker_turn", {"turn": 1})])
        self.assertEqual(target.read_bytes(), b"new = 2\r\n")

    def test_single_file_forwards_live_events_and_explicit_check_but_needs_artifact_digest(self):
        candidate = b"value = 2"
        explicit_check = Mock(side_effect=lambda data: None if data == candidate else "Unlike the expected bytes")
        config = self.config(mode="single_file", target_file="app.py")
        token = Event()

        def new_engine(root, prompt, *, target_file, model, base_url, check, event_callback, cancel_event):
            self.assertIs(check, explicit_check)
            self.assertIs(cancel_event, token)
            event_callback("worker_stage", {"stage": "write"})
            self.assertIsNone(check(candidate))
            (root / target_file).write_bytes(candidate)
            return SimpleNamespace(status="verified", artifact_sha256=hashlib.sha256(candidate).hexdigest(), error=None)

        with patch("hivo.tui.routes.run_local_task", new_engine):
            verified = SingleFileRoute(config, check=explicit_check).run("write app", cancel_event=token)
        self.assertEqual((verified.status, verified.summary), ("completed", "Verified"))
        self.assertEqual(verified.progress_events, [{"event": "worker_stage", "stage": "write"}])
        self.assertIn("+value = 2\n\\ No newline at end of file", verified.unified_diff)
        with patch("hivo.tui.routes.run_local_task", return_value=SimpleNamespace(status="verified", artifact_sha256=None, error="No digest")):
            refused = SingleFileRoute(config).run("cannot verify")
        self.assertEqual((refused.status, refused.error, refused.changed_files), ("failed", "No digest", []))

    def test_single_file_asks_for_a_missing_target_only_through_an_attached_prompter(self):
        config = self.config(mode="single_file")
        question = "Which workspace-relative file should single_file mode create or edit?"
        asked = []

        def prompter(text, options):
            asked.append((text, tuple(options)))
            return r"  .\app.py  "

        def engine(root, prompt, *, target_file, model, base_url, check):
            self.assertEqual(target_file, "app.py")
            (root / target_file).write_bytes(b"x = 1\n")
            return SimpleNamespace(status="unverified", artifact_sha256="digest")

        with patch("hivo.tui.routes.run_local_task", engine):
            result = SingleFileRoute(config).run("write app", user_prompter=prompter)
        self.assertEqual((result.status, result.changed_files), ("completed", ["app.py"]))
        self.assertEqual(asked, [(question, ())])
        (self.workspace / "app.py").unlink()
        missing = "Set a target file first: /mode single_file <relative/path.py> or pass --target-file."
        for answer in ("../escape.py", ".env", "nested\\..\\app.py", "   ", "", None):
            with self.subTest(answer=answer), patch("hivo.tui.routes.run_local_task") as unused:
                result = SingleFileRoute(config).run("write app", user_prompter=lambda *_: answer)
                unused.assert_not_called()
            self.assertEqual(result.status, "blocked")
            if answer is None or not answer.strip():
                self.assertEqual(result.summary, missing)
            else:
                self.assertNotEqual(result.summary, missing)
        configured = Mock()
        with patch("hivo.tui.routes.run_local_task", engine):
            SingleFileRoute(replace(config, target_file="app.py")).run("write app", user_prompter=configured)
        configured.assert_not_called()
        self.assertEqual(list(self.workspace.iterdir()), [self.workspace / "app.py"])

    def test_single_file_cancel_after_write_rolls_back_new_source_draft(self):
        target = self.workspace / "cancelled.py"
        candidate = b"print(17)\n"
        client = SimpleNamespace(chat=Mock(return_value=ModelResponse(
            content=f"```python\n{candidate.decode('utf-8')}```", finish_reason="stop",
        )))
        token, observed = Event(), []

        def progress(event, data):
            if event == "worker_tool" and data["tool"] == "write_file" and data["ok"]:
                observed.append(target.read_bytes())
                token.set()

        route = SingleFileRoute(self.config(mode="single_file", target_file=target.name))
        with patch("hivo.hybrid.local.create_client", return_value=client):
            result = route.run("Write a program that prints 17.", cancel_event=token, event_callback=progress)
        self.assertEqual(observed, [candidate])
        self.assertEqual((result.status, result.changed_files, result.unified_diff), ("cancelled", [], ""))
        self.assertFalse(target.exists())
        client.chat.assert_called_once()

    def test_hybrid_cancel_after_worker_write_restores_exact_original_and_skips_next_model_turn(self):
        target = self.workspace / "label.txt"
        original = b"old label\r\n"
        target.write_bytes(original)

        def tool_reply(name, arguments):
            return ModelResponse(finish_reason="tool_calls", tool_calls=(
                {"id": name, "function": {"name": name, "arguments": arguments}},
            ))

        done = ModelResponse(content="Done.", finish_reason="stop")
        orchestrator = SimpleNamespace(chat=Mock(side_effect=[
            tool_reply("dispatch_worker", {"task": "Replace the label.", "target_files": [target.name]}), done,
        ]))
        worker = SimpleNamespace(chat=Mock(side_effect=[
            tool_reply("write_file", {"path": target.name, "content": "new label\n", "overwrite": True}), done,
        ]))
        token, observed = Event(), []

        def progress(event, data):
            if event == "worker_tool" and data["tool"] == "write_file" and data["ok"]:
                observed.append(target.read_bytes())
                token.set()

        route = HybridRoute(self.config(mode="hybrid", local_orchestrator=True))
        with patch("hivo.hybrid.runner.create_client", side_effect=[orchestrator, worker]):
            result = route.run("Update the label.", cancel_event=token, event_callback=progress)
        self.assertEqual(observed, [b"new label\r\n"])
        self.assertEqual((result.status, result.changed_files, result.unified_diff), ("cancelled", [], ""))
        self.assertEqual(target.read_bytes(), original)
        orchestrator.chat.assert_called_once()
        worker.chat.assert_called_once()

    def test_hybrid_requires_explicit_setup_and_wires_scratch_events_and_worker_diffs(self):
        config = self.config(mode="hybrid")
        with patch("hivo.tui.routes.HybridAgentRunner") as runner, patch.dict(os.environ, {"GROQ_API_KEY": ""}):
            self.assertEqual(HybridRoute(config).run("build").status, "blocked")
            missing_key = HybridRoute(replace(config, cloud_provider="groq")).run("build")
            self.assertEqual(missing_key.status, "blocked")
            self.assertIn("GROQ_API_KEY", missing_key.summary)
            runner.assert_not_called()

        def construct(root, settings, *, event_callback, scratch_dir):
            self.assertEqual(root, self.workspace)
            self.assertEqual(scratch_dir, self.state / "scratch" / "turn-example")
            self.assertEqual(settings.orchestrator.provider_type, "ollama")
            self.assertFalse(settings.worker.think)

            def run(prompt):
                self.assertEqual(prompt, "build")
                event_callback("worker_turn", {"event": "worker_turn", "dispatch_index": 1})
                return SimpleNamespace(
                    status="completed", verification_status="not_checked", final_response="Worker report",
                    modified_files=("app.py",), worker_runs=(SimpleNamespace(unified_diff="+new\n"),), error=None,
                )

            return SimpleNamespace(run=run)

        with patch("hivo.tui.routes.HybridAgentRunner", construct):
            result = HybridRoute(replace(config, local_orchestrator=True)).run("build", turn_id="turn-example")
        self.assertEqual((result.status, result.changed_files, result.unified_diff), ("completed", ["app.py"], "+new\n"))
        self.assertIn("not independently verified", result.summary)
        self.assertEqual(result.progress_events, [{"event": "worker_turn", "dispatch_index": 1}])

    def test_hybrid_attaches_a_prompter_only_when_given_and_quotes_unanswered_questions(self):
        config = self.config(mode="hybrid", local_orchestrator=True)
        seen = {}

        def construct(root, settings, *, event_callback, scratch_dir, **extra):
            seen.update(extra)
            return SimpleNamespace(run=lambda prompt: seen["result"])

        def pending(question, options):
            return SimpleNamespace(
                status="clarification_required", verification_status="not_checked", final_response="", modified_files=(),
                worker_runs=(), error="Waiting for a required user answer.",
                pending_clarification={"question": question, "options": options, "reason": "no_answer"},
            )

        prompter = Mock(return_value="FastAPI")
        question = "Hybrid run needs your answer: Which framework? Options: Flask | FastAPI"
        with patch("hivo.tui.routes.HybridAgentRunner", construct):
            seen["result"] = pending("Which framework?", ["Flask", "FastAPI"])
            headless = HybridRoute(config).run("build")
            self.assertNotIn("user_prompter", seen)  # Headless: the engine must not offer ask_user.
            self.assertEqual((headless.status, headless.summary), ("blocked", question))
            interactive = HybridRoute(config).run("build", user_prompter=prompter)
            self.assertIs(seen["user_prompter"], prompter)
            self.assertEqual((interactive.status, interactive.summary), ("blocked", question))
            self.assertEqual(interactive.error, "Waiting for a required user answer.")
            for unusable in (None, {"question": "  "}, {"question": 7}, {"options": ["a"]}):
                seen["result"] = pending("unused", [])
                seen["result"].pending_clarification = unusable
                generic = HybridRoute(config).run("build")
                self.assertEqual((generic.status, generic.summary), ("blocked", "Hybrid run needs additional input or setup."))
            seen["result"] = pending("Which database?", [])
            self.assertEqual(
                HybridRoute(config).run("build").summary, "Hybrid run needs your answer: Which database?",
            )
        prompter.assert_not_called()

    def test_swarm_cancel_in_stage_callback_stops_planner_and_closes_client(self):
        token = Event()
        client = SimpleNamespace(chat=Mock(side_effect=ProviderError("Unexpected planner call")), close=Mock())

        def progress(event, data):
            if event == "stage_started" and data["node_id"] == "swarm:planner":
                token.set()

        route = SwarmRoute(self.config(mode="swarm"))
        with patch("hivo.hybrid.local_swarm.create_client", return_value=client):
            result = route.run("Build a local project.", cancel_event=token, event_callback=progress)
        self.assertEqual((result.status, result.changed_files), ("cancelled", []))
        self.assertEqual(list(self.workspace.iterdir()), [])
        client.chat.assert_not_called()
        client.close.assert_called_once_with()

    def test_swarm_receipt_diffs_installed_files_only_and_does_not_read_secrets(self):
        app = self.workspace / "app.py"
        app.write_bytes(b"old = True\n")
        secret = self.workspace / ".env"
        secret.write_bytes(b"DO_NOT_READ=true\n")
        read_bytes = Path.read_bytes
        seen = []

        def guarded_read(path):
            self.assertNotEqual(path, secret)
            return read_bytes(path)

        def engine(root, prompt, *, model, base_url, event_callback):
            self.assertEqual((root, prompt), (self.workspace, "build swarm"))
            self.assertEqual(app.read_bytes(), b"old = True\n")
            event_callback("swarm_stage", {"stage": "install"})
            app.write_bytes(b"new = True\n")
            return SimpleNamespace(status="verified", installed_files=["app.py"], error=None)

        route = SwarmRoute(self.config(mode="swarm"))
        with patch("hivo.tui.routes.run_local_swarm", engine), patch.object(Path, "read_bytes", guarded_read):
            result = route.run("build swarm", event_callback=lambda event, data: seen.append((event, data)))
        self.assertEqual((result.status, result.changed_files), ("completed", ["app.py"]))
        self.assertIn("-old = True\n+new = True\n", result.unified_diff)
        self.assertEqual(seen, [("swarm_stage", {"stage": "install"})])
        self.assertEqual(secret.read_bytes(), b"DO_NOT_READ=true\n")
        with patch("hivo.tui.routes.run_local_swarm", return_value=SimpleNamespace(status="verified", installed_files=["../escape.py"])):
            self.assertEqual(route.run("refuse unsafe receipt").status, "blocked")

    def test_swarm_works_with_legacy_digest_map_and_preserves_failed_status(self):
        def old_engine(root, prompt, *, model, base_url):
            if prompt == "failure":
                return SimpleNamespace(status="failed", artifact_sha256={}, error="Layer rejected the candidate")
            data = b"print('hello')\n"
            (root / "new.py").write_bytes(data)
            return SimpleNamespace(status="verified", artifact_sha256={"new.py": hashlib.sha256(data).hexdigest()})

        route = SwarmRoute(self.config(mode="swarm"))
        with patch("hivo.tui.routes.run_local_swarm", old_engine):
            failed = route.run("failure")
            verified = route.run("new file")
        self.assertEqual((failed.status, failed.changed_files), ("failed", []))
        self.assertEqual(failed.error, "Layer rejected the candidate")
        self.assertEqual(verified.changed_files, ["new.py"])
        self.assertIn("--- /dev/null\n+++ b/new.py\n", verified.unified_diff)


class ControllerAndCliTests(TuiFixture):
    def test_slash_commands_select_and_inspect_without_executing_history(self):
        output = io.StringIO()
        view = PlainTuiView(output)
        with SqliteSessionStore(self.state) as store:
            doctor = Mock(side_effect=lambda config: run_doctor(config, probe_fn=lambda _: {"model_present": True}))
            controller = TuiController(self.config(), store, view, doctor_fn=doctor)
            initial = controller.initialize_session(name="First session")
            with patch("hivo.tui.routes.run_local_task") as engine:
                for command in ("/new Draft session", "/rename Notes and plans", "/sessions", f"/switch {initial.session_id[:8]}"):
                    self.assertFalse(controller.handle_input(command))
                self.assertEqual(controller.session.session_id, initial.session_id)
                controller.handle_input("/resume notes and plans")
                renamed = controller.session
                self.assertEqual(renamed.name, "Notes and plans")
                with patch.object(view, "pick_session", return_value=initial.session_id):
                    controller.handle_input("/resume")
                self.assertEqual(controller.session.session_id, initial.session_id)
                other = store.create_session(self.root / "different-workspace", name="Different workspace")
                controller.handle_input(f"/switch {other.session_id}")
                self.assertEqual(controller.session.session_id, initial.session_id)
                for command in (
                    "/mode single_file app.py", "/mode", "/model coder:local", "/model", "/doctor", "/diff",
                    "/history", "/logs", "/help", "/bogus", "/switch", "/quit invalid", "/mode single_file ../bad.py",
                ):
                    self.assertFalse(controller.handle_input(command))
                self.assertEqual((controller.config.mode, controller.config.target_file, controller.config.model),
                                 ("single_file", "app.py", "coder:local"))
                engine.assert_not_called()
            doctor.assert_called_once()
            self.assertEqual(store.history(initial.session_id), [])

            def execute(root, prompt, *, target_file, model, base_url, check):
                (root / target_file).write_bytes(b"new = 1\n")
                return SimpleNamespace(status="unverified", artifact_sha256="has-engine-digest")

            with patch("hivo.tui.routes.run_local_task", execute):
                self.assertFalse(controller.handle_input("write app now"))
            for command in ("/history", "/logs", "/diff"):
                controller.handle_input(command)
            self.assertTrue(controller.handle_input("/quit"))
            turn = store.history(initial.session_id)[0]
            self.assertEqual((turn.status, turn.changed_files), ("completed", ["app.py"]))
            self.assertTrue(Path(turn.trace_log_path).is_file())
            self.assertEqual(store.history(renamed.session_id), [])
        for expected in (
            "Hivo v2", "Notes and plans", "different workspace", "Mode: single_file", "Model: coder:local",
            "Doctor: ready", "No recorded file changes", "No turns yet", "No diagnostic logs yet",
            "Unknown command: /bogus", "Usage: /switch <ref>", "Usage: /quit", "Ctrl+R sessions",
            "completed: write app now", "+new = 1", "Files: app.py", "Log:",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, output.getvalue())

    def test_switching_modes_discards_stale_single_file_target(self):
        with SqliteSessionStore(self.state) as store:
            controller = TuiController(self.config(), store, PlainTuiView(io.StringIO()))
            session = controller.initialize_session()
            for mode in ("chat", "hybrid", "swarm"):
                with self.subTest(mode=mode):
                    target = f"{mode} target.py"
                    controller.handle_input(f'/mode single_file "{target}"')
                    self.assertEqual(controller.config.target_file, target)
                    (self.workspace / target).mkdir()  # No longer a valid file target.
                    controller.handle_input(f"/mode {mode}")
                    self.assertEqual((controller.config.mode, controller.config.target_file), (mode, None))
                    self.assertEqual(store.get_session(session.session_id).mode, mode)
                    controller.handle_input("/mode single_file")
                    self.assertIsNone(controller.config.target_file)

    def test_model_command_unquotes_tags_and_rejects_empty_or_control_values(self):
        with SqliteSessionStore(self.state) as store:
            controller = TuiController(self.config(), store, PlainTuiView(io.StringIO()))
            session = controller.initialize_session()
            cases = (
                ('"coder:double"', "coder:double"), ("'coder:single'", "coder:single"),
                ('""', None), ("''", None), ('"\'\'"', None),
                ("coder:\x00local", None), ("coder:local\x7f", None), ("coder:local\t", None),
                ("\nother:tag", None),
            )
            for argument, expected in cases:
                with self.subTest(argument=argument):
                    before = store.get_session(session.session_id)
                    controller.handle_input(f"/model {argument}")
                    self.assertEqual(controller.config.model, expected or before.model)
                    saved = store.get_session(session.session_id)
                    self.assertEqual(saved.model, expected or before.model)
                    if expected is None:
                        self.assertEqual(saved, before)

    def test_rename_rejects_control_characters_without_changing_session(self):
        output = io.StringIO()
        with SqliteSessionStore(self.state) as store:
            controller = TuiController(self.config(), store, PlainTuiView(output))
            session = controller.initialize_session(name="Original session")
            for name in ("embedded\ttab", "trailing\n", "\tleading", "escape\x1bcode", "delete\x7f"):
                with self.subTest(name=name):
                    controller.handle_input(f"/rename {name}")
                    self.assertEqual(controller.session, session)
                    self.assertEqual(store.get_session(session.session_id), session)
        self.assertIn("Session name must not contain control characters", output.getvalue())

    def test_refused_json_report_path_runs_neither_model_nor_store(self):
        report = self.workspace / "report.json"
        report.write_bytes(b"workspace sentinel\n")
        with patch("hivo.tui.routes.create_client") as factory:
            for destination in (report, self.workspace / "nested" / ".." / "new-report.json"):
                code, _, error = self.run_cli("--prompt", "should not run", "--json-report", str(destination))
                self.assertEqual(code, 2)
                self.assertIn("outside the workspace", error)
            factory.assert_not_called()
        self.assertEqual(report.read_bytes(), b"workspace sentinel\n")
        self.assertFalse(self.state.exists())
        self.assertEqual(list(self.workspace.iterdir()), [report])

    def test_doctor_checks_state_model_and_cloud_key_without_inference(self):
        health = Mock(return_value={"status_code": 200, "model_present": False, "ok": False})
        with patch("hivo.tui.cli.run_doctor", side_effect=lambda config: run_doctor(config, probe_fn=health)):
            code, out, err = self.run_cli("--doctor", "--json-report", "-")
            self.assertEqual(code, 2)
            report = json.loads(out)
            self.assertTrue(report["ollama_reachable"])
            self.assertFalse(report["ok"])
            self.assertFalse(report["model_present"])
            self.assertIn("ollama pull", err)
            health.return_value = {"ok": True, "model_present": True}
            with patch.dict(os.environ, {"GROQ_API_KEY": ""}):
                self.assertEqual(self.run_cli("--doctor", "--cloud-provider", "groq")[0], 2)
            with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_synthetic-test-key"}):
                code, out, err = self.run_cli("--doctor", "--cloud-provider", "groq")
                self.assertEqual(code, 0)
                self.assertIn("GROQ_API_KEY is set", out)
                self.assertNotIn("gsk_synthetic-test-key", out + err)
        self.assertEqual(health.call_args.args[0].base_url, "http://127.0.0.1:11434")
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_doctor_fails_for_missing_route_specific_setup(self):
        cases = (
            (("hybrid",), "Hybrid mode requires --cloud-provider or --local-orchestrator."),
            (("hybrid", "--local-orchestrator"), None),
            (("single_file",), "Single-file mode requires --target-file."),
            (("single_file", "--target-file", "ready.py"), None),
        )
        with patch("hivo.tui.cli.run_doctor", side_effect=lambda config: run_doctor(
            config, probe_fn=lambda _: {"model_present": True},
        )):
            for args, hint in cases:
                with self.subTest(args=args):
                    code, out, err = self.run_cli("--doctor", "--json-report", "-", "--mode", *args)
                    report = json.loads(out)
                    self.assertEqual((code, report["ok"], report["model_present"]), (2 if hint else 0, not hint, True))
                    if hint:
                        self.assertIn(hint, report["messages"])
                        self.assertIn(hint, err)
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.assertEqual(list(self.state.iterdir()), [])

    def test_chat_memory_filters_current_session_and_keeps_six_latest_eligible_pairs(self):
        stream = Mock(return_value=SimpleNamespace(content="Answer to current prompt"))
        with SqliteSessionStore(self.state) as store:
            controller = TuiController(self.config(), store, PlainTuiView(io.StringIO()))
            session = controller.initialize_session()
            for index in range(8):
                turn = store.start_turn(session.session_id, f"Question {index}")
                store.finish_turn(turn.turn_id, status="completed", summary="Done", response_text=f"Answer {index}")
            for mode, status, response in (
                ("chat", "failed", "Failed response"), ("chat", "completed", " \t\n"),
                ("hybrid", "completed", "Hybrid result"), ("single_file", "completed", "Worker result"),
                ("swarm", "completed", "Swarm result"),
            ):
                turn = store.start_turn(session.session_id, "Ineligible prompt", mode=mode)
                store.finish_turn(turn.turn_id, status=status, summary="Excluded", response_text=response)
            other = store.create_session(self.workspace)
            turn = store.start_turn(other.session_id, "Other session prompt")
            store.finish_turn(turn.turn_id, status="completed", summary="Done", response_text="Other session answer")
            with (
                patch.object(store, "history", wraps=store.history) as history,
                patch("hivo.tui.routes.create_client", return_value=SimpleNamespace(chat_stream=stream)),
            ):
                result = controller.execute_prompt("Current prompt")
        self.assertEqual(result.status, "completed")
        history.assert_called_once_with(session.session_id, limit=12)
        expected = [
            message for index in range(2, 8) for message in (
                {"role": "user", "content": f"Question {index}"}, {"role": "assistant", "content": f"Answer {index}"},
            )
        ]
        stream.assert_called_once()
        self.assertEqual(stream.call_args.args[0], [*expected, {"role": "user", "content": "Current prompt"}])
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_chat_memory_caps_messages_and_preserves_newest_pairs_within_total_budget(self):
        stream = Mock(return_value=SimpleNamespace(content="New answer"))
        prompt = "New prompt " + "x" * 1600
        with SqliteSessionStore(self.state) as store:
            controller = TuiController(self.config(), store, PlainTuiView(io.StringIO()))
            session = controller.initialize_session()
            for char in "abc":
                turn = store.start_turn(session.session_id, char * 1600)
                store.finish_turn(turn.turn_id, status="completed", summary="Done", response_text=char.upper() * 1700)
            with patch("hivo.tui.routes.create_client", return_value=SimpleNamespace(chat_stream=stream)):
                result = controller.execute_prompt(prompt)
        self.assertEqual(result.status, "completed")
        self.assertEqual(stream.call_args.args[0], [
            {"role": "user", "content": "b" * 1500}, {"role": "assistant", "content": "B" * 1500},
            {"role": "user", "content": "c" * 1500}, {"role": "assistant", "content": "C" * 1500},
            {"role": "user", "content": prompt},
        ])

    def test_non_chat_actions_neither_read_nor_receive_chat_memory(self):
        with SqliteSessionStore(self.state) as store:
            session = store.create_session(self.workspace)
            turn = store.start_turn(session.session_id, "Previous question")
            store.finish_turn(turn.turn_id, status="completed", summary="Done", response_text="Previous answer")
            for mode in ("single_file", "hybrid", "swarm"):
                with self.subTest(mode=mode):
                    run = Mock(return_value=RouteResult("completed", "Done"))
                    controller = TuiController(
                        self.config(mode=mode), store, PlainTuiView(io.StringIO()),
                        route_factory=lambda _: SimpleNamespace(run=run),
                    )
                    controller.initialize_session(ref=session.session_id)
                    with patch.object(store, "history", wraps=store.history) as history:
                        result = controller.execute_prompt("New instruction")
                    self.assertEqual(result.status, "completed")
                    history.assert_not_called()
                    run.assert_called_once()
                    self.assertEqual(run.call_args.args, ("New instruction",))
                    self.assertNotIn("prior_messages", run.call_args.kwargs)

    def test_headless_prompt_persists_redacted_report_and_reuses_session_without_replay(self):
        chunks = ["Hello ", "sk-", "secret-", "synthetic", "!\x1b[2J\u202e"]
        payload = "".join(chunks)
        sent = []

        def stream(messages, *, on_text_delta, cancel_event):
            sent.append(messages)
            for chunk in chunks:
                on_text_delta(chunk)
            return SimpleNamespace(content=payload)

        report_path = self.root / "results" / "report.json"
        with patch("hivo.tui.routes.create_client", return_value=SimpleNamespace(chat_stream=stream)) as client:
            code, out, err = self.run_cli(
                "--session-name", "Review", "--prompt", "Fresh sk-secret-input", "--json-report", str(report_path),
            )
            self.assertEqual(code, 0, err)
            self.assertIn("Hello [REDACTED]!\\x1b[2J\\u202e", out)
            for fragment in ("sk-", "secret-", "synthetic", "\x1b", "\u202e"):
                self.assertNotIn(fragment, out)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual((report["status"], report["streamed_chunks"]), ("completed", len(chunks)))
            self.assertNotIn("sk-secret-synthetic", report["response_text"])
            code, out, err = self.run_cli("--resume-latest", "--prompt", "Only the new prompt", "--json-report", "-")
            self.assertEqual(code, 0, err)
            second = json.loads(out)
            self.assertEqual(second["session_id"], report["session_id"])
            self.assertNotEqual(second["turn_id"], report["turn_id"])
            code, out, err = self.run_cli("--sessions", "--json-report", "-")
            self.assertEqual(code, 0, err)
            self.assertEqual([row["name"] for row in json.loads(out)["sessions"]], ["Review"])
            self.assertEqual(self.run_cli("--session", "nonexistent", "--prompt", "must not run")[0], 2)
            self.assertEqual(client.call_count, 2)
        self.assertEqual(sent[1], [
            {"role": "user", "content": "Fresh [REDACTED]"},
            {"role": "assistant", "content": "Hello [REDACTED]!\x1b[2J\u202e"},
            {"role": "user", "content": "Only the new prompt"},
        ])
        with SqliteSessionStore(self.state) as store:
            saved = store.get_turn(report["turn_id"])
            self.assertEqual(saved.prompt, "Fresh [REDACTED]")
            self.assertEqual(saved.status, "completed")
            self.assertEqual(saved.trace_log_path, report["trace_log_path"])
        log = Path(saved.trace_log_path)
        self.assertTrue(log.is_relative_to(self.state))
        self.assertEqual([json.loads(line)["event"] for line in log.read_text(encoding="utf-8").splitlines()],
                         ["turn_started", "turn_finished"])
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_headless_single_file_runs_v2_syntax_gate_and_writes_only_the_scoped_file(self):
        expected = b"def cube(n):\n    return n ** 3\n"
        draft = SimpleNamespace(chat=Mock(return_value=ModelResponse(
            content=f"```python\n{expected.decode('utf-8')}```", finish_reason="stop",
        )))
        broken = SimpleNamespace(chat=Mock(return_value=ModelResponse(
            content="```python\ndef incomplete(\n```", finish_reason="stop",
        )))
        with patch("hivo.hybrid.local.create_client", side_effect=[draft, broken]):
            flags = ("--mode", "single_file", "--json-report", "-")
            code, out, err = self.run_cli(*flags, "--target-file", "math_tool.py", "--prompt", "Define cube(n).")
            self.assertEqual(code, 0, err)
            receipt = json.loads(out)
            self.assertEqual(receipt["summary"], "Candidate written (syntax-checked; unverified)")
            self.assertEqual(receipt["changed_files"], ["math_tool.py"])
            code, out, err = self.run_cli(*flags, "--target-file", "broken.py", "--prompt", "Define incomplete().")
            self.assertEqual(code, 1, err)
            self.assertEqual(json.loads(out)["changed_files"], [])
        target = self.workspace / "math_tool.py"
        actual = target.read_bytes()
        self.assertEqual(actual, expected)
        functions = {}
        exec(compile(actual, target.name, "exec"), functions)
        self.assertEqual([functions["cube"](number) for number in (-2, 0, 3)], [-8, 0, 27])
        self.assertEqual(list(self.workspace.iterdir()), [target])

    def test_first_prompt_titles_unnamed_sessions_but_never_a_chosen_name(self):
        stream = Mock(return_value=SimpleNamespace(content="Done"))
        title = "Explain these seven important things in"
        with (
            patch("hivo.tui.routes.create_client", return_value=SimpleNamespace(chat_stream=stream)),
            SqliteSessionStore(self.state) as store,
        ):
            controller = TuiController(self.config(), store, PlainTuiView(io.StringIO()))
            unnamed = controller.initialize_session()
            self.assertRegex(unnamed.name, r"^Session [0-9a-f]{8}$")
            controller.execute_prompt("Explain these seven important things in detail")
            self.assertEqual((controller.session.name, store.get_session(unnamed.session_id).name), (title, title))
            controller.execute_prompt("A different second prompt")  # Only the first turn names a session.
            self.assertEqual(store.get_session(unnamed.session_id).name, title)

            def titled(prompt, *, name=None, command=None):
                controller.new_session(name)
                if command:
                    controller.handle_input(command)
                controller.execute_prompt(prompt)
                return store.get_session(controller.session.session_id).name

            self.assertEqual(titled("Explain something else entirely", name="Review"), "Review")
            self.assertEqual(titled("Prompt after /new naming", name="Draft"), "Draft")
            self.assertEqual(titled("Prompt after a rename", command="/rename Pinned title"), "Pinned title")
            secret_title = titled("sk-synthetic-secret explain the cache layer")
            self.assertEqual(secret_title, "[REDACTED] explain the cache layer")
            self.assertEqual(titled("# اشرح هذه الفكرة المهمة من فضلك\nتفاصيل"), "اشرح هذه الفكرة المهمة من فضلك")
            self.assertRegex(titled("```\n```"), r"^Session [0-9a-f]{8}$")  # Nothing meaningful to name it after.
            self.assertEqual(store.get_session(controller.session.session_id).name, controller.session.name)

    def test_headless_runs_title_new_sessions_and_keep_explicit_session_names(self):
        stream = Mock(return_value=SimpleNamespace(content="Done"))
        with patch("hivo.tui.routes.create_client", return_value=SimpleNamespace(chat_stream=stream)):
            self.assertEqual(self.run_cli("--prompt", "Explain these seven important things in detail")[0], 0)
            self.assertEqual(self.run_cli("--session-name", "Review", "--prompt", "Explain something else entirely")[0], 0)
            self.assertEqual(self.run_cli("--resume-latest", "--prompt", "Follow up on the review")[0], 0)
        code, out, err = self.run_cli("--sessions", "--json-report", "-")
        self.assertEqual(code, 0, err)
        self.assertEqual(
            sorted(row["name"] for row in json.loads(out)["sessions"]), ["Explain these seven important things in", "Review"],
        )

    def test_retry_runs_the_saved_prompt_again_after_an_interrupted_stream(self):
        requests, output = [], io.StringIO()

        def transport(url, method, headers, body, timeout):
            requests.append(json.loads(body)["messages"])
            if len(requests) == 1:
                yield b'{"message":{"content":"partial"},"done":false}\n'  # The stream ends before "done".
                return
            yield b'{"message":{"content":"Complete "},"done":false}\n'
            yield b'{"message":{"content":"answer"},"done":true}\n'

        factory = Mock(side_effect=lambda endpoint: create_client(endpoint, stream_transport=transport))
        with patch("hivo.tui.routes.create_client", factory), SqliteSessionStore(self.state) as store:
            controller = TuiController(self.config(), store, PlainTuiView(output))
            session = controller.initialize_session(name="Retries")
            for command, expected in (("/retry", "No previous turn to retry."), ("/retry now", "Usage: /retry")):
                with self.subTest(command=command):
                    self.assertFalse(controller.handle_input(command))
                    self.assertIn(expected, output.getvalue())
            factory.assert_not_called()
            self.assertEqual(store.history(session.session_id), [])
            controller.handle_input("Explain retries")
            self.assertEqual((controller.last_turn.status, controller.last_turn.response_text), ("failed", "partial"))
            self.assertFalse(controller.handle_input("/retry"))
            turns = store.history(session.session_id)
        self.assertEqual([turn.status for turn in turns], ["completed", "failed"])
        self.assertEqual([turn.prompt for turn in turns], ["Explain retries"] * 2)
        self.assertEqual([turn.response_text for turn in turns], ["Complete answer", "partial"])
        self.assertEqual(requests, [[{"role": "user", "content": "Explain retries"}]] * 2)  # The partial is not replayed.
        self.assertIn("Complete answer", output.getvalue())
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_retry_uses_the_current_settings_to_run_a_previously_blocked_prompt(self):
        def engine(root, prompt, *, target_file, model, base_url, check):
            self.assertEqual((target_file, prompt), ("app.py", "Write the app"))
            (root / target_file).write_bytes(b"x = 1\n")
            return SimpleNamespace(status="unverified", artifact_sha256="digest")

        with SqliteSessionStore(self.state) as store:
            controller = TuiController(self.config(mode="single_file"), store, PlainTuiView(io.StringIO()))
            session = controller.initialize_session()
            controller.handle_input("Write the app")
            self.assertEqual(controller.last_turn.status, "blocked")
            controller.handle_input("/mode single_file app.py")
            with patch("hivo.tui.routes.run_local_task", engine):
                controller.handle_input("/retry")
            turns = store.history(session.session_id)
        self.assertEqual(
            [(turn.status, turn.mode, turn.prompt, turn.changed_files) for turn in turns],
            [("completed", "single_file", "Write the app", ["app.py"]), ("blocked", "single_file", "Write the app", [])],
        )
        self.assertEqual((self.workspace / "app.py").read_bytes(), b"x = 1\n")

    def run_hybrid_question(self, view):
        orchestrator = SimpleNamespace(chat=Mock(side_effect=[
            _tool_reply("ask_user", {"question": "Which framework?", "options": ["Flask", "FastAPI"]}),
            ModelResponse(content="Using the chosen framework.", finish_reason="stop"),
        ]))
        worker = SimpleNamespace(chat=Mock(side_effect=AssertionError("The worker is never dispatched.")))
        with (
            patch("hivo.hybrid.runner.create_client", side_effect=[orchestrator, worker]),
            SqliteSessionStore(self.state) as store,
        ):
            controller = TuiController(self.config(mode="hybrid", local_orchestrator=True), store, view)
            controller.initialize_session(name="Questions")
            result = controller.execute_prompt("Build a web app")
            return result, orchestrator, store.get_turn(controller.last_turn.turn_id)

    def test_hybrid_agent_question_is_answered_mid_run_by_option_number_or_text(self):
        output = io.StringIO()
        result, orchestrator, turn = self.run_hybrid_question(PlainTuiView(output, input_stream=io.StringIO("2\n")))
        self.assertEqual((result.status, turn.status, orchestrator.chat.call_count), ("completed", "completed", 2))
        for expected in ("Question: Which framework?", "[1] Flask", "[2] FastAPI", "Answer> ", "Using the chosen framework."):
            self.assertIn(expected, output.getvalue())
        offered = [item["function"]["name"] for item in orchestrator.chat.call_args_list[0].kwargs["tools"]]
        self.assertIn("ask_user", offered)
        receipt = next(item["content"] for item in orchestrator.chat.call_args_list[1].args[0] if item.get("role") == "tool")
        self.assertIn('"answer": "FastAPI"', receipt)
        for lines, answer in (
            ("1\n", "Flask"), ("Flask please\n", "Flask please"), ("7\n", "7"), ("0\n", "0"),
            ("\n1\n", "Flask"),  # One blank reply is tolerated.
        ):
            with self.subTest(lines=lines):
                result, orchestrator, _ = self.run_hybrid_question(PlainTuiView(io.StringIO(), input_stream=io.StringIO(lines)))
                self.assertEqual(result.status, "completed")
                receipt = next(item["content"] for item in orchestrator.chat.call_args_list[1].args[0] if item.get("role") == "tool")
                self.assertIn(f'"answer": "{answer}"', receipt)

    def test_hybrid_agent_question_without_an_answer_blocks_with_the_exact_question(self):
        expected = "Hybrid run needs your answer: Which framework? Options: Flask | FastAPI"

        def interrupt():
            raise KeyboardInterrupt

        for label, view in (
            ("end of input", PlainTuiView(io.StringIO(), input_stream=io.StringIO(""))),
            ("two blank replies", PlainTuiView(io.StringIO(), input_stream=io.StringIO("\n\n2\n"))),
            ("headless", PlainTuiView(io.StringIO())),
        ):
            with self.subTest(case=label):
                result, orchestrator, turn = self.run_hybrid_question(view)
                self.assertEqual((result.status, result.summary), ("blocked", expected))
                self.assertEqual((turn.status, turn.summary), ("blocked", expected))
                self.assertEqual(orchestrator.chat.call_count, 1)
                offered = [item["function"]["name"] for item in orchestrator.chat.call_args_list[0].kwargs["tools"]]
                self.assertEqual("ask_user" in offered, label != "headless")  # No callback means no ask_user tool.
        with self.subTest(case="cancelled at the prompt"):
            result, orchestrator, turn = self.run_hybrid_question(PlainTuiView(io.StringIO(), input_stream=interrupt))
            self.assertEqual((result.status, turn.status, orchestrator.chat.call_count), ("cancelled", "cancelled", 1))

    def test_single_file_mode_asks_for_the_missing_target_when_someone_can_answer(self):
        def engine(root, prompt, *, target_file, model, base_url, check):
            (root / target_file).write_bytes(b"x = 1\n")
            return SimpleNamespace(status="unverified", artifact_sha256="digest")

        output = io.StringIO()
        with SqliteSessionStore(self.state) as store, patch("hivo.tui.routes.run_local_task", engine):
            view = PlainTuiView(output, input_stream=io.StringIO("app.py\n"))
            controller = TuiController(self.config(mode="single_file"), store, view)
            controller.initialize_session()
            result = controller.execute_prompt("Write the app")
        self.assertEqual((result.status, result.changed_files), ("completed", ["app.py"]))
        self.assertIn("Question: Which workspace-relative file should single_file mode create or edit?", output.getvalue())
        self.assertEqual((self.workspace / "app.py").read_bytes(), b"x = 1\n")

    def test_prompter_is_attached_only_to_interactive_modes_and_views_that_can_ask(self):
        with SqliteSessionStore(self.state) as store:
            session = store.create_session(self.workspace)
            for mode in ("chat", "single_file", "hybrid", "swarm"):
                for askable in (True, False):
                    with self.subTest(mode=mode, askable=askable):
                        run = Mock(return_value=RouteResult("completed", "Done"))
                        view = PlainTuiView(io.StringIO(), input_stream=io.StringIO() if askable else None)
                        controller = TuiController(
                            self.config(mode=mode), store, view, route_factory=lambda _: SimpleNamespace(run=run),
                        )
                        controller.initialize_session(ref=session.session_id)
                        controller.execute_prompt("New instruction")
                        prompter = run.call_args.kwargs.get("user_prompter")
                        if askable and mode in {"single_file", "hybrid"}:
                            self.assertEqual(prompter, view.ask_user)
                        else:
                            self.assertIsNone(prompter)

    def test_cli_status_codes_and_cancellation_are_recorded(self):
        cases = (
            ("blocked", 2, None, ("--mode", "single_file")),
            ("failed", 1, ProviderError("provider unavailable"), ()),
            ("cancelled", 130, KeyboardInterrupt(), ()),
        )
        for status, expected_code, failure, flags in cases:
            with self.subTest(status=status), patch("hivo.tui.routes.create_client", side_effect=failure) as client:
                code, out, err = self.run_cli(*flags, "--prompt", "Try a request", "--json-report", "-")
                self.assertEqual(code, expected_code, err)
                receipt = json.loads(out)
                self.assertEqual(receipt["status"], status)
                with SqliteSessionStore(self.state) as store:
                    self.assertEqual(store.get_turn(receipt["turn_id"]).status, status)
                if status == "blocked":
                    client.assert_not_called()
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_trace_setup_failure_does_not_start_execution(self):
        route = Mock(side_effect=AssertionError("Execution requires a writable trace"))
        with SqliteSessionStore(self.state) as store:
            controller = TuiController(self.config(), store, PlainTuiView(io.StringIO()), route_factory=route)
            session = controller.initialize_session()
            with patch("hivo.tui.controller.JsonlTraceSink", side_effect=PermissionError("denied")):
                result = controller.execute_prompt("Must not run")
            self.assertEqual(result.status, "failed")
            self.assertIn("Request not run", result.summary)
            self.assertEqual(store.history(session.session_id)[0].status, "failed")
        route.assert_not_called()

    def test_concurrent_sessions_list_and_second_store_never_interrupt_live_running_turn(self):
        with SqliteSessionStore(self.state) as active_store:
            session = active_store.create_session(self.workspace, name="Live Session")
            turn = active_store.start_turn(session.session_id, "Long swarm task")
            code, out, err = self.run_cli("--sessions", "--json-report", "-")
            self.assertEqual(code, 0, err)
            self.assertEqual(len(json.loads(out)["sessions"]), 1)
            with SqliteSessionStore(self.state) as second_store:
                self.assertEqual(second_store.get_turn(turn.turn_id).status, "running")
            finished = active_store.finish_turn(turn.turn_id, status="completed", summary="Done")
            self.assertEqual(finished.status, "completed")

    def test_swarm_route_skips_unreadable_unrelated_files_and_heavy_dirs(self):
        unreadable = self.workspace / "README.md"
        unreadable.write_bytes(b"locked\n")
        nm = self.workspace / "node_modules"
        nm.mkdir()
        (nm / "pkg.js").write_bytes(b"module.exports = {};\n")
        orig_read = Path.read_bytes

        def selective_read(path):
            if path == unreadable:
                raise PermissionError("locked")
            self.assertNotEqual(path.parent.name, "node_modules")
            return orig_read(path)

        def engine(root, prompt, *, model, base_url, event_callback):
            (root / "gen.py").write_bytes(b"x = 1\n")
            return SimpleNamespace(status="verified", installed_files=["gen.py"], error=None)

        with patch("hivo.tui.routes.run_local_swarm", engine), patch.object(Path, "read_bytes", selective_read):
            result = SwarmRoute(self.config(mode="swarm")).run("build gen.py")
        self.assertEqual((result.status, result.changed_files), ("completed", ["gen.py"]))
        self.assertIn("+x = 1\n", result.unified_diff)


class _Terminal(io.StringIO):
    """In-memory stream that reports itself as an interactive terminal."""

    def __init__(self, initial="", *, tty=True):
        super().__init__(initial)
        self._tty = tty

    def isatty(self):
        return self._tty


class AskUserViewTests(unittest.TestCase):
    @staticmethod
    def ask(replies, question="Which framework?", options=("Flask", "FastAPI")):
        output = io.StringIO()
        return PlainTuiView(output, input_stream=io.StringIO(replies)).ask_user(question, options), output.getvalue()

    def test_plain_view_lists_numbered_options_and_maps_only_valid_numbers(self):
        answer, text = self.ask("2\n")
        self.assertEqual(answer, "FastAPI")
        self.assertEqual(text, "Question: Which framework?\n  [1] Flask\n  [2] FastAPI\nAnswer> \n")
        for replies, expected in (
            ("1\n", "Flask"), ("  FastAPI  \n", "FastAPI"), ("3\n", "3"), ("0\n", "0"), ("-1\n", "-1"),
            ("1234\n", "1234"), (f"{'9' * 5_000}\n", "9" * 5_000), ("\n2\n", "FastAPI"),
        ):
            with self.subTest(replies=replies[:12]):
                self.assertEqual(self.ask(replies)[0], expected)
        for replies in ("", "\n", "\n\n2\n", "   \n  \n"):
            with self.subTest(replies=replies):
                self.assertEqual(self.ask(replies)[0], "")  # End of input, or a second blank reply.

    def test_plain_view_shows_untrusted_question_text_literally(self):
        answer, text = self.ask("ok\n", "Run \x1b[2J sk-synthetic-secret?\u202e", ["Yes \x07", "sk-synthetic-secret"])
        self.assertEqual(answer, "ok")
        for expected in ("Question: Run \\x1b[2J [REDACTED]?\\u202e", "[1] Yes \\x07", "[2] [REDACTED]"):
            self.assertIn(expected, text)
        for leaked in ("\x1b", "\x07", "\u202e", "synthetic"):
            self.assertNotIn(leaked, text)

    def test_plain_view_bounds_what_it_displays_but_not_which_option_a_number_selects(self):
        options = [f"option {number}" for number in range(1, 26)]
        answer, text = self.ask("20\n", options=options)
        self.assertEqual(answer, "option 20")
        self.assertIn("[20] option 20", text)
        self.assertNotIn("[21]", text)
        self.assertEqual(self.ask("21\n", options=options)[0], "21")
        _, text = self.ask("x\n", "q" * 3_000, ["o" * 600])
        self.assertIn("Question: " + "q" * 2_000 + "\n", text)
        self.assertIn("[1] " + "o" * 500 + "\n", text)

    def test_plain_view_never_reads_a_pipe_or_asks_where_nobody_can_see_the_prompt(self):
        for stdin_tty, output_tty in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(stdin_tty=stdin_tty, output_tty=output_tty):
                stdin = _Terminal("2\n", tty=stdin_tty)
                output = _Terminal(tty=output_tty)
                view = PlainTuiView(output)
                with patch("sys.stdin", stdin):
                    asked = view.ask_user("Which framework?", ["Flask", "FastAPI"])
                    self.assertEqual(view.can_ask_user(), stdin_tty and output_tty)
                if stdin_tty and output_tty:
                    self.assertEqual(asked, "FastAPI")
                else:
                    self.assertEqual((asked, output.getvalue(), stdin.tell()), ("", "", 0))

    def test_plain_view_reads_input_from_a_stream_or_a_line_reader_until_it_ends(self):
        view = PlainTuiView(io.StringIO(), input_stream=io.StringIO("/help\nsecond line\n"))
        self.assertEqual([view.read_input(()), view.read_input(())], ["/help", "second line"])
        with self.assertRaises(EOFError):
            view.read_input(())
        lines = iter(["only\n"])
        reader = PlainTuiView(io.StringIO(), input_stream=lambda: next(lines, ""))
        self.assertTrue(reader.can_ask_user())
        self.assertEqual(reader.read_input(()), "only")
        with self.assertRaises(EOFError):
            reader.read_input(())

        def exhausted():
            raise EOFError

        self.assertEqual(PlainTuiView(io.StringIO(), input_stream=exhausted).ask_user("Question?"), "")


class RichAskUserTests(unittest.TestCase):
    @staticmethod
    def view(**console):
        from rich.console import Console

        view = RichTuiView()
        output = io.StringIO()
        view._console = Console(file=output, width=100, **console)
        return view, output

    def test_rich_view_pauses_the_spinner_for_the_question_and_resumes_it(self):
        view, output = self.view()
        events = []
        view._status = SimpleNamespace(stop=lambda: events.append("stop"), start=lambda: events.append("start"))
        replies = iter(["", "2"])

        def prompt(_message):
            events.append("prompt")
            return next(replies)

        with patch("prompt_toolkit.PromptSession") as session:
            session.return_value.prompt = prompt
            self.assertTrue(view.can_ask_user())
            self.assertEqual(view.ask_user("Which framework?", ["Flask", "FastAPI"]), "FastAPI")
        self.assertEqual(events, ["stop", "prompt", "prompt", "start"])
        for expected in ("Question: Which framework?", "[1] Flask", "[2] FastAPI"):
            self.assertIn(expected, output.getvalue())

    def test_rich_view_maps_numbers_retries_once_and_cancels_on_end_of_input(self):
        for replies, expected in ((["1"], "Flask"), (["x"], "x"), (["9"], "9"), (["", ""], "")):
            with self.subTest(replies=replies):
                view, _ = self.view()
                with patch("prompt_toolkit.PromptSession") as session:
                    session.return_value.prompt.side_effect = replies  # A third prompt would raise StopIteration.
                    self.assertEqual(view.ask_user("Which?", ["Flask", "FastAPI"]), expected)
        for failure in (EOFError, KeyboardInterrupt):
            with self.subTest(failure=failure.__name__):
                view, _ = self.view()
                view._status = status = Mock()
                with patch("prompt_toolkit.PromptSession") as session:
                    session.return_value.prompt.side_effect = failure
                    with self.assertRaises(KeyboardInterrupt):
                        view.ask_user("Which?", ["Flask"])
                status.start.assert_called_once_with()  # The spinner is restored even though the run is cancelled.

    def test_rich_view_resumes_a_real_spinner_after_the_answer(self):
        view, _ = self.view(force_terminal=True, force_interactive=True)
        with view.activity("hybrid"):
            self.assertIsNotNone(view._status)
            with patch("prompt_toolkit.PromptSession") as session:
                session.return_value.prompt.return_value = "go"
                self.assertEqual(view.ask_user("Proceed?"), "go")
            view.progress("worker_turn", {"label": "Worker"})
        self.assertIsNone(view._status)

    def test_rich_view_reads_answers_through_a_real_prompt_session(self):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        # Every scenario sends exactly the keys the view consumes, so a regression fails instead of waiting for input.
        for keys, expected in (("2\r", "FastAPI"), ("Flask please\r", "Flask please"), ("\r1\r", "Flask"), ("9\r", "9")):
            with self.subTest(keys=keys):
                view, output = self.view()
                with create_pipe_input() as pipe:
                    pipe.send_text(keys)
                    with patch("prompt_toolkit.PromptSession", lambda: PromptSession(input=pipe, output=DummyOutput())):
                        self.assertEqual(view.ask_user("Which framework?", ["Flask", "FastAPI"]), expected)
                self.assertIn("[2] FastAPI", output.getvalue())
        for keys in ("\x04", "\x03"):  # Ctrl+D and Ctrl+C cancel the run instead of answering.
            with self.subTest(keys=keys):
                view, _ = self.view()
                with create_pipe_input() as pipe:
                    pipe.send_text(keys)
                    with patch("prompt_toolkit.PromptSession", lambda: PromptSession(input=pipe, output=DummyOutput())):
                        with self.assertRaises(KeyboardInterrupt):
                            view.ask_user("Which framework?", ["Flask", "FastAPI"])


_RETIRED_MODULES = ("mini", "hivo.terminal_ui", "hivo.sessions", "hivo.model_policy")


def _imported_names(tree):
    """Absolute dotted names a module imports, including the members of each `from` import."""
    names = []
    for statement in ast.walk(tree):
        if isinstance(statement, ast.Import):
            names.extend(alias.name for alias in statement.names)
        elif isinstance(statement, ast.ImportFrom):
            base = statement.module
            if statement.level:
                base = resolve_name("." * statement.level + (statement.module or ""), "hivo.tui")
            names.append(base)
            names.extend(f"{base}.{alias.name}" for alias in statement.names)
    return names


def _is_retired(name):
    return "SingleModelPolicy" in name.split(".") or any(
        name == module or name.startswith(module + ".") for module in _RETIRED_MODULES
    )


class ImportBoundaryTests(unittest.TestCase):
    def test_all_tui_imports_exclude_retired_runtime(self):
        folder = Path(__file__).resolve().parents[1] / "hivo" / "tui"
        files = list(folder.glob("*.py"))
        self.assertTrue(files, "Scan the actual TUI implementation")
        for file in files:
            tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
            for name in _imported_names(tree):
                self.assertFalse(_is_retired(name), f"{file.name}: legacy import {name}")

    def test_retired_runtime_matcher_flags_only_the_retired_modules(self):
        cases = {
            "import mini": True,
            "from hivo.sessions import SessionStore": True,
            "from hivo import terminal_ui": True,
            "from ..model_policy import SingleModelPolicy": True,
            "from hivo.app_core.sessions import derive_session_title": False,
            "from .session_store import SqliteSessionStore": False,
            "from hivo.providers import ModelClient": False,
        }
        for source, retired in cases.items():
            with self.subTest(source=source):
                self.assertEqual(any(_is_retired(name) for name in _imported_names(ast.parse(source))), retired)
