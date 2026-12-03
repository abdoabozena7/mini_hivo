"""Issue #11 red-first history regressions. No model or HTTP calls."""
import copy
import json
import unittest

from hivo.hybrid.runner import _compact_history


def size(messages):
    return len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")))


def exchange(cid, name="read_file", args=None, result="observed"):
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": cid, "type": "function", "function": {
                "name": name, "arguments": json.dumps(args or {"path": "a.py"})}}]},
        {"role": "tool", "tool_call_id": cid, "name": name, "content": result},
    ]


ROOT = [{"role": "system", "content": "System invariants"},
        {"role": "user", "content": "Original task"}]


class HistoryBudgetTests(unittest.TestCase):
    def test_large_tool_arguments_count_and_old_exchange_is_removed_whole(self):
        messages = ROOT + exchange("old", "code_intel", {"query": "x" * 12000}) + exchange("new")
        before = copy.deepcopy(messages)
        out = _compact_history(messages, max_chars=1100)
        self.assertLessEqual(size(out), 1100)
        self.assertEqual(out[:2], ROOT)
        self.assertEqual(out[-2:], messages[-2:])
        self.assertNotIn("old", [m.get("tool_call_id") for m in out])
        self.assertEqual(messages, before)

    def test_latest_read_is_never_prefix_truncated_to_manufacture_fit(self):
        messages = ROOT + exchange("new", result="fresh anchors " * 1000)
        with self.assertRaisesRegex(ValueError, "budget"):
            _compact_history(messages, max_chars=900)

    def test_protected_root_overflow_is_explicit_even_with_only_two_messages(self):
        with self.assertRaisesRegex(ValueError, "budget"):
            _compact_history(ROOT, max_chars=10)

    def test_orphan_missing_duplicate_and_mismatched_results_fail_explicitly(self):
        good = exchange("one")
        cases = [ROOT + [good[1]], ROOT + good[:1], ROOT + good + [good[1]],
                 ROOT + [good[0], dict(good[1], tool_call_id="other")]]
        for messages in cases:
            with self.subTest(messages=messages):
                with self.assertRaisesRegex(ValueError, "history|tool"):
                    _compact_history(messages, max_chars=10000)

    def test_multiple_tool_calls_and_results_are_kept_as_one_exchange(self):
        a, ar = exchange("a")
        b, br = exchange("b", "code_intel")
        latest = [dict(a, tool_calls=a["tool_calls"] + b["tool_calls"]), br, ar]
        messages = ROOT + exchange("old", args={"text": "x" * 8000}) + latest
        out = _compact_history(messages, max_chars=1600)
        self.assertLessEqual(size(out), 1600)
        self.assertEqual(out[-3:], latest)
        self.assertEqual(_compact_history(out, max_chars=1600), out)

    def test_malformed_arguments_are_retained_with_their_schema_error(self):
        latest = exchange("bad", result="TOOL_SCHEMA_ERROR: invalid JSON")
        latest[0]["tool_calls"][0]["function"]["arguments"] = "{broken"
        out = _compact_history(ROOT + latest, max_chars=1000)
        self.assertEqual(out[-2:], latest)

    def test_latest_plan_and_current_read_survive_old_observation_eviction(self):
        plan = exchange("plan", "update_plan", {"steps": [{"id": "1", "title": "Fix behavior", "status": "in_progress"}]})
        latest = exchange("read", result="40:aa| current implementation")
        messages = ROOT + exchange("old", result="x" * 10000) + plan + latest
        out = _compact_history(messages, max_chars=1700)
        self.assertEqual(out[-4:], plan + latest)
        self.assertLessEqual(size(out), 1700)

    def test_oversized_assistant_prose_is_evictable_not_a_permanent_leak(self):
        messages = ROOT + [{"role": "assistant", "content": "x" * 9000}] + exchange("latest")
        self.assertLessEqual(size(_compact_history(messages, max_chars=1100)), 1100)

    def test_disabled_budget_does_not_disable_conversation_validation(self):
        self.assertEqual(_compact_history(ROOT + exchange("one"), max_chars=0), ROOT + exchange("one"))
        with self.assertRaises(ValueError):
            _compact_history(ROOT + exchange("one")[:1], max_chars=0)

    def test_non_native_observations_stay_with_the_assistant_exchange(self):
        from hivo.tools import format_tool_observation
        old = [{"role":"assistant","content":json.dumps({"tool":"read_file","arguments":{"path":"old.py"}})},
            {"role":"user","content":format_tool_observation("read_file",{"ok":True,"data":{"content":"x"*6000}})}]
        latest = [{"role":"assistant","content":json.dumps({"tool":"read_file","arguments":{"path":"new.py"}})},
            {"role":"user","content":format_tool_observation("read_file",{"ok":True,"data":{"content":"fresh result"}})}]
        out=_compact_history(ROOT+old+latest,max_chars=900,protocol="grammar_json")
        self.assertEqual(out[-2:],latest)
        self.assertLessEqual(size(out),900)

    def test_request_fit_predicate_may_require_further_whole_exchange_eviction(self):
        messages = ROOT + exchange("old") + exchange("latest")
        out = _compact_history(messages, max_chars=3000, fits=lambda ms: size(ms) < 650)
        self.assertLess(size(out), 650)
        self.assertEqual(out[-2:], messages[-2:])


