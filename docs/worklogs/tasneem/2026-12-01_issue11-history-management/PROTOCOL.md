# Experiment Protocol — History Management Through Live Run 13

- **Date:** 2026-12-01
- **Author:** tasneem
- **Branch & Base Commit:** `tasneem/issue11-history-management` (`6122da6d9f2a781175e866a8d165beea30f90a16`)
- **Builds On:** [Original frozen Breakout protocol](../../kareem/2026-11-27_breakout-visual-repair-hybrid-ablation/PROTOCOL.md).

## 1. Research / Engineering Question
Whether protocol-aware, budgeted histories preserve usable task context through source inspection, planning and Worker delegation. This record consolidates preserved configurations and outcomes; it does not assert that a retrospective summary was preregistered before every historical adjustment.

## 2. Fixed Inputs & Controlled Variables
- Frozen task: `docs/worklogs/kareem/2026-11-27_breakout-visual-repair-hybrid-ablation/artifacts/breakout_fixture/`, original `prompt.txt`, `before/` application and external 10-check Node oracle. One task,9 sequential diagnostic attempts, no sampling seed or random task selection. Temperature0 does not guarantee deterministic model output.
- Exact models: Groq `qwen/qwen3.8-27b`, think=True, medium/parsed, output2048; Ollama `qwen3.5:2b-q4_K_M`, think=False, context4096, output2048, keep_alive20m. Model IDs and endpoint controls are preserved in each per-run JSON.
- Final limits:24 Orchestrator turns,6 Worker turns,10 dispatches,360seconds; history14K/10K; final bodies18K/5K; estimated inputs6K/1.8K; existing provider retries. Estimate is `ceil(UTF8_bytes /3 *1.15)`, not a tokenizer count.
- Local40K reported-plus-next-input-estimate-plus2048-output safeguard. Earlier attempts may start with accumulated usage from the same approved campaign; `quota_guard_initial_reported_tokens` records that value. The final Run13 starts at0.
- Runtime Windows / Python 3.12.14; Worker preflight GPU-loaded/context4096. Inference not reached. Environment-dependent versions not recovered for an individual attempt are not inferred from another attempt.
- Same task/model identities, but source changes between attempts: this is iterative debugging, not randomized one-variable causal identification.
- Isolation: fresh local writable app copies; oracle outside writable root; no manual app edits. No Docker network seal or independent grading container. The benchmark is a local dev diagnostic, not a leaderboard result.
- Cost: no dollar billing was queried. Reported provider token usage is preserved per run; failures/retries can consume quota beyond successful-response usage. No live calls occur in offline reproduction.

## 3. Hypothesis
Full request accounting and protocol-valid projections should prevent avoidable oversize transmission without erasing actionable task evidence. Actual Worker dispatch and correct persisted changes are required to demonstrate useful progression; absence of HTTP413 alone is insufficient.

## 4. Offline Reproduction
From the repository root with Python 3.12 and Node available on PATH:

```powershell
python -B -m unittest tests.test_hybrid_history_allocation tests.test_hybrid_history_lifecycle tests.test_hybrid_history tests.test_providers_budget tests.test_hybrid_runner tests.test_providers -v
python -B scripts/check.py -v
python -B scripts/update_worklog_index.py --check
git diff --check
```

The selected85-test cohort should pass on this snapshot. The recorded full140-test run contains the unchanged filesystem-search failure and two Windows symlink skips; this protocol does not redefine those as passes.

### Positive, Negative & Boundary Controls
- Full serialized arguments count, old complete exchanges can be evicted, root task persists and invalid/orphan/duplicate tool pairs fail closed.
- Wrapped native/adapted observations remain valid untrusted data; source rows retain complete anchors and requested start/end/count metadata.
- Fresh source is not displaced by optional inventory, and freed capacity refills original source against the final request predicate.
- Narrow parallel reads, Unicode/escaping, schemas/extra body fields, irreducible protected floors, legitimate PASS/FAIL receipts and fresh verification after scripted repair are covered.
- Controlled integration exercises production tool/file mutation, independent subprocess verification and rollback with scripted model responses. These are not real-model Worker results.

## 5. Recorded Live Procedure
1. Verify source hashes, exact model identities, GPU residency and prompt digest; preserve configuration and source before inference.
2. Copy frozen`before/` to a new isolated `after/`; run the external oracle first and require 0/10.
3. Execute the actual `HybridAgentRunner.run()` with the original prompt, configuration below and transport quota guard. Preserve requests, responses, trace, result and source identity locally; never record credentials/headers.
4. Preserve every failed/blocked attempt. Grade actual files independently after exit; compare bytes against the fixture.
5. Report tool/model progression separately from application acceptance. Raw captures remain local; publish selected sanitized derivatives and their hashes.

### Opt-in Run 13 Reproduction

