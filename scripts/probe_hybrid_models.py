"""Probe cloud and local models for dependent native tool replay and a structured stop.

Usage examples (after placing API key(s) in gitignored .env or user env vars):
    python scripts/probe_hybrid_models.py --provider groq
    python scripts/probe_hybrid_models.py --provider nvidia --model z-ai/glm-5.3-flash
    python scripts/probe_hybrid_models.py --provider groq --live-e2e
    python scripts/probe_hybrid_models.py --local-only --worker-model qwen3.5:2b

The native probe exposes only in-memory synthetic data. Every reply must report
the configured model ID, including any namespace or tag in that ID. Passing
verifies this conversation, not broader task reliability or local GPU residency.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

# Ensure repository root is importable when invoked as `python scripts/probe_hybrid_models.py`.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hivo.hybrid import HybridAgentRunner, HybridRunConfig
from hivo.providers import (
    EndpointConfig,
    ModelClient,
    ModelResponse,
    ProviderError,
    cerebras_orchestrator,
    create_client,
    gemini_orchestrator,
    groq_orchestrator,
    load_dotenv,
    nvidia_nim_orchestrator,
    ollama_worker,
    openrouter_orchestrator,
)
from hivo.tools import ToolContext, create_tool_binding, err_result, ok_result


_MANIFEST_PATH = "probe_manifest.txt"
_RECEIPT_SCHEMA = {
    "type": "object",
    "properties": {"receipt": {"type": "string"}},
    "required": ["receipt"],
    "additionalProperties": False,
}


class CapabilityProbeError(ProviderError):
    """A provider reply did not demonstrate a required capability."""

    def __init__(self, code: str, message: str, response: ModelResponse | None = None) -> None:
        super().__init__(
            f"{code}: {message}",
            status_code=response.raw_status if response is not None else None,
            provider_type=response.provider_type if response is not None else "",
        )
        self.code = code


def _build_cloud_config(provider: str, model_override: str | None) -> EndpointConfig:
    p = provider.strip().lower()
    if p == "groq":
        return groq_orchestrator(model=model_override or "qwen/qwen3.8-27b")
    if p == "nvidia":
        return nvidia_nim_orchestrator(model=model_override or "z-ai/glm-5.3-flash")
    if p == "openrouter":
        return openrouter_orchestrator(model=model_override or "qwen/qwen3.8-27b")
    if p == "cerebras":
        return cerebras_orchestrator(model=model_override or "qwen-3.8-27b")
    if p == "gemini":
        return gemini_orchestrator(model=model_override or "gemini-3-flash-preview")
    raise ValueError(f"Unsupported provider {provider!r}")


def _require_assistant(response: ModelResponse, stage: str, requested_model: str) -> None:
    if response.reported_role != "assistant":
        raise CapabilityProbeError("ASSISTANT_ROLE_MISSING", f"{stage}: expected an assistant role.", response)
    if response.reported_model != requested_model:
        raise CapabilityProbeError("MODEL_MISMATCH", f"{stage}: requested model was not reported.", response)


def _require_stop(response: ModelResponse, stage: str) -> None:
    if response.effective_finish_reason != "stop" or response.raw_tool_calls_valid is not None:
        raise CapabilityProbeError("STOP_NOT_OBSERVED", f"{stage}: expected a stop without tool calls.", response)


def _unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def _probe_native_replay(
    client: ModelClient,
    *,
    role: str,
    think: bool,
    requested_model: str,
) -> None:
    next_path = f"answer-{secrets.token_hex(4)}.txt"
    receipt = f"probe-{secrets.token_hex(4)}"
    files = {_MANIFEST_PATH: next_path, next_path: receipt}

    def read_fixture(args: dict, _: ToolContext) -> dict:
        path = args["path"]
        if path not in files or args.get("start_line", 1) != 1:
            return err_result("Read outside the synthetic fixture.", hint="Read the requested file from line 1.")
        return ok_result({"path": path, "content": files[path]})

    binding = create_tool_binding(
        role,
        context=ToolContext(workspace_root=REPO_ROOT, allowed_paths=tuple(files)),
        protocol="native",
    )
    # Keep the production schema and observation framing, but never offer an actual workspace tool.
    binding = replace(
        binding,
        specs=tuple(replace(spec, handler=read_fixture) for spec in binding.specs if spec.name == "read_file"),
    )
    tools = binding.render_tools()["tools"]
    if not tools:
        raise CapabilityProbeError("NATIVE_TOOL_UNAVAILABLE", f"{role} has no native read_file schema.")

    messages = [
        {
            "role": "system",
            "content": (
                "Use one native read_file call at a time with the path argument. "
                "First read the requested manifest. Its data.content is the next filename; "
                "call read_file on that filename. After the second result, stop calling tools and "
                'reply with only {"receipt":"<exact data.content of the second result>"}.'
            ),
        },
        {"role": "user", "content": f"Read {_MANIFEST_PATH} and follow the two-file probe instructions."},
    ]
    for path, stage in ((_MANIFEST_PATH, "manifest read"), (next_path, "follow-up read")):
        response = client.chat(messages, tools=tools, think=think)
        _require_assistant(response, stage, requested_model)
        calls = binding.adapter.parse_response({"tool_calls": list(response.tool_calls)})
        if (
            response.raw_tool_calls_valid is not True
            or response.effective_finish_reason != "tool_calls"
            or len(calls) != 1
            or calls[0].parse_error is not None
            or calls[0].name != "read_file"
            or not isinstance(calls[0].arguments, dict)
            or calls[0].arguments.get("path") != path
        ):
            raise CapabilityProbeError("NATIVE_CALL_INVALID", f"{stage}: expected one native read_file call.", response)
        call = calls[0]
        result, observation = binding.execute_call(call.name, call.arguments)
        if not result.get("ok"):
            raise CapabilityProbeError("TOOL_RESULT_INVALID", f"{stage}: synthetic read failed.", response)
        messages.extend([
            response.to_assistant_message(wire_format=client.config.provider_type),
            {"role": "tool", "tool_call_id": call.call_id, "name": call.name, "content": observation},
        ])

    terminal = client.chat(messages, tools=tools, response_format=_RECEIPT_SCHEMA, think=think)
    _require_assistant(terminal, "terminal response", requested_model)
    _require_stop(terminal, "terminal response")
    try:
        parsed = json.loads(terminal.content, object_pairs_hook=_unique_json_fields)
    except ValueError as exc:
        raise CapabilityProbeError(
            "STRUCTURED_OUTPUT_INVALID", "Terminal response was not a valid JSON object.", terminal,
        ) from exc
    if not isinstance(parsed, dict) or set(parsed) != {"receipt"} or not isinstance(parsed["receipt"], str):
        raise CapabilityProbeError(
            "STRUCTURED_OUTPUT_INVALID", "Terminal response must contain only a string receipt.", terminal,
        )
    if parsed["receipt"] != receipt:
        raise CapabilityProbeError("OUTPUT_MISMATCH", "Terminal receipt did not match the second tool result.", terminal)

    print(
        f"[native replay] ok | two dependent reads and a structured stop | "
        f"latency={terminal.latency_ms:.0f}ms | usage={terminal.usage.to_dict()}"
    )


def probe_cloud(cfg: EndpointConfig) -> bool:
    print(f"\n=== CLOUD PROBE: {cfg.base_url} | model={cfg.model} | think={cfg.think} ===")
    try:
        client = create_client(cfg)
        basic = client.chat([
            {"role": "user", "content": "Compute 17 * 23 and reply with only the integer."}
        ], think=cfg.think)
        _require_assistant(basic, "basic chat", cfg.model)
        _require_stop(basic, "basic chat")
        if basic.content.strip() != "391":
            raise CapabilityProbeError("CHAT_OUTPUT_INVALID", "Basic chat did not return 391.", basic)
        if cfg.think and basic.reasoning_chars <= 0:
            raise CapabilityProbeError("THINKING_NOT_OBSERVED", "Thinking was requested but not observed.", basic)
        print(
            f"[chat] ok | latency={basic.latency_ms:.0f}ms | reasoning_chars={basic.reasoning_chars} | "
            f"thinking={'observed' if cfg.think else 'not requested'} | usage={basic.usage.to_dict()}"
        )
        if basic.rate_limit_headers:
            print("     rate_limit_headers:", basic.rate_limit_headers)
        _probe_native_replay(client, role="orchestrator", think=cfg.think, requested_model=cfg.model)
        return True
    except ProviderError as exc:
        print(f"[CLOUD PROBE FAILED] {type(exc).__name__}: {exc}")
        return False


def probe_local(cfg: EndpointConfig) -> bool:
    print(f"\n=== LOCAL WORKER PROBE: {cfg.base_url} | model={cfg.model} | num_ctx={cfg.num_ctx} | think=False ===")
    try:
        _probe_native_replay(
            create_client(cfg), role="coder_worker", think=False, requested_model=cfg.model,
        )
        return True
    except ProviderError as exc:
        print(f"[LOCAL PROBE FAILED] {type(exc).__name__}: {exc}")
        return False


def run_live_e2e(orch_cfg: EndpointConfig, worker_cfg: EndpointConfig) -> bool:
    print(f"\n=== LIVE HYBRID E2E: {orch_cfg.model} (cloud) -> {worker_cfg.model} (local) ===")
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)
        (ws / "src").mkdir()
        (ws / "tests").mkdir()
        (ws / "src" / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
        )
        (ws / "tests" / "test_calc.py").write_text(
            "import unittest\n"
            "from src.calc import add\n\n"
            "class CalcTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n"
            "        self.assertEqual(add(-1, 4), 3)\n",
            encoding="utf-8",
        )

        def on_event(name: str, data: dict) -> None:
            print(f"  [event] {name}: {data}")

        runner = HybridAgentRunner(
            ws,
            HybridRunConfig(
                orchestrator=orch_cfg,
                worker=worker_cfg,
                protected_paths=("tests/**",),
                include_run_command=True,
                max_orchestrator_turns=10,
                max_worker_turns=5,
                max_elapsed_sec=180.0,
            ),
            event_callback=on_event,
        )
        result = runner.run(
            "Fix the bug in src/calc.py so that tests/test_calc.py passes. "
            "Delegate the edit to the worker and verify by running `python -m unittest discover -s tests -v`."
        )
        print(
            f"\n[E2E RESULT] status={result.status} | modified={result.modified_files} | "
            f"orch_turns={result.orchestrator_turns} | worker_dispatches={len(result.worker_runs)} | "
            f"elapsed={result.elapsed_ms:.0f}ms | error={result.error}"
        )
        print("  orchestrator_usage:", result.orchestrator_usage.to_dict())
        print("  worker_usage:", result.worker_usage.to_dict())
        actual_code = (ws / "src" / "calc.py").read_text(encoding="utf-8")
        print("  actual src/calc.py:\n" + actual_code)

        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=ws,
            capture_output=True,
            text=True,
            timeout=30,
        )
        print(f"  independent unittest exit_code={proc.returncode}")
        if proc.returncode != 0:
            print(proc.stderr or proc.stdout)
        return result.status == "completed" and proc.returncode == 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Mini Hivo models with dependent native tool turns.")
    parser.add_argument(
        "--provider",
        choices=("groq", "nvidia", "openrouter", "cerebras", "gemini"),
        default="groq",
        help="Cloud orchestrator preset to test.",
    )
    parser.add_argument("--model", default=None, help="Optional cloud orchestrator model ID override.")
    parser.add_argument("--worker-model", default="qwen3.5:2b", help="Local Ollama worker model.")
    parser.add_argument("--worker-ctx", type=int, default=4096, help="Local Ollama worker num_ctx cap.")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--local-only", action="store_true", help="Only test the requested local Ollama worker.")
    scope.add_argument("--cloud-only", action="store_true", help="Only test the cloud orchestrator.")
    parser.add_argument("--live-e2e", action="store_true", help="Run a real cloud+local temp-workspace fix test.")
    args = parser.parse_args()

    if args.live_e2e and (args.local_only or args.cloud_only):
        parser.error("--live-e2e requires both cloud and local probes")
    if args.local_only and args.model is not None:
        parser.error("--model overrides the cloud model; use --worker-model with --local-only")
    if not args.local_only:
        load_dotenv(REPO_ROOT / ".env", override=False)
    worker_cfg = ollama_worker(model=args.worker_model, num_ctx=args.worker_ctx, think=False)
    ok = True

    if not args.cloud_only:
        ok = probe_local(worker_cfg) and ok

    if not args.local_only:
        cloud_cfg = _build_cloud_config(args.provider, args.model)
        ok = probe_cloud(cloud_cfg) and ok
        if args.live_e2e and ok:
            ok = run_live_e2e(cloud_cfg, worker_cfg) and ok

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