class ReadWindowTests(unittest.TestCase):
    def observation(self, path, start=1, count=80):
        return json.dumps({"ok": True, "error_code": None, "error": None, "truncated": False,
            "hint": None, "data": {"path": path, "start_line": start, "end_line": start+count-1,
            "total_lines": 500, "content": "\n".join(f"{i}:ab| " + "x" * 60 for i in range(start,start+count))}})

    def test_parallel_reads_fit_with_complete_lines_and_truthful_continuations(self):
        a, ar = exchange("a", result=self.observation("a.py"))
        b, br = exchange("b", result=self.observation("b.py", 101))
        messages=ROOT+[dict(a,tool_calls=a["tool_calls"]+b["tool_calls"]),ar,br]
        before=copy.deepcopy(messages)
        out=_compact_history(messages,max_chars=3000)
        self.assertEqual(next(m for m in out if m.get("tool_calls")), messages[2])
        self.assertEqual(sum(m["role"] == "tool" for m in out), 2)
        self.assertLessEqual(size(out),3000)
        for result in out[-2:]:
            data=json.loads(result["content"])
            self.assertTrue(data["truncated"])
            self.assertIn("Omitted lines",data["hint"])
            self.assertEqual(len(data["data"]["content"].splitlines()),data["data"]["end_line"]-data["data"]["start_line"]+1)
            self.assertIn("start_line="+str(data["data"]["end_line"]+1),data["hint"])
        self.assertEqual(messages,before)
        self.assertEqual(out,_compact_history(out,max_chars=3000))

    def test_real_production_read_envelopes_preserve_untrusted_boundary(self):
        import tempfile
        from pathlib import Path
        from hivo.tools import ToolContext, execute_tool, format_tool_observation
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            calls=[]; results=[]
            for index in range(3):
                path=f"module{index}.py"
                (root/path).write_text("# implementation line with substantial content\n"*150)
                envelope=execute_tool("read_file",{"path":path},ToolContext(workspace_root=root))
                call,result=exchange(str(index),args={"path":path},result=format_tool_observation("read_file",envelope))
                calls.extend(call["tool_calls"]);results.append(result)
            messages=ROOT+[{"role":"assistant","content":"","tool_calls":calls}]+results
            out=_compact_history(messages,max_chars=3500)
            self.assertLessEqual(size(out),3500)
            self.assertEqual(sum(m["role"] == "tool" for m in out),3)
            for msg in out[-3:]:
                self.assertTrue(msg["content"].startswith('<tool_observation tool="read_file" untrusted_data="true">'))
                data=json.loads(msg["content"].split("\n",1)[1].rsplit("\n",1)[0])
                self.assertTrue(data["truncated"])
                self.assertIn("Continue read_file",data["hint"])

    def test_inventory_distinguishes_read_receipts_from_current_source(self):
        old=exchange("old",result=self.observation("a.py",count=80))
        new=exchange("new",result=self.observation("a.py",start=100,count=80))
        out=_compact_history(ROOT+old+new,max_chars=3000)
        notes=[m["content"] for m in out if m["content"].startswith("<history_read_inventory")]
        if notes:
            self.assertIn("[[1, 80], [100, 179]]",notes[0])
            self.assertIn("NOT retained",notes[0])
            self.assertIn("stale",notes[0])
        self.assertEqual(json.loads(out[-1]["content"])["data"]["start_line"],100)
        self.assertNotIn("old",[m.get("tool_call_id") for m in out])
        self.assertEqual(out,_compact_history(out,max_chars=3000))

    def test_declaration_index_is_source_derived_not_a_verification_claim(self):
        e=json.loads(self.observation("a.py",count=80))
        e["data"]["content"]=e["data"]["content"].replace("60:ab| " + "x"*60,"60:ab| def helper():")
        out=_compact_history(ROOT+exchange("x",result=json.dumps(e)),max_chars=4000)
        result=json.loads(out[-1]["content"])
        self.assertNotIn("declaration_index",result["data"])
        self.assertEqual(result["data"]["start_line"],1)
        self.assertIn("only if needed",result["hint"])

    def test_task_relevance_never_relocates_requested_read(self):
        e=json.loads(self.observation("theme.css",count=100))
        lines=e["data"]["content"].splitlines()
        lines[69:73]=["70:ab| .notice {", "71:ab|   position: absolute;", "72:ab|   top: 20px;", "73:ab| }"]
        e["data"]["content"]="\n".join(lines)
        roots=[ROOT[0],{"role":"user","content":"Fix `.notice` layout."}]
        out=_compact_history(roots+exchange("x",result=json.dumps(e)),max_chars=1900)
        result=json.loads(out[-1]["content"])
        self.assertTrue(result["data"]["content"].startswith("1:ab|"))
        self.assertEqual(result["data"]["start_line"],1)

    def test_evicted_read_retains_actual_source_and_is_invalidated_by_mutation(self):
        e=json.loads(self.observation("a.py",count=80))
        e["data"]["content"]=e["data"]["content"].replace("60:ab| "+"x"*60,"60:ab| def normalize():")
        roots=[ROOT[0],{"role":"user","content":"Fix `normalize` in a.py."}]
        old=exchange("old",result=json.dumps(e))
        latest=exchange("new",result=self.observation("b.py",count=80))
        out=_compact_history(roots+old+latest,max_chars=3000)
        # Cache may be omitted: it cannot displace fresh requested source.
        notes=[m["content"] for m in out if m["content"].startswith("<history_read_inventory")]
        if notes:self.assertIn("60:ab| def normalize():",notes[0])
        from hivo.hybrid.history import _source_window
        selected,_=_source_window(e["data"]["content"].splitlines(),roots[1]["content"],12)
        self.assertIn("60:ab| def normalize():",selected)
        mutated=_compact_history(roots+old+exchange("edit","edit_file",result="write attempted")+latest,max_chars=3000)
        for note in (m["content"] for m in mutated if m["content"].startswith("<history_read_inventory")):
            self.assertNotIn("60:ab| def normalize():",note)

    def test_active_plan_focus_takes_precedence_without_weakening_root(self):
        e=json.loads(self.observation("theme.css",count=100))
        lines=e["data"]["content"].splitlines()
        lines[9:12]=["10:ab| .first {","11:ab|   color: red;","12:ab| }"]
        lines[69:72]=["70:ab| .second {","71:ab|   color: blue;","72:ab| }"]
        e["data"]["content"]="\n".join(lines)
        roots=[ROOT[0],{"role":"user","content":"Fix `.first` then `.second`."}]
        plan=exchange("plan","update_plan",{"steps":[{"title":"Fix `.second`", "status":"in_progress"}]},result=json.dumps({"ok":True,"data":{}}))
        out=_compact_history(roots+plan+exchange("read",result=json.dumps(e)),max_chars=2200)
        self.assertEqual(out[:2],roots)
        self.assertEqual(json.loads(out[-1]["content"])["data"]["start_line"],1)
        from hivo.hybrid.history import _source_window
        from hivo.hybrid.history_policy import mission_for
        selected,_=_source_window(lines,mission_for([plan],roots[1]["content"]),3)
        self.assertIn("71:ab|   color: blue;",selected)

    def test_resolved_inspection_errors_are_not_pinned_as_source_grounding(self):
        good=exchange("read",result=self.observation("a.py",count=20))
        errors=exchange("blocked",result=json.dumps({"ok":False,"error_code":"CONTEXT_PLAN_REQUIRED","error":"x"*5000}))
        plan=exchange("plan","update_plan",{"steps":[{"id":"p","title":"Fix a.py","status":"in_progress"}]},result=json.dumps({"ok":True,"data":{"steps":[]}}))
        out=_compact_history(ROOT+good+errors+plan,max_chars=2400)
        self.assertNotIn("blocked",[m.get("tool_call_id") for m in out])
        self.assertIn("plan",[m.get("tool_call_id") for m in out])
        self.assertLessEqual(size(out),2400)

    def test_successful_search_is_current_grounding_not_an_addition_to_old_read_batch(self):
        plan=exchange("plan","update_plan",{"steps":[{"id":"p","title":"Inspect source","status":"in_progress"}]})
        read=exchange("read",result=self.observation("a.py",count=80))
        search=exchange("search","search_code",result=json.dumps({"ok":True,"data":{"matches":[{"path":"a.py","line":60,"anchor":"60:ab","text":"def target():","context":"x"*1000}],"total_matches":1,"match_count":1}}))
        out=_compact_history(ROOT+plan+read+search,max_chars=2400)
        self.assertNotIn("read",[m.get("tool_call_id") for m in out])
        self.assertEqual(out[-2:],search)
        self.assertIn("plan",[m.get("tool_call_id") for m in out])

    def test_search_context_window_keeps_every_match_and_exact_anchor(self):
        from hivo.tools import format_tool_observation
        e={"ok":True,"data":{"matches":[{"path":"a.py","line":60,"anchor":"60:ab","text":"target", "context":"\n".join(f"{i}:ab| "+"x"*60 for i in range(1,101))}],"match_count":1,"total_matches":1}}
        messages=ROOT+exchange("search","search_code",result=format_tool_observation("search_code",e))
        original=copy.deepcopy(messages)
        out=_compact_history(messages,max_chars=1700)
        raw=out[-1]["content"].split("\n",1)[1].rsplit("\n",1)[0];result=json.loads(raw)
        self.assertEqual(result["data"]["total_matches"],1)
        self.assertEqual(result["data"]["match_count"],1)
        self.assertEqual(result["data"]["matches"][0]["anchor"],"60:ab")
        self.assertIn("60:ab|",result["data"]["matches"][0]["context"])
        self.assertTrue(result["truncated"])
        self.assertEqual(messages,original)

    def test_verification_and_mutation_receipts_are_not_windowed(self):
        for tool in ("run_command","dispatch_worker","edit_file"):
            with self.subTest(tool=tool),self.assertRaises(ValueError):
                _compact_history(ROOT+exchange("x",tool,result=self.observation("a.py")),max_chars=1000)

    def test_invalid_read_or_single_giant_line_remains_explicit_overflow(self):
        for result in ("x"*5000, self.observation("a.py",count=1).replace('x'*60,'x'*5000)):
            with self.subTest(result=result[:20]),self.assertRaises(ValueError):
                _compact_history(ROOT+exchange("x",result=result),max_chars=1000)