The following complete Python block can be saved outside the repository or supplied to Python from standard input. Execution requires explicit live-run authorization, the recorded model available in Ollama, Python/Node on PATH and a private credential in the environment or ignored `.env`. Raw outputs are written only under ignored `output/live_tests/`. It was not executed during publication.

```python
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
import json, shutil, subprocess
from hivo.hybrid import HybridAgentRunner, HybridRunConfig
from hivo.providers import create_client, groq_orchestrator, ollama_worker
from hivo.providers.types import RequestBudget, ProviderError
from hivo.providers.clients import _default_post_json, _measure_payload

fixture = Path("docs/worklogs/kareem/2026-11-27_breakout-visual-repair-hybrid-ablation/artifacts/breakout_fixture")
out = Path("output/live_tests") / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_issue11_run13")
out.mkdir(parents=True, exist_ok=False)
workspace = out / "after"
shutil.copytree(fixture / "before", workspace)
prompt = (fixture / "prompt.txt").read_bytes()
(out / "prompt.txt").write_bytes(prompt)

config = HybridRunConfig(
    orchestrator=groq_orchestrator(model="qwen/qwen3.8-27b", max_tokens=2048),
    worker=ollama_worker(model="qwen3.5:2b-q4_K_M", num_ctx=4096,
                         max_tokens=2048, keep_alive="20m"),
    dotenv_path=".env", allowed_commands=("node",), max_orchestrator_turns=24,
    max_worker_turns=6, max_worker_dispatches=10,
    max_history_chars=14000, worker_max_history_chars=10000,
    max_worker_diff_chars=2000, max_elapsed_sec=360,
    orchestrator_request_budget=RequestBudget(
        max_serialized_chars=18000, max_estimated_input_tokens=6000),
    worker_request_budget=RequestBudget(
        max_serialized_chars=5000, max_estimated_input_tokens=1800),
)
(out / "config.json").write_text(json.dumps(asdict(config), indent=2), encoding="utf-8")
def grade(label, target):
    result = subprocess.run(["node", str(fixture / "oracle/verify_breakout.js"), str(target)],
                            capture_output=True, text=True, timeout=30)
    (out / (label + "-oracle.json")).write_text(result.stdout, encoding="utf-8")
    (out / (label + "-oracle.stderr")).write_text(result.stderr, encoding="utf-8")
    return json.loads(result.stdout)
assert grade("before", fixture / "before")["passed"] == 0
cloud_tokens = 0
requests = (out / "requests.jsonl").open("w", encoding="utf-8")
responses = (out / "responses.jsonl").open("w", encoding="utf-8")
trace = (out / "trace.jsonl").open("w", encoding="utf-8")
def transport(role):
    def send(url, payload, headers, timeout):
        global cloud_tokens
        if role == "orchestrator" and cloud_tokens + _measure_payload(payload).estimated_input_tokens + 2048 > 40000:
            raise ProviderError("Campaign quota safeguard: 40000 reported-plus-reserved cloud tokens", retryable=False)
        requests.write(json.dumps({"role": role, "payload": payload}) + "\n")
        requests.flush()
        response = _default_post_json(url, payload, headers, timeout)
        responses.write(json.dumps({"role": role, "status": response.status_code, "body": response.text}) + "\n")
        responses.flush()
        if role == "orchestrator" and response.status_code == 200:
            cloud_tokens += json.loads(response.text).get("usage", {}).get("total_tokens", 0)
        return response
    return send
def record(event, data):
    trace.write(json.dumps(data) + "\n")
    trace.flush()
try:
    result = HybridAgentRunner(workspace, config,
        orchestrator_client=create_client(config.orchestrator, dotenv_path=config.dotenv_path, transport=transport("orchestrator")),
        worker_client=create_client(config.worker, transport=transport("worker")),
        event_callback=record).run(prompt.decode("utf-8"))
    (out / "result.json").write_text(json.dumps(asdict(result), indent=2), encoding="utf-8")
finally:
    requests.close(); responses.close(); trace.close()
    grade("after", workspace)
print(out)
```

The preserved harness additionally rejects a cloud call when successful reported cloud usage plus the final-body input estimate plus2048 exceeds40000. This is a local quota safeguard, distinct from provider rate limits. Live reproduction requires deliberate opt-in and valid private credentials; executing the complete Python block performs real inference; offline validation commands above do not.

## 6. Acceptance & Evidence Interpretation
- History mechanism: protocol validity, bounded final payloads, meaningful retained task evidence and actual model-selected Worker progression.
- Application: all10 independent Breakout checks, not a model completion claim or wrapper exit 0.
- Run13: bounded requests and planning observed; Worker progression and application acceptance not demonstrated.
- Generalization: not established by one repeatedly inspected repair task. Greenfield tasks and other models are outside the live evidence here.
- All nine attempts remain in the denominator. No new live reproduction was performed for this publication.