class RunnerHistoryIntegrationTests(unittest.TestCase):
    def test_root_overflow_stops_before_provider(self):
        import tempfile
        from pathlib import Path
        from hivo.hybrid import HybridAgentRunner, HybridRunConfig
        from hivo.providers import create_client, groq_orchestrator, ollama_worker
        orch, worker = groq_orchestrator(), ollama_worker()
        with tempfile.TemporaryDirectory() as directory:
            client = create_client(orch, api_key="fake", transport=lambda *a: self.fail("No request allowed"))
            runner = HybridAgentRunner(Path(directory), HybridRunConfig(
                orchestrator=orch, worker=worker, max_history_chars=10), orchestrator_client=client)
            result = runner.run("Preserve task")
            self.assertEqual(result.status, "history_error")
            self.assertIn("budget", result.error)
            event=next(e for e in result.trace if e["event"]=="orchestrator_history_error")
            self.assertGreater(event["floor_body_chars"],10)
            self.assertFalse(event["tokens_exact"])

    def test_worker_overflow_after_write_restores_snapshot(self):
        import tempfile
        from pathlib import Path
        from hivo.hybrid import HybridAgentRunner, HybridRunConfig
        from hivo.providers import create_client, groq_orchestrator, ollama_worker
        from tests.test_hybrid_runner import _openai_ok, _ollama_ok
        orch, worker = groq_orchestrator(), ollama_worker()
        requests = []
        def orchestrator(*args):
            requests.append(args)
            if len(requests) == 1:
                return _openai_ok(tool_calls=[dict(id="dispatch", name="dispatch_worker", arguments={
                    "task": "Write a.py", "target_files": ["a.py"]})])
            return _openai_ok(content="Worker failure recorded")
        worker_calls = []
        def local(*args):
            worker_calls.append(args)
            # Initial packet fits; a huge mutation call must not be truncated away
            # from its successful result to fit the next request.
            return _ollama_ok(tool_calls=[dict(id="write", name="write_file", arguments={
                "path": "a.py", "content": "#" + "x" * 15000 + "\n"})])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "a.py"
            path.write_bytes(b"# original\n")
            runner = HybridAgentRunner(Path(directory), HybridRunConfig(
                orchestrator=orch, worker=worker, worker_max_history_chars=7000),
                orchestrator_client=create_client(orch, api_key="fake", transport=orchestrator),
                worker_client=create_client(worker, transport=local))
            result = runner.run("Update a.py")
            self.assertEqual(len(worker_calls), 1)
            self.assertEqual(result.worker_runs[0].status, "history_error")
            self.assertTrue(result.worker_runs[0].rolled_back)
            self.assertEqual(path.read_bytes(), b"# original\n")

    def test_compaction_requires_model_plan_then_allows_real_worker_edits(self):
        import tempfile
        from pathlib import Path
        from hivo.hybrid import HybridAgentRunner, HybridRunConfig
        from hivo.providers import create_client,groq_orchestrator,ollama_worker
        from hivo.tools.base import line_hash
        from tests.test_hybrid_runner import _openai_ok,_ollama_ok
        orch,worker=groq_orchestrator(),ollama_worker()
        calls=[]; local=[]
        def controller(url,payload,*args):
            calls.append(payload)
            n=len(calls)
            if n in (1,2):return _openai_ok(tool_calls=[dict(id=str(n),name="read_file",arguments={"path":"a.py"})])
            if n==3:
                self.assertIn("CONTEXT_PLAN_REQUIRED",payload["messages"][-1]["content"])
                return _openai_ok(tool_calls=[dict(id="plan",name="update_plan",arguments={"steps":[
                    {"id":"one","title":"Change assigned value","files":["a.py"],"status":"in_progress"}]})])
            if n==4:return _openai_ok(tool_calls=[dict(id="work",name="dispatch_worker",arguments={"task":"Change value to 1","target_files":["a.py"]})])
            return _openai_ok(content="Worker edit returned; verify independently")
        def executor(*args):
            local.append(args)
            if len(local)==1:return _ollama_ok(tool_calls=[dict(id="r",name="read_file",arguments={"path":"a.py","start_line":1,"end_line":2})])
            if len(local)==2:return _ollama_ok(tool_calls=[dict(id="e",name="edit_file",arguments={"path":"a.py","operation":"replace","start_anchor":"1:"+line_hash("value = 0"),"end_anchor":"1:"+line_hash("value = 0"),"content":"value = 1"})])
            return _ollama_ok(content="Changed value")
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"a.py";path.write_text("value = 0\n"+"# context "+"x"*100+"\n"+ ("# context "+"x"*100+"\n")*190)
            runner=HybridAgentRunner(Path(directory),HybridRunConfig(orchestrator=orch,worker=worker,max_history_chars=8000),
                orchestrator_client=create_client(orch,api_key="fake",transport=controller),worker_client=create_client(worker,transport=executor))
            result=runner.run("Change a.py value")
            self.assertEqual(result.status,"completed")
            self.assertEqual(result.worker_runs[0].status,"done")
            self.assertFalse(result.worker_runs[0].rolled_back)
            self.assertTrue(path.read_text().startswith("value = 1"))
            self.assertTrue(any(e["event"]=="context_recovery_required" for e in result.trace))

    def test_tool_schema_budget_rejects_runner_before_transport(self):
        import tempfile
        from pathlib import Path
        from hivo.hybrid import HybridAgentRunner, HybridRunConfig
        from hivo.providers import create_client, groq_orchestrator, ollama_worker
        from hivo.providers.types import RequestBudget
        orch = groq_orchestrator()
        with tempfile.TemporaryDirectory() as directory:
            runner = HybridAgentRunner(Path(directory), HybridRunConfig(
                orchestrator=orch, worker=ollama_worker(),
                orchestrator_request_budget=RequestBudget(max_serialized_chars=100)),
                orchestrator_client=create_client(orch, api_key="fake", transport=lambda *a: self.fail("No request")))
            self.assertEqual(runner.run("Task").status, "history_error")


if __name__ == "__main__":
    unittest.main()
